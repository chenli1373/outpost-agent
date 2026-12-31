import { proposalTools } from './work-routing.mts';
import { randomUUID } from 'node:crypto';
import { createConnection } from 'node:net';
import { resolve } from 'node:path';
import { createBashToolDefinition, type ContextEvent, type ExtensionAPI } from '@earendil-works/pi-coding-agent';
import type { ApprovedOverwrite } from './create-only-write.mts';
import { registerProjectFiles, type ProjectFile } from './project-files.mts';
import { ContextProjectionLimit, contextBreakdown, projectToolContext, type SkillPage } from './tool-context.mts';
import { registerReviewedBash } from './reviewed-bash.mts';

const host = process.env.PERSONAL_AI_TOOL_HOST ?? '127.0.0.1';
const port = Number.parseInt(process.env.PERSONAL_AI_TOOL_PORT ?? '', 10);
if (!Number.isSafeInteger(port) || port <= 0) throw new Error('PERSONAL_AI_TOOL_PORT is required');

type Review = { allowed: boolean; recovery?: 'correct' | 'replan' | 'ask' | 'stop'; reason?: string; overwrite?: ApprovedOverwrite; status?: string; text?: string;
  project_file?: ProjectFile;
  read_snapshot_path?: string;
  write_replay_path?: string;
  additional_context?: string; skill_description?: string | null;
  skill?: SkillPage; budget_notice?: string; context_chars_limit?: number | null; shell_argv?: string[]; docker_sandbox?: boolean };
type McpTool = { name: string; description: string; schema: Record<string, unknown>; timeout_ms?: number };
const mcpTools: McpTool[] = JSON.parse(process.env.PERSONAL_AI_MCP_TOOLS ?? '[]');
const mcpNames = new Set(mcpTools.map(tool => tool.name));
const policyTimeoutMs = 5000;
const mcpTimeoutMs = 65000;
const bashTimeoutSeconds = 30;

const askPython = (request: Record<string, unknown>, signal?: AbortSignal, mcp = false,
  timeoutMs = mcp ? mcpTimeoutMs : policyTimeoutMs) =>
  new Promise<Review>((resolve, reject) => {
    const id = randomUUID();
    const socket = createConnection({ host, port });
    socket.setEncoding('utf8');
    let buffer = '';
    let settled = false;
    let remaining = timeoutMs;
    let started = performance.now();
    let paused = false;
    let deadline = setTimeout(() => finish(new Error('tool_policy_timeout')), timeoutMs);
    const finish = (error?: Error, value?: Review) => {
      if (settled) return;
      settled = true;
      clearTimeout(deadline);
      signal?.removeEventListener('abort', abort);
      socket.destroy();
      if (error) reject(error); else resolve(value as Review);
    };
    const abort = () => finish(new Error('aborted'));
    socket.on('error', error => finish(error));
    socket.on('data', chunk => {
      buffer += chunk;
      while (!settled) {
        const newline = buffer.indexOf('\n');
        if (newline < 0) return;
        try {
          const response = JSON.parse(buffer.slice(0, newline));
          buffer = buffer.slice(newline + 1);
          if (response.id !== id) return finish(new Error('tool policy response id mismatch'));
          if (response.error) return finish(new Error(response.error));
          if (typeof response.paused === 'boolean') {
            // 暂停只冻结原请求剩余时间；断线或心跳丢失仍然拒绝执行。
            clearTimeout(deadline);
            if (!paused) remaining -= performance.now() - started;
            paused = response.paused;
            started = performance.now();
            deadline = setTimeout(() => finish(new Error('tool_policy_timeout')),
              paused ? policyTimeoutMs : Math.max(1, remaining));
            continue;
          }
          if (paused || !response.result || typeof response.result.allowed !== 'boolean') {
            return finish(new Error('invalid tool policy response'));
          }
          finish(undefined, response.result);
        } catch (error) {
          finish(error instanceof Error ? error : new Error(String(error)));
        }
      }
    });
    socket.on('end', () => finish(new Error('tool policy connection closed')));
    if (signal?.aborted) return abort();
    signal?.addEventListener('abort', abort, { once: true });
    socket.write(JSON.stringify({ id, ...request,
      ...(mcp ? { token: process.env.PERSONAL_AI_MCP_TOKEN } : {}) }) + '\n');
  });

export default function (pi: ExtensionAPI) {
  type ToolContent = Extract<ContextEvent['messages'][number], { role: 'toolResult' }>['content'];
  const fixedCalls = new Set<string>();
  const projectedResults = new Map<string, ToolContent>();
  let batchCompacted = false;
  const clearBatch = () => {
    fixedCalls.clear();
    projectedResults.clear();
    batchCompacted = false;
  };
  const contextToken = process.env.PERSONAL_AI_CONTEXT_TOKEN;
  const compactionHookTimeout = Number(process.env.PERSONAL_AI_COMPACTION_HOOK_TIMEOUT_MS ?? 0);
  const batchTimeout = Number(process.env.PERSONAL_AI_TOOL_BATCH_TIMEOUT_MS);
  function projectedBytes(model: { contextWindow: number; maxTokens: number } | undefined) {
    // Heuristic: three UTF-8 bytes per token, not an exact tokenizer or billing count.
    return model ? Math.max(1, model.contextWindow - model.maxTokens - 1024) * 3 : Infinity;
  }
  const granted = process.env.PERSONAL_AI_GRANTED_TOOL_NAMES;
  const pathScopedSkills = process.env.PERSONAL_AI_PATH_SCOPED_SKILLS === '1';
  let completedToolIds: string[] = [];
  if (process.env.PERSONAL_AI_WORK_CHECKPOINTS === '1') {
    pi.on('agent_start', () => { completedToolIds = []; });
    pi.on('turn_end', ({ toolResults }) => {
      completedToolIds.push(...toolResults.map(result => result.toolCallId));
    });
  }
  let skillPathCallIds: string[] = [];
  if (pathScopedSkills) {
    pi.on('agent_start', () => { skillPathCallIds = []; });
    pi.on('turn_end', ({ toolResults }) => {
      skillPathCallIds = toolResults.filter(result => !result.isError &&
        ['read', 'edit', 'write'].includes(result.toolName)).map(result => result.toolCallId);
    });
  }
  const budget = () => askPython({ kind: 'pi_tool_budget', token: contextToken });
  const hasSkillCatalog = contextToken && mcpNames.has('skill');
  if (granted !== undefined || hasSkillCatalog) {
    const names = granted === undefined ? undefined : new Set(granted.split(','));
    // Keep tools registered so Pi still sends unexpected calls through the policy hook.
    pi.on('before_provider_request', async ({ payload }) => {
      const request = payload as { tools?: { name?: string; description?: string;
        function?: { name: string; description?: string } }[] } | undefined;
      if (!Array.isArray(request?.tools)) return;
      const tools = request.tools.filter(tool => names?.has(tool.function?.name ?? tool.name ?? '') ?? true);
      if (!hasSkillCatalog || !tools.some(tool => (tool.function?.name ?? tool.name) === 'skill')) {
        return { ...request, tools };
      }
      let description: string | null = null;
      try {
        const result = await askPython({ kind: 'pi_skill_catalog', token: contextToken });
        if (result.allowed && typeof result.skill_description === 'string') {
          description = result.skill_description;
        }
      } catch {
        // Pi retains the unfiltered payload if this hook throws.
      }
      return { ...request, tools: tools.flatMap(tool => {
        if ((tool.function?.name ?? tool.name) !== 'skill') return [tool];
        if (description === null) return [];
        return [tool.function ? { ...tool, function: { ...tool.function, description } } : { ...tool, description }];
      }) };
    });
  }
  if (contextToken) {
    pi.on('context_with_system', async (event, ctx) => {
      try {
        // File results arrive on stdout, independently of this request.
        const result = skillPathCallIds.length === 0 ? await budget() : await askPython({
          kind: 'pi_tool_budget', token: contextToken, skill_path_call_ids: skillPathCallIds,
        });
        if (!result.allowed || typeof result.budget_notice !== 'string' || !result.budget_notice.trim()) {
          throw new Error('invalid tool budget response');
        }
        skillPathCallIds = [];
        const full = [...event.messages, { role: 'system' as const, content: result.budget_notice }];
        const next = projectedResults.size === 0 ? full : full.map(message => {
          const content = message.role === 'toolResult' ? projectedResults.get(message.toolCallId) : undefined;
          return content === undefined ? message : { ...message, content };
        });
        let messages = full;
        let blocked = false;
        let breakdown: ContextProjectionLimit['breakdown'] | undefined;
        let compacted = false;
        try {
          const projection = projectToolContext(next, result.context_chars_limit ?? Infinity,
            projectedBytes(ctx.model), fixedCalls);
          messages = projection.messages;
          compacted = projection.compacted || batchCompacted;
        } catch (error) {
          if (!(error instanceof ContextProjectionLimit)) throw error;
          blocked = true;
          breakdown = error.breakdown;
        }
        const serialized = JSON.stringify(messages);
        const approval = await askPython({ kind: 'pi_context_view', token: process.env.PERSONAL_AI_CONTEXT_TOKEN,
          json_chars: [...serialized].length, utf8_bytes: Buffer.byteLength(serialized, 'utf8'),
          components: contextBreakdown(messages),
          ...(completedToolIds.length ? { completed_tool_ids: completedToolIds } : {}),
          ...(blocked ? { blocked: true, breakdown } : {}),
          ...(compacted ? { projection: { json_chars_before: [...JSON.stringify(full)].length,
            utf8_bytes_before: Buffer.byteLength(JSON.stringify(full), 'utf8') } } : {}) },
        ctx.signal, false, policyTimeoutMs + compactionHookTimeout);
        // Pi catches extension exceptions; abort the run to prevent the provider dispatch.
        if (blocked || !approval.allowed) ctx.abort();
        else batchCompacted = false;
        return { messages };
      } catch (error) {
        ctx.abort();
        throw error;
      }
    });
  }
  if (Number.isSafeInteger(batchTimeout) && batchTimeout > 0) {
    pi.on('agent_start', clearBatch);
    pi.on('turn_end', async (event, ctx) => {
      clearBatch();
      if (!event.toolResults.length) return;
      try {
        const limits = await budget();
        if (typeof limits.budget_notice !== 'string' || !limits.budget_notice.trim()) {
          throw new Error('invalid tool budget response');
        }
        const full = [...event.context.contextMessages, { role: 'system' as const, content: limits.budget_notice }];
        const toolCallIds = event.toolResults.map(result => result.toolCallId);
        for (const id of toolCallIds) fixedCalls.add(id);
        const projectedContent = new Map<string, ToolContent>();
        let compacted = false;
        try {
          const projected = projectToolContext(full, limits.context_chars_limit ?? Infinity, projectedBytes(ctx.model),
            undefined, fixedCalls);
          compacted = projected.compacted;
          for (const message of projected.messages) {
            if (message.role === 'toolResult' && fixedCalls.has(message.toolCallId)) {
              projectedContent.set(message.toolCallId, message.content);
            }
          }
        } catch (error) {
          if (!(error instanceof ContextProjectionLimit)) throw error;
        }
        const changed = event.toolResults.flatMap(message => {
          const content = projectedContent.get(message.toolCallId);
          if (content === undefined || content === message.content ||
              JSON.stringify(content) === JSON.stringify(message.content)) return [];
          projectedResults.set(message.toolCallId, content);
          return [{ tool_call_id: message.toolCallId, content }];
        });
        batchCompacted = compacted && changed.length > 0;
        const result = await askPython({ kind: 'pi_tool_batch', token: contextToken, tool_call_ids: toolCallIds,
          projected_responses: changed }, undefined, false, batchTimeout);
        if (!result.allowed) ctx.abort();
        if (typeof result.additional_context === 'string') {
          return { entries: [{ type: 'custom_message', customType: 'personal-ai-tool-batch-context',
            content: result.additional_context, display: false }] };
        }
      } catch (error) {
        ctx.abort();
        throw error;
      }
    });
  }

  const networkNames = new Set((process.env.PERSONAL_AI_NETWORK_TOOLS ?? '').split(',').map(name => name.trim()).filter(Boolean));
  for (const name of networkNames) {
    if (!['web_search', 'web_fetch'].includes(name)) throw new Error(`unsupported network tool: ${name}`);
    pi.registerTool({
      name, label: name === 'web_search' ? '搜索公开资料' : '读取公开网页',
      description: name === 'web_search'
        ? '搜索公开资料。仅在用户明确需要当前或外部信息时调用；不要搜索本地、私密或凭据内容。'
        : '读取用户提供或已确认的公开网页。不要读取本地、私密或带敏感参数的地址。',
      parameters: name === 'web_search'
        ? { type: 'object', properties: { query: { type: 'string', minLength: 2, maxLength: 200 }, need_content: { type: 'boolean' } }, required: ['query'], additionalProperties: false }
        : { type: 'object', properties: { urls: { type: 'array', items: { type: 'string' }, minItems: 1, maxItems: 5 }, max_bytes: { type: 'integer', minimum: 1000, maximum: 20000 } }, required: ['urls'], additionalProperties: false },
      exposure: 'model-only',
      async execute(toolCallId, args, signal) {
        try {
          const result = await askPython({ tool: name, tool_call_id: toolCallId, arguments: args }, signal, false, mcpTimeoutMs);
          const text = result.allowed ? result.text ?? '联网工具没有返回内容。' : result.reason ?? 'tool_denied';
          return { content: [{ type: 'text', text }], details: undefined,
            isError: !result.allowed || result.status !== 'ok',
            terminate: false };
        } catch {
          return { content: [{ type: 'text', text: '联网工具暂时不可用。' }], details: undefined,
            isError: true, terminate: true };
        }
      },
    });
  }

  for (const tool of mcpTools) {
    const timeoutMs = tool.timeout_ms ?? mcpTimeoutMs;
    if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 165000) {
      throw new Error('invalid managed tool timeout');
    }
    pi.registerTool({
      name: tool.name, label: tool.description, description: tool.description,
      parameters: tool.schema, exposure: 'model-only',
      async execute(toolCallId, args, signal) {
        try {
          const result = await askPython({ tool: tool.name, tool_call_id: toolCallId, arguments: args }, signal, true, timeoutMs);
          const text = result.allowed ? result.text ?? 'MCP 工具调用失败' : result.reason ?? 'tool_denied';
          return { content: [{ type: 'text', text }], details: result.skill ? { skill: result.skill } : undefined,
            isError: !result.allowed || result.status !== 'ok',
            terminate: result.reason === 'tool_proposal_limit' || result.reason === 'web_approval_not_granted' };
        } catch {
          return { content: [{ type: 'text', text: 'tool_policy_unavailable' }], details: undefined,
            isError: true, terminate: true };
        }
      },
    });
  }
  const approvedShell = new Map<string, string[] | 'docker' | undefined>();
  if (process.env.PERSONAL_AI_REPLAY_SHELL === '1' && process.env.PERSONAL_AI_TOOL_NAMES?.split(',').includes('bash')) {
    const bash = createBashToolDefinition(process.cwd(), {
      shellPath: '/bin/bash',
      exposeSessionEnvironment: false,
      spawnHook({ command, cwd }) {
        const args = ['/usr/bin/bwrap', '--unshare-all', '--die-with-parent', '--cap-drop', 'ALL', '--clearenv',
          '--ro-bind', '/bin/bash', '/bin/bash', '--ro-bind', '/lib', '/lib', '--ro-bind-try', '/lib64', '/lib64',
          '--ro-bind', cwd, '/workspace', '--chdir', '/workspace', '--setenv', 'PATH', '/nonexistent',
          '--', '/bin/bash', '--noprofile', '--norc', '-c', command];
        return { cwd, env: {}, command: args.map(arg => "'" + arg.replaceAll("'", "'\"'\"'") + "'").join(' ') };
      },
    });
    pi.registerTool({ ...bash, description: '在隔离的只读工作目录执行已授权的 Shell 命令。',
      promptSnippet: '执行已授权的 Shell 命令', promptGuidelines: [] });
  }
  if (process.env.PERSONAL_AI_REPLAY_SHELL !== '1' && process.env.PERSONAL_AI_TOOL_NAMES?.split(',').includes('bash')) {
    registerReviewedBash(pi, approvedShell, (id, signal) => askPython({
      kind: 'pi_sandbox_command', token: contextToken, tool_call_id: id,
    }, signal, false, 135000));
  }
  const approvedProjectChecks = new Set<string>();
  if (process.env.PERSONAL_AI_REPLAY_SHELL !== '1' && process.env.PERSONAL_AI_TOOL_NAMES?.split(',').includes('project_check')) {
    pi.registerTool({
      name: 'project_check', label: '运行项目检查',
      description: '在项目断网沙箱运行固定检查。仅复制入口和依赖，变更的数据副本自动打包为 ZIP 交付。不执行任意 Shell。',
      parameters: { type: 'object', properties: {
        runner: { type: 'string', enum: ['node_check', 'node_test', 'python_compile', 'python_unittest'] },
        entry: { type: 'string', description: '项目相对路径，例如 tests/basic.test.mjs' },
        inputs: { type: 'array', items: { type: 'string' }, maxItems: 32 },
        writes: { type: 'array', description: '测试可读写的已有数据文件副本（json、txt、out、log），不重复填入 inputs。不填交付路径。', items: { type: 'string' }, maxItems: 32 },
        timeout: { type: 'integer', minimum: 1, maximum: 120 },
      }, required: ['runner', 'entry'], additionalProperties: false },
      exposure: 'model-only',
      async execute(toolCallId, _args, signal) {
        if (!approvedProjectChecks.delete(toolCallId)) {
          return { content: [{ type: 'text', text: '缺少本次项目检查的执行审查记录' }], details: undefined, isError: true };
        }
        try {
          const result = await askPython({ kind: 'pi_sandbox_command', token: contextToken, tool_call_id: toolCallId },
            signal, false, 185000);
          return { content: [{ type: 'text', text: result.text ?? result.reason ?? '项目检查没有返回内容' }],
            details: undefined, isError: !result.allowed || result.status !== 'ok', terminate: false };
        } catch {
          return { content: [{ type: 'text', text: '项目检查沙箱连接已中断' }], details: undefined, isError: true, terminate: true };
        }
      },
    });
  }
  const approvedWrites = new Map<string, ApprovedOverwrite>();
  const replayWrites = new Map<string, { logical: string; physical: string }>();
  const projectFiles = new Map<string, ProjectFile>();
  registerProjectFiles(pi, process.env.PERSONAL_AI_TOOL_NAMES?.split(',') ?? [], projectFiles, approvedWrites);
  pi.on('tool_result', event => {
    const paths = replayWrites.get(event.toolCallId);
    if (!paths) return;
    replayWrites.delete(event.toolCallId);
    return { content: event.content.map(part => part.type === 'text'
      ? { ...part, text: part.text.replaceAll(paths.physical, paths.logical) }
      : part) };
  });

  pi.on('tool_call', async (event, ctx) => {
    if (mcpNames.has(event.toolName)) return undefined;
    // These model-only tools return proposals; only Outpost can commit a confirmed handoff.
    if (proposalTools.includes(event.toolName)) return undefined;
    const input = event.input as Record<string, unknown>;
    if (['read', 'edit', 'write'].includes(event.toolName) && typeof input.path === 'string' && input.path.trim() &&
        !/^(?:@|~|file:\/\/)/.test(input.path)) {
      input.path = resolve(ctx.cwd, input.path);
    }
    // Native bash uses the tool context directory, not a cwd argument from the model.
    if (event.toolName === 'bash' && (input.timeout === undefined ||
        (Number.isInteger(input.timeout) && (input.timeout as number) > bashTimeoutSeconds))) {
      input.timeout = bashTimeoutSeconds;
    }
    const args = event.toolName === 'bash' ? { ...input, cwd: ctx.cwd } : input;
    let review: Review;
    try {
      review = await askPython({ tool: event.toolName, tool_call_id: event.toolCallId, arguments: args },
        undefined, false, event.toolName === 'project_check' ? 165000 : policyTimeoutMs);
    } catch (error) {
      const reason = error instanceof Error && error.message === 'tool_policy_timeout'
        ? 'tool_policy_timeout' : 'tool_policy_unavailable';
      return { block: true, reason, terminate: true };
    }
    if (!review.allowed) {
      const reason = review.reason ?? 'tool_denied';
      if (event.toolName === 'read') {
        const readErrors: Record<string, string> = {
          directory_not_requested: '本项未指明该目录，不可浏览。新建文件直接使用 write；若缺必要材料请询问用户。',
          outside_project_view_scope: '此位置不支持目录浏览或检索。不要切换目录探测，新建文件无需先读目录。',
          read_requires_absolute_path: '读取需要绝对路径。请根据获准材料的根目录补全路径后再尝试。',
          read_path_not_found: '指定位置没有这个文件。只在用户允许查找且尚未核对目录时核对一次。若目录已查过且没有新的确切位置，不换目录、不重复搜索。缺少必需原件时，按提问协议只问文件位置或请用户提供原件，不列内部路径。使用替代材料时注明实际来源；未找到原件不能证明改名、移动、删除或两份材料等同。',
          read_target_is_directory: '目标是目录，read 只能读取文件。请使用目录条目里的文件名，没有合适的文件名就直接问用户。',
          read_target_not_regular_file: '目标不是普通文件，read 不支持读取此类对象。',
          read_path_unresolvable: '无法解析或检查读取路径。请核对路径及文件系统状态，不要重复提交相同路径。',
        };
        const correction = readErrors[reason];
        if (correction) {
          const advice = review.recovery === 'ask' ? '停止试探。若仍缺必要材料，按提问协议询问用户；用户要求停止时如实说明。'
            : review.recovery === 'replan' ? '不要重复相同参数。重新规划，优先利用已核实的材料。' : '';
          return { block: true, reason: correction + advice };
        }
      }
      if (event.toolName === 'read' && reason === 'path_outside_authorized_files') {
        return { block: true, reason: '已拒绝读取：目标超出本任务获准读取的文件范围。'
          + '请使用对话中已有的正文或已获准的材料。若必须读取这个文件，请在对话中请求用户明确授权。' };
      }
      return { block: true, reason,
        ...(['tool_proposal_limit', 'overwrite_requires_explicit_authorization'].includes(reason)
          ? { terminate: true } : {}) };
    }
    if (event.toolName === 'bash' && process.env.PERSONAL_AI_REPLAY_SHELL !== '1') {
      approvedShell.set(event.toolCallId, review.docker_sandbox ? 'docker' : review.shell_argv);
    }
    if (event.toolName === 'project_check' && process.env.PERSONAL_AI_REPLAY_SHELL !== '1' && review.docker_sandbox) {
      approvedProjectChecks.add(event.toolCallId);
    }
    if (review.project_file) projectFiles.set(event.toolCallId, review.project_file);
    if (event.toolName === 'write' && review.overwrite) approvedWrites.set(event.toolCallId, review.overwrite);
    if (event.toolName === 'read' && review.read_snapshot_path) input.path = review.read_snapshot_path;
    if (['edit', 'write'].includes(event.toolName) && typeof input.path === 'string' && review.write_replay_path) {
      replayWrites.set(event.toolCallId, { logical: input.path, physical: review.write_replay_path });
      input.path = review.write_replay_path;
    }
    return undefined;
  });
}
