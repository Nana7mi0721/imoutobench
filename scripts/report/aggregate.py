from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

try:
    from .schema import (
        SchemaValidationError,
        SUITE_NAME,
        SPEC_VERSION,
        validate_run_dir,
    )
except ImportError:
    from schema import (  # type: ignore[no-redef]
        SchemaValidationError,
        SUITE_NAME,
        SPEC_VERSION,
        validate_run_dir,
    )

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_WEIGHTS_PATH = ROOT_DIR / "configs" / "scoring_weights.json"
METRIC_SECTIONS = (
    "storage",
    "latency_ms",
    "frame_pacing",
    "resources",
    "power_thermal",
)
VALID_SCORING_MODES = frozenset(
    {
        "ratio_deficit",
        "excess_over_floor",
        "damped_lower",
        "deficit_from_one",
    }
)
IGNORED_DIR_NAMES = frozenset({"_quarantine"})
STEADY_STATE_WORKLOADS = frozenset({"S2", "S3a", "S3b"})
STEADY_STATE_MAX_AVG_FPS_RATIO = 1.25


class ScoringError(ValueError):
    pass


@dataclass(frozen=True)
class RunRecord:
    run_dir: Path
    meta: dict[str, Any]
    summary: dict[str, Any]


@dataclass(frozen=True)
class AggregateBundle:
    runs: tuple[RunRecord, ...]
    aggregates: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class MetricScore:
    raw_score: float
    score: float
    capped: bool
    clamped_low: bool = False
    effective_baseline: float | None = None
    effective_candidate: float | None = None
    mode: str = "damped_lower"


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _presentmon_lost_etw_events(meta: Mapping[str, Any]) -> int | None:
    value = meta.get("presentmon_lost_etw_events")
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value >= 0
    ):
        return value
    return None


def _discover_run_dirs(root: Path) -> list[Path]:
    candidates: set[Path] = set()
    for marker_name in ("run_meta.json", "summary_metrics.json"):
        for marker in root.rglob(marker_name):
            relative_parent_parts = marker.relative_to(root).parts[:-1]
            if any(
                part in IGNORED_DIR_NAMES
                or part.startswith("_quarantine")
                or part.startswith("_task_state")
                for part in relative_parent_parts
            ):
                continue
            candidates.add(marker.parent)
    return sorted(candidates, key=lambda path: str(path).casefold())


def load_runs(input_path: str | Path) -> list[RunRecord]:
    root = Path(input_path).resolve()
    if not root.exists():
        raise FileNotFoundError(f"raw data path does not exist: {root}")
    if root.is_file():
        raise ValueError(f"raw data input must be a directory: {root}")

    if (root / "run_meta.json").is_file() or (
        root / "summary_metrics.json"
    ).is_file():
        run_dirs = [root]
    else:
        run_dirs = _discover_run_dirs(root)
    if not run_dirs:
        raise SchemaValidationError(root, ["no raw run directories found"])

    records: list[RunRecord] = []
    seen_run_ids: dict[str, Path] = {}
    for run_dir in run_dirs:
        meta, summary = validate_run_dir(run_dir)
        run_id = str(meta["run_id"])
        if run_id in seen_run_ids:
            raise SchemaValidationError(
                run_dir,
                [
                    f"duplicate run_id {run_id!r}; already found in "
                    f"{seen_run_ids[run_id]}"
                ],
            )
        seen_run_ids[run_id] = run_dir
        records.append(RunRecord(run_dir=run_dir, meta=meta, summary=summary))

    records.sort(
        key=lambda record: (
            str(record.meta["platform_group"]),
            str(record.meta["engine_id"]),
            str(record.meta["workload_id"]),
            int(record.meta["round_index"]),
            str(record.meta["run_id"]),
        )
    )
    return records


def _extract_record_target_fps(record: RunRecord) -> float | None:
    run_id = str(record.meta.get("run_id") or record.run_dir.name)
    frame_pacing = record.summary.get("frame_pacing")
    summary_raw = (
        frame_pacing.get("target_fps")
        if isinstance(frame_pacing, Mapping)
        else None
    )
    collection = record.meta.get("collection")
    meta_raw = (
        collection.get("presentmon_target_fps")
        if isinstance(collection, Mapping)
        else None
    )

    def parse(value: Any, field_name: str) -> float | None:
        if value is None:
            return None
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or float(value) <= 0.0
        ):
            raise ScoringError(
                f"{run_id}: {field_name} must be a finite number > 0"
            )
        return float(value)

    summary_fps = parse(summary_raw, "summary_metrics.frame_pacing.target_fps")
    meta_fps = parse(
        meta_raw,
        "run_meta.collection.presentmon_target_fps",
    )
    if (
        summary_fps is not None
        and meta_fps is not None
        and abs(summary_fps - meta_fps) > 1e-6
    ):
        raise ScoringError(
            f"{run_id}: target_fps mismatch between run_meta "
            f"({meta_fps:g}) and summary_metrics ({summary_fps:g})"
        )
    return meta_fps if meta_fps is not None else summary_fps


def _find_batch_mode_metadata(run_dir: Path) -> Path | None:
    for directory in (run_dir, *run_dir.parents):
        candidate = directory / "mode_metadata.json"
        if candidate.is_file():
            return candidate
    return None


def _parse_positive_fps(value: Any, *, field_name: str, context: str) -> float:
    if not _is_finite_number(value) or float(value) <= 0.0:
        raise ScoringError(f"{context}: {field_name} must be a finite number > 0")
    return float(value)


def _validate_mode_metadata_fps(record: RunRecord) -> None:
    metadata_path = _find_batch_mode_metadata(record.run_dir)
    if metadata_path is None:
        return
    run_id = str(record.meta.get("run_id") or record.run_dir.name)
    context = f"{run_id} (mode_metadata: {metadata_path})"
    try:
        with metadata_path.open("r", encoding="utf-8-sig") as handle:
            metadata = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ScoringError(f"{context}: cannot parse mode_metadata.json: {exc}") from exc
    if not isinstance(metadata, Mapping):
        raise ScoringError(f"{context}: mode_metadata.json must be a JSON object")

    mode_fps = _parse_positive_fps(
        metadata.get("target_fps"),
        field_name="mode_metadata.target_fps",
        context=context,
    )
    frame_pacing = record.summary.get("frame_pacing")
    collection = record.meta.get("collection")
    candidates = (
        (
            "collection.presentmon_target_fps",
            collection.get("presentmon_target_fps")
            if isinstance(collection, Mapping)
            else None,
        ),
        (
            "frame_pacing.target_fps",
            frame_pacing.get("target_fps")
            if isinstance(frame_pacing, Mapping)
            else None,
        ),
    )
    for field_name, value in candidates:
        if value is None:
            continue
        declared_fps = _parse_positive_fps(
            value, field_name=field_name, context=context
        )
        if abs(declared_fps - mode_fps) > 1e-6:
            raise ScoringError(
                f"{context}: {field_name}={declared_fps:g} FPS conflicts with "
                f"batch mode_metadata.json target_fps={mode_fps:g} FPS"
            )


def _check_steady_state_avg_fps_ceiling(
    workload_id: str,
    target_fps: float | None,
    median_avg_fps: float | None,
    *,
    context: str,
) -> None:
    if (
        workload_id not in STEADY_STATE_WORKLOADS
        or target_fps is None
        or median_avg_fps is None
    ):
        return
    limit_fps = target_fps * STEADY_STATE_MAX_AVG_FPS_RATIO
    if median_avg_fps > limit_fps:
        raise ScoringError(
            f"{context}: declared target_fps={target_fps:g} FPS contradicts "
            f"measured median avg_fps={median_avg_fps:.2f} FPS in steady-state "
            f"workload {workload_id} (limit {limit_fps:.2f} FPS = "
            f"{STEADY_STATE_MAX_AVG_FPS_RATIO:g}x target_fps)"
        )


def _validate_group_target_fps(
    platform_group: str,
    engine_id: str,
    workload_id: str,
    records: Sequence[RunRecord],
) -> float | None:
    explicit_buckets: list[tuple[float, list[str]]] = []
    missing_run_ids: list[str] = []
    for record in records:
        target_fps = _extract_record_target_fps(record)
        run_id = str(record.meta.get("run_id") or record.run_dir.name)
        if target_fps is None:
            missing_run_ids.append(run_id)
            continue
        for bucket_fps, run_ids in explicit_buckets:
            if abs(target_fps - bucket_fps) <= 1e-6:
                run_ids.append(run_id)
                break
        else:
            explicit_buckets.append((target_fps, [run_id]))

    if len(explicit_buckets) > 1:
        details = "; ".join(
            f"{target_fps:g} FPS: {', '.join(run_ids)}"
            for target_fps, run_ids in explicit_buckets
        )
        raise ScoringError(
            f"mixed target_fps runs in group "
            f"({platform_group}, {engine_id}, {workload_id}): {details}"
        )

    if explicit_buckets and missing_run_ids:
        explicit_fps, explicit_run_ids = explicit_buckets[0]
        if abs(explicit_fps - 60.0) > 1e-6:
            raise ScoringError(
                f"mixed target_fps runs in group "
                f"({platform_group}, {engine_id}, {workload_id}): "
                f"missing target_fps (historical default 60 FPS): "
                f"{', '.join(missing_run_ids)}; "
                f"{explicit_fps:g} FPS: {', '.join(explicit_run_ids)}"
            )
    return explicit_buckets[0][0] if explicit_buckets else None


def _flatten_numeric_metrics(summary: Mapping[str, Any]) -> dict[str, float]:
    metrics: dict[str, float] = {}
    for section_name in METRIC_SECTIONS:
        section = summary.get(section_name)
        if not isinstance(section, Mapping):
            continue
        for metric_name, value in section.items():
            if _is_finite_number(value):
                metrics[f"{section_name}.{metric_name}"] = float(value)
    return metrics


def _relative_range(minimum: float, maximum: float, median: float) -> float | None:
    spread = maximum - minimum
    if spread == 0.0:
        return 0.0
    if median == 0.0:
        return None
    return spread / abs(median)


def _normalize_jitter_abs_deadbands(
    deadbands: Mapping[str, float] | None,
) -> dict[str, float]:
    if deadbands is None:
        return {}
    if not isinstance(deadbands, Mapping):
        raise ValueError("jitter_abs_deadbands must be a mapping")
    normalized: dict[str, float] = {}
    for metric_name, value in deadbands.items():
        if not isinstance(metric_name, str) or not metric_name.strip():
            raise ValueError(
                "jitter_abs_deadbands metric names must be non-empty strings"
            )
        if not _is_finite_number(value) or float(value) < 0.0:
            raise ValueError(
                f"jitter_abs_deadbands[{metric_name!r}] must be a "
                "finite number >= 0"
            )
        normalized[metric_name] = float(value)
    return normalized


def scored_metrics_by_group_scenario(
    config: Mapping[str, Any],
) -> dict[tuple[str, str], set[str]]:
    """Collect directly scored metrics and their pacing inputs by group/scenario."""
    groups = config.get("groups")
    if not isinstance(groups, Mapping):
        raise ScoringError("scoring config groups must be an object")

    scored: dict[tuple[str, str], set[str]] = {}
    for group_name, group_config in groups.items():
        if not isinstance(group_config, Mapping):
            continue
        subscores = group_config.get("subscores")
        if not isinstance(subscores, Mapping):
            continue
        for subscore_config in subscores.values():
            if not isinstance(subscore_config, Mapping):
                continue
            metrics = subscore_config.get("metrics")
            if not isinstance(metrics, list):
                continue
            for metric_config in metrics:
                if not isinstance(metric_config, Mapping):
                    continue
                workload_id = metric_config.get("workload_id")
                if not isinstance(workload_id, str) or not workload_id.strip():
                    continue
                bucket = scored.setdefault(
                    (str(group_name), workload_id), set()
                )
                for key in ("metric", "pace_metric"):
                    metric_path = metric_config.get(key)
                    if isinstance(metric_path, str) and metric_path.strip():
                        bucket.add(metric_path)
    return scored


def _enforce_pc_ram_metric_source_consistency(
    records: Sequence[RunRecord],
) -> None:
    sources: set[str | None] = set()
    for record in records:
        if record.meta.get("platform_group") != "pc":
            continue
        collection = record.meta.get("collection")
        raw_source = (
            collection.get("ram_metric_source")
            if isinstance(collection, Mapping)
            else None
        )
        sources.add(None if raw_source is None else str(raw_source))
    if len(sources) > 1:
        labels = sorted(
            "<missing>" if source is None else source for source in sources
        )
        raise ScoringError(
            "mixed PC ram_metric_source values in aggregation set; refusing "
            "to mix different RAM metric definitions (e.g. "
            "win32_working_set_shared0_pages with legacy or missing source): "
            + ", ".join(labels)
        )


def aggregate_records(
    records: Sequence[RunRecord],
    jitter_threshold: float = 0.15,
    scored_metrics_by_group_scenario: (
        Mapping[tuple[str, str], set[str]] | None
    ) = None,
    jitter_abs_deadbands: Mapping[str, float] | None = None,
) -> list[dict[str, Any]]:
    _enforce_pc_ram_metric_source_consistency(records)
    if not math.isfinite(jitter_threshold) or jitter_threshold <= 0.0:
        raise ValueError("jitter_threshold must be a finite number > 0")
    deadbands = _normalize_jitter_abs_deadbands(jitter_abs_deadbands)

    grouped: dict[tuple[str, str, str], list[RunRecord]] = {}
    for record in records:
        key = (
            str(record.meta["platform_group"]),
            str(record.meta["engine_id"]),
            str(record.meta["workload_id"]),
        )
        grouped.setdefault(key, []).append(record)

    aggregates: list[dict[str, Any]] = []
    for (platform_group, engine_id, workload_id), group in sorted(grouped.items()):
        for record in group:
            _validate_mode_metadata_fps(record)
        group_target_fps = _validate_group_target_fps(
            platform_group,
            engine_id,
            workload_id,
            group,
        )
        avg_fps_samples = [
            float(record.summary["frame_pacing"]["avg_fps"])
            for record in group
            if isinstance(record.summary.get("frame_pacing"), Mapping)
            and _is_finite_number(
                record.summary["frame_pacing"].get("avg_fps")
            )
        ]
        _check_steady_state_avg_fps_ceiling(
            workload_id,
            group_target_fps,
            float(statistics.median(avg_fps_samples))
            if avg_fps_samples
            else None,
            context=f"({platform_group}, {engine_id}, {workload_id})",
        )
        samples_by_metric: dict[str, list[float]] = {}
        presentmon_lost_etw_events: dict[str, int] = {}
        for record in group:
            lost_events = _presentmon_lost_etw_events(record.meta)
            if lost_events is not None:
                presentmon_lost_etw_events[str(record.meta["run_id"])] = (
                    lost_events
                )
            for metric_name, value in _flatten_numeric_metrics(
                record.summary
            ).items():
                samples_by_metric.setdefault(metric_name, []).append(value)

        scored_metrics: set[str] | None = None
        if scored_metrics_by_group_scenario is not None:
            mapped_metrics = scored_metrics_by_group_scenario.get(
                (platform_group, workload_id), set()
            )
            scored_metrics = set(mapped_metrics or ())

        aggregated_metrics: dict[str, dict[str, float | None]] = {}
        jitter_metrics: list[dict[str, Any]] = []
        observational_jitter_metrics: list[dict[str, Any]] = []
        for metric_name, samples in sorted(samples_by_metric.items()):
            minimum = min(samples)
            maximum = max(samples)
            median = float(statistics.median(samples))
            range_ratio = _relative_range(minimum, maximum, median)
            aggregated_metrics[metric_name] = {
                "median": median,
                "min": minimum,
                "max": maximum,
                "range_ratio": range_ratio,
            }
            spread = maximum - minimum
            abs_deadband = deadbands.get(metric_name, 0.0)
            over_threshold = (
                spread > abs_deadband
                and (range_ratio is None or range_ratio > jitter_threshold)
            )
            if over_threshold:
                entry = {
                    "metric": metric_name,
                    "range_ratio": range_ratio,
                }
                if scored_metrics is None or metric_name in scored_metrics:
                    jitter_metrics.append(entry)
                else:
                    observational_jitter_metrics.append(entry)

        aggregate: dict[str, Any] = {
            "platform_group": platform_group,
            "engine_id": engine_id,
            "workload_id": workload_id,
            "round_count": len(group),
            "run_ids": [str(record.meta["run_id"]) for record in group],
            "metrics": dict(sorted(aggregated_metrics.items())),
            "jitter_warning": bool(jitter_metrics),
            "jitter_threshold": jitter_threshold,
            "jitter_metrics": jitter_metrics,
            "observational_jitter_metrics": observational_jitter_metrics,
        }
        if presentmon_lost_etw_events:
            ordered_losses = dict(sorted(presentmon_lost_etw_events.items()))
            aggregate["presentmon_lost_etw_events"] = sum(
                ordered_losses.values()
            )
            aggregate["presentmon_lost_etw_events_by_run"] = ordered_losses
        if group_target_fps is not None:
            aggregate["target_fps"] = group_target_fps
        aggregates.append(aggregate)
    return aggregates


def load_scoring_config(path: str | Path = DEFAULT_WEIGHTS_PATH) -> dict[str, Any]:
    config_path = Path(path)
    try:
        with config_path.open("r", encoding="utf-8-sig") as handle:
            config = json.load(handle)
    except OSError as exc:
        raise ScoringError(f"cannot read scoring config {config_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ScoringError(
            f"invalid scoring config JSON at line {exc.lineno}, "
            f"column {exc.colno}: {exc.msg}"
        ) from exc

    if not isinstance(config, dict):
        raise ScoringError("scoring config root must be a JSON object")
    if config.get("suite") != SUITE_NAME or config.get("spec_version") != SPEC_VERSION:
        raise ScoringError(
            f"scoring config must declare suite={SUITE_NAME!r} "
            f"and spec_version={SPEC_VERSION!r}"
        )
    scoring_version = config.get("scoring_version", "1.0")
    if not isinstance(scoring_version, str) or not scoring_version.strip():
        raise ScoringError("scoring config scoring_version must be a non-empty string")
    for key in ("score_floor", "score_cap", "jitter_threshold"):
        value = config.get(key)
        if not _is_finite_number(value) or float(value) <= 0.0:
            raise ScoringError(f"scoring config {key} must be a finite number > 0")
    if config.get("jitter_abs_deadbands") is not None:
        try:
            _normalize_jitter_abs_deadbands(config["jitter_abs_deadbands"])
        except ValueError as exc:
            raise ScoringError(f"scoring config {exc}") from exc
    score_floor = float(config["score_floor"])
    score_cap = float(config["score_cap"])
    if not (0.0 < score_floor < 100.0 < score_cap):
        raise ScoringError(
            "scoring config must satisfy "
            "0 < score_floor < 100 < score_cap"
        )

    baseline_engines = config.get("baseline_engines")
    if not isinstance(baseline_engines, dict) or not baseline_engines:
        raise ScoringError("scoring config baseline_engines must be a non-empty object")
    if not isinstance(config.get("candidate_engine_id"), str) or not config[
        "candidate_engine_id"
    ].strip():
        raise ScoringError("scoring config candidate_engine_id must be non-empty")

    groups = config.get("groups")
    if not isinstance(groups, dict) or not groups:
        raise ScoringError("scoring config groups must be a non-empty object")
    for group_name, group_config in groups.items():
        if group_name not in baseline_engines:
            raise ScoringError(
                f"scoring group {group_name!r} has no baseline engine configured"
            )
        _validate_group_config(group_name, group_config)
    return config


def _validate_group_config(group_name: str, group_config: Any) -> None:
    if not isinstance(group_config, dict):
        raise ScoringError(f"group {group_name!r} must be an object")
    weights = group_config.get("weights")
    subscores = group_config.get("subscores")
    if not isinstance(weights, dict) or not isinstance(subscores, dict):
        raise ScoringError(
            f"group {group_name!r} requires weights and subscores objects"
        )
    if set(weights) != set(subscores) or not weights:
        raise ScoringError(
            f"group {group_name!r} weights and subscores must have the same non-empty keys"
        )

    weight_total = 0.0
    for subscore_name, weight in weights.items():
        if not _is_finite_number(weight) or float(weight) <= 0.0:
            raise ScoringError(
                f"group {group_name!r} weight {subscore_name!r} must be > 0"
            )
        weight_total += float(weight)
    if not math.isclose(weight_total, 1.0, rel_tol=0.0, abs_tol=1e-6):
        raise ScoringError(
            f"group {group_name!r} weights must sum to 1.0; got {weight_total:g}"
        )

    for subscore_name, subscore_config in subscores.items():
        if not isinstance(subscore_config, dict):
            raise ScoringError(
                f"group {group_name!r} subscore {subscore_name!r} must be an object"
            )
        metrics = subscore_config.get("metrics")
        if not isinstance(metrics, list) or not metrics:
            raise ScoringError(
                f"group {group_name!r} subscore {subscore_name!r} "
                "requires a non-empty metrics list"
            )
        for metric in metrics:
            _validate_metric_config(group_name, subscore_name, metric)


def _validate_metric_config(
    group_name: str, subscore_name: str, metric: Any
) -> None:
    context = f"{group_name}/{subscore_name}"
    if not isinstance(metric, dict):
        raise ScoringError(f"{context}: metric definition must be an object")
    for key in ("id", "workload_id", "metric"):
        if not isinstance(metric.get(key), str) or not metric[key].strip():
            raise ScoringError(f"{context}: metric {key} must be a non-empty string")
    if metric.get("direction") not in {"lower", "higher"}:
        raise ScoringError(
            f"{context}/{metric.get('id', '?')}: direction must be lower or higher"
        )
    mode = metric.get("mode")
    if mode not in VALID_SCORING_MODES:
        raise ScoringError(
            f"{context}/{metric.get('id', '?')}: mode must be one of "
            f"{sorted(VALID_SCORING_MODES)}"
        )
    delta = metric.get("delta")
    if not _is_finite_number(delta) or float(delta) <= 0.0:
        raise ScoringError(
            f"{context}/{metric.get('id', '?')}: delta must be a finite number > 0"
        )
    gamma = metric.get("gamma")
    if not _is_finite_number(gamma) or not (0.0 < float(gamma) <= 1.0):
        raise ScoringError(
            f"{context}/{metric.get('id', '?')}: "
            "gamma must be a finite number in (0, 1]"
        )
    if mode == "deficit_from_one" and metric.get("direction") != "higher":
        raise ScoringError(
            f"{context}/{metric.get('id', '?')}: deficit_from_one requires direction='higher'"
        )
    if mode in {"ratio_deficit", "excess_over_floor"}:
        pace_metric = metric.get("pace_metric")
        if not isinstance(pace_metric, str) or not pace_metric.strip():
            raise ScoringError(
                f"{context}/{metric.get('id', '?')}: "
                f"{mode} requires a non-empty pace_metric"
            )
        target_fps = metric.get("target_fps")
        if not _is_finite_number(target_fps) or float(target_fps) <= 0.0:
            raise ScoringError(
                f"{context}/{metric.get('id', '?')}: "
                f"{mode} requires target_fps > 0"
            )


def geometric_mean(values: Sequence[float]) -> float:
    if not values:
        raise ValueError("geometric mean requires at least one value")
    if any(not _is_finite_number(value) or float(value) <= 0.0 for value in values):
        raise ValueError("geometric mean values must be finite numbers > 0")
    return math.exp(
        math.fsum(math.log(float(value)) for value in values) / len(values)
    )


def weighted_geometric_mean(
    scores: Mapping[str, float], weights: Mapping[str, float]
) -> float:
    if not scores or set(scores) != set(weights):
        raise ValueError("scores and weights must have the same non-empty keys")
    total_weight = math.fsum(float(weight) for weight in weights.values())
    if not math.isfinite(total_weight) or total_weight <= 0.0:
        raise ValueError("weights must have a positive finite total")
    numerator = 0.0
    for key, score in scores.items():
        if not _is_finite_number(score) or float(score) <= 0.0:
            raise ValueError(f"score for {key!r} must be a finite number > 0")
        weight = float(weights[key])
        if not math.isfinite(weight) or weight < 0.0:
            raise ValueError(f"weight for {key!r} must be finite and >= 0")
        numerator += weight * math.log(float(score))
    return math.exp(numerator / total_weight)


def calculate_metric_score(
    baseline_value: float,
    candidate_value: float,
    *,
    mode: str,
    delta: float,
    gamma: float,
    score_floor: float = 25.0,
    score_cap: float = 400.0,
    baseline_pace: float | None = None,
    candidate_pace: float | None = None,
    target_fps: float = 60.0,
) -> MetricScore:
    if mode not in VALID_SCORING_MODES:
        raise ValueError(f"unsupported scoring mode: {mode!r}")
    core_values = (
        baseline_value,
        candidate_value,
        delta,
        gamma,
        score_floor,
        score_cap,
        target_fps,
    )
    if any(not _is_finite_number(value) for value in core_values):
        raise ValueError("score inputs must be finite numbers")
    if float(delta) <= 0.0:
        raise ValueError("delta must be > 0")
    if not (0.0 < float(gamma) <= 1.0):
        raise ValueError("gamma must be in (0, 1]")
    if not (0.0 < float(score_floor) < 100.0 < float(score_cap)):
        raise ValueError("must satisfy 0 < score_floor < 100 < score_cap")
    if float(target_fps) <= 0.0:
        raise ValueError("target_fps must be > 0")

    baseline = float(baseline_value)
    candidate = float(candidate_value)
    delta_value = float(delta)
    gamma_value = float(gamma)
    target = float(target_fps)

    if mode == "ratio_deficit":
        if baseline_pace is None or candidate_pace is None:
            raise ValueError(
                "ratio_deficit requires baseline_pace and candidate_pace"
            )
        if not (
            _is_finite_number(baseline_pace)
            and _is_finite_number(candidate_pace)
        ):
            raise ValueError("pace values must be finite numbers")
        baseline_ratio = max(
            0.0,
            min(1.0, baseline / max(float(baseline_pace), target)),
        )
        candidate_ratio = max(
            0.0,
            min(1.0, candidate / max(float(candidate_pace), target)),
        )
        baseline_deficit = 1.0 - baseline_ratio
        candidate_deficit = 1.0 - candidate_ratio
        raw_score = 100.0 * (
            (
                (baseline_deficit + delta_value)
                / (candidate_deficit + delta_value)
            )
            ** gamma_value
        )
        effective_baseline = baseline_ratio
        effective_candidate = candidate_ratio
    elif mode == "excess_over_floor":
        if baseline_pace is None or candidate_pace is None:
            raise ValueError(
                "excess_over_floor requires baseline_pace and candidate_pace"
            )
        if not (
            _is_finite_number(baseline_pace)
            and _is_finite_number(candidate_pace)
        ):
            raise ValueError("pace values must be finite numbers")
        baseline_floor = min(
            1000.0 / max(float(baseline_pace), 1.0),
            1000.0 / target,
        )
        candidate_floor = min(
            1000.0 / max(float(candidate_pace), 1.0),
            1000.0 / target,
        )
        effective_baseline = max(0.0, baseline - baseline_floor)
        effective_candidate = max(0.0, candidate - candidate_floor)
        raw_score = 100.0 * (
            (
                (effective_baseline + delta_value)
                / (effective_candidate + delta_value)
            )
            ** gamma_value
        )
    elif mode == "deficit_from_one":
        effective_baseline = max(0.0, min(1.0, baseline))
        effective_candidate = max(0.0, min(1.0, candidate))
        raw_score = 100.0 * (
            (
                (1.0 - effective_baseline + delta_value)
                / (1.0 - effective_candidate + delta_value)
            )
            ** gamma_value
        )
    else:
        effective_baseline = max(0.0, baseline)
        effective_candidate = max(0.0, candidate)
        raw_score = 100.0 * (
            (
                (effective_baseline + delta_value)
                / (effective_candidate + delta_value)
            )
            ** gamma_value
        )

    capped = raw_score > score_cap
    clamped_low = raw_score < score_floor
    return MetricScore(
        raw_score=raw_score,
        score=max(float(score_floor), min(raw_score, float(score_cap))),
        capped=capped,
        clamped_low=clamped_low,
        effective_baseline=effective_baseline,
        effective_candidate=effective_candidate,
        mode=mode,
    )


def _aggregate_index(
    aggregates: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, str, str], Mapping[str, Any]]:
    index: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for aggregate in aggregates:
        key = (
            str(aggregate["platform_group"]),
            str(aggregate["engine_id"]),
            str(aggregate["workload_id"]),
        )
        if key in index:
            raise ScoringError(f"duplicate aggregate key: {key}")
        index[key] = aggregate
    return index


def _aggregate_target_fps(
    aggregate: Mapping[str, Any] | None,
    *,
    context: str,
) -> float | None:
    if aggregate is None or aggregate.get("target_fps") is None:
        return None
    value = aggregate.get("target_fps")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0.0
    ):
        raise ScoringError(
            f"{context}: aggregate target_fps must be a finite number > 0"
        )
    return float(value)


def _metric_median(
    index: Mapping[tuple[str, str, str], Mapping[str, Any]],
    platform_group: str,
    engine_id: str,
    workload_id: str,
    metric_path: str,
    role: str,
) -> float | None:
    aggregate = index.get((platform_group, engine_id, workload_id))
    if aggregate is None:
        return None
    metric = aggregate.get("metrics", {}).get(metric_path)
    if not isinstance(metric, Mapping) or not _is_finite_number(metric.get("median")):
        return None
    return float(metric["median"])


def evaluate_scores(
    aggregates: Sequence[Mapping[str, Any]], config: Mapping[str, Any]
) -> list[dict[str, Any]]:
    index = _aggregate_index(aggregates)
    present_groups = {
        str(aggregate["platform_group"]) for aggregate in aggregates
    }
    score_floor = float(config["score_floor"])
    score_cap = float(config["score_cap"])
    scoring_version = str(config.get("scoring_version", "1.0"))
    baseline_engines = config["baseline_engines"]
    candidate_engine = str(config["candidate_engine_id"])
    results: list[dict[str, Any]] = []

    for group_name, group_config in config["groups"].items():
        if group_name not in present_groups:
            continue
        baseline_engine = str(baseline_engines[group_name])
        workload_ids = {
            str(metric_config["workload_id"])
            for subscore_config in group_config["subscores"].values()
            for metric_config in subscore_config["metrics"]
        }
        for workload_id in sorted(workload_ids):
            baseline_aggregate = index.get(
                (group_name, baseline_engine, workload_id)
            )
            candidate_aggregate = index.get(
                (group_name, candidate_engine, workload_id)
            )
            for role_engine, role_aggregate in (
                (baseline_engine, baseline_aggregate),
                (candidate_engine, candidate_aggregate),
            ):
                if role_aggregate is None:
                    continue
                role_target_fps = _aggregate_target_fps(
                    role_aggregate,
                    context=f"{group_name}/{role_engine}/{workload_id}",
                )
                pacing_metrics = role_aggregate.get("metrics", {}).get(
                    "frame_pacing.avg_fps"
                )
                median_avg_fps = (
                    float(pacing_metrics["median"])
                    if isinstance(pacing_metrics, Mapping)
                    and _is_finite_number(pacing_metrics.get("median"))
                    else None
                )
                _check_steady_state_avg_fps_ceiling(
                    workload_id,
                    role_target_fps,
                    median_avg_fps,
                    context=f"{group_name}/{role_engine}/{workload_id}",
                )
            baseline_fps = _aggregate_target_fps(
                baseline_aggregate,
                context=(
                    f"{group_name}/{baseline_engine}/{workload_id}"
                ),
            )
            candidate_fps = _aggregate_target_fps(
                candidate_aggregate,
                context=(
                    f"{group_name}/{candidate_engine}/{workload_id}"
                ),
            )
            if (
                baseline_fps is not None
                and candidate_fps is not None
                and abs(baseline_fps - candidate_fps) > 1e-6
            ):
                raise ScoringError(
                    f"cross-engine target_fps mismatch for "
                    f"({group_name}, {workload_id}): baseline "
                    f"{baseline_engine}={baseline_fps:g} FPS, candidate "
                    f"{candidate_engine}={candidate_fps:g} FPS"
                )
        weights = {
            name: float(weight)
            for name, weight in group_config["weights"].items()
        }
        subscore_results: dict[str, dict[str, Any]] = {}
        all_metrics: list[dict[str, Any]] = []
        missing_metrics: list[dict[str, Any]] = []

        for subscore_name, subscore_config in group_config["subscores"].items():
            metric_results: list[dict[str, Any]] = []
            for metric_config in subscore_config["metrics"]:
                baseline_value = _metric_median(
                    index,
                    group_name,
                    baseline_engine,
                    str(metric_config["workload_id"]),
                    str(metric_config["metric"]),
                    "baseline",
                )
                candidate_value = _metric_median(
                    index,
                    group_name,
                    candidate_engine,
                    str(metric_config["workload_id"]),
                    str(metric_config["metric"]),
                    "candidate",
                )
                mode = str(metric_config["mode"])
                baseline_pace: float | None = None
                candidate_pace: float | None = None
                missing_fields: list[str] = []
                if baseline_value is None:
                    missing_fields.append("baseline_value")
                if candidate_value is None:
                    missing_fields.append("candidate_value")
                if mode in {"ratio_deficit", "excess_over_floor"}:
                    pace_metric = str(metric_config["pace_metric"])
                    baseline_pace = _metric_median(
                        index,
                        group_name,
                        baseline_engine,
                        str(metric_config["workload_id"]),
                        pace_metric,
                        "baseline pace",
                    )
                    candidate_pace = _metric_median(
                        index,
                        group_name,
                        candidate_engine,
                        str(metric_config["workload_id"]),
                        pace_metric,
                        "candidate pace",
                    )
                    if baseline_pace is None:
                        missing_fields.append("baseline_pace")
                    if candidate_pace is None:
                        missing_fields.append("candidate_pace")
                if missing_fields:
                    missing_metrics.append(
                        {
                            "id": str(metric_config["id"]),
                            "workload_id": str(metric_config["workload_id"]),
                            "metric": str(metric_config["metric"]),
                            "missing_fields": missing_fields,
                        }
                    )
                    continue
                assert baseline_value is not None
                assert candidate_value is not None
                effective_target_fps = (
                    baseline_fps
                    if baseline_fps is not None
                    else (
                        candidate_fps
                        if candidate_fps is not None
                        else float(metric_config.get("target_fps", 60.0))
                    )
                )
                score = calculate_metric_score(
                    baseline_value,
                    candidate_value,
                    mode=mode,
                    delta=float(metric_config["delta"]),
                    gamma=float(metric_config["gamma"]),
                    score_floor=score_floor,
                    score_cap=score_cap,
                    baseline_pace=baseline_pace,
                    candidate_pace=candidate_pace,
                    target_fps=effective_target_fps,
                )
                detail = {
                    "id": str(metric_config["id"]),
                    "workload_id": str(metric_config["workload_id"]),
                    "metric": str(metric_config["metric"]),
                    "direction": str(metric_config["direction"]),
                    "mode": score.mode,
                    "delta": float(metric_config["delta"]),
                    "gamma": float(metric_config["gamma"]),
                    "pace_metric": metric_config.get("pace_metric"),
                    "target_fps": effective_target_fps,
                    "baseline_value": baseline_value,
                    "candidate_value": candidate_value,
                    "baseline_pace": baseline_pace,
                    "candidate_pace": candidate_pace,
                    "effective_baseline": score.effective_baseline,
                    "effective_candidate": score.effective_candidate,
                    "raw_score": score.raw_score,
                    "score": score.score,
                    "capped": score.capped,
                    "clamped_low": score.clamped_low,
                }
                metric_results.append(detail)
                all_metrics.append(detail)

            if not metric_results:
                raise ScoringError(
                    f"{group_name}/{subscore_name}: no complete metrics "
                    f"remain after excluding missing samples"
                )
            subscore_value = geometric_mean(
                [float(metric["score"]) for metric in metric_results]
            )
            subscore_results[subscore_name] = {
                "label_zh": str(subscore_config.get("label_zh", subscore_name)),
                "label_en": str(subscore_config.get("label_en", subscore_name)),
                "weight": weights[subscore_name],
                "score": subscore_value,
                "metrics": metric_results,
            }

        overall_score = weighted_geometric_mean(
            {
                name: float(subscore["score"])
                for name, subscore in subscore_results.items()
            },
            weights,
        )
        capped_ids = [
            str(metric["id"]) for metric in all_metrics if bool(metric["capped"])
        ]
        clamped_low_ids = [
            str(metric["id"])
            for metric in all_metrics
            if bool(metric["clamped_low"])
        ]
        overall_clamped_low = overall_score < score_floor
        overall_capped = overall_score > score_cap
        overall_score = max(score_floor, min(overall_score, score_cap))
        results.append(
            {
                "platform_group": group_name,
                "baseline_engine_id": baseline_engine,
                "candidate_engine_id": candidate_engine,
                "baseline_score": 100.0,
                "overall_score": overall_score,
                "overall_capped": overall_capped,
                "overall_clamped_low": overall_clamped_low,
                "scoring_version": scoring_version,
                "score_floor": score_floor,
                "score_cap": score_cap,
                "subscores": subscore_results,
                "capped_metric_ids": capped_ids,
                "clamped_low_metric_ids": clamped_low_ids,
                "missing_metrics": missing_metrics,
            }
        )
    return results


def aggregate_directory(
    input_path: str | Path,
    weights_path: str | Path = DEFAULT_WEIGHTS_PATH,
) -> AggregateBundle:
    config = load_scoring_config(weights_path)
    records = load_runs(input_path)
    raw_deadbands = config.get("jitter_abs_deadbands")
    deadbands = (
        {
            str(metric_name): float(value)
            for metric_name, value in raw_deadbands.items()
        }
        if isinstance(raw_deadbands, Mapping)
        else None
    )
    aggregates = aggregate_records(
        records,
        jitter_threshold=float(config["jitter_threshold"]),
        scored_metrics_by_group_scenario=scored_metrics_by_group_scenario(
            config
        ),
        jitter_abs_deadbands=deadbands,
    )
    return AggregateBundle(runs=tuple(records), aggregates=tuple(aggregates))


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_aggregate_payload(
    bundle: AggregateBundle,
    scores: Sequence[Mapping[str, Any]],
    weights_path: str | Path,
    scoring_version: str = "1.0",
) -> dict[str, Any]:
    return {
        "suite": SUITE_NAME,
        "spec_version": SPEC_VERSION,
        "scoring_version": scoring_version,
        "weights_sha256": file_sha256(weights_path),
        "aggregate_count": len(bundle.aggregates),
        "aggregates": list(bundle.aggregates),
        "scores": list(scores),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Aggregate ImoutoBench raw runs and compute relative scores."
    )
    parser.add_argument(
        "--input",
        "--raw-dir",
        dest="input",
        default="raw_data",
        help="Directory containing run captures, a batch directory, or raw_data.",
    )
    parser.add_argument(
        "--weights",
        default=str(DEFAULT_WEIGHTS_PATH),
        help="Path to scoring_weights.json.",
    )
    parser.add_argument(
        "--output",
        "--out",
        dest="output",
        help="Optional JSON output path; stdout is used when omitted.",
    )
    args = parser.parse_args(argv)

    try:
        config = load_scoring_config(args.weights)
        bundle = aggregate_directory(args.input, args.weights)
        scores = evaluate_scores(bundle.aggregates, config)
        payload = build_aggregate_payload(
            bundle,
            scores,
            args.weights,
            scoring_version=str(config.get("scoring_version", "1.0")),
        )
    except (OSError, ValueError, SchemaValidationError, ScoringError) as exc:
        print(f"aggregate failed: {exc}", file=sys.stderr)
        return 1

    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered, encoding="utf-8")
        print(f"Wrote {output_path}")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
