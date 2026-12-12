import json

import pytest

from scripts.objc3c_toolchain import qualify_ownership_projections as qualification


def result(mode, optimization):
    return {'language': mode[0], 'standard': mode[1], 'ownership': mode[2],
            'optimization': optimization, 'source_executions': 2, 'binary_executions': 1,
            'rejections': list(range(8)), 'projected_module': {'semantic_fingerprint': 'fixed'}}


def test_failure_joins_all_cases_and_replaces_stale_acceptance(tmp_path, monkeypatch):
    sdk, output = tmp_path / 'sdk', tmp_path / 'output'
    sdk.mkdir()
    output.mkdir()
    (output / 'qualification.json').write_text('{"status":"PASS"}')
    completed = []

    def fail(sdk, output, language, standard, ownership, optimization):
        completed.append((language, standard, ownership, optimization))
        if (language, standard, ownership, optimization) == ('objective-c', 'c17', 'arc', 'O0'):
            raise ValueError('injected broken provider')
        return result((language, standard, ownership), optimization)

    monkeypatch.setattr(qualification, 'qualify_case', fail)
    with pytest.raises(ValueError, match='qualification failed'):
        qualification.qualify(sdk, output, jobs=2)
    report = json.loads((output / 'qualification.json').read_text())
    assert len(completed) == 12
    assert report['status'] == 'FAIL' and len(report['cases']) == 11
    assert report['failures'][0]['error'] == 'injected broken provider'


def test_optimization_cannot_change_projected_semantic_identity(tmp_path, monkeypatch):
    sdk = tmp_path / 'sdk'
    sdk.mkdir()

    def unstable(sdk, output, language, standard, ownership, optimization):
        row = result((language, standard, ownership), optimization)
        row['projected_module']['semantic_fingerprint'] = optimization
        return row

    monkeypatch.setattr(qualification, 'qualify_case', unstable)
    monkeypatch.setattr(qualification, 'qualify_cxx_projection',
                        lambda sdk, output, standard, ownership: {'status': 'PASS'})
    with pytest.raises(ValueError, match='qualification failed'):
        qualification.qualify(sdk, tmp_path / 'output', jobs=2)
    report = json.loads((tmp_path / 'output/qualification.json').read_text())
    assert report['status'] == 'FAIL' and len(report['failures']) == 6
    assert len(report['cases']) == 12
    assert len(report['cxx_projections']) == 4


@pytest.mark.parametrize('jobs', [0, 5, -1])
def test_qualification_preserves_compiler_worker_budget(tmp_path, jobs):
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    with pytest.raises(ValueError, match='between 1 and 4'):
        qualification.qualify(sdk, tmp_path / 'output', jobs=jobs)
    assert not (tmp_path / 'output').exists()


@pytest.mark.parametrize('fault', [
    None, 'recorded-diagnostics', 'stale-fingerprint', 'wrong-package', 'wrong-module', 'publication', 'wrong-code',
    'missing-diagnostic', 'success', 'crash', 'overwritten-object',
])
def test_consumer_abi_rejection_requires_exact_import_lock(tmp_path, monkeypatch, fault):
    module = {'canonical_name': 'fixture.CxxABI', 'semantic_fingerprint': 'a' * 64,
              'package_identity': 'cxx-abi-v1'}
    obj = tmp_path / 'application/module.o'
    obj.parent.mkdir()
    obj.write_bytes(b'original')
    argv = ['objc3c', 'main.mm', '--source-imports', '--import-module', module['canonical_name'],
            module['semantic_fingerprint'], module['package_identity'], '--', '-std=c++20']
    if fault == 'recorded-diagnostics':
        argv.insert(7, '--diagnostics-json')
        fault = None
    node = {'argv': argv, 'outputs': {str(obj): qualification.packages.digest(obj)}}
    if fault == 'stale-fingerprint':
        argv[5] = 'b' * 64
    if fault == 'wrong-package':
        argv[6] = 'other'
    log = tmp_path / 'different-abi.log'

    def run(command, **kwargs):
        assert fault not in ('stale-fingerprint', 'wrong-package')
        assert command == [*argv[:7], '--diagnostics-json', '--', '-std=c++20', '-fshort-wchar']
        row = {'code': 'O3IFC135' if fault == 'wrong-code' else 'O3IFC134',
               'subject': 'other' if fault == 'wrong-module' else module['canonical_name'],
               'stage': 'publication' if fault == 'publication' else 'import'}
        report = {'contract_id': 'objc3c.native-diagnostics.v1', 'success': fault == 'success',
                  'interface_diagnostics': [] if fault == 'missing-diagnostic' else [row]}
        if fault == 'overwritten-object':
            obj.write_bytes(b'changed')
        return qualification.subprocess.CompletedProcess(command, -6 if fault == 'crash' else 1,
                                                         json.dumps(report), 'O3IFC134')

    monkeypatch.setattr(qualification.subprocess, 'run', run)
    if fault:
        with pytest.raises(ValueError):
            qualification.check_consumer_abi(tmp_path, tmp_path, node, module, log)
    else:
        qualification.check_consumer_abi(tmp_path, tmp_path, node, module, log)
        assert 'fixture.CxxABI' in log.read_text()
