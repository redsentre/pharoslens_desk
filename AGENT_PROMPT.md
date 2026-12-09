Read `CONTEXT.md`, `SPEC.md`, and `BUILD_PLAN.md` carefully. Do not ask clarifying questions and do not add unrequested features.

Execute **Phase 1 (Round 1 Checkpoint)** immediately:
1. Write `.gitignore`, `.env.example`, `requirements.txt`, and `README.md` (including all mandatory disclosures: data sources, LLM providers/models, AI coding assistants, and educational/paper-trading-only risk disclaimers).
2. Write `beacon_guard.py`, `lens_verifier.py`, and `server.py` following the exact specifications in `SPEC.md`.
3. Install dependencies, run a local smoke check on `server.py` (`GET /health` and `POST /api/audit-item` with both a clean quote and a hidden prompt injection), and confirm all tests pass cleanly so I can `git push` to `main` and submit Round 1 before 11:00 PM IST.
