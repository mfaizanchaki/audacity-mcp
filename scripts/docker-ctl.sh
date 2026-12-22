#!/usr/bin/env bash
# Portable Headless Container Controller (supports both Podman and Docker).
# Runs Audacity 3.7.x + Xvfb + isolated null-sink PulseAudio + FFmpeg + 300+ LV2/LADSPA plugins offline.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

if [ -n "${CONTAINER_ENGINE:-}" ]; then
  ENGINE="$CONTAINER_ENGINE"
elif command -v podman >/dev/null 2>&1; then
  ENGINE="podman"
elif command -v docker >/dev/null 2>&1; then
  ENGINE="docker"
else
  echo "ERROR: Neither podman nor docker found on PATH." >&2
  exit 1
fi

CONTAINER_NAME="${AUDACITY_CONTAINER_NAME:-audacity-mcp-shared}"
IMAGE_NAME="${AUDACITY_IMAGE_NAME:-audacity-mcp:1}"
WORK_DIR="${AUDACITY_WORK_DIR:-$HOME/audacity-mcp-work}"
STATE_DIR="${AUDACITY_STATE_DIR:-$HOME/.local/share/audacity-mcp-state}"
MEMORY_LIMIT="${AUDACITY_MEMORY_LIMIT:-4g}"
PIDS_LIMIT="${AUDACITY_PIDS_LIMIT:-256}"

mkdir -p -m 0700 "$WORK_DIR" "$STATE_DIR"
chmod 0700 "$WORK_DIR" "$STATE_DIR"

# Security invariant: STATE_DIR (containing audacity.cfg and daemon socket) must NEVER overlap WORK_DIR (/work).
WORK_REAL="$(cd "$WORK_DIR" && pwd -P)"
STATE_REAL="$(cd "$STATE_DIR" && pwd -P)"
case "$STATE_REAL" in
  "$WORK_REAL"|"$WORK_REAL"/*)
    echo "ERROR: AUDACITY_STATE_DIR ($STATE_REAL) must not reside inside AUDACITY_WORK_DIR ($WORK_REAL)." >&2
    exit 1
    ;;
esac
case "$WORK_REAL" in
  "$STATE_REAL"/*)
    echo "ERROR: AUDACITY_WORK_DIR ($WORK_REAL) must not reside inside AUDACITY_STATE_DIR ($STATE_REAL)." >&2
    exit 1
    ;;
esac

# Collect host hardening env vars to forward consistently to container start and mcp exec
FORWARD_ENV_ARGS=()
for var in \
  AUDACITY_DISABLE_NYQUIST \
  AUDACITY_NYQUIST_PRESETS_ONLY \
  AUDACITY_ALLOW_NYQUIST_FILE_IO \
  AUDACITY_ALLOW_UNSAFE_PREFS \
  AUDACITY_ALLOW_PURGE_UNSAVED \
  AUDACITY_ALLOWED_ROOTS
do
  if [ -n "${!var+x}" ]; then
    FORWARD_ENV_ARGS+=(-e "$var=${!var}")
  fi
done

is_running() {
  [ "$("$ENGINE" inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || echo false)" = "true" ]
}

container_exists() {
  "$ENGINE" inspect "$CONTAINER_NAME" >/dev/null 2>&1
}

wait_socket() {
  local tries=0
  while [ $tries -lt 480 ]; do
    if ! is_running; then
      return 1
    fi
    if "$ENGINE" exec "$CONTAINER_NAME" test -S /state/tmp/audacity-daemon.sock 2>/dev/null; then
      return 0
    fi
    sleep 0.25
    tries=$((tries + 1))
  done
  return 1
}

cmd_build() {
  "$ENGINE" build -t "$IMAGE_NAME" -f "$REPO_ROOT/docker/Containerfile" "$REPO_ROOT"
}

cmd_start() {
  if is_running; then
    wait_socket
    return 0
  fi
  if container_exists; then
    "$ENGINE" rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
  fi

  EXTRA_ARGS=()
  VOL_OPT="rw"
  if [ "$ENGINE" = "podman" ]; then
    EXTRA_ARGS+=(--userns=keep-id)
    if [ "${AUDACITY_SELINUX_RELABEL:-0}" = "1" ]; then
      VOL_OPT="rw,Z"
    fi
  else
    if [ "$(id -u)" -eq 0 ]; then
      echo "ERROR: Refusing to run container as UID 0 under Docker. Run as a non-root user." >&2
      exit 1
    fi
    EXTRA_ARGS+=(--user "$(id -u):$(id -g)")
  fi

  "$ENGINE" run -d \
    --name "$CONTAINER_NAME" \
    --restart=no \
    --network=none \
    --cap-drop=ALL \
    --security-opt no-new-privileges \
    --memory="$MEMORY_LIMIT" \
    --pids-limit="$PIDS_LIMIT" \
    ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} \
    ${FORWARD_ENV_ARGS[@]+"${FORWARD_ENV_ARGS[@]}"} \
    -v "$STATE_REAL:/state:$VOL_OPT" \
    -v "$WORK_REAL:/work:$VOL_OPT" \
    "$IMAGE_NAME" >/dev/null

  if ! wait_socket; then
    echo "ERROR: $CONTAINER_NAME failed to bring up daemon socket" >&2
    "$ENGINE" logs --tail 40 "$CONTAINER_NAME" >&2 || true
    return 1
  fi
}

cmd_stop() {
  if container_exists; then
    "$ENGINE" stop -t 8 "$CONTAINER_NAME" >/dev/null 2>&1 || true
    "$ENGINE" rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
  fi
}

cmd_status() {
  if is_running; then
    echo "container: running ($CONTAINER_NAME, engine=$ENGINE, image=$IMAGE_NAME)"
    "$ENGINE" exec "$CONTAINER_NAME" python3 -c '
import json
from audacity_mcp.engine import DaemonClient
print(json.dumps(DaemonClient().call("status"), indent=2))
'
  else
    echo "container: stopped ($CONTAINER_NAME, engine=$ENGINE, image=$IMAGE_NAME)"
  fi
}

cmd_logs() {
  "$ENGINE" logs --tail "${1:-80}" "$CONTAINER_NAME" 2>&1 || true
}

cmd_mcp() {
  if ! is_running; then
    cmd_start >&2
  else
    wait_socket >&2
  fi
  exec "$ENGINE" exec -i ${FORWARD_ENV_ARGS[@]+"${FORWARD_ENV_ARGS[@]}"} "$CONTAINER_NAME" python3 -m audacity_mcp
}

case "${1:-status}" in
  build)   cmd_build ;;
  start)   cmd_start && echo "$CONTAINER_NAME started (work dir: $WORK_REAL, state dir: $STATE_REAL)" ;;
  stop)    cmd_stop && echo "$CONTAINER_NAME stopped" ;;
  restart) cmd_stop; cmd_start && echo "$CONTAINER_NAME restarted" ;;
  status)  cmd_status ;;
  logs)    cmd_logs "${2:-80}" ;;
  mcp)     cmd_mcp ;;
  *)
    echo "Usage: ./scripts/docker-ctl.sh {build|start|stop|restart|status|logs|mcp}" >&2
    exit 2
    ;;
esac
