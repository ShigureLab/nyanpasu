import { expect, test } from '@playwright/test';
import type { TranscriptWindow } from '../frontend/dashboard/src/api-types';
import type { Page, Session } from '../frontend/dashboard/src/api';

test('native and injected prompts show their source, full content and conversation links', async ({
  page,
}) => {
  await page.goto('/dashboard?session=fixture-thread&tab=prompts');
  const prompts = page.locator('.prompt-list');
  await expect(prompts).toContainText('2 records');
  await expect(prompts).toContainText('System prompt · Codex base instructions');
  const developer = prompts
    .locator('.prompt-record')
    .filter({ hasText: 'Developer instructions · Codex' });
  await expect(developer).not.toHaveAttribute('open');
  await developer.locator('summary').click();
  await expect(developer.locator('pre')).toContainText('PROMPT-END [REDACTED]');
  await expect(developer).not.toContainText('ghp_');
  await expect(developer.getByRole('button', { name: 'Copy source', exact: true })).toBeVisible();
  await developer.getByRole('button', { name: 'Inspect in conversation' }).click();
  await expect(page.getByRole('tab', { name: 'Conversation', exact: true })).toHaveAttribute(
    'aria-selected',
    'true',
  );
  await expect(page.locator('.entry.selected')).toContainText('Developer instructions · Codex');
  await expect(page.locator('.inspector')).toContainText('codex-instructions-2');
  await page.goto('/dashboard?context=demo%3Aclaude&tab=prompts');
  await expect(prompts).toContainText('Injected instructions · Nyanpasu');
  await expect(prompts).toContainText("excluding the CLI's built-in system prompt");
  await prompts.locator('summary').first().click();
  await expect(prompts.locator('pre').first()).toContainText('Captured Claude instructions');
  await page.goto('/dashboard?session=fixture-audit-thread&tab=prompts');
  await expect(prompts).toContainText('No system or developer instructions were recorded');
});

test('session list scrolls across pages and refreshes the loaded range without duplicates', async ({
  page,
  request,
}) => {
  const seed: Page<Session> = await (
    await request.get('/api/sessions?context=demo:transcript')
  ).json();
  let sessions = Array.from({ length: 120 }, (_, index) => ({
    ...seed.items[0]!,
    session_id: index === 0 ? 'fixture-thread' : `session-${index}`,
    title: `Session ${String(index).padStart(3, '0')}`,
  }));
  let fail = false;
  let pending: Promise<void> | undefined;
  await page.route('**/api/sessions?*', async (route) => {
    await pending;
    if (fail) return route.fulfill({ status: 503, json: { detail: 'Session list unavailable' } });
    const params = new URL(route.request().url()).searchParams;
    const offset = Number(params.get('offset'));
    const limit = Number(params.get('limit'));
    const matching = sessions.filter((item) => item.title.includes(params.get('q') ?? ''));
    await route.fulfill({
      json: {
        items: matching.slice(offset, offset + limit),
        total: matching.length,
        has_more: offset + limit < matching.length,
      },
    });
  });
  await page.goto('/dashboard?session=fixture-thread');
  const list = page.locator('.session-list');
  const rows = list.locator('.session-row');
  await expect(rows).toHaveCount(50);
  await page.getByRole('button', { name: '◉ Live', exact: true }).click();
  await expect(page.locator('.session-index .pagination')).toHaveCount(0);
  await list.evaluate((element) => {
    element.scrollTop = element.scrollHeight;
  });
  const position = await list.evaluate((element) => element.scrollTop);
  await expect(rows).toHaveCount(100);
  expect(Math.abs((await list.evaluate((element) => element.scrollTop)) - position)).toBeLessThan(
    3,
  );
  await expect(rows.first()).toContainText('Session 000');
  await expect(page).toHaveURL(/session=fixture-thread/);

  sessions = [{ ...sessions[0]!, session_id: 'new-session', title: 'New session' }, ...sessions];
  const sidebar = await page.locator('.session-index').elementHandle();
  const beforeRefresh = await list.evaluate((element) => element.scrollTop);
  let release!: () => void;
  pending = new Promise<void>((resolve) => {
    release = resolve;
  });
  try {
    await page.getByRole('button', { name: 'Refresh', exact: true }).click();
    await expect(list).toHaveAttribute('aria-busy', 'true');
    await expect(rows).toHaveCount(100);
    await expect(rows.first()).toContainText('Session 000');
    expect(await list.evaluate((element) => element.scrollTop)).toBe(beforeRefresh);
  } finally {
    release();
  }
  await expect(rows.first()).toContainText('New session');
  expect(
    await sidebar!.evaluate((element) => element === document.querySelector('.session-index')),
  ).toBe(true);
  await expect(rows).toHaveCount(100);
  expect(new Set(await rows.locator('strong').allTextContents()).size).toBe(100);
  await list.evaluate((element) => {
    element.scrollTop = element.scrollHeight;
  });
  await expect(rows).toHaveCount(121);
  await expect(rows.last()).toContainText('Session 119');

  const updated = {
    ...sessions.at(-1)!,
    created_at: '2026-09-01T00:00:00Z',
    updated_at: '2026-09-18T08:30:00Z',
  };
  sessions = [updated, ...sessions.slice(0, -1)];
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(rows.first()).toContainText('Session 119');
  await expect(rows.first().locator('time')).toHaveAttribute(
    'datetime',
    '2026-09-18T08:30:00.000Z',
  );
  await expect(rows.first().locator('time')).toHaveAttribute('title', /^Updated:/);
  await expect(rows).toHaveCount(121);
  await expect(page).toHaveURL(/session=fixture-thread/);

  fail = true;
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.locator('.session-index .error')).toContainText('Session list unavailable');
  await expect(rows).toHaveCount(121);
  fail = false;
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.locator('.session-index .error')).toHaveCount(0);
  await page.getByLabel('Find session').fill('Session 11');
  await expect(rows).toHaveCount(10);
  expect(await list.evaluate((element) => element.scrollTop)).toBe(0);
  await page.getByLabel('Find session').clear();
  await expect(rows).toHaveCount(50);
});

test('changing session filters discards an older pending page', async ({ page, request }) => {
  const seed: Page<Session> = await (
    await request.get('/api/sessions?context=demo:transcript')
  ).json();
  const sessions = Array.from({ length: 60 }, (_, index) => ({
    ...seed.items[0]!,
    session_id: `session-${index}`,
    title: `Saved session ${index}`,
  }));
  let release!: () => void;
  const pending = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route('**/api/sessions?*', async (route) => {
    const params = new URL(route.request().url()).searchParams;
    const offset = Number(params.get('offset'));
    if (offset > 0) await pending;
    const matching = params.get('q') ? [{ ...sessions[0]!, title: 'Filtered session' }] : sessions;
    await route.fulfill({
      json: {
        items: matching.slice(offset, offset + 50),
        total: matching.length,
        has_more: offset + 50 < matching.length,
      },
    });
  });
  await page.goto('/dashboard?session=fixture-thread');
  await expect(page.locator('.session-row')).toHaveCount(50);
  const requested = page.waitForRequest(
    (request) => new URL(request.url()).searchParams.get('offset') === '50',
  );
  await page.locator('.session-list').evaluate((element) => {
    element.scrollTop = element.scrollHeight;
  });
  await requested;
  await page.getByLabel('Find session').fill('Filtered');
  await expect(page.locator('.session-row')).toHaveCount(1);
  release();
  await expect(page.locator('.session-row')).toHaveText(/Filtered session/);
  await expect(page.locator('.session-list')).toHaveAttribute('aria-busy', 'false');
});

test('Claude native messages, tools, edits, search and live results share the dashboard', async ({
  page,
  request,
}) => {
  await page.goto('/dashboard?context=demo%3Aclaude');
  await expect(page.getByRole('heading', { name: 'Claude result', exact: true })).toBeVisible();
  await expect(page.locator('.session-index')).toContainText('Claude Code');
  await page.getByRole('tab', { name: 'Session details', exact: true }).click();
  await expect(page.locator('.session-metadata')).toContainText('claude-test-model');
  await expect(page.locator('.session-metadata')).toContainText('Claude Code');
  await expect(page.locator('.session-metadata')).not.toContainText('Codex');
  await page.getByRole('tab', { name: 'Conversation', exact: true }).click();
  await expect(page.locator('[data-entry-id="claude-bash"]')).toContainText('failed');
  await expect(page.locator('[data-entry-id="claude-edit-call"]')).toContainText(
    'verified explanation',
  );
  await expect(page.getByText('Check the evidence before editing.', { exact: true })).toBeVisible();
  await page.getByRole('textbox', { name: 'Search complete session' }).fill('CLAUDE-NEEDLE');
  await page.getByRole('button', { name: 'Search', exact: true }).click();
  await page.locator('.search-results button').first().click();
  await expect(page.locator('.search-focus')).toContainText('CLAUDE-NEEDLE');
  await expect(page).toHaveURL(/entry=claude-bash/);
  await page.reload();
  await expect(page.locator('.search-focus')).toContainText('CLAUDE-NEEDLE');
  await page.keyboard.press('Escape');
  const session = new URL(page.url()).searchParams.get('session');
  const exported = await request.get(`/api/sessions/${session}/export`);
  expect(exported.status()).toBe(200);
  expect(await exported.text()).toContain('verified explanation');
  await request.post('/test/claude-append');
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.locator('[data-entry-id="claude-live-tool"]')).toContainText(
    'CLAUDE-LIVE-DONE',
  );
  await expect(page.locator('[data-entry-id="claude-live-tool"]')).toContainText('completed');
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  );
});

test('messages render and copy in full; tool previews contain only consecutive source text', async ({
  page,
  context,
  request,
}) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  await page.goto('/dashboard?context=demo%3Atranscript');
  await expect(page.getByRole('heading', { name: 'Full message', exact: true })).toBeVisible();
  const session = new URL(page.url()).searchParams.get('session');
  const base = `/api/sessions/${session}`;
  const transcript: TranscriptWindow = await (await request.get(`${base}/transcript`)).json();
  const entry = transcript.entries.find((entry) => entry.phase === 'final_answer')!;
  const source = await request.get(`${base}/content/${entry.blocks[0]!.content_ref}?download=true`);
  const message = page.locator(`[data-entry-id="${entry.entry_id}"]`);
  await expect(message.locator('div.markdown')).toContainText('MESSAGE-END');
  await expect(message.getByRole('button', { name: 'Expand', exact: true })).toHaveCount(0);
  await message.getByRole('button', { name: 'Copy source', exact: true }).click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(await source.text());

  const tool = transcript.entries.find((entry) => entry.command === 'cat captured-output.log')!;
  const output = page.locator(
    `[data-entry-id="${tool.entry_id}"] .content-block[aria-label="output"]`,
  );
  const full = await (
    await request.get(`${base}/content/${tool.blocks[0]!.content_ref}?download=true`)
  ).text();
  const preview = await output.locator('pre').innerText();
  expect(full.startsWith(preview)).toBe(true);
  await output.getByRole('button', { name: 'Expand', exact: true }).click();
  await expect
    .poll(async () => (await output.locator('pre').innerText()).length)
    .toBeGreaterThan(preview.length);
  const expanded = await output.locator('pre').innerText();
  expect(full.startsWith(expanded)).toBe(true);
  await output.getByRole('button', { name: 'Copy displayed text', exact: true }).click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(expanded);
});

test('the transcript follows new messages at the bottom and resumes after scrolling back', async ({
  page,
  request,
}) => {
  const seed: TranscriptWindow = await (
    await request.get('/api/sessions/fixture-thread/transcript')
  ).json();
  const message = seed.entries.find((entry) => entry.entry_id.startsWith('message-'))!;
  const messages = Array.from({ length: 8 }, (_, index) => ({
    ...message,
    entry_id: `live-${index}`,
    first_seq: String(index + 1),
    revision_seq: String(index + 1),
  }));
  await page.route('**/api/sessions/fixture-thread/transcript*', async (route) => {
    const after = new URL(route.request().url()).searchParams.get('after');
    await route.fulfill({
      json: after
        ? {
            session_id: seed.session_id,
            generation: seed.generation,
            generated_at: seed.generated_at,
            changes: messages.slice(Number(after)).map((entry) => ({
              seq: entry.first_seq,
              upserts: [entry],
            })),
            next_cursor: String(messages.length),
            has_more: false,
          }
        : {
            ...seed,
            entries: messages,
            before_cursor: null,
            after_window_cursor: null,
            has_older: false,
            has_newer: false,
            change_cursor: String(messages.length),
          },
    });
  });
  function appendMessage() {
    const entry = {
      ...message,
      entry_id: `live-${messages.length}`,
      first_seq: String(messages.length + 1),
      revision_seq: String(messages.length + 1),
    };
    messages.push(entry);
    return page.locator(`[data-entry-id="${entry.entry_id}"]`);
  }

  await page.goto('/dashboard?session=fixture-thread');
  const scroll = page.getByLabel('Session transcript', { exact: true });
  const following = page.getByRole('button', { name: 'Following latest', exact: true });
  const bottomGap = () =>
    scroll.evaluate((element) => element.scrollHeight - element.scrollTop - element.clientHeight);
  await expect(page.locator('[data-entry-id]')).toHaveCount(8);
  await expect.poll(bottomGap).toBeLessThan(2);
  const box = (await scroll.boundingBox())!;
  await scroll.click({ position: { x: box.width / 2, y: box.height - 20 } });
  await expect(following).toBeVisible();
  const first = appendMessage();
  await expect(first).toBeVisible();
  await expect.poll(bottomGap).toBeLessThan(2);

  await scroll.focus();
  await Promise.all([
    scroll.evaluate(
      (element) =>
        new Promise<void>((resolve) => {
          element.addEventListener('scrollend', () => resolve(), { once: true });
        }),
    ),
    page.keyboard.press('PageUp'),
  ]);
  await expect(page.getByRole('button', { name: 'Jump to latest ↓', exact: true })).toBeVisible();
  await expect.poll(bottomGap).toBeGreaterThan(100);
  const position = await scroll.evaluate((element) => element.scrollTop);
  const second = appendMessage();
  await expect(page.getByRole('button', { name: /updated entries/ })).toBeVisible();
  expect(Math.abs((await scroll.evaluate((element) => element.scrollTop)) - position)).toBeLessThan(
    3,
  );
  await expect(second).toHaveCount(1);
  await expect(second).not.toBeInViewport();

  await page.keyboard.press('Control+End');
  await expect(following).toBeVisible();
  await expect(second).toBeVisible();
  await expect(page.getByRole('button', { name: /updated entries/ })).toHaveCount(0);
  await expect.poll(bottomGap).toBeLessThan(2);
  const third = appendMessage();
  await expect(third).toBeVisible();
  await expect.poll(bottomGap).toBeLessThan(2);

  await third
    .locator('div.markdown p')
    .first()
    .evaluate((element) => {
      const range = document.createRange();
      range.selectNodeContents(element);
      document.getSelection()!.removeAllRanges();
      document.getSelection()!.addRange(range);
    });
  const selection = await page.evaluate(() => document.getSelection()!.toString());
  const selectedPosition = await scroll.evaluate((element) => element.scrollTop);
  const duringSelection = appendMessage();
  await expect(page.getByRole('button', { name: /updated entries/ })).toBeVisible();
  await expect(duringSelection).toHaveCount(1);
  expect(await page.evaluate(() => document.getSelection()!.toString())).toBe(selection);
  expect(await scroll.evaluate((element) => element.scrollTop)).toBe(selectedPosition);

  await page.evaluate(() => document.getSelection()!.removeAllRanges());
  await expect(duringSelection).toBeInViewport();
  await expect(page.getByRole('button', { name: /updated entries/ })).toHaveCount(0);
  const afterSelection = appendMessage();
  await expect(afterSelection).toBeInViewport();
  await expect(page.locator('[data-entry-id]')).toHaveCount(messages.length);
});

test('tool output retains its tail or reading position across revisions and completion', async ({
  page,
  request,
}) => {
  const base = '/api/sessions/fixture-thread';
  const seed: TranscriptWindow = await (await request.get(`${base}/transcript`)).json();
  const tool = seed.entries.find((entry) => entry.entry_id === 'long-tool')!;
  let revision = 1;
  let state = 'running';
  let text =
    Array.from({ length: 6000 }, (_, index) => `line ${index}: captured tool output\n`).join('') +
    'TAIL-1\n';
  const current = () => ({
    ...tool,
    state,
    revision_seq: String(revision),
    blocks: [
      {
        ...tool.blocks[0]!,
        content_ref: `output-${revision}`,
        preview: text.slice(0, 2048),
        preview_truncated: true,
        recorded_bytes: text.length,
      },
    ],
  });
  await page.route(`**${base}/transcript*`, async (route) => {
    const after = new URL(route.request().url()).searchParams.get('after');
    await route.fulfill({
      json: after
        ? {
            session_id: seed.session_id,
            generation: seed.generation,
            generated_at: seed.generated_at,
            changes:
              after === String(revision) ? [] : [{ seq: String(revision), upserts: [current()] }],
            next_cursor: String(revision),
            has_more: false,
          }
        : {
            ...seed,
            entries: [current()],
            has_older: false,
            has_newer: false,
            before_cursor: null,
            after_window_cursor: null,
            change_cursor: String(revision),
          },
    });
  });
  await page.route(`**${base}/content/output-*`, async (route) => {
    const url = new URL(route.request().url());
    const offset = url.searchParams.has('tail')
      ? Math.max(0, text.length - 65536)
      : Number(url.searchParams.get('offset'));
    const end = Math.min(offset + 65536, text.length);
    await route.fulfill({
      json: {
        text: text.slice(offset, end),
        offset,
        content_ref: url.pathname.split('/').at(-1),
        next_offset: end < text.length ? end : null,
        recorded_bytes: text.length,
      },
    });
  });
  await page.goto('/dashboard?session=fixture-thread');
  const entry = page.locator('[data-entry-id="long-tool"]');
  const output = entry.locator('.content-block > pre');
  const tail = entry.getByRole('button', { name: 'Tail', exact: true });
  const gap = () =>
    output.evaluate((element) => element.scrollHeight - element.scrollTop - element.clientHeight);
  await expect(output).toContainText('TAIL-1');
  await expect.poll(gap).toBeLessThan(2);

  await output.evaluate((element) => {
    element.scrollTop = 180;
  });
  await expect(tail).toHaveAttribute('aria-pressed', 'false');
  const reading = await output.innerText();
  text += 'TAIL-2\n';
  revision += 1;
  await page.waitForResponse((response) => response.url().includes('/content/output-2?offset='));
  await expect(output).toHaveText(reading);
  expect(await output.evaluate((element) => element.scrollTop)).toBe(180);

  await tail.click();
  await expect(output).toContainText('TAIL-2');
  await expect.poll(gap).toBeLessThan(2);
  text += 'TAIL-3\n';
  revision += 1;
  await expect(output).toContainText('TAIL-3');
  await expect.poll(gap).toBeLessThan(2);
  state = 'completed';
  revision += 1;
  text += 'TOOL-DONE\n';
  await expect(entry.locator('.status')).toContainText('completed');
  await expect(output).toContainText('TOOL-DONE');
  await expect.poll(gap).toBeLessThan(2);
});

test('live updates preserve the reading anchor; pause and explicit refresh are independent', async ({
  page,
  request,
}) => {
  await page.goto('/dashboard?context=demo%3Atranscript');
  const scroll = page.locator('.transcript-scroll');
  await expect(page.getByRole('heading', { name: 'Trace a running agent session' })).toBeVisible();
  await expect(page.locator('[data-entry-id]')).toHaveCount(50);
  await expect(page.locator('[data-entry-id="final"] div.markdown')).toContainText('MESSAGE-END');
  await scroll.hover();
  await Promise.all([
    scroll.evaluate(
      (element) =>
        new Promise<void>((resolve) => {
          element.addEventListener('scrollend', () => resolve(), { once: true });
        }),
    ),
    page.mouse.wheel(0, -600),
  ]);
  await expect(page.getByRole('button', { name: 'Jump to latest ↓', exact: true })).toBeVisible();
  const reading = page.locator('[data-entry-id="final"]');
  const before = await reading.evaluate((element) => element.getBoundingClientRect().top);
  await request.post('/test/append');
  await expect(page.getByRole('button', { name: /updated entries/ })).toBeVisible();
  expect(
    Math.abs((await reading.evaluate((element) => element.getBoundingClientRect().top)) - before),
  ).toBeLessThan(5);
  await page.getByRole('button', { name: '◉ Live', exact: true }).click();
  let calls = 0;
  page.on('request', (request) => {
    if (request.url().includes('/transcript?after=')) calls += 1;
  });
  await request.post('/test/append');
  await page.waitForTimeout(1300);
  expect(calls).toBe(0);
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect.poll(() => calls).toBeGreaterThan(0);
  await expect(page.getByRole('button', { name: 'Ⅱ Paused', exact: true })).toBeVisible();
});

test('full-content search, entry deep link and timestamps remain readable', async ({ page }) => {
  await page.goto('/dashboard?context=demo%3Atranscript');
  await page.getByRole('textbox', { name: 'Search complete session' }).fill('SEARCH-NEEDLE');
  await page.getByRole('button', { name: 'Search', exact: true }).click();
  await page.locator('.search-results button').first().click();
  await expect(page).toHaveURL(/entry=long-tool/);
  await expect(page.locator('.search-focus')).toContainText('SEARCH-NEEDLE');
  const url = page.url();
  await page.reload();
  await expect(page.locator('.search-focus')).toContainText('SEARCH-NEEDLE');
  expect(page.url()).toBe(url);
  await expect(page.getByRole('button', { name: /Source items|Original Codex item/ })).toHaveCount(
    0,
  );
  await expect(page.getByRole('dialog', { name: 'Entry details' })).toContainText('Started');
  await expect(page.locator('[data-entry-id] time').first()).toHaveAttribute(
    'datetime',
    /2026-09-14/,
  );
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog', { name: 'Entry details' })).toHaveCount(0);
  await page.getByLabel('Theme', { exact: true }).selectOption('dark');
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole('button', { name: 'Sessions ☰' }).click();
  await expect(page.locator('.session-index')).toBeVisible();
});

test('earlier history is prepended and asynchronous message expansion preserves the reading anchor', async ({
  page,
  request,
}) => {
  const earlier: TranscriptWindow = await (
    await request.get('/api/sessions/fixture-thread/transcript?around=message-0')
  ).json();
  const ref = earlier.entries.find((entry) => entry.entry_id === 'message-0')!.blocks[0]!
    .content_ref;
  let fullReads = 0;
  page.on('request', (request) => {
    if (request.url().includes(`/content/${ref}?`)) fullReads += 1;
  });
  await page.goto('/dashboard?session=fixture-thread');
  await expect(page.locator('[data-entry-id]')).toHaveCount(50);
  await page.route('**/transcript?before=*', async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 250));
    await route.continue();
  });
  const scroll = page.locator('.transcript-scroll');
  await page.getByRole('button', { name: 'Following latest', exact: true }).click();
  await scroll.evaluate((element) => {
    element.scrollTop = 140;
  });
  await scroll.hover();
  const requested = page.waitForRequest((request) => request.url().includes('/transcript?before='));
  await page.mouse.wheel(0, -100);
  await requested;
  const anchor = await scroll.evaluate((element) => {
    const top = element.getBoundingClientRect().top;
    const entry = [...element.querySelectorAll<HTMLElement>('[data-entry-id]')].find(
      (item) => item.getBoundingClientRect().bottom > top,
    )!;
    return { id: entry.dataset.entryId!, offset: entry.getBoundingClientRect().top - top };
  });
  await expect(page.locator('[data-entry-id]')).toHaveCount(81);
  await expect(page.locator('[data-entry-id="message-0"]')).not.toContainText('EARLIER-END');
  expect(fullReads).toBe(0);
  const offset = await scroll.evaluate(
    (element, id) =>
      element.querySelector(`[data-entry-id="${id}"]`)!.getBoundingClientRect().top -
      element.getBoundingClientRect().top,
    anchor.id,
  );
  expect(Math.abs(offset - anchor.offset)).toBeLessThan(3);
  await expect(page.locator('[data-entry-id="final"]')).toHaveCount(1);
  await page.locator('[data-entry-id="message-0"] .entry-heading').scrollIntoViewIfNeeded();
  await expect(page.locator('[data-entry-id="message-0"] div.markdown')).toContainText(
    'EARLIER-END',
  );
  expect(fullReads).toBeGreaterThan(0);
});

test('later history appends to a deep-linked window without losing earlier entries', async ({
  page,
}) => {
  await page.goto('/dashboard?session=fixture-thread&entry=input');
  await expect(page.locator('[data-entry-id]')).toHaveCount(27);
  await page.route('**/transcript?after_window=*', async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 200));
    await route.continue();
  });
  const scroll = page.locator('.transcript-scroll');
  const requested = page.waitForRequest((request) =>
    request.url().includes('/transcript?after_window='),
  );
  await scroll.evaluate((element) => {
    element.scrollTop = element.scrollHeight;
  });
  await requested;
  const anchor = await scroll.evaluate((element) => {
    const top = element.getBoundingClientRect().top;
    const entry = [...element.querySelectorAll<HTMLElement>('[data-entry-id]')].find(
      (item) => item.getBoundingClientRect().bottom > top,
    )!;
    return { id: entry.dataset.entryId!, offset: entry.getBoundingClientRect().top - top };
  });
  await expect(page.locator('[data-entry-id]')).toHaveCount(77);
  await expect(page.locator('[data-entry-id="input"]')).toHaveCount(1);
  const offset = await scroll.evaluate(
    (element, id) =>
      element.querySelector(`[data-entry-id="${id}"]`)!.getBoundingClientRect().top -
      element.getBoundingClientRect().top,
    anchor.id,
  );
  expect(Math.abs(offset - anchor.offset)).toBeLessThan(3);
});

test('session metadata, task dates and structured backend diagnostics are visible', async ({
  page,
}) => {
  await page.goto('/dashboard?session=fixture-thread');
  await page.getByRole('tab', { name: 'Session details', exact: true }).click();
  await expect(page.locator('.session-metadata')).toContainText('Native session ID');
  await expect(page.locator('.session-metadata')).toContainText('fixture-thread');
  await expect(page.locator('.session-metadata')).toContainText('demo:transcript');
  await expect(page.locator('.session-metadata')).toContainText('test-model');
  await page.getByRole('button', { name: 'Tasks', exact: true }).click();
  await expect(page.locator('.task-times time').first()).toHaveAttribute(
    'datetime',
    /^\d{4}-\d{2}-\d{2}T/,
  );
  await page.getByRole('button', { name: 'Runtime', exact: true }).click();
  await page.getByRole('button', { name: 'Diagnostics', exact: true }).click();
  await expect(page.locator('.diagnostic')).toHaveCount(2);
  await expect(page.locator('.diagnostic').first()).toContainText(
    'Reconnecting after a network interruption',
  );
  await expect(page.locator('.diagnostic').first().locator('time')).toHaveAttribute(
    'datetime',
    '2026-09-14T00:00:00.000Z',
  );
  await page.getByLabel('Diagnostic level').selectOption('warn');
  await expect(page.locator('.diagnostic')).toHaveCount(1);
  await expect(page.locator('.diagnostic pre')).toHaveCount(0);
});

test.describe('model usage with a Chinese browser locale', () => {
  test.use({ locale: 'zh-CN' });
  test('runtime switches usage periods and grouping independently', async ({ page }) => {
    const usage = {
      calls: 5,
      cached_calls: 2,
      input_tokens: 800,
      cached_input_tokens: 600,
      cache_write_tokens: 40,
      output_tokens: 50,
      cost_usd: 0.0012,
      priced_calls: 4,
    };
    const session = {
      ...usage,
      backend: 'codex',
      context_key: 'demo:transcript',
      thread_id: 'fixture-thread',
      session_id: 'fixture-thread',
    };
    const buckets = (count: number, seconds: number, calls: number, priced: number, usd: number) =>
      Array.from({ length: count }, (_, i) => ({
        start_at: 1789344200 - (count - i) * seconds,
        end_at: 1789344200 - (count - i - 1) * seconds,
        calls: i === count - 1 ? calls - 1 : Number(i === 1),
        priced_calls: i === count - 1 ? priced : 0,
        cost_usd: i === count - 1 ? usd : null,
      }));
    const day = {
      ...usage,
      cost_buckets: buckets(24, 3600, 5, 4, 0.0012),
      by_agent: [{ ...usage, agent: 'today-agent' }],
      by_model: [
        { ...usage, model: 'today-model', backend: 'codex' },
        { ...usage, model: 'unpriced-model', backend: 'claude', cost_usd: null, priced_calls: 0 },
      ],
      top_sessions: [{ ...session, context_key: 'demo:today' }],
    };
    const week = {
      ...usage,
      calls: 10,
      cost_buckets: buckets(7, 86400, 10, 4, 0.0012),
      by_agent: [{ ...usage, agent: 'week-agent' }],
      by_model: [{ ...usage, model: 'week-model', backend: 'codex' }],
      top_sessions: [{ ...session, context_key: 'demo:week' }],
    };
    const month = {
      ...usage,
      calls: 9995,
      input_tokens: 12000,
      cached_input_tokens: 6000,
      cost_usd: 12.34,
      priced_calls: 9992,
      cost_buckets: buckets(30, 86400, 9995, 9992, 12.34),
      by_agent: [{ ...usage, agent: 'month-agent' }],
      by_model: [{ ...usage, model: 'month-model', backend: 'codex' }],
      top_sessions: [session],
    };
    let requests = 0;
    await page.route('**/api/model-usage*', (route) => {
      requests++;
      return route.fulfill({
        json: {
          periods: { last_24h: day, last_7d: week, last_30d: month, all_time: usage },
          latest_at: 1789344200,
          unavailable_sessions: 0,
          stale: false,
        },
      });
    });
    await page.goto('/dashboard?view=runtime');
    const panel = page.getByRole('region', { name: 'Model usage' });
    const range = panel.getByRole('group', { name: 'Usage time range' });
    const group = panel.getByRole('group', { name: 'Group usage by' });
    const metrics = panel.locator('.runtime-usage-metrics');
    const calls = metrics.locator('div').filter({ hasText: 'Model calls' });
    const table = (dimension: string) =>
      panel.getByRole('table', { name: `Usage by ${dimension}`, exact: true });
    await expect(range.getByRole('button', { name: '24h' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    await expect(group.getByRole('button', { name: 'Agents' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    await expect(table('agent')).toContainText('today-agent');
    await expect(table('agent')).toContainText('$0.0012');
    await expect(metrics.getByTitle('4 of 5 calls priced')).toHaveText('$0.0012*');
    const hourly = panel.getByRole('slider', { name: 'Hourly estimated cost' });
    await expect(hourly).toHaveAttribute('aria-valuemax', '24');
    await expect(hourly).toHaveAttribute('aria-valuetext', /\$0\.0012, 4 of 4 calls priced/);
    await hourly.press('Home');
    await expect(hourly).toHaveAttribute('aria-valuetext', /\$0\.00, No recorded calls/);
    await hourly.press('ArrowRight');
    await expect(hourly).toHaveAttribute('aria-valuetext', /—, No matching API rates/);
    await expect(panel.locator('figcaption')).toContainText('No matching API rates');
    await expect(hourly.locator('circle')).toHaveCount(23);
    await expect(panel.getByLabel('Token cache hit rate')).toHaveAttribute('value', '0.75');
    await expect(metrics).toContainText('160 uncached');
    await panel.getByText('Token details').click();
    await expect(table('period')).toContainText('All recorded time');
    await expect(panel.locator('.runtime-usage-tokens')).toContainText('40%');
    await panel.getByText('Token details').click();

    await group.getByRole('button', { name: 'Models' }).click();
    await expect(table('model')).toContainText('today-model');
    await expect(
      table('model')
        .getByRole('row')
        .filter({ hasText: 'unpriced-model' })
        .getByTitle('No matching API rates'),
    ).toHaveText('—');
    await range.getByRole('button', { name: '7d' }).click();
    const daily = panel.getByRole('slider', { name: 'Daily estimated cost' });
    await expect(daily).toHaveAttribute('aria-valuemax', '7');
    await expect(daily).toHaveAttribute('aria-valuetext', /\$0\.0012, 4 of 9 calls priced/);
    await expect(table('model')).toContainText('week-model');
    await expect(calls.getByText('10', { exact: true })).toBeVisible();
    await group.getByRole('button', { name: 'Sessions' }).click();
    await expect(range.getByRole('button', { name: '7d' })).toHaveAttribute('aria-pressed', 'true');
    await expect(table('session')).toContainText('demo:week');
    await range.getByRole('button', { name: '30d' }).click();
    await expect(daily).toHaveAttribute('aria-valuemax', '30');
    await expect(daily).toHaveAttribute('aria-valuetext', /\$12\.34, 9,992 of 9,994 calls priced/);
    await daily.locator('rect').first().hover();
    await expect(daily).toHaveAttribute('aria-valuetext', /\$0\.00, No recorded calls/);
    await expect(range.getByRole('button', { name: '30d' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    await expect(calls.getByText('9,995', { exact: true })).toBeVisible();
    await expect(metrics.getByText('12K', { exact: true })).toBeVisible();
    await expect(metrics.getByTitle('9,992 of 9,995 calls priced')).toHaveText('$12.34*');
    await expect(metrics).toContainText('USD · 9,992 of 9,995 calls priced');
    await expect(panel.getByLabel('Token cache hit rate')).toHaveAttribute('value', '0.5');
    await expect(table('session')).toContainText('demo:transcript');
    await group.getByRole('button', { name: 'Agents' }).click();
    await expect(table('agent')).toContainText('month-agent');
    await group.getByRole('button', { name: 'Sessions' }).click();
    expect(requests).toBe(1);
    await page.setViewportSize({ width: 320, height: 740 });
    await expect(
      table('session').locator('tbody').getByText('Total tokens', { exact: true }),
    ).toBeVisible();
    expect(
      await table('session').evaluate((el) => el.scrollWidth <= el.parentElement!.clientWidth),
    ).toBe(true);
    await panel.getByRole('link', { name: 'demo:transcript' }).click();
    await expect(page).toHaveURL(/view=sessions&session=fixture-thread/);
    await expect(page.getByRole('tab', { name: 'Conversation', exact: true })).toBeVisible();
  });
});

test('usage keeps the cached snapshot visible while refreshing and on failure', async ({
  page,
  request,
}) => {
  const snapshot = await (await request.get('/api/model-usage')).json();
  const day = snapshot.periods.last_24h;
  await page.route('**/api/model-usage?prefer_cached=true', (route) =>
    route.fulfill({ json: { ...snapshot, stale: true } }),
  );
  let release!: () => void;
  const pending = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route('**/api/model-usage', async (route) => {
    await pending;
    await route.fulfill({ status: 503 });
  });
  await page.goto('/dashboard?view=runtime');
  const panel = page.getByRole('region', { name: 'Model usage' });
  const calls = panel.locator('.runtime-usage-metrics div').filter({ hasText: 'Model calls' });
  try {
    await expect(panel.getByRole('status')).toContainText('Refreshing usage');
    await expect(calls).toContainText(String(day.calls));
    await expect(panel.getByText('Reading native session usage…')).toHaveCount(0);
  } finally {
    release();
  }
  await expect(panel).toContainText('Could not refresh usage');
  await expect(calls).toContainText(String(day.calls));
  await page.route('**/api/model-usage', (route) =>
    route.fulfill({
      json: {
        ...snapshot,
        periods: { ...snapshot.periods, last_24h: { ...day, calls: 123 } },
      },
    }),
  );
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(calls).toContainText('123');
  await expect(panel).not.toContainText('Showing data through');
  await expect(panel).not.toContainText('Could not refresh usage');
});

test('runtime loads only the selected section and restores usage filters on mobile', async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const requests: string[] = [];
  page.on('request', (request) => requests.push(new URL(request.url()).pathname));
  await page.route('**/api/runtime', async (route) => {
    const runtime = await (await route.fetch()).json();
    runtime.backends.google = { ...runtime.backends.codex, driver: 'agy' };
    runtime.turn_concurrency = 17;
    await route.fulfill({ json: runtime });
  });
  await page.goto('/dashboard?view=runtime');
  const sections = page.getByRole('navigation', { name: 'Runtime sections' });
  const tab = (name: string) => sections.getByRole('button', { name });
  const fits = () =>
    page.locator('.runtime-view').evaluate((el) => el.scrollWidth <= el.clientWidth);
  await expect(tab('Usage')).toHaveAttribute('aria-current', 'page');
  await page.getByRole('button', { name: '7d' }).click();
  await page.getByRole('button', { name: 'Models' }).click();
  expect(requests).not.toContain('/api/runtime');
  expect(await fits()).toBe(true);

  await tab('Backends').click();
  await expect(page.getByRole('article', { name: 'Backend google' })).toBeVisible();
  await expect(page.getByText('Global turn limit').locator('..')).toContainText('17');
  await expect(page.getByRole('region', { name: 'Model usage' })).toHaveCount(0);
  expect(await fits()).toBe(true);
  await tab('Policies').click();
  await expect(page).toHaveURL(/runtime=policies/);
  await page.locator('.execution-policies summary').first().click();
  await expect(page.getByRole('region', { name: 'Configured execution target' })).toContainText(
    'Turn timeout',
  );
  expect(await fits()).toBe(true);
  await tab('Diagnostics').click();
  await expect(page.getByLabel('Diagnostic backend')).toBeVisible();
  expect(await fits()).toBe(true);
  expect(requests.filter((path) => path === '/api/model-usage')).toHaveLength(1);
  expect(requests).not.toContain('/api/sessions');
  expect(requests.some((path) => path.includes('quota'))).toBe(false);

  await page.goBack();
  await expect(tab('Policies')).toHaveAttribute('aria-current', 'page');
  await tab('Usage').click();
  await expect(page.getByRole('button', { name: '7d' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByRole('button', { name: 'Models' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  await page.getByRole('navigation', { name: 'Main navigation' }).getByText('Sessions').click();
  await expect.poll(() => requests.includes('/api/sessions')).toBe(true);
});

test('runtime shows all backend process resources and refreshes sampled CPU', async ({ page }) => {
  let sampled = false;
  await page.route('**/api/runtime', async (route) => {
    const response = await route.fetch();
    const runtime = await response.json();
    runtime.backends.codex.resources = {
      cpu_percent: sampled ? 125.5 : null,
      rss_bytes: 1.5 * 1024 ** 3,
      process_count: 5,
      instances: [
        { pid: 1234, cpu_percent: sampled ? 100 : null, rss_bytes: 1024 ** 3, process_count: 3 },
        {
          pid: 5678,
          cpu_percent: sampled ? 25.5 : null,
          rss_bytes: 512 * 1024 ** 2,
          process_count: 2,
        },
      ],
    };
    runtime.backends.claude.resources = {
      cpu_percent: 0,
      rss_bytes: 0,
      process_count: 0,
      instances: [],
    };
    await route.fulfill({ response, json: runtime });
  });
  await page.goto('/dashboard?view=runtime&runtime=backends');
  await page.getByRole('button', { name: '◉ Live', exact: true }).click();
  const codex = page.getByRole('article', { name: 'Backend codex' });
  const claude = page.getByRole('article', { name: 'Backend claude' });
  await expect(codex.locator('.runtime-resources')).toContainText('Sampling…');
  await expect(codex.locator('.runtime-resources')).toContainText('1.50 GiB');
  await expect(claude.locator('.runtime-resources')).toContainText('0.0 MiB');
  await codex.locator('summary').click();
  const table = page.getByRole('table', { name: 'codex process resources' });
  await expect(table.locator('tbody tr')).toHaveCount(2);
  await expect(table).toContainText('1234');
  await expect(table).toContainText('5678');
  await expect(table).toContainText('512.0 MiB');
  sampled = true;
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(codex.locator('.runtime-resources')).toContainText('125.5%');
  await expect(table).toContainText('100.0%');

  await page.unroute('**/api/runtime');
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(codex.locator('.runtime-processes')).toHaveCount(0);
  await expect(codex.locator('.runtime-resources')).toContainText('0.0 MiB');
});

test('waiting parent links to child evidence and preserves task navigation', async ({ page }) => {
  await page.goto('/dashboard?view=tasks&task=fixture-review');
  await expect(page.getByRole('region', { name: 'Subtasks', exact: true })).toBeVisible();
  await expect(
    page.getByRole('region', { name: 'Waiting for results', exact: true }),
  ).toBeVisible();
  await page.getByLabel('Task status').selectOption('waiting');
  await expect(page.locator('.task-list')).toContainText('Review with subtasks');
  const child = page
    .getByRole('region', { name: 'Subtasks', exact: true })
    .locator('.subtask-row')
    .filter({ hasText: 'completed' });
  await child.getByRole('button').click();
  await expect(page.getByRole('region', { name: 'Subtask evidence' })).toContainText(
    'Reference design verified',
  );
  const downloadPromise = page.waitForEvent('download');
  await page.getByRole('button', { name: 'reference.md', exact: true }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toBe('reference.md');
  await page.getByRole('button', { name: 'fixture-review', exact: true }).click();
  await expect(
    page.getByRole('region', { name: 'Waiting for results', exact: true }),
  ).toBeVisible();
  await expect(page.getByLabel('Task status')).toHaveValue('waiting');
});

test('task details link directly to an awaited grandchild', async ({ page, request }) => {
  const root = await (await request.get('/api/tasks/fixture-review')).json();
  const audit = root.children.find((child: { status: string }) => child.status === 'waiting');
  const auditDetail = await (await request.get(`/api/tasks/${audit.task_id}`)).json();
  const grandchild = auditDetail.children[0];
  await page.route('**/api/tasks/fixture-review', async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...root, waiting_for: [grandchild.task_id] } });
  });
  await page.goto('/dashboard?view=tasks&task=fixture-review');
  const waits = page.getByRole('region', { name: 'Waiting for results', exact: true });
  await waits.getByRole('button', { name: grandchild.task_id, exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`task=${grandchild.task_id}`));
  await expect(page.locator('.task-detail')).toContainText('Parent task');
  await expect(page.getByRole('button', { name: audit.task_id, exact: true })).toBeVisible();
});

test('parent sessions show nested progress and evidence while preserving filters and collapsed groups', async ({
  page,
}) => {
  await page.goto('/dashboard?session=fixture-review-thread');
  await page.getByRole('button', { name: '◉ Live', exact: true }).click();
  await page.getByRole('tab', { name: 'Sub tasks', exact: true }).click();
  const tree = page.getByRole('region', { name: 'Related tasks' });
  const summary = tree.locator('.subtasks-progress');
  await expect(summary).toContainText('1 completed');
  await expect(summary).toContainText('1 waiting');
  await expect(summary).toContainText('1 queued');
  await expect(tree.getByText('Awaited by ancestor', { exact: true })).toHaveCount(2);
  await expect(tree.getByText('Reference design verified', { exact: true })).toBeVisible();
  await expect(tree.getByRole('button', { name: 'Module review', exact: true })).toBeVisible();

  const rows = page.locator('.session-row');
  await expect(rows.filter({ hasText: 'independent-design' })).toHaveCount(0);
  await page.getByLabel('Show subtask sessions').check();
  await expect(rows.filter({ hasText: 'independent-design' })).toHaveCount(1);
  await page.getByLabel('Find session').fill('independent-design');
  await expect(rows).toHaveCount(1);

  await tree.getByText('Evidence (1)', { exact: true }).click();
  const downloadPromise = page.waitForEvent('download');
  await tree.getByRole('button', { name: 'reference.md', exact: true }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toBe('reference.md');
  expect(await download.failure()).toBeNull();

  const group = tree.locator('.session-task-group');
  await group.locator(':scope > summary').click();
  await expect(group).not.toHaveAttribute('open');
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(tree.locator('.session-task-groups')).toHaveAttribute('aria-busy', 'false');
  await expect(group).not.toHaveAttribute('open');
  await expect(page.getByLabel('Find session')).toHaveValue('independent-design');
  await expect(page.getByLabel('Show subtask sessions')).toBeChecked();

  await page.route('**/task-tree?*', (route) =>
    route.fulfill({ status: 503, json: { detail: 'Task tree unavailable' } }),
  );
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(tree.locator('.error')).toContainText('Task tree unavailable');
  await expect(group).not.toHaveAttribute('open');
  await expect(page.locator('[data-entry-id]').first()).toBeAttached();
  await page.unroute('**/task-tree?*');
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(tree.locator('.error')).toHaveCount(0);
  await group.locator(':scope > summary').click();
  await tree.getByRole('button', { name: 'Module review', exact: true }).click();
  await expect(page).toHaveURL(/view=tasks/);
  await expect(page.locator('.task-detail')).toContainText('module-review');
});

test('opening a child conversation and returning restores the parent reading position', async ({
  page,
}) => {
  await page.goto('/dashboard?session=fixture-review-thread');
  await page.getByRole('button', { name: '◉ Live', exact: true }).click();
  await expect(page.locator('[data-entry-id]')).toHaveCount(50);
  const scroll = page.getByLabel('Session transcript', { exact: true });
  await scroll.evaluate((element) => {
    element.scrollTop = 350;
  });
  await expect(page.getByRole('button', { name: 'Jump to latest ↓', exact: true })).toBeVisible();
  const anchor = await scroll.evaluate((element) => {
    const top = element.getBoundingClientRect().top;
    const entry = [...element.querySelectorAll<HTMLElement>('[data-entry-id]')].find(
      (item) => item.getBoundingClientRect().bottom > top,
    )!;
    return { id: entry.dataset.entryId!, offset: entry.getBoundingClientRect().top - top };
  });
  await page.getByRole('tab', { name: 'Sub tasks', exact: true }).click();
  const tree = page.getByRole('region', { name: 'Related tasks' });
  await tree.getByRole('button', { name: 'Independent design', exact: true }).click();
  await expect(page).toHaveURL(/session=fixture-design-thread/);
  await expect(
    page.getByRole('heading', { name: 'independent-design', exact: true }),
  ).toBeVisible();
  await expect(
    page.locator('.parent-session-link').getByText('Review with subtasks', { exact: true }),
  ).toBeVisible();
  await expect(page.locator('[data-entry-id]').first()).toBeAttached();
  await page.getByRole('button', { name: '← Back to parent session', exact: true }).click();
  await expect(page).toHaveURL(/session=fixture-review-thread/);
  await expect(
    page.getByRole('heading', { name: 'Review with subtasks', exact: true }),
  ).toBeVisible();
  await expect
    .poll(() =>
      scroll.evaluate((element, id) => {
        const entry = element.querySelector(`[data-entry-id="${id}"]`);
        return entry
          ? entry.getBoundingClientRect().top - element.getBoundingClientRect().top
          : null;
      }, anchor.id),
    )
    .toBeCloseTo(anchor.offset, 0);
  await expect(page.getByRole('button', { name: 'Jump to latest ↓', exact: true })).toBeVisible();
});

test('session tabs preserve reading state during background updates and share consistent task colors', async ({
  page,
  request,
}) => {
  await page.goto('/dashboard?session=fixture-review-thread');
  const conversation = page.getByRole('tab', { name: 'Conversation', exact: true });
  const details = page.getByRole('tab', { name: 'Session details', exact: true });
  const subtasks = page.getByRole('tab', { name: 'Sub tasks', exact: true });
  await expect(conversation).toHaveAttribute('aria-selected', 'true');
  await expect(page.getByRole('tabpanel', { name: 'Session details', exact: true })).toBeHidden();
  await page.getByRole('button', { name: '◉ Live', exact: true }).click();
  await expect(page.locator('[data-entry-id]')).toHaveCount(50);
  const scroll = page.getByLabel('Session transcript', { exact: true });
  const original = await scroll.elementHandle();
  await scroll.evaluate((element) => {
    element.scrollTop = 350;
  });
  await expect(page.getByRole('button', { name: 'Jump to latest ↓', exact: true })).toBeVisible();
  const anchor = await scroll.evaluate((element) => {
    const top = element.getBoundingClientRect().top;
    const entry = [...element.querySelectorAll<HTMLElement>('[data-entry-id]')].find(
      (item) => item.getBoundingClientRect().bottom > top,
    )!;
    return { id: entry.dataset.entryId!, offset: entry.getBoundingClientRect().top - top };
  });
  await page.getByLabel('Search complete session').fill('saved search input');
  await details.click();
  await expect(page.locator('.session-metadata')).toBeVisible();
  await expect(scroll).toBeHidden();
  await details.press('End');
  await expect(subtasks).toBeFocused();
  await expect(subtasks).toHaveAttribute('aria-selected', 'true');
  const tree = page.getByRole('region', { name: 'Related tasks' });
  const colors = await tree
    .locator('.task-card')
    .evaluateAll((cards) => cards.map((card) => getComputedStyle(card).borderTopColor));
  expect(new Set(colors).size).toBe(3);
  for (const [index, type] of ['Independent design', 'Test audit', 'Module review'].entries()) {
    await expect(tree.getByRole('button', { name: type, exact: true })).toBeVisible();
    expect(
      await tree
        .getByLabel('Task types')
        .getByText(type, { exact: false })
        .evaluate((element) => getComputedStyle(element).color),
    ).toBe(colors[index]);
  }
  const group = tree.locator('.session-task-group');
  await group.locator(':scope > summary').click();
  await request.post('/test/append');
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(tree.locator('.session-task-groups')).toHaveAttribute('aria-busy', 'false');
  await expect(subtasks).toHaveAttribute('aria-selected', 'true');
  await expect(group).not.toHaveAttribute('open');
  await conversation.click();
  await expect(page.getByLabel('Search complete session')).toHaveValue('saved search input');
  expect(
    await original!.evaluate((element) => element === document.querySelector('.transcript-scroll')),
  ).toBe(true);
  await expect
    .poll(() =>
      scroll.evaluate((element, id) => {
        const entry = element.querySelector(`[data-entry-id="${id}"]`);
        return entry
          ? entry.getBoundingClientRect().top - element.getBoundingClientRect().top
          : null;
      }, anchor.id),
    )
    .toBeCloseTo(anchor.offset, 0);
  await subtasks.click();
  await expect(group).not.toHaveAttribute('open');
  await details.click();
  await page.reload();
  await expect(details).toHaveAttribute('aria-selected', 'true');
  await expect(page.locator('.session-metadata')).toBeVisible();
  await expect(scroll).toBeHidden();
  await page.goto('/dashboard?session=fixture-thread&tab=subtasks');
  await expect(
    page.getByText('No sub tasks have been created for this session.', { exact: true }),
  ).toBeVisible();
});

test('task errors show the summary or the final exception when the first line is blank', async ({
  page,
}) => {
  await page.route('**/api/tasks?*', async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    data.items[0].error = '\nTraceback (most recent call last):\n  ...\nTimeoutError\n';
    data.items[1].error = 'Codex turn timed out after 600s\nTraceback ...\nTimeoutError\n';
    await route.fulfill({ response, json: data });
  });
  await page.goto('/dashboard?view=tasks');
  await expect(page.locator('.task-row .error-text').first()).toHaveText('TimeoutError');
  await expect(page.locator('.task-row .error-text').nth(1)).toHaveText(
    'Codex turn timed out after 600s',
  );
});

test('mixed execution targets are inspectable without inventing native model metadata', async ({
  page,
}) => {
  await page.goto('/dashboard?view=tasks');
  await page.getByLabel('Task kind').selectOption('memory_consolidation');
  const rows = page.locator('.task-list .task-row');
  await expect(rows).toHaveCount(1);
  await expect(rows).toContainText('configured-small-model');
  await expect(rows).toContainText('low');
  await rows.first().click();
  const execution = page.getByRole('region', { name: 'Configured execution target' });
  await expect(execution).toContainText('tasks.kinds.memory_consolidation.execution');
  await expect(execution).toContainText('backends.claude.defaults');

  await page.route('**/api/sessions/fixture-thread', async (route) => {
    const response = await route.fetch();
    const detail = await response.json();
    await route.fulfill({
      response,
      json: { ...detail, runtime: { ...detail.runtime, model: null } },
    });
  });
  await page.goto('/dashboard?session=fixture-thread&tab=details');
  const native = page
    .locator('.session-metadata > div')
    .filter({ has: page.getByText('Native reported model', { exact: true }) });
  await expect(native).toContainText('Not reported');
  await expect(native).not.toContainText('configured-review-model');
  await expect(page.getByRole('region', { name: 'Configured execution target' })).toContainText(
    'configured-review-model',
  );

  await page.getByRole('button', { name: 'Runtime', exact: true }).click();
  await page.getByRole('button', { name: 'Backends', exact: true }).click();
  await expect(page.getByRole('article', { name: 'Backend codex' })).toBeVisible();
  await expect(page.getByRole('article', { name: 'Backend claude' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Task activity' })).toHaveCount(0);
  await page.getByRole('button', { name: 'Policies', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Execution policies' })).toBeVisible();
  await page.getByRole('button', { name: 'Tasks', exact: true }).click();
  await page.getByLabel('Task backend').selectOption('claude');
  await page.getByLabel('Task kind').selectOption('memory_consolidation');
  await expect(page.locator('.task-list .task-row')).toHaveCount(1);
});

test('session profile shares a time axis across descendants and links to the selected stream', async ({
  page,
}) => {
  await page.goto('/dashboard?session=fixture-review-thread');
  await page.getByRole('tab', { name: 'Profile', exact: true }).click();
  const panel = page.getByRole('region', { name: 'Session profile' });
  const rows = panel.locator('button.profile-row');
  await expect(rows).toHaveCount(4);
  await expect(rows.nth(0)).toHaveAttribute('aria-pressed', 'true');
  await expect(rows.nth(0).locator('[data-phase="waiting"]')).toHaveCount(1);
  await expect(rows.nth(2).locator('.turn-mark')).toHaveCount(1);
  await expect(rows.nth(3)).toContainText('module-review');
  await expect(panel.locator('.profile-stats')).toContainText('Peak open subtasks3');
  await page.reload();
  await rows.nth(2).click();
  const details = panel.getByRole('region', { name: 'Stream details' });
  await expect(details).toContainText('Waiting for children (all) · module-review');
  await details.getByRole('button', { name: 'Conversation' }).click();
  await expect(page).toHaveURL(/session=fixture-audit-thread/);
  await page.goBack();
  await expect(panel).toBeVisible();
  await page.setViewportSize({ width: 390, height: 825 });
  await expect(rows).toHaveCount(4);
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),
  ).toBeTruthy();
  await rows.nth(3).click();
  await expect(details.getByRole('button', { name: 'Conversation' })).toHaveCount(0);
  await details.getByRole('button', { name: 'Task details' }).click();
  await expect(page).toHaveURL(/view=tasks/);
});

test('vertical swipes over a zoomed profile scroll the streams without changing the time range', async ({
  page,
}) => {
  await page.setViewportSize({ width: 1440, height: 340 });
  await page.goto('/dashboard?session=fixture-review-thread&tab=profile');
  const chart = page.locator('.profile-chart');
  await chart.getByLabel('Zoom in').click();
  await chart.evaluate((node) => node.scrollIntoView({ block: 'center' }));
  await chart.locator('.profile-track').first().hover();
  const duration = chart.locator('.zoom-controls span');
  const before = await duration.innerText();
  await page.mouse.wheel(1, 80);
  await expect.poll(() => chart.evaluate((node) => node.scrollTop)).toBeGreaterThan(0);
  await expect(duration).toHaveText(before);
  await page.mouse.wheel(0, -80);
  await expect.poll(() => chart.evaluate((node) => node.scrollTop)).toBe(0);
  await expect(duration).toHaveText(before);
});

test('profile keeps a failed round discoverable after a successful follow-up', async ({
  page,
  request,
}) => {
  const path = '/api/sessions/fixture-thread/profile';
  const {
    streams: [last],
  } = await (await request.get(path)).json();
  await page.route('**' + path, (route) =>
    route.fulfill({
      json: {
        streams: [
          {
            ...last,
            task_id: 'earlier',
            title: 'Review',
            status: 'failed',
            error: 'Backend exited',
            inputs: [
              {
                label: 'pull_request_opened',
                at: last.start,
                route: 'trigger',
                actor: 'test-author',
              },
              {
                label: 'ci_changed',
                at: last.start,
                route: 'steered',
                source: 'ci_poll',
                occurred_at: '2026-12-21T00:00:00Z',
                observed_at: last.start,
              },
            ],
          },
          { ...last, title: 'CI refresh' },
        ],
      },
    }),
  );
  await page.goto('/dashboard?session=fixture-thread&tab=profile');
  const details = page.getByRole('region', { name: 'Stream details' });
  await expect(details).toContainText('CI refresh');
  await page.getByRole('button', { name: '1 failed task · Inspect latest failure' }).click();
  await expect(details).toContainText('failed');
  await expect(details).toContainText('Review');
  await expect(page.locator('.profile-errors button')).toContainText('Backend exited');
  await expect(page.locator('.failure-mark')).toBeVisible();
  await expect(page.locator('button.input-row')).toHaveCount(2);
  await expect(page.locator('button.input-row').first()).toContainText('PR opened @test-author');
  await expect(page.locator('button.input-row').last()).toContainText('Steered');
  await page.getByLabel('Profile range').selectOption('all');
  await expect(page.locator('button.profile-row')).toHaveCount(1);
  await page.locator('.profile-track').last().hover();
  await expect(page.locator('.profile-cursor')).toBeVisible();
});

test('profile links individual events, explains idle intervals and zooms a shared session row', async ({
  page,
  request,
}) => {
  const path = '/api/sessions/fixture-thread/profile';
  const {
    streams: [template],
  } = await (await request.get(path)).json();
  const t = template.start;
  function task(title: string, start: number, end: number) {
    return {
      ...template,
      task_id: title,
      title,
      start,
      end,
      status: 'completed',
      turns: [start + 10, start + 50],
      phases: [{ state: 'running', start, end, waiting_for: [] }],
      inputs: [
        {
          label: title,
          route: 'trigger',
          at: start,
          observed_at: start - 5,
          occurred_at: new Date((start - 30) * 1000).toISOString(),
        },
      ],
    };
  }
  const first = task('Review', t, t + 150);
  const second = task('Follow-up', t + 350, t + 500);
  const inputs = [
    ...first.inputs,
    { label: 'reviewer_perspective', at: t + 2, route: 'merged', reviewer: 'alice' },
  ];
  await page.route('**' + path, (route) =>
    route.fulfill({ json: { streams: [{ ...first, inputs }, second] } }),
  );
  await page.goto('/dashboard?session=fixture-thread&tab=profile');
  const panel = page.getByRole('region', { name: 'Session profile' });
  const row = panel.locator('button.profile-row');
  await expect(row).toHaveCount(1);
  await expect(row).toContainText('2 rounds');
  await expect(row).toContainText('5m 0s');
  const details = panel.getByRole('region', { name: 'Stream details' });
  await row.locator('[data-phase]').first().click();
  await expect(details).toContainText('Review');
  await row.locator('[data-phase]').last().click();
  await expect(details).toContainText('Follow-up');
  const tooltip = panel.getByRole('tooltip');
  await row.locator('.turn-mark').first().hover();
  await expect(tooltip).toContainText('Turn 1 started');
  await expect(tooltip).toContainText('E1, E2');
  await panel.locator('.profile-gap').hover();
  await expect(tooltip).toContainText('No open tasks');
  await expect(tooltip).toContainText('3m 20s');
  await expect(tooltip).toContainText('Until observed 25s');
  await expect(tooltip).toContainText('Until admission 5s');
  const event = panel.locator('.input-row[data-event="E2"]');
  await event.hover();
  await expect(tooltip).toContainText('@alice');
  await expect(tooltip).toContainText('T1 − 8s');
  await expect(panel.locator('.event-guide')).toHaveAttribute('data-route', 'merged');
  const ticks = panel.locator('.event-tick');
  await expect(ticks).toHaveCount(2);
  await expect(ticks.first()).toHaveText('2');
  await ticks.first().click();
  await expect(ticks.last()).toHaveAttribute('data-events', 'E2');
  await ticks.last().click();
  await expect(event).toHaveAttribute('aria-pressed', 'true');
  await expect(panel.locator('button.input-row[aria-pressed=true]')).toHaveCount(1);
  await panel.locator('.input-row[data-event="E3"]').click();
  await expect(ticks).toHaveCount(1);
  await expect(ticks).toHaveAttribute('data-events', 'E3');
  await expect(details).toContainText('Follow-up');

  const reset = panel.getByLabel('Reset zoom');
  await reset.click();
  const ruler = panel.locator('.profile-ruler div span').first();
  await expect(ruler).toHaveText('0s');
  await panel.locator('.profile-gap').hover();
  await page.keyboard.down('Control');
  await page.mouse.wheel(0, -120);
  await page.keyboard.up('Control');
  await expect(ruler).not.toHaveText('0s');
  const before = await ruler.textContent();
  await page.mouse.wheel(60, 0);
  await expect(ruler).not.toHaveText(before!);
  await reset.click();
  await expect(ruler).toHaveText('0s');
  const axis = (await row.locator('.profile-track').boundingBox())!;
  const duration = panel.locator('.brush-label span');
  await page.mouse.move(axis.x + axis.width * 0.2, axis.y + 14);
  await page.mouse.down();
  await page.mouse.move(axis.x + axis.width * 0.4, axis.y + 14);
  await expect(duration).toBeVisible();
  await expect(duration).toHaveText('1m 40s');
  await page.mouse.move(axis.x + axis.width * 0.6, axis.y + 14);
  await expect(duration).toHaveText('3m 20s');
  await page.mouse.up();
  await expect(duration).toBeHidden();
  await expect(ruler).not.toHaveText('0s');
  await page.mouse.down();
  await page.mouse.move(axis.x + axis.width * 0.1, axis.y + 14);
  await expect(duration).toHaveText('1m 40s');
  const label = (await duration.boundingBox())!;
  expect(label.x + label.width).toBeCloseTo(axis.x + axis.width * 0.6, 0);
  expect(label.y).toBeCloseTo(axis.y, 0);
  await page.mouse.up();
  await page.getByLabel('Profile range').selectOption('Review');
  await expect(ruler).toHaveText('0s');
  await expect(row.locator('.profile-segment')).toHaveCount(1);
});

test('profile traces launches and actual wait sets and bins usage on the zoomed time axis', async ({
  page,
  request,
}) => {
  const path = '/api/sessions/fixture-thread/profile';
  const {
    streams: [template],
  } = await (await request.get(path)).json();
  const t = template.start;
  function phase(state: string, start: number, end: number, waiting_for: string[] = []) {
    return {
      state,
      start: t + start,
      end: t + end,
      waiting_for,
      wait_mode: waiting_for.length ? 'any' : null,
    };
  }
  function call(at: number, input_tokens: number, turn = 1) {
    return {
      at: t + at,
      input_tokens,
      output_tokens: 10,
      cached_input_tokens: 50,
      cache_write_tokens: 0,
      calls: 1,
      cached_calls: 1,
      priced_calls: 1,
      cost_usd: 0.05,
      turn,
    };
  }
  const root = {
    ...template,
    task_id: 'root',
    title: 'Review',
    inputs: [],
    start: t,
    end: t + 100,
    status: 'completed',
    turns: [t + 1, t + 62, t + 93],
    phases: [
      phase('running', 1, 25),
      phase('waiting', 25, 60, ['a', 'b']),
      phase('running', 62, 92),
      phase('waiting', 92, 92.005, ['b']),
      phase('running', 93, 100),
    ],
    calls: [call(4, 300), call(63, 200, 2), call(95, 100, 3)],
  };
  function child(id: string, title: string, start: number, end: number) {
    return {
      ...root,
      task_id: id,
      title,
      start: t + start,
      end: t + end,
      parent_id: 'root',
      session_id: id,
      phases: [phase('running', start, end)],
      turns: [t + start],
      calls: [call(start + 1, 100)],
    };
  }
  const streams = [
    root,
    child('a', 'Audit', 12, 60),
    child('b', 'Build', 12.1, 90),
    child('c', 'Other', 65, 80),
  ];
  await page.route('**' + path, (r) => r.fulfill({ json: { streams } }));
  await page.goto('/dashboard?session=fixture-thread&tab=profile');
  const chart = page.locator('.profile-chart');
  const row = chart.locator('button.profile-row').first();
  const launches = row.locator('.launch-mark b');
  await expect(launches.first()).toContainText('Launch ×2');
  await expect(page.locator('.token-summary').first()).toContainText('960 tokens');
  await expect(row.locator('.token-count')).toContainText('630');
  await expect(chart.locator('.token-track b')).toHaveText('960');
  await chart.locator('.token-plot > div:has(.generation)').first().hover();
  await expect(page.getByRole('tooltip')).toContainText('310 tokens');
  await expect(page.getByRole('tooltip')).toContainText('Cache reads');
  await launches.first().hover();
  await expect(page.getByRole('tooltip')).toContainText('Launch 2 subtasks');
  await expect(chart.locator('.launch-flow')).toHaveCount(2);
  const wait = row.locator('[data-wait]').first();
  await wait.hover();
  await expect(page.getByRole('tooltip')).toContainText('Wait any · 2 subtasks');
  await expect(page.getByRole('tooltip')).toContainText('Audit   ·   completed +35s', {
    useInnerText: true,
  });
  await expect(chart.locator('.wait-flow')).toHaveCount(1);
  await expect(chart.locator('[data-child="c"]')).toHaveCount(0);
  await wait.click();
  await chart.locator('.token-track').hover();
  await expect(chart.locator('.launch-flow')).toHaveCount(2);
  await expect(row.locator('[data-brief=true]')).toHaveCount(1);
  await expect(page.locator('.profile-activity')).toContainText('Resumed after wait');
  await chart.getByRole('button', { name: 'Zoom in' }).click();
  await expect(chart.locator('.token-track b')).toHaveText('320');
  await expect(chart.locator('.launch-flow')).toHaveCount(0);
  await chart.getByRole('button', { name: 'Reset zoom' }).click();
  await launches.first().click();
  await expect(launches).toHaveCount(2);
  await launches.first().click();
  await expect(
    page.getByRole('region', { name: 'Stream details' }).getByRole('heading'),
  ).toContainText('Audit');
});
