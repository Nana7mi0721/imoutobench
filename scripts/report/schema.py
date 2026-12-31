from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

SUITE_NAME = "ImoutoBench"
SPEC_VERSION = "1.1"
PLATFORM_GROUPS = frozenset({"pc", "android"})
WORKLOAD_IDS = frozenset({"S1", "S2", "S3a", "S3b", "S4"})
CACHE_STATES = frozenset({"cold", "warm"})
RESOLUTION_PATTERN = re.compile(r"^(\d+)x(\d+)$")


class SchemaValidationError(ValueError):
    def __init__(self, source: str | Path, errors: Sequence[str]) -> None:
        self.source = str(source)
        self.errors = list(errors)
        details = "\n".join(f"  - {error}" for error in self.errors)
        super().__init__(f"{self.source} schema validation failed:\n{details}")


@dataclass(frozen=True)
class NumberRule:
    minimum: float | None = None
    maximum: float | None = None
    nullable: bool = True
    integer: bool = False
    required: bool = True
    exclusive_minimum: bool = False


SUMMARY_SECTION_RULES: dict[str, dict[str, NumberRule]] = {
    "storage": {
        "package_mb": NumberRule(minimum=0.0),
        "installed_total_mb": NumberRule(minimum=0.0),
    },
    "latency_ms": {
        "cold_start_tti": NumberRule(minimum=0.0),
        "cold_start_engine_ready": NumberRule(minimum=0.0, required=False),
        "save_load": NumberRule(minimum=0.0),
        "night_ui_open": NumberRule(minimum=0.0),
    },
    "frame_pacing": {
        "sample_frames": NumberRule(minimum=0.0, integer=True),
        "avg_fps": NumberRule(minimum=0.0),
        "low_1pct_fps": NumberRule(minimum=0.0),
        "p95_frame_ms": NumberRule(minimum=0.0),
        "p99_frame_ms": NumberRule(minimum=0.0),
        "max_frame_ms": NumberRule(minimum=0.0),
        "jank_gt_16_67ms_pct": NumberRule(minimum=0.0, maximum=100.0),
        "jank_gt_33_33ms_pct": NumberRule(minimum=0.0, maximum=100.0),
        "jank_gt_1_5x_budget_pct": NumberRule(
            minimum=0.0, maximum=100.0, required=False
        ),
        "target_fps": NumberRule(
            minimum=0.0, exclusive_minimum=True, required=False
        ),
        "frame_budget_ms": NumberRule(
            minimum=0.0, exclusive_minimum=True, required=False
        ),
        "jank_gt_1_5x_budget_threshold_ms": NumberRule(
            minimum=0.0, exclusive_minimum=True, required=False
        ),
    },
    "resources": {
        "ram_or_pss_median_mb": NumberRule(minimum=0.0),
        "ram_or_pss_peak_mb": NumberRule(minimum=0.0),
        "vram_median_mb": NumberRule(minimum=0.0),
        "cpu_avg_pct": NumberRule(minimum=0.0, maximum=100.0),
    },
    "power_thermal": {
        "duration_sec": NumberRule(minimum=0.0),
        "avg_power_mw": NumberRule(minimum=0.0),
        "net_power_mw": NumberRule(minimum=0.0),
        "temp_start_c": NumberRule(),
        "temp_end_c": NumberRule(),
        "temp_delta_c": NumberRule(),
        "temp_peak_c": NumberRule(),
        "late_1pct_fps_ratio": NumberRule(minimum=0.0),
    },
}


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _collect_nonempty_string(
    data: Mapping[str, Any], key: str, path: str, errors: list[str]
) -> None:
    if key not in data:
        errors.append(f"{path}.{key}: missing required field")
    elif not _nonempty_string(data[key]):
        errors.append(f"{path}.{key}: expected non-empty string")


def _validate_optional_nonnegative_integer(
    data: Mapping[str, Any], key: str, path: str, errors: list[str]
) -> None:
    if key not in data:
        return
    value = data[key]
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or value < 0
    ):
        errors.append(f"{path}.{key}: expected integer >= 0")


def _validate_timestamp(value: Any, path: str, errors: list[str]) -> None:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{path}: expected ISO-8601 UTC timestamp")
        return
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        errors.append(f"{path}: invalid ISO-8601 timestamp")
        return
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        errors.append(f"{path}: timestamp must include UTC timezone")


def collect_run_meta_errors(data: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, Mapping):
        return ["root: expected JSON object"]

    if data.get("suite") != SUITE_NAME:
        errors.append(f"suite: must equal {SUITE_NAME!r}")
    if data.get("spec_version") != SPEC_VERSION:
        errors.append(f"spec_version: must equal {SPEC_VERSION!r}")

    for key in (
        "run_id",
        "engine_id",
        "engine_version",
        "save_entry",
    ):
        _collect_nonempty_string(data, key, "root", errors)

    if "timestamp_utc" not in data:
        errors.append("timestamp_utc: missing required field")
    else:
        _validate_timestamp(data["timestamp_utc"], "timestamp_utc", errors)

    platform_group = data.get("platform_group")
    if platform_group not in PLATFORM_GROUPS:
        allowed = ", ".join(sorted(PLATFORM_GROUPS))
        errors.append(f"platform_group: must be one of {allowed}")

    workload_id = data.get("workload_id")
    if workload_id not in WORKLOAD_IDS:
        allowed = ", ".join(sorted(WORKLOAD_IDS))
        errors.append(f"workload_id: must be one of {allowed}")

    round_index = data.get("round_index")
    if (
        not isinstance(round_index, int)
        or isinstance(round_index, bool)
        or round_index < 1
    ):
        errors.append("round_index: expected integer >= 1")

    _validate_optional_nonnegative_integer(
        data, "presentmon_lost_etw_events", "root", errors
    )

    if data.get("cache_state") not in CACHE_STATES:
        allowed = ", ".join(sorted(CACHE_STATES))
        errors.append(f"cache_state: must be one of {allowed}")

    device = data.get("device")
    if not isinstance(device, Mapping):
        errors.append("device: expected JSON object")
        return errors

    for key in ("model", "soc_or_cpu", "gpu", "os_version"):
        _collect_nonempty_string(device, key, "device", errors)

    if "webview_version" not in device:
        errors.append("device.webview_version: missing required field")
    elif device["webview_version"] is not None and not _nonempty_string(
        device["webview_version"]
    ):
        errors.append("device.webview_version: expected non-empty string or null")

    ram_gb = device.get("ram_gb")
    if not _is_number(ram_gb) or float(ram_gb) <= 0.0:
        errors.append("device.ram_gb: expected finite number > 0")

    resolution = device.get("display_resolution")
    if not isinstance(resolution, str):
        errors.append("device.display_resolution: expected WIDTHxHEIGHT string")
    else:
        match = RESOLUTION_PATTERN.fullmatch(resolution)
        if match is None or int(match.group(1)) <= 0 or int(match.group(2)) <= 0:
            errors.append(
                "device.display_resolution: expected positive WIDTHxHEIGHT string"
            )

    refresh_rate = device.get("refresh_rate_hz")
    if not _is_number(refresh_rate) or float(refresh_rate) <= 0.0:
        errors.append("device.refresh_rate_hz: expected finite number > 0")

    brightness = device.get("brightness_pct")
    if brightness is None and platform_group == "pc":
        pass
    elif not _is_number(brightness) or not 0.0 <= float(brightness) <= 100.0:
        errors.append("device.brightness_pct: expected finite number in [0, 100]")

    return errors


def _validate_summary_section(
    data: Mapping[str, Any],
    section_name: str,
    rules: Mapping[str, NumberRule],
    errors: list[str],
) -> dict[str, Any] | None:
    section = data.get(section_name)
    if not isinstance(section, Mapping):
        errors.append(f"{section_name}: expected JSON object")
        return None

    for field_name, rule in rules.items():
        path = f"{section_name}.{field_name}"
        if field_name not in section:
            if rule.required:
                errors.append(f"{path}: missing required field")
            continue
        value = section[field_name]
        if value is None:
            if not rule.nullable:
                errors.append(f"{path}: null is not allowed")
            continue
        if rule.integer:
            if not isinstance(value, int) or isinstance(value, bool):
                errors.append(f"{path}: expected integer")
                continue
        elif not _is_number(value):
            errors.append(f"{path}: expected finite number or null")
            continue
        numeric_value = float(value)
        if rule.minimum is not None:
            if rule.exclusive_minimum:
                if numeric_value <= rule.minimum:
                    errors.append(f"{path}: must be > {rule.minimum:g}")
            elif numeric_value < rule.minimum:
                errors.append(f"{path}: must be >= {rule.minimum:g}")
        if rule.maximum is not None and numeric_value > rule.maximum:
            errors.append(f"{path}: must be <= {rule.maximum:g}")
    return dict(section)


def collect_summary_metrics_errors(data: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, Mapping):
        return ["root: expected JSON object"]

    if data.get("suite") != SUITE_NAME:
        errors.append(f"suite: must equal {SUITE_NAME!r}")
    _collect_nonempty_string(data, "run_id", "root", errors)

    sections: dict[str, dict[str, Any] | None] = {}
    for section_name, rules in SUMMARY_SECTION_RULES.items():
        sections[section_name] = _validate_summary_section(
            data, section_name, rules, errors
        )

    resources = sections["resources"]
    if resources is not None:
        median = resources.get("ram_or_pss_median_mb")
        peak = resources.get("ram_or_pss_peak_mb")
        if _is_number(median) and _is_number(peak) and float(peak) < float(median):
            errors.append(
                "resources.ram_or_pss_peak_mb: must be >= "
                "resources.ram_or_pss_median_mb"
            )

    power = sections["power_thermal"]
    if power is not None:
        start = power.get("temp_start_c")
        end = power.get("temp_end_c")
        delta = power.get("temp_delta_c")
        peak_temp = power.get("temp_peak_c")
        if all(_is_number(value) for value in (start, end, delta)):
            expected_delta = float(end) - float(start)
            if abs(float(delta) - expected_delta) > 0.25:
                errors.append(
                    "power_thermal.temp_delta_c: must match temp_end_c - temp_start_c"
                )
        if all(_is_number(value) for value in (start, end, peak_temp)):
            if float(peak_temp) + 0.05 < max(float(start), float(end)):
                errors.append(
                    "power_thermal.temp_peak_c: must be >= both start and end temperature"
                )

    return errors


def validate_run_meta(data: Any) -> None:
    errors = collect_run_meta_errors(data)
    if errors:
        raise SchemaValidationError("run_meta.json", errors)


def validate_summary_metrics(data: Any) -> None:
    errors = collect_summary_metrics_errors(data)
    if errors:
        raise SchemaValidationError("summary_metrics.json", errors)


def load_json(path: str | Path) -> Any:
    json_path = Path(path)
    try:
        with json_path.open("r", encoding="utf-8-sig") as handle:
            return json.load(handle)
    except OSError as exc:
        raise SchemaValidationError(json_path, [f"cannot read file: {exc}"]) from exc
    except json.JSONDecodeError as exc:
        raise SchemaValidationError(
            json_path,
            [f"invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}"],
        ) from exc


def validate_run_dir(run_dir: str | Path) -> tuple[dict[str, Any], dict[str, Any]]:
    directory = Path(run_dir)
    meta_path = directory / "run_meta.json"
    summary_path = directory / "summary_metrics.json"
    errors: list[str] = []
    meta: Any = None
    summary: Any = None

    try:
        meta = load_json(meta_path)
        errors.extend(
            f"run_meta.json: {message}" for message in collect_run_meta_errors(meta)
        )
    except SchemaValidationError as exc:
        errors.extend(exc.errors)

    try:
        summary = load_json(summary_path)
        errors.extend(
            f"summary_metrics.json: {message}"
            for message in collect_summary_metrics_errors(summary)
        )
    except SchemaValidationError as exc:
        errors.extend(exc.errors)

    if isinstance(meta, Mapping) and isinstance(summary, Mapping):
        meta_run_id = meta.get("run_id")
        summary_run_id = summary.get("run_id")
        if (
            _nonempty_string(meta_run_id)
            and _nonempty_string(summary_run_id)
            and meta_run_id != summary_run_id
        ):
            errors.append(
                "run_id: run_meta.json and summary_metrics.json must match "
                f"({meta_run_id!r} != {summary_run_id!r})"
            )

    if errors:
        raise SchemaValidationError(directory, errors)
    return dict(meta), dict(summary)


def _discover_run_dirs(root: Path) -> list[Path]:
    candidates: set[Path] = set()
    for marker_name in ("run_meta.json", "summary_metrics.json"):
        for marker in root.rglob(marker_name):
            candidates.add(marker.parent)
    return sorted(candidates, key=lambda path: str(path).casefold())


def _expand_inputs(paths: Sequence[str]) -> list[Path]:
    run_dirs: list[Path] = []
    for raw_path in paths:
        path = Path(raw_path)
        if path.is_dir():
            if (path / "run_meta.json").is_file() or (
                path / "summary_metrics.json"
            ).is_file():
                run_dirs.append(path)
            else:
                discovered = _discover_run_dirs(path)
                if not discovered:
                    raise SchemaValidationError(path, ["no raw run directories found"])
                run_dirs.extend(discovered)
        elif path.is_file():
            if path.name in {"run_meta.json", "summary_metrics.json"}:
                run_dirs.append(path.parent)
            else:
                raise SchemaValidationError(
                    path, ["expected a raw run directory or schema JSON file"]
                )
        else:
            raise SchemaValidationError(path, ["path does not exist"])
    return sorted(set(run_dirs), key=lambda item: str(item).casefold())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate ImoutoBench run_meta.json and summary_metrics.json files."
    )
    parser.add_argument(
        "paths",
        nargs="+",
        help="Raw run directories, data roots, or run_meta/summary JSON files.",
    )
    args = parser.parse_args(argv)

    try:
        run_dirs = _expand_inputs(args.paths)
    except SchemaValidationError as exc:
        print(exc, file=sys.stderr)
        return 1

    failures = 0
    for run_dir in run_dirs:
        try:
            validate_run_dir(run_dir)
        except SchemaValidationError as exc:
            failures += 1
            print(exc, file=sys.stderr)
        else:
            print(f"OK {run_dir}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
