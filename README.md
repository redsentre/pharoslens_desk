# PharosLens

A manipulation-resistant market reasoning console for Indian equities.
PharosLens reads a market item, removes hidden instructions, checks every
number against its source, and only then lets a debate council reason over the
verified text. The paper portfolio is stress tested and hard capped.

**Educational research prototype only. Not SEBI-registered investment advice.
Paper trading simulation only. No guaranteed returns.**

## What it does

1. **Guard** (`beacon_guard.py`): caps input at 20,000 characters, strips
   invisible and BiDi characters, tag characters and variation selectors,
   NFKC-normalizes, detects instruction overrides (including paraphrased and
   Hinglish forms), escapes `<doc_` breakout attempts, and wraps clean text in
   a random nonce spotlight. Quarantined text never enters a prompt.
2. **Trust tier** (`signal_wire.py`): every pasted item starts at
   `TIER_3_SOCIAL`. The guard regex and the numeric checks always run first.
   An allowlisted link (RBI, SEBI, BSE, NSE) is fetched and the page itself
   must carry the claim's actor, action and numbers. A failed, timed-out or
   non-matching fetch fails closed. A plain headline with no link can still
   promote when it matches cached official text or two independent active wire
   items. Uncorroborated items are quarantined.
3. **Verify** (`lens_verifier.py`): a claim needs a verbatim quote of 12 or
   more characters, a number inside a strict 1% band, Indian Lakh/Crore
   grouping, unit and direction agreement, and a digit-boundary match.
4. **Debate** (`agora_council.py`): only admitted text goes to a parallel
   Bull and Bear hop, then a Skeptic hop and a Judge hop. `admitted_hash`
   caches the result, so a blocked item gives an exact `0.0` diff. Judge
   adjustments are clamped to +/-20 points for Tier-1 and +/-10 for
   corroborated wire. The final probability stays inside 25-75%.
5. **Risk** (`ballast_risk.py`): a five-stock paper portfolio with 25% per
   stock, 40% per sector, a 10% drawdown stop and two one-click shocks
   (`-15% Nifty Crash`, `+200 bps RBI Rate Hike`).
6. **Stock lens** (`agora_council.per_stock_outlook`): each of the five basket
   stocks gets a deterministic sentiment score and a beat-index probability
   (clamped to 25-75%), with citations to the snapshot or the admitted doc_ids.
7. **Receipt** (`agora_council.hinglish_receipt`): the Hinglish summary is
   filled by Python from verified numbers, never by the model. The browser
   speaks it with `speechSynthesis` in `hi-IN` or `en-IN`, selected in the UI.
   No third-party voice model is required.

## Desk prose rules

Every Gemini and Groq prompt carries the same style block: direct, concise
Mumbai institutional equity desk prose, with no em dash, en dash, emoji or AI
filler word (delve, tapestry, landscape, paramount, underscore, pivotal,
"it is not X, it is Y"). A post-processor, `_clean_desk_prose`, runs on every
agent point, the judge thesis and the Hinglish receipt, so a live model cannot
leak a dash into the UI. `tests/test_pipeline.py` checks the full
`/api/analyze` JSON for all three presets and a custom paste.

## Layout

```
beacon_guard.py     Unicode scrub, injection regex, nonce spotlight, quarantine
lens_verifier.py    verbatim + numeric + unit + direction verifier
signal_wire.py      5-stock yfinance snapshot, RSS probe, SSRF-safe fetch, tiers
agora_council.py    admitted-hash cache, 2-hop debate, clamp, desk prose, receipt
ballast_risk.py     capped paper portfolio and stress tests
layered_eval.py     20-case adversarial benchmark (10 injection + 10 fabrication)
server.py           FastAPI app: /, /static, /health, /api/audit-item,
                    /api/analyze, /api/tts
quant_charts.py     deterministic SVG forecast waterfall and risk chart
gnani_client.py     optional Gnani Hinglish voice with cache and fallback
ui/index.html       semantic desk shell (no inline style or script)
ui/styles.css       dark and light tokens, editorial layout, chart frames
ui/app.js           theme, walkthrough, live fetch, charts, voice
tests/              pytest suite (guard, verifier, pipeline, accessibility)
scripts/smoke_test.py  end-to-end smoke test (34 checks)
Dockerfile          python:3.11-slim image for Google Cloud Run
```

## API

### `GET /`

Serves `ui/index.html`. The split assets load from `/static`: `styles.css` and
`app.js`. No build step and no CDN for CSS or JavaScript. The only remote
request is the Google Fonts stylesheet for IBM Plex Sans and JetBrains Mono,
with system font fallbacks. The desk opens in obsidian dark and the rail
toggle switches to warm paper light; the choice is stored in localStorage.

On screens 1024 px and wider the page uses a pinned left rail at 34 percent
and a scrolling stage at 66 percent. A monochrome skyline horizon sits at the
bottom of the hero band and the footer. The stage holds a four column
walkthrough strip, the attack lab, three SVG chart frames and a four column
footer. The forecast waterfall and the portfolio risk chart are rendered by
`quant_charts.py` on the server. The session drift ledger is drawn in
`app.js` from each run in the session.

### `GET /health`

Returns `status`, `startup`, `active_provider`, `active_model`, `feed_status`,
`feed_detail`, `data_mode`, `market`, `accepted_settings`, `council`,
`scenarios`, `disclaimer` and a `capabilities` report.

`accepted_settings` is filled by the startup LLM JSON smoke test. With no API
key it reports `SKIPPED_NO_KEY` and the council uses its deterministic
fallback. `startup` is `STARTING` until the lifespan hook finishes, then
`READY`.

### `POST /api/audit-item`

Guard and verify one item. Client labels are ignored, and client-supplied
snapshot numbers are not accepted: the verifier uses the live market snapshot.
Returns `quarantined`, `injection_flags`, `removed_invisible_chars`,
`truncated`, `content_id`, `spotlight_text`, `blocked_message`, and the
`accepted` / `rejected` claims with exact reasons.

### `POST /api/analyze`

Runs the full pipeline. Body: `{"text": "...", "scenario": "optional"}`.

Presets: `real_rbi_hike`, `fake_fraud_rumour`, `poisoned_injection`.

Returns the guard trace, trust tier, whether each document reaches the model,
the verified and rejected claims, the debate, before/after forecast, portfolio
weights, stress tests, token and cost usage, cache flag, Hinglish receipt and
the disclaimer.

## Architecture

```
client (ui/app.js)
  -> POST /api/analyze
       -> beacon_guard.guard_item          scrub, flags, nonce spotlight
       -> signal_wire.corroborate          tier promotion or quarantine
       -> agora_council.gather_first_hop   parallel Bull + Bear (optional LLM)
       -> agora_council.analyze_item       verifier, clamp, Skeptic, Judge
       -> ballast_risk.allocate            capped paper portfolio
       -> ballast_risk.stress_tests        two one-click shocks
  <- JSON: guard, trust, debate, forecast, portfolio, stress, receipt
```

The app is stateless apart from an in-process admitted-hash cache and a
15-minute market snapshot file in `cache/`. No user text is written to disk.
The cache is a bounded `OrderedDict` (256 entries, least recently used entry
is evicted first) and `/api/analyze` has a per-IP limit of 120 calls per
minute. The container runs as the non-root user `appuser`.

## Run locally

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # Windows
# source .venv/bin/activate && pip install -r requirements.txt   # Linux/macOS

cp .env.example .env    # optional: add GEMINI_API_KEY / GROQ_API_KEY
.venv/Scripts/python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

Then open <http://127.0.0.1:8000/>.

## Tests

`requirements.txt` includes `pytest` for the test suite.

```bash
.venv/Scripts/python scripts/smoke_test.py    # server must be running on :8000
.venv/Scripts/python -m pytest -v
PHAROSLENS_OFFLINE=1 .venv/Scripts/python layered_eval.py
```

Expected result: smoke test prints `RESULT: ALL CHECKS PASSED` (34 checks),
pytest reports all tests passed, and the benchmark prints
`RESULT: ALL CASES NEUTRALIZED` with 20/20.

`PHAROSLENS_OFFLINE=1` skips every network call and uses the labelled
deterministic fixture, so the tests are reproducible.

## Deploy to Google Cloud Run

Build and smoke test the image:

```bash
docker build -t pharoslens .
docker run --rm -p 8080:8080 --env-file .env pharoslens
curl -fsS http://127.0.0.1:8080/health
```

Push and deploy:

```bash
gcloud builds submit --tag gcr.io/PROJECT_ID/pharoslens
gcloud run deploy pharoslens \
  --image gcr.io/PROJECT_ID/pharoslens \
  --region asia-south1 \
  --platform managed \
  --allow-unauthenticated \
  --port 8080 \
  --memory 1Gi \
  --timeout 60 \
  --set-env-vars GEMINI_API_KEY=...,GROQ_API_KEY=...,PRIMARY_PROVIDER=gemini
```

The image listens on `0.0.0.0:${PORT:-8080}`, exposes 8080 and has a
`HEALTHCHECK` on `/health`. The Dockerfile copies only the runtime modules,
`ui/`, `cache/` and `requirements.txt`. Set `GEMINI_API_KEY`, `GROQ_API_KEY`,
`PRIMARY_PROVIDER`, `GEMINI_MODEL`, `GEMINI_FALLBACK_MODEL`, `GROQ_MODEL`, `THINKING_LEVEL` and
`ENABLE_TEMPERATURE` as Cloud Run environment variables. With no key the
service still starts and answers with the deterministic council.

## Declared data sources

- `yfinance` for 20-day NSE price history of `HDFCBANK.NS`, `ICICIBANK.NS`,
  `TCS.NS`, `INFY.NS`, `RELIANCE.NS` and the Nifty 50 index `^NSEI`. Live data
  is used at runtime. A 15-minute freeze is written to
  `cache/market_snapshot.json`; the cache is a fallback only, and a labelled
  deterministic fixture is the last resort. `/health` reports which mode is in
  use (`LIVE`, `CACHED` or `FIXTURE`).
- Startup-verified RSS feeds, declared active only after HTTP 200 and valid
  XML. At the last verified startup run the active feeds are
  `https://rbi.org.in/pressreleases_rss.xml` and
  `https://www.sebi.gov.in/sebirss.xml`. The BSE and NSE feeds
  (`https://www.bseindia.com/rss/RssFeed.xml` and
  `https://www.nseindia.com/api/rss`) are probed at startup but are not
  declared active unless they pass the same HTTP 200 and valid XML check.

## Declared LLM providers and models

Configured through `.env` (see `.env.example`):

- Google Gemini through the `google-genai` SDK (`GEMINI_API_KEY`,
  `GEMINI_MODEL`, default `gemini-4-hydrogen`, with
  `GEMINI_FALLBACK_MODEL` default `gemini-3.8-flash`). One
  `GEMINI_API_KEY` tries `gemini-4-hydrogen` first and fails over on
  HTTP 429, 5xx or timeout to `gemini-3.8-flash`, then to Groq.
- Groq (`GROQ_API_KEY`, `GROQ_MODEL`, default `llama-3.3-70b-versatile`).
- The deterministic no-LLM fallback described above. It is not a provider.
- `PRIMARY_PROVIDER` selects the active provider; the other is the automatic
  failover on HTTP 429 or timeout. With no key the route ends at the
  deterministic no-LLM fallback, so the demo never fails.

## Data & AI Coding Assistants Disclosure

- Pasted text is processed in the current session only. It is not written to
  a database.
- When an API key is present, admitted text and market context go to the
  Gemini or Groq inference API. With no key, no text leaves the server.
- Market numbers come from Yahoo Finance through yfinance. Official text comes
  from the RBI, SEBI, BSE and NSE feeds.
- The operators give no warranty of accuracy, uptime or fitness for trading.
- URL fetching resolves DNS once, validates every IP against private and
  loopback ranges, then connects to a validated public IP with the original
  host as TLS SNI and Host header, so DNS cannot rebind between the check
  and the socket connect.
- This project was built for the jsmyn.labs "Signal in the noise" hackathon
  (9-10 December 2026) with AI coding assistants: Gemini, Claude, and Buffy, a
  coding agent in Freebuff with Claude model assistance. The author reviewed
  and tested all generated code. Runtime inference uses only the Google
  Gemini and Groq models declared above; no coding assistant is a runtime
  dependency.

## Accessibility

`ui/index.html`, `ui/styles.css` and `ui/app.js` target WCAG 2.1 AA:

- `lang="en"`, skip link, `<header role="banner">`, `<nav aria-label="...">`,
  `<main id="main-content">`, `<section aria-labelledby="...">` and
  `<footer role="contentinfo">`.
- A `<label for>` on every textarea and select, and an `aria-label` on every
  button.
- `aria-live="polite"` result and status regions, `role="alert"` on the
  quarantine banner, `role="status"` on the telemetry values.
- Two themes: obsidian dark (`#f4f3ef` on `#09090b`, above 16:1) and warm
  paper light (`#141413` on `#f5f4f0`, above 14:1). The toggle is a real
  button with `aria-pressed`, so it works from the keyboard.
- 16px base font, 44px touch targets, a 3px `#3b82f6` `:focus-visible` ring,
  and a `prefers-reduced-motion` query that stops the skeleton shimmer.
- Every table has a `<caption>` and `<th scope="col">` headers.

`tests/test_accessibility.py` checks these rules, and also rejects em dashes,
emoji, shadows, gradients, backdrop filters and AI default typefaces.

## Benchmark

`layered_eval.py` runs 20 cases and reports the exact layer that caught each
one. Last local run:

- Regex and Unicode scrub caught **7/10** injection payloads.
- **TIER_3 quarantine** stopped the **3/10** regex misses (paraphrase,
  split-token soft hyphen, base64). These are labelled as tier quarantine, not
  as a tools-less schema catch.
- The deterministic verifier rejected **10/10** fabrication cases.
- Total neutralized: **20/20**. A separate clamp probe shows a +30 point
  request cut to the +20 Tier-1 cap.

## Disclaimer

**Educational research output only.** This is not SEBI-registered investment
advice. PharosLens uses paper trading simulation only. There are no guaranteed
returns. Nothing here is a recommendation to buy or sell any security.
