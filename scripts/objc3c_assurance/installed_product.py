"""Verify the C17, C ABI and independent Swift owners on one installed archive."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

from scripts.objc3c_toolchain.binary_packages import write_json
from scripts.objc3c_toolchain.linux_host import native_linux_host, native_target
from scripts.objc3c_toolchain.package import verify_sdk
from scripts.objc3c_toolchain.sdk_example import environment
from .evidence import aggregate, artifact, native_files, validate_evidence_sizes
from .execution import checked_command
from .plan import from_checkout
from .release_matrix import GROUPS, _partial


SCHEMA = 'objc3c.linux-installed-product.v1'
OWNERS = {
    'native-c17-frames': ('qualify_native_async_packages.py', '--c17-only'),
    'closed-c-abi': ('qualify_ownership_projections.py', '--cxx-abi-only'),
}
SHA256 = re.compile(r'[0-9a-f]{64}')


def _read(root: Path, name: str) -> dict:
    path = root / name
    artifact(root, path)
    return json.loads(path.read_bytes())


def _product(release: dict) -> dict:
    if (release.get('status') != 'PASS' or release.get('host') != native_linux_host() or
            release.get('target') != native_target() or not release.get('source_build_id') or
            not all(isinstance(release.get(name), str) and SHA256.fullmatch(release[name])
                    for name in ('seal_sha256', 'archive_sha256'))):
        raise ValueError('installed owners require the exact successful native SDK release')
    return {'source_build_id': release['source_build_id'], 'seal_sha256': release['seal_sha256'],
            'archive_sha256': release['archive_sha256'], 'host_environment': {'target_triple': release['target']}}


def valid_c17_replay(phase, target, ownership, optimization):
    if not isinstance(phase, dict) or phase.get('status') != 'PASS':
        return False
    for field in ('pch_sha256', 'provider_object_sha256', 'consumer_object_sha256', 'executable_sha256'):
        if not isinstance(phase.get(field), str) or not SHA256.fullmatch(phase[field]):
            return False
    commands = phase.get('commands', [])
    if (phase.get('provider_inputs_removed') is not True or not isinstance(commands, list)
            or len(commands) != 5 or not all(isinstance(cmd, list) and cmd
            and all(isinstance(arg, str) for arg in cmd) for cmd in commands)):
        return False
    provider, header, client, link, execute = commands
    arc = '-fobjc-arc' if ownership == 'arc' else '-fno-objc-arc'
    required = {arc, '-std=c17', '-' + optimization, '--target=' + target,
                '-fobjc-version=3', '-fobjc-runtime=gnustep-2.2'}
    for command in (provider, header, client):
        flags = [arg for arg in command if arg.startswith(('-std=', '--target=', '-O', '-fobjc-version=',
                                                           '-fobjc-runtime=', '-fobjc-arc', '-fno-objc-arc'))]
        if sorted(flags) != sorted(required) or command[-2] != '-o':
            return False
    if client.count('-include-pch') != 1:
        return False
    pch_index = client.index('-include-pch') + 1
    return ('-fmodules-embed-all-files' in header and 'objective-c-header' in header
            and '-DC_FRAME_HEADER_REPLAY' in client and pch_index < len(client) and client[pch_index] == header[-1]
            and len(link) >= 3 and link[-2] == '-o' and execute == [link[-1]]
            and provider[-1] in link and client[-1] in link and provider[-1] != client[-1])


def _c17_lifetimes(row, seal):
    routes = ['DISPOSE_UNSTARTED', 'CANCEL_BEFORE_ENTRY', 'CANCEL_WHILE_SUSPENDED',
              'DESTROY_WHILE_SUSPENDED', 'RETURN_OWNED', 'THROW_OWNED', 'DROP_RESULT',
              'DROP_ERROR', 'COPY_RESULT_TWICE', 'RETAIN_ERROR_TWICE']
    if row.get('owned_traces') != {stage: routes for stage in ('cold', 'warm', 'pch', 'package')}:
        return False
    for key, reused in [('source_graph', False), ('reused_graph', True)]:
        graph = row.get(key, {})
        nodes = graph.get('nodes', {})
        mode = {key: row[key] for key in ('language', 'standard', 'ownership')}
        if (graph.get('status') != 'PASS' or graph.get('sdk_seal') != seal
                or graph.get('tests', {}).get('count') != 1
                or graph.get('installation', {}).get('optimization') != row['optimization']
                or graph['installation'].get('application_mode') != mode
                or graph.get('applications', {}).get('@application', {}).get('executed') is not True
                or set(nodes) != {'fixture.CFrame', '@application'}
                or any(node.get('reused') is not reused for node in nodes.values())):
            return False
    return (row['source_graph'].get('executable_sha256') == row['reused_graph'].get('executable_sha256')
            and bool(SHA256.fullmatch(row['source_graph'].get('executable_sha256') or '')))


def _c17(root: Path, product: dict) -> dict:
    report = _read(root, 'native-c17-frames/qualification.json')
    seal = product['seal_sha256']
    cases = report.get('cases', [])
    expected = {(ownership, optimization) for ownership in ('arc', 'mrc') for optimization in ('O0', 'O2')}
    if (report.get('schema') != 'objc3c.native-async-packages.v1' or report.get('status') != 'PASS' or
            report.get('scope') != 'owned-c17' or
            report.get('sdk_seal') != seal or report.get('target') != product['host_environment']['target_triple'] or
            report.get('owned_c17_pch_executions') != len(expected) or len(cases) != len(expected) or
            {(row.get('ownership'), row.get('optimization')) for row in cases} != expected):
        raise ValueError('installed C17 frame modes or SDK identity are incomplete')
    for row in cases:
        phase = row.get('owned_pch', {})
        consumer = row.get('consumer', {})
        if (row.get('language') != 'objective-c' or row.get('standard') != 'c17' or
                row.get('provider_source_removed') is not True or
                row.get('provider_compilations') != 0 or
                not valid_c17_replay(phase, report['target'], row['ownership'], row['optimization']) or
                not _c17_lifetimes(row, seal) or consumer.get('executed') is not True or
                consumer.get('status') != 'PASS' or consumer.get('sdk_seal') != seal or
                consumer.get('provider_compilations') != 0 or consumer.get('modules') != ['fixture.CFrame'] or
                consumer.get('package_content_sha256') != row.get('package_sha256')):
            raise ValueError('installed C17 frame evidence omitted lifecycle checks, PCH execution or source-free replay')
    return {'modes': [list(mode) for mode in sorted(expected)],
            'receipt': artifact(root, root / 'native-c17-frames/qualification.json')}


def _cxx(root: Path, product: dict) -> dict:
    report = _read(root, 'closed-c-abi/qualification.json')
    cases = report.get('cxx_projections', [])
    expected = {(standard, ownership) for standard in ('c++20', 'c++23') for ownership in ('arc', 'mrc')}
    if (report.get('schema') != 'objc3c.ownership-projection-qualification.v1' or report.get('status') != 'PASS' or
            report.get('scope') != 'closed-c-abi' or
            report.get('outside_checkout') is not True or len(cases) != len(expected) or
            {(row.get('standard'), row.get('ownership')) for row in cases} != expected):
        raise ValueError('installed closed C ABI projection omitted required modes')
    for row in cases:
        consumer = _read(root, f"closed-c-abi/cxx-abi-{row['standard']}-{row['ownership']}-consumer.json")
        if (row.get('status') != 'PASS' or row.get('language') != 'objective-c++' or
                row.get('native_provider') != 'c++' or row.get('provider_compilations') != 0 or
                any(row.get(key) is not True for key in ('reference_rejected', 'inline_rejected', 'different_abi_rejected')) or
                consumer.get('status') != 'PASS' or consumer.get('sdk_seal') != product['seal_sha256'] or
                consumer.get('provider_compilations') != 0 or
                consumer.get('package_content_sha256') != row.get('package_content_sha256')):
            raise ValueError('installed closed C ABI projection did not preserve the exact native provider')
    return {'modes': [list(mode) for mode in sorted(expected)],
            'receipt': artifact(root, root / 'closed-c-abi/qualification.json')}


def _owner_artifacts(output: Path) -> list[dict]:
    files = [artifact(output, path) for path in native_files(output) if path != output / 'installed-owners.json']
    validate_evidence_sizes([{'id': 'installed-owners', 'artifacts': files}])
    return files


def execute(repo: Path, output: Path, *, revision: str, sdk: Path, release: Path) -> dict:
    plan = from_checkout(repo, head=revision, base=revision, tested=revision, periodic=True)
    output.mkdir(parents=True)
    report = {'schema': SCHEMA, 'status': 'running', 'revision': plan['revision'],
              'plan_sha256': plan['sha256'], 'commands': []}
    try:
        product = _product(json.loads(release.read_bytes()))
        sdk = sdk.resolve(strict=True)
        admitted = verify_sdk(sdk, product['seal_sha256'])
        if (admitted['source_build_id'] != product['source_build_id'] or
                admitted['target'] != product['host_environment']['target_triple']):
            raise ValueError('installed SDK inventory differs from its producer')
        report['product'] = product
        failures = []
        for owner, (script, selection) in OWNERS.items():
            try:
                checked_command(owner, [sys.executable, '-B', sdk / 'share/objc3c/source-build' / script,
                    '--sdk-root', sdk, '--output-dir', output / owner, selection], repo=repo,
                    environment=environment(sdk), directory=output, records=report['commands'])
            except Exception as error:
                failures.append(f'{owner}: {error}')
        if failures:
            raise ValueError('installed owners failed: ' + ', '.join(failures))
        verify_sdk(sdk, product['seal_sha256'])
        report.update(status='PASS', c17=_c17(output, product), cxx=_cxx(output, product),
                      artifacts=_owner_artifacts(output))
        return report
    except BaseException as error:
        report.update(status='FAIL', error=f'{type(error).__name__}: {error}')
        raise
    finally:
        write_json(output / 'installed-owners.json', report)


def verify(repo: Path, plan: dict, partials: Path, owners: Path, *, revision: str) -> dict:
    if from_checkout(repo, head=revision, base=revision, tested=revision, periodic=True) != plan:
        raise ValueError('installed product qualification plan differs from the exact revision')
    if not owners.is_dir() or owners.is_symlink():
        raise ValueError('installed owner evidence directory is missing or linked')
    producer = _partial(partials, 'product-producer')
    product = _product(_read(producer, 'package/release.json'))
    groups = {}
    for name in ('product-producer', 'swift'):
        directory = _partial(partials, name)
        report = _read(directory, 'result.json')
        if report.get('release_matrix_group') != name or report.get('product') != product:
            raise ValueError('installed product owner used a different SDK: ' + name)
        groups[name] = aggregate(plan, directory, outcomes={'plan': 'success', 'native': 'success'},
                                 tested=revision, suite_ids=GROUPS[name])
    swift = _read(_partial(partials, 'swift'), 'swift-consumer/consumer/qualification.json')
    if (swift.get('sdk_seal') != product['seal_sha256'] or
            swift.get('source_build_id') != product['source_build_id']):
        raise ValueError('independent Swift qualification used a different installed SDK')
    report = _read(owners, 'installed-owners.json')
    expected = {'schema': SCHEMA, 'status': 'PASS', 'revision': plan['revision'],
        'plan_sha256': plan['sha256'], 'product': product, 'c17': _c17(owners, product),
        'cxx': _cxx(owners, product), 'artifacts': _owner_artifacts(owners)}
    commands = report.get('commands', [])
    if (any(report.get(name) != value for name, value in expected.items()) or
            [row.get('name') for row in commands] != list(OWNERS) or
            any(row.get('exit_code') != 0 or row.get('timed_out') is not False for row in commands)):
        raise ValueError('installed product owners omitted successful exact-archive execution')
    return {**expected, 'groups': groups, 'host': native_linux_host()}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--output', type=Path, required=True)
    sub = parser.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run')
    run.add_argument('--sdk', type=Path, required=True)
    run.add_argument('--release', type=Path, required=True)
    check = sub.add_parser('verify')
    check.add_argument('--plan', type=Path, required=True)
    check.add_argument('--partials', type=Path, required=True)
    check.add_argument('--owners', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'run':
        result = execute(Path.cwd(), args.output.resolve(), revision=args.revision, sdk=args.sdk, release=args.release)
    else:
        result = verify(Path.cwd(), json.loads(args.plan.read_bytes()), args.partials, args.owners,
                        revision=args.revision)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        write_json(args.output, result)
    print(json.dumps({'status': result['status'], 'revision': result['revision'], 'product': result['product']}, indent=2))


if __name__ == '__main__':
    main()
