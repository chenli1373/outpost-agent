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
        target: { type: 'string', maxLength: 4096, description: '用户本轮明确指向的工作名称、编号或“当前工作”；无法确定时留空。' },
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
}
