from __future__ import annotations

import csv
from pathlib import Path

FIELDNAMES = [
    "Application",
    "ProcessID",
    "SwapChainAddress",
    "Runtime",
    "SyncInterval",
    "PresentFlags",
    "Dropped",
    "TimeInSeconds",
    "msInPresentAPI",
    "msBetweenPresents",
    "AllowsTearing",
    "PresentMode",
    "msUntilRenderComplete",
    "msUntilDisplayed",
    "msBetweenDisplayChange",
    "msFlipDelay",
    "msUntilRenderStart",
    "msGPUActive",
    "msSinceInput",
]

SLOW_FRAMES = {350, 370, 390, 410, 430, 450, 470, 490}
DROPPED_FRAME = 500


def main() -> int:
    target = Path(__file__).resolve().parent / "presentmon_v2_6_1_v1_metrics_sample.csv"
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDNAMES)
        writer.writeheader()
        for index in range(1001):
            timestamp_seconds = index * 0.01
            inside_window = 300 <= index <= 700
            if index == DROPPED_FRAME:
                present_ms = 900.0
            elif inside_window and index in SLOW_FRAMES:
                present_ms = 50.0
            elif inside_window:
                present_ms = 10.0
            else:
                present_ms = 100.0
            display_ms = 20.0 if inside_window else 8.0
            writer.writerow(
                {
                    "Application": "BenchmarkGame.exe",
                    "ProcessID": 4242,
                    "SwapChainAddress": "0x0000000000001234",
                    "Runtime": "DXGI",
                    "SyncInterval": 1,
                    "PresentFlags": 0,
                    "Dropped": 1 if index == DROPPED_FRAME else 0,
                    "TimeInSeconds": f"{timestamp_seconds:.6f}",
                    "msInPresentAPI": f"{2.0:.6f}",
                    "msBetweenPresents": f"{present_ms:.6f}",
                    "AllowsTearing": 0,
                    "PresentMode": "Hardware: Independent Flip",
                    "msUntilRenderComplete": f"{4.0:.6f}",
                    "msUntilDisplayed": f"{6.0:.6f}",
                    "msBetweenDisplayChange": f"{display_ms:.6f}",
                    "msFlipDelay": f"{0.5:.6f}",
                    "msUntilRenderStart": f"{1.0:.6f}",
                    "msGPUActive": f"{3.0:.6f}",
                    "msSinceInput": f"{12.0:.6f}",
                }
            )
    print(f"Wrote {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
