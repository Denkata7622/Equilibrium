/* eslint-disable no-console */
// Run with: node tests/math_engine.test.js
'use strict';

const assert = require('assert');
const E = require('../math_engine.js');

let passed = 0;
function check(name, fn) {
  try {
    fn();
    passed++;
    console.log('ok  ' + name);
  } catch (err) {
    console.error('FAIL ' + name);
    console.error(err && err.stack ? err.stack : err);
    process.exitCode = 1;
  }
}

function latex(src, opts) {
  return E.compile(src, opts).latex;
}

check('f(x) is a function call, not f times x', () => {
  const r = E.compile('f(x)');
  assert.strictEqual(r.ast.type, 'call');
  assert.strictEqual(r.ast.name, 'f');
  assert.deepStrictEqual(r.variables, ['x']);
  assert.strictEqual(r.latex, 'f\\left(x\\right)');
});

check('xy and 2xy are products, not multi-letter variables', () => {
  const a = E.compile('xy');
  assert.deepStrictEqual(a.variables, ['x', 'y']);
  assert.strictEqual(E.evaluate(a.ast, { x: 2, y: 3 }), 6);
  assert.strictEqual(a.latex, 'xy');

  const b = E.compile('2xy');
  assert.deepStrictEqual(b.variables, ['x', 'y']);
  assert.strictEqual(E.evaluate(b.ast, { x: 2, y: 3 }), 12);
  assert.strictEqual(b.latex, '2xy');
});

check('x(x+1) stays implicit multiplication', () => {
  const r = E.compile('x(x+1)');
  assert.strictEqual(r.ast.type, 'binary');
  assert.strictEqual(r.ast.op, '*');
  assert.strictEqual(r.latex, 'x\\left(x+1\\right)');
  assert.strictEqual(E.evaluate(r.ast, { x: 2 }), 6);
});

check('a(x+1) is multiplication when a is a parameter', () => {
  const r = E.compile('a(x+1)', { variables: ['a'] });
  assert.strictEqual(r.ast.op, '*');
  assert.strictEqual(E.evaluate(r.ast, { a: 4, x: 2 }), 12);
});

check('user functions can be referenced when known', () => {
  const r = E.compile('u(x)+1', { functions: ['u'] });
  assert.strictEqual(r.ast.type, 'binary');
  assert.strictEqual(r.ast.left.type, 'call');
  assert.strictEqual(E.evaluate(r.ast, { x: 2, u: v => v * 10 }), 21);
});

check('f(x) = 17y has no multiplication dot', () => {
  assert.strictEqual(latex('f(x)=17y'), 'f\\left(x\\right)=17y');
});

check('function powers: sin^2(x) and f^2(x)', () => {
  const sin = E.compile('sin^2(pi/2)');
  assert.strictEqual(sin.latex, '{\\sin\\left(\\frac{\\pi}{2}\\right)}^{2}');
  assert.ok(Math.abs(E.evaluate(sin.ast, {}) - 1) < 1e-12);

  const f = E.compile('f^2(x)');
  assert.strictEqual(E.evaluate(f.ast, { x: 3, f: v => v + 1 }), 16);
});

check('nested calls: f(g(x))', () => {
  const r = E.compile('f(g(x))');
  assert.strictEqual(E.evaluate(r.ast, { x: 2, f: v => v * v, g: v => v + 1 }), 9);
});

check('log bases', () => {
  for (const src of ['log_2(8)', 'log₂(8)', '\\log_{2}(8)']) {
    const r = E.compile(src);
    assert.strictEqual(r.latex, '\\log_{2}\\left(8\\right)');
    assert.ok(Math.abs(E.evaluate(r.ast, {}) - 3) < 1e-12);
  }
  const r = E.compile('log_2(x)');
  assert.ok(Math.abs(E.evaluate(r.ast, { x: 8 }) - 3) < 1e-12);
});

check('absolute value bars', () => {
  const r = E.compile('|x-3|');
  assert.strictEqual(r.latex, '\\left|x-3\\right|');
  assert.strictEqual(E.evaluate(r.ast, { x: 2 }), 1);
  assert.strictEqual(E.compile('||x|-1|').latex, '\\left|\\left|x\\right|-1\\right|');
});

check('unicode and Bulgarian function names', () => {
  assert.strictEqual(E.evaluate(E.compile('x² + 2x + 1').ast, { x: 2 }), 9);
  assert.strictEqual(E.evaluate(E.compile('√(x²+1)').ast, { x: 3 }), Math.sqrt(10));
  assert.ok(Math.abs(E.evaluate(E.compile('tg(pi/4)').ast, {}) - 1) < 1e-12);
  assert.strictEqual(E.evaluate(E.compile('log₂(8)').ast, {}), 3);
});

check('LaTeX normalization of fractions, roots and logs', () => {
  assert.strictEqual(latex('\\frac{1}{2}'), '\\frac{1}{2}');
  assert.strictEqual(latex('\\sqrt{x}'), '\\sqrt{x}');
  assert.strictEqual(latex('\\sqrt[3]{8}'), '{8}^{\\frac{1}{3}}');
  assert.strictEqual(latex('\\log_{2}(x)'), '\\log_{2}\\left(x\\right)');
});

check('implicit multiplication is compact and explicit * keeps the dot', () => {
  assert.strictEqual(latex('2x'), '2x');
  assert.strictEqual(latex('2*x'), '2\\cdot x');
  assert.strictEqual(latex('(x+1)(x-1)'), '\\left(x+1\\right)\\left(x-1\\right)');
  assert.strictEqual(latex('x(x+1)(x-1)'), 'x\\left(x+1\\right)\\left(x-1\\right)');
  assert.strictEqual(latex('pi(x+1)'), '\\pi\\left(x+1\\right)');
  assert.strictEqual(latex('2e'), '2e');
});

check('precedence is preserved in LaTeX', () => {
  assert.strictEqual(latex('-(x+1)'), '-\\left(x+1\\right)');
  assert.strictEqual(latex('(x+1)^2'), '{\\left(x+1\\right)}^{2}');
  assert.strictEqual(latex('(x^2)^3'), '{\\left({x}^{2}\\right)}^{3}');
  assert.strictEqual(latex('x^2y'), '{x}^{2}y');
  assert.strictEqual(latex('x*-y'), 'x\\cdot \\left(-y\\right)');
  assert.strictEqual(latex('(x+1)(x-1)'), '\\left(x+1\\right)\\left(x-1\\right)');
});

check('relations have safe LaTeX spacing', () => {
  assert.strictEqual(latex('x<=y'), 'x\\le y');
  assert.strictEqual(latex('x!=y'), 'x\\ne y');
  assert.strictEqual(latex('x^2+y^2=25'), '{x}^{2}+{y}^{2}=25');
});

check('Greek symbols become LaTeX variables', () => {
  assert.strictEqual(latex('α+βx'), '\\alpha+\\beta x');
});

check('syntax errors are reported, not silently swallowed', () => {
  assert.throws(() => E.compile('f(x'), /затваряща|Липсва/);
  assert.throws(() => E.compile(''), /празен/);
  assert.throws(() => E.compile('sin()'), /поне един аргумент/);
});

console.log('\n' + passed + ' tests passed');
