from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import cv2

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from fixtures.macros import pc_macro_common as macro_common  # noqa: E402
from scripts.pc.window_capture import (  # noqa: E402
    WindowFrameCapture,
    client_rect_on_screen,
    enable_dpi_awareness,
    find_main_window,
    focus_window,
)
from scripts.pc.windows_ctypes import load_windows_dll  # noqa: E402
from scripts.pc.run_pc_bench import PcBenchError, load_pc_config  # noqa: E402

DEFAULT_CONFIG_PATH = "configs/pc_targets.json"


def resolve_target(
    engine_id: str, config_path: str | Path
) -> tuple[Path, tuple[str, ...], dict[str, str]]:
    """Resolve executable, launch args, and env from the local PC config."""
    try:
        config = load_pc_config(config_path)
    except PcBenchError as exc:
        raise SystemExit(
            f"cannot load PC targets config {config_path}: {exc}; "
            "copy configs/pc_targets.example.json to configs/pc_targets.json "
            "and fill in the local game paths first"
        ) from exc
    target = config.targets.get(engine_id)
    if target is None:
        available = ", ".join(sorted(config.targets)) or "<none>"
        raise SystemExit(
            f"engine {engine_id!r} not found in {config_path} "
            f"(available: {available})"
        )
    return target.executable_path, target.launch_args, target.env


class _CapturingSink:
    """Macro sink that saves a frame after every executed step."""

    def __init__(
        self,
        inner: macro_common.WindowsKeySink,
        capture: WindowFrameCapture,
        out_dir: Path,
        prefix: str,
    ) -> None:
        self.inner = inner
        self.capture = capture
        self.out_dir = out_dir
        self.prefix = prefix
        self.index = 0

    def ensure_ready(self) -> None:
        self.inner.ensure_ready()

    def send_key(
        self,
        name: str,
        *,
        before_input: Callable[[], None] | None = None,
    ) -> None:
        macro_common._invoke_input_action(
            self.inner.send_key, (name,), before_input
        )

    def click(
        self,
        normalized_x: float,
        normalized_y: float,
        *,
        before_input: Callable[[], None] | None = None,
    ) -> None:
        macro_common._invoke_input_action(
            self.inner.click, (normalized_x, normalized_y), before_input
        )

    def right_click(
        self, *, before_input: Callable[[], None] | None = None
    ) -> None:
        macro_common._invoke_input_action(
            self.inner.right_click, (), before_input
        )

    def capture_frame(self) -> Any:
        return self.capture.grab().copy()

    def snapshot(self, label: str) -> None:
        frame = self.capture.grab().copy()
        safe = "".join(
            character if character.isalnum() else "_"
            for character in label
        )[:40]
        name = f"{self.prefix}_{self.index:02d}_{safe}.png"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(self.out_dir / name), frame)
        print(f"saved {name}")
        self.index += 1


def _profile_steps(engine_id: str, profile_key: str) -> list[Mapping[str, Any]]:
    profiles = macro_common.load_profiles()
    section = profiles.get(engine_id)
    if not isinstance(section, Mapping):
        raise SystemExit(f"no macro profile for engine {engine_id}")
    entry = section.get(profile_key)
    if not isinstance(entry, Mapping):
        raise SystemExit(f"no profile {engine_id}/{profile_key}")
    steps = entry.get("steps")
    if not isinstance(steps, list):
        raise SystemExit(f"profile {engine_id}/{profile_key} has no steps")
    return steps


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Capture PC reference frames for D2 latency detection."
    )
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG_PATH,
        help="local PC targets config (gitignored), relative to repo root",
    )
    parser.add_argument("--engine", default="imouto_life_monochrome")
    parser.add_argument(
        "--profile", default="", help="macro profile key, e.g. S2_prepare"
    )
    parser.add_argument(
        "--out-dir", default="raw_data/_references/pc"
    )
    parser.add_argument(
        "--prefix", default="", help="output file prefix"
    )
    parser.add_argument(
        "--settle",
        type=float,
        default=6.0,
        help="seconds to wait before running the macro steps",
    )
    parser.add_argument(
        "--trailing",
        type=float,
        default=1.0,
        help="seconds to wait after the last step before the final frame",
    )
    parser.add_argument(
        "--reference-out",
        default="",
        help="write the final frame to this path as a D2 reference image",
    )
    args = parser.parse_args(argv)

    enable_dpi_awareness()
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = ROOT_DIR / config_path
    executable, launch_args, target_env = resolve_target(
        args.engine, config_path
    )
    if not executable.is_file():
        raise SystemExit(f"target executable not found: {executable}")
    process = subprocess.Popen(
        [str(executable), *launch_args],
        cwd=str(executable.parent),
        env=os.environ | target_env,
    )
    try:
        handle = find_main_window(process.pid, timeout_seconds=30.0)
        focus_window(handle)
        time.sleep(args.settle)
        rect = client_rect_on_screen(handle)
        out_dir = ROOT_DIR / args.out_dir
        prefix = args.prefix or args.engine
        with WindowFrameCapture(handle, rect.width, rect.height) as capture:
            _park_cursor(rect)
            sink = _CapturingSink(
                macro_common.WindowsKeySink(
                    process.pid, rect.width, rect.height
                ),
                capture,
                out_dir,
                prefix,
            )
            sink.snapshot("initial")
            if args.profile and args.profile != "none":
                os.environ["IMB_ENGINE_ID"] = args.engine
                steps = _profile_steps(args.engine, args.profile)
                macro_common.execute_steps(
                    steps,
                    sink=sink,
                    after_step=lambda index, step: sink.snapshot(
                        str(step.get("label") or f"step{index + 1}")
                    ),
                )
                time.sleep(args.trailing)
                sink.snapshot("final")
            if args.reference_out:
                frame = capture.grab().copy()
                out_path = ROOT_DIR / args.reference_out
                out_path.parent.mkdir(parents=True, exist_ok=True)
                cv2.imwrite(str(out_path), frame)
                print(f"reference saved {out_path}")
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
    return 0


def _park_cursor(rect) -> None:
    user32 = load_windows_dll("user32")
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    set_cursor_position = user32.SetCursorPos
    set_cursor_position.argtypes = [ctypes.c_int, ctypes.c_int]
    set_cursor_position.restype = wintypes.BOOL
    screen_width = int(user32.GetSystemMetrics(0))
    screen_height = int(user32.GetSystemMetrics(1))
    x = rect.left + rect.width + 24
    y = rect.top + rect.height + 24
    if x >= screen_width or y >= screen_height:
        x, y = rect.left - 24, rect.top - 24
    set_cursor_position(
        min(max(0, x), max(0, screen_width - 1)),
        min(max(0, y), max(0, screen_height - 1)),
    )


if __name__ == "__main__":
    raise SystemExit(main())
