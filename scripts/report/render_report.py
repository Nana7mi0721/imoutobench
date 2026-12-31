from __future__ import annotations

import argparse
import hashlib
import math
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import matplotlib

matplotlib.use("Agg")
from matplotlib import font_manager, pyplot as plt  # noqa: E402

try:
    from .aggregate import (
        AggregateBundle,
        DEFAULT_WEIGHTS_PATH,
        ScoringError,
        aggregate_directory,
        evaluate_scores,
        file_sha256,
        load_scoring_config,
    )
    from .parse_rust_baseline import (
        RustBaselineScenario,
        parse_rust_baseline_file,
        render_rust_baseline_section,
    )
    from .schema import SchemaValidationError
except ImportError:
    from aggregate import (  # type: ignore[no-redef]
        AggregateBundle,
        DEFAULT_WEIGHTS_PATH,
        ScoringError,
        aggregate_directory,
        evaluate_scores,
        file_sha256,
        load_scoring_config,
    )
    from parse_rust_baseline import (  # type: ignore[no-redef]
        RustBaselineScenario,
        parse_rust_baseline_file,
        render_rust_baseline_section,
    )
    from schema import SchemaValidationError  # type: ignore[no-redef]

ROOT_DIR = Path(__file__).resolve().parents[2]
WORKLOAD_ORDER = {"S1": 0, "S2": 1, "S3a": 2, "S3b": 3, "S4": 4}
ENGINE_LABELS_ZH = {
    "wolf_original": "WOLF 原版",
    "hbox_mv": "HBOX MV",
    "imouto_life_monochrome": "重构版",
    "lwsmf": "LWSMF (Godot C#)",
    "lwsmf_unity": "LWSMF Unity 重制版",
    "lwsmf_hbox": "LWSMF HBOX MV",
    "lwsmf_steam_original": "LWSMF Steam 原版",
}
ENGINE_LABELS_EN = {
    "wolf_original": "WOLF Original",
    "hbox_mv": "HBOX MV",
    "imouto_life_monochrome": "Monochrome Candidate",
    "lwsmf": "LWSMF (Godot C#)",
    "lwsmf_unity": "LWSMF Unity Remake",
    "lwsmf_hbox": "LWSMF HBOX MV",
    "lwsmf_steam_original": "LWSMF Steam Original",
}
CJK_FONT_CANDIDATES = (
    "Microsoft YaHei",
    "Noto Sans CJK SC",
    "Source Han Sans SC",
    "WenQuanYi Zen Hei",
    "SimHei",
    "Arial Unicode MS",
)


@dataclass(frozen=True)
class RenderedReport:
    report_path: Path
    chart_paths: tuple[Path, ...]


def _configure_chart_fonts() -> bool:
    available = {font.name for font in font_manager.fontManager.ttflist}
    cjk_font = next(
        (name for name in CJK_FONT_CANDIDATES if name in available), None
    )
    if cjk_font is None:
        plt.rcParams["font.family"] = ["DejaVu Sans"]
        return False
    plt.rcParams["font.family"] = [cjk_font, "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    return True


def _engine_label(engine_id: str, cjk: bool) -> str:
    labels = ENGINE_LABELS_ZH if cjk else ENGINE_LABELS_EN
    return labels.get(engine_id, engine_id)


def _group_label(platform_group: str, cjk: bool) -> str:
    if cjk:
        return {"pc": "PC 组", "android": "Android 组"}.get(
            platform_group, platform_group
        )
    return {"pc": "PC Group", "android": "Android Group"}.get(
        platform_group, platform_group
    )


def _aggregate_index(
    aggregates: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, str, str], Mapping[str, Any]]:
    return {
        (
            str(aggregate["platform_group"]),
            str(aggregate["engine_id"]),
            str(aggregate["workload_id"]),
        ): aggregate
        for aggregate in aggregates
    }


def _metric_record(
    index: Mapping[tuple[str, str, str], Mapping[str, Any]],
    platform_group: str,
    engine_id: str,
    workload_id: str,
    metric_path: str,
) -> Mapping[str, Any] | None:
    aggregate = index.get((platform_group, engine_id, workload_id))
    if aggregate is None:
        return None
    metric = aggregate.get("metrics", {}).get(metric_path)
    return metric if isinstance(metric, Mapping) else None


def _metric_median(
    index: Mapping[tuple[str, str, str], Mapping[str, Any]],
    platform_group: str,
    engine_id: str,
    workload_id: str,
    metric_path: str,
) -> float | None:
    metric = _metric_record(
        index, platform_group, engine_id, workload_id, metric_path
    )
    value = metric.get("median") if metric is not None else None
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    ):
        return float(value)
    return None


def _find_metric_median(
    index: Mapping[tuple[str, str, str], Mapping[str, Any]],
    platform_group: str,
    engine_id: str,
    candidates: Sequence[tuple[str, str]],
) -> float | None:
    for workload_id, metric_path in candidates:
        value = _metric_median(
            index, platform_group, engine_id, workload_id, metric_path
        )
        if value is not None:
            return value
    return None


def _save_figure(fig: Any, path: Path) -> None:
    fig.savefig(
        path,
        dpi=160,
        bbox_inches="tight",
        facecolor="white",
    )
    plt.close(fig)


def _render_score_chart(
    score: Mapping[str, Any],
    chart_dir: Path,
    cjk: bool,
) -> Path:
    platform_group = str(score["platform_group"])
    baseline_engine = str(score["baseline_engine_id"])
    candidate_engine = str(score["candidate_engine_id"])
    labels = [
        _engine_label(baseline_engine, cjk),
        _engine_label(candidate_engine, cjk),
    ]
    values = [float(score["baseline_score"]), float(score["overall_score"])]

    fig, axis = plt.subplots(figsize=(7.4, 4.4))
    bars = axis.bar(labels, values, color=["#6C7A89", "#2E86C1"], width=0.58)
    axis.set_ylabel("Score" if not cjk else "得分")
    title = (
        f"{_group_label(platform_group, cjk)}综合跑分"
        if cjk
        else f"{_group_label(platform_group, cjk)} Overall Score"
    )
    axis.set_title(title, pad=14)
    score_cap = float(score.get("score_cap", 400.0))
    axis.set_ylim(
        0.0,
        max(120.0, min(score_cap * 1.12, max(values) * 1.18)),
    )
    axis.grid(axis="y", alpha=0.25, linewidth=0.8)
    axis.set_axisbelow(True)
    axis.spines["top"].set_visible(False)
    axis.spines["right"].set_visible(False)
    for bar, value in zip(bars, values):
        axis.text(
            bar.get_x() + bar.get_width() / 2.0,
            bar.get_height() + max(values) * 0.02,
            f"{value:.1f}",
            ha="center",
            va="bottom",
            fontsize=10,
        )
    fig.tight_layout()
    path = chart_dir / f"{platform_group}_score_comparison.png"
    _save_figure(fig, path)
    return path


def _render_frame_memory_chart(
    aggregates: Sequence[Mapping[str, Any]],
    score: Mapping[str, Any],
    chart_dir: Path,
    cjk: bool,
) -> Path | None:
    index = _aggregate_index(aggregates)
    platform_group = str(score["platform_group"])
    engines = [
        str(score["baseline_engine_id"]),
        str(score["candidate_engine_id"]),
    ]
    p99_candidates = (
        ("S3b", "frame_pacing.p99_frame_ms"),
        ("S3a", "frame_pacing.p99_frame_ms"),
        ("S2", "frame_pacing.p99_frame_ms"),
    )
    memory_candidates = (
        ("S3b", "resources.ram_or_pss_peak_mb"),
        ("S2", "resources.ram_or_pss_median_mb"),
    )
    p99_values = {
        engine: _find_metric_median(
            index, platform_group, engine, p99_candidates
        )
        for engine in engines
    }
    memory_values = {
        engine: _find_metric_median(
            index, platform_group, engine, memory_candidates
        )
        for engine in engines
    }
    if all(value is None for value in p99_values.values()) and all(
        value is None for value in memory_values.values()
    ):
        return None

    labels = [_engine_label(engine, cjk) for engine in engines]
    fig, axes = plt.subplots(1, 2, figsize=(9.4, 4.2))
    panels = (
        (
            axes[0],
            "P99 帧时间" if cjk else "P99 Frame Time",
            "ms",
            p99_values,
        ),
        (
            axes[1],
            "峰值 RAM / PSS" if cjk else "Peak RAM / PSS",
            "MB",
            memory_values,
        ),
    )
    for axis, title, unit, values_by_engine in panels:
        values = [values_by_engine[engine] for engine in engines]
        finite_values = [value for value in values if value is not None]
        bars = axis.bar(
            labels,
            [value if value is not None else 0.0 for value in values],
            color=["#6C7A89", "#2E86C1"],
            width=0.58,
        )
        axis.set_title(title, pad=10)
        axis.set_ylabel(unit)
        maximum = max(finite_values) if finite_values else 1.0
        axis.set_ylim(0.0, max(maximum * 1.2, 1.0))
        axis.grid(axis="y", alpha=0.25, linewidth=0.8)
        axis.set_axisbelow(True)
        axis.spines["top"].set_visible(False)
        axis.spines["right"].set_visible(False)
        for bar, value in zip(bars, values):
            if value is None:
                axis.text(
                    bar.get_x() + bar.get_width() / 2.0,
                    0.04,
                    "N/A",
                    ha="center",
                    va="bottom",
                    transform=axis.get_xaxis_transform(),
                    fontsize=10,
                )
            else:
                axis.text(
                    bar.get_x() + bar.get_width() / 2.0,
                    bar.get_height() + maximum * 0.025,
                    f"{value:.1f}",
                    ha="center",
                    va="bottom",
                    fontsize=10,
                )
    fig.suptitle(
        (
            f"{_group_label(platform_group, cjk)}帧时间与内存"
            if cjk
            else f"{_group_label(platform_group, cjk)} Frame Time and Memory"
        ),
        y=1.02,
    )
    fig.tight_layout()
    path = chart_dir / f"{platform_group}_frame_memory_comparison.png"
    _save_figure(fig, path)
    return path


def generate_charts(
    aggregates: Sequence[Mapping[str, Any]],
    scores: Sequence[Mapping[str, Any]],
    chart_dir: str | Path,
) -> tuple[list[Path], bool]:
    cjk = _configure_chart_fonts()
    output_dir = Path(chart_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    chart_paths: list[Path] = []
    for score in scores:
        chart_paths.append(_render_score_chart(score, output_dir, cjk))
        metric_chart = _render_frame_memory_chart(
            aggregates, score, output_dir, cjk
        )
        if metric_chart is not None:
            chart_paths.append(metric_chart)
    return chart_paths, cjk


def _markdown_cell(value: Any) -> str:
    text = "—" if value is None or value == "" else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _format_number(value: float, digits: int = 2) -> str:
    if not math.isfinite(value):
        return "—"
    effective_digits = 1 if abs(value) >= 1000.0 else digits
    return f"{value:,.{effective_digits}f}"


def _format_range(metric: Mapping[str, Any] | None, digits: int = 2) -> str:
    if metric is None:
        return "—"
    median = metric.get("median")
    minimum = metric.get("min")
    maximum = metric.get("max")
    if not all(
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        for value in (median, minimum, maximum)
    ):
        return "—"
    return (
        f"{_format_number(float(median), digits)} "
        f"({_format_number(float(minimum), digits)}–"
        f"{_format_number(float(maximum), digits)})"
    )


def _format_metric_value(metric_path: str, value: float) -> str:
    if metric_path.startswith("latency_ms.") or metric_path.endswith("_frame_ms"):
        return f"{_format_number(value, 2)} ms"
    if metric_path.endswith("_fps"):
        return f"{_format_number(value, 2)} FPS"
    if metric_path.endswith("_mb"):
        return f"{_format_number(value, 1)} MB"
    if metric_path.endswith("_pct"):
        return f"{_format_number(value, 1)}%"
    if metric_path.endswith("_mw"):
        return f"{_format_number(value, 1)} mW"
    if metric_path.endswith("_c"):
        return f"{value:+.2f} °C"
    if metric_path.endswith("_ratio"):
        return f"{value:.3f}"
    return _format_number(value, 2)


def _format_optional_percent(value: Any) -> str:
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    ):
        return f"{float(value):g}%"
    return "—"


def _environment_rows(bundle: AggregateBundle) -> list[tuple[str, ...]]:
    signatures: set[tuple[str, ...]] = set()
    for record in bundle.runs:
        meta = record.meta
        device = meta["device"]
        signatures.add(
            (
                str(meta["platform_group"]),
                str(meta["engine_id"]),
                str(meta["engine_version"]),
                str(device["model"]),
                str(device["soc_or_cpu"]),
                str(device["gpu"]),
                f"{float(device['ram_gb']):g}",
                str(device["os_version"]),
                (
                    str(device["webview_version"])
                    if device["webview_version"] is not None
                    else "—"
                ),
                str(device["display_resolution"]),
                f"{float(device['refresh_rate_hz']):g}",
                (
                    "—"
                    if device["brightness_pct"] is None
                    else f"{float(device['brightness_pct']):g}%"
                ),
                _format_optional_percent(device.get("display_scale_pct")),
                str(device.get("gpu_driver_version") or "—"),
                str(device.get("presentmon_version") or "—"),
            )
        )
    return sorted(signatures)


def _engine_workload_order(
    aggregates: Sequence[Mapping[str, Any]],
    baseline_engines: Mapping[str, str],
) -> list[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for aggregate in aggregates:
        pairs.add(
            (
                str(aggregate["platform_group"]),
                str(aggregate["engine_id"]),
            )
        )

    def sort_key(pair: tuple[str, str]) -> tuple[int, int, str]:
        group, engine = pair
        baseline = baseline_engines.get(group)
        if engine == baseline:
            engine_order = 0
        elif engine == "imouto_life_monochrome":
            engine_order = 1
        elif engine == "lwsmf":
            engine_order = 2
        else:
            engine_order = 3
        group_order = {"pc": 0, "android": 1}.get(group, 9)
        return group_order, engine_order, engine

    return sorted(pairs, key=sort_key)


def _build_environment_section(bundle: AggregateBundle) -> list[str]:
    lines = [
        "## 1. 软硬件环境",
        "",
        "| 平台组 | 引擎 | 版本 | 设备/型号 | CPU / SoC | GPU | RAM (GB) | OS | WebView | 分辨率 | 刷新率 (Hz) | 亮度 | 显示缩放 | GPU 驱动 | PresentMon |",
        "| --- | --- | --- | --- | --- | --- | ---: | --- | --- | --- | ---: | ---: | ---: | --- | --- |",
    ]
    for row in _environment_rows(bundle):
        lines.append("| " + " | ".join(_markdown_cell(cell) for cell in row) + " |")
    return lines


def _build_storage_section(
    aggregates: Sequence[Mapping[str, Any]],
    baseline_engines: Mapping[str, str],
) -> list[str]:
    index = _aggregate_index(aggregates)
    lines = [
        "## 2. D1 静态体积",
        "",
        "| 平台组 | 引擎 | 安装包 (MB) | 安装后总占用 (MB) |",
        "| --- | --- | ---: | ---: |",
    ]
    for platform_group, engine_id in _engine_workload_order(
        aggregates, baseline_engines
    ):
        package = _format_range(
            _metric_record(
                index, platform_group, engine_id, "S1", "storage.package_mb"
            )
        )
        installed = _format_range(
            _metric_record(
                index,
                platform_group,
                engine_id,
                "S1",
                "storage.installed_total_mb",
            )
        )
        lines.append(
            "| "
            + " | ".join(
                _markdown_cell(cell)
                for cell in (platform_group, engine_id, package, installed)
            )
            + " |"
        )
    return lines


def _build_score_section(scores: Sequence[Mapping[str, Any]]) -> list[str]:
    scoring_versions = sorted(
        {str(score.get("scoring_version", "1.0")) for score in scores}
    )
    score_floors = sorted(
        {float(score.get("score_floor", 25.0)) for score in scores}
    )
    score_caps = sorted(
        {float(score.get("score_cap", 400.0)) for score in scores}
    )
    version_text = ", ".join(scoring_versions) if scoring_versions else "1.0"
    floor_text = (
        ", ".join(f"{value:g}" for value in score_floors)
        if score_floors
        else "25"
    )
    cap_text = (
        ", ".join(f"{value:g}" for value in score_caps)
        if score_caps
        else "400"
    )
    lines = [
        "## 3. 相对跑分",
        "",
        (
            "基准引擎按定义记为 100 分；重构版采用 "
            f"v{version_text} 阻尼幂律相对分（单项 `[{floor_text}, {cap_text}]` "
            "对称封顶）与加权几何平均。"
        ),
        "",
        "| 平台组 | 基准引擎（=100） | 重构版 | 综合分 | 触界单项 |",
        "| --- | --- | --- | ---: | --- |",
    ]
    for score in scores:
        capped = score.get("capped_metric_ids") or []
        clamped_low = score.get("clamped_low_metric_ids") or []
        boundary_items = [
            *(f"{item}（触上限）" for item in capped),
            *(f"{item}（触下限）" for item in clamped_low),
        ]
        boundary_text = ", ".join(boundary_items) if boundary_items else "无"
        lines.append(
            "| "
            + " | ".join(
                _markdown_cell(cell)
                for cell in (
                    score["platform_group"],
                    score["baseline_engine_id"],
                    score["candidate_engine_id"],
                    f"{float(score['overall_score']):.2f}",
                    boundary_text,
                )
            )
            + " |"
        )

    lines.extend(
        [
            "",
            "### 3.1 子项与单项得分",
            "",
            "| 平台组 | 子项 | 权重 | 子项分 | 单项 | 方向 | 模式 | 归一化基数（基准 / 重构） | 基准值 | 重构版值 | 原始单项分 | 计分 | 触界状态 |",
            "| --- | --- | ---: | ---: | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    for score in scores:
        for subscore_name, subscore in score["subscores"].items():
            for metric in subscore["metrics"]:
                metric_path = str(metric["metric"])
                mode = str(metric.get("mode", "damped_lower"))
                direction = (
                    "越高越优"
                    if metric.get("direction") == "higher"
                    else "越低越优"
                )
                effective_baseline = metric.get("effective_baseline")
                effective_candidate = metric.get("effective_candidate")
                if (
                    isinstance(effective_baseline, (int, float))
                    and not isinstance(effective_baseline, bool)
                    and isinstance(effective_candidate, (int, float))
                    and not isinstance(effective_candidate, bool)
                ):
                    if mode == "ratio_deficit":
                        normalization_basis = (
                            f"R_B={float(effective_baseline):.4f}; "
                            f"R_C={float(effective_candidate):.4f}"
                        )
                    elif mode == "excess_over_floor":
                        normalization_basis = (
                            "E_B="
                            f"{_format_metric_value(metric_path, float(effective_baseline))}; "
                            "E_C="
                            f"{_format_metric_value(metric_path, float(effective_candidate))}"
                        )
                    elif mode == "deficit_from_one":
                        normalization_basis = (
                            f"D_B={1.0 - float(effective_baseline):.4f}; "
                            f"D_C={1.0 - float(effective_candidate):.4f}"
                        )
                    else:
                        normalization_basis = (
                            "B'="
                            f"{_format_metric_value(metric_path, float(effective_baseline))}; "
                            "C'="
                            f"{_format_metric_value(metric_path, float(effective_candidate))}"
                        )
                else:
                    normalization_basis = "—"
                if bool(metric.get("capped")):
                    boundary_status = "触上限"
                elif bool(metric.get("clamped_low")):
                    boundary_status = "触下限"
                else:
                    boundary_status = "否"
                lines.append(
                    "| "
                    + " | ".join(
                        _markdown_cell(cell)
                        for cell in (
                            score["platform_group"],
                            f"{subscore['label_zh']} ({subscore_name})",
                            f"{100.0 * float(subscore['weight']):.0f}%",
                            f"{float(subscore['score']):.2f}",
                            metric["id"],
                            direction,
                            mode,
                            normalization_basis,
                            _format_metric_value(
                                metric_path, float(metric["baseline_value"])
                            ),
                            _format_metric_value(
                                metric_path, float(metric["candidate_value"])
                            ),
                            f"{float(metric['raw_score']):.2f}",
                            f"{float(metric['score']):.2f}",
                            boundary_status,
                        )
                    )
                    + " |"
                )
    missing = [
        (
            str(score["platform_group"]),
            ", ".join(
                str(item.get("id", item))
                for item in score.get("missing_metrics", [])
            ),
        )
        for score in scores
        if score.get("missing_metrics")
    ]
    if missing:
        lines.extend(["", "缺失采样而未计分的指标："])
        for platform_group, ids in missing:
            lines.append(f"- `{platform_group}`：{ids}。")
    return lines


def _sorted_aggregates(
    aggregates: Sequence[Mapping[str, Any]],
    baseline_engines: Mapping[str, str],
) -> list[Mapping[str, Any]]:
    engine_rank = {
        (group, engine): position
        for position, (group, engine) in enumerate(
            _engine_workload_order(aggregates, baseline_engines)
        )
    }
    return sorted(
        aggregates,
        key=lambda aggregate: (
            engine_rank.get(
                (
                    str(aggregate["platform_group"]),
                    str(aggregate["engine_id"]),
                ),
                999,
            ),
            WORKLOAD_ORDER.get(str(aggregate["workload_id"]), 99),
        ),
    )


def _raw_metric_cell(
    aggregate: Mapping[str, Any], metric_path: str, digits: int = 2
) -> str:
    metric = aggregate.get("metrics", {}).get(metric_path)
    return _format_range(metric if isinstance(metric, Mapping) else None, digits)


def _format_memory_delta(value: float | None) -> str:
    if value is None or not math.isfinite(value):
        return "—"
    return _format_number(value, 1)


def _build_runtime_memory_section(
    aggregates: Sequence[Mapping[str, Any]],
    baseline_engines: Mapping[str, str],
) -> list[str]:
    index = _aggregate_index(aggregates)
    lines = [
        "### 4.1.1 运行时内存净增量（观测，不计入总分）",
        "",
        (
            "本表用于剥离引擎冷启动进程基线，直观对比运行时资源驻留增量；"
            "仅作观测披露，不计入总分。"
        ),
        "",
        (
            "`S2 净增量 = S2 RAM/PSS 中位数 - S1 RAM/PSS 中位数`；"
            "`S3b 峰值净增量 = S3b RAM/PSS 峰值 - S1 RAM/PSS 中位数`。"
        ),
        "",
        "| 平台组 | 引擎 | S2 净增量 (MB) | S3b 峰值净增量 (MB) |",
        "| --- | --- | ---: | ---: |",
    ]
    for platform_group, engine_id in _engine_workload_order(
        aggregates, baseline_engines
    ):
        s1_median = _metric_median(
            index,
            platform_group,
            engine_id,
            "S1",
            "resources.ram_or_pss_median_mb",
        )
        s2_median = _metric_median(
            index,
            platform_group,
            engine_id,
            "S2",
            "resources.ram_or_pss_median_mb",
        )
        s3b_peak = _metric_median(
            index,
            platform_group,
            engine_id,
            "S3b",
            "resources.ram_or_pss_peak_mb",
        )
        s2_delta = (
            s2_median - s1_median
            if s1_median is not None and s2_median is not None
            else None
        )
        s3b_delta = (
            s3b_peak - s1_median
            if s1_median is not None and s3b_peak is not None
            else None
        )
        lines.append(
            "| "
            + " | ".join(
                _markdown_cell(cell)
                for cell in (
                    platform_group,
                    engine_id,
                    _format_memory_delta(s2_delta),
                    _format_memory_delta(s3b_delta),
                )
            )
            + " |"
        )
    return lines


def _build_raw_section(
    aggregates: Sequence[Mapping[str, Any]],
    baseline_engines: Mapping[str, str],
) -> list[str]:
    rows = _sorted_aggregates(aggregates, baseline_engines)
    lines = [
        "## 4. 原始中位数与波动范围",
        "",
        "单元格格式为“中位数（最小值–最大值）”。",
        "",
        "### 4.1 帧率与资源",
        "",
        "| 平台组 | 引擎 | 剧本 | 轮数 | 目标 FPS | Avg FPS | 1% Low FPS | P95 (ms) | P99 (ms) | Max (ms) | >1.5×预算 Jank (%) | RAM/PSS 中位 (MB) | RAM/PSS 峰值 (MB) | CPU (%) |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for aggregate in rows:
        lines.append(
            "| "
            + " | ".join(
                _markdown_cell(cell)
                for cell in (
                    aggregate["platform_group"],
                    aggregate["engine_id"],
                    aggregate["workload_id"],
                    aggregate["round_count"],
                    _raw_metric_cell(
                        aggregate, "frame_pacing.target_fps", 0
                    ),
                    _raw_metric_cell(aggregate, "frame_pacing.avg_fps"),
                    _raw_metric_cell(aggregate, "frame_pacing.low_1pct_fps"),
                    _raw_metric_cell(aggregate, "frame_pacing.p95_frame_ms"),
                    _raw_metric_cell(aggregate, "frame_pacing.p99_frame_ms"),
                    _raw_metric_cell(aggregate, "frame_pacing.max_frame_ms"),
                    _raw_metric_cell(
                        aggregate,
                        "frame_pacing.jank_gt_1_5x_budget_pct",
                    ),
                    _raw_metric_cell(
                        aggregate, "resources.ram_or_pss_median_mb", 1
                    ),
                    _raw_metric_cell(
                        aggregate, "resources.ram_or_pss_peak_mb", 1
                    ),
                    _raw_metric_cell(aggregate, "resources.cpu_avg_pct", 1),
                )
            )
            + " |"
        )

    lines.extend(
        [
            "",
            (
                "注：`>1.5×预算 Jank (%)` 按 "
                "`frame_time > 1.5 × (1000 / target_fps)` 计算；"
                "`frame_pacing.jank_gt_16_67ms_pct` 为 legacy 固定阈值指标"
                "（`> 16.67 ms`），不可跨 60/90/120 FPS 档位直接比较。"
            ),
            "",
        ]
    )
    lines.extend(_build_runtime_memory_section(aggregates, baseline_engines))
    lines.extend(
        [
            "",
            "### 4.2 延迟与功耗温控",
            "",
            "| 平台组 | 引擎 | 剧本 | 引擎冷启动 (ms) | 冷启动 TTI (ms) | 读档 (ms) | 夜间 UI (ms) | 平均功耗 (mW) | 净功耗 (mW) | 温升 (°C) | 峰值温度 (°C) | 后段 1% Low 比率 |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for aggregate in rows:
        lines.append(
            "| "
            + " | ".join(
                _markdown_cell(cell)
                for cell in (
                    aggregate["platform_group"],
                    aggregate["engine_id"],
                    aggregate["workload_id"],
                    _raw_metric_cell(aggregate, "latency_ms.cold_start_engine_ready", 1),
                    _raw_metric_cell(aggregate, "latency_ms.cold_start_tti", 1),
                    _raw_metric_cell(aggregate, "latency_ms.save_load", 1),
                    _raw_metric_cell(aggregate, "latency_ms.night_ui_open", 1),
                    _raw_metric_cell(aggregate, "power_thermal.avg_power_mw", 1),
                    _raw_metric_cell(aggregate, "power_thermal.net_power_mw", 1),
                    _raw_metric_cell(aggregate, "power_thermal.temp_delta_c", 2),
                    _raw_metric_cell(aggregate, "power_thermal.temp_peak_c", 2),
                    _raw_metric_cell(
                        aggregate, "power_thermal.late_1pct_fps_ratio", 3
                    ),
                )
            )
            + " |"
        )
    lines.extend(
        [
            "",
            "> 冷启动双口径：`引擎冷启动`（`latency_ms.cold_start_engine_ready`）由语义参考帧锚点与固定片头时长交叉校验得出 "
            "`max(t_anchor, t_title - T_intro)`（无显式锚点时回退为首个稳定非纯色引擎渲染帧，连续 3 帧并排除系统启动过渡页）；"
            "Android 组 Load 评分采用该口径以消除片头内容差异，并防止片头播放期间后台继续加载占便宜。"
            "`冷启动 TTI`（`latency_ms.cold_start_tti`）仍为到达标题参考帧的端到端耗时，仅作全链路观测。"
            "LWSMF 复刻 Windows Steam 原版启动片头（KAGURA GAMES Logo + 18+ 免责声明 + いもっと 动画，固定时长约 9.7 s），"
            "HBOX 与 Unity 未实现该套片头，因此两者端到端 TTI 显著偏短。",
        ]
    )
    return lines


def _build_jitter_section(
    aggregates: Sequence[Mapping[str, Any]],
    jitter_note: str | None = None,
) -> list[str]:
    lines = ["## 5. 抖动告警", ""]
    warnings: list[str] = []
    observations: list[str] = []
    for aggregate in aggregates:
        threshold = 100.0 * float(
            aggregate.get("jitter_threshold", 0.15)
        )
        prefix = (
            f"- `{aggregate['platform_group']}` / "
            f"`{aggregate['engine_id']}` / `{aggregate['workload_id']}`"
        )

        def format_item(item: Mapping[str, Any]) -> str:
            ratio = item.get("range_ratio")
            if ratio is None:
                detail = "中位数为 0 且存在非零极差"
            elif (
                isinstance(ratio, (int, float))
                and not isinstance(ratio, bool)
                and math.isfinite(float(ratio))
            ):
                detail = f"极差/中位数 = {100.0 * float(ratio):.1f}%"
            else:
                detail = "极差/中位数不可用"
            return (
                f"{prefix}：`{item.get('metric', '?')}`，{detail}"
                f"（阈值 {threshold:.0f}%）"
            )

        for item in aggregate.get("jitter_metrics", []):
            if isinstance(item, Mapping):
                warnings.append(format_item(item))
        for item in aggregate.get("observational_jitter_metrics", []):
            if isinstance(item, Mapping):
                observations.append(format_item(item))
    if warnings:
        lines.append(
            "以下计分指标超过阈值，正式发布前应按规范追加轮次并排查环境噪声："
        )
        lines.append("")
        lines.extend(warnings)
    else:
        lines.append("未触发计分指标的抖动告警。")
    if jitter_note is not None:
        note = jitter_note.strip()
        if not note:
            raise ValueError("jitter_note must not be empty")
        lines.extend(
            [
                "",
                "追加轮次后仍告警的原因说明：",
                "",
                note,
            ]
        )
    if observations:
        lines.extend(
            [
                "",
                "### 5.1 观测尾指标波动附注（不计分，不触发强制加测）",
                "",
                (
                    "以下非计分观测指标超过相对阈值，仅作透明披露，"
                    "不触发抖动告警或强制加测："
                ),
                "",
                "<details>",
                "<summary>展开查看非计分观测指标记录</summary>",
                "",
                *observations,
                "",
                "</details>",
            ]
        )
    return lines


def _suite_script_digest() -> str:
    digest = hashlib.sha256()
    report_dir = Path(__file__).resolve().parent
    for filename in (
        "schema.py",
        "aggregate.py",
        "parse_rust_baseline.py",
        "render_report.py",
    ):
        digest.update(filename.encode("utf-8"))
        digest.update((report_dir / filename).read_bytes())
    return digest.hexdigest()


def _git_revision(
    ignore_paths: Sequence[Path] = (),
) -> tuple[str | None, str | None]:
    """Return the repository HEAD hash and the working tree state."""
    repository = Path(__file__).resolve().parents[2]
    try:
        head = subprocess.run(
            ["git", "-C", str(repository), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=20.0,
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    if head.returncode != 0:
        return None, None
    revision = head.stdout.strip()
    if not revision:
        return None, None
    try:
        status = subprocess.run(
            ["git", "-C", str(repository), "status", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=20.0,
        )
    except (OSError, subprocess.SubprocessError):
        return revision, None
    if status.returncode != 0:
        return revision, None
    ignored = [path.resolve() for path in ignore_paths]
    pending: list[str] = []
    for line in status.stdout.splitlines():
        if len(line) < 4:
            continue
        raw_path = line[3:].strip().strip('"')
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1]
        candidate = (repository / raw_path).resolve()
        if any(
            candidate == path or path in candidate.parents for path in ignored
        ):
            continue
        pending.append(line)
    dirty = "dirty" if pending else "clean"
    return revision, dirty


def _build_disclosure_section(
    bundle: AggregateBundle,
    input_path: Path,
    weights_path: Path,
    config: Mapping[str, Any],
    output_paths: Sequence[Path] = (),
) -> list[str]:
    s3b_entries: set[tuple[str, str, str]] = set()
    cache_states: set[tuple[str, str, str]] = set()
    config_hashes: dict[str, set[str]] = {}
    macro_records: set[tuple[str, str, str]] = set()
    macro_deviations: set[tuple[str, str, str, str]] = set()
    power_channels: set[tuple[str, str, str, str]] = set()
    d2_channels: set[tuple[str, str, str, str, str, str]] = set()
    s4_durations: set[float] = set()
    presentmon_etw_losses: dict[
        tuple[str, str, str], dict[str, int]
    ] = {}
    for record in bundle.runs:
        meta = record.meta
        platform_group = str(meta["platform_group"])
        engine_id = str(meta["engine_id"])
        if meta["workload_id"] == "S4":
            power = record.summary.get("power_thermal")
            if isinstance(power, Mapping):
                duration = power.get("duration_sec")
                if (
                    isinstance(duration, (int, float))
                    and not isinstance(duration, bool)
                    and float(duration) > 0.0
                ):
                    s4_durations.add(round(float(duration), 1))
        if meta["workload_id"] == "S3b":
            s3b_entries.add(
                (
                    platform_group,
                    engine_id,
                    str(meta["save_entry"]),
                )
            )
        cache_states.add(
            (
                platform_group,
                engine_id,
                str(meta["cache_state"]),
            )
        )
        lost_events = meta.get("presentmon_lost_etw_events")
        if (
            isinstance(lost_events, int)
            and not isinstance(lost_events, bool)
            and lost_events >= 0
        ):
            presentmon_etw_losses.setdefault(
                (
                    platform_group,
                    engine_id,
                    str(meta["workload_id"]),
                ),
                {},
            )[str(meta["run_id"])] = lost_events
        collection = meta.get("collection")
        if isinstance(collection, Mapping):
            config_hash = collection.get("config_sha256")
            if isinstance(config_hash, str) and config_hash:
                config_hashes.setdefault(platform_group, set()).add(config_hash)
            macros = collection.get("macros")
            if isinstance(macros, list):
                for macro in macros:
                    if isinstance(macro, Mapping):
                        macro_records.add(
                            (
                                platform_group,
                                str(macro.get("hook", "unknown")),
                                str(macro.get("sha256", "—")),
                            )
                        )
            deviations = collection.get("macro_deviations")
            if isinstance(deviations, list):
                for deviation in deviations:
                    if not isinstance(deviation, Mapping):
                        continue
                    note = deviation.get("note")
                    if not isinstance(note, str) or not note.strip():
                        continue
                    macro_deviations.add(
                        (
                            platform_group,
                            str(deviation.get("engine_id", engine_id)),
                            str(deviation.get("profile", "unknown")),
                            note.strip(),
                        )
                    )
            power_source = collection.get("power_source")
            if isinstance(power_source, str) and power_source:
                power_diagnostics = collection.get("power_diagnostics")
                baseline_text = "未记录"
                if isinstance(power_diagnostics, Mapping):
                    baseline = power_diagnostics.get(
                        "idle_power_duration_seconds"
                    )
                    if (
                        isinstance(baseline, (int, float))
                        and not isinstance(baseline, bool)
                    ):
                        baseline_text = f"{float(baseline):g}s"
                power_channels.add(
                    (
                        platform_group,
                        engine_id,
                        power_source,
                        baseline_text,
                    )
                )
            d2 = collection.get("d2")
            if isinstance(d2, Mapping):
                kind = d2.get("kind")
                if isinstance(kind, str) and kind:
                    reference = str(d2.get("reference_image") or "—")
                    fps = d2.get("capture_fps")
                    fps_text = (
                        f"{float(fps):g}fps"
                        if isinstance(fps, (int, float))
                        and not isinstance(fps, bool)
                        else "—"
                    )
                    roi = d2.get("roi")
                    roi_text = "—"
                    if isinstance(roi, Mapping):
                        roi_text = (
                            f"{roi.get('x')},{roi.get('y')},"
                            f"{roi.get('width')},{roi.get('height')}"
                        )
                    threshold_text = (
                        f"MSE≤{float(d2['mse_threshold']):g}"
                        f"/SSIM≥{float(d2['ssim_threshold']):g}"
                        f"，连续 {int(d2['consecutive_frames'])} 帧"
                        if isinstance(d2.get("mse_threshold"), (int, float))
                        and isinstance(d2.get("ssim_threshold"), (int, float))
                        and isinstance(d2.get("consecutive_frames"), (int, float))
                        else "—"
                    )
                    d2_channels.add(
                        (
                            platform_group,
                            engine_id,
                            kind,
                            reference,
                            roi_text,
                            f"{fps_text}；{threshold_text}",
                        )
                    )
    input_parts = {part.casefold() for part in input_path.parts}
    synthetic_fixture = (
        {"tests", "fixtures"} <= input_parts
        or bool(bundle.runs)
        and all(
            str(record.meta["run_id"]).startswith("sample_")
            for record in bundle.runs
        )
    )
    revision, dirty = _git_revision(output_paths)

    lines = [
        "## 7. 版本、口径与已知偏差",
        "",
        (
            "- 规范版本：`1.1`；"
            f"计分引擎：`{config.get('scoring_version', '1.0')}`；"
            f"对称区间：`[{float(config['score_floor']):g}, "
            f"{float(config['score_cap']):g}]`；"
            f"配置摘要：`{file_sha256(weights_path)}`。"
        ),
        (
            "- 计分口径（`v1.0` 四种归一化模式）：`ratio_deficit` 以 "
            "`max(avg_fps, target_fps)` 归一化 1% Low 稳定比并对相对缺口计分；"
            "`excess_over_floor` 对 P99 / Max 帧耗时扣除 "
            "`min(1000/avg_fps, 1000/target_fps)` 帧时地板后计超调量；"
            "`damped_lower` 对越低越优指标按 `(B+delta)/(C+delta)` 阻尼幂律计分；"
            "`deficit_from_one` 用于越高越优的后段 1% Low 比率，截断到 `[0,1]` "
            "后按 `(1-R_B+delta)/(1-R_C+delta)` 缺口比计分（`D_B` / `D_C` 即该缺口）。"
            "单项统一 `[25, 400]` 截断，子项内等权几何平均、综合分加权几何平均。"
        ),
        (
            "- Jank 口径：`frame_pacing.jank_gt_16_67ms_pct` 为 legacy "
            "固定阈值指标（`> 16.67 ms`），不可跨 60/90/120 FPS 档位直接"
            "比较；`frame_pacing.jank_gt_1_5x_budget_pct` 按 "
            "`> 1.5 × (1000 / target_fps)` 判定，并随记录披露 "
            "`frame_pacing.target_fps`、`frame_pacing.frame_budget_ms` 与 "
            "`frame_pacing.jank_gt_1_5x_budget_threshold_ms`。"
            "历史或 Android 批次缺少新字段时以 `—` 展示。"
        ),
        (
            "- 内存口径与混批门禁：`ram_or_pss_*` 在 PC 上对应 "
            "`run_meta.json.collection.ram_metric_source` 标记的口径"
            "（`win32_working_set_shared0_pages` 表示 `Shared == 0` 真专用工作集，"
            "即任务管理器「专用工作集 / Working Set - Private」口径）。"
            "`aggregate.py` 对同一聚合集合内的 PC 轮次强制校验 `ram_metric_source` "
            "一致性：新口径与 `psutil_privateusage_legacy` 或缺失标记混在同一集合"
            "（或基线与候选两端口径不同）时直接 fail-closed 拒绝聚合；"
            "旧口径 `PrivateUsage` 仅作为 `process_samples.csv` 的 `private_bytes_mb` 列观测保留。"
        ),
        f"- 报告脚本集 SHA-256：`{_suite_script_digest()}`。",
        (
            f"- 代码库版本：`{revision[:12]}`（工作区：{dirty or '未知'}）。"
            if revision
            else "- 代码库版本：仓库尚无提交，报告以脚本集 SHA-256 作为版本标识。"
        ),
        "- 输入目录：`"
        + _display_path(input_path)
        + "`。"
        + (
            "该目录位于测试 fixture 区域，数据为合成样本，仅用于验证报告链路。"
            if synthetic_fixture
            else ""
        ),
    ]
    if s3b_entries:
        lines.append("- S3b 存档入口记录：")
        for platform_group, engine_id, save_entry in sorted(s3b_entries):
            lines.append(
                f"  - `{platform_group}` / `{engine_id}`：`{save_entry}`。"
            )
    else:
        lines.append("- S3b 存档入口：输入数据未包含 S3b 记录。")
    cache_text = ", ".join(
        f"{group}/{engine}={state}"
        for group, engine, state in sorted(cache_states)
    )
    lines.append(f"- 缓存状态记录：{cache_text or '无'}。")
    if config_hashes:
        config_text = "; ".join(
            f"`{group}`="
            + ", ".join(f"`{digest}`" for digest in sorted(digests))
            for group, digests in sorted(config_hashes.items())
        )
        lines.append(f"- 各平台组采集配置 SHA-256：{config_text}。")
    if macro_records:
        lines.append("- 采集使用的固定宏观脚本：")
        for group, hook, digest in sorted(macro_records):
            lines.append(
                f"  - `{group}` / `{hook}`：脚本 SHA-256 `{digest}`。"
            )
    if macro_deviations:
        lines.append("- 宏观脚本口径说明：")
        for group, engine, profile, note in sorted(macro_deviations):
            lines.append(
                f"  - `{group}` / `{engine}` / `{profile}`：{note}"
            )
    if power_channels:
        lines.append("- Android 功耗采集通道与基线：")
        for group, engine, source, baseline in sorted(power_channels):
            lines.append(
                f"  - `{group}` / `{engine}`：`{source}`，桌面基线 `{baseline}`。"
            )
        if any(source == "dumpsys_charge_counter" for _, _, source, _ in power_channels):
            lines.append(
                "  - `dumpsys_charge_counter` 使用整数 µAh 的 `Charge counter` 与 mV "
                "平均电压换算；已验证设备观察到约 8 mAh 步进，120 秒以上基线用于"
                "降低相位与量化误差，该通道不得与 sysfs 瞬时功耗样本混用。"
            )
        if s4_durations:
            duration_text = ", ".join(
                f"{duration:g}s" for duration in sorted(s4_durations)
            )
            lines.append(
                f"  - S4 正式窗口实测时长：{duration_text}；规范为 300 秒（5 分钟）。"
                "5 分钟短窗的 Charge counter 结果具有更高的步进量化不确定度，"
                "且不覆盖超过 5 分钟的长时热降频。"
            )
    if d2_channels:
        lines.append("- D2 延迟判定方式（视觉首帧判定）：")
        for group, engine, kind, reference, roi_text, detail in sorted(
            d2_channels
        ):
            lines.append(
                f"  - `{group}` / `{engine}` / `{kind}`：参考帧 `{reference}`"
                f"（ROI {roi_text}），采集 {detail}。"
            )
    if presentmon_etw_losses:
        lines.append("- PresentMon ETW 丢失事件（`presentmon_lost_etw_events`）：")
        for (group, engine, workload), run_counts in sorted(
            presentmon_etw_losses.items()
        ):
            ordered_counts = sorted(run_counts.items())
            total = sum(count for _, count in ordered_counts)
            maximum = max(count for _, count in ordered_counts)
            detail = (
                f"{len(ordered_counts)} 轮合计 `{total}`，"
                f"单轮最大 `{maximum}`"
            )
            positive_runs = [
                f"`{run_id}`={count}"
                for run_id, count in ordered_counts
                if count > 0
            ]
            if positive_runs:
                detail += "（非零：" + "、".join(positive_runs) + "）"
            lines.append(
                f"  - `{group}` / `{engine}` / `{workload}`：{detail}。"
            )
    lines.append(
        "- PC 与 Android 分组独立计分，不跨平台混算；D1 静态体积不纳入综合分。"
    )
    return lines


def _relative_link(path: Path, report_path: Path) -> str:
    return path.resolve().relative_to(report_path.resolve().parent).as_posix()


def _display_path(path: Path) -> str:
    """Render a path relative to the repo or cwd so reports never leak local paths."""
    resolved = path.resolve()
    for base in (ROOT_DIR, Path.cwd()):
        try:
            return resolved.relative_to(base.resolve()).as_posix()
        except ValueError:
            continue
    return resolved.name


def build_markdown_report(
    bundle: AggregateBundle,
    scores: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any],
    chart_paths: Sequence[Path],
    report_path: Path,
    input_path: Path,
    weights_path: Path,
    title: str,
    cjk_charts: bool,
    rust_baseline_scenarios: Sequence[RustBaselineScenario] | None = None,
    rust_baseline_source: Path | None = None,
    jitter_note: str | None = None,
) -> str:
    del cjk_charts
    baseline_engines = {
        str(key): str(value)
        for key, value in config["baseline_engines"].items()
    }
    generated_at = (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    lines = [
        f"# {title}",
        "",
        "> 套件：`ImoutoBench` ｜ 采集规范：`v1.1` ｜ "
        f"计分引擎：`v{config.get('scoring_version', '1.0')}` ｜ "
        f"生成时间：`{generated_at}`",
        "",
    ]
    lines.extend(_build_environment_section(bundle))
    lines.append("")
    lines.extend(
        _build_storage_section(bundle.aggregates, baseline_engines)
    )
    lines.append("")
    lines.extend(_build_score_section(scores))
    lines.append("")
    lines.extend(
        _build_raw_section(bundle.aggregates, baseline_engines)
    )
    lines.append("")
    lines.extend(_build_jitter_section(bundle.aggregates, jitter_note))
    lines.extend(["", "## 6. 对比图表", ""])
    if chart_paths:
        for chart_path in chart_paths:
            link = _relative_link(chart_path, report_path)
            alt = chart_path.stem.replace("_", " ")
            lines.extend([f"![{alt}]({link})", ""])
        if lines[-1] == "":
            lines.pop()
    else:
        lines.append("没有可生成的图表。")
    lines.append("")
    output_paths = [report_path, *(path.parent for path in chart_paths)]
    lines.extend(
        _build_disclosure_section(
            bundle, input_path, weights_path, config, output_paths
        )
    )
    if rust_baseline_scenarios:
        lines.append("")
        lines.extend(
            render_rust_baseline_section(
                rust_baseline_scenarios,
                source_path=(
                    _display_path(rust_baseline_source)
                    if rust_baseline_source is not None
                    else None
                ),
            )
        )
    lines.append("")
    return "\n".join(lines)


def _resolve_output_paths(output: str | Path) -> tuple[Path, Path]:
    target = Path(output)
    if target.suffix.casefold() == ".md":
        report_path = target
        chart_dir = target.parent / "charts"
    else:
        report_path = target / "ImoutoBench_v1_report.md"
        chart_dir = target / "charts"
    return report_path, chart_dir


def render_report(
    input_path: str | Path,
    output: str | Path,
    weights_path: str | Path = DEFAULT_WEIGHTS_PATH,
    title: str = "ImoutoBench 跨引擎性能对比报告",
    rust_baseline_log: str | Path | None = None,
    jitter_note: str | None = None,
) -> RenderedReport:
    input_dir = Path(input_path).resolve()
    weights_file = Path(weights_path).resolve()
    report_path, chart_dir = _resolve_output_paths(Path(output).resolve())
    rust_baseline_path = (
        Path(rust_baseline_log).resolve()
        if rust_baseline_log is not None
        else None
    )
    rust_baseline_scenarios = (
        parse_rust_baseline_file(rust_baseline_path)
        if rust_baseline_path is not None
        else None
    )

    config = load_scoring_config(weights_file)
    bundle = aggregate_directory(input_dir, weights_file)
    scores = evaluate_scores(bundle.aggregates, config)
    chart_paths, cjk_charts = generate_charts(
        bundle.aggregates, scores, chart_dir
    )
    markdown = build_markdown_report(
        bundle=bundle,
        scores=scores,
        config=config,
        chart_paths=chart_paths,
        report_path=report_path,
        input_path=input_dir,
        weights_path=weights_file,
        title=title,
        cjk_charts=cjk_charts,
        rust_baseline_scenarios=rust_baseline_scenarios,
        rust_baseline_source=rust_baseline_path,
        jitter_note=jitter_note,
    )
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(markdown, encoding="utf-8")
    return RenderedReport(
        report_path=report_path, chart_paths=tuple(chart_paths)
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render the ImoutoBench Markdown report and PNG charts."
    )
    parser.add_argument(
        "--input",
        "--raw-dir",
        dest="input",
        default="raw_data",
        help="Directory containing run captures, a batch directory, or raw_data.",
    )
    parser.add_argument(
        "--out",
        "--output-dir",
        dest="out",
        default="reports",
        help="Output directory, or an explicit .md report path.",
    )
    parser.add_argument(
        "--weights",
        default=str(DEFAULT_WEIGHTS_PATH),
        help="Path to scoring_weights.json.",
    )
    parser.add_argument(
        "--title",
        default="ImoutoBench 跨引擎性能对比报告",
        help="Markdown report title.",
    )
    parser.add_argument(
        "--rust-baseline-log",
        help=(
            "Captured cargo m3_perf_baseline output to append as the "
            "excluded-from-score D6 appendix."
        ),
    )
    parser.add_argument(
        "--jitter-note",
        help=(
            "Explanation recorded after jitter rounds when discrete counters "
            "or residual environmental noise still exceed the 15%% threshold."
        ),
    )
    args = parser.parse_args(argv)

    try:
        rendered = render_report(
            input_path=args.input,
            output=args.out,
            weights_path=args.weights,
            title=args.title,
            rust_baseline_log=args.rust_baseline_log,
            jitter_note=args.jitter_note,
        )
    except (
        OSError,
        ValueError,
        SchemaValidationError,
        ScoringError,
    ) as exc:
        print(f"report rendering failed: {exc}", file=sys.stderr)
        return 1

    print(f"Wrote {rendered.report_path}")
    for chart_path in rendered.chart_paths:
        print(f"Wrote {chart_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
