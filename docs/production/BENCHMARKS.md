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
reaches 40%. Per-site analysis (next section, now implemented) cuts the site-analyses that size the
prompts, not the number of model calls.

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

## Per-site incremental analysis (`per-site-analysis-v1`)

`--per-site` replays the same 35 days through the decision chain the workflow runs under the
marker, with the production functions: exact reuse (20h), then whole-run immaterial reuse against
original analyses that carried no site, then `services/site_analysis.plan`, which compares each
site with its own latest original analysis. No site changed: reuse. Some changed: only those sites
are re-analysed (5 calls, the specialists see only their evidence) and the others' findings are
carried. All changed: a full analysis. A site-analysis is one site's evidence in one analysis; the
specialist context is the JSON the three specialists receive (`_compact_context_for_role`).

| Mode (materiality window) | Policy | Model calls | Site-analyses | Specialist context (bytes) |
|---|---|---:|---:|---:|
| GSC only (72h) | Before: exact reuse only | 175 | 315 | |
| | Portfolio-level materiality-v3 | 105 | 189 | 776,219 |
| | **Per-site** | **140** (+33.3%) | **95** (-49.7%) | **438,603** (-43.5%) |
| With `--exports` (72h) | Before: exact reuse only | 175 | 315 | |
| | Portfolio-level materiality-v3 | 115 | 207 | 958,997 |
| | **Per-site** | **145** (+26.1%) | **103** (-50.2%) | **522,839** (-45.5%) |
| GSC only (168h) | Portfolio-level | 105 | 189 | 776,219 |
| | Per-site | 145 (+38.1%) | 66 (-65.1%) | 327,659 (-57.8%) |
| With `--exports` (168h) | Portfolio-level | 115 | 207 | 958,997 |
| | Per-site | 135 (+17.4%) | 73 (-64.7%) | 388,844 (-59.5%) |

Percentages compare with the portfolio-level policy. Against the exact-reuse baseline (175 calls,
315 site-analyses) per-site at 72h is -20.0% calls and -69.8% site-analyses (GSC only), -17.1% and
-67.3% with the exports: the site-analyses match the per-site upper bound measured earlier.

What the numbers say, as measured:

- Per-site analysis halves the evidence the models read but makes **more** model calls. Each
  site's own 72h refresh window expires on a different day, so a portfolio-level full refresh every
  few days becomes a small partial run almost every day: 28 of 35 days call the models (21 under
  portfolio-level), and 68 of the 95 site re-analyses are window expiries, 27 are material changes
  (GSC only, 72h; outcomes: 2 full, 26 partial, 4 per-site reuses, 3 whole-run reuses).
- Carried findings rarely survive in a daily schedule. A carried finding needs every evidence id
  it cites to be current, and GSC and GA4/Bing evidence ids are content hashes of a window that
  rolls daily: of 157 carried site-runs (GSC only, 72h), 0 had their GSC summary or top-page ids
  still current; technical-probe ids were current in 157 of 157. So unchanged sites contribute only
  findings that cite technical evidence alone; the rest are dropped and counted
  (`findings_dropped` in the run's `site_analysis`), never re-attached to new evidence.
- Whether per-site saves money therefore depends on tokens per call: it removes about half of the
  specialists' evidence while adding a fixed per-call cost (system prompt, schema, objective; the
  stable prefix that provider prompt caching serves, next section) and more judge and verifier
  calls and output. That trade needs production token counts (`inference_attempts`); this replay
  has no model outputs. It therefore ships **off** (`ANALYSIS_PER_SITE_ENABLED=false`, the
  portfolio-level policy). Turn it on for a trial week and compare the week's
  `inference_attempts` input and output tokens and cost against the week before; keep it only if
  the cost per run fell.

Limits: as above (no top-query history, technical and index evidence held constant, weekly page
rows); every run that calls the models is counted as 5 calls (a role with none of its evidence
kinds among the changed sites would be skipped, which these exports never produce); verifier and
judge input sizes are not measured (they depend on findings).

Reproduce: `python scripts/benchmark_inference.py <gsc_dir> --per-site [--exports=<dir>]
[--material-hours=168] [--json]` (data as above).

## Provider prompt caching

Every model request sends static instructions and the output schema first (system message, or
Responses `instructions` and `text.format`), then the objective, then the context JSON with stable
keys first (sites, mode, rules, memory) and this run's evidence note, evidence and results last.
Consecutive runs therefore share the longest possible prefix. The provider reports what it served
from its cache (Responses `usage.input_tokens_details.cached_tokens`, Chat Completions
`usage.prompt_tokens_details.cached_tokens`); the gateway records it per attempt
(`cached_input_tokens`, `cache_write_tokens`), prices it at `cached_input_per_mtok` when configured
(otherwise at the full input price), and `/v1/console/summary` reports the cached share of input
tokens over the calls whose provider reported it. No figure is given here: it needs production
traffic.

```sql
SELECT role, sum(input_tokens) AS input, sum(cached_input_tokens) AS cached,
       round(sum(cached_input_tokens)::numeric / nullif(sum(input_tokens), 0), 3) AS share
FROM inference_attempts
WHERE state = 'SUCCEEDED' AND cached_input_tokens IS NOT NULL
  AND created_at > now() - interval '7 days'
GROUP BY 1 ORDER BY 1;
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
