# Sync failure classification: the wire contract

This aggregates knowledge that otherwise only exists as inline comments spread
across `mcp-server/src/tools.ts` and `cli/schist/sync.py` — the shape a
background push/pull failure takes from the moment it happens to the moment
an agent or operator reads it back. Read this before touching
`classifyPushFailure`, `tailOutput`, `blockWriteIfSyncDirty`, or their Python
mirrors; the ordering and anchoring rules here are load-bearing, not
stylistic.

## The taxonomy

Every push/pull failure gets exactly one class, in `PushFailureClass`
(`mcp-server/src/types.ts`):

| Class | Means | Self-clearing? (#531) | Retriable? (#539) | Remedy |
|---|---|---|---|---|
| `acl-rejected` | Hub refused the content — out of scope, bad identity, pinning | No | **Never** | Move the note under a directory your identity may write |
| `rate-limited` | Hub answered, but the push exceeded a limit | No (deliberately — see below) | Yes for `git_syncs_per_hour`; no for `notes_per_sync` | Wait for the window, or split a `notes_per_sync` push |
| `non-fast-forward` | Spoke diverged; auto-recovery (#500) couldn't rebase it | No | Yes | `sync_retry mode=pull-rebase-push` after cleaning the working tree |
| `transport` | Never got an answer — DNS/connect/mid-transfer failure | Yes, within a grace period | Yes | Wait, or check connectivity |
| `timeout` | The MCP's own subprocess budget expired before an answer | Yes, within a grace period | Yes | Same as transport |
| `stale-git-state` | Local git left mid-operation (`index.lock`, a stuck rebase) | No | **Never** | Resolve the git state manually, then run `sync_retry mode=pull-rebase-push` |
| `spawn-failed` | The MCP couldn't even exec the `schist` binary (PATH/ENOENT) | No | **Never** | Pin `SCHIST_BIN`; `schist doctor` diagnoses this |
| `other` | Hub diff inspection failed or no more specific class matched | No | Yes | Generic: `sync_retry` after checking `sync_status` |

The hub's refusal of a history rewrite by an identity without `*` write is
`acl-rejected`, not `non-fast-forward`: the automatic pull-rebase-push must not
start for it.

When the hook accepts a push and the hub's git then cannot move the ref, the
class depends on git's `remote: error:` line. `cannot lock ref '<ref>': is at
<id> but expected <id>` means another push landed first: `non-fast-forward`.
Every other cause (a leftover `.lock` file, permissions, a full disk, a
directory/file name conflict, a deleted ref) is `other`, and the CLI says to
check the hub repository; no pull-rebase-push starts. The `! [remote
rejected]` reason is not used for the race, because its wording differs between
git versions and newer git says `reference already exists` for a lock file. A
ref name holds no space or colon and a refused path is never printed after
`error:`, so the pusher cannot write the race line.

Two axes matter and they are NOT the same axis:

- **Self-clearing** (`SELF_CLEARING_FAILURE_CLASSES`, `tools.ts`) — does the
  failure fix itself if you just wait and let the background push retry? Only
  `transport`/`timeout` are in this set. `rate-limited` is deliberately
  excluded even though it *does* clear with time: the hub already answered,
  and letting writes pile up while blocked can turn a short wait into a batch
  too large for `notes_per_sync` to ever accept (#531's PR description).
- **Retriable** (`isRetriableFailure`, `tools.ts`) — would running
  `sync_retry` right now plausibly succeed? `acl-rejected`, `spawn-failed`,
  and `stale-git-state` are never retriable; `rate-limited` is retriable when
  the hub names the sliding `git_syncs_per_hour` limit. A `Retry after:` line
  is a fallback for older sentinels whose limit name was truncated. This is
  deliberately **not** a mirror of the
  self-clearing set: `non-fast-forward` and `other` can become retriable once
  their documented manual remediation is complete.

## The sentinel grammar

`.schist/last-sync-error` (constant `SYNC_ERROR_SENTINEL`) holds:

```
<ISO-8601 timestamp> push failed [<class>]: <detail>
```

produced by `formatPushFailure(outcome, prefix)` (`tools.ts:1102`), where
`detail = tailOutput(outcomeMessage(outcome))` — the combined
stdout+stderr of the spawned `schist sync push`/`pull` subprocess, truncated.
Read back by `readSyncErrorState` → `parseSyncErrorText` (splits the
timestamp) → `parseFailureClass` (`tools.ts:1132`, a bare regex on the
`[...]` bracket — it does **not** re-run classification, it trusts the
bracket literally) → `sanitizeSentinelContent` (maps non-ASCII to `?`, hard
caps total length at 500 characters on the **read** side, independent of the
write-side cap below).

**The class in the bracket is always correct** — `classifyPushFailure` runs
on the full untruncated text before any truncation happens. What truncation
can break is whether the *evidence* for that class survives into `detail`
for a later reader (a human, or `sync_status`) to see.

### `tailOutput`'s truncation rule (`tools.ts:1082`)

Keeps the **last** 500 characters, on the assumption git's own actionable
line prints last. Three exceptions, all hub/producer output that prints
*before* git's trailing wrapper, so a blind tail is exactly wrong for them:

- The hub's `REJECTED: rate limit exceeded (<limit>: ...)` line — the limit
  name identifies whether a retry can succeed even if `Retry after:` is absent
  or worded differently (#540).
- The hub's `Retry after: N seconds` line (`RETRY_WINDOW_RE`) — retained for
  older sentinels that may lack the limit name (#539).
- The specific transport producer line `classifyPushFailure` matched
  (`transportEvidenceLine`) — without it a long connect-time failure can
  show `[transport]` with a detail that proves nothing about why (#634).

- The hub's `remote: error: cannot lock ref` or `cannot update ref` line
  (`HUB_REF_ERROR_LINE_RE`), which git's advice about a leftover lock file
  would otherwise push out of the tail.

Each is preserved to **exactly one line**, never every matching
producer line — unbounded preservation is what would reopen the sentinel to
vault-filename steering (see next section). If you add another "evidence
that can print before the wrapper" case, follow this shape: one bounded,
anchored line, prepended with a leading `\n` (required — `formatPushFailure`
glues `detail` directly onto `"push failed [<class>]: "` with no separator,
so an unprefixed line lands mid-line and fails its own anchor on the next
read).

## Classification order in `classifyPushFailure`

In order, first match wins:

1. `outcome.timedOut` → `timeout`
2. spawn error with no `code`/`signal` → `spawn-failed`
3. `HUB_TRANSIENT_RE` (hub's own `ERROR:` line, "hub may be under load") → `transport`
4. The hub's `remote: ERROR: failed to diff` line → `other`. Inspect the hub before retrying.
5. `RATE_LIMIT_REJECTION_RE` (anchored on the hub's `REJECTED: rate limit
   exceeded (...)` line) → `rate-limited`
6. `non-fast-forward` / `fetch first` / `updates were rejected` (git's own
   hint block, only emitted for a stale ref), or the hub's ref having moved
   during the push → `non-fast-forward`
7. `isAclRejection` (`HUB_REFUSAL_RE` / `SHELL_REFUSAL_RE` / generic
   `"pre-receive hook declined"`) → `acl-rejected`, then any other failure of
   the hub to update a ref → `other`
8. `isTransportFailure` → `transport`
9. `STALE_STATE_PATTERNS` → `stale-git-state`
10. else → `other`

Rate-limit and hub-transient are tested **before** ACL because both arrive
wrapped in git's generic `(pre-receive hook declined)` line — testing the
generic ACL matcher first would report every rate-limited or hub-overloaded
push as a permanent ACL violation (this exact regression is #501/#535's
history). Non-fast-forward is tested before ACL for the same reason from the
other direction. This order is duplicated (not shared) between
`classifyPushFailure` (TS) and `classify_push_failure` (`cli/schist/sync.py`)
— see Parity below for how the two are kept honest.

## The write gate (#531/#533)

`blockWriteIfSyncDirty` (`tools.ts:570`) runs before every gated write tool.
It reads the CURRENT sentinel (if any) and asks "would writing now make
things worse?", not "did the last push fail?":

- No sentinel, or vault isn't a spoke → allow.
- Class is `transport`/`timeout` (self-clearing) **and** the sentinel is
  younger than `SCHIST_SYNC_OFFLINE_GRACE_MS` (default 24h, `0` disables the
  grace period entirely) → allow, but every gated write tool's response still
  carries `syncWarning` so the agent knows the note hasn't reached the hub
  yet.
- Everything else — including an unparseable sentinel, one with no `[class]`
  marker (pre-#501), or a self-clearing class past its grace period — blocks
  with `SYNC_DIRTY` and a per-class remedy from `syncDirtyRemedy`
  (`tools.ts:544`). This gate fails closed on anything it can't positively
  identify: a classifier bug here becomes real spoke/hub divergence, so it is
  never the optimistic party.

## Parity: why CLI and MCP each have their own copy

`cli/schist/sync.py`'s `_is_network_error`/`_TRANSPORT_PRODUCER_LINE_RE`
(`sync.py:729`, `:786`) mirror the MCP's `TRANSPORT_PATTERNS`/
`TRANSPORT_PRODUCER_LINE_RE` deliberately — the CLI classifies the **raw**
subprocess output before any "Detail:"-style wrapping is applied to it, so a
downstream consumer parsing the CLI's *printed* text (which the MCP does,
via a captured `schist sync push` invocation) needs the wrapping-tolerant
version. The two lists drifted repeatedly before `schema/transport-
classification-parity.json` existed (#594/#601/#604/#605/#606) — it's now the
single behavior corpus both `cli/tests/test_sync.py` and `mcp-server/tests/
transport-classification-parity.test.ts` assert against, including
`steer-*` cases (a vault filename can't forge a match) and `order-*` cases
(a matcher CAN fire on vault-controlled text, and only classification order
keeps the verdict right). Add new phrasings there, not independently to each
side.

**The overarching security rule**, referenced throughout the code as "anchor
on a producer-owned token at line start": every marker above is ordinary
enough English to appear in a vault filename, and the hub echoes offending
filepaths verbatim into its own rejection lines. Matching a bare substring
over combined output made the classifier steerable by anyone with vault
write (#535/#584/#601 are the incident history). Requiring the line to
*start* with a token only `ssh`/`curl`/`fatal`/`remote`/git itself can print
is what makes plain-English phrasings ("broken pipe", "connection reset")
safe to match at all. `remote` is a known, accepted exception to "safe" —
the hub echoes filepaths onto its own `remote:` lines, so ordering (ACL/rate
tested before transport) is the only thing keeping that one from being
forgeable; see `order-hub-acl-echoes-*` in the parity corpus.

## Pull-side: autostash (explicit pulls only)

Autostash is **opt-in**. `git_ops.rebase_onto_fetched(autostash=True)` runs
`git rebase --autostash` onto the fetched branch; only two callers ask for it:
`schist sync pull --autostash` and the MCP's `sync_retry
mode=pull-rebase-push` (`runSchistSync(..., autostash=true)`). Every implicit
pull runs `--no-autostash` and keeps refusing on a dirty tree, so neither a
user's `rebase.autoStash` config nor a background job can stash edits nobody
will hear about: `maybeSpokePull` (the `get_context` pre-read pull) skips
entirely while `git status --porcelain --untracked-files=no` is non-empty,
and `triggerSpokePush`'s recovery pull already refuses a dirty tree before
pulling.

After an exit-0 autostash pull, **a moved `refs/stash` is the failure
signal**: on success git applies the autostash without ever storing it, so a
new stash entry means the edits were not handed back -- whether re-applying
them conflicted or failed outright (a hook or another writer changed a
stashed path during the pull leaves no unmerged entries at all). The result
is the producer-owned `PULL_AUTOSTASH_CONFLICT_PREFIX`, naming the stash SHA.
Unmerged entries decide only whether to `reset --hard HEAD` so conflict
markers cannot be pushed, and the reset happens only when every path that
differs from HEAD is one the stash holds; otherwise the tree is left alone.
A writer that changes a stashed path between that check and the reset still
loses the change -- git cannot make the two atomic. `sync push` refuses to
stage while unmerged entries exist (`stage_scope_files`), and `sync_pull`
does not rebuild the index from such a tree.

The prefix is tested **before** any conflict matcher on both sides -- its
text says "conflicts", so `classify_pull_failure`'s `conflict` branch and the
MCP's `isRebaseConflict` would otherwise describe a completed rebase as an
aborted one. The MCP mirrors the string in `tools.ts`, pinned by a parity
test.

Interrupted explicit pulls: `sync_retry`'s 30s cap kills the process group,
so a slow autostash pull can die mid-rebase with the edits held in the rebase
state. The next sync's `cleanup_stale_git_state` hands them back: `rebase
--abort` re-applies them. When `--abort` cannot run (e.g. a stale
`index.lock`), its `rebase --quit` fallback stores them in the stash list
instead and leaves HEAD detached where the rebase stopped; the cleanup then
**fails the sync with a message naming the stash SHA**, the `git stash apply
<sha>` to run and the detached HEAD, printed last so it is what the push
sentinel and `sync_status` record. Note that git re-applies an autostash
without `--index`, so edits that were *staged* come back unstaged.

A successful `sync_retry mode=pull-rebase-push` on a dirty tree does not just
restore the edits: its push step runs `schist sync push`, which commits
everything pending in the spoke's scope -- so in-progress, in-scope edits are
**committed and pushed to the hub**. Commit or stash anything that is not
ready before calling it.

## Known gaps (as of 2026-09-22)

Filed as follow-ups on the work this doc describes — don't assume these are
fixed without checking issue state first:

- **#636**, **#637**, **#638** — closed. `syncDirtyRemedy` names the actual
  remedy for `spawn-failed`; `sync_status.last_sync_error.retriable` has test
  coverage for `acl-rejected` and the other non-rate-limited classes; the
  write gate's `timeout`-is-self-clearing path is regression-tested.
- **#642**, **#643** — addressed by this PR and will close on merge.
  `syncDirtyRemedy` now has an explicit
  `stale-git-state` case naming manual git resolution (`git rebase --abort`
  etc.) instead of falling to the generic "run `sync_retry`" default —
  note that this sentinel only exists once `triggerSpokePush`'s own
  automatic `--force` retry (gated on `hasStaleGitOperation`, `tools.ts:1251`)
  already ran and failed, so "just force-push" was never actually available
  as a remedy by the time this class surfaces. `isRetriableFailure` now
  returns `false` for both `spawn-failed` and `stale-git-state`, since
  `sync_retry` is structurally unable to fix either by itself.

## File map

| Concern | TypeScript (`mcp-server/src/`) | Python (`cli/schist/`) |
|---|---|---|
| Transport markers | `TRANSPORT_PATTERNS`, `TRANSPORT_PRODUCER_LINE_RE` (`tools.ts:852`) | `_NETWORK_ERROR_MARKERS`, `_TRANSPORT_PRODUCER_LINE_RE` (`sync.py:729`) |
| Classification | `classifyPushFailure` (`tools.ts:1005`) | `classify_push_failure` (`sync.py:938`) |
| Sentinel render/parse | `formatPushFailure` / `parseFailureClass` (`tools.ts:1102`, `:1132`) | inline in `sync_push`/`sync_pull` |
| Retriability | `isRetriableFailure` (`tools.ts:1543`) | n/a (CLI doesn't gate writes) |
| Write gate | `blockWriteIfSyncDirty` (`tools.ts:570`) | n/a |
| Shared behavior corpus | `schema/transport-classification-parity.json`, consumed by `mcp-server/tests/transport-classification-parity.test.ts` and `cli/tests/test_sync.py` | |
