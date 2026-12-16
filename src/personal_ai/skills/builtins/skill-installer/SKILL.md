---
name: skill-installer
description: 使用统一的 Personal AI Skill 安装与管理入口，发现、核对、安装和查看 Skill 状态。
---

# Skill 安装与管理

当用户要求发现、安装、查看或管理 Skill 时使用本 Skill。

## 工作规则

个人技能和验收规则成对管理。没有专用规则时，自动创建基础清单，告诉用户仍需试用。更新时同步核对关联规则，变动后重新试用。卸载和恢复同时处理两者，保留历史及外部原件。

1. 先确认用户要安装的来源、目录和名称；没有明确选择时只提供候选，不执行安装。
2. 使用 Personal AI 的统一安装入口登记 Skill。不要执行上游的安装命令，不要绕过权限、版本登记或验收状态。
3. 个人 Skill 存入共享安装根目录的 `personal/<别名>/`，包括手写、授权创建和个人分支。仓库来源按 `<所有者>--<仓库>/<名称>/` 归组。内置 Skill 随产品维护。调用均使用短别名。
4. 普通安装完成后可通过 `$别名` 直接显式调用，无需强制试用评分或项目绑定。pending 表示尚无正式质量验收记录，不表示禁止使用。正式试用和验收可选，不伪造通过状态；RSI 候选仍按独立审查与发布流程处理。
5. 显示安装结果时说明名称、类别、来源、版本、内容摘要和验收状态。失败时保留具体原因；提交结果不确定时先查询安装列表，不要立即重复提交。
6. 支持原样保存脚本、许可文件及随包资源；文件扩展名或 shebang 不构成安装拒绝理由。安装阶段不运行脚本、不安装依赖；后续调用仍走当前 Runtime 工具权限和隔离，不因 Skill 含脚本而自动扩权。
7. 外部 Skill 默认原样使用。只有用户明确要求建立个人分支时，才创建独立个人身份，并保留上游来源和许可信息。

## 禁止事项

- 不安装用户没有选择的其他 Skill。
- 不把普通导入登记为产品内置 Skill。
- 不执行 Skill 包中的脚本或自动安装依赖。
- 不把失败或仅下载说成已安装，不把可调用说成已通过质量验收。

## 对话安装提案

用户明确要求安装时，收集来源、指定目录、可选别名；本地默认 external，用户明确说是个人创建或选择了安装根目录下的 personal 分组时使用 personal。参数不足先追问，不猜测目录或批量安装。

参数完整后调用 `skill_propose`，参数为 `operation` 与 `arguments`。本地使用 `install_local`，arguments 包含 directory、可选 personal 和 alias。用户明确给出个人 Skill 的验收规则路径时，在同一提案用 `rules_path` 指定，供用户一并核对确认。此工具仅登记提案，不安装、不授权。向用户说明提案编号及操作范围，引导用 `/skill-manage approve` 核对授权，再用 `/skill-manage run` 执行。

仅咨询时回答问题，不登记安装提案。收到系统提供的已授权请求编号后，使用 `skill_manage` 执行固定请求；不能自行改变参数。结果未知时提示 `/skill-manage status` 查询原请求，不创建新提案重放。

公开 GitHub 仓库使用 `install_github`，arguments 包含 repository（仓库根链接或 owner/repo）、skill（明确指定的候选名称或仓库内目录），可选 ref 和 alias。需要先列出候选时，用 `inspect_github` 提议读取仓库，arguments 包含 repository 和可选 ref。授权后由程序扫描仓库并返回候选及提交号。用户选择后，优先把该提交号填入安装提案的 ref。

## 已安装 Skill 的管理提案

用户明确要求管理已有 Skill 时，先核对版本及项目范围，再通过 `skill_propose` 登记下表操作，等待用户用 `/skill-manage approve` 确认。授权后的执行统一使用 `skill_manage`，不调用其他方式绕过验收。表中字段放在 arguments 中。

| 操作 | 参数 | 结果与边界 |
| --- | --- | --- |
| `bindings` | project_key | 查询该项目当前绑定，不修改状态。 |
| `bind` | project_key、version，可选 expected_version | 绑定普通安装版本，无需强制质量确认；更换版本时填写当前 expected_version。RSI 候选不适用。 |
| `unbind` | project_key、version | 仅停用该项目的指定当前版本；不改变已开始任务的冻结版本。 |
| `rollback_binding` | project_key、version、expected_version | 回到该项目曾启用且仍可用的版本；RSI 版本必须有正式发布记录。当前无绑定时 expected_version 为 null；有绑定时必须填写实际当前版本。 |
| `uninstall` | version | 移出可用库，保留历史；存在项目绑定时拒绝，不能自动顺带停用其他项目。 |
| `restore` | version | 校验并恢复原身份和状态，不恢复项目绑定。 |
| `fork_personal` | version、alias | 用户明确要求个人定制时创建独立个人副本，原外部版本保持不变；副本待验。 |
| `attach_acceptance_rules` | version、path | 读取用户明确指定的规则文件并冻结到待验个人版本；不能覆盖原规则。 |

产品内置 Skill 的卸载、恢复、普通绑定或创建个人分支仍由程序拒绝。试用结果确认、RSI 评测与发布不在此管理工具开放范围内，不能通过提案自行确认业务验收。变更操作的相同参数在当前任务只执行一次；状态未知先查询，不能重新提出相同请求绕过。用户确实要再次进行已完成的同一变更时，需要明确发起新任务，不把自动重试解释为新授权。
