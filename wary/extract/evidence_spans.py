"""Model-facing native text references. Writers keep their existing verbatim evidence contract."""
import re

SELECTOR_SCHEMA = {'type': 'string', 'pattern': r'^[0-9]+\.[1-9][0-9]*(-([0-9]+\.)?[1-9][0-9]*)?$'}
SELECTOR_INSTRUCTION = (
    'Select exact evidence using the displayed span IDs. Use a single ID such as 12.1, '
    'or a contiguous range in one message such as 12.1-3. Code copies the selected source text.'
)
_SELECTOR = re.compile(r'([0-9]+)\.([1-9][0-9]*)(?:-(?:([0-9]+)\.)?([1-9][0-9]*))?')
_UNIT = re.compile(r'[^\r\n]+?(?:[.!?](?=[ \t]|$)|(?=\r?$)|(?=[\r\n])|\Z)', re.MULTILINE)
_ATTACHMENT_NOTE = "Attached material; author not established; not automatically the uploader's assertion.\n"
_ATTACHMENT_END = '\n[END ATTACHED MATERIAL]'


class SpanRefused(ValueError):
    """The returned selector cannot resolve against the displayed native source."""


def append_attachment(parts, position, content):
    """Preserve the existing rendered dialogue and its stable sentence numbers."""
    parts.append(f'[BEGIN ATTACHED MATERIAL: attachments[{position}]]\n'
                 + _ATTACHMENT_NOTE + content + _ATTACHMENT_END)


def attachment_regions(parts, *, has_speaker_text):
    """Locate the wrapper and payload using the native part boundaries, even for nested marker text."""
    regions = []
    at = 0
    for i, part in enumerate(parts):
        end = at + len(part)
        if i or not has_speaker_text:
            body = at + part.index(_ATTACHMENT_NOTE) + len(_ATTACHMENT_NOTE)
            last = end - len(_ATTACHMENT_END)
            regions.extend([dict(start=at, end=body, origin='placeholder'),
                            dict(start=body, end=last, origin='attachment'),
                            dict(start=last, end=end, origin='placeholder')])
        at = end + 2  # adapters join the native parts with two newlines
    return regions


_LEGACY_MARKERS = re.compile(
    r'(?P<begin>\[BEGIN ATTACHED MATERIAL:[^\n]*\]\n(?:' + re.escape(_ATTACHMENT_NOTE) + r')?'
    r"|^[^\n]*? shared attached file [^\n]*? \(document author not identified\):\n)"
    r'|(?P<end>\[END ATTACHED MATERIAL\])'
    r'|(?P<file_ref>^File reference [^\n]*?contents are not embedded in this session record\.)'
    r'|(?P<unsupported>\[Unsupported native content block omitted from dialogue projection:)'
    r"|(?P<picker>^[^\n]*? answered the assistant's questions:)", re.MULTILINE)


def _regions(message):
    """Non-speaker intervals. Legacy file bodies are appended, so even an embedded closing marker cannot end one."""
    text = message['text']
    if message.get('evidence_regions') is not None:
        regions = []
        last = 0
        supplied = message['evidence_regions']
        if isinstance(supplied, list):
            for r in supplied:
                if not isinstance(r, dict):
                    break
                start, end, origin = r.get('start'), r.get('end'), r.get('origin')
                if (type(start) is not int or type(end) is not int or not last <= start < end <= len(text)
                        or origin not in ('attachment', 'placeholder')):
                    break
                regions.append((start, end, origin))
                last = end
            else:
                return regions
        return [(0, len(text), 'unknown')]
    if text.startswith('[Attached file reference: '):
        # Official archive adapters use this only for an otherwise empty turn.
        # Filenames can themselves contain brackets and wrapper text.
        return [(0, len(text), 'placeholder')]
    regions = []
    last, tail = 0, None
    for m in _LEGACY_MARKERS.finditer(text):
        if tail and last < m.start():
            regions.append((last, m.start(), tail))
        regions.append((m.start(), m.end(), 'placeholder'))
        if m.lastgroup in ('begin', 'end'):
            tail = 'attachment'
        elif m.lastgroup in ('file_ref', 'unsupported'):
            tail = 'placeholder'
        elif m.lastgroup == 'picker':
            tail = 'unknown'
        last = m.end()
    if tail and last < len(text):
        regions.append((last, len(text), tail))
    if not regions and any(a.get('content_available') for a in message.get('attachment_refs') or [] if isinstance(a, dict)):
        return [(0, len(text), 'unknown')]
    return regions


def _range_origin(regions, start, end):
    kinds = set()
    pos = start
    for left, right, origin in regions:
        if right <= start:
            continue
        if left >= end:
            break
        if pos < left:
            kinds.add('speaker')
        kinds.add(origin)
        pos = min(right, end)
    if pos < end:
        kinds.add('speaker')
    return kinds.pop() if len(kinds) == 1 else 'mixed'


def range_origin(message, start, end):
    """Authorship of a half-open character range in the adapter's original text."""
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(message['text']):
        return 'unknown'
    return _range_origin(_regions(message), start, end)


def _occurrence_origins(text, needle, regions):
    kinds = set()
    start = text.find(needle)
    while start != -1:
        kinds.add(_range_origin(regions, start, start + len(needle)))
        if len(kinds) > 1 or not regions:
            break
        start = text.find(needle, start + 1)
    return kinds


def _normalized_regions(text, regions, plain):
    """Map the same quote normalization used by records onto the source regions, if unambiguous."""
    chunks = []
    last = 0
    for start, end, origin in regions:
        chunks.extend([(text[last:start], 'speaker'), (text[start:end], origin)])
        last = end
    chunks.append((text[last:], 'speaker'))
    parts, intervals = [], []
    offset = 0
    for chunk, origin in chunks:
        folded = plain(chunk)
        if folded:
            parts.append(folded)
            if origin != 'speaker':
                intervals.append((offset, offset + len(folded), origin))
            offset += len(folded) + 1
    # In particular, a boundary inside a word cannot be relocated by joining
    # normalized chunks with a space. Withhold attribution in that case.
    normalized = ' '.join(parts)
    return (normalized, intervals) if normalized == plain(text) else (None, [])


def quote_origin(message, quote, *, evidence=None):
    """Recheck materialized coordinates, or classify all possible occurrences of an older quote."""
    if not isinstance(quote, str) or not quote.strip():
        return 'unknown'
    text = message['text']
    if evidence is not None and 'evidence_range' in evidence:
        bounds = evidence['evidence_range']
        if not isinstance(bounds, (tuple, list)) or len(bounds) != 2:
            return 'unknown'
        origin = range_origin(message, *bounds)
        if (origin == 'unknown' or text[bounds[0]:bounds[1]] != quote
                or evidence.get('evidence_origin', origin) != origin):
            return 'unknown'
        return origin

    regions = _regions(message)

    kinds = _occurrence_origins(text, quote, regions)
    if not kinds:
        # Use the same ordered-excerpt and normalization rules as historical records.
        from wary.graph import records
        grade = records.match(quote, text)
        if grade == 'none':
            return 'unknown'
        if not regions:
            return 'speaker'
        excerpts = records.exact_parts(quote)
        if grade == 'normalized':
            text, regions = _normalized_regions(text, regions, records.plain)
            if text is None:
                return 'unknown'
            excerpts = [records.plain(p).strip(' "\'.,;:') for p in excerpts]
        else:
            text = records.spaced(text)  # one-for-one Unicode spaces retain the offsets
        for excerpt in excerpts:
            kinds.update(_occurrence_origins(text, excerpt, regions))
    if not kinds:
        return 'unknown'
    return kinds.pop() if len(kinds) == 1 else 'mixed'


def units(text):
    """Keep offsets into the original text so ranges retain original whitespace."""
    spans = []
    for item in _UNIT.finditer(text):
        value = item.group()
        if value.strip():
            spans.append((item.start() + len(value) - len(value.lstrip()),
                          item.start() + len(value.rstrip())))
    return spans


def render(messages):
    return '\n\n'.join(
        f"[{message['n']}] {message.get('at') or ''} {message.get('speaker') or ''} ({message.get('role') or ''})\n" +
        '\n'.join(f"[{message['n']}.{i}] {message['text'][start:end]}"
                  for i, (start, end) in enumerate(units(message['text']), 1))
        for message in messages
    )


def materialize(row, messages, span_key='span', message_key='message', quote_key='quote'):
    if span_key not in row:
        return row
    selector = row[span_key]
    match = _SELECTOR.fullmatch(selector) if isinstance(selector, str) else None
    if match is None:
        raise SpanRefused(f'Invalid evidence span: {selector!r}')
    if match[3] is not None and match[3] != match[1]:
        raise SpanRefused(f'Evidence span crosses messages: {selector!r}')
    number, first, last = map(int, (match[1], match[2], match[4] or match[2]))
    found = [message for message in messages if message['n'] == number]
    if len(found) != 1:
        raise SpanRefused(f'Evidence span references an unavailable or ambiguous message: {selector}')
    text = found[0]['text']
    spans = units(text)
    if not first <= last <= len(spans):
        raise SpanRefused(f'Evidence span is outside its message: {selector}')
    result = dict(row)
    result.pop(span_key)
    result[message_key] = number
    start, end = spans[first - 1][0], spans[last - 1][1]
    result[quote_key] = text[start:end]
    regions = _regions(found[0])
    quote = result[quote_key]
    if regions or text.find(quote) != text.rfind(quote):
        # Preserve which occurrence the model selected. A unique speaker-only
        # quote already locates itself and keeps the historical evidence shape.
        prefix = 'evidence' if message_key == 'message' else message_key
        result[prefix + '_range'] = [start, end]
        result[prefix + '_origin'] = _range_origin(regions, start, end)
    return result


def record_schema(schema):
    """Adapt the record contract at the request boundary, including adoption evidence."""
    if isinstance(schema, list):
        return [record_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    if set(schema.get('properties', {})) == {'message', 'quote'}:
        return dict(type='object', additionalProperties=False, required=['span'],
                    properties={'span': SELECTOR_SCHEMA})
    return {key: record_schema(value) for key, value in schema.items()}


def record_output(output, messages):
    """Restore the existing record evidence shape before validation, binding or persistence."""
    if isinstance(output, list):
        return [record_output(item, messages) for item in output]
    if not isinstance(output, dict):
        return output
    if set(output) == {'span'}:
        return materialize(output, messages)
    return {key: record_output(value, messages) for key, value in output.items()}
