"""Deterministic, network-local embedding fixture; never loads a model."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def reply(self, body):
        payload = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/health":
            self.reply({"status": "ok"})
        elif self.path == "/info":
            print("INFO_PROBE_RECEIVED", flush=True)
            self.reply({"model_id": "microsoft/harrier-oss-v1-0.6b"})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path == "/malformed":
            self.reply({"data": []})
            return
        if self.path == "/unavailable":
            self.send_error(500)
            return
        if self.path != "/v1/embeddings":
            self.send_error(404)
            return
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.reply({"data": [{"embedding": [0.1, 0.2, 0.3]}]})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
