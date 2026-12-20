# PATCHES.md

Log for the provider consolidation (`provider_consolidation_guide.md`, version 2026-11-18).
Branch `provider-consolidation`; rollback tag `pre-provider-consolidation` (set in PV-00, **before** this file is committed).

Rules that every patch obeys, in one line each: one patch is one commit, tests first; the suite must not be worse than the
baseline below; no key value ever enters git, logs, tests or chat; every deletion is listed under "Deletions" with the two
proofs (zero callers by grep, full suite green).

## Patch log

Format: `PV-xx | date | commit | tests passed/failed`. Fill the commit and test cells when the patch is committed.

| Patch | Title | Date | Commit | Tests passed/failed |
| --- | --- | --- | --- | --- |
| PV-00 | Baseline, tag, leak scan, counts | 2026-12-10 | fba75c5 | see Baseline |
| PV-01 | Model catalog, key pools and legacy alias function | 2026-12-10 | fba75c5 | 7915/0 |
| PV-02 | Anthropic native step in `llm_client.py`, and the six pins | 2026-12-10 | c7e5c66 | 8012/0 (note 9) |
| PV-03 | Anthropic adapter for the code agent | 2026-12-11 | c7e5c66 | 19 new adapter tests pass; nothing selects it |
| PV-04 | Local embeddings behind `utils/embedding.py` | 2026-12-11 | c7e5571 | 16 new tests pass; parity gate NOT run; default stays `hf` |
| PV-05 | Perplexity search behind `utils/web_search.search()` | 2026-12-12 | _(this commit)_ | _(your run; 8,184 expected)_ |
| PV-06 | Prices, credits, credit pools | 2026-12-12 | _(this commit)_ | _(your run; 8,222 expected)_ |
| PV-07 | Key balancer, the rate-limit manager | 2026-12-12 | _(this commit)_ | _(your run; 8,308 expected)_ |
| PV-08 | Reasoning effort by run mode | 2026-12-12 | _(this commit)_ | _(your run; 8,565 expected)_ |
| PV-09 | Registry becomes a view of the catalog | 2026-12-12 | _(this commit)_ | _(your run; 8,676 expected)_ |
| PV-10 | Chain builders on the catalog | 2026-12-13 | _(this commit)_ | _(your run; 8,773 expected)_ |
| PV-11a | Replace hardcoded chains, batch a | 2026-12-13 | _(this commit)_ | _(your run; 8,823 expected)_ |
| PV-11b | Replace hardcoded chains, batch b | 2026-12-13 | _(this commit)_ | _(your run; 8,863 expected)_ |
| PV-11c | Replace hardcoded chains, batch c | 2026-12-14 | _(this commit)_ | _(your run; 8,890 expected)_ |
| PV-11d | Replace hardcoded chains, batch d | 2026-12-14 | _(this commit)_ | _(your run; 8,945 expected)_ |
| PV-11e | Replace hardcoded chains, batch e | 2026-12-19 | _(this commit)_ | _(your run; 8,966 expected)_ |
| PV-12 | Committees, reviewers and the role-coverage test | 2026-12-20 | _(this commit)_ | _(your run; 9,006 expected)_ |
| PV-13 | Code agent endpoints, leases and effort | 2026-12-20 | _(this commit)_ | _(your run; 9,076 expected)_ |
| PV-14 | Gut the retry engine; wire in the balancer and the effort | 2026-12-20 | _(this commit)_ | _(your run; nothing was run by the author)_ |
| PV-15 | Retire the pool machinery (13a gate, 13b quota_sentinel, 13c dead helpers, 13d rate_ledger) | 2026-12-20 | _(this commit)_ | _(your run; the author's sandbox run: 9,047 passed, 0 failed, 107 skipped, 9 xfailed)_ |
| PV-16 | API routes, Token Usage tab, frontend | 2026-12-21 | _(this commit)_ | _(your run; the author's sandbox run: 9,053 passed, 0 failed, 107 skipped, 9 xfailed; frontend `npm test` 52 passed)_ |
| PV-17 | Residue gate and test cleanup | 2026-12-21 | _(this commit)_ | _(your run; the author's sandbox run: 9,066 passed, 0 failed, 107 skipped, 9 xfailed)_ |
| PV-18 | Env, CI, MCP, docs; flip defaults; remove keys except rollback ones | 2026-12-21 | _(this commit)_ | _(your run; the author ran nothing: see Notes PV-18)_ |
| PV-19 | Staging soak, canary, rate-limit measurement, spend limits, go-live | | | |
| PV-20 | Remove rollback paths, revoke old keys (14 days after go-live) | | | |

## Baseline (PV-00)

Measured on 2026-12-10 against `main` at `121e06c`. The guide was verified at `3727ae3` (2026-11-17), which is an ancestor of
this `HEAD`; 33 commits have landed since. Every count in the guide's section 3 was re-measured and is identical (see "Notes").

```text
== Repo ==
date          : 2026-12-10
HEAD          : 121e06c
HEAD message  : 2026-11-25 small fix
branch        : main
shallow clone : false
python        : 3.12.3
tracked files : unmodified
```

### Test suite

Command (what `.github/workflows/ci.yml` runs, from `backend/`): `pytest tests/unit tests/integration tests/static -rs`,
on Python 3.12.3 (the version `backend.Dockerfile` ships; CI also runs 3.11).

| Target | Collected | Passed | Failed/errors | Skipped | Expected failures (xfail) |
| --- | ---: | ---: | ---: | ---: | ---: |
| tests/unit | 7226 | 7210 | 0 | 7 | 9 |
| tests/integration | 310 | 210 | 0 | 100 | 0 |
| tests/static | 131 | 131 | 0 | 0 | 0 |
| **unit + integration** (the guide's command) | 7536 | 7420 | 0 | 107 | 9 |
| **all three** (what CI runs) | 7667 | 7551 | 0 | 107 | 9 |

Failing tests (**no later patch may add to this list**):

- none

Skips by reason (CI's skip gate allow-list is `.github/scripts/skip-allowlist.txt`):

- 100 x MINIME_TEST_DATABASE_URL not set
- 7 x real FreeCAD install required for geometry-kernel tests

Expected failures (xfail), unchanged by this patch:

- 7 x `tests/unit/test_api_deps_alg_none.py` (SX-15 scaffold: api/deps.py::_verify_supabase_jwt sends alg 'none' (an...)
- 1 x `tests/unit/test_task_routes_full_payload.py` (Real finding, not a test bug: a genuine tier-3 run never scopes its st...)
- 1 x `tests/unit/test_task_routes_full_payload.py` (Same underlying finding as the dock-dispatched case above, for the OTH...)

How this was run: 2 pytest-xdist workers (`-n 2`), 16m42s, in a fresh virtualenv built from `backend/requirements.txt`,
no `DATABASE_URL` / `MINIME_TEST_DATABASE_URL`, no provider keys. There were no failures, so no serial re-run was needed.
The Postgres-backed tests skip because no test database is configured here (the same skips CI allow-lists). Run the
suite once on your own machine too and write any difference here: the guide wants **your** baseline, and a Windows
checkout can differ (line endings, paths, symlinks).

### Measurements (Appendix A.1, A.2 and the `.env.example` count)

```text
== A.1 measurements ==
lines per file (wc -l):
     496  .env.example
    4294  utils/llm_client.py
    2183  eo/registry.py
     458  eo/dynamic_chain.py
    1178  agents/generic_worker.py
    1401  utils/rate_ledger.py
     531  eo/quota_sentinel.py
     385  eo/concurrency_gate.py
      86  eo/worker_pool.py
time.sleep lines in utils/llm_client.py : 6
non-test files using the chain builders  : 32
non-test files using embed_text          : 16
importers of rate_ledger (non-test):
  ./api/routes/system.py:249: # dashboard the live minute/daily headroom state from rate_ledger.py
  ./eo/concurrency_gate.py:54: from utils import rate_ledger
  ./eo/dynamic_chain.py:121: from utils import rate_ledger  # deferred — see module docstring
  ./eo/quota_sentinel.py:28: from utils.rate_ledger import daily_neurons_used, headroom_snapshot, is_unmetered_provider
  ./eo/quota_sentinel.py:264: account in AGENT_CAPABILITIES, read straight from rate_ledger.py's
  ./utils/llm_client.py:123: from utils import rate_ledger
importers of product_tier_map (non-test):
  (none)
quota_sentinel mentions per non-test file (lines):
    2  ./agents/code_writers.py
    1  ./agents/extraction_table_builder.py
    3  ./agents/generic_worker.py
    1  ./agents/note_table_builder.py
    1  ./agents/reviewer.py
    1  ./agents/security_scanner.py
    2  ./api/routes/system.py
    1  ./api/routes/tasks.py
    2  ./api/task_runner.py
    3  ./eo/dynamic_chain.py
    2  ./eo/executor.py
    4  ./eo/panel.py
    4  ./eo/quota_sentinel.py
    2  ./eo/worker_pool.py
    1  ./evals/promptfoo/providers/role_provider.py
    2  ./memory/bus.py
   11  ./utils/llm_client.py
    6  ./utils/rate_ledger.py

== A.2 retired key names== A.2 retired key names used as code (non-test .py under backend/) ==
51 non-test files with code-level hits; 270 hits
     2  agents/architecture_diagrammer.py
     4  agents/code_writer_lean.py
     2  agents/code_writers.py
    20  agents/component_spec_lookup.py
     2  agents/content_adapter_pool.py
     3  agents/dataset_analyst.py
     2  agents/dependency_mapper.py
     3  agents/deploy_config_writer.py
     4  agents/documentation_agent.py
     7  agents/fixer_pool.py
     5  agents/generic_worker.py
     2  agents/hardware_speccer.py
     3  agents/idea_planner.py
     4  agents/output_organizer.py
     1  agents/overlapping_checker.py
     3  agents/part_price_finder.py
     2  agents/performance_reviewer.py
     2  agents/prompt_writer.py
     6  agents/prompt_writer_lean.py
     3  agents/report_writer.py
     4  agents/responder.py
     4  agents/reviewer.py
     6  agents/reviewer_fixer_lean.py
     2  agents/schema_diagrammer.py
     5  agents/security_scanner.py
     1  agents/source_quality_flagger.py
     7  agents/structure_architect.py
     1  agents/test_writer.py
     2  check_hf_embedding.py
     3  codeagent/hello.py
     1  codeagent/wiring.py
     5  eo/dynamic_chain.py
     3  eo/fact_summarizer.py
     1  eo/hw_reference.py
     4  eo/inspector.py
     2  eo/knowledge_graph.py
     1  eo/mech_mass.py
     1  eo/mech_motion.py
     1  eo/mech_thermal.py
    11  eo/panel.py
     5  eo/quota_sentinel.py
    61  eo/registry.py
     9  eo/sga.py
     3  eo/skill_library.py
     1  evals/promptfoo/providers/output_organizer_provider.py
     4  evals/promptfoo/providers/role_provider.py
    20  scripts/test_all_keys.py
     4  scripts/test_digikey_debug_fix.py
     7  utils/embedding.py
     1  utils/llm_client.py
    10  utils/web_search.py

== .env.example ==
names listed            : 145
retired names listed    : 106   (the guide expects 106)
```

### Secrets scan (PV-00 step 4)

Full history (614 commits at the time of the scan), all branches. Nothing printed, so nothing leaked.

```text
== Secrets scan (PV-00 step 4) ==
working tree (file:line and key family only; empty = clean):
  -> 0 match(es)
history, key-shaped strings ever added (empty = clean):
  (none)
history, NAME=value assignments (Mistral/Cloudflare/OpenRouter/Exa/DigiKey/Mouser):
  (none)
history, .env files ever committed (anything except *.example):
  (none)
If anything printed above: that key is leaked. Revoke it at the provider first, then continue.
```

### Provider keys: free or paid (names only, never values)

Per the guide, every old name holds a **free-tier** key today, the bare `GROQ_API_KEY` included. Confirm each row in the
provider console and write the date. Paid production keys get **new** names (`PROD_*`, created in PV-19), so an old free key
can never be picked up by name. Dev, eval and CI keep using free keys under `DEV_*`.

| Provider | Old names (retired by this guide) | Count | Tier today (guide) | Confirmed in console (date) |
| --- | --- | ---: | --- | --- |
| Groq | `GROQ_API_KEY`, `GROQ_API_KEY_6` to `_14`, `GROQ_RESERVE_1`, `_2`, `SGA_GROQ_1` to `_3`, `EO_INSPECTOR_GROQ_KEY_1`, `_2` | 17 | free | |
| Gemini | `GEMINI_API_KEY_1` to `_18` | 18 | free | |
| OpenRouter | `OPENROUTER_API_KEY_1` to `_9`, `OPENROUTER_RESERVE_1` to `_3`, `EO_PANEL_OPENROUTER_KEY` | 13 | free | |
| Cloudflare | `CLOUDFLARE_API_KEY_1` to `_8`, `CLOUDFLARE_ACCOUNT_ID_1` to `_8`, `CF_SCANNER_RESERVE_1` to `_3` (each `_ACCOUNT_ID` and `_API_TOKEN`), `EO_PANEL_CLOUDFLARE_*` | 24 | free | |
| Mistral | `MISTRAL_API_KEY`, `MISTRAL_API_KEY_2` to `_10` | 10 | free | |
| HuggingFace | `HUGGINGFACE_API_KEY`, `HUGGINGFACE_API_KEY_2` to `_10` | 10 | free | |
| Search | `TAVILY_API_KEY`, `TAVILY_API_KEY_2` to `_10`, `EXA_API_KEY`, `BRAVE_API_KEY` | 12 | free | |
| Part lookup | `DIGIKEY_CLIENT_ID`, `DIGIKEY_CLIENT_SECRET` | 2 | free | |
| **Total retired** | | **106** | | |

New names, not created yet: `PROD_GROQ_120B_KEY_1`, `PROD_GROQ_20B_KEY_1`, `PROD_GEMINI_KEY_1`, `PROD_ANTHROPIC_KEY_1`,
`PERPLEXITY_API_KEY` (paid, PV-19); `DEV_GROQ_API_KEY`, `DEV_GEMINI_API_KEY`, optional `DEV_ANTHROPIC_API_KEY` (free).

### Notes (where the repo differs from the guide, or the guide is loose)

1. **`HEAD` moved by 33 commits.** The guide was verified at `3727ae3`; this baseline is `121e06c`. Every number in section 3
   matches (496 / 4,294 / 2,183 / 458 / 1,178 / 1,401 / 531 / 385 / 86 lines, 6 `time.sleep`, 32 chain-builder files, 16
   `embed_text` files, 51 files / 270 hits, 106 retired names). None of the files the guide rewrites changed, except the
   two in note 2.
2. **Two shared files changed since the guide was verified.** `backend/requirements.txt`: 14 routine version bumps, no
   package added or removed (for example `cryptography` 49.0.0 to 50.0.0, `filelock` 3.29.7 to 4.2.1, `urllib3` 2.7.0 to
   2.8.0). The guide's claim that the six new `anthropic` pins resolve against the existing pins was checked on the old
   file, so **re-run the PV-02 dry-run and age check on the day you apply PV-02**. `.github/workflows/ci.yml`: a pip-audit /
   npm-audit gate was added; PV-18 edits this file, so rebase onto it.
3. **PV-00 step 2 omits `tests/static`.** The guide says `pytest tests/unit tests/integration -q`; CI also runs
   `tests/static` (and a skip gate). The table above reports both, so later patches can compare against either.
4. **`torch` and `transformers` are not pinned directly.** The guide (section 3, PD-3) says they are "already pinned".
   In `backend/requirements.txt` they arrive transitively through `laya==0.3.20` (see the comment above that line).
   PV-04 depends on them being present, so check that in PV-04 and consider pinning them explicitly.
5. **The baseline script lives in `scripts/`, not `backend/`.** `scripts/pv00_baseline.py` names the retired keys and the
   chain builders as strings, so inside `backend/` the guide's own greps and the PV-11 / PV-20 key lint would count it.
   Re-run it after PV-20 and paste the output again (Appendix A).
6. **A shallow clone cannot scan history.** If `git rev-parse --is-shallow-repository` prints `true`, run
   `git fetch --unshallow` before the secrets scan.

## PV-01 notes (model catalog)

Adds `backend/eo/model_catalog.py`, `backend/tests/unit/test_model_catalog.py` and the Appendix C names in
`backend/.env.example` (appended, nothing removed). Nothing imports the catalog yet except its test.

1. **Groq has no `base_url` to copy.** The guide says to copy each `base_url` from `_get_groq` and `_get_gemini`.
   `_get_gemini` uses `GEMINI_BASE_URL` (copied); `_get_groq` builds `Groq(api_key=...)` with no URL, so the catalog
   holds the groq SDK's own default (`https://api.groq.com`, groq 1.5.0). A unit test pins both URLs, so a drift fails.
2. **One field beyond the guide: `context_window`** on every model. The `long` slot says gpt-oss-120b is usable "only if it
   fits"; PV-10 needs the number to decide that, and it was on the same provider pages.
3. **Limits were checked on the providers' own pages on 2026-12-10**, and the sources are written beside the numbers in
   the file. Two values carry an `UNVERIFIED` note: Haiku 5.5's max output (the page says "128K tokens", so the file uses
   the conservative 128,000, not 131,072) and Gemini's OpenAI-compatible `response_format` JSON mode (Google's page confirms
   native structured outputs only; the current code already sends it to Gemini steps). The fetch tool served stored copies
   dated 2026-12-08 (Groq) and 2026-11-02 (Gemini), so re-read those two pages on the day you go live.
4. **`ROLE_TO_SLOT` and `ROLE_EFFORT_CLASS` start empty.** `ROLE_TO_SLOT` is filled by PV-11, as the guide says. The guide
   recommends marking the Panel `heavy`, but the Panel names its calls with free-form `agent_name` strings
   (`"EO Panel (<label>)"`), not role keys, so that entry waits until PV-08/PV-11 know the real key.
5. **Choices the guide leaves open.** The vote slots rotate (`vote-a` 120b first, `vote-b` Haiku first, `vote-c` Gemini
   first, the rest after, gpt-oss-20b in the tail). An unknown run mode falls back to the `auto` row with one warning. An
   unknown slot given to `resolve_legacy_key_env` is treated as no slot. Warnings are logged once per distinct role,
   mode, retired key name or stored step, so a loop cannot flood the log.
6. **`resolve_legacy_step` goes slightly beyond the guide's sentence.** For a step outside the catalog it returns the
   slot's primary step and carries `timeout`, `json_mode` (only if the new model supports it) and `max_tokens` (capped at
   the new model's limit) over, because dropping `json_mode` would silently turn JSON answers into prose. For a step
   already in the catalog it keeps every field and only swaps a `key_env` that is not a key of its pool.
7. **Tests:** 364 new, all green. Full suite on Python 3.12: **7,915 passed, 0 failed, 107 skipped, 9 xfailed** (the
   7,551 baseline plus the 364 new). A mutation check (nine deliberate breakages: no tail rule, name-sorted keys, wrong
   Groq pool for `fast`, wrong Gemini `min`, drifted base URL, an `llm_client` import, no whitespace strip, a raising
   unknown role, a literal `PROD_` read) failed the tests every time.
8. **A flaky test that already exists: `tests/integration/test_hello_run_e2e.py::test_a_message_gets_a_streamed_reply_and_one_ledger_row`.**
   It failed once in the first full run of PV-01 (the assistant message was not in the buffer yet) and passed in the
   next full run. Cause, from `codeagent/hello.py` `_turn`: the reply is sent to the device (`text_done` and `usage`,
   lines 265 to 268) BEFORE it is appended to the buffer (line 269, in a thread), but the test reads the buffer as soon
   as the client has the reply, so it can read too early, more often on a busy machine. It does not touch the catalog.
   Not fixed here, because the guide's patches do not own it; if it fails for you, rerun it before suspecting a patch.
   Also: that test file imports `m2c` on line 19, before the testkit that puts `m2c/src` on the path (line 23), so it
   only works when another test imported the testkit first. Run alone it needs `PYTHONPATH=../m2c/src`.

## PV-02 notes (Anthropic native step, six pins)

Changes `backend/utils/llm_client.py` and `backend/requirements.txt`; adds `backend/tests/unit/test_llm_client_anthropic.py` and
`backend/tests/manual/test_anthropic.py`; corrects two comments and the docstring in `backend/eo/model_catalog.py`. Nothing
selects the Anthropic step yet: no chain names `"provider": "anthropic"` before PV-09/PV-10, so production behaviour is
unchanged.

1. **The guide's pins are stale; the six are the newest eligible on 2026-12-10.** `anthropic==2.14.0` (uploaded 2026-11-24,
   16 days old), `docstring_parser==0.18.0` (2026-04-14), `httpcore2==2.16.2` and `httpx2==2.16.2` (2026-11-16, 24 days),
   `opentelemetry-api==1.45.2` (2026-10-29), `truststore==0.10.5` (2026-10-12). Upload dates read from PyPI's own JSON on
   2026-12-10; none is yanked and PyPI lists no known vulnerabilities for any of them. `anthropic` 2.x talks through
   `httpx2` / `httpcore2`, not `httpx`, which is why those two are in the list; the existing `httpx==0.28.1` and
   `httpcore==1.0.9` pins stay. All six accept Python 3.11 (`httpx2` and `httpcore2` need >=3.11, which is what `ci.yml`
   runs). No existing pin changed. `pip install --dry-run -r backend/requirements.txt` resolved and `pip check` was clean
   in the test venv. **Re-check the 14-day age on the day you merge**, as note 2 of the baseline says.
2. **The guide's 429 test ("waits 3 s") does not match the code.** Since the audit fix of 2026-09-25 a 429 never sleeps: the
   key gets a cooldown of at least `LLM_RATE_LIMIT_COOLDOWN_MIN` (15 s by default; a 3 s Retry-After is below it, so the floor wins) and the chain moves to the next step; with no next step the
   call fails fast with `ChainExhaustedError`. The new tests assert that real behaviour (`sleep_calls == []`). Waiting for a
   Retry-After arrives with the balancer in PV-14.
3. **A comment in the catalog was wrong, and is corrected.** It said the current code sends `response_format` to Gemini steps.
   `_call_step()` does not send it for any provider; only the Cloudflare REST path does. Nothing relies on Gemini's
   `supports_json_mode` yet; verify it before a later patch does. (PV-01 note 3 repeats the old claim; this note supersedes it.)
   The catalog docstring ("Nothing imports this module yet") now says `llm_client.py` imports it.
4. **`anthropic.APIConnectionError` and `APITimeoutError` are not in `_TRANSIENT_SDK_ERRORS`.** Only the status errors are,
   the same as Groq and OpenAI today, so a dropped connection to Anthropic is not retried on the next step. Left for PV-14.
5. **In the streaming walker every SDK status error is "transient", a 400 included.** A 400 before the first chunk falls through
   to the next step instead of raising (the non-streaming path classifies it as `MALFORMED_REQUEST` and raises). Existing
   behaviour for Groq and OpenAI too, outside PV-02; the tests only pin that a non-SDK error is not masked.
6. **`_EmptyReasoningBudgetError`'s message said "openrouter model" for every provider.** Reworded to "model" so an Anthropic
   log line is not misleading. No test pinned the old text.
7. **Explicit step `max_tokens` also gets thinking headroom** for Anthropic (`low` +0, `medium` +2,048, `high` +6,144, capped at
   the catalog's 128,000). The headroom numbers are starting guesses; PV-19 measures the real thinking tokens.
   An empty text with `stop_reason: max_tokens` retries once at 4x the budget, also capped; the streaming path instead falls
   through to the next step when nothing was streamed.
8. **What the tests prove, and one limit.** 97 new unit tests (fake client at the edge, plus a wire-level group that runs the
   REAL `anthropic` SDK against a mock HTTP transport, so the request body, the SDK's own parameter names, the explicit-timeout
   guard for large non-streaming `max_tokens`, `max_retries=0` and SSE streaming are exercised for real). The installed SDK's
   `Messages.create` has no `temperature` parameter at all. A mutation check (ten deliberate breakages: send `temperature`,
   read non-text blocks, map `max_tokens` to `stop`, leave cache out of the prompt total, SDK retries on, uncapped retry
   budget, Anthropic errors not transient, no explicit timeout, no thinking headroom, no streaming fall-through) failed the
   tests every time. `tests/manual/test_anthropic.py` (8 tests, skipped without `DEV_ANTHROPIC_API_KEY`) is the only thing
   that talks to the real API, and **has not been run yet**: that needs your key.
9. **Suite numbers.** 7,915 (PV-01) + 97 = 8,012 tests; one full run on Python 3.13 in a reduced environment (no torch, CUDA or
   `laya`; `guardrails-ai` installed with `--no-deps`) gave 8,011 passed, 107 skipped, 9 xfailed and 1 failed:
   `tests/integration/test_hello_run_e2e.py::test_disconnect_mid_reply_then_resume_writes_the_reply_again`, the same race as
   PV-01 note 8 (the reply is read from the buffer before it is written), here under 4 xdist workers on 2 cores. It passed in
   all 3 solo runs with the patch and in 3 runs on the PV-01 base. The torch-dependent tests were not run here. **Replace this
   row's numbers with your own full run** (`cd backend && pytest tests/unit tests/integration tests/static`), as the
   baseline note asks.
10. **Not done in this environment:** a clean Python 3.12 virtualenv with the whole of `requirements.txt` installed and
    `pip check` (the resolver dry run was clean), and the backend image build (`backend.Dockerfile`).

## Post-merge audit of PV-00..PV-04 (2026-12-12)

Merged `provider-consolidation` into `main` (PV-00..PV-07 are additive and may be on main, guide section 7), then
checked every patch against the guide and its Appendix B/C. Result: PV-01..PV-04 follow the guide; three gaps fixed.

Checked and fine: Appendix B (every row, plus a sweep of every key name in code/config/`.env.example`: the only names
it does not cover are historical Cerebras names that survive only in comments, bare `OPENROUTER_API_KEY` in the code
agent (PV-13) and the search/part keys, which are out of scope); Appendix C vs `.env.example`; the six pins (all >= 16
days old on 2026-12-10, none yanked, no known vulnerabilities, `pip check` clean on a lean install); no chain selects
Anthropic; `_get_anthropic` has `max_retries=0`; no `temperature`/`top_p`/`top_k`/prefill; only `text` blocks are read;
PV-03 is registered and `codeagent/wiring.py` is untouched.

Fixed here:

1. **Rollback tag was missing.** `pre-provider-consolidation` existed on no remote. Created at `121e06c` (the baseline
   `main`); push it with `git push origin pre-provider-consolidation`.
2. **`.env.example` flipped a default early.** PV-01 appended Appendix C (the final, post-cutover block) which says
   `EMBEDDING_BACKEND=local`. PV-04 says the default stays `hf` until the gate passes and PV-18 flips it, so the template
   now says `hf`. (`SEARCH_BACKEND=perplexity` is inert until PV-05 and is annotated.)
3. **Commit cells** for PV-00/02/03/04 filled in above.

Dependencies: `laya` (and torch/transformers through it) moved out of `requirements.txt` into `requirements-laya.txt`;
torch comes from PyTorch's CPU index (`requirements-torch-cpu.txt`) because plain `pip install torch` on Linux pulls the
CUDA stack. The Docker image installs both, so the Laya guards and `EMBEDDING_BACKEND=local` still work there; CI and
dev installs are lean and fail open as before. Not verified: the CPU-wheel install and the image build (sandbox cannot
reach download.pytorch.org or Docker). Still unverified from PV-04: `EMBEDDING_REVISION`; check with
`git ls-remote https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2` (the hash must be a commit that
contains `model.safetensors`, `tokenizer.json` and `special_tokens_map.json`, the files the Docker bake downloads).

## Deletions

Every deletion is listed here by file, with the date and the commit.

| File | What | Date | Commit | Proof 1: zero callers | Proof 2: suite |
| --- | --- | --- | --- | --- | --- |
| `backend/eo/registry.py` | The literal `AGENT_CAPABILITIES = {...}` (53 accounts, about 440 lines). The name stays and is now built from the catalog; the old text is in git at tag `pre-provider-consolidation`. | 2026-12-12 | _(this commit)_ | `grep -rnE "AGENT_CAPABILITIES(\[\|\.get\()[\"']"` over `backend` finds no code or test indexing it by a literal key; the provider and role tags are kept in `tests/fixtures/registry_before.json` | 8,676 passed, 0 failed (note 9) |
| `backend/tests/unit/test_eo_worker_pool.py` | The quota-ranked rotation tests, replaced by cycling tests | 2026-12-12 | _(this commit)_ | the module no longer imports `get_quota_snapshot` (a test pins it) | same run |
| `backend/agents/code_writers.py` | `MODELS`, `EXTRA_FALLBACK_STEPS`, `_model_rotation_chain()`, `_extra_fallback_chain_steps()` (the role chain already holds every model) | 2026-12-14 | _(this commit)_ | `grep -rnE "_model_rotation_chain|_extra_fallback_chain_steps|EXTRA_FALLBACK_STEPS" backend` finds nothing | 8,890 passed, 0 failed (PV-11c note 7) |
| `backend/agents/security_scanner.py` | `CLOUDFLARE_MODEL`, `_token_env_for()`, `_slot_for()`, `_resolve_override_slots()` (Cloudflare account/token pairs) | 2026-12-14 | _(this commit)_ | `grep -rnwE "_slot_for|_resolve_override_slots" backend` finds nothing; `security_scanner._token_env_for` has no caller | 8,890 passed, 0 failed (PV-11c note 7) |
| `backend/agents/` (nine files) | Static `CHAIN` / `FALLBACK_CHAIN` literals, `MODEL_KEYS`, `OPENROUTER_*`, `CLOUDFLARE_*`, `GROQ_MODEL`, and the `or <static chain>` clauses | 2026-12-14 | _(this commit)_ | each name was read only by its own module and that module's tests | 8,890 passed, 0 failed (PV-11c note 7) |
| `backend/tests/` | Tests of the deleted chains and of the scanner's two deleted helpers | 2026-12-14 | _(this commit)_ | the code they tested is gone | 8,890 passed, 0 failed (PV-11c note 7) |
| `backend/agents/part_price_finder.py` | `FALLBACK_CHAIN`, `_is_openrouter_safety_verdict()`, its pattern, and the two retry calls that dropped the `openrouter/free` step | 2026-12-14 | _(this commit)_ | `grep -rnE "_is_openrouter_safety_verdict\|_OPENROUTER_SAFETY_VERDICT_PATTERN" backend --include=*.py` finds only the test that pins their absence | 8,945 passed, 0 failed (PV-11d note 6) |
| `backend/eo/skill_library.py` | `CONDENSE_CHAIN` (a Groq pair and an OpenRouter step) | 2026-12-19 | _(this commit)_ | `grep -rn "CONDENSE_CHAIN" backend --include=*.py` finds only the test that pins its absence | _(your run; PV-11e note 8)_ |
| `backend/agents/architecture_diagrammer.py`, `backend/agents/schema_diagrammer.py` | `FALLBACK_CHAIN` and the `or FALLBACK_CHAIN` clause of each | 2026-12-19 | _(this commit)_ | `grep -n "FALLBACK_CHAIN" backend/agents/architecture_diagrammer.py backend/agents/schema_diagrammer.py` finds nothing | _(your run; PV-11e note 8)_ |
| `backend/agents/hardware_speccer.py`, `backend/eo/mech_mass.py`, `mech_motion.py`, `mech_thermal.py` | The module-level `FALLBACK_CHAIN` literals (a Groq pair each) and the `or FALLBACK_CHAIN` clauses | 2026-12-14 | _(this commit)_ | `grep -rnE "(part_price_finder\|hardware_speccer\|mech_mass\|mech_motion\|mech_thermal)\.FALLBACK_CHAIN" backend --include=*.py` finds only the test that pins their absence; each was read only by its own module | same run |
| `backend/eo/hw_reference.py` | The `log_usage("huggingface", ...)` call after the embedding, and its import | 2026-12-14 | _(this commit)_ | the only reader of that line was the function it sat in; no test patched it | same run |
| `backend/agents/reviewer.py`, `extraction_table_builder.py`, `note_table_builder.py`, `security_scanner.py` | The four private `_eligible_pool()` / `_select_workers()` pickers (quota-ranked) and each module's `get_quota_snapshot` import; `_select_workers` stays as a thin wrapper over `eo/worker_pool.py` | 2026-12-20 | _(this commit)_ | `grep -rnE "(reviewer\|extraction_table_builder\|note_table_builder\|security_scanner)\._eligible_pool" backend --include=*.py` finds only the tests that pin their absence | _(your run; PV-12 note 8)_ |
| `backend/codeagent/hello.py` | `_PROVIDERS` (the private tuple of three free-tier providers) and `_MAX_KEY_SUFFIX` | 2026-12-20 | _(this commit)_ | `grep -rn "_PROVIDERS\|_MAX_KEY_SUFFIX" backend/codeagent backend/tests` finds only the test that pins their absence (`test_hello_no_longer_has_a_private_provider_list`) | _(your run; PV-13 note 8)_ |
| `backend/eo/dynamic_chain.py`, `backend/agents/generic_worker.py` | `_rank_accounts`, `_candidate_pool`, `_ensure_cross_org_redundancy`, `_rank_by_live_headroom`, `_headroom_score`, `_org_for`, `_cloudflare_token_env_for`, `_dynamic_max_chain_steps`, `MAX_CHAIN_STEPS_CEILING` (both modules) and `MAX_CHAIN_STEPS` (`dynamic_chain` only; `generic_worker.MAX_CHAIN_STEPS` stays) | 2026-12-20 | _(this commit)_ | `grep -rnE "_rank_accounts|_candidate_pool|_ensure_cross_org_redundancy|_rank_by_live_headroom|_headroom_score|_org_for|_cloudflare_token_env_for|_dynamic_max_chain_steps|MAX_CHAIN_STEPS_CEILING" backend --include=*.py` finds nothing but explanatory comments | PV-15 note 8 |
| `backend/tests/unit/test_dynamic_chain_headroom_score.py`, `test_dynamic_chain_rank_by_headroom.py`, `test_dynamic_chain_cross_org_redundancy.py` | Tests of the helpers deleted above | 2026-12-20 | _(this commit)_ | the code they tested is gone | same run |
| `backend/eo/concurrency_gate.py` | `_candidate_identity`, `_gating_mode_for_step`, `_outer_reservation_size`, `_admit`, `_release`, the admission loop and the `rate_ledger` import (`GatedTask` and `run_gated` stay, same signature) | 2026-12-20 | _(this commit)_ | `tests/unit/test_concurrency_gate_characterization.py` (14 tests, written first, green on the old and the new gate) | PV-15 note 8 |
| `backend/tests/unit/test_eo_concurrency_gate.py`, `test_concurrency_gate_neurons.py` | Reservation, admission and neuron-booking behaviour of the old gate | 2026-12-20 | _(this commit)_ | every test asserted a `rate_ledger.reserve()` or `release_reservation()` call; the contract that is kept (order, errors, context, pool cap, cancel) is pinned by the characterization file | same run |
| `backend/tests/integration/test_reliability_overhaul_gate.py` | Rewritten, not deleted: the two ledger-budget assertions (`MockLedger`, `max_concurrent_in_any_window`) are gone; the file now proves the 7-task batch and `_populate_prices` complete through the real `run_gated` | 2026-12-20 | _(this commit)_ | the ledger it measured is gone | same run |
| `backend/eo/quota_sentinel.py` | `check_and_alert`, `get_rate_window_snapshot`, `_tavily_usage_this_month`, `TAVILY_MONTHLY_QUOTA`, `_model_for`, `_CLOUDFLARE_DEFAULT_MODEL` and the Tavily and Cloudflare branches of `get_quota_snapshot` (`get_usage_history`, `get_usage_history_scoped`, `get_ledger_event_counts` kept; `get_quota_snapshot` kept by name and shape) | 2026-12-20 | _(this commit)_ | `grep -rnE "check_and_alert|get_rate_window_snapshot|_tavily_usage_this_month" backend --include=*.py` finds nothing outside comments | PV-15 note 8 |
| `backend/tests/unit/test_eo_quota_sentinel.py` | Rewritten: the tests of `_model_for`, the Tavily helpers, `get_rate_window_snapshot`, `check_and_alert` and the Cloudflare, unmetered, cooldown-record and Tavily snapshot branches are deleted; tests for the kept functions stay and new ones pin the slim snapshot and the Perplexity row | 2026-12-20 | _(this commit)_ | the code they tested is gone | same run |
| `backend/utils/rate_ledger.py` (1,401 lines), `backend/tests/unit/test_rate_ledger_neurons.py` (266 lines) | The free-tier ledger and its only test file | 2026-12-20 | _(this commit)_ | the importer gate `grep -rnE '(from\|import) .*rate_ledger' backend --include=*.py \| grep -v '^backend/tests/'` prints nothing | PV-15 note 8 |
| `backend/utils/llm_client.py` | `QUOTA_CONFIG` (the per-model free-tier table, 117 lines) and its one live read (the `daily_limit` of the `usage_update` event, which is now always `None`) | 2026-12-20 | _(this commit)_ | `grep -rn QUOTA_CONFIG backend --include=*.py` shows only comments and tests that assert its absence | PV-15 note 8 |
| `frontend/app/components/tabs/TokenUsageTab.jsx` | The local `PROVIDER_COLOR` table, `colorFor`, `guessProvider` and `formatUsedQuota` (all moved, with changes, to the new `frontend/app/lib/quotaRows.js`), the "excludes X, no verified daily limit (QUOTA_CONFIG)" footnote of `OverallRollup`, and the "Quota (today, verified, cross-session)" title | 2026-12-21 | _(this commit)_ | `grep -nE "const PROVIDER_COLOR|function guessProvider|function formatUsedQuota|QUOTA_CONFIG" frontend/app/components/tabs/TokenUsageTab.jsx` prints nothing; `usage.test.mjs` asserts it | PV-16 note 2 |
| `backend/utils/llm_client.py` | `CLASSIFY_INTENT_KEY_ENV` (the retired `GROQ_API_KEY` fallback of `classify_tool_intent()`) | 2026-12-21 | _(this commit)_ | `grep -rn CLASSIFY_INTENT_KEY_ENV backend --include=*.py` finds only the test that pins its absence (`test_the_retired_fallback_constant_is_gone`) | PV-17 note 7 |
| `backend/agents/generic_worker.py` | `PROVIDER_DEFAULT_MODEL` (a 100-line table of seven providers' default models; its one reader, `eo/quota_sentinel._model_for`, went in PV-15) and the comment that described that reader | 2026-12-21 | _(this commit)_ | `grep -rn PROVIDER_DEFAULT_MODEL backend --include=*.py` finds only comments and test docstrings, `eo/dynamic_chain.py`'s own catalog-backed table (kept, pinned by `test_dynamic_chain_catalog.py`) and a comment in `evals/promptfoo/providers/role_provider.py` (PV-18); `tests/unit/test_pv17_generic_worker_defaults.py` pins the absence | PV-17 note 7 |
| `backend/tests/manual/test_groq2.py`, `backend/tests/manual/test_openrouter.py` | Two hand-run scripts: one pinged `GROQ_API_KEY_2` (a retired concept, the pool has no "second key"), the other the OpenRouter API | 2026-12-21 | _(this commit)_ | `grep -rn _get_openrouter backend --include=*.py` finds nothing; `grep -rn "test_openrouter\|test_groq2" . ` finds only the two files themselves, `PATCHES.md` and the name of a different, older file in a docstring of `test_retry_policy_regression.py`; neither file is collected (`pytest.ini` testpaths) or run by CI | not collected by the suite; PV-17 note 7 |
| `backend/scripts/test_all_keys.py` | Rewritten, not deleted: the Cloudflare, OpenRouter, Mistral and Hugging Face pings and the regex key patterns (259 lines to about 150) | 2026-12-21 | _(this commit)_ | `scripts/test_all_keys.py` is run by hand; nothing imports it | not run against live keys (PV-17 note 3) |
| `backend/.env.example` | 85 retired names: every Groq name (17, including the bare `GROQ_API_KEY`), 13 OpenRouter, 24 Cloudflare, `GEMINI_API_KEY_1..18`, 10 Mistral, `BRAVE_API_KEY`, `DIGIKEY_CLIENT_ID`, `DIGIKEY_CLIENT_SECRET` | 2026-12-21 | _(this commit)_ | a script compared the name sets of HEAD and the new file: 85 removed, 0 added; the 21 rollback names sit in a `RETIRED, delete in PV-20` block | _(your run; PV-18 notes)_ |
| `backend/evals/promptfoo/providers/role_provider.py` | `PROVIDER_OVERRIDE_DEFAULTS` (four providers' model ids and retired key names; `cerebras` was already dead) | 2026-12-21 | _(this commit)_ | `grep -rn PROVIDER_OVERRIDE_DEFAULTS backend --include=*.py` finds nothing; replaced by `PROVIDER_OVERRIDES` + `_forced_step()` built from `slot_chain("work")` | _(your run; PV-18 notes)_ |
| `backend/tests/unit/_legacy_key_lint.py` | The two allowlist entries of the promptfoo eval providers | 2026-12-21 | _(this commit)_ | both files name no retired key now; the gate fails on a stale entry, so it proves they are gone | _(your run; PV-18 notes)_ |

## Notes PV-03 (2026-12-11)

- Raw assistant blocks (incl. thinking) are replayed exactly, remembered per adapter instance (LRU 512). After a restart the turn is rebuilt from text + tool_use without thinking blocks: unverified against the live API.
- `tool_choice` required/named tool together with adaptive thinking may be rejected by the API: unverified, check in PV-13 staging.
- The adapter ignores `request.temperature` (Haiku 5.5 rejects it); effort via `provider_options={"effort": ...}`.
- Keep the code agent's context under `LONG_CONTEXT_TOKEN_LIMIT` (75,000 est. tokens) or route to the `long` slot (PV-10).

## Notes PV-04 (2026-12-11)

- **Default stays `EMBEDDING_BACKEND=hf`.** Nothing changes at runtime until the gate passes in staging and the env var is flipped. Rollback = `EMBEDDING_BACKEND=hf`.
- **`EMBEDDING_REVISION` was written from memory, offline.** Replace it with the current `main` commit hash from the model page, in BOTH `utils/embedding.py` and `backend.Dockerfile` (a test checks they match). A wrong hash fails the image build loudly.
- **Gate not run** (needs a HuggingFace key, the real index and the model): `python -m scripts.embedding_parity --texts texts.txt --queries queries.txt --index`. Record min/mean cosine, top-5 overlap, norms (step 1) and p50/p95 latency here. Gate: min >= 0.98, mean >= 0.995, overlap >= 0.9.
- Step 1 (is the old endpoint normalised?) is answered by the script's section [1]. The Upstash index is COSINE (per `utils/embedding.py`'s own comment), where normalisation does not change ranking, so `EMBEDDING_NORMALIZE` defaults to on; set `0` only if the gate wants raw-number parity.
- Deviation from the guide: the image sets `EMBEDDING_OFFLINE=1` (read only by `utils/embedding.py`, passed as `local_files_only`) instead of a global `HF_HUB_OFFLINE=1`, so the laya guard's own huggingface_hub use is not cut off. `HF_HOME=/opt/hf` is chowned to the `app` user.
- torch and transformers are not pinned in requirements.txt; they arrive through `laya` (torch 2.15.0, transformers 5.17.0 in my dry-run). Consider pinning them if laya is ever dropped.
- Empty string: the old path sends it to HuggingFace as-is (behaviour unknown offline; the script's section [4] prints it). The local path returns a vector for it.
- Callers of `embed_text_with_fallback()` log usage against the returned label; with the local backend that label is `"local"` (log_usage("huggingface", "local", ...)), which is harmless but will show a bogus `usage:huggingface:local` counter until PV-15/PV-20 clean up.
- Local model concurrency is not limited: simultaneous embeds each run a forward pass (EMBED_THREADS=2 each). Measure under load in staging.

## Notes PV-05 (2026-12-12)

Changes `backend/utils/web_search.py`; adds `backend/tests/unit/test_web_search_perplexity.py` and
`backend/tests/manual/test_perplexity.py`; adds a comment above `SEARCH_BACKEND` in `backend/.env.example`. `search(query,
domains, max_results, agent_name)` keeps its signature and its `[{"url", "snippet", "title"}]` result, so no caller changes.
**Production behaviour is unchanged by this patch**: the default backend is still Tavily then Exa, as the guide says
("default stays `legacy` until staging passes"); PV-18 flips the one constant `DEFAULT_SEARCH_BACKEND`.

1. **What `SEARCH_BACKEND=perplexity` does, per the guide.** Perplexity only (no Tavily/Exa fall-through, not even on an empty
   answer); no key means `[]` and one log line; the query is stripped and cut to `MAX_QUERY_CHARS` first, as before. Body
   `{"query", "max_results" (clamped 1 to 20), "search_domain_filter" (bare lower-case domains, at most 20)}`, header
   `Authorization: Bearer`, `timeout=REQUEST_TIMEOUT`. Up to 3 attempts: a `requests.RequestException`, a 429 or a 5xx waits
   1 s, then 2 s (the `Retry-After` header instead, when it has one, capped at 10 s). A 400, 401, 402, 403 and any other 4xx is
   final: status and the first 300 characters of the body are logged, and 401/402/403 also go to the error log
   (`logging.getLogger("utils.web_search")`, because the key is dead or out of credit). Results map to url/snippet/title,
   entries without a url are skipped, at most `max_results` come back, and `log_usage("perplexity", "PERPLEXITY_API_KEY",
   tokens=None)` runs once per 200 (not per attempt, not on failures).
2. **Where I chose and the guide is silent.** An entry starting with `-` is dropped from the domain list (it would make the
   request a deny-list, which the API refuses to mix with an allow-list). An empty query makes no request. Any non-`requests`
   exception (a bug of ours) is not retried. A 200 with a broken body is still logged as a billed request, because Perplexity
   bills a successful request.
3. **One difference from the API page.** The guide caps `search_domain_filter` at 20; the docs page read on 2026-12-11 says the
   API accepts up to 200. The guide's 20 is kept (no caller passes more than 10). `max_tokens_per_page`, which the page also
   documents, is not sent: the guide's body has only `query`, `max_results` and the domain list, so snippet length is
   Perplexity's default. If snippets turn out too long for the prompts built from them, that is the one knob to add.
4. **`.env.example` already says `SEARCH_BACKEND=perplexity`** (Appendix C of the guide is the final state; the post-merge audit
   annotated it as inert until PV-05). It is now read, but only the code default decides what an unset variable means, so
   `legacy` stays in force until PV-18. Anyone who copies the template to `.env` selects Perplexity, and with no
   `PERPLEXITY_API_KEY` gets no search results; the comment above the line now says so. The value is left as the guide has it.
5. **Input for PV-06's gate: one price lookup is several requests.** The guide's gate assumes one user search is one request.
   For `web_researcher` and `component_spec_lookup` that is true. For `part_price_finder.find_price()` it is not: it makes one
   `search()` call per vendor, 6 for `BD_VENDOR_DOMAINS` and 2 more for `INTL_VENDOR_DOMAINS` when all six come back empty,
   so an uncached part costs 6 requests (8 at most), or $0.03 to $0.04 at $5 per 1,000. `eo/price_cache.py` caches the result,
   which is why this is a per-new-part cost. Measure the real count in the staging check below.
6. **Not done here (needs a key and a staging deploy).** The guide's staging check: one real research task and one price
   lookup with `SEARCH_BACKEND=perplexity`, non-empty results with plausible domains, and the request count per user-visible
   search. `tests/manual/test_perplexity.py` (6 tests, skipped without `PERPLEXITY_API_KEY`, 6 billed requests a run) is the
   only thing that talks to the real API and **has not been run**. `component_spec_lookup` sends `"<part> datasheet
   filetype:pdf"`; I did not check whether Perplexity honours that operator, so look at those results in the live run.
7. **Tests.** 137 new unit tests (the guide's list: result mapping, domains forwarded and cut to 20, `max_results` clamped, 429
   then 200, 500 three times gives `[]` after exactly 3 requests, 400 and 401 not retried with the 401 at error level, missing
   key once, `legacy` still reaching Tavily; plus routing, usage logging, key-never-printed, six parallel searches and a
   wire-level group running the real `requests` library against a local HTTP server). 8,047 (main after the audit) + 137 =
   8,184. One full run of `tests/unit tests/integration tests/static` on Python 3.13 in a reduced environment (no torch or
   `laya`; `guardrails-ai` installed with `--no-deps`; 3 xdist workers) gave 8,184 passed, 0 failed, 107 skipped, 9 xfailed.
   **Replace the table row's numbers with your own full run**, as the baseline note asks. `ruff check` (the pinned
   selection) is clean. A mutation check (25 deliberate breakages, among them the key in the body, a fall-through to
   Tavily, the default flipped, 2 or 4 attempts, only timeouts retried, a wrong backoff or `Retry-After` cap, 200 instead of
   20 domains, `-` entries kept, logging on every status, no error-level log, an untruncated body, an extra body key, an extra
   `date` key and the key printed) failed the tests every time. The dummy key in the tests is low-entropy on purpose, so the
   gitleaks generic-key rule in CI has nothing to flag.

## Notes PV-06 (2026-12-12)

Changes `backend/utils/llm_client.py` (price table, `_compute_cost_usd`, one import), `backend/eo/credits.py` (long-prompt tier),
`backend/config/credits.json`, `backend/config/plans.json`, `backend/tests/unit/test_credits.py`; adds
`backend/tests/unit/test_credit_pools.py`. `eo/usage_ledger.py`, `eo/plans.py`, `eo/model_catalog.py` and the callers of
`credits_for()` are untouched (guide section 5: "data fixes only"). Nothing selects Haiku yet, so Haiku spend is still zero.

1. **The four rows, read from the providers' own pages on 2026-12-10 (dated in `llm_client.py` and `credits.json`).**

   | Model | Input | Cached | Output | Guide (2026-11-18) | Source |
   | --- | ---: | ---: | ---: | --- | --- |
   | `openai/gpt-oss-120b` | 0.33 | 0.165 | 0.71 | 0.15 / 0.075 / 0.60 | console.groq.com/docs/models (stored copy 2026-12-10); cached = 50% of input per console.groq.com/docs/prompt-caching |
   | `openai/gpt-oss-20b` | 0.17 | 0.085 | 0.36 | 0.075 / 0.0375 / 0.30 | same |
   | `claude-haiku-5-5` (up to 100,000 prompt tokens) | 0.10 | 0.01 | 0.50 | same | platform.claude.com/docs/en/models/haiku-5-5/overview |
   | `claude-haiku-5-5` (over 100,000, whole request) | 0.50 | 0.05 | 2.50 | same | same |
   | `gemini-3.1-flash-lite` | 0.25 | 0.025 | 1.50 | same | input/output: Google's launch post; cached: Google Cloud's price list (UNVERIFIED on ai.google.dev, whose pricing page did not show the numbers when read) |

   **Decision for you: Groq's prices differ from the guide's.** Groq's own models page now lists $0.33 / $0.71 and $0.17 / $0.36, and
   a price-change tracker dates the rise to 2026-12-01. Every other source I found, and the guide, still held the October figures.
   The guide says to re-open the provider's page and write the date, so the file holds Groq's current numbers. **Re-open that page
   on the day you apply this.** If Groq's page shows the old prices again, revert the two Groq rows, the two Groq cached values
   and the two pools in note 3.
2. **Long-prompt tier.** `config/credits.json` gets `"claude-haiku-5-5": {"cached_input": 0.01, "long_prompt": {...}}` in the
   shape the guide gives. `eo/credits.py` reads it (a malformed row is dropped with a warning and the short prices stand); when
   the call's total prompt (`input`, which already holds plain + cache reads + cache writes) is **over** 100,000, the whole request
   is priced at the long row. Exactly 100,000 is short (the pages say "up to 100K"; UNVERIFIED at exactly 100,000).
   `_compute_cost_usd()` applies the same row through a new `credits.long_prompt_prices()`, so `llm_call_log` and the ledger's
   `cost_usd` follow the tier. `prices_for()` takes an optional third argument (the prompt size); `credits_for()` and
   `cost_usd_for()` keep their signatures, so `codeagent/metering.py` and `hello.py` are unchanged.
3. **Credit pools (`config/plans.json`), recomputed with the guide's method and today's prices.** Mix 45 / 15 / 25 / 15, 70% input /
   30% output, no cache discount. Blend **$0.3826 per million tokens** (the guide's $0.298 used Groq's older prices; my script
   reproduces the guide's 1,194 / 90 / $2.10 / $2.60 exactly with those prices, so the method is the same).

   | Plan | Was | Guide | **Now** | Why |
   | --- | ---: | ---: | ---: | --- |
   | Basic | 1,690 | 1,194 | **1,530** | 4.0M tokens x $0.3826 = $1.5304 |
   | Free | 81 | 90 | **115** | 0.30M tokens x $0.3826 = $0.1148; 81 buys only about 212K tokens at this blend |
   | Moderate, Ultimate | 7,110 / 20,730 | untouched | 7,110 / 20,730 | PD-6 |

   `tests/unit/test_credit_pools.py` recomputes both pools from the shipped price rows, so a price edit without a pool edit fails.
   **The mix is an assumption**; re-run it with the real routing mix from PV-19's canary. If you prefer the guide's literal numbers
   (1,194 / 90), the Groq rows must be the old ones too, or Basic would deliver only about 3.1M tokens, not 4.0M.
4. **Existing accounts (guide step 5): not done, needs your database.** Run
   `SELECT plan, credit_pool, count(*) FROM user_plans GROUP BY 1, 2;`. If there are no paying users, nothing else changes. If
   there are, `user_plans.credit_pool` is stored per account, so only new subscriptions get the new pools; write your decision here.
5. **Gate recompute (guide step 6), with PV-05's finding.** Basic cost at cap = LLM $1.53 + images $0.27 + TTS $0.32 + sandbox
   $0.07 + search, against the $7.31 local price and the 45% limit. Perplexity is $0.005 per request.

   | Basic's 50 searches | Search | Total | Share of $7.31 |
   | --- | ---: | ---: | ---: |
   | 1 request each (the guide's case) | $0.25 | $2.44 | **33.4%** |
   | 3 requests each (the guide's second case) | $0.75 | $2.94 | **40.2%** |
   | all 50 are uncached part-price lookups, 6 requests each (PV-05 note 5) | $1.50 | $3.69 | **50.5%, over the limit** |
   | the same at 8 requests each | $2.00 | $4.19 | 57.3%, over the limit |

   The first two pass, as the guide expects (with the older Groq prices and the guide's 1,194 they were $2.10 / 28.7% and
   $2.60 / 35.6%). The last two are an extreme (every search an uncached part lookup; `eo/price_cache.py` makes repeats free),
   but they show the gate is not safe against a price-lookup-heavy user: the break-even is **220 Perplexity requests a month**
   (about 36 uncached part lookups at 6 requests each), and `test_basic_gate_break_even_is_about_220_perplexity_requests_a_month`
   pins it. **Decision for you / PV-19:** measure the real share of uncached lookups in the canary; if it can be high, cap
   Perplexity requests per user, lower the 6 vendor searches per part, or raise the Basic price. **Not done: the rulebook.**
   `MiniMe_Financial_Strategy_Rulebook.md` is not in this repository, so the lines the guide names (the Basic LLM line, the
   search line at $0.008 per search, the model names, the other three gates) are yours to update with these numbers.
6. **What credits still do not model.** (a) An Anthropic cache WRITE costs 1.25x input ($0.125, or $0.625 over the threshold);
   `credits.py` bills a write as an input token, so a written token is under-charged by 25%. Nothing writes an Anthropic cache
   yet, and the guide's PV-06 specifies no write price; revisit when PV-03 or a chain starts caching. (b) Gemini charges $1.00
   per million cached tokens per hour for cache storage; nothing here creates a Gemini cache. (c) The web ledger still prices a
   call from `_compute_cost_usd()` (no cache discount), as before; only the M2C metering uses `credits_for()` with cached tokens.
   Wiring the web ledger to it is outside this patch (section 5: ledger "data fixes only").
7. **Existing tests changed:** only `test_credits.py::test_shipped_credits_json_values_are_sane` (it now accepts the nested
   `long_prompt` row) and the helper `_all_priced` (it also checks each model's long row against the default). The guide's
   "default is at least as expensive as every row" test passes unchanged in meaning: 1.0 / 1.0 / 3.0 covers the long row.
   `config/credits.json`'s gpt-oss-20b entry is now only `{"cached_input": 0.085}` (guide step 3: the table owns input and
   output); the existing test that every table model has a cached price there still passes.
8. **Tests and checks.** 38 new tests (30 in `test_credits.py`, 8 in `test_credit_pools.py`, parametrized rows counted), each
   expected number worked out by hand: a 60K Haiku call at the short rate, 110K and 60K + 50K cache reads at the long rate, the
   100,000 / 100,001 boundary, malformed rows, the four shipped rows, the pools, the gate and its break-even. Full run of
   `tests/unit tests/integration tests/static` on `main` at `3de4595` (PV-05) plus this patch, Python 3.12, reduced environment
   (no `torch` or `laya`), 3 xdist workers: **8,222 passed, 0 failed, 107 skipped, 9 xfailed** (PV-05's 8,184 plus 38).
   A mutation check (thirteen deliberate breakages: `>=` for `>`, long row ignored, tier from plain tokens only, the tier missing
   in `_compute_cost_usd`, four stale prices, the old 20b entry, both old pools, a malformed row accepted) failed the tests every
   time. **Replace the numbers with your own full run**, as the baseline note asks.

## Notes PV-07 (2026-12-12)

Adds `backend/utils/key_balancer.py`, `backend/config/provider_limits.json` and `backend/tests/unit/test_key_balancer.py`.
No existing file is edited except this one (PATCHES.md). **Not wired:** nothing outside the test imports the module (a test enforces
it; PV-13 or PV-14, whichever lands first, deletes that test), so production behaviour is unchanged. Written against the
guide's PV-07 section (API, behaviour, config knobs, test list) and PD-13, 4.2 and 4.6.

1. **API as specified.** `acquire(pool, est_tokens, *, preferred, session_id, max_wait_s=4.0) -> Lease`,
   `release(lease, *, actual_tokens, outcome, retry_after_s)`, `is_blocked(key_env)`, `snapshot()`, `PoolBusy(wait_hint_s)`.
   Two additions: `PoolHasNoKeys(PoolBusy)` (a pool with no configured key, so PV-14 can "skip the step with one warning"
   from one `except`), and `set_waiter(fn)` (note 3). `release` is idempotent and never raises; an unknown `outcome` is logged
   once and treated as `server_error`.
2. **Tokens are an int or an `(input, output)` pair.** The guide gives one `est_tokens` number but Anthropic limits input and
   output tokens separately (`itpm`, `otpm`). An int counts as input; `tpm` is checked on input+output, `itpm` on input,
   `otpm` on output. **PV-14 should pass the pair wherever the usage has both** (the response's usage block), and pass
   only UNCACHED input (cached input does not count for Groq and, for most Anthropic models, for the limit).
3. **Shutdown and stopped runs: injected, not imported.** The guide says waits go through the interruptible sleep (so
   `request_shutdown()` and a run cancel end them) and also that the module must not import `llm_client`
   (`_interruptible_sleep` and `RunStopped` live there, and `run_guard` imports `llm_client` back). So every wait calls one
   function, `waiter(seconds, session_id)`, default `time.sleep`, replaced with `key_balancer.set_waiter(fn)`. **PV-14 must
   call it once at import of `llm_client`:**
   `key_balancer.set_waiter(lambda s, sid: (run_guard.raise_if_stopped(sid), _interruptible_sleep(s, sid)))`.
   Two tests build exactly that waiter from the real functions and check `ShutdownRequested` and `RunStopped` end a wait at
   once. Until PV-14 does this, a wait is a plain bounded sleep of at most 0.25 s per slice (nothing calls it yet).
4. **State is per (pool, key), `is_blocked(key_env)` looks in every pool.** Groq limits are per model, and in dev mode the one
   `DEV_GROQ_API_KEY` serves both Groq pools, so two pools must not share one counter. In production every key name belongs
   to one pool, so this is the guide's "per key".
5. **Choices the guide leaves open.** A 429 with no `Retry-After` blocks for 5 s (`DEFAULT_RETRY_AFTER_S`; the concurrency
   halves anyway); the clamp is 1 to 20 s as specified. `rpd` (in the guide's JSON for Groq) is enforced as a 24 h request
   count in one-minute buckets, with the same target fraction; there is no `tpd`. The load score uses the scaled budgets
   (limit x `LLM_TARGET_FRACTION` x `LLM_PROCESS_SHARE`), not the raw limits (same ranking, so `preferred`'s 0.15 margin is
   measured on the budget). A request larger than a whole budget raises `PoolBusy(reason="too_large")` at once instead of
   waiting the full budget for something that can never fit (the guide: a prompt over 8K tokens "can never succeed" on a
   Groq free key); PV-14 then moves to the next step. `snapshot()` reports `blocked_for_s` and `unhealthy_for_s` (seconds
   left) rather than absolute `blocked_until` times, because the clock is monotonic and an absolute value means nothing to
   the UI; it also adds `requests_24h`, `granted`, per-pool `budgets` and `pool_busy_count`, and re-reads every pool's keys
   on each call.
6. **`config/provider_limits.json` (what is filled in and what is not).** The structure and the Groq Developer numbers
   are the guide's (1,000 rpm / 250,000 tpm / 500,000 rpd per model; **not independently verified**: Groq shows them only in
   the console). The dev Groq rows are the guide's 30 rpm / 8,000 tpm plus `rpd: 1000`, which I added after reading Groq's
   Free-plan table (30 rpm, 1K rpd, 8K tpm, 200K tpd per model, `console.groq.com/docs/rate-limits`, 2026-12-11).
   **Left `null` (the balancer learns them from 429s): `gemini` (Google shows per-model limits in AI Studio only) and
   `anthropic`.** For Anthropic, `platform.claude.com/docs/en/api/rate-limits` (2026-12-11) now publishes Haiku 5.5 on the
   Start tier as 4,000 rpm / 2,000,000 itpm / 400,000 otpm; I did not write those in because a new organisation can be in
   the lower, unpublished Evaluation tier, and a limit set too high means 429s. **Open Console -> Limits for the organisation,
   then put the real numbers in the file** (the `_note` says the same). Rule 7 of the guide: the file is dated.
7. **Knobs.** The five `LLM_*` variables are read when the balancer is built; a bad value falls back to the default with one
   warning, and the target fraction defaults to the file's `target_fraction` when the variable is unset. The balancer itself
   uses `LLM_TARGET_FRACTION` and `LLM_PROCESS_SHARE` (the latter scales every limit and both concurrency bounds, minimum 1).
   `LLM_ACQUIRE_WAIT_S`, `LLM_ACQUIRE_WAIT_LAST_S` and `LLM_RETRY_AFTER_MAX_S` are policies of the CALLER (4.2; they become
   `max_wait_s` and the 429 decision in PV-14): the balancer parses them and exposes them in `snapshot()["settings"]`.
8. **Tests.** 86 new, all green, fake clock and fake sleep (the two thread tests yield 0.5 ms at a time and wait for no
   window). Covers every bullet of the guide's test list: concurrency 2 with eight threads; `PoolBusy` after exactly 4 s of fake
   time; alternation, load, `preferred` within 0.15; a full token window skipped until it slides; null limits; 429 halving,
   the 1 to 20 s clamp, other key at once, 3 s waited or `PoolBusy` when the budget is shorter; +1 after 20 quiet seconds
   and never above the maximum; `auth`/`billing` for 5 minutes and "all unhealthy still returns one"; shutdown and stopped run;
   a second env key visible without a restart; `LLM_PROCESS_SHARE=0.5`; no key value in the snapshot, the logs or a lease.
   Also: pacing, rpd, the oversize request, the JSON file (matches the guide, tolerates a missing or broken file), the
   defaults against `.env.example`, a 3,000-step random run that recounts the window sums after every step, and the static
   rules (imports only the catalog and the standard library; no importer yet). A mutation check (25 deliberate breakages,
   such as no halving, no clamp, no pacing, a wrong unhealthy time, `preferred` always winning, no refund, keys never
   re-read) failed the tests every time. Re-run here, all green: the three other codebase-scanning unit files and
   `tests/static`. **The full suite was not run in this environment** (one CPU core, no `laya`/torch/`faster-whisper`):
   expected = PV-06's 8,222 + 86 = 8,308; **replace the row with your own full run**.

## Notes PV-08 (2026-12-12, reasoning effort by run mode)

**This patch changes live behaviour; merge it to `main` only after the staging check in "Done when" (note 9).** Adds
`backend/eo/run_settings.py`, `backend/tests/unit/test_run_settings.py`, `backend/tests/unit/test_effort.py` and
`backend/tests/manual/test_reasoning_effort.py`; changes `backend/utils/llm_client.py`, `backend/eo/model_catalog.py`,
`backend/eo/executor.py`, `backend/eo/concurrency_gate.py`, `backend/eo/panel.py`, `backend/api/task_runner.py` and three
PV-02 tests.

1. **What a call does now.** A chain step's `effort_class` (none counts as `standard`) and the run mode (`run_settings.mode_for`)
   pick a cell of `EFFORT_TABLE`; `EFFORT_PARAM` turns the level into the provider's value. The result goes on a **copy** of the
   step as `step["effort"]` (the provider's value) and `step["effort_level"]` (`min`/`low`/`medium`/`high`; the headroom is keyed by
   the level, because `min` and `low` are both `low` on Groq and Haiku). It is sent as `reasoning_effort` to Groq gpt-oss (with
   `include_reasoning=False`, as before) and to Gemini, and as `output_config={"effort": ...}` to Haiku, on both the blocking and
   the streaming path. Only models the catalog knows are touched (`gpt-oss-120b`, `gpt-oss-20b`, Haiku 5.5, Gemini 3.1
   Flash-Lite); any other model on any provider keeps exactly what it had (a Groq model outside gpt-oss keeps its own
   `_GROQ_REASONING_EFFORT_BY_MODEL` value). An explicit valid `step["effort"]` still wins (nothing in the codebase sets one;
   the PV-02 tests do). **The guide puts this in `_run_chain_step`; that function does not exist before PV-14, so the effort is
   resolved at the top of the step loop of `_walk_chain_once` and of `stream_completion`, once per attempt.** PV-14 moves it.
2. **Live behaviour that changes (the reason for the staging check).** gpt-oss was fixed at `low`; it now follows the table
   (`auto` + `standard` is still `low`; `beast` is `high`). Gemini calls had no effort and now carry one (`minimal` in `fast`).
   A bare Anthropic step used to run at `medium`; it is now `standard` of the mode (`low` in `auto`). Reasoning tokens are
   billed as output, so `fast` and `simple` get cheaper and `expert` and `beast` dearer.
3. **`eo/run_settings.py`** follows the guide: `bind(session_id, mode)`, `unbind(session_id)`, `scope(session_id, mode)`,
   `mode_for(session_id)`; a context variable first, then the session binding for `ThreadPoolExecutor` workers; imports nothing
   from the codebase (a test pins both that and that its five modes equal the catalog's). A mode that is not one of the five,
   in any case, is `auto`. Two live scopes on one session id: the later wins; **one warning is logged only when their modes
   differ**, because the same id with the same mode is the normal nesting (`task_runner` binds, then `execute_graph` binds
   again inside it). Extras beyond the guide: `attach_session` (for the three entry points that mint their own id, like
   `usage_context.attach_session`), `applied` (a decorator that reads `mode` and `session_id` from the call's own arguments),
   `carry` (moves the scope onto a pool thread that has no session id), `current`, and the counters of note 6.
4. **Where the mode is bound.** `task_runner`: `run_task`, `preview_task`, `confirm_task` and `run_task_from_template` carry
   `@run_settings.applied` **above** `@usage_context.attributed("web")` (`tests/static/test_usage_ledger_call_sites.py` pins
   the second decorator directly above the `def`), and `attach_session` runs next to the three existing
   `usage_context.attach_session` calls. `execute_graph` and `resume_graph` open a second scope. `concurrency_gate.run_gated`
   and the two `panel.run_panel` member votes carry the scope onto their pool threads, next to what `usage_context` already does.
   **`api/routes/tasks.py` (the resume route) is not changed**: the guide asks for a binding there, but the route does not know
   the run's mode; `resume_graph` reads it from the stored snapshot (`snapshot["mode"]`) and opens its scope before any LLM call
   (a test pins that order), which is the same thing. Revisit if a later patch adds an LLM call to the route itself.
5. **Headroom is one table keyed by level**, as the guide says: `REASONING_HEADROOM = {min: 0, low: 512, medium: 2048, high: 6144}`
   in the catalog, added to `max_tokens` (explicit or default) for the three model families, capped at the model's
   `max_output_tokens`. **This supersedes PV-02 note 7 for Anthropic** (`low` +0, `medium` +2,048, `high` +6,144): at the level
   `low` Haiku now gets +512, at `min` +0. A step with only an explicit provider value and no level gets the lowest level that
   maps to it, so the PV-02 numbers still hold for the PV-02 tests. The four numbers are starting guesses (PV-19 measures them).
   Groq's per-minute clamp in `generate_text()` (`rate_ledger`, Root Cause A) still runs after this sizing and can cut a large
   budget back: with the free-tier figure a `heavy` call asking for 3,000 plus the headroom is sent as 7,799. It goes away in PV-14.
6. **Recording.** One `DEBUG` line per call on the logger `utils.llm_client.effort` (`mode`, `class`, `level`, `value`, `model`),
   and an in-memory counter per `mode/level` (`run_settings.effort_counts()`, `reset_counts()`) for the `key-balancer-stats`
   route of PV-16. It counts attempts, so a call that falls through two steps counts twice.
7. **Three PV-02 tests were edited**, because a bare Anthropic step is no longer `medium`: `test_empty_text_retries_once_at_four_times_the_budget`,
   `test_the_retry_budget_is_capped_at_the_catalog_maximum` and `test_the_step_model_and_default_budget_reach_the_request`
   now pass `effort="medium"` explicitly. They test the retry and budget logic, which did not change. The class is still `standard` for every chain until
   PV-10, and `ROLE_EFFORT_CLASS` is still empty: the recommended `heavy` for `eo/panel.py` arrives with PV-10 (the panel
   chains do not carry a class yet).
8. **What the tests prove, and what they cannot.** 50 tests for `run_settings` (including a worker thread with only the session id,
   two runs with different modes at once, and bindings gone after the scope) and 207 for the effort (every mode × class × provider
   cell; the request body of a fake Groq, Gemini and Anthropic client on both paths; no `thinking_level`/`thinking_config` with
   Gemini; no `reasoning_effort="none"` with gpt-oss; headroom and its cap). A mutation check (20 deliberate breakages: mode ignored,
   step mutated in place, effort not sent on each path, no headroom, no-class steps left alone, explicit effort not winning, Gemini
   `min` wrong, headroom keyed by value, pool threads losing the mode, binding dropped, earlier scope winning, mode not normalized,
   a missing decorator, `resume_graph` unscoped, qwen getting an effort, no counting, panel votes losing the mode) failed the tests;
   one (qwen on Groq getting an effort) first survived and got its own test. One full run on Python 3.13 in a reduced environment (no torch, CUDA or `laya`; `guardrails-ai` with `--no-deps`)
   on top of PV-07 gave 8,565 passed, 107 skipped, 9 xfailed and 0 failed. **Replace the row's numbers with your own full run.**
   **Not verified: that Google's OpenAI-compatible endpoint accepts `reasoning_effort="minimal"` for `gemini-3.1-flash-lite`.**
   `tests/manual/test_reasoning_effort.py` (skipped without `DEV_GROQ_API_KEY`, `DEV_GEMINI_API_KEY`, `DEV_ANTHROPIC_API_KEY`) makes one
   real call per provider and level and has **not been run**: it needs your keys. If the `minimal` case gets a 400, set
   `EFFORT_PARAM["gemini"]["min"]` to `"low"` in the catalog and change the one test that names it.
9. **Done when (yours to do):** unit tests green (done), then a staging run in `fast` and one in `beast` on the same task show clearly
   different reasoning-token counts in the usage log. Rollback: revert the commit.

## Notes PV-09 (2026-12-12): registry becomes a view of the catalog

Changes `backend/eo/registry.py`, `backend/eo/model_catalog.py`, `backend/eo/worker_pool.py`, `backend/eo/panel.py` and the
private worker selectors of four agents; adds `backend/tests/fixtures/registry_before.json` and four test files. Built and
checked on top of `main` at `8cfcf15` (PV-08). **Between PV-09 and PV-10 do not run the app on staging** (note 6).

1. **What it does.** `AGENT_CAPABILITIES` (about 440 lines, 53 accounts) is now `build_agent_capabilities()`: one entry per
   configured production key (`pool_keys`), a pool with no key set holds one placeholder named `primary_key(pool)`, each entry
   has the same three fields, and `natural_roles` of every entry is the full set of the 40 role tags in the snapshot
   (`ALL_ROLE_TAGS`, kept equal to `registry_before.json` by a test). `refresh_agent_capabilities()` rebuilds the table **in
   place**: `eo.panel`, `eo.dynamic_chain` and others bind the name at import, so replacing the object would leave them stale.
   The table is built at import from the environment; a key that appears later needs a refresh. The catalog gained `strengths`
   per pool, `pool_key_names(pool)` and `pool_order(slot)`. `strengths` are all marked `UNVERIFIED` (nothing was measured on
   the four models); replace them with eval results in PV-19. With `MINIME_USE_DEV_KEYS=1` both Groq pools share
   `DEV_GROQ_API_KEY`, so that is one entry, not two.
2. **`_select_workers`** returns exactly `worker_count` entries, cycling the eligible keys with those of the role's preferred
   pool first (the pool order of the role tag's slot, else the `work` slot, silently: a role tag is not an unknown role). Keys in
   no catalog pool come last. Signature, `key_override` precedence, the empty-pool `RuntimeError` and the
   `worker_pool_selection` event (its `selected` is now the full cycled list) are unchanged. The module no longer imports
   `get_quota_snapshot`.
3. **Four more selectors had the same cut and are fixed too, though the guide lists only `worker_pool`.** `reviewer`,
   `extraction_table_builder`, `note_table_builder` and `security_scanner` each took `ranked[:worker_count]`; with four accounts a
   five-worker pool became four, which breaks the patch's own rule (no mode loses workers). They keep their quota ranking and
   now cycle it. The suite showed it (12 failures on the first full run). PV-12 still reviews committee sizes.
4. **`security_scanner` has one transitional change.** It builds Cloudflare `{account_id_env, token_env}` slots from registry
   names, and a catalog key has no such pair. `_token_env_for` now returns a `PROD_`/`DEV_` name unchanged instead of raising, so
   the scanner does not crash; its Cloudflare call cannot authenticate with it, and the existing fallback to the raw
   Gitleaks/Semgrep findings applies until PV-11c moves it onto `slot_chain("code")`. Other unknown names still raise.
5. **Panel.** `_best_match`'s `exclude` set is resolved through `resolve_legacy_key_env` (slot hint from `ROLE_TO_SLOT`, silent
   while that map is empty), so an old name from a stored `key_overrides` excludes the account it now means. New helper
   `resolve_key_overrides(plan)` resolves a whole map (strings, lists, lists nested in lists) and is for the loading point in
   PV-10 step 3. Everything is a hint: an unusable name is left as it was and never raises. **Two guide points differ from the
   code.** The Panel's prompts do not list accounts (`eo/inspector.py`'s prompt and the brief writer name none; the only hire
   output is `agent_key`), so there was no list to reword; the `staff_task` docstring now says a hire is a hint. And the guide's
   test says `GEMINI_API_KEY_14` "resolves to `GEMINI_API_KEY`", which is a retired name; it resolves to
   `primary_key("gemini")` (`PROD_GEMINI_KEY_1`), as Appendix B and PV-10 say, and the test asserts that.
6. **Transitional state until PV-10.** The chain builders in `generic_worker.py` and `dynamic_chain.py` still use their own
   `PROVIDER_DEFAULT_MODEL` (no `anthropic` entry, so an Anthropic account gets model `""`) and `_chain_step_for(old name)` still
   raises `KeyError` (H7). `quota_sentinel` and the Panel's quota ranking see no usage for the new names, so `_best_match`
   returns the first key of the registry every time. All of that is PV-10 and PV-15.
7. **Test expectations changed (all listed here).**
   `test_agent_code_editor.py::TestRegistry` (was "8 `OPENROUTER_*` accounts"; now every account carries `code_editor` and is a
   `PROD_`/`DEV_` name); `test_key_override.py` two scanner tests (they pin the old Cloudflare accounts in the scanner's own
   table with a fixture until PV-11c); `test_agent_source_manager_exec.py::...test_emits_agent_start_with_worker_labeled_event`
   (used the retired name `OPENROUTER_API_KEY_1`, now `PROD_GROQ_120B_KEY_1`); `test_eo_worker_pool.py` rewritten (the quota
   rotation tests are replaced by cycling and preferred-pool tests); `test_eo_product_tier_map.py` needed no change.
8. **New tests, 4 files plus additions.** `test_registry_catalog_view.py` (snapshot union, every old tag has a candidate, one more
   entry with `PROD_GROQ_120B_KEY_2`, dev keys, in-place refresh), `test_eo_panel_legacy_hints.py`,
   `test_pv09_private_worker_selectors.py`, and new catalog tests in `test_model_catalog.py`. The real-registry worker-pool tests
   cover "four keys, five workers returns five".
9. **Suite numbers.** Full run of `tests/unit tests/integration tests/static` on `main` at `8cfcf15` (PV-08) plus this patch,
   Python 3.13, reduced environment (no `torch` or `laya`), 2 xdist workers: 8,676 passed, 0 failed, 107 skipped, 9 xfailed (PV-08 expected 8,565, plus 111). An earlier run on a PV-02 base had 12
   failures, all of which pass without this patch; they led to notes 3 and 4. **Replace the row with your own full run.**
10. **Lint.** CI's `ruff check .` (ruff 0.17.1, `select = E4/E7/E9/F`) was failing on `main` with one F401 that this patch did
    not cause: `tests/unit/test_credit_pools.py` (PV-06) imported `utils.llm_client` and never used it. The import is removed
    here, and `ruff check .` is clean on the patched tree.


## Notes PV-10 (2026-12-13): chain builders on the catalog

Changes `backend/eo/dynamic_chain.py`, `backend/agents/generic_worker.py`, `backend/eo/executor.py` (one line), and three small
transitional pieces (note 4) in `backend/eo/model_catalog.py`, `backend/utils/llm_client.py` and `backend/eo/concurrency_gate.py`.
Adds `tests/unit/test_dynamic_chain_catalog.py`, rewrites `tests/integration/test_dynamic_chain_redundancy_gate.py`, and adds
`step_key_hint` tests to `test_model_catalog.py`. Built and checked on top of `main` at the PV-09 commit.
**Between PV-10 and PV-11 the app is runnable again** (the note 6 hazard of PV-09 is closed); see notes 4 and 5 first.

1. **What it does.** `build_fallback_chain(role, quota_status=None, max_steps=None)` is
   `slot_chain(slot_for_role(role), role)[:max_steps]`: the slot's preferred models, then every other catalog model once (the
   tail rule, PD-11). A step is `{provider, model, pool, key_env, effort_class}`; `key_env` is a hint (the pool's primary key).
   `build_fallback_chain_excluding(role, exclude_keys, quota_status=None)` resolves legacy names in `exclude_keys`
   (`resolve_legacy_key_env`, slot of the role; a name it cannot resolve is kept as given, a non-string is ignored, a lone
   string counts as one name), **drops** the `key_env` of every step whose hint is excluded, never removes a step and is never
   empty. `chain_step_for(agent_key)` resolves any name and returns the default step of that key's pool (a new name keeps its own
   number; old Groq, Gemini and Anthropic names map to their pool; a retired-provider name returns the default slot's primary
   step and logs a warning; an unknown name, a non-string or `PERPLEXITY_API_KEY` raises `KeyError`). `PROVIDER_DEFAULT_MODEL`
   is read from the catalog: `{groq: openai/gpt-oss-120b, gemini: gemini-3.1-flash-lite, anthropic: claude-haiku-5-5}`.
   Names and signatures are unchanged for all 32 caller files; `quota_status` is accepted and ignored, and the builders no
   longer call `get_quota_snapshot`. The ranking helpers (`_rank_accounts`, `_candidate_pool`, `_ensure_cross_org_redundancy`,
   `_dynamic_max_chain_steps`, `_rank_by_live_headroom`, `_headroom_score`, `_org_for`, `_cloudflare_token_env_for`) stay in
   place, unused, with their own tests, until PV-15.
2. **`generic_worker.py`.** `_chain_step_for` and `_build_fallback_chain` are thin wrappers (deferred imports, as the module's
   cycle note requires). **Two things differ from "same behaviour behind the same names".** (a) `_build_fallback_chain` returned
   a list of key *names* that `run()` turned into steps one by one with `_chain_step_for`; with models now differing inside one
   chain, that round trip would drop the slot's and the role's `effort_class` and could not tell two models of one provider
   apart. It now returns the steps themselves. Its only caller is `run()`; nothing else in the tree or the tests used it.
   (b) `run()` no longer passes `_dynamic_max_chain_steps(...)` (3 to 6 by live providers, which is always 3 with three
   providers) but `max_steps=None`. With 3 the fourth model of every chain (the tail) was cut off, which breaks the tail rule for
   every generic role. `_dynamic_max_chain_steps` in `generic_worker.py` is now unused and waits for PV-15 like the one in
   `dynamic_chain.py`. The `key_override` path resolves the name with `resolve_legacy_key_env(name, slot=slot_for_role(role))`,
   puts that step first (hint, `effort_class` of the role) and then the role's whole slot chain **minus the model that first
   step already covers**, so a Panel choice is a preference and every model stays reachable. An unknown name still raises
   `KeyError`, as before.
3. **Stored plans (spec step 3).** No chain *step* is ever stored: the paused-run snapshot (`paused_execution:<session>`) holds
   `agent_names`, `role_names` and `key_overrides` (account *names*) and nothing else, so there is nothing for
   `resolve_legacy_step` to pass. The single place the names come back from storage is `resume_graph()`; it now passes
   `snapshot["key_overrides"]` through `eo.panel.resolve_key_overrides` (written and tested in PV-09 for exactly this, and not
   wired anywhere until now). The stored snapshot itself is left as it was written. Without this line a resumed run handed the
   old name to agents that still index their own tables (hazard H7).
4. **Transitional pieces (each is deleted by the patch named).** The old retry engine reads `step["key_env"]` in three places and
   cannot run a step whose hint was cleared, and `hardware_speccer._populate_prices` and the executor's concurrent groups pass
   exactly such chains to `generate_text`. Without a fix every second parallel worker would hit `KeyError: 'key_env'` (in
   `_populate_prices` that is swallowed per part, so it would show up only as missing prices). So: `model_catalog.step_key_hint(step)`
   (the step's own hint, else `primary_key` of its pool, else None; never raises; tested), used by `llm_client._step_with_key_hint`
   at the two chain walkers and at the look-ahead (**removed in PV-14**, when the balancer picks the key), and by
   `concurrency_gate._candidate_identity` (**removed with the module's internals in PV-15**). Until PV-14 "another key of the pool"
   therefore means the pool's primary key; with one key per pool that is the only key there is anyway.
5. **Not in this patch.** The `long` slot has no role (guide 4.1: "none: chosen by size") and the builders receive no prompt, so
   nothing here routes a long prompt to `long` or checks that `gpt-oss-120b` fits; the catalog's comment that this check happens
   "at chain-build time (PV-10)" is not backed by PV-10's own spec. Decide where it lives (the place that sees the prompt) before
   PV-14. Also: `ROLE_TO_SLOT` is still empty, so every role runs on `work` (one warning per role per process) until PV-11; the
   retry in `generic_worker.run()` after a full failure now rebuilds an identical chain, so it is one more full pass, not a
   fresh ranking; and `generic_worker.PROVIDER_DEFAULT_MODEL` (read by `eo/quota_sentinel.py`) is untouched.
6. **Test expectations changed (all listed here).** `tests/integration/test_dynamic_chain_redundancy_gate.py`: the three tests
   asserted the old quota ranking and the forced second organisation; rewritten for the same three intents (a Groq cascade cannot
   give an all-Groq chain; a step cap keeps the leading steps and two steps span two providers; quota and headroom no longer
   reorder anything). Two of the three failed on the unchanged file, as expected. No other existing test changed. The tests of the
   unused helpers (`test_dynamic_chain_cross_org_redundancy.py`, `_headroom_score.py`, `_rank_by_headroom.py`) still pass and are
   removed with the helpers in PV-17.
7. **New tests (97).** `test_dynamic_chain_catalog.py`: one invariant test per role tag of `registry_before.json` (40: non-empty,
   every catalog model once with the slot's own models first, at least two providers, five-field steps with the pool hint,
   excluding every configured key gives the same steps and no hint), effort classes by slot and by role override, unknown and
   non-string roles, `max_steps`, ignored `quota_status`, no `get_quota_snapshot` call, dev keys, exclusion (legacy names, odd
   input, lone string), `chain_step_for` (new, old, retired, unknown names, `DEV_*`), stored retired steps, the generic worker's
   wrappers, override preference, whole-tail chain, resolved old names (fast slot gives the Groq-20b pool), a caller-reserved chain
   used as given, and a pause/resume round trip showing `key_override` handed to the agent is `PROD_GEMINI_KEY_1` for a stored
   `GEMINI_API_KEY_14`. Each of the transitional and resume pieces was reverted once to confirm its test fails without it.
8. **Suite numbers.** Full run of `tests/unit tests/integration tests/static` on the PV-09 tree plus this patch, Python 3.12,
   reduced environment (no `torch` or `laya`; `m2c` installed editable as in CI), one process: **8,773 passed, 0 failed, 107
   skipped, 9 xfailed** (PV-09: 8,676, plus the 97 new cases). `ruff check .` is clean. **Replace the row with your own full run.**
   One integration test (`test_hello_run_e2e`) failed once in a run made before `m2c` was installed and passes with and without
   this patch afterwards; it is environment, not this change.
9. **Done-when still to do by you.** The guide also asks for a staging run of one Balanced build, end to end. That needs real
   keys and was not done here.


## Notes PV-11a (2026-12-13): replace hardcoded chains, batch a (intake and routing)

Built and checked on top of the PV-10 commit. Files: `eo/sga.py`, `eo/inspector.py`, `eo/panel.py`, `agents/responder.py`,
`agents/idea_planner.py`, `agents/prompt_writer.py`, `agents/prompt_writer_lean.py`, `agents/output_organizer.py`,
`eo/fact_summarizer.py`, plus the comment-only mention in `eo/output_guard.py`. Also `eo/model_catalog.py` (`ROLE_TO_SLOT` and
`ROLE_EFFORT_CLASS` entries) and the lint: `tests/unit/_legacy_key_lint.py`, `tests/unit/test_no_legacy_keys.py` (`CLEAN_FILES`
holds the nine files, so later batches only append).

1. **Measured first.** The guide's lint found 47 retired names in code in these nine files (sga 9, panel 11, inspector 4,
   responder 4, idea_planner 3, prompt_writer 2, prompt_writer_lean 6, output_organizer 4, fact_summarizer 3); `output_guard.py`
   had three in comments. All nine files are at 0 now. Every `agent_name=` string is untouched (usage labels).
2. **What each file does now.** Every chain is built **when it is needed**, never at import (`eo.dynamic_chain` imports the
   registry, which imports these modules): `build_fallback_chain("<role>")`, via a deferred import.
   - `sga`: role `sga` (fast). `SGA_CHAINS` is kept as a read-only mapping that builds the chain on each lookup, because
     `eo/conversation_memory.py` (not in this batch) reads `SGA_CHAINS["sga_1"]`. Each step keeps `max_tokens: 1024`. The three
     SGA agents no longer have dedicated accounts, so `sga_1/2/3` get the same chain; spreading them over keys is the balancer's
     job (PV-14). Unknown agent keys raise `KeyError`.
   - `inspector`: role `inspector` (fast); `CHAIN` became `_chain()`, each step keeps `max_tokens: 3000` (the long comment above it
     explains why that budget matters for reasoning models).
   - `panel`: `MEMBER_B_CHAIN`, `MEMBER_C_CHAIN`, `BRIEF_WRITER_CHAIN` became `_member_b_chain()`, `_member_c_chain()`,
     `_brief_writer_chain()`; roles `panel_member_b`, `panel_member_c`, `panel_brief_writer` (work).
   - `responder`: role `responder` (fast); the unused module `CHAIN` is gone. See note 4.
   - `idea_planner`, `prompt_writer`, `prompt_writer_lean`, `output_organizer`: the static `FALLBACK_CHAIN` / `CHAIN` literals
     (and `OPENROUTER_MODEL`, `OPENROUTER_KEYS`) are deleted and the `... or FALLBACK_CHAIN` clause dropped, because
     `build_fallback_chain` never returns an empty chain. Roles: `idea_planner` (work), `prompt_writer`, `prompt_writer_lean`,
     `output_organizer` (fast).
   - `fact_summarizer`: `CHAIN` became `_chain()`; role `fact_summarizer` (fast).
   - The two "also reads the registry" files (`idea_planner`, `output_organizer`) have no code that reads `AGENT_CAPABILITIES`,
     only the builder call; nothing else to change. No batch file had a `log_usage("huggingface", ...)` call.
3. **Roles added to `ROLE_TO_SLOT`** (11): `sga`, `inspector`, `responder`, `prompt_writer`, `prompt_writer_lean`,
   `output_organizer`, `fact_summarizer` -> fast; `idea_planner`, `panel_member_b`, `panel_member_c`, `panel_brief_writer` ->
   work. These are the guide's recommended slots. The three Panel roles are also **`heavy`** in `ROLE_EFFORT_CLASS` (guide 4.5:
   "eo/panel.py is heavy, because plan quality decides the whole run"); the catalog's own comment said PV-11 would add this once
   the Panel had real role keys, which it now has.
4. **Judgment calls, in order of how much they could matter.**
   - **Panel members B and C lose their "distinct lineage".** They were chosen to be different providers; both now start on the
     `work` slot's first model (gpt-oss-120b) because the guide says `work` for the Panel. The catalog already has the answer
     (`vote-b`: Haiku first, `vote-c`: Gemini first); it is a one-word change per role in `ROLE_TO_SLOT` if you want it, plus the
     matching test. I did not do it because the guide's batch table says `work` and PV-12 is the committee patch.
   - **Model change, watch it.** The Inspector classified every task on Qwen (then Gemini); it now starts on gpt-oss-20b at the
     `light` effort class. SGA was already on gpt-oss-20b. `output_organizer` merges the outputs of a whole run and now starts on
     the 20b model (the guide's `fast`), where it started on 120b; there is no `long`-slot routing yet (PV-10 note 5), so a very
     long merge is not sent to a bigger-context model. These are the PV-19 eval candidates.
   - **`responder` key_override** keeps the old rule "an override only affects the primary step", now as a *preference* (that
     key's step first, the role's `effort_class`, every other model still after it, no model twice). Old names resolve to the pool
     they now mean. A name that is not a key at all (the old code passed any string through) is **ignored with a warning**, not a
     `KeyError`, so tier 0 cannot start failing on a hint. `generic_worker` still raises on an unknown name (PV-10).
   - **`SGA_CHAINS` stays as a name** (lazy mapping, see note 2) rather than editing `conversation_memory.py`, which belongs to no
     batch of PV-11.
   - **The lint helper is the guide's, with one change:** `import ast, pathlib, re` is split over three lines, because the repo's own
     `ruff check` (E401) fails on the one-line form.
5. **Test expectations changed (all listed here, none weakened).** `test_agent_idea_planner.py`: the two "falls back to the static
   chain when the dynamic one is empty" tests are replaced by one test with the real builder (work chain, every model once) and
   one asserting `FALLBACK_CHAIN` is gone. `test_eo_fact_summarizer.py`: one assertion (`seen["chain"] == CHAIN`) now compares with
   the catalog chain for the role. `test_agent_responder.py`: `TestKeyOverrideResolution` rewritten: five tests about
   `EO_INSPECTOR_GROQ_KEY_1`, `SOME_OTHER_KEY` and the OpenRouter third step become eight cases (default fast chain, string, old
   name resolved, list uses first entry only, the override never removes a fallback, six kinds of non-key ignored, one step per
   catalog model, no module `CHAIN`). `test_agent_prompt_writer_lean.py`: the five tests that pinned the 6-step chain and the
   "module chain when dynamic is empty" path become three (real fast chain with every model, no retired account in any step, no
   module constants). `test_agent_output_organizer.py`: the `fake_fallback_chain` fixture used to force the removed static path;
   it is now a no-op that keeps its name for the tests that request it.
6. **New tests (50 net).** `test_no_legacy_keys.py` (10: one per file, plus a test of the lint itself) and `test_pv11a_chains.py`
   (34: role map, SGA mapping and its `max_tokens`, fresh copies, unknown agent, `conversation_memory` compatibility, the chain
   `_call_one` and `classify` hand to `generate_text`, Panel wiring, Panel heavy). The Panel wiring tests use a spy on the role
   name because all three Panel roles share a slot and so have *identical* chains; a first version of them passed even with
   member C wired to member B's role. Each wiring was broken once on purpose to confirm the matching test fails.
7. **Suite.** `tests/unit tests/integration tests/static` on the PV-10 tree plus this patch, Python 3.12, reduced environment as in
   PV-10 (`m2c` installed): **8,823 passed, 0 failed, 107 skipped, 9 xfailed** (PV-10: 8,773). `ruff check .` clean. **Replace the
   row with your own full run.**
8. **Not done here.** The guide's "staging run of a task that uses them" needs real keys. The grep that lists every role string
   passed to a builder (needed by PV-12's strict mode) is for the end of PV-11, not per batch; roles of later batches are still
   missing from `ROLE_TO_SLOT` and run on `work` with one warning until their batch lands.

## Notes PV-11b (2026-12-13): replace hardcoded chains, batch b (research, writing, analysis)

Built and checked on top of the PV-11a commit. Files with retired names: `agents/report_writer.py`,
`agents/documentation_agent.py`, `agents/dataset_analyst.py`, `agents/structure_architect.py`,
`agents/source_quality_flagger.py`, `agents/overlapping_checker.py`, `agents/content_adapter_pool.py`. Also changed:
`agents/extraction_table_builder.py`, `agents/note_table_builder.py`, `agents/source_manager.py` (no name hit, but their own
model choice), `eo/dynamic_chain.py` (one new helper), `eo/model_catalog.py` (`ROLE_TO_SLOT`).

1. **Measured first.** The lint found 21 retired names in code in the seven files (report_writer 3, documentation_agent 4,
   dataset_analyst 3, structure_architect 7, source_quality_flagger 1, overlapping_checker 1, content_adapter_pool 2). All are
   at 0 now. `CLEAN_FILES` gained those seven plus the five "also reads the registry" files, which were already clean. Every
   `agent_name=` string is untouched.
2. **What each file does now.** Chains are built when needed, never at import.
   - `report_writer`, `documentation_agent`, `dataset_analyst`: `build_fallback_chain(<own name>)`; the static `FALLBACK_CHAIN` /
     `CHAIN` literals and the `or ...` clauses are deleted.
   - `structure_architect`: `_chain()`, role `structure_architect`; every step keeps `timeout: 30`.
   - `content_adapter_pool`: each variant worker (was a single `openrouter/free` step) and the brief fallback use the role
     `content_writer`.
   - `extraction_table_builder`, `note_table_builder`: `MODELS` (two of its three ids are not in the catalog) is deleted.
   - `source_manager`: a chunk worker had a one-step chain, so one failing provider lost the chunk; it now has the whole chain.
   - `overlapping_checker`, `source_quality_flagger`: the embedding `log_usage("huggingface", ...)` calls are removed (guide
     step 4).
   - `correction_locator`, `source_planner_lean`: no code change; they go through `generic_worker`, so the role map covers them.
3. **Roles added to `ROLE_TO_SLOT`** (12): `source_quality_flagger`, `overlapping_checker` -> fast; `report_writer`,
   `documentation_agent`, `dataset_analyst`, `structure_architect`, `content_writer`, `extraction_table_builder`,
   `note_table_builder`, `correction_locator`, `source_manager`, `source_planner_lean` -> work. No `ROLE_EFFORT_CLASS` entry.
   `source_quality_flagger` makes no model call; its entry only follows the guide's table.
4. **Judgment calls, in order of how much they could matter.**
   - **HuggingFace embedding calls of these two agents are no longer recorded.** `EMBEDDING_BACKEND` still defaults to `hf`
     (PV-04), so until the default moves to `local` that usage is missing from the Token Usage tab. `memory_search`,
     `duplication_checker`, `eo/knowledge_graph.py` and `eo/hw_reference.py` still record theirs.
   - **A worker's key is a preference.** New `build_fallback_chain_preferring(role, key_env)`: a key of one of the slot's own
     pools moves that model's step to the front, so parallel workers spread over providers. A key of a tail-only pool (groq-20b
     for a `work` role) is set on its step without moving it: `worker_pool` rotates through every pool, and that rotation should
     not put a `work` role on the 20b model. An unknown name is ignored with a warning. `generic_worker` and `responder` keep
     their own rule (the caller's key always goes first).
   - **Model change, watch it.** Content variants move from `openrouter/free`, table extraction from qwen / llama fallbacks, to
     the `work` chain (gpt-oss-120b, Haiku, Gemini, then 20b). These are PV-19 eval candidates.
5. **Test expectations changed (all listed here).** `test_agent_documentation_agent.py`: the empty-dynamic-chain case now
   compares with the real role chain and asserts `CHAIN` is gone; one test renamed. `test_agent_dataset_analyst.py`: the
   static-fallback test is deleted (the path no longer exists); one test renamed. `test_agent_content_adapter_pool.py`: the
   single-step OpenRouter assertion now expects the role chain with the key first. `test_agent_source_manager_exec.py`: the same
   for the chunk worker; three unused stubs of `_chain_step_for` removed. `test_agent_source_quality_flagger.py`: the two
   `log_usage` tests are replaced by one asserting that an embedding records nothing. `test_agent_overlapping_checker.py`: the
   autouse `log_usage` stub is removed.
6. **New tests.** `test_pv11b_chains.py` (role map, the preferred-key helper, the role each call site asks for) and twelve
   cases in `test_no_legacy_keys.py`.
7. **Suite.** `tests/unit tests/integration tests/static`, Python 3.12, reduced environment as in PV-10 (`m2c` installed):
   **8,863 passed, 0 failed, 107 skipped, 9 xfailed** (PV-11a: 8,823, reproduced before the change). `ruff check .` clean.
   **Replace the row with your own full run.**
8. **Not done here.** The guide's staging run of a task that uses these files needs real keys. Python 3.11 (the other CI
   version) was not run.

## Notes PV-11c (2026-12-14): replace hardcoded chains, batch c (code)

Built and checked on top of the PV-11b commit. Files: `agents/code_writer_lean.py`, `code_writers.py`, `test_writer.py`,
`fixer_pool.py`, `deploy_config_writer.py`, `reviewer.py`, `reviewer_fixer_lean.py`, `security_scanner.py`,
`performance_reviewer.py`, `dependency_mapper.py`; also `eo/dynamic_chain.py` (one argument on the 11b helper),
`eo/model_catalog.py` (`ROLE_TO_SLOT`) and a comment in `agents/generic_worker.py`.

1. **Measured first.** The lint found 36 retired names in code in the ten files (code_writer_lean 4, code_writers 2,
   test_writer 1, fixer_pool 7, deploy_config_writer 3, reviewer 4, reviewer_fixer_lean 6, security_scanner 5,
   performance_reviewer 2, dependency_mapper 2). All are at 0 now, and the ten files are in `CLEAN_FILES`. Every
   `agent_name=` format is unchanged.
2. **Roles added to `ROLE_TO_SLOT`** (10, all `code`): `code_writer_lean`, `implementer`, `test_writer`, `fixer`,
   `deploy_config_writer`, `verifier`, `reviewer_fixer_lean`, `security_reviewer`, `performance_reviewer`,
   `dependency_mapper`. No `ROLE_EFFORT_CLASS` entry (the slot's class is heavy).
3. **What each file does now.** Single-call agents take `build_fallback_chain(<own role>)`. The pools
   (`code_writers`, `reviewer`, `fixer_pool`, `security_scanner`) take their role's chain through
   `build_fallback_chain_preferring`. `dependency_mapper` sets `json_mode` on every step (before, only its static
   fallback had it). `code_writers`' spec fallback uses the `implementer` chain.
4. **Judgment calls, in order of how much they could matter.**
   - **Model and cost change, watch it.** Every agent in this batch now starts on Haiku 5.5 (paid), where it started on
     OpenRouter, Cloudflare, Groq or Gemini models. That is the `code` slot's order. PV-19 eval candidates.
   - **Rotation keys do not reorder the chain.** New `move_first=False`: a key picked by a pool's own rotation is set
     on its step and the slot's order stays, so parallel code workers all start on Haiku. A caller's `key_override`
     does move its model first. PV-11b's `work` pools still spread workers over providers; that is unchanged here.
   - **`security_scanner` no longer raises on an unknown `key_override`.** It warns and uses the role chain, like
     every other agent (PD-11: no key is required). Its labels (`scanner_<key>`) now carry catalog key names.
   - **`fixer_pool` default size** is `FIXER_WORKERS = 3`, the old number of keys.
5. **Test expectations changed (all listed here).** `test_agent_code_writer_lean.py`, `test_agent_reviewer_fixer_lean.py`,
   `test_agent_dependency_mapper.py`, `test_agent_deploy_config_writer.py`: the tests of the static chains are deleted;
   dependency_mapper's dynamic-chain case now expects `json_mode`. `test_key_override.py`: overrides use catalog key
   names, the Cloudflare fixture is gone, the fixer default compares with the role chain, and "unknown override raises"
   became "is ignored". `test_pv09_private_worker_selectors.py`: the scanner returns names like the others; its two
   helper tests are deleted. `test_eo_worker_pool.py`: three tests of a role tag with no slot now remove the
   `implementer` mapping first, assertions unchanged.
6. **New tests.** `test_pv11c_chains.py` (role map, `move_first=False`, the role and order each call site asks for) and
   ten cases in `test_no_legacy_keys.py`.
7. **Suite.** `tests/unit tests/integration tests/static`, Python 3.12, reduced environment as in PV-10 (`m2c` installed):
   **8,890 passed, 0 failed, 107 skipped, 9 xfailed** (PV-11b: 8,863). `ruff check .` clean.
   **Replace the row with your own full run.**
8. **Not done here.** The guide's staging run of a task that uses these files needs real keys. Python 3.11 (the other CI
   version) was not run.

## Notes PV-11d (2026-12-14): replace hardcoded chains, batch d (hardware)

Built and checked on top of the PV-11c commit. Files: `agents/part_price_finder.py`, `eo/hw_reference.py`,
`agents/component_spec_lookup.py` (lint only), `agents/hardware_speccer.py`, `eo/mech_mass.py`, `eo/mech_motion.py`,
`eo/mech_thermal.py`, `agents/mech_primitive_pool.py`, `agents/mech_section_pool.py`, `agents/mech_subsection_pool.py`;
also `eo/model_catalog.py` (`ROLE_TO_SLOT`) and, outside the guide, `m2c/tests/headless/headless_rig.py` (note 8).

1. **Measured first.** The lint found 29 retired names in code in the ten files: part_price_finder 3, hw_reference 1,
   hardware_speccer 2, mech_mass 1, mech_motion 1, mech_thermal 1, component_spec_lookup 20 (all `DIGIKEY`), the three pools
   0. All are at 0 now (the 20 `DIGIKEY` are allowed, see 3) and the ten files are in `CLEAN_FILES`. Every `agent_name=`
   format is unchanged.
2. **Roles added to `ROLE_TO_SLOT`** (8): `part_price_finder`, `mech_mass`, `mech_motion`, `mech_thermal`,
   `mech_primitive`, `mech_section`, `mech_subsection` on `fast`, and `hardware_speccer` on `work`.
3. **The DigiKey exception.** `component_spec_lookup.py` keeps its DigiKey and Mouser code (PD-9: parts catalogs, not LLM
   providers). `_legacy_key_lint.ALLOWED_IN_FILE` allows `DIGIKEY` in that one file; any other retired name in it, and
   `DIGIKEY` in every other file, is still a hit (a test pins both). It makes no LLM call, so it needs no role. PV-17's
   key-name scan needs the same exception.
4. **What each file does now.** `part_price_finder` takes the caller's `chain_override`, or `build_fallback_chain(
   "part_price_finder")` built at call time. `hardware_speccer` takes `build_fallback_chain("hardware_speccer")`, and each
   price worker takes `build_fallback_chain_preferring("part_price_finder", key)` (before: its own step in front of the
   whole chain, which repeated that model). The three estimators take their role's chain. The three mech pools used to
   build a one-step `openrouter/free` chain (the lint did not see it, the key name was a variable); each now takes its
   role's chain with the worker's key as a preference.
5. **Judgment calls, in order of how much they could matter.**
   - **`hardware_speccer` is on `work`, not the table's `fast`.** Its docstring says it is the sibling of the diagrammers
     (PV-11e puts those on `work`), and its parts list and wiring are the largest strict-JSON answers of the batch. The
     other seven roles are on `fast`. A one-line change in `ROLE_TO_SLOT` if you disagree.
   - **Model change, watch it.** Price extraction and the estimators start on `gpt-oss-20b` (the `fast` slot) where they
     started on `gpt-oss-120b`; the three pools start there instead of on `openrouter/free`. PV-19 eval candidates.
   - **`hw_reference` has no role.** The table lists "hw_reference: work", but the file makes no LLM call: it embeds
     (`embed_text`) and writes. There is no chain to build, so only the `log_usage` call went. Its `session_id` and `tier`
     arguments stay for symmetry with `write_node()` and are unused.
   - **The OpenRouter safety-verdict retry is deleted.** It re-asked the chain without the `openrouter/free` step. No
     chain has that step any more, so the retry would only have repeated the same call. Behavior now: such a reply is
     one call and an empty result (a test pins it). `find_price()` has two LLM call sites, down from four.
6. **Test expectations changed (all listed here).** `test_usage_ledger_call_sites.py`: `part_price_finder.py` is 2 call
   sites, not 4 (the category stays `SYSTEM`; the known gap in the doc is unchanged). No other existing test changed.
7. **New tests.** `test_pv11d_chains.py` (44: role map, the tail rule, the static chains gone, the chain each call site
   asks for, and that a retired key name is only a hint) and a DigiKey case in `test_no_legacy_keys.py`, plus the ten
   `CLEAN_FILES` cases. Run against the code before this commit, 28 of the 44 fail.
8. **Also fixed here: a flaky m2c test (CI run 49171245900, `m2c-test (3.14)`).**
   `test_headless_tools.py::test_an_exception_or_a_malformed_answer_from_the_policy_is_a_denial[<lambda>3]` got
   `unreachable` (exit 1) where it expects the denial (exit 3); the other six parameters, the other 6,558 tests and Python
   3.11 passed. It is not related to PV-11c (m2c does not import `backend/`). The fake server runs in a thread of the test
   process; the rig gave the client 3 s for the opening handshake and 5 s to connect, so a server thread that is starved
   for longer on a loaded runner makes the client drop the handshake (the server logs "opening handshake failed ... no
   close frame received or sent") and the run ends as `unreachable`. Stalling the server thread on purpose reproduced that
   exact result and log. It did NOT reproduce from CPU load alone (1 CPU, 25 runs), so that the CI runner stalled is the
   explanation that fits the evidence, not something observed. Fix: the rig's safety-net waits are now 20 s (handshake and
   request) and 30 s (connect and reconnect), as named constants with the reason beside them. A healthy run never waits
   for them, tests that want a timeout pass a short one of their own, and the same stall now returns exit 3. Only the
   rig changed; no m2c source did. The `promptfoo` job in the same run also failed and was not looked at.
9. **Suite.** `tests/unit tests/integration tests/static`, Python 3.12, reduced environment as in PV-10 (`m2c` installed):
   **8,945 passed, 0 failed, 107 skipped, 9 xfailed** (PV-11c: 8,890; the difference is the 55 new tests). `ruff check .`
   in `backend` is clean (ruff 0.17.7; CI pins 0.17.1). `m2c`, whole suite in two runs, Python 3.14.11: **6,426 passed, 0 failed,
   134 skipped** (reasons seen in the second run: `bwrap`, `rg` and `jsonschema` not installed here, and two tests that
   skip when run as root; the first run's 3 skips were not itemised). **Replace the row with your own full run.**
10. **Not done here.** The guide's staging run of a task that uses these files needs real keys. Python 3.11 (the other CI
    version) was not run for either project.

## Notes PV-11e (2026-12-19): replace hardcoded chains, batch e (memory, graph, skills, diagrams)

Built on the PV-11d commit (`c1fa4ad`). **Nothing was run while building it** (no tests, lint or compile); every check in
note 8 is yours to run. Files: `eo/knowledge_graph.py`, `eo/skill_library.py`, `agents/architecture_diagrammer.py`,
`agents/schema_diagrammer.py`; `agents/memory_search.py` and `agents/duplication_checker.py` were read and need no change
(note 3); also `eo/model_catalog.py` (`ROLE_TO_SLOT`).

1. **What each file does now.** `architecture_diagrammer` and `schema_diagrammer`: the static `FALLBACK_CHAIN` and the
   `or FALLBACK_CHAIN` clause are deleted; the call takes `build_fallback_chain("<role>")`, as it already did. `skill_library`:
   `CONDENSE_CHAIN` is deleted and the condensation call takes `build_fallback_chain("skill_library")`, imported inside the
   function (a module-level import would close the circle `dynamic_chain.py` documents: its registry import loads
   `agents/generic_worker.py`, which imports this module). `knowledge_graph`: the two `log_usage("huggingface",
   "HUGGINGFACE_API_KEY", ...)` calls are removed (guide step 4). Every `agent_name=` string is unchanged
   (`"Architecture Diagrammer"`, `"Schema Diagrammer"`, `"skill_library:condense"`).
2. **Roles added to `ROLE_TO_SLOT`** (3): `architecture_diagrammer`, `schema_diagrammer`, `skill_library` -> `work`. The
   diagrammers once crashed on a one-entry chain; they now have the slot's models and then the whole tail (PD-11).
3. **`memory_search` and `duplication_checker`: confirmed, no change.** They read no registry and name no retired key in
   code (the names appear only in comments). Both call `embed_text_with_fallback()` and log the label it returns; PV-04
   made that function return the label `"local"` on the local backend *on purpose*, "same tuple shape", so these callers keep
   working. One thing to know: after the PV-18 flip each embedding will write a usage row for provider `huggingface`, key
   `"local"`. That row has no cost, and `log_usage` never raises. PV-11b removed the same call from `overlapping_checker` and
   `source_quality_flagger`; removing it here too needs their tests changed (they assert the call), so it is left for the
   PV-18 flip, your decision.
4. **Judgment calls, in order of how much they could matter.**
   - **`knowledge_graph` has no role.** The guide's table says `fast` for it, but the file makes no model call (it embeds and
     writes), so there is no chain to build. Same decision as `hw_reference` in PV-11d. Its `tier` argument stays and is
     unused, so no caller changes.
   - **The diagrammers change nothing at run time; the condensation call does, watch it.** The diagrammers were not in
     `ROLE_TO_SLOT`, so `build_fallback_chain()` already gave them the `work` chain (with a one-time warning) and the static
     pair behind `or` never ran. Mapping them to `work` only makes that explicit. The skill library's condensation call did
     run on its own list: `gpt-oss-120b`, `qwen/qwen3.6-27b`, then `openrouter/free`. It now takes the `work` chain:
     `gpt-oss-120b`, Haiku (paid), Gemini, then the tail. It is the background self-improvement loop (metered as `system`,
     see `test_usage_ledger_call_sites.py`), so a failing first model now falls to a paid model where it used to fall to
     free ones. If that matters, put `skill_library` on `fast` (one line in `ROLE_TO_SLOT`). PV-19 eval candidate.
   - **The `or FALLBACK_CHAIN` clause is gone, not replaced.** `build_fallback_chain()` never returns an empty list (PV-10:
     slot models, then the whole catalog, and an unknown role runs on `work`), so the clause could not run. Tests pin that
     whatever the builder returns is what `generate_text()` gets.
5. **Test expectations changed (all listed here).** `test_eo_knowledge_graph.py`: the `log_usage` patch in the `fake_index`
   fixture is removed (the name no longer exists on the module, and `setattr` on a missing name raises), and its docstring no
   longer lists `log_usage`. No other existing test changed; no test of the diagrammers or the skill library named a chain.
6. **New tests.** `test_pv11e_chains.py` (17: role map and tail rule, the static chains and the usage call gone, the chain and
   label each call site passes, an empty builder result is not replaced, and the skill library's call), plus four
   `CLEAN_FILES` cases in `test_no_legacy_keys.py`. Expected total: 8,945 + 21 = 8,966 on the PV-11d reduced environment.
7. **Not done here.** The guide's staging run of a task that uses these files (a PRD with both diagrams, a new task type
   that triggers the self-improvement loop) needs real keys. `skill_library`'s seed text still describes writing a chain of
   `(provider, model, key_env)` steps; it is guidance text for the agents, not code, and was left alone.
8. **Checks to run** (all yours): `python -m pytest tests/unit/test_pv11e_chains.py tests/unit/test_no_legacy_keys.py
   tests/unit/test_eo_knowledge_graph.py tests/unit/test_eo_skill_library.py tests/unit/test_agent_architecture_diagrammer.py
   tests/unit/test_agent_schema_diagrammer.py tests/unit/test_agent_memory_search.py tests/unit/test_agent_duplication_checker.py
   tests/static/test_usage_ledger_call_sites.py -q`; then `ruff check .`; then the full suite, equal to baseline.

## Notes PV-12 (2026-12-20): committees by model family, and the role-coverage test

Built on the PV-11e tree. **Nothing was run while building it** (no tests, lint or compile); every check in note 8 is yours
to run. Files: `eo/dynamic_chain.py`, `agents/reviewer.py`, `agents/extraction_table_builder.py`,
`agents/note_table_builder.py`, `agents/security_scanner.py`; tests listed in note 5 and 6.

1. **Who is a committee.** Only the reviewer: three voters (five when expanded) that judge the same code and whose
   `next_destination` votes are merged by majority. Sizes and the consensus rule (`_merge_next_destinations`, majority, then
   the first non-DONE vote by worker order) are untouched, and a test pins them. `reviewer_fixer_lean` is one model call, not
   a committee, and `fixer_pool` partitions work (each worker fixes a different module, no majority), so neither changes.
   `eo/panel.py` has its own vote (members B and C); the guide does not list it, so it stays on `work` as PV-11a left it (note 7).
2. **The rotation.** New in `eo/dynamic_chain.py`: `vote_slot(i)` (`vote-a`, `vote-b`, `vote-c`, repeating) and
   `build_voter_chain(role, voter_index, key_env=None, move_first=False)`, which is `slot_chain(vote_slot(i), role)` plus the
   same key-preference rule as `build_fallback_chain_preferring` (that rule moved into a private `_prefer_key`, behaviour
   identical). Reviewer worker `i + 1` (so `reviewer_1`, `reviewer_2`, ... as before) takes voter `i`: first choices are
   gpt-oss-120b, Haiku, Gemini, gpt-oss-120b, Haiku. Every chain still ends with every other catalog model, so a busy or
   failing first model is replaced, not skipped.
3. **A caller's `key_override` wins over the rotation.** With an override the Panel chose that account, so its model goes
   first for every voter (`move_first=True`, as before PV-12). A single-string override is still a single voter, as before.
   Only the default path rotates.
4. **The four private pickers are gone.** `reviewer`, `extraction_table_builder`, `note_table_builder` and `security_scanner`
   each had their own copy of the quota-ranked selection. Each `_select_workers` is now a thin wrapper over
   `eo/worker_pool.py`'s `_select_workers(ROLE_TAG, ...)` (the way `code_writers` does it), so the signatures and call sites
   are unchanged. Judgment call: the rotation by voter slot is applied only to the reviewer. The other three are
   partitioned workers (one paper, one note item, one module each), not voters; they keep `build_fallback_chain_preferring`,
   which already spreads sibling workers over the `work` / `code` slot. Behaviour change to know: these four no longer sort
   accounts by today's usage (PV-10 already removed quota ranking everywhere else); the order is the preferred pool of the
   role's slot first, and the keys are hints anyway (PD-11).
5. **Test expectations changed (all listed here).** `test_pv09_private_worker_selectors.py` now patches the pool on
   `eo.worker_pool`; the "least-used account first" case is replaced by "the private pickers are gone". The two table-builder
   test files patch `eo.worker_pool` instead of their own module, and their two quota-ranking cases are replaced by "unknown
   accounts keep the registry order" and "fewer accounts than workers cycles". `test_pv11c_chains.py`: the `verifier` call
   site leaves the "asks for its own role" list and the reviewer leaves "rotation does not reorder the slot" (both said the
   reviewer takes the plain `code` chain, which is what PV-12 changes on purpose); `test_pv12_committees.py` covers them.
   `test_key_override.py` reads the eligible pool from `eo.worker_pool` instead of `reviewer._eligible_pool()`.
6. **New tests.** `test_pv12_committees.py` (30: rotation, the chain of each voter, three then five voters and their first
   models, agent names, override, consensus rule, a first model down, one model left, the wrappers, an unknown role) and
   `test_role_coverage.py` (12). Expected total: 8,966 + 42 - 2 (the two PV-11c cases) = 9,006.
7. **The role-coverage test** reads the source with `ast` (the guide's grep sees only string literals; most call sites pass
   `ROLE_TAG`). It reads a literal or a module-level string constant passed to `build_fallback_chain`, `_excluding`,
   `_preferring` or `build_voter_chain`, and fails with the role and the file when one is missing from
   `ROLE_TO_SLOT`. A role known only at run time cannot be read: the Panel's three are listed in the test, the roles
   `generic_worker` hires are the "unknown role runs on `work`" case. At the time of writing a read-only scan finds 37 roles
   and none missing. The guide's scratch-copy check is done on a copy of the map (a test removes `verifier` and expects exactly
   it to be reported). Not done: the Panel's members on `vote-b` / `vote-c` (the one-line change PV-11a describes); it would
   give the plan vote three families too, but it changes the Panel's models and effort class, so it is your call.
8. **Checks to run** (all yours): `python -m pytest tests/unit/test_pv12_committees.py tests/unit/test_role_coverage.py
   tests/unit/test_pv09_private_worker_selectors.py tests/unit/test_pv11c_chains.py tests/unit/test_agent_extraction_table_builder.py
   tests/unit/test_agent_note_table_builder.py tests/unit/test_eo_worker_pool.py tests/unit/test_no_legacy_keys.py
   tests/integration/test_reviewer.py tests/integration/test_key_override.py tests/integration/test_security_scanner.py -q`;
   then `ruff check .`; then the full suite, equal to baseline.

## Notes PV-13 (2026-12-20): the code agent on the catalog, with leases and effort

Built on the PV-12 tree (`9df52e4`). **Nothing was run while building it** (no tests, lint or compile); every check in note 8
is yours to run. Source files (all under `backend/`): `codeagent/providers.py` (new), `codeagent/hello.py`,
`codeagent/loop.py`, `codeagent/wiring.py`, `codeagent/adapters/openai_compat.py`, `codeagent/adapters/anthropic_native.py`,
`eo/model_catalog.py`. Tests are listed in notes 5 and 6.

1. **The chain.** `codeagent/providers.py` `code_chain(environ=None)` is the `code` slot of the catalog (`slot_chain("code")`),
   keeping only the steps whose pool has a configured key. Each step is `{"provider", "model", "pool", "key_env"}`; `key_env` is
   the first configured key and only a hint. Order today: Anthropic (Haiku 5.5), Groq `gpt-oss-120b`, Gemini, then the tail
   (Groq `gpt-oss-20b`). With `MINIME_USE_DEV_KEYS=1` a pool's only key is its `DEV_*` key, so the agent starts on just
   `DEV_ANTHROPIC_API_KEY` or just `DEV_GROQ_API_KEY` (the guide's "done when"; two Groq pools share the one dev key, so that case
   has two steps). `hello.build_chain(environ)` is now one line over it, so every provider with a key is in the chain, not only
   the first one found. `hello._PROVIDERS` and `hello._MAX_KEY_SUFFIX` are gone.
2. **One adapter per provider kind.** `adapter_kind(provider)` gives `anthropic_native` or `openai_compat` (ValueError for the
   search provider or an unknown one). `loop.default_adapter_factory` picks the adapter by it, so the native Anthropic adapter is
   finally selected by something; a provider outside the catalog still goes to the OpenAI-compatible adapter, so the old error
   for an unsupported provider stays. `build_adapter(chain)` groups consecutive steps of one kind and returns a `ChainAdapter`
   for a mixed chain (used by `hello.get_adapter`, the `M2C_LOOP=hello` kill switch; the loop walks its own chain).
3. **Leases.** An endpoint with a `pool`, no injected client and no `base_url` is `leasable`. Before every request
   `stream_leased` (in `openai_compat.py`, shared by both adapters) calls `key_balancer.acquire(pool, (est_in, est_out),
   preferred=key_env, max_wait_s=...)` in a worker thread, builds the client for the key the balancer returned, and calls
   `release(...)` once in a `finally` with the actual tokens from `Usage`, an outcome from the error (429 `rate_limited` with the
   provider's Retry-After, 401/403 `auth`, 402 `billing`, 5xx `server_error`, no status `timeout`, anything else `ok`) and
   `cancelled` for a cancel or a stream closed early. A busy pool or a pool with no key (`PoolBusy`, `PoolHasNoKeys`) becomes a
   `ModelAdapterError(RATE_LIMIT_WINDOW, code="pool_busy", emitted_output=False)`, so `stream()` and the loop move on to the next
   step. Nothing sleeps on a 429: it falls through at once, and the only waiting is the balancer's own budget
   (`LLM_ACQUIRE_WAIT_S`, `LLM_ACQUIRE_WAIT_LAST_S` for the last endpoint). `stream()` now closes the inner generator
   explicitly, so a stream closed early gives its lease back at once and not at garbage collection.
4. **Effort.** `effort_options(provider, model, session_id)` is `{"effort": v}` for Anthropic, `{"reasoning_effort": v}` for
   Gemini and Groq `gpt-oss`, `{}` for any other model, from `effort_value(effort_level(mode_for(session_id), "heavy"), model_key)`.
   It differs by provider, so it cannot be part of the request built before the chain is walked: `AgentLoop._with_effort` merges it
   into the request of each choice (options the context assembler already set win).
5. **Test expectations changed (all listed here).** `test_codeagent_hello.py`: the "first provider with a key wins" and
   "numbered key" cases are replaced by "every provider with a key, in the catalog's order", "the tail", "lowest number is the
   hint", "blank key", "retired names are not read", and `M2C_HELLO_MODEL` now replaces only the first step (2 removed, 6 added).
   `test_codeagent_wiring.py`: the `handlers` fixture and the configuration tests clear every catalog key (`PROD_*`, `DEV_*`,
   `MINIME_USE_DEV_KEYS`) through a new `clear_provider_keys`; the build test sets `PROD_GROQ_120B_KEY_1`; the "reports every
   missing setting" test expects `providers.missing_keys_message()`. `tests/integration/test_hello_run_e2e.py::
   test_no_provider_key_is_provider_unavailable` clears the catalog's keys instead of reading `hello._PROVIDERS`.
   `test_no_legacy_keys.py` lists `providers.py`, `hello.py`, `wiring.py` and `loop.py` in `CLEAN_FILES`. Two placeholder tests that were written
   to fail when PV-13 landed are re-pinned, not deleted: `test_codeagent_anthropic_native.py::test_registered_lazily_and_only_providers_py_names_it`
   (`providers.py` is the only codeagent file naming the adapter) and `test_key_balancer.py::
   test_only_the_code_agents_leasing_helper_imports_the_balancer_yet` (`openai_compat.py` is the only importer; PV-14 replaces the list).
   Nothing was weakened.
6. **New tests.** `tests/unit/test_pv13_code_agent.py` (62 cases): the chain (slot order, one provider, dev keys, an injected
   mapping, the override), adapter kind and `build_adapter`, effort per provider and per run mode, `_with_effort`, one lease per
   request released once with each outcome (ok with actual tokens, 429 with Retry-After and no sleeping, 401/402/403, 5xx, early
   close, cancel, an adapter bug), a busy or empty pool moving on, the last-endpoint wait budget, and that an injected client, a
   `base_url` or a step with no pool never leases. Expected total: 9,006 + 62 + 4 (new hello cases, net) + 4 (`CLEAN_FILES`) = 9,076.
7. **Judgment calls and gaps.**
   - `session_id` is `None` in `acquire`: `ModelRequest` carries no run id, and PV-14 installs the interruptible waiter. Passing it
     needs an optional field on the request or on `stream()`; not done.
   - `mode_for(run_id)` returns `auto` because nothing in `codeagent/` binds a run id to a run mode; a code run gets the `auto`
     row (`heavy` is `medium`). No binding invented; it is documented in `providers.py`.
   - Every step is `quality_class="standard"`, so a provider switch raises no "model changed" notice.
   - `M2C_HELLO_MODEL` overrides only the first step's model. A model the catalog does not know gets no effort option; its pool
     still comes from the step.
   - Only a step that carries an explicit `pool` is leased, so the old chain shape and fake names (`KEY_A`, `m1`) stay unleased.
   - The cooldown helpers (`cooling_down`, `note_failure`) are untouched; on a leased call `note_failure` uses the leased key.
     PV-14 rewrites them on the balancer.
   - The token estimate is message and tool-schema characters over 4 for the input, `max_tokens` (else 4,096) for the output.
   - Groq `gpt-oss` in `llm_client` also sends `include_reasoning=False`; not added here. Gemini gets `reasoning_effort`
     through `extra_body` on the OpenAI layer: **unverified against the live API.**
   - No protocol change: there is no provider-name enum in `protocol/v1`, `m2c/` or `daemon/`; hello and welcome carry no provider.
8. **Checks to run** (all yours): `python -m pytest tests/unit/test_pv13_code_agent.py tests/unit/test_codeagent_hello.py
   tests/unit/test_codeagent_wiring.py tests/unit/test_codeagent_wiring_flow.py tests/unit/test_codeagent_adapter.py
   tests/unit/test_codeagent_anthropic_native.py tests/unit/test_codeagent_loop.py tests/unit/test_no_legacy_keys.py
   tests/unit/test_key_balancer.py tests/integration/test_hello_run_e2e.py -q`; then `ruff check .` (import order in `loop.py`,
   `hello.py` and `anthropic_native.py` was done by hand; `_busy_error(ep, busy)` has an unused `busy` argument); then the full
   suite. Watch for an import cycle (`loop` imports `providers`; `openai_compat` imports `utils.key_balancer`). The 22 known
   environment failures are listed in the PV-13 handoff and are not new.

## Notes PV-14 (2026-12-20): the retry engine on the key balancer

**Nothing in this patch was run by its author** (the rules of the task: the user runs every test and gate). Expect failures to fix;
the commands are at the end.

1. **Engine.** `utils/llm_client.py` leases a key from the step's pool for every call (`key_balancer.acquire`), releases it before
   any finish-reason handling, wait or retry, and books usage under the leased key's NAME. `_handle_transient_error` (new signature
   with `pool` and `state`, 4-tuple), `_run_chain_step` (`pool=`, `timeout=`), `_walk_chain_once` (5-tuple, no `step_buckets`),
   `generate_text` (one walk, no exhaustion wait) and the stream twin (lease held for the whole stream, released in a `finally`,
   retry decision after the release) follow guide 4.2: auth or billing -> another key of the pool (`_KEY_HOPS_PER_STEP`), else the
   next step; too large -> shrink in place; 429 -> zero quota next step, another free key at once, a Retry-After within
   `retry_after_max_s` waited out by the next `acquire`, a longer one the next step; 5xx / connection / timeout -> 1 s, 2 s, then the
   next step; malformed -> raised.
2. **Deleted from `llm_client.py`** (zero outside callers checked): `_call_cloudflare_step`, `_step_with_key_hint`, the cooldown
   constants (`_RATE_LIMIT_COOLDOWN_*`, `_ZERO_QUOTA_COOLDOWN_SECONDS`, `_MAX_RATE_LIMIT_RETRIES`), `_MAX_TOKENS_SAFETY_MARGIN`, the
   header-headroom block (`_parse_reset_seconds`, `_extract_headroom_from_headers`, `_HEADROOM_*`, `_LEDGER_WAIT_CAP_SECONDS`,
   `_MAX_LEDGER_WAIT_*`), `_ledger_gate`, `_chain_exhaustion_wait`, `_remaining_chain_headroom`, `_record_ledger_bookkeeping`.
3. **Kept on purpose.** `_set_ledger_cooldown` is a no-op and `_is_cooling_down` is a balancer-backed check (`is_blocked`), because
   `codeagent/adapters/openai_compat.py` still imports both. `_set_cooldown` now only marks a key unhealthy (auth or billing).
   `QUOTA_CONFIG` rows stay as data for PV-15. `CLASSIFY_INTENT_KEY_ENV` stays as the fallback constant.
4. **Deviations from the guide.**
   - `max_tokens` is fitted under the pool's budgets (`_fit_max_tokens_to_pool`) and no longer capped at a per-model tpm in
     `_max_tokens_for`.
   - Added `pool_budgets` and `mark_unhealthy` (and module wrappers) to `utils/key_balancer.py`.
   - `step_buckets` is dropped from the walkers.
   - Connection errors are added to `_TRANSIENT_SDK_ERRORS`.
   - The empty-reasoning 4x retry now also covers Groq and Gemini, and every one of the three is capped at the catalog's
     `max_output_tokens`.
   - `classify_tool_intent` takes the first key of the `groq-120b` pool, else `CLASSIFY_INTENT_KEY_ENV`.
   - `is_billing_error(exc, response=None)` is new in `utils/llm_errors.py` (402, or the markers "credit balance is too low",
     "insufficient credit", "purchase credits", "billing_error", "payment required"; false for 5xx; the generic "check your plan and
     billing details" is NOT a marker). An Anthropic depleted balance arrives as HTTP 400, which `classify_error` reads as malformed,
     so billing is checked first.
   - `openai_compat.py`: `PROVIDER_FACTORIES` is groq and gemini; `Endpoint.note_failure` calls `_set_cooldown` only for
     `PERMANENT_AUTH`. A leftover `provider == "mistral"` call-id rule is harmless and left alone.
5. **Tests.**
   - New: `tests/integration/test_retry_policy_regression.py` (about 20 cases; replaces the deleted
     `test_openrouter_regression.py`) and `tests/unit/pool_testkit.py` (fake clock, pool keys named `PROD_*_KEY_1`, backoff
     recorder, jitter off).
   - `test_key_balancer.py`: seven new tests; the importer test is renamed and updated, not deleted; the two wait tests patch
     `llm_client._SHUTDOWN_REQUESTED.wait`. `test_llm_errors.py`: `is_billing_error`.
   - Harnesses moved to pool keys and a fake-clock balancer, with the `rate_ledger` and `time.sleep` patches removed:
     `test_effort.py`, `test_llm_client_anthropic.py` (keys renamed `PROD_ANTHROPIC_KEY_1` / `_2`; the cooldown-bus assertions became
     balancer assertions; new cases for the 429 hop, short and long Retry-After, the 401 hop, the 400 depleted balance and the 5xx
     backoff), `tests/integration/test_usage_logging.py`, `test_usage_ledger_hook.py`, `test_eo_inspector.py` (Groq and Gemini pools
     only, so no real Anthropic client is built).
   - `test_codeagent_adapter.py`: `PROVIDER_FACTORIES` assert, the mistral smoke test became a gemini one, the cooldown tests use
     real pool key names through a `pool_balancer` fixture, and the 429 case now asserts the key is NOT cooled (only auth and billing
     take a key out of rotation there).
   - `test_dynamic_chain_catalog.py`: the `_step_with_key_hint` test became a `_pool_for_step` test.
     `test_agent_dependency_mapper.py`: a cloudflare step became a groq one. `test_effort.py`: the headroom test checks the catalog
     maximum instead of the removed tpm clamp.
   - Not changed, because they patch `generate_text` or already build their own balancer: `test_parallel_execution.py`,
     `test_agent_output_organizer.py`, `test_agent_architecture_diagrammer.py`, `test_pv13_code_agent.py`.
6. **Left for PV-15.** Comments naming deleted functions in `eo/sga.py`, `eo/concurrency_gate.py` (which still imports `rate_ledger`
   and `llm_client._max_tokens_for`), `utils/rate_ledger.py` and `utils/capability_tools.py`. `backend/scripts/test_all_keys.py` keeps
   its own Mistral and OpenRouter base URLs (a separate script).
7. **Checks to run** (all yours), from `backend/`: the gate grep for `rate_ledger.`, `time.sleep` and the deleted names in
   `utils/llm_client.py` (no match expected); `pytest tests/unit/test_key_balancer.py tests/unit/test_llm_errors.py
   tests/integration/test_retry_policy_regression.py -q`; then `pytest tests/unit/test_llm_client_anthropic.py
   tests/unit/test_effort.py tests/unit/test_codeagent_adapter.py tests/unit/test_dynamic_chain_catalog.py tests/integration -q`;
   then `pytest tests/unit tests/integration tests/static -rs`. Assertions worth a look if one fails: the exact backoff lists
   (`[1.0, 2.0, 1.0, 2.0]` in `test_effort.py`), the waited seconds on a Retry-After, and the 400 depleted-balance case.

## Notes PV-15 (2026-12-20): retire the pool machinery

Four steps, as the guide orders them, one commit each (13c first because it was already done and proven): 13c dead helpers,
13a the gate, 13b `quota_sentinel`, 13d `rate_ledger`.

1. **13c, dead helpers.** Deleted from `eo/dynamic_chain.py`: `_headroom_score`, `_cloudflare_token_env_for`, `_dynamic_max_chain_steps`,
   `_rank_by_live_headroom`, `_candidate_pool`, `_rank_accounts`, `_org_for`, `_ensure_cross_org_redundancy`, and the `MAX_CHAIN_STEPS` /
   `MAX_CHAIN_STEPS_CEILING` constants; from `agents/generic_worker.py`: `_cloudflare_token_env_for`, `_dynamic_max_chain_steps`,
   `MAX_CHAIN_STEPS_CEILING` and the unused `AGENT_CAPABILITIES` name (`MAX_CHAIN_STEPS = 3` stays: it is `_build_fallback_chain`'s default and
   `role_provider.py` reads it). `eo/dynamic_chain.py` no longer imports `eo.registry`. `evals/promptfoo/providers/role_provider.py` also fixes
   a PV-10 leftover: `_build_live_chain` fed the *steps* `_build_fallback_chain` now returns into `_chain_step_for`, which raises for a dict, so
   the live path always fell into the degraded fallback; it now returns the steps. The grep proof is in note 8.
2. **13a, `eo/concurrency_gate.py`.** Characterization tests first (`tests/unit/test_concurrency_gate_characterization.py`, 14 tests: result order
   equals task order and the futures are plain `Future`s; `run_gated` returns before the tasks finish; one failing task, `BaseException` included,
   does not cancel the others and its exception comes out of its own future; a future cancelled before it runs never runs its call; the caller's
   usage scope and run mode follow the call onto the pool thread; the pool cap holds; `GatedTask` keeps `call`, `step`, `label`; `session_id` is optional).
   They are green on the old file (committed first) and unchanged on the new one. Then the rewrite: `GatedTask` and `run_gated(tasks, session_id=None)`
   keep their fields, signature and return type; every task goes to a `ThreadPoolExecutor` bounded by `min(len(tasks), _MAX_POOL_WORKERS)` (32, the cap
   the old file already used); the reservation, admission loop and `rate_ledger` code are gone. `GatedTask.step` is still accepted (both callers pass it)
   and ignored. The tests that asserted reservations (`test_eo_concurrency_gate.py`, `test_concurrency_gate_neurons.py`) are deleted; the Phase 4
   acceptance test is reworked to prove completion instead of ledger budgets; the `_candidate_identity` test in `test_dynamic_chain_catalog.py` is gone
   with the function.
3. **13b, `eo/quota_sentinel.py`: slim, not deleted.** Kept as they were: `get_usage_history`, `get_usage_history_scoped`, `get_ledger_event_counts`
   (plus `_key_id_for`). `get_quota_snapshot()` keeps its name and every field (`used`, `quota`, `pct`, `unit`, `unit_mismatch`, `unmetered`,
   `cooldown_until`, `cooling_down`) for each `AGENT_CAPABILITIES` account and adds one `PERPLEXITY_API_KEY` entry (`unit` `requests`): `quota` and `pct`
   are `None`, `unmetered` is `True`, `used` is today's request count from `usage:{provider}:{key_id}:{date}`, `cooling_down` is
   `key_balancer.is_blocked(key)`. **`cooldown_until` is always `None`**: the balancer does not publish when a block ends. `get_usage_history` now also
   walks `("perplexity", "PERPLEXITY_API_KEY")`, so search shows in the Token Usage tab. Deleted: `check_and_alert`, `get_rate_window_snapshot`,
   `_tavily_usage_this_month`, the Tavily account special case, the Cloudflare neuron code, `_model_for`, and the imports of `rate_ledger` and
   `QUOTA_CONFIG`. **`GET /api/quota` lost its `rate_windows` section** (nothing in the frontend reads it; PV-16 reworks the route).
4. **13c, the Panel.** `eo/panel._is_cooling_down(key_env, quota_status=None)` reads `key_balancer.is_blocked` (the snapshot argument is accepted and
   ignored); `_sorted_by_quota` returns its input in the given order. `eo/worker_pool.py` had no `get_quota_snapshot` import left to remove.
5. **13d, `utils/rate_ledger.py` deleted (1,401 lines)** together with `tests/unit/test_rate_ledger_neurons.py` once the importer gate printed
   nothing. `QUOTA_CONFIG` is deleted from `utils/llm_client.py`; its one live read was the `daily_limit` field of the `usage_update` event, which stays in
   the payload as `None` (`TokenUsageTab.jsx` reads it and treats a missing figure as "no limit"). Stale comments that named the ledger were reworded.
6. **Fixed on the way** (red on `main` before this patch): `test_llm_client_anthropic.py::test_the_real_getter_is_registered_for_both_walkers` (the stream walker
   goes through `_client_for` since PV-14), `tests/static/test_wiring_logging.py` (`codeagent/wiring.py` imports `providers` since PV-13), and two PV-14
   unused imports (`FakeBus`, `os`). `tests/unit/test_key_balancer.py` now lists `eo/panel.py` and `eo/quota_sentinel.py` as read-only importers of the
   balancer. `tests/unit/test_registry_catalog_view.py` no longer expects `eo.dynamic_chain.AGENT_CAPABILITIES`.
7. **Left on purpose.** `agents/generic_worker.PROVIDER_DEFAULT_MODEL` has no reader now (only `quota_sentinel` read it) but the guide does not name it and
   comments in many agent tests mention it; PV-17's residue gate should decide. `frontend/.../TokenUsageTab.jsx` (a comment names the ledger),
   `backend/.env.example` (a comment) and `tests/manual/test_openrouter.py` belong to PV-16, PV-18 and PV-17. `scripts/pv00_baseline.py` still lists the
   deleted file but skips missing files.
8. **Proof of no callers and gates**, from the repository root: the importer gate
   `grep -rnE '(from|import) .*rate_ledger' backend --include=*.py | grep -v '^backend/tests/'` prints nothing;
   `grep -rn QUOTA_CONFIG backend --include=*.py` shows only comments and the test that asserts the absence;
   `grep -rnE "_rank_accounts|_candidate_pool|_ensure_cross_org_redundancy|_rank_by_live_headroom|_headroom_score|_org_for|_cloudflare_token_env_for|_dynamic_max_chain_steps|MAX_CHAIN_STEPS_CEILING|check_and_alert|get_rate_window_snapshot" backend --include=*.py`
   shows only explanatory comments and tests that assert absence.
9. **What the author ran** (a Linux sandbox, Python 3.12.3, `backend/requirements.txt`, no database, no provider keys), three slices that together cover
   `tests/unit`, `tests/integration` and `tests/static`: 3,096 passed / 100 skipped (`test_eo_*`, `test_key_balancer`, `test_effort`,
   `test_llm_client_anthropic`, `test_codeagent_adapter`, `tests/integration`); 1,525 passed (`test_agent_*`); 4,426 passed / 7 skipped / 9 xfailed
   (everything else). 0 failed. `ruff check .` is clean. A Windows checkout can differ; run the suite once yourself.
10. **Checks to run** (yours), from `backend/`: the greps in note 8; `ruff check .`;
    `pytest tests/unit/test_concurrency_gate_characterization.py tests/unit/test_eo_quota_sentinel.py tests/unit/test_pv15_quota_surfaces.py tests/integration/test_reliability_overhaul_gate.py tests/static -q`;
    then `pytest tests/unit tests/integration tests/static -rs`. **Rollback:** revert the last step's commit only (they are separate).


## Notes PV-16 (2026-12-21): API route, Token Usage tab, frontend

1. **New route `GET /api/system/key-balancer-stats`** (`api/routes/system.py`, same `Depends(require_auth)` as its neighbours). It returns
   `{"balancer": key_balancer.snapshot(), "effort_calls": run_settings.effort_counts(), "ledger_events": {"reroute": n, "wait": n}}`. `balancer` is
   per pool and key (`in_flight`, `concurrency_limit`, `requests_60s`, `tokens_60s`, `rate_limited_count`, `avg_wait_s`, `blocked`, `unhealthy`, ...)
   plus a `settings` dict of numbers; key NAMES only, never a value. `effort_calls` is `{"<mode>/<level>": calls}`; `ledger_events` takes only
   `reroute` and `wait` from `get_ledger_event_stats()` (not `provider_failure` or `reroute_rate`). `tests/unit/test_pv16_key_balancer_stats_route.py`
   (6 tests): 401 without a login, the shape, a configured key shows live numbers under its name, the effort keys, only the two ledger counters, and
   **a recognisable secret set as a pool key never appears in the response text** (the key's name does). `tests/unit/test_key_balancer.py`'s importer
   pin now lists `api/routes/system.py` (a read-only caller of `snapshot`). The `/api/quota` comment that said "PV-16 reworks this route" now points
   at the new route; `/api/quota` itself is unchanged.
2. **Token Usage tab.** The pure helpers moved out of the `.jsx` into the new, import-free `frontend/app/lib/quotaRows.js` so plain `node` can test them:
   `PROVIDER_COLOR` (every old colour unchanged, so usage history from before the switch still shows; **`anthropic` `#ec4899` and `perplexity`
   `#84cc16` added**, chosen as the two colours furthest in CIE Lab distance from every existing one and from each other), `colorFor`, `guessProvider`
   (by upper-case substring of the key variable's name), `usedCount`, `percentDisplay`, `isNearLimit`, `formatUsedQuota`, `quotaRows`. All are null-safe:
   no "NaN" can reach the page. `TokenUsageTab.jsx` imports them; the quota panel is titled "Requests today (per key, cross-session)", rows are sorted
   by pct, then today's count, then name, and a key the balancer has blocked (`cooling_down`) shows a "paused" tag. `OverallRollup` lost its footnote
   about providers "excluded for lack of a verified daily limit" (every provider is listed now) and has one line pointing at the per-key panel.
   Behaviour kept: the history chart, the per-session rollup and the `UsagePanel` mounts are untouched.
3. **Frontend test.** `app/lib/__tests__/usage.test.mjs` gained a section (40 assertions) that loads the REAL `lib/quotaRows.js` with `loadSource` and no
   `imports`: colours (old ones unchanged, new ones present, no two equal, fallback), provider guess for the four key families (`PROD_GROQ_120B_KEY_n`,
   `PROD_GEMINI_KEY_n`, `PROD_ANTHROPIC_KEY_n`, `PERPLEXITY_API_KEY`), a snapshot in the PV-15 shape (one row per configured key plus Perplexity, `quota`/`pct`
   `null`, `unmetered` true), row text, order, the paused flag, no "NaN" or "undefined", and `null`, `[]`, a string, a number or garbage entries giving no rows;
   plus static wiring checks that `TokenUsageTab.jsx` imports `lib/quotaRows`, has none of the three local helpers, still reads `/api/quota` and shows
   "paused". (`loadSource` paths are relative to `workbench/__tests__`, so the file is `"../../quotaRows.js"`.)
4. **Guide item 1, checked.** `AppShell.jsx`, `NotebooksTab.jsx` and `SessionContext.jsx` do not read `/api/quota` or `/api/usage/history` (their "quota"
   mentions are a `quota_alert` event comment and localStorage quota); only `TokenUsageTab.jsx` consumes `/api/quota`. `/api/usage/history` keeps its
   `{dates, providers, accounts}` shape and includes a Perplexity row (PV-15).
5. **Known, left on purpose.** `usage_update` still carries `daily_limit`, always `null` (the tab treats it as "no limit"). `check_and_alert` is gone, so
   the `quota_alert` event is never emitted and its handler in `AppShell.jsx` is dead but harmless. `cooldown_until` is always `null` (the balancer does
   not publish when a block ends). `agents/generic_worker.PROVIDER_DEFAULT_MODEL`, `tests/manual/test_openrouter.py`, `backend/.env.example` and
   `scripts/pv00_baseline.py` stay for PV-17 and PV-18, as PV-15 note 7 says.
6. **What the author ran** (Linux sandbox, Python 3.12, Node 22, no database, no provider keys): `ruff check .` clean; three slices covering
   `tests/unit`, `tests/integration` and `tests/static`: 3,096 passed / 100 skipped, 1,525 passed, 4,432 passed / 7 skipped / 9 xfailed (0 failed; 6 more
   than PV-15's 4,426, the new route tests); frontend `node app/lib/__tests__/usage.test.mjs` all assertions passed, `npm test` 52 passed, 0 failed;
   `npx next lint --file app/components/tabs/TokenUsageTab.jsx --file app/lib/quotaRows.js` no warnings or errors. **Not run:** `next build`, the whole-repo
   `next lint`, and anything in a browser.
7. **Checks to run** (yours): from `backend/`: `ruff check .`; `pytest tests/unit/test_pv16_key_balancer_stats_route.py tests/unit/test_key_balancer.py tests/unit/test_pv15_quota_surfaces.py -q`;
   from `frontend/`: `npm ci; npx next lint; npm test`. **Visual check in staging** (the author could not): one row per configured production key plus
   Perplexity, the right colours, no "NaN", the seven-day history chart includes Perplexity, and `GET /api/system/key-balancer-stats` shows live numbers after
   a few calls. **Rollback:** revert this commit (it touches only the route, the tab, the new helper and tests).

## Notes PV-17 (2026-12-21): the residue gate over the whole backend, and test cleanup

1. **The gate** (`tests/unit/_legacy_key_lint.py`, `tests/unit/test_no_legacy_keys.py`). `ALLOWED_IN_FILE` is the single allowlist. It scans every
   non-test `.py` under `backend/` (`production_files()`: it skips `tests`, `node_modules`, `venv`, `.venv`, `__pycache__`, `.git`), so `scripts/` and
   `evals/` are covered, and a retired name used as code (a string literal or an identifier; docstrings and comments do not count) outside the list fails.
   It fails the other way too: an entry whose file is missing, has no hit, or lists a name the file no longer uses is stale. Entries and why:
   `eo/model_catalog.py` (the whole file: its refusal patterns write the retired names down); `agents/component_spec_lookup.py` and
   `scripts/test_digikey_debug_fix.py` (`DIGIKEY`: parts-catalog lookups, not LLM providers); **until PV-20** `utils/web_search.py` (`TAVILY`,
   `EXA_API_KEY`), `utils/embedding.py`, `check_hf_embedding.py`, `scripts/embedding_parity.py` (`HUGGINGFACE_API_KEY`); **until PV-18**
   `evals/promptfoo/providers/output_organizer_provider.py` (`GROQ_API_KEY`) and `role_provider.py` (`GROQ_API_KEY`, `OPENROUTER_API_KEY`,
   `MISTRAL_API_KEY`, `GEMINI_API_KEY`). 8 new gate tests (a hit outside the list fails; a stale entry fails; the scan covers scripts and evals; the list
   names only existing files; an allowed name does not allow another retired name in the same file; a whole-file entry still needs a hit).
2. **Allowlist against the guide (checked 2026-12-21).** PV-17 step 1 lists `eo/model_catalog.py`, `component_spec_lookup.py` (`DIGIKEY`), `utils/web_search.py`,
   `utils/embedding.py` and `check_hf_embedding.py` "and nothing else", but the guide gives five more files with retired names to PV-18 or PV-20 (section
   "Files with retired names that belong to other patches", PV-18 steps 4 and 7): the two promptfoo eval providers (PV-18, they move to `slot_chain` with the
   CI secrets), `scripts/test_digikey_debug_fix.py` (PV-18 says leave it as it is), and `scripts/embedding_parity.py` (needs `HUGGINGFACE_API_KEY`, the PV-04
   parity gate). A gate that must pass in PV-17 cannot fail on them, so they are allowlisted with an "until PV-18/PV-20" comment: this is the author's
   reading, not a line of the guide. **Two things for later patches:** (a) PV-20 step 3 says to delete every allowlist entry except `model_catalog.py` and
   the `DIGIKEY` entry for `component_spec_lookup.py`, but `scripts/test_digikey_debug_fix.py` still names `DIGIKEY` and PV-18 leaves it: PV-20 must either
   delete that script with its entry, or keep the entry. (b) PV-18 deletes the two eval-provider entries when it moves those files; PV-20 deletes the
   `web_search`, `embedding`, `check_hf_embedding` and `embedding_parity` entries. The gate fails if an entry is left behind, by design.
3. **`scripts/test_all_keys.py` rewritten.** It finds keys through `model_catalog.POOLS` / `pool_keys` (the `PROD_*` names, or each pool's `DEV_*` key
   with `MINIME_USE_DEV_KEYS=1`), pings groq and gemini (OpenAI-shaped) and anthropic, and prints names only. Its test-looking functions are now `ping_*`
   so pytest cannot collect them. **Not run against live keys.** The guide gives this script to PV-18 step 7, which also wants a `PERPLEXITY_API_KEY` ping
   and the three `DEV_*` keys and a `FAIL <http status>` line; this script has no Perplexity ping yet and prints `FAIL` with a detail, not the status code. It was
   rewritten here only because the gate would otherwise fail on its old key patterns, so PV-18 extends it rather than starting again.
4. **Behaviour change: `classify_tool_intent()`.** With no key in the groq-120b pool it now returns
   `{"tool_calls": [], "ambiguous": False, "content": None, "error": "no groq-120b key configured"}` and never builds a client; before, it fell back to
   the retired `GROQ_API_KEY`. With a key it uses the pool's first one. Pinned by `test_pv17_classify_intent_key.py` (3 tests).
5. **Tests rewritten to catalog names** (opaque fixture strings; each file re-run): `test_agent_code_writer_lean`, `test_agent_documentation_agent`,
   `test_agent_prompt_writer_lean`, `test_agent_idea_planner`, `test_agent_reviewer_fixer_lean`, `test_agent_content_adapter_pool`, `test_router`,
   `tests/integration/test_usage_logging.py` and `test_dynamic_chain_redundancy_gate.py` (kept: it still proves `build_fallback_chain` ignores
   `quota_status` and never returns an all-Groq chain). `tests/integration/test_eo_inspector.py`: its live-fixture skip now asks for a groq-20b pool key
   (the Inspector's first model since PV-11a), not `EO_INSPECTOR_GROQ_KEY_1`; the `import os` that left unused is gone. Manual (`tests/manual/`, hand-run,
   not in CI): `smoke_tool_calling.py` now serves groq and gemini through the catalog pools (`--key-env` still pins one key, which is used as named, not
   leased) with its two unit tests in `test_codeagent_adapter.py` changed to match; `test_groq.py` uses the first groq-120b key;
   `test_capability_coverage.py` and `test_tool_calling.py` read the pool key and set the cassette-replay placeholder under the pool's name
   (the `DEV_*` name with dev keys), as `classify_tool_intent()` needs; `cassettes/README.md` follows. **No cassette is recorded in the repo, so the replay
   path of those two scripts was not run** (they skip).
6. **Kept as they are** (the retired name is what is tested): `test_model_catalog`, `test_eo_panel_legacy_hints`, `test_dynamic_chain_catalog`,
   `test_pv11a/b/d_chains`, `test_pv13_code_agent`, `test_codeagent_hello`, `test_agent_responder` (an old key name resolved to the key it now means),
   `test_registry_catalog_view` (no retired name is an account), `test_eo_quota_sentinel` (line 155, an absence check), `test_no_legacy_keys`,
   `_legacy_key_lint`, `test_eval_output_organizer_provider` (pins the allowlisted `PINNED_STEP`; revisit in PV-18). **Left for PV-20:**
   `test_agent_duplication_checker`, `test_agent_memory_search`, `test_embedding_local`, `test_web_search_perplexity`. After this patch the scan of
   `tests/` finds 177 hits, all in the files named here.
7. **Deletions** are in the table above: `CLASSIFY_INTENT_KEY_ENV`; `agents/generic_worker.PROVIDER_DEFAULT_MODEL` (PV-15 note 7 left it to this gate: no
   reader remains; `eo/dynamic_chain.PROVIDER_DEFAULT_MODEL`, read from the catalog, is a different table and stays); `tests/manual/test_groq2.py` and
   `test_openrouter.py`. Test docstrings in a few `test_agent_*` files still talk about `generic_worker.PROVIDER_DEFAULT_MODEL` and `quota_sentinel._model_for`
   as an import hazard; they are comments only and were left.
8. **What the author ran** (Linux sandbox, Python 3.12.3, `backend/requirements.txt`, no database, no provider keys): `ruff check .` clean. Four slices that
   together cover `tests/unit`, `tests/integration` and `tests/static` (the same three-way split as PV-15/16, with the `test_eo_*` and `test_codeagent_adapter`
   slice kept under 300 s): 753 passed / 100 skipped (integration, static, `test_key_balancer`, `test_effort`, `test_llm_client_anthropic`); 2,474 passed
   (`test_eo_*`, `test_codeagent_adapter`); 1,525 passed (`test_agent_*`); 4,314 passed / 7 skipped / 9 xfailed (everything else). **Total 9,066 passed,
   0 failed, 107 skipped, 9 xfailed.** A Windows checkout can differ; run the suite once yourself.
9. **Why the count moved** (PV-16 sandbox run: 9,053 passed, 107 skipped, 9 xfailed; PV-00: 7,551 passed, 107 skipped, 9 xfailed over the same three
   directories): +13 passed, nothing skipped or lost. +8 gate tests (note 1), +3 `classify_tool_intent` tests (note 4), +2 pin tests
   (`test_pv17_generic_worker_defaults.py`). No collected test was deleted: the two deleted scripts were never collected, and the redundancy-gate test was
   kept. The skip and xfail counts are unchanged.
10. **Left for PV-18 and PV-20, not touched here:** `backend/.env.example`, the `.github/workflows/ci.yml` secrets, the promptfoo configs and README (PV-18);
    `utils/web_search.py`, `utils/embedding.py`, `check_hf_embedding.py`, `scripts/embedding_parity.py` (PV-20). `scripts/pv00_baseline.py` (repo root) is the
    PV-00 measuring tool; it names the retired keys on purpose and skips missing files, so it is unchanged.
11. **Checks to run** (yours), from `backend/`: `ruff check .`; `pytest tests/unit/test_no_legacy_keys.py tests/unit/test_pv17_classify_intent_key.py
    tests/unit/test_pv17_generic_worker_defaults.py tests/unit/test_codeagent_adapter.py tests/integration -q`; then `pytest tests/unit tests/integration
    tests/static -rs`. Greps: `grep -rn CLASSIFY_INTENT_KEY_ENV backend --include=*.py` (only the pin test);
    `grep -rn PROVIDER_DEFAULT_MODEL backend --include=*.py` (no `agents/generic_worker.py` line). Optional, with live keys: `python scripts/test_all_keys.py`
    and `python tests/manual/smoke_tool_calling.py --list`. **Rollback:** revert this commit.

## Notes PV-18 (2026-12-21): env, CI, MCP, docs; defaults flipped

**The author ran nothing** (the maintainer asked for no tests or checks from the author). Everything below is read from source; every check is yours (list at the end).

1. **Defaults flipped.** `utils/web_search.py` `DEFAULT_SEARCH_BACKEND = BACKEND_PERPLEXITY` (`SEARCH_BACKEND=legacy` is the rollback); `utils/embedding.py` `_backend()` returns `"local"` unless the variable is `hf` (any other value, blank or unset: `local`). Both old paths stay until PV-20. Tests: the two "default is legacy" tests became "default is perplexity" tests; `test_everything_but_local_is_the_hf_path` became two (`..._is_the_local_path_since_pv18`, `test_hf_is_the_rollback_and_must_be_asked_for`). Net +3 collected tests (embedding).
2. **`.env.example`**: the LLM, search and part-lookup blocks are replaced by the Appendix C block; 85 names deleted (Deletions table); 21 rollback names kept under `# RETIRED, delete in PV-20`; `EMBEDDING_BACKEND=local`, `SEARCH_BACKEND=perplexity`; `MOUSER_API_KEY`, `GUARDRAILS_API_KEY` and every non-LLM line kept. The DigiKey code stays dormant (PD-9).
3. **MCP.** `config/mcp_servers.json`: `web_search` (Brave) `"enabled": false`, entry kept, note in `_comment`. `eo/mcp_registry.py` still loads disabled servers, so `test_the_shipped_mcp_servers_json_still_loads` should pass. `eo/capability_entries.py` sentence now says the web search server is disabled; no test pins the old sentence (grep).
4. **CI and evals.** `ci.yml` promptfoo job: `MINIME_USE_DEV_KEYS=1`, `DEV_GROQ_API_KEY` / `DEV_GEMINI_API_KEY` / `DEV_ANTHROPIC_API_KEY` from `CI_DEV_GROQ_API_KEY`, `CI_DEV_GEMINI_API_KEY`, `CI_DEV_ANTHROPIC_API_KEY` (both steps); both steps run with `--max-concurrency 1`. **You must create those secrets** (free-tier keys; the Anthropic one is optional). `CI_GROQ_API_KEY_1/2` stay in GitHub until PV-20. Generation is Groq, grading is **Gemini** (`google:gemini-3.1-flash-lite`, `apiKey: "{{ env.DEV_GEMINI_API_KEY }}"`) in both configs; the compare config now has groq, gemini, anthropic (its dead `cerebras`/`mistral` entries are gone). I read promptfoo 0.127.0's source: its Google provider reads `GOOGLE_API_KEY`/`GEMINI_API_KEY` or `apiKey`, and `apiKeyEnvar` is not honoured there, hence the `apiKey` template; **not run, so check the job.** `role_provider.py`: `_forced_step()` builds the one-step chain from `slot_chain("work")`; `_keyed_steps()` drops steps whose pool has no key (this is the "skip Haiku when `DEV_ANTHROPIC_API_KEY` is unset" rule: no case forces Haiku); a forced override with no key returns a clear error. `output_organizer_provider.py`: `PINNED_STEP` is the catalog's first Groq step. `test_eval_output_organizer_provider` now pins that. Both eval-provider allowlist entries are deleted. `package.json`'s `eval:ci` script is unchanged; the flag is on the CI command.
5. **gitleaks.** Comment updated; every existing allowlist entry kept; added rules `perplexity-api-key` (`\bpplx-[A-Za-z0-9]{20,}\b`) and `anthropic-api-key-minime` (`\bsk-ant-[A-Za-z0-9_-]{20,}\b`). **Test them on a fake string yourself** (commands in the handoff).
6. **m2c.** `secrets/env.py` is the environment sanitizer for model-run shell commands: added deny prefixes for the provider names (`PERPLEXITY_`, `GROQ_`, `GEMINI_`, `MISTRAL_`, `OPENROUTER_`, `CLOUDFLARE_`, `CF_`, `TAVILY_`, `EXA_`, `BRAVE_`, `DIGIKEY_`, `MOUSER_`, `PROD_`, `DEV_`, `MINIME_USE_DEV_KEYS`), old names kept. **Judgment call:** `DEV_` and `PROD_` are broad; a command's own `DEV_*` variable is now stripped unless granted by name. `secrets/redact.py`: new kind `perplexity_key` (`pplx-` and 20+ characters). Tests: a `perplexity_key` fake builder in `secret_fakes.py` (it joins the generic parametrized detector tests), `test_secrets_perplexity.py` (3), 22 in `test_secrets_env.py`.
7. **`scripts/test_all_keys.py`** rewritten: every `PROD_*` key of the four pools (even with `MINIME_USE_DEV_KEYS=1`), the DEV keys that are set, and `PERPLEXITY_API_KEY`; one tiny call each; prints `OK` or `FAIL <status>` (or the exception class), key names only; `--provider perplexity` added. `tests/unit/test_pv18_test_all_keys.py` (6 tests, no network). Not run against live keys.
8. **Not edited, on purpose.** `LandingPage.jsx`: the page is one long string (the Basic copy is at line 46, not 45); the Basic card names no model it runs, it only says Fable 5 is excluded, so there was nothing to correct; Moderate and Ultimate untouched (PD-6). `docker-compose*.yml`: no change. `README.md`, `docs/`, `DEFERRED.md`, `MOBILE_PLAN.md`: no retired name found. `scripts/test_digikey_debug_fix.py`, `check_hf_embedding.py`, `scripts/pv00_baseline.py`: left as the guide says.
9. **Not done.** The rulebook (`MiniMe_Financial_Strategy_Rulebook.md`, the book build) is not in this repository, as PV-06 note 5 already said. Edits for it: Basic models = gpt-oss-20b, gpt-oss-120b, Haiku 5.5, Gemini 3.1 Flash-Lite; section 8.2 Basic LLM line 1.69 to 1.19; search line $0.008 per search to $0.005 per Perplexity request (1 request per search, up to 6 per uncached part lookup); Tavily/Exa to Perplexity. Rebuild the HTML/JSON with the book's own build.
10. **Open decision.** After the embedding flip `memory_search` and `duplication_checker` log the label `local` (PV-11e note); whether it gets a free usage row is yours.
11. **Checks to run** (yours), from `backend/`: `ruff check .`; `pytest tests/unit/test_web_search_perplexity.py tests/unit/test_embedding_local.py tests/unit/test_no_legacy_keys.py tests/unit/test_eval_output_organizer_provider.py tests/unit/test_pv18_test_all_keys.py tests/unit/test_eo_mcp_registry_url_rules.py tests/unit/test_eo_capability_entries.py -q`; from `m2c/`: `pytest tests/secret_handling -q`; then the full suite against the baseline. Also: tests that call the real `embed_text` unpatched would now try to load torch; look for them in the full run. **Rollback:** revert this commit.
