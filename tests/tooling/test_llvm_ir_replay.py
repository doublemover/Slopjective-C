"""Controls for relocating an authored split optimizer witness."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from scripts.objc3c_toolchain.binary_packages import digest, write_json
from scripts.objc3c_toolchain.compiler_instrumentation import loaded_graph
from scripts.objc3c_toolchain.linux_host import native_loader
from scripts.objc3c_toolchain.llvm_ir import corpus, link_arguments, module_facts, split_unit_stages
from scripts.objc3c_toolchain.llvm_ir_execution import Execution
from scripts.objc3c_toolchain.llvm_ir_inventory import verify as verify_inventory
from scripts.objc3c_toolchain.llvm_ir_replay import canonical_ir, original_command, replay, retained
from scripts.objc3c_toolchain.llvm_tools import identity
from scripts.objc3c_toolchain.sanitizer_policy import strict_environment


ROOT = Path(__file__).resolve().parents[2]


def test_relocated_ir_only_normalizes_the_module_identifier(tmp_path):
    original, relocated = tmp_path / 'original.ll', tmp_path / 'relocated.ll'
    original.write_text("; ModuleID = '/original/module.bc'\nsource_filename = \"fixture\"\n; retained comment\n")
    relocated.write_text(original.read_text().replace('/original/', '/new path/'))
    assert digest(original) != digest(relocated)
    assert canonical_ir(original) == canonical_ir(relocated)
    relocated.write_text(relocated.read_text().replace('retained comment', 'changed comment'))
    assert canonical_ir(original) != canonical_ir(relocated)


def test_retained_replay_artifact_rejects_links_and_changed_bytes(tmp_path):
    source = tmp_path / 'fixture.ll'
    source.write_text('define i32 @main() { ret i32 0 }\n')
    alias = tmp_path / 'linked.ll'
    alias.symlink_to(source)
    with pytest.raises(ValueError, match='escaped'):
        retained(tmp_path, Path('linked.ll'), digest(source))
    with pytest.raises(ValueError, match='differs from its SHA-256'):
        retained(tmp_path, Path('fixture.ll'), 'a'*64)


@pytest.mark.parametrize('field,value', [('argv', ['/bin/false']), ('cwd', '/different-workspace'),
                                         ('expected_outputs', []), ('exit_code', 1), ('timed_out', True)])
def test_replay_rejects_a_relabelled_producer_command(tmp_path, field, value):
    output = tmp_path / 'baseline.bc'
    argv = ['/tools/opt', '-passes=verify', '/inputs/valid.ll', '-o', str(output)]
    record = {'name': 'verify-input', 'argv': argv, 'cwd': str(tmp_path), 'stage': 'input-verifier',
              'expected_exit_code': 0, 'exit_code': 0, 'timed_out': False,
              'expected_outputs': [str(output)], 'outputs': {str(output): 'a'*64}}
    assert original_command(record, argv, tmp_path, [output], stage='input-verifier') == record
    with pytest.raises(ValueError, match='differs from its exact producer recipe'):
        original_command({**record, field: value}, argv, tmp_path, [output], stage='input-verifier')


def test_native_authored_case_replays_from_a_relocated_receipt(tmp_path):
    sdk, llvm = (os.environ.get(key) for key in ('OBJC3_TEST_LLVM_REPLAY_SDK', 'OBJC3_TEST_LLVM_REPLAY_BOOTSTRAP'))
    if not sdk or not llvm:
        pytest.skip('requires a local ObjC3 SDK and LLVM tools for the native replay smoke')
    sdk_bin, llvm_bin = Path(sdk).resolve() / 'bin', Path(llvm).resolve() / 'bin'
    tools = {key: sdk_bin / key for key in ('clang++', 'ld.lld')}
    tools.update({key: llvm_bin / key for key in ('opt', 'llvm-dis', 'llc', 'llvm-dwarfdump')})
    symbolizer = llvm_bin / 'llvm-symbolizer'
    runtime = Path(sdk).resolve() / 'lib/libobjc3_runtime_services.a'
    objc_runtime = (Path(sdk).resolve() / 'lib/libobjc.so').resolve(strict=True)
    target = corpus(ROOT)['target']
    case = next(case for case in corpus(ROOT)['cases'] if case['name'] == 'guard-cleanup')
    optimization, name = 'O2', 'guard-cleanup-O2'
    path, work = tmp_path / 'producer', tmp_path / 'producer' / name
    source = work / 'sources' / case['sources'][0]
    source.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / 'tests/clang_foundation' / source.name, source)
    units = work / 'unit-0'
    units.mkdir()
    runtime_inputs = {'service_archive': str(runtime), 'objc_runtime': str(objc_runtime)}
    report = {'schema': 'objc3c.llvm-ir-qualification.v1', 'status': 'PASS', 'target': target,
              'revision': subprocess.check_output(['git', '-C', ROOT, 'rev-parse', 'HEAD'], text=True).strip(),
              'inputs': {str(p): digest(p) for p in (runtime, objc_runtime, ROOT / 'toolchains/llvm/ir-corpus.json')},
              'runtime': runtime_inputs, 'cases': []}
    executor = Execution(path, strict_environment(tools['clang++'], symbolizer, base={}), report)
    run = executor.run
    # This fixture exercises exact byte binding with available Linux release tools.
    # It makes no claims about the instrumented development producer build graph.
    owner = {'schema': 'objc3c.llvm-development-tools-receipt.v1', 'status': 'PASS',
             'source_build_id': 'native-replay-test', 'build_config_digest': '0'*64, 'tools': {}}
    loader = native_loader()
    for key, tool in tools.items():
        graph = loaded_graph(tool, loader, [], run=lambda suffix, cmd: run('fixture-'+key+'-'+suffix, cmd))
        owner['tools'][key] = {'path': str(tool), 'sha256': digest(tool), 'loaded_graph': graph}
    owner['identity'] = identity(owner)
    write_json(path / 'tools.json', owner)
    report['tool_identity'] = owner['identity']
    report['split_replay'] = {'tool_receipt_sha256': digest(path / 'tools.json'),
                              'symbolizer': {'path': str(symbolizer), 'sha256': digest(symbolizer)}}
    flags = ['--no-default-config', '--target='+target, '-x', 'objective-c++', '-std=c++20', '-O2', '-g',
             '-fblocks', '-fexceptions', '-fobjc-exceptions', '-fobjc-version=3', '-fobjc-runtime=gnustep-2.2']
    tag = name+'-0-'
    run(tag+'cc1', [tools['clang++'], *flags, '-###', '-c', source])
    raw, production_ir = units / 'frontend.ll', units / 'production.ll'
    run(tag+'frontend-ir', [tools['clang++'], *flags, '-Xclang', '-disable-llvm-passes', '-S', '-emit-llvm',
                            source, '-o', raw], outputs=[raw], stage='frontend-lowering')
    for label, argv, outputs, stage in split_unit_stages(tools, units, target, optimization, case['ownership']):
        run(tag+label, argv, outputs=outputs, stage=stage)
    run(tag+'production-ir', [tools['clang++'], *flags, '-S', '-emit-llvm', source, '-o', production_ir],
        outputs=[production_ir], stage='frontend-lowering')
    run(tag+'production-verifier', [tools['opt'], '-passes=verify', '-disable-output', production_ir], stage='input-verifier')
    production_obj = units / 'production.o'
    run(tag+'production-object', [tools['clang++'], *flags, '-c', source, '-o', production_obj], outputs=[production_obj])
    row = {'name': name, 'status': 'PASS', 'configuration': case, 'executions': [],
           'source_artifacts': {str(source.relative_to(path)): digest(source)},
           'units': [{'source': source.name, 'status': 'PASS', 'facts': module_facts(raw.read_text(), target),
                      'artifacts': {str(p.relative_to(path)): digest(p) for p in units.iterdir()}}]}
    report['cases'].append(row)
    for route, obj in (('production', production_obj), ('split', units / 'split.o')):
        run(tag+route+'-dwarf', [tools['llvm-dwarfdump'], '--verify', obj], stage='debug')
        binary, label = work / (route+'.bin'), name+'-'+route+'-'
        run(label+'link', link_arguments(tools, target, [obj], runtime, objc_runtime, binary), outputs=[binary])
        graph = loaded_graph(binary, loader, [], required=(objc_runtime,), run=lambda suffix, cmd: run(label+suffix, cmd))
        run(label+'oracle', [binary], stage='runtime-oracle')
        run(label+'dwarf', [tools['llvm-dwarfdump'], '--verify', binary], stage='debug')
        run(label+'line-tables', [tools['llvm-dwarfdump'], '--debug-line', binary], stage='debug')
        row['executions'].append({'route': route, 'status': 'PASS', 'binary_sha256': digest(binary), 'loaded_graph': graph})
    row['inventory'] = verify_inventory(case, optimization, row, report['commands'])
    executor.save()
    relocated = path.rename(tmp_path / 'transported evidence with spaces')
    pinned = relocated / 'qualification.json'
    development_bin, foundation_bin = tmp_path / 'development/bin', tmp_path / 'foundation/bin'
    for destination, names in ((development_bin, ('opt', 'llvm-dis')),
                               (foundation_bin, ('clang++', 'ld.lld', 'llc', 'llvm-dwarfdump'))):
        destination.mkdir(parents=True)
        for tool in names:
            try:
                os.link(tools[tool].resolve(), destination / tool)
            except OSError:
                shutil.copy2(tools[tool], destination / tool)
    shared_runtime = tmp_path / 'runtimes' / objc_runtime.name
    shared_runtime.parent.mkdir()
    copied_runtime = shared_runtime.parent / runtime.name
    shutil.copyfile(runtime, copied_runtime)
    shutil.copyfile(objc_runtime, shared_runtime)
    result = replay(ROOT, pinned, digest(pinned), name, tmp_path / 'new replay', development_bin=development_bin,
                    foundation_bin=foundation_bin, runtime=copied_runtime, objc_runtime=shared_runtime)
    assert result['status'] == 'PASS' and len(result['artifact_comparisons']) == 5
    assert result['oracle']['producer_log_sha256'] == result['oracle']['replay_log_sha256']
    assert all(comparison['equal'] for comparison in result['artifact_comparisons'])
    assert result['stages'][0]['producer_argv'] != result['commands'][len(tools)]['argv']
    frontend = relocated / name / 'unit-0/frontend.ll'
    frontend.write_text(frontend.read_text() + '; changed after original qualification\n')
    with pytest.raises(ValueError, match='differs from its SHA-256'):
        replay(ROOT, pinned, digest(pinned), name, tmp_path / 'rejected replay')
    assert not (tmp_path / 'rejected replay').exists()
