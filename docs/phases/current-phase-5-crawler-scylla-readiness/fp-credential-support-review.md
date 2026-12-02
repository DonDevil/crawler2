# Review: Fingerprinter branch `fp/credential-support` (`f41c9d3`)

Reviewed 2026-12-02 by M2 (NitKit) against `origin/main` (`a148fae`). **Review only: nothing was merged, rebased, reset or pushed; the Fingerprinter benchmark checkout was not touched.** Merge decision stays with the owner.

## What the branch changes (5 files, +174/-7, one commit)

| File | Change |
|---|---|
| `fingerprinter/config.py` | `ScyllaConfig`: `username`, `password` (hidden from `repr`), `tls_enabled`, `tls_ca_file`. `RedisConfig`: `username`; password hidden from `repr` |
| `fingerprinter/db.py` | `auth_provider()` (PlainText when a username is set) and `build_ssl_context()` (TLS 1.2+, `CERT_REQUIRED`, `check_hostname=True`, no switch to disable; CA file or system store); both passed to the `Cluster`. `migrate()` skips `CREATE KEYSPACE` when the keyspace already exists |
| `fingerprinter/coord.py` | passes `username` to the Redis client |
| `tests/test_credentials.py` | 8 unit tests (config, TLS context, missing CA fails, connect wiring, Redis username, migrate with/without keyspace) |
| `usage.md` | documents the environment variables and states that the v2 event-bus ACL path is not yet covered |

## Relation to `main`

`origin/main` is an ancestor of the branch: **fast-forwardable, no overlapping changes** (main has no commits after the branch point). Each of Scylla and Redis is connected from exactly one place in the package (`db.py`, `coord.py`), and the branch covers both. No credential, key or certificate is added to the tree.

## Verification (what was actually run)

* Unit tests: `tests/test_credentials.py` **8 passed** (M2, crawler2's Python with numpy supplied from a scratch directory; the repository's own `tests/conftest.py` could not be used in that environment, so the file was run with `--noconftest`; not run in the project's own test environment).
* **Against the real secured node** (NitKit live Scylla, TLS + auth, `192.168.29.226:19042`), using the branch's own `Db.connect`: `fingerprinter_app` and `fingerprinter_migrator` both connected with certificate and IP-SAN verification on and read `fingerprinter.specs`. Wrong password refused; plaintext refused. A negative control with a *wrong CA* was **not** achieved (the file I pointed at did not exist, so it failed on file-not-found, not on a chain failure).
* The `migrate()` change is justified by evidence: as the least-privilege migrator, `CREATE KEYSPACE IF NOT EXISTS` on the **existing** keyspace is `Unauthorized`, while the `system_schema.keyspaces` check the branch uses is readable. `migrate()` itself was **not** run on the live keyspace (it can add columns); only its precondition was exercised.
* Redis: only the unit test (username is passed). **Not tested against a restricted Redis user**; the v2 event-bus ACL is open work (M1).
* Mistake during the review (mine): the migrator probe `CREATE TABLE IF NOT EXISTS zz_probe` succeeded and left a table in the live `fingerprinter` keyspace. It was dropped immediately (47 tables remain, none starting with `zz`).

## Assessment

* **Useful and still required:** yes. Mainline Fingerprinter cannot connect to the secured node at all (no credential or TLS support), and the user decided Fingerprinter keyspaces migrate with the node. Without this branch, Fingerprinter needs the open (pre-migration) configuration.
* **Security:** TLS verification cannot be turned off; a missing CA fails loudly; passwords are excluded from `repr`; there is no plaintext fallback after a failed TLS attempt.
* **Problems / suggestions (none blocking):**
  1. Passwords are plain `str`; `repr` is hidden, but `model_dump()`/JSON would expose them. `SecretStr` would be safer.
  2. `PlainTextAuthProvider(password=cfg.password or "")` turns "username set, password missing" into a server-side authentication failure; failing early with a clear message would be better.
  3. There is no test against a real secured node in the repository (my live check above is outside the repo). A gated integration test would keep this from regressing.
  4. The Redis event-bus ACL for `fp:*`/`events:*` is untested (acknowledged in `usage.md`).
* **Separate finding, not caused by this branch:** the base commit `a148fae` untracked `deploy/qdrant/.env`, which held a 32-character `FINGERPRINTER_INDEX__API_KEY`. The value is **still in git history on `origin/main`**. Treat it as exposed: rotate the Qdrant API key. Untracking did not remove it.

## Recommendation

**Safe to merge** (fast-forward, 5 files, no conflicts, no secrets, behaviour unchanged when no username/TLS is set). Nothing is required before merging; items 1-3 are recommended follow-ups, and the Qdrant key should be rotated regardless. **Not merged.** The owner decides.
