import os
from pathlib import Path
import shlex
import shutil
import subprocess

import pytest

from scripts.objc3c_toolchain import darwin_sdk_cmake as consumer
from scripts.objc3c_toolchain.darwin_sdk_driver import driver_command


PROFILE = {'profile': 'macos-arm64-registration-experimental', 'target': 'arm64-apple-macos15.0',
           'compiler_runtime_flag': '-fobjc-runtime=gnustep-2.99', 'resource_dir': 'lib/clang/23'}


def installed_command(prefix, args):
    return driver_command(prefix, PROFILE, Path('/MacOSX.sdk'), Path('/Xcode/bin/ld'), args, 'dynamic')


@pytest.mark.parametrize('args', [
    ['-MD', '-MT', 'probe.o', '-MF', 'probe.d', '-o', 'probe.o', '-c', 'testCCompiler.c'],
    ['-x', 'objective-c', '-std=c17', '-c', 'testObjCCompiler.m', '-o', 'probe.o'],
    ['main.m.o', 'value.c.o', '-o', 'objc3-sample'],
])
def test_cmake_host_architecture_preserves_installed_driver_command(tmp_path, args):
    expected = installed_command(tmp_path, args)
    for position in (0, 1, len(args)):
        command = installed_command(tmp_path, args[:position] + ['-arch', 'arm64'] + args[position:])
        assert command == expected
        assert command.count('--target=arm64-apple-macos15.0') == 1
    assert installed_command(tmp_path, ['-arch', 'arm64', '-isysroot', '/MacOSX.sdk', *args]) == expected


@pytest.mark.parametrize('args', [
    ['-arch'], ['-arch', 'x86_64'], ['-arch', 'arm64e'], ['-arch=arm64'],
    ['-arch', 'arm64', '-arch', 'arm64'], ['-arch', 'arm64', '-arch', 'x86_64'],
    ['-arch', 'x86_64', '-arch', 'arm64'], ['-arch', 'arm64', '--target=x86_64-apple-macos15.0'],
    ['-arch', 'arm64', '-isysroot', '/another.sdk'], ['-isysroot'],
    ['-isysroot', '/MacOSX.sdk', '-isysroot', '/MacOSX.sdk'],
])
def test_cmake_architecture_does_not_allow_target_overrides(tmp_path, args):
    with pytest.raises(ValueError, match='overrides the installed'):
        installed_command(tmp_path, ['unit.o', *args])


def test_cmake_c17_invocation_emits_arm64_object(tmp_path):
    prefix = Path(os.environ.get('OBJC3C_BOOTSTRAP_LLVM_ROOT', '/missing'))
    if not (prefix / 'bin/clang').is_file():
        pytest.skip('requires the LLVM bootstrap compiler with the AArch64 backend')
    sdk = tmp_path / 'Apple SDK'
    sdk.mkdir()
    source = consumer.PAYLOAD[f'{consumer.EXAMPLE}/value.c']
    args = ['-arch', 'arm64', '-isysroot', str(sdk), '-std=c17', '-Wall', '-Wextra', '-Werror',
            '-MD', '-MT', 'value.c.o', '-MF', 'value.c.o.d', '-o', 'value.c.o', '-c', str(source)]
    command = driver_command(prefix, PROFILE, sdk, prefix / 'bin/ld64.lld', args, 'dynamic')
    subprocess.run(command, cwd=tmp_path, check=True, capture_output=True)
    assert consumer.verify_macho(tmp_path / 'value.c.o', 'object')['format'] == 'Mach-O arm64'


def test_installed_cmake_toolchain_builds_and_installs_a_mixed_language_project(tmp_path):
    tools = {name: shutil.which(name) for name in ('cmake', 'ninja', 'clang')}
    if not all(tools.values()):
        pytest.skip('CMake, Ninja and Clang are required for the standalone project test')

    sdk = tmp_path / 'Relocated test SDK'
    toolchain = sdk / consumer.TOOLCHAIN
    toolchain.parent.mkdir(parents=True)
    shutil.copyfile(consumer.PAYLOAD[consumer.TOOLCHAIN], toolchain)
    (sdk / 'objc3-sdk.json').write_text('{}\n')
    driver = sdk / 'bin/objc3c'
    driver.parent.mkdir()
    # Stock Clang checks real build graph and installation behavior on Linux.
    driver.write_text('#!/bin/sh\nexec ' + shlex.quote(tools['clang']) + ' "$@"\n')
    driver.chmod(0o755)
    source, build, install = (tmp_path / name for name in ('Source project', 'Build tree', 'Staged app'))
    source.mkdir()
    for name in ('CMakeLists.txt', 'value.c'):
        shutil.copyfile(consumer.PAYLOAD[f'{consumer.EXAMPLE}/{name}'], source / name)
    (source / 'main.m').write_text('int project_value(int);\nint main(void) { return project_value(40) != 42; }\n')
    current = tmp_path / 'current'
    current.symlink_to(sdk, target_is_directory=True)
    cmake = tools['cmake']
    base = [cmake, '-S', source, '-G', 'Ninja', '-DCMAKE_MAKE_PROGRAM=' + tools['ninja'],
            '-DCMAKE_TOOLCHAIN_FILE=' + str(current / consumer.TOOLCHAIN)]
    rejected = subprocess.run([*base, '-B', tmp_path / 'Wrong target', '-DCMAKE_OSX_ARCHITECTURES=x86_64'],
                              text=True, capture_output=True)
    assert rejected.returncode and 'selected by the installed Objective-C 3 driver' in rejected.stderr
    subprocess.run([*base, '-B', build, '-DCMAKE_INSTALL_PREFIX=' + str(install),
                    '-DCMAKE_EXPORT_COMPILE_COMMANDS=ON'], check=True, capture_output=True)
    built = subprocess.run([cmake, '--build', build, '--verbose'], check=True, text=True, capture_output=True)
    objects = consumer.compile_inventory(build / 'compile_commands.json', source, build, driver)
    assert consumer.used_driver_link(built.stdout, driver, objects)
    assert not consumer.used_driver_link(built.stdout.replace(str(driver), tools['clang']), driver, objects)
    subprocess.run([cmake, '--install', build], check=True, capture_output=True)
    relocated = tmp_path / 'Relocated application'
    install.rename(relocated)
    shutil.rmtree(build)
    subprocess.run([relocated / 'bin' / consumer.EXECUTABLE], check=True)
