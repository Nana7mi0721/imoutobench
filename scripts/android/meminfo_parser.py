from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Mapping, Sequence

KB_TO_MB = 1024.0


class MemInfoParseError(ValueError):
    pass


@dataclass(frozen=True)
class ProcessMemory:
    pid: int
    process_name: str
    total_pss_kb: int
    native_heap_kb: int
    graphics_kb: int
    egl_mtrack_kb: int
    gl_mtrack_kb: int
    dalvik_art_kb: int
    unknown_ashmem_webview_kb: int
    private_dirty_kb: int = 0


@dataclass(frozen=True)
class MemorySnapshot:
    processes: tuple[ProcessMemory, ...]
    total_pss_kb: int
    native_heap_kb: int
    graphics_kb: int
    egl_mtrack_kb: int
    gl_mtrack_kb: int
    dalvik_art_kb: int
    unknown_ashmem_webview_kb: int
    private_dirty_kb: int = 0

    def to_resource_fields(self) -> dict[str, float]:
        return {
            "pss_total_mb": self.total_pss_kb / KB_TO_MB,
            "private_dirty_mb": self.private_dirty_kb / KB_TO_MB,
            "native_heap_mb": self.native_heap_kb / KB_TO_MB,
            "graphics_mb": self.graphics_kb / KB_TO_MB,
            "egl_mtrack_mb": self.egl_mtrack_kb / KB_TO_MB,
            "gl_mtrack_mb": self.gl_mtrack_kb / KB_TO_MB,
            "dalvik_art_mb": self.dalvik_art_kb / KB_TO_MB,
            "unknown_ashmem_webview_mb": (
                self.unknown_ashmem_webview_kb / KB_TO_MB
            ),
        }


@dataclass(frozen=True)
class ProcessListEntry:
    pid: int
    uid: int | None
    name: str


_SECTION_PATTERN = re.compile(
    r"^\*\*\s+MEMINFO in pid\s+(\d+)\s+\[(.*?)\]\s+\*\*\s*$",
    re.MULTILINE,
)
_APP_SUMMARY_VALUE_PATTERN = re.compile(
    r"^\s*([A-Za-z][A-Za-z0-9 /()_-]*?)\s*:\s*([\d,]+)(?:\s|$)",
    re.MULTILINE,
)
_TABLE_VALUE_PATTERN = re.compile(
    r"^\s*([A-Za-z][A-Za-z0-9 /._+-]*?)\s+([\d,]+)(?:\s|$)",
    re.MULTILINE,
)
_PRIVATE_DIRTY_TOTAL_PATTERN = re.compile(
    r"^\s*TOTAL(?:\s+PSS)?\s+([\d,]+)\s+([\d,]+)(?:\s|$)",
    re.MULTILINE,
)
_PACKAGE_UID_PATTERN = re.compile(r"\buserId=(\d+)\b")
_APP_ID_PATTERN = re.compile(r"\bappId=(\d+)\b")
_APP_UID_PATTERN = re.compile(r"^app_(\d+)$")
_USER_APP_UID_PATTERN = re.compile(r"^u(\d+)_a(\d+)$")
_USER_ISOLATED_UID_PATTERN = re.compile(r"^u(\d+)_i(\d+)$")
_PROCESS_RECORD_PROCESS_PATTERN = re.compile(
    r"ProcessRecord\{[^}]*?\b(\d+):(\S+)"
)
_PROC_SUMMARY_PROCESS_PATTERN = re.compile(
    r"^\s*Proc #\s*\d+:.*?\b(\d+):(\S+)"
)
_PROC_ASSOCIATION_PATTERN = re.compile(r"<=Proc\{\d+:([^/\s}]+)/")
_COMPONENT_PACKAGE_PATTERN = re.compile(r"\b([A-Za-z0-9_.]+)/")


def _parse_kb(value: str) -> int:
    try:
        parsed = int(value.replace(",", ""))
    except ValueError as exc:
        raise MemInfoParseError(f"invalid kilobyte value: {value!r}") from exc
    if parsed < 0:
        raise MemInfoParseError(f"kilobyte value must be >= 0: {parsed}")
    return parsed


def _named_values(pattern: re.Pattern[str], text: str) -> dict[str, int]:
    values: dict[str, int] = {}
    for match in pattern.finditer(text):
        key = " ".join(match.group(1).casefold().split())
        value = _parse_kb(match.group(2))
        values[key] = values.get(key, 0) + value
    return values


def _first(values: Mapping[str, int], *names: str) -> int:
    for name in names:
        normalized = " ".join(name.casefold().split())
        if normalized in values:
            return values[normalized]
    return 0


def _parse_section(pid: int, process_name: str, body: str) -> ProcessMemory:
    summary_marker = re.search(r"^\s*App Summary\s*$", body, re.MULTILINE)
    table_body = (
        body[: summary_marker.start()] if summary_marker is not None else body
    )
    summary_body = (
        body[summary_marker.end() :] if summary_marker is not None else ""
    )
    table = _named_values(_TABLE_VALUE_PATTERN, table_body)
    summary = _named_values(_APP_SUMMARY_VALUE_PATTERN, summary_body)

    total_pss_kb = _first(summary, "TOTAL")
    if total_pss_kb == 0:
        total_pss_kb = _first(table, "TOTAL PSS", "TOTAL")
    if total_pss_kb <= 0:
        raise MemInfoParseError(
            f"pid {pid} ({process_name}) has no positive TOTAL PSS value"
        )

    native_heap_kb = _first(summary, "Native Heap", "Native Heap")
    if native_heap_kb == 0:
        native_heap_kb = _first(table, "Native Heap")
    graphics_kb = _first(summary, "Graphics")
    if graphics_kb == 0:
        graphics_kb = _first(table, "Graphics", "Gfx dev")
    egl_mtrack_kb = _first(table, "EGL mtrack")
    gl_mtrack_kb = _first(table, "GL mtrack")
    dalvik_art_kb = sum(
        _first(summary, key)
        for key in ("Dalvik Heap", "Dalvik Other", "Java Heap", "ART")
    )
    if dalvik_art_kb == 0:
        dalvik_art_kb = sum(
            _first(table, key)
            for key in ("Dalvik Heap", "Dalvik", "Java Heap", "ART")
        )
    unknown_ashmem_webview_kb = _first(summary, "Unknown")
    if unknown_ashmem_webview_kb == 0:
        unknown_ashmem_webview_kb = _first(table, "Unknown")
    unknown_ashmem_webview_kb += _first(table, "Ashmem")
    unknown_ashmem_webview_kb += _first(table, "WebView")
    private_dirty_matches = list(
        _PRIVATE_DIRTY_TOTAL_PATTERN.finditer(table_body)
    )
    private_dirty_kb = (
        int(private_dirty_matches[-1].group(2).replace(",", ""))
        if private_dirty_matches
        else 0
    )
    return ProcessMemory(
        pid=pid,
        process_name=process_name,
        total_pss_kb=total_pss_kb,
        native_heap_kb=native_heap_kb,
        graphics_kb=graphics_kb,
        egl_mtrack_kb=egl_mtrack_kb,
        gl_mtrack_kb=gl_mtrack_kb,
        dalvik_art_kb=dalvik_art_kb,
        unknown_ashmem_webview_kb=unknown_ashmem_webview_kb,
        private_dirty_kb=private_dirty_kb,
    )


def parse_meminfo_output(output: str) -> MemorySnapshot:
    matches = list(_SECTION_PATTERN.finditer(output))
    if not matches:
        raise MemInfoParseError(
            "dumpsys meminfo output contains no '** MEMINFO in pid ... **' section"
        )
    processes: list[ProcessMemory] = []
    seen_pids: set[int] = set()
    for index, match in enumerate(matches):
        pid = int(match.group(1))
        if pid in seen_pids:
            raise MemInfoParseError(
                f"dumpsys meminfo output contains duplicate pid {pid}"
            )
        seen_pids.add(pid)
        body_end = (
            matches[index + 1].start()
            if index + 1 < len(matches)
            else len(output)
        )
        processes.append(
            _parse_section(pid, match.group(2).strip(), output[match.end() : body_end])
        )

    return MemorySnapshot(
        processes=tuple(processes),
        total_pss_kb=sum(item.total_pss_kb for item in processes),
        native_heap_kb=sum(item.native_heap_kb for item in processes),
        graphics_kb=sum(item.graphics_kb for item in processes),
        egl_mtrack_kb=sum(item.egl_mtrack_kb for item in processes),
        gl_mtrack_kb=sum(item.gl_mtrack_kb for item in processes),
        dalvik_art_kb=sum(item.dalvik_art_kb for item in processes),
        unknown_ashmem_webview_kb=sum(
            item.unknown_ashmem_webview_kb for item in processes
        ),
        private_dirty_kb=sum(item.private_dirty_kb for item in processes),
    )


def parse_package_uid(output: str) -> int:
    match = _PACKAGE_UID_PATTERN.search(output)
    if match is not None:
        return int(match.group(1))
    app_id = _APP_ID_PATTERN.search(output)
    if app_id is not None:
        return 10_000 + int(app_id.group(1))
    raise MemInfoParseError(
        "dumpsys package output contains neither userId nor appId"
    )


def parse_android_uid(value: str) -> int:
    text = value.strip()
    if text.isdigit():
        return int(text)
    app_uid = _APP_UID_PATTERN.fullmatch(text)
    if app_uid is not None:
        return 10_000 + int(app_uid.group(1))
    user_app = _USER_APP_UID_PATTERN.fullmatch(text)
    if user_app is not None:
        return int(user_app.group(1)) * 100_000 + 10_000 + int(user_app.group(2))
    isolated = _USER_ISOLATED_UID_PATTERN.fullmatch(text)
    if isolated is not None:
        return (
            int(isolated.group(1)) * 100_000
            + 99_000
            + int(isolated.group(2))
        )
    raise MemInfoParseError(f"unsupported Android UID value: {value!r}")


def parse_process_list(output: str) -> tuple[ProcessListEntry, ...]:
    header: list[str] | None = None
    entries: list[ProcessListEntry] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        fields = line.split()
        if header is None:
            normalized = [field.casefold() for field in fields]
            if "pid" in normalized and (
                "uid" in normalized or "user" in normalized
            ) and "name" in normalized:
                header = normalized
            continue
        if fields == header:
            continue
        pid_index = header.index("pid")
        uid_index = (
            header.index("uid") if "uid" in header else header.index("user")
        )
        name_index = header.index("name")
        required = max(pid_index, uid_index, name_index)
        values = line.split(None, len(header) - 1)
        if len(values) <= required:
            raise MemInfoParseError(f"malformed ps row: {raw_line!r}")
        try:
            pid = int(values[pid_index])
        except ValueError as exc:
            raise MemInfoParseError(
                f"invalid PID in ps row: {raw_line!r}"
            ) from exc
        try:
            parsed_uid: int | None = parse_android_uid(values[uid_index])
        except MemInfoParseError:
            parsed_uid = None
        entries.append(
            ProcessListEntry(
                pid=pid,
                uid=parsed_uid,
                name=values[name_index],
            )
        )
    if header is None:
        raise MemInfoParseError(
            "ps output is missing PID, UID/USER and NAME columns"
        )
    if not entries:
        raise MemInfoParseError("ps output contains no process rows")
    return tuple(entries)


def select_target_processes(
    entries: Sequence[ProcessListEntry],
    *,
    package_name: str,
    package_uid: int,
    additional_pids: Sequence[int] = (),
) -> tuple[ProcessListEntry, ...]:
    associated = set(additional_pids)
    selected = [
        entry
        for entry in entries
        if entry.uid == package_uid
        or entry.name == package_name
        or entry.name.startswith(f"{package_name}:")
        or (
            entry.pid in associated
            and (
                ":sandboxed_process" in entry.name
                or ":privileged_process" in entry.name
            )
        )
    ]
    if not any(
        entry.name == package_name or entry.name.startswith(f"{package_name}:")
        for entry in selected
    ):
        raise MemInfoParseError(
            f"package process {package_name!r} was not found in ps output"
        )
    return tuple(sorted(selected, key=lambda entry: entry.pid))


def _is_webview_child_process(name: str) -> bool:
    normalized = name.casefold()
    return (
        ":sandboxed_process" in normalized
        or ":privileged_process" in normalized
    )


def _block_references_package(block: str, package_name: str) -> bool:
    for match in re.finditer(r"packageList=\{([^}]*)\}", block):
        members = {
            item.strip()
            for item in re.split(r"[\s,]+", match.group(1))
            if item.strip()
        }
        if package_name in members:
            return True
    for match in _PROC_ASSOCIATION_PATTERN.finditer(block):
        if match.group(1) == package_name:
            return True
    for match in _COMPONENT_PACKAGE_PATTERN.finditer(block):
        if match.group(1) == package_name:
            return True
    return False


def _indented_block(lines: Sequence[str], start: int, indent: int) -> str:
    block_lines = [lines[start]]
    for line in lines[start + 1 :]:
        if not line.strip():
            block_lines.append(line)
            continue
        current_indent = len(line) - len(line.lstrip(" "))
        if current_indent <= indent:
            break
        block_lines.append(line)
    return "\n".join(block_lines)


def parse_activity_bound_sandboxed_pids(
    output: str,
    package_name: str,
) -> tuple[int, ...]:
    if not package_name.strip():
        raise MemInfoParseError("package_name must be non-empty")
    lines = output.splitlines()
    pids: set[int] = set()

    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        process_match: re.Match[str] | None = None
        if "*APP*" in line and "ProcessRecord{" in line:
            process_match = _PROCESS_RECORD_PROCESS_PATTERN.search(line)
        elif stripped.startswith("Proc #"):
            process_match = _PROC_SUMMARY_PROCESS_PATTERN.match(line)
        if process_match is not None:
            pid = int(process_match.group(1))
            process_name = process_match.group(2)
            if _is_webview_child_process(process_name):
                indent = len(line) - len(line.lstrip(" "))
                block = _indented_block(lines, index, indent)
                if _block_references_package(block, package_name):
                    pids.add(pid)

        if "ServiceRecord{" in line and f"{package_name}/" in line:
            service_block: list[str] = [line]
            service_indent = len(line) - len(line.lstrip(" "))
            for following in lines[index + 1 : index + 40]:
                if "ServiceRecord{" in following:
                    break
                if following.strip():
                    following_indent = len(following) - len(following.lstrip(" "))
                    if following_indent < service_indent:
                        break
                service_block.append(following)
            for match in _PROCESS_RECORD_PROCESS_PATTERN.finditer(
                "\n".join(service_block)
            ):
                if _is_webview_child_process(match.group(2)):
                    pids.add(int(match.group(1)))

    return tuple(sorted(pids))


def parse_top_cpu_output(output: str) -> dict[int, float]:
    header: list[str] | None = None
    final_snapshot: dict[int, float] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        fields = line.split()
        normalized = [
            field.strip("[]").casefold() for field in fields
        ]
        has_cpu_header = any(
            token.startswith("%cpu") for token in normalized
        )
        if "pid" in normalized and has_cpu_header:
            normalized = [
                "%cpu" if token.startswith("%cpu") else token
                for token in normalized
            ]
            header = normalized
            final_snapshot = {}
            continue
        if header is None:
            continue
        pid_index = header.index("pid")
        cpu_index = header.index("%cpu")
        required = max(pid_index, cpu_index)
        values = line.split()
        if len(values) <= required or not values[pid_index].isdigit():
            continue
        try:
            pid = int(values[pid_index])
            cpu_value = float(values[cpu_index].strip("[]%"))
        except ValueError as exc:
            raise MemInfoParseError(
                f"malformed top CPU row: {raw_line!r}"
            ) from exc
        if not math.isfinite(cpu_value) or cpu_value < 0.0:
            raise MemInfoParseError(
                f"invalid top CPU value in row: {raw_line!r}"
            )
        final_snapshot[pid] = cpu_value
    if header is None:
        raise MemInfoParseError("top output is missing PID and %CPU columns")
    if not final_snapshot:
        raise MemInfoParseError("top output contains no usable CPU rows")
    return final_snapshot


def sum_normalized_cpu_pct(
    cpu_by_pid: Mapping[int, float],
    target_pids: Sequence[int],
    logical_cpu_count: int,
) -> float:
    if logical_cpu_count <= 0:
        raise MemInfoParseError("logical_cpu_count must be > 0")
    present = [pid for pid in target_pids if pid in cpu_by_pid]
    if not present:
        raise MemInfoParseError(
            "top output contains none of the target process PIDs"
        )
    total_raw_pct = sum(cpu_by_pid[pid] for pid in present)
    normalized = total_raw_pct / logical_cpu_count
    if normalized > 100.0 + 1e-6:
        raise MemInfoParseError(
            f"normalized CPU usage exceeds 100%: {normalized:.3f}%"
        )
    return min(100.0, normalized)
