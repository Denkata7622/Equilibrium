/* ═══════════════════════════════════════════════════════════════
   math_engine.js — лек parser/evaluator/LaTeX renderer за изрази,
   които се пишат с обикновена клавиатура.

   Поддържа: + - * / ^ !, скоби, неявно умножение (2x, 3(x+1)),
   sqrt, abs, sin/cos/tan, ln/log, exp, min/max, pi/e и др.

   Работи и в браузър (window.MathEngine), и в Node (module.exports).
   ═══════════════════════════════════════════════════════════════ */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.MathEngine = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const CONSTANTS = {
    pi: Math.PI,
    tau: Math.PI * 2,
    phi: (1 + Math.sqrt(5)) / 2,
    e: Math.E,
  };

  const GREEK_LATEX = {
    alpha: '\\alpha', beta: '\\beta', gamma: '\\gamma', delta: '\\delta',
    epsilon: '\\varepsilon', zeta: '\\zeta', eta: '\\eta', theta: '\\theta',
    iota: '\\iota', kappa: '\\kappa', lambda: '\\lambda', mu: '\\mu',
    nu: '\\nu', xi: '\\xi', omicron: 'o', rho: '\\rho', sigma: '\\sigma',
    upsilon: '\\upsilon', chi: '\\chi', psi: '\\psi', omega: '\\omega',
    'α': '\\alpha', 'β': '\\beta', 'γ': '\\gamma', 'δ': '\\delta',
    'ε': '\\varepsilon', 'ζ': '\\zeta', 'η': '\\eta', 'θ': '\\theta',
    'ι': '\\iota', 'κ': '\\kappa', 'λ': '\\lambda', 'μ': '\\mu',
    'ν': '\\nu', 'ξ': '\\xi', 'ο': 'o', 'ρ': '\\rho', 'σ': '\\sigma',
    'ς': '\\sigma', 'υ': '\\upsilon', 'χ': '\\chi', 'ψ': '\\psi',
    'ω': '\\omega',
  };

  const GREEK_COMMANDS = {
    alpha: 'α', beta: 'β', gamma: 'γ', delta: 'δ', epsilon: 'ε',
    varepsilon: 'ε', zeta: 'ζ', eta: 'η', theta: 'θ', vartheta: 'θ',
    iota: 'ι', kappa: 'κ', lambda: 'λ', mu: 'μ', nu: 'ν', xi: 'ξ',
    omicron: 'ο', rho: 'ρ', sigma: 'σ', varsigma: 'ς', upsilon: 'υ',
    chi: 'χ', psi: 'ψ', omega: 'ω',
  };

  const SUP_CHARS = {
    '⁰': '0', '¹': '1', '²': '2', '³': '3', '⁴': '4',
    '⁵': '5', '⁶': '6', '⁷': '7', '⁸': '8', '⁹': '9',
    '⁺': '+', '⁻': '-', 'ⁿ': 'n', 'ⁱ': 'i',
  };
  const SUB_CHARS = {
    '₀': '0', '₁': '1', '₂': '2', '₃': '3', '₄': '4',
    '₅': '5', '₆': '6', '₇': '7', '₈': '8', '₉': '9',
  };

  function own(obj, key) {
    return Object.prototype.hasOwnProperty.call(obj, key);
  }

  function isBuiltinFunction(name) {
    return own(FUNCTIONS, name);
  }

  function isConstantName(name) {
    return own(CONSTANTS, name);
  }

  function isLogBaseName(name) {
    return /^log_(?:\d+|[a-z][a-z0-9_]*)$/.test(name);
  }

  function makeBaseNode(text) {
    if (/^\d+(?:\.\d+)?$/.test(text)) {
      return { type: 'num', value: parseFloat(text), raw: text };
    }
    const lower = text.toLowerCase();
    if (isConstantName(lower)) return { type: 'const', name: lower };
    return { type: 'var', name: lower };
  }

  const FUNCTIONS = {
    sin: { min: 1, max: 1, fn: Math.sin },
    cos: { min: 1, max: 1, fn: Math.cos },
    tan: { min: 1, max: 1, fn: Math.tan },
    cot: { min: 1, max: 1, fn: x => 1 / Math.tan(x) },
    sec: { min: 1, max: 1, fn: x => 1 / Math.cos(x) },
    csc: { min: 1, max: 1, fn: x => 1 / Math.sin(x) },
    asin: { min: 1, max: 1, fn: Math.asin },
    acos: { min: 1, max: 1, fn: Math.acos },
    atan: { min: 1, max: 1, fn: Math.atan },
    acot: { min: 1, max: 1, fn: x => Math.atan(1 / x) },
    atan2: { min: 2, max: 2, fn: Math.atan2 },
    sinh: { min: 1, max: 1, fn: Math.sinh },
    cosh: { min: 1, max: 1, fn: Math.cosh },
    tanh: { min: 1, max: 1, fn: Math.tanh },
    sqrt: { min: 1, max: 1, fn: Math.sqrt },
    cbrt: { min: 1, max: 1, fn: Math.cbrt },
    abs: { min: 1, max: 1, fn: Math.abs },
    ln: { min: 1, max: 1, fn: Math.log },
    log: { min: 1, max: 2, fn: (x, b) => (b === undefined ? Math.log10(x) : Math.log(x) / Math.log(b)) },
    log2: { min: 1, max: 1, fn: Math.log2 },
    exp: { min: 1, max: 1, fn: Math.exp },
    floor: { min: 1, max: 1, fn: Math.floor },
    ceil: { min: 1, max: 1, fn: Math.ceil },
    round: { min: 1, max: 1, fn: Math.round },
    sign: { min: 1, max: 1, fn: Math.sign },
    min: { min: 1, max: Infinity, fn: Math.min },
    max: { min: 1, max: Infinity, fn: Math.max },
  };

  class MathSyntaxError extends Error {
    constructor(message) {
      super(message);
      this.name = 'MathSyntaxError';
    }
  }

  /* ── normalize: Unicode и лесни LaTeX навици → ASCII ── */
  function normalize(source) {
    let s = String(source == null ? '' : source).trim();
    if (!s) return '';

    s = s.replace(/^\$+|\$+$/g, '').trim();
    s = s
      .replace(/\\dfrac|\\tfrac/g, '\\frac')
      .replace(/\\left|\\right/g, '')
      .replace(/\\lvert|\\rvert/g, '|')
      .replace(/\\[,;:!>]/g, ' ')
      .replace(/\\q?quad/g, ' ');

    // лек LaTeX: \frac{a}{b}, \sqrt[n]{x}, \sqrt{x}
    for (let i = 0; i < 8; i++) {
      const next = s
        .replace(/\\sqrt\s*\[([^\]]+)\]\s*\{([^{}]+)\}/g, '(($2)^(1/($1)))')
        .replace(/\\sqrt\s*\{([^{}]+)\}/g, 'sqrt($1)')
        .replace(/\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}/g, '(($1)/($2))');
      if (next === s) break;
      s = next;
    }

    s = s
      .replace(/\\operatorname\s*\{([^{}]+)\}/g, '$1')
      .replace(/\\(?:mathrm|text|mathit|mathbf)\s*\{([^{}]+)\}/g, '$1')
      .replace(/\\log_\{([^{}]+)\}/g, 'log_$1')
      .replace(/\\log/g, 'log')
      .replace(/\\ln/g, 'ln')
      .replace(/\\sinh/g, 'sinh')
      .replace(/\\cosh/g, 'cosh')
      .replace(/\\tanh/g, 'tanh')
      .replace(/\\arcsin/g, 'asin')
      .replace(/\\arccos/g, 'acos')
      .replace(/\\arctan/g, 'atan')
      .replace(/\\sin/g, 'sin')
      .replace(/\\cos/g, 'cos')
      .replace(/\\tan/g, 'tan')
      .replace(/\\cot/g, 'cot')
      .replace(/\\sec/g, 'sec')
      .replace(/\\csc/g, 'csc')
      .replace(/\\sqrt/g, 'sqrt')
      .replace(/\\cdot|\\times|\\ast/g, '*')
      .replace(/\\div/g, '/')
      .replace(/\\pi/g, 'pi')
      .replace(/\\tau/g, 'tau')
      .replace(/\\phi|\\varphi/g, 'phi')
      .replace(/\\infty/g, 'Infinity')
      .replace(/\\leq?/g, '<=')
      .replace(/\\geq?/g, '>=')
      .replace(/\\neq?/g, '!=')
      .replace(/\\%/g, '%')
      .replace(/\\(alpha|beta|gamma|delta|epsilon|varepsilon|zeta|eta|theta|vartheta|iota|kappa|lambda|mu|nu|xi|omicron|rho|sigma|varsigma|upsilon|chi|psi|omega)(?![A-Za-z])/g,
        (m, name) => GREEK_COMMANDS[name] || m)
      .replace(/\\/g, '');

    s = s
      .replace(/π/g, 'pi')
      .replace(/∞/g, 'Infinity')
      .replace(/×|·|⋅/g, '*')
      .replace(/÷/g, '/')
      .replace(/[−–—]/g, '-')
      .replace(/[⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻ⁿⁱ]+/g, m => '^' + Array.from(m, c => SUP_CHARS[c] || c).join(''))
      .replace(/[₀₁₂₃₄₅₆₇₈₉]+/g, m => '_' + Array.from(m, c => SUB_CHARS[c] || c).join(''))
      .replace(/[\[\]{}]/g, m => ('[{'.includes(m) ? '(' : ')'))
      .replace(/\*\*/g, '^')
      .replace(/≤/g, '<=')
      .replace(/≥/g, '>=')
      .replace(/≠/g, '!=');

    // Гръцките букви остават единични идентификатори, за да не се слепят
    // със следваща буква: βx трябва да е β·x, а не променлива „betax“.

    // xy, yx, xx са произведения на x и y, а не променлива с име „xy“.
    s = s.replace(/(^|[^A-Za-z_])([xyXY]{2,})(?![A-Za-z0-9_\u0370-\u03FF])/g,
      (m, pre, run) => pre + run.split('').join(' '));

    // |x| → abs(x), включително \left|x\right|.
    for (let i = 0; i < 6; i++) {
      const next = s.replace(/\|([^|]+)\|/g, (m, inner) => 'abs(' + inner + ')');
      if (next === s) break;
      s = next;
    }

    // √x / √2 → sqrt(x)
    s = s.replace(/√\s*\(/g, 'sqrt(');
    s = s.replace(/√\s*([A-Za-z_][A-Za-z0-9_]*|[\u0370-\u03FF](?:[0-9_][A-Za-z0-9_]*)?|\d+(?:\.\d+)?)/g, 'sqrt($1)');

    // Български означения: tg, cotg, arctg, arcsin…
    s = s
      .replace(/\barcsin\b/g, 'asin')
      .replace(/\barccos\b/g, 'acos')
      .replace(/\barctg\b/g, 'atan')
      .replace(/\barcctg\b/g, 'acot')
      .replace(/\barctan\b/g, 'atan')
      .replace(/\bcotg\b/g, 'cot')
      .replace(/\bctg\b/g, 'cot')
      .replace(/\btg\b/g, 'tan')
      .replace(/\\ /g, ' ');

    return s.trim();
  }

  function tokenize(source) {
    const s = normalize(source);
    if (!s) throw new MathSyntaxError('Изразът е празен');
    const tokens = [];
    let i = 0;
    while (i < s.length) {
      const c = s[i];
      if (/\s/.test(c)) { i++; continue; }

      if (/[0-9.]/.test(c)) {
        const m = s.slice(i).match(/^(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?/);
        if (!m) throw new MathSyntaxError(`Невалидно число при „${s.slice(i, i + 8)}“`);
        tokens.push({ type: 'num', value: parseFloat(m[0]), raw: m[0] });
        i += m[0].length;
        continue;
      }

      if (/[A-Za-z_]/.test(c)) {
        const m = s.slice(i).match(/^[A-Za-z_][A-Za-z0-9_]*/);
        tokens.push({ type: 'ident', value: m[0].toLowerCase() });
        i += m[0].length;
        continue;
      }

      // Гръцката буква е отделен идентификатор: βx = β·x, αβ = α·β.
      // Индекс/цифри след нея остават част от името (α_1, ω2).
      if (/[\u0370-\u03FF]/.test(c)) {
        const m = s.slice(i).match(/^[\u0370-\u03FF](?:[0-9_][A-Za-z0-9_]*)?/);
        tokens.push({ type: 'ident', value: m[0].toLowerCase() });
        i += m[0].length;
        continue;
      }

      if ('+-*/^'.includes(c)) { tokens.push({ type: 'op', value: c }); i++; continue; }
      if (c === '(') { tokens.push({ type: 'lparen' }); i++; continue; }
      if (c === ')') { tokens.push({ type: 'rparen' }); i++; continue; }
      if (c === ',') { tokens.push({ type: 'comma' }); i++; continue; }
      if (c === '=') { tokens.push({ type: 'rel', value: '=' }); i++; continue; }
      if (c === '<' || c === '>') {
        const value = s[i + 1] === '=' ? c + '=' : c;
        tokens.push({ type: 'rel', value });
        i += value.length;
        continue;
      }
      if (c === '!') {
        if (s[i + 1] === '=') { tokens.push({ type: 'rel', value: '!=' }); i += 2; continue; }
        tokens.push({ type: 'fact' }); i++; continue;
      }

      throw new MathSyntaxError(`Непознат символ „${c}“`);
    }
    return tokens;
  }

  /* ── Parser ── */
  class Parser {
    constructor(tokens, options) {
      this.tokens = tokens;
      this.pos = 0;
      const opt = options || {};
      this.functions = opt.functions instanceof Set
        ? opt.functions
        : new Set((opt.functions || []).map(n => String(n).toLowerCase()));
      this.variables = opt.variables instanceof Set
        ? opt.variables
        : new Set((opt.variables || []).map(n => String(n).toLowerCase()));
    }
    peek(offset = 0) { return this.tokens[this.pos + offset]; }
    atEnd() { return this.pos >= this.tokens.length; }
    next() { return this.tokens[this.pos++]; }
    isOp(v) { const t = this.peek(); return t && t.type === 'op' && t.value === v; }
    matchOp(v) { if (this.isOp(v)) { this.pos++; return true; } return false; }

    _skipParens(i) {
      let depth = 0;
      for (; i < this.tokens.length; i++) {
        const t = this.tokens[i];
        if (t.type === 'lparen') depth++;
        else if (t.type === 'rparen') {
          depth--;
          if (depth === 0) return i + 1;
        }
      }
      return i;
    }

    // True for sin^2(x), f^2(x), log_2^3(x) — the ^... belongs to
    // the function call that follows it, not to a standalone variable.
    _powerThenParen() {
      let i = this.pos;
      if (!(this.tokens[i] && this.tokens[i].type === 'op' && this.tokens[i].value === '^')) return false;
      i++;
      let guard = 0;
      while (i < this.tokens.length && guard++ < 20) {
        while (this.tokens[i] && this.tokens[i].type === 'op' &&
               (this.tokens[i].value === '+' || this.tokens[i].value === '-')) i++;
        const t = this.tokens[i];
        if (!t) return false;
        if (t.type === 'num' || t.type === 'ident') i++;
        else if (t.type === 'lparen') i = this._skipParens(i);
        else return false;
        if (this.tokens[i] && this.tokens[i].type === 'op' && this.tokens[i].value === '^') {
          i++;
          continue;
        }
        break;
      }
      return !!(this.tokens[i] && this.tokens[i].type === 'lparen');
    }

    _parseArgs(name) {
      this.next(); // (
      const args = [];
      if (this.peek() && this.peek().type === 'rparen') {
        throw new MathSyntaxError(`Функцията „${name}“ очаква поне един аргумент`);
      }
      while (true) {
        args.push(this.parseAddSub());
        if (this.peek() && this.peek().type === 'comma') { this.next(); continue; }
        break;
      }
      const close = this.peek();
      if (!close || close.type !== 'rparen') {
        throw new MathSyntaxError(`Липсва „)“ след аргументите на „${name}“`);
      }
      this.next();
      return args;
    }

    parse() {
      if (this.atEnd()) throw new MathSyntaxError('Изразът е празен');
      const node = this.parseRelation();
      if (!this.atEnd()) {
        const t = this.peek();
        throw new MathSyntaxError(`Неочакван символ „${t.raw || t.value || t.type}“`);
      }
      return node;
    }

    parseRelation() {
      let node = this.parseAddSub();
      while (this.peek() && this.peek().type === 'rel') {
        const op = this.next().value;
        node = { type: 'relation', op, left: node, right: this.parseAddSub() };
      }
      return node;
    }

    parseAddSub() {
      let node = this.parseMulDiv();
      while (this.isOp('+') || this.isOp('-')) {
        const op = this.next().value;
        node = { type: 'binary', op, left: node, right: this.parseMulDiv() };
      }
      return node;
    }

    parseMulDiv() {
      let node = this.parseUnary();
      while (true) {
        if (this.isOp('*') || this.isOp('/')) {
          const op = this.next().value;
          node = { type: 'binary', op, left: node, right: this.parseUnary() };
          continue;
        }
        // неявно умножение: 2x, 3(x+1), x sin(x), (x+1)(x-1)
        const t = this.peek();
        if (t && (t.type === 'num' || t.type === 'ident' || t.type === 'lparen')) {
          node = { type: 'binary', op: '*', left: node, right: this.parseUnary(), implicit: true };
          continue;
        }
        break;
      }
      return node;
    }

    parseUnary() {
      if (this.isOp('+')) { this.next(); return this.parseUnary(); }
      if (this.isOp('-')) { this.next(); return { type: 'unary', op: '-', expr: this.parseUnary() }; }
      return this.parsePower();
    }

    parsePower() {
      const base = this.parsePostfix();
      if (this.isOp('^')) {
        this.next();
        return { type: 'binary', op: '^', left: base, right: this.parseUnary() };
      }
      return base;
    }

    parsePostfix() {
      let node = this.parsePrimary();
      while (this.peek() && this.peek().type === 'fact') {
        this.next();
        node = { type: 'fact', expr: node };
      }
      return node;
    }

    parsePrimary() {
      const t = this.peek();
      if (!t) throw new MathSyntaxError('Изразът завършва неочаквано');

      if (t.type === 'num') { this.next(); return { type: 'num', value: t.value, raw: t.raw }; }

      if (t.type === 'ident') {
        this.next();
        const name = t.value;

        if (isConstantName(name)) return { type: 'const', name };

        const builtin = isBuiltinFunction(name);
        const logBaseMatch = isLogBaseName(name) ? /^log_(.+)$/.exec(name) : null;
        const knownFunction = this.functions.has(name);
        const knownVariable = this.variables.has(name) && !knownFunction;
        const next = this.peek();
        const directCall = next && next.type === 'lparen';
        const powerCall = next && next.type === 'op' && next.value === '^' && this._powerThenParen();

        // f(x), g(x), h(x) and every known/defined function are calls.
        // Other single letters stay variables so x(x+1), a(x+1), P(x)…
        // still work as implicit multiplication. A declared parameter
        // always wins over the multi-letter-function heuristic.
        const fnLetter = /^[fgh]$/.test(name);
        const multiLetter = name.length > 1 && !knownVariable;
        const canCall = !knownVariable &&
          (builtin || !!logBaseMatch || knownFunction || fnLetter || multiLetter);

        if (canCall && (directCall || powerCall)) {
          let exponent = null;
          if (powerCall) {
            this.next(); // ^
            exponent = this.parseUnary();
          }

          let node;
          if (logBaseMatch) {
            const args = this._parseArgs(name);
            if (args.length !== 1) {
              throw new MathSyntaxError(`Функцията „${name}“ приема точно един аргумент`);
            }
            node = { type: 'call', name: 'log', args: [args[0], makeBaseNode(logBaseMatch[1])] };
          } else {
            const args = this._parseArgs(name);
            if (builtin) {
              const spec = FUNCTIONS[name];
              if (args.length < spec.min || args.length > spec.max) {
                throw new MathSyntaxError(`Функцията „${name}“ не приема ${args.length} аргумент(а)`);
              }
            }
            node = { type: 'call', name, args };
          }
          return exponent
            ? { type: 'binary', op: '^', left: node, right: exponent }
            : node;
        }

        return { type: 'var', name };
      }

      if (t.type === 'lparen') {
        this.next();
        const node = this.parseAddSub();
        const close = this.peek();
        if (!close || close.type !== 'rparen') throw new MathSyntaxError('Липсва затваряща скоба „)“');
        this.next();
        return node;
      }

      if (t.type === 'op') throw new MathSyntaxError(`Оператор „${t.value}“ е на невалидно място`);
      throw new MathSyntaxError('Неочакван токен в израза');
    }
  }

  function parse(source, options) {
    return new Parser(tokenize(source), options).parse();
  }

  /* ── Evaluation ── */
  function evaluateNode(node, vars, depth) {
    const d = depth || 0;
    if (d > 200) return NaN;
    switch (node.type) {
      case 'num': return node.value;
      case 'const': return CONSTANTS[node.name];
      case 'var': {
        const v = vars && Object.prototype.hasOwnProperty.call(vars, node.name) ? vars[node.name] : undefined;
        return v === undefined || v === null ? NaN : Number(v);
      }
      case 'unary': return -evaluateNode(node.expr, vars, d + 1);
      case 'fact': {
        const v = evaluateNode(node.expr, vars, d + 1);
        return Number.isFinite(v) ? factorial(v) : NaN;
      }
      case 'relation': {
        const a = evaluateNode(node.left, vars, d + 1);
        const b = evaluateNode(node.right, vars, d + 1);
        if (!Number.isFinite(a) || !Number.isFinite(b)) return false;
        if (node.op === '=') return Math.abs(a - b) < 1e-12;
        if (node.op === '!=') return Math.abs(a - b) >= 1e-12;
        if (node.op === '<') return a < b;
        if (node.op === '>') return a > b;
        if (node.op === '<=') return a <= b;
        if (node.op === '>=') return a >= b;
        return false;
      }
      case 'binary': {
        const a = evaluateNode(node.left, vars, d + 1);
        const b = evaluateNode(node.right, vars, d + 1);
        if (node.op === '+') return a + b;
        if (node.op === '-') return a - b;
        if (node.op === '*') return a * b;
        if (node.op === '/') return a / b;
        if (node.op === '^') return Math.pow(a, b);
        return NaN;
      }
      case 'call': {
        const args = node.args.map(a => evaluateNode(a, vars, d + 1));
        const spec = FUNCTIONS[node.name];
        if (spec) return spec.fn.apply(null, args);
        // Потребителски функции (f(x)=..., g(x)=...) живеят в средата
        // като JS функции. Така f(g(x)) и f(2) работят без специален AST.
        const userFn = vars && typeof vars[node.name] === 'function' ? vars[node.name] : null;
        if (userFn) {
          try {
            const value = userFn.apply(null, args);
            return typeof value === 'number' ? value : Number(value);
          } catch (e) {
            return NaN;
          }
        }
        return NaN;
      }
      default: return NaN;
    }
  }

  function factorial(n) {
    if (!Number.isFinite(n) || n < 0 || Math.abs(n - Math.round(n)) > 1e-9) return NaN;
    n = Math.round(n);
    if (n > 170) return Infinity;
    let r = 1;
    for (let i = 2; i <= n; i++) r *= i;
    return r;
  }

  function evaluate(ast, vars) {
    return evaluateNode(ast, vars || {});
  }

  function collectVariables(node, out) {
    if (!node) return out;
    if (node.type === 'var') out.add(node.name);
    if (node.left) collectVariables(node.left, out);
    if (node.right) collectVariables(node.right, out);
    if (node.expr) collectVariables(node.expr, out);
    if (node.args) node.args.forEach(a => collectVariables(a, out));
    return out;
  }

  function collectFunctions(node, out) {
    if (!node) return out;
    if (node.type === 'call') out.add(node.name);
    if (node.left) collectFunctions(node.left, out);
    if (node.right) collectFunctions(node.right, out);
    if (node.expr) collectFunctions(node.expr, out);
    if (node.args) node.args.forEach(a => collectFunctions(a, out));
    return out;
  }

  function getVariables(ast) {
    return Array.from(collectVariables(ast, new Set()));
  }

  function getFunctionNames(ast) {
    return Array.from(collectFunctions(ast, new Set()));
  }

  function hasVariable(ast, name) {
    return getVariables(ast).includes(name);
  }

  /* ── LaTeX ── */
  const PREC = { relation: 1, add: 2, mul: 3, unary: 4, power: 5, postfix: 6, atom: 7 };

  function formatNumber(n) {
    if (Number.isNaN(n)) return '\\text{undefined}';
    if (!Number.isFinite(n)) return n > 0 ? '\\infty' : '-\\infty';
    if (Math.abs(n) < 1e-12) return '0';
    const s = Number(n.toPrecision(10)).toString();
    if (s.includes('e')) return s.replace('e', '\\cdot 10^{') + '}';
    return s;
  }

  function paren(s) { return '\\left(' + s + '\\right)'; }

  function nodePrec(node) {
    if (!node) return 0;
    if (node.type === 'relation') return PREC.relation;
    if (node.type === 'binary') {
      if (node.op === '+' || node.op === '-') return PREC.add;
      if (node.op === '*' || node.op === '/') return PREC.mul;
      if (node.op === '^') return PREC.power;
    }
    if (node.type === 'unary') return PREC.unary;
    if (node.type === 'fact') return PREC.postfix;
    return PREC.atom;
  }

  // Без \cdot при неявно умножение: 17y, 2(x+1), (x+1)(x-1).
  // Между \pi и буква трябва интервал, иначе TeX чете \pix.
  function joinImplicit(left, right) {
    if (/\\[A-Za-z]+$/.test(left) && /^[A-Za-z\u0370-\u03FF]/.test(right)) return left + ' ' + right;
    return left + right;
  }

  function latexFunctionName(name) {
    if (/^[A-Za-z](?:_[A-Za-z0-9]+|\d+)?$/.test(name)) return name;
    if (own(GREEK_LATEX, name)) return GREEK_LATEX[name];
    return '\\operatorname{' + name.replace(/_/g, '\\_') + '}';
  }

  function renderNode(node, parentPrec, side, parentOp) {
    if (!node) return '';
    const result = renderRaw(node);
    const p = nodePrec(node);
    let wrap = p < (parentPrec || 0);

    if (!wrap && p === (parentPrec || 0)) {
      // (x^2)^3 ≠ x^2^3
      if (parentOp === '^' && side === 'left') wrap = true;
      // a - (b + c), a - (b - c)
      if (parentOp === '-' && side === 'right' && node.type === 'binary' &&
          (node.op === '+' || node.op === '-')) wrap = true;
      // -(-x)
      if (parentOp === 'unary' && side === 'right' && node.type === 'unary') wrap = true;
    }

    // a * (-b), a + (-b), a - (-b)
    if (!wrap && node.type === 'unary' && side === 'right' &&
        (parentOp === '*' || parentOp === '+' || parentOp === '-')) wrap = true;

    // exp(x)^2 must not become e^{x}^{2} (double superscript in TeX).
    if (!wrap && node.type === 'call' && node.name === 'exp' &&
        parentOp === '^' && side === 'left') wrap = true;

    return wrap ? paren(result) : result;
  }

  function renderRaw(node) {
    switch (node.type) {
      case 'num':
        return formatNumber(node.value);
      case 'const':
        return { pi: '\\pi', tau: '\\tau', phi: '\\varphi', e: 'e' }[node.name] || node.name;
      case 'var': {
        if (GREEK_LATEX[node.name]) return GREEK_LATEX[node.name];
        const greekIndexed = /^([\u0370-\u03FF])(_?[A-Za-z0-9]+)$/.exec(node.name);
        if (greekIndexed && GREEK_LATEX[greekIndexed[1]]) {
          return GREEK_LATEX[greekIndexed[1]] + '_{' + greekIndexed[2].replace(/^_/, '') + '}';
        }
        return node.name;
      }
      case 'unary':
        return node.op + renderNode(node.expr, PREC.unary, 'right', 'unary');
      case 'fact':
        return renderNode(node.expr, PREC.postfix, 'left', 'fact') + '!';
      case 'relation': {
        const relMap = { '=': '=', '!=': '\\ne ', '<': '<', '>': '>', '<=': '\\le ', '>=': '\\ge ' };
        return renderNode(node.left, 0, 'left', 'rel') +
          (relMap[node.op] || node.op) +
          renderNode(node.right, 0, 'right', 'rel');
      }
      case 'binary': {
        const op = node.op;
        if (op === '/') {
          return '\\frac{' + renderNode(node.left, 0, 'left', '/') +
            '}{' + renderNode(node.right, 0, 'right', '/') + '}';
        }
        if (op === '^') {
          return '{' + renderNode(node.left, PREC.power, 'left', '^') +
            '}^{' + renderNode(node.right, 0, 'right', '^') + '}';
        }
        const prec = (op === '+' || op === '-') ? PREC.add : PREC.mul;
        const left = renderNode(node.left, prec, 'left', op);
        const right = renderNode(node.right, prec, 'right', op);
        if (op === '*') {
          return node.implicit ? joinImplicit(left, right) : left + '\\cdot ' + right;
        }
        return left + op + right;
      }
      case 'call': {
        const args = node.args.map(a => renderNode(a, 0, '', ''));
        switch (node.name) {
          case 'sqrt': return '\\sqrt{' + args[0] + '}';
          case 'cbrt': return '\\sqrt[3]{' + args[0] + '}';
          case 'abs': return '\\left|' + args[0] + '\\right|';
          case 'sin': case 'cos': case 'tan': case 'cot': case 'sec': case 'csc':
          case 'asin': case 'acos': case 'atan': case 'sinh': case 'cosh': case 'tanh':
            return '\\' + node.name + '\\left(' + args[0] + '\\right)';
          case 'acot': return '\\operatorname{arccot}\\left(' + args[0] + '\\right)';
          case 'ln': return '\\ln\\left(' + args[0] + '\\right)';
          case 'log':
            return args.length === 2
              ? '\\log_{' + args[1] + '}\\left(' + args[0] + '\\right)'
              : '\\log_{10}\\left(' + args[0] + '\\right)';
          case 'log2': return '\\log_{2}\\left(' + args[0] + '\\right)';
          case 'exp': return 'e^{' + args[0] + '}';
          case 'floor': return '\\left\\lfloor ' + args[0] + ' \\right\\rfloor';
          case 'ceil': return '\\left\\lceil ' + args[0] + ' \\right\\rceil';
          case 'round': return '\\operatorname{round}\\left(' + args.join(', ') + '\\right)';
          case 'min': case 'max':
            return '\\' + node.name + '\\left(' + args.join(', ') + '\\right)';
          default:
            // Потребителски функции: f(x), g(x), f_1(x), poly(x).
            // Не се преобразуват във f \cdot x.
            return latexFunctionName(node.name) + paren(args.join(', '));
        }
      }
      default:
        return '';
    }
  }

  function toLatex(ast) {
    return renderNode(ast, 0, '', '');
  }

  /* ── Convenience ── */
  function compile(source, options) {
    const normalized = normalize(source);
    const ast = parse(source, options);
    const variables = getVariables(ast);
    const functions = getFunctionNames(ast);
    return { source: normalized, ast, variables, functions, latex: toLatex(ast) };
  }

  function evaluateAt(ast, x, params) {
    if (!ast) return NaN;
    return evaluate(ast, Object.assign({}, params || {}, { x }));
  }

  return {
    normalize,
    tokenize,
    parse,
    evaluate,
    evaluateAt,
    toLatex,
    getVariables,
    getFunctionNames,
    hasVariable,
    formatNumber,
    compile,
    FUNCTIONS,
    CONSTANTS,
    MathSyntaxError,
  };
});
