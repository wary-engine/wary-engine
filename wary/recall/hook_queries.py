"""Build turn queries and identify evidence already held in standing files."""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys
from urllib.parse import unquote

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner


def _facade_namespace():
    """Look up the matching import mode without importing the facade back."""
    name = f'{__package__}.context_assembly' if __package__ else 'context_assembly'
    facade = sys.modules.get(name)
    return vars(facade) if facade is not None else {}


def _override(name, default):
    """Existing callers set turn switches and replace callables on context_assembly."""
    return _facade_namespace().get(name, default)


SEARCHES = 2          # ordinary turn search budget
ANNOTATION_SEARCHES = 4  # separate reply/quote searches for multi-annotation turns


QUERY_CHARACTERS = 500  # search_claims' own input limit
MENTION_CHARS = 2000    # bounded prose sent to resolve_mentions after stripping code/JSON pastes
_FENCE_CLOSED = re.compile(r'```[\s\S]*?```')
_FENCE_OPEN = re.compile(r'```[\s\S]*$')
_XML_TAG = re.compile(r'</?[A-Za-z][A-Za-z0-9_:-]*(?:\s+[^<>]*)?>')
_JSON_LINE = re.compile(r'^\s*(?:"[^"\n]+"\s*:|[\{\}\[\]],?\s*$)')
# Task-shaped search text: reduces markdown links to labels and Windows paths to leaf segments in search queries
# while keeping the full prompt for the judge. Long prompts search opening and closing of the user's own words;
# annotated prompts search each annotation separately.
TASK_QUERIES = True
# Task context: short follow-up prompts are paired with recent non-event user turns (at least half a query long)
# and the closing of the assistant turn being answered so short confirmations retain subject context.
TASK_CONTEXT = True
# Project scope: when enabled with a resolved project, scopes the first search to that project's records while
# running the second unscoped across the group.
PROJECT_SCOPE = False


# Wide search: optionally runs additional per-turn searches over recent conversation turns before judging.
WIDE_SEARCH = False
WIDE_TURNS = 4        # recent user turns searched individually when wide search is active
WIDE_TURN_FLOOR = 40  # minimum turn length included in wide search
WIDE_CANDIDATES = 60  # candidate pool cap when wide search is active

# Deterministic short-confirmation quiet pre-gate: short-circuits trivial ack/go-ahead/choice turns
# before query planning, MCP socket open, or judge inference; strictly fail-open on any substantive content.
QUIET_CONFIRMATION_PREGATE = True
QUIET_CONFIRMATION_MAX_CHARS = 48

_QUIET_PUNCT_ONLY = re.compile(r'^[?!.,;:\-\u2013\u2014\u2026\s]+$')
_QUIET_FORBIDDEN = re.compile(r'[@/\\$`<>\[\]{}()"=*_|~:;]|\w\.\w')
_QUIET_LEAD_IN = (
    r'(?:yes|yeah|yep|yup|ya|ok|okay|sure|great|nice|cool|awesome|perfect|'
    r'right|alright|all right|good|fine|nope|no|nah)'
)
_QUIET_CHOICE = (
    r'(?:option\s+#?(?:[a-d]|[1-9])|#[1-9]|[1-9]|'
    r'(?:option\s+)?(?:[a-d]|#?[1-9])\s+sounds\s+(?:better|good|great)|'
    r'(?:go|run|stick)\s+with\s+(?:option\s+)?(?:[a-d]|#?[1-9]))'
)
_QUIET_POLITE_GO_QUESTION = r'can\s+you\s+run\s+with\s+it'
_QUIET_CORE = (
    r'(?:'
    r'go(?:\s+ahead|\s+for\s+it)?|'
    r'(?:(?:you\s+can|let\'?s)\s+)?run\s+with\s+it|'
    r'(?:please\s+)?(?:proceed|continue)|'
    r'keep\s+(?:going|it\s+rolling)|'
    r'approved(?:\s+as[\s-]is)?|'
    r'lgtm|ge|good\s+enough|'
    r'(?:looks|sounds)\s+(?:good|great)(?:\s+to\s+me)?|'
    r'(?:that\s+)?(?:works(?:\s+for\s+me)?|makes\s+sense)|'
    r'fair\s+enough|got\s+it|gotcha|'
    r'thank\s+you|thanks|thx|'
    r'done|all\s+(?:set|good)|'
    r'(?:i\'?m\s+)?(?:signed\s+in|logged\s+in|ready)|'
    r'sent|'
    r'ship\s+it|send\s+it|do\s+it|please\s+do(?:\s+it)?|try\s+it|'
    r'no\s+(?:thanks|thank\s+you)|'
    r'never\s?mind|'
    r'let\'?s\s+(?:go|do\s+it|roll)|'
    + _QUIET_CHOICE +
    r')'
)
_QUIET_TAIL = r'(?:please|thanks|thank\s+you|thx)'
_QUIET_SEP = r'(?:\s*[,\-\u2013\u2014.!…]+\s*|\s+)'
_QUIET_STATEMENT_END = r'[!.,\-\u2013\u2014\u2026\s]*'
_QUIET_QUESTION_END = r'[?!.,\-\u2013\u2014\u2026\s]*'
_QUIET_CONFIRMATION_RE = re.compile(
    rf'^(?:'
    rf'(?:{_QUIET_LEAD_IN}{_QUIET_SEP})?{_QUIET_POLITE_GO_QUESTION}'
    rf'(?:{_QUIET_SEP}{_QUIET_TAIL})?{_QUIET_QUESTION_END}'
    rf'|'
    rf'(?:{_QUIET_LEAD_IN}(?:{_QUIET_SEP}{_QUIET_CORE})?|{_QUIET_CORE})'
    rf'(?:{_QUIET_SEP}{_QUIET_TAIL})?{_QUIET_STATEMENT_END}'
    rf')$',
    re.IGNORECASE,
)


def _quiet_pregate_enabled() -> bool:
    raw_env = owner.env('HOOK_QUIET_PREGATE')
    if raw_env is not None and raw_env.strip().lower() in ('0', 'false', 'off', 'no'):
        return False
    if not QUIET_CONFIRMATION_PREGATE:
        return False
    return bool(_override('QUIET_CONFIRMATION_PREGATE', QUIET_CONFIRMATION_PREGATE))


def is_quiet_confirmation(prompt: str) -> bool:
    """True only for trivial short confirmations, acknowledgements, or bare choice selectors.

    Strictly fail-open (returns False) on annotated prompts, mentions, URLs, paths, slash/dollar
    skills, backticks, open/continuation questions, prompts over 48 chars, or any word outside the
    bounded closed confirmation grammar.
    """
    if not isinstance(prompt, str) or not _quiet_pregate_enabled():
        return False
    if parser_sections(prompt) is not None:
        return False
    stripped = prompt.strip()
    if not stripped:
        return True
    if len(stripped) > QUIET_CONFIRMATION_MAX_CHARS:
        return False
    if _QUIET_FORBIDDEN.search(stripped):
        return False
    if _QUIET_PUNCT_ONLY.fullmatch(stripped):
        return True
    normalized = stripped.replace('’', "'").replace('‘', "'")
    normalized = re.sub(r'\s+', ' ', normalized)
    return bool(_QUIET_CONFIRMATION_RE.fullmatch(normalized))


def _turn_pattern() -> re.Pattern[str]:
    return re.compile(rf'(?:\A|\n\n)({owner.owner_names_pattern()}|Assistant): ')


TURN = _turn_pattern()
LINK = re.compile(r'\[([^\]\n]+)\]\(<[^>\n]*>\)|\[([^\]\n]+)\]\([^)\s]*(?:\s+"[^"\n]*")?\)')
WINDOWS_FOLDERS = re.compile(
    r"""(?:\b[A-Za-z]:|~)\\+(?:[^\\\n"'`<>|*?:]+\\+)*"""
    r"""|(?<![A-Za-z0-9_:/])(?:[A-Za-z]:|/[A-Za-z]:|~)/+(?:(?i:Users)/+[^\\/\r\n\x60"'<>()[\],;|*?:]+(?<!\s)/+)?(?:[^\s\\/\x60"'<>()[\],;|*?:]+/+)*"""
)
_SVG_BLOCK = re.compile(r'<svg\b[\s\S]*?(?:</svg>|$)', re.IGNORECASE)
_MARKED_LOCATION = re.compile(r"""\x60[^\x60\n]*\x60|"[^"\n]*"|'[^'\n]*'|<[^<>\n]*>|(?<=\])\([^()<>\n]*\)""")
_PATH_START = re.compile(r'^(?:[A-Za-z]:[\\/]|~[\\/]|\\\\|[\w.-]+[\\/])')
# In bare prose, cross whitespace only inside a Windows user-profile component.
# Other space-containing paths are unambiguous when enclosed in quotes or markup.
_BARE_FOLDERS = re.compile(
    r"""(?:(?:\b[A-Za-z]:|~)[\\/]+|\\\\)(?:(?i:Users)[\\/]+[^\\/\r\n\x60"'<>()[\],;|*?:]+(?<!\s)[\\/]+)?"""
    r"""(?:[^\s\\/\x60"'<>()[\],;|*?:]+[\\/]+)*"""
)
_MENTION_URI = re.compile(r"""\b[A-Za-z][A-Za-z0-9+.-]*://[^\s<>"'\x60\[\]()]*""")
_SEARCH_URI = re.compile(
    r"""<\s*[A-Za-z][A-Za-z0-9+.-]*://[^\s<>"'\x60\[\]()]*\s*>|\b[A-Za-z][A-Za-z0-9+.-]*://[^\s<>"'\x60\[\]()]*"""
)
_ANTIGRAVITY_QUOTE_HEADER = re.compile(
    r'(?m)^[ \t]*@\[(?:Quote(?:\s*#?:?\s*\d+)?|ITEM)\]\s+is\s+a\s+\[[^\]]+\]:?[ \t]*\r?$',
    re.IGNORECASE,
)
_ANTIGRAVITY_MENTION = re.compile(r'@\[(?:Quote(?:\s*#?:?\s*\d+)?|ITEM)\]', re.IGNORECASE)
_ANTIGRAVITY_SKILL_BLOCK = re.compile(r'<SKILL>[\s\S]*?</SKILL>', re.IGNORECASE)
_ANTIGRAVITY_SLASH_HEADER = re.compile(r'(?im)^[ \t]*\S+\s+is\s+a\s+\[Slash Command\]:?[ \t]*(?:\r?\n|$)')
_ANTIGRAVITY_CONVERSATION_HEADER = re.compile(
    r'(?im)^[ \t]*@\[conversation:[^\]]+\]\s+is\s+a\s+\[Conversation\]:?[ \t]*(?:\r?\n|$)'
)
_ANTIGRAVITY_CONVERSATION_ID = re.compile(
    r'(?im)^[ \t]*Conversation ID:\s*[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?:,\s*Title:[^\r\n]*)?[ \t]*(?:\r?\n|$)'
)
_ANTIGRAVITY_CONVERSATION_INLINE = re.compile(
    r'@\[conversation:(?:"([^"\]]+)"|\'([^\'\]]+)\'|([^\]]+))\]',
    re.IGNORECASE,
)
_POSIX_TOP_DIRS = frozenset({
    'etc', 'tmp', 'var', 'dev', 'usr', 'bin', 'opt', 'lib', 'srv', 'mnt', 'run', 'sys', 'proc',
    'home', 'root', 'boot', 'sbin',
})
_COMMAND_SUBJECT_WORDS = frozenset({
    'about', 'regarding', 'concerning', 'fix', 'fixing', 'update', 'updating', 'edit', 'editing',
    'debug', 'debugging', 'wire', 'wiring', 'modify', 'change', 'inspect', 'audit', 'review',
    'improve', 'remove', 'delete', 'rename', 'refactor', 'test', 'testing', 'check', 'skill',
    'command', 'slash', 'for', 'of', 'on', 'in', 'the', 'why', 'does', 'is', 'to', 'from', 'at',
    'into', 'under', 'get', 'post', 'put', 'patch', 'head', 'options',
})
_COMMAND_FOLLOWING_VERBS = frozenset({
    'is', 'was', 'are', 'were', 'fails', 'failed', 'failing', 'breaks', 'broken', 'matched',
    'pollutes', 'does', 'doesn', 'did', 'didn', 'keeps',
})
_COMMAND_TOKEN = re.compile(r'(?:(?<=^)|(?<=[\s]))([/$][a-z][a-z0-9_-]{2,})(?=$|[\s,;!?]|[:.](?!\w))')
# Catch glued slash-skill invocations with no preceding space (e.g. 'more/wary-traverse'),
# without touching file paths that have a trailing path separator or file extension.
_GLUED_WARY_SKILL_TOKEN = re.compile(r'(?<=[A-Za-z])(/wary-[a-z0-9_-]+)(?=$|[\s,;!?]|[:.](?!\w))')
_BARE_UUID = re.compile(
    r'(?:\s*:\s*)?\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b',
    re.IGNORECASE,
)


def _strip_antigravity_mentions(text: str) -> str:
    cleaned = _ANTIGRAVITY_SKILL_BLOCK.sub(' ', text)
    cleaned = _ANTIGRAVITY_SLASH_HEADER.sub('', cleaned)
    cleaned = _ANTIGRAVITY_CONVERSATION_HEADER.sub('', cleaned)
    cleaned = _ANTIGRAVITY_CONVERSATION_ID.sub('', cleaned)
    cleaned = _ANTIGRAVITY_CONVERSATION_INLINE.sub(
        lambda m: (m.group(1) or m.group(2) or m.group(3) or '').strip(),
        cleaned,
    )
    if _ANTIGRAVITY_MENTION.search(cleaned):
        cleaned = _ANTIGRAVITY_QUOTE_HEADER.sub('', cleaned)
        cleaned = _ANTIGRAVITY_MENTION.sub(' ', cleaned)
    cleaned = re.sub(r'[ \t]+\r?\n', '\n', re.sub(r'[ \t]{2,}', ' ', cleaned))
    return re.sub(r'\n{3,}', '\n\n', cleaned)


def _strip_command_invocations(text: str) -> str:
    """Remove routing slash-command and $skill invocation tokens while preserving subject references and paths."""
    if '/' not in text and '$' not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token[0] == '/' and token[1:] in _POSIX_TOP_DIRS:
            return match.group(0)
        prefix = text[:match.start()].rstrip(' \t')
        word_match = re.search(r'(?:^|[\s([{"\'])([A-Za-z]+)$', prefix)
        if word_match and word_match.group(1).casefold() in _COMMAND_SUBJECT_WORDS:
            return match.group(0)
        suffix = text[match.end():].lstrip(' \t')
        next_match = re.match(r"([A-Za-z]+)(?:['’][a-z]+)?\b", suffix)
        if next_match and next_match.group(1).casefold() in _COMMAND_FOLLOWING_VERBS:
            return match.group(0)
        return ''

    cleaned = _COMMAND_TOKEN.sub(_replace, text)
    cleaned = _GLUED_WARY_SKILL_TOKEN.sub(' ', cleaned)
    cleaned = re.sub(r'[ \t]{2,}', ' ', cleaned)
    cleaned = re.sub(r'(?m)^[ \t]+|[ \t]+$', '', cleaned)
    return cleaned


def _strip_bare_uuids(text: str) -> str:
    """Remove standalone RFC-4122 UUIDs (and a dangling leading colon) in ambient mode."""
    if '-' not in text:
        return text
    cleaned = _BARE_UUID.sub(' ', text)
    cleaned = re.sub(r'[ \t]{2,}', ' ', cleaned)
    cleaned = re.sub(r'(?m)^[ \t]+|[ \t]+$', '', cleaned)
    return cleaned


def _uri_leaf(match: re.Match[str]) -> str:
    address = re.split(r'[?#]', match.group(), maxsplit=1)[0]
    path = address.partition('://')[2].partition('/')[2]
    return unquote(path.rstrip('/').rsplit('/', 1)[-1])


def _marked_path_leaf(match: re.Match[str]) -> str:
    span = match.group()
    path = span[1:-1]
    if not _PATH_START.match(path):
        return span
    return span[0] + re.split(r'[\\/]', path.rstrip('/\\'))[-1] + span[-1]


SELECTED = 'Selected earlier assistant text for annotation '  # the parser's label for quoted assistant text
# The parser's section labels, each on a line of its own (wary.hooks.wary_prompt.annotation_parts).
PARSER_LABELS = re.compile(r'^(User request|User comment for annotation \d+'
                           r'|' + SELECTED + r'\d+ \(context, not a user assertion\)):\n', re.M)


def _expand_standing_entries(entries) -> tuple[Path, ...]:
    files: list[Path] = []
    for raw in entries:
        text = str(raw or '').strip()
        if not text:
            continue
        p = Path(text).expanduser()
        if not p.is_absolute():
            p = owner.ROOT / p
        if p.is_dir():
            files.extend(sorted(p.glob('*.md')))
        else:
            files.append(p)
    return tuple(dict.fromkeys(files))


def _load_standing_files() -> tuple[Path, ...]:
    raw_env = None
    for prefix in owner.env_prefixes():
        key = f'{prefix}STANDING_FILES'
        if key in os.environ:
            raw_env = os.environ.get(key)
            break
    if raw_env is not None:
        return _expand_standing_entries(raw_env.split(os.pathsep))
    cfg = owner.load_config().get('standing_files')
    if isinstance(cfg, (list, tuple)):
        return _expand_standing_entries(cfg)
    if isinstance(cfg, str) and cfg.strip():
        return _expand_standing_entries(cfg.split(os.pathsep))
    return ()


def _tiers(who: str | None = None) -> dict[str, str]:
    name = who or owner.owner_name()
    return dict(
        stated=f'stated by {name} as general guidance, not adopted into standing rules',
        proposed=f"generalized by review from one of {name}'s cases; the generalization is not {name}'s rule",
        adopted=f"written by someone else and adopted by {name} (response below), not adopted into standing rules",
    )


_DEFAULT_STANDING_FILES: tuple[Path, ...] = _load_standing_files()
STANDING_FILES: tuple[Path, ...] = _DEFAULT_STANDING_FILES
TIERS = _tiers()
_standing = None
_standing_key = None


def _plain(text: str) -> str:
    text = text.replace('’', "'").replace('‘', "'").replace('“', '"').replace('”', '"')
    return ' '.join(re.sub(r'[*_`>#]', ' ', text).lower().split())


def standing_in(c: dict) -> str | None:
    """The governing file already holding this principle's quoted words (an excerpt of 25 or more characters)."""
    global _standing, _standing_key
    facade = _facade_namespace()
    configured = facade.get('STANDING_FILES', STANDING_FILES)
    active_files = _load_standing_files() if configured is _DEFAULT_STANDING_FILES else tuple(configured)
    standing = facade.get('_standing', _standing)
    if standing is None or facade.get('_standing_key', _standing_key) != active_files:
        home = Path.home()
        _standing = {('~/' + f.relative_to(home).as_posix() if f.is_relative_to(home / '.codex') else f.name):
                     _plain(f.read_text(encoding='utf-8', errors='replace')) for f in active_files if f.exists()}
        _standing_key = active_files
        standing = _standing
        # Older replay callers can reset or replace the cache through the facade.
        if '_standing' in facade:
            facade['_standing'] = _standing
        if '_standing_key' in facade:
            facade['_standing_key'] = _standing_key
    for e in c.get('evidence') or []:
        for part in (e.get('quote') or '').split('...'):
            part = _plain(part.strip().strip('"'))
            if len(part) >= 25:
                hit = next((name for name, text in standing.items() if part in text), None)
                if hit:
                    return hit
    return None


def clip_query(text: str) -> str:
    text = ' '.join(text.split())
    if len(text) <= QUERY_CHARACTERS:
        return text
    cut = text[:QUERY_CHARACTERS]
    return cut[:cut.rfind(' ')] if ' ' in cut else cut


def search_text(text: str, *, strip_uris: bool = True) -> str:
    """Search text: each markdown link reduced to its label, each Windows path to its last part, parser labels out.
    Strips Antigravity metadata wrappers and (when strip_uris=True) raw URI schemes, SVG markup, routing commands,
    and standalone bare UUIDs."""
    text = PARSER_LABELS.sub('', text)
    text = _strip_antigravity_mentions(text)
    if strip_uris:
        text = _SVG_BLOCK.sub(' ', text)
    text = LINK.sub(lambda m: (m.group(1) or m.group(2)).lstrip('$'), text)
    if strip_uris:
        text = _SEARCH_URI.sub(' ', text)
    text = WINDOWS_FOLDERS.sub('', text)
    if strip_uris:
        text = _strip_command_invocations(text)
        text = _strip_bare_uuids(text)
    return ' '.join(text.split())


def parser_sections(prompt: str) -> list[tuple[str, str]] | None:
    """(label, text) for each section of a prompt the annotation parser labelled; None for any other prompt."""
    labels = list(PARSER_LABELS.finditer(prompt))
    if not labels or labels[0].start() != 0:
        return None
    return [(m.group(1), prompt[m.end():labels[i + 1].start() if i + 1 < len(labels) else len(prompt)].strip())
            for i, m in enumerate(labels)]


def own_words(prompt: str) -> str:
    """User words in a labelled prompt (request and replies, in order); all of any other prompt."""
    sections = parser_sections(prompt)
    if sections is None:
        return prompt
    return '\n\n'.join(text for label, text in sections if not label.startswith(SELECTED))


def mention_text(prompt: str, limit: int | None = None, *, strip_commands: bool = True) -> str:
    """Bounded literal mentions from user prose and referenced filenames or IDs."""
    text = own_words(prompt)
    text = _FENCE_CLOSED.sub(' ', text)
    text = _FENCE_OPEN.sub(' ', text)
    text = _strip_antigravity_mentions(text)
    text = _XML_TAG.sub(' ', text)
    lines = text.splitlines()
    out, i = [], 0
    while i < len(lines):
        if _JSON_LINE.match(lines[i]):
            j, non_empty = i, 0
            while j < len(lines) and (not lines[j].strip() or _JSON_LINE.match(lines[j])):
                if lines[j].strip():
                    non_empty += 1
                j += 1
            if non_empty >= 4:
                i = j
                continue
        out.append(lines[i])
        i += 1
    cleaned = _MENTION_URI.sub(_uri_leaf, '\n'.join(out))
    cleaned = _MARKED_LOCATION.sub(_marked_path_leaf, cleaned)
    cleaned = _BARE_FOLDERS.sub('', cleaned)
    if strip_commands:
        cleaned = _strip_command_invocations(cleaned)
        cleaned = _strip_bare_uuids(cleaned)
    cleaned = cleaned.strip()
    cap = _override('MENTION_CHARS', MENTION_CHARS) if limit is None else limit
    if len(cleaned) <= cap:
        return cleaned
    cut = cleaned[:cap]
    return cut.rsplit(None, 1)[0] if ' ' in cut else cut


def search_order(prompt: str) -> str:
    """A labelled prompt with the user's words first and quoted assistant text after: search prioritizes user words
    before quoted context while the judge reads the original prompt."""
    sections = parser_sections(prompt)
    if sections is None:
        return prompt
    quoted = '\n\n'.join(text for label, text in sections if label.startswith(SELECTED))
    return own_words(prompt) + ('\n\n' + quoted if quoted else '')


def annotation_queries(prompt: str, *, strip_uris: bool = True) -> list[str] | None:
    """For a labelled prompt, one search per annotation: the user's reply, then the quote it answers (each reply follows
    its quote; the search reads the reply words first). A separate request gets its own search first. More parts than
    the turn budget: the rest share the last search, their replies before their quotes. None for any other prompt."""
    sections = parser_sections(prompt)
    if sections is None:
        return None
    request, notes = '', {}
    for label, text in sections:
        if label == 'User request':
            request = text
            continue
        n = re.search(r'annotation (\d+)', label).group(1)
        notes.setdefault(n, {'reply': '', 'quote': ''})['quote' if label.startswith(SELECTED) else 'reply'] = text
    parts = ([request] if request else []) + [f"{n['reply']}\n\n{n['quote']}" for n in notes.values()]
    budget = ANNOTATION_SEARCHES if len(notes) > 2 else SEARCHES
    if len(parts) > budget:
        rest = list(notes.values())[budget - 1 - bool(request):]
        parts = parts[:budget - 1] + ['\n\n'.join([n['reply'] for n in rest] + [n['quote'] for n in rest])]
    found = []
    for part in parts:
        q = clip_query(search_text(part, strip_uris=strip_uris))
        if q and q not in found:
            found.append(q)
    return found[:budget]


def pairs_previous(prompt: str) -> bool:
    """Whether the second search can include the previous prompt."""
    return (not _leading_question(search_text(prompt)) and
            (not _override('TASK_QUERIES', TASK_QUERIES) or (parser_sections(prompt) is None and not long_prompt(prompt))))


def long_prompt(prompt: str, *, strip_uris: bool = True) -> bool:
    """With TASK_QUERIES on, a prompt whose own words need more than one query."""
    return _override('TASK_QUERIES', TASK_QUERIES) and len(search_text(own_words(prompt), strip_uris=strip_uris)) > QUERY_CHARACTERS


def closing_query(text: str) -> str:
    """The last QUERY_CHARACTERS of text, starting at a word."""
    start = len(text) - QUERY_CHARACTERS
    if start > 0 and text[start - 1] != ' ':
        space = text.find(' ', start)
        start = space + 1 if space >= 0 else start
    return text[start:]


SUBSTANTIVE_TURN_CHARS = 40
SUBSTANTIVE_TURN_TOKENS = 4
_GENERIC_WORKSPACE_TOKENS = frozenset({
    'users', 'user', 'home', 'documents', 'document', 'development', 'dev', 'desktop', 'downloads',
    'temp', 'tmp', 'code', 'repo', 'repos', 'project', 'projects', 'workspace', 'workspaces', 'work',
    'src', 'app', 'apps', 'data', 'config', 'configuration', 'configs', 'settings', 'setup', 'engine',
    'system', 'tool', 'tools', 'list', 'build', 'test', 'tests', 'file', 'files', 'doc', 'docs',
    'folder', 'dir', 'local', 'main', 'master', 'prod', 'stage', 'staging', 'backup', 'backups',
})
_CAMEL_SPLIT = re.compile(r'[A-Z]+(?=[A-Z][a-z]|\d|\b)|[A-Z]?[a-z]+|\d+')


def workspace_tokens(cwd: str | None) -> frozenset[str]:
    """Distinctive lowercase tokens from the workspace directory leaf (e.g. 'laptop Configuration' -> {'laptop'})."""
    if not cwd or not isinstance(cwd, str):
        return frozenset()
    leaf = re.split(r'[\\/]', cwd.strip().rstrip('/\\'))[-1]
    if not leaf:
        return frozenset()
    tokens: set[str] = set()
    for word in re.findall(r'[A-Za-z0-9]+', leaf):
        low = word.casefold()
        if len(low) >= 3 and low not in _GENERIC_WORKSPACE_TOKENS:
            tokens.add(low)
        for part in _CAMEL_SPLIT.findall(word):
            plow = part.casefold()
            if len(plow) >= 3 and plow not in _GENERIC_WORKSPACE_TOKENS:
                tokens.add(plow)
    return frozenset(tokens)


def conversation_turns(conversation: str) -> list[tuple[str, str]]:
    """(speaker, text), oldest first, from conversation text (wary/hooks/wary_prompt.py conversation_text)."""
    parts = _turn_pattern().split(conversation)
    turns = [(parts[i], parts[i + 1].strip()) for i in range(1, len(parts) - 1, 2)]
    if not turns and parts and parts[0].strip():
        # A long assistant reply truncated before its leading speaker label still carries the active topic.
        return [('Assistant', parts[0].strip())]
    return turns


def opening(text: str, limit: int) -> str:
    """The first limit characters of text, ending at a word."""
    if limit <= 0 or len(text) <= limit:
        return text if limit > 0 else ''
    cut = text[:limit]
    return cut[:cut.rfind(' ')] if ' ' in cut else cut


def closing(text: str, limit: int) -> str:
    """The last limit characters of text, starting at a word."""
    if limit <= 0:
        return ''
    start = len(text) - limit
    if start > 0 and text[start - 1] != ' ':
        space = text.find(' ', start)
        start = space + 1 if space >= 0 else start
    return text[max(start, 0):]


def task_queries(prompt: str, conversation: str, previous: str | None = None) -> list[str]:
    """Pair the current prompt with recent user words and with the closing of the answered assistant turn."""
    turns = conversation_turns(conversation)
    room = QUERY_CHARACTERS - len(prompt) - 1
    said = []
    for who, text in reversed(turns):
        left = room - sum(len(piece) + 1 for piece in said)
        if left <= 0:
            break
        if not owner.is_owner_name(who) or text.startswith('<'):  # '<': event or relayed agent message
            continue
        words = search_text(own_words(text))
        if (len(words) < SUBSTANTIVE_TURN_CHARS
                or len(_content_tokens(words)) < SUBSTANTIVE_TURN_TOKENS
                or words == prompt or words in said):
            continue
        piece = opening(words, left)
        if piece:
            said.insert(0, piece)
    if not said and previous and room > 0 and not previous.lstrip().startswith('<'):
        # A long assistant reply (>JUDGE_CONTEXT) can evict all earlier user turns from conversation;
        # recover the immediate previous owner turn under the exact same substantive-turn threshold.
        prev_words = search_text(own_words(previous))
        if (len(prev_words) >= SUBSTANTIVE_TURN_CHARS
                and len(_content_tokens(prev_words)) >= SUBSTANTIVE_TURN_TOKENS
                and prev_words != prompt):
            piece = opening(prev_words, room)
            if piece:
                said.append(piece)
    answered = next((search_text(text) for who, text in reversed(turns) if who == 'Assistant'), '')
    found = []
    for context in (' '.join(said), closing(answered, room)):
        if not context:
            continue
        q = clip_query(f'{prompt} {context}'.strip())
        if q and q not in found:
            found.append(q)
    return found[:SEARCHES]


def _continuation_kind(prompt: str) -> str:
    """Distinguish a dependent follow-up from the same lead introducing its own topic."""
    if (not _override('TASK_CONTEXT', TASK_CONTEXT) or len(prompt) >= QUERY_CHARACTERS // 2
            or parser_sections(prompt) is not None):
        return ''
    text = prompt.strip().casefold().replace('’', "'").strip('¿?!., ')
    text = re.sub(r'^(?:(?:ok(?:ay)?|great|right|so|thanks)[,!. ]+)+', '', text)
    if re.fullmatch(r"(?:what(?:'s| is)? (?:next|now)|any other loose ends|algo más|quoi d'autre|"
                    r"please (?:proceed|continue)|go ahead|keep (?:going|it rolling))", text):
        return 'dependent'
    if re.match(r"^(?:anything else|what else)\b", text):
        if not re.search(r'\b(?:about|regarding|concerning|instead|different|unrelated|for|on|in)\b', text):
            return 'dependent'
        return 'standalone'
    if re.match(r"^(?:what(?:'s| is)? (?:next|now)|please (?:proceed|continue)|go ahead|keep (?:going|it rolling)|"
                r"algo más|quoi d'autre)\b", text):
        return 'standalone'
    return ''


def continuation_prompt(prompt: str) -> bool:
    return _continuation_kind(prompt) == 'dependent'


def continuation_query(prompt: str, conversation: str, previous: str | None = None) -> str | None:
    """Put bounded current-task context first for dependent floor-path follow-ups.

    Use only supplied conversation words. No context means ordinary retrieval; no
    match on a contextual query must not fall back to the ambiguous prompt alone.
    """
    if not continuation_prompt(prompt):
        return None
    turns = conversation_turns(conversation)
    said = ''
    answered = ''
    for who, text in reversed(turns):
        if who == 'Assistant' and not answered:
            answered = search_text(text)
        if owner.is_owner_name(who):
            said = _substantive_words(text)
            if said:
                break
            if not text.lstrip().startswith('<') and not continuation_prompt(text) and text.strip(' .!').lower() not in {'ok', 'okay', 'yes', 'thanks'}:
                return None  # A short new subject supersedes earlier unfinished work.
    if not said and previous:
        said = _substantive_words(previous)
    if not said:
        return None  # Assistant text alone cannot establish the user's task.
    current = search_text(prompt)
    room = QUERY_CHARACTERS - len(current) - 2
    task = opening(said, room // 2 if answered else room)
    if answered:
        task = ' '.join(filter(None, (task, opening(answered, room - len(task) - 1))))
    return clip_query(f'{task} {current}')


def _substantive_words(text: str) -> str:
    if text.lstrip().startswith('<'):
        return ''
    words = search_text(own_words(text))
    if len(words) < SUBSTANTIVE_TURN_CHARS or len(_content_tokens(words)) < SUBSTANTIVE_TURN_TOKENS:
        return ''
    return words


def project_queries(prompt: str, texts: list[str]) -> tuple[list[str], list[bool]] | None:
    """(searches, which are scoped to the session's project) with PROJECT_SCOPE on: the search already built for the
    turn, inside the project, then the user's words across everything."""
    if not texts or parser_sections(prompt) is not None:
        return None
    own = clip_query(search_text(prompt))
    found, scoped = [texts[0]], [True]
    if own:
        found.append(own)
        scoped.append(False)
    return found[:SEARCHES], scoped[:SEARCHES]


def widen(prompt: str, texts: list[str], conversation: str) -> list[str]:
    """WIDE_SEARCH: turn searches, user message, last WIDE_TURNS substantial user turns, and answered assistant close."""
    found, seen = list(texts), set(texts)

    def add(text: str) -> bool:
        q = clip_query(text)
        if q and q not in seen:
            found.append(q)
            seen.add(q)
            return True
        return False

    add(search_text(own_words(prompt)))
    turns, taken = conversation_turns(conversation), 0
    for who, text in reversed(turns):
        if taken == WIDE_TURNS:
            break
        if not owner.is_owner_name(who) or text.startswith('<'):
            continue
        words = search_text(own_words(text))
        if len(words) >= WIDE_TURN_FLOOR and add(words):
            taken += 1
    answered = next((search_text(text) for who, text in reversed(turns) if who == 'Assistant'), '')
    add(closing(answered, QUERY_CHARACTERS))
    return found


STANDALONE_PROMPT_CHARS = 60  # prompts at or above this length keep an uncontaminated prompt-only search first
_QUERY_STOPWORDS = frozenset({
    'the', 'and', 'for', 'that', 'this', 'with', 'from', 'have', 'has', 'had', 'was', 'were', 'are', 'did', 'does',
    'what', 'which', 'where', 'when', 'who', 'how', 'why', 'one', 'two', 'any', 'all', 'not', 'but', 'you', 'your',
    'our', 'out', 'about', 'into', 'just', 'only', 'also', 'can', 'could', 'would', 'should', 'will', 'think',
    'made', 'make', 'get', 'got', 'whether', 'some', 'there', 'here', 'then', 'than', 'them', 'they', 'their',
    'its', 'been', 'being', 'more', 'most', 'very', 'much', 'like', 'clear', 'settle', 'settled', 'decide',
    'decided', 'pick', 'picked', 'choose', 'chose', 'recommend', 'recommended', 'recommendation', 'suggest',
    'suggested', 'suggestion', 'propose', 'proposed', 'proposal', 'agent', 'assistant', 'acknowledged',
    'acknowledge', 'said', 'asked', 'told', 'remind', 'earlier', 'previous', 'prior', 'session', 'chat',
    'conversation', 'buying', 'buy', 'ordered', 'order',
})


def _content_tokens(text: str) -> set[str]:
    return {t for t in re.findall(r'[a-z0-9]{3,}', text.casefold()) if t not in _QUERY_STOPWORDS}


_QUESTION_WORD = r'(?:what|which|why|how|when|where|who)\b'
_LEADING_QUESTION = re.compile(rf'^\s*({_QUESTION_WORD}.+?)[,;]?\s+and\s+{_QUESTION_WORD}', re.I | re.S)


def _leading_question(prompt: str) -> str:
    """Keep a substantive first question in the user's own words."""
    match = _LEADING_QUESTION.match(prompt)
    if not match:
        return ''
    leading = match[1].rstrip(' ,;?')
    return clip_query(leading + '?') if len(_content_tokens(leading)) >= 2 else ''


def _is_markup_heavy(text: str) -> bool:
    """True for pasted CSS/XML/JSON/code tails where punctuation/symbols dominate prose."""
    compact = ''.join(text.split())
    if len(compact) < 40:
        return False
    symbols = sum(1 for ch in compact if not ch.isalnum())
    return (symbols / len(compact)) >= 0.25


def queries(prompt: str, previous: str | None = None, conversation: str = '', *,
            recall_requested: bool = False) -> list[str]:
    """The prompt itself, then, for follow-ups, its words paired with the previous user prompt.
    With TASK_QUERIES on, a prompt whose own words are too long for one query is searched by their opening and
    closing instead; the previous prompt contributes its own words only."""
    strip_uris = not recall_requested
    task_shaped = _override('TASK_QUERIES', TASK_QUERIES)
    if task_shaped:
        annotated = annotation_queries(prompt, strip_uris=strip_uris)
        if annotated is not None:
            return annotated
        if long_prompt(prompt, strip_uris=strip_uris):
            text = search_text(own_words(prompt), strip_uris=strip_uris)
            found = [clip_query(text)]
            last = closing_query(text)
            if (not recall_requested and _override('TASK_CONTEXT', TASK_CONTEXT)
                    and conversation and _is_markup_heavy(last)):
                paired = task_queries(opening(text, 180), conversation, previous=previous)
                for q in paired:
                    if q not in found:
                        found.append(q)
                        break
                if len(found) >= SEARCHES:
                    return found[:SEARCHES]
            return (found + ([last] if last != found[0] else []))[:SEARCHES]
        prompt = search_text(search_order(prompt), strip_uris=strip_uris)
    if focus := _leading_question(prompt):
        return list(dict.fromkeys((clip_query(prompt), focus)))[:SEARCHES]
    if _continuation_kind(prompt) == 'standalone':
        return [clip_query(prompt)]
    if task_shaped:
        if _override('TASK_CONTEXT', TASK_CONTEXT) and conversation and prompt.strip() and len(prompt) < QUERY_CHARACTERS // 2:
            paired = task_queries(prompt, conversation, previous=previous)
            if recall_requested:
                own = clip_query(prompt)
                found = [own] if own else []
                prompt_tokens = _content_tokens(prompt)
                for q in paired:
                    suffix = q[len(prompt):].strip() if q.startswith(prompt) else q
                    if prompt_tokens and (prompt_tokens & _content_tokens(suffix)) and q not in found:
                        found.append(q)
                        break
                return found[:SEARCHES]
            if len(prompt) >= STANDALONE_PROMPT_CHARS:
                own = clip_query(prompt)
                found = [own] if own else []
                for q in paired:
                    if q not in found:
                        found.append(q)
                        break
                return found[:SEARCHES]
            if paired:
                return paired
        previous = search_text(own_words(previous)) if previous else previous
    found = [clip_query(prompt)] if prompt.strip() else []
    if previous and previous.strip() and found and len(_content_tokens(previous)) >= 2:
        if not (recall_requested and not (_content_tokens(prompt) & _content_tokens(previous))):
            current = found[0]
            prior = closing(previous, QUERY_CHARACTERS - len(current) - 1)
            paired = clip_query(f'{current} {prior}')
            if paired not in found:
                found.append(paired)
    return found[:SEARCHES]
