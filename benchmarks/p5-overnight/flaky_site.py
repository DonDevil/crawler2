"""Local flaky site for the strict-navigation retry scenario (loopback only).
127.0.0.1 serves /seed (503 on first GET, then a page with one candidate download link and one nofollow review lead);
127.0.0.2 serves /download/film (503 on first GET, then 200); 127.0.0.3 /download/other (200). Prints hit log at exit."""
import json, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(sys.argv[1]); HITS = []; COUNT = {}

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        host = self.server.server_address[0]; key = (host, self.path); COUNT[key] = COUNT.get(key, 0) + 1
        HITS.append((time.time(), host, self.path, COUNT[key]))
        flaky = (host, self.path) in {("127.0.0.1", "/seed"), ("127.0.0.2", "/download/film")}
        if flaky and COUNT[key] == 1:
            code, body = 503, b"<html>try later</html>"
        elif self.path == "/seed":
            code, body = 200, (f'<html><head><title>p5 seed</title></head><body><p>seed page</p>'
                f'<a href="http://127.0.0.2:{PORT}/download/film">Download</a>'
                f'<a rel="nofollow" href="http://127.0.0.3:{PORT}/download/other">Download</a></body></html>').encode()
        else:
            code, body = 200, b"<html><body>file page</body></html>"
        self.send_response(code); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass

for h in ("127.0.0.1", "127.0.0.2", "127.0.0.3"):
    threading.Thread(target=ThreadingHTTPServer((h, PORT), H).serve_forever, daemon=True).start()
print("ready", flush=True)
try:
    time.sleep(float(sys.argv[2]))
finally:
    json.dump([{"t": round(t, 2), "host": h, "path": p, "n": n} for t, h, p, n in HITS], open(sys.argv[3], "w"), indent=1)
