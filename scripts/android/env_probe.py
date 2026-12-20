from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.android.adb_client import AdbClient, AdbError
from scripts.android.config import (
    AndroidBenchConfig,
    AndroidTarget,
    load_android_config,
)
from scripts.android.meminfo_parser import (
    parse_activity_bound_sandboxed_pids,
    parse_package_uid,
    parse_process_list,
    select_target_processes,
)
from scripts.android.sf_latency_parser import (
    SurfaceFlingerParseError,
    parse_latency_text,
)


class EnvironmentProbeError(RuntimeError):
    pass


@dataclass(frozen=True)
class LayerProbe:
    name: str
    selector: str
    sampled_frames: int
    filtered_invalid_rows: int
    refresh_period_ns: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "selector": self.selector,
            "sampled_frames": self.sampled_frames,
            "filtered_invalid_rows": self.filtered_invalid_rows,
            "refresh_period_ns": self.refresh_period_ns,
        }


@dataclass(frozen=True)
class LayerDiscoveryResult:
    candidates: tuple[LayerProbe, ...]
    failures: tuple[str, ...]
    recommended_layer: str
    recommended_selector: str
    resolved_configured_layer: str | None
    configured_layer_valid: bool
    refresh_rate_hz: float

    def to_dict(self, configured_layer: str) -> dict[str, Any]:
        return {
            "configured_layer": configured_layer,
            "configured_layer_valid": self.configured_layer_valid,
            "resolved_configured_layer": self.resolved_configured_layer,
            "recommended_layer": self.recommended_layer,
            "recommended_selector": self.recommended_selector,
            "refresh_rate_hz": self.refresh_rate_hz,
            "valid_candidates": [
                candidate.to_dict() for candidate in self.candidates
            ],
            "verification_failures": list(self.failures),
            "suggested_config_value": self.recommended_selector,
        }


def parse_getprop(output: str) -> dict[str, str]:
    properties: dict[str, str] = {}
    pattern = re.compile(r"^\[([^\]]+)\]:\s*\[(.*)\]\s*$")
    for raw_line in output.splitlines():
        match = pattern.match(raw_line.strip())
        if match is not None:
            properties[match.group(1)] = match.group(2)
    if not properties:
        raise EnvironmentProbeError("getprop returned no property rows")
    return properties


def layer_selector(layer_name: str) -> str:
    return re.sub(r"#\d+$", "", layer_name)


def _extract_surfaceflinger_layer_name(line: str) -> str | None:
    text = line.strip()
    if not text:
        return None
    prefix = "RequestedLayerState{"
    if not text.startswith(prefix) or not text.endswith("}"):
        return text
    body = text[len(prefix) : -1]
    tokens = body.split()
    for index, token in enumerate(tokens):
        if re.fullmatch(r"(?:parentId|relativeParentId|z)=-?\d+", token):
            tokens = tokens[:index]
            break
    if (
        len(tokens) >= 2
        and re.fullmatch(r"[0-9a-fA-F]{5,}", tokens[0]) is not None
    ):
        tokens = tokens[1:]
    candidate = " ".join(tokens).strip()
    if (
        not candidate
        or "{" in candidate
        or candidate.startswith("Surface(name=")
        or re.search(r"#\d+$", candidate) is None
    ):
        return None
    return candidate


def parse_surfaceflinger_layer_names(output: str) -> tuple[str, ...]:
    names: set[str] = set()
    for line in output.splitlines():
        extracted = _extract_surfaceflinger_layer_name(line)
        if extracted is not None:
            names.add(extracted)
    if not names:
        raise EnvironmentProbeError(
            "dumpsys SurfaceFlinger --list contains no layer names"
        )
    return tuple(sorted(names))


def parse_wm_size(output: str) -> str:
    physical: str | None = None
    override: str | None = None
    for line in output.splitlines():
        match = re.search(r"(Physical|Override) size:\s*(\d+x\d+)", line)
        if match is None:
            continue
        if match.group(1) == "Physical":
            physical = match.group(2)
        else:
            override = match.group(2)
    resolution = override or physical
    if resolution is None:
        raise EnvironmentProbeError(
            f"cannot parse display resolution from wm size: {output!r}"
        )
    width_text, height_text = resolution.split("x", 1)
    if int(width_text) <= 0 or int(height_text) <= 0:
        raise EnvironmentProbeError(f"invalid display resolution: {resolution}")
    return resolution


def parse_wm_density(output: str) -> int:
    physical: int | None = None
    override: int | None = None
    for line in output.splitlines():
        match = re.search(r"(Physical|Override) density:\s*(\d+)", line)
        if match is None:
            continue
        if match.group(1) == "Physical":
            physical = int(match.group(2))
        else:
            override = int(match.group(2))
    density = override or physical
    if density is None or density <= 0:
        raise EnvironmentProbeError(
            f"cannot parse display density from wm density: {output!r}"
        )
    return density


def parse_mem_total_gb(output: str) -> float:
    match = re.search(r"^MemTotal:\s*(\d+)\s*kB\s*$", output, re.MULTILINE)
    if match is None or int(match.group(1)) <= 0:
        raise EnvironmentProbeError("cannot parse MemTotal from /proc/meminfo")
    ram_kb = int(match.group(1))
    return round(ram_kb / (1024.0 * 1024.0), 2)


def parse_online_cpu_count(output: str) -> int:
    text = output.strip()
    if not text:
        raise EnvironmentProbeError("CPU online mask is empty")
    count = 0
    for part in text.split(","):
        if "-" in part:
            start_text, end_text = part.split("-", 1)
            start = int(start_text)
            end = int(end_text)
            if end < start:
                raise EnvironmentProbeError(
                    f"invalid CPU online range: {part!r}"
                )
            count += end - start + 1
        else:
            int(part)
            count += 1
    if count <= 0:
        raise EnvironmentProbeError("CPU online mask reports no CPUs")
    return count


def parse_gles_renderer(output: str) -> str:
    gles_lines: list[str] = []
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("GLES:"):
            value = stripped.split(":", 1)[1].strip()
            if value:
                gles_lines.append(value)
    if not gles_lines:
        raise EnvironmentProbeError(
            "dumpsys SurfaceFlinger output has no GLES renderer line"
        )
    return gles_lines[0]


def parse_webview_update(output: str) -> tuple[str, str]:
    patterns = (
        re.compile(
            r"Current WebView package[^:]*:\s*\(\s*([^,\s]+)\s*,\s*([^)]+)\)",
            re.IGNORECASE,
        ),
        re.compile(
            r"Current WebView package[^:]*:\s*([^\s,]+)\s+version\s+([^\s]+)",
            re.IGNORECASE,
        ),
    )
    for pattern in patterns:
        match = pattern.search(output)
        if match is not None:
            return match.group(1).strip(), match.group(2).strip()
    raise EnvironmentProbeError(
        "cannot parse current WebView package/version from dumpsys webviewupdate"
    )


def parse_package_version(output: str) -> str:
    match = re.search(r"\bversionName=([^\s]+)", output)
    if match is None or not match.group(1).strip():
        raise EnvironmentProbeError(
            "dumpsys package output contains no versionName"
        )
    return match.group(1).strip()


def parse_package_names(output: str) -> set[str]:
    names = {
        line.strip().split(":", 1)[1]
        for line in output.splitlines()
        if line.strip().startswith("package:")
        and ":" in line
        and line.strip().split(":", 1)[1]
    }
    if not names:
        raise EnvironmentProbeError("pm list packages returned no packages")
    return names


def parse_screen_brightness(
    power_output: str,
    settings_output: str,
    display_output: str = "",
) -> tuple[float, str]:
    display_current_match = re.search(
        r"mCachedBrightnessInfo\.brightness=([0-9.]+)",
        display_output,
    )
    if display_current_match is None:
        display_current_match = re.search(
            r"Display Brightness=([0-9.]+)", display_output
        )
    display_min_match = re.search(
        r"mCachedBrightnessInfo\.brightnessMin=([0-9.]+)",
        display_output,
    )
    display_max_match = re.search(
        r"mCachedBrightnessInfo\.brightnessMax=([0-9.]+)",
        display_output,
    )
    if display_max_match is None:
        display_max_match = re.search(
            r"mScreenBrightnessNormalMaximum=([0-9.]+)",
            display_output,
        )
    if display_max_match is None:
        display_max_match = re.search(
            r"mScreenBrightnessRangeMaximum=([0-9.]+)",
            display_output,
        )
    if display_current_match is not None and display_max_match is not None:
        current_display = float(display_current_match.group(1))
        minimum_display = (
            float(display_min_match.group(1))
            if display_min_match is not None
            else 0.0
        )
        maximum_display = float(display_max_match.group(1))
        if (
            maximum_display <= minimum_display
            or current_display < minimum_display
            or current_display > maximum_display
        ):
            raise EnvironmentProbeError(
                "display brightness is outside its calibrated range"
            )
        percentage = (
            100.0
            * (current_display - minimum_display)
            / (maximum_display - minimum_display)
        )
        return round(percentage, 3), "dumpsys_display"

    raw_setting: int | None = None
    maximum: int | None = None
    current: int | None = None

    setting_match = re.search(
        r"mScreenBrightnessSetting=(-?\d+)", power_output
    )
    maximum_match = re.search(
        r"mScreenBrightnessSettingMaximum=(\d+)", power_output
    )
    actual_match = re.search(r"mActualBacklight=(\d+)", power_output)
    screen_match = re.search(r"mScreenBrightness=(-?\d+)", power_output)
    if setting_match is not None:
        raw_setting = int(setting_match.group(1))
    if maximum_match is not None:
        maximum = int(maximum_match.group(1))
    if actual_match is not None:
        current = int(actual_match.group(1))
    elif screen_match is not None and int(screen_match.group(1)) >= 0:
        current = int(screen_match.group(1))
    elif raw_setting is not None and raw_setting >= 0:
        current = raw_setting

    settings_value = settings_output.strip()
    if settings_value.isdigit():
        settings_brightness = int(settings_value)
        if current is None:
            current = settings_brightness
        if raw_setting is None:
            raw_setting = settings_brightness

    if current is None or maximum is None or maximum <= 0:
        raise EnvironmentProbeError(
            "cannot determine current screen brightness and maximum setting"
        )
    if current < 0 or current > maximum:
        raise EnvironmentProbeError(
            f"screen brightness {current} is outside 0..{maximum}"
        )
    return round(100.0 * current / maximum, 3), "dumpsys_power"


def _read_backlight_brightness(client: AdbClient) -> tuple[float, str] | None:
    candidates_text = client.shell(
        ["ls", "/sys/class/backlight"], check=False
    )
    names = [
        line.strip()
        for line in candidates_text.splitlines()
        if line.strip() and " " not in line.strip()
    ]
    for name in sorted(names):
        root = f"/sys/class/backlight/{name}"
        brightness_text = client.shell(
            ["cat", f"{root}/brightness"], check=False
        ).strip()
        maximum_text = client.shell(
            ["cat", f"{root}/max_brightness"], check=False
        ).strip()
        if not brightness_text.isdigit() or not maximum_text.isdigit():
            continue
        brightness = int(brightness_text)
        maximum = int(maximum_text)
        if maximum <= 0 or brightness > maximum:
            continue
        return round(100.0 * brightness / maximum, 3), f"sysfs:{root}"
    return None


def discover_target_layer(
    client: AdbClient,
    target: AndroidTarget,
) -> LayerDiscoveryResult:
    layer_list = client.shell(["dumpsys", "SurfaceFlinger", "--list"])
    all_layers = tuple(
        layer
        for layer in parse_surfaceflinger_layer_names(layer_list)
        if target.package_name in layer
    )
    if not all_layers:
        raise EnvironmentProbeError(
            f"no SurfaceFlinger layers contain package {target.package_name!r}"
        )

    valid: list[LayerProbe] = []
    failures: list[str] = []
    refresh_period_ns: int | None = None
    for layer in all_layers:
        try:
            latency_output = client.shell(
                ["dumpsys", "SurfaceFlinger", "--latency", layer]
            )
            snapshot = parse_latency_text(latency_output)
        except (AdbError, SurfaceFlingerParseError) as exc:
            failures.append(f"{layer}: {exc}")
            continue
        if not snapshot.frames:
            failures.append(f"{layer}: no non-zero actualPresentTime rows")
            continue
        valid.append(
            LayerProbe(
                name=layer,
                selector=layer_selector(layer),
                sampled_frames=len(snapshot.frames),
                filtered_invalid_rows=snapshot.filtered_invalid_rows,
                refresh_period_ns=snapshot.refresh_period_ns,
            )
        )
        if refresh_period_ns is None:
            refresh_period_ns = snapshot.refresh_period_ns

    if not valid or refresh_period_ns is None:
        raise EnvironmentProbeError(
            "no package-associated SurfaceFlinger layer produced non-zero "
            "--latency frames; diagnostics: " + " | ".join(failures)
        )

    def rank(probe: LayerProbe) -> tuple[int, str]:
        score = 0
        lowered = probe.name.casefold()
        if "surfaceview" in lowered:
            score += 100
        if lowered.startswith(target.package_name.casefold()):
            score += 30
        if target.main_activity.casefold() in lowered:
            score += 20
        if any(
            marker in lowered
            for marker in ("background", "dim layer", "navigationbar", "statusbar")
        ):
            score -= 200
        return score, probe.name

    recommended = max(valid, key=rank)
    configured_matches = [
        probe
        for probe in valid
        if probe.name == target.surfaceflinger_layer
        or probe.selector == target.surfaceflinger_layer
    ]
    configured_valid = len(configured_matches) == 1
    resolved_configured_layer = (
        configured_matches[0].name if configured_valid else None
    )
    return LayerDiscoveryResult(
        candidates=tuple(valid),
        failures=tuple(failures),
        recommended_layer=recommended.name,
        recommended_selector=recommended.selector,
        resolved_configured_layer=resolved_configured_layer,
        configured_layer_valid=configured_valid,
        refresh_rate_hz=round(
            1_000_000_000.0 / refresh_period_ns, 3
        ),
    )


def collect_environment(
    client: AdbClient,
    config: AndroidBenchConfig,
    target: AndroidTarget,
) -> dict[str, Any]:
    properties = parse_getprop(client.shell(["getprop"]))
    manufacturer = properties.get("ro.product.manufacturer", "").strip()
    model = (
        properties.get("ro.product.model", "").strip()
        or properties.get("ro.product.device", "").strip()
    )
    if not model:
        raise EnvironmentProbeError("device model property is unavailable")
    full_model = " ".join(part for part in (manufacturer, model) if part)

    soc_candidates = (
        properties.get("ro.soc.model", "").strip(),
        properties.get("ro.hardware.chipname", "").strip(),
        properties.get("ro.board.platform", "").strip(),
        properties.get("ro.product.board", "").strip(),
    )
    soc = next((value for value in soc_candidates if value), "")
    if not soc:
        raise EnvironmentProbeError("SoC property is unavailable")

    android_release = properties.get("ro.build.version.release", "").strip()
    android_sdk = properties.get("ro.build.version.sdk", "").strip()
    if not android_release or not android_sdk:
        raise EnvironmentProbeError("Android version/API level is unavailable")

    ram_gb = parse_mem_total_gb(client.shell(["cat", "/proc/meminfo"]))
    resolution = parse_wm_size(client.shell(["wm", "size"]))
    density = parse_wm_density(client.shell(["wm", "density"]))
    cpu_online = client.shell(
        ["cat", "/sys/devices/system/cpu/online"]
    )
    logical_cpu_count = parse_online_cpu_count(cpu_online)

    surfaceflinger_dump = client.shell(["dumpsys", "SurfaceFlinger"])
    gpu = parse_gles_renderer(surfaceflinger_dump)
    display_dump = client.shell(["dumpsys", "display"])

    webview_package, webview_version = parse_webview_update(
        client.shell(["dumpsys", "webviewupdate"])
    )
    package_names = parse_package_names(client.shell(["pm", "list", "packages"]))
    chrome_version: str | None = None
    for chrome_package in (
        "com.android.chrome",
        "com.chrome.beta",
        "com.chrome.dev",
        "com.chrome.canary",
    ):
        if chrome_package in package_names:
            chrome_version = parse_package_version(
                client.shell(["dumpsys", "package", chrome_package])
            )
            break
    combined_webview_version = f"{webview_package} {webview_version}"
    if chrome_version is not None:
        combined_webview_version += f"; Chrome {chrome_version}"

    backlight = _read_backlight_brightness(client)
    if backlight is not None:
        brightness_pct, brightness_source = backlight
    else:
        brightness_pct, brightness_source = parse_screen_brightness(
            client.shell(["dumpsys", "power"]),
            client.shell(["settings", "get", "system", "screen_brightness"]),
            display_dump,
        )
    brightness_mode_text = client.shell(
        ["settings", "get", "system", "screen_brightness_mode"]
    ).strip()
    brightness_mode = {
        "0": "manual",
        "1": "automatic",
    }.get(brightness_mode_text, f"unknown:{brightness_mode_text}")

    layer_discovery = discover_target_layer(client, target)
    package_uid = parse_package_uid(
        client.shell(["dumpsys", "package", target.package_name])
    )
    sandboxed_pids = parse_activity_bound_sandboxed_pids(
        client.shell(["dumpsys", "activity", "processes"]),
        target.package_name,
    )
    selected_processes = select_target_processes(
        parse_process_list(
            client.shell(["ps", "-A", "-o", "PID,USER,NAME"])
        ),
        package_name=target.package_name,
        package_uid=package_uid,
        additional_pids=sandboxed_pids,
    )
    return {
        "device": {
            "model": full_model,
            "soc_or_cpu": soc,
            "gpu": gpu,
            "ram_gb": ram_gb,
            "os_version": f"Android {android_release} (API {android_sdk})",
            "webview_version": combined_webview_version,
            "display_resolution": resolution,
            "refresh_rate_hz": layer_discovery.refresh_rate_hz,
            "brightness_pct": brightness_pct,
        },
        "android": {
            "manufacturer": manufacturer or None,
            "webview_package": webview_package,
            "webview_version": webview_version,
            "chrome_version": chrome_version,
            "display_density_dpi": density,
            "brightness_source": brightness_source,
            "brightness_mode": brightness_mode,
            "logical_cpu_count": logical_cpu_count,
            "battery_sysfs_root": config.battery_sysfs_root,
            "target_processes": [
                {
                    "pid": entry.pid,
                    "name": entry.name,
                    "sandboxed_webview": entry.pid in sandboxed_pids,
                }
                for entry in selected_processes
            ],
        },
        "surfaceflinger": layer_discovery.to_dict(
            target.surfaceflinger_layer
        ),
    }


def _select_serial(
    config: AndroidBenchConfig,
    requested: str | None,
    selected_engines: Sequence[str],
) -> str:
    if requested is not None:
        return requested
    addresses = {
        config.targets[engine].wireless_adb_address
        for engine in selected_engines
    }
    if len(addresses) == 1:
        return next(iter(addresses))
    raise EnvironmentProbeError(
        "multiple wireless ADB addresses are configured; pass --serial explicitly"
    )


def _launch_target_for_probe(
    client: AdbClient, target: AndroidTarget
) -> None:
    output = client.shell(
        ["am", "start", "-W", "-n", target.component],
        timeout_seconds=60.0,
    )
    if "Error:" in output or "Exception" in output:
        raise EnvironmentProbeError(
            f"cannot launch {target.component} for layer discovery: {output}"
        )
    time.sleep(2.0)


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Probe Android environment metadata and verify "
            "package-specific SurfaceFlinger layers."
        )
    )
    parser.add_argument(
        "--config", default="configs/android_targets.json", help="Android config."
    )
    parser.add_argument("--serial", help="Wireless ADB serial in HOST:PORT form.")
    parser.add_argument(
        "--engine",
        action="append",
        help="Configured engine_id to probe; may be repeated.",
    )
    parser.add_argument(
        "--no-launch",
        action="store_true",
        help="Do not launch each configured target before probing layers.",
    )
    parser.add_argument("--output", help="Optional JSON output path.")
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    return build_argument_parser().parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_android_config(args.config)
        selected_engines = args.engine or sorted(config.targets)
        for engine in selected_engines:
            if engine not in config.targets:
                raise EnvironmentProbeError(
                    f"engine {engine!r} is not configured; available: "
                    + ", ".join(sorted(config.targets))
                )
        serial = _select_serial(config, args.serial, selected_engines)
        client = AdbClient(config.adb_path, serial=serial)
        client.ensure_ready(serial)
        payload = {
            "serial": serial,
            "targets": {},
        }
        for engine in selected_engines:
            target = config.targets[engine]
            if not args.no_launch:
                _launch_target_for_probe(client, target)
            target_payload = collect_environment(client, config, target)
            payload["targets"][engine] = target_payload
            recommendation = target_payload["surfaceflinger"][
                "recommended_selector"
            ]
            print(
                f"{engine}: suggested surfaceflinger_layer={recommendation!r}",
                file=sys.stderr,
            )
    except (
        AdbError,
        EnvironmentProbeError,
        SurfaceFlingerParseError,
        OSError,
        ValueError,
    ) as exc:
        print(f"env_probe failed: {exc}", file=sys.stderr)
        return 1

    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
