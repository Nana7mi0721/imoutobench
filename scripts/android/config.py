from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from scripts.report.schema import SPEC_VERSION, SUITE_NAME

ANDROID_WORKLOADS = frozenset({"S1", "S2", "S3a", "S3b", "S4"})
D2_LATENCY_KINDS = frozenset(
    {"cold_start_tti", "save_load", "night_ui_open"}
)
CAPTURE_BACKENDS = frozenset({"adb", "scrcpy"})
DEFAULT_REMOTE_CAPTURE_DIR = "/data/local/tmp/imoutobench"
ROOT_DIR = Path(__file__).resolve().parents[2]


class AndroidConfigError(ValueError):
    pass


@dataclass(frozen=True)
class RoiConfig:
    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True)
class D2Settings:
    kind: str
    reference_image: Path | None
    record_seconds: float
    roi: RoiConfig | None
    mse_threshold: float
    ssim_threshold: float
    consecutive_frames: int


@dataclass(frozen=True)
class ReferenceFrameSettings:
    reference_image: Path
    roi: RoiConfig | None
    mse_threshold: float
    ssim_threshold: float


@dataclass(frozen=True)
class AndroidTarget:
    engine_id: str
    display_name: str
    engine_version: str
    package_name: str
    main_activity: str
    surfaceflinger_layer: str
    wireless_adb_address: str
    bedroom_reference: ReferenceFrameSettings | None = None
    recovery_dialog_reference: ReferenceFrameSettings | None = None
    d2_reference_overrides: Mapping[str, ReferenceFrameSettings] = field(
        default_factory=dict
    )
    load_reference_overrides: Mapping[str, ReferenceFrameSettings] = field(
        default_factory=dict
    )
    engine_ready_reference: ReferenceFrameSettings | None = None
    intro_duration_ms: float = 0.0
    workload_overrides: Mapping[str, "AndroidWorkloadOverride"] = field(
        default_factory=dict
    )

    @property
    def component(self) -> str:
        return f"{self.package_name}/{self.main_activity}"


@dataclass(frozen=True)
class AndroidWorkload:
    workload_id: str
    save_entry: str
    sample_seconds: float
    capture_seconds: float
    prepare_script: Path | None
    workload_script: Path | None
    pre_advance_script: Path | None
    d2: D2Settings | None


@dataclass(frozen=True)
class AndroidWorkloadOverride:
    save_entry: str | None = None
    prepare_script: Path | None = None
    prepare_script_set: bool = False
    workload_script: Path | None = None
    workload_script_set: bool = False
    pre_advance_script: Path | None = None
    pre_advance_script_set: bool = False


@dataclass(frozen=True)
class SamplingSettings:
    trim_seconds: float
    sf_poll_interval_seconds: float
    meminfo_interval_seconds: float
    battery_poll_interval_seconds: float
    idle_power_seconds: float
    s3b_stability_seconds: float


@dataclass(frozen=True)
class AndroidBenchConfig:
    source_path: Path
    digest: str
    adb_path: str
    battery_sysfs_root: str
    sampling: SamplingSettings
    targets: dict[str, AndroidTarget]
    workloads: dict[str, AndroidWorkload]
    capture_backend: str
    remote_capture_dir: str
    scrcpy_path: str
    macro_profiles_path: Path


def _require_string(
    data: Mapping[str, Any], key: str, context: str
) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise AndroidConfigError(f"{context}.{key} must be a non-empty string")
    return value.strip()


def _optional_string(
    data: Mapping[str, Any], key: str, context: str
) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise AndroidConfigError(
            f"{context}.{key} must be a non-empty string or null"
        )
    return value.strip()


def _positive_number(
    value: Any, context: str, *, allow_zero: bool = False
) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(float(value))
        or (float(value) < 0.0 if allow_zero else float(value) <= 0.0)
    ):
        relation = ">= 0" if allow_zero else "> 0"
        raise AndroidConfigError(
            f"{context} must be a finite number {relation}"
        )
    return float(value)


def _integer(value: Any, context: str, *, minimum: int = 0) -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or value < minimum
    ):
        raise AndroidConfigError(
            f"{context} must be an integer >= {minimum}"
        )
    return value


def _resolve_path(base_dir: Path, value: str | None) -> Path | None:
    if value is None:
        return None
    path = Path(value)
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


def _load_roi(raw: Any, context: str) -> RoiConfig | None:
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        try:
            return RoiConfig(
                x=_integer(raw.get("x"), f"{context}.x"),
                y=_integer(raw.get("y"), f"{context}.y"),
                width=_integer(raw.get("width"), f"{context}.width", minimum=1),
                height=_integer(
                    raw.get("height"), f"{context}.height", minimum=1
                ),
            )
        except AndroidConfigError:
            raise
    if isinstance(raw, list) and len(raw) == 4:
        return RoiConfig(
            x=_integer(raw[0], f"{context}[0]"),
            y=_integer(raw[1], f"{context}[1]"),
            width=_integer(raw[2], f"{context}[2]", minimum=1),
            height=_integer(raw[3], f"{context}[3]", minimum=1),
        )
    raise AndroidConfigError(
        f"{context} must be null, an X/Y/WIDTH/HEIGHT object, or a 4-item array"
    )


def _load_d2(
    raw: Any, context: str, base_dir: Path
) -> D2Settings | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise AndroidConfigError(f"{context} must be an object or null")
    kind = _require_string(raw, "kind", context)
    if kind not in D2_LATENCY_KINDS:
        raise AndroidConfigError(
            f"{context}.kind must be one of {', '.join(sorted(D2_LATENCY_KINDS))}"
        )
    reference = _resolve_path(
        base_dir, _optional_string(raw, "reference_image", context)
    )
    record_seconds = _positive_number(
        raw.get("record_seconds", 20.0), f"{context}.record_seconds"
    )
    if record_seconds > 180.0:
        raise AndroidConfigError(
            f"{context}.record_seconds must be <= 180 for Android screenrecord"
        )
    mse_threshold = _positive_number(
        raw.get("mse_threshold", 100.0),
        f"{context}.mse_threshold",
        allow_zero=True,
    )
    ssim_threshold_raw = raw.get("ssim_threshold", 0.98)
    if (
        not isinstance(ssim_threshold_raw, (int, float))
        or isinstance(ssim_threshold_raw, bool)
        or not math.isfinite(float(ssim_threshold_raw))
        or not -1.0 <= float(ssim_threshold_raw) <= 1.0
    ):
        raise AndroidConfigError(
            f"{context}.ssim_threshold must be within [-1, 1]"
        )
    return D2Settings(
        kind=kind,
        reference_image=reference,
        record_seconds=record_seconds,
        roi=_load_roi(raw.get("roi"), f"{context}.roi"),
        mse_threshold=mse_threshold,
        ssim_threshold=float(ssim_threshold_raw),
        consecutive_frames=_integer(
            raw.get("consecutive_frames", 3),
            f"{context}.consecutive_frames",
            minimum=1,
        ),
    )


def _load_reference_frame(
    raw: Any, context: str, base_dir: Path
) -> ReferenceFrameSettings | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise AndroidConfigError(f"{context} must be an object or null")
    reference_image = _resolve_path(
        base_dir, _require_string(raw, "reference_image", context)
    )
    assert reference_image is not None
    mse_threshold = _positive_number(
        raw.get("mse_threshold", 100.0),
        f"{context}.mse_threshold",
        allow_zero=True,
    )
    ssim_threshold_raw = raw.get("ssim_threshold", 0.98)
    if (
        not isinstance(ssim_threshold_raw, (int, float))
        or isinstance(ssim_threshold_raw, bool)
        or not math.isfinite(float(ssim_threshold_raw))
        or not -1.0 <= float(ssim_threshold_raw) <= 1.0
    ):
        raise AndroidConfigError(
            f"{context}.ssim_threshold must be within [-1, 1]"
        )
    return ReferenceFrameSettings(
        reference_image=reference_image,
        roi=_load_roi(raw.get("roi"), f"{context}.roi"),
        mse_threshold=mse_threshold,
        ssim_threshold=float(ssim_threshold_raw),
    )


def _load_intro_duration_ms(raw: Any, context: str) -> float:
    if raw is None:
        return 0.0
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise AndroidConfigError(f"{context} must be a non-negative number")
    value = float(raw)
    if not math.isfinite(value) or value < 0.0:
        raise AndroidConfigError(f"{context} must be a finite number >= 0")
    return value


def _load_d2_reference_overrides(
    raw: Any,
    context: str,
    base_dir: Path,
) -> dict[str, ReferenceFrameSettings]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise AndroidConfigError(f"{context} must be an object or null")
    overrides: dict[str, ReferenceFrameSettings] = {}
    for workload_id, item in raw.items():
        if workload_id not in ANDROID_WORKLOADS:
            raise AndroidConfigError(
                f"{context} has unsupported workload_id {workload_id!r}"
            )
        settings = _load_reference_frame(
            item, f"{context}.{workload_id}", base_dir
        )
        if settings is None:
            raise AndroidConfigError(
                f"{context}.{workload_id} must be a reference object"
            )
        overrides[workload_id] = settings
    return overrides


def _load_load_reference_overrides(
    raw: Any,
    context: str,
    base_dir: Path,
) -> dict[str, ReferenceFrameSettings]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise AndroidConfigError(f"{context} must be an object or null")
    overrides: dict[str, ReferenceFrameSettings] = {}
    for workload_id, item in raw.items():
        if workload_id not in ANDROID_WORKLOADS:
            raise AndroidConfigError(
                f"{context} has unsupported workload_id {workload_id!r}"
            )
        settings = _load_reference_frame(
            item, f"{context}.{workload_id}", base_dir
        )
        if settings is None:
            raise AndroidConfigError(
                f"{context}.{workload_id} must be a reference object"
            )
        overrides[workload_id] = settings
    return overrides


_WORKLOAD_OVERRIDE_KEYS = frozenset(
    {
        "save_entry",
        "prepare_script",
        "workload_script",
        "pre_advance_script",
    }
)


def _load_workload_overrides(
    raw: Any,
    context: str,
    base_dir: Path,
) -> dict[str, AndroidWorkloadOverride]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise AndroidConfigError(f"{context} must be an object or null")
    overrides: dict[str, AndroidWorkloadOverride] = {}
    for workload_id, item in raw.items():
        item_context = f"{context}.{workload_id}"
        if workload_id not in ANDROID_WORKLOADS:
            raise AndroidConfigError(
                f"{context} has unsupported workload_id {workload_id!r}"
            )
        if not isinstance(item, Mapping):
            raise AndroidConfigError(f"{item_context} must be an object")
        unknown_keys = sorted(set(item) - _WORKLOAD_OVERRIDE_KEYS)
        if unknown_keys:
            raise AndroidConfigError(
                f"{item_context} has unsupported key(s): "
                + ", ".join(unknown_keys)
            )
        overrides[workload_id] = AndroidWorkloadOverride(
            save_entry=(
                _require_string(item, "save_entry", item_context)
                if "save_entry" in item
                else None
            ),
            prepare_script=(
                _resolve_path(
                    base_dir,
                    _optional_string(item, "prepare_script", item_context),
                )
                if "prepare_script" in item
                else None
            ),
            prepare_script_set="prepare_script" in item,
            workload_script=(
                _resolve_path(
                    base_dir,
                    _optional_string(item, "workload_script", item_context),
                )
                if "workload_script" in item
                else None
            ),
            workload_script_set="workload_script" in item,
            pre_advance_script=(
                _resolve_path(
                    base_dir,
                    _optional_string(item, "pre_advance_script", item_context),
                )
                if "pre_advance_script" in item
                else None
            ),
            pre_advance_script_set="pre_advance_script" in item,
        )
    return overrides


def resolve_android_workload(
    target: AndroidTarget,
    workload: AndroidWorkload,
) -> AndroidWorkload:
    override = target.workload_overrides.get(workload.workload_id)
    if override is None:
        return workload
    updates: dict[str, Any] = {}
    if override.save_entry is not None:
        updates["save_entry"] = override.save_entry
    if override.prepare_script_set:
        updates["prepare_script"] = override.prepare_script
    if override.workload_script_set:
        updates["workload_script"] = override.workload_script
    if override.pre_advance_script_set:
        updates["pre_advance_script"] = override.pre_advance_script
    return replace(workload, **updates) if updates else workload


def _load_target(base_dir: Path, raw: Any, index: int) -> AndroidTarget:
    context = f"targets[{index}]"
    if not isinstance(raw, Mapping):
        raise AndroidConfigError(f"{context} must be an object")
    engine_id = _require_string(raw, "engine_id", context)
    display_name = (
        _require_string(raw, "display_name", context)
        if "display_name" in raw
        else engine_id
    )
    return AndroidTarget(
        engine_id=engine_id,
        display_name=display_name,
        engine_version=_require_string(raw, "engine_version", context),
        package_name=_require_string(raw, "package_name", context),
        main_activity=_require_string(raw, "main_activity", context),
        surfaceflinger_layer=_require_string(
            raw, "surfaceflinger_layer", context
        ),
        wireless_adb_address=_require_string(
            raw, "wireless_adb_address", context
        ),
        bedroom_reference=_load_reference_frame(
            raw.get("bedroom_reference"), f"{context}.bedroom_reference", base_dir
        ),
        recovery_dialog_reference=_load_reference_frame(
            raw.get("recovery_dialog_reference"),
            f"{context}.recovery_dialog_reference",
            base_dir,
        ),
        d2_reference_overrides=_load_d2_reference_overrides(
            raw.get("d2_reference_overrides"),
            f"{context}.d2_reference_overrides",
            base_dir,
        ),
        load_reference_overrides=_load_load_reference_overrides(
            raw.get("load_reference_overrides"),
            f"{context}.load_reference_overrides",
            base_dir,
        ),
        engine_ready_reference=_load_reference_frame(
            raw.get("engine_ready_reference"),
            f"{context}.engine_ready_reference",
            base_dir,
        ),
        intro_duration_ms=_load_intro_duration_ms(
            raw.get("intro_duration_ms"), f"{context}.intro_duration_ms"
        ),
        workload_overrides=_load_workload_overrides(
            raw.get("workload_overrides"),
            f"{context}.workload_overrides",
            base_dir,
        ),
    )


def _load_workload(
    raw: Any, index: int, base_dir: Path, trim_seconds: float
) -> AndroidWorkload:
    context = f"workloads[{index}]"
    if not isinstance(raw, Mapping):
        raise AndroidConfigError(f"{context} must be an object")
    workload_id = _require_string(raw, "workload_id", context)
    if workload_id not in ANDROID_WORKLOADS:
        raise AndroidConfigError(
            f"{context}.workload_id must be one of "
            + ", ".join(sorted(ANDROID_WORKLOADS))
        )
    sample_seconds = _positive_number(
        raw.get("sample_seconds"), f"{context}.sample_seconds"
    )
    default_capture = sample_seconds + 2.0 * trim_seconds
    capture_seconds = _positive_number(
        raw.get("capture_seconds", default_capture),
        f"{context}.capture_seconds",
    )
    if abs(capture_seconds - 2.0 * trim_seconds - sample_seconds) > 1e-6:
        raise AndroidConfigError(
            f"{context}.capture_seconds must equal sample_seconds + "
            f"2 * trim_seconds ({default_capture:g}s)"
        )
    return AndroidWorkload(
        workload_id=workload_id,
        save_entry=_require_string(raw, "save_entry", context),
        sample_seconds=sample_seconds,
        capture_seconds=capture_seconds,
        prepare_script=_resolve_path(
            base_dir, _optional_string(raw, "prepare_script", context)
        ),
        workload_script=_resolve_path(
            base_dir, _optional_string(raw, "workload_script", context)
        ),
        pre_advance_script=_resolve_path(
            base_dir, _optional_string(raw, "pre_advance_script", context)
        ),
        d2=_load_d2(raw.get("d2"), f"{context}.d2", base_dir),
    )


def load_android_config(path: str | Path) -> AndroidBenchConfig:
    config_path = Path(path).resolve()
    try:
        raw_bytes = config_path.read_bytes()
        config = json.loads(raw_bytes.decode("utf-8-sig"))
    except OSError as exc:
        raise AndroidConfigError(
            f"cannot read Android config {config_path}: {exc}"
        ) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AndroidConfigError(
            f"invalid Android config JSON {config_path}: {exc}"
        ) from exc
    if not isinstance(config, dict):
        raise AndroidConfigError("Android config root must be an object")
    if (
        config.get("suite") != SUITE_NAME
        or config.get("spec_version") != SPEC_VERSION
    ):
        raise AndroidConfigError(
            f"Android config must declare suite={SUITE_NAME!r} and "
            f"spec_version={SPEC_VERSION!r}"
        )

    sampling_raw = config.get("sampling")
    if not isinstance(sampling_raw, Mapping):
        raise AndroidConfigError("root.sampling must be an object")
    trim_seconds = _positive_number(
        sampling_raw.get("trim_seconds", 3.0),
        "sampling.trim_seconds",
        allow_zero=True,
    )
    sampling = SamplingSettings(
        trim_seconds=trim_seconds,
        sf_poll_interval_seconds=_positive_number(
            sampling_raw.get("sf_poll_interval_seconds", 0.5),
            "sampling.sf_poll_interval_seconds",
        ),
        meminfo_interval_seconds=_positive_number(
            sampling_raw.get("meminfo_interval_seconds", 2.0),
            "sampling.meminfo_interval_seconds",
        ),
        battery_poll_interval_seconds=_positive_number(
            sampling_raw.get("battery_poll_interval_seconds", 2.0),
            "sampling.battery_poll_interval_seconds",
        ),
        idle_power_seconds=_positive_number(
            sampling_raw.get("idle_power_seconds", 10.0),
            "sampling.idle_power_seconds",
        ),
        s3b_stability_seconds=_positive_number(
            sampling_raw.get("s3b_stability_seconds", 3.0),
            "sampling.s3b_stability_seconds",
        ),
    )

    raw_targets = config.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise AndroidConfigError("root.targets must be a non-empty array")
    targets: dict[str, AndroidTarget] = {}
    for index, raw_target in enumerate(raw_targets):
        target = _load_target(config_path.parent, raw_target, index)
        if target.engine_id in targets:
            raise AndroidConfigError(
                f"duplicate target engine_id {target.engine_id!r}"
            )
        targets[target.engine_id] = target

    raw_workloads = config.get("workloads")
    if not isinstance(raw_workloads, list) or not raw_workloads:
        raise AndroidConfigError("root.workloads must be a non-empty array")
    workloads: dict[str, AndroidWorkload] = {}
    for index, raw_workload in enumerate(raw_workloads):
        workload = _load_workload(
            raw_workload, index, config_path.parent, sampling.trim_seconds
        )
        if workload.workload_id in workloads:
            raise AndroidConfigError(
                f"duplicate workload_id {workload.workload_id!r}"
            )
        workloads[workload.workload_id] = workload

    capture_backend = config.get("capture_backend", "adb")
    if not isinstance(capture_backend, str) or capture_backend not in CAPTURE_BACKENDS:
        raise AndroidConfigError(
            "root.capture_backend must be one of "
            + ", ".join(sorted(CAPTURE_BACKENDS))
        )
    remote_capture_dir = config.get(
        "remote_capture_dir", DEFAULT_REMOTE_CAPTURE_DIR
    )
    if (
        not isinstance(remote_capture_dir, str)
        or not remote_capture_dir.strip()
        or not remote_capture_dir.startswith("/")
        or "\x00" in remote_capture_dir
    ):
        raise AndroidConfigError(
            "root.remote_capture_dir must be a non-empty absolute Android path"
        )
    remote_capture_dir = remote_capture_dir.strip().rstrip("/") or "/"
    scrcpy_path = config.get("scrcpy_path", "scrcpy")
    if not isinstance(scrcpy_path, str) or not scrcpy_path.strip():
        raise AndroidConfigError("root.scrcpy_path must be a non-empty string")
    scrcpy_path = scrcpy_path.strip()
    if (
        "/" in scrcpy_path
        or "\\" in scrcpy_path
        or scrcpy_path.startswith(".")
    ):
        resolved_scrcpy = _resolve_path(config_path.parent, scrcpy_path)
        assert resolved_scrcpy is not None
        scrcpy_path = str(resolved_scrcpy)
    macro_profiles_raw = config.get("macro_profiles_path")
    if macro_profiles_raw is None:
        macro_profiles_path = (
            ROOT_DIR / "fixtures" / "macros" / "android_profiles.json"
        ).resolve()
    else:
        if (
            not isinstance(macro_profiles_raw, str)
            or not macro_profiles_raw.strip()
        ):
            raise AndroidConfigError(
                "root.macro_profiles_path must be a non-empty string"
            )
        macro_profiles_path = _resolve_path(
            config_path.parent, macro_profiles_raw.strip()
        )
        assert macro_profiles_path is not None

    return AndroidBenchConfig(
        source_path=config_path,
        digest=hashlib.sha256(raw_bytes).hexdigest(),
        adb_path=_require_string(config, "adb_path", "root"),
        battery_sysfs_root=_require_string(
            config, "battery_sysfs_root", "root"
        ),
        sampling=sampling,
        targets=targets,
        workloads=workloads,
        capture_backend=capture_backend,
        remote_capture_dir=remote_capture_dir,
        scrcpy_path=scrcpy_path,
        macro_profiles_path=macro_profiles_path,
    )
