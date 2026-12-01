"""Image-only edit on FilmHub (admin poster upload), movie-099, then restore. Fetches the page before/after through the
crawler's extractor and also hashes the served poster bytes. ~8 requests. Credentials from secrets/filmhub/admin.env.
    python -I benchmarks/p5-overnight/image_edit.py OUT.json"""
from __future__ import annotations
import hashlib, json, re, struct, sys, zlib
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.argv_out = sys.argv[1]
import importlib.util
spec = importlib.util.spec_from_file_location("pm", ROOT / "benchmarks/p5-overnight/page_modification.py")
src = (ROOT / "benchmarks/p5-overnight/page_modification.py").read_text().rsplit("\nmain()", 1)[0]
ns: dict = {"__name__": "pm", "__file__": str(ROOT / "benchmarks/p5-overnight/page_modification.py")}; exec(compile(src, "pm", "exec"), ns)
req, digests = ns["req"], ns["digests"]
SLUG = "movie-099"

def png(r, g, b):
    raw = b"".join(b"\x00" + bytes([r, g, b]) * 64 for _ in range(64))
    def ch(t, d): c = struct.pack(">I", len(d)) + t + d; return c + struct.pack(">I", zlib.crc32(t + d))
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(raw)) + ch(b"IEND", b"")

def upload(data):
    b = "----p5img"
    body = (f'--{b}\r\nContent-Disposition: form-data; name="action"\r\n\r\nupload\r\n--{b}\r\nContent-Disposition: form-data; name="file"; filename="p5.png"\r\nContent-Type: image/png\r\n\r\n').encode() + data + f"\r\n--{b}--\r\n".encode()
    return req("admin.filmhub.test", "POST", f"/media/{SLUG}/poster", body, {"Content-Type": f"multipart/form-data; boundary={b}"}, auth=True)[0]

def poster_hash():
    st, page = req("filmhub.test", "GET", f"/movie/{SLUG}")
    m = re.search(rb'<img[^>]+src="([^"]*poster[^"]*)"', page) or re.search(rb'<img[^>]+src="([^"]+)"', page)
    if not m: return None, None
    u = m.group(1).decode(); path = u if u.startswith("/") else "/" + u.split("/", 3)[-1]
    st2, img = req("filmhub.test", "GET", path)
    return u, hashlib.sha256(img).hexdigest()[:16]

base_d = digests(SLUG)[1]; base_p = poster_hash()
s1 = upload(png(200, 30, 30)); d1 = digests(SLUG)[1]; p1 = poster_hash()
s2 = upload(png(30, 30, 200)); d2 = digests(SLUG)[1]; p2 = poster_hash()
rs = req("admin.filmhub.test", "POST", f"/media/{SLUG}/poster", b"action=auto", {"Content-Type": "application/x-www-form-urlencoded"}, auth=True)[0]
dr = digests(SLUG)[1]; pr = poster_hash()
res = {"movie": SLUG, "baseline_poster": base_p, "after_upload_red": {"admin_status": s1, "poster": p1, "changed_digests": [k for k in d1 if d1[k] != base_d[k]]},
       "after_upload_blue": {"admin_status": s2, "poster": p2, "changed_digests_vs_baseline": [k for k in d2 if d2[k] != base_d[k]]},
       "after_restore_auto": {"admin_status": rs, "poster": pr, "digests_equal_baseline": dr == base_d, "poster_equal_baseline": pr == base_p}}
Path(sys.argv_out).write_text(json.dumps(res, indent=1)); print(json.dumps(res, indent=1))
