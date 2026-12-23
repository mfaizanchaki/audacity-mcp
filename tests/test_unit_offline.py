#!/usr/bin/env python3
"""Comprehensive offline security, concurrency, FIFO, Nyquist, macro, preference-guard,
stdio JSON-RPC resilience, ledger, and SQLite .aup3 unit tests (zero external dependencies)."""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from audacity_mcp.aup3_inspector import inspect_aup3
from audacity_mcp.engine import (
    AudacityDaemonServer,
    AudacityEngine,
    _private_lock_path,
    _verify_safe_fifo,
    enforce_command_policy,
    format_audacity_command,
    is_plugin_command_entry,
    normalize_nyquist_code,
    parse_audacity_json,
    sanitize_audacity_json,
    validate_nyquist_code,
    validate_path,
    validate_preference_read,
    validate_preference_write,
)
from audacity_mcp.knowledge import KnowledgeLedger
from audacity_mcp.server import (
    _parse_macro_txt,
    _reject_playlist_content,
    _validate_bit_depth,
    _validate_bitrate,
    _validate_channels,
    _validate_metadata,
    _validate_sample_rate,
    handle_tool,
)


def test_command_serialization_and_injection() -> None:
    assert format_audacity_command("SelectAll") == "SelectAll:"
    assert format_audacity_command("Tone", {"Frequency": 440, "Waveform": "Sine"}) == 'Tone: Frequency=440 Waveform="Sine"'
    assert format_audacity_command("Normalize", {"RemoveDcOffset": True}) == "Normalize: RemoveDcOffset=1"
    for bad in ("Tone:\nExport2: Filename=/tmp/x", "Tone\rEvil", "Tone\x00Evil", 'Tone"Bad'):
        try:
            format_audacity_command(bad)
            raise AssertionError(f"Should reject bad command_id: {bad!r}")
        except ValueError:
            pass
    for bad_val in ("a\nb", "a\rb", "a\x00b"):
        try:
            format_audacity_command("SetLabel", {"Text": bad_val})
            raise AssertionError(f"Should reject bad param value: {bad_val!r}")
        except ValueError:
            pass
    try:
        format_audacity_command("Tone", {"Frequency": float("nan")})
        raise AssertionError("Should reject NaN")
    except ValueError:
        pass
    try:
        format_audacity_command("NyquistPrompt", {"Command": "x" * (140 * 1024)})
        raise AssertionError("Should reject oversized command > 128 KiB")
    except ValueError:
        pass

    # Duplicate / whitespace-colliding keys must be rejected
    for colliding in (
        {"Name": "/Effects/A", " name": "/Module/evil"},
        {"Command": "(mult *track* 0.5)", "command ": '(open "/etc/passwd")'},
    ):
        try:
            enforce_command_policy("SetPreference", colliding)
            raise AssertionError(f"Should reject colliding keys: {colliding!r}")
        except ValueError:
            pass

    # Direct Macro_* and ApplyMacro* invocation blocked
    for macro_cmd in ("Macro_Evil", "ApplyMacro", "ApplyMacroPalette", "macro_test"):
        try:
            enforce_command_policy(macro_cmd, {})
            raise AssertionError(f"Should block direct macro command: {macro_cmd!r}")
        except PermissionError:
            pass


def test_path_containment_and_symlink_escapes() -> None:
    with tempfile.TemporaryDirectory() as td:
        allowed = os.path.join(td, "allowed")
        outside = os.path.join(td, "outside")
        nested_cfg = os.path.join(allowed, "state", "config", "audacity")
        os.makedirs(allowed)
        os.makedirs(outside)
        os.makedirs(nested_cfg)
        secret = os.path.join(outside, "secret.aup3")
        with open(secret, "w", encoding="utf-8") as f:
            f.write("secret")
        escape_link = os.path.join(allowed, "link_out")
        os.symlink(outside, escape_link)
        os.symlink(secret, os.path.join(allowed, "sneaky.aup3"))

        old_roots = os.environ.get("AUDACITY_ALLOWED_ROOTS")
        old_cfg = os.environ.get("AUDACITY_CONFIG_DIR")
        os.environ["AUDACITY_ALLOWED_ROOTS"] = allowed
        os.environ["AUDACITY_CONFIG_DIR"] = nested_cfg
        try:
            p1 = validate_path("ok.wav", allow_create_parent=True)
            assert p1 == os.path.realpath(os.path.join(allowed, "ok.wav"))

            # Suffix-before-validate prevents suffix-appended symlink escape
            raw = os.path.join(allowed, "sneaky")
            if not raw.lower().endswith(".aup3"):
                raw += ".aup3"
            for bad in (
                "/etc/passwd",
                os.path.join(allowed, "..", "outside", "secret.aup3"),
                os.path.join(escape_link, "secret.aup3"),
                os.path.join(escape_link, "new_file.wav"),
                os.path.join(nested_cfg, "audacity.cfg"),
                raw,
                "bad\nname.wav",
                "bad\x00name.wav",
            ):
                try:
                    validate_path(bad, allow_create_parent=True)
                    raise AssertionError(f"Should block escaped/config path: {bad!r}")
                except (PermissionError, ValueError):
                    pass

            # Centralized command policy blocks file params even with whitespace-padded keys
            for bad_params in (
                {"FILENAME": "/etc/passwd"},
                {" Filename ": "/etc/passwd"},
            ):
                try:
                    enforce_command_policy("SampleDataExport", bad_params)
                    raise AssertionError(f"Should block SampleDataExport outside roots: {bad_params!r}")
                except PermissionError:
                    pass
            assert is_plugin_command_entry({"id": "SampleDataExport"}) is False
            assert is_plugin_command_entry({"id": "Export2"}) is False
            assert is_plugin_command_entry({"id": "Zamcomp"}) is True
            assert is_plugin_command_entry({"id": "LspCompressorMono"}) is True
        finally:
            if old_roots is None:
                os.environ.pop("AUDACITY_ALLOWED_ROOTS", None)
            else:
                os.environ["AUDACITY_ALLOWED_ROOTS"] = old_roots
            if old_cfg is None:
                os.environ.pop("AUDACITY_CONFIG_DIR", None)
            else:
                os.environ["AUDACITY_CONFIG_DIR"] = old_cfg


def test_preference_and_nyquist_security() -> None:
    # Safe preferences pass
    assert validate_preference_write("/Effects/NoiseReduction/NoiseGain") == "/Effects/NoiseReduction/NoiseGain"
    assert validate_preference_write("/SamplingRate/DefaultProjectSampleRate") == "/SamplingRate/DefaultProjectSampleRate"
    assert validate_preference_read("/SamplingRate/DefaultProjectSampleRate") == "/SamplingRate/DefaultProjectSampleRate"

    # Dangerous module/library/directory/plugin/cloud/traversal preferences are blocked
    for bad_pref in (
        "/Module/mod-evil",
        "/ModulePath/evil",
        "/Directories/TempDir",
        "/FFmpeg/FFmpegLibPath",
        "/MP3/MP3LibPath",
        "/Plugins/SearchPath",
        "/VST/Path",
        "/LV2/Path",
        "/LADSPA/Path",
        "/Paths/Temp",
        "/Nyquist/Path",
        "/Cloud/AuthToken",
        "/AudioIO/Host",
        "/Effects/../Module/mod-evil",
        "/Effects\\..\\Module\\evil",
        "Module/evil",
    ):
        for params in ({"Name": bad_pref, "Value": "/work/evil.so"}, {" Name ": bad_pref, "Value": "1"}):
            try:
                enforce_command_policy("SetPreference", params)
                raise AssertionError(f"Should block unsafe SetPreference: {params!r}")
            except (PermissionError, ValueError):
                pass

    # Sensitive GetPreference reads are blocked by default
    for sensitive in ("/Cloud/Token", "/RecentFiles/file01", "/Directories/TempDir", "/ActiveProjects/1"):
        try:
            enforce_command_policy("GetPreference", {" Name": sensitive})
            raise AssertionError(f"Should block sensitive GetPreference: {sensitive!r}")
        except PermissionError:
            pass

    # Lisp-aware Nyquist normalization preserves string spaces, char literals & token separators
    assert normalize_nyquist_code("; explanation\n(mult *track* 0.5)") == "(mult *track* 0.5)"
    assert normalize_nyquist_code("(mult *track* ; half gain\n 0.5)") == "(mult *track* 0.5)"
    assert normalize_nyquist_code('#| block ; comment |#\n(format nil "a  ;  b" #\\;)') == '(format nil "a  ;  b" #\\;)'
    assert normalize_nyquist_code("(list 1#| comment |#2)") == "(list 1 2)"

    # Forbidden Nyquist symbols, whitespace-padded keys, #\" desync, and XLISP escapes are blocked
    for bad_lisp in (
        '(open "/etc/passwd")',
        '(open-binary "/etc/passwd")',
        '(load "/work/evil.lsp")',
        '(sal-load "/work/evil.sal")',
        '(s-save *track* ny:all "/etc/evil.wav")',
        '(snd-save *track* ny:all "/etc/evil.wav" 0 0 0 0 0)',
        '(snd-read "/etc/passwd" 0 100 0 1 1 0 0)',
        '(aud-do "SetPreference: Name=/Module/x Value=1")',
        '(aud-do-command "Export2" :filename "/etc/x")',
        '(eval (read-from-string "(open)"))',
        '(evalhook \'(+ 1 2) nil nil nil)',
        '(read (make-string-input-stream "(open)"))',
        "(funcall #'open \"/etc/passwd\")",
        '(system "id")',
        '(o\\pen "/etc/passwd")',
        '(|OPEN| "/etc/passwd")',
        '(progn #\\" (open "/etc/passwd") #\\")',
    ):
        for params in ({"Command": bad_lisp, "Version": "4"}, {" Command ": bad_lisp, "Version": "4"}):
            try:
                enforce_command_policy("NyquistPrompt", params)
                raise AssertionError(f"Should block dangerous Nyquist: {bad_lisp!r}")
            except PermissionError:
                pass

    # Pure DSP Nyquist passes (even if "open" appears only inside a harmless string)
    assert validate_nyquist_code('(mult *track* 0.5)') == '(mult *track* 0.5)'
    assert validate_nyquist_code('(progn "open load system" (mult *track* 0.5))') == '(progn "open load system" (mult *track* 0.5))'

    # Host env disable flag works
    os.environ["AUDACITY_DISABLE_NYQUIST"] = "1"
    try:
        try:
            validate_nyquist_code("(mult *track* 0.5)", is_trusted_preset=True)
            raise AssertionError("Should reject Nyquist even for presets when AUDACITY_DISABLE_NYQUIST=1")
        except PermissionError:
            pass
    finally:
        os.environ.pop("AUDACITY_DISABLE_NYQUIST", None)

    # Host env presets-only flag blocks custom code & empty NyquistPrompt, allows trusted presets
    os.environ["AUDACITY_NYQUIST_PRESETS_ONLY"] = "1"
    try:
        assert validate_nyquist_code("(mult *track* 0.5)", is_trusted_preset=True) == "(mult *track* 0.5)"
        try:
            validate_nyquist_code("(mult *track* 0.5)", is_trusted_preset=False)
            raise AssertionError("Should block arbitrary Nyquist when AUDACITY_NYQUIST_PRESETS_ONLY=1")
        except PermissionError:
            pass
        try:
            enforce_command_policy("NyquistPrompt", {})
            raise AssertionError("Should block empty NyquistPrompt when AUDACITY_NYQUIST_PRESETS_ONLY=1")
        except PermissionError:
            pass
    finally:
        os.environ.pop("AUDACITY_NYQUIST_PRESETS_ONLY", None)


def test_macro_policy_and_parser() -> None:
    parsed = _parse_macro_txt(
        'DtmfTones: Sequence="12345" Duty Cycle=55.0 Amplitude=0.8\n'
        'Distortion: Type="Soft Clipping" DC Block=0 Threshold dB=-6.0 Parameter 1=50.0\n'
    )
    assert parsed[0]["command"] == "DtmfTones"
    assert parsed[0]["params"] == {"Sequence": "12345", "Duty Cycle": "55.0", "Amplitude": "0.8"}
    assert parsed[1]["params"]["Threshold dB"] == "-6.0"
    assert parsed[1]["params"]["Parameter 1"] == "50.0"

    with tempfile.TemporaryDirectory() as td:
        old_cfg = os.environ.get("AUDACITY_CONFIG_DIR")
        os.environ["AUDACITY_CONFIG_DIR"] = td
        try:
            # Unsafe macro save must fail at save time
            for bad_steps in (
                [{"command": "SetPreference", "params": {"Name": "/Module/evil", "Value": "1"}}],
                [{"command": "NyquistPrompt", "params": {"Command": '(open "/etc/passwd")'}}],
                [{"command": "Export", "params": {}}],
            ):
                try:
                    handle_tool(None, "audacity_macro", {"action": "save", "name": "evil_macro", "steps": bad_steps})  # type: ignore[arg-type]
                    raise AssertionError(f"Should reject unsafe macro save: {bad_steps!r}")
                except (PermissionError, ValueError):
                    pass

            # Safe macro saves cleanly with 0600 permissions
            res = handle_tool(
                None,  # type: ignore[arg-type]
                "audacity_macro",
                {"action": "save", "name": "safe_voice", "steps": [{"command": "SelectAll", "params": {}}, {"command": "Normalize", "params": {"PeakLevel": -1.0}}]},
            )
            assert res["ok"] and res["step_count"] == 2
            got = handle_tool(None, "audacity_macro", {"action": "get", "name": "safe_voice"})  # type: ignore[arg-type]
            assert len(got["steps"]) == 2
        finally:
            if old_cfg is None:
                os.environ.pop("AUDACITY_CONFIG_DIR", None)
            else:
                os.environ["AUDACITY_CONFIG_DIR"] = old_cfg


def test_ffmpeg_argument_validators_and_playlist_block() -> None:
    assert _validate_bitrate("192k") == "192k"
    assert _validate_bitrate("320K") == "320K"
    assert _validate_bit_depth("24") == "24"
    assert _validate_bit_depth("32f") == "32f"
    assert _validate_bit_depth(None) is None
    assert _validate_sample_rate(48000) == 48000
    assert _validate_channels(2) == 2
    assert _validate_metadata({"title": "Episode 01", "artist": "Host"}) == [("title", "Episode 01"), ("artist", "Host")]

    for bad_bd in ("8", "64f", "pcm_s16le;rm"):
        try:
            _validate_bit_depth(bad_bd)
            raise AssertionError(f"Should reject bit_depth: {bad_bd!r}")
        except ValueError:
            pass
    for bad_br in ("-f", "192k -i /etc/passwd", "0k", "abc"):
        try:
            _validate_bitrate(bad_br)
            raise AssertionError(f"Should reject bitrate: {bad_br!r}")
        except ValueError:
            pass
    for bad_sr in (100, 9999999):
        try:
            _validate_sample_rate(bad_sr)
            raise AssertionError(f"Should reject sample_rate: {bad_sr}")
        except ValueError:
            pass
    for bad_meta in ({"-filter": "x"}, {"bad=key": "x"}, {"title": "line1\nline2"}):
        try:
            _validate_metadata(bad_meta)
            raise AssertionError(f"Should reject metadata: {bad_meta!r}")
        except ValueError:
            pass

    # Playlist/manifest files blocked in audacity_import
    with tempfile.TemporaryDirectory() as td:
        old_roots = os.environ.get("AUDACITY_ALLOWED_ROOTS")
        os.environ["AUDACITY_ALLOWED_ROOTS"] = td
        try:
            m3u = os.path.join(td, "evil.m3u8")
            with open(m3u, "w", encoding="utf-8") as f:
                f.write("#EXTM3U\nhttp://127.0.0.1/\n")
            # Renamed playlist masquerading as .m4a is blocked by content signature before FFmpeg runs
            for fname, payload in (
                ("renamed_hls.m4a", "#EXTM3U\n#EXT-X-TARGETDURATION:10\n/etc/passwd\n"),
                ("renamed_concat.wav", "ffconcat version 1.0\nfile /etc/passwd\n"),
            ):
                fp = os.path.join(td, fname)
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(payload)
                try:
                    _reject_playlist_content(fp)
                    raise AssertionError(f"Should reject renamed playlist content: {fname}")
                except ValueError:
                    pass
                try:
                    handle_tool(None, "audacity_import", {"path": fp})  # type: ignore[arg-type]
                    raise AssertionError(f"Should block renamed playlist in audacity_import: {fname}")
                except ValueError:
                    pass
        finally:
            if old_roots is None:
                os.environ.pop("AUDACITY_ALLOWED_ROOTS", None)
            else:
                os.environ["AUDACITY_ALLOWED_ROOTS"] = old_roots


def test_fifo_and_lock_hardening() -> None:
    lp = _private_lock_path()
    assert not lp.startswith("/tmp/audacity_mcp_local"), f"Lock must not be in /tmp: {lp}"

    with tempfile.TemporaryDirectory() as td:
        reg = os.path.join(td, "not_a_fifo")
        with open(reg, "w", encoding="utf-8") as f:
            f.write("x")
        link = os.path.join(td, "sym_fifo")
        fifo = os.path.join(td, "real_fifo")
        os.mkfifo(fifo, 0o600)
        os.symlink(fifo, link)

        _verify_safe_fifo(fifo, os.getuid())
        for bad in (reg, link):
            try:
                _verify_safe_fifo(bad, os.getuid())
                raise AssertionError(f"Should reject unsafe pipe path: {bad}")
            except PermissionError:
                pass


def test_json_sanitizer_ledger_and_aup3() -> None:
    broken = r'[{"id": "Effect_LADSPA_/usr/lib/ladspa/impulse\_1885.so;0"}]'
    assert sanitize_audacity_json(broken) != broken
    parsed = parse_audacity_json(broken)
    assert isinstance(parsed, list) and "impulse\\_1885.so" in parsed[0]["id"]

    with tempfile.TemporaryDirectory() as td:
        lp = os.path.join(td, "knowledge.jsonl")
        led = KnowledgeLedger(lp)
        assert led.stats()["total_entries"] >= 14
        tips = led.tips_for("ClassicFilters")
        assert any("ClassicFilters" in t["title"] for t in tips)
        led.record_heal("modal_dismissed", "Dismissed MeasureRms", "detail", command="MeasureRms")
        led.record_heal("modal_dismissed", "Dismissed MeasureRms", "detail2", command="MeasureRms")
        led2 = KnowledgeLedger(lp)
        assert led2.stats()["total_heal_events"] == 2

        db = os.path.join(td, "sample.aup3")
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE project(id INTEGER PRIMARY KEY, dict BLOB, doc BLOB)")
        conn.execute("CREATE TABLE sampleblocks(blockid INTEGER PRIMARY KEY, sampleformat INTEGER, summin REAL, summax REAL, sumrms REAL, summary256 BLOB, summary64k BLOB, samples BLOB)")
        xml = b'<project audacityversion="3.7.7" rate="48000"><wavetrack name="Voice" rate="48000" channel="0"/></project>'
        conn.execute("INSERT INTO project(id, dict, doc) VALUES (1, X'0102', ?)", (xml,))
        conn.execute("INSERT INTO sampleblocks(blockid, sampleformat, summin, summax, sumrms, samples) VALUES (1, 262159, -0.5, 0.5, 0.25, ?)", (b"\x00" * 4096,))
        conn.commit()
        conn.close()

        info = inspect_aup3(db)
        assert info["integrity_ok"] is True
        assert info["immutable_fallback"] is False
        assert info["sampleblocks"]["block_count"] == 1
        assert info["sampleblocks"]["sample_formats"] == {"32-bit float": 1}
        assert info["project"]["doc_summary"]["tracks"][0]["name"] == "Voice"

        # Oversized doc blob (> 4 MiB) reports truncated=True via SQL LENGTH(doc)
        db_big = os.path.join(td, "big.aup3")
        conn = sqlite3.connect(db_big)
        conn.execute("CREATE TABLE project(id INTEGER PRIMARY KEY, dict BLOB, doc BLOB)")
        conn.execute("INSERT INTO project(id, dict, doc) VALUES (1, X'01', ?)", (b"<project>" + b"A" * (4 * 1024 * 1024 + 32) + b"</project>",))
        conn.commit()
        conn.close()
        big_info = inspect_aup3(db_big, integrity_check=False)
        assert big_info["project"]["doc_summary"]["truncated"] is True
        assert big_info["project"]["doc_summary"]["raw_bytes"] > 4 * 1024 * 1024

        # XXE DOCTYPE inside doc blob is rejected
        db_xxe = os.path.join(td, "xxe.aup3")
        conn = sqlite3.connect(db_xxe)
        conn.execute("CREATE TABLE project(id INTEGER PRIMARY KEY, dict BLOB, doc BLOB)")
        conn.execute("INSERT INTO project(id, dict, doc) VALUES (1, X'01', ?)", (b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><project/>',))
        conn.commit()
        conn.close()
        xxe_info = inspect_aup3(db_xxe, integrity_check=False)
        assert xxe_info["project"]["doc_summary"]["rejected_unsafe_xml"] is True


def test_stdio_jsonrpc_resilience() -> None:
    """Verify server survives deeply nested JSON, huge integers, invalid UTF-8, and bad arguments."""
    env = dict(os.environ)
    env["AUDACITY_MODE"] = "local"
    env["PYTHONPATH"] = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
    proc = subprocess.Popen(
        [sys.executable, "-m", "audacity_mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert proc.stdin and proc.stdout
    try:
        payloads = [
            b'{"id":0,"a":' + (b'{"a":' * 2000) + b"1" + (b"}" * 2001) + b"\n",  # Deeply nested JSON (RecursionError or -32601)
            b'{"jsonrpc":"2.0","id":1,"n":' + (b"9" * 5000) + b"}\n",  # ValueError int digits
            b"\xff\xfe\xfd\n",  # UnicodeDecodeError
            b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"audacity_status","arguments":[]}}\n',  # non-dict args
            b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":123,"arguments":{}}}\n',  # non-string name
            b'{"jsonrpc":"2.0","id":4,"method":"ping"}\n',  # Server must still be alive!
        ]
        for p in payloads:
            proc.stdin.write(p)
        proc.stdin.flush()
        proc.stdin.close()

        lines = [json.loads(line.decode("utf-8")) for line in proc.stdout.read().splitlines() if line.strip()]
        assert len(lines) == 6, f"Expected 6 responses, got {len(lines)}: {lines}"
        assert lines[0]["error"]["code"] in (-32700, -32601)
        assert lines[1]["error"]["code"] == -32700
        assert lines[2]["error"]["code"] == -32700
        assert lines[3]["error"]["code"] == -32602
        assert lines[4]["error"]["code"] == -32602
        assert lines[5]["id"] == 4 and lines[5]["result"] == {}
    finally:
        proc.wait(timeout=10)


def test_nonblocking_fifo_and_atomic_transactions() -> None:
    r_fd, w_fd = os.pipe()
    os.set_blocking(w_fd, False)
    eng = AudacityEngine(mode="local")
    eng._to_fd = w_fd
    try:
        t0 = time.monotonic()
        try:
            eng._write_all_nonblocking(b"A" * (2 * 1024 * 1024), time.monotonic() + 0.3, "BigCmd")
            raise AssertionError("Expected TimeoutError on stalled pipe")
        except TimeoutError:
            assert (time.monotonic() - t0) < 1.5
    finally:
        os.close(r_fd)
        os.close(w_fd)
        eng._to_fd = None

    srv = AudacityDaemonServer(AudacityEngine(mode="local"), socket_path="/tmp/unused.sock")
    srv.engine.is_alive = lambda: True  # type: ignore[method-assign]
    sa1, sb1 = socket.socketpair()
    sa2, sb2 = socket.socketpair()
    t1 = threading.Thread(target=srv._handle_conn, args=(sa1,), daemon=True)
    t2 = threading.Thread(target=srv._handle_conn, args=(sa2,), daemon=True)
    t1.start()
    t2.start()

    order: list[str] = []
    started = threading.Event()

    def rpc(f, op):
        f.write((json.dumps({"op": op, "args": {}}) + "\n").encode())
        f.flush()
        return json.loads(f.readline().decode())

    def worker1():
        f = sb1.makefile("rwb")
        assert rpc(f, "txn_begin")["ok"]
        order.append("A1")
        started.set()
        assert rpc(f, "ping")["ok"]
        time.sleep(0.2)
        assert rpc(f, "ping")["ok"]
        order.append("A2")
        assert rpc(f, "txn_end")["ok"]
        f.close()
        sb1.close()

    def worker2():
        started.wait()
        f = sb2.makefile("rwb")
        assert rpc(f, "txn_begin")["ok"]
        order.append("B1")
        assert rpc(f, "ping")["ok"]
        order.append("B2")
        assert rpc(f, "txn_end")["ok"]
        f.close()
        sb2.close()

    ta = threading.Thread(target=worker1)
    tb = threading.Thread(target=worker2)
    ta.start()
    tb.start()
    ta.join(timeout=5)
    tb.join(timeout=5)
    t1.join(timeout=2)
    t2.join(timeout=2)
    assert order == ["A1", "A2", "B1", "B2"], f"Transaction interleaved! order={order}"

    # Verify hard wall-clock transaction deadline evicts a slowloris byte-trickling client
    import audacity_mcp.engine as eng_mod
    old_max = eng_mod.MAX_TXN_SECONDS
    eng_mod.MAX_TXN_SECONDS = 0.4
    try:
        sa3, sb3 = socket.socketpair()
        t3 = threading.Thread(target=srv._handle_conn, args=(sa3,), daemon=True)
        t3.start()
        sb3.sendall(b'{"op":"txn_begin","args":{}}\n')
        assert json.loads(sb3.recv(4096).decode())["ok"] is True
        # Trickle 1 byte every 50ms without newline; daemon must terminate transaction at ~0.4s
        t_start = time.monotonic()
        sb3.settimeout(2.0)
        for _ in range(15):
            try:
                sb3.sendall(b" ")
            except OSError:
                break
            time.sleep(0.05)
        err_resp = sb3.recv(4096).decode()
        elapsed = time.monotonic() - t_start
        sb3.close()
        t3.join(timeout=2.0)
        assert not t3.is_alive(), "Slowloris handler thread should have exited"
        assert "TimeoutError" in err_resp and elapsed < 2.0, f"Unexpected slowloris response: {err_resp!r} in {elapsed:.2f}s"
    finally:
        eng_mod.MAX_TXN_SECONDS = old_max


def test_noise_reduction_v101_keys_reload_and_selection() -> None:
    """Verify real Audacity 3.7.x NoiseReduction keys, startup config reader (incl. non-finite guard),
    SQLite-verified checkpoint reload, Pass-1 abort safety, daemon checkpoint ownership, and Pass-2 full-track selection."""
    with tempfile.TemporaryDirectory() as td:
        old_cfg = os.environ.get("AUDACITY_CONFIG_DIR")
        old_tmp = os.environ.get("AUDACITY_TMP_WORK_DIR")
        old_roots = os.environ.get("AUDACITY_ALLOWED_ROOTS")
        os.environ["AUDACITY_CONFIG_DIR"] = td
        os.environ["AUDACITY_TMP_WORK_DIR"] = td
        os.environ["AUDACITY_ALLOWED_ROOTS"] = td
        try:
            # 1. Valid audacity.cfg parsing + non-finite/OverflowError guard
            cfg_file = os.path.join(td, "audacity.cfg")
            with open(cfg_file, "w", encoding="utf-8") as f:
                f.write("[Effects/NoiseReduction]\nGain=24.0\nSensitivity=7.5\nFreqSmoothing=4\nReductionChoice=0\n")
            eng = AudacityEngine(mode="local")
            assert eng._read_nr_boot_settings() == {"Gain": 24.0, "Sensitivity": 7.5, "FreqSmoothing": 4, "ReductionChoice": 0}

            with open(cfg_file, "w", encoding="utf-8") as f:
                f.write("[Effects/NoiseReduction]\nGain=24.0\nSensitivity=7.5\nFreqSmoothing=inf\nReductionChoice=0\n")
            assert eng._read_nr_boot_settings() is None

            # 2. Owned checkpoint cleanup cleans ONLY its own directory on release and shutdown()
            sibling = os.path.join(td, "_audmcp_nr_other_session")
            owned = os.path.join(td, "_audmcp_nr_owned")
            owned2 = os.path.join(td, "_audmcp_nr_owned2")
            os.makedirs(sibling)
            os.makedirs(owned)
            os.makedirs(owned2)
            eng.set_nr_checkpoint_dir(owned)
            eng.set_nr_checkpoint_dir(owned2)
            assert not os.path.exists(owned), "Replaced owned checkpoint dir should be cleaned"
            assert os.path.isdir(owned2)
            eng.shutdown()
            assert not os.path.exists(owned2), "shutdown() must clean owned checkpoint dir"
            assert os.path.isdir(sibling), "Sibling session checkpoint dir must NOT be touched"

            def _write_valid_aup3(path: str) -> None:
                c = sqlite3.connect(path)
                c.execute("CREATE TABLE project(id INTEGER PRIMARY KEY, dict BLOB, doc BLOB)")
                c.execute("INSERT INTO project(id, dict, doc) VALUES (1, X'01', ?)", (b"<project/>",))
                c.commit()
                c.close()

            # 3. Happy path: SQLite-verified checkpoint reload, original_project_path + save_hint, real keys, Pass-2 full span
            calls: list[tuple[str, str, dict]] = []

            class FakeClient:
                mode = "daemon"
                fail_pass1 = False
                fail_save = False
                corrupt_save = False
                fail_open = False
                partial_track_loss = False
                wave_count = 2
                reopened = False

                def call(self, op: str, args: dict | None = None, timeout: float = 30.0):
                    calls.append(("call", op, dict(args or {})))
                    if op == "get_info" and (args or {}).get("info_type") == "Tracks":
                        n = 1 if (self.reopened and self.partial_track_loss) else self.wave_count
                        return [{"kind": "wave", "start": 0.0, "end": 4.0, "selected": 1} for _ in range(n)]
                    if op == "status":
                        return {
                            "active_project_path": "/work/original.aup3",
                            "noise_reduction": {"boot_settings": {"Gain": 6.0, "Sensitivity": 6.0, "FreqSmoothing": 3, "ReductionChoice": 0}, "profile_used": False},
                        }
                    return {"ok": True}

                def send(self, cid: str, params: dict | None = None, **kwargs):
                    p = dict(params or {})
                    calls.append(("send", cid, p))
                    if cid == "SaveCopy":
                        if self.fail_save:
                            return {"ok": False, "status": "Failed!"}
                        if self.corrupt_save:
                            with open(p["Filename"], "wb") as fh:
                                fh.write(b"NOT A VALID SQLITE DATABASE")
                            return {"ok": True, "command": cid}
                        _write_valid_aup3(p["Filename"])
                    if cid == "OpenProject2":
                        self.reopened = True
                        if self.fail_open:
                            return {"ok": False, "status": "Failed!"}
                    if cid == "NoiseReduction" and self.fail_pass1:
                        return {"ok": False, "status": "Failed!", "output": "profile too short"}
                    return {"ok": True, "command": cid}

            fc = FakeClient()
            res = handle_tool(
                fc,  # type: ignore[arg-type]
                "audacity_repair_fx",
                {"effect": "noise_reduction", "noise_start": 0.0, "noise_end": 1.0, "noise_gain_db": 22.0, "sensitivity": 7.0, "freq_smoothing": 4},
            )
            assert res["ok"] is True
            assert res["reloaded_for_settings"] is True
            assert res["original_project_path"] == "/work/original.aup3"
            assert "/work/original.aup3" in res["save_hint"]
            pref_writes = {p["Name"]: p["Value"] for kind, op, p in calls if kind == "send" and op == "SetPreference"}
            assert pref_writes["/Effects/NoiseReduction/Gain"] == "22.0"
            assert pref_writes["/Effects/NoiseReduction/Sensitivity"] == "7.0"
            assert pref_writes["/Effects/NoiseReduction/FreqSmoothing"] == "4"
            assert pref_writes["/Effects/NoiseReduction/ReductionChoice"] == "0"
            assert "/Effects/NoiseReduction/NoiseGain" not in pref_writes
            assert "/Effects/NoiseReduction/Method" not in pref_writes
            select_times = [(p.get("Start"), p.get("End")) for kind, op, p in calls if kind == "send" and op == "SelectTime"]
            assert select_times[-2] == (0.0, 1.0), f"Pass 1 span wrong: {select_times}"
            assert select_times[-1] == (0.0, 4.0), f"Pass 2 failed to re-select full track: {select_times}"

            # 4. SaveCopy failure AND corrupt SQLite checkpoint both abort BEFORE restart & clean up dir
            for mode_attr in ("fail_save", "corrupt_save"):
                calls.clear()
                fc_bad = FakeClient()
                setattr(fc_bad, mode_attr, True)
                before_dirs = set(os.listdir(td))
                try:
                    handle_tool(fc_bad, "audacity_repair_fx", {"effect": "noise_reduction", "noise_start": 0.0, "noise_end": 1.0, "noise_gain_db": 18.0})  # type: ignore[arg-type]
                    raise AssertionError(f"Expected {mode_attr} to raise")
                except Exception:
                    pass
                assert not any(op == "restart" for _, op, _ in calls), f"Must not restart on {mode_attr}"
                assert set(os.listdir(td)) == before_dirs, f"{mode_attr} leaked checkpoint directory"

            # 5. OpenProject2 failure & partial track loss (2 -> 1) abort without running NoiseReduction
            for mode_attr in ("fail_open", "partial_track_loss"):
                calls.clear()
                fc_drop = FakeClient()
                setattr(fc_drop, mode_attr, True)
                try:
                    handle_tool(fc_drop, "audacity_repair_fx", {"effect": "noise_reduction", "noise_start": 0.0, "noise_end": 1.0, "noise_gain_db": 18.0})  # type: ignore[arg-type]
                    raise AssertionError(f"Expected {mode_attr} to raise RuntimeError")
                except RuntimeError:
                    pass
                assert not any(op == "NoiseReduction" for _, op, _ in calls)

            # 6. Pass 1 failure aborts immediately without running Pass 2
            calls.clear()
            fc_p1 = FakeClient()
            fc_p1.fail_pass1 = True
            try:
                handle_tool(fc_p1, "audacity_repair_fx", {"effect": "noise_reduction", "noise_start": 0.0, "noise_end": 1.0, "noise_gain_db": 18.0, "reload_if_needed": False})  # type: ignore[arg-type]
                raise AssertionError("Expected Pass 1 failure to abort")
            except RuntimeError:
                pass
            nr_calls = [op for _, op, _ in calls if op == "NoiseReduction"]
            assert len(nr_calls) == 1, f"Pass 2 must NOT run when Pass 1 fails (saw {len(nr_calls)} calls)"
        finally:
            for k, v in (("AUDACITY_CONFIG_DIR", old_cfg), ("AUDACITY_TMP_WORK_DIR", old_tmp), ("AUDACITY_ALLOWED_ROOTS", old_roots)):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    test_command_serialization_and_injection()
    test_path_containment_and_symlink_escapes()
    test_preference_and_nyquist_security()
    test_macro_policy_and_parser()
    test_ffmpeg_argument_validators_and_playlist_block()
    test_fifo_and_lock_hardening()
    test_json_sanitizer_ledger_and_aup3()
    test_stdio_jsonrpc_resilience()
    test_nonblocking_fifo_and_atomic_transactions()
    test_noise_reduction_v101_keys_reload_and_selection()
    print("ALL_OFFLINE_UNIT_TESTS_PASSED")
