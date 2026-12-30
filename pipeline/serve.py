#!/usr/bin/env python3
"""serve.py — Flask сървър за pipeline site + dashboard + orchestrator."""
import sys
import json
import time
import signal
import subprocess
import threading
import os
import re
import copy
from pathlib import Path
from datetime import datetime, date
from flask import Flask, render_template, send_from_directory, abort, jsonify, request
import requests

# ─── Load .env from repo root (parent of pipeline/) ───
try:
    from dotenv import load_dotenv
    _env_path = Path(__file__).resolve().parent.parent / ".env"
    if _env_path.exists():
        load_dotenv(_env_path)
        print(f"[serve.py] loaded .env from {_env_path}")
    else:
        print(f"[serve.py] .env not found at {_env_path} — using system env only")
except ImportError:
    print("[serve.py] python-dotenv not installed. Run: python -m pip install python-dotenv")

API_URL = os.environ.get(
    "HACKCLUB_API_URL",
    "https://ai.hackclub.com/proxy/v1/chat/completions",
)
API_KEY = os.environ.get("HACKCLUB_API_KEY", "")
if not API_KEY:
    raise SystemExit(
        "\n[serve.py] HACKCLUB_API_KEY липсва.\n"
        "Попълни го в .env (в repo root) или:\n"
        "  $env:HACKCLUB_API_KEY='sk-hc-v1-...'; python serve.py\n"
    )
BASE = Path(__file__).parent.resolve()
SITE_DIR = BASE.parent
ARTICLES = SITE_DIR / "generated" / "articles"
STATE = BASE / "state.json"
QUEUE = BASE / "queue.jsonl"
PROGRESS = BASE / "progress.json"
COSTS = BASE / "costs.jsonl"
COSTS_LEDGER   = SITE_DIR / "generated" / "costs" / "ledger.jsonl"
COSTS_COMBINED = SITE_DIR / "generated" / "costs" / "combined.json"
COSTS_HISTORICAL = BASE / "provider_costs.json"
LOGS_DIR = BASE / "logs"
CONTENT_PINS = BASE / "content_pins.json"

try:
    from prompts import ARTICLE_PROMPT_VERSION
except Exception as _prompt_err:
    ARTICLE_PROMPT_VERSION = ""
    print(f"[serve.py] ⚠ ARTICLE_PROMPT_VERSION unavailable: {_prompt_err}")

app = Flask(__name__, template_folder="templates", static_folder="static")

# ─── Orchestrator state ───
_pipeline_proc = None
_pipeline_lock = threading.Lock()
_started_at = None

# ─── Tool runner state ───
_tool_proc = None
_tool_lock = threading.Lock()
_tool_name = None
_tool_started = None

# ─── Content generation/regeneration job ───
_content_job = None
_content_proc = None
_content_job_lock = threading.Lock()


def load_json(path, default=None):
    if not path.exists():
        return default or {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default or {}


def list_versions(article_dir):
    versions = []
    for f in sorted(article_dir.glob("deep-v*.md")):
        try:
            v = int(f.stem.replace("deep-v", ""))
            versions.append(v)
        except ValueError:
            pass
    latest = max(versions) if versions else None
    return versions, latest


# ═══════════════════════════════════════════════════════════════
# SITE + ARTICLES
# ═══════════════════════════════════════════════════════════════
@app.route("/")
def home():
    return send_from_directory(str(SITE_DIR), "index.html")


@app.route("/article/<point_id>")
def article_page(point_id):
    safe = point_id.replace(".", "_")
    d = ARTICLES / safe
    if not d.exists():
        abort(404)
    versions, latest = list_versions(d)
    meta = load_json(d / "metadata.json")
    return render_template(
        "article.html.j2",
        point_id=point_id,
        versions=versions,
        latest=latest,
        meta=meta,
    )


# ═══════════════════════════════════════════════════════════════
# API: STATE / QUEUE
# ═══════════════════════════════════════════════════════════════
@app.route("/api/state")
def api_state():
    state = load_json(STATE)
    progress = load_json(PROGRESS)
    procs = state.get("processed", {})
    done = sum(1 for v in procs.values() if v.get("status") == "done")
    err = sum(1 for v in procs.values() if v.get("status") == "error")
    scores = [v.get("score") for v in procs.values() if v.get("score")]
    return jsonify({
        "budget": state.get("budget", {}),
        "total_cost_usd": state.get("total_cost_usd", 0),
        "by_model": state.get("by_model", {}),
        "stats": {
            "done": done,
            "error": err,
            "scores": {
                "avg": round(sum(scores) / len(scores), 1) if scores else 0,
                "max": max(scores) if scores else 0,
                "min": min(scores) if scores else 0,
                "distribution": {str(s): scores.count(s) for s in set(scores)},
            },
        },
        "progress": progress,
    })


@app.route("/api/queue")
def api_queue():
    pending = []
    if QUEUE.exists():
        for line in QUEUE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                pending.append(json.loads(line))
            except Exception:
                pass
    state = load_json(STATE)
    done_ids = {k for k, v in state.get("processed", {}).items()
                if v.get("status") == "done"}
    return jsonify({
        "total": len(pending),
        "done": len(done_ids),
        "pending": [p for p in pending if p.get("id") not in done_ids],
    })


# ═══════════════════════════════════════════════════════════════
# API: ARTICLE
# ═══════════════════════════════════════════════════════════════
@app.route("/api/article/<point_id>")
def api_article(point_id):
    safe = point_id.replace(".", "_")
    d = ARTICLES / safe
    if not d.exists():
        abort(404)
    versions, latest = list_versions(d)
    return jsonify({
        "id": point_id,
        "versions": versions,
        "latest": latest,
        "metadata": load_json(d / "metadata.json"),
    })


@app.route("/api/article/<point_id>/v/<int:version>")
def api_article_version(point_id, version):
    safe = point_id.replace(".", "_")
    path = ARTICLES / safe / f"deep-v{version}.md"
    if not path.exists():
        abort(404)
    content = path.read_text(encoding="utf-8")
    if "\n---\n" in content:
        content = content.split("\n---\n", 1)[1]
    return jsonify({"content": content, "version": version})


@app.route("/api/articles/status")
def api_articles_status():
    """Lightweight status за ArticleRefresher polling.

    Връща {point_id: {mtime, versions, deep_versions}} за всяка папка,
    която има article.json. Липсващите точки просто не се появяват —
    ArticleRefresher ги третира като 'няма статия'.
    """
    result = {}
    if ARTICLES.exists():
        for d in ARTICLES.iterdir():
            if not d.is_dir():
                continue
            article_json = d / "article.json"
            if not article_json.exists():
                continue
            try:
                st = article_json.stat()
                data = json.loads(article_json.read_text(encoding="utf-8"))
                # d.name е "1_4" → "1.4"; "R_1" → "R.1"
                pid = d.name.replace("_", ".", 1)
                result[pid] = {
                    "mtime": st.st_mtime,
                    "versions": len(data.get("versions", []) or []),
                    "deep_versions": len(data.get("deep_versions", []) or []),
                }
            except Exception:
                pass
    return jsonify(result)

# ═══════════════════════════════════════════════════════════════
# API: AI CHAT PROXY — препраща към Hack Club AI
# (еквивалент на ai_proxy.py, но в същия сървър като dashboard-а)
# ═══════════════════════════════════════════════════════════════
@app.route("/api/chat", methods=["POST", "OPTIONS"])
def api_chat():
    # CORS preflight (за случай, когато frontend-ът е на друг порт)
    if request.method == "OPTIONS":
        return "", 204, {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization",
        }

    ALLOWED_MODELS = {
        'z-ai/glm-5.3-flash',
        'deepseek/deepseek-v3.2',
        'openai/gpt-oss-120b',
        'openai/gpt-6.1-sol',
        'openai/gpt-6.1-sol-pro',
        'openai/gpt-6.2-sol',
        'openai/gpt-6.2-sol-pro',
        'google/gemini-3.8-flash',
    }

    data = request.get_json(silent=True) or {}
    req_model = data.get('model', '')
    if req_model not in ALLOWED_MODELS:
        return jsonify({"error": f'Model "{req_model}" not allowed'}), 403

    try:
        r = requests.post(
            API_URL,
            headers={
                'Authorization': f'Bearer {API_KEY}',
                'Content-Type': 'application/json',
            },
            json=data,
            timeout=300,
        )
        return r.content, r.status_code, {"Content-Type": "application/json"}
    except requests.Timeout:
        return jsonify({
            "error": "AI моделът отне твърде дълго (timeout 300s). Опитай с по-кратък въпрос."
        }), 504
    except requests.RequestException as e:
        return jsonify({"error": f"AI API грешка: {e}"}), 502
    except Exception as e:
        return jsonify({"error": str(e) or "Unknown error"}), 500

# ═══════════════════════════════════════════════════════════════
# API: AI MEMORY — structured facts about the user
# ═══════════════════════════════════════════════════════════════
import re as _re
MEMORY_FILE = BASE / "memory.json"

@app.route("/api/explain-simple", methods=["POST"])
def api_explain_simple():
    """Пренаписва статия на прост език, с примери."""
    data = request.get_json(silent=True) or {}
    article = data.get("article", "")
    point_id = data.get("point_id", "?")

    if not article or len(article) < 100:
        return jsonify({"error": "article text too short"}), 400

    prompt = f"""Ти си учител по математика за 8-ми клас. Обясни следния текст 
на прост български, сякаш говориш на ученик, който не е разбрал урока.

Правила:
- Кратки изречения (до 12 думи).
- Замени всяка формула с думи: "a²+2ab+b²" → "първият квадрат, плюс два 
  пъти произведението, плюс вторият квадрат".
- Давай по един конкретен числов пример след всяка идея.
- Не използвай "тъждество", "равносилно", "дискриминанта" без обяснение в скоби.
- Структура: 1) Какво е идеята с едно изречение. 2) Защо работи, с пример. 
  3) Как се използва, с пример. 4) Какво да внимаваш.

Текст:
{article[:8000]}
"""

    try:
        r = requests.post(
            API_URL,
            headers={"Authorization": f"Bearer {API_KEY}",
                     "Content-Type": "application/json"},
            json={"model": "openai/gpt-6.1-sol",
                  "messages": [{"role": "user", "content": prompt}],
                  "temperature": 0.4, "max_tokens": 2000},
            timeout=120,
        )
        r.raise_for_status()
        text = r.json()["choices"][0]["message"]["content"].strip()
        return jsonify({"ok": True, "simple": text, "point_id": point_id})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/memory", methods=["GET", "POST"])
def api_memory():
    if request.method == "GET":
        return jsonify(load_json(MEMORY_FILE, {"facts": []}))

    data = request.get_json(silent=True) or {}
    updates = data.get("updates", [])
    removals = data.get("removals", [])

    mem = load_json(MEMORY_FILE, {"facts": []})
    facts = {f["key"]: f for f in mem.get("facts", [])}

    for u in updates:
        k, v = u.get("key"), u.get("value")
        if k and v:
            facts[k] = {"key": k, "value": v, "updated": time.time()}

    for k in removals:
        facts.pop(k, None)

    out = {"facts": list(facts.values())}
    MEMORY_FILE.write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return jsonify({"ok": True, "count": len(facts)})


@app.route("/api/memory/extract", methods=["POST"])
def api_memory_extract():
    """Извлича факти от разговор чрез AI. Temp=0 за стабилност."""
    data = request.get_json(silent=True) or {}
    conversation = data.get("conversation", "")
    current = load_json(MEMORY_FILE, {"facts": []})

    prompt = (
        "Extract durable facts about the user. "
        "Existing memory JSON: " + json.dumps(current.get("facts", []), ensure_ascii=False) +
        "\nConversation:\n" + conversation +
        "\n\nReturn ONLY valid JSON: "
        '{"updates":[{"key":"...","value":"..."}],"removals":["..."]}'
        "\nAllowed keys: user_level, current_topic, preferred_language, "
        "learning_style, recent_mistakes, goals."
        "\nUpdate only if new value is more specific or contradicts. "
        'If nothing new: {"updates":[],"removals":[]}.'
    )

    try:
        r = requests.post(
            API_URL,
            headers={"Authorization": f"Bearer {API_KEY}",
                     "Content-Type": "application/json"},
            json={"model": "openai/gpt-6.1-sol",
                  "messages": [{"role": "user", "content": prompt}],
                  "temperature": 0, "max_tokens": 500},
            timeout=60,
        )
        r.raise_for_status()
        text = r.json()["choices"][0]["message"]["content"].strip()
        text = _re.sub(r"^```[a-zA-Z]*\s*\n?", "", text)
        text = _re.sub(r"\n?```\s*$", "", text).strip()
        parsed = json.loads(text)
        return jsonify({"ok": True, "extracted": parsed})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════
# API: ORCHESTRATOR
# ═══════════════════════════════════════════════════════════════
@app.route("/api/orchestrator/status")
def orch_status():
    global _pipeline_proc, _started_at
    with _pipeline_lock:
        if _pipeline_proc is None:
            return jsonify({"running": False, "pid": None, "uptime_sec": 0})
        code = _pipeline_proc.poll()
        if code is None:
            uptime = int(time.time() - _started_at) if _started_at else 0
            return jsonify({
                "running": True,
                "pid": _pipeline_proc.pid,
                "uptime_sec": uptime,
            })
        _pipeline_proc = None
        _started_at = None
        return jsonify({"running": False, "pid": None, "exit_code": code})


@app.route("/api/orchestrator/start", methods=["POST"])
def orch_start():
    global _pipeline_proc, _started_at
    with _pipeline_lock:
        if _pipeline_proc and _pipeline_proc.poll() is None:
            return jsonify({"error": "already running"}), 400
        try:
            flags = 0
            if sys.platform == "win32":
                flags = subprocess.CREATE_NEW_PROCESS_GROUP
            _pipeline_proc = subprocess.Popen(
                [sys.executable, "pipeline.py"],
                cwd=str(BASE),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            _started_at = time.time()
            return jsonify({"status": "started", "pid": _pipeline_proc.pid})
        except Exception as e:
            return jsonify({"error": str(e)}), 500


@app.route("/api/orchestrator/stop", methods=["POST"])
def orch_stop():
    global _pipeline_proc, _started_at
    with _pipeline_lock:
        if not _pipeline_proc or _pipeline_proc.poll() is not None:
            return jsonify({"error": "not running"}), 400
        try:
            if sys.platform == "win32":
                _pipeline_proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                _pipeline_proc.terminate()
            try:
                _pipeline_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _pipeline_proc.kill()
            _pipeline_proc = None
            _started_at = None
            return jsonify({"status": "stopped"})
        except Exception as e:
            return jsonify({"error": str(e)}), 500


@app.route("/api/orchestrator/once", methods=["POST"])
def orch_once():
    """Изпълнява pipeline.py --once [--point X.Y] синхронно."""
    data = request.get_json(silent=True) or {}
    point_id = data.get("point_id")
    args = [sys.executable, "pipeline.py", "--once"]
    if point_id:
        args.extend(["--point", point_id])
    try:
        result = subprocess.run(
            args,
            cwd=str(BASE),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1800,
        )
        return jsonify({
            "status": "completed" if result.returncode == 0 else "failed",
            "returncode": result.returncode,
            "stdout": result.stdout[-3000:],
            "stderr": result.stderr[-2000:],
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "timeout after 30 min"}), 504
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/orchestrator/reset/<point_id>", methods=["POST"])
def orch_reset(point_id):
    """Изтрива дадена точка от state.json (за retry)."""
    state = load_json(STATE)
    if point_id in state.get("processed", {}):
        del state["processed"][point_id]
        STATE.write_text(
            json.dumps(state, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        return jsonify({"status": "reset", "id": point_id})
    return jsonify({"status": "not_found", "id": point_id}), 404


# ═══════════════════════════════════════════════════════════════
# API: CONTENT — manifest + safe generate/regenerate jobs
# ═══════════════════════════════════════════════════════════════
def _point_sort_key(point_id: str):
    try:
        if point_id.startswith("R."):
            return (0, int(point_id[2:]))
        major, minor = point_id.split(".", 1)
        return (int(major), int(minor))
    except Exception:
        return (999, point_id)


def _queue_rows() -> list:
    rows = []
    if QUEUE.exists():
        for line in QUEUE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                obj = json.loads(line)
                if obj.get("id"):
                    rows.append(obj)
            except Exception:
                pass
    return rows


def _article_folder(point_id: str) -> Path:
    return ARTICLES / point_id.replace(".", "_")


CURRENT_ARTICLE_SECTIONS = tuple(range(1, 10))


def _article_structure(folder: Path) -> dict:
    """Check an article against the current 9-section prompt structure.

    Metadata-only checks (model / prompt hash / verifier) produced huge
    false-positive counts: most articles were generated before prompt_version
    was persisted, and a newer model is not by itself a staleness error.
    The article body is the reliable signal for whether it is still current.
    """
    deep = folder / "deep.md"
    if not deep.exists():
        return {
            "ok": False,
            "reasons": ["structure_missing"],
            "missing_sections": list(CURRENT_ARTICLE_SECTIONS),
            "words": 0,
            "old_structure": False,
        }
    try:
        text = deep.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return {
            "ok": False,
            "reasons": ["structure_missing"],
            "missing_sections": list(CURRENT_ARTICLE_SECTIONS),
            "words": 0,
            "old_structure": False,
        }
    nums = {int(n) for n in re.findall(r"^##\s+(\d+)\.", text, re.MULTILINE)}
    missing = [n for n in CURRENT_ARTICLE_SECTIONS if n not in nums]
    has_why = "## 1. Защо е важно" in text
    old_structure = ("## Исторически контекст" in text) or (not has_why and not nums)
    if old_structure:
        reasons = ["old_structure"]
    elif missing:
        reasons = ["missing_sections"]
    else:
        reasons = []
    return {
        "ok": has_why and not old_structure and not missing,
        "reasons": reasons,
        "missing_sections": missing,
        "words": len(text.split()),
        "old_structure": old_structure,
    }


def _pinned_current_ids() -> set:
    """Reviewed articles that stay Current despite model/prompt metadata drift.

    Stored in pipeline/content_pins.json so the decision survives prompt/model
    bumps and is not overwritten by pipeline runs.
    """
    data = load_json(CONTENT_PINS, {})
    ids = data.get("pinned_current") or []
    if not isinstance(ids, list):
        return set()
    return {str(pid).strip() for pid in ids if str(pid).strip()}


def _authoring_roles(cfg: dict) -> dict:
    """Роли, които dashboard-ът може да подаде като model override."""
    gen_roles = []
    for role in ("generator", "escalation"):
        model = (cfg.get(role) or {}).get("model")
        if model:
            gen_roles.append({"role": role, "model": model, "current": role == "generator"})
    ver_roles = []
    for role in ("verifier", "verifier_backup"):
        model = (cfg.get(role) or {}).get("model")
        if model:
            ver_roles.append({"role": role, "model": model, "current": role == "verifier"})
    return {"generator": gen_roles, "verifier": ver_roles}


def _resolve_role(cfg: dict, role: str, allowed: tuple, default: str) -> tuple:
    role = (role or default).strip()
    if role not in allowed:
        raise ValueError(f"Неподдържана роля „{role}“ (позволени: {', '.join(allowed)})")
    model = (cfg.get(role) or {}).get("model")
    if not model:
        raise ValueError(f"Ролята „{role}“ няма конфигуриран модел в config.json")
    return role, model


def _content_job_snapshot():
    with _content_job_lock:
        if not _content_job:
            return None
        return copy.deepcopy(_content_job)


def _build_content_manifest() -> dict:
    cfg = load_json(BASE / "config.json")
    gen_model = (cfg.get("generator") or {}).get("model") or ""
    ver_model = (cfg.get("verifier") or {}).get("model") or ""
    prompt_version = ARTICLE_PROMPT_VERSION or ""
    state = load_json(STATE)
    processed = state.get("processed", {}) or {}
    pinned_ids = _pinned_current_ids()

    by_id = {}
    for row in _queue_rows():
        by_id[row["id"]] = row
    if ARTICLES.exists():
        for d in ARTICLES.iterdir():
            if not d.is_dir():
                continue
            pid = d.name.replace("_", ".", 1)
            if pid not in by_id:
                meta = load_json(d / "metadata.json")
                by_id[pid] = {"id": pid, "title": meta.get("title") or pid}

    items = []
    for pid, row in by_id.items():
        folder = _article_folder(pid)
        meta = load_json(folder / "metadata.json")
        has_article = (folder / "article.json").exists() or (folder / "deep.md").exists()
        entry = processed.get(pid, {}) or {}
        gen_used = meta.get("generator_model") or entry.get("generator_model")
        ver_used = meta.get("verifier_model") or entry.get("verifier_model")
        prompt_used = meta.get("prompt_version") or entry.get("prompt_version")

        drift = []
        if has_article:
            if gen_model and gen_used != gen_model:
                drift.append("model")
            if prompt_version and prompt_used != prompt_version:
                drift.append("prompt")
            if ver_model and ver_used != ver_model:
                drift.append("verifier")

        structure = _article_structure(folder) if has_article else {
            "ok": False,
            "reasons": ["missing"],
            "missing_sections": list(CURRENT_ARTICLE_SECTIONS),
            "words": 0,
            "old_structure": False,
        }
        reasons = list(structure["reasons"])
        if entry.get("status") == "error":
            reasons.append("error")

        state_status = entry.get("status") or ("done" if has_article else "missing")
        if not has_article:
            status = "missing"
        elif state_status == "error":
            status = "error"
        else:
            status = "done"

        # Outdated means the article body no longer matches the current prompt
        # structure (e.g. old headings or missing sections). Model / prompt /
        # verifier drift is reported separately and does not by itself mark an
        # otherwise current article as outdated. Pins remain an explicit manual
        # override for reviewed articles.
        pinned = has_article and pid in pinned_ids
        if pinned:
            outdated = False
            current = status == "done"
        else:
            outdated = has_article and not structure["ok"]
            current = has_article and structure["ok"] and status != "error"

        items.append({
            "id": pid,
            "title": meta.get("title") or row.get("title") or pid,
            "source": row.get("source") or "",
            "status": status,
            "missing": not has_article,
            "outdated": outdated,
            "current": current,
            "pinned": pinned,
            "structure_ok": structure["ok"],
            "missing_sections": structure["missing_sections"],
            "structure_words": structure["words"],
            "metadata_drift": drift,
            "reasons": reasons,
            "generator_model": gen_used,
            "verifier_model": ver_used,
            "prompt_version": prompt_used,
            "version": meta.get("version"),
            "word_count": meta.get("word_count"),
            "score": entry.get("score"),
            "verdict": entry.get("verdict"),
            "attempts": entry.get("attempts"),
            "generated_at": meta.get("generated_at"),
            "ts": entry.get("ts"),
        })

    items.sort(key=lambda it: _point_sort_key(it["id"]))
    summary = {
        "total": len(items),
        "missing": sum(1 for it in items if it["missing"]),
        "outdated": sum(1 for it in items if it["outdated"]),
        "current": sum(1 for it in items if it["current"]),
        "pinned": sum(1 for it in items if it.get("pinned")),
        "errors": sum(1 for it in items if it["status"] == "error"),
    }
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "current": {
            "generator_model": gen_model,
            "verifier_model": ver_model,
            "prompt_version": prompt_version,
        },
        "roles": _authoring_roles(cfg),
        "summary": summary,
        "items": items,
        "job": _content_job_snapshot(),
        "orchestrator_running": bool(_pipeline_proc and _pipeline_proc.poll() is None),
        "daily_budget_usd": cfg.get("daily_budget_usd"),
        "budget": state.get("budget", {}),
    }


def _content_job_worker(job_id: str, args: list) -> None:
    global _content_job, _content_proc
    proc = None
    summary = None
    budget_stopped = False
    cancelled = False
    rc = None
    error_text = None
    try:
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        flags = 0
        if sys.platform == "win32":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            args,
            cwd=str(BASE),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            creationflags=flags,
        )
        with _content_job_lock:
            _content_proc = proc
            if _content_job and _content_job.get("id") == job_id:
                cancelled = bool(_content_job.get("cancel_requested"))
        if cancelled:
            try:
                proc.terminate()
            except Exception:
                pass

        for raw_line in iter(proc.stdout.readline, ""):
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            with _content_job_lock:
                job = _content_job
                if job and job.get("id") == job_id:
                    job["log"].append(line)
                    if len(job["log"]) > 160:
                        job["log"] = job["log"][-160:]
                    m = re.search(r"▶\s*Регенерирам\s+([^\s…]+)", line)
                    if m:
                        job["current"] = m.group(1)
                        job["current_index"] = min(job["total"], job["current_index"] + 1)
                    m = re.search(r"Готово:\s*(\d+)\s*/\s*(\d+)", line)
                    if m:
                        summary = {"processed": int(m.group(1)), "total": int(m.group(2))}
                        job["summary"] = summary
                    if "Budget exhausted" in line:
                        budget_stopped = True
            if not cancelled and "Budget exhausted" in line:
                budget_stopped = True

        rc = proc.wait()
    except Exception as e:
        error_text = str(e)
        rc = -1
    finally:
        with _content_job_lock:
            job = _content_job
            if job and job.get("id") == job_id:
                cancelled = cancelled or bool(job.get("cancel_requested"))
                if cancelled:
                    status = "cancelled"
                elif rc not in (0, None):
                    status = "failed"
                elif budget_stopped:
                    status = "partial"
                elif summary and summary.get("processed", 0) < summary.get("total", 1):
                    status = "partial"
                else:
                    status = "done"
                job["status"] = status
                job["finished_at"] = time.time()
                job["returncode"] = rc
                job["current"] = None
                if error_text:
                    job["error"] = error_text
                    job["log"].append(f"[dashboard] {error_text}")
                elif rc not in (0, None):
                    job["error"] = f"pipeline.py завърши с код {rc}"
                _content_proc = None
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass


def _start_content_job(ids: list, gen_role, ver_role) -> tuple:
    """Връща (job_snapshot, http_status)."""
    global _content_job
    cfg = load_json(BASE / "config.json")
    try:
        gen_role, gen_model = _resolve_role(cfg, gen_role, ("generator", "escalation"), "generator")
        ver_role, ver_model = _resolve_role(cfg, ver_role, ("verifier", "verifier_backup"), "verifier")
    except ValueError as e:
        return {"error": str(e)}, 400

    with _pipeline_lock:
        if _pipeline_proc and _pipeline_proc.poll() is None:
            return {"error": "Основният pipeline работи. Спри го първо, за да не пишат два процеса едновременно."}, 409

    with _content_job_lock:
        if _content_job and _content_job.get("status") == "running":
            return {"error": "Вече има стартирана задача за генериране."}, 409
        job_id = f"{int(time.time() * 1000)}"
        _content_job = {
            "id": job_id,
            "status": "running",
            "ids": ids,
            "total": len(ids),
            "current": None,
            "current_index": 0,
            "completed": 0,
            "started_at": time.time(),
            "finished_at": None,
            "returncode": None,
            "generator_role": gen_role,
            "generator_model": gen_model,
            "verifier_role": ver_role,
            "verifier_model": ver_model,
            "prompt_version": ARTICLE_PROMPT_VERSION,
            "log": [],
            "summary": None,
            "error": None,
            "cancel_requested": False,
        }

    args = [
        sys.executable, "-u", "pipeline.py",
        "--regen-point", ",".join(ids),
        "--gen-model", gen_model,
        "--verify-model", ver_model,
    ]
    try:
        t = threading.Thread(
            target=_content_job_worker,
            args=(job_id, args),
            daemon=True,
            name="content_job",
        )
        t.start()
    except Exception as e:
        with _content_job_lock:
            if _content_job and _content_job.get("id") == job_id:
                _content_job["status"] = "failed"
                _content_job["error"] = f"Не мога да стартирам задачата: {e}"
                _content_job["finished_at"] = time.time()
        return {"error": str(e)}, 500
    return {"job": _content_job_snapshot()}, 200


@app.route("/api/content/manifest")
def api_content_manifest():
    return jsonify(_build_content_manifest())


@app.route("/api/content/job")
def api_content_job():
    return jsonify({"job": _content_job_snapshot()})


@app.route("/api/content/generate", methods=["POST"])
def api_content_generate():
    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    if isinstance(ids, str):
        ids = [ids]
    if not isinstance(ids, list):
        return jsonify({"error": "ids трябва да е списък"}), 400
    clean = []
    seen = set()
    for pid in ids:
        pid = str(pid).strip()
        if pid and pid not in seen:
            seen.add(pid)
            clean.append(pid)
    if not clean:
        return jsonify({"error": "Няма избрани точки"}), 400
    if len(clean) > 500:
        return jsonify({"error": "Твърде много точки за една задача (макс. 500)"}), 400

    known = {row["id"] for row in _queue_rows()}
    unknown = [pid for pid in clean if pid not in known]
    if unknown:
        return jsonify({
            "error": "Някои точки не са в queue.jsonl и не могат да се генерират.",
            "unknown_ids": unknown[:30],
        }), 400

    payload, code = _start_content_job(
        clean,
        data.get("gen_role"),
        data.get("verify_role"),
    )
    return jsonify(payload), code


@app.route("/api/content/cancel", methods=["POST"])
def api_content_cancel():
    with _content_job_lock:
        if not _content_job or _content_job.get("status") != "running":
            return jsonify({"error": "Няма активна задача."}), 400
        _content_job["cancel_requested"] = True
        proc = _content_proc
    if proc and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    return jsonify({"job": _content_job_snapshot()})


# ═══════════════════════════════════════════════════════════════
# API: LOGS
# ═══════════════════════════════════════════════════════════════
@app.route("/api/logs/tail")
def logs_tail():
    """Tail от chunker/pipeline/orchestrator лог.

    ?source=chunker|pipeline|orchestrator|all  (default: chunker)
    """
    lines = min(int(request.args.get("lines", 500)), 5000)
    source = request.args.get("source", "chunker").lower()
    today = date.today()

    # Разрешени източници → filename pattern
    sources = {
        "chunker":      f"chunker_{today}.log",
        "pipeline":     f"pipeline_{today}.log",
        "orchestrator": f"orchestrator_{today}.log",
        "master":       f"master_{today}.log",
    }

    def _read_one(fname):
        p = LOGS_DIR / fname
        if not p.exists():
            return []
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as fh:
                return fh.readlines()
        except Exception:
            return []

    if source == "all":
        merged = []
        for fname in sources.values():
            for line in _read_one(fname):
                merged.append(line)
        all_lines = merged
        files = [str(LOGS_DIR / f) for f in sources.values() if (LOGS_DIR / f).exists()]
    else:
        fname = sources.get(source, sources["chunker"])
        all_lines = _read_one(fname)
        files = [str(LOGS_DIR / fname)] if (LOGS_DIR / fname).exists() else []

    return jsonify({
        "lines": all_lines[-lines:],
        "total": len(all_lines),
        "source": source,
        "files": files,
    })


@app.route("/api/logs/list")
def logs_list():
    """Списък с налични лог файлове за UI selector."""
    if not LOGS_DIR.exists():
        return jsonify({"files": [], "sources": []})
    files = []
    sources = set()
    for f in sorted(LOGS_DIR.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True):
        # chunker_2026-11-10.log → source=chunker, date=2026-11-10
        name = f.stem
        if "_" in name:
            src, _, dt = name.partition("_")
            sources.add(src)
            files.append({
                "name": f.name,
                "source": src,
                "date": dt,
                "size_kb": round(f.stat().st_size / 1024, 1),
                "mtime": int(f.stat().st_mtime),
            })
        else:
            files.append({
                "name": f.name,
                "source": name,
                "date": "",
                "size_kb": round(f.stat().st_size / 1024, 1),
                "mtime": int(f.stat().st_mtime),
            })
    return jsonify({"files": files, "sources": sorted(sources)})


# ═══════════════════════════════════════════════════════════════
# API: COSTS
# ═══════════════════════════════════════════════════════════════
@app.route("/api/costs/by-model")
def costs_by_model():
    if not COSTS.exists():
        return jsonify({})
    by_model = {}
    try:
        with open(COSTS, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                    m = e.get("model", "unknown")
                    s = by_model.setdefault(m, {"calls": 0, "tokens": 0, "cost": 0.0})
                    s["calls"] += 1
                    s["tokens"] += e.get("tokens", 0)
                    s["cost"] += e.get("cost", 0.0)
                except json.JSONDecodeError:
                    continue
    except Exception:
        pass
    return jsonify(by_model)


@app.route("/api/costs/recent")
def costs_recent():
    n = min(int(request.args.get("n", 50)), 500)
    if not COSTS.exists():
        return jsonify([])
    entries = []
    try:
        with open(COSTS, "r", encoding="utf-8") as f:
            lines = f.readlines()
        for line in lines[-n:]:
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except Exception:
        pass
    return jsonify(entries[::-1])


@app.route("/api/costs/today")
def costs_today():
    if not COSTS.exists():
        return jsonify({"total": 0, "calls": 0, "by_model": {}})
    today = str(date.today())
    total = 0.0
    calls = 0
    by_model = {}
    try:
        with open(COSTS, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                    if e.get("ts", "")[:10] != today:
                        continue
                    total += e.get("cost", 0.0)
                    calls += 1
                    m = e.get("model", "unknown")
                    bm = by_model.setdefault(m, {"cost": 0.0, "calls": 0})
                    bm["cost"] += e.get("cost", 0.0)
                    bm["calls"] += 1
                except json.JSONDecodeError:
                    continue
    except Exception:
        pass
    return jsonify({"total": total, "calls": calls, "by_model": by_model})


# ═══════════════════════════════════════════════════════════════
# DASHBOARD
# ═══════════════════════════════════════════════════════════════
@app.route("/dashboard")
def dashboard():
    return render_template("dashboard.html.j2")


# ═══════════════════════════════════════════════════════════════
# API: TOOLS — call every .py script in the pipeline
# ═══════════════════════════════════════════════════════════════

def _spawn_tool(name: str, cmd: list, timeout: int = 1800):
    """Изпълнява .py скрипт синхронно, връща stdout/stderr.

    ВАЖНО:
      • НЕ ползваме creationflags=CREATE_NEW_PROCESS_GROUP тук —
        комбинацията с capture_output на Windows дава stdout=None.
      • ФОРСИРАМЕ UTF-8 и в дъщерния, и в parent процеса. Без това
        emoji в integrate.py / pipeline.py хвърлят UnicodeEncodeError
        на cp1252, а изходът се губи/mojibake-ва.
    """
    import os
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONLEGACYWINDOWSSTDIO"] = "0"

    try:
        result = subprocess.run(
            [sys.executable] + cmd,
            cwd=str(BASE),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
        )
        stdout = result.stdout if result.stdout is not None else ""
        stderr = result.stderr if result.stderr is not None else ""
        # Status logic:
        #   - returncode == 0            → completed
        #   - returncode != 0 + stdout    → "completed_with_warnings" (data likely valid)
        #   - returncode != 0 + no stdout → failed
        if result.returncode == 0:
            status = "completed"
        elif stdout.strip():
            status = "completed_with_warnings"  # stderr had warnings, stdout has data
        else:
            status = "failed"

        return {
            "status": status,
            "returncode": result.returncode,
            "stdout": stdout[-8000:],
            "stderr": stderr[-4000:],
            "name": name,
            "_diag": {
                "stdout_len": len(stdout),
                "stderr_len": len(stderr),
            },
        }
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "name": name, "error": f"timeout {timeout}s"}
    except Exception as e:
        import traceback
        return {
            "status": "error",
            "name": name,
            "error": str(e),
            "traceback": traceback.format_exc()[-2000:],
        }


@app.route("/api/tools/list")
def tools_list():
    """Списък с всички .py скриптове."""
    scripts = []
    for f in sorted(BASE.glob("*.py")):
        scripts.append({
            "name": f.name,
            "size_kb": round(f.stat().st_size / 1024, 1),
            "modified": datetime.fromtimestamp(f.stat().st_mtime).isoformat(),
        })
    return jsonify(scripts)


# ─── Safe tools (no API cost) ───
@app.route("/api/tools/scan-queue", methods=["POST"])
def tool_scan_queue():
    return jsonify(_spawn_tool("scan-queue",
        ["pipeline.py", "--scan", "--no-verify"], 60))


@app.route("/api/tools/pipeline-stats", methods=["POST"])
def tool_pipeline_stats():
    return jsonify(_spawn_tool("pipeline-stats",
        ["pipeline.py", "--stats"], 30))


@app.route("/api/tools/pipeline-report", methods=["POST"])
def tool_pipeline_report():
    return jsonify(_spawn_tool("pipeline-report",
        ["pipeline.py", "--report"], 60))


@app.route("/api/tools/chunker-audit", methods=["POST"])
def tool_chunker_audit():
    return jsonify(_spawn_tool("chunker-audit",
        ["pdf_chunker.py", "--audit"], 120))


@app.route("/api/tools/chunker-stats", methods=["POST"])
def tool_chunker_stats():
    return jsonify(_spawn_tool("chunker-stats",
        ["pdf_chunker.py", "--stats"], 60))


@app.route("/api/tools/chunker-scan", methods=["POST"])
def tool_chunker_scan():
    data = request.get_json(silent=True) or {}
    args = ["pdf_chunker.py", "--scan"]
    if data.get("limit"):
        args.extend(["--limit", str(int(data["limit"]))])
    return jsonify(_spawn_tool("chunker-scan", args, 120))


@app.route("/api/tools/chunker-merge", methods=["POST"])
def tool_chunker_merge():
    return jsonify(_spawn_tool("chunker-merge",
        ["pdf_chunker.py", "--merge"], 300))


@app.route("/api/tools/chunker-aggregate", methods=["POST"])
def tool_chunker_aggregate():
    return jsonify(_spawn_tool("chunker-aggregate",
        ["pdf_chunker.py", "--aggregate"], 120))


# ─── Costly tools (use API credits) ───
@app.route("/api/tools/chunker-extract", methods=["POST"])
def tool_chunker_extract():
    """ВНИМАНИЕ: таксува API. UI трябва да попита за потвърждение."""
    data = request.get_json(silent=True) or {}
    args = ["pdf_chunker.py", "--extract"]
    if data.get("pdf"):
        args.extend(["--pdf", data["pdf"]])
    if data.get("limit"):
        args.extend(["--limit", str(int(data["limit"]))])
    if data.get("force"):
        args.append("--force-extract")
    return jsonify(_spawn_tool("chunker-extract", args, 1800))


@app.route("/api/tools/chunker-classify", methods=["POST"])
def tool_chunker_classify():
    """ВНИМАНИЕ: таксува API. UI трябва да попита за потвърждение."""
    data = request.get_json(silent=True) or {}
    args = ["pdf_chunker.py", "--classify-paired"]
    if data.get("pdf"):
        args.extend(["--pdf", data["pdf"]])
    if data.get("force"):
        args.append("--force")
    if data.get("limit"):
        args.extend(["--limit", str(int(data["limit"]))])
    return jsonify(_spawn_tool("chunker-classify", args, 1800))


# ─── Full refresh chain ───
@app.route("/api/tools/full-refresh", methods=["POST"])
def tool_full_refresh():
    """Chain: merge → classify → aggregate. БЕЗ extract (скъпо е)."""
    steps = [
        ("chunker-merge",     ["pdf_chunker.py", "--merge"],            300),
        ("chunker-classify",  ["pdf_chunker.py", "--classify-paired"],  1800),
        ("chunker-aggregate", ["pdf_chunker.py", "--aggregate"],        120),
    ]
    results = []
    for name, cmd, t in steps:
        r = _spawn_tool(name, cmd, t)
        results.append(r)
        if r["status"] != "completed":
            break
    ok = all(r["status"] == "completed" for r in results)
    return jsonify({"steps": results, "status": "completed" if ok else "partial"})


# ─── Utility commands on single points ───
@app.route("/api/tools/verify/<point_id>", methods=["POST"])
def tool_verify(point_id):
    """verify_only.py <id> — верификация без регенерация (≈$0.08)"""
    return jsonify(_spawn_tool("verify",
        ["verify_only.py", point_id], 300))


@app.route("/api/tools/recover/<point_id>", methods=["POST"])
def tool_recover(point_id):
    """recover_point.py <id> — възстановява от temp"""
    return jsonify(_spawn_tool("recover",
        ["recover_point.py", point_id], 60))


@app.route("/api/tools/rebuild-index", methods=["POST"])
def tool_rebuild_index():
    """integrate.py — ако съществува"""
    integrate = BASE / "integrate.py"
    if not integrate.exists():
        return jsonify({
            "status": "skipped",
            "reason": "integrate.py not found in pipeline/",
        }), 404
    return jsonify(_spawn_tool("rebuild-index",
        ["integrate.py"], 600))


@app.route("/api/articles")
def api_articles():
    """Пълен списък със статии + метаданни."""
    state = load_json(STATE)
    procs = state.get("processed", {})
    articles = []
    for pid, d in procs.items():
        articles.append({
            "id": pid,
            "status": d.get("status"),
            "score": d.get("score"),
            "verdict": d.get("verdict"),
            "word_count": d.get("word_count"),
            "cost": d.get("cost", 0),
            "tokens": d.get("tokens", 0),
            "ts": d.get("ts"),
            "attempts": d.get("attempts"),
            "generator_model": d.get("generator_model"),
            "verifier_model": d.get("verifier_model"),
            "math_errors": d.get("math_errors", 0),
            "issues": d.get("issues", 0),
        })
    return jsonify(articles)


@app.route("/api/costs/all")
def api_costs_all():
    """Пълен costs.jsonl — за timeline chart."""
    if not COSTS.exists():
        return jsonify([])
    entries = []
    try:
        with open(COSTS, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except Exception:
        pass
    return jsonify(entries)


# ═══════════════════════════════════════════════════════════════
# API: COSTS — combined + ledger + refresh
# ═══════════════════════════════════════════════════════════════
@app.route("/api/costs/combined")
def api_costs_combined():
    """combined.json = provider_costs.json + ledger.jsonl (от cost_aggregate.py)."""
    if not COSTS_COMBINED.exists():
        # Опитай да го генерираме on-the-fly (първи старт)
        try:
            from cost_tracker import init as _ct_init
            _ct_init(COSTS_LEDGER)
            import subprocess as _sp
            _sp.run(
                [sys.executable, "cost_aggregate.py"],
                cwd=str(BASE),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
        except Exception:
            pass

    if not COSTS_COMBINED.exists():
        return jsonify({
            "generated_at": None,
            "sources": {"historical": 0, "live": 0, "combined": 0},
            "totals": {"cost": 0, "calls": 0, "tokens": 0,
                       "reasoning_tokens": 0, "cached_tokens": 0,
                       "cost_prompt": 0, "cost_completion": 0},
            "by_model": {}, "by_day": {}, "by_role": {},
        })
    try:
        return jsonify(json.loads(COSTS_COMBINED.read_text(encoding="utf-8")))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/costs/refresh", methods=["POST"])
def api_costs_refresh():
    """Re-run cost_aggregate.py и върни summary."""
    try:
        result = subprocess.run(
            [sys.executable, "cost_aggregate.py"],
            cwd=str(BASE),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if result.returncode != 0:
            return jsonify({
                "error": "cost_aggregate.py failed",
                "stderr": result.stderr[-1000:],
            }), 500

        if COSTS_COMBINED.exists():
            data = json.loads(COSTS_COMBINED.read_text(encoding="utf-8"))
            return jsonify({
                "ok": True,
                "entries": data.get("sources", {}).get("combined", 0),
                "historical": data.get("sources", {}).get("historical", 0),
                "live": data.get("sources", {}).get("live", 0),
                "total": data.get("totals", {}).get("cost", 0),
                "stdout": result.stdout[-1000:],
            })
        return jsonify({"error": "combined.json not produced"}), 500
    except subprocess.TimeoutExpired:
        return jsonify({"error": "timeout 60s"}), 504
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/costs/ledger/tail")
def api_costs_ledger_tail():
    """Live ledger — последните N записа (за debug)."""
    n = min(int(request.args.get("n", 50)), 500)
    if not COSTS_LEDGER.exists():
        return jsonify({"lines": [], "total": 0})
    try:
        with open(COSTS_LEDGER, "r", encoding="utf-8") as f:
            lines = f.readlines()
        return jsonify({
            "lines": [json.loads(l) for l in lines[-n:] if l.strip()],
            "total": len(lines),
            "path": str(COSTS_LEDGER),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════
# API: DEBUG — диагностика на subprocess
# ═══════════════════════════════════════════════════════════════
@app.route("/api/tools/debug", methods=["GET"])
def tools_debug():
    """Diagnostic — показва как subprocess.run се държи в тази среда."""
    import traceback
    out = {
        "python": sys.executable,
        "version": sys.version,
        "platform": sys.platform,
        "cwd": str(BASE),
    }

    # Test 1: базов subprocess без флагове
    try:
        r = subprocess.run(
            [sys.executable, "-c", "print('hello-from-debug')"],
            cwd=str(BASE), capture_output=True, text=True, timeout=10,
        )
        out["test_basic"] = {
            "returncode": r.returncode,
            "stdout": r.stdout,
            "stderr": r.stderr,
            "stdout_type": type(r.stdout).__name__,
            "stderr_type": type(r.stderr).__name__,
            "has_stdout": r.stdout is not None,
            "has_stderr": r.stderr is not None,
        }
    except Exception as e:
        out["test_basic_error"] = str(e)
        out["test_basic_traceback"] = traceback.format_exc()

    # Test 2: със CREATE_NEW_PROCESS_GROUP
    if sys.platform == "win32":
        try:
            r = subprocess.run(
                [sys.executable, "-c", "print('hello-with-flag')"],
                cwd=str(BASE), capture_output=True, text=True, timeout=10,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
            out["test_with_flag"] = {
                "returncode": r.returncode,
                "stdout": r.stdout,
                "stderr": r.stderr,
                "stdout_type": type(r.stdout).__name__,
                "stderr_type": type(r.stderr).__name__,
                "has_stdout": r.stdout is not None,
                "has_stderr": r.stderr is not None,
            }
        except Exception as e:
            out["test_with_flag_error"] = str(e)
            out["test_with_flag_traceback"] = traceback.format_exc()

    # Test 3: реален pipeline.py --stats
    try:
        r = subprocess.run(
            [sys.executable, "pipeline.py", "--stats"],
            cwd=str(BASE), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
        )
        out["test_pipeline_stats"] = {
            "returncode": r.returncode,
            "stdout_len": len(r.stdout) if r.stdout is not None else -1,
            "stderr_len": len(r.stderr) if r.stderr is not None else -1,
            "stdout_preview": (r.stdout or "")[-500:],
            "stderr_preview": (r.stderr or "")[-500:],
            "has_stdout": r.stdout is not None,
            "has_stderr": r.stderr is not None,
        }
    except Exception as e:
        out["test_pipeline_stats_error"] = str(e)
        out["test_pipeline_stats_traceback"] = traceback.format_exc()

    return jsonify(out)


# ═══════════════════════════════════════════════════════════════
# STATIC FILE FALLBACK — сервира всичко от SITE_DIR
# (data/*.js, style.css, ai_assistant.js и т.н.)
# ═══════════════════════════════════════════════════════════════
@app.route("/<path:filename>")
def serve_site_file(filename):
    # Не пипаме API/dashboard/article routes
    if (filename.startswith("api/") or
        filename == "dashboard" or
        filename.startswith("dashboard/") or
        filename == "article" or
        filename.startswith("article/")):
        abort(404)

    file_path = SITE_DIR / filename
    if not file_path.exists() or not file_path.is_file():
        abort(404)

    # Security: prevent path traversal
    try:
        file_path.resolve().relative_to(SITE_DIR.resolve())
    except ValueError:
        abort(403)

    return send_from_directory(str(SITE_DIR), filename)


# ═══════════════════════════════════════════════════════════════
# BACKGROUND SCHEDULER — cost_aggregate на всеки 5 мин
# ═══════════════════════════════════════════════════════════════
def _cost_scheduler_loop(interval_sec: int = 300):
    """Rebuild-ва combined.json на всеки 5 мин (в daemon thread)."""
    time.sleep(10)  # изчакай Flask да стартира
    while True:
        try:
            result = subprocess.run(
                [sys.executable, "cost_aggregate.py"],
                cwd=str(BASE),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            if result.returncode == 0:
                print(f"[cost_scheduler] ✓ combined.json rebuilt "
                      f"({datetime.now().strftime('%H:%M:%S')})")
            else:
                print(f"[cost_scheduler] ✗ failed: {result.stderr[-300:]}")
        except Exception as e:
            print(f"[cost_scheduler] ✗ {e}")
        time.sleep(interval_sec)


if __name__ == "__main__":
    print("═" * 60)
    print("  AI Pipeline Control Center")
    print("  http://localhost:8000              — основен сайт")
    print("  http://localhost:8000/dashboard    — контролен панел")
    print("  http://localhost:8000/api/costs/combined    — combined costs")
    print("  http://localhost:8000/api/costs/refresh     — refresh costs")
    print("═" * 60)

    # Background cost aggregator (daemon — умира с процеса)
    _sched_thread = threading.Thread(
        target=_cost_scheduler_loop,
        args=(300,),
        daemon=True,
        name="cost_scheduler",
    )
    _sched_thread.start()

    app.run(host="127.0.0.1", port=8000, debug=False, threaded=True)