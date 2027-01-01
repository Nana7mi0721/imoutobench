"""Multi-pointer touch injection through the scrcpy control protocol.

``adb shell input`` can only inject single-pointer touch events, and writing
raw events to ``/dev/input`` with ``sendevent`` is denied by SELinux for the
shell user.  scrcpy's server accepts multi-pointer touch events over its
control channel, so we start a control-only scrcpy server on the device and
speak the control protocol directly.
"""
from __future__ import annotations

import os
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import Sequence

DEVICE_NAME_LENGTH = 64
CONTROL_MSG_INJECT_TOUCH_EVENT = 2
ACTION_DOWN = 0
ACTION_UP = 1
REMOTE_SERVER_PATH = "/data/local/tmp/imb_scrcpy-server.jar"
CONTROL_SCID = "1a2b3c4d"
SERVER_VERSION_PATTERN = re.compile(r"^scrcpy\s+(\S+)")
MAX_POINTERS = 10


class ScrcpyTouchError(RuntimeError):
    pass


class ScrcpyTouchSession:
    def __init__(
        self,
        *,
        adb_path: str,
        serial: str,
        scrcpy_path: str,
    ) -> None:
        if not adb_path.strip():
            raise ScrcpyTouchError("IMB_ADB_PATH must be a non-empty path")
        if not serial.strip():
            raise ScrcpyTouchError(
                "IMB_ANDROID_SERIAL must be a non-empty serial"
            )
        if not scrcpy_path.strip():
            raise ScrcpyTouchError(
                "IMB_SCRCPY_PATH must be a non-empty path for two_finger_tap"
            )
        self.adb_path = adb_path
        self.serial = serial
        self.scrcpy_path = scrcpy_path
        self.server_jar = Path(scrcpy_path).with_name("scrcpy-server")
        self._listener: socket.socket | None = None
        self._conn: socket.socket | None = None
        self._server: subprocess.Popen[bytes] | None = None

    @classmethod
    def from_environment(cls) -> "ScrcpyTouchSession":
        return cls(
            adb_path=os.environ.get("IMB_ADB_PATH", ""),
            serial=os.environ.get("IMB_ANDROID_SERIAL", ""),
            scrcpy_path=os.environ.get("IMB_SCRCPY_PATH", ""),
        )

    def _adb(self, arguments: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
        command = [self.adb_path, "-s", self.serial, *arguments]
        try:
            completed = subprocess.run(
                command,
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30.0,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ScrcpyTouchError(f"cannot run ADB command: {exc}") from exc
        if check and completed.returncode != 0:
            detail = completed.stderr.decode(
                "utf-8", errors="replace"
            ).strip() or completed.stdout.decode("utf-8", errors="replace").strip()
            raise ScrcpyTouchError(
                f"ADB command {' '.join(arguments)} failed with code "
                f"{completed.returncode}: {detail}"
            )
        return completed

    def _server_version(self) -> str:
        try:
            completed = subprocess.run(
                [self.scrcpy_path, "--version"],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=20.0,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ScrcpyTouchError(
                f"cannot run scrcpy --version: {exc}"
            ) from exc
        output = completed.stdout.decode("utf-8", errors="replace")
        match = SERVER_VERSION_PATTERN.search(output)
        if completed.returncode != 0 or match is None:
            raise ScrcpyTouchError(
                f"cannot parse scrcpy version from {self.scrcpy_path!r}: "
                f"{output.strip()!r}"
            )
        return match.group(1)

    def start(self, *, timeout: float = 15.0) -> None:
        if not self.server_jar.is_file():
            raise ScrcpyTouchError(
                f"scrcpy server not found next to scrcpy executable: "
                f"{self.server_jar}"
            )
        version = self._server_version()
        # Drop leftovers of an interrupted previous session before starting.
        self._adb(
            [
                "shell",
                f"pkill -f 'com.genymobile.scrcpy.Server .* scid={CONTROL_SCID}'",
            ],
            check=False,
        )
        self._adb(
            [
                "reverse",
                "--remove",
                f"localabstract:scrcpy_{CONTROL_SCID}",
            ],
            check=False,
        )
        self._adb(["push", str(self.server_jar), REMOTE_SERVER_PATH])
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        port = int(listener.getsockname()[1])
        listener.listen(1)
        listener.settimeout(timeout)
        self._listener = listener
        self._adb(
            [
                "reverse",
                f"localabstract:scrcpy_{CONTROL_SCID}",
                f"tcp:{port}",
            ]
        )
        shell_command = (
            f"CLASSPATH={REMOTE_SERVER_PATH} app_process / "
            f"com.genymobile.scrcpy.Server {version} "
            f"scid={CONTROL_SCID} log_level=info "
            "video=false audio=false control=true cleanup=false"
        )
        try:
            self._server = subprocess.Popen(
                [self.adb_path, "-s", self.serial, "shell", shell_command],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            self.close()
            raise ScrcpyTouchError(f"cannot start scrcpy server: {exc}") from exc
        try:
            conn, _ = listener.accept()
        except (OSError, socket.timeout) as exc:
            self.close()
            raise ScrcpyTouchError(
                f"scrcpy control server did not connect within "
                f"{timeout:g}s: {exc}"
            ) from exc
        conn.settimeout(timeout)
        self._conn = conn
        try:
            self._recv_exact(DEVICE_NAME_LENGTH)
        except (OSError, ConnectionError) as exc:
            self.close()
            raise ScrcpyTouchError(
                f"scrcpy control server handshake failed: {exc}"
            ) from exc

    def _recv_exact(self, size: int) -> bytes:
        assert self._conn is not None
        data = b""
        while len(data) < size:
            chunk = self._conn.recv(size - len(data))
            if not chunk:
                raise ConnectionError(
                    f"scrcpy control connection closed after {len(data)} bytes"
                )
            data += chunk
        return data

    def _send_touch(
        self,
        action: int,
        pointer_id: int,
        x: int,
        y: int,
        screen_size: tuple[int, int],
    ) -> None:
        if self._conn is None:
            raise ScrcpyTouchError("scrcpy touch session is not started")
        screen_width, screen_height = screen_size
        payload = (
            bytes([CONTROL_MSG_INJECT_TOUCH_EVENT, action])
            + pointer_id.to_bytes(8, "big", signed=False)
            + x.to_bytes(4, "big", signed=True)
            + y.to_bytes(4, "big", signed=True)
            + screen_width.to_bytes(2, "big", signed=False)
            + screen_height.to_bytes(2, "big", signed=False)
            + (0xFFFF).to_bytes(2, "big", signed=False)
            + (0).to_bytes(4, "big", signed=True)
            + (0).to_bytes(4, "big", signed=True)
        )
        try:
            self._conn.sendall(payload)
        except OSError as exc:
            raise ScrcpyTouchError(
                f"cannot send scrcpy touch event: {exc}"
            ) from exc

    def tap_points(
        self,
        points: Sequence[tuple[int, int]],
        screen_size: tuple[int, int],
        *,
        hold_seconds: float = 0.08,
    ) -> None:
        if len(points) < 2:
            raise ScrcpyTouchError(
                f"multi-pointer tap requires at least 2 points, got {len(points)}"
            )
        if len(points) > MAX_POINTERS:
            raise ScrcpyTouchError(
                f"multi-pointer tap supports at most {MAX_POINTERS} points, "
                f"got {len(points)}"
            )
        for index, (x, y) in enumerate(points, start=1):
            self._send_touch(ACTION_DOWN, index, x, y, screen_size)
            time.sleep(0.02)
        time.sleep(hold_seconds)
        for index, (x, y) in enumerate(points, start=1):
            self._send_touch(ACTION_UP, index, x, y, screen_size)
            time.sleep(0.02)

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
            self._listener = None
        if self._server is not None:
            try:
                self._server.kill()
            except OSError:
                pass
            self._server = None
        try:
            self._adb(
                [
                    "shell",
                    f"pkill -f 'com.genymobile.scrcpy.Server .* scid={CONTROL_SCID}'",
                ],
                check=False,
            )
            self._adb(
                [
                    "reverse",
                    "--remove",
                    f"localabstract:scrcpy_{CONTROL_SCID}",
                ],
                check=False,
            )
        except ScrcpyTouchError:
            pass
