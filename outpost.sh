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
# Runtime 在首条获准的沙箱命令执行前连接本机 Docker。
export PYTHONPATH="$root/src"
export PATH="$root/node_modules/.bin:$PATH"
exec uv run --no-config --no-project --env-file "$root/.env" \
    "$root/.venv/bin/python" -P -m personal_ai.interfaces.cli.launcher "$root" "${OUTPOST_LAUNCH_MODE:-daily}" "$@"
