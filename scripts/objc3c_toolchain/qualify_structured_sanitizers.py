"""Instrument the structured runtime and its native threaded contract together."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import tempfile

from .binary_packages import digest, disjoint, write_json
from .sanitizer_policy import SanitizerQualification
from .product_evidence import ProductCommands
from .runtime_instrumentation import RuntimeProfile, RuntimeProfiles, shared_profiles, used_receipts
from .compiler_instrumentation import loaded_graph


SERVICE_ROUTES = {
    # Dispatch runs in the separately instrumented and loader-verified GNU runtime.
    'concurrent-initialization': (),
    'text': ('text_service.cpp.o',),
    'collections': ('collections_service.cpp.o', 'generic_collection_service.cpp.o',
                    'generic_associative_service.cpp.o'),
    'keypath-kvc': ('keypath_service.cpp.o', 'keypath_kvc.cpp.o'),
    'native-ownership': ('objc_task_error.cpp.o', 'service_actor_object.cpp.o', 'service_actor_association.cpp.o'),
}


def archive_witnesses(profile: RuntimeProfile, link_log: str) -> dict:
    """Bind service objects selected by LLD to the exact instrumented archive receipt."""
    archive = profile.archive.resolve(strict=True)
    if digest(profile.receipt) != profile.receipt_sha256:
        raise ValueError('ordinary service client runtime profile receipt changed')
    receipt = json.loads(profile.receipt.read_text())
    objects = {Path(row['object']).name: row for row in receipt['objects']}
    members = re.findall(r'^' + re.escape(str(archive)) + r'\(([^/()\n]+)\)\r?$', link_log, re.MULTILINE)
    required = {name for names in SERVICE_ROUTES.values() for name in names}
    if (len(members) != len(set(members)) or not required <= set(members) <= objects.keys() or
            receipt['status'] != 'PASS' or receipt['archive'] != str(archive) or
            receipt['archive_sha256'] != digest(archive)):
        raise ValueError('ordinary service client did not link the selected instrumented archive members')
    return {name: {'source': objects[name]['source'], 'sha256': objects[name]['sha256']}
            for name in sorted(required)}


def exercise_service_routes(profile: RuntimeProfile, source: Path, common: list[str | Path],
                            work: Path, label: str, *, run) -> list[dict]:
    obj, executable = work / 'services.o', work / 'services'
    archive, runtime = profile.archive, profile.objc_runtime
    run(label+'-services-compile', [*common, '-fblocks', '-fobjc-runtime=gnustep-2.2', '-fno-objc-arc',
                                   '-c', source, '-o', obj])
    linked = run(label+'-services-link', [*common, '-fuse-ld=lld', obj, archive, runtime,
                 '-Wl,-rpath,'+str(runtime.parent), '-Wl,--trace', '-o', executable])
    witnesses = archive_witnesses(profile, Path(linked['log']).read_text(errors='replace'))
    runtime_sha256 = digest(runtime)
    executable_sha256 = digest(executable)
    results = []
    for route, members in SERVICE_ROUTES.items():
        command = run(label+'-services-'+route+'-execute', [executable, route])
        output = Path(command['log']).read_text().splitlines()
        if output != [route+': PASS'] or command['loaded_graph']['libraries'].get(str(runtime)) != runtime_sha256:
            raise ValueError('ordinary service client omitted its canonical outcome or native runtime: '+route)
        results.append({'name': route, 'status': 'PASS', 'command': command['name'],
                        'executable_sha256': executable_sha256, 'log_sha256': command['log_sha256'],
                        'linked_objects': {name: witnesses[name] for name in members}})
    return results


def verify_service_executions(report: dict) -> None:
    """Bind each public route to the recorded executable and loaded GNU runtime."""
    modes = {'address,undefined', 'thread'}
    cases = report['ordinary_service_executions']
    if len(cases) != len(modes) or {case['sanitizer'] for case in cases} != modes:
        raise ValueError('missing or duplicate instrumented public service profile')
    commands = {row['name']: row for row in report['commands']}
    if len(commands) != len(report['commands']):
        raise ValueError('duplicate instrumented command')
    for case in cases:
        routes = case['routes']
        if (case['optimization'] != 'O2' or len(routes) != len(SERVICE_ROUTES)
                or {row['name'] for row in routes} != SERVICE_ROUTES.keys()):
            raise ValueError('incomplete instrumented public service routes')
        for row in routes:
            route = row['name']
            name = case['sanitizer'].replace(',', '-') + '-O2-services-' + route + '-execute'
            command = commands.get(name)
            if (not command or row['command'] != name or row['status'] != 'PASS'
                    or command['status'] != 'PASS' or command['phase'] != 'execute'
                    or command['exit_code'] != 0 or command['timed_out'] is not False
                    or command['argv'][1:] != [route] or command['log_sha256'] != row['log_sha256']
                    or command['executable']['sha256'] != row['executable_sha256']
                    or case['libobjc_sha256'] not in command['loaded_graph']['libraries'].values()
                    or set(row['linked_objects']) != set(SERVICE_ROUTES[route])):
                raise ValueError('unverified instrumented service execution: ' + name)


def qualify(repo: Path, compiler_root: Path, resource_root: Path, output: Path, *, runtime_profiles=None) -> dict:
    repo, compiler_root = repo.resolve(strict=True), compiler_root.resolve(strict=True)
    resource_root, output = resource_root.resolve(strict=True), output.resolve()
    disjoint(output, compiler_root)
    output.mkdir(parents=True, exist_ok=True)
    receipt = output / 'qualification.json'
    receipt.unlink(missing_ok=True)
    fixture = repo / 'tests/clang_foundation/structured_runtime/worker.cpp'
    service_fixture = fixture.with_name('services.mm')
    inputs = [Path(__file__).resolve(), Path(loaded_graph.__code__.co_filename).resolve(),
              fixture, fixture.with_name('contract.c'), fixture.with_name('actor_scheduling.cpp'), service_fixture]
    inputs += sorted((repo / 'native/objc3c/src/runtime').rglob('*.h'))
    cases, commands = [], []
    service_cases = []
    policies = {}
    profiles = None
    products = None

    def run(label, argv, environment):
        log = output / (label + '.log')
        products.record(policy, label, argv, commands, cwd=work, log=log)
        return log.read_text(errors='replace')

    try:
        products = ProductCommands(output / 'product-evidence', sources=(fixture.parent,
            repo / 'native/objc3c/src/runtime', Path(__file__)))
        profiles = shared_profiles(runtime_profiles, repo, compiler_root, resource_root) or RuntimeProfiles(repo, compiler_root, resource_root, output / 'runtime-profiles')
        for sanitizer in ('address,undefined', 'thread'):
            for optimization in ('O0', 'O2'):
                runtime_profile = profiles.get(sanitizer, optimization, objc_runtime=None)
                objc_runtime = runtime_profile.objc_runtime
                policy_key = sanitizer, optimization
                if policy_key not in policies:
                    policies[policy_key] = SanitizerQualification(compiler_root / 'bin/clang++',
                        resource_root, output / 'detector-controls' / sanitizer.replace(',', '-') / optimization,
                        sanitizer, libraries=(runtime_profile.archive, objc_runtime),
                        additional_inputs=(Path(__file__), Path(loaded_graph.__code__.co_filename)), base_environment=os.environ)
                policy = policies[policy_key]
                policy.ensure_controls(optimization)
                with tempfile.TemporaryDirectory(prefix='objc3-structured-sanitizers-') as temporary:
                    work = Path(temporary)
                    label = sanitizer.replace(',', '-') + '-' + optimization
                    executable = work / label
                    env = policy.environment
                    common = [compiler_root / 'bin/clang++', '--no-default-config',
                        '-std=c++20', '-g', '-' + optimization, '-UNDEBUG', '-fno-omit-frame-pointer', '-fno-sanitize-recover=undefined',
                        '-fsanitize=' + sanitizer, '-resource-dir', resource_root, '-pthread',
                        '-DOBJC3_ACTOR_SCHEDULING_REGRESSIONS',
                        '-I' + str(repo / 'native/objc3c/src'),
                        '-I' + str(repo / 'native/objc3c/src/runtime/public')]
                    objects = []
                    for index, source in enumerate((fixture.with_name('actor_scheduling.cpp'), fixture)):
                        obj = work / (str(index)+'.o')
                        run(label+'-compile-'+str(index), [*common, '-c', source, '-o', obj], env)
                        objects.append(obj)
                    run(label + '-link', [*common, '-fuse-ld=lld', *objects, runtime_profile.archive, '-Wl,--no-as-needed', objc_runtime, '-Wl,--as-needed',
                        '-Wl,-rpath,'+str(objc_runtime.parent), '-o', executable], env)
                    loaded = loaded_graph(executable, policy.loader, [objc_runtime],
                        required=(objc_runtime.resolve(strict=True),),
                        run=lambda suffix, argv: run(label+'-'+suffix, argv, env))
                    run(label + '-execute', [executable], env)
                    cases.append({'sanitizer': sanitizer, 'optimization': optimization,
                                  'executable_sha256': digest(executable), 'loaded_graph': loaded})
                    if optimization == 'O2':
                        def service_run(name, argv):
                            return products.record(policy, name, argv, commands, cwd=work,
                                                   log=output / (name+'.log'), timeout=60)
                        routes = exercise_service_routes(runtime_profile, service_fixture, common, work, label, run=service_run)
                        service_cases.append({'sanitizer': sanitizer, 'optimization': optimization,
                                              'runtime_profile_sha256': runtime_profile.receipt_sha256,
                                              'libobjc_sha256': digest(objc_runtime), 'routes': routes})
        report = {'schema': 'objc3c.structured-runtime-sanitizers.v1', 'status': 'PASS',
                  'compiler_root': str(compiler_root), 'compiler_sha256': digest(compiler_root / 'bin/clang'),
                  'sanitizer_resource_root': str(resource_root),
                  'instrumentation': 'Canonical service objects and matching GNUstep dependency executed by threaded and public service clients',
                  'executions': cases, 'ordinary_service_executions': service_cases, 'commands': commands,
                  'sanitizer_policy': {mode+'-'+opt: policy.finalize() for (mode, opt), policy in policies.items()},
                  'runtime_profiles': used_receipts(profiles, ('O0', 'O2')), 'product_evidence': products.finalize(),
                  'source_hashes': {str(path.relative_to(repo)): digest(path) for path in inputs},
                  'sanitizer_runtime_sha256': {str(path.relative_to(resource_root)): digest(path)
                      for path in sorted(resource_root.rglob('libclang_rt.*san*.a'))}}
        verify_service_executions(report)
    except Exception as error:
        write_json(receipt, {'schema': 'objc3c.structured-runtime-sanitizers.v1', 'status': 'FAIL',
                            'executions': cases, 'ordinary_service_executions': service_cases,
                            'commands': commands, 'error': str(error)})
        raise
    write_json(receipt, report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--compiler-root', type=Path, required=True)
    parser.add_argument('--resource-root', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args(argv)
    report = qualify(args.repo, args.compiler_root, args.resource_root, args.output_dir)
    print(json.dumps({'status': report['status'], 'executions': len(report['executions'])}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
