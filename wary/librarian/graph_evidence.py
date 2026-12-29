"""Read-only normal-MCP graph evidence and invocation-local native citations.

Configuration hashes identify a reader configuration, never a graph snapshot.
The caller supplies only this invocation's SDK tool receipts to the pure helpers.
No receipt or source from an earlier invocation is cached here.
"""
from __future__ import annotations

from contextlib import AsyncExitStack
from copy import deepcopy
import hashlib
import ipaddress
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit
from uuid import UUID

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.graph.props import EpisodeMeta
from wary.intake import owner

GROUP = owner.default_group()
READ_TOOLS = ('get_status', 'resolve_nodes', 'resolve_mentions', 'get_node_claims',
              'get_node_links', 'get_source_episodes', 'get_episode_entities', 'search_claims', 'inspect_graph')
_GROUP_SCOPED_TOOLS = ('get_status', 'resolve_nodes', 'resolve_mentions', 'get_node_claims',
                       'get_node_links', 'search_claims', 'inspect_graph')


class GraphToolError(ValueError):
    """Explicit MCP tool failure, distinct from a malformed successful receipt."""


def all_record_kinds():
    from wary.graph import records
    return list(dict.fromkeys(records.KINDS + records.LINK_KINDS + records.PHILOSOPHY_KINDS
                              + records.WORLD_KINDS + records.LENS_KINDS))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def canonical_role(value):
    """Match validate_export's native human→user mapping without altering source metadata."""
    return 'user' if value == 'human' else value


def _plain(value):
    if hasattr(value, 'model_dump'):
        return value.model_dump(mode='json', by_alias=True)
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    # Also accept installed-client response objects in small no-network checks.
    if hasattr(value, '__dict__'):
        return _plain(vars(value))
    return value


def _decode(value):
    """Unwrap MCP's structured/text/result envelopes; never flatten native data."""
    value = _plain(value)
    for _ in range(12):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError) as exc:
                raise ValueError('graph_tool_result_is_not_json') from exc
            continue
        if not isinstance(value, dict):
            raise ValueError('graph_tool_result_object_required')
        if value.get('isError') or value.get('is_error') or value.get('error') or value.get('status') in ('error', 'invalid_arguments'):
            detail = value.get('error')
            if not isinstance(detail, str):
                content = value.get('content')
                detail = next((part.get('text') for part in content or [] if isinstance(part, dict)
                               and isinstance(part.get('text'), str)), None) if isinstance(content, list) else None
            raise GraphToolError('graph_tool_reported_error' + (': ' + detail if detail else ''))
        structured = value.get('structuredContent', value.get('structured_content'))
        if structured is not None:
            value = structured
            continue
        # An MCP text result is an envelope, not a source episode's content string.
        if isinstance(value.get('content'), list) and not any(
                key in value for key in ('episodes', 'results', 'claims', 'group')):
            texts = [item.get('text') for item in value['content']
                     if isinstance(item, dict) and item.get('type', 'text') == 'text' and item.get('text')]
            if len(texts) != 1:
                raise ValueError('unambiguous_graph_json_text_required')
            value = texts[0]
            continue
        if 'result' in value and not any(key in value for key in ('group', 'results', 'episodes', 'claims')):
            value = value['result']
            continue
        return deepcopy(value)
    raise ValueError('graph_tool_envelope_depth_exceeded')


def _check_groups(value, group=GROUP):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ('group', 'group_id') and item != group:
                raise ValueError('graph_group_mismatch')
            _check_groups(item, group)
    elif isinstance(value, list):
        for item in value:
            _check_groups(item, group)


def _check_read_arguments(args):
    if not isinstance(args, dict):
        raise ValueError('graph_tool_arguments_object_required')
    # Group selection belongs to server configuration, not model arguments.
    if any(key in args for key in ('group', 'group_id', 'group_ids')):
        raise ValueError('graph_group_argument_not_permitted')


def _validated_graph_result(name, raw, group):
    payload = _decode(raw)
    _check_groups(payload, group)
    if name in _GROUP_SCOPED_TOOLS and payload.get('group') != group:
        raise ValueError('graph_scoped_response_group_required')
    if name == 'get_source_episodes':
        episodes = payload.get('episodes', [])
        if not isinstance(episodes, list) or any(
                not isinstance(item, dict) or item.get('group_id') != group for item in episodes):
            raise ValueError('graph_source_group_required')
    if name == 'get_episode_entities':
        # The legacy tool does not attach group IDs to every row. Any group
        # it does return has already been checked above.
        for field in ('episodes', 'nodes'):
            rows = payload.get(field, [])
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ValueError('graph_source_group_required')
    return payload


def read_graph_receipts(db, *, group=GROUP):
    """Replay accepted or legacy reads only when their request and result agree on scope."""
    for (raw,) in db.execute("SELECT payload FROM events WHERE kind='graph_read' ORDER BY id"):
        try:
            receipt = json.loads(raw)
        except (TypeError, ValueError):
            continue
        request = receipt.get('request') if isinstance(receipt, dict) else None
        if not isinstance(request, dict) or request.get('group') != group:
            continue
        tool = request.get('tool')
        if tool not in READ_TOOLS and tool != 'open_article_reference':
            continue
        args = request.get('arguments', {})
        try:
            _check_read_arguments(args)
            payload = _validated_graph_result(tool, receipt.get('result'), group)
        except ValueError:
            continue
        yield tool, args, payload


def _receipts(events, tool, role):
    for event in events:
        if event.get('agent') != role or event.get('tool') != tool:
            continue
        try:
            payload = _decode(event.get('result'))
        except GraphToolError:
            continue
        _check_groups(payload)
        yield payload


def graph_records(events, *, role='Archivist'):
    """Actual exact-subject claims opened by this role; search hits do not qualify."""
    entries = []
    payloads = list(_receipts(events, 'get_node_claims', role))
    payloads += [p['claims'] for p in _receipts(events, 'open_article_reference', role)]
    for state in _receipts(events, 'read_selected_cohort', role):
        payloads.extend(page for key in ('current', 'history') for page in state.get(key, {}).get('pages', []))
    for payload in payloads:
        if payload.get('group') != GROUP:
            raise ValueError('graph_claim_group_required')
        for row in payload.get('results', []):
            if not row.get('available'):
                continue
            uid = row.get('node_uuid')
            if not uid or (row.get('node') or {}).get('uuid') != uid:
                raise ValueError('graph_subject_identity_mismatch')
            for claim in row.get('claims', []):
                if not isinstance(claim, dict) or not claim.get('uuid'):
                    raise ValueError('native_graph_record_identity_required')
                entries.append(dict(node_uuid=uid, claim=deepcopy(claim)))
    return entries


def claim_reader_view(value):
    """Expose native claim IDs and position of each retained evidence anchor."""
    view = deepcopy(value)
    def visit(item):
        if isinstance(item, dict):
            if (all(key in item for key in ('record', 'logical', 'kind', 'statement'))
                    and isinstance(item.get('uuid'), str)):
                if 'record_uuid' in item and item['record_uuid'] != item['uuid']:
                    raise ValueError('conflicting_native_record_uuid_alias')
                item['record_uuid'] = item['uuid']
                item['citation_anchors'] = [
                    dict(anchor_index=index, episode_uuid=anchor['episode'], evidence_path=list(path))
                    for index, (path, anchor) in enumerate(episode_references(item))
                ]
            for child in item.values():
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)
    visit(view)
    return view


def graph_episodes(events, *, role='Archivist'):
    """Actual original episodes returned by this invocation's source tool."""
    episodes = []
    payloads = (list(_receipts(events, 'get_source_episodes', role))
                + list(_receipts(events, 'read_selected_cohort', role))
                + list(_receipts(events, 'read_selected_originals', role))
                + list(_receipts(events, 'open_article_reference', role)))
    for payload in payloads:
        for episode in payload.get('episodes', []):
            if not isinstance(episode, dict) or not episode.get('uuid') or episode.get('group_id') != GROUP:
                raise ValueError('native_graph_source_identity_and_group_required')
            episodes.append(deepcopy(episode))
    return episodes


def episode_references(value, path=()):
    """Keep primary authorship separate from nested adoption and change anchors."""
    if isinstance(value, dict):
        if value.get('episode'):
            yield path, value
        for key, item in value.items():
            yield from episode_references(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from episode_references(item, (*path, index))


def _one_image(images, missing, conflicting):
    if not images:
        raise ValueError(missing)
    if any(item != images[0] for item in images[1:]):
        raise ValueError(conflicting)
    return images[0]


def make_graph_citation(choice, events, subject_uuid, *, role='Archivist'):
    """Generate provenance from opened receipts, never from model-supplied hashes."""
    choice = _plain(choice)
    if not isinstance(choice, dict) or not subject_uuid:
        raise ValueError('graph_citation_choice_and_subject_required')
    record_uuid, episode_uuid, quote = (choice.get(key) for key in ('record_uuid', 'episode_uuid', 'quote'))
    # Materialize an iterator only once: both reads must come from the same packet.
    events = list(events)
    claim = _one_image([entry['claim'] for entry in graph_records(events, role=role)
                        if entry['node_uuid'] == subject_uuid and entry['claim']['uuid'] == record_uuid],
                       'graph_record_not_opened_for_subject_this_invocation', 'conflicting_graph_record_images')
    episode = _one_image([item for item in graph_episodes(events, role=role) if item['uuid'] == episode_uuid],
                         'graph_episode_not_opened_this_invocation', 'conflicting_graph_episode_images')
    body = episode.get('content')
    if not isinstance(body, str):
        raise ValueError('graph_quote_not_exact_in_opened_source')
    metadata = episode.get('metadata') or {}
    if not isinstance(metadata, dict):
        raise ValueError('native_graph_metadata_object_required')
    meta = EpisodeMeta(metadata)
    if meta.source_kind == 'article':
        refs = [p['reference'] for p in _receipts(events, 'open_article_reference', role)
                if p.get('reference', {}).get('uuid') == record_uuid
                and p['reference'].get('target_node_uuid') == subject_uuid]
        ref = _one_image(refs, 'article_reference_not_opened', 'conflicting_article_references')
        if episode_uuid not in ref['episodes'] or meta.source_ref != ref['url']:
            raise ValueError('article_reference_episode_url_mismatch')
        body_hash = hashlib.sha256(body.encode('utf-8')).hexdigest()
        if body_hash != meta.body_sha256:
            raise ValueError('article_body_hash_mismatch')
        span = choice.get('article_span')
        if 'article_span' in choice:
            from wary.extract.evidence_spans import materialize, units
            if not span or choice.get('anchor_index') is not None:
                raise ValueError('article_span_required')
            quote = materialize(dict(span=span), [dict(n=1, text=body)])['quote']
            span_start = int(span.split('.', 1)[1].split('-', 1)[0])
            start = units(body)[span_start - 1][0]
        else:
            if not isinstance(quote, str) or not quote.strip() or quote not in body:
                raise ValueError('graph_quote_not_exact_in_opened_source')
            start = choice.get('start', body.index(quote))
            if type(start) is not int or start < 0 or body[start:start+len(quote)] != quote:
                raise ValueError('graph_quote_not_exact_in_opened_source')
        return dict(evidence_source='graph', citation_kind='article', node_uuid=subject_uuid,
                    record_uuid=record_uuid, episode_uuid=episode_uuid, source_ref=ref['url'],
                    source_body_sha256=body_hash, episode_payload_sha256=digest(episode),
                    fetched_at=episode.get('valid_at'), quote=quote, start=start, end=start+len(quote))
    try:
        native = meta.native_metadata
    except ValueError as exc:
        raise ValueError('invalid_native_graph_metadata') from exc
    if not isinstance(native, dict) or not native.get('id'):
        raise ValueError('native_graph_message_identity_required')
    roles = {canonical_role(item) for item in (meta.actor_role, native.get('role'), native.get('native_sender'))
             if item is not None}
    if len(roles) > 1:
        raise ValueError('conflicting_native_graph_speaker_roles')
    speaker_role = next(iter(roles), None)
    record_anchors = list(episode_references(claim))
    chosen_path = choice.get('evidence_path')
    if 'anchor_index' in choice:
        index = choice['anchor_index']
        if choice.get('article_span') is not None or type(index) is not int or not 0 <= index < len(record_anchors):
            raise ValueError('native_graph_anchor_index_required')
        path, selected = record_anchors[index]
        chosen_path = list(path)
        if selected['episode'] != episode_uuid:
            raise ValueError('graph_anchor_episode_mismatch')
        quote = next((selected.get(key) for key in ('quote', 'sentence')
                      if isinstance(selected.get(key), str) and selected[key].strip() and selected[key] in body), None)
    if not isinstance(quote, str) or not quote.strip() or quote not in body:
        raise ValueError('graph_quote_not_exact_in_opened_source')
    anchors = [(path, anchor) for path, anchor in record_anchors
               if anchor['episode'] == episode_uuid
               and anchor.get('native_id') == native['id']
                and (chosen_path is None or list(path) == chosen_path)
                and canonical_role(anchor.get('role')) == speaker_role
               and any(isinstance(anchor.get(key), str) and quote in anchor[key]
                       for key in ('quote', 'sentence'))]
    if not anchors:
        raise ValueError('graph_quote_requires_matching_native_record_anchor')
    path, anchor = anchors[0]
    # The readable source identity is the record/anchor's source_ref. Projection
    # wary_source_ref can be a hash and cannot substitute for that source identity.
    source_ref = anchor.get('source_ref') or claim.get('source_ref')
    if not isinstance(source_ref, str) or not source_ref.strip():
        raise ValueError('native_graph_source_reference_required')
    return dict(evidence_source='graph', node_uuid=subject_uuid, record_uuid=record_uuid,
                logical_id=claim.get('logical'), record_id=claim.get('record'),
                extraction_revision=(claim.get('extraction') or {}).get('revision'),
                source_ref=source_ref, episode_uuid=episode_uuid, native_message_id=native['id'],
                speaker_role=speaker_role, source_body_sha256=meta.body_sha256,
                source_capture_sha256=meta.source_capture_sha256,
                episode_payload_sha256=digest(episode), quote=quote, evidence_path=list(path))


def validate_graph_citation(citation, events, subject_uuid, *, role='Archivist'):
    """Regenerate every field; return the exact regenerated citation or raise."""
    citation = _plain(citation)
    expected = make_graph_citation(citation, events, subject_uuid, role=role)
    if citation != expected:
        raise ValueError('graph_citation_provenance_mismatch')
    return expected


class GraphEvidence:
    """Async read-only adapter over the installed MCP streamable HTTP client."""
    backend = 'graph'

    def __init__(self, url, group=GROUP, *, journal=None, max_pages=None):
        parsed = urlsplit(url)
        try:
            loopback = parsed.hostname == 'localhost' or ipaddress.ip_address(parsed.hostname).is_loopback
            port = parsed.port
        except (ValueError, TypeError):
            loopback, port = False, None
        if (parsed.scheme != 'http' or not loopback or port is None or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise ValueError('explicit_loopback_http_url_and_port_required')
        if group != GROUP:
            raise ValueError('explicit_supported_production_group_required')
        if max_pages is not None and (type(max_pages) is not int or max_pages < 1):
            raise ValueError('positive_explicit_page_cap_or_none_required')
        self.url, self.group, self.journal, self.max_pages = url, group, journal, max_pages
        self._stack = self._session = None
        self._config = dict(backend='graph', transport='streamable-http', url=url, group=group,
                            read_tools=list(READ_TOOLS), max_pages=max_pages)
        self.sha256 = digest(self._config)

    def manifest(self):
        return dict(contract='wary-graph-evidence-v1', **deepcopy(self._config),
                    configuration_sha256=self.sha256, authority='read_only',
                    guarded_article_path='get_entity_edge by admitted current REFERENCE UUID, with exact group, endpoints and original validated before return',
                    limits=dict(node_batch=50, source_episode_batch=20, claims_per_node_page=50,
                                max_pages=self.max_pages),
                    limitations=['Configuration hash identifies this reader, not graph contents or a graph snapshot.',
                                 'Reads and cursor pages are separate snapshots, not atomic.',
                                 'read_state selects every allowed record kind from the canonical records module.',
                                 'Status and scoped responses are checked independently, including each original source group.',
                                 'Only actual tool receipts from the supplied invocation qualify a citation.'])

    async def __aenter__(self):
        if self._stack is not None:
            raise RuntimeError('graph_evidence_context_already_open')
        from mcp import ClientSession
        from mcp.client import streamable_http
        opener = (getattr(streamable_http, 'streamable_http_client', None)
                  or streamable_http.streamablehttp_client)
        stack = AsyncExitStack()
        self._stack = stack
        try:
            streams = await stack.enter_async_context(opener(self.url))
            self._session = await stack.enter_async_context(ClientSession(streams[0], streams[1]))
            await self._session.initialize()
            status = await self.call('get_status', {})
            expected_target = owner.env('RECONCILE_TARGET_ID')
            if expected_target and status.get('target_id') != expected_target:
                raise GraphToolError('graph_reader_target_differs_from_scheduled_writer')
            return self
        except BaseException:
            await stack.aclose()
            self._stack = self._session = None
            raise

    async def __aexit__(self, exc_type, exc, traceback):
        stack = self._stack
        self._stack = self._session = None
        if stack is not None:
            return await stack.__aexit__(exc_type, exc, traceback)

    async def call(self, name, args):
        if name not in READ_TOOLS:
            raise ValueError('graph_tool_not_read_allowlisted')
        if self._session is None:
            raise RuntimeError('graph_evidence_context_required')
        _check_read_arguments(args)
        request = dict(tool=name, arguments=deepcopy(args), url=self.url, group=self.group)
        raw = _plain(await self._session.call_tool(name, deepcopy(args)))
        payload = _validated_graph_result(name, raw, self.group)
        if self.journal is not None:
            self.journal.event('graph_read', dict(request=request, result=raw))
        return payload

    async def open_article_reference(self, subject_uuid, record_uuid):
        """Open one current exact-subject REFERENCE before bounded vendor lookup.

        The vendor query is UUID-only on Neo4j. Raw output never reaches the journal
        or the caller: validate it against the scoped claim before returning a projection.
        """
        if self._session is None:
            raise RuntimeError('graph_evidence_context_required')
        async def guarded_read(name, args, *, scoped=False):
            try:
                result = _decode(await self._session.call_tool(name, args))
                _check_groups(result, self.group)
                if scoped and result.get('group') != self.group:
                    raise ValueError('group mismatch')
                return result
            except Exception:
                raise ValueError('article_guarded_reader_failed') from None
        args = dict(node_uuids=[subject_uuid], kinds=['REFERENCE'], limit_per_node=50,
                    history=False, group_assertions=False, verbose=True)
        seen = set()
        while True:
            claims = await guarded_read('get_node_claims', args, scoped=True)
            rows = claims.get('results', [])
            if (len(rows) != 1 or rows[0].get('node_uuid') != subject_uuid or not rows[0].get('available')
                    or (rows[0].get('node') or {}).get('uuid') != subject_uuid):
                raise ValueError('article_subject_unavailable')
            matches = [c for c in rows[0].get('claims', []) if c.get('uuid') == record_uuid]
            if matches:
                break
            cursor = rows[0].get('next_cursor')
            key = digest(cursor)
            if not rows[0].get('truncated') or not cursor or key in seen:
                raise ValueError('article_reference_not_in_opened_subject_pages')
            seen.add(key)
            args = dict(args, after=cursor)
        if len(matches) != 1 or matches[0].get('kind') != 'REFERENCE':
            raise ValueError('article_reference_not_unique')
        claim = matches[0]
        actor = claim.get('actor')
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError('article_reference_actor_required')
        resolved = await guarded_read('resolve_nodes', dict(names=[actor]), scoped=True)
        rows = resolved.get('results', [])
        if len(rows) != 1 or rows[0].get('requested') != actor:
            raise ValueError('article_reference_actor_resolution_required')
        actors = [n for n in rows[0].get('matches', [])
                  if n.get('name') == actor and 'Person' in n.get('labels', []) and n.get('uuid')]
        if len(actors) != 1:
            raise ValueError('article_reference_actor_identity_ambiguous')
        edge = await guarded_read('get_entity_edge', dict(uuid=record_uuid, group_id=self.group))
        a = edge.get('attributes') or {}
        episodes = edge.get('episodes')
        if not isinstance(a, dict):
            raise ValueError('article_reference_edge_validation_failed')
        if (edge.get('uuid') != record_uuid or edge.get('group_id') != self.group
                or edge.get('target_node_uuid') != subject_uuid or edge.get('source_node_uuid') != actors[0]['uuid']
                or edge.get('name') != 'REFERENCE' or edge.get('fact') != claim.get('statement')
                or edge.get('invalid_at') is not None or a.get(owner.prop('contract')) != claim.get('contract')
                or a.get(owner.prop('record_id')) != claim.get('record') or a.get(owner.prop('contract')) != owner.contract('link')
                or a.get(owner.prop('source_ref')) != claim.get('source_ref') or a.get(owner.prop('actor')) != claim.get('actor')
                or claim.get('current') is not True or claim.get('invalid_at') is not None
                or a.get(owner.prop('current')) is not True or a.get(owner.prop('committed')) is not True
                or not isinstance(a.get(owner.prop('url')), str) or not a[owner.prop('url')].strip()
                or not isinstance(episodes, list) or len(episodes) != 1 or not isinstance(episodes[0], str)):
            raise ValueError('article_reference_edge_validation_failed')
        try:
            if str(UUID(episodes[0])) != episodes[0]:
                raise ValueError
        except (ValueError, AttributeError):
            raise ValueError('article_reference_edge_validation_failed') from None
        # Do not expose or journal a vendor-derived episode identity until the
        # maintained source reader independently confirms the exact article.
        source = await guarded_read('get_source_episodes', dict(episode_uuids=episodes))
        source_rows = source.get('episodes', [])
        if len(source_rows) != 1 or not isinstance(source_rows[0], dict):
            raise ValueError('article_original_unavailable')
        article = source_rows[0]
        meta = article.get('metadata') or {}
        body = article.get('content')
        if (article.get('uuid') != episodes[0] or article.get('group_id') != self.group
                or not isinstance(meta, dict) or meta.get(owner.prop('source_kind')) != 'article'
                or meta.get(owner.prop('source_ref')) != a[owner.prop('url')] or not isinstance(body, str)
                or hashlib.sha256(body.encode('utf-8')).hexdigest() != meta.get(owner.prop('body_sha256'))):
            raise ValueError('article_original_validation_failed')
        projection = dict(uuid=record_uuid, group_id=self.group, source_node_uuid=edge['source_node_uuid'],
                          target_node_uuid=subject_uuid, kind='REFERENCE', contract=a[owner.prop('contract')],
                          record=a[owner.prop('record_id')], url=a[owner.prop('url')], episodes=list(episodes))
        result = dict(claims=claim_reader_view(claims), reference=projection, episodes=[deepcopy(article)])
        if self.journal is not None:
            self.journal.event('graph_read', dict(request=dict(tool='open_article_reference',
                arguments=dict(subject_uuid=subject_uuid, record_uuid=record_uuid), group=self.group),
                result=deepcopy(result)))
        return result

    async def read_state(self, node_uuids, before=None):
        """Read current/history policies, preserving each complete native page.

        Both policies explicitly request every kind the native reader permits.
        This is exact-subject claim evidence, not a read of all linked changes.
        An explicit cap keeps partial pages and a hold; it never certifies them.
        """
        if not isinstance(node_uuids, list) or not node_uuids or len(set(node_uuids)) != len(node_uuids):
            raise ValueError('distinct_explicit_state_subjects_required')
        kinds = all_record_kinds()
        result = dict(status='available', group=self.group,
                      scope=dict(node_uuids=list(node_uuids), before=before,
                                 kinds=kinds, group_assertions=False),
                      limitations=['Current/history and all cursor pages are separate, non-atomic read snapshots.',
                                   'All allowed exact-subject claim kinds are read; linked changes are not expanded here.',
                                   'Content can change between pages even when counts and node metadata stay stable.',
                                   'Before concerns source-time eligibility, not historical ingestion state.'])
        for history, key in ((False, 'current'), (True, 'history')):
            pages, holds = [], []
            for uid in node_uuids:
                if self.max_pages is not None and len(pages) >= self.max_pages:
                    holds.append(dict(node_uuid=uid, reason='explicit_page_cap_reached_before_subject_read'))
                    continue
                after, cursors, returned, baseline = None, set(), set(), None
                while True:
                    args = dict(node_uuids=[uid], kinds=kinds, limit_per_node=50, history=history,
                                before=before, group_assertions=False, verbose=True)
                    if after is not None:
                        args['after'] = after
                    page = await self.call('get_node_claims', args)
                    pages.append(page)
                    rows = page.get('results', [])
                    if len(rows) != 1 or rows[0].get('node_uuid') != uid:
                        raise ValueError('graph_state_subject_population_mismatch')
                    row = rows[0]
                    count = row.get('eligible_leaf_count')
                    image = dict(node=deepcopy(row.get('node')), available=row.get('available'), count=count)
                    if baseline is None:
                        baseline = image
                    elif image != baseline:
                        holds.append(dict(node_uuid=uid, reason='subject_metadata_or_population_changed_during_paging'))
                        break
                    if row.get('available') is not True:
                        holds.append(dict(node_uuid=uid, reason='subject_unavailable'))
                        break
                    if (row.get('node') or {}).get('uuid') != uid:
                        holds.append(dict(node_uuid=uid, reason='subject_metadata_identity_mismatch'))
                        break
                    ids = [claim['uuid'] for claim in row.get('claims', [])]
                    if len(ids) != len(set(ids)) or returned.intersection(ids):
                        holds.append(dict(node_uuid=uid, reason='repeated_record_during_paging'))
                        break
                    returned.update(ids)
                    if not row.get('truncated'):
                        if type(count) is not int or count < 0 or len(returned) != count:
                            holds.append(dict(node_uuid=uid, reason='final_unique_record_population_incomplete',
                                              unique_returned_count=len(returned), eligible_leaf_count=count))
                        break
                    cursor = row.get('next_cursor')
                    pin = digest(cursor)
                    if not ids or not cursor or pin in cursors or cursor == after:
                        holds.append(dict(node_uuid=uid, reason='missing_or_nonadvancing_cursor'))
                        break
                    if self.max_pages is not None and len(pages) >= self.max_pages:
                        holds.append(dict(node_uuid=uid, reason='explicit_page_cap_reached'))
                        break
                    cursors.add(pin)
                    after = cursor
            result[key] = dict(pages=pages, holds=holds)
            if holds:
                result['status'] = 'partial_hold'
        return result

    async def read_selected_bundle(self, node_uuids):
        """Open a selected cohort and its known originals in one code-owned read.

        The exact state pages remain intact. A source is eligible only because a
        returned claim cites its UUID; missing originals remain explicit holds.
        This removes the model's prerequisite choice of a second source tool.
        """
        state = await self.read_state(node_uuids)
        ids = list(dict.fromkeys(
            anchor['episode']
            for key in ('current', 'history')
            for page in state[key]['pages']
            for row in page.get('results', [])
            for claim in row.get('claims', [])
            for _, anchor in episode_references(claim)
            if isinstance(anchor.get('episode'), str) and anchor['episode']
        ))
        episodes, unavailable = [], []
        for offset in range(0, len(ids), 20):
            requested = ids[offset:offset + 20]
            reply = await self.call('get_source_episodes', dict(episode_uuids=requested))
            returned = reply.get('episodes', [])
            if not isinstance(returned, list):
                raise ValueError('selected_original_response_invalid')
            seen = [item.get('uuid') for item in returned if isinstance(item, dict)]
            if len(seen) != len(returned) or len(set(seen)) != len(seen) or set(seen) - set(requested):
                raise ValueError('selected_original_identity_mismatch')
            episodes.extend(returned)
            unavailable.extend(uid for uid in requested if uid not in seen)
        state['episodes'] = episodes
        state['requested_episode_uuids'] = ids
        state['unavailable_episode_uuids'] = unavailable
        if unavailable:
            state['status'] = 'partial_hold'
        return state
