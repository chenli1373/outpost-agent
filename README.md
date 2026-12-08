# Personal AI

Personal AI 是面向单人使用的本地助手，提供命令行对话、后台任务和可安装的 Skill。服务与任务状态保存在本机，配置模型后会把获准的上下文发送给所选端点。模块职责和演进方向见[架构说明](docs/architecture.md)。

全新状态库只登记产品维护的 `skill-installer` 和 `find-skills`，不自动加入用户的周报、技术研究或 repo-deep-dive Skill。配置模型后可直接使用普通 Runtime 对话；个人 Skill 按下文统一安装后可显式调用；正式质量验收可选。产品内置已支持 `$skill-installer`、`$find-skills` 显式调用；自然语言安装授权仍在完善，入口可用不代表全部真实验收已通过。

旧状态库继续读取已保存的个人 Skill 和任务版本。本文中的 V1–V3 收件箱、周报及修订命令用于已有相应个人工作流的环境；空白新库不会暗中加载这些流程。

## 安装与启动

在 Linux 上安装 Python 3.11 或更高版本、`uv` 和 npm。npm 锁文件包含 Pi 适配器使用的项目内 Node 24 运行时。

```sh
uv sync --locked
npm ci
export PYTHONPATH="$PWD/src"
mkdir -p inbox
uv run --locked python -m personal_ai serve --inbox inbox
```

服务以观察模式启动，此时未配置模型。在另一终端同样设置 `PYTHONPATH`，再执行以下命令：

```sh
uv run --locked python -m personal_ai installed-skills
uv run --locked python -m personal_ai skill-identities
```

配置模型后，可用 `runtime-chat` 开始对话。自动处理收件箱需要另行授权，普通对话无需启用自动接单。

### 开发环境与日常环境

| 用途 | 代码目录 | 状态与端口示例 |
| --- | --- | --- |
| 开发调试 | 开发仓库，跟随开发分支 | 仓库内的 `.personal-ai/`，端口 `8765` |
| 日常使用 | 单独的安装目录，固定到已验收的发布标签 | `~/personal-ai-data/state/`，端口 `8876` |

两个环境分别设置 `.env` 和收件箱。服务和 CLI 都要使用各自匹配的 `--state`、`--port`，并将它们放在子命令前。日常服务的启动和聊天命令示例如下。请先在日常安装目录下载依赖、配置 `.env` 并建立 `inbox`。

```sh
# 终端一，启动日常服务
PYTHONPATH=src uv run --locked --env-file .env python -m personal_ai \
  --state "$HOME/personal-ai-data/state" --port 8876 serve --inbox inbox

# 终端二，在同一日常安装目录发起对话
PYTHONPATH=src uv run --locked python -m personal_ai \
  --state "$HOME/personal-ai-data/state" --port 8876 runtime-chat
```

测试状态升级时，先备份日常状态，再用独立的副本验证。CLI 导出默认写入 `~/personal-ai-data/outputs/`，开发调试时可用 `--destination` 将测试产物导出到单独目录。

已有个人工作流的旧环境可继续使用 `scan`、`inbox`、`list` 和 `show ID`。

材料包是 UTF-8 编码的 `.md` 文件，包含问题和带固定标签或准确位置的原文摘录。请先写好材料，再用同一文件系统内的重命名将它移入收件箱。扫描器会忽略符号链接，已有文件的变更不会覆盖原快照。修改后的材料应生成新的快照和工单。

工单 `show ID` 的 `context_by_attempt[].stages` 为新执行阶段记录 `prompt_sha256`，用于核对准备发送的完整提示词。摘要在派发前保存，是否实际调用须结合 `usage.calls` 判断；旧记录不补造摘要，也不额外保存提示词正文。批准格式修复后会形成新摘要，历史值保留。

## 启用自动起草

首次配置时，把 `.env.example` 复制为 `.env`，填入要使用的 API Key。DeepSeek 从 `.env` 的 `DEEPSEEK_BASE_URL` 和 `DEEPSEEK_MODEL` 读取连接地址及模型，模板已填好这两项。

```sh
PYTHONPATH=src uv run --locked --env-file .env python -m personal_ai serve --inbox inbox
```

如果已有任务用 `--provider deepseek --model deepseek-flash --key-env DEEPSEEK_API_KEY` 启动，续接时仍用原参数，以匹配任务记录中的模型身份。

缺少 `.personal-ai/pi/settings.json` 时，运行器会创建它。已有文件请保持 `retry.provider.maxRetries` 为 `0`、`cacheWarming` 为 `"off"`、`transport` 为 `"sse"`。配置不兼容时，运行器会在发出模型请求前停止，并保留现有文件。

```sh
uv run --locked python -m personal_ai enable --trusted-public-or-synthetic --daily-model-limit 20
uv run --locked python -m personal_ai queue 1
uv run --locked python -m personal_ai show 1
uv run --locked python -m personal_ai accept 1 --reason '已核对原文引用'
```

`enable` 授权已配置的模型处理该收件箱的新文件，已观察到的工单需手动排队。`pause`（也可用 `observe`）保留授权、继续扫描，正在执行的任务可继续。重新执行 `enable` 会恢复接单，已退回的积压工单仍需单独处理。`revoke` 撤销模型授权并阻止该收件箱发起新调用。用 `cancel ID` 停止指定工单，用 `return ID --reason ...` 退回不合格草稿，可加 `--edited PATH` 保留你的修订。服务中断后，先检查工单，再用 `queue ID` 显式重试原快照。

工单在初审或复审超时后，`queue ID` 会在模型、授权和审查请求核对通过后，从保存的草稿或修订稿继续。旧工单缺少检查点时，`queue ID` 会重新执行完整流程。

`attention` 列出缺材料、缺授权和待审查的事项，普通待验收草稿可在 `list` 查看。更正材料时，先暂停对应收件箱并扫描更正后的文件，再用 `replace OLD_ID NEW_ID` 指定同一授权收件箱中尚未开始的新工单。命令保留旧草稿和来源快照，将旧工单标为已替换，并为新工单排队。替换前需取消正在运行的旧工单。只编辑文件不会替换已有结果。

已完成的工单可导出到持久化的本地目录。SQLite 保留权威记录，导出目录不复制完整的输入快照。

```sh
uv run --locked python -m personal_ai --source weekly export 1
```

命令按格式输出草稿（`draft.md` 或 `draft.html`）及已有的对应修订稿，并保存 `ticket-1/review.json` 和 `ticket-1/manifest.json`。清单记录输出格式、是否自动排队以及审查阶段和结论，最近一次审查的详细意见在 `review.json`。建议将状态、输入、产物、备份和日志存放在仓库外的私有目录，仅用 `/tmp` 存放可丢弃的中间文件。

请仅对自己控制的收件箱启用自动起草，并放入已审阅且允许所选模型处理的公开或合成材料。不要连接不可信的数据源。该流程关闭工具和项目资源发现，本地 Pi 进程没有操作系统级沙箱。HTTP API 仅监听回环地址，SQLite 和 API 令牌保存在私有状态目录。更改默认值后，服务和 CLI 须使用相同的全局 `--state` 与 `--port`。

## 项目周报

启动 `serve` 时添加 `--weekly-inbox PATH`，指定一个已有且独立于技术研读收件箱的目录。两个收件箱都不能与服务状态目录互相包含。启用前，用 `--source weekly inbox` 和 `--source weekly scan` 检查。只放入已审阅并明确允许所配置模型处理的 UTF-8 Markdown 记录。技术研读授权不适用于周报。

```sh
uv run --locked python -m personal_ai --source weekly inbox
uv run --locked python -m personal_ai --source weekly enable --reviewed-and-authorized
```

周报收件箱会递归扫描，可以使用已有的项目记录目录。服务以只读方式为 Markdown 文件建立快照。非 Markdown、无效或过大的文件会被跳过，可用 `inbox` 查看。

两类来源共享每日自动调用额度，按服务的本地日期重置。首次 `enable` 时可用 `--daily-model-limit` 设置额度，启用其他来源时省略此参数可保留原值。首次手动接单的工单不计入自动任务预算。自动接单的工单在失败、退回或预算暂停后手动重新排队，仍累计原工单的派发次数，并受每日共享额度约束。周报是包含进展、风险和下一步的本地草稿，审查阶段独立核对原文依据，并标出无依据的日期或负责人。两类来源共享工单编号。`skills`、`wiki`、`share-memory`、`pause` 和 `revoke` 使用全局 `--source` 选项选择来源。


#### 模型派发预算与续跑

自动出稿初始最多派发 4 次。正式候选先用一份已验收的历史材料预检，通过后才运行冻结的盲评案例。预检、正式盲评两组和低风险修订按各自预算计数，同时扣减服务的每日共享额度。`show` 和 `evaluation` 显示派发数、已报告 Token 和缺报情况。

项目候选在派发和续跑前复核预检工单仍是该项目内的有效观察。观察被删除或过期时，评测停止，`attention` 提示证据变化。

额度触顶时查看 `attention`。单项额度用完后，显式追加次数。例如在项目环境里用以下任一命令恢复对应流程。

```sh
uv run --locked python -m personal_ai queue 42 --extra-calls 2
uv run --locked python -m personal_ai --source weekly retry-evaluation 9 --extra-calls 2
uv run --locked python -m personal_ai --source weekly resume-skill-revision 5 --extra-calls 2
```

仅每日共享额度触顶时，等服务所在时区跨日，或用对应来源的 `enable` 命令和原授权选项提高 `--daily-model-limit`，然后去掉 `--extra-calls` 运行续跑命令。服务复核当前授权和冻结材料，保留已派发计数并使用有效检查点。

服务按配置的 Pi 模型额度预留输出空间，在派发前保守估算完整请求的大小。可省略非必要的 Wiki 和记忆条目，原始依据不得被静默截断。核心请求过大时，`show ID` 会显示需要缩减输入的阶段。审查阶段超限前已保存的草稿仍可查看，但不会标为待验收。盲评两组使用相同的裁剪后上下文，任一组超限均无法批准 Skill。

### 周报 Skill 自动修订

在服务中配置并授权周报来源后，可为单个项目开启自动发布。用一个已接受的周报工单提供覆盖改动的原始材料，并明确说明哪些要求要长期沿用。

```bash
PYTHONPATH=src uv run --locked python -m personal_ai --source weekly skill-auto-revision-policy --project-key 项目甲 --enabled
PYTHONPATH=src uv run --locked python -m personal_ai --source weekly revise-skill --project-key 项目甲 --ticket 13 '今后周报的摘要优先列已完成的工作结果。'
PYTHONPATH=src uv run --locked python -m personal_ai --source weekly attention
```

候选经过全文一致性审查后，在每个适用条件下生成样稿。程序检查格式，独立审查核对原始材料、反馈与候选规则。全部通过后，新任务加载发布版本。`attention` 显示规则差异、样稿和修订编号。 审查结论已保存而流程中断时，恢复后直接处理原结论，避免重复审查同一份样稿；样稿重新生成后必须重新审查，修复轮次与已用额度继续累计。

重复提交完全相同的长期反馈，且材料、父 Skill 和模型配置未变化时，会返回原修订并保留候选、样稿与用量。等待预算或澄清的修订继续保持等待；需要续跑时使用 `resume-skill-revision`，需要改变要求时提交新的明确反馈。 已失败的修订继续保留失败状态和修复轮次，重复提交不会重新开始；`no_change` 的相同反馈也不会重新派发。失败或 `no_change` 修订的反馈、验证材料、父 Skill 或模型配置确实变化时，可以创建新修订，原记录仍保留。

历史 `no_change / covered_by_baseline` 未保存独立覆盖证据时，可显式执行 `--source weekly recheck-skill-revision ID` 补核查。仍沿用原编号、材料、模型、累计用量和三轮修复上限，原结论归档；不适用于失败、已核查或轮次耗尽的记录，不会追加额度。核查发现冲突后由经验 Agent 按原反馈修复，继续原审查与发布流程。普通重复提交不会触发此操作。用 `export-skill-revision` 查看覆盖引用和归档历史。

暂时超时或授权撤回时，可在条件恢复后执行 `--source weekly resume-skill-revision ID`。材料不足时，用同一项目和长期要求重新提交，并指定覆盖该改动的工单。遇到含糊冲突时，用 `revise-skill` 补充明确的适用条件。`--source weekly rollback-skill-revision ID` 将后续任务切回上一版。`--no-enabled` 关闭该项目的自动发布授权。 续跑、回滚或确认修订遇到响应中断时，用 `--source weekly skill-revision ID` 查看原修订状态、已用修复轮次、通过验证的样稿数、累计追加额度和项目当前生效的版本。

### 本地输出位置

Personal AI 默认将导出文件写入 `~/personal-ai-data/outputs/`。周报导出使用 `--source weekly`，目录按本地导出日期组织。导出命令均可用 `--destination` 指定其他交付目录。

| 内容 | 目录 |
| --- | --- |
| 周报正式导出 | `~/personal-ai-data/outputs/weekly/<年份>/<日期>/` |
| 技术研读导出 | `~/personal-ai-data/outputs/research/<年份>/<日期>/` |
| 盲评材料 | `~/personal-ai-data/outputs/evaluations/` |
| 周报 Skill 自动修订样稿 | `~/personal-ai-data/outputs/evaluations/weekly-auto-revision/`（验收导出） |
| 周报 RSI 正式盲评材料 | `~/personal-ai-data/outputs/evaluations/weekly-rsi-<日期>/formal-<运行编号>/` |
| Skill 修订候选、样稿与诊断 | `~/personal-ai-data/outputs/skill-revisions/` |
| Runtime 产物 | `~/personal-ai-data/outputs/runtime/` |

已授权 Skill 脚本的工作目录含 `deliverables/` 交付区。脚本正常完成后，系统将其中的文件冻结为 ZIP 产物（保留子目录、二进制和内容摘要）；中间文件放在交付区之外。通过 `/artifacts` 查看清单，或用 `runtime-export TASK_ID ARTIFACT_ID`、`/export ARTIFACT_ID` 导出到上述 Runtime 目录，解压后打开 HTML 等文件。每次快照最多256文件、32 MiB原始字节；越限、链接或读取失败不会交付部分包。工作文件后续修改不改变已冻结产物，重复导出不覆盖原件。ZIP冻结不是业务质量验收或RSI通过标记。

周报 RSI 正式盲评成功后，可从对应导出目录内的 `evaluation-<ID>-readable/README.md` 打开盲评材料。

## 个性化与对照评测

接受或退回草稿后，仅当所选模型获准处理该工单的反馈及修改时，才运行 `learn ID --allow-feedback-sharing`。用 `memories` 查看候选、`confirm-memory ID` 确认、`disable-memory ID` 撤销。`remember` 记录用户的明确指示，`correct-memory` 更新既有记录并保留历史。项目记忆以收件箱路径确定范围。确认的记忆默认保存在本地。用 `share-memory on` 授权当前收件箱和模型共享记忆，用 `share-memory off` 撤回。

从已验收工单提炼经验时，还可以仅用公开材料快照编写 Wiki 条目。用 `wiki QUERY` 搜索，存在冲突的修订仍可查看，但不会送入新任务。页面记录工单编号和快照摘要，可通过 `show ID` 找到源材料。Wiki 文件保存在私有状态目录。

Run `evaluate --cases CASES.json --candidate SKILL.md --allow-public-evaluation` to compare a manual revision against the baseline without sharing personal memory or affecting the active Skill. First authorize the current inbox and model with `enable`. `CASES.json` contains objects with `name` and `packet` fields. Use previously unseen public or synthetic packets, kept outside the inbox, and do not use their reference answers to author the candidate. Inspect completed A/B artifacts with `evaluation ID`; submit both scores for each case with `score-evaluation ID CASE_NUMBER SCORES.json`. Version labels are revealed after all cases are scored. The evaluation output includes the frozen scoring rubric.

预算暂停时可先运行 `attention`，查看暂停阶段、累计派发和 Token 报告情况，以及每日共享额度。单项额度耗尽时按待办提示使用 `--extra-calls N`；每日额度耗尽时恢复每日额度后续跑。查询待办本身不调用模型，也不清零已经使用的额度。

评测用量汇总与盲评身份分开：人工评分前即可查看 `usage.phases` 中预检和正式盲评的派发次数、已报告 Token、未报告及部分报告次数，以及 `usage.case_usage` 中每个案例 A/B 的用量。`formal_started_runs` 统计该评测及其续跑链上发生过正式派发的运行记录数，续跑不会清零累计用量。

`--source weekly diagnose-skill-revision ID` 只读查看故障类别、阶段、自修剩余轮次、授权与预算。该命令不调用模型或恢复任务；明确区分Skill阶段问题与容量、供应商等外部条件，并显示当前第二层交接入口的缺口。候选和样稿正文用下面的导出命令核对。

`--source weekly export-skill-revision ID` 只读导出已保存的修订检查点。目录内包含中文 `README.md`、已有的 `candidate.md`、候选差异、按编号保存的 `sample-N.md` 和审查记录，以及结构化 `revision.json`。被后续反馈或验证输入替换的历史代次，也会按固定编号导出候选、样稿和审查文件；历史通过结论不代表当前候选已通过。已完成模型调用的缓存不会导出。失败或等待中的修订也能导出；未生成的内容标为未记录，不触发模型、续跑或发布。样稿可能包含业务事实，按原材料的共享范围使用。默认目录已存在时拒绝覆盖，可用 `--destination DIR` 另存；默认状态和列表查询仍不返回这些正文。

当修订显示 `validation_rules_changed` 时，表示检查点的审查规则与当前程序不一致。旧的通过记录不会直接用于发布。核对变化后用 `--source weekly resume-skill-revision ID` 在原修订中重新验证；候选、旧验证快照、累计调用和修复轮次保留。重新验证沿用原派发上限，额度不足时按待办提示显式追加；三轮耗尽的 `failed` 修订不会因此重新开放。

`export-evaluation ID` 同时导出中文 `evaluation-report.md` 和结构化 `evaluation-report.json`。预检失败、预算暂停或评分后需要更新报告时，使用 `export-evaluation-report ID`；默认输出到 `~/personal-ai-data/outputs/evaluations/evaluation-ID-readable/`，也支持 `--destination DIR`。该命令只刷新两份报告，不改稿件和手工评分文件。报告保留未记录字段，评分未完成时不生成优劣结论；评分完整后展示专业错误、实质返工和偏好修改差异，并引用既有发布门禁。通过门禁仍需按原流程审批，不等于已经发布。

如果 CLI 显示盲评材料已导出、对照报告导出失败，可以在提示的目录继续填写评分。排除写入故障后，复制 CLI 给出的命令补导出报告。

如果 `retry-evaluation` 提示续跑结果未确认，先运行提示中的 `evaluation ID`。原评测如有 `continued_by`，该值是已创建的续跑评测编号。


### 四类记忆与中文召回

记忆写入和候选确认会阻止可识别的密钥、口令、Bearer、Cookie 和私钥。拒绝信息不回显正文；这不能替代对其他敏感材料的来源授权和人工判断。

`remember` 和 `correct-memory` 的 `--kind` 支持 `user`（用户偏好）、`feedback`（明确反馈）、`project`（项目事实）、`reference`（资料位置），默认 `user`。为兼容旧客户端，`preference`、`project_fact`、`temporary_constraint` 仍可输入，新记录分别保存为 `user`、`project`、`project`；临时约束仍须提供带时区的 `--expires-at`。历史记录不批量重写，`memories` 的 `category` 字段显示其对应新类别，原始 `kind` 保留用于追溯。

中文记忆和 Wiki 使用 Unicode 规范化及相邻双字匹配，支持连续中文句子和全角技术标识；这不是语义向量检索，也不能保证没有共同词项的同义表达命中。召回仍受已确认状态、有效期、项目范围和模型共享授权约束。经验 Agent 生成的是候选，分类或检索分数不会自动确认记忆。工单上下文现在优先选择作用域内已确认的 `user`/`feedback`，不要求它们与任务文字重合；`project`/`reference` 按词项命中排序。两路沿用现有合计最多 5 条的上限，超出时可能暂不注入；预算不足时先移除 Wiki 和检索知识，再移除占用最大的偏好。保留项的来源 ID 与上下文摘要同步更新。此处是工单/评测上下文实现，不能据此推断交互式 Runtime 的完整记忆生命周期已经完成。

`memories` 支持 `--query`、`--kind`、`--status`、`--scope`，例如：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai memories --query '周报 摘要' --kind feedback --scope global
```

管理查询保留过期、停用和候选历史；逻辑删除的记录从默认检索隐藏，可用 `--status deleted` 单独查看；状态统计包含逻辑删除数量。只有无效检索词的非空查询返回空列表。记忆支持三种不同操作：`disable-memory ID` 停用并保留记录，`delete-memory ID` 逻辑删除并保留可审计元数据，`purge-memory ID --confirm "DELETE MEMORY ID"` 物理删除正文；物理删除会保留不含正文的哈希审计，存在 Skill 依赖或替代历史时拒绝执行。物理删除不改写工单、Wiki、评测、原始会话或既有备份；备份中可能仍有旧副本，已发送给模型的数据也不能收回。删除编号不会分配给新记忆，避免旧任务快照引用到不同内容。`kind` 按规范类别筛选，兼容旧类别别名；结果保留原始 `kind`，附带 `category`、`source` 和 `match_terms`。`GET /memories` 对应参数为 `q`、`kind`、`status`、`scope`，`status` 汇总所选作用域的全部管理记录，不随关键词或状态筛选改变。该入口是用户鉴权后的管理查询，不授予模型跨项目读取权限，也不把已过期记录重新用于召回。交互 CLI 支持 `/memory [关键词] [--kind user|feedback|project|reference] [--status candidate|confirmed|disabled|deleted] [--scope global或路径]`，并显示逻辑删除状态。默认查询当前任务冻结的项目范围；空白会话使用当前收件箱和启动时的 `--project-key`。`--scope` 显式选择全局或路径范围。结果显示命中数、范围内状态数量、来源、有效期、替代记录和命中词；过期记录明确标注。打开任务时还显示该任务冻结的记忆编号，查询到的记录不代表已注入任务。查询只读取本地管理数据，不调用模型、不确认候选、不改变共享设置。任务查询还显示当前冻结编号的可用性、过滤原因和 Runtime 已记录的上下文字符；记忆专属 Token 目前标为未知，因为供应商用量没有按提示片段可验证拆分。

### Token 用量细分

Runtime 用量中的 `token_breakdown` 分别展示 `input`、`output`、`cache_read` 和 `cache_write` 的已报告小计和 `known`/`partial`/`unknown` 状态；状态栏有可用数字时显示「Pi Token细分」。这些数值来自锁定版本 Pi 的标准化 `Usage`，不由总量反推，不重复把缓存 Token 加到供应商报告的总量上。Pi 内部对未上报的某些供应商字段可能使用零值，因此这里的 `known` 表示收到了各助手消息的 Pi 标准化字段，不表示核验了供应商原始账单。

一次 Pi 提示中的多次助手回复累计到同一外层调用；部分消息缺少字段时只展示已报告小计并标为 `partial`。旧记录不回填或猜测缺失细分；失败及输出超限时保留已收到的用量。工作流、评测调用也持久化细分，有可用记录时在用量查询中返回。此改动没有改变派发硬上限，也未把外层 Runtime 回合冒充内部实际 HTTP 请求次数。费用估算及实际请求级预算仍需后续实现。

### 只读历史会话查询

```bash
PYTHONPATH=src uv run --locked python -m personal_ai --source research runtime-search 'Python 架构' --project-key '项目甲' --limit 20
```

`runtime-search` 只查当前来源和指定项目的交互式执行会话。结果包含任务、会话、消息编号、角色、时间、任务标题和命中词，不返回完整对话或工具正文，不调用模型、不创建记忆或 Skill。空查询返回最近记录，非空查询按命中词数量排序；新记录不会挤掉更早的匹配结果。含可识别凭据的消息或标题被排除，不能据此认为任意个人信息或公司机密均已识别。

对应 API 为 `GET /runtime/sessions/search?project_key=...&q=...&limit=20`，来源沿用 `source` 参数，必须通过本地鉴权。另有 `runtime-index` 和 `GET /runtime/sessions/index`，按任务实时聚合为安全元数据索引视图，只返回任务状态、会话编号、标题、时间、角色计数和命中词，不返回正文；含可识别凭据的任务整项排除；索引现在持久化安全元数据和词项哈希；原始会话仍是事实源，消息或任务标题变化会使索引失效并在下次查询时重建。`runtime-index --status --project-key 项目甲` 或对应的 `GET /runtime/sessions/index/status` 只读显示 `pending`、`ready`、`excluded`、`stale` 数量，不触发建立或重建。索引不保存正文，也不提供模型语义摘要、版本切换或保留期限策略。历史检索和索引均不授予工具权限、不创建记忆或 Skill，也不绕过来源共享授权向模型发送历史信息。

## Runtime 和自动 Skill 盲评的本地 MCP

在 `serve` 命令上加 `--mcp-replay-config PATH`，向服务登记本地 stdio Server。配置文件是 JSON 数组，每条包含 `name`、绝对路径 `command`、`args`、`version`、工具的 `read` 或 `analyze` 分类 `tools`、程序及依赖的绝对路径数组 `mounts`。Linux 主机需要可用的 `/usr/bin/bwrap`。登记时选择可信的程序并仅挂载它运行所需的文件。服务端通过只读 `/workspace` 提供案例的 `read_files`。

交互式任务可先用 `runtime-submit --start-paused` 创建，再用 `runtime-authorize --capability mcp:notes:search --expires-at …` 授权并恢复。需要给 MCP 读取文件时，同时授予 `document.read`，并通过 `--read-file` 列出 Runtime 工作目录里的文件。每个模型轮次开始时复制授权文件，MCP 通过只读 `/workspace` 读取副本。调用与 Server 关闭事件写入任务记录。

留出案例用 `mcp_tools` 声明需要的能力，例如 `"mcp_tools": ["mcp:notes:search"]`。能力必须在所选历史 Runtime 回归案例中有成功调用记录。Server 的工具清单须能在空工作目录中发现。两组会分别以冻结的身份和工具清单开启连接。

## Runtime 任务

服务配置模型后，可从 CLI 提交单次任务并查询结果：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai runtime-submit '解释一下什么是增量备份'
PYTHONPATH=src uv run --locked python -m personal_ai runtime-submit '生成 weekly 项目摘要' --project-key weekly --background
PYTHONPATH=src uv run --locked python -m personal_ai runtime-submit '生成周报' \
  --skill-scope weekly --skill-version project-weekly-v1
PYTHONPATH=src uv run --locked python -m personal_ai runtime-show 1
PYTHONPATH=src uv run --locked python -m personal_ai runtime-followup 1 '用一个例子解释刚才的答案'
PYTHONPATH=src uv run --locked python -m personal_ai runtime-chat 1
# 查看紧凑状态栏（不请求供应商）
PYTHONPATH=src uv run --locked python -m personal_ai runtime-status 1
PYTHONPATH=src uv run --locked python -m personal_ai runtime-retry 1
```

`runtime-submit` 立即返回任务编号；`--background` 将任务标记为后台，使用同一 Runtime。可用 `runtime-pause`、`runtime-resume`、`runtime-cancel` 控制任务，用 `runtime-recover` 接管服务异常退出前保留的运行中任务，或用 `runtime-retry` 对可重试终态建立新的 Attempt。重跑会重新检查工具授权，不复制旧模型输出；副作用结果不明确的任务会进入 `awaiting_user`，用 `runtime-resolve ID succeeded|failed|cancelled` 记录用户决定，只有确认成功才从原会话继续，绝不自动重放原工具。周报工单及其审查继续使用原有工作流。Runtime 提交的文本和回复保存在本地状态库。

脚本或多终端操作可从 `runtime-show TASK_ID` 读取 `attempts` 最后一项的 `id`，再执行 `runtime-retry TASK_ID --expected-attempt-id ATTEMPT_ID`。如果该轮次已被更新，命令会返回 `409`，请重新查看任务状态。

由当前服务管理的普通 Runtime 后台任务会在正常停服时取消，包括暂停中的任务。服务异常退出后，不指定 `--source` 的 `attention` 会列出仍处于运行或暂停状态、等待接管的后台任务。用 `runtime-diagnose ID` 查看状态，用 `runtime-recover ID` 接管。原来处于暂停状态的任务接管后仍保持暂停，执行 `runtime-resume ID` 后才继续。查询待办和诊断均为只读。

`serve` 配置模型后，Runtime 注册 Pi 的 `read`、`bash`、`edit` 和 `write`，新任务从 `declared` 开始。用 `runtime-authorize ID --capability NAME --expires-at TIMESTAMP` 授权，用 `runtime-revoke ID` 撤权。`--capability` 可重复指定，截止时间须在未来且带时区。对应能力是 `document.read`、`shell.command`、`artifact.edit` 和 `artifact.write`。

原授权到期后，可显式执行 `runtime-authorize ID --renew --capability NAME --expires-at TIMESTAMP`，能力集合必须与原授权一致（多项时重复 `--capability`），范围参数省略时保留原值。续期只能延长至当前时间后 30 分钟，不能修改读写范围、恢复已撤销授权或补全缺少截止时间的旧授权。已完成、已中断或受阻的交互任务可先续期，再显式追问或重试；续期本身不执行任务、不重置预算。普通追问、恢复和重试均不自动续期。 在交互聊天中可输入 `/authorize renew`，核对原能力、文件范围和新截止时间后确认。响应丢失时先用 `/permissions` 核对，不自动重发。 用 `/authorize revoke` 可在聊天中确认撤销原任务授权，包括已完成或已过期的任务；撤权不重跑任务，撤销后不能用续期恢复。

`runtime-authorize --read-file` 只限定允许读取的文件，不扩展允许读取的目录。工作目录之外的材料应在提交任务时通过 `--reference /绝对路径/材料` 声明；授权时会按执行策略预检路径，失败不写入授权、不派发模型。

需要在第一轮模型调用之前授权时，先用 `runtime-submit '任务说明' --background --start-paused` 创建任务，再对返回的编号执行 `runtime-authorize` 和 `runtime-resume`。任务暂停时释放模型并发名额。

声明工具依赖的 Skill 只有在已配置模型的受控 Runtime 中可用。任务仍须先显式授权对应 capability。Runtime 的工作目录是 `--state` 下的 `runtime-workspace/`。文件工具只访问其中的文件，`bash` 的初始白名单是 `pwd` 和 `printf`，普通交互任务默认不单设模型回合、工具执行和提议次数上限；后台任务默认最多 8 个模型回合、执行 8 次、提议 16 次。显式限额继续有效，重试和恢复沿用累计用量。可将本次明确授权给模型使用的文件副本放进工作目录。这里的门禁在工具执行前工作，运行进程仍依赖当前用户的操作系统权限。

已授权的 Skill 脚本会在模型请求发出前准备运行环境快照，保存在状态目录的 `script-environments/`。首次复制可能较慢，CLI 对话显示准备状态；可取消，后续任务在同一服务内复用已核验对象。旧任务重启后加载原快照，不跟随宿主解释器变化；新服务的新任务重新核对。原本不可读且不可执行的系统文件保留不可访问占位和源元数据，不申请 root 权限；只可执行但不可读取等无法保持能力的情况明确阻断。此处已接通原任务执行，脚本 RSI 的成对回放和发布尚未完成，不等于脚本自改已可上线。

授予 `document.read` 时可重复使用 `--read-file PATH`，把任务限制在指定的现有文件内。文件仍须通过服务的目录策略；省略该参数不会清除任务已保存的读取范围。此选项绑定的是路径，不是文件内容的快照。

授予 `artifact.edit` 或 `artifact.write` 时可重复使用 `--write-root DIR`，把任务限制在指定的现有目录内；覆盖已有文件需查看预览并逐次批准。

`runtime-submit --model-call-limit N` 可收紧本任务的 Runtime 模型回合上限，取请求值与服务上限的较小值；省略时沿用服务默认值。`0` 会在模型派发前停止。额度随任务冻结，追问、重试和重开服务不会因此清零或提高上限。这里的一个 Runtime 回合可以包含 Pi 内部多次供应商请求，不等于一次 HTTP 请求。

`runtime-submit --tool-call-limit N` 和 `--tool-proposal-limit N` 分别限制任务的工具执行和提议次数。两项都接受零，任务值只能收紧服务已有的限制。工具仍需单独授权。`runtime-status` 和 `runtime-chat` 分别展示两种额度。

`runtime-followup TASK_ID '问题'` 在已完成或已中断的交互会话中追加一条消息，可以在服务重启后使用。上下文预检停止的会话，仅当最后调用明确为 blocked/context_limit 且没有 unknown/dispatched 工具记录时也可继续。它沿用原对话、已冻结的 Skill 和剩余调用额度，保留之前的回复产物。运行中、等待确认、后台或额度耗尽的任务不能追问。换一个目标时请新建任务。

`runtime-chat` 打开空白对话，发出首条消息后创建任务。`runtime-chat TASK_ID` 可直接连接已有任务，在输入提示上方显示状态和本地用量。`runtime-chat --resume` 打开会话选择器，也可带会话名称或会话 ID 直接打开。`runtime-chat --continue` 直接打开当前项目最近的会话。恢复时加 `--fork-session` 会从最近一条已完成回复创建独立分支。用 `/help` 查看命令，`/new` 开新会话，`/resume SESSION_ID` 打开原对话，`/compact` 生成下一轮使用的交接摘要；`/context` 查看 Runtime 投影大小和最近 Pi 请求各部分的 JSON 字节数。`/checkpoints` 只读查看当前任务的压缩检查点编号、手动/自动触发、字符数、消息数、边界消息和时间，不显示压缩后的消息正文；API 另返回投影 SHA-256。打开暂停会话后，可用 `runtime-resume TASK_ID` 继续执行。`/exit` 或 `Ctrl+C` 离开客户端，服务端任务继续按原状态运行。

上下文压缩会保留全部用户消息的原文、角色和先后顺序，以及系统与确认消息，优先裁剪工具结果和助手过程内容。若这些必留内容已超出上限，任务停在 `context_limit`，需要拆分任务或缩小材料。自动与手动压缩都会在下一次派发前保存最新投影视图、消息边界及指纹，重启可从投影继续；原始对话仍完整保留。新发生的每次压缩还会在 SQLite 中保存独立版本，并通过审计事件关联检查点；旧库已覆盖的历史版本不补造。当前恢复使用最新投影，没有提供历史版本切换命令。当模型窗口已知、确定性压缩移除了早期历史且还有足够回合时，自动压缩可派发一次无工具语义摘要，请求计入该会话的模型回合额度。摘要不可用时沿用确定性投影。`/compact` 和 `/compact <重点>` 调用当前会话的模型生成摘要，消耗一个模型回合，并为下一次追问保留一个回合。`/compact --local` 在本地重建上下文投影，不调用模型。


用 `/skills` 查看 Skill 别名和生效版本，输入 `$weekly 写一份周报` 创建绑定该 Skill 的任务。同一可见会话里的多个任务各自保存 Skill 版本和授权。有项目绑定时，用 `runtime-chat --project-key 项目甲` 启动聊天。`/tasks` 查看后台任务，`/permissions` 查看当前任务授权，`/mcp` 查看已登记的本地 MCP，`/doctor` 查看本地诊断。

交互轮运行时按 `Ctrl+G` 回到空白对话，原任务继续在服务端运行。用 `/tasks <任务编号>` 打开任务结果或查看进度，用 `/trace` 查看工具调用详情。`/approve` 显示覆盖预览，可批准或拒绝。用 `/resolve` 核实执行结果不明的工具调用。当前客户端跟进的任务结束或需要处理时，输入区上方会显示对应的任务编号。

首次工具授权可在会话里输入 `/authorize read <文件>`、`/authorize edit <目录>`、`/authorize write <目录>` 或 `/authorize bash`，确认工具范围和截止时间后保存。授权最长 30 分钟，失败、取消、上下文或输出超限，以及其他受 Runtime 允许的终态任务，都可在确认后用 `/retry` 手动重跑；服务会重新检查授权和工具结果，不重放结果不明确的副作用。

用 `/revise <修改意见>` 修改当前产物。对已完成的项目周报，用 `/learn <长期要求>` 提交 Skill 修订。可填一份已验收周报的工单编号作为验证材料。

`/resume` 默认列出当前启动目录的最近交互会话。使用 `--project-key` 可指定项目，`/resume --worktrees` 查看同一 Git 仓库的工作树会话，`/resume --all` 查看所有项目，`/resume <会话 ID>` 直接打开。

用 `/fork` 从最近完成的回复创建分支，或用 `/fork <产物编号>` 从较早的回复分支。两个会话都可用 `/resume` 打开，分支使用独立预算并单独取得工具授权。

`/tasks` 按需要处理、进行中和已结束显示后台任务。待处理项会注明需要确认工具结果、审批文件覆盖或授权工具。输入 `/tasks <编号>` 打开对应任务。

Ubuntu 桌面会话中的服务会推送 Runtime 任务结果。X11 且存在 `DISPLAY` 时优先显示右下角紧凑卡片；其他桌面会话使用系统通知。通知显示状态及任务编号，可打开任务详情。例行后台任务可使用 `runtime-submit --background --no-completion-notification` 关闭完成提醒。

### 多模型配置

在 `.env` 按供应商填写平铺字段。服务根据已填的 API Key 注册连接。

| 连接别名 | API Key 字段 | 其余设置 |
| --- | --- | --- |
| `deepseek` | `DEEPSEEK_API_KEY` | 同时设置 `DEEPSEEK_BASE_URL`、`DEEPSEEK_MODEL`，默认使用 Chat Completions |
| `openai` | `OPENAI_API_KEY` | 可覆盖 `OPENAI_BASE_URL`、`OPENAI_MODEL`，默认使用 Responses |
| `anthropic` | `ANTHROPIC_API_KEY` | 可覆盖 `ANTHROPIC_BASE_URL`、`ANTHROPIC_MODEL`，默认使用 Messages |
| `kimi` | `KIMI_API_KEY` | 默认使用月之暗面中国站的 `kimi-k2.6`，可覆盖 `KIMI_BASE_URL`、`KIMI_MODEL` |
| `qwen` | `QWEN_API_KEY` | 默认使用阿里云百炼北京地域的 `qwen-plus`，可覆盖 `QWEN_BASE_URL`、`QWEN_MODEL` |
| `relay` | `RELAY_API_KEY` | 同时填写 `RELAY_BASE_URL`、`RELAY_MODEL`，默认使用 Responses |
| `relay-messages` | `RELAY_MESSAGES_API_KEY` | 同时填写 `RELAY_MESSAGES_BASE_URL`、`RELAY_MESSAGES_MODEL`，默认使用 Messages |

每组可配置同前缀的 `*_PROTOCOL`、`*_CONTEXT_WINDOW`、`*_MAX_OUTPUT_TOKENS` 和 `*_SUPPORTS_TOOLS`。协议值为 `openai-completions`、`openai-responses` 或 `anthropic-messages`。换用其他模型时，额度按实际端点填写。可用 `PERSONAL_AI_DEFAULT_MODEL` 选择已启用的别名，未填时按表格顺序取首个启用的连接。 已确认端点支持 Responses 的 `reasoning` 参数时，可设置 `*_RESPONSES_REASONING=true`，编号模型可用 `*_RESPONSES_REASONING_2` 单独设置。新生成的 Pi 配置默认使用 `off`，发送 `reasoning.effort=none`。该设置参与模型配置冻结。

Kimi 和 Qwen 默认使用 Chat Completions。百炼的 API Key 与地域绑定，使用专属域名或其他地域时，把控制台给出的兼容接口地址填入 `QWEN_BASE_URL`，地址保留到 `/compatible-mode/v1`。

```sh
PYTHONPATH=src uv run --locked --env-file .env python -m personal_ai serve --inbox inbox
```

服务为使用的端点在 `.personal-ai/configured-models/` 下生成 Pi 的 `models.json`，凭据写成 `$RELAY_API_KEY` 这样的变量引用。修改 `.env` 后重启服务。可通过 `runtime-chat --model relay` 或 `runtime-submit --model relay` 为新任务选择中转站，聊天中的 `/model` 可查看当前模型。

同一端点需要多个模型时，在 `.env` 追加 `RELAY_MODEL_2=第二个模型ID`、`RELAY_MODEL_3=第三个模型ID`，CLI 别名依次为 `relay-2`、`relay-3`；其他供应商同理，例如 `DEEPSEEK_MODEL_2` 对应 `deepseek-2`。它们共用本组的地址、协议和凭据，编号从2开始，可不连续。上下文、输出额度和工具支持默认继承本组。可通过 `RELAY_CONTEXT_WINDOW_2` 和 `RELAY_SUPPORTS_TOOLS_2` 覆盖上下文和工具支持。未引用直连配置的旧配置仍支持 `RELAY_MAX_OUTPUT_TOKENS_2`。不同模型的能力按实际端点填写，系统不会从模型ID猜测或自动发现；空的额外模型字段不会启用模型。`PERSONAL_AI_DEFAULT_MODEL=relay-2` 可选作新任务默认模型。修改后重启服务，不必手写 `models.json`。

已有的多模型目录仍可用 `serve --model-config PATH` 加载，同一端点中的多个模型可用 `/model <别名>` 切换。显式目录或原来的直连参数优先于从环境变量自动生成的目录，便于续接已有任务。

任务会冻结模型配置，包括实际发送给 Pi 的推理和兼容参数。配置变化后，旧任务会拒绝自动续跑，历史对话和产物仍可查看；恢复原配置后可继续。若升级前的记录未完整冻结这些能力参数，不能据此确认配置相同，请使用当前配置新开会话，不要修改旧任务记录来绕过检查。仅含基础模型参数的旧配置保留原指纹。

工具往返未通过的端点可在 `.env` 设置对应的 `*_SUPPORTS_TOOLS=false`。旧 JSON 目录使用 `"supports_tools": false`。CLI 将显示「仅聊天」，Runtime 会关闭该配置的 Pi 与 MCP 工具并拒绝文件引用。

周报 `revise-skill` 可用 `--task-id` 指定同一项目的已完成 Runtime 任务，并沿用其模型。项目可用 `skill-auto-revision-policy --candidate-model <别名> --review-model <别名>` 分别指定候选生成和独立审查模型。这两个参数共同设置角色模型，省略的角色沿用任务模型。样稿沿用任务模型。`--reset-models` 清除角色设置。提交反馈时会冻结配置，已有验证记录按冻结配置续跑。

### 项目 Skill

用项目键绑定某个已发布的 Skill 版本。系统内置版本也可绑定。

```bash
PYTHONPATH=src uv run --locked python -m personal_ai --source weekly bind-project-skill 项目甲 project-weekly-v1
PYTHONPATH=src uv run --locked python -m personal_ai --source weekly project-skill 项目甲
PYTHONPATH=src uv run --locked python -m personal_ai runtime-submit '整理本周进展' --project-key 项目甲 --skill-scope weekly
PYTHONPATH=src uv run --locked python -m personal_ai --source weekly unbind-project-skill 项目甲
```

同时指定 `--skill-scope` 和 `--skill-version` 时，任务选择该作用域当前有效版本，优先于项目绑定。只指定作用域时依次选择项目绑定、该作用域的全局生效版本和内置版本。只指定项目键时，一个有效配置的作用域可直接选定，多个作用域需要明确选择。无绑定的项目键仍可单独用于项目人格。选中的版本在提交时冻结，解除绑定只影响后续任务。版本依赖失效时，任务提交或派发会给出错误。

## 人格配置

启动本地服务后，在仓库目录执行：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai persona
PYTHONPATH=src uv run --locked python -m personal_ai propose-persona '技术问题先给结论，减少铺垫' > persona-proposal.json
```

提案需要已配置的模型，输出包含 `diff`（变更前后对比），不会自动生效。确认后可以应用、查看历史或切回旧版：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai set-persona persona-proposal.json
PYTHONPATH=src uv run --locked python -m personal_ai persona-versions
PYTHONPATH=src uv run --locked python -m personal_ai rollback-persona 1
```

也可以直接用包含 `profile` 和 `reason` 的 JSON 配置执行 `set-persona`。人格只调整表达方式，不改变周报格式、审查标准或权限；配置中不要填入私密信息，生效的人格会进入模型提示词。

人格版本可以按项目或任务绑定。任务作用域键使用 Runtime 任务编号，项目作用域键由 `runtime-submit --project-key` 传入：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai persona-bindings
PYTHONPATH=src uv run --locked python -m personal_ai bind-persona project weekly 2
PYTHONPATH=src uv run --locked python -m personal_ai bind-persona task 17 3
PYTHONPATH=src uv run --locked python -m personal_ai unbind-persona project weekly
```

Runtime 按 `global → project → task` 解析人格；绑定只引用已保存版本，不会改变权限、Skill 或审查规则。

## 技术研读 Skill 版本

起草 Skill 候选前，请选出至少两项有反馈的不同历史工单和至少两项模型未接触的留出案例。服务在提炼前冻结有序案例清单和评分标准，留出材料不会交给经验模型。以下两条命令使用相同的文件、工单和留出声明：

```sh
uv run --locked python -m personal_ai propose-skill 1 --change '说明需要修正的流程' \
  --allow-feedback-sharing --cases CASES.json --regression 1 2 --allow-public-evaluation --real-holdouts
uv run --locked python -m personal_ai evaluate-skill VERSION \
  --cases CASES.json --regression 1 2 --allow-public-evaluation --real-holdouts
```

确认留出案例来自实际任务且未参与提炼后，才使用 `--real-holdouts`。合成练习省略此选项，练习候选不可发布。精确匹配检查无法识别等义改写。省略 `--change` 时，至少要有两份不同材料的反馈支持同一修订。用 `skill VERSION` 查看 Markdown、差异和支持工单，使用前请核对是否包含私有信息。仅当已确认的偏好对 Skill 确有必要且已授权给该模型时，才使用 `--memory ID`。

每个案例并行运行两个版本，各自执行、审查并最多修订一次。案例逐个运行，评测期间不并行执行正式工单。盲评时分别为 `a` 和 `b` 填写 `edits` 字符串，说明具体修改或明确无需修改。

两条评测命令都会在排队后返回编号。请保持服务运行，提交评测的终端可以退出。用 `evaluations` 列出评测、`evaluation ID` 查看进度、`cancel-evaluation ID` 停止评测。同一时间只能有一个待执行或正在执行的评测，已排队的正式工单优先。服务重启会保留排队中的评测，中断的评测不会自动重跑。等待期间模型、授权或资格发生变化时，服务会解释未运行的原因。

每对完成的 A/B 稿件会在下一案例启动前保存。失败、取消或中断后可通过 `evaluation ID` 查看这些稿件。只有成功完成的评测可提交评分，部分结果不能揭盲或用于批准。失败、中断、未运行或取消的评测可用 `retry-evaluation ID` 手动重新提交。系统会重新检查当前授权、案例和 Skill 资格，并创建新的评测编号。

评测失败、中断或未运行时，`evaluation ID` 的 `diagnostic` 可显示原因码和最后派发的案例编号。失败的模型调用还会汇总案例编号、执行阶段和停止原因。服务关闭时可用 `doctor --evaluation ID` 查询同一诊断。 这类评测也会出现在 `attention`，只提供查看诊断和手动重新提交的入口，不会自动重跑。

评测完成后，可导出便于阅读的盲评材料包，原始材料包保留在原处。

```sh
uv run --locked python -m personal_ai export-evaluation 4 \
  --destination "$HOME/personal-ai-data/outputs/evaluations/2026-11-22"
```

命令生成 `evaluation-4-readable/README.md`、每案两份 Markdown 稿和一份 `scores.json`，以及包含原样 `score_template` 的 JSON 索引。填写每案的 `scores.json` 后，在项目根目录运行对应的提交命令。提交命令与导出使用相同的 `--state`、`--port` 和 `--source`。所有成绩提交前，材料包不含版本映射。重新导出同一评测时，请选择其他目标目录，原材料包及本地评分会保留。

## 本地诊断与离线恢复

```sh
uv run --locked --env-file .env python -m personal_ai doctor --ticket 1 --evaluation 1
# 备份前停止服务，两个目标目录均须为新目录。
uv run --locked python -m personal_ai backup ./personal-ai-backup
uv run --locked python -m personal_ai --state ./recovered-state restore ./personal-ai-backup
uv run --locked --env-file .env python -m personal_ai --state ./recovered-state doctor
```

历史会话索引是可重建的派生数据。服务停止后，如果需要只清理这部分索引，可使用显式确认的维护命令；它不会删除任务、消息、会话或检查点：

```sh
uv run --locked python -m personal_ai --state ./.personal-ai \
  clear-runtime-index --confirm DERIVED_INDEX --reason manual-maintenance
```

清理前可以预览匹配数量；时间筛选针对索引建立时间，严格早于指定边界，须显式带时区：

```sh
uv run --locked python -m personal_ai --state ./.personal-ai \
  clear-runtime-index --dry-run --before 2026-12-01T00:00:00+08:00
uv run --locked python -m personal_ai --state ./.personal-ai \
  clear-runtime-index --confirm DERIVED_INDEX --before 2026-12-01T00:00:00+08:00
```

预览仍要求服务停止，不删除索引、不生成清理审计。实际清理保存时间边界；不设置 `--before` 时沿用原有范围。没有自动清理或默认过期天数，后续检索可能重建已清理的索引。

也可以同时提供 `--observation-scope` 和 `--project-digest`，只清理一个项目范围。两项必须成对出现。每次清理会在 SQLite 中留下范围、数量、原因和时间记录，之后查询会按原始会话重新建立索引。

查看某个项目的清理审计记录：

```sh
uv run --locked python -m personal_ai --state ./.personal-ai \
  runtime-index --project-key 项目名 --maintenance
```

服务 API 对应为 `GET /runtime/sessions/index/maintenance?project_key=项目名`。该查询只返回审计元数据，不返回会话正文、索引摘要或工具结果。

`doctor` checks local state, SQLite, the service lock and the Pi installation/configuration without running a model or showing stored prompts, drafts or credentials. A held lock confirms only that a process holds the lock, not that HTTP or the model provider is healthy.

如果启动服务时漏载 `.env`，启动日志会提示 Runtime 未启用。可用 `PYTHONPATH=src uv run --locked python -m personal_ai runtime-doctor` 查询当前服务的 `confirmed.runtime_enabled`。使用非默认状态目录或端口时，在子命令前传入与服务一致的 `--state` 和 `--port`。

`doctor` 还会静态检查旧式 `state/pi/models.json` 或 `.env` 自动生成的 `state/configured-models/*/models.json` 中每个 provider 的协议、地址、模型列表和凭据引用。使用 `.env` 配置时，要像启动服务一样通过 `uv --env-file .env` 载入环境；`ready` 表示本地配置完整，`missing_credentials` 表示引用的环境变量未设置，并会列出变量名；`invalid` 表示地址、协议或模型列表存在问题。它不会发送探测请求，因此不能据此证明第三方端点已经验收或当前网络可用。

诊断工单时，`doctor` 分别显示最近保存的产物、最近在本地派发的模型阶段及停止原因。诊断评测时，仅报告最近派发的案例编号，盲评两组的阶段和版本身份继续保密。

`provider_authentication` 表示模型供应商返回了 HTTP `401`。先检查服务启动时传入的 `--key-env` 及其对应环境变量；使用项目 DeepSeek 配置时，检查私有 `.env` 中的 `DEEPSEEK_API_KEY`，更新后用新环境重启服务。失败的调用不会自动重试。复跑历史周报前，先用不含材料的短提示验证真实模型调用；预检失败时停止，不发送周报材料。`doctor` 的静态检查不能替代这一步。

如果诊断原因是 `provider_protocol`，表示供应商返回的协议状态与当前会话续接方式不匹配，例如 Responses 的 `function_call_output` 缺少原始 `call_id`，或 HTTP 请求错误地携带了只适用于 WebSocket 的 `previous_response_id`。这不是普通网络超时，系统不会自动重试，也不会交给 Harness 修复。交互式会话先用 `/new` 建立新会话；需要沿用原任务时，先核对模型端点和工具调用记录，再用 `/retry` 显式重试。原失败记录会保留，不会补造缺失的 `call_id`。

`show ID` and `evaluation ID` include local usage. `attempted_dispatches` counts recorded attempts to hand a request to the model runner, not successful delivery, provider retries or charges. `elapsed_call_seconds` sums local call durations, including concurrent calls. Missing or unverified token counts are `null`; context estimates are never used here. Evaluations show totals only until all cases are scored. Usage from before tracking was added is not reconstructed.

在 `runtime-chat` 内输入 `/status`，可手动查询当前模型连接的余额。空白会话使用默认模型，也可用启动参数 `--model` 或会话命令 `/model <别名>` 选择模型。恢复已有任务时使用该任务当前生效的模型连接。

自动状态栏、任务轮询和 `runtime-status ID` 只读取服务缓存。CLI 分别显示账户余额、供应商返回的 API Key 剩余额度、查询时间以及已有任务的本地用量。首次查询前会提示使用 `/status`。重新启动服务后需要再次查询。`runtime-show ID` 提供原始任务状态 JSON，适合脚本使用。

新建交互任务不默认设置独立的工具执行／提议次数上限，也不再使用固定24000字符上限；用户或调用方显式设置的上限及旧任务冻结额度仍有效。后台任务保留8次执行／16次提议默认值。模型容量预检暂按UTF-8字节数除以3估计token，并预留输出与封装空间；这不是精确分词或计费值。外层Runtime回合、单次调用超时及权限边界保持有效。

状态栏中的 `Runtime上下文` 是 Harness 拼装消息的字符预算。`最近观测Pi视图` 单独显示 Pi 的 `context_with_system` 视图在 JSON 序列化后的 Unicode 字符数和 UTF-8 字节数，包含系统消息及工具结果压缩后的内容。它不是 Token、模型窗口剩余量或供应商最终 HTTP 请求大小；观测发生在请求准备阶段，不证明请求成功。新模型回合没有观测时显示“未知”，历史记录不补算。只持久化数量和模型调用编号，不复制视图正文，也不扣工具提议或执行额度。


交互任务显式收紧的回合额度耗尽时，可用 `runtime-budget ID --expected-total 1 --total-limit 2` 追加到服务上限以内。该操作只增加总额，不重置用量、不启动模型、不恢复权限；重复相同期望值与目标值不会重复增加。当前服务默认上限仍为8回合。

需要先核对权限再继续时，使用 `runtime-followup ID "反馈内容" --start-paused` 保存原会话反馈，再通过 `runtime-authorize` 授予本次需要的原范围权限，最后 `runtime-resume ID`。预算修改不是工具授权。普通 `runtime-followup` 仍会立即调度执行。

用 `runtime-trace ID` 查看该任务的模型和工具调用记录，包括所属 Attempt、Session、状态和停止原因。加 `--attempt-id ATTEMPT_ID` 可按执行轮次筛选，编号取自 `runtime-show` 的 `attempts[].id`。此查询不显示任务原文或工具参数。

用 `runtime-diagnose ID` 整理任务的失败证据，查看当前属于等待用户处理、运行时失败、取消、完成还是进行中，以及建议的 Skill/Harness 处理层级。该命令只读，不会重试任务，也不会调用模型；`rsi_ready=false` 表示通用 RSI 入口尚未对该任务开放。 模型派发额度耗尽（`max_turns`）不会转入 Harness 补丁修复，也不会因此重置计数或提高上限。

确认需要进入受控 Harness 流程时，用 `runtime-handoff ID` 提交失败证据。该命令只创建幂等的 `repair ID` 交接记录，不修改任务、不重放调用；可用 `repair ID` 查看记录，用 `attention` 查看待处理提醒。

在已有交接记录且明确授权后，用 `runtime-propose-repair ID --allow-model-repair` 让 Harness 修复 Agent 生成结构化候选。候选只进入 `needs_review`，不会自动改代码或发布；候选生成失败会保留修复历史。

其中 `ID` 是原 Runtime 任务编号，不是 `repair ID`。默认只向模型发送结构化故障元数据；需要分析源码时，可重复指定 `--repair-source`，明确允许将所选文件发送给当前模型，例如：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai runtime-propose-repair 7 --allow-model-repair \
  --repair-source src/personal_ai/application/runtime_service.py
```

仅接受仓库相对路径下受控目录内的 `.py` 文件，不自动扫描其他文件，不接受符号链接或上级目录跳转。源码文本在本次生成过程内冻结，修复历史只额外保存文件路径与文本 SHA-256，不保存完整源码快照；生成期间发现文件变化或候选指向未提供的文件会拒绝该候选；生成结束后，结构检查、隔离回放和应用前还会核对所提供文件的文本哈希，任一材料变化或不可读取时停止。回滚继续按已应用目标文件的摘要检查，不要求关联材料恢复到旧版本。源码提供范围不扩大修改权限，隔离回放仍只支持已登记目标及其固定测试集，后续验证、审批、应用与回滚要求保持有效。

用 `runtime-verify-repair REPAIR_ID` 执行候选的结构化隔离检查。输出中的 `verification_kind=structural_only` 只证明候选没有违反当前边界和格式约束，不证明原故障已经解决，也不会执行候选中的命令。

候选如果包含 `target`、`old_text` 和 `new_text`，验证器会在内存副本中执行一次精确文本替换，返回 `verification_kind=isolated_patch`、目标文件摘要和唯一匹配结果。它不会写入源文件，也不会运行测试；即使通过，也不代表行为修复或可以发布。

先用 `runtime-verify-repair REPAIR_ID` 检查当前候选，通过后再用 `runtime-replay-repair REPAIR_ID` 在临时副本中运行固定回放测试。回放仅接受待审查记录，并保存候选摘要。测试集由目标文件的内置映射决定，不执行候选返回的任意命令；结果标为 `verification_kind=isolated_test`，`production_applied=false`。这只证明隔离副本通过了指定工程回归，仍不等于原始故障的真实 CLI 任务已经修复。

服务恢复后，如果最近一次隔离回放中断，`attention` 会显示中断原因。用 `repair REPAIR_ID` 核对记录，再用 `runtime-replay-repair REPAIR_ID` 重新验证同一个候选。

只有通过 Bubblewrap 隔离回放的候选，才可以用 `runtime-apply-repair REPAIR_ID --approve` 明确批准写入受控源文件；缺少 Bubblewrap 时不会执行候选回放，而是记录 `os_isolation_unavailable`。历史进程级环境隔离记录仅保留为诊断证据，不能应用。应用前会再次检查候选与结构检查、隔离回放记录的摘要是否一致，以及目标文件摘要和唯一匹配；应用后状态为 `applied`，并要求从原始 Runtime/CLI 任务重新复验。若需要撤回，可用 `runtime-rollback-repair REPAIR_ID`，但目标文件被其他修改覆盖时会拒绝回滚。

旧记录若缺少新增加的候选摘要，应用前须重新检查和回放；已应用补丁仍可沿用应用后文件摘要执行受控回滚。

应用补丁后先重启服务，使 Python 载入新代码。再用 `runtime-replay-applied REPAIR_ID --allow-cli-replay` 从正式 CLI Runtime 入口重新执行原失败任务。复验前会核对目标文件与应用时的摘要，文件变更或缺失时需先核对补丁。系统创建新的 Attempt 并保存真实停止原因；成功与失败分别记录为 `cli_replay_passed` 或 `cli_replay_failed`，不会用隔离回放结果代替真实任务结果。

正式 CLI 复验结束后，`repair ID` 还会保存复验任务的 Attempt、Model Call、Tool Call 和 Artifact 编号，以及任务状态和停止原因。`evidence_status` 为 `complete`、`partial` 或 `unavailable`，用于说明编号证据是否完整。这里只保存可审计的编号和状态，不复制任务提示、工具参数或产物正文；因此仍需用 `runtime-show 复验任务编号` 和 `runtime-trace 复验任务编号` 查看允许展示的独立记录。

从 `runtime-show TASK_ID` 的 `artifacts` 取产物编号，执行 `runtime-export TASK_ID ARTIFACT_ID`，把指定回复导出到本地。当前 Runtime 默认登记为纯文本，导出为 `.txt`；已登记为 Markdown 的回复导出为 `.md`。导出不覆盖同名文件，不附带会话记录，也不等同于工单验收或发布。

尚未安装个人 Skill 时，普通对话可以省略 `--skill-scope`。如果需要把任务纳入指定项目的观察和后续独立审查，请显式保留工作流，并使用普通对话基线：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai runtime-submit "任务目标" \
  --project-key 项目甲 --skill-scope research --use-default-workflow --start-paused
```

`--use-default-workflow` 表示本次不加载个人 Skill，仍记录项目和工作流；它不授予模型、工具、提炼或发布权限。`--start-paused` 便于先用 `runtime-show TASK_ID` 核对模型、材料范围和额度，再用 `runtime-resume TASK_ID` 执行。需要读文件时，在提交时同时提供 `--reference /获准材料路径`。周报工作流使用 `--skill-scope weekly`，并在命令名前加 `--source weekly`。

若没有个人 Skill，但需要授权来源模型进行后续审查或项目提炼，可使用 `enable --model-only --trusted-public-or-synthetic --daily-model-limit 3`（上例用于 research 来源的公开或合成材料；weekly 来源按原规则在命令前加 `--source weekly`，使用 `--reviewed-and-authorized`）。它不会开启自动接单；状态为 `authorized=true`、`enabled=false`、`model_only=true`。后台提炼还需显式开启对应项目的 `skill-observation-policy --project-key 项目名 --extract`，发布及材料范围按原规则处理。已批准修复的原工单可以按原阶段续跑，仍消耗原预算并检查授权，不因此开启新材料自动接单。普通 `enable` 仍要求该来源有个人 Skill；切换回自动接单前会扫描积压。`revoke` 撤销来源模型授权，`pause` 暂停该来源的后台处理，不清零累计用量。

已完成的项目交互任务可以直接申请独立审查，无需先接受产物。`runtime-review TASK_ID ARTIFACT_ID --allow-model-review` 使用已有来源模型授权；没有这类授权或只想审查一次时，加 `--one-shot`。单次授权仅覆盖当前服务审查模型处理该回复及相关用户输入，不开启自动收件、后台提炼、记忆共享或发布。结果中的 `reviewed_kind=runtime_response` 表示审查对象是助手回复。

默认审查不包含工具正文。先用 `runtime-trace TASK_ID` 查看记录编号，再重复传入 `--read-result TOOL_RECORD_ID`，明确选择本次审查使用的历史 read 文本。它只发送原会话中产物生成前保存的选定结果，不重新读取文件。分页、截断和成功空字符串均保留原样；这些结果不自动证明完整文件或图像内容已核验。

用 `runtime-review TASK_ID ARTIFACT_ID --saved` 查询已保存意见，查询不派发模型；响应未知时先查询。审查期间模型配置、来源策略或项目观察授权变化会阻止后续登记。用户看过产物并认可后，再用 `runtime-accept TASK_ID ARTIFACT_ID` 保存明确接受；模型审查通过和用户接受分别记录。

文件型案例的实际文件内容由隔离文件回放审查。周报任务在命令名前加 `--source weekly`，提交任务时带上项目键和相应的 `--skill-scope`。

用 `runtime-show TASK_ID` 的 `accepted_artifact_ids` 或交互 CLI 的 `/artifacts` 核对已接受的回复。追问生成的新版有自己的产物编号，需要单独确认。

项目尚无任务类型且已在授权来源开启后台提炼时，已完成的交互任务可以在后台生成分类候选。连续两个已完成任务得到相同类型时，`attention` 显示待确认类型。用 `runtime-confirm-workflow TASK_ID research|weekly` 设置项目类型，后续任务沿用该设置。分类只发送首条用户输入并计入每日自动模型额度。

打开某个项目的提炼与发布待办可用 `--source weekly skill-observation-policy --project-key PROJECT --extract --publish`。使用 `skill-observations --project-key PROJECT` 查看该项目的观察和批次。用 `import-skill-observations TICKET_ID ... --project-key PROJECT` 纳入已接受且审查通过的历史工单。准备好材料后，以 `freeze-skill-trial BATCH_ID trial.json --project-key PROJECT` 确认清单。清单文件包含 `observation_ids`、`change_kind`（默认 `auto`，也可指定 `new` 或 `revision`）、回归案例编号、`cases`（包含 `name` 和 `packet`）、`real_holdouts: true` 和 `allow_public_evaluation: true`。回归案例可从传统工单选取，填 `regression_ticket_ids`。也可从当前项目中选择已接受且独立审查通过的 Runtime 任务，填 `regression_observation_ids`。Runtime 留出案例可用 `followups` 提供后续用户消息，最多七条。每组按顺序重跑这些消息，再评审最终回复。

文件回放在留出案例的 `read_files` 中提供初始文件，格式为相对路径到 UTF-8 文本的映射。需要交付文件时，用 `output_files` 列出允许新建或编辑、且最终必须交付的相对路径。历史回归分别在 `regression_read_files` 和 `regression_output_files` 中按观察编号提供相同配置。选择使用过对应工具的历史回归案例。冻结清单的 `case_tools` 列出每个案例开放给两组的工具。用户消息使用对应的相对路径，盲评产物包含各组最终文件的内容。

需要 Shell 的 Runtime 留出案例可设置 `shell: true`，并选择成功使用过 `bash` 的历史回归案例。当前支持默认白名单 `pwd` 和 `printf`。服务所在的 Linux 主机需要 `/usr/bin/bwrap` 和可用的命名空间。每组只读挂载各自的快照，工作目录统一为 `/workspace`。

使用 `suggest-skill-holdouts cases.json` 预检候选留出材料。文件是由 `name` 和 `packet` 组成的 JSON 数组。Runtime 案例可附 `read_files`，服务在本地检查历史工单、Runtime 输入、以往评测材料和文件快照。`reason` 为 `null` 表示未发现相同材料，留出资格仍由你确认。

传统工单已有明确反馈时，可用 `--source weekly freeze-skill-correction trial.json` 提交后台提炼。清单包含证据工单的 `ticket_ids`、`regression_ticket_ids`、`cases`、`real_holdouts: true` 和 `allow_public_evaluation: true`。用户已明确提出流程变更时可填写 `explicit_change`。省略该字段时，至少两个原文独立的工单须记录同一条纠正。

候选生成和盲评在后台处理。用 `attention` 查看评测编号，沿用 `export-evaluation` 和 `score-evaluation`。人工盲评符合发布条件后，用 `approve-skill-batch BATCH_ID EVALUATION_ID --project-key PROJECT` 批准。同一收件箱下的项目各自使用自己的项目键。`delete-skill-observation OBSERVATION_ID --project-key PROJECT` 删除观察记录，任务与产物按各自的保留规则保存。

跨项目借鉴时，在目标项目的评测清单加入 `transfer_from`，填写同一收件箱中另一项目已通过盲评并发布的 Skill 版本号。目标项目需要自己的重复任务证据和未用过的留出案例。审批通过后，目标项目得到独立版本。

如果重复反馈只反映个人表达偏好，可在 `memories` 查看来自观察批次的候选，用 `confirm-memory ID` 确认。使用 `share-memory on` 授权当前收件箱的模型后，匹配项目的新 Runtime 任务才会加载该偏好。`disable-memory ID` 可停用单条记忆，`share-memory off` 可撤回共享。

要取回受控 `edit` 的旧内容，从 `runtime-show TASK_ID` 的 `edit_previews[].snapshot_artifact_id` 取编号，用同一条 `runtime-export` 命令导出。导出的是预检时读到的字节，保留 BOM 和换行，不会回写目标文件或恢复文件权限。旧记录不会补造快照。常规备份不包含这些快照正文及其关联的计划 diff；需要留存时，先单独导出到私有目录。

受控 Pi Runtime 遇到覆盖提议时，用 `runtime-show TASK_ID` 查看 `write_previews` 中的 diff 和 `tool_record_id`。确认该提议后运行 `runtime-approve-write TASK_ID TOOL_RECORD_ID`。重试必须提交完全相同的参数。系统重新核对任务写权限、目标内容及剩余额度，放行时保存原文件快照。

当工具执行结果可能已经产生副作用但本地无法确认时，Runtime 会把任务置为 `awaiting_user` 并释放执行资源。用 `runtime-show ID` 查看 `pending_confirmation.id`，核实实际结果后，用 `runtime-resolve ID succeeded|failed|cancelled --tool-record-id RECORD_ID` 记录决定。Pi 原生工具中断时必须指定记录编号；有多条待确认记录时，逐条核实。全部确认成功才从原会话继续，失败或取消会终止任务。

不带 `--source` 的 `attention` 也会列出后台 Runtime 待处理的工具结果和覆盖审批，并显示相应的工具记录编号。按周报或研读来源筛选时，只显示对应的工单事项；不会推送外部提醒。

备份包含 SQLite 记录和有版本的 Wiki 页面。API 令牌、Pi 配置、凭据和收件箱原件不在备份范围内。备份仍含任务数据，请妥善保管。恢复会在新目录核验数据库和 Wiki 副本，在线状态库不受影响。自动接单和模型共享在恢复后关闭。已完成的结果仍可查看，已排队工单回到观察状态，待执行的评测需要重新提交。继续处理前请配置模型，并明确为各来源重新授权。

恢复目录的周报 Skill 自动发布默认关闭。已经发布的版本继续生效，待处理修订保留检查点和已用额度。需要继续某次修订时，在恢复服务中重新授权周报收件箱和该项目的自动发布，再用 `--source weekly resume-skill-revision ID` 续跑。

恢复目录的主动聊天默认关闭。历史消息、未回复状态和已用额度随备份保留。需要继续使用时，执行 `proactive-chat enable` 重新开启，系统从开启时重新计算等待间隔。

从备份恢复的 Runtime 任务不继承旧工具授权；要继续使用工具，必须重新授予能力。恢复不会自动接管任务或重放未确认的工具调用。

恢复目录也会清除主动建议任务的模型读取授权。要继续排队中的原任务，先用 `discovery-decide 建议编号 accept --allow-model-read` 授权读取已保存的快照，再用 `runtime-recover 任务编号` 接管。

所有盲评成绩提交后，只有候选通过审查、在留出案例中减少实质返工且没有退步，`approve-skill VERSION EVALUATION_ID` 才会切换启用版本。持平不能发布。用 `reject-skill VERSION` 保留候选但不启用，或用 `rollback-skill technical-research-v1` 为新工单选回内置版本。已有工单沿用已固定的版本。候选依赖的记忆被更正、过期或停用时，相关依赖会标为待审查，受影响的版本不再用于新工单。

## 测试与目录结构

```sh
uv run --locked pytest
PATH="$PWD/node_modules/.bin:$PATH" npm test
```

Python 测试覆盖工作流，进程测试通过本地测试模型端点使用真实 Pi。`src/personal_ai/` 包含 Harness 和内置 Skill，`src/pi/` 包含适配器，`tests/` 存放测试，`docs/architecture.md` 说明模块职责和依赖方向。

### 空闲主动聊天（V4 工程预览）

默认关闭。开启后仅在满足空闲、间隔和预算条件时主动发起一条日常消息；消息保存在独立的固定日常会话中。真实内容质量及持续运行验收尚未完成。

```bash
PYTHONPATH=src uv run --locked python -m personal_ai proactive-chat enable
PYTHONPATH=src uv run --locked python -m personal_ai proactive-chat status
PYTHONPATH=src uv run --locked python -m personal_ai proactive-chat pause
PYTHONPATH=src uv run --locked python -m personal_ai proactive-chat resume
PYTHONPATH=src uv run --locked python -m personal_ai daily-chat
PYTHONPATH=src uv run --locked python -m personal_ai daily-chat 2
PYTHONPATH=src uv run --locked python -m personal_ai daily-chat --reply '接着聊刚才的话题'
```

主动生成仍受服务共享额度约束，未设置共享额度时不会自动派发。`--min-hours` 与 `--max-hours` 可在 2～4 小时范围内调整间隔。历史查询只读取会话，不等于回复或确认已读。

桌面通知的「查看详情」按消息编号打开对应正文。命令 `daily-chat 2` 查看编号为 2 的消息，`daily-chat` 查看会话历史。

日常聊天默认不向模型提供个人记忆。可用以下命令授权或撤回当前聊天模型对全局个人记忆的共享；`daily-chat` 查询会显示当前模型和共享状态。

```bash
PYTHONPATH=src uv run --locked python -m personal_ai daily-chat-memory on
PYTHONPATH=src uv run --locked python -m personal_ai daily-chat-memory off
```

共享只覆盖已确认、未过期的全局 `user` / `feedback`（兼容旧 `preference`）记忆；项目和参考资料不纳入。沿用既有共享存储，授权绑定模型配置指纹；模型名、地址、协议或其他冻结配置变化后需要重新授权，旧版仅按模型名保存的授权不自动继承。关闭共享会使当前在途聊天失效；读取历史和撤权不要求当前 API 凭据可用。系统在派发前与采纳响应前复查记忆及共享状态。撤权不能收回已经发送给供应商的内容；已保存在聊天历史中的用户或助手文本遵循既有会话保留规则，不在撤权时删除。

`/fork` 建立分支时继承原任务的来源作用域、项目摘要和记忆快照；工具权限从 `declared` 开始，需要重新授权。

### DeepSeek 深度思考与 Token 预算

在 `.env` 设置 `DEEPSEEK_THINKING_LEVEL=off`（关闭）、`high`（深度思考）或 `max`（最高档）；Flash 另支持 `low`。修改后重启服务，新任务采用新配置；已有任务遵循配置冻结检查，不会静默换档。当前没有新增 CLI 思考切换命令。

已识别的官方 `deepseek-flash` / `deepseek-v4-pro` 默认 off。单次请求总输出目标分别为 8192 / 65536 / 131072 Token（low 与 high 相同），再受 `DEEPSEEK_MAX_OUTPUT_TOKENS` 限制。该变量是总输出硬上限，包含推理；例如设为 16384，high 的实际额度也只有 16384。预算表示上限，不表示必然消耗。输入空间相应扣除本次输出预留，不增加模型上下文窗口。

本项目的官方模型预算策略如下；倍数比较的是输出上限，不是实际消耗或费用：

| 模式 | 总输出目标（含推理与正文） | 相对 off | 其他额度 |
| --- | ---: | ---: | --- |
| off | 8192 | 1 倍 | 保持原值 |
| low / high | 65536 | 8 倍 | 保持原值 |
| max | 131072 | 16 倍 | 保持原值 |

上述目标仍受用户输出硬上限裁剪。只开启思考、不提高较小的硬上限，可能使推理占满额度而没有最终正文；系统不会因此自动扩大用户上限或重跑。

中转站只有在已验证支持 Responses reasoning 参数后才设置 `RELAY_RESPONSES_REASONING=true`。此时 `RELAY_THINKING_LEVEL=off` 会发送 `reasoning.effort="none"`，需要思考时可设置为 `high`。未声明能力时不发送 reasoning 参数，不能据此认为服务端已关闭推理。设置 `RELAY_OUTPUT_PROFILE=deepseek` 可让中转请求沿用 DeepSeek 直连配置的有效输出额度，无需直连 API Key。Anthropic Messages 中转使用 `RELAY_MESSAGES_OUTPUT_PROFILE`。引用后本组使用直连额度，旧的中转输出额度字段不再生效。中转上下文窗口按实际端点配置，须大于引用的输出额度。同组第二个模型支持 `THINKING_LEVEL_2` 覆盖。未识别的模型不能仅凭名字开启思考。

工具次数、派发总次数、超时、记忆和工具结果额度不会因思考开启而增长。单次输出变大可能增加费用；现有派发额度不是金额硬上限。推理用量按供应商明细展示为输出的“其中推理”，缺报显示未知，不能再加到总 Token 上。


提交周报长期反馈时，`revise-skill --task-id TASK_ID` 沿用原任务模型；增加 `--artifact-id ARTIFACT_ID` 可显式关联该任务的一条助手回复用于 RSI 诊断。回复必须来自当前来源和同一项目的已完成周报任务。聊天 `/learn` 会列出可选回复编号，回车可跳过。关联时冻结正文与版本，后续对话不改写快照；只用于候选诊断，不作为新规则或权限，不自动读取回复提及的文件。`export-skill-revision` 导出中可查看 `runtime-response.md`，普通状态只显示来源元数据。


### Skill 导入（开发中）

**普通安装后可直接使用**：在交互 CLI 输入 `/skills` 查看，使用 `/archify 任务说明` 或 `/repo-deep-dive 任务说明`。也可用 `$名称 任务说明`，例如 Skill 与内置 `/help` 同名时用 `$help`。不强制先提交试用评分；`pending` 仅表示尚无质量验收记录。已有项目绑定优先于新导入版本，切换需明确选择当前版本。RSI 候选不在该放宽范围，仍须通过原有审查和发布。

Skill 已自带任务说明时，可以直接输入 `/名称` 或 `$名称`。从待导入目录首次调用时，CLI 仍会请你确认导入。

`/skills` 显示名称、版本和用途。调用时按当前模型的上下文容量加载固定版本正文，容量不足时提供章节索引并使用 `read` 分段读取。参考资料和附件按需读取。

支持原样导入脚本、许可文件和随包依赖，不按文件扩展名拒绝。安装只保存不可变快照，不执行脚本、不安装依赖或自动启用；使用时遵循现有工具授权与隔离，不能据此承诺所有脚本已可执行。包限额：单文件 16 MiB、总计 64 MiB、2048 个目录项；符号链接和特殊文件仍拒绝。RSI 文本候选额度不随安装额度扩大。

当前已提供用户指定的本地目录原样导入、待验查询、显式试用及项目首次启用。安装 Skill 的受控工具已接通，自然语言参数收集和授权体验尚未完成。默认登记为外部 Skill；只有自己编写或明确拥有的个人 Skill 才使用 `--personal`。导入不改写源目录，不自动授予工具权限或切换已有项目版本；普通版本安装后可显式调用。

```bash
PYTHONPATH=src uv run --locked python -m personal_ai install-skill /absolute/path/to/skill
PYTHONPATH=src uv run --locked python -m personal_ai install-skill /absolute/path/to/my-skill --personal
PYTHONPATH=src uv run --locked python -m personal_ai installed-skills
PYTHONPATH=src uv run --locked python -m personal_ai installed-skill VERSION
```

命令调用当前本地服务的鉴权 API；使用独立服务时，在子命令前传入相同 `--state` 与 `--port`。安装后可直接浏览 `--state` 下的 `skills/<别名>/SKILL.md`，回执中的 `skill_path` 给出绝对路径。该命名目录指向磁盘固定包，服务启动时会迁移已有安装。SQLite 保存安装索引、版本摘要和绑定。项目调用按冻结版本从磁盘读取原文和参考资料。更新文件请在源目录修改后重新安装。离线备份包含安装包文件。同来源同内容返回已有版本，内容变化另存待验版本；不同来源同名可显式指定 `--alias`。待验表示尚无质量验收记录；普通版本可直接显式调用或绑定项目，试用和正式确认可选。三类历史迁移与完整真实验收未完成。

同一个 Personal AI 服务的已安装 Skill 库在各项目间共用。即使从项目目录导入，也可在其他项目用同一个全局别名显式调用。项目绑定用于固定版本和设置自动使用。独立服务使用各自的 `--state`。

跨项目使用的个人来源放在 `~/.personal-ai/skills/<目录名>/SKILL.md`。仅供当前状态使用的来源可放在 `<状态目录>/skill-sources/<目录名>/SKILL.md`。交互命令 `/skills` 会列出待导入的来源路径和用途。运行 `runtime-chat --project-key /绝对项目路径` 后，`/skills` 从指定目录向上扫描至 Git 仓库根目录，查找各级 `.claude/skills/<目录名>/SKILL.md`。用户级与项目根目录中名称唯一的 Skill 可用 `$目录名 任务说明` 选择，首次使用时确认导入。嵌套目录可用 `$packages/frontend:目录名 任务说明` 一类的限定名选择，首次导入确认后生成独立安装版本，后续仍可使用该限定名。也可运行 `install-skill` 指定路径、别名或个人类别。目录发现支持至多 64 KiB 的 `SKILL.md`。较大的包可直接传给安装命令，按安装包限额校验。

V4 的 Agent 只从本地目录导入 Skill。远程链接对应的包须先由用户准备成本地目录。联网搜索留给后续版本。

安装版本详情中的 `source` 和 `acquisitions` 仍可查看历史来源及提交号。资源快照可通过鉴权 API `/skill-library/{version}/file?path=SKILL.md` 读取，Runtime 使用时继续遵循既有授权。

明确希望定制某个外部版本时，可创建独立个人分支：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai fork-personal-skill VERSION --alias my-reader
```

该命令保留上游原版和来源许可，新建待验个人版本，不自动替换项目绑定或继承通过状态。重复提交同一版本和别名返回已有分支。个人分支可直接显式调用；正式质量确认可选，创建成功不等于已完成 RSI 验收。

若 CLI 与本地服务连接中断而安装结果未知，先用同一 `--state`、`--port` 下的 `installed-skills` 核对，避免重复提交。

安装版本的明确试用可通过 `runtime-submit "任务目标" --skill-scope installed --skill-version VERSION --skill-trial --skill-trial-criteria "通过标准" --model-call-limit 2` 提交。该入口记录独立试用授权，仍受现有模型和工具预算约束；不会自动启用、绑定项目或进入旧工作流 RSI。正式受控工具 Runtime 同时准备固定包资源并给予该包文件只读权限；资源存于状态目录的 `skill-resources/<包摘要>/`，相对路径基准写入任务提示。仅聊天模型或未启用工具的 Runtime 不接受该试用。完整安装验收仍未完成。

交互项目的模型按需加载可读取所选 Skill 的冻结配套文件。需要读取时，用 `runtime-submit --start-paused --project-key 项目甲` 提交任务，再通过 `runtime-authorize --capability document.read --expires-at …` 授权并恢复。已有的精确文件范围继续生效。每次读取都核对会话内的成功加载记录、当前项目绑定和包摘要。

外部或个人 Skill 试用完成后，先通过 `runtime-accept TASK_ID ARTIFACT_ID` 接受实际产物，再用 `confirm-skill-trial VERSION --task-id TASK_ID --artifact-id ARTIFACT_ID --note "按原标准核对的结论" --confirm` 记录验收。该操作只确认当前安装版本，不绑定项目、不发布 RSI，也不能用于产品内置版本。更新内容不会继承旧版本验收。首次项目启用见下文；低风险 RSI 新版替换使用下文的独立对照与项目预授权发布入口，不能通过普通安装确认绕过。

同步个人 Skill 时可使用 `install-skill DIRECTORY --personal --rules /绝对路径/验收规则.md`，在同一次操作登记新包和规则快照。更新包时省略 `--rules` 会继承当前本地版本已冻结的规则。若规则也更新，显式传入规则文件。`attach-skill-rules VERSION /绝对路径/验收规则.md` 可为已有待验版本补齐规则。已冻结的规则随版本保留。试用授权记录规则摘要，确认时要求匹配，事后补入规则不能追认旧试用。`runtime-submit` 支持重复的 `--reference PATH` 明确授权该次模型只读材料，支持 `--reference-configuration DIGEST` 防止确认后模型配置漂移；这不会授予写入权限或自动执行仓库脚本。 提示词里写出路径不等于传入 `--reference`。验收前用 `runtime-show` 同时核对 `permission.read_roots` 和 `permission.read_files`；安装Skill的包内文件与用户输入可能分别记录在这两个字段。只比较文件列表不能证明材料授权完整。

普通外部/个人安装版本可用 `enable-installed-skill PROJECT VERSION` 固定到项目，使用 `installed-skill-bindings PROJECT` 查询、`disable-installed-skill PROJECT VERSION` 停用。更换普通版本时加 `--expected-version OLD_VERSION` 核对当前版本；不会自动修改已有任务。RSI 候选及发布版本继续沿原发布／回滚入口处理。

交互 CLI 的 `/skills` 列出普通安装的最新可用版本，使用 `$别名 任务说明` 即可显式调用，不强制项目绑定。带 `--project-key PROJECT` 时已有项目固定版本优先。与旧工作流名称冲突时显示 `$installed:research` 等完整别名。只有一个项目绑定时普通新任务可自动采用；有多个则要求明确选择。未发布 RSI 候选不进入日常调用列表。

`uninstall-skill VERSION --confirm` 将外部或个人 Skill 移出可用库，保留历史及冻结快照。有项目绑定时先明确停用，内置 Skill 不可普通卸载。通过 `installed-skills --include-removed` 查看历史；已有任务不被卸载打断，新试用及绑定会被拒绝。需要恢复时执行 `restore-installed-skill VERSION --confirm`：校验该身份全部历史快照与验收规则后恢复原状态，不恢复项目绑定；再次导入不会自动恢复。


项目需要回退时，执行 `rollback-installed-skill PROJECT OLD_VERSION --expected-version CURRENT_VERSION`。目标必须曾在该项目启用、仍通过验收且快照完整；停用后恢复旧绑定时省略 `--expected-version`。并发导致当前版本变化时拒绝操作，先查询 `installed-skill-bindings PROJECT`。回退保留历史及已开始任务的固定版本，不批准从未启用的新版本。


`skill-identities` 查看所有已登记版本的维护身份、类别及父版本。`category: null` 表示历史来源尚未核对，不能自动进入 Skill RSI；它不是新的 Skill 类别。该只读清单不显示正文或改变绑定。旧研究、周报版本按已确认来源迁移为个人身份，外部及产品内置不能通过旧 RSI 入口自动修订发布。新状态库已停止播种旧业务 Skill，产品内置目录只保留安装器和 find-skills。旧状态库从 SQLite 读取原版本，不再依赖源码中的个人模板；完整公开发布还需核查其他个人材料及源码历史。


本机原始周报和研究 Skill 已原样保存至 `~/personal-ai-data/skills/legacy-personal/`，迁移清单为该目录的 `migration-manifest.json`。此目录不随项目分发，也不会被新状态库自动加载。既有数据库中的版本、绑定、验收及 RSI 历史继续保留，不用重新安装来替换历史版本。工程回归使用 `tests/fixtures/skills/` 下明确标记的合成文本，新安装测试不加载这些夹具。


产品内置调用：启动交互 CLI 后，`/skills` 可看到 `$skill-installer` 与 `$find-skills`，无须项目绑定或待验试用标记。直接命令也可用 `runtime-submit "咨询目标" --skill-scope installed --skill-version VERSION` 调用当前产品固定版本。产品入口由启动时的固定内置包登记，普通管理不能切换、卸载或覆盖；旧任务保留原快照。内置可调用性与业务试用记录分开，不把产品登记记为真实质量验收。调用安装 Skill 本身不授予 `skill.manage`；实际操作仍须通过固定请求授权，咨询不会自动安装。

#### 安装管理任务的参数核对

打开已暂停或已完成、且加载产品内置 `skill-installer` 的交互任务后，可使用：

- `/skill-manage local`：填写本地目录、external/personal 类别和可选别名。
- `/skill-manage list` 或 `/skill-manage detail`：核对列表或指定版本查询请求。
- `/skill-manage status`：查询当前任务原管理请求及结果；响应丢失时先查询，不重复授权。
- `/skill-manage run`：确认后恢复原任务，由安装 Skill 执行已授权请求。

提交前会展示具体参数并要求确认。安装成功后普通版本可显式调用，不自动更换已有项目绑定；质量验收状态独立记录。自然语言提案的确认方式见下文；普通安装可直接显式使用；RSI 继续遵守独立审查与发布门槛。

安装对话现在可以通过 `$skill-installer 安装要求` 提出具体参数。Agent 保存提案后，用 `/skill-manage approve` 选择编号、核对并授权，再用 `/skill-manage run` 在原任务执行；不需要手写 JSON，也不必为已完成的咨询另建暂停任务。`status` 可查看提案、授权、执行及最终结果。提案不等于安装授权，安装不等于通过验收或启用。


安装管理 Skill 也可根据明确请求提出项目启用／停用、回滚、卸载／恢复、创建个人副本、登记验收规则等操作；仍使用 `/skill-manage approve` 核对具体版本与范围，再用 `run` 执行。模型不能代替用户确认试用通过或直接批准 RSI 发布。变更操作在同一任务中不重复执行相同参数；结果未知先查询原请求。

### 个人安装 Skill 的反馈修订（实施中）

已完成的个人安装 Skill 任务可通过正式 CLI 冻结反馈。必须明确关联原任务及助手回复或已核验文件；当前只保存修订依据，尚不触发模型、发布或切换项目版本。默认只允许修改 SKILL.md，修改参考文件时逐项指定包内相对路径。

```bash
PYTHONPATH=src uv run --locked python -m personal_ai revise-skill --installed --project-key 项目甲 --task-id 任务编号 --artifact-id 产物编号 '今后按主题分点解释。'
PYTHONPATH=src uv run --locked python -m personal_ai skill-revisions --task-id 任务编号
PYTHONPATH=src uv run --locked python -m personal_ai skill-revision 修订编号 --installed
```

仅调整标题、列表、表格、措辞或布局时，可加 `--presentation-only`。该范围随原反馈冻结，独立审查仍须检查是否越界；不代表预授权或发布通过。省略时按一般修订处理，同一反馈不能切换范围重置轮次。

如需同时修订参考文件，在提交命令中明确加入 `--editable-file SKILL.md --editable-file references/example.md`。提交结果未知时先按原任务查询，不重复创建不同范围的请求。`prepared` 表示依据已冻结；内部规划、候选、审查的状态均不代表实际任务评测通过，`published` 表示是否已有发布记录，当前生效版本仍以项目绑定为准。安装包编号与原周报修订编号分别查询，不能混用续跑或发布命令。

个人 Skill 的低风险自动修订预授权按项目设置，默认关闭。先查询 revision，再明确开启或撤回：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai installed-skill-auto-revision-policy 安装版本编号 --project-key 项目甲
PYTHONPATH=src uv run --locked python -m personal_ai installed-skill-auto-revision-policy 安装版本编号 --project-key 项目甲 --enabled true --expected-revision 0
PYTHONPATH=src uv run --locked python -m personal_ai installed-skill-auto-revision-policy 安装版本编号 --project-key 项目甲 --enabled false --expected-revision 1
```

revision 使用查询返回的当前值；过期请求会拒绝，避免覆盖撤回。授权覆盖同一个人 Skill 身份的低风险呈现修订，不能授权外部或内置 Skill 的 RSI，也不会启用 Skill、调用模型或发布候选。解绑或卸载会撤回，恢复安装后仍为关闭。正式整包对照完成后会按当前政策尝试低风险发布；还需通过范围、基线绑定、独立审查、适用的程序检查或逐项语义适用性确认、材料和版本核对。条件不足保留阻塞原因。该工程入口尚未完成真实发布闭环验收。

`skill-revision 修订编号 --installed` 会展示 `comparison_assessments`：

| 状态 | 含义 |
| --- | --- |
| `incomplete` | 对照尚未完整执行，保留其失败、暂停或运行状态 |
| `candidate_failed` | 至少一个案例的候选需要修改 |
| `inconclusive` | 独立审查缺少足够证据，无法判断变化 |
| `review_compliance_improved` | 旧版至少一案需要修改，候选全部通过；仅证明本组审查合规改善 |
| `no_demonstrated_improvement` | 两版都通过，没有证明改进 |
| `evidence_unavailable` | 历史评测没有归档冻结请求，无法核对条件 |
| `evidence_mismatch` | 版本、包摘要或案例数量不匹配，不能用于判断 |

`program_checks` 独立记录冻结计划的检查结果，不覆盖模型的内容质量审查：

| 状态 | 含义 |
| --- | --- |
| `passed` | 适用的布局或指定原文片段检查通过。 |
| `failed` | 至少一项适用的程序检查失败。 |
| `not_applicable` | 全部要求属于纯语义质量，且当前独立包审查已逐项确认机械检查不适用；不是程序检查通过。 |
| `not_checked` | 缺少必要确认、场景绑定或其他检查条件，不能用于通过发布门槛。 |

没有机械断言的每条原要求都须由独立审查说明不适用理由，不能因计划漏写检查项就自动豁免。语义要求与字面要求合并到同一次执行后，仍逐项核对确认，并执行全部适用的程序检查；混合范围标为 `explicit_checks_with_semantic_exemptions`。旧审查不自动补造确认。

`current_candidate` 区分当前候选与历史结果。上述状态不证明实质返工减少，也不授予发布权限；原任务与相近问题仍是回归案例。

打开已完成的个人安装 Skill 任务后，也可使用 `/learn 长期要求`，明确选择原回复或已核验文件编号。聊天入口默认只允许改 SKILL.md；额外参考文件范围用上述直接命令指定。

独立 Runtime 或安装包 RSI 可以先设置每日共享调用总上限，无需启用旧收件箱工作流：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai model-budget
PYTHONPATH=src uv run --locked python -m personal_ai model-budget --daily-model-limit 4
```

返回当日 `limit` 和 `used`。设置的是总上限，不是追加次数；用量不清零，也不改变修订自身冻结的 `--call-limit`。设置预算不会授权材料、开启自动接单或启动未授权修订；已授权且排队的任务仍按当前额度运行。下调到已用量以下时后续自动派发会被阻止，在途调用不撤回。现有 `enable --daily-model-limit` 继续可用。

冻结个人包反馈后，可显式授权后台执行验收规划、候选生成和独立审查；首次任务效果对照仍需单独授权提交。已获授权的对照若明确退回样稿，则沿下述原条件自动修订并复验，发布仍遵守原门槛。使用原任务冻结的模型配置，服务须已有每日自动调用额度；本次总额度通过 `--call-limit` 明确指定，三个阶段和格式修复共用，不按阶段重新计算。

```bash
PYTHONPATH=src uv run --locked python -m personal_ai run-installed-skill-revision 修订编号 --allow-model-revision --call-limit 6
PYTHONPATH=src uv run --locked python -m personal_ai skill-revision 修订编号 --installed
PYTHONPATH=src uv run --locked python -m personal_ai revoke-installed-skill-revision 修订编号
```

同一项目、同一个人 Skill 的未发布反馈会归入同一修订周期：新增反馈获得新编号，旧编号显示 `superseded`，原记录继续可查；新候选处理按时间排列的全部兼容要求，明确冲突采用最新要求。查询中的 `revision_cycle.root` 是周期编号，`members` 是历史代次，`revision_cycle.usage` 累计候选规划、生成与审查调用；`comparison_usage` 包含该周期历史对照及其续跑用量。候选三轮、生成预算和对照基础预算不会因为出现新编号而重置。进入新代次后重新规划并冻结材料，不把旧样稿当作新反馈已经通过的证据。

相同请求重发返回原回执，不重新启用已被替代的要求。确实要再次采用早先那句反馈时，可显式指定当前修订编号：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai revise-skill --installed --project-key 项目甲 --task-id 原任务编号 --artifact-id 原产物编号 --expected-revision 当前修订编号 '重新提交的明确反馈'
```

当前编号已变化则拒绝提交；同一明确提交重试返回已有记录。继续生成时仍使用周期原来的 `--call-limit`。预算耗尽显示等待原因，不能通过扩大声明值或另建请求绕过。冻结基线、模型、规则、编辑范围不兼容时会拒绝合并，不自动扩权。发布或独立覆盖核查确认无需修改之后，后续正常反馈才开启新周期。

经验 Agent 判断现有整包已覆盖反馈时，会独立核对原文引用；确认后显示 `no_change_required`，不新建版本或发布。核查发现遗漏则继续原修订，提议次数和预算不重置。

`execution.state` 表示后台执行状态，`review.verdict` 才是独立一致性审查结论；`reviewed` 可能对应 pass、revise 或 clarify，不表示业务效果通过。撤权后不再派发新调用或保存新候选，已发出的调用仍保留结果和用量。服务中断后查询原编号，明确续跑时使用原命令和原额度；已有未知结果的调用不会自动重放。模型或额度不能通过重新授权替换或清零。审查返回 revise 时，会归档旧候选与审查并自动重新生成；补丁格式错误和审查退回共用三轮上限，所有派发仍计入原额度。clarify 不自动修复。后续整包对照与低风险发布见下文；真实效果与发布后复验尚未完成。

实际样稿的内容审查或明确格式检查失败，也会将原产物与具体意见交回经验 Agent。旧候选、失败样稿和原一致性审查分别保留；新候选通过一致性审查后，自动按原材料、原任务和已冻结相近问题重新对照。查询中的 `sample_repairs` 将失败 `evaluation` 与后续 `next_evaluation` 关联。候选与对照分别沿各自周期预算累计，已完成评测的用量也计入，不因归档请求而漏计。对照总额度须预留后续复验空间；单个案例每轮通常包含旧版生成、候选生成及各自审查四次派发，格式修复等额外调用也占原额度，不能把每轮额度当作周期总额度。缺证、授权撤回、额度或三轮用完时等待；`no_change_required` 只表示无需修订 Skill，不表示原失败样稿已修复。服务重启可以恢复已完成阶段之间的排队衔接，已经派发但结果未知的调用仍不自动重放。

独立一致性审查为 pass 后，可以登记固定的 RSI 试用版本，再用现有 Runtime 正式任务入口加载：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai prepare-skill-revision-trial 修订编号
PYTHONPATH=src uv run --locked python -m personal_ai runtime-submit --project-key 项目甲 --skill-scope installed --skill-version 返回的版本号 --skill-trial --skill-trial-criteria '按原冻结规则核对源码与讲解' '解释指定项目的入口与调用链'
```

登记试用版本不调用模型；Runtime 试用按普通任务单独授权材料与工具、记录用量。候选只能用于原修订项目，不会成为项目默认版本。其完整包和验收规则保持固定，不能用 confirm-skill-trial 将 RSI 候选当作普通安装包批准。试用输出还需要后续固定条件评测与发布门禁，单次运行成功不代表 RSI 已通过。

需要绑定多个验证场景时，先让经验 Agent 仅生成计划：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai run-installed-skill-revision 修订编号 --allow-model-revision --call-limit 6 --plan-only
PYTHONPATH=src uv run --locked python -m personal_ai skill-revision 修订编号 --installed
```

新准备的安装包修订会冻结执行能力上限：最多 4 个执行组，对应原任务及最多 3 个相近任务。同一交付条件下的检查应显式共组，检查项和来源引用仍完整保留；互斥条件不能强并。超限计划在冻结前返回规划 Agent 修正，修正仍占原调用额度；额度不足会等待。旧冻结计划与回包保持原样，升级不会自动重规划。

等待 `execution.state=planned`，查看 `validation_plan`，再准备材料 JSON。可选 `scenario_bindings` 将任务名称对应到冻结计划的场景名称，例如 `{"原任务对照":"草稿结构","正式交付":"正式结构"}`；`正式交付` 必须同时出现在 `adjacent_cases` 中。每个任务恰好绑定一个场景，全部计划场景都要覆盖。同一 `execution_group` 合并后的场景以组内首条要求的 `name` 命名，其要求共同检查。材料和映射须一次冻结，不能在候选生成后改配。

冻结后，去掉 `--plan-only`，使用同一修订编号和相同 `--call-limit` 继续；规划已花费的调用仍计入该额度，不会重新生成计划或清零。重复仅规划请求不启动新模型调用。多案例对照须带 `--include-adjacent`；独立审查与格式检查逐任务采用绑定场景，仍保留全部冻结事实和验收规则，缺覆盖时不能发布。没有映射的历史多场景保持未检查，不能事后补造证据。

个人包对照材料须在首次候选生成前冻结。准备 JSON 文件，`sources` 的键是回放时使用的相对路径，值包含原任务获准材料的绝对 `path` 和当前文件的 `sha256`；例如：

```json
{"sources":{"project/main.py":{"path":"/absolute/project/main.py","sha256":"填写该文件的64位SHA-256"}}}
```

```bash
PYTHONPATH=src uv run --locked python -m personal_ai freeze-skill-revision-materials 修订编号 materials.json --allow-material-snapshot
```

该命令显式授权捕获列出的文件，不调用模型、不扩展原材料范围、不发布。程序核对摘要和范围，复用安全文件读取与现有 Runtime 回放限制，一次保存最多 8 个 UTF-8 文本文件，不截断原文。默认状态只显示快照摘要。相同请求重试返回已有快照，即使源文件随后变化也不重新读取；不同文件清单不能覆盖旧快照。缺少原始条件的旧修订、已开始候选生成的修订不能补写。这里保存的是此次指定的对照材料，不声称它是原任务执行时的文件版本；后续须让基线与候选共同读取同一份快照。原任务与相近案例对照及低风险发布入口见下文；专业效果提升仍需对应证据。

候选通过一致性审查、材料已提前冻结后，可以显式启动原任务的两版对照：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai compare-skill-revision-original 修订编号 --allow-model-evaluation --call-limit 6
PYTHONPATH=src uv run --locked python -m personal_ai evaluation 返回的评测编号
PYTHONPATH=src uv run --locked python -m personal_ai skill-revision 修订编号 --installed
```

当前入口支持原任务已授权 `document.read` 的只读文件流程。两版各自加载完整包，使用相同材料、冻结会话、模型和工具配额，保留首次输出并分别进行独立审查；不会先把样稿改到通过后再比较。对照任务进入既有后台评测队列，正式 Runtime 任务优先。`--call-limit` 是这次对照阶段两版共享的总模型派发额度，另受每日额度约束；候选生成用量仍保留在原修订 `usage`，对照及其续跑用量在 `comparison_usage`，不要只看其中一项。

同一候选重复提交返回原编号，不能通过换额度另开任务。使用 `cancel-evaluation 编号` 取消该对照，或用 `revoke-installed-skill-revision 修订编号` 同时撤回候选执行及相关排队/运行中的对照。受阻后通过原编号的 `retry-evaluation` 续跑；预算不足时显式使用 `--extra-calls` 追加，原记录和累计消耗不清零。结果未知的派发不自动重放。源码、依赖、模型、材料或上下文变化时拒绝沿用旧条件。

对照 `succeeded` 仅表示该原任务的两版执行与审查完成，不表示候选有效、更不表示已发布；审查可能仍是 revise。无需为这一步另做人类盲评。相近问题可按下文提前冻结并一起执行。若已开启该项目个人 Skill 的呈现修订预授权，且发布门槛全部满足，对照结束后会自动切换新任务版本；否则保留原版本，并在评测中记录发布阻塞原因。以修订查询的 publication 和实际项目绑定确认发布，不能仅凭 succeeded 判断。


需要检查相近问题时，在首次候选生成前，将问题一起放入上述材料快照 JSON。最多三个，使用同一份已授权文件，不增加工具权限。例如：

```json
{
  "sources": {
    "project/main.py": {"path": "/absolute/project/main.py", "sha256": "填写该文件的64位SHA-256"}
  },
  "adjacent_cases": [
    {"name": "读取边界", "packet": "解释项目读取材料时如何限制可访问的文件，并给出源码位置。"}
  ]
}
```

先用 `freeze-skill-revision-materials` 冻结，再运行候选生成及独立一致性审查。首次提交对照时明确包含这些问题：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai compare-skill-revision-original 修订编号 --allow-model-evaluation --call-limit 8 --include-adjacent
```

示例 8 次是原问题与一个相近问题、每题两版执行及各自审查的派发额度示例，不保证复杂任务一定在此额度内完成。所有题目共用总上限；不足按原评测编号显式追加。题目和材料不可在候选生成后补选；对照提交后不能更改是否包含相近问题。旧修订没有相近问题快照时，不根据后来输出自动补题。

相近问题只替换冻结会话最后的用户输入，前文、规则及每版工具额度保持一致。结果的 `manifest.case_roles` 区分 `original` 和 `adjacent`，状态 `replay_adjacent_cases` 显示已冻结数量；`real_holdouts` 保持 false。同项目同材料上的不同问题可以检查迁移表现，但不据此宣称独立留出或已严格改进，发布与发布后正式入口复验仍需后续门禁。

输出达到模型上限时，可以查看实际保存的未完成正文：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai runtime-partial 任务编号
```

终端保留正文换行，并显示原模型调用编号及“未完成、未验收”。这不是最终产物，不能用于确认完成或发布 Skill；命令只查询，不续跑、不增加模型调用。旧任务未保存正文，或调用只有推理而没有可见文字时，会明确显示没有记录。`runtime-retry` 仍按原始输入重试；需要接着已保存正文写时使用下面的显式续写入口。


查看 `runtime-partial` 显示的模型调用编号后，可以请求续写：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai runtime-continue-output 任务编号 --expected-model-call-id 原模型调用编号
```

续写沿用同一任务、会话和剩余模型/工具额度，保留已经读到的材料与正文。模型仅返回剩余正文；最终回复将已有前缀和新正文逐字拼接，不另加分隔符或人工修改。若再次达到输出上限，任务再次停止，可查看累计正文，但不会自动继续。额度已耗尽、授权失效、模型配置改变、工具结果未知、没有保存正文或调用编号过期时拒绝派发。若上下文压缩不能完整保留此前的正文片段，也会在派发前停止为 context_limit，避免猜测续写位置。重复提交不能增加调用预算。

拼接完成只表示生成过程结束，内容仍需按原验收标准核对。RSI 使用这类回复时，从最初的问题与其先前上下文冻结对照，不把最后一段续写当成完整原任务。历史无正文的输出上限记录不能使用此入口。

低风险整包发布也可用以下命令重查既有证据，不调用模型：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai publish-installed-skill-revision 修订编号 --evaluation-id 对照编号 --expected-policy-revision 授权版本号
```

发布后在 `attention` 查看版本和回滚入口。回滚使用 `rollback-installed-skill 项目键 旧版本 --expected-version 当前版本`。原项目没有已验收启用基线、存在更新反馈、专业流程修改、审查失败或程序覆盖不足时，不会发布。发布记录保持不可覆盖，回滚后重复发布同一请求不会重新启用该候选。

要直接阅读发布版样稿，不需要提交 A/B 评分，可运行：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai export-skill-publication 修订编号
```

默认位置是 `~/personal-ai-data/outputs/skill-revisions/installed-skill-publication-编号/`，CLI 会打印绝对路径。每个样稿单独保存为 `case-1.md` 等文件，保留原始换行；另有中文说明、规则差异和审查 JSON。已有目录不会被覆盖。导出的是发布前对照中保存的候选原文，不是发布后的新任务验证；回滚后仍可导出历史发布样稿，并显示当前项目版本。


### Skill RSI 的修订方法指导

个人安装包的新修订会冻结方法提示协议：先区分规则缺漏、规则冲突与单次执行偏离，再决定是否生成补丁；基线已覆盖的要求由独立审查核对实际原文，不为同一要求不断增加规则。使用现有经验 Agent 与覆盖审查，不需要额外安装创作 Skill，不新增模型阶段。旧修订保留原提示及已有回包恢复方式，升级不会重置原预算。

`no_change_required` 表示独立审查认为规则已覆盖，不表示原任务已执行正确或故障已修复。该方法已完成工程回归与一次真实 CLI 合成材料检查；复杂业务改进效果仍按正式验收记录判断。设计见 V4「Skill RSI 的创作指导与程序约束」。


安装包修订需要读取业务文件时，默认运行会先完成规划；若尚未冻结对照材料，停在 `planned` 并通过 `candidate_readiness` 提示 `freeze-skill-revision-materials`。冻结原授权材料及多场景所需映射后，用原编号和原 `--call-limit` 再运行即可继续，不重复规划或重置用量。纯对话输入不增加材料条件。旧请求如果已派发候选但未事前冻结材料，会明确等待处理；不能事后补造材料证明。


提交对照材料之前须先完成验收规划；尚无计划时使用 `run-installed-skill-revision ID --allow-model-revision --call-limit 原额度 --plan-only`。系统会拒绝过早冻结材料，避免后续出现多个场景却无法补全映射。拒绝不保存部分快照，完成规划后可用原修订编号重试。


`attention` 现在也显示个人安装包 RSI 的待处理状态：等待材料时提示冻结入口，规划完成时给出沿原额度继续的命令，审查完成时提醒查看实际结论和对照结果。使用不带 `--source` 的 `attention` 查看这类独立修订；已归档、撤销、发布或无需修改的记录不重复列为修订待办。该查询不会启动模型或自动授予权限。


安装包RSI因派发额度耗尽而等待时，可明确增加总额：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai installed-skill-revision-budget 1 --expected-total 4 --total-limit 6
PYTHONPATH=src uv run --locked python -m personal_ai run-installed-skill-revision 1 --allow-model-revision --call-limit 4
```

第一条将总额从4调到6，重复相同请求不重复增加；第二条仍传原基础额度4。预算调整不自动续跑、不恢复撤销授权、不增加每日共享额度、不改变材料范围和三轮候选限制。先用 `skill-revision 1 --installed` 查看 `dispatch_budget`，服务使用独立目录或端口时，两条命令沿用对应的 `--state`、`--port`。


`skill-revision ID --installed` 的 `output_diagnostic` 在最近一次派发达到输出上限时显示阶段与已报告的推理用量。追加派发次数不能解决单次输出额度耗尽；先核对输出上限与推理控制，配置变化不能静默用于原冻结请求。

`skill-revision ID --installed` 的 `budget_history` 保存正式追加额度的历史。旧数据只有汇总而没有明细时，`unrecorded_additional_calls` 会单独标出这部分；不会补造旧追加记录。单项追加不替代每日共享额度，后者耗尽仍会等待。


对于缺少事前材料快照的旧安装包修订，可显式从原任务成功读取记录建立历史恢复契约：

```bash
PYTHONPATH=src uv run --locked python -m personal_ai recover-skill-revision-history 1 history.json --allow-historical-recovery
```

`history.json` 示例：

```json
{"sources":{"materials/report.md":{"message_id":16,"path":"/原授权绝对路径/report.md","sha256":"原完整正文的64位SHA256"}}}
```

服务核对原会话、工具call_id、成功状态、路径参数摘要和正文摘要，只接受无分页参数、未截断的单次文本读取，不从当前文件补内容。返回 `original` 和 `recovered` 编号；重复相同请求返回原回执。用 `skill-revision 新编号 --installed` 查看恢复标记、累计预算及旧记录关系。

恢复后仍须显式运行 `run-installed-skill-revision 新编号 --allow-model-revision --call-limit 原基础额度 --plan-only`，重新规划完整的原任务检查；原调用、三轮候选及追加额度继续累计。只支持原问题对照，不能追加相近题或作为独立留出，整个恢复周期不能预授权发布。仅原问题无法覆盖的场景保持未验，不删除要求强行通过。恢复不自动派发或恢复撤销授权，额度耗尽仍走正式预算追加入口。


### Skill 脚本执行（V4 开发中）

普通安装不执行脚本。需要时可给固定已安装 Skill 的任务明确授权：`runtime-authorize TASK_ID --capability shell.command --skill-scripts --expires-at 带时区的截止时间`；材料读取与写入能力按需另外授权。交互入口为 `/authorize bash scripts`。旧 `/authorize bash` 的范围保持不变，续期不扩大范围。

脚本使用已有 Node/Python 运行时和 Bubblewrap 隔离；Skill 包只读，不继承宿主网络或凭据。中间文件放在任务独立工作目录 `.skill-work/<任务编号>/`，待交付文件放入其中的 `deliverables/`。脚本成功结束后，该交付区会冻结为 `runtime_script_bundle` ZIP 产物，可用 `runtime-show TASK_ID` 查编号，再用 `runtime-export TASK_ID ARTIFACT_ID` 导出。文件数、大小及失败处理见上方「本地输出位置」。工作目录中的临时文件或失败调用留下的文件不等于已登记交付。

脚本产物登记和 ZIP 导出已有真实 CLI 验证；archify 原任务经反馈续接交付了 HTML，并核对导出文件摘要。该 HTML 已补充桌面浏览器渲染及部分交互验证；窄屏图表和控件仍有裁切，完整视觉验收及同条件脚本 RSI 仍未完成。当前脚本隔离仍只读挂载宿主系统库，不能据此声称运行环境已完整冻结；脚本 RSI 的 `replay_script_environment_unavailable` 门槛继续保留。Python 额外依赖和浏览器工具链不自动安装。

## 开源许可证

项目采用 [MIT 许可证](LICENSE)。随项目分发的第三方材料按其附带的许可证和版权声明使用。
