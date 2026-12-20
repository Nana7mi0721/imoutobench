from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence


class RustBaselineParseError(ValueError):
    pass


@dataclass(frozen=True)
class RustBaselineScenario:
    scenario_id: str
    scenario: str
    frames: int
    min_ms_per_frame: float
    median_ms_per_frame: float
    median_fps: float
    median_vm_inst_per_frame: float
    setup_ms: float
    text_quads_ms: float
    picture_quads_ms: float
    tile_quads_ms: float
    screen_iter_ms: float
    pictures: int
    text_pictures: int
    text_quads: int
    peak_instances: int
    live_instances: int
    sprite_quads: int
    tile_quads: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


EXPECTED_SCENARIO_IDS = frozenset({"A", "B", "C", "D", "E", "F"})
NUMERIC_COLUMN_COUNT = 17
ANSI_ESCAPE_PATTERN = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _parse_nonnegative_float(value: str, name: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise RustBaselineParseError(
            f"{name} is not numeric: {value!r}"
        ) from exc
    if not math.isfinite(parsed) or parsed < 0.0:
        raise RustBaselineParseError(
            f"{name} must be finite and >= 0, got {parsed}"
        )
    return parsed


def _parse_nonnegative_int(value: str, name: str) -> int:
    if not re.fullmatch(r"\d+", value):
        raise RustBaselineParseError(
            f"{name} is not a non-negative integer: {value!r}"
        )
    return int(value)


def parse_rust_baseline_output(output: str) -> tuple[RustBaselineScenario, ...]:
    clean_output = ANSI_ESCAPE_PATTERN.sub("", output)
    lines = clean_output.splitlines()
    header_indices = [
        index
        for index, raw_line in enumerate(lines)
        if raw_line.strip().casefold().startswith("scenario ")
        and "frames" in raw_line
        and "min ms/frame" in raw_line
    ]
    if not header_indices:
        raise RustBaselineParseError(
            "Rust baseline output has no final scenario table header"
        )

    scenarios: list[RustBaselineScenario] = []
    for raw_line in lines[header_indices[-1] + 1 :]:
        if not raw_line.strip():
            break
        parts = raw_line.strip().split()
        if len(parts) < NUMERIC_COLUMN_COUNT + 2:
            raise RustBaselineParseError(
                f"malformed Rust baseline table row: {raw_line.strip()!r}"
            )
        if re.fullmatch(r"[A-F]", parts[0]) is None:
            raise RustBaselineParseError(
                f"unexpected scenario id in Rust baseline row: {parts[0]!r}"
            )
        name_parts = parts[:-NUMERIC_COLUMN_COUNT]
        numeric_parts = parts[-NUMERIC_COLUMN_COUNT:]
        scenario_id = name_parts[0]
        scenario_name = " ".join(name_parts[1:]).strip()
        if not scenario_name:
            raise RustBaselineParseError(
                f"scenario {scenario_id} has no name"
            )
        names = (
            "frames",
            "min_ms_per_frame",
            "median_ms_per_frame",
            "median_fps",
            "median_vm_inst_per_frame",
            "setup_ms",
            "text_quads_ms",
            "picture_quads_ms",
            "tile_quads_ms",
            "screen_iter_ms",
            "pictures",
            "text_pictures",
            "text_quads",
            "peak_instances",
            "live_instances",
            "sprite_quads",
            "tile_quads",
        )
        integer_columns = {
            "frames",
            "pictures",
            "text_pictures",
            "text_quads",
            "peak_instances",
            "live_instances",
            "sprite_quads",
            "tile_quads",
        }
        values: dict[str, float | int] = {}
        for name, raw_value in zip(names, numeric_parts):
            if name in integer_columns:
                values[name] = _parse_nonnegative_int(raw_value, name)
            else:
                values[name] = _parse_nonnegative_float(raw_value, name)
        scenarios.append(
            RustBaselineScenario(
                scenario_id=scenario_id,
                scenario=scenario_name,
                frames=int(values["frames"]),
                min_ms_per_frame=float(values["min_ms_per_frame"]),
                median_ms_per_frame=float(values["median_ms_per_frame"]),
                median_fps=float(values["median_fps"]),
                median_vm_inst_per_frame=float(
                    values["median_vm_inst_per_frame"]
                ),
                setup_ms=float(values["setup_ms"]),
                text_quads_ms=float(values["text_quads_ms"]),
                picture_quads_ms=float(values["picture_quads_ms"]),
                tile_quads_ms=float(values["tile_quads_ms"]),
                screen_iter_ms=float(values["screen_iter_ms"]),
                pictures=int(values["pictures"]),
                text_pictures=int(values["text_pictures"]),
                text_quads=int(values["text_quads"]),
                peak_instances=int(values["peak_instances"]),
                live_instances=int(values["live_instances"]),
                sprite_quads=int(values["sprite_quads"]),
                tile_quads=int(values["tile_quads"]),
            )
        )

    by_id: dict[str, RustBaselineScenario] = {}
    for scenario in scenarios:
        if scenario.scenario_id in by_id:
            raise RustBaselineParseError(
                f"duplicate scenario {scenario.scenario_id!r}"
            )
        by_id[scenario.scenario_id] = scenario
    missing = sorted(EXPECTED_SCENARIO_IDS - set(by_id))
    if missing:
        raise RustBaselineParseError(
            "Rust baseline output is missing scenario(s): "
            + ", ".join(missing)
        )
    return tuple(by_id[key] for key in sorted(by_id))


def parse_rust_baseline_file(
    path: str | Path,
) -> tuple[RustBaselineScenario, ...]:
    source = Path(path)
    try:
        text = source.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise RustBaselineParseError(
            f"cannot read Rust baseline log {source}: {exc}"
        ) from exc
    return parse_rust_baseline_output(text)


def render_rust_baseline_section(
    scenarios: Sequence[RustBaselineScenario],
    source_path: str | Path | None = None,
) -> list[str]:
    lines = [
        "## 8. D6 重构版内部微基准",
        "",
        "> `cargo test --release -p wolf-game --test m3_perf_baseline -- --nocapture` "
        "的 headless 结果；不计入跨引擎综合分。",
        "",
    ]
    if source_path is not None:
        display_path = str(source_path).replace("\\", "/")
        lines.append(f"- 原始日志：`{display_path}`。")
        lines.append("")
    lines.extend(
        [
            "| 场景 | 帧数 | Min ms/帧 | Median ms/帧 | 等效 FPS | Setup ms | Text ms | Pics ms | Tiles ms | Screen iter ms | Text quads | Sprite quads | Tile quads |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for scenario in scenarios:
        lines.append(
            f"| {scenario.scenario_id} {scenario.scenario} | "
            f"{scenario.frames} | {scenario.min_ms_per_frame:.3f} | "
            f"{scenario.median_ms_per_frame:.3f} | "
            f"{scenario.median_fps:.0f} | {scenario.setup_ms:.2f} | "
            f"{scenario.text_quads_ms:.3f} | "
            f"{scenario.picture_quads_ms:.3f} | "
            f"{scenario.tile_quads_ms:.3f} | "
            f"{scenario.screen_iter_ms:.4f} | "
            f"{scenario.text_quads} | {scenario.sprite_quads} | "
            f"{scenario.tile_quads} |"
        )
    return lines


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Parse cargo m3_perf_baseline output into structured JSON."
    )
    parser.add_argument("--input", required=True, help="Captured stdout/stderr log.")
    parser.add_argument("--output", help="Optional JSON output path.")
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    return build_argument_parser().parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        scenarios = parse_rust_baseline_file(args.input)
    except RustBaselineParseError as exc:
        print(f"Rust baseline parsing failed: {exc}", file=sys.stderr)
        return 1
    payload: Mapping[str, Any] = {
        "suite": "ImoutoBench",
        "dimension": "D6",
        "source": str(args.input),
        "scenarios": [scenario.to_dict() for scenario in scenarios],
    }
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
