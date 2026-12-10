# PharosLens Desk - Project Context

Last updated: December 9, 2026.

## Summary

PharosLens Desk is a hackathon project (promptwaves) built in phases. It is a
multi-agent equity research desk that ingests market documents, runs a guard and
verifier, convenes a bull/bear/judge council, applies a risk engine, and serves
an accessible web console. The final pass shipped Phase 2 and Phase 3: live
market wire, multi-agent council, risk engine, accessible Attack Lab UI, a pytest
suite, and a Cloud Run Dockerfile.

## Repository

- Remote: `https://github.com/redsentre/pharoslens_desk.git`
- Branch: `main`
- Latest commit: `e873e5b` - "Ship Phase 2 & 3: institutional desk prose, WCAG anti-vibecode UI, full test suite, Cloud Run Dockerfile"
- Earlier commits:
  - `4f82f4a` Normalize bps and percent, tighten doc_id safety
  - `d6c0f87` Harden guard and verifier, derive provider from keys
  - `df5b194` Add Phase 1 backend: guard, verifier, API, docs
- Working tree: clean
- Repo size: about 614 KB

## Runtime

- Python 3.13.13 in a local `.venv`
- Server: `.venv/Scripts/python -m uvicorn server:app --host 127.0.0.1 --port 8000`
- Background server PID noted during work: 32264
- No API key present, so analysis uses the deterministic fallback
  (`provider: deterministic`, `model: no-llm-fallback`)
- `/health` reports: `READY gemini gemini-3.8-flash LIVE (2/4 feeds verified) LIVE`

## Modules

- `server.py` - FastAPI app, routes `/`, `/static`, `/health`, `/api/audit-item`, `/api/analyze`, `/api/tts`; `lifespan`; startup state renamed `STARTING`.
- `agora_council.py` - multi-agent council (bull, bear, judge), `DESK_STYLE`, `_AI_FILLER`, `_clean_desk_prose`, `hinglish_receipt`, blocked-case council text.
- `signal_wire.py` - market wire / feeds.
- `ballast_risk.py` - risk engine.
- `beacon_guard.py` - guard layer.
- `lens_verifier.py` - verifier layer.
- `layered_eval.py` - layered evaluation runner (`run`, `main`).
- `ui/index.html`, `ui/styles.css`, `ui/app.js` - split editorial desk with dark and light themes, four step walkthrough, architecture index and deterministic SVG charts.
- `Dockerfile` - explicit runtime copies, port 8080, healthcheck, CMD.
- `README.md` - architecture, Cloud Run steps, tests, disclosures, desk prose, accessibility.

## API Behavior

- `/api/audit-item`: `quarantined` equals the injection flag only. Uncorroborated-tier quarantine is enforced in `/api/analyze`.
- `doc_id`: client id if given, else `sha256(clean_text)[:12]`.
- Repo hike flips market view: `rate_direction` "up" -> `direction` "down".
- Blocked items get a neutral deterministic debate (no fake bull case).

## UI Rules (WCAG 2.1 AA, anti-vibecode)

- Fonts: IBM Plex Sans + JetBrains Mono.
- Newsprint palette: `#f5f4f0`, `#ebe9e3`, `#141413`.
- `border-radius: 0`; no shadows, gradients, backdrop-filter, left stripes, hover transform.
- No emoji, no em dash.
- Skeleton loaders; footer Terms of Use and Privacy sections.
- `lang="en"`, skip link, landmarks, `<label for>`, `aria-live="polite"`, `role="alert"`, `role="status"`, `<caption>` + `scope="col"`, 16px base, 44px targets, `3px solid #1d4ed8` `:focus-visible`, `prefers-reduced-motion`.

## Desk Prose Rules

- Every Gemini/Groq system prompt carries: "Write in direct, concise Mumbai institutional equity desk prose. Never use em dashes, en dashes, emojis, or AI filler words (delve, tapestry, landscape, paramount, underscore, pivotal, 'it is not X, it is Y')."
- `_clean_desk_prose(text)` in `agora_council.py` strips filler words, normalizes spacing, and removes dashes. Applied before returning judge thesis, agent arguments, and `hinglish_receipt`.
- `hinglish_receipt` reads like a natural Mumbai broker/desk summary with real numbers, zero cliches.

## Code Quality Rules

- Zero `TODO`, `FIXME`, `PENDING`, `NotImplementedError`, bare `except:`.
- Every public function has type hints and a concise docstring.
- Dockerfile explicitly copies the seven modules, `ui/`, `cache/`, `requirements.txt`.

## Tests

- Smoke: `.venv/Scripts/python scripts/smoke_test.py` -> 34 PASS, `RESULT: ALL CHECKS PASSED`.
- Pytest: `.venv/Scripts/python -m pytest -v` -> 53 passed.
- Layered eval: `PHAROSLENS_OFFLINE=1 .venv/Scripts/python layered_eval.py` -> 20/20, `RESULT: ALL CASES NEUTRALIZED`.
- `tests/test_accessibility.py`: 14 WCAG + anti-vibecode tests.
- `tests/test_pipeline.py`: 14 tests, including `test_analyze_output_has_no_dashes_or_emoji` for all 3 presets plus a custom paste.
- All checks exit 0.

## Verified Live Prose

- 0 em dash, 0 en dash, 0 emoji in all three preset JSON bodies.
- Test A: `TIER_1_FIXTURE`, 61.08% -> 58.08%, diff -3.0 pp, cash 23.02%.
- Test B and C: quarantined, 0.0 diff, `reaches_llm: false`.
- Stress: `-15% Nifty Crash` -11.02% (stop TRIGGERED), `+200 bps RBI Rate Hike` -3.62%.

## Notes / Blocked Items

- Docker image not built or run: `docker` command not found on this machine.
- Live LLM path unverified: no API key; prompt and cleaner path covered by code and tests only.
- LF -> CRLF warnings are harmless.

## Suggested Next Steps

1. Build and smoke test the Docker image on a machine with Docker.
2. Add an API key and verify the live LLM path.
3. Rerun the three checks after any further edit, then commit and push again.
