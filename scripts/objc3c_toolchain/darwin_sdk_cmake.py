"""Build, install and run a mixed C and Objective-C application from the Darwin SDK."""
from __future__ import annotations

import json
from pathlib import Path
import shlex
import shutil

from .darwin_bootstrap import ROOT, verify_macho
from .darwin_sdk_arc import loaded_runtime, recorded_library
from .package import _file_hash


TOOLCHAIN = 'share/objc3c/cmake/ObjC3DarwinToolchain.cmake'
EXAMPLE = 'share/objc3c/examples/cmake'
EXAMPLE_FILES = ('CMakeLists.txt', 'main.m', 'value.c')
PAYLOAD = {
    TOOLCHAIN: ROOT / 'native/objc3c/cmake/ObjC3DarwinToolchain.cmake',
    **{f'{EXAMPLE}/{name}': ROOT / 'tests/clang_foundation/darwin_cmake' / name for name in EXAMPLE_FILES},
}
DIRECTORY = 'Standalone CMake project'
EXECUTABLE = 'objc3-sample'
APP = 'Relocated application/bin/' + EXECUTABLE
WITNESS = 'relocated Objective-C 3 CMake application: PASS'


def compile_inventory(database: Path, source: Path, build: Path, driver: Path) -> dict[str, str]:
    objects = {}
    for row in json.loads(database.read_text()):
        argv = shlex.split(row['command'])
        unit = Path(row['file'])
        obj = (build / row['output']).relative_to(build)
        if (unit.parent != source or unit.name not in ('main.m', 'value.c') or unit.name in objects or
                Path(row['directory']) != build or not argv or Path(argv[0]) != driver or
                not {'-c', '-std=c17', str(unit)} <= set(argv) or '..' in obj.parts):
            raise ValueError('CMake application did not compile the expected SDK translation units')
        objects[unit.name] = obj.as_posix()
    if set(objects) != {'main.m', 'value.c'} or len(set(objects.values())) != 2:
        raise ValueError('CMake application omitted a distinct C or Objective-C object')
    return objects


def used_driver_link(transcript: str, driver: Path, objects: dict[str, str]) -> bool:
    for line in transcript.splitlines():
        if str(driver) in line:
            argv = shlex.split(line)
            if str(driver) in argv and set(objects.values()) <= set(argv) and '-o' in argv:
                if argv[argv.index('-o') + 1:argv.index('-o') + 2] == [EXECUTABLE]:
                    return True
    return False


def qualify(prefix: Path, manifest: dict, host: dict, output: Path, commands: list) -> dict:
    from .darwin_sdk import DRIVER, LIBRARY, SYSTEM, _checked_file, _load_paths, _rpaths, _run

    tools = {}
    for name in ('cmake', 'ninja'):
        executable = shutil.which(name)
        if not executable:
            raise ValueError('Darwin SDK qualification needs ' + name)
        tools[name] = Path(executable).resolve(strict=True)
    cmake = tools['cmake']
    runtime = prefix / 'lib' / (LIBRARY + '.dylib')
    driver = prefix / DRIVER
    inputs = {name: manifest['files'][name]['sha256']
              for name in (*PAYLOAD, DRIVER, str(runtime.relative_to(prefix)))}
    for name, signature in inputs.items():
        _checked_file(prefix / name, signature, prefix)

    output.mkdir()
    source, build, install = (output / name for name in ('Source project', 'Build tree', 'Staged app'))
    source.mkdir()
    for name in EXAMPLE_FILES:
        shutil.copyfile(prefix / EXAMPLE / name, source / name)

    def native(*args, **kwargs):
        return _run(*args, cwd=output, commands=commands, **kwargs)

    configure = [cmake, '-S', source, '-B', build, '-G', 'Ninja',
                 '-DCMAKE_MAKE_PROGRAM=' + str(tools['ninja']),
                 '-DCMAKE_TOOLCHAIN_FILE=' + str(prefix / TOOLCHAIN),
                 '-DCMAKE_INSTALL_PREFIX=' + str(install), '-DCMAKE_BUILD_TYPE=Release',
                 '-DCMAKE_EXPORT_COMPILE_COMMANDS=ON']
    native(*configure)
    transcript = native(cmake, '--build', build, '--verbose')
    database = output / 'compile_commands.json'
    shutil.copyfile(build / database.name, database)
    objects = compile_inventory(database, source, build, driver)
    if not used_driver_link(transcript, driver, objects):
        raise ValueError('CMake did not link both application objects through the installed driver')
    for unit, obj in objects.items():
        shutil.copyfile(build / obj, output / (unit + '.o'))
    linked = verify_macho(build / EXECUTABLE, 'executable')
    native(cmake, '--install', build)
    install_manifest = output / 'install_manifest.txt'
    shutil.copyfile(build / install_manifest.name, install_manifest)
    if install_manifest.read_text().splitlines() != [str(install / 'bin' / EXECUTABLE)]:
        raise ValueError('CMake installed an unexpected application inventory')
    install.rename(output / 'Relocated application')
    shutil.rmtree(build)
    shutil.rmtree(source)
    binary = output / APP
    artifact = verify_macho(binary, 'executable')
    if artifact['sha256'] != linked['sha256']:
        raise ValueError('CMake changed the linked executable during installation')
    otool = host['tools']['otool']['path']
    artifact['load_paths'] = _load_paths(otool, binary, [SYSTEM, '@rpath/' + runtime.name], commands)
    artifact['rpaths'] = _rpaths(otool, binary, [str(runtime.parent)], commands)
    if native(binary, trace_libraries=True) != WITNESS:
        raise ValueError('installed Darwin CMake application failed')
    loaded = loaded_runtime(commands[-1]['stderr'], runtime)
    return {
        'status': 'PASS', 'inputs': inputs, 'command_tools': {key: str(path) for key, path in tools.items()},
        'configure': list(map(str, configure)), 'objects': {
            unit: verify_macho(output / (unit + '.o'), 'object') for unit in objects},
        'executable': artifact, 'loaded_runtime': loaded,
        'compile_database_sha256': _file_hash(database), 'install_manifest_sha256': _file_hash(install_manifest),
    }


def verify_retained(root: Path, manifest: dict, qualified: dict) -> None:
    from .darwin_evidence import require_macho, retained
    from .darwin_sdk import DRIVER, LIBRARY, SYSTEM

    report = qualified['cmake_project']
    prefix = Path(qualified['installation']['prefix'])
    runtime = prefix / 'lib' / (LIBRARY + '.dylib')
    binary = Path(report['executable']['path'])
    output = binary.parents[2]
    build = output / 'Build tree'
    directory = 'qualification/' + DIRECTORY + '/'
    database = retained(root, directory + 'compile_commands.json')
    install_manifest = retained(root, directory + 'install_manifest.txt')
    cmake = report['command_tools']['cmake']
    commands = qualified['commands']
    expected_inputs = {name: manifest['files'][name]['sha256']
                       for name in (*PAYLOAD, DRIVER, str(runtime.relative_to(prefix)))}
    if (report['status'] != 'PASS' or report['inputs'] != expected_inputs or binary != output / APP or
            report['compile_database_sha256'] != _file_hash(database) or
            report['install_manifest_sha256'] != _file_hash(install_manifest) or
            install_manifest.read_text().splitlines() != [str(output / 'Staged app/bin' / EXECUTABLE)] or
            set(report['executable']['load_paths']) != {SYSTEM, '@rpath/' + runtime.name} or
            report['executable']['rpaths'] != [str(runtime.parent)] or report['loaded_runtime'] != str(runtime)):
        raise ValueError('Darwin CMake application evidence differs from the sealed inputs or installed executable')
    objects = compile_inventory(database, output / 'Source project', build, prefix / DRIVER)
    require_macho(root, directory + APP, report['executable'], 'executable')
    for unit in objects:
        require_macho(root, directory + unit + '.o', report['objects'][unit], 'object')
    configure = report['configure']
    if (not configure or configure[0] != cmake or '-DCMAKE_TOOLCHAIN_FILE=' + str(prefix / TOOLCHAIN) not in configure or
            not any(row['argv'] == configure and row['exit_status'] == 0 for row in commands) or
            not any(row['argv'] == [cmake, '--build', str(build), '--verbose'] and row['exit_status'] == 0 and
                    used_driver_link(row['stdout'], prefix / DRIVER, objects) for row in commands) or
            not any(row['argv'] == [cmake, '--install', str(build)] and row['exit_status'] == 0 for row in commands) or
            not any(row['argv'] == [str(binary)] and row['exit_status'] == 0 and
                    row.get('dyld_print_libraries') is True and row['stdout'].strip() == WITNESS and
                    recorded_library(row['stderr'], runtime) for row in commands)):
        raise ValueError('Darwin CMake application omitted installed-driver build, install or native execution')
