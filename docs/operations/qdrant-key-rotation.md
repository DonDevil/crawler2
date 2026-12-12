# Qdrant API key rotation guide (Current Phase 5)

Status: **guide and tool ready and tested on a throwaway instance; the real key has NOT been rotated.** Rotating is the owner's action (or explicit go-ahead): it makes every client that holds the old key fail with 401 until it is updated.

## Situation (measured 2026-12-02)

* Instance: `fingerprinter-index-qdrant-1` (NitKit), compose project `fingerprinter-index`, ports bound to **127.0.0.1 only** (16333 HTTP, 16334 gRPC), image pinned by digest.
* The key is set from `~/anti_piracy/fingerprinter/deploy/qdrant/.env` (`FINGERPRINTER_INDEX__API_KEY`, mode 0600, git-ignored, **never committed**). The running container uses the value in that file.
* The key text was found in **no** repository file, dotfile, systemd unit or Claude transcript on this machine (searched by value; nothing printed). It was exposed through tool output when a container/environment listing was displayed; that is why rotation is advised. Real exposure is limited: the port is loopback-only and the instance holds derived state (ADR-028: the index can be rebuilt with `python -m fingerprinter index rebuild`).
* Auth behaviour verified now: no key 401, wrong key 401, correct key 200 (4 collections listed).
* Clients: Fingerprinter processes and benchmarks read `FINGERPRINTER_INDEX__API_KEY` from their environment (`fingerprinter/config.py` `api_key`, `benchmarks/p10-index/capacity_e_r1.py --api-key`). No dotfile or unit stores it; **running Fingerprinter processes started with the old key must be restarted** with the new one. Dhanush runs its own Qdrant on its loopback: M1 must say whether it ever used the same key (if yes, rotate there too).

## Procedure (NitKit)

1. Stop or pause anything using Qdrant (Fingerprinter index builds, matching runs). Optional: note the collection list.
2. Dry run (changes nothing; confirms the current key works):
   ```
   deploy/ops/rotate-qdrant-key.sh --env-file ~/anti_piracy/fingerprinter/deploy/qdrant/.env \
     --compose-file ~/anti_piracy/fingerprinter/deploy/qdrant/compose.yaml --dry-run
   ```
3. Rotate (same command without `--dry-run`). It saves the old file as `.env.prev-<UTC>` (0600), writes a new random key (`openssl rand -hex 24`), recreates the container (the data volume is kept), waits for the **new** key to answer 200, and checks that the **old key and no key are refused**. On any failure it restores the old file and recreates again (exit 1). Keys are never printed.
4. Update every client: export the new value (`set -a; . deploy/qdrant/.env; set +a` in the shell that starts Fingerprinter, or the equivalent in M1's setup) and restart those processes. Re-run a small read (collection list) from a client.
5. When all clients work: `deploy/ops/rotate-qdrant-key.sh --env-file <the .env> --finalize` shreds the saved old-key copy. Until then the old exposed key exists on disk in `.env.prev-*`.
6. If a client cannot be updated, rollback is the saved file: `cp -p .env.prev-<ts> .env`, then `docker compose -f compose.yaml --env-file .env up -d --force-recreate`.

Only the untracked, git-ignored `.env` changes; the Fingerprinter checkout's git state (branch, index, commits) is not touched. The script takes everything as options (`--env-file`, `--compose-file`, `--url`, `--var`), nothing hardcoded.

## Evidence

Tested on a throwaway Qdrant (same pinned image, other project and port, then removed): dry run reported 200 with key and 401 without; real rotation: new key 200, old key 401, no key 401; independently re-checked with `curl`; another variable in the env file preserved; file modes 0600; a deliberately broken compose file made the rotation **fail, roll back, and leave the key unchanged** (rc 1); `--finalize` shredded the saved copy. The live instance was not modified (still running, auth unchanged).

Not tested: rotation of the real instance; rotation under a running Fingerprinter client; gRPC (port 16334) auth checks (the script verifies HTTP only; Qdrant applies one API key to both).
