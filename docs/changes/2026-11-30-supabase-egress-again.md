# 2026-11-30 — Cut the Supabase reads that were still left

PR #76 brought daily egress from about 215–250 MB to about 140–150 MB.
That is still about 4.5 GB in a month on the free plan (5 GB). A two-snapshot
read of `pg_stat_statements` on 2026-11-30 showed the remaining traffic: the
3.8 KB requirements override fetched on every worker pass, `recent_ids` on
every due watch row, and an 11-column re-read at the end of every check.
Near-duplicate detection still returned every simhash in the community
(936 calls, 1.64 million rows since 2026-09-02).

The requirements blob is cached in the process for five minutes
(`REQUIREMENTS_CACHE_TTL`, default 300, `0` off). A write in that process
drops the cache. The watcher keeps `recent_ids` in memory and does not
select it on the batch. Finishing a check re-reads mode, tier, the error
counter, host and community id, so a join during the request is still what
gets scheduled. Simhash candidates share a band, so a pair inside the
Hamming threshold is still found and the rest of the community is not
downloaded. The empty job-queue poll and the attention settings read no
longer name columns they do not use. `community_intake_state` is not read
by attention and is not cleared.

No schema change, no production data change, no deploy in this change.
The per-change byte estimate and the statements to watch after a deploy are
in `docs/supabase-egress.md`.

- Local: implemented and unit-tested in the task worktree.
- Committed: this branch.
- PR: opened for review. Not merged.
- Merged: no.
- Deployed/Applied: no. Droplet and Vercel are unchanged.
- Live verified: no. `pg_stat_statements` was read only to size the queries.
- Workspace closed: no.
