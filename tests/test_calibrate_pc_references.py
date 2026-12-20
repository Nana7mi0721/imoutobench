from __future__ import annotations

from pathlib import Path

import pytest

from scripts.pc.calibrate_pc_references import (
    DEFAULT_CONFIG_PATH,
    resolve_target,
)

ROOT_DIR = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = ROOT_DIR / "configs" / "pc_targets.example.json"


def test_resolve_target_reads_executable_and_launch_args_from_config() -> None:
    executable, launch_args = resolve_target("wolf_original", EXAMPLE_CONFIG)
    assert executable == Path("C:/Games/ImoutoLife-Original/Game.exe").resolve()
    assert launch_args == ()

    executable, _ = resolve_target("imouto_life_monochrome", EXAMPLE_CONFIG)
    assert executable.name == "Imouto-Life-Monochrome.exe"


def test_resolve_target_rejects_unknown_engine() -> None:
    with pytest.raises(SystemExit, match="not found"):
        resolve_target("missing_engine", EXAMPLE_CONFIG)


def test_resolve_target_reports_missing_local_config(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="cannot load PC targets config"):
        resolve_target("wolf_original", tmp_path / "missing.json")


def test_calibrate_script_keeps_targets_out_of_source() -> None:
    assert DEFAULT_CONFIG_PATH == "configs/pc_targets.json"
    source = (
        ROOT_DIR / "scripts" / "pc" / "calibrate_pc_references.py"
    ).read_text(encoding="utf-8")
    assert "E:/" not in source
    assert "E:\\" not in source
