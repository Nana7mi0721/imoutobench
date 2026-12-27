from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import numpy as np

INT64_MAX = 9_223_372_036_854_775_807
JANK_16_67_MS = 16.67
JANK_33_33_MS = 33.33
JANK_BUDGET_MULTIPLIER = 1.5
TARGET_FRAME_RATE_HZ = 60.0


class SurfaceFlingerParseError(ValueError):
    pass


@dataclass(frozen=True)
class LatencyFrame:
    desired_ns: int
    actual_ns: int
    ready_ns: int


@dataclass(frozen=True)
class LatencySnapshot:
    refresh_period_ns: int
    frames: tuple[LatencyFrame, ...]
    filtered_invalid_rows: int
    ignored_trailer_lines: int = 0


@dataclass(frozen=True)
class SurfaceFlingerAnalysis:
    metrics: dict[str, int | float]
    interval_end_timestamps_ms: tuple[float, ...]
    intervals_ms: tuple[float, ...]
    refresh_period_ns: int
    snapshot_count: int
    unique_frame_timestamps: int
    duplicate_rows_removed: int
    filtered_invalid_rows: int
    ignored_trailer_lines: int
    dropped_frame_slots: int
    dropped_frame_rate_pct: float
    capture_start_ms: float
    capture_end_ms: float
    sample_start_ms: float
    sample_end_ms: float
    trim_seconds: float

    def diagnostics(self) -> dict[str, Any]:
        return {
            "refresh_period_ns": self.refresh_period_ns,
            "target_frame_rate_hz": TARGET_FRAME_RATE_HZ,
            "snapshot_count": self.snapshot_count,
            "unique_frame_timestamps": self.unique_frame_timestamps,
            "duplicate_rows_removed": self.duplicate_rows_removed,
            "filtered_invalid_rows": self.filtered_invalid_rows,
            "ignored_trailer_lines": self.ignored_trailer_lines,
            "dropped_frame_slots": self.dropped_frame_slots,
            "dropped_frame_rate_pct": self.dropped_frame_rate_pct,
            "capture_start_ms": self.capture_start_ms,
            "capture_end_ms": self.capture_end_ms,
            "sample_start_ms": self.sample_start_ms,
            "sample_end_ms": self.sample_end_ms,
            "trim_seconds": self.trim_seconds,
        }

    def metrics_for_window(
        self, start_ms: float, end_ms: float
    ) -> dict[str, int | float]:
        if (
            not math.isfinite(start_ms)
            or not math.isfinite(end_ms)
            or end_ms <= start_ms
        ):
            raise SurfaceFlingerParseError(
                "window requires finite end_ms > start_ms"
            )
        selected = [
            interval
            for interval, timestamp in zip(
                self.intervals_ms, self.interval_end_timestamps_ms
            )
            if start_ms - 1e-6 <= timestamp <= end_ms + 1e-6
        ]
        if not selected:
            raise SurfaceFlingerParseError(
                "no frame intervals are available in the requested window"
            )
        return compute_frame_metrics(selected)


def parse_latency_text(text: str) -> LatencySnapshot:
    nonempty = [line.strip() for line in text.splitlines() if line.strip()]
    if not nonempty:
        raise SurfaceFlingerParseError("SurfaceFlinger latency output is empty")
    try:
        refresh_period_ns = int(nonempty[0])
    except ValueError as exc:
        raise SurfaceFlingerParseError(
            f"invalid refresh period line: {nonempty[0]!r}"
        ) from exc
    if refresh_period_ns <= 0:
        raise SurfaceFlingerParseError(
            f"refresh period must be > 0, got {refresh_period_ns}"
        )

    frames: list[LatencyFrame] = []
    filtered_invalid = 0
    ignored_trailer_lines = 0
    for line_number, line in enumerate(nonempty[1:], start=2):
        if line == "OPlusFrameTracker":
            ignored_trailer_lines += 1
            continue
        fields = line.split()
        if len(fields) != 3:
            raise SurfaceFlingerParseError(
                f"line {line_number}: expected 3 timestamp columns, got {line!r}"
            )
        try:
            desired_ns, actual_ns, ready_ns = (int(field) for field in fields)
        except ValueError as exc:
            raise SurfaceFlingerParseError(
                f"line {line_number}: timestamps must be integers"
            ) from exc
        if actual_ns <= 0 or actual_ns >= INT64_MAX:
            filtered_invalid += 1
            continue
        frames.append(
            LatencyFrame(
                desired_ns=desired_ns,
                actual_ns=actual_ns,
                ready_ns=ready_ns,
            )
        )
    return LatencySnapshot(
        refresh_period_ns=refresh_period_ns,
        frames=tuple(frames),
        filtered_invalid_rows=filtered_invalid,
        ignored_trailer_lines=ignored_trailer_lines,
    )


def compute_frame_metrics(
    intervals_ms: Sequence[float],
) -> dict[str, int | float]:
    values = np.asarray(intervals_ms, dtype=np.float64)
    if values.ndim != 1 or values.size == 0:
        raise SurfaceFlingerParseError("no frame intervals to analyze")
    if not np.all(np.isfinite(values)) or np.any(values <= 0.0):
        raise SurfaceFlingerParseError(
            "frame intervals must be finite and > 0 ms"
        )
    sample_frames = int(values.size)
    total_frame_ms = float(values.sum())
    slowest_count = max(1, math.ceil(sample_frames * 0.01))
    slowest_mean_ms = float(np.sort(values)[-slowest_count:].mean())
    return {
        "sample_frames": sample_frames,
        "avg_fps": sample_frames * 1000.0 / total_frame_ms,
        "low_1pct_fps": 1000.0 / slowest_mean_ms,
        "p95_frame_ms": float(np.percentile(values, 95.0)),
        "p99_frame_ms": float(np.percentile(values, 99.0)),
        "max_frame_ms": float(values.max()),
        "jank_gt_16_67ms_pct": float(
            100.0 * np.count_nonzero(values > JANK_16_67_MS) / sample_frames
        ),
        "jank_gt_33_33ms_pct": float(
            100.0 * np.count_nonzero(values > JANK_33_33_MS) / sample_frames
        ),
    }


def analyze_latency_snapshots(
    snapshots: Sequence[LatencySnapshot | str],
    trim_seconds: float = 3.0,
) -> SurfaceFlingerAnalysis:
    if not math.isfinite(trim_seconds) or trim_seconds < 0.0:
        raise SurfaceFlingerParseError(
            "trim_seconds must be a finite number >= 0"
        )
    if not snapshots:
        raise SurfaceFlingerParseError("at least one latency snapshot is required")

    parsed = tuple(
        parse_latency_text(snapshot) if isinstance(snapshot, str) else snapshot
        for snapshot in snapshots
    )
    periods = [snapshot.refresh_period_ns for snapshot in parsed]
    if max(periods) - min(periods) > max(1, int(np.median(periods) * 0.01)):
        raise SurfaceFlingerParseError(
            f"refresh period changed across snapshots: {sorted(set(periods))}"
        )
    refresh_period_ns = int(np.median(periods))

    by_actual: dict[int, LatencyFrame] = {}
    duplicates = 0
    invalid_rows = 0
    ignored_trailer_lines = 0
    for snapshot in parsed:
        invalid_rows += snapshot.filtered_invalid_rows
        ignored_trailer_lines += snapshot.ignored_trailer_lines
        for frame in snapshot.frames:
            existing = by_actual.get(frame.actual_ns)
            if existing is not None:
                duplicates += 1
                if existing.desired_ns != frame.desired_ns:
                    raise SurfaceFlingerParseError(
                        "conflicting desiredPresentTime values for "
                        f"actualPresentTime {frame.actual_ns}"
                    )
                continue
            by_actual[frame.actual_ns] = frame

    ordered = sorted(by_actual.values(), key=lambda frame: frame.actual_ns)
    if len(ordered) < 2:
        raise SurfaceFlingerParseError(
            "fewer than two valid frame timestamps were collected"
        )
    capture_start_ms = ordered[0].actual_ns / 1_000_000.0
    capture_end_ms = ordered[-1].actual_ns / 1_000_000.0
    sample_start_ms = capture_start_ms + trim_seconds * 1000.0
    sample_end_ms = capture_end_ms - trim_seconds * 1000.0
    if sample_end_ms <= sample_start_ms:
        raise SurfaceFlingerParseError(
            f"capture duration {capture_end_ms - capture_start_ms:.3f} ms is "
            f"shorter than the two {trim_seconds:g}s trim margins"
        )

    intervals_ms: list[float] = []
    interval_ends_ms: list[float] = []
    dropped_slots = 0
    expected_frame_period_ms = max(
        refresh_period_ns / 1_000_000.0,
        1000.0 / TARGET_FRAME_RATE_HZ,
    )
    tolerance = 1e-6
    for previous, current in zip(ordered, ordered[1:]):
        interval_ms = (current.actual_ns - previous.actual_ns) / 1_000_000.0
        current_ms = current.actual_ns / 1_000_000.0
        if (
            current_ms < sample_start_ms - tolerance
            or current_ms > sample_end_ms + tolerance
        ):
            continue
        intervals_ms.append(interval_ms)
        interval_ends_ms.append(current_ms)
        presented_slots = max(
            1,
            int(
                math.floor(
                    interval_ms / expected_frame_period_ms + 0.5
                )
            ),
        )
        dropped_slots += max(0, presented_slots - 1)

    if not intervals_ms:
        raise SurfaceFlingerParseError(
            "no valid frame intervals remain after trimming"
        )
    metrics = compute_frame_metrics(intervals_ms)
    target_fps = min(TARGET_FRAME_RATE_HZ, 1_000_000_000.0 / refresh_period_ns)
    frame_budget_ms = 1000.0 / target_fps
    jank_gt_1_5x_budget_threshold_ms = (
        JANK_BUDGET_MULTIPLIER * frame_budget_ms
    )
    values = np.asarray(intervals_ms, dtype=np.float64)
    metrics.update(
        {
            "jank_gt_1_5x_budget_pct": float(
                100.0
                * np.count_nonzero(
                    values > jank_gt_1_5x_budget_threshold_ms
                )
                / values.size
            ),
            "target_fps": target_fps,
            "frame_budget_ms": frame_budget_ms,
            "jank_gt_1_5x_budget_threshold_ms": (
                jank_gt_1_5x_budget_threshold_ms
            ),
        }
    )
    total_slots = len(intervals_ms) + dropped_slots
    dropped_rate_pct = 100.0 * dropped_slots / total_slots
    return SurfaceFlingerAnalysis(
        metrics=metrics,
        interval_end_timestamps_ms=tuple(interval_ends_ms),
        intervals_ms=tuple(intervals_ms),
        refresh_period_ns=refresh_period_ns,
        snapshot_count=len(parsed),
        unique_frame_timestamps=len(ordered),
        duplicate_rows_removed=duplicates,
        filtered_invalid_rows=invalid_rows,
        ignored_trailer_lines=ignored_trailer_lines,
        dropped_frame_slots=dropped_slots,
        dropped_frame_rate_pct=dropped_rate_pct,
        capture_start_ms=capture_start_ms,
        capture_end_ms=capture_end_ms,
        sample_start_ms=sample_start_ms,
        sample_end_ms=sample_end_ms,
        trim_seconds=trim_seconds,
    )


def analyze_latency_files(
    paths: Sequence[str | Path], trim_seconds: float = 3.0
) -> SurfaceFlingerAnalysis:
    snapshots: list[str] = []
    for raw_path in paths:
        path = Path(raw_path)
        try:
            snapshots.append(path.read_text(encoding="utf-8-sig"))
        except OSError as exc:
            raise SurfaceFlingerParseError(
                f"cannot read latency snapshot {path}: {exc}"
            ) from exc
    return analyze_latency_snapshots(snapshots, trim_seconds=trim_seconds)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Stitch SurfaceFlinger --latency ring-buffer snapshots and "
            "compute trimmed frame-pacing metrics."
        )
    )
    parser.add_argument(
        "--input",
        nargs="+",
        required=True,
        help="One or more sequential SurfaceFlinger --latency text files.",
    )
    parser.add_argument(
        "--trim-seconds",
        type=float,
        default=3.0,
        help="Seconds removed from each end of the capture.",
    )
    parser.add_argument(
        "--diagnostics",
        action="store_true",
        help="Include stitching, filtering and dropped-frame diagnostics.",
    )
    parser.add_argument("--output", help="Optional JSON output path.")
    args = parser.parse_args(argv)

    try:
        analysis = analyze_latency_files(
            args.input, trim_seconds=args.trim_seconds
        )
    except (OSError, SurfaceFlingerParseError) as exc:
        print(f"SurfaceFlinger latency parsing failed: {exc}", file=sys.stderr)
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
