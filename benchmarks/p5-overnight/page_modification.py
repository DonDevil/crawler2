"""Live FilmHub page-modification campaign (Phase 5 overnight, 8.7). Edits ONE synthetic movie through FilmHub's
admin form (the site's own synthetic-modification capability), fetches the movie page with the crawler's HTTP path
and extractor after each edit, records which digests change, then RESTORES the original metadata.
Credentials from gitignored secrets/filmhub/admin.env, never printed. ~12 requests to the LAN server.
    python -I benchmarks/p5-overnight/page_modification.py OUT.json [movie-slug]
"""
from __future__ import annotations

import base64, http.client, json, re, sys, urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from antipiracy_contracts.models.web import UrlRef
from crawler2.extraction.extract import extract

IP = "192.168.29.136"
kv = dict(l.split("=", 1) for l in (ROOT / "secrets/filmhub/admin.env").read_text().splitlines() if "=" in l)
AUTH = base64.b64encode(f"{kv['ADMIN_USERNAME']}:{kv['ADMIN_PASSWORD']}".encode()).decode()


def req(host, method, path, body=None, headers=None, auth=False):
    h = {"Host": host, "User-Agent": "crawler2-p5-modification", **(headers or {})}
    if auth:
        h["Authorization"] = f"Basic {AUTH}"
    c = http.client.HTTPConnection(IP, 80, timeout=20)
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


def digests(slug):
    st, body = req("filmhub.test", "GET", f"/movie/{slug}")
    h = extract(body, page=UrlRef.of(f"http://filmhub.test/movie/{slug}"), content_type="text/html").hashes
    t = re.search(rb"<title>(.*?)</title>", body, re.S)
    return st, {"normalized": str(h.normalized), "visible": str(h.visible_text), "links": str(h.link_set),
                "media": str(h.media_set), "structural": str(h.structural)}, (t.group(1).decode()[:80] if t else "")


def get_fields(slug):
    st, body = req("admin.filmhub.test", "GET", f"/api/movies", auth=True)
    rows = json.loads(body)
    rows = rows if isinstance(rows, list) else rows.get("movies", rows.get("items", []))
    m = next(r for r in rows if r.get("slug") == slug)
    return m


def save(slug, f, **over):
    form = {"title": f["title"], "year": str(f.get("year") or ""), "genre": f.get("genre") or "",
            "language": f.get("language") or "", "description": f.get("description") or "",
            "cast_info": f.get("cast_info") or ""}
    if f.get("enabled", 1):
        form["enabled"] = "on"
    form.update(over)
    st, _ = req("admin.filmhub.test", "POST", f"/media/{slug}", urllib.parse.urlencode(form),
                {"Content-Type": "application/x-www-form-urlencoded"}, auth=True)
    return st


def main():
    out = Path(sys.argv[1])
    slug = sys.argv[2] if len(sys.argv) > 2 else "movie-099"
    orig = get_fields(slug)
    keys = sorted(k for k in orig)
    base_st, base, base_title = digests(slug)
    base2_st, base2, _ = digests(slug)
    rows = [{"edit": "baseline_refetch", "status": base2_st, "changed": [k for k in base if base[k] != base2[k]]}]
    edits = [
        ("title_only", {"title": orig["title"] + " (Extended Cut)"}),
        ("description_visible_text", {"description": (orig.get("description") or "") + " A new synopsis sentence was added today."}),
        ("cast_info", {"cast_info": (orig.get("cast_info") or "") + ", New Actor"}),
        ("genre", {"genre": "Documentary" if orig.get("genre") != "Documentary" else "Drama"}),
    ]
    status = "ok"
    try:
        prev = base
        for name, over in edits:
            s = save(slug, orig, **over)
            st, d, t = digests(slug)
            rows.append({"edit": name, "admin_save_status": s, "status": st, "title": t,
                         "changed_digests": [k for k in d if d[k] != prev[k]], "changed_vs_baseline": [k for k in d if d[k] != base[k]]})
            prev = d
            save(slug, orig)  # restore between edits so each edit is independent
            prev = digests(slug)[1]
    finally:
        rs = save(slug, orig)
        st, final, _ = digests(slug)
        restored = final == base
    res = {"movie": slug, "admin_fields_seen": keys, "baseline_title": base_title, "rows": rows,
           "restore_admin_status": rs, "restored_digests_equal_baseline": restored,
           "rule": "new revision <=> normalized digest changed (visible text + media set); title/links/structure have own digests"}
    out.write_text(json.dumps(res, indent=1))
    print(json.dumps(res, indent=1))


main()
