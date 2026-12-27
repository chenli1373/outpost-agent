import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { mkdir, open, writeFile } from 'node:fs/promises';
import { createWriteToolDefinition, type ExtensionAPI } from '@earendil-works/pi-coding-agent';

export type ApprovedOverwrite = { path: string; before_sha256: string; after_sha256: string; content?: string };

const digest = (bytes: string | Buffer) => createHash('sha256').update(bytes).digest('hex');

export function registerCreateOnlyWrite(pi: ExtensionAPI, approvals = new Map<string, ApprovedOverwrite>(), register = true) {
  const createOnly = createWriteToolDefinition(process.cwd(), {
    operations: {
      async mkdir(path) { await mkdir(path, { recursive: true }); },
      async writeFile(path, content) { await writeFile(path, content, { encoding: 'utf8', flag: 'wx' }); },
    },
  });
  const definition: typeof createOnly = {
    ...createOnly,
    description: '在已授权的写入目录中新建文件无需额外审批，必要时创建父目录。覆盖已有文件须逐次由用户批准。支持交互审批时，先调用 write 提交覆盖提议，由运行时发起审批。',
    promptSnippet: '新建文件或按一次性审批覆盖文件',
    promptGuidelines: ['支持交互审批时先提交覆盖提议。收到用户批准前，文件不会被覆盖。'],
    async execute(id, input, signal, onUpdate, ctx) {
      const approval = approvals.get(id);
      if (!approval) return createOnly.execute(id, input, signal, onUpdate, ctx);
      approvals.delete(id);
      const approved = createWriteToolDefinition(process.cwd(), {
        operations: {
          async mkdir() {},
          async writeFile(path, content) {
            if (path !== approval.path || digest(content) !== approval.after_sha256) {
              throw new Error('覆盖提议参数已变化');
            }
            const file = await open(path, constants.O_RDWR | constants.O_NOFOLLOW | constants.O_NONBLOCK);
            try {
              if (!(await file.stat()).isFile()) throw new Error('覆盖目标不是常规文件');
              const buffer = Buffer.alloc(256 * 1024 + 1);
              let size = 0;
              while (size < buffer.length) {
                const { bytesRead } = await file.read(buffer, size, buffer.length - size, size);
                if (bytesRead === 0) break;
                size += bytesRead;
              }
              if (size === buffer.length || digest(buffer.subarray(0, size)) !== approval.before_sha256) {
                throw new Error('覆盖目标内容已变化');
              }
              if (signal?.aborted) throw new Error('写入已取消');
              await file.writeFile(content, { encoding: 'utf8' });
              await file.truncate(Buffer.byteLength(content));
            } finally {
              await file.close();
            }
          },
        },
      });
      return approved.execute(id, { ...input, content: approval.content ?? input.content }, signal, onUpdate, ctx);
    },
  };
  if (register) pi.registerTool(definition);
  return definition;
}
