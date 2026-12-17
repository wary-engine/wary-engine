"""What a Person string is: one name, a list of names, or a description of someone (person-name-1).

Every writer that makes a Person node asks this module one question first, so they agree on it:

  kind(name)    'owner' | 'address' | 'name' | 'list' | 'descriptor'
  people(name)  a list split into its names, each as written ("Alice Morgan, Bob Chen and Carol Diaz" ->
                three); a name or a description comes back alone. "Last, First" stays one name.
  is_list(name) more than one person named together: the one list test shared_read imports
  shareable(n)  a Person that may be one node across conversations: the owner, an address, or a proper name
  relation(n)   "User's wife" -> ('wife', True): a description by relation to the owner, and whether that relation
                is one person (wife) or may be several (son)

Only a shareable name is keyed across conversations (records.entity_key). A description stays the conversation's own
node, where conversation-level disambiguation can resolve it, so "candidate" in a February chat and "candidate" in
an August chat are two people, and a description never absorbs a real person through first-name or fullest-name rules.

Cases: non-person candidates ("Alice and Bob", "System Agent's claim that all tests were fixed", "the new person").

No model, no graph. Pure functions."""
from __future__ import annotations

import re

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

ADDRESS = re.compile(r"^[\w.+'-]+@[\w-]+(?:\.[\w-]+)+$")

# Words that open or join a phrase, never a person's name. Lower-case whole words only, so "Al", "Le", "Di" and "Van"
# in a capitalized name are untouched.
FUNCTION_WORDS = frozenset(
    'a an the this that these those his her their its our my your of for about as on at in into with from to by who '
    'whom whose which what when where while alongside after before over under than like is was were be being been '
    'taking asking giving making using adding hiring copying not no'.split())
OPENERS = frozenset('the a an this that these those his her their our my your'.split())
# Lower-case words allowed inside a name: particles and generational suffixes.
PARTICLES = frozenset('van von der den de del della di da du la le bin ibn al el st jr sr ii iii iv'.split())
# A head word that makes the string a role, not a name. Applied to the last word when it is written lower case or
# the string is one word, so "Sam Pastor" and "Pat Miller" stay names while "Northside Center pastor",
# "Data Engineer candidate" and "Medic" do not.
ROLE_WORDS = frozenset("""
    agent agents analyst analysts associate associates author authors boss buyer candidate candidates child children
    colleague colleagues coworker coworkers developer developers director editor employee employees engineer engineers
    entrepreneurs family finalist finalists founder founders friend friends guy guys hire hires implementer interpreter
    interviewer interviewers kid kids lead leads man matron medic men neighbor neighbors neighbour neighbours panelist
    panelists pastor pm principal prospect prospects ras recipient recipients report reports respondent respondents
    reviewer reviewers seller staff superiors team user users wife woman women worker workers husband son daughter
    mother father mom dad brother sister uncle aunt cousin parent parents admin helpdesk
    legal library marketing finance accounting operations hr cyber desktop security infrastructure devops support sales
    """.split())
# Words never a surname, whatever their case: a capitalized "Analytics Team" or "Group Leads" is still a group.
NEVER_SURNAME = frozenset('team group leads candidates founders respondent respondents users staff panelists '
                          'interviewers children kids kid family account ras'.split())
# Relations to the owner that name one person ("User's wife"); any other relation ("User's son") may be several.
ONE_PERSON_RELATIONS = frozenset('wife husband mother father mom dad mother-in-law father-in-law'.split())
FAMILY_RELATIONS = ONE_PERSON_RELATIONS | frozenset(
    'son daughter brother sister uncle aunt cousin sister-in-law brother-in-law boss manager pastor'.split())

POSSESSIVE = re.compile(r"(?:'s|’s|s'|s’)(?=\s|$)", re.IGNORECASE)
INITIAL_NAME = re.compile(r"[A-Z][\w'’-]+ [A-Z]\.?")  # "Alex M.", "Jordan P"
LIST_JOINERS = re.compile(r'\s*;\s*|\s+(?:and|&|or|w/|\+)\s+|\s*&\s*', re.IGNORECASE)


def clean(name: str) -> str:
    """Whitespace collapsed, a parenthesized directory title dropped (records.canonical_name does the same)."""
    return ' '.join(re.sub(r'\([^)]*\)', ' ', name or '').split()).strip(' ,;')


def is_owner(name: str) -> bool:
    cleaned = clean(name)
    if owner.is_owner_name(cleaned):
        return True
    parts = [p.strip() for p in cleaned.split(',')]
    if not any(c.isdigit() for c in cleaned) and inversion(parts):
        return owner.is_owner_name(f'{parts[1]} {parts[0]}')
    return False


def __getattr__(name: str):
    if name == 'OWNER_NAMES':
        return owner.owner_aliases()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def name_like(part: str) -> bool:
    """Shaped like one person's name: at most four words of letters, no phrase or function words, no possessive or
    digit, and not a role. Case is not the test: names may be typed in lower case ("jordan", "alex", "dana
    fitzger"), matching full names across forms. A test of shape, not of who it is."""
    part = clean(part)
    if not part:
        return False
    if is_owner(part) or ADDRESS.match(part):
        return True
    words = part.split()
    if len(words) > 4 or any(ch.isdigit() for ch in part) or POSSESSIVE.search(part):
        return False
    if words[0].lower() in OPENERS:
        return False
    # A name typed in lower case is lower case throughout ("dana fitzger"); "modern Chinese" is a phrase.
    if words[0][:1].islower() and words[0].lower() not in PARTICLES and any(w[:1].isupper() for w in words[1:]):
        return False
    # Letters only, with the hyphens, apostrophes and initials' periods real names carry ("Miller-Jones", "O'Brien").
    if not all(re.fullmatch(r"[^\W\d_][^\W\d_'’.-]*\.?|[^\W\d_]+(?:['’-][^\W\d_]+)+\.?", w) for w in words):
        return False
    # "Pat CC’ing Sam": an apostrophe before a lower-case ending is a verb, not O'Brien.
    if any(re.search(r"['’][a-z]{2,}", w) for w in words):
        return False
    # A mailbox or product, not a person: "DataEngineering", "AcmeAI", "appPortal" ("IT_Applications" fails above).
    if len(words) == 1 and re.search(r'[a-z][A-Z]', part):
        return False
    lowered = [w.lower().strip('.,') for w in words]
    if any(w in FUNCTION_WORDS for w in lowered):
        return False
    if any(w in NEVER_SURNAME for w in lowered):
        return False
    # A role word written in lower case anywhere ("junior staff", "Data Engineer candidate"), or a lone role word
    # in any case ("Medic", "PM"), is a description; a capitalized last word may be a surname ("Sam Pastor").
    if any(w in ROLE_WORDS and orig[:1].islower() for w, orig in zip(lowered, words)):
        return False
    if len(words) == 1 and lowered[0] in ROLE_WORDS:
        return False
    return True


def inversion(parts: list[str]) -> bool:
    """"Morgan, Taylor" / "Doe, Jane": two comma parts, each at most three words, the first not itself a
    given name with an initial ("Alex M., Jordan P." is two people)."""
    return (len(parts) == 2 and all(parts) and all(len(p.split()) <= 3 for p in parts)
            and not any(INITIAL_NAME.fullmatch(p.strip()) for p in parts)
            and not any(LIST_JOINERS.search(p) for p in parts))


def people(name: str) -> list[str]:
    """The names a Person string holds, in order, as written (canonical_name is the caller's). One name, an address, a
    description, or a list whose parts are not all names comes back as [name] unchanged."""
    text = clean(name)
    if not text:
        return []
    # "Alex M. Jordan P.": given names with initials and no separator at all.
    initials = INITIAL_NAME.findall(text)
    if len(initials) >= 2 and re.fullmatch(r'(?:' + INITIAL_NAME.pattern + r'\.?\s*)+', text):
        return [x.strip() for x in initials]
    commas = [p.strip() for p in text.split(',')]
    if len(commas) == 2 and inversion(commas):
        return [text]
    parts = []
    for chunk in commas:
        chunk = re.sub(r'^(?:and|&|or)\s+', '', chunk, flags=re.IGNORECASE)  # Oxford comma: "..., and Lena"
        parts += [p for p in LIST_JOINERS.split(chunk) if p and p.strip()]
    parts = [p.strip() for p in parts]
    if len(parts) < 2 or not all(name_like(p) for p in parts):
        return [text]
    return parts


def is_list(name: str) -> bool:
    """More than one person named together ("Alice and Bob", "Jordan or Casey", "Taylor Vance, Robin, Pat Miller").
    "Chen, Alex" is one person; "Baker & Sterling" is a list here, so a firm's name must not reach a
    Person writer without its address (emails keep a party with an address whole)."""
    return len(people(name)) > 1


def relation(name: str) -> tuple[str, bool] | None:
    """("wife", True) for "<owner>'s wife": a description by relation to the owner, and whether the relation is
    one person. Plural or non-family possessives ("User's children", "User's planning approach") are None."""
    terms = []
    for candidate in (owner.owner_name(), *owner.owner_aliases()):
        for token in (candidate, *(candidate.split()[:1])):
            term = token.strip()
            if term and '@' not in term and len(term) >= 2:
                terms.append(term)
    if not terms:
        return None
    alts = '|'.join(re.escape(t) for t in sorted(set(terms), key=len, reverse=True))
    m = re.fullmatch(rf"(?:{alts})(?:'s|’s)\s+([a-z-]+)", clean(name), flags=re.IGNORECASE)
    if not m or m.group(1).lower() not in FAMILY_RELATIONS:
        return None
    rel = m.group(1).lower()
    return rel, rel in ONE_PERSON_RELATIONS


def kind(name: str) -> str:
    text = clean(name)
    if is_owner(text):
        return 'owner'
    if ADDRESS.match(text):
        return 'address'
    if is_list(text):
        return 'list'
    return 'name' if name_like(text) else 'descriptor'


def shareable(name: str) -> bool:
    """A Person string that may be one node across conversations."""
    return kind(name) in ('owner', 'address', 'name')


def joined(names: list[str]) -> str:
    """The delimited form a list is stored under when a writer must keep it whole."""
    return '; '.join(names)


# Things: named software, files and assistants share one node across chats when thing_shareable holds; a generic or
# descriptive one ("Assistant", "you", "email", "the draft", "PRD", "Picture of a person holding an umbrella") stays
# its chat's own, for the reason "candidate" does.
THING_LABELS = ('Software', 'Artifact', 'Assistant', 'Device', 'Service', 'Possession')
GENERIC_THINGS = frozenset("""
    assistant ai you model chatbot bot agent llm tool app plugin extension skill script code program
    email e-mail draft reply response message memo note notes document doc docs file files report summary transcript
    prompt template spreadsheet table list plan prd spec readme config screenshot image picture photo chart slide
    slides deck page link post article thread chat conversation output result results version
    device hardware service possession item thing phone laptop computer desktop machine server router modem
    cable battery charger camera monitor screen keyboard mouse speaker headphone headphones car vehicle truck
    bike bicycle watch jacket coat shirt shoe shoes bag backpack box kit toolset appliance internet utility
    """.split())
GENERIC_PHRASES = frozenset(('conversation assistant', 'conversation_assistant', 'ai assistant', 'another ai',
                             'the assistant', 'this chat', 'ai model', 'language model', 'ai agent', 'ai agents',
                             'ai tool', 'ai tools', 'coding agent'))
WRITTEN_KINDS = frozenset('email draft reply message memo note document doc file report screenshot picture image '
                          'photo response post update packet set summary plan list table chart slides deck script '
                          'prompt template handoff brief manifest bundle'.split())


def thing_shareable(label: str, name: str) -> bool:
    """A Software, Artifact or Assistant name that may be one node across conversations: a name ("Graphiti",
    "AGENTS.md", "Claude", "code-review", "GitHub plugin"), not a kind of thing or a description of one."""
    raw_lower = ' '.join((name or '').split()).lower()
    text = clean(name)
    lowered = text.lower()
    words = lowered.replace('_', ' ').split()
    owner_prefixes = tuple(f'text {alias} shared' for alias in dict.fromkeys((owner.owner_name().lower(), *owner.owner_aliases())) if alias)
    blocked_prefixes = ('text user shared', 'text the user shared', 'shared text (author', *owner_prefixes)
    if (not words or lowered in GENERIC_PHRASES or lowered == 'shared text'
            or lowered.startswith(blocked_prefixes) or raw_lower.startswith(blocked_prefixes)):
        return False
    single = words[0].strip('.,/')
    if len(words) == 1 and (single in GENERIC_THINGS or (single.endswith('s') and single[:-1] in GENERIC_THINGS)):
        return False
    if words[0] in OPENERS or words[0] in ('another', 'some', 'any', 'every', 'each', 'one', 'two') \
            or POSSESSIVE.search(text):
        return False
    # "Picture of a person holding ...": a description, not a title, once it runs long with phrase words in it.
    # A title capitalizes its content words ("Distributed Systems: The Orchestration Layer"); a description doesn't.
    content = [w for w in text.split() if w.lower() not in FUNCTION_WORDS and w[:1].isalpha()]
    titled = content and all(w[:1].isupper() for w in content)
    if len(words) > 4 and any(w in FUNCTION_WORDS for w in words) and not titled:
        return False
    # "Team newsletter", "Alex's draft": a written thing named by its kind is that chat's.
    if label == 'Artifact' and len(words) <= 3 and words[-1] in WRITTEN_KINDS:
        return False
    return True


# Generic assistant references stay scoped to the chat rather than creating one shared AI entity.
SELF_ASSISTANT = frozenset(('assistant', 'the assistant', 'this assistant', 'conversation assistant',
                            'conversation_assistant', 'the conversation assistant', 'you'))
GENERAL_AI = frozenset(('ai', 'the ai'))


def assistant_alias(name: str) -> str | None:
    """'self' for a name that means this chat's assistant ("Assistant", "you"), 'general' for "AI" (the chat's assistant
    when it acts, AI as a subject otherwise), None for anything else, "another AI" included."""
    text = clean(name).lower()
    if text in SELF_ASSISTANT:
        return 'self'
    if text in GENERAL_AI:
        return 'general'
    return None
