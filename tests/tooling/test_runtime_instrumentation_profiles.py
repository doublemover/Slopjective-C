"""Verify canonical source/object/archive coverage, including false-evidence controls."""
from pathlib import Path
import json
import os
import shutil
import subprocess

import pytest

from scripts.objc3c_toolchain import runtime_instrumentation as profiles

ROOT = Path(__file__).resolve().parents[2]
COMPILER_ROOT = Path(os.environ.get('OBJC3_TEST_COMPILER_ROOT',
    str(ROOT / 'out/toolchains/objc3-development/stage-linux-x86_64')))
RESOURCE = Path(os.environ.get('OBJC3_TEST_SANITIZER_RESOURCE', str(COMPILER_ROOT / 'lib/clang/23')))
OBJC = Path(os.environ.get('OBJC3_TEST_OBJC_RUNTIME_ASAN', '/not-configured'))
READY = (COMPILER_ROOT / 'bin/clang').is_file() and OBJC.is_file() and (RESOURCE.parents[2] / 'bin/llvm-symbolizer').is_file()


@pytest.fixture
def runtime_repo(tmp_path):
    repo = tmp_path / 'repo'
    source = Path('native/objc3c/src/runtime')
    warnings = Path('native/objc3c/cmake/Objc3BuildWarnings.cmake')
    shutil.copytree(ROOT / source, repo / source)
    (repo / warnings.parent).mkdir(parents=True)
    shutil.copy2(ROOT / warnings, repo / warnings)
    return repo, repo / source


def test_unqualified_or_wrong_native_runtime_is_rejected(tmp_path):
    library = tmp_path / 'build/stage/lib/libobjc.so'
    library.parent.mkdir(parents=True)
    library.write_bytes(b'not a runtime')
    report = library.parents[2] / 'build-report.json'
    report.write_text(json.dumps({'status': 'passed', 'configuration': {'sanitizer': 'thread'},
                                 'stage': str(library.parent.parent)}))
    with pytest.raises(ValueError, match='matching qualified instrumentation'):
        profiles._matching_objc_runtime(library, 'address,undefined', tmp_path / 'nm', environment={})


@pytest.mark.skipif(not READY, reason='requires native tools, resources and an explicit qualified ASan GNUstep variant')
@pytest.mark.parametrize('mutant', ['disabled-owned-source', 'missing-compile-command', 'substituted-archive-member'])
def test_canonical_runtime_profile_rejects_false_instrumentation_evidence(tmp_path, monkeypatch, runtime_repo, mutant):
    repo, source = runtime_repo
    if mutant == 'disabled-owned-source':
        with (source / 'CMakeLists.txt').open('a') as stream:
            stream.write('\nset_property(SOURCE services/error_service.cpp APPEND PROPERTY COMPILE_OPTIONS -fno-sanitize=all)\n')
    output = repo / 'out/instrumented'
    owner = profiles.RuntimeProfiles(repo, COMPILER_ROOT, RESOURCE, output, jobs=2)
    original_run = subprocess.run
    tampered = []

    def run(argv, **kwargs):
        result = original_run(argv, **kwargs)
        command = list(map(str, argv))
        if result.returncode == 0 and '--build' in command and not tampered:
            build = Path(command[command.index('--build')+1])
            if mutant == 'missing-compile-command':
                path = build / 'compile_commands.json'
                rows = json.loads(path.read_text())
                path.write_text(json.dumps(rows[1:]))
                tampered.append(True)
            if mutant == 'substituted-archive-member':
                plain_source = tmp_path / 'plain.cpp'
                plain_source.write_text('int ordinary_uninstrumented_member() { return 0; }\n')
                plain = tmp_path / 'service_public.cpp.o'
                original_run([owner.tools['compiler'], '--no-default-config', '-O2', '-c',
                              plain_source, '-o', plain], check=True, capture_output=True)
                original_run([owner.tools['ar'], 'r', build / 'libobjc3_runtime_services.a', plain],
                             check=True, capture_output=True)
                tampered.append(True)
        return result

    monkeypatch.setattr(profiles.subprocess, 'run', run)
    expected = {'disabled-owned-source': 'lacks its instrumentation',
                'missing-compile-command': 'omit or add canonical target sources',
                'substituted-archive-member': 'differs from its instrumented object'}[mutant]
    with pytest.raises(ValueError, match=expected):
        owner.get('address,undefined', 'O2', objc_runtime=OBJC)
    receipt = output / 'address-undefined-O2/qualification.json'
    report = json.loads(receipt.read_text())
    assert report['status'] == 'FAIL' and 'archive_sha256' not in report
    if mutant != 'disabled-owned-source':
        assert tampered == [True]


@pytest.mark.skipif(not READY, reason='requires native tools, resources and an explicit qualified ASan GNUstep variant')
def test_runtime_profile_binds_external_inputs_and_retained_graph(runtime_repo):
    repo, source = runtime_repo
    external = repo / 'native/objc3c/src/revision.h'
    external.write_text('#define RUNTIME_TEST_REVISION 1\n')
    with (source / 'CMakeLists.txt').open('a') as stream:
        stream.write('\ntarget_compile_options(objc3_runtime_services PRIVATE -include '
                     '"${CMAKE_CURRENT_SOURCE_DIR}/../revision.h")\n')
    owner = profiles.RuntimeProfiles(repo, COMPILER_ROOT, RESOURCE, repo / 'out/instrumented', jobs=2)
    profile = owner.get('address,undefined', 'O2', objc_runtime=OBJC)
    receipt = json.loads(profile.receipt.read_text())
    assert receipt['status'] == 'PASS'
    assert receipt['ordered_archive_inputs'] == [row['object'] for row in receipt['objects']]
    assert receipt['archive_members'] == {Path(row['object']).name: row['sha256'] for row in receipt['objects']}
    assert all(str(external) in row['dependencies'] and row['source'] in row['dependencies'] for row in receipt['objects'])
    assert str(repo / 'native/objc3c/cmake/Objc3BuildWarnings.cmake') in receipt['inputs']
    assert str(external) in receipt['inputs']
    assert owner.get('address,undefined', 'O2') == profile

    database = profile.archive.parent / 'compile_commands.json'
    original = database.read_text()
    database.write_text(original + '\n')
    with pytest.raises(ValueError, match='build evidence changed'):
        owner.get('address,undefined', 'O2')
    database.write_text(original)
    external.write_text('#define RUNTIME_TEST_REVISION 2\n')
    with pytest.raises(ValueError, match='inputs changed'):
        owner.receipts()


def test_runtime_archive_uses_canonical_ninja_order(tmp_path):
    compiler, archiver = shutil.which('cc'), shutil.which('ar')
    if not compiler or not archiver:
        pytest.skip('requires a C compiler and archive tool')
    objects = []
    for unit in ('first', 'second'):
        source = tmp_path / (unit+'.c')
        source.write_text(f'int {unit}(void) {{ return 0; }}\n')
        obj = source.with_suffix('.o')
        subprocess.run([compiler, '-c', source, '-o', obj], check=True)
        objects.append(str(obj))
    evidence = {path: profiles.digest(Path(path)) for path in objects}
    archive = tmp_path / 'canonical.a'
    subprocess.run([archiver, 'rcs', archive, *objects], check=True)
    expected = {Path(path).name: evidence[path] for path in objects}
    assert profiles._checked_archive_members(archive, objects, evidence) == expected

    alternate = tmp_path / 'alternate.a'
    subprocess.run([archiver, 'rcs', alternate, *reversed(objects)], check=True)
    with pytest.raises(ValueError, match='ordered canonical Ninja inputs'):
        profiles._checked_archive_members(alternate, objects, evidence)


def test_dependency_symbol_probe_uses_owned_environment(tmp_path, monkeypatch):
    library = tmp_path / 'build/stage/lib/libobjc.so'
    library.parent.mkdir(parents=True)
    library.write_bytes(b'fixture-only library')
    (library.parents[2] / 'build-report.json').write_text(json.dumps({
        'status': 'passed', 'configuration': {'sanitizer': 'address,undefined'},
        'stage': str(library.parent.parent)}))
    monkeypatch.setenv('LD_PRELOAD', '/unapproved')
    monkeypatch.setenv('ASAN_OPTIONS', 'detect_leaks=0')
    environment = profiles.strict_environment(tmp_path / 'clang', tmp_path / 'symbolizer')
    calls = []
    def probe(argv, **kwargs):
        calls.append(argv)
        assert kwargs.get('timeout') is None
        assert kwargs['env'] == environment and 'LD_PRELOAD' not in kwargs['env']
        assert 'detect_leaks=1' in kwargs['env']['ASAN_OPTIONS']
        return ' U __asan_init\n U __ubsan_handle_type_mismatch_v1\n'
    monkeypatch.setattr(profiles.subprocess, 'check_output', probe)
    profiles._matching_objc_runtime(library, 'address,undefined', tmp_path / 'nm', environment=environment)
    assert len(calls) == 1


def test_runtime_sources_are_prepared_before_the_scrubbed_build(tmp_path, monkeypatch):
    from scripts.objc3c_toolchain_runtime import build_linux

    root = tmp_path / 'tools'
    resource = root / 'lib/clang/23'
    resource.mkdir(parents=True)
    compiler, symbolizer = root / 'bin/clang++', root / 'bin/llvm-symbolizer'
    library = tmp_path / 'stage/lib/libobjc.so'
    library.parent.mkdir(parents=True)
    library.touch()
    monkeypatch.setenv('HTTPS_PROXY', 'http://localhost:4123')
    monkeypatch.setattr(profiles, '_tools', lambda *args: {
        'compiler': compiler, 'symbolizer': symbolizer, 'cmake': compiler,
        'ninja': compiler, 'nm': compiler})
    monkeypatch.setattr(build_linux, 'runtime_profile', lambda repo, host: {'host': host})
    acquired = []

    def prepare(repo, profile, *, fetch):
        assert fetch and os.environ['HTTPS_PROXY'] == 'http://localhost:4123'
        acquired.append(repo)

    def build(argv, **kwargs):
        assert acquired == [tmp_path] and '--fetch' not in argv
        assert kwargs.get('timeout') is None
        assert 'HTTPS_PROXY' not in kwargs['env'] and 'halt_on_error=1' in kwargs['env']['ASAN_OPTIONS']
        argv[-1].write_text(json.dumps({'stage': str(library.parent.parent)}))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(build_linux, 'runtime_sources', prepare)
    monkeypatch.setattr(profiles.subprocess, 'run', build)
    monkeypatch.setattr(profiles, '_matching_objc_runtime', lambda *args, **kwargs: None)
    owner = profiles.RuntimeProfiles(tmp_path, root, resource, tmp_path / 'out/qualification')
    assert owner._dependency('address,undefined', None) == library
    assert owner._dependency('address,undefined', None) == library
    assert acquired == [tmp_path]


def test_installed_compiler_config_isolates_explicit_sanitizer_resource(tmp_path):
    compiler = tmp_path / 'sdk'
    (compiler / 'bin').mkdir(parents=True)
    config = compiler / 'bin/clang++.cfg'
    config.write_text('-nostdinc++\n-isystem "<CFGDIR>/../owned-system"\n')
    flags, inputs = profiles._installed_header_isolation(compiler)
    assert flags == ['-nostdinc']
    assert inputs == [config.resolve()]
    config.unlink()
    assert profiles._installed_header_isolation(compiler) == ([], [])
    config.symlink_to(tmp_path / 'outside')
    with pytest.raises(ValueError, match='regular file'):
        profiles._installed_header_isolation(compiler)
