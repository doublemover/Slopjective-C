"""Qualify installed package graphs, transitive visibility and content reuse."""
from __future__ import annotations

import argparse
from contextvars import copy_context
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

if __package__:
    from . import binary_packages as packages
    from .source_graph import build_graph, check_reports, plan_tests, suite_matrix
    from .diagnostic_termination import require_diagnostic_exit
    from .sdk_example import dependencies, digest, environment, runtime_link_flags, write_json
else:
    import binary_packages as packages
    from build import build_graph, check_reports, plan_tests, suite_matrix
    from diagnostic_termination import require_diagnostic_exit
    from sdk_example import dependencies, digest, environment, runtime_link_flags, write_json


LOCKED_TRANSPORT_MODE = ('objective-c++', 'c++20', 'arc', 'O2')
LOCKED_DIAMOND = ['fixture.Leaf', 'fixture.Left', 'fixture.Right', 'fixture.Top']


def require_private_visibility_exit(wrapper: subprocess.CompletedProcess, outcome: Path,
                                    log: Path, expected: str) -> int:
    code = json.loads(outcome.read_text())['exit_code']
    try:
        require_diagnostic_exit(wrapper.returncode, wrapper.stdout, 'package build failed:')
        require_diagnostic_exit(code, log.read_text(errors='replace'), expected)
    except ValueError as error:
        raise ValueError(f'private visibility rejection failed; see {log}; {error}') from error
    return code


def locked_pch(sdk: Path, output: Path, root: Path, sources: Path, build: Path, graph: dict) -> dict:
    """Replay the native application with a PCH and the exact source import argv."""
    output.mkdir()
    work = root / 'PCH consumer'
    work.mkdir()
    pch, application, obj, depfile, native = (work / name for name in
        ('locked.pch', 'main.mm', 'main.o', 'main.d', 'native-dependencies.json'))
    original = graph['nodes']['@application']['argv']
    command = list(original)
    command[1] = str(application)
    for flag, path in (('--emit-object', obj), ('--emit-dependency-record', native), ('-MF', depfile)):
        command[command.index(flag) + 1] = str(path)
    command.extend(('-include-pch', str(pch)))
    original_application = Path(original[1]).read_text()
    program = ('#ifndef OBJC3_LOCKED_PACKAGE_PCH\n#error unavailable package PCH\n#endif\n' +
               original_application + '\nObjC3LockedPackageValue pch_type_probe = 42;\n')
    application.write_text(program)
    env = environment(sdk)
    rows = []

    def run(label, argv, diagnostic=None, source_line=None, *, clean_loader=False):
        argv = list(map(str, argv))
        log = output / (label + '.log')
        child_env = {key: value for key, value in env.items()
                     if not clean_loader or key != 'LD_LIBRARY_PATH'}
        with log.open('w') as stream:
            result = subprocess.run(argv, cwd=work, env=child_env, stdout=stream, stderr=subprocess.STDOUT)
        if diagnostic is None:
            result.check_returncode()
        else:
            text = log.read_text(errors='replace')
            require_diagnostic_exit(result.returncode, text, diagnostic)
            if source_line is not None and f'{source_line}:' not in text:
                raise ValueError('package rejection lost its exact source location: ' + label)
        rows.append({'name': label, 'argv': argv, 'exit_code': result.returncode, 'log_sha256': digest(log)})

    flags = ['--target=' + graph['target'], '-fobjc-version=3', '-fobjc-runtime=gnustep-2.2', '-fobjc-arc',
             *original[original.index('--') + 1:original.index('-MD')]]
    run('emit-pch', [sdk / 'bin/clang', '-x', 'objective-c++-header', *flags,
                     sources / 'pch/locked-consumer.h', '-o', pch])
    pch_sha256 = digest(pch)
    run('compile-with-pch', command)
    result = json.loads(native.read_bytes())
    visible = set(result.get('visible_modules', []))
    if (result.get('schema') != 'objc3c.dependency-record.v2' or result.get('target') != graph['target'] or
            visible != {'fixture.Leaf', 'fixture.Left', 'fixture.Top'} or
            set(result.get('dependency_order', [])) != set(LOCKED_DIAMOND) or
            any(row['fingerprint'] != graph['modules'][row['name']]['semantic_fingerprint'] or
                row['package'] != graph['modules'][row['name']]['package_identity'] for row in result['modules'])):
        raise ValueError('PCH client changed the native package locks or visibility')
    shutil.copyfile(native, output / 'native-dependencies.json')
    executable = work / 'application'
    run('link-with-pch', [sdk / 'bin/clang++', '--no-default-config', '--target=' + graph['target'],
        '-fuse-ld=lld', obj, *(build / 'modules' / name / 'module.o' for name in graph['order']),
        '-L' + str(sdk / 'lib'), *runtime_link_flags(sdk), '-Wl,-rpath,' + str(sdk / 'lib'), '-o', executable])
    run('execute-with-pch', [executable], clean_loader=True)
    original_digest = digest(obj)
    run('replay-with-pch', command)
    if (digest(obj) != original_digest or digest(pch) != pch_sha256 or
            json.loads(native.read_bytes()) != result):
        raise ValueError('locked package application did not reproduce its PCH and objects')

    changed_lock = list(command)
    changed_lock[changed_lock.index('--import-module') + 3] = 'stale-top-lock'
    import_line = next(line for line, text in enumerate(program.splitlines(), 1) if text == '@import fixture.Top;')
    run('reject-wrong-pch-lock', changed_lock, "source import resolution failed for 'fixture.Top'",
        f'{application}:{import_line}')
    application.write_text(program + 'int use_private_pch(void) { return @fixture.Right.right(); }\n')
    run('reject-private-pch-import', command, "refers to a module that is not imported",
        f'{application}:{len(program.splitlines()) + 1}')
    if digest(obj) != original_digest or json.loads(native.read_bytes()) != result:
        raise ValueError('rejected PCH import replaced verified native products')

    declaration = work / 'provider.mm'
    declaration.write_text('@module fixture.Leaf;\nint leaf(void) { return 40; }\n')
    syntax = [sdk / 'bin/clang', '-fsyntax-only', '-x', 'objective-c++', *flags, declaration]
    run('reject-unselected-module', syntax, "requires a selected package module", f'{declaration}:1')
    run('reject-mismatched-module', [*syntax, '-fmodule-name=fixture.Other'],
        "does not match the selected package module 'fixture.Other'", f'{declaration}:1')
    declaration.write_text('@module fixture.;\nint leaf(void) { return 40; }\n')
    run('reject-malformed-module', [*syntax, '-fmodule-name=fixture.Leaf'], 'expected identifier', f'{declaration}:1')
    return {'status': 'PASS', 'pch_sha256': pch_sha256, 'object_sha256': original_digest,
            'executable_sha256': digest(executable), 'commands': rows}


def frozen_package(sdk: Path, root: Path, sources: Path, build: Path) -> tuple[Path, Path, str]:
    published = packages.publish(sdk, build, root / 'publication')
    signature = published['content_sha256']
    archive = root / 'locked.zip'
    packages.export_archive(Path(published['package']), signature, archive)
    config = json.loads((sources / 'workspace.json').read_bytes())['application']
    client = root / 'source-free client'
    shutil.copytree(sources / config['root'], client)
    application = client / 'application.json'
    packages.write_json(application, {'schema': packages.CONSUMER,
        **{key: config[key] for key in ('source', *packages.MODE, 'dependencies')}})
    return archive, application, signature


def relocated_package(sdk: Path, output: Path, root: Path, sources: Path, frozen: tuple[Path, Path, str],
                      graph: dict) -> dict:
    archive, application, signature = frozen
    shutil.rmtree(sources)
    shutil.rmtree(root / 'publication')
    selected = [('fixture.Top', graph['modules']['fixture.Top']['package_identity'])]
    command = [sdk / 'bin/objc3c-package', 'inspect', '--package', archive, '--content-sha256', signature,
               '--module', *selected[0]]
    inspected = subprocess.check_output(command, cwd=root, env=environment(sdk))
    installed = packages.install(archive, signature, root / 'install')
    archive_sha256 = digest(archive)
    archive.unlink()
    relocated = root / 'relocated packages'
    (root / 'install').rename(relocated)
    package = relocated / Path(installed['package']).name
    command[3] = package
    if subprocess.check_output(command, cwd=root, env=environment(sdk)) != inspected:
        raise ValueError('inspection changed after removing the archive and relocating the installation')
    command[-1] = 'stale-top-lock'
    rejected = subprocess.run(command, cwd=root, env=environment(sdk), capture_output=True, text=True)
    require_diagnostic_exit(rejected.returncode, rejected.stderr, 'inspection module identity lock cannot be resolved')
    (output / 'inspect-rejection.log').write_text(rejected.stderr)
    (output / 'inspection.json').write_bytes(inspected)
    report = packages.consume(sdk, package, signature, application, root / 'consumer')
    if (report['modules'] != LOCKED_DIAMOND or report['provider_compilations'] != 0 or
            report['sdk_seal'] != graph['sdk_seal'] or report['package_content_sha256'] != signature):
        raise ValueError('relocated package replay did not use the exact inspected provider closure')
    write_json(output / 'consumer.json', report)
    return {'status': 'PASS', 'archive_sha256': archive_sha256, 'content_sha256': signature,
            'producer_sources_removed': True, 'executable_sha256': report['executable_sha256'],
            'inspection_sha256': digest(output / 'inspection.json'), 'provider_compilations': 0}


def verify_locked_transports(output: Path, *, seal: str, plan_sha256: str) -> dict:
    report = json.loads((output / 'qualification.json').read_bytes())
    plan = json.loads((output / 'plan.json').read_bytes())
    canonical = plan.pop('plan_sha256')
    if (report.get('status') != 'PASS' or report.get('mode') != list(LOCKED_TRANSPORT_MODE) or
            report.get('sdk_seal') != seal or report.get('workspace_plan_sha256') != plan_sha256 or
            plan.get('selected') != LOCKED_DIAMOND or canonical != plan_sha256 or
            hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(',', ':')).encode()).hexdigest() != canonical):
        raise ValueError('locked module transports differ from the verified workspace or SDK')
    pch = report['pch']
    commands = {row['name']: row for row in pch['commands']}
    positive = {'emit-pch', 'compile-with-pch', 'link-with-pch', 'execute-with-pch', 'replay-with-pch'}
    rejected = {'reject-wrong-pch-lock', 'reject-private-pch-import', 'reject-unselected-module',
                'reject-mismatched-module', 'reject-malformed-module'}
    if (pch.get('status') != 'PASS' or set(commands) != positive | rejected or len(pch['commands']) != len(commands) or
            any(commands[label]['exit_code'] != (1 if label in rejected else 0) or
                commands[label]['log_sha256'] != digest(output / 'pch' / (label + '.log')) for label in commands)):
        raise ValueError('locked module PCH execution or diagnostic evidence is incomplete')
    native = json.loads((output / 'pch/native-dependencies.json').read_bytes())
    if (native.get('schema') != 'objc3c.dependency-record.v2' or
            set(native.get('visible_modules', [])) != set(plan['application']['visible_imports']) or
            set(native.get('dependency_order', [])) != set(LOCKED_DIAMOND)):
        raise ValueError('locked module PCH evidence omitted the native visibility and dependency order')
    replay = report['relocation']
    consumer = json.loads((output / 'consumer.json').read_bytes())
    inspected = json.loads((output / 'inspection.json').read_bytes())
    if (replay.get('status') != 'PASS' or replay.get('producer_sources_removed') is not True or
            replay.get('provider_compilations') != 0 or consumer.get('provider_compilations') != 0 or
            consumer.get('status') != 'PASS' or consumer.get('sdk_seal') != seal or
            consumer.get('modules') != LOCKED_DIAMOND or inspected.get('sdk_seal') != seal or
            inspected.get('roots') != ['fixture.Top'] or
            [row['module']['canonical_name'] for row in inspected['modules']] != LOCKED_DIAMOND or
            inspected.get('content_sha256') != replay.get('content_sha256') or
            consumer.get('package_content_sha256') != replay.get('content_sha256') or
            consumer.get('executable_sha256') != replay.get('executable_sha256') or
            replay.get('inspection_sha256') != digest(output / 'inspection.json')):
        raise ValueError('locked module relocation evidence omitted its inspected provider closure')
    return report


def qualify_case(sdk: Path, output: Path, language: str, standard: str, ownership: str, optimization: str) -> tuple[list, list]:
    output.mkdir(parents=True, exist_ok=True)
    records, negatives = [], []
    with tempfile.TemporaryDirectory(prefix="objc3 packages 'outside checkout ") as temporary:
        root = Path(temporary).resolve()
        if any((parent / '.git').exists() for parent in (root, *root.parents)):
            raise ValueError('package qualification must run outside a checkout')
        sources = root / 'source graph'
        shutil.copytree(sdk / 'share/objc3c/examples/packages', sources)
        original = {str(path.relative_to(sources)): path.read_bytes()
                    for path in sources.rglob('*') if path.is_file()}
        suffix = {'objective-c': '.m', 'objective-c++': '.mm', 'c++': '.cpp'}[language]
        case_prefix = language + '-' + standard + '-' + ownership + '-' + optimization
        for manifest in sources.glob('*/package.json'):
            data = json.loads(manifest.read_text())
            original_source = manifest.parent / data['source']
            source = original_source.with_suffix(suffix)
            if source != original_source:
                original_source.rename(source)
            data.update(ownership=ownership, provider_ownership=ownership, language=language, standard=standard, source=source.name)
            manifest.write_text(json.dumps(data))
        workspace = sources / 'workspace.json'
        data = json.loads(workspace.read_text())
        original_source = sources / data['application']['root'] / data['application']['source']
        source = original_source.with_suffix(suffix)
        if source != original_source:
            original_source.rename(source)
        data['application'].update(ownership=ownership, language=language, standard=standard, source=source.name)
        workspace.write_text(json.dumps(data))
        build = sources / 'build' / case_prefix
        all_nodes = {'fixture.Leaf', 'fixture.Left', 'fixture.Right', 'fixture.Top', '@application'}

        def run(label, expected):
            log = output / f'{case_prefix}-{label}.log'
            with log.open('w') as stream:
                completed = subprocess.run([str(sdk / 'bin/objc3c-build'), '--workspace', str(sources / 'workspace.json'),
                    '--output-dir', str(build), '--optimization', optimization],
                    cwd=root, stdout=stream, stderr=subprocess.STDOUT, check=False)
            if completed.returncode:
                for failure_log in sorted([*build.rglob('compile.log'), *build.rglob('lookup.log')]):
                    destination = output / (case_prefix + '-' + label + '-' + failure_log.parent.name + '-' + failure_log.name + '.failure.log')
                    shutil.copyfile(failure_log, destination)
                raise ValueError(f'installed graph build failed; see {log}')
            report = json.loads((build / 'build-report.json').read_text())
            actual = {name for name, row in report['nodes'].items() if row['reused']}
            if actual != set(expected):
                raise ValueError(f'{optimization} {label}: reused {actual}; expected {set(expected)}')
            records.append({'language': language, 'standard': standard, 'ownership': ownership, 'optimization': optimization, 'case': label, 'reused': sorted(actual),
                'owned_transitive_record': language == 'objective-c++' and ownership == 'arc',
                'sdk_seal': report['sdk_seal'], 'installation': report['installation']['content_sha256']})
            shutil.copyfile(build / 'build-report.json', output / f'{case_prefix}-{label}.json')
            return report

        cold = run('cold', ())
        if language == 'c++':
            app_dependencies = set(dependencies(build / 'application/module.d', build))
            imported = {path for name in cold['modules']
                        for path in (build / 'modules' / name / (name + '.objc3i'),
                                     build / 'modules' / name / (name + '.objc3i.json'))}
            if not imported <= app_dependencies or any(not path.is_file() for path in app_dependencies):
                raise ValueError('C++ compilation depfile must bind the real source and sidecar of every admitted import')
        warm = run('warm', all_nodes)
        installation = cold['installation']
        expected_mode = {'language': language, 'standard': standard, 'ownership': ownership}
        if (installation['schema'] != 'objc3c.package-installation.v4' or
                installation['application_mode'] != expected_mode or
                any(any(package[key] != value for key, value in expected_mode.items())
                    for package in installation['packages'])):
            raise ValueError('package installation did not preserve its explicit language mode')
        if cold['installation'] != warm['installation']:
            raise ValueError('unchanged builds did not reproduce the package installation inventory')
        transport = None
        if (language, standard, ownership, optimization) == LOCKED_TRANSPORT_MODE:
            transport = output / (case_prefix + '-locked-transports')
            plan_bytes = subprocess.check_output([sdk / 'bin/objc3c-build', '--workspace', workspace, '--plan'],
                                                 cwd=root, env=environment(sdk))
            plan = json.loads(plan_bytes)
            if (plan['selected'] != LOCKED_DIAMOND or
                    plan['plan_sha256'] != cold['workspace_plan_sha256'] or
                    plan['plan_sha256'] != warm['workspace_plan_sha256']):
                raise ValueError('the installed builder ran a different workspace than --plan')
            transport.mkdir()
            (transport / 'plan.json').write_bytes(plan_bytes)
            pch = locked_pch(sdk, transport / 'pch', root, sources, build, warm)
            frozen = frozen_package(sdk, root, sources, build)
        leaf = sources / ('leaf/module' + suffix)
        stamp = leaf.stat()
        leaf.write_bytes(original['leaf/module.m'].replace(b'return 40;', b'volatile int value = 40; return value;'))
        os.utime(leaf, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        body = run('leaf-body-preserved-mtime', all_nodes - {'fixture.Leaf'})
        if cold['modules'] != body['modules']:
            raise ValueError('a private implementation edit changed module identities')
        header = sources / 'right/private.h'
        stamp = header.stat()
        header.write_bytes(original['right/private.h'] + b'\n// private implementation edit\n')
        os.utime(header, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        run('private-header-preserved-mtime', all_nodes - {'fixture.Right'})
        (build / 'modules/fixture.Left/module.o').write_bytes(b'damaged object')
        run('damaged-object', all_nodes - {'fixture.Left'})
        interface = build / 'modules/fixture.Leaf/fixture.Leaf.objc3i'
        interface.write_bytes(interface.read_bytes() + b'\n// damaged interface\n')
        run('damaged-interface', all_nodes - {'fixture.Leaf'})
        leaf.write_bytes(leaf.read_bytes() + b'\nint added_public_api(void) { return 0; }\n')
        changed = run('transitive-public-api', ())
        if changed['modules']['fixture.Leaf'] == cold['modules']['fixture.Leaf']:
            raise ValueError('a new public declaration did not change the module identity')
        # A manifest lock is resolved before executing any compiler command.
        manifest = sources / 'top/package.json'
        content = manifest.read_bytes()
        prior_report = (build / 'build-report.json').read_bytes()
        data = json.loads(content)
        data['dependencies'][0]['package'] = 'wrong-identity'
        manifest.write_text(json.dumps(data))
        command = [str(sdk / 'bin/objc3c-build'), '--workspace', str(sources / 'workspace.json'),
                   '--output-dir', str(build), '--optimization', optimization]
        rejected = subprocess.run(command, cwd=root, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors='replace')
        require_diagnostic_exit(rejected.returncode, rejected.stdout, 'package build failed:', 'identity lock')
        # Check the SDK command once for the PR's locked transport mode.
        if (language, standard, ownership, optimization) == LOCKED_TRANSPORT_MODE:
            check = subprocess.run([*command[:3], '--check-dependencies'], cwd=root, capture_output=True)
            if check.returncode != 1 or check.stderr:
                raise ValueError('installed dependency check did not return a structured lock error')
            report = json.loads(check.stdout)
            mismatch, = report['diagnostics']
            consumer, provider = mismatch['sites']
            if (report['status'] != 'FAIL' or mismatch['code'] != 'package-mismatch'
                    or consumer['location']['pointer'] != '/dependencies/0/package'
                    or consumer['location']['source_sha256'] != digest(manifest)
                    or provider['location']['pointer'] != '/package'
                    or provider['location']['source_sha256'] != digest(sources / 'left/package.json')):
                raise ValueError('dependency check lost the consumer lock or provider declaration')
            write_json(output / f'{case_prefix}-dependency-check.json', report)
        if (build / 'build-report.json').read_bytes() != prior_report:
            raise ValueError('wrong package lock did not reject before changing a prior build record')
        manifest.write_bytes(content)
        negatives.append({'language': language, 'standard': standard, 'ownership': ownership,
                          'optimization': optimization, 'case': 'package-lock',
                          'prior_record_preserved': True, 'exit_code': rejected.returncode,
                          'expected_exit_code': 1, 'expected_termination': 'wrapper-validation-exit'})
        if language != 'c++':
            valid_leaf = leaf.read_bytes()
            module_object = build / 'modules/fixture.Leaf/module.o'
            previous_object = hashlib.sha256(module_object.read_bytes()).hexdigest()
            declared = b'@module fixture.Leaf;'
            if declared not in valid_leaf:
                raise ValueError('package fixture omitted its native module declaration')
            leaf.write_bytes(valid_leaf.replace(declared, b'@module fixture.Unexpected;', 1))
            rejected = subprocess.run(command, cwd=root, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, errors='replace')
            leaf.write_bytes(valid_leaf)
            retained_log = output / f'{case_prefix}-module-declaration.log'
            shutil.copyfile(module_object.with_name('compile.log'), retained_log)
            diagnostic = "module declaration 'fixture.Unexpected' does not match the selected package module 'fixture.Leaf'"
            code = require_private_visibility_exit(
                rejected, module_object.with_name('compile-result.json'), retained_log, diagnostic)
            if diagnostic not in rejected.stdout or leaf.name + ':' not in rejected.stdout:
                raise ValueError('module identity error missing source location or explanation on the CLI')
            if (hashlib.sha256(module_object.read_bytes()).hexdigest() != previous_object or
                    (build / 'build-report.json').exists()):
                raise ValueError('module declaration mismatch replaced a previously admitted package')
            negatives.append({'language': language, 'standard': standard, 'ownership': ownership,
                'optimization': optimization, 'case': 'module-declaration-identity',
                'prior_object_preserved': True, 'failed_build_record_removed': True,
                'exit_code': rejected.returncode, 'compiler_exit_code': code,
                'expected_exit_code': 1, 'expected_termination': 'diagnostic-exit'})
        # Top re-exports Left -> Leaf, while its Right edge is private.
        # The cold application already used Leaf's transitive public type.
        app = sources / ('app/main' + suffix)
        app.write_bytes(original['app/main.m'].replace(b'@fixture.Top.answer()', b'@fixture.Right.right()') if language != 'c++' else original['app/main.m'].replace(b'answer() == 42', b'right() == 42'))
        obj = build / 'application/module.o'
        before = hashlib.sha256(obj.read_bytes()).hexdigest()
        rejected = subprocess.run(command, cwd=root, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors='replace')
        log = build / 'application/compile.log'
        retained_log = output / f'{case_prefix}-private-visibility.log'
        shutil.copyfile(log, retained_log)
        diagnostic = ("error: use of undeclared identifier 'right'" if language == 'c++' else
            "error: module-qualified name '@fixture.Right.right' refers to a module that is not imported")
        code = require_private_visibility_exit(rejected, build / 'application/compile-result.json', retained_log, diagnostic)
        if diagnostic not in rejected.stdout or app.name + ':' not in rejected.stdout:
            raise ValueError('private import error missing source location or explanation on the CLI')
        if (hashlib.sha256(obj.read_bytes()).hexdigest() != before or
                (build / 'build-report.json').exists()):
            raise ValueError('private transitive visibility did not reject with the object preserved')
        negatives.append({'language': language, 'standard': standard, 'ownership': ownership, 'optimization': optimization, 'case': 'private-transitive-visibility',
                          'prior_object_preserved': True, 'failed_build_record_removed': True,
                          'exit_code': rejected.returncode, 'compiler_exit_code': code,
                          'expected_exit_code': 1, 'expected_termination': 'diagnostic-exit'})
        if transport is not None:
            replay = relocated_package(sdk, transport, root, sources, frozen, warm)
            write_json(transport / 'qualification.json', {'status': 'PASS', 'mode': list(LOCKED_TRANSPORT_MODE),
                'sdk_seal': warm['sdk_seal'], 'workspace_plan_sha256': warm['workspace_plan_sha256'],
                'pch': pch, 'relocation': replay})
    return records, negatives


def qualify_applications(sdk: Path, output: Path) -> dict:
    """Check shared compilation, independent links and product switching on the native SDK."""
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="objc3 products 'outside checkout ") as temporary:
        root = Path(temporary)
        sources = root / 'sources'
        shutil.copytree(sdk / 'share/objc3c/examples/packages', sources)
        workspace = sources / 'workspace.json'
        data = json.loads(workspace.read_text())
        original = data.pop('application')
        applications = {}
        for side, value in (('Left', 41), ('Right', 42)):
            directory = sources / ('client-' + side)
            directory.mkdir()
            name = 'fixture.' + side
            (directory / 'main.m').write_text(
                f'@import {name};\nint main(void) {{ return @{name}.{side.lower()}() != {value}; }}\n')
            applications[side] = {**original, 'root': directory.name, 'source': 'main.m',
                                  'dependencies': [{'name': name, 'package': side.lower() + '-v1',
                                                    'visibility': 'private'}]}
        right = sources / 'client-Right'
        (right / 'main.m').write_text('int check(void); int main(void) { return check(); }\n')
        changed = right / 'check.m'
        changed.write_text('@import fixture.Right;\nint check(void) { return @fixture.Right.right() != 42; }\n')
        applications['Right'].update(implementation_sources=['check.m'], unit_imports={'main.m': []})
        implementation = '@unit:@application.Right:check.m'
        data['applications'] = applications
        data['libraries'] = [{'name': 'fixture.Top', 'package': 'top-v1'}]
        write_json(workspace, data)
        build = root / 'build'
        cold = build_graph(sdk, workspace, build, jobs=2)
        expected = {*LOCKED_DIAMOND, '@application.Left', '@application.Right', implementation}
        if cold['library_modules'] != {'fixture.Top': LOCKED_DIAMOND}:
            raise ValueError('mixed workspace library product lost its dependency closure')
        if set(cold['nodes']) != expected or set(cold['applications']) != set(applications):
            raise ValueError('named products did not share exactly one leaf provider')
        for side, product in cold['applications'].items():
            if (product['modules'] != ['fixture.Leaf', 'fixture.' + side] or not product['executed'] or
                    not Path(product['execution_log']).is_file()):
                raise ValueError('application link or execution inventory differs: ' + side)
        selected = build_graph(sdk, workspace, build, jobs=2, products=('Right',), execute=False)
        if (set(selected['nodes']) != {'fixture.Leaf', 'fixture.Right', '@application.Right', implementation} or
                not all(node['reused'] for node in selected['nodes'].values()) or
                selected['applications']['Right']['executed'] or
                (build / 'applications/Right/execution.log').exists()):
            raise ValueError('selected build ran a product or lost warm compilation reuse')
        changed.write_text(changed.read_text().replace('return @fixture.Right.right() != 42;',
                                                       'volatile int value = @fixture.Right.right(); return value != 42;'))
        warm = build_graph(sdk, workspace, build, jobs=2)
        rebuilt = sorted(name for name, node in warm['nodes'].items()
                         if not node.get('primary_reused', node['reused']))
        if rebuilt != [implementation] or warm['nodes']['@application.Right']['combined']['reused']:
            raise ValueError('a local application edit invalidated sibling products or providers')
        published = packages.publish(sdk, build, root / 'published', libraries=True)
        if published['libraries']['fixture.Top']['modules'] != LOCKED_DIAMOND:
            raise ValueError('mixed library publication differs from its declared closure')
        suite = sources / 'tests.json'
        write_json(suite, {'schema': 'objc3c.workspace-tests.v1', 'cases': {
            name: {'product': name, 'args': [], 'stdin': '', 'stdout': '', 'stderr': '', 'exit': 0,
                   'weight': 4 if name == 'Right' else 1}
            for name in applications}})
        affected = plan_tests(workspace, suite, paths=['client-Right/check.m'])
        shared = plan_tests(workspace, suite, modules=['fixture.Leaf'])
        if affected['cases'] != ['Right'] or shared['cases'] != ['Left', 'Right']:
            raise ValueError('test planning lost application or shared module dependencies')
        workers = []
        for row in suite_matrix(workspace, suite, 2)['include']:
            run = build_graph(sdk, workspace, build, jobs=2, test_suite=suite,
                              test_shard=(row['index'], row['count']))
            if (list(run['applications']) != row['products'] or 'libraries' in run or
                    not all(node['reused'] for node in run['nodes'].values())):
                raise ValueError('sharded tests compiled an unrelated product or lost warm reuse')
            directory = output / ('worker-' + str(row['index']))
            directory.mkdir(exist_ok=True)
            for name in ('tests.json', 'tests.xml'):
                shutil.copyfile(build / name, directory / name)
            for case in row['cases']:
                (directory / 'tests').mkdir(exist_ok=True)
                for stream in ('stdout', 'stderr'):
                    path = Path('tests') / (case + '.' + stream)
                    shutil.copyfile(build / path, directory / path)
            workers.append(directory)
        selected_tests = check_reports(workspace, suite, workers[:1], 'O2', affected['cases'])
        write_json(output / 'affected.json', selected_tests)
        verified = check_reports(workspace, suite, workers, 'O2')
        write_json(output / 'verified.json', verified)
        for phase, report in [('cold', cold), ('selected', selected), ('edited', warm)]:
            write_json(output / (phase + '.json'), report)
        return {'status': 'PASS', 'recompiled': rebuilt, 'selected_without_execution': 'Right',
                'library_modules': cold['library_modules'], 'tests': verified,
                'link_orders': {name: row['modules'] for name, row in warm['applications'].items()}}


def qualify_parallel(sdk: Path, output: Path) -> dict:
    """Run the installed diamond with two workers and compare its retained products."""
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="objc3 parallel graph 'outside checkout ") as temporary:
        root = Path(temporary)
        sources, build = root / 'sources', root / 'build'
        shutil.copytree(sdk / 'share/objc3c/examples/packages', sources)
        report_path = build / 'build-report.json'
        installation_path = build / 'package-installation.json'

        def invoke(label, jobs):
            command = [str(sdk / 'bin/objc3c-build'), '--workspace', str(sources / 'workspace.json'),
                       '--output-dir', str(build), '--optimization', 'O2', '--jobs', str(jobs), '--explain']
            result = subprocess.run(command, cwd=root, capture_output=True, text=True, errors='replace')
            (output / f'{label}.log').write_text(result.stdout + result.stderr)
            return result

        def run(label, jobs=2):
            process = invoke(label, jobs)
            process.check_returncode()
            shutil.copyfile(report_path, output / f'{label}.json')
            report = json.loads(report_path.read_text())
            diagnostic_path = build / 'build-diagnostics.json'
            diagnostics = json.loads(diagnostic_path.read_bytes())
            if (report['diagnostic_report']['sha256'] != digest(diagnostic_path)
                    or not diagnostics['compile_success'] or diagnostics['without_diagnostics']
                    or set(diagnostics['units']) != set(report['nodes'])
                    or any(row['reused'] != report['nodes'][name]['reused']
                           for name, row in diagnostics['units'].items())):
                raise ValueError(f'{label}: native diagnostics do not describe the current compilation')
            timing = report['timing']
            if (json.loads(process.stdout)['timing'] != timing or timing['phases']['validate'] < 0
                    or timing['critical_path_seconds'] > timing['worker_seconds']
                    or timing['critical_path'] not in [
                        ['fixture.Leaf', branch, 'fixture.Top', '@application']
                        for branch in ('fixture.Left', 'fixture.Right')]):
                raise ValueError(f'{label}: installed builder reported an inconsistent compilation path')
            if (report['jobs'] != jobs or report['order'] != LOCKED_DIAMOND or
                    set(report['nodes']) != {*LOCKED_DIAMOND, '@application'}):
                raise ValueError(f'{label}: installed builder lost its worker budget or canonical node order')
            return report

        def products(report):
            return (report['order'], report['installation'], report['executable_sha256'],
                    report['workspace_plan_sha256'],
                    {name: node['outputs'] for name, node in report['nodes'].items()})

        serial = run('serial-cold', jobs=1)
        report_path.unlink()
        parallel = run('parallel-cold')
        if any(node['reused'] for node in parallel['nodes'].values()) or products(serial) != products(parallel):
            raise ValueError('serial and parallel cold builds produced different artifacts or link order')
        warm = run('parallel-warm')
        if not all(node['reused'] for node in warm['nodes'].values()) or products(warm) != products(parallel):
            raise ValueError('parallel warm build did not reuse and reproduce the cold artifacts')

        leaf = sources / 'leaf/module.m'
        leaf.write_bytes(leaf.read_bytes() + b'\n// implementation-only input change\n')
        edited = run('parallel-edited')
        if {name for name, node in edited['nodes'].items() if not node['reused']} != {'fixture.Leaf'}:
            raise ValueError('parallel build invalidated an importer after a private leaf edit')

        right = sources / 'right/module.m'
        valid_source = right.read_bytes()
        broken = '/* 🍐 */ int injected_failure = 1'
        right.write_bytes(valid_source + b'\n' + broken.encode() + b'\n')
        provider = build / 'modules/fixture.Right'
        blocked_paths = [build / 'modules/fixture.Top/lookup.log', build / 'application/lookup.log',
                         build / 'application.bin']
        for path in blocked_paths:
            os.utime(path, ns=(0, 0))
        failure = invoke('parallel-failure', jobs=2)
        log = output / 'parallel-provider-failure.log'
        shutil.copyfile(provider / 'compile.log', log)
        require_diagnostic_exit(failure.returncode, failure.stdout + failure.stderr, 'package build failed:')
        outcome = json.loads((provider / 'compile-result.json').read_text())
        require_diagnostic_exit(outcome['exit_code'], log.read_text(errors='replace'), "expected ';'")
        preview = [str(sdk / 'bin/objc3c-build'), '--workspace', str(sources / 'workspace.json'),
                   '--preview-fixes', str(build)]
        def fixes():
            return json.loads(subprocess.check_output(preview, cwd=root))

        failed = json.loads((build / 'build-diagnostics.json').read_bytes())
        actions = fixes()['actions']
        expected = {'line': valid_source.count(b'\n') + 1, 'character': len(broken.encode('utf-16-le')) // 2}
        if (failed['compile_success'] or not {'fixture.Top', '@application'} <= set(failed['without_diagnostics'])
                or len(actions) != 1 or actions[0]['unit'] != 'fixture.Right'
                or actions[0]['source_sha256'] != {right.as_uri(): digest(right)}
                or actions[0]['edit']['changes'] != {right.as_uri(): [
                    {'range': {'start': expected, 'end': expected}, 'newText': ';'}]}):
            raise ValueError('failed workspace compiler did not retain the exact physical repair')
        def export(option):
            return json.loads(subprocess.check_output([*preview[:-2], option, str(build)], cwd=root))

        editor = export('--editor-diagnostics')
        sarif = export('--sarif')
        repairs = [row for row in sarif['runs'][0]['results'] if row.get('fixes')]
        if (len(editor['codeActions']) != 1 or editor['codeActions'][0]['edit'] != actions[0]['edit']
                or len(repairs) != 1 or repairs[0]['level'] != 'error'):
            raise ValueError('workspace diagnostic exports lost the compiler repair')
        change = repairs[0]['fixes'][0]['artifactChanges'][0]
        replacement = change['replacements'][0]
        if (change['artifactLocation']['uri'] != right.relative_to(sources).as_posix()
                or replacement['insertedContent']['text'] != ';'
                or replacement['deletedRegion']['startColumn'] != expected['character'] + 1):
            raise ValueError('SARIF repair does not match the provider and UTF-16 insertion point')
        write_json(output / 'parallel-failure.sarif', sarif)
        write_json(output / 'parallel-repair.json', actions)
        patch_command = [*preview[:-2], '--fix-patch', str(build)]
        patch = subprocess.check_output(patch_command, cwd=root)
        if (not patch.startswith(b'diff --git a/right/module.m b/right/module.m\n')
                or not patch.endswith(f'-{broken}\n+{broken};\n'.encode())
                or patch != subprocess.check_output([*patch_command, '--fix-only', 'fixture.Right',
                                                      str(actions[0]['index'])], cwd=root)
                or right.read_bytes() != valid_source + b'\n' + broken.encode() + b'\n'):
            raise ValueError('compiler patch did not preserve the physical provider repair')
        (output / 'parallel-repair.patch').write_bytes(patch)
        if report_path.exists() or installation_path.exists() or any(path.stat().st_mtime_ns for path in blocked_paths):
            raise ValueError('a failed ready provider allowed dependent work, linking or a successful build record')
        retained = next(row['artifacts'] for row in edited['installation']['packages']
                        if row['module']['canonical_name'] == 'fixture.Right')
        for name, expected_digest in retained.items():
            if hashlib.sha256((build / name).read_bytes()).hexdigest() != expected_digest:
                raise ValueError('a rejected provider replaced a previously verified product')

        right.write_bytes(valid_source)
        stale_patch = subprocess.run(patch_command, cwd=root, capture_output=True)
        if stale_patch.returncode != 1 or stale_patch.stdout or b'unavailable compiler fixes' not in stale_patch.stderr:
            raise ValueError('stale workspace repair did not reject the entire patch')
        stale = fixes()
        if stale['actions'] or not any(item['unit'] == 'fixture.Right' for item in stale['skipped']):
            raise ValueError('stale compiler edit survived a source change')
        if export('--editor-diagnostics')['codeActions'] or any(
                row.get('fixes') for row in export('--sarif')['runs'][0]['results']):
            raise ValueError('diagnostic export retained a stale repair')
        retry = run('parallel-retry')
        cleared = export('--editor-diagnostics')
        if not any(row['uri'] == right.as_uri() and not row['diagnostics'] for row in cleared['publishDiagnostics']):
            raise ValueError('successful retry did not clear the corrected provider diagnostics')
        if any(node['reused'] for node in retry['nodes'].values()) or products(retry) != products(edited):
            raise ValueError('retry after provider failure did not reproduce the verified products')
        return {'status': 'PASS', 'jobs': 2, 'serial_parallel_parity': True,
                'warm_reuse': True, 'input_invalidation': ['fixture.Leaf'],
                'blocked_dependents_and_link': True, 'verified_retry': True}


def qualify(sdk: Path, output: Path, jobs: int = 1) -> dict:
    from concurrent.futures import ThreadPoolExecutor

    if jobs not in range(1, 5):
        raise ValueError('qualification jobs must be between 1 and 4')
    sdk, output = sdk.resolve(), output.resolve()
    if output == sdk or sdk in output.parents or output in sdk.parents:
        raise ValueError('qualification output must be disjoint from the SDK')
    output.mkdir(parents=True, exist_ok=True)
    receipt_path = output / 'qualification.json'
    receipt_path.unlink(missing_ok=True)
    modes = [('objective-c', 'c17', ownership) for ownership in ('arc', 'mrc')]
    modes += [('objective-c++', standard, ownership)
              for standard in ('c++20', 'c++23') for ownership in ('arc', 'mrc')]
    modes += [('c++', standard, 'none') for standard in ('c++20', 'c++23')]
    cases = [(*mode, optimization) for mode in modes for optimization in ('O0', 'O2')]
    records, negatives, failures = [], [], []
    parallel = None
    # Each case has its own temporary source tree and log prefix. Joining the
    # executor preserves evidence from other cases when any one case fails.
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        futures = [executor.submit(copy_context().run, qualify_case, sdk, output, *case) for case in cases]
        for case, future in zip(cases, futures):
            try:
                built, rejected = future.result()
                records.extend(built)
                negatives.extend(rejected)
            except Exception as error:
                failures.append({'mode': case, 'error': str(error)})
    # The diamond uses two workers after the mode pool has joined so it stays
    # inside the compiler-process budget reserved by SDK packaging.
    if jobs >= 2 and not failures:
        try:
            parallel = qualify_parallel(sdk, output / 'parallel-diamond')
            parallel['applications'] = qualify_applications(sdk, output / 'parallel-applications')
        except Exception as error:
            failures.append({'mode': ['parallel-diamond'], 'error': str(error)})
    if failures:
        receipt_path.write_text(json.dumps({'schema': 'objc3c.source-graph-qualification.v4',
            'status': 'FAIL', 'failures': failures, 'builds': records, 'rejections': negatives}, indent=2) + '\n')
        details = '; '.join('/'.join(row['mode']) + ': ' + row['error'] for row in failures)
        raise ValueError(f'installed graph qualification failed: {details}; see {receipt_path}')
    if not (len(records) == 112 and len(negatives) == 44):
        raise ValueError('qualify_source_graph: required semantic check failed: len(records) == 112 and len(negatives) == 44')
    result = {'schema': 'objc3c.source-graph-qualification.v4', 'status': 'PASS',
              'outside_checkout': True, 'paths_with_spaces_and_quotes': True,
              'builds': records, 'rejections': negatives}
    transport = output / ('-'.join(LOCKED_TRANSPORT_MODE) + '-locked-transports')
    cold = json.loads((output / ('-'.join(LOCKED_TRANSPORT_MODE) + '-cold.json')).read_bytes())
    result['locked_transports'] = verify_locked_transports(transport, seal=cold['sdk_seal'],
                                                           plan_sha256=cold['workspace_plan_sha256'])
    if parallel is not None:
        result['parallel_diamond'] = parallel
    (output / 'qualification.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk-root', type=Path)
    parser.add_argument('--jobs', type=int, choices=range(1, 5), default=2)
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    sdk = (args.sdk_root or Path(__file__).resolve().parents[3]).resolve()
    report = qualify(sdk, args.output_dir.resolve(), args.jobs)
    print(json.dumps({'status': report['status'], 'builds': len(report['builds']),
                      'rejections': len(report['rejections'])}))


if __name__ == '__main__':
    main()
