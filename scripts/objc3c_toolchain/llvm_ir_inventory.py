"""Expected versus executed native IR stages, independent of command counts."""
from __future__ import annotations

from pathlib import Path


# LLVM's LTO save-temps hooks number these stages by phase, even when the
# combined index skips a phase between files. A ThinLTO backend emits all six.
THINLTO_IR_STAGES = ('preopt', 'promote', 'internalize', 'import', 'opt', 'precodegen')
THINLTO_MACHINE_VERIFIER = '-Wl,--mllvm=-verify-machineinstrs,--mllvm=-debug-pass=Structure'
THINLTO_MACHINE_VERIFIER_TRACE = 'Verify generated machine code'


def thinlto_checks(binary: Path, inputs: list[Path]) -> dict[str, Path]:
    """Bind each verification stage to the files emitted by this LLD link."""
    checks = {
        'thinlto-combined-'+stage: binary.with_name(f'{binary.name}.0.{index}.{stage}.bc')
        for index, stage in enumerate(THINLTO_IR_STAGES) if stage in ('preopt', 'internalize')
    }
    for unit, source in enumerate(inputs):
        prefix = f'thinlto-unit-{unit}-'
        checks.update({prefix+stage: source.with_name(f'{source.name}.{index}.{stage}.bc')
                       for index, stage in enumerate(THINLTO_IR_STAGES)})
        checks[prefix+'object-dwarf'] = source.with_name(f'{binary.name}.lto.{source.name}')
    return checks


def thinlto_index(binary: Path) -> Path:
    return binary.with_name(binary.name+'.index.bc')


def stages(case: dict, optimization: str) -> list[str]:
    name = case['name']+'-'+optimization
    result = []
    if case['transport'] in ('pch', 'interface'):
        result.append(name+'-'+case['transport'])
    for index, source in enumerate(case['sources']):
        unit = name+'-'+str(index)
        imported = case['transport'] == 'interface' and source.endswith('import.m')
        if not imported:
            result.append(unit+'-cc1')
        result += [unit+'-'+stage for stage in ('frontend-ir', 'input-verifier', 'baseline-dis',
            'optimizer', 'optimized-dis', 'backend', 'production-ir', 'production-verifier',
            'production-object', 'production-dwarf', 'split-dwarf')]
        if case.get('thinlto') and optimization == 'O2':
            result += [unit+'-thinlto', unit+'-thin-prelink-verify']
    routes = ['production', 'split']+(['thinlto'] if case.get('thinlto') and optimization == 'O2' else [])
    for route in routes:
        result.append(name+'-'+route+'-link')
        if route == 'thinlto':
            inputs = [Path(f'unit-{index}/thin.o') for index in range(len(case['sources']))]
            result.extend(name+'-'+stage for stage in thinlto_checks(Path('thinlto.bin'), inputs))
        result += [name+'-'+route+'-'+stage for stage in ('loader', 'oracle', 'dwarf', 'line-tables')]
    return result


def verify_thinlto(name: str, count: int, row: dict, commands: dict) -> None:
    binary = Path(name) / 'thinlto.bin'
    inputs = [binary.parent / f'unit-{index}/thin.o' for index in range(count)]
    checks = thinlto_checks(binary, inputs)
    artifacts = {'index': thinlto_index(binary), **checks}
    link = commands[name+'-thinlto-link']
    cwd = Path(link.get('cwd', ''))
    outputs = link.get('outputs', {})
    expected_outputs = {str(cwd / path) for path in (binary, *artifacts.values())}
    if (not cwd.is_absolute() or set(outputs) != expected_outputs or
            set(link.get('expected_outputs', [])) != expected_outputs or
            THINLTO_MACHINE_VERIFIER not in link.get('argv', []) or
            THINLTO_MACHINE_VERIFIER_TRACE not in link.get('expected_diagnostics', [])):
        raise ValueError('incomplete or unexpected ThinLTO link output inventory: '+name)
    expected_artifacts = {label: {'path': str(path), 'sha256': outputs[str(cwd / path)]}
                          for label, path in artifacts.items()}
    if row.get('thinlto_artifacts') != expected_artifacts:
        raise ValueError('ThinLTO retained artifacts do not match link outputs: '+name)
    for label, path in checks.items():
        args = ['-passes=verify', '-disable-output'] if path.suffix == '.bc' else ['--verify']
        if commands[name+'-'+label].get('argv', [])[1:] != [*args, str(cwd / path)]:
            raise ValueError('ThinLTO verifier did not consume its named link output: '+name+'-'+label)


def verify(case: dict, optimization: str, row: dict, commands: list[dict]) -> dict:
    expected = stages(case, optimization)
    by_name = {command['name']: command for command in commands}
    if len(by_name) != len(commands):
        raise ValueError('duplicate native IR execution stage')
    missing = [name for name in expected if by_name.get(name, {}).get('status') != 'PASS']
    routes = ['production', 'split']+(['thinlto'] if case.get('thinlto') and optimization == 'O2' else [])
    if (missing or [unit['source'] for unit in row['units']] != case['sources'] or
            any(unit['status'] != 'PASS' for unit in row['units']) or
            [execution['route'] for execution in row['executions']] != routes or
            any(execution['status'] != 'PASS' for execution in row['executions'])):
        raise ValueError('incomplete native IR stage/unit/oracle inventory: '+', '.join(missing))
    name = case['name']+'-'+optimization
    if any(label.startswith(name+'-thinlto-') and label not in expected for label in by_name):
        raise ValueError('unexpected ThinLTO execution stage: '+name)
    if 'thinlto' in routes:
        verify_thinlto(name, len(case['sources']), row, by_name)
    return {'status': 'PASS', 'expected_stages': expected,
            'executed_stages': [name for name in expected if by_name[name]['status'] == 'PASS'],
            'expected_routes': routes, 'executed_routes': [execution['route'] for execution in row['executions']]}
