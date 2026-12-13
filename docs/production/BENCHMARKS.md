# Benchmarks

Measured results only. Each entry gives the command, the data and its limits. Nothing here is a
production traffic, ranking or revenue claim.

## Routine inference: analysis reuse on real Search Console history

`scripts/benchmark_inference.py` replays real GSC exports through the reuse policies as a daily
portfolio schedule and counts the model calls each policy makes (5 per fresh analysis:
3 specialists, verifier, judge; 0 per reused analysis).

- Data: the amazon-optimization repository's `data/gsc/<site>/daily.csv` and `page_weekly.csv`
  for 9 portfolio sites, daily rows 2026-09-09..2026-12-07. 35 daily runs whose 28-day windows
  end 2026-11-03..2026-12-07 (each needs 56 days of history: current plus previous window).
- Before: exact-input reuse only (the code this branch replaces). The GSC window rolls daily, so
  no daily run ever matched an earlier one.
- After: exact-input reuse, then immaterial-change reuse against the latest original analysis
  (`services/materiality.py`, materiality-v3, 72h).

| Policy | Fresh analyses | Model calls | Reduction |
|---|---:|---:|---:|
| Before (exact only) | 35 | 175 | |
| After, materiality-v2 (raw thresholds, no noise floors) | 32 | 160 | 8.6% |
| After, materiality-v3 (noise floors), 72h | 21 | 105 | **40.0%** |
| After, materiality-v3, 168h | 21 | 105 | 40.0% |

Why v3: under v2, 118 of the triggers were position moves on sites with 28 to 52 impressions in
the window (one query moves the average by whole pages) and +/-1 drifts at positions around 50,
where click-through is flat. v3 counts a position change only with at least 100 impressions in
both windows and above max(1.0, 10% of the position) for totals or max(2.0, 10%) for top pages,
and builds the top-5 set from pages with at least 5 clicks. The 21 remaining fresh analyses
are real movements: sustained position gains of 10 or more on two sites, a 23% click drop with
the average position sliding from 16.6 to 25.8 on another, and top-page swaps.

### With GA4 and Bing export evidence in every run

The same replay with `--exports=<dir>` adds the GA4/Bing evidence Hermes now collects
(`activities/ace_exports.py`), rebuilt for each simulated day from the ACE exports as they stood
that day (60 export files, 9 sites; Bing crawl-issue lists have no history and are held at the
current snapshot).

| Materiality rule for the GA4/Bing kinds | Fresh analyses | Model calls | Reduction |
|---|---:|---:|---:|
| Raw daily counters (20% + floors) | 33 | 165 | 5.7% |
| Bing crawl counters as 7-day means | 25 | 125 | 28.6% |
| Findings changed (appear or clear) | 26 | 130 | 25.7% |
| **New findings only (shipped)** | **23** | **115** | **34.3%** |

Bing's crawl counters are daily snapshots (`crawl_errors` 40 -> 129 between consecutive days), so
comparing them raw re-ran the analysis almost every day. The models see GA4/Bing evidence only as
one-line summaries while the deterministic detectors (`services/pathways.py`) watch the values, so
the shipped rule treats these kinds as material only when a detector finds something the original
analysis did not have (or an export goes stale / a 28-day comparison becomes possible); a cleared
finding needs no model work and its opportunity is superseded deterministically. The 2 extra fresh
analyses against GSC-only (23 vs 21) are new findings: GA4 organic drops and Bing click drops.

Not reached: the 70-90% target for routine inference. On this period the portfolio-level design
reaches 40%. The next lever is measured but not implemented: re-analysing only the sites whose own
evidence changed materially would cut site-analyses (the unit that sizes the portfolio prompt)
from 315 to 95 (69.8%) at 72h, or to 66 (79.0%) at 168h.

Limits: top queries are left out (the exports keep no history for them), technical and index
evidence are held constant (any change there forces a fresh analysis), page rows are weekly
aggregates.

Reproduce (the exports are business data: keep them out of the repository):

```bash
mkdir -p /tmp/gsc && cd /tmp/gsc
for s in <site> ...; do mkdir -p $s; for f in daily.csv page_weekly.csv; do
  gh api "repos/douphealth/amazon-optimization/contents/data/gsc/$s/$f" \
    -H "Accept: application/vnd.github.raw" > $s/$f; done; done
python scripts/benchmark_inference.py /tmp/gsc [--exports=/tmp/ace] [--material-hours=168] [--json]
# /tmp/ace: data/ga4/<site>/{meta.json,daily.csv,page_weekly.csv} and
#           data/bing/<site>/{meta.json,daily.csv,crawl.csv,crawl_issues.csv}, fetched the same way
```

## Per-call savings that need production traffic to measure

The gateway records every decision in `inference_attempts`, so these are measured in production
rather than estimated here:

- `CACHE_HIT` / `SHARED_HIT`: identical requests answered without a provider call;
- `SKIPPED`: deterministic routes (a specialist with none of the evidence kinds it reads, the
  verifier with no findings);
- `REFUSED`: calls a budget, cap or open circuit stopped.

```sql
SELECT state, role, count(*), sum(coalesce(cost_usd, 0)) AS usd
FROM inference_attempts WHERE created_at > now() - interval '7 days'
GROUP BY 1, 2 ORDER BY 1, 2;
```

## Earlier benchmarks

`scripts/benchmark_efficiency.py` (fixture benchmark, not production numbers): model calls per
portfolio run against fixture doubles, and the shared PostgreSQL pool against a connection per
call.
