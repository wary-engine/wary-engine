"""Shared record-owned project scope; membership navigation stays with each reader.

Annotation matching preserves exact stored spelling. Accepted aliases extend the
token set; fuzzy/case-insensitive selection of projects is a separate operation.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
from uuid import UUID

if __package__:
    from wary.recall import node_reads
    from wary.intake import owner
else:
    from wary.recall import node_reads
    from wary.intake import owner

PREVIEW_LIMIT = 10  # Response transport only; never limits resolution or record candidates.
ROLLOUT_ENV = 'WARY_PROJECT_SCOPE'


def enabled():
    return owner.env('PROJECT_SCOPE', 'on') == 'on'


def disabled(project):
    return dict(requested=project, status='disabled', rollout=ROLLOUT_ENV,
                message='Optional project-scoped search is not enabled in this reader process.')


def request(project):
    """Validate before graph access; UUID syntax selects identity, other text is dossier focus."""
    if project is None:
        return None
    if not isinstance(project, str) or not project.strip() or '\x00' in project:
        raise ValueError('Project must be a nonempty name/alias focus or UUID string.')
    value = project.strip()
    try:
        return 'uuid', str(UUID(value))
    except ValueError:
        return 'dossier_focus', value.lower()


def _selected(projects, selector, needle):
    if selector == 'uuid':
        return [p for p in projects if p['uuid'] == needle]
    return [p for p in projects if any(needle in name.lower() for name in [p['name'], *p['aliases']])]


def resolve_rows(project, projects, *, group):
    """Resolve the supplied group inventory, without changing exact annotation spelling."""
    selector, needle = request(project)
    catalogue = context(projects)
    selected = _selected(catalogue['resolved'], selector, needle)
    scope = context(selected)
    ids = set(scope['ids'])
    collisions = []
    for name in scope['names']:
        other = [p['uuid'] for p in catalogue['resolved'] if p['uuid'] not in ids
                 and name in [p['name'], *p['aliases']]]
        if other:
            selected_ids = [p['uuid'] for p in selected if name in [p['name'], *p['aliases']]]
            collisions.append(dict(name=name, selected_count=len(selected_ids), selected_ids=selected_ids[:PREVIEW_LIMIT],
                                   selected_truncated=len(selected_ids) > PREVIEW_LIMIT,
                                   other_count=len(other), other_ids=other[:PREVIEW_LIMIT],
                                   other_truncated=len(other) > PREVIEW_LIMIT))
    # Keep the complete set for leaf qualification. The transport preview below is never an eligibility input.
    scope['annotation_collision_names'] = [c['name'] for c in collisions]
    digest = hashlib.sha256(json.dumps(dict(group=group, **scope), ensure_ascii=False,
                                       sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
    summary = dict(requested=project, selector=selector, status=('resolved' if selector == 'uuid' else 'resolved_set')
                   if selected else 'unresolved', mode='record', resolved_count=len(selected), digest=digest,
                   preview=scope['resolved'][:PREVIEW_LIMIT], preview_limit=PREVIEW_LIMIT,
                   truncated=len(selected) > PREVIEW_LIMIT,
                   annotation_ambiguity=dict(count=len(collisions), preview=collisions[:PREVIEW_LIMIT],
                                             truncated=len(collisions) > PREVIEW_LIMIT),
                   annotation_matching=owner.schema_text('exact stored project_names against selected names and accepted wary_aliases; case-sensitive'),
                   subject_only='PART_OF navigation does not establish record ownership',
                   inspect_graph=dict(view='projects', focus=project.strip() if selector == 'dossier_focus' else
                                      (selected[0]['name'] if selected else ''), offset=0, limit=100),
                   snapshot='request-local project inventory; candidate channels are separate read queries')
    return scope, summary


async def resolve(driver, group, project):
    selector, needle = request(project)
    if node_reads.supports_catalog(driver):
        catalog = await node_reads.catalog_for_group(driver, group)
        return resolve_rows(project, catalog.projects, group=group)
    rows, _, _ = await driver.execute_query(
        owner.schema_text('MATCH (p:Entity {group_id:$group}) WHERE p:Project OR p:Topic '
        'RETURN p.uuid AS uuid, p.name AS name, coalesce(p.wary_aliases, []) AS aliases'), group=group, routing_='r')
    catalogue = context([dict(row) for row in rows])['resolved']
    selected = _selected(catalogue, selector, needle)
    if not selected:
        return resolve_rows(project, [], group=group)
    # Publication can traverse source evidence. Restrict it to direct matches and possible annotation collisions.
    names = {name for row in selected for name in (row['name'], *row['aliases'])}
    candidates = [row['uuid'] for row in catalogue if names.intersection([row['name'], *row['aliases']])]
    published, _, _ = await driver.execute_query(
        'UNWIND $uuids AS uuid MATCH (p:Entity {group_id:$group, uuid:uuid}) '
        'WITH p WHERE (p:Project OR p:Topic) AND ' + node_reads.published_node('p') + owner.schema_text(' '
        'RETURN p.uuid AS uuid, p.name AS name, coalesce(p.wary_aliases, []) AS aliases'),
        group=group, uuids=candidates, routing_='r')
    return resolve_rows(project, [dict(row) for row in published], group=group)


def context(projects):
    """Build deterministic scope from already resolved, group-filtered graph nodes."""
    resolved = {}
    for row in projects:
        uid, name = row.get('uuid'), row.get('name')
        aliases = row.get('aliases', row.get(owner.prop('aliases'))) or []
        if not isinstance(uid, str) or not uid or not isinstance(name, str) or not name:
            raise ValueError('Project scope requires original UUIDs and names')
        if not isinstance(aliases, (list, tuple)) or any(not isinstance(a, str) for a in aliases):
            raise ValueError('Project aliases must retain their stored string values')
        node = dict(uuid=uid, name=name, aliases=sorted(set(aliases)))
        if uid in resolved and resolved[uid] != node:
            raise ValueError('Conflicting snapshots of one project UUID')
        resolved[uid] = node
    rows = [resolved[uid] for uid in sorted(resolved)]
    return dict(ids=[p['uuid'] for p in rows],
                names=sorted({n for p in rows for n in [p['name'], *p['aliases']]}),
                resolved=rows)


def owns(scope, start_uuid, end_uuid, project_names):
    """An endpoint or this record's own annotation establishes record scope."""
    return (start_uuid in scope['ids'] or end_uuid in scope['ids']
            or any(name in scope['names'] for name in project_names or []))


def match(scope, start_uuid, end_uuid, project_names):
    """Qualify an already eligible scoped leaf without changing its annotations or filtering ambiguity."""
    endpoint = start_uuid in scope['ids'] or end_uuid in scope['ids']
    matched = sorted(set(project_names or []) & set(scope['names']))
    if not endpoint and not matched:
        raise ValueError('Cannot qualify a record outside the resolved project scope')
    collided = sorted(set(matched) & set(scope.get('annotation_collision_names') or []))
    ambiguous = bool(collided) and not endpoint
    return dict(route='endpoint' if endpoint else 'ambiguous_annotation' if ambiguous else 'annotation',
                matched_annotation_names=matched, ambiguous=ambiguous, collided_names=collided)


def tokens_expression(projects='projects'):
    """Cypher token union for internal query fragments; values never interpolated."""
    return owner.schema_text(f'reduce(names = [], p IN {projects} | names + [p.name] + coalesce(p.wary_aliases, []))')


def owned_expression(*, edge='r', start='a.uuid', end='b.uuid',
                     ids='$ids', names='$names'):
    """One endpoint/annotation predicate, composed with caller eligibility rules.

    Arguments are internal query fragments, never values from a tool request.
    """
    return (f'({start} IN {ids} OR {end} IN {ids} OR '
            f'any(n IN coalesce({edge}.project_names, []) WHERE n IN {names}))')
