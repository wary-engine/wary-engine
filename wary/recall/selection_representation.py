"""Shared opt-in qualification view; never stored or silently summarized.

Fields are the complete semantic set used by the compact review specimens.
This exposes evidence to a selector; it is not an applicability policy.
"""
import json
from pathlib import Path
import sys


if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner

SEMANTIC=('kind','statement','project_names','conditions','actor','actor_role','authored_by',
          'stance','uncertainty','reason','decided_by','decided_at','valence',
          'adoption','changes','relations','valid_at','invalid_at','current')
SHARED=('adds','renamed','content_revision')


def mode():
    value=owner.env('SELECTION_REPRESENTATION','legacy')
    if value not in ('legacy','qualified'):
        raise ValueError('WARY_SELECTION_REPRESENTATION must be legacy or qualified')
    return value


def qualified_record(record):
    return dict(**{k:record.get(k) for k in SEMANTIC},
                **{k:record.get(k) for k in ('uuid','record','logical','contract','identity','lineage')},
                evidence=record.get('evidence',[]),source_ref=record.get('source_ref'),
                extraction=record.get('extraction'),
                # Shared read (2026-11-09): only on a record that has them, so other views are unchanged.
                **{k:record[k] for k in SHARED if record.get(k)})


def text(record):
    """Model view, with exact semantic values and source text, no UUID tax.

    Full evidence identities/extraction run IDs stay in the original candidate
    and qualified_record audit view. Repeating those IDs per quote can exceed
    MiniLM's existing 512-token window before it sees the actual evidence.
    No evidence wording, conditions or uncertainty is summarized or clipped.
    """
    payload={k:record.get(k) for k in SEMANTIC if record.get(k) not in (None,'',[])}
    evidence=[]
    for item in record.get('evidence',[]):
        view={k:v for k,v in item.items() if k not in ('source','native_id','episode','message')}
        if item.get('source') and item['source']!=record.get('source_ref'):
            view['source']=item['source']
        evidence.append(view)
    payload['evidence']=evidence
    for k in SHARED:  # shared read: lens readings and a rename are part of what the record says
        if record.get(k) and k!='content_revision':
            payload[k]=record[k]
    payload['source_ref']=record.get('source_ref')
    extraction=record.get('extraction') or {}
    payload['extraction']={k:extraction.get(k) for k in ('model','review')}
    return json.dumps(payload,ensure_ascii=False,separators=(',',':'))


def order_mode():
    value=owner.env('SELECTION_ORDER','legacy')
    if value not in ('legacy','verdict'):
        raise ValueError('WARY_SELECTION_ORDER must be legacy or verdict')
    return value


def verdict_order(candidates, passed):
    """Keep existing parser/eligibility; optional ordering uses its actual list."""
    value=order_mode()
    chosen={c['record'] for c in passed}
    if value=='legacy':
        return [c for c in candidates if c['record'] in chosen]
    by_record={c['record']:c for c in candidates}
    order=dict.fromkeys(c['record'] for c in passed)
    return [by_record[key] for key in order if key in by_record]
