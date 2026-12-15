"""Qualify immutable publication, relocation and source-free package consumers."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Thread

if __package__:
    from . import binary_packages as packages
    from .source_graph import build_graph
else:
    sys.dont_write_bytecode = True
    import binary_packages as packages
    from build import build_graph


class RegistryHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def registry_command(sdk: Path, work: Path, *arguments: str, rejection: str | None = None) -> dict:
    env = packages.environment(sdk)
    env.update(NO_PROXY='127.0.0.1', no_proxy='127.0.0.1')
    command = [str(sdk / 'bin/objc3c-package'), *arguments]
    result = subprocess.run(command, cwd=work, env=env, capture_output=True, text=True, timeout=180)
    if rejection is not None:
        if result.returncode != 1 or result.stdout or rejection not in result.stderr or 'Traceback' in result.stderr:
            raise ValueError('unexpected registry rejection: ' + result.stderr)
        return {}
    if result.returncode:
        raise ValueError('installed package command failed: ' + result.stderr)
    return json.loads(result.stdout)


@contextmanager
def serve_snapshot(publication: dict):
    host = Path(publication['snapshot']).parent
    handler = partial(RegistryHandler, directory=host)
    with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/{Path(publication['snapshot']).name}"
            yield url
        finally:
            server.shutdown()
            worker.join()


def qualify_hosted_registry(sdk: Path, root: Path, publication: dict, application: Path,
                            selection: list[tuple[str, str]], modules: list[str]) -> dict:
    host = Path(publication['snapshot']).parent
    archive = Path(publication['archive'])
    store = root / 'registry store'
    identity = publication['content_sha256']
    module_args = [part for name, package in selection for part in ('--module', name, package)]

    def execute(phase: str, fetched: dict) -> dict:
        report = registry_command(sdk, root, 'consume', '--package', fetched['package'],
                                  '--content-sha256', identity, '--application', str(application),
                                  '--output-dir', str(root / ('registry-' + phase)))
        if (report['status'] != 'PASS' or report['package_content_sha256'] != identity or
                report['modules'] != modules or report['provider_compilations'] or len(report['commands']) != 2):
            raise ValueError('hosted consumer rebuilt a provider or lost its dependency closure')
        return {'sdk_seal': report['sdk_seal'], 'executable_sha256': report['executable_sha256'],
                'provider_compilations': report['provider_compilations']}

    with serve_snapshot(publication) as url:
        lock = ['fetch', '--index-url', url, '--index-sha256', publication['index_sha256']]
        local = ['--store', str(store)]
        registry_command(sdk, root, *lock, '--content-sha256', '0' * 64, *module_args, *local,
                         rejection='registry does not contain the requested package content lock')
        fetch = [*lock, '--content-sha256', identity]
        registry_command(sdk, root, *fetch, '--module', selection[0][0], 'wrong-package-lock', *local,
                         rejection='registry entry does not match the requested module identity locks')
        unavailable = archive.with_suffix('.unavailable')
        archive.rename(unavailable)
        try:
            registry_command(sdk, root, *fetch, *module_args, *local, rejection='registry archive is unavailable')
        finally:
            unavailable.rename(archive)
        if (store / identity).exists() or (store / '.registry').exists():
            raise ValueError('rejected registry fetch populated the cache')
        online = registry_command(sdk, root, *fetch, *module_args, *local)
        if online['cache_hit'] or online['archive_sha256'] != publication['archive_sha256']:
            raise ValueError('hosted consumer did not fetch the pinned archive')
        online_execution = execute('online', online)

    shutil.rmtree(host)
    relocated = root / 'relocated registry store'
    store.rename(relocated)
    offline = registry_command(sdk, root, *fetch, *module_args, '--store', str(relocated), '--offline')
    if offline != {**online, 'cache_hit': True, 'package': str(relocated / identity)}:
        raise ValueError('offline registry replay did not resolve the same package locks')
    return {'status': 'PASS', 'index_sha256': publication['index_sha256'],
            'archive_sha256': publication['archive_sha256'], 'content_sha256': identity,
            'module_locks': [list(pair) for pair in selection], 'modules': modules,
            'producer_sources_removed': True, 'host_removed': True, 'cache_relocated': True,
            'online_execution': online_execution, 'offline_execution': execute('offline', offline),
            'rejections': ['missing-content-lock', 'wrong-module-lock', 'unavailable-archive']}


def qualify_case(sdk: Path, output: Path, language: str, standard: str, ownership: str, optimization: str,
                 *, registry_witness: bool = False) -> dict:
    label = '-'.join((language, standard, ownership, optimization))
    with tempfile.TemporaryDirectory(prefix="objc3 binary 'outside checkout ") as temporary:
        root = Path(temporary)
        sources = root / 'sources'
        shutil.copytree(sdk / 'share/objc3c/examples/packages', sources)
        suffix = {'objective-c': '.m', 'objective-c++': '.mm', 'c++': '.cpp'}[language]
        for manifest in sources.glob('*/package.json'):
            data = json.loads(manifest.read_text())
            old = manifest.parent / data['source']
            new = old.with_suffix(suffix)
            if old != new:
                old.rename(new)
            data.update(language=language, standard=standard, ownership=ownership, provider_ownership=ownership, source=new.name)
            manifest.write_text(json.dumps(data))
        workspace = sources / 'workspace.json'
        config = json.loads(workspace.read_text())
        app = config['application']
        old = sources / app['root'] / app['source']
        new = old.with_suffix(suffix)
        if old != new:
            old.rename(new)
        app.update(language=language, standard=standard, ownership=ownership, source=new.name)
        if optimization == 'O0':
            # Two private translation units with the same basename exercise module
            # ownership, independent output directories and relocatable publication.
            leaf = sources / 'leaf'
            leaf_manifest = leaf / 'package.json'
            leaf_config = json.loads(leaf_manifest.read_bytes())
            unit = 'support' + suffix
            leaf_config['implementation_sources'] = [unit, 'nested/' + unit]
            packages.write_json(leaf_manifest, leaf_config)
            primary = leaf / leaf_config['source']
            body = primary.read_text()
            if 'int leaf(void) { return 40; }' not in body:
                raise ValueError('installed leaf no longer contains the expected implementation')
            primary.write_text(body.replace('int leaf(void) { return 40; }',
                'int leaf(void) { extern int private_answer(void); return private_answer(); }'))
            (leaf / unit).write_text('int private_answer(void) { extern int base(void); return base() + 1; }\n')
            (leaf / 'nested').mkdir()
            (leaf / 'nested' / unit).write_text('int base(void) { return 39; }\n')
            app['implementation_sources'] = [unit]
            new.write_text(new.read_text().replace('int main(void) {',
                'int check_answer(void);\nint main(void) { if (check_answer()) return 15;'))
            (new.parent / unit).write_text(
                '#ifdef __OBJC__\n@import fixture.Top;\nint check_answer(void) { return @fixture.Top.answer() != 42; }\n'
                '#else\nint check_answer(void) { return answer() != 42; }\n#endif\n')
        workspace.write_text(json.dumps(config))
        built = root / 'built'
        build_graph(sdk, workspace, built, optimization)
        published = packages.publish(sdk, built, root / 'publication')
        # Re-publication is reproducible and reuses the verified immutable entry.
        if packages.publish(sdk, built, root / 'publication') != published:
            raise ValueError('unchanged publication did not reproduce its content identity')
        package = Path(published['package'])
        identity = published['content_sha256']
        archive = root / 'provider.zip'
        exported = packages.export_archive(package, identity, archive)
        if packages.export_archive(package, identity, root / 'repeated.zip')['archive_sha256'] != exported['archive_sha256']:
            raise ValueError('unchanged package did not reproduce its archive bytes')
        selection = [(edge['name'], edge['package']) for edge in app['dependencies']]
        publication = None
        if registry_witness:
            publication = registry_command(sdk, root, 'registry-publish', '--package', str(package),
                                           '--content-sha256', identity, '--registry-dir', str(root / 'registry host'))
        inspection = packages.inspect(archive, identity, selection)
        if inspection != packages.inspect(package, identity, selection):
            raise ValueError('archive inspection differs from the original package directory')
        installed = packages.install(archive, identity, root / 'installed')
        if packages.install(package, identity, root / 'installed') != installed:
            raise ValueError('unchanged installation was not idempotent')
        relocated = root / 'relocated packages'
        (root / 'installed').rename(relocated)
        package = relocated / published['content_sha256']
        client = root / 'client'
        client.mkdir()
        shutil.copyfile(new, client / new.name)
        for unit in app.get('implementation_sources', []):
            shutil.copyfile(new.parent / unit, client / unit)
        application = client / 'application.json'
        application.write_text(json.dumps({'schema': packages.CONSUMER, **{key: value for key, value in app.items() if key != 'root'}}))
        shutil.rmtree(sources)
        shutil.rmtree(built)
        shutil.rmtree(root / 'publication')
        archive.unlink()
        report = packages.consume(sdk, package, published['content_sha256'], application, root / 'consumer')
        expected_units = 2 if optimization == 'O0' else 1
        if (report['provider_compilations'] or report['consumer_compilations'] != expected_units or
                len(report['commands']) != expected_units + 1 or len(report['modules']) != 4):
            raise ValueError('binary consumer rebuilt a provider or lost its dependency closure')
        packages.write_json(output / (label + '-consumer.json'), report)
        negatives = []
        for case in ('wrong-content', 'wrong-sdk', 'wrong-mode', 'wrong-package', 'private-visibility', 'damaged-object', 'damaged-interface', 'damaged-sidecar'):
            expected = published['content_sha256']
            original = application.read_bytes()
            original_source = (client / new.name).read_bytes()
            damaged, payload = None, None
            if case == 'wrong-content':
                expected = '0' * 64
            elif case == 'wrong-sdk':
                damaged = package / 'package.json'
                payload = damaged.read_bytes()
                data = json.loads(payload)
                data['sdk_seal'] = '0' * 64
                expected = packages.content_hash(data)
                damaged.chmod(0o644)
                damaged.write_text(json.dumps(data))
            elif case in ('wrong-mode', 'wrong-package'):
                data = json.loads(original)
                if case == 'wrong-mode':
                    data['ownership'] = 'mrc' if ownership == 'arc' else 'arc'
                else:
                    data['dependencies'][0]['package'] = 'wrong-package-lock'
                application.write_text(json.dumps(data))
            elif case == 'private-visibility':
                source = client / new.name
                source.write_bytes(original_source.replace(b'@fixture.Top.answer()', b'@fixture.Right.right()') if language != 'c++' else original_source.replace(b'answer() == 42', b'right() == 42'))
            else:
                extension = {'damaged-object': 'module.o', 'damaged-interface': 'fixture.Leaf.objc3i', 'damaged-sidecar': 'fixture.Leaf.objc3i.json'}[case]
                damaged = package / 'modules/fixture.Leaf' / extension
                payload = damaged.read_bytes()
                damaged.chmod(0o644)
                damaged.write_bytes(b'damaged artifact')
            rejected = root / 'consumer' if case == 'private-visibility' else root / ('rejected-' + case)
            prior_object = packages.digest(rejected / 'application.o') if case == 'private-visibility' else None
            try:
                packages.consume(sdk, package, expected, application, rejected)
            except (ValueError, OSError, packages.subprocess.SubprocessError) as error:
                reasons = {'wrong-content': ('content identity differs',),
                           'wrong-sdk': ('exact producing SDK',),
                           'wrong-mode': ('identity or mode lock', 'ownership must'),
                           'wrong-package': ('identity or mode lock',)}
                if case != 'private-visibility' and not any(
                        reason in str(error) for reason in reasons.get(case, ('artifact hash differs',))):
                    raise ValueError('binary consumer rejected for an unexpected reason: ' + case) from error
                if (rejected / 'consumer-report.json').exists():
                    raise ValueError('a rejected consumer retained a success report') from error
                if case != 'private-visibility' and rejected.exists():
                    raise ValueError('invalid package lock reached compilation') from error
                compile_log = rejected / 'command-0.log'
                logs = [compile_log] if compile_log.exists() else []
                if case == 'private-visibility' and (not logs or ('right' not in compile_log.read_text())):
                    raise ValueError('private module rejection lacks the expected diagnostic') from error
                if prior_object and packages.digest(rejected / 'application.o') != prior_object:
                    raise ValueError('rejected consumer replaced its prior object') from error
                for log in logs:
                    shutil.copyfile(log, output / (label + '-' + case + '-' + log.name))
                negatives.append(case)
            else:
                raise ValueError('invalid binary consumer was accepted: ' + case)
            finally:
                application.write_bytes(original)
                (client / new.name).write_bytes(original_source)
                if damaged:
                    damaged.write_bytes(payload)
                    damaged.chmod(0o444)
        result = {'language': language, 'standard': standard, 'ownership': ownership, 'optimization': optimization,
                  'content_sha256': published['content_sha256'], 'sdk_seal': report['sdk_seal'],
                  'archive_sha256': exported['archive_sha256'], 'archive_inspection_reproduced': True,
                  'modules': report['modules'], 'provider_compilations': 0, 'relocated': True,
                  'consumer_compilations': report['consumer_compilations'],
                  'producer_sources_removed': True, 'failed_consumer_record_removed': True,
                  'rejected_object_preserved': True, 'rejections': negatives}
        if publication is not None:
            result['hosted_registry'] = qualify_hosted_registry(sdk, root, publication, application, selection,
                                                                report['modules'])
        return result


def qualify_locked_build(sdk: Path, root: Path, application: Path, providers: list, expected: dict) -> dict:
    host = root / 'composed registry'
    store = root / 'restored providers'
    lock_file = application.with_name('dependencies.lock.json')
    previous = root / 'previous.lock.json'
    for path, signature in providers:
        publication = registry_command(sdk, root, 'registry-publish', '--package', str(path),
                                       '--content-sha256', signature, '--registry-dir', str(host))
        if not previous.exists():
            original = json.loads(application.read_bytes())
            original['dependencies'] = [edge for edge in original['dependencies'] if edge['name'] == 'fixture.Left']
            initial = application.with_name('initial.json')
            packages.write_json(initial, original)
            with serve_snapshot(publication) as initial_url:
                prior = registry_command(sdk, root, 'lock', '--application', str(initial), '--index-url', initial_url,
                                         '--index-sha256', publication['index_sha256'], '--resolve')
                packages.write_json(previous, prior)
            initial.unlink()
    with serve_snapshot(publication) as url:
        lock = registry_command(sdk, root, 'lock', '--application', str(application), '--index-url', url,
                                '--index-sha256', publication['index_sha256'], '--resolve')
        index = json.loads(Path(publication['snapshot']).read_bytes())
        entries = [index['packages'][signature] for _, signature in providers]
        local = registry_command(sdk, root, 'lock', '--application', str(application), '--index-url', url,
                                 '--index-sha256', publication['index_sha256'], '--resolve',
                                 '--index-file', publication['snapshot'], '--target', entries[0]['target'],
                                 '--sdk-seal', entries[0]['sdk_seal'], '--optimization', 'O2')
        if local != lock:
            raise ValueError('local and hosted index resolution produced different locks')
        review = registry_command(sdk, root, 'lock', '--application', str(application), '--index-url', url,
                                  '--index-sha256', publication['index_sha256'], '--resolve',
                                  '--previous-lock', str(previous), '--review')
        if (review['lock'] != lock or review['unchanged_modules'] != ['fixture.Left'] or
                review['provider_changes'] != {'fixture.Right': {'before': None, 'after': expected['fixture.Right']}}
                or 'index_sha256' not in review['snapshot_changes']):
            raise ValueError('incremental resolution changed the original provider or lost the new import')
        packages.write_json(lock_file, review['lock'])
        plan = registry_command(sdk, root, 'restore', '--lock-file', str(lock_file), '--store', str(store), '--plan')
        if (plan['download_bytes'] != sum(entry['archive_bytes'] for entry in entries)
                or [row['action'] for row in plan['packages']] != ['download', 'download'] or store.exists()):
            raise ValueError('cold restore plan miscounted transfers or wrote to the store')
        provider_manifest = sdk / 'share/objc3c/examples/packages/top/package.json'
        library_lock = registry_command(sdk, root, 'lock', '--library', str(provider_manifest), '--index-url', url,
                                        '--index-sha256', publication['index_sha256'], '--resolve')
        packages.write_json(root / 'library.lock.json', library_lock)
        mirror = root / 'locked media'
        collect = ['mirror', '--lock-file', str(lock_file), '--lock-file', str(root / 'library.lock.json'),
                   '--jobs', '2', '--mirror-dir']
        preview = registry_command(sdk, root, *collect, str(mirror), '--plan')
        if (mirror.exists() or preview['status'] != 'PLANNED' or
                preview['download_bytes'] != plan['download_bytes'] or
                preview['pending_contracts'] != preview['locks'] or
                any(row['locks'] != preview['locks'] for row in preview['media'])):
            raise ValueError('cold mirror plan lost shared consumers or wrote to disk')
        media = registry_command(sdk, root, *collect, str(mirror))
        size = sum(path.stat().st_size for path in mirror.rglob('*') if path.is_file())
        if size != preview['missing_index_bytes'] + preview['download_bytes']:
            raise ValueError('cold mirror plan differed from the collected file sizes')
        if len(media['archives']) != 2 or media['download_bytes'] != plan['download_bytes']:
            raise ValueError('registry mirror did not share locked archives across consumers')
        restored = registry_command(sdk, root, 'restore', '--lock-file', str(lock_file), '--store', str(store),
                                    '--jobs', '2')
        if len(restored['packages']) != 2 or any(row['cache_hit'] for row in restored['packages']):
            raise ValueError('cold registry restore did not fetch both independent providers')
    shutil.rmtree(host)
    moved = root / 'moved media'
    mirror.rename(moved)
    inventory = registry_command(sdk, root, *collect, str(moved), '--offline', '--plan')
    if (inventory['download_bytes'] or inventory['missing_index_bytes'] or inventory['pending_contracts']
            or inventory['archives'] != media['archives'] or any(row['action'] != 'cached' for row in inventory['media'])):
        raise ValueError('relocated mirror plan did not verify all media offline')
    verified = registry_command(sdk, root, *collect, str(moved), '--offline')
    if verified != {**media, 'download_bytes': 0}:
        raise ValueError('relocated registry mirror failed offline verification')
    # Reassemble split worker artifacts without a registry, then remove both
    # inputs before testing a fresh restore from the selected media alone.
    shard = root / 'archive shard'
    (shard / 'archives').mkdir(parents=True)
    archive = moved / 'archives' / (media['archives'][0] + '.zip')
    archive.rename(shard / 'archives' / archive.name)
    compact = root / 'compact mirror'
    assemble = [*collect, str(compact), '--from-mirror', str(shard), '--from-mirror', str(moved)]
    selection = registry_command(sdk, root, *assemble, '--plan')
    if (compact.exists() or selection['pending_contracts'] or selection['copy_bytes'] != media['archive_bytes']
            or selection['copy_index_bytes'] != inventory['index_bytes'] or selection['download_bytes']
            or selection['download_index_bytes'] or any(row['action'] != 'copy' for row in selection['media'])):
        raise ValueError('offline mirror assembly plan lost selected media or wrote to disk')
    assembled = registry_command(sdk, root, *assemble)
    if (assembled['copied_archives'] != media['archives'] or assembled['copied_indexes'] != media['indexes']
            or assembled['copy_bytes'] + assembled['copy_index_bytes'] != size):
        raise ValueError('offline mirror assembly differed from the planned transfer')
    shutil.rmtree(moved)
    shutil.rmtree(shard)
    mirror_store = root / 'empty store'
    hydrated = registry_command(sdk, root, 'restore', '--lock-file', str(lock_file), '--store', str(mirror_store),
                                '--mirror-dir', str(compact), '--jobs', '2')
    if hydrated['providers'] != restored['providers'] or any(row['cache_hit'] for row in hydrated['packages']):
        raise ValueError('offline mirror did not populate a fresh store')
    shutil.rmtree(compact)
    shutil.rmtree(store)
    relocated = root / 'moved providers'
    mirror_store.rename(relocated)
    replay = registry_command(sdk, root, 'restore', '--lock-file', str(lock_file), '--store', str(relocated),
                              '--plan', '--offline')
    if replay['download_bytes'] or [row['action'] for row in replay['packages']] != ['cached', 'cached']:
        raise ValueError('relocated restore plan failed to verify the cached providers')
    args = ['build', '--application', str(application), '--lock-file', str(lock_file), '--offline', '--jobs', '2',
            '--store', str(relocated), '--output-dir', str(root / 'locked consumer')]
    built = registry_command(sdk, root, *args)
    receipt = built['registry']
    if (built['provider_compilations'] or built['module_package_content_sha256'] != expected or
            len([arg for arg in built['commands'][1] if arg.endswith('/module.o')]) != len(expected) or
            receipt['lock_sha256'] != restored['lock_sha256'] or len(receipt['packages']) != 2 or
            not all(row['cache_hit'] for row in receipt['packages'])):
        raise ValueError('offline registry build failed to reuse the locked shared provider')
    lock['contract']['dependencies'][0]['package'] = 'wrong-identity'
    packages.write_json(lock_file, lock)
    registry_command(sdk, root, *args, rejection='consumer dependencies or mode differ from the registry lock')
    if (root / 'locked consumer/consumer-report.json').exists():
        raise ValueError('rejected locked build retained a stale success report')
    return {'status': 'PASS', 'index_sha256': receipt['index_sha256'], 'lock_sha256': receipt['lock_sha256'],
            'providers': receipt['providers'], 'executable_sha256': built['executable_sha256'],
            'offline': True, 'stale_identity_rejected': True, 'local_index_reproduced': True,
            'retained_providers': review['unchanged_modules'], 'mirror_archives': media['archives'],
            'mirror_file_bytes': size, 'offline_mirror_download_bytes': inventory['download_bytes'],
            'cold_download_bytes': plan['download_bytes'], 'offline_download_bytes': replay['download_bytes']}


def qualify_mixed_workspace(sdk: Path, root: Path, providers: list) -> dict:
    """Compile a local re-exporter over two relocated providers and republish the closure."""
    example = sdk / 'share/objc3c/examples/packages'
    for name in ('app', 'top'):
        shutil.copytree(example / name, root / name)
    config = json.loads((example / 'workspace.json').read_bytes())
    config['packages'] = ['top/package.json']
    config['binary_packages'] = [{'directory': path.relative_to(root).as_posix(), 'content_sha256': sha}
                                 for path, sha in providers]
    workspace = root / 'mixed.json'
    packages.write_json(workspace, config)
    output = root / 'mixed build'
    cold = build_graph(sdk, workspace, output, 'O2')
    suite = root / 'tests.json'
    packages.write_json(suite, {'schema': 'objc3c.workspace-tests.v1', 'cases': {
        'mixed': {'product': '@application', 'args': [], 'stdin': '', 'stdout': '', 'stderr': '', 'exit': 0}}})
    warm = build_graph(sdk, workspace, output, 'O2', test_suite=suite)
    tests = json.loads(Path(warm['tests']['report']).read_bytes())
    commands = json.loads(Path(warm['compilation_database']['path']).read_bytes())
    if (tests['status'] != 'PASS' or tests['cases']['mixed']['executable_sha256'] != cold['executable_sha256']
            or not Path(warm['tests']['junit']).is_file() or len(commands) != 2 or
            sorted(row['arguments'] for row in commands) !=
            sorted(warm['nodes'][name]['argv'] for name in ('fixture.Top', '@application'))):
        raise ValueError('mixed workspace did not test the expected executable and record both local compilations')
    imported = sorted(name for name, node in cold['nodes'].items() if 'binary_sha256' in node)
    if (imported != ['fixture.Leaf', 'fixture.Left', 'fixture.Right'] or
            any('argv' in cold['nodes'][name] for name in imported) or
            not all(node['reused'] for node in warm['nodes'].values()) or
            cold['executable_sha256'] != warm['executable_sha256']):
        raise ValueError('mixed package build did not reuse its verified providers and local compilation')
    # Resolve two consumers against the relocated cache after the host is gone.
    # The application and library see different visibility for the same module.
    shared = {**config, 'application': {**config['application'], 'dependencies': [
        *config['application']['dependencies'],
        {'name': 'fixture.Left', 'package': 'left-v1', 'visibility': 'private'}]},
        'binary_packages': [{'workspace_lock': 'shared.lock.json', 'store': 'moved providers'}]}
    packages.write_json(workspace, shared)
    single = json.loads((root / 'library.lock.json').read_bytes())
    snapshot = root / 'moved providers/.registry' / (single['index_sha256'] + '.json')
    lock = registry_command(sdk, root, 'lock', '--workspace', str(workspace), '--resolve',
                            '--index-url', single['index_url'], '--index-sha256', single['index_sha256'],
                            '--index-file', str(snapshot))
    packages.write_json(root / 'shared.lock.json', lock)
    checked = registry_command(sdk, root, 'check-lock', '--workspace', str(workspace),
                               '--index-file', str(snapshot))
    replay = registry_command(sdk, root, 'restore', '--workspace', str(workspace), '--offline', '--jobs', '2')
    if (not checked['index_checked'] or checked['consumers'] != ['@application', 'fixture.Top'] or checked['consumers'] != replay['consumers']
            or lock['providers'] != single['providers'] or len(replay['packages']) != 2
            or not all(row['cache_hit'] for row in replay['packages'])):
        raise ValueError('shared workspace lock did not reproduce both consumers and providers')
    locked = build_graph(sdk, workspace, output, 'O2', test_suite=suite)
    if locked['tests']['count'] != 1 or not locked['nodes']['fixture.Top']['reused']:
        raise ValueError('shared workspace lock invalidated the unchanged library or lost the application test')
    library = {key: value for key, value in config.items() if key != 'application'}
    library['binary_packages'] = [{'consumer': 'fixture.Top', 'store': 'moved providers',
                                   'lock_file': 'library.lock.json'}]
    library['libraries'] = [{'name': 'fixture.Top', 'package': 'top-v1'}]
    packages.write_json(workspace, library)
    restored = registry_command(sdk, root, 'restore', '--workspace', str(workspace), '--offline')
    if (restored['consumers'] != ['fixture.Top'] or len(restored['packages']) != 2 or
            not all(row['cache_hit'] for row in restored['packages'])):
        raise ValueError('library workspace failed to restore both relocated providers offline')
    shutil.rmtree(output)
    libraries = build_graph(sdk, workspace, output, 'O2')
    if (libraries['executable'] is not None or (output / 'application.bin').exists() or
            '@application' in libraries['nodes'] or libraries['modules'] != cold['modules']):
        raise ValueError('library-only build ran an application or changed the module interfaces')
    selected = {}
    for side, (_, expected) in zip(('Left', 'Right'), providers, strict=True):
        name = 'fixture.' + side
        subset = packages.publish(sdk, output, root / 'combined', selections=[(name, side.lower() + '-v1')])
        if subset['content_sha256'] != expected:
            raise ValueError('selective publication changed the installed closure: ' + name)
        selected[name] = expected
    published = packages.publish(sdk, output, root / 'combined')
    shutil.rmtree(output)
    shutil.rmtree(root / 'top')
    client = root / 'app/application.json'
    app = dict(config['application'])
    del app['root']
    packages.write_json(client, {**app, 'schema': packages.CONSUMER})
    final = packages.consume(sdk, Path(published['package']), published['content_sha256'], client,
                             root / 'combined consumer')
    if final['modules'] != cold['order'] or final['provider_compilations']:
        raise ValueError('republished mixed closure lost an installed dependency')
    return {'status': 'PASS', 'binary_modules': imported, 'warm_reuse': sorted(warm['nodes']),
            'content_sha256': published['content_sha256'], 'republished_modules': final['modules'],
            'workspace_tests': tests['status'], 'workspace_restore': restored['status'],
            'workspace_lock': checked,
            'local_compile_commands': len(commands),
            'selected_publications': selected, 'libraries': libraries['libraries']}


def qualify_composition(sdk: Path, output: Path) -> dict:
    """Build independent publishers and link their shared native provider once."""
    with tempfile.TemporaryDirectory(prefix="objc3 composed 'packages ") as temporary:
        root = Path(temporary)
        sources = root / 'producer'
        shutil.copytree(sdk / 'share/objc3c/examples/packages', sources)
        workspace = sources / 'workspace.json'
        config = json.loads(workspace.read_text())
        app = config['application']
        provider_main = sources / app['root'] / app['source']
        closures = []
        direct = []
        for side, value, visibility in (('Left', 41, 'public'), ('Right', 42, 'private')):
            name, package = 'fixture.' + side, side.lower() + '-v1'
            edge = {'name': name, 'package': package, 'visibility': visibility}
            direct.append(edge)
            app['dependencies'] = [edge]
            config['packages'] = ['leaf/package.json', side.lower() + '/package.json']
            workspace.write_text(json.dumps(config))
            provider_main.write_text(f'@import {name};\nint main(void) {{ return @{name}.{side.lower()}() != {value}; }}\n')
            build = root / ('build-' + side)
            build_graph(sdk, workspace, build, 'O2')
            published = packages.publish(sdk, build, root / 'publication')
            signature = published['content_sha256']
            installed = packages.install(Path(published['package']), signature, root / 'installed')
            closures.append((Path(installed['package']).name, signature))
            shutil.rmtree(build)
        shutil.rmtree(sources)
        shutil.rmtree(root / 'publication')
        relocated = root / 'relocated packages'
        (root / 'installed').rename(relocated)
        primary, additional = ((relocated / name, signature) for name, signature in closures)
        client = root / 'client'
        client.mkdir()
        source = client / 'main.m'
        source.write_text('@import fixture.Left;\n@import fixture.Right;\n'
                          'int main(void) {\n'
                          '  return @fixture.Left.left() != 41 || @fixture.Right.right() != 42 ||\n'
                          '         @fixture.Leaf.leaf() != 40;\n}\n')
        application = client / 'application.json'
        config = {'schema': packages.CONSUMER, 'source': source.name, 'dependencies': direct,
                  **{key: app[key] for key in packages.MODE}}
        application.write_text(json.dumps(config))
        result = packages.consume(sdk, *primary, application, root / 'consumer', additional=(additional,))
        expected = {'fixture.Leaf': primary[1], 'fixture.Left': primary[1], 'fixture.Right': additional[1]}
        objects = [name for name in result['commands'][1] if name.endswith('/module.o')]
        if (result['provider_compilations'] or result['modules'] != list(expected) or
                result['module_package_content_sha256'] != expected or len(objects) != len(expected)):
            raise ValueError('composed consumer did not link the expected unique provider objects')

        locked = qualify_locked_build(sdk, root, application, [primary, additional], expected)
        mixed = qualify_mixed_workspace(sdk, root, [primary, additional])
        # The presence of the left closure cannot expose its public path when
        # the client imports only the right closure's private dependency.
        config['dependencies'] = direct[1:]
        application.write_text(json.dumps(config))
        source.write_text('@import fixture.Right;\nint main(void) { return @fixture.Leaf.leaf(); }\n')
        rejection = root / 'private-rejection'
        try:
            packages.consume(sdk, *primary, application, rejection, additional=(additional,))
        except subprocess.CalledProcessError as error:
            log = rejection / 'command-0.log'
            if ('fixture.Leaf' not in log.read_text() or
                    (rejection / 'consumer-report.json').exists()):
                raise ValueError('composed consumer rejected for an unexpected reason') from error
            shutil.copyfile(log, output / 'composition-private-rejection.log')
        else:
            raise ValueError('unselected package exposed a private transitive module')
        packages.write_json(output / 'composition-consumer.json', result)
        return {'status': 'PASS', 'packages': result['package_content_sha256s'],
                'module_packages': expected, 'linked_objects': len(objects), 'locked_build': locked,
                'mixed_workspace': mixed,
                'relocated': True, 'producer_sources_removed': True, 'private_visibility_rejected': True}


def qualify(sdk: Path, output: Path) -> dict:
    sdk, output = sdk.resolve(strict=True), output.resolve()
    packages.disjoint(output, sdk)
    output.mkdir(parents=True, exist_ok=True)
    receipt = output / 'qualification.json'
    receipt.unlink(missing_ok=True)
    modes = [('objective-c', 'c17', ownership) for ownership in ('arc', 'mrc')]
    modes += [('objective-c++', standard, ownership) for standard in ('c++20', 'c++23') for ownership in ('arc', 'mrc')]
    modes += [('c++', standard, 'none') for standard in ('c++20', 'c++23')]
    cases = []
    try:
        for mode in modes:
            for optimization in ('O0', 'O2'):
                registry_witness = mode == ('objective-c', 'c17', 'arc') and optimization == 'O2'
                cases.append(qualify_case(sdk, output, *mode, optimization, registry_witness=registry_witness))
        composition = qualify_composition(sdk, output)
    except Exception as error:
        packages.write_json(receipt, {'schema': 'objc3c.binary-package-qualification.v1', 'status': 'FAIL', 'cases': cases, 'error': str(error)})
        raise
    report = {'schema': 'objc3c.binary-package-qualification.v1', 'status': 'PASS',
              'outside_checkout': True, 'paths_with_spaces_and_quotes': True, 'executions': len(cases),
              'rejections': sum(len(row['rejections']) for row in cases), 'cases': cases,
              'composition': composition}
    packages.write_json(receipt, report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk-root', type=Path)
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    sdk = args.sdk_root or Path(__file__).resolve().parents[3]
    report = qualify(sdk, args.output_dir)
    print(json.dumps({'status': report['status'], 'binary_package_executions': report['executions'], 'binary_package_rejections': report['rejections']}))


if __name__ == '__main__':
    main()
