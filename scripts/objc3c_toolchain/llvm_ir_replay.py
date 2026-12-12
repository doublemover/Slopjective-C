"""Replay one authored split optimizer case with exact previously admitted ELF tools."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import shutil

from .binary_packages import digest
from .compiler_instrumentation import loaded_graph
from .linux_host import native_loader
from .llvm_ir import corpus, instruction_body, link_arguments, module_facts, split_unit_stages
from .llvm_ir_execution import Execution, StageFailure
from .llvm_ir_inventory import verify as verify_inventory
from .llvm_tools import identity
from .sanitizer_policy import strict_environment


DEVELOPMENT = ('opt', 'llvm-dis')
FOUNDATION = ('clang++', 'ld.lld', 'llc', 'llvm-dwarfdump')
SHA256 = re.compile(r'[a-f0-9]{64}')


def checked_file(path: Path, signature: str) -> Path:
    if not isinstance(signature, str) or not SHA256.fullmatch(signature) or not path.is_file() or digest(path) != signature:
        raise ValueError('retained LLVM replay input differs from its SHA-256: '+str(path))
    return path


def retained(root: Path, relative: Path, signature: str) -> Path:
    path = root / relative
    if relative.is_absolute() or not path.is_relative_to(root) or path.resolve(strict=True) != path:
        raise ValueError('LLVM replay artifact escaped its retained evidence directory: '+str(relative))
    return checked_file(path, signature)


def canonical_ir(path: Path) -> str:
    # llvm-dis derives this comment from its input path on each invocation.
    text = re.sub(rb'\A; ModuleID = [^\n]*\n', b'', path.read_bytes())
    return hashlib.sha256(text).hexdigest()


def graph_identity(graph: dict) -> Counter:
    return Counter((Path(path).name, signature) for path, signature in graph['libraries'].items())


def tool_graph(tool: Path, record: dict, run) -> dict:
    expected = record['loaded_graph']
    libraries = [tool.parent.parent / 'lib' / Path(path).name for path in expected['libraries']
                 if Path(path).name.startswith(('libLLVM', 'libclang-cpp'))]
    graph = loaded_graph(tool, native_loader(), libraries, required=libraries, run=run)
    if graph_identity(graph) != graph_identity(expected):
        raise ValueError('LLVM replay tool loaded different ELF dependencies: '+str(tool))
    return graph


def select_case(document: dict, report: dict, name: str) -> tuple[dict, str, dict]:
    selected = [(case, level) for case in document['cases'] for level in case['optimizations']
                if name == case['name']+'-'+level]
    rows = [row for row in report['cases'] if row['name'] == name]
    if (len(selected) != 1 or len(rows) != 1 or rows[0].get('status') != 'PASS' or
            rows[0].get('configuration') != selected[0][0]):
        raise ValueError('LLVM replay needs a successful authored case from the reviewed corpus: '+name)
    case, optimization = selected[0]
    row = rows[0]
    if verify_inventory(case, optimization, row, report['commands']) != row['inventory']:
        raise ValueError('retained LLVM case does not bind its exact execution inventory')
    return case, optimization, row


def original_command(command: dict, argv, output_root: Path, outputs=(), *, stage: str) -> dict:
    if (command['argv'] != list(map(str, argv)) or command['cwd'] != str(output_root) or
            command.get('stage') != stage or command.get('expected_exit_code') != 0 or
            command.get('exit_code') != 0 or command.get('timed_out') is not False or
            set(command.get('outputs', {})) != {str(path) for path in outputs} or
            command.get('expected_outputs') != list(map(str, outputs))):
        raise ValueError('retained LLVM command differs from its exact producer recipe: '+command['name'])
    return command


def replay(repo: Path, qualification: Path, qualification_sha256: str, name: str, output: Path, *,
           development_bin: Path | None = None, foundation_bin: Path | None = None,
           runtime: Path | None = None, objc_runtime: Path | None = None, symbolizer: Path | None = None) -> dict:
    repo, qualification = repo.resolve(strict=True), qualification.resolve(strict=True)
    output, root = output.resolve(), qualification.parent
    if output.exists() or output.is_relative_to(root) or root.is_relative_to(output):
        raise ValueError('LLVM replay requires fresh evidence disjoint from the original qualification')
    original = json.loads(checked_file(qualification, qualification_sha256).read_text())
    document = corpus(repo)
    corpus_sha = digest(repo / 'toolchains/llvm/ir-corpus.json')
    if (original.get('schema') != 'objc3c.llvm-ir-qualification.v1' or original.get('status') != 'PASS' or
            original.get('target') != document['target'] or not re.fullmatch(r'[a-f0-9]{40}', original.get('revision', '')) or
            [signature for path, signature in original['inputs'].items()
             if path.endswith('/toolchains/llvm/ir-corpus.json')] != [corpus_sha] or not original.get('split_replay')):
        raise ValueError('LLVM replay requires a pinned native qualification with split replay provenance')
    case, optimization, row = select_case(document, original, name)
    target = original['target']
    replay_inputs = original['split_replay']
    tools_path = retained(root, Path('tools.json'), replay_inputs['tool_receipt_sha256'])
    owner = json.loads(tools_path.read_text())
    if (owner.get('schema') != 'objc3c.llvm-development-tools-receipt.v1' or owner.get('status') != 'PASS' or
            owner.get('identity') != original['tool_identity'] or
            owner['identity'] != identity({key: value for key, value in owner.items() if key != 'identity'})):
        raise ValueError('LLVM replay receipt differs from its admitted compiler producer')
    old_tools = {key: Path(owner['tools'][key]['path']) for key in (*DEVELOPMENT, *FOUNDATION)}
    tools = {}
    for keys, directory in ((DEVELOPMENT, development_bin), (FOUNDATION, foundation_bin)):
        for key in keys:
            path = old_tools[key] if directory is None else directory.resolve(strict=True) / key
            tools[key] = checked_file(path, owner['tools'][key]['sha256'])
    old_runtime = Path(original['runtime']['service_archive'])
    old_objc_runtime = Path(original['runtime']['objc_runtime'])
    runtime = checked_file((runtime or old_runtime).resolve(strict=True), original['inputs'][str(old_runtime)])
    objc_runtime = checked_file((objc_runtime or old_objc_runtime).resolve(strict=True), original['inputs'][str(old_objc_runtime)])
    symbolizer_pin = replay_inputs['symbolizer']
    symbolizer = checked_file((symbolizer or Path(symbolizer_pin['path'])).resolve(strict=True), symbolizer_pin['sha256'])
    inputs = {str(runtime): original['inputs'][str(old_runtime)], str(objc_runtime): original['inputs'][str(old_objc_runtime)],
              str(symbolizer): symbolizer_pin['sha256'], **{str(path): owner['tools'][key]['sha256'] for key, path in tools.items()}}
    # The original command working directory can be absent after transport.
    commands = {command['name']: command for command in original['commands']}
    old_root = Path(commands[name+'-split-link']['cwd'])
    if not old_root.is_absolute():
        raise ValueError('LLVM producer did not retain an absolute evidence directory')
    work, old_work = output / name, old_root / name
    sources = {Path(relative): signature for relative, signature in row['source_artifacts'].items()}
    if (any(path.parent != Path(name) / 'sources' for path in sources) or
            not set(case['sources']) <= {path.name for path in sources}):
        raise ValueError('LLVM replay source bundle differs from the selected translation units')
    for relative, signature in sources.items():
        retained(root, relative, signature)
    for index, unit in enumerate(row['units']):
        for artifact in ('frontend.ll', 'baseline.ll', 'optimized.ll', 'production.ll'):
            relative = Path(name) / f'unit-{index}' / artifact
            retained(root, relative, unit['artifacts'][str(relative)])
        raw = Path(name) / f'unit-{index}' / 'frontend.ll'
        if commands[name+f'-{index}-frontend-ir']['outputs'] != {str(old_root / raw): unit['artifacts'][str(raw)]}:
            raise ValueError('retained LLVM frontend IR differs from its producer stage digest')

    output.mkdir(parents=True)
    environment = strict_environment(tools['clang++'], symbolizer, base={})
    report = {'schema': 'objc3c.llvm-split-replay.v1', 'status': 'running', 'case': name, 'target': target,
              'producer': {'qualification_sha256': qualification_sha256, 'revision': original['revision'],
                           'tools_sha256': replay_inputs['tool_receipt_sha256'], 'tool_identity': owner['identity'],
                           'source_build_id': owner['source_build_id'], 'build_config_digest': owner['build_config_digest']},
              'permitted_environment': environment, 'tool_graphs': {}, 'source_artifacts': row['source_artifacts'],
              'stages': [], 'artifact_comparisons': [], 'producer_route_comparisons': [], 'inputs': inputs}
    runner = Execution(output, environment, report)

    def run(label, argv, original_argv, *, outputs=(), original_outputs=(), stage='infrastructure'):
        record = original_command(commands[label], original_argv, old_root, original_outputs, stage=stage)
        report['stages'].append({'name': label, 'producer_argv': record['argv'], 'producer_log_sha256': record['log_sha256'],
                                 'producer_outputs': record['outputs']})
        return runner.run(label, argv, outputs=outputs, stage=stage)

    try:
        for key, tool in tools.items():
            graph = tool_graph(tool, owner['tools'][key], lambda suffix, argv: runner.run('tool-'+key+'-'+suffix, argv))
            report['tool_graphs'][key] = graph
            inputs.update(graph['libraries'])
        (work / 'sources').mkdir(parents=True)
        for relative, signature in sources.items():
            shutil.copyfile(retained(root, relative, signature), output / relative)
        objects, old_objects = [], []
        for index, unit in enumerate(row['units']):
            directory, old_dir = work / f'unit-{index}', old_work / f'unit-{index}'
            directory.mkdir()
            relative = directory.relative_to(output)
            unit_hashes = unit['artifacts']
            raw = relative / 'frontend.ll'
            shutil.copyfile(retained(root, raw, unit_hashes[str(raw)]), output / raw)
            if module_facts((output / raw).read_text(), target, require_optimizable=optimization != 'O0') != unit['facts']:
                raise ValueError('LLVM replay frontend facts differ from the qualified unit: '+unit['source'])
            split_ir, production_ir = (retained(root, relative / artifact, unit_hashes[str(relative / artifact)])
                                       for artifact in ('optimized.ll', 'production.ll'))
            report['producer_route_comparisons'].append({'source': unit['source'],
                'split_ir_sha256': unit_hashes[str(relative / 'optimized.ll')],
                'production_ir_sha256': unit_hashes[str(relative / 'production.ll')],
                'instruction_bodies_equal': instruction_body(split_ir.read_text()) == instruction_body(production_ir.read_text())})
            prefix = name+'-'+str(index)
            active = split_unit_stages(tools, directory, target, optimization, case['ownership'])
            prior = split_unit_stages(old_tools, old_dir, target, optimization, case['ownership'])
            for (step, argv, outputs, kind), (_, old_argv, old_outputs, _) in zip(active, prior, strict=True):
                label = prefix+'-'+step
                run(label, argv, old_argv, outputs=outputs, original_outputs=old_outputs, stage=kind)
                path, old_path = outputs[0], old_outputs[0]
                expected = unit_hashes[str(path.relative_to(output))]
                if commands[label]['outputs'][str(old_path)] != expected:
                    raise ValueError('LLVM replay unit and command disagree on the producer stage digest: '+label)
                compare = 'sha256'
                if path.suffix == '.ll':
                    expected = canonical_ir(retained(root, path.relative_to(output), expected))
                    observed, compare = canonical_ir(path), 'llvm-text-without-module-id-comment'
                else:
                    observed = digest(path)
                report['artifact_comparisons'].append({'stage': label, 'comparison': compare, 'expected_sha256': expected,
                                                      'observed_sha256': observed, 'equal': expected == observed})
            obj, old_obj = directory / 'split.o', old_dir / 'split.o'
            objects.append(obj)
            old_objects.append(old_obj)
            run(prefix+'-split-dwarf', [tools['llvm-dwarfdump'], '--verify', obj],
                [old_tools['llvm-dwarfdump'], '--verify', old_obj], stage='debug')
        binary, old_binary = work / 'split.bin', old_work / 'split.bin'
        route = name+'-split-'
        run(route+'link', link_arguments(tools, target, objects, runtime, objc_runtime, binary),
            link_arguments(old_tools, target, old_objects, old_runtime, old_objc_runtime, old_binary),
            outputs=[binary], original_outputs=[old_binary])
        prior_result, = (result for result in row['executions'] if result['route'] == 'split')
        if (commands[route+'link']['outputs'][str(old_binary)] != prior_result['binary_sha256'] or
                prior_result['binary_sha256'] != prior_result['loaded_graph']['sha256']):
            raise ValueError('retained LLVM split executable differs from its producer link and loader receipts')
        graph = loaded_graph(binary, native_loader(), [], required=(objc_runtime,), run=lambda suffix, argv:
            runner.run(route+suffix, argv))
        if graph_identity(graph) != graph_identity(prior_result['loaded_graph']):
            raise ValueError('LLVM replay executable loaded different producer dependencies')
        inputs.update(graph['libraries'])
        run(route+'oracle', [binary], [old_binary], stage='runtime-oracle')
        oracle = runner.report['commands'][-1]
        run(route+'dwarf', [tools['llvm-dwarfdump'], '--verify', binary],
            [old_tools['llvm-dwarfdump'], '--verify', old_binary], stage='debug')
        lines = run(route+'line-tables', [tools['llvm-dwarfdump'], '--debug-line', binary],
                    [old_tools['llvm-dwarfdump'], '--debug-line', old_binary], stage='debug')
        if not any(source in lines for source in case['sources']):
            raise StageFailure(route+'line-tables', 'dwarf-debugger', 'replay lost the authored source line table')
        report['oracle'] = {'producer_log_sha256': commands[route+'oracle']['log_sha256'],
                            'replay_log_sha256': oracle['log_sha256'], 'exit_code': oracle['exit_code']}
        report['binary'] = {'producer_sha256': prior_result['binary_sha256'], 'replay_sha256': digest(binary),
                            'loaded_graph': graph}
        for path, signature in inputs.items():
            checked_file(Path(path), signature)
        checked_file(qualification, qualification_sha256)
        checked_file(tools_path, replay_inputs['tool_receipt_sha256'])
        if oracle['log_sha256'] != commands[route+'oracle']['log_sha256'] or any(
                not comparison['equal'] for comparison in report['artifact_comparisons']):
            raise StageFailure(name, 'replay-difference', 'LLVM split artifacts or authored oracle differ from the producer')
        report['status'] = 'PASS'
    except (OSError, ValueError, RuntimeError) as error:
        report.update(status='FAIL', error=str(error), classification=getattr(error, 'classification', 'infrastructure'),
                      first_failing_stage=getattr(error, 'stage', None))
        raise
    finally:
        runner.save()
    return report


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=Path.cwd())
    parser.add_argument('--qualification', type=Path, required=True)
    parser.add_argument('--qualification-sha256', required=True)
    parser.add_argument('--case', dest='name', required=True)
    parser.add_argument('--output', type=Path, required=True)
    for option in ('development-bin', 'foundation-bin', 'runtime', 'objc-runtime', 'symbolizer'):
        parser.add_argument('--'+option, type=Path)
    result = replay(**vars(parser.parse_args(argv)))
    print(json.dumps({'status': result['status'], 'case': result['case'], 'comparisons': len(result['artifact_comparisons'])}))


if __name__ == '__main__':
    main()
