#!/usr/bin/env bash
set -eu
root=$(dirname "$(readlink -f -- "${BASH_SOURCE[0]}")")
if [[ ! -x "$root/.venv/bin/python" || ! -x "$root/node_modules/.bin/node" ]]; then
    printf '请先在 %s 安装锁定的 Python 和 Node 依赖。\n' "$root" >&2
    exit 1
fi
if [[ ! -f "$root/.env" ]]; then
    printf '请先在 %s 配置 .env。\n' "$root" >&2
    exit 1
fi
prepare_sandbox() {
    local docker_state runtime
    if ! command -v docker >/dev/null || ! command -v systemctl >/dev/null; then
        printf 'Outpost 沙箱需要本机 Docker 和 systemd。\n' >&2
        return 1
    fi
    if ! docker_state=$(systemctl show --property=ActiveState --value docker.service); then
        printf '无法查询本机 Docker 服务状态。\n' >&2
        return 1
    fi
    case "$docker_state" in
        active) ;;
        inactive|failed)
            if [[ ! -t 0 ]]; then
                printf 'Docker 服务未运行。可在交互式终端重新启动 Outpost，以便 sudo 验证。\n' >&2
                return 1
            fi
            printf '正在启动 Docker。若 sudo 提示，请输入本机密码。\n' >&2
            if ! sudo systemctl start docker.service; then
                printf 'Docker 服务启动失败。请检查上方提示。\n' >&2
                return 1
            fi
            ;;
        *)
            printf 'Docker 服务当前状态为 %s，请待服务稳定后重试。\n' "$docker_state" >&2
            return 1
            ;;
    esac
    if ! runtime=$(docker --host unix:///var/run/docker.sock info \
        --format '{{if index .Runtimes "outpost-gvisor"}}ready{{end}}'); then
        printf '无法连接本机 Docker。请检查服务及当前用户的访问权限。\n' >&2
        return 1
    fi
    if [[ $runtime != ready ]]; then
        printf '本机 Docker 尚未注册 outpost-gvisor。请先完成 V5 沙箱部署。\n' >&2
        return 1
    fi
}
if ! prepare_sandbox; then
    printf '任务沙箱暂不可用，Outpost 仍会启动。\n' >&2
fi
export PYTHONPATH="$root/src"
export PATH="$root/node_modules/.bin:$PATH"
exec uv run --no-config --no-project --env-file "$root/.env" \
    "$root/.venv/bin/python" -P -m personal_ai.interfaces.cli.launcher "$root" "${OUTPOST_LAUNCH_MODE:-daily}" "$@"
