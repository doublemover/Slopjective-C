"""Adversarial receipts and process controls for the native LLVM assurance lane."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import struct
import sys
import time

import pytest

from scripts.objc3c_toolchain.llvm_ir import corpus, instruction_body, link_thinlto, module_facts, pipeline_options
from scripts.objc3c_toolchain import llvm_ir_execution as execution_owner
from scripts.objc3c_toolchain.llvm_ir_execution import Execution, StageFailure, classify, command
from scripts.objc3c_toolchain.llvm_ir_inventory import (THINLTO_MACHINE_VERIFIER, THINLTO_MACHINE_VERIFIER_TRACE,
                                                       stages, thinlto_checks, verify as verify_inventory)
from scripts.objc3c_toolchain.llvm_reduce import interesting, matches, validate
from scripts.objc3c_toolchain.llvm_tools import verify_installation
from scripts.objc3c_toolchain.sanitizer_policy import strict_environment

ROOT = Path(__file__).resolve().parents[2]


def module(*, optnone=False):
    return ('target triple = "x86_64-unknown-linux-gnu"\n'
            'target datalayout = "e-m:e-p:64:64"\n'
            'define i32 @main() #0 {\n  ret i32 0, !dbg !4\n}\n'
            'attributes #0 = { '+('optnone noinline' if optnone else 'nounwind')+' }\n')


def test_installed_ir_reuses_the_exact_sdk_and_checks_both_executable_routes(tmp_path):
    from scripts.objc3c_toolchain.binary_packages import digest
    from scripts.objc3c_toolchain.llvm_installed_ir import qualify

    selected = os.environ.get('OBJC3_TEST_NATIVE_REUSE_SDK')
    if not selected:
        pytest.skip('requires the exact installed Linux preview')
    sdk = Path(selected)
    seal = json.loads((sdk / 'objc3-sdk.json').read_text())['seal_sha256']
    with pytest.raises(ValueError, match='identity mismatch'):
        qualify(sdk, tmp_path / 'wrong-seal', seal_sha256='0'*64)
    assert not (tmp_path / 'wrong-seal').exists()
    evidence = tmp_path / 'retained IR evidence with spaces'
    report = qualify(sdk, evidence, seal_sha256=seal)
    assert report['status'] == 'PASS' and report['sdk']['seal_sha256'] == seal
    assert len(report['cases']) == 7
    for row in report['cases']:
        assert row['routes']['driver']['observation'] == row['routes']['backend']['observation']
    commands = [row for row in report['commands'] if '-verify-machineinstrs' in row['argv']]
    assert len(commands) == 14 and {row['argv'][0] for row in commands} == {str(sdk.resolve() / 'bin/llc')}
    assert report['tools']['objc3c'] == {'path': str(sdk.resolve() / 'bin/objc3c'),
                                       'sha256': digest(sdk / 'bin/objc3c')}
    imported, = (row for row in report['cases'] if row['transport'] == 'interface')
    assert imported['modules']['consumer']['instruction_bodies_changed']
    case_name = imported['name']
    work = evidence / case_name
    assert not (work / 'provider.mm').exists() and not (work / 'oracle.h').exists()
    native = imported['interface']
    assert set(native['artifacts']) == {f'{case_name}/{name}' for name in
                                        ('oracle.Provider.objc3i', 'oracle.Provider.objc3i.json')}
    assert set(native['retained_provider']) == {f'retained-provider/{case_name}/{name}' for name in
                                                ('provider.mm', 'oracle.h')}
    for relative, signature in {**native['artifacts'], **native['retained_provider'], **native['records']}.items():
        assert digest(evidence / relative) == signature
    assert set(native['records']) == {f'{case_name}/{phase}.dependencies.json' for phase in
                                      ('frontend', 'optimized', 'driver')}
    for filename in native['records']:
        selected, = json.loads((evidence / filename).read_text())['modules']
        assert {key: selected[key] for key in native['lock']} == native['lock']


def test_corpus_keeps_authored_oracles_and_lowering_transports():
    document = corpus(ROOT)
    assert len(document['cases']) == 11
    assert {row['transport'] for row in document['cases']} == {'source', 'pch', 'interface'}
    assert sum(row.get('thinlto', False) for row in document['cases']) == 3
    assert {'arc', 'mrc'} == {row['ownership'] for row in document['cases']}
    assert {'c17', 'c++20', 'c++23'} == {row['standard'] for row in document['cases']}
    cases = {row['name']: row for row in document['cases']}
    for transport in ('source', 'pch'):
        row = cases['borrowed-packed-' + transport]
        assert row['transport'] == transport and row['language'] == 'objective-c++'
        assert row['sources'] == ['carrier-record-native.m', 'ownership-callable.mm']
    assert cases['packed-record-pch']['marker'] == 'OBJC3_IR_ASSURANCE_PACKED_RECORDS'


def test_module_facts_reject_an_optimizer_with_no_work():
    assert module_facts(module(), 'x86_64-unknown-linux-gnu', require_optimizable=True)['optimizable_definitions'] == 1
    with pytest.raises(ValueError, match='all-optnone'):
        module_facts(module(optnone=True), 'x86_64-unknown-linux-gnu', require_optimizable=True)
    assert module_facts(module(optnone=True), 'x86_64-unknown-linux-gnu')['definitions'] == 1
    with pytest.raises(ValueError, match='declared target'):
        module_facts(module(), 'aarch64-unknown-linux-gnu')
    assert instruction_body(module()) == instruction_body(module().replace('!4', '!999'))
    assert instruction_body(module()) != instruction_body(module().replace('ret i32 0', 'ret i32 7'))


def test_arc_uses_clangs_exact_extension_points_and_size_uses_supported_pipeline():
    assert pipeline_options('O0', 'arc') == ['-passes=default<O0>', '-verify-each']
    assert pipeline_options('O2', 'mrc') == ['-passes=default<O2>', '-verify-each']
    expected = ['-passes=default<O2>', '-verify-each',
                '-passes-ep-pipeline-start=function(objc-arc-expand)',
                '-passes-ep-scalar-optimizer-late=objc-arc']
    assert pipeline_options('O2', 'arc') == expected
    assert pipeline_options('Os', 'arc') == expected
    with pytest.raises(ValueError):
        pipeline_options('experimental', 'arc')


def test_llvm_cannot_silently_ignore_a_bad_extension(tmp_path):
    runner, _ = execution(tmp_path)
    with pytest.raises(StageFailure, match='ignored an invalid pipeline extension'):
        runner.run('ignored-pass', [sys.executable, '-c',
            'print("Could not parse -passes-ep-pipeline-start pipeline: unknown pass")'])


def execution(tmp_path):
    report = {'status': 'running'}
    return Execution(tmp_path, {'PATH': os.defpath, 'LC_ALL': 'C'}, report, timeout=2), report


def test_default_execution_uses_host_deadline_and_measures_command_resources(tmp_path):
    report = {}
    runner = Execution(tmp_path, dict(os.environ), report)
    runner.run('normal', [sys.executable, '-c', 'print("complete")'])
    row, = report['commands']
    assert row['exit_code'] == 0 and not row['timed_out']
    assert row['cpu_seconds'] >= 0 and row['peak_process_rss_kib'] > 0


def test_missing_outputs_and_stale_outputs_fail_closed(tmp_path):
    runner, report = execution(tmp_path)
    with pytest.raises(StageFailure, match='missing or empty'):
        runner.run('missing', [sys.executable, '-c', 'pass'], outputs=[tmp_path / 'absent.o'])
    assert report['commands'][0]['exit_code'] == 0
    assert report['commands'][0].get('status') != 'PASS'
    stale = tmp_path / 'stale.o'
    stale.write_bytes(b'old object')
    with pytest.raises(StageFailure, match='stale output'):
        runner.run('stale', [sys.executable, '-c', 'pass'], outputs=[stale])
    assert stale.read_bytes() == b'old object'


def test_crashes_timeouts_unknown_passes_and_missing_tools_are_not_success(tmp_path):
    runner, report = execution(tmp_path)
    with pytest.raises(StageFailure) as timeout:
        runner.run('timeout', [sys.executable, '-c', 'import time; time.sleep(10)'], timeout=.1)
    assert timeout.value.classification == 'timeout'
    assert report['commands'][-1]['timed_out']
    with pytest.raises(StageFailure) as missing:
        runner.run('absent-tool', [tmp_path / 'no-opt'])
    assert missing.value.classification == 'infrastructure'
    with pytest.raises(StageFailure) as crash:
        runner.run('crash', [sys.executable, '-c', 'import os,signal; os.kill(os.getpid(),signal.SIGKILL)'],
                   stage='frontend-lowering')
    assert crash.value.classification == 'frontend-crash'
    assert classify('backend-verifier', -6, 'Bad machine code: bad PHI') == 'backend-verifier'
    assert classify('pass-verifier', -6, 'Broken module found') == 'pass-verifier'
    assert classify('input-verifier', 1, 'input module is broken') == 'invalid-ir'


def test_timeout_kills_children_that_create_separate_ninja_style_process_groups(tmp_path):
    child_pid = tmp_path / 'child.pid'
    parent = ('import os,subprocess,sys,time;'
        'p=subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"],'
        'preexec_fn=lambda:os.setpgid(0,0));'
        f'open({str(child_pid)!r},"w").write(str(p.pid));'
        'time.sleep(60)')
    row = command([sys.executable, '-c', parent], cwd=tmp_path,
        environment={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'},
        log=tmp_path / 'timeout.log', timeout=.5)
    assert row['timed_out'] and row['exit_code'] == 124
    pid = int(child_pid.read_text())
    for _ in range(50):
        try:
            value = Path('/proc', str(pid), 'stat').read_text()
            running = value[value.rfind(')') + 2:].split()[0] != 'Z'
        except FileNotFoundError:
            running = False
        if not running:
            break
        time.sleep(.02)
    assert not running


def test_job_limited_command_measures_its_own_resources_and_separates_diagnostics(tmp_path):
    output, errors = tmp_path / 'output.log', tmp_path / 'errors.log'
    row = command([sys.executable, '-c', 'import sys; print("result"); print("diagnostic", file=sys.stderr)'],
                  cwd=tmp_path, environment=dict(os.environ), log=output, timeout=None, stderr_log=errors)
    assert row['exit_code'] == 0 and not row['timed_out']
    assert row['seconds'] > 0 and row['cpu_seconds'] >= 0 and row['peak_process_rss_kib'] > 0
    assert output.read_text() == 'result\n' and errors.read_text() == 'diagnostic\n'


def test_interruption_kills_and_reaps_the_detached_command_session(tmp_path, monkeypatch):
    class Process:
        pid = 31415
        calls = 0
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def wait(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                raise KeyboardInterrupt
            return -9
    process, killed = Process(), []
    monkeypatch.setattr(execution_owner.subprocess, 'Popen', lambda *args, **kwargs: process)
    monkeypatch.setattr(execution_owner, '_kill_session', killed.append)
    with pytest.raises(KeyboardInterrupt):
        command(['compiler'], cwd=tmp_path, environment={},
                log=tmp_path / 'interrupted.log', timeout=30)
    assert killed == [process.pid] and process.calls == 2


def elf(runpath: str, capacity: int, tag: int = 29) -> bytes:
    """Small ELF64 with dynamic/string sections, plus observable code payload."""
    encoded = runpath.encode()
    assert len(encoded) < capacity
    data = bytearray(288 + capacity + 16)
    data[:6] = b'\x7fELF\x02\x01'
    struct.pack_into('<Q', data, 40, 64)
    struct.pack_into('<HH', data, 58, 64, 3)
    struct.pack_into('<IIQQQQIIQQ', data, 128, 0, 6, 0, 0, 256, 32, 2, 0, 8, 16)
    struct.pack_into('<IIQQQQIIQQ', data, 192, 0, 3, 0, 0, 288, capacity, 0, 0, 1, 0)
    struct.pack_into('<QQ', data, 256, tag, 0)
    data[288:288+len(encoded)] = encoded
    data[-16:] = b'code-must-match!!'
    return bytes(data)


def test_install_identity_allows_only_exact_cmake_runpath_transition(tmp_path):
    expected = '$ORIGIN/../lib:$ORIGIN/../lib/x86_64-unknown-linux-gnu'
    before = expected+':'+str(tmp_path / 'build/lib')+':'
    capacity = len(before.encode()) + 1
    canonical, installed = tmp_path / 'build.elf', tmp_path / 'installed.elf'
    canonical.write_bytes(elf(before, capacity, 15))
    installed.write_bytes(elf(expected, capacity, 15))
    assert verify_installation(canonical, installed, tmp_path / 'build')['status'] == 'PASS'
    data = bytearray(installed.read_bytes())
    data[-1] ^= 1
    installed.write_bytes(data)
    with pytest.raises(ValueError, match='outside its exact'):
        verify_installation(canonical, installed, tmp_path / 'build')
    installed.write_bytes(elf('/tmp/unowned', capacity, 15))
    with pytest.raises(ValueError, match='RPATH transition'):
        verify_installation(canonical, installed, tmp_path / 'build')


def test_install_identity_rejects_lower_precedence_runpath(tmp_path):
    expected = '$ORIGIN/../lib:$ORIGIN/../lib/x86_64-unknown-linux-gnu'
    before = expected+':'+str(tmp_path / 'build/lib')+':'
    capacity = len(before.encode()) + 1
    canonical, installed = tmp_path / 'build.elf', tmp_path / 'installed.elf'
    canonical.write_bytes(elf(before, capacity))
    installed.write_bytes(elf(expected, capacity))
    with pytest.raises(ValueError, match='RPATH transition'):
        verify_installation(canonical, installed, tmp_path / 'build')


def test_install_identity_preserves_old_dtag_rpath_precedence(tmp_path):
    expected = '$ORIGIN/../lib:$ORIGIN/../lib/x86_64-unknown-linux-gnu'
    before = expected+':'+str(tmp_path / 'build/lib')+':'
    capacity = len(before.encode()) + 1
    canonical, installed = tmp_path / 'build.elf', tmp_path / 'installed.elf'
    canonical.write_bytes(elf(before, capacity, 15))
    installed.write_bytes(elf(expected, capacity, 15))
    result = verify_installation(canonical, installed, tmp_path / 'build')
    assert result['status'] == 'PASS' and result['dynamic_tag'] == 'RPATH'


def test_clean_foundation_admission_does_not_require_unbuilt_development_tools(tmp_path, monkeypatch):
    from scripts.objc3c_toolchain import llvm_tools
    inventory = tmp_path / 'toolchains/llvm/assurance-tools.json'
    inventory.parent.mkdir(parents=True)
    inventory.write_bytes((ROOT / 'toolchains/llvm/assurance-tools.json').read_bytes())
    build, stage = tmp_path / 'build', tmp_path / 'stage'
    build.mkdir()
    stage.mkdir()
    plan = {'paths': {'build': str(build), 'stage': str(stage)}, 'source_build_id': 'current'}
    plans = {'configure': plan, 'build': {}, 'test': {'follow_up_commands': [['native-unit']]}, 'stage': {}}
    report = {'status': 'passed', 'source_identity': 'current',
              'phases': [{'phase': phase, 'exit_code': 0} for phase in ('configure', 'build', 'test', 'stage', 'test')]}
    (build / 'foundation-build-report.json').write_text(json.dumps(report))
    monkeypatch.setattr(llvm_tools, 'build_plans', lambda *args, **kwargs: plans)
    monkeypatch.setattr(llvm_tools, 'verify_effective_configuration', lambda value: {})
    assert llvm_tools.foundation(tmp_path)[0] == plan
    with pytest.raises(FileNotFoundError):
        llvm_tools.selected(tmp_path)
    report['phases'].pop()
    (build / 'foundation-build-report.json').write_text(json.dumps(report))
    with pytest.raises(ValueError, match='complete matching foundation'):
        llvm_tools.foundation(tmp_path)


def test_campaign_uses_exact_prepared_receipt_before_building_only_support_targets(tmp_path, monkeypatch):
    from scripts.objc3c_toolchain import llvm_campaign as campaign

    output = tmp_path / 'out/evidence'
    receipt = tmp_path / 'tools.json'
    receipt.write_text('{}')
    with pytest.raises(ValueError, match='matching prepared foundation'):
        campaign.qualify(tmp_path, output, tools_receipt=receipt)
    assert not output.exists()

    build = tmp_path / 'build'
    build.mkdir()
    (build / 'foundation-build-report.json').write_text('{}')
    plan = {'source_build_id': 'exact-source', 'build_config_digest': 'exact-config',
            'paths': {'stage': str(tmp_path / 'stage'), 'build': str(build)},
            'host_environment': {'cmake_path': '/owned/cmake', 'ninja_path': '/owned/ninja',
                                 'bootstrap_root': '/owned/bootstrap'}}
    monkeypatch.setattr(campaign.subprocess, 'check_output', lambda *args, **kwargs: 'a'*40)
    monkeypatch.setattr(campaign, 'admit_foundation', lambda *_: (plan, {}))
    monkeypatch.setattr(campaign, 'build_foundation', lambda *args, **kwargs: pytest.fail('reused foundation rebuilt'))
    calls = []

    def admit(repo, *, run, receipt):
        calls.append(receipt)
        return {'identity': 'verified-graph'}, {}, {}

    class ReachedSupportBuild(RuntimeError):
        pass

    def build_support(self, name, command, **kwargs):
        assert calls == [receipt]
        assert name == 'development-tools' and 'SupportTests' in command
        assert not {'opt', 'llvm-dis', 'llvm-reduce'} & set(command)
        raise ReachedSupportBuild

    monkeypatch.setattr(campaign, 'qualify_tools', admit)
    monkeypatch.setattr(campaign.Execution, 'run', build_support)
    with pytest.raises(ReachedSupportBuild):
        campaign.qualify(tmp_path, output, prepared=True, tools_receipt=receipt)
    prepared = json.loads((output / 'qualification.json').read_text())
    assert prepared['reused_development_tools']['identity'] == 'verified-graph'


def spec():
    env = strict_environment(Path(sys.executable), Path('/usr/bin/false'))
    return {'schema': 'objc3c.llvm-interestingness.v1', 'timeout_seconds': 1,
            'tools': {sys.executable: 'unused'}, 'inputs': {}, 'environment': env,
            'commands': [{'name': 'specific-failure', 'argv': [sys.executable, '-c',
                'print("intended verifier signature"); raise SystemExit(3)']}],
            'failure': {'kind': 'diagnostic', 'stage': 'specific-failure', 'exit_code': 3,
                        'contains': ['intended verifier signature']}}


def test_reducer_rejects_unrelated_failures_crashes_and_timeouts():
    failure = spec()['failure']
    assert matches(failure, {'exit_code': 3, 'timed_out': False}, 'intended verifier signature')
    for result, text in [({'exit_code': 1, 'timed_out': False}, 'intended verifier signature'),
                         ({'exit_code': 3, 'timed_out': True}, 'intended verifier signature'),
                         ({'exit_code': 3, 'timed_out': False}, 'unrelated failure'),
                         ({'exit_code': 3, 'timed_out': False}, 'intended verifier signature\nerror: expected token')]:
        assert not matches(failure, result, text)


def test_interestingness_executes_bound_signature_and_rejects_tool_substitution(tmp_path):
    from scripts.objc3c_toolchain.binary_packages import digest
    document = spec()
    document['tools'][sys.executable] = digest(Path(sys.executable))
    candidate = tmp_path / 'input.ll'
    candidate.write_text('original retained')
    assert interesting(document, candidate, logs=tmp_path / 'logs')
    altered = copy.deepcopy(document)
    altered['tools'][sys.executable] = '0'*64
    with pytest.raises(ValueError, match='tool or dependency changed'):
        interesting(altered, candidate)
    altered = copy.deepcopy(document)
    altered['commands'][0]['argv'][-1] = 'print("unrelated failure"); raise SystemExit(3)'
    assert not interesting(altered, candidate)


@pytest.mark.parametrize('mutation', ('any-exit', 'no-signature', 'unbounded', 'shell', 'weak-policy', 'escaped-output'))
def test_reducer_rejects_ambiguous_specifications(mutation):
    document = spec()
    if mutation == 'any-exit':
        document['failure']['exit_code'] = 0
    elif mutation == 'no-signature':
        document['failure']['contains'] = []
    elif mutation == 'unbounded':
        document['timeout_seconds'] = 0
    elif mutation == 'shell':
        document['commands'][0]['argv'][0] = '/bin/sh'
    elif mutation == 'weak-policy':
        document['environment']['ASAN_OPTIONS'] = 'detect_leaks=0'
    elif mutation == 'escaped-output':
        document['commands'][0]['outputs'] = ['{work}/../stolen.ll']
    with pytest.raises(ValueError):
        validate(document)


def test_expensive_pilot_reports_measured_resource_constraints_without_qualification():
    from scripts.objc3c_toolchain.llvm_expensive_checks import resource_decision
    constrained = resource_decision(measured_build=100, measured_stage=50, free=199, factor=1.2, reserve=20)
    assert constrained['status'] == 'resource-constrained'
    assert constrained['estimated_required_bytes'] == 200
    assert resource_decision(measured_build=100, measured_stage=50, free=200,
                             factor=1.2, reserve=20)['status'] == 'admitted'
    with pytest.raises(ValueError):
        resource_decision(measured_build=-1, measured_stage=50, free=200, factor=1.2, reserve=20)


@pytest.mark.parametrize('mutation', ('none', 'missing-optimizer', 'wrong-route', 'missing-unit', 'failed-unit', 'duplicate-stage'))
def test_expected_inventory_rejects_missing_execution_even_with_many_commands(mutation):
    case = {'name': 'guard', 'transport': 'source', 'sources': ['main.mm']}
    commands = [{'name': name, 'status': 'PASS'} for name in stages(case, 'O2')]
    row = {'units': [{'source': 'main.mm', 'status': 'PASS'}],
           'executions': [{'route': route, 'status': 'PASS'} for route in ('production', 'split')]}
    if mutation == 'missing-optimizer':
        commands = [command for command in commands if command['name'] != 'guard-O2-0-optimizer']
        commands.extend({'name': 'unrelated-'+str(index), 'status': 'PASS'} for index in range(100))
    elif mutation == 'wrong-route':
        row['executions'][1]['route'] = 'production'
    elif mutation == 'missing-unit':
        row['units'] = []
    elif mutation == 'failed-unit':
        row['units'][0]['status'] = 'running'
    elif mutation == 'duplicate-stage':
        commands.append(commands[0])
    if mutation == 'none':
        assert verify_inventory(case, 'O2', row, commands)['status'] == 'PASS'
    else:
        with pytest.raises(ValueError):
            verify_inventory(case, 'O2', row, commands)


@pytest.mark.parametrize('missing', (None, 'thinlto.bin.index.bc', 'unit-1/thin.o.1.promote.bc',
                                    'unit-1/thin.o.2.internalize.bc', 'unit-1/thin.o.4.opt.bc',
                                    'unit-1/thinlto.bin.lto.thin.o', 'machine-verifier-trace', 'extra-opt'))
def test_thinlto_requires_every_link_artifact_and_machine_verifier(tmp_path, missing):
    executor, report = execution(tmp_path)
    binary = tmp_path / 'thinlto.bin'
    inputs = [tmp_path / f'unit-{index}/thin.o' for index in range(2)]
    for source in inputs:
        source.parent.mkdir()
        source.write_bytes(b'prelink input')
    checks = {}

    def run(name, argv, *, outputs=(), **kwargs):
        if name == 'case-O2-thinlto-link':
            assert argv[-3:] == ['-flto=thin', '-Wl,--save-temps',
                                 '-Wl,--mllvm=-verify-machineinstrs,--mllvm=-debug-pass=Structure']
            # Model a successful linker retaining all but one named output.
            # Keep unrelated files present to ensure they cannot count in its place.
            (tmp_path / 'unrelated.4.opt.bc').write_bytes(b'unrelated bitcode')
            if missing == 'extra-opt':
                (inputs[1].parent / 'thin.o.7.opt.bc').write_bytes(b'unexpected linker output')
            retained = [path for path in outputs if str(path.relative_to(tmp_path)) != missing]
            script = ('import pathlib, sys\n'
                      'for path in sys.argv[1:]: pathlib.Path(path).write_bytes(b"link output")\n')
            if missing != 'machine-verifier-trace':
                script += 'print("Verify generated machine code")\n'
            return executor.run(name, [sys.executable, '-c', script, *retained], outputs=outputs, **kwargs)
        checks[name] = argv

    link = ['clang++', '--ld-path=/matched/ld.lld', *inputs, '-o', binary]
    tools = {'opt': 'matched-opt', 'llvm-dwarfdump': 'matched-dwarfdump'}
    if missing is not None:
        expected = {'machine-verifier-trace': 'required diagnostic/control signature',
                    'extra-opt': 'unexpected ThinLTO outputs'}.get(missing, 'missing or empty required output')
        with pytest.raises(StageFailure, match=expected) as error:
            link_thinlto('case-O2', link, binary, inputs, tools, run)
        assert not checks
        if missing not in ('machine-verifier-trace', 'extra-opt'):
            assert str(tmp_path / missing) in str(error.value)
            assert str(tmp_path / missing) in report['commands'][0]['expected_outputs']
        return

    retained = link_thinlto('case-O2', link, binary, inputs, tools, run)
    assert retained.pop('index') == tmp_path / 'thinlto.bin.index.bc'
    assert len(retained) == 16
    assert checks == {f'case-O2-{label}':
                     (['matched-opt', '-passes=verify', '-disable-output', path] if path.suffix == '.bc'
                      else ['matched-dwarfdump', '--verify', path]) for label, path in retained.items()}


def test_thinlto_inventory_requires_each_named_postlink_check(tmp_path):
    case = {'name': 'case', 'transport': 'source', 'sources': ['provider.m', 'main.m'], 'thinlto': True}
    row = {'units': [{'source': source, 'status': 'PASS'} for source in case['sources']],
           'executions': [{'route': route, 'status': 'PASS'} for route in ('production', 'split', 'thinlto')]}
    expected = stages(case, 'O2')
    commands = {name: {'name': name, 'status': 'PASS'} for name in expected}
    binary = Path('case-O2/thinlto.bin')
    checks = thinlto_checks(binary, [binary.parent / f'unit-{index}/thin.o' for index in range(2)])
    artifacts = {'index': binary.with_name('thinlto.bin.index.bc'), **checks}
    outputs = {str(tmp_path / path): '0'*64 for path in (binary, *artifacts.values())}
    link = commands['case-O2-thinlto-link']
    link.update(cwd=str(tmp_path), argv=['clang++', THINLTO_MACHINE_VERIFIER],
                outputs=outputs, expected_outputs=list(outputs),
                expected_diagnostics=[THINLTO_MACHINE_VERIFIER_TRACE])
    row['thinlto_artifacts'] = {label: {'path': str(path), 'sha256': outputs[str(tmp_path / path)]}
                                for label, path in artifacts.items()}
    for label, path in checks.items():
        args = ['opt', '-passes=verify', '-disable-output'] if path.suffix == '.bc' else ['llvm-dwarfdump', '--verify']
        commands['case-O2-'+label]['argv'] = [*args, str(tmp_path / path)]
    assert verify_inventory(case, 'O2', row, list(commands.values()))['executed_stages'] == expected
    for missing in ('case-O2-thinlto-combined-preopt', 'case-O2-thinlto-unit-0-promote',
                    'case-O2-thinlto-unit-1-import', 'case-O2-thinlto-unit-1-object-dwarf'):
        with pytest.raises(ValueError, match=missing):
            verify_inventory(case, 'O2', row, [command for name, command in commands.items() if name != missing])
    assert not any('thinlto' in name for name in stages(case, 'O0'))
    for mutated in (dict.fromkeys(list(outputs)[:-1], '0'*64), {**outputs, '/extra.bc': '0'*64}):
        link['outputs'] = mutated
        with pytest.raises(ValueError, match='ThinLTO link output inventory'):
            verify_inventory(case, 'O2', row, list(commands.values()))
    link['outputs'] = outputs
    extra_stage = {'name': 'case-O2-thinlto-unit-2-opt', 'status': 'PASS'}
    with pytest.raises(ValueError, match='unexpected ThinLTO execution stage'):
        verify_inventory(case, 'O2', row, [*commands.values(), extra_stage])
    commands['case-O2-thinlto-unit-1-opt']['argv'] = commands['case-O2-thinlto-unit-0-opt']['argv']
    with pytest.raises(ValueError, match='did not consume its named link output'):
        verify_inventory(case, 'O2', row, list(commands.values()))


@pytest.mark.parametrize('change', ('runner-only', 'link-only', 'source', 'bootstrap', 'flags', 'tablegen'))
def test_debugger_reuse_cannot_cross_a_compilation_boundary(tmp_path, change):
    from scripts.objc3c_toolchain.llvm_debugger import adopt
    old = {'identity': 'old-receipt', 'build': str(tmp_path / 'old'),
           'binding': {'owner_sha256': 'old-owner', 'foundation_id': 'fork-1', 'bootstrap': 'bootstrap-1'},
           'configure': ['cmake', '-B', str(tmp_path / 'old'), '-DLLVM_USE_SANITIZER=Address;Undefined'],
           'tablegen_sha256': 'tablegen-1', 'targets': ['lldb', 'lldb-server']}
    new = copy.deepcopy(old)
    new.update(identity='new-receipt', build=str(tmp_path / 'new'))
    new['configure'][2] = new['build']
    new['binding']['owner_sha256'] = 'new-owner'
    if change == 'link-only':
        old['configure'].append('-DCMAKE_EXE_LINKER_FLAGS=-old')
        new['configure'].append('-DCMAKE_EXE_LINKER_FLAGS=-shared-libasan')
    elif change == 'source':
        new['binding']['foundation_id'] = 'fork-2'
    elif change == 'bootstrap':
        new['binding']['bootstrap'] = 'bootstrap-2'
    elif change == 'flags':
        new['configure'][-1] = '-DLLVM_USE_SANITIZER='
    elif change == 'tablegen':
        new['tablegen_sha256'] = 'tablegen-2'
    if change in ('runner-only', 'link-only'):
        reused = adopt(new, tmp_path / 'old', old)
        if change == 'runner-only':
            assert reused['configure'] == old['configure']
        else:
            assert reused['configure'][-1] == '-DCMAKE_EXE_LINKER_FLAGS=-shared-libasan'
        assert reused['identity'] == new['identity']
        assert reused['reused_build_identity'] == old['identity']
    else:
        with pytest.raises(ValueError, match='compilation recipe'):
            adopt(new, tmp_path / 'old', old)


def test_optimized_debugger_accepts_unavailable_state_but_rejects_wrong_visible_values():
    from scripts.objc3c_toolchain.llvm_optimized_debug import check_optimized_away, check_source_frame
    assert check_optimized_away('(int) optimized_away = <variable not available>\n') == 'unavailable'
    assert check_optimized_away('(int) optimized_away = <optimized out>\n') == 'unavailable'
    assert check_optimized_away('(int) optimized_away = <register rax is not available>\n') == 'unavailable'
    assert check_optimized_away('(int) optimized_away = <no location, value may have been optimized out>\n') == 'unavailable'
    assert check_optimized_away('(int) optimized_away = 17\n') == 'correct-visible'
    with pytest.raises(ValueError, match='incorrect'):
        check_optimized_away('(int) optimized_away = 170\n')
    with pytest.raises(ValueError, match='incorrect'):
        check_optimized_away('(int) optimized_away = 999\n')
    with pytest.raises(ValueError, match='incorrect'):
        check_optimized_away('(int) optimized_away = 17\n(int) optimized_away = 999\n')
    with pytest.raises(ValueError, match='incorrect'):
        check_optimized_away('(int) optimized_away = <cannot read memory>\n')
    check_source_frame('frame #1: 0x1234 optimized_scope() at main.mm:42:5 [opt]', 'main.mm')
    with pytest.raises(ValueError, match='real source location'):
        check_source_frame('frame #1: 0x1234 optimized_scope() at other.mm:42:5 [opt]', 'main.mm')


@pytest.mark.parametrize('fault', ('none', 'failed-owner', 'missing-case', 'duplicate-case',
    'missing-stage', 'underreported-stage', 'missing-detector', 'missing-debugger', 'missing-optimized-case',
    'stale-visible-local'))
def test_campaign_cannot_promote_incomplete_inner_owners(fault):
    from scripts.objc3c_toolchain.llvm_campaign import verify_results
    case = {'name': 'capture', 'transport': 'source', 'sources': ['capture.m'], 'optimizations': ['O2']}
    document = {'target': 'x86_64-unknown-linux-gnu', 'cases': [case]}
    expected_stages = stages(case, 'O2')
    commands = [{'name': name, 'status': 'PASS'} for name in expected_stages]
    row = {'name': 'capture-O2', 'status': 'PASS', 'configuration': case,
           'units': [{'source': 'capture.m', 'status': 'PASS'}],
           'executions': [{'route': route, 'status': 'PASS'} for route in ('production', 'split')]}
    row['inventory'] = verify_inventory(case, 'O2', row, commands)
    ir = {'status': 'PASS', 'target': document['target'], 'expected_cases': ['capture-O2'],
          'cases': [row], 'expected_stages': expected_stages.copy(), 'executed_stages': expected_stages.copy(),
          'commands': commands}
    debugger = {'status': 'PASS', 'tools': dict.fromkeys(('lldb', 'lldb-server')),
                'shared_sanitizer_controls': [{'detector': kind, 'classification': result}
                    for kind in ('asan', 'ubsan') for result in ('clean-control', 'expected-detection')]}
    optimized = {'status': 'PASS', 'cases': [{'name': name, 'status': 'PASS'}
        for name in ('O2', 'O2-thinlto', 'async-production', 'async-thinlto')]}
    if fault == 'failed-owner':
        ir['status'] = 'FAIL'
    elif fault == 'missing-case':
        ir['cases'] = []
    elif fault == 'duplicate-case':
        ir['cases'] += ir['cases']
    elif fault == 'missing-stage':
        ir['commands'] = []
    elif fault == 'underreported-stage':
        ir['expected_stages'].pop()
        ir['executed_stages'].pop()
        ir['commands'].pop()
    elif fault == 'missing-detector':
        debugger['shared_sanitizer_controls'].pop()
    elif fault == 'missing-debugger':
        debugger['tools'].pop('lldb-server')
    elif fault == 'missing-optimized-case':
        optimized['cases'].pop()
    elif fault == 'stale-visible-local':
        optimized['cases'][0]['status'] = 'FAIL'
    if fault == 'none':
        assert len(verify_results(ir, debugger, optimized, document=document)) == 5
    else:
        with pytest.raises(ValueError):
            verify_results(ir, debugger, optimized, document=document)
