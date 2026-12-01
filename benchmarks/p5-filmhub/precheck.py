"""FilmHub pre-campaign checks that need no ground truth (Phase 5, D.1): sitemap, all 100 movie pages,
Range/416, mirror entry responses, ground-truth API reachability. About 110 plain HTTP requests to the LAN
server; Host headers select the virtual hosts (no DNS or hosts file). Usage: python -I benchmarks/p5-filmhub/precheck.py OUT.json"""

import collections
import http.client
import json
import re
import sys

IP = "192.168.29.136"
N = 0


def get(host, path, headers=None, method="GET", read=True):
    global N
    N += 1
    c = http.client.HTTPConnection(IP, 80, timeout=10)
    h = {"Host": host, "User-Agent": "crawler2-p5-precheck"}
    h.update(headers or {})
    c.request(method, path, headers=h)
    r = c.getresponse()
    body = r.read(4096) if read else b""
    out = (r.status, dict(r.getheaders()), body)
    c.close()
    return out


res = {}
st, h, b = get("filmhub.test", "/sitemap.xml", read=False)
c = http.client.HTTPConnection(IP, 80, timeout=10)
c.request("GET", "/sitemap.xml", headers={"Host": "filmhub.test"})
r = c.getresponse()
body = r.read().decode("utf-8", "replace")
N += 0
locs = re.findall(r"<loc>([^<]+)</loc>", body)
movies = sorted({l for l in locs if "/movie/" in l})
res["sitemap"] = {"status": r.status, "locs": len(locs), "movie_urls": len(movies)}
print("sitemap", res["sitemap"])
codes = collections.Counter()
bad = []
for u in movies[:100]:
    path = re.sub(r"^https?://[^/]+", "", u)
    s, _, _ = get("filmhub.test", path)
    codes[s] += 1
    if s != 200:
        bad.append((path, s))
res["movie_pages"] = {
    "requested": min(100, len(movies)),
    "status_counts": dict(codes),
    "non200": bad[:10],
}
print("movie pages", res["movie_pages"])
# Range on a stream/media endpoint
slug = re.search(r"/movie/([^/]+)$", movies[0]).group(1)
for host, path in (("stream-one.test", f"/media/{slug}"),):
    s, h, _ = get(host, path, {"Range": "bytes=0-1023"}, read=False)
    s2, h2, _ = get(host, path, {"Range": "bytes=999999999999-"}, read=False)
    s3, h3, _ = get(host, path, {}, method="HEAD", read=False)
    res["range"] = {
        "path": path,
        "range_0_1023": [s, h.get("Content-Range"), h.get("Accept-Ranges")],
        "range_beyond": [s2, h2.get("Content-Range")],
        "head": [s3, h3.get("Accept-Ranges"), h3.get("Content-Length")],
    }
print("range", res["range"])
# mirror sample (no redirect following): record entry responses
mir = {}
for host in ("mirror-one.test", "mirror-two.test", "mirror-three.test"):
    s, h, _ = get(host, f"/download/{slug}", read=False)
    mir[host] = [s, h.get("Location", "")[:60], h.get("Retry-After")]
res["mirror_entry"] = mir
print("mirrors", mir)
s, h, _ = get("shortlink-two.test", "/xj8RZ6r", read=False)
res["shortlink"] = [s, h.get("Location", "")[:60]]
print("shortlink", res["shortlink"])
s, _, _ = get("admin.filmhub.test", "/api/ground-truth", read=False)
res["ground_truth_unauth"] = s
print("ground-truth unauth", s)
res["total_requests"] = N
print("TOTAL requests", N)
json.dump(res, open(sys.argv[1] if len(sys.argv) > 1 else "filmhub_precheck.json", "w"), indent=1)
