// Terminan 3D research view (three.js, loaded lazily by index.html).
// Renders Math's RESEARCH_DIAGNOSTIC geometry results; nothing here feeds
// trading, paper, readiness or acceptance. Rendering is on demand: a frame is
// drawn only after a change (new data, resize, mode) or while the orbit
// controls are moving (including their damping tail).
import * as THREE from 'three';
import {OrbitControls} from '/static/vendor/three/OrbitControls.js';

export const REVISION = THREE.REVISION;

export function webglAvailable() {
  try {
    const c = document.createElement('canvas');
    return !!(window.WebGL2RenderingContext && c.getContext('webgl2')) || !!c.getContext('webgl');
  } catch { return false; }
}

const TIME_COLORS = [new THREE.Color('#3b6fd6'), new THREE.Color('#3fd0c9'), new THREE.Color('#f5c04a')];
function timeColor(t, out) {
  const s = Math.min(1, Math.max(0, t)) * (TIME_COLORS.length - 1), i = Math.min(TIME_COLORS.length - 2, Math.floor(s));
  return out.copy(TIME_COLORS[i]).lerp(TIME_COLORS[i + 1], s - i);
}
const SELL = new THREE.Color('#ff6b7d'), BUY = new THREE.Color('#3fe0b0'), NEUTRAL = new THREE.Color('#5a7aa0');
function deltaColor(ratio, out) {
  const r = Math.max(-1, Math.min(1, ratio));
  return out.copy(NEUTRAL).lerp(r >= 0 ? BUY : SELL, Math.abs(r));
}

export class GeometryViewer {
  constructor(host) {
    this.host = host;
    this.renderer = new THREE.WebGLRenderer({antialias: true, powerPreference: 'high-performance'});
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.outputColorSpace = THREE.SRGBColorSpace;
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.toneMappingExposure = 1.05;
    this.renderer.setClearColor('#070c14', 1);
    this.renderer.domElement.setAttribute('aria-label', '3D геометрия ряда');
    host.replaceChildren(this.renderer.domElement);

    this.scene = new THREE.Scene();
    this.scene.fog = new THREE.FogExp2('#070c14', 0.09);
    this.camera = new THREE.PerspectiveCamera(42, 1, 0.01, 100);
    this.camera.position.set(2.5, 1.8, 2.9);
    this.scene.add(new THREE.HemisphereLight('#bcd8ff', '#101820', 1.4));
    const key = new THREE.DirectionalLight('#ffffff', 2.2);
    key.position.set(3, 5, 4);
    this.scene.add(key);
    const rim = new THREE.PointLight('#55d9c0', 12, 12, 2);
    rim.position.set(-3, 1.5, -2.5);
    this.scene.add(rim);
    const floor = new THREE.GridHelper(4, 16, '#22405a', '#15283a');
    floor.position.y = -1.25;
    floor.material.transparent = true;
    floor.material.opacity = 0.55;
    this.scene.add(floor);
    this.floor = floor;

    this.content = new THREE.Group();
    this.scene.add(this.content);

    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.enableDamping = true;
    this.controls.dampingFactor = 0.08;
    this.controls.rotateSpeed = 0.7;
    this.controls.zoomSpeed = 0.8;
    this.controls.minDistance = 1.2;
    this.controls.maxDistance = 12;
    this.controls.addEventListener('change', () => this.requestRender());

    this.frame = 0;
    this.frames = 0;
    this.disposed = false;
    this.resizeObserver = new ResizeObserver(() => this.resize());
    this.resizeObserver.observe(host);
    this.resize();
  }

  requestRender() {
    if (this.frame || this.disposed) return;
    this.frame = requestAnimationFrame(() => {
      this.frame = 0;
      // update() fires 'change' while damping is still moving the camera,
      // which schedules the next frame; at rest the loop stops.
      this.controls.update();
      this.renderer.render(this.scene, this.camera);
      this.frames++;
    });
  }

  resize() {
    const w = Math.max(1, this.host.clientWidth), h = Math.max(1, this.host.clientHeight);
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.setSize(w, h, true);
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
    this.requestRender();
  }

  clear() {
    // Dispose every geometry and material of the previous picture.
    this.content.traverse(obj => {
      if (obj.geometry) obj.geometry.dispose();
      const mats = Array.isArray(obj.material) ? obj.material : obj.material ? [obj.material] : [];
      mats.forEach(m => m.dispose());
    });
    this.content.clear();
  }

  show(result, mode) {
    this.clear();
    if (!result || result.status !== 'OK') { this.requestRender(); return; }
    if (mode === 'volume') this.volume(result.volume_surface);
    else if (mode === 'shapes') this.shapes(result.shapes);
    else this.trajectory(result);
    this.floor.visible = mode !== 'shapes';
    this.requestRender();
  }

  resetView(mode) {
    if (mode === 'shapes') this.camera.position.set(0, 0, 3.7);
    else this.camera.position.set(2.5, 1.8, 2.9);
    this.controls.target.set(0, 0, 0);
    this.controls.update();
    this.requestRender();
  }

  // -- delay-embedding trajectory with the fitted implicit surface ----------
  trajectory(result) {
    const pts = result.embedding?.points || [];
    if (pts.length < 4) return;
    let lim = 0;
    for (const p of pts) for (const v of p) lim = Math.max(lim, Math.abs(v));
    const s = 1.1 / (lim || 1);
    // Axes: x_t -> x, x_{t-tau} -> z, x_{t-2tau} -> y (up).
    const vec = p => new THREE.Vector3(p[0] * s, p[2] * s, p[1] * s);
    const points = pts.map(vec);
    const curve = new THREE.CatmullRomCurve3(points, false, 'centripetal', 0.5);
    const segments = Math.min(2400, points.length * 6);
    const tube = new THREE.TubeGeometry(curve, segments, 0.014, 10, false);
    const colors = new Float32Array(tube.attributes.position.count * 3), c = new THREE.Color();
    const ring = 11;
    for (let i = 0; i <= segments; i++) {
      timeColor(i / segments, c);
      for (let j = 0; j < ring; j++) c.toArray(colors, (i * ring + j) * 3);
    }
    tube.setAttribute('color', new THREE.BufferAttribute(colors, 3));
    this.content.add(new THREE.Mesh(tube, new THREE.MeshStandardMaterial({
      vertexColors: true, roughness: 0.35, metalness: 0.1, emissive: '#0b3140', emissiveIntensity: 0.6})));
    // Soft glow: a wider additive tube around the line.
    const glow = new THREE.TubeGeometry(curve, Math.min(800, segments), 0.045, 8, false);
    this.content.add(new THREE.Mesh(glow, new THREE.MeshBasicMaterial({
      color: '#3fd0c9', transparent: true, opacity: 0.09, blending: THREE.AdditiveBlending, depthWrite: false})));
    // Newest state: a bright bead.
    const head = new THREE.Mesh(new THREE.SphereGeometry(0.05, 24, 16),
      new THREE.MeshStandardMaterial({color: '#ffd166', emissive: '#ffb020', emissiveIntensity: 1.4}));
    head.position.copy(points[points.length - 1]);
    this.content.add(head);
    const halo = new THREE.Mesh(new THREE.SphereGeometry(0.12, 24, 16), new THREE.MeshBasicMaterial({
      color: '#ffd166', transparent: true, opacity: 0.18, blending: THREE.AdditiveBlending, depthWrite: false}));
    halo.position.copy(head.position);
    this.content.add(halo);
    // Point cloud.
    const cloud = new THREE.BufferGeometry().setFromPoints(points);
    const pc = new Float32Array(points.length * 3);
    points.forEach((_, i) => timeColor(i / (points.length - 1), c).toArray(pc, i * 3));
    cloud.setAttribute('color', new THREE.BufferAttribute(pc, 3));
    this.content.add(new THREE.Points(cloud, new THREE.PointsMaterial({
      size: 0.035, vertexColors: true, transparent: true, opacity: 0.85, depthWrite: false})));
    // Fitted implicit surface (zero set of the polynomial), smooth shaded.
    const mesh = result.algebraic?.surface3d?.mesh;
    if (mesh && mesh.vertices?.length && mesh.triangles?.length) {
      const g = new THREE.BufferGeometry();
      const pos = new Float32Array(mesh.vertices.length * 3);
      mesh.vertices.forEach((p, i) => { const v = vec(p); pos[i * 3] = v.x; pos[i * 3 + 1] = v.y; pos[i * 3 + 2] = v.z; });
      g.setAttribute('position', new THREE.BufferAttribute(pos, 3));
      g.setIndex(mesh.triangles.flat());
      g.computeVertexNormals();
      this.content.add(new THREE.Mesh(g, new THREE.MeshPhysicalMaterial({
        color: '#8f7bff', roughness: 0.25, metalness: 0, transmission: 0, clearcoat: 0.6,
        transparent: true, opacity: 0.22, side: THREE.DoubleSide, depthWrite: false})));
      const wire = new THREE.WireframeGeometry(g);
      this.content.add(new THREE.LineSegments(wire, new THREE.LineBasicMaterial({
        color: '#b4a8ff', transparent: true, opacity: 0.07, depthWrite: false})));
    }
  }

  // -- time x price x volume surface coloured by delta -----------------------
  volume(surface) {
    if (!surface || !surface.volume?.length) return;
    const T = surface.time_bins, P = surface.price_bins;
    let vmax = 0;
    for (const row of surface.volume) for (const v of row) vmax = Math.max(vmax, v);
    if (!(vmax > 0)) return;
    const g = new THREE.BufferGeometry();
    const pos = new Float32Array(T * P * 3), col = new Float32Array(T * P * 3), c = new THREE.Color();
    for (let i = 0; i < T; i++) for (let j = 0; j < P; j++) {
      const k = i * P + j, v = surface.volume[i][j];
      pos[k * 3] = (i / Math.max(1, T - 1) - 0.5) * 3;
      pos[k * 3 + 1] = Math.sqrt(v / vmax) * 1.4 - 1.2;
      pos[k * 3 + 2] = (0.5 - j / Math.max(1, P - 1)) * 2.2;
      const d = surface.has_delta && v > 0 ? surface.delta[i][j] / v : 0;
      deltaColor(d, c).toArray(col, k * 3);
    }
    const index = [];
    for (let i = 0; i < T - 1; i++) for (let j = 0; j < P - 1; j++) {
      const a = i * P + j, b = a + P;
      index.push(a, b, a + 1, b, b + 1, a + 1);
    }
    g.setAttribute('position', new THREE.BufferAttribute(pos, 3));
    g.setAttribute('color', new THREE.BufferAttribute(col, 3));
    g.setIndex(index);
    g.computeVertexNormals();
    this.content.add(new THREE.Mesh(g, new THREE.MeshStandardMaterial({
      vertexColors: true, roughness: 0.55, metalness: 0.05, side: THREE.DoubleSide})));
    this.content.add(new THREE.LineSegments(new THREE.WireframeGeometry(g), new THREE.LineBasicMaterial({
      color: '#9fd8ff', transparent: true, opacity: 0.06, depthWrite: false})));
  }

  // -- shapes on the price path (unit square, flat) ----------------------------
  shapes(sh) {
    if (!sh || !sh.path?.length) return;
    // Equal axes: a circle fitted in the unit square must look round.
    const W = 2.4, H = 2.4;
    const at = (x, y, z = 0) => new THREE.Vector3((x - 0.5) * W, (y - 0.5) * H, z);
    const line = (pts, color, opacity = 1, loop = false) => {
      if (pts.length < 2) return;
      const g = new THREE.BufferGeometry().setFromPoints(pts);
      const m = new THREE.LineBasicMaterial({color, transparent: opacity < 1, opacity});
      this.content.add(loop ? new THREE.LineLoop(g, m) : new THREE.Line(g, m));
    };
    const path = sh.path.map(p => at(p[0], p[1]));
    const curve = new THREE.CatmullRomCurve3(path, false, 'centripetal', 0.5);
    this.content.add(new THREE.Mesh(new THREE.TubeGeometry(curve, Math.min(2000, path.length * 4), 0.01, 8, false),
      new THREE.MeshStandardMaterial({color: '#9cc9ff', emissive: '#1d4a7a', emissiveIntensity: 0.7, roughness: 0.4})));
    line((sh.hull?.vertices || []).map(p => at(p[0], p[1], -0.01)), '#2f5878', 0.9, true);
    line((sh.swing_hull?.vertices || []).map(p => at(p[0], p[1], 0.005)), '#55d9c0', 0.7, true);
    if (sh.circle) {
      const {centre: [cx, cy], radius: r} = sh.circle, pts = [];
      for (let k = 0; k <= 128; k++) { const t = 2 * Math.PI * k / 128; pts.push(at(cx + r * Math.cos(t), cy + r * Math.sin(t), 0.01)); }
      line(pts, '#f2a84b', 0.75);
    }
    line((sh.ellipse_polyline || []).map(p => at(p[0], p[1], 0.012)), '#c49bff', 0.8);
    for (const [fit, color] of [[sh.support, '#3fe0b0'], [sh.resistance, '#ff6b7d']]) {
      if (fit) line([at(0, fit.intercept, 0.02), at(1, fit.slope + fit.intercept, 0.02)], color, 0.95);
    }
    for (const l of (sh.pencil?.lines || []).slice(0, 3)) {
      const [x1, y1] = l.from, [x2, y2] = l.to;
      line([at(x1, y1, 0.015), at(1, y2 + l.slope * (1 - x2), 0.015)], '#ffd166', 0.35);
    }
    const bead = (p, color) => {
      const m = new THREE.Mesh(new THREE.SphereGeometry(0.03, 16, 12),
        new THREE.MeshStandardMaterial({color, emissive: color, emissiveIntensity: 0.6}));
      m.position.copy(at(p.x, p.y, 0.03));
      this.content.add(m);
    };
    for (const s of sh.swings || []) bead(s, s.kind === 'high' ? '#ff9f6b' : '#6bb8ff');
  }

  dispose() {
    this.disposed = true;
    if (this.frame) cancelAnimationFrame(this.frame);
    this.resizeObserver.disconnect();
    this.clear();
    this.scene.traverse(obj => {
      if (obj.geometry) obj.geometry.dispose();
      if (obj.material) obj.material.dispose();
    });
    this.controls.dispose();
    this.renderer.dispose();
    this.renderer.domElement.remove();
  }
}

const fmt = (v, d = 3) => v == null || !Number.isFinite(Number(v)) ? '—' : Number(v).toFixed(d);

export function summaryText(view) {
  const r = view?.result;
  if (!r) return view?.state === 'NOT_CONFIGURED' ? 'Grid не настроен' : 'Нет результата';
  const when = new Date(r.end_ms).toISOString().slice(0, 16).replace('T', ' ') + ' UTC';
  const head = 'ИССЛЕДОВАНИЕ / ДИАГНОСТИКА · не влияет на торговлю, симуляцию и готовность\n' +
    'окно до ' + when + ' · ' + (r.window?.points ?? '—') + ' мин' +
    (r.window?.filled_minutes ? ' · заполнено пропусков: ' + r.window.filled_minutes : '') +
    ' · ' + (view.source === 'MATH_BACKGROUND_CACHE' ? 'из фонового кэша Math' : 'посчитано Math') + '\n';
  if (r.status !== 'OK') return head + ({INSUFFICIENT_DATA: 'Недостаточно минут в окне', FLAT_WINDOW: 'Цена в окне не менялась'}[r.status] || r.status);
  const e = r.embedding, c = r.algebraic?.curve2d, sf = r.algebraic?.surface3d, ss = r.ssa, sh = r.shapes, tp = r.topology;
  const lines = [head,
    'Вложение Такенса: τ = ' + e.tau + ' мин (' + e.tau_method + '), размерность FNN = ' + (e.dimension ?? '—') +
      ' [' + (e.fnn_fractions || []).map(v => fmt(v, 2)).join(' ') + ']',
    c?.degree ? 'Кривая в плоскости (x_t, x_t−τ): степень ' + c.degree + ' (выбрана по отложенным точкам), Sampson RMS ' +
      fmt(c.sampson_rms) + ', ранг ' + c.numerical_rank + '/' + c.singular_values.length : 'Кривая: ' + (c?.status || '—'),
    sf?.degree ? 'Поверхность в 3D: степень ' + sf.degree + ', Sampson RMS ' + fmt(sf.sampson_rms) + ', треугольников ' +
      (sf.mesh?.triangles?.length ?? 0) : 'Поверхность: ' + (sf?.status || '—'),
    'SSA (L = ' + ss.embedding_window + '): ранг по разрыву ' + ss.rank_gap + ', 90 % энергии — ' + ss.rank_energy.energy_90 +
      ', 99 % — ' + ss.rank_energy.energy_99 + (ss.recurrence ? ', ЛРС невязка ' + fmt(ss.recurrence.insample_residual_rel) +
      ' / отложенная ' + fmt(ss.recurrence.holdout_residual_rel) : ''),
  ];
  if (sh && !sh.status) lines.push('Фигуры на цене: свингов ' + sh.swings.length + (sh.circle ? ', окружность R = ' + fmt(sh.circle.radius) +
    ' (невязка ' + fmt(sh.circle.residual_rel) + ', дуга ' + fmt(sh.circle.arc_degrees, 0) + '°)' : '') +
    (sh.conic ? ', коника: ' + sh.conic.type : '') + (sh.support ? ', поддержка R² ' + fmt(sh.support.r2, 2) : '') +
    (sh.resistance ? ', сопротивление R² ' + fmt(sh.resistance.r2, 2) : ''));
  if (tp) lines.push('Топология (Rips, ' + tp.landmarks + ' опорных точек): циклов H1 ' + tp.h1_count +
    ', самый устойчивый ' + fmt(tp.h1_max_persistence_rel, 2) + ' диаметра');
  return lines.join('\n');
}
