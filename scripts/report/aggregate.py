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


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _discover_run_dirs(root: Path) -> list[Path]:
    candidates: set[Path] = set()
    for marker_name in ("run_meta.json", "summary_metrics.json"):
        for marker in root.rglob(marker_name):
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


def aggregate_records(
    records: Sequence[RunRecord], jitter_threshold: float = 0.15
) -> list[dict[str, Any]]:
    if not math.isfinite(jitter_threshold) or jitter_threshold <= 0.0:
        raise ValueError("jitter_threshold must be a finite number > 0")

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
        samples_by_metric: dict[str, list[float]] = {}
        for record in group:
            for metric_name, value in _flatten_numeric_metrics(
                record.summary
            ).items():
                samples_by_metric.setdefault(metric_name, []).append(value)

        aggregated_metrics: dict[str, dict[str, float | None]] = {}
        jitter_metrics: list[dict[str, Any]] = []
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
            over_threshold = (
                range_ratio is None or range_ratio > jitter_threshold
            ) and maximum > minimum
            if over_threshold:
                jitter_metrics.append(
                    {
                        "metric": metric_name,
                        "range_ratio": range_ratio,
                    }
                )

        aggregates.append(
            {
                "platform_group": platform_group,
                "engine_id": engine_id,
                "workload_id": workload_id,
                "round_count": len(group),
                "run_ids": [str(record.meta["run_id"]) for record in group],
                "metrics": dict(sorted(aggregated_metrics.items())),
                "jitter_warning": bool(jitter_metrics),
                "jitter_threshold": jitter_threshold,
                "jitter_metrics": jitter_metrics,
            }
        )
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
    for key in ("score_cap", "jitter_threshold"):
        value = config.get(key)
        if not _is_finite_number(value) or float(value) <= 0.0:
            raise ScoringError(f"scoring config {key} must be a finite number > 0")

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
    epsilon = metric.get("epsilon")
    if not _is_finite_number(epsilon) or float(epsilon) <= 0.0:
        raise ScoringError(
            f"{context}/{metric.get('id', '?')}: epsilon must be a finite number > 0"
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
    direction: str,
    epsilon: float,
    score_cap: float,
) -> MetricScore:
    values = (baseline_value, candidate_value, epsilon, score_cap)
    if any(not _is_finite_number(value) for value in values):
        raise ValueError("metric score inputs must be finite numbers")
    if epsilon <= 0.0:
        raise ValueError("epsilon must be > 0")
    if score_cap <= 0.0:
        raise ValueError("score_cap must be > 0")

    if direction == "lower":
        if baseline_value < 0.0:
            raise ValueError("lower-is-better baseline value must be >= 0")
        raw_score = 100.0 * baseline_value / max(candidate_value, epsilon)
    elif direction == "higher":
        if candidate_value < 0.0:
            raise ValueError("higher-is-better candidate value must be >= 0")
        raw_score = 100.0 * candidate_value / max(baseline_value, epsilon)
    else:
        raise ValueError("direction must be 'lower' or 'higher'")

    capped = raw_score > score_cap
    return MetricScore(
        raw_score=raw_score,
        score=min(raw_score, score_cap),
        capped=capped,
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


def _metric_median(
    index: Mapping[tuple[str, str, str], Mapping[str, Any]],
    platform_group: str,
    engine_id: str,
    workload_id: str,
    metric_path: str,
    role: str,
) -> float:
    aggregate = index.get((platform_group, engine_id, workload_id))
    if aggregate is None:
        raise ScoringError(
            f"{platform_group}/{workload_id}: missing {role} aggregate for "
            f"engine {engine_id!r}"
        )
    metric = aggregate.get("metrics", {}).get(metric_path)
    if not isinstance(metric, Mapping) or not _is_finite_number(metric.get("median")):
        raise ScoringError(
            f"{platform_group}/{engine_id}/{workload_id}/{metric_path}: "
            f"missing {role} median"
        )
    return float(metric["median"])


def evaluate_scores(
    aggregates: Sequence[Mapping[str, Any]], config: Mapping[str, Any]
) -> list[dict[str, Any]]:
    index = _aggregate_index(aggregates)
    present_groups = {
        str(aggregate["platform_group"]) for aggregate in aggregates
    }
    score_cap = float(config["score_cap"])
    baseline_engines = config["baseline_engines"]
    candidate_engine = str(config["candidate_engine_id"])
    results: list[dict[str, Any]] = []

    for group_name, group_config in config["groups"].items():
        if group_name not in present_groups:
            continue
        baseline_engine = str(baseline_engines[group_name])
        weights = {
            name: float(weight)
            for name, weight in group_config["weights"].items()
        }
        subscore_results: dict[str, dict[str, Any]] = {}
        all_metrics: list[dict[str, Any]] = []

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
                score = calculate_metric_score(
                    baseline_value,
                    candidate_value,
                    str(metric_config["direction"]),
                    float(metric_config["epsilon"]),
                    score_cap,
                )
                detail = {
                    "id": str(metric_config["id"]),
                    "workload_id": str(metric_config["workload_id"]),
                    "metric": str(metric_config["metric"]),
                    "direction": str(metric_config["direction"]),
                    "epsilon": float(metric_config["epsilon"]),
                    "baseline_value": baseline_value,
                    "candidate_value": candidate_value,
                    "raw_score": score.raw_score,
                    "score": score.score,
                    "capped": score.capped,
                }
                metric_results.append(detail)
                all_metrics.append(detail)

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
        results.append(
            {
                "platform_group": group_name,
                "baseline_engine_id": baseline_engine,
                "candidate_engine_id": candidate_engine,
                "baseline_score": 100.0,
                "overall_score": min(overall_score, score_cap),
                "overall_capped": overall_score > score_cap,
                "score_cap": score_cap,
                "subscores": subscore_results,
                "capped_metric_ids": capped_ids,
            }
        )
    return results


def aggregate_directory(
    input_path: str | Path,
    weights_path: str | Path = DEFAULT_WEIGHTS_PATH,
) -> AggregateBundle:
    config = load_scoring_config(weights_path)
    records = load_runs(input_path)
    aggregates = aggregate_records(
        records, jitter_threshold=float(config["jitter_threshold"])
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
) -> dict[str, Any]:
    return {
        "suite": SUITE_NAME,
        "spec_version": SPEC_VERSION,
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
        default="raw_data",
        help="Directory containing raw_data/<run_id> captures.",
    )
    parser.add_argument(
        "--weights",
        default=str(DEFAULT_WEIGHTS_PATH),
        help="Path to scoring_weights.json.",
    )
    parser.add_argument(
        "--output",
        help="Optional JSON output path; stdout is used when omitted.",
    )
    args = parser.parse_args(argv)

    try:
        config = load_scoring_config(args.weights)
        bundle = aggregate_directory(args.input, args.weights)
        scores = evaluate_scores(bundle.aggregates, config)
        payload = build_aggregate_payload(bundle, scores, args.weights)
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
