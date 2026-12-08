# Outpost Agent

运行在本机的个人 AI 助手。你可以在终端里和它对话、交办后台任务，也可以开启主动聊天和桌面提醒。

## 当前功能

- **命令行对话**。流式回答、恢复历史会话，支持模型直连和中转。
- **后台任务**。退出聊天后，运行中的任务可在服务端继续。查看任务进展、处理授权并导出结果。
- **主动建议与提醒**。从指定的本地来源发现可办事项，确认后建立任务。开启主动聊天后，空闲时可以发起对话。
- **本地 Skill**。导入和使用 Skill，通过任务反馈生成修订候选，支持评测、审批和版本回退。

## 快速开始

需要 Linux、Python 3.11+、`uv` 和 npm。Pi 适配器使用项目锁定的 Node.js 24。

```bash
uv sync --locked
npm ci
cp .env.example .env
mkdir -p inbox
```

在 `.env` 中填写模型 API Key，例如 `DEEPSEEK_API_KEY`，然后运行以下命令启动服务。

```bash
PYTHONPATH=src uv run --locked --env-file .env python -m personal_ai serve --inbox inbox
```

另开一个终端，在项目目录里开始对话。

```bash
PYTHONPATH=src uv run --locked python -m personal_ai runtime-chat
```

聊天中输入 `/help` 查看命令。会话和任务状态默认保存在本地 `.personal-ai/` 目录。

## 许可证

[MIT](LICENSE)
