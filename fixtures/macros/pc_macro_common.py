from __future__ import annotations

import ctypes
import inspect
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

PROFILE_PATH = Path(__file__).with_name("pc_profiles.json")
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
ALLOW_UNVERIFIED_ENV = "IMB_PC_ALLOW_UNVERIFIED"
PROFILE_OVERRIDE_ENV = "IMB_PC_MACRO_PROFILE"
WINDOW_DISCOVERY_TIMEOUT_SECONDS = 30.0
WINDOW_DISCOVERY_POLL_SECONDS = 0.2


class PcMacroError(RuntimeError):
    pass


class KeySink(Protocol):
    def ensure_ready(self) -> None:
        ...

    def send_key(
        self,
        name: str,
        *,
        before_input: Callable[[], None] | None = None,
    ) -> None:
        ...

    def click(
        self,
        normalized_x: float,
        normalized_y: float,
        *,
        before_input: Callable[[], None] | None = None,
    ) -> None:
        ...

    def right_click(
        self,
        *,
        before_input: Callable[[], None] | None = None,
    ) -> None:
        ...

    def capture_frame(self) -> Any:
        ...


def _wait_for_reference(
    sink: KeySink,
    step: Mapping[str, Any],
    label: str,
    sleep: Callable[[float], None],
) -> None:
    import cv2
    import numpy as np

    from scripts.pc.detect_tti import compute_mse, compute_ssim

    raw_reference = step.get("reference")
    if not isinstance(raw_reference, str) or not raw_reference.strip():
        raise PcMacroError(f"{label}.reference must be a non-empty path")
    reference_path = Path(raw_reference.strip())
    if not reference_path.is_absolute():
        reference_path = REPO_ROOT / reference_path
    reference = cv2.imread(str(reference_path), cv2.IMREAD_COLOR)
    if reference is None:
        raise PcMacroError(
            f"{label}.reference cannot be read: {reference_path}"
        )

    timeout = step.get("timeout_seconds", 30.0)
    poll = step.get("poll_interval_seconds", 0.1)
    for field, value, allow_zero in (
        ("timeout_seconds", timeout, False),
        ("poll_interval_seconds", poll, False),
    ):
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(float(value))
            or float(value) < 0.0
            or (not allow_zero and float(value) == 0.0)
        ):
            raise PcMacroError(
                f"{label}.{field} must be a finite number > 0"
            )

    raw_roi = step.get("roi")
    roi: tuple[int, int, int, int] | None = None
    if raw_roi is not None:
        if not isinstance(raw_roi, Mapping):
            raise PcMacroError(f"{label}.roi must be an object")
        values: list[int] = []
        for key in ("x", "y", "width", "height"):
            value = raw_roi.get(key)
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 0
            ):
                raise PcMacroError(
                    f"{label}.roi.{key} must be a non-negative integer"
                )
            values.append(value)
        x, y, width, height = values
        if width == 0 or height == 0:
            raise PcMacroError(
                f"{label}.roi width and height must be positive"
            )
        if y + height > reference.shape[0] or x + width > reference.shape[1]:
            raise PcMacroError(
                f"{label}.roi does not fit inside reference "
                f"{reference.shape[1]}x{reference.shape[0]}"
            )
        roi = (x, y, width, height)
        reference = reference[y : y + height, x : x + width]

    raw_mse = step.get("mse_threshold", 100.0)
    raw_ssim = step.get("ssim_threshold", 0.98)
    consecutive_frames = step.get("consecutive_frames", 2)
    if (
        not isinstance(consecutive_frames, int)
        or isinstance(consecutive_frames, bool)
        or consecutive_frames < 1
    ):
        raise PcMacroError(
            f"{label}.consecutive_frames must be an integer >= 1"
        )
    try:
        mse_threshold = float(raw_mse)
        ssim_threshold = float(raw_ssim)
    except (TypeError, ValueError) as exc:
        raise PcMacroError(f"{label} thresholds must be numeric") from exc
    if not math.isfinite(mse_threshold) or mse_threshold < 0.0:
        raise PcMacroError(f"{label}.mse_threshold must be >= 0")
    if not math.isfinite(ssim_threshold) or not -1.0 <= ssim_threshold <= 1.0:
        raise PcMacroError(f"{label}.ssim_threshold must be within [-1, 1]")

    if not hasattr(sink, "capture_frame"):
        raise PcMacroError(
            f"{label} requires a sink with capture_frame support"
        )
    reference_gray = cv2.cvtColor(reference, cv2.COLOR_BGR2GRAY)
    deadline = time.monotonic() + float(timeout)
    matches_in_a_row = 0
    while True:
        frame = sink.capture_frame()
        if not isinstance(frame, np.ndarray) or frame.ndim != 3:
            raise PcMacroError(
                f"{label} capture_frame must return a color frame array"
            )
        candidate = frame
        if roi is not None:
            x, y, width, height = roi
            if y + height > frame.shape[0] or x + width > frame.shape[1]:
                raise PcMacroError(
                    f"{label}.roi does not fit inside captured frame "
                    f"{frame.shape[1]}x{frame.shape[0]}"
                )
            candidate = frame[y : y + height, x : x + width]
        if candidate.shape[:2] != reference_gray.shape:
            raise PcMacroError(
                f"{label} captured region "
                f"{candidate.shape[1]}x{candidate.shape[0]} does not match "
                f"reference {reference_gray.shape[1]}x{reference_gray.shape[0]}"
            )
        candidate_gray = cv2.cvtColor(candidate, cv2.COLOR_BGR2GRAY)
        mse = compute_mse(candidate_gray, reference_gray)
        matches = (
            mse <= mse_threshold
            and compute_ssim(candidate_gray, reference_gray) >= ssim_threshold
        )
        if matches:
            matches_in_a_row += 1
            if matches_in_a_row >= consecutive_frames:
                return
        else:
            matches_in_a_row = 0
        if time.monotonic() >= deadline:
            raise PcMacroError(
                f"{label} timed out after {float(timeout):g}s waiting for "
                f"{reference_path}"
            )
        sleep(float(poll))


def _profile_path() -> Path:
    override = os.environ.get(PROFILE_OVERRIDE_ENV, "").strip()
    return Path(override).resolve() if override else PROFILE_PATH


def _wait_for_window_handle(
    finder: Callable[[], int],
    *,
    timeout_seconds: float = WINDOW_DISCOVERY_TIMEOUT_SECONDS,
    poll_seconds: float = WINDOW_DISCOVERY_POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    deadline = clock() + timeout_seconds
    last_error: PcMacroError | None = None
    while True:
        try:
            return finder()
        except PcMacroError as exc:
            last_error = exc
        if clock() >= deadline:
            raise PcMacroError(
                f"{last_error}; waited {timeout_seconds:g}s for the game window"
            ) from last_error
        sleep(poll_seconds)


def _enable_per_monitor_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        user32 = ctypes.windll.user32
        setter = getattr(user32, "SetProcessDpiAwarenessContext", None)
        if setter is not None:
            setter.argtypes = [ctypes.c_void_p]
            setter.restype = ctypes.c_int
            if setter(ctypes.c_void_p(-4)):
                return
    except (AttributeError, OSError):
        pass
    try:
        shcore = ctypes.windll.shcore
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        pass


def load_profiles() -> Mapping[str, Any]:
    path = _profile_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise PcMacroError(f"cannot read PC macro profile {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise PcMacroError(f"invalid PC macro profile JSON {path}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("profiles"), dict):
        raise PcMacroError("PC macro profile must contain a profiles object")
    return payload["profiles"]


def _require_section(section: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(section, Mapping):
        raise PcMacroError(f"{label} must be an object")
    if section.get("verified") is not True:
        if os.environ.get(ALLOW_UNVERIFIED_ENV) != "1":
            raise PcMacroError(
                f"{label} is not runtime-verified; calibrate it in a controlled "
                "session, then either set verified=true in an override profile "
                f"({PROFILE_OVERRIDE_ENV}) or explicitly set "
                f"{ALLOW_UNVERIFIED_ENV}=1 while supervising calibration"
            )
    return section


def _normalize_key_name(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PcMacroError(f"{label}.name must be a non-empty string")
    name = value.strip().upper()
    aliases = {
        "ESC": "ESCAPE",
        "RETURN": "ENTER",
    }
    name = aliases.get(name, name)
    allowed = {
        "UP",
        "DOWN",
        "LEFT",
        "RIGHT",
        "ENTER",
        "ESCAPE",
        "SPACE",
        "TAB",
        "Z",
        "X",
        "C",
        "F2",
        "F5",
        "F8",
    }
    if name not in allowed:
        raise PcMacroError(
            f"{label}.name {value!r} is not in the safe macro key allowlist"
        )
    return name


def _normalize_client_position(value: Any, label: str) -> tuple[float, float]:
    if (
        not isinstance(value, list)
        or len(value) != 2
        or any(
            not isinstance(item, (int, float)) or isinstance(item, bool)
            for item in value
        )
    ):
        raise PcMacroError(f"{label}.at must be a [x, y] numeric pair")
    normalized_x = float(value[0])
    normalized_y = float(value[1])
    if not (0.0 <= normalized_x <= 1.0 and 0.0 <= normalized_y <= 1.0):
        raise PcMacroError(
            f"{label}.at must stay within the normalized client area 0..1"
        )
    return normalized_x, normalized_y


def _invoke_input_action(
    method: Callable[..., Any],
    args: tuple[Any, ...],
    before_input: Callable[[], None] | None,
) -> None:
    if before_input is None:
        method(*args)
        return
    try:
        parameters = inspect.signature(method).parameters
    except (TypeError, ValueError):
        parameters = {}
    accepts_hook = "before_input" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )
    if accepts_hook:
        method(*args, before_input=before_input)
    else:
        before_input()
        method(*args)


def execute_steps(
    steps: Sequence[Mapping[str, Any]],
    *,
    sink: KeySink,
    sleep: Callable[[float], None] = time.sleep,
    event_callback: Callable[[str, str], None] | None = None,
    after_step: Callable[[int, Mapping[str, Any]], None] | None = None,
) -> None:
    if not steps:
        raise PcMacroError("macro step list must not be empty")
    for index, step in enumerate(steps):
        label = str(step.get("label") or f"step {index + 1}")
        d2_event = step.get("d2_event")
        before_input: Callable[[], None] | None = None
        if (
            isinstance(d2_event, str)
            and d2_event.strip()
            and event_callback is not None
        ):
            # D2 clock must start at trigger-input delivery, after cursor
            # placement and the pointer-settle delay, identically for key and
            # click actions. Falls back to stamping just before the sink call
            # for third-party sinks that do not expose before_input.
            event_name = d2_event.strip()
            event_label = label

            def stamp_input(
                _event: str = event_name, _label: str = event_label
            ) -> None:
                if event_callback is not None:
                    event_callback(_event, _label)

            before_input = stamp_input
        action = step.get("action")
        if action == "key":
            key_name = _normalize_key_name(step.get("name"), label)
            sink.ensure_ready()
            _invoke_input_action(sink.send_key, (key_name,), before_input)
        elif action == "click":
            normalized_x, normalized_y = _normalize_client_position(
                step.get("at"), label
            )
            sink.ensure_ready()
            _invoke_input_action(
                sink.click, (normalized_x, normalized_y), before_input
            )
        elif action == "right_click":
            sink.ensure_ready()
            _invoke_input_action(sink.right_click, (), before_input)
        elif action == "sleep":
            seconds = step.get("seconds")
            if (
                not isinstance(seconds, (int, float))
                or isinstance(seconds, bool)
                or not math.isfinite(float(seconds))
                or float(seconds) < 0.0
            ):
                raise PcMacroError(
                    f"{label}.seconds must be a finite number >= 0"
                )
            sleep(float(seconds))
        elif action == "wait_for_reference":
            _wait_for_reference(sink, step, label, sleep)
        else:
            raise PcMacroError(f"{label} has unknown action {action!r}")
        if after_step is not None:
            after_step(index, step)


def d2_event_callback_from_environment() -> (
    Callable[[str, str], None] | None
):
    """Build the D2 event recorder configured through the environment."""
    raw_path = os.environ.get("IMB_D2_EVENT_FILE", "").strip()
    if not raw_path:
        return None
    path = Path(raw_path)

    def record_event(event_name: str, label: str) -> None:
        if path.exists():
            return
        payload = {
            "event": event_name,
            "label": label,
            "monotonic_ns": time.monotonic_ns(),
        }
        temporary = path.with_name(path.name + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temporary.replace(path)
        except OSError as exc:
            raise PcMacroError(
                f"cannot record D2 event to {path}: {exc}"
            ) from exc

    return record_event


def _engine_section(engine_id: str) -> Mapping[str, Any]:
    if not engine_id.strip():
        raise PcMacroError("IMB_ENGINE_ID is not set")
    profiles = load_profiles()
    section = profiles.get(engine_id)
    if not isinstance(section, Mapping):
        raise PcMacroError(
            f"no PC macro profile for engine {engine_id!r}; available: "
            + ", ".join(sorted(profiles))
        )
    return section


def _run_once(profile_key: str) -> None:
    engine_id = os.environ.get("IMB_ENGINE_ID", "")
    section = _require_section(
        _engine_section(engine_id).get(profile_key),
        f"{engine_id}/{profile_key}",
    )
    steps = section.get("steps")
    if not isinstance(steps, list):
        raise PcMacroError(f"{engine_id}/{profile_key}.steps must be an array")
    sink = WindowsKeySink.from_environment()
    sink.ensure_ready()
    execute_steps(
        steps,
        sink=sink,
        event_callback=d2_event_callback_from_environment(),
    )


def _run_loop(profile_key: str) -> None:
    engine_id = os.environ.get("IMB_ENGINE_ID", "")
    section = _require_section(
        _engine_section(engine_id).get(profile_key),
        f"{engine_id}/{profile_key}",
    )
    steps = section.get("steps")
    period = section.get("period_seconds")
    if not isinstance(steps, list):
        raise PcMacroError(f"{engine_id}/{profile_key}.steps must be an array")
    if (
        not isinstance(period, (int, float))
        or isinstance(period, bool)
        or not math.isfinite(float(period))
        or float(period) <= 0.0
    ):
        raise PcMacroError(
            f"{engine_id}/{profile_key}.period_seconds must be > 0"
        )
    sink = WindowsKeySink.from_environment()
    deadline = time.monotonic()
    event_callback = d2_event_callback_from_environment()
    while True:
        started = time.monotonic()
        execute_steps(
            steps,
            sink=sink,
            event_callback=event_callback,
        )
        elapsed = time.monotonic() - started
        if elapsed > float(period):
            raise PcMacroError(
                f"{profile_key} cycle took {elapsed:.3f}s, exceeding "
                f"the fixed {float(period):.3f}s period"
            )
        deadline += float(period)
        time.sleep(max(0.0, deadline - time.monotonic()))


class WindowsKeySink:
    def __init__(
        self,
        process_id: int,
        expected_width: int,
        expected_height: int,
    ) -> None:
        if os.name != "nt":
            raise PcMacroError("PC interaction macros require Windows")
        _enable_per_monitor_dpi_awareness()
        if process_id <= 0:
            raise PcMacroError("IMB_PROCESS_ID must be a positive integer")
        if expected_width <= 0 or expected_height <= 0:
            raise PcMacroError("configured window size must be positive")
        self.process_id = process_id
        self.expected_width = expected_width
        self.expected_height = expected_height
        self.user32 = ctypes.windll.user32
        from ctypes import wintypes

        self.user32.GetForegroundWindow.restype = wintypes.HWND
        self.user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        self.user32.SetForegroundWindow.restype = wintypes.BOOL
        self.user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user32.BringWindowToTop.argtypes = [wintypes.HWND]
        self.user32.AttachThreadInput.argtypes = [
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.BOOL,
        ]
        self.user32.GetClientRect.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.RECT),
        ]
        self.user32.GetClientRect.restype = wintypes.BOOL
        self.user32.ClientToScreen.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.POINT),
        ]
        self.user32.ClientToScreen.restype = wintypes.BOOL
        self.user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        self.user32.SetCursorPos.restype = wintypes.BOOL
        self.user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self.user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        self.user32.IsWindowVisible.argtypes = [wintypes.HWND]
        self.user32.IsWindowVisible.restype = wintypes.BOOL
        self.user32.IsWindow.argtypes = [wintypes.HWND]
        self.user32.IsWindow.restype = wintypes.BOOL
        self.user32.GetWindowTextW.argtypes = [
            wintypes.HWND,
            wintypes.LPWSTR,
            ctypes.c_int,
        ]
        self.user32.GetWindowTextW.restype = ctypes.c_int
        self.kernel32 = ctypes.windll.kernel32
        self.kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        self.kernel32.OpenProcess.restype = wintypes.HANDLE
        self.kernel32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self.kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.user32.EnumWindows.restype = wintypes.BOOL
        self.window_handle = _wait_for_window_handle(self._find_main_window)

    @classmethod
    def from_environment(cls) -> "WindowsKeySink":
        raw_process = os.environ.get("IMB_PROCESS_ID", "")
        raw_width = os.environ.get("IMB_WINDOW_WIDTH", "")
        raw_height = os.environ.get("IMB_WINDOW_HEIGHT", "")
        try:
            process_id = int(raw_process)
            width = int(raw_width)
            height = int(raw_height)
        except ValueError as exc:
            raise PcMacroError(
                "IMB_PROCESS_ID, IMB_WINDOW_WIDTH and IMB_WINDOW_HEIGHT "
                "must be integers"
            ) from exc
        return cls(process_id, width, height)

    def _find_main_window(self) -> int:
        from ctypes import wintypes

        candidates: list[tuple[int, int, int]] = []
        callback_type = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
        )

        def callback(hwnd: int, _lparam: int) -> bool:
            process_id = wintypes.DWORD()
            self.user32.GetWindowThreadProcessId(
                wintypes.HWND(hwnd), ctypes.byref(process_id)
            )
            if process_id.value != self.process_id:
                return True
            if not self.user32.IsWindowVisible(wintypes.HWND(hwnd)):
                return True
            rect = wintypes.RECT()
            if not self.user32.GetClientRect(
                wintypes.HWND(hwnd), ctypes.byref(rect)
            ):
                return True
            width = rect.right - rect.left
            height = rect.bottom - rect.top
            if width > 0 and height > 0:
                candidates.append((width * height, hwnd, width))
            return True

        self.user32.EnumWindows(callback_type(callback), 0)
        if not candidates:
            raise PcMacroError(
                f"no visible top-level window found for PID {self.process_id}"
            )
        _, handle, _ = max(candidates, key=lambda item: item[0])
        return int(handle)

    def _process_exit_code(self) -> int | None:
        """Return the target process exit code, or ``None`` while still running."""
        from ctypes import wintypes

        process_query_limited_information = 0x1000
        still_active = 259
        handle = self.kernel32.OpenProcess(
            process_query_limited_information, False, self.process_id
        )
        if not handle:
            return -1
        try:
            code = wintypes.DWORD()
            if not self.kernel32.GetExitCodeProcess(
                handle, ctypes.byref(code)
            ):
                return -1
            return None if code.value == still_active else int(code.value)
        finally:
            self.kernel32.CloseHandle(handle)

    def _foreground_description(self) -> str:
        from ctypes import wintypes

        foreground = self.user32.GetForegroundWindow()
        if not foreground:
            return "none"
        process_id = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(
            foreground, ctypes.byref(process_id)
        )
        title = ctypes.create_unicode_buffer(256)
        self.user32.GetWindowTextW(foreground, title, 256)
        name = "?"
        try:
            import psutil

            name = psutil.Process(process_id.value).name()
        except Exception:  # noqa: BLE001 - best-effort diagnostics only
            pass
        return (
            f"pid={process_id.value} name={name} title={title.value!r}"
        )

    def _client_size(self) -> tuple[int, int]:
        from ctypes import wintypes

        rect = wintypes.RECT()
        if not self.user32.GetClientRect(
            wintypes.HWND(self.window_handle), ctypes.byref(rect)
        ):
            raise PcMacroError("GetClientRect failed for target window")
        return rect.right - rect.left, rect.bottom - rect.top

    def _make_foreground(self) -> None:
        from ctypes import wintypes

        handle = wintypes.HWND(self.window_handle)
        for _attempt in range(3):
            self.user32.ShowWindow(handle, 9)
            self.user32.BringWindowToTop(handle)
            self.user32.SetForegroundWindow(handle)
            time.sleep(0.05)
            if self.user32.GetForegroundWindow() == self.window_handle:
                return
            foreground = self.user32.GetForegroundWindow()
            foreground_pid = wintypes.DWORD()
            foreground_tid = self.user32.GetWindowThreadProcessId(
                foreground, ctypes.byref(foreground_pid)
            )
            current_tid = ctypes.windll.kernel32.GetCurrentThreadId()
            attached = bool(
                foreground_tid
                and self.user32.AttachThreadInput(
                    current_tid, foreground_tid, True
                )
            )
            try:
                self.user32.ShowWindow(handle, 9)
                self.user32.BringWindowToTop(handle)
                self.user32.SetForegroundWindow(handle)
            finally:
                if attached:
                    self.user32.AttachThreadInput(
                        current_tid, foreground_tid, False
                    )
            time.sleep(0.1)
            if self.user32.GetForegroundWindow() == self.window_handle:
                return

    def ensure_ready(self) -> None:
        from ctypes import wintypes

        if not self.user32.IsWindow(wintypes.HWND(self.window_handle)):
            raise PcMacroError(
                "target window handle is no longer valid (window destroyed "
                "before input)"
            )
        exit_code = self._process_exit_code()
        if exit_code is not None:
            raise PcMacroError(
                "target process exited before input was sent "
                f"(pid {self.process_id}, exit code {exit_code})"
            )
        width, height = self._client_size()
        if (width, height) != (
            self.expected_width,
            self.expected_height,
        ):
            raise PcMacroError(
                f"target client area is {width}x{height}; expected "
                f"{self.expected_width}x{self.expected_height}. Resize the "
                "game window before running the macro; no input was sent."
            )
        if self.user32.GetForegroundWindow() != self.window_handle:
            self._make_foreground()
        if self.user32.GetForegroundWindow() != self.window_handle:
            raise PcMacroError(
                "target window cannot be made foreground; refusing to send "
                "input to another application (foreground is "
                f"{self._foreground_description()})"
            )

    def send_key(
        self,
        name: str,
        *,
        before_input: Callable[[], None] | None = None,
    ) -> None:
        from ctypes import wintypes

        self.ensure_ready()
        virtual_keys = {
            "UP": 0x26,
            "DOWN": 0x28,
            "LEFT": 0x25,
            "RIGHT": 0x27,
            "ENTER": 0x0D,
            "ESCAPE": 0x1B,
            "SPACE": 0x20,
            "TAB": 0x09,
            "Z": 0x5A,
            "X": 0x58,
            "C": 0x43,
            "F2": 0x71,
            "F5": 0x74,
            "F8": 0x77,
        }
        virtual_key = virtual_keys[name]
        scan_codes = {
            "UP": 0x48,
            "DOWN": 0x50,
            "LEFT": 0x4B,
            "RIGHT": 0x4D,
            "ENTER": 0x1C,
            "ESCAPE": 0x01,
            "SPACE": 0x39,
            "TAB": 0x0F,
            "Z": 0x2C,
            "X": 0x2D,
            "C": 0x2E,
            "F2": 0x3C,
            "F5": 0x3F,
            "F8": 0x42,
        }
        extended = name in {"UP", "DOWN", "LEFT", "RIGHT"}
        scan_code = scan_codes[name]
        if os.environ.get("IMB_ENGINE_ID") in {
            "wolf_original",
            "lwsmf_steam_original",
        }:
            # Shipped WOLF runtimes read DirectInput-style key state, so
            # injected keybd_event strokes are required (WM_KEYDOWN posts are
            # insufficient for confirm keys). Rebuilt front-ends are the
            # opposite.
            keybd_event = self.user32.keybd_event
            keybd_event.argtypes = [
                wintypes.BYTE,
                wintypes.BYTE,
                wintypes.DWORD,
                ctypes.c_void_p,
            ]
            flags = 0x0001 if extended else 0
            if before_input is not None:
                before_input()
            keybd_event(virtual_key, scan_code, flags, 0)
            time.sleep(0.05)
            keybd_event(virtual_key, scan_code, flags | 0x0002, 0)
            time.sleep(0.05)
            return
        down_lparam = 1 | (scan_code << 16)
        if extended:
            down_lparam |= 0x01000000
        up_lparam = down_lparam | (1 << 30) | (1 << 31)
        post_message = self.user32.PostMessageW
        post_message.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        post_message.restype = wintypes.BOOL
        if before_input is not None:
            before_input()
        if not post_message(
            wintypes.HWND(self.window_handle), 0x0100, virtual_key, down_lparam
        ):
            raise PcMacroError(f"PostMessage failed for key down {name}")
        time.sleep(0.04)
        if not post_message(
            wintypes.HWND(self.window_handle), 0x0101, virtual_key, up_lparam
        ):
            raise PcMacroError(f"PostMessage failed for key up {name}")
        time.sleep(0.04)

    def click(
        self,
        normalized_x: float,
        normalized_y: float,
        *,
        before_input: Callable[[], None] | None = None,
    ) -> None:
        from ctypes import wintypes

        self.ensure_ready()
        point = wintypes.POINT(0, 0)
        if not self.user32.ClientToScreen(
            wintypes.HWND(self.window_handle), ctypes.byref(point)
        ):
            raise PcMacroError("ClientToScreen failed for target window")
        pixel_x = point.x + int(round(normalized_x * self.expected_width))
        pixel_y = point.y + int(round(normalized_y * self.expected_height))
        if not self.user32.SetCursorPos(pixel_x, pixel_y):
            raise PcMacroError(
                f"SetCursorPos failed for ({pixel_x}, {pixel_y})"
            )
        # WOLF RPG Editor polls the pointer position slowly; pressing the
        # button in the same tick as SetCursorPos clicks the previous location.
        time.sleep(0.25)
        if before_input is not None:
            before_input()
        self.user32.mouse_event(0x0002, 0, 0, 0, 0)
        time.sleep(0.03)
        self.user32.mouse_event(0x0004, 0, 0, 0, 0)
        time.sleep(0.05)

    def capture_frame(self) -> Any:
        from scripts.pc.window_capture import WindowFrameCapture

        with WindowFrameCapture(
            self.window_handle,
            self.expected_width,
            self.expected_height,
        ) as capture:
            return capture.grab().copy()

    def right_click(
        self, *, before_input: Callable[[], None] | None = None
    ) -> None:
        self.ensure_ready()
        if before_input is not None:
            before_input()
        self.user32.mouse_event(0x0008, 0, 0, 0, 0)
        time.sleep(0.03)
        self.user32.mouse_event(0x0010, 0, 0, 0, 0)
        time.sleep(0.05)


def main_for_script(kind: str, profile_key: str) -> int:
    try:
        if kind == "prepare":
            workload_id = os.environ.get("IMB_WORKLOAD_ID", "")
            _run_once(f"{workload_id}_prepare")
        else:
            _run_loop(profile_key)
    except PcMacroError as exc:
        print(f"PC macro failed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("PC macro interrupted", file=sys.stderr)
        return 130
    return 0
