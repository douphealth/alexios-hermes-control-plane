// Hermes operator console. Vanilla JS, no third-party code, no inline handlers.
// Every value from the API is rendered with textContent or text nodes, never as HTML.
// Missing data is shown as missing ("not reported", "not measured yet", "no probe yet"), never 0.
'use strict';

(() => {
  const CONTROLS_READ = 'controls:read';
  const CONTROLS_WRITE = 'controls:write';
  const TABS = ['command', 'websites', 'intel', 'exec', 'results'];
  const OPEN_STATES = ['DISCOVERED', 'EVIDENCE_VERIFIED', 'PRIORITIZED', 'AUTHORIZED', 'EXECUTING'];
  // States from which a person may reject an opportunity (services/opportunities.py TRANSITIONS).
  const REJECTABLE = ['DISCOVERED', 'EVIDENCE_VERIFIED', 'PRIORITIZED', 'AUTHORIZED', 'EXECUTING'];
  const RESOLUTIONS = ['NOT_APPLIED', 'VALIDATED', 'ROLLED_BACK'];
  const WINDOWS = [7, 14, 28];
  // Row limits of the endpoints this page reads (api/main.py), to say when a list may be cut off.
  const RESULTS_LIMIT = 40;
  const SUMMARY_OPEN_LIMIT = 200;
  const OPPORTUNITY_LIMIT = 500;
  const WINDOW_STATUS = {
    OK: 'Measured: complete window with Search Console data for this URL.',
    NO_PAGE_DATA: 'Complete window, but Search Console has no row for this URL (no impressions, or a URL variant). No metrics recorded.',
    INCOMPLETE_WINDOW: 'Search Console had not reported every day of this window. No metrics recorded.',
    LEGACY_BASELINE: 'Recorded before missing data was tracked: zeros may be missing data.',
    LEGACY_ZERO_FILLED: 'Recorded before missing data was tracked: zeros may be missing data.',
  };
  const HEALTH_CLASS = {
    VERIFIED: 'ok', DEGRADED: 'warn', FAILED: 'bad', NOT_CONFIGURED: 'neutral', UNVERIFIED: 'warn',
  };
  // Engines of the ownership contract (services/dispatch.py ENGINE_LABELS). Others show their id.
  const ENGINE_LABEL = { aeo: 'AEO Engine', ace: 'ACE', 'index-engine': 'Index Engine' };
  // Dispatch states other than NOT_DISPATCHED (services/opportunities.py DISPATCH_STATES).
  const DISPATCH_BADGE = {
    DISPATCHED: ['handed to owner', 'ok'],
    NEEDS_OWNER_ACTION: ['waiting on owner', 'warn'],
    COMPLETED_BY_OWNER: ['done by owner', 'ok'],
    HELD_OUT: ['held out', 'neutral'],
  };

  const state = {
    session: null,
    summary: null,
    opportunities: null,
    opportunitiesError: null,
    writes: null,
    writesError: null,
    detailId: null,
    busy: false,
    again: null,
  };
  let formSeq = 0;

  const $ = (id) => document.getElementById(id);

  // Build an element. Children that are strings become text nodes (Element.append).
  function h(tag, attrs, ...children) {
    const el = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value === null || value === undefined || value === false) continue;
      if (key === 'class') el.className = value;
      else if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
      else el.setAttribute(key, value === true ? '' : String(value));
    }
    for (const child of children.flat(Infinity)) {
      if (child === null || child === undefined || child === false) continue;
      el.append(child instanceof Node ? child : String(child));
    }
    return el;
  }

  // Text inputs under `el` keyed by their label's text; a label used twice is ambiguous and skipped.
  function labelledInputs(el) {
    const byLabel = new Map();
    for (const input of el.querySelectorAll('input[type="text"]')) {
      const label = input.id ? el.querySelector(`label[for="${input.id}"]`) : null;
      if (!label) continue;
      const key = label.textContent;
      byLabel.set(key, byLabel.has(key) ? null : input);
    }
    return byLabel;
  }

  // A re-render (a refresh queued behind another one, for instance) must not lose a reason the
  // operator is typing: drafts are carried over by label, with focus and caret.
  function fill(id, ...children) {
    const el = $(id);
    const drafts = [];
    for (const [key, input] of labelledInputs(el)) {
      if (input && input.value) {
        drafts.push({ key, value: input.value, focused: document.activeElement === input,
          caret: [input.selectionStart, input.selectionEnd] });
      }
    }
    el.replaceChildren(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
    if (drafts.length) {
      const fresh = labelledInputs(el);
      for (const draft of drafts) {
        const input = fresh.get(draft.key);
        if (!input) continue;
        input.value = draft.value;
        if (draft.focused) {
          input.focus();
          input.setSelectionRange(...draft.caret);
        }
      }
    }
    return el;
  }

  const has = (scope) => Boolean(state.session && state.session.scopes.includes(scope));
  const missing = (text) => h('span', { class: 'missing' }, text);
  const muted = (text) => h('p', { class: 'muted' }, text);

  function fmtTime(iso) {
    if (!iso) return 'not recorded';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return `${d.toISOString().slice(0, 16).replace('T', ' ')} UTC`;
  }

  function timeEl(iso) {
    return iso ? h('time', { datetime: iso }, fmtTime(iso)) : missing('not recorded');
  }

  function num(value, digits) {
    if (value === null || value === undefined || value === '') return null;
    const n = Number(value);
    if (!Number.isFinite(n)) return String(value);
    if (digits === undefined) return String(n);
    const fixed = n.toFixed(digits);
    return fixed.includes('.') ? fixed.replace(/0+$/, '').replace(/\.$/, '') : fixed;
  }

  function metric(value, kind) {
    if (value === null || value === undefined) return missing('not reported');
    if (kind === 'ctr') return `${num(Number(value) * 100, 2)}%`;
    if (kind === 'position') return num(value, 1);
    return num(value, 0);
  }

  function pct(value) {
    if (value === null || value === undefined) return missing('not computed');
    const n = Number(value) * 100;
    return `${n > 0 ? '+' : ''}${num(n, 1)}%`;
  }

  function badge(text, kind) {
    return h('span', { class: `badge ${kind || 'neutral'}` }, text);
  }

  function siteKey(value) {
    let text = String(value || '').trim().toLowerCase();
    if (text.includes('://')) {
      try { text = new URL(text).hostname; } catch (_) { text = ''; }
    }
    text = text.split('/')[0].split(':')[0];
    return text.startsWith('www.') ? text.slice(4) : text;
  }

  function list(items, render, emptyText) {
    if (!items || items.length === 0) return muted(emptyText);
    return h('ul', { class: 'plain' }, items.map((item) => h('li', null, render(item))));
  }

  function dl(pairs) {
    return h('dl', { class: 'pairs' }, pairs.map(([k, v]) => [h('dt', null, k), h('dd', null, v)]));
  }

  // Table cells keep their content in one wrapper so the stacked (mobile) layout has two columns.
  function td(label, ...children) {
    return h('td', { 'data-label': label }, h('div', { class: 'cell' }, children));
  }

  function rowHead(label, ...children) {
    return h('th', { scope: 'row', 'data-label': label }, h('div', { class: 'cell' }, children));
  }

  function plainValue(value) {
    if (value === null || value === undefined) return missing('not recorded');
    if (typeof value === 'object') return h('code', null, JSON.stringify(value));
    return String(value);
  }

  // ---- API -------------------------------------------------------------------------------

  class ApiError extends Error {
    constructor(status, message) {
      super(message);
      this.status = status;
    }
  }

  function describeDetail(detail) {
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) {
      return detail.map((d) => (d && d.msg ? `${(d.loc || []).slice(1).join('.')}: ${d.msg}` : JSON.stringify(d))).join('; ');
    }
    return JSON.stringify(detail);
  }

  async function api(method, path, body) {
    const headers = { Accept: 'application/json' };
    const init = { method, headers, credentials: 'same-origin', cache: 'no-store' };
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    if (method !== 'GET' && state.session) headers['X-AHCP-CSRF'] = state.session.csrf_token;
    let response;
    try {
      response = await fetch(path, init);
    } catch (_) {
      throw new ApiError(0, 'the API did not answer (network error)');
    }
    let data = null;
    if ((response.headers.get('content-type') || '').includes('application/json')) {
      try { data = await response.json(); } catch (_) { data = null; }
    }
    if (!response.ok) {
      const message = data && data.detail !== undefined ? describeDetail(data.detail) : `HTTP ${response.status}`;
      if (response.status === 401 && path !== '/console/session' && state.session) {
        signedOut('Your session ended. Sign in again.');
      }
      throw new ApiError(response.status, message);
    }
    return data;
  }

  function announce(message, isError) {
    const el = $('action-status');
    el.classList.toggle('error', Boolean(isError));
    el.textContent = message;
  }

  // ---- Session ---------------------------------------------------------------------------

  async function boot() {
    $('signin-form').addEventListener('submit', onSignIn);
    $('sign-out').addEventListener('click', onSignOut);
    $('refresh').addEventListener('click', () => refresh(true));
    $('tabs').addEventListener('keydown', onTabKey);
    for (const name of TABS) $(`tab-${name}`).addEventListener('click', () => selectTab(name, false));
    $('opp-state').addEventListener('change', renderOpportunities);
    $('opp-pathway').addEventListener('change', renderOpportunities);
    $('opp-filter').addEventListener('submit', (ev) => ev.preventDefault());
    let session = null;
    try {
      session = await api('GET', '/console/session');
    } catch (err) {
      $('signin-status').textContent = `Could not check the session: ${err.message}`;
      return;
    }
    if (session && session.authenticated) await enter(session, false);
    else $('token').focus();
  }

  async function onSignIn(ev) {
    ev.preventDefault();
    const input = $('token');
    const status = $('signin-status');
    const button = ev.target.querySelector('button[type="submit"]');
    const token = input.value.trim();
    status.classList.remove('error');
    if (!token) {
      status.textContent = 'Paste a token first.';
      status.classList.add('error');
      input.focus();
      return;
    }
    button.disabled = true;
    status.textContent = 'Checking the token…';
    try {
      const session = await api('POST', '/console/session', { token });
      input.value = '';
      status.textContent = '';
      await enter(session, true);
    } catch (err) {
      status.classList.add('error');
      if (err.status === 401) status.textContent = 'Sign-in failed: that token is not valid.';
      else if (err.status === 429) status.textContent = 'Sign-in failed: too many attempts. Wait a minute and try again.';
      else status.textContent = `Sign-in failed: ${err.message}.`;
      input.select();
    } finally {
      button.disabled = false;
    }
  }

  async function enter(session, moveFocus) {
    state.session = session;
    $('signin-view').hidden = true;
    $('app-view').hidden = false;
    $('who').hidden = false;
    $('who-name').textContent = session.principal;
    $('who-scopes').textContent = `(${session.scopes.join(', ') || 'no scopes'})`;
    const fromHash = location.hash.replace('#', '');
    selectTab(TABS.includes(fromHash) ? fromHash : 'command', moveFocus);
    await refresh(false);
  }

  async function onSignOut() {
    try {
      await api('DELETE', '/console/session');
    } catch (err) {
      if (err.status !== 401) {
        announce(`Sign-out failed: ${err.message}.`, true);
        return;
      }
    }
    signedOut('Signed out.');
  }

  function signedOut(message) {
    state.session = null;
    state.summary = null;
    state.opportunities = null;
    state.writes = null;
    state.detailId = null;
    for (const id of ['blockers', 'kill-switch', 'spend', 'approvals', 'missions', 'verified', 'health',
      'sites', 'opportunities', 'flags', 'authorizations', 'writes', 'windows', 'inference', 'runs']) fill(id);
    fill('opp-detail').hidden = true;
    $('generated-at').textContent = 'not loaded yet';
    announce('');
    $('app-view').hidden = true;
    $('who').hidden = true;
    $('signin-view').hidden = false;
    const status = $('signin-status');
    status.classList.remove('error');
    status.textContent = message;
    $('token').focus();
  }

  // ---- Tabs (WAI-ARIA tabs, automatic activation) ---------------------------------------

  function selectTab(name, focus) {
    for (const tab of TABS) {
      const on = tab === name;
      const button = $(`tab-${tab}`);
      button.setAttribute('aria-selected', String(on));
      button.tabIndex = on ? 0 : -1;
      $(`panel-${tab}`).hidden = !on;
    }
    if (focus) $(`tab-${name}`).focus();
    if (location.hash !== `#${name}`) history.replaceState(null, '', `#${name}`);
  }

  function onTabKey(ev) {
    const current = TABS.findIndex((t) => $(`tab-${t}`).getAttribute('aria-selected') === 'true');
    let next = null;
    if (ev.key === 'ArrowRight' || ev.key === 'ArrowDown') next = (current + 1) % TABS.length;
    else if (ev.key === 'ArrowLeft' || ev.key === 'ArrowUp') next = (current - 1 + TABS.length) % TABS.length;
    else if (ev.key === 'Home') next = 0;
    else if (ev.key === 'End') next = TABS.length - 1;
    if (next === null) return;
    ev.preventDefault();
    selectTab(TABS[next], true);
  }

  // ---- Loading ---------------------------------------------------------------------------

  async function refresh(announceDone) {
    if (!state.session) return;
    if (state.busy) {
      state.again = { announce: Boolean(announceDone || (state.again && state.again.announce)) };
      return;
    }
    state.busy = true;
    const button = $('refresh');
    button.disabled = true;
    if (announceDone) announce('Refreshing…');
    try {
      const [summary, opportunities, writes, status, learning] = await Promise.allSettled([
        api('GET', '/v1/console/summary'),
        api('GET', `/v1/opportunities?limit=${OPPORTUNITY_LIMIT}`),
        has(CONTROLS_READ) ? api('GET', '/v1/writes?limit=200') : Promise.resolve(null),
        api('GET', '/v1/system/status'),
        api('GET', '/v1/learning'),
      ]);
      if (!state.session) return;
      if (summary.status === 'rejected') {
        announce(`Could not load the summary: ${summary.reason.message}.`, true);
        return;
      }
      state.summary = summary.value;
      state.opportunities = opportunities.status === 'fulfilled' ? opportunities.value.opportunities : null;
      state.opportunitiesError = opportunities.status === 'rejected' ? opportunities.reason.message : null;
      state.writes = writes.status === 'fulfilled' && writes.value ? writes.value.writes : null;
      state.writesError = writes.status === 'rejected' ? writes.reason.message : null;
      state.status = status.status === 'fulfilled' ? status.value : null;
      state.statusError = status.status === 'rejected' ? status.reason.message : null;
      state.learning = learning.status === 'fulfilled' ? learning.value : null;
      state.learningError = learning.status === 'rejected' ? learning.reason.message : null;
      render();
      if (state.detailId) await openDetail(state.detailId, false);
      if (announceDone) announce(`Refreshed. Data as of ${fmtTime(state.summary.generated_at)}.`);
    } finally {
      state.busy = false;
      button.disabled = false;
    }
    const queued = state.again;
    state.again = null;
    if (queued) await refresh(queued.announce);
  }

  function render() {
    const s = state.summary;
    const generated = $('generated-at');
    generated.textContent = fmtTime(s.generated_at);
    generated.setAttribute('datetime', s.generated_at);
    renderBlockers(s);
    renderRunning();
    renderKillSwitch(s);
    renderSpend(s);
    renderApprovals(s);
    renderMissions(s);
    renderVerified(s);
    renderHealth(s);
    renderSites(s);
    renderOpportunities();
    renderExecution(s);
    renderResults(s);
    renderLearning();
  }

  function renderRunning() {
    const st = state.status;
    if (!st) {
      fill('running', h('p', { class: 'note' }, `Could not load the system status: ${state.statusError || 'no response'}.`));
      return;
    }
    const busy = st.running_analyses.length + st.model_calls_in_flight.length + st.writes_in_flight.length;
    fill('running',
      busy === 0 ? muted('Nothing is running.') : null,
      st.running_analyses.length ? h('h4', null, 'Analyses') : null,
      st.running_analyses.length ? list(st.running_analyses, (r) => [h('code', null, r.run_id), ` · ${r.phase} · started `, timeEl(r.created_at)], '') : null,
      st.model_calls_in_flight.length ? h('h4', null, 'Model calls in flight') : null,
      st.model_calls_in_flight.length ? list(st.model_calls_in_flight, (c) => [`${c.role} (${c.tier}) on ${c.provider || 'unknown provider'} since `, timeEl(c.created_at)], '') : null,
      st.writes_in_flight.length ? h('h4', null, 'Writes in flight') : null,
      st.writes_in_flight.length ? list(st.writes_in_flight, (w) => [badge(w.state, 'warn'), ' ', h('span', { class: 'wrap' }, w.target_url), ` · ${w.field} · ${w.mode} · since `, timeEl(w.updated_at)], '') : null,
      dl([
        ['Last finished run', st.latest_run ? [h('code', null, st.latest_run.run_id), ` ${st.latest_run.status} `, timeEl(st.latest_run.completed_at)] : missing('none recorded')],
        ['Last failed run', st.latest_failure ? [h('code', null, st.latest_failure.run_id), ' ', timeEl(st.latest_failure.completed_at)] : 'none recorded'],
        ['Runs in the last 24 h', Object.keys(st.runs_24h).length ? Object.entries(st.runs_24h).map(([k, v]) => `${k} ${v}`).join(', ') : 'none'],
        ['Autonomy', `${st.autonomous_enabled ? 'enabled' : 'disabled'} · mode ${st.autonomous_mode} · production writes ${st.production_writes_enabled ? 'allowed' : 'off'}`],
      ]));
  }

  function interval(v) {
    if (!v || v.verdict === 'INSUFFICIENT_DATA') return missing(`n=${v ? v.n : 0}, too few to judge`);
    return `${num(v.mean, 1)} [${num(v.low, 1)}, ${num(v.high, 1)}] (n=${v.n})`;
  }

  const VERDICT_KIND = { IMPROVED: 'ok', WORSENED: 'bad', INCONCLUSIVE: 'neutral', INSUFFICIENT_DATA: 'neutral' };
  // Difference-in-differences groups shown in the table, in this order (services/causal.py).
  const DID_DIMENSIONS = {
    engine_kind: 'Engine × kind',
    engine_scope: 'Engine × ownership scope',
    site: 'Site',
    opportunity_code: 'Opportunity code',
    hermes_variant: 'Hermes model / prompt',
  };
  const EXCLUSIONS = {
    not_in_export: 'URL not in the Search Console export',
    site_not_exported: 'site not exported',
    pre_before_export_start: 'pre weeks before the export starts',
    post_not_yet_observed: 'post weeks not observed yet',
    weeks_missing: 'a week is missing',
    overlapping_edit: 'another edit in the window',
    no_controls: 'no matched control',
    rolled_back: 'rolled back',
    contaminated: 'held out but edited anyway',
    unusable_url: 'unusable URL',
  };

  // A difference-in-differences interval: small weekly numbers need three decimals.
  function effect(v) {
    if (!v || v.verdict === 'INSUFFICIENT_DATA' || v.mean === null || v.mean === undefined) {
      return missing(`n=${v ? v.n : 0}, too few to judge`);
    }
    const sign = (x) => `${Number(x) > 0 ? '+' : ''}${num(x, 3)}`;
    return `${sign(v.mean)} [${sign(v.low)}, ${sign(v.high)}] (n=${v.n})`;
  }

  function count(value) {
    return value === null || value === undefined ? missing('not reported') : String(value);
  }

  function verdictBadge(v) {
    return v ? badge(v.verdict, VERDICT_KIND[v.verdict]) : missing('not computed');
  }

  function exclusions(excluded) {
    const entries = Object.entries(excluded || {});
    if (entries.length === 0) return 'none';
    return entries.map(([reason, count]) => `${EXCLUSIONS[reason] || reason}: ${count}`).join('; ');
  }

  function renderLearning() {
    const l = state.learning;
    if (!l) {
      fill('learning', h('p', { class: 'note' }, `Could not load learning: ${state.learningError || 'no response'}.`));
      fill('did', h('p', { class: 'note' }, `Could not load learning: ${state.learningError || 'no response'}.`));
      fill('calibration', h('p', { class: 'note' }, `Could not load learning: ${state.learningError || 'no response'}.`));
      return;
    }
    const byModel = l.by_model_prompt || [];
    fill('learning',
      l.execution.length === 0 ? muted('No executed change is recorded yet.') : h('table', { class: 'rtable' },
        h('caption', null, 'Execution (did the change land and hold?)'),
        h('thead', null, h('tr', null, ['Intervention', 'Site', 'Changes', 'Validated', 'Rolled back'].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', null, l.execution.map((e) => h('tr', null, rowHead('Intervention', e.mutation_type), td('Site', e.site_id),
          td('Changes', String(e.mutations)), td('Validated', String(e.validated)), td('Rolled back', String(e.rolled_back)))))),
      l.impact.length === 0
        ? muted(`Not measured yet: impact needs complete 7/14/28-day windows (at least ${l.min_n} per group for an interval).`)
        : h('table', { class: 'rtable' },
          h('caption', null, 'Pre/post impact (clicks vs the same-length baseline, no control, 90% interval)'),
          h('thead', null, h('tr', null, ['Group', 'Window', 'Click change', 'CTR change (pp)', 'Verdict'].map((c) => h('th', { scope: 'col' }, c)))),
          h('tbody', null, l.impact.map((i) => h('tr', null,
            rowHead('Group', `${i.dimension}: ${i.group}`), td('Window', `${i.window_days} d`),
            td('Click change', interval(i.click_change)), td('CTR change (pp)', interval(i.ctr_change_pp)),
            td('Verdict', badge(i.click_change.verdict, VERDICT_KIND[i.click_change.verdict])))))),
      byModel.length === 0 ? null : h('table', { class: 'rtable', 'data-table': 'by-model' },
        h('caption', null, "Hermes' changes by model and prompt version (as the ledger records them)"),
        h('thead', null, h('tr', null, ['Model', 'Prompt version', 'Changes', 'Validated', 'Rolled back', 'Click change, 28 d (pre/post)'].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', null, byModel.map((m) => h('tr', null, rowHead('Model', m.model), td('Prompt version', m.prompt_version),
          td('Changes', String(m.mutations)), td('Validated', String(m.validated)), td('Rolled back', String(m.rolled_back)),
          td('Click change, 28 d (pre/post)', interval(m.click_change_28d)))))),
      h('p', { class: 'note' }, `Method: ${l.method}.`));
    renderDid(l.did);
    renderCalibration(l.calibration || [], l.min_n);
  }

  function renderDid(did) {
    if (!did || did.status === 'NOT_COMPUTED') {
      const last = did && did.last_attempt;
      fill('did', muted('Not computed yet: the scheduler computes it once a day (ahcp-learning-refresh runs it now).'),
        last ? h('p', { class: 'note' }, `Last attempt ${fmtTime(last.computed_at)}: ${last.status}${last.error ? ` (${last.error})` : ''}.`) : null);
      return;
    }
    const cov = did.coverage || {};
    const last = did.last_attempt;
    const groups = (did.groups || []).filter((g) => g.dimension in DID_DIMENSIONS);
    const order = Object.keys(DID_DIMENSIONS);
    groups.sort((a, b) => order.indexOf(a.dimension) - order.indexOf(b.dimension));
    const holdouts = did.holdouts || {};
    fill('did',
      h('p', null, badge(did.status, did.status === 'OK' ? 'ok' : 'warn'), ` Computed ${fmtTime(did.computed_at)} · run ${did.run_id}`),
      did.status === 'PARTIAL'
        ? h('p', { class: 'note' }, `An edit log could not be read (${(did.unreadable_edit_sources || []).join(', ') || 'see sources'}): controls could not be verified as unedited, so the calibration was left as it was.`)
        : null,
      last && last.run_id !== did.run_id
        ? h('p', { class: 'note' }, `Latest attempt ${fmtTime(last.computed_at)}: ${last.status}${last.error ? ` (${last.error})` : ''}.`)
        : null,
      dl([
        ['Edit records read', count(cov.edit_records)],
        ['Distinct edits', count(cov.edits)],
        ['Unusable URL', count(cov.unusable_url)],
        ...(cov.engines || []).map((e) => [`Engine ${e.engine}`, `${e.edit_records} records, ${e.edits} edits, ${e.first_day} to ${e.last_day}`]),
        ...(cov.windows || []).map((w) => [`${w.window_weeks}-week window`, `${w.analysable} analysable · excluded: ${exclusions(w.excluded)}`]),
      ]),
      groups.length === 0
        ? muted('No edit could be analysed yet (see the exclusions above).')
        : h('table', { class: 'rtable', 'data-table': 'did' },
          h('caption', null, 'Effect per week vs matched unedited pages (difference-in-differences, 90% interval)'),
          h('thead', null, h('tr', null, ['Group', 'Window', 'Baseline clicks/wk', 'Clicks/wk', 'Impressions/wk', 'CTR (pp)', 'Verdict (clicks)'].map((c) => h('th', { scope: 'col' }, c)))),
          h('tbody', null, groups.map((g) => h('tr', { 'data-dimension': g.dimension },
            rowHead('Group', `${DID_DIMENSIONS[g.dimension]}: ${g.engine && g.dimension !== 'hermes_variant' ? `${g.engine} · ` : ''}${g.group}`),
            td('Window', `${g.window_weeks} wk`),
            td('Baseline clicks/wk', num(g.baseline_clicks_per_week, 3)),
            td('Clicks/wk', effect(g.clicks_per_week)),
            td('Impressions/wk', effect(g.impressions_per_week)),
            td('CTR (pp)', effect(g.ctr_pp)),
            td('Verdict (clicks)', verdictBadge(g.clicks_per_week)))))),
      holdouts.status === 'COMPUTED'
        ? h('table', { class: 'rtable', 'data-table': 'holdouts' },
          h('caption', null, `Held out vs dispatched opportunities (anchor: ${holdouts.anchor})`),
          h('thead', null, h('tr', null, ['Window', 'Held out', 'Dispatched (edited)', 'Contaminated (excluded)', 'Click difference/wk'].map((c) => h('th', { scope: 'col' }, c)))),
          h('tbody', null, (holdouts.windows || []).map((w) => h('tr', null,
            rowHead('Window', `${w.window_weeks} wk`), td('Held out', String(w.holdout)),
            td('Dispatched (edited)', `${w.dispatched} (${w.dispatched_edited})`), td('Contaminated (excluded)', String(w.contaminated)),
            td('Click difference/wk', effect(w.clicks_per_week))))))
        : h('p', { class: 'note', 'data-holdouts': holdouts.status || 'none' }, `Holdouts: ${holdouts.note || 'not reported'}.`),
      h('p', { class: 'note' }, `Method: ${did.method}`));
  }

  function renderCalibration(rows, minN) {
    if (rows.length === 0) {
      fill('calibration', muted('No calibration stored yet: pathway priorities use their priors.'));
      return;
    }
    fill('calibration',
      h('table', { class: 'rtable', 'data-table': 'calibration' },
        h('caption', null, 'Calibration (clicks/week effect; multiplier applied to pathway priorities)'),
        h('thead', null, h('tr', null, ['Scope', 'Window', 'n', 'Effect clicks/wk', 'Baseline clicks/wk', 'Multiplier'].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', null, rows.map((r) => h('tr', null,
          rowHead('Scope', r.dimension === 'engine_kind' ? `${r.engine} · ${r.group_key}` : `code ${r.group_key}`),
          td('Window', `${r.window_weeks} wk`),
          td('n', String(r.n)),
          td('Effect clicks/wk', effect({ n: r.n, verdict: r.verdict, mean: r.effect_mean, low: r.effect_low, high: r.effect_high })),
          td('Baseline clicks/wk', r.baseline_mean === null ? missing('not reported') : num(r.baseline_mean, 3)),
          td('Multiplier', r.multiplier === null ? missing('prior stands') : `×${num(r.multiplier, 3)}`))))),
      h('p', { class: 'note' }, `Computed ${fmtTime(rows[0].computed_at)}. ${rows[0].method}. A multiplier needs at least ${minN} edits; without one the prior priority stands. Opportunity-code rows adjust GROWTH and RECOVERY priorities (never MONETIZATION).`));
  }

  // ---- Shared action forms ---------------------------------------------------------------

  function scopeNote(scope, action) {
    const who = state.session ? state.session.principal : 'this session';
    return h('p', { class: 'note' }, `Read-only: ${who} lacks the ${scope} scope, so it cannot ${action}.`);
  }

  async function runAction(button, work) {
    button.disabled = true;
    announce('Working…');
    try {
      const message = await work();
      // Done: its reason is spent, so the re-render must not carry it into the next form.
      const form = button.closest('form');
      if (form) form.querySelectorAll('input[type="text"]').forEach((input) => { input.value = ''; });
      announce(message);
      await refresh(false);
    } catch (err) {
      announce(`Not done: ${err.message}.`, true);
    } finally {
      button.disabled = false;
    }
  }

  function noteField(labelText, placeholder) {
    formSeq += 1;
    const id = `f${formSeq}`;
    const input = h('input', {
      id, type: 'text', required: true, minlength: 3, maxlength: 500, autocomplete: 'off', placeholder,
    });
    return { input, field: h('div', { class: 'field' }, h('label', { for: id }, labelText), input) };
  }

  function requireNote(input) {
    const value = input.value.trim();
    if (value.length < 3) {
      announce('Write a reason of at least 3 characters first.', true);
      input.focus();
      return null;
    }
    return value;
  }

  // One form with a required reason and one action button.
  function reasonForm(opts) {
    const { input, field } = noteField(opts.label, opts.placeholder || 'Reason (required)');
    const button = h('button', { type: 'submit', class: opts.danger ? 'danger' : '', 'data-write': 'true' }, opts.button);
    const form = h('form', { class: 'action-form', novalidate: true }, field, button);
    form.addEventListener('submit', (ev) => {
      ev.preventDefault();
      const reason = requireNote(input);
      if (reason !== null) runAction(button, () => opts.submit(reason));
    });
    return form;
  }

  function decisionForm(opp) {
    if (!has(CONTROLS_WRITE)) return scopeNote(CONTROLS_WRITE, 'authorize or reject opportunities');
    // A measurement holdout is never authorized (the API answers 409): no Authorize button.
    const canAuthorize = opp.state === 'PRIORITIZED' && !opp.holdout;
    const canReject = REJECTABLE.includes(opp.state);
    const heldOut = opp.holdout
      ? muted('Held out for measurement: it cannot be authorized. Rejecting it is still possible.')
      : null;
    if (!canAuthorize && !canReject) return heldOut || muted(`No decision is possible from ${opp.state}.`);
    const { input, field } = noteField('Decision note', 'Why (required)');
    const decide = (decision, button) => {
      const note = requireNote(input);
      if (note === null) return;
      runAction(button, async () => {
        await api('POST', `/v1/opportunities/${encodeURIComponent(opp.opportunity_id)}/decision`, { decision, note });
        if (decision !== 'AUTHORIZED') return `Rejected: ${opp.title}.`;
        return opp.owner_engine
          ? `Authorized: ${opp.title}. Hermes hands it to ${engineName(opp.owner_engine)} at its next analysis run.`
          : `Authorized: ${opp.title}. Owner unknown: it is handed to no engine yet.`;
      });
    };
    const buttons = [];
    if (canAuthorize) {
      const b = h('button', { type: 'button', 'data-write': 'true' }, 'Authorize');
      b.addEventListener('click', () => decide('AUTHORIZED', b));
      buttons.push(b);
    }
    if (canReject) {
      const b = h('button', { type: 'button', class: 'danger', 'data-write': 'true' }, 'Reject');
      b.addEventListener('click', () => decide('REJECTED', b));
      buttons.push(b);
    }
    const form = h('form', { class: 'action-form', novalidate: true }, heldOut, field, h('div', { class: 'buttons' }, buttons));
    form.addEventListener('submit', (ev) => ev.preventDefault());
    return form;
  }

  // ---- Command Center --------------------------------------------------------------------

  function renderBlockers(s) {
    const order = { CRITICAL: 0, WARNING: 1 };
    const items = [...(s.blockers || [])].sort((a, b) => (order[a.severity] ?? 2) - (order[b.severity] ?? 2));
    fill('blockers', list(items, (b) => [
      badge(b.severity, b.severity === 'CRITICAL' ? 'bad' : 'warn'), ' ', h('strong', null, b.code), h('br'), b.detail,
    ], 'No blockers recorded.'));
  }

  function globalFlag(s) {
    return (s.controls.flags || []).find((f) => f.scope === 'global') || null;
  }

  function renderKillSwitch(s) {
    const flag = globalFlag(s);
    const paused = Boolean(flag && flag.paused);
    const parts = [
      h('p', { id: 'kill-state' }, badge(paused ? 'ON' : 'OFF', paused ? 'bad' : 'ok'), ' ',
        paused ? 'All writes are paused.' : 'Writes are not paused by the kill switch.'),
      flag
        ? muted(`Last set by ${flag.set_by} at ${fmtTime(flag.updated_at)}. Reason: ${flag.reason}`)
        : muted('Never set: no kill switch record exists.'),
      h('p', null, 'Production writes: ', h('strong', null, s.production_writes_enabled ? 'enabled' : 'disabled'),
        ' (ALLOW_PRODUCTION_WRITES).'),
    ];
    if (!has(CONTROLS_WRITE)) {
      parts.push(scopeNote(CONTROLS_WRITE, 'change the kill switch'));
    } else {
      parts.push(reasonForm({
        label: paused ? 'Reason for resuming writes' : 'Reason for pausing all writes',
        button: paused ? 'Turn kill switch off' : 'Turn kill switch on',
        danger: !paused,
        submit: async (reason) => {
          await api('PUT', '/v1/controls/kill-switch', { paused: !paused, reason });
          return paused ? 'Kill switch is off: writes are no longer paused by it.' : 'Kill switch is on: all writes are paused.';
        },
      }));
    }
    fill('kill-switch', parts);
  }

  function limitLine(label, used, limit, unit) {
    const value = h('strong', null, `${used}${unit ? ` ${unit}` : ''}`);
    if (limit === null || limit === undefined) return h('p', null, `${label}: `, value, ' ', missing('(no daily limit set)'));
    const ratio = Number(limit) > 0 ? Number(used) / Number(limit) : null;
    return h('p', null, `${label}: `, value, ` of ${limit}${unit ? ` ${unit}` : ''} limit`,
      ratio === null ? '' : ` (${num(ratio * 100, 1)}%)`);
  }

  function renderSpend(s) {
    const m = s.model_spend;
    fill('spend',
      limitLine('Spend', num(m.usd, 4), m.limit_usd, 'USD'),
      limitLine('Tokens', m.tokens, m.limit_tokens, ''),
      h('p', null, `Model calls: ${m.calls} made, ${m.avoided} avoided, ${m.refused} refused, ${m.failed} failed.`),
      muted('From the inference ledger since 00:00 UTC. Unpriced calls add tokens but no USD.'));
  }

  // ---- Ownership and dispatch (services/dispatch.py) -------------------------------------
  // Hermes never writes for another engine: authorized work is handed to the scope's owner.

  const engineName = (id) => ENGINE_LABEL[id] || id;

  function ownerText(o) {
    if (o.owner_engine) return `Owner: ${engineName(o.owner_engine)}${o.scope ? ` (${o.scope})` : ''}`;
    if (o.scope) return `Owner: unknown for ${o.scope} (the ownership contract names no single owner yet)`;
    return 'Owner: not recorded';
  }

  // The dispatch state in plain words; null when there is nothing to say for this state.
  function dispatchText(o) {
    const name = o.owner_engine ? engineName(o.owner_engine) : null;
    switch (o.dispatch_state) {
      case 'HELD_OUT':
        return 'Held out for measurement: never authorized or handed to an engine, so its outcome can be compared with work that is done.';
      case 'DISPATCHED':
        return `Handed to ${name || 'its owner'}: queue item ${o.dispatch_ref || '(no reference recorded)'}. Hermes changes nothing; it marks this done from ${name || 'the owner'}'s edit log.`;
      case 'NEEDS_OWNER_ACTION':
        return `Waiting on ${name || 'its owner'}: no matching queue item yet. The instruction for ${name || 'the owner'} is in this opportunity's History.`;
      case 'COMPLETED_BY_OWNER':
        return `Done by ${name || 'its owner'}: ${o.completed_ref || 'edit reference not recorded'}.`;
      default:
        break;
    }
    if (o.state === 'AUTHORIZED') {
      return name
        ? `Authorized: Hermes hands this to ${name} at its next analysis run.`
        : 'Authorized, owner unknown: Hermes hands it to no engine until the ownership contract names one.';
    }
    if (['DISCOVERED', 'EVIDENCE_VERIFIED', 'PRIORITIZED'].includes(o.state)) {
      return name
        ? `Authorize hands this to ${name}.`
        : 'Owner unknown: authorizing hands it to no engine until the ownership contract names one.';
    }
    return null;
  }

  function dispatchBadge(o) {
    const known = DISPATCH_BADGE[o.dispatch_state];
    return known ? badge(known[0], known[1]) : null;
  }

  function oppLine(o) {
    const words = dispatchText(o);
    return [
      h('strong', null, o.title), ' ', badge(o.state, o.state === 'PRIORITIZED' ? 'warn' : 'neutral'),
      dispatchBadge(o) ? [' ', dispatchBadge(o)] : null, h('br'),
      h('span', { class: 'muted' }, `${o.site_id} · ${o.pathway} · priority ${num(o.priority, 2)} · `),
      h('span', { class: 'muted wrap' }, o.target), h('br'),
      h('span', { class: 'owner' }, ownerText(o)),
      words ? [h('br'), h('span', { class: 'dispatch wrap' }, words)] : null,
    ];
  }

  function renderApprovals(s) {
    const items = s.approvals || [];
    if (items.length === 0) {
      fill('approvals', muted('No opportunity is waiting for a decision.'));
      return;
    }
    fill('approvals', h('ul', { class: 'plain approvals' }, items.map((o) => h('li', { class: 'approval', 'data-opportunity': o.opportunity_id },
      h('div', null, oppLine(o)),
      (o.reason_codes || []).length ? h('p', { class: 'muted' }, `Reasons: ${o.reason_codes.join(', ')}`) : null,
      decisionForm(o)))));
  }

  function renderMissions(s) {
    fill('missions', list(s.top_missions, oppLine,
      'No open missions: nothing is PRIORITIZED, AUTHORIZED or EXECUTING.'));
  }

  function renderVerified(s) {
    const ok = (s.results || []).filter((r) => r.status === 'OK');
    if (ok.length === 0) {
      fill('verified', muted((s.results || []).length
        ? 'No window has complete measured data yet (see Results & Learning).'
        : 'Not measured yet: no outcome window has been recorded.'));
      return;
    }
    fill('verified', list(ok.slice(0, 5), (r) => [
      h('strong', null, `${r.window_days}-day window`), ' ', h('span', { class: 'wrap' }, r.target_url), h('br'),
      'Clicks ', metric(r.baseline_clicks), ' → ', metric(r.clicks), ' (', pct((r.delta_json || {}).clicks_pct), ')',
    ], ''), ok.length > 5 ? muted(`${ok.length - 5} more in Results & Learning.`) : null);
  }

  function healthItem(item) {
    return [
      badge(item.status, HEALTH_CLASS[item.status]), ' ', h('strong', null, item.integration),
      h('span', { class: 'muted' }, ` (${item.scope})`), h('br'),
      item.detail ? h('span', { class: 'wrap' }, item.detail) : missing('no detail'), h('br'),
      h('span', { class: 'muted' }, `Checked ${fmtTime(item.checked_at)}`,
        item.age_minutes !== null && item.age_minutes !== undefined ? ` (${item.age_minutes} min ago)` : '',
        item.latency_ms !== null && item.latency_ms !== undefined ? ` · ${item.latency_ms} ms` : '',
        item.consecutive_failures ? ` · ${item.consecutive_failures} failures in a row` : '',
        ` · last verified ${item.last_verified_at ? fmtTime(item.last_verified_at) : 'never'}`),
    ];
  }

  function renderHealth(s) {
    fill('health', list(s.integration_health, healthItem, 'No probe yet: integration health is unknown.'));
  }

  // ---- Websites --------------------------------------------------------------------------

  function siteRows(s) {
    const sites = new Map();
    const site = (key) => {
      if (!key) return null;
      if (!sites.has(key)) sites.set(key, { key, flag: null, unresolved: [], health: [], open: 0 });
      return sites.get(key);
    };
    for (const f of s.controls.flags || []) {
      if (f.scope.startsWith('site:')) site(siteKey(f.scope.slice(5))).flag = f;
    }
    for (const w of s.attention || []) site(siteKey(w.site_id))?.unresolved.push(w);
    for (const w of state.writes || []) site(siteKey(w.site_id));
    for (const item of s.integration_health || []) {
      if (item.scope && item.scope !== 'global') site(siteKey(item.scope))?.health.push(item);
    }
    for (const o of s.opportunities || []) {
      const row = site(siteKey(o.site_id));
      if (row) row.open += 1;
    }
    return [...sites.values()].sort((a, b) => a.key.localeCompare(b.key));
  }

  function renderSites(s) {
    const rows = siteRows(s);
    if (rows.length === 0) {
      fill('sites', muted('No site appears in any record yet.'));
      return;
    }
    const canWrite = has(CONTROLS_WRITE);
    const table = h('table', { class: 'rtable' },
      h('caption', { class: 'sr-only' }, 'Sites'),
      h('thead', null, h('tr', null, ['Site', 'Writes', 'Unresolved writes', 'Integration health',
        'Open opportunities', 'Action'].map((t) => h('th', { scope: 'col' }, t)))),
      h('tbody', null, rows.map((r) => {
        const paused = Boolean(r.flag && r.flag.paused);
        return h('tr', { 'data-site': r.key },
          rowHead('Site', r.key),
          td('Writes',
            badge(paused ? 'PAUSED' : 'NOT PAUSED', paused ? 'bad' : 'ok'), h('br'),
            r.flag ? h('span', { class: 'muted' }, `${r.flag.reason} (${r.flag.set_by}, ${fmtTime(r.flag.updated_at)})`)
              : missing('No site flag recorded')),
          td('Unresolved writes', r.unresolved.length
            ? [h('strong', null, String(r.unresolved.length)), ' ',
              h('span', { class: 'muted' }, r.unresolved.map((w) => `${w.mutation_id} (${w.state})`).join(', '))]
            : 'None'),
          td('Integration health', r.health.length
            ? r.health.map((x) => h('div', null, badge(x.status, HEALTH_CLASS[x.status]), ' ', x.integration))
            : missing('No probe yet')),
          td('Open opportunities', String(r.open)),
          td('Action', canWrite ? reasonForm({
            label: paused ? `Reason to resume ${r.key}` : `Reason to pause ${r.key}`,
            button: paused ? 'Unpause site' : 'Pause site',
            danger: !paused,
            submit: async (reason) => {
              await api('PUT', `/v1/controls/sites/${encodeURIComponent(r.key)}`, { paused: !paused, reason });
              return paused ? `${r.key} is no longer paused.` : `${r.key} is paused: no writes to it.`;
            },
          }) : scopeNote(CONTROLS_WRITE, 'pause or unpause sites')));
      })));
    fill('sites', table,
      muted('Open opportunities counts states DISCOVERED to EXECUTING. Sites paused only through WORDPRESS_PAUSED_SITES are not reported by the API.'),
      (s.opportunities || []).length >= SUMMARY_OPEN_LIMIT
        ? muted(`The summary loads at most ${SUMMARY_OPEN_LIMIT} open opportunities, so counts may be low.`)
        : null);
  }

  // ---- Intelligence & Opportunities ------------------------------------------------------

  function scoreCell(label, value) {
    return h('td', { 'data-label': label, class: 'num' },
      h('div', { class: 'cell' }, value === null || value === undefined ? missing('not recorded') : num(value, 2)));
  }

  function renderOpportunities() {
    if (!state.session) return;
    if (state.opportunities === null) {
      fill('opportunities', h('p', { class: 'note' }, `Could not load opportunities: ${state.opportunitiesError || 'unknown error'}.`));
      return;
    }
    const wanted = $('opp-state').value;
    const pathway = $('opp-pathway').value;
    const items = state.opportunities.filter((o) =>
      (wanted === 'OPEN' ? OPEN_STATES.includes(o.state) : !wanted || o.state === wanted)
      && (!pathway || o.pathway === pathway));
    if (items.length === 0) {
      fill('opportunities', muted(state.opportunities.length
        ? 'No opportunity matches these filters.'
        : 'No opportunity has been detected yet.'));
      return;
    }
    const table = h('table', { class: 'rtable opps' },
      h('caption', { class: 'sr-only' }, 'Opportunities'),
      h('thead', null, h('tr', null, ['Priority', 'Opportunity', 'Pathway', 'State', 'Impact', 'Uncertainty',
        'Risk', 'Reversibility', 'Signal in', 'Cost', 'Detail'].map((t) => h('th', { scope: 'col' }, t)))),
      h('tbody', null, items.map((o) => {
        const button = h('button', { type: 'button', class: 'secondary' }, 'Details');
        button.addEventListener('click', () => openDetail(o.opportunity_id, true));
        return h('tr', { 'data-opportunity': o.opportunity_id },
          scoreCell('Priority', o.priority),
          rowHead('Opportunity', h('strong', null, o.title), h('br'),
            h('span', { class: 'muted' }, `${o.site_id} · ${o.code}`), h('br'), h('span', { class: 'muted wrap' }, o.target),
            h('br'), h('span', { class: 'owner' }, ownerText(o))),
          td('Pathway', o.pathway),
          td('State', badge(o.state, o.state === 'PRIORITIZED' ? 'warn' : 'neutral'),
            dispatchBadge(o) ? [' ', dispatchBadge(o)] : null),
          scoreCell('Impact', o.impact), scoreCell('Uncertainty', o.uncertainty), scoreCell('Risk', o.risk),
          scoreCell('Reversibility', o.reversibility),
          h('td', { 'data-label': 'Signal in', class: 'num' }, h('div', { class: 'cell' }, `${o.time_to_signal_days} days`)),
          scoreCell('Cost', o.cost),
          td('Detail', button));
      })));
    const capped = state.opportunities.length >= OPPORTUNITY_LIMIT ? ` (the first ${OPPORTUNITY_LIMIT} by priority)` : '';
    fill('opportunities', h('p', { class: 'muted' }, `${items.length} of ${state.opportunities.length} opportunities${capped}.`), table);
  }

  async function openDetail(id, moveFocus) {
    const panel = $('opp-detail');
    state.detailId = id;
    let o;
    try {
      o = await api('GET', `/v1/opportunities/${encodeURIComponent(id)}`);
    } catch (err) {
      fill('opp-detail', h('h3', { id: 'opp-detail-title' }, 'Opportunity'), h('p', { class: 'note' }, `Could not load it: ${err.message}.`));
      panel.hidden = false;
      return;
    }
    const close = h('button', { type: 'button', class: 'secondary' }, 'Close details');
    close.addEventListener('click', () => {
      state.detailId = null;
      panel.hidden = true;
      const row = document.querySelector(`tr[data-opportunity="${CSS.escape(id)}"] button`);
      if (row) row.focus();
    });
    const observed = Object.entries(o.observed || {});
    fill('opp-detail',
      h('h3', { id: 'opp-detail-title' }, o.title),
      dl([
        ['Opportunity id', h('code', null, o.opportunity_id)],
        ['Site', o.site_id],
        ['Target', h('span', { class: 'wrap' }, o.target)],
        ['Pathway / code', `${o.pathway} / ${o.code}`],
        ['State', badge(o.state, 'neutral')],
        ['Owner', ownerText(o).replace(/^Owner: /, '')],
        ['Dispatch', dispatchText(o) || `Not handed to any engine (${o.dispatch_state || 'not recorded'}).`],
        ['Handed over / done', `${fmtTime(o.dispatched_at)} / ${fmtTime(o.completed_at)}`],
        ['Scores', `impact ${num(o.impact, 2)}, uncertainty ${num(o.uncertainty, 2)}, risk ${num(o.risk, 2)}, reversibility ${num(o.reversibility, 2)}, cost ${num(o.cost, 2)}, priority ${num(o.priority, 3)}`],
        ['Time to signal', `${o.time_to_signal_days} days`],
        ['First seen / last seen', `${fmtTime(o.first_seen_at)} / ${fmtTime(o.last_seen_at)}`],
        ['Decision', o.decided_by ? `${o.decided_by}: ${o.decision_note || 'no note'}` : missing('No decision recorded')],
      ]),
      h('h4', null, 'Reason codes'),
      list(o.reason_codes, (c) => h('code', null, c), 'None recorded.'),
      h('h4', null, 'Evidence ids'),
      list(o.evidence_ids, (c) => h('code', null, c), 'None recorded.'),
      h('h4', null, 'Observed values'),
      observed.length ? dl(observed.map(([k, v]) => [k, plainValue(v)])) : muted('None recorded.'),
      h('h4', null, 'Acceptance criteria'),
      list(o.acceptance_criteria, (c) => plainValue(c), 'None recorded.'),
      h('h4', null, 'History'),
      o.history && o.history.length
        ? h('ol', { class: 'history' }, o.history.map((e) => h('li', null,
          e.from_state && e.from_state === e.to_state
            ? `${e.to_state}, state unchanged, noted by ${e.actor} at ${fmtTime(e.at)}`
            : `${e.from_state || '(new)'} → ${e.to_state} by ${e.actor} at ${fmtTime(e.at)}`,
          e.note ? [h('br'), h('span', { class: 'muted' }, e.note)] : null)))
        : muted('No transitions recorded.'),
      h('h4', null, 'Decision'),
      decisionForm(o),
      h('div', { class: 'buttons' }, close));
    panel.hidden = false;
    if (moveFocus) panel.focus();
  }

  // ---- Execution & Decisions -------------------------------------------------------------

  function renderExecution(s) {
    const flags = s.controls.flags || [];
    fill('flags',
      h('p', null, 'Production writes: ', h('strong', null, s.production_writes_enabled ? 'enabled' : 'disabled'),
        ' (ALLOW_PRODUCTION_WRITES).'),
      globalFlag(s) ? null : muted('Global kill switch: never set (not paused).'),
      list(flags, (f) => [
        badge(f.paused ? 'PAUSED' : 'NOT PAUSED', f.paused ? 'bad' : 'ok'), ' ', h('strong', null, f.scope), h('br'),
        h('span', { class: 'muted' }, `${f.reason} (${f.set_by}, ${fmtTime(f.updated_at)})`),
      ], 'No control flag has been set.'),
      (() => {
        const counts = Object.entries(s.controls.write_intents_by_state || {});
        return counts.length
          ? h('p', null, 'Write intents by state: ', counts.map(([k, v]) => `${k} ${v}`).join(', '), '.')
          : muted('No write intent has been recorded.');
      })());
    fill('authorizations', list(s.controls.active_authorizations, (a) => [
      h('strong', null, `#${a.id} ${a.site_key}`), a.url_prefix ? ` ${a.url_prefix}` : ' (whole site)', h('br'),
      `${(a.mutation_types || []).join(', ')}: ${a.used_mutations} of ${a.max_mutations} used; expires ${fmtTime(a.expires_at)}`,
      h('br'), h('span', { class: 'muted' }, `${a.created_by}: ${a.reason}`),
    ], 'No active production authorization.'));
    renderWrites(s);
  }

  // A SHA-256 shown by its first 12 hex characters; the full value is in the title.
  function hash(value) {
    if (!value) return missing('not recorded');
    return h('code', { class: 'hash', title: value }, value.length > 12 ? `${value.slice(0, 12)}…` : value);
  }

  function hashPair(before, after) {
    return [h('span', { class: 'muted' }, 'SHA-256 before '), hash(before), h('br'),
      h('span', { class: 'muted' }, 'intended '), hash(after)];
  }

  function changeLock(w) {
    if (w.change_lock_seq === null || w.change_lock_seq === undefined) return missing('none recorded');
    return [`${w.change_lock_site || 'site'} #${w.change_lock_seq}`, h('br'),
      w.change_lock_released_at ? `released ${fmtTime(w.change_lock_released_at)}` : h('strong', null, 'held (not released)')];
  }

  function resolveForm(w) {
    formSeq += 1;
    const selectId = `f${formSeq}`;
    const select = h('select', { id: selectId }, RESOLUTIONS.map((r) => h('option', { value: r }, r)));
    const { input, field } = noteField('What you checked in WordPress', 'Note (required)');
    const button = h('button', { type: 'submit', 'data-write': 'true' }, 'Resolve');
    const form = h('form', { class: 'action-form', novalidate: true },
      h('div', { class: 'field' }, h('label', { for: selectId }, 'Resolution'), select), field, button);
    form.addEventListener('submit', (ev) => {
      ev.preventDefault();
      const note = requireNote(input);
      if (note === null) return;
      runAction(button, async () => {
        const result = await api('POST', `/v1/writes/${encodeURIComponent(w.mutation_id)}/resolve`,
          { resolution: select.value, note });
        return `${result.mutation_id}: ${result.previous_state} → ${result.state}.`;
      });
    });
    return form;
  }

  function renderWrites(s) {
    if (!has(CONTROLS_READ)) {
      fill('writes', h('p', { class: 'note' },
        `Write intents need the ${CONTROLS_READ} scope; ${state.session.principal} does not have it.`),
      (s.attention || []).length ? muted(`${s.attention.length} unresolved write(s) are listed as blockers in the Command Center.`) : null);
      return;
    }
    if (state.writes === null) {
      fill('writes', h('p', { class: 'note' }, `Could not load write intents: ${state.writesError || 'unknown error'}.`));
      return;
    }
    if (state.writes.length === 0) {
      fill('writes', muted('No write intent has been recorded.'));
      return;
    }
    const unresolved = new Set(s.controls.unresolved_states || []);
    const canWrite = has(CONTROLS_WRITE);
    const table = h('table', { class: 'rtable writes' },
      h('caption', { class: 'sr-only' }, 'Write intents'),
      h('thead', null, h('tr', null, ['Mutation', 'State', 'Target and type', 'Hashes and change lock', 'Detail',
        'Resolve'].map((t) => h('th', { scope: 'col' }, t)))),
      h('tbody', null, state.writes.map((w) => h('tr', { 'data-mutation': w.mutation_id },
        rowHead('Mutation', h('code', null, w.mutation_id), h('br'),
          h('span', { class: 'muted' }, `${w.mode} · ${w.workflow_id}`), h('br'),
          h('span', { class: 'muted' }, 'updated '), timeEl(w.updated_at),
          h('span', { class: 'muted' }, ` · ${w.attempts} attempt(s)`)),
        td('State', badge(w.state, unresolved.has(w.state) ? 'bad' : 'neutral')),
        td('Target and type', h('strong', null, String(w.field || '').toUpperCase()), ` on ${w.site_id}`, h('br'),
          h('span', { class: 'muted wrap' }, w.canonical_url),
          w.post_id !== null && w.post_id !== undefined ? h('span', { class: 'muted' }, ` (post ${w.post_id})`) : null),
        td('Hashes and change lock', hashPair(w.before_sha256, w.intended_sha256), h('br'),
          h('span', { class: 'muted' }, 'change lock '), changeLock(w)),
        td('Detail', w.detail ? h('span', { class: 'wrap' }, w.detail) : missing('none')),
        td('Resolve', unresolved.has(w.state)
          ? (canWrite ? resolveForm(w) : scopeNote(CONTROLS_WRITE, 'resolve writes'))
          : h('span', { class: 'muted' }, 'Settled'))))));
    fill('writes', table);
  }

  // ---- Results & Learning ----------------------------------------------------------------

  function windowBlock(days, row) {
    const heading = h('h5', null, `${days} days`);
    if (!row) return h('div', { class: 'window', 'data-window': days }, heading, missing('Not measured yet.'));
    const explain = WINDOW_STATUS[row.status] || 'Status recorded without metrics.';
    const head = [heading, h('p', null, badge(row.status, row.status === 'OK' ? 'ok' : 'warn')),
      h('p', { class: 'muted' }, `${row.period_start || '?'} to ${row.period_end || '?'} · measured ${fmtTime(row.measured_at)}`),
      h('p', { class: 'muted' }, explain)];
    if (row.status !== 'OK') return h('div', { class: 'window', 'data-window': days }, head);
    const delta = row.delta_json || {};
    const line = (label, kind, base, observed, change) => h('tr', null, h('th', { scope: 'row' }, label),
      h('td', null, metric(base, kind)), h('td', null, metric(observed, kind)), h('td', null, change));
    return h('div', { class: 'window', 'data-window': days }, head,
      h('table', { class: 'metrics' },
        h('caption', { class: 'sr-only' }, `${days}-day window`),
        h('thead', null, h('tr', null, ['Metric', 'Baseline', 'Observed', 'Change'].map((t) => h('th', { scope: 'col' }, t)))),
        h('tbody', null,
          line('Clicks', 'count', row.baseline_clicks, row.clicks, pct(delta.clicks_pct)),
          line('Impressions', 'count', row.baseline_impressions, row.impressions, pct(delta.impressions_pct)),
          line('CTR', 'ctr', row.baseline_ctr, row.ctr, pct(delta.ctr_pct)),
          line('Position', 'position', row.baseline_position, row.position,
            delta.position_change === null || delta.position_change === undefined
              ? missing('not computed') : `${delta.position_change > 0 ? '+' : ''}${num(delta.position_change, 2)} (lower is better)`))),
      row.baseline_status && row.baseline_status !== 'OK' ? muted(`Baseline status: ${row.baseline_status}.`) : null);
  }

  function renderResults(s) {
    const groups = new Map();
    for (const r of s.results || []) {
      if (!groups.has(r.mutation_id)) groups.set(r.mutation_id, { first: r, windows: {} });
      groups.get(r.mutation_id).windows[r.window_days] = r;
    }
    fill('windows', groups.size === 0
      ? muted('Not measured yet: no executed change has a recorded window.')
      : [...groups.values()].map(({ first, windows }) => h('article', { class: 'outcome', 'data-mutation': first.mutation_id },
        h('h4', null, h('span', { class: 'wrap' }, first.target_url)),
        h('p', { class: 'muted' }, `${first.site_id} · ${first.mutation_type} · ${first.mutation_id}`,
          first.rolled_back ? ' · rolled back' : ''),
        h('div', { class: 'windows' }, WINDOWS.map((d) => windowBlock(d, windows[d]))))),
      (s.results || []).length >= RESULTS_LIMIT
        ? muted(`Only the latest ${RESULTS_LIMIT} recorded windows are loaded; an older window may read "not measured yet".`)
        : null);
    const m = s.model_spend;
    fill('inference', dl([
      ['Calls made', String(m.calls)],
      ['Calls avoided (cache, shared result, routed without a model)', String(m.avoided)],
      ['Calls refused (budget, cap or circuit breaker)', String(m.refused)],
      ['Calls failed', String(m.failed)],
      ['Tokens charged', String(m.tokens)],
      ['Input tokens served from the provider cache', m.cached_input_share === null || m.cached_input_share === undefined
        ? 'not reported by any provider today'
        : `${num(m.cached_input_share * 100, 1)}% (${m.cached_input_tokens} tokens, ${m.cache_reported_calls} calls reporting)`],
    ]), muted('Counted from the inference ledger since 00:00 UTC.'));
    fill('runs', list(s.recent_runs, (run) => {
      const out = h('div', { class: 'run-record' });
      const button = h('button', { type: 'button', class: 'secondary' }, 'Show run record');
      button.addEventListener('click', async () => {
        button.disabled = true;
        try {
          const r = await api('GET', `/v1/runs/${encodeURIComponent(run.run_id)}`);
          out.replaceChildren(dl([
            ['Status', r.status], ['Mode', r.mode], ['Created', timeEl(r.created_at)], ['Completed', timeEl(r.completed_at)],
          ]));
        } catch (err) {
          out.replaceChildren(h('p', { class: 'note' }, `Could not load the run: ${err.message}.`));
        } finally {
          button.disabled = false;
        }
      });
      return [h('strong', null, run.objective), h('br'), h('code', null, run.run_id),
        (run.intervention_titles || []).length
          ? h('ul', null, run.intervention_titles.map((t) => h('li', null, t)))
          : muted('No interventions recorded.'),
        button, out];
    }, 'No completed run is recorded yet.'));
  }

  document.addEventListener('DOMContentLoaded', boot);
})();
