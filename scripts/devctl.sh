#!/usr/bin/env bash
# quant-ant 前后端启停控制
#
# 用法：
#   scripts/devctl.sh start   [all|api|web]   # 后台启动（默认 all）
#   scripts/devctl.sh stop    [all|api|web]   # 优雅停止，10 秒后强杀
#   scripts/devctl.sh restart [all|api|web]
#   scripts/devctl.sh lan                     # 局域网启动 Web，供同 Wi-Fi 的 iPad/手机访问
#   scripts/devctl.sh status                  # 进程 / 端口 / 健康检查
#   scripts/devctl.sh logs    [api|web] [-f]  # 查看日志，-f 跟随
#   scripts/devctl.sh build                   # 构建前端产物，由 API 托管
#
# 端口可用 API_PORT / WEB_PORT 覆盖。PID 在 .run/，日志在 logs/dev/。

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_DIR="$ROOT/.run"
LOG_DIR="$ROOT/logs/dev"
API_PORT="${API_PORT:-8000}"
WEB_PORT="${WEB_PORT:-5173}"
WEB_HOST="${WEB_HOST:-127.0.0.1}"
API_PID="$RUN_DIR/api.pid"
WEB_PID="$RUN_DIR/web.pid"
API_LOG="$LOG_DIR/api.log"
WEB_LOG="$LOG_DIR/web.log"
PY="$ROOT/.venv/bin/python"
NODE="${NODE_BIN:-node}"
VITE_JS="$ROOT/web/node_modules/vite/bin/vite.js"
API_PATTERN="scripts.run_api"
WEB_PATTERN="vite"

mkdir -p "$RUN_DIR" "$LOG_DIR"

info() { printf '%s\n' "$*"; }
err() { printf '错误: %s\n' "$*" >&2; }

# ---------- 进程工具 ----------

pid_alive() { kill -0 "$1" 2>/dev/null; }

# 校验 PID 是否是我们要的那个进程，防止系统回收 PID 后误杀无关进程。
# ps 不可用（受限沙箱）时退回只信 PID 存活，避免把运行中的服务误判为未运行。
pid_is() {
    local pid="$1" pattern="$2" cmd rc
    [ -n "$pattern" ] || return 0
    cmd="$(ps -o command= -p "$pid" 2>/dev/null)"
    rc=$?
    if [ "$rc" -ne 0 ] || [ -z "$cmd" ]; then
        return 0
    fi
    case "$cmd" in
        *"$pattern"*) return 0 ;;
        *) return 1 ;;
    esac
}

# read_pid <pidfile> [命令行特征]；文件过期会顺手清掉
read_pid() {
    local file="$1" pattern="${2:-}" pid
    [ -f "$file" ] || return 1
    pid="$(cat "$file" 2>/dev/null)"
    case "$pid" in
        '' | *[!0-9]*) rm -f "$file"; return 1 ;;
    esac
    if ! pid_alive "$pid" || ! pid_is "$pid" "$pattern"; then
        rm -f "$file"
        return 1
    fi
    printf '%s' "$pid"
}

port_pids() { lsof -nP -tiTCP:"$1" -sTCP:LISTEN 2>/dev/null; }

kill_tree() {
    local pid="$1" sig="${2:-TERM}" child
    for child in $(pgrep -P "$pid" 2>/dev/null); do
        kill_tree "$child" "$sig"
    done
    kill -"$sig" "$pid" 2>/dev/null || true
}

wait_port() {
    local port="$1" secs="${2:-30}" i=0 limit
    limit=$((secs * 2))
    while [ "$i" -lt "$limit" ]; do
        [ -n "$(port_pids "$port")" ] && return 0
        sleep 0.5
        i=$((i + 1))
    done
    return 1
}

# ---------- 前置检查 ----------

check_api_env() {
    if [ ! -x "$PY" ]; then
        err "未找到 ${PY}，先建虚拟环境：python3.12 -m venv .venv && .venv/bin/python -m pip install -e '.[dev]'"
        return 1
    fi
    return 0
}

check_web_env() {
    if [ ! -f "$VITE_JS" ]; then
        err "未找到 web/node_modules/vite，先装前端依赖：npm --prefix web ci"
        return 1
    fi
    return 0
}

# ---------- 后端 ----------

start_api() {
    local pid
    if pid="$(read_pid "$API_PID" "$API_PATTERN")"; then
        info "API 已在运行（pid ${pid}，端口 ${API_PORT}）"
        return 0
    fi
    if [ -n "$(port_pids "$API_PORT")" ]; then
        err "端口 $API_PORT 已被其他进程占用：$(port_pids "$API_PORT" | tr '\n' ' ')"
        err "先执行 stop，或换端口：API_PORT=8001 scripts/devctl.sh start api"
        return 1
    fi
    check_api_env || return 1

    # 走 scripts.run_api，保持与 README 一致的启动方式；cwd 必须是仓库根
    nohup bash -c "cd '$ROOT' && exec '$PY' -m scripts.run_api --port '$API_PORT'" \
        >>"$API_LOG" 2>&1 &
    pid=$!
    echo "$pid" >"$API_PID"

    if wait_port "$API_PORT" 30; then
        info "API   已启动  pid $pid  http://127.0.0.1:$API_PORT  (日志 $API_LOG)"
        return 0
    fi
    err "API 30 秒内未监听 ${API_PORT}，最近日志："
    tail -n 20 "$API_LOG" >&2
    stop_api >/dev/null 2>&1
    return 1
}

stop_api() {
    local pid pids="" p still=0 i=0
    if pid="$(read_pid "$API_PID" "$API_PATTERN")"; then
        pids="$pid"
    fi
    for p in $(port_pids "$API_PORT"); do
        case " $pids " in *" $p "*) ;; *) pids="$pids $p" ;; esac
    done

    if [ -z "${pids// /}" ]; then
        info "API   未在运行"
        rm -f "$API_PID"
        return 0
    fi

    for p in $pids; do kill_tree "$p" TERM; done
    while [ "$i" -lt 20 ]; do
        still=0
        for p in $pids; do pid_alive "$p" && still=1; done
        [ "$still" -eq 0 ] && break
        sleep 0.5
        i=$((i + 1))
    done
    if [ "$still" -eq 1 ]; then
        for p in $pids; do kill_tree "$p" KILL; done
        info "API   优雅退出超时，已强制结束"
    fi
    rm -f "$API_PID"
    info "API   已停止"
}

# ---------- 前端 ----------

start_web() {
    local pid
    if pid="$(read_pid "$WEB_PID" "$WEB_PATTERN")"; then
        info "Web 已在运行（pid ${pid}，端口 ${WEB_PORT}）"
        return 0
    fi
    if [ -n "$(port_pids "$WEB_PORT")" ]; then
        err "端口 $WEB_PORT 已被其他进程占用：$(port_pids "$WEB_PORT" | tr '\n' ' ')"
        err "先执行 stop，或换端口：WEB_PORT=5174 scripts/devctl.sh start web"
        return 1
    fi
    check_web_env || return 1

    # 直接跑 vite.js 而非 npm run dev，避免 npm 包一层导致 PID 与信号传递失真
    nohup bash -c "cd '$ROOT/web' && exec '$NODE' '$VITE_JS' --host '$WEB_HOST' --port '$WEB_PORT'" \
        >>"$WEB_LOG" 2>&1 &
    pid=$!
    echo "$pid" >"$WEB_PID"

    if wait_port "$WEB_PORT" 40; then
        info "Web   已启动  pid $pid  http://127.0.0.1:$WEB_PORT  (监听 ${WEB_HOST}，日志 $WEB_LOG)"
        return 0
    fi
    err "Web 40 秒内未监听 ${WEB_PORT}，最近日志："
    tail -n 20 "$WEB_LOG" >&2
    stop_web >/dev/null 2>&1
    return 1
}

stop_web() {
    local pid pids="" p still=0 i=0
    if pid="$(read_pid "$WEB_PID" "$WEB_PATTERN")"; then
        pids="$pid"
    fi
    for p in $(port_pids "$WEB_PORT"); do
        case " $pids " in *" $p "*) ;; *) pids="$pids $p" ;; esac
    done

    if [ -z "${pids// /}" ]; then
        info "Web   未在运行"
        rm -f "$WEB_PID"
        return 0
    fi

    for p in $pids; do kill_tree "$p" TERM; done
    while [ "$i" -lt 20 ]; do
        still=0
        for p in $pids; do pid_alive "$p" && still=1; done
        [ "$still" -eq 0 ] && break
        sleep 0.5
        i=$((i + 1))
    done
    if [ "$still" -eq 1 ]; then
        for p in $pids; do kill_tree "$p" KILL; done
        info "Web   优雅退出超时，已强制结束"
    fi
    rm -f "$WEB_PID"
    info "Web   已停止"
}

# ---------- 状态 ----------

show_one() {
    local label="$1" pidfile="$2" pattern="$3" port="$4" url="$5" pid code
    if pid="$(read_pid "$pidfile" "$pattern")"; then
        code="$(curl -s -o /dev/null -m 3 -w '%{http_code}' "$url" 2>/dev/null)"
        printf '  %-3s 运行中  pid %-7s 端口 %-5s HTTP %s\n' "$label" "$pid" "$port" "${code:-000}"
    else
        printf '  %-3s 未运行  端口 %-5s %s\n' "$label" "$port" \
            "$([ -n "$(port_pids "$port")" ] && echo '（端口被其他进程占用）' || echo '')"
    fi
}

show_status() {
    local api_up=0
    info "quant-ant 状态（${ROOT}）"
    show_one API "$API_PID" "$API_PATTERN" "$API_PORT" "http://127.0.0.1:$API_PORT/healthz"
    show_one Web "$WEB_PID" "$WEB_PATTERN" "$WEB_PORT" "http://127.0.0.1:$WEB_PORT"

    if read_pid "$API_PID" "$API_PATTERN" >/dev/null; then
        api_up=1
        # healthz 内部走 repo.health()：503 表示进程活着但数据库不通
        local body
        body="$(curl -s -m 3 "http://127.0.0.1:$API_PORT/healthz" 2>/dev/null)"
        case "$body" in
            *'"status":"ok"'*) info "  依赖  PostgreSQL 连接正常" ;;
            '') info "  依赖  healthz 无响应" ;;
            *) info "  依赖  PostgreSQL 异常：$(printf '%s' "$body" | head -c 160)" ;;
        esac
    fi

    if [ -d "$ROOT/web/dist" ]; then
        if [ "$api_up" -eq 1 ]; then
            info "  产物  web/dist 存在，当前由 API 托管"
        else
            info "  产物  web/dist 存在，当前未托管"
        fi
    else
        info "  产物  web/dist 不存在（生产模式先跑 scripts/devctl.sh build）"
    fi
}

# ---------- 入口 ----------

lan_ip() {
    local iface ip
    iface="$(route -n get default 2>/dev/null | awk '/interface:/{print $2}')"
    if [ -n "$iface" ]; then
        ip="$(ipconfig getifaddr "$iface" 2>/dev/null)"
        [ -n "$ip" ] && { printf '%s' "$ip"; return 0; }
    fi
    for iface in en0 en1 en2; do
        ip="$(ipconfig getifaddr "$iface" 2>/dev/null)"
        [ -n "$ip" ] && { printf '%s' "$ip"; return 0; }
    done
    return 1
}

# 局域网模式：Web 监听 0.0.0.0 供同 Wi-Fi 设备访问；API 仍只监听本机，由 Vite 代理。
cmd_lan() {
    local ip
    if [ -n "$(port_pids "$API_PORT")" ] \
        && curl -s -o /dev/null -m 3 "http://127.0.0.1:$API_PORT/healthz" 2>/dev/null; then
        info "API   已在监听 ${API_PORT}，复用现有进程"
    else
        info "API   未就绪，先启动本机 API ..."
        start_api || return 1
    fi

    stop_web
    WEB_HOST=0.0.0.0 start_web || return 1

    ip="$(lan_ip)"
    echo
    if [ -n "$ip" ]; then
        info "局域网访问  http://$ip:$WEB_PORT"
        info "同一 Wi-Fi 的 iPad / 手机打开上面地址；连不上时先允许 macOS 防火墙放行 node。"
    else
        info "未取到局域网 IP：用 ipconfig getifaddr en0 查看后访问 http://<IP>:$WEB_PORT"
    fi
    info "API 仍只监听 127.0.0.1:${API_PORT}，由 Vite 代理 /api、/healthz、/ws。"
}

usage() {
    sed -n '2,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

cmd_start() {
    case "${1:-all}" in
        all) start_api && start_web ;;
        api) start_api ;;
        web) start_web ;;
        *) err "未知目标 ${1}，可选 all|api|web"; return 2 ;;
    esac
}

cmd_stop() {
    case "${1:-all}" in
        all) stop_web; stop_api ;;
        api) stop_api ;;
        web) stop_web ;;
        *) err "未知目标 ${1}，可选 all|api|web"; return 2 ;;
    esac
}

cmd_restart() {
    cmd_stop "${1:-all}"
    sleep 1
    cmd_start "${1:-all}"
}

cmd_logs() {
    local svc="${1:-api}" file follow=0
    case "$svc" in
        api) file="$API_LOG" ;;
        web) file="$WEB_LOG" ;;
        -f) file="$API_LOG" follow=1 ;;
        *) err "未知目标 ${svc}，可选 api|web"; return 2 ;;
    esac
    [ "${2:-}" = "-f" ] && follow=1
    [ -f "$file" ] || { err "日志不存在：$file"; return 1; }
    if [ "$follow" -eq 1 ]; then tail -n 50 -f "$file"; else tail -n 80 "$file"; fi
}

cmd_build() {
    check_web_env || return 1
    info "构建前端产物到 web/dist ..."
    ( cd "$ROOT" && npm --prefix web run build )
}

case "${1:-}" in
    start) shift; cmd_start "$@" ;;
    stop) shift; cmd_stop "$@" ;;
    restart) shift; cmd_restart "$@" ;;
    lan) cmd_lan ;;
    status) show_status ;;
    logs) shift; cmd_logs "$@" ;;
    build) cmd_build ;;
    '' | -h | --help | help) usage ;;
    *) err "未知命令 $1"; usage; exit 2 ;;
esac
