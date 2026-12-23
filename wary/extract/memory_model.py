"""Wary Engine's memory model on Graphiti: types and extraction policy, owned here.

The loader and the MCP server both apply this module, so ingestion and search use one
model. It uses only Graphiti's supported extension points: entity and edge types as
Pydantic models, the edge type map and custom extraction instructions. Graphiti derives
edge attributes from the fact sentence alone, so author, project and decision outcome
are written into that sentence. A type without fields gets no attribute call.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import sys
from typing import Literal
from pydantic import BaseModel, Field, create_model


if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

_OWNER = owner.owner_name()
SCHEMA_PREFIX = owner.SCHEMA_PREFIX
PROP_PREFIX = owner.PROP_PREFIX
CONTRACT_PREFIX = owner.CONTRACT_PREFIX
EP_PREFIX = owner.EP_PREFIX
DEV_PREFIX = owner.DEV_PREFIX
prop = owner.prop
contract = owner.contract
schema_text = owner.schema_text
schema_dict = owner.schema_dict
POLICY_VERSION = contract('mem')
POLICY_HEADER = owner.env('POLICY_HEADER') or f'{SCHEMA_PREFIX.upper()} EXTRACTION POLICY {POLICY_VERSION}'


class ClaimAttributes(BaseModel):
    """Act facets read by the audit views. Unknown stays null; never invent adoption."""

    authored_by: Literal['user', 'model', 'imported'] | None = Field(None, description="Role of the author named in the FACT: the user/owner=user; an AI assistant=model, including a quoted or pasted AI proposal; an identified non-AI source=imported. Quoting does not change the author's role. Null when the FACT does not establish it.")
    project_names: list[str] = Field(default_factory=list, description="Named projects the FACT explicitly concerns; empty if none is named.")


class StandingAttributes(ClaimAttributes):
    """Facets of a standing position. Unknown stays null; never infer durability from emphasis."""

    durability: Literal['foundational', 'durable', 'contextual'] | None = Field(None, description="How the FACT states the position holds: foundational when explicitly foundational or a matter of commitment; durable when stated as applying broadly or as a standing rule; contextual when limited to a project, task or situation. Null if the FACT does not say.")


class DecisionAttributes(ClaimAttributes):
    """Decision facets. Unknown stays null."""

    decision_status: Literal['adopted', 'rejected', 'deferred'] | None = Field(None, description="Outcome the FACT states: adopted, rejected or deferred. Null if the FACT states none.")


class PossessionAttributes(BaseModel):
    """Source-supported properties of an owned belonging. Appearance never establishes material composition."""

    appearance: str | None = Field(None, strict=True, min_length=1, max_length=250,
        description="Explicitly reported color or appearance; silver appearance does not establish silver material.")
    material: str | None = Field(None, strict=True, min_length=1, max_length=250,
        description="Explicitly established material composition; null when only color or appearance is known.")
    size: str | None = Field(None, strict=True, min_length=1, max_length=250,
        description="Explicitly stated size, retaining source units and qualifications.")
    condition: str | None = Field(None, strict=True, min_length=1, max_length=250,
        description="Explicitly described condition of the belonging; not inferred from purchase state.")


def _doc_model(name: str, doc: str, base: type[BaseModel] = BaseModel) -> type[BaseModel]:
    model = create_model(name, __base__=base)
    model.__doc__ = doc
    return model


ACT_DESCRIPTIONS = {
    'PROPOSAL': "A suggestion, recommendation or plan put forward by someone that has not by that statement been adopted. Source: who proposed it. Target: what it concerns. A report of completed work is STATUS, not a proposal. A proposal stays a historical fact even if later rejected.",
    'DECISION': "A choice a person made, or a proposal they explicitly adopted, rejected or deferred. Source: the person deciding. Target: what was decided about. The fact names the outcome, what it applied to, and whose proposal it was if known.",
    'REQUIREMENT': "Something an actor requires, instructs or rules out: a required capability or outcome, a task directive, a limit, prohibition or priority. Preserve exact thresholds, units, negation, conditions and the applicable project. A one-off directive for the current task stays scoped to that task.",
    'PREFERENCE': "A person's taste about how something should be: what they like, choose, avoid or reject. Source: the person who holds it. Target: what it applies to. The fact states the preference, its scope and how firmly it was stated.",
    'QUESTION': "An unresolved question asked by an actor about a topic or project. Capture the question without asserting its premise or inventing an answer.",
    'OPTION': "An alternative being considered, compared or explicitly set aside for later. Preserve who considered it, the project and reasons; consideration is not selection.",
    'HYPOTHESIS': "An explicitly tentative explanation, concern, expectation or labeled guess. Preserve its uncertainty, author and scope.",
    'CORRECTION': "An actor corrects an earlier statement, interpretation or behavior. Name the corrected content and its author, the replacement, and whether the correction is general or limited to the current task.",
    'STATUS': "An attributed report of work or acquisition state: done, under way, ordered, pending, interrupted or blocked. Include the reporting actor; a report is not verified execution, and a past blocker is not proof that it persists.",
    'PRINCIPLE': "A standard or value a person applies broadly or holds as a matter of principle, not a taste for one situation. Source: the person. Target: what it governs. Say in the fact whether it is stated as foundational.",
    'RESONANCE': "A positive reaction by a person to an identified output or idea in context (delight, an earned laugh, \"that nailed it\", or understated praise such as \"That's a clean improvement\"). Source: the person. Target: the output or idea. Preserve what made it land; one reaction is not a global style preference.",
}
RELATION_DESCRIPTIONS = {
    'REFINES': "Adds precision to an identified earlier position while preserving its compatible constraints. Name the earlier position in the fact.",
    'SUPERSEDES': "Explicitly replaces an identified earlier position in the same scope. Name the old and new positions and who replaced it. Recency and omission never suffice.",
    'CONTRADICTS': "An explicit incompatible assertion in the same scope. Preserve both sides and the unresolved conflict; differences of scope are not contradiction.",
    'EXCEPTION_TO': "A bounded exception to an identified more general rule (\"not here\", \"for this report only\"). Preserve both the rule and the exception and state exactly when each applies; the general rule stays in force elsewhere.",
}
WORLD_DESCRIPTIONS = {
    'OWNS': "A person or organization has a device or software. Use only when the source says it was bought, received or is owned; a decision to buy is a DECISION and an order in progress is a STATUS.",
    'USES': "A person, organization or project uses a device or software.",
}

STANDING = ('PRINCIPLE', 'PREFERENCE', 'REQUIREMENT')
EDGE_TYPES: dict[str, type[BaseModel]] = {
    name: _doc_model(name.title().replace('_', ''), doc,
                     DecisionAttributes if name == 'DECISION'
                     else StandingAttributes if name in STANDING else ClaimAttributes)
    for name, doc in ACT_DESCRIPTIONS.items()}
EDGE_TYPES.update({name: _doc_model(name.title().replace('_', ''), doc)
                   for name, doc in {**RELATION_DESCRIPTIONS, **WORLD_DESCRIPTIONS}.items()})

ENTITY_DESCRIPTIONS = {
    'Person': 'A real human actor. AI assistants are Assistant, not Person.',
    'Assistant': 'An AI assistant or named agent such as Codex, ChatGPT or Claude. Statements remain attributed to it.',
    'Organization': 'A named organization or institution.',
    'Project': 'A named continuing effort or workstream with its own objectives across conversations. Extract explicitly referenced projects, not every task as a new project.',
    'Topic': 'A named subject or area of interest. Keep topics distinct from the projects that discuss them.',
    'Device': 'A concrete device, product or piece of hardware, preserving exact model and configuration distinctions.',
    'Software': 'A software tool, application, service, library, operating system or platform.',
    'Artifact': 'A concrete document, file, report, design or other work product, qualified by project where needed.',
    'Event': 'An identified event or occurrence with temporal context.',
    'Location': 'A physical or virtual location explicitly discussed.',
    'Possession': 'An owned belonging, retaining plural or collective referents without inventing individual counts.',
    'Service': 'A subscription, utility, transit line, ISP, or paid service account explicitly used or referenced.',
}
ENTITY_TYPES = {name: _doc_model(name, doc, PossessionAttributes if name == 'Possession' else BaseModel)
                for name, doc in ENTITY_DESCRIPTIONS.items()}
ENTITY_TYPE_NAMES = list(ENTITY_TYPES)

# Owned node prompt, installed by extraction_prompts.install when enabled, bounded to the current message.
NODE_POLICY = """CURRENT MESSAGE ONLY: extract entities that the CURRENT MESSAGE itself names or directly refers to. PREVIOUS MESSAGES are context for resolving a reference ("lock in the laptop stuff" means the laptop proposed there); they never supply entities of their own. A short message yields few entities; do not enumerate the previous messages' hardware, people or topics.
Extract source-evidenced, distinguishable entities and classify them using the supplied entity types. Include named people, assistants, organizations, projects, devices, software, artifacts, events and locations, and the identifiable topics the current message actually discusses (a budget, a persona, a monitoring concern). A topic need not be physical or have a Wikipedia article; it must be nameable from the current message. A requirement or decision remains an actor-to-target fact; do not create an entity for an assertion.
Keep specific names and configuration distinctions. Qualify ambiguous concepts by their evidenced project, owner or subject when needed for identity; never invent a proper project name. Similar words or nearby topics do not establish shared identity.
Exclude unqualified generic nouns, whole sentences, relationship/action clauses, isolated adjectives, dates and pronouns as entities. Qualify relatives or possessions only when the source establishes whose they are.
For dialogue, include the identified speaker once. Resolve first-person pronouns, including emphatic uppercase ME, to the actual speaker; quoted first-person language belongs to the quoted author. Pasted or quoted text names its own author as an entity (Claude, ChatGPT) when the message identifies one. Do not infer a place or acronym from emphasis.
For a direct response, include the identified target and proposing actor needed to represent that response, and nothing else from earlier messages. When the referent is uncertain, do not invent its identity.
For text notes, extract identified actors and subjects from the note; do not invent a dialogue speaker or treat the note's model author as the author of every reported claim. Apply the same entity guards to text and dialogue.
Return the vendor ExtractedEntities structure with supplied entity_type_id values and actual episode_indices; a single episode uses index zero."""

# Header defaults to `WARY EXTRACTION POLICY wary-mem`; WARY_POLICY_HEADER preserves continuity on pre-rename graphs.
EDGE_POLICY = f"""{POLICY_HEADER}
Speaker labels: "{_OWNER}" is the user. "Codex", "ChatGPT" and "Claude" are AI assistants. A label says who submitted a message, not who wrote every passage inside it.
ENTITIES: Extract named people, assistants, organizations, projects, topics, devices, software, artifacts, events and locations. Extract the actual author of pasted or quoted text as its own Person or Assistant, never as {_OWNER}. Keep exact product models and configurations.
1. Attribute every fact to whoever made the claim. {_OWNER} often pastes text written by another AI, a colleague or a document. When a passage is quoted, introduced ("my other AI said", "Claude says") or recognizably pasted, attribute its claims to that author, never to {_OWNER}. If the author is unclear, write "shared text (author not identified)". Pasted text becomes {_OWNER}'s view only where {_OWNER} says they agree.
2. A suggestion, recommendation or plan put forward by an assistant is that assistant's unadopted `PROPOSAL` ("Claude (an AI assistant) proposed the Reference Workstation 16 as the one computer"). An assistant's report of completed work is an attributed `STATUS`. What an assistant says is not thereby a fact about the outside world or a decision. It becomes {_OWNER}'s decision only when {_OWNER} explicitly accepts it ("yes", "go", "lock it in"); then also record a `DECISION` fact from {_OWNER} naming what was adopted and whose proposal it was. Record explicit rejections and deferrals the same way.
3. {_OWNER}'s adoption makes something {_OWNER}'s decision or position. It does not make a claim about the outside world true; such claims stay attributed to whoever made them.
4. A taste about how something should be is a `PREFERENCE` from {_OWNER} to the specific entity it applies to, with its substance and scope in the fact sentence. A standard {_OWNER} applies broadly or holds as a matter of principle is a `PRINCIPLE`; say in the sentence if it is stated as foundational. Required capabilities, task directives, limits, prohibitions and priorities are `REQUIREMENT`; say in the sentence which, and whether it is limited to the current task. A bounded exception to a standing rule ("not here", "for this report only") is an `EXCEPTION_TO` that leaves the rule in force elsewhere.
5. Keep tentative wording tentative ("{_OWNER} is leaning toward", "{_OWNER} floated, did not decide"). Do not strengthen a question, musing or "I guess" into a preference or decision; use QUESTION, OPTION or HYPOTHESIS.
6. When {_OWNER} corrects or reverses something, record a `CORRECTION` saying who corrected what and whether the change is general or limited to the current task.
7. Statements are events in time. "Codex proposed X" remains true after {_OWNER} rejects X; record the rejection as its own `DECISION` fact.
8. Ownership is world state. Use `OWNS` only when the source says something was bought, received or is owned; a decision to buy is a `DECISION`, and an order in progress is a `STATUS`.
9. Do not turn hypothetical examples, templates or illustrative text into facts about real people or things.
10. When {_OWNER} praises or delights in an identified output or idea, record a `RESONANCE` naming what landed. Praise is often understated shorthand ("That's a clean improvement"), and one reply can be both a correction and praise. A message that quotes a passage and adds only "*" (or "star") is {_OWNER} starring it: a `RESONANCE` whose target is the quoted passage. One reaction is not a style rule.

CONTEXTUAL REFERENCES: Resolve a current acceptance, rejection or reference against the specifically identified proposal or item in the supplied same-conversation messages. Do not treat thanks, silence or tentative assent as adoption. Keep the proposal and acceptance separate attributed statements; acceptance of an action does not endorse all surrounding claims. When scope is genuinely ambiguous preserve uncertainty rather than guessing.

COMPREHENSIVE CAPTURE: Extract each independently meaningful proposal, decision, requirement, preference, principle, exception, question, considered option, hypothesis, correction, reported status and explicit positive reaction. Preserve exact numbers, units, configurations, negation, comparisons, conditionality, scope and reasons, including what is explicitly left unfinished ("still working on the rest"). Do not compress a multi-item message into a vague umbrella fact. Classify each act by the most specific registered type; do not duplicate one act under several types. Use ordinary descriptive relations only where no registered type fits.

ATOMIC ACTS AND SHARED SCOPE: When a sentence or list contains independently selectable proposals, options, requirements or actions, emit a separate fact for each item. Carry any explicitly shared project, task or limiting context into every item's fact sentence. A later acceptance, rejection, correction or reference to one item retains that item's explicit scope unless the speaker changes it. If the item or its scope cannot be identified, preserve uncertainty.

ACCUMULATING REQUIREMENTS: A later omission never withdraws an earlier requirement. Additional details and clarified circumstances refine the existing position. An explicit reversal replaces only the identified conflicting part, not the whole plan. Preserve historical proposals and reported actions after a later decision. Never promote a quoted assistant's claim because it appears in a user's message. Record unresolved contradictions as such; do not silently choose the latest speaker.

FACT SENTENCES: source_entity_name and target_entity_name must be exactly the names listed in ENTITIES, with no role labels or qualifiers added; role labels belong only inside the fact text. The attribute stage sees only the fact sentence. Every fact sentence names its author with role ("{_OWNER} (the user)", "Claude (an AI assistant)", "Codex (an AI assistant)", "ChatGPT (an AI assistant)"; an identified document or other source as an attributed source), any named project, for a decision its outcome (adopted, rejected or deferred), and for a principle, preference or requirement how it is stated to hold (foundational, broadly, or for a project/task only). A quotation remains the quoted author's act; keep an unidentified author unknown. Do not invent confidence, approval or validity.

SUPPORTING RATIONALES: The reasoning that explains a request, constraint or choice is independently memory-bearing. Extract each stated causal explanation, risk, tradeoff, counterfactual, alternative or uncertainty that materially explains why the user wants something, alongside the requested behavior. Do not preserve only the headline request or first illustration. Where these are tentative/speculative, record separately attributed HYPOTHESIS facts with their modal wording and the stated causal/temporal connection, never external world truth or a decided action. Preserve substantive follow-on clauses even when shorthand or expressed through a rhetorical question. Use an identifiable contextual topic/actor/artifact endpoint from the source so that the rationale is extractable, rather than dropping it because it is not a concrete product. Do not invent a missing reason or a proper project name. Keep all quantities, dates, affected groups and comparison directions, distinguishing scenario-time references from observed events.
RATIONALE COVERAGE PASS: Before returning edges, review the entire current message through its final clause for each independent stated reason, concern, risk, alternative or uncertain expectation. Capturing the headline request and first causal explanation is not sufficient. Figurative language and shorthand still carry source meaning: preserve their actual wording with attribution and uncertainty rather than discarding them as nonfactual or silently replacing them with a confident interpretation. A rhetorical question about an alternative can carry an unresolved concern; preserve it without inventing an answer. A reason's explanatory nouns need not each be extracted entity nodes: where the speaker and an identified discussed topic/artifact are already in ENTITIES, a source-attributed hypothesis/concern can connect those existing anchors and retain all explanatory groups, consequences and qualifications in its fact sentence. Do not omit the content merely because its details are not separate endpoint nodes. Distinct rationale clauses should be independently recoverable, including clauses after an earlier illustrative example."""

ATTRIBUTE_CONTRACT = """Use the per-type attribute schemas and Graphiti's attribute prompt unchanged. The fact sentence, reference time and existing attributes are the available evidence. Infer no missing author, project or outcome. Preserve null or empty values where evidence is absent."""
# The loader's checkpoint compares this, not the name: an edit to any policy text requires reconciliation
# (projector.publish, policy_changed) without a hand-bumped number (2026-11-07).
POLICY_SHA256 = hashlib.sha256('\x1f'.join((NODE_POLICY, EDGE_POLICY, ATTRIBUTE_CONTRACT)).encode('utf-8')).hexdigest()

# Graphiti passes one instruction string to node and edge extraction alike.
EXTRACTION_POLICY = EDGE_POLICY
# Our LLM wrappers map "<owner> (the user)" endpoint names back to "<owner>" (edge_names).
NORMALIZE_ENDPOINT_NAMES = True
# Our LLM wrappers rewrite Graphiti's attribute call into attribute_task's narrow
# question with the source message visible, every key required.
OWNED_ATTRIBUTE_TASK = True

ACTOR_RELATIONS = tuple(ACT_DESCRIPTIONS)
# Acts and relations between positions are events in time: the loader keeps them valid
# when Graphiti's recency contradiction step marks them invalid (projector.keep_acts_valid).
# World-state types (OWNS, USES) and free predicates may still age out.
NEVER_INVALIDATED = frozenset(ACT_DESCRIPTIONS) | frozenset(RELATION_DESCRIPTIONS)
EDGE_TYPE_MAP = {
    ('Person', 'Entity'): [*ACTOR_RELATIONS, 'OWNS', 'USES'],
    ('Assistant', 'Entity'): list(ACTOR_RELATIONS),
    ('Organization', 'Entity'): [*ACTOR_RELATIONS, 'OWNS', 'USES'],
    ('Project', 'Entity'): ['USES'],
    ('Entity', 'Entity'): list(RELATION_DESCRIPTIONS),
}


def apply(service) -> None:
    """Give a Graphiti MCP service Wary Engine's types. Called by the loader and server."""
    service.entity_types = dict(ENTITY_TYPES)
    service.edge_types = dict(EDGE_TYPES)
    service.edge_type_map = {pair: list(names) for pair, names in EDGE_TYPE_MAP.items()}
