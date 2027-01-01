# Relay 0.5 · backend

One foreground process owns the checkout lock. Two CLI sessions keep independent context. The coordinator sends one prompt at a time and finishes after one approved patch. There is no queue, planning agent, terminal scraper or background renderer.

## The handoff

1. Read the latest committed messages for the active role. Include the task once per session and the cumulative diff when the reviewer sees a new patch.
2. Record the pending attempt before sending the prompt. Wait for a successful native result tied to the correct session and request. Partial output, other threads, stale results and cancelled turns cannot advance the job.
3. Verify the checkout. Only an executor may change the candidate. Save the completed message and next phase in one transaction, then print it.
4. Ordinary replies switch roles. A user-configured check runs before review of a nonempty candidate. A failure goes into the conversation and prevents approval. An unchanged passing patch can reuse that result within the run.
5. On explicit reviewer approval, close both CLIs, inspect the checkout one final time, then record completion. If the patch changed, leave the job unfinished.

Agents do not have to identify individual findings, fill in response schemas or announce a normal handoff. They can ask the user with `BLOCKED`. The parser still recognizes older `HANDOFF` and `FAILED` final lines. It rejects ambiguous control lines, control lines inside unfinished fences, empty replies and executor approval.

## Source map

| Directory under `relay/` | Responsibility |
|---|---|
| `core/` | Role order, messages, decisions and safe recovery |
| `providers/` | Codex and Claude protocols, permissions, session identity and shutdown |
| `workspace/` | Exclusive lock, Git snapshots and local checks |
| `storage/` | SQLite checkpoint and ordered event history |
| `terminal/` | Command arguments, dependency setup, conversation output and read-only views |
| `demo/` | Offline example and scripted protocol frames shared with tests |

## Data and cost

**Two tables.** `jobs` holds the current phase, patch identity, revision and at most one pending attempt per job. A partial unique index permits one unfinished job. `events` contains one ordered record per committed revision, including any accepted reply. An update succeeds only against the revision and attempt it started with. A unique index prevents duplicate provider receipts. A failed insert rolls back the checkpoint.

**Incremental conversation.** Each live role has a revision cursor and the last patch it received. The primary key `(job, rev)` lets SQLite seek directly to new events. Reading `k` new events among `N` takes roughly `O(log N + k)` plus their text size. A full transcript and a fresh session on resume intentionally read history. A long restored conversation can exceed provider context limits.

**Bounded coordination.** Phase selection uses a loop. Early Codex events use a FIFO deque limited to 256 entries. The terminal prints each completed turn and needs no display thread. Only a separate observer polls the saved job.

**Git.** A NUL-delimited status read checks branch, commit, staging and changed paths. A clean tree needs no diff. Tracked edits use Git directly. Only new files need a temporary index. SHA-256 binds approval to the cumulative diff. Relay carries the verified result into the next action and checks again on completion. Changes made by someone else during the executor's own turn are indistinguishable from its edits. Use a dedicated checkout.

## Offline comparison

These are Git subprocess counts from the same scripted fixtures on the development Mac. They include new and deleted files. They measure coordination overhead only.

| Scenario | 0.4 | 0.5 |
|---|---:|---:|
| One edit and review | 41 | 16 |
| Two rounds | 65 | 24 |
| Two rounds with a passing check on each changed patch | 89 | 32 |
| Three rounds discussing one unchanged passing patch | 125 | 36 |

The last case ran the check once in 0.5. In a separate test with an always-failing check, all five executor turns reached the reviewer. None produced approval.

## Verify from the extracted root

```sh
python3 -B -m unittest discover -s tests -v
python3 -B . demo --fast
python3 -B . demo claude --fast
ruff check .
ruff format --check .
```

The suite uses temporary Git repositories, real stdio subprocesses and scripted provider responses. It covers both role orders, unchanged discussion, failing checks, interruption and retry, stale results, permission boundaries, transaction rollback and indexed retrieval with 10,000 records. Ruff is optional. Authenticated model behavior still needs a live trial.
