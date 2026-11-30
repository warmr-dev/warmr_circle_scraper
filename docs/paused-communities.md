# Pausing community reads

Set a connection's priority to `paused` in its community card to exclude its
host from scheduled session scans, public harvest selection and feed polling.
The watcher checks the pause when selecting due work, even if the host already
has a saved session, a membership or an existing watch row. A watch-list refresh
does not override an operator pause.

Stored sessions, posts, leads and feed watermarks are retained. Set the priority
back to normal, low or VIP to resume scheduled reads. A request already in flight
may finish; an explicit manual read is separate from scheduled selection.

A paused host whose session is dead (`session_expired`, or the watcher last
saw `unauthorized` or a redirect to `/users/sign_out`) is included in the
automatic `refresh-session` sweep. A success there sets the priority back to
`normal`, because the pause was the dead session. A paused host whose session
is still fine is not refreshed and is not unpaused unless you pass
`--include-paused` (refresh only) or `--host`. Notes containing `[keep paused]`
stay paused after a success either way. See `docs/joining.md`.

No schema migration, historical reclassification or post replay is required.
