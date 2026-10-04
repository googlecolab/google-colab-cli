# Controller storage investigation evidence

Date: 2026-10-04. All fault injection used disposable local databases. Existing
user state and the earlier investigation directories were left untouched.

## Lock-loss hypothesis and falsification

The branch-point `StatePaths.ensure()` opens and closes the database through
`os.open`/`os.close`. SQLite separately owns its connection and process-wide
POSIX locks. The branch point also creates short-lived metadata connections.
[SQLite documents this descriptor-close hazard](https://sqlite.org/howtocorrupt.html#posix_advisory_locks_canceled_by_a_separate_thread_doing_close).
The code inspection identifies a mechanism; by itself it does not prove that
it caused every earlier incident.

An independent subprocess experiment used the project's SQLite 3.50.4:

1. Create a WAL database, insert one row, commit, and retain the connection.
2. Open and close the same database through `os.open`/`os.close`.
3. In a fresh process, switch `PRAGMA journal_mode=DELETE` and close SQLite.
4. Insert and commit a second row through the retained connection.
5. Query from both that writer and a fresh process.

Observed: the external mode change succeeded; the WAL pathname disappeared;
the writer reported two rows after commit, while the fresh process reported
one. This reproduces an apparently successful invisible commit independently
of the CLI. A weaker experiment using only an external SELECT did **not**
delete the WAL or lose a row. The hazard does not occur for every reader.
SQLite documents additional defenses beginning in 3.51.0; this observation is
specific to the tested runtime and sequence, not a claim about all versions.

## Prevention and failure containment

`test_directory_setup_never_opens_active_database` checks that directory setup
never opens the database, and profile tests verify one connection/lock.
`test_directory_setup_preserves_sqlite_lock_against_external_mode_change`
tries the same external mode switch after current directory setup: the fresh
process receives `database is locked`, the next session write is visible after
verified owner close, and integrity is clean.

A separate fault deliberately unlinks the live WAL. The next storage operation
fails with `STORAGE_FAILED` instead of accepting a write, records the external
failure marker, and allocation stays blocked across restart. This is a
containment check, not permission to salvage or repair existing user state.

## Additional findings and verification

- Closing an allocation client's real socket while assign is gated does not
  cancel allocation. A concurrent same-name ensure returns the same endpoint
  and there is exactly one assign call.
- A blocked artifact copy permits another storage operation and prevents prune
  from deleting its pinned execution.
- Shutdown tests cover persistence failure, broken replies, and a live original
  process whose socket is absent. Linux pidfds distinguish exit from unlinking.
- Malformed private Pydantic input could expose its credential payload; generic
  private-response errors now suppress that payload. `edit` now aborts on a
  transport failure instead of treating it as a missing file.
- Missing state previously appeared as a healthy empty SQLite copy. A not-found
  regression now prevents creating that misleading database.
- Original evidence hashes are retained during offline recovery. Native salvage
  rebuilds only a quarantine; surviving rows can be exported without promotion.

The eight-process stress run retained 40 execution records across restart and
reported no idempotency replay with integrity `ok`. Live two-CPU validation
verified a 230,000,000-byte upload's size and SHA-256, concurrent execution,
and endpoint cleanup against unusable local paths. Initial single-body uploads
failed with HTTP 500; the bounded Contents protocol succeeded after a live
protocol probe. Every endpoint created during these probes was released and
complete remote listing was empty at successful cleanup. The later credential
refresh failure prevented a new listing observation; no subsequent live
allocations were made.

Full counts, package checks, timing observations, and limitations are in
[testing notes](../../docs/testing.md#controller-storage-repair-verification-2026-10-0304).
