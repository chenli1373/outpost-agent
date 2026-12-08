import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';
import { existsSync } from 'node:fs';
import { resolve } from 'node:path';
import { registerCreateOnlyWrite } from './create-only-write.mts';

const list = (value: string | undefined) =>
  new Set((value ?? '').split(',').map(item => item.trim()).filter(Boolean));

const roots = (value: string | undefined) =>
  (value ?? '').split(',').map(item => item.trim()).filter(Boolean).map(item => resolve(item));

const under = (path: string, allowed: string[]) =>
  allowed.some(root => path === root || path.startsWith(`${root}/`));

const pathArg = (input: Record<string, unknown>) =>
  typeof input.path === 'string' && input.path.trim() ? resolve(input.path) : null;

export default function (pi: ExtensionAPI) {
  registerCreateOnlyWrite(pi);
  const allowedRoots = roots(process.env.PERSONAL_AI_ALLOWED_ROOTS);
  const writableRoots = roots(process.env.PERSONAL_AI_WRITABLE_ROOTS);
  const protectedRoots = roots(process.env.PERSONAL_AI_PROTECTED_ROOTS);
  const allowedCommands = list(process.env.PERSONAL_AI_ALLOWED_COMMANDS);
  const maxCalls = Number.parseInt(process.env.PERSONAL_AI_MAX_TOOL_CALLS ?? '', 10);
  let calls = 0;

  const deny = (reason: string) => ({ block: true, reason });
  const checkPath = (input: Record<string, unknown>, write: boolean) => {
    const path = pathArg(input);
    if (!path) return 'path_required';
    const rootsToCheck = write ? writableRoots : allowedRoots;
    if (rootsToCheck.length === 0 || !under(path, rootsToCheck)) {
      return write ? 'write_path_outside_authorized_roots' : 'path_outside_authorized_roots';
    }
    if (write && protectedRoots.some(root => under(path, [root]))) return 'protected_path';
    return undefined;
  };

  pi.on('tool_call', async event => {
    if (Number.isSafeInteger(maxCalls) && maxCalls >= 0 && calls >= maxCalls) {
      return deny('tool_budget_exhausted');
    }

    const input = event.input as Record<string, unknown>;
    let reason: string | undefined;
    if (event.toolName === 'read') {
      reason = checkPath(input, false);
    } else if (event.toolName === 'edit') {
      reason = checkPath(input, true);
      if (!reason && (typeof input.oldText !== 'string' || typeof input.newText !== 'string')) {
        reason = 'edit_requires_old_and_new_text';
      }
    } else if (event.toolName === 'write') {
      reason = checkPath(input, true);
      if (!reason && typeof input.content !== 'string') reason = 'content_required';
      if (!reason && typeof input.path === 'string' && existsSync(resolve(input.path))) {
        reason = 'overwrite_requires_explicit_authorization';
      }
    } else if (event.toolName === 'bash') {
      const command = input.command;
      if (typeof command !== 'string' || !command.trim()) reason = 'command_required';
      else if ([...allowedCommands].length === 0 || !allowedCommands.has(command.trim().split(/\s+/, 1)[0])) {
        reason = 'command_not_authorized';
      } else if (/[;|&><`$]/.test(command)) {
        reason = 'shell_operator_not_authorized';
      } else if (typeof input.cwd === 'string' && (allowedRoots.length === 0 || !under(resolve(input.cwd), allowedRoots))) {
        reason = 'working_directory_outside_authorized_roots';
      }
    } else {
      reason = 'unsupported_tool';
    }

    if (reason) return deny(reason);
    calls += 1;
    return undefined;
  });
}
