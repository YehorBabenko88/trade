"""Source membership remains reviewable for PORT and owner-decision paths alike."""
import csv,json,pathlib,re
ROOT=pathlib.Path(__file__).resolve().parents[1]
DOC=ROOT/'docs/donor-research-20261213'

def test_all_assigned_triage_rows_have_source_blobs():
    with (DOC/'triage-codex-research.tsv').open(encoding='utf-8',newline='') as f:
        rows=list(csv.DictReader(f,delimiter='\t'))
    assert len(rows)==83
    membership=json.loads((DOC/'triage-source-membership.json').read_text(encoding='utf-8'))['paths']
    for row in rows:
        blobs=row['source_blobs'].split(';')
        assert all(re.fullmatch('[a-f0-9]{40}',blob) for blob in blobs),row['path']
        assert set(blobs)<= {item['blob'] for item in membership[row['path']]}
        assert row['source_blob_scope'] in ('PORTED_VARIANT','ALL_AVAILABLE_DONOR_BRANCH_VARIANTS')

def test_source_membership_has_exact_branch_commit_witnesses():
    membership=json.loads((DOC/'triage-source-membership.json').read_text(encoding='utf-8'))['paths']
    for path,variants in membership.items():
        assert variants,path
        for variant in variants:
            assert variant['references'],path
            for ref in variant['references']:
                assert ref['branch'] and re.fullmatch('[a-f0-9]{40}',ref['commit'])
