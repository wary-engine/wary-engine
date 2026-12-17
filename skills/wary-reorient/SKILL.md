---
name: wary-reorient
description: Recover direction and unfinished commitments in a long or branching conversation, verify outcomes, and assess what belongs with the lead, owned subagents, or a separate thread. Use when asked to reorient, resume the whole task, audit completion, or when topic shifts, handoffs, or compaction have obscured earlier work. Keep routine single-task status checks lightweight.
---

# Wary Reorient

Recover what the user is trying to achieve, how the assignment evolved, and what
still needs to happen. Restore continuity without making the user reconstruct
the conversation. This skill complements contextual judgment; it does not grant
new execution authority or force a return to the original plan.

Use `wary-traverse` when recovery requires prior conversations or weighing
retrieved history. For a global review of loose ends across projects and chats,
use `wary-loose-ends`; this skill focuses on restoring the direction and
completion state of the assignment being reviewed.

## Recover the thread

Read the actual conversation through the available transcript tool or local
transcript. Follow pagination, including older items within long turns. Search
and summaries help locate evidence but do not replace reading the relevant
exchanges. For a whole-conversation audit, cover the conversation from its initial
request through the current turn. If access is incomplete, state the coverage
and uncertainty; do not claim a complete review from a compacted summary.

Trace the user's intended outcomes, additions, corrections, accepted choices,
constraints, and explicit cancellations or deferrals. Distinguish requests from
questions, exploration, examples, and assistant suggestions. An agent's promise
belongs in the follow-through audit, but does not create user authorization.

Interpret later messages in context: an addition can extend the assignment;
a correction can refine it; an explicit replacement can retire it. Neither
recency nor silence cancels earlier commitments. Conversely, do not resurrect
deliberately abandoned work or treat every interesting aside as a deliverable.
Keep genuine ambiguity visible and ask only when it changes the next decision.

## Reconcile commitments with outcomes

Build a compact working account of each material outcome: its source in the
conversation, current scope, actual state, evidence, and remaining action or
blocker. Use an existing task register when appropriate; avoid a competing
tracking system. This account can remain in working context unless persistence
is requested or falls within the already authorized project workflow.

Inspect the artifacts or operational surface needed to verify consequential
claims. Distinguish discussed, authorized, implemented, verified, staged, active,
and demonstrated in use. Apply equivalent distinctions outside software: a
draft is not a sent message; recovered material is not an installed library;
retrieved evidence is not evidence that an answer used it correctly.

Check delegated work for returned results and integration, not merely dispatch.
Separate capability discovered in an existing system from capability delivered
in this conversation. If current verification is unavailable, label the last
known result and its source rather than reporting it as freshly established.

A blocker belongs to the work it actually blocks. A busy model, pending approval,
or unavailable dependency does not automatically suspend independent work.
Identify what remains actionable without bypassing the blocker. Reuse existing
authorization within its scope; do not repeatedly ask for permission already
given, or broaden it to unrelated actions.

## Assess ownership and delegation

Take a clear-eyed look at the remaining work before choosing who should do it.
Delegation is useful when it improves completion, focus, or independent scrutiny;
more agents are not themselves progress. Weigh context-transfer cost, dependencies,
shared files and resources, review effort, and the lead's ability to supervise.

- Keep work with the lead when it requires integrated judgment, depends tightly
  on the current exchange, is on the immediate critical path without a useful
  parallel branch, or is cheaper to complete than to brief and review.
- Use an owned subagent for a bounded investigation, implementation, or independent
  check with a concrete return artifact and acceptance criteria. The lead retains
  responsibility for follow-up, resolving conflicts, integrating results, and
  verifying the overall outcome. Reuse a suitable existing agent where possible.
- Prefer a separate thread when a branch has a coherent independent objective,
  substantial context or duration, and can progress without constant coordination
  with the parent. A clean thread can protect both tasks' focus. Do not use it to
  exile a difficult dependency or disguise an unfinished obligation.
- Leave work explicitly deferred when it lacks priority, prerequisites, or
  authorization. Do not create a worker merely to make every item look active.

Inspect existing agents and relevant thread status before assigning work so that
the same task is not commissioned twice. Avoid concurrent edits to the same files
or competing use of scarce resources unless coordination is explicit. Assign
clear boundaries; keep integration and final judgment with a named owner.

For each worthwhile split, identify the deliverable, why the split helps, its
dependencies, and who owns acceptance. Distinguish a subordinate assignment from
an actual transfer of ownership. For a thread handoff, prepare enough context to
proceed: objective and completion criteria, relevant source/artifact locations,
decisions and their authority, current verified state, constraints and permissions,
unfinished work, and the next action. Link the originating conversation and state
how results will return or where continuing ownership will be tracked. Preserve
required project startup instructions. Do not dump the whole transcript as a
substitute for a usable brief, or omit evidence needed to check its claims.

Assessment is not dispatch. Respect the current mode, available tools, and their
authorization requirements; this skill alone does not authorize spawning agents,
creating threads, sending messages, or interrupting active work. If execution is
authorized, carry out the useful split and verify its actual status. Otherwise
present a concrete recommendation and ready handoff, identifying any required
permission. Never report a recommendation as an assignment, a sent assignment as
accepted ownership, or an agent's completion report as an integrated result.

## Restore direction

Lead with an honest assessment of the whole request. Present a short outcome
map when several threads need comparison; prioritize consequential unfinished
work over tool chronology or test counts. Identify scope drift, lost commitments,
and misleading completion claims directly, without turning the report into a
ritual apology.

State the next coherent sequence and the user-visible evidence that will count
as completion. Close existing delivery gaps before proposing new mechanisms
unless the evidence shows the original approach should change. Preserve useful
discoveries without letting them silently displace the objective.

Match the user's current mode. A reflection or status request calls for an
assessment, not automatic implementation. A request to resume calls for continuing
the authorized, unblocked work after reorientation, not stopping at a plan.
When updating a handoff or task register, carry forward unfinished outcomes,
current decisions, authorization scope, blockers, and the next concrete action.

During subsequent work, reassess this account when a material new branch,
correction, handoff, or completion claim could obscure the overall assignment.
Do not reread the entire transcript on every turn. The measure of success is
that work retains its direction and the user no longer has to recover forgotten
commitments for the agent.
