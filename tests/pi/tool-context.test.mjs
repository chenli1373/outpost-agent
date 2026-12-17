import assert from 'node:assert/strict';
import { test } from 'node:test';
import { projectToolContext } from '../../src/pi/tool-context.mts';

const read = (id, text, args = {}) => [
  { role: 'assistant', content: [{ type: 'toolCall', name: 'read', id, arguments: { path: 'SKILL.md', ...args } }] },
  { role: 'toolResult', toolName: 'read', toolCallId: id, content: [{ type: 'text', text }] },
];
const skill = (id, body, { offset = 0, invocation = 'first', alias = 'skill-a', isError = false } = {}) => [
  { role: 'assistant', content: [{ type: 'toolCall', name: 'skill', id, arguments: { name: alias, offset } }] },
  { role: 'toolResult', toolName: 'skill', toolCallId: id, isError,
    content: [{ type: 'text', text: `已加载项目 Skill ${alias}（固定版本 v1）。\n${body}` }],
    details: { skill: { version: 'v1', invocation_digest: invocation, offset } } },
];
const fits = (messages, chars, bytes) => {
  const text = JSON.stringify(messages);
  assert.ok([...text].length <= chars);
  assert.ok(Buffer.byteLength(text, 'utf8') <= bytes);
};

test('unpressured context preserves a large Skill and subsequent input including native pagination', () => {
  const text = '规则\n'.repeat(8600) + '最后验收规则';
  const messages = [{ role: 'system', content: '系统约束' }, ...read('skill', text),
    ...read('input', '输入\n'.repeat(1600)),
    ...read('page', '分页内容\n\n[40 more lines in file. Use offset=20 to continue.]')];
  const result = projectToolContext(messages, 50000, 128000);
  assert.equal(result.compacted, false);
  assert.equal(result.messages, messages);
});

test('default text read exposes physical coordinates when the request has room', () => {
  const body = '标题\r\n\r\n  核对\u2028段落\r\n';
  const messages = read('full', body);
  const result = projectToolContext(messages, 1000, 1000);
  assert.equal(result.messages[1].content[0].text, '[原文行号｜制表符后为该行正文]\n1\t标题\n2\t\n3\t  核对\u2028段落');
  assert.equal(messages[1].content[0].text, body);
  assert.equal(result.compacted, false);
  const serialized = JSON.stringify(messages);
  assert.equal(projectToolContext(messages, [...serialized].length, 1000).messages, messages);
  assert.equal(projectToolContext(messages, 1000, Buffer.byteLength(serialized)).messages, messages);
  assert.equal(projectToolContext(messages, 1000, 1000, new Set(['full'])).messages, messages);
});

test('coordinates keep native pages, image status and truncated results unchanged', () => {
  const page = '有内容\n\n[10 more lines in file. Use offset=3 to continue.]';
  const cases = [read('page', page, { limit: 2 }), read('offset', '下一页\n正文', { offset: 3 }),
    read('image', '[Read image file image/png]\n已转换'), read('truncated', page), read('error', '失败\n详情')];
  cases[3][1].details = { truncation: { truncated: true } };
  cases[4][1].isError = true;
  for (const messages of cases) {
    assert.equal(projectToolContext(messages, 1000, 1000).messages[1].content[0].text, messages[1].content[0].text);
  }
});

test('pressure keeps recent content, call identity, user constraints and original transcript', () => {
  const messages = [{ role: 'system', content: '不能外发' }, { role: 'user', content: '不要改动原文件' },
    ...read('old', '旧规则\n'.repeat(3000)), ...read('new', '当前重要事实\n'.repeat(300))];
  const original = structuredClone(messages);
  const result = projectToolContext(messages, 4500, 16000);
  assert.equal(result.compacted, true);
  assert.equal(result.messages.at(-1), messages.at(-1));
  assert.deepEqual(messages, original);
  assert.deepEqual(result.messages.slice(0, 2), messages.slice(0, 2));
  assert.equal(result.messages[2], messages[2]);
  assert.equal(result.messages[3].toolCallId, 'old');
  fits(result.messages, 4500, 16000);
});

test('a follow-up projection trims history while preserving the tool content already observed by a hook', () => {
  const messages = [...read('fixed', '已观察\n'.repeat(300)), ...read('other', '可裁剪\n'.repeat(300)),
    { role: 'user', content: '补充说明' }];
  const result = projectToolContext(messages, 2100, 10000, new Set(['fixed']));
  assert.equal(result.messages[1], messages[1]);
  assert.notEqual(result.messages[3].content[0].text, messages[3].content[0].text);
  fits(result.messages, 2100, 10000);
});

test('byte pressure respects UTF-8 and safely paginates from the original offset', () => {
  const messages = read('unicode', '中文🙂\n'.repeat(400), { offset: 20 });
  const result = projectToolContext(messages, 5000, 1900);
  fits(result.messages, 5000, 1900);
  const text = result.messages[1].content[0].text;
  const prefix = text.split('\n...[工具结果已截断')[0];
  assert.ok(text.endsWith(`offset=${20 + prefix.split('\n').length}。`));
  assert.doesNotMatch(text, /\ufffd/);
});

test('native pagination remains intact when fitting and does not skip a clipped long line', () => {
  const page = '规则\n'.repeat(400) + '\n\n[40 more lines in file. Use offset=420 to continue.]';
  const messages = read('native', page, { offset: 20 });
  assert.equal(projectToolContext(messages, 5000, 12000).messages, messages);
  const long = read('long', '甲'.repeat(10000) + '\n下一行', { offset: 20 });
  const result = projectToolContext(long, 3000, 6500);
  const text = result.messages[1].content[0].text;
  assert.match(text, /第 20 行仅保留开头/);
  assert.doesNotMatch(text, /offset=/);
  fits(result.messages, 3000, 6500);
});

test('non-text blocks and tool errors survive projection, impossible constraints fail explicitly', () => {
  const image = { type: 'image', data: 'AA==', mimeType: 'image/png' };
  const result = { role: 'toolResult', toolName: 'bash', toolCallId: 'error', isError: true,
    content: [{ type: 'text', text: '报错详情\n'.repeat(1000) }, image] };
  const projected = projectToolContext([result], 1500, 4500).messages[0];
  assert.equal(projected.isError, true);
  assert.equal(projected.content[1], image);
  assert.match(projected.content[0].text, /工具结果已截断/);
  assert.throws(() => projectToolContext([{ role: 'user', content: '不可删除的要求'.repeat(300) }, result], 100, 100), /context_limit/);
});

test('provider-invisible read metadata cannot crowd out its visible content', () => {
  const messages = read('metadata', '已读正文');
  messages[1].details = { truncation: { content: '重复原文\n'.repeat(10000) } };
  messages[1].nestedCalls = { calls: [], complete: true };
  const result = projectToolContext(messages, 1000, 2000);
  assert.equal(result.compacted, false);
  assert.equal(result.messages[1].content[0].text, '已读正文');
  assert.equal('details' in result.messages[1], false);
  assert.equal('nestedCalls' in result.messages[1], false);
  assert.ok(messages[1].details.truncation.content.length > 1000);
});

test('blocked diagnostics identify reasoning and arguments without logging any content', async () => {
  const { ContextProjectionLimit, contextBreakdown } = await import('../../src/pi/tool-context.mts');
  const messages = [{ role: 'system', content: '隐私系统🙂' }, { role: 'user', content: '私密用户' },
    { role: 'assistant', content: [{ type: 'thinking', thinking: '秘密推理'.repeat(1000) },
      { type: 'toolCall', id: 'private-id', name: 'write', arguments: { content: '敏感正文'.repeat(1000) } }] },
    ...read('old', '已保存文件内容'.repeat(2000))];
  const snapshot = structuredClone(messages);
  const metrics = contextBreakdown(messages);
  assert.equal(Object.entries(metrics).filter(([key]) => key.endsWith('_bytes'))
    .reduce((sum, [, value]) => sum + value, 0), Buffer.byteLength(JSON.stringify(messages), 'utf8'));
  assert.throws(() => projectToolContext(messages, 1000, 3000), error => {
    assert.ok(error instanceof ContextProjectionLimit);
    assert.ok(error.breakdown.floor_view.assistant_thinking_bytes > 10000);
    assert.ok(error.breakdown.floor_view.assistant_tool_calls_bytes > 10000);
    assert.ok(error.breakdown.floor_view.tool_result_bytes < error.breakdown.source.tool_result_bytes);
    assert.doesNotMatch(JSON.stringify(error.breakdown), /私密|秘密|敏感|private-id|已保存文件内容/);
    return true;
  });
  assert.deepEqual(messages, snapshot);
});

test('clipped Skill pages resume at the next visible Unicode character', () => {
  const header = '已加载项目 Skill reader（固定版本 v1）。\n';
  const body = '中文🙂\n'.repeat(2400);
  const footer = '\n[Skill 正文未读完。继续使用相同名称和参数，设置 offset=10400。]';
  const messages = [
    { role: 'assistant', content: [{ type: 'toolCall', name: 'skill', id: 'page', arguments: { name: 'reader', offset: 800 } }] },
    { role: 'toolResult', toolName: 'skill', toolCallId: 'page', content: [{ type: 'text', text: header + body + footer }] },
  ];
  const result = projectToolContext(messages, 5000, 9000);
  fits(result.messages, 5000, 9000);
  const data = result.messages[1].content[0].text;
  const visible = data.slice(header.length, data.indexOf('\n[Skill 正文已裁剪'));
  assert.ok(body.startsWith(visible) && visible.length > 2400);
  assert.ok(data.endsWith(`offset=${800 + [...visible].length}。]`));
  assert.equal(messages[1].content[0].text, header + body + footer);

  const clipped = projectToolContext(result.messages, 2200, 4000);
  fits(clipped.messages, 2200, 4000);
  const shorter = clipped.messages[1].content[0].text;
  const match = /^[^\n]+\n(.*)\n\[Skill 正文已裁剪。.* offset=(\d+)。\]$/s.exec(shorter);
  assert.ok(match && match[1] && visible.startsWith(match[1]));
  assert.equal(Number(match[2]), 800 + [...match[1]].length);

  const noBody = projectToolContext(messages, 265, 9000);
  fits(noBody.messages, 265, 9000);
  const notice = noBody.messages[1].content[0].text;
  assert.doesNotMatch(notice, /offset=/);
  assert.match(notice, /原文保留|未显示部分不能视为已阅读/);
});

test('tight Skill budgets count the actual continuation offset across a digit boundary', () => {
  const messages = skill('tight', '🙂中'.repeat(100), { offset: 98 });
  const { details, ...visibleResult } = messages[1];
  const text = '已加载项目 Skill skill-a（固定版本 v1）。\n🙂' +
    '\n[Skill 正文已裁剪。继续使用相同名称和参数，设置 offset=99。]';
  const expected = [messages[0], { ...visibleResult, content: [{ type: 'text', text }] }];
  const serialized = JSON.stringify(expected);
  const maxChars = [...serialized].length;
  const maxBytes = Buffer.byteLength(serialized, 'utf8');

  const result = projectToolContext(messages, maxChars, maxBytes);

  assert.deepEqual(result.messages, expected);
  fits(result.messages, maxChars, maxBytes);
});

test('repeated Skill results keep paired IDs and distinct pages, arguments and errors', () => {
  const page = '唯一正文'.repeat(100) + '\n[Skill 正文未读完。继续使用相同名称和参数，设置 offset=400。]';
  const messages = [...skill('first', page), ...skill('repeat', page, { alias: 'alias' }),
    ...skill('next', page, { offset: 400 }), ...skill('new', page + '新正文', { invocation: 'second' }),
    ...skill('failed', page, { isError: true })];
  const original = structuredClone(messages);
  const visible = messages.map(message => {
    const { details, ...rest } = message;
    return rest;
  });
  const maxBytes = Buffer.byteLength(JSON.stringify(visible)) - 300;
  const result = projectToolContext(messages, 10000, maxBytes);
  assert.equal(result.compacted, false);
  assert.deepEqual(result.messages.slice(0, 3), visible.slice(0, 3));
  assert.deepEqual(result.messages.slice(4), visible.slice(4));
  assert.equal(result.messages[3].toolCallId, 'repeat');
  assert.match(result.messages[3].content[0].text, /Skill alias.*\n\[相同正文页已在当前上下文中\]/);
  assert.deepEqual(messages, original);
  fits(result.messages, 10000, maxBytes);
});


test('repeat notices never enlarge a fitting Skill page in characters or bytes', () => {
  for (const body of ['短正文', 'A'.repeat(24)]) {
    const messages = [...skill('first', body), ...skill('repeat', body)];
    const result = projectToolContext(messages, Infinity, Infinity);

    assert.deepEqual(result.messages[3].content, messages[3].content);
    assert.equal(result.compacted, false);
  }

  const messages = [...skill('first', 'A'.repeat(24)), ...skill('repeat', 'A'.repeat(24))];
  const full = projectToolContext(messages, Infinity, Infinity).messages;
  const maxBytes = Buffer.byteLength(JSON.stringify(full), 'utf8') - 1;
  const constrained = projectToolContext(messages, Infinity, maxBytes);
  assert.equal(constrained.compacted, false);
  assert.equal(constrained.messages[1].content[0].text, '[相同 Skill 页已合并至后续结果]');
  assert.deepEqual(constrained.messages[3].content, messages[3].content);
  fits(constrained.messages, Infinity, maxBytes);
});


test('pressure budgets one copy of a repeated Skill page and keeps its continuation accurate', () => {
  const offset = 500;
  const page = '流程🙂'.repeat(1600);
  const olderEvidence = '业务输入：唯一验收事实。';
  const messages = [...skill('first', page, { offset }), ...read('evidence', olderEvidence),
    ...skill('repeat', page, { offset, alias: 'another-name' })];
  const original = structuredClone(messages);
  const result = projectToolContext(messages, 1000, 1800);
  const [first, evidence, latest] = result.messages.filter(message => message.role === 'toolResult');
  assert.equal(result.compacted, true);
  assert.deepEqual([first.toolCallId, evidence.toolCallId, latest.toolCallId], ['first', 'evidence', 'repeat']);
  assert.match(first.content[0].text, /相同 Skill 页已合并至后续结果/);
  assert.doesNotMatch(first.content[0].text, /offset=/);
  assert.equal(evidence.content[0].text, olderEvidence);
  const match = /^.+\n(.*)\n\[Skill 正文已裁剪。.* offset=(\d+)。\]$/.exec(latest.content[0].text);
  assert.ok(match && match[1].length > 100 && page.startsWith(match[1]));
  assert.equal(Number(match[2]), offset + [...match[1]].length);
  assert.deepEqual(messages, original);
  fits(result.messages, 1000, 1800);
});


test('shorter merged notice can fit without triggering text compaction', () => {
  const page = '流程🙂'.repeat(100);
  const messages = [...skill('first', page), ...skill('repeat', page)];
  const full = projectToolContext(messages, Infinity, Infinity).messages;
  const maxBytes = Buffer.byteLength(JSON.stringify(full), 'utf8') - 1;
  const result = projectToolContext(messages, Infinity, maxBytes);
  assert.equal(result.compacted, false);
  assert.equal(result.messages[1].content[0].text, '[相同 Skill 页已合并至后续结果]');
  assert.ok(result.messages[3].content[0].text.endsWith(page));
  fits(result.messages, Infinity, maxBytes);
});

test('a Skill batch stays readable after a Hook reminder crowds out the historical page', () => {
  const page = '流程🙂'.repeat(140);
  const messages = [...skill('old', page), ...read('evidence', '旧资料'.repeat(90)), ...skill('batch', page)];
  const original = structuredClone(messages);
  const batchCalls = new Set(['batch']);
  const maxBytes = 3650;
  const projected = projectToolContext(messages, Infinity, maxBytes, new Set(), batchCalls);
  const observed = projected.messages.at(-1).content;
  const withReminder = [...messages.slice(0, -1), { ...messages.at(-1), content: observed },
    { role: 'user', content: '补充资料'.repeat(105) }];
  const result = projectToolContext(withReminder, Infinity, maxBytes, batchCalls);

  assert.equal(result.compacted, true);
  assert.deepEqual(result.messages.at(-2).content, observed);
  assert.ok(result.messages.at(-2).content[0].text.endsWith(page));
  assert.ok(!result.messages[1].content[0].text.endsWith(page));
  assert.deepEqual(messages, original);
  fits(result.messages, Infinity, maxBytes);
});

test('repeat read keeps original evidence, result IDs, batch hooks and session history', () => {
  const text = '12345\n'.repeat(100);
  const source = [...read('one', text), ...read('two', text)];
  const view = projectToolContext(source, 5000, 10000).messages;
  assert.match(view[1].content[0].text, /100\t12345/);
  assert.equal(view[3].toolCallId, 'two');
  assert.match(view[3].content[0].text, /已重新读取/);
  assert.equal(source[3].content[0].text, text);
  assert.equal(projectToolContext(source, 5000, 10000, new Set(['two'])).messages[3].content[0].text, text);
  assert.doesNotMatch(projectToolContext(source, 800, 1600).messages[3].content[0].text, /已重新读取/);
});

test('different files, ranges, revisions, errors and images never reuse read text', () => {
  const text = '中文内容'.repeat(100);
  for (const args of [{ path: 'another' }, { offset: 2 }, { limit: 12 }]) {
    const source = [...read('one', text), ...read('two', text, args)];
    assert.equal(projectToolContext(source, 5000, 10000).messages[3].content[0].text, text);
  }
  for (const change of [{isError:true}, {details:{truncation:true}}, {content:[{type:'image',data:'x'}]},
    {content:[{type:'text',text:text+'!'}]}]) {
    const source = [...read('one', text), ...read('two', text), ...read('three', text)];
    Object.assign(source[3], change);
    assert.equal(projectToolContext(source, 5000, 10000).messages[5].content[0].text, text);
  }
});

test('short read receipts stay intact rather than expanding', () => {
  const source = [...read('one', 'x'.repeat(191)), ...read('two', 'x'.repeat(191))];
  assert.equal(projectToolContext(source, 5000, 10000).messages, source);
});
