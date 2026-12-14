# Phase 1 — shared visibility evidence

The existing AEO exporter already writes data/search/<site>/ai_referrals.csv with
date, source, landing, sessions, channel and selected GA4 property; meta.json identifies
the stream and coverage. It also writes data/crawl/<site>.json (robots checks across the
sitemap) and -rows.json (stored responses to crawler user agents).

Hermes now reads these contracts at a pinned main commit instead of spending more GA4
quota or repeating AEO's crawl. The console displays reported sessions, not citation
counts, with coverage and freshness. No paid provider is configured. Robots restrictions
on search/retrieval tokens create a recovery opportunity only from complete fresh evidence;
GPTBot, ClaudeBot and Google-Extended remain policy choices, not automatic SEO faults.
Stored UA responses are not proof of actual crawler-network access; unexported bots and
unavailable/oversized snapshots are not assumed accessible. Google-Extended is a robots
policy token, not a separately fetched crawler. No robots, CDN or WordPress changes are
performed by this integration.

Verified source contracts: douphealth/aeo-optimization main 2d59b239, aeo/searchdata.py,
aeo/modules/crawler.py, aeo/http.py, docs/engine-contracts.md C2.
