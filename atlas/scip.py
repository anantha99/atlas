"""Zero-dependency SCIP (Source Code Intelligence Protocol) protobuf ingestion.

Parses compiler-accurate ``.scip`` indexes produced by ``scip-python``,
``scip-typescript``, ``scip-java``, ``scip-go``, ``scip-rust``, etc., and
stores exact cross-file definition/reference/implementation edges in SQLite
with ``source='scip'``. Tree-sitter remains the universal zero-setup fallback.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from .store import Edge, Store

# SCIP SymbolRole bitmask (from scip.proto)
ROLE_DEFINITION = 0x1
ROLE_IMPORT = 0x2
ROLE_WRITE_ACCESS = 0x4
ROLE_READ_ACCESS = 0x8


# --- Minimal protobuf wire-format decoder / encoder ---------------------------

def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise ValueError("Invalid protobuf varint (too long)")
    raise ValueError("Truncated protobuf varint")


def _iter_fields(buf: bytes) -> Iterator[tuple[int, int, bytes | int]]:
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x7
        if wire_type == 0:  # varint
            val, pos = _read_varint(buf, pos)
            yield field_num, wire_type, val
        elif wire_type == 1:  # 64-bit
            if pos + 8 > n:
                raise ValueError("Truncated 64-bit protobuf field")
            yield field_num, wire_type, buf[pos:pos + 8]
            pos += 8
        elif wire_type == 2:  # length-delimited
            length, pos = _read_varint(buf, pos)
            if pos + length > n:
                raise ValueError("Truncated length-delimited protobuf field")
            yield field_num, wire_type, buf[pos:pos + length]
            pos += length
        elif wire_type == 5:  # 32-bit
            if pos + 4 > n:
                raise ValueError("Truncated 32-bit protobuf field")
            yield field_num, wire_type, buf[pos:pos + 4]
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type: {wire_type}")


def _decode_packed_varints(buf: bytes) -> list[int]:
    out: list[int] = []
    pos = 0
    n = len(buf)
    while pos < n:
        v, pos = _read_varint(buf, pos)
        out.append(v)
    return out


def _encode_varint(v: int) -> bytes:
    if v < 0:
        v &= (1 << 64) - 1
    parts = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            parts.append(b | 0x80)
        else:
            parts.append(b)
            break
    return bytes(parts)


def _encode_field_varint(field_num: int, v: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(v)


def _encode_field_bytes(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def _encode_field_str(field_num: int, text: str) -> bytes:
    return _encode_field_bytes(field_num, text.encode("utf-8"))


# --- SCIP data structures -----------------------------------------------------

@dataclass
class ScipOccurrence:
    line: int  # 1-based start line
    symbol: str
    roles: int = 0


@dataclass
class ScipRelationship:
    symbol: str
    is_reference: bool = False
    is_implementation: bool = False
    is_type_definition: bool = False
    is_definition: bool = False


@dataclass
class ScipSymbolInfo:
    symbol: str
    display_name: str = ""
    relationships: list[ScipRelationship] = field(default_factory=list)


@dataclass
class ScipDocument:
    relative_path: str
    language: str = ""
    occurrences: list[ScipOccurrence] = field(default_factory=list)
    symbols: list[ScipSymbolInfo] = field(default_factory=list)


@dataclass
class ScipIndex:
    tool_name: str = ""
    tool_version: str = ""
    documents: list[ScipDocument] = field(default_factory=list)


def _parse_typed_range_line(buf: bytes) -> int:
    """Decode start line (0-based) from SingleLineRange (field 1=line) or MultiLineRange (field 1=start_line)."""
    line = 0
    for fnum, wtype, val in _iter_fields(buf):
        if fnum == 1 and wtype == 0 and isinstance(val, int):
            line = val
    return line


def _parse_occurrence(buf: bytes) -> ScipOccurrence | None:
    rng: list[int] = []
    typed_line: int | None = None
    symbol = ""
    roles = 0
    for fnum, wtype, val in _iter_fields(buf):
        if fnum == 1:
            if wtype == 2 and isinstance(val, bytes):
                rng.extend(_decode_packed_varints(val))
            elif wtype == 0 and isinstance(val, int):
                rng.append(val)
        elif fnum in (8, 9) and wtype == 2 and isinstance(val, bytes):
            typed_line = _parse_typed_range_line(val)
        elif fnum == 2 and wtype == 2 and isinstance(val, bytes):
            symbol = val.decode("utf-8", "replace")
        elif fnum == 3 and wtype == 0 and isinstance(val, int):
            roles = val
    if not symbol:
        return None
    if typed_line is not None:
        return ScipOccurrence(line=typed_line + 1, symbol=symbol, roles=roles)
    if not rng:
        return None
    # Legacy SCIP ranges are 0-based: [start_line, start_char, end_char] or [sl, sc, el, ec]
    return ScipOccurrence(line=rng[0] + 1, symbol=symbol, roles=roles)


def _parse_relationship(buf: bytes) -> ScipRelationship | None:
    sym = ""
    is_ref = is_impl = is_typedef = is_def = False
    for fnum, wtype, val in _iter_fields(buf):
        if fnum == 1 and wtype == 2 and isinstance(val, bytes):
            sym = val.decode("utf-8", "replace")
        elif fnum == 2 and wtype == 0 and isinstance(val, int):
            is_ref = bool(val)
        elif fnum == 3 and wtype == 0 and isinstance(val, int):
            is_impl = bool(val)
        elif fnum == 4 and wtype == 0 and isinstance(val, int):
            is_typedef = bool(val)
        elif fnum == 5 and wtype == 0 and isinstance(val, int):
            is_def = bool(val)
    if not sym:
        return None
    return ScipRelationship(sym, is_ref, is_impl, is_typedef, is_def)


def _parse_symbol_info(buf: bytes) -> ScipSymbolInfo | None:
    sym = ""
    display = ""
    rels: list[ScipRelationship] = []
    for fnum, wtype, val in _iter_fields(buf):
        if fnum == 1 and wtype == 2 and isinstance(val, bytes):
            sym = val.decode("utf-8", "replace")
        elif fnum == 4 and wtype == 2 and isinstance(val, bytes):
            rel = _parse_relationship(val)
            if rel is not None:
                rels.append(rel)
        elif fnum == 6 and wtype == 2 and isinstance(val, bytes):
            display = val.decode("utf-8", "replace")
    if not sym:
        return None
    return ScipSymbolInfo(sym, display, rels)


def _parse_document(buf: bytes) -> ScipDocument | None:
    rel_path = ""
    lang = ""
    occs: list[ScipOccurrence] = []
    syms: list[ScipSymbolInfo] = []
    for fnum, wtype, val in _iter_fields(buf):
        if fnum == 1 and wtype == 2 and isinstance(val, bytes):
            rel_path = val.decode("utf-8", "replace").lstrip("./")
        elif fnum == 2 and wtype == 2 and isinstance(val, bytes):
            occ = _parse_occurrence(val)
            if occ is not None:
                occs.append(occ)
        elif fnum == 3 and wtype == 2 and isinstance(val, bytes):
            si = _parse_symbol_info(val)
            if si is not None:
                syms.append(si)
        elif fnum == 4 and wtype == 2 and isinstance(val, bytes):
            lang = val.decode("utf-8", "replace")
    if not rel_path:
        return None
    return ScipDocument(rel_path, lang, occs, syms)


def _parse_metadata(buf: bytes) -> tuple[str, str]:
    tool_name = ""
    tool_ver = ""
    for fnum, wtype, val in _iter_fields(buf):
        if fnum == 2 and wtype == 2 and isinstance(val, bytes):  # ToolInfo
            for tfnum, twtype, tval in _iter_fields(val):
                if tfnum == 1 and twtype == 2 and isinstance(tval, bytes):
                    tool_name = tval.decode("utf-8", "replace")
                elif tfnum == 2 and twtype == 2 and isinstance(tval, bytes):
                    tool_ver = tval.decode("utf-8", "replace")
    return tool_name, tool_ver


def parse_scip_bytes(data: bytes) -> ScipIndex:
    """Decode a binary SCIP protobuf Index."""
    idx = ScipIndex()
    for fnum, wtype, val in _iter_fields(data):
        if fnum == 1 and wtype == 2 and isinstance(val, bytes):
            idx.tool_name, idx.tool_version = _parse_metadata(val)
        elif fnum == 2 and wtype == 2 and isinstance(val, bytes):
            doc = _parse_document(val)
            if doc is not None:
                idx.documents.append(doc)
    return idx


def encode_scip_index(idx: ScipIndex) -> bytes:
    """Encode a ``ScipIndex`` into binary SCIP protobuf bytes (used for fixtures/tests)."""
    out = bytearray()
    if idx.tool_name or idx.tool_version:
        ti = bytearray()
        if idx.tool_name:
            ti.extend(_encode_field_str(1, idx.tool_name))
        if idx.tool_version:
            ti.extend(_encode_field_str(2, idx.tool_version))
        meta = _encode_field_bytes(2, bytes(ti))
        out.extend(_encode_field_bytes(1, meta))
    for doc in idx.documents:
        dbuf = bytearray()
        dbuf.extend(_encode_field_str(1, doc.relative_path))
        for occ in doc.occurrences:
            obuf = bytearray()
            packed = _encode_varint(max(0, occ.line - 1)) + _encode_varint(0) + _encode_varint(1)
            obuf.extend(_encode_field_bytes(1, packed))
            obuf.extend(_encode_field_str(2, occ.symbol))
            if occ.roles:
                obuf.extend(_encode_field_varint(3, occ.roles))
            dbuf.extend(_encode_field_bytes(2, bytes(obuf)))
        for si in doc.symbols:
            sbuf = bytearray()
            sbuf.extend(_encode_field_str(1, si.symbol))
            for rel in si.relationships:
                rbuf = bytearray()
                rbuf.extend(_encode_field_str(1, rel.symbol))
                if rel.is_reference:
                    rbuf.extend(_encode_field_varint(2, 1))
                if rel.is_implementation:
                    rbuf.extend(_encode_field_varint(3, 1))
                if rel.is_type_definition:
                    rbuf.extend(_encode_field_varint(4, 1))
                if rel.is_definition:
                    rbuf.extend(_encode_field_varint(5, 1))
                sbuf.extend(_encode_field_bytes(4, bytes(rbuf)))
            if si.display_name:
                sbuf.extend(_encode_field_str(6, si.display_name))
            dbuf.extend(_encode_field_bytes(3, bytes(sbuf)))
        if doc.language:
            dbuf.extend(_encode_field_str(4, doc.language))
        out.extend(_encode_field_bytes(2, bytes(dbuf)))
    return bytes(out)


# --- Symbol resolution & ingestion into Store ---------------------------------

_SCIP_DESC_CLEAN = re.compile(r"[\(\)\[\]`]")


def parse_scip_symbol_name(scip_sym: str) -> str:
    """Extract a readable dotted name from a SCIP symbol identifier."""
    if not scip_sym or scip_sym.startswith("local "):
        return ""
    parts = scip_sym.split(" ", 4)
    descriptor = parts[4] if len(parts) >= 5 else scip_sym
    # Descriptor looks like: pkg/mod/Class#method(). or mod/`__init__`().
    descriptor = _SCIP_DESC_CLEAN.sub("", descriptor).rstrip(".#/:!")
    tokens = [t for t in re.split(r"[/#.:]", descriptor) if t]
    if not tokens:
        return ""
    return ".".join(tokens[-2:]) if len(tokens) >= 2 else tokens[-1]


def find_scip_file(repo: Path) -> Path | None:
    """Auto-discover a SCIP index in standard locations if present."""
    for rel in (".atlas/index.scip", "index.scip"):
        cand = repo / rel
        if cand.is_file():
            return cand
    return None


def _enclosing_symbol(file_syms: list[tuple[int, int, str]], line: int) -> str | None:
    best: tuple[int, str] | None = None
    for ls, le, qual in file_syms:
        if ls <= line <= le:
            span = le - ls
            if best is None or span < best[0]:
                best = (span, qual)
    return best[1] if best is not None else None


def _resolve_def_qualname(
    file_syms: list[tuple[int, int, str]],
    line: int,
    scip_sym: str,
    display_name: str = "",
) -> str:
    fallback = display_name or parse_scip_symbol_name(scip_sym)
    short = fallback.split(".")[-1] if fallback else ""
    is_ctor = short in ("<init>", "constructor")

    def _matches(qual: str) -> bool:
        if not short:
            return True
        parts = qual.split(".")
        if parts[-1] == short:
            return True
        if is_ctor and len(parts) >= 2 and parts[-1] == parts[-2]:
            return True
        return False

    # Prefer exact line_start match whose symbol name agrees with the SCIP descriptor
    for ls, _le, qual in file_syms:
        if ls == line and _matches(qual):
            return qual
    # Handle decorated/annotated definitions where tree-sitter line_start is on the decorator
    if short:
        best: tuple[int, str] | None = None
        for ls, le, qual in file_syms:
            if ls <= line <= le and _matches(qual):
                span = le - ls
                if best is None or span < best[0]:
                    best = (span, qual)
        if best is not None:
            return best[1]
    # Do NOT fall back to an unrelated enclosing class/function (e.g. for fields/locals)
    return fallback


def ingest_scip(repo: Path, store: Store, scip_path: Path) -> dict[str, int | str]:
    """Ingest a binary ``.scip`` file into ``store`` as compiler-exact edges.

    Only documents whose ``relative_path`` exists in ``store.files`` are linked.
    Existing tree-sitter edges are preserved as fallback for uncovered symbols.
    """
    scip_path = scip_path.resolve()
    raw = scip_path.read_bytes()
    scip_hash = hashlib.sha256(raw).hexdigest()
    idx = parse_scip_bytes(raw)

    current_hashes = store.file_hashes()
    prev_hash = store.get_meta("scip_hash") or ""
    prev_file_hashes: dict[str, str] = {}
    if prev_hash == scip_hash:
        try:
            loaded = json.loads(store.get_meta("scip_file_hashes") or "{}")
            if isinstance(loaded, dict):
                prev_file_hashes = {str(k): str(v) for k, v in loaded.items()}
        except ValueError:
            prev_file_hashes = {}

    if prev_hash == scip_hash and prev_file_hashes:
        # Same SCIP artifact as last ingest: skip any file deleted or modified since then.
        indexed_files = {
            fpath
            for fpath, fhash in current_hashes.items()
            if prev_file_hashes.get(fpath) == fhash and (repo / fpath).is_file()
        }
    else:
        # Newly generated or restored SCIP artifact: trust it for existing checkout files regardless of mtime.
        indexed_files = {fpath for fpath in current_hashes.keys() if (repo / fpath).is_file()}
    syms_by_file: dict[str, list[tuple[int, int, str]]] = {}
    for fpath in indexed_files:
        rows = store.file_symbols(fpath)
        syms_by_file[fpath] = [(r["line_start"], r["line_end"], r["qualname"]) for r in rows]

    display_names: dict[str, str] = {}
    for doc in idx.documents:
        for si in doc.symbols:
            if si.display_name:
                display_names[si.symbol] = si.display_name

    # Pass 1: map every non-local SCIP symbol -> (def_file, def_line, qualname)
    defs: dict[str, tuple[str, int, str]] = {}
    for doc in idx.documents:
        rel = doc.relative_path
        if rel not in indexed_files:
            continue
        fsyms = syms_by_file.get(rel, [])
        for occ in doc.occurrences:
            if occ.symbol.startswith("local "):
                continue
            if occ.roles & ROLE_DEFINITION:
                qual = _resolve_def_qualname(
                    fsyms, occ.line, occ.symbol, display_names.get(occ.symbol, "")
                )
                if qual and occ.symbol not in defs:
                    defs[occ.symbol] = (rel, occ.line, qual)

    # Pass 2: emit exact edges for references, imports, and implementations
    edges_by_file: dict[str, list[Edge]] = {}
    seen: set[tuple[str, str | None, str, str, int, str]] = set()

    for doc in idx.documents:
        rel = doc.relative_path
        if rel not in indexed_files:
            continue
        fsyms = syms_by_file.get(rel, [])
        doc_edges = edges_by_file.setdefault(rel, [])

        for occ in doc.occurrences:
            if occ.symbol.startswith("local ") or (occ.roles & ROLE_DEFINITION):
                continue
            target = defs.get(occ.symbol)
            if target is None:
                continue
            dst_file, dst_line, dst_qual = target
            if dst_file == rel and dst_line == occ.line:
                continue
            src_sym = _enclosing_symbol(fsyms, occ.line)
            kind = "import" if (occ.roles & ROLE_IMPORT) else "ref"
            dst_short = dst_qual.split(".")[-1]
            key = (rel, src_sym, dst_file, dst_qual, occ.line, kind)
            if key in seen:
                continue
            seen.add(key)
            doc_edges.append(
                Edge(
                    src_symbol=src_sym,
                    dst=dst_short,
                    kind=kind,
                    line=occ.line,
                    source="scip",
                    dst_file=dst_file,
                    dst_symbol=dst_qual,
                )
            )

        for si in doc.symbols:
            src_def = defs.get(si.symbol)
            if src_def is None or src_def[0] != rel:
                continue
            _, src_line, src_qual = src_def
            for r in si.relationships:
                if not r.is_implementation:
                    continue
                target = defs.get(r.symbol)
                if target is None:
                    continue
                dst_file, _, dst_qual = target
                dst_short = dst_qual.split(".")[-1]
                key = (rel, src_qual, dst_file, dst_qual, src_line, "extends")
                if key in seen:
                    continue
                seen.add(key)
                doc_edges.append(
                    Edge(
                        src_symbol=src_qual,
                        dst=dst_short,
                        kind="extends",
                        line=src_line,
                        source="scip",
                        dst_file=dst_file,
                        dst_symbol=dst_qual,
                    )
                )

    edge_count = store.replace_scip_edges(edges_by_file)
    tool_str = f"{idx.tool_name} {idx.tool_version}".strip()
    store.set_meta("scip_path", str(scip_path))
    if prev_hash != scip_hash or not prev_file_hashes:
        store.set_meta("scip_hash", scip_hash)
        store.set_meta("scip_file_hashes", json.dumps(current_hashes, sort_keys=True))
    if tool_str:
        store.set_meta("scip_tool", tool_str)
    return {
        "documents": len(idx.documents),
        "definitions": len(defs),
        "edges": edge_count,
        "tool": tool_str,
    }
