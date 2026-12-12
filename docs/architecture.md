# Personal AI 最终架构基线

本文规定 Personal AI 在 V4 及后续版本中逐步演进的代码组织方式。它不是把目录机械改成某个现有 Agent 的样子，而是吸收 Codex、Claude Code、Linger、Hermes Agent 和 Pi 中与本项目需求相符的职责边界。

本文说明模块职责、依赖方向和迁移顺序，包含后续版本的目标设计。当前用户入口与使用方式见 [README](../README.md)，已经完成的代码迁移见本文的「当前代码迁移映射」。

## 围绕用户委托组织工作

用户在总会话里说「帮我盯一下论文项目，每周给我一份进展」。Outpost 应能回答四个问题。盯哪件事？这次做到了哪里？需要我决定什么？结果在哪里？换入口或重启后，答案仍来自同一组记录。

下图是目标职责。已迁移项目交办和计划管理，建立可持久化的文字队列，并统一任务控制与重启接管流程。电脑端已汇总运行时待办与本地交付记录，项目跟进可按变化触发。成果反馈、项目记忆和 Skill 评测已分开处理。外部渠道的投递仍需单独验收。

```text
CLI / 微信 / 桌面 → 接收输入并固定来源与目标会话
                           ↓
         应用层判断 → 普通对话 / 新交办 / 续办 / 回答待办
                           ↓
已确认的计划 → 到期检查 → 项目工作 → Runtime 与 Pi → 成果版本
                            ↕             ↕              ↓
                       等待用户决定    权限与预算    交付记录与回执
                                                         ↓
                         后续适用任务 ← 验证与批准 ← 明确反馈
```

### 对象与生命周期

| 用户关心的事 | 谁负责 | 约束 |
| --- | --- | --- |
| 我在和谁聊、在哪个项目 | 会话与入口 | 入口各自保存当前选择。入队时固定目标、来源和可回复范围。主动聊天独立。共享会话不等于允许同步所有回复。 |
| 我交代了什么 | 应用层的项目工作 | 用现有任务编号追踪目标、项目、材料、验收条件和结果。普通聊天不必建工单。跨项目只带必要指令和获准材料，歧义交给用户选择。 |
| 什么时候再做 | 计划与调度 | 计划保存周期、授权、预算和交付约定。每次到期有独立的时间标识，续办原任务。重试保留原周期，不重复交付。 |
| 这次如何完成 | Runtime、工作流与 Policy | 区分用户输入、执行尝试和模型调用。工作流确定验收条件，Runtime 执行，Policy 每次校验。一次尝试可有多个模型回合。 |
| 还缺哪个决定 | 待办与审批 | 以原任务、具体请求、参数和时效核对。微信单次读取与电脑任务级授权分别处理。重连查原记录，失效后重新申请。 |
| 我拿到了什么 | 成果与交付 | 分开记录内容生成、审查、文件版本、投递结果和用户接受。发送不明不自动重发。补发固定版本无需重新生成。 |
| 下次怎么改 | 记忆、Skill 与 Harness | 这一次的意见留在任务里。明确偏好按作用域进入记忆。重复有效的方法进入 Skill 评测。符合条件的执行故障进入隔离修复。 |

这是一组业务含义，现有 Task、Attempt、Session、消息、计划和 Artifact 可以直接承载。先用已有编号关联，避免另建一套平行工单。一个项目可以有多个任务，计划也可以取消而保留已有成果。后台运行只改变用户是否需要留在前台，不能改变原任务的权限。

### 三种工作方式共用执行和交付

- 即时请求由应用层决定直接回答、选择项目或继续已有任务。客户端负责展示候选和收集确认。查询状态、切换会话、查看交付等确定性操作无需额外模型调用。
- 主动工作限于已确认的跟进、定时约定和明确交办的 Inbox 材料。跟进先比较授权材料，有变化再判断影响。重要变化合并提醒，普通进展留在原项目。收到文件仅登记。主动聊天不参与任务派发。
- 改进流程消费已有执行证据。按成果版本关联反馈，冻结对照条件，分别验证原任务和独立任务。沿用各类候选的发布审批与回滚规则，运行中的任务保持原版本。

### 按用户操作迁移

1. **项目交办和跟进计划**。应用层 `ProjectWork` 负责项目定位、候选查询、绑定一致性、转后台回执及计划管理。HTTP 负责请求校验和唤醒调度器。目录信任、真实执行和到期恢复沿用原有实现。验收同一项目经短名和绝对路径得到相同候选，计划可取消，回执写入异常不留下半次更新。
2. **跨端接续**。先统一输入归属与排队，再让各入口调用同一交办用例。保留显式补充当前轮的语义。验收两端交替输入、切换会话、重启和解绑，核对顺序、模型可见材料与回复对象。
3. **任务生命周期与恢复**。统一暂停、继续、取消、中断、服务启动与手动接管。验证停服保留暂停、拒绝已替代的执行会话、终止时保留电脑草稿。
4. **待办与交付**。从已保存状态生成当前需要行动的事项和交付历史。验收重复审批、过期、拒绝、原件被编辑及发送结果不明。后续桌面读取同一状态。
5. **主动跟进**。按计划窗口记录变化和证据，复用现有执行流程。验收无变化不调用模型，同一阻塞只提醒一次。
6. **记忆与改进**。关联用户反馈、成果版本和执行证据。验收项目隔离、独立任务退化时不发布、已发布版本可回滚。

以上顺序用于安排应用层迁移。下文的目录迁移顺序描述各层内部如何拆分。保留原 HTTP 与 CLI 契约，按用例切换，首批可通过回退代码恢复，无需转换数据库。

### 文字排队与续办

一条输入以接收时的任务和执行会话为目标。电脑端 `/queue add` 主动选择在本机排队，`/queue` 可以查看状态，`/queue undo` 只允许取回尚未处理的本机文字。普通会话原有的即时补充和终端草稿保留原行为。附件、目录授权和命令继续单独处理。

1. `SessionInputs` 在 SQLite 写事务内分配顺序。电脑输入用请求编号和内容摘要去重。其他入口在保存原消息的事务中占位，队列只保存引用。连接器负责绑定有效性、控制指令、撤销占位和回复对象。
2. 调度器每轮只取各任务的队首。前一轮完成后，`RuntimeService` 复用原有模型校验与续办路径。排队不增加权限或预算。有排队消息时，直接追问不能插队，定时跟进让出执行机会，切换模型要先处理队列。
3. 保存用户消息与确认队首在同一事务内完成。受理时清除队列正文，后续恢复以已有 Runtime 记录为准。已受理仅表示进入执行流程，结果仍以任务记录为准。已取回的请求也保留编号，重试同一请求不会重新执行。
4. 任务暂停、等待用户或尚在运行时保留队列。上一轮失败、会话不匹配、模型校验失败或额度不足时，电脑端待发文字转为可取回的草稿。不同任务独立推进。删除会话时通过外键清理对应队列记录。

正式发布的核心只依赖本机队列协议。接入外部渠道时，应追加切换会话、解绑、重复投递及重启测试，单独核对接收端结果。回退到不支持队列的版本前先取回待发消息，避免再次升级时把遗留输入当作新任务。

### 任务生命周期与恢复

例如，用户暂停了整理周报的任务，随后退出服务。下次打开时，用户可以接管原会话，检查材料和剩余额度，再决定是否继续。系统保留任务编号和已用额度。

| 动作 | 处理方式 | 电脑上还在排队的文字 |
| --- | --- | --- |
| 暂停 | 在执行检查点等待。已发出的操作可能仍会完成。停服时仍处于暂停的任务保留状态 | 继续等待 |
| 接管 | 检查未完成的调用、当前执行会话、权限及配置。暂停的任务接管后仍暂停 | 等前一轮完成 |
| 继续 | 复用原任务与原执行尝试。逐轮复验还需核对来源、输入、材料、授权和预算 | 前一轮完成后按序处理 |
| 中断或取消 | 分别保留用户中断和取消原因。有外部操作结果不明时先等用户核对 | 确定停止后转为草稿，可用 `/queue undo <编号>` 取回 |
| 重试 | 按已有资格检查建立新的执行尝试。旧执行会话无法控制或完成新尝试 | 旧草稿不会随重试自动发送 |

`TaskLifecycle` 负责控制请求和启动接管。`RuntimeService` 管理内存中的执行、暂停和清理。`RuntimeStore` 核对当前执行会话，在同一事务内写入任务、会话、尝试、相关队列变化及事件。接管时在模型检查之后再次核对状态，额度收紧和接管事件一起提交。HTTP 保留原路由与错误格式。

允许自动恢复的后台项目和已授权的待派发建议沿用原范围。普通前台运行任务仍按既有停服规则处理。服务重启不代表用户重新授权，结果不明的写操作不能直接重发。

### 任务待办与本地交付

`TaskDecisions` 为 `GET /runtime/todo` 和未筛选来源的 `/attention` 提供同一份运行时待办。后台工具首次授权、覆盖审批、结果不明和接管沿用原查询。联网请求仅在当前执行仍等待答复时出现，清单不含网址和查询正文。查看清单不会授权。处理时仍需打开对应任务，原审批接口重新核对任务、请求编号和权限。过期或已处理的请求返回冲突。技能、研究和周报等其他事项仍由原 `/attention` 展示。

`GET /runtime/deliveries` 按成果编号倒序分页，`before` 为上一页最后一项的编号。读取未归档、未删除任务的成果，排除编辑前备份。一次查询在同一数据库快照内关联审查、接受和保存事件，不读文件正文。已审查仅表示有审查记录。接受第一稿后生成第二稿，新稿仍需单独接受。

保存失败与文件冲突从同一组归档事件还原，原任务详情和待办使用同一判断。重复失败只显示一次，同一次冲突处理可解除多个相关版本的待办。目录级失败只标记任务。已保存表示曾成功保存，不能据此判断文件现在是否存在或对方是否收到。外部发送回执由渠道保留，结果不明时不得自动重发。

### 按变化跟进项目

`ProjectFollowup` 负责决定何时续办。`ProjectWork` 继续管理用户确认的计划，`RuntimeService` 仍负责执行和重启接管。沿用原任务、原会话和每轮最多 3 次模型调用的上限。一个会话只有一个计划，重新设置会替换原计划并重新建立基线。

| 用户的约定 | 到期后如何处理 |
| --- | --- |
| `/periodic 1800 6` | 沿用原定时行为，超过原补跑窗口的期次记为跳过 |
| `/periodic watch 1800 6` | 第一次到期建立基线，随后比较同项目任务状态、最新成果编号与项目工作规则 |
| `/periodic watch 1800 6 plan.md "验收 记录.md"` | 再比较指定文本文件的内容摘要。相同内容即使修改时间变了也不调用模型 |

创建接口可选字段 `watch_files`。省略时按原周期执行，空列表表示只跟进项目状态。最多指定 12 个项目相对路径，每个文件限 256 KiB 的 UTF-8 文本。计划不授予工具权限。检查前核对当前授权和文件策略，不递归扫描目录，逐级拒绝符号链接。对比记录保存文件名和摘要，不复制文件正文。任务范围取同目录编号最新的 20 个其他可见任务，排除仍有计划的任务，避免计划相互触发。

每个到期窗口消耗一次检查次数。未变化或无法核对时保留上次成功基线。停机期间错过的多期合并成一次对比，等待已开始的执行和排队输入先处理。领取窗口、写入证据、追加续办输入在同一事务完成，改期和取消会使旧检查失效。仅使用对应轮次成功结束的记录作为下一次基线。

首次已有的阻塞写入简报。后续项目任务新受阻、失败、等待确认或从其他状态变为完成时，合并为一条提醒。检查本身受阻时，`/todo` 保留原因，同一原因持续存在只提醒一次。终端总会话和已启用的桌面通知共享领取记录。领取代表已排队，无法保证客户端实际展示。普通文件变化只生成简报。正文里的里程碑、结论反转与自动结案仍需独立验收。

### 反馈、项目记忆与能力改进

用户说「第二段太长」时，系统需要知道这条意见针对哪一稿、要保留多久、是否允许用于后续任务。电脑端提供下列明确入口。查询和记录本次意见、确认偏好都不调用模型。

| 用户操作 | 保存位置与后续影响 |
| --- | --- |
| `/accept 8` | 沿用既有成果接受流程。接受只针对这一版，已授权的观察记录可关联接受结果 |
| `/feedback 8 第二段只留结论` | `runtime_artifact_notes` 按成果编号保存本机意见，相同内容重复提交只存一次。`/deliveries` 只显示条数。删除会话一并删除意见 |
| `/prefer 8 summary 摘要先给结论` | 明确确认后，偏好和来源编号一起写入。仅已绑定来源与项目的周报、研究任务可用。删除会话后偏好仍由记忆管理入口维护 |
| `/learn <长期要求>` | 用户另行提交给 Skill 修订的要求。周报关联原稿时固定任务、执行尝试、会话、成果编号、版本、Skill 版本和正文摘要。个人安装包保留原有来源与加载版本检查 |

`TaskLearning` 核对成果所属任务和执行轮次。意见正文不进入消息、接受记录、记忆或修订输入。偏好不能由客户端指定其他项目或改成全局作用域。来源回执不复制偏好正文。`ProjectMemory` 根据来源、项目摘要和所选模型检查执行与共享授权。新偏好可以影响后续获准任务，当前任务仍用启动时冻结的记忆编号。撤销共享后，重新核对授权不会用新记忆替代旧快照。

`evaluation/release_gate.py` 汇总盲评质量规则。普通 Skill 与个人安装包共用同一套逐例判定，安装包还须提供整包证据。至少两例历史回归、两例独立留出，候选须通过独立审查和安全检查。任何一例专业错误或实质返工增加都会阻止发布，至少一例独立留出的实质返工要减少。评分、版本或盲评映射不完整时不能放行。质量检查通过后仍执行各自的审批、发布和回滚流程。Harness 修复继续从原执行证据进入隔离复验。

## 设计原则

### 1. 一个 Core，多种入口

CLI、FastAPI、本地后台调度和未来前端都只负责接收输入、查询状态和展示结果。任务状态、Runtime、权限、Skill、评测和恢复由同一套 Python Core 负责。

这借鉴了 Codex 的长期运行 Core 与薄客户端思路，但不复制 Codex 的会话协议或客户端功能。Personal AI 仍然是单机、单用户、SQLite 和 Pi 适配器架构。

### 2. 控制平面和执行平面分离

```text
接口层
  -> 应用服务
    -> 业务工作流
      -> Runtime / Agent Role
        -> Policy
          -> Capability Adapter
            -> Pi / MCP / 本地能力
```

- 控制平面：Task、Attempt、授权、预算、审批、恢复、Skill 版本和用户反馈。
- 执行平面：模型回合、上下文构造、工具调用和结果接收。
- 模型只能提出动作，不能自行授权、发布 Skill、修改评分器或扩大任务范围。

### 3. 相邻能力一起设计

研究某个功能时，必须同时检查同一机制下的相邻能力。例如研究上下文压缩时，还要检查工具结果、旧中间状态、元数据、事件和可回溯引用的压缩方式；研究后台任务时，还要检查取消、暂停、恢复、确认和资源释放。

不能只复制一个孤立功能。每项重要设计都要记录采用、拒绝和原因，避免把某个 Agent 的局部实现误认为适合本项目的完整方案。

### 4. 一个主 Skill 承载完整 SOP

Skill 是按需加载的任务工作流，不是权限声明，也不是把一个流程拆成大量微型规则。一个任务类型使用一个主 Skill，必要的参考资料作为资源；工具权限、预算和安全规则由 Policy 独立管理。

### 5. 原始记录和模型视图分离

SQLite 中的输入、消息、工具结果和事件是审计记录，不能因为上下文压缩而被覆盖。Runtime 可以为模型构造压缩视图，但必须记录压缩事件、保留必要摘要和原始引用。

## 最终目录

目标目录如下。迁移期间可以暂时保留旧路径，但新功能不得继续扩大旧模块的职责。

```text
src/personal_ai/
├── domain/                    # 不依赖数据库、模型或网络的领域对象
│   ├── task.py                # Task、Attempt 和状态转换
│   ├── session.py             # Session、Message
│   ├── calls.py               # ModelCall、ToolCall、ToolResult
│   ├── artifacts.py           # 产物引用和版本
│   └── events.py              # 领域事件类型
│
├── application/               # 面向用例的服务编排
│   ├── task_service.py
│   ├── runtime_service.py
│   ├── intake.py              # 输入接收
│   ├── feedback_service.py
│   ├── evaluation_service.py
│   └── repair_service.py
│
├── runtime/                   # 共享的 Agent 执行内核
│   ├── engine.py              # Agent Loop
│   ├── turn.py                # 单次模型回合和 Model Call 持久化边界
│   ├── context/
│   │   ├── builder.py         # 模型可见上下文
│   │   ├── compactor.py       # 消息和工具结果压缩
│   │   ├── limits.py          # 上下文和输出预算
│   │   └── provenance.py      # 上下文来源
│   ├── recovery.py            # 持久化任务恢复计划和重启接管
│   └── contracts.py           # Runtime 接口
│
├── agents/                    # 角色配置和角色用例，不复制 Agent Loop
│   ├── executor.py
│   ├── reviewer.py
│   ├── experience.py
│   ├── repair.py
│   └── coordinator.py
│
├── policy/                    # 执行前判断，不执行工具
│   ├── permissions.py         # Capability 授权
│   ├── budget.py              # 模型和工具预算
│   ├── approvals.py           # 用户确认
│   ├── tool_review.py         # 参数、路径和风险审查
│   └── risk.py
│
├── capabilities/              # 工具注册、schema、网关和外部能力
│   ├── registry.py
│   ├── schemas.py
│   ├── gateway.py
│   ├── pi/
│   │   ├── native_tools.py
│   │   └── tool_bridge.py
│   └── mcp/
│       ├── adapter.py
│       └── registry.py
│
├── skills/                    # Skill 加载、匹配、版本和候选发布
│   ├── loader.py
│   ├── matcher.py
│   ├── registry.py
│   ├── snapshots.py
│   ├── proposals.py
│   └── builtins/
│
├── personalization/           # Persona、记忆和用户习惯
│   ├── persona.py
│   ├── memory.py
│   └── preferences.py
│
├── knowledge/                 # Wiki、来源和检索
│   ├── wiki.py
│   ├── sources.py
│   └── retrieval.py
│
├── workflows/                 # 业务类型的差异
│   ├── research/
│   └── weekly/
│
├── evaluation/                # 盲评、评分、审批和发布门禁
│   ├── runner.py
│   ├── scoring.py
│   └── approval.py
│
├── artifacts/                 # 文件产物导出
│   └── exports.py
│
├── persistence/               # SQLite、迁移、Repository 和事件存储
│   ├── database.py
│   ├── migrations/
│   ├── repositories/
│   │   └── runtime.py         # RuntimeStore
│   └── event_store.py
│
├── adapters/                  # Pi、模型和进程适配器
│   ├── pi/
│   └── model/
│
├── interfaces/                # 用户入口，不直接访问数据库
│   ├── cli/
│   ├── http/
│   └── schemas.py
│
└── observability/             # 用量、诊断、结构化日志和事件查询
    ├── usage.py
    ├── diagnostics.py
    └── logging.py
```

`src/pi/` 继续保持薄 TypeScript 适配层，只负责调用 Pi 官方 API、扩展事件和工具桥接，不把业务状态机搬到 TypeScript。Runtime Pi 入口复用同一进程内 `RpcClient` Session 处理一个 Task 的连续回合；Task 重启或服务重启后重新建立进程，并依靠 Personal AI 持久化消息恢复上下文。

Runtime 任务提交已支持显式 `skill_scope + skill_version`：Application 通过 Skill Registry 校验当前有效版本，创建 Task 后将 Skill 文本作为会话系统消息固化；Skill 依赖和工具权限仍由独立 Registry/Policy 管理。

## 模块职责和禁止依赖

| 模块 | 负责 | 不负责 |
| --- | --- | --- |
| `domain` | 领域对象、状态和不变量 | 数据库、模型、HTTP、文件副作用 |
| `application` | 编排一个完整用例 | 具体工具实现和 Prompt 细节 |
| `runtime` | 模型回合、上下文、恢复和工具循环 | 授予权限、发布 Skill、直接决定业务验收 |
| `agents` | 角色的 Skill、上下文和交接 | 复制 Runtime、绕过 Policy |
| `policy` | 授权、预算、风险、参数审查和确认 | 执行工具、生成业务产物 |
| `capabilities` | 工具 schema、注册和适配器 | 自行扩大任务权限 |
| `skills` | 读取、匹配、冻结、评测和发布 Skill | 赋予工具权限 |
| `workflows` | 周报、技术研读等任务差异 | 直接管理 HTTP 或 SQLite 连接 |
| `persistence` | 数据库、迁移、查询和事件保存 | 业务判断和模型调用 |
| `interfaces` | 解析请求、调用应用服务、展示结果 | 直接读写数据库 |
| `adapters` | 外部模型、Pi 和进程通信 | 改变任务状态机或授权边界 |

依赖方向应保持为：

```text
interfaces -> application -> workflows / agents -> runtime -> policy -> capabilities -> adapters
                                      \-> skills / personalization / knowledge
application / runtime -> persistence interfaces
```

领域对象不反向依赖这些基础设施。测试替身通过接口注入，不在生产代码中判断“当前是不是测试”。

## 当前代码迁移映射

| 当前路径 | 目标位置 | 迁移策略 |
| --- | --- | --- |
| `runtime/loop.py` | `runtime/engine.py` | AgentLoop 已迁移；旧文件已删除 |
| `runtime/context.py` | `runtime/context/` | 已迁移到上下文包；原始消息仍由 Persistence 提供 |
| `runtime/contracts.py` | `domain/session.py`、`domain/calls.py`、`runtime/contracts.py` | 领域契约已拆分，Runtime 保留面向执行层的导出 |
| `runtime/session.py` | `persistence/repositories/runtime.py` | RuntimeStore 已迁移；旧文件已删除 |
| `runtime/service.py` | `application/runtime_service.py` | RuntimeService 已迁移；Runtime 包只做惰性导出 |
| `runtime/pi.py` | `adapters/pi/model.py`、`adapters/pi/runner.py` | Pi 模型和进程适配器已迁移；旧文件已删除 |
| `policy/review.py` | `policy/permissions.py`、`policy/tool_review.py`、`policy/budget.py` | 授权、静态审查和持久化预算已拆开；旧混合文件已删除 |
| `tools/registry.py` | `capabilities/registry.py` | 已迁移；旧 `tools` 目录已删除 |
| `orchestration/api.py` | `interfaces/http/`、`application/`、`workflows/` | HTTP 路由、任务编排和 Workflow 已迁移；旧目录已删除 |
| `experience.py`、HTTP 内联修复编排 | `agents/experience.py`、`application/repair_service.py` | 经验角色负责补丁生成与校验，应用服务负责候选修复记录和入库 |
| `memory.py`、`persona.py` | `personalization/` | 已迁移；旧顶层文件已删除 |
| `wiki.py` | `knowledge/wiki.py` | 保持 Markdown Wiki 文件格式和来源引用 |
| `evaluation.py` | `evaluation/` | 保持 V2/V3 评测数据格式和盲评边界 |
| `skills/<内置版本>/SKILL.md` | `skills/builtins/<内置版本>/SKILL.md` | 只移动源码；版本 ID、内容和状态目录不变 |
| `storage/store.py` | `persistence/database.py` | SQLite Store 已迁移；Repository 进一步拆分留待后续切片 |

旧顶层转发文件、`orchestration/`、`storage/` 和 `tools/` 目录已删除。当前不再维护两套实现；新代码必须直接依赖目标目录。`artifacts/exports.py`、`application/intake.py` 和 `persistence/repositories/runtime.py` 分别承担产物导出、输入接收和 Runtime 持久化职责，不作为兼容层。

## 配置和规则的边界

### Codex 开发规则

根目录和子目录的 `AGENTS.md` 面向 Codex 等开发 Agent，描述如何修改代码、运行测试、遵守需求和研究外部 Agent。它不是 Personal AI 运行时的 Persona，也不作为用户任务的模型提示词。

### Personal AI 运行配置

Personal AI 的状态、SQLite、Pi 配置、凭据引用、Skill 活跃版本和运行产物继续放在私有状态目录，例如 `$HOME/personal-ai-data` 或 CLI 的 `--state` 路径。它们不放进 `docs/`，也不与 `AGENTS.md` 混用。

### 模型可见控制内容

模型提示词按优先级由 Runtime 组装：系统安全规则 → 当前用户指令 → 任务 Skill 与专业标准 → 项目约束 → Persona → 适用的历史偏好。Skill、Persona、Memory、Wiki 和工具说明分别加载，不能拼成不可审计的大字符串后再保存。

### 生命周期 Hook

Hook 是确定性程序边界，不是模型建议。Runtime 已提供可注入的 `RuntimeHooks`，默认为空实现，不改变既有事件持久化；当前统一使用以下事件接口：

- `before_model_call` / `after_model_call`
- `before_tool_call` / `after_tool_call`
- `before_compact` / `after_compact`
- `task_paused` / `task_resumed` / `task_finished`
- `artifact_written`

Hook 只观察或执行已确定的边界逻辑，不授予能力、不替代 Policy，也不把原始内容复制到新的长期存储中。

工具前 Hook 必须在 Policy 之后、真实执行之前完成；压缩 Hook 只改变模型视图，不覆盖原始记录。

## 迁移顺序

### 阶段 0：冻结边界

保留现有 V1–V4 需求、测试和公共入口，记录新目录与旧路径的映射。此阶段不创建空模块，不改变运行逻辑。

### 阶段 1：抽取领域和持久化接口

先建立 Task、Attempt、Session、ModelCall、ToolCall、Artifact 和 Event 的窄接口，再把 `RuntimeStore` 的查询写入 Repository。当前已增加独立 `runtime_attempts` 记录，Session 通过 `attempt_id` 关联 Attempt；受限 `runtime-retry` 可创建新 Attempt，旧 Runtime 数据库打开时会增量补齐 Attempt，不覆盖历史 Session。Model Call 和 Tool Call 继续保留参数键和摘要哈希而不是完整参数；`domain/session.py`、`domain/calls.py` 和 `runtime/contracts.py` 已完成首批契约拆分。数据库采用增量迁移，旧表和旧 CLI 保持可读；SQLite 主 Store 已迁移到 `persistence/database.py`。

### 阶段 2：拆 Runtime

把上下文构造、消息压缩、工具结果压缩、模型回合和恢复拆为独立组件。当前 `runtime/context/` 已按 `builder.py`、`limits.py`、`provenance.py` 和 `compactor.py` 分开，`runtime/turn.py` 负责一次模型调用及其 Model Call 持久化边界，`runtime/recovery.py` 负责判断持久化 Task 是否可接管并生成恢复计划；原始消息仍由 Persistence 提供，模型只使用独立视图。当前已先接入任务级持久化工具预算：RuntimeStore 提供 SQLite 原子计数，Policy 通过预算接口预留额度，确保暂停、恢复和重启不会重置计数。RuntimeStore 已迁入 `persistence/repositories/runtime.py`；Policy 的静态审查和预算进一步拆分仍待后续切片完成。

### 阶段 3：拆 Policy 和 Capability

分离授权、预算、参数审查、风险和用户确认；再把 Pi 原生工具桥从 Runtime 移到 Capability Adapter。Policy 拒绝和 schema 拒绝保持不同事件和计数语义。

### 阶段 4：拆角色和工作流

将执行、审查、经验、修复角色和周报、技术研读工作流迁出大文件。当前执行提示词契约已迁移到 `agents/executor.py`，审查角色位于 `agents/reviewer.py`，工单执行编排已迁移到 `application/task_service.py`，Pi 适配器不再承载这两部分业务流程；角色共享 Runtime，不共享不应共享的权限和评测上下文。周报和技术研读已分别拥有 `WorkflowSpec`，`workflows.Workflow` 负责把规格、Wiki、上下文选择和接收配置绑定成工作流对象，入口层不再直接拼装这些规则。

### 阶段 5：拆入口和观测

将 FastAPI 和 CLI 变成薄入口，统一通过 Application Service 访问；FastAPI 已迁移到 `interfaces/http/api.py`，SQLite 诊断、备份和恢复已迁移到 `observability/diagnostics.py`。Runtime 用量摘要由 `observability/usage.py` 统一提供，`interfaces/cli/status.py` 提供不访问供应商的紧凑状态栏，CLI 通过 `runtime-status ID` 查询；上下文状态使用 Runtime 实际模型视图的字符预算，账户余额和缺少预算时明确显示未知或不可查询。

### 阶段 6：后续能力

项目级和任务级 Persona 绑定已接入 `personalization/persona.py`：绑定只引用不可变版本，Runtime 按 `global → project → task` 解析并在任务会话创建时固化提示；更高质量的上下文摘要仍待后续切片。本地 MCP 的最小适配器已放入 `capabilities/mcp/`，并通过共享 ToolRegistry、PermissionBroker、PolicyReview 和 Gateway 做了离线验证；Runtime 最终回复的 Artifact 引用已持久化到 `runtime_artifacts`，完整业务产物、版本发布和外部交付仍需后续切片；远程 MCP、插件市场和外部自主操作仍不属于当前版本目标。

每个阶段都必须运行 V1–V3 回归、Runtime 并发/取消/恢复测试、Pi 适配器测试和相关真实流程；目录迁移通过不等于真实周报或真实模型质量验收通过。

## 测试组织

目标测试目录为：

```text
tests/
├── unit/                       # 领域、Policy、Context、Skill 等纯逻辑
├── runtime/                    # Runtime 回合、压缩、恢复、并发
├── integration/                # SQLite、Application、Pi 桥接
├── workflows/                  # 技术研读和周报流程
├── acceptance/                 # 真实流程和人工验收材料，不冒充单元测试
└── pi/                         # TypeScript 适配层
```

自动化测试已按职责归入上述目录；依赖同一套工单与评测夹具的测试集中在 `tests/workflows/`。真实业务验收记录由运行者在本地保管。

## 不采用的组织方式

- 不建立多个各自实现模型循环的 Agent 子系统。
- 不把所有功能改成独立微服务或引入消息队列。
- 不为模仿 Claude Code/Codex 引入插件市场、自动安装 Server 或远程 MCP。
- 不把 `AGENTS.md`、Persona、Skill 和系统安全规则合并为同一种配置文件。
- 不用目录数量或类数量衡量架构完成度；最终标准是职责边界、可恢复性、权限审查和真实流程证据。
