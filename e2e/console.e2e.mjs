// Operator console end-to-end scenarios in Chromium (Playwright for Node, no test runner needed).
// Run through scripts/console_e2e.sh, which seeds the fixtures and starts the API.
// Env: CONSOLE_URL, OWNER_TOKEN, READER_TOKEN, CONSOLE_SHOTS_DIR, CONSOLE_E2E_VIEWPORTS.
import { createRequire } from 'node:module';
import { createHash } from 'node:crypto';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

const require = createRequire(import.meta.url);
const { chromium, devices } = require('playwright');

const BASE = process.env.CONSOLE_URL;
const OWNER = process.env.OWNER_TOKEN;
const READER = process.env.READER_TOKEN;
const SHOTS = process.env.CONSOLE_SHOTS_DIR || 'console-shots';
const WANTED = (process.env.CONSOLE_E2E_VIEWPORTS || 'desktop,mobile').split(',');
if (!BASE || !OWNER || !READER) throw new Error('CONSOLE_URL, OWNER_TOKEN and READER_TOKEN are required');

const CSP = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
  + "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'";
const TABS = [
  ['command', 'Command Center'],
  ['websites', 'Websites'],
  ['intel', 'Intelligence & Opportunities'],
  ['exec', 'Execution & Decisions'],
  ['results', 'Results & Learning'],
];
// services/dispatch.py ENGINE_LABELS, as the console names the engines.
const ENGINE = { aeo: 'AEO Engine', ace: 'ACE', 'index-engine': 'Index Engine' };
const VIEWPORTS = {
  desktop: { viewport: { width: 1280, height: 800 }, deviceScaleFactor: 1 },
  mobile: { ...devices['iPhone 13'], deviceScaleFactor: 1 },
};

const results = [];

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

async function until(probe, message, timeout = 10000) {
  const deadline = Date.now() + timeout;
  let last;
  for (;;) {
    try {
      last = await probe();
      if (last) return last;
    } catch (err) {
      last = err;
    }
    if (Date.now() > deadline) throw new Error(`${message} (last: ${last instanceof Error ? last.message : last})`);
    await new Promise((r) => setTimeout(r, 100));
  }
}

const text = (page, selector) => page.locator(selector).first().innerText();

async function contains(page, selector, ...needles) {
  for (const needle of needles) {
    await until(async () => (await text(page, selector)).includes(needle), `${selector} should contain "${needle}"`);
  }
}

async function lacks(page, selector, needle) {
  const content = await text(page, selector);
  assert(!content.includes(needle), `${selector} should not contain "${needle}"`);
}

async function status(page, needle) {
  await until(async () => (await text(page, '#action-status')).includes(needle), `status should say "${needle}"`);
}

async function noOverflow(page, where) {
  const { scroll, client } = await page.evaluate(() => ({
    scroll: document.documentElement.scrollWidth, client: document.documentElement.clientWidth,
  }));
  assert(scroll <= client, `horizontal overflow on ${where}: scrollWidth ${scroll} > clientWidth ${client}`);
}

async function openTab(page, name, label) {
  await page.getByRole('tab', { name: label, exact: true }).click();
  await until(async () => (await page.getAttribute(`#tab-${name}`, 'aria-selected')) === 'true', `tab ${name} selected`);
  assert(await page.isVisible(`#panel-${name}`), `panel ${name} visible`);
}

async function shot(page, viewport, name) {
  await page.screenshot({ path: join(SHOTS, `${viewport}-${name}.png`), fullPage: true });
}

async function signIn(page, token) {
  await page.fill('#token', token);
  await page.click('#signin-form button[type="submit"]');
}

async function run(viewport) {
  const browser = await chromium.launch();
  const context = await browser.newContext(VIEWPORTS[viewport]);
  await context.addInitScript(() => {
    window.__cspViolations = [];
    document.addEventListener('securitypolicyviolation', (e) => {
      window.__cspViolations.push(`${e.violatedDirective} ${e.blockedURI}`);
    });
  });
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  const errors = [];
  const csp = [];
  // Chromium logs every 401 response as a console error; each deliberate one is counted here.
  let expected401 = 0;
  page.on('console', (msg) => {
    if (msg.type() !== 'error') return;
    if (expected401 > 0 && msg.text().includes('status of 401')) {
      expected401 -= 1;
      return;
    }
    errors.push(msg.text());
  });
  page.on('pageerror', (err) => errors.push(`page error: ${err.message}`));
  const collectCsp = async () => {
    csp.push(...await page.evaluate(() => window.__cspViolations || []));
  };

  const step = async (name, fn) => {
    const started = Date.now();
    try {
      await fn();
      results.push({ viewport, name, ok: true });
      console.log(`  ok    [${viewport}] ${name} (${Date.now() - started} ms)`);
    } catch (err) {
      results.push({ viewport, name, ok: false, error: err.message });
      console.log(`  FAIL  [${viewport}] ${name}: ${err.message}`);
      await page.screenshot({ path: join(SHOTS, `${viewport}-FAILED.png`), fullPage: true }).catch(() => {});
      throw err;
    }
  };

  try {
    await step('GET /console serves the sign-in form with security headers', async () => {
      const response = await page.goto(`${BASE}/console`);
      const headers = response.headers();
      assert(response.status() === 200, `status ${response.status()}`);
      assert(headers['content-security-policy'] === CSP, `CSP header: ${headers['content-security-policy']}`);
      assert(headers['x-content-type-options'] === 'nosniff', 'nosniff');
      assert(headers['referrer-policy'] === 'no-referrer', 'referrer policy');
      assert(headers['cache-control'] === 'no-store', 'cache-control');
      await page.waitForSelector('#signin-form', { state: 'visible' });
      assert(await page.isHidden('#app-view'), 'app hidden before sign-in');
      const label = await page.locator('label[for="token"]').innerText();
      assert(label.includes('API token'), 'token input is labelled');
    });

    await step('a bad token is refused', async () => {
      expected401 += 1;
      await signIn(page, 'not-a-valid-token-0123456789');
      await until(async () => (await text(page, '#signin-status')).includes('not valid'), 'failure message');
      assert(await page.isHidden('#app-view'), 'app stays hidden');
      const cookies = await page.context().cookies();
      assert(!cookies.some((c) => c.name === 'ahcp_console_session'), 'no session cookie after failure');
    });

    await step('the owner token signs in (HttpOnly, SameSite=Strict cookie)', async () => {
      await signIn(page, OWNER);
      await page.waitForSelector('#app-view', { state: 'visible' });
      await contains(page, '#who-name', 'owner');
      await until(async () => (await text(page, '#generated-at')) !== 'not loaded yet', 'generated_at shown');
      assert(await page.getAttribute('#tab-command', 'aria-selected') === 'true', 'Command Center is the default tab');
      const cookie = (await page.context().cookies()).find((c) => c.name === 'ahcp_console_session');
      assert(cookie && cookie.httpOnly && cookie.sameSite === 'Strict' && cookie.path === '/', 'cookie flags');
      assert(await page.evaluate(() => !document.cookie.includes('ahcp_console_session')), 'cookie hidden from JS');
    });

    await step('Command Center shows the seeded records; missing data stays missing', async () => {
      await contains(page, '#blockers', 'UNRESOLVED_WRITE', 'INTEGRATION_FAILED', 'INTEGRATION_DEGRADED');
      await contains(page, '#missions', '[fixture] Collapse a three-hop redirect chain',
        'Owner: Index Engine (canonical_redirect_index_recovery)', 'Waiting on Index Engine');
      await contains(page, '#health', 'NOT_CONFIGURED', 'FAILED', 'VERIFIED', 'last verified never');
      await contains(page, '#spend', 'of 5.0 USD limit', '13200', 'of 200000 limit', '3 made, 3 avoided, 1 refused, 1 failed');
      await contains(page, '#verified', '7-day window', '+16.7%');
      await contains(page, '#running', 'Last finished run', 'Runs in the last 24 h', 'Autonomy');
      await contains(page, '#kill-state', 'OFF');
      await contains(page, '#kill-switch', 'Production writes: disabled');
      const approvals = await page.locator('#approvals li.approval').count();
      assert(approvals >= 1, 'at least one approval is pending');
      assert(await page.locator('#approvals button:has-text("Authorize")').count() === approvals, 'one Authorize button per approval');
      // Each approval names the engine that owns the work; a measurement holdout is never offered.
      assert(await page.locator('#approvals li.approval:has-text("Owner: ")').count() === approvals,
        'every approval names its owner');
      await contains(page, '#approvals', 'Owner: ACE (affiliate_links)', 'Authorize hands this to ACE.',
        'Owner: AEO Engine (seo_titles_descriptions)', 'Authorize hands this to AEO Engine.');
      await lacks(page, '#approvals', '[fixture] Held out');
      await noOverflow(page, 'Command Center');
      await shot(page, viewport, 'command-center');
    });

    await step('kill switch round trip with a reason, reflected after refresh and reload', async () => {
      const reason = `[e2e ${viewport}] incident drill`;
      await page.click('#kill-switch button[data-write]');
      await status(page, 'reason of at least 3 characters');
      await page.fill('#kill-switch input', reason);
      await page.click('#kill-switch button[data-write]');
      await status(page, 'Kill switch is on');
      await page.click('#refresh');
      await status(page, 'Refreshed');
      await contains(page, '#kill-state', 'ON', 'All writes are paused.');
      await contains(page, '#kill-switch', reason);
      await contains(page, '#blockers', 'KILL_SWITCH_ON');
      await collectCsp();
      await page.reload();
      await page.waitForSelector('#app-view', { state: 'visible' });
      await contains(page, '#kill-switch', 'All writes are paused.', reason);
      await page.fill('#kill-switch input', `[e2e ${viewport}] drill over`);
      await page.click('#kill-switch button[data-write]');
      await status(page, 'Kill switch is off');
      await page.click('#refresh');
      await status(page, 'Refreshed');
      await contains(page, '#kill-state', 'OFF');
      await contains(page, '#kill-switch', 'drill over');
      await lacks(page, '#blockers', 'KILL_SWITCH_ON');
    });

    await step('authorize a pending approval with a note', async () => {
      const item = page.locator('#approvals li.approval').first();
      const id = await item.getAttribute('data-opportunity');
      const note = `[e2e ${viewport}] approved for planning`;
      await item.locator('input').fill(note);
      await item.locator('button:has-text("Authorize")').click();
      await status(page, 'Authorized:');
      await status(page, 'Hermes hands it to');
      await until(async () => (await page.locator(`#approvals li[data-opportunity="${id}"]`).count()) === 0,
        'the approval leaves the queue');
      const record = await page.evaluate(async (oid) => (await fetch(`/v1/opportunities/${oid}`)).json(), id);
      assert(record.state === 'AUTHORIZED' && record.decided_by === 'owner' && record.decision_note === note,
        `stored decision: ${JSON.stringify([record.state, record.decided_by, record.decision_note])}`);
      // Ownership and dispatch fields of GET /v1/opportunities: handed over at the next analysis run.
      assert(ENGINE[record.owner_engine] && typeof record.scope === 'string' && record.holdout === false
        && record.dispatch_state === 'NOT_DISPATCHED' && record.dispatch_ref === null
        && record.dispatched_at === null && record.completed_at === null && record.completed_ref === null,
        `dispatch fields: ${JSON.stringify([record.scope, record.owner_engine, record.dispatch_state, record.holdout])}`);
      await contains(page, `#missions`, `Authorized: Hermes hands this to ${ENGINE[record.owner_engine]} at its next analysis run.`);
    });

    await step('Websites: one row per site with flags, writes, health and opportunities', async () => {
      await openTab(page, 'websites', 'Websites');
      await contains(page, '#sites', 'shoes.fixture.example', 'garden.fixture.example', 'tools.fixture.example');
      const garden = '#sites tr[data-site="garden.fixture.example"]';
      await contains(page, garden, 'PAUSED', 'Search Console access failure', 'FAILED');
      const tools = '#sites tr[data-site="tools.fixture.example"]';
      await contains(page, tools, 'No probe yet', 'NOT PAUSED');
      await contains(page, '#sites tr[data-site="shoes.fixture.example"]', 'VERIFIED', 'No site flag recorded');
      await noOverflow(page, 'Websites');
      await shot(page, viewport, 'websites');
      await page.fill(`${tools} input`, `[e2e ${viewport}] pause drill`);
      await page.click(`${tools} button:has-text("Pause site")`);
      await status(page, 'tools.fixture.example is paused');
      await contains(page, tools, 'pause drill');
      // A reason being typed survives a re-render (a refresh queued behind another one).
      await page.fill(`${tools} input`, `[e2e ${viewport}] pause drill over`);
      await page.click('#refresh');
      await status(page, 'Refreshed.');
      assert(await page.inputValue(`${tools} input`) === `[e2e ${viewport}] pause drill over`,
        'a reason being typed was lost on refresh');
      await page.click(`${tools} button:has-text("Unpause site")`);
      await status(page, 'no longer paused');
      await contains(page, tools, 'NOT PAUSED', 'pause drill over');
    });

    await step('Intelligence & Opportunities: table, filters, detail with history', async () => {
      await openTab(page, 'intel', 'Intelligence & Opportunities');
      await contains(page, '#opportunities', '[fixture] Fix the sitemap', 'RECOVERY', 'GROWTH', 'MONETIZATION');
      await lacks(page, '#opportunities', '[fixture] Expand a thin comparison page');
      await page.selectOption('#opp-state', '');
      await contains(page, '#opportunities', '[fixture] Expand a thin comparison page', 'REJECTED');
      await page.selectOption('#opp-pathway', 'MONETIZATION');
      await lacks(page, '#opportunities', '[fixture] Collapse a three-hop redirect chain');
      await page.selectOption('#opp-pathway', '');
      await page.click('#opportunities tr[data-opportunity="opp-fx-schema"] button');
      await page.waitForSelector('#opp-detail', { state: 'visible' });
      await contains(page, '#opp-detail', 'Unverified: FAQ markup', 'None recorded.', '(new) → DISCOVERED');
      assert(await page.evaluate(() => document.activeElement && document.activeElement.id === 'opp-detail'),
        'focus moves to the detail view');
      await page.click('#opportunities tr[data-opportunity="opp-fx-redirects"] button');
      await contains(page, '#opp-detail', 'PRIORITIZED → AUTHORIZED by owner', 'ev-fx-redirect-probe',
        'one redirect hop at most', 'hops', 'Index Engine (canonical_redirect_index_recovery)',
        'Waiting on Index Engine: no matching queue item yet', 'AUTHORIZED, state unchanged, noted by dispatch',
        'NEEDS_OWNER_ACTION: Index Engine owns');
      await contains(page, '#opportunities tr[data-opportunity="opp-fx-heldout"]', 'held out', 'Owner: AEO Engine (answerability)');
      await contains(page, '#opportunities tr[data-opportunity="opp-fx-done"]', 'VALIDATED', 'done by owner');
      await page.click('#opportunities tr[data-opportunity="opp-fx-dispatched"] button');
      await contains(page, '#opp-detail', 'Handed to AEO Engine: queue item aeo:data/actions.json#4021',
        'AEO Engine (content)');
      await page.click('#opportunities tr[data-opportunity="opp-fx-done"] button');
      await contains(page, '#opp-detail', 'Done by AEO Engine: aeo:data/fixes/tools.fixture.example.json:faq_schema:88@fixture',
        'EXECUTING → VALIDATED by dispatch');
      // A measurement holdout says so and offers no Authorize button (the API would answer 409).
      await page.click('#opportunities tr[data-opportunity="opp-fx-heldout"] button');
      await contains(page, '#opp-detail', 'Held out for measurement', 'it cannot be authorized',
        'DISCOVERED, state unchanged, noted by holdout');
      assert(await page.locator('#opp-detail button:has-text("Authorize")').count() === 0, 'no Authorize for a holdout');
      assert(await page.locator('#opp-detail button:has-text("Reject")').count() === 1, 'a holdout may still be rejected');
      await noOverflow(page, 'Intelligence & Opportunities');
      await shot(page, viewport, 'intelligence-opportunities');
      await page.click('#opp-detail button:has-text("Close details")');
      assert(await page.isHidden('#opp-detail'), 'detail closes');
    });

    await step('Execution & Decisions: intents, hashes, change locks, flags; resolve one write', async () => {
      await openTab(page, 'exec', 'Execution & Decisions');
      await contains(page, '#writes', 'mx-fx-validated', 'Settled', 'released', 'held (not released)', '#41');
      // Hashes as stored by the seed (scripts/console_e2e_seed.py: sha256 of "fixture:<id>:before").
      const before = createHash('sha256').update('fixture:mx-fx-conflict:before').digest('hex');
      const shown = page.locator('#writes tr[data-mutation="mx-fx-conflict"] code.hash').first();
      assert((await shown.innerText()) === `${before.slice(0, 12)}…`, 'before-hash prefix shown');
      assert((await shown.getAttribute('title')) === before, 'full before-hash in the title');
      await contains(page, '#flags', 'site:garden.fixture.example', 'Production writes: disabled');
      const row = page.locator('#writes tr:has(form)').first();
      const id = await row.getAttribute('data-mutation');
      await noOverflow(page, 'Execution & Decisions');
      await shot(page, viewport, 'execution-decisions');
      await row.locator('select').selectOption('NOT_APPLIED');
      await row.locator('input').fill(`[e2e ${viewport}] checked wp-admin: old value still live`);
      await row.locator('button:has-text("Resolve")').click();
      await status(page, `${id}:`);
      await status(page, '→ NOT_APPLIED');
      await contains(page, `#writes tr[data-mutation="${id}"]`, 'NOT_APPLIED', 'Settled');
    });

    await step('Results & Learning: measured, incomplete and unmeasured windows; counters; runs', async () => {
      await openTab(page, 'results', 'Results & Learning');
      const title = '#windows article[data-mutation="am-fx-title"]';
      await contains(page, `${title} [data-window="7"]`, 'OK', '120', '140', '+16.7%', '2.69%', 'lower is better');
      await contains(page, `${title} [data-window="14"]`, 'INCOMPLETE_WINDOW', 'No metrics recorded');
      assert(await page.locator(`${title} [data-window="14"] table`).count() === 0, 'no metric table for an incomplete window');
      await contains(page, `${title} [data-window="28"]`, 'Not measured yet.');
      await contains(page, '#windows article[data-mutation="am-fx-content"] [data-window="7"]', 'NO_PAGE_DATA');
      await contains(page, '#inference', 'Calls made', '3', 'Calls refused');
      await contains(page, '#learning', 'Execution (did the change land and hold?)', 'Method:', 'nothing is controlled for',
        "Hermes' changes by model and prompt version", 'fixture-model', 'not recorded');
      // Matched-control results and calibration, as computed by the seed from its fixture panel.
      await contains(page, '#did', 'OK', 'Edit records read', '14', 'another edit in the window: 2',
        'URL not in the Search Console export: 1', 'Engine × kind: ace · box_added', '+5.5 [+3.961, +7.039] (n=6)',
        'Engine × kind: aeo · faq_schema', '0 [-1.508, +1.508] (n=5)', 'Opportunity code: LOW_CTR',
        'holdouts not available', 'Not controlled for', 'the data is weekly');
      await contains(page, '#calibration', 'ace · box_added', '×1.063', 'code LOW_CTR', '×1.05', 'aeo · faq_schema',
        'did-matched-controls/v1', 'prior priority stands');
      await contains(page, '#runs', '[fixture] Audit revenue pages', 'No interventions recorded.');
      await page.locator('#runs button:has-text("Show run record")').first().click();
      await contains(page, '#runs', 'READ_ONLY', 'DONE');
      await noOverflow(page, 'Results & Learning');
      await shot(page, viewport, 'results-learning');
    });

    await step('tabs work from the keyboard (arrows, Home, End, Tab into the panel)', async () => {
      await page.focus('#tab-results');
      await page.keyboard.press('Home');
      const active = () => page.evaluate(() => document.activeElement.id);
      assert(await active() === 'tab-command', 'Home focuses the first tab');
      assert(await page.isVisible('#panel-command'), 'Home shows the first panel');
      await page.keyboard.press('ArrowRight');
      assert(await active() === 'tab-websites' && await page.isVisible('#panel-websites'), 'ArrowRight');
      await page.keyboard.press('ArrowLeft');
      await page.keyboard.press('ArrowLeft');
      assert(await active() === 'tab-results' && await page.isVisible('#panel-results'), 'ArrowLeft wraps');
      await page.keyboard.press('End');
      assert(await active() === 'tab-results', 'End');
      await page.keyboard.press('Home');
      await page.keyboard.press('Tab');
      assert(await active() === 'panel-command', 'Tab moves into the selected panel');
      const tabIndexes = await page.$$eval('[role="tab"]', (tabs) => tabs.map((t) => t.tabIndex));
      assert(tabIndexes.filter((i) => i === 0).length === 1, 'one tab in the tab order');
    });

    if (viewport === 'mobile') {
      await step('no horizontal overflow at 360 px on any workspace', async () => {
        await page.setViewportSize({ width: 360, height: 740 });
        for (const [name, label] of TABS) {
          await openTab(page, name, label);
          await noOverflow(page, `${label} at 360 px`);
        }
        await page.setViewportSize(VIEWPORTS.mobile.viewport);
      });
    }

    await step('sign-out returns to the form and revokes the session', async () => {
      await page.click('#sign-out');
      await page.waitForSelector('#signin-form', { state: 'visible' });
      assert(await page.isHidden('#app-view'), 'app hidden after sign-out');
      await contains(page, '#signin-status', 'Signed out.');
      expected401 += 1;
      const code = await page.evaluate(async () => (await fetch('/v1/console/summary')).status);
      assert(code === 401, `summary after sign-out answered ${code}`);
    });

    await step('the reader token sees no write actions, with the reason shown', async () => {
      await signIn(page, READER);
      await page.waitForSelector('#app-view', { state: 'visible' });
      await contains(page, '#who-name', 'reader');
      await contains(page, '#kill-switch', 'lacks the controls:write scope');
      await contains(page, '#approvals', 'lacks the controls:write scope');
      await openTab(page, 'websites', 'Websites');
      await contains(page, '#sites', 'lacks the controls:write scope');
      await openTab(page, 'exec', 'Execution & Decisions');
      await contains(page, '#writes', 'need the controls:read scope');
      await openTab(page, 'intel', 'Intelligence & Opportunities');
      await page.click('#opportunities tr[data-opportunity="opp-fx-ctr"] button');
      await contains(page, '#opp-detail', 'lacks the controls:write scope');
      const writeButtons = await page.locator('[data-write]').count();
      assert(writeButtons === 0, `${writeButtons} write controls rendered for the reader`);
      await page.click('#sign-out');
      await page.waitForSelector('#signin-form', { state: 'visible' });
    });

    await step('no console errors and no CSP violations', async () => {
      await collectCsp();
      assert(csp.length === 0, `CSP violations: ${csp.join(' | ')}`);
      assert(errors.length === 0, `console errors: ${errors.join(' | ')}`);
    });
  } catch (_) {
    // The failing step is recorded; later steps depend on it.
  } finally {
    await browser.close();
  }
}

mkdirSync(SHOTS, { recursive: true });
for (const viewport of WANTED) {
  if (!VIEWPORTS[viewport]) throw new Error(`unknown viewport ${viewport}`);
  console.log(`== ${viewport}`);
  await run(viewport);
}
const failed = results.filter((r) => !r.ok);
console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`
  + ` (${WANTED.join(', ')}); screenshots in ${SHOTS}`);
process.exit(failed.length ? 1 : 0);
