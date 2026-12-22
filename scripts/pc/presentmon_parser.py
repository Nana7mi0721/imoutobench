from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import numpy as np

PRIMARY_INTERVAL_ALIASES = ("msBetweenPresents", "MsBetweenPresents")
DISPLAY_INTERVAL_ALIASES = (
    "msBetweenDisplayChange",
    "MsBetweenDisplayChange",
)
V2_FRAME_TIME_ALIASES = ("FrameTime",)
V2_DISPLAYED_TIME_ALIASES = ("DisplayedTime",)
TIME_COLUMN_ALIASES: tuple[tuple[str, float], ...] = (
    ("TimeInSeconds", 1000.0),
    ("CPUStartTimeInSeconds", 1000.0),
    ("TimeInMs", 1.0),
    ("CPUStartTime", 1.0),
    ("CPUStartTimeInMs", 1.0),
    ("CPUStartQPCTime", 1.0),
    ("CPUStartQPCTimeInMs", 1.0),
)
JANK_16_67_MS = 16.67
JANK_33_33_MS = 33.33
DEFAULT_TARGET_FPS = 60.0
JANK_BUDGET_MULTIPLIER = 1.5


class PresentMonParseError(ValueError):
    pass


@dataclass(frozen=True)
class PresentMonAnalysis:
    metrics: dict[str, int | float]
    target_fps: float
    frame_budget_ms: float
    jank_gt_1_5x_budget_threshold_ms: float
    interval_column: str
    time_column: str | None
    total_rows: int
    rows_in_window: int
    dropped_rows_removed: int
    invalid_interval_rows: int
    trimmed_rows: int
    capture_start_ms: float
    capture_end_ms: float
    sample_start_ms: float
    sample_end_ms: float
    trim_seconds: float
    window_mode: str
    qpc_time_column: str | None
    sample_start_qpc_ticks: int | None
    sample_end_qpc_ticks: int | None
    qpc_frequency_hz: float | None

    def diagnostics(self) -> dict[str, Any]:
        return {
            "target_fps": self.target_fps,
            "frame_budget_ms": self.frame_budget_ms,
            "jank_gt_1_5x_budget_threshold_ms": (
                self.jank_gt_1_5x_budget_threshold_ms
            ),
            "interval_column": self.interval_column,
            "time_column": self.time_column,
            "total_rows": self.total_rows,
            "rows_in_window": self.rows_in_window,
            "dropped_rows_removed": self.dropped_rows_removed,
            "invalid_interval_rows": self.invalid_interval_rows,
            "trimmed_rows": self.trimmed_rows,
            "capture_start_ms": self.capture_start_ms,
            "capture_end_ms": self.capture_end_ms,
            "sample_start_ms": self.sample_start_ms,
            "sample_end_ms": self.sample_end_ms,
            "trim_seconds": self.trim_seconds,
            "window_mode": self.window_mode,
            "qpc_time_column": self.qpc_time_column,
            "sample_start_qpc_ticks": self.sample_start_qpc_ticks,
            "sample_end_qpc_ticks": self.sample_end_qpc_ticks,
            "qpc_frequency_hz": self.qpc_frequency_hz,
        }


@dataclass(frozen=True)
class _ColumnSelection:
    actual_name: str
    normalized_name: str


def _normalize_column_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.strip().casefold())


def _column_map(fieldnames: Sequence[str] | None) -> dict[str, _ColumnSelection]:
    if not fieldnames:
        raise PresentMonParseError("CSV file has no header row")
    columns: dict[str, _ColumnSelection] = {}
    for fieldname in fieldnames:
        normalized = _normalize_column_name(fieldname)
        if normalized and normalized not in columns:
            columns[normalized] = _ColumnSelection(
                actual_name=fieldname, normalized_name=normalized
            )
    return columns


def _find_column(
    columns: dict[str, _ColumnSelection], aliases: Sequence[str]
) -> _ColumnSelection | None:
    for alias in aliases:
        selected = columns.get(_normalize_column_name(alias))
        if selected is not None:
            return selected
    return None


def _parse_optional_float(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.casefold() in {"na", "n/a", "nan", "null"}:
        return None
    try:
        parsed = float(text)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def _parse_optional_nonnegative_integer(
    value: Any, *, label: str, row_number: int
) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.casefold() in {"na", "n/a", "nan", "null"}:
        return None
    try:
        parsed = int(text)
    except ValueError as exc:
        raise PresentMonParseError(
            f"row {row_number}: {label} must be a non-negative integer, "
            f"got {value!r}"
        ) from exc
    if parsed < 0:
        raise PresentMonParseError(
            f"row {row_number}: {label} must be >= 0"
        )
    return parsed


def _parse_dropped_flag(value: Any, row_number: int) -> bool:
    if value is None:
        return False
    text = str(value).strip().casefold()
    if text in {"0", "false", "no", "n"}:
        return False
    if text in {"1", "true", "yes", "y"}:
        return True
    raise PresentMonParseError(
        f"row {row_number}: unsupported Dropped value {value!r}"
    )


def _is_display_time_na(value: Any) -> bool:
    if value is None:
        return False
    return str(value).strip().casefold() in {"", "na", "n/a", "nan", "null"}


def _interval_candidates(
    columns: dict[str, _ColumnSelection],
) -> tuple[_ColumnSelection, ...]:
    preferred = (
        _find_column(columns, PRIMARY_INTERVAL_ALIASES),
        _find_column(columns, DISPLAY_INTERVAL_ALIASES),
        _find_column(columns, V2_FRAME_TIME_ALIASES),
        _find_column(columns, V2_DISPLAYED_TIME_ALIASES),
    )
    candidates = tuple(candidate for candidate in preferred if candidate is not None)
    if candidates:
        return candidates
    raise PresentMonParseError(
        "CSV has none of the supported interval columns: "
        "msBetweenPresents, MsBetweenPresents, msBetweenDisplayChange, "
        "FrameTime, DisplayedTime"
    )


def _select_time_column(
    columns: dict[str, _ColumnSelection],
) -> tuple[_ColumnSelection | None, float]:
    for alias, multiplier in TIME_COLUMN_ALIASES:
        selected = columns.get(_normalize_column_name(alias))
        if selected is not None:
            return selected, multiplier
    return None, 1.0


def _read_csv_rows(
    csv_path: Path,
) -> tuple[
    list[tuple[int, dict[str, str]]],
    tuple[_ColumnSelection, ...],
    _ColumnSelection | None,
    float,
    _ColumnSelection | None,
    _ColumnSelection | None,
    _ColumnSelection | None,
]:
    try:
        handle = csv_path.open("r", encoding="utf-8-sig", newline="")
    except OSError as exc:
        raise PresentMonParseError(f"cannot read CSV {csv_path}: {exc}") from exc

    with handle:
        reader = csv.DictReader(handle)
        columns = _column_map(reader.fieldnames)
        candidates = _interval_candidates(columns)
        time_column, time_multiplier = _select_time_column(columns)
        dropped_column = _find_column(columns, ("Dropped",))
        displayed_time_column = _find_column(
            columns, V2_DISPLAYED_TIME_ALIASES
        )
        qpc_time_column = _find_column(columns, ("QPCTime",))
        rows: list[tuple[int, dict[str, str]]] = []
        for row_number, row in enumerate(reader, start=2):
            if None in row:
                raise PresentMonParseError(
                    f"row {row_number}: row has more values than the CSV header"
                )
            rows.append((row_number, row))

    return (
        rows,
        candidates,
        time_column,
        time_multiplier,
        dropped_column,
        displayed_time_column,
        qpc_time_column,
    )


def analyze_presentmon_csv(
    csv_path: str | Path,
    trim_seconds: float = 3.0,
    target_fps: float = DEFAULT_TARGET_FPS,
    *,
    sample_start_qpc_ticks: int | None = None,
    sample_end_qpc_ticks: int | None = None,
    qpc_frequency_hz: float | None = None,
) -> PresentMonAnalysis:
    if (
        isinstance(target_fps, bool)
        or not isinstance(target_fps, (int, float))
        or not math.isfinite(float(target_fps))
        or float(target_fps) <= 0.0
    ):
        raise PresentMonParseError("target_fps must be a finite number > 0")
    if not math.isfinite(trim_seconds) or trim_seconds < 0.0:
        raise PresentMonParseError("trim_seconds must be a finite number >= 0")
    qpc_window_values = (
        sample_start_qpc_ticks,
        sample_end_qpc_ticks,
        qpc_frequency_hz,
    )
    qpc_window_enabled = any(
        value is not None for value in qpc_window_values
    )
    if qpc_window_enabled:
        if any(value is None for value in qpc_window_values):
            raise PresentMonParseError(
                "sample_start_qpc_ticks, sample_end_qpc_ticks, and "
                "qpc_frequency_hz must be provided together"
            )
        if trim_seconds != 0.0:
            raise PresentMonParseError(
                "trim_seconds must be 0 when an explicit QPC window is used"
            )
        for label, value in (
            ("sample_start_qpc_ticks", sample_start_qpc_ticks),
            ("sample_end_qpc_ticks", sample_end_qpc_ticks),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value < 0
            ):
                raise PresentMonParseError(
                    f"{label} must be a non-negative integer"
                )
        assert sample_start_qpc_ticks is not None
        assert sample_end_qpc_ticks is not None
        assert qpc_frequency_hz is not None
        if sample_end_qpc_ticks <= sample_start_qpc_ticks:
            raise PresentMonParseError(
                "sample_end_qpc_ticks must be greater than "
                "sample_start_qpc_ticks"
            )
        if (
            isinstance(qpc_frequency_hz, bool)
            or not isinstance(qpc_frequency_hz, (int, float))
            or not math.isfinite(float(qpc_frequency_hz))
            or float(qpc_frequency_hz) <= 0.0
        ):
            raise PresentMonParseError(
                "qpc_frequency_hz must be a finite number > 0"
            )
    target_fps_value = float(target_fps)
    path = Path(csv_path)
    if not path.is_file():
        raise PresentMonParseError(f"CSV file does not exist: {path}")

    (
        rows,
        interval_candidates,
        time_column,
        time_multiplier,
        dropped_column,
        displayed_time_column,
        qpc_time_column,
    ) = _read_csv_rows(path)
    if not rows:
        raise PresentMonParseError("CSV file contains no frame rows")

    def cell(
        row: dict[str, str], column: _ColumnSelection | None
    ) -> str | None:
        if column is None:
            return None
        return row.get(column.actual_name)

    def interval_value(
        row: dict[str, str], column: _ColumnSelection | None
    ) -> float | None:
        value = _parse_optional_float(cell(row, column))
        if value is None or value <= 0.0:
            return None
        return value

    def is_dropped(row_number: int, row: dict[str, str]) -> bool:
        explicit = False
        if dropped_column is not None:
            explicit = _parse_dropped_flag(
                cell(row, dropped_column), row_number
            )
        inferred = (
            displayed_time_column is not None
            and _is_display_time_na(cell(row, displayed_time_column))
        )
        return explicit or inferred

    chosen_column: _ColumnSelection | None = None
    for candidate in interval_candidates:
        if any(
            interval_value(row, candidate) is not None
            for row_number, row in rows
            if not is_dropped(row_number, row)
        ):
            chosen_column = candidate
            break
    if chosen_column is None:
        chosen_column = interval_candidates[0]

    dropped_flags: list[bool] = []
    timestamps_ms: list[float | None] = []
    qpc_ticks_values: list[int | None] = []
    for row_number, row in rows:
        dropped_flags.append(is_dropped(row_number, row))
        raw_time = _parse_optional_float(cell(row, time_column))
        timestamps_ms.append(
            raw_time * time_multiplier if raw_time is not None else None
        )
        qpc_ticks_values.append(
            _parse_optional_nonnegative_integer(
                cell(row, qpc_time_column),
                label="QPCTime",
                row_number=row_number,
            )
            if qpc_window_enabled and qpc_time_column is not None
            else None
        )

    if qpc_window_enabled:
        if qpc_time_column is None:
            raise PresentMonParseError(
                "explicit QPC window requires a QPCTime CSV column"
            )
        assert qpc_frequency_hz is not None
        for index, qpc_ticks in enumerate(qpc_ticks_values):
            if qpc_ticks is None:
                raise PresentMonParseError(
                    f"row {index + 2}: QPCTime is required for explicit "
                    "window filtering"
                )

    valid_time_values = [value for value in timestamps_ms if value is not None]
    if valid_time_values:
        capture_start = min(valid_time_values)
        capture_end = max(valid_time_values)
    else:
        cumulative = 0.0
        derived_times: list[float] = []
        for _, row in rows:
            derived_times.append(cumulative)
            interval = interval_value(row, chosen_column)
            if interval is not None:
                cumulative += interval
        timestamps_ms = derived_times
        capture_start = 0.0
        capture_end = cumulative

    if qpc_window_enabled:
        assert sample_start_qpc_ticks is not None
        assert sample_end_qpc_ticks is not None
        assert qpc_frequency_hz is not None
        valid_qpc_ticks = [
            qpc_ticks
            for qpc_ticks in qpc_ticks_values
            if qpc_ticks is not None
        ]
        if not valid_qpc_ticks:
            raise PresentMonParseError(
                "CSV has no QPCTime values for explicit window filtering"
            )
        qpc_scale_ms = 1000.0 / float(qpc_frequency_hz)
        capture_qpc_start = min(valid_qpc_ticks)
        capture_qpc_end = max(valid_qpc_ticks)
        capture_start = 0.0
        capture_end = (
            capture_qpc_end - capture_qpc_start
        ) * qpc_scale_ms
        sample_start = (
            sample_start_qpc_ticks - capture_qpc_start
        ) * qpc_scale_ms
        sample_end = (
            sample_end_qpc_ticks - capture_qpc_start
        ) * qpc_scale_ms
        if sample_end <= sample_start:
            raise PresentMonParseError(
                "explicit QPC window is empty"
            )
        if sample_start <= 0.0:
            raise PresentMonParseError(
                "explicit QPC window has no pre-TTI capture rows"
            )
        maximum_tail_gap_ms = 2000.0 / target_fps_value
        if sample_end > capture_end + maximum_tail_gap_ms:
            raise PresentMonParseError(
                "PresentMon CSV ends "
                f"{sample_end - capture_end:.3f} ms before the explicit QPC "
                f"window closes (allowance {maximum_tail_gap_ms:.3f} ms)"
            )
    else:
        sample_start = capture_start + trim_seconds * 1000.0
        sample_end = capture_end - trim_seconds * 1000.0
        if sample_end < sample_start:
            raise PresentMonParseError(
                f"capture duration {capture_end - capture_start:.3f} ms is "
                f"shorter than the two {trim_seconds:g}s trim margins"
            )

    intervals: list[float] = []
    rows_in_window = 0
    dropped_removed = 0
    invalid_rows = 0
    tolerance = 1e-6
    for index, (_, row) in enumerate(rows):
        if qpc_window_enabled:
            assert sample_start_qpc_ticks is not None
            assert sample_end_qpc_ticks is not None
            qpc_ticks = qpc_ticks_values[index]
            assert qpc_ticks is not None
            if not (
                sample_start_qpc_ticks
                < qpc_ticks
                <= sample_end_qpc_ticks
            ):
                continue
        else:
            timestamp = timestamps_ms[index]
            if timestamp is None:
                continue
            if (
                timestamp < sample_start - tolerance
                or timestamp > sample_end + tolerance
            ):
                continue
        rows_in_window += 1
        if dropped_flags[index]:
            dropped_removed += 1
            continue
        interval = interval_value(row, chosen_column)
        if interval is None:
            invalid_rows += 1
            continue
        intervals.append(interval)

    if not intervals:
        raise PresentMonParseError(
            "no valid non-dropped frame intervals remain after trimming"
        )

    values = np.asarray(intervals, dtype=np.float64)
    sample_frames = int(values.size)
    total_frame_ms = float(values.sum())
    avg_fps = sample_frames * 1000.0 / total_frame_ms
    slowest_count = max(1, math.ceil(sample_frames * 0.01))
    slowest_mean_ms = float(np.sort(values)[-slowest_count:].mean())
    low_1pct_fps = 1000.0 / slowest_mean_ms
    frame_budget_ms = 1000.0 / target_fps_value
    jank_gt_1_5x_budget_threshold_ms = (
        JANK_BUDGET_MULTIPLIER * frame_budget_ms
    )

    metrics: dict[str, int | float] = {
        "sample_frames": sample_frames,
        "avg_fps": avg_fps,
        "low_1pct_fps": low_1pct_fps,
        "p95_frame_ms": float(np.percentile(values, 95.0)),
        "p99_frame_ms": float(np.percentile(values, 99.0)),
        "max_frame_ms": float(values.max()),
        "jank_gt_16_67ms_pct": float(
            100.0 * np.count_nonzero(values > JANK_16_67_MS) / sample_frames
        ),
        "jank_gt_33_33ms_pct": float(
            100.0 * np.count_nonzero(values > JANK_33_33_MS) / sample_frames
        ),
        "jank_gt_1_5x_budget_pct": float(
            100.0
            * np.count_nonzero(
                values > jank_gt_1_5x_budget_threshold_ms
            )
            / sample_frames
        ),
        "target_fps": target_fps_value,
        "frame_budget_ms": frame_budget_ms,
        "jank_gt_1_5x_budget_threshold_ms": (
            jank_gt_1_5x_budget_threshold_ms
        ),
    }
    return PresentMonAnalysis(
        metrics=metrics,
        target_fps=target_fps_value,
        frame_budget_ms=frame_budget_ms,
        jank_gt_1_5x_budget_threshold_ms=(
            jank_gt_1_5x_budget_threshold_ms
        ),
        interval_column=chosen_column.actual_name,
        time_column=(time_column.actual_name if time_column is not None else None),
        total_rows=len(rows),
        rows_in_window=rows_in_window,
        dropped_rows_removed=dropped_removed,
        invalid_interval_rows=invalid_rows,
        trimmed_rows=len(rows) - rows_in_window,
        capture_start_ms=capture_start,
        capture_end_ms=capture_end,
        sample_start_ms=sample_start,
        sample_end_ms=sample_end,
        trim_seconds=trim_seconds,
        window_mode="qpc" if qpc_window_enabled else "trim",
        qpc_time_column=(
            qpc_time_column.actual_name
            if qpc_time_column is not None
            else None
        ),
        sample_start_qpc_ticks=sample_start_qpc_ticks,
        sample_end_qpc_ticks=sample_end_qpc_ticks,
        qpc_frequency_hz=(
            float(qpc_frequency_hz)
            if qpc_frequency_hz is not None
            else None
        ),
    )


def parse_presentmon_csv(
    csv_path: str | Path,
    trim_seconds: float = 3.0,
    target_fps: float = DEFAULT_TARGET_FPS,
) -> dict[str, int | float]:
    return analyze_presentmon_csv(
        csv_path,
        trim_seconds=trim_seconds,
        target_fps=target_fps,
    ).metrics


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Parse a PresentMon CSV and compute trimmed frame-pacing metrics."
    )
    parser.add_argument("--input", required=True, help="PresentMon CSV path.")
    parser.add_argument(
        "--trim-seconds",
        type=float,
        default=3.0,
        help="Seconds to remove from each end of the capture window.",
    )
    parser.add_argument(
        "--target-fps",
        type=float,
        default=DEFAULT_TARGET_FPS,
        help=(
            "Target FPS for the 1.5x frame-budget jank metric "
            f"(default: {DEFAULT_TARGET_FPS:g})."
        ),
    )
    parser.add_argument(
        "--diagnostics",
        action="store_true",
        help="Include selected columns and trimming diagnostics in the JSON output.",
    )
    parser.add_argument("--output", help="Optional JSON output path.")
    args = parser.parse_args(argv)

    try:
        analysis = analyze_presentmon_csv(
            args.input,
            trim_seconds=args.trim_seconds,
            target_fps=args.target_fps,
        )
    except (OSError, PresentMonParseError) as exc:
        print(f"PresentMon CSV parsing failed: {exc}", file=sys.stderr)
        return 1

    payload: dict[str, Any]
    if args.diagnostics:
        payload = {
            "metrics": analysis.metrics,
            "diagnostics": analysis.diagnostics(),
        }
    else:
        payload = analysis.metrics
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
