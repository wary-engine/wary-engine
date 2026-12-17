"""Explicit names in recall questions and the evidence that identifies them."""
import re


# A named qualifier on the current question, e.g. "For the Lantern exhibit, where did we ...?"
# Lowercase contextual phrases such as "for the next step" do not name a subject.
_LEADING_NAME = re.compile(
    r'^\s*(?i:for\s+(?:the\s+)?)'
    r'(?P<name>[A-Z][\w.+#-]*(?:[ \t]+[A-Z][\w.+#-]*){0,5})'
    r'(?:\s+(?:project|repository|app|service))?\s*,\s*(?P<question>(?i:what|which|where|who|when|why|how|remind))\b')
_TRAILING_NAME = re.compile(
    r'\b(?i:for\s+(?:the\s+)?)'
    r'(?P<name>[A-Z][\w.+#-]*(?:[ \t]+[A-Z][\w.+#-]*){0,5})'
    r'(?:\s+(?:project|repository|app|service))?\s*\??\s*$')


def requested(prompt: str) -> str:
    match = _LEADING_NAME.match(prompt)
    from wary.recall.hook_retrieve import RECALL_QUESTION
    question = prompt[match.start('question'):] if match else prompt
    question = question.split('?', 1)[0]
    if not RECALL_QUESTION.search(question):
        return ''
    match = match or _TRAILING_NAME.search(question)
    return ' '.join(match['name'].split()) if match else ''


def mentioned(name, texts):
    """Match the whole name as words. Shared words and substrings do not establish identity."""
    pattern = r'(?<!\w)' + r'\s+'.join(re.escape(word) for word in name.split()) + r'(?!\w)'
    return any(isinstance(text, str) and re.search(pattern, text, re.I) for text in texts)


def claim_matches(name, claim, question=None):
    if claim.get('named_scope') == name:
        return True
    names = claim.get('project_names') or []
    if names:
        return any(n.casefold() == name.casefold() for n in names)
    question = question or claim.get('preceding_question') or {}
    texts = [question.get('question')]
    for evidence in claim.get('evidence') or []:
        if evidence.get('verbatim') is True or evidence.get('match') == 'exact':
            texts.extend([evidence.get('quote'), evidence.get('sentence')])
    return mentioned(name, texts)


def filter_claims(name, claims, omitted):
    kept = []
    for claim in claims:
        leaves = [claim, *((claim.get('assertion') or {}).get('siblings') or [])]
        if all(claim_matches(name, leaf) for leaf in leaves):
            kept.append(claim)
        else:
            omitted.append(dict(record=claim['record'], reason='named scope absent from source'))
    return kept


def filter_search(name, found, omitted):
    for search in found['searches']:
        search['claims'] = filter_claims(name, search['claims'], omitted)
    if found.get('recent'):
        found['recent'] = filter_claims(name, found['recent'], omitted)
    for key in ('episodes', 'passages', 'artifacts'):
        if key in found:
            found[key] = [row for row in found[key] if mentioned(name, [row.get('content'), row.get('text')])]
