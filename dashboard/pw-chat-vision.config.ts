// Playwright E2E config for Chat composer vision helper & responsive geometry:
// Chromium at mobile (390×844) and desktop (1280×800). Uses Playwright's bundled Chromium when
// installed (Spark CI) and falls back to system Chrome (`channel: 'chrome'`) on developer workstations.
import { existsSync } from 'node:fs';
import { chromium, defineConfig, devices } from '@playwright/test';
import base from './playwright.config';

let channel: 'chrome' | undefined;
try {
  if (!existsSync(chromium.executablePath())) channel = 'chrome';
} catch {
  channel = 'chrome';
}

export default defineConfig({
  ...base,
  testMatch: /chat-composer-vision\.spec\.ts$/,
  projects: [
    {
      name: 'chromium-mobile-390',
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
        viewport: { width: 390, height: 844 },
        isMobile: true,
        hasTouch: true,
        deviceScaleFactor: 3,
      },
    },
    {
      name: 'chromium-desktop-1280',
      use: {
        ...devices['Desktop Chrome'],
        ...(channel ? { channel } : {}),
        viewport: { width: 1280, height: 800 },
      },
    },
  ],
});
