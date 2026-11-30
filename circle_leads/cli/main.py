"""Command-line interface."""

from __future__ import annotations

import logging
import os
import sys
import threading
from pathlib import Path

import click

from circle_leads.config.settings import (
    load_dotenv,
    load_community_permissions,
    load_requirements,
)
from circle_leads.discovery.finder import rank_extracted, rank_from_html
from circle_leads.discovery.web_search import discover_by_search
from circle_leads.discovery.persist import new_since, persist_finds
from circle_leads.scraper.member_feed import (
    MemberFeedClient, SessionExpired, fetch_space_posts,
)
from circle_leads.discovery.discover_communities import (
    communities_from_urls,
    dedupe,
    extract_from_text,
    load_from_file,
)
from circle_leads.export.community_intake import (
    load_community_intake_config,
    push_monitored_communities,
)
from circle_leads.export.exporters import query_leads, to_csv, to_json
from circle_leads.export.vini_ingest import (
    load_vini_ingest_config,
    push_leads_by_ids,
    push_unsynced_leads,
)
from circle_leads.pipeline import (
    classify_icp_pending,
    classify_pending,
    discover,
    enrich_pending,
    ingest_community,
)
from circle_leads.storage.database import Database, purge_community, purge_expired
from circle_leads.storage.models import Community, Lead, Post
from circle_leads.triage.pipeline import triage_text
from sqlalchemy import select

DEFAULT_PERMISSIONS_DIR = "circle_leads/config/communities"


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--db", "db_url", default=None, help="Database URL (default: SQLite).")
@click.option("--config", "config_path", default=None, help="requirements.yaml path.")
@click.option("-v", "--verbose", is_flag=True, help="Verbose logging.")
@click.pass_context
def cli(ctx, db_url, config_path, verbose):
    """Consent-first hiring-lead discovery across authorized Circle communities."""
    load_dotenv()  # pick up EXA_API_KEY, ANTHROPIC_API_KEY, DASHBOARD_* from .env
    _setup_logging(verbose)
    ctx.ensure_object(dict)
    # Same fallback circle_leads/web/app.py already uses -- lets CIRCLE_LEADS_DB
    # in the environment/.env be the default target without needing --db on
    # every single command.
    ctx.obj["db"] = Database(db_url or os.environ.get("CIRCLE_LEADS_DB") or None)
    ctx.obj["requirements"] = load_requirements(config_path)


# --- Discovery --------------------------------------------------------------


@cli.command("discover")
@click.option("--from-file", "from_file", type=click.Path(exists=True),
              help="File of community URLs (one per line, or CSV).")
@click.option("--from-html", "from_html", type=click.Path(exists=True),
              help="Saved public page to extract Circle links from.")
@click.option("--url", "urls", multiple=True, help="A community URL. Repeatable.")
@click.option("--no-validate", is_flag=True, help="Skip public landing-page checks.")
@click.option("--allow-custom-domains", is_flag=True,
              help="Accept communities on their own domain; the platform check "
                   "decides if they are really Circle.")
@click.pass_context
def discover_cmd(ctx, from_file, from_html, urls, no_validate, allow_custom_domains):
    """Record candidate communities from user-provided or public sources."""
    found = []
    if from_file:
        found += load_from_file(from_file, allow_custom_domains=allow_custom_domains)
    if from_html:
        found += extract_from_text(
            Path(from_html).read_text(encoding="utf-8", errors="ignore"),
            source=f"html:{Path(from_html).name}",
            allow_custom_domains=allow_custom_domains,
        )
    if urls:
        # Not extract_from_text: these are hosts the operator typed, not prose
        # to mine, so a bare custom domain is taken at face value.
        found += communities_from_urls(
            urls, source="cli", allow_custom_domains=allow_custom_domains
        )

    if not found:
        raise click.UsageError(
            "No communities supplied. Use --from-file, --from-html, or --url."
        )

    found = dedupe(found)
    recorded = discover(ctx.obj["db"], found, validate=not no_validate)
    click.echo(f"Recorded {len(recorded)} community/communities.")
    click.echo(
        "\nDiscovery records public metadata only. It does not authorize "
        "ingestion.\nObtain operator approval, then create a permission file "
        f"in {DEFAULT_PERMISSIONS_DIR}/."
    )


@cli.command("find")
@click.option("--from-html", "from_html", type=click.Path(exists=True),
              help="A saved public page (Circle Discover, a directory, search results).")
@click.option("--url", "urls", multiple=True, help="A community URL to score. Repeatable.")
@click.option("--free-only", is_flag=True, help="Only show communities marked free.")
@click.option("--min-score", type=int, default=0, show_default=True)
@click.option("--limit", type=int, default=30, show_default=True)
@click.option("--allow-custom-domains", is_flag=True,
              help="Accept communities on their own domain; the platform check "
                   "decides if they are really Circle.")
@click.pass_context
def find_cmd(ctx, from_html, urls, free_only, min_score, limit, allow_custom_domains):
    """Rank candidate communities to join, by likely hiring activity.

    Reads public listing pages only. It never joins anything -- the output is a
    shortlist with a join URL and a reason for each, so you click Join on the
    good ones yourself.
    """
    ranked = []
    if from_html:
        ranked += rank_from_html(
            Path(from_html).read_text(encoding="utf-8", errors="ignore"),
            source=Path(from_html).name,
        )
    if urls:
        ranked += rank_extracted(
            communities_from_urls(
                urls, source="cli", allow_custom_domains=allow_custom_domains
            )
        )

    if not ranked:
        raise click.UsageError(
            "Nothing to rank. Save a public page and pass --from-html, or pass --url.\n"
            "Circle's directory is at https://discover.circle.so/ -- save it from your browser."
        )

    if free_only:
        ranked = [c for c in ranked if c.is_free]
    ranked = [c for c in ranked if c.score >= min_score][:limit]

    if not ranked:
        click.echo("No communities matched. Try without --free-only or a lower --min-score.")
        return

    click.echo(f"\n{'TIER':<14}{'SCORE':>5}  {'FREE':<5} COMMUNITY")
    click.echo("-" * 72)
    for c in ranked:
        click.echo(f"{c.tier:<14}{c.score:>5}  {'yes' if c.is_free else 'no':<5} {(c.name or c.slug)[:34]}")
        pos = [r for r in c.reasons[:5] if not r.startswith("not:")]
        if pos:
            click.echo(f"{'':19}why: {', '.join(pos)}")
        click.echo(f"{'':19}join: {c.join_url}")
    click.echo("-" * 72)
    click.echo(
        f"\n{len(ranked)} candidate(s). Open the join URLs and join the ones that "
        "fit -- as yourself, one click each.\nThen read them and paste posts into "
        "`circle-leads triage`."
    )



@cli.command("resolve-cards")
@click.option("--limit", type=int, default=50, show_default=True,
              help="Cards to read this run (0 = all).")
@click.option("--pause", type=float, default=1.0, show_default=True,
              help="Seconds between cards.")
@click.pass_context
def resolve_cards_cmd(ctx, limit, pause):
    """Give Discover cards (discover.circle.so/products/...) their community's address.

    The worker runs this every join-type pass (50 cards); this is the same
    step by hand. Plain HTTP, no browser. See
    circle_leads/discovery/directory_cards.py.
    """
    from circle_leads.discovery.directory_cards import resolve_directory_cards

    stats = resolve_directory_cards(ctx.obj["db"], limit=limit or None, pause=pause)
    click.echo(", ".join(f"{k} {v}" for k, v in stats.items()))
    return stats


@cli.command("discover-directory")
@click.option("--incremental", is_flag=True,
              help="Skip listings already synced since the last run (by directory id).")
@click.option("--no-resolve-join-urls", is_flag=True,
              help="Skip resolving each listing's real join URL (faster, but "
                   "leaves platform/join_type undetected until a later pass).")
@click.option("--min-score", type=int, default=0, show_default=True)
@click.option("--recheck-unresolved", is_flag=True,
              help="Instead of a full crawl, re-visit existing platform='discover' "
                   "rows (a listing whose join-anchor lookup failed before) and "
                   "update url/platform/join_type where a real host is now found.")
@click.option("--limit", "recheck_limit", type=int, default=None,
              help="With --recheck-unresolved: max rows to re-visit this run.")
@click.pass_context
def discover_directory_cmd(ctx, incremental, no_resolve_join_urls, min_score,
                           recheck_unresolved, recheck_limit):
    """Bulk-crawl Circle's own discovery marketplace (discover.circle.so).

    This is a floor, not the whole platform: the directory lists communities
    whose owner opted into Circle's marketplace (~2,095 total, confirmed live),
    a fraction of the platform overall. Requires a real browser -- Cloudflare
    challenges plain HTTP requests to discover.circle.so; see
    circle_leads/discovery/circle_directory.py.

    \b
      circle-leads discover-directory
      circle-leads discover-directory --incremental
      circle-leads discover-directory --recheck-unresolved --limit 200
    """
    from circle_leads.discovery.circle_directory import (
        crawl_directory, persist_crawl_result, recheck_unresolved_join_urls,
    )

    if recheck_unresolved:
        click.echo("Re-visiting unresolved discover.circle.so listings...", err=True)
        stats = recheck_unresolved_join_urls(ctx.obj["db"], limit=recheck_limit)
        click.echo(
            f"Rechecked {stats['total']}: {stats['resolved']} resolved, "
            f"{stats['still_unresolved']} still unresolved, {stats['errors']} error(s)."
        )
        # Returned, not just printed: the worker's "discover_directory" job runs
        # this same callback through ctx.invoke and stores what it returns.
        return {
            "detail": f"rechecked {stats['total']}, {stats['resolved']} resolved",
            **stats,
        }

    click.echo("Crawling discover.circle.so (needs a browser; this can take a while)...", err=True)
    result = crawl_directory(resolve_join_urls=not no_resolve_join_urls)
    for err in result.errors:
        click.echo(f"warning: {err}", err=True)

    listings = result.listings
    if incremental:
        with ctx.obj["db"].session() as s:
            known_ids = {
                row[0] for row in s.execute(
                    select(Community.external_directory_id).where(
                        Community.external_directory_id.is_not(None)
                    )
                ).all()
            }
        listings = [l for l in listings if str(l.external_id) not in known_ids]
        result.listings = listings

    persisted = persist_crawl_result(ctx.obj["db"], result, min_score=min_score)
    click.echo(
        f"Directory crawl: {len(result.goals)} goal(s), {len(listings)} listing(s) "
        f"processed -- {persisted.new_count} new, {len(persisted.updated)} updated, "
        f"{persisted.unchanged} unchanged."
    )
    return {
        "detail": f"{len(listings)} listing(s), {persisted.new_count} new",
        "listings": len(listings),
        "new": persisted.new_count,
        "updated": len(persisted.updated),
        "unchanged": persisted.unchanged,
        "errors": len(result.errors),
    }


@cli.command("enrich")
@click.option("--limit", type=int, default=None,
              help="Max communities to visit this run (default: one batch).")
@click.option("--workers", type=int, default=None,
              help="Concurrent fetches; capped at 4 whatever you pass here.")
@click.pass_context
def enrich_cmd(ctx, limit, workers):
    """Fetch the missing name/description for communities that have neither.

    Most of the database is a URL and nothing else, and every stage downstream
    reads a blank row as a rejected one -- a community with text is ~16% likely
    to be ICP-fit, one without is 0%. This walks the backlog oldest-first on its
    own cursor (circle_leads/pipeline.py::enrich_pending), so it reaches rows
    the harvest's top-150 read window never gets to. Re-run it until it reports
    the end of the backlog; that means every row has been walked once.
    """
    from circle_leads.pipeline import ENRICH_DEFAULT_WORKERS

    stats = enrich_pending(
        ctx.obj["db"],
        limit=limit,
        max_workers=ENRICH_DEFAULT_WORKERS if workers is None else workers,
    )
    click.echo(
        f"Visited {stats['visited']}: {stats['named']} named, "
        f"{stats['described']} described, {stats['boilerplate_rejected']} "
        f"boilerplate rejected, {stats['nothing_found']} still empty "
        f"(cursor now {stats['cursor']})."
    )
    if stats["wrapped"]:
        click.echo("End of the backlog -- the next run starts over from the oldest row.")
    return {
        "detail": f"visited {stats['visited']}, named {stats['named']}, "
                  f"described {stats['described']}",
        **stats,
    }


@cli.command("filter-relevant")
@click.option("--use-llm", is_flag=True, help="Escalate ambiguous communities to an LLM.")
@click.option("--limit", type=int, default=None, help="Max communities to score.")
@click.option("--recheck", is_flag=True, help="Re-score every community, not just unchecked ones.")
@click.option("--trust-llm-flags", is_flag=True,
              help="Let an LLM-decided fit set icp_flag, i.e. enter the auto-join "
                   "queue. Off by default -- those rows are recorded for review "
                   "instead (icp_reasons contains 'llm_fit_needs_review').")
@click.pass_context
def filter_relevant_cmd(ctx, use_llm, limit, recheck, trust_llm_flags):
    """Score discovered communities for fit against the software-dev ICP.

    Gates auto-join (circle_leads/join/): only icp_flag=True communities are
    ever queued to join. See circle_leads/classifier/icp_relevance.py.

    An LLM-decided fit does not flag unless --trust-llm-flags is given: icp_flag
    is the only thing between a classifier verdict and a browser opening on the
    user's real Circle account, so promoting a model's opinion is a human's
    call, typed on purpose.
    """
    stats = classify_icp_pending(
        ctx.obj["db"], ctx.obj["requirements"], use_llm=use_llm, limit=limit,
        recheck=recheck, trust_llm_flags=trust_llm_flags,
    )
    click.echo(
        f"Checked {stats['checked']}: {stats['flagged']} flagged as ICP-fit, "
        f"{stats['not_flagged']} not."
    )


@cli.command("classify-join-types")
@click.option("--limit", type=int, default=None, help="Max communities to check this run.")
@click.option("--recheck", is_flag=True,
              help="Re-check every community, not just never-checked ones "
                   "(e.g. to backfill join_type_detail onto already-classified rows).")
@click.pass_context
def classify_join_types_cmd(ctx, limit, recheck):
    """Backfill join_type for communities that never got a live check.

    One HTTP GET per host, no browser -- see
    circle_leads/discovery/join_type.py::classify_join_type_pending. Only rows
    with join_type_checked_at IS NULL are touched by default; the automatic
    harvest loop already refreshes join_type for communities it reads
    regularly. --recheck touches everything -- expensive on the full backlog
    (one live request per row), so scope it with --limit or filter upstream.
    """
    from circle_leads.discovery.join_type import classify_join_type_pending

    stats = classify_join_type_pending(ctx.obj["db"], limit=limit, recheck=recheck)
    breakdown = ", ".join(f"{k}={v}" for k, v in stats.items() if k != "checked")
    click.echo(f"Checked {stats['checked']}: {breakdown}")


@cli.command("join-queue")
@click.option("--limit", type=int, default=25, show_default=True)
@click.pass_context
def join_queue_cmd(ctx, limit):
    """Read-only preview of communities queued for auto-join (circle_leads/join/).

    Gate: icp_flag=True AND platform=circle AND join_type in (free_join, paid)
    AND join_status=not_attempted, ranked by icp_score.
    """
    from circle_leads.join.joiner import select_join_candidates

    candidates = select_join_candidates(ctx.obj["db"], limit=limit)
    if not candidates:
        click.echo("No communities queued for auto-join.")
        return
    for c in candidates:
        click.echo(f"{c['icp_score']:>5.1f}  {c['join_type']:<10}  {c['slug']:<28}  {c['url']}")
    click.echo(f"\n{len(candidates)} candidate(s).")


@cli.command("auto-join")
@click.option("--limit", type=int, default=None, help="Max communities to attempt this run.")
@click.option("--host", default=None, help="Only attempt one candidate (matches slug or a URL substring).")
@click.option("--space-id", type=int, default=None,
              help="Resume an existing ego-browser task space, e.g. after resolving a handoff.")
@click.option("--screenshot-dir", default=None, help="Save a screenshot on every stop/handoff here.")
@click.option("--dry-run", is_flag=True, help="List what would be attempted; no browser involved.")
@click.option("--account", type=click.Choice(["main", "test"] + [str(n) for n in range(1, 11)]),
              default="main", show_default=True,
              help="Which Circle login to use: main (=1, CIRCLE_EMAIL/PASSWORD), test (=2, "
                   "CIRCLE_EMAIL2/PASSWORD2) or 3..10 (CIRCLE_EMAIL<n>/PASSWORD<n>). Each runs in "
                   "its own Ego Lite profile (CIRCLE_EGO_PROFILE, CIRCLE_EGO_PROFILE2, ...) and has "
                   "its own daily cap.")
@click.option("--driver", type=click.Choice(["ego", "cdp"]), default="ego", show_default=True,
              help="ego: the Mac's Ego Lite. cdp: a Chrome already running with a debugging "
                   "port -- the droplet's warmr-browser.service -- which also reads the emailed "
                   "code from the bot mailbox (CIRCLE_MAIL_USER / CIRCLE_MAIL_APP_PASSWORD).")
@click.option("--cdp-url", default=None, help="The browser's debugging address "
                                               "(default http://127.0.0.1:9222).")
@click.option("--code-timeout", type=int, default=420, show_default=True,
              help="Seconds to wait for Circle's emailed code (cdp only).")
@click.pass_context
def auto_join_cmd(ctx, limit, host, space_id, screenshot_dir, dry_run, account, driver, cdp_url,
                  code_timeout):
    """Join ICP-qualified free/paid Circle communities via ego-browser.

    Drives the operator's own ego-browser (Ego Lite) Chromium, logging in
    itself with CIRCLE_EMAIL/CIRCLE_PASSWORD (the connector's account) on any
    host that isn't already authenticated -- a *.circle.so login doesn't
    carry over to a custom domain. Automates navigation, login, the Join
    click, and classifying a known outcome; stops the batch and hands the
    browser back to the operator on an unrecognized login form, a Cloudflare
    challenge, an unrecognized page state, or a custom application form (not
    auto-answered in this version -- see circle_leads/join/ego_join_driver.mjs).

    \b
      circle-leads join-queue                          # preview only
      circle-leads auto-join --limit 5
      circle-leads auto-join --host practicommunity --dry-run
      circle-leads auto-join --space-id 7               # resume after a handoff
      circle-leads auto-join --account test --host matadorbet-giris
      circle-leads auto-join --driver cdp --account 4 --limit 5   # on the droplet
    """
    from circle_leads.join.ego_bridge import EgoBrowserError
    from circle_leads.join.joiner import run_auto_join

    try:
        result = run_auto_join(
            ctx.obj["db"],
            limit=limit,
            host=host,
            pacing=ctx.obj["requirements"].join_pacing,
            space_id=space_id,
            screenshot_dir=screenshot_dir,
            dry_run=dry_run,
            account=account,
            driver=driver,
            cdp_url=cdp_url,
            code_timeout=code_timeout,
        )
    except (EgoBrowserError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc

    if dry_run:
        click.echo(f"Would attempt {len(result.attempted)}: {', '.join(result.attempted) or '(none)'}")
        return

    if driver == "ego":
        click.echo(f"ego-browser task space: {result.space_id}")
    click.echo(
        f"Attempted {len(result.attempted)}, joined {len(result.joined)}: "
        f"{', '.join(result.joined) or '(none)'}"
    )
    if result.skipped:
        click.echo(
            f"Skipped without a visit ({len(result.skipped)}): "
            + ", ".join(f"{slug} ({why})" for slug, why in result.skipped.items())
        )
    # A handoff no longer ends the batch (join/joiner.py skips and continues),
    # so without this the run's most actionable outcome -- the hosts waiting on
    # a human -- would be invisible in the output.
    if result.handoffs:
        resume = (f"\nResolve them in ego-browser, then resume with: "
                  f"circle-leads auto-join --space-id {result.space_id}" if driver == "ego"
                  else "\nThey stay in the queue; the dashboard's attention list says why.")
        click.echo(
            f"\n{len(result.handoffs)} need a human: "
            + ", ".join(f"{slug} ({why})" for slug, why in result.handoffs.items())
            + resume,
            err=True,
        )
    if result.stopped_for:
        click.echo(
            f"\nStopped at '{result.stopped_for}': {result.stop_reason}\n"
            f"Resolve it in ego-browser, then resume with: "
            f"circle-leads auto-join --space-id {result.space_id}",
            err=True,
        )


@cli.command("refresh-session")
@click.option("--host", default=None,
              help="One connection host (a URL or a bare host). Includes a paused host and "
                   "ignores the failure cooldown.")
@click.option("--limit", type=int, default=None,
              help="Max hosts this run (default 2, or REFRESH_SESSION_LIMIT, at most 10).")
@click.option("--include-paused", is_flag=True,
              help="Also refresh paused hosts whose session is not what paused them. "
                   "Does not clear a pause that is not the dead session, and does not "
                   "clear a pause whose notes contain [keep paused].")
@click.option("--dry-run", is_flag=True, help="Show what would be refreshed. No browser.")
@click.option("--cdp-url", default=None, help="The droplet browser (default http://127.0.0.1:9222).")
@click.option("--cooldown-hours", type=float, default=None,
              help="Skip a host that failed inside this many hours (default 6, or "
                   "REFRESH_SESSION_COOLDOWN_HOURS). --host ignores it.")
@click.option("--screenshot-dir", default=None, help="Save a screenshot when a visit stops.")
@click.option("--code-timeout", type=int, default=420, show_default=True,
              help="Seconds to wait for Circle's emailed code on a custom domain.")
@click.pass_context
def refresh_session_cmd(ctx, host, limit, include_paused, dry_run, cdp_url, cooldown_hours,
                        screenshot_dir, code_timeout):
    """Sign an already-joined community back in when its session has died.

    Uses the droplet browser (warmr-browser) and the account that owns the
    membership. ``*.circle.so`` is entered only through the central session
    already in that browser. A custom domain tries that first, then the
    community's own sign-in page. Passwords and cookie values are not printed.

    \b
      circle-leads refresh-session --dry-run
      circle-leads refresh-session --host community.freelancemvp.com
      circle-leads refresh-session --limit 2
    """
    from circle_leads.session_refresh import open_cdp_browser, run_refresh

    class _LazyBrowser:
        def __init__(self):
            self.inner = None

        def login(self, one_host, email, password):
            if self.inner is None:
                self.inner = open_cdp_browser(
                    cdp_url=cdp_url, screenshot_dir=screenshot_dir, code_timeout=code_timeout,
                )
                self.inner.__enter__()
            return self.inner.login(one_host, email, password)

        def close(self):
            if self.inner is not None:
                self.inner.close()
                self.inner = None

    try:
        report = run_refresh(
            ctx.obj["db"], host=host, include_paused=include_paused, limit=limit,
            cooldown_hours=cooldown_hours, dry_run=dry_run,
            browser=None if dry_run else _LazyBrowser(),
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    if report.dry_run:
        if not report.planned:
            click.echo("No sessions to refresh.")
            return
        for item in report.planned:
            who = item.account_key or item.source or "—"
            state = item.problem or item.reason
            pause = "  unpause" if item.unpause else ""
            click.echo(f"{item.host}  {item.route}  {who}  {state}{pause}")
        return

    if not report.outcomes:
        click.echo("No sessions to refresh.")
        return
    for outcome in report.outcomes:
        click.echo(f"{outcome.host}: {outcome.status} — {outcome.detail}")


@cli.command("search-web")
@click.argument("niche")
@click.option("--free-only", is_flag=True, help="Only show communities marked free.")
@click.option("--min-score", type=int, default=15, show_default=True)
@click.option("--limit", type=int, default=30, show_default=True)
@click.option("--no-fetch", is_flag=True, help="Don't fetch result pages (faster, shallower).")
@click.option("--no-directories", is_flag=True, help="Skip Discover / Hive Index.")
@click.pass_context
def search_web_cmd(ctx, niche, free_only, min_score, limit, no_fetch, no_directories):
    """Search the public web for Circle communities in a niche, and rank them.

    Runs topic searches, pulls circle.so links out of the results and known
    directories, and ranks them. It reads public pages only -- it never joins
    anything and never uses your account.

    \b
      circle-leads search-web "flutter developer"
      circle-leads search-web "startup founders" --free-only

    Backend: set BRAVE_API_KEY or SERPAPI_API_KEY for best results; otherwise a
    keyless DuckDuckGo fallback is used (may be rate-limited).
    """
    click.echo(f"Searching public sources for '{niche}' communities...", err=True)
    disc = discover_by_search(
        niche,
        fetch_result_pages=not no_fetch,
        include_directories=not no_directories,
    )
    click.echo(
        f"  backend={disc.backend} queries={disc.queries_run} "
        f"pages_fetched={disc.pages_fetched}",
        err=True,
    )

    ranked = disc.ranked
    if free_only:
        ranked = [c for c in ranked if c.is_free]
    ranked = [c for c in ranked if c.score >= min_score][:limit]

    if not ranked:
        click.echo(
            "\nNothing found. The keyless search backend may be rate-limited -- "
            "set BRAVE_API_KEY (free tier) for reliable results, or save a page "
            "and use `circle-leads find --from-html`."
        )
        return

    click.echo(f"\n{'TIER':<14}{'SCORE':>5}  {'FREE':<5} COMMUNITY")
    click.echo("-" * 72)
    for c in ranked:
        click.echo(f"{c.tier:<14}{c.score:>5}  {'yes' if c.is_free else 'no':<5} {(c.name or c.slug)[:34]}")
        pos=[r for r in c.reasons[:5] if not r.startswith("not:")]
        if pos:
            click.echo(f"{'':19}why: {', '.join(pos)}")
        click.echo(f"{'':19}join: {c.join_url}")
    click.echo("-" * 72)
    click.echo(
        f"\n{len(ranked)} candidate(s). Open the join URLs, join the ones that "
        "fit -- as yourself, one click each."
    )



@cli.command("search-watch")
@click.argument("niches", nargs=-1)
@click.option("--interval", type=int, default=0,
              help="Seconds between runs. 0 = run once and exit (for cron).")
@click.option("--min-score", type=int, default=25, show_default=True,
              help="Only save finds at or above this score.")
@click.option("--free-only", is_flag=True, help="Only save communities marked free.")
@click.option("--quiet", is_flag=True, help="Only print when new communities appear.")
@click.pass_context
def search_watch_cmd(ctx, niches, interval, min_score, free_only, quiet):
    """Search niches on a schedule, save finds, and flag the new ones.

    Run once from cron, or loop as a long-running worker. Either way, new
    communities land in the database and show up in the dashboard's
    Communities tab; a re-run only flags ones not seen before.

    \b
      # one-shot (put this line in cron / a Railway cron service):
      circle-leads search-watch "flutter developer" "startup founders" --min-score 25

      # long-running worker (Railway/Out Plane background service):
      circle-leads search-watch "flutter developer" --interval 86400
    """
    if not niches:
        # Fall back to niches in the config if none given on the CLI.
        niches = tuple(getattr(ctx.obj["requirements"], "target_roles", []) or [])
        niches = tuple(dict.fromkeys(n.split()[0] + " developer" for n in niches))[:3]
    if not niches:
        raise click.UsageError("Give at least one niche, e.g. \"flutter developer\".")

    def one_pass() -> int:
        total_new = 0
        for niche in niches:
            if not quiet:
                click.echo(f"Searching '{niche}'...", err=True)
            disc = discover_by_search(niche)
            ranked = [c for c in disc.ranked if not free_only or c.is_free]
            res = persist_finds(
                ctx.obj["db"], ranked, niche=niche, min_score=min_score, source="search-watch",
            )
            total_new += res.new_count
            if res.new or not quiet:
                click.echo(
                    f"  '{niche}': {res.new_count} NEW, {len(res.updated)} updated "
                    f"(backend={disc.backend})"
                )
                for rc in res.new:
                    click.echo(f"    + {rc.score:>3} {rc.tier:<13} {rc.name or rc.slug}")
                    click.echo(f"          join: {rc.join_url}")
        return total_new

    if interval <= 0:
        n = one_pass()
        click.echo(f"\nDone. {n} new community/communities. "
                   f"See them with `circle-leads communities` or the dashboard.")
        return

    import time as _time
    click.echo(f"Watching {len(niches)} niche(s) every {interval}s. Ctrl-C to stop.", err=True)
    while True:
        try:
            n = one_pass()
            click.echo(f"[{_time.strftime('%Y-%m-%d %H:%M')}] {n} new.", err=True)
            _time.sleep(interval)
        except KeyboardInterrupt:
            click.echo("\nStopped.", err=True)
            return


@cli.command("new-communities")
@click.option("--limit", type=int, default=50, show_default=True)
@click.pass_context
def new_communities_cmd(ctx, limit):
    """List discovered communities you haven't visited yet, best first."""
    rows = new_since(ctx.obj["db"], limit=limit)
    if not rows:
        click.echo("Nothing new. Run `circle-leads search-watch \"<niche>\"` first.")
        return
    click.echo(f"\n{'SCORE':>5}  COMMUNITY")
    click.echo("-" * 60)
    for r in rows:
        free = " (free)" if (r.get("price_label") or "").lower().startswith("free") else ""
        click.echo(f"{int(r['score']):>5}  {(r['name'] or r['slug'])[:34]}{free}")
        click.echo(f"       join: {r['join_url']}")
    click.echo("-" * 60)
    click.echo(f"\n{len(rows)} unvisited. Join the good ones, then `triage` their posts.")



@cli.command("read-feed")
@click.argument("community_host")
@click.option("--space-id", "space_ids", multiple=True,
              help="A space id to read. Repeatable. Find it in DevTools; see docs/member_feed.md.")
@click.option("--login", is_flag=True,
              help="Open a browser window to sign in (do this once, or when the session expires).")
@click.option("--profile-dir", default=None, help="Where to keep the browser profile.")
@click.option("--show-browser", is_flag=True, help="Show the browser while reading (debug).")
@click.option("--community", default=None, help="Slug to record leads under (default: host).")
@click.option("--max-pages", type=int, default=10, show_default=True)
@click.option("--use-llm", is_flag=True)
@click.pass_context
def read_feed_cmd(ctx, community_host, space_ids, login, profile_dir, show_browser,
                  community, max_pages, use_llm):
    """Read spaces you're a member of, via a browser you log into yourself.

    A Chromium window (persistent profile) holds your Circle login. Python reads
    the rendered feed through it and never sees, copies, or stores your session
    token -- the browser holds it, exactly like your normal browser. Read-only.

    \b
      # once: sign in
      circle-leads read-feed startupandangels.circle.so --login
      # then, any time:
      circle-leads read-feed startupandangels.circle.so --space-id 1595123
    """
    from circle_leads.scraper.browser_reader import (
        BrowserFeedReader, BrowserNotAvailable, NotLoggedIn, fetch_space_posts,
    )
    from circle_leads.triage.pipeline import triage_text

    try:
        reader = BrowserFeedReader(
            community_host, profile_dir=profile_dir, headless=not show_browser,
        )
    except BrowserNotAvailable as exc:
        raise click.ClickException(str(exc))

    if login:
        try:
            reader.login()
        except NotLoggedIn as exc:
            raise click.ClickException(str(exc))
        click.echo("Logged in. Now read a space with --space-id.")
        if not space_ids:
            return

    if not space_ids:
        raise click.UsageError("Give at least one --space-id (or --login first).")

    slug = community or community_host.split(".")[0]
    reqs = ctx.obj["requirements"]
    all_records = []
    try:
        for space_id in space_ids:
            click.echo(f"Reading space {space_id}...", err=True)
            recs = fetch_space_posts(
                reader, space_id, excluded_content=reqs.excluded_content, max_pages=max_pages,
            )
            click.echo(f"  {len(recs)} post(s)", err=True)
            all_records.extend(recs)
    except NotLoggedIn as exc:
        raise click.ClickException(str(exc) + "\nRun with --login to sign in.")

    if not all_records:
        click.echo("No posts read. Check the space id, or re-run with --login.")
        return

    text = "\n\n---\n\n".join(
        (r["title"] + "\n" + r["content"]) if r.get("title") else r["content"]
        for r in all_records
    )
    result = triage_text(
        ctx.obj["db"], text, reqs, community=slug,
        source_url=reader.base, use_llm=use_llm,
    )
    click.echo(
        f"\nRead {result.total_posts} post(s): {len(result.leads)} lead(s), "
        f"{result.not_leads} not-lead, {result.already_seen} seen before."
    )
    for lead in result.leads:
        click.echo(f"  {lead['lead_score']:>3} {lead['priority']:<7} "
                   f"{lead.get('job_title') or lead.get('hire_target') or '-'}")
    click.echo("\nReview them in the dashboard, or `circle-leads search`.")


def _load_member_feeds(path=None):
    """Load the member-feeds config (communities + spaces you read)."""
    import yaml
    from pathlib import Path

    default = Path("circle_leads/config/communities/member_feeds.yaml")
    cfg_path = Path(path) if path else default
    if not cfg_path.exists():
        return []
    data = yaml.safe_load(cfg_path.read_text()) or {}
    return data.get("feeds", [])


@cli.command("sessions")
@click.option("--config", "feeds_config", default=None, help="member_feeds.yaml path.")
@click.pass_context
def sessions_cmd(ctx, feeds_config):
    """Show login status for each community you read feeds from.

    Your login lives in a per-community browser profile on this machine. This
    checks which are still signed in. Sign in with `read-feed <host> --login`.
    """
    from circle_leads.scraper.browser_reader import BrowserFeedReader, BrowserNotAvailable

    feeds = _load_member_feeds(feeds_config)
    if not feeds:
        click.echo(
            "No member feeds configured. Copy "
            "circle_leads/config/communities/member_feeds.yaml.template to "
            "member_feeds.yaml and list your communities."
        )
        return

    try:
        click.echo(f"\n{'STATUS':<14} {'SPACES':>6}  COMMUNITY")
        click.echo("-" * 60)
        for feed in feeds:
            host = feed["host"]
            reader = BrowserFeedReader(host)
            signed_in = reader.status()
            state = "signed in" if signed_in else "sign in needed"
            click.echo(f"{state:<14} {len(feed.get('spaces', [])):>6}  {host}")
        click.echo("-" * 60)
        click.echo("\nSign in:  circle-leads read-feed <host> --login")
        click.echo("Read all: circle-leads read-all")
    except BrowserNotAvailable as exc:
        raise click.ClickException(str(exc))


@cli.command("read-all")
@click.option("--config", "feeds_config", default=None, help="member_feeds.yaml path.")
@click.option("--use-llm", is_flag=True)
@click.pass_context
def read_all_cmd(ctx, feeds_config, use_llm):
    """Read every configured community's spaces in one run, on your machine.

    Reads each community you're signed into (skipping ones that need a login),
    classifies the posts, and files the leads. Run this on a schedule for
    hands-off lead collection from communities you belong to.
    """
    from circle_leads.scraper.browser_reader import (
        BrowserFeedReader, BrowserNotAvailable, NotLoggedIn, fetch_space_posts,
    )
    from circle_leads.triage.pipeline import triage_text

    feeds = _load_member_feeds(feeds_config)
    if not feeds:
        raise click.UsageError("No member feeds configured (see member_feeds.yaml.template).")

    reqs = ctx.obj["requirements"]
    total_leads = 0
    try:
        for feed in feeds:
            host = feed["host"]
            slug = feed.get("slug") or host.split(".")[0]
            reader = BrowserFeedReader(host)
            if not reader.status():
                click.echo(f"SKIP {host}: sign in needed (read-feed {host} --login)", err=True)
                continue

            records = []
            for space in feed.get("spaces", []):
                try:
                    recs = fetch_space_posts(
                        reader, space["id"], excluded_content=reqs.excluded_content,
                        space_slug=space.get("slug"),
                    )
                    records.extend(recs)
                    click.echo(f"  {host} / {space.get('name', space['id'])}: {len(recs)} post(s)", err=True)
                except NotLoggedIn:
                    click.echo(f"  {host}: session expired mid-run", err=True)
                    break

            if not records:
                continue
            text = "\n\n---\n\n".join(
                (r["title"] + "\n" + r["content"]) if r.get("title") else r["content"]
                for r in records
            )
            result = triage_text(
                ctx.obj["db"], text, reqs, community=slug,
                source_url=reader.base, use_llm=use_llm,
            )
            total_leads += len(result.leads)
            click.echo(f"{host}: {len(result.leads)} lead(s), {result.already_seen} seen before")
    except BrowserNotAvailable as exc:
        raise click.ClickException(str(exc))

    click.echo(f"\nDone. {total_leads} lead(s) across all communities. See the dashboard.")



@cli.command("read-public")
@click.argument("community_host")
@click.option("--space-id", "space_ids", multiple=True,
              help="Only read these space ids/slugs. Default: auto-discover public lead spaces.")
@click.option("--list-spaces", is_flag=True, help="Just list the community's spaces and which are public.")
@click.option("--all-spaces", is_flag=True, help="Try every space, not only likely lead spaces.")
@click.option("--community", default=None, help="Slug to record leads under.")
@click.option("--use-llm", is_flag=True)
@click.pass_context
def read_public_cmd(ctx, community_host, space_ids, list_spaces, all_spaces, community, use_llm):
    """Read a community's PUBLIC spaces -- no membership or login required.

    Some communities publish spaces openly (e.g. a public "I need a consultant"
    board). This auto-discovers the spaces, reads the ones that are public, and
    classifies the posts. Private spaces (401/403) are skipped.

    \b
      circle-leads read-public the-technical-freelancer-academy.circle.so --list-spaces
      circle-leads read-public the-technical-freelancer-academy.circle.so
    """
    from circle_leads.scraper.public_reader import PublicReader, discover_and_read_public
    from circle_leads.triage.pipeline import triage_records

    reader = PublicReader(community_host)

    if list_spaces:
        spaces = reader.list_spaces()
        if not spaces:
            click.echo("No public space list for this community (it may be fully private).")
            return
        click.echo(f"\n{len(spaces)} space(s) found. Probing which are public...\n")
        for sp in spaces:
            ok, _ = reader.read_space(sp.id, max_pages=1)
            click.echo(f"  {'PUBLIC ' if ok else 'private'}  id={sp.id:<10} {sp.name[:36]}")
        return

    spaces, records = discover_and_read_public(
        reader,
        space_ids=list(space_ids) or None,
        only_lead_spaces=not all_spaces and not space_ids,
        excluded_content=ctx.obj["requirements"].excluded_content,
    )
    if not records:
        click.echo("No public posts read. Try --list-spaces to see what's available.")
        return

    public = [s for s in spaces if s.is_public]
    click.echo(f"Read {len(records)} post(s) from {len(public)} public space(s).", err=True)

    slug = community or community_host.split(".")[0]
    result = triage_records(
        ctx.obj["db"], records, ctx.obj["requirements"], community=slug,
        source_url=reader.base, use_llm=use_llm,
    )
    click.echo(
        f"\nRead {result.total_posts} post(s): {len(result.leads)} lead(s), "
        f"{result.not_leads} not-lead, {result.already_seen} seen before."
    )
    for lead in result.leads:
        click.echo(f"  {lead['lead_score']:>3} {lead['priority']:<7} "
                   f"{lead.get('job_title') or lead.get('hire_target') or '-'}")



@cli.command("harvest")
@click.argument("niches", nargs=-1)
@click.option("--no-search", is_flag=True, help="Skip discovery; only re-read known communities.")
@click.option("--only-new", is_flag=True, help="Only read communities not read before.")
@click.option("--max-communities", type=int, default=150, show_default=True,
              help="Cap on readable communities touched in one run; keep it above "
                   "the readable-set size or the low-ranked tail is never harvested.")
@click.option("--use-llm", is_flag=True)
@click.option("--verbose-log", is_flag=True,
              help="Log every post's classify decision (which layer, why) to the activity feed.")
@click.option("--comments", is_flag=True, help="Also read and classify comments (more requests).")
@click.option("--recency-days", type=int, default=30, show_default=True,
              help="Only read posts newer than this many days.")
@click.option("--all-spaces", is_flag=True, help="Read every public space, not just hiring-related ones.")
@click.option("--scheduled", is_flag=True,
              help="Only run if the dashboard-set schedule interval has elapsed (for the worker/cron).")
@click.option("--loop", is_flag=True,
              help="Run forever as a worker: sleep and re-check the schedule (implies --scheduled).")
@click.option("--poll-seconds", type=int, default=60, show_default=True,
              help="With --loop, seconds to sleep between schedule checks.")
@click.pass_context
def harvest_cmd(ctx, niches, no_search, only_new, max_communities, use_llm, verbose_log, comments, recency_days, all_spaces, scheduled, loop, poll_seconds):
    """Discover public communities and read them for leads -- fully automatic.

    Chains it all: search niches (Exa), save new communities, then read every
    readable community's PUBLIC spaces, classify, and file leads. No login --
    only public spaces are read. Built to run on a schedule (twice a day).

    \b
      circle-leads harvest                              # default niches
      circle-leads harvest "AI founders" "fintech"      # custom niches
      circle-leads harvest --only-new                   # skip already-read ones
    """
    import time as _time
    from circle_leads.harvest import harvest
    from circle_leads.storage.settings_store import (
        is_discovery_due, is_harvest_due, mark_discovery_run, mark_harvest_run,
        get_schedule, load_effective_requirements,
    )

    # --loop makes this a standalone worker: it repeatedly checks the
    # dashboard-set schedule and harvests when due. It implies --scheduled.
    if loop:
        scheduled = True

    def _run_once() -> bool:
        """One pass. Returns True if a harvest actually ran (was due)."""
        nonlocal use_llm
        do_search = not no_search
        if scheduled:
            if not is_harvest_due(ctx.obj["db"]):
                return False
            mark_harvest_run(ctx.obj["db"])
            # Discovery runs on its own (slower) schedule; reading known
            # communities happens every scheduled harvest.
            do_search = do_search and is_discovery_due(ctx.obj["db"])
            # Unattended: escalate ambiguous posts to the LLM if a key is set.
            if not use_llm and os.environ.get("OPENAI_API_KEY"):
                use_llm = True

        # Read the dashboard's config (DB override on top of the YAML), so a
        # scheduled/looping harvest honours edits made in the UI.
        try:
            req = load_effective_requirements(ctx.obj["db"])
        except Exception:  # noqa: BLE001
            req = ctx.obj["requirements"]

        click.echo("Harvesting: searching + reading public communities...", err=True)
        res = harvest(
            ctx.obj["db"], req,
            niches=list(niches) or None,
            search=do_search, only_new=only_new,
            max_communities=max_communities, use_llm=use_llm, verbose_log=verbose_log,
            include_comments=comments, recency_days=recency_days, all_spaces=all_spaces,
        )
        if scheduled and do_search:
            mark_discovery_run(ctx.obj["db"])
        click.echo(
            f"\nDiscovered {res.new_communities} new community/communities.\n"
            f"Read {res.communities_read} community/communities "
            f"({res.public_spaces} public spaces, {res.posts_read} posts).\n"
            f"Found {res.leads_found} lead(s)."
        )
        for err in res.errors[:8]:
            click.echo(f"  ! {err}", err=True)
        return True

    if not loop:
        ran = _run_once()
        if scheduled and not ran:
            click.echo(
                f"Harvest not due yet (schedule: {get_schedule(ctx.obj['db'])}). Skipping.",
                err=True,
            )
        if ran:
            click.echo("\nReview leads in the dashboard, or `circle-leads search`.")
        return

    # Worker loop: sleep between checks; a harvest fires only when due.
    click.echo(
        f"Worker started. Schedule: {get_schedule(ctx.obj['db'])}. "
        f"Polling every {poll_seconds}s. Ctrl-C to stop.",
        err=True,
    )
    while True:
        try:
            _run_once()
        except KeyboardInterrupt:
            click.echo("Worker stopped.", err=True)
            return
        except Exception as exc:  # noqa: BLE001 - a worker must survive one bad run
            click.echo(f"  ! harvest error: {exc.__class__.__name__}: {exc}", err=True)
        _time.sleep(max(5, poll_seconds))



@cli.command("communities")
@click.option("--relevant-only", is_flag=True, help="Only communities scored relevant.")
@click.pass_context
def communities_cmd(ctx, relevant_only):
    """List known communities with access and permission status."""
    from sqlalchemy import select

    with ctx.obj["db"].session() as s:
        stmt = select(Community).order_by(Community.relevance_score.desc())
        if relevant_only:
            stmt = stmt.where(Community.relevant.is_(True))
        rows = list(s.scalars(stmt).all())

        if not rows:
            click.echo("No communities recorded yet. Run `discover` first.")
            return

        click.echo(f"{'SLUG':<28} {'REL':>4}  {'ACCESS':<22} {'PERMISSION':<12}")
        click.echo("-" * 74)
        for c in rows:
            click.echo(
                f"{c.slug[:27]:<28} {int(c.relevance_score):>4}  "
                f"{c.access_status:<22} {c.permission_status:<12}"
            )
        click.echo(f"\n{len(rows)} community/communities.")


# --- Ingestion --------------------------------------------------------------


@cli.command("ingest")
@click.option("--community", help="Only this community_id.")
@click.option("--permissions-dir", default=DEFAULT_PERMISSIONS_DIR, show_default=True)
@click.option("--full", is_flag=True, help="Ignore the watermark; refetch everything.")
@click.option("--no-comments", is_flag=True, help="Skip comments.")
@click.option("--max-pages", type=int, default=None, help="Cap pages per space.")
@click.option("--request-budget", type=int, default=None,
              help="Stop after N API requests (protects the monthly allowance).")
@click.pass_context
def ingest_cmd(ctx, community, permissions_dir, full, no_comments, max_pages, request_budget):
    """Collect approved content from communities with operator approval."""
    perms = load_community_permissions(permissions_dir)
    if community:
        perms = [p for p in perms if p.community_id == community]
    if not perms:
        click.echo(
            f"No permission files found in {permissions_dir}/.\n"
            "Copy example.yaml.template, fill it in after the operator approves, "
            "and set permission_status to 'approved'.",
            err=True,
        )
        raise SystemExit(1)

    approved = [p for p in perms if p.is_approved]
    skipped = [p for p in perms if not p.is_approved]
    for p in skipped:
        click.echo(
            f"SKIP {p.community_id}: permission_status='{p.permission_status}' "
            "(needs 'approved')."
        )

    if not approved:
        click.echo("\nNothing to ingest: no community is approved.", err=True)
        raise SystemExit(1)

    for perm in approved:
        click.echo(f"\nIngesting {perm.community_id} via {perm.ingestion_route}...")
        summary = ingest_community(
            ctx.obj["db"],
            perm,
            ctx.obj["requirements"],
            incremental=not full,
            include_comments=not no_comments,
            max_pages=max_pages,
            request_budget=request_budget,
        )
        click.echo(
            f"  state={summary.state} seen={summary.items_seen} "
            f"new={summary.items_new} updated={summary.items_updated}"
        )
        for err in summary.errors:
            click.echo(f"  ! {err}", err=True)


@cli.command("classify")
@click.option("--use-llm", is_flag=True, help="Escalate ambiguous posts to an LLM.")
@click.option("--limit", type=int, default=None, help="Max posts to classify.")
@click.pass_context
def classify_cmd(ctx, use_llm, limit):
    """Classify unclassified content and score the resulting leads."""
    stats = classify_pending(
        ctx.obj["db"], ctx.obj["requirements"], use_llm=use_llm, limit=limit
    )
    click.echo(
        f"Classified {stats['classified']}: {stats['leads']} lead(s), "
        f"{stats['not_leads']} not-lead, {stats['filtered']} filtered by "
        f"requirements, {stats['duplicates']} duplicate(s)."
    )


@cli.command("run")
@click.option("--permissions-dir", default=DEFAULT_PERMISSIONS_DIR, show_default=True)
@click.option("--use-llm", is_flag=True)
@click.option("--full", is_flag=True)
@click.pass_context
def run_cmd(ctx, permissions_dir, use_llm, full):
    """Ingest every approved community, then classify and score."""
    ctx.invoke(
        ingest_cmd, permissions_dir=permissions_dir, full=full,
        community=None, no_comments=False, max_pages=None, request_budget=None,
    )
    ctx.invoke(classify_cmd, use_llm=use_llm, limit=None)


# --- Search and export ------------------------------------------------------


@cli.command("search")
@click.option("--role", default=None, help='e.g. "Backend Developer"')
@click.option("--skills", default=None, help='Comma-separated, e.g. "Python,AWS"')
@click.option("--community", default=None)
@click.option("--min-score", type=int, default=0, show_default=True)
@click.option("--priority", type=click.Choice(["HIGH", "MEDIUM", "LOW"], case_sensitive=False))
@click.option("--exclude-job-seekers", is_flag=True, default=True,
              help="On by default; only LEAD rows are ever returned.")
@click.option("--include-duplicates", is_flag=True)
@click.option("--limit", type=int, default=25, show_default=True)
@click.pass_context
def search_cmd(ctx, role, skills, community, min_score, priority,
               exclude_job_seekers, include_duplicates, limit):
    """Search stored leads."""
    skill_list = [s.strip() for s in skills.split(",")] if skills else None
    with ctx.obj["db"].session() as s:
        rows = query_leads(
            s, role=role, skills=skill_list, community=community,
            min_score=min_score, priority=priority,
            exclude_duplicates=not include_duplicates, limit=limit,
        )

    if not rows:
        click.echo("No leads matched.")
        return

    for row in rows:
        click.echo("=" * 68)
        click.echo(f"Community:      {row['community']}")
        if row.get("space"):
            click.echo(f"Space:          {row['space']}")
        click.echo(f"Lead Score:     {row['lead_score']}  ({row['priority']})")
        click.echo(f"Classification: {row['classification']} "
                   f"(confidence {row['confidence']}, via {row['decided_by']})")
        if row.get("job_title"):
            click.echo(f"Role:           {row['job_title']}")
        if row.get("skills"):
            click.echo(f"Skills:         {', '.join(row['skills'])}")
        if row.get("hire_target"):
            click.echo(f"Wants:          {row['hire_target']}")
        if row.get("budget"):
            click.echo(f"Budget:         {row['budget']}")
        if row.get("author"):
            click.echo(f"Author:         {row['author']}")
        click.echo(f"Posted:         {row.get('published_at') or 'unknown'}")
        body = (row.get("content") or "").strip().replace("\n", " ")
        click.echo(f"Post:           \"{body[:220]}{'...' if len(body) > 220 else ''}\"")
        if row.get("evidence_quote"):
            click.echo(f"Evidence:       \"{row['evidence_quote'][:160]}\"")
        click.echo(f"URL:            {row.get('url') or 'n/a'}")
    click.echo("=" * 68)
    click.echo(f"\n{len(rows)} lead(s). Review each before any outreach.")


@cli.command("export")
@click.option("--format", "fmt", type=click.Choice(["csv", "json"]), default="csv", show_default=True)
@click.option("--output", "-o", default=None, help="Output path.")
@click.option("--min-score", type=int, default=0, show_default=True)
@click.option("--priority", type=click.Choice(["HIGH", "MEDIUM", "LOW"], case_sensitive=False))
@click.option("--community", default=None)
@click.option("--extended", is_flag=True, help="Include all lead fields in CSV.")
@click.pass_context
def export_cmd(ctx, fmt, output, min_score, priority, community, extended):
    """Export leads to CSV or JSON."""
    with ctx.obj["db"].session() as s:
        rows = query_leads(
            s, min_score=min_score, priority=priority, community=community
        )
    if not rows:
        click.echo("No leads to export.")
        return

    path = Path(output) if output else Path("exports") / f"leads.{fmt}"
    written = to_csv(rows, path, extended=extended) if fmt == "csv" else to_json(rows, path)
    click.echo(f"Exported {len(rows)} lead(s) to {written}")


@cli.command("push-leads")
@click.option("--limit", type=int, default=100, show_default=True,
              help="Max unsynced leads to send in one call.")
@click.option("--force", is_flag=True,
              help="Resend even if already marked synced (by id selection only).")
@click.option("--id", "lead_ids", type=int, multiple=True,
              help="Send exactly these leads, even if marked synced. Repeatable.")
@click.pass_context
def push_leads_cmd(ctx, limit, force, lead_ids):
    """POST unsynced LEADs to the production Vini ingest endpoint.

    Requires SUPABASE_ANON_KEY and VINI_API_SECRET. New leads are pushed
    automatically after classify/triage; use this to retry failures, or
    ``--id`` to resend leads the portal parked before a payload fix.
    """
    cfg = load_vini_ingest_config()
    if not cfg.enabled:
        raise click.ClickException(
            "Set SUPABASE_ANON_KEY and VINI_API_SECRET to push leads."
        )

    with ctx.obj["db"].session() as s:
        if lead_ids:
            result = push_leads_by_ids(s, list(lead_ids), config=cfg, force=True)
        elif force:
            ids = list(
                s.scalars(
                    select(Lead.id)
                    .where(Lead.classification == "LEAD")
                    .where(Lead.duplicate_of_id.is_(None))
                    .order_by(Lead.id.asc())
                    .limit(limit)
                ).all()
            )
            result = push_leads_by_ids(s, ids, config=cfg, force=True)
        else:
            result = push_unsynced_leads(s, limit=limit, config=cfg)

    if result.errors:
        raise click.ClickException("; ".join(result.errors))
    click.echo(
        f"Vini ingest: sent {result.sent}, skipped {result.skipped}, "
        f"attempted {result.attempted}."
    )


@cli.command("push-communities")
@click.option("--force", is_flag=True,
              help="Re-send every monitored community, ignoring the synced-state cache.")
@click.pass_context
def push_communities_cmd(ctx, force):
    """Register monitored communities with the Warmr portal intake endpoint.

    The set: watched or operator-approved public Circle communities, plus
    private ones connected with a stored member session. Runs automatically
    after each harvest; use this for a one-off backfill or to retry failures.

    Requires COMMUNITY_INTAKE_API_SECRET (COMMUNITY_INTAKE_URL is optional).
    """
    cfg = load_community_intake_config()
    if not cfg.enabled:
        raise click.ClickException(
            "Set COMMUNITY_INTAKE_API_SECRET to push communities."
        )
    result = push_monitored_communities(ctx.obj["db"], config=cfg, force=force)
    if result.errors:
        raise click.ClickException("; ".join(result.errors))
    click.echo(
        f"Community intake: sent {result.sent}, skipped {result.skipped}, "
        f"attempted {result.attempted}."
    )


# --- Manual triage ----------------------------------------------------------


@cli.command("triage")
@click.option("--file", "path", type=click.Path(exists=True),
              help="File of pasted community text.")
@click.option("--community", default="manual", show_default=True,
              help="Which community this text came from.")
@click.option("--space", default=None, help="Which space, for your own notes.")
@click.option("--url", "source_url", default=None,
              help="Link back to the thread, so you can return to it.")
@click.option("--use-llm", is_flag=True, help="Escalate ambiguous posts to an LLM.")
@click.option("--name", "your_name", default=None, help="Sign reply drafts with this name.")
@click.option("--min-score", type=int, default=0, show_default=True)
@click.option("--show-replies/--no-replies", default=True, show_default=True,
              help="Show a draft opening reply for each lead.")
@click.pass_context
def triage_cmd(ctx, path, community, space, source_url, use_llm, your_name,
               min_score, show_replies):
    """Find leads in community text you paste in.

    For communities you have joined as an ordinary member: read the pages you
    are entitled to read, copy what is on screen, and this ranks the people
    worth replying to.

    \b
      circle-leads triage --file posts.txt --community flutter-devs
      pbpaste | circle-leads triage --community flutter-devs
    """
    if path:
        text = Path(path).read_text(encoding="utf-8", errors="ignore")
    else:
        if sys.stdin.isatty():
            click.echo(
                "Paste the community text, then press Ctrl-D (Ctrl-Z on Windows):\n",
                err=True,
            )
        text = sys.stdin.read()

    if not text.strip():
        raise click.UsageError("No text supplied. Use --file or pipe text in.")

    result = triage_text(
        ctx.obj["db"], text, ctx.obj["requirements"],
        community=community, space=space, source_url=source_url,
        use_llm=use_llm, your_name=your_name,
    )

    shown = [x for x in result.leads if x["lead_score"] >= min_score]
    click.echo(
        f"\nRead {result.total_posts} post(s): {len(result.leads)} lead(s), "
        f"{result.not_leads} not-lead, {result.filtered} filtered, "
        f"{result.duplicates} duplicate(s), {result.already_seen} seen before."
    )

    if not shown:
        click.echo("\nNothing worth replying to in this batch.")
        return

    for lead in shown:
        click.echo("\n" + "=" * 68)
        head = f"{lead['lead_score']}  {lead['priority']}"
        if lead.get("is_duplicate"):
            head += "  (duplicate)"
        click.echo(head)
        if lead.get("author"):
            click.echo(f"From:      {lead['author']}"
                       + (f"  ({lead['posted_label']})" if lead.get("posted_label") else ""))
        if lead.get("job_title"):
            click.echo(f"Needs:     {lead['job_title']}")
        elif lead.get("hire_target"):
            click.echo(f"Needs:     {lead['hire_target']}")
        if lead.get("skills"):
            click.echo(f"Skills:    {', '.join(lead['skills'])}")
        if lead.get("budget"):
            click.echo(f"Budget:    {lead['budget']}")
        if lead.get("urgency"):
            click.echo(f"Urgency:   {lead['urgency']}")
        body = " ".join((lead.get("content") or "").split())
        click.echo(f"Post:      \"{body[:200]}{'...' if len(body) > 200 else ''}\"")
        if lead.get("url"):
            click.echo(f"URL:       {lead['url']}")

        if show_replies:
            click.echo("\n  Draft reply:")
            for line in lead["reply_draft"].split("\n"):
                click.echo(f"    {line}")
            for note in lead.get("reply_notes") or []:
                click.echo(f"    ! {note}")

    click.echo("\n" + "=" * 68)
    click.echo(
        f"{len(shown)} lead(s). Read the original thread before replying, and "
        "follow the community's rules on promotion."
    )


# --- Config and retention ---------------------------------------------------


@cli.command("config")
@click.pass_context
def config_cmd(ctx):
    """Show the active lead requirements."""
    r = ctx.obj["requirements"]
    click.echo(f"Target roles:        {', '.join(r.target_roles) or '(any)'}")
    click.echo(f"Target skills:       {', '.join(r.target_skills) or '(any)'}")
    click.echo(f"Exclude job seekers: {r.exclude_job_seekers}")
    click.echo(f"Minimum confidence:  {r.minimum_confidence}")
    click.echo(f"Max post age:        {r.max_post_age_days} days"
               + (" (no cap)" if not r.max_post_age_days else ""))
    click.echo(f"LLM escalation at:   rule score < {r.llm_escalation_threshold}")
    click.echo(f"Include keywords:    {', '.join(r.keywords.include) or '(none)'}")
    click.echo(f"Exclude keywords:    {', '.join(r.keywords.exclude) or '(none)'}")
    click.echo(f"Priority: HIGH>={r.priority_thresholds.high}  "
               f"MEDIUM>={r.priority_thresholds.medium}")
    click.echo(f"Retention days:      {r.retention_days}")
    click.echo(f"Excluded content:    {', '.join(r.excluded_content)}")


@cli.command("purge")
@click.option("--community", default=None, help="Delete one community's content (kill switch).")
@click.option("--expired", is_flag=True, help="Delete content past the retention window.")
@click.confirmation_option(prompt="Permanently delete the selected stored content?")
@click.pass_context
def purge_cmd(ctx, community, expired):
    """Delete stored content: operator kill switch, or retention expiry."""
    if not community and not expired:
        raise click.UsageError("Specify --community or --expired.")
    with ctx.obj["db"].session() as s:
        if community:
            n = purge_community(s, community)
            click.echo(f"Deleted {n} item(s) for '{community}' and marked it revoked.")
        if expired:
            n = purge_expired(s, ctx.obj["requirements"].retention_days)
            click.echo(f"Deleted {n} item(s) past retention.")


@cli.command("stats")
@click.pass_context
def stats_cmd(ctx):
    """Show database counts."""
    from sqlalchemy import func, select

    with ctx.obj["db"].session() as s:
        communities = s.scalar(select(func.count()).select_from(Community)) or 0
        posts = s.scalar(select(func.count()).select_from(Post)) or 0
        unclassified = s.scalar(
            select(func.count()).select_from(Post).where(Post.classified.is_(False))
        ) or 0
        leads = s.scalar(
            select(func.count()).select_from(Lead).where(Lead.classification == "LEAD")
        ) or 0
        high = s.scalar(
            select(func.count()).select_from(Lead).where(Lead.priority == "HIGH")
        ) or 0

    click.echo(f"Communities:   {communities}")
    click.echo(f"Content items: {posts} ({unclassified} unclassified)")
    click.echo(f"Leads:         {leads} ({high} high priority)")


@cli.command("dashboard")
@click.option("--host", default="127.0.0.1", show_default=True,
              help="Bind address. Keep it local unless you know what you're exposing.")
@click.option("--port", type=int, default=8000, show_default=True)
@click.pass_context
def dashboard_cmd(ctx, host, port):
    """Open the Warmr Circle web dashboard: leads, activity and stats.

    Requires DASHBOARD_PASSWORD in your environment (put it in .env).
    """
    from circle_leads.web.app import run

    run(host=host, port=port, db=ctx.obj["db"])


@cli.command("check-schema")
@click.pass_context
def check_schema_cmd(ctx):
    """Exit 1 if the database lacks a column this code maps (read-only).

    Run before switching a release: with SKIP_DB_INIT=true a missing
    migration only shows up as every query on that table failing.
    """
    from circle_leads.storage.schema_check import missing_columns

    missing = missing_columns(ctx.obj["db"].engine)
    if missing:
        click.echo("Missing in the database -- apply the pending migrations/manual/ files first:",
                   err=True)
        for name in missing:
            click.echo(f"  {name}", err=True)
        ctx.exit(1)
    click.echo("schema ok: every mapped table and column is there")


@cli.command("encrypt-sessions")
@click.pass_context
def encrypt_sessions_cmd(ctx):
    """Encrypt every session cookie still stored as plaintext (CIRCLE_CRED_KEY).

    Run once, after every service that reads sessions -- the dashboard, the
    worker, the watcher -- has the same key: one without it reads an
    encrypted session as none at all.
    """
    from circle_leads.web.replay_store import ReplayKeyMissing, encrypt_plaintext_sessions

    try:
        done = encrypt_plaintext_sessions(ctx.obj["db"])
    except ReplayKeyMissing as exc:
        click.echo(str(exc), err=True)
        ctx.exit(1)
    click.echo(f"encrypted {done} session(s)")


# Once a stop is asked for, how long the current step gets to finish. A step
# can be a discovery pass or a harvest that runs for an hour; systemd kills the
# worker at TimeoutStopSec (300 s) anyway, and a kill is a failure to systemd:
# a false "the worker stopped" alert, and a failed `systemctl restart` that
# stopped the deploy script (2026-09-29 and 09-30). Leaving on our own first
# is a clean exit. What the step had not written is lost either way.
WORKER_STOP_GRACE_S = 120


def _leave_after(seconds: float, *, leave=os._exit) -> threading.Timer:
    """Exit cleanly if the process is still running ``seconds`` from now."""
    def _go():
        click.echo(f"The current step did not finish within {seconds:.0f}s of the stop "
                   "request; leaving now.")
        sys.stdout.flush()
        sys.stderr.flush()
        leave(0)

    timer = threading.Timer(seconds, _go)
    timer.daemon = True
    timer.start()
    return timer


def _run_community_maintenance(db, req, *, use_llm):
    """Bounded scheduled community work, independent of harvest when delegated."""
    from circle_leads.storage import runtime
    from circle_leads.storage.settings_store import (
        is_icp_classification_due, is_join_type_check_due,
        mark_icp_classification_run, mark_join_type_check_run,
        record_stage_error, record_stage_finish,
    )
    step = "enrichment"
    try:
        if is_icp_classification_due(db):
            mark_icp_classification_run(db)
            # Enrichment first, and on the same due-check: a community
            # can only be judged on the text it has, so classifying a
            # blank row before anyone has tried to fetch its name just
            # files it as "not ICP" with no evidence either way. Both
            # stages are bounded per run (one enrichment batch, one
            # re-score batch), so the pair stays a fixed cost.
            with runtime.stage("enrichment"):
                enriched = enrich_pending(db)
            click.echo(f"  scheduled enrichment: {enriched}")
            step = "icp"
            # use_llm: this scheduled sweep is the only ICP path that
            # runs unattended, and leaving it off is why icp_decided_by
            # was 'rules' for every row in prod. classify_icp_pending
            # degrades to rules-only when no key is set, so this is
            # safe on a machine without one.
            # rescore_llm_eligible: on a database where every row has
            # already been stamped once, the default "unchecked only"
            # selection matches nothing forever -- see
            # pipeline._llm_eligible_icp_ids. It also caps this tick at
            # pipeline.ICP_SCHEDULED_BATCH rows across both selections,
            # so a fresh directory crawl cannot turn one tick into
            # thousands of LLM calls.
            # No trust_llm_flags: an LLM-decided fit is recorded for
            # review but stays out of the auto-join queue. Nothing here
            # is supervised, and the join bot drives the user's real
            # account -- growing that queue is a human's decision.
            with runtime.stage("icp_classification"):
                stats = classify_icp_pending(
                    db, req, use_llm=use_llm, rescore_llm_eligible=True
                )
            click.echo(f"  scheduled ICP classification: {stats}")
            record_stage_finish(db, "icp_classification",
                                result={"enrichment": enriched, "icp": stats})
    except Exception as exc:  # noqa: BLE001
        record_stage_error(db, "icp_classification", exc, step=step)
        click.echo(f"  ICP schedule error: {exc.__class__.__name__}", err=True)

    try:
        if is_join_type_check_due(db):
            mark_join_type_check_run(db)
            # Plain HTTP, one GET per host, and it runs at LOW
            # priority so it yields to reads that can produce a lead.
            # Nothing scheduled this before: a community whose join
            # type stays "unknown" is in no queue at all, because
            # nothing knows whether we could get in. Prod had 446 of
            # them sitting still for days.
            from circle_leads.discovery.directory_cards import (
                SCHEDULED_BATCH as CARD_BATCH,
                resolve_directory_cards,
            )
            from circle_leads.discovery.join_type import (
                SCHEDULED_BATCH as JOIN_TYPE_BATCH,
                classify_join_type_pending,
            )

            # Discover cards first: one whose Join button leads to a Circle
            # community gets that address here and is asked about in this
            # same pass. Nothing ran this before 2026-11-16, and 1647 cards
            # sat with no address, out of the join queue for good.
            try:
                with runtime.stage("directory_cards"):
                    cards = resolve_directory_cards(db, limit=CARD_BATCH)
                click.echo(f"  scheduled directory cards: {cards}")
                record_stage_finish(db, "directory_cards", result=cards)
            except Exception as exc:  # noqa: BLE001 - the join-type check still runs
                record_stage_error(db, "directory_cards", exc)
                click.echo(f"  directory cards error: {exc.__class__.__name__}", err=True)

            with runtime.stage("join_type"):
                jt = classify_join_type_pending(db, limit=JOIN_TYPE_BATCH, scheduled=True)
            click.echo(f"  scheduled join-type check: {jt}")
            record_stage_finish(db, "join_type", result=jt)
    except Exception as exc:  # noqa: BLE001
        record_stage_error(db, "join_type", exc)
        click.echo(
            f"  join-type schedule error: {exc.__class__.__name__}", err=True
        )

    # dc.dynamitecircle.com is Firestore, not Circle. Its own two-hour read
    # lives here so a long harvest cannot block it, and so the Circle watcher
    # never sees the Firebase token (that token is not a cookie).
    try:
        from circle_leads.scraper.dynamite import run_scheduled as run_dynamite

        with runtime.stage("dynamite"):
            dyn = run_dynamite(db, req, use_llm=use_llm)
        if dyn is not None:
            click.echo(f"  dynamite circle: {dyn}")
    except Exception as exc:  # noqa: BLE001
        record_stage_error(db, "dynamite", exc)
        click.echo(
            f"  dynamite schedule error: {exc.__class__.__name__}", err=True
        )



@cli.command("worker")
@click.option("--poll-seconds", type=int, default=5, show_default=True,
              help="Seconds to sleep when the job queue is empty.")
@click.option("--use-llm", is_flag=True, help="LLM-escalate ambiguous posts.")
@click.option("--external-maintenance", is_flag=True,
              help="Delegate retry and community schedules to maintenance services.")
@click.pass_context
def worker_cmd(ctx, poll_seconds, use_llm, external_maintenance=False):
    """Always-on worker: drain the scan-job queue and run scheduled harvests.

    Deploy this as the Railway worker service. The dashboard just enqueues jobs
    (instant); this warm, pooled process does the actual scanning fast -- no
    serverless timeout, no work inside a web request.

    It handles these job kinds from the queue:
      scan               -- read one private community (cookie) for posts+comments
      scan_all           -- read every cookie-backed community, VIP first
      harvest            -- discover public communities (web search) + read them
      discover_directory -- crawl discover.circle.so for new listings
      enrich             -- fetch missing name/description for known communities
    And on its own it runs the scheduled harvest, and enrichment + ICP
    classification for communities that need them, when each is due.

    The last two kinds are here because they had no queue entry point at all:
    directory discovery and enrichment only ever ran when someone typed the
    command locally, which is how 99.6% of the database got there. Both run the
    same callbacks the CLI does (ctx.invoke), so each stage has one
    implementation rather than a worker copy of it.
    """
    import time as _t

    db = ctx.obj["db"]
    use_llm = use_llm or any(os.environ.get(k) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"))

    from circle_leads.storage.job_queue import claim_next, complete
    from circle_leads.scanning import cookie_hosts_vip_first, scan_cookie_host
    from circle_leads.storage import runtime
    from circle_leads.storage.settings_store import (
        is_discovery_due, is_harvest_due, is_icp_classification_due,
        is_join_type_check_due, load_effective_requirements,
        mark_discovery_run, mark_harvest_finished, mark_harvest_run,
        mark_icp_classification_run, mark_join_type_check_run,
        record_stage_error, record_stage_finish,
    )

    # Read the same config the dashboard writes (DB override on top of the
    # packaged YAML), re-read each iteration so a dashboard edit -- e.g. the
    # max-post-age cap -- takes effect without a worker restart.
    req = load_effective_requirements(db)

    click.echo("Worker started. Draining the scan-job queue; running harvests "
               "when due. Ctrl-C to stop.")

    def _run_harvest(search: bool | None = None) -> dict:
        from circle_leads.harvest import harvest
        # Discovery (web search) runs on its own schedule -- reading known
        # communities is cheap and frequent, searching for new ones is metered
        # (Exa) and rate-limited (DuckDuckGo), so it defaults to once a day.
        if search is None:
            search = is_discovery_due(db)
        # VIP-first private communities, then the public harvest.
        priv_leads = 0
        for h in cookie_hosts_vip_first(db):
            priv_leads += scan_cookie_host(db, req, h, use_llm=use_llm).get("leads", 0)
        res = harvest(db, req, verbose_log=True, use_llm=use_llm, search=search)
        if search:
            mark_discovery_run(db)
        summary = {"private_leads": priv_leads, "public_leads": res.leads_found,
                   "communities_read": res.communities_read,
                   "new_communities": res.new_communities, "searched": search}
        # Only here, at the end. The start was recorded before any of this ran
        # so a crash loop cannot hammer the schedule, but a harvest killed
        # halfway -- the daily unattended-upgrade restarts our services -- must
        # not count as a completed one.
        mark_harvest_finished(db, result=summary)
        return summary

    last_schedule_check = 0.0
    last_classification_retry = 0.0

    # Say we are alive somewhere the outside can read: nothing running on this
    # machine can report that the machine itself has stopped, so the
    # dashboard's /api/watchdog reads this on a schedule and shouts.
    #
    # It runs in its own thread because the top of this loop is only reached
    # between jobs, and one job can be a harvest that runs for hours. Beating
    # from here made a busy worker look dead and sent a false alarm.
    from circle_leads.storage.heartbeat import start_heartbeat

    # The snapshot beside it is what the dashboard knows about this process:
    # host, code, model, which keys are set, and the stage it is in.
    start_heartbeat(db, "worker_heartbeat", runtime_key="worker_runtime", service="worker")

    # Stop on request instead of being killed mid-write. This is not a rare
    # event: a stock Ubuntu box runs unattended-upgrades daily and needrestart
    # restarts every service whose libraries changed, so the worker is asked
    # to stop roughly once a day whether we like it or not.
    import signal as _signal

    stopping = {"now": False}

    def _stop(signum, _frame):
        click.echo(f"Signal {signum}: finishing the current step, then stopping "
                   f"(at most {WORKER_STOP_GRACE_S}s).")
        if not stopping["now"]:
            _leave_after(WORKER_STOP_GRACE_S)
        stopping["now"] = True

    _signal.signal(_signal.SIGTERM, _stop)
    _signal.signal(_signal.SIGINT, _stop)

    while True:
        if stopping["now"]:
            click.echo("Worker stopped cleanly.")
            return

        # Pick up dashboard config edits (age cap, roles, thresholds) without a
        # restart. Cheap: one indexed settings lookup, and it falls back to the
        # value already loaded on any error.
        try:
            req = load_effective_requirements(db)
        except Exception:  # noqa: BLE001 - keep the last good config
            pass

        # Only posts carrying a new durable classification error are retried.
        # This never selects legacy unclassified captures or resets history.
        if not external_maintenance and _t.time() - last_classification_retry >= 60:
            last_classification_retry = _t.time()
            try:
                with runtime.stage("classification_retry"):
                    classify_pending(db, req, use_llm=use_llm, limit=25, retry_only=True)
            except Exception as exc:
                record_stage_error(db, "classification_retry", exc)

        job = None
        try:
            job = claim_next(db)
        except Exception as exc:  # noqa: BLE001 - a DB blip must not kill the loop
            click.echo(f"  queue error: {exc.__class__.__name__}", err=True)

        if job is not None:
            click.echo(f"  job {job.id}: {job.kind} {job.host or ''}")
            try:
                with runtime.stage(f"job:{job.kind}"):
                    if job.kind == "scan" and job.host:
                        result = scan_cookie_host(db, req, job.host, use_llm=use_llm)
                    elif job.kind == "scan_all":
                        hosts = cookie_hosts_vip_first(db)
                        results = [scan_cookie_host(db, req, h, use_llm=use_llm) for h in hosts]
                        result = {"scanned": len(results),
                                  "leads": sum(r["leads"] for r in results),
                                  "detail": f"scanned {len(results)} communities"}
                    elif job.kind == "harvest":
                        result = _run_harvest()
                    elif job.kind == "discover_directory":
                        # Incremental: a full crawl re-walks ~2k listings, and
                        # the queue is meant to be run often, not once by hand.
                        result = ctx.invoke(discover_directory_cmd, incremental=True) or {}
                    elif job.kind == "enrich":
                        result = ctx.invoke(enrich_cmd) or {}
                    else:
                        result = {"detail": f"unknown job kind {job.kind!r}"}
                complete(db, job.id, result=result)
                click.echo(f"    done: {result.get('detail') or result}")
            except Exception as exc:  # noqa: BLE001 - record and move on
                complete(db, job.id, result={}, error=f"{exc.__class__.__name__}: {exc}")
                if job.kind == "harvest":
                    record_stage_error(db, "harvest", exc)
                click.echo(f"    error: {exc}", err=True)
            continue  # immediately look for the next job

        # Queue empty: check the harvest schedule about once a minute.
        now = _t.time()
        if now - last_schedule_check > 60:
            last_schedule_check = now
            # Each stage below leaves <stage>_last_finish or <stage>_last_error
            # behind (settings_store.record_stage_*): the class name printed
            # here goes to a log on the worker's host, which the dashboard
            # cannot read.
            try:
                if is_harvest_due(db):
                    mark_harvest_run(db)
                    click.echo("  scheduled harvest due -- running")
                    with runtime.stage("harvest"):
                        r = _run_harvest()
                    click.echo(f"    harvest: {r}")
            except Exception as exc:  # noqa: BLE001
                record_stage_error(db, "harvest", exc)
                click.echo(f"  schedule error: {exc.__class__.__name__}", err=True)
            if not external_maintenance:
                _run_community_maintenance(db, req, use_llm=use_llm)

        _t.sleep(max(1, poll_seconds))


@cli.command("maintenance")
@click.option("--lane", type=click.Choice(["recovery", "communities"]), required=True)
@click.option("--poll-seconds", type=int, default=60, show_default=True)
@click.pass_context
def maintenance_cmd(ctx, lane, poll_seconds):
    """Run bounded maintenance independently of long capture jobs."""
    import time
    from circle_leads.storage import runtime
    from circle_leads.storage.heartbeat import start_heartbeat
    from circle_leads.storage.settings_store import (
        load_effective_requirements, record_stage_error, record_stage_finish,
    )
    from circle_leads.export.vini_ingest import retry_failed_leads

    db = ctx.obj["db"]
    name = f"maintenance_{lane}"
    use_llm = any(os.environ.get(k) for k in
                  ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"))
    start_heartbeat(db, f"{name}_heartbeat", runtime_key=f"{name}_runtime", service=name)
    while True:
        req = load_effective_requirements(db)
        if lane == "communities":
            _run_community_maintenance(db, req, use_llm=use_llm)
        else:
            # Each operation is isolated: a model failure must not starve delivery.
            for stage, run in (
                ("classification_retry", lambda: classify_pending(
                    db, req, use_llm=use_llm, limit=25, retry_only=True)),
                ("export_retry", lambda: _retry_exports(db, retry_failed_leads)),
            ):
                try:
                    with runtime.stage(stage):
                        result = run()
                    receipt = result if isinstance(result, dict) else {
                        key: getattr(result, key, None) for key in ("attempted", "sent", "skipped")
                    }
                    record_stage_finish(db, stage, result=receipt)
                except Exception as exc:
                    record_stage_error(db, stage, exc)
        time.sleep(max(60, poll_seconds))


def _retry_exports(db, retry):
    with db.session() as session:
        return retry(session, limit=25)


@cli.command("watch")
@click.option("--fast-interval", type=int, default=120, show_default=True,
              help="Seconds between checks of a member community that posts.")
@click.option("--anon-fast-interval", type=int, default=None,
              help="Seconds between checks of a public community on the fast "
                   "tier. Default: setting watch_anon_fast_interval, else "
                   "WATCH_ANON_FAST_INTERVAL, else 300. Members stay on "
                   "--fast-interval.")
@click.option("--slow-interval", type=int, default=900, show_default=True,
              help="Seconds between checks of one that has gone quiet.")
@click.option("--quiet-days", type=int, default=14, show_default=True,
              help="Days without a post before a community drops to the slow tier.")
@click.option("--per-page", type=int, default=5, show_default=True,
              help="Feed records per request.")
@click.option("--use-llm/--no-llm", default=None,
              help="Escalate ambiguous posts to the LLM (default: on if a key is set).")
@click.option("--once", is_flag=True, help="One pass over everything due, then exit.")
@click.option("--sync/--no-sync", default=True, show_default=True,
              help="Create watch rows for communities that have none yet.")
@click.pass_context
def watch_cmd(ctx, fast_interval, anon_fast_interval, slow_interval, quiet_days,
              per_page, use_llm, once, sync):
    """Poll community feeds and triage new posts within a couple of minutes.

    The harvest walks every space and takes hours, so a post published just
    after it passed waits for the next run. This asks each community's
    newest-first feed for one page, with If-None-Match, and hands anything new
    to the same triage the harvest uses -- so one post makes one lead, whichever
    of the two finds it first.

    Run it as its own service: a harvest that takes three hours must not hold
    up a poll that is supposed to take two minutes.
    """
    import signal

    from circle_leads.watch import ensure_watch_rows, run_watch
    from circle_leads.watch.poller import WatchTuning, resolve_anon_fast_interval

    db = ctx.obj["db"]
    if use_llm is None:
        use_llm = bool(os.environ.get("OPENAI_API_KEY"))

    if sync:
        created = ensure_watch_rows(db)
        click.echo(f"Watch list: {created} community(ies) added.")

    stopping = {"now": False}

    def _stop(signum, _frame):
        # Finish the community in flight, then leave: a watermark written
        # halfway through a triage would skip the posts it had not reached.
        click.echo(f"Signal {signum}: finishing the current community, then stopping.")
        stopping["now"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    tuning = WatchTuning(
        fast_interval=fast_interval, slow_interval=slow_interval,
        quiet_days=quiet_days, per_page=per_page,
    )
    if anon_fast_interval is not None:
        tuning.anon_fast_interval = anon_fast_interval
        tuning.anon_fast_pinned = True
    else:
        tuning.anon_fast_interval = resolve_anon_fast_interval(db)
    click.echo(
        f"Watching: members every {fast_interval}s, "
        f"public fast every {tuning.anon_fast_interval}s, "
        f"quiet ones every {slow_interval}s, "
        f"LLM {'on' if use_llm else 'off'}."
    )
    run_watch(db, tuning=tuning, use_llm=use_llm, once=once, stop=lambda: stopping["now"])
    click.echo("Watcher stopped.")


@cli.command("dynamite-session")
@click.pass_context
def dynamite_session_cmd(ctx):
    """Store the Dynamite Circle Firebase session from the environment.

    Reads DYNAMITE_API_KEY and DYNAMITE_REFRESH_TOKEN. Nothing secret is taken
    from the command line. Encrypted with CIRCLE_CRED_KEY when that is set,
    the same way Circle session cookies are stored. The value goes to
    settings, not to the Circle cookie store.
    """
    from circle_leads.scraper.dynamite import save_session

    api_key = os.environ.get("DYNAMITE_API_KEY")
    refresh = os.environ.get("DYNAMITE_REFRESH_TOKEN")
    if not api_key or not refresh:
        click.echo("Set DYNAMITE_API_KEY and DYNAMITE_REFRESH_TOKEN.", err=True)
        ctx.exit(1)
    save_session(ctx.obj["db"], api_key, refresh)
    how = "encrypted" if os.environ.get("CIRCLE_CRED_KEY") else "plaintext"
    click.echo(f"Dynamite Circle session stored ({how}).")


@cli.command("dynamite-read")
@click.option("--limit", type=int, default=25, show_default=True,
              help="Discussions to read, newest activity first.")
@click.option("--use-llm", is_flag=True, help="LLM-escalate ambiguous posts.")
@click.option("--force", is_flag=True,
              help="Read even if the last read was under 2 hours ago.")
@click.pass_context
def dynamite_read_cmd(ctx, limit, use_llm, force):
    """Read Dynamite Circle discussions into the lead pipeline."""
    from circle_leads.scraper.dynamite import run_scheduled

    use_llm = use_llm or any(
        os.environ.get(k) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY")
    )
    result = run_scheduled(
        ctx.obj["db"], ctx.obj["requirements"],
        use_llm=use_llm, force=force, limit=limit,
    )
    if result is None:
        click.echo("Nothing read (no session stored, or the last read was under 2 hours ago).")
        return
    click.echo(
        f"discussions {result['rooms']}, posts {result['records']}, leads {result['leads']}"
    )


def main() -> None:
    cli(obj={})


if __name__ == "__main__":
    main()
