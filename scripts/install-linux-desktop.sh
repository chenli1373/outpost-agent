#!/usr/bin/env bash
set -eu

root=$(dirname "$(readlink -f -- "${BASH_SOURCE[0]}")")/..
root=$(readlink -f -- "$root")
applications_dir="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$applications_dir"

entry="$applications_dir/outpost.desktop"
cat > "$entry" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Outpost
Comment=本机个人 AI 工作台
Exec=$root/scripts/launch-linux-desktop.sh
TryExec=$root/scripts/launch-linux-desktop.sh
Path=$root
Terminal=false
Categories=Utility;Office;
StartupNotify=true
Icon=$root/frontend/prototypes/outpost.svg
StartupWMClass=org.outpost.Desktop
X-GNOME-UsesNotifications=true
Keywords=AI;对话;任务;工作台;
DESKTOP
chmod 0644 "$entry"
printf '已安装 Outpost Linux 应用入口：%s\n' "$entry"
printf '从应用菜单启动即可。删除入口可执行：rm -- %q\n' "$entry"
