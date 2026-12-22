# Changelog

## 1.0.0 — 2026-12-22

- Initial public release of `audacity-mcp`.
- **26 MCP tools** providing 1:1 coverage across Audacity 3.7.x (`461` parameterized commands, `617` callable menus, `66` preferences, Nyquist v4 DSP, and `300+` LV2/LADSPA studio plugins in container mode).
- **Self-healing engine:** atomic Unix-socket daemon transactions (`txn_begin`..`txn_end`), user-private `0700` `fcntl.flock()` in local mode, `O_NONBLOCK` FIFO I/O with `ENXIO` retry and monotonic deadlines, bare-Xvfb X11 modal watchdog (titled, untitled, and crash dialogs), and `.aup3unsaved` quarantine + recovery listing.
- **Self-learning ledger:** persistent JSONL quirk/recipe/heal ledger surfaced inside `audacity_help` and `audacity_learn`.
- **Hardened security boundary:** centralized path containment, `SetPreference` protection against module/path hijacking, Lisp-aware Nyquist comment stripping & symbol sandbox, FFmpeg input validators, `O_NOFOLLOW` FIFO/lock verification, non-root offline container (`--network=none`, `--cap-drop=ALL`).
