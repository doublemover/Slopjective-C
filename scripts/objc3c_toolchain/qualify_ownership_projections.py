"""Execute closed C ABI ownership projections through source and binary graphs."""
from __future__ import annotations

import argparse
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

if __package__:
    from . import binary_packages as packages
    from .diagnostic_termination import require_diagnostic_exit
    from .sdk_example import environment
    from .source_graph import build_graph
else:
    sys.dont_write_bytecode = True
    import binary_packages as packages
    from diagnostic_termination import require_diagnostic_exit
    from sdk_example import environment
    from build import build_graph


def prepare(sdk: Path, root: Path, language: str, standard: str, ownership: str) -> Path:
    shutil.copytree(sdk / 'share/objc3c/examples/ownership-projection', root)
    suffix = '.mm' if language == 'objective-c++' else '.m'
    for path in root.glob('*/package.json'):
        config = json.loads(path.read_text())
        old = path.parent / config['source']
        source = old.with_suffix(suffix)
        if old != source:
            old.rename(source)
        provider = ('mrc' if ownership == 'arc' else 'arc') if config['name'] == 'fixture.Ownership' else ownership
        config.update(language=language, standard=standard, ownership=ownership,
                      provider_ownership=provider, source=source.name)
        path.write_text(json.dumps(config))
    workspace = root / 'workspace.json'
    config = json.loads(workspace.read_text())
    app = config['application']
    old = root / app['root'] / app['source']
    source = old.with_suffix(suffix)
    if old != source:
        old.rename(source)
    app.update(language=language, standard=standard, ownership=ownership, source=source.name)
    workspace.write_text(json.dumps(config))
    return workspace


def qualify_case(sdk: Path, output: Path, language: str, standard: str,
                 ownership: str, optimization: str) -> dict:
    label = '-'.join((language, standard, ownership, optimization))
    with tempfile.TemporaryDirectory(prefix="objc3 ownership 'outside checkout ") as temporary:
        root = Path(temporary)
        workspace = prepare(sdk, root / 'sources', language, standard, ownership)
        built = root / 'built'
        first = build_graph(sdk, workspace, built, optimization)
        repeat = build_graph(sdk, workspace, built, optimization)
        if not all(row['reused'] for row in repeat['nodes'].values()) or len(repeat['nodes']) != 3:
            raise ValueError('unchanged ownership projection did not reuse its exact three-node graph')
        module = first['modules']['fixture.Ownership']
        sidecar_path = built / 'modules/fixture.Ownership/fixture.Ownership.objc3i.json'
        sidecar = json.loads(sidecar_path.read_text())
        producer = json.loads(sidecar['ownership_projection'])
        if producer['module']['runtime_abi'] == module['runtime_abi'] or producer['ownership_projection']:
            raise ValueError('projection did not bind its original opposite-mode producer')
        publication = packages.publish(sdk, built, root / 'publication')
        installed = packages.install(Path(publication['package']), publication['content_sha256'], root / 'installed')
        relocated = root / 'relocated packages'
        (root / 'installed').rename(relocated)
        package = relocated / publication['content_sha256']
        client = root / 'client'
        shutil.copytree(workspace.parent / 'app', client)
        config = json.loads(workspace.read_text())['application']
        application = client / 'application.json'
        application.write_text(json.dumps({'schema': packages.CONSUMER,
            **{key: config[key] for key in ('source', *packages.MODE, 'dependencies')}}))
        shutil.rmtree(workspace.parent)
        shutil.rmtree(built)
        shutil.rmtree(root / 'publication')
        consumed = packages.consume(sdk, package, publication['content_sha256'], application, root / 'consumer')
        if consumed['provider_compilations'] or len(consumed['modules']) != 2:
            raise ValueError('source-free projected consumer rebuilt a provider or lost a re-export')
        packages.write_json(output / (label + '-consumer.json'), consumed)
        manifest_path = package / 'package.json'
        proof_path = package / 'modules/fixture.Ownership/fixture.Ownership.objc3i.json'
        original_manifest, original_sidecar = manifest_path.read_bytes(), proof_path.read_bytes()
        rejected = []
        for damage in ('unmarked-provider', 'wrong-producer-mode', 'wrong-producer-package',
                       'nested-proof', 'missing-proof', 'erased-capability', 'changed-contract', 'foreign-standard'):
            manifest, altered = json.loads(original_manifest), json.loads(original_sidecar)
            provider = json.loads(altered['ownership_projection'])
            row = next(row for row in manifest['packages'] if row['module']['canonical_name'] == 'fixture.Ownership')
            if damage == 'unmarked-provider':
                row['provider_ownership'] = ownership
            elif damage == 'wrong-producer-mode':
                provider['module']['runtime_abi'] = module['runtime_abi']
            elif damage == 'wrong-producer-package':
                provider['module']['package_identity'] = 'wrong-package'
            elif damage == 'nested-proof':
                provider['ownership_projection'] = 'nested'
            elif damage == 'erased-capability':
                altered['required_semantics'].remove('objc3.ownership-projection.v1')
            elif damage == 'changed-contract':
                provider['source_binding_sha256'] = '0' * 64
            elif damage == 'foreign-standard':
                provider['module']['language_profile'] = provider['module']['language_profile'].replace(
                    ';standard=' + standard + ';', ';standard=foreign;')
            altered['ownership_projection'] = '' if damage == 'missing-proof' else json.dumps(provider)
            proof_path.chmod(0o644)
            proof_path.write_text(json.dumps(altered))
            row['artifacts'][proof_path.relative_to(package).as_posix()] = packages.digest(proof_path)
            manifest_path.chmod(0o644)
            manifest_path.write_text(json.dumps(manifest))
            invalid = root / ('rejected-' + damage)
            try:
                packages.consume(sdk, package, packages.content_hash(manifest), application, invalid)
            except ValueError as error:
                if 'projection' not in str(error) and 'ownership' not in str(error):
                    raise ValueError('projection rejected for an unexpected reason: ' + damage) from error
                if invalid.exists():
                    raise ValueError('invalid ownership provenance reached compilation') from error
                rejected.append(damage)
            else:
                raise ValueError('invalid ownership provenance was accepted: ' + damage)
            finally:
                proof_path.write_bytes(original_sidecar)
                proof_path.chmod(0o444)
                manifest_path.write_bytes(original_manifest)
                manifest_path.chmod(0o444)
        return {'language': language, 'standard': standard, 'ownership': ownership,
                'provider_ownership': 'mrc' if ownership == 'arc' else 'arc',
                'optimization': optimization, 'sdk_seal': consumed['sdk_seal'],
                'projected_module': module, 'producer_module': producer['module'],
                'source_executions': 2, 'binary_executions': 1, 'reused_nodes': 3,
                'provider_compilations': 0, 'producer_sources_removed': True,
                'relocated': True, 'reexported': True, 'rejections': rejected}


def check_consumer_abi(sdk: Path, build: Path, app_node: dict, module: dict, log: Path) -> None:
    # The CLI lock supplies name, fingerprint and package. The compiler fills
    # its profile from the invocation, so changing wchar_t fails exact lookup
    # (O3IFC134) before the separate full-identity compatibility check (O3IFC135).
    argv = list(app_node['argv'])
    lock = argv.index('--import-module') + 1
    if argv[lock:lock + 3] != [module['canonical_name'], module['semantic_fingerprint'], module['package_identity']]:
        raise ValueError('consumer ABI probe requires the verified provider lock')
    if '--diagnostics-json' not in argv[:argv.index('--')]:
        argv.insert(argv.index('--'), '--diagnostics-json')
    rejected = subprocess.run([*argv, '-fshort-wchar'], cwd=build, env=environment(sdk),
                              capture_output=True, text=True, errors='replace')
    transcript = rejected.stdout + rejected.stderr
    log.write_text(transcript)
    require_diagnostic_exit(rejected.returncode, transcript, 'O3IFC134')
    report = json.loads(rejected.stdout)
    if (report.get('contract_id') != 'objc3c.native-diagnostics.v1' or report.get('success') is not False or
            not any(row.get('stage') == 'import' and row.get('code') == 'O3IFC134' and
                    row.get('subject') == module['canonical_name'] for row in report.get('interface_diagnostics', []))):
        raise ValueError('consumer ABI rejection did not diagnose the selected module lock')
    app_object = build / 'application/module.o'
    if packages.digest(app_object) != app_node['outputs'][str(app_object)]:
        raise ValueError('consumer ABI rejection replaced a previously verified object')


def qualify_cxx_projection(sdk: Path, output: Path, standard: str, ownership: str) -> dict:
    label = f'cxx-abi-{standard}-{ownership}'
    with tempfile.TemporaryDirectory(prefix="objc3 C ABI 'projection ") as temporary:
        root = Path(temporary)
        workspace = root / 'workspace/workspace.json'
        provider = workspace.parent / 'provider'
        app = workspace.parent / 'app'
        provider.mkdir(parents=True)
        app.mkdir()
        mode = {'language': 'objective-c++', 'standard': standard, 'ownership': ownership}
        dependencies = [{'name': 'fixture.CxxABI', 'package': 'cxx-abi-v1', 'visibility': 'private'}]
        application = {'root': 'app', 'source': 'main.mm', **mode, 'dependencies': dependencies}
        packages.write_json(workspace, {'schema': 'objc3c.source-workspace.v4',
                            'packages': ['provider/package.json'], 'application': application})
        packages.write_json(provider / 'package.json', {'schema': 'objc3c.source-package.v4',
                            'name': 'fixture.CxxABI', 'package': 'cxx-abi-v1', 'source': 'provider.cpp',
                            **mode, 'provider_language': 'c++', 'provider_ownership': 'none',
                            'exports': ['next'], 'dependencies': []})
        source = provider / 'provider.cpp'
        source.write_text('extern "C" int next(const int *value) { return *value + 1; }\n')
        (app / 'main.mm').write_text('@import fixture.CxxABI;\nint main() {\n'
                                     '  int value = 41; return @fixture.CxxABI.next(&value) != 42;\n}\n')
        build = root / 'build'
        initial = build_graph(sdk, workspace, build, 'O2')
        provider_node = initial['nodes']['fixture.CxxABI']
        if '--project-objcxx' not in provider_node['argv']:
            raise ValueError('the C++ provider was not compiled in its explicit physical mode')
        sidecar_path = build / 'modules/fixture.CxxABI/fixture.CxxABI.objc3i.json'
        sidecar = json.loads(sidecar_path.read_text())
        producer = json.loads(sidecar['ownership_projection'])
        if producer['declarations'] != sidecar['declarations']:
            raise ValueError('the projected C functions differ from their native producer declarations')
        published = packages.publish(sdk, build, root / 'publication')
        identity = published['content_sha256']
        installed = packages.install(Path(published['package']), identity, root / 'installed')
        inventory = packages.verify_package(Path(installed['package']), identity)
        if inventory['packages'][0]['provider_language'] != 'c++':
            raise ValueError('the C++ producer mode did not survive immutable publication')
        check_consumer_abi(sdk, build, initial['nodes']['@application'], sidecar['module'],
                           output / (label + '-different-abi.log'))

        rejection_cases = (
            ('reference', 'extern "C" int next(const int &value) { return value + 1; }',
             'only prototyped C ABI functions'),
            ('inline', 'extern "C" inline int next(const int *value) { return *value + 1; }',
             'requires out-of-line C function exports'),
        )
        for case, declaration, diagnostic in rejection_cases:
            source.write_text(declaration + '\n')
            try:
                build_graph(sdk, workspace, build, 'O2')
            except subprocess.CalledProcessError as error:
                log = (sidecar_path.parent / 'compile.log').read_text(errors='replace')
                (output / f'{label}-{case}.log').write_text(log)
                require_diagnostic_exit(error.returncode, log, diagnostic)
            else:
                raise ValueError(f'a C++ {case} escaped closed C ABI projection')
            for name, expected in initial['installation']['packages'][0]['artifacts'].items():
                if packages.digest(build / name) != expected:
                    raise ValueError(f'provider {case} rejection replaced a previously verified product')
        client = root / 'client'
        shutil.copytree(app, client)
        manifest = client / 'application.json'
        packages.write_json(manifest, {'schema': packages.CONSUMER, 'source': 'main.mm',
                                       **mode, 'dependencies': dependencies})
        shutil.rmtree(workspace.parent)
        shutil.rmtree(build)
        shutil.rmtree(root / 'publication')
        consumption = packages.consume(sdk, Path(installed['package']), identity, manifest, root / 'consumer')
        packages.write_json(output / (label + '-consumer.json'), consumption)
        return {**mode, 'status': 'PASS', 'native_provider': 'c++', 'package_content_sha256': identity,
                'provider_compilations': consumption['provider_compilations'], 'reference_rejected': True,
                'inline_rejected': True, 'different_abi_rejected': True}


def qualify(sdk: Path, output: Path, jobs: int = 1, *, cxx_abi_only: bool = False) -> dict:
    sdk, output = sdk.resolve(strict=True), output.resolve()
    packages.disjoint(output, sdk)
    if jobs not in range(1, 5):
        raise ValueError('projection qualification jobs must be between 1 and 4')
    output.mkdir(parents=True, exist_ok=True)
    receipt = output / 'qualification.json'
    receipt.unlink(missing_ok=True)
    modes = [] if cxx_abi_only else [('objective-c', 'c17'), ('objective-c++', 'c++20'), ('objective-c++', 'c++23')]
    configurations = [(language, standard, ownership, opt) for language, standard in modes
                      for ownership in ('arc', 'mrc') for opt in ('O0', 'O2')]
    cross_modes = [(standard, ownership) for standard in ('c++20', 'c++23') for ownership in ('arc', 'mrc')]
    cases, cxx_projections, failures = [], [], []
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        futures = [executor.submit(copy_context().run, qualify_case, sdk, output, *mode) for mode in configurations]
        cross_futures = [executor.submit(copy_context().run, qualify_cxx_projection, sdk, output, *mode)
                         for mode in cross_modes]
        for mode, future in zip(configurations, futures):
            try:
                cases.append(future.result())
            except Exception as error:
                failures.append({'configuration': mode, 'error': str(error)})
        for mode, future in zip(cross_modes, cross_futures):
            try:
                cxx_projections.append(future.result())
            except Exception as error:
                failures.append({'configuration': ('c++ to objective-c++', *mode), 'error': str(error)})
    fingerprints = {}
    for row in cases:
        mode = (row['language'], row['standard'], row['ownership'])
        current = row['projected_module']['semantic_fingerprint']
        if fingerprints.setdefault(mode, current) != current:
            failures.append({'configuration': mode, 'error': 'projection identity changed with optimization'})
    report = {'schema': 'objc3c.ownership-projection-qualification.v1',
              'scope': 'closed-c-abi' if cxx_abi_only else 'full',
              'status': 'FAIL' if failures else 'PASS', 'outside_checkout': True,
              'executions': sum(row['source_executions'] + row['binary_executions'] for row in cases),
              'source_executions': sum(row['source_executions'] for row in cases),
              'binary_executions': sum(row['binary_executions'] for row in cases),
              'rejections': sum(len(row['rejections']) for row in cases), 'cases': cases,
              'cxx_projections': cxx_projections}
    if failures:
        report['failures'] = failures
    packages.write_json(receipt, report)
    if failures:
        raise ValueError('ownership projection qualification failed; see ' + str(receipt))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk-root', type=Path)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--jobs', type=int, choices=range(1, 5), default=2)
    parser.add_argument('--cxx-abi-only', action='store_true', help='Replay the complete closed C ABI matrix')
    args = parser.parse_args()
    sdk = args.sdk_root or Path(__file__).resolve().parents[3]
    report = qualify(sdk, args.output_dir, args.jobs, cxx_abi_only=args.cxx_abi_only)
    print(json.dumps({'status': report['status'], 'ownership_projection_executions': report['executions'],
                      'ownership_projection_rejections': report['rejections']}))


if __name__ == '__main__':
    main()
