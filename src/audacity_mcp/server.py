#!/usr/bin/env python3
"""
Full-Feature 1:1 Audacity 3.7.x MCP Server (Stdlib JSON-RPC 2.0 over stdio).

Zero third-party Python runtime dependencies.
Provides 100% 1:1 Audacity parity via:
  - 21 strictly-typed domain tools covering every Audacity functional pillar
  - 4 live-introspected universal tools (audacity_catalog, audacity_help, audacity_exec, audacity_batch)
  - 1 persistent self-learning ledger tool (audacity_learn)
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import wave
from typing import Any

from . import __version__
from .aup3_inspector import inspect_aup3
from .engine import (
    CONFIG_DIR,
    MODAL_BLOCKING_COMMANDS,
    DaemonClient,
    _default_config_dir,
    _default_tmp_work_dir,
    _ensure_private_dir,
    enforce_command_policy,
    format_audacity_command,
    normalize_nyquist_code,
    validate_nyquist_code,
    validate_path,
)

MCP_VERSION = "2024-11-05"
SERVER_NAME = "audacity-mcp"
SERVER_VERSION = __version__

MAX_MCP_LINE_BYTES = 4 * 1024 * 1024  # 4 MiB exact byte ceiling per incoming JSON-RPC request
MAX_BATCH_LABELS = 500
MAX_ENVELOPE_POINTS = 500
MAX_MACRO_STEPS = 200
MAX_LABEL_TXT_BYTES = 5 * 1024 * 1024
MAX_MACRO_TXT_BYTES = 256 * 1024

TMP_WORK_DIR = _default_tmp_work_dir()
MACROS_DIR = os.path.join(CONFIG_DIR, "Macros")
SAFE_MACRO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SAFE_BITRATE_RE = re.compile(r"^[1-9]\d{1,5}[kKmM]?$")
SAFE_META_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_ -]{0,31}$")
VALID_BIT_DEPTHS = frozenset({"16", "24", "32f"})
VALID_EXPORT_EXTS = frozenset({"wav", "flac", "mp3", "ogg", "opus", "m4a", "aac", "aif", "aiff"})
BLOCKED_IMPORT_PLAYLIST_EXTS = frozenset({"m3u", "m3u8", "pls", "mpd", "sdp", "concat", "txt", "cue", "asx", "xspf"})
BLOCKED_MEDIA_FORMATS = frozenset({"hls", "applehttp", "concat", "dash", "sdp", "tty", "image2", "pipe", "crypto", "subfile", "rtp", "rtsp"})
ALLOWED_MEDIA_FORMATS = frozenset({
    "wav", "flac", "mp3", "ogg", "opus", "mov", "mp4", "m4a", "3gp", "3g2", "mj2",
    "matroska", "webm", "aiff", "caf", "asf", "mpeg", "mpegts", "avi", "amr",
    "wv", "ape", "au", "ac3", "eac3", "dts", "alaw", "mulaw", "s16le", "s24le", "f32le", "aac",
})

NYQUIST_PRESETS: dict[str, dict[str, str]] = {
    "mid_side_vocal_remove": {
        "description": "Remove center-panned mono content (vocals) from a stereo track via L - R phase cancellation.",
        "code": "(if (arrayp *track*) (vector (diff (aref *track* 0) (aref *track* 1)) (diff (aref *track* 1) (aref *track* 0))) *track*)",
    },
    "mid_side_center_isolate": {
        "description": "Sum stereo track to center mid signal (0.5 * (L + R)).",
        "code": "(if (arrayp *track*) (let ((m (mult 0.5 (sum (aref *track* 0) (aref *track* 1))))) (vector m m)) *track*)",
    },
    "dc_offset_remove": {
        "description": "High-pass at 20 Hz (1st-order) to remove DC offset cleanly in Nyquist.",
        "code": "(hp *track* 20)",
    },
    "soft_clip_tanh": {
        "description": "Smooth analog-style soft saturation using hyperbolic tangent wave-shaping.",
        "code": "(defun softclip (sig) (let ((e (s-exp (mult 2.0 sig)))) (mult (sum e -1.0) (recip (sum e 1.0))))) (multichan-expand #'softclip *track*)",
    },
    "stereo_width": {
        "description": "Widen stereo image by 1.35x on the Side (L-R) channel.",
        "code": "(if (arrayp *track*) (let* ((l (aref *track* 0)) (r (aref *track* 1)) (m (mult 0.5 (sum l r))) (s (mult 0.675 (diff l r)))) (vector (sum m s) (diff m s))) *track*)",
    },
    "half_gain": {
        "description": "Attenuate selected audio by -6.02 dB (0.5 linear gain).",
        "code": "(mult *track* 0.5)",
    },
}

BUILTIN_MACROS: dict[str, list[dict[str, Any]]] = {
    "podcast_voice_master": [
        {"command": "SelectAll", "params": {}},
        {"command": "High-passFilter", "params": {"FREQUENCY": 80, "ROLLOFF": "dB24"}},
        {"command": "Compressor", "params": {"thresholdDb": -18, "compressionRatio": 3.5, "attackMs": 15, "releaseMs": 140, "kneeWidthDb": 6, "makeupGainDb": 0}},
        {"command": "LoudnessNormalization", "params": {"NormalizeTo": 0, "LUFSLevel": -16, "DualMono": True}},
        {"command": "Limiter", "params": {"thresholdDb": -1.5, "makeupTargetDb": -1.0, "kneeWidthDb": 2, "releaseMs": 30}},
    ],
    "clean_narration_lufs16": [
        {"command": "SelectAll", "params": {}},
        {"command": "Normalize", "params": {"PeakLevel": -3.0, "RemoveDcOffset": True, "ApplyVolume": True}},
        {"command": "High-passFilter", "params": {"FREQUENCY": 75, "ROLLOFF": "dB24"}},
        {"command": "LoudnessNormalization", "params": {"NormalizeTo": 0, "LUFSLevel": -16, "DualMono": True}},
        {"command": "Limiter", "params": {"thresholdDb": -1.2, "makeupTargetDb": -1.0}},
    ],
    "trim_and_fade": [
        {"command": "SelectAll", "params": {}},
        {"command": "TruncateSilence", "params": {"Threshold": -35, "Action": "Truncate Detected Silence", "Minimum": 0.7, "Truncate": 0.35}},
        {"command": "SelectTime", "params": {"Start": 0, "End": 0.08, "RelativeTo": "ProjectStart"}},
        {"command": "FadeIn", "params": {}},
        {"command": "SelectTime", "params": {"Start": -0.15, "End": 0, "RelativeTo": "ProjectEnd"}},
        {"command": "FadeOut", "params": {}},
    ],
}


# ---------------------------------------------------------------------------
# Tool Definitions (26 tools -> 100% 1:1 Audacity 3.7.x Parity)
# ---------------------------------------------------------------------------

TOOLS: list[dict[str, Any]] = [
    {
        "name": "audacity_status",
        "description": "Check live Audacity 3.7.x engine health, uptime, PID, live command/menu/preference counts, active project path, quarantined recovery DBs, allowed roots, and self-healing statistics.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "audacity_screenshot",
        "description": "Capture a live X11 PNG screenshot of headless Audacity (tracks, waveforms, labels, selection, meters) for visual inspection.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Output PNG path inside allowed roots (default: /work/audacity_screenshot.png)"},
                "crop_main": {"type": "boolean", "description": "Crop tightly to the main Audacity window (default: true)", "default": True},
            },
        },
    },
    {
        "name": "audacity_project",
        "description": "Manage Audacity projects & history: new, open (.aup3), save (.aup3), backup_copy (.aup3), undo, redo, set_project (sample rate/name), aup3_inspect (read-only SQLite 3 inspection), list_recovered (quarantined .aup3unsaved files), or restart.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["new", "open", "save", "backup_copy", "undo", "redo", "set_project", "aup3_inspect", "list_recovered", "restart"],
                },
                "path": {"type": "string", "description": "Path to .aup3 file (for open, save, backup_copy, aup3_inspect)"},
                "rate": {"type": "number", "description": "Project sample rate in Hz (8000..384000) for set_project"},
                "name": {"type": "string", "description": "Project name for set_project"},
                "add_to_history": {"type": "boolean", "default": False},
                "integrity_check": {"type": "boolean", "default": True, "description": "Run SQLite PRAGMA quick_check in aup3_inspect"},
                "purge_unsaved": {"type": "boolean", "default": False, "description": "If true on restart AND host env AUDACITY_ALLOW_PURGE_UNSAVED=1, delete instead of quarantining unsaved DBs"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "audacity_import",
        "description": "Import an audio file (WAV, FLAC, MP3, OGG, M4A, Opus, AIFF, etc.) into the current Audacity project. Optional clear_first removes existing tracks; optional auto_ffmpeg transcodes exotic/video containers cleanly before Import2.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to audio/video file inside allowed roots"},
                "clear_first": {"type": "boolean", "default": False},
                "auto_ffmpeg": {"type": "boolean", "default": True},
                "select_all": {"type": "boolean", "default": True},
            },
            "required": ["path"],
        },
    },
    {
        "name": "audacity_export",
        "description": "Export audio from Audacity with automatic ffprobe verification. Supports WAV (16/24/32-bit), FLAC, MP3, OGG, Opus, M4A/AAC, AIFF; single file, selection, multiple_by_labels, or multiple_by_tracks (all non-modal).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Output audio file path (or output directory for multiple_by_labels / multiple_by_tracks)"},
                "mode": {"type": "string", "enum": ["single", "selection", "multiple_by_labels", "multiple_by_tracks"], "default": "single"},
                "format": {"type": "string", "enum": ["wav", "flac", "mp3", "ogg", "opus", "m4a", "aiff"], "default": "wav"},
                "channels": {"type": "integer", "minimum": 1, "maximum": 8, "default": 2},
                "sample_rate": {"type": "integer", "minimum": 8000, "maximum": 384000},
                "bit_depth": {"type": "string", "enum": ["16", "24", "32f"]},
                "bitrate": {"type": "string", "description": "Lossy bitrate such as '192k' or '320k'"},
                "metadata": {"type": "object", "description": "Optional metadata tags (title, artist, album, comment)"},
                "start": {"type": "number"},
                "end": {"type": "number"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "audacity_inspect",
        "description": "Inspect live Audacity project state (tracks, clips, labels, envelopes, selection, boxes, or all) with optional non-modal broadcast acoustic metering (EBU R128 LUFS, LRA, True Peak dBTP, RMS dB, Peak dBFS, DC offset, silence map).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "what": {"type": "string", "enum": ["all", "tracks", "clips", "labels", "envelopes", "selection", "boxes"], "default": "all"},
                "waveform_stats": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "audacity_select",
        "description": "Precision selection of time ranges, tracks, spectral frequency bands, clips, zero-crossings, or saved selection states.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "range", "all", "none", "tracks", "frequencies", "zero_crossings",
                        "track_start_to_end", "cursor_to_end", "start_to_cursor",
                        "save", "restore", "prev_clip", "next_clip", "toggle_spectral",
                    ],
                    "default": "range",
                },
                "start": {"type": "number"},
                "end": {"type": "number"},
                "relative_to": {
                    "type": "string",
                    "enum": ["ProjectStart", "Project", "ProjectEnd", "SelectionStart", "Selection", "SelectionEnd"],
                    "default": "ProjectStart",
                },
                "track": {"type": "integer"},
                "track_count": {"type": "integer", "default": 1},
                "mode": {"type": "string", "enum": ["Set", "Add", "Remove"], "default": "Set"},
                "low_hz": {"type": "number"},
                "high_hz": {"type": "number"},
            },
        },
    },
    {
        "name": "audacity_track",
        "description": "Create, configure, mix, sort, or remove tracks: new_mono, new_stereo, new_label, new_time, set (name, mute, solo, volume/volume_db, pan, selected, focused, height, display, scale, color, spectral_selection), remove, duplicate, mix_and_render, mix_to_new_track, stereo_to_mono, mute_all, unmute_all, sort_by_time, sort_by_name, sync_lock.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "new_mono", "new_stereo", "new_label", "new_time", "set", "remove",
                        "duplicate", "mix_and_render", "mix_to_new_track", "stereo_to_mono",
                        "mute_all", "unmute_all", "sort_by_time", "sort_by_name", "sync_lock",
                    ],
                },
                "track": {"type": "integer"},
                "track_count": {"type": "integer", "default": 1},
                "name": {"type": "string"},
                "mute": {"type": "boolean"},
                "solo": {"type": "boolean"},
                "volume": {"type": "number"},
                "volume_db": {"type": "number"},
                "pan": {"type": "number"},
                "selected": {"type": "boolean"},
                "focused": {"type": "boolean"},
                "height": {"type": "integer"},
                "display": {"type": "string", "enum": ["Waveform", "Spectrogram", "Multiview"]},
                "scale": {"type": "string", "enum": ["Linear", "dB", "LinearDB"]},
                "color": {"type": "string", "enum": ["Color0", "Color1", "Color2", "Color3"]},
                "spectral_selection": {"type": "boolean"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "audacity_edit",
        "description": "Timeline and clip editing: cut, copy, paste, delete, split, split_cut, split_delete, split_new, join, disjoin_silences, silence, trim, duplicate, set_clip, and track alignment.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "cut", "copy", "paste", "delete", "split", "split_cut", "split_delete",
                        "split_new", "join", "disjoin_silences", "silence", "trim", "duplicate",
                        "set_clip", "align_end_to_end", "align_together", "align_start_to_zero",
                        "align_start_to_sel_start", "align_start_to_sel_end",
                        "align_end_to_sel_start", "align_end_to_sel_end",
                    ],
                },
                "start": {"type": "number"},
                "end": {"type": "number"},
                "track": {"type": "integer"},
                "track_count": {"type": "integer", "default": 1},
                "clip_at": {"type": "number"},
                "clip_start": {"type": "number"},
                "clip_color": {"type": "string", "enum": ["Color0", "Color1", "Color2", "Color3"]},
            },
            "required": ["action"],
        },
    },
    {
        "name": "audacity_envelope",
        "description": "Volume automation envelopes and fades: set_point, set_points (batch), delete_point, fade_in, fade_out, studio_fade_out, crossfade_clips, crossfade_tracks, adjustable_fade.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "set_point", "set_points", "delete_point",
                        "fade_in", "fade_out", "studio_fade_out",
                        "crossfade_clips", "crossfade_tracks", "adjustable_fade",
                    ],
                },
                "time": {"type": "number"},
                "value": {"type": "number"},
                "points": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"time": {"type": "number"}, "value": {"type": "number"}},
                        "required": ["time", "value"],
                    },
                },
                "start": {"type": "number"},
                "end": {"type": "number"},
                "track": {"type": "integer"},
                "track_count": {"type": "integer", "default": 1},
                "fade_type": {"type": "string"},
                "curve": {"type": "number"},
                "units": {"type": "string", "enum": ["Percent", "dB"], "default": "Percent"},
                "gain0": {"type": "number"},
                "gain1": {"type": "number"},
                "preset": {"type": "string"},
                "direction": {"type": "string", "enum": ["Automatic", "OutIn", "InOut"], "default": "Automatic"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "audacity_label",
        "description": "Manage labels & labeled-audio editing (100% non-modal): add, batch_add, set, label_sounds, regular_interval, export_txt, import_txt, cut_labels, delete_labels, split_labels, silence_labels, join_labels.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "add", "batch_add", "set", "label_sounds", "regular_interval",
                        "export_txt", "import_txt",
                        "cut_labels", "delete_labels", "split_labels", "silence_labels", "join_labels",
                    ],
                },
                "start": {"type": "number"},
                "end": {"type": "number"},
                "text": {"type": "string"},
                "label_index": {"type": "integer"},
                "labels": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "start": {"type": "number"},
                            "end": {"type": "number"},
                            "text": {"type": "string"},
                        },
                        "required": ["start", "text"],
                    },
                },
                "path": {"type": "string"},
                "threshold_db": {"type": "number", "default": -30.0},
                "measurement": {"type": "string", "enum": ["peak", "avg", "rms"], "default": "rms"},
                "min_silence_s": {"type": "number", "default": 0.5},
                "min_sound_s": {"type": "number", "default": 0.5},
                "label_type": {"type": "string", "enum": ["before", "after", "around", "between"], "default": "between"},
                "interval_s": {"type": "number", "default": 10.0},
                "total_num": {"type": "integer", "default": 0},
                "region_s": {"type": "number", "default": 0.0},
            },
            "required": ["action"],
        },
    },
    {
        "name": "audacity_dynamics",
        "description": "Exact Audacity 3.7.x volume & dynamics processing: amplify, normalize, loudness_normalize (EBU R128 LUFS or RMS), compressor (modern 3.7), legacy_compressor, limiter (modern 3.7), legacy_limiter, auto_duck, noise_gate.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "effect": {
                    "type": "string",
                    "enum": [
                        "amplify", "normalize", "loudness_normalize",
                        "compressor", "legacy_compressor",
                        "limiter", "legacy_limiter",
                        "auto_duck", "noise_gate",
                    ],
                },
                "start": {"type": "number"},
                "end": {"type": "number"},
                "track": {"type": "integer"},
                "track_count": {"type": "integer", "default": 1},
                "auto_select": {"type": "boolean", "default": True},
                "gain_db": {"type": "number"},
                "ratio": {"type": "number"},
                "allow_clipping": {"type": "boolean", "default": False},
                "peak_db": {"type": "number", "default": -1.0},
                "remove_dc": {"type": "boolean", "default": True},
                "stereo_independent": {"type": "boolean", "default": False},
                "lufs_level": {"type": "number", "default": -16.0},
                "rms_level": {"type": "number", "default": -20.0},
                "normalize_to": {"type": "string", "enum": ["lufs", "rms"], "default": "lufs"},
                "dual_mono": {"type": "boolean", "default": True},
                "threshold_db": {"type": "number"},
                "makeup_gain_db": {"type": "number"},
                "makeup_target_db": {"type": "number"},
                "knee_width_db": {"type": "number"},
                "compression_ratio": {"type": "number"},
                "lookahead_ms": {"type": "number"},
                "attack_ms": {"type": "number"},
                "release_ms": {"type": "number"},
                "hold_ms": {"type": "number"},
                "noise_floor_db": {"type": "number"},
                "level_reduction_db": {"type": "number"},
                "gate_freq_hz": {"type": "number"},
                "duck_amount_db": {"type": "number"},
                "outer_fade_down_s": {"type": "number"},
                "outer_fade_up_s": {"type": "number"},
                "maximum_pause_s": {"type": "number"},
                "limiter_type": {"type": "string", "enum": ["SoftLimit", "HardLimit", "SoftClip", "HardClip"]},
            },
            "required": ["effect"],
        },
    },
    {
        "name": "audacity_eq_filter",
        "description": "EQ, filtering, and spectral editing: filter_curve (arbitrary [{freq, db}] points), graphic_eq, bass_and_treble, high_pass, low_pass, notch, shelf, classic_filters (Nth-order Butterworth via Nyquist DSP), wahwah, spectral_delete, spectral_parametric_eq, spectral_shelves, spectral_multi.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "effect": {
                    "type": "string",
                    "enum": [
                        "filter_curve", "graphic_eq", "bass_and_treble",
                        "high_pass", "low_pass", "notch", "shelf",
                        "classic_filters", "wahwah",
                        "spectral_delete", "spectral_parametric_eq",
                        "spectral_shelves", "spectral_multi",
                    ],
                },
                "start": {"type": "number"},
                "end": {"type": "number"},
                "track": {"type": "integer"},
                "track_count": {"type": "integer", "default": 1},
                "auto_select": {"type": "boolean", "default": True},
                "points": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"freq": {"type": "number"}, "db": {"type": "number"}},
                        "required": ["freq", "db"],
                    },
                },
                "filter_length": {"type": "integer", "default": 8191},
                "interpolation_method": {"type": "string", "enum": ["B-spline", "Cosine", "Cubic"], "default": "B-spline"},
                "frequency": {"type": "number"},
                "rolloff": {"type": "string", "enum": ["dB6", "dB12", "dB24", "dB36", "dB48"], "default": "dB24"},
                "q": {"type": "number", "default": 1.0},
                "bass_db": {"type": "number", "default": 0.0},
                "treble_db": {"type": "number", "default": 0.0},
                "gain_db": {"type": "number", "default": 0.0},
                "shelf_type": {"type": "string", "enum": ["Low", "High"], "default": "High"},
                "classic_type": {"type": "string", "enum": ["Butterworth"], "default": "Butterworth"},
                "classic_subtype": {"type": "string", "enum": ["Lowpass", "Highpass"], "default": "Lowpass"},
                "order": {"type": "integer", "minimum": 1, "maximum": 10, "default": 4},
                "low_hz": {"type": "number"},
                "high_hz": {"type": "number"},
                "control_gain_db": {"type": "number", "default": -12.0},
                "depth": {"type": "integer"},
                "resonance": {"type": "number"},
                "offset": {"type": "integer"},
            },
            "required": ["effect"],
        },
    },
    {
        "name": "audacity_time_pitch",
        "description": "Time, pitch, silence, and waveform transforms: change_speed_and_pitch, change_pitch, change_tempo, sliding_stretch, paulstretch, reverse, invert, truncate_silence, repeat.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "effect": {
                    "type": "string",
                    "enum": [
                        "change_speed_and_pitch", "change_pitch", "change_tempo",
                        "sliding_stretch", "paulstretch", "reverse", "invert",
                        "truncate_silence", "repeat",
                    ],
                },
                "start": {"type": "number"},
                "end": {"type": "number"},
                "track": {"type": "integer"},
                "track_count": {"type": "integer", "default": 1},
                "auto_select": {"type": "boolean", "default": True},
                "percentage": {"type": "number"},
                "semitones": {"type": "number"},
                "sbsms": {"type": "boolean", "default": True},
                "rate_start_pct": {"type": "number", "default": 0.0},
                "rate_end_pct": {"type": "number", "default": 0.0},
                "pitch_start_semitones": {"type": "number", "default": 0.0},
                "pitch_end_semitones": {"type": "number", "default": 0.0},
                "stretch_factor": {"type": "number", "default": 4.0},
                "time_resolution": {"type": "number", "default": 0.25},
                "threshold_db": {"type": "number", "default": -30.0},
                "truncate_action": {"type": "string", "enum": ["Truncate Detected Silence", "Compress Excess Silence"], "default": "Truncate Detected Silence"},
                "min_silence_s": {"type": "number", "default": 0.5},
                "truncate_to_s": {"type": "number", "default": 0.25},
                "compress_pct": {"type": "number", "default": 50.0},
                "independent": {"type": "boolean", "default": False},
                "count": {"type": "integer", "minimum": 1, "maximum": 100, "default": 1},
            },
            "required": ["effect"],
        },
    },
    {
        "name": "audacity_repair_fx",
        "description": "Restoration & creative effects: noise_reduction (automated 2-pass profile capture + reduction), click_removal, repair (<=128 samples), clip_fix, reverb, delay, echo, phaser, distortion, tremolo, vocoder.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "effect": {
                    "type": "string",
                    "enum": [
                        "noise_reduction", "click_removal", "repair", "clip_fix",
                        "reverb", "delay", "echo", "phaser", "distortion", "tremolo", "vocoder",
                    ],
                },
                "start": {"type": "number"},
                "end": {"type": "number"},
                "track": {"type": "integer"},
                "track_count": {"type": "integer", "default": 1},
                "auto_select": {"type": "boolean", "default": True},
                "noise_start": {"type": "number"},
                "noise_end": {"type": "number"},
                "noise_gain_db": {"type": "number", "default": 12.0},
                "sensitivity": {"type": "number", "default": 6.0},
                "freq_smoothing": {"type": "integer", "default": 3},
                "reload_if_needed": {"type": "boolean", "default": True, "description": "In headless mode, checkpoint-save and restart Audacity when NoiseReduction Gain/Sensitivity/FreqSmoothing changed or a prior profile is cached so Audacity 3.7.x loads exact settings"},
                "threshold": {"type": "number"},
                "width": {"type": "integer"},
                "gain_db": {"type": "number"},
                "room_size": {"type": "number", "default": 50.0},
                "pre_delay_ms": {"type": "number", "default": 10.0},
                "reverberance": {"type": "number", "default": 45.0},
                "hf_damping": {"type": "number", "default": 50.0},
                "tone_low": {"type": "number", "default": 100.0},
                "tone_high": {"type": "number", "default": 100.0},
                "wet_gain_db": {"type": "number", "default": -3.0},
                "dry_gain_db": {"type": "number", "default": 0.0},
                "stereo_width": {"type": "number", "default": 100.0},
                "wet_only": {"type": "boolean", "default": False},
                "delay_s": {"type": "number", "default": 0.25},
                "decay": {"type": "number", "default": 0.4},
                "delay_type": {"type": "string", "enum": ["Regular", "BouncingBall", "ReverseBouncingBall"], "default": "Regular"},
                "dgain_db": {"type": "number", "default": -6.0},
                "repeats": {"type": "integer", "default": 4},
                "stages": {"type": "integer", "default": 4},
                "dry_wet": {"type": "integer", "default": 128},
                "freq_hz": {"type": "number", "default": 0.5},
                "phase_deg": {"type": "number", "default": 0.0},
                "depth": {"type": "integer", "default": 100},
                "feedback": {"type": "integer", "default": 0},
                "wave": {"type": "string", "enum": ["Sine", "Triangle", "Sawtooth", "InverseSawtooth", "Square"], "default": "Sine"},
                "wet_pct": {"type": "integer", "default": 50},
                "distortion_type": {"type": "string", "default": "Soft Clipping"},
                "param1": {"type": "number", "default": 50.0},
                "param2": {"type": "number", "default": 50.0},
            },
            "required": ["effect"],
        },
    },
    {
        "name": "audacity_generate",
        "description": "Generate synthesized audio onto a new or existing track: tone, chirp, noise (White/Pink/Brownian), dtmf, pluck, rhythm_track, risset_drum, silence.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "generator": {
                    "type": "string",
                    "enum": ["tone", "chirp", "noise", "dtmf", "pluck", "rhythm_track", "risset_drum", "silence"],
                },
                "start": {"type": "number", "default": 0.0},
                "duration": {"type": "number", "default": 2.0},
                "new_track": {"type": "boolean", "default": False},
                "stereo": {"type": "boolean", "default": False},
                "track": {"type": "integer"},
                "frequency": {"type": "number", "default": 440.0},
                "end_frequency": {"type": "number", "default": 1320.0},
                "amplitude": {"type": "number", "default": 0.5},
                "end_amplitude": {"type": "number", "default": 0.1},
                "waveform": {"type": "string", "enum": ["Sine", "Square", "Sawtooth", "Square, no alias", "Triangle"], "default": "Sine"},
                "interpolation": {"type": "string", "enum": ["Linear", "Logarithmic"], "default": "Linear"},
                "noise_type": {"type": "string", "enum": ["White", "Pink", "Brownian"], "default": "White"},
                "sequence": {"type": "string", "default": "1234567890"},
                "duty_cycle": {"type": "number", "default": 55.0},
                "pitch_midi": {"type": "integer", "default": 60},
                "fade": {"type": "string", "enum": ["Abrupt", "Gradual"], "default": "Abrupt"},
                "tempo_bpm": {"type": "number", "default": 120.0},
                "timesig": {"type": "integer", "default": 4},
                "bars": {"type": "integer", "default": 4},
                "click_type": {"type": "string", "default": "Metronome"},
            },
            "required": ["generator"],
        },
    },
    {
        "name": "audacity_analyze",
        "description": "Non-modal acoustic & structural audio analyzers: measure_audio (broadcast EBU R128 LUFS, LRA, True Peak dBTP, RMS dB, Peak dBFS, DC offset, clipped samples, silence intervals on project or any file), find_clipping, label_sounds, beat_finder, sample_data_export, compare_audio.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "analyzer": {
                    "type": "string",
                    "enum": ["measure_audio", "find_clipping", "label_sounds", "beat_finder", "sample_data_export", "compare_audio"],
                },
                "path": {"type": "string"},
                "start": {"type": "number"},
                "end": {"type": "number"},
                "track": {"type": "integer"},
                "silence_threshold_db": {"type": "number", "default": -45.0},
                "silence_min_s": {"type": "number", "default": 0.35},
                "duty_cycle_start": {"type": "integer", "default": 3},
                "duty_cycle_end": {"type": "integer", "default": 3},
                "threshold": {"type": "number", "default": 65},
                "out_path": {"type": "string"},
                "sample_count": {"type": "integer", "default": 100},
                "units": {"type": "string", "enum": ["dB", "Linear"], "default": "dB"},
            },
            "required": ["analyzer"],
        },
    },
    {
        "name": "audacity_nyquist",
        "description": "Execute pure Nyquist Lisp DSP scripts (Version 4) inside Audacity with Lisp-aware comment stripping and host-enforced security sandbox, or run built-in DSP presets (mid_side_vocal_remove, mid_side_center_isolate, dc_offset_remove, soft_clip_tanh, stereo_width, half_gain).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Nyquist Lisp DSP expression (e.g. '(mult *track* 0.5)')"},
                "preset": {"type": "string", "enum": list(NYQUIST_PRESETS.keys())},
                "list_presets": {"type": "boolean", "default": False},
                "version": {"type": "integer", "default": 4},
                "start": {"type": "number"},
                "end": {"type": "number"},
                "track": {"type": "integer"},
                "track_count": {"type": "integer", "default": 1},
                "auto_select": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "audacity_plugin",
        "description": "Discover, inspect, and apply external LV2 and LADSPA studio plugins (LSP, ZamAudio, Calf, SWH, TAP): action='list', 'describe', or 'apply'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "describe", "apply"]},
                "query": {"type": "string"},
                "plugin_id": {"type": "string"},
                "params": {"type": "object"},
                "start": {"type": "number"},
                "end": {"type": "number"},
                "track": {"type": "integer"},
                "track_count": {"type": "integer", "default": 1},
                "auto_select": {"type": "boolean", "default": True},
                "limit": {"type": "integer", "default": 40},
                "offset": {"type": "integer", "default": 0},
            },
            "required": ["action"],
        },
    },
    {
        "name": "audacity_macro",
        "description": "List, inspect, create, delete, or run reusable Audacity Macros (including built-in presets podcast_voice_master, clean_narration_lufs16, trim_and_fade).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "get", "save", "run", "delete"]},
                "name": {"type": "string"},
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string"},
                            "params": {"type": "object"},
                        },
                        "required": ["command"],
                    },
                },
                "stop_on_error": {"type": "boolean", "default": True},
                "rollback_on_error": {"type": "boolean", "default": False},
            },
            "required": ["action"],
        },
    },
    {
        "name": "audacity_preferences",
        "description": "Read or safely update Audacity preferences live: action='list' (all live introspected preferences), 'get', or 'set' (protected module/directory/library/plugin/cloud keys are guarded by security policy).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "get", "set"]},
                "name": {"type": "string"},
                "value": {"type": "string"},
                "reload": {"type": "boolean", "default": False},
                "query": {"type": "string"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "audacity_catalog",
        "description": "Search and browse 100% of Audacity 3.7.x's live introspected command surface (all 461+ parameterized Commands, 617+ callable Menus, 300+ LV2/LADSPA plugins, and 66+ Preferences) without context bloat.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "kind": {"type": "string", "enum": ["all", "commands", "menus", "plugins", "preferences"], "default": "all"},
                "offset": {"type": "integer", "default": 0},
                "limit": {"type": "integer", "default": 40},
            },
        },
    },
    {
        "name": "audacity_help",
        "description": "Inspect exact live Audacity 3.7.x parameter schemas, defaults, enum choices, menu paths, modal guard status, and self-learned empirical tips for ANY command, menu, plugin, or preference ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command_id": {"type": "string"},
            },
            "required": ["command_id"],
        },
    },
    {
        "name": "audacity_exec",
        "description": "Execute ANY of Audacity's live scripting commands or menu actions directly under centralized security policy (injection protection, path containment, preference guard, Nyquist sandbox, modal guard, and crash/modal self-healing).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command_id": {"type": "string"},
                "params": {"type": "object"},
                "timeout": {"type": "number", "default": 30.0},
            },
            "required": ["command_id"],
        },
    },
    {
        "name": "audacity_batch",
        "description": "Execute an ordered multi-step pipeline of Audacity commands atomically in a single transaction with timing, stop_on_error, optional Undo rollback on failure, and optional final state inspect.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "command_id": {"type": "string"},
                            "params": {"type": "object"},
                            "timeout": {"type": "number"},
                        },
                        "required": ["command_id"],
                    },
                },
                "stop_on_error": {"type": "boolean", "default": True},
                "rollback_on_error": {"type": "boolean", "default": False},
                "inspect_after": {"type": "boolean", "default": False},
            },
            "required": ["steps"],
        },
    },
    {
        "name": "audacity_learn",
        "description": "Query or enrich the persistent self-learning ledger (discovered Audacity quirks, verified recipes, and runtime self-healing events): action='stats', 'search', 'record_recipe', or 'record_quirk'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["stats", "search", "record_recipe", "record_quirk"]},
                "query": {"type": "string", "default": ""},
                "kind": {"type": "string", "enum": ["quirk", "recipe", "heal", "error_pattern"]},
                "title": {"type": "string"},
                "detail": {"type": "string"},
                "commands": {"type": "array", "items": {"type": "string"}},
                "remediation": {"type": "string", "default": ""},
                "limit": {"type": "integer", "default": 25},
            },
            "required": ["action"],
        },
    },
]


# ---------------------------------------------------------------------------
# Strict Input Validators & Audio DSP / FFmpeg Helpers
# ---------------------------------------------------------------------------

def _ensure_tmp_dir() -> str:
    return _ensure_private_dir(_default_tmp_work_dir())


def _macros_dir() -> str:
    return _ensure_private_dir(os.path.join(_default_config_dir(), "Macros"))


def _make_temp_wav(prefix: str) -> str:
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".wav", dir=_ensure_tmp_dir())
    os.close(fd)
    return path


def _make_nr_checkpoint_path() -> tuple[str, str]:
    """Create a private 0700 temp directory for a non-existent checkpoint.aup3 (avoids SaveCopy overwrite errors)."""
    tmp_dir = tempfile.mkdtemp(prefix="_audmcp_nr_", dir=_ensure_tmp_dir())
    os.chmod(tmp_dir, 0o700)
    return tmp_dir, os.path.join(tmp_dir, "checkpoint.aup3")


def _validate_bit_depth(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if s not in VALID_BIT_DEPTHS:
        raise ValueError(f"Unsupported bit_depth {s!r}; expected one of {sorted(VALID_BIT_DEPTHS)}")
    return s


def _validate_channels(val: Any) -> int:
    ch = int(val)
    if not (1 <= ch <= 8):
        raise ValueError(f"channels must be between 1 and 8 (got {ch})")
    return ch


def _validate_sample_rate(val: Any) -> int:
    sr = int(val)
    if not (8000 <= sr <= 384000):
        raise ValueError(f"sample_rate must be between 8000 and 384000 Hz (got {sr})")
    return sr


def _validate_bitrate(val: Any) -> str:
    s = str(val).strip()
    if not SAFE_BITRATE_RE.match(s):
        raise ValueError(f"Invalid bitrate {s!r}; expected e.g. '128k', '192k', '320k'")
    return s


def _validate_metadata(meta: Any) -> list[tuple[str, str]]:
    if not meta:
        return []
    if not isinstance(meta, dict):
        raise ValueError("metadata must be an object of key-value strings")
    pairs: list[tuple[str, str]] = []
    for k, v in meta.items():
        if v is None:
            continue
        ks = str(k).strip()
        vs = str(v)
        if not SAFE_META_KEY_RE.match(ks):
            raise ValueError(f"Invalid metadata key: {ks!r}")
        if any(ch in vs for ch in ("\x00", "\n", "\r")) or len(vs) > 512:
            raise ValueError(f"Invalid metadata value for key {ks!r}")
        pairs.append((ks, vs))
    return pairs


def _reject_playlist_content(path: str) -> None:
    """Content-level guard rejecting renamed HLS/PLS/concat/DASH/SDP playlists before FFmpeg/FFprobe opens them."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"Refusing to inspect non-regular media file: {path}")
        head = os.read(fd, 4096)
    finally:
        os.close(fd)
    head_l = head.lstrip().lower()
    if (
        head_l.startswith((b"#extm3u", b"[playlist]", b"ffconcat", b"<?xml", b"<mpd", b"<asx", b"v=0\n", b"v=0\r"))
        or b"ffconcat version" in head_l
        or b"#ext-x-" in head_l
    ):
        raise ValueError("Playlist/manifest content is blocked for media processing regardless of file extension")


def _ffprobe_audio(path: str) -> dict[str, Any]:
    if not os.path.isabs(path):
        raise ValueError("ffprobe requires an absolute path")
    _reject_playlist_content(path)
    if shutil.which("ffprobe") is None:
        size = os.path.getsize(path)
        ext = os.path.splitext(path)[1].lower().lstrip(".")
        if ext == "wav":
            try:
                with wave.open(path, "rb") as wf:
                    sr = wf.getframerate()
                    frames = wf.getnframes()
                    dur = round(frames / float(sr), 4) if sr > 0 else 0.0
                    return {
                        "path": path,
                        "exists": True,
                        "size_bytes": size,
                        "format": "wav",
                        "duration_s": dur,
                        "bit_rate": None,
                        "codec": f"pcm_{wf.getsampwidth() * 8}",
                        "sample_rate": sr,
                        "channels": wf.getnchannels(),
                        "sample_fmt": None,
                        "tags": {},
                        "ffprobe_available": False,
                        "verifier": "stdlib_wave",
                    }
            except wave.Error:
                pass
        return {
            "path": path,
            "exists": True,
            "size_bytes": size,
            "format": ext or None,
            "duration_s": None,
            "bit_rate": None,
            "codec": None,
            "sample_rate": None,
            "channels": None,
            "sample_fmt": None,
            "tags": {},
            "ffprobe_available": False,
            "verifier": "file_size_only",
        }
    r = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-protocol_whitelist", "file",
            "-show_format", "-show_streams",
            "-of", "json", path,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {os.path.basename(path)}: {r.stderr.strip()}")
    data = json.loads(r.stdout)
    fmt = data.get("format") or {}
    fmt_name = str(fmt.get("format_name") or "").lower()
    fmt_tokens = {tok.strip() for tok in fmt_name.split(",") if tok.strip()}
    if not fmt_tokens or (fmt_tokens & BLOCKED_MEDIA_FORMATS) or not (fmt_tokens & ALLOWED_MEDIA_FORMATS):
        raise ValueError(f"Disallowed or unidentified media demuxer/container format: {fmt_name!r}")
    audio_stream = next((s for s in data.get("streams") or [] if s.get("codec_type") == "audio"), {})
    raw_dur = fmt.get("duration", audio_stream.get("duration", 0.0))
    try:
        dur_s = round(float(raw_dur), 4)
        if not math.isfinite(dur_s):
            dur_s = 0.0
    except (TypeError, ValueError):
        dur_s = 0.0
    raw_br = fmt.get("bit_rate")
    try:
        bit_rate = int(raw_br) if raw_br and str(raw_br).isdigit() else None
    except (TypeError, ValueError):
        bit_rate = None
    raw_sr = audio_stream.get("sample_rate")
    try:
        sample_rate = int(raw_sr) if raw_sr and str(raw_sr).isdigit() else None
    except (TypeError, ValueError):
        sample_rate = None
    return {
        "path": path,
        "exists": True,
        "size_bytes": os.path.getsize(path),
        "format": fmt.get("format_name"),
        "duration_s": dur_s,
        "bit_rate": bit_rate,
        "codec": audio_stream.get("codec_name"),
        "sample_rate": sample_rate,
        "channels": audio_stream.get("channels"),
        "sample_fmt": audio_stream.get("sample_fmt"),
        "tags": fmt.get("tags") or {},
        "ffprobe_available": True,
    }


def _measure_audio_dsp(
    path: str,
    silence_threshold_db: float = -45.0,
    silence_min_s: float = 0.35,
) -> dict[str, Any]:
    """Compute broadcast-grade EBU R128 LUFS, True Peak, RMS, Peak, DC offset, clipping & silence map."""
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        raise RuntimeError("Both ffmpeg and ffprobe are required on PATH for EBU R128 acoustic measurement")
    probe = _ffprobe_audio(path)
    if not probe.get("ffprobe_available"):
        raise RuntimeError("ffprobe container validation failed")
    thr_raw = float(silence_threshold_db)
    dur_raw = float(silence_min_s)
    if not (math.isfinite(thr_raw) and math.isfinite(dur_raw)):
        raise ValueError("silence_threshold_db and silence_min_s must be finite numbers")
    thr = max(-120.0, min(0.0, thr_raw))
    dur_min = max(0.01, min(60.0, dur_raw))
    af = (
        f"ebur128=peak=true:framelog=quiet,"
        f"astats=metadata=0:reset=0,"
        f"silencedetect=noise={thr:.2f}dB:d={dur_min:.3f}"
    )
    r = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-hide_banner", "-nostats",
            "-protocol_whitelist", "file",
            "-i", path, "-af", af, "-f", "null", "-",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(f"FFmpeg DSP measurement failed on {os.path.basename(path)}: {r.stderr.strip()[:400]}")
    err = r.stderr
    metrics: dict[str, Any] = {"file": probe}

    m_i = re.search(r"Integrated loudness:\s*\n\s*I:\s*([-\d.]+)\s*LUFS", err)
    m_lra = re.search(r"Loudness range:\s*\n\s*LRA:\s*([-\d.]+)\s*LU", err)
    m_tp = re.search(r"True peak:\s*\n\s*Peak:\s*([-\d.]+)\s*dBFS", err)
    metrics["loudness"] = {
        "integrated_lufs": float(m_i.group(1)) if m_i else None,
        "lra_lu": float(m_lra.group(1)) if m_lra else None,
        "true_peak_dbtp": float(m_tp.group(1)) if m_tp else None,
    }

    overall_idx = err.rfind("Overall")
    overall = err[overall_idx:] if overall_idx != -1 else err

    def _grab_float(label: str) -> float | None:
        m = re.search(rf"{re.escape(label)}:\s*([-\d.]+|inf|-inf)", overall)
        if not m:
            return None
        val = m.group(1)
        if "inf" in val:
            return -120.0 if val.startswith("-") else 0.0
        return float(val)

    metrics["stats"] = {
        "dc_offset": _grab_float("DC offset"),
        "peak_level_db": _grab_float("Peak level dB"),
        "rms_level_db": _grab_float("RMS level dB"),
        "rms_peak_db": _grab_float("RMS peak dB"),
        "rms_trough_db": _grab_float("RMS trough dB"),
        "crest_factor": _grab_float("Crest factor"),
        "flat_factor": _grab_float("Flat factor"),
        "peak_count": _grab_float("Peak count"),
        "dynamic_range": _grab_float("Dynamic range"),
    }

    silences: list[dict[str, float]] = []
    cur_start: float | None = None
    for line in err.splitlines():
        ms = re.search(r"silence_start:\s*([-\d.]+)", line)
        if ms:
            cur_start = float(ms.group(1))
        me = re.search(r"silence_end:\s*([-\d.]+)\s*\|\s*silence_duration:\s*([-\d.]+)", line)
        if me:
            end_t = float(me.group(1))
            dur = float(me.group(2))
            silences.append({
                "start_s": round(cur_start if cur_start is not None else max(0.0, end_t - dur), 4),
                "end_s": round(end_t, 4),
                "duration_s": round(dur, 4),
            })
            cur_start = None
    metrics["silences"] = silences
    metrics["silence_count"] = len(silences)
    return metrics


def _select_all_wave_tracks(client: DaemonClient) -> int:
    """Explicitly select all wave tracks and their full time span via SelectTracks + SelectTime."""
    tracks = client.call("get_info", {"info_type": "Tracks"}) or []
    wave_entries = [
        (i, t) for i, t in enumerate(tracks)
        if isinstance(t, dict) and t.get("kind") == "wave"
    ]
    if not wave_entries:
        return 0
    for idx_pos, (t_idx, _t) in enumerate(wave_entries):
        client.send("SelectTracks", {
            "Track": t_idx,
            "TrackCount": 1,
            "Mode": "Set" if idx_pos == 0 else "Add",
        })
    starts = [float(t.get("start", 0.0)) for _, t in wave_entries]
    ends = [float(t.get("end", 0.0)) for _, t in wave_entries]
    min_s = min(starts) if starts else 0.0
    max_e = max(ends) if ends else 0.0
    if max_e > min_s:
        client.send("SelectTime", {"Start": min_s, "End": max_e, "RelativeTo": "ProjectStart"})
    return len(wave_entries)


def _apply_selection(
    client: DaemonClient,
    args: dict[str, Any],
    *,
    auto_select_all: bool = False,
    require_wave_track: bool = False,
) -> dict[str, Any]:
    """Apply optional track/time/frequency selection, or safely auto-select all wave audio."""
    applied: list[str] = []
    track = args.get("track")
    track_count = args.get("track_count", 1)
    start = args.get("start")
    end = args.get("end")

    if require_wave_track:
        tracks = client.call("get_info", {"info_type": "Tracks"}) or []
        wave_tracks = [t for t in tracks if isinstance(t, dict) and t.get("kind") == "wave"]
        if not wave_tracks:
            raise ValueError("Project has no audio tracks. Import audio or run audacity_generate first.")

    if track is not None:
        client.send("SelectTracks", {"Track": int(track), "TrackCount": int(track_count), "Mode": "Set"})
        applied.append(f"track={track}..{int(track)+int(track_count)-1}")

    if start is not None or end is not None:
        sel_params: dict[str, Any] = {"RelativeTo": args.get("relative_to", "ProjectStart")}
        if start is not None:
            sel_params["Start"] = float(start)
        if end is not None:
            sel_params["End"] = float(end)
        client.send("SelectTime", sel_params)
        applied.append(f"time={start}..{end}")
    elif auto_select_all:
        sel = client.call("get_info", {"info_type": "Selection"}) or {}
        tracks = client.call("get_info", {"info_type": "Tracks"}) or []
        has_sel_wave = any(
            isinstance(t, dict) and t.get("kind") == "wave" and t.get("selected")
            for t in tracks
        )
        span = abs(float(sel.get("End", 0.0)) - float(sel.get("Start", 0.0)))
        if span <= 1e-9 or (track is None and not has_sel_wave):
            if track is None:
                _select_all_wave_tracks(client)
                applied.append("auto_select_all_wave")
            else:
                client.send("SelTrackStartToEnd")
                applied.append("auto_select_track_full")

    if args.get("low_hz") is not None or args.get("high_hz") is not None:
        fp: dict[str, Any] = {}
        if args.get("low_hz") is not None:
            fp["Low"] = float(args["low_hz"])
        if args.get("high_hz") is not None:
            fp["High"] = float(args["high_hz"])
        client.send("SelectFrequencies", fp)
        applied.append(f"freq={args.get('low_hz')}..{args.get('high_hz')}Hz")

    return {"selection_applied": applied}


def _export_single_file(
    client: DaemonClient,
    out_path: str,
    *,
    channels: int = 2,
    sample_rate: int | None = None,
    bit_depth: str | None = None,
    bitrate: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    safe_ch = _validate_channels(channels)
    safe_sr = _validate_sample_rate(sample_rate) if sample_rate is not None else None
    safe_bd = _validate_bit_depth(bit_depth)
    safe_br = _validate_bitrate(bitrate) if bitrate is not None else None
    safe_meta = _validate_metadata(metadata)
    safe_out = validate_path(out_path, allow_create_parent=True)

    ext = os.path.splitext(safe_out)[1].lower().lstrip(".")
    if ext not in VALID_EXPORT_EXTS:
        raise ValueError(f"Unsupported or missing output audio extension: {ext!r}")

    native_exts = {"wav", "flac", "ogg", "mp3"}
    need_ffmpeg = (
        ext not in native_exts
        or safe_sr is not None
        or safe_bd is not None
        or safe_br is not None
        or bool(safe_meta)
    )

    if not need_ffmpeg:
        res = client.send("Export2", {"Filename": safe_out, "NumChannels": safe_ch}, timeout=120.0)
        if not res["ok"] or not os.path.isfile(safe_out) or os.path.getsize(safe_out) == 0:
            need_ffmpeg = True
        else:
            verified = _ffprobe_audio(safe_out)
            if verified.get("duration_s") is not None and float(verified["duration_s"]) <= 0.0:
                raise RuntimeError(f"Exported audio has 0.0s duration (check track/time selection): {safe_out}")
            return {"ok": True, "engine": "audacity_export2", "export_result": res, "verified": verified}

    if shutil.which("ffmpeg") is None:
        raise RuntimeError(f"ffmpeg is required on PATH to encode {ext!r} or apply sample_rate/bit_depth/bitrate/metadata options")

    tmp_wav = _make_temp_wav("_audmcp_exp_")
    try:
        res = client.send("Export2", {"Filename": tmp_wav, "NumChannels": safe_ch}, timeout=120.0)
        if not res["ok"] or not os.path.isfile(tmp_wav):
            raise RuntimeError(f"Audacity Export2 failed: {res.get('output') or res.get('status')}")

        ff_cmd = [
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-protocol_whitelist", "file",
            "-i", tmp_wav, "-ac", str(safe_ch),
        ]
        if safe_sr is not None:
            ff_cmd += ["-ar", str(safe_sr)]

        if ext == "wav":
            pcm_map = {"16": "pcm_s16le", "24": "pcm_s24le", "32f": "pcm_f32le"}
            ff_cmd += ["-c:a", pcm_map.get(safe_bd or "16", "pcm_s16le")]
        elif ext == "flac":
            ff_cmd += ["-c:a", "flac"]
            if safe_bd == "24":
                ff_cmd += ["-sample_fmt", "s32"]
            elif safe_bd == "16":
                ff_cmd += ["-sample_fmt", "s16"]
        elif ext == "mp3":
            ff_cmd += ["-c:a", "libmp3lame", "-b:a", safe_br or "192k"]
        elif ext in ("m4a", "aac"):
            ff_cmd += ["-c:a", "aac", "-b:a", safe_br or "192k"]
        elif ext == "opus":
            ff_cmd += ["-c:a", "libopus", "-b:a", safe_br or "128k"]
        elif ext == "ogg":
            ff_cmd += ["-c:a", "libvorbis", "-b:a", safe_br or "192k"]
        elif ext in ("aif", "aiff"):
            ff_cmd += ["-c:a", "pcm_s16be"]

        for k, v in safe_meta:
            ff_cmd += ["-metadata", f"{k}={v}"]

        ff_cmd.append(safe_out)
        r = subprocess.run(ff_cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180, check=False)
        if r.returncode != 0 or not os.path.isfile(safe_out):
            raise RuntimeError(f"FFmpeg encode failed ({ext}): {r.stderr.strip()}")
        verified = _ffprobe_audio(safe_out)
        if verified.get("duration_s") is not None and float(verified["duration_s"]) <= 0.0:
            raise RuntimeError(f"Exported audio has 0.0s duration (check track/time selection): {safe_out}")
        return {
            "ok": True,
            "engine": "audacity_export2+ffmpeg",
            "export_result": res,
            "verified": verified,
        }
    finally:
        try:
            if os.path.exists(tmp_wav):
                os.unlink(tmp_wav)
        except OSError:
            pass


def _macro_file_path(name: str) -> str:
    if not SAFE_MACRO_RE.match(name):
        raise ValueError(f"Invalid macro name {name!r}: must match {SAFE_MACRO_RE.pattern}")
    return os.path.join(_macros_dir(), f"{name}.txt")


def _read_regular_text(path: str, max_bytes: int) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"Refusing to read non-regular file: {path}")
        if st.st_size > max_bytes:
            raise ValueError(f"File exceeds {max_bytes} byte limit: {os.path.basename(path)}")
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = -1
            return f.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)


def _parse_macro_txt(text: str) -> list[dict[str, Any]]:
    steps = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line:
            cid, rest = line.split(":", 1)
            cid = cid.strip()
            rest = rest.strip()
            params: dict[str, Any] = {}
            if rest:
                for m in re.finditer(r'([A-Za-z0-9_][A-Za-z0-9_\- ]*?)=("(?:\\.|[^"\\])*"|\S+)', rest):
                    k, v = m.group(1).strip(), m.group(2)
                    if v.startswith('"') and v.endswith('"'):
                        v = v[1:-1].replace('\\"', '"').replace("\\\\", "\\")
                    params[k] = v
            steps.append({"command": cid, "params": params})
    return steps


# ---------------------------------------------------------------------------
# Tool Dispatcher
# ---------------------------------------------------------------------------

def handle_tool(client: DaemonClient, name: str, args: dict[str, Any]) -> Any:
    if name == "audacity_status":
        return client.call("status")

    if name == "audacity_screenshot":
        out = args.get("path") or "/work/audacity_screenshot.png"
        return client.call("screenshot", {"out_path": out, "crop_main": bool(args.get("crop_main", True))})

    if name == "audacity_project":
        act = args["action"]
        if act == "new":
            active_p = client.call("active_project")
            if active_p and client.mode != "local":
                boot = client.call("restart", {"purge_unsaved": False}, timeout=60.0)
                return {"ok": True, "action": "new", "detached_project": active_p, "restarted": True, "boot": boot}
            tracks = client.call("get_info", {"info_type": "Tracks"}) or []
            if tracks:
                client.send("SelectAll")
                client.send("RemoveTracks")
            return {"ok": True, "action": "new", "cleared_tracks": len(tracks)}
        if act == "open":
            p = validate_path(args["path"], must_exist=True)
            if client.mode != "local":
                st = client.call("status")
                if st.get("active_project_path") or int(st.get("commands_executed", 0)) > 0:
                    client.call("restart", {"purge_unsaved": False}, timeout=60.0)
            res = client.send("OpenProject2", {"Filename": p, "AddToHistory": bool(args.get("add_to_history", False))}, timeout=60.0)
            tracks = client.call("get_info", {"info_type": "Tracks"}) or []
            ok = bool(res["ok"]) or (bool(res.get("recovered_from_snapshot")) and len(tracks) > 0)
            return {"ok": ok, "path": p, "result": res, "tracks": tracks}
        if act == "save":
            raw_p = str(args["path"])
            if not raw_p.lower().endswith(".aup3"):
                raw_p += ".aup3"
            p = validate_path(raw_p, allow_create_parent=True)
            res = client.send("SaveProject2", {"Filename": p, "AddToHistory": bool(args.get("add_to_history", False))}, timeout=60.0)
            if res.get("ok"):
                client.call("set_nr_checkpoint", {"dir": None})
            return {"ok": res["ok"], "path": p, "size_bytes": os.path.getsize(p) if os.path.exists(p) else 0, "result": res}
        if act == "backup_copy":
            raw_p = str(args["path"])
            if not raw_p.lower().endswith(".aup3"):
                raw_p += ".aup3"
            p = validate_path(raw_p, allow_create_parent=True)
            res = client.send("SaveCopy", {"Filename": p}, timeout=60.0)
            return {"ok": res["ok"], "path": p, "size_bytes": os.path.getsize(p) if os.path.exists(p) else 0, "result": res}
        if act == "undo":
            return client.send("Undo")
        if act == "redo":
            return client.send("Redo")
        if act == "set_project":
            params: dict[str, Any] = {}
            if args.get("rate") is not None:
                params["Rate"] = float(_validate_sample_rate(args["rate"]))
            if args.get("name") is not None:
                params["Name"] = str(args["name"])
            if not params:
                raise ValueError("set_project requires at least 'rate' or 'name'")
            return client.send("SetProject", params)
        if act == "aup3_inspect":
            p = validate_path(args["path"], must_exist=True)
            if not p.lower().endswith((".aup3", ".aup3unsaved")):
                raise ValueError("aup3_inspect only accepts .aup3 or .aup3unsaved files")
            return inspect_aup3(p, integrity_check=bool(args.get("integrity_check", True)))
        if act == "list_recovered":
            return {"recovered_unsaved": client.call("list_recovered")}
        if act == "restart":
            return client.call("restart", {"purge_unsaved": bool(args.get("purge_unsaved", False))}, timeout=60.0)
        raise ValueError(f"Unknown project action: {act}")

    if name == "audacity_import":
        src = validate_path(args["path"], must_exist=True)
        if args.get("clear_first"):
            tracks = client.call("get_info", {"info_type": "Tracks"}) or []
            if tracks:
                client.send("SelectAll")
                client.send("RemoveTracks")

        ext = os.path.splitext(src)[1].lower().lstrip(".")
        if ext in BLOCKED_IMPORT_PLAYLIST_EXTS:
            raise ValueError(f"Playlist/manifest extension '.{ext}' is blocked for audio import")
        _reject_playlist_content(src)
        direct_exts = {"wav", "flac", "ogg", "mp3", "aif", "aiff"}
        tmp_wav = None
        import_path = src
        if ext not in direct_exts and args.get("auto_ffmpeg", True):
            if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
                raise RuntimeError(f"Both ffmpeg and ffprobe are required on PATH to safely pre-decode '.{ext}' before Import2")
            probe = _ffprobe_audio(src)  # Fail-closed container demuxer validation before FFmpeg decode
            if not probe.get("ffprobe_available"):
                raise RuntimeError(f"Refusing FFmpeg pre-decode without ffprobe demuxer validation for '.{ext}'")
            tmp_wav = _make_temp_wav("_audmcp_imp_")
            fmt_tokens = {t.strip().lower() for t in str(probe.get("format") or "").split(",") if t.strip()}
            imp_cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-protocol_whitelist", "file"]
            if fmt_tokens & {"mov", "mp4", "m4a", "3gp", "3g2", "mj2"}:
                imp_cmd += ["-enable_drefs", "0"]
            imp_cmd += ["-i", src, "-vn", "-c:a", "pcm_s24le", tmp_wav]
            r = subprocess.run(
                imp_cmd,
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180, check=False,
            )
            if r.returncode != 0 or not os.path.isfile(tmp_wav):
                raise RuntimeError(f"FFmpeg pre-import decode failed for {os.path.basename(src)}: {r.stderr.strip()}")
            import_path = tmp_wav

        try:
            res = client.send("Import2", {"Filename": import_path}, timeout=120.0)
            if args.get("select_all", True):
                _select_all_wave_tracks(client)
            tracks = client.call("get_info", {"info_type": "Tracks"})
            return {
                "ok": res["ok"],
                "source": src,
                "transcoded_via_ffmpeg": tmp_wav is not None,
                "result": res,
                "tracks": tracks,
            }
        finally:
            if tmp_wav and os.path.exists(tmp_wav):
                try:
                    os.unlink(tmp_wav)
                except OSError:
                    pass

    if name == "audacity_export":
        mode = args.get("mode", "single")
        channels = _validate_channels(args.get("channels", 2))
        sr = args.get("sample_rate")
        bd = args.get("bit_depth")
        br = args.get("bitrate")
        meta = args.get("metadata")

        if mode in ("single", "selection"):
            if mode == "single" and args.get("start") is None and args.get("end") is None and args.get("track") is None:
                _apply_selection(client, args, auto_select_all=False, require_wave_track=True)
                _select_all_wave_tracks(client)
            elif mode == "single":
                _apply_selection(client, args, auto_select_all=True, require_wave_track=True)
            else:
                _apply_selection(client, args, auto_select_all=False, require_wave_track=True)
            return _export_single_file(client, args["path"], channels=channels, sample_rate=sr, bit_depth=bd, bitrate=br, metadata=meta)

        out_dir = validate_path(args["path"], allow_create_parent=True)
        os.makedirs(out_dir, exist_ok=True)
        fmt_ext = str(args.get("format", "wav")).lower().lstrip(".")
        if fmt_ext not in VALID_EXPORT_EXTS:
            raise ValueError(f"Unsupported export format: {fmt_ext!r}")
        exported: list[dict[str, Any]] = []

        if mode == "multiple_by_labels":
            labels_raw = client.call("get_info", {"info_type": "Labels"}) or []
            regions: list[tuple[float, float, str]] = []
            for track_entry in labels_raw:
                if isinstance(track_entry, list) and len(track_entry) == 2 and isinstance(track_entry[1], list):
                    for lbl in track_entry[1]:
                        if isinstance(lbl, list) and len(lbl) >= 3:
                            regions.append((float(lbl[0]), float(lbl[1]), str(lbl[2])))
            if not regions:
                raise ValueError("No labels found in project for multiple_by_labels export")
            tracks = client.call("get_info", {"info_type": "Tracks"}) or []
            wave_indices = [i for i, t in enumerate(tracks) if isinstance(t, dict) and t.get("kind") == "wave"]
            if not wave_indices:
                raise ValueError("No audio tracks found for multiple_by_labels export")
            for idx, (s_t, e_t, txt) in enumerate(regions, 1):
                if e_t <= s_t:
                    next_t = regions[idx][0] if idx < len(regions) else max(float(t.get("end", 0)) for t in tracks if isinstance(t, dict))
                    e_t = next_t
                if e_t <= s_t:
                    continue
                slug = re.sub(r"[^A-Za-z0-9._-]+", "_", txt).strip("._")[:64] or f"region_{idx:02d}"
                out_f = os.path.join(out_dir, f"{idx:02d}_{slug}.{fmt_ext}")
                for w_pos, w_idx in enumerate(wave_indices):
                    client.send("SelectTracks", {
                        "Track": w_idx,
                        "TrackCount": 1,
                        "Mode": "Set" if w_pos == 0 else "Add",
                    })
                client.send("SelectTime", {"Start": s_t, "End": e_t, "RelativeTo": "ProjectStart"})
                exported.append(_export_single_file(client, out_f, channels=channels, sample_rate=sr, bit_depth=bd, bitrate=br, metadata=meta))
            return {"ok": True, "mode": mode, "count": len(exported), "files": exported}

        if mode == "multiple_by_tracks":
            tracks = client.call("get_info", {"info_type": "Tracks"}) or []
            for i, t in enumerate(tracks):
                if not isinstance(t, dict) or t.get("kind") != "wave":
                    continue
                slug = re.sub(r"[^A-Za-z0-9._-]+", "_", str(t.get("name") or f"track_{i}")).strip("._")[:64] or f"track_{i}"
                out_f = os.path.join(out_dir, f"{i:02d}_{slug}.{fmt_ext}")
                client.send("SelectTracks", {"Track": i, "TrackCount": 1, "Mode": "Set"})
                client.send("SelTrackStartToEnd")
                ch = _validate_channels(t.get("channels") or channels)
                exported.append(_export_single_file(client, out_f, channels=ch, sample_rate=sr, bit_depth=bd, bitrate=br, metadata=meta))
            return {"ok": True, "mode": mode, "count": len(exported), "files": exported}
        raise ValueError(f"Unknown export mode: {mode}")

    if name == "audacity_inspect":
        what = args.get("what", "all")
        map_types = {
            "tracks": "Tracks",
            "clips": "Clips",
            "labels": "Labels",
            "envelopes": "Envelopes",
            "selection": "Selection",
            "boxes": "Boxes",
        }
        out: dict[str, Any] = {}
        if what == "all":
            for k in ("tracks", "clips", "labels", "envelopes", "selection"):
                out[k] = client.call("get_info", {"info_type": map_types[k]})
        else:
            out[what] = client.call("get_info", {"info_type": map_types[what]})

        if args.get("waveform_stats"):
            tmp_wav = _make_temp_wav("_audmcp_ins_")
            try:
                tracks = out.get("tracks") if "tracks" in out else client.call("get_info", {"info_type": "Tracks"})
                if any(isinstance(t, dict) and t.get("kind") == "wave" for t in (tracks or [])):
                    _select_all_wave_tracks(client)
                    client.send("Export2", {"Filename": tmp_wav, "NumChannels": 2}, timeout=60.0)
                    out["waveform_stats"] = _measure_audio_dsp(tmp_wav)
                else:
                    out["waveform_stats"] = {"note": "No wave tracks in project"}
            finally:
                if os.path.exists(tmp_wav):
                    try:
                        os.unlink(tmp_wav)
                    except OSError:
                        pass
        return out

    if name == "audacity_select":
        act = args.get("action", "range")
        simple_map = {
            "all": "SelectAll",
            "none": "SelectNone",
            "zero_crossings": "ZeroCross",
            "track_start_to_end": "SelTrackStartToEnd",
            "cursor_to_end": "SelCursorToTrackEnd",
            "start_to_cursor": "SelTrackStartToCursor",
            "save": "SelSave",
            "restore": "SelRestore",
            "prev_clip": "SelPrevClip",
            "next_clip": "SelNextClip",
            "toggle_spectral": "ToggleSpectralSelection",
        }
        if act in simple_map:
            res = client.send(simple_map[act])
            return {"ok": res["ok"], "result": res, "selection": client.call("get_info", {"info_type": "Selection"})}
        if act == "tracks":
            res = client.send("SelectTracks", {
                "Track": int(args.get("track", 0)),
                "TrackCount": int(args.get("track_count", 1)),
                "Mode": args.get("mode", "Set"),
            })
            return {"ok": res["ok"], "result": res}
        if act == "frequencies":
            p: dict[str, Any] = {}
            if args.get("low_hz") is not None:
                p["Low"] = float(args["low_hz"])
            if args.get("high_hz") is not None:
                p["High"] = float(args["high_hz"])
            res = client.send("SelectFrequencies", p)
            return {"ok": res["ok"], "result": res}
        p = {}
        if args.get("start") is not None: p["Start"] = float(args["start"])
        if args.get("end") is not None: p["End"] = float(args["end"])
        if args.get("relative_to"): p["RelativeTo"] = args["relative_to"]
        if args.get("track") is not None:
            p["Track"] = int(args["track"])
            p["TrackCount"] = int(args.get("track_count", 1))
            p["Mode"] = args.get("mode", "Set")
        if args.get("low_hz") is not None: p["Low"] = float(args["low_hz"])
        if args.get("high_hz") is not None: p["High"] = float(args["high_hz"])
        res = client.send("Select", p)
        return {"ok": res["ok"], "result": res, "selection": client.call("get_info", {"info_type": "Selection"})}

    if name == "audacity_track":
        act = args["action"]
        if args.get("track") is not None and act not in ("new_mono", "new_stereo", "new_label", "new_time", "mute_all", "unmute_all", "sort_by_time", "sort_by_name", "sync_lock"):
            client.send("SelectTracks", {"Track": int(args["track"]), "TrackCount": int(args.get("track_count", 1)), "Mode": "Set"})

        cmd_map = {
            "new_mono": "NewMonoTrack",
            "new_stereo": "NewStereoTrack",
            "new_label": "NewLabelTrack",
            "new_time": "NewTimeTrack",
            "remove": "RemoveTracks",
            "duplicate": "Duplicate",
            "mix_and_render": "MixAndRender",
            "mix_to_new_track": "MixAndRenderToNewTrack",
            "stereo_to_mono": "StereoToMono",
            "mute_all": "MuteAllTracks",
            "unmute_all": "UnmuteAllTracks",
            "sort_by_time": "SortByTime",
            "sort_by_name": "SortByName",
            "sync_lock": "SyncLock",
        }
        if act in cmd_map:
            if act in ("mix_and_render", "mix_to_new_track") and args.get("track") is None:
                _select_all_wave_tracks(client)
            elif act in ("duplicate", "mix_and_render", "mix_to_new_track", "stereo_to_mono"):
                _apply_selection(client, {"track": args.get("track"), "track_count": args.get("track_count", 1)}, auto_select_all=True)
            res = client.send(cmd_map[act])
            return {"ok": res["ok"], "result": res, "tracks": client.call("get_info", {"info_type": "Tracks"})}

        if act == "set":
            p: dict[str, Any] = {}
            if args.get("name") is not None: p["Name"] = str(args["name"])
            if args.get("mute") is not None: p["Mute"] = bool(args["mute"])
            if args.get("solo") is not None: p["Solo"] = bool(args["solo"])
            if args.get("volume_db") is not None:
                p["Volume"] = round(10.0 ** (float(args["volume_db"]) / 20.0), 6)
            elif args.get("volume") is not None:
                p["Volume"] = float(args["volume"])
            if args.get("pan") is not None: p["Pan"] = max(-1.0, min(1.0, float(args["pan"])))
            if args.get("selected") is not None: p["Selected"] = bool(args["selected"])
            if args.get("focused") is not None: p["Focused"] = bool(args["focused"])
            if args.get("height") is not None: p["Height"] = int(args["height"])
            if args.get("display") is not None: p["Display"] = str(args["display"])
            if args.get("scale") is not None: p["Scale"] = str(args["scale"])
            if args.get("color") is not None: p["Color"] = str(args["color"])
            if args.get("spectral_selection") is not None: p["SpectralSel"] = bool(args["spectral_selection"])
            if not p:
                raise ValueError("audacity_track(action='set') requires at least one property")
            res = client.send("SetTrack", p)
            return {"ok": res["ok"], "result": res, "tracks": client.call("get_info", {"info_type": "Tracks"})}
        raise ValueError(f"Unknown track action: {act}")

    if name == "audacity_edit":
        act = args["action"]
        _apply_selection(client, args, auto_select_all=False)
        if act == "set_clip":
            p: dict[str, Any] = {}
            if args.get("clip_at") is not None: p["At"] = float(args["clip_at"])
            if args.get("clip_start") is not None: p["Start"] = float(args["clip_start"])
            if args.get("clip_color") is not None: p["Color"] = str(args["clip_color"])
            res = client.send("SetClip", p)
            return {"ok": res["ok"], "result": res, "clips": client.call("get_info", {"info_type": "Clips"})}

        edit_map = {
            "cut": "Cut", "copy": "Copy", "paste": "Paste", "delete": "Delete",
            "split": "Split", "split_cut": "SplitCut", "split_delete": "SplitDelete",
            "split_new": "SplitNew", "join": "Join", "disjoin_silences": "Disjoin",
            "silence": "Silence", "trim": "Trim", "duplicate": "Duplicate",
            "align_end_to_end": "Align_EndToEnd", "align_together": "Align_Together",
            "align_start_to_zero": "Align_StartToZero",
            "align_start_to_sel_start": "Align_StartToSelStart",
            "align_start_to_sel_end": "Align_StartToSelEnd",
            "align_end_to_sel_start": "Align_EndToSelStart",
            "align_end_to_sel_end": "Align_EndToSelEnd",
        }
        res = client.send(edit_map[act])
        return {"ok": res["ok"], "result": res, "clips": client.call("get_info", {"info_type": "Clips"})}

    if name == "audacity_envelope":
        act = args["action"]
        if act in ("set_point", "delete_point"):
            if args.get("track") is not None:
                client.send("SelectTracks", {"Track": int(args["track"]), "TrackCount": 1, "Mode": "Set"})
            p = {"Time": float(args["time"])}
            if act == "set_point":
                p["Value"] = float(args["value"])
            else:
                p["Delete"] = True
            res = client.send("SetEnvelope", p)
            return {"ok": res["ok"], "result": res, "envelopes": client.call("get_info", {"info_type": "Envelopes"})}

        if act == "set_points":
            pts = args.get("points") or []
            if not isinstance(pts, list) or len(pts) > MAX_ENVELOPE_POINTS:
                raise ValueError(f"points must be a list of at most {MAX_ENVELOPE_POINTS} items")
            if args.get("track") is not None:
                client.send("SelectTracks", {"Track": int(args["track"]), "TrackCount": 1, "Mode": "Set"})
            results = []
            for pt in pts:
                results.append(client.send("SetEnvelope", {"Time": float(pt["time"]), "Value": float(pt["value"])}))
            return {"ok": all(r["ok"] for r in results), "count": len(results), "envelopes": client.call("get_info", {"info_type": "Envelopes"})}

        _apply_selection(client, args, auto_select_all=True, require_wave_track=True)
        if act == "fade_in": return client.send("FadeIn")
        if act == "fade_out": return client.send("FadeOut")
        if act == "studio_fade_out": return client.send("StudioFadeOut")
        if act == "crossfade_clips": return client.send("CrossfadeClips")
        if act == "crossfade_tracks":
            return client.send("CrossfadeTracks", {
                "TYPE": args.get("fade_type", "ConstantPower1"),
                "CURVE": float(args.get("curve", 0.0)),
                "DIRECTION": args.get("direction", "Automatic"),
            })
        if act == "adjustable_fade":
            return client.send("AdjustableFade", {
                "TYPE": args.get("fade_type", "Up"),
                "CURVE": float(args.get("curve", 0.0)),
                "UNITS": args.get("units", "Percent"),
                "GAIN0": float(args.get("gain0", 0.0)),
                "GAIN1": float(args.get("gain1", 100.0)),
                "PRESET": args.get("preset", "None"),
            })
        raise ValueError(f"Unknown envelope action: {act}")

    if name == "audacity_label":
        act = args["action"]
        if act in ("add", "batch_add"):
            tracks = client.call("get_info", {"info_type": "Tracks"}) or []
            if not any(isinstance(t, dict) and t.get("kind") == "label" for t in tracks):
                client.send("NewLabelTrack")
            items = args.get("labels") if act == "batch_add" else [{
                "start": float(args.get("start", 0.0)),
                "end": float(args["end"]) if args.get("end") is not None else float(args.get("start", 0.0)),
                "text": str(args.get("text", "")),
            }]
            if not isinstance(items, list) or len(items) > MAX_BATCH_LABELS:
                raise ValueError(f"labels must be a list of at most {MAX_BATCH_LABELS} items")
            existing_labels = client.call("get_info", {"info_type": "Labels"}) or []
            lbl_idx = sum(len(t[1]) for t in existing_labels if isinstance(t, list) and len(t) == 2 and isinstance(t[1], list))
            for item in items:
                s_t = float(item["start"])
                e_t = float(item.get("end", s_t))
                txt = str(item.get("text", ""))
                client.send("SelectTime", {"Start": s_t, "End": e_t, "RelativeTo": "ProjectStart"})
                client.send("AddLabel")
                client.send("SetLabel", {"Label": lbl_idx, "Text": txt, "Start": s_t, "End": e_t})
                lbl_idx += 1
            _select_all_wave_tracks(client)
            return {"ok": True, "labels": client.call("get_info", {"info_type": "Labels"})}

        if act == "set":
            p: dict[str, Any] = {"Label": int(args["label_index"])}
            if args.get("text") is not None: p["Text"] = str(args["text"])
            if args.get("start") is not None: p["Start"] = float(args["start"])
            if args.get("end") is not None: p["End"] = float(args["end"])
            res = client.send("SetLabel", p)
            return {"ok": res["ok"], "result": res, "labels": client.call("get_info", {"info_type": "Labels"})}

        if act == "label_sounds":
            _apply_selection(client, args, auto_select_all=True, require_wave_track=True)
            res = client.send("LabelSounds", {
                "THRESHOLD": float(args.get("threshold_db", -30.0)),
                "MEASUREMENT": args.get("measurement", "rms"),
                "SIL-DUR": float(args.get("min_silence_s", 0.5)),
                "SND-DUR": float(args.get("min_sound_s", 0.5)),
                "TYPE": args.get("label_type", "between"),
                "PRE-OFFSET": 0.0,
                "POST-OFFSET": 0.0,
                "TEXT": str(args.get("text", "Sound ##1")),
            }, timeout=60.0)
            return {"ok": res["ok"], "result": res, "labels": client.call("get_info", {"info_type": "Labels"})}

        if act == "regular_interval":
            _apply_selection(client, args, auto_select_all=True, require_wave_track=True)
            mode = "Number" if int(args.get("total_num", 0)) > 0 else "Interval"
            res = client.send("RegularIntervalLabels", {
                "MODE": mode,
                "TOTALNUM": int(args.get("total_num", 10)) if mode == "Number" else 10,
                "INTERVAL": float(args.get("interval_s", 10.0)),
                "REGION": float(args.get("region_s", 0.0)),
                "ADJUST": "No",
                "LABELTEXT": str(args.get("text", "Label")),
                "ZEROS": "TwoBefore",
                "FIRSTNUM": 1,
                "VERBOSE": "None",
            })
            return {"ok": res["ok"], "result": res, "labels": client.call("get_info", {"info_type": "Labels"})}

        if act == "export_txt":
            p = validate_path(args["path"], allow_create_parent=True)
            labels_raw = client.call("get_info", {"info_type": "Labels"}) or []
            lines = []
            for track_entry in labels_raw:
                if isinstance(track_entry, list) and len(track_entry) == 2 and isinstance(track_entry[1], list):
                    for lbl in track_entry[1]:
                        if isinstance(lbl, list) and len(lbl) >= 3:
                            lines.append(f"{float(lbl[0]):.6f}\t{float(lbl[1]):.6f}\t{lbl[2]}")
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + ("\n" if lines else ""))
            return {"ok": True, "path": p, "count": len(lines)}

        if act == "import_txt":
            p = validate_path(args["path"], must_exist=True)
            raw_txt = _read_regular_text(p, MAX_LABEL_TXT_BYTES)
            parsed = []
            for raw in raw_txt.splitlines():
                line = raw.strip()
                if not line:
                    continue
                parts = line.split("\t")
                if len(parts) >= 2:
                    parsed.append({"start": float(parts[0]), "end": float(parts[1]), "text": parts[2] if len(parts) >= 3 else ""})
                    if len(parsed) > MAX_BATCH_LABELS:
                        raise ValueError(f"Label file exceeds {MAX_BATCH_LABELS} label ceiling")
            return handle_tool(client, "audacity_label", {"action": "batch_add", "labels": parsed})

        lbl_edit_map = {
            "cut_labels": "CutLabels", "delete_labels": "DeleteLabels",
            "split_labels": "SplitLabels", "silence_labels": "SilenceLabels",
            "join_labels": "JoinLabels",
        }
        if act in lbl_edit_map:
            client.send("SelectAll")
            return client.send(lbl_edit_map[act])
        raise ValueError(f"Unknown label action: {act}")

    if name == "audacity_dynamics":
        eff = args["effect"]
        _apply_selection(client, args, auto_select_all=bool(args.get("auto_select", True)), require_wave_track=True)

        if eff == "amplify":
            ratio = float(args["ratio"]) if args.get("ratio") is not None else round(10.0 ** (float(args.get("gain_db", 0.0)) / 20.0), 6)
            return client.send("Amplify", {"Ratio": ratio, "AllowClipping": bool(args.get("allow_clipping", False))})
        if eff == "normalize":
            return client.send("Normalize", {
                "PeakLevel": float(args.get("peak_db", -1.0)),
                "ApplyVolume": True,
                "RemoveDcOffset": bool(args.get("remove_dc", True)),
                "StereoIndependent": bool(args.get("stereo_independent", False)),
            })
        if eff == "loudness_normalize":
            norm_to = 0 if args.get("normalize_to", "lufs") == "lufs" else 1
            return client.send("LoudnessNormalization", {
                "NormalizeTo": norm_to,
                "LUFSLevel": float(args.get("lufs_level", -16.0)),
                "RMSLevel": float(args.get("rms_level", -20.0)),
                "DualMono": bool(args.get("dual_mono", True)),
                "StereoIndependent": bool(args.get("stereo_independent", False)),
            }, timeout=60.0)
        if eff == "compressor":
            return client.send("Compressor", {
                "thresholdDb": float(args.get("threshold_db", -16.0)),
                "makeupGainDb": float(args.get("makeup_gain_db", 0.0)),
                "kneeWidthDb": float(args.get("knee_width_db", 5.0)),
                "compressionRatio": float(args.get("compression_ratio", 4.0)),
                "lookaheadMs": float(args.get("lookahead_ms", 1.0)),
                "attackMs": float(args.get("attack_ms", 20.0)),
                "releaseMs": float(args.get("release_ms", 150.0)),
            }, timeout=60.0)
        if eff == "legacy_compressor":
            return client.send("LegacyCompressor", {
                "Threshold": float(args.get("threshold_db", -12.0)),
                "NoiseFloor": float(args.get("noise_floor_db", -40.0)),
                "Ratio": float(args.get("compression_ratio", 2.0)),
                "AttackTime": float(args.get("attack_ms", 200.0)) / 1000.0,
                "ReleaseTime": float(args.get("release_ms", 1000.0)) / 1000.0,
                "Normalize": True,
                "UsePeak": False,
            }, timeout=60.0)
        if eff == "limiter":
            return client.send("Limiter", {
                "thresholdDb": float(args.get("threshold_db", -3.0)),
                "makeupTargetDb": float(args.get("makeup_target_db", -1.0)),
                "kneeWidthDb": float(args.get("knee_width_db", 2.0)),
                "lookaheadMs": float(args.get("lookahead_ms", 1.0)),
                "releaseMs": float(args.get("release_ms", 20.0)),
            }, timeout=60.0)
        if eff == "legacy_limiter":
            return client.send("LegacyLimiter", {
                "TYPE": args.get("limiter_type", "SoftLimit"),
                "GAIN-L": float(args.get("makeup_gain_db", 0.0)),
                "GAIN-R": float(args.get("makeup_gain_db", 0.0)),
                "THRESH": float(args.get("threshold_db", -3.0)),
                "HOLD": float(args.get("hold_ms", 10.0)),
                "MAKEUP": "No",
            }, timeout=60.0)
        if eff == "auto_duck":
            return client.send("AutoDuck", {
                "DuckAmountDb": float(args.get("duck_amount_db", -12.0)),
                "ThresholdDb": float(args.get("threshold_db", -30.0)),
                "OuterFadeDownLen": float(args.get("outer_fade_down_s", 0.5)),
                "OuterFadeUpLen": float(args.get("outer_fade_up_s", 0.5)),
                "InnerFadeDownLen": 0.0,
                "InnerFadeUpLen": 0.0,
                "MaximumPause": float(args.get("maximum_pause_s", 1.0)),
            }, timeout=60.0)
        if eff == "noise_gate":
            return client.send("NoiseGate", {
                "MODE": "Gate",
                "STEREO-LINK": "LinkStereo",
                "THRESHOLD": float(args.get("threshold_db", -40.0)),
                "GATE-FREQ": float(args.get("gate_freq_hz", 0.0)),
                "LEVEL-REDUCTION": float(args.get("level_reduction_db", -24.0)),
                "ATTACK": float(args.get("attack_ms", 10.0)),
                "HOLD": float(args.get("hold_ms", 50.0)),
                "DECAY": float(args.get("release_ms", 100.0)),
            }, timeout=60.0)
        raise ValueError(f"Unknown dynamics effect: {eff}")

    if name == "audacity_eq_filter":
        eff = args["effect"]
        _apply_selection(client, args, auto_select_all=bool(args.get("auto_select", True)), require_wave_track=True)

        if eff in ("filter_curve", "graphic_eq"):
            pts = args.get("points") or []
            if not pts:
                raise ValueError(f"{eff} requires non-empty points=[{{freq, db}}, ...]")
            p: dict[str, Any] = {}
            for i, pt in enumerate(pts):
                p[f"f{i}"] = float(pt["freq"])
                p[f"v{i}"] = float(pt["db"])
            p["FilterLength"] = int(args.get("filter_length", 8191))
            p["InterpolateLin"] = False
            p["InterpolationMethod"] = args.get("interpolation_method", "B-spline")
            return client.send("FilterCurve" if eff == "filter_curve" else "GraphicEq", p, timeout=60.0)

        if eff == "bass_and_treble":
            return client.send("BassAndTreble", {
                "Bass": float(args.get("bass_db", 0.0)),
                "Treble": float(args.get("treble_db", 0.0)),
                "Gain": float(args.get("gain_db", 0.0)),
            })
        if eff == "high_pass":
            return client.send("High-passFilter", {"FREQUENCY": float(args.get("frequency", 80.0)), "ROLLOFF": args.get("rolloff", "dB24")})
        if eff == "low_pass":
            return client.send("Low-passFilter", {"FREQUENCY": float(args.get("frequency", 8000.0)), "ROLLOFF": args.get("rolloff", "dB24")})
        if eff == "notch":
            return client.send("NotchFilter", {"FREQUENCY": float(args.get("frequency", 60.0)), "Q": float(args.get("q", 10.0))})
        if eff == "shelf":
            return client.send("ShelfFilter", {
                "TYPE": args.get("shelf_type", "High"),
                "HZ": int(round(float(args.get("frequency", 4000.0)))),
                "GAIN": int(round(float(args.get("gain_db", 3.0)))),
            })
        if eff == "classic_filters":
            subtype = str(args.get("classic_subtype", "Lowpass")).lower()
            order = max(1, min(10, int(args.get("order", 4))))
            cutoff = max(10.0, min(96000.0, float(args.get("frequency", 1000.0))))
            is_hp = "high" in subtype
            if order in (2, 4, 6, 8):
                ny_code = f"({'highpass' if is_hp else 'lowpass'}{order} *track* {cutoff})"
            else:
                base_fn = "hp" if is_hp else "lp"
                expr = "*track*"
                for _ in range(order):
                    expr = f"({base_fn} {expr} {cutoff})"
                ny_code = expr
            res = client.send(
                "NyquistPrompt",
                {"Command": ny_code, "Version": "4"},
                timeout=60.0,
                is_trusted_nyquist_preset=True,
            )
            return {"ok": res["ok"], "engine": "nyquist_butterworth_safe_route", "filter_subtype": "Highpass" if is_hp else "Lowpass", "order": order, "cutoff_hz": cutoff, "result": res}
        if eff == "wahwah":
            return client.send("Wahwah", {
                "Freq": float(args.get("frequency", 1.5)), "Phase": 0.0,
                "Depth": int(args.get("depth", 70)), "Resonance": float(args.get("resonance", 2.5)),
                "Offset": int(args.get("offset", 30)), "Gain": float(args.get("gain_db", -6.0)),
            })
        if eff == "spectral_delete": return client.send("SpectralDelete")
        if eff == "spectral_parametric_eq": return client.send("SpectralEditParametricEq", {"CONTROL-GAIN": float(args.get("control_gain_db", -12.0))})
        if eff == "spectral_shelves": return client.send("SpectralEditShelves", {"CONTROL-GAIN": float(args.get("control_gain_db", -12.0))})
        if eff == "spectral_multi": return client.send("SpectralEditMultiTool")
        raise ValueError(f"Unknown EQ/filter effect: {eff}")

    if name == "audacity_time_pitch":
        eff = args["effect"]
        _apply_selection(client, args, auto_select_all=bool(args.get("auto_select", True)), require_wave_track=True)

        if eff == "change_speed_and_pitch":
            return client.send("ChangeSpeedAndPitch", {"Percentage": float(args.get("percentage", 0.0))}, timeout=60.0)
        if eff == "change_pitch":
            pct = round((2.0 ** (float(args["semitones"]) / 12.0) - 1.0) * 100.0, 4) if args.get("semitones") is not None else float(args.get("percentage", 0.0))
            return client.send("ChangePitch", {"Percentage": pct, "SBSMS": bool(args.get("sbsms", True))}, timeout=90.0)
        if eff == "change_tempo":
            return client.send("ChangeTempo", {"Percentage": float(args.get("percentage", 0.0)), "SBSMS": bool(args.get("sbsms", True))}, timeout=90.0)
        if eff == "sliding_stretch":
            return client.send("SlidingStretch", {
                "RatePercentChangeStart": float(args.get("rate_start_pct", 0.0)),
                "RatePercentChangeEnd": float(args.get("rate_end_pct", 0.0)),
                "PitchHalfStepsStart": float(args.get("pitch_start_semitones", 0.0)),
                "PitchHalfStepsEnd": float(args.get("pitch_end_semitones", 0.0)),
            }, timeout=90.0)
        if eff == "paulstretch":
            return client.send("Paulstretch", {
                "Stretch Factor": float(args.get("stretch_factor", 4.0)),
                "Time Resolution": float(args.get("time_resolution", 0.25)),
            }, timeout=90.0)
        if eff == "reverse": return client.send("Reverse")
        if eff == "invert": return client.send("Invert")
        if eff == "truncate_silence":
            return client.send("TruncateSilence", {
                "Threshold": float(args.get("threshold_db", -30.0)),
                "Action": args.get("truncate_action", "Truncate Detected Silence"),
                "Minimum": float(args.get("min_silence_s", 0.5)),
                "Truncate": float(args.get("truncate_to_s", 0.25)),
                "Compress": float(args.get("compress_pct", 50.0)),
                "Independent": bool(args.get("independent", False)),
            }, timeout=60.0)
        if eff == "repeat":
            cnt = max(1, min(100, int(args.get("count", 1))))
            return client.send("Repeat", {"Count": cnt})
        raise ValueError(f"Unknown time/pitch effect: {eff}")

    if name == "audacity_repair_fx":
        eff = args["effect"]

        if eff == "noise_reduction":
            if args.get("noise_start") is None or args.get("noise_end") is None:
                raise ValueError("noise_reduction requires noise_start and noise_end (noise-only profile span in seconds)")
            noise_s = float(args["noise_start"])
            noise_e = float(args["noise_end"])
            if not (math.isfinite(noise_s) and math.isfinite(noise_e)) or noise_s < 0 or noise_e <= noise_s:
                raise ValueError("noise_start must be >= 0 and noise_end must be > noise_start")
            gain_raw = float(args.get("noise_gain_db", 12.0))
            sens_raw = float(args.get("sensitivity", 6.0))
            if not (math.isfinite(gain_raw) and math.isfinite(sens_raw)):
                raise ValueError("noise_gain_db and sensitivity must be finite numbers")
            gain_db = round(max(0.0, min(48.0, gain_raw)), 3)
            sens = round(max(0.0, min(24.0, sens_raw)), 3)
            smooth = max(0, min(6, int(args.get("freq_smoothing", 3))))
            choice = 0  # 0 = Reduce

            # Ensure at least one wave track exists before mutating prefs or restarting
            tracks_before = client.call("get_info", {"info_type": "Tracks"}) or []
            wave_before = [t for t in tracks_before if isinstance(t, dict) and t.get("kind") == "wave"]
            if not wave_before:
                raise ValueError("Project has no audio tracks. Import audio or run audacity_generate first.")

            # Real Audacity 3.7.x NoiseReductionBase::Settings::PrefsIO keys
            client.send("SetPreference", {"Name": "/Effects/NoiseReduction/Gain", "Value": str(gain_db)})
            client.send("SetPreference", {"Name": "/Effects/NoiseReduction/Sensitivity", "Value": str(sens)})
            client.send("SetPreference", {"Name": "/Effects/NoiseReduction/FreqSmoothing", "Value": str(smooth)})
            client.send("SetPreference", {"Name": "/Effects/NoiseReduction/ReductionChoice", "Value": str(choice), "Reload": True})

            desired = {"Gain": gain_db, "Sensitivity": sens, "FreqSmoothing": smooth, "ReductionChoice": choice}
            st = client.call("status") or {}
            prev_active_project = st.get("active_project_path") if isinstance(st, dict) else None
            nr_state = st.get("noise_reduction") if isinstance(st, dict) else {}
            nr_state = nr_state if isinstance(nr_state, dict) else {}
            needs_reload = (nr_state.get("boot_settings") != desired) or bool(nr_state.get("profile_used"))
            reloaded = False

            if needs_reload and client.mode != "local" and bool(args.get("reload_if_needed", True)):
                chk_dir, chk_path = _make_nr_checkpoint_path()
                try:
                    sv = client.send("SaveCopy", {"Filename": chk_path}, timeout=60.0)
                    if not sv.get("ok") or not os.path.isfile(chk_path):
                        raise RuntimeError(f"Failed to save checkpoint before NoiseReduction reload: {sv}")
                    # Verify SQLite .aup3 checkpoint integrity BEFORE restarting the live Audacity session
                    chk_info = inspect_aup3(chk_path, integrity_check=True)
                    if not chk_info.get("integrity_ok"):
                        raise RuntimeError(f"Checkpoint .aup3 failed SQLite integrity check before reload: {chk_info}")
                except Exception:
                    shutil.rmtree(chk_dir, ignore_errors=True)
                    raise

                # Restart Audacity cleanly while daemon assumes ownership of ONLY this checkpoint dir
                client.call("restart", {"purge_unsaved": False, "keep_nr_checkpoint_dir": chk_dir}, timeout=60.0)
                op = client.send("OpenProject2", {"Filename": chk_path, "AddToHistory": False}, timeout=60.0)
                tracks_after = client.call("get_info", {"info_type": "Tracks"}) or []
                wave_after = [t for t in tracks_after if isinstance(t, dict) and t.get("kind") == "wave"]
                if not (op.get("ok") or op.get("recovered_from_snapshot")) or len(wave_after) < len(wave_before):
                    raise RuntimeError(
                        f"Failed to restore wave tracks after NoiseReduction reload "
                        f"(expected >= {len(wave_before)}, got {len(wave_after)}; checkpoint preserved at {chk_path})"
                    )
                reloaded = True

            # Pass 1: Capture clean spectral noise profile on noise_start..noise_end
            if args.get("track") is not None:
                client.send("SelectTracks", {"Track": int(args["track"]), "TrackCount": int(args.get("track_count", 1)), "Mode": "Set"})
            else:
                _select_all_wave_tracks(client)
            client.send("SelectTime", {"Start": noise_s, "End": noise_e, "RelativeTo": "ProjectStart"})
            pass1 = client.send("NoiseReduction", timeout=60.0)
            if not pass1.get("ok"):
                raise RuntimeError(
                    f"NoiseReduction Pass 1 (profile capture) failed; aborting Pass 2 to avoid applying a stale profile: "
                    f"{pass1.get('output') or pass1.get('status')}"
                )

            # Pass 2: Explicitly select target span (or ALL wave audio when start/end omitted;
            # never stay stuck on Pass 1's noise_start..noise_end selection!)
            if args.get("start") is not None or args.get("end") is not None:
                _apply_selection(client, args, auto_select_all=False, require_wave_track=True)
            elif args.get("track") is not None:
                client.send("SelectTracks", {"Track": int(args["track"]), "TrackCount": int(args.get("track_count", 1)), "Mode": "Set"})
                client.send("SelTrackStartToEnd")
            else:
                _select_all_wave_tracks(client)
            pass2 = client.send("NoiseReduction", timeout=90.0)

            res_obj: dict[str, Any] = {
                "ok": bool(pass1["ok"] and pass2["ok"]),
                "noise_profile_span": [noise_s, noise_e],
                "settings": {
                    "noise_gain_db": gain_db,
                    "sensitivity": sens,
                    "freq_smoothing": smooth,
                    "reduction_choice": choice,
                },
                "reloaded_for_settings": reloaded,
                "pass1_profile": pass1,
                "pass2_reduce": pass2,
            }
            if reloaded and prev_active_project:
                res_obj["original_project_path"] = prev_active_project
                res_obj["save_hint"] = (
                    f"Session reloaded from an isolated temp checkpoint; save explicitly to {prev_active_project!r} "
                    "via audacity_project(action='save', path=...) to persist edits back to your project file."
                )
            if needs_reload and not reloaded:
                res_obj["note"] = (
                    "Audacity 3.7.x loads /Effects/NoiseReduction/{Gain,Sensitivity,FreqSmoothing,ReductionChoice} "
                    "at startup. Restart desktop Audacity (or keep reload_if_needed=true in headless mode) to apply changed values."
                )
            return res_obj

        _apply_selection(client, args, auto_select_all=bool(args.get("auto_select", True)), require_wave_track=True)
        if eff == "click_removal":
            return client.send("ClickRemoval", {"Threshold": int(args.get("threshold", 200)), "Width": int(args.get("width", 20))})
        if eff == "repair":
            return client.send("Repair")
        if eff == "clip_fix":
            return client.send("ClipFix", {"THRESHOLD": float(args.get("threshold", 95.0)), "GAIN": float(args.get("gain_db", -9.0))}, timeout=60.0)
        if eff == "reverb":
            return client.send("Reverb", {
                "RoomSize": float(args.get("room_size", 50.0)),
                "Delay": float(args.get("pre_delay_ms", 10.0)),
                "Reverberance": float(args.get("reverberance", 45.0)),
                "HfDamping": float(args.get("hf_damping", 50.0)),
                "ToneLow": float(args.get("tone_low", 100.0)),
                "ToneHigh": float(args.get("tone_high", 100.0)),
                "WetGain": float(args.get("wet_gain_db", -3.0)),
                "DryGain": float(args.get("dry_gain_db", 0.0)),
                "StereoWidth": float(args.get("stereo_width", 100.0)),
                "WetOnly": bool(args.get("wet_only", False)),
            }, timeout=60.0)
        if eff == "echo":
            return client.send("Echo", {"Delay": float(args.get("delay_s", 0.25)), "Decay": float(args.get("decay", 0.4))})
        if eff == "delay":
            return client.send("Delay", {
                "DELAY-TYPE": args.get("delay_type", "Regular"),
                "DGAIN": float(args.get("dgain_db", -6.0)),
                "DELAY": float(args.get("delay_s", 0.25)),
                "PITCH-TYPE": "PitchTempo", "SHIFT": 0.0,
                "NUMBER": int(args.get("repeats", 4)), "CONSTRAIN": "Yes",
            }, timeout=60.0)
        if eff == "phaser":
            return client.send("Phaser", {
                "Stages": int(args.get("stages", 4)), "DryWet": int(args.get("dry_wet", 128)),
                "Freq": float(args.get("freq_hz", 0.5)), "Phase": float(args.get("phase_deg", 0.0)),
                "Depth": int(args.get("depth", 100)), "Feedback": int(args.get("feedback", 0)),
                "Gain": float(args.get("gain_db", -6.0)),
            })
        if eff == "tremolo":
            return client.send("Tremolo", {
                "WAVE": args.get("wave", "Sine"), "PHASE": int(round(float(args.get("phase_deg", 0.0)))),
                "WET": int(args.get("wet_pct", 50)), "LFO": float(args.get("freq_hz", 4.0)),
            })
        if eff == "distortion":
            return client.send("Distortion", {
                "Type": args.get("distortion_type", "Soft Clipping"), "DC Block": False,
                "Threshold dB": float(args.get("threshold", -6.0)), "Noise Floor": -70.0,
                "Parameter 1": float(args.get("param1", 50.0)), "Parameter 2": float(args.get("param2", 50.0)),
                "Repeats": 1,
            })
        if eff == "vocoder":
            return client.send("Vocoder", {
                "DST": 20.0, "MST": "BothChannels", "BANDS": 40,
                "TRACK-VL": 100.0, "NOISE-VL": 0.0, "RADAR-VL": 0.0, "RADAR-F": 100.0,
            }, timeout=60.0)
        raise ValueError(f"Unknown repair/FX effect: {eff}")

    if name == "audacity_generate":
        gen = args["generator"]
        start = float(args.get("start", 0.0))
        dur = float(args.get("duration", 2.0))
        if not (math.isfinite(start) and math.isfinite(dur)) or start < 0 or dur <= 0 or dur > 3600:
            raise ValueError("start must be >= 0 and duration must be > 0 and <= 3600 seconds")

        tracks = client.call("get_info", {"info_type": "Tracks"}) or []
        wave_tracks = [i for i, t in enumerate(tracks) if isinstance(t, dict) and t.get("kind") == "wave"]
        if args.get("new_track") or not wave_tracks:
            client.send("NewStereoTrack" if args.get("stereo") else "NewMonoTrack")
            tracks = client.call("get_info", {"info_type": "Tracks"}) or []
            client.send("SelectTracks", {"Track": len(tracks) - 1, "TrackCount": 1, "Mode": "Set"})
        elif args.get("track") is not None:
            client.send("SelectTracks", {"Track": int(args["track"]), "TrackCount": 1, "Mode": "Set"})
        else:
            client.send("SelectTracks", {"Track": wave_tracks[-1], "TrackCount": 1, "Mode": "Set"})

        client.send("SelectTime", {"Start": start, "End": start + dur, "RelativeTo": "ProjectStart"})

        if gen == "tone":
            res = client.send("Tone", {
                "Frequency": float(args.get("frequency", 440.0)), "Amplitude": float(args.get("amplitude", 0.5)),
                "Waveform": args.get("waveform", "Sine"), "Interpolation": args.get("interpolation", "Linear"),
            })
        elif gen == "chirp":
            res = client.send("Chirp", {
                "StartFreq": float(args.get("frequency", 440.0)), "EndFreq": float(args.get("end_frequency", 1320.0)),
                "StartAmp": float(args.get("amplitude", 0.8)), "EndAmp": float(args.get("end_amplitude", 0.1)),
                "Waveform": args.get("waveform", "Sine"), "Interpolation": args.get("interpolation", "Linear"),
            })
        elif gen == "noise":
            res = client.send("Noise", {"Type": args.get("noise_type", "White"), "Amplitude": float(args.get("amplitude", 0.5))})
        elif gen == "dtmf":
            res = client.send("DtmfTones", {
                "Sequence": str(args.get("sequence", "1234567890")),
                "Duty Cycle": float(args.get("duty_cycle", 55.0)),
                "Amplitude": float(args.get("amplitude", 0.8)),
            })
        elif gen == "pluck":
            res = client.send("Pluck", {"PITCH": int(args.get("pitch_midi", 60)), "FADE": args.get("fade", "Abrupt"), "DUR": dur})
        elif gen == "rhythm_track":
            res = client.send("RhythmTrack", {
                "TEMPO": float(args.get("tempo_bpm", 120.0)), "TIMESIG": int(args.get("timesig", 4)),
                "SWING": 0.0, "BARS": int(args.get("bars", 4)), "CLICK-TRACK-DUR": 0.0, "OFFSET": 0.0,
                "CLICK-TYPE": args.get("click_type", "Metronome"), "HIGH": 84, "LOW": 72,
            })
        elif gen == "risset_drum":
            res = client.send("RissetDrum", {
                "FREQ": float(args.get("frequency", 100.0)), "DECAY": dur, "CF": 500.0,
                "BW": 400.0, "NOISE": 25.0, "GAIN": float(args.get("amplitude", 0.8)),
            })
        elif gen == "silence":
            res = client.send("Silence")
        else:
            raise ValueError(f"Unknown generator: {gen}")

        return {"ok": res["ok"], "result": res, "tracks": client.call("get_info", {"info_type": "Tracks"})}

    if name == "audacity_analyze":
        an = args["analyzer"]
        if an == "measure_audio":
            if args.get("path"):
                p = validate_path(args["path"], must_exist=True)
                return _measure_audio_dsp(p, silence_threshold_db=float(args.get("silence_threshold_db", -45.0)), silence_min_s=float(args.get("silence_min_s", 0.35)))
            tmp_wav = _make_temp_wav("_audmcp_ana_")
            try:
                if args.get("track") is None and (args.get("start") is not None or args.get("end") is not None):
                    client.send("SelAllTracks")
                _apply_selection(client, args, auto_select_all=(args.get("start") is None and args.get("end") is None), require_wave_track=True)
                exp = client.send("Export2", {"Filename": tmp_wav, "NumChannels": 2}, timeout=60.0)
                if not exp["ok"] or not os.path.isfile(tmp_wav):
                    raise RuntimeError(f"Temp export for analysis failed: {exp}")
                return _measure_audio_dsp(tmp_wav, silence_threshold_db=float(args.get("silence_threshold_db", -45.0)), silence_min_s=float(args.get("silence_min_s", 0.35)))
            finally:
                if os.path.exists(tmp_wav):
                    try:
                        os.unlink(tmp_wav)
                    except OSError:
                        pass

        _apply_selection(client, args, auto_select_all=True, require_wave_track=True)
        if an == "find_clipping":
            res = client.send("FindClipping", {
                "Duty Cycle Start": int(args.get("duty_cycle_start", 3)),
                "Duty Cycle End": int(args.get("duty_cycle_end", 3)),
            })
            return {"ok": res["ok"], "result": res, "labels": client.call("get_info", {"info_type": "Labels"})}
        if an == "label_sounds":
            return handle_tool(client, "audacity_label", {"action": "label_sounds", **args})
        if an == "beat_finder":
            res = client.send("BeatFinder", {"THRESVAL": int(args.get("threshold", 65))})
            return {"ok": res["ok"], "result": res, "labels": client.call("get_info", {"info_type": "Labels"})}
        if an == "sample_data_export":
            out_p = validate_path(args.get("out_path") or "/work/sample_data.txt", allow_create_parent=True)
            res = client.send("SampleDataExport", {
                "NUMBER": int(args.get("sample_count", 100)), "UNITS": args.get("units", "dB"),
                "FILENAME": out_p, "FILEFORMAT": "Time", "HEADER": "Minimal", "OPTEXT": "",
                "CHANNEL-LAYOUT": "SameLine", "MESSAGES": "None",
            })
            return {"ok": res["ok"], "path": out_p, "exists": os.path.exists(out_p), "result": res}
        if an == "compare_audio":
            return client.send("CompareAudio", {"Threshold": float(args.get("threshold", 0.001))})
        raise ValueError(f"Unknown analyzer: {an}")

    if name == "audacity_nyquist":
        if args.get("list_presets"):
            return {"presets": NYQUIST_PRESETS}
        preset = args.get("preset")
        if preset is not None and preset not in NYQUIST_PRESETS:
            raise ValueError(f"Unknown Nyquist preset: {preset!r}")
        code = NYQUIST_PRESETS[preset]["code"] if preset else str(args.get("code") or "")
        is_preset = bool(preset)
        code_oneline = validate_nyquist_code(code, is_trusted_preset=is_preset)
        _apply_selection(client, args, auto_select_all=bool(args.get("auto_select", True)), require_wave_track=True)
        res = client.send(
            "NyquistPrompt",
            {"Command": code_oneline, "Version": str(int(args.get("version", 4)))},
            timeout=60.0,
            is_trusted_nyquist_preset=is_preset,
        )
        return {"ok": res["ok"], "preset": preset, "code": code_oneline, "result": res}

    if name == "audacity_plugin":
        act = args["action"]
        if act == "list":
            return client.call("catalog", {
                "query": args.get("query", ""), "kind": "plugins",
                "offset": int(args.get("offset", 0)), "limit": int(args.get("limit", 40)),
            })
        if act == "describe":
            return client.call("describe", {"command_id": args["plugin_id"]})
        if act == "apply":
            pid = str(args["plugin_id"]).strip().rstrip(":")
            if not client.call("is_plugin", {"plugin_id": pid}):
                raise ValueError(
                    f"{pid!r} is not an external LV2/LADSPA studio plugin. "
                    "Use audacity_plugin(action='list') to find plugin IDs."
                )
            _apply_selection(client, args, auto_select_all=bool(args.get("auto_select", True)), require_wave_track=True)
            return client.send(pid, args.get("params") or {}, timeout=90.0)
        raise ValueError(f"Unknown plugin action: {act}")

    if name == "audacity_macro":
        act = args["action"]
        mdir = _macros_dir()
        if act == "list":
            disk_macros = []
            if os.path.isdir(mdir):
                for fn in sorted(os.listdir(mdir)):
                    if fn.endswith(".txt"):
                        disk_macros.append(fn[:-4])
            return {"builtin_presets": {k: len(v) for k, v in BUILTIN_MACROS.items()}, "saved_macros": disk_macros, "macros_dir": mdir}
        mname = str(args.get("name") or "").strip()
        if act == "get":
            if mname in BUILTIN_MACROS:
                return {"name": mname, "source": "builtin", "steps": BUILTIN_MACROS[mname]}
            fp = _macro_file_path(mname)
            if not os.path.isfile(fp):
                raise FileNotFoundError(f"Macro not found: {mname}")
            return {"name": mname, "source": "disk", "path": fp, "steps": _parse_macro_txt(_read_regular_text(fp, MAX_MACRO_TXT_BYTES))}
        if act == "save":
            steps = args.get("steps") or []
            if not isinstance(steps, list) or not steps or len(steps) > MAX_MACRO_STEPS:
                raise ValueError(f"Macro save requires 1..{MAX_MACRO_STEPS} steps")
            fp = _macro_file_path(mname)
            lines = []
            for s in steps:
                if not isinstance(s, dict) or "command" not in s:
                    raise ValueError("Each macro step must be an object with a 'command' field")
                cid, safe_params = enforce_command_policy(
                    s["command"],
                    s.get("params"),
                    allow_create_parent=False,
                )
                if cid in MODAL_BLOCKING_COMMANDS:
                    raise ValueError(
                        f"Macro step {cid!r} opens an interactive modal dialog and is blocked: "
                        f"{MODAL_BLOCKING_COMMANDS[cid]}"
                    )
                lines.append(format_audacity_command(cid, safe_params))
            fd = os.open(fp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            return {"ok": True, "name": mname, "path": fp, "step_count": len(lines)}
        if act == "delete":
            fp = _macro_file_path(mname)
            if os.path.lexists(fp):
                if os.path.islink(fp):
                    raise PermissionError(f"Refusing to delete symlinked macro file: {fp}")
                os.unlink(fp)
                return {"ok": True, "deleted": mname}
            return {"ok": False, "error": f"Macro not found on disk: {mname}"}
        if act == "run":
            if mname in BUILTIN_MACROS:
                steps = BUILTIN_MACROS[mname]
            else:
                fp = _macro_file_path(mname)
                if not os.path.isfile(fp):
                    raise FileNotFoundError(f"Macro not found: {mname}")
                steps = _parse_macro_txt(_read_regular_text(fp, MAX_MACRO_TXT_BYTES))
            batch_steps = [{"command_id": s["command"], "params": s.get("params") or {}} for s in steps]
            return handle_tool(client, "audacity_batch", {
                "steps": batch_steps,
                "stop_on_error": bool(args.get("stop_on_error", True)),
                "rollback_on_error": bool(args.get("rollback_on_error", False)),
                "inspect_after": True,
            })
        raise ValueError(f"Unknown macro action: {act}")

    if name == "audacity_preferences":
        act = args["action"]
        if act == "list":
            return client.call("catalog", {"query": args.get("query", ""), "kind": "preferences", "limit": 200})
        if act == "get":
            return client.send("GetPreference", {"Name": str(args["name"])})
        if act == "set":
            return client.send("SetPreference", {
                "Name": str(args["name"]),
                "Value": str(args["value"]),
                "Reload": bool(args.get("reload", False)),
            })
        raise ValueError(f"Unknown preferences action: {act}")

    if name == "audacity_catalog":
        return client.call("catalog", {
            "query": args.get("query", ""), "kind": args.get("kind", "all"),
            "offset": int(args.get("offset", 0)), "limit": int(args.get("limit", 40)),
        })

    if name == "audacity_help":
        return client.call("describe", {"command_id": str(args["command_id"])})

    if name == "audacity_exec":
        return client.send(
            str(args["command_id"]).strip(),
            dict(args.get("params") or {}),
            timeout=max(1.0, min(300.0, float(args.get("timeout", 30.0)))),
            allow_modal=False,
        )

    if name == "audacity_batch":
        steps = args.get("steps") or []
        if len(steps) > 200:
            raise ValueError("Batch exceeds 200-step ceiling")
        stop_on_error = bool(args.get("stop_on_error", True))
        rollback = bool(args.get("rollback_on_error", False))
        results = []
        succeeded_mutating = 0
        failed_at = None

        for idx, step in enumerate(steps):
            cid = str(step["command_id"]).strip()
            params = dict(step.get("params") or {})
            timeout = max(1.0, min(300.0, float(step.get("timeout", 45.0))))
            try:
                res = handle_tool(client, "audacity_exec", {"command_id": cid, "params": params, "timeout": timeout})
                results.append({"step": idx, "command_id": cid, "ok": bool(res.get("ok")), "elapsed_ms": res.get("elapsed_ms"), "status": res.get("status"), "output": res.get("output", "")[:300]})
                if res.get("ok"):
                    if not cid.startswith(("Get", "Select", "Sel", "Help")):
                        succeeded_mutating += 1
                else:
                    failed_at = idx
                    if stop_on_error:
                        break
            except Exception as exc:
                results.append({"step": idx, "command_id": cid, "ok": False, "error": str(exc)})
                failed_at = idx
                if stop_on_error:
                    break

        rolled_back = 0
        if failed_at is not None and rollback and succeeded_mutating > 0:
            for _ in range(succeeded_mutating):
                try:
                    client.send("Undo")
                    rolled_back += 1
                except Exception:
                    break

        out: dict[str, Any] = {
            "ok": failed_at is None,
            "steps_requested": len(steps),
            "steps_executed": len(results),
            "failed_at": failed_at,
            "rolled_back_steps": rolled_back,
            "results": results,
        }
        if args.get("inspect_after"):
            out["state"] = {
                "tracks": client.call("get_info", {"info_type": "Tracks"}),
                "selection": client.call("get_info", {"info_type": "Selection"}),
            }
        return out

    if name == "audacity_learn":
        act = args["action"]
        if act == "stats":
            return client.call("ledger", {"action": "stats"})
        if act == "search":
            return client.call("ledger", {
                "action": "search", "query": args.get("query", ""),
                "kind": args.get("kind"), "limit": int(args.get("limit", 25)),
            })
        if act in ("record_recipe", "record_quirk"):
            return client.call("ledger", {
                "action": "record",
                "kind": "recipe" if act == "record_recipe" else "quirk",
                "title": str(args["title"]),
                "detail": str(args["detail"]),
                "commands": args.get("commands") or ["*"],
                "remediation": str(args.get("remediation", "")),
                "source": "agent",
            })
        raise ValueError(f"Unknown learn action: {act}")

    raise ValueError(f"Unknown tool: {name}")


# ---------------------------------------------------------------------------
# Bounded Stdio JSON-RPC 2.0 MCP Transport Loop
# ---------------------------------------------------------------------------

def _send_rpc(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    client = DaemonClient()
    stdin_buf = sys.stdin.buffer
    while True:
        raw_bytes = stdin_buf.readline(MAX_MCP_LINE_BYTES + 1)
        if not raw_bytes:
            break
        if len(raw_bytes) > MAX_MCP_LINE_BYTES:
            _send_rpc({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request line exceeds 4 MiB ceiling"}})
            while raw_bytes and not raw_bytes.endswith(b"\n"):
                raw_bytes = stdin_buf.readline(65536)
            continue
        if not raw_bytes.strip():
            continue
        try:
            msg = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
            _send_rpc({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        if not isinstance(msg, dict):
            _send_rpc({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
            continue

        mid = msg.get("id")
        method = msg.get("method", "")

        if method == "initialize":
            _send_rpc({
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "protocolVersion": MCP_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            })
        elif method in ("notifications/initialized", "notifications/cancelled"):
            continue
        elif method == "ping":
            _send_rpc({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method == "tools/list":
            _send_rpc({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = msg.get("params")
            if not isinstance(params, dict):
                _send_rpc({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Invalid params"}})
                continue
            tname = params.get("name")
            if not isinstance(tname, str) or not tname.strip():
                _send_rpc({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Tool name must be a non-empty string"}})
                continue
            raw_args = params.get("arguments")
            targs = {} if raw_args is None else raw_args
            if not isinstance(targs, dict):
                _send_rpc({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Tool arguments must be an object"}})
                continue
            try:
                with client.transaction():
                    result = handle_tool(client, tname, targs)
                text = json.dumps(result, ensure_ascii=False, indent=2) if not isinstance(result, str) else result
                _send_rpc({
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {"content": [{"type": "text", "text": text}]},
                })
            except Exception as exc:
                _send_rpc({
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                    },
                })
        elif mid is not None:
            _send_rpc({
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })
    return 0


if __name__ == "__main__":
    sys.exit(main())
