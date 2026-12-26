from __future__ import annotations

import ctypes
import json
import math
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import cv2
import numpy as np

from scripts.pc.detect_tti import (
    Roi,
    TtiDetectionError,
    compute_mse,
    compute_ssim,
    crop_gray,
)
from scripts.pc.window_capture import (
    WindowFrameCapture,
    WindowRect,
    client_rect_on_screen,
    enable_dpi_awareness,
    find_main_window,
    make_window_topmost,
    move_window_client_to,
    resize_window_client_to,
)
from scripts.pc.windows_ctypes import load_windows_dll

D2_LATENCY_KINDS = ("cold_start_tti", "save_load", "night_ui_open")
D2_EVENT_FILE_ENV = "IMB_D2_EVENT_FILE"
DEFAULT_TARGET_FPS = 60.0


class LatencyCaptureError(RuntimeError):
    """Raised when a D2 latency measurement cannot be produced."""


@dataclass(frozen=True)
class PcD2Settings:
    kind: str
    reference_image: Path
    record_seconds: float
    roi: Roi | None
    mse_threshold: float
    ssim_threshold: float
    consecutive_frames: int


@dataclass(frozen=True)
class D2WorkloadSettings:
    """Scenario level D2 configuration taken from the workload block."""

    kind: str
    record_seconds: float
    consecutive_frames: int


@dataclass(frozen=True)
class D2ReferenceSettings:
    """Engine level D2 configuration taken from the target block."""

    reference_image: Path
    roi: Roi | None
    mse_threshold: float
    ssim_threshold: float


@dataclass(frozen=True)
class D2Detection:
    frame_index: int
    monotonic_ns: int
    mse: float
    ssim: float
    qpc_ticks: int | None = None
    confirmation_monotonic_ns: int | None = None
    confirmation_qpc_ticks: int | None = None
    qpc_frequency_hz: int | None = None


class _WindowsQpcClock:
    def __init__(self) -> None:
        if os.name != "nt":
            raise LatencyCaptureError(
                "PresentMon QPC alignment requires Windows"
            )
        kernel32 = load_windows_dll("kernel32")
        self._query_counter = kernel32.QueryPerformanceCounter
        self._query_counter.argtypes = [ctypes.POINTER(ctypes.c_longlong)]
        self._query_counter.restype = ctypes.c_int
        query_frequency = kernel32.QueryPerformanceFrequency
        query_frequency.argtypes = [ctypes.POINTER(ctypes.c_longlong)]
        query_frequency.restype = ctypes.c_int
        frequency = ctypes.c_longlong()
        if not query_frequency(ctypes.byref(frequency)):
            raise LatencyCaptureError(
                "QueryPerformanceFrequency failed with Windows error "
                f"{ctypes.get_last_error()}"
            )
        if frequency.value <= 0:
            raise LatencyCaptureError(
                "QueryPerformanceFrequency returned a non-positive value"
            )
        self.frequency_hz = int(frequency.value)

    def now_ticks(self) -> int:
        counter = ctypes.c_longlong()
        if not self._query_counter(ctypes.byref(counter)):
            raise LatencyCaptureError(
                "QueryPerformanceCounter failed with Windows error "
                f"{ctypes.get_last_error()}"
            )
        if counter.value < 0:
            raise LatencyCaptureError(
                "QueryPerformanceCounter returned a negative value"
            )
        return int(counter.value)


@dataclass(frozen=True)
class PcD2Capture:
    kind: str
    latency_ms: float | None
    detected_frame_index: int | None
    detected_timestamp_ms: float | None
    event_offset_ms: float | None
    event_source: str
    mse: float | None
    ssim: float | None
    frames_examined: int | None
    capture_fps: float | None
    reference_image: str | None
    roi: dict[str, int] | None
    mse_threshold: float
    ssim_threshold: float
    consecutive_frames: int
    note: str | None

    def diagnostics(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "latency_ms": self.latency_ms,
            "detected_frame_index": self.detected_frame_index,
            "detected_timestamp_ms": self.detected_timestamp_ms,
            "event_offset_ms": self.event_offset_ms,
            "event_source": self.event_source,
            "mse": self.mse,
            "ssim": self.ssim,
            "frames_examined": self.frames_examined,
            "capture_fps": self.capture_fps,
            "reference_image": self.reference_image,
            "roi": self.roi,
            "mse_threshold": self.mse_threshold,
            "ssim_threshold": self.ssim_threshold,
            "consecutive_frames": self.consecutive_frames,
            "note": self.note,
        }


def load_d2_workload_settings(
    raw: Any, context: str
) -> D2WorkloadSettings | None:
    """Parse the ``d2`` block of a PC workload configuration."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise LatencyCaptureError(f"{context} must be an object or null")
    kind = raw.get("kind")
    if kind not in D2_LATENCY_KINDS:
        raise LatencyCaptureError(
            f"{context}.kind must be one of {', '.join(D2_LATENCY_KINDS)}"
        )
    record_seconds = float(raw.get("record_seconds", 20.0))
    if not math.isfinite(record_seconds) or record_seconds <= 0.0:
        raise LatencyCaptureError(f"{context}.record_seconds must be > 0")
    consecutive_frames = int(raw.get("consecutive_frames", 3))
    if consecutive_frames < 1:
        raise LatencyCaptureError(f"{context}.consecutive_frames must be >= 1")
    return D2WorkloadSettings(
        kind=str(kind),
        record_seconds=record_seconds,
        consecutive_frames=consecutive_frames,
    )


def load_d2_reference_settings(
    raw: Any, context: str, base_dir: Path
) -> D2ReferenceSettings | None:
    """Parse one ``d2_reference_overrides`` entry of a PC target."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise LatencyCaptureError(f"{context} must be an object or null")
    reference_raw = raw.get("reference_image")
    if not isinstance(reference_raw, str) or not reference_raw.strip():
        raise LatencyCaptureError(f"{context}.reference_image is required")
    reference = (base_dir / reference_raw).resolve()
    roi_raw = raw.get("roi")
    roi: Roi | None = None
    if roi_raw is not None:
        if not isinstance(roi_raw, Mapping):
            raise LatencyCaptureError(f"{context}.roi must be an object")
        try:
            roi = Roi(
                x=int(roi_raw["x"]),
                y=int(roi_raw["y"]),
                width=int(roi_raw["width"]),
                height=int(roi_raw["height"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise LatencyCaptureError(f"{context}.roi is invalid: {exc}") from exc
        if (
            roi.x < 0
            or roi.y < 0
            or roi.width <= 0
            or roi.height <= 0
        ):
            raise LatencyCaptureError(f"{context}.roi must be positive")
    mse_threshold = float(raw.get("mse_threshold", 100.0))
    ssim_threshold = float(raw.get("ssim_threshold", 0.98))
    if not math.isfinite(mse_threshold) or mse_threshold < 0.0:
        raise LatencyCaptureError(f"{context}.mse_threshold must be >= 0")
    if not math.isfinite(ssim_threshold) or not -1.0 <= ssim_threshold <= 1.0:
        raise LatencyCaptureError(f"{context}.ssim_threshold must be in [-1, 1]")
    return D2ReferenceSettings(
        reference_image=reference,
        roi=roi,
        mse_threshold=mse_threshold,
        ssim_threshold=ssim_threshold,
    )


def read_d2_event_timestamp_ns(path: Path, expected_event: str) -> int:
    """Read the monotonic timestamp emitted by the macro hook."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise LatencyCaptureError(
            f"hook did not emit the required {expected_event!r} D2 event "
            f"timestamp at {path}: {exc}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise LatencyCaptureError(
            f"invalid D2 event timestamp file {path}: {exc}"
        ) from exc
    if not isinstance(payload, Mapping):
        raise LatencyCaptureError(
            f"D2 event timestamp file {path} must contain a JSON object"
        )
    event_name = payload.get("event")
    if event_name != expected_event:
        raise LatencyCaptureError(
            f"D2 event timestamp file {path} recorded {event_name!r}; "
            f"expected {expected_event!r}"
        )
    monotonic_ns = payload.get("monotonic_ns")
    if (
        not isinstance(monotonic_ns, int)
        or isinstance(monotonic_ns, bool)
        or monotonic_ns <= 0
    ):
        raise LatencyCaptureError(
            f"D2 event timestamp file {path} has invalid monotonic_ns"
        )
    return monotonic_ns


class WindowLatencyRecorder:
    """Stream window frames and find the first stable reference-frame run.

    The matcher mirrors ``detect_tti.detect_stable_reference``: a frame counts
    as a match when the ROI mean squared error and the structural similarity
    both stay inside the configured thresholds, and the reported detection
    time is the first frame of the consecutive matching run.
    """

    def __init__(
        self,
        capture: WindowFrameCapture,
        settings: PcD2Settings,
        *,
        target_fps: float = DEFAULT_TARGET_FPS,
        artifact_capture: WindowFrameCapture | None = None,
        qpc_clock: _WindowsQpcClock | None = None,
    ) -> None:
        self._capture = capture
        self._artifact_capture = artifact_capture
        self._settings = settings
        self._target_fps = target_fps
        self._qpc_clock = qpc_clock
        self._reference = cv2.imread(
            str(settings.reference_image), cv2.IMREAD_COLOR
        )
        if self._reference is None:
            raise LatencyCaptureError(
                f"cannot read D2 reference image: {settings.reference_image}"
            )
        try:
            self._reference_gray = crop_gray(self._reference, settings.roi)
        except TtiDetectionError as exc:
            raise LatencyCaptureError(
                f"D2 reference region is invalid: {exc}"
            ) from exc
        self._frame_shape = self._reference_gray.shape
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._detection: D2Detection | None = None
        self._frames_examined = 0
        self._started_monotonic_ns = 0
        self._first_frame_monotonic_ns: int | None = None
        self._last_frame_monotonic_ns: int | None = None
        self._match_run_start: D2Detection | None = None
        self._matches_in_a_row = 0
        self._detected_frame: np.ndarray | None = None
        self._error: str | None = None

    @property
    def detection(self) -> D2Detection | None:
        with self._lock:
            return self._detection

    @property
    def frames_examined(self) -> int:
        with self._lock:
            return self._frames_examined

    @property
    def first_frame_monotonic_ns(self) -> int | None:
        with self._lock:
            return self._first_frame_monotonic_ns

    @property
    def detected_frame(self) -> np.ndarray | None:
        with self._lock:
            return self._detected_frame

    @property
    def measured_fps(self) -> float | None:
        with self._lock:
            if (
                self._first_frame_monotonic_ns is None
                or self._last_frame_monotonic_ns is None
                or self._frames_examined < 2
            ):
                return None
            span_seconds = (
                self._last_frame_monotonic_ns
                - self._first_frame_monotonic_ns
            ) / 1_000_000_000.0
            if span_seconds <= 0.0:
                return None
            return (self._frames_examined - 1) / span_seconds

    @property
    def error(self) -> str | None:
        with self._lock:
            return self._error

    def start(self) -> None:
        self._started_monotonic_ns = time.monotonic_ns()
        self._thread = threading.Thread(
            target=self._run, name="imb-latency-recorder", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)

    def __enter__(self) -> "WindowLatencyRecorder":
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def _run(self) -> None:
        interval = 1.0 / self._target_fps
        deadline = time.perf_counter()
        while not self._stop.is_set():
            deadline += interval
            try:
                frame = self._capture.grab().copy()
            except Exception as exc:  # noqa: BLE001 - reported to the caller
                with self._lock:
                    self._error = f"window capture failed: {exc}"
                return
            qpc_ticks = (
                self._qpc_clock.now_ticks()
                if self._qpc_clock is not None
                else None
            )
            timestamp_ns = time.monotonic_ns()
            self._match(frame, timestamp_ns, qpc_ticks)
            remaining = deadline - time.perf_counter()
            if remaining > 0.0:
                time.sleep(remaining)
            elif remaining < -1.0:
                # The capture cannot keep up with the requested rate; resync
                # instead of accumulating a growing backlog.
                deadline = time.perf_counter()

    def _match(
        self,
        frame: np.ndarray,
        timestamp_ns: int,
        qpc_ticks: int | None = None,
    ) -> None:
        settings = self._settings
        if frame.shape[:2] != self._frame_shape:
            with self._lock:
                self._error = (
                    f"captured frame {frame.shape[1]}x{frame.shape[0]} does not "
                    f"match the reference region {self._frame_shape[1]}x"
                    f"{self._frame_shape[0]}"
                )
            return
        frame_gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        mse = compute_mse(frame_gray, self._reference_gray)
        ssim = -1.0
        matches = False
        if mse <= settings.mse_threshold:
            ssim = compute_ssim(frame_gray, self._reference_gray)
            matches = ssim >= settings.ssim_threshold
        with self._lock:
            if self._first_frame_monotonic_ns is None:
                self._first_frame_monotonic_ns = timestamp_ns
            self._last_frame_monotonic_ns = timestamp_ns
            self._frames_examined += 1
            frame_index = self._frames_examined - 1
            if matches:
                if self._matches_in_a_row == 0:
                    self._match_run_start = D2Detection(
                        frame_index=frame_index,
                        monotonic_ns=timestamp_ns,
                        mse=mse,
                        ssim=ssim,
                        qpc_ticks=qpc_ticks,
                        qpc_frequency_hz=(
                            self._qpc_clock.frequency_hz
                            if self._qpc_clock is not None
                            else None
                        ),
                    )
                self._matches_in_a_row += 1
                if (
                    self._matches_in_a_row >= settings.consecutive_frames
                    and self._detection is None
                ):
                    assert self._match_run_start is not None
                    self._detection = D2Detection(
                        frame_index=self._match_run_start.frame_index,
                        monotonic_ns=self._match_run_start.monotonic_ns,
                        mse=self._match_run_start.mse,
                        ssim=self._match_run_start.ssim,
                        qpc_ticks=self._match_run_start.qpc_ticks,
                        confirmation_monotonic_ns=timestamp_ns,
                        confirmation_qpc_ticks=qpc_ticks,
                        qpc_frequency_hz=(
                            self._qpc_clock.frequency_hz
                            if self._qpc_clock is not None
                            else None
                        ),
                    )
                    self._detected_frame = (
                        self._artifact_capture.grab().copy()
                        if self._artifact_capture is not None
                        else frame
                    )
            else:
                self._matches_in_a_row = 0
                self._match_run_start = None


class ColdStartTtiCaptureSession:
    """Keep one cold-start process alive after its stable-title confirmation."""

    def __init__(
        self,
        *,
        settings: PcD2Settings,
        target_command: Sequence[str],
        target_cwd: Path,
        target_env: Mapping[str, str] | None,
        window_timeout_seconds: float,
        detection_timeout_seconds: float,
        expected_client_size: tuple[int, int],
        output_dir: Path,
        target_fps: float = DEFAULT_TARGET_FPS,
        qpc_clock: _WindowsQpcClock | None = None,
    ) -> None:
        if settings.kind != "cold_start_tti":
            raise LatencyCaptureError(
                "ColdStartTtiCaptureSession requires a cold_start_tti "
                "configuration"
            )
        if window_timeout_seconds <= 0.0:
            raise LatencyCaptureError("window_timeout_seconds must be > 0")
        if detection_timeout_seconds <= 0.0:
            raise LatencyCaptureError("detection_timeout_seconds must be > 0")
        if target_fps <= 0.0 or not math.isfinite(target_fps):
            raise LatencyCaptureError("target_fps must be a finite number > 0")

        enable_dpi_awareness()
        output_dir.mkdir(parents=True, exist_ok=True)
        self._settings = settings
        self._output_dir = output_dir
        self._target_fps = target_fps
        self._qpc_clock = qpc_clock or _WindowsQpcClock()
        self._capture: WindowFrameCapture | None = None
        self._artifact_capture: WindowFrameCapture | None = None
        self._recorder: WindowLatencyRecorder | None = None
        self._timer_resolution: _TimerResolution | None = None
        self._timer_active = False
        self._closed = False
        self._finished = False

        self.launch_monotonic_ns = time.monotonic_ns()
        self.process = subprocess.Popen(
            list(target_command),
            cwd=str(target_cwd),
            env=os.environ | dict(target_env or {}),
        )
        try:
            window_handle = _wait_for_window(
                self.process, window_timeout_seconds
            )
            expected_width, expected_height = expected_client_size
            resize_window_client_to(window_handle, expected_width, expected_height)
            rect = client_rect_on_screen(window_handle)
            if (rect.width, rect.height) != (
                expected_width,
                expected_height,
            ):
                raise LatencyCaptureError(
                    f"target client area is {rect.width}x{rect.height}; "
                    f"expected {expected_width}x{expected_height}"
                )
            move_window_client_to(window_handle, 0, 0)
            make_window_topmost(window_handle)
            rect = client_rect_on_screen(window_handle)
            _park_cursor_outside(rect)
            roi = settings.roi
            if roi is not None:
                if (
                    roi.x + roi.width > rect.width
                    or roi.y + roi.height > rect.height
                ):
                    raise LatencyCaptureError(
                        f"D2 reference region {roi.to_dict()} does not fit "
                        f"inside the {rect.width}x{rect.height} client area"
                    )
                self._capture = WindowFrameCapture(
                    window_handle,
                    roi.width,
                    roi.height,
                    source_x=roi.x,
                    source_y=roi.y,
                )
                self._artifact_capture = WindowFrameCapture(
                    window_handle, rect.width, rect.height
                )
            else:
                self._capture = WindowFrameCapture(
                    window_handle, rect.width, rect.height
                )
            self._recorder = WindowLatencyRecorder(
                self._capture,
                settings,
                target_fps=target_fps,
                artifact_capture=self._artifact_capture,
                qpc_clock=self._qpc_clock,
            )
            self._timer_resolution = _TimerResolution()
            self._timer_resolution.__enter__()
            self._timer_active = True
            self._recorder.start()
            self._detection_deadline = (
                time.monotonic() + detection_timeout_seconds
            )
        except Exception:
            self.close()
            raise

    @property
    def detection(self) -> D2Detection | None:
        return self._recorder.detection if self._recorder is not None else None

    @property
    def error(self) -> str | None:
        return self._recorder.error if self._recorder is not None else None

    @property
    def qpc_frequency_hz(self) -> int:
        return self._qpc_clock.frequency_hz

    def now_qpc_ticks(self) -> int:
        return self._qpc_clock.now_ticks()

    def check_detection(self) -> D2Detection | None:
        if self._closed:
            raise LatencyCaptureError("cold-start capture session is closed")
        assert self._recorder is not None
        detection = self._recorder.detection
        if detection is not None:
            return detection
        if self._recorder.error is not None:
            raise LatencyCaptureError(self._recorder.error)
        if self.process.poll() is not None:
            raise LatencyCaptureError(
                "target process exited before the D2 reference frame "
                f"appeared (code {self.process.returncode})"
            )
        if time.monotonic() >= self._detection_deadline:
            raise LatencyCaptureError(
                f"no {self._settings.consecutive_frames}-frame stable "
                "reference run was detected within "
                f"{self._ready_detection_timeout:g}s"
            )
        return None

    @property
    def _ready_detection_timeout(self) -> float:
        return self._settings.record_seconds

    def finish_detection(self) -> PcD2Capture:
        if self._finished:
            raise LatencyCaptureError(
                "cold-start detection was already finalized"
            )
        detection = self.check_detection()
        if detection is None:
            raise LatencyCaptureError(
                "cannot finalize cold-start detection before it is available"
            )
        if detection.confirmation_monotonic_ns is None:
            raise LatencyCaptureError(
                "cold-start detection has no stable-confirmation timestamp"
            )
        if detection.confirmation_qpc_ticks is None:
            raise LatencyCaptureError(
                "cold-start detection has no stable-confirmation QPC timestamp"
            )
        assert self._recorder is not None
        frames_examined = self._recorder.frames_examined
        capture_fps = self._recorder.measured_fps
        first_frame_monotonic_ns = self._recorder.first_frame_monotonic_ns
        detected_frame = self._recorder.detected_frame
        note: str | None = None
        if first_frame_monotonic_ns is not None and detection.frame_index == 0:
            note = (
                "the reference frame was already visible when the capture "
                "started; the cold-start endpoint may be truncated"
            )
        self._stop_screen_capture()
        if detected_frame is not None:
            cv2.imwrite(
                str(self._output_dir / "d2_detected_frame.png"),
                detected_frame,
            )
        latency_ms = (
            detection.monotonic_ns - self.launch_monotonic_ns
        ) / 1_000_000.0
        if latency_ms < 0.0:
            raise LatencyCaptureError(
                "the cold-start reference frame was detected before launch"
            )
        self._finished = True
        return PcD2Capture(
            kind="cold_start_tti",
            latency_ms=latency_ms,
            detected_frame_index=detection.frame_index,
            detected_timestamp_ms=detection.monotonic_ns / 1_000_000.0,
            event_offset_ms=(
                (
                    self.launch_monotonic_ns - first_frame_monotonic_ns
                )
                / 1_000_000.0
                if first_frame_monotonic_ns is not None
                else None
            ),
            event_source="create_process",
            mse=detection.mse,
            ssim=detection.ssim,
            frames_examined=frames_examined,
            capture_fps=capture_fps,
            reference_image=self._settings.reference_image.name,
            roi=(
                self._settings.roi.to_dict()
                if self._settings.roi is not None
                else None
            ),
            mse_threshold=self._settings.mse_threshold,
            ssim_threshold=self._settings.ssim_threshold,
            consecutive_frames=self._settings.consecutive_frames,
            note=note,
        )

    def _stop_screen_capture(self) -> None:
        if self._recorder is not None:
            self._recorder.stop()
        if self._timer_resolution is not None and self._timer_active:
            self._timer_resolution.__exit__()
            self._timer_active = False
        if self._artifact_capture is not None:
            self._artifact_capture.close()
            self._artifact_capture = None
        if self._capture is not None:
            self._capture.close()
            self._capture = None

    def close(self) -> None:
        if self._closed:
            return
        self._stop_screen_capture()
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self._closed = True

    def __enter__(self) -> "ColdStartTtiCaptureSession":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def start_cold_start_tti_capture(
    *,
    settings: PcD2Settings,
    target_command: Sequence[str],
    target_cwd: Path,
    target_env: Mapping[str, str] | None = None,
    window_timeout_seconds: float,
    detection_timeout_seconds: float,
    expected_client_size: tuple[int, int],
    output_dir: Path,
    target_fps: float = DEFAULT_TARGET_FPS,
    qpc_clock: _WindowsQpcClock | None = None,
) -> ColdStartTtiCaptureSession:
    return ColdStartTtiCaptureSession(
        settings=settings,
        target_command=target_command,
        target_cwd=target_cwd,
        target_env=target_env,
        window_timeout_seconds=window_timeout_seconds,
        detection_timeout_seconds=detection_timeout_seconds,
        expected_client_size=expected_client_size,
        output_dir=output_dir,
        target_fps=target_fps,
        qpc_clock=qpc_clock,
    )


def _park_cursor_outside(rect: WindowRect) -> None:
    """Move the pointer off the client area so it cannot alter the frames."""
    user32 = load_windows_dll("user32")
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    set_cursor_position = user32.SetCursorPos
    set_cursor_position.argtypes = [ctypes.c_int, ctypes.c_int]
    set_cursor_position.restype = wintypes.BOOL
    screen_width = int(user32.GetSystemMetrics(0))
    screen_height = int(user32.GetSystemMetrics(1))
    x = rect.left + rect.width + 24
    y = rect.top + rect.height + 24
    if x >= screen_width or y >= screen_height:
        x, y = rect.left - 24, rect.top - 24
    set_cursor_position(
        min(max(0, x), max(0, screen_width - 1)),
        min(max(0, y), max(0, screen_height - 1)),
    )


class _TimerResolution:
    """Raise the Windows timer resolution so the capture loop keeps 60 fps."""

    def __init__(self) -> None:
        self._winmm = None
        self._active = False

    def __enter__(self) -> "_TimerResolution":
        try:
            self._winmm = load_windows_dll("winmm")
            begin_period = self._winmm.timeBeginPeriod
            begin_period.argtypes = [wintypes.UINT]
            begin_period.restype = wintypes.UINT
            self._active = int(begin_period(1)) == 0
        except (AttributeError, OSError):
            self._active = False
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._active and self._winmm is not None:
            try:
                end_period = self._winmm.timeEndPeriod
                end_period.argtypes = [wintypes.UINT]
                end_period.restype = wintypes.UINT
                end_period(1)
            except (AttributeError, OSError):
                pass
            finally:
                self._active = False


def _wait_for_window(
    process: subprocess.Popen[Any], timeout_seconds: float
) -> int:
    return find_main_window(
        process.pid, timeout_seconds=timeout_seconds
    )


D2_HOOK_LOG_FILENAME = "d2_hook.log"


def _persist_d2_hook_log(
    output_dir: Path,
    *,
    returncode: int,
    stdout: str,
    stderr: str,
) -> Path:
    def section(label: str, content: str) -> str:
        suffix = "" if not content or content.endswith("\n") else "\n"
        return f"--- {label} ---\n{content}{suffix}"

    path = output_dir / D2_HOOK_LOG_FILENAME
    payload = (
        f"returncode: {returncode}\n"
        + section("stdout", stdout)
        + section("stderr", stderr)
    )
    path.write_text(payload, encoding="utf-8")
    return path


def _format_d2_hook_failure(
    returncode: int,
    stdout: str,
    stderr: str,
    log_path: Path | None,
) -> str:
    parts = [f"D2 hook script exited {returncode}"]
    if stderr:
        parts.append(f"stderr:\n{stderr}")
        parts.append(f"stdout:\n{stdout}" if stdout else "stdout: <empty>")
    else:
        parts.append(f"stdout:\n{stdout}" if stdout else "stdout: <empty>")
        parts.append("stderr: <empty>")
    if log_path is not None:
        parts.append(f"hook log: {log_path}")
    return "\n".join(parts)


def capture_d2_latency(
    *,
    kind: str,
    settings: PcD2Settings,
    target_command: Sequence[str],
    target_cwd: Path,
    target_env: Mapping[str, str] | None = None,
    prepare_command: Sequence[str] | None,
    prepare_environment_factory: (
        Callable[[int], Mapping[str, str]] | None
    ),
    event_file: Path,
    event_name: str,
    window_timeout_seconds: float,
    detection_timeout_seconds: float,
    expected_client_size: tuple[int, int],
    output_dir: Path,
    target_fps: float = DEFAULT_TARGET_FPS,
) -> PcD2Capture:
    """Measure one D2 latency with a visual first-frame judgement.

    For cold starts the CreateProcess timestamp is the event origin; for the
    other kinds the event timestamp is emitted by the macro hook that sends
    the triggering input.
    """
    enable_dpi_awareness()
    output_dir.mkdir(parents=True, exist_ok=True)
    event_file.parent.mkdir(parents=True, exist_ok=True)
    if event_file.exists():
        event_file.unlink()

    launch_monotonic_ns = time.monotonic_ns()
    process = subprocess.Popen(
        list(target_command),
        cwd=str(target_cwd),
        env=os.environ | dict(target_env or {}),
    )
    recorder: WindowLatencyRecorder | None = None
    capture: WindowFrameCapture | None = None
    artifact_capture: WindowFrameCapture | None = None
    detection: D2Detection | None = None
    event_ns = launch_monotonic_ns if kind == "cold_start_tti" else None
    event_source = (
        "create_process" if kind == "cold_start_tti" else "macro_hook"
    )
    frames_examined = 0
    note: str | None = None
    try:
        window_handle = _wait_for_window(process, window_timeout_seconds)
        expected_width, expected_height = expected_client_size
        resize_window_client_to(window_handle, expected_width, expected_height)
        rect = client_rect_on_screen(window_handle)
        if (rect.width, rect.height) != (expected_width, expected_height):
            raise LatencyCaptureError(
                f"target client area is {rect.width}x{rect.height}; expected "
                f"{expected_width}x{expected_height}"
            )
        move_window_client_to(window_handle, 0, 0)
        make_window_topmost(window_handle)
        rect = client_rect_on_screen(window_handle)
        _park_cursor_outside(rect)
        roi = settings.roi
        if roi is not None:
            if (
                roi.x + roi.width > rect.width
                or roi.y + roi.height > rect.height
            ):
                raise LatencyCaptureError(
                    f"D2 reference region {roi.to_dict()} does not fit inside "
                    f"the {rect.width}x{rect.height} client area"
                )
            capture = WindowFrameCapture(
                window_handle,
                roi.width,
                roi.height,
                source_x=roi.x,
                source_y=roi.y,
            )
            artifact_capture = WindowFrameCapture(
                window_handle, rect.width, rect.height
            )
        else:
            capture = WindowFrameCapture(
                window_handle, rect.width, rect.height
            )
            artifact_capture = None
        recorder = WindowLatencyRecorder(
            capture,
            settings,
            target_fps=target_fps,
            artifact_capture=artifact_capture,
        )
        timer_resolution = _TimerResolution()
        timer_resolution.__enter__()
        recorder.start()
        if prepare_command is not None:
            environment = dict(
                prepare_environment_factory(process.pid)
                if prepare_environment_factory is not None
                else {}
            )
            environment[D2_EVENT_FILE_ENV] = str(event_file)
            hook = subprocess.run(
                list(prepare_command),
                env=environment,
                cwd=str(target_cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=settings.record_seconds + 120.0,
            )
            hook_stdout = hook.stdout or ""
            hook_stderr = hook.stderr or ""
            try:
                hook_log_path = _persist_d2_hook_log(
                    output_dir,
                    returncode=hook.returncode,
                    stdout=hook_stdout,
                    stderr=hook_stderr,
                )
            except OSError as exc:
                raise LatencyCaptureError(
                    _format_d2_hook_failure(
                        hook.returncode,
                        hook_stdout,
                        hook_stderr,
                        None,
                    )
                    + f"\nfailed to persist D2 hook log in {output_dir}: {exc}"
                ) from exc
            if hook.returncode != 0:
                raise LatencyCaptureError(
                    _format_d2_hook_failure(
                        hook.returncode,
                        hook_stdout,
                        hook_stderr,
                        hook_log_path,
                    )
                )
            event_ns = read_d2_event_timestamp_ns(event_file, event_name)
            event_source = "macro_hook"
        try:
            deadline = time.monotonic() + detection_timeout_seconds
            while time.monotonic() < deadline:
                detection = recorder.detection
                if detection is not None:
                    break
                if recorder.error is not None:
                    raise LatencyCaptureError(recorder.error)
                if process.poll() is not None:
                    raise LatencyCaptureError(
                        "target process exited before the D2 reference frame "
 f"appeared (code {process.returncode})"
                    )
                time.sleep(0.02)
        finally:
            timer_resolution.__exit__()
        frames_examined = recorder.frames_examined
        if detection is None:
            timeout_message = (
                f"no {settings.consecutive_frames}-frame stable reference run "
                f"was detected within {detection_timeout_seconds:g}s"
            )
            full_cap = artifact_capture if artifact_capture is not None else capture
            try:
                last_frame = full_cap.grab().copy()
                failure_frame_path = output_dir / "d2_failure_frame.png"
                if cv2.imwrite(str(failure_frame_path), last_frame):
                    timeout_message += (
                        f" (last observed frame saved to {failure_frame_path})"
                    )
            except Exception as frame_exc:  # noqa: BLE001 - keep primary timeout error
                timeout_message += (
                    f" (failed to save last observed frame: {frame_exc})"
                )
            raise LatencyCaptureError(timeout_message)
        if event_ns is None:
            raise LatencyCaptureError("D2 event timestamp is unavailable")
        if detection.monotonic_ns < event_ns:
            raise LatencyCaptureError(
                "the D2 reference frame was detected before the triggering "
                "event was sent"
            )
        latency_ms = (detection.monotonic_ns - event_ns) / 1_000_000.0
        if recorder.first_frame_monotonic_ns is not None:
            if detection.frame_index == 0:
                note = (
                    "the reference frame was already visible when the capture "
                    "started; the cold-start endpoint may be truncated"
                )
        detected_frame = recorder.detected_frame
        if detected_frame is not None:
            cv2.imwrite(
                str(output_dir / "d2_detected_frame.png"), detected_frame
            )
        return PcD2Capture(
            kind=kind,
            latency_ms=latency_ms,
            detected_frame_index=detection.frame_index,
            detected_timestamp_ms=detection.monotonic_ns / 1_000_000.0,
            event_offset_ms=(
                (event_ns - recorder.first_frame_monotonic_ns) / 1_000_000.0
                if recorder.first_frame_monotonic_ns is not None
                else None
            ),
            event_source=event_source,
            mse=detection.mse,
            ssim=detection.ssim,
            frames_examined=frames_examined,
            capture_fps=recorder.measured_fps,
            reference_image=settings.reference_image.name,
            roi=settings.roi.to_dict() if settings.roi is not None else None,
            mse_threshold=settings.mse_threshold,
            ssim_threshold=settings.ssim_threshold,
            consecutive_frames=settings.consecutive_frames,
            note=note,
        )
    finally:
        if recorder is not None:
            recorder.stop()
        if artifact_capture is not None:
            artifact_capture.close()
        if capture is not None:
            capture.close()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
