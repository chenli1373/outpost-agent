#!/usr/bin/env node
/**
 * Linux UI smoke test without Playwright.
 * Uses Firefox's built-in WebDriver BiDi and Node's built-in WebSocket.
 */
import { existsSync } from 'node:fs';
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
      }, timeoutMs).unref();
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
  await browser.bidi.evaluate(browser.context, `(() => {
    const node = document.querySelector(${JSON.stringify(selector)});
    if (!node?.getClientRects().length || node.disabled) throw Error('按钮不可用：${selector}');
    node.click();
  })()`);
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
async function resize(browser, width) {
  await browser.bidi.command('browsingContext.setViewport', {context:browser.context, viewport:{width,height:780}});
  await waitFor(() => browser.bidi.evaluate(browser.context, `innerWidth === ${width}`), '调整窗口');
}
async function offlineSmoke(browser) {
  await resize(browser, 1200);
  await navigate(browser, `file://${join(root, 'frontend/prototypes/index.html')}`);
  await assertPage(browser, `document.title.includes('Outpost')`, '标题不正确');
  await assertPage(browser, `document.querySelector('.conversation')?.textContent`, '会话区域未显示');
  await assertPage(browser, `document.querySelector('h1')?.textContent==='主会话'`, '离线默认入口不是主会话');
  await assertPage(browser, `![...document.querySelectorAll('nav button')].some(button=>button.textContent.includes('日常聊天'))`, '界面仍暴露旧的日常聊天术语');
  await assertPage(browser, `![...document.querySelectorAll('nav button')].some(button=>button.textContent.includes('工作总会话'))`, '界面仍暴露工作总会话');
  await assertPage(browser, `[...document.querySelectorAll('nav button')].some(button=>button.textContent.includes('主动消息'))`, '主动消息入口缺失');
  await fill(browser, 'textarea', '保留草稿');
  await browser.bidi.evaluate(browser.context, `document.dispatchEvent(new KeyboardEvent('keydown',{key:'k',ctrlKey:true,bubbles:true}))`);
  await assertPage(browser, `document.querySelector('dialog')?.open`, '快速查找没有打开');
  await click(browser, '#close');
  await click(browser, 'button[data-layout="a"]');
  await browser.bidi.evaluate(browser.context, `([...document.querySelectorAll('nav button')].find(e=>e.textContent.includes('工作进展')))?.click()`);
  await browser.bidi.evaluate(browser.context, `([...document.querySelectorAll('nav button')].find(e=>e.textContent==='产物'))?.click()`);
  await assertPage(browser, `document.querySelector('#details')?.textContent.includes('主要发现')`, '产物详情没有打开');
  await click(browser, '#details button[aria-pressed="false"]');
  await click(browser, '#details .primary');
  await assertPage(browser, `document.querySelector('textarea').value.includes('保留草稿\\n请基于《调研报告》第 1 版')`, '切换到修改入口后草稿丢失');
  await assertPage(browser, `document.querySelector('#connectionStatus').hidden`, '演示误报已连接');
  await assertPage(browser, `document.documentElement.scrollWidth <= window.innerWidth`, '离线工作台出现横向溢出');
  await screenshot(browser, 'layout-firefox.png');
  for (const width of [1200,820,375]) {
    await resize(browser,width);
    for (const layout of 'abc') {
      if (!await browser.bidi.evaluate(browser.context, `!!document.querySelector('.sidebar').offsetWidth`)) await click(browser,'#menu');
      await click(browser,`button[data-layout="${layout}"]`);
      await assertPage(browser,`document.body.dataset.layout==='${layout}' && document.documentElement.scrollWidth<=innerWidth`,`${width}px 布局 ${layout} 溢出`);
    }
  }
  console.log('offline UI smoke passed');
}
async function liveSmoke(browser) {
  const launcher = process.env.OUTPOST_SMOKE_LAUNCHER || (existsSync(join(root, 'outpost-dev.sh')) ? './outpost-dev.sh' : './outpost.sh');
  const child = spawn(launcher, ['--preview', '--max-model-calls', '1'], { cwd: root, env: { ...process.env, OUTPOST_LAUNCH_MODE: 'dev' }, stdio: ['ignore', 'pipe', 'pipe'] });
  let url = '';
  child.stdout.setEncoding('utf8');
  child.stdout.on('data', data => { const found = data.match(/https?:\/\/127\.0\.0\.1:\d+\/#[^\s]+/); if (found) url = found[0]; });
  try {
    await waitFor(() => url, 'Outpost 预览地址', 30_000);
    await resize(browser,1200);
    await navigate(browser, url);
    const connected = () => text(browser,'#connectionStatus').then(value=>value==='已连接');
    await waitFor(connected,'工作台连接');
    await assertPage(browser, `document.querySelector('#connectionStatus')?.textContent==='已连接'`, '连接状态没有显示为已连接');
    await assertPage(browser, `document.documentElement.dataset.live==="true" && document.documentElement.dataset.mode==="development"`, '没有加载实时工作台');
    const response = await fetch(url.replace(/#.*$/, '') + 'chat');
    if (response.status !== 403) throw new Error(`无口令请求应被拒绝，得到 ${response.status}`);
    await fill(browser,'textarea','未发送的草稿');
    await click(browser,'nav .nested-nav-item');
    await assertPage(browser,`document.querySelector('h1').textContent==='工作进展' && !document.querySelector('textarea').value`, '工作区混入日常草稿');
    await assertPage(browser, `document.querySelector('.hub-shortcuts button')?.textContent==='查看未完成的工作'`, '工作台缺少继续入口');
    await browser.bidi.evaluate(browser.context, `(() => {
      const input=document.querySelector('textarea');
      input.value='中文选词';
      input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',isComposing:true,bubbles:true}));
    })()`);
    await assertPage(browser,`document.querySelector('textarea').value==='中文选词' && !document.querySelector('.message.user')`, '选词时误发送');
    await fill(browser,'textarea','');
    await click(browser,'#menu');
    await assertPage(browser,`!document.querySelector('.sidebar').offsetWidth && document.querySelector('h1').textContent==='工作进展'`,'收起侧栏');
    await click(browser,'#menu');
    await click(browser,'.hub-shortcuts button');
    await waitFor(()=>browser.bidi.evaluate(browser.context, `!!document.querySelector('.message.assistant')`), '工作总览');
    await fill(browser,'textarea','给读书会项目写一份邀请，限三十字。');
    await click(browser,'#sendButton');
    await waitFor(()=>text(browser,'.conversation').then(t=>t.includes('确认新建工作')), '提交前确认');
    await screenshot(browser,'hub-firefox.png');
    await fill(browser,'textarea','工作区草稿');
    await click(browser,'#sessions .quiet-button');
    await assertPage(browser,`!document.querySelector('textarea').value && !document.querySelector('.message.user')`, '新工作对话混入原稿');
    // A clean live runtime may have no persisted work session yet. The
    // current work view is allowed to start empty; the main-session draft is
    // checked after returning below, where the user can see it again.
    await click(browser,'nav .area-item:first-child');
    await assertPage(browser,`document.querySelector('textarea').value==='未发送的草稿' && !document.querySelector('.conversation').textContent.includes('读书会')`, '切回主会话时工作消息串入');
    // Simulate transport loss locally. Never forward a write during this test.
    await browser.bidi.evaluate(browser.context, `(() => {
      const read = window.fetch.bind(window);
      window.writes = 0;
      window.fetch = (url,options) => {
        if (!options?.method || options.method==='GET') return read(url,options);
        window.writes++;
        return Promise.reject(new TypeError('offline'));
      };
    })()`);
    await click(browser,'#sendButton');
    await waitFor(()=>text(browser,'#connectionStatus').then(t=>t==='暂时断开'),'断线提示');
    await assertPage(browser,`window.writes===1 && document.querySelector('#sendButton').disabled && document.querySelector('#delegate').disabled && document.documentElement.scrollWidth<=innerWidth`,'断线时未保护输入或布局溢出');
    await screenshot(browser,'disconnected-firefox.png');
    await click(browser,'#connectionRetry');
    await waitFor(connected,'重新连接');
    await assertPage(browser,`window.writes===1 && !document.querySelector('#sendButton').disabled && document.querySelector('textarea').value==='未发送的草稿'`,'重连时重复发送或草稿丢失');
    console.log('live Firefox smoke passed');
  } finally {
    if (child.exitCode === null && !child.signalCode) {
      child.kill('SIGINT');
      await new Promise(resolve => child.once('exit', resolve));
    }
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
