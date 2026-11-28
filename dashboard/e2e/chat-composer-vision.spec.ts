// E2E geometry & interactive checks for the Chat composer's image attachments, vision helper
// inheritance on legacy chats, one-click vision model switch, and drop handling across mobile
// (390×844) and desktop (1280×800) viewports in Chromium:
//   npx playwright test -c pw-chat-vision.config.ts
import { expect, test, type Page } from '@playwright/test';
import { consoleErrors, login } from './helpers';

const LEGACY_13_TOOLS = [
  'bash',
  'read_file',
  'write_file',
  'edit_file',
  'glob',
  'grep',
  'web_search',
  'web_fetch',
  'render_page',
  'present',
  'library_search',
  'library_read',
  'todo_write',
];

const ALL_14_TOOLS = [...LEGACY_13_TOOLS, 'inspect_image'];

// Valid 1×1 PNG header + padding to ~114 KB so both client preview / server upload and KB formatting are realistic.
function makePngBytes(sizeBytes = 114_000): Buffer {
  const onePxPng = Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg==',
    'base64',
  );
  if (sizeBytes <= onePxPng.length) return onePxPng;
  const pad = Buffer.alloc(sizeBytes - onePxPng.length, 0);
  return Buffer.concat([onePxPng, pad]);
}

interface MockSparkOpts {
  chatTools?: string[];
  toolsOff?: string[];
  visionHelper?: string | null;
  defaultVisionHelper?: string;
  nativeVision?: boolean;
  noVisionModels?: boolean;
  agents?: boolean;
  permissionMode?: 'ask' | 'auto' | 'yolo';
  modelName?: string;
}

async function setupSparkChatApi(page: Page, opts: MockSparkOpts = {}) {
  const convId = '01M8FH05G7FNEXAZNPNSQWA7R1';
  const patches: Record<string, unknown>[] = [];
  let uploadCount = 0;

  const models = [
    {
      id: 'TandemLLM',
      name: opts.modelName ?? 'Hy4-flash',
      weights: 'hy4-3.56',
      max_len: 262_144,
      profiles: [],
      backend: 'engine',
      loaded: true,
      capabilities: {
        thinking: true,
        effort_levels: ['low', 'medium', 'high', 'xhigh'],
        tools: true,
        vision: opts.nativeVision ?? false,
        structured: false,
      },
    },
    ...(opts.noVisionModels
      ? []
      : [
          {
            id: 'claude-haiku-5-5',
            name: 'Claude Haiku 5.5 (cloud)',
            weights: '',
            max_len: 200_000,
            profiles: [],
            backend: 'cloud',
            loaded: true,
            capabilities: { thinking: true, effort_levels: ['low', 'high'], tools: true, vision: true, structured: false },
          },
          {
            id: 'deepseek-v4-1-flash',
            name: 'DeepSeek V4.1 Flash (cloud)',
            weights: '',
            max_len: 1_048_576,
            profiles: [],
            backend: 'cloud',
            loaded: true,
            capabilities: { thinking: true, effort_levels: ['low', 'high'], tools: true, vision: true, structured: false },
          },
        ]),
    {
      id: 'deepseek-v4-pro',
      name: 'DeepSeek V4 Pro (cloud)',
      weights: '',
      max_len: 1_048_576,
      profiles: [],
      backend: 'cloud',
      loaded: true,
      capabilities: { thinking: true, effort_levels: ['low', 'high'], tools: true, vision: false, structured: false },
    },
  ];

  let settings: Record<string, unknown> = {
    model: 'TandemLLM',
    profile: null,
    effort: 'auto',
    thinking: true,
    tools: opts.chatTools ?? ALL_14_TOOLS,
    ...(opts.toolsOff ? { tools_off: opts.toolsOff } : {}),
    packages: [],
    packages_blocked: [],
    packages_mode: 'auto',
    mcp: [],
    prompt_id: null,
    policies: {},
    auto_accept_edits: false,
    verify: true,
    max_steps: 100,
    sandbox_network: 'on',
    permission_mode: opts.permissionMode ?? 'yolo',
    agents: opts.agents ?? true,
    task_max_steps: 40,
    task_max_per_run: 8,
    vision_helper: opts.visionHelper !== undefined ? opts.visionHelper : null,
  };

  const builtinTools = ALL_14_TOOLS.map((id) => ({
    id,
    name: id,
    description: id === 'inspect_image' ? 'inspect an image file in /workspace using the configured vision helper' : `${id} tool`,
    source: { kind: 'builtin' },
    enabled: true,
    policy: id === 'inspect_image' ? 'ask' : 'always',
    risk: id === 'inspect_image' ? 'network' : 'read',
  }));

  await page.route('**/v1/chat-app/**', async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const sub = url.pathname.replace(/^.*\/v1\/chat-app/, '');
    const method = req.method();
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

    if (method === 'GET' && sub === '/capabilities') {
      return json({
        models,
        efforts: ['auto', 'low', 'medium', 'high', 'xhigh'],
        commands: [
          { command: 'clear', description: 'start a new chat' },
          { command: 'model', description: 'pick the model' },
        ],
        defaults: {
          ...settings,
          model: 'TandemLLM',
          tools: ALL_14_TOOLS,
          vision_helper: null,
        },
        session: { password_set: false, signed_in: true, sandbox: 'ready' },
        web_search: { provider: 'duckduckgo', providers: ['off', 'duckduckgo', 'searxng'] },
        vision_helper: {
          default: opts.defaultVisionHelper ?? 'off',
          auto: opts.noVisionModels ? null : 'claude-haiku-5-5',
        },
      });
    }
    if (method === 'GET' && sub === '/tools') return json(builtinTools);
    if (method === 'GET' && sub === '/packages') return json([]);
    if (method === 'GET' && sub === '/mcp/servers') return json([]);
    if (method === 'GET' && sub === '/prompts') return json([]);
    if (method === 'GET' && sub === '/presets') return json([]);
    if (method === 'GET' && sub === '/tools/user') return json([]);
    if (method === 'GET' && sub === '/conversations') {
      return json({
        conversations: [
          {
            id: convId,
            title: 'New chat',
            created_at: '2026-11-27T22:11:17Z',
            updated_at: '2026-11-27T22:11:17Z',
            pinned: false,
            archived: false,
            folder_id: null,
            status: 'idle',
            preview: '',
            model: String(settings.model),
            profile: null,
            turns: 0,
            now: null,
            version: 1,
            unread: false,
          },
        ],
        folders: [],
      });
    }
    if (method === 'GET' && sub === `/conversations/${convId}`) {
      return json({
        id: convId,
        title: 'New chat',
        created_at: '2026-11-27T22:11:17Z',
        updated_at: '2026-11-27T22:11:17Z',
        pinned: false,
        archived: false,
        folder_id: null,
        status: 'idle',
        preview: '',
        model: String(settings.model),
        profile: null,
        turns: 0,
        now: null,
        version: 1,
        unread: false,
        messages: [],
        head_id: null,
        settings,
        run: null,
        context: {
          window: 262_144,
          used: 2_100,
          parts: [
            { kind: 'system', label: 'system prompt', tokens: 600 },
            { kind: 'tools', label: 'tool schemas', tokens: 1_500 },
            { kind: 'reserved', label: 'kept for the answer', tokens: 8_192 },
          ],
          compact_at: 209_715,
          cache: { warm: 0, cold: 2_100, cold_eta_ms: null, source: 'none', slot: null },
          harness: null,
          memory: { kv_bytes: null, resident_bytes: null, sandbox_disk_bytes: null },
          model: { name: 'Hy4-flash', profile: null, weights: 'hy4-3.56', drafter: null, max_len: 262_144, effort: 'auto', thinking: true, backend: 'engine' },
        },
        sandbox: { state: 'stopped', stopped_reason: 'idle', ports: [], image: 'sandbox', cwd: '/workspace', cpus: 4, memory_bytes: 0, memory_limit_bytes: 1024 ** 3, uptime_s: 0, error: null },
        compactions: [],
        usage: { turns: 0, prompt_tokens: 0, completion_tokens: 0, reasoning_tokens: 0, cached_tokens: 0, tool_calls: 0, wall_s: 0 },
        queue: [],
        ui: { panes: [], active: null, split: 0.6 },
        todos: [],
        seq: '1',
      });
    }
    if (method === 'GET' && sub === `/conversations/${convId}/tasks`) return json([]);
    if (method === 'GET' && (sub === '/events' || sub === `/conversations/${convId}/events`)) {
      return route.fulfill({
        status: 200,
        headers: { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' },
        body: 'event: current\ndata: {}\n\n',
      });
    }
    if (method === 'POST' && sub === '/attachments') {
      uploadCount++;
      const raw = req.postDataBuffer()?.toString('utf8') ?? '';
      const fnMatch = /filename="([^"]+)"/.exec(raw);
      const fname = fnMatch ? fnMatch[1] : `IMG_${7319 + uploadCount}.jpeg`;
      return json({
        id: `att_srv_${uploadCount}`,
        name: fname,
        kind: 'image',
        bytes: 114_000,
        mime: fname.endsWith('.png') ? 'image/png' : 'image/jpeg',
        url: `/v1/chat-app/attachments/att_srv_${uploadCount}`,
        tokens: null,
      });
    }
    if (method === 'PATCH' && sub === `/conversations/${convId}/settings`) {
      const p = JSON.parse(req.postData() ?? '{}') as Record<string, unknown>;
      patches.push(p);
      settings = { ...settings, ...p };
      return json(settings);
    }
    return json({});
  });

  await page.addInitScript(() => {
    localStorage.removeItem('qse.chat.last');
    sessionStorage.clear();
  });
  await login(page, `#/chat/${convId}`);
  await page.locator('qse-chat-composer .ch-composer').waitFor();
  await expect(page.locator('.ch-pill[title="model"]')).toContainText(opts.modelName ?? 'Hy4-flash');
  return { convId, patches, getUploadCount: () => uploadCount };
}

async function assertComposerGeometry(page: Page, opts: { expectBanner?: boolean } = {}) {
  const isPhone = (page.viewportSize()?.width ?? 1280) <= 768;
  const m = await page.evaluate(() => {
    const rectOf = (sel: string) => {
      const el = document.querySelector<HTMLElement>(sel);
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return {
        left: r.left,
        right: r.right,
        top: r.top,
        bottom: r.bottom,
        width: r.width,
        height: r.height,
        lines: el.getClientRects().length,
        scrollWidth: el.scrollWidth,
        clientWidth: el.clientWidth,
      };
    };
    const pillBoxes = [...document.querySelectorAll<HTMLElement>('.ch-pills .ch-pill')].map((el) => {
      const r = el.getBoundingClientRect();
      return { text: el.textContent?.trim() ?? '', left: r.left, right: r.right, top: r.top, bottom: r.bottom };
    });
    return {
      vw: document.documentElement.clientWidth,
      docScrollWidth: document.documentElement.scrollWidth,
      scrollOverflow: (() => {
        const sc = document.querySelector<HTMLElement>('.ch-scroll');
        return sc ? sc.scrollWidth - sc.clientWidth : 0;
      })(),
      composer: rectOf('.ch-composer')!,
      head: rectOf('.ch-composer-head'),
      banner: rectOf('.ch-vision-banner'),
      chip: rectOf('.ch-chip'),
      chipSize: rectOf('.ch-chip-size'),
      plus: rectOf('.ch-attach-btn')!,
      input: rectOf('#ch-input')!,
      send: rectOf('.ch-send')!,
      pills: rectOf('.ch-pills')!,
      pillBoxes,
    };
  });

  // Zero page or thread horizontal overflow
  expect(m.docScrollWidth).toBeLessThanOrEqual(m.vw + 1);
  expect(m.scrollOverflow).toBeLessThanOrEqual(1);
  expect(m.composer.left).toBeGreaterThanOrEqual(-1);
  expect(m.composer.right).toBeLessThanOrEqual(m.vw + 1);
  expect(m.composer.scrollWidth).toBeLessThanOrEqual(m.composer.clientWidth + 1);

  // Every visible child fits strictly within .ch-composer's horizontal bounds
  for (const [name, box] of [
    ['head', m.head],
    ['banner', m.banner],
    ['chip', m.chip],
    ['plus', m.plus],
    ['input', m.input],
    ['send', m.send],
    ['pills', m.pills],
  ] as const) {
    if (!box) continue;
    expect(box.left, `${name}.left >= composer.left`).toBeGreaterThanOrEqual(m.composer.left - 1);
    expect(box.right, `${name}.right <= composer.right`).toBeLessThanOrEqual(m.composer.right + 1);
  }

  for (const p of m.pillBoxes) {
    expect(p.left, `pill(${p.text}).left`).toBeGreaterThanOrEqual(m.pills.left - 1);
    expect(p.right, `pill(${p.text}).right`).toBeLessThanOrEqual(m.composer.right + 1);
    if (m.vw > 360) {
      expect(p.right, `pill(${p.text}) stays inside .ch-pills`).toBeLessThanOrEqual(m.pills.right + 1);
    }
  }

  // Textarea is never crushed when banner/chips render
  expect(m.input.width).toBeGreaterThanOrEqual(isPhone ? 120 : 400);
  expect(m.input.height).toBeGreaterThanOrEqual(30);

  // Chip size ("114 KB" / "8 B") stays on a single line (no vertical 114 / KB stack)
  if (m.chipSize) {
    expect(m.chipSize.lines).toBe(1);
    expect(m.chipSize.height).toBeLessThanOrEqual(22);
  }

  if (opts.expectBanner) {
    expect(m.banner).not.toBeNull();
  }

  if (!isPhone) {
    // Desktop: attach (+), pills, Enter sends, and Send sit on a single composer toolbar row
    expect(Math.abs(m.send.top - m.plus.top)).toBeLessThanOrEqual(12);
  }
}

test('native Hy4-flash vision (capabilities.vision: true): dropping/attaching an image shows native chip with zero Haiku routing and zero banner', async ({ page }) => {
  const errs = consoleErrors(page);
  const { getUploadCount } = await setupSparkChatApi(page, { nativeVision: true, chatTools: LEGACY_13_TOOLS });

  await page.locator('.ch-attach-btn input[type="file"]').setInputFiles({
    name: 'IMG_7320.jpeg',
    mimeType: 'image/jpeg',
    buffer: makePngBytes(114_000),
  });

  const chip = page.locator('.ch-attachments-draft .ch-chip');
  await expect(chip).toHaveCount(1);
  await expect(chip.locator('.ch-chip-size')).toHaveText('114 KB');
  await expect.poll(getUploadCount).toBe(1);
  await expect(chip.locator('.ch-chip-via')).toHaveCount(0);
  await expect(chip).not.toHaveClass(/is-unseen/);
  await expect(page.locator('.ch-vision-banner')).toHaveCount(0);
  await assertComposerGeometry(page, { expectBanner: false });
  expect(errs).toEqual([]);
});

test('default vision_helper is off (never silently routes to Haiku); explicit opt-in enables via helper until unchecked', async ({ page }) => {
  const errs = consoleErrors(page);
  const { patches } = await setupSparkChatApi(page, { chatTools: LEGACY_13_TOOLS });

  await page.locator('.ch-attach-btn input[type="file"]').setInputFiles({
    name: 'IMG_7320.jpeg',
    mimeType: 'image/jpeg',
    buffer: makePngBytes(114_000),
  });

  // With default "off", no silent Haiku routing occurs — banner warns instead
  const chip = page.locator('.ch-attachments-draft .ch-chip');
  await expect(chip).toHaveCount(1);
  await expect(chip.locator('.ch-chip-via')).toHaveCount(0);
  await expect(chip).toHaveClass(/is-unseen/);
  await expect(page.locator('.ch-vision-banner')).toBeVisible();
  await assertComposerGeometry(page, { expectBanner: true });

  // Explicit per-chat opt-in in Tools popover ("auto") shows "via Claude Haiku 5.5", and unchecking inspect_image turns it back off
  const toolsPill = page.locator('.ch-pill[title="tools, skills and MCP servers"]');
  await toolsPill.click();
  await page.locator('.ch-vh-select').selectOption('auto');
  await expect(chip.locator('.ch-chip-via')).toHaveText('via Claude Haiku 5.5');
  await expect(page.locator('.ch-vision-banner')).toHaveCount(0);

  const inspectCheck = page.locator('[data-pop-tool="inspect_image"] input[type="checkbox"]');
  await expect(inspectCheck).toBeChecked();
  await inspectCheck.uncheck();
  await page.keyboard.press('Escape');

  await expect(toolsPill).toContainText('13 tools');
  expect(patches.at(-1)).toMatchObject({ tools_off: ['inspect_image'] });
  await expect(chip.locator('.ch-chip-via')).toHaveCount(0);
  await expect(chip).toHaveClass(/is-unseen/);
  await expect(page.locator('.ch-vision-banner')).toBeVisible();

  await assertComposerGeometry(page, { expectBanner: true });
  expect(errs).toEqual([]);
});

test('vision_helper off: banner stays strictly inside composer across mobile/desktop widths, Other models opens menu, and Switch updates model', async ({ page }) => {
  const errs = consoleErrors(page);
  const { patches } = await setupSparkChatApi(page, { visionHelper: 'off' });

  const shaName = 'deb0039a03268ba7e523f1ce6f71917d1b444f02f278fffdf9e8b73a42d453fd.png';
  await page.route('**/v1/chat-app/attachments', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        id: 'att_sha',
        name: shaName,
        kind: 'image',
        bytes: 114_000,
        mime: 'image/png',
        url: '/v1/chat-app/attachments/att_sha',
        tokens: null,
      }),
    });
  });

  await page.locator('.ch-attach-btn input[type="file"]').setInputFiles({
    name: shaName,
    mimeType: 'image/png',
    buffer: makePngBytes(114_000),
  });

  const chip = page.locator('.ch-attachments-draft .ch-chip');
  await expect(chip).toHaveCount(1);
  await expect(chip.locator('.ch-chip-name')).toContainText('…');
  await expect(chip.locator('.ch-chip-name')).toContainText('.png');
  await expect(chip.locator('.ch-chip-size')).toHaveText('114 KB');
  await expect(chip).toHaveClass(/is-unseen/);

  const banner = page.locator('.ch-vision-banner');
  await expect(banner).toBeVisible();
  await expect(banner).toContainText("Hy4-flash doesn't read images");
  await assertComposerGeometry(page, { expectBanner: true });

  // On mobile project, also verify narrower 375px and 360px phone widths never overflow .ch-composer
  const initialVp = page.viewportSize()!;
  if (initialVp.width <= 768) {
    for (const w of [375, 360]) {
      await page.setViewportSize({ width: w, height: 812 });
      await page.waitForTimeout(100);
      await assertComposerGeometry(page, { expectBanner: true });
    }
    await page.setViewportSize(initialVp);
    await page.waitForTimeout(100);
  }

  // Clicking "Other models" opens the model picker popover inside viewport bounds
  await banner.getByRole('button', { name: 'Other models' }).click();
  const pop = page.locator('.ch-pop-models');
  await expect(pop).toBeVisible();
  const popBox = (await pop.boundingBox())!;
  expect(popBox.x).toBeGreaterThanOrEqual(-1);
  expect(popBox.x + popBox.width).toBeLessThanOrEqual(initialVp.width + 1);
  await page.keyboard.press('Escape');

  // Clicking 1-click "Switch to Claude Haiku 5.5" switches active model and dismisses banner
  await banner.getByRole('button', { name: 'Switch to Claude Haiku 5.5' }).click();
  expect(patches.at(-1)).toMatchObject({ model: 'claude-haiku-5-5', profile: null });
  await expect(banner).toHaveCount(0);
  await expect(chip).not.toHaveClass(/is-unseen/);
  await expect(page.locator('.ch-pill[title="model"]')).toContainText('Claude Haiku 5.5');

  // Even with a longer cloud model label in the first pill, composer geometry stays strictly bounded
  await assertComposerGeometry(page, { expectBanner: false });
  expect(errs).toEqual([]);
});

test('dropping an image onto form.ch-composer attaches it once (not twice) and remove clears it cleanly', async ({ page }) => {
  const errs = consoleErrors(page);
  await setupSparkChatApi(page, { visionHelper: 'off' });

  await page.evaluate(() => {
    const png = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]);
    const dt = new DataTransfer();
    dt.items.add(new File([png], 'dropped-once.png', { type: 'image/png' }));
    const form = document.querySelector<HTMLElement>('form.ch-composer')!;
    form.dispatchEvent(new DragEvent('dragover', { bubbles: true, cancelable: true, dataTransfer: dt }));
    form.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
  });

  const chips = page.locator('.ch-attachments-draft .ch-chip');
  await expect(chips).toHaveCount(1);
  await expect(chips.first().locator('.ch-chip-name')).toHaveText('dropped-once.png');
  await expect(page.locator('.ch-vision-banner')).toBeVisible();
  await assertComposerGeometry(page, { expectBanner: true });

  await chips.first().getByRole('button', { name: /Remove/ }).click();
  await expect(chips).toHaveCount(0);
  await expect(page.locator('.ch-vision-banner')).toHaveCount(0);

  // Dropping outside the composer on .ch-scroll forwards through view.ts and also attaches once
  await page.evaluate(() => {
    const png = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]);
    const dt = new DataTransfer();
    dt.items.add(new File([png], 'thread-drop.png', { type: 'image/png' }));
    const scroll = document.querySelector<HTMLElement>('.ch-scroll')!;
    scroll.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
  });
  await expect(chips).toHaveCount(1);
  await expect(chips.first().locator('.ch-chip-name')).toHaveText('thread-drop.png');
  expect(errs).toEqual([]);
});

test('no vision models loaded & unbroken model identifier: banner wraps cleanly inside composer without Switch button', async ({ page }) => {
  const errs = consoleErrors(page);
  await setupSparkChatApi(page, {
    noVisionModels: true,
    modelName: 'Hy4-flash-Qwen3.8-SuperLongUnbrokenIdentifier-EXL3-3.56bpw',
  });

  await page.locator('.ch-attach-btn input[type="file"]').setInputFiles({
    name: 'diagram.png',
    mimeType: 'image/png',
    buffer: makePngBytes(12_000),
  });

  const banner = page.locator('.ch-vision-banner');
  await expect(banner).toBeVisible();
  await expect(banner.locator('.ch-vision-switch')).toHaveCount(0);
  await expect(banner.getByRole('button', { name: 'Other models' })).toBeVisible();
  await assertComposerGeometry(page, { expectBanner: true });
  expect(errs).toEqual([]);
});
