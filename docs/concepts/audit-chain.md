# Audit chain

The audit log is append-only and hash-chained, so you can tell afterwards whether a record was changed, removed or reordered.

## Record format

Each record is one JSON object:

```json
{"seq": 6, "ts": "2026-11-27T13:41:14.962Z", "type": "decision", "data": {"...": "..."}, "prev": "<hash of record 5>", "hash": "<sha256>"}
```

`hash` is the sha256 of the canonical JSON (sorted keys, no whitespace) of `seq`, `ts`, `type`, `data` and `prev`. `prev` is the previous record's hash, and `0` repeated 64 times for the first. Record types include `decision`, `result`, `mode`, `kill_switch`, `safe_state`, `audit.gap` and `audit.backend_error`.

A log with a key (see below) writes version 2 records. They add three fields that stay outside the hash, so the hash formula and the chain do not change:

```json
{"seq": 6, "...": "...", "hash": "<sha256>", "v": 2, "kid": "3f9c0a7d1e2b4c58", "mac": "<hmac-sha256>"}
```

`mac` is an HMAC-SHA256, under the audit key, of a fixed label, `kid` and `hash`. Because `hash` covers `prev`, the MAC of one record also covers every record before it. A log without a key or an anchor writes the same records as before, with no `v`. A log that already has version 2 records stays version 2 when it is reopened without its key.

By default only a digest of the arguments (`args_sha256`) and the argument names are recorded. Set `include_args = true` to record raw arguments, and think about what that puts on disk.

## Verifying

```bash
aeon audit verify                       # exits 1 and names the first broken link
aeon audit verify --file path.jsonl
aeon audit verify --expect-head <hash>  # also detects removal from the end
```

Keyed logs and anchors add flags; see [Verifying with a key](#verifying-with-a-key).

Verification recomputes every hash and checks `seq` and `prev`. It stops at the first broken link and reports the line and the sequence number. On the committed run it verified about 159,000 records per second (47,921 records) (one machine, see [Benchmarks](../evidence/benchmarks.md)).

## Sealing records with a key

> Unreleased: in `main`, not on PyPI yet.

```bash
aeon audit keygen --out /etc/aeon/audit.key   # 32 random bytes as hex, mode 0600, never overwritten
```

```toml
[aeon.audit]
path = ".aeon/audit.jsonl"
key_file = "/etc/aeon/audit.key"   # or AEON_AUDIT_KEY_FILE
require_key = true                 # refuse to start without the key
```

In code: `AuditLog(path, key=load_key(path_to_key))`. With a key:

- every record carries `v`, `kid` and `mac`. A new log starts with an `audit.open` record that names it (`log_id`);
- `AuditLog.rotate_key(new_key)` writes an `audit.key_rotated` record sealed with the old key and naming the new one. Every later record uses the new key, and the verifier accepts only the new key from that point;
- if a log that was sealed with a key is reopened without one, the log writes an `audit.key_missing` record and logs an error. Strict verification fails at that record, so the period without the key shows up.

The MAC is computed on the writer thread, off the decision path.

## Anchors

An anchor is a checkpoint `{log_id, seq, head, ts}`, with `kid` and `mac` when a key is given. Keep it where the log's writer cannot reach it: another system, write-once storage, a repository, paper.

```bash
aeon audit anchor -o anchors.jsonl              # verify the chain, print a checkpoint, append it to a file
aeon audit anchor --key-file old.key --key-file new.key   # rotated log: the last key signs the anchor
aeon audit verify --anchors anchors.jsonl       # each anchor for this log must match the chain
```

In code, `AuditLog(path, anchor=callback, anchor_every=1000)` hands a checkpoint to `callback` every 1,000 records and on `close`. The callback runs on a thread of its own and only after the records were stored. If it raises, or falls behind by 64 checkpoints, an `audit.anchor_error` record with the exception type (not its message, which can carry a URL or a token) is written and the log carries on. "Stored" means handed to the backend: without `fsync=True`, a power loss can leave an anchor ahead of the file, and verify then reports truncation. With `anchor_every=0`, the default, the only checkpoint is the one on `close`. Without anchors, truncation is detected only with `--expect-head`; with anchors, up to `anchor_every` records at the end can be lost without notice.

## Verifying with a key

```bash
aeon audit verify --key-file /etc/aeon/audit.key            # default: [aeon.audit] key_file
aeon audit verify --key-file old.key --key-file new.key     # keys before and after a rotation
aeon audit verify --key-file k --unkeyed-prefix 1200        # the key was turned on at seq 1200
aeon audit verify --require-mac                             # for CI: fail if MACs cannot be checked
```

With a key, every record must carry a valid MAC from the active key. Records before `--unkeyed-prefix SEQ` may have none, and the record at `SEQ` must carry one, so a log cut back to its unkeyed part fails. A version 1 record after a version 2 record fails with or without a key. Without a key, the chain is still checked, and the report says how many MACs were not checked. `aeon doctor` reports whether a key is configured and whether it loads.

The 0.7 verifier still reads version 2 logs (it ignores the new fields), and this one reads version 1 logs.

## What it detects, and what it does not

| Change | Detected |
|---|---|
| a record edited | yes, hash mismatch |
| a record removed from the middle | yes, sequence gap |
| records reordered | yes |
| a corrupted line | yes |
| records removed from the **end** | with an anchor that covers them, or with `--expect-head` and a head hash you stored elsewhere |
| the whole chain rebuilt by someone with write access to the file | with the key (MAC mismatch or unknown key), or with an anchor (head mismatch) |
| MACs stripped, or records downgraded to version 1 | yes with the key; a downgrade after a version 2 record also without it |
| the whole chain rebuilt by someone who holds the key | only with an anchor kept out of their reach |

The key protects against someone who has the file but not the key: the disk, a log collector, a backup. In library mode the agent and the gate share a process, so code running in that process can read the key. To keep the key from the agent, run the gate in its own process (the runtime) and give the key only to it. Details in [Known limits](../known-limits.md).

## Written off the decision path

`emit` puts the event on a bounded queue (10,000 by default) and returns. One writer thread seals and appends in batches. Consequences:

- If the queue is full, the event is dropped, counted, and an `audit.gap` record is written later. In the committed burst test (50,000 events with no pause) 2,081 were dropped. Paced at 1,000 events/s none were.
- If storage fails, records wait in memory (bounded), the writer retries with backoff, and when storage returns it first writes an `audit.backend_error` record, so the outage is part of the chain.
- JSONL appends are all-or-nothing: if a write or fsync fails, the partial batch is truncated away. A missing trailing newline is repaired when the file is reopened, and new files are created with mode `0600`.
- One writer process per log file. Two processes appending to one file will fork the chain.

## Backends

JSONL (default, `.aeon/audit.jsonl`), SQLite (`sqlite:.aeon/audit.db` or a `.db` path) and an in-memory backend for tests. `aeon audit tail` (`-n 0` prints nothing) and `aeon audit export --format jsonl|csv` read any of them. CSV export neutralises cells that start like spreadsheet formulas. There is no Postgres backend.
