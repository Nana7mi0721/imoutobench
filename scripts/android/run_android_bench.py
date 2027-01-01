from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import posixpath
import queue
import re
import signal
import shutil
import statistics
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, Mapping, Sequence

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.android.adb_client import (  # noqa: E402
    AdbClient,
    AdbError,
    is_network_serial,
)
from scripts.android.battery_probe import (  # noqa: E402
    BatteryChargingError,
    BatteryProbeError,
    ChargeCounterAnalysis,
    ChargeCounterSample,
    RawBatterySample,
    analyze_battery_samples,
    analyze_charge_counter_samples,
    charge_counter_sample_from_state,
    measure_power_by_source,
    probe_battery_power_source,
    read_device_battery_state,
    read_raw_battery_sample,
)
from scripts.android.config import (  # noqa: E402
    ANDROID_WORKLOADS,
    AndroidBenchConfig,
    AndroidConfigError,
    AndroidTarget,
    AndroidWorkload,
    DEFAULT_REMOTE_CAPTURE_DIR,
    D2Settings,
    RoiConfig,
    load_android_config,
    resolve_android_workload,
)
from scripts.android.env_probe import (  # noqa: E402
    EnvironmentProbeError,
    collect_environment,
    discover_target_layer,
)
from scripts.android.meminfo_parser import (  # noqa: E402
    MemInfoParseError,
    MemorySnapshot,
    parse_activity_bound_sandboxed_pids,
    parse_meminfo_output,
    parse_package_uid,
    parse_process_list,
    parse_top_cpu_output,
    select_target_processes,
    sum_normalized_cpu_pct,
)
from scripts.android.sf_latency_parser import (  # noqa: E402
    LatencySnapshot,
    SurfaceFlingerAnalysis,
    SurfaceFlingerParseError,
    analyze_latency_snapshots,
    parse_latency_text,
)
from scripts.pc.detect_tti import (  # noqa: E402
    Roi,
    TtiDetectionError,
    TtiDetectionResult,
    detect_first_rendered_frame,
    detect_stable_reference,
)
from scripts.report.schema import (  # noqa: E402
    SPEC_VERSION,
    SUITE_NAME,
    SchemaValidationError,
    validate_run_meta,
    validate_summary_metrics,
)

PLATFORM_GROUP = "android"
CACHE_STATES = frozenset({"cold", "warm"})
EXECUTION_ORDER_INTERLEAVED = "interleaved_abba"
DEFAULT_COOLDOWN_SECONDS = 5.0
MB_DIVISOR = 1024 * 1024
KB_DIVISOR = 1024.0
REMOTE_CAPTURE_DIR = DEFAULT_REMOTE_CAPTURE_DIR
SCRIPT_ENV_SERIAL = "IMB_ANDROID_SERIAL"
S3B_ADVANCE_SAVE_ENTRY = "day1_slot1_advance_to_midnight"
S3B_DIRECT_LOAD_SAVE_ENTRY = "slot2_evening_bedroom"
S3B_DIRECT_LOAD_SAVE_ENTRIES = frozenset(
    {S3B_DIRECT_LOAD_SAVE_ENTRY, "day1_slot2"}
)


class AndroidBenchError(RuntimeError):
    pass


class PreflightError(AndroidBenchError):
    pass


class CollectionError(AndroidBenchError):
    pass


@dataclass(frozen=True)
class EnvironmentGateResult:
    warnings: tuple[str, ...]
    deviations: dict[str, Any]


def _resolve_idle_power_duration(
    configured_seconds: float,
    power_source: str,
) -> tuple[float, bool]:
    if not math.isfinite(configured_seconds) or configured_seconds <= 0.0:
        raise PreflightError(
            "configured idle power duration must be finite and > 0 seconds"
        )
    if power_source == "dumpsys_charge_counter" and configured_seconds < 120.0:
        return 120.0, True
    return configured_seconds, False


def validate_collection_environment(
    android_environment: Mapping[str, Any],
    *,
    allow_non_60hz: bool = False,
    strict_env: bool = False,
) -> EnvironmentGateResult:
    refresh_rate_raw = android_environment.get("refresh_rate_hz")
    if (
        not isinstance(refresh_rate_raw, (int, float))
        or isinstance(refresh_rate_raw, bool)
        or not math.isfinite(float(refresh_rate_raw))
        or float(refresh_rate_raw) <= 0.0
    ):
        raise PreflightError(
            "env_probe returned an invalid refresh_rate_hz value: "
            f"{refresh_rate_raw!r}"
        )
    refresh_rate_hz = float(refresh_rate_raw)
    non_60hz_override = False
    if abs(refresh_rate_hz - 60.0) > 2.0:
        if not allow_non_60hz:
            raise PreflightError(
                f"Android display is running at {refresh_rate_hz:.2f} Hz; "
                "lock it to 60 Hz in system display settings before formal "
                "capture, or pass --allow-non-60hz to record an explicit "
                "refresh-rate deviation"
            )
        non_60hz_override = True

    brightness_mode = str(android_environment.get("brightness_mode", "unknown"))
    warnings: list[str] = []
    automatic_brightness = brightness_mode != "manual"
    if automatic_brightness:
        message = (
            "automatic brightness is enabled; benchmark fairness requires "
            "manual fixed brightness"
        )
        if strict_env:
            raise PreflightError(message + " (blocked by --strict-env)")
        warnings.append(message)

    return EnvironmentGateResult(
        warnings=tuple(warnings),
        deviations={
            "refresh_rate_hz": refresh_rate_hz,
            "brightness_mode": brightness_mode,
            "non_60hz_allowed": non_60hz_override,
            "automatic_brightness_allowed": (
                automatic_brightness and not strict_env
            ),
            "strict_env": strict_env,
        },
    )


@dataclass(frozen=True)
class AndroidStorageResult:
    package_mb: float
    installed_total_mb: float
    apk_paths: tuple[str, ...]
    data_dir: str
    app_dirs: tuple[str, ...]
    installed_size_source: str
    warning: str | None

    def summary_fields(self) -> dict[str, float]:
        return {
            "package_mb": self.package_mb,
            "installed_total_mb": self.installed_total_mb,
        }

    def diagnostics(self) -> dict[str, Any]:
        return {
            "apk_paths": list(self.apk_paths),
            "data_dir": self.data_dir,
            "app_dirs": list(self.app_dirs),
            "installed_size_source": self.installed_size_source,
            "warning": self.warning,
        }


@dataclass(frozen=True)
class AmStartResult:
    total_time_ms: float
    this_time_ms: float | None
    wait_time_ms: float | None
    raw_output: str


@dataclass(frozen=True)
class D2Capture:
    video_path: Path
    event_offset_ms: float
    event_offset_source: str
    latency_ms: float | None
    detected_frame_index: int | None
    detected_timestamp_ms: float | None
    mse: float | None
    ssim: float | None
    frames_examined: int | None
    video_fps: float | None
    reference_image: str | None
    note: str | None
    engine_ready_latency_ms: float | None = None
    engine_ready_frame_index: int | None = None
    engine_ready_timestamp_ms: float | None = None
    engine_ready_reference: str | None = None
    engine_ready_anchor_mse: float | None = None
    engine_ready_anchor_ssim: float | None = None
    intro_duration_ms: float | None = None
    engine_ready_cross_check_source: str | None = None

    def diagnostics(self) -> dict[str, Any]:
        return {
            "video_path": self.video_path.name,
            "event_offset_ms": self.event_offset_ms,
            "event_offset_source": self.event_offset_source,
            "detected_frame_index": self.detected_frame_index,
            "detected_timestamp_ms": self.detected_timestamp_ms,
            "mse": self.mse,
            "ssim": self.ssim,
            "frames_examined": self.frames_examined,
            "video_fps": self.video_fps,
            "reference_image": self.reference_image,
            "note": self.note,
            "engine_ready_latency_ms": self.engine_ready_latency_ms,
            "engine_ready_detected_frame_index": self.engine_ready_frame_index,
            "engine_ready_detected_timestamp_ms": self.engine_ready_timestamp_ms,
            "engine_ready_reference": self.engine_ready_reference,
            "engine_ready_anchor_mse": self.engine_ready_anchor_mse,
            "engine_ready_anchor_ssim": self.engine_ready_anchor_ssim,
            "intro_duration_ms": self.intro_duration_ms,
            "engine_ready_cross_check_source": self.engine_ready_cross_check_source,
        }


@dataclass(frozen=True)
class ResourceSample:
    elapsed_seconds: float
    pids: tuple[int, ...]
    process_names: tuple[str, ...]
    memory: MemorySnapshot
    cpu_avg_pct: float
    cpu_raw_pct: float


@dataclass(frozen=True)
class BatteryWindowSample:
    elapsed_seconds: float
    raw: RawBatterySample | ChargeCounterSample


@dataclass(frozen=True)
class FormalCaptureResult:
    frame_analysis: SurfaceFlingerAnalysis
    resource_samples: tuple[ResourceSample, ...]
    battery_samples: tuple[BatteryWindowSample, ...]
    late_1pct_fps_ratio: float | None
    sf_snapshot_count: int
    workload_script_start_offset_ms: float | None


class ScreenRecorder:
    @property
    def ready_source(self) -> str:
        raise NotImplementedError

    def start(self) -> None:
        raise NotImplementedError

    def event_offset_ms(self) -> float:
        raise NotImplementedError

    def event_offset_for_monotonic_ns(self, monotonic_ns: int) -> float:
        ready_monotonic = getattr(self, "ready_monotonic", None)
        if ready_monotonic is None:
            raise CollectionError("recording readiness is not established")
        if not isinstance(monotonic_ns, int) or monotonic_ns <= 0:
            raise CollectionError(
                f"invalid monotonic_ns event timestamp: {monotonic_ns!r}"
            )
        elapsed_seconds = monotonic_ns / 1_000_000_000.0 - ready_monotonic
        if elapsed_seconds < -0.05:
            raise CollectionError(
                "D2 event timestamp predates recording readiness by "
                f"{-elapsed_seconds:.3f}s"
            )
        return max(0.0, elapsed_seconds * 1000.0)

    def wait_and_pull(self) -> None:
        raise NotImplementedError

    def abort(self) -> None:
        raise NotImplementedError


def build_adb_screenrecord_command(
    client: AdbClient,
    remote_path: str,
    record_seconds: float,
) -> list[str]:
    time_limit = int(math.ceil(record_seconds))
    quoted_path = "'" + remote_path.replace("'", "'\"'\"'") + "'"
    script = (
        "printf 'IMOUTOBENCH_READY\\n'; "
        f"exec screenrecord --time-limit {time_limit} {quoted_path}"
    )
    remote_command = client.remote_shell_command(["sh", "-c", script])
    return client.device_command(["shell", remote_command])


def build_scrcpy_command(
    scrcpy_path: str,
    serial: str,
    local_path: Path,
) -> list[str]:
    if not scrcpy_path.strip():
        raise CollectionError("scrcpy executable path must be non-empty")
    if not serial.strip():
        raise CollectionError("scrcpy recording requires an ADB serial")
    return [
        scrcpy_path,
        "-s",
        serial,
        "--no-playback",
        "--no-audio",
        f"--record={local_path}",
    ]


def _scrcpy_recording_ready(saw_log_ready: bool, local_path: Path) -> bool:
    return (
        saw_log_ready
        and local_path.is_file()
        and local_path.stat().st_size > 0
    )


def _resolve_scrcpy_executable(value: str) -> str:
    path = Path(value)
    if path.is_file():
        return str(path.resolve())
    discovered = shutil.which(value)
    if discovered is None:
        raise CollectionError(
            f"scrcpy executable not found: {value}; install scrcpy or use "
            "--capture-backend adb"
        )
    return discovered


class AdbScreenRecording(ScreenRecorder):
    def __init__(
        self,
        client: AdbClient,
        remote_path: str,
        remote_dir: str,
        local_path: Path,
        record_seconds: float,
    ) -> None:
        self.client = client
        self.remote_path = remote_path
        self.remote_dir = remote_dir
        self.local_path = local_path
        self.record_seconds = record_seconds
        self.process: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._line_queue: queue.Queue[str | None] = queue.Queue()
        self._lines: list[str] = []
        self.ready_monotonic: float | None = None

    @property
    def ready_source(self) -> str:
        return "adb_screenrecord_ready"

    def start(self) -> None:
        self.client.shell(["mkdir", "-p", self.remote_dir])
        command = build_adb_screenrecord_command(
            self.client, self.remote_path, self.record_seconds
        )
        try:
            self.process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            raise CollectionError(
                f"cannot start adb screenrecord: {exc}"
            ) from exc

        def read_output() -> None:
            assert self.process is not None
            assert self.process.stdout is not None
            for line in self.process.stdout:
                self._lines.append(line)
                self._line_queue.put(line)
            self._line_queue.put(None)

        self._reader = threading.Thread(
            target=read_output, name="android-screenrecord-reader", daemon=True
        )
        self._reader.start()
        deadline = time.monotonic() + 15.0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                self.abort()
                raise CollectionError(
                    "screenrecord did not report readiness within 15 seconds"
                )
            try:
                line = self._line_queue.get(timeout=remaining)
            except queue.Empty as exc:
                self.abort()
                raise CollectionError(
                    "screenrecord did not report readiness within 15 seconds"
                ) from exc
            if line is None:
                self.abort()
                detail = "".join(self._lines).strip()
                raise CollectionError(
                    "screenrecord exited before readiness: " + detail
                )
            if "IMOUTOBENCH_READY" in line:
                self.ready_monotonic = time.monotonic()
                return

    def event_offset_ms(self) -> float:
        if self.ready_monotonic is None:
            raise CollectionError("screenrecord readiness is not established")
        return max(0.0, (time.monotonic() - self.ready_monotonic) * 1000.0)

    def wait_and_pull(self) -> None:
        if self.process is None or self._reader is None:
            raise CollectionError("screenrecord was not started")
        try:
            return_code = self.process.wait(
                timeout=self.record_seconds + 30.0
            )
        except subprocess.TimeoutExpired as exc:
            self.process.kill()
            raise CollectionError(
                "screenrecord did not finish after its time limit"
            ) from exc
        self._reader.join(timeout=5.0)
        if return_code != 0:
            detail = "".join(self._lines).strip()
            raise CollectionError(
                f"screenrecord exited {return_code}: {detail}"
            )
        self.client.pull(self.remote_path, self.local_path)
        self.client.shell(
            ["rm", "-f", self.remote_path], check=False
        )

    def abort(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
        if self._reader is not None and self._reader.is_alive():
            self._reader.join(timeout=2.0)
        try:
            self.client.shell(
                ["rm", "-f", self.remote_path], check=False
            )
        except AdbError:
            pass


class ScrcpyScreenRecording(ScreenRecorder):
    def __init__(
        self,
        scrcpy_path: str,
        serial: str,
        local_path: Path,
        record_seconds: float,
    ) -> None:
        if not math.isfinite(record_seconds) or record_seconds <= 0.0:
            raise CollectionError("scrcpy record_seconds must be finite and > 0")
        self.scrcpy_path = scrcpy_path
        self.serial = serial
        self.local_path = local_path
        self.record_seconds = record_seconds
        self.process: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._stopper: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._stop_lock = threading.Lock()
        self._line_queue: queue.Queue[str | None] = queue.Queue()
        self._lines: list[str] = []
        self.ready_monotonic: float | None = None
        self.stop_monotonic: float | None = None

    @property
    def ready_source(self) -> str:
        return "scrcpy_recording_ready"

    def start(self) -> None:
        if self.local_path.exists():
            raise CollectionError(
                f"scrcpy recording path already exists: {self.local_path}"
            )
        self.local_path.parent.mkdir(parents=True, exist_ok=True)
        executable = _resolve_scrcpy_executable(self.scrcpy_path)
        command = build_scrcpy_command(
            executable, self.serial, self.local_path
        )
        try:
            self.process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP
                    if os.name == "nt"
                    else 0
                ),
            )
        except OSError as exc:
            raise CollectionError(f"cannot start scrcpy recording: {exc}") from exc

        def read_output() -> None:
            assert self.process is not None
            assert self.process.stdout is not None
            for line in self.process.stdout:
                self._lines.append(line)
                self._line_queue.put(line)
            self._line_queue.put(None)

        self._reader = threading.Thread(
            target=read_output, name="android-scrcpy-reader", daemon=True
        )
        self._reader.start()
        deadline = time.monotonic() + 15.0
        saw_log_ready = False
        while time.monotonic() < deadline:
            return_code = self.process.poll()
            if return_code is not None:
                detail = "".join(self._lines).strip()
                raise CollectionError(
                    f"scrcpy exited {return_code} before recording was ready: "
                    f"{detail}"
                )
            try:
                line = self._line_queue.get_nowait()
            except queue.Empty:
                line = ""
            if line is None:
                detail = "".join(self._lines).strip()
                raise CollectionError(
                    "scrcpy exited before recording was ready: " + detail
                )
            if "recording started" in line.casefold():
                saw_log_ready = True
            if _scrcpy_recording_ready(saw_log_ready, self.local_path):
                self.ready_monotonic = time.monotonic()
                self.stop_monotonic = self.ready_monotonic + self.record_seconds
                self._stopper = threading.Thread(
                    target=self._stop_at_deadline,
                    name="android-scrcpy-stopper",
                    daemon=True,
                )
                self._stopper.start()
                return
            time.sleep(0.1)
        self.abort()
        detail = "".join(self._lines).strip()
        raise CollectionError(
            "scrcpy did not confirm recording readiness within 15 seconds"
            + (f": {detail}" if detail else "")
        )

    def event_offset_ms(self) -> float:
        if self.ready_monotonic is None:
            raise CollectionError("scrcpy recording readiness is not established")
        return max(0.0, (time.monotonic() - self.ready_monotonic) * 1000.0)

    def _stop_gracefully(self) -> None:
        assert self.process is not None
        with self._stop_lock:
            if self.process.poll() is not None:
                return
            try:
                if os.name == "nt":
                    self.process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    self.process.send_signal(signal.SIGINT)
                self.process.wait(timeout=15.0)
            except (OSError, subprocess.TimeoutExpired):
                if self.process.poll() is None:
                    self.process.terminate()
                try:
                    self.process.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5.0)

    def _stop_at_deadline(self) -> None:
        if self.stop_monotonic is None:
            return
        remaining = max(0.0, self.stop_monotonic - time.monotonic())
        if not self._stop_event.wait(remaining):
            self._stop_gracefully()

    def wait_and_pull(self) -> None:
        if (
            self.process is None
            or self._reader is None
            or self.stop_monotonic is None
        ):
            raise CollectionError("scrcpy recording was not started")
        while time.monotonic() < self.stop_monotonic:
            return_code = self.process.poll()
            if return_code is not None:
                detail = "".join(self._lines).strip()
                raise CollectionError(
                    f"scrcpy exited {return_code} before the D2 recording "
                    f"window ended: {detail}"
                )
            time.sleep(min(0.2, max(0.0, self.stop_monotonic - time.monotonic())))
        if self._stopper is not None:
            self._stopper.join(timeout=self.record_seconds + 20.0)
        self._stop_gracefully()
        self._reader.join(timeout=5.0)
        if not self.local_path.is_file() or self.local_path.stat().st_size == 0:
            detail = "".join(self._lines).strip()
            raise CollectionError(
                "scrcpy did not produce a non-empty recording"
                + (f": {detail}" if detail else "")
            )

    def abort(self) -> None:
        self._stop_event.set()
        if self._stopper is not None and self._stopper.is_alive():
            self._stopper.join(timeout=2.0)
        if self.process is not None and self.process.poll() is None:
            self._stop_gracefully()
        if self._reader is not None and self._reader.is_alive():
            self._reader.join(timeout=2.0)
        try:
            self.local_path.unlink(missing_ok=True)
        except OSError:
            pass


def create_screen_recorder(
    client: AdbClient,
    config: AndroidBenchConfig,
    backend: str,
    *,
    run_id: str,
    capture_name: str,
    local_path: Path,
    record_seconds: float,
) -> ScreenRecorder:
    if backend == "adb":
        remote_path = posixpath.join(
            config.remote_capture_dir, f"{run_id}_d2_{capture_name}.mp4"
        )
        return AdbScreenRecording(
            client,
            remote_path,
            config.remote_capture_dir,
            local_path,
            record_seconds,
        )
    if backend == "scrcpy":
        return ScrcpyScreenRecording(
            config.scrcpy_path,
            client.serial or "",
            local_path,
            record_seconds,
        )
    raise CollectionError(f"unsupported D2 capture backend: {backend!r}")


def parse_pm_paths(output: str) -> tuple[str, ...]:
    paths = tuple(
        line.split(":", 1)[1].strip()
        for line in output.splitlines()
        if line.strip().startswith("package:")
        and line.split(":", 1)[1].strip()
    )
    if not paths:
        raise AndroidBenchError(
            "pm path returned no installed APK paths"
        )
    return tuple(dict.fromkeys(paths))


def parse_du_kb(output: str) -> int:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if len(lines) != 1:
        raise AndroidBenchError(
            f"du -sk returned {len(lines)} rows; expected exactly one"
        )
    fields = lines[0].split()
    if not fields or not fields[0].isdigit():
        raise AndroidBenchError(f"cannot parse du -sk output: {output!r}")
    return int(fields[0])


def _parse_diskstats_array(output: str, label: str) -> tuple[str, ...]:
    match = re.search(
        rf"^\s*{re.escape(label)}:\s*\[(.*)\]\s*$",
        output,
        re.MULTILINE,
    )
    if match is None:
        raise CollectionError(
            f"dumpsys diskstats has no {label!r} array"
        )
    values = tuple(
        item.strip().strip("\"'")
        for item in match.group(1).split(",")
        if item.strip()
    )
    return values


def parse_diskstats_package_sizes(
    output: str, package_name: str
) -> tuple[int, int, int]:
    package_names = _parse_diskstats_array(output, "Package Names")
    if package_name not in package_names:
        raise CollectionError(
            f"dumpsys diskstats Package Names does not contain {package_name!r}"
        )
    index = package_names.index(package_name)
    arrays: list[tuple[int, ...]] = []
    for label in ("App Sizes", "App Data Sizes", "Cache Sizes"):
        raw_values = _parse_diskstats_array(output, label)
        if len(raw_values) != len(package_names):
            raise CollectionError(
                f"dumpsys diskstats {label!r} length {len(raw_values)} does "
                f"not match Package Names length {len(package_names)}"
            )
        try:
            arrays.append(tuple(int(value) for value in raw_values))
        except ValueError as exc:
            raise CollectionError(
                f"dumpsys diskstats {label!r} contains non-integer bytes"
            ) from exc
    return arrays[0][index], arrays[1][index], arrays[2][index]


def parse_package_storage_stats(output: str) -> dict[str, int]:
    values: dict[str, int] = {}
    for line in output.splitlines():
        match = re.match(
            r"^\s*([A-Za-z][A-Za-z0-9 _-]*):\s*(\d+)\s+bytes\b",
            line,
        )
        if match is not None:
            values[" ".join(match.group(1).casefold().split())] = int(
                match.group(2)
            )
    if "code" not in values or "data" not in values:
        raise CollectionError(
            "cmd package get-package-storage-stats output has no code/data bytes"
        )
    return values


def parse_am_start_output(output: str) -> AmStartResult:
    total_match = re.search(r"\bTotalTime:\s*(\d+)", output)
    if total_match is None:
        raise AndroidBenchError(
            f"am start -W output has no TotalTime: {output!r}"
        )
    this_match = re.search(r"\bThisTime:\s*(\d+)", output)
    wait_match = re.search(r"\bWaitTime:\s*(\d+)", output)
    return AmStartResult(
        total_time_ms=float(total_match.group(1)),
        this_time_ms=(
            float(this_match.group(1)) if this_match is not None else None
        ),
        wait_time_ms=(
            float(wait_match.group(1)) if wait_match is not None else None
        ),
        raw_output=output,
    )


def probe_android_storage(
    client: AdbClient, package_name: str
) -> AndroidStorageResult:
    package_dump = client.shell(["dumpsys", "package", package_name])
    try:
        parse_package_uid(package_dump)
    except MemInfoParseError as exc:
        raise CollectionError(str(exc)) from exc
    data_dir_match = re.search(r"\bdataDir=([^\s]+)", package_dump)
    if data_dir_match is None:
        raise CollectionError(
            f"dumpsys package {package_name} has no dataDir"
        )
    data_dir = data_dir_match.group(1)

    apk_paths = parse_pm_paths(
        client.shell(["pm", "path", package_name])
    )
    package_bytes = 0
    for apk_path in apk_paths:
        size_text = client.shell(["stat", "-c", "%s", apk_path]).strip()
        if not size_text.isdigit() or int(size_text) <= 0:
            raise CollectionError(
                f"cannot determine APK size for {apk_path}: {size_text!r}"
            )
        package_bytes += int(size_text)

    app_dirs = tuple(
        sorted({posixpath.dirname(path) for path in apk_paths})
    )
    directories = tuple(dict.fromkeys((*app_dirs, data_dir)))
    installed_source = "du_sk"
    warning: str | None = None
    try:
        installed_kb = 0
        for directory in directories:
            installed_kb += parse_du_kb(
                client.shell(["du", "-sk", directory])
            )
        if installed_kb <= 0:
            raise CollectionError(
                f"du -sk reported zero installed size for {package_name}"
            )
        installed_bytes = installed_kb * 1024
    except AdbError as du_error:
        try:
            storage_stats = parse_package_storage_stats(
                client.shell(
                    [
                        "cmd",
                        "package",
                        "get-package-storage-stats",
                        package_name,
                    ]
                )
            )
        except (AdbError, CollectionError) as fallback_error:
            try:
                diskstats = client.shell(["dumpsys", "diskstats"])
                app_bytes, data_bytes, _cache_bytes = (
                    parse_diskstats_package_sizes(diskstats, package_name)
                )
                installed_bytes = app_bytes + data_bytes
                installed_source = "dumpsys_diskstats_cached"
                warning = (
                    "du -sk and package storage stats were unavailable; "
                    "installed size uses Android's cached dumpsys diskstats "
                    f"and may lag staging writes ({fallback_error})"
                )
            except (AdbError, CollectionError) as diskstats_error:
                raise CollectionError(
                    "du -sk, package storage stats and dumpsys diskstats "
                    "fallbacks all failed: "
                    f"package_stats={fallback_error}; "
                    f"diskstats={diskstats_error}"
                ) from du_error
        else:
            installed_bytes = storage_stats["code"] + storage_stats["data"]
            installed_source = "cmd_package_storage_stats"
            warning = (
                "du -sk was unavailable for the app/data directories; "
                "installed size uses Android StorageStatsManager "
                f"(code + data) ({du_error})"
            )
        if installed_bytes <= 0:
            raise CollectionError(
                f"{installed_source} reported zero App+Data size for "
                f"{package_name}"
            )
    return AndroidStorageResult(
        package_mb=package_bytes / MB_DIVISOR,
        installed_total_mb=installed_bytes / MB_DIVISOR,
        apk_paths=apk_paths,
        data_dir=data_dir,
        app_dirs=app_dirs,
        installed_size_source=installed_source,
        warning=warning,
    )


def _force_stop_app(client: AdbClient, target: AndroidTarget) -> None:
    client.shell(["am", "force-stop", target.package_name])


def launch_app(client: AdbClient, target: AndroidTarget) -> AmStartResult:
    output = client.shell(
        ["am", "start", "-W", "-n", target.component],
        timeout_seconds=60.0,
    )
    try:
        result = parse_am_start_output(output)
    except AndroidBenchError as exc:
        raise CollectionError(str(exc)) from exc
    if "Error:" in output or "Exception" in output:
        raise CollectionError(f"am start failed: {output}")
    return result


def _script_command(path: Path) -> list[str]:
    if not path.is_file():
        raise CollectionError(f"hook script not found: {path}")
    suffix = path.suffix.casefold()
    if suffix == ".py":
        return [sys.executable, "-u", str(path)]
    if suffix == ".ps1":
        powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
        if powershell is None:
            raise CollectionError(
                f"PowerShell is required to run {path}"
            )
        return [
            powershell,
            "-NoProfile",
            "-File",
            str(path),
        ]
    if suffix == ".sh":
        bash = shutil.which("bash")
        if bash is None:
            raise CollectionError(f"bash is required to run {path}")
        return [bash, str(path)]
    return [str(path)]


def _script_environment(
    client: AdbClient,
    target: AndroidTarget,
    workload: AndroidWorkload,
    run_dir: Path,
    d2_event_file: Path,
    *,
    scrcpy_path: str = "",
) -> dict[str, str]:
    environment = dict(os.environ)
    reference_checks: dict[str, dict[str, Any]] = {}
    for name, settings in (
        ("bedroom", target.bedroom_reference),
        ("recovery_dialog", target.recovery_dialog_reference),
        ("title", target.d2_reference_overrides.get("S1")),
        ("load_target", target.load_reference_overrides.get(workload.workload_id)),
    ):
        if settings is None:
            continue
        roi = (
            {
                "x": settings.roi.x,
                "y": settings.roi.y,
                "width": settings.roi.width,
                "height": settings.roi.height,
            }
            if settings.roi is not None
            else None
        )
        reference_checks[name] = {
            "reference_image": str(settings.reference_image),
            "roi": roi,
            "mse_threshold": settings.mse_threshold,
            "ssim_threshold": settings.ssim_threshold,
        }
    environment.update(
        {
            "IMB_ADB_PATH": client.adb_path,
            SCRIPT_ENV_SERIAL: client.serial or "",
            "IMB_SCRCPY_PATH": scrcpy_path,
            "IMB_RUN_DIR": str(run_dir),
            "IMB_D2_EVENT_FILE": str(d2_event_file),
            "IMB_PREPARE_REFERENCE_CHECKS": json.dumps(
                reference_checks, ensure_ascii=False
            ),
            "IMB_PACKAGE_NAME": target.package_name,
            "IMB_ENGINE_ID": target.engine_id,
            "IMB_WORKLOAD_ID": workload.workload_id,
            "IMB_SAMPLE_SECONDS": f"{workload.sample_seconds:g}",
            "IMB_CAPTURE_SECONDS": f"{workload.capture_seconds:g}",
            "IMB_TRIM_SECONDS": (
                f"{(workload.capture_seconds - workload.sample_seconds) / 2.0:g}"
            ),
            "IMB_S3B_DIRECT_LOAD": (
                "1"
                if workload.workload_id == "S3b"
                and workload.save_entry in S3B_DIRECT_LOAD_SAVE_ENTRIES
                else "0"
            ),
        }
    )
    return environment


def start_hook_script(
    client: AdbClient,
    target: AndroidTarget,
    workload: AndroidWorkload,
    script_path: Path,
    log_path: Path,
    *,
    scrcpy_path: str = "",
) -> tuple[subprocess.Popen[str], Any]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    d2_event_file = log_path.with_suffix(".d2_event.json")
    log_handle = log_path.open("w", encoding="utf-8")
    try:
        process = subprocess.Popen(
            _script_command(script_path),
            env=_script_environment(
                client,
                target,
                workload,
                log_path.parent,
                d2_event_file,
                scrcpy_path=scrcpy_path,
            ),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
        )
    except OSError:
        log_handle.close()
        raise
    return process, log_handle


def run_hook_script(
    client: AdbClient,
    target: AndroidTarget,
    workload: AndroidWorkload,
    script_path: Path,
    log_path: Path,
    *,
    timeout_seconds: float = 300.0,
    scrcpy_path: str = "",
) -> None:
    process, log_handle = start_hook_script(
        client,
        target,
        workload,
        script_path,
        log_path,
        scrcpy_path=scrcpy_path,
    )
    try:
        return_code = process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        raise CollectionError(
            f"hook script {script_path} exceeded {timeout_seconds:g}s"
        ) from exc
    finally:
        log_handle.close()
    if return_code != 0:
        detail = log_path.read_text(encoding="utf-8", errors="replace").strip()
        raise CollectionError(
            f"hook script {script_path} exited {return_code}: {detail}"
        )


def _write_json_atomic(path: Path, data: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _read_d2_event_timestamp_ns(
    hook_log_path: Path,
    expected_event: str,
) -> int:
    event_path = hook_log_path.with_suffix(".d2_event.json")
    try:
        payload = json.loads(event_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CollectionError(
            f"hook did not emit the required {expected_event!r} D2 event "
            f"timestamp at {event_path}: {exc}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise CollectionError(
            f"invalid D2 event timestamp file {event_path}: {exc}"
        ) from exc
    if not isinstance(payload, Mapping):
        raise CollectionError(
            f"D2 event timestamp file {event_path} must contain a JSON object"
        )
    event_name = payload.get("event")
    if event_name != expected_event:
        raise CollectionError(
            f"D2 event timestamp file {event_path} recorded {event_name!r}; "
            f"expected {expected_event!r}"
        )
    monotonic_ns = payload.get("monotonic_ns")
    if (
        not isinstance(monotonic_ns, int)
        or isinstance(monotonic_ns, bool)
        or monotonic_ns <= 0
    ):
        raise CollectionError(
            f"D2 event timestamp file {event_path} has invalid monotonic_ns"
        )
    return monotonic_ns


def _write_resource_csv(
    path: Path, samples: Sequence[ResourceSample]
) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "elapsed_seconds",
                "pids",
                "process_names",
                "total_pss_mb",
                "private_dirty_mb",
                "native_heap_mb",
                "graphics_mb",
                "egl_mtrack_mb",
                "gl_mtrack_mb",
                "dalvik_art_mb",
                "unknown_ashmem_webview_mb",
                "cpu_avg_pct",
                "cpu_raw_pct",
            ]
        )
        for sample in samples:
            fields = sample.memory.to_resource_fields()
            writer.writerow(
                [
                    f"{sample.elapsed_seconds:.3f}",
                    ";".join(str(pid) for pid in sample.pids),
                    ";".join(sample.process_names),
                    f"{fields['pss_total_mb']:.6f}",
                    f"{fields['private_dirty_mb']:.6f}",
                    f"{fields['native_heap_mb']:.6f}",
                    f"{fields['graphics_mb']:.6f}",
                    f"{fields['egl_mtrack_mb']:.6f}",
                    f"{fields['gl_mtrack_mb']:.6f}",
                    f"{fields['dalvik_art_mb']:.6f}",
                    f"{fields['unknown_ashmem_webview_mb']:.6f}",
                    f"{sample.cpu_avg_pct:.6f}",
                    f"{sample.cpu_raw_pct:.6f}",
                ]
            )


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _macro_profile_deviations(
    config: AndroidBenchConfig,
    target: AndroidTarget,
    workload: AndroidWorkload,
) -> list[dict[str, str]]:
    section_name = {
        "S2": "prepare",
        "S3a": "s3a_loop",
        "S3b": "s3b_loop",
        "S4": "prepare",
    }.get(workload.workload_id)
    if section_name is None:
        return []
    try:
        payload = json.loads(
            config.macro_profiles_path.read_text(encoding="utf-8-sig")
        )
    except OSError as exc:
        raise CollectionError(
            f"cannot read Android macro profiles "
            f"{config.macro_profiles_path}: {exc}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise CollectionError(
            f"invalid Android macro profiles "
            f"{config.macro_profiles_path}: {exc}"
        ) from exc
    profiles = payload.get("profiles") if isinstance(payload, Mapping) else None
    engine_profile = (
        profiles.get(target.engine_id)
        if isinstance(profiles, Mapping)
        else None
    )
    section = (
        engine_profile.get(section_name)
        if isinstance(engine_profile, Mapping)
        else None
    )
    note = section.get("note") if isinstance(section, Mapping) else None
    if not isinstance(note, str) or not note.strip():
        return []
    return [
        {
            "engine_id": target.engine_id,
            "profile": section_name,
            "note": note.strip(),
        }
    ]


def _write_battery_csv(
    path: Path, samples: Sequence[BatteryWindowSample]
) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "elapsed_seconds",
                "power_source",
                "current_raw",
                "voltage_raw",
                "temperature_raw",
                "status",
                "charge_counter_uah",
            ]
        )
        for sample in samples:
            raw = sample.raw
            is_charge_counter = isinstance(raw, ChargeCounterSample)
            writer.writerow(
                [
                    f"{sample.elapsed_seconds:.3f}",
                    (
                        "dumpsys_charge_counter"
                        if is_charge_counter
                        else "sysfs"
                    ),
                    "" if is_charge_counter else raw.current_raw,
                    raw.voltage_mv if is_charge_counter else raw.voltage_raw,
                    (
                        raw.temperature_tenths_c
                        if is_charge_counter
                        else raw.temperature_raw
                    ),
                    raw.status,
                    raw.charge_counter_uah if is_charge_counter else "",
                ]
            )


def _collect_resource_sample(
    client: AdbClient,
    package_name: str,
    package_uid: int,
    logical_cpu_count: int,
    elapsed_seconds: float,
) -> ResourceSample:
    activity_processes = client.shell(
        ["dumpsys", "activity", "processes"],
        timeout_seconds=30.0,
    )
    sandboxed_pids = parse_activity_bound_sandboxed_pids(
        activity_processes, package_name
    )
    process_list = parse_process_list(
        client.shell(["ps", "-A", "-o", "PID,USER,NAME"])
    )
    selected = select_target_processes(
        process_list,
        package_name=package_name,
        package_uid=package_uid,
        additional_pids=sandboxed_pids,
    )
    pids = tuple(entry.pid for entry in selected)
    process_names = tuple(entry.name for entry in selected)
    memory_sections: list[str] = []
    for pid in pids:
        memory_sections.append(
            client.shell(
                ["dumpsys", "meminfo", str(pid)],
                timeout_seconds=30.0,
            )
        )
    memory = parse_meminfo_output("\n".join(memory_sections))
    top_output = client.shell(
        ["top", "-b", "-n", "2", "-d", "1", "-o", "PID,%CPU,ARGS"],
        timeout_seconds=15.0,
    )
    cpu_by_pid = parse_top_cpu_output(top_output)
    cpu_raw = sum(cpu_by_pid.get(pid, 0.0) for pid in pids)
    cpu_normalized = sum_normalized_cpu_pct(
        cpu_by_pid, pids, logical_cpu_count
    )
    return ResourceSample(
        elapsed_seconds=elapsed_seconds,
        pids=pids,
        process_names=process_names,
        memory=memory,
        cpu_avg_pct=cpu_normalized,
        cpu_raw_pct=cpu_raw,
    )


def _to_pc_roi(config: RoiConfig | None) -> Roi | None:
    if config is None:
        return None
    return Roi(
        x=config.x,
        y=config.y,
        width=config.width,
        height=config.height,
    )


def _resolve_d2_settings(
    target: AndroidTarget,
    workload: AndroidWorkload,
) -> D2Settings | None:
    if workload.d2 is None:
        return None
    override = target.d2_reference_overrides.get(workload.workload_id)
    if override is None:
        return workload.d2
    return replace(
        workload.d2,
        reference_image=override.reference_image,
        roi=override.roi,
        mse_threshold=override.mse_threshold,
        ssim_threshold=override.ssim_threshold,
    )


def _save_detected_frame_png(
    video_path: Path, frame_index: int, output_path: Path
) -> None:
    import cv2

    capture = cv2.VideoCapture(str(video_path))
    if not capture.isOpened():
        capture.release()
        raise CollectionError(
            f"cannot reopen D2 video for detected frame: {video_path}"
        )
    try:
        frame = None
        for index in range(frame_index + 1):
            ok, current = capture.read()
            if not ok:
                raise CollectionError(
                    f"D2 video ended before detected frame {frame_index} "
                    f"(stopped at {index}): {video_path}"
                )
            frame = current
        if frame is None or not cv2.imwrite(str(output_path), frame):
            raise CollectionError(
                f"failed to write D2 detected frame image: {output_path}"
            )
    finally:
        capture.release()


def _analyze_d2_video(
    d2: D2Settings | None,
    video_path: Path,
    *,
    event_offset_ms: float,
    event_offset_source: str,
    event_offset_override_ms: float | None,
    detect_engine_ready: bool = False,
    engine_ready_reference: ReferenceFrameSettings | None = None,
    intro_duration_ms: float = 0.0,
) -> D2Capture:
    offset_ms = (
        event_offset_override_ms
        if event_offset_override_ms is not None
        else event_offset_ms
    )
    source = (
        "cli_override"
        if event_offset_override_ms is not None
        else event_offset_source
    )
    if d2 is None or d2.reference_image is None:
        return D2Capture(
            video_path=video_path,
            event_offset_ms=offset_ms,
            event_offset_source=source,
            latency_ms=None,
            detected_frame_index=None,
            detected_timestamp_ms=None,
            mse=None,
            ssim=None,
            frames_examined=None,
            video_fps=None,
            reference_image=None,
            note="D2 reference_image is not configured; latency remains null",
        )
    if not d2.reference_image.is_file():
        raise CollectionError(
            f"D2 reference image not found: {d2.reference_image}"
        )
    try:
        detection = detect_stable_reference(
            video_path,
            d2.reference_image,
            roi=_to_pc_roi(d2.roi),
            mse_threshold=d2.mse_threshold,
            ssim_threshold=d2.ssim_threshold,
            consecutive_frames=d2.consecutive_frames,
            event_start_ms=offset_ms,
            skip_mismatched_dimensions=True,
            prefer_container_timestamps=True,
        )
    except TtiDetectionError as exc:
        raise CollectionError(f"D2 video analysis failed: {exc}") from exc
    if detection.detected_frame_index is not None:
        _save_detected_frame_png(
            video_path,
            detection.detected_frame_index,
            video_path.parent / "d2_detected_frame.png",
        )
    engine_ready_latency_ms: float | None = None
    engine_ready_frame_index: int | None = None
    engine_ready_timestamp_ms: float | None = None
    engine_ready_anchor_ref: str | None = None
    engine_ready_anchor_mse: float | None = None
    engine_ready_anchor_ssim: float | None = None
    engine_ready_cross_check_source: str | None = None
    if detect_engine_ready:
        try:
            if engine_ready_reference is not None:
                anchor = detect_stable_reference(
                    video_path,
                    engine_ready_reference.reference_image,
                    roi=_to_pc_roi(engine_ready_reference.roi),
                    mse_threshold=engine_ready_reference.mse_threshold,
                    ssim_threshold=engine_ready_reference.ssim_threshold,
                    consecutive_frames=d2.consecutive_frames,
                    event_start_ms=offset_ms,
                    skip_mismatched_dimensions=True,
                    prefer_container_timestamps=True,
                )
                anchor_mse = anchor.mse
                anchor_ssim = anchor.ssim
                anchor_ref = str(engine_ready_reference.reference_image)
            else:
                rendered = detect_first_rendered_frame(
                    video_path,
                    consecutive_frames=d2.consecutive_frames,
                    event_start_ms=offset_ms,
                    prefer_container_timestamps=True,
                )
                anchor_mse = None
                anchor_ssim = None
                anchor_ref = None
                anchor = TtiDetectionResult(
                    latency_ms=rendered.latency_ms,
                    detected_frame_index=rendered.detected_frame_index,
                    detected_timestamp_ms=rendered.detected_timestamp_ms,
                    event_start_ms=rendered.event_start_ms,
                    mse=0.0,
                    ssim=1.0,
                    frames_examined=rendered.frames_examined,
                    fps=rendered.fps,
                    consecutive_frames=rendered.consecutive_frames,
                    roi=rendered.roi,
                )
        except TtiDetectionError as exc:
            raise CollectionError(
                f"D2 engine-ready anchor analysis failed: {exc}"
            ) from exc
        title_minus_intro = max(0.0, detection.latency_ms - intro_duration_ms)
        if title_minus_intro > anchor.latency_ms:
            engine_ready_latency_ms = title_minus_intro
            engine_ready_cross_check_source = "title_minus_intro"
        else:
            engine_ready_latency_ms = anchor.latency_ms
            engine_ready_cross_check_source = "anchor"
        engine_ready_frame_index = anchor.detected_frame_index
        engine_ready_timestamp_ms = anchor.detected_timestamp_ms
        engine_ready_anchor_ref = anchor_ref
        engine_ready_anchor_mse = anchor_mse
        engine_ready_anchor_ssim = anchor_ssim
        _save_detected_frame_png(
            video_path,
            anchor.detected_frame_index,
            video_path.parent / "d2_engine_ready_frame.png",
        )
    return D2Capture(
        video_path=video_path,
        event_offset_ms=offset_ms,
        event_offset_source=source,
        latency_ms=detection.latency_ms,
        detected_frame_index=detection.detected_frame_index,
        detected_timestamp_ms=detection.detected_timestamp_ms,
        mse=detection.mse,
        ssim=detection.ssim,
        frames_examined=detection.frames_examined,
        video_fps=detection.fps,
        reference_image=str(d2.reference_image),
        note=None,
        engine_ready_latency_ms=engine_ready_latency_ms,
        engine_ready_frame_index=engine_ready_frame_index,
        engine_ready_timestamp_ms=engine_ready_timestamp_ms,
        engine_ready_reference=engine_ready_anchor_ref,
        engine_ready_anchor_mse=engine_ready_anchor_mse,
        engine_ready_anchor_ssim=engine_ready_anchor_ssim,
        intro_duration_ms=intro_duration_ms if detect_engine_ready else None,
        engine_ready_cross_check_source=engine_ready_cross_check_source,
    )


def _wait_until(target_monotonic: float, stop_event: threading.Event) -> bool:
    while not stop_event.is_set():
        remaining = target_monotonic - time.monotonic()
        if remaining <= 0.0:
            return True
        stop_event.wait(min(remaining, 0.5))
    return False


def _sample_surfaceflinger_window(
    client: AdbClient,
    layer: str,
    snapshot_dir: Path,
    capture_start: float,
    capture_end: float,
    poll_interval: float,
    stop_event: threading.Event,
) -> tuple[LatencySnapshot, ...]:
    snapshots: list[LatencySnapshot] = []
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    index = 0

    def take_snapshot() -> LatencySnapshot:
        nonlocal index
        text = client.shell(
            ["dumpsys", "SurfaceFlinger", "--latency", layer],
            timeout_seconds=10.0,
        )
        snapshot = parse_latency_text(text)
        (snapshot_dir / f"snapshot_{index:05d}.txt").write_text(
            text + "\n", encoding="utf-8"
        )
        index += 1
        return snapshot

    baseline = take_snapshot()
    if not baseline.frames:
        raise CollectionError(
            "SurfaceFlinger baseline snapshot has no valid actualPresentTime "
            "rows; cannot anchor the capture window"
        )
    anchor_frame = max(baseline.frames, key=lambda frame: frame.actual_ns)
    anchor_ns = anchor_frame.actual_ns
    snapshots.append(
        LatencySnapshot(
            refresh_period_ns=baseline.refresh_period_ns,
            frames=(anchor_frame,),
            filtered_invalid_rows=baseline.filtered_invalid_rows,
            ignored_trailer_lines=baseline.ignored_trailer_lines,
        )
    )

    next_poll = capture_start + poll_interval
    while next_poll < capture_end:
        if not _wait_until(next_poll, stop_event):
            break
        raw_snapshot = take_snapshot()
        filtered_frames = tuple(
            frame
            for frame in raw_snapshot.frames
            if frame.actual_ns >= anchor_ns
        )
        if filtered_frames:
            snapshots.append(
                LatencySnapshot(
                    refresh_period_ns=raw_snapshot.refresh_period_ns,
                    frames=filtered_frames,
                    filtered_invalid_rows=raw_snapshot.filtered_invalid_rows,
                    ignored_trailer_lines=raw_snapshot.ignored_trailer_lines,
                )
            )
        next_poll += poll_interval

    if not _wait_until(capture_end, stop_event):
        return tuple(snapshots)
    final_snapshot = take_snapshot()
    final_frames = tuple(
        frame for frame in final_snapshot.frames if frame.actual_ns >= anchor_ns
    )
    if final_frames:
        snapshots.append(
            LatencySnapshot(
                refresh_period_ns=final_snapshot.refresh_period_ns,
                frames=final_frames,
                filtered_invalid_rows=final_snapshot.filtered_invalid_rows,
                ignored_trailer_lines=final_snapshot.ignored_trailer_lines,
            )
        )
    return tuple(snapshots)


def _sample_resources_window(
    client: AdbClient,
    package_name: str,
    package_uid: int,
    logical_cpu_count: int,
    interval_seconds: float,
    trim_seconds: float,
    capture_start: float,
    capture_end: float,
    stop_event: threading.Event,
) -> tuple[ResourceSample, ...]:
    samples: list[ResourceSample] = []
    next_sample = capture_start + trim_seconds
    while _wait_until(next_sample, stop_event):
        if next_sample > capture_end - trim_seconds + 1e-6:
            break
        elapsed = time.monotonic() - capture_start
        sample = _collect_resource_sample(
            client,
            package_name,
            package_uid,
            logical_cpu_count,
            elapsed,
        )
        if elapsed <= capture_end - capture_start - trim_seconds + 1e-6:
            samples.append(sample)
        next_sample += interval_seconds
    return tuple(samples)


def _sample_battery_window(
    client: AdbClient,
    sysfs_root: str,
    power_source: str,
    interval_seconds: float,
    trim_seconds: float,
    capture_start: float,
    capture_end: float,
    stop_event: threading.Event,
) -> tuple[BatteryWindowSample, ...]:
    samples: list[BatteryWindowSample] = []
    next_sample = capture_start + trim_seconds
    while _wait_until(next_sample, stop_event):
        if next_sample > capture_end - trim_seconds + 1e-6:
            break
        powered = read_device_battery_state(client)
        if powered.externally_powered:
            raise BatteryChargingError(
                "external power was connected during capture; S4/D5 requires "
                "wireless ADB with USB unplugged"
            )
        elapsed = time.monotonic() - capture_start
        if power_source == "sysfs":
            raw: RawBatterySample | ChargeCounterSample = (
                read_raw_battery_sample(client, sysfs_root)
            )
        elif power_source == "dumpsys_charge_counter":
            raw = charge_counter_sample_from_state(
                powered, elapsed_seconds=elapsed
            )
        else:
            raise BatteryProbeError(
                f"unsupported battery power source: {power_source!r}"
            )
        if elapsed <= capture_end - capture_start - trim_seconds + 1e-6:
            samples.append(
                BatteryWindowSample(elapsed_seconds=elapsed, raw=raw)
            )
        next_sample += interval_seconds
    return tuple(samples)


def _resource_metrics(
    samples: Sequence[ResourceSample],
) -> tuple[dict[str, float | None], dict[str, Any]]:
    if not samples:
        raise CollectionError(
            "no process resource samples were collected in the effective window"
        )
    pss_values = [
        sample.memory.total_pss_kb / KB_DIVISOR for sample in samples
    ]
    cpu_values = [sample.cpu_avg_pct for sample in samples]
    all_names = sorted(
        {
            name
            for sample in samples
            for name in sample.process_names
        }
    )
    breakdown_names = (
        "private_dirty_mb",
        "native_heap_mb",
        "graphics_mb",
        "egl_mtrack_mb",
        "gl_mtrack_mb",
        "dalvik_art_mb",
        "unknown_ashmem_webview_mb",
    )
    breakdown_medians: dict[str, float] = {}
    for field in breakdown_names:
        breakdown_medians[field] = float(
            statistics.median(
                sample.memory.to_resource_fields()[field]
                for sample in samples
            )
        )
    metrics: dict[str, float | None] = {
        "ram_or_pss_median_mb": float(statistics.median(pss_values)),
        "ram_or_pss_peak_mb": float(max(pss_values)),
        "vram_median_mb": None,
        "cpu_avg_pct": float(statistics.fmean(cpu_values)),
    }
    diagnostics = {
        "resource_sample_count": len(samples),
        "process_names": all_names,
        "private_dirty_median_mb": float(
            statistics.median(
                sample.memory.private_dirty_kb / KB_DIVISOR
                for sample in samples
            )
        ),
        "private_dirty_peak_mb": float(
            max(
                sample.memory.private_dirty_kb / KB_DIVISOR
                for sample in samples
            )
        ),
        "breakdown_median_mb": breakdown_medians,
    }
    return metrics, diagnostics


def _power_metrics(
    battery_samples: Sequence[BatteryWindowSample],
    idle_power_mw: float | None,
    power_source: str,
    idle_power_duration_seconds: float | None = None,
) -> tuple[dict[str, float | None], dict[str, Any]]:
    fields: dict[str, float | None] = {
        "duration_sec": None,
        "avg_power_mw": None,
        "net_power_mw": None,
        "temp_start_c": None,
        "temp_end_c": None,
        "temp_delta_c": None,
        "temp_peak_c": None,
        "late_1pct_fps_ratio": None,
    }
    if not battery_samples:
        return fields, {"battery_sample_count": 0}
    elapsed_span = max(sample.elapsed_seconds for sample in battery_samples) - min(
        sample.elapsed_seconds for sample in battery_samples
    )
    first_elapsed = min(item.elapsed_seconds for item in battery_samples)
    if power_source == "sysfs":
        sysfs_samples = tuple(
            RawBatterySample(
                current_raw=sample.raw.current_raw,
                voltage_raw=sample.raw.voltage_raw,
                temperature_raw=sample.raw.temperature_raw,
                status=sample.raw.status,
                elapsed_seconds=sample.elapsed_seconds - first_elapsed,
            )
            for sample in battery_samples
            if isinstance(sample.raw, RawBatterySample)
        )
        if len(sysfs_samples) != len(battery_samples):
            raise CollectionError(
                "S4 battery samples mix sysfs and dumpsys channels"
            )
        sysfs_analysis = analyze_battery_samples(sysfs_samples)
        avg_power_mw = sysfs_analysis.avg_power_mw
        temperatures = [
            sample.temperature_c for sample in sysfs_analysis.samples
        ]
        channel_diagnostics: dict[str, Any] = {
            "calibration": sysfs_analysis.calibration.to_dict()
        }
    elif power_source == "dumpsys_charge_counter":
        charge_samples = tuple(
            ChargeCounterSample(
                charge_counter_uah=sample.raw.charge_counter_uah,
                voltage_mv=sample.raw.voltage_mv,
                temperature_tenths_c=sample.raw.temperature_tenths_c,
                status=sample.raw.status,
                elapsed_seconds=sample.elapsed_seconds - first_elapsed,
            )
            for sample in battery_samples
            if isinstance(sample.raw, ChargeCounterSample)
        )
        if len(charge_samples) != len(battery_samples):
            raise CollectionError(
                "S4 battery samples mix sysfs and dumpsys channels"
            )
        charge_analysis: ChargeCounterAnalysis = analyze_charge_counter_samples(
            charge_samples
        )
        avg_power_mw = charge_analysis.avg_power_mw
        temperatures = [
            charge_analysis.temp_start_c,
            *(
                sample.temperature_tenths_c / 10.0
                for sample in charge_samples[1:-1]
            ),
            charge_analysis.temp_end_c,
        ]
        channel_diagnostics = {
            "charge_counter": charge_analysis.to_dict()
        }
    else:
        raise CollectionError(f"unsupported battery power source: {power_source!r}")

    if idle_power_mw is None:
        raise CollectionError(
            "S4 net power requires a measured desktop idle baseline"
        )
    net_power = avg_power_mw - idle_power_mw
    if net_power < 0.0:
        raise CollectionError(
            "measured S4 average power is below the desktop idle baseline "
            f"({avg_power_mw:.3f} < {idle_power_mw:.3f} mW)"
        )
    temp_start = temperatures[0]
    temp_end = temperatures[-1]
    fields.update(
        {
            "duration_sec": elapsed_span,
            "avg_power_mw": avg_power_mw,
            "net_power_mw": net_power,
            "temp_start_c": temp_start,
            "temp_end_c": temp_end,
            "temp_delta_c": temp_end - temp_start,
            "temp_peak_c": max(temperatures),
        }
    )
    diagnostics = {
        "battery_sample_count": len(battery_samples),
        "power_source": power_source,
        "idle_power_mw": idle_power_mw,
        "idle_power_duration_seconds": idle_power_duration_seconds,
        **channel_diagnostics,
    }
    return fields, diagnostics


def _late_fps_ratio(analysis: SurfaceFlingerAnalysis) -> float | None:
    sample_span_ms = analysis.sample_end_ms - analysis.sample_start_ms
    if sample_span_ms <= 0.0:
        return None
    # Five-minute S4 windows use the first and last halves; longer windows
    # retain the original non-overlapping 300-second end blocks.
    comparison_window_ms = min(300_000.0, sample_span_ms / 2.0)
    first_end = analysis.sample_start_ms + comparison_window_ms
    last_start = analysis.sample_end_ms - comparison_window_ms
    early = analysis.metrics_for_window(
        analysis.sample_start_ms, first_end
    )
    late = analysis.metrics_for_window(last_start, analysis.sample_end_ms)
    early_low = float(early["low_1pct_fps"])
    late_low = float(late["low_1pct_fps"])
    if early_low <= 0.0:
        raise CollectionError("early 1% Low FPS is zero")
    return late_low / early_low


def _run_formal_capture(
    client: AdbClient,
    config: AndroidBenchConfig,
    target: AndroidTarget,
    workload: AndroidWorkload,
    package_uid: int,
    logical_cpu_count: int,
    run_dir: Path,
    workload_script_override: Path | None,
    s3b_recorder: ScreenRecorder | None,
    surfaceflinger_layer: str,
    battery_power_source: str | None,
) -> FormalCaptureResult:
    capture_seconds = workload.capture_seconds
    trim_seconds = config.sampling.trim_seconds
    snapshot_dir = run_dir / "sf_latency"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    capture_start = time.monotonic()
    capture_end = capture_start + capture_seconds
    stop_event = threading.Event()

    workload_script = workload_script_override or workload.workload_script
    if workload.workload_id == "S4" and battery_power_source is None:
        raise CollectionError(
            "S4 formal capture requires a probed battery power source"
        )
    script_process: subprocess.Popen[str] | None = None
    script_log_handle: Any = None
    script_return_code: int | None = None
    terminate_script = False
    workload_script_start_offset_ms: float | None = None

    with ThreadPoolExecutor(max_workers=3) as executor:
        sf_future = executor.submit(
            _sample_surfaceflinger_window,
            client,
            surfaceflinger_layer,
            snapshot_dir,
            capture_start,
            capture_end,
            config.sampling.sf_poll_interval_seconds,
            stop_event,
        )
        resource_future = executor.submit(
            _sample_resources_window,
            client,
            target.package_name,
            package_uid,
            logical_cpu_count,
            config.sampling.meminfo_interval_seconds,
            trim_seconds,
            capture_start,
            capture_end,
            stop_event,
        )
        battery_future = (
            executor.submit(
                _sample_battery_window,
                client,
                config.battery_sysfs_root,
                battery_power_source,
                config.sampling.battery_poll_interval_seconds,
                trim_seconds,
                capture_start,
                capture_end,
                stop_event,
            )
            if workload.workload_id == "S4"
            else None
        )
        try:
            effective_start = capture_start + trim_seconds
            effective_end = capture_end - trim_seconds
            if workload_script is not None:
                delay = effective_start - time.monotonic()
                if delay > 0.0:
                    time.sleep(delay)
                script_process, script_log_handle = start_hook_script(
                    client,
                    target,
                    workload,
                    workload_script,
                    run_dir / "workload_script.log",
                    scrcpy_path=config.scrcpy_path,
                )
                while True:
                    remaining = effective_end - time.monotonic()
                    if remaining <= 0.0:
                        break
                    if (
                        workload.workload_id in {"S3a", "S3b"}
                        and script_process.poll() is not None
                    ):
                        raise CollectionError(
                            "S3a/S3b workload script exited before the capture "
                            "window ended; refusing to label partial interaction "
                            "data as a complete workload"
                        )
                    time.sleep(min(remaining, 0.25))
            if script_process is not None and script_process.poll() is None:
                terminate_script = True
                script_process.terminate()
            if script_process is not None:
                script_return_code = script_process.wait(timeout=10.0)
            remaining = capture_end - time.monotonic()
            if remaining > 0.0:
                time.sleep(remaining)
            snapshots = sf_future.result()
            resource_samples = resource_future.result()
            battery_samples = (
                battery_future.result()
                if battery_future is not None
                else tuple()
            )
        except Exception:
            stop_event.set()
            if script_process is not None and script_process.poll() is None:
                script_process.terminate()
            for future in (sf_future, resource_future, battery_future):
                if future is not None:
                    future.cancel()
            raise
        finally:
            if script_log_handle is not None:
                script_log_handle.close()
        if (
            script_process is not None
            and script_return_code != 0
            and not terminate_script
        ):
            detail = (
                (run_dir / "workload_script.log")
                .read_text(encoding="utf-8", errors="replace")
                .strip()
            )
            raise CollectionError(
                f"workload script exited {script_return_code}: {detail}"
            )

    if s3b_recorder is not None:
        workload_event_ns = _read_d2_event_timestamp_ns(
            run_dir / "workload_script.log",
            "night_ui_open",
        )
        workload_script_start_offset_ms = (
            s3b_recorder.event_offset_for_monotonic_ns(workload_event_ns)
        )
        s3b_recorder.wait_and_pull()

    try:
        frame_analysis = analyze_latency_snapshots(
            snapshots, trim_seconds=trim_seconds
        )
    except SurfaceFlingerParseError as exc:
        raise CollectionError(
            f"SurfaceFlinger window has no usable frame data: {exc}"
        ) from exc

    late_ratio = _late_fps_ratio(frame_analysis)
    return FormalCaptureResult(
        frame_analysis=frame_analysis,
        resource_samples=resource_samples,
        battery_samples=battery_samples,
        late_1pct_fps_ratio=late_ratio,
        sf_snapshot_count=len(snapshots),
        workload_script_start_offset_ms=workload_script_start_offset_ms,
    )


def _ensure_script_for_workload(
    workload: AndroidWorkload,
    prepare_override: Path | None,
    workload_override: Path | None,
    pre_advance_override: Path | None,
    interactive_pause: bool,
) -> None:
    prepare = prepare_override or workload.prepare_script
    workload_script = workload_override or workload.workload_script
    pre_advance = (
        pre_advance_override
        or workload.pre_advance_script
    )
    for label, script in (
        ("prepare_script", prepare),
        ("workload_script", workload_script),
        ("pre_advance_script", pre_advance),
    ):
        if script is not None and not script.is_file():
            raise PreflightError(f"{label} not found: {script}")
    if workload.workload_id == "S1":
        return
    if workload.workload_id == "S3b":
        if workload.save_entry == S3B_ADVANCE_SAVE_ENTRY:
            if pre_advance is None and not interactive_pause:
                raise PreflightError(
                    "S3b requires --pre-advance-script or --interactive-pause "
                    "so Slot 1 can be advanced to midnight before the 60s "
                    "window"
                )
            if workload_script is None:
                raise PreflightError(
                    "S3b requires a workload_script/--workload-script for "
                    "the night UI interaction loop"
                )
            return
        if workload.save_entry in S3B_DIRECT_LOAD_SAVE_ENTRIES:
            if prepare is None:
                raise PreflightError(
                    "direct-load S3b requires prepare_script/--prepare-script "
                    "to load the configured late-night save"
                )
            if pre_advance is not None or interactive_pause:
                raise PreflightError(
                    "direct-load S3b must not configure a pre-advance script "
                    "or --interactive-pause; the late-night save is loaded "
                    "directly"
                )
            if workload_script is None:
                raise PreflightError(
                    "S3b requires a workload_script/--workload-script for "
                    "the night UI interaction loop"
                )
            return
        raise PreflightError(
            "S3b save_entry must be "
            f"{S3B_ADVANCE_SAVE_ENTRY!r} or one of "
            f"{sorted(S3B_DIRECT_LOAD_SAVE_ENTRIES)!r}, "
            f"got {workload.save_entry!r}"
        )
    if prepare is None:
        raise PreflightError(
            f"{workload.workload_id} requires prepare_script/"
            "--prepare-script to load the configured save entry"
        )
    if workload.workload_id == "S3a" and workload_script is None:
        raise PreflightError(
            "S3a requires workload_script/--workload-script for the fixed "
            "interaction loop"
        )


def _select_serial(
    config: AndroidBenchConfig,
    requested: str | None,
    target: AndroidTarget,
) -> str:
    if requested is not None:
        return requested
    return target.wireless_adb_address


def _interactive_pre_advance(stability_seconds: float) -> None:
    print(
        "Load Slot 1 and advance to Day 1 midnight on the device. "
        "Leave the night scene stable, then press Enter.",
        file=sys.stderr,
    )
    input()
    time.sleep(stability_seconds)


def _run_single_round(
    client: AdbClient,
    config: AndroidBenchConfig,
    target: AndroidTarget,
    workload: AndroidWorkload,
    environment: Mapping[str, Any],
    storage: AndroidStorageResult,
    package_uid: int,
    round_index: int,
    output_root: Path,
    cache_state: str,
    prepare_override: Path | None,
    workload_override: Path | None,
    pre_advance_override: Path | None,
    interactive_pause: bool,
    d2_event_offset_override_ms: float | None,
    idle_power_mw: float | None,
    idle_power_duration_seconds: float | None,
    capture_backend: str,
    battery_power_source: str | None,
    execution_order: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    timestamp = datetime.now(timezone.utc).replace(microsecond=0)
    run_id = (
        f"{timestamp.strftime('%Y%m%d_%H%M%S')}_{PLATFORM_GROUP}_"
        f"{target.engine_id}_{workload.workload_id}_r{round_index}_"
        f"{uuid.uuid4().hex[:6]}"
    )
    run_dir = output_root / run_id
    if run_dir.exists():
        raise CollectionError(f"run directory already exists: {run_dir}")
    run_dir.mkdir(parents=True)

    latency = {
        "cold_start_tti": None,
        "cold_start_engine_ready": None,
        "save_load": None,
        "night_ui_open": None,
    }
    d2_capture: D2Capture | None = None
    launch_result: AmStartResult | None = None
    s3b_recorder: ScreenRecorder | None = None
    s3b_recorder_started = False
    resolved_surfaceflinger_layer: str | None = None

    try:
        _force_stop_app(client, target)
        prepare_script = prepare_override or workload.prepare_script
        workload_script = workload_override or workload.workload_script
        pre_advance_script = (
            pre_advance_override or workload.pre_advance_script
        )
        macro_records = [
            {
                "hook": hook,
                "path": str(script),
                "sha256": _file_sha256(script),
            }
            for hook, script in (
                ("prepare_script", prepare_script),
                ("workload_script", workload_script),
                ("pre_advance_script", pre_advance_script),
            )
            if script is not None
        ]
        macro_deviations = _macro_profile_deviations(
            config, target, workload
        )

        if workload.workload_id == "S1":
            if (
                workload.d2 is not None
                and workload.d2.reference_image is not None
            ):
                recorder = create_screen_recorder(
                    client,
                    config,
                    capture_backend,
                    run_id=run_id,
                    capture_name="cold_start",
                    local_path=run_dir / "d2_cold_start.mp4",
                    record_seconds=workload.d2.record_seconds,
                )
                recorder.start()
                try:
                    offset = recorder.event_offset_ms()
                    launch_result = launch_app(client, target)
                    recorder.wait_and_pull()
                    d2_capture = _analyze_d2_video(
                        workload.d2,
                        run_dir / "d2_cold_start.mp4",
                        event_offset_ms=offset,
                        event_offset_source=(
                            f"{recorder.ready_source}_to_am_start"
                        ),
                        event_offset_override_ms=d2_event_offset_override_ms,
                        detect_engine_ready=True,
                        engine_ready_reference=target.engine_ready_reference,
                        intro_duration_ms=target.intro_duration_ms,
                    )
                except Exception:
                    recorder.abort()
                    raise
                if d2_capture.latency_ms is not None:
                    latency["cold_start_tti"] = d2_capture.latency_ms
                if d2_capture.engine_ready_latency_ms is not None:
                    latency["cold_start_engine_ready"] = (
                        d2_capture.engine_ready_latency_ms
                    )
            else:
                launch_result = launch_app(client, target)
            time.sleep(config.sampling.trim_seconds)
        else:
            launch_result = launch_app(client, target)
            if workload.workload_id == "S2" and prepare_script is not None:
                if (
                    workload.d2 is not None
                    and workload.d2.reference_image is not None
                ):
                    recorder = create_screen_recorder(
                        client,
                        config,
                        capture_backend,
                        run_id=run_id,
                        capture_name="save_load",
                        local_path=run_dir / "d2_save_load.mp4",
                        record_seconds=workload.d2.record_seconds,
                    )
                    recorder.start()
                    try:
                        prepare_log_path = run_dir / "prepare_script.log"
                        run_hook_script(
                            client,
                            target,
                            workload,
                            prepare_script,
                            prepare_log_path,
                            scrcpy_path=config.scrcpy_path,
                        )
                        save_load_event_ns = _read_d2_event_timestamp_ns(
                            prepare_log_path,
                            "save_load",
                        )
                        offset = recorder.event_offset_for_monotonic_ns(
                            save_load_event_ns
                        )
                        recorder.wait_and_pull()
                        d2_capture = _analyze_d2_video(
                            workload.d2,
                            run_dir / "d2_save_load.mp4",
                            event_offset_ms=offset,
                            event_offset_source=(
                                f"{recorder.ready_source}_to_save_load_input"
                            ),
                            event_offset_override_ms=(
                                d2_event_offset_override_ms
                            ),
                        )
                    except Exception:
                        recorder.abort()
                        raise
                    if d2_capture.latency_ms is not None:
                        latency["save_load"] = d2_capture.latency_ms
                else:
                    run_hook_script(
                        client,
                        target,
                        workload,
                        prepare_script,
                        run_dir / "prepare_script.log",
                        scrcpy_path=config.scrcpy_path,
                    )
                time.sleep(config.sampling.trim_seconds)
            elif workload.workload_id == "S3b":
                if workload.save_entry == S3B_ADVANCE_SAVE_ENTRY:
                    if pre_advance_script is not None:
                        run_hook_script(
                            client,
                            target,
                            workload,
                            pre_advance_script,
                            run_dir / "pre_advance_script.log",
                            scrcpy_path=config.scrcpy_path,
                        )
                        time.sleep(config.sampling.s3b_stability_seconds)
                    else:
                        _interactive_pre_advance(
                            config.sampling.s3b_stability_seconds
                        )
                else:
                    if prepare_script is None:
                        raise CollectionError(
                            "direct-load S3b requires a prepare_script to "
                            "load the configured late-night save"
                        )
                    run_hook_script(
                        client,
                        target,
                        workload,
                        prepare_script,
                        run_dir / "prepare_script.log",
                        scrcpy_path=config.scrcpy_path,
                    )
                    time.sleep(config.sampling.s3b_stability_seconds)
            else:
                if prepare_script is not None:
                    run_hook_script(
                        client,
                        target,
                        workload,
                        prepare_script,
                        run_dir / "prepare_script.log",
                        scrcpy_path=config.scrcpy_path,
                    )
                time.sleep(config.sampling.trim_seconds)

        layer_discovery = discover_target_layer(client, target)
        resolved_surfaceflinger_layer = (
            layer_discovery.resolved_configured_layer
        )
        if resolved_surfaceflinger_layer is None:
            raise CollectionError(
                f"configured SurfaceFlinger selector "
                f"{target.surfaceflinger_layer!r} did not resolve to exactly "
                "one live layer; suggested_selector="
                f"{layer_discovery.recommended_selector!r}"
            )
        # Start the S3b D2 recording only after layer discovery: on engines
        # with many matching layers (Unity) discovery can exceed the 20s
        # record window, which would end the recording before the workload
        # loop emits its first night_ui_open tap.
        if (
            workload.workload_id == "S3b"
            and workload.d2 is not None
            and workload.d2.reference_image is not None
        ):
            s3b_recorder = create_screen_recorder(
                client,
                config,
                capture_backend,
                run_id=run_id,
                capture_name="night_ui",
                local_path=run_dir / "d2_night_ui.mp4",
                record_seconds=workload.d2.record_seconds,
            )
            s3b_recorder.start()
            s3b_recorder_started = True

        formal = _run_formal_capture(
            client=client,
            config=config,
            target=target,
            workload=workload,
            package_uid=package_uid,
            logical_cpu_count=int(environment["android"]["logical_cpu_count"]),
            run_dir=run_dir,
            workload_script_override=workload_script,
            s3b_recorder=s3b_recorder,
            surfaceflinger_layer=resolved_surfaceflinger_layer,
            battery_power_source=battery_power_source,
        )
        if s3b_recorder is not None:
            s3b_recorder_started = False
            if formal.workload_script_start_offset_ms is None:
                raise CollectionError(
                    "S3b night UI D2 requires workload_script to be started"
                )
            d2_capture = _analyze_d2_video(
                workload.d2,
                run_dir / "d2_night_ui.mp4",
                event_offset_ms=formal.workload_script_start_offset_ms,
                event_offset_source=(
                    f"{s3b_recorder.ready_source}_to_night_ui_input"
                ),
                event_offset_override_ms=d2_event_offset_override_ms,
            )
            if d2_capture.latency_ms is not None:
                latency["night_ui_open"] = d2_capture.latency_ms

        resources, resource_diagnostics = _resource_metrics(
            formal.resource_samples
        )
        power, power_diagnostics = _power_metrics(
            formal.battery_samples,
            idle_power_mw,
            battery_power_source or "sysfs",
            idle_power_duration_seconds,
        )
        if workload.workload_id != "S4":
            power["late_1pct_fps_ratio"] = None
        else:
            power["late_1pct_fps_ratio"] = formal.late_1pct_fps_ratio

        _write_resource_csv(
            run_dir / "resource_samples.csv", formal.resource_samples
        )
        if workload.workload_id == "S4":
            _write_battery_csv(
                run_dir / "battery_samples.csv", formal.battery_samples
            )

        save_entry = workload.save_entry
        summary = {
            "suite": SUITE_NAME,
            "run_id": run_id,
            "storage": storage.summary_fields(),
            "latency_ms": latency,
            "frame_pacing": formal.frame_analysis.metrics,
            "resources": resources,
            "power_thermal": power,
        }
        d2_diagnostics = (
            d2_capture.diagnostics() if d2_capture is not None else None
        )
        meta = {
            "suite": SUITE_NAME,
            "spec_version": SPEC_VERSION,
            "run_id": run_id,
            "timestamp_utc": timestamp.isoformat().replace("+00:00", "Z"),
            "platform_group": PLATFORM_GROUP,
            "engine_id": target.engine_id,
            "engine_version": target.engine_version,
            "workload_id": workload.workload_id,
            "save_entry": save_entry,
            "round_index": round_index,
            "cache_state": cache_state,
            "device": dict(environment["device"]),
            "collection": {
                "config_sha256": config.digest,
                "serial": client.serial,
                "wireless_adb": bool(
                    client.serial and is_network_serial(client.serial)
                ),
                "sample_seconds": workload.sample_seconds,
                "capture_seconds": workload.capture_seconds,
                "trim_seconds": config.sampling.trim_seconds,
                "surfaceflinger_layer": resolved_surfaceflinger_layer,
                "surfaceflinger_selector": target.surfaceflinger_layer,
                "frame_source": "SurfaceFlinger --latency",
                "android_environment": dict(environment["android"]),
                "device_controls": dict(
                    environment.get("collection_controls", {})
                ),
                "environment_deviations": dict(
                    environment.get("environment_deviations", {})
                ),
                "frame_diagnostics": formal.frame_analysis.diagnostics(),
                "sf_snapshot_count": formal.sf_snapshot_count,
                "d2_capture_backend": capture_backend,
                "d2_remote_capture_dir": (
                    config.remote_capture_dir
                    if capture_backend == "adb"
                    else None
                ),
                "d2": d2_diagnostics,
                "am_start": (
                    {
                        "total_time_ms": launch_result.total_time_ms,
                        "this_time_ms": launch_result.this_time_ms,
                        "wait_time_ms": launch_result.wait_time_ms,
                    }
                    if launch_result is not None
                    else None
                ),
                "storage_diagnostics": storage.diagnostics(),
                "resource_diagnostics": resource_diagnostics,
                "power_diagnostics": power_diagnostics,
                "power_source": battery_power_source,
                "macros": macro_records,
                "macro_deviations": macro_deviations,
                "s3b_pre_advance_isolated": (
                    workload.workload_id == "S3b"
                    and workload.save_entry == S3B_ADVANCE_SAVE_ENTRY
                ),
                "s3b_stability_seconds": (
                    config.sampling.s3b_stability_seconds
                    if workload.workload_id == "S3b"
                    else None
                ),
            },
        }
        if execution_order is not None:
            meta["execution_order"] = execution_order
        validate_run_meta(meta)
        validate_summary_metrics(summary)
        _write_json_atomic(run_dir / "run_meta.json", meta)
        _write_json_atomic(run_dir / "summary_metrics.json", summary)
        return run_dir, summary
    except Exception:
        if s3b_recorder_started and s3b_recorder is not None:
            s3b_recorder.abort()
        raise


def parse_engine_list(raw: str) -> tuple[str, ...]:
    parts = tuple(part.strip() for part in raw.split(","))
    if not parts or any(not part for part in parts):
        raise ValueError(
            "--engines must be a comma-separated list of non-empty engine IDs"
        )
    if len(parts) < 2:
        raise ValueError("--engines requires at least two engine IDs")
    if len(set(parts)) != len(parts):
        raise ValueError("--engines must not contain duplicate engine IDs")
    return parts


def parse_scenario_rounds(
    raw: str,
    *,
    allowed_workloads: Collection[str] | None = None,
) -> dict[str, int]:
    if not raw.strip():
        raise ValueError(
            "--scenario-rounds must be a non-empty comma-separated list"
        )
    allowed = (
        set(allowed_workloads) if allowed_workloads is not None else None
    )
    parsed: dict[str, int] = {}
    for entry in raw.split(","):
        token = entry.strip()
        if not token or token.count("=") != 1:
            raise ValueError(
                f"invalid --scenario-rounds entry {entry!r}; "
                "expected SCENARIO=ROUNDS"
            )
        scenario, rounds_text = (part.strip() for part in token.split("=", 1))
        if not scenario or not rounds_text:
            raise ValueError(
                f"invalid --scenario-rounds entry {entry!r}; "
                "expected SCENARIO=ROUNDS"
            )
        if allowed is not None and scenario not in allowed:
            raise ValueError(
                f"unknown scenario {scenario!r}; expected one of "
                + ", ".join(sorted(allowed))
            )
        try:
            rounds = int(rounds_text)
        except ValueError as exc:
            raise ValueError(
                f"rounds for scenario {scenario!r} must be an integer"
            ) from exc
        if rounds < 1:
            raise ValueError(
                f"rounds for scenario {scenario!r} must be >= 1"
            )
        if scenario in parsed:
            raise ValueError(f"duplicate scenario {scenario!r}")
        parsed[scenario] = rounds
    return parsed


def resolve_round_count(
    workload_id: str,
    default_rounds: int,
    scenario_rounds: Mapping[str, int] | None,
) -> int:
    if default_rounds < 1:
        raise ValueError("--rounds must be >= 1")
    if scenario_rounds is None:
        return default_rounds
    override = scenario_rounds.get(workload_id)
    if override is None:
        return default_rounds
    if (
        isinstance(override, bool)
        or not isinstance(override, int)
        or override < 1
    ):
        raise ValueError(f"rounds for scenario {workload_id!r} must be >= 1")
    return override


def build_run_schedule(
    engine_ids: Sequence[str],
    *,
    rounds: int,
    round_start: int = 1,
    interleave: bool = False,
) -> list[tuple[int, str]]:
    normalized = tuple(engine_ids)
    if not normalized:
        raise ValueError("at least one engine is required")
    if any(
        not isinstance(engine_id, str) or not engine_id
        for engine_id in normalized
    ):
        raise ValueError("engine IDs must be non-empty strings")
    if len(set(normalized)) != len(normalized):
        raise ValueError("engine IDs must be unique")
    if rounds < 1:
        raise ValueError("rounds must be >= 1")
    if round_start < 1:
        raise ValueError("round_start must be >= 1")
    if interleave and len(normalized) < 2:
        raise ValueError("interleave requires at least two engines")

    round_indices = range(round_start, round_start + rounds)
    if not interleave:
        return [
            (round_index, engine_id)
            for engine_id in normalized
            for round_index in round_indices
        ]

    schedule: list[tuple[int, str]] = []
    for round_index in round_indices:
        ordered = (
            normalized
            if round_index % 2 == 1
            else tuple(reversed(normalized))
        )
        schedule.extend((round_index, engine_id) for engine_id in ordered)
    return schedule


def build_engine_sequence(
    engine_ids: Sequence[str],
    *,
    rounds: int,
    round_start: int = 1,
    interleave: bool = False,
) -> list[str]:
    return [
        engine_id
        for _, engine_id in build_run_schedule(
            engine_ids,
            rounds=rounds,
            round_start=round_start,
            interleave=interleave,
        )
    ]


def _parse_engines_arg(value: str) -> tuple[str, ...]:
    try:
        return parse_engine_list(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _parse_scenario_rounds_arg(value: str) -> dict[str, int]:
    try:
        return parse_scenario_rounds(
            value, allowed_workloads=ANDROID_WORKLOADS
        )
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run black-box Android benchmarks over wireless ADB using "
            "SurfaceFlinger latency, dumpsys meminfo and battery sysfs."
        )
    )
    parser.add_argument(
        "--config",
        default="configs/android_targets.json",
        help="Android target configuration file.",
    )
    engine_group = parser.add_mutually_exclusive_group(required=True)
    engine_group.add_argument("--engine", help="Configured engine_id.")
    engine_group.add_argument(
        "--engines",
        type=_parse_engines_arg,
        help="Comma-separated configured engine_ids for multi-engine runs.",
    )
    parser.add_argument(
        "--interleave",
        action="store_true",
        help=(
            "Run engines in listed order on odd rounds and reversed order on "
            "even rounds."
        ),
    )
    parser.add_argument(
        "--cooldown-sec",
        type=float,
        default=DEFAULT_COOLDOWN_SECONDS,
        help=(
            "Seconds to wait between consecutive runs in multi-engine mode "
            f"(default: {DEFAULT_COOLDOWN_SECONDS:g})."
        ),
    )
    parser.add_argument(
        "--workload",
        required=True,
        choices=sorted(ANDROID_WORKLOADS),
        help="Benchmark workload ID.",
    )
    parser.add_argument(
        "--serial",
        help="Wireless ADB serial in HOST:PORT form; defaults to target config.",
    )
    parser.add_argument(
        "--allow-non-60hz",
        action="store_true",
        help=(
            "Allow capture when refresh_rate_hz is outside 60 +/- 2 Hz and "
            "record the deviation in run_meta.json."
        ),
    )
    parser.add_argument(
        "--strict-env",
        action="store_true",
        help="Block capture when automatic brightness is enabled.",
    )
    parser.add_argument(
        "--capture-backend",
        choices=("adb", "scrcpy"),
        help=(
            "D2 recording backend; defaults to root.capture_backend from the "
            "Android config."
        ),
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=3,
        help="Number of independent rounds to capture.",
    )
    parser.add_argument(
        "--scenario-rounds",
        type=_parse_scenario_rounds_arg,
        help=(
            "Per-workload round overrides, e.g. "
            "S1=5,S2=5,S3a=3,S3b=3; overrides --rounds for those scenarios."
        ),
    )
    parser.add_argument(
        "--round-start",
        type=int,
        default=1,
        help="First round_index to write, useful when appending jitter rounds.",
    )
    parser.add_argument(
        "--output-root",
        default="raw_data",
        help="Root directory for run captures; formal batches use raw_data/batches/<batch_id>.",
    )
    parser.add_argument(
        "--cache-state",
        choices=sorted(CACHE_STATES),
        default="warm",
        help="Declared cache state; use cold only after external cache clearing.",
    )
    parser.add_argument("--prepare-script", help="Override prepare hook script.")
    parser.add_argument(
        "--workload-script", help="Override workload interaction hook script."
    )
    parser.add_argument(
        "--pre-advance-script",
        help="Override S3b Slot 1 -> midnight advance hook script.",
    )
    parser.add_argument(
        "--interactive-pause",
        action="store_true",
        help="For S3b, wait for manual advance and confirmation.",
    )
    parser.add_argument(
        "--d2-event-offset-ms",
        type=float,
        help=(
            "Manual event timestamp inside the D2 recording. Use only after "
            "calibrating screenrecord startup against the chosen device."
        ),
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    return build_argument_parser().parse_args(argv)


def _measure_idle_baseline(
    client: AdbClient,
    config: AndroidBenchConfig,
    power_source: str,
) -> tuple[float, float]:
    client.shell(["input", "keyevent", "KEYCODE_WAKEUP"])
    client.shell(["input", "keyevent", "KEYCODE_HOME"])
    time.sleep(1.0)
    policy = client.shell(["dumpsys", "window", "policy"])
    if re.search(r"mShowingLockscreen=true", policy):
        raise PreflightError(
            "device lock screen is showing; unlock it before S4 desktop-idle "
            "power calibration"
        )
    configured_duration = config.sampling.idle_power_seconds
    duration_seconds, extended = _resolve_idle_power_duration(
        configured_duration, power_source
    )
    if extended:
        print(
            "warning: extending S4 Charge counter desktop baseline from "
            f"{configured_duration:g}s to {duration_seconds:g}s to span "
            "multiple counter quanta",
            file=sys.stderr,
        )
    analysis = measure_power_by_source(
        client,
        config.battery_sysfs_root,
        power_source,
        duration_seconds=duration_seconds,
        interval_seconds=1.0,
    )
    return analysis.avg_power_mw, duration_seconds


def _prepare_screen_timeout(
    client: AdbClient,
    workload: AndroidWorkload,
    rounds: int,
) -> tuple[str | None, int | None]:
    client.shell(["input", "keyevent", "KEYCODE_WAKEUP"])
    policy = client.shell(["dumpsys", "window", "policy"])
    if re.search(r"mShowingLockscreen=true", policy):
        raise PreflightError(
            "device lock screen is showing; unlock it before benchmarking"
        )
    original_text = client.shell(
        ["settings", "get", "system", "screen_off_timeout"]
    ).strip()
    if not original_text.isdigit():
        raise PreflightError(
            "cannot determine Android screen_off_timeout setting: "
            f"{original_text!r}"
        )
    original_ms = int(original_text)
    d2_seconds = (
        workload.d2.record_seconds
        if workload.d2 is not None
        and workload.d2.reference_image is not None
        else 0.0
    )
    per_round_seconds = (
        workload.capture_seconds + d2_seconds + 120.0
    )
    total_seconds = rounds * per_round_seconds + 60.0
    required_ms = int(math.ceil(total_seconds * 1000.0))
    if original_ms >= required_ms:
        return None, None
    client.shell(
        [
            "settings",
            "put",
            "system",
            "screen_off_timeout",
            str(required_ms),
        ]
    )
    return original_text, required_ms


def _collect_ready_environment(
    client: AdbClient,
    config: AndroidBenchConfig,
    target: AndroidTarget,
    *,
    attempts: int = 4,
    delay_seconds: float = 2.0,
) -> dict[str, Any]:
    last_error: EnvironmentProbeError | None = None
    for attempt in range(1, attempts + 1):
        try:
            environment = collect_environment(client, config, target)
        except EnvironmentProbeError as exc:
            last_error = exc
        else:
            layer_info = environment.get("surfaceflinger")
            device_info = environment.get("device")
            refresh_rate = (
                device_info.get("refresh_rate_hz")
                if isinstance(device_info, Mapping)
                else None
            )
            layer_valid = (
                isinstance(layer_info, Mapping)
                and layer_info.get("configured_layer_valid") is True
            )
            if layer_valid and isinstance(refresh_rate, (int, float)):
                return environment
        if attempt < attempts:
            time.sleep(delay_seconds)
    if last_error is not None:
        raise last_error
    raise PreflightError(
        f"Android environment probe did not produce a valid target layer and "
        f"refresh rate after {attempts} attempts"
    )


@dataclass(frozen=True)
class _PreparedEngine:
    target: AndroidTarget
    workload: AndroidWorkload
    environment: dict[str, Any]
    storage: AndroidStorageResult
    package_uid: int


def _select_serial_for_engines(
    config: AndroidBenchConfig,
    requested: str | None,
    engine_ids: Sequence[str],
) -> str:
    if requested is not None:
        return requested
    addresses = {
        config.targets[engine_id].wireless_adb_address
        for engine_id in engine_ids
    }
    if len(addresses) == 1:
        return next(iter(addresses))
    raise PreflightError(
        "multiple wireless ADB addresses are configured; pass --serial explicitly"
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.rounds < 1:
        print("run_android_bench failed: --rounds must be >= 1", file=sys.stderr)
        return 2
    if not math.isfinite(args.cooldown_sec) or args.cooldown_sec < 0.0:
        print(
            "run_android_bench failed: --cooldown-sec must be a finite "
            "number >= 0",
            file=sys.stderr,
        )
        return 2
    if args.round_start < 1:
        print(
            "run_android_bench failed: --round-start must be >= 1",
            file=sys.stderr,
        )
        return 2
    engine_ids = args.engines if args.engines is not None else (args.engine,)
    if args.interleave and len(engine_ids) < 2:
        print(
            "run_android_bench failed: --interleave requires --engines with "
            "at least two engines",
            file=sys.stderr,
        )
        return 2
    if (
        args.d2_event_offset_ms is not None
        and (not math.isfinite(args.d2_event_offset_ms) or args.d2_event_offset_ms < 0.0)
    ):
        print(
            "run_android_bench failed: --d2-event-offset-ms must be >= 0",
            file=sys.stderr,
        )
        return 2
    client: AdbClient | None = None
    screen_timeout_to_restore: str | None = None
    try:
        config = load_android_config(args.config)
        for engine_id in engine_ids:
            if engine_id not in config.targets:
                raise PreflightError(
                    f"engine {engine_id!r} is not configured; available: "
                    + ", ".join(sorted(config.targets))
                )
        if args.workload not in config.workloads:
            raise PreflightError(
                f"workload {args.workload!r} is not configured"
            )
        scenario_rounds = args.scenario_rounds or {}
        unconfigured_scenarios = sorted(
            set(scenario_rounds) - set(config.workloads)
        )
        if unconfigured_scenarios:
            raise PreflightError(
                "--scenario-rounds references unconfigured workload(s): "
                + ", ".join(unconfigured_scenarios)
            )
        base_workload = config.workloads[args.workload]
        rounds = resolve_round_count(
            base_workload.workload_id, args.rounds, scenario_rounds
        )
        capture_backend = args.capture_backend or config.capture_backend
        prepare_override = (
            Path(args.prepare_script).resolve()
            if args.prepare_script
            else None
        )
        workload_override = (
            Path(args.workload_script).resolve()
            if args.workload_script
            else None
        )
        pre_advance_override = (
            Path(args.pre_advance_script).resolve()
            if args.pre_advance_script
            else None
        )
        resolved_workloads: dict[str, AndroidWorkload] = {}
        for engine_id in engine_ids:
            target = config.targets[engine_id]
            target_workload = resolve_android_workload(target, base_workload)
            resolved_workload = replace(
                target_workload,
                d2=_resolve_d2_settings(target, target_workload),
            )
            _ensure_script_for_workload(
                resolved_workload,
                prepare_override,
                workload_override,
                pre_advance_override,
                args.interactive_pause,
            )
            if (
                resolved_workload.d2 is not None
                and resolved_workload.d2.reference_image is not None
                and not resolved_workload.d2.reference_image.is_file()
            ):
                raise PreflightError(
                    "D2 reference image not found: "
                    f"{resolved_workload.d2.reference_image}"
                )
            resolved_workloads[engine_id] = resolved_workload
        serial = _select_serial_for_engines(config, args.serial, engine_ids)
        if base_workload.workload_id == "S4" and not is_network_serial(serial):
            raise PreflightError(
                "S4 requires a wireless ADB serial in HOST:PORT form"
            )
        client = AdbClient(config.adb_path, serial=serial)
        client.ensure_ready(serial)
        schedule = build_run_schedule(
            engine_ids,
            rounds=rounds,
            round_start=args.round_start,
            interleave=args.interleave,
        )
        screen_timeout_to_restore, temporary_timeout_ms = (
            _prepare_screen_timeout(client, base_workload, len(schedule))
        )
        prepared_engines: dict[str, _PreparedEngine] = {}
        for engine_id in engine_ids:
            target = config.targets[engine_id]
            workload = resolved_workloads[engine_id]
            package_dump = client.shell(
                ["dumpsys", "package", target.package_name]
            )
            package_uid = parse_package_uid(package_dump)
            storage = probe_android_storage(client, target.package_name)
            if storage.warning is not None:
                print(f"warning: {storage.warning}", file=sys.stderr)
            _force_stop_app(client, target)
            launch_app(client, target)
            time.sleep(2.0)
            environment = _collect_ready_environment(client, config, target)
            environment["collection_controls"] = {
                "screen_off_timeout_original_ms": (
                    int(screen_timeout_to_restore)
                    if screen_timeout_to_restore is not None
                    else None
                ),
                "screen_off_timeout_temporary_ms": temporary_timeout_ms,
                "screen_off_timeout_restored_after_run": (
                    screen_timeout_to_restore is not None
                ),
            }
            android_environment = environment["android"]
            runtime_environment = dict(environment["device"])
            runtime_environment.update(android_environment)
            environment_gate = validate_collection_environment(
                runtime_environment,
                allow_non_60hz=args.allow_non_60hz,
                strict_env=args.strict_env,
            )
            for warning in environment_gate.warnings:
                print(f"warning: {warning}", file=sys.stderr)
            environment["environment_deviations"] = (
                environment_gate.deviations
            )
            layer_info = environment["surfaceflinger"]
            if not layer_info["configured_layer_valid"]:
                raise PreflightError(
                    f"configured SurfaceFlinger layer "
                    f"{target.surfaceflinger_layer!r} failed --latency "
                    "validation; suggested_selector="
                    f"{layer_info['recommended_selector']!r}"
                )
            prepared_engines[engine_id] = _PreparedEngine(
                target=target,
                workload=workload,
                environment=environment,
                storage=storage,
                package_uid=package_uid,
            )
        output_root = Path(args.output_root).resolve()
        output_root.mkdir(parents=True, exist_ok=True)
        idle_power_mw: float | None = None
        idle_power_duration_seconds: float | None = None
        battery_power_source: str | None = None
        multi_engine = len(engine_ids) > 1
        if base_workload.workload_id == "S4":
            for engine_id in engine_ids:
                _force_stop_app(client, config.targets[engine_id])
            battery_power_source = probe_battery_power_source(
                client, config.battery_sysfs_root
            )
            print(
                f"Using S4 battery power source: {battery_power_source}",
                file=sys.stderr,
            )
            idle_power_mw, idle_power_duration_seconds = _measure_idle_baseline(
                client, config, battery_power_source
            )
        elif multi_engine:
            for engine_id in engine_ids:
                _force_stop_app(client, config.targets[engine_id])
        execution_order = (
            EXECUTION_ORDER_INTERLEAVED if args.interleave else None
        )
        for run_position, (round_index, engine_id) in enumerate(schedule):
            prepared = prepared_engines[engine_id]
            run_dir, summary = _run_single_round(
                client=client,
                config=config,
                target=prepared.target,
                workload=prepared.workload,
                environment=prepared.environment,
                storage=prepared.storage,
                package_uid=prepared.package_uid,
                round_index=round_index,
                output_root=output_root,
                cache_state=args.cache_state,
                prepare_override=prepare_override,
                workload_override=workload_override,
                pre_advance_override=pre_advance_override,
                interactive_pause=args.interactive_pause,
                d2_event_offset_override_ms=args.d2_event_offset_ms,
                idle_power_mw=idle_power_mw,
                idle_power_duration_seconds=idle_power_duration_seconds,
                capture_backend=capture_backend,
                battery_power_source=battery_power_source,
                execution_order=execution_order,
            )
            frame = summary["frame_pacing"]
            print(
                f"OK {run_dir} | frames={frame['sample_frames']} "
                f"avg_fps={frame['avg_fps']:.2f}"
            )
            if multi_engine and run_position + 1 < len(schedule):
                _force_stop_app(client, prepared.target)
                if args.cooldown_sec > 0.0:
                    time.sleep(args.cooldown_sec)
    except (
        AdbError,
        AndroidBenchError,
        AndroidConfigError,
        BatteryProbeError,
        EnvironmentProbeError,
        MemInfoParseError,
        SurfaceFlingerParseError,
        TtiDetectionError,
        SchemaValidationError,
        OSError,
        ValueError,
    ) as exc:
        print(f"run_android_bench failed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("run_android_bench interrupted", file=sys.stderr)
        return 130
    finally:
        if client is not None and screen_timeout_to_restore is not None:
            try:
                client.shell(
                    [
                        "settings",
                        "put",
                        "system",
                        "screen_off_timeout",
                        screen_timeout_to_restore,
                    ]
                )
            except AdbError as exc:
                print(
                    "warning: failed to restore screen_off_timeout to "
                    f"{screen_timeout_to_restore}: {exc}",
                    file=sys.stderr,
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
