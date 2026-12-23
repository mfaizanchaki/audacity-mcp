#!/usr/bin/env python3
"""
Persistent self-learning ledger for audacity-mcp.
Stores empirically verified Audacity 3.7.x quirks, verified command recipes,
and runtime self-healing events in JSONL with atomic writes and strict size bounds.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any

DEFAULT_LEDGER_PATH = os.environ.get(
    "AUDACITY_LEDGER_PATH",
    "/state/data/audacity-mcp/knowledge.jsonl",
)

MAX_LEDGER_ENTRIES = 500
MAX_FIELD_CHARS = 2000

SEED_ENTRIES: list[dict[str, Any]] = [
    {
        "id": "seed-module-datetime",
        "kind": "quirk",
        "commands": ["*"],
        "title": "mod-script-pipe requires exact [ModuleDateTime] mtime match",
        "detail": (
            "Audacity 3.7.x resets [Module] mod-script-pipe=1 to 4 (kModuleNew) unless "
            "[ModuleDateTime] mod-script-pipe matches the exact ISO mtime of mod-script-pipe.so."
        ),
        "remediation": "entrypoint.sh and engine.py sync [ModuleDateTime] before launch.",
        "source": "verified-3.7",
    },
    {
        "id": "seed-menus-json-escape",
        "kind": "quirk",
        "commands": ["GetInfo"],
        "title": "GetInfo Type=Menus emits invalid JSON backslash escapes",
        "detail": (
            "Audacity 3.7.x escapes underscores in LADSPA paths as \\_ inside JSON strings "
            "(for example impulse\\_1885.so), causing strict JSON parsers to fail."
        ),
        "remediation": "Engine automatically sanitizes invalid backslash escapes before json.loads().",
        "source": "verified-3.7",
    },
    {
        "id": "seed-bare-xvfb-modal",
        "kind": "quirk",
        "commands": ["*"],
        "title": "Bare Xvfb lacks EWMH _NET_ACTIVE_WINDOW for xdotool windowactivate",
        "detail": (
            "Under bare Xvfb without a window manager, xdotool windowactivate fails. "
            "Blocking dialogs require windowfocus + bottom-right button click + Return/Escape."
        ),
        "remediation": "Engine runs a universal bare-Xvfb modal healer on boot and during commands.",
        "source": "verified-3.7",
    },
    {
        "id": "seed-compressor-limiter-casing",
        "kind": "quirk",
        "commands": ["Compressor", "Limiter", "LegacyCompressor", "LegacyLimiter"],
        "title": "Modern 3.7 Compressor/Limiter use camelCase keys; Legacy uses PascalCase/KEBAB",
        "detail": (
            "Audacity 3.7 Compressor uses thresholdDb, compressionRatio, attackMs, releaseMs, "
            "kneeWidthDb, lookaheadMs, makeupGainDb. Limiter uses thresholdDb, makeupTargetDb, "
            "kneeWidthDb, lookaheadMs, releaseMs. LegacyCompressor uses Threshold/Ratio/AttackTime."
        ),
        "remediation": "Use audacity_dynamics or inspect exact keys via audacity_help.",
        "source": "verified-3.7",
    },
    {
        "id": "seed-nyquist-param-casing",
        "kind": "quirk",
        "commands": [
            "High-passFilter", "Low-passFilter", "NotchFilter", "ShelfFilter",
            "NoiseGate", "ClipFix", "AdjustableFade", "CrossfadeTracks",
            "Delay", "Tremolo", "LabelSounds", "RegularIntervalLabels",
        ],
        "title": "Built-in Nyquist plugins use SCREAMING-KEBAB parameter keys",
        "detail": (
            "High-passFilter/Low-passFilter take FREQUENCY and ROLLOFF (dB6..dB48); "
            "NoiseGate takes MODE, THRESHOLD, LEVEL-REDUCTION, ATTACK, HOLD, DECAY; "
            "ShelfFilter takes TYPE (Low|High), HZ, GAIN."
        ),
        "remediation": "Check audacity_help before calling raw audacity_exec on Nyquist plugins.",
        "source": "verified-3.7",
    },
    {
        "id": "seed-nyquist-modal-return",
        "kind": "quirk",
        "commands": ["NyquistPrompt", "MeasureRms"],
        "title": "Nyquist string/number return values pop a blocking OK modal dialog",
        "detail": (
            "MeasureRms and NyquistPrompt expressions returning strings or numbers display "
            "a modal wxMessageDialog that blocks mod-script-pipe until dismissed. Returning "
            "*track* (audio) or a label list ((t0 t1 \"text\")) never pops a modal."
        ),
        "remediation": (
            "Use audacity_analyze(analyzer='measure_audio') for non-modal LUFS/RMS/Peak. "
            "In headless mode, the X11 watchdog auto-dismisses unexpected modals."
        ),
        "source": "verified-3.7",
    },
    {
        "id": "seed-filter-curve-points",
        "kind": "recipe",
        "commands": ["FilterCurve", "GraphicEq"],
        "title": "FilterCurve accepts inline f0/v0..fN/vN frequency/gain control points",
        "detail": (
            "Example: FilterCurve: f0=80 v0=-24 f1=120 v1=0 f2=3500 v2=3 f3=12000 v3=2 "
            "FilterLength=8191 InterpolateLin=0 InterpolationMethod=B-spline"
        ),
        "remediation": "Use audacity_eq_filter(effect='filter_curve', points=[{freq, db}, ...]).",
        "source": "verified-3.7",
    },
    {
        "id": "seed-noise-reduction-2pass",
        "kind": "recipe",
        "commands": ["NoiseReduction"],
        "title": "NoiseReduction 3.7.x reads Gain/ReductionChoice prefs at startup and caches profiles in RAM",
        "detail": (
            "Audacity 3.7.x NoiseReductionBase::Settings::PrefsIO reads [Effects/NoiseReduction] "
            "Gain, Sensitivity, FreqSmoothing, and ReductionChoice (0=Reduce, 1=Residue) at startup, "
            "not mid-session. Pass 1 on a noise-only selection captures the profile; Pass 2 reduces target audio."
        ),
        "remediation": (
            "Use audacity_repair_fx(effect='noise_reduction', noise_start=..., noise_end=...), which writes "
            "exact 3.7.x keys, checkpoint-reloads headless Audacity if settings changed or a profile was cached, "
            "and explicitly selects full wave audio for Pass 2 when start/end are omitted."
        ),
        "source": "verified-3.7",
    },
    {
        "id": "seed-selection-required",
        "kind": "quirk",
        "commands": ["Amplify", "Normalize", "LoudnessNormalization", "Compressor", "Limiter", "Reverb"],
        "title": "Effects silently no-op or fail if no wave region/track is selected",
        "detail": (
            "Audacity effects operate strictly on the active time and wave-track selection. "
            "If Selection Start == End or no wave track is selected, effects do nothing."
        ),
        "remediation": "Domain tools auto-select all wave tracks when auto_select=True and selection is empty.",
        "source": "verified-3.7",
    },
    {
        "id": "seed-crash-recovery-quarantine",
        "kind": "quirk",
        "commands": ["*"],
        "title": "Unclean exit leaves .aup3unsaved files triggering Automatic Crash Recovery",
        "detail": (
            "A SIGKILL leaves *.aup3unsaved files that cause Audacity to block on "
            "Automatic Crash Recovery on next boot."
        ),
        "remediation": (
            "Supervisor quarantines .aup3unsaved databases to recovered_unsaved/ instead of "
            "deleting them, strips stale [ActiveProjects], and exposes audacity_project(action='list_recovered')."
        ),
        "source": "verified-3.7",
    },
    {
        "id": "seed-classic-filters-segfault",
        "kind": "quirk",
        "commands": ["ClassicFilters"],
        "title": "Legacy ClassicFilters built-in segfaults under headless Audacity 3.7.7 pipe",
        "detail": (
            "Ubuntu 26.04 audacity 3.7.7 triggers a wxDebugReport crash dialog when Legacy "
            "ClassicFilters is invoked over mod-script-pipe."
        ),
        "remediation": (
            "audacity_eq_filter(effect='classic_filters') transparently executes exact Nth-order "
            "Butterworth lowpass/highpass in Nyquist DSP with zero crash; engine also detects "
            "'Debug report' dialogs immediately and auto-restarts."
        ),
        "source": "verified-3.7",
    },
    {
        "id": "seed-clickremoval-untitled-modal",
        "kind": "quirk",
        "commands": ["ClickRemoval"],
        "title": "ClickRemoval pops an untitled (has no name) dialog when no clicks are found",
        "detail": (
            "On clean audio without impulsive clicks, Audacity shows an untitled X11 modal "
            "'Algorithm not effective on this audio. Nothing changed.' with a full-width OK button."
        ),
        "remediation": (
            "Bare-Xvfb modal watchdog matches both titled and (has no name) dialogs and auto-dismisses "
            "within ~1.2s without poisoning the pipe."
        ),
        "source": "verified-3.7",
    },
    {
        "id": "seed-aup3-bound-detach",
        "kind": "quirk",
        "commands": ["SaveProject2", "OpenProject2"],
        "title": "SaveProject2 binds .aup3; dirty windows cause OpenProject2 to spawn a detached window",
        "detail": (
            "In Audacity 3.7.x, SaveProject2 binds the active window to the saved .aup3 SQLite DB. "
            "Calling OpenProject2 while a project is bound or has Undo history opens a second window "
            "while mod-script-pipe remains attached to window #1."
        ),
        "remediation": (
            "audacity_project(action='new'|'open') detaches bound/dirty headless windows cleanly "
            "before OpenProject2 and recognizes auto-healed 'Project Recovered' snapshots."
        ),
        "source": "verified-3.7",
    },
    {
        "id": "seed-label-track-selection-export",
        "kind": "quirk",
        "commands": ["AddLabel", "Export2"],
        "title": "AddLabel traps SelectAll focus inside the label box, causing 0.0s exports",
        "detail": (
            "After AddLabel/SetLabel, keyboard focus remains in the label text editor so SelectAll "
            "does not select wave tracks and Export2 writes a 0-sample header."
        ),
        "remediation": (
            "Server explicitly selects wave tracks via SelectTracks + SelectTime after label edits "
            "and before full-project exports, verifying duration_s > 0 via ffprobe."
        ),
        "source": "verified-3.7",
    },
    {
        "id": "seed-cold-boot-plugin-scan-pipe",
        "kind": "quirk",
        "commands": ["*"],
        "title": "Cold-boot plugin scan exits Audacity 3.7.x PipeServer before FIFO attach",
        "detail": (
            "On a brand-new state directory without pluginregistry.cfg, Audacity 3.7.x scans LV2/LADSPA "
            "plugins in a child worker during startup, leaving /tmp/audacity_script_pipe.to.<uid> returning ENXIO."
        ),
        "remediation": (
            "AudacityEngine.start() detects first-boot ENXIO once pluginregistry.cfg is written and "
            "automatically performs one clean warm restart to attach mod-script-pipe."
        ),
        "source": "verified-3.7",
    },
]


class KnowledgeLedger:
    """Thread-safe persistent JSONL ledger for self-learning quirks, heals, and recipes."""

    def __init__(self, path: str | None = None) -> None:
        self.path = path or os.environ.get("AUDACITY_LEDGER_PATH", DEFAULT_LEDGER_PATH)
        self._lock = threading.RLock()
        self._entries: list[dict[str, Any]] = []
        self._by_id: dict[str, dict[str, Any]] = {}
        self._load_or_seed()

    def _ensure_parent(self) -> None:
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)

    def _load_or_seed(self) -> None:
        with self._lock:
            self._entries.clear()
            self._by_id.clear()
            if os.path.isfile(self.path) and not os.path.islink(self.path):
                try:
                    with open(self.path, "r", encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                item = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            if isinstance(item, dict) and item.get("id"):
                                self._upsert_mem(item)
                except OSError:
                    pass

            added = False
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            for seed in SEED_ENTRIES:
                if seed["id"] not in self._by_id:
                    rec = dict(seed)
                    rec.setdefault("count", 1)
                    rec.setdefault("created_at", now)
                    rec.setdefault("updated_at", now)
                    self._upsert_mem(rec)
                    added = True
            if added or not os.path.exists(self.path):
                self._flush_unlocked()

    def _upsert_mem(self, item: dict[str, Any]) -> None:
        eid = str(item["id"])
        if eid in self._by_id:
            self._by_id[eid].update(item)
        else:
            self._by_id[eid] = item
            self._entries.append(item)
            # Cap non-seed runtime growth cleanly
            if len(self._entries) > MAX_LEDGER_ENTRIES:
                seed_ids = {s["id"] for s in SEED_ENTRIES}
                for idx, e in enumerate(self._entries):
                    if e.get("id") not in seed_ids:
                        removed = self._entries.pop(idx)
                        self._by_id.pop(str(removed.get("id")), None)
                        break

    def _flush_unlocked(self) -> None:
        try:
            self._ensure_parent()
            tmp = f"{self.path}.tmp.{os.getpid()}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for entry in self._entries:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def record(
        self,
        kind: str,
        title: str,
        detail: str,
        commands: list[str] | None = None,
        remediation: str = "",
        entry_id: str | None = None,
        source: str = "runtime",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            t_clean = str(title)[:MAX_FIELD_CHARS]
            d_clean = str(detail)[:MAX_FIELD_CHARS]
            r_clean = str(remediation)[:MAX_FIELD_CHARS]
            cmds = [str(c)[:128] for c in (commands or ["*"])[:20]]
            if entry_id:
                eid = str(entry_id)[:80]
            else:
                digest = hashlib.sha256(f"{kind}|{t_clean}|{','.join(cmds)}".encode("utf-8")).hexdigest()[:12]
                eid = f"{kind}-{digest}"

            if eid in self._by_id:
                rec = self._by_id[eid]
                rec["count"] = int(rec.get("count", 1)) + 1
                rec["updated_at"] = now
                if d_clean:
                    rec["detail"] = d_clean
                if r_clean:
                    rec["remediation"] = r_clean
                if meta:
                    rec["meta"] = {**(rec.get("meta") or {}), **meta}
            else:
                rec = {
                    "id": eid,
                    "kind": str(kind)[:32],
                    "commands": cmds,
                    "title": t_clean,
                    "detail": d_clean,
                    "remediation": r_clean,
                    "source": str(source)[:32],
                    "count": 1,
                    "created_at": now,
                    "updated_at": now,
                }
                if meta:
                    rec["meta"] = meta
                self._upsert_mem(rec)
            self._flush_unlocked()
            return dict(rec)

    def record_heal(
        self,
        event_type: str,
        title: str,
        detail: str,
        command: str = "*",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        eid = f"heal-{event_type}-{command}".lower().replace(" ", "_")[:80]
        return self.record(
            kind="heal",
            title=title,
            detail=detail,
            commands=[command],
            entry_id=eid,
            source="self-healer",
            meta=meta,
        )

    def tips_for(self, command_id: str) -> list[dict[str, Any]]:
        cid_l = command_id.lower()
        with self._lock:
            return [
                dict(e)
                for e in self._entries
                if cid_l in [c.lower() for c in e.get("commands", [])]
            ]

    def search(
        self,
        query: str = "",
        kind: str | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        q = query.strip().lower()
        lim = max(1, min(int(limit), 100))
        with self._lock:
            out = []
            for e in reversed(self._entries):
                if kind and e.get("kind") != kind:
                    continue
                if q:
                    blob = json.dumps(e, ensure_ascii=False).lower()
                    if q not in blob:
                        continue
                out.append(dict(e))
                if len(out) >= lim:
                    break
            return out

    def stats(self) -> dict[str, Any]:
        with self._lock:
            by_kind: dict[str, int] = {}
            total_heals = 0
            recent_heals: list[dict[str, Any]] = []
            for e in self._entries:
                k = str(e.get("kind", "unknown"))
                by_kind[k] = by_kind.get(k, 0) + 1
                if k == "heal":
                    total_heals += int(e.get("count", 1))
                    recent_heals.append({
                        "id": e["id"],
                        "title": e["title"],
                        "count": e.get("count", 1),
                        "updated_at": e.get("updated_at"),
                    })
            recent_heals.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
            return {
                "ledger_path": self.path,
                "total_entries": len(self._entries),
                "by_kind": by_kind,
                "total_heal_events": total_heals,
                "recent_heals": recent_heals[:10],
            }
