# PharosLens — Execution Plan

## Phase 1: Round 1 Checkpoint (Target: Push & Submit Before 11:00 PM IST Tonight)
- [ ] Create `README.md` with architecture summary, declared data sources (`yfinance`, `rbi.org.in/pressreleases_rss.xml`), LLM provider/model disclosures, AI coding assistant disclosure, and educational/paper-trading risk disclaimer.
- [ ] Create `.gitignore` (ignoring `.env`, `__pycache__/`, `.venv/`, `cache/*.tmp`), `.env.example`, and `requirements.txt`.
- [ ] Implement `beacon_guard.py` (Unicode/BiDi scrubber, injection regex detector, random nonce spotlight wrapper).
- [ ] Implement `lens_verifier.py` (spotlight tag stripper, verbatim substring verifier, 1%-tolerance numeric cross-checker).
- [ ] Implement `server.py` (FastAPI app with `GET /health` capability/feed/mode report and `POST /api/audit-item` endpoint).
- [ ] Run `uvicorn server:app --port 8000`, verify `/health` and `/api/audit-item` locally, push to `main` on GitHub (<10 MB, public, single branch), and submit Round 1 on Hack2Skill.

## Phase 2: Core Multi-Ticker & Debate Engine (Tonight After 11 PM -> Tomorrow Morning)
- [ ] Implement `signal_wire.py` (5-stock live `yfinance` basket + JSON cache fallback, startup RSS probe, SSRF-hardened allowlisted URL fetch, actor+action+magnitude corroboration).
- [ ] Implement `agora_council.py` (startup LLM smoke test, Gemini/Groq 429 failover router, `admitted_hash` cache, parallel Bull/Bear -> Skeptic -> Judge, tiered ±20/±10 clamp, code-filled Hinglish receipt).
- [ ] Implement `ballast_risk.py` (25%/40%/10% caps + Nifty crash & RBI hike stress tests) and `layered_eval.py` (10+10 honest layered benchmark).

## Phase 3: Attack Lab UI, Deploy & Round 2 Submission (Tomorrow Afternoon -> 10:00 PM IST)
- [ ] Build `ui/console.html` and wire `GET /` and `POST /api/analyze` in `server.py`.
- [ ] Deploy to Render or Hugging Face Spaces, verify `/health` shows live status from cloud IP, and run all 4 acceptance shock tests live.
- [ ] Record 2-minute demo video showing all shocks + live paste re-run, capture screenshots, update `README.md` with verified feed list, and submit Round 2 on Devfolio before 10:00 PM IST.
