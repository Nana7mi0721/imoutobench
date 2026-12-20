from __future__ import annotations

import json
import re
from pathlib import Path

import matplotlib.image as mpimg

from scripts.report.render_report import render_report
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
    assert "- 输入目录：`sample_raw_data`。" in markdown
    assert (
        "原始日志：`tests/fixtures/rust_m3_perf_baseline_sample.log`"
        in markdown
    )
    assert str(tmp_path) not in markdown
    assert tmp_path.as_posix() not in markdown

    image_links = re.findall(r"!\[[^\]]*\]\(([^)]+)\)", markdown)
    assert len(image_links) == 4
    for link in image_links:
        assert (rendered.report_path.parent / link).is_file()
