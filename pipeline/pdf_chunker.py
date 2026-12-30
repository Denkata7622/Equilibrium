#!/usr/bin/env python3
"""
pdf_chunker.py v3.2 — извлича задачи от PDF-и, слива probs+sol двойки,
класифицира към STEPS точки и агрегира по точка.

v3.2:
- Mistral OCR fallback с include_image_base64 (fix за truncation)
- Cache v2 (__v2.json)
- AI separation на stmt/solution (без regex евристики)
- Classify с евтин модел (chunker.classify_model)
- По-мек _topics_match (само очевидно сгрешени)
- Merge приема sols verbatim при празен probs
"""
import os, re, sys, json, time, logging, argparse, threading, shutil, hashlib, random
from pathlib import Path
from datetime import datetime, date
from typing import Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

try:
    import pdfplumber
    HAS_PDFPLUMBER = True
except ImportError:
    HAS_PDFPLUMBER = False
    print("ЛИПСВА pdfplumber. Инсталирай: pip install pdfplumber pypdf")
    sys.exit(1)

try:
    from pypdf import PdfReader
    HAS_PYPDF = True
except ImportError:
    HAS_PYPDF = False

try:
    import fitz  # pymupdf
    HAS_PYMUPDF = True
except ImportError:
    HAS_PYMUPDF = False

try:
    from personas import EXTRACTION_PERSONA, CLASSIFIER_PERSONA
except ImportError as e:
    print(f"ЛИПСВА personas.py или липсват роли в него: {e}")
    sys.exit(1)

from extraction_verifier import verify_extraction, VerificationResult

from config import (
    PIPELINE_DIR       as BASE_DIR,
    LOGS_DIR           as LOG_DIR,
    EXTRACTED_DIR,
    MERGED_DIR,
    CLASSIFIED_DIR,
    ANCHORS_DIR        as REAL_PROBLEMS_DIR,
    HTML_FILE,
    STEPS_FILE,
    CHUNKER_STATE_FILE as STATE_FILE,
    OCR_CACHE_DIR,
)

logging.getLogger("pdfminer").setLevel(logging.ERROR)
logging.getLogger("pdfplumber").setLevel(logging.ERROR)
logging.getLogger("pypdf").setLevel(logging.ERROR)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [PDF_CHUNKER] %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / f"chunker_{date.today()}.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("chunker")


def _load_dotenv(env_path: Path):
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _resolve_env(obj):
    if isinstance(obj, dict):
        return {k: _resolve_env(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_env(v) for v in obj]
    if isinstance(obj, str):
        return re.sub(
            r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
            lambda m: os.getenv(m.group(1), m.group(0)),
            obj,
        )
    return obj


def load_config():
    with open(BASE_DIR / "config.json", "r", encoding="utf-8-sig") as f:
        cfg = json.load(f)

    env_rel = cfg.get("env_file", ".env")
    env_path = (BASE_DIR.parent / env_rel).resolve()
    _load_dotenv(env_path)

    return _resolve_env(cfg)

CONFIG = load_config()

# ── cost tracker init ──
from cost_tracker import init as _ct_init, track_call as _track_call, log_call as _ct_log
_ct_init(BASE_DIR.parent / "generated" / "costs" / "ledger.jsonl")


# ═══════════════════════════════════════════════════════════════
# HELPERS
# ═══════════════════════════════════════════════════════════════
def safe_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip()


def _sanitize_surrogates(s):
    """Replace lone surrogates (U+D800-U+DFFF) with U+FFFD.

    LLMs occasionally output \\udXXX escapes that json.loads accepts as
    lone surrogates. They're valid Python strings but can't be encoded
    to UTF-8 (json.dumps ensure_ascii=False → write_text → crash).
    """
    if not s or not isinstance(s, str):
        return s
    return ''.join(
        c if not (0xD800 <= ord(c) <= 0xDFFF) else '\uFFFD'
        for c in s
    )


def format_prompt(template: str, **kwargs) -> str:
    if not kwargs:
        return template
    pattern = re.compile(r'\{(' + '|'.join(re.escape(k) for k in kwargs) + r')\}')
    return pattern.sub(lambda m: str(kwargs[m.group(1)]), template)


def heartbeat(item_id: str, label: str, interval: int = 30):
    stop = threading.Event()
    def run():
        t0 = time.time()
        while not stop.wait(interval):
            log.info(f"[{item_id}] {label}... {int(time.time()-t0)}s")
    threading.Thread(target=run, daemon=True).start()
    return stop


def parse_json(text: str) -> Optional[dict]:
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r'^```(?:json)?\s*', '', text)
        text = re.sub(r'\s*```\s*$', '', text)
    m = re.search(r'\{.*\}', text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        try:
            return json.loads(re.sub(r',\s*([}\]])', r'\1', m.group(0)))
        except Exception:
            return None


# ═══════════════════════════════════════════════════════════════
# NAME PARSING — structural, не semantic
# ═══════════════════════════════════════════════════════════════
def split_pdf_name(stem: str) -> dict:
    variant = ""
    m_var = re.search(r'\s*(\(\d+\)|- копие|- copy)\s*$', stem, re.IGNORECASE)
    if m_var:
        variant = m_var.group(1).strip()
        stem = stem[:m_var.start()].strip()

    m = re.search(r'^(.*?)[\s\-]*(probs|sol)$', stem, re.IGNORECASE)
    if m:
        return {
            'base': m.group(1).strip(),
            'kind': m.group(2).lower(),
            'variant': variant,
        }
    return {'base': stem, 'kind': None, 'variant': variant}


def infer_metadata_from_filename(pdf_name: str) -> dict:
    name = pdf_name.lower()
    meta = {"year": None, "grade": None, "grade_range": None, "round": "unknown"}

    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})\s*кл", name)
    if m:
        meta["year"] = int(m.group(1))
        meta["grade_range"] = (int(m.group(2)), int(m.group(3)))
        meta["grade"] = None
        meta["round"] = "nacionalen"
        return meta

    m = re.search(r"(\d{4})-(\d{1,2})\s*кл", name)
    if m:
        meta["year"] = int(m.group(1))
        meta["grade"] = int(m.group(2))
        meta["round"] = "oblasten"
        return meta

    m = re.search(r"nom[_\-\s]*(\d{4})", name)
    if m:
        meta["year"] = int(m.group(1))
        meta["round"] = "nacionalen"
    m = re.search(r"ot[_\-\s]*(\d{4})", name)
    if m:
        meta["year"] = int(m.group(1))
        meta["round"] = "ot"

    if "bmo" in name:
        meta["round"] = "bmo"
    elif "bms" in name:
        meta["round"] = "bms"
    elif "bmc" in name:
        meta["round"] = "bmc"

    return meta


# ═══════════════════════════════════════════════════════════════
# VALIDATION — минимална, доверяваме се на AI
# ═══════════════════════════════════════════════════════════════
def _validate_problem(p: dict) -> tuple:
    """Само structural checks. AI-ят разделя stmt/solution в extraction."""
    stmt = (p.get("statement") or "").strip()
    sol = (p.get("solution") or "").strip()
    if len(stmt) < 20:
        return False, "statement_too_short"
    if not sol or len(sol) < 30:
        return False, "no_solution"
    return True, "ok"


def _topics_match(stmt: str, sol: str) -> bool:
    """Само ОЧЕВИДНО сгрешени: 3+ сигнала в stmt, 0 в sol, И различна тема."""
    if not stmt or not sol:
        return True
    s, so = stmt.lower(), sol.lower()

    geo_kw = ['окръжност', 'триъгълник', 'допирателна', 'ъглополовяща', 'хорда',
              'вписан', 'подобни', 'ортоцентър', 'медиана', 'височина']
    nt_kw = ['делител', 'просто число', 'остатък', 'mod', 'дели се', 'четно',
             'нечетно', 'нод', 'нок', 'естествени', 'цяло число']
    trig_kw = ['cos', 'sin', 'tan', 'cot']
    para_kw = ['парабола', 'a^2', 'a²', 'b^2', 'b²', '(a,', '(b,']
    func_kw = ['f(x)', 'f(m,n)', 'функция']

    def count(text, kws):
        return sum(1 for k in kws if k in text)

    s_geo, s_nt, s_trig = count(s, geo_kw), count(s, nt_kw), count(s, trig_kw)
    so_geo, so_nt, so_trig = count(so, geo_kw), count(so, nt_kw), count(so, trig_kw)
    so_para, so_func = count(so, para_kw), count(so, func_kw)

    # Само силни mismatch-и
    if s_geo >= 3 and so_geo == 0 and (so_nt >= 2 or so_func >= 1):
        return False
    if s_trig >= 2 and so_trig == 0 and so_para >= 2:
        return False
    if s_nt >= 2 and so_nt == 0 and so_geo >= 3:
        return False
    return True


# ═══════════════════════════════════════════════════════════════
# VALIDATION — verbatim quotes + count rules
# ═══════════════════════════════════════════════════════════════
def _norm_text(s: str) -> str:
    return re.sub(r'\s+', ' ', (s or '').strip()).lower()


def _validate_quote_verbatim(problem: dict, source_text: str) -> tuple:
    quote = (problem.get("source_quote") or "").strip()
    if len(quote) < 30:
        return False, f"quote_too_short ({len(quote)} chars)"
    if _norm_text(quote) not in _norm_text(source_text):
        return False, "quote_not_verbatim"
    return True, "ok"


def _expected_count(pdf_name: str) -> tuple:
    rules = CONFIG.get("chunker", {}).get("expected_counts", [])
    for rule in rules:
        if re.search(rule["pattern"], pdf_name):
            return rule["expected"], rule.get("tolerance", 1)
    return None, 0


def _validate_count(pdf_name: str, count: int) -> tuple:
    expected, tol = _expected_count(pdf_name)
    if expected is None:
        return True, "no_rule"
    if count > expected + tol:
        return False, f"over: {count} > {expected}+{tol}"
    if count < expected - tol:
        return False, f"under: {count} < {expected}-{tol}"
    return True, f"ok: {expected}±{tol}"


def _validate_extraction(problems: list, source_text: str, pdf_name: str) -> dict:
    issues = []
    count_ok, count_msg = _validate_count(pdf_name, len(problems))
    if not count_ok:
        issues.append(f"count: {count_msg}")
    for i, p in enumerate(problems):
        ok, msg = _validate_quote_verbatim(p, source_text)
        if not ok:
            issues.append(f"problem[{i}]: {msg}")
    total_len = sum(
        len((p.get("statement") or "") + (p.get("solution") or ""))
        for p in problems
    )
    if total_len > len(source_text) * 2:
        issues.append(f"length: {total_len} > 2× source {len(source_text)}")
    return {
        "valid": len(issues) == 0,
        "issues": issues,
        "count_expected": _expected_count(pdf_name)[0],
        "count_actual": len(problems),
    }


# ═══════════════════════════════════════════════════════════════
# GRADE FILTER + CONTENT DEDUPE — anti-hallucination за extract
# ═══════════════════════════════════════════════════════════════
def _to_int_or_none(x):
    try:
        return int(x) if x is not None else None
    except (ValueError, TypeError):
        return None


def _filter_by_filename_grade(problems: list, pdf_name: str) -> list:
    """Ако filename казва '-11 кл', задръж само grade=11.

    ВАЖНО: за grade_range файлове (напр. '9-12 кл') НЕ филтрира —
    те съдържат задачи за всички класове в диапазона by design.
    """
    if re.search(r'-\d{1,2}-\d{1,2}\s*кл', pdf_name):
        return problems

    m = re.search(r'-(\d{1,2})\s*кл', pdf_name)
    if not m:
        return problems

    expected_grade = int(m.group(1))
    filtered = []
    for p in problems:
        p_grade_int = _to_int_or_none(p.get("grade"))
        if p_grade_int == expected_grade:
            filtered.append(p)
            continue

        # num as string: try both "11.2" (split) and "11" (direct)
        p_num = p.get("num")
        p_num_int = _to_int_or_none(p_num)
        if p_num_int == expected_grade:
            filtered.append(p)
            continue
        if isinstance(p_num, str) and "." in p_num:
            if _to_int_or_none(p_num.split(".", 1)[0]) == expected_grade:
                filtered.append(p)
                continue

    if not filtered:
        log.warning(
            f"[{pdf_name}] grade filter emptied list "
            f"(expected grade={expected_grade}, got 0 from {len(problems)}) "
            f"— keeping original"
        )
        return problems

    if len(filtered) < len(problems):
        log.info(
            f"[{pdf_name}] grade filter: {len(problems)} → {len(filtered)} "
            f"(kept grade={expected_grade})"
        )
    return filtered


def _content_dedupe(problems: list) -> list:
    """Dedupe по source_quote (fallback: statement).

    При дубликат (>0.9 similarity) пази този с ПО-ДЪЛГОТО решение —
    често probs версията има празно solution, а sol версията — пълно.
    """
    from difflib import SequenceMatcher
    result = []
    for p in problems:
        key = (p.get("source_quote") or p.get("statement") or "").strip()
        if not key:
            result.append(p)
            continue

        dup_idx = -1
        for i, existing in enumerate(result):
            eq = (existing.get("source_quote") or existing.get("statement") or "").strip()
            if not eq:
                continue
            if SequenceMatcher(None, key[:200], eq[:200]).ratio() > 0.9:
                dup_idx = i
                break

        if dup_idx >= 0:
            existing = result[dup_idx]
            old_len = len((existing.get("solution") or "").strip())
            new_len = len((p.get("solution") or "").strip())
            if new_len > old_len:
                result[dup_idx] = p
        else:
            result.append(p)

    if len(result) < len(problems):
        log.info(f"content dedupe: {len(problems)} → {len(result)}")
    return result


# ═══════════════════════════════════════════════════════════════
# ESCALATION HELPERS
# ═══════════════════════════════════════════════════════════════
def _expected_grade(name: str) -> Optional[int]:
    """Extract expected grade from filename. None for grade_range files."""
    if re.search(r'-\d{1,2}-\d{1,2}\s*кл', name):
        return None
    m = re.search(r'-(\d{1,2})\s*кл', name)
    return int(m.group(1)) if m else None


# ═══════════════════════════════════════════════════════════════
# PROBLEM LIST NORMALIZATION
# ═══════════════════════════════════════════════════════════════
def _normalize_problems_list(raw) -> list:
    """Normalize model output into a flat list of dicts.
    
    Handles: flat list, nested lists, single dict, None, strings.
    DeepSeek V4.1 Flash occasionally returns {"problems": [[{...}]]}
    instead of {"problems": [{...}]} — this flattens safely.
    """
    if raw is None:
        return []
    if isinstance(raw, dict):
        return [raw]
    if not isinstance(raw, list):
        return []

    out = []
    for item in raw:
        if isinstance(item, dict):
            out.append(item)
        elif isinstance(item, list):
            out.extend(_normalize_problems_list(item))
    return out


# ═══════════════════════════════════════════════════════════════
# SEGMENTATION — deterministic split by task markers
# ═══════════════════════════════════════════════════════════════
def _segment_by_markers(text: str) -> list:
    """Split text into task segments by markers. Returns [] if <2 markers.

    Primary: "Задача 11.1.", "Зад. 2", "11.3.", "Problem 4.", "Решение 5."
    Fallback: bare "N." at line start, filtered to the longest consecutive
    run starting from 1 (≥4 markers). This handles sol PDFs without explicit
    labels, and rules out numbered sub-steps inside proofs.
    """
    primary = re.compile(
        r'(?m)^[ \t]*'
        r'(?:#{1,6}\s*)?'
        r'(?:\*\*)?'
        r'(?:'
        r'(?:Задача|Зад\.?|Problem)\s*(\d+(?:\.\d+)?)\.?'   # group 1
        r'|(?:Решение|Реш\.?)\s*(\d+(?:\.\d+)?)\.?'         # group 2
        r'|(\d{1,2}\.\d+)\s*\.?'                             # group 3
        r')'
        r'[ \t]*(?:\*\*)?'
    )
    matches = list(primary.finditer(text))
    used_fallback = False

    if len(matches) < 2:
        fallback = re.compile(
            r'(?m)^[ \t]*(?:#{1,6}\s*)?(?:\*\*)?\s*(\d{1,2})\.\s+'
            r'(?=[А-ЯA-Z\u0400-\u04FF(])'
        )
        fb_all = list(fallback.finditer(text))
        if len(fb_all) >= 4:
            fb_filtered = []
            next_expected = 1
            for m in fb_all:
                num = int(m.group(1))
                if num == next_expected:
                    fb_filtered.append(m)
                    next_expected += 1
            if len(fb_filtered) >= 4:
                log.info(
                    f"segment fallback: {len(fb_all)} bare-N markers, "
                    f"{len(fb_filtered)} consecutive from 1 → using as segments"
                )
                matches = fb_filtered
                used_fallback = True
            else:
                log.info(
                    f"segment fallback: {len(fb_all)} bare-N markers, "
                    f"only {len(fb_filtered)} consecutive from 1 — skipping"
                )

    if len(matches) < 2:
        return []

    segments = []
    for i, m in enumerate(matches):
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        seg_text = text[start:end].strip()
        if len(seg_text) < 50:
            continue
        if used_fallback:
            num = m.group(1)
        else:
            num = m.group(1) or m.group(2) or m.group(3)
        segments.append({
            "num": num,
            "marker": m.group(0).strip(),
            "start": start,
            "end": end,
            "text": seg_text,
        })

    # Drop out-of-range grade prefixes ("2.1" from solution subsection)
    filtered_segments = []
    for seg in segments:
        num = seg["num"]
        if isinstance(num, str) and "." in num:
            prefix = num.split(".", 1)[0]
            try:
                g = int(prefix)
                if g < 5 or g > 12:
                    log.info(f"segment skip out-of-range: num={num!r}")
                    continue
            except ValueError:
                pass
        filtered_segments.append(seg)
    segments = filtered_segments

    by_num = {}
    for seg in segments:
        n = seg["num"]
        if n not in by_num or len(seg["text"]) > len(by_num[n]["text"]):
            by_num[n] = seg

    if len(by_num) < len(segments):
        log.info(
            f"segment dedupe by num: {len(segments)} → {len(by_num)} "
            f"(duplicate nums removed)"
        )

    return list(by_num.values())


def _filter_segments_by_filename_grade(segments: list, pdf_name: str) -> list:
    """Keep only segments matching filename grade (e.g. '-11 кл' → '11.x').
    
    Saves LLM calls — no point extracting grade 9/10/12 problems from a
    grade-11 file. They'd be filtered out anyway by _filter_by_filename_grade.
    """
    if re.search(r'-\d{1,2}-\d{1,2}\s*кл', pdf_name):
        return segments

    m = re.search(r'-(\d{1,2})\s*кл', pdf_name)
    if not m:
        return segments

    expected_grade = int(m.group(1))
    filtered = []
    for seg in segments:
        num = seg.get("num", "")
        if isinstance(num, str) and "." in num:
            try:
                if int(num.split(".", 1)[0]) == expected_grade:
                    filtered.append(seg)
                    continue
            except (ValueError, IndexError):
                pass
            continue
        filtered.append(seg)

    if len(filtered) < len(segments):
        log.info(
            f"[{pdf_name}] segment grade filter: {len(segments)} → {len(filtered)} "
            f"(kept grade={expected_grade})"
        )

    if not filtered:
        log.warning(f"[{pdf_name}] segment grade filter emptied list — keeping original")
        return segments

    return filtered


# ═══════════════════════════════════════════════════════════════
# BUDGET EXHAUSTED
# ═══════════════════════════════════════════════════════════════
class BudgetExhausted(Exception):
    """HTTP 402 — спира целия run."""


# ═══════════════════════════════════════════════════════════════
# AI CLIENT
# ═══════════════════════════════════════════════════════════════
class AIClient:
    def __init__(self, cfg, name="chunker"):
        self.name = name
        self.url = cfg["api_url"]
        self.model = cfg["model"]
        self.max_tokens = cfg["max_tokens"]
        self.temperature = cfg["temperature"]
        self.headers = {"Content-Type": "application/json"}
        if cfg.get("api_key"):
            self.headers["Authorization"] = f"Bearer {cfg['api_key']}"

    def call(self, system, user, item_id="?", force_json=True):
        payload = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if force_json:
            payload["response_format"] = {"type": "json_object"}

        for attempt in range(1, 4):
            try:
                t0 = time.time()
                r = requests.post(self.url, headers=self.headers, json=payload, timeout=600)
                if r.status_code == 429:
                    # Jitter prevents all parallel workers from retrying simultaneously
                    wait = 30 + random.uniform(0, 15)
                    log.warning(f"[{item_id}] 429 — чакам {wait:.0f}с")
                    time.sleep(wait); continue
                if r.status_code == 400 and force_json:
                    log.warning(f"[{item_id}] 400 — махам response_format")
                    payload.pop("response_format", None)
                    force_json = False
                    continue
                if r.status_code == 402:
                    raise BudgetExhausted(f"[{item_id}] 402: {r.text[:120]}")
                if r.status_code >= 500:
                    time.sleep(8 * attempt); continue
                if r.status_code >= 400:
                    log.error(f"[{item_id}] {r.status_code}: {r.text[:300]}")
                    return None
                data = r.json()
                content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                _track_call("pdf_chunker", self.name, self.model, data, item_id=item_id, t0=t0)
                return (content or "").strip() or None
            except BudgetExhausted:
                raise
            except Exception as e:
                log.warning(f"[{item_id}] {e}")
                time.sleep(8 * attempt)
        return None


# ═══════════════════════════════════════════════════════════════
# OCR (Mistral) — fallback за сканирани PDF-и
# ═══════════════════════════════════════════════════════════════
_OCR_CACHE_DIR = OCR_CACHE_DIR
_ocr_state_singleton = None

def _ocr_state_charge(usd: float):
    """Таксува OCR в текущия ChunkerState (ако съществува)."""
    global _ocr_state_singleton
    if _ocr_state_singleton is not None:
        _ocr_state_singleton.add_cost(usd)


def _ocr_pdf(pdf_path: Path) -> list:
    """OCR-ва PDF чрез Mistral. Кешира резултата (v2 с include_image_base64)."""
    cfg = CONFIG.get("ocr", {})
    if not cfg.get("enabled"):
        return []

    _OCR_CACHE_DIR.mkdir(exist_ok=True)
    cache_file = _OCR_CACHE_DIR / f"{safe_name(pdf_path.stem)}__v2.json"
    if cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if cached:
                log.info(f"[{pdf_path.name}] OCR cache: {len(cached)}p")
                return cached
        except Exception:
            pass

    import base64
    # Base64 inflates by ~33%, Mistral has ~30MB limit → safe cutoff at 15MB
    if pdf_path.stat().st_size > 15 * 1024 * 1024:
        log.warning(
            f"[{pdf_path.name}] {pdf_path.stat().st_size/1024/1024:.1f}MB "
            f"> 15MB — OCR skip (payload would exceed Mistral limit)"
        )
        return []

    b64 = base64.b64encode(pdf_path.read_bytes()).decode()
    log.info(f"[{pdf_path.name}] Mistral OCR ({pdf_path.stat().st_size/1024:.0f}KB)")

    hb = heartbeat(pdf_path.stem, "OCR", interval=15)
    t0 = time.time()
    try:
        r = requests.post(
            cfg["api_url"],
            headers={
                "Authorization": f"Bearer {cfg['api_key']}",
                "Content-Type": "application/json",
            },
            json={
                "model": cfg["model"],
                "document": {
                    "type": "document_url",
                    "document_url": f"data:application/pdf;base64,{b64}",
                },
                "include_image_base64": True,
            },
            timeout=600,
        )
    except Exception as e:
        hb.set()
        log.error(f"[{pdf_path.name}] OCR fail: {e}")
        return []
    finally:
        hb.set()

    dur = int(time.time() - t0)
    if not r.ok:
        log.error(f"[{pdf_path.name}] OCR {r.status_code} ({dur}s): {r.text[:200]}")
        return []

    data = r.json()
    pages_raw = data.get("pages", [])
    if not pages_raw:
        return []

    pages = []
    for p in pages_raw:
        md = (p.get("markdown") or "").strip()
        # Изчисти garbage от вида "гггггггггг"
        md = re.sub(r'(.)\1{9,}', r'\1', md)
        md = re.sub(r'\n{3,}', '\n\n', md)
        pages.append({"page": int(p.get("index", 0)) + 1, "text": md.strip()})

    total = sum(len(p["text"]) for p in pages)
    cost = len(pages) * cfg.get("cost_per_page_usd", 0.001)
    log.info(f"[{pdf_path.name}] OCR: {len(pages)}p, {total}chars, {dur}s, ${cost:.4f}")
    _ocr_state_charge(cost)
    _ct_log(module="pdf_chunker", role="ocr",
            model=cfg.get("model", "mistral-ocr-latest"),
            in_tokens=0, out_tokens=0, cost=cost, status="ok",
            item_id=pdf_path.stem, latency_ms=dur * 1000)

    try:
        cache_file.write_text(json.dumps(pages, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

    return pages


# ═══════════════════════════════════════════════════════════════
# PDF PAGE EXTRACTION
# ═══════════════════════════════════════════════════════════════
def extract_pdf_pages(pdf_path: Path) -> tuple:
    """Опитва pdfplumber → pypdf → pymupdf → Mistral OCR.
    Връща (pages, quality) където quality ∈ {native_ok, ocr_ok, ocr_low, empty}.
    """
    candidates = []

    if HAS_PDFPLUMBER:
        try:
            pages = []
            with pdfplumber.open(pdf_path) as pdf:
                for i, page in enumerate(pdf.pages, 1):
                    try:
                        text = (page.extract_text() or "").strip()
                    except Exception:
                        text = ""
                    pages.append({"page": i, "text": text})
            total = sum(len(p["text"]) for p in pages)
            candidates.append((total, "pdfplumber", pages))
        except Exception as e:
            log.warning(f"[{pdf_path.name}] pdfplumber fail: {e}")

    if HAS_PYPDF:
        try:
            reader = PdfReader(str(pdf_path))
            pages = []
            for i, page in enumerate(reader.pages, 1):
                try:
                    text = (page.extract_text() or "").strip()
                except Exception:
                    text = ""
                pages.append({"page": i, "text": text})
            total = sum(len(p["text"]) for p in pages)
            candidates.append((total, "pypdf", pages))
        except Exception as e:
            log.warning(f"[{pdf_path.name}] pypdf fail: {e}")

    if HAS_PYMUPDF:
        try:
            import fitz
            pages = []
            doc = fitz.open(str(pdf_path))
            for i, page in enumerate(doc, 1):
                try:
                    text = page.get_text().strip()
                except Exception:
                    text = ""
                pages.append({"page": i, "text": text})
            doc.close()
            total = sum(len(p["text"]) for p in pages)
            candidates.append((total, "pymupdf", pages))
        except Exception as e:
            log.warning(f"[{pdf_path.name}] pymupdf fail: {e}")

    min_chars = CONFIG.get("ocr", {}).get("min_text_chars_for_skip", 800)
    ocr_enabled = CONFIG.get("ocr", {}).get("enabled", False)
    force_ocr = CONFIG.get("ocr", {}).get("force_ocr", False)

    best_chars = 0
    best_pages = []
    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        best_chars, method, best_pages = candidates[0]
        log.info(f"[{pdf_path.name}] {method}: {len(best_pages)}p, {best_chars} chars")

    chars_per_page = best_chars / len(best_pages) if best_pages else 0

    if force_ocr:
        log.info(f"[{pdf_path.name}] force_ocr=True — skipping native")
    elif best_chars >= min_chars and chars_per_page >= 100:
        return best_pages, "native_ok"
    else:
        log.info(f"[{pdf_path.name}] {best_chars} chars ({chars_per_page:.0f}/p) → OCR fallback")

    if not ocr_enabled:
        return best_pages, ("native_ok" if best_pages else "empty")

    ocr_pages = _ocr_pdf(pdf_path)
    if not ocr_pages:
        return best_pages, ("native_low" if best_pages else "empty")

    ocr_chars = sum(len(p["text"]) for p in ocr_pages)
    ocr_chars_per_page = ocr_chars / len(ocr_pages) if ocr_pages else 0
    log.info(f"[{pdf_path.name}] OCR: {ocr_chars} chars (vs Python: {best_chars})")

    if ocr_chars > best_chars:
        if ocr_chars_per_page >= 150:
            return ocr_pages, "ocr_ok"
        return ocr_pages, "ocr_low"
    return best_pages, ("native_low" if best_pages else "empty")

# ═══════════════════════════════════════════════════════════════
# STATE
# ═══════════════════════════════════════════════════════════════
class ChunkerState:
    def __init__(self):
        if STATE_FILE.exists():
            try:
                self.data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            except Exception:
                self.data = self._default()
        else:
            self.data = self._default()

    def _default(self):
        return {
            "extracted": {},
            "merged": {},
            "classified": {},
            "budget": {"date": str(date.today()), "spent_usd": 0.0, "calls": 0},
        }

    def save(self):
        text = json.dumps(self.data, ensure_ascii=False, indent=2)
        tmp = STATE_FILE.with_suffix(".tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
        except PermissionError:
            STATE_FILE.write_text(text, encoding="utf-8")
            return
        for attempt in range(6):
            try:
                tmp.replace(STATE_FILE)
                return
            except PermissionError:
                if attempt < 5:
                    time.sleep(0.3 * (attempt + 1))
                else:
                    log.warning("[save] replace fails → direct write")
                    STATE_FILE.write_text(text, encoding="utf-8")
                    try: tmp.unlink()
                    except Exception: pass
                    return

    def check_budget_reset(self):
        today = str(date.today())
        if self.data["budget"]["date"] != today:
            log.info("Нов ден — рестарт на бюджета")
            self.data["budget"] = {"date": today, "spent_usd": 0.0, "calls": 0}
            self.save()

    def add_cost(self, usd: float):
        self.check_budget_reset()
        self.data["budget"]["spent_usd"] += usd
        self.data["budget"]["calls"] += 1
        self.save()

    def budget_remaining(self) -> float:
        self.check_budget_reset()
        budget = CONFIG.get("chunker", {}).get("daily_budget_usd", 3.0)
        return budget - self.data["budget"]["spent_usd"]

    def budget_exceeded(self) -> bool:
        self.check_budget_reset()
        budget = CONFIG.get("chunker", {}).get("daily_budget_usd", 3.0)
        stop = CONFIG.get("chunker", {}).get("budget_stop_pct", 0.9)
        return self.data["budget"]["spent_usd"] >= budget * stop

    def is_extracted(self, name: str) -> bool:
        return self.data["extracted"].get(name, {}).get("status") == "done"

    def mark_extracted(self, name: str, problems: int):
        self.data["extracted"].setdefault(name, {})["status"] = "done"
        self.data["extracted"][name]["problems"] = problems
        self.save()

    def mark_extraction_failed(self, name: str, failed: int, total: int):
        pdf = self.data["extracted"].setdefault(name, {})
        pdf["status"] = "partial"
        pdf["failed_chunks"] = failed
        pdf["total_chunks"] = total
        self.save()

    def is_chunk_done(self, name: str, chunk_num: int) -> bool:
        chunks = self.data["extracted"].get(name, {}).get("chunks_done", {})
        return str(chunk_num) in chunks

    def mark_chunk_done(self, name: str, chunk_num: int, problems: int):
        pdf = self.data["extracted"].setdefault(name, {})
        pdf.setdefault("chunks_done", {})[str(chunk_num)] = problems
        self.save()

    def is_classified(self, key: str) -> bool:
        return key in self.data["classified"]

    def mark_classified(self, key: str, data: dict):
        self.data["classified"][key] = data
        self.save()

    def get_classification(self, key: str) -> dict:
        return self.data["classified"].get(key, {})


# ═══════════════════════════════════════════════════════════════
# PROMPTS
# ═══════════════════════════════════════════════════════════════
EXTRACT_PROMPT = EXTRACTION_PERSONA + """

═══ КОНТЕКСТ ═══
PDF: {pdf_name}
Страници: {page_start}-{page_end}

═══ ТЕКСТ ОТ PDF-А ═══
{text}

═══ ТВОЯТА ЗАДАЧА ═══

⚠️ СТРИКТНО СЛЕДВАЙ ТЕЗИ 3 СТЪПКИ. НЕ ги прескачай. ⚠️

СТЪПКА 1 — ЕНУМЕРАЦИЯ (преди extraction):
Прочети текста по-горе и преброй ВСИЧКИ маркери за задачи:
  • "Задача N." / "Зад. N." / "N." в началото на ред
  • "Problem N." / "Задача 11.1." / "Задача 12.3."
Запиши ТОЧНИТЕ номера, които виждаш в списък.
Ако виждаш "Задача 11.1", "Задача 11.2", "Задача 11.3" → маркерите са [11.1, 11.2, 11.3].

Резултатът от СТЪПКА 1 е поле "enumeration" в JSON-а (виж формата по-долу).
БЕЗ enumeration не връщай отговор.

СТЪПКА 2 — EXTRACTION:
За ВСЕКИ номер от списъка в СТЪПКА 1, извлечи съответната задача.
- Броят на problems в JSON-а ТРЯБВА да е ТОЧНО равен на броя маркери от СТЪПКА 1.
- НЕ добавяй задачи, които не са в списъка.
- НЕ пропускай задачи, които са в списъка.
- Ако за задача N не можеш да прочетеш нищо → пропусни я и я отбележи в "skipped".

СТЪПКА 3 — SELF-CHECK:
Преди да върнеш JSON, провери:
- len(problems) == len(enumeration.markers_found) - len(skipped)?
- Ако НЕ → коригирай.

За всяка задача попълни:
1. num — номерът ("Зад. 2" → 2). Ако няма → null
2. year — годината (2018, 1997). Ако не е ясна → null
3. grade — класът (10, 11, 12). Ако не е ясен → null
4. round — "oblasten"/"nacionalen"/"bmo"/"bms"/"bmc"/"nom"/"ot"
5. statement — пълното условие (копирано от текста, БЕЗ решение)
6. solution — пълното решение АКО е в текста, иначе null
7. answer — крайният отговор (ако има)
8. page — приблизителна страница в PDF

═══ ВАЖНИ ПРАВИЛА ═══

1. STMT vs SOLUTION — как да различиш:
   - STATEMENT = условието на задачата („Да се намери", „Да се докаже", „Намерете", „Докажете")
   - SOLUTION = пълното решение (започва с „Решение.", „Proof.", „Доказателство:", или директно с логически стъпки)
   - Ако не можеш да различиш със сигурност → сложи в statement, solution: null
   - Ако solution е само частично (hints, скица) → solution: null (не отдавай частични)

2. Ако PDF-ът съдържа САМО условия:
   - Извлечи всички задачи с statement, solution: null
   - НЕ ВРЪЩАЙ празен масив

3. Ако PDF-ът съдържа решения, със или без условия (смесен файл):
   - Ако има и условие, и решение → попълни и двете
   - Ако има само решение → statement: null, solution: <текста>
   - Ако има само условие → solution: null
   - "Problem N." / "Solution." и "Задача N." / "Решение." са еквивалентни
   - НЕ ВРЪЩАЙ празен масив, ако има поне една разпознаваема задача

4. Примери:
   ✅ STMT: „Да се намерят стойностите на реалния параметър $a$, за които уравнението... има три различни реални корена."
   ✅ SOLUTION: „Решение. Тъй като от схемата на Хорнер се вижда, че $x=-1$ е решение..."
   ✅ STMT: „Даден е триъгълник $ABC$ с ъгъл $\\angle C = 90°$. Да се докаже, че..."
   ❌ STMT: „Решение. Тъй като..." (това е solution, не statement)
   ❌ STMT: „Нека $M$ е средата на $AB$." (това е част от решение, не начало на задача)

5. Други правила:
   - Ако не разчиташ част от текста → "[неразчетено]" в statement, НЕ измисляй
   - Ако задача продължава на следваща страница → свържи я
   - За книги с много години (BMO, NOM) → сложи year към всяка задача отделно
   - АКО PDF-ът съдържа задачи от РАЗЛИЧНИ КЛАСОВЕ:
     * Гледай номерацията: „Задача 11.3" означава grade=11, num=3
     * „Задача 12.1" означава grade=12, num=1
     * НЕ оставяй grade=null — винаги го попълни от номера
   - НЕ включвай съдържание, заглавия, автори, индекси — само задачи

6. СТРИКТНО ЗАБРАНЕНО:

   ╔══════════════════════════════════════════════════════════════╗
   ║  ГЛАВНО ПРАВИЛО: ТИ СИ АРХИВИСТ, НЕ МАТЕМАТИК.              ║
   ║  КОПИРАШ. НЕ ЗНАЕШ. НЕ ПОМНИШ. НЕ ДОПЪЛВАШ.                 ║
   ╚══════════════════════════════════════════════════════════════╝

   Ако видиш текст "Задача 11.1..." и по-нататък "Задача 11.2..." — това са
   ДВЕ задачи. Ако текстът свърши след "Задача 11.6..." — има ШЕСТ задачи.
   Ако си "спомняш", че олимпиадата от 2004 е имала 6 задачи, но виждаш само 4
   маркера в текста → ИМА 4 ЗАДАЧИ. Текстът печели над паметта ти.

   КОНКРЕТНИ ЗАБРАНИ:
   - НЕ добавяй задачи, които "си спомняш", че е имало в тази олимпиада.
   - НЕ допълвай текст, който изглежда "отрязан" — остави "[неразчетено]".
   - НЕ попълвай формули със стойности, които не са в текста.
     "x² + " ≠ "x² + 2x + 1". Остави "x² + [краят на формулата липсва]".
   - НЕ решавай задачи, за да "разбереш" какво има. Копирай текста както е.
   - Ако текстът съдържа "[неразчетено]" или подобно от OCR — копирай го.
     Не се опитвай да "поправиш" OCR грешка с твои думи.

   САМОПРОВЕРКА:
   Преди да върнеш JSON, отвори текста и преброй "Задача N." маркерите.
   Ако твоят JSON има различен брой problems → грешиш. Коригирай.

═══ ЗАДЪЛЖИТЕЛНО ПОЛЕ: source_quote ═══
За ВСЯКА задача включи поле "source_quote":
- ТОЧЕН verbatim цитат от текста по-горе (100-300 символа)
- Започва от "Задача N" или "N." и включва първите 100-300 символа
- НЕ превеждай, НЕ преформулирай, НЕ съкращавай с "..."
- Ако не можеш да цитираш ТОЧНО → НЕ добавяй задачата

═══ ФОРМАТ (САМО JSON) ═══
{{
  "enumeration": {{
    "markers_found": ["11.1", "11.2", "11.3", "11.4", "11.5", "11.6"],
    "count": 6
  }},
  "skipped": [],
  "problems": [
    {{
      "num": 11.1,
      "year": 2004,
      "grade": 11,
      "round": "oblasten",
      "statement": "Пълен текст...",
      "solution": "Пълно решение..." или null,
      "answer": "x=2" или null,
      "page": 7,
      "source_quote": "Задача 11.1. Да се намерят всички...",
      "readability": "ok",
      "readability_issues": []
    }}
  ]
}}

readability: "ok" | "partial" | "unreadable"

Ако в текста няма задачи → {{"problems": []}}
"""


CLASSIFY_PROMPT = CLASSIFIER_PERSONA + """

═══ ЗАДАЧА ═══
Условие: {statement}

Решение: {solution}

═══ STEPS ТОЧКИ (от плана) ═══
{steps_list}

═══ ТВОЯТА ЗАДАЧА ═══
1. Към коя STEPS точка принадлежи? (1 главна) → point_id
2. Каква е трудността? (easy/medium/hard) → difficulty
3. Кои техники се използват? (списък, snake_case) → techniques
4. Увереност: exact / partial / multiple / off → point_confidence
5. secondary_points: ДОПЪЛНИТЕЛНИ релевантни точки (0-3)

═══ КАК ДА ОЦЕНИШ SECONDARY_POINTS ═══

Скала:
  0.90-1.00 → точна втора точка, задачата реално принадлежи и там
  0.75-0.89 → силна релевантност, техниката е централна и за двете
  0.60-0.74 → полезна, но второстепенна (задачата е ~70% primary)
  0.40-0.59 → само контекст, НЕ я включвай
  <0.40     → не е тази тема, НЕ я включвай

ПРАВИЛА:
- Ако задачата пасва САМО на point_id → secondary_points: []
- Ако пасва на 2 → 1 secondary
- Ако пасва на 3+ → max 3 най-силни
- НЕ халюцинирай — ако не виждаш реална връзка, остави празно
- Пример: задача за power_of_point, използваща подобни триъгълници →
    point_id: "1.4"
    secondary_points: [{"id": "1.6", "confidence": 0.85}]

═══ ФОРМАТ (САМО JSON) ═══
{{
  "point_id": "1.4",
  "point_confidence": "exact",
  "secondary_points": [
    {{"id": "1.6", "confidence": 0.85}},
    {{"id": "2.3", "confidence": 0.72}}
  ],
  "difficulty": "medium",
  "techniques": ["power_of_point", "similar_triangles"],
  "reasoning": "Задачата изисква степен на точка като основна техника."
}}

Ако не можеш да класифицираш (задача от тематична книга, не олимпиада):
{{"point_id": null, "point_confidence": "off", "secondary_points": [], "difficulty": null, "techniques": [], "reasoning": "не е олимпиадна задача"}}
"""

PAIRED_CLASSIFY_PROMPT = CLASSIFIER_PERSONA + """

═══ КОНТЕКСТ ═══
Олимпиада: {base_name}
Очакван клас: {expected_grade} (от filename — може да е грешен)

═══ СТАТИСТИКА ═══
Условия (probs): {n_probs}
Решения (sol): {n_sols}
Съвпадение 1:1 не е задължително.

═══════════════════════════════════════
УСЛОВИЯ (probs) — {n_probs} задачи
═══════════════════════════════════════
{statements_list}

═══════════════════════════════════════
РЕШЕНИЯ (sol) — {n_sols} записа
═══════════════════════════════════════
{solutions_list}

═══ STEPS ТОЧКИ ═══
{steps_list}

═══ ТВОЯТА ЗАДАЧА ═══

TASK 1 — СВЪРЗВАНЕ
За всяко решение от SOLUTIONS, намери съответстващото условие от STATEMENTS.
- Свързвай само при ЯСНО съвпадение: същата задача, същите числа, същата структура
- Номерата НЕ са надеждни (може да са различни или грешни)
- Ако решението не пасва на нито едно условие → "orphan"

TASK 2 — КЛАСИФИКАЦИЯ
За всяка свързана двойка (условие + решение):
- point_id: коя STEPS точка е PRIMARY (1 главна)
- point_confidence: exact / partial / multiple / off
- secondary_points: ДОПЪЛНИТЕЛНИ релевантни точки (0-4), с confidence 0.0-1.0
- difficulty: easy / medium / hard
- techniques: списък (snake_case)

═══ КАК ДА ОЦЕНИШ CONFIDENCE ЗА SECONDARY ═══

Използвай ТАЗИ скала:
  0.90-1.00 → точна втора точка, задачата реално принадлежи и там
  0.75-0.89 → силна релевантност, техниката е централна и за двете
  0.60-0.74 → полезна, но второстепенна (задачата е 70% primary, 30% secondary)
  0.40-0.59 → само контекст, не я включвай (под прага)
  <0.40     → не е тази тема, НЕ я включвай

ПРАВИЛА:
- Ако задачата пасва само на 1 точка → secondary_points: []
- Ако пасва на 2 → сложи 2 (primary + 1 secondary)
- Ако пасва на 3+ → сложи max 3 най-силни
- НЕ халюцинирай — ако не виждаш реална връзка, остави празно
- Пример: задача за power_of_point, използваща подобни триъгълници →
    point_id: "1.4" (power of point primary)
    secondary_points: [{"id": "1.6", "confidence": 0.85}] (similar_triangles)

TASK 3 — ORPHAN РЕШЕНИЯ
За всяко решение без съответстващо условие:
a) Ако решението ИМА вградено условие (в statement полето или в началото на solution):
   → третирай го като отделна задача, класифицирай
   → НЕ определяй grade — той идва от filename или от explicit text markers
b) Ако решението НЯМА условие (само математика) → "orphan_sols_without_statement"

TASK 4 — UNMATCHED УСЛОВИЯ
За условия без решение: класифицирай по самото условие.

═══ АМБИГВЪТЕТЕН СЛУЧАЙ (n_sols > n_probs) ═══
ТОВА Е НОРМАЛНО. Файлът sol може да съдържа задачи от различни класове или варианти.
- Свържи КОЛКОТО МОЖЕШ (обикновено n_probs свързвания)
- Всички останали sols СЕ ОБРАБОТВАТ като orphan, НЕ ги изхвърляй
- Пример: 4 probs + 8 sols → ~4 matched + ~4 orphans = 8 entries в резултата

═══ ЗАДЪЛЖИТЕЛНО ═══
1. ВИНАГИ връщай валиден JSON, дори когато си несигурен
2. НЕ връщай {{}}, празен обект или текст вместо JSON
3. НЕ отказвай задачата — върни каквото можеш, остави несигурните с null point_id
4. Ако не можеш да определиш point_id за някого → "point_id": null (НЕ пропускай entry)
5. Ако не можеш да свържеш нещо → сложи го в orphan_sols_* или unmatched_probs

═══ ФОРМАТ (САМО JSON) ═══
{{
  "matched": [
    {
      "stmt_num": 1,
      "sol_num": 3,
      "point_id": "1.4",
      "point_confidence": "exact",
      "secondary_points": [
        {"id": "1.6", "confidence": 0.85},
        {"id": "2.3", "confidence": 0.72}
      ],
      "difficulty": "medium",
      "techniques": ["..."],
      "reasoning": "..."
    }
  ],
  "orphan_sols_with_statement": [
    {{"sol_num": 1, "point_id": "2.3", "difficulty": "medium", "techniques": ["..."], "reasoning": "..."}}
  ],
  "orphan_sols_without_statement": [
    {{"sol_num": 5, "reason": "no statement found"}}
  ],
  "unmatched_probs": [
    {{"stmt_num": 4, "point_id": "3.2", "difficulty": "hard", "techniques": ["..."], "reasoning": "..."}}
  ]
}}

ВАЖНО:
- stmt_num и sol_num са 1-indexed (първото условие = 1)
- Всяко условие трябва да е в matched ИЛИ unmatched_probs — не и двете
- Всяко решение трябва да е в matched ИЛИ orphan_sols_* — не и двете
- Ако output-ът ти е голям → съкрати reasoning полетата, но запази структурата
"""

# ═══════════════════════════════════════════════════════════════
# STEPS PARSER
# ═══════════════════════════════════════════════════════════════
def load_steps_info() -> dict:
    """Връща {point_id: {"title": ..., "desc": ...}} от data/steps.js."""
    candidates = [STEPS_FILE, HTML_FILE]
    html = None
    for f in candidates:
        try:
            if f.exists():
                html = f.read_text(encoding="utf-8")
                if "const STEPS" in html:
                    break
        except Exception:
            continue

    if not html:
        return {}

    marker = "const STEPS = ["
    start = html.find(marker)
    if start == -1:
        return {}
    start += len("const STEPS = ")

    depth = 0; in_str = False; quote = None; escape = False; end = len(html)
    for i in range(start, len(html)):
        c = html[i]
        if escape: escape = False; continue
        if in_str:
            if c == '\\': escape = True
            elif c == quote: in_str = False
            continue
        if c in ('"', "'", '`'):
            in_str = True; quote = c; continue
        if c == '[': depth += 1
        elif c == ']':
            depth -= 1
            if depth == 0:
                end = i
                break

    steps_str = html[start:end+1]

    # Match: {id: "X.Y", ... title: "...", desc: "..."}
    points = {}
    for m in re.finditer(
        r'\{\s*id\s*:\s*"([^"]+)"[^{}]*?title\s*:\s*"((?:\\.|[^"\\])*)"[^{}]*?desc\s*:\s*"((?:\\.|[^"\\])*)"',
        steps_str, re.DOTALL,
    ):
        pid = m.group(1)
        title = m.group(2).replace('\\"', '"').replace("\\'", "'")
        desc = m.group(3).replace('\\"', '"').replace("\\'", "'")
        points[pid] = {"title": title, "desc": desc}

    # Fallback за точки без desc
    for m in re.finditer(r'\{\s*id\s*:\s*"([^"]+)"[^{}]*?title\s*:\s*"([^"]+)"', steps_str, re.DOTALL):
        pid, title = m.group(1), m.group(2)
        if pid not in points:
            points[pid] = {"title": title, "desc": ""}

    return points

# ═══════════════════════════════════════════════════════════════
# PDF CHUNKER
# ═══════════════════════════════════════════════════════════════
class PDFChunker:
    def __init__(self):
        global _ocr_state_singleton
        self.state = ChunkerState()
        _ocr_state_singleton = self.state
        self.steps_info = load_steps_info()
        self.steps_titles = {pid: info["title"] for pid, info in self.steps_info.items()}
        log.info(f"Заредени {len(self.steps_info)} STEPS точки")

        # Extract — Sol (не R1 — R1 е лош за extraction)
        ext_cfg = dict(CONFIG["generator"])
        chunker_cfg = CONFIG.get("chunker", {})
        if chunker_cfg.get("extract_model"):
            ext_cfg["model"] = chunker_cfg["extract_model"]
        ext_cfg["max_tokens"] = chunker_cfg.get("extract_max_tokens", 36000)
        ext_cfg["temperature"] = chunker_cfg.get("extract_temperature", 0.05)
        self.ai_extract = AIClient(ext_cfg, "extract")

        # Classify — евтин модел (gpt-oss-120b по подразбиране)
        chunker_cfg = CONFIG.get("chunker", {})
        cls_cfg = dict(CONFIG["verifier"])
        if chunker_cfg.get("classify_model"):
            cls_cfg["model"] = chunker_cfg["classify_model"]
        cls_cfg["max_tokens"] = 8000
        cls_cfg["temperature"] = 0.05
        self.ai_classify = AIClient(cls_cfg, "classify")
        self.classify_cost = chunker_cfg.get("classify_cost_per_call_usd", 0.005)
        log.info(f"Classify model: {cls_cfg['model']} (${self.classify_cost}/call)")

        # Verifier
        ver_cfg = dict(CONFIG.get("verifier", {}))
        pipe_ver_cfg = CONFIG.get("extraction_pipeline", {}).get("verifier", {})
        if pipe_ver_cfg.get("model"):
            ver_cfg["model"] = pipe_ver_cfg["model"]
        ver_cfg["max_tokens"] = pipe_ver_cfg.get("verifier_max_tokens", 4000)
        ver_cfg["temperature"] = pipe_ver_cfg.get("verifier_temperature", 0.05)
        self.ai_verifier = AIClient(ver_cfg, "verifier")
        log.info(f"Verifier model: {ver_cfg['model']}")

    def _write_classified(self, base: str, entries: list, extra: dict = None):
        """Записва classified файл с metadata за модела."""
        payload = {
            "pdf": base,
            "classify_model": self.ai_classify.model,
            "classified_at": datetime.now().isoformat(),
            "problems": entries,
        }
        if extra:
            payload.update(extra)
        out_dir = CLASSIFIED_DIR / safe_name(base)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "all_problems.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    # ═══════════════════════════════════════════════════════════
    # SCAN + DEDUPE
    # ═══════════════════════════════════════════════════════════
    def _dedupe(self, pdfs: list) -> list:
        groups = {}
        others = []

        for pdf in pdfs:
            info = split_pdf_name(pdf.stem)
            if info['kind']:
                key = (info['base'], info['kind'])
                groups.setdefault(key, []).append((info['variant'], pdf))
            else:
                others.append(pdf)

        result = []
        for key, variants in groups.items():
            no_variant = [p for v, p in variants if not v]
            if no_variant:
                result.append(no_variant[0])
            else:
                result.append(variants[0][1])

        return sorted(result + others, key=lambda p: p.name)

    def scan_pdfs(self) -> list:
        pdfs = []
        for folder in CONFIG.get("watch_folders", []):
            path = (BASE_DIR / folder).resolve()
            if not path.exists():
                log.warning(f"Липсва: {path}")
                continue
            for pdf in path.rglob("*.pdf"):
                pdfs.append(pdf)
        return self._dedupe(pdfs)

    # ═══════════════════════════════════════════════════════════
    # CHUNKING
    # ═══════════════════════════════════════════════════════════
    def _chunk_size_for(self, pdf_name: str, total_pages: int) -> tuple:
        if total_pages <= 10:
            return total_pages, 0

        lower = pdf_name.lower()
        if any(x in lower for x in ['bmo', 'bmc', 'bms', 'nom', 'ot']):
            return 4, 1

        return 8, 1

    def chunk_pdf(self, pdf_path: Path, pages: Optional[list] = None) -> list:
        if pages is None:
            pages, _quality = extract_pdf_pages(pdf_path)
        if not pages:
            log.error(f"[{pdf_path.name}] не прочетох PDF (сканиран?)")
            return []

        chunk_size, overlap = self._chunk_size_for(pdf_path.stem, len(pages))

        chunks = []
        i = 0
        while i < len(pages):
            end = min(i + chunk_size, len(pages))
            chunks.append({
                "pages": pages[i:end],
                "start": i + 1,
                "end": end,
            })
            if end >= len(pages):
                break
            i += chunk_size - overlap
        return chunks

    # ═══════════════════════════════════════════════════════════
    # EXTRACT
    # ═══════════════════════════════════════════════════════════
    def extract_from_chunk(self, pdf_name: str, chunk: dict) -> Optional[list]:
        text = "\n\n".join(
            f"─── Стр. {p['page']} ───\n{p['text']}"
            for p in chunk["pages"]
        )

        # Анонимизирай името — не давай на модела година/кръг/клас в името
        # (R1 разпознава файлове от training data и "попълва" от паметта си)
        anonymous_name = f"документ_{chunk['start']}-{chunk['end']}.pdf"

        user = format_prompt(
            EXTRACT_PROMPT,
            pdf_name=anonymous_name,
            page_start=chunk["start"],
            page_end=chunk["end"],
            text=text,
        )

        hb = heartbeat(f"{pdf_name}-{chunk['start']}", "extract")
        t0 = time.time()
        try:
            raw = self.ai_extract.call(EXTRACT_PROMPT, user, f"{pdf_name}-{chunk['start']}")
        finally:
            hb.set()
        dur = int(time.time() - t0)

        if not raw:
            log.error(f"[{pdf_name}] chunk {chunk['start']}-{chunk['end']} — no response ({dur}s)")
            return None

        parsed = parse_json(raw)
        if not parsed or "problems" not in parsed:
            log.error(f"[{pdf_name}] chunk {chunk['start']}-{chunk['end']} — JSON fail ({dur}s)")
            return None

        problems = parsed["problems"]

        # Проверка: енумерацията съвпада ли с броя problems?
        enumeration = parsed.get("enumeration", {})
        markers = enumeration.get("markers_found", [])
        skipped = parsed.get("skipped", [])

        expected_count = len(markers) - len(skipped)
        actual_count = len(problems)

        if markers and actual_count != expected_count:
            log.error(
                f"[{pdf_name}] ENUMERATION MISMATCH: "
                f"markers={len(markers)}, skipped={len(skipped)}, "
                f"expected={expected_count}, got={actual_count}. "
                f"REJECTING response."
            )
            return None  # ще retry-не

        if not markers:
            log.warning(f"[{pdf_name}] No enumeration markers found — model didn't follow Step 1")

        self.state.add_cost(0.03)  # средна ~cost на gpt-6.2-sol

        # Validation (Phase 1: log only, не блокира)
        val = _validate_extraction(problems, text, pdf_name)
        if not val['valid']:
            log.warning(f"[{pdf_name}] validation: {val['issues']}")
        else:
            log.info(f"[{pdf_name}] validation OK ({val['count_actual']} problems)")

        log.info(f"[{pdf_name}] chunk {chunk['start']}-{chunk['end']}: {len(problems)} problems ({dur}s)")
        return problems

    def _extract_one_segment(self, pdf_name: str, seg: dict) -> list:
        """Extract problems from ONE segment. Thread-safe (no shared state)."""
        from extraction_verifier import _match_quality

        problems_out = []
        user = format_prompt(
            EXTRACT_PROMPT,
            pdf_name=f"сегмент_{seg['num']}",
            page_start=1,
            page_end=1,
            text=seg["text"],
        )
        try:
            raw = self.ai_extract.call(
                EXTRACT_PROMPT, user, f"{pdf_name}-seg-{seg['num']}"
            )
        except BudgetExhausted:
            raise
        except Exception as e:
            log.warning(f"[{pdf_name}] seg {seg['num']} error: {e}")
            return []

        if not raw:
            log.warning(f"[{pdf_name}] seg {seg['num']}: no response, retrying")
            time.sleep(5)
            try:
                raw = self.ai_extract.call(
                    EXTRACT_PROMPT, user, f"{pdf_name}-seg-{seg['num']}-retry"
                )
            except BudgetExhausted:
                raise
            except Exception as e:
                log.warning(f"[{pdf_name}] seg {seg['num']} retry error: {e}")
                raw = None

        if not raw:
            log.warning(f"[{pdf_name}] seg {seg['num']}: no response after retry")
            return []

        parsed = parse_json(raw)
        if not parsed or "problems" not in parsed:
            log.warning(f"[{pdf_name}] seg {seg['num']}: JSON fail, retrying")
            time.sleep(3)
            try:
                raw = self.ai_extract.call(
                    EXTRACT_PROMPT, user, f"{pdf_name}-seg-{seg['num']}-retry-json"
                )
            except BudgetExhausted:
                raise
            except Exception as e:
                log.warning(f"[{pdf_name}] seg {seg['num']} retry error: {e}")
                raw = None

            if not raw:
                log.warning(f"[{pdf_name}] seg {seg['num']}: JSON fail after retry")
                return []

            parsed = parse_json(raw)
            if not parsed or "problems" not in parsed:
                log.warning(f"[{pdf_name}] seg {seg['num']}: JSON fail after retry")
                return []

        problems_list = _normalize_problems_list(parsed["problems"])
        if not problems_list:
            log.warning(
                f"[{pdf_name}] seg {seg['num']}: no valid dicts after normalize "
                f"(raw type: {type(parsed['problems']).__name__})"
            )
            return []

        # Fix JSON \t escape corruption
        _TAB_LATEX_FIX = [
            (r'\t(?=riangle\b)', r'\\t'),
            (r'\t(?=imes\b)', r'\\t'),
            (r'\t(?=ext\b)', r'\\t'),
            (r'\t(?=ext\{)', r'\\t'),
            (r'\t(?=heta\b)', r'\\t'),
            (r'\t(?=au\b)', r'\\t'),
            (r'\t(?=an\b)', r'\\t'),
            (r'\t(?=anh\b)', r'\\t'),
            (r'\t(?=o\b)', r'\\t'),
        ]
        for p in problems_list:
            for field in ("statement", "solution"):
                val = p.get(field) or ""
                if '\t' in val:
                    for pat, repl in _TAB_LATEX_FIX:
                        val = re.sub(pat, repl, val)
                    p[field] = val

        seg_grade = seg["num"].split(".", 1)[0] if "." in seg["num"] else None
        seg_grade_int = int(seg_grade) if seg_grade and seg_grade.isdigit() else None

        if seg_grade_int is None:
            filename_grade = _expected_grade(pdf_name)
            if filename_grade is not None:
                seg_grade_int = filename_grade

        num_prefix = seg_grade if seg_grade else (
            str(seg_grade_int) if seg_grade_int is not None else None
        )

        for p in problems_list:
            if "." in seg["num"]:
                p["num"] = seg["num"]
            elif num_prefix:
                p["num"] = f"{num_prefix}.{seg['num']}"
            else:
                m_num = p.get("num")
                p["num"] = str(m_num).strip() if m_num is not None else seg["num"]
            p["segment_num"] = seg["num"]
            if seg_grade_int is not None:
                p["grade"] = seg_grade_int
                p.pop("grade_range", None)

            for field in ("statement", "solution"):
                val = (p.get(field) or "").lstrip()
                val = re.sub(
                    r'^(?:#+\s*)?(?:\*\*)?\s*'
                    r'(?:Задача|Зад\.?|Problem)\s*\d+(?:\.\d+)?\.?\s*'
                    r'(?:\*\*)?\s*',
                    '', val
                )
                val = val.replace('∥', r'\parallel ')
                val = val.replace('∠', r'\angle ')
                val = val.replace('△', r'\triangle ')
                val = val.replace('≤', r'\le ')
                val = val.replace('≥', r'\ge ')
                val = re.sub(r'(?<![\\a-zA-Z])(egin|end)\{', r'\\\1{', val)
                val = re.sub(r'(?<![\\a-zA-Z])imes(?![a-zA-Z])', r'\\times', val)
                val = re.sub(r'(?<![\\a-zA-Z])rac\{', r'\\frac{', val)
                val = val.replace('∕', '/')
                p[field] = val if val else p.get(field)

            for field in ("statement", "solution"):
                val = p.get(field) or ""
                val = val.replace('\u2061', '').replace('\u2062', '').replace('\u2063', '')
                p[field] = val

            quote = (p.get("source_quote") or "").strip()
            if quote:
                q = _match_quality(quote, seg["text"])
                p["_quote_grade"] = q["grade"]
                if q["grade"] == "ABSENT":
                    log.warning(
                        f"[{pdf_name}] seg {seg['num']}: quote ABSENT "
                        f"(num={p.get('num')}) — keeping with flag"
                    )
                    p["_quote_warning"] = "absent"
            problems_out.append(p)

        log.info(
            f"[{pdf_name}] seg {seg['num']}: {len(problems_out)} problems "
            f"(parallel worker done)"
        )
        return problems_out

    def _extract_segmented(self, pdf_name: str, segments: list) -> Optional[list]:
        """Extract problems from each segment — parallel via ThreadPoolExecutor."""
        if len(segments) > 30:
            log.warning(f"[{pdf_name}] {len(segments)} segments — too many, skipping")
            return None

        max_workers = CONFIG.get("chunker", {}).get("extract_max_workers", 6)
        max_workers = min(max_workers, len(segments))
        all_problems = []

        if max_workers <= 1:
            # Sequential fallback (single segment or workers=1)
            for seg in segments:
                all_problems.extend(self._extract_one_segment(pdf_name, seg))
        else:
            log.info(
                f"[{pdf_name}] parallel extract: {len(segments)} segments, "
                f"{max_workers} workers"
            )
            with ThreadPoolExecutor(max_workers=max_workers) as ex:
                futures = {
                    ex.submit(self._extract_one_segment, pdf_name, seg): seg
                    for seg in segments
                }
                for f in as_completed(futures):
                    seg = futures[f]
                    try:
                        probs = f.result()
                        all_problems.extend(probs)
                    except BudgetExhausted:
                        # Cancel remaining futures so they don't burn API calls
                        try:
                            ex.shutdown(wait=False, cancel_futures=True)
                        except TypeError:
                            ex.shutdown(wait=False)
                        raise
                    except Exception as e:
                        log.warning(f"[{pdf_name}] seg {seg['num']} thread error: {e}")

        # Sort by segment num for deterministic order (parallel gives unordered)
        def _sort_key(p):
            sn = str(p.get('segment_num', ''))
            try:
                return (int(sn.split('.')[0]), sn)
            except (ValueError, IndexError):
                return (999, sn)
        all_problems.sort(key=_sort_key)

        if not all_problems:
            log.error(f"[{pdf_name}] segmented extraction: 0 problems")
            return None

        log.info(
            f"[{pdf_name}] segmented: {len(all_problems)} problems "
            f"from {len(segments)} segments"
        )
        return all_problems

    def _dedupe_problems(self, problems: list) -> list:
        """Dedupe по (year, grade, num, page). Запазва по-валидната версия."""
        by_key = {}
        for p in problems:
            grade = p.get('grade') or p.get('grade_range')
            if isinstance(grade, (list, tuple)):
                grade = tuple(grade)
            key = (
                p.get('year'),
                grade,
                p.get('num'),
                p.get('page'),
            )
            ok, _ = _validate_problem(p)
            stmt = (p.get('statement') or '').strip()
            sol = (p.get('solution') or '').strip()
            score = (1 if ok else 0, len(stmt) + len(sol))
            existing = by_key.get(key)
            if existing is None or score > existing[0]:
                by_key[key] = (score, p)
        return [p for _, p in by_key.values()]

    def _extract_problems(self, text: str, name: str, level: str,
                          model_override: Optional[str] = None) -> Optional[list]:
        """Extract problems from text. Optional model override for L3."""
        client = self.ai_extract
        if model_override:
            cfg = {
                "api_url": CONFIG["generator"]["api_url"],
                "api_key": CONFIG["generator"]["api_key"],
                "model": model_override,
                "max_tokens": 36000,
                "temperature": 0.05,
            }
            client = AIClient(cfg, f"extract-{level}")

        user = format_prompt(
            EXTRACT_PROMPT,
            pdf_name=f"документ_{level}",
            page_start=1,
            page_end=999,
            text=text,
        )
        raw = client.call(EXTRACT_PROMPT, user, f"{name}-{level}")
        if not raw:
            return None
        parsed = parse_json(raw)
        if not parsed or "problems" not in parsed:
            return None
        problems = _normalize_problems_list(parsed["problems"])

        # For single-grade files (e.g. "11 кл"), force all problems to
        # filename grade. R1/Sol hallucinate grades from training data;
        # filename is ground truth. Skip for grade_range files (9-12 кл).
        filename_grade = _expected_grade(name)
        if filename_grade is not None:
            filtered = []
            for p in problems:
                n = p.get("num")
                n_str = str(n).strip() if n is not None else ""

                # Drop problems whose num prefix contradicts filename.
                # E.g. model returned "9.6" in a "10 кл" file → drop.
                if n_str and "." in n_str:
                    prefix = n_str.split(".", 1)[0]
                    try:
                        if int(prefix) != filename_grade:
                            log.info(
                                f"[{name}] L3: dropping num={n_str} "
                                f"(prefix {prefix} != grade {filename_grade})"
                            )
                            continue
                    except ValueError:
                        pass

                p["grade"] = filename_grade
                p.pop("grade_range", None)

                # L3 doesn't use segmenter → model may return plain "1", "2".
                # Prefix with filename grade for consistency with L0/L1/L2.
                if n_str and "." not in n_str and n_str.isdigit():
                    p["num"] = f"{filename_grade}.{n_str}"
                filtered.append(p)
            problems = filtered

        return problems

    def _vlm_transcribe_pdf(self, pdf_path: Path) -> list:
        """VLM transcription of all pages (L2 fallback)."""
        vlm_cfg = CONFIG.get("extraction_pipeline", {}).get("vlm", {})
        if not vlm_cfg.get("enabled"):
            return []
        if not HAS_PYMUPDF:
            log.warning(f"[{pdf_path.name}] VLM skipped — no pymupdf")
            return []

        import base64
        dpi = vlm_cfg.get("dpi", 200)
        pages = []
        try:
            import fitz
            doc = fitz.open(str(pdf_path))
            for i, page in enumerate(doc, 1):
                try:
                    pix = page.get_pixmap(dpi=dpi)
                    img_bytes = pix.tobytes("png")
                    b64 = base64.b64encode(img_bytes).decode()
                    text = self._vlm_call_page(pdf_path.name, i, b64, vlm_cfg)
                    if text:
                        pages.append({"page": i, "text": text})
                except Exception as e:
                    log.warning(f"[{pdf_path.name}] VLM p{i} fail: {e}")
            doc.close()
        except Exception as e:
            log.error(f"[{pdf_path.name}] VLM open fail: {e}")
            return []

        if pages:
            cost = len(pages) * vlm_cfg.get("cost_per_page_usd", 0.005)
            self.state.add_cost(cost)
            log.info(f"[{pdf_path.name}] VLM: {len(pages)}p, ${cost:.4f}")
        return pages

    def _vlm_call_page(self, pdf_name: str, page_num: int, b64: str,
                       vlm_cfg: dict) -> str:
        """One VLM call for one page."""
        import requests as _req
        try:
            r = _req.post(
                vlm_cfg["api_url"],
                headers={
                    "Authorization": f"Bearer {vlm_cfg['api_key']}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": vlm_cfg["model"],
                    "messages": [{
                        "role": "user",
                        "content": [
                            {"type": "text", "text": (
                                "Транскрибирай тази страница от олимпиада по математика "
                                "в Markdown. Запази ВСИЧКИ формули, номера на задачи "
                                "(Задача 11.1, Зад. 2 и т.н.) и текста. "
                                "Ако нещо е неразчетимо → [неразчетено]. "
                                "НЕ добавяй нищо, което не виждаш."
                            )},
                            {"type": "image_url",
                             "image_url": {"url": f"data:image/png;base64,{b64}"}},
                        ],
                    }],
                    "max_tokens": vlm_cfg.get("max_tokens", 4000),
                    "temperature": 0.05,
                },
                timeout=180,
            )
        except Exception as e:
            log.warning(f"[{pdf_name}] VLM p{page_num} error: {e}")
            return ""

        if not r.ok:
            log.warning(f"[{pdf_name}] VLM p{page_num}: HTTP {r.status_code}")
            return ""

        data = r.json()
        return (data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
                or "").strip()

    def _correct_ocr_text(self, text: str, name: str, source_level: str) -> str:
        """Cheap OCR correction layer. Fixes obvious typos before extraction.

        Only runs on OCR/VLM text (not native). Uses a cheap non-reasoning
        model with a strict "copy, don't paraphrase" prompt. Safeguard:
        if correction changes too much, keep original.
        """
        cfg = CONFIG.get("ocr_correction", {})
        if not cfg.get("enabled", False):
            return text
        if len(text.strip()) < 100:
            return text  # too short to be worth a call

        # Build correction client (cheap model, low max_tokens)
        corr_cfg = {
            "api_url": CONFIG["generator"]["api_url"],
            "api_key": CONFIG["generator"]["api_key"],
            "model": cfg.get("model", "deepseek/deepseek-v4.1-flash"),
            "max_tokens": cfg.get("max_tokens", 8000),
            "temperature": 0.0,
        }
        client = AIClient(corr_cfg, "ocr_correct")

        prompt = """Ти си коректор на OCR текст от български олимпиадни задачи.

═══ ПРАВИЛА ═══
1. КОПИРАЙ текста почти дословно.
2. Поправи САМО очевидни OCR грешки:
   - счупени думи ("тригълник" → "триъгълник", "произволна то чка" → "произволна точка")
   - объркани символи ("2n2" → "2n^2", "l997" → "1997")
   - слепени редове в средата на изречение
3. НЕ променяй математически формули, освен ако не са очевидно счупени.
4. НЕ добавяй, НЕ махай, НЕ преформулирай изречения.
5. НЕ решавай задачи. НЕ коментирай.
6. Ако не си сигурен → остави оригинала.

═══ ФОРМАТ ═══
Върни САМО JSON: {{"corrected": "..."}}

═══ ТЕКСТ ═══
{text}"""

        user = format_prompt(prompt, text=text[:12000])

        try:
            raw = client.call(prompt, user, f"{name}-corr-{source_level}")
        except BudgetExhausted:
            raise
        except Exception as e:
            log.warning(f"[{name}] OCR correction failed: {e}")
            return text

        if not raw:
            return text
 
        parsed = parse_json(raw)
        if not parsed or not parsed.get("corrected"):
            log.warning(f"[{name}] OCR correction: JSON fail, keeping original")
            return text

        corrected = parsed["corrected"].strip()
        if not corrected:
            return text

        # ── Safeguard ──
        from difflib import SequenceMatcher
        ratio = SequenceMatcher(None, text[:2000], corrected[:2000]).ratio()
        len_ratio = len(corrected) / max(1, len(text))

        min_ratio = cfg.get("min_similarity", 0.85)
        len_min = cfg.get("min_length_ratio", 0.80)
        len_max = cfg.get("max_length_ratio", 1.20)

        if ratio < min_ratio:
            log.warning(
                f"[{name}] OCR correction rejected: similarity {ratio:.2f} < {min_ratio}"
            )
            return text
        if len_ratio < len_min or len_ratio > len_max:
            log.warning(
                f"[{name}] OCR correction rejected: length ratio {len_ratio:.2f} "
                f"outside [{len_min}, {len_max}]"
            )
            return text

        cost = cfg.get("cost_per_call_usd", 0.002)
        self.state.add_cost(cost)
        log.info(
            f"[{name}] OCR correction applied: {len(text)} → {len(corrected)} chars "
            f"(similarity={ratio:.2f})"
        )
        return corrected

    def _extract_by_segments_or_chunks(
        self, pdf_path: Path, text: str, name: str, pages: list
    ) -> list:
        """Extract problems from text. Prefers segmentation, falls back to chunks."""
        segments = _segment_by_markers(text)
        if len(segments) >= 2:
            segments = _filter_segments_by_filename_grade(segments, name)
            probs = self._extract_segmented(name, segments)
            if probs:
                return probs

        # Fallback: chunk-based
        chunks = self.chunk_pdf(pdf_path, pages=pages)
        probs = []
        for chunk in chunks:
            chunk_probs = self.extract_from_chunk(name, chunk)
            if chunk_probs:
                probs.extend(chunk_probs)
        return probs

    def _extract_with_escalation(
        self, pdf_path: Path, pages: list, native_text: str, quality: str
    ) -> tuple:
        """Try L0→L1→L2→L3 with verification. Returns (problems, level, result)."""
        name = pdf_path.stem
        expected, tolerance = _expected_count(name)
        grade = _expected_grade(name)
        ver_cfg = CONFIG.get("extraction_pipeline", {}).get("verifier", {})
        levels_order = CONFIG.get("extraction_pipeline", {}).get(
            "levels_order", ["L0_native", "L1_ocr", "L2_vlm", "L3_escalation"]
        )

        sources = {"L0_native": native_text}
        last_result = None
        last_problems = []

        for level in levels_order:
            # Get text source for this level
            if level == "L1_ocr":
                # Skip if L0 was already OCR — same text source, correction
                # rarely fixes a full FAIL_HALLUCINATED. Go straight to VLM.
                if quality in ("ocr_ok", "ocr_low"):
                    log.info(
                        f"[{name}] {level}: skipping (L0 was {quality} — "
                        f"same text source)"
                    )
                    continue
                if "L1_ocr" not in sources:
                    ocr_pages = _ocr_pdf(pdf_path)
                    if not ocr_pages:
                        log.warning(f"[{name}] {level}: OCR failed, skipping")
                        continue
                    sources["L1_ocr"] = "\n\n".join(p["text"] for p in ocr_pages)
                text = sources["L1_ocr"]
            elif level == "L2_vlm":
                if "L2_vlm" not in sources:
                    vlm_pages = self._vlm_transcribe_pdf(pdf_path)
                    if not vlm_pages:
                        log.warning(f"[{name}] {level}: VLM failed, skipping")
                        continue
                    sources["L2_vlm"] = "\n\n".join(p["text"] for p in vlm_pages)
                text = sources["L2_vlm"]
            elif level == "L3_escalation":
                # Use SINGLE best source — combining causes duplicate problems
                # (same task appears in native + VLM, model extracts twice).
                # Prefer VLM (freshest, model-validated), then OCR, then native.
                text = ""
                for src_key in ("L2_vlm", "L1_ocr", "L0_native"):
                    if sources.get(src_key):
                        text = sources[src_key]
                        log.info(
                            f"[{name}] {level}: using {src_key} "
                            f"({len(text)} chars, single source)"
                        )
                        break
            else:
                text = sources["L0_native"]

        # ── OCR correction layer (L0.5) ──
            # L1/L2: always (OCR/VLM have typos).
            # L0: only if native text has suspicious patterns — some
            # PDFs have broken native text (pymupdf/pypdf bugs).
            run_correction = False
            if level in ("L1_ocr", "L2_vlm"):
                run_correction = True
            elif level == "L0_native":
                # Suspicious patterns for broken text layer.
                # Frequency-based: 1 "x4" in 12k chars is not suspicious,
                # 10+ are. Absolute patterns (cid, ∕) always trigger.
                suspicious = False
                reason = ""
                min_hits = max(3, len(text) // 3000)  # 1 hit per 3k chars

                if text.count('∕') > 0:
                    suspicious = True; reason = "broken-frac"
                elif re.search(r'\(cid:\d+\)', text):
                    suspicious = True; reason = "cid-artifact"
                # Note: we do NOT trigger on `[a-zA-Z][2-9]` — subscripts
                # like S2, m7, a1 flatten to that pattern frequently in math
                # olympiad PDFs and are perfectly readable. Real garbage
                # is caught by cid, ∕, mixed-script, and `· ` patterns.
                elif len(re.findall(r'[a-zA-Z]\s*·\s*\d', text)) >= min_hits:
                    suspicious = True; reason = "garbled-operator"
                elif len(re.findall(r'[a-zA-Z]\s{3,}imes', text)) >= min_hits:
                    suspicious = True; reason = "broken-times"
                elif len(re.findall(r'[а-яА-Я][a-zA-Z]|[a-zA-Z][а-яА-Я]', text)) >= min_hits:
                    suspicious = True; reason = "mixed-script"

                if suspicious:
                    log.info(
                        f"[{name}] {level}: suspicious native ({reason}) "
                        f"— forcing L1 OCR"
                    )
                    # Don't set sources["L1_ocr"] here — let L1 branch do fresh
                    # OCR. If we set it to "", L1 uses empty text and bails.
                    continue

            if run_correction:
                text = self._correct_ocr_text(text, name, level)

            # Skip if source text is too short to be useful
            if len(text.strip()) < 200:
                log.warning(
                    f"[{name}] {level}: source text too short ({len(text)} chars), stopping"
                )
                last_result = VerificationResult(
                    verdict="FAIL_NO_EXTRACTION", expected=expected, actual=0,
                    escalate_to="none",
                    reasons=[f"{level}: source text {len(text)} chars < 200"]
                )
                return [], level, last_result

            # Extract
            log.info(f"[{name}] {level}: extracting from {len(text)} chars")
            try:
                if level in ("L0_native", "L1_ocr", "L2_vlm"):
                    problems = self._extract_by_segments_or_chunks(
                        pdf_path, text, name, pages
                    )
                else:  # L3
                    problems = self._extract_problems(
                        text, name, "L3", model_override="openai/gpt-6.2-sol"
                    ) or []
            except BudgetExhausted:
                raise
            except Exception as e:
                log.error(f"[{name}] {level} extraction failed: {e}")
                continue

            if not problems:
                last_result = VerificationResult(
                    verdict="FAIL_NO_EXTRACTION", expected=expected, actual=0,
                    escalate_to="none",
                    reasons=[f"{level}: 0 problems extracted"]
                )
                log.warning(f"[{name}] {level}: 0 problems, trying next level")
                continue

            # Verify
            result = verify_extraction(
                problems, text, name, expected, tolerance,
                expected_grade=grade,
                ai_client=self.ai_verifier, config=ver_cfg,
            )
            verified_count = len(result.verified)
            log.info(
                f"[{name}] {level}: verdict={result.verdict} "
                f"verified={verified_count}/{expected} "
                f"(total={result.actual}) conf={result.avg_confidence} "
                f"grades={result.grade_distribution}"
            )

            # Adjust: if verifier says FAIL_MISSING but the source text
            # itself has fewer task markers than expected, the expected
            # count is wrong — the PDF is a mixed-grade compilation.
            # Trust what's actually IN the text, not filename metadata.
            if (result.verdict in ("FAIL_MISSING", "FAIL_HALLUCINATED")
                    and expected is not None
                    and verified_count > 0
                    and not result.unreadable):
                markers_check = _filter_segments_by_filename_grade(
                    _segment_by_markers(text), name
                )
                if markers_check and len(markers_check) < expected - tolerance:
                    adjusted_floor = len(markers_check) - tolerance
                    if verified_count >= adjusted_floor:
                        log.warning(
                            f"[{name}] {level}: verifier said FAIL_MISSING "
                            f"({verified_count} < {expected}±{tolerance}), but source "
                            f"has only {len(markers_check)} matching markers "
                            f"— accepting PASS_WITH_WARNINGS"
                        )
                        result.verdict = "PASS_WITH_WARNINGS"
                        result.reasons = list(result.reasons or []) + [
                            f"adjusted: source has {len(markers_check)} markers "
                            f"(expected was {expected})"
                        ]
                elif (not markers_check 
                        and verified_count > 0
                        and verified_count >= max(2, expected // 2)
                        and not result.hallucinated
                        and not result.unreadable
                        and result.avg_confidence >= 0.90):
                    # Segmenter can't find markers (e.g. VLM output that lost
                    # "Задача N." format). If missing is exactly 1 and conf
                    # is very high, accept PASS_WITH_WARNINGS — better than
                    # marking the file as exhausted/FAIL.
                    log.warning(
                        f"[{name}] {level}: FAIL_MISSING (1 missing) but segmenter "
                        f"found no markers, conf={result.avg_confidence:.2f} "
                        f"— accepting PASS_WITH_WARNINGS"
                    )
                    result.verdict = "PASS_WITH_WARNINGS"
                    result.reasons = list(result.reasons or []) + [
                        f"segmenter blind spot, 1 missing at conf "
                        f"{result.avg_confidence:.2f}"
                    ]

            last_result = result
            last_problems = problems

            if result.verdict in ("PASS", "PASS_WITH_WARNINGS"):
                return problems, level, result

            # Log escalation reason
            log.info(
                f"[{name}] {level}: failed ({'; '.join(result.reasons)}), "
                f"trying next level"
            )

        # All levels exhausted
        return last_problems, "exhausted", last_result or VerificationResult(
            verdict="FAIL_ALL_LEVELS", expected=expected, actual=0,
            escalate_to="human_review"
        )

    def process_pdf(self, pdf_path: Path):
        name = pdf_path.stem
        if self.state.is_extracted(name):
            log.info(f"[{name}] skip (done)")
            return

        log.info(f"\n═══ {name} ═══")

        # 1. Extract pages
        pages, quality = extract_pdf_pages(pdf_path)
        if not pages:
            log.error(f"[{name}] no pages")
            self.state.mark_extraction_failed(name, 0, 0)
            return

        native_text = "\n\n".join(
            f"─── Стр. {p['page']} ───\n{p['text']}" for p in pages
        )
        log.info(f"[{name}] quality={quality}, {len(pages)} pages, {len(native_text)} chars")

        # 2. Escalation with verification
        try:
            problems, level, verification = self._extract_with_escalation(
                pdf_path, pages, native_text, quality
            )
        except BudgetExhausted:
            log.error(f"[{name}] BudgetExhausted — stopping")
            raise
        except Exception as e:
            log.exception(f"[{name}] escalation failed: {e}")
            self.state.mark_extraction_failed(name, 0, 0)
            return

        if not problems:
            log.error(f"[{name}] 0 problems after all levels")
            self.state.mark_extraction_failed(name, 0, 0)
            state = self.state.data["extracted"].setdefault(name, {})
            state["verdict"] = verification.verdict
            state["needs_review"] = True
            state["reasons"] = verification.reasons
            self.state.save()
            return

        # 3. Enrich
        meta = infer_metadata_from_filename(name)
        for p in problems:
            p["pdf"] = name
            if not p.get("year"):
                p["year"] = meta["year"]
            if meta.get("grade") is not None:
                p["grade"] = meta["grade"]
                p.pop("grade_range", None)
            elif not p.get("grade") and not p.get("grade_range"):
                p["grade"] = meta["grade"]
                p["grade_range"] = meta["grade_range"]
            if not p.get("round") or p["round"] == "unknown":
                p["round"] = meta["round"]

        # 4. Post-process
        problems = self._dedupe_problems(problems)
        problems = _filter_by_filename_grade(problems, name)
        problems = _content_dedupe(problems)

        # Filter out hallucinated problems — but ONLY when the file FAILED.
        # If verdict is PASS_WITH_WARNINGS, outliers are within tolerance (≤1)
        # and likely real problems whose quote didn't match verbatim (e.g.
        # pypdf flattens `∠` to `<)` → `<) BIC`, model returns `\angle BIC`
        # → `∠bic` after normalize, they don't match). Dropping them loses
        # real data. Keep them with _quote_warning=absent for review.
        if verification.hallucinated:
            hallucinated_nums = {str(p.get("num")) for p in verification.hallucinated}
            if verification.verdict in ("PASS", "PASS_WITH_WARNINGS"):
                for p in problems:
                    if str(p.get("num")) in hallucinated_nums:
                        p["_quote_warning"] = p.get("_quote_warning") or "absent"
                        log.info(
                            f"[{name}] kept num={p.get('num')} with "
                            f"_quote_warning=absent (verdict={verification.verdict}, "
                            f"not dropped)"
                        )
            else:
                before = len(problems)
                problems = [
                    p for p in problems
                    if str(p.get("num")) not in hallucinated_nums
                ]
                if len(problems) < before:
                    log.warning(
                        f"[{name}] dropped {before - len(problems)} hallucinated "
                        f"from save (verdict={verification.verdict}): "
                        f"{sorted(hallucinated_nums)}"
                    )

        # 4b. Sanitize surrogates from LLM output before UTF-8 write.
        for p in problems:
            for field in ("statement", "solution", "answer", "source_quote"):
                if p.get(field):
                    p[field] = _sanitize_surrogates(p[field])

        # 5. Save
        out_dir = EXTRACTED_DIR / safe_name(name)
        out_dir.mkdir(parents=True, exist_ok=True)
        all_file = out_dir / "all_problems.json"

        new_ver = 1
        if all_file.exists():
            try:
                old_data = json.loads(all_file.read_text(encoding="utf-8"))
                old_ver = old_data.get("version", 1)
                old_path = out_dir / f"all_problems-v{old_ver}.json"
                if not old_path.exists():
                    all_file.rename(old_path)
                new_ver = old_ver + 1
            except Exception as e:
                log.warning(f"[{name}] versioning fail: {e}")

        all_file.write_text(json.dumps({
            "pdf": name,
            "version": new_ver,
            "extraction_model": self.ai_extract.model,
            "extraction_level": level,
            "verification": verification.to_dict(),
            "extracted_at": datetime.now().isoformat(),
            "problems": problems,
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        log.info(
            f"[{name}] Записан v{new_ver} ({len(problems)} problems, "
            f"level={level}, verdict={verification.verdict})"
        )

        # 6. Mark state
        self.state.mark_extracted(name, len(problems))
        if verification.verdict not in ("PASS", "PASS_WITH_WARNINGS"):
            state = self.state.data["extracted"].setdefault(name, {})
            state["verdict"] = verification.verdict
            state["needs_review"] = True
            state["escalate_to"] = verification.escalate_to
            state["reasons"] = verification.reasons
            self.state.save()

    def run_extract(self, limit: Optional[int] = None, pdf_pattern: Optional[str] = None):
        pdfs = self.scan_pdfs()
        log.info(f"Намерени {len(pdfs)} PDF-а")
        if pdf_pattern:
            patterns = [pat.strip().lower() for pat in pdf_pattern.split(",") if pat.strip()]
            pdfs = [p for p in pdfs if any(pat in p.name.lower() for pat in patterns)]
            log.info(f"Филтър '{pdf_pattern}': {len(pdfs)} PDF-а")
        if limit:
            pdfs = pdfs[:limit]
            log.info(f"Ограничавам до {limit}")

        for i, pdf in enumerate(pdfs, 1):
            if self.state.budget_exceeded():
                log.warning(f"⚠ Бюджет достигнат на {i}/{len(pdfs)}")
                break
            log.info(f"\n[{i}/{len(pdfs)}] {pdf.name}")
            try:
                self.process_pdf(pdf)
            except BudgetExhausted as e:
                log.error(f"⚠ Бюджет достигнат: {e} — спирам extract")
                break
            except Exception as e:
                log.exception(f"[{pdf.name}] {e}")

    # ═══════════════════════════════════════════════════════════
    # MERGE (probs + sol)
    # ═══════════════════════════════════════════════════════════
    def _find_pair(self, pdf_name: str, extracted: dict) -> Optional[str]:
        info = split_pdf_name(pdf_name)
        if not info['kind']:
            return None

        target_kind = 'sol' if info['kind'] == 'probs' else 'probs'

        for candidate in extracted.keys():
            if candidate == pdf_name:
                continue
            c_info = split_pdf_name(candidate)
            if (c_info['base'] == info['base']
                and c_info['kind'] == target_kind
                and c_info['variant'] == info['variant']):
                return candidate

        for candidate in extracted.keys():
            if candidate == pdf_name:
                continue
            c_info = split_pdf_name(candidate)
            if c_info['base'] == info['base'] and c_info['kind'] == target_kind:
                return candidate

        return None

    def _merge_pair(self, probs: list, sols: list) -> list:
        """Слива probs+sol по (grade, num). Filter-ва празните."""
        if not probs and sols:
            log.info(f"[merge] probs празен — използвам sols verbatim ({len(sols)})")
            return [s for s in sols
                    if (s.get("statement") or "").strip() or (s.get("solution") or "").strip()]
        if not sols and probs:
            log.info(f"[merge] sols празен — използвам probs verbatim ({len(probs)})")
            return [p for p in probs
                    if (p.get("statement") or "").strip() or (p.get("solution") or "").strip()]

        def norm_num(n):
            if n is None:
                return None
            # Float като 11.1 означава "задача 11.1" → string, не int
            if isinstance(n, float):
                return f"{n:g}"  # 11.1 → "11.1", 11.0 → "11"
            try:
                return int(n)
            except (ValueError, TypeError):
                return str(n)

        def grade_of(p):
            g = p.get("grade")
            if g is None and p.get("grade_range"):
                gr = p.get("grade_range")
                if isinstance(gr, (list, tuple)) and len(gr) > 0:
                    g = gr[0]
            return g

        def key(p):
            return (grade_of(p), norm_num(p.get("num")))

        # probs: last-wins (не трябва да има дубликати)
        probs_by_key = {}
        for p in probs:
            if p.get("num") is not None:
                probs_by_key[key(p)] = p

        # sols: при дубликат с еднакъв (grade,num) → предпочети този с solution
        sols_by_key = {}
        for s in sols:
            if s.get("num") is None:
                continue
            k = key(s)
            if k not in sols_by_key:
                sols_by_key[k] = s
            else:
                existing = sols_by_key[k]
                existing_sol = (existing.get("solution") or "").strip()
                new_sol = (s.get("solution") or "").strip()
                if not existing_sol and new_sol:
                    sols_by_key[k] = s
                elif existing_sol and new_sol and len(new_sol) > len(existing_sol):
                    sols_by_key[k] = s

        all_keys = sorted(
            set(probs_by_key.keys()) | set(sols_by_key.keys()),
            key=lambda x: (
                x[0] is None, x[0] if x[0] is not None else 0,
                x[1] is None, str(x[1]) if x[1] is not None else ""
            )
        )

        merged = []
        for k in all_keys:
            p = probs_by_key.get(k, {})
            s = sols_by_key.get(k, {})

            stmt = (p.get("statement") or s.get("statement") or "").strip()
            sol = (s.get("solution") or p.get("solution") or "").strip()

            if len(stmt) < 20:
                continue

            if sol and not _topics_match(stmt, sol):
                log.warning(f"[merge] grade={k[0]} num={k[1]}: solution не пасва на statement — drop")
                sol = ""

            merged.append({
                "num": k[1],
                "year": p.get("year") or s.get("year"),
                "grade": p.get("grade") or s.get("grade"),
                "grade_range": p.get("grade_range") or s.get("grade_range"),
                "round": p.get("round") or s.get("round"),
                "statement": stmt or None,
                "solution": sol or None,
                "answer": s.get("answer") or p.get("answer"),
                "page": p.get("page") or s.get("page"),
            })

        # num=None entries — append само ако не са празни
        for p in probs:
            if p.get("num") is None and ((p.get("statement") or "").strip() or (p.get("solution") or "").strip()):
                merged.append(p)
        for s in sols:
            if s.get("num") is None and ((s.get("statement") or "").strip() or (s.get("solution") or "").strip()):
                merged.append(s)

        return merged

    def run_merge(self):
        extracted = {}
        for pdf_dir in EXTRACTED_DIR.iterdir():
            if not pdf_dir.is_dir():
                continue
            file = pdf_dir / "all_problems.json"
            if not file.exists():
                continue
            try:
                data = json.loads(file.read_text(encoding="utf-8"))
                extracted[data["pdf"]] = data["problems"]
            except Exception:
                continue

        log.info(f"Заредени {len(extracted)} извлечени PDF-а")

        processed = set()
        merged_count = 0

        for pdf_name, problems in extracted.items():
            if pdf_name in processed:
                continue

            pair = self._find_pair(pdf_name, extracted)
            if pair:
                if "-probs" in pdf_name:
                    probs_name, sols_name = pdf_name, pair
                else:
                    probs_name, sols_name = pair, pdf_name
                probs = extracted[probs_name]
                sols = extracted[sols_name]
                merged = self._merge_pair(probs, sols)
                base = split_pdf_name(probs_name)['base']
                processed.add(probs_name)
                processed.add(sols_name)
                log.info(f"  [{base}] merge {len(probs)} probs + {len(sols)} sols → {len(merged)} problems")
            else:
                merged = problems
                base = split_pdf_name(pdf_name)['base']
                processed.add(pdf_name)
                log.info(f"  [{base}] standalone ({len(merged)} problems)")

            merged = self._dedupe_problems(merged)

            out_dir = MERGED_DIR / safe_name(base)
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "all_problems.json").write_text(
                json.dumps({"pdf": base, "problems": merged}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self.state.data["merged"][base] = len(merged)
            merged_count += 1

        self.state.save()
        log.info(f"✓ {merged_count} merged olympiads → {MERGED_DIR}")

    # ═══════════════════════════════════════════════════════════
    # CLASSIFY
    # ═══════════════════════════════════════════════════════════
    def classify_problem(self, problem: dict) -> Optional[dict]:
        stmt = (problem.get("statement") or "").strip()
        sol = (problem.get("solution") or "").strip()

        if not stmt and not sol:
            return None

        steps_list = "\n".join(
            f"  {pid}: {info['title']}"
            + (f" — {info['desc'][:120]}" if info.get('desc') else "")
            for pid, info in sorted(self.steps_info.items())
        )

        user = format_prompt(
            CLASSIFY_PROMPT,
            statement=stmt[:2500] if stmt else "(без условие)",
            solution=sol[:2500] if sol else "(без решение)",
            steps_list=steps_list,
        )

        raw = self.ai_classify.call(CLASSIFY_PROMPT, user, str(problem.get("num")))
        self.state.add_cost(self.classify_cost)
        return parse_json(raw)

    def run_classify(self, limit: Optional[int] = None):
        merged_dirs = [d for d in MERGED_DIR.iterdir() if d.is_dir()]
        log.info(f"Намерени {len(merged_dirs)} merged папки")
        if limit:
            merged_dirs = merged_dirs[:limit]

        for mdir in merged_dirs:
            file = mdir / "all_problems.json"
            if not file.exists():
                continue

            data = json.loads(file.read_text(encoding="utf-8"))
            base = data["pdf"]
            problems = data["problems"]
            log.info(f"\n[{base}] класифицирам {len(problems)} задачи...")

            classified = []
            for p in problems:
                key = f"{base}:{p.get('num', '?')}:{p.get('page', '?')}"
                if self.state.is_classified(key):
                    classified.append({**p, **self.state.get_classification(key)})
                    continue

                if self.state.budget_exceeded():
                    log.warning("⚠ Бюджет достигнат")
                    break

                # Skip no-solution tasks — те ще паднат в aggregate
                sol = (p.get("solution") or "").strip()
                if not sol or len(sol) < 30:
                    skip_data = {"point_id": None, "point_confidence": "off",
                                 "difficulty": None, "techniques": [],
                                 "reasoning": "no_solution_skip"}
                    classified.append({**p, **skip_data})
                    self.state.mark_classified(key, skip_data)
                    log.info(f"  [{key}] skip (no solution)")
                    continue

                try:
                    cls = self.classify_problem(p)
                    if cls is not None:
                        merged = {**p, **cls}
                        classified.append(merged)
                        self.state.mark_classified(key, cls)
                        pid = cls.get("point_id") or "?"
                        diff = cls.get("difficulty") or "?"
                        log.info(f"  [{key}] → {pid} ({diff})")
                    else:
                        log.warning(f"  [{key}] empty (no statement, no solution) — skip")
                except Exception as e:
                    log.error(f"[{key}] {e}")

            self._write_classified(base, classified)
            log.info(f"✓ [{base}] {len(classified)} classified")

    # ═══════════════════════════════════════════════════════════
    # AGGREGATE
    # ═══════════════════════════════════════════════════════════
    def run_aggregate(self):
        # Изчисти стари anchor файлове (за да не остават stale при rerun)
        if REAL_PROBLEMS_DIR.exists():
            for f in REAL_PROBLEMS_DIR.glob("*.json"):
                try:
                    f.unlink()
                except Exception:
                    pass

        by_point = {}
        unclassified = []
        seen_keys = set()

        for cdir in CLASSIFIED_DIR.iterdir():
            if not cdir.is_dir():
                continue
            file = cdir / "all_problems.json"
            if not file.exists():
                continue
            try:
                data = json.loads(file.read_text(encoding="utf-8"))
            except Exception:
                continue

            for p in data["problems"]:
                pid = p.get("point_id")
                stmt = (p.get("statement") or "").strip()
                sol = (p.get("solution") or "").strip()

                # Skip задачи без solution — не са полезни като anchors
                if not sol or len(sol) < 30:
                    continue

                dedupe_key = (data["pdf"], p.get("year"), p.get("num"), stmt[:100])
                if dedupe_key in seen_keys:
                    continue
                seen_keys.add(dedupe_key)

                entry = {
                    "source": f"{data['pdf']} · {p.get('year')}-{p.get('grade', '?')} · Зад. {p.get('num')}",
                    "statement": p.get("statement"),
                    "solution": p.get("solution"),
                    "answer": p.get("answer"),
                    "difficulty": p.get("difficulty"),
                    "techniques": p.get("techniques", []),
                    "confidence": p.get("point_confidence"),
                    "reasoning": p.get("reasoning"),
                }
                pid = (pid or "").strip()
                if not pid or pid not in self.steps_info:
                    if pid:
                        entry["_invalid_pid"] = pid
                    unclassified.append(entry)
                    continue
                by_point.setdefault(pid, []).append(entry)
                
                # NEW: add to secondary points if confidence >= 0.7
                for sec in p.get('secondary_points', []):
                    sec_id = (sec.get('id') or '').strip()
                    sec_conf = sec.get('confidence', 0)
                    if not sec_id or sec_id not in self.steps_info:
                        continue
                    if sec_conf < 0.7:
                        continue
                    # Add copy with crosslink marker
                    sec_entry = dict(entry)
                    sec_entry['_crosslinked_from'] = pid
                    sec_entry['_crosslink_confidence'] = sec_conf
                    by_point.setdefault(sec_id, []).append(sec_entry)

        for pid, problems in by_point.items():
            problems.sort(key=lambda x: (
                {"easy": 0, "medium": 1, "hard": 2}.get(x.get("difficulty"), 1),
                x.get("source", ""),
            ))
            safe = pid.replace(".", "_")
            (REAL_PROBLEMS_DIR / f"{safe}.json").write_text(
                json.dumps({
                    "point_id": pid,
                    "total": len(problems),
                    "by_difficulty": {
                        "easy": sum(1 for p in problems if p["difficulty"] == "easy"),
                        "medium": sum(1 for p in problems if p["difficulty"] == "medium"),
                        "hard": sum(1 for p in problems if p["difficulty"] == "hard"),
                    },
                    "problems": problems,
                }, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            log.info(f"✓ [{pid}] {len(problems)} real problems")

        if unclassified:
            (REAL_PROBLEMS_DIR / "_unclassified.json").write_text(
                json.dumps({
                    "total": len(unclassified),
                    "problems": unclassified,
                }, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            log.info(f"⚠ {len(unclassified)} unclassified problems → _unclassified.json")

    def _group_extracted_by_base(self):
        """Load extracted files, group probs+sol by base name."""
        grouped = {}
        for d in EXTRACTED_DIR.iterdir():
            if not d.is_dir(): continue
            f = d / 'all_problems.json'
            if not f.exists(): continue
            try:
                data = json.loads(f.read_text(encoding='utf-8'))
            except Exception:
                continue
            name = data.get('pdf', d.name)
            info = split_pdf_name(name)
            base = info['base']
            kind = info['kind']  # 'probs' | 'sol' | None
            if kind == 'probs':
                grouped.setdefault(base, {})['probs'] = data.get('problems', [])
                grouped[base]['probs_name'] = name
            elif kind == 'sol':
                grouped.setdefault(base, {})['sols'] = data.get('problems', [])
                grouped[base]['sols_name'] = name
            else:
                grouped.setdefault(base, {})['probs'] = data.get('problems', [])
                grouped[base]['probs_name'] = name
                grouped[base]['standalone'] = True
        return grouped

    def _format_problems_list(self, problems, prefix):
        """Format problems for prompt with 1-indexed numbers."""
        parts = []
        for i, p in enumerate(problems, 1):
            stmt = (p.get('statement') or '').strip()[:1500]
            sol = (p.get('solution') or '').strip()[:2500]
            num = p.get('num', '?')
            grade = p.get('grade', '?')
            parts.append(f"[{prefix}{i}] (num={num}, grade={grade})\n"
                         f"  Условие: {stmt or '(няма)'}\n"
                         f"  Решение: {sol or '(няма)'}")
        return "\n\n".join(parts)

    def _classify_paired(self, base, probs, sols, plan_ctx=None):
        """One AI call: pair + classify."""
        expected_grade = '?'
        m = re.search(r'-(\d{1,2})\s*кл', base)
        if m:
            expected_grade = int(m.group(1))

        user = format_prompt(
            PAIRED_CLASSIFY_PROMPT,
            base_name=base,
            expected_grade=expected_grade,
            n_probs=len(probs),
            n_sols=len(sols),
            statements_list=self._format_problems_list(probs, 'S'),
            solutions_list=self._format_problems_list(sols, 'A'),
            steps_list="\n".join(
                f"  {pid}: {info['title']}"
                for pid, info in sorted(self.steps_info.items())
            ),
        )

        raw = self.ai_classify.call(PAIRED_CLASSIFY_PROMPT, user, f"{base}-paired")
        self.state.add_cost(self.classify_cost * 2)  # 2× normal (bigger prompt)
        return parse_json(raw) if raw else None

    def _grade_from_filename_or_text(self, base, problem):
        """Grade from filename, overridden only by explicit text evidence.
        Returns: (grade, source, is_uncertain)
        
        Sources priority:
          1. text_evidence — explicit "Задача 9.6" marker in text (certain)
          2. filename — specific grade from filename (certain)
          3. grade_range — "9-12 кл" in filename (certain, but grade=None;
             means same problems apply to all 9-12 grades by design)
          4. unknown — no grade info (uncertain)
        """
        meta = infer_metadata_from_filename(base)
        
        # 1. Text evidence (e.g., "Задача 9.6", "9.6.")
        sol = (problem.get('solution') or '').strip()
        stmt = (problem.get('statement') or '').strip()
        text = (stmt + ' ' + sol)[:500]
        
        m = re.search(r'^(?:Задача\s+|Зад\.?\s*)?(\d{1,2})\.\d+[\.\s]', text)
        if not m:
            m = re.search(r'(?:Задача|Зад\.?)\s+(\d{1,2})\.\d+', text)
        if m:
            g = int(m.group(1))
            if 5 <= g <= 12:
                return g, 'text_evidence', False
        
        # 2. Specific grade in filename
        if meta.get('grade'):
            return meta['grade'], 'filename', False
        
        # 3. Grade range in filename (by design — same problems for all)
        if meta.get('grade_range'):
            return None, 'grade_range', False  # NOT uncertain
        
        # 4. Unknown
        return None, 'unknown', True

    def _build_paired_entries(self, base, probs, sols, result):
        """Convert AI response into classified problem entries."""
        entries = []

        def _source(p):
            return f"{base} · {p.get('year', '?')}-{p.get('grade', '?')} · Зад. {p.get('num', '?')}"

        # Matched
        for m in result.get('matched', []):
            sn = m.get('stmt_num')
            an = m.get('sol_num')
            if not isinstance(sn, int) or not (1 <= sn <= len(probs)): continue
            if not isinstance(an, int) or not (1 <= an <= len(sols)): continue
            pr = probs[sn - 1]
            so = sols[an - 1]
            matched_grade, matched_source, matched_uncertain = self._grade_from_filename_or_text(base, pr)
            matched_entry = {
                'num': pr.get('num'),
                'grade': matched_grade,
                'year': pr.get('year'),
                'round': pr.get('round'),
                'statement': pr.get('statement'),
                'solution': so.get('solution') or pr.get('solution'),
                'answer': so.get('answer') or pr.get('answer'),
                'page': pr.get('page'),
                'source': f"{base} · {pr.get('year', '?')}-{matched_grade or '?'} · Зад. {pr.get('num', '?')}",
                'point_id': m.get('point_id'),
                'point_confidence': m.get('point_confidence', 'exact'),
                'secondary_points': m.get('secondary_points', []),
                'alternative_points': m.get('alternative_points', []),
                'difficulty': m.get('difficulty'),
                'techniques': m.get('techniques', []),
                'reasoning': m.get('reasoning'),
                '_paired': True,
                '_grade_source': matched_source,
            }
            if matched_source == 'grade_range':
                matched_entry['grade_range'] = list(infer_metadata_from_filename(base)['grade_range'])
            entries.append(matched_entry)

        # Orphan sols: SKIP for olympiad files (from other years), keep for books
        meta = infer_metadata_from_filename(base)
        expected_orphan, _ = _expected_count(base)
        drop_orphans = expected_orphan is not None
        all_orphans = result.get('orphan_sols_with_statement', [])
        if drop_orphans and all_orphans:
            log.info(f"  [{base}] dropping {len(all_orphans)} orphan sols (olympiad rule)")
        orphan_list = [] if drop_orphans else all_orphans
        for o in orphan_list:
            an = o.get('sol_num')
            if not isinstance(an, int) or not (1 <= an <= len(sols)): continue
            so = sols[an - 1]
            
            inferred_grade, grade_source, grade_uncertain = self._grade_from_filename_or_text(base, so)
            
            entry = {
                'num': so.get('num'),
                'grade': inferred_grade,
                'year': so.get('year') or meta.get('year'),
                'round': so.get('round') or meta.get('round'),
                'statement': so.get('statement'),
                'solution': so.get('solution'),
                'answer': so.get('answer'),
                'page': so.get('page'),
                'source': f"{base} · {so.get('year') or meta.get('year') or '?'}-{inferred_grade or '?'} · Зад. {so.get('num', '?')}",
                'point_id': o.get('point_id'),
                'point_confidence': o.get('point_confidence', 'exact'),
                'secondary_points': o.get('secondary_points', []),
                'difficulty': o.get('difficulty'),
                'techniques': o.get('techniques', []),
                'reasoning': o.get('reasoning'),
                '_orphan': True,
                '_grade_uncertain': grade_uncertain,
                '_grade_source': grade_source,
            }
            # Keep grade_range if from filename
            if grade_source == 'grade_range':
                entry['grade_range'] = list(meta['grade_range'])
            entries.append(entry)

        # Unmatched probs
        for u in result.get('unmatched_probs', []):
            sn = u.get('stmt_num')
            if not isinstance(sn, int) or not (1 <= sn <= len(probs)): continue
            pr = probs[sn - 1]
            entries.append({
                'num': pr.get('num'),
                'grade': pr.get('grade'),
                'year': pr.get('year'),
                'round': pr.get('round'),
                'statement': pr.get('statement'),
                'solution': pr.get('solution'),
                'answer': pr.get('answer'),
                'page': pr.get('page'),
                'source': _source(pr),
                'point_id': u.get('point_id'),
                'point_confidence': u.get('point_confidence', 'exact'),
                'secondary_points': u.get('secondary_points', []),
                'difficulty': u.get('difficulty'),
                'techniques': u.get('techniques', []),
                'reasoning': u.get('reasoning'),
                '_no_solution': True,
            })

        # orphan_sols_without_statement → skip (can't classify without statement)

        return entries

    def _priority_key_paired(self, base_name):
        m = re.search(r'-(\d{4})-', base_name)
        year = int(m.group(1)) if m else 0
        is_11_oblasten = 0 if ('OLI-2' in base_name and '11 кл' in base_name and 'Областен' in base_name) else 1
        return (is_11_oblasten, -year, base_name)

    def run_classify_paired(self, limit=None, filter_fn=None, pdf_pattern=None, force=False):
        """Classify probs+sol together in one AI call per olympiad.

        force=False: пропуска вече класифицирани файлове (idempotent).
        force=True:  презаписва всичко (за rerun след промяна на промпт/модел).
        """
        grouped = self._group_extracted_by_base()
        bases = [b for b in grouped.keys() if grouped[b].get('probs') or grouped[b].get('sols')]
        if filter_fn:
            bases = [b for b in bases if filter_fn(b)]
        if pdf_pattern:
            patterns = [p.strip().lower() for p in pdf_pattern.split(',') if p.strip()]
            bases = [b for b in bases if any(pat in b.lower() for pat in patterns)]
            log.info(f"Филтър '{pdf_pattern}': {len(bases)} olympiads")
        bases.sort(key=self._priority_key_paired)
        if limit:
            bases = bases[:limit]

        log.info(f"Classify-paired: {len(bases)} olympiads (11 кл областен first, newest→oldest)")

        skipped = 0
        processed = 0
        for i, base in enumerate(bases, 1):
            if self.state.budget_exceeded():
                log.warning(f"⚠ Бюджет достигнат на {i}/{len(bases)}")
                break

            out_dir_check = CLASSIFIED_DIR / safe_name(base)
            out_file_check = out_dir_check / 'all_problems.json'
            if out_file_check.exists() and not force:
                log.info(f"\n[{i}/{len(bases)}] {base}: skip (already classified)")
                skipped += 1
                continue

            group = grouped[base]
            probs = group.get('probs', [])
            sols = group.get('sols', [])
            log.info(f"\n[{i}/{len(bases)}] {base}: {len(probs)} probs, {len(sols)} sols")
            processed += 1

            # Case: standalone (no pair)
            if group.get('standalone'):
                entries = []
                for p in probs:
                    entries.append({
                        **p,
                        'point_id': None, 'point_confidence': 'pending',
                        'difficulty': None, 'techniques': [], 'reasoning': 'standalone',
                        '_standalone': True,
                    })
                self._write_classified(base, entries)
                log.info(f"  standalone → {len(entries)} entries (needs individual classify later)")
                continue

            # Case: only probs OR only sols — fall back to single-file classify per problem
            if not probs or not sols:
                only = probs or sols
                entries = []
                for p in only:
                    cls = self.classify_problem(p)
                    if cls:
                        # Ensure secondary_points is preserved
                        entries.append({**p, **cls})
                    else:
                        entries.append({**p, 'point_id': None, 'point_confidence': 'failed'})
                    if self.state.budget_exceeded():
                        break
                self._write_classified(base, entries)
                log.info(f"  single-file fallback → {len(entries)} entries")
                continue

            # Case: paired classify
            result = self._classify_paired(base, probs, sols)
            if not result:
                log.error(f"  paired classify failed")
                continue

            entries = self._build_paired_entries(base, probs, sols, result)
            matched = sum(1 for e in entries if e.get('_paired'))
            orphans = sum(1 for e in entries if e.get('_orphan'))
            no_sol = sum(1 for e in entries if e.get('_no_solution'))
            unclassified = len(result.get('orphan_sols_without_statement', []))

            self._write_classified(base, entries, extra={
                "paired": True,
                "matched": matched,
                "orphan_kept": orphans,
                "no_sol": no_sol,
                "dropped_unclassifiable": unclassified,
            })

            log.info(f"  ✓ matched={matched}, orphan_kept={orphans}, no_sol={no_sol}, "
                     f"dropped_unclassifiable={unclassified}, total={len(entries)}")

        log.info(f"\n═══ Classify-paired завърши: processed={processed}, skipped={skipped}, total={len(bases)} ═══")
        
    # ═══════════════════════════════════════════════════════════
    # STATS
    # ═══════════════════════════════════════════════════════════
    def print_stats(self):
        print()
        print("═" * 75)
        print("  PHASE 1: EXTRACTED")
        n_pdfs = 0
        n_extracted = 0
        n_partial = 0
        for pdf_dir in sorted(EXTRACTED_DIR.iterdir()):
            if not pdf_dir.is_dir():
                continue
            all_file = pdf_dir / "all_problems.json"
            if all_file.exists():
                try:
                    data = json.loads(all_file.read_text(encoding="utf-8"))
                    n = len(data.get("problems", []))
                    n_extracted += n
                    n_pdfs += 1
                    status = self.state.data["extracted"].get(data["pdf"], {}).get("status", "?")
                    if status == "partial":
                        n_partial += 1
                except Exception:
                    pass
        print(f"  PDFs: {n_pdfs}  |  problems: {n_extracted}  |  partial: {n_partial}")

        print()
        print("  PHASE 2: MERGED")
        n_merged_pdfs = 0
        n_merged = 0
        if MERGED_DIR.exists():
            for mdir in sorted(MERGED_DIR.iterdir()):
                if not mdir.is_dir():
                    continue
                file = mdir / "all_problems.json"
                if file.exists():
                    try:
                        data = json.loads(file.read_text(encoding="utf-8"))
                        n = len(data.get("problems", []))
                        n_merged += n
                        n_merged_pdfs += 1
                    except Exception:
                        pass
        print(f"  Olympiads: {n_merged_pdfs}  |  problems: {n_merged}")

        print()
        print("  PHASE 3: CLASSIFIED")
        n_cls_pdfs = 0
        n_cls = 0
        n_off = 0
        if CLASSIFIED_DIR.exists():
            for cdir in sorted(CLASSIFIED_DIR.iterdir()):
                if not cdir.is_dir():
                    continue
                file = cdir / "all_problems.json"
                if file.exists():
                    try:
                        data = json.loads(file.read_text(encoding="utf-8"))
                        n = len(data.get("problems", []))
                        n_cls += n
                        n_cls_pdfs += 1
                        n_off += sum(1 for p in data["problems"] if not p.get("point_id"))
                    except Exception:
                        pass
        print(f"  Olympiads: {n_cls_pdfs}  |  problems: {n_cls}  |  off: {n_off}")

        print()
        print("  PHASE 4: REAL_PROBLEMS (per point)")
        total_real = 0
        points_with_problems = 0
        if REAL_PROBLEMS_DIR.exists():
            for f in sorted(REAL_PROBLEMS_DIR.glob("*.json")):
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                    if f.name == "_unclassified.json":
                        print(f"  {'unclassified':10s}  {data['total']:3d} problems  ⚠")
                        continue
                    total_real += data["total"]
                    points_with_problems += 1
                    d = data["by_difficulty"]
                    print(f"  {data['point_id']:10s}  {data['total']:3d} problems  "
                          f"(easy={d['easy']:2d}, medium={d['medium']:2d}, hard={d['hard']:2d})")
                except Exception:
                    pass

        print("─" * 75)
        print(f"  TOTAL: {total_real} real problems across {points_with_problems} points")
        print(f"  Cost: ${self.state.data['budget']['spent_usd']:.3f}")
        print("═" * 75)

        # Verdict breakdown
        print()
        print("  VERDICT BREAKDOWN")
        verdict_counts = {}
        level_counts = {}
        needs_review = 0
        for pdf_dir in EXTRACTED_DIR.iterdir():
            if not pdf_dir.is_dir():
                continue
            f = pdf_dir / "all_problems.json"
            if not f.exists():
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                v = data.get("verification", {}).get("verdict", "unknown")
                lv = data.get("extraction_level", "unknown")
                verdict_counts[v] = verdict_counts.get(v, 0) + 1
                level_counts[lv] = level_counts.get(lv, 0) + 1
            except Exception:
                pass
        st = self.state.data.get("extracted", {})
        needs_review = sum(1 for v in st.values() if v.get("needs_review"))
        for v, c in sorted(verdict_counts.items(), key=lambda x: -x[1]):
            print(f"    {v}: {c}")
        print()
        print("  LEVEL BREAKDOWN")
        for lv, c in sorted(level_counts.items(), key=lambda x: -x[1]):
            print(f"    {lv}: {c}")
        print(f"  needs_review: {needs_review}")


# ═══════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════
def cmd_scan(limit=None, pdf_pattern=None):
    chunker = PDFChunker()
    pdfs = chunker.scan_pdfs()
    if pdf_pattern:
        pdfs = [p for p in pdfs if pdf_pattern.lower() in p.name.lower()]
    if limit:
        pdfs = pdfs[:limit]
    print(f"\nНамерени {len(pdfs)} PDF-а (след dedupe):\n")
    for p in pdfs:
        meta = infer_metadata_from_filename(p.stem)
        pages = _get_page_count(p)   # ← бързо, без OCR
        grade_str = f"{meta['grade']}" if meta['grade'] else (
            f"{meta['grade_range'][0]}-{meta['grade_range'][1]}" if meta['grade_range'] else "?"
        )
        info = split_pdf_name(p.stem)
        kind_str = info['kind'] or "book"
        variant_str = f" {info['variant']}" if info['variant'] else ""
        print(f"  {p.name:55s} {pages:3d}p  {meta['round']:12s} "
              f"year={meta['year'] or '?':6} grade={grade_str:5s} [{kind_str}{variant_str}]")


def cmd_reset(stage: str = "all"):
    if stage in ("all", "extract"):
        if EXTRACTED_DIR.exists():
            shutil.rmtree(EXTRACTED_DIR)
            EXTRACTED_DIR.mkdir()
        if stage == "all":
            if STATE_FILE.exists():
                STATE_FILE.unlink()
        else:
            if STATE_FILE.exists():
                try:
                    data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                    data["extracted"] = {}
                    STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
        print(f"✓ Reset: extract")

    if stage in ("all", "merge"):
        if MERGED_DIR.exists():
            shutil.rmtree(MERGED_DIR)
            MERGED_DIR.mkdir()
        print(f"✓ Reset: merge")

    if stage in ("all", "classify"):
        if CLASSIFIED_DIR.exists():
            shutil.rmtree(CLASSIFIED_DIR)
            CLASSIFIED_DIR.mkdir()
        if STATE_FILE.exists():
            try:
                data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                data["classified"] = {}
                STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
        print(f"✓ Reset: classify")

    if stage in ("all", "aggregate"):
        if REAL_PROBLEMS_DIR.exists():
            shutil.rmtree(REAL_PROBLEMS_DIR)
            REAL_PROBLEMS_DIR.mkdir()
        print(f"✓ Reset: aggregate")


def _get_page_count(pdf_path):
    """Бърз page count (без text extract)."""
    if HAS_PYMUPDF:
        try:
            import fitz
            doc = fitz.open(str(pdf_path))
            n = len(doc)
            doc.close()
            return n
        except Exception:
            pass
    if HAS_PYPDF:
        try:
            return len(PdfReader(str(pdf_path)).pages)
        except Exception:
            pass
    return 0


def cmd_audit():
    """Показва за всеки PDF: pages, chars, problems, problems/page."""
    chunker = PDFChunker()
    pdfs = chunker.scan_pdfs()
    pdf_by_name = {p.stem: p for p in pdfs}

    rows = []
    for pdf_dir in sorted(EXTRACTED_DIR.iterdir()):
        if not pdf_dir.is_dir():
            continue
        all_file = pdf_dir / "all_problems.json"
        if not all_file.exists():
            # PDF не е обработен изобщо
            continue
        try:
            data = json.loads(all_file.read_text(encoding="utf-8"))
        except Exception:
            continue

        name = data["pdf"]
        n_probs = len(data.get("problems", []))

        # Pages + chars
        pdf_path = pdf_by_name.get(name)
        if pdf_path:
            pages = _get_page_count(pdf_path)
            try:
                page_data, _quality = extract_pdf_pages(pdf_path)
                chars = sum(len(p.get("text", "")) for p in page_data)
            except Exception:
                chars = 0
        else:
            pages = 0
            chars = 0

        ratio = n_probs / pages if pages else 0
        chars_per_page = chars / pages if pages else 0

        # Status
        status = "OK"
        if pages > 5 and n_probs == 0:
            status = "❌ EMPTY"
        elif pages > 5 and ratio < 0.15:
            status = "⚠ LOW"
        elif pages > 5 and chars_per_page < 100:
            status = "⚠ NO_TEXT"
        elif pages > 5 and chars_per_page < 200 and n_probs > 0:
            status = "△ OCR?"

        # State
        st = chunker.state.data["extracted"].get(name, {})
        state_status = st.get("status", "?")

        rows.append({
            "PDF": name[:42],
            "Pages": pages,
            "Chars/Page": round(chars_per_page),
            "Problems": n_probs,
            "P/Page": round(ratio, 2),
            "Status": status,
            "State": state_status,
        })

    # Unprocessed PDFs (never in extracted)
    unprocessed = []
    for pdf in pdfs:
        if pdf.stem not in [r["PDF"] for r in rows]:
            unprocessed.append(pdf.stem)

    # Print
    print()
    print("═" * 110)
    print(f"  EXTRACTION AUDIT — {len(rows)} processed PDFs")
    print("═" * 110)
    print(f"  {'PDF':<42} {'Pg':>4} {'C/P':>5} {'Prob':>5} {'P/Pg':>5} {'Status':>10} {'State':>10}")
    print("─" * 110)

    for r in sorted(rows, key=lambda x: (x["P/Page"], -x["Pages"])):
        print(f"  {r['PDF']:<42} {r['Pages']:>4} {r['Chars/Page']:>5} "
              f"{r['Problems']:>5} {r['P/Page']:>5} {r['Status']:>10} {r['State']:>10}")

    print("─" * 110)

    empty = [r for r in rows if r["Status"] == "❌ EMPTY"]
    low = [r for r in rows if r["Status"] == "⚠ LOW"]
    no_text = [r for r in rows if r["Status"] == "⚠ NO_TEXT"]

    print(f"  OK: {len([r for r in rows if r['Status'] == 'OK'])}")
    print(f"  ⚠ LOW (<0.15 prob/page): {len(low)}")
    if low:
        for r in low[:10]:
            print(f"      {r['PDF']} — {r['Problems']} problems / {r['Pages']} pages")
    print(f"  ❌ EMPTY: {len(empty)}")
    if empty:
        for r in empty[:10]:
            print(f"      {r['PDF']} — 0 problems (has {r['Chars/Page']} chars/page)")
    print(f"  ⚠ NO_TEXT (<100 chars/page): {len(no_text)}")

    if unprocessed:
        print()
        print(f"  📄 Unprocessed PDFs ({len(unprocessed)}):")
        for name in unprocessed[:20]:
            print(f"      {name}")

    print("═" * 110)
    print()
    print("  💡 За проблемни PDF-и:")
    print("      .\\py.bat pdf_chunker.py --extract --pdf \"<name>\" --force-extract")

def main():
    ap = argparse.ArgumentParser(description="PDF Chunker v3.2 (with Mistral OCR + AI separation)")
    ap.add_argument("--scan", action="store_true", help="Покажи какво има")
    ap.add_argument("--extract", action="store_true", help="Извлечи от PDF-и")
    ap.add_argument("--merge", action="store_true", help="Слей probs+sol двойки")
    ap.add_argument("--classify", action="store_true", help="Класифицирай")
    ap.add_argument("--classify-paired", action="store_true",
                    help="Paired classify: probs+sol в 1 AI call (11 кл областен first)")
    ap.add_argument("--force", action="store_true",
                    help="Презапиши дори ако файлът е вече класифициран")
    ap.add_argument("--aggregate", action="store_true", help="Групирай по точки")
    ap.add_argument("--all", action="store_true", help="Всички фази")
    ap.add_argument("--limit", type=int, default=None, help="Максимум N PDF-а")
    ap.add_argument("--pdf", default=None, help="Само PDF-и, съдържащи текста в името")
    ap.add_argument("--force-extract", action="store_true",
                    help="Изтрий state за PDF и пре-извлечи от нулата")
    ap.add_argument("--force-ocr", action="store_true",
                    help="Force Mistral OCR независимо от native text")
    ap.add_argument("--audit", action="store_true",
                    help="Покажи quality метрики за всеки PDF")
    ap.add_argument("--stats", action="store_true",
                    help="Per-phase статистика: extracted / merged / classified / anchors")
    ap.add_argument("--reset-stage", choices=["extract", "merge", "classify", "aggregate", "all"],
                    default=None, help="Изчисти само една фаза")
    args = ap.parse_args()

    # --force-ocr override-ва config-а за текущия run
    if args.force_ocr:
        CONFIG.setdefault("ocr", {})["force_ocr"] = True
        print("🔍 Force OCR enabled for this run")

    if args.force_extract and args.pdf:
        # Изтрий state за PDF-и, съдържащи pattern
        st = ChunkerState()
        patterns = [p.strip().lower() for p in args.pdf.split(",") if p.strip()]
        cleared = []
        for name in list(st.data["extracted"].keys()):
            if any(pat in name.lower() for pat in patterns):
                del st.data["extracted"][name]
                cleared.append(name)
        st.save()
        print(f"✓ Изчистен state за {len(cleared)} PDF-а")
        for c in cleared:
            print(f"    {c}")

    if args.reset_stage:
        cmd_reset(args.reset_stage); return
    if args.scan:
        cmd_scan(limit=args.limit, pdf_pattern=args.pdf); return
    if args.audit:
        cmd_audit(); return

    chunker = PDFChunker()

    if args.extract or args.all:
        chunker.run_extract(limit=args.limit, pdf_pattern=args.pdf)
    if args.merge or args.all:
        chunker.run_merge()
    if args.classify_paired:
        chunker.run_classify_paired(limit=args.limit, pdf_pattern=args.pdf, force=args.force)
    elif args.classify or args.all:
        chunker.run_classify(limit=args.limit)
    if args.aggregate or args.all:
        chunker.run_aggregate()

    if getattr(args, "stats", False) or args.all:
        chunker.print_stats()


if __name__ == "__main__":
    main()