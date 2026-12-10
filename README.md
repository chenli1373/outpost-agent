# Outpost Agent

Outpost 是运行在本机的终端 AI 助手。你可以跟它聊天、让它在后台处理项目任务，也可以使用 Skill、定时跟进和桌面提醒。

## 快速开始

需要 Linux、Python 3.11+、`uv` 和 npm。`npm ci` 会安装项目锁定的 Node.js 24。

在仓库目录运行以下命令安装并设置启动入口。

```bash
uv sync --locked
npm ci
test -e .env || cp .env.example .env
mkdir -p "$HOME/.local/bin"
ln -sfn "$PWD/outpost.sh" "$HOME/.local/bin/outpost"
```

在 `.env` 填写 API Key。使用 DeepSeek 官方 API 时，填 `DEEPSEEK_API_KEY` 即可。使用中转站时，填 `RELAY_BASE_URL` 和 `RELAY_API_KEY`，按中转站要求设置 `RELAY_PROTOCOL`。如果中转站不提供模型目录，再填写 `RELAY_MODEL`。完整配置项见 [`.env.example`](.env.example)。

确认 `~/.local/bin` 在 `PATH` 中，然后到你要工作的目录运行 `outpost`。用 `outpost --continue` 续接该项目最近的会话。

## 常用操作

| 想做什么 | 怎么做 |
| --- | --- |
| 切换模型 | `/model`，用方向键选择、回车确认、Esc 取消 |
| 交办项目任务 | `/work 当前目录 整理本周已完成事项` |
| 回到聊天 | 输入「先聊聊」让任务在后台继续，或输入「先聊聊，任务暂停」 |
| 找回旧会话 | `/resume` 打开按目录分组的会话列表 |
| 删除当前会话 | `/delete` 后输入 `y`。会话从历史移除，原始记录和已导出的文件仍保留 |
| 查看更多命令 | `/help` |
| 退出并停止本次服务 | `/exit` 或 `Ctrl+C`。正在运行的任务会取消，已保存的记录和产物会保留 |

## 本地配置与数据

- **模型。** 官方连接直接在 `/model` 展示候选。中转站先显示常用项，展开「查看全部候选」可查询目录或手动添加。选过的模型会记住。已有 `models.json` 的安装会优先读取该文件里的模型配置，API Key 仍放在 `.env`。
- **人格与工作规则。** 首次配置可在安装目录运行 `cp -n persona.example.json persona.json`，再编辑 `persona.json` 调整聊天人格。已有任务沿用创建时的人格。在安装目录放 `AGENTS.md` 可设置全局工作规则，项目自己的规则首次使用或更新时须确认。
- **Skill。** 用 `/skills` 查看可调用项，输入 `$` 选择。要安装公开 GitHub 仓库里的某个 Skill，可在对话中使用 `$skill-installer` 并确认提案。共享安装目录默认是 `~/.personal-ai/skills`，可设置 `PERSONAL_AI_SKILL_INSTALL_ROOT`。
- **会话和产物。** 会话与任务记录保存在安装目录的 `.personal-ai/`，项目产物在 `~/personal-ai-data/outputs/projects/`。定时跟进需要本地服务保持运行。

## 许可证

[MIT](LICENSE)
