#!/usr/bin/env bash
# RVCLink server-side install / start helper (clean-room rebuild).
#
# Expected layout (the client's one-click deploy creates exactly this):
#   $INSTALL_DIR/
#     src/server/rvc_server.py, engine.py, deploy.sh
#     src/common/protocol.py
#     models/            (.pth / .index files)
#     token.txt          (auth token, chmod 600, generated if missing)
#     server.log, server.pid
#
# Usage:
#   bash deploy.sh install   # venv (if possible) + numpy + token + dirs
#   bash deploy.sh start     # start in background (nohup + pid file)
#   bash deploy.sh stop
#   bash deploy.sh restart
#   bash deploy.sh status
#   bash deploy.sh logs      # tail -f server.log
#
# Environment overrides:
#   INSTALL_DIR  default: directory containing this script's ../../
#                (i.e. the parent of src/), or $PWD if that looks wrong
#   BIND         default 127.0.0.1 (reach it through an SSH tunnel;
#                set 0.0.0.0 only behind a firewall you control)
#   PORT         default 8765
#   PYTHON       default python3
#   RVC_ENGINE_MODULE  external RVC adapter, e.g. /root/rvc/adapter.py:RVCEngine
#   RVC_PACKAGE_ROOT   root of the downloaded ModelScope RVC package;
#                normally written by the client's one-click deploy into
#                $INSTALL_DIR/rvc_env.sh, which this script sources.
#
# The venv is created with --system-site-packages so the server image's
# PyTorch (AutoDL PyTorch 2.1.2 / CUDA 11.8 / Python 3.10) stays visible
# to the RVC engine adapter.  The auth token is never printed to logs.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_INSTALL_DIR="$(cd "$SCRIPT_DIR/../.." 2>/dev/null && pwd || pwd)"
INSTALL_DIR="${INSTALL_DIR:-$DEFAULT_INSTALL_DIR}"
BIND="${BIND:-127.0.0.1}"
PORT="${PORT:-8765}"
# AutoDL: Python lives in /root/miniconda3/bin, not on PATH in
# non-login shells (verified live).  Auto-detect unless PYTHON is set.
if [ -n "${PYTHON:-}" ]; then
    PYTHON_BIN="$PYTHON"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
elif [ -x /root/miniconda3/bin/python ]; then
    PYTHON_BIN="/root/miniconda3/bin/python"
elif [ -x /opt/conda/bin/python ]; then
    PYTHON_BIN="/opt/conda/bin/python"
else
    PYTHON_BIN="python3"
fi
MODELS_DIR="$INSTALL_DIR/models"
TOKEN_FILE="$INSTALL_DIR/token.txt"
LOG_FILE="$INSTALL_DIR/server.log"
PID_FILE="$INSTALL_DIR/server.pid"
VENV_DIR="$INSTALL_DIR/.venv"

# One-click deploy records RVC_PACKAGE_ROOT here (no secrets).
if [ -f "$INSTALL_DIR/rvc_env.sh" ]; then
    # shellcheck disable=SC1091
    . "$INSTALL_DIR/rvc_env.sh"
fi
export RVC_PACKAGE_ROOT="${RVC_PACKAGE_ROOT:-}"
export RVC_ENGINE_MODULE="${RVC_ENGINE_MODULE:-}"

log() { echo "[deploy] $*"; }

venv_python() {
    if [ -x "$VENV_DIR/bin/python" ]; then
        echo "$VENV_DIR/bin/python"
    else
        echo "$PYTHON_BIN"
    fi
}

ensure_dirs() {
    mkdir -p "$MODELS_DIR" "$INSTALL_DIR"
}

ensure_token() {
    ensure_dirs
    if [ ! -s "$TOKEN_FILE" ]; then
        "$PYTHON_BIN" -c 'import secrets; print(secrets.token_urlsafe(24))' > "$TOKEN_FILE"
        chmod 600 "$TOKEN_FILE"
        log "generated auth token -> $TOKEN_FILE"
    fi
}

cmd_install() {
    ensure_dirs
    ensure_token
    if [ ! -x "$VENV_DIR/bin/python" ]; then
        if "$PYTHON_BIN" -m venv --system-site-packages "$VENV_DIR" 2>/dev/null; then
            log "created venv at $VENV_DIR (system-site-packages: image PyTorch visible)"
        else
            log "python3-venv unavailable; falling back to system python + pip --user"
            rm -rf "$VENV_DIR"
        fi
    fi
    local py
    py="$(venv_python)"
    # The bundled server only needs numpy.  Real RVC inference runs in
    # your own RVC environment via RVC_ENGINE_MODULE (see engine.py) —
    # this script deliberately does not try to install PyTorch/RVC.
    if "$py" -c 'import numpy' 2>/dev/null; then
        log "numpy already available for $py"
    elif [ "$py" = "$PYTHON_BIN" ]; then
        "$py" -m pip install --user 'numpy>=1.24'
    else
        "$py" -m pip install --upgrade pip
        "$py" -m pip install 'numpy>=1.24'
    fi
    if [ -n "$RVC_PACKAGE_ROOT" ]; then
        log "RVC package root: $RVC_PACKAGE_ROOT"
    fi
    log "install complete. Token file: $TOKEN_FILE (value not printed)"
}

is_running() {
    [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null
}

cmd_start() {
    ensure_dirs
    ensure_token
    if is_running; then
        log "already running (pid $(cat "$PID_FILE"))"
        return 0
    fi
    local py
    py="$(venv_python)"
    cd "$INSTALL_DIR"
    PYTHONPATH="$INSTALL_DIR/src" nohup "$py" -m server.rvc_server \
        --host "$BIND" --port "$PORT" \
        --token-file "$TOKEN_FILE" --models-dir "$MODELS_DIR" \
        >> "$LOG_FILE" 2>&1 &
    echo $! > "$PID_FILE"
    sleep 1
    if is_running; then
        log "started pid $(cat "$PID_FILE") on $BIND:$PORT (log: $LOG_FILE)"
        log "token file: $TOKEN_FILE (value not printed)"
        if [ -n "$RVC_PACKAGE_ROOT" ]; then
            log "RVC package root: $RVC_PACKAGE_ROOT"
        fi
    else
        log "failed to start; last log lines:"
        tail -n 30 "$LOG_FILE" || true
        return 1
    fi
}

cmd_stop() {
    if is_running; then
        kill "$(cat "$PID_FILE")"
        for _ in 1 2 3 4 5; do
            is_running || break
            sleep 1
        done
        if is_running; then
            kill -9 "$(cat "$PID_FILE")" || true
        fi
        log "stopped"
    else
        log "not running"
    fi
    rm -f "$PID_FILE"
}

cmd_status() {
    if is_running; then
        echo "running pid=$(cat "$PID_FILE") bind=$BIND port=$PORT models=$MODELS_DIR"
        "$PYTHON_BIN" - "$BIND" "$PORT" <<'PY' || true
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
probe = "127.0.0.1" if host in ("0.0.0.0", "::") else host
try:
    with socket.create_connection((probe, port), timeout=2):
        print(f"port {port}: accepting connections")
except OSError as exc:
    print(f"port {port}: NOT reachable ({exc})")
PY
    else
        echo "stopped (install_dir=$INSTALL_DIR)"
    fi
}

cmd_logs() {
    touch "$LOG_FILE"
    tail -n 100 -f "$LOG_FILE"
}

case "${1:-}" in
    install) cmd_install ;;
    start)   cmd_start ;;
    stop)    cmd_stop ;;
    restart) cmd_stop; cmd_start ;;
    status)  cmd_status ;;
    logs)    cmd_logs ;;
    *)
        echo "usage: bash deploy.sh {install|start|stop|restart|status|logs}" >&2
        exit 2
        ;;
esac
