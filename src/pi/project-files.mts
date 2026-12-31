import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { mkdir, open } from 'node:fs/promises';
import { relative, sep } from 'node:path';
import { createEditToolDefinition, createReadToolDefinition, createWriteToolDefinition,
  detectSupportedImageMimeTypeFromFile, type ExtensionAPI } from '@earendil-works/pi-coding-agent';
import { registerCreateOnlyWrite, type ApprovedOverwrite } from './create-only-write.mts';

export type ProjectFile = { root: string; identity: string; path: string;
  restoreText?: string; listing?: string; listingInfo?: Record<string, unknown>; before_sha256?: string | null; after_sha256?: string };
const directoryFlags = constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW;
const digest = (data: string | Buffer) => createHash('sha256').update(data).digest('hex');

// Views are intentionally not native full-file evidence or reusable text reads.
function view(text: string, coverage?: Record<string, unknown>) {
  return { content: [{ type: 'text' as const, text }], details: { projectView: true, coverage } };
}

async function searchLines(file: Awaited<ReturnType<typeof open>>, query: string, offset = 1, limit = 20) {
  const bytes = Buffer.alloc(512 * 1024 + 1);
  const { bytesRead } = await file.read(bytes, 0, bytes.length, 0);
  const truncated = bytesRead === bytes.length;
  const text = new TextDecoder('utf-8', { fatal: true }).decode(bytes.subarray(0, bytesRead), { stream: truncated });
  if (text.includes('\0')) throw new Error('仅支持检索 UTF-8 文本文件');
  const lines = text.split('\n');
  const matches: string[] = [];
  let next: number | undefined;
  for (let n = offset - 1; n < lines.length; n++) {
    const index = lines[n].indexOf(query);
    if (index < 0) continue;
    if (matches.length >= Math.min(20, limit)) {
      next = n + 1;
      break;
    }
    const start = Math.max(0, index - 48);
    matches.push(`${n + 1}: ${start ? '…' : ''}${lines[n].slice(start, start + 192)}${lines[n].length > start + 192 ? '…' : ''}`);
  }
  return view([truncated ? '仅检索文件开头 512 KiB，不能据此判断全文。' : '匹配行号及片段：',
    ...matches.length ? matches : ['此范围无匹配'],
    ...next ? [`继续检索用相同 query 和 offset=${next}`] : []].join('\n'),
    { kind: 'search', count: matches.length, next_offset: next ?? null, scan_incomplete: truncated, truncated: truncated || !!next });
}

export function registerProjectFiles(pi: ExtensionAPI, names: string[], files: Map<string, ProjectFile>,
  overwrites: Map<string, ApprovedOverwrite>) {
  const read = createReadToolDefinition(process.cwd());
  const edit = createEditToolDefinition(process.cwd());
  const write = registerCreateOnlyWrite(pi, overwrites, false);
  for (const tool of [read, edit, write]) {
    if (!names.includes(tool.name)) continue;
    // The definitions have different input types. Keep their individual execute signatures.
    if (tool.name === 'read') pi.registerTool({ ...read,
      parameters: { ...read.parameters, properties: { ...read.parameters.properties,
        glob: { type: 'string', maxLength: 128, description: '仅目录：按条目名匹配通配符，如 *.md，不含目录分隔符；用 depth 控制层数。' },
        depth: { type: 'integer', minimum: 1, maximum: 6, description: '仅限用户指定的项目目录，查找子目录的最大层数，默认 1。' },
        query: { type: 'string', description: '仅限授权项目。按目录条目名过滤或在文本文件内检索字面字符串。' } } },
      async execute(id, input, ...args) {
      const scope = files.get(id);
      if (!scope) return read.execute(id, input, ...args);
      files.delete(id);
      if (scope.listing !== undefined) return view(scope.listing, scope.listingInfo);
      if ('query' in input && typeof input.query === 'string') {
        const query = input.query;
        return withProjectFile(scope, false, false, file => searchLines(file, query, input.offset, input.limit));
      }
      return withProjectFile(scope, false, false, async file => createReadToolDefinition(process.cwd(), {
        operations: { async access() {}, readFile: () => file.readFile(),
          detectImageMimeType: () => detectSupportedImageMimeTypeFromFile(`/proc/self/fd/${file.fd}`) },
      }).execute(id, input, ...args));
    } });
    if (tool.name === 'edit') pi.registerTool({ ...edit,
      parameters: { ...edit.parameters, properties: { ...edit.parameters.properties,
        restorePrevious: { type: 'boolean', description: '仅用户明确要求撤销本任务上次编辑时设 true，edits 传空数组。' } } },
      async execute(id, input, ...args) {
      const scope = files.get(id);
      if (!scope) return edit.execute(id, input, ...args);
      files.delete(id);
      return withProjectFile(scope, false, true, async file => {
        const before = await file.readFile();
        if (digest(before) !== scope.before_sha256) throw new Error('编辑目标内容已变化');
        // Only Python's reviewed inverse can supply text. The normal edit still
        // verifies the live bytes and the approved result before writing.
        if (scope.restoreText !== undefined) {
          input = { path: input.path, edits: [{ oldText: before.toString('utf8').replace(/^\uFEFF/, ''), newText: scope.restoreText }] };
        }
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
