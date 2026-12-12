"""Execute the installed native Objective-C 3.0 standard-library contracts."""
from __future__ import annotations

import argparse
import hashlib
import itertools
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
else:
    sys.dont_write_bytecode = True
    import binary_packages as packages
    from diagnostic_termination import require_diagnostic_exit
    from sdk_example import environment


STDLIB_SOURCES = ('provider.h', 'provider.m', 'client.m', 'factory-contract.m',
                  'system-contract.m', 'frequencies.objc3')


def check_frequencies(executable, output, env, commands):
    # Exercise a stable tie across several storage chunks and index resizes.
    labels = [f'item-{i}' for i in range(129)]
    repeated = labels[::3]
    singles = [label for i, label in enumerate(labels) if i % 3]
    ranked = ''.join(f'2\t{x}\n' for x in repeated) + ''.join(f'1\t{x}\n' for x in singles)
    cases = (
        ('empty', [], b'', b''),
        ('tie', ['茶', 'café', '🍐', 'café', '茶', '🍐', '茶'],
         '3\t茶\n2\tcafé\n2\t🍐\n'.encode(), b''),
        ('exact', ['é', 'e\u0301', '', 'e\u0301', ''],
         '2\te\u0301\n2\t\n1\té\n'.encode(), b''),
        ('chunks', labels + repeated[::-1], ranked.encode(), b''),
        ('invalid', [b'valid', b'\xc3'], b'', b'cannot read argument 2 as UTF-8 text\n'),
    )
    for name, arguments, stdout, stderr in cases:
        label = 'frequencies-' + name
        result = subprocess.run([executable, *arguments], cwd=executable.parent, env=env,
                                capture_output=True)
        log = output / (label + '.log')
        log.write_bytes(result.stdout + result.stderr)
        expected = 1 if stderr else 0
        commands.append({'name': label, 'exit_code': result.returncode,
                         'expected_exit_code': expected,
                         'expected_termination': 'input-error' if stderr else 'success',
                         'stdout_sha256': hashlib.sha256(result.stdout).hexdigest(),
                         'stderr_sha256': hashlib.sha256(result.stderr).hexdigest(),
                         'log_sha256': packages.digest(log)})
        if (result.returncode, result.stdout, result.stderr) != (expected, stdout, stderr):
            raise ValueError(f'frequency example failed: {name}; see {log}')
    return {'executions': len(cases), 'executable_sha256': packages.digest(executable)}


def qualify(sdk: Path, output: Path, *, include_root: Path | None = None,
            fixture: Path | None = None, compiler: Path | None = None,
            runtime_library: Path | None = None) -> dict:
    sdk, output = sdk.resolve(strict=True), output.resolve()
    packages.disjoint(output, sdk)
    output.mkdir(parents=True, exist_ok=True)
    receipt = output / 'qualification.json'
    receipt.unlink(missing_ok=True)
    manifest = json.loads((sdk / 'objc3-sdk.json').read_text())
    development = any(x is not None for x in (include_root, fixture, compiler, runtime_library))
    include_root = include_root or sdk / 'include'
    fixture = fixture or sdk / 'share/objc3c/examples/stdlib'
    compiler = compiler or sdk / 'bin/clang'
    runtime_library = runtime_library or sdk / 'lib/libobjc3_runtime_services.a'
    env = environment(sdk)
    cases, system_cases, commands = [], [], []

    def inputs():
        return {
            'compiler_sha256': packages.digest(compiler.resolve()),
            'runtime_library_sha256': packages.digest(runtime_library),
            'source_hashes': {name: packages.digest(fixture / name)
                              for name in STDLIB_SOURCES},
            'include_hashes': {path.relative_to(include_root).as_posix(): packages.digest(path)
                              for directory in ('objc3', 'objc3c/runtime')
                              for path in sorted((include_root / directory).rglob('*'))
                              if path.is_file()}}


    def run(label, argv, root, *, failure=None):
        log = output / (label + '.log')
        with log.open('w') as stream:
            result = subprocess.run(list(map(str, argv)), cwd=root, env=env,
                                    stdout=stream, stderr=subprocess.STDOUT)
        commands.append({'name': label, 'exit_code': result.returncode,
                         'expected_exit_code': 1 if failure is not None else 0,
                         'expected_termination': 'diagnostic-exit' if failure is not None else 'success',
                         'log_sha256': packages.digest(log)})
        if failure is None and result.returncode != 0:
            raise ValueError('standard library failed: ' + label)
        if failure is not None:
            try:
                require_diagnostic_exit(result.returncode, log.read_text(errors='replace'), failure)
            except ValueError as error:
                raise ValueError(f'standard library rejection failed: {label}; see {log}; {error}') from error

    try:
        initial_inputs = inputs()
        with tempfile.TemporaryDirectory(prefix="objc3 stdlib 'external ") as temporary:
            root = Path(temporary)
            includes = ['-I' + str(include_root.resolve())]
            if include_root.resolve() != sdk / 'include':
                # Import only the host runtime headers. Adding the complete SDK
                # here exposes a second objc3 module map alongside the checkout.
                host = root / 'host'
                host.mkdir()
                (host / 'objc').symlink_to(sdk / 'include/objc', target_is_directory=True)
                includes.append('-I' + str(host))
            modes = [('objective-c', 'c17'), ('objective-c++', 'c++20'),
                     ('objective-c++', 'c++23')]
            # Exercise C/C++ ABI crossings and independently selected ownership.
            pairs = [(modes[0], modes[0]), (modes[0], modes[1]),
                     (modes[1], modes[0]), (modes[1], modes[1]),
                     (modes[2], modes[2])]
            for (provider, consumer), po, co, opt in itertools.product(
                    pairs, ('arc', 'mrc'), ('arc', 'mrc'), ('O0', 'O2')):
                label = '-'.join((provider[1], po, consumer[1], co, opt))
                for name in ('provider.h', 'provider.m', 'client.m'):
                    shutil.copyfile(fixture / name, root / name)
                common = ['--no-default-config', '-fobjc-version=3',
                          '-fobjc-runtime=gnustep-2.2', '-fblocks', '-fmodules',
                          '-fmodules-cache-path=' + str(root / 'modules'),
                          *includes,
                          '-Wall', '-Wextra', '-Werror', '-Wno-missing-field-initializers',
                          '-g', '-UNDEBUG', '-' + opt]
                for part, mode, ownership in [('provider', provider, po), ('client', consumer, co)]:
                    run(label + '-' + part, [compiler, *common, '-x', mode[0],
                        '-std=' + mode[1], '-fobjc-arc' if ownership == 'arc' else '-fno-objc-arc',
                        '-c', root / (part + '.m'), '-o', root / (part + '.o')], root)
                    # The consumer cannot see or recompile the implementation.
                    (root / (part + '.m')).unlink()
                executable = root / 'client'
                run(label + '-link', [sdk / 'bin/clang++', '--no-default-config', '-fuse-ld=lld',
                    root / 'provider.o', root / 'client.o', runtime_library,
                    '-pthread', '-L' + str(sdk / 'lib'), '-lobjc',
                    '-Wl,-rpath,' + str(sdk / 'lib'),
                    '-Wl,-z,dead-reloc-in-nonalloc=.debug_addr=0xffffffffffffffff',
                    '-Wl,-z,dead-reloc-in-nonalloc=.debug_info=0xffffffffffffffff',
                    '-o', executable], root)
                run(label + '-execute', [executable], root)
                cases.append({'provider_standard': provider[1], 'consumer_standard': consumer[1],
                    'provider_ownership': po, 'consumer_ownership': co, 'optimization': opt,
                    'provider_source_removed': True,
                    'executable_sha256': packages.digest(executable)})
            if not development:
                # Exercise the installed product launcher with its own SDK
                # discovery and link defaults, without explicit include paths.
                for name in ('provider.h', 'provider.m', 'client.m'):
                    shutil.copyfile(fixture / name, root / name)
                launcher = sdk / 'bin/objc3c'
                run('launcher-provider', [launcher, root / 'provider.m', '-fmodules',
                    '-fmodules-cache-path=' + str(root / 'launcher-modules'),
                    '-std=c17', '-O2', '-c', '-o', root / 'provider.o'], root)
                (root / 'provider.m').unlink()
                run('launcher-consumer', [launcher, root / 'client.m', '-fmodules',
                    '-fmodules-cache-path=' + str(root / 'launcher-modules'),
                    '-std=c17', '-O2', root / 'provider.o', runtime_library,
                    '-lstdc++', '-pthread', '-o', root / 'launcher-client'], root)
                run('launcher-execute', [root / 'launcher-client'], root)
            # Run the standalone example without the fixture's umbrella imports.
            sample = root / 'frequencies.objc3'
            shutil.copyfile(fixture / sample.name, sample)
            frequency_cli = root / 'frequencies'
            module_args = ['-fmodules', '-fmodules-cache-path=' + str(root / 'modules'),
                           '-O2', '-Wall', '-Wextra', '-Werror']
            if development:
                obj = root / 'frequencies.o'
                run('frequencies-compile', [compiler, '--no-default-config', '-x', 'objective-c',
                    '-std=c17', '-fobjc-version=3', '-fobjc-runtime=gnustep-2.2', '-fobjc-arc',
                    '-fblocks', *includes, *module_args, '-c', sample, '-o', obj], root)
                run('frequencies-link', [sdk / 'bin/clang++', '--no-default-config', '-fuse-ld=lld',
                    obj, runtime_library, '-pthread', '-L' + str(sdk / 'lib'), '-lobjc',
                    '-Wl,-rpath,' + str(sdk / 'lib'), '-o', frequency_cli], root)
            else:
                run('frequencies-launcher', [launcher, sample, *module_args, runtime_library,
                    '-lstdc++', '-pthread', '-o', frequency_cli], root)
            frequency_report = check_frequencies(frequency_cli, output, env, commands)

            # Check Error-constrained factories in every strict profile without
            # inferring whole-profile conformance from these focused contracts.
            shutil.copyfile(fixture / 'factory-contract.m', root / 'factory-contract.m')
            for (language, standard), ownership, profile in itertools.product(
                    modes, ('arc', 'mrc'), ('strict', 'strict-concurrency', 'strict-system')):
                label = '-'.join(('factory', standard, ownership, profile))
                object_file = root / 'factory-contract.o'
                arguments = [compiler, *common, '-x', language, '-std=' + standard,
                             '-fobjc-arc' if ownership == 'arc' else '-fno-objc-arc',
                             '-fobjc3-profile=' + profile,
                             '-c' if ownership == 'arc' else '-fsyntax-only',
                             root / 'factory-contract.m', '-o', object_file]
                # MRC managed carrier code generation is deliberately gated.
                # Its factory constraints remain independently checkable in
                # Sema; ARC additionally exercises the qualified object ABI.
                run(label + '-accepted', arguments, root)
                object_file.unlink(missing_ok=True)
                run(label + '-rejected', [*arguments, '-DINVALID_ERROR_FACTORY=1'], root,
                    failure="must conform to Objective-C protocol 'Error'")
                if object_file.exists():
                    raise ValueError('invalid Error factory emitted an object: ' + label)
            # This module is only imported under Strict System. Its resource
            # primitives need no new runtime ABI, and ARC/MRC must both work.
            shutil.copyfile(fixture / 'system-contract.m', root / 'system-contract.m')
            for (language, standard), ownership, opt in itertools.product(
                    modes, ('arc', 'mrc'), ('O0', 'O2')):
                label = '-'.join(('system', standard, ownership, opt))
                arguments = [compiler, *common, '-x', language, '-std=' + standard,
                             '-fobjc-arc' if ownership == 'arc' else '-fno-objc-arc',
                             '-fobjc3-profile=strict-system', '-fexceptions',
                             '-fobjc-exceptions', '-' + opt]
                obj, executable = root / 'system.o', root / 'system'
                run(label + '-compile', [*arguments, '-c', root / 'system-contract.m',
                                         '-o', obj], root)
                run(label + '-link', [sdk / 'bin/clang++', '--no-default-config',
                    '-fuse-ld=lld', obj, '-L' + str(sdk / 'lib'), '-lobjc',
                    '-Wl,-rpath,' + str(sdk / 'lib'), '-o', executable], root)
                run(label + '-execute', [executable], root)
                system_cases.append({'standard': standard, 'ownership': ownership,
                    'optimization': opt, 'executable_sha256': packages.digest(executable)})
                if opt == 'O2':
                    for macro, message in (
                            ('INVALID_SYSTEM_LEAK', 'may leave its scope without cleanup'),
                            ('INVALID_SYSTEM_MOVE', 'may have been moved or discarded'),
                            ('INVALID_SYSTEM_FAMILY', 'not associated with its type contract or family')):
                        rejected = root / 'system-rejected.o'
                        run(label + '-' + macro.lower(), [*arguments, '-D' + macro + '=1',
                            '-c', root / 'system-contract.m', '-o', rejected], root,
                            failure=message)
                        if rejected.exists():
                            raise ValueError('invalid system contract emitted an object: ' + label)
            invalid = root / 'invalid.m'
            invalid.write_text('@import objc3.system;\n')
            for profile in ('compatibility', 'strict', 'strict-concurrency'):
                run('system-profile-' + profile, [compiler, *common,
                    '-x', 'objective-c', '-std=c17', '-fobjc3-profile=' + profile,
                    '-fsyntax-only', invalid], root,
                    failure="requires feature 'objc3_strict_system'")
            invalid.write_text('@import objc3.core;\n')
            run('major-version-mismatch', [compiler, *common, '-x', 'objective-c',
                '-std=c17', '-DOBJC3_STDLIB_REQUIRED_MAJOR=99', '-fsyntax-only', invalid],
                root, failure='incompatible Objective-C 3.0 standard-library major version')
            run('wrong-language-mode', [compiler, '--no-default-config', '-x', 'objective-c',
                '-fmodules', '-fobjc-runtime=gnustep-2.2', '-fblocks',
                *includes,
                '-fmodules-cache-path=' + str(root / 'wrong-mode-modules'),
                '-fsyntax-only', invalid], root,
                failure='requires Objective-C 3.0 language mode')
        if inputs() != initial_inputs:
            raise ValueError('standard-library inputs changed during qualification')
        report = {'schema': 'objc3c.stdlib-qualification.v1', 'status': 'PASS',
            'sdk_seal': manifest['seal_sha256'],
            'runtime_binding': 'development-overlay' if development else 'sealed-sdk',
            **initial_inputs,
            'executions': len(cases), 'frequency_example': frequency_report,
            'strict_factory_configurations': 18,
            'strict_factory_codegen_configurations': 9,
            'strict_factory_sema_configurations': 9,
            'strict_factory_rejections': 18, 'profile_conformance_claimed': False,
            'cases': cases, 'system_executions': len(system_cases),
            'system_cases': system_cases, 'commands': commands}
    except Exception as error:
        packages.write_json(receipt, {'schema': 'objc3c.stdlib-qualification.v1', 'status': 'FAIL',
            'sdk_seal': manifest['seal_sha256'], 'cases': cases, 'system_cases': system_cases,
            'commands': commands, 'error': str(error)})
        raise
    packages.write_json(receipt, report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk-root', type=Path)
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args(argv)
    report = qualify(args.sdk_root or Path(__file__).resolve().parents[3], args.output_dir)
    print(json.dumps({'status': report['status'], 'executions': report['executions'],
                      'system_executions': report['system_executions'],
                      'commands': len(report['commands'])}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
