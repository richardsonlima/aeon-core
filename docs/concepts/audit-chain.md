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

By default only a digest of the arguments (`args_sha256`) and the argument names are recorded. Set `include_args = true` to record raw arguments, and think about what that puts on disk. They are copied when the decision is made, so a tool that changes its arguments does not change the record. (In `main`; in 0.8.0 the log can show the changed values, and only `args_sha256` tells.)

A field that JSON cannot hold (a value with no text form, a very long integer) or that nests deeper than 200 levels is stored as `{"unserialisable": true, "repr": "..."}`, with at most 2000 characters of its text, and the record's `data` gets `"unserialisable": true`. The other fields stay as they are, so the tool and the verdict are always there. (Unreleased: in `main`, not on PyPI yet. In 0.8.0 a decision with such arguments can leave no record.)

## Delegation chain

Every `decision` record also says where the action came from. The fields are written by the gate, not by the agent:

| Field | Meaning |
|---|---|
| `boundary` | `local`, `mcp`, `subagent` or `a2a`. An action decided inside a [delegated scope](delegated-scope.md) and not marked otherwise is recorded as `subagent`. The code sets `local` and `subagent`; `mcp` and `a2a` come only from a remote caller that declares them. |
| `originator` | The agent at the root of the chain. |
| `principal` | Who asked for the run, if the caller set `Origin(principal=...)`. Recorded as `sha256:<digest>` unless the gate was built with `Gate(include_principal=True)`; `null` when none was set. |
| `parent_decision_id` | The decision that opened this level, `null` at the root. |
| `chain_id` | The decision id at the root of the chain. A root decision carries its own id. |
| `chain` | The hops from the root, oldest first, each `{agent, decision_id, tool}`. At most 16 are kept. |
| `depth` | How many hops lead here, counting the ones dropped from `chain`. |
| `truncated` | `true` only when hops were dropped from `chain`. |
| `scope_sha256` | Digest of the delegated scopes open at the decision, `null` outside one. |
| `chain_declared` | `true` only when a remote caller sent the chain (see below). It is not checked. |
| `remote` | Always `null`. Reserved for MCP and A2A. |

The chain is built from the context: while a tool runs after an allowed decision (through `enforce`, a `ToolBox` or an agent loop), any action decided inside it, by any gate, points to that decision. Two gates that decide the same agent and tool in a row add no hop. A blocked action never becomes a parent, because its tool does not run.

A remote caller can declare a chain of its own: `POST /v1/actions/evaluate` and the MCP tool `aeon_check_action` take `boundary` and `origin` (see [Runtime](../guides/runtime.md#declare-a-delegation-chain)). The record then carries those values and `chain_declared: true`, and so do the actions decided later in the same process under that decision. The gate records the chain as sent and never checks it: the caller can lie, and an unchecked `decision_id` can point at a decision that never happened.

A `result` record carries the `decision_id` it belongs to. A `Team` also writes `delegation.start` and `delegation.end` records through its gate, with `agent`, `by`, `parent_decision_id` and `chain_id`; the end record adds `status`, which is `error` when the member raised.

A fragment of a decision two levels down (a coordinator `boss` delegated to `m`, which called `file_it`, which called `stamp`):

```json
{"agent": "clerk", "tool": "stamp", "verdict": "GO", "boundary": "subagent", "originator": "boss",
 "principal": null, "parent_decision_id": "b01250beca8a4f91bc8c10654babc69f",
 "chain_id": "e9525a0d870f41f1975e69510c6127af",
 "chain": [{"agent": "boss", "decision_id": "e9525a0d870f41f1975e69510c6127af", "tool": "delegate_to_m"},
           {"agent": "m", "decision_id": "b01250beca8a4f91bc8c10654babc69f", "tool": "file_it"}],
 "depth": 2, "scope_sha256": "844e7620...", "remote": null}
```

Rebuild the path from any decision to its root with `aeon audit chain`, which takes a decision id or an action id:

```bash
aeon audit chain e0309241d5d24fd1a252262699a245c2 --file audit.jsonl   # add --json for scripts
```

```text
chain e9525a0d870f41f1975e69510c6127af (3 step(s), complete)
       0 GO    boss/delegate_to_m  allowed [local]  e9525a0d870f41f1975e69510c6127af
       2 GO      m/file_it  allowed [subagent]  b01250beca8a4f91bc8c10654babc69f
       3 GO        clerk/stamp  allowed [subagent]  e0309241d5d24fd1a252262699a245c2
```

If a link is not in the log (another file, a gap), the command falls back to the hops the record carries and says so. Here the `file_it` record was removed:

```text
chain e9525a0d870f41f1975e69510c6127af (3 step(s), incomplete)
       0 GO    boss/delegate_to_m  allowed [local]  e9525a0d870f41f1975e69510c6127af
       - ?       m/file_it  not in this log  b01250beca8a4f91bc8c10654babc69f
       3 GO        clerk/stamp  allowed [subagent]  e0309241d5d24fd1a252262699a245c2
warning: decision b01250beca8a4f91bc8c10654babc69f is not in this log
```

In Python, `aeon.audit.trace(records, ref)` returns the same path as a dict (`None` if no decision matches). Records written before these fields existed are read as roots.

The chain follows the context. A thread, an executor pool or a framework that does not copy the context records the action as a root. Wrap the callable with `aeon.axioms.propagate` to carry the chain and the scopes over:

```python
from aeon.axioms import propagate

pool.submit(propagate(work))
loop.run_in_executor(None, propagate(work))
```

The chain and parent ids are written by the process that decides, so they are as trustworthy as the rest of the record. See [Known limits](../known-limits.md) 32 to 36 for what they do not cover.

## Verifying

```bash
aeon audit verify                       # exits 1 and names the first broken link
aeon audit verify --file path.jsonl
aeon audit verify --expect-head <hash>  # also detects removal from the end
```

Keyed logs and anchors add flags; see [Verifying with a key](#verifying-with-a-key).

`aeon audit tail`, `chain` and `export` do not verify the chain. When a line of the log cannot be read, they print a warning, and `tail` and `export` have an entry of type `audit.damaged` with the line number and the error in its place, so an export of a damaged log does not verify either. The runtime does the same in its export and counts such lines in the `damaged` field of `/v1/audit`. (In `main`; 0.8.0 leaves the line out without notice.)

Verification recomputes every hash and checks `seq` and `prev`. It stops at the first broken link and reports the line and the sequence number. On the committed run it verified about 159,000 records per second (47,921 records) (one machine, see [Benchmarks](../evidence/benchmarks.md)).

## Sealing records with a key

> New in 0.8.0.

```bash
aeon audit keygen --out /etc/aeon/audit.key   # 32 random bytes as hex, mode 0600, never overwritten
```

```toml
[aeon.audit]
path = ".aeon/audit.jsonl"
key_file = "/etc/aeon/audit.key"   # or AEON_AUDIT_KEY_FILE
require_key = true                 # refuse to start without the key
protect_key = true                 # block tool calls that name the key file
```

In code: `AuditLog(path, key=load_key(path_to_key))`. With a key:

- every record carries `v`, `kid` and `mac`. A new log starts with an `audit.open` record that names it (`log_id`);
- `AuditLog.rotate_key(new_key)` writes an `audit.key_rotated` record sealed with the old key and naming the new one. Every later record uses the new key, and the verifier accepts only the new key from that point;
- if a log that was sealed with a key is reopened without one, the log writes an `audit.key_missing` record and logs an error. Strict verification fails at that record, so the period without the key shows up.

The MAC is computed on the writer thread, off the decision path.

To keep a tool call from naming the key file, add `protect_key = true` to `[aeon.audit]` (default `false`, needs `key_file`; without it the config is rejected). The gate built from the config then gets the rule `protect_audit_key` (`protect_paths`, level `BLOCK`), which blocks any action whose string arguments resolve to the key file or contain its name, such as `cat .aeon/audit.key` in a shell command. Approval does not lift it, and it works even when the audit log is off. It is syntactic: a tool that builds the path itself, or a command that spells the name another way, is not caught, and code in the agent's process can still read the file ([known limit 37](../known-limits.md)).

`aeon doctor` warns when the key file can be read by group or others (POSIX) and suggests `chmod 600 <path>`. If `aeon audit keygen` cannot write the key, it removes the file, so no empty key is left behind.

## Anchors

An anchor is a checkpoint `{log_id, seq, head, ts}`, with `kid` and `mac` when a key is given. Keep it where the log's writer cannot reach it: another system, write-once storage, a repository, paper.

```bash
aeon audit anchor -o anchors.jsonl              # verify the chain, print a checkpoint, append it to a file
aeon audit anchor --key-file old.key --key-file new.key   # rotated log: the last key signs the anchor
aeon audit verify --anchors anchors.jsonl       # each anchor for this log must match the chain
```

In code, `AuditLog(path, anchor=callback, anchor_every=1000)` hands a checkpoint to `callback` every 1,000 records and on `close`. The callback runs on a thread of its own and only after the records were stored. If it raises, or falls behind by 64 checkpoints, an `audit.anchor_error` record with the exception type (not its message, which can carry a URL or a token) is written and the log carries on. "Stored" means handed to the backend: without `fsync=True`, a power loss can leave an anchor ahead of the file, and verify then reports truncation. With `anchor_every=0`, the default, the only checkpoint is the one on `close`. If the callback has not delivered the last checkpoint when `close` times out, or it raised on it, `close` logs an error, sets `stats.last_error`, and the checkpoint stays in `AuditLog.last_anchor` for you to store yourself. The error reflects the state at `close`: a delivery that completes after it does not clear it. Without anchors, truncation is detected only with `--expect-head`; with anchors, up to `anchor_every` records at the end can be lost without notice.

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
| a repeated key or an unknown field added to a record | yes in `main`; not in 0.8.0 |
| a decimal number rewritten with other digits for the same value | yes in `main`; not in 0.8.0 |
| a well-formed `kid` and `mac` added or replaced | with the key; without it, `verify` warns that MACs were not checked |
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
- One writer process per log file. Two processes appending to one file will fork the chain. Postgres refuses the second one.

## Backends

JSONL (default, `.aeon/audit.jsonl`), SQLite (`sqlite:.aeon/audit.db` or a `.db` path), Postgres (a `postgresql://` URL, below) and an in-memory backend for tests. `aeon audit tail` (`-n 0` prints nothing) and `aeon audit export --format jsonl|csv` read any of them. CSV export neutralises cells that start like spreadsheet formulas.

### Postgres

!!! note "Unreleased"
    In `main`, not on PyPI yet.

```bash
pip install "aeon-core[postgres]"
export PGPASSWORD=...            # or a ~/.pgpass file
```

```toml
[aeon.audit]
path = "postgresql://aeon@db.internal/ops"
```

The same URL works in `AuditLog(...)` and in `--file` of every `aeon audit` command. It must not contain a password: the URL appears in reports and error messages, so a URL with one is refused. Records have the same format as in a file, and MACs, anchors, `verify` and `export` work the same way.

- **Table.** Records go to `aeon_audit`, in the first schema of the connection's search path. The table is created on first use. To keep several logs in one database, give each a schema: `postgresql://aeon@db.internal/ops?options=-csearch_path%3Dbilling`.
- **One writer per table.** The writer holds an advisory lock. A second process keeps its events in memory, reports the error in its audit status and takes over when the first one ends; if its memory fills up first, it drops the oldest events and counts them. Connect directly or through a pooler in session mode. A pooler in transaction mode is not supported: the lock stays on a shared connection and can stop the writer. The primary key refuses a fork in any case.
- **Lost connections.** If the connection drops during a commit, the writer asks the database whether the batch was stored before it sends the events again, so they are neither lost nor repeated. A writer that reconnects ends its own lost session if that one still holds the lock. If the host of a writer disappears, the server is asked to notice within about 25 seconds, and the next writer takes over then. A write that takes more than 60 seconds, or waits more than 5 for a table lock, fails and counts as an outage; `statement_timeout` and `lock_timeout` set in the URL or for the role win. A commit that waits for a synchronous replica has no such limit.
- **Permissions.** Once the table exists, the writer needs only `SELECT` and `INSERT`. Create it with another role and the process that writes the log cannot change or delete a record. The owner of the table still can, which is what the key and the anchors are for.
- **Batches.** From `aeon.toml` the log writes up to 2,048 records at a time. In code, pass `AuditLog(url, batch=2048)`: with the default of 256, a burst with no pause fills the queue sooner than with a file.

The columns `ts`, `type`, `agent`, `tool`, `verdict`, `run_id`, `chain_id` and `decision_id` repeat fields of the record (the first 200 characters), so that you can query the log. All but `ts` and `type` are indexed. `body` is the record itself.

```sql
SELECT body FROM aeon_audit WHERE run_id = '...' ORDER BY seq;       -- events of one agent run
SELECT body FROM aeon_audit WHERE agent = 'billing' ORDER BY seq;    -- by agent
SELECT body FROM aeon_audit WHERE tool = 'delete_file' ORDER BY seq; -- by action
SELECT body FROM aeon_audit WHERE verdict = 'BLOCK' ORDER BY seq;    -- by verdict
```

Decision records carry no `run_id`: follow a decision with `chain_id`, or with `aeon audit chain`. A query does not check anything. `aeon audit verify` does, and it also reports a column that no longer matches its record.
