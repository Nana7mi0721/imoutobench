from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tests.sample_factory import write_sample_raw_data  # noqa: E402


def main() -> int:
    target = Path(__file__).resolve().parent / "sample_raw_data"
    written = write_sample_raw_data(target)
    print(f"Wrote {len(written)} sample raw runs to {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
