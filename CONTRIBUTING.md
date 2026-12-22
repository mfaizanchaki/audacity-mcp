# Contributing

Contributions, bug reports, and verified Audacity 3.7.x quirk entries are welcome.

## Development Setup

```bash
# Run offline unit, security, concurrency, and .aup3 tests (zero dependencies)
PYTHONPATH=src python3 tests/test_unit_offline.py

# Build and run the full 15-stage live + chaos test suite in Docker or Podman
./scripts/docker-ctl.sh build
./scripts/docker-ctl.sh start
PYTHONPATH=src python3 tests/test_live_e2e.py --cmd ./scripts/docker-ctl.sh mcp
```

## Guidelines
- Keep runtime dependencies at **zero** (Python 3.10+ standard library only).
- Route all security-sensitive checks (paths, preferences, Nyquist symbols, modal guards) centrally through `src/audacity_mcp/engine.py`.
- Add an offline regression test in `tests/test_unit_offline.py` for every bug fix or security hardening change.
- Verify any new Audacity command IDs and parameter keys empirically against live `GetInfo: Type=Commands Format=JSON`.
