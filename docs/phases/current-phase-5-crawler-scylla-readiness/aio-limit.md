# Kernel AIO limit (`fs.aio-max-nr`) after the live migration (Current Phase 5)

Status: **NitKit verified 2026-12-02 (M2). Dhanush is M1's machine: its persistence is not verified here.** No setting was changed in this step; measurements were read-only except starting and stopping the scratch node.

## Why it matters

Scylla's I/O uses Linux AIO. The kernel budget `fs.aio-max-nr` is **host-wide, not per container**; `/proc/sys/fs/aio-nr` is the amount in use. A shard that cannot get its slots fails at start. The Linux default is 65536.

## Measurements (NitKit, kernel 7.0.0-44, Scylla 6.2.3, developer mode)

| Item | Value |
|---|---|
| `fs.aio-max-nr` runtime | 1 048 576 |
| Persisted | `/etc/sysctl.conf` line `fs.aio-max-nr = 1048576` (file mtime 2026-11-30) |
| In use now (live node `--smp 2`, nothing else) | 102 052 |
| Scratch node `--smp 1`, started then stopped (delta of `aio-nr`) | **+51 026**, returned to 102 052 after stop |
| So per shard | ~51 026; live node 2 shards = 102 052 (matches) |
| Free | 946 524, about 18 more shards |

## Reboot persistence (now direct evidence, not inferred)

The machine booted **2026-12-02 13:37 local (08:07 UTC)**, before the live migration. `systemd-sysctl.service` finished at boot (journal), the config file (2026-11-30) is older than the boot, and the runtime value is 1 048 576 after the boot. M2 ran no `sysctl -w`. Not proven: that nobody else ran `sysctl -w` after the boot (no audit trail exists); the combination above makes it very unlikely.

## What would happen at the default (inferred, not tested)

At 65536 a single shard (51 026) fits, but the live node (2 shards, 102 052) and any second node do not. After a reboot without the persisted line the live node could fail to start with an AIO error. Lowering the limit to prove this was not done on the live host.

## Tool

`deploy/ops/check-aio.sh [--shards N] [--required N] [--per-shard N]` (read-only, no root): prints runtime, persisted, in use, free and exits 1 if the budget does not fit **or is not persisted**. Verified on NitKit (OK, 18 shards fit) and with two negative controls (required above the limit, and 30 extra shards): both fail with rc 1.

## For Dhanush (M1 to run; not applied by M2)

1. `deploy/ops/check-aio.sh --shards <shards you will run>` shows runtime vs persisted. M1 earlier raised the value at runtime only and reported 65536 fully used by its dev Scylla.
2. To persist, a drop-in is cleaner than editing `/etc/sysctl.conf`: `echo 'fs.aio-max-nr = 1048576' | sudo tee /etc/sysctl.d/99-crawler2-scylla.conf && sudo sysctl --system` (owner approved persisting; apply on Dhanush by M1).
3. Re-run the check; a reboot is the only full proof.

## Dhanush: reported by M1 (2026-12-02), **not verified by M2**

M1 reports: before, limit 65536 and in use 65536 (its dev Scylla, `--smp 2`, saturated the whole budget, so a restart or a second instance would have failed); after, `/etc/sysctl.d/99-crawler2-scylla.conf` with `fs.aio-max-nr = 1048576`, `sudo sysctl --system`, runtime 1048576, in use 65536, defined in exactly one place. A reboot was **not** done, so persistence there is stated, not tested. `check-aio.sh` was not run (not pushed yet at the time); M1 will run `--shards 2` and report.

Note: M1's `--smp 2` node holds about 32 768 slots per shard, versus 51 026 measured on NitKit's `--smp 1` scratch node. Per-shard use depends on the node's configuration, so treat 51 026 as the NitKit figure and the script's `--per-shard` as a setting, not a constant.

Open: M1's `check-aio.sh` output; a deliberate reboot test is not planned on either machine.
