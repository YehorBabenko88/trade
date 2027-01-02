// «Сфера знаний»: fields of mathematics as layers on one globe (math/scripts/strategy_audit/globe.py). Choosing layers shows where their areas cross and what trading there gave.
// Counting is in globe_math.js; here are the picture (three.js) and the page. Frames are drawn only when something changes. DISPLAY ONLY.
import * as THREE from 'three';
import {OrbitControls} from '/static/vendor/three/OrbitControls.js';
import * as G from './globe_math.js';

const $ = id => document.getElementById(id), el = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };
const COLORS = ['#338ced', '#e76624', '#00a888', '#d28e05', '#e24d8b', '#9887ef'], UP = new THREE.Color('#2fbf8a'), DOWN = new THREE.Color('#f0616d'), CALM = new THREE.Color('#24324a');
const HOLD = {60: '1 час', 240: '4 часа', 1440: 'сутки'}, TRAIL = 48, count = v => v.toLocaleString('ru-RU');
const PERIODS = ['До 2024 года, по ним участки найдены', 'Проверка, 2024–2025 годы', '2026 год, в выборе не участвовал'];
const RULES = {OVERLAP: 'Вход, когда все слои одновременно стоят на своих участках одного знака. Участки найдены по данным до 2024 года.',
  MEET: 'Вход, когда точки первых двух слоёв были дальше 60° и сошлись до 20°: на восточной половине в рост, на западной в падение.', MEET_FADE: 'То же, что встреча точек, но вход в обратную сторону.',
  VOTE: 'Каждый слой голосует силой своей клетки: зелёная за рост, красная за падение. Вход в сторону суммы, когда она попадает в 5 % самых сильных.'};
const MODES = {cross: 'Наложение', result: 'Результат слоя'};
const at = new URLSearchParams(location.search);
const state = {layers: [], hold: 1, kind: 'OVERLAP', mode: 'cross', moment: 0, playing: false};
let record, g, fields, picture;
const kept = new Map();                                         // the points of every field that was asked for

async function read(layer) {
  const r = await fetch('/api/globe?' + new URLSearchParams({symbol: 'BTCUSDT', ...(layer ? {layer} : {})})), d = await r.json();
  if (!r.ok || d.trading_authorized !== false) throw Error(d.error || 'неверный ответ');
  return d.record;
}
const chosen = () => state.layers.map(id => ({...fields.get(id), at: kept.get(id)}));
const areas = () => chosen().map(f => f.areas[state.hold]);

// ------------------------------------------------------------------ the picture
class Picture {
  constructor(host) {
    this.host = host; this.renderer = new THREE.WebGLRenderer({antialias: true});
    this.renderer.setPixelRatio(Math.min(devicePixelRatio || 1, 2)); this.renderer.setClearColor('#0a101a', 1);
    this.renderer.domElement.setAttribute('aria-label', 'Глобус с участками выбранных областей математики'); this.renderer.domElement.setAttribute('role', 'img');
    host.replaceChildren(this.renderer.domElement);
    this.scene = new THREE.Scene(); this.camera = new THREE.PerspectiveCamera(36, 1, .1, 30); this.camera.position.set(1.6, 1.25, 3.5);
    this.controls = new OrbitControls(this.camera, this.renderer.domElement); this.controls.enablePan = false; this.controls.minDistance = 2.2; this.controls.maxDistance = 8;
    this.controls.addEventListener('change', () => this.draw());
    this.scene.add(new THREE.Mesh(new THREE.SphereGeometry(.985, 64, 40), new THREE.MeshBasicMaterial({color: '#111b2b'})));
    this.outlines = G.outlines(record.centres, record.ring);
    this.scene.add(this.edges(record.centres.map((_, c) => c), 1, '#26364f'));
    this.areas = new THREE.Group(); this.points = new THREE.Group(); this.scene.add(this.areas, this.points);
    this.marks = [['рост', 1, 0, 0], ['падение', -1, 0, 0], ['буря', 0, 1, 0], ['штиль', 0, -1, 0], ['покупают', 0, 0, 1], ['продают', 0, 0, -1]].map(([t, ...p]) => { const n = el('span', t); $('marks').append(n); return [n, new THREE.Vector3(...p).multiplyScalar(1.17)]; });
    new ResizeObserver(() => this.size()).observe(host); this.size();
    const ray = new THREE.Raycaster(), ball = new THREE.Sphere(new THREE.Vector3(), 1), hit = new THREE.Vector3();
    host.addEventListener('pointermove', e => {
      const r = host.getBoundingClientRect(); ray.setFromCamera(new THREE.Vector2(2 * (e.clientX - r.left) / r.width - 1, 1 - 2 * (e.clientY - r.top) / r.height), this.camera);
      tip(ray.ray.intersectSphere(ball, hit) ? G.nearest(record.centres, hit.x, hit.y, hit.z) : -1, e.clientX - r.left, e.clientY - r.top, r);
    });
    host.addEventListener('pointerleave', () => tip(-1));
  }
  size() { const w = this.host.clientWidth, h = this.host.clientHeight; if (!w || !h) return; this.renderer.setSize(w, h); this.camera.aspect = w / h; this.camera.fov = w < h ? 50 : 36; this.camera.updateProjectionMatrix(); this.draw(); }
  draw() {
    if (this.asked) return;
    this.asked = requestAnimationFrame(() => {
      this.asked = 0; this.renderer.render(this.scene, this.camera);
      const w = this.host.clientWidth, h = this.host.clientHeight, eye = this.camera.position, v = new THREE.Vector3();
      for (const [n, p] of this.marks) {                        // a name behind the globe is hidden
        const near = eye.clone().sub(p).normalize(), b = p.dot(near), behind = b < 0 && p.lengthSq() - b * b < .97;
        v.copy(p).project(this.camera); n.style.left = (v.x + 1) / 2 * w + 'px'; n.style.top = (1 - v.y) / 2 * h + 'px'; n.hidden = behind;
      }
    });
  }
  edges(cells, radius, color, width = .97) {
    const p = []; for (const c of cells) { const o = this.corner(c, width, radius); o.forEach((a, i) => p.push(...a, ...o[(i + 1) % o.length])); }
    return new THREE.LineSegments(new THREE.BufferGeometry().setAttribute('position', new THREE.Float32BufferAttribute(p, 3)), new THREE.LineBasicMaterial({color}));
  }
  corner(c, size, radius) { const m = record.centres[c]; return this.outlines[c].map(q => q.map((x, i) => (m[i] + (x - m[i]) * size) * radius)); }
  /** Turns to where the layers cross, else to their areas, else to their points. */
  aim() {
    const list = chosen(), cross = [...G.crossings(areas()).keys()], v = new THREE.Vector3(), add = c => v.add(new THREE.Vector3(...record.centres[c]));
    if (cross.length) cross.forEach(add);
    else list.forEach(f => f.areas[state.hold].forEach((s, c) => { if (s) add(c); }));
    if (v.length() < .3) for (const f of list) { const q = f.at[state.moment]; if (q !== 65535) v.add(new THREE.Vector3(g.dir[3 * q], g.dir[3 * q + 1], g.dir[3 * q + 2])); }
    if (v.length() < .05) return;
    v.normalize(); v.y = Math.max(-.6, Math.min(.6, v.y)); this.camera.position.copy(v.setLength(this.camera.position.length())); this.controls.update(); this.draw();
  }
  /** Up: a full cell; down: a hollow one. */
  fill(list, radius, size, opacity) {
    const p = [], color = [];
    for (const [c, sign, k] of list) {
      const o = this.corner(c, size, radius), inner = this.corner(c, size * .58, radius), m = record.centres[c].map(x => x * radius), from = p.length;
      o.forEach((a, i) => { const j = (i + 1) % o.length; if (sign > 0) p.push(...m, ...a, ...o[j]); else p.push(...inner[i], ...a, ...o[j], ...inner[i], ...o[j], ...inner[j]); });
      for (let i = from; i < p.length; i += 3) color.push(k.r, k.g, k.b);
    }
    const geometry = new THREE.BufferGeometry(); geometry.setAttribute('position', new THREE.Float32BufferAttribute(p, 3)); geometry.setAttribute('color', new THREE.Float32BufferAttribute(color, 3));
    return new THREE.Mesh(geometry, new THREE.MeshBasicMaterial({vertexColors: true, side: THREE.DoubleSide, transparent: opacity < 1, opacity, depthWrite: opacity === 1}));
  }
  clear(group) { for (const n of group.children) { n.geometry.dispose(); n.material.dispose(); } group.clear(); }
  show() {
    this.clear(this.areas);
    const list = chosen();
    if (state.mode === 'result' && list.length) {
      const map = list.at(-1).maps[state.hold];
      this.areas.add(this.fill(map.map((t, c) => [c, 1, CALM.clone().lerp(t > 0 ? UP : DOWN, Math.min(1, Math.abs(t) / 4))]), 1.004, .96, 1));
      this.areas.add(this.edges(map.flatMap((t, c) => Math.abs(t) >= 2 ? [c] : []), 1.012, '#e4ebf5', .9));
    } else {
      list.forEach((f, k) => this.areas.add(this.fill(f.areas[state.hold].flatMap((s, c) => s ? [[c, s, new THREE.Color(COLORS[k])]] : []), 1.006 + .012 * k, .94 - .07 * k, .8)));
      if (list.length > 1) { const cross = [...G.crossings(areas()).keys()]; for (const r of [1.085, 1.09, 1.095]) this.areas.add(this.edges(cross, r, '#ffffff', 1)); }
    }
    this.move();
  }
  move() {
    this.clear(this.points);
    chosen().forEach((f, k) => {
      const path = [], color = new THREE.Color(COLORS[k]), r = 1.11 + .004 * k;
      let head = null;
      for (let i = Math.max(0, state.moment - TRAIL); i <= state.moment; i++) { const q = f.at[i]; if (q === 65535) continue; head = new THREE.Vector3(g.dir[3 * q], g.dir[3 * q + 1], g.dir[3 * q + 2]).multiplyScalar(r); path.push(head); }
      if (!head) return;
      const arc = []; path.forEach((p, i) => { if (i) for (let s = 0; s <= 6; s++) { const v = path[i - 1].clone().lerp(p, s / 6); if (v.lengthSq() > .01) arc.push(v.setLength(r)); } });
      if (arc.length > 1) this.points.add(new THREE.Line(new THREE.BufferGeometry().setFromPoints(arc), new THREE.LineBasicMaterial({color, transparent: true, opacity: .55})));
      const bead = new THREE.Mesh(new THREE.SphereGeometry(.036, 20, 14), new THREE.MeshBasicMaterial({color}));
      bead.position.copy(head); this.points.add(bead);
    });
    this.draw();
  }
}
function tip(c, x, y, r) {
  const n = $('tip'), list = chosen(); n.hidden = c < 0 || !list.length; if (n.hidden) return;
  n.textContent = list.map(f => { const t = f.maps[state.hold][c]; return `${f.name}: ${Math.abs(t) < 2 ? 'ничего заметного' : t > 0 ? 'после этого чаще росла' : 'после этого чаще падала'} (t ${G.signed(t)})`; }).join('\n');
  n.style.left = Math.max(4, Math.min(x + 16, r.width - n.offsetWidth - 6)) + 'px'; n.style.top = Math.max(4, Math.min(y + 16, r.height - n.offsetHeight - 6)) + 'px';
}

// ------------------------------------------------------------------ the page
function choice(id, entries, now, pick) {
  $(id).replaceChildren(...entries.map(([k, t, off]) => { const b = el('button', t); b.type = 'button'; b.disabled = !!off; b.setAttribute('aria-pressed', String(k === now)); b.onclick = () => pick(k); return b; }));
}
function looked() {                                             // everybody who tries many combinations finds a lucky one: the page keeps count
  const key = [state.kind, state.hold, ...(state.kind === 'OVERLAP' || state.kind === 'VOTE' ? [...state.layers].sort() : state.layers.slice(0, 2))].join('|');
  let all = []; try { all = JSON.parse(localStorage.getItem('globe-tried') || '[]'); } catch { /* a fresh count */ }
  if (!all.includes(key)) { all.push(key); try { localStorage.setItem('globe-tried', JSON.stringify(all)); } catch { /* not kept */ } }
  return all.length;
}
function clock() {
  $('moment').value = state.moment; $('clock').textContent = new Date(g.minutes[state.moment] * 60000).toLocaleString('ru-RU', {day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'UTC'});
}
function show() {
  const list = chosen();
  if (list.length < 2 && state.kind !== 'VOTE') state.kind = 'OVERLAP';
  $('layers').replaceChildren(...(list.length ? list.map((f, k) => {
    const li = el('li'), i = el('i'), t = el('div', f.name), up = f.areas[state.hold].filter(s => s > 0).length, down = f.areas[state.hold].filter(s => s < 0).length, b = el('button', 'Убрать');
    i.style.background = COLORS[k]; t.append(el('small', `участков роста ${up}, падения ${down}` + (f.agrees < .1 ? '. Стороны света для неё условны: с движением цены она почти не связана' : ''))); b.type = 'button'; b.setAttribute('aria-label', 'Убрать слой: ' + f.name);
    b.onclick = () => { state.layers.splice(k, 1); show(); }; li.append(i, t, b); return li;
  }) : [el('li', 'Слоёв пока нет.', 'muted')]));
  const free = record.fields.filter(f => !state.layers.includes(f.id)).sort((a, b) => a.name.localeCompare(b.name, 'ru'));
  $('add').replaceChildren(new Option(list.length < G.MOST ? 'Выберите из списка' : `Слоёв уже ${G.MOST}: уберите один`, ''), ...free.map(f => new Option(f.name, f.id))); $('add').disabled = list.length >= G.MOST;
  choice('holds', g.holds.map((h, k) => [k, HOLD[h]]), state.hold, k => { state.hold = k; show(); });
  choice('modes', Object.entries(MODES), state.mode, k => { state.mode = k; show(); });
  $('legend').textContent = state.mode === 'result' ? 'Последний добавленный слой. Зелёным — где цена потом чаще росла, красным — где падала, обведены заметные участки (до 2024 года).'
    : 'Закрашенная клетка — после этого цена чаще росла, пустая внутри — падала. Белым обведено то, в чём сходятся все слои. Шарики — где области находятся сейчас, с путём за сутки.';
  history.replaceState(null, '', '?' + new URLSearchParams({layers: state.layers.join(','), hold: g.holds[state.hold], kind: state.kind}));
  $('stack').hidden = !list.length;
  if (list.length) {
    choice('kinds', Object.entries(G.KINDS).map(([k, t]) => [k, t, k.startsWith('MEET') && list.length < 2]), state.kind, k => { state.kind = k; show(); });
    $('rule').textContent = RULES[state.kind] + ` Сделка длится ${HOLD[g.holds[state.hold]]}, комиссии учтены.`;
    const got = G.walk(g, G.signals(g, state.kind, list.map(f => ({at: f.at, areas: f.areas[state.hold], map: f.maps[state.hold]}))), state.hold), [mood, words] = G.verdict(got, looked());
    $('verdict').textContent = words; $('verdict').className = mood;
    $('periods').replaceChildren(...got.map((r, k) => { const tr = el('tr'); tr.append(el('td', PERIODS[k]), el('td', count(r.trades)), el('td', r.trades ? G.signed(r.mean / 100, 3) + ' %' : '—', r.mean > 0 ? 'pos' : r.mean < 0 ? 'neg' : ''), el('td', r.trades ? G.signed(r.t) : '—')); return tr; }));
    if (list.length > 1) { const s = G.spun(record.centres, areas()); $('crossed').textContent = `Клеток, где сходятся все слои: ${s.real} из 162. Если слои повернуть случайно, их в среднем ${s.mean.toFixed(1).replace('.', ',')}; не меньше нынешнего получается с вероятностью ${G.percent(s.share)}.`; }
    else $('crossed').textContent = 'Добавьте вторую область, чтобы увидеть точки пересечения.';
  }
  picture?.show();
}
async function add(id) {
  if (!fields.has(id) || state.layers.includes(id) || state.layers.length >= G.MOST) return;
  if (!kept.has(id)) kept.set(id, G.unpack.u2((await read(id)).at));
  state.layers.push(id);
}
const guarded = work => async (...a) => { try { await work(...a); } catch (e) { $('status').textContent = 'Слой не загрузился: ' + e.message + '. Попробуйте ещё раз.'; } };
const load = guarded(async (ids, hold, kind) => {
  $('status').textContent = 'Загружаю слои…';
  state.layers = []; for (const id of ids) await add(id);
  state.hold = Math.max(0, g.holds.indexOf(+hold)); state.kind = G.KINDS[kind] ? kind : 'OVERLAP'; state.mode = 'cross'; show(); picture?.aim(); told();
});
function told() { $('status').textContent = `Областей ${record.fields.length}, моментов истории ${count(record.moments)}, данные по ${new Date(record.minutes_until).toLocaleDateString('ru-RU', {timeZone: 'UTC'})}.`; }

/** The whole search in words; ``luck``: the same search on results moved along time. */
export function answer(r) {
  const mean = f => r.luck.reduce((s, x) => s + f(x), 0) / r.luck.length, sum = v => v.reduce((a, b) => a + b, 0), dec = v => v.toFixed(1).replace('.', ',');
  const real = sum(r.real.can), luck = mean(x => sum(x.can)), as = r.luck.filter(x => sum(x.can) >= real).length, ok = r.finals.filter(x => x.confirmed).length;
  return `Компьютер проверил ${count(r.tried.hypotheses)} сочетаний: все пары областей и стопки до ${r.rules.most} слоёв. Заработали во всех трёх периодах, причём на проверке заметно (t не меньше 2), ${count(real)}. Когда результаты сдвигали по времени и связь со сферой пропадала, таких было в среднем ${dec(luck)}, и в ${as} из ${r.luck.length} таких проверок не меньше, чем на самом деле. ` +
    (r.stacks.length ? '' : 'Третий слой ни разу не усилил пару: общий участок трёх областей слишком мал. ') +
    (ok ? `Строгую проверку прошли ${ok} из ${r.finals.length} лучших.` : `Строгую проверку не прошло ни одно из ${r.finals.length} лучших.`);
}
/** All layers together. */
export function everybody(v) {
  if (!v) return '';
  const best = [...v.rows].sort((a, b) => b.taught[2] - a.taught[2])[0], pc = x => G.signed(x[1] / 100, 2) + ' %';
  return `Все ${v.layers} областей вместе голосовали девятью способами, в плюсе на проверке ${v.rows.filter(r => r.test[1] > 0).length} из ${v.rows.length}. Самый красивый до 2024 года давал ${pc(best.taught)} на сделку, а на проверке ${pc(best.test)}, в 2026 году ${pc(best.sealed)}. Так выглядит подгонка: чем больше слоёв, тем лучше прошлое и тем меньше оно значит.`;
}
export function lasting(r) {
  const two = v => G.signed(v, 2);
  return 'Сохраняется ли карта: насколько участки до 2024 года похожи на участки 2024–2025 годов (0 — никак, 1 — полностью). ' + r.steady.map(s => `${HOLD[s.hold]}: ${two(s.real)}, у случая от ${two(s.luck[0])} до ${two(s.luck.at(-1))}`).join('; ') + '.';
}
function found() {
  $('found').hidden = false; $('answer').textContent = answer(record); $('everybody').textContent = everybody(record.vote); $('lasting').textContent = lasting(record);
  const cell = ([n, mean, t]) => { const td = el('td', G.signed(mean / 100, 3) + ' %', mean > 0 ? 'pos' : 'neg'); td.append(el('br'), el('small', `сделок ${count(n)}, t ${G.signed(t)}`)); return td; };
  $('finals').replaceChildren(...record.finals.slice(0, 12).map(r => {
    const tr = el('tr'), b = el('button', 'На глобус'), last = el('td'); b.type = 'button'; b.onclick = async () => { await load(r.fields, r.hold, r.kind); $('desk').scrollIntoView({behavior: matchMedia('(prefers-reduced-motion:reduce)').matches ? 'auto' : 'smooth'}); }; last.append(b);
    tr.append(el('td', r.fields.map(f => fields.get(f)?.name || f).join(' + ')), el('td', G.KINDS[r.kind]), el('td', HOLD[r.hold]), cell(r.taught), cell(r.test), cell(r.sealed), el('td', G.percent(r.p)), last); return tr;
  }));
}
function play() {
  state.playing = !state.playing; $('play').textContent = state.playing ? 'Остановить' : 'Пустить время';
  let last = 0;
  const step = now => { if (!state.playing) return; if (now - last > 70) { last = now; state.moment = (state.moment + 1) % g.minutes.length; clock(); picture?.move(); } requestAnimationFrame(step); };
  requestAnimationFrame(step);
}
async function start() {
  try {
    record = await read();
    if (!record) { $('status').textContent = 'Глобус ещё не посчитан: он появится после первого прогона.'; return; }
    g = G.open(record); fields = new Map(record.fields.map(f => [f.id, f]));
    $('desk').hidden = false; $('moment').max = g.minutes.length - 1; state.moment = g.minutes.length - 1; clock();
    try { picture = new Picture($('view')); } catch { $('view').replaceChildren(el('p', 'Браузер не показывает трёхмерную графику. Числа ниже считаются и без неё.', 'muted')); }
    found();
    $('add').onchange = guarded(async e => { const id = e.target.value; if (id) { await add(id); show(); told(); } });
    $('moment').oninput = e => { state.moment = +e.target.value; clock(); picture?.move(); }; $('play').onclick = play;
    const best = record.finals[0], ids = (at.get('layers') || '').split(',').filter(id => fields.has(id));
    await load(ids.length ? ids : best.fields, at.get('hold') || best.hold, at.get('kind') || best.kind);
  } catch (e) { $('status').textContent = 'Данные недоступны: ' + e.message; }
}
if (globalThis.document) start();
