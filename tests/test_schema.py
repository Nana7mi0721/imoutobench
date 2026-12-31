from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from scripts.report.schema import (
    SchemaValidationError,
    collect_run_meta_errors,
    collect_summary_metrics_errors,
    validate_run_dir,
    validate_run_meta,
    validate_summary_metrics,
)
from tests.sample_factory import write_sample_raw_data


def _sample_pair(root: Path) -> tuple[dict, dict, Path]:
    written = write_sample_raw_data(root)
    run_dir = written[0]
    meta = json.loads((run_dir / "run_meta.json").read_text(encoding="utf-8"))
    summary = json.loads(
        (run_dir / "summary_metrics.json").read_text(encoding="utf-8")
    )
    return meta, summary, run_dir


def test_schema_accepts_valid_run(tmp_path: Path) -> None:
    meta, summary, run_dir = _sample_pair(tmp_path / "raw")
    validate_run_meta(meta)
    validate_summary_metrics(summary)
    loaded_meta, loaded_summary = validate_run_dir(run_dir)
    assert loaded_meta["suite"] == "ImoutoBench"
    assert loaded_summary["run_id"] == loaded_meta["run_id"]


def test_schema_accepts_historical_run_without_budget_jank_fields(
    tmp_path: Path,
) -> None:
    _, summary, run_dir = _sample_pair(tmp_path / "raw")
    for field_name in (
        "jank_gt_1_5x_budget_pct",
        "target_fps",
        "frame_budget_ms",
        "jank_gt_1_5x_budget_threshold_ms",
    ):
        summary["frame_pacing"].pop(field_name, None)
    (run_dir / "summary_metrics.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    _, loaded_summary = validate_run_dir(run_dir)

    assert "jank_gt_1_5x_budget_pct" not in loaded_summary["frame_pacing"]


def test_schema_accepts_android_budget_jank_fields_and_legacy_absence(
    tmp_path: Path,
) -> None:
    written = write_sample_raw_data(tmp_path / "raw")
    android_dir = next(
        path for path in written if path.name.startswith("sample_android_")
    )

    _, summary = validate_run_dir(android_dir)
    assert "jank_gt_1_5x_budget_pct" in summary["frame_pacing"]

    summary_path = android_dir / "summary_metrics.json"
    stripped = json.loads(summary_path.read_text(encoding="utf-8"))
    del stripped["frame_pacing"]["jank_gt_1_5x_budget_pct"]
    summary_path.write_text(
        json.dumps(stripped, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    _, legacy_summary = validate_run_dir(android_dir)
    assert "jank_gt_1_5x_budget_pct" not in legacy_summary["frame_pacing"]


def test_legacy_run_meta_without_lost_etw_events_remains_valid(
    tmp_path: Path,
) -> None:
    meta, _, _ = _sample_pair(tmp_path / "raw")
    assert "presentmon_lost_etw_events" not in meta
    validate_run_meta(meta)

    with_field = copy.deepcopy(meta)
    with_field["presentmon_lost_etw_events"] = 0
    validate_run_meta(with_field)

    for invalid in (-1, 1.5, "0", True):
        broken = copy.deepcopy(with_field)
        broken["presentmon_lost_etw_events"] = invalid
        with pytest.raises(
            SchemaValidationError, match="presentmon_lost_etw_events"
        ):
            validate_run_meta(broken)


def test_run_meta_rejects_missing_required_fields(tmp_path: Path) -> None:
    meta, _, _ = _sample_pair(tmp_path / "raw")
    broken = copy.deepcopy(meta)
    del broken["save_entry"]

    with pytest.raises(SchemaValidationError, match="save_entry"):
        validate_run_meta(broken)


def test_run_meta_rejects_wrong_spec_and_workload(tmp_path: Path) -> None:
    meta, _, _ = _sample_pair(tmp_path / "raw")
    broken = copy.deepcopy(meta)
    broken["suite"] = "OtherBench"
    broken["spec_version"] = "1.0"
    broken["workload_id"] = "S9"
    broken["round_index"] = 0

    errors = collect_run_meta_errors(broken)
    joined = "\n".join(errors)
    assert "suite" in joined
    assert "spec_version" in joined
    assert "workload_id" in joined
    assert "round_index" in joined


def test_pc_brightness_may_be_unavailable_but_android_requires_value(
    tmp_path: Path,
) -> None:
    meta, _, _ = _sample_pair(tmp_path / "raw")
    pc_meta = copy.deepcopy(meta)
    pc_meta["platform_group"] = "pc"
    pc_meta["device"]["brightness_pct"] = None
    validate_run_meta(pc_meta)

    android_meta = copy.deepcopy(pc_meta)
    android_meta["platform_group"] = "android"
    with pytest.raises(SchemaValidationError, match="brightness_pct"):
        validate_run_meta(android_meta)


def test_summary_rejects_illegal_numbers(tmp_path: Path) -> None:
    _, summary, _ = _sample_pair(tmp_path / "raw")
    broken = copy.deepcopy(summary)
    broken["latency_ms"]["save_load"] = -10.0
    broken["frame_pacing"]["low_1pct_fps"] = -1.0
    broken["frame_pacing"]["jank_gt_16_67ms_pct"] = 101.0
    broken["resources"]["cpu_avg_pct"] = 120.0
    broken["resources"]["ram_or_pss_peak_mb"] = 1.0

    errors = collect_summary_metrics_errors(broken)
    joined = "\n".join(errors)
    assert "latency_ms.save_load" in joined
    assert "frame_pacing.low_1pct_fps" in joined
    assert "jank_gt_16_67ms_pct" in joined
    assert "resources.cpu_avg_pct" in joined
    assert "ram_or_pss_peak_mb" in joined


def test_summary_validates_optional_budget_jank_fields(tmp_path: Path) -> None:
    _, summary, _ = _sample_pair(tmp_path / "raw")
    broken = copy.deepcopy(summary)
    frame_pacing = broken["frame_pacing"]
    frame_pacing["jank_gt_1_5x_budget_pct"] = 101.0
    frame_pacing["target_fps"] = 0.0
    frame_pacing["frame_budget_ms"] = -1.0
    frame_pacing["jank_gt_1_5x_budget_threshold_ms"] = 0.0

    errors = collect_summary_metrics_errors(broken)
    joined = "\n".join(errors)

    assert "frame_pacing.jank_gt_1_5x_budget_pct" in joined
    assert "frame_pacing.target_fps: must be > 0" in joined
    assert "frame_pacing.frame_budget_ms: must be > 0" in joined
    assert (
        "frame_pacing.jank_gt_1_5x_budget_threshold_ms: must be > 0"
        in joined
    )


def test_run_dir_rejects_mismatched_run_ids(tmp_path: Path) -> None:
    _, summary, run_dir = _sample_pair(tmp_path / "raw")
    summary["run_id"] = "different_run_id"
    (run_dir / "summary_metrics.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(SchemaValidationError, match="must match"):
        validate_run_dir(run_dir)


def test_summary_accepts_optional_cold_start_engine_ready(tmp_path: Path) -> None:
    _, summary, _ = _sample_pair(tmp_path / "raw")
    assert "cold_start_engine_ready" not in summary["latency_ms"]
    assert collect_summary_metrics_errors(summary) == []

    summary["latency_ms"]["cold_start_engine_ready"] = 3216.2
    assert collect_summary_metrics_errors(summary) == []

    summary["latency_ms"]["cold_start_engine_ready"] = -1.0
    assert "latency_ms.cold_start_engine_ready" in "\n".join(
        collect_summary_metrics_errors(summary)
    )
