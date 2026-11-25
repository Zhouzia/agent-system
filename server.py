from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import orchestration
from ai_discovery import scan
from scheduler import Scheduler, Store


WEB = Path(__file__).resolve().parent / 'web'
STATIC = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/index.html': ('index.html', 'text/html; charset=utf-8'),
    '/style.css': ('style.css', 'text/css; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
}
MAX_BODY = 16 * 1024 * 1024
ID = r'[0-9a-f]{32}'


@contextmanager
def service_lock(path):
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + '.lock')
    with lock_path.open('a+b') as lock:
        lock.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f'该数据库已有服务在运行：{path}') from exc
        yield path


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, format, *args):
        pass

    def respond(self, status, data, content_type):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def respond_json(self, status, data):
        self.respond(status, json.dumps(data, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')

    def payload(self):
        if self.headers.get('Transfer-Encoding'):
            raise ValueError('请求必须提供 Content-Length')
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 <= length <= MAX_BODY:
            raise ValueError('请求体过大')
        if not length:
            return {}
        if self.headers.get_content_type() != 'application/json':
            raise ValueError('请求体必须是 JSON')
        data = json.loads(self.rfile.read(length).decode('utf-8'))
        if not isinstance(data, dict):
            raise ValueError('请求体必须为对象')
        return data

    def permitted(self):
        port = self.server.server_port
        host = self.headers.get('Host', '').lower()
        hosts = {f'127.0.0.1:{port}', f'localhost:{port}'}
        if port == 80:
            hosts.update({'127.0.0.1', 'localhost'})
        origin = self.headers.get('Origin')
        return host in hosts and (origin is None or origin.lower() == f'http://{host}')

    def handle_request(self, write):
        if not self.permitted():
            self.respond_json(403, {'error': '仅允许从本机同源访问'})
            return
        store = self.server.scheduler.store
        try:
            path = urlsplit(self.path).path
            if not write:
                if path in STATIC:
                    filename, content_type = STATIC[path]
                    self.respond(200, (WEB / filename).read_bytes(), content_type)
                    return
                if path == '/api/state':
                    self.respond_json(200, store.state())
                    return
                if match := re.fullmatch(f'/api/orchestrations/({ID})', path):
                    self.respond_json(200, orchestration.detail(store, match[1]))
                    return
                if match := re.fullmatch(f'/api/groups/({ID})', path):
                    self.respond_json(200, store.group(match[1]))
                    return
                if path == '/health':
                    self.respond_json(200, {'ok': True})
                    return
            else:
                data = self.payload()
                if path == '/api/orchestrations':
                    self.respond_json(201, orchestration.create(store, data))
                    return
                if path == '/api/discovery/scan':
                    self.respond_json(200, scan(store))
                    return
                if path == '/api/agents/test-deepseek':
                    self.respond_json(200, self.server.scheduler.test_deepseek(data))
                    return
                if path == '/api/agents':
                    self.respond_json(200, store.save_agent(data))
                    return
                if path == '/api/groups':
                    self.respond_json(201, store.submit(data))
                    return
                if match := re.fullmatch(f'/api/agents/({ID})/refresh', path):
                    self.respond_json(200, self.server.scheduler.refresh(match[1], check_model=True))
                    return
                if match := re.fullmatch(f'/api/jobs/({ID})/(finish|retry|cancel)', path):
                    self.respond_json(200, store.job_action(match[1], match[2], data))
                    return
            self.respond_json(404, {'error': '找不到该页面或接口'})
        except KeyError as exc:
            self.respond_json(404, {'error': str(exc.args[0])})
        except (ValueError, UnicodeError) as exc:
            self.respond_json(400, {'error': str(exc)})
        except TimeoutError:
            self.respond_json(408, {'error': '请求超时'})
        except Exception as exc:
            print(f'服务请求错误：{type(exc).__name__}', flush=True)
            self.respond_json(500, {'error': '本地服务处理请求时发生错误'})

    def do_GET(self):
        self.handle_request(write=False)

    def do_POST(self):
        self.handle_request(write=True)


def serve(port, db):
    with service_lock(db) as path, ThreadingHTTPServer(('127.0.0.1', port), Handler) as server:
        scheduler = Scheduler(Store(path))
        server.scheduler = scheduler
        scheduler.start()
        print(f'Agent 调度中心已启动：http://127.0.0.1:{server.server_port}/', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            scheduler.stopped.set()
