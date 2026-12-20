from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.report.parse_rust_baseline import (
    RustBaselineParseError,
    parse_rust_baseline_file,
    parse_rust_baseline_output,
    render_rust_baseline_section,
)

ROOT_DIR = Path(__file__).resolve().parents[1]
RUST_BASELINE_SAMPLE = (
    ROOT_DIR
    / "tests"
    / "fixtures"
    / "rust_m3_perf_baseline_sample.log"
)


def _table_lines(text: str) -> list[str]:
    return [
        line
        for line in text.splitlines()
        if line.startswith("scenario ")
        or (
            len(line) > 2
            and line[0] in "ABCDEF"
            and line[1] == " "
            and " run(s)" not in line
        )
    ]


def test_parse_rust_baseline_uses_only_final_table() -> None:
    scenarios = parse_rust_baseline_file(RUST_BASELINE_SAMPLE)

    assert [scenario.scenario_id for scenario in scenarios] == [
        "A",
        "B",
        "C",
        "D",
        "E",
        "F",
    ]
    assert scenarios[0].scenario == "boot -> title settle"
    assert scenarios[4].scenario == "night interaction UI"
    assert scenarios[4].frames == 180
    assert scenarios[4].median_ms_per_frame == pytest.approx(0.083)
    assert scenarios[4].median_fps == pytest.approx(11977.0)
    assert scenarios[4].tile_quads == 27648


def test_parse_rust_baseline_rejects_missing_and_duplicate_scenarios() -> None:
    text = RUST_BASELINE_SAMPLE.read_text(encoding="utf-8")
    missing_f = text.replace(
        "F engine floor              600         0.015          0.016"
        "      63801       122.1     40.90    0.000    0.000    0.000"
        "   0.0000      0         0      0     7     1        0        0\n",
        "",
    )
    with pytest.raises(RustBaselineParseError, match="missing scenario"):
        parse_rust_baseline_output(missing_f)

    lines = _table_lines(text)
    duplicate_b = text.replace(lines[-1] + "\n", lines[-1] + "\n" + lines[2] + "\n")
    with pytest.raises(RustBaselineParseError, match="duplicate scenario"):
        parse_rust_baseline_output(duplicate_b)


def test_parse_rust_baseline_rejects_malformed_and_nonfinite_values() -> None:
    text = RUST_BASELINE_SAMPLE.read_text(encoding="utf-8")
    malformed = text.replace("0.047      21503", "not-a-number      21503")
    with pytest.raises(RustBaselineParseError, match="median_ms_per_frame"):
        parse_rust_baseline_output(malformed)

    nonfinite = text.replace("0.047      21503", "nan      21503")
    with pytest.raises(RustBaselineParseError, match="finite"):
        parse_rust_baseline_output(nonfinite)


def test_parse_rust_baseline_requires_table_header() -> None:
    with pytest.raises(RustBaselineParseError, match="table header"):
        parse_rust_baseline_output(
            "A boot -> title settle 300 0.046 0.047 21503 138.6 "
            "40.26 0 0 0 0 4 0 0 8 3 4 19080"
        )


def test_render_rust_baseline_section_and_json_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    scenarios = parse_rust_baseline_file(RUST_BASELINE_SAMPLE)
    section = "\n".join(
        render_rust_baseline_section(scenarios, RUST_BASELINE_SAMPLE)
    )
    assert section.startswith("## 8. D6 重构版内部微基准")
    assert "| E night interaction UI | 180 | 0.081 | 0.083 |" in section
    assert "不计入跨引擎综合分" in section

    output_path = tmp_path / "rust.json"
    from scripts.report.parse_rust_baseline import main

    assert (
        main(
            [
                "--input",
                str(RUST_BASELINE_SAMPLE),
                "--output",
                str(output_path),
            ]
        )
        == 0
    )
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["suite"] == "ImoutoBench"
    assert payload["dimension"] == "D6"
    assert len(payload["scenarios"]) == 6
    assert capsys.readouterr().out == ""
