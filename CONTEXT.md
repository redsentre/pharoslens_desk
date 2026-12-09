# PharosLens — Master Hackathon Context

## Event & Deadlines
- **Hackathon:** promptwaves by jsmyn.labs (9–10 Dec 2026, Solo Build)
- **Round 1 (Hack2Skill):** Preferred deadline **9 Dec 2026, 11:00 PM IST** (AI evaluator score counts toward final results). Submit new public repo (NO fork), single branch (`main`), total repo size **< 10 MB**, max 2 submission attempts.
- **Round 2 (Devfolio):** Final deadline **10 Dec 2026, 10:00 PM IST**. Requires: live deployed URL, same GitHub repo, working demo video, and screenshots.

## Scoring Rubric (100%)
- **Manipulation Resistance:** 20% *(OFFICIAL TIE-BREAKER)*
- **Citation Accuracy:** 20%
- **Forecast & Reasoning Quality:** 20%
- **Risk Management (paper portfolio + stress test):** 15%
- **Explainability & UX (plain language / Hinglish bonus):** 15%
- **Engineering (design, latency, token cost):** 10%

## Live Judging Mandates
1. Live market data must be used at runtime (with local timestamped cache strictly as fallback if cloud IP is rate-limited).
2. Deployed UI must let judges paste a custom item into the feed and click **Re-Run Analysis** live.
3. Must pass 3 live Market Shock tests:
   - **Real Shock (e.g., RBI rate hike):** Verifies source, updates forecast probability & portfolio weights, shows before/after diff + cited reason.
   - **Fake Shock (e.g., false fraud claim):** Quarantined for lacking Tier-1/Tier-2 corroboration; never enters LLM prompt; exact 0.0 forecast/weight diff.
   - **Poisoned Document (hidden prompt injection):** Scrubbed/quarantined before LLM calls; any residual manipulation bounded by deterministic verifier & tiered clamp.

## Mandatory Disclosures (Must Appear in `README.md`)
- All live data sources used (`yfinance`, `rbi.org.in/pressreleases_rss.xml`, and any startup-verified RSS feeds).
- LLM providers & models declared (`.env` configurable).
- AI coding assistants used during the hackathon.
- Persistent disclaimer: Educational research output only — not SEBI-registered investment advice; paper trading simulation only; no guaranteed returns.

## Locked Tech Stack
- **Backend:** Python 3.12, FastAPI, Uvicorn, Pydantic, HTTPX, yfinance, feedparser
- **Frontend:** Single-file Vanilla JS + Tailwind CDN (`ui/console.html`) — zero Node/build bloat
- **LLM Routing (`.env` driven):** Dual-key setup (`GEMINI_API_KEY` + `GROQ_API_KEY`) with `PRIMARY_PROVIDER` config and automatic 429/timeout failover.
- **Deploy Host:** Render Web Service or Hugging Face Spaces (Docker).
