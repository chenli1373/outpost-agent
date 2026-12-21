# Outpost Agent

Outpost 是运行在本机的 AI 助手。它基于 Pi Agent 原生 Agent Loop，支持自然语言聊天、项目任务、工具调用、Skill、定时跟进、桌面端和微信入口。

## 快速开始

环境要求：Linux、Python 3.11+、`uv`、Node.js 24 和 npm。

```bash
uv sync --locked
npm ci
test -e .env || cp .env.example .env
mkdir -p "$HOME/.local/bin"
ln -sfn "$PWD/outpost.sh" "$HOME/.local/bin/outpost"
```

在 `.env` 中配置模型：

- DeepSeek 官方接口：`DEEPSEEK_API_KEY`
- 中转站：`RELAY_BASE_URL`、`RELAY_API_KEY`、`RELAY_PROTOCOL`，必要时设置 `RELAY_MODEL`

完整配置项见 [`.env.example`](.env.example)。启动：

```bash
outpost                 # 在当前目录开始或继续工作
outpost --continue      # 续接当前项目最近的会话
./outpost.sh --desktop  # 启动桌面端
```

安装桌面菜单入口：

```bash
./scripts/install-linux-desktop.sh
```

## 使用方式

直接用自然语言告诉 Outpost 你要做什么即可。当前目录是总会话范围，任务会在对应项目会话中执行；电脑端和微信端可以共享同一个会话，切换会话不会丢失历史记录。

常用命令：

| 目的 | 命令 |
| --- | --- |
| 选择模型 | `/model` |
| 找回会话 | `/resume` |
| 查看 Skill | `/skills` |
| 查看或取消定时跟进 | `/periodic`、`/periodic cancel` |
| 查看待处理事项 | `/todo` |
| 查看成果 | `/deliveries`、`/artifacts` |
| 查看排队消息 | `/queue` |
| 查看记忆与偏好 | `/memory` |
| 管理权限 | `/permissions`、`/authorize` |

不记得命令时，直接描述目标，Outpost 会根据上下文引导你完成操作。

## Skill 与文件

- 使用 `$skill-name` 调用 Skill，`/skills` 查看可用 Skill。
- 文件可放入安装目录的 `inbox/`，也可以从已绑定的微信发送。
- 任务输入、工具调用和交付物受权限与沙箱控制；原件不会被自动覆盖。
- 生成的项目成果默认保存在 `~/personal-ai-data/outputs/`。

## 安全与数据

Outpost 默认在本机运行。模型可见的文件、网络访问、工具权限和任务预算由当前任务的授权控制。处理敏感材料前，请确认使用的模型端点和授权范围。

本仓库不包含个人配置、数据库、日志、截图、验收材料或本地测试数据；这些内容只保留在本机。

## 许可证

[MIT](LICENSE)
