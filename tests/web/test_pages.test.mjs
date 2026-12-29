// Tester av det sidene viser: beløp og valuta, siste handel og dagens beslutninger.
//
// Kjøres med: `node --test tests/web/*.test.mjs`
//
// app.js og skriptet i widget.html kjøres som de er, mot en liten etterligning
// av nettleseren. Den finner bare det som står i HTML-en.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

process.env.TZ = 'Europe/Oslo';

const web = (path) => readFileSync(new URL(`../../web/${path}`, import.meta.url), 'utf8');

function open(html, script) {
  const elements = {};
  const element = () => {
    const children = {};
    return {
      textContent: '', innerHTML: '', className: '', dataset: {}, style: {},
      classList: { add() {}, remove() {}, toggle() {} },
      addEventListener() {},
      setAttribute() {},
      showModal() {},
      querySelector: (key) => (children[key] ??= element()),
      querySelectorAll: () => [],
    };
  };
  const inPage = (attribute) => html.split(attribute).length - 1;
  const find = (key, attribute) => (inPage(attribute) ? (elements[key] ??= element()) : null);
  const timers = [];
  const fetched = [];
  const page = vm.createContext({
    console: { info() {}, warn() {}, error() {} },
    document: {
      addEventListener() {},
      getElementById: (id) => find(id, `id="${id}"`),
      querySelector: (key) => find(key, key.startsWith('[') ? key.slice(1, -1) : ''),
      querySelectorAll: (key) => (
        key === '[data-account-ccy]'
          ? Array.from({ length: inPage('data-account-ccy') }, (_, i) => (elements[key + i] ??= element()))
          : []
      ),
    },
    fetch: (url) => { fetched.push(url); return new Promise(() => {}); },
    performance,
    setInterval() {},
    setTimeout: (run, ms) => timers.push({ run, ms }),
    EventSource: class {
      static CLOSED = 2;
      constructor() { page.live = this; }
      addEventListener() {}
    },
  });
  page.window = page;
  vm.runInContext(script, page);
  return { page, elements, timers, fetched };
}

const openMain = () => open(
  web('index.html'),
  web('assets/filter.js') + web('assets/setup_levels.js') + web('assets/app.js'),
);
const openWidget = () => {
  const html = web('widget.html');
  return open(html, html.match(/<script>([\s\S]*)<\/script>/)[1]);
};

// ─── Hovedsiden ───────────────────────────────────────────────

test('totalen står i kontoens valuta, og siden sier hva som er utelatt', () => {
  const { page, elements } = openMain();
  page.renderKpi({
    total: 582, open: 5, wins: 167, losses: 409, win_rate: 0.289,
    total_pnl_usd: -49129.3, currency: 'NOK', pnl_left_out: 183,
  });
  // Kortet «Total PnL» og kolonnen «PnL».
  assert.equal(web('index.html').match(/PnL \(<span data-account-ccy>/g).length, 2);
  assert.equal(elements['[data-account-ccy]0'].textContent, 'NOK');
  assert.equal(elements['[data-account-ccy]1'].textContent, 'NOK');
  assert.equal(elements['[data-kpi="total_pnl_usd"]'].textContent, '-49129.30');
  assert.equal(elements['kpi-pnl-note'].textContent, 'uten 183 handler med anslag i USD');
});

test('et gammelt anslag i USD er merket i lista', () => {
  const { page } = openMain();
  assert.match(page.fmtPnl({ pnl_usd: 44, pnl_ccy: 'USD' }), />\+44\.00 USD</);
  assert.match(page.fmtPnl({ pnl_usd: -335.88, pnl_ccy: 'NOK', pnl_real: true }), />-335\.88 ✓</);
});

test('handelsvinduet sier hvilken valuta resultatet står i', () => {
  const { page } = openMain();
  const shown = (pnl) => {
    page.openTradeModal({ signal: {}, closed_at: '2026-12-29 08:40 timezone.utc', pnl });
    return page.document.getElementById('modal').querySelector('.modal-content').innerHTML;
  };
  assert.match(shown({ pnl_usd: -2084.66, pnl_ccy: 'NOK' }), /<th>NOK<\/th><td><span class="neg">-2084\.66</);
  assert.match(shown({ pnl_usd: 44, pnl_ccy: 'USD' }), /<th>USD<\/th><td><span class="pos">\+44\.00</);
});

test('siste handel vises med beløp, valuta og klokka her hjemme', () => {
  const { page, elements } = openMain();
  page.renderBotStatus({
    service: { name: 'bedrock-bot.service', state: 'active', sub_state: 'running' },
    daily_loss: { date: '2026-12-29', daily_loss: 512.4, currency: 'NOK' },
    last_trade: {
      instrument: 'SILVER', direction: 'SELL', horizon: 'SWING', result: 'loss',
      pnl_usd: -2084.66, currency: 'NOK', closed_at: '2026-12-29T08:40:00+00:00',
    },
  });
  const panel = elements['kartrom-bot-status'].innerHTML;
  assert.match(panel, /<strong>SILVER<\/strong> SELL SWING\s+→ loss \(-2084\.66 NOK\)/);
  assert.match(panel, /lukket 29\.12\.2026, 09:40/);
  assert.match(panel, />512\.40 NOK</);
});

test('en side som ikke får direkte oppdateringer, henter setupene selv og prøver igjen', () => {
  const { page, timers, fetched } = openMain();
  page.document.querySelector('.tab.active').dataset.tab = 'agri';
  fetched.length = 0;
  page.live.readyState = page.EventSource.CLOSED;
  page.live.onerror();
  assert.ok(fetched.some((url) => url.startsWith('/api/ui/setups/agri')), String(fetched));
  assert.deepEqual(timers.map((t) => t.ms), [60_000]);

  const refused = page.live;
  timers[0].run();
  assert.notEqual(page.live, refused);
});

// ─── Widgeten ─────────────────────────────────────────────────

test('widgeten sier hva som er utelatt, og 0 er verken grønt eller rødt', () => {
  const { page, elements } = openWidget();
  page.render({
    pnl: {
      currency: 'NOK', pnl_today_usd: 0, pnl_today_left_out: 1, closes_today: 1,
      wins_today: 0, losses_today: 1, pnl_total_usd: -49129.3, pnl_total_left_out: 184,
    },
  });
  assert.equal(elements['pnl-today'].textContent, '0.00 NOK');
  assert.equal(elements['pnl-today'].className.trim(), 'value');
  assert.equal(
    elements['pnl-sub'].textContent,
    '1 trades i dag (0W/1L) (uten 1 i USD) · total -49129.30 NOK (uten 184 i USD)',
  );
});

const setup = (fields) => ({
  instrument: 'US100', direction: 'sell', horizon: 'SWING',
  alerts: 3, confirmed: 3, blocked: 2, opened: 0, last_block_reason: 'FILL-GUARD', ...fields,
});

test('widgeten viser hva som ble åpnet, og hvorfor boten sa nei', () => {
  const { page, elements } = openWidget();
  const shown = (row) => {
    page.renderDecisions({ totals: {}, per_setup: [setup(row)] });
    const pills = elements['dec-list'].innerHTML.matchAll(/reason-pill[^>]*>([^<]*)</g);
    return Array.from(pills, (m) => m[1]);
  };
  assert.deepEqual(shown({ opened: 0, last_block_reason: 'FILL-GUARD' }), ['FILL-GUARD']);
  assert.deepEqual(shown({ opened: 1, last_block_reason: null }), ['ÅPNET']);
  assert.deepEqual(shown({ opened: 1, last_block_reason: 'cooldown' }), ['ÅPNET', 'COOLDOWN']);
  assert.deepEqual(shown({ opened: 0, last_block_reason: null }), ['—']);
});

test('widgeten sier fra når tapsgrensen har stoppet boten', () => {
  const { page, elements } = openWidget();
  page.renderDecisions({ totals: {}, per_setup: [], loss_limit_hit: '03:30' });
  assert.match(elements['dec-stopped'].textContent, /^Stoppet kl\. 03:30/);
  page.renderDecisions({ totals: {}, per_setup: [], loss_limit_hit: null });
  assert.equal(elements['dec-stopped'].textContent, '');
});
