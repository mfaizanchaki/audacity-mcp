#!/usr/bin/env bash
set -euo pipefail

mkdir -p /state/config/audacity /state/data/audacity /state/data/audacity-mcp/recovered_unsaved /state/cache /state/tmp/audacity_temp /state/tmp/audacity-mcp /tmp
chmod 0700 /state /state/config /state/config/audacity /state/data /state/data/audacity-mcp /state/data/audacity-mcp/recovered_unsaved /state/cache /state/tmp /state/tmp/audacity_temp /state/tmp/audacity-mcp 2>/dev/null || true

if [ ! -f /state/config/audacity/audacity.cfg ]; then
  cp /app/audacity_seed.cfg /state/config/audacity/audacity.cfg
  PIPE_SO="$(find /usr/lib -name 'mod-script-pipe.so' 2>/dev/null | head -n 1 || true)"
  if [ -n "$PIPE_SO" ]; then
    PIPE_MTIME="$(date -r "$PIPE_SO" +%Y-%m-%dT%H:%M:%S)"
    sed -i "s|/usr/lib/audacity/modules/mod-script-pipe.so|$PIPE_SO|g" /state/config/audacity/audacity.cfg
    sed -i "s|__PIPE_MTIME__|$PIPE_MTIME|g" /state/config/audacity/audacity.cfg
  fi
fi

# Clean orphaned X lock, Pulse socket, and stale Audacity script pipes from prior hard exits
rm -f /tmp/.X99-lock /tmp/audacity_script_pipe.* /state/tmp/pulse-native /state/tmp/audacity_temp/audacity-lock-* 2>/dev/null || true

# Start isolated container-local null-sink PulseAudio (zero host audio access)
pulseaudio --daemonize=yes --disallow-exit --exit-idle-time=-1 --use-pid-file=no -nF /app/pulse_null.pa 2>/dev/null || true

if [ $# -gt 0 ]; then
  exec "$@"
fi

exec sleep infinity
