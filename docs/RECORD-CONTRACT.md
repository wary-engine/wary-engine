# Wary Record Contract (`wary-record`)

[Architecture](ARCHITECTURE.md) · [Operator guide](OPERATOR.md) · [Installation](INSTALL.md)

This is the reference for **what a stored claim is allowed to mean**. Read the table as a human to understand the data; read it as an agent to determine what distinctions must survive extraction, summarization, and retrieval. These are **actual V1 contract identifiers**, not suggested new types.

A cited sentence is not automatically a decision. A model may propose a plan, the owner may reject it, and later dialogue may revisit only part of it. Source words, actor attribution, kind, stance, logical identity, and temporal relationships prevent those different events from collapsing into a single generic memory.


Defined authoritatively in `wary/graph/records.py`.

## Record Kinds (`KINDS`)

All 13 record kinds validated by `records.py`:

| Kind | Meaning |
| --- | --- |
| `PROPOSAL` | Suggestion, recommendation, or plan put forward by an actor, not yet adopted |
| `DECISION` | Explicit choice by the owner (including adopting, rejecting, or deferring another's proposal) |
| `REQUIREMENT` | Directive, required capability, limit, prohibition, or scoped priority |
| `PREFERENCE` | Stated taste or inclination about how something should be |
| `QUESTION` | Unresolved question asked about a subject or project |
| `OPTION` | Considered, compared, or set-aside alternative |
| `HYPOTHESIS` | Explicitly tentative explanation, concern, guess, or causal speculation |
| `CORRECTION` | Correction replacing or reversing an earlier statement, interpretation, or behavior |
| `STATUS` | Attributed report of completed, ongoing, or blocked work/acquisition state |
| `PRINCIPLE` | Broadly applied working standard or foundational rule |
| `RESONANCE` | Positive reaction or starred praise tied to an identified output or idea |
| `INTERPRETATION` | Attributed reading, framing, or explanation of source material |
| `COMMITMENT` | Explicit personal commitment or promise by an actor |

## Clean-Room Lens Kinds (`LENS_KINDS`)

Opt-in clean-room lenses (`wary/extract/lenses.py`, default OFF in `extract.lenses`) project additional typed kinds under `LENS_KINDS`:

- **Project lens (`PROJECT_KINDS`):** `PROJECT_PURPOSE`, `PROJECT_ROLE`, `PROJECT_STATE`, `PROJECT_RISK`, `PROJECT_GAIN`, `PROJECT_LINK`, `PROJECT_RESPONSIBILITY`
- **Deliverable lens (`DELIVERABLE_KINDS`):** `DELIVERABLE`
- **World lens (`WORLD_KINDS`):** `OWNS`, `USES`
- **State lens (`STATE_KINDS`):** `STATE_EVENT` (also included in default `get_node_claims` kinds alongside `DECISION`, `CORRECTION`, and `REQUIREMENT`)
- **Philosophy (`PHILOSOPHY_KINDS`):** `PHILOSOPHY`

The opt-in `resonance` lens (`RS` prefix) reuses the core `RESONANCE` kind and writes `wary-record` with `wary_lens='resonance'` under its isolated `resonance` identity family (with `wary-resonance` registered on the read-side `SERVED` / `SIDE_CONTRACTS` allowlist).

## Stances (`STANCES`)

**Interpretation:** `stated` records an assertion, `proposed` does not imply adoption, `adopted` is a positive acceptance, `rejected` and `deferred` retain decisions not to proceed, and `open` preserves incompleteness. Do not silently promote one stance to another because the same idea appears again.


`stated`, `proposed`, `adopted`, `rejected`, `deferred`, `open`.

## Actor Roles (`allowed_roles()` and `ROLES`)

**Interpretation:** Actor role describes *who made the statement*, not the strength of its evidence. A `conversation_assistant` proposal is not a `user` decision.


The owner role defaults to `user`. Validation accepts the configured owner role, any configured legacy owner roles, and `conversation_assistant`, `other_named`, and `unidentified`.

## Adoption Outcomes (`ACTS`)

`adopted`, `rejected`, `deferred`.

## Contracts

- Primary V1 contracts written by V1 Core:
  - `wary-record`: accepted records, including opt-in clean-room lens outputs such as `wary_lens='resonance'` (`wary/graph/records.py`, `wary/extract/lenses.py`)
  - `wary-concept-correspondence-1`: reviewed hierarchy/alias correspondence edges (`wary/graph/concept_correspondence.py`, `wary/graph/fold.py`)
  - `wary-observation`: session observations (`wary/graph/records.py`)
- `SERVED` read allowlist (`records.py`): `wary-record`, `wary-observation`, `wary-link`, and reserved `wary-resonance`, plus optional extension contract identifiers (`wary-email`, `wary-email-project`, `wary-project`, `wary-philosophy`, `wary-world`, `wary-project-context`) retained for optional extension modules.

## Evidence & Span Rule

The strongest guarantee here is narrow and testable: **verbatim spans are mechanically checked against the admitted source**. This does not establish that an extracted interpretation is true or currently binding. A reader should show both the source and the inference that was drawn from it, keeping unknowns and unresolved disagreements visible.


Records cite exact source evidence via `wary/extract/evidence_spans.py` selectors (`[12.1]`, `[12.1-3]`). Code validates the message number and span bounds and copies the verbatim source substring; unresolved selectors raise `SpanRefused` and unverified records are never silently rewritten or hidden.

## How a human or agent should use this contract

- **Human:** Check the actor and stance before relying on a record. When a correction is material, open the original and revised source episodes. An automated accepted artifact is not necessarily human-reviewed.
- **Agent:** Identify source-backed quotations separately from generated interpretations. If no authorized record supports a claimed adoption, say that it is not established. Do not infer a new record kind or silently change schema identifiers for convenience.
- **Developer:** Make schema changes in `wary/graph/records.py` first; this document describes the implementation, not an alternative validator. Keep schema identifiers aligned with the central prefix defined in `wary/extract/memory_model.py`.

To inspect the relationship between records, graph projection, and context delivery, use [Architecture](ARCHITECTURE.md). For the operational review path, use [Published evidence and correction](OPERATOR.md#published-evidence-and-correction).
