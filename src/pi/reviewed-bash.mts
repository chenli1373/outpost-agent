import { createBashToolDefinition, type ExtensionAPI } from '@earendil-works/pi-coding-agent';

// 每次审查只供对应的 toolCallId 消费一次，不按命令文本共用批准。
export function registerReviewedBash(pi: ExtensionAPI, approved: Map<string, string[] | undefined>) {
  const options = { shellPath: '/bin/bash', exposeSessionEnvironment: false };
  const base = createBashToolDefinition(process.cwd(), options);
  pi.registerTool({ ...base,
    description: '执行经过任务授权和参数审查的命令；Skill 脚本使用宿主提供的隔离环境。',
    promptSnippet: '执行已授权的命令或 Skill 脚本', promptGuidelines: [],
    async execute(id, args, signal, onUpdate, ctx) {
      if (!approved.has(id)) {
        return { content: [{ type: 'text', text: '缺少本次命令的执行审查记录' }],
          details: undefined, isError: true };
      }
      const argv = approved.get(id);
      approved.delete(id);
      const tool = argv === undefined ? base : createBashToolDefinition(ctx.cwd, {
        ...options,
        spawnHook({ cwd }) {
          // argv 由已鉴权的本机 Policy 提供；逐参数引用，模型内容不被再次解释。
          return { cwd, env: {}, command: 'exec ' + argv.map(arg => "'" + arg.replaceAll("'", "'\"'\"'") + "'").join(' ') };
        },
      });
      return tool.execute(id, args, signal, onUpdate, ctx);
    },
  });
}
