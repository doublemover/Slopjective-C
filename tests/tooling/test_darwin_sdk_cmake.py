from pathlib import Path
import shlex
import shutil
import subprocess

import pytest

from scripts.objc3c_toolchain import darwin_sdk_cmake as consumer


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
