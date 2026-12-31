// The guide of a page: a short walk over its parts for someone who sees them
// for the first time. The steps of each page are below; a part that is not on
// the screen is left out. Also closes an open menu on a click elsewhere.
(() => {
  'use strict';
  const STEPS = {
    market: [
      ['#chartpane', 'График цены', 'Каждая свеча показывает один промежуток времени: где цена была в начале, в конце, выше и ниже всего. Зелёная свеча выросла, красная упала. Колесо мыши меняет масштаб.'],
      ['.ladder-tape', 'Лента сделок', 'Кружок появляется справа, у стакана, когда кто-то купил или продал. Чем больше кружок, тем крупнее сделка. Зелёный купил, красный продал. Каждая сделка тут же улетает влево, в кластер.'],
      ['#minute-head', 'Кластер этой минуты', 'Сюда складываются сделки из ленты, каждая на свою цену: красным проданное, зелёным купленное. Жёлтая рамка отмечает цену, где торговали больше всего. Когда минута кончается, кластер съезжает влево к остальным, и начинается новый.'],
      ['#book-head', 'Стакан', 'Заявки, которые ещё ждут. Красные сверху хотят продать, зелёные снизу хотят купить. Длинная полоска значит, что на этой цене стоит много.'],
      ['#ticket', 'Учебная сделка', 'Попробуйте купить или продать. Деньги не настоящие: заявка исполнится по живым ценам, но на биржу не уйдёт.'],
    ],
    results: [
      ['#answer', 'Главный ответ', 'Есть ли среди всего проверенного стратегия, прибыль которой нельзя объяснить везением.'],
      ['#how', 'Как это решается', 'Стратегия должна пройти все три проверки подряд. Красивый итог на истории сам по себе ничего не доказывает.'],
      ['#families', 'Семейства стратегий', 'Каждая строка объясняет идею, показывает выводы и лучший вариант. Кнопка открывает его сделки на графике.'],
    ],
    trades: [
      ['.sv-controls', 'Что показать', 'Выберите семейство стратегий, вариант и период, потом нажмите «Показать».'],
      ['#sv-chartwrap', 'Сделки на графике', 'Треугольник отмечает вход, квадрат выход. Зелёная сделка заработала, красная потеряла. Нажмите на любую, чтобы узнать причину входа.'],
      ['#sv-replay-open', 'Повтор', 'Проиграйте историю свеча за свечой и посмотрите, как стратегия открывала и закрывала сделки.'],
      ['#sv-cards', 'Итоги', 'Сколько сделок, какая доля прибыльных и сколько осталось после комиссий.'],
    ],
  };
  const page = document.body.dataset.page || document.querySelector('.shell')?.dataset.page, KEY = 'terminan.guide.v1.' + page;
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; };
  const seen = () => { try { return localStorage.getItem(KEY) === '1'; } catch { return true; } };
  const remember = () => { try { localStorage.setItem(KEY, '1'); } catch { /* storage off: asked again next time */ } };
  const button = (text, cls, go) => { const b = el('button', cls, text); b.type = 'button'; b.onclick = go; return b; };

  function guide() {
    const steps = (STEPS[page] || []).map(([q, title, text]) => ({node: document.querySelector(q), title, text})).filter(s => s.node?.getClientRects().length);
    if (!steps.length || document.querySelector('.guide-card')) return;
    const back = document.activeElement, frame = el('div', 'guide-frame'), card = el('section', 'guide-card');
    card.setAttribute('role', 'dialog'); card.setAttribute('aria-modal', 'true'); card.setAttribute('aria-labelledby', 'guide-title');
    let at = 0;
    const close = () => { remember(); frame.remove(); card.remove(); removeEventListener('keydown', keys, true); removeEventListener('resize', place); removeEventListener('scroll', place, true); back?.focus?.(); };
    const go = i => { if (i >= steps.length) return close(); at = Math.max(0, i); steps[at].node.scrollIntoView({block: 'nearest'}); fill(); place(); };
    function keys(e) {
      if (e.key === 'Escape') { e.preventDefault(); close(); }
      else if (e.key === 'ArrowRight') { e.preventDefault(); go(at + 1); }
      else if (e.key === 'ArrowLeft') { e.preventDefault(); go(at - 1); }
      else if (e.key === 'Tab') {                                       // the focus stays in the card while it is open
        const all = [...card.querySelectorAll('button')], i = all.indexOf(document.activeElement);
        e.preventDefault(); all[(i + (e.shiftKey ? -1 : 1) + all.length) % all.length].focus();
      } else if (e.key !== 'Enter' && e.key !== ' ') return;
      e.stopPropagation();
    }
    function fill() {
      const h = el('h2', '', steps[at].title), row = el('div'); h.id = 'guide-title';
      row.append(el('span', '', `${at + 1} из ${steps.length}`));
      if (at) row.append(button('Назад', '', () => go(at - 1)));
      else row.append(button('Закрыть', '', close));
      const next = button(at + 1 < steps.length ? 'Дальше' : 'Понятно', 'guide-main', () => go(at + 1)); row.append(next);
      card.replaceChildren(h, el('p', '', steps[at].text), row); next.focus({preventScroll: true});
    }
    function place() {
      const r = steps[at].node.getBoundingClientRect(), W = innerWidth, H = innerHeight;
      // The head of a column stands for the whole column down to the end of the book.
      const book = steps[at].node.closest('.ladder-head') ? document.querySelector('#bookrows').getBoundingClientRect() : null;
      const box = {l: Math.max(4, r.left - 4), t: Math.max(4, r.top - 4), r: Math.min(W - 4, r.right + 4), b: Math.min(H - 4, (book ? book.bottom : r.bottom) + 4)};
      Object.assign(frame.style, {left: box.l + 'px', top: box.t + 'px', width: box.r - box.l + 'px', height: Math.max(20, box.b - box.t) + 'px'});
      const w = card.offsetWidth, h = card.offsetHeight, gap = 14;
      let x = box.l - w - gap, y = Math.max(12, Math.min(H - h - 12, box.t));
      if (x < 12) x = box.r + gap;
      if (x + w > W - 12) { x = Math.max(12, Math.min(W - w - 12, box.r - w - gap)); y = box.b + h + gap < H ? box.b + gap : Math.max(12, box.b - h - gap); }
      card.style.left = x + 'px'; card.style.top = y + 'px';
    }
    document.querySelector('.guide-invite')?.remove();
    document.body.append(frame, card); fill(); go(0);
    addEventListener('keydown', keys, true); addEventListener('resize', place); addEventListener('scroll', place, true);
  }

  const open = document.getElementById('shell-guide');
  if (open) { open.hidden = !STEPS[page]; open.onclick = guide; }
  if (STEPS[page] && !seen() && !navigator.webdriver) {
    const box = el('aside', 'guide-invite');
    box.append(el('span', '', 'Впервые на этой странице? Покажем, где что.'), button('Показать', 'guide-main', guide), button('Не нужно', '', () => { remember(); box.remove(); }));
    document.body.append(box);
  }
  document.addEventListener('pointerdown', e => { for (const m of document.querySelectorAll('.menu[open]')) if (!m.contains(e.target)) m.open = false; });
  document.addEventListener('keydown', e => { if (e.key === 'Escape') for (const m of document.querySelectorAll('.menu[open]')) { m.open = false; m.querySelector('summary').focus(); } });
})();
