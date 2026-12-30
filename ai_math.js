/* ═══════════════════════════════════════════════════════════════
   ai_math.js — попъп математическа клавиатура за AI чата.

   Пишеш формула в малък composer, виждаш KaTeX преглед и с
   „Вмъкни в чата“ тя влиза в aiAssistantInput като $...$.
   ═══════════════════════════════════════════════════════════════ */
(function () {
  'use strict';

  const E = window.MathEngine;

  /* § в tex е позицията на курсора след вмъкване. */
  const KEY_BUTTONS = [
    { label: 'x²', tex: 'x^{§}' },
    { label: 'xₙ', tex: 'x_{§}' },
    { label: '√', tex: '\\sqrt{§}' },
    { label: 'a/b', tex: '\\frac{§}{}' },
    { label: 'π', tex: '\\pi' },
    { label: 'α', tex: '\\alpha' },
    { label: 'β', tex: '\\beta' },
    { label: 'θ', tex: '\\theta' },
    { label: '∞', tex: '\\infty' },
    { label: '≤', tex: '\\le' },
    { label: '≥', tex: '\\ge' },
    { label: '≠', tex: '\\ne' },
    { label: '±', tex: '\\pm' },
    { label: '→', tex: '\\to' },
    { label: 'sin', tex: '\\sin(§)' },
    { label: 'cos', tex: '\\cos(§)' },
    { label: 'tan', tex: '\\tan(§)' },
    { label: 'ln', tex: '\\ln(§)' },
    { label: 'log', tex: '\\log_{10}(§)' },
    { label: 'lim', tex: '\\lim_{§ \\to 0}' },
    { label: '∑', tex: '\\sum_{§}^{}' },
    { label: '∫', tex: '\\int_{§}^{}' },
    { label: '( )', tex: '\\left(§ \\right)' },
    { label: 'x̄', tex: '\\overline{§}' },
    { label: 'x⃗', tex: '\\vec{§}' },
    { label: 'ℝ', tex: '\\mathbb{R}' },
    { label: '∈', tex: '\\in' },
    { label: '⊂', tex: '\\subset' },
    { label: '∪', tex: '\\cup' },
    { label: '∩', tex: '\\cap' },
    { label: '⇒', tex: '\\Rightarrow' },
    { label: '⇔', tex: '\\Leftrightarrow' },
    { label: '|x|', tex: '\\left|§\\right|' },
    { label: '·', tex: '\\cdot' },
    { label: 'f(x)', tex: 'f(§)' },
    { label: 'log₂', tex: 'log_2(§)' },
  ];

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function toast(msg, icon) {
    try {
      if (window.Utils && typeof Utils.toast === 'function') Utils.toast(msg, icon || 'sigma');
    } catch (e) {}
  }

  const AIMath = {
    inited: false,
    pop: null,
    btn: null,
    input: null,
    preview: null,
    errorEl: null,
    keysEl: null,
    insertBtn: null,
    wrapChk: null,
    range: null,

    init() {
      if (this.inited) return;
      this.pop = document.getElementById('aiMathPop');
      this.btn = document.getElementById('aiMathBtn');
      this.input = document.getElementById('aiMathInput');
      this.preview = document.getElementById('aiMathPreview');
      this.errorEl = document.getElementById('aiMathError');
      this.keysEl = document.getElementById('aiMathKeys');
      this.insertBtn = document.getElementById('aiMathInsertBtn');
      this.wrapChk = document.getElementById('aiMathWrap');
      if (!this.pop || !this.input) return;

      this.keysEl.innerHTML = KEY_BUTTONS.map(b =>
        `<button type="button" data-tex="${esc(b.tex)}" title="${esc(b.tex.replace('§', ''))}">${esc(b.label)}</button>`
      ).join('');

      this.keysEl.addEventListener('mousedown', e => {
        if (e.target.closest('button')) e.preventDefault();
      });
      this.keysEl.addEventListener('click', e => {
        const button = e.target.closest('button[data-tex]');
        if (!button) return;
        e.preventDefault();
        this.insertSnippet(button.dataset.tex);
      });

      this.input.addEventListener('input', () => this.updatePreview());
      this.input.addEventListener('keydown', e => {
        if (e.key === 'Enter') {
          e.preventDefault();
          this.insertIntoChat();
        } else if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          this.close(true);
        }
      });
      if (this.insertBtn) {
        this.insertBtn.addEventListener('click', () => this.insertIntoChat());
      }

      // Затваряне при клик извън попъпа.
      document.addEventListener('pointerdown', e => {
        if (!this.isOpen()) return;
        if (this.pop.contains(e.target)) return;
        if (this.btn && this.btn.contains(e.target)) return;
        this.close();
      });
      document.addEventListener('keydown', e => {
        if (e.key === 'Escape' && this.isOpen()) {
          e.preventDefault();
          e.stopPropagation();
          this.close(true);
        }
      }, true);

      this.input.value = '';
      this.updatePreview();
      this.inited = true;
    },

    isOpen() {
      return !!(this.pop && this.pop.classList.contains('open'));
    },

    toggle() {
      if (!this.inited) this.init();
      if (this.isOpen()) this.close(true);
      else this.open();
    },

    open() {
      if (!this.inited) this.init();
      const ta = document.getElementById('aiAssistantInput');
      this.range = ta
        ? { start: ta.selectionStart == null ? ta.value.length : ta.selectionStart,
            end: ta.selectionEnd == null ? ta.value.length : ta.selectionEnd }
        : null;

      const selected = ta && this.range
        ? ta.value.slice(this.range.start, this.range.end).trim()
        : '';
      // Ако е селектирана формула, започни редакцията с нея.
      // Ако е селектиран обикновен текст, не го затривай — вмъкни след него.
      if (selected && this._looksLikeMath(selected)) {
        this.input.value = selected;
      } else {
        this.input.value = '';
        if (selected && this.range) {
          this.range = { start: this.range.end, end: this.range.end };
        }
      }

      this.pop.classList.add('open');
      this.pop.setAttribute('aria-hidden', 'false');
      if (this.btn) this.btn.classList.add('active');
      this.updatePreview();
      setTimeout(() => {
        try {
          this.input.focus();
          this.input.select();
        } catch (e) {}
      }, 0);
      if (window.Utils && Utils.refreshIcons) Utils.refreshIcons();
    },

    close(focusChat) {
      if (!this.isOpen()) return;
      this.pop.classList.remove('open');
      this.pop.setAttribute('aria-hidden', 'true');
      if (this.btn) this.btn.classList.remove('active');
      if (focusChat) {
        const ta = document.getElementById('aiAssistantInput');
        if (ta) ta.focus();
      }
    },

    _looksLikeMath(s) {
      if (!s || s.length > 240 || /\n/.test(s)) return false;
      // Не подменяй обикновена кирилска проза с формула.
      if (/[А-Яа-я]{3,}/.test(s)) return false;
      return /[0-9\\^_=+\-*/()[\]{}<>]/.test(s);
    },

    insertSnippet(tex) {
      const value = this.input.value;
      const start = this.input.selectionStart == null ? value.length : this.input.selectionStart;
      const end = this.input.selectionEnd == null ? start : this.input.selectionEnd;
      const marker = tex.indexOf('§');
      const clean = tex.replace('§', '');
      const cursor = start + (marker >= 0 ? marker : clean.length);
      this.input.value = value.slice(0, start) + clean + value.slice(end);
      this.input.focus();
      try { this.input.setSelectionRange(cursor, cursor); } catch (e) {}
      this.updatePreview();
    },

    compose(raw) {
      // Маха евентуални външни $..., за да не се получи $$...$$.
      let text = String(raw == null ? '' : raw).trim();
      text = text.replace(/^\$+/, '').replace(/\$+$/, '').trim();
      if (!text) return { latex: '', error: '' };

      let latex = text;
      // Ръчният LaTeX (с \frac, \sum, \left…) се оставя точно както е.
      // Иначе компилаторът може да го прочете превратно. Обикновените
      // изрази минават през MathEngine, за да станат f(x), \frac, \sqrt…
      const hasLatexCommand = /\\[A-Za-z]+|\\[\[\](){},;!]/.test(text);
      if (E && !hasLatexCommand) {
        try {
          latex = E.compile(text).latex;
        } catch (e) {
          latex = text;
        }
      }

      let error = '';
      if (window.katex && typeof window.katex.renderToString === 'function') {
        try {
          window.katex.renderToString(latex, {
            throwOnError: true,
            strict: 'ignore',
            displayMode: false,
          });
        } catch (e) {
          error = (e && e.message) || 'Невалиден математически израз';
        }
      }
      return { latex, error };
    },

    updatePreview() {
      if (!this.input) return;
      const raw = this.input.value.trim();
      if (!raw) {
        if (this.preview) {
          this.preview.innerHTML = '<span class="ai-math-hint">Напиши формула или използвай клавиатурата по-долу</span>';
        }
        if (this.errorEl) this.errorEl.textContent = '';
        if (this.insertBtn) this.insertBtn.disabled = true;
        return;
      }

      const { latex, error } = this.compose(raw);
      if (this.preview) {
        if (window.katex && typeof window.katex.render === 'function') {
          try {
            window.katex.render(latex, this.preview, {
              throwOnError: false,
              strict: 'ignore',
              displayMode: false,
            });
          } catch (e) {
            this.preview.textContent = latex;
          }
        } else {
          this.preview.textContent = latex;
        }
      }
      if (this.errorEl) this.errorEl.textContent = error;
      if (this.insertBtn) this.insertBtn.disabled = !!error;
    },

    insertIntoChat() {
      const raw = this.input.value.trim();
      if (!raw) return;

      const { latex, error } = this.compose(raw);
      if (error) {
        if (this.errorEl) this.errorEl.textContent = error;
        return;
      }

      const ta = document.getElementById('aiAssistantInput');
      if (!ta) return;

      const range = this.range || { start: ta.value.length, end: ta.value.length };
      const before = ta.value.slice(0, range.start);
      const after = ta.value.slice(range.end);
      const wrap = !this.wrapChk || this.wrapChk.checked;
      let insertion = wrap ? '$' + latex + '$' : latex;

      // Малко въздух, ако формулата е слепена за текст.
      if (before && !/[\s(]$/.test(before) && /[A-Za-z0-9А-Яа-я)]$/.test(before)) {
        insertion = ' ' + insertion;
      }
      if (after && /^[A-Za-z0-9А-Яа-я(]/.test(after)) insertion += ' ';

      ta.value = before + insertion + after;
      const pos = before.length + insertion.length;
      this.close(false);
      ta.focus();
      try { ta.setSelectionRange(pos, pos); } catch (e) {}
      ta.dispatchEvent(new Event('input', { bubbles: true }));
      toast('Формулата е вмъкната в чата', 'sigma');
    },
  };

  window.AIMath = AIMath;
})();
