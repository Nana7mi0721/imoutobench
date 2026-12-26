from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SUITE = "ImoutoBench"
SPEC_VERSION = "1.1"
WORKLOADS_BY_PLATFORM = {
    "pc": ("S1", "S2", "S3a", "S3b"),
    "android": ("S1", "S2", "S3a", "S3b", "S4"),
}
ENGINES_BY_PLATFORM = {
    "pc": ("wolf_original", "imouto_life_monochrome"),
    "android": ("hbox_mv", "imouto_life_monochrome"),
}

DEVICES = {
    "pc": {
        "model": "Benchmark Desktop",
        "soc_or_cpu": "Example CPU 8-core",
        "gpu": "Example GPU",
        "ram_gb": 16,
        "os_version": "Windows 11 x64",
        "webview_version": None,
        "display_resolution": "1024x576",
        "refresh_rate_hz": 60,
        "brightness_pct": 100,
    },
    "android": {
        "model": "Benchmark Phone",
        "soc_or_cpu": "Example SoC",
        "gpu": "Example Mobile GPU",
        "ram_gb": 12,
        "os_version": "Android 14",
        "webview_version": "Chrome 131.0.0.0",
        "display_resolution": "2400x1080",
        "refresh_rate_hz": 60,
        "brightness_pct": 50,
    },
}

ENGINE_VERSIONS = {
    ("pc", "wolf_original"): "WOLF RPG Editor v2.0",
    ("pc", "imouto_life_monochrome"): "v0.1.4-sample",
    ("android", "hbox_mv"): "HBOX MV 1.0-sample",
    ("android", "imouto_life_monochrome"): "v0.1.4-sample",
}

STORAGE = {
    ("pc", "wolf_original"): (185.0, 260.0),
    ("pc", "imouto_life_monochrome"): (120.0, 155.0),
    ("android", "hbox_mv"): (92.0, 240.0),
    ("android", "imouto_life_monochrome"): (75.0, 130.0),
}

# Each profile contains stable synthetic inputs for one engine/workload pair.
PROFILES: dict[tuple[str, str, str], dict[str, float]] = {
    ("pc", "wolf_original", "S1"): {
        "tti": 2450.0,
        "avg_fps": 59.7,
        "low_fps": 57.8,
        "p95": 17.4,
        "p99": 18.2,
        "max": 27.5,
        "jank16": 1.2,
        "jank33": 0.0,
        "ram_median": 320.0,
        "ram_peak": 345.0,
        "vram": 110.0,
        "cpu": 7.0,
    },
    ("pc", "wolf_original", "S2"): {
        "save_load": 1850.0,
        "avg_fps": 59.5,
        "low_fps": 56.5,
        "p95": 17.8,
        "p99": 19.0,
        "max": 31.0,
        "jank16": 1.6,
        "jank33": 0.05,
        "ram_median": 365.0,
        "ram_peak": 390.0,
        "vram": 130.0,
        "cpu": 8.0,
    },
    ("pc", "wolf_original", "S3a"): {
        "avg_fps": 58.8,
        "low_fps": 51.0,
        "p95": 19.2,
        "p99": 23.5,
        "max": 42.0,
        "jank16": 5.0,
        "jank33": 0.4,
        "ram_median": 380.0,
        "ram_peak": 420.0,
        "vram": 140.0,
        "cpu": 14.0,
    },
    ("pc", "wolf_original", "S3b"): {
        "night_ui": 1050.0,
        "avg_fps": 57.5,
        "low_fps": 46.0,
        "p95": 21.5,
        "p99": 28.0,
        "max": 51.0,
        "jank16": 8.0,
        "jank33": 1.1,
        "ram_median": 430.0,
        "ram_peak": 470.0,
        "vram": 170.0,
        "cpu": 20.0,
    },
    ("pc", "imouto_life_monochrome", "S1"): {
        "tti": 1250.0,
        "avg_fps": 59.9,
        "low_fps": 59.0,
        "p95": 16.8,
        "p99": 17.2,
        "max": 20.0,
        "jank16": 0.3,
        "jank33": 0.0,
        "ram_median": 210.0,
        "ram_peak": 225.0,
        "vram": 85.0,
        "cpu": 4.0,
    },
    ("pc", "imouto_life_monochrome", "S2"): {
        "save_load": 760.0,
        "avg_fps": 59.8,
        "low_fps": 58.5,
        "p95": 16.9,
        "p99": 17.5,
        "max": 22.0,
        "jank16": 0.4,
        "jank33": 0.0,
        "ram_median": 225.0,
        "ram_peak": 245.0,
        "vram": 90.0,
        "cpu": 5.0,
    },
    ("pc", "imouto_life_monochrome", "S3a"): {
        "avg_fps": 59.7,
        "low_fps": 57.5,
        "p95": 17.2,
        "p99": 18.4,
        "max": 28.0,
        "jank16": 1.2,
        "jank33": 0.05,
        "ram_median": 240.0,
        "ram_peak": 270.0,
        "vram": 95.0,
        "cpu": 8.0,
    },
    ("pc", "imouto_life_monochrome", "S3b"): {
        "night_ui": 420.0,
        "avg_fps": 59.3,
        "low_fps": 55.0,
        "p95": 17.9,
        "p99": 19.5,
        "max": 30.0,
        "jank16": 1.8,
        "jank33": 0.1,
        "ram_median": 280.0,
        "ram_peak": 310.0,
        "vram": 105.0,
        "cpu": 11.0,
    },
    ("android", "hbox_mv", "S1"): {
        "tti": 5400.0,
        "avg_fps": 59.2,
        "low_fps": 55.0,
        "p95": 18.5,
        "p99": 20.0,
        "max": 38.0,
        "jank16": 2.5,
        "jank33": 0.1,
        "ram_median": 450.0,
        "ram_peak": 480.0,
        "cpu": 8.0,
    },
    ("android", "hbox_mv", "S2"): {
        "save_load": 3250.0,
        "avg_fps": 58.8,
        "low_fps": 51.0,
        "p95": 19.8,
        "p99": 24.0,
        "max": 44.0,
        "jank16": 4.0,
        "jank33": 0.3,
        "ram_median": 520.0,
        "ram_peak": 560.0,
        "cpu": 10.0,
    },
    ("android", "hbox_mv", "S3a"): {
        "avg_fps": 57.5,
        "low_fps": 43.0,
        "p95": 21.5,
        "p99": 27.5,
        "max": 55.0,
        "jank16": 8.0,
        "jank33": 1.2,
        "ram_median": 550.0,
        "ram_peak": 610.0,
        "cpu": 20.0,
    },
    ("android", "hbox_mv", "S3b"): {
        "night_ui": 1450.0,
        "avg_fps": 56.0,
        "low_fps": 34.0,
        "p95": 23.0,
        "p99": 33.0,
        "max": 70.0,
        "jank16": 13.0,
        "jank33": 3.0,
        "ram_median": 680.0,
        "ram_peak": 760.0,
        "cpu": 30.0,
    },
    ("android", "hbox_mv", "S4"): {
        "avg_fps": 58.0,
        "low_fps": 52.0,
        "p95": 18.8,
        "p99": 21.0,
        "max": 40.0,
        "jank16": 3.0,
        "jank33": 0.2,
        "ram_median": 600.0,
        "ram_peak": 650.0,
        "cpu": 15.0,
        "avg_power": 1680.0,
        "net_power": 1050.0,
        "temp_delta": 5.8,
        "late_ratio": 0.95,
    },
    ("android", "imouto_life_monochrome", "S1"): {
        "tti": 2500.0,
        "avg_fps": 59.8,
        "low_fps": 58.5,
        "p95": 17.0,
        "p99": 17.8,
        "max": 24.0,
        "jank16": 0.3,
        "jank33": 0.0,
        "ram_median": 260.0,
        "ram_peak": 280.0,
        "cpu": 5.0,
    },
    ("android", "imouto_life_monochrome", "S2"): {
        "save_load": 1150.0,
        "avg_fps": 59.7,
        "low_fps": 57.5,
        "p95": 17.3,
        "p99": 18.5,
        "max": 27.0,
        "jank16": 0.8,
        "jank33": 0.0,
        "ram_median": 285.0,
        "ram_peak": 310.0,
        "cpu": 6.0,
    },
    ("android", "imouto_life_monochrome", "S3a"): {
        "avg_fps": 59.6,
        "low_fps": 56.0,
        "p95": 17.8,
        "p99": 19.5,
        "max": 32.0,
        "jank16": 1.2,
        "jank33": 0.05,
        "ram_median": 300.0,
        "ram_peak": 340.0,
        "cpu": 9.0,
    },
    ("android", "imouto_life_monochrome", "S3b"): {
        "night_ui": 520.0,
        "avg_fps": 59.1,
        "low_fps": 52.0,
        "p95": 18.7,
        "p99": 20.5,
        "max": 38.0,
        "jank16": 1.8,
        "jank33": 0.1,
        "ram_median": 350.0,
        "ram_peak": 400.0,
        "cpu": 13.0,
    },
    ("android", "imouto_life_monochrome", "S4"): {
        "avg_fps": 59.4,
        "low_fps": 56.0,
        "p95": 17.2,
        "p99": 19.0,
        "max": 30.0,
        "jank16": 0.9,
        "jank33": 0.0,
        "ram_median": 330.0,
        "ram_peak": 370.0,
        "cpu": 10.0,
        "avg_power": 1320.0,
        "net_power": 700.0,
        "temp_delta": 2.7,
        "late_ratio": 0.99,
    },
}

SAVE_ENTRIES = {
    "S1": "none",
    "S2": "day1_slot1",
    "S3a": "day1_slot1",
    "S3b": "day1_slot2",
    "S4": "day1_slot1",
}


def _factors(round_count: int) -> list[float]:
    return [0.99, 1.0, 1.01] if round_count == 3 else [1.0, 1.01]


def _latency_block(
    profile: dict[str, float], factor: float
) -> dict[str, float | None]:
    return {
        "cold_start_tti": (
            profile["tti"] * factor if "tti" in profile else None
        ),
        "save_load": (
            profile["save_load"] * factor if "save_load" in profile else None
        ),
        "night_ui_open": (
            profile["night_ui"] * factor if "night_ui" in profile else None
        ),
    }


def _power_block(
    platform_group: str,
    workload_id: str,
    profile: dict[str, float],
    factor: float,
    round_index: int,
) -> dict[str, float | int | None]:
    if platform_group != "android" or workload_id != "S4":
        return {
            "duration_sec": None,
            "avg_power_mw": None,
            "net_power_mw": None,
            "temp_start_c": None,
            "temp_end_c": None,
            "temp_delta_c": None,
            "temp_peak_c": None,
            "late_1pct_fps_ratio": None,
        }
    temp_start = 30.0 + 0.05 * (round_index - 1)
    temp_delta = profile["temp_delta"] * factor
    temp_end = temp_start + temp_delta
    return {
        "duration_sec": 300,
        "avg_power_mw": profile["avg_power"] * factor,
        "net_power_mw": profile["net_power"] * factor,
        "temp_start_c": temp_start,
        "temp_end_c": temp_end,
        "temp_delta_c": temp_delta,
        "temp_peak_c": max(temp_start, temp_end) + 0.35,
        "late_1pct_fps_ratio": profile["late_ratio"] * factor,
    }


def _summary(
    platform_group: str,
    engine_id: str,
    workload_id: str,
    round_index: int,
    round_count: int,
    inject_jitter: bool,
) -> dict[str, Any]:
    profile = PROFILES[(platform_group, engine_id, workload_id)]
    factor = _factors(round_count)[round_index - 1]
    p99_override = None
    if (
        inject_jitter
        and platform_group == "pc"
        and engine_id == "imouto_life_monochrome"
        and workload_id == "S3a"
    ):
        p99_override = (0.93, 1.0, 1.24)[round_index - 1]

    sample_frames = {"S1": 1800, "S2": 3600, "S3a": 3600, "S3b": 3600, "S4": 18000}[
        workload_id
    ]
    package_mb, installed_total_mb = STORAGE[(platform_group, engine_id)]
    vram = (
        profile["vram"] * factor
        if platform_group == "pc"
        else None
    )
    frame_pacing: dict[str, float | int] = {
        "sample_frames": sample_frames,
        "avg_fps": profile["avg_fps"] * factor,
        "low_1pct_fps": profile["low_fps"] * factor,
        "p95_frame_ms": profile["p95"] * factor,
        "p99_frame_ms": profile["p99"]
        * (p99_override if p99_override is not None else factor),
        "max_frame_ms": profile["max"] * factor,
        "jank_gt_16_67ms_pct": profile["jank16"] * factor,
        "jank_gt_33_33ms_pct": profile["jank33"] * factor,
        "jank_gt_1_5x_budget_pct": profile["jank33"] * factor,
    }
    if platform_group == "pc":
        target_fps = 60.0
        frame_budget_ms = 1000.0 / target_fps
        frame_pacing.update(
            {
                "target_fps": target_fps,
                "frame_budget_ms": frame_budget_ms,
                "jank_gt_1_5x_budget_threshold_ms": (
                    1.5 * frame_budget_ms
                ),
            }
        )
    return {
        "suite": SUITE,
        "run_id": "",
        "storage": {
            "package_mb": package_mb,
            "installed_total_mb": installed_total_mb,
        },
        "latency_ms": _latency_block(profile, factor),
        "frame_pacing": frame_pacing,
        "resources": {
            "ram_or_pss_median_mb": profile["ram_median"] * factor,
            "ram_or_pss_peak_mb": profile["ram_peak"] * factor,
            "vram_median_mb": vram,
            "cpu_avg_pct": profile["cpu"] * factor,
        },
        "power_thermal": _power_block(
            platform_group, workload_id, profile, factor, round_index
        ),
    }


def expected_sample_run_count() -> int:
    total = 0
    for platform_group, workloads in WORKLOADS_BY_PLATFORM.items():
        for engine_id in ENGINES_BY_PLATFORM[platform_group]:
            for workload_id in workloads:
                round_count = 2 if workload_id == "S4" else 3
                total += round_count
    return total


def write_sample_raw_data(
    root: str | Path, inject_jitter: bool = True
) -> list[Path]:
    output_root = Path(root)
    output_root.mkdir(parents=True, exist_ok=True)
    for child in output_root.iterdir():
        if child.is_dir() and child.name.startswith("sample_"):
            shutil.rmtree(child)

    base_time = datetime(2026, 12, 19, 8, 0, 0, tzinfo=timezone.utc)
    written: list[Path] = []
    sequence = 0
    for platform_group, workloads in WORKLOADS_BY_PLATFORM.items():
        for engine_id in ENGINES_BY_PLATFORM[platform_group]:
            for workload_id in workloads:
                round_count = 2 if workload_id == "S4" else 3
                for round_index in range(1, round_count + 1):
                    run_id = (
                        f"sample_{platform_group}_{engine_id}_"
                        f"{workload_id}_r{round_index}"
                    )
                    timestamp = base_time + timedelta(minutes=sequence)
                    sequence += 1
                    meta = {
                        "suite": SUITE,
                        "spec_version": SPEC_VERSION,
                        "run_id": run_id,
                        "timestamp_utc": timestamp.isoformat().replace(
                            "+00:00", "Z"
                        ),
                        "platform_group": platform_group,
                        "engine_id": engine_id,
                        "engine_version": ENGINE_VERSIONS[
                            (platform_group, engine_id)
                        ],
                        "workload_id": workload_id,
                        "save_entry": (
                            "day1_slot1_advance_to_midnight"
                            if platform_group == "android"
                            and workload_id == "S3b"
                            else SAVE_ENTRIES[workload_id]
                        ),
                        "round_index": round_index,
                        "cache_state": (
                            "cold"
                            if workload_id in {"S1", "S4"}
                            else "warm"
                        ),
                        "device": dict(DEVICES[platform_group]),
                        "collection": {
                            "ram_metric_source": (
                                "win32_working_set_shared0_pages"
                            ),
                        },
                    }
                    summary = _summary(
                        platform_group,
                        engine_id,
                        workload_id,
                        round_index,
                        round_count,
                        inject_jitter,
                    )
                    summary["run_id"] = run_id

                    run_dir = output_root / run_id
                    run_dir.mkdir(parents=True, exist_ok=True)
                    (run_dir / "run_meta.json").write_text(
                        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                    (run_dir / "summary_metrics.json").write_text(
                        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                    written.append(run_dir)
    return written
