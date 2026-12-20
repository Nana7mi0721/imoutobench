from __future__ import annotations

import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence


class AdbError(RuntimeError):
    pass


class AdbDeviceError(AdbError):
    pass


class AdbCommandError(AdbError):
    pass


@dataclass(frozen=True)
class AdbDevice:
    serial: str
    state: str
    properties: Mapping[str, str]


_NETWORK_SERIAL_PATTERN = re.compile(
    r"^(?:\[[^\]]+\]|[^\s:]+):(\d{1,5})$"
)


def is_network_serial(serial: str) -> bool:
    match = _NETWORK_SERIAL_PATTERN.fullmatch(serial)
    if match is None:
        return False
    return 1 <= int(match.group(1)) <= 65535


def _resolve_adb_path(adb_path: str | Path) -> str:
    value = str(adb_path)
    path = Path(value)
    if path.is_file():
        return str(path.resolve())
    discovered = shutil.which(value)
    if discovered is None:
        raise AdbError(f"adb executable not found: {value}")
    return discovered


def parse_adb_devices(output: str) -> tuple[AdbDevice, ...]:
    devices: list[AdbDevice] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices attached"):
            continue
        if line.startswith("*"):
            continue
        fields = line.split()
        if len(fields) < 2:
            raise AdbDeviceError(f"cannot parse adb devices line: {raw_line!r}")
        properties: dict[str, str] = {}
        for token in fields[2:]:
            if ":" in token:
                key, value = token.split(":", 1)
                properties[key] = value
        devices.append(
            AdbDevice(
                serial=fields[0],
                state=fields[1],
                properties=properties,
            )
        )
    return tuple(devices)


class AdbClient:
    def __init__(
        self,
        adb_path: str | Path = "adb",
        *,
        serial: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        if timeout_seconds <= 0.0:
            raise ValueError("timeout_seconds must be > 0")
        self.adb_path = _resolve_adb_path(adb_path)
        self.serial = serial
        self.timeout_seconds = timeout_seconds

    def _require_serial(self) -> str:
        if self.serial is None:
            raise AdbDeviceError(
                "no adb serial selected; pass --serial or configure a wireless address"
            )
        return self.serial

    def _host_command(self, args: Sequence[str]) -> list[str]:
        return [self.adb_path, *args]

    def _device_command(self, args: Sequence[str]) -> list[str]:
        serial = self._require_serial()
        return [self.adb_path, "-s", serial, *args]

    def _run(
        self,
        command: Sequence[str],
        *,
        check: bool = True,
        timeout_seconds: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        try:
            completed = subprocess.run(
                list(command),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=(
                    self.timeout_seconds
                    if timeout_seconds is None
                    else timeout_seconds
                ),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AdbCommandError(f"adb command failed to run: {exc}") from exc
        if check and completed.returncode != 0:
            detail = (
                completed.stderr.strip()
                or completed.stdout.strip()
                or "no diagnostic output"
            )
            raise AdbCommandError(
                f"adb command exited {completed.returncode}: {detail}"
            )
        return completed

    def list_devices(self) -> tuple[AdbDevice, ...]:
        completed = self._run(self._host_command(["devices", "-l"]))
        return parse_adb_devices(completed.stdout)

    def connect(self, serial: str) -> AdbDevice:
        if not is_network_serial(serial):
            raise AdbDeviceError(
                f"wireless ADB serial must use HOST:PORT format, got {serial!r}"
            )
        completed = self._run(self._host_command(["connect", serial]))
        output = f"{completed.stdout}\n{completed.stderr}".casefold()
        if "failed to connect" in output or "cannot connect" in output:
            raise AdbDeviceError(
                f"adb connect failed for {serial}: "
                f"{completed.stdout.strip() or completed.stderr.strip()}"
            )
        devices = self.list_devices()
        selected = next(
            (device for device in devices if device.serial == serial), None
        )
        if selected is None or selected.state != "device":
            state = selected.state if selected is not None else "missing"
            raise AdbDeviceError(
                f"wireless ADB device {serial} is not ready (state={state})"
            )
        return selected

    def ensure_ready(
        self, serial: str | None = None, *, connect_if_missing: bool = True
    ) -> AdbDevice:
        requested = serial if serial is not None else self.serial
        devices = self.list_devices()
        if requested is not None:
            selected = next(
                (device for device in devices if device.serial == requested),
                None,
            )
            if selected is None and connect_if_missing and is_network_serial(
                requested
            ):
                selected = self.connect(requested)
            elif selected is None:
                available = ", ".join(device.serial for device in devices) or "none"
                raise AdbDeviceError(
                    f"adb device {requested!r} is not listed; available: {available}"
                )
            if selected.state != "device":
                raise AdbDeviceError(
                    f"adb device {requested!r} is not ready "
                    f"(state={selected.state})"
                )
            self.serial = requested
            return selected

        ready = [device for device in devices if device.state == "device"]
        if len(ready) != 1:
            available = ", ".join(
                f"{device.serial}({device.state})" for device in devices
            ) or "none"
            raise AdbDeviceError(
                "select exactly one ready adb device with --serial; "
                f"current devices: {available}"
            )
        self.serial = ready[0].serial
        return ready[0]

    def shell(
        self,
        args: Sequence[str],
        *,
        check: bool = True,
        timeout_seconds: float | None = None,
    ) -> str:
        remote_command = self.remote_shell_command(args)
        completed = self._run(
            self._device_command(["shell", remote_command]),
            check=check,
            timeout_seconds=timeout_seconds,
        )
        return completed.stdout.replace("\r\n", "\n").strip()

    @staticmethod
    def remote_shell_command(args: Sequence[str]) -> str:
        return " ".join(shlex.quote(str(arg)) for arg in args)

    def shell_process(
        self,
        args: Sequence[str],
        *,
        stdout: int | None = None,
        stderr: int | None = None,
    ) -> subprocess.Popen[str]:
        remote_command = self.remote_shell_command(args)
        return subprocess.Popen(
            self._device_command(["shell", remote_command]),
            stdout=stdout,
            stderr=stderr,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def pull(self, remote_path: str, local_path: str | Path) -> None:
        destination = Path(local_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        completed = self._run(
            self._device_command(["pull", remote_path, str(destination)])
        )
        if not destination.is_file():
            detail = completed.stdout.strip() or completed.stderr.strip()
            raise AdbCommandError(
                f"adb pull did not create {destination}: {detail}"
            )

    def host_command(self, args: Sequence[str]) -> list[str]:
        return self._host_command(args)

    def device_command(self, args: Sequence[str]) -> list[str]:
        return self._device_command(args)
