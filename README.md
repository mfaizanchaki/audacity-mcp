<p align="center">
  <img src="assets/hero-banner.png" alt="audacity-mcp: Full 1:1 Audacity 3.7.x MCP Server" width="100%" />
</p>

# audacity-mcp

**Full 1:1 Audacity 3.7.x control for MCP agents: 26 tools covering all 461 scripting commands, 617 menu actions, Nyquist v4 Lisp, 300+ LV2/LADSPA studio plugins, read-only `.aup3` SQLite inspection, and broadcast EBU R128 metering, with zero Python dependencies.**

Most Audacity scripting wrappers break the first time Audacity opens a blocking dialog, drops a pipe, renames a parameter key between versions, or receives two concurrent tool calls. `audacity-mcp` fixes those failure modes at the transport layer: every tool executes inside an atomic transaction over strictly non-blocking FIFOs, guarded by a centralized security policy, an X11 modal watchdog, `.aup3unsaved` crash quarantine, and a persistent ledger that records Audacity quirks and auto-heals as it runs.

---

## What Your Agent Can Do

> *"Import `raw-interview.m4a`, capture a noise profile from the room tone at 0.0-1.2s, run 2-pass noise reduction at 18 dB, apply an 80 Hz 24 dB/oct high-pass filter, master to -16 LUFS with a -1 dB ceiling, verify the integrated LUFS and true peak, and export both a 24-bit 48 kHz WAV master and a tagged 192 kbps MP3."*

> *"Segment the recording into spoken chapters with `label_sounds`, inspect the labels, and batch-export each chapter to separate FLAC files without opening a modal dialog."*

> *"Inspect `episode-14.aup3` read-only with SQLite `PRAGMA quick_check` and report sample block count, sample format, and peak RMS before opening it."*

> *"Run a custom Nyquist v4 Lisp expression on track 0, or search and apply any installed LSP, ZamAudio, Calf, SWH, or TAP studio plugin."*

<p align="center">
  <img src="assets/live-session.png" alt="Live headless Audacity 3.7.7 session mastered and labeled via audacity-mcp" width="92%" />
  <br />
  <sub><em>Live screenshot captured by <code>audacity_screenshot</code> during the end-to-end suite: <code>MasterVoice</code> processed through the built-in <code>podcast_voice_master</code> macro (-16 LUFS, -1 dB limiter) with <code>Hook</code> and <code>Main</code> region labels.</em></sub>
</p>

---

## Quick Start

Choose **Local Desktop Mode** (fastest, 2 minutes, no container) or **Headless Container Mode** (offline Docker/Podman with Xvfb modal healing, UI screenshots, FFmpeg 8, and 300+ LV2/LADSPA plugins pre-installed).

### Option A: Local Desktop Audacity (macOS & Linux)

**Requirements:** Python 3.10+, Audacity 3.7.x. Optional: `ffmpeg`/`ffprobe` on `PATH` for EBU R128 metering, M4A/Opus/video pre-decode, and custom bit-depth/bitrate/tag exports (native WAV/FLAC/OGG/MP3 export works without FFmpeg, with stdlib WAV verification).

1. **Enable `mod-script-pipe` once in Audacity:**
   Open **Audacity -> Settings / Preferences -> Modules**, change **`mod-script-pipe`** to **`Enabled`**, then **quit and reopen Audacity**.
2. **Clone and make the launcher executable:**
   ```bash
   git clone https://github.com/mfaizanchaki/audacity-mcp.git
   cd audacity-mcp
   chmod +x scripts/audacity-mcp-local
   ```
3. **Register in your MCP client** (replace `/ABSOLUTE/PATH/TO/audacity-mcp`):

<details open>
<summary><strong>Claude Code & Claude Desktop</strong> (<code>~/.claude.json</code> or <code>claude_desktop_config.json</code>)</summary>

```json
{
  "mcpServers": {
    "audacity": {
      "type": "stdio",
      "command": "/ABSOLUTE/PATH/TO/audacity-mcp/scripts/audacity-mcp-local"
    }
  }
}
```
</details>

<details>
<summary><strong>OpenAI Codex</strong> (<code>~/.codex/config.toml</code>)</summary>

```toml
[mcp_servers.audacity]
command = "/ABSOLUTE/PATH/TO/audacity-mcp/scripts/audacity-mcp-local"
startup_timeout_sec = 30
tool_timeout_sec = 180
```
</details>

<details>
<summary><strong>OpenCode</strong> (<code>~/.config/opencode/opencode.json</code>)</summary>

```json
{
  "mcp": {
    "audacity": {
      "type": "local",
      "command": ["/ABSOLUTE/PATH/TO/audacity-mcp/scripts/audacity-mcp-local"]
    }
  }
}
```
</details>

<details>
<summary><strong>Install as a Python CLI package (zero dependencies)</strong></summary>

```bash
pip install .
# Exposes `audacity-mcp` and `audacity-mcp-daemon`
AUDACITY_MODE=local audacity-mcp
```
</details>

> **Allowed directories:** Local mode restricts file I/O to `~/Desktop`, `~/Downloads`, `~/Documents`, `~/Music`, `~/.cache/audacity-mcp/tmp`, and `~/.local/share/audacity-mcp/recovered_unsaved` by default. Set `AUDACITY_ALLOWED_ROOTS="/dir1:/dir2"` to add project folders.

---

### Option B: Hardened Headless Container (Docker or Podman)

Runs Audacity 3.7.7 headlessly with `Xvfb`, cookie-authenticated container-local null-sink PulseAudio, FFmpeg 8, Nyquist v4, and 5 studio LV2/LADSPA plugin suites (`lsp-plugins-lv2`, `zam-plugins`, `calf-plugins`, `swh-plugins`, `tap-plugins`) with zero network access (`--network=none`).

```bash
git clone https://github.com/mfaizanchaki/audacity-mcp.git
cd audacity-mcp
chmod +x scripts/docker-ctl.sh

./scripts/docker-ctl.sh build   # Builds offline runtime image (Ubuntu 26.04 + Audacity 3.7.7 + plugins)
./scripts/docker-ctl.sh start   # Starts single shared daemon container (--network=none, --cap-drop=ALL)
./scripts/docker-ctl.sh status  # Verifies live catalog counts and engine health
```

Point any MCP client at `/ABSOLUTE/PATH/TO/audacity-mcp/scripts/docker-ctl.sh` with argument `["mcp"]`.
Place audio files in `~/audacity-mcp-work` (override via `AUDACITY_WORK_DIR`); they appear inside Audacity as `/work/<filename>`. Container configuration and socket state live separately in `~/.local/share/audacity-mcp-state` (`AUDACITY_STATE_DIR`, never mounted inside `/work`).

---

## Signal Flow, Self-Healing & Security

<p align="center">
  <img src="assets/architecture.png" alt="audacity-mcp Signal Flow and Security Boundary" width="100%" />
</p>

### Built to Survive Audacity Edge Cases

Audacity's `mod-script-pipe` was designed for interactive desktop sessions, not autonomous agents. `audacity-mcp` addresses the exact failure modes observed empirically on Audacity 3.7.x:

- **Atomic multi-client transactions:** A single-owner Unix socket daemon (`0600`, bounded concurrent connections, 300 s transaction deadline) wraps every MCP tool call in `txn_begin..txn_end` so concurrent clients never interleave `SelectTracks` and effects or corrupt FIFO framing. Local mode enforces the same guarantee across processes with a user-private `0700` `fcntl.flock()` lock.
- **Strictly non-blocking FIFO I/O:** Both write and read pipe descriptors stay `O_NONBLOCK` with `ENXIO` retry, `time.monotonic()` deadlines, a 128 KiB command ceiling, and a 32 MiB response ceiling with anchored terminator matching. A stalled Audacity process cannot wedge the MCP server.
- **Bare-Xvfb modal watchdog:** Headless Xvfb has no EWMH window manager (`xdotool windowactivate` fails). The watchdog detects titled dialogs (`New Plugins`, `Automatic Crash Recovery`, `Project Recovered`), untitled `(has no name)` `wxMessageDialog` boxes (`ClickRemoval`, `MeasureRms`), and `Debug report` crash reporters, capturing a diagnostic screenshot, dismissing or restarting cleanly, and logging the event.
- **Non-destructive crash quarantine:** On `SIGKILL` or timeout recovery, recoverable `.aup3unsaved` databases are moved to `recovered_unsaved/` (inspectable via `audacity_project(action="list_recovered")` and `aup3_inspect`) rather than silently deleted, and the last saved `.aup3` checkpoint reloads automatically.
- **Empirical Audacity 3.7.x fixes baked in:** Automatic `[ModuleDateTime]` mtime sync for `mod-script-pipe.so`, `\_` JSON escape sanitization for `GetInfo Type=Menus`, wave-track selection bypassing `AddLabel`'s keyboard-focus trap on `SelectAll`, pristine-window detach before `OpenProject2`, and a safe Nyquist Nth-order Butterworth route replacing headless-crashing legacy `ClassicFilters`.

### Security Model (Zero Trust Toward Tool Arguments)

Every entry point (typed domain tools, `audacity_exec`, `audacity_batch`, `audacity_macro`, and `audacity_plugin`) passes through one centralized policy layer in [`src/audacity_mcp/engine.py`](src/audacity_mcp/engine.py). See [`SECURITY.md`](SECURITY.md) for the complete threat model and host flags.

| Control | Enforcement |
|---|---|
| **Path & config containment** | Symlink-resolved `validate_path()` across all file-taking commands; `.aup3` suffixes appended before validation; Audacity config directories explicitly denied even under nested mounts. |
| **Preference read/write guards** | Blocks `SetPreference` writes to 19 protected prefixes (`/Module*`, `/Directories*`, `/FFmpeg*`, `/MP3*`, `/Plugins*`, `/VST*`, `/LV2*`, `/LADSPA*`, `/Cloud*`, `/AudioIO*`, etc.), blocks `..`/`\` traversal, and guards `GetPreference` reads on `/Cloud`, `/RecentFiles`, `/Directories`, and `/ActiveProjects`. |
| **Nyquist defense-in-depth** | XLISP-aware comment & literal scanner, escape-character blocker (`\`, `|`), and 32-symbol denylist (`open`, `load`, `s-save`, `snd-save`, `aud-do`, `eval`, `system`, `read-from-string`, etc.). Set `AUDACITY_NYQUIST_PRESETS_ONLY=1` or `AUDACITY_DISABLE_NYQUIST=1` for strict lockdown. |
| **Macro, plugin & FFmpeg safety** | Direct `Macro_*`/`ApplyMacro*` blocked; `audacity_macro(save)` validates every step; `audacity_plugin` rejects built-ins; playlist extensions and content signatures blocked; fail-closed `ffprobe` demuxer allowlist + `-protocol_whitelist file` (`shell=False`, `stdin=DEVNULL`). |
| **Local FIFO & lock integrity** | Private `0700` lock dir (`O_NOFOLLOW`), never `/tmp`. FIFOs verified via `lstat()` and post-open `fstat()` (`S_ISFIFO`, UID match, non-symlink). |
| **Container isolation** | Separate `0700` `STATE_DIR` and `WORK_DIR`, non-root `USER 1000:1000` (refuses Docker UID 0), immutable `/app`, `--network=none`, `--cap-drop=ALL`, `--security-opt no-new-privileges`, `--memory=4g`, `--pids-limit=256`. |

---

## Complete Tool Surface (26 Tools)

Rather than dumping 1,000+ raw Audacity commands into your agent's context window, `audacity-mcp` exposes **21 ergonomic domain tools** alongside **4 dynamic live-introspected tools** (`audacity_catalog`, `audacity_help`, `audacity_exec`, `audacity_batch`) and **1 persistent learning ledger** (`audacity_learn`). Together they cover the full Audacity surface without bloating tool definitions.

<details>
<summary><strong>Expand all 26 tools</strong></summary>

| Tool | Scope |
|---|---|
| `audacity_status` | Live health, uptime, PID, catalog counts, quarantined recovery DBs, allowed roots, heal stats |
| `audacity_screenshot` | Live cropped X11 PNG screenshot of headless Audacity |
| `audacity_project` | `new`, `open`, `save`, `backup_copy`, `undo`, `redo`, `set_project`, read-only SQLite `aup3_inspect`, `list_recovered`, `restart` |
| `audacity_import` | Import WAV/FLAC/MP3/OGG/M4A/Opus/AIFF/video (auto-FFmpeg pre-decode when needed; playlists blocked) |
| `audacity_export` | WAV (16/24/32f), FLAC, MP3, OGG, Opus, M4A/AAC, metadata tags, `multiple_by_labels`, `multiple_by_tracks`, verified |
| `audacity_inspect` | Live `tracks`, `clips`, `labels`, `envelopes`, `selection`, `boxes`, plus optional FFmpeg EBU R128 waveform stats |
| `audacity_select` | Time ranges, tracks, spectral frequencies, zero-crossings, clip navigation, save/restore selection |
| `audacity_track` | Create mono/stereo/label/time tracks, mixer (`mute`, `solo`, `volume`/`volume_db`, `pan`, `display`, `scale`, `color`), mix/render, stereo-to-mono, sort, sync-lock |
| `audacity_edit` | `cut`, `copy`, `paste`, `delete`, `split`, `split_cut`, `split_delete`, `split_new`, `join`, `disjoin_silences`, `silence`, `trim`, `duplicate`, `set_clip`, track alignment |
| `audacity_envelope` | Multi-point volume automation (`set_point`, `set_points`, `delete_point`), `fade_in`, `fade_out`, `studio_fade_out`, `crossfade_clips`, `crossfade_tracks`, `adjustable_fade` |
| `audacity_label` | `add`, `batch_add`, `set`, `label_sounds`, `regular_interval`, non-modal `export_txt` / `import_txt`, labeled-audio edits |
| `audacity_dynamics` | Modern 3.7 `compressor` & `limiter`, `legacy_compressor`, `legacy_limiter`, `loudness_normalize` (LUFS/RMS), `normalize`, `amplify`, `auto_duck`, `noise_gate` |
| `audacity_eq_filter` | Arbitrary-point `filter_curve`, `graphic_eq`, `high_pass`, `low_pass`, `notch`, `shelf`, `bass_and_treble`, Nyquist Butterworth `classic_filters`, `wahwah`, spectral edits |
| `audacity_time_pitch` | `change_speed_and_pitch`, `change_pitch` (semitones or %), `change_tempo`, `sliding_stretch`, `paulstretch`, `reverse`, `invert`, `truncate_silence`, `repeat` |
| `audacity_repair_fx` | **Automated 2-pass `noise_reduction`**, `click_removal`, `repair`, `clip_fix`, `reverb`, `delay`, `echo`, `phaser`, `distortion`, `tremolo`, `vocoder` |
| `audacity_generate` | `tone`, `chirp`, `noise` (White/Pink/Brownian), `dtmf`, `pluck`, `rhythm_track`, `risset_drum`, `silence` |
| `audacity_analyze` | Non-modal `measure_audio` (EBU R128 LUFS, LRA, True Peak dBTP, RMS, Peak, DC offset, silences), `find_clipping`, `label_sounds`, `beat_finder`, `sample_data_export`, `compare_audio` |
| `audacity_nyquist` | Execute pure Nyquist v4 Lisp scripts or built-in DSP presets (`mid_side_vocal_remove`, `mid_side_center_isolate`, `dc_offset_remove`, `soft_clip_tanh`, `stereo_width`, `half_gain`) |
| `audacity_plugin` | `list`, `describe`, and `apply` any of 300+ installed LV2 and LADSPA studio plugins |
| `audacity_macro` | `list`, `get`, `save`, `run`, `delete` reusable macros (ships with `podcast_voice_master`, `clean_narration_lufs16`, `trim_and_fade`) |
| `audacity_preferences` | `list` (all live prefs), policy-checked `get`, and policy-checked `set` |
| `audacity_catalog` | Paginated search across all live Commands, Menus, Plugins, and Preferences |
| `audacity_help` | Live parameter schema, defaults, enum values, fuzzy suggestions, and self-learned quirk tips |
| `audacity_exec` | Execute any live Audacity command or menu ID directly under centralized policy |
| `audacity_batch` | Atomic multi-step command pipeline with timing, `stop_on_error`, and optional `Undo` rollback |
| `audacity_learn` | Query or persist recipes, quirks, and self-healing stats in `knowledge.jsonl` |

</details>

---

## Verification

```bash
# Offline unit, security, FIFO, concurrency, Nyquist, and .aup3 suite (zero external deps)
PYTHONPATH=src python3 tests/test_unit_offline.py

# Full 15-stage live zero-mock 1:1 & chaos suite (replace docker with podman if using Podman)
python3 tests/test_live_e2e.py \
  --cmd ./scripts/docker-ctl.sh mcp \
  --chaos-kill-cmd "docker exec audacity-mcp-shared kill -9"
```

The live end-to-end suite verifies **15/15 stages** against headless Audacity 3.7.7: acoustically measured `-16 LUFS` loudness normalization, `-1 dBFS` peak normalization, 2-pass noise reduction floor drop, `-6 dB` Nyquist attenuation, LV2 `Zamcomp` execution, 6-codec `ffprobe`-verified exports, `.aup3` SQLite integrity & reload, live blocking `MeasureRms` modal auto-healing, and live `SIGKILL` recovery.

---

## License

MIT. See [`LICENSE`](LICENSE).
