"""Seal, verify and cache a qualified relocatable SDK using Python 3.15 zstd."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tarfile
import tempfile

MANIFEST = 'objc3-sdk.json'
SCHEMA = 'objc3.sdk.v2'


def distribution_license(repo: Path) -> Path | None:
    return next((repo / name for name in ('LICENSE', 'LICENSE.md', 'COPYING')
                 if (repo / name).is_file()), None)


SOURCE_BUILD_HELPERS = (
    ('source_graph.py', 'build.py'),
    ('workspace_diagnostics.py', 'workspace_diagnostics.py'),
    ('sdk_example.py', 'sdk_example.py'),
    ('generate_features.py', 'generate_features.py'),
    ('qualify_linux_capabilities.py', 'qualify_linux_capabilities.py'),
    ('diagnostic_termination.py', 'diagnostic_termination.py'),
    ('qualify_source_graph.py', 'qualify.py'),
    ('binary_packages.py', 'binary_packages.py'),
    ('package_registry.py', 'package_registry.py'),
    ('sanitizer_policy.py', 'sanitizer_policy.py'),
    ('linux_host.py', 'linux_host.py'),
    ('llvm_ir_execution.py', 'llvm_ir_execution.py'),
    ('product_evidence.py', 'product_evidence.py'),
    ('qualify_binary_packages.py', 'qualify_binary_packages.py'),
    ('qualify_ownership_projections.py', 'qualify_ownership_projections.py'),
    ('qualify_public_surfaces.py', 'qualify_public_surfaces.py'),
    ('qualify_api_availability.py', 'qualify_api_availability.py'),
    ('qualify_module_spi.py', 'qualify_module_spi.py'),
    ('qualify_module_names.py', 'qualify_module_names.py'),
    ('qualify_module_names_debugger.py', 'qualify_module_names_debugger.py'),
    ('qualify_module_names_collision_debugger.py', 'qualify_module_names_collision_debugger.py'),
    ('qualify_structured_runtime.py', 'qualify_structured_runtime.py'),
    ('qualify_task_coroutines.py', 'qualify_task_coroutines.py'),
    ('qualify_async_c_abi.py', 'qualify_async_c_abi.py'),
    ('qualify_stdlib.py', 'qualify_stdlib.py'),
    ('run_linux_feature_batch.py', 'run_linux_feature_batch.py'),
    ('run_linux_compiler_witnesses.py', 'run_linux_compiler_witnesses.py'),
    ('qualify_match_results.py', 'qualify_match_results.py'),
    ('qualify_defer_control_flow.py', 'qualify_defer_control_flow.py'),
    ('qualify_guard_bindings.py', 'qualify_guard_bindings.py'),
    ('qualify_optional_access.py', 'qualify_optional_access.py'),
    ('qualify_carrier_debugger.py', 'qualify_carrier_debugger.py'),
    ('qualify_recursive_carriers.py', 'qualify_recursive_carriers.py'),
    ('qualify_native_async.py', 'qualify_native_async.py'),
    ('qualify_native_async_packages.py', 'qualify_native_async_packages.py'),
    ('qualify_typed_keypath_packages.py', 'qualify_typed_keypath_packages.py'),
)


def install_source_build_helpers(destination: Path, *, repo: Path | None = None) -> None:
    """Install the same helper closure used by SDK assembly and relocation checks."""
    for original, installed in SOURCE_BUILD_HELPERS:
        shutil.copyfile(Path(__file__).with_name(original), destination / installed)
    repo = repo or Path(__file__).resolve().parents[2]
    shutil.copyfile(repo / 'schemas/objc3-language-capabilities.json',
                    destination / 'objc3-language-capabilities.json')
    for name in ('defer_source.py', 'guard_source.py', 'optional_access_source.py'):
        shutil.copyfile(repo / 'scripts/objc3c_native_validation' / name, destination / name)



def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _file_hash(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _archive_sdk(prefix: Path, archive: Path, receipt: dict) -> dict:
    from compression import zstd

    seal = receipt['seal_sha256']
    receipt_path = archive.with_suffix('.json')
    if archive.is_file() and receipt_path.is_file():
        cached = json.loads(receipt_path.read_text())
        if (cached['seal_sha256'] != seal or cached['archive_bytes'] != archive.stat().st_size or
                cached['archive_sha256'] != _file_hash(archive)):
            raise ValueError('cached SDK archive differs from its receipt; preserving it for inspection')
        verify_sdk(prefix, seal)
        return {**cached, 'cache_hit': True}

    # An interrupted publication can leave one member of the pair behind.
    # Recreate it from the sealed, qualified prefix before replacing either.
    with tempfile.TemporaryDirectory(prefix='.sdk-', dir=archive.parent) as directory:
        pending = Path(directory) / archive.name
        admission = {MANIFEST, 'share/objc3c/verify-sdk.py'}

        def normalize(info):
            info.uid = info.gid = 0
            info.uname = info.gname = ''
            info.mtime = 0
            return info

        def inventory_members(info):
            if info.name.removeprefix('objc3-sdk/') in admission:
                return None
            return normalize(info)

        with zstd.ZstdFile(pending, 'wb', level=3) as compressed:
            with tarfile.open(fileobj=compressed, mode='w|', dereference=False) as tar:
                for name in (MANIFEST, 'share/objc3c/verify-sdk.py'):
                    tar.add(prefix / name, arcname='objc3-sdk/' + name, filter=normalize)
                tar.add(prefix, arcname='objc3-sdk', filter=inventory_members)
        verify_sdk(prefix, seal)
        receipt = {**receipt, 'archive_sha256': _file_hash(pending),
                   'archive_bytes': pending.stat().st_size}
        pending_receipt = pending.with_suffix('.json')
        pending_receipt.write_text(json.dumps(receipt, indent=2) + '\n')
        os.replace(pending, archive)
        os.replace(pending_receipt, receipt_path)
    return {**receipt, 'cache_hit': False}


def inventory(prefix: Path) -> dict:
    prefix = prefix.resolve()
    files = {'.': {'kind': 'directory', 'mode': stat.S_IMODE(prefix.stat().st_mode)}}
    for path in sorted(prefix.rglob('*')):
        name = path.relative_to(prefix).as_posix()
        if name == MANIFEST:
            continue
        if path.is_symlink():
            if Path(os.readlink(path)).is_absolute() or not path.resolve(strict=True).is_relative_to(prefix):
                raise ValueError(f'SDK symbolic link escapes its prefix: {name}')
            files[name] = {'kind': 'symlink', 'target': os.readlink(path)}
        elif path.is_file():
            files[name] = {'kind': 'file', 'sha256': _file_hash(path),
                           'mode': stat.S_IMODE(path.stat().st_mode)}
        elif path.is_dir():
            files[name] = {'kind': 'directory', 'mode': stat.S_IMODE(path.stat().st_mode)}
    return files


def normalize_permissions(prefix: Path) -> None:
    for path in (prefix, *prefix.rglob('*')):
        if path.is_symlink():
            continue
        if path.is_dir():
            path.chmod(0o755)
        elif path.is_file():
            path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)


def verify_sdk(prefix: Path, expected: str | None = None) -> dict:
    if stat.S_IMODE((prefix / MANIFEST).stat().st_mode) != 0o644:
        raise ValueError('SDK manifest permissions differ from the distribution contract')
    data = json.loads((prefix / MANIFEST).read_text())
    seal = data.pop('seal_sha256')
    if data.get('schema') != SCHEMA or _digest(data) != seal or (expected and seal != expected):
        raise ValueError('SDK seal identity mismatch')
    if inventory(prefix) != data['files']:
        raise ValueError('SDK files, permissions or symbolic links differ from the seal')
    return {**data, 'seal_sha256': seal}



def _run_qualifications(tasks: dict, workers: int) -> dict:
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    results, failures = {}, []
    remaining = iter(tasks.items())
    # Complete independent owners under one bounded worker budget so one stale
    # fixture cannot hide the remaining SDK defects behind another full build.
    # Every owner still has to pass before an archive can be published.
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        active = {}

        def fill():
            while len(active) < max(1, workers):
                try:
                    name, task = next(remaining)
                except StopIteration:
                    return
                active[executor.submit(task)] = name

        fill()
        while active:
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                name = active.pop(future)
                try:
                    results[name] = future.result()
                except Exception as error:
                    failures.append(f'{name}: {error}')
            fill()
    if failures:
        skipped = len(tasks) - len(results) - len(failures)
        raise ValueError('installed SDK qualification failed: ' + '; '.join(failures)
                         + f'; {skipped} later suites not started')
    return {name: results[name] for name in tasks}


def _qualify_call_suite(prefix: Path, output: Path, seal: str, suite: str, counts: dict) -> dict:
    import subprocess

    output.mkdir(parents=True, exist_ok=True)
    with (output / 'execution.log').open('w') as log:
        result = subprocess.run([os.sys.executable, '-B',
            str(prefix / 'share/objc3c/examples/native' / ('qualify-' + suite + '.py')),
            '--sdk-root', str(prefix), '--output-dir', str(output)],
            stdout=log, stderr=subprocess.STDOUT)
    if result.returncode:
        raise ValueError(f'{suite} failed; see {output / "execution.log"}')
    evidence = json.loads((output / 'qualification.json').read_text())
    if (evidence.get('status') != 'PASS' or evidence.get('sdk_seal') != seal
            or any(len(evidence.get(key, [])) != count for key, count in counts.items())
            or any(row['exit_code'] != row['expected_exit_code'] for row in evidence['commands'])):
        raise ValueError(f'{suite} qualification receipt is incomplete')
    return evidence


# Source workspace examples are distributed as executable qualification inputs.
# Tests discover maintained workspaces independently to catch forgotten staging.
SOURCE_PACKAGE_EXAMPLES = {
    'source_graph': 'packages',
    'ownership_projection': 'ownership-projection',
    'public_module_surface': 'public-module-surface',
    'api_availability': 'api-availability',
    'module_spi': 'module-spi',
    'module_names': 'module-names',
    'native_async_packages': 'native-async-packages',
    'async_c_frame_packages': 'async-c-frame-packages',
    'typed_keypath_packages': 'typed-keypath-packages',
}


def package_sdk(repo: Path, prefix: Path, validation_report: Path, cache_dir: Path, *,
                checkpoint=None) -> dict:
    # Imports stay inside this producer so the installed verifier needs only
    # Python's standard library and never needs a source checkout.
    from .linux_host import native_linux_host
    from .core import verify_development
    from .facade import facade_identity
    from scripts.objc3c_native_validation.identity import verify_toolchain_snapshot
    from scripts.objc3c_native_validation.plan import build_plan
    from scripts.objc3c_native_validation.artifacts import read_node_result
    from scripts.objc3c_native_validation.cli import inventory_identity
    from scripts.objc3c_cross_lane_execution import compute_node_identities

    repo, prefix = repo.resolve(), prefix.resolve()
    report = json.loads(validation_report.read_text())
    plan = build_plan(repo, drivers=('clang', 'objc3c-clang'))
    expected_nodes = plan['selected_node_ids']
    if (report.get('validation_complete') is not True or report.get('status') != 'PASS' or
            set(report.get('selected_node_ids', [])) != set(expected_nodes)):
        raise ValueError('SDK packaging requires a complete successful Linux native validation report')
    context = json.loads(Path(report['context_path']).read_text())
    toolchain = context['toolchain']
    if toolchain['platform'] != native_linux_host() or Path(toolchain['tools']['facade']).parent != prefix / 'bin':
        raise ValueError('qualify the installed SDK frontend before packaging')
    verify_toolchain_snapshot(toolchain)
    identities = compute_node_identities(plan, input_root=repo,
        build_identity=toolchain['build_identity'], inventory_identity=inventory_identity(plan))
    records = {record['node_id']: record for record in report['node_records']
               if record['status'] in ('completed', 'reused')}
    if (report['build_identity'] != toolchain['build_identity'] or
            context['node_identities'] != identities or set(records) != set(expected_nodes)):
        raise ValueError('SDK validation source or node identities are stale')
    for node in expected_nodes:
        saved = read_node_result(Path(records[node]['result_path']), node_id=node,
            node_identity=identities[node], build_identity=toolchain['build_identity'], allowed_roots=[repo])
        if saved['run_id'] != report['run_id']:
            raise ValueError('SDK validation node belongs to a different run')
    source = verify_development(repo)
    if source['build_id'] != report['sdk_build_id']:
        raise ValueError('SDK report refers to another source build')
    source_root = repo / 'out/toolchains/objc3-development/src'
    for project in ('llvm', 'clang', 'lld', 'lldb', 'clang-tools-extra'):
        destination = prefix / 'share/licenses' / project
        destination.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_root / project / 'LICENSE.TXT', destination / 'LICENSE.TXT')
    license_file = distribution_license(repo)
    if license_file is not None:
        destination = prefix / 'share/licenses/slopjective-c'
        destination.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(license_file, destination / 'LICENSE')
    destination = prefix / 'share/licenses/libobjc2'
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(repo / 'out/toolchains/libobjc2-v2.3/src/COPYING', destination / 'COPYING')
    example = prefix / 'share/objc3c/examples/managed'
    example.mkdir(parents=True, exist_ok=True)
    sources = example / 'src'
    sources.mkdir()
    for name in ('provider.m', 'managed-value-support.h'):
        shutil.copyfile(repo / 'tests/clang_foundation/native_package' / name, sources / name)
    shutil.copyfile(repo / 'tests/clang_foundation/native_package/consumer-source.m', sources / 'main.m')
    shutil.copyfile(Path(__file__).with_name('sdk_example.py'), example / 'build.py')
    shutil.copyfile(Path(__file__).with_name('qualify_source_modules.py'), example / 'qualify.py')
    shutil.copyfile(Path(__file__).with_name('diagnostic_termination.py'), example / 'diagnostic_termination.py')
    builder = prefix / 'share/objc3c/source-build'
    builder.mkdir(parents=True, exist_ok=True)
    install_source_build_helpers(builder, repo=repo)
    shutil.copytree(repo / 'tests/tooling/fixtures/native_sanitizer_controls',
                    builder / 'native_sanitizer_controls')
    shutil.copytree(repo / 'tests/clang_foundation/optional_access',
                    prefix / 'share/objc3c/examples/optional-access')
    shutil.copytree(repo / 'tests/clang_foundation/guard_bindings',
                    prefix / 'share/objc3c/examples/guard-bindings')
    shutil.copytree(repo / 'tests/clang_foundation/carrier_debugger',
                    prefix / 'share/objc3c/examples/carrier-debugger')
    shutil.copytree(repo / 'tests/clang_foundation/recursive_carriers',
                    prefix / 'share/objc3c/examples/recursive-carriers')
    shutil.copytree(repo / 'tests/clang_foundation/defer_control_flow',
                    prefix / 'share/objc3c/examples/defer-control-flow')
    shutil.copytree(repo / 'tests/clang_foundation/structured_runtime',
                    prefix / 'share/objc3c/examples/structured-runtime')
    shutil.copytree(repo / 'tests/clang_foundation/task_coroutines',
                    prefix / 'share/objc3c/examples/task-coroutines')
    shutil.copytree(repo / 'tests/clang_foundation/match_results',
                    prefix / 'share/objc3c/examples/match-results')
    shutil.copytree(repo / 'tests/clang_foundation/stdlib',
                    prefix / 'share/objc3c/examples/stdlib')
    shutil.copytree(repo / 'tests/clang_foundation/async_c_abi',
                    prefix / 'share/objc3c/examples/async-c-abi')
    shutil.copytree(repo / 'tests/clang_foundation/native_async',
                    prefix / 'share/objc3c/examples/native-async')
    for fixture_name, installed_name in SOURCE_PACKAGE_EXAMPLES.items():
        shutil.copytree(repo / 'tests/clang_foundation' / fixture_name,
                        prefix / 'share/objc3c/examples' / installed_name)
    launcher = prefix / 'bin/objc3c-build'
    launcher.write_text('#!/bin/sh\nset -eu\n'
        'prefix=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)\n'
        'exec python3 -B "$prefix/share/objc3c/source-build/build.py" --sdk-root "$prefix" "$@"\n')
    launcher.chmod(0o755)
    launcher = prefix / 'bin/objc3c-package'
    launcher.write_text('#!/bin/sh\nset -eu\n'
        'prefix=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)\n'
        'exec python3 -B "$prefix/share/objc3c/source-build/binary_packages.py" --sdk-root "$prefix" "$@"\n')
    launcher.chmod(0o755)
    import subprocess
    with tempfile.TemporaryDirectory(prefix='objc3-source-sample-') as temporary:
        subprocess.run([os.sys.executable, '-B', str(example / 'build.py'), '--output-dir', temporary,
                        '--installed-layout', '--target', toolchain['target_triple']], check=True)
        shutil.copy2(Path(temporary) / 'objc3-managed-sample', prefix / 'bin/objc3-managed-sample')
    shutil.copytree(repo / 'tests/clang_foundation/installed_sdk',
                    prefix / 'share/objc3c/examples/native', dirs_exist_ok=True)
    shutil.copytree(repo / 'showcase/log-summary', prefix / 'share/objc3c/examples/log-summary')
    verifier = prefix / 'share/objc3c/verify-sdk.py'
    verifier.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__), verifier)
    shutil.copyfile(Path(__file__).with_name('install_sdk.py'), prefix / 'share/objc3c/install-sdk.py')
    shutil.copyfile(repo / 'scripts/install_objc3c_linux.sh', prefix / 'share/objc3c/install-linux.sh')
    runtime_profile = json.loads((repo / 'scripts/objc3c_toolchain_runtime/runtime-profile.json').read_text())['profiles'][native_linux_host()]
    robin_license = repo / f"out/toolchains/robin-map-{runtime_profile['robin_map_release']}/src/LICENSE"
    license_dir = prefix / 'share/licenses/robin-map'
    license_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(robin_license, license_dir / 'LICENSE')
    shutil.copy2(repo / ('out/toolchains/objc3-development/build-' + native_linux_host()) / 'bin/FileCheck',
                 prefix / 'bin/FileCheck')
    shutil.copyfile(Path(__file__).with_name('cmake_linux.sh'),
                    prefix / 'share/objc3c/install-cmake-linux.sh')
    shutil.copyfile(repo / 'toolchains/linux-hosts.json', prefix / 'share/objc3c/linux-hosts.json')
    symbolizer = prefix / 'bin/llvm-symbolizer'
    if not symbolizer.is_file() or not os.access(symbolizer, os.X_OK):
        raise ValueError('the Linux SDK requires the staged LLVM symbolizer')
    normalize_permissions(prefix)
    data = {'schema': SCHEMA, 'source_build_id': source['build_id'],
            'upstream_commit': source['upstream_commit'], 'patch_digest': source['patch_digest'],
            'build_config_digest': source['build_config_digest'],
            'target': toolchain['target_triple'],
            'linux_abi': {name: json.loads((repo / 'scripts/objc3c_toolchain_runtime/runtime-profile.json').read_text())['profiles'][native_linux_host()][name]
                          for name in ('glibc_minimum', 'libstdcxx_symbol_minimum')},
            'host_tools': json.loads((repo / 'toolchains/llvm/manifest.json').read_text())['host_tools'],
            'frontend_inputs': facade_identity(repo)['sha256'],
            'qualification': {'build_identity': report['build_identity'], 'nodes': expected_nodes,
                              'runtime_count': report['runtime_count']}, 'files': inventory(prefix)}
    data['seal_sha256'] = _digest(data)
    (prefix / MANIFEST).write_text(json.dumps(data, indent=2) + '\n')
    (prefix / MANIFEST).chmod(0o644)
    log_summary = validation_report.parent / 'installed-log-summary.log'
    with log_summary.open('wb') as log:
        subprocess.run(['env', '-u', 'LD_LIBRARY_PATH', f'PATH={prefix / "bin"}{os.pathsep}{os.environ["PATH"]}',
                        'sh', prefix / 'share/objc3c/examples/log-summary/verify.sh'],
                       stdout=log, stderr=subprocess.STDOUT, check=True)
    from functools import partial
    from .host import resource_limits
    from .qualify_source_modules import qualify
    from .qualify_source_graph import qualify as qualify_graph
    from .qualify_binary_packages import qualify as qualify_binary
    from .qualify_ownership_projections import qualify as qualify_projections
    from .qualify_public_surfaces import qualify as qualify_surfaces
    from .qualify_api_availability import qualify as qualify_availability
    from .qualify_module_spi import qualify as qualify_spi
    from .qualify_module_names import qualify as qualify_names
    from .qualify_structured_runtime import qualify as qualify_structured
    from .run_linux_feature_batch import run_batch as qualify_native_features
    from .run_linux_compiler_witnesses import qualify as qualify_compiler_witnesses
    from .qualify_task_coroutines import qualify as qualify_coroutines
    from .qualify_async_c_abi import qualify as qualify_async_c_abi
    from .qualify_stdlib import qualify as qualify_stdlib
    from .qualify_match_results import qualify as qualify_match_results
    from .qualify_defer_control_flow import qualify as qualify_defer_control_flow
    from .qualify_guard_bindings import qualify as qualify_guard_bindings
    from .qualify_optional_access import qualify as qualify_optional_access
    from .qualify_carrier_debugger import qualify as qualify_carrier_debugger
    from .qualify_recursive_carriers import qualify as qualify_recursive_carriers
    from .qualify_native_async import qualify as qualify_async
    from .qualify_native_async_packages import qualify as qualify_async_packages
    from .qualify_typed_keypath_packages import qualify as qualify_keypath_packages

    manifest = json.loads((repo / 'toolchains/llvm/manifest.json').read_text())
    budget = min(4, resource_limits(manifest['build'])['compile_jobs'])
    graph_jobs = min(2, budget)
    # Reserve graph workers within the same compiler-process budget used by
    # the other installed gates; nested qualification does not add capacity.
    workers = budget - graph_jobs + 1
    tasks = {
        'installed_source_modules': partial(qualify, prefix, validation_report.parent / 'installed-source-modules'),
        'installed_source_graph': partial(qualify_graph, prefix, validation_report.parent / 'installed-source-graph', jobs=graph_jobs),
        'installed_binary_packages': partial(qualify_binary, prefix, validation_report.parent / 'installed-binary-packages'),
        'installed_ownership_projections': partial(qualify_projections, prefix, validation_report.parent / 'installed-ownership-projections', jobs=1),
        'installed_public_surfaces': partial(qualify_surfaces, prefix, validation_report.parent / 'installed-public-surfaces', jobs=1),
        'installed_api_availability': partial(qualify_availability, prefix, validation_report.parent / 'installed-api-availability', jobs=1),
        'installed_module_spi': partial(qualify_spi, prefix, validation_report.parent / 'installed-module-spi', jobs=1),
        'installed_module_names': partial(qualify_names, prefix, validation_report.parent / 'installed-module-names', jobs=1),
        'installed_structured_runtime': partial(qualify_structured, prefix, validation_report.parent / 'installed-structured-runtime'),
        'installed_compiler_witnesses': partial(qualify_compiler_witnesses, prefix,
            validation_report.parent / 'installed-compiler-witnesses'),
        'installed_native_features': partial(qualify_native_features, prefix,
            validation_report.parent / 'installed-native-features',
            fixtures=prefix / 'share/objc3c/examples/linux-features'),
        'installed_task_coroutines': partial(qualify_coroutines, prefix, validation_report.parent / 'installed-task-coroutines'),
        'installed_match_results': partial(qualify_match_results, prefix, validation_report.parent / 'installed-match-results'),
        'installed_optional_access': partial(qualify_optional_access, prefix, validation_report.parent / 'installed-optional-access'),
        'installed_guard_bindings': partial(qualify_guard_bindings, prefix, validation_report.parent / 'installed-guard-bindings'),
        'installed_carrier_debugger': partial(qualify_carrier_debugger, prefix, validation_report.parent / 'installed-carrier-debugger'),
        'installed_recursive_carriers': partial(qualify_recursive_carriers, prefix, validation_report.parent / 'installed-recursive-carriers'),
        'installed_defer_control_flow': partial(qualify_defer_control_flow, prefix, validation_report.parent / 'installed-defer-control-flow'),
        'installed_stdlib': partial(qualify_stdlib, prefix, validation_report.parent / 'installed-stdlib'),
        'installed_async_c_abi': partial(qualify_async_c_abi, prefix, validation_report.parent / 'installed-async-c-abi'),
        'installed_native_async': partial(qualify_async, prefix, validation_report.parent / 'installed-native-async'),
        'installed_native_async_packages': partial(qualify_async_packages, prefix, validation_report.parent / 'installed-native-async-packages'),
        'installed_typed_keypath_packages': partial(qualify_keypath_packages, prefix, validation_report.parent / 'installed-typed-keypath-packages'),
    }
    suites = (
        ('installed_carrier_calls', 'carrier-calls', {'executions': 9, 'commands': 47}),
        ('installed_runtime_carrier_calls', 'runtime-carrier-calls', {'executions': 9, 'commands': 53}),
        ('installed_managed_throws', 'managed-throws', {'executions': 9, 'commands': 71, 'forced_failures': 18}),
        ('installed_direct_calls', 'direct-carrier-calls', {'executions': 9, 'commands': 80, 'forced_failures': 12, 'runtime_rejections': 9}),
        ('installed_nested_calls', 'nested-carrier-calls', {'executions': 9, 'commands': 65, 'forced_failures': 6}),
        ('installed_captured_carriers', 'captured-carriers', {'executions': 9, 'commands': 77, 'forced_failures': 6}),
        ('installed_array_carriers', 'array-carriers', {'executions': 9, 'commands': 77, 'forced_failures': 6, 'rejections': 6}),
        ('installed_record_carriers', 'record-carriers', {'executions': 17, 'commands': 109, 'rejections': 8, 'admissions': 2}),
        ('installed_heap_carriers', 'heap-carriers', {'executions': 17, 'commands': 111, 'rejections': 7, 'admissions': 5}),
        ('installed_cxx_interfaces', 'cpp-interfaces', {'executions': 16, 'commands': 130, 'rejections': 7,
                                                       'admissions': 10, 'result_locks': 1}),
    )
    for key, suite, counts in suites:
        tasks[key] = partial(_qualify_call_suite, prefix, validation_report.parent / ('installed-' + suite),
                             data['seal_sha256'], suite, counts)
    priority = ('installed_compiler_witnesses', 'installed_typed_keypath_packages',
                'installed_recursive_carriers', 'installed_async_c_abi',
                'installed_stdlib', 'installed_match_results',
                'installed_task_coroutines', 'installed_native_async',
                'installed_carrier_debugger', 'installed_optional_access',
                'installed_guard_bindings', 'installed_defer_control_flow')
    tasks = {**{name: tasks[name] for name in priority},
             **{name: task for name, task in tasks.items() if name not in priority}}
    from .sdk_example import sdk_verification

    def qualify_frozen_sdk(task):
        with sdk_verification(prefix):
            return task()

    qualification = _run_qualifications(
        {name: partial(qualify_frozen_sdk, task) for name, task in tasks.items()}, workers)
    qualification['installed_log_summary'] = {'status': 'PASS', 'log_sha256': _file_hash(log_summary)}
    cache_dir.mkdir(parents=True, exist_ok=True)
    archive = cache_dir / (source['build_id'] + '-' + native_linux_host() + '-' + data['seal_sha256'][:16] + '.tar.zst')
    receipt = {'archive': str(archive), 'seal_sha256': data['seal_sha256'],
               'source_build_id': source['build_id'], 'target': toolchain['target_triple'],
               'host': native_linux_host(),
               'qualification_parallelism': {'compiler_budget': budget,
                    'installed_gates': workers, 'graph_cases': graph_jobs, 'projection_cases': 1, 'surface_cases': 1, 'availability_cases': 1, 'spi_cases': 1, 'names_cases': 1}, **qualification}
    if checkpoint is not None:
        checkpoint(receipt)
    return _archive_sdk(prefix, archive, receipt)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Verify an installed SDK without a checkout')
    parser.add_argument('prefix', type=Path)
    parser.add_argument('--expected-seal')
    args = parser.parse_args(argv)
    try:
        result = verify_sdk(args.prefix, args.expected_seal)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(2, str(error) + '\n')
    print(json.dumps({'status': 'PASS', 'source_build_id': result['source_build_id'],
                      'seal_sha256': result['seal_sha256'], 'entries': len(result['files']),
                      'files': sum(item['kind'] != 'directory' for item in result['files'].values())}, indent=2))


if __name__ == '__main__':
    main()
