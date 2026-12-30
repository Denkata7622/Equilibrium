#!/usr/bin/env python3
"""ai_proxy.py — локален сървър за сайта + прокси към Hack Club AI API.
Решава CORS проблема при file:// като сервира всичко от http://localhost:8000.
Ползва само стандартната библиотека — не иска pip install.

Стартиране:
    python ai_proxy.py
После отвори:
    http://localhost:8000/index.html
"""
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

BASE_DIR = Path(__file__).parent.resolve()
env_file = BASE_DIR / '.env'
if env_file.exists():
    for line in env_file.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            k, v = line.split('=', 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

API_URL = os.environ.get(
    'HACKCLUB_API_URL',
    'https://ai.hackclub.com/proxy/v1/chat/completions',
)
API_KEY = os.environ.get('HACKCLUB_API_KEY', '')
if not API_KEY:
    raise SystemExit("Липсва HACKCLUB_API_KEY в .env файла.")

PORT = int(os.environ.get('FLASK_PORT', '8000'))
ARTICLES_DIR = BASE_DIR / 'generated' / 'articles'


def articles_status() -> dict:
    """Същият лек endpoint, който serve.py дава на ArticleRefresher."""
    result = {}
    if ARTICLES_DIR.exists():
        for d in ARTICLES_DIR.iterdir():
            if not d.is_dir():
                continue
            article_json = d / 'article.json'
            if not article_json.exists():
                continue
            try:
                st = article_json.stat()
                data = json.loads(article_json.read_text(encoding='utf-8'))
                pid = d.name.replace('_', '.', 1)
                result[pid] = {
                    'mtime': st.st_mtime,
                    'versions': len(data.get('versions', []) or []),
                    'deep_versions': len(data.get('deep_versions', []) or []),
                }
            except Exception:
                pass
    return result


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    def log_message(self, fmt, *args):
        # Тихо — не спамим конзолата
        pass

    def copyfile(self, source, outputfile):
        """Override за да хванем ConnectionAbortedError при затворен таб / F5."""
        try:
            super().copyfile(source, outputfile)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            # Browser-ът затвори връзката — нормално, не е грешка
            pass

    def _send_json(self, code: int, payload: dict, cors: bool = True):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        if cors:
            self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        self.end_headers()

    def do_GET(self):
        path_only = self.path.split('?', 1)[0]

        if path_only == '/api/articles/status':
            self._send_json(200, articles_status())
            return

        # Блокирай .bak / .tmp / backups / __pycache__ / .git
        path = path_only.lower()
        if (path.endswith(('.bak', '.tmp', '.pyc')) or
            '/backups/' in path or '/__pycache__/' in path or '/.git/' in path):
            self.send_response(404)
            self.end_headers()
            return
        try:
            super().do_GET()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def do_POST(self):
        if self.path.split('?', 1)[0] != '/api/chat':
            self.send_response(404)
            self.end_headers()
            return

        try:
            length = int(self.headers.get('Content-Length', 0))
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length else b''

        # Model allowlist (за production — ако сайтът е публичен)
        ALLOWED_MODELS = {
            'z-ai/glm-5.3-flash', 'deepseek/deepseek-v3.2',
            'openai/gpt-oss-120b', 'openai/gpt-6.2-sol',
            'openai/gpt-6.2-sol-pro', 'google/gemini-3.8-flash',
        }
        try:
            req_data = json.loads(body)
            req_model = req_data.get('model', '')
            if req_model not in ALLOWED_MODELS:
                self.send_response(403)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({
                    'error': f'Model "{req_model}" not allowed'
                }).encode())
                return
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.send_response(400)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"error":"Invalid JSON"}')
            return

        try:
            req = urllib.request.Request(
                API_URL,
                data=body,
                headers={
                    'Authorization': f'Bearer {API_KEY}',
                    'Content-Type': 'application/json',
                },
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=300) as r:
                resp_body = r.read()
                self.send_response(r.status)
                self.send_header('Content-Type', r.headers.get('Content-Type', 'application/json'))
                self.send_header('Content-Length', str(len(resp_body)))
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                try:
                    self.wfile.write(resp_body)
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                    pass
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read()
            except Exception:
                err_body = b''
            self.send_response(e.code)
            self.send_header('Content-Type', e.headers.get('Content-Type', 'application/json'))
            self.send_header('Content-Length', str(len(err_body)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            try:
                self.wfile.write(err_body)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass
        except (TimeoutError, socket.timeout):
            self._send_json(504, {
                'error': 'AI моделът отне твърде дълго (timeout 300s). Опитай с по-кратък въпрос.'
            })
        except urllib.error.URLError as e:
            reason = getattr(e, 'reason', e)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                self._send_json(504, {
                    'error': 'AI моделът отне твърде дълго (timeout 300s). Опитай с по-кратък въпрос.'
                })
            else:
                self._send_json(502, {'error': f'AI API грешка: {reason}'})
        except Exception as e:
            self._send_json(500, {'error': str(e) or 'Unknown error'})


if __name__ == '__main__':
    print()
    print('═' * 55)
    print(f'  Отвори:  http://localhost:{PORT}/index.html')
    print(f'  Спри:    Ctrl+C')
    print('═' * 55)
    print()
    server = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nСпирам...')
