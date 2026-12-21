#!/bin/bash
# chatd, the Chat tab's service (python -m chatd, chatd/__init__.py):
#
#   bash app/ops/chatd.sh start [--front 127.0.0.1:4180]   start it in the background (QSE_CHAT_URL)
#   bash app/ops/chatd.sh stop [--this-tree]            SIGTERM: open runs end `interrupted` (Continue);
#                                                   --this-tree: only a chatd this checkout started
#   bash app/ops/chatd.sh restart                       stop, then start
#   bash app/ops/chatd.sh status                        pid, interpreter, data, URL and GET /health
#
# From TandemApp's own root the path is ops/chatd.sh; a wheel carries it as chatd/ops/chatd.sh
# (OPS-250). TandemNode runs it when it owns chatd (`tandem-node chat ...`, SRV-823); an engine from
# before engine API 1.7 ran it from its own launchers (ops/start.sh once the engine answered
# /health, `tandem stop`, `tandem chat ...`, OPS-155), and since 1.7 the engine runs none. Its own
# process, never the engine's: ops/stop.sh, an engine restart and a hold leave it alone, and it
# does not touch the engine (ops/engines.sh does not count it). The `chatd` package is found from
# here.
#
# Paths: HERE is TandemApp's root, this file's ../ (the chatd package, dashboard/dist), or in a
# wheel install the folder that holds the chatd package (site-packages: this file is
# <site-packages>/chatd/ops/chatd.sh). TOP holds run/, logs/ and venv/: the repository's root when
# HERE is its app/ (../server/app.py, the engine, is there: a checkout, or DIR/src in an install),
# ~/.tandemllm for a wheel, else HERE. UP is TOP's parent: an install's DIR.
#
# The interpreter, first match: CHATD_PY; PY (serve.env's, exported by start.sh and bin/tandem);
# a wheel's own venv (site-packages/../../../bin/python); the install's venv beside the checkout
# ($UP/venv/bin/python); $TOP/venv/bin/python; $HERE/venv/bin/python; $VIRTUAL_ENV/bin/python;
# python3, said so with its version. chatd needs
# only the standard library; the MCP servers' stored secrets need the venv's `cryptography`, and
# pyproject.toml asks for 3.11.
#
# The environment: run by hand in an installed tree (no serve.env in the environment, REPO unset),
# DIR/run/ops/serve.env and its local.env are parsed as KEY=VALUE data (never executed); then
# QSE_CHATD_ENV, else run/chatd.env of the install or of TOP, when there is one. The forward key,
# QSE_CHAT_FORWARD_KEY, comes from the secrets file the engine reads (QSE_SECRETS, else
# $QSE_STATE_DIR/secrets.env, else ~/.qwen38-spark-engine/secrets.env, start.sh's order); with no
# key there chatd makes <data>/forward.key, which the engine reads too. The admin and metrics
# tokens never reach chatd. Address from QSE_CHAT_URL (http://127.0.0.1:8016), the engine from
# QSE_CHAT_ENGINE (else http://127.0.0.1:$PORT), data in QSE_CHAT_DATA (~/.tandemllm/chat, the pid
# file there too), the log in QSE_CHAT_LOG, else $TOP/logs/chatd.log (ids and counts, never message
# text). TandemNode runs this script when it owns chatd (proxy/nodechat.py, SRV-823).
# `--front HOST:PORT` also serves the dashboard and the Chat tab from this process, for an engine
# whose server has no /v1/chat-app forward yet (chatd/front.py).
set -eu

# Env files are data, not shell programs. Accept KEY=VALUE lines (optionally `export`),
# skip non-assignment shell lines (e.g., `if [ ... = ... ]` / `source`), strip unquoted `#`
# comments, preserve matched quoting without corrupting `"a" "b"`, and expand only safe
# `$VAR` / `${VAR}` references (never executing `$(...)` or backticks).
_expand_env_vars() {
    local _s=$1 _dq=$2 _out="" _i=0 _len=${#1} _ch _nxt _rest _var _end _in_sq=0 _in_dq=0
    while [ "$_i" -lt "$_len" ]; do
        _ch=${_s:_i:1}
        if [ "$_dq" = 0 ] && [ "$_in_sq" = 1 ]; then
            _out+="$_ch"
            [ "$_ch" = "'" ] && _in_sq=0
            _i=$((_i + 1))
            continue
        fi
        if [ "$_ch" = "\\" ] && [ $((_i + 1)) -lt "$_len" ]; then
            _nxt=${_s:_i+1:1}
            if [ "$_dq" = 1 ]; then
                case "$_nxt" in
                    \"|\\|\$|\`) _out+="$_nxt" ;;
                    *) _out+="\\$_nxt" ;;
                esac
            elif [ "$_in_dq" = 1 ]; then
                _out+="\\$_nxt"
            else
                _out+="$_nxt"
            fi
            _i=$((_i + 2))
            continue
        fi
        if [ "$_dq" = 0 ]; then
            if [ "$_in_dq" = 0 ] && [ "$_ch" = "'" ]; then
                _in_sq=1; _out+="$_ch"; _i=$((_i + 1)); continue
            fi
            if [ "$_ch" = '"' ]; then
                if [ "$_in_dq" = 1 ]; then _in_dq=0; else _in_dq=1; fi
                _out+="$_ch"; _i=$((_i + 1)); continue
            fi
        fi
        if [ "$_ch" = '$' ] && [ $((_i + 1)) -lt "$_len" ]; then
            _nxt=${_s:_i+1:1}
            if [ "$_nxt" = '{' ]; then
                _rest=${_s:_i+2}
                case "$_rest" in
                    *\}*)
                        _var=${_rest%%\}*}
                        case "$_var" in
                            ''|[0-9]*|*[!A-Za-z0-9_]*)
                                _out+='$'; _i=$((_i + 1)) ;;
                            *)
                                _out+="${!_var-}"
                                _i=$((_i + 3 + ${#_var})) ;;
                        esac ;;
                    *)
                        _out+='$'; _i=$((_i + 1)) ;;
                esac
                continue
            fi
            case "$_nxt" in
                [A-Za-z_])
                    _end=$((_i + 2))
                    while [ "$_end" -lt "$_len" ]; do
                        case "${_s:_end:1}" in
                            [A-Za-z0-9_]) _end=$((_end + 1)) ;;
                            *) break ;;
                        esac
                    done
                    _var=${_s:_i+1:_end-_i-1}
                    _out+="${!_var-}"
                    _i=$_end
                    continue ;;
            esac
        fi
        _out+="$_ch"
        _i=$((_i + 1))
    done
    _ENV_VAL="$_out"
}

_parse_env_value() {
    local _raw=$1 _i=0 _len _q="" _ch _prev="" _s _inner _matched=0 _had_lead=0
    if [ "${_raw:0:1}" = " " ] || [ "${_raw:0:1}" = $'\t' ]; then
        _had_lead=1
    fi
    _raw=${_raw#"${_raw%%[![:space:]]*}"}
    _len=${#_raw}
    while [ "$_i" -lt "$_len" ]; do
        _ch=${_raw:_i:1}
        if [ "$_q" = "'" ]; then
            [ "$_ch" = "'" ] && _q=""
        elif [ "$_q" = '"' ]; then
            if [ "$_ch" = "\\" ] && [ $((_i + 1)) -lt "$_len" ]; then
                _i=$((_i + 2)); _prev=""; continue
            fi
            [ "$_ch" = '"' ] && _q=""
        else
            if [ "$_ch" = "\\" ] && [ $((_i + 1)) -lt "$_len" ]; then
                _i=$((_i + 2)); _prev=""; continue
            fi
            if [ "$_ch" = "'" ] || [ "$_ch" = '"' ]; then
                _q="$_ch"
            elif [ "$_ch" = '#' ] && { { [ "$_i" -eq 0 ] && [ "$_had_lead" -eq 1 ]; } || [ "$_prev" = " " ] || [ "$_prev" = $'\t' ]; }; then
                _raw=${_raw:0:_i}
                break
            fi
        fi
        _prev="$_ch"
        _i=$((_i + 1))
    done
    _s=${_raw%"${_raw##*[![:space:]]}"}
    _len=${#_s}
    if [ "$_len" -ge 2 ] && [ "${_s:0:1}" = "'" ] && [ "${_s:_len-1:1}" = "'" ]; then
        _inner=${_s:1:_len-2}
        case "$_inner" in
            *\'*) ;;
            *) _ENV_VAL="$_inner"; return 0 ;;
        esac
    elif [ "$_len" -ge 2 ] && [ "${_s:0:1}" = '"' ] && [ "${_s:_len-1:1}" = '"' ]; then
        _i=1; _matched=0
        while [ "$_i" -lt "$_len" ]; do
            _ch=${_s:_i:1}
            if [ "$_ch" = "\\" ] && [ $((_i + 1)) -lt "$_len" ]; then
                _i=$((_i + 2)); continue
            fi
            if [ "$_ch" = '"' ]; then
                [ "$_i" -eq $((_len - 1)) ] && _matched=1
                break
            fi
            _i=$((_i + 1))
        done
        if [ "$_matched" = 1 ]; then
            _expand_env_vars "${_s:1:_len-2}" 1
            return 0
        fi
    fi
    _expand_env_vars "$_s" 0
}

read_env_file() {
    local _env_file=$1 _env_line _env_key _env_raw _ENV_VAL
    [ -f "$_env_file" ] || return 0
    while IFS= read -r _env_line || [ -n "${_env_line:-}" ]; do
        _env_line=${_env_line%$'\r'}
        _env_line=${_env_line#"${_env_line%%[![:space:]]*}"}
        case "$_env_line" in ''|\#*) continue ;; esac
        case "$_env_line" in
            export[[:space:]]*)
                _env_line=${_env_line#export}
                _env_line=${_env_line#"${_env_line%%[![:space:]]*}"} ;;
        esac
        case "$_env_line" in *=*) ;; *) continue ;; esac
        _env_key=${_env_line%%=*}
        case "$_env_key" in
            ''|[0-9]*|*[!A-Za-z0-9_]*) continue ;;
        esac
        _env_raw=${_env_line#*=}
        _parse_env_value "$_env_raw"
        printf -v "$_env_key" '%s' "$_ENV_VAL"
        export "$_env_key"
    done < "$_env_file"
}

HERE="$(cd "$(dirname "$0")/.." && pwd)"
WHEEL_PY=""
if [ "$(basename "$HERE")" = chatd ] && [ -f "$HERE/__init__.py" ] && [ -f "$HERE/__main__.py" ]; then
    HERE="$(cd "$HERE/.." && pwd)"          # a wheel install: HERE holds the chatd package
    WHEEL_PY="$(cd "$HERE/../../.." 2>/dev/null && pwd)/bin/python"
fi
TOP="$HERE"
if [ -f "$HERE/../server/app.py" ]; then TOP="$(cd "$HERE/.." && pwd)"; fi
UP="$(cd "$TOP/.." && pwd)"                  # an install's DIR when TOP is DIR/src
if [ -n "$WHEEL_PY" ]; then TOP="$HOME/.tandemllm"; UP="$HOME"; fi
if [ -z "${REPO:-}" ] && [ -f "$UP/.tandemllm-install" ] && [ -f "$UP/run/ops/serve.env" ]; then
    read_env_file "$UP/run/ops/serve.env"
    read_env_file "$UP/run/local.env"
fi
CHATD_ENV="${QSE_CHATD_ENV:-$TOP/run/chatd.env}"
[ -n "${QSE_CHATD_ENV:-}" ] || [ ! -f "$UP/.tandemllm-install" ] || CHATD_ENV="$UP/run/chatd.env"
if [ -f "$CHATD_ENV" ]; then read_env_file "$CHATD_ENV"; fi
DATA="${QSE_CHAT_DATA:-$HOME/.tandemllm/chat}"
PIDF="$DATA/chatd.pid"
LOG="${QSE_CHAT_LOG:-$TOP/logs/chatd.log}"
URL="${QSE_CHAT_URL:-http://127.0.0.1:8016}"
ADDR="${URL#*://}"; ADDR="${ADDR%%/*}"
case "$ADDR" in *:*) CHOST="${ADDR%:*}"; CPORT="${ADDR##*:}" ;; *) CHOST="$ADDR"; CPORT=8016 ;; esac
case "$CPORT" in ''|*[!0-9]*) echo "[chatd] QSE_CHAT_URL=$URL has no port number"; exit 2 ;; esac
HEALTH="http://$CHOST:$CPORT/health"
SECRETS="${QSE_SECRETS:-${QSE_STATE_DIR:+$QSE_STATE_DIR/secrets.env}}"
SECRETS="${SECRETS:-$HOME/.qwen38-spark-engine/secrets.env}"
cmd="${1:-status}"; shift || true

health() { curl -s -m "${1:-1}" "$HEALTH" 2>/dev/null || true; }
is_chatd_health() { case "$1" in *'"service": "chatd"'*|*'"service":"chatd"'*) return 0 ;; esac; return 1; }
# a pid is chatd when it lives and its command line runs `-m chatd`: a pid file whose pid was
# reused by another process is not a running chatd, and stop never signals that process
cmdline() {
    if [ -r "/proc/$1/cmdline" ]; then tr '\0' ' ' < "/proc/$1/cmdline"; else ps -o args= -p "$1" 2>/dev/null || true; fi
}
is_chatd() {
    [ -n "$1" ] && kill -0 "$1" 2>/dev/null || return 1
    case " $(cmdline "$1") " in *" -m chatd "*) return 0 ;; esac
    return 1
}
pid_of() { [ -f "$PIDF" ] && tr -dc '0-9' < "$PIDF" || true; }
alive() { is_chatd "$(pid_of)"; }
version_of() { "$1" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null; }

# PYBIN and PYVER: the interpreter that runs chatd, in the order above
pick_python() {
    local c v here_venv=""
    if [ -n "${CHATD_PY:-}" ]; then
        v="$(version_of "$CHATD_PY")" || { echo "[chatd] CHATD_PY=$CHATD_PY does not run"; return 1; }
        PYBIN="$CHATD_PY"; PYVER="$v"; return 0
    fi
    [ "$HERE" = "$TOP" ] || here_venv="$HERE/venv/bin/python"     # the same venv when HERE is TOP
    for c in "${PY:-}" "$WHEEL_PY" "$UP/venv/bin/python" "$TOP/venv/bin/python" "$here_venv" \
             "${VIRTUAL_ENV:+$VIRTUAL_ENV/bin/python}"; do
        [ -n "$c" ] && [ -e "$c" ] || continue
        if [ -f "$c" ] && [ -x "$c" ] && v="$(version_of "$c")"; then
            PYBIN="$c"; PYVER="$v"; return 0
        fi
        echo "[chatd] $c does not run; trying the next interpreter"
    done
    PYBIN="$(command -v python3 || true)"
    [ -n "$PYBIN" ] && PYVER="$(version_of "$PYBIN")" || { echo "[chatd] no venv and no python3 found"; return 1; }
    echo "[chatd] no venv found: using the system python3 ($PYBIN, $PYVER)"
    case "$PYVER" in 3.1[1-9].*|3.[2-9][0-9].*) ;;
        *) echo "[chatd] WARNING: Python $PYVER is older than 3.11, the version TandemLLM is tested with" ;;
    esac
}

forward_key() {
    local k
    [ -f "$SECRETS" ] || return 0
    k="$(grep -E '^[[:space:]]*(export[[:space:]]+)?QSE_CHAT_FORWARD_KEY=' "$SECRETS" | tail -1 | cut -d= -f2- | tr -d '\r' || true)"
    k="${k#[\"\']}"; k="${k%[\"\']}"
    if [ -n "$k" ]; then export QSE_CHAT_FORWARD_KEY="$k"; fi
}

show() {   # the running chatd, for start and status
    local pid h exe tree
    pid="$(pid_of)"
    h="$(health 2)"
    exe="$(cmdline "$pid" | awk '{print $1}')"
    tree="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
    echo "[chatd] running: pid $pid, $URL, chatd $(printf '%s' "$h" | sed -n 's/.*"version": *"\([^"]*\)".*/\1/p')"
    echo "[chatd] python $exe ($(version_of "$exe" || echo '?')), data $DATA${tree:+, tree $tree}"
    echo "[chatd] health ${h:-(no answer)}"
}

start() {
    if alive; then echo "[chatd] already running"; show; return 0; fi
    rm -f "$PIDF"
    local h
    h="$(health 1)"
    if [ -n "$h" ]; then
        if is_chatd_health "$h"; then
            echo "[chatd] a chatd this data folder does not know answers on $URL (another install?): $h"
        else
            echo "[chatd] port $CPORT is taken by another program (QSE_CHAT_URL=$URL)"
        fi
        return 1
    fi
    mkdir -p "$DATA" "$(dirname "$LOG")" 2>/dev/null && [ -w "$DATA" ] \
        || { echo "[chatd] cannot write the data folder $DATA (QSE_CHAT_DATA)"; return 1; }
    pick_python || return 1
    forward_key
    export QSE_CHAT_ENGINE="${QSE_CHAT_ENGINE:-http://127.0.0.1:${PORT:-8000}}"
    FRONT=()
    DASH="$HERE/dashboard/dist"; [ -z "$WHEEL_PY" ] || DASH="$HERE/proxy/dashboard"
    if [ "${1:-}" = "--front" ]; then FRONT=(--front "$2" --dashboard "$DASH"); fi
    cd "$HERE"
    # as start.sh launches the engine: its own session, nothing inherited above stdio (a hold's
    # box lock came down to the engine that way once)
    for fd in /proc/$$/fd/* /dev/fd/*; do
        fd=${fd##*/}
        case "$fd" in 0|1|2|255|*[!0-9]*) ;; *) eval "exec $fd>&-" 2>/dev/null || true ;; esac
    done
    SETSID=(); command -v setsid >/dev/null 2>&1 && SETSID=(setsid)
    ${SETSID[@]+"${SETSID[@]}"} nohup env -u QSE_ADMIN_TOKEN -u QSE_METRICS_TOKEN PYTHONPATH="$HERE" \
        "$PYBIN" -u -m chatd --host "$CHOST" --port "$CPORT" --data "$DATA" ${FRONT[@]+"${FRONT[@]}"} \
        >> "$LOG" 2>&1 < /dev/null &
    local pid=$!
    echo "$pid" > "$PIDF"
    for _ in $(seq 1 50); do
        kill -0 "$pid" 2>/dev/null || break
        is_chatd_health "$(health 1)" && { echo "[chatd] started with $PYBIN ($PYVER)"; show; return 0; }
        sleep 0.2
    done
    if kill -0 "$pid" 2>/dev/null; then
        echo "[chatd] FAILED: pid $pid did not answer $HEALTH within 10 s; stopped it"
        kill -TERM "$pid" 2>/dev/null || true
    else
        echo "[chatd] FAILED: chatd exited at start ($PYBIN, port $CPORT)"
    fi
    rm -f "$PIDF"
    echo "[chatd] last lines of $LOG:"
    tail -20 "$LOG" 2>/dev/null | sed 's/^/    /'
    return 1
}

stop() {
    local pid tree
    pid="$(pid_of)"
    if ! is_chatd "$pid"; then
        [ -f "$PIDF" ] && echo "[chatd] not running (a stale pid file, removed)" || echo "[chatd] not running"
        rm -f "$PIDF"; return 0
    fi
    # OPS-260: start.sh in engine mode stops the chat's chatd, but never another tree's (a test tree
    # on the same box shares the data folder's pid file); start runs it from this checkout
    tree="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
    if [ "${1:-}" = "--this-tree" ] && [ -n "$tree" ] && [ "$tree" != "$(cd "$HERE" && pwd -P)" ]; then
        echo "[chatd] pid $pid is another tree's chatd ($tree): left running"; return 0
    fi
    kill -TERM "$pid"
    for _ in $(seq 1 60); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
    kill -0 "$pid" 2>/dev/null && kill -KILL "$pid"
    rm -f "$PIDF"
    echo "[chatd] stopped"
}

case "$cmd" in
    start) start "$@" ;;
    stop) stop "$@" ;;
    restart) stop; start "$@" ;;
    status)
        if alive; then show; exit 0; fi
        echo "[chatd] not running ($URL, data $DATA)"
        h="$(health 1)"
        if is_chatd_health "$h"; then echo "[chatd] a chatd of another tree answers on $URL: $h"; fi
        exit 1
        ;;
    *) echo "usage: $0 start [--front HOST:PORT] | stop [--this-tree] | restart | status"; exit 2 ;;
esac
