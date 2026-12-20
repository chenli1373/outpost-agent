import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';

// Only the isolated, tool-free document worker receives this reference.
export default function approvedDocument(pi: ExtensionAPI) {
  const file_id = process.env.PERSONAL_AI_DOCUMENT_ID;
  pi.on('before_provider_request', ({payload}, ctx) => {
    const request = payload as { model: string; messages: {role: string; content: unknown}[] };
    const last = request.messages?.at(-1);
    const text = Array.isArray(last?.content) && last.content.length === 1 && last.content[0]?.type === 'text'
      ? last.content[0].text : last?.content;
    if (!file_id || !/^[A-Za-z0-9_-]{1,256}$/.test(file_id) || request.model !== 'deepseek-flash' ||
        last?.role !== 'user' || typeof text !== 'string') {
      ctx.abort();
      return {messages: []};
    }
    const content = [{type: 'file', file_id}, {type: 'text', text}];
    return {...request, messages: [...request.messages.slice(0, -1), {...last, content}]};
  });
}
