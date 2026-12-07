const { defineConfig } = require('@playwright/test');

module.exports = defineConfig({
  testDir: 'specs',
  reporter: 'list',
  workers: 1,
  use: {
    baseURL: 'http://127.0.0.1:8765',
    browserName: 'chromium',
    launchOptions: {
      chromiumSandbox: true,
      executablePath: process.env.PANDORA_FIXTURE_CHROMIUM,
    },
  },
  projects: [
    { name: 'desktop', use: { viewport: { width: 1280, height: 800 } } },
    { name: 'mobile', use: { viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true } },
  ],
  webServer: {
    command: 'python3 -B server.py --port 8765',
    url: 'http://127.0.0.1:8765/checkout',
    reuseExistingServer: false,
  },
});
