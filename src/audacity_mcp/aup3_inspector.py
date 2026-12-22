#!/usr/bin/env python3
"""
Read-only SQLite 3 inspector for Audacity 3.x .aup3 project databases.
Enforces PRAGMA query_only = ON, PRAGMA trusted_schema = OFF, bounded progress timeout,
exact LENGTH(doc) reporting, and safe XML parsing without entity expansion or recursion crashes.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

MAX_DOC_INSPECT_BYTES = 4 * 1024 * 1024  # 4 MiB cap
SQLITE_TIMEOUT_SECONDS = 5.0
MAX_XML_ATTRS = 50
MAX_ATTR_VALUE_CHARS = 512


def _open_readonly(path: str) -> tuple[sqlite3.Connection, bool]:
    quoted = urllib.parse.quote(path, safe="/:")
    immutable_used = False
    try:
        conn = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=3.0)
    except sqlite3.Error:
        conn = sqlite3.connect(f"file:{quoted}?mode=ro&immutable=1", uri=True, timeout=3.0)
        immutable_used = True
    conn.execute("PRAGMA query_only = ON;")
    conn.execute("PRAGMA trusted_schema = OFF;")
    deadline = time.monotonic() + SQLITE_TIMEOUT_SECONDS
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
    return conn, immutable_used


def _decode_project_xml(blob: bytes | str | None, orig_len: int | None = None) -> dict[str, Any]:
    """Extract XML or printable metadata from Audacity's project.doc / autosave.doc column."""
    if not blob:
        return {}
    actual_len = int(orig_len) if orig_len is not None else len(blob)
    bounded = blob[:MAX_DOC_INSPECT_BYTES]
    raw_text = bounded if isinstance(bounded, str) else bounded.decode("utf-8", errors="ignore")

    info: dict[str, Any] = {"raw_bytes": actual_len}
    if actual_len > MAX_DOC_INSPECT_BYTES:
        info["truncated"] = True

    raw_upper = raw_text.upper()
    if "<!ENTITY" in raw_upper or "<!DOCTYPE" in raw_upper:
        info["rejected_unsafe_xml"] = True
        info["format"] = "rejected_xml"
        return info

    xml_start = raw_text.find("<project")
    if xml_start != -1:
        xml_end = raw_text.rfind("</project>")
        xml_str = raw_text[xml_start : xml_end + len("</project>")] if xml_end != -1 else raw_text[xml_start:]
        try:
            root = ET.fromstring(xml_str)
            info["format"] = "xml"
            info["attributes"] = {
                str(k)[:64]: str(v)[:MAX_ATTR_VALUE_CHARS]
                for k, v in list(root.attrib.items())[:MAX_XML_ATTRS]
            }
            tracks = []
            for elem in list(root)[:200]:
                tag = elem.tag.split("}")[-1]
                if tag in ("wavetrack", "labeltrack", "timetrack", "notetrack"):
                    t_rec = {"type": tag, "name": str(elem.attrib.get("name", ""))[:200]}
                    for k in ("rate", "channel", "mute", "solo", "gain", "pan", "isSelected"):
                        if k in elem.attrib:
                            t_rec[k] = str(elem.attrib[k])[:64]
                    tracks.append(t_rec)
            info["tracks"] = tracks
            return info
        except (ET.ParseError, RecursionError):
            pass

    info["format"] = "binary_xml"
    tokens = re.findall(r"[A-Za-z0-9_.\-/ :]{3,64}", raw_text)
    version_hits = [t.strip() for t in tokens if re.match(r"^\d+\.\d+\.\d+", t.strip())]
    if version_hits:
        info["detected_versions"] = sorted(set(version_hits))[:5]
    interesting = [
        t.strip()
        for t in tokens
        if any(k in t.lower() for k in ("audacity", "wavetrack", "labeltrack", "audio ", "rate", "project"))
    ]
    info["sample_tokens"] = list(dict.fromkeys(interesting))[:20]
    return info


def inspect_aup3(path: str, integrity_check: bool = True) -> dict[str, Any]:
    """Return read-only structural and acoustic summary of an Audacity .aup3 file."""
    if not path or not os.path.isabs(path):
        raise ValueError("inspect_aup3 requires an absolute path")
    if os.path.islink(path):
        raise PermissionError("Refusing to inspect symlinked .aup3 path directly")
    if not os.path.isfile(path):
        raise FileNotFoundError(f".aup3 file not found: {path}")

    st = os.stat(path)
    wal_path = path + "-wal"
    shm_path = path + "-shm"
    result: dict[str, Any] = {
        "path": path,
        "size_bytes": st.st_size,
        "size_mb": round(st.st_size / (1024 * 1024), 3),
        "wal_present": os.path.exists(wal_path),
        "wal_bytes": os.path.getsize(wal_path) if os.path.exists(wal_path) else 0,
        "shm_present": os.path.exists(shm_path),
    }

    conn, immutable_used = _open_readonly(path)
    result["immutable_fallback"] = immutable_used
    try:
        cur = conn.cursor()
        tables = [
            r[0]
            for r in cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        ]
        result["tables"] = tables

        if integrity_check:
            qc = cur.execute("PRAGMA quick_check").fetchall()
            result["sqlite_quick_check"] = [r[0] for r in qc]
            result["integrity_ok"] = result["sqlite_quick_check"] == ["ok"]

        if "sampleblocks" in tables:
            cols = [r[1] for r in cur.execute("PRAGMA table_info(sampleblocks)").fetchall()]
            result["sampleblocks_columns"] = cols
            row = cur.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH(samples)), 0) FROM sampleblocks"
            ).fetchone()
            sb_info: dict[str, Any] = {
                "block_count": int(row[0] or 0),
                "total_sample_bytes": int(row[1] or 0),
                "total_sample_mb": round(int(row[1] or 0) / (1024 * 1024), 3),
            }
            if "sampleformat" in cols:
                fmts = cur.execute(
                    "SELECT sampleformat, COUNT(*) FROM sampleblocks GROUP BY sampleformat"
                ).fetchall()
                fmt_map = {131073: "16-bit PCM", 262145: "24-bit PCM", 262159: "32-bit float"}
                sb_info["sample_formats"] = {
                    fmt_map.get(int(k), str(k)): int(v) for k, v in fmts
                }
            if {"summin", "summax", "sumrms"}.issubset(set(cols)):
                agg = cur.execute(
                    "SELECT MIN(summin), MAX(summax), AVG(sumrms) FROM sampleblocks"
                ).fetchone()
                if agg and agg[0] is not None:
                    sb_info["peak_min"] = round(float(agg[0]), 6)
                    sb_info["peak_max"] = round(float(agg[1]), 6)
                    sb_info["avg_block_rms"] = round(float(agg[2]), 6)
            result["sampleblocks"] = sb_info

        for tbl in ("project", "autosave"):
            if tbl in tables:
                cols = [r[1] for r in cur.execute(f"PRAGMA table_info({tbl})").fetchall()]
                count = int(cur.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
                tbl_summary: dict[str, Any] = {"row_count": count, "columns": cols}
                if count > 0 and "doc" in cols:
                    doc_row = cur.execute(
                        f"SELECT LENGTH(doc), SUBSTR(doc, 1, {MAX_DOC_INSPECT_BYTES}) FROM {tbl} LIMIT 1"
                    ).fetchone()
                    if doc_row:
                        tbl_summary["doc_summary"] = _decode_project_xml(doc_row[1], orig_len=doc_row[0])
                if count > 0 and "dict" in cols:
                    dlen = cur.execute(f"SELECT LENGTH(dict) FROM {tbl} LIMIT 1").fetchone()[0]
                    if dlen:
                        tbl_summary["dict_bytes"] = int(dlen)
                result[tbl] = tbl_summary
    finally:
        conn.close()

    return result
