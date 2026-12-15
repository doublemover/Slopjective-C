from __future__ import annotations

import copy
from functools import partial
from hashlib import sha256
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from threading import Barrier, Thread
import zipfile

import pytest

from scripts.objc3c_toolchain import binary_packages as packages
from scripts.objc3c_toolchain import package_registry as registry
from scripts.objc3c_toolchain import source_graph as graph


def test_installed_shared_library_accepts_one_versioned_soname_without_a_development_link(tmp_path):
    library = tmp_path / 'libLLVM.so.23.1'
    library.write_bytes(b'current LLVM')
    assert packages.installed_shared_library(tmp_path, 'libLLVM.so') == library

    (tmp_path / 'libLLVM.so.23').symlink_to(library.name)
    assert packages.installed_shared_library(tmp_path, 'libLLVM.so') == library


def test_installed_shared_library_rejects_ambiguous_missing_and_escaped_products(tmp_path):
    assert packages.find_installed_shared_library(tmp_path, 'libLLVM.so') is None
    with pytest.raises(ValueError, match='missing or ambiguous'):
        packages.installed_shared_library(tmp_path, 'libLLVM.so')
    for version in ('23.1', '24.0'):
        (tmp_path / ('libLLVM.so.' + version)).write_bytes(version.encode())
    with pytest.raises(ValueError, match='missing or ambiguous'):
        packages.installed_shared_library(tmp_path, 'libLLVM.so')
    outside = tmp_path.parent / 'libLLVM.so.25.0'
    outside.write_bytes(b'outside')
    (tmp_path / 'libLLVM.so').symlink_to(outside)
    with pytest.raises(ValueError, match='escapes'):
        packages.installed_shared_library(tmp_path, 'libLLVM.so')


def test_optional_installed_shared_library_rejects_broken_links(tmp_path):
    (tmp_path / 'libLLVM.so').symlink_to('missing.so.23')
    with pytest.raises(ValueError, match='broken link'):
        packages.find_installed_shared_library(tmp_path, 'libLLVM.so')


def package_cli(tmp_path, root_mode, command):
    repo = Path(__file__).resolve().parents[2]
    env = {**os.environ, 'PYTHONPATH': str(repo)}
    env.pop('OBJC3C_SDK_ROOT', None)
    selected = tmp_path / 'out/toolchains/linux-sdk/current'
    arguments = [sys.executable, '-B', '-m', 'scripts.objc3c_toolchain', 'packages']
    if root_mode == 'explicit':
        env['OBJC3C_SDK_ROOT'] = str(tmp_path / 'ignored-sdk')
        selected = tmp_path / 'explicit-sdk'
        arguments += ['--sdk-root', str(selected)]
    elif root_mode == 'environment':
        selected = tmp_path / 'environment-sdk'
        env['OBJC3C_SDK_ROOT'] = str(selected)
    selected.parent.mkdir(parents=True, exist_ok=True)
    return subprocess.run([*arguments, *map(str, command)], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=30), selected


@pytest.mark.parametrize('root_mode', ['explicit', 'environment', 'default'])
@pytest.mark.parametrize('command', ['publish', 'consume'])
def test_repository_cli_selects_sdk_with_controlled_diagnostics(tmp_path, root_mode, command):
    if command == 'publish':
        args = ['publish', '--build-dir', tmp_path / 'build', '--store', tmp_path / 'store']
    else:
        args = ['consume', '--package', tmp_path / 'package', '--content-sha256', 'a' * 64,
                '--application', tmp_path / 'app.json', '--output-dir', tmp_path / 'output']
    result, selected = package_cli(tmp_path, root_mode, args)
    assert result.returncode == 1
    assert f'binary package {command} failed:' in result.stderr
    assert str(selected) in result.stderr
    assert 'Traceback' not in result.stderr and 'NameError' not in result.stderr


@pytest.mark.parametrize('root_mode', ['explicit', 'environment', 'default'])
def test_repository_cli_installs_without_sdk(bundle, tmp_path, root_mode):
    source, manifest, expected = bundle
    result, _ = package_cli(tmp_path, root_mode, [
        'install', '--package', source, '--content-sha256', expected,
        '--store', tmp_path / 'installed'])
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report['status'] == 'PASS'
    assert packages.verify_package(Path(report['package']), expected) == manifest


@pytest.fixture
def bundle(tmp_path):
    root = tmp_path / "binary package 'with spaces"
    root.mkdir()
    rows = []
    for name, dependencies in [('fixture.Leaf', []), ('fixture.Top', [{'name': 'fixture.Leaf', 'package': 'leaf-v1', 'visibility': 'public'}])]:
        identity = {'canonical_name': name, 'extension_abi': 'objc3-extension-abi-13:pinned',
                    'language_profile': 'objc3=enabled;arc=true;language=objective-c++;standard=c++20;blocks=true',
                    'language_revision': '202610', 'package_identity': 'leaf-v1' if name.endswith('Leaf') else 'top-v1',
                    'runtime_abi': 'gnustep-2.2;arc', 'semantic_fingerprint': 'a' * 64,
                    'target_triple': 'x86_64-unknown-linux-gnu'}
        directory = root / 'modules' / name
        directory.mkdir(parents=True)
        (directory / 'module.o').write_bytes(b'native-object')
        (directory / (name + '.objc3i')).write_text('int api(void);')
        native_dependencies = [{'module': next(row['module'] for row in rows if row['module']['canonical_name'] == edge['name']),
                                'public_import': edge['visibility'] == 'public',
                                'reexported': edge['visibility'] == 'public'} for edge in dependencies]
        (directory / (name + '.objc3i.json')).write_text(json.dumps({'schema_id':'objc3c.semantic-interface.v2','schema_major':2,'schema_minor':2,'declarations':[{'kind':'Function','qualified_name':'api','export_root':'api'}],'ownership_projection':'','module': identity, 'dependencies': native_dependencies}))
        rows.append({'language': 'objective-c++', 'standard': 'c++20', 'ownership': 'arc', 'provider_ownership': 'arc', 'exports': ['*'],
                     'module': identity, 'dependencies': dependencies,
                     'artifacts': {path.relative_to(root).as_posix(): packages.digest(path) for path in directory.iterdir()}})
    manifest = {'schema': packages.SCHEMA, 'sdk_seal': 'b' * 64, 'target': 'x86_64-unknown-linux-gnu',
                'optimization': 'O2', 'packages': rows}
    (root / 'package.json').write_text(json.dumps(manifest))
    return root, manifest, packages.content_hash(manifest)


@pytest.mark.parametrize('damage', [None, 'missing', 'extra', 'duplicate', 'empty', 'old-schema'])
def test_selected_exports_bind_native_public_roots(bundle, tmp_path, damage):
    source, manifest, _ = bundle
    for row in manifest['packages']:
        row['exports'] = ['Answer', 'answer']
        name = row['module']['canonical_name']
        path = source / f'modules/{name}/{name}.objc3i.json'
        sidecar = json.loads(path.read_text())
        sidecar['declarations'] = [{'kind': 'Typedef', 'qualified_name': 'Answer', 'export_root': 'Answer'},
                                   {'kind': 'Function', 'qualified_name': 'answer', 'export_root': 'answer'},
                                   {'kind': 'Field', 'qualified_name': 'member', 'export_root': 'Answer'}]
        path.write_text(json.dumps(sidecar))
        row['artifacts'][str(path.relative_to(source))] = packages.digest(path)
    row = manifest['packages'][0]
    if damage == 'missing':
        row['exports'] = ['answer']
    elif damage == 'extra':
        row['exports'].append('hidden')
    elif damage == 'duplicate':
        row['exports'].append('answer')
    elif damage == 'empty':
        row['exports'] = []
    elif damage == 'old-schema':
        manifest['schema'] = 'objc3c.binary-package.v2'
    (source / 'package.json').write_text(json.dumps(manifest))
    identity = packages.content_hash(manifest)
    if damage:
        with pytest.raises(ValueError, match='exports|schema'):
            packages.install(source, identity, tmp_path / 'store')
    else:
        assert packages.install(source, identity, tmp_path / 'store')['status'] == 'PASS'


def test_install_is_relocatable_idempotent_and_content_addressed(bundle, tmp_path):
    source, manifest, expected = bundle
    destination = tmp_path / 'installed'
    first = packages.install(source, expected, destination)
    second = packages.install(source, expected, destination)
    assert first == second
    assert Path(first['package']).name == expected
    moved = tmp_path / 'relocated'
    destination.rename(moved)
    assert packages.verify_package(moved / expected, expected) == manifest
    assert packages.closure(packages.package_rows(manifest), ['fixture.Top']) == ['fixture.Leaf', 'fixture.Top']
    assert packages.closure(packages.package_rows(manifest), ['fixture.Leaf']) == ['fixture.Leaf']


def test_archive_and_inspection_are_reproducible_and_need_no_sdk(bundle, tmp_path):
    source, manifest, identity = bundle
    directory = tmp_path / 'relocated source'
    shutil.copytree(source, directory)
    for path in directory.rglob('*'):
        if path.is_file():
            path.chmod(0o600)
            os.utime(path, (0, 0))
    (directory / 'package.json').write_bytes(packages.canonical_json(manifest))

    archive, replay = tmp_path / 'published.zip', tmp_path / 'replayed.zip'
    result, _ = package_cli(tmp_path, 'default', [
        'export', '--package', source, '--content-sha256', identity, '--output', archive])
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['archive_sha256'] == packages.digest(archive)
    packages.export_archive(directory, identity, replay)
    assert archive.read_bytes() == replay.read_bytes()
    with zipfile.ZipFile(archive) as package:
        assert package.namelist() == ['package.json', *sorted(packages.artifacts(manifest))]
        assert all(member.date_time == (1980, 1, 1, 0, 0, 0) and
                   member.external_attr >> 16 == stat.S_IFREG | 0o644
                   for member in package.infolist())

    outputs = []
    for path in (source, archive):
        result, _ = package_cli(tmp_path, 'default', [
            'inspect', '--package', path, '--content-sha256', identity, '--module', 'fixture.Top', 'top-v1'])
        assert result.returncode == 0, result.stderr
        outputs.append(result.stdout)
    assert outputs[0] == outputs[1]
    inspected = json.loads(outputs[0])
    assert inspected['roots'] == ['fixture.Top']
    assert inspected['modules'] == manifest['packages']
    selections = [('fixture.Top', 'top-v1'), ('fixture.Leaf', 'leaf-v1')]
    assert packages.inspect(archive, identity, selections) == packages.inspect(directory, identity, selections[::-1])
    assert packages.inspect(archive, identity, selections)['roots'] == ['fixture.Leaf', 'fixture.Top']
    with pytest.raises(ValueError, match='identity lock'):
        packages.inspect(archive, identity, [('fixture.Top', 'wrong-v1')])

    store = tmp_path / 'installed'
    result, _ = package_cli(tmp_path, 'default', [
        'install', '--package', archive, '--content-sha256', identity, '--store', store])
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == packages.install(archive, identity, store)
    assert packages.verify_package(store / identity, identity) == manifest
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o444
               for path in (store / identity).rglob('*') if path.is_file())


@pytest.mark.parametrize('defect,diagnostic', [
    ('missing', 'missing or unlisted'), ('extra', 'missing or unlisted'),
    ('duplicate', 'duplicate'), ('link', 'regular-file'), ('changed', 'artifact hash'),
    ('sidecar', 'sidecar differs'), ('lock', 'content identity'),
    ('manifest-key', 'duplicate key'),
])
def test_archive_admission_rejects_invalid_members_without_publishing(bundle, tmp_path, defect, diagnostic):
    source, manifest, identity = bundle
    contents = {name: (source / name).read_bytes() for name in packages.artifacts(manifest)}
    object_name = 'modules/fixture.Top/module.o'
    sidecar_name = 'modules/fixture.Top/fixture.Top.objc3i.json'
    if defect == 'missing':
        contents.pop(object_name)
    elif defect == 'extra':
        contents['../unexpected.o'] = b'unlisted'
    elif defect == 'changed':
        contents[object_name] += b'changed bytes'
    elif defect == 'sidecar':
        sidecar = json.loads(contents[sidecar_name])
        sidecar['module']['package_identity'] = 'other-v1'
        contents[sidecar_name] = json.dumps(sidecar).encode()
        manifest['packages'][1]['artifacts'][sidecar_name] = sha256(contents[sidecar_name]).hexdigest()
        identity = packages.content_hash(manifest)
    elif defect == 'lock':
        identity = '0' * 64
    metadata = packages.canonical_json(manifest)
    if defect == 'manifest-key':
        metadata = b'{"schema": "other", ' + metadata[1:]
    archive = tmp_path / 'rejected.zip'
    with zipfile.ZipFile(archive, 'w') as package:
        package.writestr('package.json', metadata)
        for name, content in contents.items():
            member = zipfile.ZipInfo(name)
            if name == object_name and defect == 'link':
                member.external_attr = (stat.S_IFLNK | 0o777) << 16
            package.writestr(member, content)
        if defect == 'duplicate':
            with pytest.warns(UserWarning, match='Duplicate name'):
                package.writestr(object_name, contents[object_name])
    store = tmp_path / 'installed'
    with pytest.raises(ValueError, match=diagnostic):
        packages.install(archive, identity, store)
    assert sorted(path.name for path in store.iterdir()) == ['.package.lock']
    assert not (tmp_path / 'unexpected.o').exists()
    with pytest.raises(ValueError, match=diagnostic):
        packages.inspect(archive, identity, [])


def test_truncated_archive_is_rejected_by_cli(bundle, tmp_path):
    source, _, identity = bundle
    archive = tmp_path / 'truncated.zip'
    packages.export_archive(source, identity, archive)
    archive.write_bytes(archive.read_bytes()[:-22])
    result, _ = package_cli(tmp_path, 'default', [
        'install', '--package', archive, '--content-sha256', identity, '--store', tmp_path / 'installed'])
    assert result.returncode == 1
    assert 'binary package install failed:' in result.stderr and 'Traceback' not in result.stderr
    assert not (tmp_path / 'installed' / identity).exists()


def test_hosted_registry_resolves_pinned_media_and_replays_offline(bundle, tmp_path, monkeypatch):
    source, manifest, identity = bundle
    hosted = tmp_path / 'hosted'
    publication = registry.publish(source, identity, hosted)
    assert registry.publish(source, identity, hosted) == publication
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    monkeypatch.setattr(packages, 'sdk_identity',
                        lambda _: {'seal_sha256': manifest['sdk_seal'], 'target': manifest['target']})
    store = tmp_path / 'installed'
    modules = [('fixture.Top', 'top-v1')]
    handler = partial(SimpleHTTPRequestHandler, directory=hosted)
    with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            url = f'http://127.0.0.1:{server.server_port}/index.json'
            pin = publication['index_sha256']
            with pytest.raises(ValueError, match='index SHA-256'):
                registry.fetch(sdk, url, '0' * 64, identity, modules, store)
            with pytest.raises(ValueError, match='module identity locks'):
                registry.fetch(sdk, url, pin, identity, [('fixture.Top', 'wrong')], store)
            archive = Path(publication['archive'])
            contents = archive.read_bytes()
            archive.write_bytes(contents[:-1])
            with pytest.raises(ValueError, match='size or SHA-256'):
                registry.fetch(sdk, url, pin, identity, modules, store)
            assert not (store / identity).exists()
            archive.write_bytes(contents)
            first = registry.fetch(sdk, url, pin, identity, modules, store)
        finally:
            server.shutdown()
            worker.join()
    assert not first['cache_hit']
    assert registry.fetch(sdk, url, pin, identity, modules, store, offline=True) == {**first, 'cache_hit': True}
    with pytest.raises(ValueError, match='pinned index in the cache'):
        registry.fetch(sdk, url, pin, identity, modules, tmp_path / 'empty', offline=True)


@pytest.mark.parametrize('damage', [
    'object', 'interface', 'sidecar', 'extra-file', 'extra-directory',
    'symbolic-file', 'symbolic-directory', 'symbolic-root', 'wrong-lock',
])
def test_install_rejects_damage_without_publishing(bundle, tmp_path, damage):
    root, manifest, expected = bundle
    directory = root / 'modules/fixture.Leaf'
    if damage in ('object', 'interface', 'sidecar'):
        name = {'object': 'module.o', 'interface': 'fixture.Leaf.objc3i', 'sidecar': 'fixture.Leaf.objc3i.json'}[damage]
        (directory / name).write_text('damaged')
    elif damage == 'extra-file':
        (root / 'unexpected').write_text('extra')
    elif damage == 'extra-directory':
        (directory / 'unexpected').mkdir()
    elif damage == 'symbolic-file':
        path = directory / 'module.o'
        external = tmp_path / 'external'
        path.rename(external)
        path.symlink_to(external)
    elif damage == 'symbolic-directory':
        original = root / 'modules'
        external = tmp_path / 'external'
        original.rename(external)
        original.symlink_to(external, target_is_directory=True)
    elif damage == 'symbolic-root':
        alias = tmp_path / 'alias'
        alias.symlink_to(root, target_is_directory=True)
        root = alias
    else:
        expected = 'c' * 64
    store = tmp_path / 'installed'
    with pytest.raises(ValueError):
        packages.install(root, expected, store)
    assert not store.exists()


@pytest.mark.parametrize('damage', ['cycle', 'missing', 'package-lock', 'mode-lock', 'path', 'duplicate', 'unknown-field', 'sidecar-identity', 'visibility'])
def test_metadata_is_validated_even_with_recomputed_content_hash(bundle, tmp_path, damage):
    root, original, _ = bundle
    manifest = copy.deepcopy(original)
    leaf, top = manifest['packages']
    if damage == 'cycle':
        leaf['dependencies'] = [{'name': 'fixture.Top', 'package': 'top-v1', 'visibility': 'public'}]
    elif damage == 'missing':
        top['dependencies'][0]['name'] = 'fixture.Absent'
    elif damage == 'package-lock':
        top['dependencies'][0]['package'] = 'wrong'
    elif damage == 'mode-lock':
        leaf['standard'] = 'c++23'
        leaf['module']['language_profile'] = leaf['module']['language_profile'].replace('c++20', 'c++23')
    elif damage == 'path':
        leaf['artifacts']['../escaped.o'] = leaf['artifacts'].pop('modules/fixture.Leaf/module.o')
    elif damage == 'duplicate':
        manifest['packages'].append(leaf)
    elif damage == 'unknown-field':
        top['download'] = 'https://example.invalid'
    elif damage == 'visibility':
        top['dependencies'][0]['visibility'] = 'private'
    else:
        leaf['module']['semantic_fingerprint'] = 'd' * 64
    (root / 'package.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        packages.install(root, packages.content_hash(manifest), tmp_path / 'installed')


def test_damaged_existing_installation_is_preserved_for_inspection(bundle, tmp_path):
    source, _, expected = bundle
    store = tmp_path / 'installed'
    installed = Path(packages.install(source, expected, store)['package'])
    obj = installed / 'modules/fixture.Leaf/module.o'
    obj.chmod(0o644)
    obj.write_bytes(b'corrupt installed object')
    with pytest.raises(ValueError, match='hash differs'):
        packages.install(source, expected, store)
    assert obj.read_bytes() == b'corrupt installed object'


def test_interrupted_copy_never_publishes_partial_package(bundle, tmp_path, monkeypatch):
    source, _, expected = bundle
    store = tmp_path / 'installed'
    def interrupted(*args, **kwargs):
        raise OSError('interrupted copy')
    monkeypatch.setattr(packages.shutil, 'copyfile', interrupted)
    with pytest.raises(OSError, match='interrupted'):
        packages.install(source, expected, store)
    assert not (store / expected).exists()
    assert list(store.iterdir()) == [store / '.package.lock']


def test_install_cannot_write_inside_its_source(bundle):
    root, _, expected = bundle
    with pytest.raises(ValueError, match='disjoint'):
        packages.install(root, expected, root / 'installed')


def test_consumer_wrong_sdk_rejects_before_output(bundle, tmp_path, monkeypatch):
    root, manifest, expected = bundle
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    app_root = tmp_path / 'app'
    app_root.mkdir()
    application = app_root / 'application.json'
    application.write_text('{}')
    monkeypatch.setattr(packages, 'sdk_identity', lambda _: {'seal_sha256': 'e' * 64, 'target': manifest['target']})
    output = tmp_path / 'consumer'
    with pytest.raises(ValueError, match='exact producing SDK'):
        packages.consume(sdk, root, expected, application, output)
    assert not output.exists()


def test_standalone_package_help_does_not_mutate_sdk(tmp_path):
    import os
    import subprocess
    import sys
    sources = Path(packages.__file__).parent
    for source, name in [('binary_packages.py', 'binary_packages.py'), ('source_graph.py', 'build.py'), ('sdk_example.py', 'sdk_example.py')]:
        shutil.copyfile(sources / source, tmp_path / name)
    env = dict(os.environ)
    env.pop('PYTHONDONTWRITEBYTECODE', None)
    result = subprocess.run([sys.executable, str(tmp_path / 'binary_packages.py'), '--help'], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / '__pycache__').exists()


def test_source_changes_during_install_are_rejected_before_publication(bundle, tmp_path, monkeypatch):
    root, _, expected = bundle
    copyfile = packages.shutil.copyfile
    source = root / 'modules/fixture.Leaf/module.o'
    def changing_copy(old, new):
        result = copyfile(old, new)
        if old == source:
            source.write_bytes(b'changed during copy')
        return result
    monkeypatch.setattr(packages.shutil, 'copyfile', changing_copy)
    store = tmp_path / 'installed'
    with pytest.raises(ValueError, match='hash differs'):
        packages.install(root, expected, store)
    assert not (store / expected).exists()


def test_manifest_changes_during_install_are_rejected_before_publication(bundle, tmp_path, monkeypatch):
    root, manifest, expected = bundle
    copyfile = packages.shutil.copyfile
    source = root / 'modules/fixture.Leaf/module.o'

    def changing_copy(old, new):
        result = copyfile(old, new)
        if old == source:
            (root / 'package.json').write_text(json.dumps({**manifest, 'optimization': 'O0'}))
        return result

    monkeypatch.setattr(packages.shutil, 'copyfile', changing_copy)
    store = tmp_path / 'installed'
    with pytest.raises(ValueError, match='content identity'):
        packages.install(root, expected, store)
    assert list(store.iterdir()) == [store / '.package.lock']


def test_failed_final_guard_does_not_publish_candidate(bundle, tmp_path):
    root, manifest, expected = bundle
    def failed_guard():
        raise ValueError('SDK changed during publication')
    store = tmp_path / 'installed'
    with pytest.raises(ValueError, match='SDK changed'):
        packages.copy_package(root, manifest, store, before_publish=failed_guard)
    assert not (store / expected).exists()
    assert list(store.iterdir()) == [store / '.package.lock']


def test_store_lock_rejects_concurrent_installation(bundle, tmp_path):
    root, _, expected = bundle
    store = tmp_path / 'installed'
    with packages.lock(store, '.package.lock'):
        with pytest.raises(BlockingIOError):
            packages.install(root, expected, store)
    assert not (store / expected).exists()


@pytest.mark.parametrize('damage', ['wrong-mode', 'wrong-package', 'missing-module'])
def test_consumer_invalid_dependency_rejects_before_compilation(bundle, tmp_path, monkeypatch, damage):
    root, manifest, expected = bundle
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    app = tmp_path / 'app'
    app.mkdir()
    (app / 'main.mm').write_text('int main() { return 0; }')
    config = {'schema': packages.CONSUMER, 'source': 'main.mm', 'language': 'objective-c++',
              'standard': 'c++20', 'ownership': 'arc',
              'dependencies': [{'name': 'fixture.Top', 'package': 'top-v1', 'visibility': 'private'}]}
    if damage == 'wrong-mode':
        config['standard'] = 'c++23'
    elif damage == 'wrong-package':
        config['dependencies'][0]['package'] = 'wrong'
    else:
        config['dependencies'][0]['name'] = 'fixture.Absent'
    application = app / 'application.json'
    application.write_text(json.dumps(config))
    monkeypatch.setattr(packages, 'sdk_identity', lambda _: {'seal_sha256': manifest['sdk_seal'], 'target': manifest['target']})
    output = tmp_path / 'consumer'
    with pytest.raises(ValueError, match='identity or mode lock'):
        packages.consume(sdk, root, expected, application, output)
    assert not output.exists()


def test_consumer_uses_verified_transient_provider_inputs(bundle, tmp_path, monkeypatch):
    root, manifest, expected = bundle
    sdk, app = tmp_path / 'sdk', tmp_path / 'app'
    sdk.mkdir()
    app.mkdir()
    source = app / 'main.mm'
    source.write_text('int main() { return 0; }')
    application = app / 'application.json'
    application.write_text(json.dumps({
        'schema': packages.CONSUMER, 'source': source.name,
        'language': 'objective-c++', 'standard': 'c++20', 'ownership': 'arc',
        'dependencies': [{'name': 'fixture.Top', 'package': 'top-v1', 'visibility': 'private'}],
    }))
    original_dir = root / 'modules/fixture.Leaf'
    original = {path.name: path.read_bytes() for path in original_dir.iterdir()}

    def run(argv, **_):
        if '--emit-object' in argv:
            staged = Path(argv[argv.index('--module-search-path') + 1])
            assert not staged.is_relative_to(root)
            for name, content in original.items():
                (original_dir / name).write_bytes(b'changed after verification')
                assert (staged / name).read_bytes() == content
            Path(argv[argv.index('--emit-object') + 1]).write_bytes(b'application object')
            Path(argv[argv.index('-MF') + 1]).write_text(f'dependencies: {source}\n')
        elif '-fuse-ld=lld' in argv:
            objects = [Path(path) for path in argv if path.endswith('/module.o')]
            assert [path.parent.name for path in objects] == ['fixture.Leaf', 'fixture.Top']
            assert objects[0].read_bytes() == original['module.o']
            Path(argv[argv.index('-o') + 1]).write_bytes(b'executable')
        else:
            for name, content in original.items():
                (original_dir / name).write_bytes(content)

    monkeypatch.setattr(packages, 'sdk_identity', lambda _: {
        'seal_sha256': manifest['sdk_seal'], 'target': manifest['target'],
    })
    monkeypatch.setattr(packages, 'environment', lambda _: {})
    monkeypatch.setattr(packages, 'runtime_link_flags', lambda _: [])
    monkeypatch.setattr(packages.subprocess, 'run', run)
    output = tmp_path / 'consumer'
    report = packages.consume(sdk, root, expected, application, output)
    assert report['status'] == 'PASS'
    assert not list(output.glob('.consumer-inputs-*'))


@pytest.mark.parametrize('damage,diagnostic', [
    ('object', 'conflicting immutable providers for module: fixture.Leaf'),
    ('visibility', 'conflicting immutable providers for module: fixture.Top'),
    ('optimization', 'same optimization'), ('sdk', 'exact producing SDK'),
])
def test_consumer_rejects_incompatible_package_sets_before_compilation(bundle, tmp_path, monkeypatch,
                                                                      damage, diagnostic):
    root, original, identity = bundle
    extra = tmp_path / 'extra'
    shutil.copytree(root, extra)
    manifest = copy.deepcopy(original)
    if damage == 'object':
        path = 'modules/fixture.Leaf/module.o'
        (extra / path).write_bytes(b'different provider definition')
        manifest['packages'][0]['artifacts'][path] = packages.digest(extra / path)
    elif damage == 'visibility':
        row = manifest['packages'][1]
        row['dependencies'][0]['visibility'] = 'private'
        path = 'modules/fixture.Top/fixture.Top.objc3i.json'
        sidecar = json.loads((extra / path).read_text())
        sidecar['dependencies'][0].update(public_import=False, reexported=False)
        (extra / path).write_text(json.dumps(sidecar))
        row['artifacts'][path] = packages.digest(extra / path)
    elif damage == 'optimization':
        manifest['optimization'] = 'O0'
    else:
        manifest['sdk_seal'] = 'c' * 64
    (extra / 'package.json').write_text(json.dumps(manifest))
    extra_identity = packages.content_hash(manifest)
    assert packages.verify_package(extra, extra_identity) == manifest

    sdk, client = tmp_path / 'sdk', tmp_path / 'client'
    sdk.mkdir()
    client.mkdir()
    app = client / 'application.json'
    app.write_text('{}')
    output = tmp_path / 'consumer'
    monkeypatch.setattr(packages, 'sdk_identity',
                        lambda _: {'seal_sha256': original['sdk_seal'], 'target': original['target']})
    with pytest.raises(ValueError, match=diagnostic):
        packages.consume(sdk, root, identity, app, output, additional=((extra, extra_identity),))
    assert not output.exists()


def test_malformed_sidecar_shape_rejects_with_updated_hashes(bundle, tmp_path):
    root, manifest, _ = bundle
    sidecar = root / 'modules/fixture.Leaf/fixture.Leaf.objc3i.json'
    sidecar.write_text('[]')
    manifest['packages'][0]['artifacts'][sidecar.relative_to(root).as_posix()] = packages.digest(sidecar)
    (root / 'package.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='sidecar differs'):
        packages.install(root, packages.content_hash(manifest), tmp_path / 'installed')


def projected_bundle(bundle):
    root, manifest, _ = bundle
    leaf = manifest['packages'][0]
    leaf['provider_ownership'] = 'mrc'
    path = root / 'modules/fixture.Leaf/fixture.Leaf.objc3i.json'
    sidecar = json.loads(path.read_text())
    producer = copy.deepcopy(sidecar)
    producer['module']['canonical_name'] += '.__ownership_producer'
    producer['module']['runtime_abi'] = 'gnustep-2.2;manual-reference-counting'
    producer['module']['language_profile'] = producer['module']['language_profile'].replace(';arc=true;', ';arc=false;')
    producer['module']['semantic_fingerprint'] = 'c' * 64
    producer['source_binding_sha256'] = packages.digest(path.with_suffix(''))
    sidecar['source_binding_sha256'] = producer['source_binding_sha256']
    sidecar['ownership_projection'] = json.dumps(producer)
    sidecar['required_semantics'] = ['objc3.ownership-projection.v1']
    return root, manifest, leaf, path, sidecar, producer


def save_projection(root, manifest, row, path, sidecar):
    path.write_text(json.dumps(sidecar))
    row['artifacts'][path.relative_to(root).as_posix()] = packages.digest(path)
    (root / 'package.json').write_text(json.dumps(manifest))
    return packages.content_hash(manifest)


def test_source_free_install_preserves_opposite_mode_producer_proof(bundle, tmp_path):
    root, manifest, leaf, path, sidecar, _ = projected_bundle(bundle)
    expected = save_projection(root, manifest, leaf, path, sidecar)
    installed = packages.install(root, expected, tmp_path / 'store')
    actual = packages.verify_package(Path(installed['package']), expected)
    assert actual['packages'][0]['provider_ownership'] == 'mrc'
    assert actual['packages'][0]['ownership'] == 'arc'


@pytest.mark.parametrize('damage', ['producer-mode', 'package', 'nested', 'source', 'missing-capability',
    'missing-proof', 'unmarked-projection', 'language', 'standard', 'extension', 'old-schema', 'dependencies', 'nonobject-producer', 'nonobject-identity', 'nonarray-capabilities'])
def test_recomputed_package_identity_cannot_erase_projection_contract(bundle, tmp_path, damage):
    root, manifest, leaf, path, sidecar, producer = projected_bundle(bundle)
    if damage == 'nonobject-producer':
        producer = []
    elif damage == 'nonobject-identity':
        producer['module'] = []
    elif damage == 'nonarray-capabilities':
        sidecar['required_semantics'] = None
    elif damage == 'producer-mode':
        producer['module']['runtime_abi'] = 'gnustep-2.2;arc'
    elif damage == 'package':
        producer['module']['package_identity'] = 'wrong-package'
    elif damage == 'nested':
        producer['ownership_projection'] = 'nested'
    elif damage == 'source':
        producer['source_binding_sha256'] = 'd' * 64
    elif damage == 'missing-capability':
        sidecar['required_semantics'] = []
    elif damage == 'unmarked-projection':
        leaf['provider_ownership'] = 'arc'
    elif damage == 'language':
        producer['module']['language_profile'] = producer['module']['language_profile'].replace('objective-c++', 'objective-c')
    elif damage == 'standard':
        producer['module']['language_profile'] = producer['module']['language_profile'].replace('c++20', 'c++23')
    elif damage == 'extension':
        producer['module']['extension_abi'] = 'wrong-compiler'
    elif damage == 'old-schema':
        producer['schema_major'] = 1
    elif damage == 'dependencies':
        producer['dependencies'] = [{'forged': True}]
    sidecar['ownership_projection'] = '' if damage == 'missing-proof' else json.dumps(producer)
    expected = save_projection(root, manifest, leaf, path, sidecar)
    with pytest.raises(ValueError, match='projection|ownership'):
        packages.install(root, expected, tmp_path / 'rejected')
    assert not (tmp_path / 'rejected').exists()


@pytest.mark.parametrize('damage', [None, 'omitted-namespace', 'unselected-root',
                                   'missing-owner', 'missing-contract', 'old-interface'])
def test_scoped_native_export_roots(bundle, tmp_path, damage):
    source, manifest, _ = bundle
    for row in manifest['packages']:
        row['exports'] = ['@using-enum:Api::Kind', '@using:Api', 'Api', 'Short']
        name = row['module']['canonical_name']
        path = source / f'modules/{name}/{name}.objc3i.json'
        sidecar = json.loads(path.read_text())
        sidecar['declarations'] = [
            {'kind': kind, 'qualified_name': name, 'export_root': root}
            for kind, name, root in [
                ('Namespace', 'Api', 'Api'),
                ('CXXRecord', 'Api::Box', 'Api::Box'),
                ('Var', 'Api::Box::counter', 'Api::Box'),
                ('Function', 'hidden_friend', 'Api::Box'),
                ('Namespace', 'Api::v1', 'Api::v1'),
                ('Function', 'Api::v1::value', 'Api::v1::value'),
                ('Enum', 'Api::Kind', 'Api::Kind'),
                ('Using', 'Api::alias', 'Api::alias'),
                ('NamespaceAlias', 'Short', 'Short'),
                ('UsingDirective', '@using:Api', '@using:Api'),
                ('UsingEnum', '@using-enum:Api::Kind', '@using-enum:Api::Kind'),
            ]]
        if damage == 'omitted-namespace':
            row['exports'].remove('Api')
        elif damage == 'unselected-root':
            sidecar['declarations'].append(
                {'kind': 'Function', 'qualified_name': 'hidden', 'export_root': 'hidden'})
        elif damage == 'missing-owner':
            sidecar['declarations'][3]['export_root'] = 'Absent'
        elif damage == 'missing-contract':
            del sidecar['declarations'][3]['export_root']
        elif damage == 'old-interface':
            sidecar['schema_minor'] = 1
        path.write_text(json.dumps(sidecar))
        row['artifacts'][str(path.relative_to(source))] = packages.digest(path)
    (source / 'package.json').write_text(json.dumps(manifest))
    identity = packages.content_hash(manifest)
    if damage:
        with pytest.raises(ValueError, match='exports'):
            packages.install(source, identity, tmp_path / 'store')
    else:
        assert packages.install(source, identity, tmp_path / 'store')['status'] == 'PASS'


def test_namespace_ancestors_do_not_expand_leaf_export_policy(bundle, tmp_path):
    source, manifest, _ = bundle
    for row in manifest['packages']:
        row['exports'] = ['Api::value']
        path = source / f"modules/{row['module']['canonical_name']}/{row['module']['canonical_name']}.objc3i.json"
        sidecar = json.loads(path.read_text())
        sidecar['declarations'] = [
            {'kind': 'Namespace', 'qualified_name': 'Api', 'export_root': 'Api'},
            {'kind': 'Function', 'qualified_name': 'Api::value', 'export_root': 'Api::value'}]
        path.write_text(json.dumps(sidecar))
        row['artifacts'][str(path.relative_to(source))] = packages.digest(path)
    (source / 'package.json').write_text(json.dumps(manifest))
    assert packages.install(source, packages.content_hash(manifest), tmp_path / 'store')['status'] == 'PASS'


@pytest.fixture
def locked_client(bundle, tmp_path):
    _, _, signature = bundle
    client = tmp_path / 'client'
    client.mkdir()
    (client / 'main.mm').write_text('int main() { return 0; }')
    application = client / 'application.json'
    config = {'schema': packages.CONSUMER, 'language': 'objective-c++', 'standard': 'c++20',
              'ownership': 'arc', 'source': 'main.mm', 'dependencies': [
                  {'name': 'fixture.Top', 'package': 'top-v1', 'visibility': 'private', 'spi': ['Tools', 'Admin']},
                  {'name': 'fixture.Leaf', 'package': 'leaf-v1', 'visibility': 'public'}]}
    application.write_text(json.dumps(config))
    pins = [(edge['name'], signature) for edge in config['dependencies']]
    return application, config, pins


def test_lock_cli_is_canonical_and_requires_no_sdk(locked_client, tmp_path):
    application, config, pins = locked_client
    args = ['lock', '--application', application, '--index-url', 'https://example.org/index.json',
            '--index-sha256', 'd' * 64]
    first, _ = package_cli(tmp_path, 'default', [*args, '--provider', *pins[0], '--provider', *pins[1]])
    assert first.returncode == 0, first.stderr
    config['dependencies'][0]['spi'].reverse()
    config['dependencies'].reverse()
    application.write_text(json.dumps(config))
    second, _ = package_cli(tmp_path, 'default', [*args, '--provider', *pins[1], '--provider', *pins[0]])
    assert first.stdout == second.stdout
    assert json.loads(first.stdout)['providers'] == dict(pins)
    assert str(tmp_path) not in first.stdout
    for extra in ([], ['--provider', *pins[0]], ['--provider', 'Unexpected', pins[1][1]]):
        bad, _ = package_cli(tmp_path, 'default', [*args, '--provider', *pins[0], *extra])
        assert bad.returncode == 1 and not bad.stdout and 'provider' in bad.stderr


@pytest.mark.parametrize('change', ['ownership', 'standard', 'identity', 'visibility', 'spi', 'duplicate', 'extra'])
def test_build_rejects_drift_before_fetch(locked_client, tmp_path, monkeypatch, change):
    application, config, pins = locked_client
    lock = registry.make_lock(application, 'https://example.org/index.json', 'a' * 64, pins)
    edge = config['dependencies'][0]
    if change == 'ownership':
        config['ownership'] = 'mrc'
    elif change == 'standard':
        config['standard'] = 'c++23'
    elif change == 'identity':
        edge['package'] = 'top-v2'
    elif change == 'visibility':
        edge['visibility'] = 'public'
    elif change == 'spi':
        del edge['spi']
    elif change == 'extra':
        lock['extra'] = True
    application.write_text(json.dumps(config))
    path = tmp_path / 'lock.json'
    path.write_text(('{"providers":{},' + json.dumps(lock)[1:]) if change == 'duplicate' else json.dumps(lock))
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    monkeypatch.setattr(registry, 'fetch_many', lambda *a, **kw: pytest.fail('unexpected fetch'))
    with pytest.raises(ValueError, match='differ from the registry lock|duplicate package registry|expected fields'):
        registry.build(sdk, path, tmp_path / 'store', application, tmp_path / 'out')
    assert not (tmp_path / 'out/consumer-report.json').exists()
    assert not (tmp_path / 'store').exists()


def test_registry_lock_online_restore_offline_build_and_recheck(bundle, locked_client, tmp_path, monkeypatch):
    source, manifest, signature = bundle
    application, _, pins = locked_client
    sdk, store, host = tmp_path / 'sdk', tmp_path / 'store', tmp_path / 'host'
    sdk.mkdir()
    monkeypatch.setattr(packages, 'sdk_identity', lambda _: {
        'seal_sha256': manifest['sdk_seal'], 'target': manifest['target']})
    publication = registry.publish(source, signature, host)
    lock = tmp_path / 'lock.json'
    with ThreadingHTTPServer(('127.0.0.1', 0), partial(SimpleHTTPRequestHandler, directory=host)) as server:
        url = f'http://127.0.0.1:{server.server_port}/index.json'
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            value = registry.make_lock(application, url, publication['index_sha256'], [], resolve=True)
            assert value == registry.make_lock(application, url, publication['index_sha256'], pins)
            value['providers']['fixture.Top'] = 'a' * 64
            lock.write_text(json.dumps(value))
            with pytest.raises(ValueError, match='does not contain'):
                registry.restore(sdk, lock, store)
            assert not store.exists()
            value['providers']['fixture.Top'] = signature
            lock.write_text(json.dumps(value))
            restored = registry.restore(sdk, lock, store)
            assert [row['cache_hit'] for row in restored['packages']] == [False]
        finally:
            server.shutdown()
            worker.join()
    relocated = tmp_path / 'moved store'
    store.rename(relocated)
    monkeypatch.setattr(registry, 'urlopen', lambda *a, **kw: pytest.fail('network access'))
    monkeypatch.setattr(packages, 'environment', lambda _: {})
    monkeypatch.setattr(packages, 'runtime_link_flags', lambda _: [])

    def run(argv, **kwargs):
        if '--emit-object' in argv:
            Path(argv[argv.index('--emit-object') + 1]).write_bytes(b'object')
            Path(argv[argv.index('-MF') + 1]).write_text(f'dependencies: {application}\n')
        elif '-fuse-ld=lld' in argv:
            assert len([arg for arg in argv if arg.endswith('/module.o')]) == 2
            Path(argv[argv.index('-o') + 1]).write_bytes(b'app')

    monkeypatch.setattr(packages.subprocess, 'run', run)
    output = tmp_path / 'build'
    result = registry.build(sdk, lock, relocated, application, output, offline=True)
    assert result['executed'] and (output / 'execution.log').exists()
    assert result['registry']['lock_sha256'] == packages.digest(lock)
    assert result['registry']['packages'][0]['cache_hit']
    assert result['module_package_content_sha256'] == dict(pins)
    assert json.loads((output / 'consumer-report.json').read_text()) == result
    mirrored = registry.build(sdk, lock, tmp_path / 'blank', application, output, mirror=host)
    assert mirrored['executed'] and not mirrored['registry']['packages'][0]['cache_hit']
    assert mirrored['module_package_content_sha256'] == result['module_package_content_sha256']
    assert mirrored['executable_sha256'] == result['executable_sha256']
    with pytest.raises(ValueError, match='disjoint'):
        registry.build(sdk, lock, relocated, application, host / 'build', mirror=host)
    linked = registry.build(sdk, lock, relocated, application, output, offline=True, execute=False)
    assert not linked['executed'] and not (output / 'execution.log').exists()
    assert linked['executable_sha256'] == result['executable_sha256']
    with pytest.raises(ValueError, match='disjoint'):
        registry.build(sdk, lock, relocated, application, relocated / 'output', offline=True)
    value['contract']['ownership'] = 'mrc'
    lock.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='mode lock'):
        registry.restore(sdk, lock, relocated, offline=True)
    damaged = relocated / signature / 'modules/fixture.Top/module.o'
    damaged.chmod(0o644)
    damaged.write_bytes(b'changed')
    with pytest.raises(ValueError, match='artifact|digest|hash'):
        registry.restore(sdk, lock, relocated, offline=True)


def test_lock_resolution_requires_explicit_choice_for_overlapping_providers(bundle, locked_client, tmp_path, monkeypatch):
    source, _, signature = bundle
    application, _, pins = locked_client
    publication = registry.publish(source, signature, tmp_path / 'registry')
    index = json.loads(Path(publication['snapshot']).read_bytes())
    alternate = 'e' * 64
    index['packages'][alternate] = {**index['packages'][signature], 'modules': {'fixture.Leaf': 'leaf-v1'}}
    monkeypatch.setattr(registry, 'pinned_index', lambda *args: (b'', index))
    args = (application, 'https://example.org/index.json', 'c' * 64)
    with pytest.raises(ValueError, match='ambiguous provider for fixture.Leaf'):
        registry.make_lock(*args, [], resolve=True)
    with pytest.raises(ValueError, match='no matching registry provider for fixture.Top'):
        registry.make_lock(*args, [('fixture.Leaf', signature), ('fixture.Top', alternate)], resolve=True)
    chosen = registry.make_lock(*args, [('fixture.Leaf', alternate)], resolve=True)
    assert chosen['providers'] == {**dict(pins), 'fixture.Leaf': alternate}


@pytest.fixture
def mixed_workspace(bundle, tmp_path):
    root, _, signature = bundle
    mode = {'language': 'objective-c++', 'standard': 'c++20', 'ownership': 'arc'}
    local = tmp_path / 'local'
    local.mkdir()
    (local / 'library.mm').write_text('@import fixture.Top;\n')
    package = {'schema': graph.PACKAGE, 'name': 'Local', 'package': 'local-v1', 'source': 'library.mm',
               **mode, 'provider_ownership': 'arc', 'exports': ['*'], 'dependencies': [
                   {'name': 'fixture.Top', 'package': 'top-v1', 'visibility': 'private'}]}
    (local / 'package.json').write_text(json.dumps(package))
    client = tmp_path / 'client'
    client.mkdir()
    (client / 'main.mm').write_text('@import Local;\nint main() { return 0; }')
    data = {'schema': graph.WORKSPACE, 'packages': ['local/package.json'],
            'binary_packages': [{'directory': root.name, 'content_sha256': signature}],
            'application': {'root': 'client', 'source': 'main.mm', **mode, 'dependencies': [
                {'name': 'Local', 'package': 'local-v1', 'visibility': 'private'}]}}
    workspace = tmp_path / 'workspace.json'
    workspace.write_text(json.dumps(data))
    return workspace


def test_mixed_workspace_plan_keeps_binary_identity_and_import_boundaries(mixed_workspace, bundle, tmp_path):
    root, _, signature = bundle
    plan = graph.workspace_plan(mixed_workspace)
    assert plan['selected'] == ['fixture.Leaf', 'fixture.Top', 'Local']
    assert plan['packages']['Local']['visible_imports'] == ['fixture.Leaf', 'fixture.Top']
    assert plan['application']['visible_imports'] == ['Local']
    top = plan['packages']['fixture.Top']
    assert top['binary_sha256'] == signature and 'source' not in top
    assert top['interface'] == f'{root.name}/modules/fixture.Top/fixture.Top.objc3i'
    assert str(tmp_path) not in json.dumps(plan)
    moved = tmp_path / 'moved'
    moved.mkdir()
    for path in (root, tmp_path / 'local', tmp_path / 'client', mixed_workspace):
        path.rename(moved / path.name)
    assert graph.workspace_plan(moved / mixed_workspace.name) == plan


@pytest.mark.parametrize('change, diagnostic', [
    ('missing', 'cannot be resolved'), ('hash', 'identity|content'), ('unknown', 'expected fields'),
    ('duplicate', 'duplicate'), ('collision', 'duplicate source'), ('mode', 'standard lock'),
    ('ownership', 'ownership lock'), ('damaged', 'artifact hash'), ('outside', 'relative path'),
    ('malformed', 'must be an array'), ('extra-file', 'unlisted'), ('symlink', 'symlinked'),
])
def test_mixed_workspace_preflight(mixed_workspace, bundle, change, diagnostic):
    root, _, _ = bundle
    doc = json.loads(mixed_workspace.read_text())
    entry = doc['binary_packages'][0]
    if change == 'missing':
        doc['binary_packages'] = []
    elif change == 'hash':
        entry['content_sha256'] = '0' * 64
    elif change == 'unknown':
        entry['override'] = True
    elif change == 'duplicate':
        doc['binary_packages'].append(entry)
    elif change in ('mode', 'ownership', 'collision'):
        path = mixed_workspace.parent / 'local/package.json'
        local = json.loads(path.read_text())
        if change == 'mode':
            local['standard'] = 'c++23'
        elif change == 'ownership':
            local.update(ownership='mrc', provider_ownership='mrc')
        else:
            local['name'] = 'fixture.Top'
        path.write_text(json.dumps(local))
    elif change == 'damaged':
        (root / 'modules/fixture.Leaf/module.o').write_bytes(b'changed')
    elif change == 'outside':
        entry['directory'] = str(root)
    elif change == 'malformed':
        doc['binary_packages'] = entry
    elif change == 'extra-file':
        (root / 'extra').touch()
    elif change == 'symlink':
        (root.parent / 'alias').symlink_to(root)
        entry['directory'] = 'alias'
    mixed_workspace.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match=diagnostic):
        graph.workspace_plan(mixed_workspace)


def test_mixed_workspace_stages_verified_copies_and_repairs_output(mixed_workspace, bundle, tmp_path):
    root, _, _ = bundle
    config = graph.load_graph(mixed_workspace)['packages']['fixture.Leaf']
    output = tmp_path / 'output'
    name = 'modules/fixture.Leaf/module.o'
    (output / name).parent.mkdir(parents=True)
    cold = graph.stage_binary(config, output, {})
    assert not cold['reused'] and 'argv' not in cold
    assert graph.stage_binary(config, output, cold)['reused']
    (output / name).write_bytes(b'changed')
    assert not graph.stage_binary(config, output, cold)['reused']
    assert (output / name).read_bytes() == b'native-object'
    (root / name).write_bytes(b'changed')
    with pytest.raises(ValueError, match='changed during staging'):
        graph.stage_binary(config, output, cold)
    assert (output / name).read_bytes() == b'native-object'


@pytest.mark.parametrize('change', ['target', 'seal_sha256', 'optimization', 'output'])
def test_mixed_workspace_rejects_incompatible_build_before_compilation(
        mixed_workspace, bundle, tmp_path, monkeypatch, change):
    root, manifest, _ = bundle
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    identity = {'target': manifest['target'], 'seal_sha256': manifest['sdk_seal']}
    if change in identity:
        identity[change] = 'other'
    (sdk / 'objc3-sdk.json').write_text(json.dumps(identity))
    monkeypatch.setattr(graph, 'verify_installed_sdk', lambda *a, **kw: None)
    monkeypatch.setattr(graph, '_build_nodes', lambda *a, **kw: pytest.fail('unexpected compilation'))
    output = (root if change == 'output' else tmp_path) / 'build'
    with pytest.raises(ValueError, match='seal and target|optimization differs|separate'):
        graph.build_graph(sdk, mixed_workspace, output, 'O0' if change == 'optimization' else 'O2')
    assert not (output / 'build-report.json').exists()


@pytest.fixture
def publishable_graph(bundle, tmp_path, monkeypatch):
    root, manifest, _ = bundle
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    monkeypatch.setattr(packages, 'sdk_identity', lambda _: {
        'target': manifest['target'], 'seal_sha256': manifest['sdk_seal']})
    build = tmp_path / 'build'
    shutil.copytree(root / 'modules', build / 'modules')
    inventory = {**manifest, 'schema': 'objc3c.package-installation.v4',
                 'application_mode': {key: manifest['packages'][0][key] for key in packages.MODE}}
    inventory['content_sha256'] = packages.content_hash(inventory)
    packages.write_json(build / 'package-installation.json', inventory)
    packages.write_json(build / 'build-report.json', {
        'schema': graph.REPORT, 'status': 'PASS', 'installation': inventory})
    return sdk, build, tmp_path / 'published'


def test_selective_publication_is_reproducible_and_excludes_unselected_modules(publishable_graph, bundle):
    leaf, top = ('fixture.Leaf', 'leaf-v1'), ('fixture.Top', 'top-v1')
    subset = packages.publish(*publishable_graph, selections=[leaf])
    path = Path(subset['package'])
    assert not (path / 'modules/fixture.Top').exists()
    assert list(packages.package_rows(packages.verify_package(path, subset['content_sha256']))) == ['fixture.Leaf']
    assert packages.publish(*publishable_graph, selections=[leaf]) == subset
    complete = packages.publish(*publishable_graph)
    assert complete['content_sha256'] == bundle[2] != subset['content_sha256']
    for roots in ([top], [top, leaf], [leaf, top]):
        assert packages.publish(*publishable_graph, selections=roots) == complete


@pytest.mark.parametrize('roots, diagnostic', [
    ([('fixture.Top', 'wrong')], 'identity lock'),
    ([('Missing', 'leaf-v1')], 'identity lock'),
    ([('fixture.Top', 'top-v1')] * 2, 'duplicate publication'),
])
def test_selective_publication_rejects_unresolved_and_duplicate_roots(publishable_graph, roots, diagnostic):
    with pytest.raises(ValueError, match=diagnostic):
        packages.publish(*publishable_graph, selections=roots)
    assert not publishable_graph[2].exists()


def test_selective_publication_checks_the_entire_build_before_filtering(publishable_graph):
    _, build, store = publishable_graph
    (build / 'modules/fixture.Top/module.o').write_bytes(b'changed')
    with pytest.raises(ValueError, match='artifact hash'):
        packages.publish(*publishable_graph, selections=[('fixture.Leaf', 'leaf-v1')])
    assert not store.exists()


@pytest.fixture
def restored_library(mixed_workspace, bundle):
    source, _, signature = bundle
    root = mixed_workspace.parent
    store = root / 'restored'
    packages.install(source, signature, store)
    manifest = root / 'local/package.json'
    result, _ = package_cli(root, 'default', ['lock', '--library', manifest, '--provider', 'fixture.Top', signature,
                                              '--index-url', 'https://example.org/index.json',
                                              '--index-sha256', 'c' * 64])
    assert result.returncode == 0, result.stderr
    lock = root / 'library.lock.json'
    lock.write_text(result.stdout)
    data = json.loads(mixed_workspace.read_text())
    data['binary_packages'] = [{'consumer': 'Local', 'store': store.name, 'lock_file': lock.name}]
    mixed_workspace.write_text(json.dumps(data))
    return mixed_workspace, lock


def test_restored_library_plan_tracks_lock_and_runs_without_network(restored_library, monkeypatch):
    workspace, lock = restored_library
    monkeypatch.setattr(registry, 'urlopen', lambda *a, **kw: pytest.fail('network access'))
    plan = graph.workspace_plan(workspace)
    assert plan['manifests'][lock.name] == packages.digest(lock)
    assert plan['selected'] == ['fixture.Leaf', 'fixture.Top', 'Local']
    assert plan['packages']['fixture.Top']['binary_sha256'] == json.loads(lock.read_text())['providers']['fixture.Top']
    lock.write_text(lock.read_text() + '\n')
    assert graph.workspace_plan(workspace)['plan_sha256'] != plan['plan_sha256']


@pytest.mark.parametrize('case, message', [
    ('duplicate', 'duplicate workspace registry consumer'), ('foreign', 'requires a local consumer'),
    ('installed', 'requires a local consumer'), ('visibility', 'contract differs'),
    ('spi', 'contract differs'), ('ownership', 'contract differs'), ('schema', 'unsupported registry lock'),
    ('invalid', 'duplicate package registry'), ('missing', 'requires a regular manifest|No such file'),
])
def test_workspace_registry_contract_rejections(restored_library, case, message):
    workspace, path = restored_library
    data = json.loads(workspace.read_text())
    item = data['binary_packages'][0]
    lock = json.loads(path.read_text())
    if case == 'duplicate':
        data['binary_packages'].append(item)
    elif case == 'foreign':
        item['consumer'] = 'unknown'
    elif case == 'installed':
        item['consumer'] = 'fixture.Top'
    elif case == 'visibility':
        lock['contract']['dependencies'][0]['visibility'] = 'public'
    elif case == 'spi':
        lock['contract']['dependencies'][0]['spi'] = ['Internal']
    elif case == 'ownership':
        lock['contract']['ownership'] = 'mrc'
    elif case == 'schema':
        lock['schema'] = 'obsolete'
    elif case == 'missing':
        lock['providers']['fixture.Top'] = 'a' * 64
    workspace.write_text(json.dumps(data))
    path.write_text(('{"providers":{},' + json.dumps(lock)[1:]) if case == 'invalid' else json.dumps(lock))
    with pytest.raises((FileNotFoundError, ValueError), match=message):
        graph.workspace_plan(workspace)


def test_standalone_workspace_builder_reads_restored_application_lock(bundle, locked_client, tmp_path):
    source, _, signature = bundle
    application, config, pins = locked_client
    packages.install(source, signature, tmp_path / 'cache')
    lock = registry.make_lock(application, 'https://example.org/index.json', 'c' * 64, pins)
    packages.write_json(tmp_path / 'app.lock.json', lock)
    del config['schema']
    workspace = tmp_path / 'workspace.json'
    packages.write_json(workspace, {
        'schema': graph.WORKSPACE, 'packages': [], 'application': {**config, 'root': 'client'},
        'binary_packages': [{'consumer': graph.APP, 'store': 'cache', 'lock_file': 'app.lock.json'}]})
    helpers = tmp_path / 'installed helpers'
    helpers.mkdir()
    for module, name in ((graph, 'build.py'), (registry, 'package_registry.py'), (packages, 'binary_packages.py')):
        shutil.copyfile(module.__file__, helpers / name)
    shutil.copyfile(Path(graph.__file__).with_name('sdk_example.py'), helpers / 'sdk_example.py')
    result = subprocess.run([sys.executable, '-B', str(helpers / 'build.py'), '--workspace', str(workspace),
                             '--plan'], cwd=tmp_path, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)
    assert plan == graph.workspace_plan(workspace)
    assert plan['selected'] == ['fixture.Leaf', 'fixture.Top']
    assert plan['application']['visible_imports'] == ['fixture.Leaf', 'fixture.Top']


def test_binary_consumer_compiles_only_declared_imports_per_file(bundle, locked_client, tmp_path, monkeypatch):
    root, manifest, signature = bundle
    application, config, _ = locked_client
    config.update(implementation_sources=['helper.mm'], unit_imports={'main.mm': [], 'helper.mm': ['fixture.Leaf']})
    application.write_text(json.dumps(config))
    helper = application.parent / 'helper.mm'
    helper.write_text('@import fixture.Leaf;')
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    monkeypatch.setattr(packages, 'sdk_identity', lambda _: {
        'seal_sha256': manifest['sdk_seal'], 'target': manifest['target']})
    monkeypatch.setattr(packages, 'environment', lambda _: {})
    monkeypatch.setattr(packages, 'runtime_link_flags', lambda _: [])
    output = tmp_path / 'output'

    def run(argv, **kwargs):
        if '--emit-object' in argv:
            if argv[1] == str(helper):
                assert argv[argv.index('--import-module') + 1] == 'fixture.Leaf'
                assert 'fixture.Top' not in argv
            else:
                assert '--import-module' not in argv and '--module-search-path' not in argv
            Path(argv[argv.index('--emit-object') + 1]).write_bytes(b'unit')
            Path(argv[argv.index('-MF') + 1]).write_text(f'dependencies: {argv[1]}\n')
        else:
            assert '-fuse-ld=lld' in argv
            assert str(output / 'application-1.o') in argv
            assert len([arg for arg in argv if arg.endswith('/module.o')]) == 2
            Path(argv[-1]).write_bytes(b'linked')

    monkeypatch.setattr(packages.subprocess, 'run', run)
    report = packages.consume(sdk, root, signature, application, output, execute=False, jobs=2)
    assert report['consumer_compilations'] == 2 and not report['executed']
    assert set(report['dependencies']) == {str(helper), str(application.parent / 'main.mm')}
    assert len(report['commands']) == 3


@pytest.mark.parametrize('jobs', [0, -1, True])
def test_binary_build_rejects_invalid_worker_counts_before_restore(tmp_path, jobs):
    with pytest.raises(ValueError, match='positive integer'):
        registry.build(tmp_path, tmp_path / 'absent', tmp_path, tmp_path, tmp_path, jobs=jobs)


@pytest.fixture
def hosted_workspace(mixed_workspace, bundle, tmp_path, monkeypatch):
    source, manifest, identity = bundle
    publication = registry.publish(source, identity, tmp_path / 'hosted')
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    monkeypatch.setattr(packages, 'sdk_identity',
                        lambda _: {'seal_sha256': manifest['sdk_seal'], 'target': manifest['target']})
    data = json.loads(mixed_workspace.read_text())
    app = data.pop('application')
    app['dependencies'].append({'name': 'fixture.Top', 'package': 'top-v1', 'visibility': 'private'})
    data['applications'] = {'Viewer': app}
    data['binary_packages'] = [{'consumer': name, 'lock_file': name + '.json', 'store': 'store'}
                               for name in ('Local', '@application.Viewer')]
    mixed_workspace.write_text(json.dumps(data))
    for entry in data['binary_packages']:
        result, _ = package_cli(tmp_path, 'default', ['lock', '--workspace', mixed_workspace,
            '--consumer', entry['consumer'], '--index-url', 'https://example.org/index.json',
            '--index-sha256', publication['index_sha256'], '--provider', 'fixture.Top', identity])
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)['providers'] == {'fixture.Top': identity}
        (tmp_path / entry['lock_file']).write_text(result.stdout)
    calls = []

    def download(url, **kwargs):
        calls.append(url)
        stream = (tmp_path / 'hosted' / url.removeprefix('https://example.org/')).open('rb')
        stream.geturl = lambda: url
        return stream

    monkeypatch.setattr(registry, 'urlopen', download)
    return sdk, mixed_workspace, calls


def test_restore_workspace_shares_snapshot_and_archive_and_replays_offline(hosted_workspace):
    sdk, workspace, calls = hosted_workspace
    report = registry.restore_workspace(sdk, workspace)
    assert report['consumers'] == ['@application.Viewer', 'Local']
    assert report['selected'] == ['fixture.Leaf', 'fixture.Top', 'Local']
    assert len(report['packages']) == 1 and not report['packages'][0]['cache_hit']
    assert registry.restore_workspace(sdk, workspace, offline=True)['packages'][0]['cache_hit']
    assert len(calls) == 2


@pytest.mark.parametrize('case, message', [('store', 'relative workspace path'), ('overlap', 'disjoint'),
    ('contract', 'contract differs'), ('snapshot', 'requested package content lock')])
def test_restore_workspace_rejects_invalid_second_consumer_before_any_archive(hosted_workspace, case, message):
    sdk, workspace, calls = hosted_workspace
    data = json.loads(workspace.read_text())
    entry = data['binary_packages'][0]
    entry['store'] = {'store': '../outside', 'overlap': 'local'}.get(case, 'second-store')
    path = workspace.parent / entry['lock_file']
    lock = json.loads(path.read_text())
    if case == 'contract':
        lock['contract']['ownership'] = 'mrc'
    if case == 'snapshot':
        lock['providers']['fixture.Top'] = 'd' * 64
    path.write_text(json.dumps(lock))
    workspace.write_text(json.dumps(data))
    with pytest.raises(ValueError, match=message):
        registry.restore_workspace(sdk, workspace)
    assert all(url.endswith('index.json') for url in calls)
    assert not (workspace.parent / 'store').exists()


def test_publish_each_library_from_one_verified_build(publishable_graph, bundle):
    sdk, build, store = publishable_graph
    with pytest.raises(ValueError, match='built library products'):
        packages.publish(sdk, build, store, libraries=True)
    report = json.loads((build / 'build-report.json').read_bytes())
    inventory = report['installation']
    report['libraries'] = inventory['libraries'] = {'fixture.Top': 'top-v1', 'fixture.Leaf': 'leaf-v1'}
    del inventory['content_sha256']
    inventory['content_sha256'] = packages.content_hash(inventory)
    packages.write_json(build / 'package-installation.json', inventory)
    report['library_modules'] = {'fixture.Top': ['fixture.Top'], 'fixture.Leaf': ['fixture.Leaf']}
    packages.write_json(build / 'build-report.json', report)
    with pytest.raises(ValueError, match='built library dependencies'):
        packages.publish(sdk, build, store, libraries=True)
    assert not store.exists()
    report['library_modules']['fixture.Top'].insert(0, 'fixture.Leaf')
    packages.write_json(build / 'build-report.json', report)
    result = packages.publish(sdk, build, store, libraries=True)
    assert result == packages.publish(sdk, build, store, libraries=True)
    assert result['libraries']['fixture.Top']['content_sha256'] == bundle[2]
    leaf = result['libraries']['fixture.Leaf']
    assert leaf['modules'] == ['fixture.Leaf']
    assert list(packages.package_rows(packages.verify_package(Path(leaf['package']), leaf['content_sha256']))) == leaf['modules']


def test_restore_workspace_reuses_media_across_independent_stores(hosted_workspace):
    sdk, workspace, calls = hosted_workspace
    data = json.loads(workspace.read_text())
    data['binary_packages'][0]['store'] = 'other'
    workspace.write_text(json.dumps(data))
    result = registry.restore_workspace(sdk, workspace, jobs=4)
    paths = [Path(item['package']) for item in result['packages']]
    assert {path.parent.name for path in paths} == {'store', 'other'}
    assert len(calls) == 2
    assert all(item['cache_hit'] for item in registry.restore_workspace(
        sdk, workspace, jobs=2, offline=True)['packages'])
    assert len(calls) == 2
    next((paths[1].parent / '.registry').glob('*.json')).unlink()
    with pytest.raises(ValueError, match='offline registry replay requires the pinned index'):
        registry.restore_workspace(sdk, workspace, jobs=2, offline=True)
    assert len(calls) == 2


@pytest.mark.parametrize('jobs', [0, -1, True, 1.5])
def test_invalid_restore_jobs_rejected_before_io(tmp_path, jobs):
    missing = tmp_path / 'missing'
    with pytest.raises(ValueError, match='positive integer'):
        registry.restore_workspace(missing, missing, jobs=jobs)
    with pytest.raises(ValueError, match='positive integer'):
        registry.restore(missing, missing, missing, jobs=jobs)


def test_concurrent_registry_transfers_preserve_order_and_offline_replay(bundle, tmp_path, monkeypatch):
    from threading import Barrier
    source, manifest, identity = bundle
    hosted = tmp_path / 'hosted'
    registry.publish(source, identity, hosted)
    # The second archive contains only the shared leaf.
    manifest['packages'].pop()
    shutil.rmtree(source / 'modules/fixture.Top')
    (source / 'package.json').write_text(json.dumps(manifest))
    leaf = packages.content_hash(manifest)
    publication = registry.publish(source, leaf, hosted)
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    monkeypatch.setattr(packages, 'sdk_identity',
                        lambda _: {'seal_sha256': manifest['sdk_seal'], 'target': manifest['target']})
    barrier = Barrier(2)
    calls = []

    def download(url, **kwargs):
        calls.append(url)
        if url.endswith('.zip') and barrier is not None:
            barrier.wait(timeout=10)
        stream = (hosted / url.removeprefix('https://example.org/')).open('rb')
        stream.geturl = lambda: url
        return stream

    monkeypatch.setattr(registry, 'urlopen', download)
    requests = {identity: [('fixture.Top', 'top-v1')], leaf: [('fixture.Leaf', 'leaf-v1')]}
    args = (sdk, 'https://example.org/index.json', publication['index_sha256'], requests, tmp_path / 'store')
    for offline in (False, True):
        rows = registry.fetch_many(*args, offline=offline, jobs=2)
        assert [row['content_sha256'] for row in rows] == list(requests)
        assert all(row['cache_hit'] == offline for row in rows)
        assert len(calls) == 3


    # A partially completed transfer retains verified media for retry, but
    # cannot publish a successful index for this new store.
    retry = tmp_path / 'retry'
    archive = Path(publication['archive'])
    original = archive.read_bytes()
    archive.write_bytes(original[:-1])
    with pytest.raises(ValueError, match='archive differs'):
        registry.fetch_many(*args[:-1], retry, offline=False, jobs=2)
    assert not (retry / '.registry').exists()
    assert (retry / identity).is_dir() and not (retry / leaf).exists()
    archive.write_bytes(original)
    barrier = None
    calls.clear()
    rows = registry.fetch_many(*args[:-1], retry, offline=False, jobs=2)
    assert [row['cache_hit'] for row in rows] == [True, False]
    assert len(calls) == 2


@pytest.mark.parametrize('field,flag,alternate', [
    ('target', '--target', 'aarch64-unknown-linux-gnu'),
    ('sdk_seal', '--sdk-seal', 'a' * 64),
    ('optimization', '--optimization', 'O0'),
])
def test_resolve_local_index_selects_exact_build(bundle, locked_client, tmp_path, field, flag, alternate):
    source, _, signature = bundle
    application, _, pins = locked_client
    publication = registry.publish(source, signature, tmp_path / 'registry')
    index = json.loads(Path(publication['snapshot']).read_bytes())
    entry = index['packages'][signature]
    index['packages']['e' * 64] = {**entry, field: alternate}
    path = tmp_path / 'two builds.json'
    path.write_text(json.dumps(index))
    url = 'https://example.invalid/index.json'
    pin = packages.digest(path)
    args = ['lock', '--application', application, '--index-url', url, '--index-sha256', pin,
            '--resolve', '--index-file', path]
    result, _ = package_cli(tmp_path, 'default', args)
    assert result.returncode == 1 and 'ambiguous registry build' in result.stderr
    result, _ = package_cli(tmp_path, 'default', [*args, flag, entry[field]])
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == registry.make_lock(application, url, pin, pins)
    override = registry.make_lock(application, url, pin, [('fixture.Leaf', 'e' * 64)],
                                  resolve=True, index_file=path)
    assert set(override['providers'].values()) == {'e' * 64}
    with pytest.raises(ValueError, match='no matching registry provider'):
        registry.make_lock(application, url, pin, pins, resolve=True, index_file=path, **{field: alternate})
    with pytest.raises(ValueError, match='require --resolve'):
        registry.make_lock(application, url, pin, pins, index_file=path)
    path.write_bytes(path.read_bytes() + b' ')
    with pytest.raises(ValueError, match='differs from the requested lock'):
        registry.make_lock(application, url, pin, [], resolve=True, index_file=path)


def test_resolve_intersects_all_imports_before_choosing_providers(bundle, locked_client, tmp_path):
    source, _, signature = bundle
    _, config, _ = locked_client
    publication = registry.publish(source, signature, tmp_path / 'registry')
    index = json.loads(Path(publication['snapshot']).read_bytes())
    entry = index['packages'][signature]
    index['packages']['e' * 64] = {**entry, 'optimization': 'O0', 'modules': {'fixture.Leaf': 'leaf-v1'}}
    direct = config['dependencies']
    for edges in (direct, direct[::-1]):
        assert set(registry.resolve_providers(index, edges, {}).values()) == {signature}
    entry['modules'].pop('fixture.Leaf')
    with pytest.raises(ValueError, match='no common target'):
        registry.resolve_providers(index, direct, {})


def test_workspace_restore_plan_counts_transfers_and_reuses_later_cache(hosted_workspace):
    sdk, workspace, calls = hosted_workspace
    data = json.loads(workspace.read_text())
    data['binary_packages'][0]['store'] = 'other'
    workspace.write_text(json.dumps(data))
    plan = registry.restore_workspace(sdk, workspace, plan_only=True)
    assert plan['status'] == 'PLANNED'
    first, second = plan['packages']
    assert [first['action'], second['action']] == ['download', 'copy']
    assert plan['download_bytes'] == first['download_bytes'] > 0 and second['download_bytes'] == 0
    assert all(not Path(row['package']).parent.exists() for row in plan['packages'])
    assert calls == ['https://example.org/index.json']
    registry.restore_workspace(sdk, workspace)
    first_path = Path(first['package'])
    shutil.rmtree(first_path)
    calls.clear()
    with pytest.raises(ValueError, match='offline registry replay requires the locked package'):
        registry.restore_workspace(sdk, workspace, offline=True, plan_only=True)
    next((first_path.parent / '.registry').glob('*.json')).unlink()
    warm = registry.restore_workspace(sdk, workspace, plan_only=True)
    assert [row['action'] for row in warm['packages']] == ['copy', 'cached']
    assert not warm['download_bytes'] and not first_path.exists()
    registry.restore_workspace(sdk, workspace)
    assert not calls and first_path.exists()
    (first_path / 'package.json').chmod(0o600)
    (first_path / 'package.json').write_text('{}')
    with pytest.raises(ValueError):
        registry.restore_workspace(sdk, workspace, plan_only=True, offline=True)


@pytest.fixture
def shared_workspace(hosted_workspace):
    sdk, workspace, calls = hosted_workspace
    root = workspace.parent
    old = json.loads((root / 'Local.json').read_text())
    data = json.loads(workspace.read_text())
    data['binary_packages'] = [{'workspace_lock': 'shared.json', 'store': 'store'}]
    edge = next(row for row in data['applications']['Viewer']['dependencies'] if row['name'] == 'fixture.Top')
    edge.update(spi=['Tools', 'Admin'])
    workspace.write_text(json.dumps(data))
    args = ['lock', '--workspace', workspace, '--resolve', '--index-url', old['index_url'],
            '--index-sha256', old['index_sha256'], '--index-file', root / 'hosted/index.json']
    result, _ = package_cli(root, 'default', args)
    assert result.returncode == 0, result.stderr
    lock = root / 'shared.json'
    lock.write_text(result.stdout)
    return sdk, workspace, calls, lock, args


def test_shared_lock_offline_check_restore_relocation_and_source_order(shared_workspace, tmp_path):
    sdk, workspace, calls, lock, args = shared_workspace
    root = workspace.parent
    value = json.loads(lock.read_text())
    assert set(value['consumers']) == {'Local', '@application.Viewer'}
    assert list(value['providers']) == ['fixture.Top']
    assert value['consumers']['@application.Viewer']['dependencies'][0]['spi'] == ['Admin', 'Tools']
    assert 'spi' not in value['consumers']['Local']['dependencies'][0]
    assert str(root) not in lock.read_text()
    data = json.loads(workspace.read_text())
    data['applications']['Viewer']['dependencies'].reverse()
    workspace.write_text(json.dumps(data))
    (root / 'client/main.mm').write_text('int main() { return 1; }')
    result, _ = package_cli(root, 'default', args)
    assert result.returncode == 0 and result.stdout == lock.read_text()
    check, _ = package_cli(root, 'default', ['check-lock', '--workspace', workspace])
    assert check.returncode == 0, check.stderr
    receipt = json.loads(check.stdout)
    assert receipt['lock_sha256'] == packages.digest(lock)
    assert receipt['modules'] == ['fixture.Top'] and not calls and not (root / 'store').exists()
    result = registry.restore_workspace(sdk, workspace, jobs=2)
    assert len(result['packages']) == 1 and len(calls) == 2
    assert graph.load_graph(workspace)['manifests'][lock] == receipt['lock_sha256']
    moved = tmp_path / 'relocated'
    moved.mkdir()
    for name in ('client', 'local', 'store', workspace.name, lock.name):
        (root / name).rename(moved / name)
    assert registry.check_workspace_lock(moved / workspace.name) == receipt
    assert registry.restore_workspace(sdk, moved / workspace.name, offline=True)['packages'][0]['cache_hit']
    assert len(calls) == 2


@pytest.mark.parametrize('damage', ['missing-consumer', 'extra-consumer', 'spi', 'visibility',
                                    'missing-provider', 'extra-provider', 'invalid-provider', 'schema'])
def test_shared_lock_rejects_drift_before_io(shared_workspace, damage):
    sdk, workspace, calls, lock, _ = shared_workspace
    value = json.loads(lock.read_text())
    consumers = value['consumers']
    providers = value['providers']
    if damage == 'missing-consumer':
        del consumers['Local']
    elif damage == 'extra-consumer':
        consumers['Ghost'] = consumers['Local']
    elif damage == 'spi':
        del consumers['@application.Viewer']['dependencies'][0]['spi']
    elif damage == 'visibility':
        consumers['Local']['dependencies'][0]['visibility'] = 'public'
    elif damage == 'missing-provider':
        providers.clear()
    elif damage == 'extra-provider':
        providers['fixture.Leaf'] = 'a' * 64
    elif damage == 'invalid-provider':
        providers['fixture.Top'] = 'invalid'
    else:
        value['schema'] = registry.LOCK_SCHEMA
    lock.write_text(json.dumps(value))
    for operation in [lambda: registry.check_workspace_lock(workspace),
                      lambda: registry.restore_workspace(sdk, workspace, plan_only=True),
                      lambda: graph.load_graph(workspace)]:
        with pytest.raises(ValueError):
            operation()
    assert not calls and not (workspace.parent / 'store').exists()


@pytest.mark.parametrize('field,value', [('package', 'stale'), ('ownership', 'mrc')])
def test_shared_lock_rejects_conflicting_builds_before_resolution(shared_workspace, field, value):
    _, workspace, calls, lock, _ = shared_workspace
    data = json.loads(workspace.read_text())
    viewer = data['applications']['Viewer']
    if field == 'package':
        next(row for row in viewer['dependencies'] if row['name'] == 'fixture.Top')[field] = value
    else:
        viewer[field] = value
        # Isolate the shared hosted import from local mode checks.
        viewer['dependencies'] = [row for row in viewer['dependencies'] if row['name'] != 'Local']
    workspace.write_text(json.dumps(data))
    old = json.loads(lock.read_text())
    with pytest.raises(ValueError, match='conflicting workspace'):
        registry.make_lock(workspace, old['index_url'], old['index_sha256'], [], resolve=True, workspace=True)
    assert not calls


def test_shared_index_check_reports_verified_build_and_distinct_bytes(shared_workspace):
    _, workspace, calls, lock, _ = shared_workspace
    root = workspace.parent
    snapshot = root / 'hosted/index.json'
    check, _ = package_cli(root, 'default', ['check-lock', '--workspace', workspace, '--index-file', snapshot])
    assert check.returncode == 0, check.stderr
    result = json.loads(check.stdout)
    entry, = json.loads(snapshot.read_text())['packages'].values()
    assert result['index_checked'] and result['index_sha256'] == packages.digest(snapshot)
    assert result['archive_bytes'] == entry['archive_bytes']
    assert result['inventory'] == entry['modules']
    for field in ('target', 'optimization', 'sdk_seal'):
        assert result[field] == entry[field]
    assert not calls and not (root / 'store').exists()
    changed = json.loads(lock.read_text())
    changed['providers']['fixture.Top'] = 'e' * 64
    lock.write_text(json.dumps(changed))
    assert not registry.check_workspace_lock(workspace)['index_checked']
    with pytest.raises(ValueError, match='no matching registry provider'):
        registry.check_workspace_lock(workspace, snapshot)
    snapshot.write_bytes(snapshot.read_bytes() + b' ')
    with pytest.raises(ValueError, match='differs from the requested lock'):
        registry.check_workspace_lock(workspace, snapshot)


def test_shared_lock_rejects_local_overlap_and_transitive_disagreement(shared_workspace):
    _, workspace, calls, lock, _ = shared_workspace
    snapshot = workspace.parent / 'hosted/index.json'
    index = json.loads(snapshot.read_text())
    entry, = index['packages'].values()
    entry['modules']['Local'] = 'local-v1'
    snapshot.write_text(json.dumps(index))
    data = json.loads(lock.read_text())
    data['index_sha256'] = packages.digest(snapshot)
    lock.write_text(json.dumps(data))
    with pytest.raises(ValueError, match='overlaps local module: Local'):
        registry.check_workspace_lock(workspace, snapshot)
    with pytest.raises(ValueError, match='disagree on package identity: fixture.Leaf'):
        registry.check_module_inventory([entry, {'modules': {'fixture.Leaf': 'v2'}}], {})
    assert not calls


def test_shared_lock_store_constraints_checked_before_download(shared_workspace):
    _, workspace, calls, _, _ = shared_workspace
    config = json.loads(workspace.read_text())
    for store, message in [('local', 'disjoint'), ('../store', 'relative workspace path')]:
        config['binary_packages'][0]['store'] = store
        workspace.write_text(json.dumps(config))
        with pytest.raises(ValueError, match=message):
            registry.check_workspace_lock(workspace)
    config['binary_packages'].append({'consumer': 'Local', 'store': 'store', 'lock_file': 'Local.json'})
    workspace.write_text(json.dumps(config))
    with pytest.raises(ValueError, match='only binary_packages'):
        graph.load_graph(workspace)
    assert not calls


@pytest.mark.parametrize('damage,error', [('cycle', 'cyclic source-package dependency: Local -> Local'),
                                          ('mode', 'ownership lock differs across package edge')])
def test_local_graph_rejected_before_any_registry_request(shared_workspace, damage, error):
    sdk, workspace, calls, lock, _ = shared_workspace
    if damage == 'cycle':
        manifest = workspace.parent / 'local/package.json'
        data = json.loads(manifest.read_text())
        data['dependencies'].append({'name': 'Local', 'package': 'local-v1', 'visibility': 'private'})
    else:
        manifest = workspace
        data = json.loads(workspace.read_text())
        data['applications']['Viewer']['ownership'] = 'mrc'
    manifest.write_text(json.dumps(data))
    pin = json.loads(lock.read_text())
    for operation in [lambda: registry.check_workspace_lock(workspace),
                      lambda: registry.make_lock(workspace, pin['index_url'], pin['index_sha256'], [],
                                                 workspace=True, resolve=True),
                      lambda: registry.restore_workspace(sdk, workspace)]:
        with pytest.raises(ValueError, match=error):
            operation()
    assert not calls


@pytest.fixture
def refresh_client(bundle, locked_client, tmp_path):
    source, _, signature = bundle
    app, config, pins = locked_client
    publication = registry.publish(source, signature, tmp_path / 'registry')
    url = 'https://example.invalid/index.json'
    lock = tmp_path / 'previous.json'
    lock.write_text(json.dumps(registry.make_lock(app, url, publication['index_sha256'], pins)))
    snapshot = tmp_path / 'new-index.json'
    index = json.loads(Path(publication['snapshot']).read_bytes())
    index['packages']['e' * 64] = copy.deepcopy(index['packages'][signature])
    snapshot.write_text(json.dumps(index))
    return app, config, url, lock, snapshot, signature


def test_refresh_keeps_ambiguous_pins_and_reviews_explicit_replacement(refresh_client, tmp_path):
    app, config, url, lock, snapshot, signature = refresh_client
    old = lock.read_bytes()
    args = ['lock', '--application', app, '--index-url', url, '--index-sha256', packages.digest(snapshot),
            '--index-file', snapshot, '--resolve', '--previous-lock', lock]
    pinned, _ = package_cli(tmp_path, 'default', args)
    assert pinned.returncode == 0, pinned.stderr
    assert json.loads(pinned.stdout)['providers'] == json.loads(old)['providers']
    ambiguous, _ = package_cli(tmp_path, 'default', [*args, '--update', 'fixture.Top'])
    assert ambiguous.returncode == 1 and 'ambiguous provider' in ambiguous.stderr
    config['dependencies'][0]['spi'] = ['Tools']
    app.write_text(json.dumps(config))
    args.extend(['--provider', 'fixture.Top', 'e' * 64])
    reviewed, _ = package_cli(tmp_path, 'default', [*args, '--review'])
    assert reviewed.returncode == 0, reviewed.stderr
    review = json.loads(reviewed.stdout)
    assert review['provider_changes'] == {'fixture.Top': {'before': signature, 'after': 'e' * 64}}
    assert review['unchanged_modules'] == ['fixture.Leaf']
    assert set(review['snapshot_changes']) == {'index_sha256'}
    assert review['consumer_changes']['consumer']['before'] == json.loads(old)['contract']
    assert review['consumer_changes']['consumer']['after'] == review['lock']['contract']
    result, _ = package_cli(tmp_path, 'default', args)
    assert result.returncode == 0 and json.loads(result.stdout) == review['lock']
    assert lock.read_bytes() == old


def test_refresh_requires_opt_in_for_unavailable_or_reidentified_providers(refresh_client):
    app, config, url, lock, snapshot, signature = refresh_client
    index = json.loads(snapshot.read_bytes())
    del index['packages'][signature]
    snapshot.write_text(json.dumps(index))

    def resolve(**kwargs):
        return registry.make_lock(app, url, packages.digest(snapshot), [], resolve=True, previous=lock,
                                  index_file=snapshot, **kwargs)

    with pytest.raises(ValueError, match='previous provider unavailable'):
        resolve()
    both = ['fixture.Top', 'fixture.Leaf']
    assert set(resolve(updates=both)['providers'].values()) == {'e' * 64}
    config['dependencies'][0]['package'] = 'top-v2'
    app.write_text(json.dumps(config))
    index['packages']['e' * 64]['modules']['fixture.Top'] = 'top-v2'
    snapshot.write_text(json.dumps(index))
    with pytest.raises(ValueError, match='package identity changed'):
        resolve(updates=['fixture.Leaf'])
    assert resolve(updates=both)['providers']['fixture.Top'] == 'e' * 64


def test_refresh_adds_and_removes_direct_imports(refresh_client):
    app, config, url, lock, snapshot, signature = refresh_client
    config['dependencies'].pop()
    config['dependencies'].append({'name': 'fixture.New', 'package': 'new-v1', 'visibility': 'public'})
    app.write_text(json.dumps(config))
    index = json.loads(snapshot.read_bytes())
    index['packages']['e' * 64]['modules'] = {'fixture.New': 'new-v1'}
    snapshot.write_text(json.dumps(index))
    review = registry.make_lock(app, url, packages.digest(snapshot), [], resolve=True, previous=lock,
                                index_file=snapshot, review=True)
    assert review['provider_changes'] == {'fixture.New': {'before': None, 'after': 'e' * 64},
                                          'fixture.Leaf': {'before': signature, 'after': None}}
    assert review['unchanged_modules'] == ['fixture.Top']


def test_refresh_shared_workspace_checks_old_contracts_and_current_grants(shared_workspace):
    sdk, workspace, calls, lock, args = shared_workspace
    data = json.loads(workspace.read_text())
    edges = data['applications']['Viewer']['dependencies']
    next(edge for edge in edges if edge['name'] == 'fixture.Top')['spi'] = ['Tools']
    workspace.write_text(json.dumps(data))
    args.extend(['--previous-lock', lock, '--review'])
    result, _ = package_cli(workspace.parent, 'default', args)
    assert result.returncode == 0, result.stderr
    review = json.loads(result.stdout)
    assert not review['provider_changes'] and not review['snapshot_changes']
    assert list(review['consumer_changes']) == ['@application.Viewer']
    assert not calls
    old = json.loads(lock.read_text())
    old['consumers']['Local']['dependencies'][0]['package'] = 'wrong'
    lock.write_text(json.dumps(old))
    result, _ = package_cli(workspace.parent, 'default', args)
    assert result.returncode == 1 and 'conflicting workspace package identities' in result.stderr


@pytest.mark.parametrize('options,diagnostic', [
    ({'review': True}, 'require --previous-lock'),
    ({'updates': ['fixture.Top']}, 'require --previous-lock'),
    ({'previous': True, 'resolve': False}, 'requires --resolve'),
    ({'previous': True, 'updates': ['unknown']}, 'both locks'),
    ({'previous': True, 'updates': ['fixture.Top'] * 2}, 'duplicate --update'),
    ({'previous': True, 'updates': ['fixture.Top'], 'providers': [('fixture.Top', 'e' * 64)]}, 'either'),
])
def test_refresh_rejects_invalid_options_before_network(refresh_client, monkeypatch, options, diagnostic):
    app, _, url, lock, snapshot, _ = refresh_client
    monkeypatch.setattr(registry, 'pinned_index', lambda *_args, **_kwargs: pytest.fail('unexpected fetch'))
    kwargs = {'providers': [], 'resolve': True, **options}
    if kwargs.get('previous'):
        kwargs['previous'] = lock
    with pytest.raises(ValueError, match=diagnostic):
        registry.make_lock(app, url, packages.digest(snapshot), **kwargs)


def test_refresh_cannot_switch_build_under_a_retained_module(refresh_client):
    app, _, url, lock, snapshot, _ = refresh_client
    index = json.loads(snapshot.read_bytes())
    target = 'aarch64-unknown-linux-gnu'
    index['packages']['e' * 64]['target'] = target
    snapshot.write_text(json.dumps(index))

    def resolve(updates):
        return registry.make_lock(app, url, packages.digest(snapshot), [], resolve=True, previous=lock,
                                  index_file=snapshot, target=target, updates=updates)

    with pytest.raises(ValueError, match='no matching registry provider for fixture.Leaf'):
        resolve(['fixture.Top'])
    assert set(resolve(['fixture.Top', 'fixture.Leaf'])['providers'].values()) == {'e' * 64}


def test_mirror_cli_previews_http_download_before_collection(hosted_workspace, tmp_path):
    requests = []

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            super().do_GET()

    lock = tmp_path / 'Local.json'
    media = tmp_path / 'media'
    command = ['mirror', '--lock-file', lock, '--mirror-dir', media]
    handler = partial(Handler, directory=tmp_path / 'hosted')
    with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            data = json.loads(lock.read_bytes())
            data['index_url'] = f'http://127.0.0.1:{server.server_port}/index.json'
            lock.write_text(json.dumps(data))
            preview, _ = package_cli(tmp_path, 'default', [*command, '--plan'])
            assert preview.returncode == 0, preview.stderr
            assert requests == ['/index.json'] and not media.exists()
            plan = json.loads(preview.stdout)
            assert plan['index_bytes'] == plan['missing_index_bytes'] > 0
            collected, _ = package_cli(tmp_path, 'default', command)
            assert collected.returncode == 0, collected.stderr
            assert requests == ['/index.json', '/index.json', '/archives/' + plan['archives'][0] + '.zip']
            assert json.loads(collected.stdout)['download_bytes'] == plan['download_bytes']
        finally:
            server.shutdown()
            worker.join()
    size = sum(path.stat().st_size for path in media.rglob('*') if path.is_file())
    assert size == plan['missing_index_bytes'] + plan['download_bytes']


def test_mirror_plan_tracks_shared_media_and_partial_offline_resume(shared_workspace, tmp_path):
    _, _, calls, shared, _ = shared_workspace
    locks = [shared, tmp_path / 'Local.json', shared]
    media = tmp_path / 'portable media'
    plan = registry.mirror_locks(locks, media, jobs=3, plan_only=True)
    assert plan['status'] == 'PLANNED' and not media.exists()
    assert len(calls) == 1 and calls[0].endswith('index.json')
    assert plan['pending_contracts'] == plan['locks'] == sorted({packages.digest(path) for path in locks})
    assert plan['missing_indexes'] == plan['indexes']
    assert plan['index_bytes'] == (tmp_path / 'hosted/index.json').stat().st_size
    archive, = plan['media']
    assert archive['action'] == 'download' and archive['locks'] == plan['locks']
    assert plan['download_bytes'] == plan['archive_bytes'] == archive['archive_bytes'] > 0

    receipt = registry.mirror_locks(locks, media)
    assert receipt['download_bytes'] == plan['download_bytes']
    calls.clear()
    cli = ['mirror', '--mirror-dir', media, '--offline', '--plan', '--lock-file', shared,
           '--lock-file', locks[1], '--jobs', '2']
    result, _ = package_cli(tmp_path, 'default', cli)
    assert result.returncode == 0, result.stderr
    warm = json.loads(result.stdout)
    assert warm['media'] == [{**archive, 'action': 'cached'}]
    assert warm['pending_contracts'] == warm['missing_indexes'] == []
    assert warm['download_bytes'] == 0
    path = media / 'archives' / (archive['archive_sha256'] + '.zip')
    path.write_bytes(b'bad archive')
    with pytest.raises(ValueError, match='size or SHA-256'):
        registry.mirror_locks(locks, media, plan_only=True)
    path.unlink()
    partial = registry.mirror_locks(locks[::-1], media, offline=True, plan_only=True)
    assert partial == {**plan, 'missing_indexes': [], 'missing_index_bytes': 0}
    assert not calls and not path.exists()
    with pytest.raises(ValueError, match='missing or invalid'):
        registry.mirror_locks(locks, media, offline=True)


def test_mirror_and_restore_resolve_independent_snapshots_concurrently(hosted_workspace, tmp_path, monkeypatch):
    sdk, workspace, calls = hosted_workspace
    locks = [tmp_path / 'Local.json', tmp_path / '@application.Viewer.json']
    second = tmp_path / 'hosted/second.json'
    second.write_bytes((tmp_path / 'hosted/index.json').read_bytes() + b'\n')
    lock = json.loads(locks[1].read_bytes())
    lock.update(index_sha256=packages.digest(second), index_url='https://example.org/second.json')
    locks[1].write_text(json.dumps(lock))
    media = tmp_path / 'media'
    serial = registry.mirror_locks(locks, media, plan_only=True)
    calls.clear()
    registry.mirror_locks(locks, media, jobs=2)
    calls.clear()
    plan = registry.restore_workspace(sdk, workspace, mirror=media, plan_only=True, jobs=2)
    assert [row['action'] for row in plan['packages']] == ['mirror', 'shared']
    assert not calls and not (tmp_path / 'store').exists()
    shutil.rmtree(media)
    original = registry.pinned_index
    rendezvous = Barrier(2, timeout=10)

    def concurrent(*args, **kwargs):
        rendezvous.wait()
        return original(*args, **kwargs)

    monkeypatch.setattr(registry, 'pinned_index', concurrent)
    assert registry.mirror_locks(locks[::-1], media, jobs=2, plan_only=True) == serial
    assert len(calls) == 2 and not media.exists()
    assert len(serial['indexes']) == 2 and len(serial['media']) == 1
    calls.clear()
    result = registry.restore_workspace(sdk, workspace, jobs=2)
    assert len(calls) == 3
    assert [row['cache_hit'] for row in result['packages']] == [False, True]
    assert [row['index_sha256'] for row in result['packages']] == [
        packages.digest(second), packages.digest(tmp_path / 'hosted/index.json')]


def test_mirror_collects_distinct_media_across_shared_and_individual_locks(shared_workspace, tmp_path):
    sdk, workspace, calls, lock, _ = shared_workspace
    media = tmp_path / 'portable media'
    locks = [lock, tmp_path / 'Local.json', tmp_path / '@application.Viewer.json', lock]
    receipt = registry.mirror_locks(locks, media, jobs=4)
    assert len(calls) == 2 and receipt['locks'] == sorted({packages.digest(path) for path in locks})
    assert len(receipt['indexes']) == len(receipt['archives']) == 1
    assert receipt['archive_bytes'] == receipt['download_bytes'] > 0
    calls.clear()
    shutil.rmtree(tmp_path / 'hosted')
    moved = tmp_path / 'moved'
    media.rename(moved)
    before = {path: path.stat().st_mtime_ns for path in moved.rglob('*')}
    expected = {**receipt, 'download_bytes': 0}
    assert registry.mirror_locks(locks[::-1], moved, offline=True) == expected
    assert registry.mirror_locks(locks, moved) == expected
    result, _ = package_cli(tmp_path, 'default', ['mirror', '--mirror-dir', moved, '--offline',
        '--lock-file', lock, '--lock-file', locks[1], '--lock-file', locks[2]])
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == expected
    plan = registry.restore_workspace(sdk, workspace, mirror=moved, plan_only=True)
    assert plan['download_bytes'] == 0 and [row['action'] for row in plan['packages']] == ['mirror']
    assert not (tmp_path / 'store').exists()
    restored = registry.restore_workspace(sdk, workspace, mirror=moved, jobs=3)
    assert not restored['packages'][0]['cache_hit']
    assert {path: path.stat().st_mtime_ns for path in moved.rglob('*')} == before
    shutil.rmtree(moved)
    assert registry.restore_workspace(sdk, workspace, offline=True)['packages'][0]['cache_hit']
    assert not calls


@pytest.mark.parametrize('damage', ['index', 'archive', 'missing', 'symlink', 'directory-link'])
def test_mirror_never_replaces_damaged_media_or_falls_back_to_http(hosted_workspace, tmp_path, damage):
    sdk, workspace, calls = hosted_workspace
    lock = tmp_path / 'Local.json'
    media = tmp_path / 'media'
    registry.mirror_locks([lock], media)
    calls.clear()
    archive = next((media / 'archives').glob('*.zip'))
    if damage == 'index':
        next(media.glob('index-*.json')).write_bytes(b'{}')
    elif damage == 'archive':
        data = archive.read_bytes()
        archive.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    elif damage == 'missing':
        archive.unlink()
    else:
        path = archive if damage == 'symlink' else archive.parent
        target = tmp_path / 'substitute'
        path.rename(target)
        path.symlink_to(target)
    with pytest.raises(ValueError):
        registry.mirror_locks([lock], media, offline=True)
    for plan in (True, False):
        with pytest.raises(ValueError):
            registry.restore_workspace(sdk, workspace, mirror=media, plan_only=plan)
    assert not calls and not (tmp_path / 'store').exists()


def test_mirror_rejects_inconsistent_contracts_before_publication(shared_workspace, tmp_path):
    sdk, workspace, calls, shared, _ = shared_workspace
    media = tmp_path / 'media'
    lock = tmp_path / 'Local.json'
    value = json.loads(lock.read_bytes())
    value['contract']['ownership'] = 'mrc'
    lock.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='mode lock'):
        registry.mirror_locks([shared, lock], media)
    assert not list(media.glob('index-*.json'))
    assert len(calls) == 2
    registry.mirror_locks([shared], media)
    assert len(calls) == 3 and calls[-1].endswith('index.json')
    with pytest.raises(ValueError, match='disjoint'):
        registry.restore(sdk, lock, media / 'store', mirror=media)
    with pytest.raises(ValueError, match='disjoint'):
        registry.mirror_locks([shared], tmp_path)


def test_offline_mirror_requires_local_snapshot_even_before_first_restore(hosted_workspace, tmp_path):
    sdk, workspace, calls = hosted_workspace
    media = tmp_path / 'media'
    for plan in (True, False):
        with pytest.raises(ValueError, match='pinned index'):
            registry.mirror_locks([tmp_path / 'Local.json'], media, offline=True, plan_only=plan)
    assert not media.exists()
    media.mkdir()
    with pytest.raises(ValueError, match='missing mirrored registry snapshot'):
        registry.restore_workspace(sdk, workspace, mirror=media)
    assert not calls and not list(media.iterdir())


def test_mirror_checks_each_lock_path_even_for_identical_content(hosted_workspace, tmp_path, monkeypatch):
    first, second = tmp_path / 'Local.json', tmp_path / 'same.json'
    shutil.copyfile(first, second)
    original = registry.download_archive

    def changing_lock(*args):
        second.write_bytes(b'{}')
        return original(*args)

    monkeypatch.setattr(registry, 'download_archive', changing_lock)
    media = tmp_path / 'media'
    with pytest.raises(ValueError, match='lock changed'):
        registry.mirror_locks([first, second], media)
    assert not list(media.glob('index-*.json'))


def test_mirror_fetch_rechecks_producing_sdk_and_direct_identity(hosted_workspace, tmp_path, monkeypatch):
    sdk, _, calls = hosted_workspace
    lock = tmp_path / 'Local.json'
    media = tmp_path / 'media'
    registry.mirror_locks([lock], media)
    calls.clear()
    value = json.loads(lock.read_bytes())
    store = tmp_path / 'new'
    args = (sdk, value['index_url'], value['index_sha256'], value['providers']['fixture.Top'])
    with pytest.raises(ValueError, match='module identity'):
        registry.fetch(*args, [('fixture.Top', 'wrong')], store, mirror=media)
    identity = packages.sdk_identity(sdk)
    monkeypatch.setattr(packages, 'sdk_identity', lambda _: {**identity, 'seal_sha256': '0' * 64})
    with pytest.raises(ValueError, match='SDK seal'):
        registry.fetch(*args, [('fixture.Top', 'top-v1')], store, mirror=media)
    assert not store.exists()
    monkeypatch.setattr(packages, 'sdk_identity', lambda _: identity)
    fetched = registry.fetch(*args, [('fixture.Top', 'top-v1')], store, mirror=media)
    assert not fetched['cache_hit'] and not calls


def test_dependency_check_links_local_lock_to_installed_identity(mixed_workspace, bundle):
    directory, manifest, _ = bundle
    local = mixed_workspace.parent / 'local/package.json'
    data = json.loads(local.read_bytes())
    data['dependencies'][0]['package'] = 'outdated'
    local.write_text(json.dumps(data))
    result = graph.check_dependencies(mixed_workspace)
    mismatch, = result['diagnostics']
    assert mismatch['code'] == 'package-mismatch'
    consumer, provider = mismatch['sites']
    assert consumer['location']['pointer'] == '/dependencies/0/package'
    index = next(i for i, row in enumerate(manifest['packages']) if row['module']['canonical_name'] == 'fixture.Top')
    assert provider['location']['pointer'] == f'/packages/{index}/module/package_identity'
    assert provider['location']['uri'] == (directory / 'package.json').as_uri()


def test_compact_mirror_cli_copies_only_selected_media_from_split_inputs(shared_workspace, tmp_path):
    _, _, calls, shared, _ = shared_workspace
    indexes, archives, output = (tmp_path / name for name in ('index shard', 'archive shard', 'output'))
    receipt = registry.mirror_locks([shared], indexes)
    calls.clear()
    archives.mkdir()
    (indexes / 'archives').rename(archives / 'archives')
    (archives / 'archives' / ('1' * 64 + '.zip')).write_bytes(b'unrelated archive')
    (indexes / ('index-' + '2' * 64 + '.json')).write_bytes(b'unrelated snapshot')
    command = ['mirror', '--mirror-dir', output, '--lock-file', shared, '--lock-file', tmp_path / 'Local.json',
               '--from-mirror', archives, '--from-mirror', indexes, '--from-mirror', archives, '--jobs', '2']
    result, _ = package_cli(tmp_path, 'default', [*command, '--plan'])
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)
    assert not output.exists() and not plan['pending_contracts']
    assert plan['copy_bytes'] == receipt['archive_bytes'] > 0
    assert plan['copy_index_bytes'] == plan['missing_index_bytes'] == plan['index_bytes'] > 0
    assert plan['download_bytes'] == plan['download_index_bytes'] == 0
    assert [item['action'] for item in plan['media']] == ['copy']
    result, _ = package_cli(tmp_path, 'default', command)
    assert result.returncode == 0, result.stderr
    copied = json.loads(result.stdout)
    assert copied['copied_indexes'] == receipt['indexes']
    assert copied['copied_archives'] == receipt['archives']
    files = [path for path in output.rglob('*') if path.is_file()]
    assert len(files) == 2 and sum(path.stat().st_size for path in files) == plan['copy_bytes'] + plan['index_bytes']
    for path in files:
        original = (indexes if path.suffix == '.json' else archives) / path.relative_to(output)
        assert path.read_bytes() == original.read_bytes() and not path.samefile(original)
        original.write_bytes(b'changed after collection')
    warm = registry.mirror_locks([shared], output, seeds=[indexes, archives], plan_only=True)
    assert not calls and warm['copy_bytes'] == warm['copy_index_bytes'] == 0
    assert warm['media'][0]['action'] == 'cached'
    assert registry.mirror_locks([shared], output, offline=True) == {**receipt, 'download_bytes': 0}


def test_seeded_mirror_downloads_only_explicit_misses(hosted_workspace, tmp_path):
    _, _, calls = hosted_workspace
    locks = [tmp_path / 'Local.json']
    seed, output = tmp_path / 'seed', tmp_path / 'output'
    seed.mkdir()
    with pytest.raises(ValueError, match='offline registry replay'):
        registry.mirror_locks(locks, output, seeds=[seed])
    assert not calls and not output.exists()
    receipt = registry.mirror_locks(locks, seed)
    calls.clear()
    archive = next((seed / 'archives').glob('*.zip'))
    archive.unlink()
    plan = registry.mirror_locks(locks, output, seeds=[seed], plan_only=True)
    assert plan['media'][0]['action'] == 'missing' and plan['pending_contracts'] == plan['locks']
    assert not plan['download_bytes'] and not output.exists()
    with pytest.raises(ValueError, match='missing registry archive'):
        registry.mirror_locks(locks, output, seeds=[seed])
    assert not calls and not output.exists()
    online = registry.mirror_locks(locks, output, seeds=[seed], allow_downloads=True, plan_only=True)
    assert online['media'][0]['action'] == 'download' and not calls
    filled = registry.mirror_locks(locks, output, seeds=[seed], allow_downloads=True)
    assert filled['download_bytes'] == online['download_bytes'] == receipt['archive_bytes']
    assert len(calls) == 1 and calls[0].endswith(archive.name)
    assert not archive.exists()
    calls.clear()
    next(output.glob('index-*.json')).unlink()
    next(seed.glob('index-*.json')).unlink()
    filled = registry.mirror_locks(locks, output, seeds=[seed], allow_downloads=True)
    assert len(calls) == 1 and calls[0].endswith('index.json')
    assert filled['download_index_bytes'] == plan['index_bytes'] and filled['download_bytes'] == 0


@pytest.mark.parametrize('damage', ['index', 'archive', 'link', 'oversize'])
def test_mirror_rejects_damaged_first_seed_without_fallback(hosted_workspace, tmp_path, damage):
    _, _, calls = hosted_workspace
    locks = [tmp_path / 'Local.json']
    seed, backup, output = tmp_path / 'seed', tmp_path / 'backup', tmp_path / 'output'
    registry.mirror_locks(locks, seed)
    calls.clear()
    shutil.copytree(seed, backup)
    archive = next((seed / 'archives').glob('*.zip'))
    if damage == 'index':
        next(seed.glob('index-*.json')).write_bytes(b'{}')
    elif damage == 'link':
        archive.unlink()
        archive.symlink_to(backup / 'archives' / archive.name)
    elif damage == 'oversize':
        archive.write_bytes(archive.read_bytes() + b'x')
    else:
        archive.write_bytes(b'x' * archive.stat().st_size)
    for plan in (True, False):
        with pytest.raises(ValueError, match='registry index|archive'):
            registry.mirror_locks(locks, output, seeds=[seed, backup], allow_downloads=True, plan_only=plan)
        assert not calls and not list(output.rglob('*.zip')) and not list(output.glob('index-*.json'))


def test_mirror_rejects_ambiguous_inputs(hosted_workspace, tmp_path):
    locks = [tmp_path / 'Local.json']
    seed = tmp_path / 'hosted'
    with pytest.raises(ValueError, match='disjoint'):
        registry.mirror_locks(locks, seed / 'output', seeds=[seed])
    with pytest.raises(ValueError, match='requires --from-mirror'):
        registry.mirror_locks(locks, tmp_path / 'out', allow_downloads=True)
    with pytest.raises(ValueError, match='verifies only'):
        registry.mirror_locks(locks, tmp_path / 'out', seeds=[seed], offline=True)
