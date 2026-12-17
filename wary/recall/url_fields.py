"""Deterministic URL, domain, bare-stem, and filename indexing helpers.

Zero-LLM extraction of high-signal lexical anchors (URLs, normalized hostnames,
registrable domain stems such as `acmeshops.com` -> `acmeshops`,
code-host repository slugs, and delivered filenames such as `sync-config.py`)
for ingest indexing, entity aliases, and search query expansion.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import urlsplit

# Common multi-part public suffixes handled cleanly without third-party PSL deps.
_SECOND_LEVEL_TLDS = frozenset({
    'co.uk', 'org.uk', 'gov.uk', 'ac.uk', 'com.au', 'net.au', 'org.au',
    'co.nz', 'co.jp', 'com.br', 'com.mx', 'co.in', 'com.sg', 'co.za',
})

# Generic platform domains whose bare SLD alone is too broad as a standalone alias
# (full hostnames and code-repo paths are still captured).
_GENERIC_STEMS = frozenset({
    'google', 'github', 'gitlab', 'bitbucket', 'youtube', 'youtu', 'reddit',
    'wikipedia', 'wikimedia', 'chatgpt', 'openai', 'anthropic', 'claude',
    'microsoft', 'apple', 'amazon', 'linkedin', 'twitter', 'facebook',
    'instagram', 'medium', 'substack', 'notion', 'slack', 'zoom', 'dropbox',
    'cloudflare', 'amazonaws', 'googleusercontent', 'localhost', 'example',
})

_KNOWN_TLDS = frozenset({
    'com', 'org', 'net', 'io', 'ai', 'dev', 'app', 'co', 'gov', 'edu', 'us',
    'uk', 'ca', 'de', 'fr', 'jp', 'au', 'nz', 'info', 'biz', 'me', 'tv',
    'gg', 'sh', 'so', 'xyz', 'cloud', 'tech', 'shop', 'store', 'site',
})

_URL_RE = re.compile(r'https?://[^\s<>"\'`)\]]+', re.IGNORECASE)
_BARE_DOMAIN_RE = re.compile(
    r'(?<![@\w/.-])(?:www\.)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    r'(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)(?![\w@.-])',
    re.IGNORECASE,
)
_FILENAME_RE = re.compile(
    r'(?<![\w.-])([A-Za-z0-9][A-Za-z0-9._-]{1,100}\.'
    r'(?:py|ps1|psm1|sh|bash|zsh|js|ts|tsx|jsx|json|jsonl|ya?ml|toml|md|txt|sql|sqlite|csv|tsv|xlsx|docx|pdf|html|css|bat|cmd|ini|cfg|env|gguf))'
    r'(?![\w.-])',
    re.IGNORECASE,
)
_CODE_HOSTS = frozenset({'github.com', 'gitlab.com', 'bitbucket.org'})
_TRAILING_PUNCT = '.,;:!?)]}\'"'


def _dedupe(items: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        key = item.lower()
        if item and key not in seen:
            seen.add(key)
            out.append(item)
    return tuple(out)


def domain_stem(host: str) -> str | None:
    """Return the registrable second-level domain stem, or None for generic platform hosts."""
    clean = host.lower().strip('.')
    if clean.startswith('www.'):
        clean = clean[4:]
    parts = [p for p in clean.split('.') if p]
    if len(parts) < 2:
        return None
    last_two = '.'.join(parts[-2:])
    if last_two in _SECOND_LEVEL_TLDS and len(parts) >= 3:
        stem = parts[-3]
    else:
        stem = parts[-2]
    if len(stem) < 3 or stem in _GENERIC_STEMS:
        return None
    return stem


_domain_stem = domain_stem


@dataclass(frozen=True)
class UrlIndexFields:
    """Structured deterministic lexical anchors extracted from text."""

    urls: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    domain_stems: tuple[str, ...] = ()
    repo_slugs: tuple[str, ...] = ()
    filenames: tuple[str, ...] = ()

    def indexable_terms(self) -> list[str]:
        """Flat, deduped high-signal terms suitable for Neo4j properties or search indexing."""
        return list(_dedupe([
            *self.domains,
            *self.domain_stems,
            *self.repo_slugs,
            *self.filenames,
        ]))

    def to_dict(self) -> dict[str, list[str]]:
        return {
            'urls': list(self.urls),
            'domains': list(self.domains),
            'domain_stems': list(self.domain_stems),
            'repo_slugs': list(self.repo_slugs),
            'filenames': list(self.filenames),
        }


def extract_url_fields(text: str | None) -> UrlIndexFields:
    """Deterministically extract URLs, normalized hostnames, bare domain stems, and filenames."""
    if not isinstance(text, str) or not text.strip():
        return UrlIndexFields()

    urls: list[str] = []
    domains: list[str] = []
    stems: list[str] = []
    repos: list[str] = []

    for match in _URL_RE.finditer(text):
        raw_url = match.group(0).rstrip(_TRAILING_PUNCT)
        parsed = urlsplit(raw_url)
        host = (parsed.hostname or '').lower().strip('.')
        if not host or '.' not in host:
            continue
        norm_host = host[4:] if host.startswith('www.') else host
        urls.append(raw_url)
        domains.append(norm_host)
        stem = _domain_stem(norm_host)
        if stem:
            stems.append(stem)
        if norm_host in _CODE_HOSTS:
            path_parts = [p for p in parsed.path.strip('/').split('/') if p]
            if len(path_parts) >= 2:
                owner_part, repo_part = path_parts[0], path_parts[1].removesuffix('.git')
                if owner_part and repo_part and not owner_part.startswith(('orgs', 'topics', 'settings', 'features')):
                    repos.append(f'{owner_part}/{repo_part}')
                    if len(repo_part) >= 3:
                        repos.append(repo_part)

    for match in _BARE_DOMAIN_RE.finditer(text):
        host = match.group(1).lower().strip('.')
        parts = host.split('.')
        tld = parts[-1]
        if tld not in _KNOWN_TLDS:
            continue
        norm_host = host[4:] if host.startswith('www.') else host
        domains.append(norm_host)
        stem = _domain_stem(norm_host)
        if stem:
            stems.append(stem)

    filenames = [m.group(1) for m in _FILENAME_RE.finditer(text)]

    return UrlIndexFields(
        urls=_dedupe(urls),
        domains=_dedupe(domains),
        domain_stems=_dedupe(stems),
        repo_slugs=_dedupe(repos),
        filenames=_dedupe(filenames),
    )


def zero_hit_domain_variants(query: str) -> list[str]:
    """Generate deterministic hostname variants (e.g. `acmeshops` -> `acmeshops.com`) on a zero-hit query.

    Only triggers on distinctive unbroken brand/compound tokens (>= 10 alpha chars or >= 6 alnum
    with digits, no dots) so ordinary English words like `shopping` never fan out unnecessarily.
    """
    if not isinstance(query, str) or not query.strip():
        return []
    tokens = re.findall(r'[A-Za-z0-9]+', query)
    variants: list[str] = []
    for tok in tokens:
        low = tok.lower()
        has_digit = any(ch.isdigit() for ch in low)
        if ((len(low) >= 10 and low.isalpha()) or (len(low) >= 6 and has_digit)) and low not in _GENERIC_STEMS:
            # Skip queries that already contain this token with a dot (e.g. acmeshops.com)
            if f'{low}.' not in query.lower():
                variants.append(f'{low}.com')
    return list(_dedupe(variants))[:2]
