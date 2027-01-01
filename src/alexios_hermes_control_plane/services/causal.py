"""Matched-control difference-in-differences: which kinds of change, by which engine, move organic
Search Console traffic on the page that was changed.

Data. ACE's Search Console export, read-only through the bounded reader services/repo_files.py:
  data/gsc/<site>/page_weekly.csv  page,week_start,clicks,impressions,position
                                   one row per page and Monday-start week with impressions
  data/gsc/<site>/meta.json        {"page_weekly": {"start", "end"}, ...}: the days covered
The data is weekly, so everything here is in whole weeks: an edit's own week is dropped (it is
partly before and partly after the change) and effects are in clicks (or impressions) per week.
A week counts as observed only when it is complete (week_start + 6 <= page_weekly.end; without
meta the newest week is treated as partial) and the site has at least one row in it; a page with
no row in an observed week had no impressions that week (0), while a week that is not observed is
missing and never read as zero.

Design, per edit (engine, site, canonical URL, kind, day; duplicates of that key are one edit):
  * pre = the PRE_WEEKS complete weeks before the edit week; post = the 1, 2 or 4 complete weeks
    after it (each window is judged on its own);
  * clean window: no other edit by any engine on that URL from pre start to post end;
  * controls: up to K_CONTROLS pages on the same site with no edit by any engine in that whole
    window, nearest on log(1 + weekly clicks) and log(1 + weekly impressions) over the pre weeks,
    each within CALIPER, in the same position bucket (1-3, 4-10, 11-20, >20, none);
  * effect = (treated post - pre) - mean over controls of (post - pre), for clicks/week,
    impressions/week, CTR (percentage points) and position (negative = moved up);
  * an edit that fails a condition is excluded and counted under its reason.
Aggregates use learning.interval (mean, 90% Student-t interval, MIN_N). Everything is a pure
function of its inputs and deterministic (inputs are sorted, ties are broken by URL); the only
I/O is load_panels.
"""

import asyncio
import csv
import io
import json
import math
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import httpx

from alexios_hermes_control_plane.config import Settings
from alexios_hermes_control_plane.services import learning, repo_files
from alexios_hermes_control_plane.services.engine_logs import EngineEdit
from alexios_hermes_control_plane.services.http import shared_client
from alexios_hermes_control_plane.services.identity import canonical_url, site_key
from alexios_hermes_control_plane.services.repo_files import ExportTooLarge

PRE_WEEKS = 4
POST_WEEKS = (1, 2, 4)
K_CONTROLS = 5
CALIPER = 0.7  # max |log(1 + x) difference| per matched metric: about a factor of 2
LINK_GRACE_DAYS = 7
WEEK = timedelta(days=7)
GSC_WEEKLY_PATH = "data/gsc/{site}/page_weekly.csv"
GSC_META_PATH = "data/gsc/{site}/meta.json"
CONCURRENCY = 6
CACHE_SECONDS = repo_files.CACHE_SECONDS
METHOD = (
    "Matched-control difference-in-differences on weekly Search Console page data (ACE export "
    "page_weekly.csv; Monday-start weeks; the data is weekly, so the edit's own week is dropped "
    "and windows are whole weeks). One edit = engine, site, canonical URL, kind and day. "
    f"Pre = the {PRE_WEEKS} complete weeks before the edit week; post = the 1, 2 or 4 complete "
    "weeks after it; weekly means. Clean window: no other edit by any engine on the URL from pre "
    f"start to post end. Controls: up to {K_CONTROLS} pages on the same site with no edit by any "
    "engine in that window, nearest on log baseline clicks and impressions (each within "
    f"{CALIPER}, about 2x) and in the same position bucket; no control means the edit is "
    "excluded and counted. Effect = (treated post - pre) - mean(controls post - pre) for "
    "clicks/week, impressions/week, CTR (pp) and position (negative = up); groups get a mean with "
    f"a 90% Student-t interval and need at least {learning.MIN_N} edits. "
    "Controlled for: level differences between pages, and shocks shared with same-site pages of "
    "similar traffic (seasonality, core updates, site-wide changes) only to the extent the "
    "controls share them. Not controlled for: this is observational (engines choose which pages "
    "to edit, so selection on an expected change is possible); shocks specific to the edited "
    "page; edits the logs do not show (before an engine's first published record, or made by "
    "people); spill-over between pages (internal links); controls reused across edits (intervals "
    "assume independent edits and may be too narrow). An association with a control, not proof."
)

Cell = tuple[float, float, float | None]  # clicks, impressions, position (None: no impressions)


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _day(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _num(value: object) -> float | None:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _canonical(url: str) -> str | None:
    try:
        return canonical_url(url)
    except ValueError:
        return None


@dataclass(frozen=True)
class SitePanel:
    """One site's weekly page metrics: only complete, observed weeks are in `weeks`."""

    site: str
    weeks: frozenset[date]
    pages: Mapping[str, Mapping[date, Cell]]
    export_end: date | None = None
    skipped_rows: int = 0

    @property
    def first_week(self) -> date | None:
        return min(self.weeks) if self.weeks else None

    @property
    def last_week(self) -> date | None:
        return max(self.weeks) if self.weeks else None

    def cell(self, url: str, week: date) -> Cell | None:
        """None when the week is not observed (missing); zeros when the page had no row."""
        if week not in self.weeks:
            return None
        return self.pages.get(url, {}).get(week, (0.0, 0.0, None))


def parse_page_weekly(site: str, body: bytes, export_end: date | None) -> SitePanel:
    """A SitePanel from page_weekly.csv. Rows on another host, with a malformed date, a week that
    does not start on Monday, or a negative or unreadable count are skipped and counted."""
    sums: dict[str, dict[date, list[float]]] = {}
    seen: set[date] = set()
    skipped = 0
    for row in csv.DictReader(io.StringIO(body.decode("utf-8", "replace"))):
        week = _day(row.get("week_start"))
        clicks, impressions = _num(row.get("clicks")), _num(row.get("impressions"))
        position = _num(row.get("position"))
        url = _canonical(str(row.get("page") or ""))
        if (
            week is None
            or week.weekday() != 0
            or clicks is None
            or impressions is None
            or clicks < 0
            or impressions < 0
            or url is None
            or site_key(url) != site
        ):
            skipped += 1
            continue
        seen.add(week)
        slot = sums.setdefault(url, {}).setdefault(week, [0.0, 0.0, 0.0, 0.0])
        slot[0] += clicks
        slot[1] += impressions
        if position is not None and position > 0 and impressions > 0:
            slot[2] += position * impressions
            slot[3] += impressions
    if export_end is not None:
        complete = {w for w in seen if w + timedelta(days=6) <= export_end}
    else:
        complete = seen - {max(seen)} if seen else set()
    pages: dict[str, dict[date, Cell]] = {}
    for url, weeks in sums.items():
        cells = {
            w: (c, i, (pw / wi) if wi > 0 else None)
            for w, (c, i, pw, wi) in weeks.items()
            if w in complete
        }
        if cells:
            pages[url] = cells
    return SitePanel(site, frozenset(complete), pages, export_end, skipped)


def export_end(meta: Any) -> date | None:
    """page_weekly.end from meta.json, or None."""
    if not isinstance(meta, dict) or not isinstance(meta.get("page_weekly"), dict):
        return None
    return _day(meta["page_weekly"].get("end"))


@dataclass(frozen=True)
class WindowStats:
    clicks: float  # weekly mean
    impressions: float  # weekly mean
    ctr: float | None  # clicks / impressions over the window
    position: float | None  # impression-weighted


def window_stats(panel: SitePanel, url: str, weeks: Sequence[date]) -> WindowStats | None:
    """Weekly means over `weeks`, or None when any week is not observed."""
    cells = [panel.cell(url, w) for w in weeks]
    if not cells or any(c is None for c in cells):
        return None
    clicks = sum(c[0] for c in cells if c)
    impressions = sum(c[1] for c in cells if c)
    weighted = [(c[2], c[1]) for c in cells if c and c[2] is not None and c[1] > 0]
    weight = sum(w for _, w in weighted)
    return WindowStats(
        clicks / len(cells),
        impressions / len(cells),
        clicks / impressions if impressions > 0 else None,
        sum(p * w for p, w in weighted) / weight if weight > 0 else None,
    )


def position_bucket(position: float | None) -> str:
    if position is None:
        return "none"
    for edge, label in ((3.0, "1-3"), (10.0, "4-10"), (20.0, "11-20")):
        if position <= edge:
            return label
    return ">20"


@dataclass(frozen=True)
class Intervention:
    engine: str
    site: str
    url: str  # canonical
    kind: str
    scope: str | None
    on: date
    refs: tuple[str, ...]
    variant: str | None = None  # e.g. Hermes' model and prompt version
    not_treatment: str | None = None  # why it only contaminates (e.g. rolled back)

    @property
    def key(self) -> tuple[str, str, str, str, date]:
        return (self.engine, self.site, self.url, self.kind, self.on)


@dataclass(frozen=True)
class OpportunityLink:
    code: str
    first_seen: date
    last_seen: date


def build_interventions(
    edits: Iterable[EngineEdit],
    *,
    not_treatment: Mapping[str, str] | None = None,
    variants: Mapping[str, str] | None = None,
) -> tuple[list[Intervention], int]:
    """(interventions, edit records whose URL is not an absolute http(s) URL on their site)."""
    flags = not_treatment or {}
    labels = variants or {}
    grouped: dict[tuple[str, str, str, str, date], list[EngineEdit]] = {}
    unusable = 0
    for edit in edits:
        url = _canonical(edit.url)
        site = site_key(edit.site)
        if url is None or site_key(url) != site:
            unusable += 1
            continue
        grouped.setdefault((edit.engine, site, url, edit.kind, edit.on), []).append(edit)
    out: list[Intervention] = []
    for (engine, site, url, kind, on), members in sorted(grouped.items()):
        refs = tuple(sorted({m.ref for m in members}))
        scopes = sorted({m.scope for m in members if m.scope})
        reason = next((flags[r] for r in refs if r in flags), None)
        variant = next((labels[r] for r in refs if r in labels), None)
        out.append(
            Intervention(
                engine, site, url, kind, scopes[0] if scopes else None, on, refs, variant, reason
            )
        )
    return out, unusable


@dataclass(frozen=True)
class EditEffect:
    intervention: Intervention
    window_weeks: int
    controls: int
    baseline_clicks: float
    baseline_impressions: float
    clicks: float
    impressions: float
    ctr_pp: float | None
    position: float | None
    codes: tuple[str, ...] = ()


@dataclass
class Analysis:
    effects: list[EditEffect] = field(default_factory=list)
    coverage: dict[str, Any] = field(default_factory=dict)


def _windows(on: date, post: int) -> tuple[list[date], list[date]]:
    start = monday(on)
    pre = [start - WEEK * k for k in range(PRE_WEEKS, 0, -1)]
    return pre, [start + WEEK * k for k in range(1, post + 1)]


def _weeks_reason(panel: SitePanel, pre: list[date], post: list[date]) -> str | None:
    first, last = panel.first_week, panel.last_week
    if first is None or last is None or pre[0] < first:
        return "pre_before_export_start"
    if post[-1] > last:
        return "post_not_yet_observed"
    if any(w not in panel.weeks for w in (*pre, *post)):
        return "weeks_missing"
    return None


def _log_gap(a: float, b: float) -> float:
    return abs(math.log1p(a) - math.log1p(b))


class _Stats:
    """Window statistics of every page of a site, computed once per (site, weeks)."""

    def __init__(self, panels: Mapping[str, SitePanel]) -> None:
        self._panels = panels
        self._cache: dict[tuple[str, date, int], dict[str, WindowStats]] = {}

    def of(self, site: str, weeks: list[date]) -> dict[str, WindowStats]:
        key = (site, weeks[0], len(weeks))
        if key not in self._cache:
            panel = self._panels[site]
            self._cache[key] = {
                url: s for url in panel.pages if (s := window_stats(panel, url, weeks)) is not None
            }
        return self._cache[key]


def _codes(
    item: Intervention, links: Mapping[tuple[str, str], Sequence[OpportunityLink]]
) -> tuple[str, ...]:
    """Opportunity codes observed on the URL by the day of the edit (and still observed within
    LINK_GRACE_DAYS before it)."""
    grace = timedelta(days=LINK_GRACE_DAYS)
    return tuple(
        sorted(
            {
                link.code
                for link in links.get((item.site, item.url), ())
                if link.first_seen <= item.on <= link.last_seen + grace
            }
        )
    )


def _did(
    treated: tuple[WindowStats, WindowStats],
    controls: list[tuple[WindowStats, WindowStats]],
) -> tuple[float, float, float | None, float | None]:
    """(clicks, impressions, CTR pp, position) difference-in-differences; CTR and position are
    None when the treated page or every control lacks impressions in a window."""
    (t_pre, t_post) = treated

    def control_mean(values: list[tuple[float | None, float | None]]) -> float | None:
        deltas = [b - a for a, b in values if a is not None and b is not None]
        return statistics.fmean(deltas) if deltas else None

    clicks = (t_post.clicks - t_pre.clicks) - statistics.fmean(
        post.clicks - pre.clicks for pre, post in controls
    )
    impressions = (t_post.impressions - t_pre.impressions) - statistics.fmean(
        post.impressions - pre.impressions for pre, post in controls
    )
    ctr_control = control_mean([(pre.ctr, post.ctr) for pre, post in controls])
    position_control = control_mean([(pre.position, post.position) for pre, post in controls])
    ctr_pp = (
        100 * ((t_post.ctr - t_pre.ctr) - ctr_control)
        if t_post.ctr is not None and t_pre.ctr is not None and ctr_control is not None
        else None
    )
    position = (
        (t_post.position - t_pre.position) - position_control
        if t_post.position is not None
        and t_pre.position is not None
        and position_control is not None
        else None
    )
    return clicks, impressions, ctr_pp, position


def analyse(
    edits: Iterable[EngineEdit],
    panels: Mapping[str, SitePanel],
    *,
    links: Mapping[tuple[str, str], Sequence[OpportunityLink]] | None = None,
    not_treatment: Mapping[str, str] | None = None,
    variants: Mapping[str, str] | None = None,
    windows: Sequence[int] = POST_WEEKS,
    k: int = K_CONTROLS,
    caliper: float = CALIPER,
) -> Analysis:
    """Per-edit difference-in-differences effects for every post window, and the coverage."""
    records = list(edits)
    interventions, unusable = build_interventions(
        records, not_treatment=not_treatment, variants=variants
    )
    on_page: dict[tuple[str, str], list[Intervention]] = {}
    on_site: dict[str, list[Intervention]] = {}
    for item in interventions:
        on_page.setdefault((item.site, item.url), []).append(item)
        on_site.setdefault(item.site, []).append(item)
    stats = _Stats(panels)

    def effect(item: Intervention, post_weeks: int) -> EditEffect | str:
        """The edit's effect over `post_weeks`, or the reason it is excluded."""
        if item.not_treatment:
            return item.not_treatment
        panel = panels.get(item.site)
        if panel is None:
            return "site_not_exported"
        if item.url not in panel.pages:
            return "not_in_export"
        pre, post = _windows(item.on, post_weeks)
        reason = _weeks_reason(panel, pre, post)
        if reason:
            return reason
        start, end = pre[0], post[-1] + timedelta(days=6)
        if any(
            other.key != item.key and start <= other.on <= end
            for other in on_page[(item.site, item.url)]
        ):
            return "overlapping_edit"
        before, after = stats.of(item.site, pre), stats.of(item.site, post)
        treated = (before[item.url], after[item.url])
        busy = {other.url for other in on_site[item.site] if start <= other.on <= end}
        bucket = position_bucket(treated[0].position)
        candidates: list[tuple[float, str]] = []
        for url, base in before.items():
            if url in busy or url not in after or position_bucket(base.position) != bucket:
                continue
            gaps = (
                _log_gap(base.clicks, treated[0].clicks),
                _log_gap(base.impressions, treated[0].impressions),
            )
            if max(gaps) <= caliper:
                candidates.append((sum(gaps), url))
        chosen = [url for _, url in sorted(candidates)[:k]]
        if not chosen:
            return "no_controls"
        clicks, impressions, ctr_pp, position = _did(
            treated, [(before[url], after[url]) for url in chosen]
        )
        return EditEffect(
            item,
            post_weeks,
            len(chosen),
            treated[0].clicks,
            treated[0].impressions,
            clicks,
            impressions,
            ctr_pp,
            position,
            _codes(item, links or {}),
        )

    excluded: dict[int, dict[str, int]] = {w: {} for w in windows}
    effects: list[EditEffect] = []
    for item in interventions:
        for post_weeks in windows:
            outcome = effect(item, post_weeks)
            if isinstance(outcome, str):
                excluded[post_weeks][outcome] = excluded[post_weeks].get(outcome, 0) + 1
            else:
                effects.append(outcome)
    return Analysis(effects, _coverage(records, interventions, unusable, effects, excluded))


def _coverage(
    records: list[EngineEdit],
    interventions: list[Intervention],
    unusable: int,
    effects: list[EditEffect],
    excluded: dict[int, dict[str, int]],
) -> dict[str, Any]:
    engines: dict[str, dict[str, Any]] = {}
    for record in records:
        slot = engines.setdefault(
            record.engine,
            {
                "engine": record.engine,
                "edit_records": 0,
                "edits": 0,
                "first_day": record.on.isoformat(),
                "last_day": record.on.isoformat(),
            },
        )
        slot["edit_records"] += 1
        slot["first_day"] = min(slot["first_day"], record.on.isoformat())
        slot["last_day"] = max(slot["last_day"], record.on.isoformat())
    for item in interventions:
        engines[item.engine]["edits"] += 1
    analysable: dict[int, int] = dict.fromkeys(excluded, 0)
    for found in effects:
        analysable[found.window_weeks] += 1
    return {
        "edit_records": len(records),
        "edits": len(interventions),
        "unusable_url": unusable,
        "engines": [engines[name] for name in sorted(engines)],
        "windows": [
            {
                "window_weeks": w,
                "analysable": analysable[w],
                "excluded": dict(sorted(excluded[w].items())),
            }
            for w in excluded
        ],
    }


DIMENSIONS = (
    "engine",
    "engine_kind",
    "engine_scope",
    "site",
    "opportunity_code",
    "hermes_variant",
)


def _group_keys(effect: EditEffect) -> list[tuple[str, str | None, str]]:
    item = effect.intervention
    keys: list[tuple[str, str | None, str]] = [
        ("engine", item.engine, item.engine),
        ("engine_kind", item.engine, item.kind),
        ("engine_scope", item.engine, item.scope or "unmapped"),
        ("site", None, item.site),
    ]
    keys += [("opportunity_code", None, code) for code in effect.codes]
    if item.engine == "hermes" and item.variant:
        keys.append(("hermes_variant", "hermes", item.variant))
    return keys


def summarize(effects: Iterable[EditEffect]) -> list[dict[str, Any]]:
    """Per (dimension, engine, group, window): n, baseline and the four effect intervals."""
    groups: dict[tuple[int, str, str, int], dict[str, Any]] = {}
    for effect in effects:
        for dimension, engine, group in _group_keys(effect):
            slot = groups.setdefault(
                (DIMENSIONS.index(dimension), engine or "", group, effect.window_weeks),
                {
                    "dimension": dimension,
                    "engine": engine,
                    "group": group,
                    "baseline": [],
                    "baseline_impressions": [],
                    "clicks": [],
                    "impressions": [],
                    "ctr_pp": [],
                    "position": [],
                },
            )
            slot["baseline"].append(effect.baseline_clicks)
            slot["baseline_impressions"].append(effect.baseline_impressions)
            slot["clicks"].append(effect.clicks)
            slot["impressions"].append(effect.impressions)
            if effect.ctr_pp is not None:
                slot["ctr_pp"].append(effect.ctr_pp)
            if effect.position is not None:
                slot["position"].append(effect.position)
    rows: list[dict[str, Any]] = []
    for (_, _, _, window), slot in sorted(groups.items()):
        rows.append(
            {
                "dimension": slot["dimension"],
                "engine": slot["engine"],
                "group": slot["group"],
                "window_weeks": window,
                "n": len(slot["clicks"]),
                "baseline_clicks_per_week": round(statistics.fmean(slot["baseline"]), 3),
                "baseline_impressions_per_week": round(
                    statistics.fmean(slot["baseline_impressions"]), 3
                ),
                "clicks_per_week": learning.interval(slot["clicks"]),
                "impressions_per_week": learning.interval(slot["impressions"]),
                "ctr_pp": learning.interval(slot["ctr_pp"]),
                # Negative is better (closer to the top).
                "position": learning.interval(slot["position"], lower_is_better=True),
            }
        )
    return rows


@dataclass(frozen=True)
class HoldoutUnit:
    opportunity_id: str
    site: str
    target: str
    code: str
    holdout: bool
    anchor: date


def compare_holdouts(
    units: Iterable[HoldoutUnit],
    panels: Mapping[str, SitePanel],
    edits: Iterable[EngineEdit],
    *,
    windows: Sequence[int] = POST_WEEKS,
) -> dict[str, Any]:
    """Held-out vs dispatched opportunities, compared by assignment (intention to treat).

    Outcome per opportunity: weekly clicks on its URL over the post weeks after the anchor week
    minus the PRE_WEEKS before it. A held-out URL that any engine edited from the anchor day to
    the end of the post window is contaminated: excluded and counted. Dispatched opportunities
    stay whether or not an edit landed (how many did is reported): it is the assignment that
    randomization makes comparable. Effect = mean(dispatched) - mean(held out), Welch 90%."""
    edit_days: dict[tuple[str, str], list[date]] = {}
    for edit in edits:
        url = _canonical(edit.url)
        if url is not None:
            edit_days.setdefault((site_key(edit.site), url), []).append(edit.on)
    ordered = sorted(units, key=lambda u: (u.site, u.target, u.code, u.opportunity_id))

    def outcome(unit: HoldoutUnit, post_weeks: int) -> tuple[float, bool] | str:
        """(click change, edited in the window) or the reason the unit is excluded."""
        site, url = site_key(unit.site), _canonical(unit.target)
        if url is None or site_key(url) != site:
            return "unusable_url"
        panel = panels.get(site)
        if panel is None:
            return "site_not_exported"
        if url not in panel.pages:
            return "not_in_export"
        pre, post = _windows(unit.anchor, post_weeks)
        reason = _weeks_reason(panel, pre, post)
        if reason:
            return reason
        end = post[-1] + timedelta(days=6)
        touched = any(unit.anchor <= day <= end for day in edit_days.get((site, url), ()))
        if unit.holdout and touched:
            return "contaminated"
        before, after = window_stats(panel, url, pre), window_stats(panel, url, post)
        if before is None or after is None:
            return "weeks_missing"
        return after.clicks - before.clicks, touched

    rows: list[dict[str, Any]] = []
    by_code: dict[tuple[str, int], dict[bool, list[float]]] = {}
    for post_weeks in windows:
        arms: dict[bool, list[float]] = {True: [], False: []}
        excluded: dict[str, int] = {}
        edited = 0
        for unit in ordered:
            result = outcome(unit, post_weeks)
            if isinstance(result, str):
                excluded[result] = excluded.get(result, 0) + 1
                continue
            delta, touched = result
            arms[unit.holdout].append(delta)
            by_code.setdefault((unit.code, post_weeks), {True: [], False: []})[unit.holdout].append(
                delta
            )
            edited += int(touched)
        rows.append(
            {
                "window_weeks": post_weeks,
                "holdout": len(arms[True]),
                "dispatched": len(arms[False]),
                "dispatched_edited": edited,
                "contaminated": excluded.get("contaminated", 0),
                "excluded": dict(sorted(excluded.items())),
                "clicks_per_week": learning.difference(arms[False], arms[True]),
            }
        )
    return {
        "windows": rows,
        "by_code": [
            {
                "code": code,
                "window_weeks": window,
                "clicks_per_week": learning.difference(arms[False], arms[True]),
            }
            for (code, window), arms in sorted(by_code.items())
        ],
    }


@dataclass(frozen=True)
class PanelRead:
    site: str
    status: str  # read | not_published | failed
    detail: str = ""
    pages: int = 0
    weeks: tuple[str, str] | None = None
    export_end: str | None = None


_cache: repo_files.Cache = {}


async def load_panels(
    settings: Settings, sites: Iterable[str]
) -> tuple[dict[str, SitePanel], list[PanelRead]]:
    """Each site's SitePanel from ACE's committed Search Console export, and how each read went.

    Read-only, bounded (repo_files.MAX_BYTES), cached for CACHE_SECONDS, fail-soft per site: a
    site without page_weekly.csv is "not_published"; a failed read is "failed" with the reason."""
    client = shared_client("gsc-weekly", timeout=30.0)
    gate = asyncio.Semaphore(CONCURRENCY)
    repo = settings.coordination_ace_repo
    token = settings.coordination_token

    async def read(path: str) -> tuple[int, bytes | None, str]:
        async with gate:
            try:
                status, body = await repo_files.fetch_bounded(
                    client,
                    repo_files.raw_url(repo, path),
                    token,
                    cache=_cache,
                    cache_seconds=CACHE_SECONDS,
                )
            except (httpx.HTTPError, ExportTooLarge, ValueError) as exc:
                return 0, None, f"{type(exc).__name__}: {str(exc)[:160]}"
            return status, body, "" if status in (200, 404) else f"HTTP {status}"

    names = sorted({site_key(s) for s in sites} - {""})
    results = await asyncio.gather(
        *(
            read(path.format(site=name))
            for name in names
            for path in (GSC_WEEKLY_PATH, GSC_META_PATH)
        )
    )
    panels: dict[str, SitePanel] = {}
    reads: list[PanelRead] = []
    for index, name in enumerate(names):
        (status, body, error), (meta_status, meta_body, _) = results[2 * index : 2 * index + 2]
        if error:
            reads.append(PanelRead(name, "failed", error))
            continue
        if status == 404:
            reads.append(PanelRead(name, "not_published"))
            continue
        try:
            meta = json.loads(meta_body or b"") if meta_status == 200 else None
        except ValueError:
            meta = None
        panel = parse_page_weekly(name, body or b"", export_end(meta))
        panels[name] = panel
        first, last = panel.first_week, panel.last_week
        reads.append(
            PanelRead(
                name,
                "read",
                "" if meta else "meta.json unreadable: newest week treated as partial",
                len(panel.pages),
                (first.isoformat(), last.isoformat()) if first and last else None,
                panel.export_end.isoformat() if panel.export_end else None,
            )
        )
    return panels, reads
