import assert from 'node:assert/strict';
import { test } from 'node:test';
import { registerReviewedBash } from '../../src/pi/reviewed-bash.mts';

function tool(approved, runInDocker) {
  let registered;
  registerReviewedBash({ registerTool(value) { registered = value; } }, approved, runInDocker);
  return registered;
}

test('bash requires this call approval and consumes it once', async () => {
  const approvals = new Map([['approved', undefined]]);
  const bash = tool(approvals);
  const args = { command: "printf 'ok'", timeout: 2 };
  const ctx = { cwd: process.cwd() };
  assert.equal((await bash.execute('other', args, undefined, undefined, ctx)).isError, true);
  const result = await bash.execute('approved', args, undefined, undefined, ctx);
  assert.equal(result.isError, undefined);
  assert.match(result.content[0].text, /ok/);
  assert.equal((await bash.execute('approved', args, undefined, undefined, ctx)).isError, true);
});

test('approved exec argv is quoted literally and model command is not run', async () => {
  const literal = "空格 ' 引号 $(printf injected); &";
  const approvals = new Map([['script', ['/usr/bin/printf', '%s', literal]]]);
  const result = await tool(approvals).execute('script',
    { command: 'exit 99', timeout: 2 }, undefined, undefined, { cwd: process.cwd() });
  assert.equal(result.isError, undefined);
  assert.equal(result.content[0].text, literal);
});


test('approved Docker execution receives only the reviewed call id and the cancellation signal', async () => {
  const approvals = new Map([['sandbox', 'docker']]);
  const controller = new AbortController();
  const bash = tool(approvals, async (id, signal) => {
    assert.equal(id, 'sandbox');
    assert.equal(signal, controller.signal);
    return { allowed: true, status: 'ok', text: '/work' };
  });
  const args = { command: 'exit 99', timeout: 1 };
  const ctx = { cwd: process.cwd() };
  const result = await bash.execute('sandbox', args, controller.signal, undefined, ctx);
  assert.equal(result.isError, false);
  assert.equal(result.content[0].text, '/work');
  assert.equal((await bash.execute('sandbox', args, controller.signal, undefined, ctx)).isError, true);
});
