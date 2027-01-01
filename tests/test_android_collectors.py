from __future__ import annotations

import io
import json
from dataclasses import replace
from pathlib import Path
from typing import Sequence

import pytest
import scripts.android.run_android_bench as android_runner

from scripts.android.battery_probe import (
    BatteryChargingError,
    BatteryProbeError,
    ChargeCounterSample,
    RawBatterySample,
    analyze_charge_counter_samples,
    analyze_battery_samples,
    parse_dumpsys_battery,
    probe_battery_power_source,
)
from scripts.android.adb_client import AdbError
from scripts.android.config import (
    ANDROID_WORKLOADS,
    AndroidWorkload,
    AndroidTarget,
    D2Settings,
    ReferenceFrameSettings,
    RoiConfig,
    load_android_config,
    resolve_android_workload,
)
from scripts.android.env_probe import (
    EnvironmentProbeError,
    discover_target_layer,
    parse_getprop,
    parse_gles_renderer,
    parse_mem_total_gb,
    parse_online_cpu_count,
    parse_surfaceflinger_layer_names,
    parse_screen_brightness,
    parse_webview_update,
    parse_wm_density,
    parse_wm_size,
)
from scripts.android.meminfo_parser import (
    parse_activity_bound_sandboxed_pids,
    parse_meminfo_output,
    parse_package_uid,
    parse_process_list,
    parse_top_cpu_output,
    select_target_processes,
    sum_normalized_cpu_pct,
)
from scripts.android.run_android_bench import (
    AdbScreenRecording,
    BatteryWindowSample,
    CollectionError,
    PreflightError,
    ScrcpyScreenRecording,
    _collect_ready_environment,
    _read_d2_event_timestamp_ns,
    _ensure_script_for_workload,
    _late_fps_ratio,
    _power_metrics,
    _resolve_idle_power_duration,
    _resolve_d2_settings,
    _scrcpy_recording_ready,
    build_adb_screenrecord_command,
    build_engine_sequence,
    build_run_schedule,
    build_scrcpy_command,
    parse_diskstats_package_sizes,
    parse_engine_list,
    parse_am_start_output,
    parse_args as parse_android_bench_args,
    parse_du_kb,
    parse_package_storage_stats,
    parse_pm_paths,
    parse_scenario_rounds,
    probe_android_storage,
    resolve_round_count,
    validate_collection_environment,
)
from scripts.android.sf_latency_parser import (
    INT64_MAX,
    SurfaceFlingerParseError,
    analyze_latency_snapshots,
    parse_latency_text,
)

ROOT_DIR = Path(__file__).resolve().parents[1]


def _latency_text(
    refresh_period_ns: int,
    rows: Sequence[tuple[int, int, int]],
) -> str:
    lines = [str(refresh_period_ns)]
    lines.extend(f"{desired} {actual} {ready}" for desired, actual, ready in rows)
    return "\n".join(lines) + "\n"


def test_surfaceflinger_ring_buffer_dedupes_and_counts_dropped_frames() -> None:
    refresh_ns = 10_000_000
    base_ns = 1_700_000_000_000_000_000
    skipped = {400, 401, 402}
    timestamps = [
        base_ns + index * refresh_ns
        for index in range(1001)
        if index not in skipped
    ]

    snapshots: list[str] = []
    for start in range(0, len(timestamps), 100):
        window = list(reversed(timestamps[start : start + 128]))
        rows = [(value, value, value) for value in window]
        rows.extend(
            [
                (0, 0, 0),
                (INT64_MAX, INT64_MAX, INT64_MAX),
            ]
        )
        snapshots.append(_latency_text(refresh_ns, rows))

    analysis = analyze_latency_snapshots(snapshots, trim_seconds=2.0)

    assert analysis.refresh_period_ns == refresh_ns
    assert analysis.filtered_invalid_rows == 2 * len(snapshots)
    assert analysis.duplicate_rows_removed > 0
    assert analysis.metrics["sample_frames"] == 598
    assert analysis.metrics["avg_fps"] == pytest.approx(598 * 1000.0 / 6010.0)
    assert analysis.metrics["max_frame_ms"] == pytest.approx(40.0)
    assert analysis.metrics["p99_frame_ms"] == pytest.approx(10.0)
    assert analysis.metrics["jank_gt_16_67ms_pct"] == pytest.approx(
        100.0 * 1 / 598
    )
    assert analysis.dropped_frame_slots == 1
    assert analysis.dropped_frame_rate_pct == pytest.approx(
        100.0 * 1 / 599
    )
    assert analysis.metrics["jank_gt_1_5x_budget_pct"] == pytest.approx(
        100.0 * 1 / 598
    )
    assert analysis.metrics["target_fps"] == pytest.approx(60.0)
    assert analysis.metrics["frame_budget_ms"] == pytest.approx(1000.0 / 60.0)
    assert analysis.metrics[
        "jank_gt_1_5x_budget_threshold_ms"
    ] == pytest.approx(25.0)
    assert set(analysis.metrics) == {
        "sample_frames",
        "avg_fps",
        "low_1pct_fps",
        "p95_frame_ms",
        "p99_frame_ms",
        "max_frame_ms",
        "jank_gt_16_67ms_pct",
        "jank_gt_33_33ms_pct",
        "jank_gt_1_5x_budget_pct",
        "target_fps",
        "frame_budget_ms",
        "jank_gt_1_5x_budget_threshold_ms",
    }


def test_surfaceflinger_parser_rejects_empty_or_conflicting_data() -> None:
    snapshot = parse_latency_text(
        _latency_text(
            16_666_667,
            [
                (100, 100, 100),
                (50, 50, 50),
            ],
        )
    )
    with pytest.raises(SurfaceFlingerParseError, match="conflicting"):
        analyze_latency_snapshots(
            [
                snapshot,
                parse_latency_text(
                    _latency_text(16_666_667, [(999, 100, 999)])
                ),
            ],
            trim_seconds=0.0,
        )
    with pytest.raises(SurfaceFlingerParseError, match="two valid"):
        analyze_latency_snapshots(
            [_latency_text(16_666_667, [(0, 0, 0)])],
            trim_seconds=0.0,
        )


def test_surfaceflinger_parser_counts_oplus_tracker_trailer() -> None:
    snapshot = parse_latency_text(
        _latency_text(
            8_333_333,
            [
                (100, 100, 100),
                (200, 200, 200),
            ],
        )
        + "OPlusFrameTracker\n"
    )
    assert len(snapshot.frames) == 2
    assert snapshot.ignored_trailer_lines == 1


def test_meminfo_sums_main_and_webview_processes() -> None:
    output = """
Applications Memory Usage (in Kilobytes):
** MEMINFO in pid 100 [com.example.game] **
        Native Heap       1000      100       10
        Graphics           3000      200       20
        EGL mtrack          400       40        0
        GL mtrack           500       50        0
        Ashmem              600       60        0
        WebView             700       70        0
        TOTAL PSS         10000     1000      100
App Summary
                       Pss(KB)
Native Heap:            1100
Graphics:               3100
Dalvik Heap:             200
Dalvik Other:            100
Unknown:                 800
               TOTAL:  12000

** MEMINFO in pid 200 [com.google.android.webview:sandboxed_process0] **
        Native Heap        500       50        0
        TOTAL PSS          7000      700        0
App Summary
                       Pss(KB)
Native Heap:             500
Graphics:                100
Dalvik Heap:              50
Dalvik Other:             25
Unknown:                  50
               TOTAL:   8000
"""
    snapshot = parse_meminfo_output(output)

    assert [process.pid for process in snapshot.processes] == [100, 200]
    assert snapshot.total_pss_kb == 20_000
    assert snapshot.native_heap_kb == 1_600
    assert snapshot.graphics_kb == 3_200
    assert snapshot.egl_mtrack_kb == 400
    assert snapshot.gl_mtrack_kb == 500
    assert snapshot.dalvik_art_kb == 375
    assert snapshot.unknown_ashmem_webview_kb == 2_150
    assert snapshot.private_dirty_kb == 1_700
    assert snapshot.to_resource_fields()["pss_total_mb"] == pytest.approx(
        20_000 / 1024.0
    )
    assert snapshot.to_resource_fields()[
        "private_dirty_mb"
    ] == pytest.approx(1_700 / 1024.0)


def test_analyze_d2_video_writes_exact_detected_frame_png(tmp_path: Path) -> None:
    import cv2
    import numpy as np

    from scripts.android.run_android_bench import _analyze_d2_video

    video_path = tmp_path / "d2_test.avi"
    writer = cv2.VideoWriter(
        str(video_path),
        cv2.VideoWriter_fourcc(*"MJPG"),
        10.0,
        (64, 64),
    )
    assert writer.isOpened()
    yy, xx = np.mgrid[0:64, 0:64]
    checker = (((xx // 8) + (yy // 8)) % 2).astype(np.float32)
    texture = np.clip(
        40 + 160 * checker + 0.8 * xx + 0.4 * yy, 0, 255
    ).astype(np.uint8)
    pattern = np.stack([texture, texture, texture], axis=-1)
    frames = [
        np.full((64, 64, 3), value, dtype=np.uint8)
        for value in (10, 20, 30)
    ] + [pattern.copy() for _ in range(3)] + [
        np.full((64, 64, 3), 210, dtype=np.uint8)
    ]
    for frame in frames:
        writer.write(frame)
    writer.release()

    ref_path = tmp_path / "ref.png"
    cv2.imwrite(str(ref_path), pattern)
    settings = D2Settings(
        kind="cold_start_tti",
        reference_image=ref_path,
        record_seconds=5.0,
        roi=None,
        mse_threshold=100.0,
        ssim_threshold=0.98,
        consecutive_frames=3,
    )
    capture = _analyze_d2_video(
        settings,
        video_path,
        event_offset_ms=0.0,
        event_offset_source="test",
        event_offset_override_ms=None,
    )
    assert capture.detected_frame_index == 3
    saved = cv2.imread(str(tmp_path / "d2_detected_frame.png"))
    assert saved is not None
    assert np.mean(np.abs(saved.astype(float) - frames[3].astype(float))) < 1.0


def test_analyze_d2_video_uses_semantic_engine_ready_reference(tmp_path: Path) -> None:
    import cv2
    import numpy as np

    from scripts.android.run_android_bench import _analyze_d2_video

    video_path = tmp_path / "d2_engine_ready_test.avi"
    writer = cv2.VideoWriter(
        str(video_path),
        cv2.VideoWriter_fourcc(*"MJPG"),
        10.0,
        (64, 64),
    )
    assert writer.isOpened()
    yy, xx = np.mgrid[0:64, 0:64]
    checker = (((xx // 8) + (yy // 8)) % 2).astype(np.float32)
    texture = np.clip(40 + 160 * checker + 0.8 * xx + 0.4 * yy, 0, 255).astype(np.uint8)
    anchor = np.stack([texture, texture, texture], axis=-1)
    yy2, xx2 = np.mgrid[0:64, 0:64]
    stripes = np.clip(60 + 120 * ((xx2 // 4) % 2) + 0.5 * yy2, 0, 255).astype(np.uint8)
    title = np.stack([stripes, stripes, stripes], axis=-1)
    frames = (
        [np.full((64, 64, 3), 10, dtype=np.uint8) for _ in range(3)]
        + [anchor.copy() for _ in range(4)]
        + [np.full((64, 64, 3), 30, dtype=np.uint8) for _ in range(3)]
        + [title.copy() for _ in range(4)]
    )
    for frame in frames:
        writer.write(frame)
    writer.release()

    anchor_ref = tmp_path / "anchor.png"
    title_ref = tmp_path / "title.png"
    cv2.imwrite(str(anchor_ref), anchor)
    cv2.imwrite(str(title_ref), title)
    settings = D2Settings(
        kind="cold_start_tti",
        reference_image=title_ref,
        record_seconds=5.0,
        roi=None,
        mse_threshold=100.0,
        ssim_threshold=0.98,
        consecutive_frames=3,
    )
    capture = _analyze_d2_video(
        settings,
        video_path,
        event_offset_ms=0.0,
        event_offset_source="test",
        event_offset_override_ms=None,
        detect_engine_ready=True,
        engine_ready_reference=ReferenceFrameSettings(
            reference_image=anchor_ref,
            roi=RoiConfig(x=0, y=0, width=64, height=64),
            mse_threshold=100.0,
            ssim_threshold=0.98,
        ),
        intro_duration_ms=800.0,
    )
    assert capture.engine_ready_frame_index == 3
    assert capture.engine_ready_reference == str(anchor_ref)
    assert capture.engine_ready_cross_check_source == "anchor"


def test_meminfo_parses_android15_private_dirty_and_graphics_columns() -> None:
    output = """
** MEMINFO in pid 32428 [com.inusuku.imoutolife] **
                   Pss  Private  Private  SwapPss      Rss     Heap     Heap     Heap
                 Total    Dirty    Clean    Dirty    Total     Size    Alloc     Free
                ------   ------   ------   ------   ------   ------   ------   ------
  Native Heap    43236    43220        0       30    44356    59904    52823     7080
  Dalvik Heap     1604     1596        0       66     2192    15378     3090    12288
      Gfx dev     3908     3908        0        0     3912
    EGL mtrack    90684    90684        0        0    90684
    GL mtrack      576      576        0        0      576
      Unknown     8868     8788       52        1     9448
        TOTAL   195577   162124    14148      161   317448    75282    55913    19368

 App Summary
           Java Heap:    11980
         Native Heap:    43220
              Graphics:    95168
               Unknown:    10824
           TOTAL PSS:   195577            TOTAL RSS:   317448
"""
    snapshot = parse_meminfo_output(output)
    assert snapshot.total_pss_kb == 195_577
    assert snapshot.private_dirty_kb == 162_124
    assert snapshot.native_heap_kb == 43_220
    assert snapshot.graphics_kb == 95_168
    assert snapshot.egl_mtrack_kb == 90_684
    assert snapshot.gl_mtrack_kb == 576


def test_meminfo_process_selection_includes_shared_uid_webview_renderer() -> None:
    process_output = """
  PID USER         NAME
  100 u0_a123      com.example.game
  200 u0_a123      com.google.android.webview:sandboxed_process0
  300 u0_a999      com.example.game.other
"""
    entries = parse_process_list(process_output)
    target_uid = parse_package_uid(
        "Package [com.example.game]:\n  userId=10123\n"
    )
    selected = select_target_processes(
        entries,
        package_name="com.example.game",
        package_uid=target_uid,
    )
    assert [entry.pid for entry in selected] == [100, 200]


def test_activity_process_parser_finds_only_package_bound_sandboxed_webview() -> None:
    activity_output = """
    *APP* UID 99881 ProcessRecord{c71b285 14351:com.google.android.webview:sandboxed_process0:org.chromium.content.app.SandboxedProcessService0:0/u0a755i881}
      user #0 uid=10755 ISOLATED uid=99881 gids={}
      packageList={jp.hbox.imoutoseikatu}
      Services:
        - ServiceRecord{19554ef u0 jp.hbox.imoutoseikatu/org.chromium.content.app.SandboxedProcessService0:0 c:jp.hbox.imoutoseikatu}
    *APP* UID 99879 ProcessRecord{2097595 30388:com.google.android.webview:sandboxed_process0:org.chromium.content.app.SandboxedProcessService0:0/u0a626i879}
      user #0 uid=10626 ISOLATED uid=99879 gids={}
      packageList={com.example.other}
    Proc # 1: fg T/ /BTOP ---NFU- t: 0 14351:com.google.android.webview:sandboxed_process0:org.chromium.content.app.SandboxedProcessService0:0/u0a755i881 (service)
        jp.hbox.imoutoseikatu/org.chromium.content.app.SandboxedProcessService0:0<=Proc{14202:jp.hbox.imoutoseikatu/u0a755}
    Proc # 2: cch+30 b/ /CACC ------- t: 0 30388:com.google.android.webview:sandboxed_process0:org.chromium.content.app.SandboxedProcessService0:0/u0a626i879 (cch-client-act)
        com.example.other/org.chromium.content.app.SandboxedProcessService0:0<=Proc{25094:com.example.other/u0a626}
"""
    assert parse_activity_bound_sandboxed_pids(
        activity_output, "jp.hbox.imoutoseikatu"
    ) == (14351,)

    entries = parse_process_list(
        """
  PID USER          NAME
14202 u0_a755       jp.hbox.imoutoseikatu
14351 u0_i9881      com.google.android.webview:sandboxed_process0:org.chromium.content.app.SandboxedProcessService0:0
30388 u0_i9879      com.google.android.webview:sandboxed_process0:org.chromium.content.app.SandboxedProcessService0:0
"""
    )
    selected = select_target_processes(
        entries,
        package_name="jp.hbox.imoutoseikatu",
        package_uid=parse_package_uid(
            "Package [jp.hbox.imoutoseikatu]:\n  userId=10755\n"
        ),
        additional_pids=(14351,),
    )
    assert [entry.pid for entry in selected] == [14202, 14351]


def test_top_cpu_parser_uses_last_snapshot_and_normalizes() -> None:
    output = """
Tasks: 2 total
  PID  %CPU ARGS
  100  99.0 com.example.game
  200   1.0 com.google.android.webview:sandboxed_process0

Tasks: 2 total
  PID  %CPU ARGS
  100  30.0 com.example.game
  200  20.0 com.google.android.webview:sandboxed_process0
  999  90.0 unrelated
"""
    cpu = parse_top_cpu_output(output)
    assert cpu[100] == pytest.approx(30.0)
    assert sum_normalized_cpu_pct(cpu, [100, 200], logical_cpu_count=8) == (
        pytest.approx(6.25)
    )

    compact = parse_top_cpu_output(
        "Tasks: 1 total\n"
        "  PID %CPU[ARGS]\n"
        "  100 12.5 com.example.game\n"
    )
    assert compact[100] == pytest.approx(12.5)


def test_battery_calibrates_microamp_negative_discharge() -> None:
    samples = [
        RawBatterySample(-450_000, 3_900_000, 310, "Discharging", 0.0),
        RawBatterySample(-460_000, 3_880_000, 312, "Discharging", 1.0),
        RawBatterySample(-440_000, 3_900_000, 314, "Discharging", 2.0),
    ]
    analysis = analyze_battery_samples(samples)
    calibration = analysis.calibration

    assert calibration.current_source_unit == "uA"
    assert calibration.voltage_source_unit == "uV"
    assert calibration.temperature_scale == "tenths_c"
    assert calibration.discharge_current_sign == "negative"
    assert calibration.sign_consistency_pct == 100.0
    assert analysis.samples[0].current_ma == pytest.approx(-450.0)
    assert analysis.samples[0].voltage_v == pytest.approx(3.9)
    assert analysis.samples[0].temperature_c == pytest.approx(31.0)
    assert analysis.samples[0].power_mw == pytest.approx(1755.0)
    assert analysis.duration_seconds == pytest.approx(2.0)


def test_battery_calibrates_milliamp_positive_discharge() -> None:
    samples = [
        RawBatterySample(1200, 3800, 32, "Discharging", 0.0),
        RawBatterySample(1300, 3800, 32, "Discharging", 1.0),
    ]
    analysis = analyze_battery_samples(samples)

    assert analysis.calibration.current_source_unit == "mA"
    assert analysis.calibration.voltage_source_unit == "mV"
    assert analysis.calibration.temperature_scale == "degree_c"
    assert analysis.calibration.discharge_current_sign == "positive"
    assert analysis.samples[0].power_mw == pytest.approx(4560.0)


def test_battery_blocks_external_power_and_parses_dumpsys_state() -> None:
    state = parse_dumpsys_battery(
        """
AC powered: false
USB powered: true
Wireless powered: false
status: 2
"""
    )
    assert state.externally_powered is True
    assert state.status_code == 2

    with pytest.raises(BatteryChargingError, match="external power"):
        analyze_battery_samples(
            [RawBatterySample(-500_000, 4_000_000, 300, "Discharging")],
            external_power=True,
        )
    with pytest.raises(BatteryChargingError, match="charger"):
        analyze_battery_samples(
            [RawBatterySample(500_000, 4_000_000, 300, "Charging")]
        )


def test_dumpsys_charge_counter_channel_calculation_and_zero_change_guard() -> None:
    state = parse_dumpsys_battery(
        """
AC powered: false
USB powered: false
Wireless powered: false
Charge counter: 3044000
status: 3
voltage: 4145
temperature: 325
"""
    )
    assert state.charge_counter_uah == 3_044_000
    assert state.voltage_mv == 4145
    assert state.temperature_tenths_c == 325
    assert state.status_name == "Discharging"
    assert state.charge_counter_available is True
    zero_counter = parse_dumpsys_battery(
        """
AC powered: false
USB powered: false
Wireless powered: false
Charge counter: 0
status: 3
voltage: 4145
temperature: 325
"""
    )
    assert zero_counter.charge_counter_available is False

    analysis = analyze_charge_counter_samples(
        [
            ChargeCounterSample(1_000_000, 4000, 300, "Discharging", 0.0),
            ChargeCounterSample(999_000, 4000, 310, "Discharging", 3600.0),
        ]
    )
    assert analysis.consumed_uah == pytest.approx(1000.0)
    assert analysis.avg_voltage_v == pytest.approx(4.0)
    assert analysis.avg_power_mw == pytest.approx(4.0)
    assert analysis.temp_delta_c == pytest.approx(1.0)

    with pytest.raises(BatteryProbeError, match="did not decrease"):
        analyze_charge_counter_samples(
            [
                ChargeCounterSample(1_000_000, 4000, 300, "Discharging", 0.0),
                ChargeCounterSample(1_000_000, 4000, 300, "Discharging", 10.0),
            ]
        )


def test_battery_power_source_falls_back_only_for_sysfs_permission_denied() -> None:
    dumpsys = """
AC powered: false
USB powered: false
Wireless powered: false
Charge counter: 3044000
status: 3
voltage: 4145
temperature: 325
"""

    class _PermissionDeniedAdb:
        def shell(
            self, args: Sequence[str], **_: object
        ) -> str:
            if args[0] == "cat":
                raise AdbError("adb command exited 1: Permission denied")
            if args == ["dumpsys", "battery"]:
                return dumpsys
            raise AssertionError(f"unexpected command: {args}")

    assert (
        probe_battery_power_source(
            _PermissionDeniedAdb(), "/sys/class/power_supply/battery"
        )
        == "dumpsys_charge_counter"
    )


def test_charge_counter_power_metrics_produce_schema_fields() -> None:
    samples = (
        BatteryWindowSample(
            elapsed_seconds=3.0,
            raw=ChargeCounterSample(
                1_000_000, 4000, 300, "Discharging", 0.0
            ),
        ),
        BatteryWindowSample(
            elapsed_seconds=903.0,
            raw=ChargeCounterSample(
                999_000, 4000, 310, "Discharging", 900.0
            ),
        ),
    )
    fields, diagnostics = _power_metrics(
        samples,
        idle_power_mw=10.0,
        power_source="dumpsys_charge_counter",
        idle_power_duration_seconds=120.0,
    )
    assert fields["duration_sec"] == pytest.approx(900.0)
    assert fields["avg_power_mw"] == pytest.approx(16.0)
    assert fields["net_power_mw"] == pytest.approx(6.0)
    assert fields["temp_start_c"] == pytest.approx(30.0)
    assert fields["temp_end_c"] == pytest.approx(31.0)
    assert diagnostics["power_source"] == "dumpsys_charge_counter"
    assert diagnostics["idle_power_duration_seconds"] == pytest.approx(120.0)


def test_android_environment_parsers() -> None:
    properties = parse_getprop(
        """
[ro.product.manufacturer]: [ExampleCorp]
[ro.product.model]: [Phone X]
[ro.soc.model]: [Example SoC]
"""
    )
    assert properties["ro.soc.model"] == "Example SoC"
    assert parse_wm_size(
        "Physical size: 1080x2400\nOverride size: 2400x1080"
    ) == "2400x1080"
    assert parse_wm_density("Physical density: 440\nOverride density: 420") == 420
    assert parse_mem_total_gb("MemTotal:       8388608 kB\n") == pytest.approx(8.0)
    assert parse_online_cpu_count("0-3,6-7") == 6
    assert parse_gles_renderer(
        "GLES: Example, Example GPU 900, OpenGL ES 3.2"
    ) == "Example, Example GPU 900, OpenGL ES 3.2"
    assert parse_webview_update(
        "Current WebView package (name, version): "
        "(com.google.android.webview, 131.0.6778.200)"
    ) == ("com.google.android.webview", "131.0.6778.200")
    assert parse_screen_brightness(
        "mScreenBrightnessSetting=500\nmScreenBrightnessSettingMaximum=1000\n",
        "500",
    ) == (pytest.approx(50.0), "dumpsys_power")
    assert parse_screen_brightness(
        "",
        "3343",
        """
        mScreenBrightnessRangeMaximum=4674.0
        mScreenBrightnessNormalMaximum=4095.0
        mCachedBrightnessInfo.brightness=3343.0
        mCachedBrightnessInfo.brightnessMin=6.0
        mCachedBrightnessInfo.brightnessMax=4095.0
        """,
    ) == (pytest.approx(81.6092, abs=1e-3), "dumpsys_display")


class _LayerAdbStub:
    def shell(
        self, args: Sequence[str], *, check: bool = True
    ) -> str:
        if args == ["dumpsys", "SurfaceFlinger", "--list"]:
            return "\n".join(
                [
                    "com.example.game/com.example.game.MainActivity#0",
                    "Background for com.example.game#0",
                    "SurfaceView[com.example.game/com.example.game.MainActivity]",
                ]
            )
        if args[:3] == ["dumpsys", "SurfaceFlinger", "--latency"]:
            layer = args[3]
            if layer == "Background for com.example.game#0":
                return _latency_text(16_666_667, [(0, 0, 0)])
            return _latency_text(
                16_666_667,
                [(100_000_000, 100_000_000, 100_000_000)],
            )
        raise AssertionError(f"unexpected adb command: {args}")


def test_layer_discovery_keeps_only_latency_verified_package_layers() -> None:
    modern_names = parse_surfaceflinger_layer_names(
        """
RequestedLayerState{jp.hbox.imoutoseikatu/jp.hbox.imoutoseikatu.MainActivity#899724 parentId=899723}
RequestedLayerState{f83a799 jp.hbox.imoutoseikatu/jp.hbox.imoutoseikatu.MainActivity#899723 parentId=899716}
RequestedLayerState{Surface(name=d783ee6 Splash Screen jp.hbox.imoutoseikatu)/@0xfaeb119#899727}
"""
    )
    assert modern_names == (
        "jp.hbox.imoutoseikatu/jp.hbox.imoutoseikatu.MainActivity#899723",
        "jp.hbox.imoutoseikatu/jp.hbox.imoutoseikatu.MainActivity#899724",
    )

    target = AndroidTarget(
        engine_id="example",
        display_name="Example",
        engine_version="1",
        package_name="com.example.game",
        main_activity="com.example.game.MainActivity",
        surfaceflinger_layer=(
            "SurfaceView[com.example.game/com.example.game.MainActivity]"
        ),
        wireless_adb_address="192.0.2.1:5555",
    )
    result = discover_target_layer(_LayerAdbStub(), target)  # type: ignore[arg-type]

    assert [candidate.name for candidate in result.candidates] == sorted(
        [
            "com.example.game/com.example.game.MainActivity#0",
            "SurfaceView[com.example.game/com.example.game.MainActivity]",
        ]
    )
    assert result.recommended_layer == target.surfaceflinger_layer
    assert result.configured_layer_valid is True
    assert len(result.failures) == 1
    assert "no non-zero actualPresentTime" in result.failures[0]

    failing_target = AndroidTarget(
        **{
            **target.__dict__,
            "surfaceflinger_layer": "missing-layer",
        }
    )
    result_for_missing_config = discover_target_layer(
        _LayerAdbStub(), failing_target  # type: ignore[arg-type]
    )
    assert result_for_missing_config.configured_layer_valid is False


def test_example_android_config_and_argument_parsers() -> None:
    config = load_android_config(
        ROOT_DIR / "configs" / "android_targets.example.json"
    )
    assert set(config.targets) == {
        "hbox_mv",
        "imouto_life_monochrome",
        "lwsmf",
    }
    lwsmf = config.targets["lwsmf"]
    assert lwsmf.display_name == "LWSMF (Godot C#)"
    assert lwsmf.package_name == "com.lwsmf.remake"
    assert lwsmf.main_activity == "<LWSMF_MAIN_ACTIVITY>"
    assert lwsmf.surfaceflinger_layer == "<LWSMF_SURFACEFLINGER_LAYER>"
    assert lwsmf.bedroom_reference is None
    assert lwsmf.recovery_dialog_reference is None
    assert lwsmf.d2_reference_overrides == {}
    assert config.workloads["S1"].capture_seconds == pytest.approx(36.0)
    assert (
        config.workloads["S3b"].save_entry
        == "day1_slot1_advance_to_midnight"
    )
    assert config.workloads["S2"].prepare_script.is_file()
    assert config.workloads["S3a"].workload_script.is_file()
    assert config.workloads["S3b"].pre_advance_script.is_file()
    assert config.workloads["S3b"].workload_script.is_file()
    assert config.sampling.s3b_stability_seconds == pytest.approx(3.0)
    assert config.capture_backend == "adb"
    assert config.remote_capture_dir == "/data/local/tmp/imoutobench"
    assert config.macro_profiles_path.is_file()

    args = parse_android_bench_args(
        [
            "--config",
            "configs/android_targets.json",
            "--engine",
            "hbox_mv",
            "--workload",
            "S1",
            "--serial",
            "192.0.2.1:5555",
            "--rounds",
            "1",
        ]
    )
    assert args.engine == "hbox_mv"
    assert args.workload == "S1"
    assert args.rounds == 1
    assert args.round_start == 1
    assert args.serial == "192.0.2.1:5555"
    assert args.allow_non_60hz is False
    assert args.strict_env is False
    assert args.capture_backend is None


def test_refresh_rate_gate_blocks_120hz_unless_explicitly_overridden() -> None:
    environment = {
        "refresh_rate_hz": 120.0,
        "brightness_mode": "manual",
    }
    with pytest.raises(PreflightError, match="60 Hz"):
        validate_collection_environment(environment)

    allowed = validate_collection_environment(
        environment, allow_non_60hz=True
    )
    assert allowed.deviations["non_60hz_allowed"] is True
    assert allowed.deviations["refresh_rate_hz"] == pytest.approx(120.0)
    assert allowed.warnings == ()

    automatic = validate_collection_environment(
        {"refresh_rate_hz": 60.0, "brightness_mode": "automatic"}
    )
    assert len(automatic.warnings) == 1
    assert automatic.deviations["automatic_brightness_allowed"] is True
    with pytest.raises(PreflightError, match="strict-env"):
        validate_collection_environment(
            {"refresh_rate_hz": 60.0, "brightness_mode": "automatic"},
            strict_env=True,
        )

    assert _resolve_idle_power_duration(10.0, "sysfs") == (10.0, False)
    assert _resolve_idle_power_duration(
        10.0, "dumpsys_charge_counter"
    ) == (120.0, True)


def test_environment_probe_retries_until_layer_and_refresh_are_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        {
            "device": {"refresh_rate_hz": None},
            "android": {},
            "surfaceflinger": {"configured_layer_valid": True},
        },
        {
            "device": {"refresh_rate_hz": 60.0},
            "android": {},
            "surfaceflinger": {"configured_layer_valid": True},
        },
    ]
    monkeypatch.setattr(
        android_runner,
        "collect_environment",
        lambda *args, **kwargs: responses.pop(0),
    )
    environment = _collect_ready_environment(
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        attempts=2,
        delay_seconds=0.0,
    )
    assert environment["device"]["refresh_rate_hz"] == 60.0


def test_d2_capture_backend_command_builders_and_missing_scrcpy(
    tmp_path: Path,
) -> None:
    class _CommandAdb:
        adb_path = "adb"
        serial = "192.0.2.1:5555"

        @staticmethod
        def remote_shell_command(args: Sequence[str]) -> str:
            return " ".join(args)

        def device_command(self, args: Sequence[str]) -> list[str]:
            return ["adb", "-s", self.serial, *args]

    remote_path = "/data/local/tmp/imoutobench/capture.mp4"
    adb_command = build_adb_screenrecord_command(
        _CommandAdb(),  # type: ignore[arg-type]
        remote_path,
        20.0,
    )
    assert adb_command[:3] == ["adb", "-s", "192.0.2.1:5555"]
    assert "screenrecord --time-limit 20" in adb_command[-1]
    assert remote_path in adb_command[-1]

    local_path = tmp_path / "d2.mp4"
    scrcpy_command = build_scrcpy_command(
        "scrcpy.exe", "192.0.2.1:5555", local_path
    )
    assert scrcpy_command == [
        "scrcpy.exe",
        "-s",
        "192.0.2.1:5555",
        "--no-playback",
        "--no-audio",
        f"--record={local_path}",
    ]

    with pytest.raises(CollectionError, match="scrcpy executable not found"):
        ScrcpyScreenRecording(
            str(tmp_path / "missing-scrcpy"),
            "192.0.2.1:5555",
            local_path,
            1.0,
        ).start()


def test_d2_event_timestamp_reader_and_recorder_offset(tmp_path: Path) -> None:
    log_path = tmp_path / "prepare_script.log"
    event_path = log_path.with_suffix(".d2_event.json")
    event_path.write_text(
        '{"event":"save_load","monotonic_ns":100250000000}\n',
        encoding="utf-8",
    )
    assert (
        _read_d2_event_timestamp_ns(log_path, "save_load")
        == 100_250_000_000
    )
    with pytest.raises(CollectionError, match="expected 'night_ui_open'"):
        _read_d2_event_timestamp_ns(log_path, "night_ui_open")

    recorder = ScrcpyScreenRecording(
        "scrcpy",
        "192.0.2.1:5555",
        tmp_path / "unused.mp4",
        1.0,
    )
    recorder.ready_monotonic = 100.0
    assert recorder.event_offset_for_monotonic_ns(
        100_250_000_000
    ) == pytest.approx(250.0)


def test_scrcpy_readiness_requires_log_confirmation_and_nonempty_output(
    tmp_path: Path,
) -> None:
    recording = tmp_path / "recording.mp4"
    assert _scrcpy_recording_ready(False, recording) is False
    recording.write_bytes(b"")
    assert _scrcpy_recording_ready(True, recording) is False
    recording.write_bytes(b"first encoded bytes")
    assert _scrcpy_recording_ready(True, recording) is True


def test_scrcpy_recording_reports_early_process_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = tmp_path / "scrcpy.exe"
    executable.write_bytes(b"synthetic")
    local_path = tmp_path / "d2.mp4"

    class _ExitedProcess:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.stdout = io.StringIO("ERROR: adb connection lost\n")

        def poll(self) -> int:
            return 1

        def wait(self, timeout: float | None = None) -> int:
            return 1

        def terminate(self) -> None:
            return None

    monkeypatch.setattr(
        android_runner.subprocess,
        "Popen",
        lambda *args, **kwargs: _ExitedProcess(args, kwargs),
    )
    with pytest.raises(CollectionError, match="scrcpy exited 1"):
        ScrcpyScreenRecording(
            str(executable),
            "192.0.2.1:5555",
            local_path,
            1.0,
        ).start()


def test_adb_screenrecord_reports_early_permission_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _AdbRecorderClient:
        adb_path = "adb"
        serial = "192.0.2.1:5555"

        @staticmethod
        def remote_shell_command(args: Sequence[str]) -> str:
            return " ".join(args)

        def device_command(self, args: Sequence[str]) -> list[str]:
            return ["adb", "-s", self.serial, *args]

        def shell(
            self, args: Sequence[str], *, check: bool = True
        ) -> str:
            return ""

    class _ExitedProcess:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.stdout = io.StringIO(
                "Unable to open '/data/local/tmp/imoutobench/test.mp4': "
                "Permission denied\n"
            )

        def poll(self) -> int:
            return 1

        def terminate(self) -> None:
            return None

        def kill(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 1

    monkeypatch.setattr(
        android_runner.subprocess,
        "Popen",
        lambda *args, **kwargs: _ExitedProcess(args, kwargs),
    )
    with pytest.raises(CollectionError, match="exited before readiness"):
        AdbScreenRecording(
            _AdbRecorderClient(),  # type: ignore[arg-type]
            "/data/local/tmp/imoutobench/test.mp4",
            "/data/local/tmp/imoutobench",
            tmp_path / "test.mp4",
            1.0,
        ).start()


def test_s3b_requires_pre_advance_and_workload_hooks(tmp_path: Path) -> None:
    workload_script = tmp_path / "loop.py"
    workload_script.write_text("print('loop')\n", encoding="utf-8")
    pre_advance = tmp_path / "advance.py"
    pre_advance.write_text("print('advance')\n", encoding="utf-8")
    workload = AndroidWorkload(
        workload_id="S3b",
        save_entry="day1_slot1_advance_to_midnight",
        sample_seconds=60.0,
        capture_seconds=66.0,
        prepare_script=None,
        workload_script=workload_script,
        pre_advance_script=None,
        d2=None,
    )

    with pytest.raises(PreflightError, match="pre-advance"):
        _ensure_script_for_workload(
            workload, None, None, None, interactive_pause=False
        )
    with pytest.raises(PreflightError, match="workload"):
        _ensure_script_for_workload(
            replace(workload, workload_script=None),
            None,
            None,
            pre_advance,
            interactive_pause=False,
        )
    _ensure_script_for_workload(
        workload,
        None,
        None,
        pre_advance,
        interactive_pause=False,
    )


def test_s3b_direct_load_mode_validation(tmp_path: Path) -> None:
    workload_script = tmp_path / "loop.py"
    workload_script.write_text("print('loop')\n", encoding="utf-8")
    prepare = tmp_path / "s3b_prepare.py"
    prepare.write_text("print('prepare')\n", encoding="utf-8")
    pre_advance = tmp_path / "advance.py"
    pre_advance.write_text("print('advance')\n", encoding="utf-8")
    direct = AndroidWorkload(
        workload_id="S3b",
        save_entry="day1_slot2",
        sample_seconds=60.0,
        capture_seconds=66.0,
        prepare_script=prepare,
        workload_script=workload_script,
        pre_advance_script=None,
        d2=None,
    )

    _ensure_script_for_workload(
        direct, None, None, None, interactive_pause=False
    )
    _ensure_script_for_workload(
        replace(direct, save_entry="slot2_evening_bedroom"),
        None,
        None,
        None,
        interactive_pause=False,
    )
    with pytest.raises(PreflightError, match="prepare_script"):
        _ensure_script_for_workload(
            replace(direct, prepare_script=None),
            None,
            None,
            None,
            interactive_pause=False,
        )
    with pytest.raises(PreflightError, match="must not configure a pre-advance"):
        _ensure_script_for_workload(
            direct,
            None,
            None,
            pre_advance,
            interactive_pause=False,
        )
    with pytest.raises(PreflightError, match="must not configure a pre-advance"):
        _ensure_script_for_workload(
            direct, None, None, None, interactive_pause=True
        )
    with pytest.raises(PreflightError, match="save_entry"):
        _ensure_script_for_workload(
            replace(direct, save_entry="day1_slot1"),
            None,
            None,
            None,
            interactive_pause=False,
        )


def test_workload_overrides_are_resolved_per_target(tmp_path: Path) -> None:
    config_path = tmp_path / "android_targets.json"
    config_path.write_text(
        json.dumps(
            {
                "suite": "ImoutoBench",
                "spec_version": "1.1",
                "adb_path": "adb",
                "battery_sysfs_root": "/sys/class/power_supply/battery",
                "sampling": {"trim_seconds": 3.0},
                "targets": [
                    {
                        "engine_id": "hbox_mv",
                        "engine_version": "1",
                        "package_name": "com.example.hbox",
                        "main_activity": ".MainActivity",
                        "surfaceflinger_layer": "layer-hbox",
                        "wireless_adb_address": "192.0.2.1:5555",
                    },
                    {
                        "engine_id": "lwsmf",
                        "engine_version": "1",
                        "package_name": "com.example.lwsmf",
                        "main_activity": ".MainActivity",
                        "surfaceflinger_layer": "layer-lwsmf",
                        "wireless_adb_address": "192.0.2.1:5555",
                        "load_reference_overrides": {
                            "S3b": {
                                "reference_image": "late_night.png",
                                "roi": {
                                    "x": 350,
                                    "y": 0,
                                    "width": 1800,
                                    "height": 120,
                                },
                                "mse_threshold": 100.0,
                                "ssim_threshold": 0.98,
                            }
                        },
                        "workload_overrides": {
                            "S3b": {
                                "save_entry": "day1_slot2",
                                "prepare_script": "s3b_prepare.py",
                                "pre_advance_script": None,
                            }
                        },
                    },
                    {
                        "engine_id": "partial",
                        "engine_version": "1",
                        "package_name": "com.example.partial",
                        "main_activity": ".MainActivity",
                        "surfaceflinger_layer": "layer-partial",
                        "wireless_adb_address": "192.0.2.1:5555",
                        "workload_overrides": {
                            "S3b": {"save_entry": "day1_slot2"}
                        },
                    },
                ],
                "workloads": [
                    {
                        "workload_id": "S3b",
                        "save_entry": "day1_slot1_advance_to_midnight",
                        "sample_seconds": 60,
                        "prepare_script": "prepare.py",
                        "workload_script": "loop.py",
                        "pre_advance_script": "advance.py",
                        "d2": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    config = load_android_config(config_path)
    base = config.workloads["S3b"]

    lwsmf = config.targets["lwsmf"]
    assert lwsmf.load_reference_overrides["S3b"].reference_image == (
        tmp_path / "late_night.png"
    ).resolve()
    resolved = resolve_android_workload(lwsmf, base)
    assert resolved.save_entry == "day1_slot2"
    assert resolved.prepare_script == (tmp_path / "s3b_prepare.py").resolve()
    assert resolved.workload_script == (tmp_path / "loop.py").resolve()
    assert resolved.pre_advance_script is None
    assert base.pre_advance_script == (tmp_path / "advance.py").resolve()

    other = resolve_android_workload(config.targets["hbox_mv"], base)
    assert other.save_entry == base.save_entry
    assert other.prepare_script == base.prepare_script
    assert other.pre_advance_script == base.pre_advance_script
    assert other.workload_script == base.workload_script

    partial = resolve_android_workload(config.targets["partial"], base)
    assert partial.save_entry == "day1_slot2"
    assert partial.prepare_script == base.prepare_script
    assert partial.pre_advance_script == base.pre_advance_script


def test_script_environment_exposes_load_target_and_direct_s3b_flag(
    tmp_path: Path,
) -> None:
    reference = ReferenceFrameSettings(
        reference_image=tmp_path / "late_night.png",
        roi=RoiConfig(x=350, y=0, width=1800, height=120),
        mse_threshold=100.0,
        ssim_threshold=0.98,
    )
    target = AndroidTarget(
        engine_id="lwsmf",
        display_name="LWSMF",
        engine_version="1",
        package_name="com.example.lwsmf",
        main_activity=".MainActivity",
        surfaceflinger_layer="layer-lwsmf",
        wireless_adb_address="192.0.2.1:5555",
        load_reference_overrides={"S3b": reference},
    )
    direct = AndroidWorkload(
        workload_id="S3b",
        save_entry="day1_slot2",
        sample_seconds=60.0,
        capture_seconds=66.0,
        prepare_script=None,
        workload_script=None,
        pre_advance_script=None,
        d2=None,
    )

    class _Client:
        adb_path = "adb"
        serial = "192.0.2.1:5555"

    environment = android_runner._script_environment(
        _Client(),  # type: ignore[arg-type]
        target,
        direct,
        tmp_path,
        tmp_path / "event.json",
    )
    checks = json.loads(environment["IMB_PREPARE_REFERENCE_CHECKS"])
    assert checks["load_target"]["reference_image"] == str(
        reference.reference_image
    )
    assert environment["IMB_S3B_DIRECT_LOAD"] == "1"
    assert environment["IMB_SCRCPY_PATH"] == ""

    environment_with_scrcpy = android_runner._script_environment(
        _Client(),  # type: ignore[arg-type]
        target,
        direct,
        tmp_path,
        tmp_path / "event.json",
        scrcpy_path="C:/tools/scrcpy.exe",
    )
    assert environment_with_scrcpy["IMB_SCRCPY_PATH"] == "C:/tools/scrcpy.exe"

    evening_environment = android_runner._script_environment(
        _Client(),  # type: ignore[arg-type]
        target,
        replace(direct, save_entry="slot2_evening_bedroom"),
        tmp_path,
        tmp_path / "event.json",
    )
    assert evening_environment["IMB_S3B_DIRECT_LOAD"] == "1"

    advance_environment = android_runner._script_environment(
        _Client(),  # type: ignore[arg-type]
        target,
        replace(direct, save_entry="day1_slot1_advance_to_midnight"),
        tmp_path,
        tmp_path / "event.json",
    )
    assert advance_environment["IMB_S3B_DIRECT_LOAD"] == "0"


def test_d2_reference_override_is_resolved_per_target_and_workload(
    tmp_path: Path,
) -> None:
    override = ReferenceFrameSettings(
        reference_image=tmp_path / "hbox_bedroom.png",
        roi=RoiConfig(x=10, y=20, width=300, height=200),
        mse_threshold=80.0,
        ssim_threshold=0.97,
    )
    target = AndroidTarget(
        engine_id="hbox_mv",
        display_name="HBOX",
        engine_version="1",
        package_name="com.example.game",
        main_activity=".MainActivity",
        surfaceflinger_layer="layer",
        wireless_adb_address="192.0.2.1:5555",
        d2_reference_overrides={"S2": override},
    )
    workload = AndroidWorkload(
        workload_id="S2",
        save_entry="day1_slot1",
        sample_seconds=60.0,
        capture_seconds=66.0,
        prepare_script=None,
        workload_script=None,
        pre_advance_script=None,
        d2=D2Settings(
            kind="save_load",
            reference_image=None,
            record_seconds=20.0,
            roi=None,
            mse_threshold=100.0,
            ssim_threshold=0.98,
            consecutive_frames=3,
        ),
    )

    resolved = _resolve_d2_settings(target, workload)
    assert resolved is not None
    assert resolved.reference_image == override.reference_image
    assert resolved.roi == override.roi
    assert resolved.mse_threshold == pytest.approx(80.0)
    assert resolved.ssim_threshold == pytest.approx(0.97)


def test_android_auxiliary_output_parsers() -> None:
    assert parse_pm_paths(
        "package:/data/app/~~a/base.apk\n"
        "package:/data/app/~~a/split_config.apk\n"
    ) == (
        "/data/app/~~a/base.apk",
        "/data/app/~~a/split_config.apk",
    )
    assert parse_du_kb("12345\t/data/user/0/com.example.game\n") == 12345
    started = parse_am_start_output(
        "Status: ok\nThisTime: 200\nTotalTime: 950\nWaitTime: 1000\n"
    )
    assert started.total_time_ms == pytest.approx(950.0)
    assert started.this_time_ms == pytest.approx(200.0)


class _StorageAdbStub:
    def shell(self, args: Sequence[str], **_: object) -> str:
        if args[:2] == ["dumpsys", "package"]:
            return (
                "Package [com.example.game]:\n"
                "  userId=10123\n"
                "  dataDir=/data/user/0/com.example.game\n"
            )
        if args[:2] == ["pm", "path"]:
            return "package:/data/app/~~a/com.example/base.apk\n"
        if args[:2] == ["stat", "-c"]:
            return "4000000\n"
        if args[0] == "du":
            raise AdbError("adb command exited 1: Permission denied")
        if args[:3] == ["cmd", "package", "get-package-storage-stats"]:
            raise AdbError("storage stats unavailable in this synthetic case")
        if args[:2] == ["dumpsys", "diskstats"]:
            return (
                "App Sizes: [5000000, 10000000]\n"
                "App Data Sizes: [2000000, 30000000]\n"
                "Cache Sizes: [0, 1000]\n"
                "Package Names: [com.example.game, com.example.other]\n"
            )
        raise AssertionError(f"unexpected adb command: {args}")


def test_storage_du_permission_failure_uses_disclosed_diskstats_fallback() -> None:
    diskstats = (
        "App Sizes: [5000000]\n"
        "App Data Sizes: [2000000]\n"
        "Cache Sizes: [9000000]\n"
        "Package Names: [com.example.game]\n"
    )
    assert parse_diskstats_package_sizes(
        diskstats, "com.example.game"
    ) == (5_000_000, 2_000_000, 9_000_000)

    storage = probe_android_storage(
        _StorageAdbStub(),  # type: ignore[arg-type]
        "com.example.game",
    )
    assert storage.package_mb == pytest.approx(4_000_000 / (1024 * 1024))
    assert storage.installed_total_mb == pytest.approx(
        7_000_000 / (1024 * 1024)
    )
    assert storage.installed_size_source == "dumpsys_diskstats_cached"
    assert storage.warning is not None
    assert "cached" in storage.warning

    stats = parse_package_storage_stats(
        "code: 174822912 bytes (166.72 Mb)\n"
        "data: 10870784 bytes (10.37 Mb)\n"
        "apk: 146820923 bytes (140.02 Mb)\n"
    )
    assert stats["code"] == 174822912
    assert stats["data"] == 10870784


def test_environment_parser_rejects_unusable_layer_output() -> None:
    target = AndroidTarget(
        engine_id="example",
        display_name="Example",
        engine_version="1",
        package_name="com.example.game",
        main_activity=".MainActivity",
        surfaceflinger_layer="layer",
        wireless_adb_address="192.0.2.1:5555",
    )
    with pytest.raises(EnvironmentProbeError, match="fewer than two|no package"):
        discover_target_layer(
            type(
                "_EmptyAdb",
                (),
                {
                    "shell": lambda self, args, check=True: (
                        "SurfaceView[com.example.game/.MainActivity]\n"
                        if args[-1] == "--list"
                        else "16666667\n"
                    )
                },
            )(),
            target,  # type: ignore[arg-type]
        )


def test_late_fps_ratio_uses_halves_for_300s_window() -> None:
    class _WindowAnalysis:
        def __init__(self, start_ms: float, end_ms: float) -> None:
            self.sample_start_ms = start_ms
            self.sample_end_ms = end_ms
            self.windows: list[tuple[float, float]] = []

        def metrics_for_window(
            self, start_ms: float, end_ms: float
        ) -> dict[str, float]:
            self.windows.append((start_ms, end_ms))
            return {
                "low_1pct_fps": (
                    45.0 if start_ms > self.sample_start_ms else 60.0
                )
            }

    analysis_300 = _WindowAnalysis(1_000.0, 301_000.0)
    assert _late_fps_ratio(analysis_300) == pytest.approx(0.75)  # type: ignore[arg-type]
    assert analysis_300.windows == [
        (1_000.0, 151_000.0),
        (151_000.0, 301_000.0),
    ]

    analysis_900 = _WindowAnalysis(0.0, 900_000.0)
    assert _late_fps_ratio(analysis_900) == pytest.approx(0.75)  # type: ignore[arg-type]
    assert analysis_900.windows == [
        (0.0, 300_000.0),
        (600_000.0, 900_000.0),
    ]


def test_android_engine_interleave_and_scenario_round_parsing() -> None:
    args = parse_android_bench_args(
        [
            "--engines",
            "A,B",
            "--interleave",
            "--workload",
            "S1",
            "--rounds",
            "4",
            "--scenario-rounds",
            "S1=5,S2=5,S3a=3,S3b=3,S4=2",
        ]
    )
    assert args.engine is None
    assert args.engines == ("A", "B")
    assert args.interleave is True
    assert args.cooldown_sec == pytest.approx(5.0)
    assert args.scenario_rounds == {
        "S1": 5,
        "S2": 5,
        "S3a": 3,
        "S3b": 3,
        "S4": 2,
    }
    assert build_engine_sequence(
        args.engines,
        rounds=4,
        round_start=1,
        interleave=True,
    ) == ["A", "B", "B", "A", "A", "B", "B", "A"]
    assert build_engine_sequence(
        args.engines,
        rounds=2,
        round_start=2,
        interleave=True,
    ) == ["B", "A", "A", "B"]
    assert build_run_schedule(
        args.engines,
        rounds=2,
        interleave=False,
    ) == [(1, "A"), (2, "A"), (1, "B"), (2, "B")]
    assert resolve_round_count("S1", 4, args.scenario_rounds) == 5
    assert resolve_round_count("S4", 4, args.scenario_rounds) == 2
    assert resolve_round_count("S3a", 4, {"S1": 5}) == 4
    assert parse_scenario_rounds(
        "S4=2", allowed_workloads=ANDROID_WORKLOADS
    ) == {"S4": 2}

    legacy = parse_android_bench_args(
        [
            "--engine",
            "A",
            "--workload",
            "S1",
            "--rounds",
            "3",
        ]
    )
    assert legacy.engine == "A"
    assert legacy.engines is None
    assert legacy.interleave is False
    assert legacy.scenario_rounds is None
    assert legacy.cooldown_sec == pytest.approx(5.0)


def test_android_engine_and_scenario_round_arguments_are_strict() -> None:
    assert parse_engine_list("A, B") == ("A", "B")
    with pytest.raises(ValueError):
        parse_engine_list("A")
    with pytest.raises(ValueError):
        parse_engine_list("A,A")
    with pytest.raises(ValueError):
        parse_scenario_rounds("S1=0", allowed_workloads=ANDROID_WORKLOADS)
    with pytest.raises(ValueError):
        parse_scenario_rounds("S9=2", allowed_workloads=ANDROID_WORKLOADS)

    with pytest.raises(SystemExit):
        parse_android_bench_args(
            [
                "--engine",
                "A",
                "--engines",
                "A,B",
                "--workload",
                "S1",
            ]
        )
    with pytest.raises(SystemExit):
        parse_android_bench_args(["--engines", "A", "--workload", "S1"])
    for bad_scenarios in ("S1=0", "S9=2", "S1=abc", "S1=5,", "S1=5=2"):
        with pytest.raises(SystemExit):
            parse_android_bench_args(
                [
                    "--engine",
                    "A",
                    "--workload",
                    "S1",
                    "--scenario-rounds",
                    bad_scenarios,
                ]
            )


def test_android_main_interleaved_schedule_and_legacy_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    run_calls: list[dict] = []
    sleeps: list[float] = []
    screen_timeout_calls: list[tuple[str, int]] = []
    force_stop_calls: list[str] = []
    targets = {
        engine_id: AndroidTarget(
            engine_id=engine_id,
            display_name=engine_id,
            engine_version="1",
            package_name=f"com.example.{engine_id.lower()}",
            main_activity=".MainActivity",
            surfaceflinger_layer=f"layer-{engine_id}",
            wireless_adb_address="192.0.2.1:5555",
        )
        for engine_id in ("A", "B")
    }
    workload = AndroidWorkload(
        workload_id="S1",
        save_entry="none",
        sample_seconds=30.0,
        capture_seconds=36.0,
        prepare_script=None,
        workload_script=None,
        pre_advance_script=None,
        d2=None,
    )
    config = SimpleNamespace(
        targets=targets,
        workloads={"S1": workload},
        adb_path="adb",
        battery_sysfs_root="/sys/class/power_supply",
        capture_backend="adb",
    )

    class FakeAdbClient:
        def __init__(
            self, adb_path: str, *, serial: str | None = None
        ) -> None:
            self.adb_path = adb_path
            self.serial = serial

        def ensure_ready(self, serial: str) -> None:
            self.ready_serial = serial

        def shell(
            self, args: Sequence[str], **kwargs: object
        ) -> str:
            return ""

    monkeypatch.setattr(
        android_runner, "load_android_config", lambda _: config
    )
    monkeypatch.setattr(
        android_runner,
        "_ensure_script_for_workload",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(android_runner, "AdbClient", FakeAdbClient)

    def fake_screen_timeout(
        client: object, selected: AndroidWorkload, rounds: int
    ) -> tuple[str | None, int | None]:
        screen_timeout_calls.append((selected.workload_id, rounds))
        return None, None

    monkeypatch.setattr(
        android_runner, "_prepare_screen_timeout", fake_screen_timeout
    )
    monkeypatch.setattr(
        android_runner, "parse_package_uid", lambda payload: 1000
    )
    monkeypatch.setattr(
        android_runner,
        "probe_android_storage",
        lambda client, package: SimpleNamespace(warning=None),
    )

    def fake_force_stop(client: object, target: AndroidTarget) -> None:
        force_stop_calls.append(target.engine_id)

    monkeypatch.setattr(android_runner, "_force_stop_app", fake_force_stop)
    monkeypatch.setattr(
        android_runner, "launch_app", lambda client, target: None
    )

    def fake_ready_environment(
        client: object,
        selected_config: object,
        target: AndroidTarget,
    ) -> dict:
        return {
            "device": {"model": "Test Phone"},
            "android": {
                "logical_cpu_count": 8,
                "target_package": target.package_name,
            },
            "surfaceflinger": {
                "configured_layer_valid": True,
                "recommended_selector": target.surfaceflinger_layer,
            },
        }

    monkeypatch.setattr(
        android_runner, "_collect_ready_environment", fake_ready_environment
    )
    monkeypatch.setattr(
        android_runner,
        "validate_collection_environment",
        lambda *args, **kwargs: android_runner.EnvironmentGateResult(
            warnings=(), deviations={}
        ),
    )
    monkeypatch.setattr(
        android_runner.time,
        "sleep",
        lambda seconds: sleeps.append(seconds),
    )

    def fake_run_single_round(**kwargs: object):
        run_calls.append(kwargs)
        return (
            tmp_path / "run",
            {"frame_pacing": {"sample_frames": 10, "avg_fps": 60.0}},
        )

    monkeypatch.setattr(
        android_runner, "_run_single_round", fake_run_single_round
    )
    common = [
        "--config",
        str(tmp_path / "android_targets.json"),
        "--workload",
        "S1",
        "--output-root",
        str(tmp_path / "raw_data"),
    ]

    assert (
        android_runner.main(
            common
            + [
                "--engines",
                "A,B",
                "--interleave",
                "--rounds",
                "1",
                "--scenario-rounds",
                "S1=2",
                "--cooldown-sec",
                "0.1",
            ]
        )
        == 0
    )
    assert screen_timeout_calls == [("S1", 4)]
    assert [
        (call["round_index"], call["target"].engine_id) for call in run_calls
    ] == [(1, "A"), (1, "B"), (2, "B"), (2, "A")]
    assert all(
        call["execution_order"] == "interleaved_abba" for call in run_calls
    )
    assert all(
        call["environment"]["android"]["target_package"]
        == call["target"].package_name
        for call in run_calls
    )
    assert force_stop_calls[-3:] == ["A", "B", "B"]
    assert [
        seconds for seconds in sleeps if abs(seconds - 0.1) < 1e-9
    ] == [0.1, 0.1, 0.1]

    run_calls.clear()
    sleeps.clear()
    screen_timeout_calls.clear()
    assert (
        android_runner.main(
            common + ["--engine", "A", "--rounds", "2"]
        )
        == 0
    )
    assert [
        (call["round_index"], call["target"].engine_id) for call in run_calls
    ] == [(1, "A"), (2, "A")]
    assert all(call["execution_order"] is None for call in run_calls)
    assert all(
        abs(seconds - 0.1) >= 1e-9 for seconds in sleeps
    )

    assert (
        android_runner.main(
            [
                "--engine",
                "A",
                "--workload",
                "S1",
                "--interleave",
            ]
        )
        == 2
    )
    assert (
        android_runner.main(
            [
                "--engines",
                "A,B",
                "--workload",
                "S1",
                "--cooldown-sec",
                "nan",
            ]
        )
        == 2
    )
