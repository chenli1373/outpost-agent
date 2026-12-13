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

在 `.env` 填写 API Key。使用 DeepSeek 官方 API 时，填 `DEEPSEEK_API_KEY` 即可。使用中转站时，填 `RELAY_BASE_URL` 和 `RELAY_API_KEY`，按中转站要求设置 `RELAY_PROTOCOL`。如果中转站不提供模型目录，再填写 `RELAY_MODEL`。网页搜索和网页读取统一使用 DeepSeek 官方接口，需要另外配置 `DEEPSEEK_API_KEY`。完整配置项见 [`.env.example`](.env.example)。

确认 `~/.local/bin` 在 `PATH` 中，然后到你要工作的目录运行 `outpost`。用 `outpost --continue` 续接该项目最近的会话。

## 常用操作

| 想做什么 | 怎么做 |
| --- | --- |
| 切换模型 | `/model`，用方向键选择、回车确认、Esc 取消 |
| 交办项目任务 | 直接说「整理一下当前目录里本周已完成的事项」，也可用 `/work` |
| 回到聊天 | 输入「先聊聊」让任务在后台继续，或输入「先聊聊，任务暂停」 |
| 找回旧会话 | `/resume` 打开按目录分组的会话列表 |
| 接回暂停的任务 | 重启后用 `/resume` 打开原会话，按提示用 `/recover` 接管。仍显示暂停时，输入「接着做」继续 |
| 按变化跟进项目 | 在项目会话输入 `/periodic watch 1800 6 plan.md "验收 记录.md"`，确认后每半小时检查一次，共 6 次。首次建立基线，之后材料和任务都没变时不调用模型 |
| 查看或取消跟进 | `/periodic` 查看计划，`/periodic cancel` 取消，`/briefings` 查看简报，`/todo` 查看阻塞。普通 `/periodic 1800 6` 仍按期执行 |
| 查看需要我决定的事 | 输入 `/todo`，再用 `/tasks 3` 打开第 3 号任务，核对请求后处理 |
| 查看成果记录 | `/deliveries` 展示最近 20 份成果的版本、保存、审查和接受情况。按页尾提示查看更早记录。打开对应任务后，用 `/artifacts` 查看内容或处理冲突 |
| 给当前任务排下一轮 | 输入 `/queue add 只列出还没完成的事项`。普通文字保存在本机，等前一轮完成后自动续办 |
| 查看和取回排队消息 | `/queue` 查看编号，`/queue undo 3` 把第 3 号电脑消息取回输入框。已开始处理的消息不能取回 |
| 只给这一稿留意见 | `/feedback 8 第二段只保留结论` 给成果 8 留本机备注，`/feedback 8` 查看。不会自动改稿或提交给模型 |
| 保存项目偏好 | 在已绑定项目的周报或研究任务里输入 `/prefer 8 summary 摘要用列表`，确认后保存在对应项目。已有同名偏好时须显式更正。用 `/memory` 查看 |
| 提交长期 Skill 改进 | 在已完成的工作周报或个人安装 Skill 任务里使用 `/learn <长期要求>`，按提示选取原稿。候选仍需验证和适用审批 |
| 删除当前会话 | `/delete` 后输入 `y`。确认后删除该会话在 Outpost 中的记录。已导出的文件仍保留 |
| 查看更多命令 | `/help` |
| 退出并停止本次服务 | `/exit` 或 `Ctrl+C`。已保存的记录和产物会保留。符合条件的后台项目任务会在下次启动时接续；需要确认的任务可在 `/tasks` 查看 |

## 用微信接着聊

在电脑端输入 `/wechat bind`，用本人微信扫码确认。保持 Outpost 和电脑在线。输入 `/wechat` 后加一个空格可以浏览操作，用 Tab 补全。手机发「微信帮助」查看用法。

| 想做什么 | 操作 |
|---|---|
| 查看当前会话、排队消息数量和待确认文件数量 | 手机发「微信状态」，或在电脑输入 `/wechat status` |
| 在手机继续电脑上的任务 | 电脑打开任务后输入 `/wechat share`。手机发「有哪些会话」，5 分钟内在下一条消息回复列表中 # 后的数字。也可以说「切到 V5 验收」或发 `/resume 12` |
| 共享当前电脑总会话 | 电脑输入 `/wechat share-main`。共享后两端会使用同一份日常聊天历史。手机说「打开微信任务会话」可回到任务入口 |
| 询问图片 | 在任务会话发一张图片，下一条发「用 DeepSeek 看这张图：图里有什么？」。图片会交给 DeepSeek 官方 Flash 处理 |
| 询问文档 | 发一份 PDF、DOCX、PPTX 或 XLSX，下一条发「读这份文档：总结主要结论」。电脑用 `/wechat files` 核对文件和用途，确认后才上传到 DeepSeek |
| 撤回共享或断开 | 电脑用 `/wechat unshare` 撤回当前任务共享，用 `/wechat unshare-main` 撤回总会话共享，用 `/wechat unbind` 解绑 |

附件跟进限同一会话、5 分钟内紧接着的一条消息。若中途聊了别的内容或一次发了多个文件，可按文件名指定，例如「读文档『报告.pdf』：总结主要结论」。微信显示发送结果待核对时，先在手机核实，Outpost 不会自动重发这条消息。

## 任务沙箱

输入 `/sandbox` 可查看当前状态和空闲倒计时。启动 Outpost 时默认加载沙箱配置，显示「待命」。启动、查看状态、普通聊天、文件工具和联网工具都不会连接 Docker。待命状态不代表本机环境已通过检查。

基础命令 `pwd`、`printf` 和已适配的办公 Skill 脚本通过授权后可在沙箱中执行。首条命令通过审查并排到执行名额后，Outpost 才连接本机 Docker，在断网的 gVisor 容器内执行。容器里的 `/work` 是临时工作目录。同一轮内可复用容器，每条命令结束后重新计时。连续空闲 60 秒就删除容器，随后需要时用同一工作目录重建。等待联网审批、轮次结束、取消或超时时会提前释放。轮次结束会清理临时目录。镜像和共享 Docker 服务保留。

执行需要本机 `/usr/bin/docker`、可访问的 `/var/run/docker.sock`、已注册的 `outpost-gvisor` 运行时和本地镜像。启用套接字激活的系统可在首次使用时唤醒 Docker。默认镜像为已验证的 Linux amd64 版 `node:20-alpine`，固定 ID 为 `sha256:11cedc39e663e7c5d5cb9cc77a461a0d2adc25537b94e6831a6108f09cb2001b`。其他部署可在 `.env` 设置 `OUTPOST_SANDBOX_IMAGE_ID`，填写已验证本地镜像的完整 `sha256:` ID。Outpost 不会自动拉取镜像或请求 sudo。环境不可用时命令会报错，禁止转到宿主机执行，聊天仍可继续。

### 受信项目的智能审批

电脑端输入 `/permissions smart`，核对镜像和范围后确认。已有的仅办公授权不会自动扩权。只想自动处理办公文件可用 `/permissions office`。输入 `/permissions interactive` 恢复交互审批。

例如在包含 `calc.py` 和 `test_calc.py` 的项目中输入 `/work 当前目录 修复 calc.py 中的计算错误，运行 test_calc.py 验证`。对自己了解的项目选择「始终信任」。智能审批适用于**所有始终信任的项目**，在电脑端新交办和追问时生效，每轮最长 30 分钟。仅本次信任、定时跟进、微信和重启恢复均不获得自动测试权。输入 `/permissions revoke <目录>` 可撤销目录信任。

项目文件沿用原来的读取、局部修改和新建权限，整文件覆盖仍需确认。Pi 可以通过现有的 `bash` 执行以下离线检查，审批不调用模型。

| 检查 | 受支持的调用示例 |
|---|---|
| Node.js 语法 | `node --check src/main.js` |
| Node.js 单元测试 | `node --test test.mjs --inputs src/main.mjs` |
| Python 语法 | `python -m py_compile calc.py` |
| Python 单元测试 | `python -m unittest test_calc.py --inputs calc.py` |

Node.js 使用默认镜像，Python 复用办公镜像。首个文件是检查目标，`--inputs` 是 Outpost 解析的依赖文件列表，无依赖时省略。只使用项目相对路径，每次最多 32 个源码和 JSON 文件，单文件最多 1 MiB、合计最多 4 MiB。每次检查都在独立断网容器中运行，所列文件以只读副本提供，结束后立即清理。测试输出会返回当前模型。缺少依赖时检查可能失败，系统不会自动安装依赖或转到宿主机执行。

### 独立网页审批（默认关闭）

如果已配置 DeepSeek 网页读取服务，可在电脑端输入 `/permissions review` 并确认。它独立于项目检查和办公审批。先设置需要的权限模式，再开启独立审批。输入 `/permissions review off` 或切换权限模式即可关闭。

例如在始终信任的项目中输入 `/work 当前目录 请阅读 https://example.com/guide 并总结要点`。当 Pi 请求读取同一地址且尚未获得联网权限，Outpost 先在本地核对请求，再用当前任务的模型单独判断一次。通过后只允许 DeepSeek 读取这一个地址一次，不会获得 30 分钟联网权。明确拒绝时停止该请求，无法判断、超时或预算不足时恢复人工确认。

- 仅覆盖电脑端直接 `/work` 交办及项目会话中的直接追问。只审查用户本轮短文本中唯一的公开 HTTPS 地址。含附件、查询参数、疑似凭据、多条链接、搜索、模型补出的地址或微信共享会话不自动批准。
- 审批进程会收到本轮文本（最多 512 字符）和地址，无工具、项目文件或聊天历史。请勿在请求中包含机密。通过后该地址会交给 DeepSeek 网页读取服务。
- 本次 CLI 每次开启最多审核 3 次，每轮最多 1 次，单次审核等待上限 15 秒。审核调用和报告的 Token 计入任务用量，可用 `/status` 核对。用完后恢复人工审批，再次开启需重新确认。关闭不会撤回已发出的请求或撤销既有手动授权。

### PDF、Word 和 Excel

首次部署在安装目录执行以下两步。构建需要联网下载依赖，文档处理时容器断网。将第二行的路径替换为本机已有的 Skill 来源目录，其中应有 `pdf`、`docx` 和 `xlsx` 三个子目录及各自的 `SKILL.md`、`LICENSE.txt` 和 `scripts/`。Excel 包需包含 `scripts/recalc.py` 及配套的 `office/`。

```bash
./office/build.sh
.venv/bin/python office/prepare.py ~/.codex/skills
```

构建脚本将本地镜像 ID 写入 `office/.image-id`。可在 `.env` 中通过 `OUTPOST_OFFICE_IMAGE_ID` 指向已验证的同构镜像。适配器在 `office/.skills/` 生成中文入口，保留上游说明、许可证和脚本，已有目录不会被覆盖。本地包和镜像 ID 不随 Git 分发。重启 Outpost 后用 `/skills` 查看，首次使用须确认导入。若同名 Skill 已安装，先核对来源，原版本不会被静默替换。

想仅开启办公审批，可以在电脑端输入 `/permissions office`，核对办公包和镜像后输入 `y`。该选择会保留，首次导入 Skill 和读取指定文件仍需确认。例如输入 `$xlsx 把 @"样例 数据.xlsx" 的 B2 改为 7，另存为核对版.xlsx`，确认后可直接执行，用 `/artifacts` 查看交付包。

办公智能审批仅限显式调用已确认版本的 `$pdf`、`$docx`、`$xlsx`，只在断网沙箱中执行固定入口。执行权在本次任务运行结束时收回，新建文档最长 6 小时，带文件的任务沿用原有的 30 分钟材料授权，不自动续期。文件发生变化后需重新发起任务。用 `/authorize revoke` 撤销当前任务授权，或用 `/permissions interactive` 关闭智能审批。切换模式不会终止已启动的容器，后续调用和归档会重新检查授权。

默认交互审批仍按以下顺序操作。

1. 输入 `$xlsx 将本月表格 B2 改为 7，保留 B3 的公式并核对结果应为 14，输出核对版.xlsx`，确认导入。
2. 输入 `/authorize office "本月 表格.xlsx"`，核对将交给当前任务的文件和模型可见范围后确认。相对路径按启动目录解析，多个文件逐项列出。新建文件无需输入材料，直接用 `/authorize office`。
3. 输入「继续执行刚才的任务」。用 `/artifacts` 查看脚本交付包，用 `/export 编号` 导出 ZIP。原件保持不变。

| 调用 | 常用操作 |
| --- | --- |
| `$pdf` | 生成中文 PDF、提取文本和表格、扫描件 OCR、按页合并、拆分和旋转 |
| `$docx` | 新建报告、填充模板、替换同一格式片段内的文字、追加表格并生成 PDF 预览 |
| `$xlsx` | 编辑单元格、公式重算与预期值核对、柱状图、CSV 和表格去重及分组汇总 |

每次调用固定一个 Skill 版本。Pi 通过已有的 `bash` 运行包内脚本。只读副本在 `/inputs`，中间文件在 `/work`，交付到 `/outputs` 的 PDF、DOCX、XLSX 归档为 ZIP。输入最多 32 个文件、合计 32 MiB，交付最多 256 个文件、合计 32 MiB。脚本输出和获准材料内容可能进入当前模型上下文。处理机密文件前请核对模型端点。使用普通 Office 文档，避免带宏、签名、嵌入对象或外部工作簿链接的文件。汇总模式只提取数据，交付前需核对关键数字和预览排版。

## 本地配置与数据

- **模型。** 官方连接直接在 `/model` 展示候选。中转站先显示常用项，展开「查看全部候选」可查询目录或手动添加。选过的模型会记住。已有 `models.json` 的安装会优先读取该文件里的模型配置，API Key 仍放在 `.env`。
- **人格与工作规则。** 首次配置可在安装目录运行 `cp -n persona.example.json persona.json`，再编辑 `persona.json` 调整聊天人格。已有任务沿用创建时的人格。在安装目录放 `AGENTS.md` 可设置全局工作规则，信任项目目录后，工作回合自动加载该目录直属的 `AGENTS.md`，规则更新在下一轮生效。可用 `/permissions` 管理目录信任。
- **Skill。** 用 `/skills` 查看可调用项，输入 `$` 选择。要安装公开 GitHub 仓库里的某个 Skill，可在对话中使用 `$skill-installer` 并确认提案。共享安装目录默认是 `~/.personal-ai/skills`，可设置 `PERSONAL_AI_SKILL_INSTALL_ROOT`。
- **Inbox 和产物。** 把文件放进安装目录的 `inbox/`，Outpost 会按日期整理并等待交办。用 `/inbox` 找原件和处理结果。产物保存在 `~/personal-ai-data/outputs/` 下的 `projects/` 或 `tasks/`。续写默认更新原文件，说「另写一份」才另存。定时跟进需要本地服务保持运行。

## 许可证

[MIT](LICENSE)
