"""Development only: run the desktop interface in an ordinary browser.

    python desktop/scripts/dev-bridge.py          # then: npm run dev
    open http://localhost:1420

The desktop interface talks to `folio --serve` through Tauri. Outside
Tauri, its service client (src/gui/service.ts) falls back to this bridge
instead: it starts `folio.py --serve` from the source checkout and relays
the protocol over HTTP on 127.0.0.1:1430 -- requests by POST /send, and
everything the service writes as Server-Sent Events on GET /events. That
puts the whole interface in a browser's developer tools, where an error or
a layout problem can be seen, which a release build's webview hides.

Never part of the app. It listens on the loopback interface only, and it
runs whatever vault FOLIO_VAULT (or Folio's config) names, so point
FOLIO_VAULT at a scratch vault while experimenting.
"""

import json
import os
import queue
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("FOLIO_DEV_PORT", "1430"))
ROOT = Path(__file__).resolve().parents[2]

service = subprocess.Popen(
    [sys.executable, str(ROOT / "folio.py"), "--serve"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr,
    env=dict(os.environ, FOLIO_HOST="desktop"), cwd=str(ROOT))
clients: list = []
clients_lock = threading.Lock()
backlog: list = []          # the "ready" message, for clients that connect late
stdin_lock = threading.Lock()


def pump():
    for raw in service.stdout:
        line = raw.decode("utf-8").rstrip("\n")
        try:
            if json.loads(line).get("method") == "ready":
                backlog.append(line)
        except ValueError:
            pass
        with clients_lock:
            for q in clients:
                q.put(line)
    with clients_lock:
        for q in clients:
            q.put(None)


class Handler(BaseHTTPRequestHandler):
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_POST(self):
        if self.path != "/send":
            self.send_error(404)
            return
        line = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8")
        with stdin_lock:
            service.stdin.write((line.strip() + "\n").encode("utf-8"))
            service.stdin.flush()
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path != "/events":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self._cors()
        self.end_headers()
        q: queue.Queue = queue.Queue()
        for line in backlog:
            q.put(line)
        with clients_lock:
            clients.append(q)
        try:
            while True:
                line = q.get()
                if line is None:
                    break
                self.wfile.write(f"data: {line}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with clients_lock:
                if q in clients:
                    clients.remove(q)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    threading.Thread(target=pump, daemon=True).start()
    print(f"dev-bridge: folio --serve on http://127.0.0.1:{PORT}", file=sys.stderr)
    try:
        ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
    finally:
        service.terminate()
