import type { ContextEvent } from '@earendil-works/pi-coding-agent';

const toolResultChars = 2400;
const truncationNote = '\n...[工具结果已截断，原文保留在会话记录中]';
const omittedNote = '[较早工具结果已移出当前上下文；未显示部分不能视为已阅读。原调用参数仍可定位来源]';

// Fixed numeric buckets only: diagnostic events must never copy prompts or arguments.
export function contextBreakdown(messages: ContextEvent['messages']) {
  const result = { message_count: messages.length, system_bytes: 0, user_bytes: 0,
    assistant_text_bytes: 0, assistant_thinking_bytes: 0, assistant_tool_calls_bytes: 0,
    tool_result_bytes: 0, other_bytes: 0, framing_bytes: 2 + Math.max(0, messages.length - 1) };
  const bytes = (value: unknown) => Buffer.byteLength(JSON.stringify(value), 'utf8');
  for (const message of messages) {
    const size = bytes(message);
    if (message.role === 'system') result.system_bytes += size;
    else if (message.role === 'user') result.user_bytes += size;
    else if (message.role === 'toolResult') result.tool_result_bytes += size;
    else if (message.role === 'assistant') {
      let parts = 0;
      for (const part of message.content) {
        const partBytes = bytes(part);
        parts += partBytes;
        if (part.type === 'text') result.assistant_text_bytes += partBytes;
        else if (part.type === 'thinking') result.assistant_thinking_bytes += partBytes;
        else if (part.type === 'toolCall') result.assistant_tool_calls_bytes += partBytes;
        else result.other_bytes += partBytes;
      }
      result.framing_bytes += size - parts;
    } else result.other_bytes += size;
  }
  return result;
}

export class ContextProjectionLimit extends Error {
  readonly breakdown: { source: ReturnType<typeof contextBreakdown>; floor_view: ReturnType<typeof contextBreakdown> };
  constructor(source: ContextEvent['messages'], floor: ContextEvent['messages']) {
    super('context_limit');
    this.breakdown = { source: contextBreakdown(source), floor_view: contextBreakdown(floor) };
  }
}

export type SkillPage = { version: string; invocation_digest: string; offset: number };

function projectSkillRepetitions(source: ContextEvent['messages'], visible: ContextEvent['messages'],
  keepBodies: ReadonlySet<string>, preferLatest = false) {
  const seen = new Map<string, number>();
  let projected = visible;
  for (let step = 0; step < source.length; step++) {
    const index = preferLatest ? source.length - 1 - step : step;
    const message = source[index];
    if (message.role !== 'toolResult' || message.toolName !== 'skill' || message.isError) continue;
    const skill = (message.details as { skill?: SkillPage } | undefined)?.skill;
    const part = message.content[0];
    if (!skill || message.content.length !== 1 || part?.type !== 'text') continue;
    const headerEnd = part.text.indexOf('\n') + 1;
    if (!headerEnd) continue;
    const key = JSON.stringify([skill.version, skill.invocation_digest, skill.offset, part.text.slice(headerEnd)]);
    const previous = seen.get(key);
    if (previous === undefined) {
      seen.set(key, index);
      continue;
    }
    // The batch response must survive a later projection without depending on history.
    const moveToBatch = !preferLatest && keepBodies.has(message.toolCallId);
    if (moveToBatch) seen.set(key, index);
    const replaceIndex = moveToBatch ? previous : index;
    const result = visible[replaceIndex];
    if (result.role !== 'toolResult' || keepBodies.has(result.toolCallId)) continue;
    const text = preferLatest || moveToBatch ? '[相同 Skill 页已合并至后续结果]'
      : part.text.slice(0, headerEnd) + '[相同正文页已在当前上下文中]';
    const originalText = result.content[0];
    if (originalText?.type !== 'text') continue;
    const before = JSON.stringify(originalText.text);
    const after = JSON.stringify(text);
    const charsBefore = [...before].length;
    const charsAfter = [...after].length;
    if (charsAfter > charsBefore) continue;
    const bytesBefore = Buffer.byteLength(before);
    const bytesAfter = Buffer.byteLength(after);
    if (bytesAfter > bytesBefore || (charsAfter === charsBefore && bytesAfter === bytesBefore)) continue;
    if (projected === visible) projected = visible.slice();
    projected[replaceIndex] = { ...result, content: [{ type: 'text', text }] };
  }
  return projected;
}

// Compare completed reads in this request only. Never memoize execution or change the session log.
function projectRepeatedReads(source: ContextEvent['messages'], visible: ContextEvent['messages'],
  batchCalls: ReadonlySet<string>) {
  const calls = new Map<string, string>();
  const previous = new Map<string, string>();
  let projected = visible;
  for (const [index, message] of source.entries()) {
    if (message.role === 'assistant') {
      for (const part of message.content) {
        if (part.type !== 'toolCall' || part.name !== 'read') continue;
        const { path, offset, limit, query, depth, glob, view, compareTo } = part.arguments;
        if (typeof path === 'string' && path) calls.set(part.id, JSON.stringify([path, offset, limit, query, depth, glob, view, compareTo]));
      }
    }
    if (message.role !== 'toolResult' || message.toolName !== 'read') continue;
    const key = calls.get(message.toolCallId);
    if (!key) continue;
    const part = message.content[0];
    if (message.isError || (message.details && !isProjectView(message.details)) || message.content.length !== 1 || part?.type !== 'text' ||
        part.text.startsWith('[Read image file ') || part.text.length < 192) {
      previous.delete(key);
      continue;
    }
    const result = visible[index];
    if (result.role === 'toolResult' && previous.get(key) === part.text && !batchCalls.has(message.toolCallId)) {
      if (projected === visible) projected = visible.slice();
      projected[index] = { ...result, content: [{ type: 'text',
        text: '[已重新读取。系统逐字比对了本次和上次同路径、同范围的返回文本，完全一致。两份原文均保留，本次省略重复正文。]' }] };
    }
    previous.set(key, part.text);
  }
  return projected;
}

// Coordinates are only a request view of intact default text reads.
function presentReadCoordinates(source: ContextEvent['messages'], visible: ContextEvent['messages'],
  fixedCalls: ReadonlySet<string>) {
  const defaultReads = new Set(source.flatMap(message => message.role !== 'assistant' ? [] :
    message.content.flatMap(part => part.type === 'toolCall' && part.name === 'read' &&
      part.arguments.offset === undefined && part.arguments.limit === undefined ? [part.id] : [])));
  let result = visible;
  for (const [index, raw] of source.entries()) {
    const message = visible[index];
    if (raw.role !== 'toolResult' || raw.toolName !== 'read' || raw.isError || raw.details ||
        !defaultReads.has(raw.toolCallId) || fixedCalls.has(raw.toolCallId) ||
        message.role !== 'toolResult' || message.content !== raw.content || raw.content.length !== 1) continue;
    const part = raw.content[0];
    if (part.type !== 'text' || part.text.startsWith('[Read image file ') ||
        !part.text.replace(/\n$/, '').includes('\n')) continue;
    const lines = part.text.replace(/\r\n/g, '\n').replace(/\n$/, '').split('\n');
    const text = '[原文行号｜制表符后为该行正文]\n' + lines.map((line, index) => `${index + 1}\t${line}`).join('\n');
    if (result === visible) result = visible.slice();
    result[index] = { ...message, content: [{ ...part, text }] };
  }
  return result;
}

function isProjectView(details: unknown) {
  return !!details && typeof details === 'object' && 'projectView' in details && details.projectView === true;
}

export function projectToolContext(messages: ContextEvent['messages'], maxChars: number, maxBytes: number,
  fixedCalls: ReadonlySet<string> = new Set(), batchCalls = fixedCalls) {
  const original = messages;
  if (messages.some(message => message.role === 'toolResult' &&
      ('details' in message || 'usage' in message || 'nestedCalls' in message))) {
    messages = messages.map(message => {
      if (message.role !== 'toolResult') return message;
      // These session/UI fields are not sent by Pi's provider serializers.
      const { details, usage, nestedCalls, ...visible } = message;
      return visible;
    });
  }
  const fits = (items: ContextEvent['messages']) => {
    const text = JSON.stringify(items);
    return [...text].length <= maxChars && Buffer.byteLength(text, 'utf8') <= maxBytes;
  };
  const view = (items: ContextEvent['messages'], compacted: boolean) => {
    const numbered = presentReadCoordinates(original, items, fixedCalls);
    return { messages: numbered !== items && fits(numbered) ? numbered : items, compacted };
  };
  // Only reference an earlier read if its entire text still fits. Under pressure use normal paging.
  const skills = projectSkillRepetitions(original, messages, batchCalls);
  const deduplicated = projectRepeatedReads(original, skills, batchCalls);
  if (deduplicated !== messages && fits(deduplicated)) return view(deduplicated, false);
  if (fits(messages)) return view(messages, false);
  // Under pressure, keep the copy that would receive the largest allocation.
  const compactable = projectSkillRepetitions(original, messages, batchCalls, true);
  if (compactable !== messages && fits(compactable)) return view(compactable, false);
  // Only tool text is expendable here. User instructions, call IDs and non-text blocks remain intact.
  let low = compactable.reduce((sum, message) => sum + (message.role === 'toolResult' && !fixedCalls.has(message.toolCallId)
    ? Math.min(omittedNote.length, message.content.reduce((n, part) =>
      n + (part.type === 'text' ? part.text.length : 0), 0)) : 0), 0);
  // Offsets in a filtered view refer to the source, never to displayed lines.
  const views = new Set(original.flatMap(m => m.role === 'toolResult' && isProjectView(m.details) ? [m.toolCallId] : []));
  const floor = allocateToolText({ type: 'context', messages: compactable }, low, fixedCalls, views).messages;
  let high = compactable.reduce((sum, message) => sum + (message.role === 'toolResult' && !fixedCalls.has(message.toolCallId)
    ? message.content.reduce((n, part) => n + (part.type === 'text' ? part.text.length : 0), 0) : 0), 0);
  let best: ContextEvent['messages'] | undefined;
  while (low <= high) {
    const middle = Math.floor((low + high) / 2);
    const candidate = allocateToolText({ type: 'context', messages: compactable }, middle, fixedCalls, views).messages;
    if (fits(candidate)) {
      best = candidate;
      low = middle + 1;
    } else high = middle - 1;
  }
  if (!best) throw new ContextProjectionLimit(messages, floor);
  return view(best, true);
}

function allocateToolText(event: ContextEvent, totalToolResultChars: number, fixedCalls: ReadonlySet<string>, views: ReadonlySet<string>) {
  const readOffsets = new Map<string, number>();
  const skillOffsets = new Map<string, number>();
  for (const message of event.messages) {
    if (message.role !== 'assistant') continue;
    for (const part of message.content) {
      if (part.type !== 'toolCall') continue;
      if (part.name === 'read') {
        const offset = part.arguments.offset ?? 1;
        if (Number.isSafeInteger(offset) && offset >= 0) readOffsets.set(part.id, Math.max(1, offset));
      } else if (part.name === 'skill') {
        const offset = part.arguments.offset ?? 0;
        if (Number.isSafeInteger(offset) && offset >= 0) skillOffsets.set(part.id, offset);
      }
    }
  }
  const minimumText = (message: typeof event.messages[number]) => message.role === 'toolResult' && !fixedCalls.has(message.toolCallId)
    ? Math.min(omittedNote.length, message.content.reduce((total, part) =>
      total + (part.type === 'text' ? part.text.length : 0), 0)) : 0;
  let reserved = event.messages.reduce((total, message) => total + minimumText(message), 0);
  let budget = totalToolResultChars;
  // Allocate text to newer results first without reordering call/result pairs.
  const messages = event.messages.toReversed().map(message => {
    if (message.role !== 'toolResult' || fixedCalls.has(message.toolCallId)) return message;
    const textChars = message.content.reduce((total, part) =>
      total + (part.type === 'text' ? part.text.length : 0), 0);
    reserved -= minimumText(message);
    // Preserve a fitting native page, including its continuation marker, without a second pagination.
    // Reserve room for earlier result notices; all text stays inside the shared budget.
    const available = Math.max(0, budget - reserved);
    const pageable = (message.toolName === 'read' || message.toolName === 'skill') && !message.isError;
    const limit = pageable
      ? available : Math.min(toolResultChars, available);
    if (textChars <= limit) {
      budget -= textChars;
      return message;
    }
    const part = message.content[0];
    const skillOffset = skillOffsets.get(message.toolCallId);
    if (message.toolName === 'skill' && !message.isError && skillOffset !== undefined &&
        message.content.length === 1 && part?.type === 'text') {
      const headerEnd = part.text.indexOf('\n') + 1;
      const footer = /\n\[Skill 正文(?:未读完|已裁剪)。继续使用相同名称和参数，设置 offset=\d+。\]$/.exec(part.text);
      const hint = (offset: number) => `\n[Skill 正文已裁剪。继续使用相同名称和参数，设置 offset=${offset}。]`;
      if (headerEnd && part.text.startsWith('已加载项目 Skill ')) {
        const body = part.text.slice(headerEnd, footer?.index);
        let end = headerEnd;
        let next = skillOffset;
        const hintOverhead = hint(0).length - 1;
        for (const character of body) {
          if (end + character.length + hintOverhead + String(next + 1).length > limit) break;
          end += character.length;
          next++;
        }
        const text = end > headerEnd ? part.text.slice(0, end) + hint(next) : omittedNote.slice(0, limit);
        budget -= text.length;
        return { ...message, content: [{ ...part, text }] };
      }
    }
    if (limit <= truncationNote.length) {
      const note = omittedNote.slice(0, Math.min(budget, Math.max(minimumText(message), available)));
      budget -= note.length;
      return { ...message, content: [{ type: 'text' as const, text: note },
        ...message.content.filter(part => part.type !== 'text')] };
    }

    const offset = views.has(message.toolCallId) ? undefined : readOffsets.get(message.toolCallId);
    if (message.toolName === 'read' && !message.isError && offset !== undefined &&
        message.content.length === 1 && part?.type === 'text') {
      const readHint = '\n如需继续，请用相同路径调用 read，设置 offset=';
      const limitBeforeHint = limit - truncationNote.length - readHint.length - String(Number.MAX_SAFE_INTEGER).length - 1;
      const footer = /\n\n\[(?:Showing lines |\d+ more lines in file\. )[^\n]*Use offset=(\d+) to continue\.\]$/.exec(part.text);
      if (footer) {
        const text = part.text.slice(0, footer.index) + truncationNote + readHint + footer[1] + '。';
        if (text.length <= limit) {
          budget -= text.length;
          return { ...message, content: [{ ...part, text }] };
        }
      }
      const end = Math.min(limitBeforeHint, footer ? footer.index - 1 : part.text.length);
      const firstBreak = part.text.indexOf('\n');
      const lineBreak = end >= 0 ? part.text.lastIndexOf('\n', end) : -1;
      // A long first line can fit with the actual offset even when the conservative estimate rejects it.
      const split = lineBreak >= 0 ? lineBreak : firstBreak;
      if (split >= 0 && (!footer || split < footer.index)) {
        const prefix = part.text.slice(0, split);
        const nextOffset = offset + prefix.split('\n').length;
        const text = prefix + truncationNote + readHint + nextOffset + '。';
        if (Number.isSafeInteger(nextOffset) && text.length <= limit) {
          budget -= text.length;
          return { ...message, content: [{ ...part, text }] };
        }
      }
      const firstLineLength = firstBreak < 0 ? part.text.length : firstBreak;
      const note = `\n...[工具结果已截断，第 ${offset} 行仅保留开头。增大 offset 会跳过本行余下内容，原文保留在会话记录中]`;
      if (note.length < limit && firstLineLength > limitBeforeHint) {
        const prefix = part.text.slice(0, Math.min(firstLineLength - 1, limit - note.length))
          .replace(/[\uD800-\uDBFF]$/, '');
        const text = prefix + note;
        budget -= text.length;
        return { ...message, content: [{ ...part, text }] };
      }
    }

    let remaining = limit - truncationNote.length;
    let marked = false;
    const content = message.content.flatMap(part => {
      if (part.type !== 'text') return [part];
      if (marked) return [];
      if (part.text.length <= remaining) {
        remaining -= part.text.length;
        return [part];
      }
      marked = true;
      const prefix = part.text.slice(0, remaining).replace(/[\uD800-\uDBFF]$/, '');
      return [{ ...part, text: prefix + truncationNote }];
    });
    budget -= limit;
    return { ...message, content };
  }).reverse();
  return { messages };
}
