import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { link, mkdir, mkdtemp, readFile, rm, stat, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { registerProjectFiles } from '../../src/pi/project-files.mts';

const digest = value => createHash('sha256').update(value).digest('hex');

test('reviewed project tools read and edit normally and refuse swapped links and directory identities', async () => {
  const base = await mkdtemp(join(tmpdir(), 'outpost-project-files-'));
  try {
    const root = join(base, 'project');
    await mkdir(root);
    const rootState = await stat(root, { bigint: true });
    const identity = `${rootState.dev}:${rootState.ino}`;
    const files = new Map();
    const tools = new Map();
    registerProjectFiles({ registerTool: tool => tools.set(tool.name, tool) }, ['read', 'edit', 'write'], files, new Map());
    const outside = join(base, 'outside.md');
    await writeFile(outside, 'outside');
    const target = join(root, 'docs', 'report.md');
    files.set('create', { root, identity, path: target, after_sha256: digest('first\n') });
    await tools.get('write').execute('create', { path: target, content: 'first\n' });
    files.set('read', { root, identity, path: target });
    const result = await tools.get('read').execute('read', { path: target });
    assert.match(result.content[0].text, /first/);
    files.set('edit', { root, identity, path: target, before_sha256: digest('first\n'), after_sha256: digest('second\n') });
    await tools.get('edit').execute('edit', { path: target, edits: [{ oldText: 'first', newText: 'second' }] });
    assert.equal(await readFile(target, 'utf8'), 'second\n');

    const fileLink = join(root, 'file-link');
    files.set('symlink', { root, identity, path: fileLink });
    await symlink(outside, fileLink);
    await assert.rejects(() => tools.get('read').execute('symlink', { path: fileLink }), { code: 'ELOOP' });
    const parentLink = join(root, 'parent-link');
    const escaped = join(parentLink, 'new.md');
    files.set('parent-link', { root, identity, path: escaped, after_sha256: digest('bad') });
    await symlink(base, parentLink);
    await assert.rejects(() => tools.get('write').execute('parent-link', { path: escaped, content: 'bad' }), { code: 'ENOTDIR' });
    await assert.rejects(() => stat(join(base, 'new.md')), { code: 'ENOENT' });
    const hardLink = join(root, 'hardlink');
    files.set('hardlink', { root, identity, path: hardLink });
    await link(outside, hardLink);
    await assert.rejects(() => tools.get('read').execute('hardlink', { path: hardLink }), /硬链接/);
    files.set('wrong-root', { root, identity: '0:0', path: target });
    await assert.rejects(() => tools.get('read').execute('wrong-root', { path: target }), /目录已变化/);
    assert.equal(await readFile(outside, 'utf8'), 'outside');
  } finally {
    await rm(base, { recursive: true, force: true });
  }
});
