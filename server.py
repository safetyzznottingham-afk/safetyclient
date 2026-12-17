#!/usr/bin/env python3
"""
Servidor de etiquetas de Safety Client (la "S" junto al nombre).

Solo guarda en memoria qué UUID de Minecraft usan el cliente y hasta cuándo. No guarda nombres, IPs de servidores de
juego ni nada más; al reiniciar se olvida todo (los clientes vuelven a avisar en menos de un minuto).

Uso:   python3 server.py [--host 0.0.0.0] [--port 8080]
Pon delante un proxy con HTTPS (Caddy, nginx...) y copia esa dirección en ShinyUsers.DEFAULT_URL.

  POST /v1/ping   {"id": "<uuid>", "cos": ["cat_ears", ...]}  -> 204   (el cliente dice "yo uso Safety Client" cada 60 s;
                                                                       "cos" = cosméticos equipados, opcional)
  POST /v1/users  {"ids": ["<uuid>", ...]}    -> {"users": ["<uuid>", ...], "cosmetics": {"<uuid>": ["id", ...]}}
                                                 (de esos, cuáles lo usan y qué cosméticos llevan puestos)
  GET  /health                                -> "ok"
  GET  /v1/version                            -> {"v": 3, "cosmetics": true}   (el cliente avisa si falta: servidor antiguo)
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
MAX_COSMETICS = 16           # cosméticos por jugador (hay 11 categorías; sobra margen)
RATE_WINDOW = 60             # ventana de límite por IP, en segundos
RATE_MAX = 60                # peticiones por IP en esa ventana

COSMETIC_RE = re.compile(r"^[a-z0-9_]{1,40}$")   # ids como "cat_ears" (el servidor no necesita conocer el catálogo)
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

lock = threading.Lock()
seen = {}                    # uuid (minúsculas) -> momento en que caduca
loadouts = {}                # uuid (minúsculas) -> lista de ids de cosméticos (caduca junto con "seen")
hits = defaultdict(deque)    # ip -> momentos de sus últimas peticiones


def purge(now):
    for k in [k for k, exp in seen.items() if exp < now]:
        del seen[k]
        loadouts.pop(k, None)


def clean_cosmetics(raw):
    """Lista de ids válidos y sin repetir (los inválidos se ignoran en vez de rechazar el ping entero)."""
    out = []
    if isinstance(raw, list):
        for c in raw[:MAX_COSMETICS]:
            if isinstance(c, str) and COSMETIC_RE.match(c) and c not in out:
                out.append(c)
    return out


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

    def read_body(self):
        """Cuerpo de la petición. Acepta Content-Length y también Transfer-Encoding: chunked (algunos proxies lo usan)."""
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            body = b""
            while True:
                line = self.rfile.readline(64)
                try:
                    size = int(line.split(b";")[0].strip() or b"0", 16)
                except ValueError:
                    return None
                if size == 0:
                    while True:                      # cabeceras finales hasta la línea vacía
                        t = self.rfile.readline(1024)
                        if t in (b"\r\n", b"\n", b""):
                            break
                    return body
                if len(body) + size > MAX_BODY:
                    return None
                body += self.rfile.read(size)
                self.rfile.readline(4)               # CRLF tras cada trozo
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if n <= 0 or n > MAX_BODY:
            return None
        return self.rfile.read(n)

    def read_json(self):
        raw = self.read_body()
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None

    def do_GET(self):
        if self.path == "/health":
            self.reply(200, b"ok")
        elif self.path == "/v1/version":
            # El cliente lo consulta al conectar: si responde 404 sabe que este servidor es antiguo (sin cosméticos).
            self.reply(200, {"v": 3, "cosmetics": True})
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
                key = uid.lower()
                seen[key] = now + TTL_SECONDS
                if "cos" in data:          # sin el campo se deja lo que había; con lista vacía se borra
                    cos = clean_cosmetics(data.get("cos"))
                    if cos:
                        loadouts[key] = cos
                    else:
                        loadouts.pop(key, None)
                purge(now)
            return self.reply(204)

        if self.path == "/v1/users":
            ids = data.get("ids")
            if not isinstance(ids, list) or len(ids) > MAX_IDS:
                return self.reply(400)
            with lock:
                purge(now)
                found = [i for i in ids if isinstance(i, str) and UUID_RE.match(i) and i.lower() in seen]
                cosmetics = {i: loadouts[i.lower()] for i in found if i.lower() in loadouts}
            # "cosmetics" siempre va (aunque esté vacío): el cliente lo usa para saber que este servidor es la versión nueva.
            return self.reply(200, {"v": 2, "users": found, "cosmetics": cosmetics})

        self.reply(404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))  # hostings como Render/Railway ponen PORT
    a = ap.parse_args()
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
