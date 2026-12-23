#!/usr/bin/env python3
"""
End-to-End Live 1:1 Verification & Self-Healing Chaos Test Suite for audacity-mcp.
Runs against a REAL Audacity 3.7.x MCP server over stdio JSON-RPC 2.0 (zero mocks).

Usage:
  Container mode:
    python3 tests/test_live_e2e.py --cmd ./scripts/docker-ctl.sh mcp \\
      --chaos-kill-cmd "docker exec audacity-mcp-shared kill -9"
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from typing import Any


class McpClient:
    def __init__(self, cmd: list[str]) -> None:
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._id = 0

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        req = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            req["params"] = params
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            err = self.proc.stderr.read() if self.proc.stderr else ""
            raise RuntimeError(f"MCP server exited unexpectedly. stderr={err}")
        return json.loads(line)

    def tool(self, name: str, args: dict[str, Any] | None = None, expect_error: bool = False) -> Any:
        resp = self.rpc("tools/call", {"name": name, "arguments": args or {}})
        res = resp.get("result") or {}
        is_err = bool(res.get("isError"))
        text = ((res.get("content") or [{}])[0]).get("text", "")
        if expect_error:
            if not is_err:
                raise AssertionError(f"Expected error from {name}({args}), got OK: {text[:300]}")
            return text
        if is_err:
            raise AssertionError(f"Tool {name} failed unexpectedly: {text}")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


class Runner:
    def __init__(self) -> None:
        self.passed = 0
        self.failed: list[tuple[str, str]] = []

    def check(self, label: str, fn) -> Any:
        t0 = time.time()
        try:
            val = fn()
            dt = (time.time() - t0) * 1000
            self.passed += 1
            print(f"[PASS] {label:54s} ({dt:6.0f} ms)", flush=True)
            return val
        except Exception as exc:
            dt = (time.time() - t0) * 1000
            self.failed.append((label, str(exc)))
            print(f"[FAIL] {label:54s} ({dt:6.0f} ms) -> {exc}", flush=True)
            return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cmd", nargs="+", default=["python3", "-m", "audacity_mcp"])
    ap.add_argument("--chaos-kill-cmd", default="", help="Optional command prefix to SIGKILL audacity PID")
    args = ap.parse_args()

    client = McpClient(args.cmd)
    r = Runner()
    test_dir = f"/work/test_run_{int(time.time())}"

    try:
        def t_handshake():
            init = client.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
            assert init["result"]["serverInfo"]["name"] == "audacity-mcp"
            tools = client.rpc("tools/list")["result"]["tools"]
            assert len(tools) == 26, f"Expected 26 tools, got {len(tools)}"
            return len(tools)
        r.check("01. MCP initialize + tools/list (26 tools)", t_handshake)

        def t_status_catalog():
            st = client.tool("audacity_status")
            assert st["alive"] is True
            assert st["catalog"]["commands"] >= 450
            assert st["catalog"]["menus"] >= 600
            assert st["catalog"]["preferences"] >= 60
            cat = client.tool("audacity_catalog", {"query": "Compressor", "kind": "all"})
            assert cat["total"] >= 2
            hlp = client.tool("audacity_help", {"command_id": "Compressor"})
            assert hlp["found"] is True
            assert any(t["id"] == "seed-compressor-limiter-casing" for t in hlp["learned_tips"])
            typo = client.tool("audacity_help", {"command_id": "Compresor"})
            assert typo["found"] is False and "Compressor" in typo["suggestions"]
            return st["catalog"]
        r.check("02. Live status + 100% catalog + help + fuzzy tips", t_status_catalog)

        def t_generate_tracks():
            client.tool("audacity_project", {"action": "new"})
            client.tool("audacity_generate", {"generator": "tone", "frequency": 440, "amplitude": 0.4, "duration": 3.0})
            client.tool("audacity_generate", {"generator": "noise", "noise_type": "Pink", "amplitude": 0.1, "duration": 3.0, "new_track": True})
            client.tool("audacity_generate", {"generator": "chirp", "frequency": 220, "end_frequency": 880, "duration": 2.0, "new_track": True})
            client.tool("audacity_generate", {"generator": "dtmf", "sequence": "1234", "duty_cycle": 55, "duration": 1.5, "new_track": True})
            client.tool("audacity_track", {"action": "set", "track": 0, "name": "Lead440", "pan": -0.25, "volume_db": -3.0})
            insp = client.tool("audacity_inspect", {"what": "all", "waveform_stats": True})
            assert len(insp["tracks"]) == 4
            assert insp["tracks"][0]["name"] == "Lead440"
            assert insp["waveform_stats"]["loudness"]["integrated_lufs"] is not None
            return insp["tracks"][0]["name"]
        r.check("03. Generators (Tone/Noise/Chirp/DTMF) + Track + Stats", t_generate_tracks)

        def t_edit_env_labels():
            client.tool("audacity_project", {"action": "new"})
            client.tool("audacity_generate", {"generator": "tone", "frequency": 440, "amplitude": 0.5, "duration": 4.0})
            client.tool("audacity_edit", {"action": "split", "track": 0, "start": 2.0, "end": 2.0})
            clips = client.tool("audacity_inspect", {"what": "clips"})["clips"]
            assert len(clips) >= 2
            client.tool("audacity_edit", {"action": "join", "track": 0, "start": 0.0, "end": 4.0})
            client.tool("audacity_envelope", {"action": "set_points", "track": 0, "points": [{"time": 1.0, "value": 0.4}, {"time": 3.0, "value": 0.9}]})
            envs = client.tool("audacity_inspect", {"what": "envelopes"})["envelopes"]
            assert len(envs) >= 1 and len(envs[0]["points"]) >= 2
            client.tool("audacity_envelope", {"action": "fade_in", "track": 0, "start": 0.0, "end": 0.5})
            client.tool("audacity_envelope", {"action": "studio_fade_out", "track": 0, "start": 3.5, "end": 4.0})
            client.tool("audacity_label", {"action": "batch_add", "labels": [
                {"start": 0.0, "end": 2.0, "text": "Intro"},
                {"start": 2.0, "end": 4.0, "text": "Body"},
            ]})
            exp = client.tool("audacity_label", {"action": "export_txt", "path": f"{test_dir}/labels.txt"})
            assert exp["count"] == 2
            return exp
        r.check("04. Edit (split/join) + Envelopes + Fades + Labels", t_edit_env_labels)

        def t_dynamics_acoustic():
            client.tool("audacity_project", {"action": "new"})
            client.tool("audacity_generate", {"generator": "tone", "frequency": 440, "amplitude": 0.25, "duration": 3.0})
            client.tool("audacity_dynamics", {"effect": "loudness_normalize", "lufs_level": -16.0})
            after_lufs = client.tool("audacity_analyze", {"analyzer": "measure_audio"})
            lufs = after_lufs["loudness"]["integrated_lufs"]
            assert lufs is not None and -17.5 <= lufs <= -14.5
            client.tool("audacity_dynamics", {"effect": "compressor", "threshold_db": -18, "compression_ratio": 4})
            client.tool("audacity_dynamics", {"effect": "limiter", "threshold_db": -2.0, "makeup_target_db": -1.0})
            client.tool("audacity_dynamics", {"effect": "normalize", "peak_db": -1.0})
            pk = client.tool("audacity_analyze", {"analyzer": "measure_audio"})["stats"]["peak_level_db"]
            assert pk is not None and -1.5 <= pk <= -0.5
            client.tool("audacity_dynamics", {"effect": "noise_gate", "threshold_db": -40})
            return {"lufs": lufs, "peak_db": pk}
        r.check("05. Dynamics + verified -16 LUFS & -1 dBFS metering", t_dynamics_acoustic)

        def t_eq_filters():
            client.tool("audacity_project", {"action": "new"})
            client.tool("audacity_generate", {"generator": "noise", "noise_type": "White", "amplitude": 0.4, "duration": 2.0})
            client.tool("audacity_eq_filter", {"effect": "filter_curve", "points": [
                {"freq": 80, "db": -24}, {"freq": 200, "db": 0}, {"freq": 4000, "db": 0}, {"freq": 8000, "db": -18}
            ]})
            client.tool("audacity_eq_filter", {"effect": "high_pass", "frequency": 100, "rolloff": "dB24"})
            client.tool("audacity_eq_filter", {"effect": "low_pass", "frequency": 6000, "rolloff": "dB24"})
            client.tool("audacity_eq_filter", {"effect": "notch", "frequency": 1000, "q": 5})
            client.tool("audacity_eq_filter", {"effect": "shelf", "shelf_type": "High", "frequency": 3000, "gain_db": 2})
            client.tool("audacity_eq_filter", {"effect": "bass_and_treble", "bass_db": 2, "treble_db": -1})
            client.tool("audacity_eq_filter", {"effect": "classic_filters", "classic_type": "Butterworth", "classic_subtype": "Lowpass", "order": 4, "frequency": 5000})
            return True
        r.check("06. EQ & Filters (FilterCurve/HP/LP/Notch/Shelf/Classic)", t_eq_filters)

        def t_noise_reduction():
            client.tool("audacity_project", {"action": "new"})
            client.tool("audacity_generate", {"generator": "noise", "noise_type": "Pink", "amplitude": 0.25, "duration": 4.0})
            client.tool("audacity_generate", {"generator": "tone", "frequency": 440, "amplitude": 0.5, "start": 1.5, "duration": 2.0, "new_track": True})
            client.tool("audacity_track", {"action": "mix_and_render"})
            before_noise = client.tool("audacity_analyze", {"analyzer": "measure_audio", "start": 0.1, "end": 1.1})
            before_tail = client.tool("audacity_analyze", {"analyzer": "measure_audio", "start": 3.6, "end": 3.95})
            # Omit start/end intentionally to verify Pass 2 reduces full track (not just 0.0..1.2)
            nr = client.tool("audacity_repair_fx", {
                "effect": "noise_reduction",
                "noise_start": 0.0, "noise_end": 1.2,
                "noise_gain_db": 18.0, "sensitivity": 6.0, "freq_smoothing": 3,
            })
            assert nr["ok"] is True
            after_noise = client.tool("audacity_analyze", {"analyzer": "measure_audio", "start": 0.1, "end": 1.1})
            after_tail = client.tool("audacity_analyze", {"analyzer": "measure_audio", "start": 3.6, "end": 3.95})
            drop_db = before_noise["stats"]["rms_level_db"] - after_noise["stats"]["rms_level_db"]
            tail_drop_db = before_tail["stats"]["rms_level_db"] - after_tail["stats"]["rms_level_db"]
            assert drop_db >= 14.0, f"Expected >=14 dB real NR drop, got {drop_db:.2f} dB"
            assert tail_drop_db >= 14.0, f"Pass 2 failed to cover tail outside profile span: {tail_drop_db:.2f} dB"
            return {"noise_drop_db": round(drop_db, 2), "tail_drop_db": round(tail_drop_db, 2), "reloaded": nr.get("reloaded_for_settings")}
        r.check("07. 2-Pass NoiseReduction (verified >=14 dB full-track drop)", t_noise_reduction)

        def t_time_pitch_fx():
            client.tool("audacity_project", {"action": "new"})
            client.tool("audacity_generate", {"generator": "tone", "frequency": 440, "amplitude": 0.4, "duration": 2.0})
            client.tool("audacity_time_pitch", {"effect": "change_tempo", "percentage": 10.0, "sbsms": False})
            client.tool("audacity_time_pitch", {"effect": "change_pitch", "semitones": 2.0, "sbsms": False})
            client.tool("audacity_time_pitch", {"effect": "reverse"})
            client.tool("audacity_time_pitch", {"effect": "invert"})
            client.tool("audacity_repair_fx", {"effect": "reverb", "room_size": 40, "wet_gain_db": -6})
            client.tool("audacity_repair_fx", {"effect": "echo", "delay_s": 0.2, "decay": 0.3})
            client.tool("audacity_repair_fx", {"effect": "delay", "delay_s": 0.15, "repeats": 3})
            client.tool("audacity_repair_fx", {"effect": "phaser", "stages": 4})
            client.tool("audacity_repair_fx", {"effect": "tremolo", "freq_hz": 5.0})
            client.tool("audacity_repair_fx", {"effect": "distortion", "distortion_type": "Soft Clipping"})
            client.tool("audacity_repair_fx", {"effect": "click_removal", "threshold": 200, "width": 20})
            client.tool("audacity_repair_fx", {"effect": "clip_fix", "threshold": 95, "gain_db": -3})
            return True
        r.check("08. Time/Pitch + Creative & Repair FX suite", t_time_pitch_fx)

        def t_nyquist_plugins():
            client.tool("audacity_project", {"action": "new"})
            client.tool("audacity_generate", {"generator": "tone", "frequency": 440, "amplitude": 0.8, "duration": 2.0})
            before = client.tool("audacity_analyze", {"analyzer": "measure_audio"})["stats"]["peak_level_db"]
            ny = client.tool("audacity_nyquist", {"code": "(mult *track* 0.5)"})
            assert ny["ok"] is True
            after = client.tool("audacity_analyze", {"analyzer": "measure_audio"})["stats"]["peak_level_db"]
            assert 5.5 <= (before - after) <= 6.5
            client.tool("audacity_nyquist", {"preset": "soft_clip_tanh"})
            pl = client.tool("audacity_plugin", {"action": "list", "query": "Zam"})
            assert pl["total"] >= 5
            ap = client.tool("audacity_plugin", {"action": "apply", "plugin_id": "Zamcomp"})
            assert ap["ok"] is True
            return True
        r.check("09. Nyquist Lisp DSP (verified -6 dB) + LV2 Zamcomp", t_nyquist_plugins)

        def t_multiformat_export():
            client.tool("audacity_project", {"action": "new"})
            client.tool("audacity_generate", {"generator": "tone", "frequency": 440, "amplitude": 0.5, "duration": 3.0})
            client.tool("audacity_label", {"action": "batch_add", "labels": [
                {"start": 0.0, "end": 1.5, "text": "PartOne"},
                {"start": 1.5, "end": 3.0, "text": "PartTwo"},
            ]})
            w24 = client.tool("audacity_export", {"path": f"{test_dir}/out_24b.wav", "channels": 1, "sample_rate": 48000, "bit_depth": "24"})
            assert w24["verified"]["codec"] == "pcm_s24le" and w24["verified"]["sample_rate"] == 48000
            assert client.tool("audacity_export", {"path": f"{test_dir}/out.flac", "channels": 1})["verified"]["codec"] == "flac"
            assert client.tool("audacity_export", {"path": f"{test_dir}/out.mp3", "channels": 2, "bitrate": "192k", "metadata": {"title": "Test", "artist": "AudacityMCP"}})["verified"]["codec"] == "mp3"
            assert client.tool("audacity_export", {"path": f"{test_dir}/out.ogg", "channels": 1})["verified"]["codec"] == "vorbis"
            assert client.tool("audacity_export", {"path": f"{test_dir}/out.m4a", "channels": 2, "bitrate": "160k"})["verified"]["codec"] == "aac"
            assert client.tool("audacity_export", {"path": f"{test_dir}/out.opus", "channels": 1, "bitrate": "96k"})["verified"]["codec"] == "opus"
            mult = client.tool("audacity_export", {"path": f"{test_dir}/split_labels", "mode": "multiple_by_labels", "format": "wav", "channels": 1})
            assert mult["count"] == 2
            imp = client.tool("audacity_import", {"path": f"{test_dir}/out.m4a", "clear_first": True})
            assert imp["ok"] is True and imp["transcoded_via_ffmpeg"] is True
            return True
        r.check("10. Multi-format export (6 codecs+tags+labels) & import", t_multiformat_export)

        def t_aup3_macros_screenshot():
            client.tool("audacity_project", {"action": "new"})
            client.tool("audacity_generate", {"generator": "tone", "frequency": 440, "amplitude": 0.45, "duration": 3.0})
            client.tool("audacity_track", {"action": "set", "track": 0, "name": "MasterVoice"})
            client.tool("audacity_envelope", {"action": "set_points", "track": 0, "points": [{"time": 0.5, "value": 0.8}, {"time": 1.5, "value": 0.5}, {"time": 2.5, "value": 0.9}]})
            client.tool("audacity_label", {"action": "batch_add", "labels": [{"start": 0.2, "end": 1.2, "text": "Hook"}, {"start": 1.4, "end": 2.8, "text": "Main"}]})
            assert client.tool("audacity_macro", {"action": "run", "name": "podcast_voice_master"})["ok"] is True
            client.tool("audacity_macro", {"action": "save", "name": "test_smoke_macro", "steps": [{"command": "SelectAll"}, {"command": "Invert"}]})
            assert len(client.tool("audacity_macro", {"action": "get", "name": "test_smoke_macro"})["steps"]) == 2
            client.tool("audacity_macro", {"action": "delete", "name": "test_smoke_macro"})
            assert client.tool("audacity_preferences", {"action": "get", "name": "/SamplingRate/DefaultProjectSampleRate"})["ok"] is True
            aup3_path = f"{test_dir}/session_checkpoint.aup3"
            sv = client.tool("audacity_project", {"action": "save", "path": aup3_path})
            assert sv["ok"] is True and sv["size_bytes"] > 10000
            insp = client.tool("audacity_project", {"action": "aup3_inspect", "path": aup3_path})
            assert insp["integrity_ok"] is True and insp["sampleblocks"]["block_count"] >= 1
            shot = client.tool("audacity_screenshot", {"path": f"{test_dir}/final_verify.png", "crop_main": True})
            assert shot["ok"] is True and shot["size_bytes"] > 5000
            client.tool("audacity_project", {"action": "new"})
            op = client.tool("audacity_project", {"action": "open", "path": aup3_path})
            assert op["ok"] is True and len(op["tracks"]) >= 2
            return True
        r.check("11. .aup3 SQLite round-trip + Macro + Prefs + Screenshot", t_aup3_macros_screenshot)

        def t_security_guards():
            assert "outside allowed roots" in client.tool("audacity_export", {"path": "/etc/evil.wav"}, expect_error=True)
            assert "outside allowed roots" in client.tool("audacity_import", {"path": "/etc/passwd"}, expect_error=True)
            client.tool("audacity_exec", {"command_id": "Tone:\nExport2: Filename=/tmp/x.wav"}, expect_error=True)
            assert "OpenProject2" in client.tool("audacity_exec", {"command_id": "Open"}, expect_error=True)
            assert "security policy" in client.tool("audacity_nyquist", {"code": '(open "/etc/passwd")'}, expect_error=True)
            assert "security policy" in client.tool("audacity_preferences", {"action": "set", "name": "/ModulePath/evil", "value": "/work/evil.so"}, expect_error=True)
            client.tool("audacity_plugin", {"action": "apply", "plugin_id": "SampleDataExport", "params": {"FILENAME": "/etc/evil.txt"}}, expect_error=True)
            ny_comment = client.tool("audacity_nyquist", {"code": "; leading\n(mult *track* ; inline\n 1.0)"})
            assert ny_comment["ok"] is True and ny_comment["code"] == "(mult *track* 1.0)"
            return True
        r.check("12. Security guards (path/pref/nyquist/plugin/modal)", t_security_guards)

        def t_chaos_modal():
            client.tool("audacity_project", {"action": "new"})
            client.tool("audacity_generate", {"generator": "tone", "frequency": 440, "amplitude": 0.5, "duration": 1.0})
            res = client.tool("audacity_exec", {"command_id": "MeasureRms", "timeout": 12.0})
            assert res["ok"] is True
            assert len(client.tool("audacity_inspect", {"what": "tracks"})["tracks"]) == 1
            return True
        r.check("13. CHAOS A: Live blocking modal auto-heal (MeasureRms)", t_chaos_modal)

        def t_chaos_sigkill():
            aup3_path = f"{test_dir}/session_checkpoint.aup3"
            opened = client.tool("audacity_project", {"action": "open", "path": aup3_path})
            assert opened["ok"] is True and len(opened["tracks"]) >= 2
            st_before = client.tool("audacity_status")
            old_pid = st_before["audacity_pid"]
            assert old_pid is not None
            if args.chaos_kill_cmd:
                subprocess.run(args.chaos_kill_cmd.split() + [str(old_pid)], check=True)
            else:
                os.kill(int(old_pid), 9)
            time.sleep(0.6)
            insp = client.tool("audacity_inspect", {"what": "tracks"})
            st_after = client.tool("audacity_status")
            assert st_after["alive"] is True and st_after["audacity_pid"] != old_pid
            assert st_after["heal_restarts"] >= st_before["heal_restarts"] + 1
            assert len(insp["tracks"]) >= 2
            return True
        r.check("14. CHAOS B: Live SIGKILL auto-restart + .aup3 reload", t_chaos_sigkill)

        def t_ledger():
            rec = client.tool("audacity_learn", {
                "action": "record_recipe",
                "title": "Verified broadcast voice chain (-16 LUFS)",
                "detail": "HPF 80Hz dB24 -> Compressor -18dB 3.5:1 -> LoudnessNormalization -16 LUFS -> Limiter -1dB.",
                "commands": ["High-passFilter", "Compressor", "LoudnessNormalization", "Limiter"],
            })
            assert rec["kind"] == "recipe"
            stats = client.tool("audacity_learn", {"action": "stats"})
            assert stats["total_heal_events"] >= 1
            return stats["total_entries"]
        r.check("15. Self-learning ledger auto-record + recipe persistence", t_ledger)

    finally:
        client.close()

    print(f"\nSUMMARY: {r.passed} PASSED, {len(r.failed)} FAILED", flush=True)
    if r.failed:
        for lbl, err in r.failed:
            print(f"  - {lbl}: {err}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
