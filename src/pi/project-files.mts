import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { mkdir, open } from 'node:fs/promises';
import { relative, sep } from 'node:path';
import { createEditToolDefinition, createReadToolDefinition, createWriteToolDefinition,
  detectSupportedImageMimeTypeFromFile, type ExtensionAPI } from '@earendil-works/pi-coding-agent';
import { registerCreateOnlyWrite, type ApprovedOverwrite } from './create-only-write.mts';

export type ProjectFile = { root: string; identity: string; path: string;
  view?: 'stat' | 'search' | 'batch' | 'diff'; members?: string[];
  restoreText?: string; listing?: string; listingInfo?: Record<string, unknown>; before_sha256?: string | null; after_sha256?: string };
const directoryFlags = constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW;
const digest = (data: string | Buffer) => createHash('sha256').update(data).digest('hex');

// Views are intentionally not native full-file evidence or reusable text reads.
function view(text: string, coverage?: Record<string, unknown>) {
  return { content: [{ type: 'text' as const, text }], details: { projectView: true,
    coverage: { result_digest: digest(text), ...coverage } } };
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

// Only consume paths returned by policy. Never expand a model-provided pattern on disk here.
async function readText(scope: ProjectFile) {
  return withProjectFile(scope, false, false, async file => {
    const before = await file.stat();
    if (before.size > 256 * 1024) throw Error('文件过大，请分段读取');
    const data = Buffer.alloc(before.size);
    let used = 0;
    while (used < data.length) {
      const { bytesRead } = await file.read(data, used, data.length - used, used);
      if (!bytesRead) throw Error('读取时文件已变化');
      used += bytesRead;
    }
    const after = await file.stat();
    if (after.nlink !== 1 || after.size !== before.size || after.ctimeMs !== before.ctimeMs) throw Error('读取时文件已变化');
    if (data.includes(0)) throw Error('需要分段读取或不是文本文件');
    const text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(data);
    return { text, sha: digest(data) };
  });
}

async function groupView(scope: ProjectFile, query?: string) {
  const info = scope.listingInfo;
  const search = scope.view === 'search';
  if (!info || (search && !query)) throw Error('缺少目录核对结果或检索词');
  let partial = !!info.scan_incomplete, count = 0, checked = 0;
  const rows: string[] = [];
  const evidence = createHash('sha256');
  const paths = scope.members ?? [];
  for (const path of paths) {
    const label = JSON.stringify(relative(scope.path, path));
    let source;
    try { source = await readText({ ...scope, path }); }
    catch {
      partial = true;
      rows.push(`${label}：未读到，需逐文件核对`);
      continue;
    }
    checked++;
    evidence.update(label).update(source.sha);
    const lines = search ? source.text.split('\n').flatMap((line, n) =>
      line.includes(query!) ? [`${n + 1}: ${line}`] : []) : [source.text];
    count += lines.length;
    const value = lines.join('\n');
    const cap = Math.floor(3600 / paths.length);
    if (value.length > cap) partial = true;
    rows.push(`${label}：${lines.length ? value.slice(0, cap) : '本文件无匹配'}${value.length > cap ? '…（已截断）' : ''}`);
  }
  const header = [`本页核对 ${checked}/${paths.length} 份文本，${search ? `命中 ${count} 行` : '按文件展示'}。`];
  if (info.next_offset) header.push(`继续查找：offset=${info.next_offset}。`);
  if (partial) header.push('覆盖不完整：目录、文件或片段未全部查看，请缩小范围或单独读取，不能推断全局结果。');
  return view([...header, ...rows].join('\n'), { ...info, kind: scope.view, count, files_checked: checked,
    scan_incomplete: partial, truncated: partial || !!info.next_offset, source_digest: evidence.digest('hex') });
}

async function compareView(scope: ProjectFile, offset = 1, limit = 40) {
  const other = scope.members?.[0];
  if (!other) throw Error('缺少已核对的对照文件');
  const left = await readText(scope), right = await readText({ ...scope, path: other });
  const { diffLines } = await import('diff');
  const changes = diffLines(left.text, right.text, { maxEditLength: 2048, timeout: 500 });
  if (!changes) throw Error('差异规模超限，需分段核对');
  const lines: string[] = [];
  let a = 1, b = 1;
  for (const part of changes) {
    if (part.added || part.removed) {
      const start = part.added ? b : a;
      const values = part.value.match(/[^\n]*\n|[^\n]+$/g) ?? [];
      values.forEach((line, i) => lines.push(`${part.added ? '+' : '-'}${start + i}: ${JSON.stringify(line)}`));
    }
    if (!part.added) a += part.count;
    if (!part.removed) b += part.count;
  }
  const page = lines.slice(offset - 1, offset - 1 + Math.min(limit, 40));
  const next = offset - 1 + page.length < lines.length ? offset + page.length : null;
  const clipped = page.some(line => line.length > 256);
  const header = [lines.length ? `共 ${lines.length} 行增删（- 旧文件行号，+ 新文件行号）。` : '两份文件内容相同。'];
  if (next) header.push(`下一页 offset=${next}。`);
  if (clipped) header.push('长行已截断，请按原文件行号核对。');
  return view([...header, ...page.map(line => line.slice(0, 256))].join('\n'), {
    kind: 'diff', count: lines.length, files_checked: 2, next_offset: next,
    truncated: clipped || !!next, scan_incomplete: clipped, source_digest: digest(left.sha + right.sha) });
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
        view: { type: 'string', enum: ['stat', 'batch', 'search', 'diff'], description: 'stat 查文件大小和修改时间；目录用 batch 批量读文本、search 按 query 查正文；diff 比较两个文本文件。' },
        compareTo: { type: 'string', description: '仅 diff 使用：path 是旧文件，compareTo 是新文件的绝对路径。' },
        glob: { type: 'string', maxLength: 128, description: '仅目录：按条目名匹配通配符，如 *.md，不含目录分隔符；用 depth 控制层数。' },
        depth: { type: 'integer', minimum: 1, maximum: 6, description: '仅限用户指定的项目目录，查找子目录的最大层数，默认 1。' },
        query: { type: 'string', description: '仅限授权项目。按目录条目名过滤或在文本文件内检索字面字符串。' } } },
      async execute(id, input, ...args) {
      const scope = files.get(id);
      if (!scope && 'view' in input) throw Error('未取得项目读取授权');
      if (!scope) return read.execute(id, input, ...args);
      files.delete(id);
      if (scope.view === 'stat') return withProjectFile(scope, false, false, async file => {
        const meta = await file.stat();
        return view(`普通文件，${meta.size} 字节，修改时间 ${meta.mtime.toISOString()}`,
          { kind: 'stat', count: 1, files_checked: 1, truncated: false, scan_incomplete: false });
      });
      if (scope.view === 'diff') return compareView(scope, input.offset, input.limit);
      if (scope.view === 'batch' || scope.view === 'search') {
        return groupView(scope, 'query' in input && typeof input.query === 'string' ? input.query : undefined);
      }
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
        restoreTask: {type: 'string', minLength: 1, maxLength: 512, description: '仅用户明确要求同时恢复任务状态或历史要求时，与 restoreTo 一起填写，逐字摘录本轮要求恢复任务状态的原文。默认省略，只恢复文件。' },
        restoreTo: { anyOf: [{const: 'start', type: 'string'}, {type: 'integer', minimum: 1, maximum: 2147483647}],
          description: '只在用户明确指定恢复原任务该文件时填写。首次编辑前填 start，指定交付版本填版本号。edits 传空数组，不与 restorePrevious 同用。' },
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
