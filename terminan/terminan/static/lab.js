// Terminan research lab ("mathematical fantasizing") for regions selected in
// the 3D view (Shift + drag in static/geometry3d.js).
//
// A region is math.geometry.region.v1 JSON. Regions live in a tray (browser
// localStorage) and can be saved to Grid. Every computation runs in Math via
// Terminan's /api/lab/* routes: transfer to another method / symbol /
// timeframe, union and intersection by time, overlay (time or shape; affine or
// similarity), similarity search in history, local enumeration of hypotheses,
// the optional Claude loop and out-of-sample hypothesis tests.
// Everything is RESEARCH: nothing here feeds trading, paper, readiness or
// acceptance.
//
// API (for any page):  window.TradeLab.open(container, {symbol}) -> instance
//                      window.TradeLab.addRegion(region), .regions(), .setSymbol(s)
// Regions also arrive through the window event 'trade-lab:region'.
(function () {
  'use strict';
  const STORE_KEY = 'tradeLab.regions.v1';
  const MAX_TRAY = 24;
  const TFS = ['1m', '5m', '15m', '1h'];
  const TRANSFER = [['stats', 'Статистика'], ['ssa', 'SSA (ранг Ганкеля)'], ['embedding', 'Вложение Такенса'],
    ['algebraic', 'Алгебраическая кривая'], ['shapes', 'Фигуры на цене'], ['topology', 'Топология (Rips)']];
  const COMPOSITION = ['momentum', 'volatility', 'lag1', 'cycle', 'turn', 'tortuosity', 'quadratic_surface_z',
    'surface_cycle', 'trend_shape', 'curvature_cycle', 'volatility_lag'];
  const STATUS_RU = {OOS_RESEARCH_CANDIDATE: 'кандидат OOS (исследование)', NO_PREDICTIVE_EVIDENCE: 'нет свидетельств',
    INSUFFICIENT_DATA: 'мало данных', OK: 'готово', EMPTY: 'пусто'};

  const state = {regions: load(), hypotheses: [], lastResults: [], prompt: '', instances: []};

  function load() {
    try {
      const v = JSON.parse(localStorage.getItem(STORE_KEY) || '[]');
      return Array.isArray(v) ? v.filter(r => r && r.schema === 'math.geometry.region.v1').slice(-MAX_TRAY) : [];
    } catch { return []; }
  }
  function persist() {
    try { localStorage.setItem(STORE_KEY, JSON.stringify(state.regions.slice(-MAX_TRAY))); } catch { /* quota */ }
  }
  function addRegion(region) {
    if (!region || region.schema !== 'math.geometry.region.v1') return;
    region = {...region, _selected: true};
    state.regions = state.regions.filter(r => r.id !== region.id).concat([region]).slice(-MAX_TRAY);
    persist();
    state.instances.forEach(i => i.renderTray());
  }
  window.addEventListener('trade-lab:region', e => addRegion(e.detail));

  const h = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === 'class') n.className = v;
      else if (k.startsWith('on')) n[k] = v;
      else if (v !== false && v != null) n.setAttribute(k, v === true ? '' : v);
    }
    for (const k of kids.flat()) if (k != null) n.append(k.nodeType ? k : String(k));
    return n;
  };
  const fmt = (v, d = 2) => v == null || !Number.isFinite(Number(v)) ? '—' : Number(v).toFixed(d);
  const hm = ms => ms == null ? '—' : new Date(ms).toISOString().slice(5, 16).replace('T', ' ');
  const clean = r => { const {_selected, ...rest} = r; return rest; };

  // Fixed refusal codes shown as text (audit T-1, T-2).
  const REASONS = {
    OPERATOR_TOKEN_NOT_CONFIGURED: 'Операторский токен Grid не настроен (TERMINAN_GRID_OPERATOR_TOKEN): сохранение недоступно',
    PRIOR_TESTS_UNAVAILABLE: 'Grid не сообщил число прежних проверок (/research-lab/stats): проверка отклонена, ' +
      'чтобы не занизить поправку на множественность. Можно явно задать prior_tests_override',
  };
  const reason = code => REASONS[code] || code;
  async function post(action, body, timeoutMs = 95000) {
    const limit = AbortSignal.timeout(timeoutMs);
    let r, v;
    try {
      r = await fetch('/api/lab/' + action, {method: 'POST', signal: limit, cache: 'no-store',
        headers: {'Content-Type': 'application/json', 'X-Terminan-Lab': '1'}, body: JSON.stringify(body)});
      v = await r.json();
    } catch (e) {
      if (limit.aborted) throw Error('нет ответа за ' + timeoutMs / 1000 + ' с');
      throw e;
    }
    if (!r.ok) throw Error(v && v.error ? reason(v.error) : 'HTTP ' + r.status);
    return v;
  }
  async function get(path) {
    const r = await fetch(path, {cache: 'no-store', signal: AbortSignal.timeout(20000)});
    const v = await r.json();
    if (!r.ok) throw Error(v && v.error ? v.error : 'HTTP ' + r.status);
    return v;
  }

  const CSS = `.trade-lab{border:1px solid #3a2f55;border-radius:12px;padding:10px 12px;margin:10px 0;background:linear-gradient(145deg,#171a30,#10182a)}
.trade-lab h3{margin:0 0 4px;font-size:13px;letter-spacing:.06em;color:#d9c2ff}.trade-lab .muted{color:#8a9fb2;font-size:11px}
.trade-lab .row{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:6px 0}.trade-lab button{font-size:12px;padding:3px 8px}
.trade-lab select,.trade-lab input,.trade-lab textarea{font-size:12px}.lab-tray{list-style:none;margin:4px 0;padding:0;max-height:180px;overflow:auto}
.lab-tray li{display:flex;gap:6px;align-items:center;font:11px Consolas,monospace;padding:2px 0;border-bottom:1px solid #22304a}
.lab-tray li span{flex:1}.lab-out{white-space:pre-wrap;font:11px/1.5 Consolas,monospace;max-height:340px;overflow:auto;background:#0a0f1a;border-radius:8px;padding:8px;margin:6px 0}
.lab-hyp li{font:11px Consolas,monospace}.lab-good{color:#55d9c0}.lab-bad{color:#ff8797}.lab-warn{color:#f2a84b}`;

  class Lab {
    constructor(container, opts = {}) {
      this.root = container;
      this.symbol = opts.symbol || 'BTCUSDT';
      if (!document.getElementById('trade-lab-css')) document.head.append(h('style', {id: 'trade-lab-css'}, CSS));
      this.build();
      state.instances.push(this);
      this.renderTray();
    }

    build() {
      this.tray = h('ul', {class: 'lab-tray', 'aria-label': 'Лоток регионов'});
      this.out = h('div', {class: 'lab-out', 'aria-live': 'polite'}, 'Выделите участок в 3D (Shift + перетаскивание) и отправьте его в лоток.');
      this.method = h('select', {'aria-label': 'Метод переноса'},
        TRANSFER.map(([v, t]) => h('option', {value: v}, t)),
        h('optgroup', {label: 'Композиция (каталог Math)'}, COMPOSITION.map(k => h('option', {value: 'composition:' + k}, k))));
      this.tf = h('select', {'aria-label': 'Таймфрейм'}, TFS.map(t => h('option', {value: t}, t)));
      this.otherSymbol = h('input', {size: 10, placeholder: 'символ (тот же)', 'aria-label': 'Другой символ'});
      this.horizon = h('input', {type: 'number', min: 1, max: 64, value: 4, style: 'width:4em', 'aria-label': 'Горизонт, баров'});
      this.question = h('textarea', {rows: 2, style: 'width:100%', placeholder: 'Вопрос к Claude (необязательно)'});
      this.reply = h('textarea', {rows: 3, style: 'width:100%', placeholder: 'Вставьте JSON-ответ Claude для проверки'});
      this.hyps = h('ul', {class: 'lab-hyp'});
      this.saved = h('div', {class: 'muted'});
      const b = (label, fn, title) => h('button', {type: 'button', title: title || label, onclick: () => this.run(label, fn)}, label);
      this.root.replaceChildren(h('section', {class: 'trade-lab', 'data-lab': '1'},
        h('h3', {}, 'ЛАБОРАТОРИЯ · МАТЕМАТИЧЕСКОЕ ФАНТАЗИРОВАНИЕ'),
        h('p', {class: 'muted'}, 'Только исследование: результаты не влияют на торговлю, бумажную симуляцию, готовность и приёмку. Все расчёты — Math, as-of конца региона.'),
        h('div', {class: 'row'}, h('strong', {}, 'Лоток'), b('Загрузить из Grid', () => this.loadSaved()),
          h('button', {type: 'button', onclick: () => { state.regions = []; persist(); this.renderTray(); }}, 'Очистить')),
        this.tray,
        h('div', {class: 'row'}, 'Перенос:', this.method, this.tf, this.otherSymbol, b('Перенести', () => this.transfer())),
        h('div', {class: 'row'}, b('Объединить', () => this.setOp('union')), b('Пересечь', () => this.setOp('intersection')),
          b('Наложить по форме', () => this.overlay('shape')), b('Наложить по времени', () => this.overlay('time')),
          'горизонт', this.horizon, b('Похожие в истории', () => this.similar())),
        h('div', {class: 'row'}, b('Фантазировать локально', () => this.fantasize(), 'Перебор композиций в Math, отбор по validation, один тест OOS'),
          b('Спросить Claude', () => this.askClaude()), b('Копировать промпт', () => this.copyPrompt())),
        this.question,
        h('div', {class: 'row'}, this.reply), h('div', {class: 'row'}, b('Проверить ответ', () => this.checkReply())),
        h('div', {class: 'row'}, h('strong', {}, 'Гипотезы'), b('Проверить на истории', () => this.testHypotheses()),
          b('Сохранить гипотезы', () => this.saveHypotheses())),
        this.hyps, this.out, this.saved));
    }

    setSymbol(s) { if (typeof s === 'string' && /^[A-Z0-9]{2,30}$/.test(s)) this.symbol = s; }
    selected() { return state.regions.filter(r => r._selected); }
    payloadRegions() { return this.selected().map(clean); }
    show(text, cls) { this.out.className = 'lab-out' + (cls ? ' ' + cls : ''); this.out.textContent = text; }

    async run(label, fn) {
      this.show(label + '…');
      try { await fn(); } catch (e) { this.show(label + ': ' + e.message, 'lab-bad'); }
    }

    renderTray() {
      this.tray.replaceChildren(...state.regions.map((r, i) => {
        const box = h('input', {type: 'checkbox', 'aria-label': 'Выбрать регион ' + (i + 1)});
        box.checked = !!r._selected;
        box.onchange = () => { r._selected = box.checked; persist(); };
        return h('li', {'data-region': r.id}, box,
          h('span', {}, '#' + (i + 1) + ' ' + r.symbol + ' ' + r.source_mode + ' · ' + hm(r.time_span?.[0] ?? r.open_times[0]) + '–' +
            hm(r.time_span?.[1] ?? r.open_times[r.open_times.length - 1]).slice(6) + ' · ' + (r.points?.length || 0) + ' точ.' +
            (r.price_span ? ' · ' + fmt(r.price_span[0]) + '–' + fmt(r.price_span[1]) : '')),
          h('button', {type: 'button', title: 'Сохранить в Grid', onclick: () => this.run('Сохранение', () => this.save('region', r.symbol, 'region ' + r.source_mode, clean(r)))}, '💾'),
          h('button', {type: 'button', title: 'Убрать', onclick: () => { state.regions = state.regions.filter(x => x !== r); persist(); state.instances.forEach(x => x.renderTray()); }}, '✕'));
      }));
      if (!state.regions.length) this.tray.append(h('li', {class: 'muted'}, 'пусто'));
    }

    need(n) {
      const sel = this.selected();
      if (sel.length < n) throw Error('отметьте в лотке регионов: ' + n);
      return sel;
    }

    async compose(ops, series) {
      const regions = this.payloadRegions();
      const body = {regions, ops};
      if (series) body.series = series;
      const res = await post('compose', body);
      state.lastResults = res.results;
      this.show(res.results.map(describe).join('\n\n'));
      for (const r of res.results) if (r.region) addRegion({...r.region, id: 'dv-' + Math.random().toString(16).slice(2, 10),
        time_span: [r.region.open_times[0], r.region.open_times[r.region.open_times.length - 1]]});
      return res;
    }

    seriesFor(region) {
      const symbol = (this.otherSymbol.value || '').trim().toUpperCase() || region.symbol;
      return [{symbol, timeframe: this.tf.value}];
    }

    async transfer() {
      const [r] = this.need(1);
      const [method, key] = this.method.value.split(':');
      const op = {op: 'transfer', region: 0, method, series: 0};
      if (key) op.composition_method = key;
      await this.compose([op], this.seriesFor(r));
    }
    async setOp(kind) {
      const sel = this.need(2);
      await this.compose([{op: kind, regions: sel.map((_, i) => i)}], [{symbol: sel[0].symbol, timeframe: '1m'}]);
    }
    async overlay(align) {
      const sel = this.need(2);
      await this.compose([{op: 'overlay', regions: [0, 1], align, model: 'affine'},
        {op: 'overlay', regions: [0, 1], align, model: 'similarity'}], [{symbol: sel[0].symbol, timeframe: '1m'}]);
    }
    async similar() {
      const [r] = this.need(1);
      const horizon = Math.max(1, Math.min(64, Number(this.horizon.value) || 4));
      await this.compose([{op: 'similar', region: 0, series: 0, horizon, top: 10}], this.seriesFor(r));
    }

    async fantasize() {
      const sel = this.selected();
      const symbol = sel[0]?.symbol || this.symbol;
      const body = {symbol, timeframe: this.tf.value, regions: sel.slice(0, 1).map(clean), horizons: [1, Math.max(2, Math.min(64, Number(this.horizon.value) || 4))]};
      if (sel.length) body.region = 0;
      const res = await post('fantasize', body);
      this.setHypotheses(res.results.map(x => x.hypothesis));
      this.show('Локальная композиция: запланировано ' + res.planned_hypotheses + ', проверено на test ' + res.tested_hypotheses +
        ' (отбор только по validation; Bonferroni × ' + res.trial_count + ')\n\n' +
        res.results.map(describeTest).join('\n\n') + '\n\nЛидеры validation:\n' +
        res.leaderboard.slice(0, 8).map(l => '  ' + l.title + ' · ' + fmt(l.validation_mean_bps_after_cost) + ' бп · событий ' + l.validation_events).join('\n'));
      this.lastTest = res;
      // Saved so later sessions count these trials in their Bonferroni correction.
      await this.save('test_result', symbol, 'fantasize ' + body.timeframe, res).catch(() => {});
    }

    async askClaude() {
      const regions = this.payloadRegions();
      if (!regions.length) throw Error('отметьте регион в лотке');
      const res = await post('ask-claude', {regions, results: (state.lastResults || []).slice(0, 8), question: this.question.value}, 200000);
      this.prompt = res.prompt_markdown;
      if (res.mode === 'PROMPT_ONLY') {
        this.show('Ключ ANTHROPIC_API_KEY на Terminan не задан: промпт подготовлен (' + res.model + ').\n' +
          'Нажмите «Копировать промпт», отправьте в Claude и вставьте JSON-ответ ниже.\n\n' + res.prompt_markdown.slice(0, 1500) + '…', 'lab-warn');
        return;
      }
      if (res.mode === 'CLAUDE_REJECTED') {
        this.show('Ответ Claude отклонён: ' + res.reason + (res.detail ? ' (' + res.detail + ')' : ''), 'lab-bad');
        return;
      }
      this.setHypotheses(res.accepted);
      this.show('Claude (' + res.model + '): принято ' + res.accepted.length + ', отклонено ' + res.rejected.length + '\n' +
        (res.summary || '') + '\n' + res.rejected.map(r => '  ✕ #' + r.index + ' ' + (r.id || '') + ': ' + r.reason + ' ' + (r.detail || '')).join('\n'));
    }

    async copyPrompt() {
      if (!this.prompt) {
        const regions = this.payloadRegions();
        if (!regions.length) throw Error('отметьте регион в лотке');
        const res = await post('ask-claude', {regions, results: (state.lastResults || []).slice(0, 8), question: this.question.value}, 200000);
        this.prompt = res.prompt_markdown;
      }
      try { await navigator.clipboard.writeText(this.prompt); this.show('Промпт скопирован (' + this.prompt.length + ' символов).', 'lab-good'); }
      catch { this.reply.value = this.prompt; this.show('Буфер обмена недоступен: промпт помещён в поле ниже.', 'lab-warn'); }
    }

    async checkReply() {
      const res = await post('validate-reply', {reply: this.reply.value, region_count: this.selected().length});
      this.setHypotheses(res.accepted);
      this.show('Проверка ответа: принято ' + res.accepted.length + ', отклонено ' + res.rejected.length + '\n' +
        res.rejected.map(r => '  ✕ #' + r.index + ' ' + (r.id || '') + ': ' + r.reason + ' ' + (r.detail || '')).join('\n'),
        res.rejected.length ? 'lab-warn' : 'lab-good');
    }

    setHypotheses(list) {
      state.hypotheses = list || [];
      this.hyps.replaceChildren(...state.hypotheses.map(hy => {
        const box = h('input', {type: 'checkbox'});
        box.checked = true;
        hy._box = box;
        return h('li', {}, box, ' ' + hy.id + ' · ' + hy.title + ' · ' + hy.timeframe + ' ' + hy.direction + ' ' + hy.horizon_bars + ' бар. · ' +
          hy.when.map(c => (c.kind === 'method' ? c.method : 'distance(region ' + c.region + ')') + ' ' + c.op + ' ' +
            (c.threshold_kind === 'train_quantile' ? 'q' : '') + c.threshold).join(' ∧ '));
      }));
    }
    chosenHypotheses() {
      return state.hypotheses.filter(x => !x._box || x._box.checked).map(({_box, ...rest}) => rest).slice(0, 8);
    }

    async testHypotheses() {
      const hyps = this.chosenHypotheses();
      if (!hyps.length) throw Error('нет гипотез');
      const sel = this.selected();
      const symbol = sel[0]?.symbol || this.symbol;
      const res = await post('hypothesis-test', {symbol, hypotheses: hyps, regions: sel.map(clean)});
      this.lastTest = res;
      this.show('Проверка на истории (Bonferroni × ' + res.trial_count + ', ранее проверено: ' + res.prior_tests + ')\n\n' +
        res.results.map(describeTest).join('\n\n'),
        res.results.some(r => r.status === 'OOS_RESEARCH_CANDIDATE') ? 'lab-good' : '');
      if (res.results.length) await this.save('test_result', symbol, 'test ' + hyps.map(x => x.id).join(','), res).catch(() => {});
    }

    async saveHypotheses() {
      const hyps = this.chosenHypotheses();
      const symbol = this.selected()[0]?.symbol || this.symbol;
      for (const hy of hyps) await this.save('hypothesis', symbol, hy.title, hy);
      this.show('Сохранено гипотез: ' + hyps.length, 'lab-good');
    }

    async save(kind, symbol, title, body) {
      const res = await post('save', {kind, symbol, title: String(title).slice(0, 200), body}, 30000);
      this.saved.textContent = 'Grid: ' + (res.created ? 'сохранено ' : 'уже было ') + res.item_id;
      return res;
    }

    async loadSaved() {
      const symbol = this.selected()[0]?.symbol || this.symbol;
      const res = await get('/api/lab/items?symbol=' + encodeURIComponent(symbol) + '&limit=50');
      let regions = 0;
      for (const it of res.items || []) if (it.kind === 'region') { addRegion({...it.body, _selected: false}); regions++; }
      const hyps = (res.items || []).filter(it => it.kind === 'hypothesis').map(it => it.body);
      if (hyps.length) this.setHypotheses(hyps.slice(0, 8));
      const tests = (res.items || []).filter(it => it.kind === 'test_result');
      this.show('Из Grid: регионов ' + regions + ', гипотез ' + hyps.length + ', результатов проверок ' + tests.length +
        (tests[0] ? '\n\nПоследняя проверка:\n' + (tests[0].body.results || []).map(describeTest).join('\n\n') : ''));
    }
  }

  function describe(r) {
    const head = '■ ' + r.op + (r.method ? ' · ' + r.method + (r.composition_method ? ':' + r.composition_method : '') : '') +
      (r.symbol ? ' · ' + r.symbol + ' ' + r.timeframe : '') + ' · ' + (STATUS_RU[r.status] || r.status) + ' · as-of ' + hm(r.as_of_ms);
    if (r.status !== 'OK') return head + (r.detail ? ' (' + r.detail + ')' : '');
    if (r.op === 'transfer') return head + ' · баров ' + r.bars + (r.gaps ? ', разрывов ' + r.gaps : '') + '\n' +
      (typeof r.value === 'object' ? Object.entries(r.value || {}).filter(([, v]) => typeof v !== 'object' || v === null)
        .map(([k, v]) => '  ' + k + ' = ' + (typeof v === 'number' ? fmt(v, 4) : v)).join('\n') : '  значение = ' + fmt(r.value, 4));
    if (r.op === 'union' || r.op === 'intersection') return head + ' · минут ' + r.count + ', отрезков ' + r.segments.length + ' → новый регион в лотке';
    if (r.op === 'overlay') return head + ' · ' + r.align + '/' + r.model + ' · пар ' + r.pairs + '\n  RMS ошибки ' + fmt(r.rms_error, 4) +
      ' (отн. ' + fmt(r.relative_rms_error, 3) + '), R² ' + fmt(r.r2, 3) + ', корреляция ' + fmt(r.correlation, 3) +
      (r.transform.scale != null ? ', масштаб ' + fmt(r.transform.scale, 3) : '');
    if (r.op === 'similar') return head + ' · окно ' + r.query_bars + ' бар., горизонт ' + r.horizon_bars + ', кандидатов ' + r.candidates + '\n' +
      r.matches.map(m => '  ' + hm(m.start_ms) + '–' + hm(m.end_ms).slice(6) + '  d=' + fmt(m.distance, 3) + '  вперёд ' + fmt(m.forward_return_bps, 1) + ' бп').join('\n') +
      '\n  после похожих: n=' + r.forward.count + ', среднее ' + fmt(r.forward.mean, 1) + ' бп, медиана ' + fmt(r.forward.median, 1) +
      ', доля >0 ' + fmt(r.forward.share_positive, 2) + '\n  все окна:      n=' + r.baseline.count + ', среднее ' + fmt(r.baseline.mean, 1) +
      ' бп, доля >0 ' + fmt(r.baseline.share_positive, 2) + '\n  (окна перекрываются: это не независимые выборки)';
    return head;
  }

  function describeTest(r) {
    const hy = r.hypothesis || {};
    const v = r.validation || {}, t = r.test || {};
    return '■ ' + (r.id || hy.id) + ' · ' + (hy.title || '') + '\n  статус: ' + (STATUS_RU[r.status] || r.status) +
      ' · validation: событий ' + (v.events ?? '—') + ', среднее ' + fmt(v.mean_bps_after_cost, 2) + ' бп' +
      (r.test ? ' · test: событий ' + t.events + ', среднее ' + fmt(t.mean_bps_after_cost, 2) + ' бп, попаданий ' + fmt(t.hit_rate, 2) +
        ', p ' + fmt(r.p_value, 4) + ' → Bonferroni ' + fmt(r.corrected_p_value, 4) : '') +
      (r.reasons && r.reasons.length ? '\n  причины: ' + r.reasons.join('; ') : '') +
      '\n  qualified=false · trading_authorized=false';
  }

  const api = {
    open(container, opts) { return new Lab(container, opts); },
    addRegion, regions: () => state.regions.map(clean),
    setSymbol(s) { state.instances.forEach(i => i.setSymbol(s)); },
    instances: () => state.instances.slice(),
  };
  window.TradeLab = api;

  function autoMount() {
    const root = document.getElementById('lab-root');
    if (!root || root.dataset.mounted) return;
    root.dataset.mounted = '1';
    const label = document.getElementById('selected');
    const inst = api.open(root, {symbol: label && /^[A-Z0-9]{2,30}$/.test(label.textContent) ? label.textContent : 'BTCUSDT'});
    if (label) new MutationObserver(() => inst.setSymbol(label.textContent.trim())).observe(label, {childList: true, characterData: true, subtree: true});
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', autoMount); else autoMount();
})();
