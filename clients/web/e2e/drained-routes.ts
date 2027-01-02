import { test as base } from '@playwright/test';

export { expect, type Page } from '@playwright/test';

// Pages keep polling through their routes after the last assertion. Let
// in-flight handlers finish before teardown disposes of fetched responses.
// A failed test may leave a handler held on purpose, so only drain passed ones.
export const test = base.extend({
  context: async ({ context }, use, info) => {
    await use(context);
    if (info.status === 'passed') await context.unrouteAll({ behavior: 'wait' });
  },
  page: async ({ page }, use, info) => {
    await use(page);
    if (info.status === 'passed') await page.unrouteAll({ behavior: 'wait' });
  },
});
