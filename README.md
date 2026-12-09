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

### 总会话与项目任务

在总会话里可以闲聊、讨论做法或交办任务。比如说「跟进当前目录的项目进度」会建立独立的项目会话。「先聊聊」让当前任务在后台继续，「先聊聊，任务暂停」会暂停后回到总会话。

| 操作 | 用法 |
| --- | --- |
| 登记项目短名 | `/project 周报 /绝对路径/周报` |
| 在指定项目交办新任务 | `/work 周报 整理本周已完成事项` |
| 在原会话内追问 | `/resume 会话ID`，再输入后续要求 |
| 记住或撤销一段只读范围 | `/reads remember docs/`、`/reads revoke` |
| 核对选定文件的 Git 改动 | `/git @docs/进度.md` |
| 设定定时跟进或取消 | `/periodic 86400 5`、`/periodic cancel` |
| 查看简报和归档 | `/briefings` |

可以在 Outpost 安装目录创建 `AGENTS.md`，全局工作规则会在每次交办和续办时加载。项目目录直属的 `AGENTS.md` 首次使用和采用新版都须确认。规则只影响工作方式，权限仍由工具授权控制。产物按项目和会话保存在 `~/personal-ai-data/outputs/projects/`。定时跟进在本地服务运行期间触发。

`Ctrl+C` 或 `/exit` 会结束对话和本次启动的本地服务，取消仍在运行的任务并保留已保存的记录和产物。聊天中输入 `/help` 查看命令。会话和任务数据保存在安装目录的 `.personal-ai/` 中。

输入 `/model` 打开模型选择列表。用上下方向键选择、回车确认、Esc 取消。也可以直接输入 `/model <别名>`。

官方连接会在菜单中发现候选。中转站先显示已配置和已选过的模型，进入「查看全部候选」查询当前连接的模型目录。选中才保存到 Outpost 本地状态。有参数缺失时，Outpost 会标明「临时额度」，并从 32,000 输出 Token 起算，按上下文窗口为输入留空间。可在「手动添加模型」中填写明确的额度，或给确认支持工具的模型启用工具。

新接入 DeepSeek 官方时可只设置 `DEEPSEEK_API_KEY`。新接入中转站时设置 `RELAY_BASE_URL` 和 `RELAY_API_KEY`，必要时指定 `RELAY_PROTOCOL`。没指定 `RELAY_MODEL` 时启动器会通过模型目录选择初始模型。首次接入的中转站没有模型目录时，在 `.env` 填一个 `RELAY_MODEL` 作为初始模型。

Outpost 启动时读取安装目录下的 `models.json`。在 `default` 中填默认别名，在 `models` 中按别名登记端点、实际请求的模型 ID 和 Token 额度。`credential_env` 填 `.env` 里的凭据变量名。把 Key 保存在 `.env`，只登记这个 Key 有权使用的模型。修改后重启 Outpost。

```json
{
  "default": "relay",
  "models": {
    "relay": {
      "endpoint": "relay",
      "base_url": "https://relay.example/v1",
      "protocol": "openai-responses",
      "credential_env": "RELAY_API_KEY",
      "model": "model-id",
      "context_window": 262144,
      "max_output_tokens": 8192
    }
  }
}
```

安装目录里没有 `models.json` 时，Outpost 读取 `.env` 中的原有模型设置，包括 `RELAY_MODEL_2`、`RELAY_MODEL_3` 等。总会话的闲聊支持同一端点内切换，主动聊天使用服务默认模型。

安装目录下的 `persona.json` 是当前全局人格。保存文件后，新会话和日常聊天会直接读取，已有任务沿用创建时的人格。文件缺失时，Outpost 用最近保存的人格生成文件。已读取到的变更会加入历史，回滚会把选中的版本写回文件。开发验收默认使用隔离状态目录中的人格文件。

离线状态备份包含数据库里已记录的人格历史。若要保留刚保存、尚未读取的编辑，请也备份 `persona.json`。

保持 `outpost` 运行，在另一个终端查看当前人格、历史版本，或恢复某一版。

```bash
cd ~/outpost-agent
PYTHONPATH=src .venv/bin/python -m personal_ai persona
PYTHONPATH=src .venv/bin/python -m personal_ai persona-versions
PYTHONPATH=src .venv/bin/python -m personal_ai rollback-persona 1
```

## 许可证

[MIT](LICENSE)
