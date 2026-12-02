"""Transport and qualify one existing native instrumented runtime profile."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import zipfile

from .binary_packages import check_hash, content_hash, disjoint, lock, unique_json_object
from .compiler_instrumentation import archive_members, elf_gnu_build_id, loaded_graph
from .install_sdk import admit_host_abi
from .linux_host import native_linux_host, native_loader, native_target, require_elf
from .package import verify_sdk
from .qualify_structured_sanitizers import SERVICE_ROUTES
from .runtime_instrumentation import _require_unchanged
from .sanitizer_policy import require_clean_diagnostic, strict_environment
from .sdk_example import digest, write_json

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = 'objc3c.linux-developer-runtime-bundle.v1'
MANIFEST = 'runtime-bundle.json'
ARCHIVE = 'lib/libobjc3_runtime_services.a'
SYMBOLIZER = 'bin/llvm-symbolizer'
PROFILE = 'evidence/runtime-profile.json'
GNUSTEP = 'evidence/gnustep-build.json'
MODES = ('address,undefined', 'thread')
OPTIMIZATIONS = ('O0', 'O1', 'O2')
WITNESSES = {'witness/client.c': 'bundle_client.c', 'witness/services.mm': 'services.mm'}


def _read(data):
    return json.loads(data, object_pairs_hook=unique_json_object)


def _sdk_inputs(sdk, expected=None):
    identity = verify_sdk(sdk, expected)
    if identity['target'] != native_target():
        raise ValueError('developer runtime requires the native Linux SDK target')
    admit_host_abi(identity)
    tools = {}
    for name in ('clang', 'clang++', 'ld.lld'):
        path = (sdk / 'bin' / name).resolve(strict=True)
        require_elf(path)
        tools[name] = digest(path)
    return {'seal_sha256': identity['seal_sha256'], 'tools': tools}


def _flags(resource: Path, mode: str) -> list[str]:
    return ['--no-default-config', '--target='+native_target(), '-resource-dir', str(resource),
            '-fsanitize='+mode, '-fno-sanitize-recover=undefined', '-fno-omit-frame-pointer']


def _compiler_rt(sdk: Path, resource: Path, mode: str, environment: dict) -> set[str]:
    command = [sdk / 'bin/clang++', *_flags(resource, mode),
               '--ld-path='+str(sdk / 'bin/ld.lld'), '-###', '-x', 'c++', '/dev/null']
    result = subprocess.run(command, env=environment, capture_output=True, text=True, check=True)
    link = [shlex.split(line) for line in result.stderr.splitlines() if line.lstrip().startswith('"')]
    linker = sdk / 'bin/ld.lld'
    if not link or Path(link[-1][0]).resolve(strict=True) != linker.resolve(strict=True):
        raise ValueError('compiler-rt discovery did not use the selected Linux linker')
    files = set()
    for arg in link[-1]:
        path = Path(arg.removeprefix('--dynamic-list='))
        if path.name.startswith('libclang_rt.'):
            if not path.is_relative_to(resource) or not path.is_file() or path.is_symlink():
                raise ValueError('compiler uses compiler-rt outside the selected resource')
            files.add(path.relative_to(resource).as_posix())
    expected = 'libclang_rt.tsan.a' if mode == 'thread' else 'libclang_rt.asan.a'
    if expected not in {Path(name).name for name in files}:
        raise ValueError('compiler omitted its native sanitizer link runtime')
    return files


def _approved_profile(receipt, expected):
    check_hash(expected)
    if digest(receipt) != expected:
        raise ValueError('runtime profile SHA-256 differs from the selected receipt')
    profile = _read(receipt.read_bytes())
    if (profile.get('schema') != 'objc3c.owned-runtime-instrumentation.v2' or
            profile.get('status') != 'PASS' or profile.get('sanitizer') not in MODES or
            profile.get('optimization') not in OPTIMIZATIONS):
        raise ValueError('bundle requires a passing native RuntimeProfiles receipt')
    _require_unchanged(profile['inputs'], 'producer inputs')
    _require_unchanged(profile['build_evidence'], 'producer build evidence')
    return profile


def _payload(repo, sdk, resource, receipt, expected, sdk_inputs):
    profile = _approved_profile(receipt, expected)
    library = Path(profile['native_runtime']['path'])
    archive = Path(profile['archive'])
    native_receipt = Path(profile['native_runtime']['build_receipt'])
    dependency = _read(native_receipt.read_bytes())
    configuration = dependency['configuration']
    host = native_linux_host()
    mode = profile['sanitizer']
    require_elf(library)
    build_id = elf_gnu_build_id(library)
    if (dependency.get('status') != 'passed' or dependency.get('profile') != host or
            configuration['sanitizer'] != mode or Path(configuration['sanitizer_resource_root']) != resource or
            configuration['profile']['target_triple'] != native_target() or dependency.get('runtime_build_id') != build_id or
            profile['native_runtime']['sha256'] != digest(library) or
            profile['native_runtime']['build_receipt_sha256'] != digest(native_receipt) or
            profile['archive_sha256'] != digest(archive) or not re.fullmatch(r'libobjc\.so\.[0-9.]+', library.name)):
        raise ValueError('runtime bundle producer does not have the exact native GNUstep dependency')

    producer_compiler = Path(profile['objects'][0]['argv'][0]).resolve(strict=True)
    compiler_inputs = profile['inputs']
    symbolizer = (resource.parents[2] / 'bin/llvm-symbolizer').resolve(strict=True)
    require_elf(symbolizer)
    if (compiler_inputs.get(str(producer_compiler)) != sdk_inputs['tools']['clang++'] or
            compiler_inputs.get(str(symbolizer)) != digest(symbolizer)):
        raise ValueError('runtime producer compiler or symbolizer differs from the selected SDK and resource')
    environment = strict_environment(sdk / 'bin/clang++', symbolizer, library_dirs=(sdk / 'lib',))
    compiler_rt = _compiler_rt(sdk, resource, mode, environment)
    for name in compiler_rt:
        if configuration['sanitizer_runtime_sha256'].get(name) != digest(resource / name):
            raise ValueError('compiler-rt link file differs from the GNUstep build resource: '+name)

    library_name = 'lib/'+library.name
    files = {ARCHIVE: archive, library_name: library, SYMBOLIZER: symbolizer,
             PROFILE: receipt, GNUSTEP: native_receipt}
    for directory in ('include', 'share'):
        for path in sorted((resource / directory).rglob('*')):
            if path.is_file():
                if path.is_symlink():
                    raise ValueError('developer runtime resource files must be regular')
                pinned = compiler_inputs.get(str(path))
                if pinned is not None and digest(path) != pinned:
                    raise ValueError('compiler resource differs from the instrumented profile: '+str(path))
                files['resource/'+path.relative_to(resource).as_posix()] = path
    files.update({'resource/'+name: resource / name for name in compiler_rt})
    headers = repo / 'native/objc3c/src/runtime/public'
    for header in sorted(headers.iterdir()):
        if header.suffix in ('.h', '.hpp'):
            if header.is_symlink() or compiler_inputs.get(str(header)) != digest(header):
                raise ValueError('public header differs from the instrumented archive: '+header.name)
            files['include/'+header.name] = header
    for name, source in WITNESSES.items():
        files[name] = repo/'tests/clang_foundation/structured_runtime'/source
    body = {'schema': SCHEMA, 'host': host, 'target': native_target(), 'sdk': sdk_inputs,
            'sanitizer': mode, 'optimization': profile['optimization'], 'compiler_rt': sorted(compiler_rt),
            'gnu_runtime': {'path': library_name, 'build_id': build_id},
            'files': {name: digest(path) for name, path in files.items()}}
    return {**body, 'seal_sha256': content_hash(body)}, files


def pack(repo: Path, sdk: Path, resource: Path, receipt: Path, profile_sha256: str, output: Path) -> dict:
    repo, sdk, resource, receipt = (path.resolve(strict=True) for path in (repo, sdk, resource, receipt))
    if output.is_symlink():
        raise ValueError('developer runtime archive path already exists')
    output = output.resolve()
    disjoint(output, sdk, resource, receipt.parent)
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise ValueError('developer runtime archive path already exists')
    manifest, files = _payload(repo, sdk, resource, receipt, profile_sha256, _sdk_inputs(sdk))
    _require_manifest(manifest)
    with tempfile.TemporaryDirectory(prefix='runtime-bundle-', dir=output.parent) as scratch:
        candidate = Path(scratch)/'bundle.zip'
        with zipfile.ZipFile(candidate, 'w') as archive:
            for name in (MANIFEST, *sorted(files)):
                member = zipfile.ZipInfo(name)
                member.create_system = 3
                member.external_attr = (stat.S_IFREG | (0o755 if name == SYMBOLIZER else 0o644)) << 16
                member.compress_type = zipfile.ZIP_DEFLATED
                if name == MANIFEST:
                    archive.writestr(member, json.dumps(manifest, sort_keys=True)+'\n')
                    continue
                signature = hashlib.sha256()
                with files[name].open('rb') as source, archive.open(member, 'w', force_zip64=True) as target:
                    while chunk := source.read(1024 * 1024):
                        signature.update(chunk)
                        target.write(chunk)
                if signature.hexdigest() != manifest['files'][name]:
                    raise ValueError('developer runtime input changed while packing: '+name)
        result = {'status': 'PASS', 'archive': str(output), 'archive_sha256': digest(candidate),
                  'seal_sha256': manifest['seal_sha256'], 'sanitizer': manifest['sanitizer'],
                  'target': manifest['target']}
        os.link(candidate, output)
    return result


def _require_manifest(manifest: dict):
    body = {name: value for name, value in manifest.items() if name != 'seal_sha256'}
    if (manifest.get('schema') != SCHEMA or manifest.get('seal_sha256') != content_hash(body) or
            manifest.get('host') != native_linux_host() or manifest.get('target') != native_target() or
            manifest.get('sanitizer') not in MODES or manifest.get('optimization') not in OPTIMIZATIONS):
        raise ValueError('developer runtime manifest or native target differs from its seal')
    files = manifest['files']
    library = manifest['gnu_runtime']['path']
    compiler_rt = manifest['compiler_rt']
    if (not isinstance(files, dict) or not re.fullmatch(r'lib/libobjc\.so\.[0-9.]+', library) or
            not isinstance(compiler_rt, list) or not compiler_rt or len(compiler_rt) != len(set(compiler_rt)) or
            any(not name.startswith('lib/') or not PurePosixPath(name).name.startswith('libclang_rt.')
                for name in compiler_rt) or
            not {ARCHIVE, library, SYMBOLIZER, PROFILE, GNUSTEP, *WITNESSES,
                 *('resource/'+name for name in compiler_rt)} <= files.keys()):
        raise ValueError('developer runtime payload is incomplete')
    fixed = {ARCHIVE, library, SYMBOLIZER, PROFILE, GNUSTEP, *WITNESSES, *('resource/'+name for name in compiler_rt)}
    for name, signature in files.items():
        path = PurePosixPath(name)
        if (path.is_absolute() or '..' in path.parts or not path.parts or path.as_posix() != name or '\\' in name or
                (name not in fixed and not name.startswith(('include/', 'resource/include/', 'resource/share/')))):
            raise ValueError('developer runtime manifest has a noncanonical payload path')
        check_hash(signature)


def _require_zip_inventory(archive, manifest):
    names = archive.namelist()
    if (len(names) != len(set(names)) or set(names) != {MANIFEST, *manifest['files']} or
            any(item.is_dir() or stat.S_ISLNK(item.external_attr >> 16) for item in archive.infolist())):
        raise ValueError('developer runtime archive differs from its exact payload inventory')


def _verify_prefix(prefix, manifest):
    _require_manifest(manifest)
    files = manifest['files']
    if (any(path.is_symlink() or not (path.is_dir() or path.is_file()) for path in prefix.rglob('*')) or
            {path.relative_to(prefix).as_posix() for path in prefix.rglob('*') if path.is_file()} != {MANIFEST, *files}):
        raise ValueError('installed developer runtime differs from its file inventory')
    for name, signature in files.items():
        path = prefix / name
        if digest(path) != signature or stat.S_IMODE(path.stat().st_mode) != (0o755 if name == SYMBOLIZER else 0o644):
            raise ValueError('installed developer runtime payload changed: '+name)

    library = prefix / manifest['gnu_runtime']['path']
    require_elf(library)
    require_elf(prefix / SYMBOLIZER)
    profile = _read((prefix / PROFILE).read_bytes())
    runtime = _read((prefix / GNUSTEP).read_bytes())
    members = archive_members(prefix / ARCHIVE)
    if (profile.get('status') != 'PASS' or profile['sanitizer'] != manifest['sanitizer'] or
            profile['optimization'] != manifest['optimization'] or profile['archive_sha256'] != files[ARCHIVE] or
            [(member['name'], member['sha256']) for member in members] !=
            [(Path(row['object']).name, row['sha256']) for row in profile['objects']] or
            profile['native_runtime']['build_receipt_sha256'] != files[GNUSTEP] or
            profile['native_runtime']['sha256'] != files[manifest['gnu_runtime']['path']] or
            runtime.get('runtime_build_id') != manifest['gnu_runtime']['build_id'] or
            elf_gnu_build_id(library) != manifest['gnu_runtime']['build_id']):
        raise ValueError('installed archive or GNUstep library differs from the producer receipt')


def install(archive: Path, archive_sha256: str, sdk: Path, prefix: Path) -> dict:
    check_hash(archive_sha256)
    sdk, archive = (path.resolve(strict=True) for path in (sdk, archive))
    if prefix.is_symlink():
        raise ValueError('developer runtime install requires a fresh prefix')
    prefix = prefix.resolve()
    disjoint(prefix, sdk, archive)
    if digest(archive) != archive_sha256 or prefix.exists():
        raise ValueError('developer runtime install requires the exact archive and a fresh prefix')
    prefix.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as contents, tempfile.TemporaryDirectory(prefix='runtime-install-', dir=prefix.parent) as scratch:
        manifest = _read(contents.read(MANIFEST))
        _require_manifest(manifest)
        _require_zip_inventory(contents, manifest)
        if _sdk_inputs(sdk, manifest['sdk']['seal_sha256']) != manifest['sdk']:
            raise ValueError('developer runtime requires the exact native SDK tools')
        candidate = Path(scratch)/'prefix'
        candidate.mkdir()
        for name in contents.namelist():
            target = candidate / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with contents.open(name) as stream, target.open('xb') as output:
                shutil.copyfileobj(stream, output)
            target.chmod(0o755 if name == SYMBOLIZER else 0o644)
        _verify_prefix(candidate, manifest)
        if digest(archive) != archive_sha256:
            raise ValueError('developer runtime archive changed during installation')
        with lock(prefix.parent, '.runtime-bundle-install.lock'):
            if prefix.exists() or prefix.is_symlink():
                raise ValueError('developer runtime install requires a fresh prefix')
            candidate.rename(prefix)
    return {'status': 'PASS', 'prefix': str(prefix), 'archive_sha256': archive_sha256,
            'seal_sha256': manifest['seal_sha256'], 'target': manifest['target']}


def _admit(prefix: Path, sdk: Path, expected: str) -> dict:
    check_hash(expected)
    manifest = _read((prefix / MANIFEST).read_bytes())
    if expected != manifest.get('seal_sha256'):
        raise ValueError('installed developer runtime seal differs from the selected bundle')
    _verify_prefix(prefix, manifest)
    if _sdk_inputs(sdk, manifest['sdk']['seal_sha256']) != manifest['sdk']:
        raise ValueError('installed developer runtime requires the exact native SDK tools')
    return manifest


def qualify(prefix: Path, sdk: Path, seal: str, output: Path) -> dict:
    prefix, sdk = (path.resolve(strict=True) for path in (prefix, sdk))
    output = output.resolve()
    disjoint(output, prefix, sdk)
    manifest = _admit(prefix, sdk, seal)
    output.mkdir(parents=True, exist_ok=False)
    runtime = prefix / manifest['gnu_runtime']['path']
    resource = prefix / 'resource'
    environment = strict_environment(sdk / 'bin/clang++', prefix / SYMBOLIZER,
                                     library_dirs=(runtime.parent, sdk / 'lib'))
    if _compiler_rt(sdk, resource, manifest['sanitizer'], environment) != set(manifest['compiler_rt']):
        raise ValueError('relocated compiler selected different compiler-rt files')
    commands, routes = [], []

    def run(name, argv):
        log = output / (name+'.log')
        argv = list(map(str, argv))
        with log.open('w') as stream:
            result = subprocess.run(argv, cwd=output, env=environment, stdout=stream, stderr=subprocess.STDOUT)
        commands.append({'name': name, 'argv': argv, 'code': result.returncode,
                         'log': str(log), 'sha256': digest(log)})
        if result.returncode:
            raise ValueError('developer runtime witness failed: '+name)
        text = log.read_text(errors='replace')
        require_clean_diagnostic(text)
        return text

    flags = [*_flags(resource, manifest['sanitizer']), '-'+manifest['optimization'], '-g', '-UNDEBUG',
             '-I', prefix / 'include']
    for name, dialect, standard, witness, witness_args in (
            ('c', 'c', 'c17', 'client.c', ()),
            ('cxx', 'c++', 'c++20', 'client.c', ()),
            ('objcxx', 'objective-c++', 'c++20', 'services.mm', ('-fblocks', '-fobjc-runtime=gnustep-2.2'))):
        obj, binary = output / (name+'.o'), output / name
        run(name+'-compile', [sdk / 'bin/clang', *flags, '-x', dialect, '-std='+standard,
                             *witness_args, '-c', prefix/'witness'/witness, '-o', obj])
        trace = run(name+'-link', [sdk / 'bin/clang++', *flags, '--ld-path='+str(sdk/'bin/ld.lld'),
            '-pthread', obj, prefix / ARCHIVE, '-Wl,--no-as-needed', runtime, '-Wl,--as-needed',
            '-Wl,-rpath,'+str(runtime.parent), '-Wl,--trace', '-o', binary])
        if str(prefix / ARCHIVE)+'(' not in trace or any(
                str(resource / file)+'(' not in trace for file in manifest['compiler_rt'] if file.endswith('.a')):
            raise ValueError('installed client did not link the selected runtime archives')
        graph = loaded_graph(binary, native_loader(), [runtime], required=(runtime,),
                             run=lambda label, argv: run(name+'-'+label, argv))
        if graph['selected_build_ids'] != {str(runtime): manifest['gnu_runtime']['build_id']}:
            raise ValueError('installed client loaded a different GNUstep build identity')
        cases = []
        for route in SERVICE_ROUTES if name == 'objcxx' else ('task',):
            args = (route,) if name == 'objcxx' else ()
            if run(name+'-'+route+'-execute', [binary, *args]).splitlines() != [route+': PASS']:
                raise ValueError('installed developer runtime omitted the expected API outcome')
            cases.append(route)
        routes.append({'language': dialect, 'cases': cases, 'executable_sha256': digest(binary),
                       'loaded_graph': graph})
    _verify_prefix(prefix, manifest)
    report = {'schema': 'objc3c.linux-developer-runtime-qualification.v1', 'status': 'PASS',
              'seal_sha256': seal, 'sdk': manifest['sdk'], 'target': manifest['target'],
              'sanitizer': manifest['sanitizer'], 'optimization': manifest['optimization'],
              'routes': routes, 'commands': commands}
    write_json(output/'qualification.json', report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name, paths, digests in (
            ('pack', ('sdk', 'resource', 'receipt', 'output'), ('profile-sha256',)),
            ('install', ('archive', 'sdk', 'prefix'), ('archive-sha256',)),
            ('qualify', ('prefix', 'sdk', 'output'), ('seal',))):
        command = commands.add_parser(name)
        for path in paths:
            command.add_argument('--'+path, type=Path, required=True)
        for signature in digests:
            command.add_argument('--'+signature, required=True)
        if name == 'pack':
            command.add_argument('--repo', type=Path, default=ROOT)
    options = vars(parser.parse_args(argv))
    handler = {'pack': pack, 'install': install, 'qualify': qualify}[options.pop('command')]
    print(json.dumps(handler(**options), sort_keys=True))


if __name__ == '__main__':
    main()
