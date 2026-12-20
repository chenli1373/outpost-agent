import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';

export default function registerWorkRouting(pi: ExtensionAPI) {
  pi.registerTool({
    name: 'delegate_work',
    label: '委托持久工作',
    description: '用户本轮明确要求开始、执行、落实或交办时调用；只在用户明确要求创建、执行、落实或交办持久工作时调用；即时读取、查询、解释和普通聊天不要调用。当前目录用 current，另一个项目的新任务用 project，续办该项目的任务用 resume。用户明确要求读取、总结或分析给出的公开 HTTP(S) 链接，且未要求在本地项目内操作时，用 web。日常聊天、询问做法和假设场景直接用文字回答。目标不明确时先问用户。',
    parameters: {
      type: 'object',
      properties: {
        action: { type: 'string', enum: ['current', 'project', 'resume', 'web'] },
        target: { type: 'string', maxLength: 4096, description: '跨项目时逐字引用用户本轮给出的项目短名或路径。web 时逐字引用用户本轮给出的一个链接。当前目录用空字符串。' },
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
