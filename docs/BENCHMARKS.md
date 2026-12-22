# Model qualification and measurements

Wary qualifies extraction and recall judging separately. Use the models available on your machine, beginning with local options when a suitable GPU is present, then an authorized signed-in harness (`codex-seat`, `claude-seat`, or `wary-capture`) or hosted provider.

## Choose and measure a model

For a source installation, preview a qualification plan with the exact provider and model ID from your configuration. Use `--provider codex-seat` for a signed-in Codex account or `--provider claude-seat` for a signed-in Claude Code account. Give each run its own output directory.

```sh
python -m wary.extract.model_benchmark --provider local --model MODEL_ID --role judge --out runs/local-judge
python -m wary.extract.model_benchmark --provider local --model MODEL_ID --role extract --out runs/local-extract
```

Add `--run` to dispatch the plan. The judge checks include short relevance cases and timed requests through the actual hook, including a quiet control. Extraction checks whether each emitted statement agrees with its source, speaker, scope and disposition. The installer presents unfamiliar wording with its source for an operator decision.

Read `summary.json` for the fixture hash, model, per-case result, elapsed time and reported token usage. Compare candidates for the same role on the same fixtures, then try the selected model on a conversation representative of your work.

For a cost projection, pass `--rate-card rates.json` with `unit` (`credits` for a signed-in account or `USD` for an API), `source`, and numeric `input`, `cached_input` and `output` rates per million tokens. A projection needs both usage and applicable rates. Measure the target model directly when comparing quality and latency.

## Configured behavior

| Stage | Configuration |
|---|---|
| Extraction | The configured extractor runs the V1 governing, principles, standing and open-question layers with verbatim span verification. |
| Recall | The local profile uses BM25 + local Nomic embeddings + MiniLM cross-encoder ranking; a qualified selector can judge relevance through the hook. |
| Model assignment | Extraction and selection can use different models and providers. Cross-platform `wary setup --status` discovers available hardware and clients, `wary.extract.model_benchmark` qualifies candidate routes, and cloud-only OpenAI configs default to `gpt-6.1-terra` (extraction) and `gpt-6-luna` (selector) while retaining legacy `gpt-4.1` rate support. |
| Resource sharing | Configured admission controls coordinate background and interactive work on local inference services. |
| Spending | Ingestion and optional shared recall ledgers enforce their approved call and API-dollar allowances before dispatch. Local inference has no API charge. |

Model, endpoint, context-window and hardware settings determine performance. The following reference runs identify the exact configurations, dataset digests and verification rules that produced their measurements.

## Reference: `LongMemEval-S` epistemic slice across a model spectrum (2026-12-21)

To evaluate a zero-LLM offline hybrid episode-retrieval baseline over raw SQLite turn-pair exchanges (reusing Wary's local BM25 + Nomic-768d -> RRF `POOL=30` -> local MiniLM ONNX -> unmodified `-5.0` abstention floor -> verbatim chronological window -> `1` LLM call, without Neo4j or write-time extraction lenses) head-to-head against agentic raw-log search (`SQLite + FTS5` with `sessions_list`, `sessions_search`, `sessions_read`, `sessions_query`), both architectures were run with zero test-split tuning on the exact epistemic union of `xiaowu0162/longmemeval-cleaned` (`longmemeval_s_cleaned.json`, MIT license, SHA-256 `d6f21ea9d60a`): **`102` questions** (`72` non-abstention `knowledge-update` + `30` `_abs` abstention, spanning `4,659` unique haystack sessions and `25,362` unique turn-pair exchanges).

Every arm used identical `temperature=0` prompts and was scored independently with the official LongMemEval rubrics by two separate model families (local `Gemma 4 26B A4B` and strict `gpt-6.3-astra`). Note that this offline hybrid retriever is a standalone benchmark baseline over raw SQLite transcripts; shipped V1 `search_episodes` uses BM25 over Neo4j episodes, while shipped hybrid retrieval (`canonical_search`) runs over extracted Neo4j claims and saved links.

### Deterministic retrieval (zero LLM calls, zero judge variance)

| Retrieval path | `knowledge-update` turn recall (`n=72`) | Latest updated session hit | Stale-only leak rate | `_abs` filtered before LLM (`n=30`) | Verbatim span verification | Median retrieval latency |
|---|---:|---:|---:|---:|---:|---:|
| **Offline hybrid baseline (`$0` marginal API, fixed across all models)** | **`94.68%`** | **`69/72` (`95.83%`)** | **`3/72` (`4.17%`)** | **`10/30` (`33.3%`)** | **`394/394` (`100%`)** | **`0.874s`** |
| Agentic raw log on `Gemma 4 26B A4B` (`2.23` tool calls/Q) | `81.48%` | `66/72` (`91.67%`) | `6/72` (`8.33%`) | `0/30` | N/A | N/A |
| Agentic raw log on `Gemini 3.5 Flash-Lite` (`3.75` tool calls/Q) | `93.06%` | `70/72` (`97.22%`) | `2/72` (`2.78%`) | `0/30` | N/A | N/A |
| Agentic raw log on `Muse Glimmer 1.5 30B` (`5.07` tool calls/Q) | `95.14%` | `71/72` (`98.61%`) | `1/72` (`1.39%`) | `0/30` | N/A | N/A |
| Agentic raw log on `GPT-6.1 Sol` (`2.83` tool calls/Q) | `98.15%` | `72/72` (`100.0%`) | `0/72` (`0.0%`) | `0/30` | N/A | N/A |
| Agentic raw log on `Gemini 4 Helium` (`7.93` tool calls/Q) | `100.0%` | `72/72` (`100.0%`) | `0/72` (`0.0%`) | `0/30` | N/A | N/A |

### End-to-end QA accuracy, tokens, calls and latency (`n = 102`, `0` errors)

| Model tier | Architecture | Strict `gpt-6.3-astra` judge (Overall / KU / ABS) | Local `Gemma 4 26B` judge (Overall / KU / ABS) | Judge agreement | Total prompt tokens (mean/Q) | Mean LLM / tool calls | p50 / p95 latency (`>60s` stalls) |
|---|---|---:|---:|---:|---:|---:|---:|
| **`Gemini 3.5 Flash-Lite`** *(budget cloud)* | Raw log (SQLite+FTS5) | `91.18%` (`91.67%` / `90.00%`) | `92.16%` (`93.06%` / `90.00%`) | `97.06%` | `1,219,176` (`11,953`) | `4.71` / `3.75` | `2.79s` / `5.42s` (`0.0%`) |
| **`Gemini 3.5 Flash-Lite`** *(budget cloud)* | **Offline hybrid** | **`93.14%`** (`90.28%` / **`100.0%`**) | **`93.14%`** (`90.28%` / **`100.0%`**) | **`100.0%`** | **`247,879` (`2,430`)** *(`4.92x` less)* | **`1.00` / `0`** *(`4.71x` less)* | **`1.50s` / `1.70s`** (`0.0%`) *(`3.18x` faster p95)* |
| **`Gemma 4 26B A4B`** *(4B active MoE, `$0` marginal API)* | Raw log (SQLite+FTS5) | `84.31%` (`79.17%` / `96.67%`) | `87.25%` (`83.33%` / `96.67%`) | `97.06%` | `547,414` (`5,367`) | `3.20` / `2.23` | `3.48s` / `12.85s` (`0.0%`) |
| **`Gemma 4 26B A4B`** *(4B active MoE, `$0` marginal API)* | **Offline hybrid** | **`87.25%`** (`83.33%` / `96.67%`) | **`91.18%`** (`88.89%` / `96.67%`) | `96.08%` | **`249,511` (`2,446`)** *(`2.19x` less)* | **`1.00` / `0`** *(`3.20x` less)* | **`3.37s` / `6.95s`** (`0.0%`) *(`1.85x` faster p95)* |
| **`Muse Glimmer 1.5 30B`** *(30B dense INT4 + DFlash-2, `low`, `$0` marginal API)* | Raw log (SQLite+FTS5) | `95.10%` (`95.83%` / `93.33%`) | `95.10%` (`95.83%` / `93.33%`) | `100.0%` | `1,486,888` (`14,577`) | `3.91` / `5.07` | `35.09s` / `82.65s` (**`12.7%` stalls**) |
| **`Muse Glimmer 1.5 30B`** *(30B dense INT4 + DFlash-2, `low`, `$0` marginal API)* | **Offline hybrid** | `92.16%` (`90.28%` / **`96.67%`**) | `94.12%` (`93.06%` / **`96.67%`**) | `98.04%` | **`245,565` (`2,408`)** *(`6.05x` less)* | **`1.00` / `0`** *(`3.91x` less)* | **`13.71s` / `28.84s`** (**`0.0%` stalls**) *(`2.87x` faster p95)* |
| **`GPT-6.1 Sol`** *(read-only SQLite MCP via `codex-seat`)* | Raw log (SQLite+FTS5) | `95.10%` (`97.22%` / `90.00%`) | `94.12%` (`95.83%` / `90.00%`) | `99.02%` | `~8,825` payload/Q *(90,978 incl. CLI harness)* | `3.76` / `2.83` | `11.58s` / `47.14s` (`3.9%` stalls) |
| **`GPT-6.1 Sol`** *(1-call via `codex-seat`)* | **Offline hybrid** | `91.18%` (`88.89%` / **`96.67%`**) | `91.18%` (`88.89%` / **`96.67%`**) | **`100.0%`** | **`~2,446` payload/Q** *(23,265 incl. harness; `3.61x` payload less)* | **`1.00` / `0`** *(`3.76x` less)* | **`5.34s` / `6.69s`** (`0.0%`) *(`7.04x` faster p95)* |
| **`Gemini 4 Helium`** *(mid-tier cloud)* | Raw log (SQLite+FTS5) | `98.04%` (`98.61%` / `96.67%`) | `98.04%` (`98.61%` / `96.67%`) | `100.0%` | `4,973,825` (`48,763`) | `5.11` / `7.93` | `12.43s` / `27.15s` (`0.0%`) |
| **`Gemini 4 Helium`** *(mid-tier cloud)* | **Offline hybrid** | `93.14%` (`91.67%` / `96.67%`) | `94.12%` (`93.06%` / `96.67%`) | `99.02%` | **`250,657` (`2,457`)** *(`19.84x` less)* | **`1.00` / `0`** *(`5.11x` less)* | **`3.19s` / `5.94s`** (`0.0%`) *(`4.57x` faster p95)* |
| **`gpt-6.3-astra`** *(frontier 1-call ref, `low`, `codex-seat`)* | **Offline hybrid** | **`94.12%`** (`93.06%` / **`96.67%`**) | **`94.12%`** (`93.06%` / **`96.67%`**) | **`100.0%`** | `~2,446` payload/Q *(21,719 incl. CLI harness)* | **`1.00` / `0`** | `8.89s` / `32.49s` (`1.0%`) |

Key findings from this spectrum:
- **Budget cloud and fast local models are dominated on raw logs:** On both `Gemma 4 26B A4B` and `Gemini 3.5 Flash-Lite`, offline hybrid indexing won outright on accuracy (`+1.96` to `+3.93` pts overall), prompt tokens (`2.19x` to `4.92x` less), LLM calls (`3.20x` to `4.71x` less), and p95 latency (`1.85x` to `3.18x` faster), hitting `30/30` abstention on `Flash-Lite`.
- **Stronger reasoning models pay a steep foraging tax past the Pareto knee:** On `Muse Glimmer 1.5 30B`, `GPT-6.1 Sol`, and `Gemini 4 Helium`, multi-step raw-log search lifted knowledge-update recall only by burning `3.61x` to `19.84x` more payload prompt tokens and slowing p95 latency `2.87x` to `7.04x` (`47.14s` p95 on `GPT-6.1 Sol`, `82.65s` p95 with `12.7%` `>60s` stalls on `Glimmer`), while zero models beat the offline index on abstention.
- **One `$0` offline index pins every tier around `2.4K` memory tokens in one call:** Paired with the same `0.874s` local retrieval pass, `Muse Glimmer 1.5 30B` reached `92.16%`–`94.12%` compared to `gpt-6.3-astra`'s `94.12%` (`67/69` whenever retrieval landed the updated session, `67/67` when every answer turn was retrieved, `100%` judge agreement, `1` LLM call).

## Reference: semantic-contract polarity across frontier generations (2026-12-14 & 2026-12-21)

Upgrading to a newer frontier model did not eliminate silent polarity inversions when extracting rejected or deferred proposals under an underspecified statement instruction. Paired live runs on identical multi-turn transcripts (`234` real turns, `reasoning.effort=medium`, production span-selector schema) compared a generic statement instruction (`baseline`) against Wary's explicit proposition-polarity contract (`candidate`):

| Model | Baseline (`generic statement rule`) | Candidate (`Wary polarity contract`) | Mechanical & verbatim errors | Controls & negative controls |
|---|---|---|---|---|
| **`gpt-6.2-astra`** *(2026-12-14, sealed holdout)* | `0/5` (`0%` faithful; `100%` inverted or double-wrapped) | **`5/5` (`100%` faithful; `0%` inverted)** | `0` across all calls (`53/53` lossless projection) | `6/6 PASS`, `0` forbidden hybrids |
| **`gpt-6.3-astra`** *(2026-12-21, model-upgrade replication)* | `0/3` (`0%` faithful; `100%` inverted or double-wrapped on emitted rejected/deferred proposals) | **`4/4` (`100%` faithful; `0%` inverted)** | `0` across all `10` calls (`102` records) | `6/6 PASS`, `0` forbidden hybrids |

Every baseline failure passed strict JSON schema validation and verbatim source-quote verification while silently reversing the recorded decision polarity (for example, marking *"Keep X bundled"* as `rejected` when the user rejected splitting X out). Explicit semantic contracts fixed the defect across both frontier generations.

## Reference: local turn-time recall

A chronological replay used 34 real developer turns on Windows 11 with an RTX 5090 Laptop GPU (24 GB VRAM), local Neo4j, a 26B-A4B QAT local selector, CPU MiniLM ranking and a 30-candidate selector limit. Each turn could retrieve only source material timestamped before that turn. A separate interactive selector timing used the 12-candidate configuration (`1.05s` p50), whereas the 30-candidate replay (`7.42s` p50) stressed wider retrieval depth.

| Measurement | Result |
|---|---|
| Separate local selector timing, 12-candidate configuration | `1.05s` p50 |
| End-to-end recall across the 34-turn, 30-candidate replay | `7.42s` p50 |
| Context delivery | 49 records across 20 turns; quiet on the other 14 turns |
| Verbatim source checks | 49 of 49 delivered quotation spans matched their source |
| Same-session echo | 0 of the 49 delivered records |

These timings describe that selector and replay configuration. The installed model's qualification results provide the relevant comparison for another machine.

## Reference: legacy cloud floor (`gpt-4.1`) with a local graph

New cloud-only OpenAI configurations default to `gpt-6.1-terra` (extraction) and `gpt-6-luna` (selector). Wary also retains full support for older non-reasoning models as a lower-bound architectural floor: one Windows source-install walkthrough used `gpt-4.1` extraction, OpenAI embeddings and hosted hook selection against a loopback Neo4j database on a real Codex conversation containing an assistant's hosting question followed by the user's decision and requirement.

| Operation | Observed result (`gpt-4.1` architectural floor) |
|---|---|
| Ingest the conversation | `18.53s`; `$0.01174` recorded API spend under a `$0.80` / 40-call allowance |
| Readback | MCP returned the question, decision and requirement with exact source words and native speaker attribution |
| One relevant hook prompt | Settled decision and source quotation returned in `2.77s` |
| One unrelated control prompt | `no-match`, zero injected records, `2.64s` |
| Re-prepare the unchanged source | Zero new extraction calls |

See the [hosted walkthrough](INSTALL-AGENT.md#use-openai-with-a-personal-graph), [comparison on your own decision](INSTALL-AGENT.md#compare-the-first-replies-on-your-own-decision), and [shared recall budgets](OPERATOR.md#share-an-api-budget-with-the-reader).

## Check the result in your own workflow

Use a completed conversation containing a decision or correction. After import, ask the same question in two fresh chats with the same model and tool access: first with `wary hook off`, then with `wary hook on` (or `wary hook arm 1` to isolate a single chat). Compare the replies with the original source and inspect the recall receipt. Add an unrelated question to check that the selector stays quiet.

For scheduled ingestion, verify a completed run, change the source, and check that the next run adds the new material while retaining the earlier messages. An unchanged replay should dispatch no new extraction calls. The [operator guide](OPERATOR.md#scheduled-session-ingestion) gives the commands and receipts to inspect.

[README](../README.md) · [Architecture](ARCHITECTURE.md) · [Versioning](VERSIONING.md)
