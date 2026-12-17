---
name: wary-loose-ends
description: "Find and follow through on loose ends across authorized projects and chats: unfinished commitments, stranded handoffs, unresolved decisions, and thinking worth revisiting. Use for cross-workstream attention reviews and recording what to settle, defer, or dismiss; distinguish intended recurring review from verified installed behavior."
---

# Wary Loose Ends (`wary-loose-ends`)

Find what needs attention across projects and chats: unfinished commitments, stranded handoffs, unresolved decisions, and thinking worth returning to. This is a global review of authorized sources, not a review limited to the current conversation. A requested project filter narrows that review; otherwise report the coverage actually inspected and any consequential gaps. Do not turn every unfinished idea into an obligation.

Use [`wary-reorient`](../wary-reorient/SKILL.md) to recover the direction and completion state of a single assignment or branching thread. Use this skill to compare loose ends across workstreams, identify what deserves attention, and carry forward their disposition. Preserve ownership and check for pickup or completion in other chats or Git history before proposing duplicate work.

## Judgment and follow-through rules

- **Lead with the most consequential open item:** Give the next owner and action, followed by links to the source and any supporting work. Keep routine maintenance and coverage gaps separate from items that need a human decision.
- **Check later evidence before calling a handoff stranded:** Use [`wary-traverse`](../wary-traverse/SKILL.md) for historical evidence and check later messages, recipient acknowledgment, and current files/Git commits before flagging an item as still open. A send establishes dispatch, a receiver's evidence establishes pickup, and the promised work has its own completion evidence.
- **Distinguish intent from verified recurring operation:** A refreshed queue or prompt hook does not prove a background model is polling or taking action. Before reporting recurring operation, verify the configured schedule, source coverage, cadence, and latest run receipts (`wary schedule status`). Skill installation alone neither creates a schedule nor grants new execution authority.

## CLI workflow (`wary loose-ends`)

1. **Refresh and inspect the local queue:**
   Run `wary loose-ends refresh` and `wary loose-ends show` (from a source checkout without the installed CLI, run `python -m wary.recall.loose_ends`). Review state defaults to `<WARY_STATE_ROOT>/data/state/loose-ends` (or `~/.wary/loose-ends` when no state root is set). Use the same `WARY_LOOSE_ENDS_STATE` path for the CLI and prompt hook if overriding it.
2. **Track a confirmed follow-up:**
   For a confirmed follow-up in an authorized local transcript, pin its native message ID with:
   ```sh
   wary loose-ends track ROLLOUT MESSAGE_ID --title TITLE --owner OWNER --next ACTION
   ```
   Use `--workspace PATH` when reviewing outside that workstream, and `--evidence PATH` to check an associated file on refresh. Use only transcripts the user has authorized. If a source cannot be reopened or a newer message changes the picture, surface the recheck and consult the source before presenting the item as due. Items without a supported native pin can still be reported as findings in the review with their evidence and coverage.
3. **Record explicit user dispositions:**
   When the user explicitly answers, record the disposition with:
   ```sh
   wary loose-ends decide MESSAGE_ID settle|dismiss|defer --note NOTE [--until YYYY-MM-DD]
   ```
   Use `--until YYYY-MM-DD` for deferrals, or `decide MESSAGE_ID keep-open --note NOTE --through LATEST_NATIVE_USER_MESSAGE_ID` when a newer user turn was reviewed and the item remains open. Confirm the update with `wary loose-ends show`. Recording a disposition carries the answer forward; acting on the underlying work still requires its own authority.
4. **Proactive delivery:**
   For proactive Codex delivery, the `UserPromptSubmit` entry point is `wary hook codex` (registered via `wary connect --client codex --register-hook`). A refreshed queue offers open loose ends once per status change during ordinary prompts. This skill also works by direct invocation at any time.
