# Supabase egress

The database is small (about 200 MB). The free-plan quota is spent by reading
the same rows again: the watcher, the worker and the maintenance units on the
droplet, and the dashboard on Vercel, all talk to Postgres through the
Supavisor transaction pooler (port 6543). `pg_stat_statements` on project
`qxpewmsujqtbwhpddlti` was last reset on 2026-09-02. The numbers below were
measured on 2026-11-27.

Supabase's Fair Use Policy starts applying on 2026-12-27. The aim is a month
that projects under 5 GB, with 5.5 GB as the hard ceiling.

## What was expensive

Payload sizes are `pg_column_size` averages. With prepared statements off,
every execution also sends a RowDescription (column names and types). That
header is small on a one-column read and large on a 40-column communities row,
which is why a "one row" lookup dominated the bill.

Today's watch list, from `watch_state` (median gap between `last_checked_at`
and `next_check_at`):

| Who | Rows | Interval | Checks/day |
|---|---:|---:|---:|
| Public, fast tier | 34 | 120 s | 24,480 |
| Joined, no stored session, fast | 16 | 120 s | 11,520 |
| Stored session, fast | 56 | ~120 s | 40,320 |
| Public, slow tier | 128 | ~15 min | 12,400 |
| Off | 159 | 1 day | 160 |

About 89,000 checks a day if that schedule holds. The 85-day statement stats
average closer to 20,000 finishes a day, because the list was smaller for most
of that window. December will be billed at the current schedule, not the
average.

## 2026-11-30 — the reads that were still left

`pg_stat_statements` was sampled twice, at 11:57 and 12:01 UTC, and the call
deltas were scaled to a day. Queries whose counts did not move in that window
are the old shapes from before 2026-11-27; they are not in the current bill.
Payload sizes are `octet_length` / `pg_column_size` on the live rows. A
response also carries a RowDescription (column names and types) because
prepared statements stay off, so a narrow query is charged for its header as
well as its values. These are estimates, not the Usage chart.

What was still moving, and what this change does to it:

| Read | Measured rate | About | Change | Saved |
|---|---:|---:|---|---:|
| `settings.value` for `requirements_override` (3.8 KB) | ~15,000/day of the 27,000 `get_setting` calls | 57 MB | Cached in the process for 5 minutes (`REQUIREMENTS_CACHE_TTL`, seconds; `0` turns it off). A write in the same process drops the entry. The worker was reading it every empty-queue pass (~5 s); maintenance reads it once a minute. | ~53 MB |
| `due_states` including `recent_ids` | ~34,000 rows/day | 12 MB of the JSON watermark (active rows are a few hundred bytes; the table average is 159) | The watcher keeps the list in memory. The batch query no longer selects it. A cold cache loads that one column for the due ids; the next pass does not. | ~12 MB |
| Finish re-read of `watch_state` | ~34,000/day, 11 columns | ~22 MB with the header | Re-reads mode, tier, the error counter, host and community id, so a join during the HTTP call is still what gets scheduled. The watermark and the counters only this process writes stay on the batch dict. | ~12 MB |
| `posts.id, posts.simhash` for the whole community | 936 calls, 1.64M rows since 2026-09-02 (~10/day, ~70 KB each, ~0.7 MB/day) | Grows with the table | Hamming check is unchanged. The query keeps rows that share an 8-bit band (distance ≤ 7, the long-text threshold of 6) or a 4-bit band (distance ≤ 15, the short-text threshold of 12). A pair inside the threshold always shares one band. | ~0.6 MB now; the per-call cost stops tracking the post count |
| Empty `scan_jobs` poll | ~12,000/day, almost no rows | ~6 MB of header, including `detail` and `result` | The claim selects id, kind, host, priority and attempts. | ~2 MB |
| Attention `SELECT settings` | Once a minute while the dashboard tab is visible, plus the badge | 3.8 KB requirements + 7.8 KB `community_intake_state` on every evaluation | The rules read heartbeats, runtimes and the stage stamps. Those keys are selected. The intake cursor is not read and is not cleared. | Up to ~6 MB if a tab stays open all day |
| Watcher drain `session.get(settings)` | ~10,000/day | ~1 MB | The resend flag is a key. The value is not selected. | ~1 MB |

Added up, that is on the order of **80 MB/day** off the 140–150 MB/day run rate, which puts the estimate near **60 MB/day**. The low end (payload only, dashboard closed, simhash at today's call rate) is a bit under; the header on the queries that remain, and a dashboard left open, sit a bit over. Check the Usage chart a day after deploy. No schema change and no production data change are part of this. `community_intake_state` is left as it is.

`load_effective_requirements` is the call the worker, the watcher and both maintenance units already make. The cache sits under it, so a dashboard edit reaches them within five minutes. The watcher already reloaded on that same interval.

## What the code does about it

- **Finish a check without the wide columns.** `_finish` used to
  `session.get` the whole `watch_state` row (the `recent_ids` watermark is
  most of those bytes, and the RowDescription named every column). It now
  re-reads only the columns the decision needs — mode, tier, counters,
  timestamps — so a join or a tier change made after the batch was loaded is
  still what gets scheduled. `recent_ids` is selected only when this check
  has ids to append. Statuses, error counters and the backoff formula are
  unchanged.
- **Membership is one column.** A quiet check used to load the whole
  communities row to see `join_status`. It now selects that column, then the
  replay-session id if needed.
- **Public fast tier is 5 minutes, members stay at 2.** A community we have
  not joined and have no session for waits `anon_fast_interval` (default 300
  seconds) between successful checks. Members (joined, or a stored session)
  stay on `--fast-interval` (120 seconds). The slow tier stays at 15 minutes.
  Error backoff is the same formula as before. On today's list that is about
  15,000 fewer public checks a day. A new public post is noticed in about
  five minutes instead of two. Member feeds are unchanged, and the watcher's
  Circle budget (40 requests/minute) has more room for them.

  Override, first match wins, values under 30 seconds are ignored:

  1. Database setting `watch_anon_fast_interval` (read every 5 minutes, no
     restart).
  2. Environment `WATCH_ANON_FAST_INTERVAL` (read at start and on that same
     5-minute reload; a change in `/etc/warmr/warmr.env` needs a restart of
     `warmr-watcher`).
  3. `circle-leads watch --anon-fast-interval SECONDS` pins the value for
     that process and ignores the setting and the env.
  4. Default 300.

  If a week of the usage chart still annualizes above 5 GB, set the database
  key to `600` or `900`. That only slows public communities.
- **Cookie blobs are cached for 10 minutes** in the watcher process
  (`WATCH_COOKIE_CACHE_TTL`, seconds, default 600, `0` turns it off). The
  average blob is about 2 KB and a member check used to download it every
  cycle. `store_session` drops that host's entry. A feed that refuses the
  cached cookies re-reads the row before anyone is told the session died, so
  a paste on the dashboard is not reported dead for the whole TTL. Scans use
  `load_cookies_strict` and do not use the cache.
- **Heartbeat writes do not read the old value.** `set_setting` is an UPDATE,
  then an INSERT only when the key is new. The runtime snapshots are about
  1 KB and were downloaded on every beat.
- **Harvest catalogue** loads the eight columns `_community_hosts` uses, not
  the descriptions and ICP notes.
- **A repeated post** is found by its hash. The post body and the
  classification audit stay off that SELECT until the text actually changed.
- **`due_states` and the half-hourly watch-list repair** no longer load
  columns they do not read.
- **Connections are recycled every 30 minutes** instead of every 5
  (`pool_recycle=1800`), with `pool_pre_ping` still on. Each recycle is a new
  Supavisor login. This is a small part of the byte total; it cuts connection
  churn. A connection the pooler has already closed is dropped on the next
  checkout, not reused.
- **The first watch-list sync no longer waits out the machine's uptime.**
  The timer compared `time.monotonic()` to zero, so a host that had been up
  for less than 30 minutes skipped the startup sync. The first pass always
  syncs now.

## Prepared statements stay off

Port 6543 is Supavisor in transaction mode. The server connection is handed
back at the end of each transaction, so a named prepared statement created by
psycopg does not exist on the next one (`prepared statement does not exist`).
`prepare_threshold` remains `None` for any `*.pooler.supabase.com` host or
port 6543. Session mode (port 5432) would allow them and would also bring back
the 15-connection cap this pool was built to avoid. The RowDescription cost
is cut by selecting fewer columns, which is the part that shows up as egress.

## Check after a deploy

Do this a day later, not in the same minute. `pg_stat_statements` is a
cumulative counter since 2026-09-02, so compare a delta, not the lifetime
total. Snapshot before and after:

```sql
SELECT calls, rows,
       left(regexp_replace(query, '\s+', ' ', 'g'), 160) AS q
FROM pg_stat_statements
WHERE query ILIKE '%watch_state%'
   OR query ILIKE '%FROM communities%'
   OR query ILIKE '%replay_sessions%'
   OR query ILIKE '%FROM settings%'
ORDER BY calls DESC
LIMIT 30;
```

What should slow down:

- `SELECT settings.value` for the requirements key falls from several times a
  minute per process to about once per five minutes. The watcher drain no
  longer runs `SELECT settings.key, settings.value, settings.updated_at`;
  the resend flag names `settings.key` only.
- `due_states` no longer names `recent_ids`. A one-column
  `SELECT watch_state.id, watch_state.recent_ids WHERE id IN (…)` runs for
  ids this process has not seen yet, then stops.
- The finish `SELECT` names `mode`, `tier`, `consecutive_errors`, `host` and
  `community_id`. It does not name `posts_seen`, `leads_found`, `last_post_id`
  or `recent_ids` when the batch already carried them.
- `SELECT posts.id, posts.simhash` grows by the rows that share a band, not
  by every earlier post in the community.
- `SELECT scan_jobs.id, scan_jobs.kind, …` on an empty queue does not name
  `detail` or `result`.
- `SELECT watch_state.id AS watch_state_id, ...` (the full ORM load) stays
  flat. It already stopped after the 2026-11-27 change.
- `SELECT communities.id, communities.slug, ... WHERE communities.id = $1`
  (the full row in `_is_member`) stops increasing. The replacement selects
  `communities.join_status`.
- `SELECT replay_sessions....encrypted_cookies` for a given host falls from
  about once per two minutes to about once per ten minutes.
- `SELECT settings.key, settings.value, ...` no longer runs once per
  heartbeat write. Heartbeats are `UPDATE settings` only.

In the Supabase Usage dashboard, daily egress times 30 should sit under
5 GB. After the 2026-11-27 change the chart was about 140–150 MB/day.
The 2026-11-30 estimate takes that to about 60 MB/day (see the table above).
The chart is the number that matters. No schema change and no production
data change are part of this.

## Deploy and roll back

The droplet does not git-pull. `deploy/droplet/deploy_release.sh` archives
the commit, unpacks it under `/opt/warmr/releases/<sha>`, builds that
release's venv, runs `circle-leads check-schema` with `/etc/warmr/warmr.env`,
points `/opt/warmr/current` and `/opt/warmr/watcher` at it, and restarts
`warmr-worker`, `warmr-watcher`, `warmr-recovery` and `warmr-communities`.
It does not restart `warmr-browser` and does not enable `warmr-join.timer`.
The next join run picks up `/opt/warmr/current` on its own. Nothing here
needs a new env var. Leave `WATCH_ANON_FAST_INTERVAL` unset to keep 300
seconds, and leave `REQUIREMENTS_CACHE_TTL` unset to keep the five-minute
requirements cache. Do not pass `--force` to community intake; this change
does not touch that command or `settings.community_intake_state`.

From a checkout that can SSH to the droplet, after this is on `main`:

```sh
CIRCLE_DEPLOY_HOST=root@157.230.181.187 \
CIRCLE_DEPLOY_SSH_IDENTITY="$HOME/.ssh/id_ed25519_warmr_ops" \
  deploy/droplet/deploy_release.sh <sha-on-main>
```

Use the SSH host and key you already use if those differ (`warmr-1` and
`~/.ssh/warmr_droplet` are the older names for the same script). The script
is the deploy. Roll back by running it again with the previous release sha:
the old tree is still in `/opt/warmr/releases/<previous>`, and the same four
units restart onto it. A `watch_anon_fast_interval` row, if you added one,
is ignored by the old code. The dashboard on Vercel follows `main` through
its existing Git integration; do not `vercel deploy --prod` from a local
tree.
