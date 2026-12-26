from __future__ import annotations

import copy
import json
import math
import shutil
from pathlib import Path

import pytest

from scripts.report.aggregate import (
    AggregateBundle,
    DEFAULT_WEIGHTS_PATH,
    RunRecord,
    ScoringError,
    aggregate_directory,
    aggregate_records,
    build_aggregate_payload,
    calculate_metric_score,
    evaluate_scores,
    geometric_mean,
    load_runs,
    load_scoring_config,
    scored_metrics_by_group_scenario,
    weighted_geometric_mean,
)
from tests.sample_factory import (
    expected_sample_run_count,
    write_sample_raw_data,
)


@pytest.fixture()
def sample_runs(tmp_path: Path):
    raw_root = tmp_path / "raw"
    write_sample_raw_data(raw_root, inject_jitter=True)
    return load_runs(raw_root)


def test_load_and_aggregate_sample_data(sample_runs) -> None:
    assert len(sample_runs) == expected_sample_run_count()
    aggregates = aggregate_records(sample_runs, jitter_threshold=0.15)
    assert len(aggregates) == 18

    keyed = {
        (
            item["platform_group"],
            item["engine_id"],
            item["workload_id"],
        ): item
        for item in aggregates
    }
    s4 = keyed[("android", "hbox_mv", "S4")]
    assert s4["round_count"] == 2
    assert keyed[("pc", "wolf_original", "S1")]["round_count"] == 3


def test_range_over_15_percent_sets_jitter_warning(sample_runs) -> None:
    aggregates = aggregate_records(sample_runs, jitter_threshold=0.15)
    target = next(
        item
        for item in aggregates
        if item["platform_group"] == "pc"
        and item["engine_id"] == "imouto_life_monochrome"
        and item["workload_id"] == "S3a"
    )
    assert target["jitter_warning"] is True
    p99 = target["metrics"]["frame_pacing.p99_frame_ms"]
    assert p99["range_ratio"] == pytest.approx(0.31, abs=1e-12)
    assert "frame_pacing.p99_frame_ms" in {
        item["metric"] for item in target["jitter_metrics"]
    }


def _runs_with_metric(
    metric_path: str, values: list[float]
) -> list[RunRecord]:
    section_name, metric_name = metric_path.split(".", 1)
    return [
        RunRecord(
            run_dir=Path(f"run_{index}"),
            meta={
                "run_id": f"unit_r{index}",
                "platform_group": "pc",
                "engine_id": "wolf_original",
                "workload_id": "S2",
            },
            summary={section_name: {metric_name: value}},
        )
        for index, value in enumerate(values, start=1)
    ]


def test_aggregate_discloses_presentmon_lost_etw_events_when_present() -> None:
    historical = aggregate_records(
        _runs_with_metric("frame_pacing.avg_fps", [60.0, 61.0])
    )[0]
    assert "presentmon_lost_etw_events" not in historical
    assert "presentmon_lost_etw_events_by_run" not in historical

    records = _runs_with_metric("frame_pacing.avg_fps", [60.0, 61.0])
    records[0].meta["presentmon_lost_etw_events"] = 0
    records[1].meta["presentmon_lost_etw_events"] = 3
    aggregate = aggregate_records(records)[0]

    assert aggregate["presentmon_lost_etw_events"] == 3
    assert aggregate["presentmon_lost_etw_events_by_run"] == {
        "unit_r1": 0,
        "unit_r2": 3,
    }


def test_observational_jank_does_not_trigger_jitter_gate() -> None:
    aggregates = aggregate_records(
        _runs_with_metric(
            "frame_pacing.jank_gt_33_33ms_pct", [0.0, 0.03, 0.0]
        ),
        jitter_threshold=0.15,
        scored_metrics_by_group_scenario={
            ("pc", "S2"): {"frame_pacing.p99_frame_ms"},
        },
        jitter_abs_deadbands={},
    )
    target = aggregates[0]

    assert target["jitter_warning"] is False
    assert target["jitter_metrics"] == []
    assert target["observational_jitter_metrics"] == [
        {
            "metric": "frame_pacing.jank_gt_33_33ms_pct",
            "range_ratio": None,
        }
    ]


def test_jitter_abs_deadband_suppresses_small_absolute_spread() -> None:
    in_deadband = aggregate_records(
        _runs_with_metric(
            "frame_pacing.avg_fps", [60.00, 60.02, 60.05]
        ),
        jitter_threshold=0.15,
        scored_metrics_by_group_scenario={
            ("pc", "S2"): {"frame_pacing.avg_fps"},
        },
        jitter_abs_deadbands={"frame_pacing.avg_fps": 0.5},
    )[0]
    assert in_deadband["jitter_warning"] is False
    assert in_deadband["jitter_metrics"] == []
    assert in_deadband["observational_jitter_metrics"] == []

    records = _runs_with_metric("latency_ms.save_load", [1.0, 1.0, 1.3])
    without_deadband = aggregate_records(records, jitter_threshold=0.15)[0]
    assert without_deadband["jitter_warning"] is True
    assert without_deadband["metrics"]["latency_ms.save_load"][
        "range_ratio"
    ] == pytest.approx(0.3)

    with_deadband = aggregate_records(
        records,
        jitter_threshold=0.15,
        jitter_abs_deadbands={"latency_ms.save_load": 10.0},
    )[0]
    assert with_deadband["jitter_warning"] is False


def test_scored_metric_past_deadband_and_threshold_still_warns(
    sample_runs,
) -> None:
    config = load_scoring_config(DEFAULT_WEIGHTS_PATH)
    aggregates = aggregate_records(
        sample_runs,
        jitter_threshold=float(config["jitter_threshold"]),
        scored_metrics_by_group_scenario=scored_metrics_by_group_scenario(
            config
        ),
        jitter_abs_deadbands=config["jitter_abs_deadbands"],
    )
    target = next(
        item
        for item in aggregates
        if item["platform_group"] == "pc"
        and item["engine_id"] == "imouto_life_monochrome"
        and item["workload_id"] == "S3a"
    )
    assert target["jitter_warning"] is True
    assert "frame_pacing.p99_frame_ms" in {
        item["metric"] for item in target["jitter_metrics"]
    }


def test_aggregate_directory_applies_config_jitter_gate(tmp_path: Path) -> None:
    raw_root = tmp_path / "raw"
    write_sample_raw_data(raw_root, inject_jitter=False)
    for round_index, value in enumerate([0.0, 0.03, 0.0], start=1):
        summary_path = (
            raw_root
            / (
                "sample_pc_imouto_life_monochrome_S2_"
                f"r{round_index}"
            )
            / "summary_metrics.json"
        )
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["frame_pacing"]["jank_gt_33_33ms_pct"] = value
        summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    bundle = aggregate_directory(raw_root, DEFAULT_WEIGHTS_PATH)
    target = next(
        item
        for item in bundle.aggregates
        if item["platform_group"] == "pc"
        and item["engine_id"] == "imouto_life_monochrome"
        and item["workload_id"] == "S2"
    )
    assert target["jitter_warning"] is False
    assert target["jitter_metrics"] == []
    assert [item["metric"] for item in target["observational_jitter_metrics"]] == [
        "frame_pacing.jank_gt_33_33ms_pct"
    ]


def test_v1_0_scoring_config_deadbands_and_pc_cpu_delta() -> None:
    config = load_scoring_config(DEFAULT_WEIGHTS_PATH)

    assert config["spec_version"] == "1.1"
    assert config["scoring_version"] == "1.0"
    deadbands = config["jitter_abs_deadbands"]
    assert deadbands["frame_pacing.avg_fps"] == pytest.approx(0.5)
    assert deadbands["frame_pacing.low_1pct_fps"] == pytest.approx(0.8)
    assert deadbands["frame_pacing.max_frame_ms"] == pytest.approx(4.0)
    assert deadbands["frame_pacing.jank_gt_1_5x_budget_pct"] == pytest.approx(0.5)
    assert deadbands["resources.vram_median_mb"] == pytest.approx(24.0)
    assert deadbands["power_thermal.late_1pct_fps_ratio"] == pytest.approx(0.03)
    assert deadbands["latency_ms.cold_start_tti"] == pytest.approx(15.0)
    assert deadbands["resources.ram_or_pss_median_mb"] == pytest.approx(8.0)
    assert deadbands["resources.cpu_avg_pct"] == pytest.approx(0.15)
    assert deadbands["power_thermal.net_power_mw"] == pytest.approx(40.0)

    pc_metrics = {
        metric["id"]: metric
        for subscore in config["groups"]["pc"]["subscores"].values()
        for metric in subscore["metrics"]
    }
    cpu_metric = pc_metrics["s3b_cpu_avg_pct"]
    assert cpu_metric["delta"] == pytest.approx(0.5)
    assert cpu_metric["gamma"] == pytest.approx(0.7)

    scored = scored_metrics_by_group_scenario(config)
    assert "frame_pacing.avg_fps" in scored[("pc", "S3a")]
    assert "frame_pacing.p99_frame_ms" in scored[("pc", "S3a")]
    assert "resources.ram_or_pss_median_mb" not in scored[("pc", "S3a")]

    calibrated = calculate_metric_score(
        1.5,
        0.4,
        mode="damped_lower",
        delta=0.5,
        gamma=0.7,
    )
    noisy = calculate_metric_score(
        1.5,
        0.43,
        mode="damped_lower",
        delta=0.5,
        gamma=0.7,
    )
    assert calibrated.raw_score == pytest.approx(174.88, abs=0.02)
    assert noisy.raw_score == pytest.approx(170.92, abs=0.02)


def test_stable_sample_has_no_jitter_warning(tmp_path: Path) -> None:
    raw_root = tmp_path / "stable_raw"
    write_sample_raw_data(raw_root, inject_jitter=False)
    aggregates = aggregate_records(
        load_runs(raw_root), jitter_threshold=0.15
    )
    assert not any(item["jitter_warning"] for item in aggregates)


def test_geometric_mean_matches_hand_calculation() -> None:
    expected = (100.0 * 400.0 * 100.0) ** (1.0 / 3.0)
    assert geometric_mean([100.0, 400.0, 100.0]) == pytest.approx(
        expected, rel=1e-12
    )

    expected_weighted = math.exp(
        0.25 * math.log(100.0) + 0.75 * math.log(400.0)
    )
    assert weighted_geometric_mean(
        {"load": 100.0, "smoothness": 400.0},
        {"load": 0.25, "smoothness": 0.75},
    ) == pytest.approx(expected_weighted, rel=1e-12)


def test_scoring_modes_are_identity_at_equal_inputs() -> None:
    damped = calculate_metric_score(
        120.0,
        120.0,
        mode="damped_lower",
        delta=32.0,
        gamma=0.7,
    )
    ratio = calculate_metric_score(
        55.0,
        55.0,
        mode="ratio_deficit",
        delta=0.02,
        gamma=0.55,
        baseline_pace=60.0,
        candidate_pace=60.0,
    )
    excess = calculate_metric_score(
        17.5,
        17.5,
        mode="excess_over_floor",
        delta=0.5,
        gamma=0.55,
        baseline_pace=60.0,
        candidate_pace=60.0,
    )

    for result in (damped, ratio, excess):
        assert result.raw_score == pytest.approx(100.0, rel=1e-12)
        assert result.score == pytest.approx(100.0, rel=1e-12)
        assert result.capped is False
        assert result.clamped_low is False


def test_scoring_modes_are_reciprocal_before_and_after_clamping() -> None:
    cases = [
        (
            {
                "baseline_value": 100.0,
                "candidate_value": 0.001,
                "mode": "damped_lower",
                "delta": 0.1,
                "gamma": 1.0,
            },
            {
                "baseline_value": 0.001,
                "candidate_value": 100.0,
                "mode": "damped_lower",
                "delta": 0.1,
                "gamma": 1.0,
            },
        ),
        (
            {
                "baseline_value": 55.0,
                "candidate_value": 50.0,
                "mode": "ratio_deficit",
                "delta": 0.02,
                "gamma": 0.55,
                "baseline_pace": 60.0,
                "candidate_pace": 60.0,
            },
            {
                "baseline_value": 50.0,
                "candidate_value": 55.0,
                "mode": "ratio_deficit",
                "delta": 0.02,
                "gamma": 0.55,
                "baseline_pace": 60.0,
                "candidate_pace": 60.0,
            },
        ),
        (
            {
                "baseline_value": 17.0,
                "candidate_value": 18.0,
                "mode": "excess_over_floor",
                "delta": 0.5,
                "gamma": 0.55,
                "baseline_pace": 60.0,
                "candidate_pace": 60.0,
            },
            {
                "baseline_value": 18.0,
                "candidate_value": 17.0,
                "mode": "excess_over_floor",
                "delta": 0.5,
                "gamma": 0.55,
                "baseline_pace": 60.0,
                "candidate_pace": 60.0,
            },
        ),
    ]

    for forward_args, reverse_args in cases:
        forward = calculate_metric_score(**forward_args)
        reverse = calculate_metric_score(**reverse_args)
        assert forward.score * reverse.score == pytest.approx(
            10_000.0, rel=1e-9
        )

    extreme_upper, extreme_lower = cases[0]
    upper = calculate_metric_score(**extreme_upper)
    lower = calculate_metric_score(**extreme_lower)
    assert upper.capped is True
    assert upper.clamped_low is False
    assert lower.capped is False
    assert lower.clamped_low is True


def test_ratio_deficit_rewards_progress_near_60_fps_ceiling() -> None:
    lower_improvement = calculate_metric_score(
        50.0,
        54.5,
        mode="ratio_deficit",
        delta=0.02,
        gamma=0.55,
        baseline_pace=60.0,
        candidate_pace=60.0,
    )
    upper_improvement = calculate_metric_score(
        55.0,
        59.5,
        mode="ratio_deficit",
        delta=0.02,
        gamma=0.55,
        baseline_pace=60.0,
        candidate_pace=60.0,
    )

    assert upper_improvement.raw_score > lower_improvement.raw_score * 1.3


def test_ratio_deficit_rejects_low_fps_stability_gaming() -> None:
    honest = calculate_metric_score(
        55.0,
        55.0,
        mode="ratio_deficit",
        delta=0.02,
        gamma=0.55,
        baseline_pace=60.0,
        candidate_pace=60.0,
    )
    throttled = calculate_metric_score(
        55.0,
        29.0,
        mode="ratio_deficit",
        delta=0.02,
        gamma=0.55,
        baseline_pace=60.0,
        candidate_pace=30.0,
    )

    assert honest.score == pytest.approx(100.0)
    assert throttled.score < 50.0


def test_ratio_deficit_removes_average_fps_above_60_bonus() -> None:
    score = calculate_metric_score(
        56.38,
        55.58,
        mode="ratio_deficit",
        delta=0.02,
        gamma=0.55,
        baseline_pace=62.34,
        candidate_pace=60.0,
    )

    assert score.effective_baseline == pytest.approx(56.38 / 62.34)
    assert score.effective_candidate == pytest.approx(55.58 / 60.0)
    assert score.effective_candidate > score.effective_baseline
    assert score.score == pytest.approx(112.27, abs=0.02)


def test_metric_scores_clamp_to_symmetric_bounds() -> None:
    upper = calculate_metric_score(
        1000.0,
        0.0,
        mode="damped_lower",
        delta=0.1,
        gamma=1.0,
        score_floor=25.0,
        score_cap=400.0,
    )
    lower = calculate_metric_score(
        0.0,
        1000.0,
        mode="damped_lower",
        delta=0.1,
        gamma=1.0,
        score_floor=25.0,
        score_cap=400.0,
    )

    assert upper.score == 400.0
    assert upper.capped is True
    assert upper.clamped_low is False
    assert lower.score == 25.0
    assert lower.capped is False
    assert lower.clamped_low is True


def test_low_cpu_noise_floor_keeps_small_usage_gains_distinct() -> None:
    noise_floor = calculate_metric_score(
        1.5,
        0.43,
        mode="damped_lower",
        delta=0.25,
        gamma=0.7,
    )
    modest_gain = calculate_metric_score(
        1.5,
        0.8,
        mode="damped_lower",
        delta=0.25,
        gamma=0.7,
    )

    assert noise_floor.score - modest_gain.score > 40.0
    assert noise_floor.score > 190.0
    assert modest_gain.score > 140.0


def test_aggregate_payload_carries_collection_and_scoring_versions(
    sample_runs,
) -> None:
    config = load_scoring_config(DEFAULT_WEIGHTS_PATH)
    aggregates = aggregate_records(
        sample_runs, jitter_threshold=float(config["jitter_threshold"])
    )
    scores = evaluate_scores(aggregates, config)
    payload = build_aggregate_payload(
        AggregateBundle(runs=tuple(sample_runs), aggregates=tuple(aggregates)),
        scores,
        DEFAULT_WEIGHTS_PATH,
        scoring_version=str(config["scoring_version"]),
    )

    assert payload["spec_version"] == "1.1"
    assert payload["scoring_version"] == "1.0"
    assert all(score["score_floor"] == 25.0 for score in payload["scores"])
    assert all(score["score_cap"] == 400.0 for score in payload["scores"])


def test_end_to_end_scores_are_computed_for_both_platforms(sample_runs) -> None:
    config = load_scoring_config(DEFAULT_WEIGHTS_PATH)
    aggregates = aggregate_records(
        sample_runs, jitter_threshold=float(config["jitter_threshold"])
    )
    scores = evaluate_scores(aggregates, config)
    by_group = {score["platform_group"]: score for score in scores}

    assert set(by_group) == {"pc", "android"}
    assert by_group["pc"]["baseline_engine_id"] == "wolf_original"
    assert by_group["android"]["baseline_engine_id"] == "hbox_mv"
    assert by_group["pc"]["overall_score"] > 100.0
    assert by_group["android"]["overall_score"] > 100.0
    assert by_group["pc"]["scoring_version"] == "1.0"
    assert by_group["android"]["scoring_version"] == "1.0"
    assert set(by_group["pc"]["subscores"]) == {
        "load",
        "smoothness",
        "efficiency",
    }
    assert set(by_group["android"]["subscores"]) == {
        "load",
        "smoothness",
        "efficiency",
        "power_thermal",
    }


def test_lwsmf_scoring_config_compares_candidate_to_steam_original() -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "configs"
        / "scoring_weights_lwsmf.json"
    )
    config = load_scoring_config(path)

    assert config["spec_version"] == "1.1"
    assert config["scoring_version"] == "1.0"
    assert config["candidate_engine_id"] == "lwsmf"
    assert config["baseline_engines"] == {
        "pc": "lwsmf_steam_original",
    }
    assert set(config["groups"]) == {"pc"}
    assert set(config["groups"]["pc"]["subscores"]) == {
        "load",
        "smoothness",
        "efficiency",
    }


def _fps_record(run_id: str, target_fps: float) -> RunRecord:
    return RunRecord(
        run_dir=Path(run_id),
        meta={
            "run_id": run_id,
            "platform_group": "pc",
            "engine_id": "candidate",
            "workload_id": "S3b",
            "collection": {"presentmon_target_fps": target_fps},
        },
        summary={
            "frame_pacing": {
                "avg_fps": 60.0,
                "target_fps": target_fps,
            }
        },
    )


def test_load_runs_ignores_quarantine_subtree(tmp_path: Path) -> None:
    raw_root = tmp_path / "raw"
    write_sample_raw_data(raw_root)
    source_meta = next(raw_root.rglob("run_meta.json"))
    quarantined_run = raw_root / "_quarantine" / "bad_120"
    shutil.copytree(source_meta.parent, quarantined_run)

    meta_path = quarantined_run / "run_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.setdefault("collection", {})["presentmon_target_fps"] = 120.0
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    summary_path = quarantined_run / "summary_metrics.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary.setdefault("frame_pacing", {})["target_fps"] = 120.0
    summary_path.write_text(json.dumps(summary), encoding="utf-8")

    records = load_runs(raw_root)
    assert len(records) == expected_sample_run_count()
    assert all("_quarantine" not in record.run_dir.parts for record in records)


def test_aggregate_records_rejects_mixed_target_fps_in_one_group() -> None:
    records = [
        _fps_record("run60_a", 60.0),
        _fps_record("run60_b", 60.0),
        _fps_record("run120", 120.0),
    ]

    with pytest.raises(ScoringError) as exc_info:
        aggregate_records(records)
    message = str(exc_info.value)
    assert "run60_a" in message
    assert "run120" in message
    assert "60 FPS" in message
    assert "120 FPS" in message


def test_aggregate_records_rejects_meta_summary_target_fps_mismatch() -> None:
    record = _fps_record("contradictory", 60.0)
    record.summary["frame_pacing"]["target_fps"] = 120.0

    with pytest.raises(ScoringError, match="contradictory"):
        aggregate_records([record])


def test_aggregate_records_rejects_historical_default_with_non_60_fps() -> None:
    historical = RunRecord(
        run_dir=Path("historical"),
        meta={
            "run_id": "historical",
            "platform_group": "pc",
            "engine_id": "candidate",
            "workload_id": "S3b",
        },
        summary={"frame_pacing": {"avg_fps": 60.0}},
    )

    with pytest.raises(ScoringError, match="historical default 60 FPS"):
        aggregate_records(
            [historical, _fps_record("explicit_120", 120.0)]
        )


def test_evaluate_scores_rejects_cross_engine_target_fps_mismatch(
    sample_runs,
) -> None:
    config = load_scoring_config(DEFAULT_WEIGHTS_PATH)
    aggregates = copy.deepcopy(
        aggregate_records(
            sample_runs,
            jitter_threshold=float(config["jitter_threshold"]),
        )
    )
    baseline_engine = str(config["baseline_engines"]["pc"])
    candidate_engine = str(config["candidate_engine_id"])
    for aggregate in aggregates:
        if (
            aggregate["platform_group"] == "pc"
            and aggregate["workload_id"] == "S3b"
        ):
            if aggregate["engine_id"] == baseline_engine:
                aggregate["target_fps"] = 60.0
            elif aggregate["engine_id"] == candidate_engine:
                aggregate["target_fps"] = 120.0

    with pytest.raises(ScoringError, match="cross-engine target_fps"):
        evaluate_scores(aggregates, config)


def test_historical_runs_without_target_fps_remain_aggregatable_and_scorable(
    sample_runs,
) -> None:
    historical: list[RunRecord] = []
    for record in sample_runs:
        meta = copy.deepcopy(record.meta)
        collection = meta.get("collection")
        if isinstance(collection, dict):
            collection.pop("presentmon_target_fps", None)
        summary = copy.deepcopy(record.summary)
        frame_pacing = summary.get("frame_pacing")
        if isinstance(frame_pacing, dict):
            frame_pacing.pop("target_fps", None)
        historical.append(
            RunRecord(
                run_dir=record.run_dir,
                meta=meta,
                summary=summary,
            )
        )

    config = load_scoring_config(DEFAULT_WEIGHTS_PATH)
    aggregates = aggregate_records(
        historical,
        jitter_threshold=float(config["jitter_threshold"]),
    )
    assert all("target_fps" not in aggregate for aggregate in aggregates)
    scores = evaluate_scores(aggregates, config)
    assert scores


def _steady_fps_record(
    run_id: str,
    target_fps: float,
    avg_fps: float,
    workload_id: str = "S3b",
    run_dir: Path | None = None,
) -> RunRecord:
    record = _fps_record(run_id, target_fps)
    return RunRecord(
        run_dir=run_dir if run_dir is not None else Path(run_id),
        meta={**record.meta, "workload_id": workload_id},
        summary={"frame_pacing": {"avg_fps": avg_fps, "target_fps": target_fps}},
    )


@pytest.mark.parametrize("workload_id", ["S2", "S3a", "S3b"])
def test_aggregate_records_rejects_steady_state_fps_exceeding_declared_target(
    workload_id: str,
) -> None:
    records = [
        _steady_fps_record("r1", 60.0, 119.9, workload_id),
        _steady_fps_record("r2", 60.0, 120.0, workload_id),
        _steady_fps_record("r3", 60.0, 120.1, workload_id),
    ]

    with pytest.raises(ScoringError) as exc_info:
        aggregate_records(records)
    message = str(exc_info.value)
    assert workload_id in message
    assert "target_fps=60" in message
    assert "120.00" in message


def test_aggregate_records_allows_nonsteady_s1_above_target_fps() -> None:
    records = [
        _steady_fps_record(f"s1_{index}", 60.0, 120.0, "S1")
        for index in range(3)
    ]

    aggregates = aggregate_records(records)

    assert aggregates[0]["metrics"]["frame_pacing.avg_fps"]["median"] == 120.0


def test_aggregate_records_allows_steady_state_at_declared_high_target() -> None:
    records = [
        _steady_fps_record("r1", 120.0, 119.8, "S3b"),
        _steady_fps_record("r2", 120.0, 120.0, "S3b"),
    ]

    aggregates = aggregate_records(records)

    assert aggregates[0]["target_fps"] == 120.0


def test_evaluate_scores_rejects_steady_state_fps_above_declared_target(
    sample_runs,
) -> None:
    config = load_scoring_config(DEFAULT_WEIGHTS_PATH)
    aggregates = copy.deepcopy(
        aggregate_records(
            sample_runs,
            jitter_threshold=float(config["jitter_threshold"]),
        )
    )
    for aggregate in aggregates:
        if aggregate["platform_group"] == "pc" and aggregate["workload_id"] == "S3b":
            aggregate["target_fps"] = 60.0
            aggregate["metrics"]["frame_pacing.avg_fps"]["median"] = 115.0

    with pytest.raises(ScoringError) as exc_info:
        evaluate_scores(aggregates, config)
    assert "S3b" in str(exc_info.value)
    assert "115.00" in str(exc_info.value)


def test_load_runs_rejects_mode_metadata_conflicting_with_declared_fps(
    tmp_path: Path,
) -> None:
    raw_root = tmp_path / "raw"
    write_sample_raw_data(raw_root)
    source_meta = next(raw_root.rglob("run_meta.json"))
    run_dir = tmp_path / "batch_90fps" / source_meta.parent.name
    shutil.copytree(source_meta.parent, run_dir)

    meta_path = run_dir / "run_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.setdefault("collection", {})["presentmon_target_fps"] = 60.0
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    summary_path = run_dir / "summary_metrics.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary.setdefault("frame_pacing", {})["target_fps"] = 60.0
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    (tmp_path / "batch_90fps" / "mode_metadata.json").write_text(
        json.dumps({"target_fps": 90}), encoding="utf-8"
    )

    records = load_runs(run_dir)
    with pytest.raises(ScoringError) as exc_info:
        aggregate_records(records)
    message = str(exc_info.value)
    assert "mode_metadata" in message
    assert "60" in message and "90" in message


def test_load_runs_rejects_stale_60_fps_declaration_when_mode_metadata_is_120(
    tmp_path: Path,
) -> None:
    raw_root = tmp_path / "raw"
    write_sample_raw_data(raw_root)
    source_meta = next(raw_root.rglob("run_meta.json"))
    run_dir = tmp_path / "batch_120fps" / source_meta.parent.name
    shutil.copytree(source_meta.parent, run_dir)

    meta_path = run_dir / "run_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.setdefault("collection", {})["presentmon_target_fps"] = 60.0
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    summary_path = run_dir / "summary_metrics.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary.setdefault("frame_pacing", {})["target_fps"] = 60.0
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    (tmp_path / "batch_120fps" / "mode_metadata.json").write_text(
        json.dumps({"target_fps": 120}), encoding="utf-8"
    )

    records = load_runs(run_dir)
    with pytest.raises(ScoringError, match="120"):
        aggregate_records(records)


def test_mode_metadata_consistent_target_fps_passes_and_absence_is_compatible(
    tmp_path: Path,
    sample_runs,
) -> None:
    raw_root = tmp_path / "raw"
    write_sample_raw_data(raw_root)
    batch_dir = tmp_path / "batch_60fps"
    run_dirs = sorted({path.parent for path in raw_root.rglob("run_meta.json")})
    for source_dir in run_dirs:
        shutil.copytree(source_dir, batch_dir / source_dir.name)
    (batch_dir / "mode_metadata.json").write_text(
        json.dumps({"target_fps": 60}), encoding="utf-8"
    )

    matched = load_runs(batch_dir)
    assert aggregate_records(matched)

    no_metadata_dir = tmp_path / "batch_no_metadata"
    shutil.copytree(batch_dir / run_dirs[0].name, no_metadata_dir / run_dirs[0].name)
    without_metadata = load_runs(no_metadata_dir)
    assert aggregate_records(without_metadata)
    assert aggregate_records(sample_runs)



def _rpt01_aggregate(
    engine_id: str, target_fps: float | None, avg_fps: float
) -> dict:
    aggregate = {
        "platform_group": "pc",
        "engine_id": engine_id,
        "workload_id": "S3b",
        "metrics": {"frame_pacing.avg_fps": {"median": avg_fps}},
    }
    if target_fps is not None:
        aggregate["target_fps"] = target_fps
    return aggregate


def _rpt01_config() -> dict:
    return {
        "score_floor": 25.0,
        "score_cap": 400.0,
        "scoring_version": "1.0",
        "baseline_engines": {"pc": "wolf_original"},
        "candidate_engine_id": "imouto_life_monochrome",
        "groups": {
            "pc": {
                "weights": {"fps": 1.0},
                "subscores": {
                    "fps": {
                        "label_zh": "帧率",
                        "label_en": "FPS",
                        "weight": 1.0,
                        "metrics": [
                            {
                                "id": "avg_fps_ratio",
                                "workload_id": "S3b",
                                "metric": "frame_pacing.avg_fps",
                                "pace_metric": "frame_pacing.avg_fps",
                                "direction": "higher",
                                "mode": "ratio_deficit",
                                "delta": 0.1,
                                "gamma": 1.0,
                                "target_fps": 60.0,
                            }
                        ],
                    }
                },
            }
        },
    }


def test_rpt01_scoring_uses_batch_target_fps_not_weight_file_60() -> None:
    aggregates = [
        _rpt01_aggregate("wolf_original", 120.0, 118.0),
        _rpt01_aggregate("imouto_life_monochrome", 120.0, 112.0),
    ]
    scores = evaluate_scores(aggregates, _rpt01_config())
    metric = scores[0]["subscores"]["fps"]["metrics"][0]
    assert metric["target_fps"] == 120.0
    expected = calculate_metric_score(
        118.0,
        112.0,
        mode="ratio_deficit",
        delta=0.1,
        gamma=1.0,
        score_floor=25.0,
        score_cap=400.0,
        baseline_pace=118.0,
        candidate_pace=112.0,
        target_fps=120.0,
    )
    assert metric["score"] == pytest.approx(expected.score)
    assert metric["score"] < 100.0


def test_rpt01_scoring_falls_back_to_config_target_fps_when_missing() -> None:
    aggregates = [
        _rpt01_aggregate("wolf_original", None, 118.0),
        _rpt01_aggregate("imouto_life_monochrome", None, 112.0),
    ]
    scores = evaluate_scores(aggregates, _rpt01_config())
    metric = scores[0]["subscores"]["fps"]["metrics"][0]
    assert metric["target_fps"] == 60.0
    assert metric["score"] == pytest.approx(100.0)


def _metric_map_for_group(config: dict, group: str) -> dict[str, dict]:
    return {
        metric["id"]: metric
        for subscore in config["groups"][group]["subscores"].values()
        for metric in subscore["metrics"]
    }


def test_v1_0_scoring_version_and_metric_sets_complete() -> None:
    root = Path(__file__).resolve().parents[1]
    main_path = root / "configs" / "scoring_weights.json"
    lwsmf_path = root / "configs" / "scoring_weights_lwsmf.json"

    config = load_scoring_config(main_path)
    assert config["scoring_version"] == "1.0"
    assert config["score_floor"] == 25.0
    assert config["score_cap"] == 400.0
    assert config["jitter_threshold"] == 0.15
    assert config["baseline_engines"] == {"pc": "wolf_original", "android": "hbox_mv"}
    assert config["candidate_engine_id"] == "imouto_life_monochrome"

    expected_load = {"s1_cold_start_tti", "s2_save_load", "s3b_night_ui_open"}
    expected_smooth = {
        "s3a_low_1pct_fps",
        "s3b_low_1pct_fps",
        "s2_p99_frame_ms",
        "s3a_p99_frame_ms",
        "s3b_p99_frame_ms",
        "s3a_jank_1_5x_pct",
        "s3b_jank_1_5x_pct",
        "s3b_max_frame_ms",
    }
    expected_pc_eff = {
        "s2_ram_median_mb",
        "s3b_ram_peak_mb",
        "s3b_vram_median_mb",
        "s3a_cpu_avg_pct",
        "s3b_cpu_avg_pct",
    }
    pc_subs = config["groups"]["pc"]["subscores"]
    assert config["groups"]["pc"]["weights"] == {
        "load": 0.3, "smoothness": 0.4, "efficiency": 0.3,
    }
    assert {m["id"] for m in pc_subs["load"]["metrics"]} == expected_load
    assert {m["id"] for m in pc_subs["smoothness"]["metrics"]} == expected_smooth
    assert {m["id"] for m in pc_subs["efficiency"]["metrics"]} == expected_pc_eff
    assert sum(len(s["metrics"]) for s in pc_subs.values()) == 16

    a_subs = config["groups"]["android"]["subscores"]
    expected_a_eff = {
        "s2_ram_median_mb", "s3b_ram_peak_mb",
        "s3a_cpu_avg_pct", "s3b_cpu_avg_pct",
    }
    assert config["groups"]["android"]["weights"] == {
        "load": 0.25, "smoothness": 0.3,
        "efficiency": 0.2, "power_thermal": 0.25,
    }
    assert {m["id"] for m in a_subs["load"]["metrics"]} == expected_load
    assert {m["id"] for m in a_subs["smoothness"]["metrics"]} == expected_smooth
    assert {m["id"] for m in a_subs["efficiency"]["metrics"]} == expected_a_eff
    assert {m["id"] for m in a_subs["power_thermal"]["metrics"]} == {
        "s4_net_power_mw", "s4_temp_delta_c", "s4_late_1pct_fps_ratio",
    }
    assert sum(len(s["metrics"]) for s in a_subs.values()) == 18

    a_pt = {m["id"]: m for m in a_subs["power_thermal"]["metrics"]}
    late = a_pt["s4_late_1pct_fps_ratio"]
    assert late["metric"] == "power_thermal.late_1pct_fps_ratio"
    assert late["mode"] == "deficit_from_one"
    assert late["direction"] == "higher"
    assert late["delta"] == pytest.approx(0.03)
    assert late["gamma"] == pytest.approx(0.6)

    lw = load_scoring_config(lwsmf_path)
    assert lw["scoring_version"] == "1.0"
    assert lw["baseline_engines"] == {"pc": "lwsmf_steam_original"}
    assert lw["candidate_engine_id"] == "lwsmf"
    assert sum(len(s["metrics"]) for s in lw["groups"]["pc"]["subscores"].values()) == 16


def test_deficit_from_one_formula_boundaries_monotonicity_and_clamps() -> None:
    kwargs = dict(mode="deficit_from_one", delta=0.03, gamma=0.6)
    equal = calculate_metric_score(0.85, 0.85, **kwargs)
    assert equal.raw_score == pytest.approx(100.0)
    assert equal.score == pytest.approx(100.0)

    b, c, delta, gamma = 0.80, 0.90, 0.03, 0.6
    exact = calculate_metric_score(b, c, mode="deficit_from_one", delta=delta, gamma=gamma)
    expected_raw = 100.0 * (((1.0 - b + delta) / (1.0 - c + delta)) ** gamma)
    assert exact.raw_score == pytest.approx(expected_raw)
    assert exact.effective_baseline == pytest.approx(0.80)
    assert exact.effective_candidate == pytest.approx(0.90)

    # Higher full-score ratio (closer to 1.0) must yield higher score.
    scores_seq = [
        calculate_metric_score(0.7, cand, **kwargs).score
        for cand in (0.4, 0.6, 0.8, 0.95, 1.0)
    ]
    assert all(
        scores_seq[i] < scores_seq[i + 1] for i in range(len(scores_seq) - 1)
    )

    # Out-of-range inputs are clamped into [0, 1].
    clamped_up = calculate_metric_score(-0.3, 1.4, **kwargs)
    direct_up = calculate_metric_score(0.0, 1.0, **kwargs)
    assert clamped_up.effective_baseline == pytest.approx(0.0)
    assert clamped_up.effective_candidate == pytest.approx(1.0)
    assert clamped_up.raw_score == pytest.approx(direct_up.raw_score)
    assert clamped_up.capped is True
    assert clamped_up.score == 400.0

    clamped_low_inputs = calculate_metric_score(1.4, -0.3, **kwargs)
    assert clamped_low_inputs.effective_baseline == pytest.approx(1.0)
    assert clamped_low_inputs.effective_candidate == pytest.approx(0.0)
    assert clamped_low_inputs.clamped_low is True
    assert clamped_low_inputs.score == 25.0

    floor = calculate_metric_score(
        1.0, 0.0, mode="deficit_from_one", delta=0.01, gamma=1.0
    )
    assert floor.clamped_low is True
    assert floor.score == 25.0

    with pytest.raises(ValueError):
        calculate_metric_score(0.8, 0.9, mode="deficit_from_one", delta=0.0, gamma=0.6)
    with pytest.raises(ValueError):
        calculate_metric_score(0.8, 0.9, mode="deficit_from_one", delta=0.03, gamma=0.0)


def _pc_record_with_ram_source(run_id: str, source: str | None, *, omit: bool = False) -> RunRecord:
    collection: dict = {"presentmon_target_fps": 60.0}
    if not omit:
        collection["ram_metric_source"] = source
    return RunRecord(
        run_dir=Path(run_id),
        meta={
            "run_id": run_id,
            "platform_group": "pc",
            "engine_id": "wolf_original",
            "workload_id": "S2",
            "collection": collection,
        },
        summary={"frame_pacing": {"avg_fps": 60.0, "p99_frame_ms": 20.0}},
    )


@pytest.mark.parametrize("other_kind", ["legacy", "missing", "none_value"])
def test_ram_metric_source_mixed_batches_fail_closed(other_kind: str) -> None:
    new_records = [
        _pc_record_with_ram_source("new_1", "win32_working_set_shared0_pages"),
        _pc_record_with_ram_source("new_2", "win32_working_set_shared0_pages"),
    ]
    if other_kind == "legacy":
        other = _pc_record_with_ram_source("old_1", "psutil_privateusage_legacy")
    elif other_kind == "missing":
        other = _pc_record_with_ram_source("old_2", None, omit=True)
    else:
        other = _pc_record_with_ram_source("old_3", None)

    with pytest.raises(ScoringError, match="ram_metric_source"):
        aggregate_records([*new_records, other])


def test_ram_metric_source_uniform_and_cli_fail_closed(tmp_path: Path) -> None:
    import scripts.report.aggregate as agg_mod

    uniform = [
        _pc_record_with_ram_source("u1", "win32_working_set_shared0_pages"),
        _pc_record_with_ram_source("u2", "win32_working_set_shared0_pages"),
    ]
    assert aggregate_records(uniform)

    raw_root = tmp_path / "mixed_raw"
    write_sample_raw_data(raw_root, inject_jitter=False)
    meta_path = next(raw_root.glob("sample_pc_wolf_original_S1_r1/run_meta.json"))
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["collection"]["ram_metric_source"] = "psutil_privateusage_legacy"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    with pytest.raises(ScoringError, match="ram_metric_source"):
        aggregate_directory(raw_root, DEFAULT_WEIGHTS_PATH)

    out_json = tmp_path / "should_not_exist.json"
    rc = agg_mod.main([
        "--input", str(raw_root),
        "--weights", str(DEFAULT_WEIGHTS_PATH),
        "--output", str(out_json),
    ])
    assert rc == 1
    assert not out_json.exists()

    # Baseline-vs-candidate cross-end mismatch (both runs individually valid markers) also fails.
    raw_root2 = tmp_path / "cross_end_raw"
    write_sample_raw_data(raw_root2, inject_jitter=False)
    for rmeta_path in raw_root2.rglob("run_meta.json"):
        m = json.loads(rmeta_path.read_text(encoding="utf-8"))
        if m["engine_id"] == "imouto_life_monochrome":
            m["collection"]["ram_metric_source"] = "psutil_privateusage_legacy"
            rmeta_path.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
    with pytest.raises(ScoringError, match="ram_metric_source"):
        aggregate_directory(raw_root2, DEFAULT_WEIGHTS_PATH)
