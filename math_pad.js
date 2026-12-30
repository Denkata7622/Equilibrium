/* ═══════════════════════════════════════════════════════════════
   math_pad.js — GeoGebra-подобна графика + математически вход
   за Scratchpad. Зависи от math_engine.js и (по избор) KaTeX.
   ═══════════════════════════════════════════════════════════════ */
(function () {
  'use strict';

  const E = window.MathEngine;
  if (!E) return;

  const COLORS = [
    '#2563eb', '#dc2626', '#059669', '#d97706',
    '#7c3aed', '#0891b2', '#be185d', '#4d7c0f',
  ];

  const SUB = ['₀', '₁', '₂', '₃', '₄', '₅', '₆', '₇', '₈', '₉'];
  function subNum(n) {
    return String(n).split('').map(d => SUB[+d] || d).join('');
  }

  // f₁ може да се напише и като f_1 или f1 — и трите водят до същата функция.
  function labelVariants(label) {
    const raw = String(label || '');
    const out = [raw];
    const under = raw.replace(/[₀-₉]/g, d => '_' + SUB.indexOf(d));
    if (!out.includes(under)) out.push(under);
    const plain = under.replace(/_/g, '');
    if (plain && !out.includes(plain)) out.push(plain);
    return out;
  }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function fmt(n, digits = 4) {
    if (!Number.isFinite(n)) return '—';
    if (Math.abs(n) < 1e-10) return '0';
    return Number(n.toPrecision(digits)).toString();
  }

  function hexToRgb(hex) {
    const m = /^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(String(hex || ''));
    return m ? [parseInt(m[1], 16), parseInt(m[2], 16), parseInt(m[3], 16)] : null;
  }

  function toast(msg, icon) {
    try {
      if (window.Utils && typeof Utils.toast === 'function') Utils.toast(msg, icon || 'sigma');
    } catch (e) {}
  }

  function pointsLiteral(s) {
    const raw = String(s || '').trim();
    if (raw.length < 3 || raw[0] !== '(' || raw[raw.length - 1] !== ')') return null;
    let depth = 0;
    for (let i = 0; i < raw.length; i++) {
      if (raw[i] === '(') depth++;
      else if (raw[i] === ')') {
        depth--;
        if (depth === 0 && i !== raw.length - 1) return null;
      }
    }
    if (depth !== 0) return null;
    const inner = raw.slice(1, -1);
    const parts = [];
    let cur = '', d = 0;
    for (let i = 0; i < inner.length; i++) {
      const c = inner[i];
      if (c === '(') d++;
      if (c === ')') d--;
      if (c === ',' && d === 0) { parts.push(cur); cur = ''; continue; }
      cur += c;
    }
    parts.push(cur);
    if (parts.length !== 2) return null;
    return [parts[0].trim(), parts[1].trim()];
  }

  function niceStep(raw) {
    if (!Number.isFinite(raw) || raw <= 0) return 1;
    const pow = Math.pow(10, Math.floor(Math.log10(raw)));
    const f = raw / pow;
    return (f < 1.5 ? 1 : f < 3 ? 2 : f < 7 ? 5 : 10) * pow;
  }

  const MathPad = {
    inited: false,
    active: false,
    input: null,
    preview: null,
    errorEl: null,
    exprList: null,
    paramList: null,
    canvas: null,
    ctx: null,
    wrap: null,
    readout: null,
    exprs: [],
    params: {},
    nextId: 1,
    view: { cx: 0, cy: 0, scale: 40 },
    size: { w: 0, h: 0 },
    dpr: 1,
    showGrid: true,
    showRoots: true,
    dragging: false,
    dragLast: null,
    pointer: { inside: false, sx: 0, sy: 0 },
    _raf: null,
    _ro: null,
    _viewReady: false,

    /* ── setup ── */
    init() {
      if (this.inited) return;
      this.input = document.getElementById('graphInput');
      this.preview = document.getElementById('graphPreview');
      this.errorEl = document.getElementById('graphError');
      this.exprList = document.getElementById('graphExprList');
      this.paramList = document.getElementById('graphParamList');
      this.canvas = document.getElementById('scratchGraphCanvas');
      this.wrap = document.getElementById('graphCanvasWrap');
      this.readout = document.getElementById('graphReadout');
      if (!this.input || !this.canvas || !this.wrap) return;

      this.ctx = this.canvas.getContext('2d');
      this._drawReadout();

      this.input.addEventListener('input', () => this.updatePreview());
      this.input.addEventListener('keydown', e => {
        if (e.key === 'Enter') {
          e.preventDefault();
          this.addExpression();
        }
      });

      this.canvas.addEventListener('wheel', e => {
        e.preventDefault();
        const r = this.canvas.getBoundingClientRect();
        const factor = e.deltaY < 0 ? 1.14 : 1 / 1.14;
        this.zoomAt(factor, e.clientX - r.left, e.clientY - r.top);
      }, { passive: false });

      this.canvas.addEventListener('pointerdown', e => {
        if (e.pointerType === 'mouse' && e.button !== 0) return;
        this.dragging = true;
        this.dragLast = { x: e.clientX, y: e.clientY };
        try { this.canvas.setPointerCapture(e.pointerId); } catch (err) {}
        this.canvas.style.cursor = 'grabbing';
      });

      this.canvas.addEventListener('pointermove', e => {
        const r = this.canvas.getBoundingClientRect();
        this.pointer = { inside: true, sx: e.clientX - r.left, sy: e.clientY - r.top };
        if (this.dragging && this.dragLast) {
          const dx = e.clientX - this.dragLast.x;
          const dy = e.clientY - this.dragLast.y;
          this.dragLast = { x: e.clientX, y: e.clientY };
          this.view.cx -= dx / this.view.scale;
          this.view.cy += dy / this.view.scale;
        }
        this.scheduleDraw();
      });

      const endDrag = e => {
        this.dragging = false;
        this.dragLast = null;
        if (this.canvas) this.canvas.style.cursor = 'grab';
        if (e && e.pointerId != null) {
          try { this.canvas.releasePointerCapture(e.pointerId); } catch (err) {}
        }
      };
      this.canvas.addEventListener('pointerup', endDrag);
      this.canvas.addEventListener('pointercancel', endDrag);
      this.canvas.addEventListener('pointerleave', () => {
        this.pointer.inside = false;
        this.scheduleDraw();
        this._drawReadout();
      });
      this.canvas.addEventListener('dblclick', () => this.fitView());

      if (window.ResizeObserver) {
        this._ro = new ResizeObserver(() => {
          if (this.active) this.resize();
        });
        this._ro.observe(this.wrap);
      }
      window.addEventListener('resize', () => {
        if (this.active) this.resize();
      });

      this.inited = true;
      this.renderExprList();
      this.renderParams();
      this.updatePreview();
    },

    activate() {
      this.init();
      this.active = true;
      this.canvas && (this.canvas.style.cursor = 'grab');
      requestAnimationFrame(() => {
        this.resize();
        setTimeout(() => this.resize(), 60);
      });
      setTimeout(() => {
        if (this.active && this.input) {
          try { this.input.focus(); } catch (e) {}
        }
      }, 60);
      this._syncButtons();
    },

    deactivate() {
      this.active = false;
      this.dragging = false;
      this.dragLast = null;
      if (this.input && document.activeElement === this.input) {
        try { this.input.blur(); } catch (e) {}
      }
      if (this._raf) {
        cancelAnimationFrame(this._raf);
        this._raf = null;
      }
    },

    resize() {
      if (!this.canvas || !this.wrap) return;
      const rw = this.wrap.clientWidth;
      const rh = this.wrap.clientHeight;
      if (rw <= 0 || rh <= 0) return;
      this.dpr = window.devicePixelRatio || 1;
      this.size = { w: rw, h: rh };
      const pw = Math.max(1, Math.round(rw * this.dpr));
      const ph = Math.max(1, Math.round(rh * this.dpr));
      this.canvas.style.width = rw + 'px';
      this.canvas.style.height = rh + 'px';
      if (this.canvas.width !== pw || this.canvas.height !== ph) {
        this.canvas.width = pw;
        this.canvas.height = ph;
      }
      this.ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      if (!this._viewReady) {
        this._viewReady = true;
        this.view = { cx: 0, cy: 0, scale: Math.max(12, Math.min(rw, rh) / 20) };
      }
      this.draw();
    },

    /* ── parsing ── */
    _tempEnv() {
      const env = {};
      Object.keys(this.params).forEach(k => { env[k] = this.params[k].value; });
      return this._withFunctions(env);
    },

    // Дефинираните f(x), g(x)… стават callable стойности в средата.
    // Така f(2), f(g(x)) и g(x)=f(x)+1 работят без отделен CAS.
    _withFunctions(env) {
      const stack = [];
      const wrappers = {};
      for (const ex of this.exprs) {
        if (ex.kind !== 'function' || !ex.label) continue;
        const label = ex.label;
        const ast = ex.ast;
        const fn = (...args) => {
          if (stack.length > 80) return NaN;
          stack.push(label);
          try {
            return E.evaluate(ast, Object.assign({}, env, wrappers, { x: args[0] }));
          } finally {
            stack.pop();
          }
        };
        labelVariants(label).forEach(name => { wrappers[name] = fn; });
      }
      return Object.assign({}, env, wrappers);
    },

    _parseOptions(extraLabel) {
      const functions = new Set();
      for (const ex of this.exprs) {
        if (ex.kind === 'function' && ex.label) {
          labelVariants(ex.label).forEach(name => functions.add(name));
        }
      }
      if (extraLabel) labelVariants(extraLabel).forEach(name => functions.add(name));
      return { functions, variables: new Set(Object.keys(this.params)) };
    },

    _parse(text, extraLabel) {
      return E.parse(text, this._parseOptions(extraLabel));
    },

    _functionNames(extraLabel) {
      const defined = new Set();
      for (const ex of this.exprs) {
        if (ex.kind === 'function' && ex.label) {
          labelVariants(ex.label).forEach(name => defined.add(name));
        }
      }
      if (extraLabel) labelVariants(extraLabel).forEach(name => defined.add(name));
      return defined;
    },

    _missingFunctions(ast, extraLabel) {
      const defined = this._functionNames(extraLabel);
      return E.getFunctionNames(ast).filter(name =>
        !Object.prototype.hasOwnProperty.call(E.FUNCTIONS, name) && !defined.has(name)
      );
    },

    _hasVar(ast, name) {
      return E.getVariables(ast).includes(name);
    },

    _nextAutoLabel(prefix, count, kind) {
      let n = count + 1;
      let label = prefix + subNum(n);
      while (this.exprs.some(ex => {
        if (ex.kind !== kind || !ex.label) return false;
        const existing = labelVariants(ex.label);
        return labelVariants(label).some(v => existing.includes(v));
      })) {
        n++;
        label = prefix + subNum(n);
      }
      return label;
    },

    _unknowns(ast, allowX, allowY, extraLabel) {
      const vars = E.getVariables(ast);
      const unknown = [];
      for (const name of vars) {
        if (name === 'x') {
          if (!allowX) throw new Error('Тук не може да има x — въведи число или параметър');
          continue;
        }
        if (name === 'y') {
          if (!allowY) {
            throw new Error('Функция може да зависи само от x. За крива с y използвай уравнение, напр. x^2 + y^2 = 25');
          }
          continue;
        }
        if (Object.prototype.hasOwnProperty.call(this.params, name)) continue;
        if (name.length > 1) {
          throw new Error(`Непозната променлива „${name}“. Дефинирай я като параметър (напр. ${name}=2)`);
        }
        unknown.push(name);
      }
      return Array.from(new Set(unknown));
    },

    _functionAnalysis(ast, rhs, label, extraLabel) {
      if (this._hasVar(ast, 'y')) {
        throw new Error('Функция може да зависи само от x. За крива с y използвай уравнение, напр. x^2 + y^2 = 25');
      }
      const unknown = this._unknowns(ast, true, false, extraLabel);
      return {
        kind: 'function',
        ast,
        label,
        raw: rhs,
        latex: E.toLatex(ast),
        unknown,
        missingFunctions: this._missingFunctions(ast, extraLabel),
      };
    },

    _verticalAnalysis(ast, rhs) {
      const unknown = this._unknowns(ast, false, false);
      const missing = this._missingFunctions(ast);
      if (missing.length) throw new Error(`Дефинирай първо ${missing[0]}(x)=…`);
      return {
        kind: 'vertical',
        ast,
        label: 'x',
        raw: rhs,
        latex: E.toLatex(ast),
        unknown,
        missingFunctions: [],
      };
    },

    _pointAnalysis(text, label) {
      const parts = pointsLiteral(text);
      if (!parts) throw new Error('Точката се пише като (1, 2) или A=(1, 2)');
      const ax = this._parse(parts[0]);
      const ay = this._parse(parts[1]);
      const missing = Array.from(new Set([
        ...this._missingFunctions(ax),
        ...this._missingFunctions(ay),
      ]));
      if (missing.length) throw new Error(`Дефинирай първо ${missing[0]}(x)=…`);
      const unknown = Array.from(new Set([
        ...this._unknowns(ax, false, false),
        ...this._unknowns(ay, false, false),
      ]));
      return {
        kind: 'point',
        ast: ax,
        yAst: ay,
        label,
        raw: text,
        latex: `\\left(${E.toLatex(ax)},\\ ${E.toLatex(ay)}\\right)`,
        unknown,
        missingFunctions: [],
      };
    },

    _paramAnalysis(label, ast, rhs) {
      const missing = this._missingFunctions(ast);
      if (missing.length) throw new Error(`Дефинирай първо ${missing[0]}(x)=…`);
      const unknown = this._unknowns(ast, false, false).filter(n => n !== label);
      return {
        kind: 'param',
        ast,
        label,
        raw: rhs,
        latex: E.toLatex(ast),
        unknown,
        missingFunctions: [],
      };
    },

    // Уравнение/неравенство с две променливи: x^2 + y^2 = 25, y > x^2, x<2…
    // Кривата се рисува по контур (marching squares), а неравенствата и
    // се оцветяват като област.
    _implicitAnalysis(ast, raw) {
      const vars = E.getVariables(ast);
      if (!vars.includes('x') && !vars.includes('y')) {
        throw new Error('Уравнението/неравенството трябва да съдържа x или y, за да се начертае');
      }
      const unknown = this._unknowns(ast, true, true);
      return {
        kind: 'implicit',
        ast,
        lhsAst: ast.left,
        rhsAst: ast.right,
        relation: ast.op,
        raw,
        latex: E.toLatex(ast),
        unknown,
        missingFunctions: this._missingFunctions(ast),
        variables: vars,
      };
    },

    _analyze(raw) {
      const text = String(raw == null ? '' : raw).trim();
      if (!text) throw new Error('Напиши израз, например x^2 - 3x + 2');

      const plainPoint = pointsLiteral(text);
      if (plainPoint) return this._pointAnalysis(text, null);

      const pointEq = /^([A-Za-z_\u0370-\u03FF][A-Za-z0-9_\u0370-\u03FF]*)\s*=\s*(\([\s\S]*\))$/.exec(text);
      if (pointEq && pointsLiteral(pointEq[2])) {
        return this._pointAnalysis(pointEq[2], pointEq[1]);
      }

      // f(x) = ... е дефиниция на функция, а не f · x = ...
      const defMatch = /^([A-Za-z_\u0370-\u03FF][A-Za-z0-9_\u0370-\u03FF]*)\s*\(\s*x\s*\)\s*=(?!=)([\s\S]*)$/.exec(text);
      let extraLabel = null;
      if (defMatch && !/[=<>]/.test(defMatch[2])) extraLabel = defMatch[1];

      let ast;
      try {
        ast = this._parse(text, extraLabel);
      } catch (e) {
        throw new Error(e.message || String(e));
      }

      if (ast.type !== 'relation') {
        return this._functionAnalysis(ast, text, null, null);
      }

      if ((ast.left && ast.left.type === 'relation') ||
          (ast.right && ast.right.type === 'relation')) {
        throw new Error('Използвай само една връзка — „=“, „<“, „>“, „≤“ или „≥“');
      }

      const lhs = ast.left;
      const rhs = ast.right;
      const eq = text.indexOf('=');
      const rhsRaw = eq >= 0 ? text.slice(eq + 1).trim() : text;

      if (ast.op !== '=') {
        return this._implicitAnalysis(ast, text);
      }

      // f(x) = ... → именована функция.
      if (lhs.type === 'call' && lhs.args && lhs.args.length === 1 &&
          lhs.args[0].type === 'var' && lhs.args[0].name === 'x') {
        const label = lhs.name;
        if (Object.prototype.hasOwnProperty.call(E.FUNCTIONS, label) ||
            Object.prototype.hasOwnProperty.call(E.CONSTANTS, label)) {
          throw new Error(`„${label}“ е запазено име и не може да се предефинира`);
        }
        return this._functionAnalysis(rhs, rhsRaw, label, label);
      }

      if (lhs.type === 'var' && lhs.name === 'x') {
        if (this._hasVar(rhs, 'x') || this._hasVar(rhs, 'y')) {
          return this._implicitAnalysis(ast, text);
        }
        return this._verticalAnalysis(rhs, rhsRaw);
      }

      if (lhs.type === 'var' && lhs.name === 'y') {
        if (this._hasVar(rhs, 'y')) return this._implicitAnalysis(ast, text);
        return this._functionAnalysis(rhs, rhsRaw, null, null);
      }

      if (lhs.type === 'var' && /^[A-Za-z_\u0370-\u03FF][A-Za-z0-9_\u0370-\u03FF]*$/.test(lhs.name)) {
        const label = lhs.name;
        if (this._hasVar(rhs, 'y')) return this._implicitAnalysis(ast, text);
        if (this._hasVar(rhs, 'x')) {
          if (Object.prototype.hasOwnProperty.call(E.FUNCTIONS, label) ||
              Object.prototype.hasOwnProperty.call(E.CONSTANTS, label)) {
            throw new Error(`„${label}“ е запазено име и не може да е име на функция`);
          }
          return this._functionAnalysis(rhs, rhsRaw, label, label);
        }
        if (Object.prototype.hasOwnProperty.call(E.FUNCTIONS, label) ||
            Object.prototype.hasOwnProperty.call(E.CONSTANTS, label)) {
          throw new Error(`„${label}“ е запазено име и не може да е параметър`);
        }
        return this._paramAnalysis(label, rhs, rhsRaw);
      }

      return this._implicitAnalysis(ast, text);
    },

    previewLatex(parsed) {
      if (parsed.kind === 'function') {
        return (parsed.label ? `${parsed.label}(x)` : 'y') + ' = ' + parsed.latex;
      }
      if (parsed.kind === 'vertical') return 'x = ' + parsed.latex;
      if (parsed.kind === 'point') {
        return (parsed.label ? parsed.label + ' = ' : '') + parsed.latex;
      }
      if (parsed.kind === 'param') return parsed.label + ' = ' + parsed.latex;
      return parsed.latex;
    },

    _renderLatex(el, latex) {
      if (!el) return;
      if (window.katex && typeof window.katex.render === 'function') {
        try {
          window.katex.render(latex, el, { throwOnError: false, displayMode: false });
          return;
        } catch (e) {}
      }
      el.textContent = latex;
    },

    updatePreview() {
      if (!this.input) return;
      const raw = this.input.value.trim();
      if (this.errorEl) this.errorEl.textContent = '';
      if (!raw) {
        if (this.preview) this.preview.innerHTML = '<span class="graph-preview-hint">Напиши израз и виж как изглежда като математика</span>';
        return;
      }
      try {
        const parsed = this._analyze(raw);
        this._renderLatex(this.preview, this.previewLatex(parsed));
        if (this.errorEl) {
          const notes = [];
          if (parsed.missingFunctions && parsed.missingFunctions.length) {
            notes.push('Още няма дефиниция за ' +
              parsed.missingFunctions.map(n => n + '(x)').join(', ') +
              '. Добави ' + parsed.missingFunctions[0] + '(x)=… и всичко ще се появи.');
          }
          if (parsed.unknown.length) {
            notes.push('Ще създам параметър' + (parsed.unknown.length > 1 ? 'и' : '') +
              ': ' + parsed.unknown.join(', ') + ' = 1. После можеш да ги движиш с плъзгачите.');
          }
          this.errorEl.textContent = notes.join(' ');
        }
      } catch (e) {
        if (this.preview) this.preview.textContent = raw;
        if (this.errorEl) this.errorEl.textContent = e.message || String(e);
      }
    },

    /* ── parameters ── */
    _ensureParam(name, value) {
      if (!Object.prototype.hasOwnProperty.call(this.params, name)) {
        const v = Number.isFinite(value) ? value : 1;
        this.params[name] = {
          value: v,
          min: Math.min(-5, Math.floor(v) - 5),
          max: Math.max(5, Math.ceil(v) + 5),
        };
        return true;
      }
      if (Number.isFinite(value)) {
        this.params[name].value = value;
        this.params[name].min = Math.min(this.params[name].min, Math.floor(value) - 1);
        this.params[name].max = Math.max(this.params[name].max, Math.ceil(value) + 1);
      }
      return false;
    },

    setParam(name, value) {
      const p = this.params[name];
      if (!p) return;
      const v = Number(value);
      if (!Number.isFinite(v)) return;
      p.value = v;
      p.min = Math.min(p.min, Math.floor(v) - 1);
      p.max = Math.max(p.max, Math.ceil(v) + 1);
      const range = document.getElementById('graph-param-range-' + name);
      const num = document.getElementById('graph-param-num-' + name);
      if (range) {
        range.min = p.min;
        range.max = p.max;
        if (document.activeElement !== range) range.value = v;
      }
      if (num && document.activeElement !== num) num.value = fmt(v, 8);
      this.scheduleDraw();
    },

    removeParam(name) {
      if (!Object.prototype.hasOwnProperty.call(this.params, name)) return;
      const used = this.exprs.some(ex => ex.variables.includes(name));
      if (used) {
        toast(`Параметърът „${name}“ се използва. Премахни първо израза.`, 'alert-circle');
        return;
      }
      delete this.params[name];
      this.renderParams();
      this.scheduleDraw();
    },

    renderParams() {
      if (!this.paramList) return;
      const names = Object.keys(this.params);
      if (!names.length) {
        this.paramList.innerHTML = '<div class="graph-empty">Няма параметри. Добави <code>a=2</code> и после <code>a x^2</code>.</div>';
        return;
      }
      this.paramList.innerHTML = names.map(name => {
        const p = this.params[name];
        return `<div class="graph-param">
          <span class="graph-param-name">${esc(name)}</span>
          <input type="range" id="graph-param-range-${esc(name)}" min="${p.min}" max="${p.max}" value="${p.value}" step="any"
                 oninput="MathPad.setParam('${esc(name)}', this.value)">
          <input type="number" id="graph-param-num-${esc(name)}" value="${fmt(p.value, 8)}" step="0.1"
                 oninput="MathPad.setParam('${esc(name)}', this.value)">
          <button type="button" class="graph-param-x" title="Премахни параметъра"
                  onclick="MathPad.removeParam('${esc(name)}')">×</button>
        </div>`;
      }).join('');
    },

    /* ── expressions ── */
    addExpression() {
      if (!this.input) return;
      const raw = this.input.value.trim();
      if (!raw) {
        this.input.focus();
        return;
      }

      let parsed;
      try {
        parsed = this._analyze(raw);
      } catch (e) {
        if (this.errorEl) this.errorEl.textContent = e.message || String(e);
        return;
      }

      const tempEnv = this._tempEnv();
      parsed.unknown.forEach(n => { tempEnv[n] = 1; });

      try {
        if (parsed.kind === 'param') {
          const value = E.evaluate(parsed.ast, tempEnv);
          if (!Number.isFinite(value)) throw new Error('Стойността на параметъра не е крайно число');
          parsed.unknown.forEach(n => this._ensureParam(n, 1));
          const created = this._ensureParam(parsed.label, value);
          toast(`Параметър ${parsed.label} = ${fmt(value)}` + (created ? '' : ' (обновен)'), 'sliders-horizontal');
          this.renderParams();
        } else {
          let ast1 = parsed.ast, ast2 = parsed.yAst || null;
          const variables = E.getVariables(ast1).concat(ast2 ? E.getVariables(ast2) : []);
          if (parsed.kind === 'vertical') {
            const value = E.evaluate(ast1, tempEnv);
            if (!Number.isFinite(value)) throw new Error('Вертикалата трябва да е крайно число');
            parsed.value = value;
          }
          if (parsed.kind === 'point') {
            const x = E.evaluate(ast1, tempEnv);
            const y = E.evaluate(ast2, tempEnv);
            if (!Number.isFinite(x) || !Number.isFinite(y)) throw new Error('Координатите на точката трябва да са крайни числа');
            parsed.x = x;
            parsed.y = y;
          }
          parsed.unknown.forEach(n => this._ensureParam(n, 1));

          const functionCount = this.exprs.filter(e => e.kind === 'function').length;
          const pointCount = this.exprs.filter(e => e.kind === 'point').length;
          let label = parsed.label;
          if (parsed.kind === 'function' && !label) {
            label = this._nextAutoLabel('f', functionCount, 'function');
          }
          if (parsed.kind === 'point' && !label) {
            label = this._nextAutoLabel('P', pointCount, 'point');
          }
          if (parsed.kind === 'vertical') label = 'x';
          if (parsed.kind === 'implicit') label = null;

          // f(x)=... предефинира съществуващата f, вместо да трупа дубликати.
          const existing = parsed.kind === 'function' && label
            ? this.exprs.find(e => e.kind === 'function' && e.label === label)
            : null;

          const expr = {
            id: existing ? existing.id : this.nextId++,
            kind: parsed.kind,
            ast: ast1,
            yAst: ast2,
            lhsAst: parsed.lhsAst || null,
            rhsAst: parsed.rhsAst || null,
            relation: parsed.relation || null,
            raw: parsed.raw,
            label,
            latex: parsed.latex,
            variables: Array.from(new Set(variables)),
            unknown: parsed.unknown.slice(),
            missingFunctions: (parsed.missingFunctions || []).slice(),
            value: parsed.value,
            x: parsed.x,
            y: parsed.y,
            visible: true,
            color: existing ? existing.color : COLORS[this.exprs.length % COLORS.length],
          };

          let isNew = true;
          if (existing) {
            this.exprs[this.exprs.indexOf(existing)] = expr;
            isNew = false;
          } else {
            this.exprs.push(expr);
          }

          this._refreshMissing();
          this.renderExprList();
          this.renderParams();
          if (isNew && this.exprs.length === 1) this.fitView();
          else this.scheduleDraw();
        }
      } catch (e) {
        if (this.errorEl) this.errorEl.textContent = e.message || String(e);
        return;
      }

      this.input.value = '';
      this.updatePreview();
      this.input.focus();
    },

    // След добавяне/изтриване на функция преизчислява кои изрази чакат
    // дефиниция. Така g(x)=f(x)+1 се „събужда“, когато f бъде добавена.
    _refreshMissing() {
      for (const ex of this.exprs) {
        if (!ex.ast) continue;
        const self = ex.kind === 'function' ? ex.label : null;
        ex.missingFunctions = this._missingFunctions(ex.ast, self);
      }
    },

    removeExpr(id) {
      this.exprs = this.exprs.filter(ex => ex.id !== id);
      this._refreshMissing();
      this.renderExprList();
      this.scheduleDraw();
      this.updatePreview();
    },

    toggleExpr(id) {
      const ex = this.exprs.find(e => e.id === id);
      if (!ex) return;
      ex.visible = !ex.visible;
      this.renderExprList();
      this.scheduleDraw();
    },

    renderExprList() {
      if (!this.exprList) return;
      if (!this.exprs.length) {
        this.exprList.innerHTML = '<div class="graph-empty">Все още няма изрази. Добави функция, точка, вертикала или крива.</div>';
        return;
      }
      this.exprList.innerHTML = this.exprs.map(ex => {
        const kindText = ex.kind === 'function' ? 'функция'
          : ex.kind === 'point' ? 'точка'
            : ex.kind === 'implicit' ? (ex.relation === '=' ? 'крива' : 'неравенство')
              : 'вертикала';
        const body = ex.kind === 'function'
          ? `${ex.label}(x) = ${ex.latex}`
          : ex.kind === 'point'
            ? `${ex.label} = ${ex.latex}`
            : ex.kind === 'implicit'
              ? ex.latex
              : `x = ${ex.latex}`;
        const waiting = ex.missingFunctions && ex.missingFunctions.length
          ? ' · чака ' + esc(ex.missingFunctions.map(n => n + '(x)').join(', '))
          : '';
        return `<div class="graph-expr${ex.visible ? '' : ' off'}">
          <button type="button" class="graph-expr-color" style="background:${ex.color}" title="Покажи/скрий"
                  onclick="MathPad.toggleExpr(${ex.id})"></button>
          <div class="graph-expr-body">
            <div class="graph-expr-latex" data-latex="${esc(body)}"></div>
            <div class="graph-expr-meta">${kindText}${ex.raw ? ' · ' + esc(ex.raw) : ''}${waiting}</div>
          </div>
          <button type="button" class="graph-expr-x" title="Премахни" onclick="MathPad.removeExpr(${ex.id})">×</button>
        </div>`;
      }).join('');
      this.exprList.querySelectorAll('.graph-expr-latex').forEach(el => {
        this._renderLatex(el, el.dataset.latex);
      });
    },

    insertToken(token, back) {
      if (!this.input) return;
      const start = this.input.selectionStart == null ? this.input.value.length : this.input.selectionStart;
      const end = this.input.selectionEnd == null ? start : this.input.selectionEnd;
      const v = this.input.value;
      this.input.value = v.slice(0, start) + token + v.slice(end);
      const cursor = start + token.length - (back || 0);
      this.input.focus();
      try { this.input.setSelectionRange(cursor, cursor); } catch (e) {}
      this.updatePreview();
    },

    useExample(text) {
      if (!this.input) return;
      this.input.value = String(text || '');
      this.updatePreview();
      this.input.focus();
      try { this.input.setSelectionRange(this.input.value.length, this.input.value.length); } catch (e) {}
    },

    clearAll() {
      if (!this.exprs.length && !Object.keys(this.params).length) return;
      if (!confirm('Да изчистя ли всички изрази и параметри?')) return;
      this.exprs = [];
      this.params = {};
      this.renderExprList();
      this.renderParams();
      this.scheduleDraw();
      this.updatePreview();
    },

    /* ── viewport ── */
    _bounds() {
      const { w, h } = this.size;
      const s = this.view.scale;
      return {
        xmin: this.view.cx - w / (2 * s),
        xmax: this.view.cx + w / (2 * s),
        ymin: this.view.cy - h / (2 * s),
        ymax: this.view.cy + h / (2 * s),
      };
    },

    resetView() {
      const { w, h } = this.size;
      this.view = { cx: 0, cy: 0, scale: Math.max(12, Math.min(w, h) / 20) };
      this._viewReady = true;
      this.scheduleDraw();
    },

    zoom(factor) {
      this.zoomAt(factor, this.size.w / 2, this.size.h / 2);
    },

    zoomAt(factor, sx, sy) {
      const { w, h } = this.size;
      const old = this.view.scale;
      const next = Math.max(1e-4, Math.min(1e6, old * factor));
      const wx = this.view.cx + (sx - w / 2) / old;
      const wy = this.view.cy - (sy - h / 2) / old;
      this.view.scale = next;
      this.view.cx = wx - (sx - w / 2) / next;
      this.view.cy = wy + (sy - h / 2) / next;
      this.scheduleDraw();
    },

    fitView() {
      if (!this.size.w) return;
      const funcs = this.exprs.filter(e => e.visible && e.kind === 'function');
      if (!funcs.length) {
        this.resetView();
        return;
      }
      const env = this._tempEnv();
      const samples = [];
      for (let i = 0; i <= 500; i++) {
        const x = -10 + i * 20 / 500;
        for (const ex of funcs) {
          const y = E.evaluate(ex.ast, Object.assign({}, env, { x }));
          if (Number.isFinite(y) && Math.abs(y) < 1e5) samples.push(y);
        }
      }
      if (samples.length < 10) {
        this.resetView();
        return;
      }
      samples.sort((a, b) => a - b);
      const lo = samples[Math.floor(samples.length * 0.05)];
      const hi = samples[Math.floor(samples.length * 0.95)];
      const pad = Math.max((hi - lo) * 0.12, 0.5);
      const ymin = lo - pad;
      const ymax = hi + pad;
      const xmin = -10, xmax = 10;
      const scale = Math.min(
        this.size.w / (xmax - xmin),
        this.size.h / (ymax - ymin)
      ) * 0.9;
      this.view = { cx: 0, cy: (ymin + ymax) / 2, scale: Math.max(1e-3, scale) };
      this.scheduleDraw();
    },

    /* ── roots ── */
    _roots(ex) {
      if (ex.kind !== 'function' || !ex.visible) return [];
      const b = this._bounds();
      const env = this._tempEnv();
      const f = x => E.evaluate(ex.ast, Object.assign({}, env, { x }));
      const N = 420;
      const roots = [];
      let px = b.xmin;
      let py = f(px);
      for (let i = 1; i <= N; i++) {
        const x = b.xmin + (b.xmax - b.xmin) * i / N;
        const y = f(x);
        if (Number.isFinite(py) && Number.isFinite(y)) {
          if (Math.abs(y) < 1e-9 && Math.abs(x) < 1e9) {
            roots.push(x);
          } else if (py * y < 0) {
            let lo = px, hi = x, ylo = py;
            for (let j = 0; j < 34; j++) {
              const mid = (lo + hi) / 2;
              const ym = f(mid);
              if (!Number.isFinite(ym)) break;
              if (Math.abs(ym) < 1e-10) { lo = hi = mid; break; }
              if (ylo * ym <= 0) hi = mid;
              else { lo = mid; ylo = ym; }
            }
            const r = (lo + hi) / 2;
            const fr = f(r);
            if (Number.isFinite(fr) && Math.abs(fr) < 5e-4) roots.push(r);
          }
        }
        px = x; py = y;
      }
      // dedupe
      const out = [];
      roots.sort((a, b2) => a - b2);
      for (const r of roots) {
        if (!out.length || Math.abs(r - out[out.length - 1]) > 1e-4) out.push(r);
      }
      return out.slice(0, 20);
    },

    /* ── drawing ── */
    scheduleDraw() {
      if (this._raf) return;
      this._raf = requestAnimationFrame(() => {
        this._raf = null;
        this.draw();
      });
    },

    xToScreen(x) { return this.size.w / 2 + (x - this.view.cx) * this.view.scale; },
    yToScreen(y) { return this.size.h / 2 - (y - this.view.cy) * this.view.scale; },
    xFromScreen(sx) { return this.view.cx + (sx - this.size.w / 2) / this.view.scale; },
    yFromScreen(sy) { return this.view.cy - (sy - this.size.h / 2) / this.view.scale; },

    _fmtTick(v, step) {
      if (Math.abs(v) < 1e-10) return '0';
      const decimals = Math.max(0, -Math.floor(Math.log10(step)));
      let s = v.toFixed(Math.min(8, decimals));
      s = s.replace(/\.?0+$/, '');
      return s;
    },

    draw() {
      if (!this.ctx || !this.size.w) return;
      const { w, h } = this.size;
      const ctx = this.ctx;
      const b = this._bounds();
      const env = this._tempEnv();

      ctx.save();
      ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, w, h);

      const xStep = niceStep(90 / this.view.scale);
      const yStep = niceStep(90 / this.view.scale);
      const xMinor = xStep / 5;
      const yMinor = yStep / 5;

      const drawMinor = xMinor * this.view.scale >= 8 && yMinor * this.view.scale >= 8;

      // minor grid
      if (this.showGrid && drawMinor) {
        ctx.strokeStyle = 'rgba(100,116,139,.10)';
        ctx.lineWidth = 1;
        const x0 = Math.ceil(b.xmin / xMinor) * xMinor;
        const y0 = Math.ceil(b.ymin / yMinor) * yMinor;
        ctx.beginPath();
        for (let x = x0; x <= b.xmax; x += xMinor) {
          const sx = Math.round(this.xToScreen(x)) + 0.5;
          ctx.moveTo(sx, 0); ctx.lineTo(sx, h);
        }
        for (let y = y0; y <= b.ymax; y += yMinor) {
          const sy = Math.round(this.yToScreen(y)) + 0.5;
          ctx.moveTo(0, sy); ctx.lineTo(w, sy);
        }
        ctx.stroke();
      }

      // major grid
      if (this.showGrid) {
        ctx.strokeStyle = 'rgba(100,116,139,.22)';
        ctx.lineWidth = 1;
        const x0 = Math.ceil(b.xmin / xStep) * xStep;
        const y0 = Math.ceil(b.ymin / yStep) * yStep;
        ctx.beginPath();
        for (let x = x0; x <= b.xmax; x += xStep) {
          const sx = Math.round(this.xToScreen(x)) + 0.5;
          ctx.moveTo(sx, 0); ctx.lineTo(sx, h);
        }
        for (let y = y0; y <= b.ymax; y += yStep) {
          const sy = Math.round(this.yToScreen(y)) + 0.5;
          ctx.moveTo(0, sy); ctx.lineTo(w, sy);
        }
        ctx.stroke();
      }

      // axes
      const axisY = this.yToScreen(0);
      const axisX = this.xToScreen(0);
      ctx.strokeStyle = '#64748b';
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      if (axisY >= 0 && axisY <= h) { ctx.moveTo(0, axisY + 0.5); ctx.lineTo(w, axisY + 0.5); }
      if (axisX >= 0 && axisX <= w) { ctx.moveTo(axisX + 0.5, 0); ctx.lineTo(axisX + 0.5, h); }
      ctx.stroke();

      // tick labels
      ctx.fillStyle = '#64748b';
      ctx.font = '11px Inter, system-ui, sans-serif';
      ctx.textBaseline = 'top';
      const labelY = Math.max(2, Math.min(h - 14, (axisY >= 0 && axisY <= h) ? axisY + 4 : h - 14));
      const xLabelStart = Math.ceil(b.xmin / xStep) * xStep;
      for (let x = xLabelStart; x <= b.xmax; x += xStep) {
        if (Math.abs(x) < xStep / 2) continue;
        const sx = this.xToScreen(x);
        if (sx < 12 || sx > w - 12) continue;
        ctx.fillText(this._fmtTick(x, xStep), sx - 10, labelY);
      }
      ctx.textBaseline = 'middle';
      const labelX = Math.max(2, Math.min(w - 36, axisX >= 0 && axisX <= w ? axisX + 5 : w - 36));
      const yLabelStart = Math.ceil(b.ymin / yStep) * yStep;
      for (let y = yLabelStart; y <= b.ymax; y += yStep) {
        if (Math.abs(y) < yStep / 2) continue;
        const sy = this.yToScreen(y);
        if (sy < 8 || sy > h - 8) continue;
        ctx.fillText(this._fmtTick(y, yStep), labelX, sy);
      }

      // curves
      ctx.save();
      ctx.beginPath();
      ctx.rect(0, 0, w, h);
      ctx.clip();
      // областите на неравенствата първо, за да са под линиите
      for (const ex of this.exprs) {
        if (ex.visible && ex.kind === 'implicit') this._drawImplicitFill(ctx, ex, env, b);
      }
      for (const ex of this.exprs) {
        if (!ex.visible) continue;
        if (ex.kind === 'function') this._drawFunction(ctx, ex, env, b);
        else if (ex.kind === 'vertical') this._drawVertical(ctx, ex);
        else if (ex.kind === 'implicit') this._drawImplicitCurve(ctx, ex, env, b);
      }
      // points
      for (const ex of this.exprs) {
        if (ex.visible && ex.kind === 'point') this._drawPoint(ctx, ex);
      }
      // roots
      if (this.showRoots) {
        for (const ex of this.exprs) {
          if (!ex.visible || ex.kind !== 'function') continue;
          const roots = this._roots(ex);
          for (const r of roots) {
            const sx = this.xToScreen(r);
            const sy = this.yToScreen(0);
            if (sx < -10 || sx > w + 10 || sy < -10 || sy > h + 10) continue;
            ctx.beginPath();
            ctx.arc(sx, sy, 4, 0, Math.PI * 2);
            ctx.fillStyle = '#ffffff';
            ctx.fill();
            ctx.lineWidth = 2;
            ctx.strokeStyle = ex.color;
            ctx.stroke();
          }
        }
      }
      ctx.restore();

      // hover crosshair
      if (this.pointer.inside) {
        const sx = this.pointer.sx, sy = this.pointer.sy;
        ctx.strokeStyle = 'rgba(37,99,235,.35)';
        ctx.lineWidth = 1;
        ctx.setLineDash([3, 4]);
        ctx.beginPath();
        ctx.moveTo(sx + 0.5, 0); ctx.lineTo(sx + 0.5, h);
        ctx.moveTo(0, sy + 0.5); ctx.lineTo(w, sy + 0.5);
        ctx.stroke();
        ctx.setLineDash([]);
        const wx = this.xFromScreen(sx), wy = this.yFromScreen(sy);
        ctx.fillStyle = 'rgba(15,23,42,.82)';
        ctx.font = '11px ui-monospace, SFMono-Regular, Menlo, monospace';
        const text = `(${fmt(wx)}, ${fmt(wy)})`;
        const tw = ctx.measureText(text).width + 10;
        const tx = Math.min(w - tw - 4, sx + 10);
        const ty = Math.max(4, sy - 26);
        ctx.fillRect(tx, ty, tw, 18);
        ctx.fillStyle = '#ffffff';
        ctx.textBaseline = 'middle';
        ctx.fillText(text, tx + 5, ty + 9);
      }

      ctx.restore();
      this._drawReadout();
    },

    _implicitValue(ex, local) {
      const a = E.evaluate(ex.lhsAst, local);
      const b = E.evaluate(ex.rhsAst, local);
      if (!Number.isFinite(a) || !Number.isFinite(b)) return NaN;
      return a - b;
    },

    _relationHolds(value, op) {
      if (!Number.isFinite(value)) return false;
      if (op === '=') return Math.abs(value) < 1e-9;
      if (op === '!=') return Math.abs(value) >= 1e-9;
      if (op === '<') return value < 0;
      if (op === '>') return value > 0;
      if (op === '<=') return value <= 0;
      if (op === '>=') return value >= 0;
      return false;
    },

    _drawImplicitFill(ctx, ex, env, b) {
      if (ex.relation === '=' || ex.relation === '!=') return;
      const w = this.size.w, h = this.size.h;
      if (w <= 0 || h <= 0) return;

      // Оцветяваме на по-груба мрежа и я разтягаме — достатъчно гладко
      // за област и много по-бързо от fillRect за всеки пиксел.
      const scale = 4;
      const cw = Math.max(1, Math.ceil(w / scale));
      const ch = Math.max(1, Math.ceil(h / scale));
      const off = document.createElement('canvas');
      off.width = cw;
      off.height = ch;
      const octx = off.getContext('2d');
      if (!octx) return;

      const img = octx.createImageData(cw, ch);
      const data = img.data;
      const rgb = hexToRgb(ex.color) || [37, 99, 235];
      const local = Object.assign({}, env);
      for (let j = 0; j < ch; j++) {
        local.y = b.ymax - ((j + 0.5) / ch) * (b.ymax - b.ymin);
        for (let i = 0; i < cw; i++) {
          local.x = b.xmin + ((i + 0.5) / cw) * (b.xmax - b.xmin);
          if (this._relationHolds(this._implicitValue(ex, local), ex.relation)) {
            const k = (j * cw + i) * 4;
            data[k] = rgb[0];
            data[k + 1] = rgb[1];
            data[k + 2] = rgb[2];
            data[k + 3] = 36;
          }
        }
      }
      octx.putImageData(img, 0, 0);

      ctx.save();
      ctx.imageSmoothingEnabled = true;
      ctx.drawImage(off, 0, 0, w, h);
      ctx.restore();
    },

    // Контур по marching squares: работи еднакво за окръжности,
    // хиперболи, елипси, y²=x и за границата на неравенство.
    _drawImplicitCurve(ctx, ex, env, b) {
      const w = this.size.w, h = this.size.h;
      if (w <= 0 || h <= 0 || !ex.lhsAst || !ex.rhsAst) return;

      const step = Math.max(3.5, Math.min(6, Math.min(w, h) / 110));
      const nx = Math.max(2, Math.ceil(w / step) + 1);
      const ny = Math.max(2, Math.ceil(h / step) + 1);
      const dx = (b.xmax - b.xmin) / (nx - 1);
      const dy = (b.ymax - b.ymin) / (ny - 1);
      const vals = new Float64Array(nx * ny);
      const local = Object.assign({}, env);
      for (let j = 0; j < ny; j++) {
        local.y = b.ymax - j * dy;
        for (let i = 0; i < nx; i++) {
          local.x = b.xmin + i * dx;
          vals[j * nx + i] = this._implicitValue(ex, local);
        }
      }

      const segments = [];
      const positive = v => v > 0;
      for (let j = 0; j < ny - 1; j++) {
        for (let i = 0; i < nx - 1; i++) {
          const tl = vals[j * nx + i];
          const tr = vals[j * nx + i + 1];
          const br = vals[(j + 1) * nx + i + 1];
          const bl = vals[(j + 1) * nx + i];
          if (!Number.isFinite(tl) || !Number.isFinite(tr) ||
              !Number.isFinite(br) || !Number.isFinite(bl)) continue;

          const x0 = b.xmin + i * dx, x1 = x0 + dx;
          const y0 = b.ymax - j * dy, y1 = y0 - dy;
          const pts = [];
          if (positive(tl) !== positive(tr)) {
            const t = tl / (tl - tr);
            pts.push({ edge: 'top', x: x0 + t * dx, y: y0 });
          }
          if (positive(tr) !== positive(br)) {
            const t = tr / (tr - br);
            pts.push({ edge: 'right', x: x1, y: y0 + t * (y1 - y0) });
          }
          if (positive(br) !== positive(bl)) {
            const t = bl / (bl - br);
            pts.push({ edge: 'bottom', x: x0 + t * dx, y: y1 });
          }
          if (positive(bl) !== positive(tl)) {
            const t = tl / (tl - bl);
            pts.push({ edge: 'left', x: x0, y: y0 + t * (y1 - y0) });
          }

          if (pts.length === 2) {
            segments.push(pts);
          } else if (pts.length === 4) {
            const byEdge = {};
            pts.forEach(p => { byEdge[p.edge] = p; });
            local.x = x0 + dx / 2;
            local.y = y0 - dy / 2;
            const center = this._implicitValue(ex, local);
            if (Number.isFinite(center) && positive(center) === positive(tl)) {
              segments.push([byEdge.top, byEdge.right]);
              segments.push([byEdge.bottom, byEdge.left]);
            } else {
              segments.push([byEdge.top, byEdge.left]);
              segments.push([byEdge.right, byEdge.bottom]);
            }
          }
        }
      }

      ctx.save();
      ctx.strokeStyle = ex.color;
      ctx.lineWidth = 2;
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';
      if (ex.relation === '<' || ex.relation === '>' || ex.relation === '!=') {
        ctx.setLineDash([7, 4]);
      } else {
        ctx.setLineDash([]);
      }
      ctx.beginPath();
      for (const seg of segments) {
        ctx.moveTo(this.xToScreen(seg[0].x), this.yToScreen(seg[0].y));
        ctx.lineTo(this.xToScreen(seg[1].x), this.yToScreen(seg[1].y));
      }
      ctx.stroke();
      ctx.restore();
    },

    _drawFunction(ctx, ex, env, b) {
      ctx.strokeStyle = ex.color;
      ctx.lineWidth = 2.2;
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';
      ctx.beginPath();
      let started = false;
      let prevY = null;
      const step = 1;
      for (let sx = 0; sx <= this.size.w; sx += step) {
        const x = b.xmin + (b.xmax - b.xmin) * sx / this.size.w;
        const y = E.evaluate(ex.ast, Object.assign({}, env, { x }));
        if (!Number.isFinite(y) || Math.abs(y) > 1e7) {
          started = false;
          prevY = null;
          continue;
        }
        const sy = this.yToScreen(y);
        if (!started) {
          ctx.moveTo(sx, sy);
          started = true;
        } else if (prevY !== null && Math.abs(y - prevY) > (b.ymax - b.ymin) * 8) {
          ctx.moveTo(sx, sy);
        } else {
          ctx.lineTo(sx, sy);
        }
        prevY = y;
      }
      ctx.stroke();
    },

    _drawVertical(ctx, ex) {
      const sx = this.xToScreen(ex.value);
      if (sx < -2 || sx > this.size.w + 2) return;
      ctx.strokeStyle = ex.color;
      ctx.lineWidth = 2;
      ctx.setLineDash([]);
      ctx.beginPath();
      ctx.moveTo(sx, 0);
      ctx.lineTo(sx, this.size.h);
      ctx.stroke();
    },

    _drawPoint(ctx, ex) {
      const sx = this.xToScreen(ex.x), sy = this.yToScreen(ex.y);
      if (sx < -20 || sx > this.size.w + 20 || sy < -20 || sy > this.size.h + 20) return;
      ctx.beginPath();
      ctx.arc(sx, sy, 5, 0, Math.PI * 2);
      ctx.fillStyle = ex.color;
      ctx.fill();
      ctx.lineWidth = 2;
      ctx.strokeStyle = '#ffffff';
      ctx.stroke();
      ctx.fillStyle = ex.color;
      ctx.font = '12px Inter, system-ui, sans-serif';
      ctx.textBaseline = 'bottom';
      ctx.fillText(ex.label, sx + 8, sy - 7);
    },

    _drawReadout() {
      if (!this.readout) return;
      const funcs = this.exprs.filter(e => e.visible && e.kind === 'function');
      const implicits = this.exprs.filter(e => e.visible && e.kind === 'implicit');
      if (!this.pointer.inside) {
        this.readout.innerHTML = funcs.length || implicits.length
          ? '<span class="graph-readout-muted">Влачи за местене · колело за мащаб · двойно кликване за напасване</span>'
          : '<span class="graph-readout-muted">Добави израз, за да започнеш. Напр. <code>sin(x)</code>, <code>f(x)=x^2</code> или <code>x^2+y^2=25</code>.</span>';
        return;
      }
      const x = this.xFromScreen(this.pointer.sx);
      const y = this.yFromScreen(this.pointer.sy);
      const env = this._tempEnv();
      const parts = [`<span class="graph-readout-x">x = ${fmt(x)}, y = ${fmt(y)}</span>`];
      funcs.slice(0, 5).forEach(ex => {
        const fy = E.evaluate(ex.ast, Object.assign({}, env, { x }));
        if (Number.isFinite(fy)) {
          parts.push(`<span style="color:${ex.color}">${esc(ex.label)}(x) = ${fmt(fy)}</span>`);
        }
      });
      implicits.slice(0, 3).forEach(ex => {
        let holds;
        if (ex.relation === '=') {
          const value = this._implicitValue(ex, Object.assign({}, env, { x, y }));
          holds = Number.isFinite(value) && Math.abs(value) < 4 / this.view.scale;
        } else {
          holds = E.evaluate(ex.ast, Object.assign({}, env, { x, y })) === true;
        }
        parts.push(`<span style="color:${ex.color}">${esc(ex.raw)} · ${holds ? 'да' : 'не'}</span>`);
      });
      this.readout.innerHTML = parts.join('<span class="graph-readout-sep">·</span>');
    },

    /* ── toolbar ── */
    toggleGrid() {
      this.showGrid = !this.showGrid;
      this._syncButtons();
      this.scheduleDraw();
    },

    toggleRoots() {
      this.showRoots = !this.showRoots;
      this._syncButtons();
      this.scheduleDraw();
    },

    _syncButtons() {
      const g = document.getElementById('graphGridBtn');
      const r = document.getElementById('graphRootsBtn');
      if (g) g.classList.toggle('active', this.showGrid);
      if (r) r.classList.toggle('active', this.showRoots);
    },

    exportPNG() {
      if (!this.canvas) return;
      const tmp = document.createElement('canvas');
      tmp.width = this.canvas.width;
      tmp.height = this.canvas.height;
      const tctx = tmp.getContext('2d');
      tctx.fillStyle = '#ffffff';
      tctx.fillRect(0, 0, tmp.width, tmp.height);
      tctx.drawImage(this.canvas, 0, 0);
      const a = document.createElement('a');
      a.href = tmp.toDataURL('image/png');
      a.download = 'math-graph-' + Date.now() + '.png';
      a.click();
      toast('Графиката е записана', 'download');
    },

    sendToAI() {
      if (!this.canvas) return;
      if (!this.exprs.length) {
        toast('Добави поне един израз', 'alert-circle');
        return;
      }
      const tmp = document.createElement('canvas');
      tmp.width = this.canvas.width;
      tmp.height = this.canvas.height;
      const tctx = tmp.getContext('2d');
      tctx.fillStyle = '#ffffff';
      tctx.fillRect(0, 0, tmp.width, tmp.height);
      tctx.drawImage(this.canvas, 0, 0);
      const url = tmp.toDataURL('image/png');
      const listed = this.exprs.map(ex => {
        if (ex.kind === 'function') return `${ex.label}(x) = ${ex.raw}`;
        if (ex.kind === 'point') return `${ex.label || 'P'} = (${ex.raw.replace(/^\(|\)$/g, '')})`;
        if (ex.kind === 'vertical') return `x = ${ex.raw}`;
        if (ex.kind === 'implicit') return ex.raw;
        return `${ex.label} = ${ex.raw}`;
      }).join('; ');
      const withParams = listed + (
        Object.keys(this.params).length
          ? '. Параметри: ' + Object.keys(this.params).map(k => `${k} = ${fmt(this.params[k].value, 6)}`).join(', ')
          : ''
      );
      if (window.Scratchpad) Scratchpad.close();
      if (window.AIAssistant && typeof AIAssistant.sendImage === 'function') {
        AIAssistant.sendImage(
          url,
          'Провери тази графика. Обясни какво показва, дали е вярна и какво следва да разбера. Ако има грешка в израза, кажи къде. ' +
          'Начертаните изрази са: ' + withParams + '.',
          'math-graph.png'
        );
      }
    },
  };

  window.MathPad = MathPad;

  // Подготовка при първо отваряне на която и да е графика.
  document.addEventListener('DOMContentLoaded', () => {
    const pane = document.getElementById('scratchGraphPane');
    if (pane && !window.ResizeObserver) {
      // старите браузъри: resize при отваряне се вика от Scratchpad.switchView
    }
  });
})();
