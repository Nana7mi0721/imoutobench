from __future__ import annotations

import sys

from android_macro_common import (
    AndroidMacroError,
    main_for_profile,
    read_interactive_prompt,
)


def main() -> int:
    prepare_result = main_for_profile("prepare")
    if prepare_result != 0:
        return prepare_result
    try:
        read_interactive_prompt(
            "Slot 1 is loaded. Advance to Day 1 midnight on the phone, "
            "leave the night scene stable, then return here and press Enter. "
            "The 60-second capture starts only after the configured stability wait."
        )
    except AndroidMacroError as exc:
        print(f"Android S3b pre-advance failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
