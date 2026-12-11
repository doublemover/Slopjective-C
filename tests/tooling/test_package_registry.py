from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path

import pytest

from scripts.objc3c_toolchain import binary_packages as packages
from scripts.objc3c_toolchain import package_registry as registry


def test_publication_keeps_earlier_index_bytes_after_rotation(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source.mkdir()
    hosted = tmp_path / 'registry'
    first_lock, second_lock = 'a' * 64, 'b' * 64

    def inspect(_source, _expected, _selections):
        return {'sdk_seal': 'c' * 64, 'target': 'x86_64-unknown-linux-gnu', 'optimization': 'O2',
                'modules': [{'module': {'canonical_name': 'fixture.Top', 'package_identity': 'top-v1'}}]}

    def export(_source, expected, output):
        payload = bytes.fromhex(expected)
        output.write_bytes(payload)
        return {'archive_sha256': sha256(payload).hexdigest()}

    monkeypatch.setattr(packages, 'inspect', inspect)
    monkeypatch.setattr(packages, 'export_archive', export)
    first = registry.publish(source, first_lock, hosted)
    index_path = Path(first['index'])
    snapshot = Path(first['snapshot'])
    first_data = index_path.read_bytes()
    assert snapshot.read_bytes() == first_data

    # Existing deployments may already have pinned a pre-snapshot index.
    legacy_data = json.dumps(json.loads(first_data), indent=2).encode()
    index_path.write_bytes(legacy_data)
    legacy_lock = sha256(legacy_data).hexdigest()
    second = registry.publish(source, second_lock, hosted)
    assert second['index_sha256'] != first['index_sha256']
    assert snapshot.read_bytes() == first_data
    assert (hosted / f'index-{legacy_lock}.json').read_bytes() == legacy_data
    assert set(registry.load_index(index_path.read_bytes())['packages']) == {first_lock, second_lock}
    assert Path(second['snapshot']).read_bytes() == index_path.read_bytes()
    assert packages.digest(Path(first['archive'])) == first['archive_sha256']
    assert registry.publish(source, second_lock, hosted) == second

    # A damaged immutable snapshot stays available for inspection.
    Path(second['snapshot']).write_bytes(b'damaged snapshot')
    with pytest.raises(ValueError, match='existing registry index differs'):
        registry.publish(source, second_lock, hosted)
    assert Path(second['snapshot']).read_bytes() == b'damaged snapshot'


def test_registry_rejects_duplicate_index_fields():
    data = b'{"schema":"objc3c.package-registry.v1","packages":{},"packages":{}}'
    with pytest.raises(ValueError, match='duplicate package registry field: packages'):
        registry.load_index(data)


def test_offline_replay_requires_an_installed_directory(tmp_path, monkeypatch):
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    package = 'a' * 64
    seal = 'b' * 64
    target = 'x86_64-unknown-linux-gnu'
    entry = {'archive_sha256': 'c' * 64, 'archive_bytes': 1, 'sdk_seal': seal, 'target': target,
             'optimization': 'O0', 'modules': {'fixture.Top': 'top-v1'}}
    index = json.dumps({'schema': registry.SCHEMA, 'packages': {package: entry}}).encode()
    index_lock = sha256(index).hexdigest()
    store = tmp_path / 'store'
    cache = store / '.registry'
    cache.mkdir(parents=True)
    (cache / f'{index_lock}.json').write_bytes(index)
    (store / package).write_bytes(b'archive at the installed package path')
    monkeypatch.setattr(packages, 'sdk_identity', lambda _: {'seal_sha256': seal, 'target': target})

    with pytest.raises(ValueError, match='cached registry package must be a verified directory'):
        registry.fetch(sdk, 'https://example.invalid/index.json', index_lock, package,
                       [('fixture.Top', 'top-v1')], store, offline=True)
