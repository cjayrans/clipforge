"""`cf` command line.

Phase 0 owns this file and defines every command and its arguments. Commands owned by a later phase delegate to a
fixed `module:function` (see `TARGETS`); until that function exists the command exits with a message naming the
phase. Phase 1 branches implement the target function in their own package and never edit this file.

Real in Phase 0: `status`, `costs`, `resume`, `backup`, `db upgrade`.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from clipforge import costs, heartbeat
from clipforge.config import ConfigError, Settings, load_settings
from clipforge.db import (
    CampaignRow,
    ClipRow,
    CostRow,
    PostRow,
    make_engine,
    make_session_factory,
    session_scope,
    utcnow,
)
from clipforge.db.backup import backup_db
from clipforge.db.migrate import upgrade
from clipforge.logsetup import setup_logging
from clipforge.schemas import CampaignStatus

console = Console()
err = Console(stderr=True)


@dataclass(frozen=True)
class Target:
    module: str
    func: str
    owner: str

    @property
    def dotted(self) -> str:
        return f"clipforge.{self.module}.{self.func}"


TARGETS: dict[str, Target] = {
    "campaign add": Target("ingest.registry", "add_campaign_from_json", "Phase 1 A (feat/ingest-transcribe)"),
    "campaign list": Target("ingest.registry", "list_campaigns", "Phase 1 A (feat/ingest-transcribe)"),
    "campaign drain": Target("ingest.registry", "set_campaign_status", "Phase 1 A (feat/ingest-transcribe)"),
    "campaign end": Target("ingest.registry", "set_campaign_status", "Phase 1 A (feat/ingest-transcribe)"),
    "campaign check": Target("ingest.registry", "check_campaign", "Phase 1 A (feat/ingest-transcribe)"),
    "source add": Target("ingest.registry", "add_source", "Phase 1 A (feat/ingest-transcribe)"),
    "source retry": Target("ingest.registry", "retry_source", "Phase 2 (P2.1)"),
    "source rerank": Target("ingest.registry", "rerank_source", "feat/source-rerank"),
    "source facecam": Target("ingest.registry", "source_facecam", "feat/reframe"),
    "clip relayout": Target("pipeline", "relayout_clips", "feat/reframe"),
    "worker": Target("scheduler.worker", "run_worker", "Phase 1 D (feat/ops)"),
    "bot": Target("review.bot", "run_bot", "Phase 1 D (feat/ops)"),
    "chat": Target("chat.recorder", "run_chat", "feat/finder-v3"),
    "report weekly": Target("track.reports", "weekly_report", "Phase 1 D (feat/ops)"),
    "report moments": Target("track.moments", "moments_report", "feat/moment-selection"),
    "export-reconcile": Target("track.reconcile", "export_csv", "Phase 1 D (feat/ops)"),
    "import-reconcile": Target("track.reconcile", "import_csv", "Phase 1 D (feat/ops)"),
    "run --once": Target("pipeline", "run_once", "Phase 2 (P2.2)"),
    "post repair": Target("publish.repair", "repair_failed_posts", "Phase 3 (fix/post-status-parsing)"),
    "post metrics": Target("track.moments", "set_post_metrics", "feat/moments-v2"),
    "source shadow-rank": Target("rank.shadow", "shadow_rank", "feat/moments-v2"),
    "campaign pause": Target("ingest.registry", "set_campaign_status", "feat/finder-v3"),
    "campaign resume": Target("ingest.registry", "set_campaign_status", "feat/finder-v3"),
    "discover run": Target("crweb.ops", "discover_run", "feat/finder-v3"),
    "discover recheck": Target("crweb.ops", "discover_recheck", "fix/rules-and-long-vods"),
    "report gaps": Target("track.gaps_report", "report_gaps", "feat/finder-v3"),
    "report picks": Target("track.picks_report", "report_picks", "fix/crowd-first"),
    "source crowd-replay": Target("rank.crowd.replay", "crowd_replay", "fix/crowd-first"),
    "cr login": Target("crweb.ops", "login", "feat/finder-v3"),
    "cr inspect": Target("crweb.ops", "inspect", "feat/finder-v3"),
    "cr resume": Target("crweb.ops", "resume", "feat/finder-v3"),
}

EXIT_NOT_IMPLEMENTED = 3
EXIT_CONFIG = 2
EXIT_CHECK_FAILED = 1


class NotImplementedYet(RuntimeError):
    pass


def resolve(command: str) -> Callable[..., Any]:
    """Import the target function for `command`, or raise NotImplementedYet naming the owning phase."""
    target = TARGETS[command]
    module_name = f"clipforge.{target.module}"
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        # Only "the module doesn't exist yet" means not implemented; a missing dependency inside it is a real error.
        if exc.name is not None and module_name.startswith(exc.name):
            raise NotImplementedYet(_not_implemented_msg(command, target)) from exc
        raise
    fn = getattr(module, target.func, None)
    if not callable(fn):
        raise NotImplementedYet(_not_implemented_msg(command, target))
    return fn  # type: ignore[no-any-return]


def _not_implemented_msg(command: str, target: Target) -> str:
    return f"`cf {command}` is implemented in {target.owner} (`{target.dotted}`). It is not available yet."


# --------------------------------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------------------------------


def _settings(ctx: typer.Context) -> Settings:
    settings = ctx.obj
    assert isinstance(settings, Settings)
    return settings


@contextmanager
def _db(settings: Settings) -> Iterator[Session]:
    """Migrate to head (cheap, idempotent) and yield a session that commits on success."""
    upgrade(settings.database_url)
    engine = make_engine(settings.database_url)
    try:
        with session_scope(make_session_factory(engine)) as session:
            yield session
    finally:
        engine.dispose()


def _delegate(ctx: typer.Context, command: str, *args: Any, with_session: bool = True, **kwargs: Any) -> Any:
    try:
        fn = resolve(command)
    except NotImplementedYet as exc:
        err.print(f"[yellow]{exc}[/yellow]")
        raise typer.Exit(EXIT_NOT_IMPLEMENTED) from exc
    settings = _settings(ctx)
    if not with_session:
        return fn(settings, *args, **kwargs)
    with _db(settings) as session:
        return fn(session, settings, *args, **kwargs)


# --------------------------------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------------------------------

app = typer.Typer(no_args_is_help=True, add_completion=False, help="clipforge operator CLI.")
campaign_app = typer.Typer(no_args_is_help=True, help="Campaign registry.")
source_app = typer.Typer(no_args_is_help=True, help="Footage sources.")
report_app = typer.Typer(no_args_is_help=True, help="Reports.")
db_app = typer.Typer(no_args_is_help=True, help="Database maintenance.")
post_app = typer.Typer(no_args_is_help=True, help="Posts.")
clip_app = typer.Typer(no_args_is_help=True, help="Rendered clips.")
discover_app = typer.Typer(no_args_is_help=True, help="Campaign discovery (public Content Rewards directory).")
cr_app = typer.Typer(no_args_is_help=True, help="The Content Rewards browser profile (contentrewards.com only).")
app.add_typer(campaign_app, name="campaign")
app.add_typer(source_app, name="source")
app.add_typer(report_app, name="report")
app.add_typer(db_app, name="db")
app.add_typer(post_app, name="post")
app.add_typer(clip_app, name="clip")
app.add_typer(discover_app, name="discover")
app.add_typer(cr_app, name="cr")


SERVICES = frozenset({"worker", "bot", "chat"})  # long-running services: their log also goes to data/logs


@app.callback()
def main(
    ctx: typer.Context,
    config: Annotated[Path | None, typer.Option(help="Config YAML (default: $CLIPFORGE_CONFIG).")] = None,
) -> None:
    try:
        settings = load_settings(config)
    except ConfigError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(EXIT_CONFIG) from exc
    service = ctx.invoked_subcommand if ctx.invoked_subcommand in SERVICES else None
    log_file = settings.data_dir / "logs" / f"{service}.log" if service else None  # read by the Telegram assistant
    setup_logging(settings.secrets.secret_values(), log_file=log_file)
    ctx.obj = settings


# --- campaigns and sources (Phase 1 A) ---------------------------------------------------------------


@campaign_app.command("add")
def campaign_add(
    ctx: typer.Context,
    from_json: Annotated[Path, typer.Option("--from-json", exists=True, dir_okay=False, help="CampaignIn JSON.")],
) -> None:
    """Register a campaign from a CampaignIn JSON file."""
    _delegate(ctx, "campaign add", from_json)


@campaign_app.command("list")
def campaign_list(ctx: typer.Context) -> None:
    """List campaigns."""
    _delegate(ctx, "campaign list")


@campaign_app.command("drain")
def campaign_drain(ctx: typer.Context, campaign_id: int) -> None:
    """Mark a campaign drained (budget gone): no more downloads or posts."""
    _delegate(ctx, "campaign drain", campaign_id, CampaignStatus.DRAINED)


@campaign_app.command("end")
def campaign_end(ctx: typer.Context, campaign_id: int) -> None:
    """Mark a campaign ended."""
    _delegate(ctx, "campaign end", campaign_id, CampaignStatus.ENDED)


@campaign_app.command("pause")
def campaign_pause(ctx: typer.Context, campaign_id: int) -> None:
    """Pause a campaign: nothing is downloaded, clipped or published for it until it is resumed."""
    _delegate(ctx, "campaign pause", campaign_id, CampaignStatus.PAUSED)


@campaign_app.command("resume")
def campaign_resume(ctx: typer.Context, campaign_id: int) -> None:
    """Re-activate a paused or drained campaign (check its rules first: `cf report gaps`)."""
    _delegate(ctx, "campaign resume", campaign_id, CampaignStatus.ACTIVE)


@campaign_app.command("check")
def campaign_check(ctx: typer.Context, campaign_id: int) -> None:
    """Apply the campaign filter in config (campaign_filter) to a registered campaign. Exits 1 if any check fails."""
    checks = _delegate(ctx, "campaign check", campaign_id)
    if checks and not all(c.passed for c in checks):
        raise typer.Exit(EXIT_CHECK_FAILED)


@source_app.command("add")
def source_add(ctx: typer.Context, campaign_id: int, url: str) -> None:
    """Register a footage URL (or folder link) on a campaign. Only registered URLs can be downloaded."""
    _delegate(ctx, "source add", campaign_id, url)


@source_app.command("rerank")
def source_rerank(ctx: typer.Context, source_id: int) -> None:
    """Rank a ranked source again (existing download and transcript); the next nightly run does it."""
    _delegate(ctx, "source rerank", source_id)


@source_app.command("facecam")
def source_facecam(
    ctx: typer.Context,
    source_id: int,
    redetect: Annotated[
        bool, typer.Option("--redetect", help="Run detection again even if a result is stored.")
    ] = False,
    no_store: Annotated[bool, typer.Option("--no-store", help="Show a new detection without saving it.")] = False,
    debug_image: Annotated[
        Path | None,
        typer.Option(help="Write a JPEG of a sample frame with the face/facecam boxes (and a *_stacked.jpg preview)."),
    ] = None,
    candidate: Annotated[
        int | None, typer.Option(help="Show the renderer's per-clip decision for this candidate's window.")
    ] = None,
    window: Annotated[
        str | None, typer.Option(help='Show the per-clip decision for a window of the source, "START-END" seconds.')
    ] = None,
) -> None:
    """Show the facecam box of a source (detecting it if needed; stored on the source), or with --candidate/--window
    the layout the renderer would pick for one clip (nothing stored)."""
    if candidate is not None and window is not None:
        raise typer.BadParameter("use --candidate or --window, not both")
    span: tuple[float, float] | None = None
    if window is not None:
        try:
            a, b = (float(v) for v in window.split("-", 1))
        except ValueError as exc:
            raise typer.BadParameter('--window must look like "28184-28196"') from exc
        span = (a, b)
    _delegate(
        ctx, "source facecam", source_id, redetect=redetect, store=not no_store, debug_image=debug_image,
        candidate_id=candidate, window=span,
    )  # fmt: skip


@source_app.command("shadow-rank")
def source_shadow_rank(
    ctx: typer.Context,
    source_id: int,
    report: Annotated[Path, typer.Option(help="Markdown report to write.")],
    full: Annotated[bool, typer.Option("--full", help="Download the whole VOD again to a scratch dir.")] = False,
    compare_clips: Annotated[
        str, typer.Option(help="Clip ids picked before, to compare against (e.g. 24-31 or 24,25,26).")
    ] = "",
    ledger_url: Annotated[
        str | None,
        typer.Option(
            help="Live database URL when running on a copy: its monthly cap and pause flag are enforced and this "
            "run's cost rows are appended to it (pointing it at the same database counts the run twice: safe)."
        ),
    ] = None,
) -> None:
    """Rank a source with the current moment logic WITHOUT writing candidates, and write a comparison report."""
    _delegate(
        ctx,
        "source shadow-rank",
        source_id,
        report=report,
        full=full,
        compare_clips=compare_clips,
        ledger_url=ledger_url,
        with_session=False,
    )


@source_app.command("crowd-replay")
def source_crowd_replay(
    ctx: typer.Context,
    source_id: int,
    top: Annotated[int, typer.Option(help="How many crowd moments to list.")] = 15,
) -> None:
    """Rerun the finder's crowd stage (viewer clips + chat spikes, no Gemini) on a source and list its top moments."""
    typer.echo(_delegate(ctx, "source crowd-replay", source_id, top))


@source_app.command("retry")
def source_retry(ctx: typer.Context, source_id: int) -> None:
    """Put a failed source back in the queue; the next nightly run downloads it again."""
    _delegate(ctx, "source retry", source_id)


# --- long-running processes and reports (Phase 1 D / Phase 2) -----------------------------------------


@post_app.command("repair")
def post_repair(
    ctx: typer.Context,
    post_ids: Annotated[list[int], typer.Argument(help="Post ids that were marked failed by mistake.")],
    apply: Annotated[bool, typer.Option("--apply", help="Make the change. Without it, only report.")] = False,
) -> None:
    """Put failed posts that Upload-Post reports as completed back on the normal track. Never re-sends anything."""
    results = _delegate(ctx, "post repair", post_ids, apply=apply)
    for r in results:
        colour = "green" if r.ok else "red"
        console.print(f"post {r.post_id}: [{colour}]{r.message}[/{colour}]")
    if not apply:
        console.print("dry run: nothing changed. Add --apply to repair.")
    if any(not r.ok for r in results):
        raise typer.Exit(EXIT_CHECK_FAILED)


@post_app.command("metrics")
def post_metrics(
    ctx: typer.Context,
    post_id: int,
    watch_time: Annotated[float | None, typer.Option(help="Average watch time in seconds.")] = None,
    completion: Annotated[float | None, typer.Option(help="Completion rate, 0-1 or a percentage.")] = None,
    shares: Annotated[int | None, typer.Option(help="Shares (TikTok) or sends (Instagram).")] = None,
    likes: Annotated[int | None, typer.Option(help="Likes.")] = None,
    views_24h: Annotated[int | None, typer.Option("--views-24h", help="Views 24 h after publishing.")] = None,
    views_72h: Annotated[int | None, typer.Option("--views-72h", help="Views 72 h after publishing.")] = None,
) -> None:
    """Enter a post's viewer-response numbers from the platform's analytics (for ranker calibration)."""
    from clipforge.track.moments import MetricsError

    try:
        text = _delegate(
            ctx,
            "post metrics",
            post_id,
            watch_time_s=watch_time,
            completion=completion,
            shares=shares,
            likes=likes,
            views_24h=views_24h,
            views_72h=views_72h,
        )
    except MetricsError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(EXIT_CHECK_FAILED) from exc
    console.print(text)


@clip_app.command("relayout")
def clip_relayout(
    ctx: typer.Context,
    clip_ids: Annotated[list[int] | None, typer.Argument(help="Clip ids (pending review only).")] = None,
    all_pending: Annotated[bool, typer.Option("--all-pending", help="Every clip waiting for review.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="List what would be re-rendered; change nothing.")] = False,
    wait_previews: Annotated[
        float, typer.Option(help="Seconds to wait for the bot to resend the Telegram previews (0 = don't wait).")
    ] = 0.0,
) -> None:
    """Re-render clips waiting for review with the current layout (same window, hook and captions). The bot sends a
    new preview for each; approve that one. Approved, scheduled, published and rejected clips are never touched."""
    if not clip_ids and not all_pending:
        err.print("Give clip ids or --all-pending.")
        raise typer.Exit(EXIT_CONFIG)
    results = _delegate(
        ctx,
        "clip relayout",
        list(clip_ids or []),
        with_session=False,
        all_pending=all_pending,
        dry_run=dry_run,
        wait_previews_s=wait_previews,
    )
    if not dry_run and any(not r.ok for r in results):
        raise typer.Exit(EXIT_CHECK_FAILED)


@app.command("worker")
def worker(ctx: typer.Context) -> None:
    """Run the scheduler worker (nightly pipeline, slots, polling, reports)."""
    _delegate(ctx, "worker", with_session=False)


@app.command("bot")
def bot(ctx: typer.Context) -> None:
    """Run the Telegram review bot."""
    _delegate(ctx, "bot", with_session=False)


@app.command("chat")
def chat(ctx: typer.Context) -> None:
    """Record chat of the live streamers of active campaigns (read-only, anonymous Twitch IRC)."""
    _delegate(ctx, "chat", with_session=False)


@app.command("run")
def run(
    ctx: typer.Context,
    once: Annotated[bool, typer.Option("--once", help="Run the nightly pipeline once and exit.")] = False,
) -> None:
    """Run the nightly pipeline."""
    if not once:
        err.print("Use `cf run --once` (the scheduled run happens inside `cf worker`).")
        raise typer.Exit(EXIT_CONFIG)
    report = _delegate(ctx, "run --once", with_session=False)
    summary = getattr(report, "summary", None)
    if callable(summary):
        console.print(summary())


@report_app.command("weekly")
def report_weekly(ctx: typer.Context) -> None:
    """Write the weekly digest to data/reports/ and print its path."""
    path = _delegate(ctx, "report weekly")
    if path is not None:
        typer.echo(str(path))


@report_app.command("moments")
def report_moments(ctx: typer.Context) -> None:
    """Per-archetype performance of moment-ranked clips (fills due 24 h / 72 h views from snapshots first)."""
    _delegate(ctx, "report moments")


@report_app.command("gaps")
def report_gaps(
    ctx: typer.Context,
    since: Annotated[str, typer.Option("--since", help="Window, e.g. 7d, 48h, 2w.")] = "7d",
) -> None:
    """Campaign rules we could not support, by category, sorted by the money they blocked."""
    typer.echo(_delegate(ctx, "report gaps", since))


@report_app.command("picks")
def report_picks(
    ctx: typer.Context,
    since: Annotated[str, typer.Option("--since", help="Window, e.g. 3d, 48h.")] = "3d",
    source: Annotated[int | None, typer.Option("--source", help="One source (any age) instead.")] = None,
) -> None:
    """Why the finder picked each candidate: run summary, scores, crowd evidence, review outcome (read-only)."""
    typer.echo(_delegate(ctx, "report picks", since, source))


@discover_app.command("run")
def discover_run(
    ctx: typer.Context,
    dry_run: Annotated[bool, typer.Option("--dry-run/--live", help="Dry run: check rules, join nothing.")] = True,
    out: Annotated[Path | None, typer.Option(help="Also write the report (markdown) here.")] = None,
) -> None:
    """Read the public directory, check every visible rule of matching campaigns, and say what would be joined.
    `--live` also records the results, logs rule gaps and joins (paced, contentrewards.com only, when enabled)."""
    typer.echo(_delegate(ctx, "discover run", dry_run, out, with_session=False))


@discover_app.command("recheck")
def discover_recheck(ctx: typer.Context, campaign_id: int) -> None:
    """Re-check a joined Content Rewards campaign: read its page again (paced, read only, no join click), check every
    rule of the full brief and its linked documents, and resume it if every rule is now supported."""
    typer.echo(_delegate(ctx, "discover recheck", campaign_id, with_session=False))


@cr_app.command("login")
def cr_login(ctx: typer.Context) -> None:
    """Open the browser on the login page; sign in by hand with the emailed code. Saves and exits by itself."""
    if not _delegate(ctx, "cr login", with_session=False):
        raise typer.Exit(EXIT_CHECK_FAILED)


@cr_app.command("inspect")
def cr_inspect(
    ctx: typer.Context, url: str, out: Annotated[Path | None, typer.Option(help="Output JSON path.")] = None
) -> None:
    """Read-only: dump a contentrewards.com page's structure to check config/crweb_selectors.yaml."""
    _delegate(ctx, "cr inspect", url, out, with_session=False)


@cr_app.command("resume")
def cr_resume(ctx: typer.Context) -> None:
    """Clear the automation halt (after a CAPTCHA, login prompt or unexpected page was dealt with)."""
    _delegate(ctx, "cr resume")


@app.command("export-reconcile")
def export_reconcile(
    ctx: typer.Context,
    out: Annotated[Path, typer.Option(help="CSV to write.")] = Path("data/reconcile.csv"),
) -> None:
    """Export open submissions to CSV (schemas.ReconcileRow)."""
    _delegate(ctx, "export-reconcile", out)


@app.command("import-reconcile")
def import_reconcile(ctx: typer.Context, file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)]) -> None:
    """Import an edited reconcile CSV."""
    _delegate(ctx, "import-reconcile", file)


# --- implemented in Phase 0 ---------------------------------------------------------------------------


@db_app.command("upgrade")
def db_upgrade(ctx: typer.Context) -> None:
    """Apply database migrations (also runs automatically before every DB command)."""
    settings = _settings(ctx)
    upgrade(settings.database_url)
    typer.echo(f"database at head: {settings.db_path}")


@app.command("status")
def status(ctx: typer.Context) -> None:
    """Publish mode, pause state, heartbeats, spend and pipeline counts."""
    settings = _settings(ctx)
    with _db(settings) as session:
        mtd = costs.month_to_date(session, settings.app)
        paused = costs.is_paused(session)
        campaigns = dict(session.execute(select(CampaignRow.status, func.count()).group_by(CampaignRow.status)).all())
        clips = dict(session.execute(select(ClipRow.state, func.count()).group_by(ClipRow.state)).all())
        posts = dict(session.execute(select(PostRow.state, func.count()).group_by(PostRow.state)).all())

    table = Table(show_header=False, box=None)
    table.add_row("publish mode", str(settings.publish_mode))
    table.add_row("database", str(settings.db_path))
    table.add_row("pipeline", f"[red]paused: {paused}[/red]" if paused else "running")
    table.add_row("spend (month)", f"${mtd:.2f} of ${settings.app.monthly_api_cap_usd:.2f}")
    for name in ("worker", "bot", "chat"):
        age = heartbeat.age_s(settings.heartbeat_dir, name)
        table.add_row(f"{name} heartbeat", "never" if age is None else f"{age:.0f}s ago")
    table.add_row("campaigns", _counts(campaigns))
    table.add_row("clips", _counts(clips))
    table.add_row("posts", _counts(posts))
    console.print(table)


@app.command("selftest")
def selftest_cmd(
    ctx: typer.Context,
    only: list[str] | None = typer.Option(None, "--only", help="Run only these checks (repeatable)."),  # noqa: B008
) -> None:
    """Live checks of every real service (Claude, Gemini, Groq, Telegram, Upload-Post, Content Rewards, database).
    Never publishes or messages anyone; a failure raises an alert Carson gets. Run after every deploy (`make up`)."""
    from clipforge.selftest import run_selftest

    settings = _settings(ctx)
    upgrade(settings.database_url)
    engine = make_engine(settings.database_url)
    try:
        results = run_selftest(settings, make_session_factory(engine), only=set(only) if only else None)
    finally:
        engine.dispose()
    table = Table(show_header=False, box=None)
    for r in results:
        table.add_row(r.name, "[green]ok[/green]" if r.ok else "[red]FAILED[/red]", r.detail)
    console.print(table)
    if not all(r.ok for r in results):
        raise typer.Exit(1)


def _counts(counts: dict[Any, int]) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(counts.items(), key=lambda kv: str(kv[0]))) or "none"


@app.command("costs")
def costs_cmd(ctx: typer.Context) -> None:
    """Month-to-date API spend by service and model, against the cap."""
    settings = _settings(ctx)
    with _db(settings) as session:
        start = costs.month_start_utc(utcnow(), settings.app.tz)
        rows = session.execute(
            select(CostRow.service, CostRow.model, func.sum(CostRow.usd))
            .where(CostRow.at >= start)
            .group_by(CostRow.service, CostRow.model)
            .order_by(CostRow.service, CostRow.model)
        ).all()
        mtd = costs.month_to_date(session, settings.app)
    table = Table("service", "model", "usd")
    for service, model, usd in rows:
        table.add_row(service, model, f"{usd:.4f}")
    console.print(table)
    console.print(f"month to date: ${mtd:.2f} of ${settings.app.monthly_api_cap_usd:.2f} cap")


@app.command("resume")
def resume(ctx: typer.Context) -> None:
    """Clear the spend-cap pause. If spend is still at the cap, raise monthly_api_cap_usd first."""
    settings = _settings(ctx)
    with _db(settings) as session:
        was_paused = costs.resume(session)
        mtd = costs.month_to_date(session, settings.app)
    if not was_paused:
        console.print("pipeline was not paused")
        return
    console.print("pipeline resumed")
    if mtd >= settings.app.monthly_api_cap_usd:
        err.print(
            f"[yellow]spend ${mtd:.2f} is still at/over the ${settings.app.monthly_api_cap_usd:.2f} cap; "
            "the next paid stage will pause again unless you raise monthly_api_cap_usd.[/yellow]"
        )


@app.command("backup")
def backup(ctx: typer.Context) -> None:
    """Back up the SQLite database (keeps retention.backups_keep copies)."""
    settings = _settings(ctx)
    upgrade(settings.database_url)
    path = backup_db(settings.db_path, settings.backups_dir, settings.app.retention.backups_keep)
    typer.echo(str(path))


if __name__ == "__main__":  # pragma: no cover
    app()
