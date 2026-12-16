"""Labelled fixture panels for the learning tests: a weekly Search Console export of x.test (a
reserved test domain) built in code, so every expected effect can be computed by hand."""

from datetime import date, timedelta

from alexios_hermes_control_plane.services import causal
from alexios_hermes_control_plane.services.engine_logs import EngineEdit

SITE = "x.test"
WEEKS = [date(2026, 9, 7) + timedelta(weeks=k) for k in range(12)]  # Mondays
EDIT_WEEK = 5  # pre = weeks 1-4, post = weeks 6, 6-7, 6-9
EDIT_DAY = WEEKS[EDIT_WEEK] + timedelta(days=2)  # a Wednesday
END = WEEKS[-1] + timedelta(days=6)

Series = dict[int, tuple[float, float, float]]


def series(pre: tuple[float, float, float], post: tuple[float, float, float]) -> Series:
    """Weekly (clicks, impressions, position): `pre` before the edit week, `post` after; the edit
    week itself gets a spike that the method must ignore."""
    out = {k: pre for k in range(EDIT_WEEK)}
    out[EDIT_WEEK] = (999.0, 9999.0, 1.0)
    out.update({k: post for k in range(EDIT_WEEK + 1, len(WEEKS))})
    return out


def csv_body(pages: dict[str, Series], extra: str = "") -> bytes:
    lines = ["page,week_start,clicks,impressions,position"]
    for page, weeks in sorted(pages.items()):
        for index, (clicks, impressions, position) in sorted(weeks.items()):
            if impressions <= 0:
                continue  # Search Console exports only pages with impressions
            lines.append(f"https://{SITE}{page},{WEEKS[index]},{clicks},{impressions},{position}")
    return ("\n".join(lines) + "\n" + extra).encode()


def panel(pages: dict[str, Series], end: date | None = END, extra: str = "") -> causal.SitePanel:
    return causal.parse_page_weekly(SITE, csv_body(pages, extra), end)


def edit(
    path: str, on: date = EDIT_DAY, engine: str = "ace", kind: str = "box_added", ref: str = ""
) -> EngineEdit:
    return EngineEdit(
        engine, SITE, f"https://{SITE}{path}", kind, None, on, ref or f"{engine}:{path}:{on}:{kind}"
    )


def controls(count: int = 6, pre: float = 10, post: float = 15) -> dict[str, Series]:
    # The shared shock: every control gains 5 clicks and 50 impressions a week.
    return {
        f"/control-{i}/": series((pre, pre * 10, 5.0), (post, post * 10, 5.0)) for i in range(count)
    }
