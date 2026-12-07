const { test, expect } = require('@playwright/test');

test('complete a fixture order and observe the known delivery failure', async ({ page }, testInfo) => {
  const failure = page.waitForResponse((response) => new URL(response.url()).pathname === '/api/delivery-estimate');
  const consoleErrors = [];
  page.on('console', (message) => {
    if (message.type() === 'error') consoleErrors.push(message.text());
  });
  await page.goto('/checkout');
  await expect(page.getByRole('heading', { name: 'Fixture checkout' })).toBeVisible();
  const layout = testInfo.project.name === 'mobile' ? 'Mobile layout' : 'Desktop layout';
  await expect(page.getByText(layout, { exact: true })).toBeVisible();
  await page.getByRole('textbox', { name: 'Order name' }).fill('Oracle');
  await page.getByRole('button', { name: 'Place order' }).click();
  await expect(page.getByText('Order confirmed for Oracle')).toBeVisible();
  await expect(page.getByText('Delivery estimate unavailable')).toBeVisible();
  expect((await failure).status()).toBe(503);
  await expect.poll(() => consoleErrors).toContain('Fixture delivery estimate failed');
});

test('synthetic sign-in seeds storage within its own context', async ({ page, browser, baseURL }) => {
  await page.goto('/account');
  await expect(page.getByRole('heading', { name: 'Sign in required' })).toBeVisible();
  await page.getByRole('link', { name: 'Synthetic sign-in' }).click();
  await page.getByRole('textbox', { name: 'Account' }).fill('fixture');
  await page.getByLabel('Passphrase').fill('test-only');
  await page.getByRole('button', { name: 'Sign in' }).click();
  for (const marker of ['Cookie authentication confirmed', 'Local storage confirmed', 'IndexedDB confirmed']) {
    await expect(page.getByText(marker, { exact: true })).toBeVisible();
  }
  const isolated = await browser.newContext({ baseURL });
  try {
    const other = await isolated.newPage();
    await other.goto('/account');
    await expect(other.getByRole('heading', { name: 'Sign in required' })).toBeVisible();
  } finally {
    await isolated.close();
  }
});
