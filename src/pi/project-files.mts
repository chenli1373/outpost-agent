import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { mkdir, open } from 'node:fs/promises';
import { relative, sep } from 'node:path';
import { createEditToolDefinition, createReadToolDefinition, createWriteToolDefinition,
  detectSupportedImageMimeTypeFromFile, type ExtensionAPI } from '@earendil-works/pi-coding-agent';
import { registerCreateOnlyWrite, type ApprovedOverwrite } from './create-only-write.mts';

export type ProjectFile = { root: string; identity: string; path: string;
  before_sha256?: string | null; after_sha256?: string };
const directoryFlags = constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW;
const digest = (data: string | Buffer) => createHash('sha256').update(data).digest('hex');

export function registerProjectFiles(pi: ExtensionAPI, names: string[], files: Map<string, ProjectFile>,
  overwrites: Map<string, ApprovedOverwrite>) {
  const read = createReadToolDefinition(process.cwd());
  const edit = createEditToolDefinition(process.cwd());
  const write = registerCreateOnlyWrite(pi, overwrites, false);
  for (const tool of [read, edit, write]) {
    if (!names.includes(tool.name)) continue;
    // The definitions have different input types. Keep their individual execute signatures.
    if (tool.name === 'read') pi.registerTool({ ...read, async execute(id, input, ...args) {
      const scope = files.get(id);
      if (!scope) return read.execute(id, input, ...args);
      files.delete(id);
      return withProjectFile(scope, false, false, async file => createReadToolDefinition(process.cwd(), {
        operations: { async access() {}, readFile: () => file.readFile(),
          detectImageMimeType: () => detectSupportedImageMimeTypeFromFile(`/proc/self/fd/${file.fd}`) },
      }).execute(id, input, ...args));
    } });
    if (tool.name === 'edit') pi.registerTool({ ...edit, async execute(id, input, ...args) {
      const scope = files.get(id);
      if (!scope) return edit.execute(id, input, ...args);
      files.delete(id);
      return withProjectFile(scope, false, true, async file => {
        const before = await file.readFile();
        if (digest(before) !== scope.before_sha256) throw new Error('编辑目标内容已变化');
        return createEditToolDefinition(process.cwd(), { operations: {
          async access() {}, async readFile() { return before; },
          async writeFile(_path, content) {
            if (args[0]?.aborted || digest(content) !== scope.after_sha256) throw new Error('编辑内容已变化或取消');
            await file.write(content, 0, 'utf8');
            await file.truncate(Buffer.byteLength(content));
          },
        } }).execute(id, input, ...args);
      });
    } });
    if (tool.name === 'write') pi.registerTool({ ...write, async execute(id, input, ...args) {
      const scope = files.get(id);
      if (!scope) return write.execute(id, input, ...args);
      files.delete(id);
      const approved = overwrites.get(id);
      overwrites.delete(id);
      if (approved?.content !== undefined) input = { ...input, content: approved.content };
      return createWriteToolDefinition(process.cwd(), { operations: {
        async mkdir() {},
        async writeFile(_path, content) {
          if (args[0]?.aborted || digest(content) !== scope.after_sha256) throw new Error('写入内容已变化或取消');
          await withProjectFile(scope, !approved, true, async file => {
            if (approved && digest(await file.readFile()) !== scope.before_sha256) throw new Error('覆盖目标内容已变化');
            await file.write(content, 0, 'utf8');
            await file.truncate(Buffer.byteLength(content));
          });
        },
      } }).execute(id, input, ...args);
    } });
  }
}

async function withProjectFile<T>(scope: ProjectFile, create: boolean, write: boolean,
  run: (file: Awaited<ReturnType<typeof open>>) => Promise<T>): Promise<T> {
  const parts = relative(scope.root, scope.path).split(sep);
  if (parts.some(part => !part || part === '..' || part === '.')) throw new Error('文件不在获准目录内');
  // Open each component relative to an already opened directory. Never follow a replaced symlink.
  let directory = await open(sep, directoryFlags);
  try {
    for (const part of scope.root.split(sep).filter(Boolean)) {
      const child = await open(`/proc/self/fd/${directory.fd}/${part}`, directoryFlags);
      await directory.close();
      directory = child;
    }
    const identity = await directory.stat({ bigint: true });
    if (`${identity.dev}:${identity.ino}` !== scope.identity) throw new Error('获准目录已变化');
    for (const part of parts.slice(0, -1)) {
      const path = `/proc/self/fd/${directory.fd}/${part}`;
      if (create) await mkdir(path).catch(error => { if (error.code !== 'EEXIST') throw error; });
      const child = await open(path, directoryFlags);
      await directory.close();
      directory = child;
    }
    const flags = (write ? constants.O_RDWR : constants.O_RDONLY) | constants.O_NOFOLLOW | constants.O_NONBLOCK;
    const file = await open(`/proc/self/fd/${directory.fd}/${parts.at(-1)}`,
      flags | (create ? constants.O_CREAT | constants.O_EXCL : 0));
    try {
      const state = await file.stat();
      if (!state.isFile() || state.nlink !== 1 || state.size > (write ? 256 * 1024 : 32 * 1024 * 1024)) {
        throw new Error('文件类型、硬链接或大小超出项目文件工具允许范围');
      }
      return await run(file);
    } finally { await file.close(); }
  } finally { await directory.close(); }
}
