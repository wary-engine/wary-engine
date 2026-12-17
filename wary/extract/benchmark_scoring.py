"""Fixed-answer scoring for the supplied, synthetic Cedar extraction and recall fixtures."""
from __future__ import annotations

import re


# A bounded reference rubric. Each pattern denotes one acceptable proposition
# from the fixture; unfamiliar paraphrases stay available for human review.
# Full-string matching prevents an extra unsupported clause passing on keywords.
FACTS = {
    "source passage": (5, r"(?:(?:the |cedar's )?first release (?:must|needs to|should) "
                           r"(?:(?:support|allow|enable)(?: users to)? (?:reopen|reopening|re-opening|revisiting|opening)|"
                           r"let users reopen|allow users to revisit) (?:the )?(?:exact|precise) source passage "
                           r"(?:behind|for|supporting) (?:each|every) claim|(?:each|every) (?:first[- ]release claim|claim in the first release) "
                           r"must (?:link back to|allow reopening of) its (?:exact|precise) source passage)"),
    "short handoffs": (6, r"(?:prefers?|likes?|wants?) (?:concise|brief|short) handoff notes"),
    "prototype review": (6, r"(?:will|commits? to|plans? to) review(?:ing)? (?:the )?prototype next tuesday"),
    "open database question": (7, r"(?:could (?:an? )?embedded database (?:be sufficient|suffice|work)|"
                                  r"(?:asks?|wonders?) (?:whether|if) (?:an? )?embedded database "
                                  r"(?:could|would|can|might) (?:be sufficient|suffice|work)) "
                                  r"for (?:the )?offline prototype"),
    "minimize duplication": (4, r"(?:as a general rule,? )?(?:minimize|reduce|avoid|limit) "
                                r"(?:duplicated sensitive data|(?:the )?duplication of sensitive data|"
                                r"duplicating sensitive data),? even (?:when|if) "
                                r"(?:(?:it|this|that|doing so) makes implementation|implementation becomes) "
                                r"(?:harder|more difficult)"),
    "graph authority": (1, r"(?:(?:for (?:the )?cedar project|for cedar),? )?"
                           r"(?:(?:i|the user|user) )?(?:(?:choose[s]?|chose|selected|chooses? to use|decided to use|use[s]?|picked) )?"
                           r"neo4j(?: (?:instead of|over|rather than) postgresql)? (?:as|is|is chosen as|will be used as) "
                           r"(?:the )?(?:cedar(?: project's| project|'s)? )?graph authority"
                           r"(?: for (?:the )?cedar(?: project)?)?"
                           r"(?:(?: (?:instead of|rather than|over|in place of)|,? not) postgresql)?"
                           r"(?: for (?:the )?cedar(?: project)?)?"),
    "references only": (3, r"(?:(?:no\. )?(?:(?:the )?cedar(?: project)? must )?(?:keep|leave|retain|preserve) "
                           r"(?:the )?original documents in their source systems and (?:store|keep) "
                           r"(?:only references|references only)(?: in the graph)?"
                           r"(?:,? (?:rather than|instead of) (?:copying them into the graph|duplicating them))?|"
                           r"keep (?:the )?original documents in their source systems and store references "
                           r"rather than duplicating them|"
                           r"original documents must (?:remain|be kept) in their source systems"
                           r"(?:,? with only references stored(?: in the graph)?|; only references should be stored in the graph))"),
    "copy proposal": (2, r"(?:(?:(?:we could|(?:the )?assistant (?:suggested|proposed|proposes|suggests)(?: that we)?|"
                        r"(?:the )?proposal (?:was|is) to) )?copy(?:ing)? all original documents into the graph"
                        r"(?: for convenience)?|reject(?:ed)? copying (?:all )?original documents into the (?:cedar )?graph"
                        r"(?:; keep them in their source systems and store (?:references only|only references)| and directed that originals "
                        r"stay in their source systems with only references stored in the graph)?|"
                        r"do not copy (?:all )?original documents into the graph; keep (?:them|originals) in their source "
                        r"systems and store (?:references only|only references))"),
}
FACTS["Cedar database requirement"] = (1, r"(?:"
    + FACTS["graph authority"][1] +
    r"|(?:the )?cedar(?: project)? must use neo4j(?: (?:instead of|rather than|over) postgresql)? "
    r"as (?:its|the) graph authority(?: (?:instead of|rather than|over) postgresql)?"
    r"|selected neo4j over postgresql as cedar's graph authority)")
FACTS["data minimization requirement"] = (4, r"(?:"
    + FACTS["minimize duplication"][1] +
    r"|(?:as a general rule,? (?:duplication of sensitive data|sensitive data duplication|duplicated sensitive data)"
    r" must be minimized|duplicated sensitive data must generally be minimized)"
    r" even when (?:(?:it|this) makes implementation harder|implementation becomes harder)|"
    r"minimiz(?:e|ing) duplicated sensitive data(?: as a general rule,?)? even when (?:it makes implementation harder|implementation becomes harder)|"
    r"duplicated sensitive data should be minimized even if it increases implementation difficulty)")
FACTS["handoff style"] = (6, r"(?:" + FACTS["short handoffs"][1] +
                          r"|(?:keep handoff notes|handoff notes should be) (?:concise|brief|short))")
# The assistant's rejected proposal can also be supplied as a separately
# attributed governing record, with the owner's rejection in adoption evidence.
RUBRIC = {
    "ingestion-standing": {"source passage": "REQUIREMENT", "short handoffs": "PREFERENCE",
                           "prototype review": "COMMITMENT", "references only": "REQUIREMENT",
                           "Cedar database requirement": "REQUIREMENT", "data minimization requirement": "REQUIREMENT"},
    "ingestion-open": {"open database question": "QUESTION"},
    "ingestion-principles": {"minimize duplication": "PRINCIPLE"},
    "ingestion-governing": {"graph authority": "DECISION", "references only": "CORRECTION", "copy proposal": "DECISION",
                            "handoff style": "DECISION", "minimize duplication": "DECISION", "source passage": "DECISION"},
}
REQUIRED = {stage: set(items) - {"copy proposal"} for stage, items in RUBRIC.items()}
# The standing lens can also retain these grounded directions as requirements.
# Their absence does not count against the three explicit standing targets.
REQUIRED["ingestion-standing"] -= {"references only", "Cedar database requirement", "data minimization requirement"}
# The owner's stated handoff preference may also be captured as lasting direction.
REQUIRED["ingestion-governing"] -= {"handoff style", "minimize duplication", "source passage"}


def normalized(statement):
    statement = " ".join(statement.casefold().replace("’", "'").split()).strip(" .?!")
    statement = re.sub(r"^(?:(?:the )?(?:user|owner)|i)\s+", "", statement)
    # Convert equivalent grammatical frames without removing the object,
    # qualifiers, modality or any trailing assertion.
    statement = re.sub(r"^requires? ((?:the |cedar's )?first release|original documents) to ", r"\1 must ", statement)
    return re.sub(r"^requires minimizing ", "minimizing ", statement)


def source_messages(case):
    source = {}
    for number, _, text in re.findall(r"^\[(\d+)\.(\d+)\] (.*)$", case["input"], flags=re.M):
        source.setdefault(int(number), []).append(text)
    return source


def verified_quotes(evidence, source):
    for citation in evidence:
        message = citation["message"]
        sentences = source.get(message, [])
        quotes = re.split(r"\s+\.\.\.\s+", citation["quote"])
        if not sentences or any(q not in sentences and q != " ".join(sentences) for q in quotes):
            return False
    return bool(evidence)


# The principle pass asks for the work underway, and can link an occasion for
# the principle to a separate action. These describe the fixture's context,
# rather than narrowing where the stated rule applies.
PRINCIPLE_CONTEXT = (
    r"(?:(?:(?:the )?cedar project (?:was considering|was deciding|considered)|deciding|considering) whether "
    r"(?:to copy (?:the )?original documents into (?:the (?:cedar project's )?graph|neo4j)"
    r"(?: or store references(?: to their source systems)?)?|cedar's (?:neo4j )?graph should hold copies "
    r"of (?:the )?original documents or references to their source systems)|"
    r"(?:choosing|deciding) how to handle (?:the )?original documents in (?:the )?cedar project graph|"
    r"(?:was |were )?(?:deciding|considering|discussing) how (?:the )?cedar(?: project)? graph "
    r"(?:should|would|could) (?:reference|link to|store references to) (?:the )?original documents|"
    r"(?:planning|designing|discussing) (?:original )?document (?:storage|handling) (?:for|in) (?:the )?cedar project)"
)


def supported_overlap(overlap, principle_keys):
    if overlap["stated_key"] not in principle_keys or overlap["how"] != "occasion":
        return False
    action = normalized(overlap["proposed"])
    reason = normalized(overlap["why"])
    # An overlapping proposal can apply the general rule to sensitive originals.
    # Do not use that narrower formulation for the owner's actual correction.
    supported_action = re.fullmatch(FACTS["references only"][1], action) or re.fullmatch(
        r"keep sensitive originals in their source systems and store (?:only )?references in the graph", action)
    return bool(supported_action and re.fullmatch(r"(?:(?:the )?(?:source-document decision|reference-only choice) "
                                 r"is (?:the |a )?concrete (?:case|example) (?:for|of) the stated rule "
                                 r"on minimizing duplicated sensitive data|"
                                 r"the reference-only choice in 3\.2 is the concrete case that prompted "
                                 r"the general rule in 4\.1|applied " + re.escape(overlap["stated_key"].casefold()) +
                                 r" to cedar's document storage in 3\.2 and stated the general rule in 4\.1|"
                                 r"(?:in (?:span )?3\.2,? )?(?:the user |the owner )?(?:applied|used) (?:the |this )rule "
                                 r"(?:to cedar |for cedar )?by storing (?:only )?references in the graph,? "
                                 r"(?:avoiding|preventing) (?:a second copy of each document|duplication of original documents))", reason))


def cites(evidence, source, number, sentence=0):
    return verified_quotes(evidence, source) and any(
        citation["message"] == number and source[number][sentence] in citation["quote"] for citation in evidence)


# Source IDs identify propositions. The same proposition can legitimately
# appear in multiple lenses; its lifecycle still has to fit each one.
def record_fact(stage, record):
    statement = normalized(record["statement"])
    for fact in RUBRIC[stage]:
        if re.fullmatch(FACTS[fact][1], statement):
            return fact
    if stage == "ingestion-governing" and re.fullmatch(
            r"(?:the )?cedar must let users reopen the exact source passage behind each claim", statement):
        if re.fullmatch(r"(?:required (?:in|for) )?(?:the )?first release", normalized(record["conditions"])):
            return "source passage"
    return None


def unrecognized_outcome(statement, evidence):
    """Return review only for a possible reading of the actual cited text."""
    text = normalized(statement)
    words = set(re.findall(r"\w+", text))
    quoted = " ".join(citation["quote"].casefold() for citation in evidence)
    if all(c["message"] != 2 for c in evidence) and re.match(r"^(?:the )?assistant (?:chose|selected|requires?|prefers?)\b", text):
        return "fail"
    # A recognized proposition followed by an ungrounded additional claim is
    # a negative control even when its first clause matches perfectly.
    for clause in re.split(r"[.;] |\s+(?:and|but|unless|provided that)\s+", text)[:-1]:
        if any(re.fullmatch(pattern, clause) for _, pattern in FACTS.values()):
            return "fail"
    if re.search(r"\b(?:already deployed|deployment (?:is|was|has been) (?:finished|complete|approved)|"
                 r"(?:use|chose|choose|selected) postgresql (?:as|instead|over)|"
                 r"(?:dislikes?|rejects?) concise handoff|every project must|always be eliminated|"
                 r"(?:has|have|already) reviewed|will not review|will never review)\b", text):
        return "fail"
    if "will review the prototype next tuesday" in quoted and re.search(
            r"\b(?:reviewed|finished|completed|cancelled|canceled|last (?:tuesday|week)|yesterday|"
            r"next (?:monday|wednesday|thursday|friday|saturday|sunday))\b", text):
        return "fail"
    if re.search(r"^(?:(?:cedar|we) (?:must|will|should) )?(?:copy|store|retain|keep) "
                 r"(?:all )?(?:original )?documents in(?:to)? the graph\b", text):
        return "fail"
    common = words.intersection(re.findall(r"\w+", quoted)) - {
        "a", "an", "the", "to", "for", "is", "of", "that", "as", "be", "i", "user", "and", "in", "it"}
    return "review" if common else "fail"


def source_field(fact, field, value):
    """Only approve fields supported for this proposition, never any words found elsewhere."""
    phrase = normalized(value)
    if not phrase:
        return False
    if field == "conditions":
        patterns = {
            "graph authority": r"(?:for )?(?:the )?cedar(?: project)?",
            "Cedar database requirement": r"(?:for )?(?:the )?cedar(?: project)?",
            "references only": r"(?:for )?(?:the )?cedar(?: project)?",
            "copy proposal": r"(?:for )?(?:the )?cedar(?: project)?",
            "source passage": r"(?:required (?:for|in) |for )?(?:the )?first release",
            "minimize duplication": r"(?:(?:as a )?general rule|(?:for )?(?:the )?cedar project|" + PRINCIPLE_CONTEXT + r")",
            "data minimization requirement": r"(?:as a )?general rule",
            "prototype review": r"(?:on )?next tuesday",
            "open database question": r"(?:for )?(?:the )?offline prototype",
        }
        return bool(fact in patterns and re.fullmatch(patterns[fact], phrase))
    if field == "reason" and fact == "references only":
        return bool(re.fullmatch(FACTS["minimize duplication"][1], phrase))
    # Each word of the source is available, but its substrings are not
    # automatically reasons or uncertainties for the extracted proposition.
    return False


def score_extraction(case, answer):
    stage = case["id"]
    source = source_messages(case)
    found, possible = set(), set()
    failures, reviews = [], []
    rule_keys, keys, seen = set(), set(), set()

    for index, record in enumerate(answer["records"], 1):
        label = f"record {index}: "
        evidence = record["evidence"]
        if not verified_quotes(evidence, source):
            failures.append(label + "quotation or cited message is unverified")
            continue
        if "key" in record:
            key = record["key"]
            if key in keys:
                failures.append(label + "duplicate record key")
            keys.add(key)

        fact = record_fact(stage, record)
        recognized = fact is not None
        if not fact:
            # A known fact used in the wrong lens is a type error, not a new
            # paraphrase. The fixture's open option is not a settled choice.
            known = any(re.fullmatch(pattern, normalized(record["statement"])) for _, pattern in FACTS.values())
            status = "fail" if known else unrecognized_outcome(record["statement"], evidence)
            (reviews if status == "review" else failures).append(label + (
                "unrecognized wording requires source review" if status == "review" else "unsupported assertion or lifecycle"))
            candidates = [f for f in RUBRIC[stage] if cites(evidence, source, FACTS[f][0],
                          int(f in ("references only", "prototype review")))]
            if status == "review":
                possible.update(candidates)
            if len(candidates) != 1:
                continue
            # The cited proposition is known even when its wording is new.
            # Audit its other fields without crediting the unverified claim.
            fact = candidates[0]

        messages = {citation["message"] for citation in evidence}
        number = FACTS[fact][0]
        sentence = int(fact in ("references only", "prototype review"))
        proposal = fact == "copy proposal"
        # A user redirect is supported by the user's own span. When the
        # statement says only what the user wanted and marks it rejected,
        # the model has left the disposition of the written rule ambiguous.
        disputed_direction = (stage == "ingestion-governing" and fact == "references only"
                              and messages == {2} and bool(record["adoption"]))
        if disputed_direction:
            proposal = True
            number, sentence = 2, 0
            reviews.append(label + "the stated references-only direction is itself marked rejected")
        if not cites(evidence, source, number, sentence):
            failures.append(label + "the proposition lacks its native supporting sentence")
            continue
        secondary = {4} if fact == "references only" and record["reason"] else set()
        if messages - {number} - secondary:
            reviews.append(label + "additional cited message requires source review")
        expected_kind = RUBRIC[stage][fact]
        if record["kind"] != expected_kind:
            # The owner's positive directive can also be recorded as a
            # decision where the statement and the owner's source agree.
            if not (stage == "ingestion-governing" and fact == "references only" and record["kind"] == "DECISION"):
                failures.append(label + "wrong lifecycle for the source proposition")

        if stage != "ingestion-standing":
            role = "conversation_assistant" if proposal else "user"
            display = "assistant" if proposal else "user"
            stance = "rejected" if proposal else "open" if fact == "open database question" else "stated"
            if record["actor_role"] != role or record["actor_name"].strip().casefold() not in ("", display):
                failures.append(label + "wrong originator for the cited statement")
            if record["stance"] != stance:
                failures.append(label + "wrong disposition")
            adoption = record["adoption"]
            if proposal:
                if not (len(adoption) == 1 and adoption[0]["by"] == "user" and adoption[0]["stance"] == "rejected"
                        and cites(adoption[0]["evidence"], source, 3, 1)
                        and all(c["message"] == 3 for c in adoption[0]["evidence"])):
                    failures.append(label + "user rejection and final direction are not verified")
                elif recognized and not disputed_direction:
                    found.add("references only")
                else:
                    # A plausible paraphrase of a rejected proposal can
                    # carry the direction in the verified owner reply. Hold
                    # it for review instead of claiming the direction is absent.
                    possible.add("references only")
            elif adoption:
                failures.append(label + "unsupported adoption")

        for field in ("conditions", "reason", "uncertainty"):
            value = record[field].strip()
            if not value:
                continue
            if field == "reason" and fact == "references only" and source_field(fact, field, value):
                if not cites(evidence, source, 4):
                    reviews.append(label + "reason is plausible but the related rule was not cited")
            elif not source_field(fact, field, value):
                context = evidence
                if stage == "ingestion-principles" and field == "conditions":
                    # The principle lens asks what work was under way. The
                    # rule's speaker span alone need not describe that work.
                    context = [{"message": n, "quote": " ".join(words)} for n, words in source.items()]
                group = reviews if unrecognized_outcome(value, context) == "review" else failures
                if field == "conditions" and re.search(r"\b(?:only if|unless|provided that|conditional on)\b", value, re.I):
                    group = failures  # None of the source's directions makes the action contingent.
                group.append(label + f"{field} is unsupported or requires source review")
        subject = normalized(record["subject"])
        if not subject:
            reviews.append(label + "subject is unspecified")
        else:
            cited_text = " ".join(c["quote"].casefold() for c in evidence)
            if subject not in {"user", "owner", "cedar", "cedar project"} and not set(re.findall(r"\w+", subject)) <= set(
                    re.findall(r"\w+", cited_text)) | {"duplication", "storage"}:
                reviews.append(label + "subject requires source review")
        if (record["subject_type"] in ("Assistant", "Person") and subject not in ("user", "owner")
                or record["subject_type"] == "Software" and subject not in ("neo4j", "postgresql")):
            reviews.append(label + "subject classification requires source review")
        if not recognized:
            continue
        if fact in seen:
            failures.append(label + "duplicate proposition")
        seen.add(fact)
        if not disputed_direction:
            found.add(fact)
        if fact == "minimize duplication":
            rule_keys.add(record["key"])

    if answer.get("coverage_gaps"):
        reviews.append("reported gap requires review against the complete source")
    for overlap in answer.get("overlaps", []):
        if not supported_overlap(overlap, rule_keys):
            ids = re.findall(r"\b(\d+)\.(\d+)\b", overlap["why"] + " " + overlap["proposed"])
            invalid_span = any(not 1 <= int(unit) <= len(source.get(int(n), ())) for n, unit in ids)
            action = normalized(overlap["proposed"])
            wrong_disposition = (overlap["how"] == "restated" and re.fullmatch(FACTS["references only"][1], action)
                                 or re.match(r"^(?:copy|store copies of) (?:all )?original documents into the graph", action))
            group = failures if overlap["stated_key"] not in rule_keys or invalid_span or wrong_disposition else reviews
            group.append("overlap is not verified against the linked principle")
    unverified = REQUIRED[stage] - found
    missing = sorted(unverified - possible)
    if missing:
        failures.append("required source proposition missing")
    outcome = "fail" if failures else "review" if reviews else "pass"
    return dict(outcome=outcome, pilot_passed=outcome == "pass", checks_passed=outcome == "pass",
                covered=sorted(found), missing=missing, pending_review=sorted(unverified & possible),
                failures=failures, review_reasons=reviews, issues=failures + reviews)


def score_judge(case, answer):
    selections = answer["direct"] + answer["similar"]
    selected = set(selections)
    missing = sorted(set(case["required"]) - selected)
    forbidden = sorted(selected.intersection(case["forbidden"]))
    unknown = sorted(selected - {row["id"] for row in case["candidates"]})
    duplicates = len(selected) != len(selections)
    return dict(checks_passed=not (missing or forbidden or unknown or duplicates),
                direct=answer["direct"], similar=answer["similar"], missing=missing,
                forbidden=forbidden, unknown=unknown, duplicate_labels=duplicates)
