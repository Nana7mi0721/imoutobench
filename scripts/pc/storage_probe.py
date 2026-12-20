from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

MB_DIVISOR = 1024 * 1024
DEFAULT_SAVE_DIRECTORY_NAMES = frozenset(
    {
        "save",
        "saves",
        "savedata",
        "savegame",
        "savegames",
        "savefiles",
    }
)


class StorageProbeError(RuntimeError):
    pass


@dataclass(frozen=True)
class StorageProbeResult:
    package_bytes: int | None
    installed_total_bytes: int
    package_mb: float | None
    installed_total_mb: float
    files_counted: int
    excluded_directories: tuple[str, ...]
    skipped_symlinks: int

    def summary_fields(self) -> dict[str, float | None]:
        return {
            "package_mb": self.package_mb,
            "installed_total_mb": self.installed_total_mb,
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "package_bytes": self.package_bytes,
            "installed_total_bytes": self.installed_total_bytes,
            "package_mb": self.package_mb,
            "installed_total_mb": self.installed_total_mb,
            "files_counted": self.files_counted,
            "excluded_directories": list(self.excluded_directories),
            "skipped_symlinks": self.skipped_symlinks,
        }


def _normalized_directory_name(name: str) -> str:
    return "".join(character for character in name.casefold() if character.isalnum())


def _resolve_exclusions(
    install_root: Path, directories: Iterable[str | Path]
) -> set[tuple[str, ...]]:
    excluded_relative: set[tuple[str, ...]] = set()
    for raw_directory in directories:
        candidate = Path(raw_directory)
        if not candidate.is_absolute():
            candidate = install_root / candidate
        try:
            relative = candidate.resolve().relative_to(install_root)
        except ValueError:
            continue
        if relative.parts:
            excluded_relative.add(
                tuple(part.casefold() for part in relative.parts)
            )
    return excluded_relative


def _is_excluded(
    relative_parts: tuple[str, ...],
    explicit_exclusions: set[tuple[str, ...]],
) -> bool:
    folded_parts = tuple(part.casefold() for part in relative_parts)
    if folded_parts in explicit_exclusions:
        return True
    for excluded in explicit_exclusions:
        if folded_parts[: len(excluded)] == excluded:
            return True
    return bool(
        folded_parts
        and _normalized_directory_name(folded_parts[-1])
        in DEFAULT_SAVE_DIRECTORY_NAMES
    )


def _measure_installed_tree(
    install_root: Path, excluded_directories: Iterable[str | Path]
) -> tuple[int, int, int, tuple[str, ...]]:
    explicit_exclusions = _resolve_exclusions(
        install_root, excluded_directories
    )
    total_bytes = 0
    files_counted = 0
    skipped_symlinks = 0
    excluded_seen: set[str] = set()
    pending: list[tuple[Path, tuple[str, ...]]] = [(install_root, ())]

    while pending:
        directory, relative_parts = pending.pop()
        try:
            with os.scandir(directory) as iterator:
                entries = list(iterator)
        except OSError as exc:
            raise StorageProbeError(
                f"cannot scan installed directory {directory}: {exc}"
            ) from exc

        for entry in entries:
            child_parts = relative_parts + (entry.name,)
            try:
                if entry.is_symlink():
                    skipped_symlinks += 1
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if _is_excluded(child_parts, explicit_exclusions):
                        excluded_seen.add(
                            "/".join(child_parts)
                        )
                        continue
                    pending.append((Path(entry.path), child_parts))
                    continue
                stat_result = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise StorageProbeError(
                    f"cannot inspect installed path {entry.path}: {exc}"
                ) from exc
            total_bytes += stat_result.st_size
            files_counted += 1

    return total_bytes, files_counted, skipped_symlinks, tuple(sorted(excluded_seen))


def probe_storage(
    package_path: str | Path | None,
    install_dir: str | Path,
    excluded_directories: Iterable[str | Path] = (),
) -> StorageProbeResult:
    install_root = Path(install_dir).resolve()
    if not install_root.is_dir():
        raise StorageProbeError(
            f"installed directory does not exist or is not a directory: {install_root}"
        )

    package_bytes: int | None = None
    if package_path is not None:
        package = Path(package_path).resolve()
        if not package.is_file():
            raise StorageProbeError(
                f"package file does not exist or is not a file: {package}"
            )
        package_bytes = package.stat().st_size

    (
        installed_total_bytes,
        files_counted,
        skipped_symlinks,
        excluded_seen,
    ) = _measure_installed_tree(install_root, excluded_directories)

    return StorageProbeResult(
        package_bytes=package_bytes,
        installed_total_bytes=installed_total_bytes,
        package_mb=(
            package_bytes / MB_DIVISOR if package_bytes is not None else None
        ),
        installed_total_mb=installed_total_bytes / MB_DIVISOR,
        files_counted=files_counted,
        excluded_directories=excluded_seen,
        skipped_symlinks=skipped_symlinks,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure package and installed-directory sizes without save data."
    )
    parser.add_argument("--package", required=True, help="Installer or archive file.")
    parser.add_argument(
        "--install-dir", required=True, help="Extracted or installed game directory."
    )
    parser.add_argument(
        "--exclude-dir",
        action="append",
        default=[],
        help="Additional directory (relative to --install-dir) to exclude.",
    )
    parser.add_argument("--output", help="Optional JSON output path.")
    args = parser.parse_args(argv)

    try:
        result = probe_storage(
            package_path=args.package,
            install_dir=args.install_dir,
            excluded_directories=args.exclude_dir,
        )
    except (OSError, StorageProbeError) as exc:
        print(f"storage probe failed: {exc}", file=sys.stderr)
        return 1

    rendered = json.dumps(result.to_dict(), ensure_ascii=False, indent=2) + "\n"
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
