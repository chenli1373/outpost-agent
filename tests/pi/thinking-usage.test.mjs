import assert from 'node:assert/strict';
import { test } from 'node:test';
import providerUsage from '../../src/pi/responses-usage.mts';
import { trackUsage } from '../../src/pi/usage.mts';

test('completion reasoning is an output detail and missing reports stay unknown', () => {
  const handlers = {};
  providerUsage({ on: (event, handler) => { handlers[event] = handler; } });
  const message = { role: 'assistant', api: 'openai-completions', usage: {
    input: 1000, output: 12000, cacheRead: 0, cacheWrite: 0, totalTokens: 13000,
  } };
  handlers.provider_stream_event({ api: message.api, data: { usage: {
    completion_tokens: 12000, completion_tokens_details: { reasoning_tokens: 9000 },
  } } });
  const tracking = trackUsage();
  tracking.onEvent({ type: 'message_end', ...handlers.message_end({ message }) });
  assert.equal(tracking.result().tokens, 13000);
  assert.equal(tracking.result().token_usage.output, 12000);
  assert.equal(tracking.result().token_usage.reasoning, 9000);
  tracking.onEvent({ type: 'message_end', ...handlers.message_end({ message }) });
  assert.equal(tracking.result().tokens, 26000);
  assert.deepEqual(tracking.result().token_usage.partial_fields, ['reasoning']);
});
