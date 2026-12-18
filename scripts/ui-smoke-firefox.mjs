#!/usr/bin/env node
/**
 * Linux UI smoke test without Playwright.
 * Uses Firefox's built-in WebDriver BiDi and Node's built-in WebSocket.
 */
import { createServer } from 'node:net';
import { mkdtemp, mkdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawn } from 'node:child_process';

const root = resolve(import.meta.dirname, '..');
const firefox = process.env.FIREFOX || '/usr/bin/firefox';
const screenshotDir = resolve(process.env.ACCEPTANCE_DIR || '.acceptance');
const timeoutMs = 12_000;

function wait(ms) { return new Promise(resolve => setTimeout(resolve, ms)); }
function freePort() {
  return new Promise((resolve, reject) => {
    const server = createServer();
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port;
      server.close(() => resolve(port));
    });
  });
}
async function waitFor(fn, label, timeout = timeoutMs) {
  const start = Date.now();
  while (Date.now() - start < timeout) {
    try { const value = await fn(); if (value) return value; } catch {}
    await wait(100);
  }
  throw new Error(`等待${label}超时`);
}

class Bidi {
  constructor(socket) {
    this.socket = socket;
    this.buffer = '';
    this.pending = new Map();
    this.nextId = 1;
    socket.onmessage = event => {
      const message = JSON.parse(event.data);
      if (message.id && this.pending.has(message.id)) {
        const { resolve, reject } = this.pending.get(message.id);
        this.pending.delete(message.id);
        message.error ? reject(new Error(message.message || message.error)) : resolve(message.result);
      }
    };
  }
  command(method, params = {}) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.socket.send(JSON.stringify({ id, method, params }));
      setTimeout(() => {
        if (this.pending.delete(id)) reject(new Error(`${method} 超时`));
      }, timeoutMs);
    });
  }
  async evaluate(context, expression) {
    const result = await this.command('script.evaluate', {
      expression, target: { context }, awaitPromise: true, resultOwnership: 'none'
    });
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.text || '页面脚本失败');
    return result.result?.value;
  }
}

async function startFirefox() {
  const profile = await mkdtemp(join(tmpdir(), 'outpost-ui-firefox-'));
  const port = await freePort();
  const process = spawn(firefox, [
    '--headless', '--no-remote', '--new-instance', '--remote-debugging-port', String(port),
    '--profile', profile, 'about:blank'
  ], { stdio: 'ignore' });
  await waitFor(async () => {
    try { const response = await fetch(`http://127.0.0.1:${port}/session`); return response.status === 400; }
    catch { return false; }
  }, 'Firefox WebDriver BiDi');
  const socket = new WebSocket(`ws://127.0.0.1:${port}/session`);
  await new Promise((resolve, reject) => { socket.onopen = resolve; socket.onerror = reject; });
  const bidi = new Bidi(socket);
  const session = await bidi.command('session.new', { capabilities: {} });
  const context = (await bidi.command('browsingContext.getTree')).contexts[0].context;
  return { process, profile, socket, bidi, context, sessionId: session.sessionId };
}
async function stopFirefox(browser) {
  try { await browser.bidi.command('session.end'); } catch {}
  browser.socket.close();
  browser.process.kill('SIGTERM');
  await new Promise(resolve => browser.process.once('exit', resolve));
  await rm(browser.profile, { recursive: true, force: true });
}
async function navigate(browser, url) {
  await browser.bidi.command('browsingContext.navigate', { context: browser.context, url, wait: 'complete' });
}
async function click(browser, selector) {
  await browser.bidi.evaluate(browser.context, `document.querySelector(${JSON.stringify(selector)})?.click()`);
}
async function fill(browser, selector, text) {
  await browser.bidi.evaluate(browser.context, `(() => { const e=document.querySelector(${JSON.stringify(selector)}); e.focus(); e.value=${JSON.stringify(text)}; e.dispatchEvent(new Event('input',{bubbles:true})); })()`);
}
async function text(browser, selector) {
  return browser.bidi.evaluate(browser.context, `document.querySelector(${JSON.stringify(selector)})?.textContent || ''`);
}
async function assertPage(browser, expression, message) {
  const result = await browser.bidi.evaluate(browser.context, expression);
  if (!result) throw new Error(message);
}
async function screenshot(browser, name) {
  const result = await browser.bidi.command('browsingContext.captureScreenshot', { context: browser.context, format: { type: 'png' } });
  await writeFile(join(screenshotDir, name), Buffer.from(result.data, 'base64'));
}
async function offlineSmoke(browser) {
  await navigate(browser, `file://${join(root, 'frontend/prototypes/index.html')}`);
  await assertPage(browser, `document.title.includes('Outpost')`, '标题不正确');
  await assertPage(browser, `document.querySelector('.conversation')?.textContent`, '会话区域未显示');
  await fill(browser, 'textarea', '保留草稿');
  await browser.bidi.evaluate(browser.context, `document.dispatchEvent(new KeyboardEvent('keydown',{key:'k',ctrlKey:true,bubbles:true}))`);
  await assertPage(browser, `document.querySelector('dialog')?.open`, '快速查找没有打开');
  await click(browser, '#close');
  await click(browser, 'button[data-layout="a"]');
  await browser.bidi.evaluate(browser.context, `([...document.querySelectorAll('nav button')].find(e=>e.textContent==='产物'))?.click()`);
  await assertPage(browser, `document.querySelector('#details')?.textContent.includes('主要发现')`, '产物详情没有打开');
  await click(browser, '#details .primary');
  await click(browser, 'button[aria-pressed="false"]');
  await assertPage(browser, `document.querySelector('textarea').value.includes('保留草稿')`, '切换到修改入口后草稿丢失');
  await click(browser, '#theme');
  await assertPage(browser, `document.documentElement.scrollWidth <= window.innerWidth`, '离线工作台出现横向溢出');
  await screenshot(browser, 'layout-firefox.png');
  console.log('offline UI smoke passed');
}
async function liveSmoke(browser) {
  const child = spawn('./outpost-dev.sh', ['--preview', '--max-model-calls', '1'], { cwd: root, env: { ...process.env }, stdio: ['ignore', 'pipe', 'pipe'] });
  let url = '';
  child.stdout.setEncoding('utf8');
  child.stdout.on('data', data => { const found = data.match(/https?:\/\/127\.0\.0\.1:\d+\/#[^\s]+/); if (found) url = found[0]; });
  try {
    await waitFor(() => url, 'Outpost 预览地址', 30_000);
    await navigate(browser, url);
    await waitFor(() => text(browser, '.conversation').then(value => value.length > 0), '工作台加载');
    await wait(2500);
    await assertPage(browser, `document.querySelector('#connectionStatus')?.textContent==='已连接'`, '连接状态没有显示为已连接');
    await assertPage(browser, `document.querySelector('[data-live="true"]')`, '没有加载实时工作台');
    const response = await fetch(url.replace(/#.*$/, '') + 'chat');
    if (response.status !== 403) throw new Error(`无口令请求应被拒绝，得到 ${response.status}`);
    console.log('live Firefox smoke passed');
  } finally {
    child.kill('SIGINT');
    await new Promise(resolve => child.once('exit', resolve));
  }
}
await mkdir(screenshotDir, { recursive: true });
const browser = await startFirefox();
try {
  await offlineSmoke(browser);
  if (process.env.SKIP_LIVE !== '1') await liveSmoke(browser);
} finally {
  await stopFirefox(browser);
}
