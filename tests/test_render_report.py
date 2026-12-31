from __future__ import annotations

import json
import re
from pathlib import Path

import matplotlib.image as mpimg

from scripts.report.render_report import (
    _build_runtime_memory_section,
    _engine_label,
    _engine_workload_order,
    render_report,
)
from tests.sample_factory import write_sample_raw_data

ROOT_DIR = Path(__file__).resolve().parents[1]
RUST_BASELINE_SAMPLE = (
    ROOT_DIR
    / "tests"
    / "fixtures"
    / "rust_m3_perf_baseline_sample.log"
)


def test_render_report_end_to_end_for_pc_and_android(tmp_path: Path) -> None:
    raw_root = tmp_path / "sample_raw_data"
    write_sample_raw_data(raw_root, inject_jitter=True)
    meta_path = next(raw_root.rglob("run_meta.json"))
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["presentmon_lost_etw_events"] = 3
    collection = meta.setdefault("collection", {})
    collection["macro_deviations"] = [
        {
            "engine_id": "imouto_life_monochrome",
            "profile": "s3a_loop",
            "note": "双端均为每 2 秒一次数据面板开合。",
        }
    ]
    collection["power_source"] = "dumpsys_charge_counter"
    collection["power_diagnostics"] = {
        "idle_power_duration_seconds": 120.0,
    }
    collection["d2"] = {
        "kind": "save_load",
        "reference_image": "ilm_bedroom.png",
        "roi": {"x": 560, "y": 230, "width": 340, "height": 240},
        "capture_fps": 60.0,
        "mse_threshold": 100.0,
        "ssim_threshold": 0.98,
        "consecutive_frames": 3,
    }
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    rendered = render_report(
        raw_root,
        tmp_path / "smoke_report",
        rust_baseline_log=RUST_BASELINE_SAMPLE,
        jitter_note="低基数离散计数导致保留告警，未剔除单轮。",
    )

    assert rendered.report_path.is_file()
    assert rendered.report_path.name == "ImoutoBench_v1_report.md"
    assert len(rendered.chart_paths) == 4

    chart_names = {path.name for path in rendered.chart_paths}
    assert chart_names == {
        "pc_score_comparison.png",
        "pc_frame_memory_comparison.png",
        "android_score_comparison.png",
        "android_frame_memory_comparison.png",
    }
    for chart_path in rendered.chart_paths:
        assert chart_path.is_file()
        assert chart_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        image = mpimg.imread(chart_path)
        assert image.shape[0] > 100
        assert image.shape[1] > 100

    markdown = rendered.report_path.read_text(encoding="utf-8")
    for heading in (
        "## 1. 软硬件环境",
        "## 2. D1 静态体积",
        "## 3. 相对跑分",
        "## 4. 原始中位数与波动范围",
        "## 5. 抖动告警",
        "## 6. 对比图表",
        "## 7. 版本、口径与已知偏差",
        "## 8. D6 重构版内部微基准",
    ):
        assert heading in markdown
    assert markdown.index("## 7. 版本、口径与已知偏差") < markdown.index(
        "## 8. D6 重构版内部微基准"
    )
    assert "`frame_pacing.p99_frame_ms`" in markdown
    assert ">1.5×预算 Jank (%)" in markdown
    assert "| pc | wolf_original | S1 | 3 | 60 (60–60) |" in markdown
    assert "`frame_pacing.jank_gt_16_67ms_pct`" in markdown
    assert "legacy 固定阈值指标" in markdown
    assert "不可跨 60/90/120 FPS 档位直接比较" in markdown
    assert "`frame_pacing.jank_gt_1_5x_budget_pct`" in markdown
    assert "计分引擎：`v1.0`" in markdown
    assert "计分引擎：`1.0`" in markdown
    assert "引擎冷启动 (ms)" in markdown
    assert "冷启动 TTI (ms)" in markdown
    assert "cold_start_engine_ready" in markdown
    assert "片头" in markdown
    assert "KAGURA GAMES" in markdown
    assert "阻尼幂律相对分（单项 `[25, 400]` 对称封顶）" in markdown
    assert "1000 分封顶" not in markdown
    assert "ratio_deficit" in markdown
    assert "excess_over_floor" in markdown
    assert "damped_lower" in markdown
    assert "deficit_from_one" in markdown
    assert "触界状态" in markdown
    assert "day1_slot1_advance_to_midnight" in markdown
    assert "合成样本" in markdown
    assert "配置摘要" in markdown
    assert "脚本集 SHA-256" in markdown
    assert "代码库版本" in markdown
    assert "追加轮次后仍告警的原因说明" in markdown
    assert "低基数离散计数" in markdown
    assert "宏观脚本口径说明" in markdown
    assert "双端均为每 2 秒一次数据面板开合" in markdown
    assert "dumpsys_charge_counter" in markdown
    assert "桌面基线 `120s`" in markdown
    assert "约 8 mAh 步进" in markdown
    assert "S4 正式窗口实测时长：300s" in markdown
    assert "规范为 300 秒（5 分钟）" in markdown
    assert "不覆盖超过 5 分钟的长时热降频" in markdown
    assert "D2 延迟判定方式（视觉首帧判定）" in markdown
    assert "`ilm_bedroom.png`" in markdown
    assert "ROI 560,230,340,240" in markdown
    assert "60fps" in markdown
    assert "MSE≤100" in markdown
    assert "PresentMon ETW 丢失事件（`presentmon_lost_etw_events`）" in markdown
    assert f"`{meta['run_id']}`=3" in markdown
    assert "- 输入目录：`sample_raw_data`。" in markdown
    assert (
        "原始日志：`tests/fixtures/rust_m3_perf_baseline_sample.log`"
        in markdown
    )
    assert str(tmp_path) not in markdown
    assert tmp_path.as_posix() not in markdown

    memory_section = markdown.split(
        "### 4.1.1 运行时内存净增量", 1
    )[1].split("### 4.2 延迟与功耗温控", 1)[0]
    assert "剥离引擎冷启动进程基线" in memory_section
    assert "| pc | wolf_original | 45.0 | 150.0 |" in memory_section
    assert (
        "| pc | imouto_life_monochrome | 15.0 | 100.0 |"
        in memory_section
    )
    assert "| android | hbox_mv | 70.0 | 310.0 |" in memory_section
    assert (
        "| android | imouto_life_monochrome | 25.0 | 140.0 |"
        in memory_section
    )
    assert "None" not in memory_section
    assert "NaN" not in memory_section
    assert "nan" not in memory_section

    image_links = re.findall(r"!\[[^\]]*\]\(([^)]+)\)", markdown)
    assert len(image_links) == 4
    for link in image_links:
        assert (rendered.report_path.parent / link).is_file()


def test_render_report_keeps_observational_jitter_out_of_gate_section(
    tmp_path: Path,
) -> None:
    raw_root = tmp_path / "observational_raw"
    write_sample_raw_data(raw_root, inject_jitter=False)
    for round_index, value in enumerate([0.0, 0.03, 0.0], start=1):
        summary_path = (
            raw_root
            / f"sample_pc_imouto_life_monochrome_S2_r{round_index}"
            / "summary_metrics.json"
        )
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["frame_pacing"]["jank_gt_33_33ms_pct"] = value
        summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    rendered = render_report(raw_root, tmp_path / "observational_report")
    markdown = rendered.report_path.read_text(encoding="utf-8")
    main_section, observational_section = markdown.split(
        "## 5. 抖动告警", 1
    )[1].split("### 5.1", 1)

    assert "未触发计分指标的抖动告警" in main_section
    assert "frame_pacing.jank_gt_33_33ms_pct" not in main_section
    assert "观测尾指标波动附注" in observational_section
    assert "不触发强制加测" in observational_section
    assert "frame_pacing.jank_gt_33_33ms_pct" in observational_section
    assert "中位数为 0 且存在非零极差" in observational_section


def test_runtime_memory_section_handles_missing_metrics() -> None:
    lines = _build_runtime_memory_section(
        [
            {
                "platform_group": "pc",
                "engine_id": "wolf_original",
                "workload_id": "S1",
                "metrics": {},
            }
        ],
        {"pc": "wolf_original"},
    )
    text = "\n".join(lines)

    assert "运行时内存净增量" in text
    assert "| pc | wolf_original | — | — |" in text
    assert "None" not in text
    assert "NaN" not in text


def test_render_report_engine_labels_and_sort_order_include_lwsmf() -> None:
    assert _engine_label("lwsmf", True) == "LWSMF (Godot C#)"
    assert _engine_label("lwsmf", False) == "LWSMF (Godot C#)"
    assert _engine_label("lwsmf_steam_original", True) == "LWSMF Steam 原版"
    assert (
        _engine_label("lwsmf_steam_original", False)
        == "LWSMF Steam Original"
    )

    aggregates = [
        {"platform_group": "pc", "engine_id": engine}
        for engine in (
            "other_engine",
            "lwsmf",
            "imouto_life_monochrome",
            "wolf_original",
        )
    ] + [
        {"platform_group": "android", "engine_id": engine}
        for engine in (
            "other_engine",
            "lwsmf",
            "imouto_life_monochrome",
            "hbox_mv",
        )
    ]
    order = _engine_workload_order(
        aggregates,
        {"pc": "wolf_original", "android": "hbox_mv"},
    )
    assert order == [
        ("pc", "wolf_original"),
        ("pc", "imouto_life_monochrome"),
        ("pc", "lwsmf"),
        ("pc", "other_engine"),
        ("android", "hbox_mv"),
        ("android", "imouto_life_monochrome"),
        ("android", "lwsmf"),
        ("android", "other_engine"),
    ]

    lwsmf_order = _engine_workload_order(
        [
            {"platform_group": "pc", "engine_id": "other_engine"},
            {"platform_group": "pc", "engine_id": "lwsmf"},
            {"platform_group": "pc", "engine_id": "lwsmf_steam_original"},
        ],
        {"pc": "lwsmf_steam_original"},
    )
    assert lwsmf_order == [
        ("pc", "lwsmf_steam_original"),
        ("pc", "lwsmf"),
        ("pc", "other_engine"),
    ]


def _clone_lwsmf_runs(raw_root: Path) -> None:
    for source in sorted(
        raw_root.glob("sample_*_imouto_life_monochrome_*")
    ):
        meta = json.loads(
            (source / "run_meta.json").read_text(encoding="utf-8")
        )
        meta["engine_id"] = "lwsmf"
        meta["engine_version"] = "LWSMF 0.1-sample"
        run_id = str(meta["run_id"]).replace(
            "imouto_life_monochrome", "lwsmf"
        )
        meta["run_id"] = run_id
        summary = json.loads(
            (source / "summary_metrics.json").read_text(encoding="utf-8")
        )
        summary["run_id"] = run_id
        destination = raw_root / run_id
        destination.mkdir(parents=True, exist_ok=False)
        (destination / "run_meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (destination / "summary_metrics.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


def test_render_report_renders_lwsmf_candidate_with_stable_order(
    tmp_path: Path,
) -> None:
    raw_root = tmp_path / "sample_raw_data"
    write_sample_raw_data(raw_root, inject_jitter=True)
    _clone_lwsmf_runs(raw_root)

    weights = json.loads(
        (ROOT_DIR / "configs" / "scoring_weights.json").read_text(
            encoding="utf-8-sig"
        )
    )
    weights["candidate_engine_id"] = "lwsmf"
    weights_path = tmp_path / "scoring_weights_lwsmf.json"
    weights_path.write_text(
        json.dumps(weights, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    rendered = render_report(
        raw_root,
        tmp_path / "lwsmf_report",
        weights_path=weights_path,
    )
    markdown = rendered.report_path.read_text(encoding="utf-8")

    assert "LWSMF 0.1-sample" in markdown
    assert "| pc | wolf_original | lwsmf |" in markdown
    assert "| android | hbox_mv | lwsmf |" in markdown

    storage = markdown.split("## 2. D1 静态体积", 1)[1].split(
        "## 3. 相对跑分", 1
    )[0]
    engine_rows: list[tuple[str, str]] = []
    for line in storage.splitlines():
        if line.startswith("| pc |") or line.startswith("| android |"):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            engine_rows.append((cells[0], cells[1]))
    assert engine_rows == [
        ("pc", "wolf_original"),
        ("pc", "imouto_life_monochrome"),
        ("pc", "lwsmf"),
        ("android", "hbox_mv"),
        ("android", "imouto_life_monochrome"),
        ("android", "lwsmf"),
    ]

    raw = markdown.split("### 4.1 帧率与资源", 1)[1].split(
        "### 4.2 延迟与功耗温控", 1
    )[0]
    assert "| pc | lwsmf | S1 |" in raw
    assert "| android | lwsmf | S4 |" in raw

    assert len(rendered.chart_paths) == 4
    for chart_path in rendered.chart_paths:
        assert chart_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
