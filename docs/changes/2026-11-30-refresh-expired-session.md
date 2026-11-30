# 2026-11-30 — Refresh an expired Circle session for a community we already joined

There was no path that signed an already-joined community back in. The login
walk lived only inside the join bot, so a `session_expired` connection waited
for someone to paste cookies. This adds `circle-leads refresh-session`.

The sweep takes hosts whose session is dead, including a host paused only
because of that death, at most two per run. The join timer runs it after the
join. A failure cools that host for six hours. Turnstile and a non-Circle
sign-in page stop once and show on Attention. `*.circle.so` uses only the
central session already in the droplet browser; a full re-login there is not
attempted, because it ends the bot's other central sessions.

A new session is checked with Circle before it replaces the stored one. A 401
keeps the old row. Otherwise the cookies are stored under the connection host,
the watch row is put back on cookie mode, a dead-session pause returns to
`normal`, and a scan is queued.

No schema change. This change does not write to the production database and
it does not deploy. It does not clear `settings.community_intake_state`.

## Known data issue, not changed here

Connection 28, `community.freelancemvp.com`, has `community_id` 9301
(`mvp.circle.so`) instead of 14361. Account selection matches
`communities.host` to the connection host and does not follow that id, so the
wrong link does not choose an account. Nothing in this change updates
`community_id`. Fixing the link is a separate production write and needs its
own approval.

## Deploy

Manual, after review and merge. Do not deploy from this pull request.

```sh
deploy/droplet/deploy_release.sh <sha>
```

The unit file changes, so the release script's `daemon-reload` is what picks
up `warmr-join-run.sh`. The timer is not enabled by the deploy. Credentials
for a host that is not account 4 go in `/etc/warmr/warmr-join.env`
(`CIRCLE_EMAIL__<slug>` and `CIRCLE_PASSWORD__<slug>`, both, mode `root:warmr
640`). The dashboard on Vercel needs the same commit so Attention shows
refresh-session stops. No migration.

## Delivery

- Local: implemented and unit-tested in the task worktree.
- Committed: this branch.
- PR: opened for review. Not merged.
- Merged: no.
- Deployed/Applied: no. Droplet and Vercel are unchanged. No production database write.
- Live verified: no.
- Workspace closed: no.
