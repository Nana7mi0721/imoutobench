from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from fixtures.macros.pc_macro_common import (
    d2_event_callback_from_environment,
    execute_steps as execute_pc_steps,
    load_profiles,
)
from scripts.pc.detect_tti import (
    Roi,
    StableFrameNotFoundError,
    TtiDetectionError,
    _frame_timestamp_ms,
    detect_first_rendered_frame,
)
from scripts.pc.latency_capture import (
    D2Detection,
    D2ReferenceSettings,
    D2WorkloadSettings,
    LatencyCaptureError,
    PcD2Settings,
    WindowLatencyRecorder,
    capture_d2_latency,
    load_d2_reference_settings,
    load_d2_workload_settings,
    read_d2_event_timestamp_ns,
    start_cold_start_tti_capture,
)
from scripts.pc.run_pc_bench import (
    _resolve_d2_settings,
    _split_display_adapters,
)
from scripts.pc.window_capture import WindowRect


def test_timer_resolution_treats_zero_begin_result_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.pc.latency_capture as latency_capture_module

    events: list[tuple[str, int]] = []

    class _FakeApiFunction:
        argtypes: object = None
        restype: object = None

        def __init__(self, name: str) -> None:
            self.name = name

        def __call__(self, period: int) -> int:
            events.append((self.name, period))
            return 0

    class _FakeWinmm:
        timeBeginPeriod = _FakeApiFunction("begin")
        timeEndPeriod = _FakeApiFunction("end")

    monkeypatch.setattr(
        latency_capture_module,
        "load_windows_dll",
        lambda name: _FakeWinmm(),
    )

    with latency_capture_module._TimerResolution():
        assert events == [("begin", 1)]

    assert events == [("begin", 1), ("end", 1)]


class _PcSink:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.keys: list[str] = []
        self.clicks: list[tuple[float, float]] = []
        self.right_clicks = 0

    def ensure_ready(self) -> None:
        return None

    def send_key(self, name: str) -> None:
        self.keys.append(name)
        self.events.append(f"key:{name}")

    def click(self, normalized_x: float, normalized_y: float) -> None:
        self.clicks.append((normalized_x, normalized_y))
        self.events.append("click")

    def right_click(self) -> None:
        self.right_clicks += 1
        self.events.append("right_click")


class _FakeCapture:
    """Frame source used to drive the recorder without a real window."""

    def __init__(self, frames: list[np.ndarray]) -> None:
        self._frames = frames
        self._index = 0

    def grab(self) -> np.ndarray:
        frame = self._frames[min(self._index, len(self._frames) - 1)]
        self._index += 1
        return frame


def test_reference_detector_can_use_variable_rate_container_timestamps() -> None:
    class _TimestampCapture:
        def get(self, property_id: int) -> float:
            assert property_id == cv2.CAP_PROP_POS_MSEC
            return 275.0

    capture = _TimestampCapture()
    assert _frame_timestamp_ms(
        capture,  # type: ignore[arg-type]
        20,
        60.0,
        prefer_container_timestamps=True,
    ) == pytest.approx(275.0)
    assert _frame_timestamp_ms(
        capture,  # type: ignore[arg-type]
        20,
        60.0,
    ) == pytest.approx(333.333, abs=1e-3)


def test_pc_profiles_declare_d2_markers_for_every_measured_workload() -> None:
    profiles = load_profiles()
    for engine_id in (
        "wolf_original",
        "imouto_life_monochrome",
        "lwsmf",
        "lwsmf_steam_original",
    ):
        engine = profiles[engine_id]
        for workload_id in ("S2_prepare", "S3a_prepare"):
            steps = engine[workload_id]["steps"]
            events = [
                step.get("d2_event")
                for step in steps
                if step.get("d2_event")
            ]
            assert events == ["save_load"], (engine_id, workload_id)
        night_steps = engine["S3b_prepare"]["steps"]
        night_events = [
            step.get("d2_event")
            for step in night_steps
            if step.get("d2_event")
        ]
        assert night_events == ["night_ui_open"], engine_id


def test_pc_macro_records_d2_event_before_the_triggering_action() -> None:
    sink = _PcSink()
    recorded: list[tuple[str, str]] = []

    def callback(event_name: str, label: str) -> None:
        recorded.append((event_name, label))
        sink.events.append(f"event:{event_name}")

    execute_pc_steps(
        [
            {"action": "sleep", "seconds": 0.0, "label": "settle"},
            {
                "action": "key",
                "name": "ENTER",
                "d2_event": "save_load",
                "label": "confirm load",
            },
        ],
        sink=sink,
        event_callback=callback,
    )
    assert recorded == [("save_load", "confirm load")]
    assert sink.events == ["event:save_load", "key:ENTER"]


def test_pc_d2_event_file_round_trips_the_monotonic_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event_file = tmp_path / "d2_event.json"
    monkeypatch.setenv("IMB_D2_EVENT_FILE", str(event_file))
    callback = d2_event_callback_from_environment()
    assert callback is not None
    before = time.monotonic_ns()
    callback("save_load", "confirm load")
    payload = json.loads(event_file.read_text(encoding="utf-8"))
    assert payload["event"] == "save_load"
    assert payload["monotonic_ns"] >= before
    assert read_d2_event_timestamp_ns(event_file, "save_load") == payload[
        "monotonic_ns"
    ]
    with pytest.raises(LatencyCaptureError):
        read_d2_event_timestamp_ns(event_file, "night_ui_open")


def test_pc_d2_settings_parsing_rejects_invalid_payloads(
    tmp_path: Path,
) -> None:
    workload = load_d2_workload_settings(
        {
            "kind": "cold_start_tti",
            "record_seconds": 20.0,
            "consecutive_frames": 3,
        },
        "workloads[0].d2",
    )
    assert workload == D2WorkloadSettings(
        kind="cold_start_tti", record_seconds=20.0, consecutive_frames=3
    )
    with pytest.raises(LatencyCaptureError):
        load_d2_workload_settings({"kind": "bogus"}, "workloads[0].d2")
    with pytest.raises(LatencyCaptureError):
        load_d2_workload_settings(
            {"kind": "save_load", "record_seconds": 0.0}, "workloads[0].d2"
        )

    reference = load_d2_reference_settings(
        {
            "reference_image": "reference.png",
            "roi": {"x": 1, "y": 2, "width": 3, "height": 4},
            "mse_threshold": 100.0,
            "ssim_threshold": 0.98,
        },
        "targets[0].d2_reference_overrides.S1",
        tmp_path,
    )
    assert reference is not None
    assert reference.reference_image == (tmp_path / "reference.png").resolve()
    assert reference.roi == Roi(1, 2, 3, 4)
    with pytest.raises(LatencyCaptureError):
        load_d2_reference_settings(
            {"reference_image": ""}, "targets[0].d2_reference_overrides.S1", tmp_path
        )
    with pytest.raises(LatencyCaptureError):
        load_d2_reference_settings(
            {
                "reference_image": "reference.png",
                "roi": {"x": 0, "y": 0, "width": 0, "height": 4},
            },
            "targets[0].d2_reference_overrides.S1",
            tmp_path,
        )


def test_pc_latency_recorder_reports_the_first_stable_reference_run(
    tmp_path: Path,
) -> None:
    reference = np.zeros((60, 80, 3), dtype=np.uint8)
    reference[:, :40] = 200
    reference_path = tmp_path / "reference.png"
    cv2.imwrite(str(reference_path), reference)

    settings = PcD2Settings(
        kind="save_load",
        reference_image=reference_path,
        record_seconds=5.0,
        roi=None,
        mse_threshold=100.0,
        ssim_threshold=0.98,
        consecutive_frames=3,
    )
    frames = [
        np.zeros((60, 80, 3), dtype=np.uint8),
        np.zeros((60, 80, 3), dtype=np.uint8),
        reference.copy(),
        reference.copy(),
        reference.copy(),
        reference.copy(),
    ]

    class _FakeQpcClock:
        frequency_hz = 10_000_000

        def __init__(self) -> None:
            self.value = 1_000

        def now_ticks(self) -> int:
            self.value += 1_000
            return self.value

    recorder = WindowLatencyRecorder(
        _FakeCapture(frames),
        settings,
        qpc_clock=_FakeQpcClock(),  # type: ignore[arg-type]
    )
    recorder.start()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and recorder.detection is None:
        time.sleep(0.02)
    recorder.stop()
    detection = recorder.detection
    assert detection is not None
    assert detection.frame_index == 2
    assert detection.mse == pytest.approx(0.0, abs=1e-6)
    assert detection.ssim == pytest.approx(1.0, abs=1e-6)
    assert detection.qpc_ticks is not None
    assert detection.confirmation_monotonic_ns is not None
    assert detection.confirmation_monotonic_ns >= detection.monotonic_ns
    assert detection.confirmation_qpc_ticks is not None
    assert detection.confirmation_qpc_ticks > detection.qpc_ticks
    assert detection.qpc_frequency_hz == 10_000_000
    assert recorder.frames_examined >= 5
    assert recorder.measured_fps is not None


def test_cold_start_session_keeps_one_process_alive_after_tti(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.pc.latency_capture as latency_capture_module

    class _FakeProcess:
        pid = 4321

        def __init__(self) -> None:
            self.returncode: int | None = None
            self.terminated = False

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = 0

        def kill(self) -> None:
            self.terminate()

        def wait(self, timeout: float | None = None) -> int:
            return 0

    process = _FakeProcess()

    class _FakeQpcClock:
        frequency_hz = 10_000_000

        def __init__(self) -> None:
            self.value = 10_000

        def now_ticks(self) -> int:
            self.value += 1_000
            return self.value

    qpc_clock = _FakeQpcClock()

    class _FakeRecorder:
        def __init__(
            self, capture: object, settings: object, **kwargs: object
        ) -> None:
            clock = qpc_clock
            tti_ns = time.monotonic_ns() + 1_000_000_000
            self.detection = D2Detection(
                frame_index=1,
                monotonic_ns=tti_ns,
                mse=0.0,
                ssim=1.0,
                qpc_ticks=clock.now_ticks(),
                confirmation_monotonic_ns=tti_ns + 50_000_000,
                confirmation_qpc_ticks=clock.now_ticks(),
                qpc_frequency_hz=clock.frequency_hz,
            )
            self.error = None
            self.frames_examined = 4
            self.first_frame_monotonic_ns = tti_ns - 1_000_000
            self.detected_frame = None
            self.measured_fps = 60.0

        def start(self) -> None:
            return None

        def stop(self) -> None:
            return None

    class _FakeCapture:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class _FakeTimerResolution:
        def __enter__(self) -> "_FakeTimerResolution":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(
        latency_capture_module, "enable_dpi_awareness", lambda: None
    )
    monkeypatch.setattr(
        latency_capture_module.subprocess,
        "Popen",
        lambda *args, **kwargs: process,
    )
    monkeypatch.setattr(
        latency_capture_module,
        "_wait_for_window",
        lambda process, timeout: 100,
    )
    monkeypatch.setattr(
        latency_capture_module,
        "client_rect_on_screen",
        lambda handle: WindowRect(0, 0, 1024, 576),
    )
    monkeypatch.setattr(
        latency_capture_module,
        "move_window_client_to",
        lambda *args: None,
    )
    monkeypatch.setattr(
        latency_capture_module,
        "_park_cursor_outside",
        lambda rect: None,
    )
    monkeypatch.setattr(
        latency_capture_module, "WindowFrameCapture", _FakeCapture
    )
    monkeypatch.setattr(
        latency_capture_module, "WindowLatencyRecorder", _FakeRecorder
    )
    monkeypatch.setattr(
        latency_capture_module,
        "_TimerResolution",
        _FakeTimerResolution,
    )

    settings = PcD2Settings(
        kind="cold_start_tti",
        reference_image=tmp_path / "reference.png",
        record_seconds=20.0,
        roi=None,
        mse_threshold=100.0,
        ssim_threshold=0.98,
        consecutive_frames=3,
    )
    session = start_cold_start_tti_capture(
        settings=settings,
        target_command=["Game.exe"],
        target_cwd=tmp_path,
        window_timeout_seconds=60.0,
        detection_timeout_seconds=20.0,
        expected_client_size=(1024, 576),
        output_dir=tmp_path / "out",
        qpc_clock=qpc_clock,  # type: ignore[arg-type]
    )

    assert session.process is process
    assert session.check_detection() is session.detection
    capture = session.finish_detection()
    assert capture.kind == "cold_start_tti"
    assert capture.latency_ms is not None
    assert not process.terminated

    session.close()
    assert process.terminated


def test_pc_d2_settings_resolution_requires_an_engine_reference() -> None:
    target = _FakeTarget()
    workload = _FakeWorkload()
    with pytest.raises(Exception):
        _resolve_d2_settings(target, workload)
    target.d2_reference_overrides = {
        "S2": D2ReferenceSettings(
            reference_image=Path("reference.png"),
            roi=None,
            mse_threshold=100.0,
            ssim_threshold=0.98,
        )
    }
    settings = _resolve_d2_settings(target, workload)
    assert settings is not None
    assert settings.kind == "save_load"
    assert settings.reference_image == Path("reference.png")


def test_capture_d2_latency_passes_target_env_to_target_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.pc.latency_capture as latency_capture_module

    captured: dict[str, object] = {}

    class _FakeProcess:
        pid = 4321
        returncode = None

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def fake_popen(command: object, **kwargs: object) -> _FakeProcess:
        captured["command"] = list(command)  # type: ignore[arg-type]
        captured["kwargs"] = kwargs
        return _FakeProcess()

    class _FakeRecorder:
        def __init__(
            self, capture: object, settings: object, **kwargs: object
        ) -> None:
            timestamp_ns = time.monotonic_ns()
            self.detection = D2Detection(
                frame_index=0,
                monotonic_ns=timestamp_ns,
                mse=0.0,
                ssim=1.0,
            )
            self.error = None
            self.frames_examined = 1
            self.first_frame_monotonic_ns = timestamp_ns - 1_000_000
            self.detected_frame = None
            self.measured_fps = 60.0

        def start(self) -> None:
            return None

        def stop(self) -> None:
            return None

    class _FakeCapture:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeTimerResolution:
        def __enter__(self) -> "_FakeTimerResolution":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(
        latency_capture_module, "enable_dpi_awareness", lambda: None
    )
    monkeypatch.setattr(
        latency_capture_module.subprocess, "Popen", fake_popen
    )
    monkeypatch.setattr(
        latency_capture_module,
        "_wait_for_window",
        lambda process, timeout: 100,
    )
    monkeypatch.setattr(
        latency_capture_module,
        "client_rect_on_screen",
        lambda handle: WindowRect(0, 0, 1024, 576),
    )
    monkeypatch.setattr(
        latency_capture_module,
        "move_window_client_to",
        lambda *args: None,
    )
    monkeypatch.setattr(
        latency_capture_module,
        "_park_cursor_outside",
        lambda rect: None,
    )
    monkeypatch.setattr(
        latency_capture_module, "WindowFrameCapture", _FakeCapture
    )
    monkeypatch.setattr(
        latency_capture_module, "WindowLatencyRecorder", _FakeRecorder
    )
    monkeypatch.setattr(
        latency_capture_module,
        "_TimerResolution",
        _FakeTimerResolution,
    )
    monkeypatch.setenv("IMB_PARENT_ONLY", "parent-value")
    monkeypatch.setenv("LWSMF_SAVE_DIR", "parent-save-dir")

    settings = PcD2Settings(
        kind="cold_start_tti",
        reference_image=tmp_path / "reference.png",
        record_seconds=5.0,
        roi=None,
        mse_threshold=100.0,
        ssim_threshold=0.98,
        consecutive_frames=3,
    )
    capture = capture_d2_latency(
        kind="cold_start_tti",
        settings=settings,
        target_command=["Lwsmf.exe"],
        target_cwd=tmp_path,
        target_env={
            "LWSMF_SAVE_DIR": "C:/BenchSaves/lwsmf",
            "IMB_TARGET_ONLY": "1",
        },
        prepare_command=None,
        prepare_environment_factory=None,
        event_file=tmp_path / "d2_event.json",
        event_name="cold_start_tti",
        window_timeout_seconds=1.0,
        detection_timeout_seconds=1.0,
        expected_client_size=(1024, 576),
        output_dir=tmp_path / "out",
    )
    assert capture.kind == "cold_start_tti"
    assert capture.latency_ms is not None
    assert capture.latency_ms >= 0.0

    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    environment = kwargs["env"]
    assert isinstance(environment, dict)
    assert environment["IMB_PARENT_ONLY"] == "parent-value"
    assert environment["LWSMF_SAVE_DIR"] == "C:/BenchSaves/lwsmf"
    assert environment["IMB_TARGET_ONLY"] == "1"
    assert "PATH" in environment
    assert kwargs["cwd"] == str(tmp_path)


def test_capture_d2_latency_reports_and_persists_hook_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.pc.latency_capture as latency_capture_module

    hook_stdout = "hook stdout detail\n"
    hook_stderr = (
        "PC macro failed: target window cannot be made foreground; "
        "refusing to send input to another application\n"
    )
    output_dir = tmp_path / "out"
    hook_calls: list[dict[str, object]] = []

    class _FakeProcess:
        pid = 4321
        returncode = None

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def fake_popen(command: object, **kwargs: object) -> _FakeProcess:
        return _FakeProcess()

    def fake_run(command: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        hook_calls.append(dict(kwargs))
        return subprocess.CompletedProcess(
            list(command),  # type: ignore[arg-type]
            1,
            stdout=hook_stdout,
            stderr=hook_stderr,
        )

    class _FakeRecorder:
        def __init__(
            self, capture: object, settings: object, **kwargs: object
        ) -> None:
            self.detection = None
            self.error = None
            self.frames_examined = 0
            self.first_frame_monotonic_ns = None
            self.detected_frame = None
            self.measured_fps = None

        def start(self) -> None:
            return None

        def stop(self) -> None:
            return None

    class _FakeCapture:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeTimerResolution:
        def __enter__(self) -> "_FakeTimerResolution":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(
        latency_capture_module, "enable_dpi_awareness", lambda: None
    )
    monkeypatch.setattr(
        latency_capture_module.subprocess, "Popen", fake_popen
    )
    monkeypatch.setattr(latency_capture_module.subprocess, "run", fake_run)
    monkeypatch.setattr(
        latency_capture_module,
        "_wait_for_window",
        lambda process, timeout: 100,
    )
    monkeypatch.setattr(
        latency_capture_module,
        "client_rect_on_screen",
        lambda handle: WindowRect(0, 0, 1024, 576),
    )
    monkeypatch.setattr(
        latency_capture_module,
        "move_window_client_to",
        lambda *args: None,
    )
    monkeypatch.setattr(
        latency_capture_module,
        "_park_cursor_outside",
        lambda rect: None,
    )
    monkeypatch.setattr(
        latency_capture_module, "WindowFrameCapture", _FakeCapture
    )
    monkeypatch.setattr(
        latency_capture_module, "WindowLatencyRecorder", _FakeRecorder
    )
    monkeypatch.setattr(
        latency_capture_module,
        "_TimerResolution",
        _FakeTimerResolution,
    )

    settings = PcD2Settings(
        kind="save_load",
        reference_image=tmp_path / "reference.png",
        record_seconds=5.0,
        roi=None,
        mse_threshold=100.0,
        ssim_threshold=0.98,
        consecutive_frames=3,
    )
    with pytest.raises(LatencyCaptureError) as exc_info:
        capture_d2_latency(
            kind="save_load",
            settings=settings,
            target_command=["Game.exe"],
            target_cwd=tmp_path,
            prepare_command=["python", "hook.py"],
            prepare_environment_factory=lambda pid: {"IMB_PID": str(pid)},
            event_file=tmp_path / "d2_event.json",
            event_name="save_load",
            window_timeout_seconds=1.0,
            detection_timeout_seconds=1.0,
            expected_client_size=(1024, 576),
            output_dir=output_dir,
        )

    message = str(exc_info.value)
    assert "D2 hook script exited 1" in message
    assert "stderr:" in message
    assert "stdout:" in message
    assert hook_stderr in message
    assert hook_stdout in message
    assert message.index(hook_stderr) < message.index(hook_stdout)

    hook_log = output_dir / "d2_hook.log"
    assert hook_log.is_file()
    logged = hook_log.read_text(encoding="utf-8")
    assert "returncode: 1" in logged
    assert hook_stdout in logged
    assert hook_stderr in logged
    assert hook_calls and hook_calls[0]["capture_output"] is True


def test_pc_display_adapter_split_separates_virtual_adapters() -> None:
    rows: list[dict[str, Any]] = [
        {"Name": "GameViewer Virtual Display Adapter"},
        {"Name": "NVIDIA GeForce RTX 5060 Laptop GPU"},
        {"Name": "Microsoft Basic Render Driver"},
    ]
    physical, virtual = _split_display_adapters(rows)
    assert physical == ["NVIDIA GeForce RTX 5060 Laptop GPU"]
    assert virtual == [
        "GameViewer Virtual Display Adapter",
        "Microsoft Basic Render Driver",
    ]


class _FakeTarget:
    engine_id = "imouto_life_monochrome"
    d2_reference_overrides: dict[str, D2ReferenceSettings] = {}


class _FakeWorkload:
    workload_id = "S2"
    d2 = D2WorkloadSettings(
        kind="save_load", record_seconds=20.0, consecutive_frames=3
    )


def test_capture_d2_latency_timeout_saves_last_observed_frame(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import numpy as np
    import scripts.pc.latency_capture as latency_capture_module

    class _FakeProcess:
        pid = 4321
        returncode = None

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

    class _FakeRecorder:
        def __init__(
            self, capture: object, settings: object, **kwargs: object
        ) -> None:
            self.detection = None
            self.error = None
            self.frames_examined = 42
            self.first_frame_monotonic_ns = time.monotonic_ns()
            self.detected_frame = None
            self.measured_fps = 60.0

        def start(self) -> None:
            return None

        def stop(self) -> None:
            return None

    fake_img = np.full((8, 8, 3), 127, dtype=np.uint8)

    class _FakeCapture:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        def grab(self):
            return fake_img

        def close(self) -> None:
            return None

    class _FakeTimerResolution:
        def __enter__(self) -> "_FakeTimerResolution":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(
        latency_capture_module, "enable_dpi_awareness", lambda: None
    )
    monkeypatch.setattr(
        latency_capture_module.subprocess, "Popen", lambda *a, **k: _FakeProcess()
    )
    monkeypatch.setattr(
        latency_capture_module, "_wait_for_window", lambda process, timeout: 100
    )
    monkeypatch.setattr(
        latency_capture_module, "client_rect_on_screen",
        lambda handle: WindowRect(0, 0, 1024, 576),
    )
    monkeypatch.setattr(
        latency_capture_module, "move_window_client_to", lambda *args: None
    )
    monkeypatch.setattr(
        latency_capture_module, "make_window_topmost", lambda *args: None
    )
    monkeypatch.setattr(
        latency_capture_module, "_park_cursor_outside", lambda rect: None
    )
    monkeypatch.setattr(
        latency_capture_module, "WindowFrameCapture", _FakeCapture
    )
    monkeypatch.setattr(
        latency_capture_module, "WindowLatencyRecorder", _FakeRecorder
    )
    monkeypatch.setattr(
        latency_capture_module, "_TimerResolution", _FakeTimerResolution
    )

    settings = PcD2Settings(
        kind="night_ui_open",
        reference_image=tmp_path / "reference.png",
        record_seconds=5.0,
        roi=Roi(x=0, y=0, width=4, height=4),
        mse_threshold=100.0,
        ssim_threshold=0.98,
        consecutive_frames=3,
    )
    out_dir = tmp_path / "out"
    with pytest.raises(
        LatencyCaptureError,
        match="no 3-frame stable reference run was detected within 0.05s",
    ) as exc_info:
        capture_d2_latency(
            kind="night_ui_open",
            settings=settings,
            target_command=["Game.exe"],
            target_cwd=tmp_path,
            target_env=None,
            prepare_command=None,
            prepare_environment_factory=None,
            event_file=tmp_path / "d2_event.json",
            event_name="night_ui_open",
            window_timeout_seconds=1.0,
            detection_timeout_seconds=0.05,
            expected_client_size=(1024, 576),
            output_dir=out_dir,
        )
    failure_png = out_dir / "d2_failure_frame.png"
    assert failure_png.is_file()
    assert str(failure_png) in str(exc_info.value)
    loaded = cv2.imread(str(failure_png))
    assert loaded is not None and loaded.shape[:2] == (8, 8)


def _write_synthetic_cold_start_video(video_path: Path, *, all_black: bool = False) -> int:
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(video_path), fourcc, 10.0, (320, 144))
    assert writer.isOpened()
    engine_start = 15
    try:
        for index in range(25):
            if all_black:
                frame = np.zeros((144, 320, 3), dtype=np.uint8)
            elif index < 10:
                rng = np.random.default_rng(index)
                frame = rng.integers(80, 180, size=(144, 320, 3), dtype=np.uint8)
            elif index < engine_start:
                frame = np.zeros((144, 320, 3), dtype=np.uint8)
            else:
                frame = np.zeros((144, 320, 3), dtype=np.uint8)
                frame[20:124, 40:280] = 235
            writer.write(frame)
    finally:
        writer.release()
    return engine_start


def test_detect_first_rendered_frame_skips_launcher_and_transition(tmp_path: Path) -> None:
    video = tmp_path / "cold_start.mp4"
    engine_start = _write_synthetic_cold_start_video(video)
    result = detect_first_rendered_frame(video, consecutive_frames=3)
    assert result.detected_frame_index == engine_start
    assert result.latency_ms == pytest.approx(1500.0)
    assert result.std_luma >= 8.0
    assert result.nonblack_fraction >= 0.02

    shifted = detect_first_rendered_frame(video, consecutive_frames=3, event_start_ms=200.0)
    assert shifted.latency_ms == pytest.approx(1300.0)


def test_detect_first_rendered_frame_invalid_inputs_and_no_content(tmp_path: Path) -> None:
    video = tmp_path / "cold_start.mp4"
    _write_synthetic_cold_start_video(video)
    with pytest.raises(TtiDetectionError, match="consecutive_frames"):
        detect_first_rendered_frame(video, consecutive_frames=0)
    with pytest.raises(TtiDetectionError, match="event_start_ms"):
        detect_first_rendered_frame(video, event_start_ms=-1.0)

    black = tmp_path / "black.mp4"
    _write_synthetic_cold_start_video(black, all_black=True)
    with pytest.raises(StableFrameNotFoundError, match="non-black engine frame"):
        detect_first_rendered_frame(black)
