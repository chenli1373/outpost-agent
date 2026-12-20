import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';

export default function registerWorkRouting(pi: ExtensionAPI) {
  pi.registerTool({
    name: 'delegate_work',
    label: '委托持久工作',
    description: '用户本轮明确要求开始、执行、落实或交办持久工作时调用。只表达交接意图，不执行工作。当前目录的新工作必须使用 action=current、target=空字符串；另一个项目的新任务使用 project，续办已有项目使用 resume。不要自行创造 create/new/start 等 action，也不要先用 bash/read 代替交接。即时读取、查询、解释和普通聊天直接用文字回答。',
    parameters: {
      type: 'object',
      properties: {
        action: { type: 'string', enum: ['current', 'project', 'resume'] },
        target: { type: 'string', maxLength: 4096, description: '跨项目时逐字引用用户本轮给出的项目短名或路径。当前目录用空字符串。' },
        progress: { type: 'boolean', description: '用户交办的是项目进度跟进或续办该进度会话时设为 true。' },
      },
      required: ['action', 'target'], additionalProperties: false,
    },
    exposure: 'model-only',
    defaultActive: true,
    promptSnippet: '仅在用户明确交办持久工作时使用',
    async execute(_id, args) {
      return { content: [{ type: 'text', text: '已将任务去向交给 Outpost 核对。' }], details: args, terminate: true };
    },
  });
  pi.registerTool({
    name: 'manage_work',
    label: '查看或管理工作',
    description: '只用于工作进展中的查看、汇总或确认前的控制选择。它不会直接执行暂停、继续、重试、取消、补充或切换；Outpost 会先定位工作并要求用户确认。普通聊天和新建持久工作不要调用。',
    parameters: {
      type: 'object',
      properties: {
        operation: { type: 'string', enum: ['inspect', 'summarize', 'pause', 'resume', 'retry', 'cancel', 'update', 'focus', 'approve', 'handoff'] },
        target: { type: 'string', maxLength: 4096, description: '精确编号用 #数字，或仅填工作名称的连续片段。指代、时间和状态用筛选字段，其他情况留空。' },
        scope: { type: 'string', enum: ['all', 'focused', 'previous', 'latest'], description: '全部、当前、上一个焦点或最近更新。没有明确指向时使用 all。' },
        state: { type: 'string', enum: ['active', 'paused', 'completed', 'failed', 'blocked', 'running', 'cancelled'], description: '用户明确要求的状态。active 表示未结束。' },
        days_ago: { type: 'integer', minimum: 0, maximum: 36500, description: '按本地更新日期筛选，今天为 0，昨天为 1。没有时间约束则省略。' },
      },
      required: ['operation', 'target'], additionalProperties: false,
    },
    exposure: 'model-only',
    defaultActive: true,
    promptSnippet: '仅在用户查看或管理已有工作时使用',
    async execute(_id, args) {
      return { content: [{ type: 'text', text: '已将工作进展请求交给 Outpost 核对。' }], details: { action: 'manage_work', ...args }, terminate: true };
    },
  });
  const controls = JSON.parse(process.env.PERSONAL_AI_CLIENT_CONTROLS ?? '{}');
  if (Object.keys(controls).length) pi.registerTool({
    name: 'client_control', label: '本机控制', exposure: 'model-only', defaultActive: true,
    description: '仅当用户明确请求以下本机操作时选择。仅返回提案，不执行、不代表授权。说明、否定和讨论不调用。' + JSON.stringify(controls),
    parameters: {type: 'object', properties: {target: {type: 'string', enum: Object.keys(controls)},
                 reference: {type: 'integer', minimum: 1, description: '仅填写本轮明确指定的记录、话题、文件申请、记忆、计划编号或额度次数。'},
                 next_topic: {type: 'string', minLength: 1, maxLength: 64, description: '仅在用户要求搁置或结束当前聊天话题并切换时，逐字摘录下一话题标题。'},
                 quote: {type: 'string', minLength: 1, maxLength: 2000, description: '仅在需要标题、查找词、更正内容、记忆正文或新时间时逐字引用用户本轮连续原文，不含命令和编号。保存记忆必须保留完整范围和期限。'}},
                 required: ['target'], additionalProperties: false},
    async execute(_id, args) {
      return {content: [{type: 'text', text: '已交给本机核对。'}], details: {action: 'client_control', ...args}, terminate: true};
    },
  });
}
