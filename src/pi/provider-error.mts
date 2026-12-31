export function providerError(stopReason: string, errorMessage?: string): string | undefined {
  if (stopReason !== 'error') return;
  // Pi may wrap the HTTP status in a provider-specific prefix.
  const status = /^(?:[\w.-]+ API error \(([45]\d{2})\):|([45]\d{2})(?:[ :]|$))/.exec(errorMessage ?? '');
  const code = status?.[1] ?? status?.[2];
  const protocolError = /(?:function_call_output.*call_id|call_id.*function_call_output|previous_response_id)/i;
  if (code === '401') return 'provider_authentication';
  if (code === '429' && /"code"\s*:\s*"insufficient_quota"/.test(errorMessage ?? '')) {
    return 'provider_quota_exhausted';
  }
  if (code === '400' && /(?:"code"\s*:\s*"context_length_exceeded"|\bcapability_rejected:\s*prompt_too_long\b)/.test(errorMessage ?? '')) {
    return 'provider_context_limit';
  }
  if (code === '400' && protocolError.test(errorMessage ?? '')) return 'provider_protocol';
  if (code) return `provider_http_${code}`;
  // The Anthropic SDK surfaces SSE errors as a JSON message without an HTTP status.
  if (errorMessage?.trimStart().startsWith('{')) {
    try {
      const event = JSON.parse(errorMessage);
      if (event?.type === 'error' && event.error?.type === 'overloaded_error') return 'provider_overloaded';
    } catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
    }
  }
  const message = errorMessage?.split('\n', 1)[0].trim();
  if (message === 'Request timed out.' || /\b(?:ETIMEDOUT|UND_ERR_CONNECT_TIMEOUT)\b/i.test(message ?? '')) {
    return 'provider_timeout';
  }
  if (message === 'Provider finish_reason: network_error' || message === 'terminated'
      || message === 'OpenAI Responses stream ended before a terminal response event'
      || /(?:fetch failed|connection error|socket hang up|connection (?:reset|refused)|\b(?:ECONNRESET|ECONNREFUSED|ENETUNREACH|EHOSTUNREACH|ENOTFOUND)\b|network error)/i.test(message ?? '')) {
    return 'provider_connection';
  }
  if (protocolError.test(message ?? '')) {
    return 'provider_protocol';
  }
  return 'provider_error';
}

// 只传递等待秒数，不把供应商响应头或错误正文写入运行记录。
export function retryDelay(value?: string, now = Date.now()): number | undefined {
  const text = value?.trim();
  if (!text) return;
  const seconds = /^\d+$/.test(text) ? Number(text)
    : /^[A-Za-z]{3}, .* GMT$/.test(text) ? Math.ceil((Date.parse(text) - now) / 1000) : NaN;
  if (Number.isSafeInteger(seconds) && seconds > 0) return seconds;
}

export function failureDetails(message: unknown) {
  const delay = (message as { retryAfterSeconds?: number } | undefined)?.retryAfterSeconds;
  return delay ? { retry_after: delay } : {};
}
