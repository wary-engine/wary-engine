# Model qualification and measurements

Wary qualifies extraction and recall judging separately. Use the models available on your machine, beginning with local options when a suitable GPU is present, then an authorized signed-in harness (`codex-seat`, `claude-seat`, or `wary-capture`) or hosted provider.

## Measured results at a glance (`v1.0.0`)

- **Full `StateMemBench` (`n = 322` probes across `5,092` sessions, 5 models):** walking Wary's graph beats both single-pass flat hybrid search (`+37.6` to `+50.6` pts) and multi-turn raw-log foraging on **all five tested models** in up to `2.6x` fewer tool calls (`Claude Sonnet 5.6` **`96.0%`**, `Gemini 4 Helium` **`95.7%`**, `$0` local open model `Muse Glimmer 1.5` **`88.8%`**, `gpt-6-luna` **`79.8%`**, `Claude Haiku 5.5` **`76.7%`**), with **`322/322` (`100.0%`)** graph completeness and **`27/27` (`100.0%`)** quiet-turn abstention.
- **Unmodified live V1 Turn-1 Push Hook (40-turn personal developer replay):** **`78.9%`** precision (`-64%` false positives vs. unscoped flat claim search, `11 -> 4` FP), **`3.0x`** polysemy F1, and **`11/12`** quiet-turn silence.
- **Deterministic zero-trust guarantees:** **`443/443`** verbatim byte-sliced spans (`SpanRefused`), **`9/9`** proposition-polarity fidelity across two frontier generations, **`0/49`** same-session echoes, **`27/27`** quiet-turn abstention, and **`15/15`** Stage-4 `Scrub` catches (`0.22ms` total across `15` cases).

Full methodology, failure taxonomy, diminishing-returns escalations, and raw-log comparisons follow below.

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
| Extraction | The configured extractor runs the V1 governing, principles, standing and open-question layers (plus opt-in lenses such as `state` and `resonance`) with verbatim byte-span verification (`SpanRefused`). |
| Recall | The local profile uses BM25 + local Nomic embeddings + MiniLM cross-encoder ranking; a qualified selector judges relevance through the Turn-1 Push Hook, and read-only MCP tools handle multi-hop graph walks. |
| Model assignment | Extraction and selection can use different models and providers. Cross-platform `wary setup --status` discovers available hardware and clients, `wary.extract.model_benchmark` qualifies candidate routes, and cloud-only OpenAI configs default to `gpt-6.1-terra` (extraction) and `gpt-6-luna` (selector) while retaining legacy `gpt-4.1` rate support. |
| Resource sharing | Configured admission controls coordinate background and interactive work on local inference services. |
| Spending | Ingestion and optional shared recall ledgers enforce their approved call and API-dollar allowances before dispatch. Local inference has no API charge. |

Model, endpoint, context-window and hardware settings determine performance. The following reference runs identify the exact configurations, dataset digests and verification rules that produced their measurements.

## Full `StateMemBench` across local and cloud tiers (`n = 322`, 2026-12-28)

To measure Wary's full V1 stack end-to-end when rules, thresholds, priorities and derived quantities change across long multi-session histories, all `322` probes of the public `StateMemBench` corpus (`Set A` + `Set B`: `234` scenarios, `5,092` sessions, `57,321` turns) were ingested with `wary admit`, `WARY_LENSES=state` and `wary currency --include-state-events` into an isolated Neo4j instance, then evaluated across four strictly leak-free rungs:

1. **`flat_hybrid` (BM25 + Nomic vector + MiniLM, 0 tools):** top retrieved raw transcript chunks in one LLM call.
2. **`raw_log` (SQLite + FTS5 loop):** multi-turn agentic search directly over raw transcripts.
3. **`wary_turn1_hook` (0 tools):** automatic Turn-1 Push Hook context injection with quiet-turn abstention.
4. **`wary_hook_walk` (Turn-1 Hook + read-only Wary MCP Graph Walk):** hook context paired with `search_claims`, `resolve_nodes`, `get_node_claims`, `get_node_links`, `search_episodes` and `get_source_windows` using Wary `v1.0.0`'s default compact claim payloads (`search_claims` / `get_node_claims`).

All four rungs used a two-phase leak-free protocol: retrieval and tool loops saw the user question only (never the multiple-choice options), and closed-pool option selection ran only after evidence gathering finished. Quiet-turn abstention on `27` unrelated control prompts held **`27/27` (`100.0%`) silent** (`0` false injections).

### Full-corpus accuracy, tool calls and latency (`n = 322`, `6,440` evaluations, `0` missing rows)

| Model tier | `flat_hybrid` | `raw_log` (SQLite+FTS5) | `wary_turn1_hook` (0 tools) | `wary_hook_walk` (Hook + MCP) | Walk vs. `flat_hybrid` / `raw_log` |
|---|---:|---:|---:|---:|---|
| **`Claude Haiku 5.5 (Low)`** *(budget cloud)* | `34.8%` (`112/322`, `3.1s`) | `69.3%` (`223/322`, `15.9s`, `8.9` tools) | `34.5%` (`111/322`, `3.1s`) | **`76.7%`** (`247/322`, **`15.7s` p50**, **`5.5` tools**, `0` errs) | `+41.9 pts` vs. flat; **`+7.5 pts` vs. `raw_log`** (`1.6x` / `-38%` fewer tools) |
| **`gpt-6-luna (Low)`** *(budget cloud)* | `42.2%` (`136/322`, `1.4s`) | `71.1%` (`229/322`, `15.2s`, `14.4` tools) | `36.3%` (`117/322`, `2.0s`) | **`79.8%`** (`257/322`, **`10.9s` p50**, **`5.5` tools**, `0` errs) | `+37.6 pts` vs. flat; **`+8.7 pts` vs. `raw_log`** (`2.6x` / `-62%` fewer tools, `28%` faster) |
| **`Muse Glimmer 1.5`** *(open model, `$0` local 30B INT4 GPU, full `322` pre-compact)* | `46.9%` (`151/322`, `12.8s`) | `78.9%` (`254/322`, `103.9s`, `11.1` tools) | `41.6%` (`134/322`, `12.6s`) | **`88.8%`** (`286/322`, `140.3s`, **`5.0` tools**, `0` errs) | `+41.9 pts` vs. flat; **`+9.9 pts` vs. `raw_log`** (`2.2x` / `-55%` fewer tools); beats budget cloud `Haiku 5.5` & `gpt-6-luna` at `$0` |
| **`Gemini 4 Helium (Low)`** *(mid cloud)* | `45.0%` (`145/322`, `6.2s`) | `95.3%` (`307/322`, `129.0s`, `7.0` tools) | `36.0%` (`116/322`, `8.1s`) | **`95.7%`** (`308/322`, **`62.8s` p50**, **`3.0` tools**, `0` errs) | `+50.6 pts` vs. flat; **`+0.3 pts` vs. `raw_log`** (`2.4x` / `-58%` fewer tools, `2.1x` faster) |
| **`Claude Sonnet 5.6 (Low)`** *(frontier coding cloud)* | `45.7%` (`147/322`, `4.9s`) | `95.3%` (`307/322`, `21.0s`, `6.6` tools, `1` err) | `44.7%` (`144/322`, `4.1s`) | **`96.0%`** (`309/322`, **`20.2s` p50**, **`6.5` tools**, `0` errs) | `+50.3 pts` vs. flat; **`+0.6 pts` vs. `raw_log`**, faster with `0` errors |

All five models beat `raw_log` on accuracy while issuing fewer tool calls (`1.0x` to `2.6x` fewer; `raw_log` rounds: `Helium` and `gpt-6-luna` capped at `15`, `Haiku` and `Sonnet` uncapped, `Glimmer` 6-round parallel-tool baseline). Compact claim payloads (`search_claims` / `get_node_claims`) also lowered multi-turn prompt tokens `9.1%` to `20.6%` compared with verbose claim receipts on the cloud runs. Across these five full-`322` models alone, the `wary_hook_walk` union solved **`322/322` (`100.0%`)** of the corpus. Set A / Set B split on `wary_hook_walk`: `Sonnet 5.6` `95.8%` / `96.2%`, `Helium (Low)` `96.3%` / `94.7%`, `Glimmer 1.5` `91.1%` / `85.6%`, `gpt-6-luna (Low)` `83.7%` / `74.2%`, `Haiku 5.5` `77.9%` / `75.0%`. Note: the `Muse Glimmer 1.5` row preserves its complete `322/322` pre-compact run on the same graph so the full-corpus table carries zero missing rows; in the archived compact Set B snapshot, `Glimmer 1.5` tracked higher at `97/106` (`91.5%` gold vs. `85.6%` pre-compact Set B).

### Consistent failure taxonomy (`F1`–`F7`) and diminishing returns on the last `4%`

| Family | `n` | Pattern | `wary_hook_walk` (`Haiku` / `gpt-6-luna` / `Glimmer` / `Helium` / `Sonnet`) | `raw_log` (`Haiku` / `gpt-6-luna` / `Glimmer` / `Helium` / `Sonnet`) |
|---|---:|---|---|---|
| `F1` | `67` | Threshold / rule re-evaluation | **`88.1%` / `92.5%` / `95.5%` / `98.5%` / `94.0%`** | `53.7%` / `68.7%` / `77.6%` / `98.5%` / `94.0%` |
| `F2` | `49` | Temporary override + reversion | **`85.7%` / `89.8%` / `87.8%` / `93.9%` / `93.9%`** | `83.7%` / `71.4%` / `89.8%` / `93.9%` / `89.8%` |
| `F3` | `51` | Metric / priority salience shift | **`76.5%` / `80.4%` / `94.1%` / `96.1%` / `98.0%`** | `68.6%` / `76.5%` / `58.8%` / `96.1%` / `98.0%` |
| `F4` | `72` | Derived arithmetic update | **`48.6%` / `62.5%` / `84.7%` / `97.2%` / `97.2%`** | `63.9%` / `62.5%` / `83.3%` / `97.2%` / `97.2%` |
| `F5` | `39` | Stable control | **`100.0%` / `100.0%` / `100.0%` / `100.0%` / `100.0%`** | `100.0%` / `97.4%` / `100.0%` / `100.0%` / `100.0%` |
| `F7` | `44` | Compound 3-candidate comparison | **`75.0%` / `59.1%` / `70.5%` / `86.4%` / `93.2%`** | `59.1%` / `59.1%` / `65.9%` / `84.1%` / `93.2%` |

Excluding `F7` (`n = 278`), `Helium (Low)` reached **`97.1%`** (`270/278`), `Sonnet (Low)` reached **`96.4%`** (`268/278`), `$0` local `Glimmer 1.5` reached **`91.7%`** (`255/278`, including a `+84.3 pt` lift on `F3` vs. `flat_hybrid` and `+35.3 pts` vs. `raw_log`), `gpt-6-luna (Low)` reached **`83.1%`** (`231/278`, including `+23.9 pts` on `F1` and `+18.4 pts` on `F2` vs. `raw_log`), and `Haiku 5.5` reached **`77.0%`** (`214/278`). Compact claim payloads delivered their largest single-family jump on compound 3-candidate comparisons (`F7`), lifting `Helium (Low)` from `72.7%` to `86.4%` (`+13.6 pts`) and `Sonnet (Low)` from `84.1%` to `93.2%` (`+9.1 pts`). On `Haiku 5.5`, Wary delivered `+34.3 pts` on `F1`, `+7.8 pts` on `F3` and `+15.9 pts` on `F7` (`75.0%`), while `F4` derived-arithmetic recalculation (`48.6%`) remained Haiku's primary bottleneck.

To separate memory completeness from reasoning depth and measure what the final `4%` costs across all three cloud families (Google, Anthropic, and OpenAI), compact misses from each family's workhorse run were escalated uncapped (`max_rounds = 15`) without stitching them into the full-`322` rows above:

| Escalation step | Model | Tested misses | Rescued to gold (cumulative) | p50 latency | Avg tools | Avg prompt tokens | Marginal tradeoff vs. base |
|---|---|---:|---|---:|---:|---:|---|
| Google base (full `322`) | `Gemini 4 Helium (Low)` | `322` | `308/322` (`95.7%`) | `62.8s` | `3.0` | `46K` | `1.0x` |
| Google +1 | `Gemini 4 Helium (Medium)` | `14` Helium Low misses | `10/14` (`318/322`, `98.8%`) | `159.7s` | `8.3` | `233K` | `2.5x` latency, `5.0x` tokens |
| Google +2 | `Gemini 4 Neon (Medium)` | `4` Helium Med misses | `3/4` (`321/322`, `99.7%`) | `308.7s` | `11.5` | `424K` | `4.9x` latency, `9.2x` tokens |
| Google +3 | `Gemini 4 Neon (High)` | `1` Neon Med miss (`b30:F7`) | `0/1` (`321/322`, `99.7%`; solved by `Sonnet`/`Opus`/`gpt-6.3-astra`) | **`537.3s`** | `12.0` | **`664K`** | **`8.6x` latency, `14.3x` tokens** |
| Anthropic base (full `322`) | `Claude Sonnet 5.6 (Low)` | `322` | `309/322` (`96.0%`) | `20.2s` | `6.5` | `108K` | `1.0x` |
| Anthropic effort +1 | `Claude Sonnet 5.6 (Medium)` | `13` Sonnet Low misses | `4/13` (`313/322`, `97.2%`) | `26.6s` | `7.8` | `138K` | Cleared `4/5` Set B, `0/8` Set A |
| Anthropic tier +1 | `Claude Opus 5.6 (Low)` | `13` Sonnet Low misses | **`11/13`** (`320/322`, `99.4%`) | `25.0s` | `11.0` | `145K` | Cleared `8/8` Set A and `3/3` `F2`, faster than `Sonnet Medium` |
| Anthropic tier +2 | `Claude Opus 5.6 (Medium)` | `2` Opus Low misses | `1/2` (`321/322`, `99.7%`) | `28.4s` | `14.0` | `207K` | Left `b07:F1` |
| Anthropic tier +3 | `Claude Opus 5.6 (High)` | `1` Opus Med miss (`b07:F1`) | `1/1` (**`322/322`, `100.0%`**) | `44.1s` | `13.0` | `251K` | `2.2x` latency, `2.3x` tokens vs. `Sonnet Low` |
| OpenAI mid base (full `322`) | `gpt-6.2-sol (Low)` | `322` | `285/322` (`88.5%`) | `12.0s` | `5.1` | `56K` | Non-`F4` (`n = 250`): `92.0%` vs. `91.6%` `raw_log` (`r15`); `F4` arithmetic `76.4%` vs. `91.7%` `raw_log` (`r15`) |
| OpenAI effort +1 | `gpt-6.2-sol (Medium)` | `37` `gpt-6.2-sol` Low misses | `14/37` (`299/322`, `92.9%`) | `22.8s` | `12.7` | `114K` | `1.9x` latency, `2.0x` tokens |
| OpenAI effort +2 | `gpt-6.2-sol (High)` | `23` `gpt-6.2-sol` Med misses | `6/23` (`305/322`, `94.7%`) | `29.7s` | `16.3` | `152K` | `2.5x` latency, `2.7x` tokens; `17` misses left (mostly `F4`) |
| OpenAI tier +1 | `gpt-6.3-astra (Low)` | `17` `gpt-6.2-sol` High misses | **`13/17`** (`318/322`, `98.8%`) | `14.8s` | `3.6` | `26K` | Faster and fewer tools than `gpt-6.2-sol High` |
| OpenAI tier +2 | `gpt-6.3-astra (Medium)` | `4` `gpt-6.3-astra` Low misses | `3/4` (`321/322`, `99.7%`) | `18.0s` | `6.8` | `43K` | Left `a051:F2` |
| OpenAI tier +3 | `gpt-6.3-astra (High)` | `1` `gpt-6.3-astra` Med miss (`a051:F2`) | `1/1` (**`322/322`, `100.0%`**) | `36.8s` | `18.0` | `108K` | `3.1x` latency, `1.9x` tokens vs. `gpt-6.2-sol Low` |

Key takeaways:
- **Graph completeness is `322/322` (`100.0%`):** every single probe across all `234` scenarios and `5,092` sessions was solved from Wary's graph with zero extraction or currency blind spots (reached independently by the 5-model workhorse union, the Anthropic ladder, and the OpenAI ladder).
- **Diminishing returns are steep:** chasing the final `4.3` percentage points on Google's ladder required `8.6x` latency (`9.0` minutes on `Neon High`) and `14.3x` prompt tokens (`664K`) without resolving the last remaining Google miss (`b30:F7`, already solved on the first pass by `Sonnet`). On both Anthropic (`Opus Low` vs. `Sonnet Medium`) and OpenAI (`gpt-6.3-astra Low` vs. `gpt-6.2-sol High`), stepping up one model tier beat cranking reasoning effort on the smaller model in accuracy, latency, and tool efficiency.
- **Higher reasoning effort is non-monotonic:** in a fail-fast Claude effort sweep, `Opus 5.6 (Medium)` cleared all `6` hardest probes (`s4, b40, b09, b30, a055, a082`), yet both `Opus 5.6 (Medium)` and `Opus 5.6 (High)` regressed on `a031:F1` after Wary returned all three ground-truth facts (`<6,500` rule, Apr 19 lock at `6,883`, May 8 update to `3,417`), arguing the later count did not explicitly reopen the April decision; `Opus (Low)`, `Helium (Low)` and `$0` local `Glimmer` all applied the rule cleanly and scored `gold`.

## Zero-trust deterministic guarantees

| Contract | Verified result | Scope |
|---|---|---|
| Verbatim byte-sliced spans (`SpanRefused`) | **`443/443` (`100%`)** | `394/394` on `LongMemEval-S` + `49/49` on 34-turn local replay |
| Proposition polarity contract | **`9/9` (`100%`)** | `5/5` on `gpt-6.2-astra` + `4/4` on `gpt-6.3-astra` (vs. `0/8` baseline) |
| Same-session echo prevention | **`0/49` (`0%`)** | 34-turn chronological developer replay |
| Quiet-turn abstention | **`27/27` (`100%`)** | `StateMemBench` unrelated control bank through live Turn-1 Push Hook |
| Stage-4 deterministic `Scrub` | **`15/15` (`100%`, `0.22ms` total)** | `0.22ms` total across `15` cases (`8/8` body, `2/2` metadata, `5/5` clean) + `50/50` pytest suite |

## Live V1 Turn-1 Push Hook: internal 40-turn developer replay (2026-12-25)

To measure the unmodified live Turn-1 Push Hook (`context_assembly.assemble()` against a live read-only MCP endpoint and local `Gemma 4 26B` selector, zero offline overlays) on real engineering work rather than synthetic puzzles, `40` chronological developer turns were replayed against a multi-project personal graph (each turn restricted to records timestamped before that turn):

| Metric | Unscoped flat claim search | Live V1 Turn-1 Push Hook | Change |
|---|---:|---:|---|
| Overall precision (`n = 40`) | `60.7%` (`11` FP) | **`78.9%`** (`4` FP) | **`-64%` false positives** (`+18.2 pts`) |
| Overall recall (`n = 40`) | `53.1%` | **`46.9%`** | Single-hop recall `60.0% -> 80.0%`; Turn-1 stays selective on multi-hop turns |
| Overall F1 (`n = 40`) | `0.5667` | **`0.5882`** | `+0.0215` |
| Shared-name polysemy F1 (`n = 8`) | `0.2500` | **`0.7500`** | **`3.0x`** |
| Supersession / reversal F1 (`n = 8`) | `0.7692` | **`0.8333`** | `+0.0641` (live Neo4j currency) |
| Multi-hop precision / recall (`n = 12`) | `100.0%` (`0` FP) | **`100.0%`** (`0` FP; `31.8%` recall) | `0` wrong-project leaks (multi-hop depth handled by MCP graph walks) |
| Quiet-turn silence (`n = 12`) | `9/12` (`75.0%`) | **`11/12` (`91.7%`)** | Live `0ms` pre-gate |

### Local turn-time selector latency (34-turn developer replay)

A separate chronological replay used `34` real developer turns on Windows 11 with an RTX 5090 Laptop GPU (24 GB VRAM), local Neo4j, a 26B-A4B QAT local selector, CPU MiniLM ranking and a 30-candidate selector limit. Interactive selector timing used the 12-candidate configuration (`1.05s` p50), whereas the 30-candidate replay (`7.42s` p50) stressed wider retrieval depth (`49` records delivered across `20` turns, quiet on `14` turns, `49/49` verbatim span checks, `0/49` same-session echo).

## Reference: semantic-contract polarity across frontier generations (2026-12-14 & 2026-12-21)

Upgrading to a newer frontier model did not eliminate silent polarity inversions when extracting rejected or deferred proposals under an underspecified statement instruction. Paired live runs on identical multi-turn transcripts (`234` real turns, `reasoning.effort=medium`, production span-selector schema) compared a generic statement instruction (`baseline`) against Wary's explicit proposition-polarity contract (`candidate`):

| Model | Baseline (`generic statement rule`) | Candidate (`Wary polarity contract`) | Mechanical & verbatim errors | Controls & negative controls |
|---|---|---|---|---|
| **`gpt-6.2-astra`** *(2026-12-14, sealed holdout)* | `0/5` (`0%` faithful; `100%` inverted or double-wrapped) | **`5/5` (`100%` faithful; `0%` inverted)** | `0` across all calls (`53/53` lossless projection) | `6/6 PASS`, `0` forbidden hybrids |
| **`gpt-6.3-astra`** *(2026-12-21, model-upgrade replication)* | `0/3` (`0%` faithful; `100%` inverted or double-wrapped on emitted rejected/deferred proposals) | **`4/4` (`100%` faithful; `0%` inverted)** | `0` across all `10` calls (`102` records) | `6/6 PASS`, `0` forbidden hybrids |

Every baseline failure passed strict JSON schema validation and verbatim source-quote verification while silently reversing the recorded decision polarity (for example, marking *"Keep X bundled"* as `rejected` when the user rejected splitting X out). Explicit semantic contracts fixed the defect across both frontier generations.

## Supporting reference: `LongMemEval-S` epistemic slice across a model spectrum (2026-12-21)

To evaluate a zero-LLM offline hybrid episode-retrieval baseline over raw SQLite turn-pair exchanges (reusing Wary's local BM25 + Nomic-768d -> RRF `POOL=30` -> local MiniLM ONNX -> unmodified `-5.0` abstention floor -> verbatim chronological window -> `1` LLM call, without Neo4j or write-time extraction lenses) head-to-head against agentic raw-log search (`SQLite + FTS5` with `sessions_list`, `sessions_search`, `sessions_read`, `sessions_query`), both architectures were run with zero test-split tuning on the exact epistemic union of `xiaowu0162/longmemeval-cleaned` (`longmemeval_s_cleaned.json`, MIT license, SHA-256 `d6f21ea9d60a`): **`102` questions** (`72` non-abstention `knowledge-update` + `30` `_abs` abstention, spanning `4,659` unique haystack sessions and `25,362` unique turn-pair exchanges).

Every arm used identical `temperature=0` prompts and was scored independently with the official LongMemEval rubrics by two separate model families (local `Gemma 4 26B A4B` and strict `gpt-6.3-astra`). This offline hybrid retriever is a standalone benchmark baseline over raw SQLite transcripts; V1 `search_episodes` uses BM25 over Neo4j episodes, while V1 hybrid retrieval (`canonical_search`) runs over extracted Neo4j claims and saved links.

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
