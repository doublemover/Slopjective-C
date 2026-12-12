from pathlib import Path
import shutil
import subprocess

import pytest

from scripts.objc3c_toolchain import darwin_sdk
from scripts.objc3c_toolchain import darwin_sdk_debug as debug
from scripts.objc3c_toolchain.darwin_bootstrap import verify_macho


def test_relocated_dsym_preserves_linked_entry_and_rejects_other_build(tmp_path):
    names = ('clang', 'ld64.lld', 'dsymutil', 'llvm-dwarfdump', 'llvm-nm')
    tools = {name: shutil.which(name) for name in names}
    if not all(tools.values()):
        pytest.skip('LLVM tools with Mach-O support are required for the cross-emitted debug proof')

    tmp_path = tmp_path.resolve()
    prefix = tmp_path / 'Relocated SDK'
    source_dir = prefix / darwin_sdk.DEMO
    source_dir.mkdir(parents=True)
    project = tmp_path / 'Native consumer'
    project.mkdir()
    dwarf = prefix / 'bin/llvm-dwarfdump'
    dwarf.parent.mkdir()
    dwarf.symlink_to(tools['llvm-dwarfdump'])
    driver = prefix / darwin_sdk.DRIVER
    commands = []

    def native(*argv):
        argv = list(map(str, argv))
        run = [tools['llvm-nm'], *argv[1:]] if argv[0] == debug.NM else argv
        result = subprocess.run(run, cwd=project, check=True, text=True, capture_output=True)
        commands.append({'argv': argv, 'exit_status': 0, 'stdout': result.stdout})
        return result.stdout.strip()

    for name, body in (
            ('main', 'int read_value(void);\nint main(void) { return read_value() - 42; }\n'),
            ('provider', 'int read_value(void) { return 42; }\n')):
        source = source_dir / (name + '.m')
        source.write_text(body)
        build = ['-O2', '-gdwarf-4', '-c', str(source), '-o', name + '.o']
        native(tools['clang'], '--target=arm64-apple-macos15.0', *build)
        commands.append({'argv': [str(driver), *build], 'exit_status': 0})
    runtime = tmp_path / 'Producer checkout' / debug.RUNTIME_SOURCE.removeprefix('/')
    runtime.parent.mkdir(parents=True)
    runtime.write_text('int runtime_answer(void) { return 42; }\n')
    native(tools['clang'], '--target=arm64-apple-macos15.0', '-g', '-c', runtime, '-o', 'runtime.o')
    for name in debug.ROUTES:
        link_flags = ['-rpath', '@loader_path/../lib'] if name == 'dynamic' else ['runtime.o']
        native(tools['ld64.lld'], '-arch', 'arm64', '-platform_version', 'macos', '15.0', '15.5',
               '-e', '_main', *link_flags, 'main.o', 'provider.o', '-o', name)
        driver_flags = ['--runtime-link=static'] if name == 'static' else []
        commands.append({'argv': [str(driver), *driver_flags, 'main.o', 'libprovider.a', '-o', name],
                         'exit_status': 0})

    report = debug.qualify(native, dwarf, Path(tools['dsymutil']), project, source_dir)
    assert report['executables']['dynamic']['entry']['source'] == str(source_dir / 'main.m')
    assert report['executables']['dynamic']['entry']['line'] == 2
    assert report['executables']['static']['uuid'] != report['executables']['dynamic']['uuid']
    assert str(runtime) in report['executables']['static']['source_units']

    qualified = {
        'installation': {'prefix': str(prefix), 'host': {'tools': {'dsymutil': {'path': tools['dsymutil']}}}},
        'artifacts': {
            'debug': report,
            'provider.o': verify_macho(project / 'provider.o', 'object'),
            **{name: verify_macho(project / name, 'executable') for name in debug.ROUTES},
        },
        'commands': commands,
    }
    retained = tmp_path / 'Retained artifacts'
    archived = retained / 'consumer'
    shutil.copytree(project, archived)
    debug.verify_retained(retained, 'consumer/', qualified)

    static_dwarf = archived / 'static.dSYM/Contents/Resources/DWARF/static'
    dynamic_dwarf = archived / 'dynamic.dSYM/Contents/Resources/DWARF/dynamic'
    shutil.copyfile(static_dwarf, dynamic_dwarf)
    qualified['artifacts']['debug']['executables']['dynamic']['dwarf']['sha256'] = verify_macho(
        dynamic_dwarf, 'debug_info')['sha256']
    with pytest.raises(ValueError, match='executable and dSYM UUIDs differ'):
        debug.verify_retained(retained, 'consumer/', qualified)


def test_debug_verification_requires_expected_compile_units_and_source_row():
    expected = (Path("/Relocated SDK's examples/main.m"),)
    with pytest.raises(ValueError, match='exactly its installed source units'):
        debug.compile_units('Verifying unit: 1 / 1, "/Elsewhere/main.m"\nNo errors.', expected)
    lookup = '''
0x00000030: DW_TAG_subprogram
              DW_AT_name ("main")
              DW_AT_decl_file ("/Relocated SDK's examples/main.m")
              DW_AT_decl_line (42)
Line info: file 'main.m', line 43, column 0, start file 'main.m', start line 42
'''
    assert debug.source_location(lookup, '0x1234', expected[0])['line'] == 43
    with pytest.raises(ValueError, match='did not resolve to installed'):
        debug.source_location(lookup.replace("file 'main.m'", "file 'provider.m'"), '0x1234', expected[0])


def test_recorded_dyld_path_rejects_other_images_with_the_same_name():
    from scripts.objc3c_toolchain.darwin_sdk_arc import recorded_library

    library = Path('/private/tmp/Relocated SDK/lib/libexample.dylib')
    expected = 'dyld[87]: <UUID> /tmp/consumer/../Relocated SDK/lib/libexample.dylib'
    unexpected = 'dyld[87]: <UUID> /tmp/ambient/libexample.dylib'
    assert recorded_library(expected, library)
    assert not recorded_library(unexpected, library)
    assert not recorded_library(expected + '\n' + unexpected, library)
