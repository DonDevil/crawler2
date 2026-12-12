# Image pinning and build identity (Current Phase 5, 2026-12-02)

**What is pinned.** Every externally sourced image in `docker-compose.yml`, `docker-compose.secure.yml` and `docker/app/Dockerfile` is
referenced as `name:tag@sha256:<digest>`; the tag stays for readability and the digest decides what runs.

| Image | Tag | Digest | How the digest was obtained |
|---|---|---|---|
| Redis | `7.4.2-alpine` | `sha256:02419de7eddf…6952` | the locally pulled image; **equals the image ID of the running `crawler2-redis-1`** |
| Scylla | `6.2.3` | `sha256:a9d904089abe…289c` | same; equals the running `crawler2-scylla-1` image |
| MinIO (`pgsty/minio`) | `RELEASE.2026-08-04T00-00-00Z` | `sha256:b6bfe7239bfc…2372` | same; equals the running `crawler2-minio-1` image |
| Python base (both Dockerfile stages) | `3.12.11-slim-bookworm` | `sha256:519591d6871b…7bf7` | registry index digest (`docker buildx imagetools inspect`); **no build was run with it**, so the base was not exercised |

Not pinned and why: `localhost/crawler2-app:dev` and `localhost/crawler2-browser:dev` are built here (identity = the revision label and the
build's image ID, recorded per deployment); the Fingerprinter's Qdrant is deployed from the Fingerprinter repository (its running image
is `qdrant/qdrant@sha256:d122138f…a6c4`, pinned by digest at run time, but its compose file is not part of this change).

**Not pinned, therefore NOT reproducible:** apt packages in the Dockerfile, the Chromium/Playwright download in the browser stage, and
`pip install` (the `requirements*.txt` exports carry versions but no `--hash` lines). **Builds are not claimed reproducible.**

**Recording.** A qualification or deployment report records the digests above (and `docker image inspect <image> --format '{{.Id}}'` for
the locally built images) next to the revision label.

**Updating on purpose.** To upgrade an image: pull the new tag, read its digest (`docker image inspect <ref> --format '{{index .RepoDigests 0}}'`
or `docker buildx imagetools inspect <ref>`), change **tag and digest together** in the files above, run `docker compose config --quiet`, then
recreate that service and re-run its health and role checks. A tag-only edit is a mistake (the digest wins and keeps the old image). Scylla
upgrades additionally need a backup and the rolling-upgrade procedure; do not bump the Scylla digest on a live volume casually.

**Effect on the next `compose up`.** The pinned reference changes the service configuration, so recreating `scylla`, `redis` and `minio`
with the new Compose file will recreate those containers (same images, same volumes). Plan that with the other restarts; nothing was
recreated when the pins were applied.
