from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import cv2
import numpy as np

LATENCY_KINDS = ("cold_start_tti", "save_load", "night_ui_open")


class TtiDetectionError(RuntimeError):
    pass


class StableFrameNotFoundError(TtiDetectionError):
    pass


@dataclass(frozen=True)
class Roi:
    x: int
    y: int
    width: int
    height: int

    def to_xyxy(self) -> tuple[int, int, int, int]:
        return self.x, self.y, self.x + self.width, self.y + self.height

    def to_dict(self) -> dict[str, int]:
        return {
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
        }


@dataclass(frozen=True)
class TtiDetectionResult:
    latency_ms: float
    detected_frame_index: int
    detected_timestamp_ms: float
    event_start_ms: float
    mse: float
    ssim: float
    frames_examined: int
    fps: float | None
    consecutive_frames: int
    roi: Roi | None


@dataclass(frozen=True)
class FirstRenderedFrameResult:
    latency_ms: float
    detected_frame_index: int
    detected_timestamp_ms: float
    event_start_ms: float
    mean_luma: float
    std_luma: float
    nonblack_fraction: float
    frames_examined: int
    fps: float | None
    consecutive_frames: int
    roi: Roi | None


def parse_roi(value: str) -> Roi:
    parts = [part.strip() for part in value.split(",")]
    if len(parts) != 4:
        raise ValueError("ROI must use X,Y,WIDTH,HEIGHT format")
    try:
        x, y, width, height = (int(part) for part in parts)
    except ValueError as exc:
        raise ValueError("ROI values must be integers") from exc
    if x < 0 or y < 0 or width <= 0 or height <= 0:
        raise ValueError("ROI requires x >= 0, y >= 0, width > 0, height > 0")
    return Roi(x=x, y=y, width=width, height=height)


def crop_gray(image: np.ndarray, roi: Roi | None) -> np.ndarray:
    if roi is None:
        crop = image
    else:
        height, width = image.shape[:2]
        if roi.x + roi.width > width or roi.y + roi.height > height:
            raise TtiDetectionError(
                f"ROI {roi.to_dict()} exceeds frame dimensions {width}x{height}"
            )
        crop = image[
            roi.y : roi.y + roi.height,
            roi.x : roi.x + roi.width,
        ]
    if crop.ndim == 3:
        return cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    return crop


_crop_gray = crop_gray


def compute_mse(first: np.ndarray, second: np.ndarray) -> float:
    if first.shape != second.shape:
        raise ValueError("MSE inputs must have the same shape")
    difference = first.astype(np.float64) - second.astype(np.float64)
    return float(np.mean(difference * difference))


def compute_ssim(first: np.ndarray, second: np.ndarray) -> float:
    if first.shape != second.shape:
        raise ValueError("SSIM inputs must have the same shape")
    if first.ndim != 2 or second.ndim != 2:
        raise ValueError("SSIM inputs must be single-channel grayscale images")

    image_a = first.astype(np.float64)
    image_b = second.astype(np.float64)
    minimum_dimension = min(image_a.shape)
    window_size = min(11, minimum_dimension)
    if window_size % 2 == 0:
        window_size -= 1
    if window_size < 3:
        raise TtiDetectionError("SSIM ROI must be at least 3x3 pixels")

    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    mu_a = cv2.GaussianBlur(
        image_a, (window_size, window_size), sigmaX=1.5
    )
    mu_b = cv2.GaussianBlur(
        image_b, (window_size, window_size), sigmaX=1.5
    )
    mu_a_squared = mu_a * mu_a
    mu_b_squared = mu_b * mu_b
    mu_product = mu_a * mu_b
    sigma_a_squared = np.maximum(
        cv2.GaussianBlur(
            image_a * image_a, (window_size, window_size), sigmaX=1.5
        )
        - mu_a_squared,
        0.0,
    )
    sigma_b_squared = np.maximum(
        cv2.GaussianBlur(
            image_b * image_b, (window_size, window_size), sigmaX=1.5
        )
        - mu_b_squared,
        0.0,
    )
    sigma_ab = (
        cv2.GaussianBlur(
            image_a * image_b, (window_size, window_size), sigmaX=1.5
        )
        - mu_product
    )
    numerator = (2.0 * mu_product + c1) * (2.0 * sigma_ab + c2)
    denominator = (
        (mu_a_squared + mu_b_squared + c1)
        * (sigma_a_squared + sigma_b_squared + c2)
    )
    return float(np.mean(numerator / denominator))


def _frame_timestamp_ms(
    capture: cv2.VideoCapture,
    frame_index: int,
    fps: float | None,
    *,
    prefer_container_timestamps: bool = False,
) -> float:
    position_ms = float(capture.get(cv2.CAP_PROP_POS_MSEC))
    position_valid = math.isfinite(position_ms) and position_ms >= 0.0
    if prefer_container_timestamps and position_valid:
        return position_ms
    if fps is not None:
        return frame_index * 1000.0 / fps
    if position_valid:
        return position_ms
    raise TtiDetectionError(
        "video does not expose a usable FPS or frame timestamp"
    )


def detect_stable_reference(
    video_path: str | Path,
    reference_path: str | Path,
    *,
    roi: Roi | None = None,
    mse_threshold: float = 100.0,
    ssim_threshold: float = 0.98,
    consecutive_frames: int = 3,
    event_start_ms: float = 0.0,
    skip_mismatched_dimensions: bool = False,
    prefer_container_timestamps: bool = False,
) -> TtiDetectionResult:
    if not math.isfinite(mse_threshold) or mse_threshold < 0.0:
        raise TtiDetectionError("mse_threshold must be a finite number >= 0")
    if not math.isfinite(ssim_threshold) or not -1.0 <= ssim_threshold <= 1.0:
        raise TtiDetectionError("ssim_threshold must be within [-1, 1]")
    if consecutive_frames < 1:
        raise TtiDetectionError("consecutive_frames must be >= 1")
    if not math.isfinite(event_start_ms) or event_start_ms < 0.0:
        raise TtiDetectionError("event_start_ms must be a finite number >= 0")

    reference = cv2.imread(str(reference_path), cv2.IMREAD_COLOR)
    if reference is None:
        raise TtiDetectionError(
            f"cannot read reference frame image: {reference_path}"
        )

    capture = cv2.VideoCapture(str(video_path))
    if not capture.isOpened():
        capture.release()
        raise TtiDetectionError(f"cannot open video: {video_path}")

    try:
        fps_value = float(capture.get(cv2.CAP_PROP_FPS))
        fps = (
            fps_value
            if math.isfinite(fps_value) and fps_value > 0.0
            else None
        )
        frame_index = 0
        matches_in_a_row = 0
        run_start_index: int | None = None
        run_start_timestamp: float | None = None
        run_start_mse: float | None = None
        run_start_ssim: float | None = None

        while True:
            read_ok, frame = capture.read()
            if not read_ok:
                break
            if frame.shape[:2] != reference.shape[:2]:
                if skip_mismatched_dimensions:
                    matches_in_a_row = 0
                    run_start_index = None
                    run_start_timestamp = None
                    run_start_mse = None
                    run_start_ssim = None
                    frame_index += 1
                    continue
                raise TtiDetectionError(
                    "video and reference frame dimensions differ: "
                    f"{frame.shape[1]}x{frame.shape[0]} vs "
                    f"{reference.shape[1]}x{reference.shape[0]}"
                )

            frame_gray = _crop_gray(frame, roi)
            reference_gray = _crop_gray(reference, roi)
            mse = compute_mse(frame_gray, reference_gray)
            ssim = compute_ssim(frame_gray, reference_gray)
            timestamp_ms = _frame_timestamp_ms(
                capture,
                frame_index,
                fps,
                prefer_container_timestamps=prefer_container_timestamps,
            )
            matches = (
                mse <= mse_threshold and ssim >= ssim_threshold
            )

            if matches:
                if matches_in_a_row == 0:
                    run_start_index = frame_index
                    run_start_timestamp = timestamp_ms
                    run_start_mse = mse
                    run_start_ssim = ssim
                matches_in_a_row += 1
                if matches_in_a_row >= consecutive_frames:
                    assert run_start_index is not None
                    assert run_start_timestamp is not None
                    assert run_start_mse is not None
                    assert run_start_ssim is not None
                    latency_ms = run_start_timestamp - event_start_ms
                    if latency_ms < -1e-9:
                        raise TtiDetectionError(
                            "stable reference was detected before the event start "
                            f"({run_start_timestamp:.3f} ms < {event_start_ms:.3f} ms)"
                        )
                    return TtiDetectionResult(
                        latency_ms=max(0.0, latency_ms),
                        detected_frame_index=run_start_index,
                        detected_timestamp_ms=run_start_timestamp,
                        event_start_ms=event_start_ms,
                        mse=run_start_mse,
                        ssim=run_start_ssim,
                        frames_examined=frame_index + 1,
                        fps=fps,
                        consecutive_frames=consecutive_frames,
                        roi=roi,
                    )
            else:
                matches_in_a_row = 0
                run_start_index = None
                run_start_timestamp = None
                run_start_mse = None
                run_start_ssim = None
            frame_index += 1
    finally:
        capture.release()

    raise StableFrameNotFoundError(
        f"no {consecutive_frames}-frame stable reference run was found in {video_path}"
    )


def detect_first_rendered_frame(
    video_path: str | Path,
    *,
    roi: Roi | None = None,
    consecutive_frames: int = 3,
    event_start_ms: float = 0.0,
    min_luma: float = 3.0,
    min_std: float = 8.0,
    min_nonblack_fraction: float = 0.02,
    trough_luma: float = 40.0,
    trough_std: float = 8.0,
    launch_change_mse: float = 1000.0,
    nonblack_threshold: int = 24,
    analysis_size: tuple[int, int] = (320, 144),
    prefer_container_timestamps: bool = False,
) -> FirstRenderedFrameResult:
    """Detect the first stable non-black/non-solid engine rendered frame."""
    if consecutive_frames < 1:
        raise TtiDetectionError("consecutive_frames must be >= 1")
    if not math.isfinite(event_start_ms) or event_start_ms < 0.0:
        raise TtiDetectionError("event_start_ms must be a finite number >= 0")
    if min_luma < 0.0 or min_std < 0.0 or not 0.0 <= min_nonblack_fraction <= 1.0:
        raise TtiDetectionError("invalid frame content thresholds")

    capture = cv2.VideoCapture(str(video_path))
    if not capture.isOpened():
        capture.release()
        raise TtiDetectionError(f"cannot open video: {video_path}")

    try:
        fps_value = float(capture.get(cv2.CAP_PROP_FPS))
        fps = (
            fps_value
            if math.isfinite(fps_value) and fps_value > 0.0
            else None
        )
        stats: list[tuple[float, float, float, float]] = []
        launch_cut: int | None = None
        last_small: np.ndarray | None = None
        frame_index = 0
        while True:
            read_ok, frame = capture.read()
            if not read_ok:
                break
            gray = crop_gray(frame, roi)
            small = cv2.resize(gray, analysis_size, interpolation=cv2.INTER_AREA)
            mean_luma = float(small.mean())
            std_luma = float(small.std())
            nonblack_fraction = float(
                np.count_nonzero(small > nonblack_threshold) / small.size
            )
            step_mse = 0.0
            if last_small is not None:
                previous_std, previous_frac = stats[-1][1], stats[-1][2]
                difference = small.astype(np.float64) - last_small.astype(np.float64)
                step_mse = float(np.mean(difference * difference))
                content_before = previous_std > 20.0 and previous_frac > 0.3
                if (
                    launch_cut is None
                    and content_before
                    and step_mse >= launch_change_mse
                ):
                    launch_cut = frame_index
            last_small = small
            stats.append((mean_luma, std_luma, nonblack_fraction, step_mse))
            frame_index += 1
    finally:
        capture.release()

    if not stats:
        raise StableFrameNotFoundError(f"video has no decodable frames: {video_path}")

    search_start = launch_cut if launch_cut is not None else 0
    trough = next(
        (
            index
            for index in range(search_start, len(stats))
            if stats[index][0] <= trough_luma and stats[index][1] <= trough_std
        ),
        search_start,
    )
    run = 0
    run_start: int | None = None
    for index in range(trough, len(stats)):
        mean_luma, std_luma, nonblack_fraction, step_mse = stats[index]
        valid = (
            mean_luma >= min_luma
            and std_luma >= min_std
            and nonblack_fraction >= min_nonblack_fraction
        )
        if valid:
            if run == 0:
                run_start = index
            run += 1
            if run >= consecutive_frames:
                assert run_start is not None
                capture = cv2.VideoCapture(str(video_path))
                try:
                    capture.set(cv2.CAP_PROP_POS_FRAMES, run_start)
                    capture.read()
                    timestamp_ms = _frame_timestamp_ms(
                        capture,
                        run_start,
                        fps,
                        prefer_container_timestamps=prefer_container_timestamps,
                    )
                finally:
                    capture.release()
                return FirstRenderedFrameResult(
                    latency_ms=max(0.0, timestamp_ms - event_start_ms),
                    detected_frame_index=run_start,
                    detected_timestamp_ms=timestamp_ms,
                    event_start_ms=event_start_ms,
                    mean_luma=stats[run_start][0],
                    std_luma=stats[run_start][1],
                    nonblack_fraction=stats[run_start][2],
                    frames_examined=len(stats),
                    fps=fps,
                    consecutive_frames=consecutive_frames,
                    roi=roi,
                )
        else:
            run = 0
            run_start = None

    raise StableFrameNotFoundError(
        f"no {consecutive_frames}-frame non-black engine frame run was found "
        f"in {video_path}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Locate a stable reference frame run in a recorded video."
    )
    parser.add_argument("--video", required=True, help="Recorded video path.")
    parser.add_argument(
        "--reference", required=True, help="Stable reference frame PNG path."
    )
    parser.add_argument(
        "--kind",
        choices=LATENCY_KINDS,
        default="cold_start_tti",
        help="Latency field represented by the event start and detected frame.",
    )
    parser.add_argument(
        "--roi",
        help="Optional X,Y,WIDTH,HEIGHT crop applied to both video and reference.",
    )
    parser.add_argument(
        "--event-start-ms",
        type=float,
        default=0.0,
        help="Event time within the video timeline; latency is measured from here.",
    )
    parser.add_argument(
        "--mse-threshold",
        type=float,
        default=100.0,
        help="Maximum grayscale MSE for a matching frame.",
    )
    parser.add_argument(
        "--ssim-threshold",
        type=float,
        default=0.98,
        help="Minimum grayscale SSIM for a matching frame.",
    )
    parser.add_argument(
        "--consecutive-frames",
        type=int,
        default=3,
        help="Required consecutive matching frames.",
    )
    parser.add_argument("--output", help="Optional JSON output path.")
    args = parser.parse_args(argv)

    try:
        roi = parse_roi(args.roi) if args.roi else None
        result = detect_stable_reference(
            video_path=args.video,
            reference_path=args.reference,
            roi=roi,
            mse_threshold=args.mse_threshold,
            ssim_threshold=args.ssim_threshold,
            consecutive_frames=args.consecutive_frames,
            event_start_ms=args.event_start_ms,
        )
    except (OSError, ValueError, TtiDetectionError) as exc:
        print(f"TTI detection failed: {exc}", file=sys.stderr)
        return 1

    payload: dict[str, object] = {
        "kind": args.kind,
        args.kind: result.latency_ms,
        "detected_frame_index": result.detected_frame_index,
        "detected_timestamp_ms": result.detected_timestamp_ms,
        "event_start_ms": result.event_start_ms,
        "mse": result.mse,
        "ssim": result.ssim,
        "frames_examined": result.frames_examined,
        "fps": result.fps,
        "consecutive_frames": result.consecutive_frames,
        "roi": result.roi.to_dict() if result.roi is not None else None,
    }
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
