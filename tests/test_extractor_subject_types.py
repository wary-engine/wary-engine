"""Single-source SUBJECT_TYPES parity across every extraction layer and clean-room lens."""
from wary.extract import contract_extract, layer_open, layer_standing, lenses, principles_extract
from wary.graph import records


def test_general_extractors_share_canonical_subject_types():
    canonical = list(records.SUBJECT_TYPES)
    assert 'Possession' in canonical and 'Service' in canonical

    assert contract_extract.SUBJECT_TYPES == canonical
    assert layer_standing.SUBJECT_TYPES == canonical

    standing_enum = layer_standing.schema(layer_standing.KINDS)['properties']['records']['items']['properties']['subject_type']['enum']
    assert standing_enum == canonical

    open_enum = layer_open.schema(['QUESTION'])['properties']['records']['items']['properties']['subject_type']['enum']
    assert open_enum == canonical

    principles_enum = principles_extract.schema(['PRINCIPLE'])['properties']['records']['items']['properties']['subject_type']['enum']
    assert principles_enum == canonical


def test_registered_lenses_use_subsets_of_canonical_subject_types():
    canonical = set(records.SUBJECT_TYPES)
    assert lenses.LENS_SPECS
    for name, spec in lenses.LENS_SPECS.items():
        assert spec.allowed_subject_types, f'lens {name!r} has empty allowed_subject_types'
        assert set(spec.allowed_subject_types) <= canonical, (
            f'lens {name!r} declares unknown subject types: {set(spec.allowed_subject_types) - canonical}'
        )
