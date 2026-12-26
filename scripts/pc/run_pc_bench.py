from __future__ import annotations

import argparse
import codecs
import contextlib
import csv
import ctypes
import hashlib
import importlib.metadata
import json
import math
import mmap
import os
import platform
import re
import shutil
import statistics
import struct
import subprocess
import sys
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, Mapping, Sequence

import psutil

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.pc.presentmon_parser import (  # noqa: E402
    DEFAULT_TARGET_FPS,
    JANK_BUDGET_MULTIPLIER,
    PresentMonAnalysis,
    PresentMonParseError,
    analyze_presentmon_csv,
)
from scripts.pc.windows_ctypes import load_windows_dll  # noqa: E402
from scripts.pc.latency_capture import (  # noqa: E402
    ColdStartTtiCaptureSession,
    D2ReferenceSettings,
    D2WorkloadSettings,
    D2Detection,
    LatencyCaptureError,
    PcD2Capture,
    PcD2Settings,
    capture_d2_latency,
    load_d2_reference_settings,
    load_d2_workload_settings,
    start_cold_start_tti_capture,
)
from scripts.pc.window_capture import (  # noqa: E402
    WindowCaptureError,
    client_rect_on_screen,
    find_main_window,
    make_window_topmost,
    move_window_client_to,
    resize_window_client_to,
)
from scripts.pc.storage_probe import (  # noqa: E402
    StorageProbeError,
    StorageProbeResult,
    probe_storage,
)
from scripts.report.schema import (  # noqa: E402
    SchemaValidationError,
    SUITE_NAME,
    SPEC_VERSION,
    validate_run_meta,
    validate_summary_metrics,
)

PLATFORM_GROUP = "pc"
PC_WORKLOADS = frozenset({"S1", "S2", "S3a", "S3b"})
CACHE_STATES = frozenset({"cold", "warm"})
EXECUTION_ORDER_INTERLEAVED = "interleaved_abba"
RUN_PROFILE_ROUNDS: dict[str, dict[str, int]] = {
    "probe": {"S1": 1, "S2": 1, "S3a": 1, "S3b": 1},
    "fast": {"S1": 3, "S2": 3, "S3a": 2, "S3b": 2},
    "release": {"S1": 5, "S2": 5, "S3a": 3, "S3b": 3},
}
DEFAULT_ROUNDS = 3
DEFAULT_FOCUS_LOSS_MIN_FPS_RATIO = 0.80
DEFAULT_MAX_FOCUS_LOSS_RETRIES = 1
DEFAULT_MAX_CONSECUTIVE_FAILURES = 2
DEFAULT_COOLDOWN_SECONDS = 5.0
MB_DIVISOR = 1024 * 1024
PRESENTMON_TRIM_PADDING_SECONDS = 3.0
PRESENTMON_STARTUP_WAIT_SECONDS = 1.0
PRESENTMON_TIMED_STOP_MARGIN_SECONDS = 10.0
D2_WINDOW_TIMEOUT_SECONDS = 60.0
PROCESS_SAMPLE_INTERVAL_SECONDS = 1.0
MIN_PROCESS_SAMPLE_WALL_DELTA_SECONDS = 0.25
TARGET_TERMINATE_GRACE_SECONDS = 5.0
PRESENTMON_EXIT_GRACE_SECONDS = 30.0
# Give the last ETW buffer flush a chance to land before terminating the target.
PRESENTMON_FLUSH_BUFFER_SECONDS = 0.5
# If PresentMon's own --timed deadline is within this window, wait for the clean
# timed exit (which flushes the CSV) instead of forcing the ETW session down.
PRESENTMON_NATURAL_WAIT_CAP_SECONDS = 20.0
TYPEPERF_EXIT_GRACE_SECONDS = 5.0
ETW_SESSION_PREFIX = "ImoutoBench_"
DEFAULT_PRESENTMON_LOST_ETW_EVENTS_LIMIT = 0
PRESENTMON_LOST_ETW_PATTERN = re.compile(
    r"\bwarning:\s*(\d+)\s+ETW\s+events?\s+(?:were|was)\s+lost\.?",
    re.IGNORECASE,
)
CAPTURE_STATE_FILENAME = "capture_state.json"
ANALYSIS_REQUEST_FILENAME = "analysis_request.json"
ANALYSIS_RESULT_FILENAME = "analysis_result.json"
ANALYSIS_WORKER_LOG_FILENAME = "analysis_worker.log"
ANALYSIS_WORKER_SCHEMA_VERSION = 1
ANALYSIS_WORKER_TIMEOUT_SECONDS = 300.0


class PcBenchError(RuntimeError):
    pass


class PreflightError(PcBenchError):
    pass


class FocusLossError(PcBenchError):
    """Raised when a steady-state PC run exhibits severe low FPS."""

    def __init__(
        self,
        message: str,
        *,
        run_dir: Path | None = None,
        output_root: Path | None = None,
    ) -> None:
        super().__init__(message)
        self.run_dir = run_dir
        self.output_root = output_root


class MetadataCollectionError(PcBenchError):
    pass


class VramProbeError(PcBenchError):
    pass


@dataclass(frozen=True)
class PcTarget:
    engine_id: str
    display_name: str
    engine_version: str
    executable_path: Path
    process_name: str
    install_dir: Path
    package_path: Path | None
    launch_args: tuple[str, ...]
    save_excludes: tuple[str, ...]
    d2_reference_overrides: dict[str, D2ReferenceSettings]
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class PcWorkload:
    workload_id: str
    save_entry: str
    sample_seconds: float
    capture_seconds: float
    launch_args: tuple[str, ...]
    prepare_script: Path | None
    workload_script: Path | None
    d2: D2WorkloadSettings | None


@dataclass(frozen=True)
class PcBenchConfig:
    source_path: Path
    digest: str
    presentmon_cli_path: Path
    presentmon_version_pin: str | None
    target_fps: float | None
    presentmon_lost_etw_events_limit: int
    window_width: int
    window_height: int
    window_mode: str
    targets: dict[str, PcTarget]
    workloads: dict[str, PcWorkload]
    vram_counter_path: str | None


@dataclass(frozen=True)
class RuntimeContext:
    presentmon_version: str
    device: dict[str, Any]
    storage: StorageProbeResult


@dataclass(frozen=True)
class ProcessTreeSample:
    elapsed_seconds: float
    timestamp_utc: str
    pids: tuple[int, ...]
    private_working_set_mb: float
    commit_size_mb: float
    normalized_cpu_pct: float
    private_bytes_mb: float | None = None


def check_steady_state_focus_loss(
    workload_id: str,
    avg_fps: float,
    target_fps: float,
    min_fps_ratio: float,
) -> tuple[bool, float]:
    if not math.isfinite(target_fps) or target_fps <= 0.0:
        raise ValueError("target_fps must be finite and > 0")
    if not math.isfinite(min_fps_ratio) or not 0.0 <= min_fps_ratio <= 1.0:
        raise ValueError("min_fps_ratio must be finite and within [0, 1]")
    if not math.isfinite(avg_fps) or avg_fps < 0.0:
        raise ValueError("avg_fps must be finite and >= 0")
    expected_min_fps = target_fps * min_fps_ratio
    is_rejected = (
        workload_id in {"S2", "S3a", "S3b"}
        and min_fps_ratio > 0.0
        and avg_fps < expected_min_fps
    )
    return is_rejected, expected_min_fps


def _resolve_config_path(base_dir: Path, value: str) -> Path:
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    return candidate.resolve()


def _require_string(
    data: Mapping[str, Any], key: str, context: str, *, allow_empty: bool = False
) -> str:
    value = data.get(key)
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise PcBenchError(f"{context}.{key} must be a non-empty string")
    return value


def _optional_string(
    data: Mapping[str, Any], key: str, context: str
) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise PcBenchError(f"{context}.{key} must be a non-empty string or null")
    return value


def _positive_number(
    value: Any, context: str, *, minimum_exclusive: float = 0.0
) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(float(value))
        or float(value) <= minimum_exclusive
    ):
        raise PcBenchError(
            f"{context} must be a finite number > {minimum_exclusive:g}"
        )
    return float(value)


def resolve_target_fps(
    requested: float | None, configured: float | None = None
) -> float:
    if requested is not None:
        candidate: Any = requested
        source = "--target-fps"
    elif configured is not None:
        candidate = configured
        source = "config.target_fps"
    else:
        return DEFAULT_TARGET_FPS
    if (
        isinstance(candidate, bool)
        or not isinstance(candidate, (int, float))
        or not math.isfinite(float(candidate))
        or float(candidate) <= 0.0
    ):
        raise PcBenchError(
            f"{source} must provide a finite target_fps > 0 "
            "for target-normalized jank"
        )
    return float(candidate)


def _positive_integer(value: Any, context: str) -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or value <= 0
    ):
        raise PcBenchError(f"{context} must be an integer > 0")
    return value


def _nonnegative_integer(value: Any, context: str) -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or value < 0
    ):
        raise PcBenchError(f"{context} must be an integer >= 0")
    return value


def _string_list(data: Mapping[str, Any], key: str, context: str) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or any(
        not isinstance(item, str) for item in value
    ):
        raise PcBenchError(f"{context}.{key} must be an array of strings")
    return tuple(value)


def _env_map(data: Mapping[str, Any], key: str, context: str) -> dict[str, str]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise PcBenchError(
            f"{context}.{key} must be an object mapping strings to strings"
        )
    env: dict[str, str] = {}
    for env_key, env_value in value.items():
        if not isinstance(env_key, str) or not env_key.strip():
            raise PcBenchError(
                f"{context}.{key} keys must be non-empty strings"
            )
        if not isinstance(env_value, str):
            raise PcBenchError(
                f"{context}.{key}.{env_key} must be a string"
            )
        env[env_key] = env_value
    return env


def _load_target(base_dir: Path, raw: Any, index: int) -> PcTarget:
    context = f"targets[{index}]"
    if not isinstance(raw, dict):
        raise PcBenchError(f"{context} must be an object")
    engine_id = _require_string(raw, "engine_id", context)
    display_name = str(raw.get("display_name") or engine_id)
    engine_version = _require_string(raw, "engine_version", context)
    executable_path = _resolve_config_path(
        base_dir, _require_string(raw, "executable_path", context)
    )
    process_name = _require_string(raw, "process_name", context)
    install_dir = _resolve_config_path(
        base_dir, _require_string(raw, "install_dir", context)
    )
    raw_package = raw.get("package_path")
    if raw_package is None:
        package_path = None
    elif isinstance(raw_package, str) and raw_package.strip():
        package_path = _resolve_config_path(base_dir, raw_package)
    else:
        raise PcBenchError(
            f"{context}.package_path must be a non-empty string or null"
        )
    return PcTarget(
        engine_id=engine_id,
        display_name=display_name,
        engine_version=engine_version,
        executable_path=executable_path,
        process_name=process_name,
        install_dir=install_dir,
        package_path=package_path,
        launch_args=_string_list(raw, "launch_args", context),
        save_excludes=_string_list(raw, "save_excludes", context),
        d2_reference_overrides=_load_d2_reference_overrides(
            base_dir, raw.get("d2_reference_overrides"), context
        ),
        env=_env_map(raw, "env", context),
    )


def target_environment(target: PcTarget) -> dict[str, str]:
    """Build the child process environment with per-target overrides."""
    return os.environ | target.env


def _load_d2_reference_overrides(
    base_dir: Path, raw: Any, context: str
) -> dict[str, D2ReferenceSettings]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PcBenchError(f"{context}.d2_reference_overrides must be an object")
    overrides: dict[str, D2ReferenceSettings] = {}
    for workload_id, item in raw.items():
        if workload_id not in PC_WORKLOADS:
            raise PcBenchError(
                f"{context}.d2_reference_overrides has unsupported "
                f"workload_id {workload_id!r}"
            )
        settings = load_d2_reference_settings(
            item,
            f"{context}.d2_reference_overrides.{workload_id}",
            base_dir,
        )
        if settings is None:
            raise PcBenchError(
                f"{context}.d2_reference_overrides.{workload_id} must be an object"
            )
        overrides[workload_id] = settings
    return overrides


def _resolve_optional_path(
    base_dir: Path, data: Mapping[str, Any], key: str, context: str
) -> Path | None:
    value = _optional_string(data, key, context)
    if value is None:
        return None
    return _resolve_config_path(base_dir, value)


def _load_workload(base_dir: Path, raw: Any, index: int) -> PcWorkload:
    context = f"workloads[{index}]"
    if not isinstance(raw, dict):
        raise PcBenchError(f"{context} must be an object")
    workload_id = _require_string(raw, "workload_id", context)
    if workload_id not in PC_WORKLOADS:
        raise PcBenchError(
            f"{context}.workload_id must be one of {', '.join(sorted(PC_WORKLOADS))}"
        )
    save_entry = _require_string(raw, "save_entry", context)
    sample_seconds = _positive_number(
        raw.get("sample_seconds"), f"{context}.sample_seconds"
    )
    raw_capture = raw.get("capture_seconds")
    capture_seconds = (
        _positive_number(raw_capture, f"{context}.capture_seconds")
        if raw_capture is not None
        else sample_seconds + 2.0 * PRESENTMON_TRIM_PADDING_SECONDS
    )
    if capture_seconds <= 2.0 * PRESENTMON_TRIM_PADDING_SECONDS:
        raise PcBenchError(
            f"{context}.capture_seconds must exceed both PresentMon trim margins "
            f"({2.0 * PRESENTMON_TRIM_PADDING_SECONDS:g}s)"
        )
    return PcWorkload(
        workload_id=workload_id,
        save_entry=save_entry,
        sample_seconds=sample_seconds,
        capture_seconds=capture_seconds,
        launch_args=_string_list(raw, "launch_args", context),
        prepare_script=_resolve_optional_path(
            base_dir, raw, "prepare_script", context
        ),
        workload_script=_resolve_optional_path(
            base_dir, raw, "workload_script", context
        ),
        d2=load_d2_workload_settings(
            raw.get("d2"), f"{context}.d2"
        ),
    )


def load_pc_config(path: str | Path) -> PcBenchConfig:
    config_path = Path(path).resolve()
    try:
        raw_bytes = config_path.read_bytes()
        config = json.loads(raw_bytes.decode("utf-8-sig"))
    except OSError as exc:
        raise PcBenchError(f"cannot read PC config {config_path}: {exc}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PcBenchError(f"invalid PC config JSON {config_path}: {exc}") from exc
    if not isinstance(config, dict):
        raise PcBenchError("PC config root must be an object")
    if config.get("suite") != SUITE_NAME or config.get("spec_version") != SPEC_VERSION:
        raise PcBenchError(
            f"PC config must declare suite={SUITE_NAME!r} and "
            f"spec_version={SPEC_VERSION!r}"
        )

    base_dir = config_path.parent
    presentmon_cli_path = _resolve_config_path(
        base_dir, _require_string(config, "presentmon_cli_path", "root")
    )
    presentmon_version_pin = _optional_string(
        config, "presentmon_version", "root"
    )
    target_fps = (
        _positive_number(config["target_fps"], "root.target_fps")
        if "target_fps" in config
        else None
    )
    presentmon_lost_etw_events_limit = _nonnegative_integer(
        config.get(
            "presentmon_lost_etw_events_limit",
            DEFAULT_PRESENTMON_LOST_ETW_EVENTS_LIMIT,
        ),
        "root.presentmon_lost_etw_events_limit",
    )
    vram_counter_path = _optional_string(config, "vram_counter_path", "root")
    window = config.get("window")
    if not isinstance(window, dict):
        raise PcBenchError("root.window must be an object")
    width = _positive_integer(window.get("width"), "window.width")
    height = _positive_integer(window.get("height"), "window.height")
    mode = _require_string(window, "mode", "window")

    raw_targets = config.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise PcBenchError("root.targets must be a non-empty array")
    targets: dict[str, PcTarget] = {}
    for index, raw_target in enumerate(raw_targets):
        target = _load_target(base_dir, raw_target, index)
        if target.engine_id in targets:
            raise PcBenchError(f"duplicate target engine_id {target.engine_id!r}")
        targets[target.engine_id] = target

    raw_workloads = config.get("workloads")
    if not isinstance(raw_workloads, list) or not raw_workloads:
        raise PcBenchError("root.workloads must be a non-empty array")
    workloads: dict[str, PcWorkload] = {}
    for index, raw_workload in enumerate(raw_workloads):
        workload = _load_workload(base_dir, raw_workload, index)
        if workload.workload_id in workloads:
            raise PcBenchError(
                f"duplicate workload_id {workload.workload_id!r}"
            )
        workloads[workload.workload_id] = workload

    return PcBenchConfig(
        source_path=config_path,
        digest=hashlib.sha256(raw_bytes).hexdigest(),
        presentmon_cli_path=presentmon_cli_path,
        presentmon_version_pin=presentmon_version_pin,
        target_fps=target_fps,
        presentmon_lost_etw_events_limit=presentmon_lost_etw_events_limit,
        window_width=width,
        window_height=height,
        window_mode=mode,
        targets=targets,
        workloads=workloads,
        vram_counter_path=vram_counter_path,
    )


def is_windows_admin(os_name: str | None = None) -> bool:
    actual_os = os.name if os_name is None else os_name
    if actual_os != "nt":
        return False
    try:
        shell32 = load_windows_dll("shell32")
        is_user_an_admin = shell32.IsUserAnAdmin
        is_user_an_admin.argtypes = []
        is_user_an_admin.restype = ctypes.c_bool
        return bool(is_user_an_admin())
    except (AttributeError, OSError):
        return False


def check_runtime_preconditions(
    presentmon_cli_path: Path,
    executable_path: Path,
    *,
    administrative: bool | None = None,
    os_name: str | None = None,
) -> None:
    actual_os = os.name if os_name is None else os_name
    if actual_os != "nt":
        raise PreflightError("PC collection requires Windows x64")
    admin = is_windows_admin(actual_os) if administrative is None else administrative
    if not admin:
        raise PreflightError(
            "administrator privileges are required for PresentMon ETW capture; "
            "rerun from an elevated terminal"
        )
    if not presentmon_cli_path.is_file():
        raise PreflightError(
            f"PresentMon CLI not found: {presentmon_cli_path}"
        )
    if not executable_path.is_file():
        raise PreflightError(
            f"target executable not found: {executable_path}"
        )


def find_running_target_processes(
    process_names: Sequence[str],
) -> list[tuple[int, str]]:
    normalized_names = {
        name.strip().casefold()
        for name in process_names
        if isinstance(name, str) and name.strip()
    }
    if not normalized_names:
        return []

    matches: list[tuple[int, str]] = []
    for process in psutil.process_iter(["pid", "name"]):
        try:
            info = process.info
            name = info.get("name")
            pid = info.get("pid")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if (
            isinstance(name, str)
            and name.casefold() in normalized_names
            and isinstance(pid, int)
        ):
            matches.append((pid, name))
    matches.sort(key=lambda item: (item[1].casefold(), item[0]))
    if matches:
        details = ", ".join(f"PID {pid} ({name})" for pid, name in matches)
        raise PreflightError(
            "residual target process(es) already running: " + details
        )
    return []


def _is_ignored_preflight_subtree(relative_parent_parts: Sequence[str]) -> bool:
    return any(
        part.startswith("_quarantine") or part.startswith("_task_state")
        for part in relative_parent_parts
    )


def _parse_declared_target_fps(
    value: Any,
    *,
    path: Path,
    field_name: str,
) -> float | None:
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0.0
    ):
        raise PreflightError(
            f"invalid {field_name} in {path}: expected a finite number > 0"
        )
    return float(value)


def _existing_run_declared_target_fps(
    meta_path: Path,
    meta: Mapping[str, Any],
) -> float | None:
    collection = meta.get("collection")
    meta_fps: float | None = None
    if isinstance(collection, Mapping):
        meta_fps = _parse_declared_target_fps(
            collection.get("presentmon_target_fps"),
            path=meta_path,
            field_name="collection.presentmon_target_fps",
        )
    if meta_fps is not None:
        return meta_fps

    summary_path = meta_path.parent / "summary_metrics.json"
    if not summary_path.is_file():
        return None
    try:
        with summary_path.open("r", encoding="utf-8-sig") as handle:
            summary = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise PreflightError(
            f"cannot parse existing summary while checking target FPS: "
            f"{summary_path}: {exc}"
        ) from exc
    if not isinstance(summary, Mapping):
        raise PreflightError(
            f"existing summary is not a JSON object: {summary_path}"
        )
    frame_pacing = summary.get("frame_pacing")
    if not isinstance(frame_pacing, Mapping):
        return None
    return _parse_declared_target_fps(
        frame_pacing.get("target_fps"),
        path=summary_path,
        field_name="frame_pacing.target_fps",
    )


def check_batch_target_fps_consistency(
    output_root: Path,
    *,
    target_fps: float,
    engine_ids: Sequence[str] | None = None,
) -> None:
    if not math.isfinite(target_fps) or target_fps <= 0.0:
        raise ValueError("target_fps must be finite and > 0")
    root = output_root.resolve()
    if not root.exists():
        return
    if not root.is_dir():
        raise PreflightError(f"output_root is not a directory: {root}")

    allowed_engines = set(engine_ids) if engine_ids is not None else None
    for meta_path in sorted(
        root.rglob("run_meta.json"),
        key=lambda path: str(path).casefold(),
    ):
        relative_parent_parts = meta_path.relative_to(root).parts[:-1]
        if _is_ignored_preflight_subtree(relative_parent_parts):
            continue
        try:
            with meta_path.open("r", encoding="utf-8-sig") as handle:
                meta = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise PreflightError(
                f"cannot parse existing run_meta.json: {meta_path}: {exc}; "
                "remove or quarantine the damaged run before continuing"
            ) from exc
        if not isinstance(meta, Mapping):
            raise PreflightError(
                f"existing run_meta.json is not a JSON object: {meta_path}"
            )
        if meta.get("platform_group") not in (None, PLATFORM_GROUP):
            continue
        engine_id = meta.get("engine_id")
        if (
            allowed_engines is not None
            and isinstance(engine_id, str)
            and engine_id not in allowed_engines
        ):
            continue
        existing_fps = _existing_run_declared_target_fps(meta_path, meta)
        if existing_fps is None:
            continue
        if abs(existing_fps - target_fps) > 1e-6:
            run_id = str(meta.get("run_id") or meta_path.parent.name)
            raise PreflightError(
                f"output_root contains target_fps={existing_fps:g} in run "
                f"{run_id!r}, conflicting with requested target_fps="
                f"{target_fps:g}; choose a different --output-root"
            )


def _run_powershell_json(script: str, timeout_seconds: float = 20.0) -> Any:
    try:
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MetadataCollectionError(
            f"Windows metadata query failed: {exc}"
        ) from exc
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise MetadataCollectionError(
            f"Windows metadata query exited {completed.returncode}: {detail}"
        )
    try:
        return json.loads(completed.stdout.lstrip("\ufeff").strip())
    except json.JSONDecodeError as exc:
        raise MetadataCollectionError(
            f"Windows metadata query returned invalid JSON: {exc}"
        ) from exc


def detect_presentmon_version(presentmon_cli_path: Path) -> str:
    script = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
        "$v=(Get-Item -LiteralPath $env:IMB_PRESENTMON).VersionInfo;"
        "[pscustomobject]@{file=$v.FileVersion;product=$v.ProductVersion}"
        "|ConvertTo-Json -Compress"
    )
    environment = dict(os.environ)
    environment["IMB_PRESENTMON"] = str(presentmon_cli_path)
    try:
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
            check=False,
            env=environment,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        completed = None

    candidates: list[str] = []
    if completed is not None and completed.returncode == 0:
        try:
            version_info = json.loads(completed.stdout.lstrip("\ufeff").strip())
            candidates.extend(
                str(version_info.get(key) or "")
                for key in ("file", "product")
            )
        except (json.JSONDecodeError, AttributeError):
            pass
    candidates.append(presentmon_cli_path.name)
    for candidate in candidates:
        match = re.search(r"(?i)(?:presentmon[-_ ]?v?)?(\d+\.\d+(?:\.\d+){0,2})", candidate)
        if match is not None:
            return match.group(1)
    raise PreflightError(
        "cannot determine PresentMon version from executable metadata or filename"
    )


def _enable_dpi_awareness() -> None:
    try:
        user32 = load_windows_dll("user32")
        set_awareness_context = user32.SetProcessDpiAwarenessContext
        set_awareness_context.argtypes = [ctypes.c_void_p]
        set_awareness_context.restype = ctypes.c_bool
        if set_awareness_context(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError):
        pass

    try:
        shcore = load_windows_dll("shcore")
        set_awareness = shcore.SetProcessDpiAwareness
        set_awareness.argtypes = [ctypes.c_int]
        set_awareness.restype = ctypes.c_long
        set_awareness(2)
    except (AttributeError, OSError):
        pass


def _desktop_display_metrics() -> tuple[str, float]:
    _enable_dpi_awareness()
    user32 = load_windows_dll("user32")
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    width = int(user32.GetSystemMetrics(0))
    height = int(user32.GetSystemMetrics(1))
    if width <= 0 or height <= 0:
        raise MetadataCollectionError("Windows returned an invalid desktop resolution")

    dpi = 0
    try:
        get_dpi_for_system = user32.GetDpiForSystem
        get_dpi_for_system.argtypes = []
        get_dpi_for_system.restype = ctypes.c_uint
        dpi = int(get_dpi_for_system())
    except (AttributeError, OSError):
        dpi = 0
    if dpi <= 0:
        device_context = None
        try:
            user32.GetDC.argtypes = [ctypes.c_void_p]
            user32.GetDC.restype = ctypes.c_void_p
            user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            user32.ReleaseDC.restype = ctypes.c_int
            gdi32 = load_windows_dll("gdi32")
            gdi32.GetDeviceCaps.argtypes = [ctypes.c_void_p, ctypes.c_int]
            gdi32.GetDeviceCaps.restype = ctypes.c_int
            device_context = user32.GetDC(None)
            if device_context:
                dpi = int(gdi32.GetDeviceCaps(device_context, 88))
        except (AttributeError, OSError):
            dpi = 0
        finally:
            if device_context:
                user32.ReleaseDC(None, device_context)
    if dpi <= 0:
        raise MetadataCollectionError("cannot determine Windows display scaling")
    return f"{width}x{height}", 100.0 * dpi / 96.0


class _DevMode(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", ctypes.c_wchar * 32),
        ("dmSpecVersion", ctypes.c_ushort),
        ("dmDriverVersion", ctypes.c_ushort),
        ("dmSize", ctypes.c_ushort),
        ("dmDriverExtra", ctypes.c_ushort),
        ("dmFields", ctypes.c_uint32),
        ("dmPositionX", ctypes.c_long),
        ("dmPositionY", ctypes.c_long),
        ("dmDisplayOrientation", ctypes.c_long),
        ("dmDisplayFixedOutput", ctypes.c_long),
        ("dmScale", ctypes.c_long),
        ("dmBitsPerPel", ctypes.c_long),
        ("dmPelsWidth", ctypes.c_long),
        ("dmPelsHeight", ctypes.c_long),
        ("dmDisplayFlags", ctypes.c_long),
        ("dmDisplayFrequency", ctypes.c_long),
        ("dmICMMethod", ctypes.c_long),
        ("dmICMIntent", ctypes.c_long),
        ("dmMediaType", ctypes.c_long),
        ("dmDitherType", ctypes.c_long),
        ("dmReserved1", ctypes.c_long),
        ("dmReserved2", ctypes.c_long),
        ("dmPanningWidth", ctypes.c_long),
        ("dmPanningHeight", ctypes.c_long),
        ("dmDisplayFlagsEx", ctypes.c_long),
    ]


def _primary_display_refresh_hz() -> float | None:
    """Read the refresh rate of the display the benchmark actually runs on."""
    user32 = load_windows_dll("user32")
    try:
        user32.EnumDisplaySettingsW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.POINTER(_DevMode),
        ]
        user32.EnumDisplaySettingsW.restype = ctypes.c_bool
        mode = _DevMode()
        mode.dmSize = ctypes.sizeof(_DevMode)
        if not user32.EnumDisplaySettingsW(None, 0, ctypes.byref(mode)):
            return None
        frequency = float(mode.dmDisplayFrequency)
        if not math.isfinite(frequency) or frequency <= 0.0:
            return None
        return frequency
    except (AttributeError, OSError, ValueError):
        return None


VIRTUAL_DISPLAY_MARKERS = (
    "virtual display",
    "indirect display",
    "remote display",
    "basic display adapter",
    "basic render driver",
    "microsoft basic",
    "gameviewer",
)


def _split_display_adapters(
    gpu_rows: Sequence[Mapping[str, Any]],
) -> tuple[list[str], list[str]]:
    """Separate physical adapters from virtual/remote display adapters."""
    physical: list[str] = []
    virtual: list[str] = []
    for item in gpu_rows:
        name = str(item.get("Name") or "").strip()
        if not name:
            continue
        lowered = name.casefold()
        if any(marker in lowered for marker in VIRTUAL_DISPLAY_MARKERS):
            virtual.append(name)
        else:
            physical.append(name)
    return physical, virtual


def collect_pc_metadata(presentmon_version: str) -> dict[str, Any]:
    script = r"""
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8
$ErrorActionPreference='Stop'
$cpu=Get-CimInstance Win32_Processor | Select-Object -First 1 Name,NumberOfCores,NumberOfLogicalProcessors
$cs=Get-CimInstance Win32_ComputerSystem | Select-Object -First 1 Manufacturer,Model
$os=Get-CimInstance Win32_OperatingSystem | Select-Object -First 1 Caption,Version,BuildNumber
$gpus=@(Get-CimInstance Win32_VideoController | ForEach-Object {
  [pscustomobject]@{
    Name=$_.Name
    DriverVersion=$_.DriverVersion
    Width=$_.CurrentHorizontalResolution
    Height=$_.CurrentVerticalResolution
    RefreshRate=$_.CurrentRefreshRate
  }
})
[pscustomobject]@{
  cpu=$cpu
  computer=$cs
  os=$os
  gpus=$gpus
} | ConvertTo-Json -Depth 6 -Compress
"""
    raw = _run_powershell_json(script)
    if not isinstance(raw, dict):
        raise MetadataCollectionError("Windows metadata payload is not an object")
    cpu = raw.get("cpu")
    computer = raw.get("computer")
    operating_system = raw.get("os")
    gpus = raw.get("gpus")
    if not isinstance(cpu, dict) or not isinstance(computer, dict):
        raise MetadataCollectionError("Windows CPU/computer metadata is incomplete")
    if not isinstance(operating_system, dict):
        raise MetadataCollectionError("Windows OS metadata is incomplete")
    if isinstance(gpus, dict):
        gpu_rows = [gpus]
    elif isinstance(gpus, list):
        gpu_rows = [item for item in gpus if isinstance(item, dict)]
    else:
        gpu_rows = []
    if not gpu_rows:
        raise MetadataCollectionError("Windows GPU metadata is unavailable")

    cpu_name = str(cpu.get("Name") or "").strip()
    physical_gpu_names, virtual_gpu_names = _split_display_adapters(gpu_rows)
    gpu_names = physical_gpu_names or [
        str(item.get("Name") or "").strip()
        for item in gpu_rows
        if str(item.get("Name") or "").strip()
    ]
    if not cpu_name or not gpu_names:
        raise MetadataCollectionError("Windows CPU or GPU name is unavailable")
    refresh_candidates = [
        float(item["RefreshRate"])
        for item in gpu_rows
        if isinstance(item.get("RefreshRate"), (int, float))
        and float(item["RefreshRate"]) > 0.0
    ]
    if not refresh_candidates:
        raise MetadataCollectionError("Windows display refresh rate is unavailable")
    resolution, scale_pct = _desktop_display_metrics()
    desktop_refresh_hz = _primary_display_refresh_hz()

    manufacturer = str(computer.get("Manufacturer") or "").strip()
    model = str(computer.get("Model") or "").strip()
    device_model = " ".join(part for part in (manufacturer, model) if part)
    os_caption = str(operating_system.get("Caption") or "").strip()
    os_version = str(operating_system.get("Version") or "").strip()
    os_build = str(operating_system.get("BuildNumber") or "").strip()
    os_label = " ".join(
        part for part in (os_caption, os_version, f"build {os_build}".strip()) if part
    )
    primary_gpu = next(
        (
            item
            for item in gpu_rows
            if str(item.get("Name") or "").strip() in physical_gpu_names
            or not physical_gpu_names
            if isinstance(item.get("Width"), (int, float))
            and isinstance(item.get("Height"), (int, float))
            and float(item["Width"]) > 0.0
            and float(item["Height"]) > 0.0
        ),
        gpu_rows[0],
    )
    driver_version = str(primary_gpu.get("DriverVersion") or "").strip() or None
    ram_gb = psutil.virtual_memory().total / (1024.0**3)

    if not device_model or not os_label:
        raise MetadataCollectionError("Windows model or OS metadata is incomplete")
    return {
        "model": device_model,
        "soc_or_cpu": cpu_name,
        "gpu": ", ".join(dict.fromkeys(gpu_names)),
        "virtual_display_adapters": list(dict.fromkeys(virtual_gpu_names)),
        "ram_gb": round(ram_gb, 2),
        "os_version": os_label,
        "webview_version": None,
        "display_resolution": resolution,
        "refresh_rate_hz": (
            desktop_refresh_hz
            if desktop_refresh_hz is not None
            else max(refresh_candidates)
        ),
        "brightness_pct": None,
        "display_scale_pct": round(scale_pct, 2),
        "gpu_driver_version": driver_version,
        "presentmon_version": presentmon_version,
    }


_SHARED0_PAGE_SIZE = mmap.PAGESIZE
_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
_MEMORY_WORKING_SET_INFORMATION_CLASS = 1
_PROCESS_QUERY_INFORMATION = 0x0400


def _private_working_set_pages_from_words(words: Sequence[int]) -> int:
    # MEMORY_WORKING_SET_BLOCK: Protection:5, ShareCount:3, Shared:1, ...
    # Count only Shared == 0 pages (Task Manager private working set / PDH Working Set - Private).
    # psutil 6.1.1 uss uses (!Shared || ShareCount <= 1), which includes shareable pages with ShareCount == 1.
    return sum(1 for word in words if not ((int(word) >> 8) & 1))


def _private_working_set_bytes(pid: int) -> int:
    kernel32 = load_windows_dll("kernel32")
    ntdll = load_windows_dll("ntdll")
    kernel32.OpenProcess.argtypes = [
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_ulong,
    ]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    ntdll.NtQueryVirtualMemory.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    ntdll.NtQueryVirtualMemory.restype = ctypes.c_long

    handle = kernel32.OpenProcess(_PROCESS_QUERY_INFORMATION, 0, int(pid))
    if not handle:
        if not psutil.pid_exists(pid):
            raise psutil.NoSuchProcess(pid)
        raise PcBenchError(
            f"OpenProcess failed for pid {pid} (error {ctypes.get_last_error()})"
        )
    try:
        size = 4 * 1024 * 1024
        buf = None
        for _ in range(6):
            buf = ctypes.create_string_buffer(size)
            ret_len = ctypes.c_size_t(0)
            status = ntdll.NtQueryVirtualMemory(
                handle,
                None,
                _MEMORY_WORKING_SET_INFORMATION_CLASS,
                buf,
                size,
                ctypes.byref(ret_len),
            ) & 0xFFFFFFFF
            if status == 0:
                break
            if status != _STATUS_INFO_LENGTH_MISMATCH:
                raise PcBenchError(
                    f"NtQueryVirtualMemory working set failed for pid {pid} "
                    f"(NTSTATUS 0x{status:08X})"
                )
            size *= 2
        else:
            raise PcBenchError(
                f"NtQueryVirtualMemory working set buffer too large for pid {pid}"
            )

        raw = buf.raw
        num_entries = int.from_bytes(raw[:8], "little")
        if num_entries <= 0 or 8 + num_entries * 8 > len(raw):
            raise PcBenchError(
                f"invalid working set entry count {num_entries} for pid {pid}"
            )
        words = struct.unpack_from(f"<{num_entries}Q", raw, 8)
        pages = _private_working_set_pages_from_words(words)
        return pages * _SHARED0_PAGE_SIZE
    finally:
        kernel32.CloseHandle(handle)


class ProcessTreeSampler:
    def __init__(self, root_pid: int) -> None:
        self.root_pid = root_pid
        self.logical_cpu_count = psutil.cpu_count(logical=True)
        if not self.logical_cpu_count or self.logical_cpu_count <= 0:
            raise PcBenchError("cannot determine logical CPU count")
        self._previous_wall = time.monotonic()
        self._previous_cpu_seconds: dict[int, float] = {}

    def _snapshot_processes(self) -> list[psutil.Process]:
        try:
            root = psutil.Process(self.root_pid)
            children = root.children(recursive=True)
        except psutil.NoSuchProcess as exc:
            raise PcBenchError(
                f"target process {self.root_pid} exited before sampling completed"
            ) from exc
        except psutil.AccessDenied as exc:
            raise PcBenchError(
                f"access denied while enumerating target process tree: {exc}"
            ) from exc
        processes = [root, *children]
        unique: dict[int, psutil.Process] = {}
        for process in processes:
            unique[process.pid] = process
        return list(unique.values())

    def prime(self) -> tuple[int, ...]:
        processes = self._snapshot_processes()
        self._previous_cpu_seconds = {}
        for process in processes:
            try:
                cpu_times = process.cpu_times()
                self._previous_cpu_seconds[process.pid] = float(
                    cpu_times.user + cpu_times.system
                )
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied as exc:
                raise PcBenchError(
                    f"access denied while priming CPU sampling: {exc}"
                ) from exc
        self._previous_wall = time.monotonic()
        return tuple(sorted(self._previous_cpu_seconds))

    def sample(self, elapsed_seconds: float) -> ProcessTreeSample:
        now = time.monotonic()
        wall_delta = now - self._previous_wall
        if wall_delta < MIN_PROCESS_SAMPLE_WALL_DELTA_SECONDS:
            raise PcBenchError(
                "process tree samples must be at least "
                f"{MIN_PROCESS_SAMPLE_WALL_DELTA_SECONDS:g}s apart"
            )
        processes = self._snapshot_processes()
        pws_bytes_total = 0
        private_bytes_total = 0
        commit_bytes = 0
        cpu_seconds = 0.0
        current_cpu_seconds: dict[int, float] = {}
        pids: list[int] = []

        for process in processes:
            try:
                memory = process.memory_full_info()
            except psutil.NoSuchProcess:
                continue
            except Exception as exc:
                raise PcBenchError(
                    f"cannot read memory_full_info for process {process.pid}: {exc}"
                ) from exc
            try:
                # memory.private is PrivateUsage commit; private_working_set_mb uses Shared==0 resident pages.
                private_value = getattr(memory, "private", None)
                commit_value = getattr(memory, "pagefile", None)
                if private_value is None or commit_value is None:
                    raise PcBenchError(
                        "psutil memory_full_info did not expose private bytes or commit size"
                    )
                pws_value = _private_working_set_bytes(process.pid)
                cpu_times = process.cpu_times()
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied as exc:
                raise PcBenchError(
                    f"access denied while reading process {process.pid}: {exc}"
                ) from exc
            pids.append(process.pid)
            pws_bytes_total += int(pws_value)
            private_bytes_total += int(private_value)
            commit_bytes += int(commit_value)
            current_cpu_seconds[process.pid] = float(
                cpu_times.user + cpu_times.system
            )
            previous_value = self._previous_cpu_seconds.get(process.pid)
            if previous_value is not None:
                cpu_seconds += max(
                    current_cpu_seconds[process.pid] - previous_value, 0.0
                )

        self._previous_cpu_seconds = current_cpu_seconds
        self._previous_wall = now
        normalized_cpu_pct = (
            100.0 * cpu_seconds / wall_delta / self.logical_cpu_count
        )
        return ProcessTreeSample(
            elapsed_seconds=elapsed_seconds,
            timestamp_utc=datetime.now(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
            pids=tuple(sorted(set(pids))),
            private_working_set_mb=pws_bytes_total / MB_DIVISOR,
            commit_size_mb=commit_bytes / MB_DIVISOR,
            normalized_cpu_pct=normalized_cpu_pct,
            private_bytes_mb=private_bytes_total / MB_DIVISOR,
        )


def _terminate_process_tree(
    process: subprocess.Popen[Any], grace_seconds: float
) -> None:
    targets: list[psutil.Process] = []
    try:
        root = psutil.Process(process.pid)
        targets = [root, *root.children(recursive=True)]
    except psutil.NoSuchProcess:
        pass
    except psutil.AccessDenied as exc:
        raise PcBenchError(
            f"access denied while stopping target process tree: {exc}"
        ) from exc

    for target in reversed(targets):
        try:
            target.terminate()
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied as exc:
            raise PcBenchError(
                f"access denied while terminating process {target.pid}: {exc}"
            ) from exc
    if targets:
        _, alive = psutil.wait_procs(targets, timeout=grace_seconds)
        for target in alive:
            try:
                target.kill()
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied as exc:
                raise PcBenchError(
                    f"access denied while killing process {target.pid}: {exc}"
                ) from exc
        _, still_alive = psutil.wait_procs(alive, timeout=grace_seconds)
        if still_alive:
            raise PcBenchError(
                "target process tree did not terminate: "
                + ", ".join(str(item.pid) for item in still_alive)
            )
    try:
        process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=grace_seconds)


def _stop_helper_process(
    process: subprocess.Popen[Any] | None,
    grace_seconds: float,
    name: str,
) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        process.wait(timeout=grace_seconds)
        raise PcBenchError(
            f"{name} did not exit within {grace_seconds:g}s"
        ) from exc


def _decode_text_bytes(raw: bytes) -> str:
    if raw.startswith(codecs.BOM_UTF16_LE):
        return raw[len(codecs.BOM_UTF16_LE) :].decode(
            "utf-16-le", errors="replace"
        )
    if raw.startswith(codecs.BOM_UTF16_BE):
        return raw[len(codecs.BOM_UTF16_BE) :].decode(
            "utf-16-be", errors="replace"
        )
    if raw.startswith(codecs.BOM_UTF8):
        return raw[len(codecs.BOM_UTF8) :].decode(
            "utf-8", errors="replace"
        )
    return raw.decode("utf-8", errors="replace")


def _read_text_file(path: Path) -> str:
    return _decode_text_bytes(path.read_bytes())


def _read_text_tail(path: Path, limit: int = 3000) -> str:
    try:
        text = _read_text_file(path)
    except OSError:
        return ""
    return text[-limit:].strip()


def count_presentmon_lost_etw_events(text: str) -> int:
    return sum(
        int(match.group(1))
        for match in PRESENTMON_LOST_ETW_PATTERN.finditer(text)
    )


def parse_presentmon_lost_etw_events(path: str | Path) -> int:
    log_path = Path(path)
    try:
        text = _read_text_file(log_path)
    except OSError as exc:
        raise PcBenchError(
            f"cannot read PresentMon log {log_path}: {exc}"
        ) from exc
    return count_presentmon_lost_etw_events(text)


def _enforce_presentmon_lost_etw_limit(
    presentmon_log: Path, max_lost_events: int
) -> int:
    lost_events = parse_presentmon_lost_etw_events(presentmon_log)
    if lost_events > max_lost_events:
        raise PcBenchError(
            f"PresentMon reported {lost_events} lost ETW event(s) "
            f"(presentmon_lost_etw_events={lost_events}), exceeding the "
            f"configured limit {max_lost_events}; capture rejected and "
            f"preserved at {presentmon_log.parent}"
        )
    return lost_events


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _quarantine_run_dir(run_dir: Path, output_root: Path) -> Path:
    quarantine_root = output_root / "_quarantine"
    quarantine_root.mkdir(parents=True, exist_ok=True)
    candidate = quarantine_root / run_dir.name
    suffix = 1
    while candidate.exists():
        candidate = quarantine_root / f"{run_dir.name}_{suffix}"
        suffix += 1
    shutil.move(str(run_dir), str(candidate))
    return candidate


def _utc_timestamp() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _artifact_descriptor(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise PcBenchError(f"required capture artifact is missing: {path}")
    return {
        "name": path.name,
        "size_bytes": path.stat().st_size,
        "sha256": _file_sha256(path),
    }


def _distribution_version(distribution: str) -> str | None:
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None


def _runtime_version_manifest() -> dict[str, Any]:
    windows_version: dict[str, Any] | None = None
    if os.name == "nt":
        version = sys.getwindowsversion()
        windows_version = {
            "major": version.major,
            "minor": version.minor,
            "build": version.build,
            "platform": version.platform,
            "service_pack_major": version.service_pack_major,
            "service_pack_minor": version.service_pack_minor,
            "suite_mask": version.suite_mask,
            "product_type": version.product_type,
        }
    return {
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "python_build": list(platform.python_build()),
        "platform": {
            "os_name": os.name,
            "sys_platform": sys.platform,
            "windows_version": windows_version,
        },
        "packages": {
            "numpy": _distribution_version("numpy"),
            "opencv-python": _distribution_version("opencv-python"),
            "psutil": _distribution_version("psutil"),
        },
    }


def _ensure_presentmon_csv_ready(
    presentmon_csv: Path, presentmon_log: Path
) -> None:
    """Validate that PresentMon flushed a non-empty CSV before we checkpoint.

    A forcefully stopped ETW session can leave ``presentmon.csv`` absent or header
    only. Failing here (with the PresentMon log tail) yields an actionable message
    instead of the generic "missing raw artifact(s)" from the manifest.
    """
    if not presentmon_csv.is_file() or presentmon_csv.stat().st_size == 0:
        detail = _read_text_tail(presentmon_log)
        raise PcBenchError(
            "presentmon.csv was not written before the capture was finalised; "
            f"presentmon.log tail: {detail}"
        )
    try:
        with presentmon_csv.open("r", encoding="utf-8", errors="replace") as handle:
            header = handle.readline().strip()
            first_data = handle.readline().strip()
    except OSError as exc:
        detail = _read_text_tail(presentmon_log)
        raise PcBenchError(
            f"cannot read presentmon.csv before checkpoint: {exc}; "
            f"presentmon.log tail: {detail}"
        ) from exc
    if not header or not first_data:
        detail = _read_text_tail(presentmon_log)
        raise PcBenchError(
            "presentmon.csv has no data rows before the capture was finalised; "
            f"presentmon.log tail: {detail}"
        )


def _raw_capture_manifest(run_dir: Path) -> dict[str, dict[str, Any]]:
    required = ("presentmon.csv", "presentmon.log", "process_samples.csv")
    missing = [name for name in required if not (run_dir / name).is_file()]
    if missing:
        raise PcBenchError(
            "cannot checkpoint completed capture; missing raw artifact(s): "
            + ", ".join(missing)
        )
    reserved = {
        CAPTURE_STATE_FILENAME,
        ANALYSIS_REQUEST_FILENAME,
        ANALYSIS_RESULT_FILENAME,
        ANALYSIS_WORKER_LOG_FILENAME,
        "run_meta.json",
        "summary_metrics.json",
    }
    files: dict[str, dict[str, Any]] = {}
    for path in sorted(run_dir.iterdir(), key=lambda item: item.name):
        if path.is_file() and path.name not in reserved:
            files[path.name] = _artifact_descriptor(path)
    return files


def _write_capture_checkpoint(
    *,
    run_dir: Path,
    run_id: str,
    timestamp_utc: str,
    engine_id: str,
    workload_id: str,
    round_index: int,
    cache_state: str,
    config_sha256: str,
    target_fps: float,
    sample_seconds: float,
    capture_seconds: float,
    steady_state_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    checkpoint: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "run_timestamp_utc": timestamp_utc,
        "state": "capture_complete",
        "capture_complete": True,
        "capture_completed_at_utc": _utc_timestamp(),
        "engine_id": engine_id,
        "workload_id": workload_id,
        "round_index": round_index,
        "cache_state": cache_state,
        "config_sha256": config_sha256,
        "target_fps": target_fps,
        "sample_seconds": sample_seconds,
        "capture_seconds": capture_seconds,
        "raw_files": _raw_capture_manifest(run_dir),
        "runtime": _runtime_version_manifest(),
    }
    if steady_state_metadata:
        checkpoint["steady_state_window"] = dict(steady_state_metadata)
    _write_json_atomic(run_dir / CAPTURE_STATE_FILENAME, checkpoint)
    return checkpoint


def _update_capture_checkpoint(
    run_dir: Path,
    checkpoint: Mapping[str, Any],
    *,
    state: str,
    **fields: Any,
) -> dict[str, Any]:
    updated = dict(checkpoint)
    updated.update(fields)
    updated["state"] = state
    updated["updated_at_utc"] = _utc_timestamp()
    _write_json_atomic(run_dir / CAPTURE_STATE_FILENAME, updated)
    return updated


def _build_analysis_request(
    *,
    run_id: str,
    workload: PcWorkload,
    target_fps: float,
    vram_enabled: bool,
    presentmon_trim_seconds: float = PRESENTMON_TRIM_PADDING_SECONDS,
    sample_start_qpc_ticks: int | None = None,
    sample_end_qpc_ticks: int | None = None,
    qpc_frequency_hz: int | None = None,
    process_sample_start_elapsed: float | None = None,
    process_sample_end_elapsed: float | None = None,
    vram_trim_seconds: float = PRESENTMON_TRIM_PADDING_SECONDS,
    vram_duration_seconds: float | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": ANALYSIS_WORKER_SCHEMA_VERSION,
        "run_id": run_id,
        "workload_id": workload.workload_id,
        "sample_seconds": workload.sample_seconds,
        "capture_seconds": workload.capture_seconds,
        "target_fps": target_fps,
        "presentmon": {
            "file": "presentmon.csv",
            "trim_seconds": presentmon_trim_seconds,
            "sample_start_qpc_ticks": sample_start_qpc_ticks,
            "sample_end_qpc_ticks": sample_end_qpc_ticks,
            "qpc_frequency_hz": qpc_frequency_hz,
        },
        "process_samples": {
            "file": "process_samples.csv",
            "sample_start_elapsed": process_sample_start_elapsed,
            "sample_end_elapsed": process_sample_end_elapsed,
        },
        "vram": {
            "enabled": vram_enabled,
            "file": "vram_typeperf.csv" if vram_enabled else None,
            "trim_seconds": vram_trim_seconds,
            "duration_seconds": (
                vram_duration_seconds
                if vram_duration_seconds is not None
                else workload.capture_seconds
            ),
        },
    }


def _format_worker_exit(returncode: int) -> str:
    unsigned = returncode & 0xFFFFFFFF
    detail = f"{returncode} (0x{unsigned:08X})"
    if unsigned == 0xC0000005:
        detail += " STATUS_ACCESS_VIOLATION"
    return detail


def _invoke_capture_analysis_worker(
    request_path: Path,
    result_path: Path,
    log_path: Path,
) -> int:
    command = [
        sys.executable,
        "-X",
        "faulthandler",
        "-m",
        "scripts.pc.run_pc_bench",
        "--analysis-worker",
        str(request_path),
        str(result_path),
    ]
    environment = os.environ.copy()
    environment["PYTHONFAULTHANDLER"] = "1"
    try:
        with log_path.open("w", encoding="utf-8", errors="replace") as log:
            completed = subprocess.run(
                command,
                cwd=str(ROOT_DIR),
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=ANALYSIS_WORKER_TIMEOUT_SECONDS,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except subprocess.TimeoutExpired as exc:
        raise PcBenchError(
            "capture analysis worker exceeded "
            f"{ANALYSIS_WORKER_TIMEOUT_SECONDS:g}s; raw capture and "
            f"checkpoint were preserved at {request_path.parent}"
        ) from exc
    except OSError as exc:
        raise PcBenchError(
            "cannot start capture analysis worker; raw capture and "
            f"checkpoint were preserved at {request_path.parent}: {exc}"
        ) from exc
    return int(completed.returncode)


def _validate_analysis_result(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise PcBenchError("capture analysis result must be a JSON object")
    if payload.get("schema_version") != ANALYSIS_WORKER_SCHEMA_VERSION:
        raise PcBenchError(
            "capture analysis result has an unsupported schema_version"
        )
    required_mappings = (
        "frame_pacing",
        "resources",
        "resource_diagnostics",
        "presentmon_diagnostics",
    )
    for key in required_mappings:
        if not isinstance(payload.get(key), Mapping):
            raise PcBenchError(
                f"capture analysis result field {key!r} must be an object"
            )
    for key in ("run_id", "vram_source"):
        if not isinstance(payload.get(key), str) or not payload[key].strip():
            raise PcBenchError(
                f"capture analysis result field {key!r} must be a "
                "non-empty string"
            )
    return dict(payload)


def _run_isolated_capture_analysis(
    *,
    run_dir: Path,
    request: Mapping[str, Any],
    checkpoint: Mapping[str, Any],
) -> dict[str, Any]:
    request_path = run_dir / ANALYSIS_REQUEST_FILENAME
    result_path = run_dir / ANALYSIS_RESULT_FILENAME
    log_path = run_dir / ANALYSIS_WORKER_LOG_FILENAME
    if request_path.exists() or result_path.exists():
        raise PcBenchError(
            "capture analysis artifacts already exist; refusing to overwrite "
            f"the prior completed attempt in {run_dir}"
        )
    _write_json_atomic(request_path, request)
    pending_checkpoint = _update_capture_checkpoint(
        run_dir,
        checkpoint,
        state="analysis_pending",
        analysis_request=_artifact_descriptor(request_path),
    )
    try:
        returncode = _invoke_capture_analysis_worker(
            request_path, result_path, log_path
        )
    except PcBenchError as exc:
        _update_capture_checkpoint(
            run_dir,
            pending_checkpoint,
            state="analysis_failed",
            failure=str(exc),
            analysis_worker_log=(
                _artifact_descriptor(log_path)
                if log_path.is_file()
                else None
            ),
        )
        raise
    if returncode != 0:
        message = (
            "capture analysis worker exited "
            f"{_format_worker_exit(returncode)}; raw capture, request, "
            f"checkpoint, and worker log were preserved at {run_dir}"
        )
        _update_capture_checkpoint(
            run_dir,
            pending_checkpoint,
            state="analysis_failed",
            analysis_worker_returncode=returncode,
            failure=message,
            analysis_worker_log=_artifact_descriptor(log_path),
        )
        raise PcBenchError(message)
    if not result_path.is_file():
        message = (
            "capture analysis worker exited 0 without writing the result; "
            f"raw capture was preserved at {run_dir}"
        )
        _update_capture_checkpoint(
            run_dir,
            pending_checkpoint,
            state="analysis_failed",
            analysis_worker_returncode=returncode,
            failure=message,
            analysis_worker_log=_artifact_descriptor(log_path),
        )
        raise PcBenchError(message)
    try:
        payload = json.loads(result_path.read_text(encoding="utf-8"))
        result = _validate_analysis_result(payload)
    except (OSError, json.JSONDecodeError, PcBenchError) as exc:
        message = (
            f"capture analysis result is invalid; raw capture was preserved "
            f"at {run_dir}: {exc}"
        )
        _update_capture_checkpoint(
            run_dir,
            pending_checkpoint,
            state="analysis_failed",
            analysis_worker_returncode=returncode,
            failure=message,
            analysis_worker_log=_artifact_descriptor(log_path),
            analysis_result=_artifact_descriptor(result_path),
        )
        raise PcBenchError(message) from exc
    _update_capture_checkpoint(
        run_dir,
        pending_checkpoint,
        state="analysis_complete",
        analysis_worker_returncode=returncode,
        analysis_worker_log=_artifact_descriptor(log_path),
        analysis_result=_artifact_descriptor(result_path),
    )
    return result


def _read_process_samples_csv(path: Path) -> list[ProcessTreeSample]:
    required = {
        "elapsed_seconds",
        "timestamp_utc",
        "pids",
        "private_working_set_mb",
        "commit_size_mb",
        "normalized_cpu_pct",
    }
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            fieldnames = reader.fieldnames
            if fieldnames is None or not required.issubset(fieldnames):
                raise PcBenchError(
                    f"process sample CSV {path} is missing required columns"
                )
            samples: list[ProcessTreeSample] = []
            for row_number, row in enumerate(reader, start=2):
                if None in row:
                    raise PcBenchError(
                        f"process sample CSV row {row_number} has extra values"
                    )
                try:
                    elapsed = float(row["elapsed_seconds"])
                    private_mb = float(row["private_working_set_mb"])
                    commit_mb = float(row["commit_size_mb"])
                    cpu_pct = float(row["normalized_cpu_pct"])
                    raw_private_bytes = row.get("private_bytes_mb")
                    private_bytes_mb: float | None = None
                    if raw_private_bytes is not None and raw_private_bytes.strip():
                        private_bytes_mb = float(raw_private_bytes)
                    raw_pids = row["pids"].strip()
                    pids = (
                        tuple(
                            int(part)
                            for part in raw_pids.split(";")
                            if part
                        )
                        if raw_pids
                        else ()
                    )
                except (AttributeError, TypeError, ValueError) as exc:
                    raise PcBenchError(
                        f"process sample CSV row {row_number} is invalid: {exc}"
                    ) from exc
                values = (elapsed, private_mb, commit_mb, cpu_pct)
                if (
                    any(not math.isfinite(value) for value in values)
                    or elapsed < 0.0
                    or private_mb < 0.0
                    or commit_mb < 0.0
                    or not 0.0 <= cpu_pct <= 100.0
                    or any(pid <= 0 for pid in pids)
                    or (
                        private_bytes_mb is not None
                        and (
                            not math.isfinite(private_bytes_mb)
                            or private_bytes_mb < 0.0
                        )
                    )
                ):
                    raise PcBenchError(
                        f"process sample CSV row {row_number} is out of range"
                    )
                timestamp_utc = row["timestamp_utc"]
                if not timestamp_utc or not timestamp_utc.strip():
                    raise PcBenchError(
                        f"process sample CSV row {row_number} has no timestamp"
                    )
                samples.append(
                    ProcessTreeSample(
                        elapsed_seconds=elapsed,
                        timestamp_utc=timestamp_utc,
                        pids=tuple(sorted(set(pids))),
                        private_working_set_mb=private_mb,
                        commit_size_mb=commit_mb,
                        normalized_cpu_pct=cpu_pct,
                        private_bytes_mb=private_bytes_mb,
                    )
                )
    except OSError as exc:
        raise PcBenchError(
            f"cannot read process sample CSV {path}: {exc}"
        ) from exc
    if not samples:
        raise PcBenchError(f"process sample CSV contains no rows: {path}")
    return samples


def _request_file_path(
    request_dir: Path, value: Any, *, field: str
) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise PcBenchError(f"analysis request {field} must be a file name")
    name = Path(value)
    if name.name != value or name.is_absolute():
        raise PcBenchError(
            f"analysis request {field} must stay inside the run directory"
        )
    path = (request_dir / name).resolve()
    if path.parent != request_dir.resolve() or not path.is_file():
        raise PcBenchError(
            f"analysis request {field} does not identify a run artifact: {value}"
        )
    return path


def _analyze_capture_request(request_path: Path) -> dict[str, Any]:
    try:
        request = json.loads(request_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PcBenchError(
            f"cannot read capture analysis request {request_path}: {exc}"
        ) from exc
    if not isinstance(request, Mapping):
        raise PcBenchError("capture analysis request must be a JSON object")
    if request.get("schema_version") != ANALYSIS_WORKER_SCHEMA_VERSION:
        raise PcBenchError(
            "capture analysis request has an unsupported schema_version"
        )
    run_id = request.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        raise PcBenchError("capture analysis request run_id is invalid")
    try:
        target_fps = float(request["target_fps"])
        capture_seconds = float(request["capture_seconds"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PcBenchError(
            f"capture analysis request timing fields are invalid: {exc}"
        ) from exc
    if (
        not math.isfinite(target_fps)
        or target_fps <= 0.0
        or not math.isfinite(capture_seconds)
        or capture_seconds <= 0.0
    ):
        raise PcBenchError(
            "capture analysis request target_fps and capture_seconds must "
            "be finite and > 0"
        )
    presentmon = request.get("presentmon")
    process_samples = request.get("process_samples")
    vram = request.get("vram")
    if not all(
        isinstance(section, Mapping)
        for section in (presentmon, process_samples, vram)
    ):
        raise PcBenchError(
            "capture analysis request sections must be JSON objects"
        )
    assert isinstance(presentmon, Mapping)
    assert isinstance(process_samples, Mapping)
    assert isinstance(vram, Mapping)
    try:
        trim_seconds = float(presentmon["trim_seconds"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PcBenchError(
            f"capture analysis request trim_seconds is invalid: {exc}"
        ) from exc
    if not math.isfinite(trim_seconds) or trim_seconds < 0.0:
        raise PcBenchError(
            "capture analysis request trim_seconds must be finite and >= 0"
        )
    sample_start_qpc_ticks = presentmon.get("sample_start_qpc_ticks")
    sample_end_qpc_ticks = presentmon.get("sample_end_qpc_ticks")
    qpc_frequency_hz = presentmon.get("qpc_frequency_hz")
    qpc_window_enabled = any(
        value is not None
        for value in (
            sample_start_qpc_ticks,
            sample_end_qpc_ticks,
            qpc_frequency_hz,
        )
    )
    if qpc_window_enabled:
        if any(
            value is None
            for value in (
                sample_start_qpc_ticks,
                sample_end_qpc_ticks,
                qpc_frequency_hz,
            )
        ):
            raise PcBenchError(
                "capture analysis request QPC window fields must be "
                "provided together"
            )
        if (
            isinstance(sample_start_qpc_ticks, bool)
            or not isinstance(sample_start_qpc_ticks, int)
            or sample_start_qpc_ticks < 0
            or isinstance(sample_end_qpc_ticks, bool)
            or not isinstance(sample_end_qpc_ticks, int)
            or sample_end_qpc_ticks <= sample_start_qpc_ticks
        ):
            raise PcBenchError(
                "capture analysis request QPC tick bounds are invalid"
            )
        if (
            isinstance(qpc_frequency_hz, bool)
            or not isinstance(qpc_frequency_hz, (int, float))
            or not math.isfinite(float(qpc_frequency_hz))
            or float(qpc_frequency_hz) <= 0.0
        ):
            raise PcBenchError(
                "capture analysis request QPC frequency is invalid"
            )
        if trim_seconds != 0.0:
            raise PcBenchError(
                "capture analysis request with a QPC window requires "
                "presentmon.trim_seconds == 0"
            )
    process_sample_start_elapsed = process_samples.get(
        "sample_start_elapsed"
    )
    process_sample_end_elapsed = process_samples.get("sample_end_elapsed")
    process_window_enabled = any(
        value is not None
        for value in (
            process_sample_start_elapsed,
            process_sample_end_elapsed,
        )
    )
    if process_window_enabled:
        if (
            process_sample_start_elapsed is None
            or process_sample_end_elapsed is None
        ):
            raise PcBenchError(
                "capture analysis request process sample window bounds "
                "must be provided together"
            )
        try:
            process_window_start = float(process_sample_start_elapsed)
            process_window_end = float(process_sample_end_elapsed)
        except (TypeError, ValueError) as exc:
            raise PcBenchError(
                "capture analysis request process sample window is invalid"
            ) from exc
        if (
            not math.isfinite(process_window_start)
            or not math.isfinite(process_window_end)
            or process_window_start < 0.0
            or process_window_end <= process_window_start
        ):
            raise PcBenchError(
                "capture analysis request process sample window is out of "
                "range"
            )
    if qpc_window_enabled != process_window_enabled:
        raise PcBenchError(
            "capture analysis request QPC and process sample windows must "
            "be enabled together"
        )
    presentmon_path = _request_file_path(
        request_path.parent,
        presentmon.get("file"),
        field="presentmon.file",
    )
    process_path = _request_file_path(
        request_path.parent,
        process_samples.get("file"),
        field="process_samples.file",
    )
    try:
        if qpc_window_enabled:
            presentmon_analysis = analyze_presentmon_csv(
                presentmon_path,
                trim_seconds=0.0,
                target_fps=target_fps,
                sample_start_qpc_ticks=sample_start_qpc_ticks,
                sample_end_qpc_ticks=sample_end_qpc_ticks,
                qpc_frequency_hz=float(qpc_frequency_hz),
            )
        else:
            presentmon_analysis = analyze_presentmon_csv(
                presentmon_path,
                trim_seconds=trim_seconds,
                target_fps=target_fps,
            )
        samples = _read_process_samples_csv(process_path)
        if process_window_enabled:
            effective_samples = [
                sample
                for sample in samples
                if process_window_start + 1e-6
                < sample.elapsed_seconds
                <= process_window_end + 1e-6
            ]
        else:
            effective_samples = [
                sample
                for sample in samples
                if trim_seconds - 1e-6 <= sample.elapsed_seconds
                <= capture_seconds - trim_seconds + 1e-6
            ]
        resources, resource_diagnostics = _resource_metrics(
            effective_samples
        )
        vram_source = "disabled_no_counter_configured"
        vram_enabled = vram.get("enabled")
        if not isinstance(vram_enabled, bool):
            raise PcBenchError(
                "capture analysis request vram.enabled must be boolean"
            )
        if vram_enabled:
            vram_path = _request_file_path(
                request_path.parent,
                vram.get("file"),
                field="vram.file",
            )
            try:
                vram_trim_seconds = float(vram["trim_seconds"])
                vram_duration_seconds = float(vram["duration_seconds"])
            except (KeyError, TypeError, ValueError) as exc:
                raise PcBenchError(
                    f"capture analysis request VRAM timing is invalid: {exc}"
                ) from exc
            if (
                not math.isfinite(vram_trim_seconds)
                or vram_trim_seconds < 0.0
                or not math.isfinite(vram_duration_seconds)
                or vram_duration_seconds <= 0.0
            ):
                raise PcBenchError(
                    "capture analysis request VRAM timing is out of range"
                )
            observed_pids = {
                pid
                for sample in effective_samples
                for pid in sample.pids
            }
            resources["vram_median_mb"] = parse_typeperf_vram_csv(
                vram_path,
                sorted(observed_pids),
                trim_seconds=vram_trim_seconds,
                duration_seconds=vram_duration_seconds,
            )
            vram_source = "windows_typeperf_gpu_process_memory"
    except (
        PresentMonParseError,
        VramProbeError,
        PcBenchError,
    ) as exc:
        raise PcBenchError(
            f"capture analysis failed for run {run_id}: {exc}"
        ) from exc
    return {
        "schema_version": ANALYSIS_WORKER_SCHEMA_VERSION,
        "run_id": run_id,
        "frame_pacing": presentmon_analysis.metrics,
        "resources": resources,
        "resource_diagnostics": resource_diagnostics,
        "vram_source": vram_source,
        "presentmon_diagnostics": {
            "interval_column": presentmon_analysis.interval_column,
            "time_column": presentmon_analysis.time_column,
            "trimmed_rows": presentmon_analysis.trimmed_rows,
            "dropped_rows_removed": (
                presentmon_analysis.dropped_rows_removed
            ),
            "window_mode": presentmon_analysis.window_mode,
            "qpc_time_column": presentmon_analysis.qpc_time_column,
            "sample_start_qpc_ticks": (
                presentmon_analysis.sample_start_qpc_ticks
            ),
            "sample_end_qpc_ticks": (
                presentmon_analysis.sample_end_qpc_ticks
            ),
            "qpc_frequency_hz": presentmon_analysis.qpc_frequency_hz,
        },
    }


def _analysis_worker_main(argv: Sequence[str]) -> int:
    if len(argv) != 2:
        print(
            "analysis worker requires request and result JSON paths",
            file=sys.stderr,
        )
        return 2
    try:
        result = _analyze_capture_request(Path(argv[0]))
        _write_json_atomic(Path(argv[1]), result)
    except Exception:  # noqa: BLE001 - crash diagnostics must stay in log
        traceback.print_exc()
        return 1
    return 0


def parse_typeperf_vram_csv(
    csv_path: str | Path,
    observed_pids: Sequence[int],
    *,
    trim_seconds: float = 0.0,
    duration_seconds: float | None = None,
) -> float:
    path = Path(csv_path)
    observed = {int(pid) for pid in observed_pids}
    if not observed:
        raise VramProbeError("no target PIDs were observed for VRAM alignment")
    if not math.isfinite(trim_seconds) or trim_seconds < 0.0:
        raise VramProbeError("trim_seconds must be a finite number >= 0")
    if duration_seconds is not None and (
        not math.isfinite(duration_seconds) or duration_seconds <= 0.0
    ):
        raise VramProbeError("duration_seconds must be positive and finite")
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
    except OSError as exc:
        raise VramProbeError(f"cannot read typeperf CSV {path}: {exc}") from exc
    if len(rows) < 2:
        raise VramProbeError("typeperf CSV contains no data rows")

    headers = rows[0]
    pid_pattern = re.compile(r"(?i)\bpid[_\s-]*(\d+)")
    matching_columns: dict[int, int] = {}
    for index, header in enumerate(headers[1:], start=1):
        normalized = re.sub(r"[^a-z0-9]", "", header.casefold())
        if "gpuprocessmemory" not in normalized:
            continue
        if "dedicatedusage" not in normalized:
            continue
        match = pid_pattern.search(header)
        if match is None:
            continue
        pid = int(match.group(1))
        if pid in observed:
            matching_columns[index] = pid
    if not matching_columns:
        raise VramProbeError(
            "typeperf CSV has no Dedicated Usage columns for target PIDs"
        )

    first_position = max(1, math.ceil(trim_seconds))
    last_position = (
        math.floor(duration_seconds - trim_seconds)
        if duration_seconds is not None
        else len(rows) - 1
    )
    samples_mb: list[float] = []
    for data_position, row in enumerate(rows[1:], start=1):
        row_number = data_position + 1
        if data_position < first_position or data_position > last_position:
            continue
        if len(row) != len(headers):
            raise VramProbeError(
                f"typeperf row {row_number} has {len(row)} values; "
                f"expected {len(headers)}"
            )
        total_bytes = 0.0
        for column_index in matching_columns:
            raw_value = row[column_index].strip().replace(",", "")
            try:
                value = float(raw_value)
            except ValueError as exc:
                raise VramProbeError(
                    f"typeperf row {row_number} has invalid VRAM value {raw_value!r}"
                ) from exc
            if not math.isfinite(value) or value < 0.0:
                raise VramProbeError(
                    f"typeperf row {row_number} has invalid VRAM value {raw_value!r}"
                )
            total_bytes += value
        samples_mb.append(total_bytes / MB_DIVISOR)
    if not samples_mb:
        raise VramProbeError("typeperf CSV has no usable VRAM samples")
    return float(statistics.median(samples_mb))


def _resource_metrics(
    samples: Sequence[ProcessTreeSample],
) -> tuple[dict[str, int | float | None], dict[str, float | int | str]]:
    if not samples:
        raise PcBenchError("no process-tree resource samples were collected")
    private_values = [sample.private_working_set_mb for sample in samples]
    commit_values = [sample.commit_size_mb for sample in samples]
    cpu_values = [sample.normalized_cpu_pct for sample in samples]
    metrics: dict[str, int | float | None] = {
        "ram_or_pss_median_mb": float(statistics.median(private_values)),
        "ram_or_pss_peak_mb": float(max(private_values)),
        "vram_median_mb": None,
        "cpu_avg_pct": float(statistics.fmean(cpu_values)),
    }
    has_private_bytes = bool(samples) and all(
        sample.private_bytes_mb is not None for sample in samples
    )
    private_bytes_values = [
        float(sample.private_bytes_mb)
        for sample in samples
        if sample.private_bytes_mb is not None
    ]
    diagnostics: dict[str, float | int | str] = {
        "process_sample_count": len(samples),
        "private_working_set_peak_mb": float(max(private_values)),
        "commit_size_median_mb": float(statistics.median(commit_values)),
        "commit_size_peak_mb": float(max(commit_values)),
        "ram_metric_source": (
            "win32_working_set_shared0_pages"
            if has_private_bytes
            else "psutil_privateusage_legacy"
        ),
    }
    if private_bytes_values and has_private_bytes:
        diagnostics["ram_private_bytes_med_mb"] = float(
            statistics.median(private_bytes_values)
        )
        diagnostics["ram_private_bytes_peak_mb"] = float(
            max(private_bytes_values)
        )
    return metrics, diagnostics


def _ensure_scripts_for_workload(
    workload: PcWorkload,
    prepare_override: Path | None,
    workload_override: Path | None,
) -> tuple[Path | None, Path | None]:
    prepare = prepare_override or workload.prepare_script
    loop = workload_override or workload.workload_script
    for label, script in (
        ("prepare_script", prepare),
        ("workload_script", loop),
    ):
        if script is not None and not script.is_file():
            raise PreflightError(f"{label} not found: {script}")
    if workload.workload_id == "S1":
        if prepare is not None or loop is not None:
            raise PreflightError(
                "S1 does not accept prepare/workload scripts because the "
                "cold-start capture must start before the target process"
            )
        return None, None
    if prepare is None:
        raise PreflightError(
            f"{workload.workload_id} requires prepare_script/--prepare-script "
            "to load the configured save entry before the formal window"
        )
    if workload.workload_id in {"S3a", "S3b"} and loop is None:
        raise PreflightError(
            f"{workload.workload_id} requires workload_script/"
            "--workload-script for the fixed interaction loop"
        )
    return prepare, loop


def _script_command(path: Path) -> list[str]:
    if not path.is_file():
        raise PreflightError(f"hook script not found: {path}")
    suffix = path.suffix.casefold()
    if suffix == ".py":
        return [sys.executable, "-u", str(path)]
    if suffix == ".ps1":
        powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
        if powershell is None:
            raise PreflightError(f"PowerShell is required to run {path}")
        return [powershell, "-NoProfile", "-File", str(path)]
    return [str(path)]


def _script_environment(
    config: PcBenchConfig,
    target: PcTarget,
    workload: PcWorkload,
    process_id: int,
) -> dict[str, str]:
    environment = dict(os.environ)
    environment.update(
        {
            "IMB_PROCESS_ID": str(process_id),
            "IMB_PROCESS_NAME": target.process_name,
            "IMB_EXECUTABLE_PATH": str(target.executable_path),
            "IMB_ENGINE_ID": target.engine_id,
            "IMB_WORKLOAD_ID": workload.workload_id,
            "IMB_WINDOW_WIDTH": str(config.window_width),
            "IMB_WINDOW_HEIGHT": str(config.window_height),
            "IMB_SAMPLE_SECONDS": f"{workload.sample_seconds:g}",
            "IMB_CAPTURE_SECONDS": f"{workload.capture_seconds:g}",
            "IMB_TRIM_SECONDS": f"{PRESENTMON_TRIM_PADDING_SECONDS:g}",
        }
    )
    return environment


def start_hook_script(
    config: PcBenchConfig,
    target: PcTarget,
    workload: PcWorkload,
    target_process: subprocess.Popen[Any],
    script_path: Path,
    log_path: Path,
) -> tuple[subprocess.Popen[str], Any]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_handle = log_path.open("w", encoding="utf-8")
    try:
        process = subprocess.Popen(
            _script_command(script_path),
            env=_script_environment(
                config, target, workload, target_process.pid
            ),
            cwd=str(ROOT_DIR),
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
    config: PcBenchConfig,
    target: PcTarget,
    workload: PcWorkload,
    target_process: subprocess.Popen[Any],
    script_path: Path,
    log_path: Path,
    *,
    timeout_seconds: float = 300.0,
) -> None:
    process, log_handle = start_hook_script(
        config,
        target,
        workload,
        target_process,
        script_path,
        log_path,
    )
    try:
        return_code = process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        raise PcBenchError(
            f"hook script {script_path} exceeded {timeout_seconds:g}s"
        ) from exc
    finally:
        log_handle.close()
    if return_code != 0:
        detail = log_path.read_text(encoding="utf-8", errors="replace").strip()
        raise PcBenchError(
            f"hook script {script_path} exited {return_code}: {detail}"
        )


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _presentmon_command(
    config: PcBenchConfig,
    target: PcTarget,
    output_csv: Path,
    session_name: str,
    timeout_seconds: float,
    *,
    emit_qpc_time: bool = False,
    process_id: int | None = None,
) -> list[str]:
    command = [
        str(config.presentmon_cli_path),
    ]
    if process_id is not None:
        command.extend(["--process_id", str(process_id)])
    else:
        command.extend(["--process_name", target.process_name])
    command.extend(
        [
            "--output_file",
            str(output_csv),
            "--v1_metrics",
            "--no_console_stats",
            "--timed",
            f"{timeout_seconds:.3f}",
            "--terminate_after_timed",
            "--terminate_on_proc_exit",
            "--session_name",
            session_name,
        ]
    )
    if emit_qpc_time:
        command.append("--qpc_time")
    return command


def _presentmon_timed_duration(capture_seconds: float) -> float:
    return (
        PRESENTMON_STARTUP_WAIT_SECONDS
        + capture_seconds
        + PRESENTMON_TIMED_STOP_MARGIN_SECONDS
    )


def _s1_presentmon_timed_duration(
    settings: PcD2Settings, sample_seconds: float
) -> float:
    maximum_startup_seconds = (
        D2_WINDOW_TIMEOUT_SECONDS + settings.record_seconds
    )
    return _presentmon_timed_duration(
        maximum_startup_seconds + sample_seconds
    )


def _list_running_presentmon_sessions() -> list[str]:
    logman_path = shutil.which("logman")
    if logman_path is None:
        return []
    try:
        completed = subprocess.run(
            [logman_path, "query", "-ets"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if completed.returncode != 0:
        return []
    sessions: list[str] = []
    for line in completed.stdout.splitlines():
        parts = line.split()
        if parts and parts[0].startswith(ETW_SESSION_PREFIX):
            session = parts[0]
            if session not in sessions:
                sessions.append(session)
    return sessions


def _ensure_no_running_presentmon_sessions() -> None:
    sessions = _list_running_presentmon_sessions()
    if not sessions:
        return
    names = ", ".join(sessions)
    raise PreflightError(
        "stale PresentMon ETW session(s) detected; stop them from an elevated "
        "terminal with `logman stop <name> -ets` before running: "
        f"{names}"
    )


def _stop_presentmon_session(session_name: str) -> None:
    logman_path = shutil.which("logman")
    if logman_path is None:
        return
    try:
        subprocess.run(
            [logman_path, "stop", session_name, "-ets"],
            capture_output=True,
            timeout=30.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _wait_for_presentmon_exit(
    process: subprocess.Popen[Any],
    timeout_seconds: float,
    session_name: str,
    log_path: Path,
) -> None:
    try:
        process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        cleanup_error = ""
        try:
            _stop_helper_process(
                process,
                TARGET_TERMINATE_GRACE_SECONDS,
                "PresentMon",
            )
        except (OSError, PcBenchError) as stop_exc:
            cleanup_error = str(stop_exc)
        finally:
            _stop_presentmon_session(session_name)
        message = "PresentMon did not exit after the target process ended"
        if cleanup_error:
            message += f"; forced cleanup failed: {cleanup_error}"
        raise PcBenchError(message) from exc

    if process.returncode != 0:
        detail = _read_text_tail(log_path)
        raise PcBenchError(
            f"PresentMon exited with code {process.returncode}: {detail}"
        )


def _write_process_samples_csv(
    path: Path, samples: Sequence[ProcessTreeSample]
) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "elapsed_seconds",
                "timestamp_utc",
                "pids",
                "private_working_set_mb",
                "commit_size_mb",
                "normalized_cpu_pct",
                "private_bytes_mb",
            ]
        )
        for sample in samples:
            private_bytes_mb = getattr(sample, "private_bytes_mb", None)
            writer.writerow(
                [
                    f"{sample.elapsed_seconds:.3f}",
                    sample.timestamp_utc,
                    ";".join(str(pid) for pid in sample.pids),
                    f"{sample.private_working_set_mb:.6f}",
                    f"{sample.commit_size_mb:.6f}",
                    f"{sample.normalized_cpu_pct:.6f}",
                    (
                        f"{private_bytes_mb:.6f}"
                        if private_bytes_mb is not None
                        else ""
                    ),
                ]
            )


def _resolve_d2_settings(
    target: PcTarget, workload: PcWorkload
) -> PcD2Settings | None:
    """Combine the workload scenario with the engine reference frame."""
    base = workload.d2
    if base is None:
        return None
    override = target.d2_reference_overrides.get(workload.workload_id)
    if override is None:
        raise PcBenchError(
            f"engine {target.engine_id!r} has no d2_reference_overrides entry "
            f"for workload {workload.workload_id!r}"
        )
    return PcD2Settings(
        kind=base.kind,
        reference_image=override.reference_image,
        record_seconds=base.record_seconds,
        roi=override.roi,
        mse_threshold=override.mse_threshold,
        ssim_threshold=override.ssim_threshold,
        consecutive_frames=base.consecutive_frames,
    )


def _run_d2_sub_pass(
    *,
    config: PcBenchConfig,
    target: PcTarget,
    workload: PcWorkload,
    settings: PcD2Settings,
    prepare_script: Path | None,
    run_dir: Path,
) -> PcD2Capture:
    """Measure the D2 latency in a dedicated pass.

    The latency capture runs before the PresentMon window so the recorder
    never competes with the frame pacing measurement.
    """
    target_command = [
        str(target.executable_path),
        *target.launch_args,
        *workload.launch_args,
    ]
    prepare_command: list[str] | None = None
    if settings.kind != "cold_start_tti":
        if prepare_script is None:
            raise PcBenchError(
                f"workload {workload.workload_id} requires a prepare script "
                f"for the {settings.kind} D2 measurement"
            )
        prepare_command = _script_command(prepare_script)
    try:
        return capture_d2_latency(
            kind=settings.kind,
            settings=settings,
            target_command=target_command,
            target_cwd=target.executable_path.parent,
            target_env=target.env,
            prepare_command=prepare_command,
            prepare_environment_factory=(
                None
                if prepare_command is None
                else lambda pid: _script_environment(
                    config, target, workload, pid
                )
            ),
            event_file=run_dir / "d2_event.json",
            event_name=settings.kind,
            window_timeout_seconds=60.0,
            detection_timeout_seconds=settings.record_seconds,
            expected_client_size=(
                config.window_width,
                config.window_height,
            ),
            output_dir=run_dir,
        )
    except LatencyCaptureError as exc:
        raise PcBenchError(str(exc)) from exc


def _position_target_window(
    process: subprocess.Popen[Any],
    target_width: int,
    target_height: int,
) -> None:
    """Size the client area to target and keep it visible and topmost.

    Pointer based macro steps are clamped by the window manager when the
    window hangs below the desktop, which would silently move the click
    target away from the calibrated element. The macro ready-gate also
    rejects any client size other than the configured width x height.
    """
    try:
        window_handle = find_main_window(process.pid, timeout_seconds=60.0)
        resize_window_client_to(window_handle, target_width, target_height)
        rect = client_rect_on_screen(window_handle)
        if (rect.width, rect.height) != (target_width, target_height):
            raise PcBenchError(
                f"target client area is {rect.width}x{rect.height} after "
                f"resize; expected {target_width}x{target_height} for macro "
                "input"
            )
        move_window_client_to(window_handle, 0, 0)
        make_window_topmost(window_handle)
    except WindowCaptureError as exc:
        raise PcBenchError(
            f"cannot position the target window for macro input: {exc}"
        ) from exc


def _reject_steady_state_if_focus_loss(
    *,
    run_dir: Path,
    output_root: Path,
    capture_checkpoint: Mapping[str, Any],
    workload_id: str,
    presentmon_metrics: Mapping[str, Any],
    target_fps: float,
    min_fps_ratio: float,
) -> None:
    observed_avg_fps = float(presentmon_metrics["avg_fps"])
    is_rejected, expected_min_fps = check_steady_state_focus_loss(
        workload_id,
        observed_avg_fps,
        target_fps,
        min_fps_ratio,
    )
    if not is_rejected:
        return
    _update_capture_checkpoint(
        run_dir,
        capture_checkpoint,
        state="capture_rejected",
        rejection_reason="focus_loss_or_low_fps",
        observed_avg_fps=observed_avg_fps,
        target_fps=target_fps,
        expected_min_fps=expected_min_fps,
        min_fps_ratio=min_fps_ratio,
    )
    raise FocusLossError(
        "steady-state capture rejected: "
        f"avg_fps={observed_avg_fps:.3f} is below "
        f"expected_min_fps={expected_min_fps:.3f} "
        f"(target_fps={target_fps:g}, "
        f"min_fps_ratio={min_fps_ratio:g})",
        run_dir=run_dir,
        output_root=output_root,
    )


def _run_single_round_inner(
    config: PcBenchConfig,
    target: PcTarget,
    workload: PcWorkload,
    round_index: int,
    output_root: Path,
    cache_state: str,
    prepare_override: Path | None,
    workload_override: Path | None,
    context: RuntimeContext,
    target_fps: float = DEFAULT_TARGET_FPS,
    execution_order: str | None = None,
    run_profile: str | None = None,
    focus_loss_min_fps_ratio: float = DEFAULT_FOCUS_LOSS_MIN_FPS_RATIO,
) -> tuple[Path, dict[str, Any]]:
    _ensure_no_running_presentmon_sessions()
    timestamp = datetime.now(timezone.utc).replace(microsecond=0)
    run_id = (
        f"{timestamp.strftime('%Y%m%d_%H%M%S')}_{PLATFORM_GROUP}_"
        f"{target.engine_id}_{workload.workload_id}_r{round_index}"
    )
    run_dir = output_root / run_id
    if run_dir.exists():
        raise PcBenchError(f"run directory already exists: {run_dir}")
    run_dir.mkdir(parents=True)

    presentmon_csv = run_dir / "presentmon.csv"
    presentmon_log = run_dir / "presentmon.log"
    process_csv = run_dir / "process_samples.csv"
    vram_csv = run_dir / "vram_typeperf.csv"
    vram_log = run_dir / "vram_typeperf.log"
    session_name = f"ImoutoBench_{run_id}_{uuid.uuid4().hex[:8]}"

    presentmon_process: subprocess.Popen[Any] | None = None
    presentmon_timed_stop_monotonic: float | None = None
    target_process: subprocess.Popen[Any] | None = None
    vram_process: subprocess.Popen[Any] | None = None
    script_process: subprocess.Popen[str] | None = None
    script_log_handle: Any = None
    samples: list[ProcessTreeSample] = []
    prepare_script = prepare_override or workload.prepare_script
    workload_script = workload_override or workload.workload_script
    macro_records = [
        {
            "hook": hook,
            "path": str(script),
            "sha256": _file_sha256(script),
        }
        for hook, script in (
            ("prepare_script", prepare_script),
            ("workload_script", workload_script),
        )
        if script is not None
    ]

    with contextlib.ExitStack() as stack:
        presentmon_output = stack.enter_context(
            presentmon_log.open("w", encoding="utf-8", errors="replace")
        )
        vram_output = (
            stack.enter_context(
                vram_log.open("w", encoding="utf-8", errors="replace")
            )
            if config.vram_counter_path is not None
            else None
        )
        try:
            target_command = [
                str(target.executable_path),
                *target.launch_args,
                *workload.launch_args,
            ]
            d2_settings = _resolve_d2_settings(target, workload)
            d2_capture: PcD2Capture | None = None
            s1_capture_session: ColdStartTtiCaptureSession | None = None
            s1_detection: D2Detection | None = None
            s1_sample_start_monotonic_ns: int | None = None
            s1_sample_start_qpc_ticks: int | None = None
            s1_sample_end_monotonic_ns: int | None = None
            s1_sample_end_qpc_ticks: int | None = None
            s1_sample_start_elapsed: float | None = None
            s1_sample_end_elapsed: float | None = None
            if d2_settings is not None and workload.workload_id != "S1":
                d2_capture = _run_d2_sub_pass(
                    config=config,
                    target=target,
                    workload=workload,
                    settings=d2_settings,
                    prepare_script=prepare_script,
                    run_dir=run_dir,
                )
            if workload.workload_id == "S1":
                if (
                    d2_settings is None
                    or d2_settings.kind != "cold_start_tti"
                ):
                    raise PcBenchError(
                        "S1 requires a cold_start_tti D2 configuration so "
                        "steady-state sampling can start after TTI confirmation"
                    )
                presentmon_timeout = _s1_presentmon_timed_duration(
                    d2_settings, workload.sample_seconds
                )
            else:
                presentmon_timeout = _presentmon_timed_duration(
                    workload.capture_seconds
                )

            def start_presentmon(
                *, emit_qpc_time: bool = False, process_id: int | None = None
            ) -> None:
                nonlocal presentmon_process, presentmon_timed_stop_monotonic
                presentmon_process = subprocess.Popen(
                    _presentmon_command(
                        config,
                        target,
                        presentmon_csv,
                        session_name,
                        presentmon_timeout,
                        emit_qpc_time=emit_qpc_time,
                        process_id=process_id,
                    ),
                    stdout=presentmon_output,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(
                        subprocess, "CREATE_NO_WINDOW", 0
                    ),
                )
                presentmon_timed_stop_monotonic = time.monotonic() + presentmon_timeout

            if workload.workload_id == "S1":
                assert d2_settings is not None
                start_presentmon(emit_qpc_time=True)
                assert presentmon_process is not None
                time.sleep(PRESENTMON_STARTUP_WAIT_SECONDS)
                if presentmon_process.poll() is not None:
                    detail = _read_text_tail(presentmon_log)
                    raise PcBenchError(
                        f"PresentMon exited during startup with code "
                        f"{presentmon_process.returncode}: {detail}"
                    )
                s1_capture_session = stack.enter_context(
                    start_cold_start_tti_capture(
                        settings=d2_settings,
                        target_command=target_command,
                        target_cwd=target.executable_path.parent,
                        target_env=target_environment(target),
                        window_timeout_seconds=D2_WINDOW_TIMEOUT_SECONDS,
                        detection_timeout_seconds=(
                            d2_settings.record_seconds
                        ),
                        expected_client_size=(
                            config.window_width,
                            config.window_height,
                        ),
                        output_dir=run_dir,
                        target_fps=target_fps,
                    )
                )
                target_process = s1_capture_session.process
                capture_start = (
                    s1_capture_session.launch_monotonic_ns / 1_000_000_000.0
                )
                sampler = ProcessTreeSampler(target_process.pid)
                sampler.prime()
                last_sample_at = time.monotonic()
                while s1_capture_session.check_detection() is None:
                    now = time.monotonic()
                    if target_process.poll() is not None:
                        raise PcBenchError(
                            "target process exited before S1 TTI confirmation "
                            f"with code {target_process.returncode}"
                        )
                    if presentmon_process.poll() is not None:
                        detail = _read_text_tail(presentmon_log)
                        raise PcBenchError(
                            "PresentMon exited before S1 TTI confirmation "
                            f"with code {presentmon_process.returncode}: "
                            f"{detail}"
                        )
                    if (
                        now - last_sample_at
                        >= PROCESS_SAMPLE_INTERVAL_SECONDS
                    ):
                        samples.append(sampler.sample(now - capture_start))
                        _write_process_samples_csv(process_csv, samples)
                        last_sample_at = now
                    time.sleep(0.02)
                s1_detection = s1_capture_session.check_detection()
                assert s1_detection is not None
                d2_capture = s1_capture_session.finish_detection()
                if s1_detection.confirmation_monotonic_ns is None:
                    raise PcBenchError(
                        "S1 TTI confirmation has no monotonic timestamp"
                    )
                if s1_detection.confirmation_qpc_ticks is None:
                    raise PcBenchError(
                        "S1 TTI confirmation has no QPC timestamp"
                    )
                s1_sample_start_monotonic_ns = (
                    s1_detection.confirmation_monotonic_ns
                )
                s1_sample_start_qpc_ticks = (
                    s1_detection.confirmation_qpc_ticks
                )
                sample_start_seconds = (
                    s1_sample_start_monotonic_ns / 1_000_000_000.0
                )
                s1_sample_start_elapsed = (
                    sample_start_seconds - capture_start
                )
                deadline = sample_start_seconds + workload.sample_seconds
                workload_start = sample_start_seconds
            else:
                target_process = subprocess.Popen(
                    target_command,
                    cwd=str(target.executable_path.parent),
                    env=target_environment(target),
                )
                _position_target_window(
                    target_process,
                    config.window_width,
                    config.window_height,
                )
                sampler = ProcessTreeSampler(target_process.pid)
                sampler.prime()
                if prepare_script is not None:
                    run_hook_script(
                        config,
                        target,
                        workload,
                        target_process,
                        prepare_script,
                        run_dir / "prepare_script.log",
                    )
                if target_process.poll() is not None:
                    detail = (
                        _read_text_tail(run_dir / "prepare_script.log")
                        if prepare_script is not None
                        else ""
                    )
                    raise PcBenchError(
                        f"target process exited during preparation with code "
                        f"{target_process.returncode}: {detail}"
                    )
                time.sleep(PRESENTMON_TRIM_PADDING_SECONDS)
                start_presentmon(process_id=target_process.pid)
                assert presentmon_process is not None
                capture_start = time.monotonic()
                last_sample_at = capture_start
                deadline = capture_start + workload.capture_seconds
                workload_start = (
                    capture_start + PRESENTMON_TRIM_PADDING_SECONDS
                )

            if config.vram_counter_path is not None:
                typeperf_path = shutil.which("typeperf")
                if typeperf_path is None:
                    raise PcBenchError(
                        "vram_counter_path is configured but typeperf.exe is unavailable"
                    )
                vram_duration_seconds = (
                    workload.sample_seconds
                    if workload.workload_id == "S1"
                    else workload.capture_seconds
                )
                vram_sample_count = (
                    int(math.ceil(vram_duration_seconds)) + 2
                )
                assert vram_output is not None
                vram_process = subprocess.Popen(
                    [
                        typeperf_path,
                        config.vram_counter_path,
                        "-sc",
                        str(vram_sample_count),
                        "-si",
                        "1",
                        "-f",
                        "CSV",
                        "-o",
                        str(vram_csv),
                        "-y",
                    ],
                    stdout=vram_output,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )

            script_started = False
            script_terminated = False
            script_return_code: int | None = None
            sampling_completed_normally = False
            while True:
                now = time.monotonic()
                if (
                    workload_script is not None
                    and not script_started
                    and now >= workload_start
                ):
                    assert target_process is not None
                    script_process, script_log_handle = start_hook_script(
                        config,
                        target,
                        workload,
                        target_process,
                        workload_script,
                        run_dir / "workload_script.log",
                    )
                    script_started = True
                if (
                    workload_script is not None
                    and script_started
                    and script_process is not None
                    and script_process.poll() is not None
                    and now < deadline
                ):
                    detail = _read_text_tail(
                        run_dir / "workload_script.log"
                    )
                    raise PcBenchError(
                        "S3a/S3b workload script exited before the capture "
                        f"window ended (code {script_process.returncode}): "
                        f"{detail}"
                    )
                remaining = deadline - now
                if remaining <= 0.0:
                    sampling_completed_normally = True
                    break
                sleep_for = min(
                    remaining, PROCESS_SAMPLE_INTERVAL_SECONDS
                )
                if workload_script is not None and not script_started:
                    sleep_for = min(
                        sleep_for,
                        max(0.0, workload_start - now),
                    )
                if sleep_for > 0.0:
                    time.sleep(sleep_for)
                if target_process.poll() is not None:
                    raise PcBenchError(
                        f"target process exited early with code "
                        f"{target_process.returncode}"
                    )
                if presentmon_process.poll() is not None:
                    detail = _read_text_tail(presentmon_log)
                    raise PcBenchError(
                        f"PresentMon exited early with code "
                        f"{presentmon_process.returncode}: {detail}"
                    )
                if vram_process is not None and vram_process.poll() is not None:
                    detail = _read_text_tail(vram_log)
                    raise PcBenchError(
                        f"typeperf exited early with code "
                        f"{vram_process.returncode}: {detail}"
                    )
                sample_now = time.monotonic()
                if sample_now - last_sample_at >= PROCESS_SAMPLE_INTERVAL_SECONDS:
                    samples.append(sampler.sample(sample_now - capture_start))
                    _write_process_samples_csv(process_csv, samples)
                    last_sample_at = sample_now

            if workload.workload_id == "S1":
                assert s1_capture_session is not None
                assert s1_sample_start_monotonic_ns is not None
                s1_sample_end_monotonic_ns = round(
                    time.monotonic() * 1_000_000_000
                )
                if (
                    s1_sample_end_monotonic_ns
                    <= s1_sample_start_monotonic_ns
                ):
                    raise PcBenchError(
                        "S1 steady-state end timestamp did not advance past "
                        "the TTI confirmation"
                    )
                s1_sample_end_qpc_ticks = (
                    s1_capture_session.now_qpc_ticks()
                )
                assert s1_sample_start_qpc_ticks is not None
                if s1_sample_end_qpc_ticks <= s1_sample_start_qpc_ticks:
                    raise PcBenchError(
                        "S1 steady-state QPC window did not advance past the "
                        "TTI confirmation"
                    )
                assert s1_sample_start_elapsed is not None
                s1_sample_end_elapsed = (
                    s1_sample_end_monotonic_ns / 1_000_000_000.0
                    - capture_start
                )

            if script_process is not None and script_process.poll() is None:
                script_terminated = True
                script_process.terminate()
            if script_process is not None:
                try:
                    script_return_code = script_process.wait(timeout=10.0)
                except subprocess.TimeoutExpired as exc:
                    script_process.kill()
                    raise PcBenchError(
                        "workload script did not exit after termination"
                    ) from exc
            if script_log_handle is not None:
                script_log_handle.close()
                script_log_handle = None
            if (
                workload_script is not None
                and not script_started
            ):
                raise PcBenchError(
                    "workload script was never started inside the formal window"
                )
            if (
                script_process is not None
                and script_return_code != 0
                and not script_terminated
            ):
                detail = _read_text_tail(
                    run_dir / "workload_script.log"
                )
                raise PcBenchError(
                    f"workload script exited {script_return_code}: {detail}"
                )

            # Give the last ETW buffer flush a moment to land before the target
            # disappears (prevents truncating the final 1-3s of the sample window).
            if PRESENTMON_FLUSH_BUFFER_SECONDS > 0:
                time.sleep(PRESENTMON_FLUSH_BUFFER_SECONDS)

            _terminate_process_tree(target_process, TARGET_TERMINATE_GRACE_SECONDS)

            # --terminate_on_proc_exit does not fire reliably, and with --timed the
            # process otherwise idles until the deadline (S1 ~90s, others ~10s) after
            # the game is already gone. Stop the session explicitly so PresentMon
            # flushes and exits within a few seconds; _wait_for_presentmon_exit remains
            # the safety net and still validates exit code 0 plus CSV completeness.
            if sampling_completed_normally:
                remaining_to_timed: float | None = None
                if presentmon_timed_stop_monotonic is not None:
                    remaining_to_timed = max(
                        0.0,
                        presentmon_timed_stop_monotonic - time.monotonic(),
                    )
                natural_wait_ok = (
                    remaining_to_timed is not None
                    and remaining_to_timed
                    <= PRESENTMON_NATURAL_WAIT_CAP_SECONDS
                )
                print(
                    "[presentmon] stop_policy remaining_to_timed="
                    f"{remaining_to_timed} natural_wait_ok={natural_wait_ok}",
                    flush=True,
                )
                if natural_wait_ok:
                    try:
                        presentmon_process.wait(
                            timeout=remaining_to_timed
                            + PRESENTMON_TIMED_STOP_MARGIN_SECONDS
                        )
                    except subprocess.TimeoutExpired:
                        pass
                if presentmon_process.poll() is None:
                    try:
                        presentmon_process.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                if presentmon_process.poll() is None:
                    try:
                        subprocess.run(
                            [
                                str(config.presentmon_cli_path),
                                "--terminate_existing_session",
                                "--session_name",
                                session_name,
                            ],
                            capture_output=True,
                            timeout=10.0,
                            creationflags=getattr(
                                subprocess, "CREATE_NO_WINDOW", 0
                            ),
                        )
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                    try:
                        presentmon_process.wait(timeout=10.0)
                    except subprocess.TimeoutExpired:
                        _stop_presentmon_session(session_name)
                        try:
                            presentmon_process.wait(timeout=5.0)
                        except subprocess.TimeoutExpired:
                            pass

            _csv_size = (
                presentmon_csv.stat().st_size
                if presentmon_csv.is_file()
                else -1
            )
            print(
                "[presentmon] after_stop exit="
                f"{presentmon_process.poll()} csv_size={_csv_size}",
                flush=True,
            )

            # --terminate_on_proc_exit does not fire reliably, so the timed stop can be
            # the only exit path once the target process is gone. Wait long enough for
            # that deadline instead of the fixed grace window.
            presentmon_wait_seconds = PRESENTMON_EXIT_GRACE_SECONDS
            if presentmon_timed_stop_monotonic is not None:
                presentmon_wait_seconds = max(
                    presentmon_wait_seconds,
                    presentmon_timed_stop_monotonic
                    - time.monotonic()
                    + PRESENTMON_TIMED_STOP_MARGIN_SECONDS,
                )
            _wait_for_presentmon_exit(
                presentmon_process,
                presentmon_wait_seconds,
                session_name,
                presentmon_log,
            )
            _ensure_presentmon_csv_ready(presentmon_csv, presentmon_log)

            if vram_process is not None:
                try:
                    vram_process.wait(timeout=TYPEPERF_EXIT_GRACE_SECONDS)
                except subprocess.TimeoutExpired as exc:
                    raise PcBenchError(
                        "typeperf did not finish after the target process ended"
                    ) from exc
                if vram_process.returncode != 0:
                    detail = _read_text_tail(vram_log)
                    raise PcBenchError(
                        f"typeperf exited with code {vram_process.returncode}: "
                        f"{detail}"
                    )

            steady_state_metadata: dict[str, Any] = {}
            if workload.workload_id == "S1":
                assert s1_capture_session is not None
                assert s1_detection is not None
                assert s1_sample_start_monotonic_ns is not None
                assert s1_sample_end_monotonic_ns is not None
                assert s1_sample_start_qpc_ticks is not None
                assert s1_sample_end_qpc_ticks is not None
                if s1_detection.qpc_ticks is None:
                    raise PcBenchError(
                        "S1 TTI first-frame timestamp has no QPC value"
                    )
                qpc_frequency_hz = s1_capture_session.qpc_frequency_hz
                steady_state_seconds = (
                    s1_sample_end_monotonic_ns
                    - s1_sample_start_monotonic_ns
                ) / 1_000_000_000.0
                if steady_state_seconds <= 0.0:
                    raise PcBenchError(
                        "S1 steady-state duration must be positive"
                    )
                if steady_state_seconds + 0.05 < workload.sample_seconds:
                    raise PcBenchError(
                        "S1 steady-state window ended before the requested "
                        f"{workload.sample_seconds:g}s "
                        f"({steady_state_seconds:.3f}s captured)"
                    )
                steady_state_metadata = {
                    "tti_timestamp": {
                        "monotonic_ns": s1_detection.monotonic_ns,
                        "qpc_ticks": s1_detection.qpc_ticks,
                        "qpc_frequency_hz": qpc_frequency_hz,
                    },
                    "sample_start_timestamp": {
                        "monotonic_ns": s1_sample_start_monotonic_ns,
                        "qpc_ticks": s1_sample_start_qpc_ticks,
                        "qpc_frequency_hz": qpc_frequency_hz,
                    },
                    "sample_end_timestamp": {
                        "monotonic_ns": s1_sample_end_monotonic_ns,
                        "qpc_ticks": s1_sample_end_qpc_ticks,
                        "qpc_frequency_hz": qpc_frequency_hz,
                    },
                    "steady_state_seconds": steady_state_seconds,
                    "requested_steady_state_seconds": (
                        workload.sample_seconds
                    ),
                    "steady_state_start_rule": (
                        "first PresentMon frame after stable-title "
                        "confirmation"
                    ),
                }
            capture_checkpoint = _write_capture_checkpoint(
                run_dir=run_dir,
                run_id=run_id,
                timestamp_utc=timestamp.isoformat().replace("+00:00", "Z"),
                engine_id=target.engine_id,
                workload_id=workload.workload_id,
                round_index=round_index,
                cache_state=cache_state,
                config_sha256=config.digest,
                target_fps=target_fps,
                sample_seconds=workload.sample_seconds,
                capture_seconds=workload.capture_seconds,
                steady_state_metadata=steady_state_metadata,
            )
            try:
                presentmon_lost_etw_events = (
                    _enforce_presentmon_lost_etw_limit(
                        presentmon_log,
                        config.presentmon_lost_etw_events_limit,
                    )
                )
            except PcBenchError as exc:
                _update_capture_checkpoint(
                    run_dir,
                    capture_checkpoint,
                    state="capture_rejected",
                    failure=str(exc),
                )
                raise
            capture_checkpoint = _update_capture_checkpoint(
                run_dir,
                capture_checkpoint,
                state="capture_complete",
                presentmon_lost_etw_events=presentmon_lost_etw_events,
            )
            if workload.workload_id == "S1":
                assert s1_capture_session is not None
                assert s1_sample_start_qpc_ticks is not None
                assert s1_sample_end_qpc_ticks is not None
                assert s1_sample_start_elapsed is not None
                assert s1_sample_end_elapsed is not None
                analysis_request = _build_analysis_request(
                    run_id=run_id,
                    workload=workload,
                    target_fps=target_fps,
                    vram_enabled=config.vram_counter_path is not None,
                    presentmon_trim_seconds=0.0,
                    sample_start_qpc_ticks=s1_sample_start_qpc_ticks,
                    sample_end_qpc_ticks=s1_sample_end_qpc_ticks,
                    qpc_frequency_hz=(
                        s1_capture_session.qpc_frequency_hz
                    ),
                    process_sample_start_elapsed=(
                        s1_sample_start_elapsed
                    ),
                    process_sample_end_elapsed=s1_sample_end_elapsed,
                    vram_trim_seconds=0.0,
                    vram_duration_seconds=workload.sample_seconds,
                )
            else:
                analysis_request = _build_analysis_request(
                    run_id=run_id,
                    workload=workload,
                    target_fps=target_fps,
                    vram_enabled=config.vram_counter_path is not None,
                )
            analysis_result = _run_isolated_capture_analysis(
                run_dir=run_dir,
                request=analysis_request,
                checkpoint=capture_checkpoint,
            )
            if analysis_result["run_id"] != run_id:
                raise PcBenchError(
                    "capture analysis result run_id does not match the run"
                )
            presentmon_metrics = dict(analysis_result["frame_pacing"])
            _reject_steady_state_if_focus_loss(
                run_dir=run_dir,
                output_root=output_root,
                capture_checkpoint=capture_checkpoint,
                workload_id=workload.workload_id,
                presentmon_metrics=presentmon_metrics,
                target_fps=target_fps,
                min_fps_ratio=focus_loss_min_fps_ratio,
            )
            resources = dict(analysis_result["resources"])
            resource_diagnostics = dict(
                analysis_result["resource_diagnostics"]
            )
            presentmon_diagnostics = dict(
                analysis_result["presentmon_diagnostics"]
            )
            vram_source = str(analysis_result["vram_source"])
            frame_budget_ms = 1000.0 / target_fps
            jank_gt_1_5x_budget_threshold_ms = (
                JANK_BUDGET_MULTIPLIER * frame_budget_ms
            )

            latency_ms = {
                "cold_start_tti": None,
                "save_load": None,
                "night_ui_open": None,
            }
            if d2_capture is not None:
                latency_ms[d2_capture.kind] = d2_capture.latency_ms
            summary = {
                "suite": SUITE_NAME,
                "run_id": run_id,
                "storage": context.storage.summary_fields(),
                "latency_ms": latency_ms,
                "frame_pacing": presentmon_metrics,
                "resources": resources,
                "power_thermal": {
                    "duration_sec": None,
                    "avg_power_mw": None,
                    "net_power_mw": None,
                    "temp_start_c": None,
                    "temp_end_c": None,
                    "temp_delta_c": None,
                    "temp_peak_c": None,
                    "late_1pct_fps_ratio": None,
                },
            }
            meta = {
                "suite": SUITE_NAME,
                "spec_version": SPEC_VERSION,
                "run_id": run_id,
                "timestamp_utc": timestamp.isoformat().replace("+00:00", "Z"),
                "platform_group": PLATFORM_GROUP,
                "engine_id": target.engine_id,
                "engine_version": target.engine_version,
                "workload_id": workload.workload_id,
                "save_entry": workload.save_entry,
                "round_index": round_index,
                "cache_state": cache_state,
                "presentmon_lost_etw_events": presentmon_lost_etw_events,
                "device": context.device,
                "collection": {
                    "config_sha256": config.digest,
                    "configured_window": {
                        "width": config.window_width,
                        "height": config.window_height,
                        "mode": config.window_mode,
                    },
                    "capture_seconds": workload.capture_seconds,
                    "sample_seconds": workload.sample_seconds,
                    "prepare_settle_seconds": (
                        PRESENTMON_TRIM_PADDING_SECONDS
                        if workload.workload_id != "S1"
                        else None
                    ),
                    "presentmon_trim_seconds": (
                        0.0
                        if workload.workload_id == "S1"
                        else PRESENTMON_TRIM_PADDING_SECONDS
                    ),
                    "presentmon_interval_column": (
                        presentmon_diagnostics["interval_column"]
                    ),
                    "presentmon_time_column": (
                        presentmon_diagnostics["time_column"]
                    ),
                    "presentmon_rows_trimmed": (
                        presentmon_diagnostics["trimmed_rows"]
                    ),
                    "presentmon_window_mode": presentmon_diagnostics.get(
                        "window_mode", "trim"
                    ),
                    "presentmon_qpc_time_column": (
                        presentmon_diagnostics.get("qpc_time_column")
                    ),
                    "presentmon_sample_start_qpc_ticks": (
                        presentmon_diagnostics.get(
                            "sample_start_qpc_ticks"
                        )
                    ),
                    "presentmon_sample_end_qpc_ticks": (
                        presentmon_diagnostics.get("sample_end_qpc_ticks")
                    ),
                    "presentmon_qpc_frequency_hz": (
                        presentmon_diagnostics.get("qpc_frequency_hz")
                    ),
                    "presentmon_dropped_rows_removed": (
                        presentmon_diagnostics["dropped_rows_removed"]
                    ),
                    "presentmon_target_fps": target_fps,
                    "presentmon_frame_budget_ms": frame_budget_ms,
                    "presentmon_jank_gt_1_5x_budget_threshold_ms": (
                        jank_gt_1_5x_budget_threshold_ms
                    ),
                    "storage_files_counted": context.storage.files_counted,
                    "storage_skipped_symlinks": context.storage.skipped_symlinks,
                    "storage_excluded_directories": list(
                        context.storage.excluded_directories
                    ),
                    "vram_source": vram_source,
                    "vram_counter_path": config.vram_counter_path,
                    "macros": macro_records,
                    "d2": (
                        d2_capture.diagnostics()
                        if d2_capture is not None
                        else None
                    ),
                    **steady_state_metadata,
                    **resource_diagnostics,
                },
            }
            if execution_order is not None:
                meta["execution_order"] = execution_order
            if run_profile is not None:
                meta["collection"]["run_profile"] = run_profile
            validate_run_meta(meta)
            validate_summary_metrics(summary)
            _write_json_atomic(run_dir / "run_meta.json", meta)
            _write_json_atomic(run_dir / "summary_metrics.json", summary)
            _update_capture_checkpoint(
                run_dir,
                capture_checkpoint,
                state="run_complete",
                analysis_worker_returncode=0,
                analysis_worker_log=_artifact_descriptor(
                    run_dir / ANALYSIS_WORKER_LOG_FILENAME
                ),
                analysis_request=_artifact_descriptor(
                    run_dir / ANALYSIS_REQUEST_FILENAME
                ),
                analysis_result=_artifact_descriptor(
                    run_dir / ANALYSIS_RESULT_FILENAME
                ),
                run_meta=_artifact_descriptor(run_dir / "run_meta.json"),
                summary_metrics=_artifact_descriptor(
                    run_dir / "summary_metrics.json"
                ),
            )
            return run_dir, summary
        finally:
            if script_process is not None and script_process.poll() is None:
                try:
                    script_process.terminate()
                    script_process.wait(timeout=TARGET_TERMINATE_GRACE_SECONDS)
                except (OSError, subprocess.TimeoutExpired):
                    script_process.kill()
            if script_log_handle is not None:
                script_log_handle.close()
            if target_process is not None:
                try:
                    _terminate_process_tree(
                        target_process, TARGET_TERMINATE_GRACE_SECONDS
                    )
                except (PcBenchError, psutil.Error):
                    pass
            for helper, grace, label in (
                (vram_process, TARGET_TERMINATE_GRACE_SECONDS, "typeperf"),
                (
                    presentmon_process,
                    TARGET_TERMINATE_GRACE_SECONDS,
                    "PresentMon",
                ),
            ):
                if helper is None or helper.poll() is not None:
                    continue
                try:
                    _stop_helper_process(helper, grace, label)
                except (PcBenchError, OSError):
                    pass
            if presentmon_process is not None:
                _stop_presentmon_session(session_name)


def _run_single_round(
    config: PcBenchConfig,
    target: PcTarget,
    workload: PcWorkload,
    round_index: int,
    output_root: Path,
    cache_state: str,
    prepare_override: Path | None,
    workload_override: Path | None,
    context: RuntimeContext,
    target_fps: float = DEFAULT_TARGET_FPS,
    execution_order: str | None = None,
    run_profile: str | None = None,
    focus_loss_min_fps_ratio: float = DEFAULT_FOCUS_LOSS_MIN_FPS_RATIO,
) -> tuple[Path, dict[str, Any]]:
    try:
        return _run_single_round_inner(
            config=config,
            target=target,
            workload=workload,
            round_index=round_index,
            output_root=output_root,
            cache_state=cache_state,
            prepare_override=prepare_override,
            workload_override=workload_override,
            context=context,
            target_fps=target_fps,
            execution_order=execution_order,
            run_profile=run_profile,
            focus_loss_min_fps_ratio=focus_loss_min_fps_ratio,
        )
    except FocusLossError as exc:
        if exc.run_dir is None or exc.output_root is None:
            raise
        try:
            quarantine_dir = _quarantine_run_dir(
                exc.run_dir,
                exc.output_root,
            )
        except (OSError, shutil.Error) as quarantine_exc:
            raise FocusLossError(
                f"{exc}; quarantine failed: {quarantine_exc}",
                run_dir=exc.run_dir,
                output_root=exc.output_root,
            ) from exc
        raise FocusLossError(
            f"{exc}; quarantined to {quarantine_dir}",
            run_dir=exc.run_dir,
            output_root=exc.output_root,
        ) from exc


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
    default_rounds: int | None,
    scenario_rounds: Mapping[str, int] | None,
    run_profile: str | None = None,
) -> int:
    if scenario_rounds is not None:
        override = scenario_rounds.get(workload_id)
        if override is not None:
            if (
                isinstance(override, bool)
                or not isinstance(override, int)
                or override < 1
            ):
                raise ValueError(
                    f"rounds for scenario {workload_id!r} must be >= 1"
                )
            return override
    if default_rounds is not None:
        if (
            isinstance(default_rounds, bool)
            or not isinstance(default_rounds, int)
            or default_rounds < 1
        ):
            raise ValueError("--rounds must be >= 1")
        return default_rounds
    if run_profile is not None:
        profile_rounds = RUN_PROFILE_ROUNDS.get(run_profile)
        if profile_rounds is None:
            raise ValueError(f"unknown run profile {run_profile!r}")
        rounds = profile_rounds.get(workload_id)
        if rounds is None:
            raise ValueError(
                f"run profile {run_profile!r} has no rounds for "
                f"workload {workload_id!r}"
            )
        return rounds
    return DEFAULT_ROUNDS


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
            value, allowed_workloads=PC_WORKLOADS
        )
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _parse_positive_finite_float_arg(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"must be a finite number > 0: {value!r}"
        ) from exc
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise argparse.ArgumentTypeError(
            f"must be a finite number > 0: {value!r}"
        )
    return parsed


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run black-box PC benchmarks with PresentMon and psutil."
    )
    parser.add_argument(
        "--config",
        default="configs/pc_targets.json",
        help="PC target configuration file.",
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
        choices=sorted(PC_WORKLOADS),
        help="Benchmark workload ID.",
    )
    parser.add_argument(
        "--profile",
        choices=("probe", "fast", "release"),
        default=None,
        help=(
            "Round preset for the selected workload. Explicit --rounds and "
            "--scenario-rounds take precedence."
        ),
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=None,
        help=(
            "Number of independent rounds to capture (default: 3 when "
            "--profile is omitted)."
        ),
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
        help="Declared cache state; use cold only after externally clearing caches.",
    )
    parser.add_argument(
        "--prepare-script",
        help="Override the configured save/scene preparation hook.",
    )
    parser.add_argument(
        "--workload-script",
        help="Override the configured fixed interaction loop hook.",
    )
    parser.add_argument(
        "--target-fps",
        type=_parse_positive_finite_float_arg,
        default=None,
        help=(
            "Target FPS for the 1.5x frame-budget jank metric; overrides the "
            "optional root config target_fps, defaulting to 60."
        ),
    )
    parser.add_argument(
        "--preflight-only",
        action="store_true",
        help="Run environment checks and print PREFLIGHT_OK without launching targets.",
    )
    parser.add_argument(
        "--focus-loss-min-fps-ratio",
        type=float,
        default=DEFAULT_FOCUS_LOSS_MIN_FPS_RATIO,
        help=(
            "Minimum avg_fps/target_fps ratio for steady-state workloads; "
            "0 disables the guard."
        ),
    )
    parser.add_argument(
        "--max-focus-loss-retries",
        type=int,
        default=DEFAULT_MAX_FOCUS_LOSS_RETRIES,
        help="Maximum same-round retries after a focus-loss rejection.",
    )
    parser.add_argument(
        "--max-consecutive-failures",
        type=int,
        default=DEFAULT_MAX_CONSECUTIVE_FAILURES,
        help="Abort the batch after this many consecutive failed runs.",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    return build_argument_parser().parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "--analysis-worker":
        return _analysis_worker_main(raw_argv[1:])
    args = parse_args(raw_argv)
    if args.rounds is not None and args.rounds < 1:
        print("run_pc_bench failed: --rounds must be >= 1", file=sys.stderr)
        return 2
    if not math.isfinite(args.cooldown_sec) or args.cooldown_sec < 0.0:
        print(
            "run_pc_bench failed: --cooldown-sec must be a finite number >= 0",
            file=sys.stderr,
        )
        return 2
    if args.round_start < 1:
        print(
            "run_pc_bench failed: --round-start must be >= 1",
            file=sys.stderr,
        )
        return 2
    if (
        not math.isfinite(args.focus_loss_min_fps_ratio)
        or not 0.0 <= args.focus_loss_min_fps_ratio <= 1.0
    ):
        print(
            "run_pc_bench failed: --focus-loss-min-fps-ratio must be "
            "finite and within [0, 1]",
            file=sys.stderr,
        )
        return 2
    if args.max_focus_loss_retries < 0:
        print(
            "run_pc_bench failed: --max-focus-loss-retries must be >= 0",
            file=sys.stderr,
        )
        return 2
    if args.max_consecutive_failures < 1:
        print(
            "run_pc_bench failed: --max-consecutive-failures must be >= 1",
            file=sys.stderr,
        )
        return 2
    engine_ids = args.engines if args.engines is not None else (args.engine,)
    if args.interleave and len(engine_ids) < 2:
        print(
            "run_pc_bench failed: --interleave requires --engines with at "
            "least two engines",
            file=sys.stderr,
        )
        return 2

    try:
        config = load_pc_config(args.config)
        for engine_id in engine_ids:
            if engine_id not in config.targets:
                raise PcBenchError(
                    f"engine {engine_id!r} is not configured; available: "
                    + ", ".join(sorted(config.targets))
                )
        if args.workload not in config.workloads:
            raise PcBenchError(
                f"workload {args.workload!r} is not configured"
            )
        scenario_rounds = args.scenario_rounds or {}
        unconfigured_scenarios = sorted(
            set(scenario_rounds) - set(config.workloads)
        )
        if unconfigured_scenarios:
            raise PcBenchError(
                "--scenario-rounds references unconfigured workload(s): "
                + ", ".join(unconfigured_scenarios)
            )
        workload = config.workloads[args.workload]
        rounds = resolve_round_count(
            workload.workload_id,
            args.rounds,
            scenario_rounds,
            run_profile=args.profile,
        )
        target_fps = resolve_target_fps(
            args.target_fps,
            getattr(config, "target_fps", None),
        )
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
        prepare_script, workload_script = _ensure_scripts_for_workload(
            workload, prepare_override, workload_override
        )
        output_root = Path(args.output_root).resolve()
        for engine_id in engine_ids:
            target = config.targets[engine_id]
            check_runtime_preconditions(
                config.presentmon_cli_path, target.executable_path
            )
        presentmon_version = detect_presentmon_version(
            config.presentmon_cli_path
        )
        if (
            config.presentmon_version_pin is not None
            and presentmon_version != config.presentmon_version_pin
        ):
            raise PreflightError(
                f"PresentMon version mismatch: configured "
                f"{config.presentmon_version_pin!r}, detected "
                f"{presentmon_version!r}"
            )
        _ensure_no_running_presentmon_sessions()
        target_process_names = [
            str(
                getattr(
                    config.targets[engine_id],
                    "process_name",
                    config.targets[engine_id].executable_path.name,
                )
            )
            for engine_id in engine_ids
        ]
        find_running_target_processes(target_process_names)
        check_batch_target_fps_consistency(
            output_root,
            target_fps=target_fps,
            engine_ids=engine_ids,
        )
    except KeyboardInterrupt:
        print("run_pc_bench interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError, PcBenchError, SchemaValidationError) as exc:
        print(f"run_pc_bench failed: {exc}", file=sys.stderr)
        return 1

    if args.preflight_only:
        profile_label = args.profile if args.profile is not None else "none"
        print(
            f"PREFLIGHT_OK profile={profile_label} rounds={rounds} "
            f"target_fps={target_fps:g} "
            f"presentmon_version={presentmon_version} "
            f"output_root={output_root}"
        )
        return 0

    try:
        engine_storage = {
            engine_id: probe_storage(
                package_path=config.targets[engine_id].package_path,
                install_dir=config.targets[engine_id].install_dir,
                excluded_directories=config.targets[engine_id].save_excludes,
            )
            for engine_id in engine_ids
        }
        device = collect_pc_metadata(presentmon_version)
        contexts = {
            engine_id: RuntimeContext(
                presentmon_version=presentmon_version,
                device=device,
                storage=engine_storage[engine_id],
            )
            for engine_id in engine_ids
        }
        schedule = build_run_schedule(
            engine_ids,
            rounds=rounds,
            round_start=args.round_start,
            interleave=args.interleave,
        )
        execution_order = (
            EXECUTION_ORDER_INTERLEAVED if args.interleave else None
        )
        multi_engine = len(engine_ids) > 1
        output_root.mkdir(parents=True, exist_ok=True)
    except KeyboardInterrupt:
        print("run_pc_bench interrupted", file=sys.stderr)
        return 130
    except (
        OSError,
        ValueError,
        PcBenchError,
        StorageProbeError,
        SchemaValidationError,
    ) as exc:
        print(f"run_pc_bench failed: {exc}", file=sys.stderr)
        return 1

    succeeded_runs = 0
    failed_runs = 0
    isolated_runs = 0
    consecutive_failures = 0
    for run_position, (round_index, engine_id) in enumerate(schedule):
        target = config.targets[engine_id]
        runtime_error: Exception | None = None
        focus_retry = 0
        while True:
            try:
                run_dir, summary = _run_single_round(
                    config=config,
                    target=target,
                    workload=workload,
                    round_index=round_index,
                    output_root=output_root,
                    cache_state=args.cache_state,
                    prepare_override=prepare_script,
                    workload_override=workload_script,
                    context=contexts[engine_id],
                    target_fps=target_fps,
                    execution_order=execution_order,
                    run_profile=args.profile,
                    focus_loss_min_fps_ratio=(
                        args.focus_loss_min_fps_ratio
                    ),
                )
            except FocusLossError as exc:
                isolated_runs += 1
                if focus_retry < args.max_focus_loss_retries:
                    focus_retry += 1
                    print(
                        "run_pc_bench warning: "
                        f"{exc}; retrying same round "
                        f"{focus_retry}/{args.max_focus_loss_retries}",
                        file=sys.stderr,
                    )
                    retry_delay = min(args.cooldown_sec, 5.0)
                    if retry_delay > 0.0:
                        try:
                            time.sleep(retry_delay)
                        except KeyboardInterrupt:
                            print(
                                "run_pc_bench interrupted",
                                file=sys.stderr,
                            )
                            return 130
                    continue
                runtime_error = exc
                break
            except PreflightError as exc:
                print(f"run_pc_bench failed: {exc}", file=sys.stderr)
                return 1
            except SchemaValidationError as exc:
                print(f"run_pc_bench failed: {exc}", file=sys.stderr)
                return 1
            except (
                PcBenchError,
                PresentMonParseError,
                VramProbeError,
                OSError,
                ValueError,
            ) as exc:
                runtime_error = exc
                break
            except KeyboardInterrupt:
                print("run_pc_bench interrupted", file=sys.stderr)
                return 130
            else:
                consecutive_failures = 0
                succeeded_runs += 1
                frame = summary["frame_pacing"]
                print(
                    f"OK {run_dir} | frames={frame['sample_frames']} "
                    f"avg_fps={frame['avg_fps']:.2f}"
                )
                break

        if runtime_error is not None:
            failed_runs += 1
            consecutive_failures += 1
            print(
                f"run_pc_bench failed: {runtime_error} "
                f"({consecutive_failures}/"
                f"{args.max_consecutive_failures})",
                file=sys.stderr,
            )
            if consecutive_failures >= args.max_consecutive_failures:
                remaining_runs = len(schedule) - (run_position + 1)
                print(
                    "run_pc_bench early stop: "
                    f"completed={succeeded_runs} failed={failed_runs} "
                    f"isolated={isolated_runs} "
                    f"remaining={remaining_runs}",
                    file=sys.stderr,
                )
                return 1

        if (
            multi_engine
            and run_position + 1 < len(schedule)
            and args.cooldown_sec > 0.0
        ):
            try:
                time.sleep(args.cooldown_sec)
            except KeyboardInterrupt:
                print("run_pc_bench interrupted", file=sys.stderr)
                return 130

    if failed_runs > 0:
        print(
            "run_pc_bench failed: batch completed with failures "
            f"(completed={succeeded_runs} failed={failed_runs} "
            f"isolated={isolated_runs})",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
