"""Compile and run the reviewed ARC consumer from a relocated Darwin SDK."""
from __future__ import annotations

from pathlib import Path
import os
import re

from .darwin_bootstrap import verify_macho
from .package import _file_hash
from .sdk_example import dependencies


SCHEMA = 'objc3c.experimental-darwin-sdk-arc.v1'
ARCXX_CONSUMER = 'arc_unwind.mm'
ARCXX_PROVIDER = 'arc_unwind_provider.m'
ARCXX_HEADER = 'arc_unwind_provider.h'
ARCXX_HELPER = 'arc_unwind_boundary.cpp'
ARCXX_SOURCES = (ARCXX_CONSUMER, ARCXX_PROVIDER, ARCXX_HEADER, ARCXX_HELPER)
SOURCES = ('arc.m', 'arc_threads.c', *ARCXX_SOURCES)
DIRECTORY = 'Fresh ARC consumer'
WITNESS = 'owned Objective-C 3 Darwin ARC: PASS'
ARCXX_WITNESS = 'owned Objective-C++ Darwin ARC and C++ unwinding: PASS'
ARCXX_BOUNDARY = 'libarc-unwind-boundary.dylib'
LIBCXX = '/usr/lib/libc++.1.dylib'
ARCXX_IMPORTS = {
    '___gxx_personality_v0', '_darwin_cpp_boundary', '_darwin_cpp_invoke',
    '_objc3_darwin_arc_release_v1', '_objc3_darwin_arc_retain_block_v1',
    '_objc3_darwin_arc_destroy_weak_v1', '_objc3_darwin_arc_pool_pop_v1',
}
REQUIRED_IMPORTS = {'objc3_darwin_allocate_v1', 'objc3_darwin_arc_release_v1',
                    'objc3_darwin_arc_load_weak_retained_v1', 'objc3_darwin_arc_pool_push_v1'}


def traced_library_paths(transcript: str, name: str) -> list[Path]:
    paths = []
    for line in transcript.splitlines():
        entry = re.fullmatch(r'dyld\[\d+\]:\s+(?:<[^>]+>\s+)?(/.+)', line)
        if entry and Path(entry[1]).name == name:
            paths.append(Path(entry[1]))
    return paths


def recorded_library(transcript: str, library: Path) -> bool:
    """Check a retained dyld trace whose paths belong to a different host."""
    paths = [Path(os.path.normpath(path)) for path in traced_library_paths(transcript, library.name)]
    accepted = {library}
    if str(library).startswith(('/private/var/', '/private/tmp/')):
        accepted.add(Path(str(library).removeprefix('/private')))
    return len(paths) == 1 and paths[0] in accepted


def loaded_library(transcript: str, library: Path, description: str) -> str:
    paths = [path.resolve(strict=True) for path in traced_library_paths(transcript, library.name)]
    if paths != [library.resolve(strict=True)]:
        raise ValueError('Darwin executable did not load the exact ' + description)
    return str(paths[0])


def loaded_runtime(transcript: str, runtime: Path) -> str:
    return loaded_library(transcript, runtime, 'installed Objective-C 3 runtime')


def qualify_consumer(prefix: Path, manifest: dict, host: dict, output: Path, commands: list) -> dict:
    from .darwin_sdk import API_HEADER, DEMO, DRIVER, LIBRARY, RUNTIME_FLAG, SYSTEM, TARGET
    from .darwin_sdk import _checked_file, _deployment, _load_paths, _rpaths, _run

    output.mkdir()
    resource = manifest['resource_dir']
    builtin = f'{resource}/lib/darwin/libclang_rt.osx.a'
    relative = [*(f'{DEMO}/{name}' for name in SOURCES), DRIVER, API_HEADER, 'bin/clang',
                'bin/llvm-dwarfdump', f'{resource}/include/stddef.h', builtin, f'lib/{LIBRARY}.dylib']
    inputs = {name: manifest['files'][name]['sha256'] for name in relative}
    installed = {name: _checked_file(prefix / name, signature, prefix) for name, signature in inputs.items()}
    clang = installed['bin/clang']
    runtime = installed[f'lib/{LIBRARY}.dylib']
    sdk = Path(host['sdk_path']).resolve(strict=True)
    defaults = [clang, '--no-default-config', '--target=' + TARGET, '-isysroot', sdk,
                '-resource-dir', prefix / resource]

    def native(*args, **kwargs):
        return _run(*args, cwd=output, commands=commands, **kwargs)

    builtins = Path(native(*defaults, '-print-file-name=libclang_rt.osx.a'))
    if not builtins.is_absolute() or builtins.resolve(strict=True) != installed[builtin]:
        raise ValueError('installed Clang selected different Darwin compiler builtins')
    flags = ['-std=c17', '-Wall', '-Wextra', '-Werror', '-O2', '-g']
    arc, threads, binary = (output / name for name in ('arc.o', 'arc-threads.o', 'arc'))
    native(*defaults, *flags, '-fobjc-version=3', RUNTIME_FLAG, '-fobjc-arc',
           '-c', installed[f'{DEMO}/arc.m'], '-o', arc)
    depfile = output / 'arc-threads.d'
    native(*defaults, *flags, '-MD', '-MF', depfile, '-c', installed[f'{DEMO}/arc_threads.c'], '-o', threads)
    includes = set(dependencies(depfile, output))
    stddef = installed[f'{resource}/include/stddef.h']
    pthread = (sdk / 'usr/include/pthread.h').resolve(strict=True)
    if not {stddef, pthread} <= includes:
        raise ValueError('ARC thread witness did not read the packaged Clang and pinned Apple SDK headers')
    rpath = '@loader_path/' + os.path.relpath(runtime.parent, output)
    native(*defaults, '--ld-path=' + host['tools']['ld']['path'], arc, threads, runtime,
           '-Wl,-rpath,' + rpath, '-o', binary)

    artifacts = {path.name: verify_macho(path, 'object') for path in (arc, threads)}
    native(installed['bin/llvm-dwarfdump'], '--verify', arc)
    imports = sorted({name.removeprefix('_') for name in native('/usr/bin/nm', '-u', '-j', binary).splitlines()})
    if (not REQUIRED_IMPORTS <= set(imports) or
            any(name.startswith(('objc_', '__objc_', '_Block_', '_NSConcrete')) for name in imports)):
        raise ValueError('installed ARC executable has inconsistent owned runtime imports')
    otool = host['tools']['otool']['path']
    executable = verify_macho(binary, 'executable')
    executable.update(imports=imports,
        load_paths=_load_paths(otool, binary, [SYSTEM, '@rpath/' + runtime.name], commands),
        rpaths=_rpaths(otool, binary, [rpath], commands),
        deployment=_deployment(otool, binary, commands, sdk_version=host['sdk_version']))
    artifacts[binary.name] = executable
    if native(binary, trace_libraries=True) != WITNESS:
        raise ValueError('installed Darwin ARC lifetime witness failed')
    loaded = loaded_runtime(commands[-1]['stderr'], runtime)
    cpp = qualify_cpp_unwinding(host, output, commands, defaults, runtime, installed)
    return {'schema': SCHEMA, 'status': 'PASS', 'support_truth': False, 'optimization': 'O2',
            'seal_sha256': manifest['seal_sha256'], 'inputs': inputs, 'artifacts': artifacts, 'objcxx': cpp,
            'thread_dependencies': {'sha256': _file_hash(depfile), 'stddef': str(stddef), 'pthread': str(pthread)},
            'loaded_runtime': {'path': loaded, 'sha256': inputs[f'lib/{LIBRARY}.dylib']}}


def qualify_cpp_unwinding(host, output, commands, defaults, runtime, installed):
    from .darwin_sdk import DEMO, DRIVER, SYSTEM, _load_paths, _run

    def native(*args, **kwargs):
        return _run(*args, cwd=output, commands=commands, **kwargs)

    developer = Path(host['developer_dir']).resolve(strict=True)
    sdk = Path(host['sdk_path']).resolve(strict=True)
    cxx = host['libcxx']
    config = (developer / cxx['config_relative']).resolve(strict=True)
    stub = (sdk / 'usr/lib/libc++.tbd').resolve(strict=True)
    if (not config.is_relative_to(developer) or not stub.is_relative_to(sdk) or
            _file_hash(config) != cxx['config_sha256'] or _file_hash(stub) != cxx['stub_sha256']):
        raise ValueError('Darwin Objective-C++ requires the admitted Xcode libc++')
    headers = config.parent
    stdexcept = (headers / 'stdexcept').resolve(strict=True)
    cxx_flags = ['--driver-mode=g++', '-std=c++20', '-stdlib=libc++', '-nostdinc++',
                 '-isystem', headers, '-fexceptions', '-fcxx-exceptions',
                 '-Wall', '-Wextra', '-Werror']

    def check_dependencies(depfile, *required):
        if not {config, stdexcept, *required} <= set(dependencies(depfile, output)):
            raise ValueError('Darwin C++ unwind compilation omitted sealed sources or pinned libc++ headers')
        return {'path': str(depfile), 'sha256': _file_hash(depfile)}

    driver = installed[DRIVER]
    helper = output / ARCXX_BOUNDARY
    helper_source = installed[f'{DEMO}/{ARCXX_HELPER}']
    helper_depfile = output / 'arc-unwind-boundary.d'
    native(*defaults, *cxx_flags, '-O2', '-MD', '-MF', helper_depfile,
           '--ld-path=' + host['tools']['ld']['path'], '-dynamiclib',
           helper_source, '-Wl,-install_name,@rpath/' + helper.name, '-o', helper)
    otool = host['tools']['otool']['path']
    helper_artifact = verify_macho(helper, 'dynamic_library')
    helper_artifact['load_paths'] = _load_paths(otool, helper, ['@rpath/' + helper.name, SYSTEM, LIBCXX], commands)
    helper_artifact['dependencies'] = check_dependencies(helper_depfile, helper_source)
    source = installed[f'{DEMO}/{ARCXX_CONSUMER}']
    provider = installed[f'{DEMO}/{ARCXX_PROVIDER}']
    header = installed[f'{DEMO}/{ARCXX_HEADER}']
    args = [driver, *cxx_flags, '-fobjc-arc', '-fobjc-arc-exceptions',
            '-fblocks', '-fno-objc-exceptions']
    negative = [arg for arg in args if arg != '-fno-objc-exceptions']
    native(*negative, '-fobjc-exceptions', '-fsyntax-only', source,
           rejects=('experimental Darwin ARC', '-fobjc-exceptions'))
    artifacts = {}
    for optimization in ('O0', 'O2'):
        provider_obj = output / ('arc-unwind-provider-' + optimization + '.o')
        native(driver, '-std=c17', '-fno-objc-arc', '-fno-objc-exceptions',
               '-Wall', '-Wextra', '-Werror', '-' + optimization,
               '-c', provider, '-o', provider_obj)
        obj = output / ('arc-unwind-' + optimization + '.o')
        depfile = output / ('arc-unwind-' + optimization + '.d')
        binary = output / ('arc-unwind-' + optimization)
        native(*args, '-' + optimization, '-MD', '-MF', depfile, '-c', source, '-o', obj)
        source_inputs = check_dependencies(depfile, source, header)
        native(driver, '--driver-mode=g++', '-stdlib=libc++', obj, provider_obj,
               helper, '-Wl,-rpath,@loader_path', '-o', binary)
        linked = verify_macho(binary, 'executable')
        paths = _load_paths(otool, binary,
                            [SYSTEM, LIBCXX, '@rpath/' + runtime.name, '@rpath/' + helper.name], commands)
        imports = set(native('/usr/bin/nm', '-u', '-j', binary).splitlines())
        if not ARCXX_IMPORTS <= imports or any(name.lstrip('_').startswith(
                ('objc_', 'gnustep_objcxx_personality')) for name in imports):
            raise ValueError('Darwin Objective-C++ witness has inconsistent C++ or owned ARC imports')
        if native(binary, trace_libraries=True) != ARCXX_WITNESS:
            raise ValueError('installed Darwin Objective-C++ cleanup failed across the C++ library boundary')
        transcript = commands[-1]['stderr']
        artifacts[optimization] = {
            'object': verify_macho(obj, 'object'), 'provider': verify_macho(provider_obj, 'object'),
            'executable': linked, 'dependencies': source_inputs, 'imports': sorted(imports),
            'load_paths': paths, 'loaded_runtime': loaded_runtime(transcript, runtime),
            'loaded_helper': loaded_library(transcript, helper, 'built C++ boundary dylib'),
        }
    return {'status': 'PASS', 'standard': 'c++20', 'provider_standard': 'c17',
            'provider_ownership': 'mrc', 'libcxx': cxx, 'helper': helper_artifact,
            'configurations': artifacts}
