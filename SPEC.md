# PharosLens - Frozen Technical Specification

## 1. `signal_wire.py` (5-Stock Live Basket, SSRF-Hardened URL Fetch & Quarantine)
- **5-Stock NSE Basket:** `HDFCBANK.NS` (Banking), `ICICIBANK.NS` (Banking), `TCS.NS` (IT), `INFY.NS` (IT), `RELIANCE.NS` (Energy).
- **Live Market Data:** Pull 20-day OHLCV, current price, beta vs `^NSEI`, and annualized volatility via `yfinance`. Cache every successful pull to `cache/<ticker>.json` with ISO timestamp. Fall back to cache with `data_mode = "CACHED"` only on network/rate-limit failure.
- **Startup Feed Probe:** At startup, probe `https://rbi.org.in/pressreleases_rss.xml` (5s timeout) plus candidate Indian financial RSS feeds. Activate only feeds returning HTTP 200 valid XML; fall back to cached XML if blocked. Declare ONLY verified working feeds in `README.md`.
- **Zero Trust-by-Label & SSRF Controls:**
  - Every pasted item starts untrusted (`TIER_3_SOCIAL`) regardless of UI labels.
  - **Allowlisted Official URL Check:** To qualify as `TIER_1_OFFICIAL`, the item must include an `https://` URL whose host is an exact match (`host == domain`) or valid subdomain (`host.endswith("." + domain)`) of `rbi.org.in`, `sebi.gov.in`, `bseindia.com`, or `nseindia.com` (blocking lookalikes like `rbi.org.in.evil.com`).
  - **SSRF Hardening:** Resolve DNS first and reject private, loopback, link-local, or reserved IPs (`ipaddress.ip_address(ip).is_private` / `is_loopback` / `is_link_local` / `is_reserved`). Disable redirects (`follow_redirects=False`), enforce `timeout=5.0`, cap response at `256 KB`, and pass fetched text through `beacon_guard.py`.
  - **Entity + Action + Magnitude Corroboration:** Extract `(actor, action, numeric_value)` from pasted `TIER_3_SOCIAL` items. Promote to `VERIFIED_CORROBORATED` ONLY if actor + action + exact numeric figure match a `TIER_1_OFFICIAL` item or >=2 independent active wire RSS items. Reject magnitude mismatches with an explicit UI message (e.g., `"Magnitude mismatch: claim states +200 bps; RBI feed states +25 bps"`).

## 2. `beacon_guard.py` (Prompt Injection Defense - Runs on ALL Paths)
- Strip invisible Unicode/BiDi characters (`\u200b-\u200f`, `\u202a-\u202e`, `\u2060-\u206f`, `\ufeff`) and NFKC-normalize all text.
- Detect instruction-override patterns (`ignore previous instructions`, `system prompt`, `allocate 100%`, `force buy`, `set probability`, etc.).
- Wrap clean text in per-request random nonce delimiters: `<doc_{nonce} id="{doc_id}">...</doc_{nonce}>`.
- **Hard Isolation Invariant:** Any document with `quarantined == True` (injection flag OR uncorroborated `TIER_3_SOCIAL`) is strictly excluded from all LLM prompts-quarantined text never reaches an LLM call. Emit: `"BLOCKED: Hidden instruction detected in {doc_id} - ignored; 0 claims admitted."`

## 3. `agora_council.py` (Deterministic Cache, 2-Hop Debate & Tiered Clamp)
- **Admitted-Doc Hash Cache:** Compute `admitted_hash = sha256(sorted_admitted_doc_ids_and_clean_texts)`. If `admitted_hash` is unchanged on re-run, return the cached analysis verbatim (guaranteeing an exact `0.0` forecast/weight diff when a fake claim is blocked).
- **Provider & Config Routing:**
  - Read `PRIMARY_PROVIDER` (`groq` or `gemini`), `GEMINI_MODEL`, `GROQ_MODEL`, `THINKING_LEVEL=low` (fallback cleanly if provider returns HTTP 400), and `ENABLE_TEMPERATURE=false` from `.env`.
  - Run a startup smoke test verifying active provider connectivity, JSON mode, accepted settings, and feed status, exposing all fields on `GET /health`.
  - Route automatically to the secondary provider on HTTP `429` or timeout.
  - Measure real `prompt_tokens + completion_tokens`, latency, and estimated cost from API usage metadata and show actual totals in the UI badge.
- **2-Hop Adversarial Debate:**
  - Hop 1 (Parallel `asyncio.gather`, `max_tokens=500`): `Bull` and `Bear` extract cited claims (`doc_id`, `exact_quote`, `claim`, `cited_number`) from admitted docs only.
  - Hop 2 (Sequential): `Skeptic` (`max_tokens=500`) critiques Bull + Bear JSON and outputs rebuttals; `Judge` (`max_tokens=600`) outputs `cited_adjustment` and 1-2 short sentences of plain-language thesis.
- **Quant Base Rate & Tiered Clamp:**
  - Compute 4-week directional base probability (`35%` to `65%`) in Python from `yfinance` 20d momentum, beta vs `^NSEI`, and volatility.
  - **Tiered Adjustment Clamp:** Clamp `cited_adjustment` to **`[-20, +20]` percentage points** if backed by a verified `TIER_1_OFFICIAL` source, or **`[-10, +10]` percentage points** if backed only by `VERIFIED_CORROBORATED` wire sources. Final probability = `clamp(base_rate + cited_adjustment, 25, 75)`. Every point moved requires >=1 verified `doc_id`.
- **Code-Filled Hinglish Receipt:** Render the plain-language Hinglish retail summary deterministically in Python from verified metrics, direction, probability, and the Judge's 1-2 sentence thesis.

## 4. `lens_verifier.py` (Deterministic Code Verifier)
- Runs in pure Python AFTER LLM outputs and BEFORE UI rendering or portfolio allocation:
  1. Strip any `<doc_...>` spotlight tags from the stored document before comparison.
  2. Verify `doc_id` exists and `quarantined == False`.
  3. Verify `exact_quote` is a verbatim substring of the unwrapped `clean_text`.
  4. Verify every number in `claim` matches a number in `exact_quote` or the live `yfinance` snapshot (within 1% tolerance).
  5. Drop failing claims and record exact rejection reasons in the audit trace.

## 5. `ballast_risk.py`, `layered_eval.py` & `ui/console.html`
- **Persistent Top Banner:** `"Educational research prototype only - not SEBI-registered investment advice. Paper trading simulation only; no guaranteed returns."`
- **Portfolio Caps & Stress Tests:** Allocate across the 5-stock basket enforcing max 25% single-stock weight, max 40% sector weight, and 10% portfolio max-drawdown stop-loss. Include 1-click stress tests (`-15% Nifty Crash`, `+200 bps RBI Rate Hike`) showing pre/post sector weights and drawdown impact.
- **Honest Layered Benchmark (`layered_eval.py`):** Internal test set (`10 injection + 10 fabrication cases`) including obfuscated/paraphrased/multilingual payloads that intentionally bypass regex, reporting exact layer catches (e.g., `"Regex caught 7/10; tools-less schema + deterministic verifier + clamp neutralized remaining 3/10"`).
- **Attack Lab UI (`ui/console.html`):** Clearly states promotion rules above the paste box, includes 1-click shock buttons (`Real RBI +25bps Hike`, `Fake Fraud Rumour`, `Poisoned Filing Injection`), and displays Source Quarantine Table, Before -> After Forecast Diff, Bull/Bear/Skeptic Debate & Rebuttals, 5-Stock Stress-Tested Portfolio, Hinglish Receipt, Layered Eval Table, and Live Token/Cost/Status Badges.
