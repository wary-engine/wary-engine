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
| Extraction | The configured extractor runs the simple V1 governing, principles, standing and open-question layers. |
| Recall | The local profile uses MiniLM ranking; a qualified selector can judge relevance through the hook. |
| Model assignment | Extraction and selection can use different models and providers. Cross-platform `wary setup --status` discovers available hardware and clients, and `wary.extract.model_benchmark` qualifies candidate routes. |
| Resource sharing | Configured admission controls coordinate background and interactive work on local inference services. |
| Spending | Ingestion and optional shared recall ledgers enforce their approved call and API-dollar allowances before dispatch. Local inference has no API charge. |

Model, endpoint, context-window and hardware settings determine performance. The following reference runs identify the configurations that produced their measurements.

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

## Reference: hosted OpenAI with a local graph

One Windows source-install walkthrough used `gpt-4.1` extraction, OpenAI embeddings and hosted hook selection against a loopback Neo4j database. Its real Codex conversation contained an assistant's hosting question followed by the user's decision and requirement.

| Operation | Observed result |
|---|---|
| Ingest the conversation | `18.53s`; `$0.01174` recorded API spend under a `$0.80` / 40-call allowance |
| Readback | MCP returned the question, decision and requirement with exact source words and native speaker attribution |
| One relevant hook prompt | Settled decision and source quotation returned in `2.77s` |
| One unrelated control prompt | `no-match`, zero injected records, `2.64s` |
| Re-prepare the unchanged source | Zero new extraction calls |

See the [hosted walkthrough](INSTALL-HUMAN.md#use-openai-with-a-personal-graph), [comparison on your own decision](INSTALL-HUMAN.md#compare-the-first-replies-on-your-own-decision), and [shared recall budgets](OPERATOR.md#share-an-api-budget-with-the-reader).

## Check the result in your own workflow

Use a completed conversation containing a decision or correction. After import, ask the same question in two fresh chats with the same model and tool access: first with `wary hook off`, then with `wary hook on` (or `wary hook arm 1` to isolate a single chat). Compare the replies with the original source and inspect the recall receipt. Add an unrelated question to check that the selector stays quiet.

For scheduled ingestion, verify a completed run, change the source, and check that the next run adds the new material while retaining the earlier messages. An unchanged replay should dispatch no new extraction calls. The [operator guide](OPERATOR.md#scheduled-session-ingestion) gives the commands and receipts to inspect.

[README](../README.md) · [Architecture](ARCHITECTURE.md) · [Versioning](VERSIONING.md)
