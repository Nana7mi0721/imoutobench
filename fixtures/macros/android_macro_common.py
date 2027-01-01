from __future__ import annotations

import json
import math
import os
import re
import struct
import subprocess
import sys
import time
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from scripts.pc.detect_tti import Roi, compute_mse, compute_ssim  # noqa: E402

if __package__:
    from .android_scrcpy_touch import (  # noqa: E402
        ScrcpyTouchError,
        ScrcpyTouchSession,
    )
else:
    from android_scrcpy_touch import (  # noqa: E402
        ScrcpyTouchError,
        ScrcpyTouchSession,
    )

PROFILE_PATH = Path(__file__).with_name("android_profiles.json")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ACTIVE_VIEWPORT_PATTERN = re.compile(
    r"Viewport\s+[^:]+:.*?orientation=(\d+),.*?"
    r"logicalFrame=\[\d+,\s*\d+,\s*(\d+),\s*(\d+)\]"
    r".*?isActive=\[1\]"
)
PHYSICAL_SIZE_PATTERN = re.compile(r"Physical size:\s*(\d+)x(\d+)")
OVERRIDE_SIZE_PATTERN = re.compile(r"Override size:\s*(\d+)x(\d+)")


class AndroidMacroError(RuntimeError):
    pass


@dataclass(frozen=True)
class LogicalDisplay:
    width: int
    height: int
    orientation: int
    orientation_name: str

    def to_pixels(self, normalized_x: float, normalized_y: float) -> tuple[int, int]:
        if not math.isfinite(normalized_x) or not 0.0 <= normalized_x <= 1.0:
            raise AndroidMacroError(
                f"normalized x must be in [0, 1], got {normalized_x!r}"
            )
        if not math.isfinite(normalized_y) or not 0.0 <= normalized_y <= 1.0:
            raise AndroidMacroError(
                f"normalized y must be in [0, 1], got {normalized_y!r}"
            )
        return (
            min(self.width - 1, max(0, round(normalized_x * self.width))),
            min(self.height - 1, max(0, round(normalized_y * self.height))),
        )


@dataclass(frozen=True)
class ReferenceCheck:
    reference_image: Path
    roi: Roi | None
    mse_threshold: float
    ssim_threshold: float


@dataclass(frozen=True)
class ReferenceMatch:
    matched: bool
    mse: float
    ssim: float
    width: int
    height: int


class CommandRunner(Protocol):
    def shell(self, arguments: Sequence[str]) -> str:
        ...


class MultiTouchInjector(Protocol):
    def tap_points(
        self,
        points: Sequence[tuple[int, int]],
        screen_size: tuple[int, int],
    ) -> None:
        ...


def _steps_need_multi_touch(steps: Sequence[Mapping[str, Any]]) -> bool:
    return any(
        isinstance(step, Mapping) and step.get("action") == "two_finger_tap"
        for step in steps
    )


def _start_multi_touch_session() -> ScrcpyTouchSession:
    try:
        session = ScrcpyTouchSession.from_environment()
        session.start()
    except ScrcpyTouchError as exc:
        raise AndroidMacroError(f"two_finger_tap unavailable: {exc}") from exc
    return session


class AdbMacroClient:
    def __init__(self, adb_path: str, serial: str) -> None:
        if not adb_path.strip():
            raise AndroidMacroError("IMB_ADB_PATH must be a non-empty path")
        if not serial.strip():
            raise AndroidMacroError("IMB_ANDROID_SERIAL must be a non-empty serial")
        self.adb_path = adb_path
        self.serial = serial

    @classmethod
    def from_environment(cls) -> "AdbMacroClient":
        return cls(
            os.environ.get("IMB_ADB_PATH", ""),
            os.environ.get("IMB_ANDROID_SERIAL", ""),
        )

    def shell(self, arguments: Sequence[str]) -> str:
        command = [
            self.adb_path,
            "-s",
            self.serial,
            "shell",
            *arguments,
        ]
        try:
            completed = subprocess.run(
                command,
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            raise AndroidMacroError(f"cannot start ADB: {exc}") from exc
        if completed.returncode != 0:
            raise AndroidMacroError(
                f"ADB shell command failed with code {completed.returncode}: "
                f"{completed.stderr.strip() or completed.stdout.strip()}"
            )
        return completed.stdout

    def capture_screen_png(self) -> bytes:
        command = [
            self.adb_path,
            "-s",
            self.serial,
            "exec-out",
            "screencap",
            "-p",
        ]
        last_failure = "unknown screenshot error"
        for attempt in range(3):
            try:
                completed = subprocess.run(
                    command,
                    check=False,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=30.0,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise AndroidMacroError(
                    f"cannot capture Android screenshot: {exc}"
                ) from exc
            if completed.returncode != 0:
                detail = (
                    completed.stderr.decode("utf-8", errors="replace").strip()
                )
                last_failure = (
                    f"ADB screencap failed with code "
                    f"{completed.returncode}: {detail}"
                )
            else:
                try:
                    _validate_png_payload(completed.stdout)
                except AndroidMacroError as exc:
                    last_failure = str(exc)
                else:
                    return completed.stdout
            if attempt < 2:
                time.sleep(0.25)
        raise AndroidMacroError(
            f"ADB screencap failed after 3 attempts: {last_failure}"
        )

    def display(self, expected_orientation: str) -> LogicalDisplay:
        size_output = self.shell(["wm", "size"])
        override = OVERRIDE_SIZE_PATTERN.search(size_output)
        physical = PHYSICAL_SIZE_PATTERN.search(size_output)
        selected = override or physical
        if selected is None:
            raise AndroidMacroError(
                f"cannot parse physical/override display size from: {size_output!r}"
            )
        natural_width = int(selected.group(1))
        natural_height = int(selected.group(2))

        input_output = self.shell(["dumpsys", "input"])
        viewport = ACTIVE_VIEWPORT_PATTERN.search(input_output)
        if viewport is None:
            raise AndroidMacroError(
                "cannot find an active logical viewport in dumpsys input"
            )
        orientation = int(viewport.group(1))
        width = int(viewport.group(2))
        height = int(viewport.group(3))
        rotation_swaps_axes = orientation % 2 == 1
        if rotation_swaps_axes:
            expected_size = (natural_height, natural_width)
        else:
            expected_size = (natural_width, natural_height)
        if (width, height) != expected_size:
            raise AndroidMacroError(
                f"logical viewport {width}x{height} does not match physical "
                f"{natural_width}x{natural_height} at orientation {orientation}"
            )
        orientation_name = "landscape" if width > height else "portrait"
        if orientation_name != expected_orientation:
            raise AndroidMacroError(
                f"macro requires {expected_orientation} orientation, but the "
                f"device viewport is {orientation_name} ({width}x{height}); "
                "rotate the device before starting the benchmark"
            )
        return LogicalDisplay(
            width=width,
            height=height,
            orientation=orientation,
            orientation_name=orientation_name,
        )


def load_macro_profiles(path: Path = PROFILE_PATH) -> Mapping[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise AndroidMacroError(f"cannot read macro profiles {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise AndroidMacroError(f"invalid macro profiles JSON {path}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("profiles"), dict):
        raise AndroidMacroError("macro profiles must contain a profiles object")
    return payload["profiles"]


def select_engine_profile(engine_id: str) -> Mapping[str, Any]:
    profiles = load_macro_profiles()
    profile = profiles.get(engine_id)
    if not isinstance(profile, Mapping):
        raise AndroidMacroError(
            f"no Android macro profile for engine {engine_id!r}; available: "
            + ", ".join(sorted(profiles))
        )
    return profile


def parse_reference_checks(
    payload: Mapping[str, Any],
) -> dict[str, ReferenceCheck]:
    checks: dict[str, ReferenceCheck] = {}
    for name, raw in payload.items():
        if not isinstance(name, str) or not name.strip():
            raise AndroidMacroError("reference check names must be non-empty strings")
        if not isinstance(raw, Mapping):
            raise AndroidMacroError(f"reference check {name!r} must be an object")
        image_value = raw.get("reference_image")
        if not isinstance(image_value, str) or not image_value.strip():
            raise AndroidMacroError(
                f"reference check {name!r} is missing reference_image"
            )
        roi: Roi | None = None
        raw_roi = raw.get("roi")
        if raw_roi is not None:
            if not isinstance(raw_roi, Mapping):
                raise AndroidMacroError(f"reference check {name!r} has invalid ROI")
            try:
                roi = Roi(
                    x=int(raw_roi["x"]),
                    y=int(raw_roi["y"]),
                    width=int(raw_roi["width"]),
                    height=int(raw_roi["height"]),
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise AndroidMacroError(
                    f"reference check {name!r} ROI requires integer "
                    "x/y/width/height"
                ) from exc
            if roi.x < 0 or roi.y < 0 or roi.width <= 0 or roi.height <= 0:
                raise AndroidMacroError(
                    f"reference check {name!r} ROI must have non-negative x/y "
                    "and positive width/height"
                )
        mse_threshold = raw.get("mse_threshold", 100.0)
        ssim_threshold = raw.get("ssim_threshold", 0.98)
        if (
            not isinstance(mse_threshold, (int, float))
            or isinstance(mse_threshold, bool)
            or not math.isfinite(float(mse_threshold))
            or float(mse_threshold) < 0.0
        ):
            raise AndroidMacroError(
                f"reference check {name!r} mse_threshold must be >= 0"
            )
        if (
            not isinstance(ssim_threshold, (int, float))
            or isinstance(ssim_threshold, bool)
            or not math.isfinite(float(ssim_threshold))
            or not -1.0 <= float(ssim_threshold) <= 1.0
        ):
            raise AndroidMacroError(
                f"reference check {name!r} ssim_threshold must be within [-1, 1]"
            )
        checks[name] = ReferenceCheck(
            reference_image=Path(image_value).expanduser().resolve(),
            roi=roi,
            mse_threshold=float(mse_threshold),
            ssim_threshold=float(ssim_threshold),
        )
    return checks


def reference_checks_from_environment() -> dict[str, ReferenceCheck]:
    raw = os.environ.get("IMB_PREPARE_REFERENCE_CHECKS", "").strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AndroidMacroError(
            f"IMB_PREPARE_REFERENCE_CHECKS is invalid JSON: {exc}"
        ) from exc
    if not isinstance(payload, Mapping):
        raise AndroidMacroError(
            "IMB_PREPARE_REFERENCE_CHECKS must contain a JSON object"
        )
    return parse_reference_checks(payload)


def d2_event_callback_from_environment() -> (
    Callable[[str, str], None] | None
):
    raw_path = os.environ.get("IMB_D2_EVENT_FILE", "").strip()
    if not raw_path:
        return None
    path = Path(raw_path)

    def record_event(event_name: str, label: str) -> None:
        if path.exists():
            return
        payload = {
            "event": event_name,
            "label": label,
            "monotonic_ns": time.monotonic_ns(),
        }
        temporary = path.with_name(path.name + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temporary.replace(path)
        except OSError as exc:
            raise AndroidMacroError(
                f"cannot record D2 event to {path}: {exc}"
            ) from exc

    return record_event


def _validate_png_payload(payload: bytes) -> None:
    if not payload.startswith(PNG_SIGNATURE):
        raise AndroidMacroError("screenshot payload is not a PNG image")
    offset = len(PNG_SIGNATURE)
    saw_ihdr = False
    saw_idat = False
    while offset < len(payload):
        if len(payload) - offset < 12:
            raise AndroidMacroError("Android screenshot PNG is truncated")
        chunk_length = struct.unpack(">I", payload[offset : offset + 4])[0]
        chunk_type = payload[offset + 4 : offset + 8]
        chunk_end = offset + 12 + chunk_length
        if chunk_end > len(payload):
            raise AndroidMacroError("Android screenshot PNG is truncated")
        chunk_data = payload[offset + 8 : offset + 8 + chunk_length]
        stored_crc = struct.unpack(
            ">I", payload[offset + 8 + chunk_length : chunk_end]
        )[0]
        computed_crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
        if stored_crc != computed_crc:
            raise AndroidMacroError(
                f"Android screenshot PNG has invalid {chunk_type!r} CRC"
            )
        if not saw_ihdr:
            if chunk_type != b"IHDR" or chunk_length != 13:
                raise AndroidMacroError(
                    "Android screenshot PNG has no valid IHDR chunk"
                )
            saw_ihdr = True
        if chunk_type == b"IDAT":
            saw_idat = True
        offset = chunk_end
        if chunk_type == b"IEND":
            if chunk_length != 0:
                raise AndroidMacroError(
                    "Android screenshot PNG has a non-empty IEND chunk"
                )
            if not saw_idat:
                raise AndroidMacroError(
                    "Android screenshot PNG contains no IDAT chunk"
                )
            if offset != len(payload):
                raise AndroidMacroError(
                    "Android screenshot PNG has trailing bytes after IEND"
                )
            return
    raise AndroidMacroError("Android screenshot PNG is missing IEND")


def _decode_png(payload: bytes) -> np.ndarray:
    _validate_png_payload(payload)
    encoded = np.frombuffer(payload, dtype=np.uint8)
    image = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
    if image is None:
        raise AndroidMacroError("cannot decode Android screenshot PNG")
    return image


def _crop_reference_area(
    image: np.ndarray, roi: Roi | None, label: str
) -> np.ndarray:
    if roi is None:
        crop = image
    else:
        height, width = image.shape[:2]
        if roi.x + roi.width > width or roi.y + roi.height > height:
            raise AndroidMacroError(
                f"{label} ROI {roi.to_dict()} exceeds image dimensions "
                f"{width}x{height}"
            )
        crop = image[roi.y : roi.y + roi.height, roi.x : roi.x + roi.width]
    if crop.ndim == 3:
        return cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    return crop


def compare_reference_frame(
    screenshot_png: bytes,
    check: ReferenceCheck,
) -> ReferenceMatch:
    if not check.reference_image.is_file():
        raise AndroidMacroError(
            f"reference image not found: {check.reference_image}"
        )
    screenshot = _decode_png(screenshot_png)
    reference = cv2.imread(str(check.reference_image), cv2.IMREAD_COLOR)
    if reference is None:
        raise AndroidMacroError(
            f"cannot read reference image: {check.reference_image}"
        )
    if screenshot.shape[:2] != reference.shape[:2]:
        raise AndroidMacroError(
            "screenshot and reference dimensions differ: "
            f"{screenshot.shape[1]}x{screenshot.shape[0]} vs "
            f"{reference.shape[1]}x{reference.shape[0]}"
        )
    screenshot_gray = _crop_reference_area(screenshot, check.roi, "screenshot")
    reference_gray = _crop_reference_area(reference, check.roi, "reference")
    if screenshot_gray.shape != reference_gray.shape:
        raise AndroidMacroError(
            "screenshot and reference ROI shapes differ after cropping"
        )
    mse = compute_mse(screenshot_gray, reference_gray)
    ssim = compute_ssim(screenshot_gray, reference_gray)
    return ReferenceMatch(
        matched=mse <= check.mse_threshold and ssim >= check.ssim_threshold,
        mse=mse,
        ssim=ssim,
        width=screenshot.shape[1],
        height=screenshot.shape[0],
    )


def _require_normalized_xy(value: Any, label: str) -> tuple[float, float]:
    if (
        not isinstance(value, list)
        or len(value) != 2
        or any(
            not isinstance(item, (int, float)) or isinstance(item, bool)
            for item in value
        )
    ):
        raise AndroidMacroError(f"{label} must be a [x, y] numeric pair")
    return float(value[0]), float(value[1])


def _reference_names_for_step(step: Mapping[str, Any]) -> tuple[str, ...]:
    action = step.get("action")
    if action == "tap_if_reference_matches":
        name = step.get("check")
        return (name,) if isinstance(name, str) and name else ()
    if action == "wait_for_reference":
        raw_names = step.get("checks")
        if raw_names is None:
            name = step.get("check")
            raw_names = [name] if isinstance(name, str) else []
        if not isinstance(raw_names, list) or not raw_names or any(
            not isinstance(name, str) or not name for name in raw_names
        ):
            return ()
        return tuple(raw_names)
    return ()


def execute_steps(
    steps: Sequence[Mapping[str, Any]],
    *,
    runner: CommandRunner,
    display: LogicalDisplay,
    sleep: Callable[[float], None] = time.sleep,
    prompt: Callable[[str], str] | None = None,
    reference_checks: Mapping[str, ReferenceCheck] | None = None,
    screenshot_provider: Callable[[], bytes] | None = None,
    emit: Callable[[str], None] | None = None,
    event_callback: Callable[[str, str], None] | None = None,
    multi_touch_provider: Callable[[], MultiTouchInjector] | None = None,
) -> None:
    checks = reference_checks or {}

    def report(message: str) -> None:
        if emit is not None:
            emit(message)

    for index, step in enumerate(steps):
        action = step.get("action")
        label = str(step.get("label") or f"step {index + 1}")
        report(f"{label}: start")
        event_name = step.get("d2_event")
        if isinstance(event_name, str) and event_name and event_callback is not None:
            event_callback(event_name, label)
            report(f"{label}: recorded D2 event {event_name}")
        if action == "tap":
            normalized_x, normalized_y = _require_normalized_xy(
                step.get("at"), f"{label}.at"
            )
            pixel_x, pixel_y = display.to_pixels(normalized_x, normalized_y)
            runner.shell(["input", "tap", str(pixel_x), str(pixel_y)])
            report(f"{label}: tap ({pixel_x}, {pixel_y})")
        elif action == "long_press":
            normalized_x, normalized_y = _require_normalized_xy(
                step.get("at"), f"{label}.at"
            )
            duration_ms = step.get("duration_ms", 800)
            if (
                not isinstance(duration_ms, (int, float))
                or isinstance(duration_ms, bool)
                or not math.isfinite(float(duration_ms))
                or float(duration_ms) <= 0.0
            ):
                raise AndroidMacroError(
                    f"{label}.duration_ms must be a finite number > 0"
                )
            pixel_x, pixel_y = display.to_pixels(normalized_x, normalized_y)
            duration_text = str(int(round(float(duration_ms))))
            runner.shell(
                [
                    "input",
                    "swipe",
                    str(pixel_x),
                    str(pixel_y),
                    str(pixel_x),
                    str(pixel_y),
                    duration_text,
                ]
            )
            report(
                f"{label}: long_press ({pixel_x}, {pixel_y}, "
                f"{duration_text}ms)"
            )
        elif action == "tap_if_reference_matches":
            check_name = step.get("check")
            if not isinstance(check_name, str) or check_name not in checks:
                raise AndroidMacroError(
                    f"{label} requires configured reference check {check_name!r}"
                )
            if screenshot_provider is None:
                raise AndroidMacroError(
                    f"{label} requires screenshot capture support"
                )
            match = compare_reference_frame(
                screenshot_provider(), checks[check_name]
            )
            report(
                f"{label}: reference {check_name} matched={match.matched} "
                f"mse={match.mse:.4f} ssim={match.ssim:.6f}"
            )
            if match.matched:
                normalized_x, normalized_y = _require_normalized_xy(
                    step.get("at"), f"{label}.at"
                )
                pixel_x, pixel_y = display.to_pixels(
                    normalized_x, normalized_y
                )
                runner.shell(["input", "tap", str(pixel_x), str(pixel_y)])
                report(f"{label}: tap ({pixel_x}, {pixel_y})")
            else:
                report(f"{label}: skipped because reference did not match")
        elif action == "wait_for_reference":
            check_names = _reference_names_for_step(step)
            if not check_names:
                raise AndroidMacroError(
                    f"{label} requires one or more configured reference checks"
                )
            missing = [name for name in check_names if name not in checks]
            if missing:
                raise AndroidMacroError(
                    f"{label} requires configured reference checks: "
                    + ", ".join(missing)
                )
            if screenshot_provider is None:
                raise AndroidMacroError(
                    f"{label} requires screenshot capture support"
                )
            timeout_seconds = step.get("timeout_seconds", 15.0)
            poll_seconds = step.get("poll_interval_seconds", 0.3)
            if (
                not isinstance(timeout_seconds, (int, float))
                or isinstance(timeout_seconds, bool)
                or not math.isfinite(float(timeout_seconds))
                or float(timeout_seconds) <= 0.0
            ):
                raise AndroidMacroError(
                    f"{label}.timeout_seconds must be finite and > 0"
                )
            if (
                not isinstance(poll_seconds, (int, float))
                or isinstance(poll_seconds, bool)
                or not math.isfinite(float(poll_seconds))
                or float(poll_seconds) <= 0.0
            ):
                raise AndroidMacroError(
                    f"{label}.poll_interval_seconds must be finite and > 0"
                )
            deadline = time.monotonic() + float(timeout_seconds)
            matched_name: str | None = None
            while matched_name is None:
                screenshot = screenshot_provider()
                summaries: list[str] = []
                for check_name in check_names:
                    try:
                        match = compare_reference_frame(
                            screenshot, checks[check_name]
                        )
                    except AndroidMacroError as exc:
                        if "dimensions differ" not in str(exc):
                            raise
                        summaries.append(f"{check_name}=dimension-mismatch")
                        continue
                    summaries.append(
                        f"{check_name}(mse={match.mse:.2f},"
                        f"ssim={match.ssim:.4f})"
                    )
                    if match.matched:
                        matched_name = check_name
                        break
                report(f"{label}: " + ", ".join(summaries))
                if matched_name is not None:
                    break
                if time.monotonic() >= deadline:
                    raise AndroidMacroError(
                        f"{label} timed out after {float(timeout_seconds):g}s "
                        "waiting for any of: "
                        + ", ".join(check_names)
                    )
                sleep(float(poll_seconds))
            report(f"{label}: matched reference {matched_name}")
        elif action == "double_tap":
            normalized_x, normalized_y = _require_normalized_xy(
                step.get("at"), f"{label}.at"
            )
            pixel_x, pixel_y = display.to_pixels(normalized_x, normalized_y)
            # Pass as one single command string: adb joins list args with spaces,
            # which would otherwise split `sh -c` off from its command body.
            runner.shell(
                [
                    f"input tap {pixel_x} {pixel_y}; sleep 0.1; input tap {pixel_x} {pixel_y}"
                ]
            )
            report(f"{label}: double_tap ({pixel_x}, {pixel_y})")
        elif action == "two_finger_tap":
            raw_points = step.get("at")
            if (
                not isinstance(raw_points, Sequence)
                or isinstance(raw_points, (str, bytes))
                or len(raw_points) != 2
            ):
                raise AndroidMacroError(
                    f"{label}.at must be a list of two [x, y] points"
                )
            pixel_points: list[tuple[int, int]] = []
            for point_index, point in enumerate(raw_points):
                normalized_x, normalized_y = _require_normalized_xy(
                    point, f"{label}.at[{point_index}]"
                )
                pixel_points.append(
                    display.to_pixels(normalized_x, normalized_y)
                )
            if multi_touch_provider is None:
                raise AndroidMacroError(
                    f"{label} requires multi-touch injection support"
                )
            injector = multi_touch_provider()
            try:
                injector.tap_points(
                    pixel_points, (display.width, display.height)
                )
            except ScrcpyTouchError as exc:
                raise AndroidMacroError(
                    f"{label} two_finger_tap failed: {exc}"
                ) from exc
            report(
                f"{label}: two_finger_tap "
                + ", ".join(
                    f"({pixel_x}, {pixel_y})"
                    for pixel_x, pixel_y in pixel_points
                )
            )
        elif action == "key":
            key_name = step.get("name")
            if not isinstance(key_name, str) or not key_name.strip():
                raise AndroidMacroError(f"{label}.name must be a key event name")
            runner.shell(["input", "keyevent", key_name])
            report(f"{label}: key {key_name}")
        elif action == "sleep":
            seconds = step.get("seconds")
            if (
                not isinstance(seconds, (int, float))
                or isinstance(seconds, bool)
                or not math.isfinite(float(seconds))
                or float(seconds) < 0.0
            ):
                raise AndroidMacroError(
                    f"{label}.seconds must be a finite number >= 0"
                )
            sleep(float(seconds))
            report(f"{label}: slept {float(seconds):.3f}s")
        elif action == "wait_for_user":
            if prompt is None:
                raise AndroidMacroError(
                    f"{label} requires an interactive terminal"
                )
            prompt(str(step.get("message") or "Press Enter to continue."))
            report(f"{label}: user continued")
        else:
            raise AndroidMacroError(f"{label} has unknown action {action!r}")
        report(f"{label}: complete")


def _validate_reference_check(
    name: str,
    *,
    check: ReferenceCheck,
    screenshot_provider: Callable[[], bytes],
    run_dir: Path | None,
    emit: Callable[[str], None] | None,
) -> None:
    screenshot = screenshot_provider()
    match = compare_reference_frame(screenshot, check)
    if emit is not None:
        emit(
            f"post-check {name}: matched={match.matched} "
            f"mse={match.mse:.4f} ssim={match.ssim:.6f}"
        )
    if match.matched:
        return
    failure_path: Path | None = None
    if run_dir is not None:
        run_dir.mkdir(parents=True, exist_ok=True)
        failure_path = run_dir / f"prepare_failure_{name}.png"
        failure_path.write_bytes(screenshot)
    suffix = f"; screenshot saved to {failure_path}" if failure_path else ""
    raise AndroidMacroError(
        f"{name} reference validation failed: mse={match.mse:.4f} "
        f"(limit {check.mse_threshold:.4f}), ssim={match.ssim:.6f} "
        f"(minimum {check.ssim_threshold:.6f}){suffix}"
    )


def run_named_profile(
    profile_name: str,
    *,
    prompt: Callable[[str], str] | None = None,
) -> None:
    engine_id = os.environ.get("IMB_ENGINE_ID", "").strip()
    if not engine_id:
        raise AndroidMacroError("IMB_ENGINE_ID is not set")
    profile = select_engine_profile(engine_id)
    expected_orientation = profile.get("orientation")
    if expected_orientation not in {"landscape", "portrait"}:
        raise AndroidMacroError(
            f"profile {engine_id!r} has invalid orientation "
            f"{expected_orientation!r}"
        )
    section = profile.get(profile_name)
    if not isinstance(section, Mapping) or not isinstance(section.get("steps"), list):
        raise AndroidMacroError(
            f"profile {engine_id!r} has no {profile_name!r} steps"
        )
    client = AdbMacroClient.from_environment()
    display = client.display(str(expected_orientation))
    reference_checks = reference_checks_from_environment()
    required_checks: set[str] = set()
    for step in section["steps"]:
        if not isinstance(step, Mapping):
            continue
        names = _reference_names_for_step(step)
        if (
            step.get("action")
            in {"tap_if_reference_matches", "wait_for_reference"}
            and not names
        ):
            raise AndroidMacroError(
                f"profile {engine_id!r}/{profile_name} has a reference action "
                "without a check name"
            )
        required_checks.update(names)
    workload_id = os.environ.get("IMB_WORKLOAD_ID", "").strip()
    s3b_direct_load = (
        workload_id == "S3b"
        and os.environ.get("IMB_S3B_DIRECT_LOAD", "").strip() == "1"
    )
    runs_post_checks = (
        not workload_id
        or workload_id in {"S2", "S3a", "S4"}
        or s3b_direct_load
    )
    post_checks = section.get("post_checks", [])
    if not isinstance(post_checks, list) or any(
        not isinstance(item, str) or not item for item in post_checks
    ):
        raise AndroidMacroError(
            f"profile {engine_id!r}/{profile_name} has invalid post_checks"
        )
    if runs_post_checks:
        required_checks.update(post_checks)
    missing_checks = sorted(
        name for name in required_checks if name not in reference_checks
    )
    if missing_checks:
        raise AndroidMacroError(
            "prepare requires configured reference checks: "
            + ", ".join(missing_checks)
        )
    missing_files = sorted(
        name
        for name in required_checks
        if not reference_checks[name].reference_image.is_file()
    )
    if missing_files:
        raise AndroidMacroError(
            "prepare reference images are missing: " + ", ".join(missing_files)
        )

    def log_event(message: str) -> None:
        timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        print(f"[{timestamp}] {message}", flush=True)

    event_callback = d2_event_callback_from_environment()
    touch_session: ScrcpyTouchSession | None = None
    if _steps_need_multi_touch(section["steps"]):
        touch_session = _start_multi_touch_session()

    def provide_multi_touch() -> MultiTouchInjector:
        assert touch_session is not None
        return touch_session

    try:
        execute_steps(
            section["steps"],
            runner=client,
            display=display,
            prompt=prompt,
            reference_checks=reference_checks,
            screenshot_provider=client.capture_screen_png,
            emit=log_event,
            event_callback=event_callback,
            multi_touch_provider=(
                provide_multi_touch if touch_session is not None else None
            ),
        )
    finally:
        if touch_session is not None:
            touch_session.close()
    if runs_post_checks:
        run_dir_raw = os.environ.get("IMB_RUN_DIR", "").strip()
        run_dir = Path(run_dir_raw).resolve() if run_dir_raw else None
        for name in post_checks:
            _validate_reference_check(
                name,
                check=reference_checks[name],
                screenshot_provider=client.capture_screen_png,
                run_dir=run_dir,
                emit=log_event,
            )


def run_workload_loop(profile_name: str) -> None:
    engine_id = os.environ.get("IMB_ENGINE_ID", "").strip()
    if not engine_id:
        raise AndroidMacroError("IMB_ENGINE_ID is not set")
    profile = select_engine_profile(engine_id)
    expected_orientation = profile.get("orientation")
    if expected_orientation not in {"landscape", "portrait"}:
        raise AndroidMacroError(
            f"profile {engine_id!r} has invalid orientation "
            f"{expected_orientation!r}"
        )
    section = profile.get(profile_name)
    if not isinstance(section, Mapping) or not isinstance(section.get("steps"), list):
        raise AndroidMacroError(
            f"profile {engine_id!r} has no {profile_name!r} steps"
        )
    period = section.get("period_seconds")
    if (
        not isinstance(period, (int, float))
        or isinstance(period, bool)
        or not math.isfinite(float(period))
        or float(period) <= 0.0
    ):
        raise AndroidMacroError(
            f"profile {engine_id!r}/{profile_name} needs period_seconds > 0"
        )

    client = AdbMacroClient.from_environment()
    display = client.display(str(expected_orientation))
    deadline = time.monotonic()
    event_callback = d2_event_callback_from_environment()
    touch_session: ScrcpyTouchSession | None = None
    if _steps_need_multi_touch(section["steps"]):
        touch_session = _start_multi_touch_session()

    def provide_multi_touch() -> MultiTouchInjector:
        assert touch_session is not None
        return touch_session

    try:
        while True:
            started = time.monotonic()
            execute_steps(
                section["steps"],
                runner=client,
                display=display,
                event_callback=event_callback,
                multi_touch_provider=(
                    provide_multi_touch if touch_session is not None else None
                ),
            )
            elapsed = time.monotonic() - started
            if elapsed > float(period):
                raise AndroidMacroError(
                    f"{profile_name} cycle took {elapsed:.3f}s, exceeding "
                    f"the fixed {float(period):.3f}s period"
                )
            deadline += float(period)
            time.sleep(max(0.0, deadline - time.monotonic()))
    finally:
        if touch_session is not None:
            touch_session.close()


def read_interactive_prompt(message: str) -> str:
    output: Any
    input_stream: Any
    if os.name == "nt":
        try:
            output = open("CONOUT$", "w", encoding="utf-8", buffering=1)
            input_stream = open("CONIN$", "r", encoding="utf-8")
        except OSError as exc:
            raise AndroidMacroError(
                "interactive S3b pre-advance requires a console terminal"
            ) from exc
        close_streams = True
    else:
        try:
            input_stream = open("/dev/tty", "r", encoding="utf-8")
            output = input_stream
        except OSError as exc:
            raise AndroidMacroError(
                "interactive S3b pre-advance requires a controlling terminal"
            ) from exc
        close_streams = False
    try:
        output.write(message.rstrip() + "\n")
        output.flush()
        response = input_stream.readline()
    finally:
        if os.name == "nt":
            input_stream.close()
        if close_streams:
            output.close()
    if response == "":
        raise AndroidMacroError("interactive prompt reached end of input")
    return response


def main_for_profile(profile_name: str) -> int:
    try:
        run_named_profile(profile_name)
    except AndroidMacroError as exc:
        print(f"Android macro failed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Android macro interrupted", file=sys.stderr)
        return 130
    return 0


def main_for_loop(profile_name: str) -> int:
    try:
        run_workload_loop(profile_name)
    except AndroidMacroError as exc:
        print(f"Android macro failed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Android macro interrupted", file=sys.stderr)
        return 130
    return 0
