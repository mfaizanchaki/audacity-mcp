#!/usr/bin/env python3
"""
Self-Healing Audacity 3.7.x Pipe Engine, X11 Modal Watchdog & Atomic Unix-Socket Daemon.

Security & concurrency architecture:
  - Container mode (default): single-owner Unix-socket daemon (0600 inside 0700 dir, bounded
    concurrent clients, hard transaction deadline) owning Xvfb :99, isolated null-sink
    PulseAudio, Audacity 3.7.x, and mod-script-pipe FIFOs.
  - Local mode (AUDACITY_MODE=local): lazy-connecting client for desktop Audacity verified
    via lstat + post-open fstat (S_ISFIFO, UID match, O_NOFOLLOW) and serialized across
    processes via a user-private 0700 fcntl.flock() lockfile.
  - Centralized command policy inside send_command():
      * Canonical key normalization & duplicate-key rejection before policy checks
      * Strict newline/NUL/quote rejection & 128 KiB command ceiling
      * Strictly O_NONBLOCK FIFO writes & reads with ENXIO retry, monotonic deadlines,
        32 MiB response cap, and anchored line-boundary terminator check
      * Symlink-resolved path containment explicitly denying config/state directories
      * Normalized SetPreference & GetPreference guards (rejects '..' & '\\')
      * XLISP-aware Nyquist tokenizer & symbol denylist (plus host preset-only / disable flags)
      * Macro_* / ApplyMacro* direct execution block (forces validated audacity_macro runs)
"""
from __future__ import annotations

import argparse
import contextlib
import difflib
import errno
import fcntl
import glob
import json
import math
import os
import posixpath
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Iterator

from .knowledge import KnowledgeLedger


def _is_local_mode() -> bool:
    return os.environ.get("AUDACITY_MODE", "daemon").strip().lower() == "local"


def _default_config_dir() -> str:
    if os.environ.get("AUDACITY_CONFIG_DIR"):
        return os.path.expanduser(os.environ["AUDACITY_CONFIG_DIR"])
    if _is_local_mode():
        if sys.platform == "darwin":
            return os.path.expanduser("~/Library/Application Support/audacity")
        return os.path.expanduser(os.path.join(os.environ.get("XDG_CONFIG_HOME", "~/.config"), "audacity"))
    return "/state/config/audacity"


def _default_recovery_dir() -> str:
    if os.environ.get("AUDACITY_RECOVERY_DIR"):
        return os.path.expanduser(os.environ["AUDACITY_RECOVERY_DIR"])
    if _is_local_mode():
        return os.path.expanduser("~/.local/share/audacity-mcp/recovered_unsaved")
    return "/state/data/audacity-mcp/recovered_unsaved"


def _default_ledger_path() -> str:
    if os.environ.get("AUDACITY_LEDGER_PATH"):
        return os.path.expanduser(os.environ["AUDACITY_LEDGER_PATH"])
    if _is_local_mode():
        return os.path.expanduser("~/.local/share/audacity-mcp/knowledge.jsonl")
    return "/state/data/audacity-mcp/knowledge.jsonl"


def _default_tmp_work_dir() -> str:
    if os.environ.get("AUDACITY_TMP_WORK_DIR"):
        return os.path.expanduser(os.environ["AUDACITY_TMP_WORK_DIR"])
    if _is_local_mode():
        return os.path.expanduser("~/.cache/audacity-mcp/tmp")
    return "/state/tmp/audacity-mcp"


DEFAULT_SOCKET_PATH = os.environ.get("AUDACITY_DAEMON_SOCKET", "/state/tmp/audacity-daemon.sock")
MODAL_SHOT_DIR = os.environ.get("AUDACITY_MODAL_DIR", "/state/data/audacity-mcp/modals")
RECOVERY_DIR = _default_recovery_dir()
CONFIG_DIR = _default_config_dir()
TEMP_DIR = os.environ.get("AUDACITY_TEMP_DIR", "/state/tmp/audacity_temp")

MAX_COMMAND_BYTES = 128 * 1024
MAX_NYQUIST_CHARS = 32 * 1024
MAX_SOCKET_LINE = 16 * 1024 * 1024
MAX_PIPE_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_DAEMON_CONNECTIONS = 16
MAX_TXN_SECONDS = 300.0
MAX_MODAL_SHOTS_RETAINED = 20

PIPE_TERM_RE = re.compile(rb"(?:^|\n)BatchCommand finished: (OK|Failed!)[ \t]*\r?\n\r?\n?$")

# Menu commands that open interactive GUI dialogs and block scripting.
MODAL_BLOCKING_COMMANDS: dict[str, str] = {
    "Open": "Use OpenProject2: Filename=... (or audacity_project action='open')",
    "SaveAs": "Use SaveProject2: Filename=... (or audacity_project action='save')",
    "Export": "Use Export2: Filename=... NumChannels=... (or audacity_export)",
    "ExportLabels": "Use audacity_label(action='export_txt') for non-modal label export",
    "ExportMIDI": "Interactive file dialog; not scriptable without GUI",
    "ImportAudio": "Use Import2: Filename=... (or audacity_import)",
    "ImportLabels": "Use audacity_label(action='import_txt') for non-modal label import",
    "ImportMIDI": "Interactive file dialog; not scriptable without GUI",
    "ImportRaw": "Interactive file dialog; convert via FFmpeg + Import2 instead",
    "Preferences": "Use SetPreference / GetPreference (or audacity_preferences)",
    "EditLabels": "Use SetLabel / AddLabel / GetInfo Type=Labels (or audacity_label)",
    "EditMetaData": "Interactive metadata dialog; pass metadata via audacity_export FFmpeg tags",
    "ManageMacros": "Use audacity_macro(action='list'|'save'|'run')",
    "ApplyMacrosPalette": "Use audacity_macro(action='run')",
    "ManageEffects": "Interactive Plugin Manager dialog",
    "ManageGenerators": "Interactive Plugin Manager dialog",
    "ManageAnalyzers": "Interactive Plugin Manager dialog",
    "ManageTools": "Interactive Plugin Manager dialog",
    "NyquistPluginInstaller": "Interactive plugin installer; place .ny files in plug-ins dir",
    "PlotSpectrum": "GUI-only spectrum window; use audacity_analyze(action='measure_audio')",
    "ContrastAnalyser": "GUI-only contrast window; use audacity_analyze(action='measure_audio')",
    "TimerRecord": "Interactive recording timer dialog",
    "Resample": "Interactive dialog; use SetProject Rate=... or FFmpeg resample",
    "RenameClip": "Interactive dialog",
    "About": "GUI-only About dialog",
    "Manual": "Opens external browser",
    "QuickHelp": "Opens external browser",
    "AudacitySupport": "Opens external browser",
    "DeviceInfo": "GUI-only diagnostics modal",
    "MidiDeviceInfo": "GUI-only diagnostics modal",
    "Log": "GUI-only log window; use SaveLog: Filename=...",
    "CrashReport": "Interactive support data zip dialog",
    "Benchmark": "Interactive benchmark modal",
    "Exit": "Use audacity_project(action='restart') instead of killing via menu Exit",
    "Close": "Closing the last project window terminates Audacity; use audacity_project(action='new')",
    "ChangePitchAndSpeed": "Interactive clip pitch/speed dialog; use ChangePitch / ChangeTempo / ChangeSpeedAndPitch",
}

BUILTIN_NON_PLUGIN_IDS = frozenset({
    "AdjustableFade", "Amplify", "AutoDuck", "BassAndTreble", "BeatFinder",
    "ChangePitch", "ChangeSpeedAndPitch", "ChangeTempo", "Chirp", "ClassicFilters",
    "ClearLog", "ClickRemoval", "ClipFix", "Comment", "CompareAudio", "Compressor",
    "CrossfadeClips", "CrossfadeTracks", "Delay", "Distortion", "Drag",
    "DtmfTones", "Echo", "Export2", "FadeIn", "FadeOut", "FilterCurve",
    "FindClipping", "GetInfo", "GetPreference", "GraphicEq", "Help",
    "High-passFilter", "Import2", "Invert", "LabelSounds", "LegacyCompressor",
    "LegacyLimiter", "Limiter", "LoudnessNormalization", "Low-passFilter",
    "MeasureRms", "Message", "Noise", "NoiseGate", "NoiseReduction",
    "Normalize", "NotchFilter", "NyquistPluginInstaller", "NyquistPrompt",
    "OpenProject2", "Paulstretch", "Phaser", "Pluck", "RegularIntervalLabels",
    "Repair", "Repeat", "Reverb", "Reverse", "RhythmTrack", "RissetDrum",
    "SampleDataExport", "SampleDataImport", "SaveCopy", "SaveLog",
    "SaveProject2", "Select", "SelectFrequencies", "SelectTime", "SelectTracks",
    "SetClip", "SetEnvelope", "SetLabel", "SetPreference", "SetProject",
    "SetTrack", "SetTrackAudio", "SetTrackStatus", "SetTrackVisuals",
    "ShelfFilter", "Silence", "SlidingStretch", "SpectralDelete",
    "SpectralEditMultiTool", "SpectralEditParametricEq", "SpectralEditShelves",
    "StereoToMono", "StudioFadeOut", "Tone", "Tremolo", "TruncateSilence",
    "Vocoder", "Wahwah",
})

READ_FILE_COMMANDS = frozenset({"OpenProject2", "Import2", "SampleDataImport"})
WRITE_FILE_COMMANDS = frozenset({"SaveProject2", "SaveCopy", "Export2", "SaveLog", "SampleDataExport"})
FILE_PARAM_KEYS_LOWER = frozenset({"filename", "file", "files", "filepath", "out_file", "in_file"})

# Protected Audacity preference prefixes blocked from SetPreference unless AUDACITY_ALLOW_UNSAFE_PREFS=1.
UNSAFE_PREF_PREFIXES = (
    "/module",
    "/directories",
    "/ffmpeg",
    "/mp3",
    "/export",
    "/import",
    "/batch",
    "/plugins",
    "/files",
    "/activeprojects",
    "/recentfiles",
    "/update",
    "/vst",
    "/lv2",
    "/ladspa",
    "/paths",
    "/nyquist",
    "/cloud",
    "/audioio",
)

SENSITIVE_PREF_READ_PREFIXES = (
    "/cloud",
    "/recentfiles",
    "/directories",
    "/activeprojects",
)

# Forbidden XLISP/Nyquist symbols when AUDACITY_ALLOW_NYQUIST_FILE_IO != "1".
NYQUIST_FORBIDDEN_SYMBOLS = frozenset({
    "open",
    "open-binary",
    "load",
    "sal-load",
    "setdir",
    "system",
    "eval",
    "evalhook",
    "applyhook",
    "getenv",
    "listdir",
    "read",
    "read-byte",
    "read-char",
    "read-line",
    "read-from-string",
    "make-string-input-stream",
    "write-byte",
    "write-char",
    "s-save",
    "s-read",
    "s-add-to",
    "snd-save",
    "snd-read",
    "snd-overwrite",
    "aud-do",
    "aud-do-command",
    "intern",
    "symbol-function",
    "setfn",
    "set-macro-character",
    "putprop",
})

SAFE_X11_TITLES = frozenset({
    "Audacity",
    "audacity",
    "Audacity is starting up...",
    "Searching for plugins",
    "Scanning plugins",
})

CMD_ID_RE = re.compile(r"^[A-Za-z0-9_.,:+/\-'() &]+$")


def _xlisp_scan(code: str) -> tuple[str, list[str], bool]:
    """XLISP-aware lexer: strips ';' line comments and '#|...|#' block comments while preserving
    string literals and '#\\' char literals, returns (normalized_code, non_string_tokens, has_reader_escape)."""
    out: list[str] = []
    tokens: list[str] = []
    cur_tok: list[str] = []
    has_reader_escape = False
    i = 0
    n = len(code)
    in_str = False
    block_depth = 0

    def _flush_tok() -> None:
        if cur_tok:
            tokens.append("".join(cur_tok).lower())
            cur_tok.clear()

    def _emit_space() -> None:
        _flush_tok()
        if out and out[-1] != " ":
            out.append(" ")

    while i < n:
        ch = code[i]
        if block_depth > 0:
            if ch == "#" and i + 1 < n and code[i + 1] == "|":
                block_depth += 1
                i += 2
            elif ch == "|" and i + 1 < n and code[i + 1] == "#":
                block_depth -= 1
                i += 2
                if block_depth == 0:
                    _emit_space()
            else:
                i += 1
            continue
        if in_str:
            if ch == "\n":
                out.append("\\n")
                i += 1
                continue
            if ch == "\r":
                i += 1
                continue
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(code[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        # Lisp character literal like #\; or #\" or #\\
        if ch == "#" and i + 2 < n and code[i + 1] == "\\":
            _flush_tok()
            out.append(code[i : i + 3])
            i += 3
            continue
        if ch == "#" and i + 1 < n and code[i + 1] == "|":
            _flush_tok()
            block_depth = 1
            i += 2
            continue
        if ch == '"':
            _flush_tok()
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == ";":
            while i < n and code[i] != "\n":
                i += 1
            _emit_space()
            continue
        if ch.isspace():
            _emit_space()
            i += 1
            continue
        # XLISP single-escape (\) or multiple-escape (|) outside string/char literals can obfuscate symbols
        if ch in ("\\", "|"):
            has_reader_escape = True
        if ch in ("(", ")", "'", "`", ",", "#"):
            _flush_tok()
        else:
            cur_tok.append(ch)
        out.append(ch)
        i += 1

    _flush_tok()
    if in_str:
        raise ValueError("Unterminated string literal in Nyquist code")
    if block_depth > 0:
        raise ValueError("Unterminated block comment in Nyquist code")
    return "".join(out).strip(), tokens, has_reader_escape


def normalize_nyquist_code(code: str) -> str:
    """Lisp-aware Nyquist normalization preserving string whitespace and token separators."""
    normalized, _, _ = _xlisp_scan(code)
    return normalized


def validate_nyquist_code(code: str, *, is_trusted_preset: bool = False) -> str:
    """Validate and normalize Nyquist Lisp code against host security policy."""
    if os.environ.get("AUDACITY_DISABLE_NYQUIST", "0").strip() == "1":
        raise PermissionError("Nyquist execution is disabled by AUDACITY_DISABLE_NYQUIST=1")
    if not is_trusted_preset and os.environ.get("AUDACITY_NYQUIST_PRESETS_ONLY", "0").strip() == "1":
        raise PermissionError("Arbitrary Nyquist code is disabled by AUDACITY_NYQUIST_PRESETS_ONLY=1; use built-in presets")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("Nyquist code must be a non-empty string")
    if any(ch in code for ch in ("\r", "\x00")):
        raise ValueError("Nyquist code contains forbidden control characters")

    normalized, tokens, has_reader_escape = _xlisp_scan(code)
    if not normalized:
        raise ValueError("Nyquist code is empty after stripping comments")
    if len(normalized) > MAX_NYQUIST_CHARS:
        raise ValueError(f"Nyquist code exceeds {MAX_NYQUIST_CHARS} character limit")

    if os.environ.get("AUDACITY_ALLOW_NYQUIST_FILE_IO", "0").strip() != "1":
        if has_reader_escape:
            raise PermissionError(
                "XLISP symbol escape characters ('\\' or '|') outside string literals are blocked by security policy"
            )
        blocked = sorted(set(tokens) & NYQUIST_FORBIDDEN_SYMBOLS)
        if blocked:
            raise PermissionError(
                f"Forbidden Nyquist symbol(s) blocked by security policy: {blocked}. "
                "Set host env AUDACITY_ALLOW_NYQUIST_FILE_IO=1 only in trusted isolated environments."
            )
    return normalized


def sanitize_audacity_json(raw: str) -> str:
    """Fix Audacity 3.7.x's unescaped backslash bug (e.g. impulse\\_1885.so) before json.loads."""
    return re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", raw)


def parse_audacity_json(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return json.loads(sanitize_audacity_json(text))


def get_allowed_roots() -> list[str]:
    env_roots = os.environ.get("AUDACITY_ALLOWED_ROOTS")
    if env_roots:
        raw_list = [p.strip() for p in env_roots.split(":") if p.strip()]
    elif _is_local_mode():
        raw_list = [
            "~/Desktop",
            "~/Downloads",
            "~/Documents",
            "~/Music",
            _default_tmp_work_dir(),
            _default_recovery_dir(),
        ]
    else:
        raw_list = [
            "/work",
            "/state/tmp/audacity-mcp",
            "/state/data/audacity-mcp/recovered_unsaved",
        ]

    roots: list[str] = []
    for p in raw_list:
        rp = os.path.realpath(os.path.expanduser(p))
        if rp not in roots:
            roots.append(rp)

    tmp_rp = os.path.realpath(_default_tmp_work_dir())
    if tmp_rp not in roots:
        roots.append(tmp_rp)
    return roots


def _denied_config_roots() -> list[str]:
    """Directories that file-writing/reading audio tools must NEVER touch even if nested inside a work mount."""
    cands = [_default_config_dir(), "/state/config"]
    out: list[str] = []
    for c in cands:
        rp = os.path.realpath(os.path.expanduser(c))
        if rp not in out:
            out.append(rp)
    return out


def validate_path(
    path: str,
    *,
    must_exist: bool = False,
    allow_create_parent: bool = False,
) -> str:
    """Strictly contain file paths inside AUDACITY_ALLOWED_ROOTS, resolving symlinks and denying config dirs."""
    if not path or not isinstance(path, str):
        raise ValueError("Path must be a non-empty string")
    if any(ch in path for ch in ("\x00", "\n", "\r")):
        raise ValueError("Path contains forbidden control characters")

    expanded = os.path.expanduser(path)
    if not os.path.isabs(expanded):
        roots = get_allowed_roots()
        if not roots:
            raise ValueError("No AUDACITY_ALLOWED_ROOTS configured")
        expanded = os.path.join(roots[0], expanded)

    real = os.path.realpath(expanded)

    # Explicitly deny Audacity config directories regardless of mount nesting
    for denied in _denied_config_roots():
        try:
            if os.path.commonpath([real, denied]) == denied:
                raise PermissionError(f"Access to Audacity configuration path is denied: {path!r}")
        except ValueError:
            continue

    roots = get_allowed_roots()
    allowed = False
    for r in roots:
        try:
            if os.path.commonpath([real, r]) == r:
                allowed = True
                break
        except ValueError:
            continue
    if not allowed:
        raise PermissionError(f"Path {path!r} is outside allowed roots")

    if must_exist and not os.path.exists(real):
        raise FileNotFoundError(f"File not found: {real}")
    if allow_create_parent:
        parent = os.path.dirname(real)
        if parent:
            os.makedirs(parent, exist_ok=True)
            parent_real = os.path.realpath(parent)
            if not any(
                os.path.commonpath([parent_real, r]) == r
                for r in roots
                if os.path.splitdrive(parent_real)[0] == os.path.splitdrive(r)[0]
            ):
                raise PermissionError("Parent directory escapes allowed roots")
    return real


def _normalize_pref_name(pref_name: str) -> str:
    name = str(pref_name).strip()
    if not name or any(ch in name for ch in ("\x00", "\n", "\r", "\\")):
        raise ValueError("Invalid preference name")
    raw_parts = [part for part in name.split("/") if part]
    if any(part in (".", "..") for part in raw_parts):
        raise PermissionError(f"Relative traversal in preference path is forbidden: {pref_name!r}")
    norm = posixpath.normpath("/" + "/".join(raw_parts))
    return norm


def validate_preference_write(pref_name: str) -> str:
    """Block SetPreference writes to protected Audacity module/directory/library/plugin/cloud keys."""
    norm = _normalize_pref_name(pref_name)
    norm_l = norm.lower()
    if os.environ.get("AUDACITY_ALLOW_UNSAFE_PREFS", "0").strip() != "1":
        for bad in UNSAFE_PREF_PREFIXES:
            if norm_l == bad or norm_l.startswith(bad + "/") or norm_l.startswith(bad):
                raise PermissionError(
                    f"Modifying preference {norm!r} is blocked by security policy. "
                    "Set host env AUDACITY_ALLOW_UNSAFE_PREFS=1 only if explicitly intended."
                )
    return norm


def validate_preference_read(pref_name: str) -> str:
    """Block GetPreference reads on sensitive cloud/history/directory preference keys by default."""
    norm = _normalize_pref_name(pref_name)
    norm_l = norm.lower()
    if os.environ.get("AUDACITY_ALLOW_UNSAFE_PREFS", "0").strip() != "1":
        for bad in SENSITIVE_PREF_READ_PREFIXES:
            if norm_l == bad or norm_l.startswith(bad + "/"):
                raise PermissionError(
                    f"Reading preference {norm!r} is blocked by security policy."
                )
    return norm


def _normalize_params(params: dict[str, Any] | None) -> dict[str, Any]:
    """Strip parameter keys once and reject duplicate/colliding keys before any policy check."""
    if not params:
        return {}
    if not isinstance(params, dict):
        raise ValueError("Command parameters must be a JSON object")
    out: dict[str, Any] = {}
    seen_lower: dict[str, str] = {}
    for k, v in params.items():
        if v is None:
            continue
        key = str(k).strip()
        if not key or any(ch in key for ch in ("\n", "\r", "\x00", "=", '"')):
            raise ValueError(f"Invalid parameter key: {k!r}")
        kl = key.lower()
        if kl in seen_lower:
            raise ValueError(f"Duplicate/colliding parameter key: {key!r} collides with {seen_lower[kl]!r}")
        seen_lower[kl] = key
        out[key] = v
    return out


def enforce_command_policy(
    command_id: str,
    params: dict[str, Any] | None,
    *,
    allow_create_parent: bool = True,
    is_trusted_nyquist_preset: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Centralized key-normalization, path-containment, preference-guard, macro-block, and Nyquist policy."""
    cid = str(command_id).strip().rstrip(":")
    if not cid or any(ch in cid for ch in ("\n", "\r", "\x00", '"')) or not CMD_ID_RE.match(cid):
        raise ValueError(f"Invalid command_id: {command_id!r}")

    cid_l = cid.lower()
    if cid_l.startswith("macro_") or cid_l.startswith("applymacro"):
        raise PermissionError(
            f"Direct invocation of {cid!r} is blocked; run macros via audacity_macro(action='run') "
            "so every step is validated against security policy."
        )

    sanitized = _normalize_params(params)

    # Case-insensitive lookup over normalized keys eliminates whitespace/casing bypasses!
    by_lower = {k.lower(): k for k in sanitized}

    if cid_l == "setpreference":
        if "name" not in by_lower:
            raise ValueError("SetPreference requires 'Name'")
        nk = by_lower["name"]
        sanitized[nk] = validate_preference_write(str(sanitized[nk]))

    if cid_l == "getpreference" and "name" in by_lower:
        nk = by_lower["name"]
        sanitized[nk] = validate_preference_read(str(sanitized[nk]))

    if cid_l == "nyquistprompt":
        if "command" in by_lower:
            ck = by_lower["command"]
            sanitized[ck] = validate_nyquist_code(str(sanitized[ck]), is_trusted_preset=is_trusted_nyquist_preset)
        elif os.environ.get("AUDACITY_DISABLE_NYQUIST", "0").strip() == "1":
            raise PermissionError("Nyquist execution is disabled by AUDACITY_DISABLE_NYQUIST=1")
        elif not is_trusted_nyquist_preset and os.environ.get("AUDACITY_NYQUIST_PRESETS_ONLY", "0").strip() == "1":
            raise PermissionError("Arbitrary NyquistPrompt without Command is disabled by AUDACITY_NYQUIST_PRESETS_ONLY=1")

    if cid_l == "repeat" and "count" in by_lower:
        rk = by_lower["count"]
        cnt = int(sanitized[rk])
        if not (1 <= cnt <= 100):
            raise ValueError("Repeat Count must be between 1 and 100")
        sanitized[rk] = cnt

    # Validate file parameters first (dry check), then create parents only if every policy check succeeded
    file_keys_to_create: list[str] = []
    for k, v in list(sanitized.items()):
        kl = k.lower()
        is_file_param = (
            kl in FILE_PARAM_KEYS_LOWER
            or (cid in (READ_FILE_COMMANDS | WRITE_FILE_COMMANDS) and "file" in kl)
        )
        if is_file_param and str(v).strip():
            must_ex = cid in READ_FILE_COMMANDS
            sanitized[k] = validate_path(str(v), must_exist=must_ex, allow_create_parent=False)
            if not must_ex and allow_create_parent:
                file_keys_to_create.append(k)

    for k in file_keys_to_create:
        sanitized[k] = validate_path(str(sanitized[k]), must_exist=False, allow_create_parent=True)

    return cid, sanitized


def format_audacity_command(command_id: str, params: dict[str, Any] | None = None) -> str:
    """Safely serialize an Audacity mod-script-pipe command with strict injection prevention."""
    cid = str(command_id).strip()
    if not cid:
        raise ValueError("Empty command_id")
    if any(ch in cid for ch in ("\n", "\r", "\x00", '"')):
        raise ValueError(f"Invalid control/quote character in command_id: {cid!r}")
    if cid.endswith(":"):
        cid = cid[:-1]
    if not CMD_ID_RE.match(cid):
        raise ValueError(f"Disallowed characters in command_id: {cid!r}")

    norm_params = _normalize_params(params)
    if not norm_params:
        return f"{cid}:"

    parts = []
    for key, v in norm_params.items():
        if isinstance(v, bool):
            val_str = "1" if v else "0"
        elif isinstance(v, (int, float)):
            if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
                raise ValueError(f"Non-finite float for parameter {key!r}")
            val_str = str(v)
        else:
            s = str(v)
            if any(ch in s for ch in ("\n", "\r", "\x00")):
                raise ValueError(f"Parameter {key!r} contains forbidden newline/NUL characters")
            escaped = s.replace("\\", "\\\\").replace('"', '\\"')
            val_str = f'"{escaped}"'
        parts.append(f"{key}={val_str}")
    cmd_str = f"{cid}: " + " ".join(parts) if parts else f"{cid}:"
    if len(cmd_str.encode("utf-8")) > MAX_COMMAND_BYTES:
        raise ValueError(f"Serialized command exceeds {MAX_COMMAND_BYTES} byte limit")
    return cmd_str


def is_plugin_command_entry(entry: dict[str, Any]) -> bool:
    """Return True if a GetInfo Commands entry is an external LV2/LADSPA studio plugin."""
    cid = str(entry.get("id", ""))
    return bool(cid and cid not in BUILTIN_NON_PLUGIN_IDS)


def _ensure_private_dir(path: str) -> str:
    """Create and verify a user-private non-symlink 0700 directory."""
    expanded = os.path.expanduser(path)
    os.makedirs(expanded, mode=0o700, exist_ok=True)
    st = os.lstat(expanded)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise PermissionError(f"Private directory path is not a regular directory: {expanded}")
    if st.st_uid != os.getuid():
        raise PermissionError(f"Private directory {expanded} is owned by uid {st.st_uid}, expected {os.getuid()}")
    if (st.st_mode & 0o077) != 0:
        os.chmod(expanded, 0o700)
    return expanded


def _private_lock_path() -> str:
    """Return a user-private (0700 dir) lockfile path — never directly in world-writable /tmp."""
    override = os.environ.get("AUDACITY_LOCK_PATH")
    if override:
        full = os.path.expanduser(override)
        parent = os.path.dirname(full)
        if not parent or os.path.realpath(parent) == os.path.realpath("/tmp"):
            raise PermissionError("AUDACITY_LOCK_PATH must reside inside a private 0700 subdirectory, not /tmp")
        _ensure_private_dir(parent)
        return full
    xdg_rt = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_rt and os.path.isdir(xdg_rt):
        lock_dir = _ensure_private_dir(os.path.join(xdg_rt, "audacity-mcp"))
    else:
        lock_dir = _ensure_private_dir("~/.cache/audacity-mcp")
    return os.path.join(lock_dir, "local.lock")


def _verify_safe_fifo_stat(st: os.stat_result, path: str, expected_uid: int) -> None:
    if stat.S_ISLNK(st.st_mode):
        raise PermissionError(f"Refusing to open symlinked Audacity pipe: {path}")
    if not stat.S_ISFIFO(st.st_mode):
        raise PermissionError(f"Expected FIFO at {path}, found mode {oct(st.st_mode)}")
    if st.st_uid != expected_uid:
        raise PermissionError(f"Refusing to open Audacity pipe owned by uid {st.st_uid} (expected {expected_uid})")


def _verify_safe_fifo(path: str, expected_uid: int) -> None:
    _verify_safe_fifo_stat(os.lstat(path), path, expected_uid)


class AudacityEngine:
    """Self-healing Audacity 3.7.x controller supporting headless container and local desktop modes."""

    def __init__(
        self,
        mode: str | None = None,
        ledger: KnowledgeLedger | None = None,
    ) -> None:
        self.mode = (mode or os.environ.get("AUDACITY_MODE", "headless")).strip().lower()
        self.ledger = ledger or KnowledgeLedger(_default_ledger_path())
        self._lock = threading.RLock()
        self._uid = os.getuid()
        self.to_pipe_path = f"/tmp/audacity_script_pipe.to.{self._uid}"
        self.from_pipe_path = f"/tmp/audacity_script_pipe.from.{self._uid}"
        self._local_lock_path = _private_lock_path() if self.mode == "local" else ""

        self._xvfb: subprocess.Popen[bytes] | None = None
        self._aud: subprocess.Popen[bytes] | None = None
        self._aud_log_fp: Any = None
        self._to_fd: int | None = None
        self._from_fd: int | None = None

        self._started_at: float | None = None
        self._last_heal_at: float | None = None
        self._heal_count: int = 0
        self._modal_heal_count: int = 0
        self._commands_executed: int = 0
        self.active_project_path: str | None = None
        self.quarantined_unsaved: list[str] = []
        self._nr_boot_settings: dict[str, Any] | None = None
        self._nr_profile_used: bool = False
        self._nr_checkpoint_dir: str | None = None

        self.commands_catalog: list[dict[str, Any]] = []
        self.commands_by_id: dict[str, dict[str, Any]] = {}
        self.menus_catalog: list[dict[str, Any]] = []
        self.menus_by_id: dict[str, dict[str, Any]] = {}
        self.preferences_catalog: list[dict[str, Any]] = []
        self.preferences_by_id: dict[str, dict[str, Any]] = {}
        self._catalog_loaded: bool = False

    def _x11_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.setdefault("DISPLAY", ":99")
        env["AUDACITY_CONFIG_DIR"] = _default_config_dir()
        env["GTK_A11Y"] = "none"
        env["NO_AT_BRIDGE"] = "1"
        env.setdefault("PULSE_SERVER", "unix:/state/tmp/pulse-native")
        return env

    def _sync_module_config(self) -> None:
        cfg_dir = _default_config_dir()
        os.makedirs(cfg_dir, mode=0o700, exist_ok=True)
        os.makedirs(TEMP_DIR, mode=0o700, exist_ok=True)
        cfg_path = os.path.join(cfg_dir, "audacity.cfg")
        if not os.path.exists(cfg_path) and os.path.exists("/app/audacity_seed.cfg"):
            with open("/app/audacity_seed.cfg", "r", encoding="utf-8") as src:
                text = src.read()
        elif os.path.exists(cfg_path):
            with open(cfg_path, "r", encoding="utf-8", errors="replace") as src:
                text = src.read()
        else:
            return

        pipe_so = ""
        for cand in (
            "/usr/lib/audacity/modules/mod-script-pipe.so",
            "/usr/lib/x86_64-linux-gnu/audacity/modules/mod-script-pipe.so",
            "/usr/lib/aarch64-linux-gnu/audacity/modules/mod-script-pipe.so",
        ):
            if os.path.exists(cand):
                pipe_so = cand
                break
        if not pipe_so:
            found = subprocess.run(
                ["find", "/usr/lib", "-name", "mod-script-pipe.so"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
            ).stdout.strip().splitlines()
            if found:
                pipe_so = found[0]
        if not pipe_so:
            return

        mtime_str = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(os.path.getmtime(pipe_so)))

        lines = text.splitlines()
        out_lines = []
        section = ""
        seen_mod = False
        seen_dt = False
        has_dt_section = any(l.strip() == "[ModuleDateTime]" for l in lines)

        for line in lines:
            s = line.strip()
            if s.startswith("[") and s.endswith("]"):
                if section == "[Module]" and not seen_mod:
                    out_lines.append("mod-script-pipe=1")
                    seen_mod = True
                if section == "[ModuleDateTime]" and not seen_dt:
                    out_lines.append(f"mod-script-pipe={mtime_str}")
                    seen_dt = True
                section = s
                if section == "[ActiveProjects]":
                    continue
                out_lines.append(line)
                continue
            if section == "[ActiveProjects]":
                continue
            if section == "[Module]" and s.startswith("mod-script-pipe="):
                out_lines.append("mod-script-pipe=1")
                seen_mod = True
                continue
            if section == "[ModuleDateTime]" and s.startswith("mod-script-pipe="):
                out_lines.append(f"mod-script-pipe={mtime_str}")
                seen_dt = True
                continue
            out_lines.append(line.replace("__PIPE_MTIME__", mtime_str))

        if section == "[Module]" and not seen_mod:
            out_lines.append("mod-script-pipe=1")
            seen_mod = True
        if section == "[ModuleDateTime]" and not seen_dt:
            out_lines.append(f"mod-script-pipe={mtime_str}")
            seen_dt = True
        if not seen_mod:
            out_lines.extend(["[Module]", "mod-script-pipe=1"])
        if not has_dt_section:
            out_lines.extend(["[ModuleDateTime]", f"mod-script-pipe={mtime_str}"])

        tmp_cfg = cfg_path + ".tmp"
        fd = os.open(tmp_cfg, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as dst:
            dst.write("\n".join(out_lines) + "\n")
        os.replace(tmp_cfg, cfg_path)

    def _read_nr_boot_settings(self) -> dict[str, Any] | None:
        """Read [Effects/NoiseReduction] settings that Audacity 3.7.x loads via Settings::PrefsIO at startup."""
        cfg_path = os.path.join(_default_config_dir(), "audacity.cfg")
        if not os.path.isfile(cfg_path) or os.path.islink(cfg_path):
            return None
        try:
            text = open(cfg_path, "r", encoding="utf-8", errors="replace").read()
        except OSError:
            return None
        in_sec = False
        raw: dict[str, str] = {}
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("[") and s.endswith("]"):
                in_sec = s == "[Effects/NoiseReduction]"
                continue
            if in_sec and "=" in s:
                k, v = s.split("=", 1)
                raw[k.strip()] = v.strip()
        if not {"Gain", "Sensitivity", "FreqSmoothing", "ReductionChoice"}.issubset(raw):
            return None
        try:
            g = float(raw["Gain"])
            s_val = float(raw["Sensitivity"])
            sm = float(raw["FreqSmoothing"])
            rc = float(raw["ReductionChoice"])
            if not all(math.isfinite(x) for x in (g, s_val, sm, rc)):
                return None
            return {
                "Gain": round(g, 3),
                "Sensitivity": round(s_val, 3),
                "FreqSmoothing": int(sm),
                "ReductionChoice": int(rc),
            }
        except (ValueError, OverflowError):
            return None

    def set_nr_checkpoint_dir(self, path: str | None) -> None:
        """Track the single daemon-owned temp checkpoint directory and clean any prior owned dir safely."""
        with self._lock:
            old = self._nr_checkpoint_dir
            new_real = os.path.realpath(path) if path else None
            if old and old != new_real:
                self._cleanup_owned_nr_checkpoint(old)
            self._nr_checkpoint_dir = new_real

    @staticmethod
    def _cleanup_owned_nr_checkpoint(dir_path: str | None) -> None:
        if not dir_path:
            return
        try:
            tmp_root = os.path.realpath(_default_tmp_work_dir())
            real_p = os.path.realpath(dir_path)
            if (
                os.path.commonpath([real_p, tmp_root]) == tmp_root
                and real_p != tmp_root
                and os.path.basename(real_p).startswith("_audmcp_nr_")
                and not os.path.islink(real_p)
                and os.path.isdir(real_p)
            ):
                shutil.rmtree(real_p, ignore_errors=True)
        except (OSError, ValueError):
            pass

    def _ensure_pulseaudio(self) -> None:
        if self.mode != "headless":
            return
        sock = "/state/tmp/pulse-native"
        if os.path.exists(sock):
            return
        os.makedirs("/state/tmp", mode=0o700, exist_ok=True)
        subprocess.run(
            [
                "pulseaudio", "--daemonize=yes", "--disallow-exit",
                "--exit-idle-time=-1", "--use-pid-file=no",
                "-nF", "/app/pulse_null.pa",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )

    def _ensure_xvfb(self) -> None:
        if self.mode != "headless":
            return
        if self._xvfb and self._xvfb.poll() is None:
            return
        try:
            os.unlink("/tmp/.X99-lock")
        except OSError:
            pass
        self._xvfb = subprocess.Popen(
            ["Xvfb", ":99", "-screen", "0", "1600x960x24", "-nolisten", "tcp"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.8)

    def _quarantine_or_purge_stale_state(self, *, quarantine_unsaved: bool = True, purge_unsaved: bool = False) -> list[str]:
        for p in (self.to_pipe_path, self.from_pipe_path):
            try:
                if os.path.lexists(p):
                    os.unlink(p)
            except OSError:
                pass
        for lockf in glob.glob(os.path.join(TEMP_DIR, "audacity-lock-*")):
            try:
                os.unlink(lockf)
            except OSError:
                pass
        tmp_parent = os.path.dirname(TEMP_DIR) or "/state/tmp"
        for dbgrpt in glob.glob(os.path.join(TEMP_DIR, "Audacity_dbgrpt-*")) + glob.glob(os.path.join(tmp_parent, "Audacity_dbgrpt-*")):
            try:
                if os.path.isfile(dbgrpt) and not os.path.islink(dbgrpt):
                    os.unlink(dbgrpt)
            except OSError:
                pass

        quarantined: list[str] = []
        unsaved_files = sorted(glob.glob(os.path.join(TEMP_DIR, "*.aup3unsaved*")))
        rec_dir = _default_recovery_dir()
        if unsaved_files:
            if quarantine_unsaved and not purge_unsaved:
                os.makedirs(rec_dir, mode=0o700, exist_ok=True)
                stamp = f"{time.strftime('%Y%m%d_%H%M%S', time.gmtime())}_{int(time.time() * 1_000_000) % 1_000_000:06d}"
                for uf in unsaved_files:
                    if os.path.islink(uf) or not os.path.isfile(uf):
                        continue
                    base = os.path.basename(uf)
                    dst = os.path.join(rec_dir, f"{stamp}_{base}")
                    try:
                        shutil.move(uf, dst)
                        if base.endswith(".aup3unsaved"):
                            quarantined.append(dst)
                    except OSError:
                        pass
            elif purge_unsaved and os.environ.get("AUDACITY_ALLOW_PURGE_UNSAVED", "0").strip() == "1":
                for uf in unsaved_files:
                    try:
                        if os.path.isfile(uf) and not os.path.islink(uf):
                            os.unlink(uf)
                    except OSError:
                        pass
        if quarantined:
            self.quarantined_unsaved = (self.quarantined_unsaved + quarantined)[-20:]
        return quarantined

    def _close_pipes(self) -> None:
        for attr in ("_to_fd", "_from_fd"):
            fd = getattr(self, attr, None)
            setattr(self, attr, None)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _terminate_audacity(self) -> None:
        self._close_pipes()
        if self._aud is not None:
            try:
                if self._aud.poll() is None:
                    self._aud.terminate()
                    try:
                        self._aud.wait(timeout=4.0)
                    except subprocess.TimeoutExpired:
                        self._aud.kill()
                        self._aud.wait(timeout=3.0)
            except Exception:
                pass
            self._aud = None
        if self._aud_log_fp is not None:
            try:
                self._aud_log_fp.close()
            except Exception:
                pass
            self._aud_log_fp = None

    def _x11_tree(self) -> str:
        if self.mode != "headless":
            return ""
        r = subprocess.run(
            ["xwininfo", "-root", "-tree"],
            env=self._x11_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return r.stdout

    def _prune_modal_shots(self) -> None:
        try:
            shots = sorted(
                (os.path.join(MODAL_SHOT_DIR, fn) for fn in os.listdir(MODAL_SHOT_DIR) if fn.endswith(".png")),
                key=os.path.getmtime,
                reverse=True,
            )
            for old in shots[MAX_MODAL_SHOTS_RETAINED:]:
                try:
                    os.unlink(old)
                except OSError:
                    pass
        except OSError:
            pass

    def dismiss_modals(self, reason: str = "watchdog") -> list[dict[str, Any]]:
        if self.mode != "headless":
            return []
        env = self._x11_env()
        tree = self._x11_tree()
        dismissed: list[dict[str, Any]] = []
        os.makedirs(MODAL_SHOT_DIR, mode=0o700, exist_ok=True)

        for line in tree.splitlines():
            m = re.search(
                r'(0x[0-9a-f]+)\s+(.+?):\s+\("audacity"\s+"Audacity"\)\s+(\d+)x(\d+)\+(-?\d+)\+(-?\d+)',
                line,
            )
            if not m:
                continue
            wid = m.group(1)
            raw_title = m.group(2).strip()
            title = raw_title[1:-1] if (len(raw_title) >= 2 and raw_title.startswith('"') and raw_title.endswith('"')) else raw_title
            w, h, x, y = int(m.group(3)), int(m.group(4)), int(m.group(5)), int(m.group(6))
            if title in SAFE_X11_TITLES:
                continue
            # Ignore Audacity's non-blocking startup splash banner during initial boot
            if reason == "boot" and title == "(has no name)" and 500 <= w <= 620 and 140 <= h <= 260:
                continue
            if w <= 220 and h <= 220:
                continue
            if w >= 900 and h >= 550:
                continue

            if "debug report" in title.lower():
                self.ledger.record_heal(
                    event_type="crash_dialog_detected",
                    title=f"Detected Audacity crash reporter ({title})",
                    detail=f"Audacity opened crash dialog {title!r} during {reason}; triggering immediate clean restart.",
                    command=reason.split(":")[-1] if ":" in reason else "*",
                )
                raise BrokenPipeError(f"Audacity triggered crash reporter modal: {title!r}")

            safe_slug = re.sub(r"[^A-Za-z0-9]+", "_", title).strip("_")[:48] or "untitled_modal"
            shot_path = os.path.join(MODAL_SHOT_DIR, f"modal_{int(time.time())}_{safe_slug}.png")
            subprocess.run(
                [
                    "ffmpeg", "-y", "-nostdin", "-v", "error", "-f", "x11grab",
                    "-video_size", "1600x960", "-i", env["DISPLAY"],
                    "-frames:v", "1", shot_path,
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            self._prune_modal_shots()

            # Focus dialog and click bottom-right OK/Continue button via XTest, then send
            # real XTest keyboard events (no --window flag, because GTK3 drops synthetic XSendEvent).
            subprocess.run(["xdotool", "windowfocus", "--sync", wid], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            for dx, dy in ((58, 22), (80, 32), (110, 38)):
                click_x = max(5, x + w - dx)
                click_y = max(5, y + h - dy)
                subprocess.run(
                    ["xdotool", "mousemove", str(click_x), str(click_y), "click", "1"],
                    env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                )
                time.sleep(0.15)
                if wid not in self._x11_tree():
                    break
            if wid in self._x11_tree():
                subprocess.run(
                    ["xdotool", "windowfocus", wid, "key", "Return"],
                    env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                )
                time.sleep(0.2)
            if wid in self._x11_tree():
                subprocess.run(
                    ["xdotool", "windowfocus", wid, "key", "Escape"],
                    env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                )
                time.sleep(0.15)

            info = {
                "wid": wid,
                "title": title,
                "geometry": f"{w}x{h}+{x}+{y}",
                "screenshot": shot_path,
                "reason": reason,
            }
            dismissed.append(info)
            self._modal_heal_count += 1
            self._last_heal_at = time.time()
            self.ledger.record_heal(
                event_type="modal_dismissed",
                title=f"Auto-dismissed Audacity modal: {title}",
                detail=f"Dismissed blocking modal {title!r} ({w}x{h}+{x}+{y}) during {reason}.",
                command=reason.split(":")[-1] if ":" in reason else "*",
                meta={"geometry": info["geometry"]},
            )
        return dismissed

    def _open_pipes(self, timeout: float = 8.0) -> None:
        self._close_pipes()
        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if os.path.lexists(self.to_pipe_path) and os.path.lexists(self.from_pipe_path):
                try:
                    _verify_safe_fifo(self.to_pipe_path, self._uid)
                    _verify_safe_fifo(self.from_pipe_path, self._uid)
                    from_fd = os.open(self.from_pipe_path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                    try:
                        _verify_safe_fifo_stat(os.fstat(from_fd), self.from_pipe_path, self._uid)
                        to_fd = os.open(self.to_pipe_path, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                        try:
                            _verify_safe_fifo_stat(os.fstat(to_fd), self.to_pipe_path, self._uid)
                        except Exception:
                            os.close(to_fd)
                            raise
                    except Exception:
                        os.close(from_fd)
                        raise
                    self._to_fd = to_fd
                    self._from_fd = from_fd
                    return
                except OSError as exc:
                    if exc.errno in (errno.ENXIO, errno.ENOENT):
                        last_err = exc
                        if self.mode == "headless":
                            self.dismiss_modals(reason="boot-open-pipes")
                    else:
                        raise
            elif self.mode == "headless":
                self.dismiss_modals(reason="boot-open-pipes")
            time.sleep(0.25)
        raise RuntimeError(
            f"Audacity mod-script-pipe FIFOs not ready ({self.to_pipe_path}, last_err={last_err}). "
            + ("Ensure Audacity is running with mod-script-pipe enabled." if self.mode == "local" else "Audacity failed to start.")
        )

    def start(self, *, quarantine_unsaved: bool = True, purge_unsaved: bool = False) -> dict[str, Any]:
        with self._lock:
            t0 = time.monotonic()
            if self.mode == "local":
                self._nr_boot_settings = self._read_nr_boot_settings()
                self._nr_profile_used = False
                self._open_pipes(timeout=5.0)
                self._started_at = time.time()
                self.refresh_catalog()
                return {
                    "ok": True,
                    "mode": "local",
                    "boot_s": round(time.monotonic() - t0, 2),
                    "commands": len(self.commands_catalog),
                    "menus": len(self.menus_catalog),
                    "preferences": len(self.preferences_catalog),
                }

            boot_modals: list[dict[str, Any]] = []
            quarantined: list[str] = []
            cold_boot_healed = False

            for attempt in range(2):
                self._terminate_audacity()
                self._sync_module_config()
                self._nr_boot_settings = self._read_nr_boot_settings()
                self._nr_profile_used = False
                self._ensure_pulseaudio()
                self._ensure_xvfb()
                quarantined.extend(
                    self._quarantine_or_purge_stale_state(
                        quarantine_unsaved=quarantine_unsaved,
                        purge_unsaved=purge_unsaved,
                    )
                )

                os.makedirs("/state/tmp", mode=0o700, exist_ok=True)
                self._aud_log_fp = open("/state/tmp/audacity_stdout.log", "w", encoding="utf-8")
                self._aud = subprocess.Popen(
                    ["audacity"],
                    env=self._x11_env(),
                    stdin=subprocess.DEVNULL,
                    stdout=self._aud_log_fp,
                    stderr=subprocess.STDOUT,
                )

                ready = False
                deadline = time.monotonic() + (90.0 if attempt == 0 else 45.0)
                while time.monotonic() < deadline:
                    if self._aud.poll() is not None:
                        raise RuntimeError(f"Audacity exited prematurely during boot (rc={self._aud.returncode})")
                    dismissed = self.dismiss_modals(reason="boot")
                    if dismissed:
                        boot_modals.extend(dismissed)
                        time.sleep(0.8)
                        continue
                    pipes_ok = os.path.exists(self.to_pipe_path) and os.path.exists(self.from_pipe_path)
                    tree = self._x11_tree()
                    main_ok = '"Audacity": ("audacity" "Audacity")' in tree
                    if pipes_ok and main_ok:
                        time.sleep(1.0)
                        late = self.dismiss_modals(reason="boot-late")
                        if late:
                            boot_modals.extend(late)
                            time.sleep(1.0)
                            continue
                        ready = True
                        break
                    time.sleep(0.35)

                if not ready:
                    self._terminate_audacity()
                    raise RuntimeError("Timed out waiting for headless Audacity 3.7.x pipes and main window")

                time.sleep(0.8)
                try:
                    self._open_pipes(timeout=8.0 if attempt == 0 else 15.0)
                    break
                except RuntimeError as exc:
                    # On brand-new cold boot (empty state), Audacity 3.7.x spawns a plugin-scanner
                    # child that exits mod-script-pipe's PipeServer thread after writing pluginregistry.cfg.
                    # Self-heal once by restarting cleanly now that pluginregistry.cfg is populated.
                    if attempt == 0 and "Errno 6" in str(exc):
                        cold_boot_healed = True
                        self._heal_count += 1
                        self._last_heal_at = time.time()
                        self.ledger.record_heal(
                            event_type="cold_boot_pipe_reattach",
                            title="Self-healed cold-boot mod-script-pipe after plugin scan",
                            detail="First-boot plugin scanner exited Audacity's PipeServer thread; restarted cleanly with populated pluginregistry.cfg.",
                            command="start",
                        )
                        continue
                    raise

            self._started_at = time.time()
            self.refresh_catalog()
            return {
                "ok": True,
                "mode": "headless",
                "pid": self._aud.pid if self._aud else None,
                "boot_s": round(time.monotonic() - t0, 2),
                "boot_modals_healed": len(boot_modals),
                "cold_boot_reattached": cold_boot_healed,
                "quarantined_unsaved": quarantined,
                "commands": len(self.commands_catalog),
                "menus": len(self.menus_catalog),
                "preferences": len(self.preferences_catalog),
            }

    def shutdown(self) -> None:
        with self._lock:
            self._terminate_audacity()
            self._cleanup_owned_nr_checkpoint(self._nr_checkpoint_dir)
            self._nr_checkpoint_dir = None
            if self._xvfb is not None:
                try:
                    self._xvfb.terminate()
                    self._xvfb.wait(timeout=3.0)
                except Exception:
                    try:
                        self._xvfb.kill()
                    except Exception:
                        pass
                self._xvfb = None

    def is_alive(self) -> bool:
        if self.mode == "local":
            return (
                self._to_fd is not None
                and self._from_fd is not None
                and os.path.exists(self.to_pipe_path)
                and os.path.exists(self.from_pipe_path)
            )
        return (
            self._aud is not None
            and self._aud.poll() is None
            and self._to_fd is not None
            and self._from_fd is not None
        )

    def _heal_restart(self, reason: str, reload_project: bool = True) -> dict[str, Any]:
        self._heal_count += 1
        self._last_heal_at = time.time()
        reloaded = None
        quarantined: list[str] = []
        if self.mode == "local":
            self._open_pipes(timeout=5.0)
            self.refresh_catalog()
        else:
            boot = self.start(quarantine_unsaved=True, purge_unsaved=False)
            quarantined = boot.get("quarantined_unsaved") or []
            if reload_project and self.active_project_path and os.path.isfile(self.active_project_path):
                try:
                    self._send_raw_once(
                        format_audacity_command("OpenProject2", {"Filename": self.active_project_path}),
                        timeout=30.0,
                        cmd_id="OpenProject2",
                    )
                    reloaded = self.active_project_path
                except Exception:
                    reloaded = None

        self.ledger.record_heal(
            event_type="crash_recovered",
            title=f"Auto-healed Audacity session ({reason})",
            detail=f"Restarted Audacity and reconnected mod-script-pipe after {reason}; quarantined_unsaved={len(quarantined)}",
            command="*",
            meta={"reloaded_project": bool(reloaded), "quarantined_count": len(quarantined)},
        )
        return {
            "healed": True,
            "reason": reason,
            "reloaded_project": reloaded,
            "quarantined_unsaved": quarantined,
        }

    def _drain_stale_input(self) -> None:
        if self._from_fd is None:
            return
        while True:
            r, _, _ = select.select([self._from_fd], [], [], 0.0)
            if not r:
                break
            try:
                chunk = os.read(self._from_fd, 65536)
                if not chunk:
                    break
            except BlockingIOError:
                break

    def _write_all_nonblocking(self, data: bytes, deadline: float, cmd_id: str) -> None:
        assert self._to_fd is not None
        view = memoryview(data)
        written = 0
        total = len(data)
        last_modal_check = time.monotonic() + 1.0
        while written < total:
            if self.mode == "headless" and self._aud is not None and self._aud.poll() is not None:
                raise BrokenPipeError(f"Audacity crashed during command write (rc={self._aud.returncode})")
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"Timed out writing command to Audacity FIFO ({written}/{total} bytes): {cmd_id}")
            _, w, _ = select.select([], [self._to_fd], [], min(0.25, rem))
            if w:
                try:
                    n = os.write(self._to_fd, view[written:])
                    if n <= 0:
                        raise BrokenPipeError("Zero-byte write to Audacity FIFO")
                    written += n
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        continue
                    raise
            elif self.mode == "headless" and time.monotonic() >= last_modal_check:
                self.dismiss_modals(reason=f"in-write:{cmd_id}")
                last_modal_check = time.monotonic() + 1.2

    def _send_raw_once(self, raw_cmd: str, timeout: float, cmd_id: str) -> dict[str, Any]:
        if not self.is_alive():
            raise BrokenPipeError("Audacity process or pipe is not alive")
        self._drain_stale_input()
        t0 = time.monotonic()
        deadline = t0 + timeout

        self._write_all_nonblocking((raw_cmd + "\n").encode("utf-8"), deadline, cmd_id)

        assert self._from_fd is not None
        buf = bytearray()
        last_modal_check = t0 + 1.0
        modals_healed: list[dict[str, Any]] = []

        while time.monotonic() < deadline:
            if self.mode == "headless" and self._aud is not None and self._aud.poll() is not None:
                raise BrokenPipeError(f"Audacity crashed mid-command (rc={self._aud.returncode})")
            wait_s = min(0.25, max(0.02, deadline - time.monotonic()))
            r, _, _ = select.select([self._from_fd], [], [], wait_s)
            if r:
                try:
                    chunk = os.read(self._from_fd, 65536)
                except BlockingIOError:
                    chunk = b""
                if chunk == b"":
                    raise EOFError("Audacity closed mod-script-pipe response FIFO")
                if len(buf) + len(chunk) > MAX_PIPE_RESPONSE_BYTES:
                    raise RuntimeError(f"Audacity pipe response exceeded {MAX_PIPE_RESPONSE_BYTES} byte limit")
                buf.extend(chunk)
                tail = bytes(buf[-256:])
                if PIPE_TERM_RE.search(tail):
                    if not tail.endswith(b"\n\n"):
                        r2, _, _ = select.select([self._from_fd], [], [], 0.05)
                        if r2:
                            try:
                                extra = os.read(self._from_fd, 4096)
                                if extra and len(buf) + len(extra) <= MAX_PIPE_RESPONSE_BYTES:
                                    buf.extend(extra)
                            except BlockingIOError:
                                pass
                    return self._parse_pipe_response(
                        buf.decode("utf-8", errors="replace"),
                        raw_cmd,
                        time.monotonic() - t0,
                        modals_healed,
                    )
            elif self.mode == "headless" and time.monotonic() >= last_modal_check:
                healed = self.dismiss_modals(reason=f"in-command:{cmd_id}")
                if healed:
                    modals_healed.extend(healed)
                last_modal_check = time.monotonic() + 1.2

        raise TimeoutError(f"Audacity command timed out after {timeout:.1f}s: {cmd_id}")

    @staticmethod
    def _parse_pipe_response(
        text: str,
        raw_cmd: str,
        elapsed_s: float,
        modals_healed: list[dict[str, Any]],
    ) -> dict[str, Any]:
        m = re.search(r"(?:^|\n)(BatchCommand finished: (OK|Failed!))[ \t]*\s*$", text)
        if m:
            payload = text[: m.start()].strip()
            status_line = m.group(1)
            ok = m.group(2) == "OK"
        else:
            payload = text.strip()
            status_line = "UNKNOWN"
            ok = False

        res: dict[str, Any] = {
            "ok": ok,
            "command": raw_cmd,
            "status": status_line,
            "output": payload,
            "elapsed_ms": round(elapsed_s * 1000.0, 1),
        }
        if modals_healed:
            res["modals_healed"] = modals_healed
        return res

    def send_command(
        self,
        command_id: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        allow_modal: bool = False,
        retry_on_heal: bool = True,
        is_trusted_nyquist_preset: bool = False,
    ) -> dict[str, Any]:
        """Thread-safe, policy-enforced, self-healing command execution over mod-script-pipe."""
        with self._lock:
            cid_raw = str(command_id).strip().rstrip(":")
            if not allow_modal and cid_raw in MODAL_BLOCKING_COMMANDS:
                raise ValueError(
                    f"Command {cid_raw!r} opens an interactive GUI modal dialog that blocks scripting. "
                    f"Hint: {MODAL_BLOCKING_COMMANDS[cid_raw]}."
                )

            cid, safe_params = enforce_command_policy(
                cid_raw,
                params,
                allow_create_parent=True,
                is_trusted_nyquist_preset=is_trusted_nyquist_preset,
            )
            raw_cmd = format_audacity_command(cid, safe_params)
            healed_info: dict[str, Any] | None = None

            if not self.is_alive():
                healed_info = self._heal_restart(reason="not-alive-before-command")

            try:
                res = self._send_raw_once(raw_cmd, timeout=timeout, cmd_id=cid)
            except (BrokenPipeError, EOFError, OSError, TimeoutError) as exc:
                healed_info = self._heal_restart(reason=f"{type(exc).__name__}:{cid}")
                # Only auto-retry safe/idempotent read commands after a mid-command crash or timeout
                # (when not-alive-before-command happened above, the command hasn't executed yet so retrying is safe)
                is_read_cmd = cid.startswith(("Get", "Help"))
                if retry_on_heal and is_read_cmd:
                    res = self._send_raw_once(raw_cmd, timeout=timeout, cmd_id=cid)
                else:
                    raise RuntimeError(
                        f"Command {cid!r} failed ({exc}); Audacity was auto-healed and restarted."
                    ) from exc

            self._commands_executed += 1
            if healed_info:
                res["self_healed"] = healed_info

            fn_key = next((k for k in safe_params if k.lower() == "filename"), None)
            if fn_key and safe_params.get(fn_key) and cid in ("OpenProject2", "SaveProject2"):
                recovered_modal = any(
                    "project recovered" in str(m.get("title", "")).lower()
                    for m in (res.get("modals_healed") or [])
                )
                if res["ok"] or recovered_modal:
                    self.active_project_path = str(safe_params[fn_key])
                    if recovered_modal and not res["ok"]:
                        res["ok"] = True
                        res["recovered_from_snapshot"] = True
                    if cid == "SaveProject2" and self._nr_checkpoint_dir:
                        saved_real = os.path.realpath(self.active_project_path)
                        chk_real = os.path.realpath(self._nr_checkpoint_dir)
                        try:
                            if os.path.commonpath([saved_real, chk_real]) != chk_real:
                                self.set_nr_checkpoint_dir(None)
                        except ValueError:
                            self.set_nr_checkpoint_dir(None)

            if cid.lower() == "noisereduction" and res["ok"]:
                self._nr_profile_used = True

            if not res["ok"]:
                # Record command ID and status only (avoid logging potentially sensitive argument payloads)
                self.ledger.record(
                    kind="error_pattern",
                    title=f"Command failed: {cid}",
                    detail=f"Command {cid} returned {res['status']}",
                    commands=[cid],
                    entry_id=f"err-{cid}".lower()[:80],
                    source="runtime",
                )
            return res

    def refresh_catalog(self) -> dict[str, int]:
        with self._lock:
            r_cmd = self._send_raw_once("GetInfo: Type=Commands Format=JSON", timeout=20.0, cmd_id="GetInfo")
            cmds = parse_audacity_json(r_cmd["output"]) or []
            self.commands_catalog = cmds if isinstance(cmds, list) else []
            self.commands_by_id = {c["id"]: c for c in self.commands_catalog if isinstance(c, dict) and "id" in c}

            r_menu = self._send_raw_once("GetInfo: Type=Menus Format=JSON", timeout=20.0, cmd_id="GetInfo")
            menus = parse_audacity_json(r_menu["output"]) or []
            self.menus_catalog = []
            self.menus_by_id = {}
            cur_path: list[str] = []
            if isinstance(menus, list):
                for m in menus:
                    if not isinstance(m, dict):
                        continue
                    d = int(m.get("depth", 0))
                    lbl = str(m.get("label", "")).replace("&", "")
                    cur_path = cur_path[:d] + [lbl]
                    rec = {
                        "id": m.get("id", ""),
                        "label": lbl,
                        "menu_path": " > ".join(cur_path),
                        "depth": d,
                        "flags": m.get("flags"),
                        "accel": m.get("accel", ""),
                    }
                    if rec["id"]:
                        self.menus_catalog.append(rec)
                        self.menus_by_id.setdefault(rec["id"], rec)

            r_pref = self._send_raw_once("GetInfo: Type=Preferences Format=JSON", timeout=15.0, cmd_id="GetInfo")
            prefs = parse_audacity_json(r_pref["output"]) or []
            self.preferences_catalog = prefs if isinstance(prefs, list) else []
            self.preferences_by_id = {
                p["id"]: p for p in self.preferences_catalog if isinstance(p, dict) and "id" in p
            }

            self._catalog_loaded = True
            return {
                "commands": len(self.commands_catalog),
                "menus": len(self.menus_catalog),
                "preferences": len(self.preferences_catalog),
            }

    def get_info(self, info_type: str) -> Any:
        res = self.send_command("GetInfo", {"Type": info_type, "Format": "JSON"}, timeout=20.0)
        if not res["ok"]:
            raise RuntimeError(f"GetInfo {info_type} failed: {res['output']}")
        return parse_audacity_json(res["output"])

    def capture_screenshot(self, out_path: str, crop_main: bool = True) -> dict[str, Any]:
        if self.mode != "headless":
            raise RuntimeError("Screenshot capture is only supported in headless container mode")
        safe_out = validate_path(out_path, allow_create_parent=True)
        with self._lock:
            if not self.is_alive():
                self._heal_restart(reason="not-alive-before-screenshot")
            env = self._x11_env()
            raw_tmp = "/state/tmp/audacity_screen_raw.png"
            r = subprocess.run(
                [
                    "ffmpeg", "-y", "-nostdin", "-v", "error", "-f", "x11grab",
                    "-video_size", "1600x960", "-i", env["DISPLAY"],
                    "-frames:v", "1", raw_tmp,
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if r.returncode != 0 or not os.path.exists(raw_tmp):
                raise RuntimeError(f"x11grab failed: {r.stderr.strip()}")

            geom = None
            tree = self._x11_tree()
            for line in tree.splitlines():
                m = re.search(
                    r'(0x[0-9a-f]+)\s+"([^"]+)":\s+\("audacity"\s+"Audacity"\)\s+(\d+)x(\d+)\+(-?\d+)\+(-?\d+)',
                    line,
                )
                if m and int(m.group(3)) >= 800 and int(m.group(4)) >= 450:
                    geom = {
                        "wid": m.group(1),
                        "title": m.group(2),
                        "w": int(m.group(3)),
                        "h": int(m.group(4)),
                        "x": max(0, int(m.group(5))),
                        "y": max(0, int(m.group(6))),
                    }
                    break

            from PIL import Image

            with Image.open(raw_tmp) as im:
                if crop_main and geom:
                    box = (
                        geom["x"],
                        geom["y"],
                        min(im.width, geom["x"] + geom["w"]),
                        min(im.height, geom["y"] + geom["h"]),
                    )
                    im = im.crop(box)
                im.save(safe_out)
                w_out, h_out = im.size

            return {
                "ok": True,
                "path": safe_out,
                "width": w_out,
                "height": h_out,
                "size_bytes": os.path.getsize(safe_out),
                "window": geom,
            }

    def is_plugin_id(self, plugin_id: str) -> bool:
        if not self._catalog_loaded:
            self.refresh_catalog()
        entry = self.commands_by_id.get(plugin_id.strip().rstrip(":"))
        return bool(entry and is_plugin_command_entry(entry))

    def search_catalog(
        self,
        query: str = "",
        kind: str = "all",
        offset: int = 0,
        limit: int = 40,
    ) -> dict[str, Any]:
        if not self._catalog_loaded:
            self.refresh_catalog()
        q = query.strip().lower()
        items: list[dict[str, Any]] = []

        if kind in ("all", "commands", "plugins"):
            for c in self.commands_catalog:
                cid = c.get("id", "")
                m_entry = self.menus_by_id.get(cid)
                is_plugin = is_plugin_command_entry(c)
                if kind == "plugins" and not is_plugin:
                    continue
                rec = {
                    "kind": "plugin" if is_plugin else "command",
                    "id": cid,
                    "param_count": len(c.get("params", [])),
                    "params": [p.get("key") for p in c.get("params", [])],
                    "menu_path": m_entry["menu_path"] if m_entry else "",
                }
                if not q or q in cid.lower() or q in rec["menu_path"].lower() or any(q in str(pk).lower() for pk in rec["params"]):
                    items.append(rec)

        if kind in ("all", "menus"):
            for m in self.menus_catalog:
                mid = m["id"]
                if mid in self.commands_by_id and kind == "all":
                    continue
                rec = {
                    "kind": "menu",
                    "id": mid,
                    "label": m["label"],
                    "menu_path": m["menu_path"],
                    "modal_guarded": mid in MODAL_BLOCKING_COMMANDS,
                }
                if not q or q in mid.lower() or q in m["menu_path"].lower() or q in m["label"].lower():
                    items.append(rec)

        if kind in ("all", "preferences"):
            for p in self.preferences_catalog:
                pid = str(p.get("id", ""))
                rec = {
                    "kind": "preference",
                    "id": pid,
                    "type": p.get("type"),
                    "default": p.get("default"),
                    "enum": p.get("enum"),
                }
                if not q or q in pid.lower() or q in str(p.get("prompt", "")).lower():
                    items.append(rec)

        total = len(items)
        page = items[max(0, offset) : max(0, offset) + max(1, min(limit, 200))]
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "returned": len(page),
            "counts": {
                "commands": len(self.commands_catalog),
                "menus": len(self.menus_catalog),
                "preferences": len(self.preferences_catalog),
            },
            "items": page,
        }

    def describe_command(self, command_id: str) -> dict[str, Any]:
        if not self._catalog_loaded:
            self.refresh_catalog()
        cid = command_id.strip().rstrip(":")
        cmd = self.commands_by_id.get(cid)
        menu = self.menus_by_id.get(cid)
        pref = self.preferences_by_id.get(cid)

        if not cmd and not menu and not pref:
            all_ids = list(self.commands_by_id.keys()) + list(self.menus_by_id.keys())
            suggestions = difflib.get_close_matches(cid, all_ids, n=8, cutoff=0.45)
            return {
                "found": False,
                "command_id": cid,
                "suggestions": suggestions,
                "learned_tips": self.ledger.tips_for(cid),
            }

        return {
            "found": True,
            "command_id": cid,
            "is_plugin": bool(cmd and is_plugin_command_entry(cmd)),
            "modal_guarded": cid in MODAL_BLOCKING_COMMANDS,
            "modal_hint": MODAL_BLOCKING_COMMANDS.get(cid),
            "command_schema": cmd,
            "menu_entry": menu,
            "preference_schema": pref,
            "learned_tips": self.ledger.tips_for(cid),
        }

    def list_recovered_unsaved(self) -> list[dict[str, Any]]:
        out = []
        rec_dir = _default_recovery_dir()
        if os.path.isdir(rec_dir):
            for fn in sorted(os.listdir(rec_dir), reverse=True):
                if fn.endswith(".aup3unsaved"):
                    p = os.path.join(rec_dir, fn)
                    if not os.path.islink(p) and os.path.isfile(p):
                        st = os.stat(p)
                        out.append({"path": p, "name": fn, "size_bytes": st.st_size, "mtime": int(st.st_mtime)})
        return out

    def status(self) -> dict[str, Any]:
        with self._lock:
            alive = self.is_alive()
            uptime_s = round(time.time() - self._started_at, 1) if (self._started_at and alive) else 0.0
            return {
                "alive": alive,
                "mode": self.mode,
                "audacity_pid": self._aud.pid if (self._aud and self._aud.poll() is None) else None,
                "xvfb_pid": self._xvfb.pid if (self._xvfb and self._xvfb.poll() is None) else None,
                "uptime_s": uptime_s,
                "commands_executed": self._commands_executed,
                "heal_restarts": self._heal_count,
                "modals_auto_healed": self._modal_heal_count,
                "active_project_path": self.active_project_path,
                "noise_reduction": {
                    "boot_settings": self._nr_boot_settings,
                    "profile_used": self._nr_profile_used,
                },
                "quarantined_unsaved": self.list_recovered_unsaved()[:10],
                "catalog": {
                    "loaded": self._catalog_loaded,
                    "commands": len(self.commands_catalog),
                    "menus": len(self.menus_catalog),
                    "preferences": len(self.preferences_catalog),
                },
                "allowed_roots": get_allowed_roots(),
                "ledger": self.ledger.stats(),
            }


class AudacityDaemonServer:
    """Single-owner Unix socket RPC server serializing whole MCP tool transactions atomically."""

    def __init__(self, engine: AudacityEngine, socket_path: str = DEFAULT_SOCKET_PATH) -> None:
        self.engine = engine
        self.socket_path = socket_path
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._txn_lock = threading.RLock()
        self._conn_sem = threading.BoundedSemaphore(MAX_DAEMON_CONNECTIONS)

    def _dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        op = req.get("op")
        args = req.get("args") or {}
        if not isinstance(args, dict):
            raise ValueError("Daemon args must be an object")
        if op == "ping":
            return {"ok": True, "alive": self.engine.is_alive()}
        if op == "status":
            return {"ok": True, "result": self.engine.status()}
        if op == "active_project":
            return {"ok": True, "result": self.engine.active_project_path}
        if op == "send":
            res = self.engine.send_command(
                args["command_id"],
                args.get("params"),
                timeout=max(1.0, min(300.0, float(args.get("timeout", 30.0)))),
                allow_modal=bool(args.get("allow_modal", False)),
                retry_on_heal=bool(args.get("retry_on_heal", True)),
                is_trusted_nyquist_preset=bool(args.get("is_trusted_nyquist_preset", False)),
            )
            return {"ok": True, "result": res}
        if op == "get_info":
            return {"ok": True, "result": self.engine.get_info(args["info_type"])}
        if op == "catalog":
            return {
                "ok": True,
                "result": self.engine.search_catalog(
                    query=args.get("query", ""),
                    kind=args.get("kind", "all"),
                    offset=int(args.get("offset", 0)),
                    limit=int(args.get("limit", 40)),
                ),
            }
        if op == "describe":
            return {"ok": True, "result": self.engine.describe_command(args["command_id"])}
        if op == "is_plugin":
            return {"ok": True, "result": self.engine.is_plugin_id(args["plugin_id"])}
        if op == "list_recovered":
            return {"ok": True, "result": self.engine.list_recovered_unsaved()}
        if op == "screenshot":
            return {
                "ok": True,
                "result": self.engine.capture_screenshot(
                    args["out_path"],
                    crop_main=bool(args.get("crop_main", True)),
                ),
            }
        if op == "restart":
            purge = bool(args.get("purge_unsaved", False)) and os.environ.get("AUDACITY_ALLOW_PURGE_UNSAVED", "0").strip() == "1"
            keep_dir = args.get("keep_nr_checkpoint_dir")
            try:
                res = self.engine.start(quarantine_unsaved=not purge, purge_unsaved=purge)
                self.engine.active_project_path = None
                return {"ok": True, "result": res}
            finally:
                self.engine.set_nr_checkpoint_dir(str(keep_dir) if keep_dir else None)
        if op == "set_nr_checkpoint":
            self.engine.set_nr_checkpoint_dir(args.get("dir"))
            return {"ok": True, "result": True}
        if op == "refresh_catalog":
            return {"ok": True, "result": self.engine.refresh_catalog()}
        if op == "ledger":
            act = args.get("action", "stats")
            if act == "stats":
                return {"ok": True, "result": self.engine.ledger.stats()}
            if act == "search":
                return {
                    "ok": True,
                    "result": self.engine.ledger.search(
                        query=args.get("query", ""),
                        kind=args.get("kind"),
                        limit=int(args.get("limit", 25)),
                    ),
                }
            if act == "record":
                rec = self.engine.ledger.record(
                    kind=args.get("kind", "recipe"),
                    title=args["title"],
                    detail=args["detail"],
                    commands=args.get("commands"),
                    remediation=args.get("remediation", ""),
                    source=args.get("source", "agent"),
                )
                return {"ok": True, "result": rec}
            raise ValueError(f"Unknown ledger action: {act}")
        raise ValueError(f"Unknown daemon op: {op}")

    @staticmethod
    def _read_line_with_deadline(
        conn: socket.socket,
        buf: bytearray,
        max_bytes: int,
        deadline: float,
    ) -> bytes | None:
        """Read one newline-terminated frame enforcing a hard monotonic wall-clock deadline (anti-slowloris)."""
        while True:
            nl = buf.find(b"\n")
            if nl != -1:
                if nl + 1 > max_bytes:
                    raise ValueError(f"Daemon request line exceeds {max_bytes} byte ceiling")
                line = bytes(buf[: nl + 1])
                del buf[: nl + 1]
                return line
            if len(buf) > max_bytes:
                raise ValueError(f"Daemon request line exceeds {max_bytes} byte ceiling")
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("Daemon read/transaction deadline exceeded")
            ready, _, _ = select.select([conn], [], [], min(1.0, rem))
            if not ready:
                continue
            chunk = conn.recv(65536)
            if not chunk:
                if not buf:
                    return None
                line = bytes(buf)
                buf.clear()
                return line
            buf.extend(chunk)

    def _handle_conn(self, conn: socket.socket, *, release_sem: bool = False) -> None:
        holds_txn = False
        txn_deadline = 0.0
        read_buf = bytearray()
        try:
            conn.setblocking(False)
            while True:
                now = time.monotonic()
                if holds_txn and now >= txn_deadline:
                    resp = {"ok": False, "error": "TimeoutError: Transaction exceeded maximum duration"}
                    conn.setblocking(True)
                    conn.settimeout(5.0)
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                    break
                read_deadline = txn_deadline if holds_txn else (now + 180.0)
                try:
                    line = self._read_line_with_deadline(conn, read_buf, MAX_SOCKET_LINE, read_deadline)
                except ValueError as exc:
                    resp = {"ok": False, "error": f"ValueError: {exc}"}
                    conn.setblocking(True)
                    conn.settimeout(5.0)
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                    break
                except TimeoutError as exc:
                    resp = {"ok": False, "error": f"TimeoutError: {exc}"}
                    conn.setblocking(True)
                    conn.settimeout(5.0)
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                    break
                if line is None:
                    break
                if holds_txn and time.monotonic() > txn_deadline:
                    resp = {"ok": False, "error": "TimeoutError: Transaction exceeded maximum duration"}
                    conn.setblocking(True)
                    conn.settimeout(5.0)
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                    break
                try:
                    req = json.loads(line.decode("utf-8"))
                    if not isinstance(req, dict):
                        raise ValueError("Request must be a JSON object")
                    op = req.get("op")
                    if op == "txn_begin":
                        if not holds_txn:
                            if not self._txn_lock.acquire(timeout=120.0):
                                raise TimeoutError("Timed out waiting for daemon transaction lock")
                            holds_txn = True
                            txn_deadline = time.monotonic() + MAX_TXN_SECONDS
                        resp = {"ok": True, "result": {"txn": "started"}}
                    elif op == "txn_end":
                        if holds_txn:
                            self._txn_lock.release()
                            holds_txn = False
                        resp = {"ok": True, "result": {"txn": "ended"}}
                    else:
                        if holds_txn:
                            resp = self._dispatch(req)
                        else:
                            if not self._txn_lock.acquire(timeout=120.0):
                                raise TimeoutError("Timed out waiting for daemon transaction lock")
                            try:
                                resp = self._dispatch(req)
                            finally:
                                self._txn_lock.release()
                except (json.JSONDecodeError, ValueError, RecursionError) as exc:
                    resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                except Exception as exc:
                    resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                payload = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
                conn.setblocking(True)
                conn.settimeout(30.0)
                conn.sendall(payload)
                conn.setblocking(False)
        except Exception:
            pass
        finally:
            if holds_txn:
                try:
                    self._txn_lock.release()
                except RuntimeError:
                    pass
            try:
                conn.close()
            except Exception:
                pass
            if release_sem:
                self._conn_sem.release()

    def serve_forever(self) -> None:
        sock_dir = os.path.dirname(self.socket_path)
        if sock_dir:
            _ensure_private_dir(sock_dir)
        if os.path.lexists(self.socket_path):
            st = os.lstat(self.socket_path)
            if not stat.S_ISSOCK(st.st_mode):
                raise PermissionError(f"Refusing to unlink non-socket path: {self.socket_path}")
            os.unlink(self.socket_path)

        boot = self.engine.start(quarantine_unsaved=True, purge_unsaved=False)
        print(f"[audacity-daemon] Ready: {json.dumps(boot)}", flush=True)

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            srv.bind(self.socket_path)
        finally:
            os.umask(old_umask)
        os.chmod(self.socket_path, 0o600)
        srv.listen(32)
        srv.settimeout(1.0)
        self._sock = srv

        def _sig(_signum: int, _frame: Any) -> None:
            self._stop.set()

        signal.signal(signal.SIGTERM, _sig)
        signal.signal(signal.SIGINT, _sig)

        try:
            while not self._stop.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                if not self._conn_sem.acquire(blocking=False):
                    try:
                        conn.sendall(b'{"ok": false, "error": "Daemon busy: too many concurrent connections"}\n')
                    except OSError:
                        pass
                    conn.close()
                    continue
                t = threading.Thread(target=self._handle_conn, args=(conn,), kwargs={"release_sem": True}, daemon=True)
                t.start()
        finally:
            srv.close()
            try:
                if os.path.lexists(self.socket_path) and stat.S_ISSOCK(os.lstat(self.socket_path).st_mode):
                    os.unlink(self.socket_path)
            except OSError:
                pass
            self.engine.shutdown()
            print("[audacity-daemon] Shutdown complete.", flush=True)


class DaemonClient:
    """Transactional client speaking to AudacityDaemonServer over Unix socket or lazy local flock engine."""

    def __init__(
        self,
        socket_path: str = DEFAULT_SOCKET_PATH,
        mode: str | None = None,
    ) -> None:
        self.mode = (mode or os.environ.get("AUDACITY_MODE", "daemon")).strip().lower()
        self.socket_path = socket_path
        self._local_engine: AudacityEngine | None = None
        self._local_server: AudacityDaemonServer | None = None
        self._local_started: bool = False
        self._txn_sock: socket.socket | None = None
        self._txn_file: Any = None
        self._txn_depth: int = 0
        self._local_flock_fd: int | None = None

        if self.mode == "local":
            self._local_engine = AudacityEngine(mode="local")
            self._local_server = AudacityDaemonServer(self._local_engine)
        elif self.mode == "direct":
            self._local_engine = AudacityEngine(mode="headless")
            self._local_server = AudacityDaemonServer(self._local_engine)

    def _ensure_local_started(self) -> None:
        if self._local_engine is not None and not self._local_started:
            self._local_engine.start()
            self._local_started = True

    @contextlib.contextmanager
    def _acquire_local_flock(self) -> Iterator[None]:
        if self._local_engine is None or self.mode != "local":
            yield
            return
        if self._local_flock_fd is not None:
            yield
            return
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
        fd = os.open(self._local_engine._local_lock_path, flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._local_flock_fd = fd
            yield
        finally:
            self._local_flock_fd = None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _connect_daemon_socket(self, timeout: float = 120.0) -> tuple[socket.socket, Any]:
        deadline = time.monotonic() + 120.0
        while not os.path.lexists(self.socket_path) and time.monotonic() < deadline:
            time.sleep(0.25)
        if not os.path.lexists(self.socket_path):
            raise RuntimeError(f"Audacity daemon socket not available at {self.socket_path}")
        st = os.lstat(self.socket_path)
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
            raise PermissionError(f"Unsafe daemon socket at {self.socket_path}")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(self.socket_path)
        return s, s.makefile("rwb")

    def _rpc_on_socket(self, sock_file: Any, op: str, args: dict[str, Any] | None) -> Any:
        payload = (json.dumps({"op": op, "args": args or {}}, ensure_ascii=False) + "\n").encode("utf-8")
        sock_file.write(payload)
        sock_file.flush()
        line = sock_file.readline(MAX_SOCKET_LINE + 1)
        if not line:
            raise RuntimeError("Audacity daemon closed connection unexpectedly")
        if len(line) > MAX_SOCKET_LINE:
            raise RuntimeError("Audacity daemon response exceeded 16 MiB ceiling")
        resp = json.loads(line.decode("utf-8"))
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error", "Unknown daemon error"))
        return resp.get("result")

    @contextlib.contextmanager
    def transaction(self, timeout: float = 180.0) -> Iterator[None]:
        if self._local_server is not None:
            with self._acquire_local_flock():
                yield
            return

        if self._txn_depth > 0:
            self._txn_depth += 1
            try:
                yield
            finally:
                self._txn_depth -= 1
            return

        sock, f = self._connect_daemon_socket(timeout=timeout)
        self._txn_sock = sock
        self._txn_file = f
        self._txn_depth = 1
        try:
            self._rpc_on_socket(f, "txn_begin", {})
            yield
        finally:
            try:
                self._rpc_on_socket(f, "txn_end", {})
            except Exception:
                pass
            self._txn_depth = 0
            self._txn_file = None
            self._txn_sock = None
            try:
                f.close()
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

    def call(self, op: str, args: dict[str, Any] | None = None, timeout: float = 120.0) -> Any:
        if self._local_server is not None:
            with self._acquire_local_flock():
                self._ensure_local_started()
                resp = self._local_server._dispatch({"op": op, "args": args or {}})
                if not resp.get("ok"):
                    raise RuntimeError(resp.get("error", "Unknown local engine error"))
                return resp.get("result")

        if self._txn_sock is not None and self._txn_file is not None:
            self._txn_sock.settimeout(timeout)
            return self._rpc_on_socket(self._txn_file, op, args)

        sock, f = self._connect_daemon_socket(timeout=timeout)
        try:
            return self._rpc_on_socket(f, op, args)
        finally:
            try:
                f.close()
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

    def send(
        self,
        command_id: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        allow_modal: bool = False,
        retry_on_heal: bool = True,
        is_trusted_nyquist_preset: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "send",
            {
                "command_id": command_id,
                "params": params or {},
                "timeout": timeout,
                "allow_modal": allow_modal,
                "retry_on_heal": retry_on_heal,
                "is_trusted_nyquist_preset": is_trusted_nyquist_preset,
            },
            timeout=timeout + 35.0,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Audacity 3.7.x Self-Healing MCP Daemon")
    parser.add_argument("--daemon", action="store_true", help="Run single-owner Unix socket daemon")
    parser.add_argument("--socket", default=DEFAULT_SOCKET_PATH, help="Unix socket path")
    args = parser.parse_args()
    if args.daemon:
        eng = AudacityEngine(mode="headless")
        AudacityDaemonServer(eng, socket_path=args.socket).serve_forever()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
