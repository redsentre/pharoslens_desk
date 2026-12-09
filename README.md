# PharosLens

A manipulation-resistant market reasoning console for Indian equities.
PharosLens reads a market item, removes hidden instructions, checks every
number against its source, and then lets a debate council reason over only the
verified text. This repository is an educational research prototype.

## Status

Phase 1 (Round 1 checkpoint) is complete in code:

- `beacon_guard.py` -- Unicode/BiDi scrubber, injection pattern detector, random
  nonce spotlight wrapper, quarantine rule.
- `lens_verifier.py` -- spotlight tag stripper, verbatim quote check, 1%
  numeric tolerance check, quarantine check.
- `server.py` -- FastAPI app with `GET /health` and `POST /api/audit-item`.

The multi-ticker feed, LLM debate council, portfolio engine, benchmark and UI
arrive in Phase 2 and Phase 3.

## Architecture (Phase 1 path)

```
pasted item
   |
   v
beacon_guard.guard_item()      strip invisible chars -> NFKC -> injection regex
   |                             clean: wrap in <doc_NONCE id="...">
   |                             dirty: quarantine, no wrapper, BLOCKED message
   v
lens_verifier.verify_claims()  doc exists? quarantined? quote verbatim?
   |                           every claim number within 1% of quote/snapshot?
   v
audit response (accepted + rejected claims with exact reasons)
```

Rules:

- Every pasted item starts as `TIER_3_SOCIAL`. Client labels are ignored.
- A quarantined document never enters a prompt.
- The verifier compares against the unwrapped clean text, never the wrapper.
- Numeric matches use a 1% relative tolerance.

## API

### `GET /health`

Returns `status`, `active_provider`, `active_model`, `feed_status`,
`data_mode`, `disclaimer`, and a `capabilities` report for both guard modules.

### `POST /api/audit-item`

Request body:

```json
{
  "id": "rbi-note-1",
  "text": "RBI raised the repo rate by 25 bps to 6.75%.",
  "claims": [
    {
      "doc_id": "rbi-note-1",
      "exact_quote": "RBI raised the repo rate by 25 bps to 6.75%.",
      "claim": "RBI raised the repo rate by 25 bps.",
      "cited_number": 25
    }
  ],
  "snapshot_numbers": [6.75]
}
```

Response: `quarantined`, `injection_flags`, `removed_invisible_chars`,
`clean_text`, `spotlight_text`, `blocked_message`, `verification`
(`accepted`, `rejected`, counts and reasons), and `disclaimer`.

## Run locally

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # Windows
# source .venv/bin/activate && pip install -r requirements.txt   # Linux/macOS

cp .env.example .env    # optional in Phase 1
.venv/Scripts/python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

Smoke test (server must be running):

```bash
.venv/Scripts/python scripts/smoke_test.py
```

## Declared data sources

- `yfinance` for NSE price history and the Nifty 50 index (`^NSEI`). Live
  market data is used at runtime; a timestamped local cache under `cache/` is
  a fallback only.
- `https://rbi.org.in/pressreleases_rss.xml` -- RBI press release RSS feed,
  probed at startup. Only feeds that return HTTP 200 with valid XML are
  declared as active.

## Declared LLM providers and models

Configured through `.env` (see `.env.example`):

- Google Gemini (`GEMINI_API_KEY`, `GEMINI_MODEL`, default
  `gemini-3.8-flash`).
- Groq (`GROQ_API_KEY`, `GROQ_MODEL`, default `llama-3.3-70b-versatile`).
- `PRIMARY_PROVIDER` selects the active provider; the secondary is the
  automatic failover on HTTP 429 or timeout.

Phase 1 makes no LLM calls. `/health` reports the configured provider and
model. The debate council that uses them lands in Phase 2.

## AI coding assistants

Built during the promptwaves hackathon (9-10 December 2026) with the help of
Buffy, a coding agent in Freebuff. All generated code was reviewed and tested
by the author.

## Disclaimer

**Educational research output only.** This is not SEBI-registered investment
advice. PharosLens uses paper trading simulation only. There are no guaranteed
returns. Nothing here is a recommendation to buy or sell any security.
