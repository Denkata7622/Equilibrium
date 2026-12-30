#!/usr/bin/env python3
"""import_collections.py — извлича задачи от разбъркани сборници.

Работи с:
  • PDF (текстов слой чрез pdfplumber / pymupdf / pypdf, или OCR кеш)
  • OCR кеш JSON (generated/cache/ocr/<име>__v2.json)
  • .txt / .md
  • .docx

Изходът е staging директория с candidates.jsonl + review.md + summary.json.
Нищо не се записва в банката, докато не пуснеш --apply.

Примери:
  python pipeline/import_collections.py scan "Материали_EN/book-12.pdf"
  python pipeline/import_collections.py scan "Теми с Лекции" --ocr --min-confidence 0.7
  python pipeline/import_collections.py scan generated/cache/ocr/BMC_2003-2006__v2.json --apply

За сканирани PDF-и без текстов слой:
  1) пусни с --ocr (Mistral OCR, използва config.json → ocr), или
  2) предварително генерирай OCR кеш с pipeline/run_ocr_all.py.
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
import unicodedata
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
PIPELINE_DIR = Path(__file__).resolve().parent
OCR_DIR = ROOT / "generated" / "cache" / "ocr"
BANK_FILE = ROOT / "data" / "problem_bank.js"
STEPS_FILE = ROOT / "data" / "steps.js"
CONFIG_FILE = PIPELINE_DIR / "config.json"
COLLECTIONS_CLASSIFIED = ROOT / "generated" / "cache" / "classified" / "collections" / "all_problems.json"
DEFAULT_OUT_ROOT = ROOT / "generated" / "collections"

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════
# TOPIC CLASSIFICATION (лексикална, детерминистична, без API)
# ═══════════════════════════════════════════════════════════════
TOPIC_GROUPS = [
    ("geometry", [
        "триъгълник", "окръжност", "ъгъл", "допирателна", "хорда", "вписан",
        "четириъгълник", "медиана", "височина", "ъглополовяща", "пресечна",
        "геометр", "точка", "отсечка", "лице", "периметър", "triangle",
        "circle", "angle", "tangent", "chord", "cyclic", "quadrilateral",
        "midpoint", "altitude", "bisector", "perimeter", "area",
    ]),
    ("number_theory", [
        "делител", "просто число", "прости числа", "остатък", "модул", "нод", "нок",
        "дели", "делят", "цифр", "цяло число", "естествени", "просто", "прости",
        "дроб", "nok", "nod", "prime", "divisor", "remainder", "modulo", "digit",
        "gcd", "lcm", "integer", "divisible", "number",
    ]),
    ("combinatorics", [
        "колко начина", "пермутац", "комбинац", "граф", "оцветяван", "подмножеств",
        "разбиван", "вероятн", "стратег", "печеливш", "игра", "турнир",
        "table", "coloring", "graph", "subset", "permutation", "combination",
        "probability", "tournament", "winning strategy", "arrangement",
    ]),
    ("inequalities", [
        "неравенство", "am-gm", "am–gm", "cauchy", "коши", "хьолдер", "йенсен",
        "средни", "оценка", "минимум", "максимум", "неравенства", "inequality",
        "minimum", "maximum", "greater than", "less than",
    ]),
    ("functional_equations", [
        "функционално", "функция", "f(x)", "f (x)", "functional equation", "function",
    ]),
    ("polynomials", [
        "полином", "полиноми", "коефициент", "polynomial", "coefficient", "degree",
    ]),
    ("sequences", [
        "редица", "прогресия", "рекурент", "sequence", "progression", "recurrence",
    ]),
    ("algebra", [
        "уравнение", "система", "параметър", "намерете всички", "equation",
        "system", "parameter", "стойности",
    ]),
]


def normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = text.replace("–", "-").replace("—", "-")
    text = re.sub(r"[^\wа-яА-Я0-9\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def classify_topic(text: str) -> str:
    t = " " + normalize_text(text) + " "
    best, best_score = "other", 0
    for topic, words in TOPIC_GROUPS:
        score = 0
        for w in words:
            w2 = normalize_text(w)
            if not w2:
                continue
            # За кратки думи искаме граница, за да не ловим случайни вътрешни срички.
            if len(w2) <= 3:
                if f" {w2} " in t:
                    score += 1
            elif w2 in t:
                score += 1
        if score > best_score:
            best, best_score = topic, score
    return best


# ═══════════════════════════════════════════════════════════════
# TEXT CLEANUP
# ═══════════════════════════════════════════════════════════════
LIGATURES = {
    "ﬁ": "fi", "ﬂ": "fl", "ﬀ": "ff", "ﬃ": "ffi", "ﬄ": "ffl",
    "\u00ad": "", "\u200b": "", "\ufeff": "",
}


def clean_page_text(text: str) -> str:
    text = text or ""
    for a, b in LIGATURES.items():
        text = text.replace(a, b)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n")
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)  # OCR image links
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)       # hyphenated line break
    text = "\n".join(line.strip() for line in text.splitlines())
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def strip_repeated_lines(pages: list[str]) -> list[str]:
    """Маха повтарящи се хедъри/футъри и сами стр. номера."""
    if len(pages) < 3:
        return pages
    counts = Counter()
    for page in pages:
        seen = set()
        for line in page.splitlines():
            s = line.strip()
            if s and len(s) <= 100:
                seen.add(s.lower())
        counts.update(seen)
    threshold = max(3, int(len(pages) * 0.35))
    repeated = {line for line, n in counts.items() if n >= threshold}
    out = []
    for page in pages:
        kept = []
        for line in page.splitlines():
            s = line.strip()
            if s.lower() in repeated:
                continue
            if re.fullmatch(r"\d{1,4}", s):
                continue
            kept.append(line)
        out.append("\n".join(kept).strip())
    return out


# ═══════════════════════════════════════════════════════════════
# DOCUMENT EXTRACTION
# ═══════════════════════════════════════════════════════════════
def safe_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip()


def ocr_cache_path(pdf_path: Path) -> Path:
    return OCR_DIR / f"{safe_name(pdf_path.stem)}__v2.json"


def read_ocr_cache(path: Path) -> list[str]:
    cache = ocr_cache_path(path) if path.suffix.lower() == ".pdf" else path
    if not cache.exists():
        return []
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    pages = []
    for item in data:
        if isinstance(item, dict):
            pages.append(clean_page_text(str(item.get("text") or "")))
        elif isinstance(item, str):
            pages.append(clean_page_text(item))
    return [p for p in pages if p.strip()]


def _pdfplumber_pages(path: Path) -> list[str]:
    import pdfplumber  # optional dependency
    pages = []
    with pdfplumber.open(str(path)) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ""
            # Двуколонен layout: ако има голяма вертикална празнина по средата,
            # четем лявата колона преди дясната.
            try:
                words = page.extract_words(x_tolerance=2, y_tolerance=3)
                if len(words) >= 80 and page.width:
                    centers = sorted((w["x0"] + w["x1"]) / 2 for w in words)
                    gap, cut = 0, 0
                    for i in range(1, len(centers)):
                        if 0.15 * page.width < centers[i - 1] < 0.85 * page.width:
                            d = centers[i] - centers[i - 1]
                            if d > gap:
                                gap, cut = d, (centers[i - 1] + centers[i]) / 2
                    left_n = sum(1 for w in words if (w["x0"] + w["x1"]) / 2 < cut)
                    if gap > 0.10 * page.width and 0.25 < left_n / len(words) < 0.75:
                        left = page.crop((0, 0, cut, page.height)).extract_text() or ""
                        right = page.crop((cut, 0, page.width, page.height)).extract_text() or ""
                        if left.strip() and right.strip():
                            text = left + "\n" + right
            except Exception:
                pass
            pages.append(clean_page_text(text))
    return pages


def _pymupdf_pages(path: Path) -> list[str]:
    import fitz  # PyMuPDF, optional
    pages = []
    doc = fitz.open(str(path))
    try:
        for page in doc:
            pages.append(clean_page_text(page.get_text("text") or ""))
    finally:
        doc.close()
    return pages


def _pypdf_pages(path: Path) -> list[str]:
    from pypdf import PdfReader  # optional
    reader = PdfReader(str(path))
    return [clean_page_text((p.extract_text() or "")) for p in reader.pages]


def _native_pdf_pages(path: Path) -> tuple[list[str], str]:
    best_pages, best_method, best_chars = [], "", 0
    for method, fn in (("pdfplumber", _pdfplumber_pages), ("pymupdf", _pymupdf_pages), ("pypdf", _pypdf_pages)):
        try:
            pages = fn(path)
        except Exception:
            continue
        chars = sum(len(p) for p in pages)
        if chars > best_chars:
            best_pages, best_method, best_chars = pages, method, chars
    return best_pages, best_method


def _load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def ocr_pdf_via_api(path: Path) -> list[str]:
    """OCR fallback през същия Mistral endpoint, ако е конфигуриран."""
    cfg = _load_config().get("ocr", {})
    if not cfg.get("enabled") or not cfg.get("api_key") or not cfg.get("api_url"):
        print(f"  ! OCR не е конфигуриран за {path.name}", file=sys.stderr)
        return []
    if path.stat().st_size > 15 * 1024 * 1024:
        print(f"  ! {path.name} е >15MB — OCR пропуснат (лимит на payload-а)", file=sys.stderr)
        return []
    payload = {
        "model": cfg.get("model", "mistral-ocr-latest"),
        "document": {
            "type": "document_url",
            "document_url": "data:application/pdf;base64," + base64.b64encode(path.read_bytes()).decode(),
        },
        "include_image_base64": False,
    }
    req = urllib.request.Request(
        cfg["api_url"],
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as e:
        print(f"  ! OCR грешка за {path.name}: {e}", file=sys.stderr)
        return []
    pages = [clean_page_text(str(p.get("markdown") or "")) for p in data.get("pages", [])]
    pages = [p for p in pages if p.strip()]
    if pages:
        try:
            OCR_DIR.mkdir(parents=True, exist_ok=True)
            ocr_cache_path(path).write_text(
                json.dumps([{"page": i, "text": t} for i, t in enumerate(pages, 1)], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
    return pages


def read_docx(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml")
    root = ET.fromstring(xml)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    paragraphs = []
    for p in root.findall(".//w:p", ns):
        texts = [t.text or "" for t in p.findall(".//w:t", ns)]
        if texts:
            paragraphs.append("".join(texts))
    return ["\n".join(paragraphs)]


def extract_document(path: Path, use_cache: bool = True, ocr: bool = False) -> dict:
    """Връща {pages, method, warnings}."""
    suffix = path.suffix.lower()
    warnings: list[str] = []
    if suffix in (".txt", ".md"):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        return {"pages": [clean_page_text(p) for p in text.split("\f")], "method": "text", "warnings": warnings}
    if suffix == ".json":
        pages = read_ocr_cache(path)
        if not pages:
            warnings.append("JSON не изглежда като OCR кеш с pages[].text")
        return {"pages": pages, "method": "ocr-cache", "warnings": warnings}
    if suffix == ".docx":
        return {"pages": [clean_page_text(p) for p in read_docx(path)], "method": "docx", "warnings": warnings}
    if suffix != ".pdf":
        warnings.append(f"неподдържан формат: {suffix}")
        return {"pages": [], "method": "none", "warnings": warnings}

    native, method = _native_pdf_pages(path)
    native_chars = sum(len(p) for p in native)
    if native and native_chars / max(1, len(native)) >= 120:
        return {"pages": native, "method": method, "warnings": warnings}

    if use_cache:
        cached = read_ocr_cache(path)
        if cached:
            return {"pages": cached, "method": "ocr-cache", "warnings": warnings}

    if ocr:
        print(f"  → OCR: {path.name}")
        pages = ocr_pdf_via_api(path)
        if pages:
            return {"pages": pages, "method": "ocr-api", "warnings": warnings}
        warnings.append("OCR не върна текст")

    if native:
        warnings.append(f"малко текстов слой ({native_chars} знака) — качеството може да е ниско")
        return {"pages": native, "method": method, "warnings": warnings}
    warnings.append("няма текстов слой и няма OCR кеш (пусни с --ocr)")
    return {"pages": [], "method": "none", "warnings": warnings}


# ═══════════════════════════════════════════════════════════════
# METADATA
# ═══════════════════════════════════════════════════════════════
def infer_meta(path: Path, source_title: str | None = None) -> dict:
    s = f"{path} {path.name}".lower()
    years = re.findall(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)", s)
    year = int(years[0]) if years else None
    grade = None
    m = re.search(r"(\d{1,2})\s*(?:клас|кл\.?|class)", s)
    if m and 5 <= int(m.group(1)) <= 12:
        grade = int(m.group(1))
    m = re.search(r"(\d{1,2})\s*[-–]\s*(\d{1,2})\s*(?:клас|кл\.?|class)", s)
    if m:
        # За файлове като BMC_2003-2006 няма клас — това е година, не клас.
        lo, hi = int(m.group(1)), int(m.group(2))
        if 5 <= lo <= 12 and 5 <= hi <= 12:
            grade = None

    if "областен" in s or "regional" in s:
        rnd = "oblasten"
    elif "национален" in s or "national" in s or "nom" in s:
        rnd = "nacionalen"
    elif "bmo" in s:
        rnd = "bmo"
    elif "bms" in s:
        rnd = "bms"
    elif "bmc" in s:
        rnd = "bmc"
    elif re.search(r"(^|[^a-z])ot([^a-z]|$)", s):
        rnd = "ot"
    else:
        rnd = "collection"
    return {
        "year": year,
        "grade": grade,
        "round": rnd,
        "source": (source_title or path.stem).strip(),
    }


# ═══════════════════════════════════════════════════════════════
# SEGMENTATION
# ═══════════════════════════════════════════════════════════════
EXPLICIT_RE = re.compile(
    r"(?m)^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*)?"
    r"(?:Задача|Зад\.?|Problem|Exercise|Упражнение|Задание)\s*№?\s*"
    r"(\d+(?:[.\-]\d+)*)\.?[ \t]*(?:\*\*)?"
)
BARE_RE = re.compile(r"(?m)^[ \t]*(?:\*\*)?(\d{1,3})[.)]\s+(?=\S)")
HEADING_RE = re.compile(
    r"(?m)^(?:#{1,3}\s*.+|(?:Тема|Глава|Раздел|Chapter|Section|Part|Част)\b.*)$"
)
SOLUTION_RE = re.compile(
    r"(?i)(?:\n|^|\s)(?:\*\*)?(Решение|Solution|Отговор|Answer|Упътване|Hint)(?:\*\*)?\s*[.:]?\s+"
)


def split_solution(text: str) -> dict:
    m = SOLUTION_RE.search(text)
    if not m or m.start() < 20:
        return {"statement": text.strip(), "solution": "", "answer": ""}
    head = text[:m.start()].strip()
    tail = text[m.end():].strip()
    if re.fullmatch(r"Отговор|Answer", m.group(1), re.I):
        return {"statement": head, "solution": "", "answer": tail}
    return {"statement": head, "solution": tail, "answer": ""}


AUTHOR_LINE_RE = re.compile(
    r"^[A-ZА-Я][\w\-]+(?: [A-ZА-Я][\w\-]+){1,3}"
    r"(?:,\s*[A-ZА-Я][\w\-]+(?: [A-ZА-Я][\w\-]+){1,3})*$"
)


def strip_trailing_authors(text: str) -> tuple[str, str]:
    """Маха опашна линия с автор/автори (среща се в сборниците)."""
    lines = text.rstrip().splitlines()
    authors = []
    while lines:
        last = lines[-1].strip()
        if last and len(last) <= 80 and AUTHOR_LINE_RE.fullmatch(last) and not re.search(r"[=<>$\\0-9]", last):
            authors.insert(0, last)
            lines.pop()
            while lines and not lines[-1].strip():
                lines.pop()
        else:
            break
    return "\n".join(lines).strip(), "; ".join(authors)


def _find_markers(text: str) -> tuple[list[re.Match], bool]:
    explicit = list(EXPLICIT_RE.finditer(text))
    if explicit:
        return explicit, True
    bare = list(BARE_RE.finditer(text))
    if len(bare) >= 2:
        return bare, False
    return [], False


def _confidence(statement: str, solution: str, topic: str, explicit: bool,
                section: str, answer: str) -> tuple[float, list[str]]:
    score = 0.80 if explicit else 0.56
    reasons = ["явен маркер"] if explicit else ["номериран списък"]
    if 50 <= len(statement) <= 1600:
        score += 0.06
        reasons.append("добра дължина")
    if re.search(r"[=<>^_$\\]", statement):
        score += 0.05
        reasons.append("математическа нотация")
    if solution:
        score += 0.05
        reasons.append("има решение")
    if answer:
        score += 0.02
    if topic != "other":
        score += 0.03
        reasons.append(f"тема: {topic}")
    if section:
        score += 0.02
        reasons.append("има заглавие на раздел")
    return min(0.98, round(score, 2)), reasons


def segment_text(text: str, meta: dict, source_file: str) -> list[dict]:
    markers, explicit = _find_markers(text)
    if not markers:
        return []
    headings = list(HEADING_RE.finditer(text))
    out = []
    for i, m in enumerate(markers):
        end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
        raw = text[m.end():end].strip()
        if len(raw) < 20:
            continue
        parts = split_solution(raw)
        statement, authors = strip_trailing_authors(parts["statement"])
        solution, solution_authors = strip_trailing_authors(parts["solution"]) if parts["solution"] else ("", "")
        if solution_authors:
            authors = "; ".join(a for a in (authors, solution_authors) if a)
        statement = statement.strip()
        if len(statement) < 20:
            continue
        section = ""
        for h in headings:
            if h.start() < m.start():
                section = re.sub(r"^#{1,3}\s*", "", h.group(0)).strip()
            else:
                break
        num = m.group(1)
        grade = meta.get("grade")
        if grade is None and re.match(r"^(8|9|10|11|12)\.", num):
            grade = int(num.split(".", 1)[0])
        topic = classify_topic(statement)
        conf, reasons = _confidence(statement, solution, topic, explicit, section, parts["answer"])
        page = text.count("\f", 0, m.start()) + 1
        out.append({
            "num": num,
            "statement": statement,
            "solution": solution,
            "answer": parts["answer"],
            "author": authors,
            "topic": topic,
            "section": section,
            "confidence": conf,
            "reasons": reasons,
            "page": page,
            "source_file": source_file,
            "source": meta.get("source") or source_file,
            "round": meta.get("round") or "collection",
            "year": meta.get("year"),
            "grade": grade,
        })
    return out


# ═══════════════════════════════════════════════════════════════
# DEDUPE
# ═══════════════════════════════════════════════════════════════
def _stem(word: str) -> str:
    """Лек български стемър — достатъчен за dedupe на сходни условия."""
    if len(word) > 5:
        for suffix in ("ията", "ият", "ите", "ата", "ът", "ят", "их", "ия", "та", "то", "а", "я", "е", "и", "о"):
            if word.endswith(suffix) and len(word) - len(suffix) >= 4:
                return word[:-len(suffix)]
    return word


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[\wа-яА-Я0-9]+", normalize_text(text))
    return {_stem(w) for w in words if len(w) > 3}


class Deduper:
    def __init__(self):
        self.texts: dict[str, set[str]] = {}
        self.index: dict[str, set[str]] = {}
        self.exact: dict[str, str] = {}

    @staticmethod
    def _norm(text: str) -> str:
        return normalize_text(text)

    def add(self, doc_id: str, text: str):
        n = self._norm(text)
        if not n:
            return
        self.exact.setdefault(n, doc_id)
        toks = _tokens(text)
        self.texts[doc_id] = toks
        for t in toks:
            self.index.setdefault(t, set()).add(doc_id)

    def find(self, text: str, threshold: float = 0.80) -> str | None:
        n = self._norm(text)
        if n in self.exact:
            return self.exact[n]
        toks = _tokens(text)
        if not toks:
            return None
        pool: set[str] = set()
        # Редките думи дават по-малко кандидати и по-бързо търсене.
        for t in toks:
            ids = self.index.get(t)
            if ids and len(ids) <= 500:
                pool.update(ids)
        if not pool:
            return None
        for doc_id in pool:
            other = self.texts.get(doc_id)
            if not other:
                continue
            inter = len(toks & other)
            if inter / (len(toks) + len(other) - inter) >= threshold:
                return doc_id
        return None


def load_bank_problems() -> list[dict]:
    if not BANK_FILE.exists():
        return []
    try:
        s = BANK_FILE.read_text(encoding="utf-8")
        start, end = s.find("["), s.rfind("]")
        if start < 0 or end < start:
            return []
        return json.loads(s[start:end + 1])
    except Exception:
        return []


# ═══════════════════════════════════════════════════════════════
# SCAN / OUTPUT
# ═══════════════════════════════════════════════════════════════
def collect_files(paths: list[str]) -> list[Path]:
    files: list[Path] = []
    exts = {".pdf", ".txt", ".md", ".docx", ".json"}
    for raw in paths:
        p = Path(raw)
        if not p.is_absolute():
            p = (Path.cwd() / p).resolve()
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and f.suffix.lower() in exts:
                    files.append(f)
        elif p.is_file():
            files.append(p)
        else:
            print(f"! Не съществува: {p}", file=sys.stderr)
    # Уникални по реален път.
    seen, out = set(), []
    for f in files:
        key = str(f.resolve()).lower()
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def scan(paths: list[str], out_dir: Path, *, use_cache=True, ocr=False,
         min_confidence=0.62, apply=False, title=None) -> dict:
    files = collect_files(paths)
    if not files:
        raise SystemExit("Няма намерени файлове. Провери пътя.")

    bank = load_bank_problems()
    dedupe = Deduper()
    for p in bank:
        dedupe.add(str(p.get("id") or p.get("source") or "bank"), p.get("statement") or "")

    all_candidates: list[dict] = []
    warnings: list[str] = []
    files_summary = []
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    for idx, f in enumerate(files, 1):
        print(f"[{idx}/{len(files)}] {f.name}")
        doc = extract_document(f, use_cache=use_cache, ocr=ocr)
        pages = strip_repeated_lines(doc["pages"])
        pages = [clean_page_text(p) for p in pages]
        for w in doc["warnings"]:
            warnings.append(f"{f.name}: {w}")
        if not pages or not any(pages):
            print("  → няма текст")
            files_summary.append({"file": str(f), "method": doc["method"], "candidates": 0, "warnings": doc["warnings"]})
            continue
        text = "\f".join(pages)
        meta = infer_meta(f, title)
        cands = segment_text(text, meta, str(f.relative_to(ROOT)) if f.is_relative_to(ROOT) else str(f))
        kept = []
        for c in cands:
            dup = dedupe.find(c["statement"], 0.84)
            if dup:
                c["duplicate_of"] = dup
                c["status"] = "duplicate"
            else:
                c["status"] = "ok" if c["confidence"] >= min_confidence else "needs_review"
                dedupe.add(f"{stamp}-{f.stem}-{len(all_candidates)}", c["statement"])
            c["source_file"] = c["source_file"]
            kept.append(c)
        all_candidates.extend(kept)
        files_summary.append({"file": str(f), "method": doc["method"], "pages": len(pages),
                              "candidates": len(kept), "warnings": doc["warnings"]})
        print(f"  → {doc['method']}: {len(pages)} стр., {len(kept)} кандидата")

    for i, c in enumerate(all_candidates):
        c["id"] = f"col-{stamp}-{i:04d}"
        c["source_meta"] = {
            "file": c.get("source_file"),
            "page": c.get("page"),
            "section": c.get("section"),
            "num": c.get("num"),
        }

    write_outputs(out_dir, all_candidates, files_summary, warnings, min_confidence)
    applied = {"count": 0, "path": None}
    if apply:
        applied = apply_candidates(all_candidates, min_confidence)
        run_builder()
    stats = {
        "files": len(files),
        "candidates": len(all_candidates),
        "duplicates": sum(1 for c in all_candidates if c.get("duplicate_of")),
        "needs_review": sum(1 for c in all_candidates if c.get("status") == "needs_review"),
        "ready": sum(1 for c in all_candidates if c.get("status") == "ok"),
        "applied": applied,
        "out_dir": str(out_dir),
    }
    print("\nГотово.")
    print(f"  Кандидати: {stats['candidates']} · готови: {stats['ready']} · за преглед: {stats['needs_review']} · дубликати: {stats['duplicates']}")
    print(f"  Преглед: {out_dir / 'review.md'}")
    if apply:
        print(f"  Добавени в банката: {applied['count']}")
    return stats


def write_outputs(out_dir: Path, candidates: list[dict], files_summary: list[dict], warnings: list[str],
                  min_confidence: float):
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "candidates.jsonl").open("w", encoding="utf-8") as f:
        for c in candidates:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")
    (out_dir / "candidates.json").write_text(json.dumps(candidates, ensure_ascii=False, indent=2), encoding="utf-8")

    by_topic = Counter(c["topic"] for c in candidates)
    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "min_confidence": min_confidence,
        "files": files_summary,
        "warnings": warnings,
        "candidates": len(candidates),
        "by_topic": dict(by_topic),
        "duplicates": sum(1 for c in candidates if c.get("duplicate_of")),
        "needs_review": sum(1 for c in candidates if c.get("status") == "needs_review"),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "# Задачи от сборници — за преглед",
        "",
        f"Генерирано: {summary['generated_at']} · кандидати: {len(candidates)} · "
        f"готови: {summary['ready'] if 'ready' in summary else sum(1 for c in candidates if c.get('status') == 'ok')}",
        "",
        "Провери условията и решенията. Само `status: ok` и `confidence >= %.2f` влизат при `--apply`." % min_confidence,
        "",
    ]
    grouped: dict[str, list[dict]] = {}
    for c in candidates:
        grouped.setdefault(c["topic"], []).append(c)
    for topic in sorted(grouped):
        lines += [f"## {topic} ({len(grouped[topic])})", ""]
        for c in sorted(grouped[topic], key=lambda x: (x.get("source"), x.get("page") or 0, x.get("num") or "")):
            dup = f" · ДУБЛИКАТ на `{c['duplicate_of']}`" if c.get("duplicate_of") else ""
            status = "ok" if c.get("status") == "ok" else c.get("status")
            lines += [
                f"### {c.get('source')} · стр. {c.get('page')} · №{c.get('num')} · {c['confidence']:.2f} · {status}{dup}",
                "",
            ]
            if c.get("section"):
                lines += [f"*Раздел:* {c['section']}", ""]
            lines += [c["statement"], ""]
            if c.get("solution"):
                sol = c["solution"]
                lines += ["*Решение (начало):* " + sol[:500].replace("\n", " ") + ("…" if len(sol) > 500 else ""), ""]
            lines += [f"`{c['id']}`", "", "---", ""]
    (out_dir / "review.md").write_text("\n".join(lines), encoding="utf-8")


def apply_candidates(candidates: list[dict], min_confidence: float) -> dict:
    keep = [c for c in candidates
            if c.get("status") == "ok" and not c.get("duplicate_of")
            and c.get("confidence", 0) >= min_confidence]
    existing = []
    if COLLECTIONS_CLASSIFIED.exists():
        try:
            existing = json.loads(COLLECTIONS_CLASSIFIED.read_text(encoding="utf-8")).get("problems", [])
        except Exception:
            existing = []
    seen = Deduper()
    for p in existing:
        seen.add(str(p.get("source") or p.get("statement")), p.get("statement", ""))

    added = []
    for c in keep:
        if seen.find(c["statement"], 0.84):
            continue
        seen.add(c["id"], c["statement"])
        added.append({
            "statement": c["statement"],
            "solution": c.get("solution", ""),
            "answer": c.get("answer", ""),
            "round": c.get("round") or "collection",
            "year": c.get("year"),
            "grade": c.get("grade"),
            "num": c.get("num"),
            "point_id": None,
            "secondary_points": [],
            "difficulty": None,
            "source": f"{c.get('source')} · стр. {c.get('page')}" if c.get("source") else c.get("source",
                                                                                                  "сборник"),
            "topic": c.get("topic"),
            "section": c.get("section"),
            "tags": [c.get("topic")] if c.get("topic") else [],
            "confidence": c.get("confidence"),
            "collection": True,
        })

    COLLECTIONS_CLASSIFIED.parent.mkdir(parents=True, exist_ok=True)
    payload = {"pdf": "collections", "problems": existing + added}
    COLLECTIONS_CLASSIFIED.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"count": len(added), "path": str(COLLECTIONS_CLASSIFIED)}


def run_builder():
    builder = PIPELINE_DIR / "build_problem_bank.py"
    if not builder.exists():
        print("! Липсва build_problem_bank.py — банката не е презаредена", file=sys.stderr)
        return
    try:
        subprocess.run([sys.executable, str(builder)], cwd=str(ROOT), check=True)
    except Exception as e:
        print(f"! Банката не се презареди: {e}", file=sys.stderr)


# ═══════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════
def main():
    ap = argparse.ArgumentParser(description="Извлича задачи от разбъркани сборници (PDF/OCR/TXT/DOCX).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("scan", help="сканира файлове/папки и прави staging за преглед")
    sc.add_argument("paths", nargs="+", help="PDF/JSON/TXT/MD/DOCX файл или папка")
    sc.add_argument("--out", help="изходна директория (default: generated/collections/<timestamp>)")
    sc.add_argument("--min-confidence", type=float, default=0.62, help="праг за автоматично приемане (0–1)")
    sc.add_argument("--apply", action="store_true", help="запиши готовите в банката и я презареди")
    sc.add_argument("--ocr", action="store_true", help="OCR-ва PDF-и без текстов слой (Mistral)")
    sc.add_argument("--no-cache", action="store_true", help="не използвай OCR кеша")
    sc.add_argument("--title", help="заглавие на източника (иначе се взема от името на файла)")
    args = ap.parse_args()

    if args.cmd == "scan":
        out_dir = Path(args.out) if args.out else DEFAULT_OUT_ROOT / datetime.now().strftime("%Y%m%d-%H%M%S")
        scan(args.paths, out_dir, use_cache=not args.no_cache, ocr=args.ocr,
             min_confidence=args.min_confidence, apply=args.apply, title=args.title)


if __name__ == "__main__":
    main()
