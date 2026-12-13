#!/usr/bin/env python3
"""
Servidor de etiquetas de Safety Client (la "S" junto al nombre).

Solo guarda en memoria qué UUID de Minecraft usan el cliente y hasta cuándo. No guarda nombres, IPs de servidores de
juego ni nada más; al reiniciar se olvida todo (los clientes vuelven a avisar en menos de un minuto).

Uso:   python3 server.py [--host 0.0.0.0] [--port 8080]
Pon delante un proxy con HTTPS (Caddy, nginx...) y copia esa dirección en ShinyUsers.DEFAULT_URL.

  POST /v1/ping   {"id": "<uuid>"}            -> 204   (el cliente dice "yo uso Safety Client", cada 60 s)
  POST /v1/users  {"ids": ["<uuid>", ...]}    -> {"users": ["<uuid>", ...]}   (de esos, cuáles lo usan)
  GET  /health                                -> "ok"
"""
import argparse
import json
import os
import re
import threading
import time
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TTL_SECONDS = 150            # un UUID cuenta como "en línea" 150 s tras su último ping
MAX_BODY = 16 * 1024
MAX_IDS = 200
RATE_WINDOW = 60             # ventana de límite por IP, en segundos
RATE_MAX = 60                # peticiones por IP en esa ventana

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

lock = threading.Lock()
seen = {}                    # uuid (minúsculas) -> momento en que caduca
hits = defaultdict(deque)    # ip -> momentos de sus últimas peticiones


def purge(now):
    for k in [k for k, exp in seen.items() if exp < now]:
        del seen[k]


class Handler(BaseHTTPRequestHandler):
    server_version = "SafetyTags/1"

    def log_message(self, *args):  # sin logs con datos de nadie
        pass

    def client_ip(self):
        # Detrás de un proxy (Caddy/nginx) la IP real llega en X-Forwarded-For.
        fwd = self.headers.get("X-Forwarded-For")
        return fwd.split(",")[0].strip() if fwd else self.client_address[0]

    def limited(self):
        now = time.time()
        q = hits[self.client_ip()]
        while q and q[0] < now - RATE_WINDOW:
            q.popleft()
        if len(q) >= RATE_MAX:
            return True
        q.append(now)
        return False

    def reply(self, code, body=None):
        data = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        self.send_response(code)
        if data:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def read_json(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if n <= 0 or n > MAX_BODY:
            return None
        try:
            return json.loads(self.rfile.read(n))
        except Exception:
            return None

    def do_GET(self):
        if self.path == "/health":
            self.reply(200, b"ok")
        else:
            self.reply(404)

    def do_POST(self):
        with lock:
            if self.limited():
                return self.reply(429)
        data = self.read_json()
        if not isinstance(data, dict):
            return self.reply(400)
        now = time.time()

        if self.path == "/v1/ping":
            uid = data.get("id")
            if not isinstance(uid, str) or not UUID_RE.match(uid):
                return self.reply(400)
            with lock:
                seen[uid.lower()] = now + TTL_SECONDS
                purge(now)
            return self.reply(204)

        if self.path == "/v1/users":
            ids = data.get("ids")
            if not isinstance(ids, list) or len(ids) > MAX_IDS:
                return self.reply(400)
            with lock:
                purge(now)
                found = [i for i in ids if isinstance(i, str) and UUID_RE.match(i) and i.lower() in seen]
            return self.reply(200, {"users": found})

        self.reply(404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))  # hostings como Render/Railway ponen PORT
    a = ap.parse_args()
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
