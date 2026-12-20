from __future__ import annotations

import json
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
from scripts.pc.detect_tti import Roi
from scripts.pc.latency_capture import (
    D2ReferenceSettings,
    D2WorkloadSettings,
    LatencyCaptureError,
    PcD2Settings,
    WindowLatencyRecorder,
    load_d2_reference_settings,
    load_d2_workload_settings,
    read_d2_event_timestamp_ns,
)
from scripts.pc.run_pc_bench import (
    _resolve_d2_settings,
    _split_display_adapters,
)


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


def test_pc_profiles_declare_d2_markers_for_every_measured_workload() -> None:
    profiles = load_profiles()
    for engine_id in ("wolf_original", "imouto_life_monochrome"):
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
    recorder = WindowLatencyRecorder(_FakeCapture(frames), settings)  # type: ignore[arg-type]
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
    assert recorder.frames_examined >= 5
    assert recorder.measured_fps is not None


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
