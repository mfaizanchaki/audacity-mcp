# Changelog

## 1.0.1 — 2026-12-23

- **Fixed Audacity 3.7.x `NoiseReduction` preference keys & reload behavior:** `audacity_repair_fx(effect="noise_reduction")` now writes the actual Audacity 3.7.x `NoiseReductionBase::Settings::PrefsIO` keys (`/Effects/NoiseReduction/Gain` and `/Effects/NoiseReduction/ReductionChoice`, plus `Sensitivity` and `FreqSmoothing`) rather than legacy `NoiseGain`/`Method`.
- **Automatic lossless checkpoint reload for changed `NoiseReduction` settings:** In headless mode, when requested `NoiseReduction` parameters differ from startup-loaded config or a prior profile is already cached in RAM, the server saves a private `.aup3` copy, restarts Audacity so `Settings::PrefsIO` loads the exact requested dB reduction cleanly, reopens the project, and cleans up stale checkpoints.
- **Fixed Pass-2 target selection in `noise_reduction`:** When `start`/`end` are omitted, Pass 2 now explicitly re-selects the full wave tracks (or specified `track`) instead of remaining stuck on Pass 1's `noise_start..noise_end` profile window.
- **Strengthened live E2E Stage 07:** Now omits `start`/`end` and asserts a real `>= 14.0 dB` noise floor drop at `noise_gain_db=18.0` (instead of `>= 5.5 dB`).

## 1.0.0 — 2026-12-22

- Initial public release of `audacity-mcp`.
- **26 MCP tools** providing 1:1 coverage across Audacity 3.7.x (`461` parameterized commands, `617` callable menus, `66` preferences, Nyquist v4 DSP, and `300+` LV2/LADSPA studio plugins in container mode).
- **Self-healing engine:** atomic Unix-socket daemon transactions (`txn_begin`..`txn_end`), user-private `0700` `fcntl.flock()` in local mode, `O_NONBLOCK` FIFO I/O with `ENXIO` retry and monotonic deadlines, bare-Xvfb X11 modal watchdog (titled, untitled, and crash dialogs), and `.aup3unsaved` quarantine + recovery listing.
- **Self-learning ledger:** persistent JSONL quirk/recipe/heal ledger surfaced inside `audacity_help` and `audacity_learn`.
- **Hardened security boundary:** centralized path containment, `SetPreference` protection against module/path hijacking, Lisp-aware Nyquist comment stripping & symbol sandbox, FFmpeg input validators, `O_NOFOLLOW` FIFO/lock verification, non-root offline container (`--network=none`, `--cap-drop=ALL`).
