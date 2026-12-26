from __future__ import annotations

import csv
import json
from dataclasses import replace
from pathlib import Path

import cv2
import numpy as np
import pytest
import scripts.pc.detect_tti as detect_tti_module

from scripts.pc.detect_tti import (
    Roi,
    StableFrameNotFoundError,
    TtiDetectionError,
    detect_stable_reference,
)
from scripts.pc.presentmon_parser import (
    DEFAULT_TARGET_FPS,
    PresentMonParseError,
    analyze_presentmon_csv,
)
from scripts.pc.run_pc_bench import (
    PRESENTMON_EXIT_GRACE_SECONDS,
    PRESENTMON_FLUSH_BUFFER_SECONDS,
    PRESENTMON_STARTUP_WAIT_SECONDS,
    PRESENTMON_TIMED_STOP_MARGIN_SECONDS,
    PC_WORKLOADS,
    FocusLossError,
    PcBenchError,
    PcTarget,
    PreflightError,
    _enforce_presentmon_lost_etw_limit,
    _ensure_scripts_for_workload,
    _ensure_presentmon_csv_ready,
    _load_target,
    _presentmon_timed_duration,
    _read_text_tail,
    build_engine_sequence,
    build_run_schedule,
    check_runtime_preconditions,
    count_presentmon_lost_etw_events,
    load_pc_config,
    parse_presentmon_lost_etw_events,
    parse_engine_list,
    parse_args,
    parse_scenario_rounds,
    parse_typeperf_vram_csv,
    resolve_target_fps,
    resolve_round_count,
    target_environment,
)
from scripts.pc.storage_probe import MB_DIVISOR, probe_storage

ROOT_DIR = Path(__file__).resolve().parents[1]
PRESENTMON_SAMPLE = (
    ROOT_DIR
    / "tests"
    / "fixtures"
    / "presentmon_v2_6_1_v1_metrics_sample.csv"
)


def test_presentmon_timed_stop_finishes_within_exit_grace() -> None:
    capture_seconds = 36.0
    timed_duration = _presentmon_timed_duration(capture_seconds)
    target_exit_offset = PRESENTMON_STARTUP_WAIT_SECONDS + capture_seconds
    assert timed_duration - target_exit_offset == pytest.approx(
        PRESENTMON_TIMED_STOP_MARGIN_SECONDS
    )
    assert PRESENTMON_EXIT_GRACE_SECONDS > PRESENTMON_TIMED_STOP_MARGIN_SECONDS


def test_wait_for_presentmon_timeout_forces_cleanup_and_stops_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import scripts.pc.run_pc_bench as run_pc_bench_module

    events: list[object] = []

    class _StuckPresentMon:
        returncode: int | None = None

        def __init__(self) -> None:
            self.terminated = False

        def poll(self) -> int | None:
            return None if not self.terminated else 0

        def wait(self, timeout: float) -> int:
            if not self.terminated:
                raise run_pc_bench_module.subprocess.TimeoutExpired(
                    "PresentMon.exe",
                    timeout,
                )
            self.returncode = 0
            return 0

        def terminate(self) -> None:
            events.append("terminate")
            self.terminated = True

        def kill(self) -> None:
            events.append("kill")
            self.terminated = True

    monkeypatch.setattr(
        run_pc_bench_module,
        "_stop_presentmon_session",
        lambda name: events.append(("stop_session", name)),
    )

    with pytest.raises(
        PcBenchError,
        match="did not exit after the target process ended",
    ):
        run_pc_bench_module._wait_for_presentmon_exit(
            _StuckPresentMon(),  # type: ignore[arg-type]
            timeout_seconds=0.01,
            session_name="ImoutoBench_test",
            log_path=tmp_path / "presentmon.log",
        )

    assert events == ["terminate", ("stop_session", "ImoutoBench_test")]


def test_process_tree_sampler_rejects_subminimum_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.pc.run_pc_bench as run_pc_bench_module

    ticks = iter((100.0, 100.1))
    monkeypatch.setattr(
        run_pc_bench_module.time,
        "monotonic",
        lambda: next(ticks),
    )
    monkeypatch.setattr(
        run_pc_bench_module.psutil,
        "cpu_count",
        lambda logical=True: 8,
    )

    sampler = run_pc_bench_module.ProcessTreeSampler(1234)
    with pytest.raises(
        PcBenchError,
        match="process tree samples must be at least",
    ):
        sampler.sample(0.1)


def test_list_running_presentmon_sessions_parses_logman_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.pc.run_pc_bench as run_pc_bench_module

    class Completed:
        returncode = 0
        stdout = (
            "Data Collector Set                      Type                          Status\n"
            "NT Kernel Logger                        Trace                         Running\n"
            "ImoutoBench_20261219_162923_x_S2_r1_22df29bd Trace                   Running\n"
        )

    monkeypatch.setattr(
        run_pc_bench_module.shutil, "which", lambda name: "logman"
    )
    monkeypatch.setattr(
        run_pc_bench_module.subprocess,
        "run",
        lambda *args, **kwargs: Completed(),
    )
    assert run_pc_bench_module._list_running_presentmon_sessions() == [
        "ImoutoBench_20261219_162923_x_S2_r1_22df29bd"
    ]


def test_stale_presentmon_sessions_block_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.pc.run_pc_bench as run_pc_bench_module

    monkeypatch.setattr(
        run_pc_bench_module,
        "_list_running_presentmon_sessions",
        lambda: ["ImoutoBench_stale_session"],
    )
    with pytest.raises(
        run_pc_bench_module.PcBenchError,
        match="stale PresentMon ETW session",
    ):
        run_pc_bench_module._ensure_no_running_presentmon_sessions()


def test_presentmon_v2_6_sample_trim_and_percentiles() -> None:
    analysis = analyze_presentmon_csv(PRESENTMON_SAMPLE, trim_seconds=3.0)
    metrics = analysis.metrics

    assert analysis.interval_column == "msBetweenPresents"
    assert analysis.time_column == "TimeInSeconds"
    assert analysis.total_rows == 1001
    assert analysis.rows_in_window == 401
    assert analysis.dropped_rows_removed == 1
    assert analysis.trimmed_rows == 600
    assert metrics["sample_frames"] == 400
    assert metrics["avg_fps"] == pytest.approx(92.5925925925926)
    assert metrics["low_1pct_fps"] == pytest.approx(20.0)
    assert metrics["p95_frame_ms"] == pytest.approx(10.0)
    assert metrics["p99_frame_ms"] == pytest.approx(50.0)
    assert metrics["max_frame_ms"] == pytest.approx(50.0)
    assert metrics["jank_gt_16_67ms_pct"] == pytest.approx(2.0)
    assert metrics["jank_gt_33_33ms_pct"] == pytest.approx(2.0)
    assert metrics["jank_gt_1_5x_budget_pct"] == pytest.approx(2.0)
    assert metrics["target_fps"] == pytest.approx(DEFAULT_TARGET_FPS)
    assert metrics["frame_budget_ms"] == pytest.approx(1000.0 / 60.0)
    assert metrics["jank_gt_1_5x_budget_threshold_ms"] == pytest.approx(
        1.5 * 1000.0 / 60.0
    )


def _write_presentmon_intervals(
    path: Path, intervals_ms: list[float]
) -> None:
    elapsed_ms = 0.0
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["TimeInSeconds", "msBetweenPresents"])
        for interval_ms in intervals_ms:
            writer.writerow([elapsed_ms / 1000.0, interval_ms])
            elapsed_ms += interval_ms


def test_presentmon_legacy_jank_still_flags_steady_60_fps_cadence(
    tmp_path: Path,
) -> None:
    path = tmp_path / "steady_60_fps.csv"
    _write_presentmon_intervals(path, [16.60, 16.733333] * 30)

    metrics = analyze_presentmon_csv(
        path, trim_seconds=0.0, target_fps=60.0
    ).metrics

    assert metrics["avg_fps"] == pytest.approx(60.0, abs=1e-4)
    assert metrics["jank_gt_16_67ms_pct"] == pytest.approx(50.0)
    assert metrics["jank_gt_33_33ms_pct"] == pytest.approx(0.0)
    assert metrics["jank_gt_1_5x_budget_pct"] == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("target_fps", "cadence_ms"),
    [
        (60.0, [16.60, 16.70, 16.67, 17.05]),
        (90.0, [11.05, 11.15, 11.11, 11.40]),
        (120.0, [8.28, 8.38, 8.33, 8.55]),
    ],
)
def test_presentmon_target_normalized_jank_ignores_micro_jitter(
    tmp_path: Path,
    target_fps: float,
    cadence_ms: list[float],
) -> None:
    path = tmp_path / f"steady_{target_fps:g}.csv"
    _write_presentmon_intervals(path, cadence_ms * 10)

    analysis = analyze_presentmon_csv(
        path, trim_seconds=0.0, target_fps=target_fps
    )
    metrics = analysis.metrics
    frame_budget_ms = 1000.0 / target_fps

    assert metrics["jank_gt_1_5x_budget_pct"] == pytest.approx(0.0)
    assert metrics["target_fps"] == pytest.approx(target_fps)
    assert metrics["frame_budget_ms"] == pytest.approx(frame_budget_ms)
    assert metrics["jank_gt_1_5x_budget_threshold_ms"] == pytest.approx(
        1.5 * frame_budget_ms
    )


@pytest.mark.parametrize("target_fps", [60.0, 90.0, 120.0])
def test_presentmon_target_normalized_jank_counts_true_overruns(
    tmp_path: Path, target_fps: float
) -> None:
    path = tmp_path / f"overruns_{target_fps:g}.csv"
    frame_budget_ms = 1000.0 / target_fps
    normal = [
        frame_budget_ms - 0.05,
        frame_budget_ms + 0.03,
    ] * 20
    intervals = normal + [
        1.5 * frame_budget_ms,
        1.51 * frame_budget_ms,
        2.0 * frame_budget_ms,
    ]
    _write_presentmon_intervals(path, intervals)

    metrics = analyze_presentmon_csv(
        path, trim_seconds=0.0, target_fps=target_fps
    ).metrics

    assert metrics["jank_gt_1_5x_budget_pct"] == pytest.approx(
        100.0 * 2.0 / len(intervals)
    )


def test_presentmon_qpc_window_excludes_startup_and_keeps_exact_tti_window(
    tmp_path: Path,
) -> None:
    path = tmp_path / "tti_aligned.csv"
    qpc_frequency_hz = 10_000_000
    frame_budget_ms = 1000.0 / 60.0
    elapsed_ms = 0.0
    rows: list[tuple[float, int, float]] = []
    while elapsed_ms < 12_800.0:
        rows.append(
            (
                elapsed_ms,
                round(elapsed_ms * qpc_frequency_hz / 1000.0),
                frame_budget_ms,
            )
        )
        elapsed_ms += frame_budget_ms
    rows.append(
        (
            elapsed_ms,
            round(elapsed_ms * qpc_frequency_hz / 1000.0),
            200.0,
        )
    )
    elapsed_ms += 200.0
    inserted_overrun = False
    while elapsed_ms <= 45_000.0:
        interval_ms = frame_budget_ms
        if not inserted_overrun and elapsed_ms >= 20_000.0:
            interval_ms = 2.0 * frame_budget_ms
            inserted_overrun = True
        rows.append(
            (
                elapsed_ms,
                round(elapsed_ms * qpc_frequency_hz / 1000.0),
                interval_ms,
            )
        )
        elapsed_ms += interval_ms

    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["TimeInSeconds", "QPCTime", "msBetweenPresents"])
        for elapsed, qpc_ticks, interval_ms in rows:
            writer.writerow(
                [f"{elapsed / 1000.0:.9f}", qpc_ticks, interval_ms]
            )

    sample_start_qpc = 13 * qpc_frequency_hz
    sample_end_qpc = 43 * qpc_frequency_hz
    analysis = analyze_presentmon_csv(
        path,
        trim_seconds=0.0,
        target_fps=60.0,
        sample_start_qpc_ticks=sample_start_qpc,
        sample_end_qpc_ticks=sample_end_qpc,
        qpc_frequency_hz=qpc_frequency_hz,
    )

    assert analysis.window_mode == "qpc"
    assert analysis.qpc_time_column == "QPCTime"
    assert analysis.sample_start_qpc_ticks == sample_start_qpc
    assert analysis.sample_end_qpc_ticks == sample_end_qpc
    assert analysis.sample_start_ms == pytest.approx(13_000.0, abs=1.0)
    assert analysis.sample_end_ms == pytest.approx(43_000.0, abs=1.0)
    assert analysis.metrics["max_frame_ms"] == pytest.approx(
        2.0 * frame_budget_ms
    )
    assert analysis.metrics["jank_gt_1_5x_budget_pct"] == pytest.approx(
        100.0 / analysis.metrics["sample_frames"]
    )
    assert analysis.metrics["max_frame_ms"] < 200.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sample_start_qpc_ticks": 1},
        {
            "sample_start_qpc_ticks": 2,
            "sample_end_qpc_ticks": 1,
            "qpc_frequency_hz": 10_000_000,
        },
        {
            "sample_start_qpc_ticks": 1,
            "sample_end_qpc_ticks": 2,
            "qpc_frequency_hz": 0,
        },
    ],
)
def test_presentmon_rejects_incomplete_or_invalid_qpc_windows(
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(PresentMonParseError):
        analyze_presentmon_csv(PRESENTMON_SAMPLE, trim_seconds=0.0, **kwargs)


@pytest.mark.parametrize("target_fps", [0.0, -60.0, float("nan"), float("inf")])
def test_presentmon_rejects_invalid_target_fps(target_fps: float) -> None:
    with pytest.raises(PresentMonParseError, match="target_fps"):
        analyze_presentmon_csv(
            PRESENTMON_SAMPLE,
            trim_seconds=3.0,
            target_fps=target_fps,
        )


def test_presentmon_cli_accepts_target_fps(tmp_path: Path) -> None:
    import scripts.pc.presentmon_parser as parser_module

    output_path = tmp_path / "metrics.json"
    assert (
        parser_module.main(
            [
                "--input",
                str(PRESENTMON_SAMPLE),
                "--trim-seconds",
                "3",
                "--target-fps",
                "90",
                "--output",
                str(output_path),
            ]
        )
        == 0
    )
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["target_fps"] == pytest.approx(90.0)
    assert payload["frame_budget_ms"] == pytest.approx(1000.0 / 90.0)
    assert payload["jank_gt_1_5x_budget_threshold_ms"] == pytest.approx(
        1.5 * 1000.0 / 90.0
    )


def test_presentmon_supports_mixed_case_and_display_fallback(
    tmp_path: Path,
) -> None:
    path = tmp_path / "mixed_case.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timeinseconds", "msbetweendisplaychange", "dropped"])
        for second in range(11):
            writer.writerow([second, 20.0, "0"])

    analysis = analyze_presentmon_csv(path, trim_seconds=2.0)
    assert analysis.interval_column == "msbetweendisplaychange"
    assert analysis.time_column == "timeinseconds"
    assert analysis.metrics["sample_frames"] == 7
    assert analysis.metrics["avg_fps"] == pytest.approx(50.0)
    assert analysis.metrics["p99_frame_ms"] == pytest.approx(20.0)


def test_presentmon_supports_v2_metrics_and_displayed_time_drops(
    tmp_path: Path,
) -> None:
    path = tmp_path / "v2_metrics.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["CPUStartTime", "FrameTime", "DisplayedTime"])
        for second in range(11):
            displayed = "NA" if second == 5 else "16.666667"
            writer.writerow([second * 1000, 16.666667, displayed])

    analysis = analyze_presentmon_csv(path, trim_seconds=3.0)
    assert analysis.interval_column == "FrameTime"
    assert analysis.dropped_rows_removed == 1
    assert analysis.metrics["sample_frames"] == 4
    assert analysis.metrics["avg_fps"] == pytest.approx(60.0, rel=1e-5)


def test_resolve_target_fps_uses_cli_config_or_default() -> None:
    assert resolve_target_fps(120.0, 90.0) == 120.0
    assert resolve_target_fps(None, 90.0) == 90.0
    assert resolve_target_fps(None) == DEFAULT_TARGET_FPS
    assert resolve_target_fps(None, None) == DEFAULT_TARGET_FPS

    for invalid in (0.0, -60.0, "90", True, float("nan"), float("inf")):
        with pytest.raises(PcBenchError, match="target_fps"):
            resolve_target_fps(invalid, 90.0)
        with pytest.raises(PcBenchError, match="target_fps"):
            resolve_target_fps(None, invalid)


def test_pc_main_default_target_fps_ignores_240hz_display_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import scripts.pc.run_pc_bench as runner

    target = SimpleNamespace(
        engine_id="game60",
        executable_path=tmp_path / "Game.exe",
        package_path=None,
        install_dir=tmp_path,
        save_excludes=(),
    )
    config = SimpleNamespace(
        targets={"game60": target},
        workloads={"S1": SimpleNamespace(workload_id="S1")},
        presentmon_cli_path=tmp_path / "PresentMon.exe",
        presentmon_version_pin=None,
    )
    observed: dict[str, object] = {}

    def fake_run_single_round(**kwargs: object):
        csv_path = tmp_path / "steady_60_fps.csv"
        _write_presentmon_intervals(csv_path, [16.6666666667] * 30)
        analysis = analyze_presentmon_csv(
            csv_path,
            trim_seconds=0.0,
            target_fps=float(kwargs["target_fps"]),
        )
        observed.update(analysis.metrics)
        return tmp_path / "run", {"frame_pacing": analysis.metrics}

    monkeypatch.setattr(runner, "load_pc_config", lambda _: config)
    monkeypatch.setattr(
        runner,
        "_ensure_scripts_for_workload",
        lambda *args, **kwargs: (None, None),
    )
    monkeypatch.setattr(
        runner, "check_runtime_preconditions", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        runner, "detect_presentmon_version", lambda *args: "2.6.1"
    )
    monkeypatch.setattr(
        runner,
        "probe_storage",
        lambda **kwargs: SimpleNamespace(summary_fields=lambda: {}),
    )
    monkeypatch.setattr(
        runner,
        "collect_pc_metadata",
        lambda *args: {"model": "test", "refresh_rate_hz": 240.0},
    )
    monkeypatch.setattr(runner, "_run_single_round", fake_run_single_round)

    assert (
        runner.main(
            [
                "--engine",
                "game60",
                "--workload",
                "S1",
                "--rounds",
                "1",
                "--output-root",
                str(tmp_path / "raw_data"),
            ]
        )
        == 0
    )
    assert observed["target_fps"] == pytest.approx(60.0)
    assert observed["frame_budget_ms"] == pytest.approx(1000.0 / 60.0)
    assert observed["jank_gt_1_5x_budget_pct"] == pytest.approx(0.0)


def test_presentmon_rejects_missing_interval_columns(tmp_path: Path) -> None:
    path = tmp_path / "missing.csv"
    path.write_text(
        "Application,TimeInSeconds\nGame.exe,0.0\n",
        encoding="utf-8",
    )
    with pytest.raises(PresentMonParseError, match="interval columns"):
        analyze_presentmon_csv(path)


def test_presentmon_log_reader_handles_utf16le_bom_and_accumulates_etw_losses(
    tmp_path: Path,
) -> None:
    path = tmp_path / "presentmon.log"
    text = (
        "info: PresentMon 2.6.1 x64 starting\n"
        "warning: 12 ETW events were lost.\n"
        "info: capture active\n"
        "warning: 5 ETW events were lost.\n"
        "warning: 0 ETW events were lost.\n"
        "info: capture complete\n"
    )
    path.write_bytes(b"\xff\xfe" + text.encode("utf-16-le"))

    tail = _read_text_tail(path)
    assert "\x00" not in tail
    assert "warning: 5 ETW events were lost." in tail
    assert count_presentmon_lost_etw_events(tail) == 17
    assert parse_presentmon_lost_etw_events(path) == 17


def test_presentmon_log_reader_handles_utf8_and_no_warning_log(
    tmp_path: Path,
) -> None:
    path = tmp_path / "presentmon.log"
    text = "info: PresentMon 2.6.1 capture complete\n"
    path.write_text(text, encoding="utf-8")

    assert _read_text_tail(path) == text.strip()
    assert parse_presentmon_lost_etw_events(path) == 0

    warning_path = tmp_path / "presentmon_utf8_warning.log"
    warning_path.write_text(
        "warning: 4 ETW events were lost.\n", encoding="utf-8-sig"
    )
    assert parse_presentmon_lost_etw_events(warning_path) == 4


def test_presentmon_lost_etw_gate_is_strict_and_preserves_log(
    tmp_path: Path,
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    log = run_dir / "presentmon.log"
    log.write_bytes(
        b"\xff\xfe"
        + "warning: 7 ETW events were lost.\n".encode("utf-16-le")
    )

    assert _enforce_presentmon_lost_etw_limit(log, 7) == 7
    with pytest.raises(
        PcBenchError,
        match=r"presentmon_lost_etw_events=7.*limit 5",
    ):
        _enforce_presentmon_lost_etw_limit(log, 5)
    assert log.is_file()
    assert parse_presentmon_lost_etw_events(log) == 7


def test_presentmon_lost_etw_gate_rejects_unreadable_log(tmp_path: Path) -> None:
    with pytest.raises(PcBenchError, match="cannot read PresentMon log"):
        _enforce_presentmon_lost_etw_limit(tmp_path / "missing.log", 0)


def test_storage_probe_excludes_save_and_extra_directories(
    tmp_path: Path,
) -> None:
    install_dir = tmp_path / "game"
    (install_dir / "assets").mkdir(parents=True)
    (install_dir / "SaveData").mkdir()
    (install_dir / "logs").mkdir()
    (install_dir / "Game.exe").write_bytes(b"a" * 1024)
    (install_dir / "assets" / "data.bin").write_bytes(b"b" * 2048)
    (install_dir / "SaveData" / "slot1.sav").write_bytes(b"s" * 10_000)
    (install_dir / "logs" / "trace.log").write_bytes(b"l" * 4096)
    package = tmp_path / "package.zip"
    package.write_bytes(b"p" * 512)

    result = probe_storage(package, install_dir, excluded_directories=["logs"])
    assert result.package_bytes == 512
    assert result.installed_total_bytes == 3072
    assert result.files_counted == 2
    assert result.package_mb == pytest.approx(512 / MB_DIVISOR)
    assert result.installed_total_mb == pytest.approx(3072 / MB_DIVISOR)
    assert result.excluded_directories == ("SaveData", "logs")


def _write_video(
    path: Path,
    frames: list[np.ndarray],
    fps: float = 30.0,
) -> None:
    height, width = frames[0].shape[:2]
    writer = cv2.VideoWriter(
        str(path),
        cv2.VideoWriter_fourcc(*"MJPG"),
        fps,
        (width, height),
    )
    assert writer.isOpened()
    try:
        for frame in frames:
            writer.write(frame)
    finally:
        writer.release()


def _tti_frames() -> tuple[list[np.ndarray], np.ndarray]:
    height, width = 120, 160
    background = np.full((height, width, 3), 35, dtype=np.uint8)
    target = background.copy()
    target[20:90, 20:120] = (215, 180, 40)
    target[30:50, 30:110] = (30, 70, 220)
    target[58:78, 45:95] = (240, 240, 240)

    frames: list[np.ndarray] = []
    for index in range(60):
        frame = background.copy()
        if index >= 16:
            frame = target.copy()
        border = (index * 37) % 256
        frame[:8, :] = border
        frame[-8:, :] = 255 - border
        frames.append(frame)
    return frames, target


def test_detect_tti_synthetic_video_with_roi_is_within_one_frame(
    tmp_path: Path,
) -> None:
    frames, reference = _tti_frames()
    video_path = tmp_path / "tti.avi"
    reference_path = tmp_path / "reference.png"
    _write_video(video_path, frames)
    assert cv2.imwrite(str(reference_path), reference)

    result = detect_stable_reference(
        video_path,
        reference_path,
        roi=Roi(x=20, y=20, width=100, height=70),
        mse_threshold=120.0,
        ssim_threshold=0.97,
        consecutive_frames=3,
        event_start_ms=100.0,
    )

    assert abs(result.detected_frame_index - 16) <= 1
    expected_timestamp_ms = 16 * 1000.0 / 30.0
    assert result.detected_timestamp_ms == pytest.approx(
        expected_timestamp_ms, abs=1000.0 / 30.0
    )
    assert result.latency_ms == pytest.approx(
        expected_timestamp_ms - 100.0, abs=1000.0 / 30.0
    )
    assert result.mse <= 120.0
    assert result.ssim >= 0.97


def test_detect_tti_fails_when_reference_never_stabilizes(
    tmp_path: Path,
) -> None:
    frames, reference = _tti_frames()
    background_only = [
        np.full_like(reference, 35) for _ in range(15)
    ]
    video_path = tmp_path / "missing.avi"
    reference_path = tmp_path / "reference.png"
    _write_video(video_path, background_only)
    assert cv2.imwrite(str(reference_path), reference)

    with pytest.raises(StableFrameNotFoundError):
        detect_stable_reference(video_path, reference_path)


def test_detect_tti_can_skip_android_rotation_frames_before_reference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reference = np.full((60, 100, 3), 180, dtype=np.uint8)
    reference_path = tmp_path / "reference.png"
    assert cv2.imwrite(str(reference_path), reference)
    frames = [
        np.full((100, 60, 3), 20, dtype=np.uint8),
        reference.copy(),
        reference.copy(),
        reference.copy(),
    ]

    class _VariableSizeCapture:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.frames = list(frames)

        def isOpened(self) -> bool:
            return True

        def get(self, property_id: int) -> float:
            if property_id == cv2.CAP_PROP_FPS:
                return 10.0
            return 0.0

        def read(self) -> tuple[bool, np.ndarray]:
            if not self.frames:
                return False, np.empty((0, 0, 3), dtype=np.uint8)
            return True, self.frames.pop(0)

        def release(self) -> None:
            return None

    monkeypatch.setattr(
        detect_tti_module.cv2,
        "VideoCapture",
        lambda *args, **kwargs: _VariableSizeCapture(args, kwargs),
    )
    with pytest.raises(TtiDetectionError, match="dimensions differ"):
        detect_stable_reference(
            tmp_path / "video.mp4",
            reference_path,
            consecutive_frames=3,
        )

    result = detect_stable_reference(
        tmp_path / "video.mp4",
        reference_path,
        consecutive_frames=3,
        skip_mismatched_dimensions=True,
    )
    assert result.detected_frame_index == 1
    assert result.latency_ms == pytest.approx(100.0)
    assert result.frames_examined == 4


def test_example_pc_config_and_argument_parser() -> None:
    config = load_pc_config(ROOT_DIR / "configs" / "pc_targets.example.json")
    assert set(config.targets) == {
        "wolf_original",
        "imouto_life_monochrome",
        "lwsmf",
        "lwsmf_steam_original",
    }
    assert config.window_width == 1024
    assert config.window_height == 576
    assert config.presentmon_version_pin == "2.6.1"
    assert config.target_fps == pytest.approx(60.0)
    assert config.workloads["S1"].capture_seconds == pytest.approx(36.0)
    assert config.workloads["S2"].prepare_script.is_file()
    assert config.workloads["S3a"].workload_script.is_file()
    assert config.workloads["S3b"].prepare_script.is_file()

    lwsmf = config.targets["lwsmf"]
    assert lwsmf.display_name == "LWSMF (Godot C#)"
    assert lwsmf.executable_path.name == "Lwsmf.exe"
    assert lwsmf.process_name == "Lwsmf.exe"
    assert lwsmf.package_path is not None
    assert lwsmf.package_path.name == "package.zip"
    assert lwsmf.env == {}
    assert lwsmf.launch_args == ()
    assert lwsmf.save_excludes == ()
    expected_references = {
        "S1": "lwsmf_title.png",
        "S2": "lwsmf_bedroom.png",
        "S3a": "lwsmf_bedroom.png",
        "S3b": "lwsmf_night_ui.png",
    }
    ilm = config.targets["imouto_life_monochrome"]
    for workload_id, reference_name in expected_references.items():
        override = lwsmf.d2_reference_overrides[workload_id]
        assert override.reference_image.name == reference_name
        if workload_id in {"S2", "S3a"}:
            assert override.roi == Roi(x=650, y=180, width=300, height=300)
        else:
            assert override.roi == ilm.d2_reference_overrides[workload_id].roi
        assert override.mse_threshold == pytest.approx(
            ilm.d2_reference_overrides[workload_id].mse_threshold
        )
        assert override.ssim_threshold == pytest.approx(
            ilm.d2_reference_overrides[workload_id].ssim_threshold
        )

    steam_original = config.targets["lwsmf_steam_original"]
    assert steam_original.display_name == "LWSMF Steam original"
    assert steam_original.executable_path.name == "Game.exe"
    assert steam_original.process_name == "Game.exe"
    assert steam_original.package_path is None
    assert steam_original.env == {}
    assert steam_original.save_excludes == ("Save",)
    steam_references = {
        "S1": "lwsmf_steam_title.png",
        "S2": "lwsmf_steam_bedroom.png",
        "S3a": "lwsmf_steam_bedroom.png",
        "S3b": "lwsmf_steam_night_ui.png",
    }
    for workload_id, reference_name in steam_references.items():
        override = steam_original.d2_reference_overrides[workload_id]
        assert override.reference_image.name == reference_name
        if workload_id in {"S2", "S3a"}:
            assert override.roi == Roi(x=650, y=180, width=300, height=300)
        else:
            assert override.roi == ilm.d2_reference_overrides[workload_id].roi

    args = parse_args(
        [
            "--config",
            "configs/pc_targets.json",
            "--engine",
            "imouto_life_monochrome",
            "--workload",
            "S1",
            "--rounds",
            "1",
        ]
    )
    assert args.engine == "imouto_life_monochrome"
    assert args.workload == "S1"
    assert args.rounds == 1
    assert args.round_start == 1
    assert args.cache_state == "warm"


def _example_pc_config() -> dict:
    return json.loads(
        (ROOT_DIR / "configs" / "pc_targets.example.json").read_text(
            encoding="utf-8-sig"
        )
    )


def _write_pc_config(tmp_path: Path, config: dict) -> Path:
    path = tmp_path / "pc_targets.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def test_pc_config_parses_optional_target_fps(tmp_path: Path) -> None:
    config = _example_pc_config()
    config["target_fps"] = 90.0
    loaded = load_pc_config(_write_pc_config(tmp_path, config))
    assert loaded.target_fps == pytest.approx(90.0)

    del config["target_fps"]
    loaded_default = load_pc_config(_write_pc_config(tmp_path, config))
    assert loaded_default.target_fps is None


@pytest.mark.parametrize(
    "bad_target_fps",
    [0, -60, "60", True, None, float("nan"), float("inf")],
)
def test_pc_config_rejects_invalid_target_fps(
    tmp_path: Path, bad_target_fps: object
) -> None:
    config = _example_pc_config()
    config["target_fps"] = bad_target_fps
    with pytest.raises(PcBenchError, match=r"root\.target_fps"):
        load_pc_config(_write_pc_config(tmp_path, config))


def test_pc_config_parses_target_env_overrides(tmp_path: Path) -> None:
    config = _example_pc_config()
    config["targets"][2]["env"] = {
        "LWSMF_SAVE_DIR": "C:/BenchSaves/lwsmf",
        "LWSMF_EXTRA": "",
    }
    loaded = load_pc_config(_write_pc_config(tmp_path, config))
    assert loaded.targets["lwsmf"].env == {
        "LWSMF_SAVE_DIR": "C:/BenchSaves/lwsmf",
        "LWSMF_EXTRA": "",
    }
    assert loaded.targets["wolf_original"].env == {}
    assert loaded.targets["imouto_life_monochrome"].env == {}


def test_pc_config_parses_presentmon_lost_etw_limit(tmp_path: Path) -> None:
    config = _example_pc_config()
    config.pop("presentmon_lost_etw_events_limit", None)
    assert (
        load_pc_config(_write_pc_config(tmp_path, config))
        .presentmon_lost_etw_events_limit
        == 0
    )

    config["presentmon_lost_etw_events_limit"] = 25
    assert (
        load_pc_config(_write_pc_config(tmp_path, config))
        .presentmon_lost_etw_events_limit
        == 25
    )

    for invalid in (-1, 1.5, "0", True, None):
        config["presentmon_lost_etw_events_limit"] = invalid
        with pytest.raises(
            PcBenchError, match="presentmon_lost_etw_events_limit"
        ):
            load_pc_config(_write_pc_config(tmp_path, config))


@pytest.mark.parametrize(
    "bad_env",
    [
        [],
        "C:/BenchSaves/lwsmf",
        None,
        42,
        {"LWSMF_SAVE_DIR": 1},
        {"LWSMF_SAVE_DIR": None},
        {"LWSMF_SAVE_DIR": ["C:/BenchSaves/lwsmf"]},
        {"": "C:/BenchSaves/lwsmf"},
    ],
)
def test_pc_config_rejects_invalid_target_env(
    tmp_path: Path, bad_env: object
) -> None:
    config = _example_pc_config()
    config["targets"][2]["env"] = bad_env
    with pytest.raises(PcBenchError, match=r"targets\[2\]\.env"):
        load_pc_config(_write_pc_config(tmp_path, config))


def test_pc_target_env_rejects_non_string_keys(tmp_path: Path) -> None:
    raw_target = {
        "engine_id": "lwsmf",
        "display_name": "LWSMF (Godot C#)",
        "engine_version": "test",
        "executable_path": "C:/Games/LWSMF/Lwsmf.exe",
        "process_name": "Lwsmf.exe",
        "install_dir": "C:/Games/LWSMF",
        "env": {1: "C:/BenchSaves/lwsmf"},
    }
    with pytest.raises(PcBenchError, match="env"):
        _load_target(tmp_path, raw_target, 0)


def test_target_environment_merges_target_env_over_os_environ(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("IMB_PARENT_ONLY", "parent")
    monkeypatch.setenv("LWSMF_SAVE_DIR", "parent-save")
    target = PcTarget(
        engine_id="lwsmf",
        display_name="LWSMF (Godot C#)",
        engine_version="test",
        executable_path=tmp_path / "Lwsmf.exe",
        process_name="Lwsmf.exe",
        install_dir=tmp_path,
        package_path=None,
        launch_args=(),
        save_excludes=(),
        d2_reference_overrides={},
        env={"LWSMF_SAVE_DIR": "C:/BenchSaves/lwsmf", "IMB_EXTRA": "1"},
    )
    environment = target_environment(target)
    assert environment["IMB_PARENT_ONLY"] == "parent"
    assert environment["LWSMF_SAVE_DIR"] == "C:/BenchSaves/lwsmf"
    assert environment["IMB_EXTRA"] == "1"
    assert "PATH" in environment


def test_pc_d2_sub_pass_forwards_target_env_to_latency_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    import scripts.pc.run_pc_bench as run_pc_bench_module
    from scripts.pc.latency_capture import PcD2Settings

    captured: dict[str, object] = {}

    def fake_capture(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(
        run_pc_bench_module, "capture_d2_latency", fake_capture
    )
    target = SimpleNamespace(
        engine_id="lwsmf",
        executable_path=tmp_path / "Lwsmf.exe",
        launch_args=("--foo",),
        env={"LWSMF_SAVE_DIR": "C:/BenchSaves/lwsmf"},
    )
    workload = SimpleNamespace(workload_id="S1", launch_args=())
    config = SimpleNamespace(window_width=1024, window_height=576)
    settings = PcD2Settings(
        kind="cold_start_tti",
        reference_image=tmp_path / "lwsmf_title.png",
        record_seconds=20.0,
        roi=None,
        mse_threshold=100.0,
        ssim_threshold=0.98,
        consecutive_frames=3,
    )
    run_pc_bench_module._run_d2_sub_pass(
        config=config,  # type: ignore[arg-type]
        target=target,  # type: ignore[arg-type]
        workload=workload,  # type: ignore[arg-type]
        settings=settings,
        prepare_script=None,
        run_dir=tmp_path / "run",
    )
    assert captured["target_env"] == {
        "LWSMF_SAVE_DIR": "C:/BenchSaves/lwsmf"
    }
    assert captured["kind"] == "cold_start_tti"
    assert captured["target_command"] == [
        str(tmp_path / "Lwsmf.exe"),
        "--foo",
    ]


def test_pc_workload_hooks_are_required_only_for_prepared_workloads() -> None:
    config = load_pc_config(ROOT_DIR / "configs" / "pc_targets.example.json")
    assert _ensure_scripts_for_workload(config.workloads["S1"], None, None) == (
        None,
        None,
    )

    missing_prepare = replace(config.workloads["S2"], prepare_script=None)
    with pytest.raises(PreflightError, match="prepare_script"):
        _ensure_scripts_for_workload(missing_prepare, None, None)

    missing_loop = replace(config.workloads["S3b"], workload_script=None)
    with pytest.raises(PreflightError, match="workload_script"):
        _ensure_scripts_for_workload(missing_loop, None, None)


def test_preflight_requires_admin_and_presentmon(tmp_path: Path) -> None:
    presentmon = tmp_path / "PresentMon-2.6.1-x64.exe"
    executable = tmp_path / "Game.exe"
    presentmon.write_bytes(b"presentmon")
    executable.write_bytes(b"game")

    with pytest.raises(PreflightError, match="administrator"):
        check_runtime_preconditions(
            presentmon,
            executable,
            administrative=False,
            os_name="nt",
        )

    presentmon.unlink()
    with pytest.raises(PreflightError, match="PresentMon CLI not found"):
        check_runtime_preconditions(
            presentmon,
            executable,
            administrative=True,
            os_name="nt",
        )


def test_typeperf_vram_parser_filters_pids_and_trim_window(
    tmp_path: Path,
) -> None:
    path = tmp_path / "vram.csv"
    header = [
        "Timestamp",
        r"\GPU Process Memory(pid_100_Game)\Dedicated Usage",
        r"\GPU Process Memory(pid_200_Render)\Dedicated Usage",
        r"\GPU Process Memory(pid_999_Other)\Dedicated Usage",
    ]
    rows = [
        header,
        ["t1", MB_DIVISOR, 2 * MB_DIVISOR, 50 * MB_DIVISOR],
        ["t2", 2 * MB_DIVISOR, 3 * MB_DIVISOR, 50 * MB_DIVISOR],
        ["t3", 3 * MB_DIVISOR, 4 * MB_DIVISOR, 50 * MB_DIVISOR],
        ["t4", 90 * MB_DIVISOR, 90 * MB_DIVISOR, 50 * MB_DIVISOR],
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerows(rows)

    median_mb = parse_typeperf_vram_csv(
        path,
        observed_pids=[100, 200],
        trim_seconds=1.0,
        duration_seconds=4.0,
    )
    assert median_mb == pytest.approx(5.0)


def test_pc_engine_interleave_and_scenario_round_parsing() -> None:
    args = parse_args(
        [
            "--engines",
            "A,B",
            "--interleave",
            "--workload",
            "S1",
            "--rounds",
            "4",
            "--scenario-rounds",
            "S1=5,S2=5,S3a=3,S3b=3",
            "--target-fps",
            "120",
        ]
    )
    assert args.engine is None
    assert args.engines == ("A", "B")
    assert args.interleave is True
    assert args.cooldown_sec == pytest.approx(5.0)
    assert args.target_fps == pytest.approx(120.0)
    assert args.scenario_rounds == {
        "S1": 5,
        "S2": 5,
        "S3a": 3,
        "S3b": 3,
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
    assert resolve_round_count("S3a", 4, args.scenario_rounds) == 3
    assert resolve_round_count("S2", 4, {"S1": 5}) == 4

    legacy = parse_args(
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
    assert legacy.target_fps is None


def test_pc_engine_and_scenario_round_arguments_are_strict() -> None:
    assert parse_engine_list("A, B") == ("A", "B")
    assert parse_scenario_rounds(
        "S1=5, S2=5, S3a=3, S3b=3",
        allowed_workloads=PC_WORKLOADS,
    ) == {"S1": 5, "S2": 5, "S3a": 3, "S3b": 3}

    with pytest.raises(ValueError):
        parse_engine_list("A")
    with pytest.raises(ValueError):
        parse_engine_list("A,A")
    with pytest.raises(ValueError):
        parse_engine_list("A,")
    with pytest.raises(ValueError):
        parse_scenario_rounds("S1=0", allowed_workloads=PC_WORKLOADS)
    with pytest.raises(ValueError):
        parse_scenario_rounds("S4=3", allowed_workloads=PC_WORKLOADS)
    with pytest.raises(ValueError):
        parse_scenario_rounds("S1=5,S1=3", allowed_workloads=PC_WORKLOADS)
    with pytest.raises(ValueError):
        parse_scenario_rounds("S1=5,", allowed_workloads=PC_WORKLOADS)

    with pytest.raises(SystemExit):
        parse_args(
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
        parse_args(["--engines", "A", "--workload", "S1"])
    for bad_scenarios in ("S1=0", "S4=3", "S1=abc", "S1=5,", "S1=5=2"):
        with pytest.raises(SystemExit):
            parse_args(
                [
                    "--engine",
                    "A",
                    "--workload",
                    "S1",
                    "--scenario-rounds",
                    bad_scenarios,
                ]
            )
    for bad_target_fps in ("0", "-1", "nan", "inf", "abc"):
        with pytest.raises(SystemExit):
            parse_args(
                [
                    "--engine",
                    "A",
                    "--workload",
                    "S1",
                    "--target-fps",
                    bad_target_fps,
                ]
            )


def test_pc_main_interleaved_schedule_and_legacy_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import scripts.pc.run_pc_bench as runner

    calls: list[dict] = []
    sleeps: list[float] = []
    targets = {
        engine_id: SimpleNamespace(
            engine_id=engine_id,
            executable_path=tmp_path / f"{engine_id}.exe",
            package_path=None,
            install_dir=tmp_path / engine_id,
            save_excludes=(),
        )
        for engine_id in ("A", "B")
    }
    config = SimpleNamespace(
        targets=targets,
        workloads={"S1": SimpleNamespace(workload_id="S1")},
        presentmon_cli_path=tmp_path / "PresentMon.exe",
        presentmon_version_pin=None,
    )

    monkeypatch.setattr(runner, "load_pc_config", lambda _: config)
    monkeypatch.setattr(
        runner,
        "_ensure_scripts_for_workload",
        lambda *args, **kwargs: (None, None),
    )
    monkeypatch.setattr(
        runner, "check_runtime_preconditions", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        runner, "detect_presentmon_version", lambda *args: "2.6.1"
    )
    monkeypatch.setattr(
        runner,
        "probe_storage",
        lambda **kwargs: SimpleNamespace(summary_fields=lambda: {}),
    )
    monkeypatch.setattr(
        runner,
        "collect_pc_metadata",
        lambda *args: {"model": "test"},
    )
    monkeypatch.setattr(
        runner.time, "sleep", lambda seconds: sleeps.append(seconds)
    )

    def fake_run_single_round(**kwargs: object):
        calls.append(kwargs)
        return (
            tmp_path / "run",
            {"frame_pacing": {"sample_frames": 10, "avg_fps": 60.0}},
        )

    monkeypatch.setattr(runner, "_run_single_round", fake_run_single_round)
    common = [
        "--config",
        str(tmp_path / "pc_targets.json"),
        "--workload",
        "S1",
        "--output-root",
        str(tmp_path / "raw_data"),
    ]

    assert (
        runner.main(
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
                "0.25",
            ]
        )
        == 0
    )
    assert [
        (call["round_index"], call["target"].engine_id) for call in calls
    ] == [(1, "A"), (1, "B"), (2, "B"), (2, "A")]
    assert all(
        call["execution_order"] == "interleaved_abba" for call in calls
    )
    assert all(call["target_fps"] == 60.0 for call in calls)
    assert sleeps == [0.25, 0.25, 0.25]

    calls.clear()
    sleeps.clear()
    assert (
        runner.main(
            common
            + [
                "--engine",
                "A",
                "--rounds",
                "2",
                "--target-fps",
                "120",
            ]
        )
        == 0
    )
    assert [
        (call["round_index"], call["target"].engine_id) for call in calls
    ] == [(1, "A"), (2, "A")]
    assert all(call["execution_order"] is None for call in calls)
    assert all(call["target_fps"] == 120.0 for call in calls)
    assert sleeps == []

    config.target_fps = 90.0
    calls.clear()
    assert (
        runner.main(common + ["--engine", "A", "--rounds", "1"]) == 0
    )
    assert all(call["target_fps"] == 90.0 for call in calls)
    config.target_fps = None

    assert (
        runner.main(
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
        runner.main(
            [
                "--engines",
                "A,B",
                "--workload",
                "S1",
                "--cooldown-sec",
                "-1",
            ]
        )
        == 2
    )


def test_pc_main_returns_nonzero_when_presentmon_etw_gate_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from types import SimpleNamespace

    import scripts.pc.run_pc_bench as runner

    target = SimpleNamespace(
        engine_id="A",
        executable_path=tmp_path / "A.exe",
        package_path=None,
        install_dir=tmp_path / "A",
        save_excludes=(),
    )
    config = SimpleNamespace(
        targets={"A": target},
        workloads={"S1": SimpleNamespace(workload_id="S1")},
        presentmon_cli_path=tmp_path / "PresentMon.exe",
        presentmon_version_pin=None,
    )
    monkeypatch.setattr(runner, "load_pc_config", lambda _: config)
    monkeypatch.setattr(
        runner,
        "_ensure_scripts_for_workload",
        lambda *args, **kwargs: (None, None),
    )
    monkeypatch.setattr(
        runner, "check_runtime_preconditions", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        runner, "detect_presentmon_version", lambda *args: "2.6.1"
    )
    monkeypatch.setattr(
        runner,
        "probe_storage",
        lambda **kwargs: SimpleNamespace(summary_fields=lambda: {}),
    )
    monkeypatch.setattr(
        runner, "collect_pc_metadata", lambda *args: {"model": "test"}
    )

    def reject_round(**kwargs: object) -> object:
        raise PcBenchError(
            "PresentMon reported 9 lost ETW event(s) "
            "(presentmon_lost_etw_events=9), exceeding the configured limit 0"
        )

    monkeypatch.setattr(runner, "_run_single_round", reject_round)
    exit_code = runner.main(
        [
            "--engine",
            "A",
            "--workload",
            "S1",
            "--output-root",
            str(tmp_path / "raw"),
        ]
    )

    assert exit_code == 1
    stderr = capsys.readouterr().err
    assert "run_pc_bench failed:" in stderr
    assert "presentmon_lost_etw_events=9" in stderr


def test_pc_run_single_round_enforces_etw_gate_and_records_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from types import SimpleNamespace

    import scripts.pc.run_pc_bench as runner

    clock = [100.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        runner.time,
        "sleep",
        lambda seconds: clock.__setitem__(
            0, clock[0] + max(seconds, 0.001)
        ),
    )
    monkeypatch.setattr(
        runner, "_ensure_no_running_presentmon_sessions", lambda: None
    )
    monkeypatch.setattr(
        runner,
        "_position_target_window",
        lambda process, width=None, height=None: None,
    )
    monkeypatch.setattr(
        runner, "_terminate_process_tree", lambda process, grace: None
    )
    monkeypatch.setattr(
        runner, "_stop_presentmon_session", lambda session: None
    )

    def unexpected_analysis(**kwargs: object) -> None:
        raise AssertionError("ETW gate must run before PresentMon scoring")

    monkeypatch.setattr(
        runner, "_run_isolated_capture_analysis", unexpected_analysis
    )

    class _FakeProcess:
        def __init__(self) -> None:
            self.pid = 4321
            self.returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            self.returncode = 0
            return 0

        def terminate(self) -> None:
            return None

        def kill(self) -> None:
            return None

    warning_log = (
        b"\xff\xfe"
        + "warning: 9 ETW events were lost.\n".encode("utf-16-le")
    )

    def fake_popen(command: object, **kwargs: object) -> _FakeProcess:
        command_list = [str(part) for part in command]  # type: ignore[union-attr]
        if "PresentMon" in command_list[0]:
            output_index = command_list.index("--output_file") + 1
            Path(command_list[output_index]).write_text(
                "TimeInSeconds,msBetweenPresents\n0,16.666667\n",
                encoding="utf-8",
            )
            output = kwargs["stdout"]
            os.write(output.fileno(), warning_log)  # type: ignore[union-attr]
        return _FakeProcess()

    monkeypatch.setattr(runner.subprocess, "Popen", fake_popen)

    class _FakeSampler:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def prime(self) -> None:
            return None

        def sample(self, elapsed_seconds: float) -> SimpleNamespace:
            return SimpleNamespace(
                elapsed_seconds=elapsed_seconds,
                timestamp_utc="2026-12-22T00:00:00Z",
                pids=(4321,),
                private_working_set_mb=100.0,
                commit_size_mb=120.0,
                normalized_cpu_pct=2.0,
            )

    monkeypatch.setattr(runner, "ProcessTreeSampler", _FakeSampler)

    target = SimpleNamespace(
        engine_id="test_engine",
        display_name="Test",
        engine_version="1",
        executable_path=tmp_path / "Game.exe",
        process_name="Game.exe",
        install_dir=tmp_path,
        package_path=None,
        launch_args=(),
        save_excludes=(),
        d2_reference_overrides={},
        env={},
    )
    workload = SimpleNamespace(
        workload_id="S2",
        save_entry="none",
        sample_seconds=4.0,
        capture_seconds=10.0,
        launch_args=(),
        prepare_script=None,
        workload_script=None,
        d2=None,
    )
    config = SimpleNamespace(
        source_path=tmp_path / "pc_targets.json",
        digest="test-digest",
        presentmon_cli_path=tmp_path / "PresentMon.exe",
        presentmon_version_pin=None,
        presentmon_lost_etw_events_limit=0,
        window_width=1024,
        window_height=576,
        window_mode="windowed",
        targets={},
        workloads={},
        vram_counter_path=None,
    )
    storage = SimpleNamespace(
        summary_fields=lambda: {
            "package_mb": None,
            "installed_total_mb": None,
        },
        files_counted=0,
        skipped_symlinks=0,
        excluded_directories=(),
    )
    context = SimpleNamespace(
        presentmon_version="2.6.1",
        device={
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
        storage=storage,
    )
    output_root = tmp_path / "raw"

    with pytest.raises(
        PcBenchError,
        match=r"presentmon_lost_etw_events=9.*limit 0",
    ):
        runner._run_single_round(
            config=config,  # type: ignore[arg-type]
            target=target,  # type: ignore[arg-type]
            workload=workload,  # type: ignore[arg-type]
            round_index=1,
            output_root=output_root,
            cache_state="warm",
            prepare_override=None,
            workload_override=None,
            context=context,  # type: ignore[arg-type]
        )

    run_dirs = [path for path in output_root.iterdir() if path.is_dir()]
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]
    assert (run_dir / "presentmon.log").is_file()
    assert parse_presentmon_lost_etw_events(run_dir / "presentmon.log") == 9
    rejected_state = json.loads(
        (run_dir / "capture_state.json").read_text(encoding="utf-8")
    )
    assert rejected_state["state"] == "capture_rejected"
    assert rejected_state["capture_complete"] is True
    assert "presentmon_lost_etw_events=9" in rejected_state["failure"]
    assert not (run_dir / "run_meta.json").exists()
    assert not (run_dir / "summary_metrics.json").exists()

    def accepted_analysis(**kwargs: object) -> dict[str, object]:
        run_dir = kwargs["run_dir"]
        assert isinstance(run_dir, Path)
        (run_dir / "analysis_request.json").write_text(
            "{}", encoding="utf-8"
        )
        (run_dir / "analysis_result.json").write_text(
            "{}", encoding="utf-8"
        )
        (run_dir / "analysis_worker.log").write_text(
            "", encoding="utf-8"
        )
        request = kwargs["request"]
        assert isinstance(request, dict)
        return {
            "schema_version": 1,
            "run_id": request["run_id"],
            "frame_pacing": {
                "sample_frames": 600,
                "avg_fps": 60.0,
                "low_1pct_fps": 55.0,
                "p95_frame_ms": 17.0,
                "p99_frame_ms": 18.0,
                "max_frame_ms": 25.0,
                "jank_gt_16_67ms_pct": 1.0,
                "jank_gt_33_33ms_pct": 0.0,
            },
            "resources": {
                "ram_or_pss_median_mb": 100.0,
                "ram_or_pss_peak_mb": 110.0,
                "vram_median_mb": None,
                "cpu_avg_pct": 2.0,
            },
            "resource_diagnostics": {
                "process_sample_count": 1,
                "private_working_set_peak_mb": 110.0,
                "commit_size_median_mb": 120.0,
                "commit_size_peak_mb": 120.0,
            },
            "presentmon_diagnostics": {
                "interval_column": "msBetweenPresents",
                "time_column": "TimeInSeconds",
                "trimmed_rows": 0,
                "dropped_rows_removed": 0,
            },
            "vram_source": "disabled_no_counter_configured",
        }

    monkeypatch.setattr(
        runner,
        "_run_isolated_capture_analysis",
        accepted_analysis,
    )
    config.presentmon_lost_etw_events_limit = 9
    clock[0] = 100.0
    success_root = tmp_path / "raw_success"
    accepted_run_dir, _ = runner._run_single_round(
        config=config,  # type: ignore[arg-type]
        target=target,  # type: ignore[arg-type]
        workload=workload,  # type: ignore[arg-type]
        round_index=1,
        output_root=success_root,
        cache_state="warm",
        prepare_override=None,
        workload_override=None,
        context=context,  # type: ignore[arg-type]
        run_profile="fast",
    )
    meta = json.loads(
        (accepted_run_dir / "run_meta.json").read_text(encoding="utf-8")
    )
    assert meta["presentmon_lost_etw_events"] == 9
    assert meta["collection"]["run_profile"] == "fast"
    assert (accepted_run_dir / "summary_metrics.json").is_file()


def test_pc_profile_round_resolution_priority_and_cli_validation() -> None:
    import scripts.pc.run_pc_bench as runner

    default_args = parse_args(["--engine", "A", "--workload", "S1"])
    assert default_args.rounds is None
    assert default_args.profile is None
    assert runner.resolve_round_count("S1", None, None) == 3

    for profile, expected in runner.RUN_PROFILE_ROUNDS.items():
        for workload_id, rounds in expected.items():
            assert (
                runner.resolve_round_count(
                    workload_id,
                    None,
                    None,
                    run_profile=profile,
                )
                == rounds
            )

    assert (
        runner.resolve_round_count(
            "S1",
            2,
            None,
            run_profile="release",
        )
        == 2
    )
    assert (
        runner.resolve_round_count(
            "S1",
            2,
            {"S1": 4},
            run_profile="release",
        )
        == 4
    )

    invalid_suffixes = (
        ["--rounds", "0"],
        ["--max-consecutive-failures", "0"],
        ["--max-focus-loss-retries", "-1"],
        ["--focus-loss-min-fps-ratio", "1.5"],
        ["--focus-loss-min-fps-ratio", "nan"],
    )
    for suffix in invalid_suffixes:
        assert (
            runner.main(
                [
                    "--engine",
                    "A",
                    "--workload",
                    "S1",
                    *suffix,
                ]
            )
            == 2
        )


def _install_pc_main_mocks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    single_round,
    *,
    metadata_allowed: bool = True,
):
    from types import SimpleNamespace

    import scripts.pc.run_pc_bench as runner

    events = {
        "etw": 0,
        "processes": 0,
        "fps": 0,
        "metadata": 0,
    }
    target = SimpleNamespace(
        engine_id="A",
        process_name="Game.exe",
        executable_path=tmp_path / "Game.exe",
        package_path=None,
        install_dir=tmp_path,
        save_excludes=(),
    )
    workloads = {
        workload_id: SimpleNamespace(workload_id=workload_id)
        for workload_id in PC_WORKLOADS
    }
    config = SimpleNamespace(
        targets={"A": target},
        workloads=workloads,
        presentmon_cli_path=tmp_path / "PresentMon.exe",
        presentmon_version_pin=None,
        target_fps=None,
    )

    monkeypatch.setattr(runner, "load_pc_config", lambda _: config)
    monkeypatch.setattr(
        runner,
        "_ensure_scripts_for_workload",
        lambda *args, **kwargs: (None, None),
    )
    monkeypatch.setattr(
        runner,
        "check_runtime_preconditions",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        runner,
        "detect_presentmon_version",
        lambda *args: "2.6.1",
    )
    monkeypatch.setattr(
        runner,
        "_ensure_no_running_presentmon_sessions",
        lambda: events.__setitem__("etw", events["etw"] + 1),
    )
    monkeypatch.setattr(
        runner,
        "find_running_target_processes",
        lambda names: (
            events.__setitem__("processes", events["processes"] + 1)
            or []
        ),
    )
    monkeypatch.setattr(
        runner,
        "check_batch_target_fps_consistency",
        lambda *args, **kwargs: events.__setitem__(
            "fps",
            events["fps"] + 1,
        ),
    )
    if metadata_allowed:
        def fake_probe_storage(**kwargs: object):
            events["metadata"] += 1
            return SimpleNamespace(summary_fields=lambda: {})

        def fake_collect_metadata(*args: object) -> dict[str, object]:
            events["metadata"] += 1
            return {"model": "test"}

        monkeypatch.setattr(runner, "probe_storage", fake_probe_storage)
        monkeypatch.setattr(
            runner,
            "collect_pc_metadata",
            fake_collect_metadata,
        )
    else:
        monkeypatch.setattr(
            runner,
            "probe_storage",
            lambda **kwargs: (_ for _ in ()).throw(
                AssertionError("probe_storage must not run preflight-only")
            ),
        )
        monkeypatch.setattr(
            runner,
            "collect_pc_metadata",
            lambda *args: (_ for _ in ()).throw(
                AssertionError("metadata must not run preflight-only")
            ),
        )
    monkeypatch.setattr(runner, "_run_single_round", single_round)
    common = [
        "--config",
        str(tmp_path / "pc_targets.json"),
        "--engine",
        "A",
        "--output-root",
        str(tmp_path / "raw"),
    ]
    return runner, events, common


def test_pc_preflight_only_prints_structured_result_without_launching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def forbidden_round(**kwargs: object):
        raise AssertionError("preflight-only must not run a capture")

    runner, events, common = _install_pc_main_mocks(
        monkeypatch,
        tmp_path,
        forbidden_round,
        metadata_allowed=False,
    )
    assert (
        runner.main(
            common
            + [
                "--workload",
                "S2",
                "--profile",
                "fast",
                "--preflight-only",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "PREFLIGHT_OK" in output
    assert "profile=fast" in output
    assert "rounds=3" in output
    assert "target_fps=60" in output
    assert "presentmon_version=2.6.1" in output
    assert events == {
        "etw": 1,
        "processes": 1,
        "fps": 1,
        "metadata": 0,
    }
    assert not (tmp_path / "raw").exists()


def test_pc_preflight_blocks_stale_presentmon_before_first_round(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def forbidden_round(**kwargs: object):
        calls.append(kwargs)
        raise AssertionError("residual ETW session must block the batch")

    runner, _events, common = _install_pc_main_mocks(
        monkeypatch,
        tmp_path,
        forbidden_round,
    )

    def stale_session() -> None:
        raise runner.PreflightError("stale PresentMon ETW session")

    monkeypatch.setattr(
        runner,
        "_ensure_no_running_presentmon_sessions",
        stale_session,
    )
    assert runner.main(common + ["--workload", "S1", "--rounds", "1"]) == 1
    assert calls == []


def test_find_running_target_processes_is_case_insensitive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import scripts.pc.run_pc_bench as runner

    processes = [
        SimpleNamespace(info={"pid": 42, "name": "Game.EXE"}),
        SimpleNamespace(info={"pid": 43, "name": "Other.exe"}),
    ]
    monkeypatch.setattr(
        runner.psutil,
        "process_iter",
        lambda attrs: iter(processes),
    )
    with pytest.raises(
        runner.PreflightError,
        match=r"PID 42 \(Game\.EXE\)",
    ):
        runner.find_running_target_processes(("game.exe",))


def test_check_batch_target_fps_consistency_blocks_conflicts_and_ignores_quarantine(
    tmp_path: Path,
) -> None:
    import scripts.pc.run_pc_bench as runner

    output_root = tmp_path / "batch"
    runner.check_batch_target_fps_consistency(
        output_root,
        target_fps=60.0,
    )
    run60 = output_root / "run60"
    run60.mkdir(parents=True)
    (run60 / "run_meta.json").write_text(
        json.dumps(
            {
                "run_id": "run60",
                "platform_group": "pc",
                "engine_id": "A",
                "collection": {"presentmon_target_fps": 60.0},
            }
        ),
        encoding="utf-8",
    )
    runner.check_batch_target_fps_consistency(
        output_root,
        target_fps=60.0,
    )
    with pytest.raises(runner.PreflightError, match="run60"):
        runner.check_batch_target_fps_consistency(
            output_root,
            target_fps=120.0,
        )

    quarantined = output_root / "_quarantine" / "run120"
    quarantined.mkdir(parents=True)
    (quarantined / "run_meta.json").write_text(
        json.dumps(
            {
                "run_id": "run120",
                "platform_group": "pc",
                "engine_id": "A",
                "collection": {"presentmon_target_fps": 120.0},
            }
        ),
        encoding="utf-8",
    )
    runner.check_batch_target_fps_consistency(
        output_root,
        target_fps=60.0,
    )


def test_steady_state_focus_loss_threshold_and_nonsteady_bypass() -> None:
    import scripts.pc.run_pc_bench as runner

    rejected, expected = runner.check_steady_state_focus_loss(
        "S3b",
        10.0,
        120.0,
        0.80,
    )
    assert rejected is True
    assert expected == pytest.approx(96.0)
    assert runner.check_steady_state_focus_loss(
        "S1",
        10.0,
        120.0,
        0.80,
    )[0] is False
    assert runner.check_steady_state_focus_loss(
        "S3b",
        10.0,
        120.0,
        0.0,
    )[0] is False


def test_focus_loss_rejection_quarantines_run_without_scorable_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import scripts.pc.run_pc_bench as runner

    output_root = tmp_path / "raw"

    def fake_inner(**kwargs: object):
        run_dir = kwargs["output_root"] / "bad_run"
        run_dir.mkdir(parents=True)
        checkpoint = {
            "schema_version": 1,
            "run_id": "bad_run",
            "state": "capture_complete",
        }
        runner._write_json_atomic(
            run_dir / "capture_state.json",
            checkpoint,
        )
        runner._reject_steady_state_if_focus_loss(
            run_dir=run_dir,
            output_root=kwargs["output_root"],
            capture_checkpoint=checkpoint,
            workload_id="S3b",
            presentmon_metrics={"avg_fps": 10.0},
            target_fps=120.0,
            min_fps_ratio=0.80,
        )

    monkeypatch.setattr(runner, "_run_single_round_inner", fake_inner)
    with pytest.raises(
        runner.FocusLossError,
        match=r"avg_fps=10\.000.*quarantined to",
    ):
        runner._run_single_round(
            config=SimpleNamespace(),
            target=SimpleNamespace(),
            workload=SimpleNamespace(workload_id="S3b"),
            round_index=1,
            output_root=output_root,
            cache_state="warm",
            prepare_override=None,
            workload_override=None,
            context=SimpleNamespace(),
            target_fps=120.0,
            focus_loss_min_fps_ratio=0.80,
        )

    quarantined = output_root / "_quarantine" / "bad_run"
    assert not (output_root / "bad_run").exists()
    assert quarantined.is_dir()
    state = json.loads(
        (quarantined / "capture_state.json").read_text(encoding="utf-8")
    )
    assert state["state"] == "capture_rejected"
    assert state["rejection_reason"] == "focus_loss_or_low_fps"
    assert state["observed_avg_fps"] == pytest.approx(10.0)
    assert state["target_fps"] == pytest.approx(120.0)
    assert state["expected_min_fps"] == pytest.approx(96.0)
    assert not (quarantined / "run_meta.json").exists()
    assert not (quarantined / "summary_metrics.json").exists()


def test_pc_main_retries_focus_loss_same_round_and_reports_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def single_round(**kwargs: object):
        calls.append(int(kwargs["round_index"]))
        output_root = kwargs["output_root"]
        if len(calls) == 1:
            quarantined = output_root / "_quarantine" / "bad_run"
            quarantined.mkdir(parents=True)
            (quarantined / "capture_state.json").write_text(
                json.dumps({"state": "capture_rejected"}),
                encoding="utf-8",
            )
            raise FocusLossError(
                "avg_fps=10 expected_min_fps=96",
                run_dir=quarantined,
                output_root=output_root,
            )
        valid_run = output_root / "valid_run"
        valid_run.mkdir(parents=True)
        return (
            valid_run,
            {"frame_pacing": {"sample_frames": 10, "avg_fps": 60.0}},
        )

    runner, _events, common = _install_pc_main_mocks(
        monkeypatch,
        tmp_path,
        single_round,
    )
    assert (
        runner.main(
            common
            + [
                "--workload",
                "S3b",
                "--rounds",
                "1",
                "--max-focus-loss-retries",
                "1",
                "--cooldown-sec",
                "0",
            ]
        )
        == 0
    )
    output_root = tmp_path / "raw"
    assert calls == [1, 1]
    assert (output_root / "valid_run").is_dir()
    assert len(list((output_root / "_quarantine").iterdir())) == 1


def test_pc_main_stops_after_consecutive_runtime_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[int] = []

    def failing_round(**kwargs: object):
        calls.append(int(kwargs["round_index"]))
        raise PcBenchError("capture gate failed")

    runner, _events, common = _install_pc_main_mocks(
        monkeypatch,
        tmp_path,
        failing_round,
    )
    assert (
        runner.main(
            common
            + [
                "--workload",
                "S1",
                "--rounds",
                "4",
                "--max-consecutive-failures",
                "2",
            ]
        )
        == 1
    )
    stderr = capsys.readouterr().err
    assert calls == [1, 2]
    assert "early stop" in stderr
    assert "remaining=2" in stderr


def test_pc_main_success_resets_failure_counter_but_batch_still_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    outcomes = iter((False, True, False, True))
    calls: list[int] = []

    def alternating_round(**kwargs: object):
        calls.append(int(kwargs["round_index"]))
        if not next(outcomes):
            raise PcBenchError("transient capture failure")
        return (
            tmp_path / "ok",
            {"frame_pacing": {"sample_frames": 10, "avg_fps": 60.0}},
        )

    runner, _events, common = _install_pc_main_mocks(
        monkeypatch,
        tmp_path,
        alternating_round,
    )
    assert (
        runner.main(
            common
            + [
                "--workload",
                "S1",
                "--rounds",
                "4",
                "--max-consecutive-failures",
                "2",
            ]
        )
        == 1
    )
    stderr = capsys.readouterr().err
    assert calls == [1, 2, 3, 4]
    assert "early stop" not in stderr
    assert "batch completed with failures" in stderr


def test_pc_s1_samples_only_30s_after_tti_in_the_same_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from types import SimpleNamespace

    import scripts.pc.run_pc_bench as runner
    from scripts.pc.latency_capture import D2Detection

    clock = [10.0]
    qpc_frequency_hz = 10_000_000
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        runner.time,
        "sleep",
        lambda seconds: clock.__setitem__(
            0, clock[0] + max(seconds, 0.001)
        ),
    )
    monkeypatch.setattr(
        runner, "_ensure_no_running_presentmon_sessions", lambda: None
    )
    monkeypatch.setattr(
        runner, "_terminate_process_tree", lambda process, grace: None
    )
    monkeypatch.setattr(
        runner, "_stop_presentmon_session", lambda session: None
    )

    def write_capture_csv(path: Path) -> None:
        frame_budget_ms = 1000.0 / 60.0
        elapsed_ms = 0.0
        rows: list[tuple[float, int, float]] = []
        inserted_startup = False
        inserted_overrun = False
        while elapsed_ms <= 46_000.0:
            interval_ms = frame_budget_ms
            if not inserted_startup and elapsed_ms >= 2_500.0:
                interval_ms = 200.0
                inserted_startup = True
            if not inserted_overrun and elapsed_ms >= 20_000.0:
                interval_ms = 2.0 * frame_budget_ms
                inserted_overrun = True
            qpc_ticks = round(
                (clock[0] + elapsed_ms / 1000.0)
                * qpc_frequency_hz
            )
            rows.append(
                (elapsed_ms / 1000.0, qpc_ticks, interval_ms)
            )
            elapsed_ms += interval_ms
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                ["TimeInSeconds", "QPCTime", "msBetweenPresents"]
            )
            for elapsed_seconds, qpc_ticks, interval_ms in rows:
                writer.writerow(
                    [
                        f"{elapsed_seconds:.9f}",
                        qpc_ticks,
                        f"{interval_ms:.9f}",
                    ]
                )

    class _FakeProcess:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            self.returncode = 0
            return 0

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

    target_process = _FakeProcess(5000)
    popen_commands: list[list[str]] = []
    real_popen = runner.subprocess.Popen

    def fake_popen(command: object, **kwargs: object) -> _FakeProcess:
        command_list = [str(part) for part in command]  # type: ignore[union-attr]
        if (
            "-m" in command_list
            and "scripts.pc.run_pc_bench" in command_list
        ):
            return real_popen(command, **kwargs)
        popen_commands.append(command_list)
        if "PresentMon" in command_list[0]:
            output_path = Path(
                command_list[command_list.index("--output_file") + 1]
            )
            write_capture_csv(output_path)
            output = kwargs["stdout"]
            os.write(output.fileno(), b"info: capture complete\n")  # type: ignore[union-attr]
            return _FakeProcess(6000)
        raise AssertionError("S1 launched a second target process")

    monkeypatch.setattr(runner.subprocess, "Popen", fake_popen)

    session_calls = 0

    class _FakeSession:
        def __init__(self) -> None:
            nonlocal session_calls
            session_calls += 1
            self.process = target_process
            self.launch_monotonic_ns = round(clock[0] * 1_000_000_000)
            self.qpc_frequency_hz = qpc_frequency_hz
            self.detection = D2Detection(
                frame_index=120,
                monotonic_ns=13_900_000_000,
                mse=0.0,
                ssim=1.0,
                qpc_ticks=139_000_000,
                confirmation_monotonic_ns=14_000_000_000,
                confirmation_qpc_ticks=140_000_000,
                qpc_frequency_hz=qpc_frequency_hz,
            )

        def __enter__(self) -> "_FakeSession":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def check_detection(self) -> D2Detection | None:
            return self.detection if clock[0] >= 14.0 else None

        def finish_detection(self) -> SimpleNamespace:
            return SimpleNamespace(
                kind="cold_start_tti",
                latency_ms=2_900.0,
                diagnostics=lambda: {
                    "kind": "cold_start_tti",
                    "latency_ms": 2_900.0,
                },
            )

        def now_qpc_ticks(self) -> int:
            return round(clock[0] * qpc_frequency_hz)

    monkeypatch.setattr(
        runner,
        "start_cold_start_tti_capture",
        lambda **kwargs: _FakeSession(),
    )

    class _FakeSampler:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def prime(self) -> None:
            return None

        def sample(self, elapsed_seconds: float) -> SimpleNamespace:
            startup = elapsed_seconds <= 3.0
            return SimpleNamespace(
                elapsed_seconds=elapsed_seconds,
                timestamp_utc="2026-12-22T00:00:00Z",
                pids=(5000,),
                private_working_set_mb=700.0 if startup else 500.0,
                commit_size_mb=720.0 if startup else 520.0,
                normalized_cpu_pct=2.0,
            )

    monkeypatch.setattr(runner, "ProcessTreeSampler", _FakeSampler)

    reference = SimpleNamespace(
        reference_image=tmp_path / "reference.png",
        roi=None,
        mse_threshold=100.0,
        ssim_threshold=0.98,
    )
    target = SimpleNamespace(
        engine_id="test_engine",
        display_name="Test",
        engine_version="1",
        executable_path=tmp_path / "Game.exe",
        process_name="Game.exe",
        install_dir=tmp_path,
        package_path=None,
        launch_args=(),
        save_excludes=(),
        d2_reference_overrides={"S1": reference},
        env={},
    )
    workload = SimpleNamespace(
        workload_id="S1",
        save_entry="none",
        sample_seconds=30.0,
        capture_seconds=36.0,
        launch_args=(),
        prepare_script=None,
        workload_script=None,
        d2=SimpleNamespace(
            kind="cold_start_tti",
            record_seconds=20.0,
            consecutive_frames=3,
        ),
    )
    config = SimpleNamespace(
        source_path=tmp_path / "pc_targets.json",
        digest="test-digest",
        presentmon_cli_path=tmp_path / "PresentMon.exe",
        presentmon_version_pin=None,
        presentmon_lost_etw_events_limit=0,
        window_width=1024,
        window_height=576,
        window_mode="windowed",
        targets={},
        workloads={},
        vram_counter_path=None,
    )
    storage = SimpleNamespace(
        summary_fields=lambda: {
            "package_mb": None,
            "installed_total_mb": None,
        },
        files_counted=0,
        skipped_symlinks=0,
        excluded_directories=(),
    )
    context = SimpleNamespace(
        presentmon_version="2.6.1",
        device={
            "model": "Benchmark Desktop",
            "soc_or_cpu": "Example CPU",
            "gpu": "Example GPU",
            "ram_gb": 16,
            "os_version": "Windows 11 x64",
            "webview_version": None,
            "display_resolution": "1024x576",
            "refresh_rate_hz": 240,
            "brightness_pct": 100,
        },
        storage=storage,
    )

    success_root = tmp_path / "raw_success"
    run_dir, summary = runner._run_single_round(
        config=config,  # type: ignore[arg-type]
        target=target,  # type: ignore[arg-type]
        workload=workload,  # type: ignore[arg-type]
        round_index=1,
        output_root=success_root,
        cache_state="cold",
        prepare_override=None,
        workload_override=None,
        context=context,  # type: ignore[arg-type]
        target_fps=60.0,
    )

    analysis_request = json.loads(
        (run_dir / "analysis_request.json").read_text(encoding="utf-8")
    )
    assert analysis_request["presentmon"]["trim_seconds"] == 0.0
    assert (
        analysis_request["presentmon"]["sample_start_qpc_ticks"]
        == 140_000_000
    )
    assert (
        analysis_request["presentmon"]["sample_end_qpc_ticks"]
        == 440_000_000
    )
    assert (
        analysis_request["presentmon"]["qpc_frequency_hz"]
        == qpc_frequency_hz
    )
    assert analysis_request["process_samples"][
        "sample_start_elapsed"
    ] == pytest.approx(3.0)
    assert analysis_request["process_samples"][
        "sample_end_elapsed"
    ] == pytest.approx(33.0)
    assert analysis_request["vram"]["trim_seconds"] == 0.0
    assert analysis_request["vram"]["duration_seconds"] == 30.0

    assert session_calls == 1
    assert len(popen_commands) == 1
    assert "--qpc_time" in popen_commands[0]
    assert summary["resources"]["ram_or_pss_median_mb"] == pytest.approx(
        500.0
    )
    assert summary["resources"]["ram_or_pss_peak_mb"] == pytest.approx(
        500.0
    )
    pacing = summary["frame_pacing"]
    assert pacing["max_frame_ms"] == pytest.approx(2.0 * 1000.0 / 60.0)
    assert pacing["jank_gt_1_5x_budget_pct"] == pytest.approx(
        100.0 / pacing["sample_frames"]
    )
    assert pacing["max_frame_ms"] < 100.0

    meta = json.loads((run_dir / "run_meta.json").read_text(encoding="utf-8"))
    collection = meta["collection"]
    assert collection["tti_timestamp"]["monotonic_ns"] == 13_900_000_000
    assert (
        collection["sample_start_timestamp"]["monotonic_ns"]
        == 14_000_000_000
    )
    assert collection["sample_end_timestamp"]["monotonic_ns"] == (
        44_000_000_000
    )
    assert collection["steady_state_seconds"] == pytest.approx(30.0)
    assert collection["presentmon_window_mode"] == "qpc"
    assert collection["presentmon_trim_seconds"] == 0.0
    assert collection["presentmon_qpc_time_column"] == "QPCTime"
    assert (
        collection["presentmon_sample_start_qpc_ticks"] == 140_000_000
    )
    assert collection["presentmon_sample_end_qpc_ticks"] == 440_000_000
    assert collection["presentmon_qpc_frequency_hz"] == qpc_frequency_hz
    capture_state = json.loads(
        (run_dir / "capture_state.json").read_text(encoding="utf-8")
    )
    assert capture_state["steady_state_window"] == {
        key: collection[key]
        for key in (
            "tti_timestamp",
            "sample_start_timestamp",
            "sample_end_timestamp",
            "steady_state_seconds",
            "requested_steady_state_seconds",
            "steady_state_start_rule",
        )
    }

    with (run_dir / "process_samples.csv").open(
        encoding="utf-8", newline=""
    ) as handle:
        process_rows = list(csv.DictReader(handle))
    memory_values = [
        float(row["private_working_set_mb"]) for row in process_rows
    ]
    assert any(value == pytest.approx(700.0) for value in memory_values)
    assert any(value == pytest.approx(500.0) for value in memory_values)


def test_runtime_version_manifest_does_not_spawn_a_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.pc.run_pc_bench as runner

    def unexpected_spawn(*args: object, **kwargs: object) -> None:
        raise AssertionError("runtime manifest must not spawn a process")

    monkeypatch.setattr(runner.subprocess, "Popen", unexpected_spawn)
    monkeypatch.setattr(runner.subprocess, "run", unexpected_spawn)

    manifest = runner._runtime_version_manifest()

    assert manifest["python_version"]
    assert manifest["platform"]["os_name"] == runner.os.name
    if runner.os.name == "nt":
        assert manifest["platform"]["windows_version"]["build"] > 0


def test_capture_analysis_worker_preserves_raw_data_and_audit_state(
    tmp_path: Path,
) -> None:
    import scripts.pc.run_pc_bench as runner

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    frame_budget_ms = 1000.0 / 60.0
    with (run_dir / "presentmon.csv").open(
        "w", encoding="utf-8", newline=""
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(["TimeInSeconds", "msBetweenPresents"])
        for index in range(600):
            writer.writerow(
                [f"{index * frame_budget_ms / 1000.0:.9f}", frame_budget_ms]
            )
    with (run_dir / "process_samples.csv").open(
        "w", encoding="utf-8", newline=""
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "elapsed_seconds",
                "timestamp_utc",
                "pids",
                "private_working_set_mb",
                "commit_size_mb",
                "normalized_cpu_pct",
            ]
        )
        for second in range(11):
            memory_mb = 100.0 if 3 <= second <= 7 else 900.0
            writer.writerow(
                [
                    f"{float(second):.3f}",
                    "2026-12-22T00:00:00Z",
                    "4321",
                    memory_mb,
                    memory_mb + 20.0,
                    2.0,
                ]
            )
    (run_dir / "presentmon.log").write_text(
        "info: capture complete\n", encoding="utf-8"
    )
    checkpoint = runner._write_capture_checkpoint(
        run_dir=run_dir,
        run_id="run",
        timestamp_utc="2026-12-22T00:00:00Z",
        engine_id="test_engine",
        workload_id="S2",
        round_index=1,
        cache_state="warm",
        config_sha256="test-digest",
        target_fps=60.0,
        sample_seconds=4.0,
        capture_seconds=10.0,
    )
    request = {
        "schema_version": 1,
        "run_id": "run",
        "workload_id": "S2",
        "sample_seconds": 4.0,
        "capture_seconds": 10.0,
        "target_fps": 60.0,
        "presentmon": {
            "file": "presentmon.csv",
            "trim_seconds": 3.0,
        },
        "process_samples": {"file": "process_samples.csv"},
        "vram": {
            "enabled": False,
            "file": None,
            "trim_seconds": 3.0,
            "duration_seconds": 10.0,
        },
    }

    result = runner._run_isolated_capture_analysis(
        run_dir=run_dir,
        request=request,
        checkpoint=checkpoint,
    )

    assert result["run_id"] == "run"
    assert result["frame_pacing"]["avg_fps"] == pytest.approx(
        60.0, rel=1e-5
    )
    assert result["resources"]["ram_or_pss_median_mb"] == pytest.approx(
        100.0
    )
    assert result["resources"]["ram_or_pss_peak_mb"] == pytest.approx(
        100.0
    )
    state = json.loads(
        (run_dir / "capture_state.json").read_text(encoding="utf-8")
    )
    assert state["state"] == "analysis_complete"
    assert state["capture_complete"] is True
    assert state["analysis_result"]["sha256"]
    assert (run_dir / "analysis_request.json").is_file()
    assert (run_dir / "analysis_result.json").is_file()
    assert (run_dir / "analysis_worker.log").is_file()


def test_capture_analysis_worker_access_violation_keeps_completed_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.pc.run_pc_bench as runner

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    raw_payloads = {
        "presentmon.csv": "TimeInSeconds,msBetweenPresents\n0,16.7\n",
        "process_samples.csv": (
            "elapsed_seconds,timestamp_utc,pids,private_working_set_mb,"
            "commit_size_mb,normalized_cpu_pct\n"
            "3.000,2026-12-22T00:00:00Z,4321,100,120,2\n"
        ),
        "presentmon.log": "info: capture complete\n",
    }
    for name, content in raw_payloads.items():
        (run_dir / name).write_text(content, encoding="utf-8")
    checkpoint = runner._write_capture_checkpoint(
        run_dir=run_dir,
        run_id="run",
        timestamp_utc="2026-12-22T00:00:00Z",
        engine_id="test_engine",
        workload_id="S2",
        round_index=1,
        cache_state="warm",
        config_sha256="test-digest",
        target_fps=60.0,
        sample_seconds=60.0,
        capture_seconds=66.0,
    )

    def crash_worker(
        request_path: Path, result_path: Path, log_path: Path
    ) -> int:
        log_path.write_text(
            "Windows fatal exception: access violation\n",
            encoding="utf-8",
        )
        return -1073741819

    monkeypatch.setattr(
        runner, "_invoke_capture_analysis_worker", crash_worker
    )

    with pytest.raises(PcBenchError, match="STATUS_ACCESS_VIOLATION"):
        runner._run_isolated_capture_analysis(
            run_dir=run_dir,
            request={
                "schema_version": 1,
                "run_id": "run",
            },
            checkpoint=checkpoint,
        )

    for name, content in raw_payloads.items():
        assert (run_dir / name).read_text(encoding="utf-8") == content
    state = json.loads(
        (run_dir / "capture_state.json").read_text(encoding="utf-8")
    )
    assert state["state"] == "analysis_failed"
    assert state["capture_complete"] is True
    assert state["analysis_worker_returncode"] == -1073741819
    assert "STATUS_ACCESS_VIOLATION" in state["failure"]
    assert state["raw_files"]["presentmon.csv"]["sha256"]
    assert (run_dir / "analysis_request.json").is_file()
    assert (run_dir / "analysis_worker.log").is_file()
    assert not (run_dir / "analysis_result.json").exists()
    assert not (run_dir / "run_meta.json").exists()
    assert not (run_dir / "summary_metrics.json").exists()


def test_presentmon_flush_buffer_is_configured() -> None:
    assert PRESENTMON_FLUSH_BUFFER_SECONDS == 0.5


def test_ensure_presentmon_csv_ready_accepts_header_and_row(
    tmp_path: Path,
) -> None:
    csv_path = tmp_path / "presentmon.csv"
    log_path = tmp_path / "presentmon.log"
    csv_path.write_text(
        "Application,ProcessID\nGame.exe,123\n", encoding="utf-8"
    )
    log_path.write_text("Started recording.\n", encoding="utf-8")
    _ensure_presentmon_csv_ready(csv_path, log_path)


def test_ensure_presentmon_csv_ready_reports_log_tail_when_missing(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "presentmon.log"
    log_path.write_text(
        "Started recording.\nStopped recording.\n", encoding="utf-8"
    )
    with pytest.raises(PcBenchError, match="presentmon.csv was not written") as exc:
        _ensure_presentmon_csv_ready(tmp_path / "presentmon.csv", log_path)
    assert "Stopped recording" in str(exc.value)


def test_ensure_presentmon_csv_ready_rejects_header_only(
    tmp_path: Path,
) -> None:
    csv_path = tmp_path / "presentmon.csv"
    log_path = tmp_path / "presentmon.log"
    csv_path.write_text("Application,ProcessID\n", encoding="utf-8")
    log_path.write_text("torn down early\n", encoding="utf-8")
    with pytest.raises(PcBenchError, match="no data rows") as exc:
        _ensure_presentmon_csv_ready(csv_path, log_path)
    assert "torn down early" in str(exc.value)



def test_pc_position_target_window_resizes_verifies_and_topmost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import scripts.pc.run_pc_bench as runner

    events: list[tuple] = []
    monkeypatch.setattr(
        runner, "find_main_window", lambda pid, timeout_seconds=60.0: 99
    )
    monkeypatch.setattr(
        runner,
        "resize_window_client_to",
        lambda h, w, hh: events.append(("resize", h, w, hh)),
    )
    monkeypatch.setattr(
        runner,
        "client_rect_on_screen",
        lambda h: SimpleNamespace(width=1024, height=576),
    )
    monkeypatch.setattr(
        runner,
        "move_window_client_to",
        lambda h, x, y: events.append(("move", h, x, y)),
    )
    monkeypatch.setattr(
        runner, "make_window_topmost", lambda h: events.append(("topmost", h))
    )

    runner._position_target_window(SimpleNamespace(pid=7), 1024, 576)
    assert events == [
        ("resize", 99, 1024, 576),
        ("move", 99, 0, 0),
        ("topmost", 99),
    ]


def test_pc_position_target_window_rejects_mismatch_after_resize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import scripts.pc.run_pc_bench as runner

    events: list[tuple] = []
    monkeypatch.setattr(
        runner, "find_main_window", lambda pid, timeout_seconds=60.0: 99
    )
    monkeypatch.setattr(
        runner,
        "resize_window_client_to",
        lambda h, w, hh: events.append(("resize", h, w, hh)),
    )
    monkeypatch.setattr(
        runner,
        "client_rect_on_screen",
        lambda h: SimpleNamespace(width=1280, height=720),
    )
    monkeypatch.setattr(
        runner,
        "move_window_client_to",
        lambda h, x, y: events.append(("move", h, x, y)),
    )

    with pytest.raises(PcBenchError, match="after resize"):
        runner._position_target_window(SimpleNamespace(pid=7), 1024, 576)
    assert events == [("resize", 99, 1024, 576)]


def test_pc_park_cursor_lands_outside_client_bottom_right(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.pc import calibrate_pc_references, latency_capture
    from scripts.pc.window_capture import WindowRect

    for module, fn in (
        (latency_capture, latency_capture._park_cursor_outside),
        (calibrate_pc_references, calibrate_pc_references._park_cursor),
    ):
        placed: list[tuple[int, int]] = []

        class _Call:
            def __init__(self, callback) -> None:
                self.callback = callback

            def __call__(self, *args):
                return self.callback(*args)

        fake_u32 = type("U32", (), {})()
        fake_u32.GetSystemMetrics = _Call(
            lambda index: 2560 if index == 0 else 1600
        )
        fake_u32.SetCursorPos = _Call(
            lambda x, y: placed.append((x, y)) or True
        )
        monkeypatch.setattr(
            module, "load_windows_dll", lambda name: fake_u32
        )
        rect = WindowRect(left=0, top=0, width=1024, height=576)
        fn(rect)
        assert len(placed) == 1
        x, y = placed[0]
        assert x > rect.left + rect.width
        assert y > rect.top + rect.height
        assert (x, y) == (1048, 600)


def _make_fake_psutil_process(
    monkeypatch: pytest.MonkeyPatch,
    full_info_factory,
    pws_bytes: int = 120 * 1024 * 1024,
):
    from types import SimpleNamespace
    import scripts.pc.run_pc_bench as runner

    class _FakeProc:
        def __init__(self, pid: int = 1234) -> None:
            self.pid = pid

        def children(self, recursive: bool = True):
            return []

        def memory_full_info(self):
            return full_info_factory()

        def cpu_times(self):
            return SimpleNamespace(user=1.0, system=0.5)

    monkeypatch.setattr(runner.psutil, "cpu_count", lambda logical=True: 8)
    monkeypatch.setattr(runner.psutil, "Process", lambda pid: _FakeProc(int(pid)))
    monkeypatch.setattr(runner, "_private_working_set_bytes", lambda pid: pws_bytes)
    monkeypatch.setattr(runner.time, "monotonic", iter([100.0, 100.5]).__next__)
    return runner


def test_process_tree_sampler_uses_shared0_for_private_working_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    mb = 1024 * 1024
    runner = _make_fake_psutil_process(
        monkeypatch,
        lambda: SimpleNamespace(uss=999 * mb, private=165 * mb, pagefile=180 * mb),
        pws_bytes=120 * mb,
    )
    sample = runner.ProcessTreeSampler(1234).sample(0.5)

    assert sample.private_working_set_mb == pytest.approx(120.0)
    assert sample.private_bytes_mb == pytest.approx(165.0)
    assert sample.commit_size_mb == pytest.approx(180.0)

    metrics, diag = runner._resource_metrics([sample])
    assert metrics["ram_or_pss_median_mb"] == pytest.approx(120.0)
    assert metrics["ram_or_pss_peak_mb"] == pytest.approx(120.0)
    assert diag["ram_metric_source"] == "win32_working_set_shared0_pages"
    assert diag["ram_private_bytes_med_mb"] == pytest.approx(165.0)
    assert diag["ram_private_bytes_peak_mb"] == pytest.approx(165.0)


def test_private_working_set_pages_parser_excludes_shareable_pages() -> None:
    from scripts.pc import run_pc_bench as runner

    def word(shared: int, sc: int) -> int:
        return ((shared & 1) << 8) | ((sc & 7) << 5)

    words = [word(0, 1), word(1, 1), word(1, 2), word(0, 3), word(0, 0)]
    assert runner._private_working_set_pages_from_words(words) == 3


@pytest.mark.parametrize(
    "mode",
    ["missing_private", "none_private", "full_info_exception", "pws_error"],
)
def test_process_tree_sampler_memory_metric_failures_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from types import SimpleNamespace

    mb = 1024 * 1024
    if mode == "missing_private":
        factory = lambda: SimpleNamespace(pagefile=20 * mb)
    elif mode == "none_private":
        factory = lambda: SimpleNamespace(private=None, pagefile=20 * mb)
    elif mode == "full_info_exception":
        def factory():
            raise RuntimeError("memory query failed")
    else:
        factory = lambda: SimpleNamespace(private=165 * mb, pagefile=180 * mb)

    runner = _make_fake_psutil_process(monkeypatch, factory)
    if mode == "pws_error":
        def raise_pws(pid: int) -> int:
            raise PcBenchError("working set query failed")
        monkeypatch.setattr(runner, "_private_working_set_bytes", raise_pws)
    sampler = runner.ProcessTreeSampler(1234)
    with pytest.raises(PcBenchError):
        sampler.sample(0.5)


def test_process_samples_csv_appends_private_bytes_and_reads_legacy(
    tmp_path: Path,
) -> None:
    from scripts.pc import run_pc_bench as runner

    new_csv = tmp_path / "new.csv"
    sample = runner.ProcessTreeSample(
        elapsed_seconds=3.0,
        timestamp_utc="2026-12-26T00:00:00Z",
        pids=(1234,),
        private_working_set_mb=120.0,
        commit_size_mb=180.0,
        normalized_cpu_pct=2.5,
        private_bytes_mb=165.5,
    )
    runner._write_process_samples_csv(new_csv, [sample])
    with new_csv.open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert list(rows[0].keys())[-1] == "private_bytes_mb"
    assert rows[0]["private_bytes_mb"] == f"{165.5:.6f}"

    loaded = runner._read_process_samples_csv(new_csv)
    assert len(loaded) == 1
    assert loaded[0].private_working_set_mb == pytest.approx(120.0)
    assert loaded[0].private_bytes_mb == pytest.approx(165.5)

    legacy_csv = tmp_path / "legacy.csv"
    legacy_csv.write_text(
        "elapsed_seconds,timestamp_utc,pids,private_working_set_mb,"
        "commit_size_mb,normalized_cpu_pct\n"
        "3.000,2026-12-22T00:00:00Z,4321,142.5,200.0,2.5\n",
        encoding="utf-8",
    )
    legacy_loaded = runner._read_process_samples_csv(legacy_csv)
    assert legacy_loaded[0].private_working_set_mb == pytest.approx(142.5)
    assert legacy_loaded[0].private_bytes_mb is None

    _metrics, diag = runner._resource_metrics(legacy_loaded)
    assert diag["ram_metric_source"] == "psutil_privateusage_legacy"
    assert "ram_private_bytes_med_mb" not in diag
