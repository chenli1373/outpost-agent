# Outpost Agent

运行在本机的个人 AI 助手。你可以在终端里和它对话、交办后台任务，也可以开启主动聊天和桌面提醒。

## 当前功能

- **命令行对话**。流式回答、恢复历史会话，支持模型直连和中转。
- **后台任务**。聊天期间可在后台运行任务、查看进展、处理授权和导出结果。
- **主动建议与提醒**。从指定的本地来源发现可办事项，确认后建立任务。开启主动聊天后，空闲时可以发起对话。
- **本地 Skill**。导入和使用 Skill，通过任务反馈生成修订候选，支持评测、审批和版本回退。

## 快速开始

需要 Linux、Python 3.11+、`uv` 和 npm。Pi 适配器使用项目锁定的 Node.js 24。

```bash
uv sync --locked
npm ci
cp .env.example .env
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/outpost.sh" "$HOME/.local/bin/outpost"
```

如果已从旧版安装并更新了仓库，运行 `ln -sfn "$PWD/outpost.sh" "$HOME/.local/bin/outpost"` 更新命令链接。

在 `.env` 中填写模型 API Key，例如 `DEEPSEEK_API_KEY`，并确保 `~/.local/bin` 在 `PATH` 中。然后在想工作的目录打开终端，运行 `outpost`。

直接运行 `outpost` 开始新对话，运行 `outpost --continue` 续接当前项目最近的会话。

`Ctrl+C` 或 `/exit` 会结束对话和本次启动的本地服务，取消仍在运行的任务并保留已保存的记录和产物。聊天中输入 `/help` 查看命令。会话和任务数据保存在安装目录的 `.personal-ai/` 中。

## 许可证

[MIT](LICENSE)
