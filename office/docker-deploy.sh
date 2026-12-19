#!/usr/bin/env bash
set -euo pipefail

# 标准办公镜像构建入口：docker compose build → 固定镜像 ID → .image-id。
# 不把密码写入脚本。当前用户无 Docker 权限时，直接使用 sudo，按系统提示输入密码。
ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
COMPOSE_FILE="${ROOT_DIR}/docker-compose.yaml"
IMAGE="${OUTPOST_OFFICE_IMAGE:-outpost-office:v1}"

if docker info >/dev/null 2>&1; then
    DOCKER=(docker)
elif sudo -v && sudo docker info >/dev/null 2>&1; then
    DOCKER=(sudo docker)
else
    echo "无法连接 Docker daemon。请确认 Docker 已启动，或当前用户有 Docker 权限。" >&2
    exit 1
fi

"${DOCKER[@]}" compose -f "${COMPOSE_FILE}" build --pull=never office
IMAGE_ID="$("${DOCKER[@]}" image inspect --format '{{.Id}}' "${IMAGE}")"
if [[ ! "${IMAGE_ID}" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "Docker 返回的镜像 ID 无效：${IMAGE_ID}" >&2
    exit 1
fi

printf '%s\n' "${IMAGE_ID}" > "${ROOT_DIR}/.image-id"
printf '办公镜像已构建：%s\n固定镜像 ID 已写入：%s\n' "${IMAGE}" "${ROOT_DIR}/.image-id"
