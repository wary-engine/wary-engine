"""Exchange boundary cases; real source/projection proof is in the run receipt."""
import json
from pathlib import Path

import pytest

from wary.graph import record_exchange as exchange, records
from wary.intake import owner, personal_sources


@pytest.mark.parametrize('name', ['../secret', '/absolute', 'C:/secret', 'a\\..\\b', 'a/./b',
    'a//b', 'a/b.', 'a/b ', 'a:stream', ''])
def test_payload_paths_cannot_escape_or_alias(tmp_path, name):
    with pytest.raises(ValueError):
        exchange.member(tmp_path, name)


def test_normal_member_and_atomic_receipt(tmp_path):
    path = exchange.member(tmp_path, 'source/transcript.jsonl')
    assert path == tmp_path / 'source/transcript.jsonl'
    receipt = tmp_path / 'receipts/import.json'
    exchange.atomic_json(receipt, {'status': 'preview'})
    assert json.loads(receipt.read_text()) == {'status': 'preview'}


def test_torn_checkpoint_never_means_new_source(monkeypatch, tmp_path):
    path = tmp_path / 'projected.jsonl'
    path.write_text('{"ref":"source"}\n{"status":')
    monkeypatch.setattr(records, 'record_path', lambda group: path)
    with pytest.raises(ValueError):
        exchange.canonical_rows('wary-dev-exchange')


def test_competing_full_extraction_is_held(monkeypatch):
    monkeypatch.setattr(exchange, 'canonical_rows', lambda group: [
        dict(ref='source', revision='old', status='committed')])
    with pytest.raises(ValueError, match='competing source revision'):
        exchange.import_plan(dict(ref='source', revision='new'), {}, {}, group='wary-dev-exchange')


def test_duplicate_does_not_reactivate_old_revision(monkeypatch):
    monkeypatch.setattr(exchange, 'canonical_rows', lambda group: [
        dict(ref='source', revision='old', status='committed'),
        dict(ref='source', revision='new', status='committed')])
    assert exchange.import_plan(dict(ref='source', revision='old'), {}, {}, group='wary-dev-exchange') == 'already_committed'


def test_unfinished_other_revision_blocks_import(monkeypatch):
    monkeypatch.setattr(exchange, 'canonical_rows', lambda group: [
        dict(ref='source', revision='other', status='planned')])
    with pytest.raises(ValueError, match='incomplete canonical projection'):
        exchange.import_plan(dict(ref='source', revision='new'), {}, {}, group='wary-dev-exchange')


def test_exact_failed_revision_can_resume(monkeypatch):
    monkeypatch.setattr(exchange, 'canonical_rows', lambda group: [
        dict(ref='source', revision='new', status='planned')])
    monkeypatch.setattr(personal_sources, 'sources', lambda refs: iter([]))
    assert exchange.import_plan(dict(ref='source', revision='new'), {}, {}, group='wary-dev-exchange') == 'ready'


def manifest():
    return dict(schema=exchange.SCHEMA,
        owner=dict(name=owner.owner_name(), role=owner.owner_role(), schema_prefix=owner.schema_prefix()),
        files={'source/transcript.jsonl': {'sha256': exchange.sha(b'original'), 'bytes': 8}},
        source='source/transcript.jsonl', accepted='artifact/accepted.json')


def test_tampered_bytes_refused_before_source_parse(tmp_path):
    exchange.atomic_json(tmp_path / 'manifest.json', manifest())
    (tmp_path / 'source').mkdir()
    (tmp_path / 'source/transcript.jsonl').write_bytes(b'tampered')
    with pytest.raises(ValueError, match='hash/size'):
        exchange.verify_bundle(tmp_path)


def test_unlisted_payload_is_not_carried_into_private_store(tmp_path):
    exchange.atomic_json(tmp_path / 'manifest.json', manifest())
    (tmp_path / 'unlisted-private-file').write_text('')
    with pytest.raises(ValueError, match='unlisted'):
        exchange.verify_bundle(tmp_path)


def test_owner_mismatch_refused_before_payload_read(tmp_path):
    document = manifest()
    document['owner']['name'] += '-different'
    exchange.atomic_json(tmp_path / 'manifest.json', document)
    with pytest.raises(ValueError, match='owner'):
        exchange.verify_bundle(tmp_path)


def test_missing_screen_list_is_not_silently_ignored(tmp_path):
    with pytest.raises(ValueError, match='screen list'):
        exchange._screen('', {}, {}, tmp_path / 'missing')


def test_comments_only_screen_file_refused_in_record_exchange(tmp_path, monkeypatch):
    monkeypatch.delenv('WARY_SCRUB_PATTERNS', raising=False)
    monkeypatch.delenv('WARY_ALLOW_NO_SCREEN_RULES', raising=False)
    empty_screen = tmp_path / 'screen.txt'
    empty_screen.write_text('# comment only\n', encoding='utf-8')
    with pytest.raises(ValueError, match='zero active rules'):
        exchange._screen('hello', {'raw': 'hello', 'cleaner': lambda s: s}, {}, empty_screen)
    empty_screen.write_text('policy: no-confidential-rules\n', encoding='utf-8')
    exchange._screen('hello', {'raw': 'hello', 'cleaner': lambda s: s}, {}, empty_screen)


def test_cli_exposes_transfer_and_refresh():
    from wary import cli
    assert ('exchange', 'wary.graph.record_exchange', 'main',
        'Transfer accepted records and refresh canonical graph snapshots') in cli.OPS_COMMANDS
