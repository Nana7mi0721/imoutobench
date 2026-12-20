from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.android.adb_client import AdbClient, AdbError


class BatteryProbeError(RuntimeError):
    pass


class BatteryChargingError(BatteryProbeError):
    pass


@dataclass(frozen=True)
class DumpsysBatteryState:
    ac_powered: bool
    usb_powered: bool
    wireless_powered: bool
    status_code: int | None
    charge_counter_uah: int | None = None
    voltage_mv: int | None = None
    temperature_tenths_c: int | None = None

    @property
    def externally_powered(self) -> bool:
        return self.ac_powered or self.usb_powered or self.wireless_powered

    @property
    def status_name(self) -> str | None:
        if self.status_code is None:
            return None
        return {
            1: "Unknown",
            2: "Charging",
            3: "Discharging",
            4: "Not charging",
            5: "Full",
        }.get(self.status_code, f"status_{self.status_code}")

    @property
    def charge_counter_available(self) -> bool:
        return (
            self.charge_counter_uah is not None
            and self.charge_counter_uah > 0
            and self.voltage_mv is not None
            and self.voltage_mv > 0
            and self.temperature_tenths_c is not None
        )


@dataclass(frozen=True)
class RawBatterySample:
    current_raw: int
    voltage_raw: int
    temperature_raw: int
    status: str
    elapsed_seconds: float | None = None


@dataclass(frozen=True)
class BatteryCalibration:
    current_source_unit: str
    voltage_source_unit: str
    temperature_scale: str
    discharge_current_sign: str
    sign_consistency_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_source_unit": self.current_source_unit,
            "voltage_source_unit": self.voltage_source_unit,
            "temperature_scale": self.temperature_scale,
            "discharge_current_sign": self.discharge_current_sign,
            "sign_consistency_pct": self.sign_consistency_pct,
        }


@dataclass(frozen=True)
class BatterySample:
    current_ma: float
    voltage_v: float
    temperature_c: float
    status: str
    power_mw: float
    elapsed_seconds: float | None


@dataclass(frozen=True)
class BatteryAnalysis:
    calibration: BatteryCalibration
    samples: tuple[BatterySample, ...]
    avg_power_mw: float
    duration_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "calibration": self.calibration.to_dict(),
            "sample_count": len(self.samples),
            "avg_power_mw": self.avg_power_mw,
            "duration_seconds": self.duration_seconds,
        }


@dataclass(frozen=True)
class ChargeCounterSample:
    charge_counter_uah: int
    voltage_mv: int
    temperature_tenths_c: int
    status: str
    elapsed_seconds: float | None = None


@dataclass(frozen=True)
class ChargeCounterAnalysis:
    samples: tuple[ChargeCounterSample, ...]
    start_charge_counter_uah: int
    end_charge_counter_uah: int
    consumed_uah: float
    avg_voltage_v: float
    avg_power_mw: float
    duration_seconds: float
    temp_start_c: float
    temp_end_c: float
    temp_delta_c: float
    temp_peak_c: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "power_source": "dumpsys_charge_counter",
            "sample_count": len(self.samples),
            "start_charge_counter_uah": self.start_charge_counter_uah,
            "end_charge_counter_uah": self.end_charge_counter_uah,
            "consumed_uah": self.consumed_uah,
            "avg_voltage_v": self.avg_voltage_v,
            "avg_power_mw": self.avg_power_mw,
            "duration_seconds": self.duration_seconds,
            "temp_start_c": self.temp_start_c,
            "temp_end_c": self.temp_end_c,
            "temp_delta_c": self.temp_delta_c,
            "temp_peak_c": self.temp_peak_c,
        }


def parse_dumpsys_battery(output: str) -> DumpsysBatteryState:
    powered: dict[str, bool] = {}
    status_code: int | None = None
    charge_counter_uah: int | None = None
    voltage_mv: int | None = None
    temperature_tenths_c: int | None = None

    def optional_integer(label: str, raw_value: str) -> int:
        match = re.fullmatch(
            r"\s*([+-]?\d+)(?:\s+(?:uAh|mV|degrees?|0\.1C))?\s*",
            raw_value,
            re.IGNORECASE,
        )
        if match is None:
            raise BatteryProbeError(f"invalid dumpsys battery {label}: {raw_value!r}")
        return int(match.group(1))

    for raw_line in output.splitlines():
        line = raw_line.strip()
        lowered = line.casefold()
        for label, key in (
            ("ac powered:", "ac"),
            ("usb powered:", "usb"),
            ("wireless powered:", "wireless"),
        ):
            if lowered.startswith(label):
                value = lowered[len(label) :].strip()
                if value not in {"true", "false"}:
                    raise BatteryProbeError(
                        f"unsupported dumpsys battery boolean: {line!r}"
                    )
                powered[key] = value == "true"
        if lowered.startswith("status:"):
            raw_value = line.split(":", 1)[1].strip()
            try:
                status_code = int(raw_value)
            except ValueError as exc:
                raise BatteryProbeError(
                    f"invalid dumpsys battery status: {line!r}"
                ) from exc
        elif lowered.startswith("charge counter:"):
            charge_counter_uah = optional_integer(
                "Charge counter", line.split(":", 1)[1]
            )
        elif lowered.startswith("voltage:"):
            voltage_mv = optional_integer("voltage", line.split(":", 1)[1])
        elif lowered.startswith("temperature:"):
            temperature_tenths_c = optional_integer(
                "temperature", line.split(":", 1)[1]
            )

    missing = [key for key in ("ac", "usb", "wireless") if key not in powered]
    if missing:
        raise BatteryProbeError(
            "dumpsys battery output is missing power source fields: "
            + ", ".join(missing)
        )
    return DumpsysBatteryState(
        ac_powered=powered["ac"],
        usb_powered=powered["usb"],
        wireless_powered=powered["wireless"],
        status_code=status_code,
        charge_counter_uah=charge_counter_uah,
        voltage_mv=voltage_mv,
        temperature_tenths_c=temperature_tenths_c,
    )


def _parse_int_node(value: str, node_name: str) -> int:
    text = value.strip()
    try:
        parsed = int(text)
    except ValueError as exc:
        raise BatteryProbeError(
            f"battery sysfs node {node_name} is not an integer: {text!r}"
        ) from exc
    return parsed


def read_raw_battery_sample(
    client: AdbClient,
    sysfs_root: str,
    *,
    elapsed_seconds: float | None = None,
) -> RawBatterySample:
    root = sysfs_root.rstrip("/")
    if not root.startswith("/"):
        raise BatteryProbeError(
            f"battery sysfs root must be an absolute device path: {sysfs_root!r}"
        )
    values: dict[str, str] = {}
    for node in ("current_now", "voltage_now", "temp", "status"):
        values[node] = client.shell(["cat", f"{root}/{node}"])
    status = values["status"].strip()
    if not status:
        raise BatteryProbeError(f"battery sysfs node {root}/status is empty")
    return RawBatterySample(
        current_raw=_parse_int_node(values["current_now"], "current_now"),
        voltage_raw=_parse_int_node(values["voltage_now"], "voltage_now"),
        temperature_raw=_parse_int_node(values["temp"], "temp"),
        status=status,
        elapsed_seconds=elapsed_seconds,
    )


def _is_permission_denied_error(exc: BaseException) -> bool:
    message = str(exc).casefold()
    return "permission denied" in message or "operation not permitted" in message


def charge_counter_sample_from_state(
    state: DumpsysBatteryState,
    *,
    elapsed_seconds: float | None = None,
) -> ChargeCounterSample:
    if state.externally_powered:
        raise BatteryChargingError(
            "external power is connected according to dumpsys battery; "
            "disconnect USB/AC/wireless charging before sampling"
        )
    if state.charge_counter_uah is None:
        raise BatteryProbeError(
            "dumpsys battery output is missing Charge counter"
        )
    if state.charge_counter_uah <= 0:
        raise BatteryProbeError(
            "dumpsys battery Charge counter is non-positive: "
            f"{state.charge_counter_uah} uAh"
        )
    if state.voltage_mv is None or state.voltage_mv <= 0:
        raise BatteryProbeError(
            f"dumpsys battery voltage is invalid: {state.voltage_mv!r} mV"
        )
    if state.temperature_tenths_c is None:
        raise BatteryProbeError(
            "dumpsys battery output is missing temperature"
        )
    if state.status_name is None:
        raise BatteryProbeError("dumpsys battery output is missing status")
    return ChargeCounterSample(
        charge_counter_uah=state.charge_counter_uah,
        voltage_mv=state.voltage_mv,
        temperature_tenths_c=state.temperature_tenths_c,
        status=state.status_name,
        elapsed_seconds=elapsed_seconds,
    )


def read_dumpsys_charge_counter_sample(
    client: AdbClient,
    *,
    elapsed_seconds: float | None = None,
) -> ChargeCounterSample:
    state = read_device_battery_state(client)
    return charge_counter_sample_from_state(
        state, elapsed_seconds=elapsed_seconds
    )


def probe_battery_power_source(
    client: AdbClient,
    sysfs_root: str,
) -> str:
    try:
        read_raw_battery_sample(client, sysfs_root)
    except (AdbError, BatteryProbeError) as sysfs_error:
        if not _is_permission_denied_error(sysfs_error):
            raise
        state = read_device_battery_state(client)
        if state.externally_powered:
            raise BatteryChargingError(
                "external power is connected according to dumpsys battery; "
                "disconnect USB/AC/wireless charging before sampling"
            )
        if not state.charge_counter_available:
            raise BatteryProbeError(
                "battery sysfs is unreadable and dumpsys battery does not "
                "provide a usable Charge counter/voltage/temperature channel: "
                f"sysfs error={sysfs_error}"
            ) from sysfs_error
        return "dumpsys_charge_counter"
    return "sysfs"


def _infer_current_unit(values: Sequence[int]) -> str:
    magnitudes = [abs(value) for value in values if value != 0]
    if not magnitudes:
        raise BatteryProbeError(
            "cannot calibrate current_now unit because all readings are zero"
        )
    median = float(statistics.median(magnitudes))
    return "uA" if median >= 10_000.0 else "mA"


def _infer_voltage_unit(values: Sequence[int]) -> str:
    magnitudes = [abs(value) for value in values if value != 0]
    if not magnitudes:
        raise BatteryProbeError(
            "cannot calibrate voltage_now unit because all readings are zero"
        )
    median = float(statistics.median(magnitudes))
    return "uV" if median >= 10_000.0 else "mV"


def _infer_temperature_scale(values: Sequence[int]) -> str:
    magnitudes = [abs(value) for value in values]
    median = float(statistics.median(magnitudes))
    if median >= 10_000.0:
        return "millidegree_c"
    if median >= 100.0:
        return "tenths_c"
    return "degree_c"


def _current_ma(raw_value: int, source_unit: str) -> float:
    if source_unit == "uA":
        return raw_value / 1000.0
    if source_unit == "mA":
        return float(raw_value)
    raise BatteryProbeError(f"unsupported current unit: {source_unit}")


def _voltage_v(raw_value: int, source_unit: str) -> float:
    if source_unit == "uV":
        return raw_value / 1_000_000.0
    if source_unit == "mV":
        return raw_value / 1000.0
    raise BatteryProbeError(f"unsupported voltage unit: {source_unit}")


def _temperature_c(raw_value: int, scale: str) -> float:
    if scale == "millidegree_c":
        return raw_value / 1000.0
    if scale == "tenths_c":
        return raw_value / 10.0
    if scale == "degree_c":
        return float(raw_value)
    raise BatteryProbeError(f"unsupported temperature scale: {scale}")


def analyze_battery_samples(
    raw_samples: Sequence[RawBatterySample],
    *,
    external_power: bool = False,
    current_unit: str = "auto",
    voltage_unit: str = "auto",
    temperature_scale: str = "auto",
) -> BatteryAnalysis:
    if not raw_samples:
        raise BatteryProbeError("at least one battery sample is required")
    if external_power:
        raise BatteryChargingError(
            "external power is connected; disconnect USB/AC/wireless charging "
            "before measuring battery discharge"
        )

    statuses = [sample.status.strip().casefold() for sample in raw_samples]
    charging_statuses = {"charging", "full"}
    bad_statuses = sorted(set(statuses) & charging_statuses)
    if bad_statuses:
        raise BatteryChargingError(
            "battery is connected to a charger (status: "
            + ", ".join(bad_statuses)
            + ")"
        )
    non_discharging = sorted(
        {sample.status for sample in raw_samples if sample.status.strip().casefold() != "discharging"}
    )
    if non_discharging:
        raise BatteryProbeError(
            "cannot calibrate discharge current; non-Discharging statuses: "
            + ", ".join(non_discharging)
        )

    if current_unit == "auto":
        resolved_current_unit = _infer_current_unit(
            [sample.current_raw for sample in raw_samples]
        )
    elif current_unit in {"uA", "mA"}:
        resolved_current_unit = current_unit
    else:
        raise BatteryProbeError(f"unsupported current unit: {current_unit}")

    if voltage_unit == "auto":
        resolved_voltage_unit = _infer_voltage_unit(
            [sample.voltage_raw for sample in raw_samples]
        )
    elif voltage_unit in {"uV", "mV"}:
        resolved_voltage_unit = voltage_unit
    else:
        raise BatteryProbeError(f"unsupported voltage unit: {voltage_unit}")

    if temperature_scale == "auto":
        resolved_temperature_scale = _infer_temperature_scale(
            [sample.temperature_raw for sample in raw_samples]
        )
    elif temperature_scale in {"millidegree_c", "tenths_c", "degree_c"}:
        resolved_temperature_scale = temperature_scale
    else:
        raise BatteryProbeError(
            f"unsupported temperature scale: {temperature_scale}"
        )

    nonzero_signs = [1 if sample.current_raw > 0 else -1 for sample in raw_samples if sample.current_raw != 0]
    if not nonzero_signs:
        raise BatteryProbeError(
            "cannot calibrate discharge sign because current_now is always zero"
        )
    positive_count = sum(1 for sign in nonzero_signs if sign > 0)
    negative_count = len(nonzero_signs) - positive_count
    if positive_count >= negative_count:
        discharge_sign = "positive"
        consistency = 100.0 * positive_count / len(nonzero_signs)
    else:
        discharge_sign = "negative"
        consistency = 100.0 * negative_count / len(nonzero_signs)
    if consistency < 80.0:
        raise BatteryProbeError(
            "current_now sign flips too often to calibrate discharge polarity: "
            f"consistency={consistency:.1f}%"
        )

    samples: list[BatterySample] = []
    for raw in raw_samples:
        current_ma = _current_ma(raw.current_raw, resolved_current_unit)
        voltage_v = _voltage_v(raw.voltage_raw, resolved_voltage_unit)
        temperature_c = _temperature_c(
            raw.temperature_raw, resolved_temperature_scale
        )
        if voltage_v <= 0.0:
            raise BatteryProbeError(
                f"battery voltage must be > 0 V, got {voltage_v}"
            )
        samples.append(
            BatterySample(
                current_ma=current_ma,
                voltage_v=voltage_v,
                temperature_c=temperature_c,
                status=raw.status,
                power_mw=abs(current_ma) * voltage_v,
                elapsed_seconds=raw.elapsed_seconds,
            )
        )

    elapsed_values = [
        sample.elapsed_seconds
        for sample in raw_samples
        if sample.elapsed_seconds is not None
    ]
    if elapsed_values:
        if len(elapsed_values) != len(raw_samples):
            raise BatteryProbeError(
                "elapsed_seconds must be present on every battery sample or none"
            )
        duration_seconds = max(elapsed_values) - min(elapsed_values)
        if duration_seconds <= 0.0:
            raise BatteryProbeError(
                "battery sample duration must be > 0 seconds"
            )
    else:
        duration_seconds = 0.0

    return BatteryAnalysis(
        calibration=BatteryCalibration(
            current_source_unit=resolved_current_unit,
            voltage_source_unit=resolved_voltage_unit,
            temperature_scale=resolved_temperature_scale,
            discharge_current_sign=discharge_sign,
            sign_consistency_pct=consistency,
        ),
        samples=tuple(samples),
        avg_power_mw=float(
            statistics.fmean(sample.power_mw for sample in samples)
        ),
        duration_seconds=duration_seconds,
    )


def analyze_charge_counter_samples(
    samples: Sequence[ChargeCounterSample],
    *,
    external_power: bool = False,
) -> ChargeCounterAnalysis:
    if len(samples) < 2:
        raise BatteryProbeError(
            "at least two dumpsys Charge counter samples are required"
        )
    if external_power:
        raise BatteryChargingError(
            "external power is connected; disconnect USB/AC/wireless charging "
            "before measuring battery discharge"
        )
    statuses = {sample.status.strip().casefold() for sample in samples}
    charging_statuses = {"charging", "full"}
    if statuses & charging_statuses:
        raise BatteryChargingError(
            "battery is connected to a charger (status: "
            + ", ".join(sorted(statuses & charging_statuses))
            + ")"
        )
    if any(status != "discharging" for status in statuses):
        invalid = sorted(status for status in statuses if status != "discharging")
        raise BatteryProbeError(
            "cannot measure Charge counter discharge with non-Discharging "
            "statuses: "
            + ", ".join(invalid)
        )
    elapsed_values = [sample.elapsed_seconds for sample in samples]
    if any(value is None for value in elapsed_values):
        raise BatteryProbeError(
            "elapsed_seconds must be present on every Charge counter sample"
        )
    numeric_elapsed = [float(value) for value in elapsed_values if value is not None]
    duration_seconds = max(numeric_elapsed) - min(numeric_elapsed)
    if not math.isfinite(duration_seconds) or duration_seconds <= 0.0:
        raise BatteryProbeError(
            "Charge counter sample duration must be > 0 seconds"
        )
    if any(sample.charge_counter_uah <= 0 for sample in samples):
        raise BatteryProbeError(
            "every dumpsys Charge counter sample must be > 0 uAh"
        )
    if any(sample.voltage_mv <= 0 for sample in samples):
        raise BatteryProbeError(
            "every dumpsys battery voltage sample must be > 0 mV"
        )

    start_counter = samples[0].charge_counter_uah
    end_counter = samples[-1].charge_counter_uah
    consumed_uah = float(start_counter - end_counter)
    if consumed_uah <= 0.0:
        raise BatteryProbeError(
            "dumpsys Charge counter did not decrease during discharge "
            f"({start_counter} -> {end_counter} uAh); the channel is not "
            "usable for this window"
        )
    avg_voltage_v = statistics.fmean(
        sample.voltage_mv / 1000.0 for sample in samples
    )
    avg_power_mw = consumed_uah * avg_voltage_v * 3.6 / duration_seconds
    temperatures = [
        sample.temperature_tenths_c / 10.0 for sample in samples
    ]
    return ChargeCounterAnalysis(
        samples=tuple(samples),
        start_charge_counter_uah=start_counter,
        end_charge_counter_uah=end_counter,
        consumed_uah=consumed_uah,
        avg_voltage_v=avg_voltage_v,
        avg_power_mw=avg_power_mw,
        duration_seconds=duration_seconds,
        temp_start_c=temperatures[0],
        temp_end_c=temperatures[-1],
        temp_delta_c=temperatures[-1] - temperatures[0],
        temp_peak_c=max(temperatures),
    )


def read_device_battery_state(client: AdbClient) -> DumpsysBatteryState:
    try:
        return parse_dumpsys_battery(client.shell(["dumpsys", "battery"]))
    except AdbError as exc:
        raise BatteryProbeError(f"cannot read dumpsys battery: {exc}") from exc


def collect_battery_samples(
    client: AdbClient,
    sysfs_root: str,
    *,
    duration_seconds: float,
    interval_seconds: float,
    sampler: Callable[[AdbClient, str], RawBatterySample] | None = None,
) -> tuple[RawBatterySample, ...]:
    if not math.isfinite(duration_seconds) or duration_seconds <= 0.0:
        raise BatteryProbeError("duration_seconds must be a finite value > 0")
    if not math.isfinite(interval_seconds) or interval_seconds <= 0.0:
        raise BatteryProbeError("interval_seconds must be a finite value > 0")
    read_sample = sampler or (
        lambda active_client, root: read_raw_battery_sample(
            active_client, root
        )
    )
    start = time.monotonic()
    deadline = start + duration_seconds
    samples: list[RawBatterySample] = []
    next_sample = start
    while True:
        now = time.monotonic()
        if now < next_sample:
            time.sleep(next_sample - now)
        elapsed = min(time.monotonic() - start, duration_seconds)
        base_sample = read_sample(client, sysfs_root)
        samples.append(
            RawBatterySample(
                current_raw=base_sample.current_raw,
                voltage_raw=base_sample.voltage_raw,
                temperature_raw=base_sample.temperature_raw,
                status=base_sample.status,
                elapsed_seconds=elapsed,
            )
        )
        now = time.monotonic()
        if now >= deadline:
            break
        next_sample = min(deadline, next_sample + interval_seconds)
    return tuple(samples)


def measure_discharge_power(
    client: AdbClient,
    sysfs_root: str,
    *,
    duration_seconds: float,
    interval_seconds: float,
    sampler: Callable[[AdbClient, str], RawBatterySample] | None = None,
) -> BatteryAnalysis:
    device_state = read_device_battery_state(client)
    if device_state.externally_powered:
        raise BatteryChargingError(
            "external power is connected according to dumpsys battery; "
            "disconnect USB/AC/wireless charging before sampling"
        )
    raw_samples = collect_battery_samples(
        client,
        sysfs_root,
        duration_seconds=duration_seconds,
        interval_seconds=interval_seconds,
        sampler=sampler,
    )
    return analyze_battery_samples(
        raw_samples, external_power=device_state.externally_powered
    )


def collect_charge_counter_samples(
    client: AdbClient,
    *,
    duration_seconds: float,
    interval_seconds: float,
    sampler: Callable[[AdbClient], ChargeCounterSample] | None = None,
) -> tuple[ChargeCounterSample, ...]:
    if not math.isfinite(duration_seconds) or duration_seconds <= 0.0:
        raise BatteryProbeError("duration_seconds must be a finite value > 0")
    if not math.isfinite(interval_seconds) or interval_seconds <= 0.0:
        raise BatteryProbeError("interval_seconds must be a finite value > 0")
    read_sample = sampler or read_dumpsys_charge_counter_sample
    start = time.monotonic()
    deadline = start + duration_seconds
    samples: list[ChargeCounterSample] = []
    next_sample = start
    while True:
        now = time.monotonic()
        if now < next_sample:
            time.sleep(next_sample - now)
        elapsed = min(time.monotonic() - start, duration_seconds)
        base_sample = read_sample(client)
        samples.append(
            ChargeCounterSample(
                charge_counter_uah=base_sample.charge_counter_uah,
                voltage_mv=base_sample.voltage_mv,
                temperature_tenths_c=base_sample.temperature_tenths_c,
                status=base_sample.status,
                elapsed_seconds=elapsed,
            )
        )
        now = time.monotonic()
        if now >= deadline:
            break
        next_sample = min(deadline, next_sample + interval_seconds)
    return tuple(samples)


def measure_charge_counter_power(
    client: AdbClient,
    *,
    duration_seconds: float,
    interval_seconds: float,
    sampler: Callable[[AdbClient], ChargeCounterSample] | None = None,
) -> ChargeCounterAnalysis:
    device_state = read_device_battery_state(client)
    if device_state.externally_powered:
        raise BatteryChargingError(
            "external power is connected according to dumpsys battery; "
            "disconnect USB/AC/wireless charging before sampling"
        )
    samples = collect_charge_counter_samples(
        client,
        duration_seconds=duration_seconds,
        interval_seconds=interval_seconds,
        sampler=sampler,
    )
    return analyze_charge_counter_samples(samples)


def measure_power_by_source(
    client: AdbClient,
    sysfs_root: str,
    power_source: str,
    *,
    duration_seconds: float,
    interval_seconds: float,
) -> BatteryAnalysis | ChargeCounterAnalysis:
    if power_source == "sysfs":
        return measure_discharge_power(
            client,
            sysfs_root,
            duration_seconds=duration_seconds,
            interval_seconds=interval_seconds,
        )
    if power_source == "dumpsys_charge_counter":
        return measure_charge_counter_power(
            client,
            duration_seconds=duration_seconds,
            interval_seconds=interval_seconds,
        )
    raise BatteryProbeError(f"unsupported battery power source: {power_source!r}")


def load_cli_defaults(config_path: str | Path) -> dict[str, Any]:
    path = Path(config_path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise BatteryProbeError(f"cannot read config {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise BatteryProbeError(f"invalid config JSON {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise BatteryProbeError("config root must be an object")
    return raw


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Calibrate Android battery sysfs units/sign and measure idle "
            "discharge power."
        )
    )
    parser.add_argument(
        "--config", default="configs/android_targets.json", help="ADB config."
    )
    parser.add_argument("--serial", help="ADB serial, normally WIRELESS_IP:5555.")
    parser.add_argument("--adb-path", help="Override adb executable path.")
    parser.add_argument(
        "--sysfs-root",
        help="Override battery sysfs root on the Android device.",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=None,
        help=(
            "Idle measurement duration in seconds. Defaults to 10s for sysfs "
            "and 120s for dumpsys Charge counter to span multiple counter quanta."
        ),
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="Seconds between sysfs samples.",
    )
    parser.add_argument("--output", help="Optional JSON output path.")
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    return build_argument_parser().parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_cli_defaults(args.config)
        adb_path = args.adb_path or config.get("adb_path")
        sysfs_root = args.sysfs_root or config.get("battery_sysfs_root")
        if not isinstance(adb_path, str) or not adb_path.strip():
            raise BatteryProbeError("adb_path must be configured")
        if not isinstance(sysfs_root, str) or not sysfs_root.strip():
            raise BatteryProbeError("battery_sysfs_root must be configured")
        serial = args.serial
        if serial is None:
            targets = config.get("targets")
            if isinstance(targets, list) and len(targets) == 1 and isinstance(
                targets[0], dict
            ):
                candidate = targets[0].get("wireless_adb_address")
                if isinstance(candidate, str):
                    serial = candidate
        client = AdbClient(adb_path, serial=serial)
        client.ensure_ready(serial)
        client.shell(["input", "keyevent", "KEYCODE_WAKEUP"])
        client.shell(["input", "keyevent", "KEYCODE_HOME"])
        time.sleep(1.0)
        policy = client.shell(["dumpsys", "window", "policy"])
        if re.search(r"mShowingLockscreen=true", policy):
            raise BatteryProbeError(
                "device lock screen is showing; unlock it before measuring "
                "desktop idle power"
            )
        print(
            "Keep the device awake on its launcher; sampling desktop idle power...",
            file=sys.stderr,
        )
        power_source = probe_battery_power_source(client, sysfs_root)
        print(
            f"Using battery power source: {power_source}",
            file=sys.stderr,
        )
        duration_seconds = (
            args.duration
            if args.duration is not None
            else (
                120.0
                if power_source == "dumpsys_charge_counter"
                else 10.0
            )
        )
        analysis = measure_power_by_source(
            client,
            sysfs_root,
            power_source,
            duration_seconds=duration_seconds,
            interval_seconds=args.interval,
        )
    except (AdbError, OSError, ValueError, BatteryProbeError) as exc:
        print(f"battery_probe failed: {exc}", file=sys.stderr)
        return 1

    payload = analysis.to_dict()
    payload.setdefault("power_source", power_source)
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
