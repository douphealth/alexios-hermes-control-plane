"""services/causal.py: matched-control difference-in-differences on weekly page data. Every panel
here is a labelled fixture built in the test; expected effects are computed by hand from it."""

import random
from datetime import date, timedelta

import pytest
from learning_fixtures import EDIT_DAY, EDIT_WEEK, SITE, WEEKS, controls, edit, panel, series

from alexios_hermes_control_plane.services import causal, learning
from alexios_hermes_control_plane.services.engine_logs import EngineEdit


def window(result: causal.Analysis, weeks: int) -> dict[str, object]:
    return next(w for w in result.coverage["windows"] if w["window_weeks"] == weeks)


def test_recovers_the_effect_net_of_the_shared_shock() -> None:
    pages = {"/treated/": series((10, 100, 5.0), (25, 250, 4.0)), **controls()}
    result = causal.analyse([edit("/treated/")], {SITE: panel(pages)})
    assert [e.window_weeks for e in result.effects] == [1, 2, 4]
    for effect in result.effects:
        assert effect.controls == causal.K_CONTROLS
        assert effect.baseline_clicks == 10 and effect.baseline_impressions == 100
        assert effect.clicks == pytest.approx((25 - 10) - (15 - 10))
        assert effect.impressions == pytest.approx((250 - 100) - (150 - 100))
        assert effect.ctr_pp == pytest.approx(0.0)  # CTR is 10% throughout
        assert effect.position == pytest.approx((4.0 - 5.0) - 0.0)
    assert window(result, 1) == {"window_weeks": 1, "analysable": 1, "excluded": {}}


def test_controls_are_nearest_within_the_caliper_and_position_bucket() -> None:
    pages = {
        "/treated/": series((10, 100, 5.0), (20, 200, 5.0)),
        "/near/": series((11, 110, 6.0), (11, 110, 6.0)),
        "/twice/": series((20, 200, 5.0), (40, 400, 5.0)),  # gap log(21/11) < 0.7
        "/huge/": series((1000, 10000, 5.0), (0, 10000, 5.0)),  # outside the caliper
        "/top/": series((10, 100, 1.5), (0, 100, 1.5)),  # position bucket 1-3, not 4-10
    }
    result = causal.analyse([edit("/treated/")], {SITE: panel(pages)}, windows=(1,))
    (effect,) = result.effects
    assert effect.controls == 2  # /near/ and /twice/ only
    assert effect.clicks == pytest.approx(10 - (0 + 20) / 2)
    alone = causal.analyse(
        [edit("/treated/")], {SITE: panel({k: pages[k] for k in ("/treated/", "/huge/")})}
    )
    assert alone.effects == [] and window(alone, 1)["excluded"] == {"no_controls": 1}


def test_a_page_edited_in_the_window_is_never_a_control() -> None:
    pages = {"/treated/": series((10, 100, 5.0), (25, 250, 5.0)), **controls(3)}
    other = [edit(f"/control-{i}/", WEEKS[2], engine="aeo", kind="faq_schema") for i in range(2)]
    result = causal.analyse([edit("/treated/"), *other], {SITE: panel(pages)}, windows=(1,))
    treated = [e for e in result.effects if e.intervention.url.endswith("/treated/")]
    assert [e.controls for e in treated] == [1]  # control-0 and control-1 were edited by aeo
    edited = [edit(f"/control-{i}/", WEEKS[7], engine="hermes", kind="TITLE") for i in range(3)]
    gone = causal.analyse([edit("/treated/"), *edited], {SITE: panel(pages)}, windows=(1, 4))
    # The treated page keeps its 1-week window (the hermes edits come later); in the 4-week
    # window every page is edited, so no edit there has a control.
    assert [(e.window_weeks, e.controls) for e in gone.effects] == [(1, 3)]
    assert window(gone, 4)["excluded"] == {"no_controls": 4}


def test_another_edit_on_the_url_dirties_only_the_windows_it_falls_in() -> None:
    pages = {"/treated/": series((10, 100, 5.0), (25, 250, 5.0)), **controls()}
    later = edit("/treated/", WEEKS[8] + timedelta(days=1), engine="aeo", kind="internal_links")
    result = causal.analyse([edit("/treated/"), later], {SITE: panel(pages)})
    first = [e.window_weeks for e in result.effects if e.intervention.engine == "ace"]
    assert first == [1, 2]  # the 4-week window reaches the aeo edit in week 8
    assert window(result, 4)["excluded"]["overlapping_edit"] == 1
    # The same edit key reported twice is one edit, not an overlap.
    twice = causal.analyse(
        [edit("/treated/", ref="a"), edit("/treated/", ref="b")], {SITE: panel(pages)}
    )
    assert twice.coverage["edit_records"] == 2 and twice.coverage["edits"] == 1
    assert len(twice.effects) == 3 and twice.effects[0].intervention.refs == ("a", "b")


def test_missing_weeks_are_missing_not_zero() -> None:
    pages = {"/treated/": series((10, 100, 5.0), (25, 250, 5.0)), **controls()}
    complete = panel(pages)
    # A page absent from an observed week had no impressions that week: zero, not missing.
    assert complete.cell("x.test/control-0/", WEEKS[0]) == (10, 100, 5.0)
    assert complete.cell("x.test/nowhere/", WEEKS[0]) == (0.0, 0.0, None)
    # A week with no row at all for the site is not observed.
    holed = {p: {k: v for k, v in s.items() if k != 3} for p, s in pages.items()}
    gap = panel(holed)
    assert WEEKS[3] not in gap.weeks and gap.cell("x.test/control-0/", WEEKS[3]) is None
    result = causal.analyse([edit("/treated/")], {SITE: gap})
    assert result.effects == [] and window(result, 1)["excluded"] == {"weeks_missing": 1}


def test_window_boundaries_and_export_coverage() -> None:
    pages = {"/treated/": series((10, 100, 5.0), (25, 250, 5.0)), **controls()}
    panels = {SITE: panel(pages)}
    early = causal.analyse([edit("/treated/", WEEKS[2])], panels)
    assert window(early, 1)["excluded"] == {"pre_before_export_start": 1}
    late = causal.analyse([edit("/treated/", WEEKS[9])], panels)
    assert [e.window_weeks for e in late.effects] == [1, 2]
    assert window(late, 4)["excluded"] == {"post_not_yet_observed": 1}
    elsewhere = causal.analyse(
        [
            edit("/unseen/"),
            EngineEdit("ace", "y.test", "https://y.test/a/", "k", None, EDIT_DAY, "r"),
        ],
        panels,
    )
    assert window(elsewhere, 1)["excluded"] == {"not_in_export": 1, "site_not_exported": 1}
    bad = causal.analyse([edit("/treated/"), edit("relative/path")], panels)
    assert bad.coverage["unusable_url"] == 1 and bad.coverage["edits"] == 1


def test_parse_keeps_only_complete_observed_weeks_on_the_site() -> None:
    pages = {"/a/": {k: (1.0, 10.0, 3.0) for k in range(len(WEEKS))}}
    extra = (
        f"https://sub.{SITE}/a/,{WEEKS[0]},5,50,2\n"  # another host
        f"https://{SITE}/a/,{WEEKS[0] + timedelta(days=1)},5,50,2\n"  # not a Monday
        f"https://{SITE}/a/,not-a-date,5,50,2\n"
        f"https://{SITE}/a/,{WEEKS[0]},-1,50,2\n"
        f"https://www.{SITE}/a/?utm=x#frag,{WEEKS[0]},2,30,6\n"  # same page, merged
    )
    parsed = panel(pages, extra=extra)
    assert parsed.skipped_rows == 4
    assert parsed.cell("x.test/a/", WEEKS[0]) == (3.0, 40.0, pytest.approx((3 * 10 + 6 * 30) / 40))
    assert parsed.weeks == frozenset(WEEKS)
    partial = panel(pages, end=WEEKS[-1] + timedelta(days=3))
    assert partial.weeks == frozenset(WEEKS[:-1])
    no_meta = panel(pages, end=None)  # the newest week may be partial: dropped
    assert no_meta.weeks == frozenset(WEEKS[:-1])
    assert causal.export_end({"page_weekly": {"start": "2026-08-03", "end": "2026-12-06"}}) == (
        date(2026, 12, 6)
    )
    assert causal.export_end({"page_weekly": "x"}) is None and causal.export_end([]) is None


def test_ctr_and_position_are_missing_without_impressions() -> None:
    pages = {
        "/treated/": series((0, 0, 0), (2, 20, 8.0)),  # no impressions before the edit
        **{f"/zero-{i}/": series((0, 0, 0), (0, 5, 30.0)) for i in range(3)},
        # Keeps every week observed; far outside the caliper, so never a control.
        "/busy/": {k: (500.0, 5000.0, 2.0) for k in range(len(WEEKS))},
    }
    result = causal.analyse([edit("/treated/")], {SITE: panel(pages)}, windows=(1,))
    (effect,) = result.effects
    assert effect.controls == 3 and effect.baseline_clicks == 0
    assert effect.ctr_pp is None and effect.position is None
    assert effect.clicks == pytest.approx(2.0) and effect.impressions == pytest.approx(20 - 5)


def test_results_do_not_depend_on_input_order() -> None:
    pages = {
        f"/t-{i}/": series((10 + i, 100 + 10 * i, 5.0), (20 + 2 * i, 200, 5.0)) for i in range(6)
    }
    pages.update(controls(8))
    edits = [edit(f"/t-{i}/", WEEKS[EDIT_WEEK] + timedelta(days=i % 3)) for i in range(6)]
    first = causal.analyse(edits, {SITE: panel(pages)})
    shuffled = edits[:]
    random.Random(7).shuffle(shuffled)
    second = causal.analyse(shuffled, {SITE: panel(pages)})
    assert first.effects == second.effects and first.coverage == second.coverage
    assert causal.summarize(first.effects) == causal.summarize(reversed(second.effects))


def test_groups_get_intervals_only_from_min_n_edits() -> None:
    pages = {f"/t-{i}/": series((10, 100, 5.0), (20 + i, 200, 5.0)) for i in range(5)}
    pages.update(controls())
    edits = [edit(f"/t-{i}/") for i in range(4)] + [edit("/t-4/", engine="aeo", kind="faq_schema")]
    result = causal.analyse(edits, {SITE: panel(pages)}, windows=(1,))
    rows = {(r["dimension"], r["engine"], r["group"]): r for r in causal.summarize(result.effects)}
    kind = rows[("engine_kind", "ace", "box_added")]
    assert kind["n"] == 4 and kind["clicks_per_week"]["verdict"] == "INSUFFICIENT_DATA"
    site = rows[("site", None, SITE)]
    expected = learning.interval([(20 + i - 10) - 5 for i in range(5)])
    assert site["n"] == 5 and site["clicks_per_week"] == expected
    assert site["clicks_per_week"]["verdict"] == "IMPROVED"
    assert site["baseline_clicks_per_week"] == 10 and site["baseline_impressions_per_week"] == 100
    assert rows[("engine_scope", "aeo", "unmapped")]["n"] == 1


def test_hermes_variants_links_and_rolled_back_changes() -> None:
    pages = {f"/t-{i}/": series((10, 100, 5.0), (20, 200, 5.0)) for i in range(3)}
    pages.update(controls())
    edits = [
        edit("/t-0/", engine="hermes", kind="TITLE", ref="hermes:m0"),
        edit("/t-1/", engine="hermes", kind="TITLE", ref="hermes:m1"),
        edit("/t-2/", engine="hermes", kind="TITLE", ref="hermes:m2"),
    ]
    links = {
        (SITE, "x.test/t-0/"): [causal.OpportunityLink("LOW_CTR", WEEKS[4], WEEKS[5])],
        (SITE, "x.test/t-1/"): [causal.OpportunityLink("LOW_CTR", WEEKS[0], WEEKS[1])],  # stale
    }
    result = causal.analyse(
        edits,
        {SITE: panel(pages)},
        links=links,
        not_treatment={"hermes:m2": "rolled_back"},
        variants={
            "hermes:m0": "fixture-model / prompt v1",
            "hermes:m1": "fixture-model / prompt v1",
        },
        windows=(1,),
    )
    assert window(result, 1)["excluded"] == {"rolled_back": 1}
    assert [e.codes for e in result.effects] == [("LOW_CTR",), ()]
    rows = causal.summarize(result.effects)
    assert {r["dimension"] for r in rows} == {
        "engine",
        "engine_kind",
        "engine_scope",
        "site",
        "opportunity_code",
        "hermes_variant",
    }
    variant = next(r for r in rows if r["dimension"] == "hermes_variant")
    assert variant["group"] == "fixture-model / prompt v1" and variant["n"] == 2


def test_holdouts_compare_by_assignment_and_drop_contaminated_ones() -> None:
    gains = {f"/h-{i}/": 1.0 * i for i in range(6)} | {f"/d-{i}/": 5.0 + i for i in range(6)}
    pages = {p: series((10, 100, 5.0), (10 + g, 100, 5.0)) for p, g in gains.items()}
    units = [
        causal.HoldoutUnit(
            f"o{p}", SITE, f"https://{SITE}{p}", "LOW_CTR", p.startswith("/h"), EDIT_DAY
        )
        for p in sorted(gains)
    ]
    edits = [edit("/h-5/", EDIT_DAY + timedelta(days=9)), edit("/d-0/", EDIT_DAY)]
    result = causal.compare_holdouts(units, {SITE: panel(pages)}, edits, windows=(1, 4))
    one = result["windows"][0]
    assert (one["holdout"], one["dispatched"], one["contaminated"]) == (5, 6, 1)
    assert one["dispatched_edited"] == 1 and one["excluded"] == {"contaminated": 1}
    expected = learning.difference([5.0 + i for i in range(6)], [1.0 * i for i in range(5)])
    assert one["clicks_per_week"] == expected and expected["verdict"] == "IMPROVED"
    four = result["windows"][1]
    assert four["contaminated"] == 1 and four["holdout"] == 5
    assert [row["code"] for row in result["by_code"]] == ["LOW_CTR", "LOW_CTR"]


def test_difference_interval() -> None:
    assert learning.difference([1, 2, 3, 4], [1, 2, 3, 4, 5])["verdict"] == "INSUFFICIENT_DATA"
    same = learning.difference([1, 2, 3, 4, 5], [1, 2, 3, 4, 5])
    assert same["mean"] == 0 and same["verdict"] == "INCONCLUSIVE"
    assert same["n_treated"] == 5 and same["n_control"] == 5
    flat = learning.difference([3.0] * 5, [1.0] * 6)
    assert flat["mean"] == flat["low"] == flat["high"] == 2.0 and flat["verdict"] == "IMPROVED"
