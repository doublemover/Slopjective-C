"""Instrument the canonical runtime CMake target and verify every owned object.

Compiler implementation instrumentation is a separate subject. This owner
builds services with the ordinary native compiler and selects a matching pinned
GNUstep dependency; it never stages a compiler or publishes an SDK archive.
"""
from __future__ import annotations

from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time

from .binary_packages import digest, disjoint, write_json
from .compiler_instrumentation import archive_members, archive_owners
from .implementation_analysis import dependencies as ninja_dependencies, dependency_query, inventory
from .linux_host import native_linux_host
from .sanitizer_policy import strict_environment


@dataclass(frozen=True)
class RuntimeProfile:
    archive: Path
    objc_runtime: Path
    receipt: Path
    receipt_sha256: str


def _tools(compiler_root: Path, resource: Path):
    paths = {name: Path(shutil.which(name) or '').resolve(strict=True) for name in ('cmake', 'ninja')}
    paths.update(compiler=compiler_root / 'bin/clang++',
                 symbolizer=resource.parents[2] / 'bin/llvm-symbolizer')
    for name in ('nm', 'ar'):
        filename = 'llvm-'+name
        selected = compiler_root / 'bin' / filename
        paths[name] = selected if selected.is_file() else resource.parents[2] / 'bin' / filename
    if any(not path.is_file() for path in paths.values()):
        raise ValueError('runtime instrumentation requires explicit CMake, Ninja and LLVM tools')
    return {name: path.resolve(strict=True) for name, path in paths.items()}


def _matching_objc_runtime(path: Path, sanitizer: str, nm: Path, *, environment: dict) -> dict:
    path = path.resolve(strict=True)
    receipt = path.parents[2] / 'build-report.json'
    report = json.loads(receipt.read_text())
    if (report.get('status') != 'passed' or report.get('configuration', {}).get('sanitizer') != sanitizer or
            (Path(report['stage']) / 'lib/libobjc.so').resolve(strict=True) != path):
        raise ValueError('GNUstep dependency does not have the matching qualified instrumentation profile')
    symbols = subprocess.check_output([nm, '-D', '--undefined-only', path],
                                      env=environment, text=True)
    prefix = '__tsan_' if sanitizer == 'thread' else '__asan_'
    if prefix not in symbols or (sanitizer == 'address,undefined' and '__ubsan_' not in symbols):
        raise ValueError('GNUstep dependency has no evidence of the requested instrumentation')
    return {'path': str(path), 'sha256': digest(path), 'build_receipt': str(receipt),
            'build_receipt_sha256': digest(receipt), 'undefined_symbol_evidence_sha256':
            hashlib.sha256(symbols.encode()).hexdigest()}


def shared_profiles(value, repo: Path, compiler_root: Path, resource: Path):
    if value is not None and (value.repo, value.compiler_root, value.resource) != tuple(
            path.resolve(strict=True) for path in (repo, compiler_root, resource)):
        raise ValueError('shared runtime profiles belong to a different source/compiler/resource owner')
    return value


def used_receipts(profiles, optimizations):
    return [row for row in profiles.receipts() if row.get('optimization') in optimizations]


def _installed_header_isolation(compiler_root: Path) -> tuple[list[str], list[Path]]:
    """Prevent an explicit bootstrap resource from re-entering SDK defaults.

    An installed compiler config owns the SDK resource and system header roots.
    Runtime instrumentation deliberately selects a bootstrap sanitizer resource,
    so Clang's implicit resource search must be disabled while the config's
    explicit roots remain active.  Development compilers without an installed
    config retain their ordinary implicit header search.
    """
    config = compiler_root / 'bin/clang++.cfg'
    if config.is_symlink():
        raise ValueError('installed compiler configuration must be a regular file')
    if not config.exists():
        return [], []
    if not config.is_file():
        raise ValueError('installed compiler configuration must be a regular file')
    return ['-nostdinc'], [config.resolve(strict=True)]


def _canonical_runtime_target(build: Path, source: Path):
    reply = build / '.cmake/api/v1/reply'
    indexes = list(reply.glob('index-*.json'))
    if len(indexes) != 1:
        raise ValueError('runtime File API reply is not from one fresh configuration')
    index = json.loads(indexes[0].read_text())
    cmake_files_path = reply / index['reply']['cmakeFiles-v1']['jsonFile']
    cmake_files = json.loads(cmake_files_path.read_text())
    if cmake_files['paths'] != {'source': str(source), 'build': str(build)}:
        raise ValueError('runtime File API configuration belongs to another build')
    configuration_inputs = {(source / row['path']).resolve(strict=True) for row in cmake_files['inputs']}
    codemodel_path = reply / index['reply']['codemodel-v2']['jsonFile']
    codemodel = json.loads(codemodel_path.read_text())
    configuration, = codemodel['configurations']
    target_entry, = (entry for entry in configuration['targets'] if entry['name'] == 'objc3_runtime_services')
    target_path = reply / target_entry['jsonFile']
    target = json.loads(target_path.read_text())
    archive = build / 'libobjc3_runtime_services.a'
    if target['type'] != 'STATIC_LIBRARY' or [build / row['path'] for row in target['artifacts']] != [archive]:
        raise ValueError('runtime File API does not own the expected static archive')
    units = [(source / row['path']).resolve(strict=True) for row in target['sources']
             if 'compileGroupIndex' in row]
    if not units or len(units) != len(set(units)) or any(not unit.is_relative_to(source) for unit in units):
        raise ValueError('runtime File API does not identify unique owned translation units')
    return archive, units, configuration_inputs, [*indexes, cmake_files_path, codemodel_path, target_path]


def _verify_compile_flags(record: dict, compiler: Path, resource: Path, sanitizer: str, optimization: str):
    argv = record['arguments']
    response_arguments = [arg for response in record['response_files']
                          for arg in shlex.split(Path(response).read_text())]
    flags = [*argv[1:], *response_arguments]
    resource_dirs = [flags[index+1] for index, flag in enumerate(flags) if flag == '-resource-dir']
    optimizations = [arg[1:] for arg in flags if re.fullmatch(r'-O(?:[0-9]+|[szg]|fast)?', arg)]
    if (Path(argv[0]).resolve(strict=True) != compiler or record['build_launcher'] or
            resource_dirs != [str(resource)] or optimizations != [optimization] or
            [arg for arg in flags if arg.startswith('-fsanitize=')] != ['-fsanitize='+sanitizer] or
            not {'-g', '-fno-omit-frame-pointer', '-fno-sanitize-recover=undefined'}.issubset(flags) or
            any(arg.startswith(('-fno-sanitize=', '-fsanitize-recover', '-fsanitize-ignorelist',
                                '-fsanitize-blacklist', '-fno-sanitize-ignorelist', '-fomit-frame-pointer',
                                '-resource-dir=', '-g0')) for arg in flags) or
            any(arg.startswith('@') for arg in response_arguments)):
        raise ValueError('owned runtime translation unit lacks its instrumentation/optimization: '+record['file'])


def _checked_archive_members(archive: Path, ordered_objects: list[str], evidence: dict) -> dict:
    members = archive_members(archive)
    expected = {Path(path).name: evidence[path] for path in ordered_objects}
    if len(expected) != len(ordered_objects) or [row['name'] for row in members] != list(expected):
        raise ValueError('runtime archive differs from the ordered canonical Ninja inputs')
    for member in members:
        if member['sha256'] != expected[member['name']]:
            raise ValueError('runtime archive member differs from its instrumented object: '+member['name'])
    return expected


def _require_unchanged(hashes: dict, description: str):
    for path, expected in hashes.items():
        file = Path(path)
        if not file.is_file() or digest(file) != expected:
            raise ValueError(f'runtime instrumentation {description} changed: {path}')


class RuntimeProfiles:
    """One immutable set per qualification; each configuration has its own tree."""
    def __init__(self, repo: Path, compiler_root: Path, resource: Path, output: Path, *, jobs=2):
        self.repo, self.compiler_root, self.resource = (path.resolve(strict=True) for path in (repo, compiler_root, resource))
        self.output = output.resolve()
        self.jobs = jobs
        if jobs < 1:
            raise ValueError('positive runtime build parallelism is required')
        disjoint(self.output, self.repo / 'native', self.compiler_root, self.resource)
        self.tools = _tools(self.compiler_root, self.resource)
        self.environment = strict_environment(self.tools['compiler'], self.tools['symbolizer'],
                                              library_dirs=(self.compiler_root / 'lib',))
        self.environment['PATH'] = os.pathsep.join(dict.fromkeys([
            str(self.tools['cmake'].parent), str(self.tools['ninja'].parent),
            *self.environment['PATH'].split(os.pathsep)]))
        self.profiles = {}
        self.dependencies = {}

    def _dependency(self, sanitizer, requested):
        if sanitizer in self.dependencies:
            dependency = self.dependencies[sanitizer]
            if requested is not None and requested.resolve(strict=True) != dependency:
                raise ValueError('one runtime profile set cannot change its GNUstep dependency')
            return dependency
        if requested is not None:
            dependency = requested.resolve(strict=True)
        else:
            from scripts.objc3c_toolchain_runtime.build_linux import runtime_profile, runtime_sources

            self.output.mkdir(parents=True, exist_ok=True)
            label = sanitizer.replace(',', '-')
            report = self.output / ('gnustep-'+label+'.json')
            log = self.output / ('gnustep-'+label+'.log')
            # All callers share the content-addressed dependency builder. Keep
            # one Ninja/configuration writer in that tree across whole jobs.
            lock = self.repo / 'out/.objc3-gnustep-instrumentation.lock'
            lock.parent.mkdir(parents=True, exist_ok=True)
            with lock.open('a') as held, log.open('w') as stream:
                fcntl.flock(held, fcntl.LOCK_EX)
                # Git uses the host's network configuration for missing
                # sources. The build revalidates those pins in its scrubbed
                # instrumentation environment without network acquisition.
                runtime_sources(self.repo, runtime_profile(self.repo, native_linux_host()), fetch=True)
                result = subprocess.run([sys.executable, '-B', '-m',
                    'scripts.objc3c_toolchain_runtime.build_linux', '--repo', self.repo,
                    '--compiler-root', self.resource.parents[2], '--sanitizer', sanitizer,
                    '--jobs', str(self.jobs), '--report-file', report], cwd=self.repo,
                    env=self.environment, stdout=stream, stderr=subprocess.STDOUT)
            if result.returncode:
                raise ValueError('matching GNUstep instrumentation build failed; inspect '+str(log))
            dependency = Path(json.loads(report.read_text())['stage']) / 'lib/libobjc.so'
        _matching_objc_runtime(dependency, sanitizer, self.tools['nm'], environment=self.environment)
        self.dependencies[sanitizer] = dependency.resolve(strict=True)
        return self.dependencies[sanitizer]

    def get(self, sanitizer: str, optimization: str, *, objc_runtime: Path | None = None) -> RuntimeProfile:
        if sanitizer not in ('address,undefined', 'thread') or optimization not in ('O0', 'O1', 'O2'):
            raise ValueError('unsupported owned runtime instrumentation profile')
        key = sanitizer, optimization
        if key in self.profiles:
            profile = self.profiles[key]
            if objc_runtime is not None and objc_runtime.resolve(strict=True) != profile.objc_runtime:
                raise ValueError('cached runtime cannot change its native runtime dependency')
            if digest(profile.receipt) != profile.receipt_sha256:
                raise ValueError('runtime instrumentation receipt changed')
            report = json.loads(profile.receipt.read_text())
            _require_unchanged(report['inputs'], 'inputs')
            _require_unchanged(report['build_evidence'], 'build evidence')
            return profile
        dependency = self._dependency(sanitizer, objc_runtime)
        output = self.output / (sanitizer.replace(',', '-')+'-'+optimization)
        output.mkdir(parents=True, exist_ok=False)
        build = output / 'build'
        query = build / '.cmake/api/v1/query'
        query.mkdir(parents=True)
        (query / 'codemodel-v2').touch()
        (query / 'cmakeFiles-v1').touch()
        source = self.repo / 'native/objc3c/src/runtime'
        inputs = [path for path in source.rglob('*') if path.is_file() and
                  (path.suffix in ('.cpp', '.h', '.hpp', '.mm') or path.name == 'CMakeLists.txt')]
        inputs += [Path(__file__), *self.tools.values()]
        inputs += [Path(function.__code__.co_filename).resolve(strict=True)
                   for function in (archive_owners, inventory, strict_environment)]
        header_flags, header_inputs = _installed_header_isolation(self.compiler_root)
        inputs += header_inputs
        lock = self.repo / 'out/.objc3-gnustep-instrumentation.lock'
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open('a') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            dependency_evidence = _matching_objc_runtime(dependency, sanitizer, self.tools['nm'], environment=self.environment)
            original_receipt = Path(dependency_evidence['build_receipt'])
            captured = original_receipt.read_bytes()
            if hashlib.sha256(captured).hexdigest() != dependency_evidence['build_receipt_sha256']:
                raise ValueError('GNUstep build receipt changed while capturing provenance')
            snapshot = output / 'gnustep-build-receipt.json'
            snapshot.write_bytes(captured)
            dependency_evidence['original_build_receipt'] = str(original_receipt)
            dependency_evidence['build_receipt'] = str(snapshot)
        inputs += [dependency, snapshot]
        report = {'schema': 'objc3c.owned-runtime-instrumentation.v2', 'status': 'running',
                  'subject': 'owned-services-and-native-runtime-dependency', 'sanitizer': sanitizer,
                  'optimization': optimization, 'compiler_implementation_instrumented': False,
                  'inputs': {str(path): digest(path) for path in inputs},
                  'native_runtime': dependency_evidence, 'commands': [], 'objects': []}
        receipt = output / 'qualification.json'

        def run(name, command):
            log = output / (name+'.log')
            started = time.monotonic()
            with log.open('w') as stream:
                result = subprocess.run(list(map(str, command)), env=self.environment,
                    stdout=stream, stderr=subprocess.STDOUT)
            report['commands'].append({'name': name, 'argv': list(map(str, command)),
                'exit_code': result.returncode, 'elapsed_seconds': round(time.monotonic()-started, 6),
                'log': str(log), 'log_sha256': digest(log)})
            write_json(receipt, report)
            if result.returncode:
                raise ValueError('instrumented runtime '+name+' failed; inspect '+str(log))
            return log.read_text()

        try:
            flags = ' '.join(shlex.quote(value) for value in [
                '-'+optimization, '-g', '-fsanitize='+sanitizer, '-fno-sanitize-recover=undefined',
                '-fno-omit-frame-pointer', '-resource-dir', str(self.resource), *header_flags,
                '-fuse-ld=lld'])
            run('configure', [self.tools['cmake'], '-S', source, '-B', build, '-G', 'Ninja',
                '-DBUILD_TESTING=OFF', '-DCMAKE_BUILD_TYPE=RelWithDebInfo',
                '-DCMAKE_CXX_FLAGS_RELWITHDEBINFO=', '-DCMAKE_EXPORT_COMPILE_COMMANDS=ON',
                '-DCMAKE_MAKE_PROGRAM='+str(self.tools['ninja']),
                '-DCMAKE_AR='+str(self.tools['ar']),
                '-DCMAKE_CXX_COMPILER='+str(self.tools['compiler']),
                '-DCMAKE_CXX_COMPILER_ARG1=--driver-mode=g++', '-DCMAKE_CXX_FLAGS='+flags])
            archive, units, configuration_inputs, file_api = _canonical_runtime_target(build, source)
            report['inputs'].update({str(path): digest(path) for path in sorted(configuration_inputs)
                                     if str(path) not in report['inputs']})
            database = build / 'compile_commands.json'
            evidence = {str(path): digest(path) for path in
                        [*file_api, database, build / 'build.ninja', build / 'CMakeFiles/rules.ninja']}
            run('build', [self.tools['cmake'], '--build', build, '--target',
                          'objc3_runtime_services', '--parallel', str(self.jobs)])
            rows = json.loads(database.read_text())
            if (len(rows) != len(units) or {Path(row['file']).resolve(strict=True) for row in rows} != set(units)
                    or any(Path(row['directory']).resolve(strict=True) != build for row in rows)):
                raise ValueError('runtime compile commands omit or add canonical target sources')
            ninja = self.tools['ninja']
            ordered_objects = archive_owners(build, [archive], ninja, run=run)[str(archive)]
            graph = run('object-commands', [ninja, '-C', build, '-t', 'commands', '-s',
                *(Path(path).relative_to(build) for path in ordered_objects)])
            records = {row['output']: row for row in inventory(database, graph, units)}
            if records.keys() != set(ordered_objects):
                raise ValueError('runtime Ninja archive inputs differ from verified compilation outputs')
            deps = ninja_dependencies(run('object-dependencies', dependency_query(ninja, build, ordered_objects)),
                                      build=build)
            if deps.keys() != records.keys() or any(row['file'] not in deps[path] for path, row in records.items()):
                raise ValueError('runtime dependency records omit a canonical translation unit')
            header_inputs = {path for dependencies in deps.values() for path in dependencies}
            report['inputs'].update({path: digest(Path(path)) for path in sorted(header_inputs)
                                     if path not in report['inputs']})
            evidence[str(build / '.ninja_deps')] = digest(build / '.ninja_deps')
            prefix = '__tsan_' if sanitizer == 'thread' else '__asan_'
            required_prefixes = (prefix, '__ubsan_') if sanitizer == 'address,undefined' else (prefix,)
            for path in ordered_objects:
                record = records[path]
                _verify_compile_flags(record, self.tools['compiler'], self.resource, sanitizer, optimization)
                evidence.update(record['response_files'])
                evidence[path] = digest(Path(path))
                symbols = run('object-'+str(len(report['objects']))+'-symbols',
                              [self.tools['nm'], '--undefined-only', path])
                names = {line.split()[-1] for line in symbols.splitlines() if line.strip()}
                if not all(any(name.startswith(required) for name in names) for required in required_prefixes):
                    raise ValueError('owned object has no requested instrumentation symbols: '+record['file'])
                report['objects'].append({'source': record['file'], 'object': path,
                    'argv': record['arguments'], 'sha256': evidence[path], 'dependencies': deps[path],
                    'instrumentation_symbols': sorted(name for name in names if name.startswith(required_prefixes))})
            report['ordered_archive_inputs'] = ordered_objects
            evidence[str(archive)] = digest(archive)
            report['archive_members'] = _checked_archive_members(archive, ordered_objects, evidence)
            readiness = run('verify-current-graph', [ninja, '-C', build, '-n', 'objc3_runtime_services'])
            if 'ninja: no work to do.' not in readiness:
                raise ValueError('runtime Ninja graph has outstanding work after qualification')
            evidence.update({row['log']: row['log_sha256'] for row in report['commands']})
            _require_unchanged(report['inputs'], 'inputs during build')
            _require_unchanged(evidence, 'build evidence during qualification')
            report.update(status='PASS', archive=str(archive), archive_sha256=evidence[str(archive)],
                build_evidence=evidence, compile_commands_sha256=evidence[str(database)],
                canonical_target_sha256=evidence[str(file_api[-1])],
                coverage_boundary='Every canonical services object is instrumented. Executed paths are established by the consuming witnesses, not by this build receipt.')
        except BaseException as error:
            report.update(status='FAIL', error=str(error))
            raise
        finally:
            write_json(receipt, report)
        profile = RuntimeProfile(archive, dependency, receipt, digest(receipt))
        self.profiles[key] = profile
        return profile

    def receipts(self):
        for sanitizer, optimization in self.profiles:
            self.get(sanitizer, optimization)
        return [{'path': str(profile.receipt), 'sha256': profile.receipt_sha256,
                 'sanitizer': sanitizer, 'optimization': optimization}
                for (sanitizer, optimization), profile in self.profiles.items()]
