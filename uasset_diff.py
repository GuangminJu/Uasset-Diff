#!/usr/bin/env python3
"""
Minimal read-only diff helper for Unreal .uasset files.

This first version does not attempt full package deserialization. It extracts:
- package summary fields that can be parsed without Unreal
- the package name map when offsets are available
- embedded Unreal-like object paths from binary strings
- other stable printable strings as fallback signals

It is designed for Git textconv / difftool usage and for quick terminal diffs.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import struct
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable


PACKAGE_TAG = 0x9E2A83C1
MAX_NAME_SCAN_BYTES = 1024 * 1024 * 8
MAX_OUTPUT_ITEMS = 40

UNREAL_PATH_RE = re.compile(
    r"(?:/(?:Game|Engine|Script|Plugin)/[A-Za-z0-9_./-]+|[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z0-9_]+)"
)
TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_./:-]{3,}")
PASCAL_RE = re.compile(r"^[A-Z][A-Za-z0-9_]+$")
HEX_RE = re.compile(r"^[0-9A-F]{16,}$")

KNOWN_BP_EVENTS = {
    "BeginPlay": "BeginPlay",
    "ReceiveBeginPlay": "BeginPlay",
    "Tick": "Tick",
    "ReceiveTick": "Tick",
    "ActorBeginOverlap": "ActorBeginOverlap",
    "ReceiveActorBeginOverlap": "ActorBeginOverlap",
    "ActorEndOverlap": "ActorEndOverlap",
    "ReceiveActorEndOverlap": "ActorEndOverlap",
    "Destroyed": "Destroyed",
    "ReceiveDestroyed": "Destroyed",
}

KNOWN_BP_FUNCTIONS = {
    "PrintString",
    "DestroyActor",
    "SpawnActor",
    "SetActorLocation",
    "SetActorRotation",
    "SetWorldLocation",
    "SetWorldRotation",
    "SetVisibility",
    "SetTimer",
    "OpenLevel",
    "Delay",
    "AddActorWorldOffset",
    "AddActorLocalOffset",
    "AttachToComponent",
    "DetachFromActor",
    "CreateWidget",
    "AddToViewport",
    "RemoveFromParent",
    "LineTraceSingle",
    "SphereTraceSingle",
}

GENERIC_BP_TOKENS = {
    "Actor",
    "Blueprint",
    "BlueprintGeneratedClass",
    "Class",
    "Construction",
    "Default",
    "EdGraph",
    "Event",
    "EventGraph",
    "Exec",
    "Function",
    "Graph",
    "MetaData",
    "Name",
    "Node",
    "Object",
    "Package",
    "ParentClass",
    "Target",
    "UberGraphFrame",
    "UserConstructionScript",
}

GENERIC_BP_PREFIXES = (
    "Blueprint",
    "Category",
    "Default",
    "ENode",
    "Graph",
    "K2Node",
    "Node",
)

GENERIC_BP_EXACT = {
    "ActorLabel",
    "ActorMetaData",
    "ActorMetaDataClass",
    "AdvancedPinDisplay",
    "AllNodes",
    "ClassFlags",
    "Collision",
    "Comment",
    "Guid",
    "InternalVariableName",
    "LastEditedDocuments",
    "MemberName",
    "MemberParent",
    "MemberReference",
    "NameProperty",
    "Nodes",
    "NumReplicatedProperties",
    "ObjectProperty",
    "RootNodes",
    "Schema",
}

FUNCTION_PREFIXES = (
    "Add",
    "Attach",
    "Break",
    "Cast",
    "Close",
    "Create",
    "Delay",
    "Destroy",
    "Detach",
    "Disable",
    "Enable",
    "Get",
    "LineTrace",
    "Load",
    "Make",
    "Open",
    "Play",
    "Print",
    "Remove",
    "Save",
    "Set",
    "Spawn",
    "SphereTrace",
    "Stop",
)


@dataclass
class PackageSummary:
    tag: int | None = None
    legacy_file_version: int | None = None
    legacy_ue3_version: int | None = None
    file_version_ue4: int | None = None
    file_version_licensee_ue4: int | None = None
    custom_versions_count: int | None = None
    total_header_size: int | None = None
    folder_name: str | None = None
    package_flags: int | None = None
    name_count: int | None = None
    name_offset: int | None = None
    export_count: int | None = None
    export_offset: int | None = None
    import_count: int | None = None
    import_offset: int | None = None
    depends_offset: int | None = None
    soft_package_references_count: int | None = None
    soft_package_references_offset: int | None = None
    searchable_names_offset: int | None = None
    thumbnail_table_offset: int | None = None
    asset_registry_data_offset: int | None = None
    bulk_data_start_offset: int | None = None
    preload_dependency_count: int | None = None
    preload_dependency_offset: int | None = None
    parse_error: str | None = None


@dataclass
class AssetSnapshot:
    path: Path
    size: int
    sha256: str
    summary: PackageSummary = field(default_factory=PackageSummary)
    name_map: list[str] = field(default_factory=list)
    object_paths: list[str] = field(default_factory=list)
    tokens: list[str] = field(default_factory=list)
    blueprint_kind: str | None = None
    blueprint_events: list[str] = field(default_factory=list)
    blueprint_functions: list[str] = field(default_factory=list)
    blueprint_node_types: list[str] = field(default_factory=list)
    blueprint_flows: list[str] = field(default_factory=list)
    blueprint_warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def classify_object_paths(paths: list[str]) -> tuple[list[str], list[str], list[str]]:
    asset_refs = stable_unique(p for p in paths if p.startswith("/Game/") or p.startswith("/Engine/"))
    script_refs = stable_unique(p for p in paths if p.startswith("/Script/"))
    class_refs = stable_unique(
        p for p in paths if "Class'" in p or "BlueprintGeneratedClass'" in p or p.endswith(".h")
    )
    return asset_refs, script_refs, class_refs


class Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def remaining(self) -> int:
        return len(self.data) - self.pos

    def seek(self, pos: int) -> None:
        if pos < 0 or pos > len(self.data):
            raise ValueError(f"seek out of range: {pos}")
        self.pos = pos

    def read(self, size: int) -> bytes:
        if self.pos + size > len(self.data):
            raise EOFError("unexpected EOF")
        chunk = self.data[self.pos : self.pos + size]
        self.pos += size
        return chunk

    def i32(self) -> int:
        return struct.unpack("<i", self.read(4))[0]

    def u32(self) -> int:
        return struct.unpack("<I", self.read(4))[0]

    def i64(self) -> int:
        return struct.unpack("<q", self.read(8))[0]

    def skip(self, size: int) -> None:
        self.seek(self.pos + size)

    def fstring(self) -> str:
        length = self.i32()
        if length == 0:
            return ""
        if length > 0:
            raw = self.read(length)
            return raw[:-1].decode("utf-8", errors="replace")
        wchar_count = -length
        raw = self.read(wchar_count * 2)
        return raw[:-2].decode("utf-16-le", errors="replace")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def read_file_bytes(path: Path) -> bytes:
    with path.open("rb") as f:
        return f.read()


def parse_package_summary(data: bytes) -> PackageSummary:
    summary = PackageSummary()
    reader = Reader(data)
    try:
        summary.tag = reader.u32()
        if summary.tag != PACKAGE_TAG:
            summary.parse_error = f"unexpected package tag 0x{summary.tag:08X}"
            return summary

        summary.legacy_file_version = reader.i32()
        summary.legacy_ue3_version = reader.i32()
        summary.file_version_ue4 = reader.i32()
        summary.file_version_licensee_ue4 = reader.i32()

        custom_versions_count = reader.i32()
        summary.custom_versions_count = custom_versions_count
        if custom_versions_count < 0 or custom_versions_count > 10000:
            raise ValueError(f"invalid custom version count: {custom_versions_count}")
        reader.skip(custom_versions_count * 20)

        summary.total_header_size = reader.i32()
        summary.folder_name = reader.fstring()
        summary.package_flags = reader.u32()
        summary.name_count = reader.i32()
        summary.name_offset = reader.i32()
        _gatherable_text_data_count = reader.i32()
        _gatherable_text_data_offset = reader.i32()
        summary.export_count = reader.i32()
        summary.export_offset = reader.i32()
        summary.import_count = reader.i32()
        summary.import_offset = reader.i32()
        summary.depends_offset = reader.i32()
        summary.soft_package_references_count = reader.i32()
        summary.soft_package_references_offset = reader.i32()
        summary.searchable_names_offset = reader.i32()
        summary.thumbnail_table_offset = reader.i32()
        reader.skip(16)  # package guid

        generation_count = reader.i32()
        if generation_count < 0 or generation_count > 100000:
            raise ValueError(f"invalid generation count: {generation_count}")
        reader.skip(generation_count * 8)

        reader.skip(2 * 2 + 4 + 4 + 4 + 2 * 2 + 4 + 4)  # saved by version
        reader.skip(2 * 2 + 4 + 4 + 4 + 2 * 2 + 4 + 4)  # compatible version

        _compression_flags = reader.u32()
        compressed_chunk_count = reader.i32()
        if compressed_chunk_count < 0 or compressed_chunk_count > 100000:
            raise ValueError(f"invalid compressed chunk count: {compressed_chunk_count}")
        reader.skip(compressed_chunk_count * 16)

        _package_source = reader.u32()
        additional_packages_to_cook_count = reader.i32()
        if additional_packages_to_cook_count < 0 or additional_packages_to_cook_count > 100000:
            raise ValueError(
                f"invalid additional packages count: {additional_packages_to_cook_count}"
            )
        for _ in range(additional_packages_to_cook_count):
            reader.fstring()

        summary.asset_registry_data_offset = reader.i32()
        summary.bulk_data_start_offset = reader.i64()
        _world_tile_info_data_offset = reader.i32()

        chunk_id_count = reader.i32()
        if chunk_id_count < 0 or chunk_id_count > 100000:
            raise ValueError(f"invalid chunk id count: {chunk_id_count}")
        reader.skip(chunk_id_count * 4)

        if reader.remaining() >= 8:
            summary.preload_dependency_count = reader.i32()
            summary.preload_dependency_offset = reader.i32()
    except Exception as exc:
        summary.parse_error = str(exc)
    sanitize_summary(summary, len(data))
    return summary


def sanitize_summary(summary: PackageSummary, file_size: int) -> None:
    def sane_count(value: int | None, max_count: int = 500000) -> int | None:
        if value is None:
            return None
        if value < 0 or value > max_count:
            return None
        return value

    def sane_offset(value: int | None) -> int | None:
        if value is None:
            return None
        if value < 0 or value > file_size:
            return None
        return value

    summary.name_count = sane_count(summary.name_count)
    summary.name_offset = sane_offset(summary.name_offset)
    summary.export_count = sane_count(summary.export_count)
    summary.export_offset = sane_offset(summary.export_offset)
    summary.import_count = sane_count(summary.import_count)
    summary.import_offset = sane_offset(summary.import_offset)
    summary.depends_offset = sane_offset(summary.depends_offset)
    summary.soft_package_references_count = sane_count(summary.soft_package_references_count)
    summary.soft_package_references_offset = sane_offset(summary.soft_package_references_offset)
    summary.searchable_names_offset = sane_offset(summary.searchable_names_offset)
    summary.thumbnail_table_offset = sane_offset(summary.thumbnail_table_offset)
    summary.asset_registry_data_offset = sane_offset(summary.asset_registry_data_offset)
    if summary.bulk_data_start_offset is not None and (
        summary.bulk_data_start_offset < 0 or summary.bulk_data_start_offset > max(file_size, 1) * 64
    ):
        summary.bulk_data_start_offset = None
    summary.preload_dependency_count = sane_count(summary.preload_dependency_count)
    summary.preload_dependency_offset = sane_offset(summary.preload_dependency_offset)


def _try_read_name_at(data: bytes, pos: int) -> tuple[str | None, int]:
    if pos + 4 > len(data):
        return None, pos

    length = struct.unpack_from("<i", data, pos)[0]
    pos += 4
    if length == 0:
        return "", pos

    if length > 0:
        byte_len = length
        if byte_len <= 0 or byte_len > 1024 or pos + byte_len > len(data):
            return None, pos
        raw = data[pos : pos + byte_len]
        pos += byte_len
        if raw[-1:] != b"\x00":
            return None, pos
        try:
            text = raw[:-1].decode("utf-8")
        except UnicodeDecodeError:
            return None, pos
    else:
        wchar_len = -length
        byte_len = wchar_len * 2
        if wchar_len <= 0 or wchar_len > 1024 or pos + byte_len > len(data):
            return None, pos
        raw = data[pos : pos + byte_len]
        pos += byte_len
        if raw[-2:] != b"\x00\x00":
            return None, pos
        try:
            text = raw[:-2].decode("utf-16-le")
        except UnicodeDecodeError:
            return None, pos

    # Many UE versions serialize two uint16 hashes after the string.
    if pos + 4 <= len(data):
        pos += 4

    if not _is_reasonable_name(text):
        return None, pos
    return text, pos


def _is_reasonable_name(text: str) -> bool:
    if not text or len(text) > 512:
        return False
    printable = sum(1 for ch in text if ch.isprintable())
    if printable != len(text):
        return False
    return True


def extract_name_map(data: bytes, summary: PackageSummary) -> tuple[list[str], list[str]]:
    notes: list[str] = []
    if summary.name_count is None or summary.name_offset is None:
        return [], ["name map unavailable"]
    if summary.name_count < 0 or summary.name_count > 500000:
        return [], [f"invalid name count: {summary.name_count}"]
    if summary.name_offset < 0 or summary.name_offset >= len(data):
        return [], [f"invalid name offset: {summary.name_offset}"]

    pos = summary.name_offset
    limit = min(len(data), pos + MAX_NAME_SCAN_BYTES)
    names: list[str] = []

    while len(names) < summary.name_count and pos < limit:
        name, next_pos = _try_read_name_at(data, pos)
        if name is None:
            notes.append(f"name map parse stopped at entry {len(names)}")
            break
        names.append(name)
        pos = next_pos

    if len(names) != summary.name_count:
        notes.append(f"parsed {len(names)}/{summary.name_count} names")
    return names, notes


def extract_printable_strings(data: bytes, min_len: int = 4) -> list[str]:
    results: list[str] = []
    ascii_buf: list[int] = []
    i = 0
    while i < len(data):
        b = data[i]
        if 32 <= b <= 126:
            ascii_buf.append(b)
            i += 1
            continue
        if len(ascii_buf) >= min_len:
            results.append(bytes(ascii_buf).decode("ascii", errors="ignore"))
        ascii_buf = []

        if i + 1 < len(data):
            chars: list[int] = []
            j = i
            while j + 1 < len(data):
                lo = data[j]
                hi = data[j + 1]
                if hi == 0 and 32 <= lo <= 126:
                    chars.append(lo)
                    j += 2
                else:
                    break
            if len(chars) >= min_len:
                results.append(bytes(chars).decode("ascii", errors="ignore"))
                i = j
                continue
        i += 1

    if len(ascii_buf) >= min_len:
        results.append(bytes(ascii_buf).decode("ascii", errors="ignore"))
    return results


def stable_unique(items: Iterable[str], limit: int | None = None) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
        if limit is not None and len(out) >= limit:
            break
    return out


def build_snapshot(path: Path) -> AssetSnapshot:
    data = read_file_bytes(path)
    summary = parse_package_summary(data)
    name_map, name_notes = extract_name_map(data, summary)
    all_strings = extract_printable_strings(data)
    object_paths = stable_unique(
        s for s in all_strings if UNREAL_PATH_RE.search(s) and len(s) <= 256
    )

    token_counts = Counter()
    for s in all_strings:
        if len(s) > 256:
            continue
        for token in TOKEN_RE.findall(s):
            if token in object_paths:
                continue
            if token.startswith("http"):
                continue
            token_counts[token] += 1

    common_noise_prefixes = ("None", "ByteProperty", "IntProperty", "BoolProperty")
    tokens = [
        token
        for token, _count in token_counts.most_common(200)
        if not token.startswith(common_noise_prefixes)
    ]

    notes = list(name_notes)
    if summary.parse_error:
        notes.append(f"summary parse issue: {summary.parse_error}")

    (
        blueprint_kind,
        blueprint_events,
        blueprint_functions,
        blueprint_node_types,
        blueprint_flows,
        blueprint_warnings,
    ) = analyze_blueprint(all_strings, object_paths, tokens)

    return AssetSnapshot(
        path=path,
        size=len(data),
        sha256=sha256_file(path),
        summary=summary,
        name_map=name_map,
        object_paths=object_paths,
        tokens=tokens,
        blueprint_kind=blueprint_kind,
        blueprint_events=blueprint_events,
        blueprint_functions=blueprint_functions,
        blueprint_node_types=blueprint_node_types,
        blueprint_flows=blueprint_flows,
        blueprint_warnings=blueprint_warnings,
        notes=notes,
    )


def analyze_blueprint_call_hints(all_strings: list[str]) -> tuple[list[str], list[str]]:
    known_hits = stable_unique(s for s in all_strings if s in KNOWN_BP_FUNCTIONS)

    heuristic_hits: list[str] = []
    call_node_indexes = [i for i, s in enumerate(all_strings) if s == "K2Node_CallFunction"]
    for index in call_node_indexes:
        start = max(0, index - 24)
        end = min(len(all_strings), index + 80)
        window = all_strings[start:end]
        for token in window:
            if token in KNOWN_BP_FUNCTIONS:
                heuristic_hits.append(token)
                continue
            if token in GENERIC_BP_EXACT:
                continue
            if token in GENERIC_BP_TOKENS:
                continue
            if token.startswith(GENERIC_BP_PREFIXES):
                continue
            if token.startswith("ENode"):
                continue
            if token.startswith("ExecuteUbergraph_"):
                continue
            if token.startswith("K2Node_"):
                continue
            if "." in token or "/" in token or "::" in token:
                continue
            if HEX_RE.match(token):
                continue
            if not PASCAL_RE.match(token):
                continue
            if len(token) < 5 or len(token) > 40:
                continue
            if token.endswith("Property") or token.endswith("Class") or token.endswith("Graph"):
                continue
            if token.startswith("BP_"):
                continue
            if token in KNOWN_BP_EVENTS:
                continue
            if not token.startswith(FUNCTION_PREFIXES):
                continue
            heuristic_hits.append(token)

    return known_hits, stable_unique(heuristic_hits)


def analyze_blueprint(
    all_strings: list[str], object_paths: list[str], tokens: list[str]
) -> tuple[str | None, list[str], list[str], list[str], list[str], list[str]]:
    string_set = set(all_strings)
    token_set = set(tokens)
    combined = string_set | token_set

    if "/Script/BlueprintGraph" not in object_paths and "EventGraph" not in combined:
        return None, [], [], [], [], []

    node_types = sorted(
        stable_unique(
            token for token in combined if token.startswith("K2Node_") or token.endswith("_Node")
        )
    )
    events = sorted(
        stable_unique(KNOWN_BP_EVENTS[token] for token in combined if token in KNOWN_BP_EVENTS)
    )

    known_functions, heuristic_functions = analyze_blueprint_call_hints(all_strings)
    functions = list(known_functions)
    if not functions:
        functions = heuristic_functions[:5]

    flows: list[str] = []
    if events and functions:
        capped_functions = functions[:3]
        if len(events) == 1:
            flows.extend(f"{events[0]} -> {fn}" for fn in capped_functions)
        else:
            for event in events[:3]:
                for fn in capped_functions[:2]:
                    flows.append(f"{event} -> {fn}")
    elif events:
        flows.extend(f"{event} -> (no callable node identified)" for event in events[:3])

    warnings: list[str] = []
    if "This node is disabled and will not be called." in string_set:
        warnings.append("contains disabled Blueprint nodes")
    if not known_functions and "K2Node_CallFunction" in node_types:
        warnings.append("call-function nodes detected, but callable target could not be resolved")

    return "Blueprint", events, functions[:20], node_types[:20], flows[:10], warnings


def print_summary(snapshot: AssetSnapshot, verbose: bool = False) -> None:
    s = snapshot.summary
    asset_refs, script_refs, class_refs = classify_object_paths(snapshot.object_paths)
    print(f"file: {snapshot.path}")
    print(f"size: {snapshot.size}")
    print(f"sha256: {snapshot.sha256}")
    if s.tag is not None:
        print(f"package_tag: 0x{s.tag:08X}")
    for key in (
        "legacy_file_version",
        "legacy_ue3_version",
        "file_version_ue4",
        "file_version_licensee_ue4",
        "custom_versions_count",
        "total_header_size",
        "package_flags",
        "name_count",
        "name_offset",
        "export_count",
        "export_offset",
        "import_count",
        "import_offset",
        "depends_offset",
        "soft_package_references_count",
        "soft_package_references_offset",
        "searchable_names_offset",
        "thumbnail_table_offset",
        "asset_registry_data_offset",
        "bulk_data_start_offset",
        "preload_dependency_count",
        "preload_dependency_offset",
    ):
        value = getattr(s, key)
        if value is not None:
            print(f"{key}: {value}")
    if s.folder_name is not None:
        print(f"folder_name: {s.folder_name!r}")
    if asset_refs:
        print("asset_references:")
        for item in asset_refs[:MAX_OUTPUT_ITEMS]:
            print(f"  {item}")
        if len(asset_refs) > MAX_OUTPUT_ITEMS:
            print(f"  ... {len(asset_refs) - MAX_OUTPUT_ITEMS} more")
    if class_refs:
        print("class_references:")
        for item in class_refs[:MAX_OUTPUT_ITEMS]:
            print(f"  {item}")
        if len(class_refs) > MAX_OUTPUT_ITEMS:
            print(f"  ... {len(class_refs) - MAX_OUTPUT_ITEMS} more")
    if verbose and script_refs:
        print("script_references:")
        for item in script_refs[:MAX_OUTPUT_ITEMS]:
            print(f"  {item}")
        if len(script_refs) > MAX_OUTPUT_ITEMS:
            print(f"  ... {len(script_refs) - MAX_OUTPUT_ITEMS} more")
    if snapshot.notes:
        for note in snapshot.notes:
            print(f"note: {note}")
    if verbose and snapshot.name_map:
        print("name_map:")
        for name in snapshot.name_map[:MAX_OUTPUT_ITEMS]:
            print(f"  {name}")
        if len(snapshot.name_map) > MAX_OUTPUT_ITEMS:
            print(f"  ... {len(snapshot.name_map) - MAX_OUTPUT_ITEMS} more")
    if verbose and snapshot.object_paths:
        print("object_paths:")
        for item in snapshot.object_paths[:MAX_OUTPUT_ITEMS]:
            print(f"  {item}")
        if len(snapshot.object_paths) > MAX_OUTPUT_ITEMS:
            print(f"  ... {len(snapshot.object_paths) - MAX_OUTPUT_ITEMS} more")
    if snapshot.blueprint_kind:
        print("blueprint:")
        print(f"  kind: {snapshot.blueprint_kind}")
        if snapshot.blueprint_events:
            print("  events:")
            for item in snapshot.blueprint_events:
                print(f"    {item}")
        if snapshot.blueprint_functions:
            print("  callable_hints:")
            for item in snapshot.blueprint_functions[:20]:
                print(f"    {item}")
        if snapshot.blueprint_node_types:
            print("  node_types:")
            for item in snapshot.blueprint_node_types[:20]:
                print(f"    {item}")
        if snapshot.blueprint_flows:
            print("  heuristic_flows:")
            for item in snapshot.blueprint_flows:
                print(f"    {item}")
        if snapshot.blueprint_warnings:
            print("  warnings:")
            for item in snapshot.blueprint_warnings:
                print(f"    {item}")
    if verbose and snapshot.tokens:
        print("tokens:")
        for item in snapshot.tokens[:MAX_OUTPUT_ITEMS]:
            print(f"  {item}")
        if len(snapshot.tokens) > MAX_OUTPUT_ITEMS:
            print(
                f"  ... {len(snapshot.tokens) - MAX_OUTPUT_ITEMS} more"
                f" (showing {MAX_OUTPUT_ITEMS}/{len(snapshot.tokens)})"
            )


def diff_scalars(old: AssetSnapshot, new: AssetSnapshot) -> list[str]:
    lines: list[str] = []
    if old.size != new.size:
        lines.append(f"file size: {old.size} -> {new.size}")
    if old.sha256 != new.sha256:
        lines.append(f"sha256: {old.sha256[:12]} -> {new.sha256[:12]}")

    keys = (
        "tag",
        "legacy_file_version",
        "legacy_ue3_version",
        "file_version_ue4",
        "file_version_licensee_ue4",
        "custom_versions_count",
        "total_header_size",
        "package_flags",
        "name_count",
        "name_offset",
        "export_count",
        "export_offset",
        "import_count",
        "import_offset",
        "depends_offset",
        "soft_package_references_count",
        "soft_package_references_offset",
        "searchable_names_offset",
        "thumbnail_table_offset",
        "asset_registry_data_offset",
        "bulk_data_start_offset",
        "preload_dependency_count",
        "preload_dependency_offset",
        "folder_name",
    )
    for key in keys:
        before = getattr(old.summary, key)
        after = getattr(new.summary, key)
        if before != after:
            lines.append(f"{key}: {before!r} -> {after!r}")
    return lines


def diff_lists(label: str, old_items: list[str], new_items: list[str], limit: int = 25) -> list[str]:
    old_set = set(old_items)
    new_set = set(new_items)
    added = sorted(new_set - old_set)
    removed = sorted(old_set - new_set)
    lines: list[str] = []
    if added:
        lines.append(f"{label} added ({len(added)}):")
        for item in added[:limit]:
            lines.append(f"  + {item}")
        if len(added) > limit:
            lines.append(f"  + ... {len(added) - limit} more")
    if removed:
        lines.append(f"{label} removed ({len(removed)}):")
        for item in removed[:limit]:
            lines.append(f"  - {item}")
        if len(removed) > limit:
            lines.append(f"  - ... {len(removed) - limit} more")
    return lines


def print_diff(old: AssetSnapshot, new: AssetSnapshot) -> int:
    lines: list[str] = []
    lines.append(f"old: {old.path}")
    lines.append(f"new: {new.path}")
    old_asset_refs, old_script_refs, old_class_refs = classify_object_paths(old.object_paths)
    new_asset_refs, new_script_refs, new_class_refs = classify_object_paths(new.object_paths)
    lines.extend(diff_scalars(old, new))
    lines.extend(diff_lists("asset references", old_asset_refs, new_asset_refs))
    lines.extend(diff_lists("class references", old_class_refs, new_class_refs))
    lines.extend(diff_lists("blueprint events", old.blueprint_events, new.blueprint_events))
    lines.extend(diff_lists("blueprint callable hints", old.blueprint_functions, new.blueprint_functions))
    lines.extend(diff_lists("blueprint node types", old.blueprint_node_types, new.blueprint_node_types))
    lines.extend(diff_lists("blueprint heuristic flows", old.blueprint_flows, new.blueprint_flows))
    lines.extend(diff_lists("blueprint warnings", old.blueprint_warnings, new.blueprint_warnings))

    old_notes = [n for n in old.notes if n]
    new_notes = [n for n in new.notes if n]
    if old_notes or new_notes:
        lines.append("notes:")
        for note in old_notes:
            lines.append(f"  old: {note}")
        for note in new_notes:
            lines.append(f"  new: {note}")

    if len(lines) == 2:
        lines.append("no summarized differences detected")
        result = 0
    else:
        result = 1

    print("\n".join(lines))
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only summary/diff helper for Unreal .uasset files."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    summary_parser = subparsers.add_parser("summary", help="emit a text summary for one asset")
    summary_parser.add_argument("file", type=Path)
    summary_parser.add_argument(
        "--verbose",
        action="store_true",
        help="include low-level extracted lists such as name_map, object_paths, and tokens",
    )

    diff_parser = subparsers.add_parser("diff", help="compare two assets")
    diff_parser.add_argument("old_file", type=Path)
    diff_parser.add_argument("new_file", type=Path)

    return parser


def main(argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "summary":
        snapshot = build_snapshot(args.file)
        print_summary(snapshot, verbose=args.verbose)
        return 0

    if args.command == "diff":
        old_snapshot = build_snapshot(args.old_file)
        new_snapshot = build_snapshot(args.new_file)
        return print_diff(old_snapshot, new_snapshot)

    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
