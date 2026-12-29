// The Local / Home workspace (the default) and its Live Cockpit: the six-item Home menu, the
// Workspace mode switcher persisting to localStorage, the cockpit's own 15m/1h/24h range switcher,
// and the narrow-layout switcher living in the menu panel instead of the top bar.

import { expect, test } from '@playwright/test';
import { IS_MOCK } from './helpers';

test.describe('Local / Home workspace and Live Cockpit', () => {
  test.skip(!IS_MOCK, 'the mock TelemetryHub');

  // The suite's storageState pins the former Datacenter default; clear it on the first load so
  // these tests see the app's real default, then let the mode the app stores persist across reloads.
  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      try {
        if (sessionStorage.getItem('e2e-home-cleared')) return;
        localStorage.removeItem('tandem.workspaceMode');
        sessionStorage.setItem('e2e-home-cleared', '1');
      } catch {
        /* storage unavailable: the app falls back to its default */
      }
    });
  });

  test('opens in Local / Home with the Live Cockpit and the flat six-item menu', async ({ page }, info) => {
    test.skip(info.project.name === 'webkit-phone', 'the phone layout has its own test below');
    await page.goto('./#/overview');
    await expect(page.locator('.shell')).toHaveAttribute('data-mode', 'home');
    await expect(page.locator('qse-cockpit')).toBeVisible();
    await expect(page.locator('.page-head[data-page="overview"]')).toHaveCount(0);
    await expect(page.locator('.lpanel .nav-i .nav-label')).toHaveText([
      'Live Cockpit',
      'Chat',
      'Models',
      'My Machines',
      'Events & Health',
      'Settings',
    ]);
    await expect(page.locator('.topbar .ws-switch .ws-home')).toHaveClass(/is-on/);
    await expect(page.locator('[data-cockpit] [data-cockpit-range] .ck-range-btn')).toHaveText(['15m', '1h', '24h']);
    // the unified telemetry answered (the mock's TelemetryHub), not the fallback
    await expect(page.locator('.ck-now-sub')).toContainText('Unified TelemetryHub (');
    await expect(page.locator('[data-cockpit] .ck-now-line')).toContainText('tok/s');
  });

  test('the cockpit 15m / 1h / 24h switcher marks the range and asks the TelemetryHub for it', async ({ page }, info) => {
    test.skip(info.project.name === 'webkit-phone', 'the phone layout has its own test below');
    await page.goto('./#/overview');
    const asked: string[] = [];
    page.on('request', (r) => {
      if (r.url().includes('/v1/telemetry/live')) asked.push(new URL(r.url()).searchParams.get('range') ?? '');
    });
    await page.locator('[data-cockpit-range] .ck-range-btn[data-range="1h"]').click();
    await expect(page.locator('[data-cockpit-range] .ck-range-btn[data-range="1h"]')).toHaveClass(/is-on/);
    await expect.poll(() => asked.includes('1h')).toBe(true);
    await page.locator('[data-cockpit-range] .ck-range-btn[data-range="24h"]').click();
    await expect(page.locator('[data-cockpit-range] .ck-range-btn[data-range="24h"]')).toHaveClass(/is-on/);
    await expect.poll(() => asked.includes('24h')).toBe(true);
  });

  test('switches to Datacenter, persists the mode across a reload, and returns to Local / Home', async ({ page }, info) => {
    test.skip(info.project.name === 'webkit-phone', 'the phone layout has its own test below');
    await page.goto('./#/overview');
    await page.locator('.topbar .ws-switch .ws-dc').click();
    await expect(page.locator('.shell')).toHaveAttribute('data-mode', 'datacenter');
    await expect(page.locator('.page-head[data-page="overview"]')).toBeVisible();
    await expect(page.locator('.lpanel .nav-i[data-section="performance"]')).toBeVisible();
    await expect.poll(() => page.evaluate(() => localStorage.getItem('tandem.workspaceMode'))).toBe('datacenter');
    await page.reload();
    await expect(page.locator('.shell')).toHaveAttribute('data-mode', 'datacenter');
    await page.locator('.topbar .ws-switch .ws-home').click();
    await expect(page.locator('.shell')).toHaveAttribute('data-mode', 'home');
    await expect(page.locator('qse-cockpit')).toBeVisible();
  });

  test('on a 375 px phone the switcher lives in the menu panel, not the top bar', async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 812 });
    await page.goto('./#/overview');
    await expect(page.locator('.topbar .ws-switch')).toBeHidden();
    await page.locator('.side-btn[data-side="left"]').click();
    await expect(page.locator('.ws-switch-panel')).toBeVisible();
    await page.locator('.ws-switch-panel .ws-dc').click();
    await expect(page.locator('.shell')).toHaveAttribute('data-mode', 'datacenter');
    await page.keyboard.press('Escape');
    await expect(page.locator('.side-btn[data-side="right"]')).toBeInViewport();
  });
});
