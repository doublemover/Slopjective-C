"""Ship and exercise the Darwin value-only task service archive."""
from __future__ import annotations

from pathlib import Path
import re
import shutil
import tempfile

from .darwin_bootstrap import ROOT, verify_macho
from .package import _file_hash
from .sdk_example import dependencies

KEY = 'task_services'
SCHEMA = 'objc3c.experimental-darwin-task-services.v1'
QUALIFICATION_SCHEMA = 'objc3c.experimental-darwin-task-services-qualification.v2'
ABI = 4
DIRECTORY = 'Installed task services'
LIBRARY = 'lib/libobjc3darwin_tasks.a'
HEADER = 'include/objc3_runtime_services.h'
EXAMPLE = 'share/objc3c/examples/task-services/example.c'
WITNESS = ('Darwin nested task cancellation and group quiescence: PASS\n'
           'Darwin task executor release and drain: PASS\n'
           'owned Objective-C 3 Darwin task services: PASS')
SOURCE = ROOT / 'tests/clang_foundation/darwin_task_services/example.c'
NATIVE = ROOT / 'native/objc3c/src'
PUBLIC_HEADER = NATIVE / 'runtime/public/objc3_runtime_services.h'
INPUTS = {name + '.o': NATIVE / 'runtime/concurrency' / (name + '.cpp')
          for name in ('service_executor', 'service_task', 'service_async_join',
                       'service_group', 'service_actor', 'service_public')}
INPUTS['error_service.o'] = NATIVE / 'runtime/services/error_service.cpp'
REQUIRED_LINK_MEMBERS = {'service_executor.o', 'service_task.o', 'service_group.o', 'service_public.o'}
STATIC_INPUTS = (EXAMPLE, HEADER, LIBRARY, 'bin/objc3c', 'bin/clang')
DEPENDENCY_FILE = 'example.d'
LINK_MAP = 'example.map'


def manifest_files(data: dict) -> set[str]:
    payload = data[KEY]
    files = {LIBRARY, HEADER, EXAMPLE}
    sources = {path.relative_to(ROOT).as_posix() for path in (*INPUTS.values(), SOURCE, PUBLIC_HEADER)}
    if (not isinstance(payload, dict) or set(payload) != {'schema', 'abi', 'inputs', 'objects', 'files'} or
            payload['schema'] != SCHEMA or payload['abi'] != ABI or
            any(not isinstance(payload[table], dict) for table in ('inputs', 'objects', 'files')) or
            payload['files'].keys() != files or payload['objects'].keys() != INPUTS.keys() or
            any(not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest)
                for table in ('inputs', 'objects', 'files') for digest in payload[table].values()) or
            not sources <= payload['inputs'].keys() or
            any(payload['inputs'][source.relative_to(ROOT).as_posix()] != payload['files'][destination]
                for destination, source in ((HEADER, PUBLIC_HEADER), (EXAMPLE, SOURCE))) or
            any(data['files'].get(path, {}).get('sha256') != digest for path, digest in payload['files'].items())):
        raise ValueError('Darwin task service inventory differs from the sealed payload')
    return files


def validate_archive(prefix, data, commands):
    from .darwin_sdk import _archive_objects, _run

    _archive_objects(prefix / LIBRARY, INPUTS)
    with tempfile.TemporaryDirectory(prefix='objc3-task-members-') as scratch:
        _run(prefix / 'bin/llvm-ar', 'x', prefix / LIBRARY, *INPUTS, cwd=scratch, commands=commands)
        actual = {name: verify_macho(Path(scratch) / name, 'object')['sha256'] for name in INPUTS}
    if actual != data[KEY]['objects']:
        raise ValueError('Darwin task service archive members differ from the qualified products')


def toolchain(host, commands):
    from .darwin_sdk import _run

    apple = Path(_run('/usr/bin/xcrun', '--sdk', 'macosx', '--find', 'clang++', commands=commands)).resolve(strict=True)
    if not apple.is_relative_to(Path(host['developer_dir'])):
        raise ValueError('Darwin task services require the admitted Xcode C++ compiler')
    return driver_args(host, apple)


def stage_payload(prefix, host, commands):
    from .darwin_sdk import _run

    compiler = toolchain(host, commands)
    tracked = {SOURCE, PUBLIC_HEADER}
    with tempfile.TemporaryDirectory(prefix='objc3-task-objects-') as scratch:
        build = Path(scratch)
        for name, path in INPUTS.items():
            depfile = build / (name + '.d')
            _run(*compiler, '-std=c++20', '-O2', '-DOBJC3_VALUE_ONLY_SERVICE_RUNTIME',
                 '-I', NATIVE, '-MMD', '-MF', depfile,
                 '-c', path, '-o', build / name, commands=commands)
            tracked.update(dependency for dependency in dependencies(depfile, build) if dependency.is_relative_to(NATIVE))
        objects = {name: verify_macho(build / name, 'object')['sha256'] for name in INPUTS}
        _run(prefix / 'bin/llvm-ar', '--format=darwin', 'rcs', prefix / LIBRARY,
             *(build / name for name in INPUTS), commands=commands)
    for path, source in ((HEADER, PUBLIC_HEADER), (EXAMPLE, SOURCE)):
        target = prefix / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    return {'schema': SCHEMA, 'abi': ABI, 'objects': objects,
            'inputs': {path.relative_to(ROOT).as_posix(): _file_hash(path) for path in sorted(tracked)},
            'files': {name: _file_hash(prefix / name) for name in (LIBRARY, HEADER, EXAMPLE)}}


def linked_members(link_map: Path, archive: Path, obj: Path) -> list[str]:
    """Read the linker-selected objects for the exact installed static archive."""
    objects = re.findall(r'^\[\s*\d+\]\s+(.+)$', link_map.read_text(), re.MULTILINE)
    prefix = str(archive) + '('
    members = [item[len(prefix):-1] for item in objects if item.startswith(prefix) and item.endswith(')')]
    if (objects.count(str(obj)) != 1 or len(members) != len(set(members)) or
            not REQUIRED_LINK_MEMBERS <= set(members) <= INPUTS.keys()):
        raise ValueError('Darwin task link map lacks the installed archive and C object')
    return members


def compile_args(prefix: Path, source: Path, obj: Path, depfile: Path) -> list[str]:
    return list(map(str, [prefix / 'bin/objc3c', '-std=c17', '-O2', '-I', prefix / 'include',
                          '-MMD', '-MF', depfile, '-c', source, '-o', obj]))


def driver_args(host: dict, driver: Path) -> list:
    from .darwin_sdk import TARGET

    # Xcode's clang++ can resolve to clang. Object-only links still need the
    # C++ driver to add the runtime used by the task-service archive.
    return [driver, '--driver-mode=g++', '--no-default-config', '--target=' + TARGET, '-isysroot', host['sdk_path']]


def link_args(host: dict, driver: Path, obj: Path, archive: Path, executable: Path, link_map: Path) -> list[str]:
    return list(map(str, [*driver_args(host, driver), '--ld-path=' + host['tools']['ld']['path'],
                          obj, archive, '-Xlinker', '-map', '-Xlinker', link_map, '-o', executable]))


def qualify_consumer(prefix, data, host, output, commands):
    from .darwin_sdk import SYSTEM, _deployment, _load_paths, _rpaths, _run

    output.mkdir()
    source = output / 'example.c'
    shutil.copyfile(prefix / EXAMPLE, source)
    depfile, link_map = output / DEPENDENCY_FILE, output / LINK_MAP
    obj, executable = output / 'example.o', output / 'example'
    archive = prefix / LIBRARY
    inputs = {name: data['files'][name]['sha256'] for name in STATIC_INPUTS}
    _run(*compile_args(prefix, source, obj, depfile), commands=commands)
    if not {source, prefix / HEADER} <= set(dependencies(depfile, output, preserve_spelling=True)):
        raise ValueError('Darwin task witness did not compile the installed service header')
    compiler, *_ = toolchain(host, commands)
    _run(*link_args(host, compiler, obj, archive, executable, link_map), commands=commands)
    members = linked_members(link_map, archive, obj)
    retained_archive = output / archive.name
    shutil.copyfile(archive, retained_archive)
    if _file_hash(retained_archive) != inputs[LIBRARY] or _file_hash(source) != inputs[EXAMPLE]:
        raise ValueError('Darwin task witness inputs differ from the installed SDK')
    otool = host['tools']['otool']['path']
    paths = _load_paths(otool, executable, [SYSTEM, '/usr/lib/libc++.1.dylib'], commands)
    rpaths = _rpaths(otool, executable, [], commands)
    if _run(executable, commands=commands) != WITNESS or commands[-1]['stderr']:
        raise ValueError('installed Darwin task services did not complete the C witness')
    return {'schema': QUALIFICATION_SCHEMA, 'abi': ABI, 'status': 'PASS',
            'inputs': inputs, 'seal_sha256': data['seal_sha256'], 'linker_driver': str(compiler),
            'depfile_sha256': _file_hash(depfile), 'link_map_sha256': _file_hash(link_map),
            'linked_archive': {'path': str(archive), 'sha256': inputs[LIBRARY], 'members': members},
            'object': verify_macho(obj, 'object'), 'executable': verify_macho(executable, 'executable'),
            'load_paths': paths, 'rpaths': rpaths,
            'deployment': _deployment(otool, executable, commands, sdk_version=host['sdk_version'])}


def verify_retained(path: Path, manifest: dict, packed: dict, qualified: dict) -> None:
    from .darwin_evidence import retained, require_macho
    from .darwin_sdk import DEPLOYMENT_TARGET, SYSTEM, _archive_objects

    tasks, report = manifest[KEY], qualified[KEY]
    installed = qualified['installation']
    manifest_files(manifest)
    inputs = {name: manifest['files'][name]['sha256'] for name in STATIC_INPUTS}
    if (tasks != installed[KEY] or tasks != packed[KEY] or report['inputs'] != inputs or
            report['seal_sha256'] != installed['seal_sha256'] or report['abi'] != ABI or
            report['schema'] != QUALIFICATION_SCHEMA or report['status'] != 'PASS' or
            any(not Path(name).is_relative_to('native/objc3c/src') and
                name != SOURCE.relative_to(ROOT).as_posix() for name in tasks['inputs']) or
            any(_file_hash(ROOT / name) != signature for name, signature in tasks['inputs'].items())):
        raise ValueError('Darwin task service evidence differs from the sealed C runtime')

    host = installed['host']
    prefix = Path(installed['prefix'])
    if not prefix.is_absolute() or prefix.name != 'Relocated Objective-C 3 SDK':
        raise ValueError('Darwin task service evidence lacks its relocated SDK prefix')
    directory = Path('qualification') / DIRECTORY
    project = prefix.parent / DIRECTORY
    source, obj, executable = (project / name for name in ('example.c', 'example.o', 'example'))
    require_macho(path, directory / obj.name, report['object'], 'object')
    require_macho(path, directory / executable.name, report['executable'], 'executable')
    depfile, link_map = (retained(path, directory / name) for name in (DEPENDENCY_FILE, LINK_MAP))
    archive = prefix / LIBRARY
    archive_copy = retained(path, directory / archive.name)
    _archive_objects(archive_copy, INPUTS)
    if (report['object']['path'] != str(obj) or report['executable']['path'] != str(executable) or
            _file_hash(retained(path, directory / source.name)) != inputs[EXAMPLE] or
            _file_hash(archive_copy) != inputs[LIBRARY] or _file_hash(depfile) != report['depfile_sha256'] or
            _file_hash(link_map) != report['link_map_sha256'] or
            not {source, prefix / HEADER} <= set(dependencies(depfile, project, preserve_spelling=True)) or
            report['linked_archive'] != {'path': str(archive), 'sha256': inputs[LIBRARY],
                                         'members': linked_members(link_map, archive, obj)}):
        raise ValueError('Darwin archived task witness differs from the installed build inputs')

    deployment = report['deployment']
    driver = Path(report['linker_driver'])
    if (not driver.is_relative_to(host['developer_dir']) or report['rpaths'] or
            sorted(report['load_paths']) != sorted([SYSTEM, '/usr/lib/libc++.1.dylib']) or
            deployment.get('platform') not in ('macos', 'MACOS', '1') or
            deployment.get('minos') not in (DEPLOYMENT_TARGET, DEPLOYMENT_TARGET + '.0') or
            deployment.get('sdk') not in (host['sdk_version'], host['sdk_version'] + '.0')):
        raise ValueError('Darwin task witness differs from the admitted Apple link environment')

    otool = host['tools']['otool']['path']
    required = (compile_args(prefix, source, obj, project / DEPENDENCY_FILE),
                link_args(host, driver, obj, archive, executable, project / LINK_MAP),
                [otool, '-L', str(executable)], [otool, '-l', str(executable)])
    commands = qualified['commands']
    if (not all(any(row['argv'] == argv and row['exit_status'] == 0 for row in commands) for argv in required) or
            not any(row['argv'] == [str(executable)] and row['exit_status'] == 0 and
                    not row['stderr'] and row['stdout'].strip() == WITNESS for row in commands)):
        raise ValueError('Darwin task services omitted the installed C compile, link, inspection or execution')
