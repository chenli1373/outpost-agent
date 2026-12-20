# Outpost 全模块 Agent Loop 迁移计划

2026-12-20 · 架构迁移计划 · 未完成前不得宣称全部迁移

## 1. 目标与边界

Outpost 的所有模型参与模块统一使用同一套应用层 Agent Loop。CLI、桌面端、微信、工作台以及后台模块只允许通过统一执行服务发起模型回合；模块之间只差异化声明工具、权限、输入范围、输出结构和是否允许副作用，不再各自实现一套模型调用、意图判断、审批或失败处理。

统一链路：

```text
入口或后台模块
  → AgentProfile / AgentRequest
  → AgentExecutionService
  → PiModelAdapter
  → AgentLoop
  → ToolRegistry
  → PermissionBroker / PolicyReview
  → RuntimeHooks / RuntimeStore
  → 结构化 AgentResult
```

本计划不做旧逻辑兼容。迁移完成后：

- 删除旧意图识别、旧路由、旧菜单和旧字段；
- 删除业务模块对底层模型调用函数的直接依赖；
- 删除只验证旧协议的测试与夹具；
- 删除旧 API、旧数据库字段的运行时读写和旧启动入口；
- 不保留“新旧协议并行一段时间”的兼容层。

## 2. 完成判定

只有同时满足以下条件，才算“全模块迁移完成”：

1. 用户入口和后台模型模块都经由统一 `AgentExecutionService` 执行；
2. 每次模型回合都有 Runtime 生命周期、用量、取消、失败和审计记录；
3. 所有工具都经过 `ToolRegistry`、权限和策略检查；
4. 交接、工作控制、审批、产物和交付都有统一结构化结果；
5. 业务模块不再直接导入或调用旧的底层模型调用入口；
6. 旧字段、旧 API、旧模型 prompt、旧测试和旧缓存全部清理；
7. CLI、桌面端、微信和后台模块的真实链路验证通过；
8. 运行中的启动脚本能确认使用当前 `main` 提交，而不是旧工作树或旧缓存。

## 3. 固定迁移顺序

### 阶段 0：基线与范围冻结

先建立迁移清单和静态扫描基线，不修改业务行为。

检查范围：

- 所有 `PiRunner`、`authorized_call`、`measured_call` 直接调用；
- 所有 `AgentLoop`、`PiModelAdapter`、`ToolRegistry` 和 Runtime 入口；
- 所有旧字段和旧协议：`work_question`、`work_answer`、`work_route`、`work_link`、`WorkLink`、`ConversationToolBridge` 等；
- 所有 API、CLI、桌面桥接、微信适配器和后台任务；
- 所有旧测试、旧夹具、`__pycache__` 和本地启动脚本。

进入下一阶段前：形成模块清单、调用关系和删除清单；不得把旧测试通过当成迁移完成。

### 阶段 1：统一 Agent 基础设施

建设并固定公共接口：

- `AgentProfile`：模块名称、输入范围、工具集合、能力集合、副作用等级、审批要求、输出 schema、Runtime 生命周期；
- `AgentRequest`：原始输入、入口、会话/任务范围、材料引用、权限快照、模型和预算；
- `AgentResult`：正文、结构化结果、工具事件、审批状态、用量、失败分类和证据引用；
- `AgentExecutionService`：统一创建短生命周期或持久 Runtime、初始化 Pi、运行 AgentLoop、保存结果和清理；
- 统一异常、取消、上下文超限、提供商失败、未知副作用和幂等处理。

这一阶段必须使用正式的 `PiModelAdapter`，不能用直接 `runner.run` 的简化替代品冒充 AgentLoop。短生命周期 Runtime 只作为实现细节，不得产生用户可见的持久任务。

### 阶段 2：工具、权限与联网链路

依次完成以下能力的统一接入：

1. **本地 `read`**
   - ToolRegistry 注册；
   - PermissionBroker 授权；
   - PolicyReview 根目录和敏感路径检查；
   - 工具结果、偏移、截断和失败写入 Runtime；
   - 模型只能依据真实工具结果回答。

2. **受限 `bash`**
   - 统一命令审核、沙箱和工作目录；
   - 禁止入口层直接执行 shell；
   - 记录命令摘要、审批、结果和失败；
   - 失败不得污染后续回合。

3. **联网搜索与网页读取**
   - 统一 `NetworkGateway`、审批、执行、来源和证据记录；
   - 删除主会话或入口直接调用联网网关的绕过路径；
   - 微信和桌面只展示短状态，完整证据保存在 Runtime；
   - 未授权、失败和结果未知必须分别处理。

4. **Skill Loader / MCP**
   - Skill 和 MCP 工具必须经过统一 ToolRegistry、权限和 Runtime 身份记录；
   - 不能因工具来自 Skill 或 MCP 而绕过主模型回合的权限边界。

进入下一阶段前：至少证明 `read`、`bash`、联网工具在 CLI、桌面端、微信三入口走同一套审批和审计链。

### 阶段 3：主会话、工作台与三入口协议

这一阶段保持当前方向并补齐闭环：

1. 主会话普通聊天、即时工具和持久工作委托使用同一 Agent Loop；
2. 工作台只负责状态、候选、预览、确认和执行，不再拥有第二套自然语言意图协议；
3. `delegate_work` 统一产生交接对象；
4. `manage_work` 统一表达查看、汇总、暂停、继续、重试、取消、补充和设为当前；
5. 后端负责目标定位、版本核验、权限、预算和确认；
6. 交接确认后才创建 Runtime task、project binding 和任务回执；
7. CLI、桌面端、微信共用同一 `handoff`、`request_id`、`decision_id`、`target` 协议；
8. 即时操作不创建用户可见持久任务；
9. 重复请求、并发确认和迟到回复按幂等协议处理。

交接闭环必须验证：

```text
delegate_work
  → handoff draft
  → 用户确认
  → Runtime task
  → project/session binding
  → work receipt
```

### 阶段 4：文件、文档、Office、PDF 与产物

按以下顺序迁移：

1. `document_routing`：只判断 `OFFICE / VISUAL / READ / HOLD`，使用固定输出 schema；
2. 文档读取、生成和改写；
3. Office 处理；
4. PDF 处理；
5. 表格和幻灯片处理；
6. Artifact Store；
7. 产物版本、证据和本地保存；
8. Delivery 交付与渠道回执。

每个模块都必须声明自己的 AgentProfile：

- 允许的工具；
- 读写范围；
- 是否允许联网；
- 是否需要用户确认；
- 输出格式；
- 事实和证据要求。

HTTP 路由不得再负责 prompt 拼装、模型选择、预算判断、结果解析或模型重试。

### 阶段 5：审批与 Runtime 观察

依次迁移：

1. `approval_review`；
2. `observation_service` 中的 Runtime artifact review；
3. Runtime classification；
4. Runtime file review；
5. 审批证据和 `ConfirmationResolution`；
6. 观察结果登记。

要求：

- 审核 Agent 不能批准自己；
- 审核没有执行权限；
- 审核输入和主会话上下文隔离；
- 文件和观察材料只能使用已登记、已授权的范围；
- 结果必须关联 artifact、tool record、evidence 和模型调用；
- 观察和分类不能直接等同于用户确认或任务完成。

### 阶段 6：修复、RSI、Skill 与 Package Revision

依次迁移：

1. `repair_service`；
2. `harness_repair`；
3. RSI 诊断；
4. RSI 修复提议；
5. 隔离重放和验证；
6. 应用与回滚；
7. `skill_revision_service`；
8. `package_revision_service`。

统一链路：

```text
失败证据
  → AgentLoop 诊断
  → 结构化修复提议
  → 审批
  → 隔离执行
  → 验证
  → 产生差异证据
  → 应用或回滚
```

修复 Agent 不得直接修改生产文件、Skill 或公共包，不得把模型输出直接当成已验证修复，不得在未知副作用后自动重放。

### 阶段 7：Ticket、Observation Extraction 与后台任务

迁移 HTTP 中的：

- `ticket`；
- `observation_extraction`；
- `repair`；
- 其他 API 层直接发起的模型任务。

API 只接收和校验请求，随后交给 Application Service 和 AgentExecutionService。模型选择、prompt、预算、解析、失败和审计不得继续留在 HTTP handler 中。

### 阶段 8：工作记忆与自动摘要

迁移 `work_dreams`：

- 只读取指定工作会话；
- 只使用用户确认的材料；
- 增量生成摘要；
- 逐条验证来源；
- 保留版本和历史；
- 失败不覆盖旧摘要；
- 不能把助手建议当成用户事实，不能把计划写成完成状态。

### 阶段 9：交付与渠道

统一 Artifact、DeliveryAttempt 和渠道适配接口：

- 本地保存是默认交付基础；
- CLI、桌面通知、微信调用同一交付记录；
- 任务完成、产物就绪、消息送达分别判定；
- `failed`、`unknown`、`not_delivered`、`cancelled` 不得混用；
- 渠道失败不影响本地产物和其他渠道；
- 重发必须核对产物、权限、预算和幂等键；
- 不得通过重新生成同名文件掩盖重复执行。

### 阶段 10：删除旧逻辑、旧 API、旧测试和旧缓存

迁移完成后一次性清理：

- 旧意图识别和旧工作路由；
- 旧 `work_*` 字段；
- `ConversationToolBridge` 和旧桥接入口；
- `/main-conversation/work-link`、`work_route_reply_id`、`WorkLink`、`link_input`；
- 旧微信编号菜单和选择协议；
- 旧模型 JSON 意图 prompt；
- 只验证旧协议的测试和夹具；
- `src/**/__pycache__`、`tests/**/__pycache__` 和旧 `.pyc`；
- 旧启动脚本、旧工作树和旧运行目录引用。

旧测试不做兼容保留。能表达当前产品行为的测试改写为 AgentLoop、工具、审批、交接和 Runtime 验收测试；只表达旧协议的测试直接删除。

### 阶段 11：全量验证与发布

验证顺序：

1. 静态扫描旧符号、旧入口和旧字段；
2. Python、TypeScript、数据库和迁移检查；
3. 工具权限和审批回归；
4. AgentLoop 生命周期回归；
5. 并发、幂等、失败、取消、恢复和上下文超限回归；
6. CLI、桌面端、微信三入口真实模型链路；
7. 后台文档、Office/PDF、审批、观察、修复、Skill、摘要、Artifact、Delivery 和 RSI 链路；
8. 核对运行实例实际使用的 Git commit；
9. 只提交正式产品代码到 `main`；
10. 前端界面改动只在 `frontend-design` 验收和提交，不混入后端提交。

## 4. 迁移模块总表

| 顺序 | 模块 | 统一入口 | 是否允许持久 Runtime | 主要验收 |
| --- | --- | --- | --- | --- |
| 0 | 基线扫描 | Agent Profile 清单 | 否 | 范围冻结 |
| 1 | Agent 基础设施 | AgentExecutionService | 视请求 | 生命周期、失败、用量 |
| 2 | read | ToolRegistry | 由上层决定 | 越权、失败、证据 |
| 3 | bash | ToolRegistry | 由上层决定 | 审批、沙箱、副作用 |
| 4 | 联网搜索/网页读取 | NetworkGateway | 由上层决定 | 审批、来源、失败 |
| 5 | Skill/MCP | ToolRegistry | 由上层决定 | 身份、权限、审计 |
| 6 | 主会话 | AgentExecutionService | 即时短生命周期或交接任务 | 三入口一致 |
| 7 | 工作台 | AgentExecutionService | 只在确认后持久化 | manage_work、handoff |
| 8 | delegate_work | AgentExecutionService | 确认后是 | 交接闭环 |
| 9 | manage_work | AgentExecutionService | 控制已有任务 | revision、幂等 |
| 10 | document_routing | DocumentRoutingProfile | 否 | 固定 verdict |
| 11 | 文档生成/改写 | DocumentProfile | 是/按任务 | 产物和证据 |
| 12 | Office/PDF | Office/PdfProfile | 是/按任务 | 本地权限、版本 |
| 13 | Artifact Store | ArtifactProfile | 否 | 版本、校验、引用 |
| 14 | Delivery | DeliveryProfile | 否 | 渠道状态和回执 |
| 15 | approval_review | ApprovalProfile | 否 | 审核不可自批 |
| 16 | observation_service | ObservationProfile | 否 | 材料范围、证据 |
| 17 | repair_service | RepairProfile | 否 | 提议、审批、结果 |
| 18 | harness_repair / RSI | RepairProfile | 否 | 隔离重放、回滚 |
| 19 | skill_revision | SkillRevisionProfile | 否 | 差异、验证、审批 |
| 20 | package_revision | PackageRevisionProfile | 否 | 包版本、验证 |
| 21 | ticket | TicketProfile | 否 | API 不持有模型逻辑 |
| 22 | observation_extraction | ObservationProfile | 否 | 结构化提取、证据 |
| 23 | work_dreams | WorkMemoryProfile | 否 | 来源、版本、失败保护 |
| 24 | 旧逻辑清理 | 无 | 否 | 旧符号和旧测试为零 |
| 25 | 全量验收 | 真实入口 | 按能力 | 当前 commit、真实模型链路 |

## 5. 开发约束

- 不兼容旧代码、旧逻辑和旧字段；
- 不为单一业务场景增加特殊分支；
- 不把后台专用模块混入用户会话，但必须共用同一个 Agent Loop 基础设施；
- 不用替身、fixture 或静态返回冒充真实模型验收；
- 不能因为静态搜索无结果就宣称真实链路已接入；
- 后端改动只在 `main` 开发、验收和推送；
- 前端改动只在 `frontend-design` 开发、验收和推送；
- README、本地验收目录、数据库、日志、截图、凭据和运行配置不得提交；
- 发现运行实例不是当前提交时，先停止验收并修正启动链路。
