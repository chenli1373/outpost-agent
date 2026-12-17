import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';
import { mkdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

export default function devModelBudget(pi: ExtensionAPI) {
  const directory = process.env.PERSONAL_AI_DEV_MODEL_BUDGET!;
  pi.on('context_with_system', (_event, ctx) => {
    try {
      const limit = Number(readFileSync(join(directory, 'limit'), 'utf8'));
      if (!Number.isSafeInteger(limit) || limit <= 0) throw new Error('开发模型请求上限无效');
      // Each slot is allocated atomically across the Runtime's Pi workers.
      for (let slot = 1; slot <= limit; slot++) {
        try {
          mkdirSync(join(directory, String(slot)));
          return;
        } catch (error) {
          if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error;
        }
      }
      throw new Error('开发模型请求额度已用完');
    } catch {
      ctx.abort();
      throw new Error('dev_model_budget');
    }
  });
}
