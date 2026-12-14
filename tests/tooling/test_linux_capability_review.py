import hashlib
import json
from pathlib import Path

import pytest

from scripts.objc3c_toolchain import linux_capability_review as review
from scripts.objc3c_toolchain.generate_features import AUTHORITY, PROFILES, generated
from scripts.objc3c_toolchain.qualify_linux_capabilities import (
    BEHAVIOR_FEATURES, BEHAVIOR_OUTPUT, LANGUAGES, OPTIMIZATIONS, OWNERSHIP, RUNTIME,
    behavior_commands, consumer, query_command,
)
from scripts.objc3c_toolchain.sdk_example import digest


@pytest.fixture
def matrix(tmp_path):
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / 'docs/releases/preview-manifest.json').read_bytes())
    fixture = root / 'tests/clang_foundation/installed_sdk/preview-language.objc3'
    _, view = generated(json.loads(AUTHORITY.read_bytes()))
    view = json.loads(view)
    sdk = Path('/opt/published sdk')
    for host, archive in manifest['archives'].items():
        directory = tmp_path / ('published-capability-queries-' + host.removeprefix('linux-'))
        directory.mkdir()
        (directory / 'catalog.json').write_bytes(AUTHORITY.read_bytes())
        target = archive['target']
        report = {
            'schema': 'objc3c.linux-installed-capability-queries.v2', 'status': 'PASS', 'effective_uid': 65534,
            'target': target, 'runtime': RUNTIME, 'sdk_seal': archive['seal_sha256'],
            'source_build_id': archive['source_build_id'], 'compiler_sha256': 'c' * 64,
            'authority_sha256': view['authority_sha256'],
            'release': {'tag': manifest['tag'], 'revision': manifest['revision'], 'archive_sha256': archive['sha256']},
            'commands': [
                {'language': language, 'profile': profile, 'features': consumer(view, target, profile)[1],
                 'source_sha256': hashlib.sha256(consumer(view, target, profile)[0].encode()).hexdigest(),
                 'argv': query_command(sdk, target, language, standard, profile)}
                for language, standard in LANGUAGES for profile in (*PROFILES, None)
            ],
            'behavior': {
                'features': list(BEHAVIOR_FEATURES), 'fixture_sha256': digest(fixture),
                'commands': [
                    {'language': language, 'optimization': opt, 'ownership': ownership,
                     'argv': behavior_commands(sdk, target, language, standard, opt, ownership),
                     'stdout': BEHAVIOR_OUTPUT, 'executable_sha256': 'b' * 64}
                    for language, standard in LANGUAGES for opt in OPTIMIZATIONS for ownership in OWNERSHIP
                ],
            },
        }
        (directory / 'queries.json').write_text(json.dumps(report))
    return manifest, tmp_path, fixture


def test_install_review_requires_complete_published_pair(matrix):
    manifest, directory, fixture = matrix
    report = review.assemble(*matrix)
    assert report['status'] == 'READY_FOR_REVIEW'
    assert set(report['archives']) == set(manifest['archives'])
    assert {row['behavior_modes'] for row in report['archives'].values()} == {8}
    assert {row['query_modes'] for row in report['archives'].values()} == {10}
    summary = review.summary(report)
    assert 'strict-concurrency | None' in summary
    assert BEHAVIOR_OUTPUT in summary
    for row in report['archives'].values():
        assert row['archive_sha256'] in summary
        assert row['profiles']['compatibility'] == list(BEHAVIOR_FEATURES)
        assert len(row['executions']) == 8
        for run in row['executions']:
            assert OWNERSHIP[run['ownership']] in run['argv'][0]
    (directory / 'published-capability-queries-aarch64').rename(directory / 'unrelated')
    with pytest.raises(ValueError, match='exactly both native'):
        review.assemble(manifest, directory, fixture)


@pytest.mark.parametrize('mutant, diagnostic', [
    ('archive', 'published archive'),
    ('root', 'unprivileged'),
    ('source', 'assertions differ'),
    ('ownership', 'behavior result differs'),
    ('missing_mrc', 'unexpected modes'),
    ('query', 'assertions differ'),
    ('fixture', 'matching behavior witness'),
    ('duplicate', 'unexpected modes'),
    ('execution', 'behavior result differs'),
])
def test_install_review_rejects_incomplete_or_mismatched_evidence(matrix, mutant, diagnostic):
    _, directory, _ = matrix
    path = directory / 'published-capability-queries-aarch64/queries.json'
    report = json.loads(path.read_bytes())
    if mutant == 'archive':
        report['release']['archive_sha256'] = '0' * 64
    elif mutant == 'root':
        report['effective_uid'] = 0
    elif mutant == 'source':
        report['commands'][0]['source_sha256'] = '0' * 64
    elif mutant == 'ownership':
        args = report['behavior']['commands'][1]['argv'][0]
        args[args.index('-fno-objc-arc')] = '-fobjc-arc'
    elif mutant == 'missing_mrc':
        report['behavior']['commands'] = [row for row in report['behavior']['commands']
                                          if row['ownership'] == 'arc']
    elif mutant == 'query':
        report['commands'][0]['features'][0]['advertised'] = False
    elif mutant == 'fixture':
        report['behavior']['fixture_sha256'] = '0' * 64
    elif mutant == 'duplicate':
        report['behavior']['commands'][-1] = report['behavior']['commands'][0]
    else:
        report['behavior']['commands'][0]['stdout'] = 'wrong result\n'
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match=diagnostic):
        review.assemble(*matrix)


def test_relocated_bundle_replays_and_rejects_stale_results(matrix, monkeypatch, capsys):
    manifest, directory, fixture = matrix
    bundle = directory / 'extracted bundle'
    evidence = bundle / 'evidence'
    evidence.mkdir(parents=True)
    for path in directory.glob('published-capability-queries-*'):
        path.rename(evidence / path.name)
    (bundle / 'preview-manifest.json').write_text(json.dumps(manifest))
    (bundle / fixture.name).write_bytes(fixture.read_bytes())
    monkeypatch.chdir(bundle)
    monkeypatch.setattr('sys.argv', ['review', '--manifest', 'preview-manifest.json',
                                   '--fixture', fixture.name, '--evidence', 'evidence',
                                   '--output', 'review.json', '--print-summary'])
    review.main()
    report = Path('review.json')
    original = report.read_bytes()
    markdown = capsys.readouterr().out
    assert markdown == review.summary(json.loads(original))
    review.main()
    assert report.read_bytes() == original
    assert capsys.readouterr().out == markdown

    Path(fixture.name).write_text('changed')
    with pytest.raises(SystemExit) as failure:
        review.main()
    assert failure.value.code == 1
    assert not report.exists()
    assert not capsys.readouterr().out
