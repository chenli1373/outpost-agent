import { channel } from 'node:diagnostics_channel';
import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';

import { retryDelay } from './provider-error.mts';

export default function responsesUsage(pi: ExtensionAPI) {
  let retryAfterSeconds: number | undefined;
  // Pi 的 after_provider_response 仅覆盖 SDK 正常返回；HTTP 拒绝会先抛错。
  // 仅在独立 Pi 进程的模型请求期间订阅响应元数据，不替换 fetch、不读取请求或正文。
  const responses = channel('undici:request:headers');
  const observe = (event: unknown) => {
    const { response } = event as { response: { statusCode: number; headers: Buffer[] } };
    const { statusCode, headers } = response;
    if (statusCode !== 429 && statusCode < 500) return;
    for (let i = 0; i + 1 < headers.length; i += 2) {
      if (headers[i].toString().toLowerCase() === 'retry-after') {
        retryAfterSeconds = retryDelay(headers[i + 1].toString());
        break;
      }
    }
  };
  const stop = () => { responses.unsubscribe(observe); };
  pi.on('before_provider_request', () => {
    stop();
    retryAfterSeconds = undefined;
    responses.subscribe(observe);
  });
  pi.on('session_shutdown', stop);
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
    if (message.role !== 'assistant') return;
    stop();
    const delay = retryAfterSeconds;
    retryAfterSeconds = undefined;
    if (message.stopReason === 'error' && delay) {
      reasoningTokens = undefined;
      return { message: { ...message, retryAfterSeconds: delay } };
    }
    if (!['openai-responses', 'openai-completions'].includes(message.api)) return;
    // Pi normalizes omitted reasoning usage to zero. Restore the provider's distinction before RPC serialization.
    const count = reasoningTokens;
    reasoningTokens = undefined;
    return { message: { ...message, usage: { ...message.usage, reasoningTokens: count } } };
  });
}
