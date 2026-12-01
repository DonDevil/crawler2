# Phase 5 — Report N: Deployment audit (read-only)

Audited 2026-12-02 ~02:50 IST by M3 (host Ubuntu-24-04, 192.168.29.225) from the repository files at the checked-out `crawler2` HEAD. **No image was built and no reproducibility was tested.** The only runtime evidence is `docker inspect` / `docker images --digests` on M3's existing containers. (Text authored by the M3 session; committed by M2.)

## Images
| Component | Reference in repo | Pinned by | Digest pin? |
|---|---|---|---|
| App/browser base | `docker.io/library/python:3.12.11-slim-bookworm` (Dockerfile, both stages) | exact patch tag | **No** |
| Redis | `docker.io/library/redis:7.4.2-alpine` (compose, secure compose) | exact tag | **No** |
| Scylla | `docker.io/scylladb/scylla:6.2.3` (compose, three-node `node.sh`) | exact tag | **No** |
| MinIO | `docker.io/pgsty/minio:RELEASE.2026-08-04T00-00-00Z` | dated release tag | **No** |
| Chromium | `playwright install --with-deps chromium` | Playwright `1.62.0` in `requirements.txt` fixes the Chromium revision | n/a |

Local image digests observed on M3 (what a digest pin would use; the python base digest was not available locally and was not looked up): scylla 6.2.3 `sha256:a9d90408…289c`, redis 7.4.2-alpine `sha256:02419de7…6952`, minio `sha256:b6bfe723…2372`, `localhost/crawler2-app:dev` `sha256:96f19be2…3d0e`. No digest was added to any file.

## Dependencies
- `uv.lock` records `sha256` hashes for every sdist/wheel.
- `requirements.txt` / `requirements-dev.txt` are exports of `uv.lock` **without `--hash` lines**, and the Dockerfile runs plain `pip install -r`. Installs are version-pinned but **not hash-verified**. Fix candidate: `uv export --hashes` plus `pip install --require-hashes` (changes the build; not done).
- `playwright==1.62.0`, `greenlet==3.5.6`, `pyee==13.0.1` pinned exactly.
- apt packages pulled by `playwright install --with-deps` are **unpinned**: the main remaining non-reproducible input. Builds are **not claimed reproducible**.

## Security settings (declared in compose `x-app`, all app services incl. `worker-browser`)
- Non-root `USER crawler2` uid 10001; `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, `init: true`.
- tmpfs `/tmp` 64m (app) / 512m (browser); per-service scratch volume.
- Limits: app 512m/1 cpu; browser 1536m; redis 1g/1 cpu; scylla 2g/2 cpu; minio 512m/1 cpu.
- Healthchecks on app, redis, scylla, minio. Restart `unless-stopped` on long-running services.
- One bridge network; host ports on `127.0.0.1`; secure overlay removes redis/scylla/minio host ports; TLS overlay publishes CQL only on an explicit LAN address.
- Secrets: `secrets/` gitignored. Image revision label from `GIT_REVISION` (default `unknown`).

## Findings / deviations
1. **The running `crawler2-app-1` on M3 does not show the declared hardening**: user=crawler2, ReadonlyRootfs=true, but `CapDrop=[]`, `SecurityOpt=[]`, empty revision label (older/other start path; not investigated).
2. Scylla runs `--developer-mode 1` in every compose variant, including the secure/TLS overlays.
3. The qualification nodes (`node.sh`) use `--network host` and `--developer-mode 1`: temporary test containers.
4. The Redis ACL init container runs as root with a secrets mount (deliberate).
5. No base image, apt package or Chromium download is digest- or checksum-pinned.

## Status
- Verified (read from files): the declared settings above. Verified (runtime, M3 only): digests listed; `crawler2-app-1` non-root, read-only root.
- Not verified: build reproducibility, revision labels on built images, live cap_drop/no-new-privileges on running containers, apt pinning.
- Not done: digest pins, `--require-hashes`.
