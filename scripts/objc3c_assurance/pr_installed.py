"""Run bounded installed consumers against the products built for a tested PR."""
from __future__ import annotations

import importlib
import json
from pathlib import Path
import re
import shutil
import tempfile

from scripts.objc3c_toolchain.binary_packages import find_installed_shared_library, write_json
from scripts.objc3c_toolchain.development_graph import _link_or_copy
from scripts.objc3c_toolchain.linux_host import native_linux_host, native_target
from scripts.objc3c_toolchain.package import (SCHEMA as SDK_SCHEMA, SOURCE_BUILD_HELPERS,
    SOURCE_PACKAGE_EXAMPLES, _digest, install_source_build_helpers, inventory, verify_sdk)
from scripts.objc3c_toolchain.qualify_public_surfaces import case_workspace
from scripts.objc3c_toolchain.sdk_example import environment, sdk_verification
from .evidence import artifact, digest, native_files, validate_evidence_sizes
from .execution import checked_command
from .plan import PACKAGE, git
from .preview_download import WITNESS_OUTPUT


SCHEMA = 'objc3c.native-pr-installed.v1'
TOOLS = 'scripts/objc3c_toolchain/'
FIXTURES = 'tests/clang_foundation/'
EXAMPLES = 'share/objc3c/examples/'
BUILDER = 'share/objc3c/source-build/'
MODE = ('objective-c++', 'c++20', 'arc', 'O2')
OWNERS = {
    'source-graph': ('qualify_source_graph', 'source_graph'),
    'binary-packages': ('qualify_binary_packages', 'source_graph'),
    'ownership-projection': ('qualify_ownership_projections', 'ownership_projection'),
    'public-module-surface': ('qualify_public_surfaces', 'public_module_surface'),
    'api-availability': ('qualify_api_availability', 'api_availability'),
    'module-spi': ('qualify_module_spi', 'module_spi'),
    'module-names': ('qualify_module_names', 'module_names'),
    'typed-keypath-packages': ('qualify_typed_keypath_packages', 'typed_keypath_packages'),
    'native-async-packages': ('qualify_native_async_packages', 'native_async_packages'),
    'async-c-frame-packages': ('qualify_native_async_packages', 'async_c_frame_packages'),
}
ASYNC_MODULES = {'native-async-packages': 'fixture.NativeAsync', 'async-c-frame-packages': 'fixture.CFrame'}
SHARED_PACKAGE = tuple(TOOLS + name + '.py' for name in ('source_graph', 'sdk_example')) + (
    'native/objc3c/src/clang_foundation/interface_',
    'native/objc3c/src/clang_foundation/compile_session',
    'scripts/objc3c_assurance/pr_installed.py',
    'native/objc3c/src/clang_foundation/driver_native.cpp',
)
TOOL_FILES = ('bin/clang', 'bin/clang++', 'bin/ld.lld')


def selection(plan: dict) -> tuple[str, ...]:
    paths = plan['changed_paths'] or ()
    chosen = set()
    if not paths or any(path.startswith(PACKAGE) for path in paths):
        chosen.update(('native', 'source-graph'))
    if any(path.startswith(SHARED_PACKAGE) for path in paths):
        chosen.add('source-graph')
    if any(path.startswith((TOOLS + 'binary_packages.py', TOOLS + 'package_registry.py')) for path in paths):
        chosen.add('binary-packages')
    for name, (owner, fixture) in OWNERS.items():
        if any(path.startswith((TOOLS + owner + '.py', FIXTURES + fixture + '/')) for path in paths):
            chosen.add(name)
    return tuple(sorted(chosen))


def _source_files(repo: Path, selected: tuple[str, ...]) -> dict[str, str]:
    entries = {'share/objc3c/verify-sdk.py': TOOLS + 'package.py'}
    if any(name != 'native' for name in selected):
        entries.update({BUILDER + target: TOOLS + source for source, target in SOURCE_BUILD_HELPERS})
        entries[BUILDER + 'objc3-language-capabilities.json'] = 'schemas/objc3-language-capabilities.json'
        for name in ('defer_source.py', 'guard_source.py', 'optional_access_source.py'):
            entries[BUILDER + name] = 'scripts/objc3c_native_validation/' + name
    directories = {'include/': 'stdlib/include/', 'include/objc3c/runtime/': 'native/objc3c/src/runtime/public/'}
    if 'native' in selected:
        entries[EXAMPLES + 'native/main.objc3'] = FIXTURES + 'installed_sdk/main.objc3'
    for selected_owner in selected:
        if selected_owner != 'native':
            _, fixture = OWNERS[selected_owner]
            directories[EXAMPLES + SOURCE_PACKAGE_EXAMPLES[fixture] + '/'] = FIXTURES + fixture + '/'
    for target, source in directories.items():
        names = git(repo, 'ls-files', '-z', '--', source).split('\0')
        if not names[0]:
            raise ValueError('installed candidate is missing tracked inputs under ' + source)
        entries.update({target + name.removeprefix(source): name for name in names if name})
    return entries


def _staged_sources(repo: Path, entries: dict[str, str]) -> dict:
    git(repo, 'ls-files', '--error-unmatch', '--', *sorted(set(entries.values())))
    actual = {}
    for target, name in sorted(entries.items()):
        path = repo / name
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(repo):
            raise ValueError('installed candidate input must be a tracked regular file: ' + name)
        actual[target] = {'source': name, 'sha256': digest(path)}
    return actual


def _stage(repo: Path, prefix: Path, foundation: Path, facade: Path, services: Path,
           runtime: Path, sources: dict, selected: tuple[str, ...]) -> None:
    def link(source: Path, target: str) -> None:
        destination = prefix / target
        destination.parent.mkdir(parents=True, exist_ok=True)
        _link_or_copy(source, destination)

    tools = (*TOOL_FILES, 'bin/llvm-readobj') if 'module-names' in selected else TOOL_FILES
    for name in tools:
        link(foundation / name, name)
    for name in ('libLLVM.so', 'libclang-cpp.so'):
        shared = find_installed_shared_library(foundation / 'lib', name)
        if shared is not None:
            link(shared, 'lib/' + shared.name)
            if shared.name != name:
                (prefix / 'lib' / name).symlink_to(shared.name)
    resources = [path for path in (foundation / 'lib/clang').iterdir() if path.is_dir() and not path.is_symlink()]
    if len(resources) != 1:
        raise ValueError('installed candidate requires one unambiguous Clang resource directory')
    shutil.copytree(resources[0], prefix / 'lib/clang' / resources[0].name, copy_function=_link_or_copy)
    for name in ('bin/clang.cfg', 'bin/clang++.cfg'):
        if (foundation / name).is_file():
            link(foundation / name, name)
    link(facade, 'bin/objc3c')
    link(services, 'lib/libobjc3_runtime_services.a')
    runtime_lib = (runtime / 'lib/libobjc.so').resolve(strict=True)
    link(runtime_lib, 'lib/' + runtime_lib.name)
    if runtime_lib.name != 'libobjc.so':
        (prefix / 'lib/libobjc.so').symlink_to(runtime_lib.name)
    shutil.copytree(runtime / 'include/objc', prefix / 'include/objc', copy_function=_link_or_copy)
    if any(name.startswith(BUILDER) for name in sources):
        (prefix / BUILDER).mkdir(parents=True)
        install_source_build_helpers(prefix / BUILDER, repo=repo)
        for name, helper in (('objc3c-build', 'build.py'), ('objc3c-package', 'binary_packages.py')):
            launcher = prefix / 'bin' / name
            launcher.write_text('#!/bin/sh\nset -eu\n'
                'prefix=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)\n'
                f'exec python3 -B "$prefix/{BUILDER}{helper}" --sdk-root "$prefix" "$@"\n')
            launcher.chmod(0o755)
    for name, record in sources.items():
        destination = prefix / name
        if not name.startswith(BUILDER):
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(repo / record['source'], destination)
        if digest(destination) != record['sha256']:
            raise ValueError('assembled candidate source differs from the tested input: ' + name)


def _application(name: str, prefix: Path, output: Path) -> dict:
    commands = []
    with case_workspace(output, name) as work:
        work = work.resolve()
        if any((path / '.git').exists() for path in (work, *work.parents)):
            raise ValueError('native PR consumer must run outside the checkout')
        sdk_environment = environment(prefix)

        def run(label, argv):
            checked_command(label, argv, repo=work, environment=sdk_environment,
                            directory=output, records=commands)

        if name in ASYNC_MODULES:
            sources = work / 'sources'
            shutil.copytree(prefix / EXAMPLES / name, sources)
            build = work / 'application'
            workspace = sources / 'workspace.json'
            command = [prefix / 'bin/objc3c-build', '--workspace', workspace,
                       '--output-dir', build, '--optimization', 'O2']
            if name == 'async-c-frame-packages':
                from scripts.objc3c_toolchain import qualify_native_async_packages as frames

                suite = work / 'owned-tests.json'
                frames.prepare_owned_suite(workspace, suite)
                command.extend(['--test-suite', suite])
            run('package', command)
            shutil.copyfile(build / 'build-report.json', output / 'build-report.json')
            if name == 'async-c-frame-packages':
                shutil.copyfile(build / 'tests/owned.stdout', output / 'source.log')
                pch = work / 'pch'
                steps = frames.prepare_owned_c17_pch(prefix, native_target(), sources / 'provider', pch, 'arc', 'O2')
                shutil.rmtree(sources)
                shutil.rmtree(build)
                phase = frames.replay_owned_c17_pch(prefix, pch, steps)
                shutil.copyfile(pch / '4.log', output / 'pch.log')
                return {'commands': commands, 'owned_pch': phase}
        else:
            for mode in ('O0', 'O2'):
                product = work / ('application-' + mode)
                run('compile-' + mode, [prefix / 'bin/objc3c', prefix / EXAMPLES / 'native/main.objc3',
                                        '-' + mode, '-g', '-Werror', '-o', product])
                run('run-' + mode, [product])
    return {'commands': commands}


def _qualify(name: str, prefix: Path, output: Path) -> dict:
    if name == 'native' or name in ASYNC_MODULES:
        return _application(name, prefix, output)
    owner, _ = OWNERS[name]
    module = importlib.import_module('scripts.objc3c_toolchain.' + owner)
    if name == 'source-graph':
        builds, rejections = module.qualify_case(prefix, output, *MODE)
        return {'builds': builds, 'rejections': rejections}
    if name == 'binary-packages':
        return module.qualify_case(prefix, output, *MODE, registry_witness=True)
    if name == 'typed-keypath-packages':
        return module.qualify_case(prefix, output, *MODE, fixtures=None)
    return module.qualify_case(prefix, output, *MODE)


def _verify_case(name: str, directory: Path, record: dict, seal: str) -> None:
    if name == 'native' or name in ASYNC_MODULES:
        commands = record['commands']
        labels = ['package'] if name in ASYNC_MODULES else ['compile-O0', 'run-O0', 'compile-O2', 'run-O2']
        if ([row['name'] for row in commands] != labels or
                any(type(row['exit_code']) is not int or row['exit_code'] or row['timed_out'] is not False
                    for row in commands)):
            raise ValueError('incomplete installed native PR application evidence')
        if name in ASYNC_MODULES:
            raw = json.loads((directory / 'build-report.json').read_bytes())
            if (raw['status'] != 'PASS' or raw['sdk_seal'] != seal or list(raw['modules']) != [ASYNC_MODULES[name]] or
                    raw['installation']['optimization'] != 'O2' or set(raw['nodes']) != {'@application', ASYNC_MODULES[name]}):
                raise ValueError('incomplete installed native async PR package evidence')
            if name == 'async-c-frame-packages':
                from scripts.objc3c_toolchain.qualify_native_async_packages import owned_trace
                from .installed_product import valid_c17_replay

                owned_trace(directory / 'source.log')
                owned_trace(directory / 'pch.log')
                if not valid_c17_replay(record.get('owned_pch'), native_target(), 'arc', 'O2'):
                    raise ValueError('incomplete installed C17 frame PR replay')
        elif any((directory / ('run-' + mode + '.log')).read_bytes() != WITNESS_OUTPUT for mode in ('O0', 'O2')):
            raise ValueError('installed native PR application produced unexpected output')
    elif name == 'source-graph':
        from scripts.objc3c_toolchain.qualify_source_graph import verify_locked_transports

        cases = [row['case'] for row in record['builds']]
        if (cases != ['cold', 'warm', 'leaf-body-preserved-mtime', 'private-header-preserved-mtime',
                      'damaged-object', 'damaged-interface', 'transitive-public-api'] or
                any(row['sdk_seal'] != seal for row in record['builds']) or
                {row['case'] for row in record['rejections']} != {
                    'package-lock', 'module-declaration-identity', 'private-transitive-visibility'}):
            raise ValueError('incomplete installed source graph PR evidence')
        for row in record['builds']:
            raw = json.loads((directory / ('-'.join((*MODE, row['case'])) + '.json')).read_bytes())
            if (raw['status'] != 'PASS' or raw['sdk_seal'] != seal or
                    raw['installation']['content_sha256'] != row['installation'] or
                    sorted(name for name, result in raw['nodes'].items() if result['reused']) != row['reused']):
                raise ValueError('installed source graph PR evidence differs from the retained build')
            if row['case'] == 'cold':
                verify_locked_transports(directory / ('-'.join(MODE) + '-locked-transports'), seal=seal,
                                         plan_sha256=raw['workspace_plan_sha256'])
    elif name == 'binary-packages':
        consumer = json.loads((directory / ('-'.join(MODE) + '-consumer.json')).read_bytes())
        registry = record.get('hosted_registry', {})
        if (record.get('sdk_seal') != seal or record.get('producer_sources_removed') is not True or
                record.get('relocated') is not True or record.get('provider_compilations') != 0 or
                consumer.get('status') != 'PASS' or consumer.get('sdk_seal') != seal or
                consumer.get('package_content_sha256') != record.get('content_sha256') or
                consumer.get('modules') != record.get('modules') or registry.get('status') != 'PASS' or
                any(registry.get(phase, {}).get('sdk_seal') != seal
                    for phase in ('online_execution', 'offline_execution'))):
            raise ValueError('incomplete installed binary package PR evidence')
    elif name == 'typed-keypath-packages':
        if (record.get('consumer', {}).get('sdk_seal') != seal or
                record.get('provider_source_removed') is not True or record.get('provider_compilations') != 0 or
                record.get('readonly_rejection_log_sha256') != digest(directory / ('-'.join(MODE) + '-readonly-rejected.log'))):
            raise ValueError('incomplete installed typed key-path PR evidence')
    elif record.get('sdk_seal') != seal or [record.get(key) for key in (
            'language', 'standard', 'ownership', 'optimization')] != list(MODE):
        raise ValueError('installed package PR evidence differs from the selected SDK and mode')


def _producers(execution: Path) -> dict:
    return {name: artifact(execution, execution / name) for name in ('result.json',
        'runtime/runtime.json', 'frontend/build.log')}


def execute(repo: Path, plan: dict, output: Path, *, sdk: Path | None, source_build_id: str) -> dict | None:
    selected = selection(plan)
    if not selected:
        return None
    output.mkdir()
    execution = output.parent / 'execution'
    sources = _staged_sources(repo, _source_files(repo, selected))
    runtime = json.loads((execution / 'runtime/runtime.json').read_bytes())
    runtime_stage = Path(runtime['stage']).resolve(strict=True)
    host = native_linux_host()
    foundation = (sdk or repo / f'out/toolchains/objc3-development/stage-{host}').resolve(strict=True)
    frontend = repo / f'out/toolchains/objc3-facade/build-{host}/src/clang_foundation'
    if (runtime.get('status') != 'passed' or runtime['configuration']['compiler_root'] != str(foundation) or
            runtime['configuration']['compiler_sha256'] != digest(foundation / 'bin/clang') or
            runtime_stage != repo / f'out/toolchains/libobjc2-v2.3/build-{host}' / runtime['build_key'] / 'stage'):
        raise ValueError('installed PR candidate requires the current native runtime producer')
    producers = _producers(execution)
    with tempfile.TemporaryDirectory(prefix='native-pr-candidate-', dir=repo / 'out') as scratch:
        stage = Path(scratch) / 'stage'
        _stage(repo, stage, foundation, frontend / 'objc3c',
               frontend / 'runtime/libobjc3_runtime_services.a', runtime_stage, sources, selected)
        manifest = {'schema': SDK_SCHEMA, 'purpose': SCHEMA, 'source_build_id': source_build_id,
            'target': native_target(), 'revision': plan['revision'], 'plan_sha256': plan['sha256'],
            'source_files': sources, 'producers': producers, 'files': inventory(stage)}
        manifest['seal_sha256'] = _digest(manifest)
        write_json(stage / 'objc3-sdk.json', manifest)
        (stage / 'objc3-sdk.json').chmod(0o644)
        prefix = stage.with_name('Relocated PR SDK')
        stage.rename(prefix)
        write_json(output / 'candidate.json', verify_sdk(prefix, manifest['seal_sha256']))
        with sdk_verification(prefix):
            for name in selected:
                directory = output / name
                directory.mkdir()
                record = _qualify(name, prefix, directory)
                _verify_case(name, directory, record, manifest['seal_sha256'])
                write_json(directory / 'witness.json', record)
    artifacts = [artifact(output, path) for path in native_files(output)]
    validate_evidence_sizes([{'id': 'installed-candidate', 'artifacts': artifacts}])
    return {'status': 'PASS', 'witnesses': list(selected), 'artifacts': artifacts}


def verify(repo: Path, plan: dict, output: Path, summary: dict | None, *, source_build_id: str) -> None:
    selected = selection(plan)
    if not selected:
        if summary is not None or output.exists() or output.is_symlink():
            raise ValueError('unselected installed PR evidence')
        return
    if not output.is_dir() or output.is_symlink():
        raise ValueError('installed PR witness evidence must be an owned directory')
    artifacts = [artifact(output, path) for path in native_files(output)]
    if (summary is None or summary.get('status') != 'PASS' or summary.get('witnesses') != list(selected) or
            summary.get('artifacts') != artifacts):
        raise ValueError('missing or changed installed PR witness inventory')
    validate_evidence_sizes([{'id': 'installed-candidate', 'artifacts': artifacts}])
    manifest = json.loads((output / 'candidate.json').read_bytes())
    seal = manifest.pop('seal_sha256')
    sources = _staged_sources(repo, _source_files(repo, selected))
    files = manifest['files']
    runtime = json.loads((output.parent / 'execution/runtime/runtime.json').read_bytes())
    if (manifest['schema'] != SDK_SCHEMA or manifest['purpose'] != SCHEMA or _digest(manifest) != seal or
            manifest['revision'] != plan['revision'] or manifest['plan_sha256'] != plan['sha256'] or
            manifest['target'] != native_target() or manifest['source_build_id'] != source_build_id or
            manifest['source_files'] != sources or manifest['producers'] != _producers(output.parent / 'execution') or
            any(files.get(name, {}).get('sha256') != row['sha256'] for name, row in sources.items()) or
            files.get('bin/clang', {}).get('sha256') != runtime['configuration']['compiler_sha256'] or
            any(not re.fullmatch('[0-9a-f]{64}', files.get(name, {}).get('sha256', '')) for name in
                ('bin/objc3c', 'lib/libobjc3_runtime_services.a'))):
        raise ValueError('installed PR candidate differs from the exact source or native producers')
    for name in selected:
        directory = output / name
        _verify_case(name, directory, json.loads((directory / 'witness.json').read_bytes()), seal)
