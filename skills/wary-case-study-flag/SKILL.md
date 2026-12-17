---
name: wary-case-study-flag
description: Capture consequential moments during live conversation as evidence-linked observations (`interaction-observation-v1`) for later review and `wary case-studies` intake, without interrupting the user's work.
---

# Wary Engine Case-Study & Interaction Observation Flag

Notice consequential exchanges while participating in a conversation. Preserve useful signals for downstream deterministic review, memory ingestion, or agent improvement without disrupting the user's task. The output is an attributed observation with explicit scope, a revisable interpretation, and verified quotes where available.

## Recognize the Moment

Capture an exchange when it reveals a consequential correction, choice, requirement, preference, open question, success, failure, or reaction. These are starting labels, not an exhaustive taxonomy. Multiple labels may apply; use a descriptive label when none fits, and keep unfinished thinking unfinished.

Read the conversational move before classifying it. A joke, quotation, hypothetical, one-run permission, and durable decision can look alike in isolation. Preserve who said what, what they responded to, the scope, and any later clarification. Agreement with a direction never approves unseen wording. A positive reaction applies to the exchange it concerns. Silence supplies no approval.

Do not emit a record for every turn or invent significance to fill a quota. Capture explicit feedback even when its target is unclear; leave the target unresolved (`null`) rather than assigning it arbitrarily to the preceding turn.

## Interpret Reactions in Context

Preserve the exact expression (including emoji sequences or terse replies) alongside the exchange it concerns. Distinguish:

- the expression observed (`expression`),
- what the user explicitly said it meant (`meaning_basis: "user_stated"`), and
- any agent reading (`meaning_basis: "inferred"` or `"unknown"`).

Record mixed reactions and uncertainty in words rather than numeric sentiment scores. Do not assume an uncalibrated emoji table; treat a quoted emoji discussed as an example separately from live feedback. Later explanations can refine earlier interpretations using `revises`.

## Nominate Case Studies

Flag `case_study.candidate: true` when an exchange illustrates something worth revisiting or turning into a regression case: a revealing failure, a correction that changes behavior, an apt catch, a clear decision process, or an unresolved anomaly. Preserve notable successes as well as failures. The agent's claim that it succeeded is evidence to examine alongside the user's response and observable outcome.

State concisely why the case matters (`reason`) and what followed (`outcome`, or `null` when unknown — never fabricate an ending). A nomination is review input only; it does not prove a lesson or authorize edits to durable memory or governing rules. The skill may miss a moment; absence of an observation is not evidence that nothing consequential happened. Retrospective extraction can supply additional observations.

## Structured Output Contract (`interaction-observation-v1`)

When a live capture tool is active, follow its contract and workspace privacy/admission rules. Select native record or span references where the tool supports them and let code resolve the exact words. After a successful submission, stop capture for that moment. If the tool is unavailable or the submission fails, emit one fenced JSON block tagged ```` ```interaction-observation-v1 ```` after your ordinary response (only when a moment warrants capture). Populate `evidence` only with source quotes resolved by code. When the quote cannot be resolved, use `[]` for `evidence` and record the unresolved native message ID or readable locator in `uncertainties`.

Example:

```json
{
  "contract": "interaction-observation-v1",
  "classifications": ["correction"],
  "observation": "Concise factual description of what happened in the exchange.",
  "evidence": [
    {
      "speaker": "User",
      "quote": "Exact verbatim substring from the native turn",
      "source_ref": "current conversation",
      "message_id": null,
      "locator": "Turn before this reply"
    }
  ],
  "reaction": null,
  "interpretation": "Scoped reading of why this moment matters.",
  "case_study": {
    "candidate": true,
    "reason": "Why this exchange is worth preserving as a case.",
    "outcome": null
  },
  "suggested_handling": "review | preserve case | consider memory update | investigate | revisit | no further action",
  "uncertainties": [],
  "revises": null
}
```

Required fields for deterministic intake (`wary/intake/case_studies.py`):

- `contract`: exact literal `"interaction-observation-v1"`.
- `classifications`: array of descriptive string labels.
- `observation`: string describing what occurred.
- `evidence`: array of objects each containing a non-empty exact `quote` string and `speaker`, `source_ref`, `message_id`, and `locator` fields (each `string | null`). Never fabricate message numbers or identifiers.
- `reaction`: `null`, or `{ "expression", "target", "meaning", "meaning_basis" }` with an `expression` string, `target` and `meaning` each `string | null`, and `meaning_basis` one of `"user_stated"`, `"inferred"`, or `"unknown"`.
- `interpretation`: string reading with scope.
- `case_study`: `{ "candidate": boolean, "reason": string | null, "outcome": string | null }`.
- `suggested_handling`: string proposal.
- `uncertainties`: array of strings describing unresolved open items (`[]` if none).
- `revises`: earlier observation reference (a `case_ref`, `message_id`, or filename) as a string, or `null`.

## Deterministic Intake & Two-Layer Attribution

Downstream tooling (`wary case-studies`, defined in `wary/intake/case_studies.py`) collects fenced observations from native transcripts (Codex, Claude Code, Antigravity, Chat Export JSON) or standalone files:

1. Exact `quote` substrings are deterministically checked against prior turns (`resolve_evidence`); unanchored or cross-source references stay visibly flagged rather than silently accepted.
2. Layer 1 (`authored_by="user"`) projects only the user's verified words (`quote`), while model labels, observations, and interpretations remain isolated in Layer 2 metadata (`authored_by="model"`, `feedback_state="proposed"`).
3. Casebook collection does not auto-promote training labels or write to Neo4j. Review the case and evidence before explicitly projecting verified user anchors with `--project --group ...`.

From the Wary Engine checkout, collect a frozen casebook from an authorized native transcript. Choose a new output path.

```sh
wary case-studies --source path/to/transcript.jsonl --output path/to/new-casebook.json
```
