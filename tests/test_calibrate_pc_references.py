from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from scripts.pc import calibrate_pc_references
from scripts.pc.calibrate_pc_references import (
    DEFAULT_CONFIG_PATH,
    resolve_target,
)
from scripts.pc.window_capture import WindowRect

ROOT_DIR = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = ROOT_DIR / "configs" / "pc_targets.example.json"


def test_resolve_target_reads_executable_and_launch_args_from_config() -> None:
    executable, launch_args, env = resolve_target(
        "wolf_original", EXAMPLE_CONFIG
    )
    assert executable == (
        EXAMPLE_CONFIG.parent / "../games/wolf_original/Game.exe"
    ).resolve()
    assert launch_args == ()
    assert env == {}

    executable, _, _ = resolve_target(
        "imouto_life_monochrome", EXAMPLE_CONFIG
    )
    assert executable.name == "Imouto-Life-Monochrome.exe"

    executable, launch_args, env = resolve_target("lwsmf", EXAMPLE_CONFIG)
    assert executable == (
        EXAMPLE_CONFIG.parent / "../games/lwsmf/0.1.2/game/Lwsmf.exe"
    ).resolve()
    assert launch_args == ()
    assert env == {}


def test_resolve_target_rejects_unknown_engine() -> None:
    with pytest.raises(SystemExit, match="not found"):
        resolve_target("missing_engine", EXAMPLE_CONFIG)


def test_resolve_target_reports_missing_local_config(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="cannot load PC targets config"):
        resolve_target("wolf_original", tmp_path / "missing.json")


def _write_lwsmf_config(
    tmp_path: Path,
    *,
    env: dict[str, str],
    executable_path: str,
) -> Path:
    config = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8-sig"))
    for target in config["targets"]:
        if target["engine_id"] == "lwsmf":
            target["env"] = env
            target["executable_path"] = executable_path
    path = tmp_path / "pc_targets.local.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def test_resolve_target_returns_lwsmf_env(tmp_path: Path) -> None:
    config_path = _write_lwsmf_config(
        tmp_path,
        env={"LWSMF_SAVE_DIR": "C:/BenchSaves/lwsmf"},
        executable_path="C:/Games/LWSMF/Lwsmf.exe",
    )
    executable, _, env = resolve_target("lwsmf", config_path)
    assert executable.name == "Lwsmf.exe"
    assert env == {"LWSMF_SAVE_DIR": "C:/BenchSaves/lwsmf"}


def test_calibrate_main_launches_target_with_config_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = tmp_path / "games" / "Lwsmf.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"dummy")
    config_path = _write_lwsmf_config(
        tmp_path,
        env={
            "LWSMF_SAVE_DIR": "C:/BenchSaves/lwsmf",
            "IMB_PARENT_ONLY": "child",
        },
        executable_path=str(executable),
    )
    captured: dict[str, object] = {}

    class _FakeProcess:
        pid = 777

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            return None

    def fake_popen(command: object, **kwargs: object) -> _FakeProcess:
        captured["command"] = list(command)  # type: ignore[arg-type]
        captured["kwargs"] = kwargs
        return _FakeProcess()

    class _FakeSink:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        def ensure_ready(self) -> None:
            return None

        def send_key(self, name: str) -> None:
            return None

        def click(self, normalized_x: float, normalized_y: float) -> None:
            return None

        def right_click(self) -> None:
            return None

    class _FakeCapture:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        def __enter__(self) -> "_FakeCapture":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def grab(self) -> np.ndarray:
            return np.zeros((16, 16, 3), dtype=np.uint8)

    monkeypatch.setattr(calibrate_pc_references, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(
        calibrate_pc_references.subprocess, "Popen", fake_popen
    )
    monkeypatch.setattr(
        calibrate_pc_references, "enable_dpi_awareness", lambda: None
    )
    monkeypatch.setattr(
        calibrate_pc_references,
        "find_main_window",
        lambda pid, timeout_seconds=30.0: 55,
    )
    monkeypatch.setattr(
        calibrate_pc_references, "focus_window", lambda handle: None
    )
    monkeypatch.setattr(
        calibrate_pc_references,
        "client_rect_on_screen",
        lambda handle: WindowRect(0, 0, 1024, 576),
    )
    monkeypatch.setattr(
        calibrate_pc_references, "_park_cursor", lambda rect: None
    )
    monkeypatch.setattr(
        calibrate_pc_references, "WindowFrameCapture", _FakeCapture
    )
    monkeypatch.setattr(
        calibrate_pc_references.macro_common, "WindowsKeySink", _FakeSink
    )
    monkeypatch.setattr(
        calibrate_pc_references.time, "sleep", lambda seconds: None
    )
    monkeypatch.setenv("IMB_PARENT_ONLY", "parent")

    exit_code = calibrate_pc_references.main(
        [
            "--config",
            str(config_path),
            "--engine",
            "lwsmf",
            "--profile",
            "none",
            "--out-dir",
            "calibration",
            "--settle",
            "0",
        ]
    )
    assert exit_code == 0
    command = captured["command"]
    assert isinstance(command, list)
    assert command[0] == str(executable)

    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    environment = kwargs["env"]
    assert isinstance(environment, dict)
    assert environment["LWSMF_SAVE_DIR"] == "C:/BenchSaves/lwsmf"
    assert environment["IMB_PARENT_ONLY"] == "child"
    assert "PATH" in environment
    assert kwargs["cwd"] == str(executable.parent)
    assert (tmp_path / "calibration" / "lwsmf_00_initial.png").is_file()


def test_calibrate_script_keeps_targets_out_of_source() -> None:
    assert DEFAULT_CONFIG_PATH == "configs/pc_targets.json"
    source = (
        ROOT_DIR / "scripts" / "pc" / "calibrate_pc_references.py"
    ).read_text(encoding="utf-8")
    assert "E:/" not in source
    assert "E:\\" not in source
