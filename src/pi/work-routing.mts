import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';

export default function registerWorkRouting(pi: ExtensionAPI) {
  pi.registerTool({
    name: 'route_work',
    label: '选择任务去向',
    description: '用户明确要求执行时才调用。当前目录用 current，另一个项目的新任务用 project，续办该项目的任务用 resume。日常聊天、询问做法和假设场景直接用文字回答。目标不明确时先问用户。',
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
    async execute(_id, args) {
      return { content: [{ type: 'text', text: '已将任务去向交给 Outpost 核对。' }], details: args, terminate: true };
    },
  });
}
