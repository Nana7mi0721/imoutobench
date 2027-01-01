from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

import cv2
import numpy as np
import pytest

import fixtures.macros.android_macro_common as android_macro_common
import fixtures.macros.pc_macro_common as pc_macro_common
from fixtures.macros.android_macro_common import (
    ACTIVE_VIEWPORT_PATTERN,
    AdbMacroClient,
    AndroidMacroError,
    LogicalDisplay,
    ReferenceCheck,
    _validate_png_payload,
    _validate_reference_check,
    d2_event_callback_from_environment,
    execute_steps,
    load_macro_profiles,
)
from scripts.pc.detect_tti import Roi
from fixtures.macros.pc_macro_common import (
    PcMacroError,
    WindowsKeySink,
    _enable_per_monitor_dpi_awareness,
    _wait_for_window_handle,
    execute_steps as execute_pc_steps,
    load_profiles,
    main_for_script,
)
from scripts.pc import calibrate_pc_references


class _AndroidRunner:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def shell(self, arguments: Sequence[str]) -> str:
        self.commands.append(list(arguments))
        return ""


class _DisplayClient(AdbMacroClient):
    def __init__(self, viewport: str) -> None:
        super().__init__("adb", "serial")
        self.viewport = viewport

    def shell(self, arguments: Sequence[str]) -> str:
        if list(arguments) == ["wm", "size"]:
            return "Physical size: 1440x3168\n"
        if list(arguments) == ["dumpsys", "input"]:
            return self.viewport
        raise AssertionError(f"unexpected shell command: {arguments}")


class _PcSink:
    def __init__(self) -> None:
        self.keys: list[str] = []
        self.ready_checks = 0
        self.clicks: list[tuple[float, float]] = []
        self.right_clicks = 0
        self.frames: list[np.ndarray] = []

    def ensure_ready(self) -> None:
        self.ready_checks += 1

    def send_key(self, name: str) -> None:
        self.keys.append(name)

    def click(self, normalized_x: float, normalized_y: float) -> None:
        self.clicks.append((normalized_x, normalized_y))

    def right_click(self) -> None:
        self.right_clicks += 1

    def capture_frame(self) -> np.ndarray:
        if not self.frames:
            raise AssertionError("unexpected frame capture")
        return self.frames.pop(0)


def test_android_macro_profiles_cover_both_engines_and_loop_periods() -> None:
    profiles = load_macro_profiles()

    assert set(profiles) == {
        "hbox_mv",
        "imouto_life_monochrome",
        "lwsmf",
        "lwsmf_unity",
        "lwsmf_hbox",
    }
    for profile in profiles.values():
        assert profile["orientation"] == "landscape"
        assert {"prepare", "s3a_loop", "s3b_loop"} <= set(profile)
        for loop_name in ("s3a_loop", "s3b_loop"):
            assert profile[loop_name]["period_seconds"] == pytest.approx(2.0)
        for section in (
            profile["prepare"],
            profile["s3a_loop"],
            profile["s3b_loop"],
        ):
            for step in section["steps"]:
                if step["action"] in {"tap", "long_press", "double_tap"}:
                    x, y = step["at"]
                    assert 0.0 <= x <= 1.0
                    assert 0.0 <= y <= 1.0
                if step["action"] == "two_finger_tap":
                    points = step["at"]
                    assert len(points) == 2
                    for x, y in points:
                        assert 0.0 <= x <= 1.0
                        assert 0.0 <= y <= 1.0
                if step["action"] == "long_press":
                    assert step["duration_ms"] > 0

    lwsmf = profiles["lwsmf"]
    assert "3168x1440" in lwsmf["note"]
    assert "double-tap" in lwsmf["note"]
    prepare_steps = lwsmf["prepare"]["steps"]
    assert any(
        step["action"] == "wait_for_reference"
        and step["checks"] == ["title"]
        for step in prepare_steps
    )
    assert any(
        step["action"] == "tap"
        and step.get("at") == pytest.approx([0.5, 0.5])
        for step in prepare_steps
    )
    assert any(
        step["action"] == "tap"
        and step.get("at") == pytest.approx([0.378788, 0.440972])
        for step in prepare_steps
    )
    assert [
        step.get("d2_event")
        for step in prepare_steps
        if step.get("d2_event")
    ] == ["save_load"]


def test_lwsmf_s3b_prepare_loads_late_night_slot_directly() -> None:
    profiles = load_macro_profiles()
    lwsmf = profiles["lwsmf"]
    assert "s3b_prepare" in lwsmf
    assert "s3b_prepare" in profiles["imouto_life_monochrome"]
    section = lwsmf["s3b_prepare"]
    assert section["post_checks"] == ["load_target"]
    steps = section["steps"]
    assert any(
        step["action"] == "tap"
        and step.get("at") == pytest.approx([0.378788, 0.440972])
        for step in steps
    )
    assert any(
        step["action"] == "tap"
        and step.get("at") == pytest.approx([0.434034, 0.59375])
        for step in steps
    )
    assert all(step["action"] != "wait_for_user" for step in steps)
    assert section["note"].strip()


def test_android_s3b_direct_load_runs_post_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reference_path = tmp_path / "late_night.png"
    _reference_image(reference_path, popup=True)
    screenshot_png = _reference_image(tmp_path / "screenshot.png", popup=False)
    profile = {
        "orientation": "landscape",
        "s3b_prepare": {
            "post_checks": ["load_target"],
            "steps": [{"action": "sleep", "seconds": 0.0}],
        },
    }
    monkeypatch.setattr(
        android_macro_common,
        "select_engine_profile",
        lambda engine_id: profile,
    )

    class FakeClient:
        @classmethod
        def from_environment(cls) -> "FakeClient":
            return cls()

        def display(self, orientation: str) -> LogicalDisplay:
            return LogicalDisplay(3168, 1440, 1, "landscape")

        def capture_screen_png(self) -> bytes:
            return screenshot_png

        def shell(self, arguments: Sequence[str]) -> str:
            return ""

    monkeypatch.setattr(android_macro_common, "AdbMacroClient", FakeClient)
    monkeypatch.setenv("IMB_ENGINE_ID", "lwsmf")
    monkeypatch.setenv("IMB_WORKLOAD_ID", "S3b")
    monkeypatch.delenv("IMB_D2_EVENT_FILE", raising=False)
    monkeypatch.setenv(
        "IMB_PREPARE_REFERENCE_CHECKS",
        json.dumps(
            {
                "load_target": {
                    "reference_image": str(reference_path),
                    "roi": {"x": 0, "y": 0, "width": 100, "height": 60},
                    "mse_threshold": 0.0,
                    "ssim_threshold": 0.99,
                }
            }
        ),
    )

    monkeypatch.setenv("IMB_S3B_DIRECT_LOAD", "0")
    android_macro_common.run_named_profile("s3b_prepare")

    monkeypatch.setenv("IMB_S3B_DIRECT_LOAD", "1")
    with pytest.raises(
        AndroidMacroError, match="load_target reference validation failed"
    ):
        android_macro_common.run_named_profile("s3b_prepare")


def test_android_display_parsing_and_normalized_tap() -> None:
    viewport = (
        "Viewport INTERNAL: displayId=0, orientation=1, "
        "logicalFrame=[0, 0, 3168, 1440], isActive=[1]\n"
    )
    assert ACTIVE_VIEWPORT_PATTERN.search(viewport)
    display = _DisplayClient(viewport).display("landscape")
    assert display.width == 3168
    assert display.height == 1440
    assert display.orientation_name == "landscape"
    assert display.to_pixels(0.5, 0.25) == (1584, 360)

    portrait_only = viewport.replace("orientation=1", "orientation=0").replace(
        "3168, 1440", "1440, 3168"
    )
    with pytest.raises(AndroidMacroError, match="requires landscape"):
        _DisplayClient(portrait_only).display("landscape")


def test_android_steps_execute_tap_key_and_sleep() -> None:
    runner = _AndroidRunner()
    sleeps: list[float] = []
    display = LogicalDisplay(
        width=3168,
        height=1440,
        orientation=1,
        orientation_name="landscape",
    )
    execute_steps(
        [
            {"action": "tap", "at": [0.25, 0.5]},
            {
                "action": "long_press",
                "at": [0.918561, 0.694444],
                "duration_ms": 800,
            },
            {"action": "sleep", "seconds": 0.1},
            {"action": "key", "name": "KEYCODE_BACK"},
        ],
        runner=runner,
        display=display,
        sleep=sleeps.append,
    )
    assert runner.commands == [
        ["input", "tap", "792", "720"],
        ["input", "swipe", "2910", "1000", "2910", "1000", "800"],
        ["input", "keyevent", "KEYCODE_BACK"],
    ]
    assert sleeps == [0.1]


def test_android_double_tap_runs_both_taps_in_one_remote_shell() -> None:
    runner = _AndroidRunner()
    display = LogicalDisplay(
        width=3168,
        height=1440,
        orientation=1,
        orientation_name="landscape",
    )
    execute_steps(
        [{"action": "double_tap", "at": [0.5, 0.5229]}],
        runner=runner,
        display=display,
    )
    assert runner.commands == [
        ["input tap 1584 753; sleep 0.1; input tap 1584 753"]
    ]


def test_android_two_finger_tap_uses_multi_touch_provider() -> None:
    runner = _AndroidRunner()
    display = LogicalDisplay(
        width=3168,
        height=1440,
        orientation=1,
        orientation_name="landscape",
    )

    class _Injector:
        def __init__(self) -> None:
            self.calls: list[
                tuple[list[tuple[int, int]], tuple[int, int]]
            ] = []

        def tap_points(
            self,
            points: Sequence[tuple[int, int]],
            screen_size: tuple[int, int],
        ) -> None:
            self.calls.append((list(points), screen_size))

    injector = _Injector()
    execute_steps(
        [
            {
                "action": "two_finger_tap",
                "at": [
                    [0.315657, 0.486111],
                    [0.631313, 0.486111],
                ],
            }
        ],
        runner=runner,
        display=display,
        multi_touch_provider=lambda: injector,
    )
    assert runner.commands == []
    assert injector.calls == [([(1000, 700), (2000, 700)], (3168, 1440))]


def test_android_two_finger_tap_validates_points_and_provider() -> None:
    runner = _AndroidRunner()
    display = LogicalDisplay(
        width=3168,
        height=1440,
        orientation=1,
        orientation_name="landscape",
    )
    with pytest.raises(AndroidMacroError, match="multi-touch injection"):
        execute_steps(
            [
                {
                    "action": "two_finger_tap",
                    "at": [[0.3, 0.5], [0.7, 0.5]],
                }
            ],
            runner=runner,
            display=display,
        )
    with pytest.raises(AndroidMacroError, match="two \\[x, y\\] points"):
        execute_steps(
            [{"action": "two_finger_tap", "at": [[0.3, 0.5]]}],
            runner=runner,
            display=display,
            multi_touch_provider=lambda: None,  # type: ignore[arg-type,return-value]
        )


def test_android_screenshot_png_validation_and_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image = np.zeros((16, 16, 3), dtype=np.uint8)
    ok, encoded = cv2.imencode(".png", image)
    assert ok
    valid_png = encoded.tobytes()
    truncated_png = valid_png[:-12]

    _validate_png_payload(valid_png)
    with pytest.raises(AndroidMacroError, match="truncated|missing IEND"):
        _validate_png_payload(truncated_png)

    payloads = iter((truncated_png, valid_png))
    calls = 0

    def fake_run(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        command = args[0]
        assert isinstance(command, list)
        assert command[-2:] == ["screencap", "-p"]
        return type(
            "Completed",
            (),
            {"returncode": 0, "stdout": next(payloads), "stderr": b""},
        )()

    monkeypatch.setattr(
        "fixtures.macros.android_macro_common.subprocess.run", fake_run
    )
    client = AdbMacroClient("adb", "serial")
    assert client.capture_screen_png() == valid_png
    assert calls == 2


def _reference_image(path: Path, *, popup: bool) -> bytes:
    image = np.zeros((60, 100, 3), dtype=np.uint8)
    if popup:
        cv2.rectangle(image, (20, 10), (80, 50), (255, 255, 255), -1)
    assert cv2.imwrite(str(path), image)
    ok, encoded = cv2.imencode(".png", image)
    assert ok
    return encoded.tobytes()


def test_android_conditional_recovery_popup_skips_when_absent_and_taps_when_present(
    tmp_path: Path,
) -> None:
    reference_path = tmp_path / "recovery.png"
    popup_png = _reference_image(reference_path, popup=True)
    clean_path = tmp_path / "clean.png"
    clean_png = _reference_image(clean_path, popup=False)
    check = ReferenceCheck(reference_path, Roi(0, 0, 100, 60), 0.0, 0.99)
    display = LogicalDisplay(3168, 1440, 1, "landscape")
    steps = [
        {
            "action": "tap_if_reference_matches",
            "check": "recovery_dialog",
            "at": [0.5, 0.5],
            "label": "close recovery dialog if visible",
        },
        {
            "action": "tap",
            "at": [0.25, 0.25],
            "label": "title continue",
        },
    ]

    without_popup = _AndroidRunner()
    execute_steps(
        steps,
        runner=without_popup,
        display=display,
        reference_checks={"recovery_dialog": check},
        screenshot_provider=lambda: clean_png,
    )
    assert without_popup.commands == [["input", "tap", "792", "360"]]

    with_popup = _AndroidRunner()
    execute_steps(
        steps,
        runner=with_popup,
        display=display,
        reference_checks={"recovery_dialog": check},
        screenshot_provider=lambda: popup_png,
    )
    assert with_popup.commands == [
        ["input", "tap", "1584", "720"],
        ["input", "tap", "792", "360"],
    ]


def test_android_bedroom_reference_mismatch_blocks_and_saves_failure(
    tmp_path: Path,
) -> None:
    reference_path = tmp_path / "bedroom.png"
    _reference_image(reference_path, popup=True)
    wrong_path = tmp_path / "wrong.png"
    wrong_png = _reference_image(wrong_path, popup=False)
    check = ReferenceCheck(reference_path, Roi(0, 0, 100, 60), 0.0, 0.99)
    run_dir = tmp_path / "run"

    with pytest.raises(AndroidMacroError, match="reference validation failed"):
        _validate_reference_check(
            "bedroom",
            check=check,
            screenshot_provider=lambda: wrong_png,
            run_dir=run_dir,
            emit=None,
        )
    failure_path = run_dir / "prepare_failure_bedroom.png"
    assert failure_path.read_bytes() == wrong_png


def test_android_wait_for_reference_retries_rotation_size_and_matches(
    tmp_path: Path,
) -> None:
    reference_path = tmp_path / "title.png"
    clean_png = _reference_image(reference_path, popup=False)
    portrait = np.zeros((100, 60, 3), dtype=np.uint8)
    ok, encoded = cv2.imencode(".png", portrait)
    assert ok
    screenshots = iter([encoded.tobytes(), clean_png])
    check = ReferenceCheck(reference_path, Roi(0, 0, 100, 60), 0.0, 0.99)
    logs: list[str] = []

    execute_steps(
        [
            {
                "action": "wait_for_reference",
                "checks": ["title"],
                "timeout_seconds": 2.0,
                "poll_interval_seconds": 0.1,
                "label": "wait for title",
            }
        ],
        runner=_AndroidRunner(),
        display=LogicalDisplay(3168, 1440, 1, "landscape"),
        reference_checks={"title": check},
        screenshot_provider=lambda: next(screenshots),
        emit=logs.append,
        sleep=lambda _: None,
    )
    assert any("dimension-mismatch" in line for line in logs)
    assert any("matched reference title" in line for line in logs)


def test_android_d2_event_callback_records_first_action_monotonic_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event_path = tmp_path / "prepare_script.d2_event.json"
    monkeypatch.setenv("IMB_D2_EVENT_FILE", str(event_path))
    callback = d2_event_callback_from_environment()
    assert callback is not None
    callback("save_load", "confirm load")
    callback("ignored_second_event", "must not overwrite")
    payload = json.loads(event_path.read_text(encoding="utf-8"))
    assert payload["event"] == "save_load"
    assert payload["label"] == "confirm load"
    assert isinstance(payload["monotonic_ns"], int)
    assert payload["monotonic_ns"] > 0


def test_lwsmf_unity_s3b_loop_closes_status_panel_with_two_finger_tap() -> None:
    profiles = load_macro_profiles()
    section = profiles["lwsmf_unity"]["s3b_loop"]
    assert "PENDING" not in section["note"]
    steps = section["steps"]
    assert [step["action"] for step in steps] == [
        "tap",
        "sleep",
        "two_finger_tap",
        "sleep",
    ]
    assert steps[0]["at"] == pytest.approx([0.862058, 0.909722])
    assert steps[0]["d2_event"] == "night_ui_open"
    points = steps[2]["at"]
    assert len(points) == 2
    assert points[0] == pytest.approx([0.315657, 0.486111])
    assert points[1] == pytest.approx([0.631313, 0.486111])
    sleep_total = sum(
        float(step["seconds"])
        for step in steps
        if step["action"] == "sleep"
    )
    assert sleep_total <= section["period_seconds"]


def test_android_s3_loops_have_equivalent_action_counts_and_notes() -> None:
    profiles = load_macro_profiles()
    for loop_name in ("s3a_loop", "s3b_loop"):
        expected_signatures = {
            "hbox_mv": ["tap", "long_press"],
            "imouto_life_monochrome": ["tap", "key"],
            "lwsmf": ["tap", "double_tap", "tap"],
        }
        for engine, expected_signature in expected_signatures.items():
            section = profiles[engine][loop_name]
            actions = [
                step["action"]
                for step in section["steps"]
                if step["action"]
                in {
                    "tap",
                    "tap_if_reference_matches",
                    "long_press",
                    "key",
                    "double_tap",
                }
            ]
            assert section["note"].strip()
            assert all(
                "overlay" in step.get("label", "").casefold()
                or "panel" in step.get("label", "").casefold()
                for step in section["steps"]
                if step["action"]
                in {
                    "tap",
                    "tap_if_reference_matches",
                    "long_press",
                    "key",
                    "double_tap",
                }
            )
            assert actions == expected_signature


def test_pc_profiles_are_allowlisted_and_require_runtime_verification(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    profiles = load_profiles()
    for engine in (
        "wolf_original",
        "imouto_life_monochrome",
        "lwsmf",
        "lwsmf_steam_original",
    ):
        assert {
            "S2_prepare",
            "S3a_prepare",
            "S3b_prepare",
            "s3a_loop",
            "s3b_loop",
        } <= set(profiles[engine])
        for key in (
            "S2_prepare",
            "S3a_prepare",
            "S3b_prepare",
            "s3a_loop",
            "s3b_loop",
        ):
            assert profiles[engine][key]["verified"] is True

    override = tmp_path / "unverified_profiles.json"
    override.write_text(
        json.dumps(
            {
                "profiles": {
                    "wolf_original": {
                        "S2_prepare": {"verified": False, "steps": []}
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("IMB_PC_MACRO_PROFILE", str(override))

    monkeypatch.setenv("IMB_ENGINE_ID", "wolf_original")
    monkeypatch.setenv("IMB_WORKLOAD_ID", "S2")
    monkeypatch.delenv("IMB_PC_ALLOW_UNVERIFIED", raising=False)
    assert main_for_script("prepare", "prepare") == 1
    assert "not runtime-verified" in capsys.readouterr().err


def test_pc_lwsmf_profiles_are_verified_and_execute_d2_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sections = (
        "S2_prepare",
        "S3a_prepare",
        "S3b_prepare",
        "s3a_loop",
        "s3b_loop",
    )
    profiles = load_profiles()
    for engine_id in ("lwsmf", "lwsmf_steam_original"):
        assert set(sections) <= set(profiles[engine_id])
        for key in sections:
            assert profiles[engine_id][key]["verified"] is True

    monkeypatch.delenv("IMB_PC_MACRO_PROFILE", raising=False)
    monkeypatch.delenv("IMB_D2_EVENT_FILE", raising=False)
    monkeypatch.setenv("IMB_ENGINE_ID", "lwsmf")
    monkeypatch.setenv("IMB_WORKLOAD_ID", "S2")
    executed: list[Mapping[str, Any]] = []
    monkeypatch.setattr(
        pc_macro_common.WindowsKeySink,
        "from_environment",
        classmethod(lambda cls: _PcSink()),
    )
    monkeypatch.setattr(
        pc_macro_common,
        "execute_steps",
        lambda steps, *, sink, event_callback=None: executed.extend(steps),
    )
    assert main_for_script("prepare", "prepare") == 0
    assert executed
    assert any(step.get("d2_event") == "save_load" for step in executed)


def test_pc_lwsmf_profiles_declare_d2_events_and_loop_periods() -> None:
    lwsmf = load_profiles()["lwsmf"]

    for prepare_key in ("S2_prepare", "S3a_prepare"):
        events = [
            step.get("d2_event")
            for step in lwsmf[prepare_key]["steps"]
            if step.get("d2_event")
        ]
        assert events == ["save_load"], prepare_key
    night_events = [
        step.get("d2_event")
        for step in lwsmf["S3b_prepare"]["steps"]
        if step.get("d2_event")
    ]
    assert night_events == ["night_ui_open"]

    s3a = lwsmf["s3a_loop"]
    assert s3a["period_seconds"] == pytest.approx(2.0)
    assert [step["action"] for step in s3a["steps"]] == [
        "click",
        "sleep",
        "key",
        "sleep",
        "key",
        "sleep",
    ]
    assert s3a["steps"][0]["at"] == pytest.approx([0.048828125, 0.9375])
    assert s3a["steps"][2]["name"] == "RIGHT"
    assert s3a["steps"][4]["name"] == "X"
    s3a_sleep_total = sum(
        float(step["seconds"])
        for step in s3a["steps"]
        if step["action"] == "sleep"
    )
    assert s3a_sleep_total == pytest.approx(1.0)
    assert s3a_sleep_total <= s3a["period_seconds"]

    s3b = lwsmf["s3b_loop"]
    assert s3b["period_seconds"] == pytest.approx(2.0)
    assert [step["action"] for step in s3b["steps"]] == [
        "click",
        "sleep",
        "click",
        "sleep",
        "right_click",
        "sleep",
        "right_click",
        "sleep",
    ]
    assert s3b["steps"][0]["at"] == pytest.approx([820 / 1024, 263.5 / 576])
    assert s3b["steps"][2]["at"] == pytest.approx([896 / 1024, 304 / 576])
    s3b_sleep_total = sum(
        float(step["seconds"])
        for step in s3b["steps"]
        if step["action"] == "sleep"
    )
    assert s3b_sleep_total == pytest.approx(1.0)
    assert s3b_sleep_total <= s3b["period_seconds"]


def test_pc_window_discovery_retries_until_window_appears() -> None:
    now = [0.0]
    attempts = 0

    def finder() -> int:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PcMacroError("no visible top-level window found")
        return 1234

    def fake_sleep(seconds: float) -> None:
        now[0] += seconds

    assert (
        _wait_for_window_handle(
            finder,
            timeout_seconds=1.0,
            poll_seconds=0.2,
            sleep=fake_sleep,
            clock=lambda: now[0],
        )
        == 1234
    )
    assert attempts == 3

    now[0] = 0.0
    with pytest.raises(PcMacroError, match="waited 1s for the game window"):
        _wait_for_window_handle(
            lambda: (_ for _ in ()).throw(PcMacroError("still missing")),
            timeout_seconds=1.0,
            poll_seconds=0.2,
            sleep=fake_sleep,
            clock=lambda: now[0],
        )


def test_pc_macro_dpi_awareness_setup_is_non_fatal() -> None:
    _enable_per_monitor_dpi_awareness()


def test_pc_click_steps_use_normalized_client_coordinates() -> None:
    sink = _PcSink()
    execute_pc_steps(
        [
            {"action": "click", "at": [0.25, 0.5]},
            {"action": "click", "at": [0.4052734, 0.625]},
        ],
        sink=sink,
        sleep=lambda _: None,
    )
    assert sink.clicks == [(0.25, 0.5), (0.4052734, 0.625)]

    with pytest.raises(PcMacroError, match="normalized client area"):
        execute_pc_steps(
            [{"action": "click", "at": [1.1, 0.5]}],
            sink=sink,
            sleep=lambda _: None,
        )


def test_pc_wait_for_reference_matches_roi_without_sending_input(
    tmp_path: Path,
) -> None:
    reference = np.full((24, 32, 3), 255, dtype=np.uint8)
    reference_path = tmp_path / "reference.png"
    assert cv2.imwrite(str(reference_path), reference)
    wrong = np.zeros_like(reference)
    sink = _PcSink()
    sink.frames = [wrong, reference, reference]

    execute_pc_steps(
        [
            {
                "action": "wait_for_reference",
                "reference": str(reference_path),
                "roi": {"x": 2, "y": 3, "width": 10, "height": 8},
                "timeout_seconds": 1.0,
                "poll_interval_seconds": 0.001,
            }
        ],
        sink=sink,
        sleep=lambda _: None,
    )

    assert sink.frames == []
    assert sink.clicks == []
    assert sink.keys == []
    assert sink.right_clicks == 0


def test_pc_right_click_step_and_windows_mouse_events() -> None:
    sink = _PcSink()
    execute_pc_steps(
        [{"action": "right_click", "label": "back one menu level"}],
        sink=sink,
        sleep=lambda _: None,
    )
    assert sink.right_clicks == 1
    assert sink.ready_checks == 1

    class _FakeUser32:
        def __init__(self) -> None:
            self.flags: list[int] = []

        def mouse_event(
            self,
            flags: int,
            dx: int,
            dy: int,
            data: int,
            extra_info: object,
        ) -> None:
            assert (dx, dy, data, extra_info) == (0, 0, 0, 0)
            self.flags.append(flags)

    fake = WindowsKeySink.__new__(WindowsKeySink)
    fake.user32 = _FakeUser32()
    readiness: list[bool] = []
    fake.ensure_ready = lambda: readiness.append(True)
    fake.right_click()
    assert readiness == [True]
    assert fake.user32.flags == [0x0008, 0x0010]


def test_pc_calibration_sink_forwards_right_click() -> None:
    class _Inner:
        def __init__(self) -> None:
            self.right_clicks = 0

        def ensure_ready(self) -> None:
            return None

        def send_key(self, name: str) -> None:
            raise AssertionError(name)

        def click(self, normalized_x: float, normalized_y: float) -> None:
            raise AssertionError((normalized_x, normalized_y))

        def right_click(self) -> None:
            self.right_clicks += 1

    inner = _Inner()
    sink = calibrate_pc_references._CapturingSink(
        inner,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        Path("unused"),
        "prefix",
    )
    execute_pc_steps(
        [{"action": "right_click"}],
        sink=sink,
        sleep=lambda _: None,
    )
    assert inner.right_clicks == 1


def test_pc_s3b_profiles_reach_base_ui_then_cycle_with_right_click() -> None:
    profiles = load_profiles()
    expected_loop_actions = [
        "click",
        "sleep",
        "click",
        "sleep",
        "right_click",
        "sleep",
        "right_click",
        "sleep",
    ]
    for engine_id in ("wolf_original", "imouto_life_monochrome"):
        prepare = profiles[engine_id]["S3b_prepare"]["steps"]
        marker_index = next(
            index
            for index, step in enumerate(prepare)
            if step.get("d2_event") == "night_ui_open"
        )
        marker = prepare[marker_index]
        assert marker["action"] == "key"
        assert marker["name"] in {"ENTER", "Z"}
        assert prepare[marker_index + 1]["action"] == "sleep"
        assert prepare[marker_index + 1]["seconds"] == pytest.approx(1.5)
        dismiss = prepare[marker_index + 2]
        assert dismiss["action"] == "click"
        assert dismiss["at"] == pytest.approx([810 / 1024, 280 / 576])
        assert prepare[marker_index + 3]["action"] == "sleep"
        assert prepare[marker_index + 3]["seconds"] == pytest.approx(0.5)

    for engine_id in ("lwsmf", "lwsmf_steam_original"):
        prepare = profiles[engine_id]["S3b_prepare"]["steps"]
        marker_index = next(
            index
            for index, step in enumerate(prepare)
            if step.get("d2_event") == "night_ui_open"
        )
        assert prepare[marker_index + 1]["action"] == "sleep"
        assert prepare[marker_index + 1]["seconds"] == pytest.approx(1.5)
        assert marker_index + 2 == len(prepare)

    for engine_id in (
        "wolf_original",
        "imouto_life_monochrome",
        "lwsmf",
        "lwsmf_steam_original",
    ):
        loop = profiles[engine_id]["s3b_loop"]
        assert loop["period_seconds"] == pytest.approx(2.0)
        steps = loop["steps"]
        assert [step["action"] for step in steps] == expected_loop_actions
        if engine_id in {"lwsmf", "lwsmf_steam_original"}:
            assert steps[0]["at"] == pytest.approx([820 / 1024, 263.5 / 576])
            assert steps[2]["at"] == pytest.approx([896 / 1024, 304 / 576])
        else:
            assert steps[0]["at"] == pytest.approx([810 / 1024, 280 / 576])
            assert steps[2]["at"] == pytest.approx([880 / 1024, 282 / 576])


def test_pc_key_steps_verify_foreground_sink_for_every_key() -> None:
    sink = _PcSink()
    sleeps: list[float] = []
    execute_pc_steps(
        [
            {"action": "key", "name": "esc"},
            {"action": "sleep", "seconds": 0.2},
            {"action": "key", "name": "F8"},
        ],
        sink=sink,
        sleep=sleeps.append,
    )
    assert sink.keys == ["ESCAPE", "F8"]
    assert sink.ready_checks == 2
    assert sleeps == [0.2]

    with pytest.raises(PcMacroError, match="allowlist"):
        execute_pc_steps(
            [{"action": "key", "name": "ALT+F4"}],
            sink=sink,
            sleep=sleeps.append,
        )



class _StubFunc:
    """Plain Python callable that accepts ctypes-style .argtypes/.restype."""

    def __init__(self, fn=None) -> None:
        self.fn = fn
        self.calls: list[tuple] = []

    def __call__(self, *args):
        self.calls.append(args)
        return self.fn(*args) if self.fn is not None else True


def test_pc_click_d2_event_stamped_after_hover_before_mouse_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []

    def _client_to_screen(hwnd, ref) -> bool:
        ref._obj.x = 10
        ref._obj.y = 20
        order.append("client_to_screen")
        return True

    fake_user32 = type("U32", (), {})()
    fake_user32.ClientToScreen = _StubFunc(_client_to_screen)
    fake_user32.SetCursorPos = _StubFunc(
        lambda x, y: order.append("cursor") or True
    )
    fake_user32.mouse_event = _StubFunc(
        lambda flags, *_: order.append(f"mouse:{hex(flags)}")
    )

    sink = WindowsKeySink.__new__(WindowsKeySink)
    sink.user32 = fake_user32
    sink.window_handle = 1234
    sink.expected_width = 1024
    sink.expected_height = 576
    sink.ensure_ready = lambda: order.append("ready")
    monkeypatch.setattr(
        pc_macro_common.time,
        "sleep",
        lambda s: order.append(f"sleep:{s}"),
    )

    events: list[tuple[str, str]] = []

    def _record(name: str, label: str) -> None:
        events.append((name, label))
        order.append("STAMP")

    execute_pc_steps(
        [
            {
                "action": "click",
                "at": [0.5, 0.5],
                "d2_event": "save_load",
                "label": "click slot 1",
            }
        ],
        sink=sink,
        sleep=lambda _: None,
        event_callback=_record,
    )

    assert events == [("save_load", "click slot 1")]
    stamp_idx = order.index("STAMP")
    assert order.count("STAMP") == 1
    assert order[stamp_idx - 1] == "sleep:0.25"
    assert order[stamp_idx + 1] == "mouse:0x2"
    assert order.index("cursor") < stamp_idx


@pytest.mark.parametrize(
    "key_name,expected_flag",
    [("RIGHT", 0x0001), ("UP", 0x0001), ("Z", 0), ("ENTER", 0)],
)
def test_pc_keybd_event_d2_stamp_and_extended_flags(
    monkeypatch: pytest.MonkeyPatch, key_name: str, expected_flag: int
) -> None:
    monkeypatch.setenv("IMB_ENGINE_ID", "wolf_original")
    order: list = []

    fake_user32 = type("U32", (), {})()
    fake_user32.keybd_event = _StubFunc(
        lambda vk, sc, flags, extra: order.append(("kbd", vk, sc, flags))
    )

    sink = WindowsKeySink.__new__(WindowsKeySink)
    sink.user32 = fake_user32
    sink.window_handle = 1234
    sink.ensure_ready = lambda: order.append(("ready",))
    monkeypatch.setattr(pc_macro_common.time, "sleep", lambda _: None)

    execute_pc_steps(
        [
            {
                "action": "key",
                "name": key_name,
                "d2_event": "save_load",
                "label": "press",
            }
        ],
        sink=sink,
        sleep=lambda _: None,
        event_callback=lambda e, l: order.append(("stamp",)),
    )

    tags = [item[0] for item in order]
    stamp_idx = tags.index("stamp")
    assert tags.count("stamp") == 1
    assert tags[stamp_idx + 1] == "kbd"
    key_calls = [item for item in order if item[0] == "kbd"]
    assert [item[3] for item in key_calls] == [
        expected_flag,
        expected_flag | 0x0002,
    ]


def test_pc_post_message_d2_stamp_before_key_down_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMB_ENGINE_ID", "imouto_life_monochrome")
    order: list = []

    fake_user32 = type("U32", (), {})()
    fake_user32.PostMessageW = _StubFunc(
        lambda hwnd, msg, wparam, lparam: order.append(("msg", msg)) or True
    )

    sink = WindowsKeySink.__new__(WindowsKeySink)
    sink.user32 = fake_user32
    sink.window_handle = 1234
    sink.ensure_ready = lambda: order.append(("ready",))
    monkeypatch.setattr(pc_macro_common.time, "sleep", lambda _: None)

    execute_pc_steps(
        [{"action": "key", "name": "ENTER", "d2_event": "night_ui_open"}],
        sink=sink,
        sleep=lambda _: None,
        event_callback=lambda e, l: order.append(("stamp",)),
    )

    tags = [item[0] for item in order]
    stamp_idx = tags.index("stamp")
    assert tags.count("stamp") == 1
    assert order[stamp_idx + 1] == ("msg", 0x0100)
    assert ("msg", 0x0101) in order[stamp_idx + 2 :]


def test_pc_legacy_sink_without_hook_stamps_once_after_ready() -> None:
    order: list[str] = []

    class _LegacySink:
        def ensure_ready(self) -> None:
            order.append("ready")

        def click(self, x: float, y: float) -> None:
            order.append("click")

    execute_pc_steps(
        [{"action": "click", "at": [0.25, 0.5], "d2_event": "save_load"}],
        sink=_LegacySink(),
        sleep=lambda _: None,
        event_callback=lambda e, l: order.append("stamp"),
    )
    assert order == ["ready", "stamp", "click"]
