"""Qualify typed key paths through relocated source-free native packages."""
from __future__ import annotations

import argparse
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
import sys

if __package__:
    from . import binary_packages as packages
    from .source_graph import build_graph
    from .sdk_example import sdk_verification
    from .qualify_public_surfaces import prepare, case_workspace
else:
    sys.dont_write_bytecode = True
    import binary_packages as packages
    from build import build_graph
    from sdk_example import sdk_verification
    from qualify_public_surfaces import prepare, case_workspace

MODULE = 'fixture.TypedKeyPaths'
SEMANTIC = 'objc3.typed-keypaths.v2'
CHECKED_RESOURCE_SEMANTICS = {'objc3.keypath-checked-access.v1',
    'objc3.keypath-checked-subscripts.v1', 'objc3.keypath-checked-updates.v1',
    'objc3.keypath-resource-values.v2'}
CXX_OPERATIONS = ('read', 'write', 'readonly', 'metadata', 'packed_read', 'all_read', 'all_write',
    'braced_write', 'literal_count_path', 'literal_read_count', 'literal_checked_path',
    'typed_read', 'typed_write', 'typed_narrow', 'typed_make')
CHECKED_RESOURCE_EXPORTS = ('PackagePathHandle', 'PackagePathOwner', 'PackagePathOwners',
    'Error', 'PackageCheckedPathError', 'PackageCheckedPathRoot', 'PackageCheckedPathState',
    'package_path_close', 'package_checked_path_fault', 'package_checked_path_state',
    'package_write_checked_resource', 'package_read_checked_resource',
    'package_update_checked_resource')


def prepare_workspace(sdk, root, language, standard, ownership, fixtures=None):
    workspace = prepare(sdk, root, language, standard, ownership,
                        fixture='typed-keypath-packages', fixture_root=fixtures)
    if '++' in language:
        package = root / 'provider/package.json'
        document = json.loads(package.read_text())
        document['exports'] += ['PackageDependentPaths::' + name
            for name in (*CXX_OPERATIONS, 'TypedHolder')]
        document['exports'] += CHECKED_RESOURCE_EXPORTS
        packages.write_json(package, document)
    return workspace


def check_metadata(metadata: dict, *, dependent_applications=False) -> None:
    if SEMANTIC not in metadata['required_semantics']:
        raise ValueError('typed key-path interface lost its required semantic')
    declarations = {row['qualified_name']: row for row in metadata['declarations']}
    checked_resources = CHECKED_RESOURCE_SEMANTICS & set(metadata['required_semantics'])
    if checked_resources != (CHECKED_RESOURCE_SEMANTICS if dependent_applications else set()):
        raise ValueError('typed key-path interface changed its checked resource capabilities')
    for name in ('PackagePathRoot', 'PackagePathPair', 'PackagePathBits'):
        if name not in declarations:
            raise ValueError('typed key-path interface lost public type: ' + name)
    for name, writable in (('package_count_path', True),
                           ('package_nullable_path', True),
                           ('package_checked_scalar_path', True),
                           ('package_checked_record_path', True),
                           ('package_field_path', True),
                           ('package_bits_path', True),
                           ('package_identity_path', False),
                           ('package_narrowed_path', False)):
        identity = declarations.get(name, {}).get('canonical_type_identity', '')
        if ('KeyPath<' not in identity or
                ('WritableKeyPath<' in identity) != writable):
            raise ValueError('typed key-path interface lost root/value/writability: ' + name)
    if dependent_applications:
        if 'objc3.keypath-dependent-types.v1' not in metadata['required_semantics']:
            raise ValueError('typed key-path interface lost dependent type semantics')
        if declarations.get('PackageDependentPaths::TypedHolder', {}).get('kind') != 'ClassTemplate':
            raise ValueError('typed key-path interface lost generic field contracts')
        if 'objc3.keypath-dependent-literals.v1' not in metadata['required_semantics']:
            raise ValueError('typed key-path interface lost dependent literal semantics')
        for operation in CXX_OPERATIONS:
            name = 'PackageDependentPaths::'+operation
            if declarations.get(name, {}).get('kind') != 'FunctionTemplate':
                raise ValueError('typed key-path interface lost dependent application: '+name)
        for name in ('package_write_checked_resource', 'package_read_checked_resource',
                     'package_update_checked_resource'):
            identity = declarations.get(name, {}).get('canonical_type_identity', '')
            if ';keypath-checked-subscripts:v1;' not in identity:
                raise ValueError('typed key-path interface lost checked subscript body: ' + name)
            if (';keypath-checked-updates:v1;' in identity) != (name == 'package_update_checked_resource'):
                raise ValueError('typed key-path interface changed checked update body: ' + name)


def configurations():
    for language, standard in (('objective-c', 'c17'),
                               ('objective-c++', 'c++20'),
                               ('objective-c++', 'c++23')):
        for ownership in ('arc', 'mrc'):
            for optimization in ('O0', 'O2'):
                yield language, standard, ownership, optimization


def require_consumer_rejection(sdk, package, signature, application, consumer,
                               original_object, diagnostic, destination):
    try:
        packages.consume(sdk, package, signature, application, consumer)
    except subprocess.CalledProcessError:
        log = consumer / 'command-0.log'
        if diagnostic not in log.read_text():
            raise ValueError('typed key-path package rejection changed its native diagnostic')
        if ((consumer / 'consumer-report.json').exists() or
                packages.digest(consumer / 'application.o') != original_object):
            raise ValueError('failed typed key-path consumer retained success or replaced its object')
        shutil.copyfile(log, destination)
        return packages.digest(destination)
    raise ValueError('source-free key-path import erased its static contract')


def qualify_case(sdk: Path, output: Path, language: str, standard: str,
                 ownership: str, optimization: str, fixtures: Path | None) -> dict:
    label = '-'.join((language, standard, ownership, optimization))
    with case_workspace(output, label) as root:
        workspace = prepare_workspace(sdk, root / 'sources', language, standard, ownership, fixtures)
        built = root / 'built'
        first = build_graph(sdk, workspace, built, optimization)
        repeated = build_graph(sdk, workspace, built, optimization)
        if (len(repeated['nodes']) != 2 or
                not all(row['reused'] for row in repeated['nodes'].values())):
            raise ValueError('typed key-path package failed complete compile reuse')
        metadata_path = built / 'modules' / MODULE / (MODULE + '.objc3i.json')
        metadata = json.loads(metadata_path.read_text())
        check_metadata(metadata, dependent_applications='++' in language)
        interface_sha = packages.digest(metadata_path)
        publication = packages.publish(sdk, built, root / 'publication')
        packages.install(Path(publication['package']), publication['content_sha256'],
                         root / 'installed')
        relocated = root / 'relocated packages'
        (root / 'installed').rename(relocated)
        package = relocated / publication['content_sha256']
        client = root / 'client'
        shutil.copytree(workspace.parent / 'app', client)
        config = json.loads(workspace.read_text())['application']
        application = client / 'application.json'
        packages.write_json(application, {'schema': packages.CONSUMER,
            **{key: config[key] for key in ('source', *packages.MODE, 'dependencies')}})
        shutil.rmtree(workspace.parent)
        shutil.rmtree(built)
        shutil.rmtree(root / 'publication')
        consumed = packages.consume(sdk, package, publication['content_sha256'],
                                     application, root / 'consumer')
        if consumed['provider_compilations'] or len(consumed['modules']) != 1:
            raise ValueError('source-free typed key-path consumer rebuilt or lost its provider')
        # Importing a published readonly path must retain its native static
        # contract after the provider and original build tree are gone.
        consumer = root / 'consumer'
        original_object = packages.digest(consumer / 'application.o')
        client_source = client / config['source']
        client_source.write_text('@import objc3.keypath;\n@import fixture.TypedKeyPaths;\n'
            'void rejected_set(PackagePathRoot *root) {\n'
            '  KeyPathSet(package_identity_path(), root, 1);\n}\n')
        rejection_sha = require_consumer_rejection(
            sdk, package, publication['content_sha256'], application, consumer,
            original_object, 'KeyPathSet requires a WritableKeyPath value',
            output / (label + '-readonly-rejected.log'))
        result = {'language': language, 'standard': standard, 'ownership': ownership,
                'optimization': optimization, 'provider_source_removed': True,
                'provider_compilations': 0, 'interface_sha256': interface_sha,
                'package_sha256': publication['content_sha256'],
                'readonly_rejection_log_sha256': rejection_sha,
                'source_graph': first, 'reused_graph': repeated, 'consumer': consumed}
        if '++' in language:
            client_source.write_text('@import objc3.keypath;\n'
                '@import fixture.TypedKeyPaths;\n'
                'void rejected_write(PackageCheckedPathRoot *_Nonnull root) {\n'
                '  root[@keypath(PackageCheckedPathRoot, owners.first.value)] = 1;\n}\n')
            result['unchecked_rejection_log_sha256'] = require_consumer_rejection(
                sdk, package, publication['content_sha256'], application, consumer,
                original_object, 'throwing call requires an explicit tryValue',
                output / (label + '-unchecked-rejected.log'))
        return result


def qualify(sdk: Path, output: Path, *, jobs: int = 1,
            fixtures: Path | None = None) -> dict:
    sdk, output = sdk.resolve(strict=True), output.resolve()
    packages.disjoint(output, sdk)
    if fixtures is not None:
        fixtures = fixtures.resolve(strict=True)
    output.mkdir(parents=True, exist_ok=True)
    receipt = output / 'qualification.json'
    receipt.unlink(missing_ok=True)
    source = fixtures or sdk / 'share/objc3c/examples/typed-keypath-packages'
    before = {str(p.relative_to(source)): packages.digest(p)
              for p in sorted(source.rglob('*')) if p.is_file()}
    if not before:
        raise ValueError('typed key-path package fixture is empty')
    cases = []
    try:
        # A gate audits its frozen SDK at both boundaries. Independent user
        # build/publish/consume commands retain their ordinary full audits.
        with sdk_verification(sdk):
            with ThreadPoolExecutor(max_workers=max(1, min(jobs, 4))) as executor:
                futures = [executor.submit(copy_context().run, qualify_case, sdk,
                    output, *mode, fixtures) for mode in configurations()]
                for future in futures:
                    cases.append(future.result())
        manifest = json.loads((sdk / 'objc3-sdk.json').read_text())
        after = {str(p.relative_to(source)): packages.digest(p)
                 for p in sorted(source.rglob('*')) if p.is_file()}
        if after != before:
            raise ValueError('typed key-path package fixtures changed during qualification')
        report = {'schema': 'objc3c.typed-keypath-packages.v1', 'status': 'PASS',
                  'sdk_seal': manifest['seal_sha256'], 'executions': 3 * len(cases),
                  'cases': cases,
                  'rejections': len(cases) + sum('unchecked_rejection_log_sha256' in row for row in cases),
                  'required_semantic': SEMANTIC,
                  'fixture_hashes': before}
    except Exception as error:
        packages.write_json(receipt, {'schema': 'objc3c.typed-keypath-packages.v1',
            'status': 'FAIL', 'cases': cases, 'error': str(error)})
        raise
    packages.write_json(receipt, report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk-root', type=Path)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--jobs', type=int, default=1)
    parser.add_argument('--fixtures', type=Path)
    args = parser.parse_args(argv)
    report = qualify(args.sdk_root or Path(__file__).resolve().parents[3],
                     args.output_dir, jobs=args.jobs, fixtures=args.fixtures)
    print(json.dumps({'status': report['status'], 'cases': len(report['cases']),
                      'executions': report['executions']}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
