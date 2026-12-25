// Read-only view of Grid's research orchestrator in the «Стратегии на истории» tab.
//
// Lists orchestrations (plan estimate, hypotheses, verdicts) from
// /api/research/orchestrations and shows a campaign report from
// /api/research/campaign-report?id=: the contribution of each math layer to
// after-cost PnL at matched risk (full strategy vs ablations vs the simple
// momentum substitute), baselines, per-regime contributions, DSR / SPA and the
// reviewers' verdicts. Nothing here approves, submits or reveals anything:
// operator actions stay on Grid's operator routes. The final holdout is sealed.
// All data is rendered with textContent.
(function () {
  'use strict';
  const VERDICT_RU = {
    CANDIDATE_FOR_HOLDOUT: 'кандидат на holdout', REJECTED_NO_CONTRIBUTION: 'отклонено: слой не даёт вклада',
    REJECTED_NOT_BETTER_THAN_SIMPLE: 'отклонено: не лучше простой стратегии', REJECTED_STATISTICS: 'отклонено: статистика',
    REJECTED_EXECUTION: 'отклонено: исполнение', REJECTED_LEAKAGE: 'отклонено: утечка'};
  const STATUS_RU = {PLANNING: 'планирование', AWAITING_SUBMIT: 'ждёт одобрения запуска', RUNNING: 'выполняется',
    AWAITING_DECISIONS: 'ждёт решений оператора', DONE: 'завершено', FAILED: 'ошибка', CANCELLED: 'отменено'};
  const KIND_RU = {math_link: 'звено цепочки', simple_baseline_substitute: 'замена простым momentum',
    parent_substitute: 'замена родителем', condition: 'условие'};
  let epoch = 0;

  function el(tag, text, cls) {
    const n = document.createElement(tag);
    if (text != null) n.textContent = String(text);
    if (cls) n.className = cls;
    return n;
  }
  function num(v, digits) {
    return typeof v === 'number' && Number.isFinite(v) ? v.toFixed(digits == null ? 3 : digits) : '—';
  }
  function table(head, rows) {
    const t = el('table'), tr = el('tr');
    head.forEach(h => tr.append(el('th', h)));
    t.append(tr);
    rows.forEach(r => { const row = el('tr'); r.forEach(c => row.append(el('td', c == null ? '—' : c))); t.append(row); });
    return t;
  }
  async function getJSON(path) {
    const r = await fetch(path, {headers: {Accept: 'application/json'}});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return r.json();
  }

  function renderReport(box, rep) {
    box.replaceChildren();
    const h = rep.hypothesis || {};
    box.append(el('p', `${h.chain_label || h.name || ''} · ${VERDICT_RU[rep.verdict] || rep.verdict || '—'}`, 'report-verdict'));
    const c = rep.contribution || {}, full = c.full || {};
    box.append(el('p', `Полная стратегия: net PnL после издержек ${num(full.net_pnl, 2)}, сделок ${full.trades ?? '—'}, ` +
      `Sharpe (год) ${num(full.sharpe_annual_mean, 2)}, групп ${full.groups ?? '—'}`));
    box.append(el('h3', 'Вклад слоёв (полная − абляция, при одинаковом риске, годовой)'));
    box.append(table(['Вариант', 'Тип', 'Вклад', 'Групп > 0', 'По режимам'], (c.layers || []).map(l => [
      l.variant, KIND_RU[l.kind] || l.kind, num(l.risk_matched_contribution_annual_mean, 4),
      `${l.positive_groups}/${l.groups}`,
      Object.entries(l.by_regime || {}).map(([k, v]) => `${k}: ${num(v, 4)}`).join(', ') || '—'])));
    box.append(el('h3', 'Простые стратегии при одинаковом риске'));
    box.append(table(['Базовая', 'Превышение (год)', 'Групп > 0'], (c.baselines || []).map(b => [
      b.baseline, num(b.risk_matched_excess_annual_mean, 4), `${b.positive_groups}/${b.groups}`])));
    const s = rep.statistics || {};
    box.append(el('p', `DSR (медиана) ${num(s.dsr_median)} · SPA p (медиана) ${num(s.spa_p_median)} · ` +
      `попыток линии ${s.lineage_attempts ?? '—'}`));
    const rv = rep.reviews || {}, st = rv.statistical || {}, ex = rv.execution || {};
    box.append(el('p', 'Статистический рецензент: ' + ((st.reasons || []).join('; ') || 'замечаний нет')));
    box.append(el('p', 'Рецензент исполнения: ' + ([...(ex.reasons || []), ...(ex.flags || [])].join('; ') || 'замечаний нет')));
    box.append(el('p', `Holdout: ${rep.holdout || 'SEALED'} · торговля не разрешена`, 'muted'));
  }

  async function showReport(box, campaignId) {
    box.textContent = 'Загрузка отчёта…';
    try {
      renderReport(box, await getJSON('/api/research/campaign-report?id=' + encodeURIComponent(campaignId)));
    } catch (e) {
      box.textContent = 'Отчёт недоступен';
    }
  }

  function render(root, body) {
    root.replaceChildren();
    if (!body || body.configured === false) { root.textContent = 'Grid не настроен'; return; }
    const list = body.orchestrations || [];
    if (!list.length) { root.textContent = 'Оркестраций нет'; return; }
    list.forEach(o => {
      const sec = el('div', null, 'orc');
      const e = o.estimate || {}, cpu = e.cpu_seconds_per_evaluation || {};
      sec.append(el('p', `${o.name} · ${o.engine} · ${STATUS_RU[o.status] || o.status}` +
        (o.waiting ? ` (${o.waiting})` : '') + (o.paused ? ' · пауза' : '')));
      if (e.evaluations != null) {
        sec.append(el('p', `Оценок ${e.evaluations} · ядро-часов ${num((e.core_hours || {}).low, 2)}–${num((e.core_hours || {}).high, 2)}` +
          ` · ${e.cores} ядер: ${num((e.wall_hours || {}).low, 2)}–${num((e.wall_hours || {}).high, 2)} ч · CPU/оценка: ${cpu.basis || '—'}`, 'muted'));
      }
      const report = el('div', null, 'orc-report');
      const t = table(['Узел', 'Цепочка', 'Статус', 'Вердикт', 'Lean', ''], []);
      (o.hypotheses || []).forEach(p => {
        const row = el('tr');
        [p.node, p.chain, p.status + (p.refusal ? ` (${p.refusal})` : ''), VERDICT_RU[p.verdict] || p.verdict, p.lean]
          .forEach(v => row.append(el('td', v == null ? '—' : v)));
        const cell = el('td');
        if (p.campaign_id) {
          const b = el('button', 'Отчёт');
          b.type = 'button';
          b.dataset.campaign = p.campaign_id;
          b.addEventListener('click', () => showReport(report, p.campaign_id));
          cell.append(b);
        }
        row.append(cell);
        t.append(row);
      });
      sec.append(t, report);
      root.append(sec);
    });
  }

  async function refresh() {
    const root = document.getElementById('orchestrator-reports');
    if (!root) return;
    const mine = ++epoch;
    try {
      const body = await getJSON('/api/research/orchestrations?limit=10');
      if (mine === epoch) render(root, body);
    } catch (e) {
      if (mine === epoch) root.textContent = 'Источник недоступен';
    }
  }

  function start() {
    const tab = document.getElementById('tab-strategies');
    if (tab) tab.addEventListener('click', refresh);
    const panel = document.getElementById('panel-strategies');
    if (panel && !panel.hidden) refresh();
  }
  window.TradeStrategyReports = {refresh, render, renderReport};
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
