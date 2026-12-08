import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';

export default function responsesUsage(pi: ExtensionAPI) {
  let reasoningTokens: number | undefined;
  pi.on('provider_stream_event', (event) => {
    if (event.api === 'openai-completions') {
      const usage = (event.data as { usage?: { completion_tokens?: number; completion_tokens_details?: { reasoning_tokens?: number } } } | null)?.usage;
      if (!usage) return;
      const count = usage.completion_tokens_details?.reasoning_tokens;
      reasoningTokens = typeof count === 'number' && Number.isSafeInteger(count) && count >= 0 &&
        typeof usage.completion_tokens === 'number' && Number.isSafeInteger(usage.completion_tokens) && count <= usage.completion_tokens
        ? count : undefined;
      return;
    }
    if (event.api !== 'openai-responses') return;
    const data = event.data as { type?: string; response?: { usage?: {
      output_tokens?: number; output_tokens_details?: { reasoning_tokens?: number };
    } } } | null;
    if (data?.type !== 'response.completed' && data?.type !== 'response.incomplete') return;
    const usage = data.response?.usage;
    const count = usage?.output_tokens_details?.reasoning_tokens;
    reasoningTokens = typeof count === 'number' && Number.isSafeInteger(count) && count >= 0 &&
      typeof usage?.output_tokens === 'number' && Number.isSafeInteger(usage.output_tokens) && count <= usage.output_tokens
      ? count : undefined;
  });
  pi.on('message_end', ({ message }) => {
    if (message.role !== 'assistant' || !['openai-responses', 'openai-completions'].includes(message.api)) return;
    // Pi normalizes omitted reasoning usage to zero. Restore the provider's distinction before RPC serialization.
    const count = reasoningTokens;
    reasoningTokens = undefined;
    return { message: { ...message, usage: { ...message.usage, reasoningTokens: count } } };
  });
}
