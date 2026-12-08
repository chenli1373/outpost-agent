import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { createServer } from 'node:net';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, delimiter, dirname } from 'node:path';
import { test } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';

import { providerError } from '../../src/pi/provider-error.mts';
import { trackUsage } from '../../src/pi/usage.mts';

test('provider diagnostics expose stable reasons without copying error bodies', () => {
  assert.equal(providerError('error', '429 private detail'), 'provider_http_429');
  assert.equal(providerError('error', 'fixture API error (429): private detail'), 'provider_http_429');
  assert.equal(providerError('error', '429 {"error":{"code":"insufficient_quota","message":"private detail"}}'), 'provider_quota_exhausted');
  assert.equal(providerError('error', '429 {"error":{"code":"rate_limit_exceeded"}}'), 'provider_http_429');
  assert.equal(providerError('error', '{"type":"error","error":{"message":"private detail","type":"overloaded_error"}}'), 'provider_overloaded');
  assert.equal(providerError('error', '{"type":"error","error":{"message":"overloaded_error","type":"invalid_request_error"}}'), 'provider_error');
  assert.equal(providerError('error', 'terminated'), 'provider_connection');
  assert.equal(providerError('error', 'Connection error. Proxy detail'), 'provider_connection');
  assert.equal(providerError('error', 'function_call_output requires call_id on HTTP requests; continuation via previous_response_id is only supported on Responses WebSocket v2'), 'provider_protocol');
  assert.equal(providerError('error', 'previous_response_id is invalid for this transport'), 'provider_protocol');
  assert.equal(providerError('error', '400 {"error":{"message":"function_call_output requires call_id on HTTP requests"}}'), 'provider_protocol');
  assert.equal(providerError('error', 'fixture API error (400): previous_response_id is invalid for this transport'), 'provider_protocol');
  assert.equal(providerError('error', '400 {"error":{"code":"context_length_exceeded","message":"fixture"}}'), 'provider_context_limit');
  assert.equal(providerError('error', '400 capability_rejected: prompt_too_long'), 'provider_context_limit');
  assert.equal(providerError('error', '400 unrelated request error'), 'provider_http_400');
  assert.equal(providerError('error', '429 previous_response_id'), 'provider_http_429');
for (const message of [
  'read ECONNRESET', 'socket hang up', 'fetch failed: network error',
  'connect ETIMEDOUT', 'UND_ERR_CONNECT_TIMEOUT', 'getaddrinfo ENOTFOUND relay.example',
  'connect ECONNREFUSED 127.0.0.1:443',
]) {
  assert.equal(providerError('error', message), message.includes('TIMEOUT') || message.includes('ETIMEDOUT')
    ? 'provider_timeout' : 'provider_connection');
}
  assert.equal(providerError('error', 'Request timed out.'), 'provider_timeout');
  assert.equal(providerError('error', 'unrecognized private detail'), 'provider_error');
});


test('a Responses stream ending without a terminal event is a connection failure', () => {
  const message = 'OpenAI Responses stream ended before a terminal response event';
  assert.equal(providerError('error', message), 'provider_connection');
  assert.equal(providerError('stop', message), undefined);
  assert.equal(providerError('error', 'invalid terminal response event'), 'provider_error');
});

test('usage tracking counts normalized Anthropic Messages tokens', () => {
  const usage = trackUsage();
  usage.onEvent({
    type: 'message_end',
    message: {
      role: 'assistant',
      api: 'anthropic-messages',
      usage: { input: 3, output: 2, totalTokens: 5 },
    },
  });
  assert.deepEqual(usage.result(), { tokens: 5, tokens_partial: false,
    token_usage: { input: 3, output: 2, cache_read: null, cache_write: null, reasoning: null, partial_fields: [] } });
});


test('official client exchanges an RPC request with a real Pi worker', async () => {
  const home = await mkdtemp(join(tmpdir(), 'personal-ai-probe-'));
  try {
    const result = await new Promise((resolve, reject) => {
      const child = execFile(process.execPath, ['src/pi/adapter.mts'], {
        timeout: 8000,
        env: { HOME: home, PI_CODING_AGENT_DIR: home, PI_TELEMETRY: '0',
          PATH: `${dirname(process.execPath)}${delimiter}${process.env.PATH}` },
      }, (error, stdout) => error ? reject(error) : resolve(JSON.parse(stdout)));
      child.stdin.end(`${JSON.stringify({ probe: true })}\n`);
    });
    assert.equal(result.ready, true);
    assert.ok(result.sessionId);
  } finally {
    await rm(home, { recursive: true, force: true });
  }
});

test('both Pi adapter modes reject a changed thinking level before dispatch', async () => {
  const home = await mkdtemp(join(tmpdir(), 'personal-ai-thinking-'));
  try {
    for (const adapter of ['adapter.mts', 'session-adapter.mts']) {
      const stdout = await new Promise((resolve, reject) => {
        const child = execFile(process.execPath, [`src/pi/${adapter}`], {
          timeout: 8000,
          env: { HOME: home, PI_CODING_AGENT_DIR: home, PI_TELEMETRY: '0',
            PERSONAL_AI_PROVIDER: 'deepseek', PERSONAL_AI_MODEL: 'deepseek-flash',
            PERSONAL_AI_EXPECTED_THINKING_LEVEL: 'off',
            PATH: `${dirname(process.execPath)}${delimiter}${process.env.PATH}` },
        }, (error, stdout) => {
          if (error && error.code !== 1) reject(error);
          else resolve(stdout);
        });
        child.stdin.write('{"prompt":"测试配置"}\n');
      });
      assert.deepEqual(JSON.parse(stdout), { error: 'thinking_level_changed' });
    }
  } finally {
    await rm(home, { recursive: true, force: true });
  }
});

test('policy gate is present and tool mode is opt-in', async () => {
  const adapter = await readFile('src/pi/adapter.mts', 'utf8');
  const gate = await readFile('src/pi/policy-gate.mts', 'utf8');
  const bridge = await readFile('src/pi/tool-bridge.mts', 'utf8');
  assert.match(adapter, /PERSONAL_AI_ENABLE_PI_TOOLS/);
  assert.match(adapter, /--no-tools/);
  assert.match(adapter, /--extension/);
  assert.match(gate, /tool_call/);
  assert.match(gate, /tool_budget_exhausted/);
  assert.match(adapter, /PERSONAL_AI_TOOL_PORT/);
  assert.match(adapter, /toolBridgePath/);
  assert.match(adapter, /tool_execution_start/);
  assert.match(adapter, /JSON\.stringify\(\{ event \}\)/);
  assert.match(bridge, /pi\.on\('tool_call'/);
  assert.match(bridge, /createConnection/);
  assert.match(bridge, /PERSONAL_AI_TOOL_PORT/);
});

test('standalone Pi gate does not accept a model overwrite flag', async () => {
  const home = await mkdtemp(join(tmpdir(), 'personal-ai-overwrite-'));
  const previous = process.env.PERSONAL_AI_WRITABLE_ROOTS;
  process.env.PERSONAL_AI_WRITABLE_ROOTS = home;
  try {
    const path = join(home, 'existing.txt');
    await writeFile(path, 'original');
    const { default: gate } = await import('../../src/pi/policy-gate.mts');
    let review, tool;
    gate({ on(_name, handler) { review = handler; }, registerTool(definition) { tool = definition; } });
    assert.match(tool.description, /授权.*新建文件无需额外审批/);
    assert.match(tool.description, /覆盖已有文件须逐次由用户批准/);
    assert.match(tool.description, /支持交互审批.*调用 write 提交覆盖提议/);
    assert.deepEqual(await review({ toolName: 'write', input: { path, content: 'replacement', overwrite: true } }), {
      block: true, reason: 'overwrite_requires_explicit_authorization',
    });
    const racingPath = join(home, 'created-after-check.txt');
    const input = { path: racingPath, content: 'replacement' };
    assert.equal(await review({ toolName: 'write', input }), undefined);
    await writeFile(racingPath, 'parallel creation');
    await assert.rejects(tool.execute('test', input), { code: 'EEXIST' });
    assert.equal(await readFile(racingPath, 'utf8'), 'parallel creation');
  } finally {
    if (previous === undefined) delete process.env.PERSONAL_AI_WRITABLE_ROOTS;
    else process.env.PERSONAL_AI_WRITABLE_ROOTS = previous;
    await rm(home, { recursive: true, force: true });
  }
});

test('Pi tool bridge reviews native tool calls over loopback TCP', async () => {
  const home = await mkdtemp(join(tmpdir(), 'personal-ai-tool-bridge-'));
  const server = createServer(socket => {
    let buffer = '';
    socket.on('data', chunk => {
      buffer += chunk.toString();
      const newline = buffer.indexOf('\n');
      if (newline < 0) return;
      const request = JSON.parse(buffer.slice(0, newline));
      if (request.tool === 'read') assert.equal(request.arguments.path, join(home, 'notes.md'));
      else {
        assert.equal(request.arguments.cwd, home);
        assert.equal(request.arguments.timeout, request.tool_call_id === 'short-bash' ? 1 : 30);
      }
      if (request.tool_call_id === 'disconnected') return socket.end();
      if (request.tool_call_id === 'malformed-review') {
        return socket.end(JSON.stringify({ id: request.id, result: { allowed: 'false' } }) + '\n');
      }
      socket.end(JSON.stringify({ id: request.id, result: request.tool === 'read'
        ? { allowed: true }
        : { allowed: false, reason: 'permission_not_authorized' } }) + '\n');
    });
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  const address = server.address();
  const previousHost = process.env.PERSONAL_AI_TOOL_HOST;
  const previousPort = process.env.PERSONAL_AI_TOOL_PORT;
  process.env.PERSONAL_AI_TOOL_HOST = '127.0.0.1';
  process.env.PERSONAL_AI_TOOL_PORT = String(address.port);
  try {
    const module = await import(`../../src/pi/tool-bridge.mts?test=${Date.now()}`);
    const handlers = new Map();
    module.default({ on(name, handler) { handlers.set(name, handler); } });
    const review = handlers.get('tool_call');
    const ctx = { cwd: home };
    const input = { path: 'notes.md' };
    assert.equal(await review({ toolName: 'read', input }, ctx), undefined);
    assert.equal(input.path, join(home, 'notes.md'));
    assert.deepEqual(await review({ toolName: 'bash', input: { command: 'rm -rf /', cwd: '/fixture' } }, ctx), {
      block: true, reason: 'permission_not_authorized',
    });
    for (const [toolCallId, timeout] of [['short-bash', 1], ['long-bash', 120]]) {
      await review({ toolName: 'bash', toolCallId, input: { command: 'printf test', timeout } }, ctx);
    }
    for (const toolCallId of ['disconnected', 'malformed-review']) {
      const decision = await Promise.race([
        review({ toolName: 'read', toolCallId, input: { path: 'notes.md' } }, ctx),
        delay(2000, 'policy review did not settle', { ref: false }),
      ]);
      assert.deepEqual(decision, {
        block: true, reason: 'tool_policy_unavailable', terminate: true,
      });
    }



  } finally {
    if (previousHost === undefined) delete process.env.PERSONAL_AI_TOOL_HOST;
    else process.env.PERSONAL_AI_TOOL_HOST = previousHost;
    if (previousPort === undefined) delete process.env.PERSONAL_AI_TOOL_PORT;
    else process.env.PERSONAL_AI_TOOL_PORT = previousPort;
    await new Promise(resolve => server.close(resolve));
    await rm(home, { recursive: true, force: true });
  }
});


test('usage splits retain zero, partial and unknown values across assistant messages', () => {
  const tracked = trackUsage();
  const send = usage => tracked.onEvent({ type: 'message_end', message: { role: 'assistant', api: 'openai-completions', usage } });
  send({ input: 3, output: 2, cacheRead: 0, cacheWrite: 0, totalTokens: 5 });
  send({ input: 4, output: 1, totalTokens: 5 });
  const result = tracked.result();
  assert.equal(result.tokens, 10);
  assert.deepEqual(result.token_usage, { input: 7, output: 3, cache_read: 0, cache_write: 0, reasoning: null,
    partial_fields: ['cache_read', 'cache_write'] });
  send({ totalTokens: 0, input: 0, output: 0, cacheRead: 0, cacheWrite: 0 });
  assert.equal(tracked.result().tokens_partial, true);
  assert.deepEqual(tracked.result().token_usage.partial_fields, ['input', 'output', 'cache_read', 'cache_write']);
  const empty = trackUsage();
  assert.deepEqual(empty.result().token_usage, { input: null, output: null, cache_read: null, cache_write: null, reasoning: null, partial_fields: [] });
});


test('context refreshes budget before each provider request and reports final Unicode sizes', async () => {
  const server = createServer();
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const keys = ['PERSONAL_AI_TOOL_PORT', 'PERSONAL_AI_CONTEXT_TOKEN', 'PERSONAL_AI_TOOL_NAMES',
    'PERSONAL_AI_TOOL_BATCH_TIMEOUT_MS'];
  const prior = Object.fromEntries(keys.map(key => [key, process.env[key]]));
  const requests = [];
  let contextLimit;
  server.on('connection', socket => {
    let buffer = '';
    socket.on('data', chunk => {
      buffer += chunk;
      if (!buffer.includes('\n')) return;
      const request = JSON.parse(buffer.slice(0, buffer.indexOf('\n')));
      requests.push(request);
      const result = request.kind === 'pi_tool_budget'
        ? { allowed: true, context_chars_limit: contextLimit,
          budget_notice: `当前任务工具剩余额度：执行 ${requests.length === 1 ? 2 : 0} 次。` }
        : { allowed: true };
      socket.end(JSON.stringify({ id: request.id, result }) + '\n');
    });
  });
  try {
    process.env.PERSONAL_AI_TOOL_PORT = String(server.address().port);
    process.env.PERSONAL_AI_CONTEXT_TOKEN = 'local-observation-token';
    process.env.PERSONAL_AI_TOOL_NAMES = '';
    process.env.PERSONAL_AI_TOOL_BATCH_TIMEOUT_MS = '5000';
    const handlers = new Map();
    const { default: extension } = await import('../../src/pi/tool-bridge.mts?context-test');
    extension({ on: (name, handler) => handlers.set(name, handler),
      registerTool: () => assert.fail('Observation must not register tools') });
    const messages = [{ role: 'system', content: '系统🙂' },
      { role: 'toolResult', content: [{ type: 'text', text: '保密资料🔒' }] }];
    const first = await handlers.get('context_with_system')({ messages }, { abort: () => assert.fail('fits context') });
    const second = await handlers.get('context_with_system')({ messages }, { abort: () => assert.fail('fits context') });
    assert.match(first.messages.at(-1).content, /执行 2 次/);
    assert.match(second.messages.at(-1).content, /执行 0 次/);
    assert.equal(first.messages.length, 3);
    assert.equal(second.messages.length, 3);
    assert.equal(messages.length, 2);
    const serialized = JSON.stringify(second.messages);
    assert.equal(requests.length, 4);
    assert.equal(requests[0].kind, 'pi_tool_budget');
    const { id, components, ...metadata } = requests[3];
    assert.ok(id);
    assert.deepEqual(metadata, { kind: 'pi_context_view', token: 'local-observation-token',
      json_chars: [...serialized].length, utf8_bytes: Buffer.byteLength(serialized, 'utf8') });
    assert.ok(metadata.json_chars < serialized.length);
    const { message_count, ...sizes } = components;
    assert.equal(message_count, second.messages.length);
    assert.ok(sizes.tool_result_bytes > 0);
    assert.equal(Object.values(sizes).reduce((sum, size) => sum + size, 0), metadata.utf8_bytes);
    assert.equal(messages[1].content[0].text, '保密资料🔒');

    const largeRead = { role: 'toolResult', toolName: 'read', toolCallId: 'large-read',
      content: [{ type: 'text', text: '第一份材料\n'.repeat(600) }] };
    const currentRead = { role: 'toolResult', toolName: 'read', toolCallId: 'current-read',
      content: [{ type: 'text', text: '第二份材料' }] };
    const checkContext = handlers.get('context_with_system');
    const endTurn = handlers.get('turn_end');
    const ctx = { abort: () => assert.fail('fits context') };
    contextLimit = 1200;
    await endTurn({ context: { contextMessages: [largeRead] }, toolResults: [largeRead] }, ctx);
    const firstProjection = await checkContext({ messages: [largeRead] }, ctx);
    assert.ok(requests.at(-1).projection);
    const sameProjection = await checkContext({ messages: [largeRead] }, ctx);
    assert.deepEqual(sameProjection.messages, firstProjection.messages);
    assert.equal(requests.at(-1).projection, undefined);

    await endTurn({ context: { contextMessages: [largeRead, currentRead] }, toolResults: [currentRead] }, ctx);
    assert.deepEqual(requests.at(-1).projected_responses, []);
    contextLimit = 12_000;
    const fullProjection = await checkContext({ messages: [largeRead, currentRead] }, ctx);
    assert.deepEqual(fullProjection.messages.slice(0, 2), [largeRead, currentRead]);
    assert.equal(requests.at(-1).projection, undefined);
  } finally {
    for (const key of keys) {
      if (prior[key] === undefined) delete process.env[key];
      else process.env[key] = prior[key];
    }
    await new Promise(resolve => server.close(resolve));
  }
});

test('a failed Skill catalog refresh preserves the request tool allowlist', async () => {
  const server = createServer(socket => socket.once('data', () => socket.end()));
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const env = {
    PERSONAL_AI_TOOL_PORT: String(server.address().port),
    PERSONAL_AI_CONTEXT_TOKEN: 'fixture',
    PERSONAL_AI_TOOL_NAMES: 'read,edit,skill',
    PERSONAL_AI_GRANTED_TOOL_NAMES: 'read,skill',
    PERSONAL_AI_MCP_TOOLS: JSON.stringify([{ name: 'skill', description: '待刷新目录', schema: {} }]),
  };
  const previous = Object.fromEntries(Object.keys(env).map(key => [key, process.env[key]]));
  Object.assign(process.env, env);
  try {
    const handlers = new Map();
    const { default: extension } = await import('../../src/pi/tool-bridge.mts?catalog-failure');
    extension({ on: (name, handler) => handlers.set(name, handler), registerTool: () => {} });
    const payload = { tools: [
      { function: { name: 'read' } }, { function: { name: 'edit' } },
      { function: { name: 'skill', description: '待刷新目录' } },
    ] };
    const projected = await handlers.get('before_provider_request')({ payload });
    assert.deepEqual(projected.tools, [{ function: { name: 'read' } }]);
  } finally {
    for (const [key, value] of Object.entries(previous)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    await new Promise(resolve => server.close(resolve));
  }
});

test('managed tool uses its bounded deadline and denies unfinished RPC', async () => {
  const server = createServer(socket => { socket.on('data', () => {}); });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const keys = ['PERSONAL_AI_TOOL_HOST', 'PERSONAL_AI_TOOL_PORT', 'PERSONAL_AI_MCP_TOOLS'];
  const previous = Object.fromEntries(keys.map(key => [key, process.env[key]]));
  process.env.PERSONAL_AI_TOOL_HOST = '127.0.0.1';
  process.env.PERSONAL_AI_TOOL_PORT = String(server.address().port);
  process.env.PERSONAL_AI_MCP_TOOLS = JSON.stringify([{ name: 'skill_manage', description: '管理',
    schema: { type: 'object' }, timeout_ms: 20 }]);
  try {
    const tools = [];
    const module = await import(`../../src/pi/tool-bridge.mts?management-deadline=${Date.now()}`);
    module.default({ on() {}, registerTool(tool) { tools.push(tool); } });
    const tool = tools.find(item => item.name === 'skill_manage');
    assert.ok(tool);
    const result = await tool.execute('request', { request_id: 'approved' });
    assert.equal(result.isError, true);
    assert.equal(result.terminate, true);
    process.env.PERSONAL_AI_MCP_TOOLS = JSON.stringify([{ name: 'skill_manage', description: '管理',
      schema: { type: 'object' }, timeout_ms: 165001 }]);
    const invalid = await import(`../../src/pi/tool-bridge.mts?invalid-management-deadline=${Date.now()}`);
    assert.throws(() => invalid.default({ on() {}, registerTool() {} }), /invalid managed tool timeout/);
  } finally {
    for (const key of keys) {
      if (previous[key] === undefined) delete process.env[key]; else process.env[key] = previous[key];
    }
    await new Promise(resolve => server.close(resolve));
  }
});
