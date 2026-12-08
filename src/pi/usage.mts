import type { RpcEventListener } from '@earendil-works/pi-coding-agent';

export function trackUsage() {
  let tokens: number | null = null;
  let missing = false;
  const names = { input: 'input', output: 'output', cache_read: 'cacheRead', cache_write: 'cacheWrite', reasoning: 'reasoningTokens' } as const;
  const totals: Record<string, number | null> = { input: null, output: null, cache_read: null, cache_write: null, reasoning: null };
  const missingFields = new Set<string>();
  const onEvent: RpcEventListener = event => {
    if (event.type !== 'message_end' || event.message.role !== 'assistant') return;
    const { api, usage } = event.message;
    const reported = ['openai-completions', 'openai-responses', 'openai-codex-responses', 'anthropic-messages'].includes(api) &&
      Number.isSafeInteger(usage?.totalTokens) && usage.totalTokens > 0;
    if (reported) {
      tokens = (tokens ?? 0) + usage.totalTokens;
    } else {
      missing = true;
    }
    for (const [name, source] of Object.entries(names)) {
      const value = name === 'reasoning' && !['openai-responses', 'openai-completions'].includes(api) ? undefined : usage?.[source];
      if (reported && Number.isSafeInteger(value) && value >= 0) {
        totals[name] = (totals[name] ?? 0) + value;
      } else {
        missingFields.add(name);
      }
    }
  };
  return { onEvent, result: () => ({ tokens, tokens_partial: tokens !== null && missing,
    token_usage: { ...totals, partial_fields: Object.keys(names).filter(name => totals[name] !== null && missingFields.has(name)) },
  }) };
}
