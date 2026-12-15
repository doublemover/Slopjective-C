"""Run native async effect imports through relocated source-free packages."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

if __package__:
    from . import binary_packages as packages
    from .sdk_example import runtime_link_flags
    from .source_graph import build_graph
    from .qualify_native_async import configurations
    from .qualify_public_surfaces import prepare, case_workspace
else:
    sys.dont_write_bytecode = True
    import binary_packages as packages
    from sdk_example import runtime_link_flags
    from build import build_graph
    from qualify_native_async import configurations
    from qualify_public_surfaces import prepare, case_workspace


def has_async(value):
    if isinstance(value, dict):
        return value.get('async') is True or any(map(has_async, value.values()))
    return isinstance(value, list) and any(map(has_async, value))


def has_checked_async(value):
    if isinstance(value, dict):
        return (value.get('async') is True and value.get('throws') is True
                and value.get('throws_kind') == 'typed') or any(
                    map(has_checked_async, value.values()))
    return isinstance(value, list) and any(map(has_checked_async, value))


def check_c17_metadata(metadata):
    names = {row['qualified_name']: row for row in metadata['declarations']}
    if {name for name, row in names.items() if row['kind'] != 'ObjCMethod'} != {
            'CFrameOwned', 'Error', 'c_frame_factory', 'c_frame_destroyed',
            'c_frame_scoped', 'c_frame_owned_destroyed', 'c_frame_owned_entered',
            'c_frame_owned_cleaned'}:
        raise ValueError('C frame interface lost its exported class, factories or scopes')
    method = names.get('CFrameOwned::carry:fail:', {})
    effects = method.get('effects', {})
    if (method.get('kind') != 'ObjCMethod' or not has_checked_async(method) or
            'c-frame-v1' not in effects.get('async_abi_identity', '') or
            'parameter[0]:ns-consumed' not in effects.get('ownership_identity', '') or
            effects.get('error_type_identity') != 'id<Error>'):
        raise ValueError('C frame method lost its checked async ownership contract')
    scope = names['c_frame_scoped']
    effects = scope.get('effects', {})
    if (not has_async(scope) or
            'c-frame-v1' not in effects.get('async_abi_identity', '') or
            'task-boundary:4' not in effects.get('actor_isolation_identity', '')):
        raise ValueError('C frame scope lost its callable ABI or group contract')


OWNED_ROUTES = (
    'DISPOSE_UNSTARTED', 'CANCEL_BEFORE_ENTRY', 'CANCEL_WHILE_SUSPENDED',
    'DESTROY_WHILE_SUSPENDED', 'RETURN_OWNED', 'THROW_OWNED', 'DROP_RESULT',
    'DROP_ERROR', 'COPY_RESULT_TWICE', 'RETAIN_ERROR_TWICE',
)
OWNED_TRACE = ''.join(route + '\n' for route in OWNED_ROUTES)


def owned_trace(path):
    trace = path.read_bytes()
    if trace != OWNED_TRACE.encode():
        raise ValueError(f'incomplete C17 owned frame lifecycle trace: {path}')
    return trace.decode().splitlines()


def prepare_owned_suite(workspace, suite):
    source = workspace.parent / 'app/main.m'
    source.write_bytes(b'#define C_FRAME_TRACE 1\n' + source.read_bytes())
    packages.write_json(suite, {'schema': 'objc3c.workspace-tests.v1', 'cases': {
        'owned': {'product': '@application', 'args': [], 'stdin': '', 'stdout': OWNED_TRACE,
                  'stderr': '', 'exit': 0}}})


def prepare_owned_c17_pch(sdk, target, provider, output, ownership, optimization):
    output.mkdir()
    header = provider / 'owned.h'
    source = output / 'client.m'
    shutil.copyfile(provider.parent / 'app/main.m', source)
    pch, provider_obj, client_obj, executable = (
        output / name for name in ('owned.pch', 'provider.o', 'client.o', 'client'))
    target_flag = '--target=' + target
    flags = [str(sdk / 'bin/clang'), '--no-default-config', target_flag, '-std=c17',
             '-fobjc-version=3', '-fobjc-runtime=gnustep-2.2', '-fblocks',
             '-fobjc-arc' if ownership == 'arc' else '-fno-objc-arc',
             '-' + optimization, '-isystem', str(sdk / 'include')]
    commands = [
        [*flags, '-c', str(provider / 'module.m'), '-o', str(provider_obj)],
        [*flags, '-Xclang', '-fmodules-embed-all-files', '-x', 'objective-c-header', str(header), '-o', str(pch)],
        [*flags, '-DC_FRAME_HEADER_REPLAY', '-include-pch', str(pch),
         '-c', str(source), '-o', str(client_obj)],
        [str(sdk / 'bin/clang++'), '--no-default-config', target_flag, '-fuse-ld=lld',
         str(client_obj), str(provider_obj), '-L' + str(sdk / 'lib'), *runtime_link_flags(sdk),
         '-Wl,-rpath,' + str(sdk / 'lib'), '-o', str(executable)],
        [str(executable)],
    ]
    run_pch_commands(sdk, output, commands[:2], 0)
    return commands


def run_pch_commands(sdk, output, commands, start):
    env = packages.environment(sdk)
    for index, command in enumerate(commands, start):
        with (output / f'{index}.log').open('w') as log:
            subprocess.run(command, cwd=output, env=env, stdout=log, timeout=60,
                           stderr=subprocess.STDOUT, check=True)


def replay_owned_c17_pch(sdk, output, commands):
    if any(Path(command[-3]).exists() for command in commands[:2]):
        raise ValueError('C17 frame replay requires provider source and header removal')
    run_pch_commands(sdk, output, commands[2:], 2)
    pch, provider_obj, client_obj, executable = (
        output / name for name in ('owned.pch', 'provider.o', 'client.o', 'client'))
    return {'status': 'PASS', 'provider_inputs_removed': True, 'pch_sha256': packages.digest(pch),
            'provider_object_sha256': packages.digest(provider_obj),
            'consumer_object_sha256': packages.digest(client_obj),
            'executable_sha256': packages.digest(executable), 'commands': commands}


def qualify(sdk: Path, output: Path, *, c17_only: bool = False) -> dict:
    sdk, output = sdk.resolve(strict=True), output.resolve()
    packages.disjoint(output, sdk)
    output.mkdir(parents=True, exist_ok=True)
    receipt = output / 'qualification.json'
    receipt.unlink(missing_ok=True)
    manifest = json.loads((sdk / 'objc3-sdk.json').read_text())
    cases = []
    optimization_controls = None
    try:
        modes = [] if c17_only else [(*mode, 'native-async-packages', 'fixture.NativeAsync')
                                     for mode in configurations()]
        modes += [('objective-c', 'c17', ownership, optimization,
                   'async-c-frame-packages', 'fixture.CFrame')
                  for ownership in ('arc', 'mrc') for optimization in ('O0', 'O2')]
        for language, standard, ownership, optimization, fixture, module in modes:
            label = '-'.join((language, standard, ownership, optimization))
            with case_workspace(output, label) as root:
                workspace = prepare(sdk, root / 'sources', language, standard, ownership,
                                    fixture=fixture)
                built = root / 'built'
                suite = None
                traces = {}
                if language == 'objective-c':
                    suite = root / 'owned-tests.json'
                    prepare_owned_suite(workspace, suite)
                first = build_graph(sdk, workspace, built, optimization, test_suite=suite)
                if suite:
                    traces['cold'] = owned_trace(built / 'tests/owned.stdout')
                repeated = build_graph(sdk, workspace, built, optimization, test_suite=suite)
                if suite:
                    traces['warm'] = owned_trace(built / 'tests/owned.stdout')
                if len(repeated['nodes']) != 2 or not all(
                        row['reused'] for row in repeated['nodes'].values()):
                    raise ValueError('native async package failed complete compile reuse')
                metadata_path = built / 'modules' / module / (module + '.objc3i.json')
                metadata = json.loads(metadata_path.read_text())
                runtime_semantic = 'objc3.sdk-runtime-frames.v4.' + packages.digest(
                    sdk / 'include/objc3c/runtime/objc3_runtime_services.h')
                if runtime_semantic not in metadata['required_semantics']:
                    raise ValueError('native async interface lost its exact SDK frame contract')
                c17_ownership = {}
                if language == 'objective-c++':
                    check_cpp_metadata(metadata)
                    if optimization_controls is None and standard == 'c++23' and ownership == 'arc' and optimization == 'O2':
                        optimization_controls = verify_metadata_modes(metadata_path)
                else:
                    check_c17_metadata(metadata)
                    pch_commands = prepare_owned_c17_pch(
                        sdk, manifest['target'], workspace.parent / 'provider', root / 'owned-pch',
                        ownership, optimization)
                interface_sha = packages.digest(metadata_path)
                publication = packages.publish(sdk, built, root / 'publication')
                packages.install(Path(publication['package']), publication['content_sha256'],
                                 root / 'installed')
                relocated = root / 'relocated packages'
                (root / 'installed').rename(relocated)
                package = relocated / publication['content_sha256']
                client = root / 'client'
                shutil.copytree(workspace.parent / 'app', client)
                config = json.loads(workspace.read_text())['application']
                application = client / 'application.json'
                packages.write_json(application, {'schema': packages.CONSUMER,
                    **{key: config[key] for key in ('source', *packages.MODE, 'dependencies')}})
                shutil.rmtree(workspace.parent)
                shutil.rmtree(built)
                shutil.rmtree(root / 'publication')
                if suite:
                    c17_ownership['owned_pch'] = replay_owned_c17_pch(sdk, root / 'owned-pch', pch_commands)
                    traces['pch'] = owned_trace(root / 'owned-pch/4.log')
                consumed = packages.consume(sdk, package, publication['content_sha256'],
                                             application, root / 'consumer')
                if consumed['provider_compilations'] or len(consumed['modules']) != 1:
                    raise ValueError('native async consumer rebuilt or lost its provider')
                if suite:
                    traces['package'] = owned_trace(root / 'consumer/execution.log')
                    c17_ownership['owned_traces'] = traces
                specialization_rejected = False
                if language == 'objective-c++':
                    rejected_application = client / 'rejected-application.json'
                    rejected_config = json.loads(application.read_text())
                    rejected_config['source'] = 'function-specialization-rejected.mm'
                    packages.write_json(rejected_application, rejected_config)
                    rejected_output = root / 'rejected-specialization'
                    try:
                        packages.consume(sdk, package, publication['content_sha256'],
                                         rejected_application, rejected_output)
                    except subprocess.CalledProcessError as error:
                        log = rejected_output / 'command-0.log'
                        diagnostic = log.read_text() if log.is_file() else ''
                        if (error.returncode != 1 or (rejected_output / 'application.o').exists() or
                                (rejected_output / 'consumer-report.json').exists() or
                                'overloaded' not in diagnostic or
                                'variable template' not in diagnostic or
                                'requires template arguments' not in diagnostic):
                            raise ValueError('explicit specialization lacks its native lookup diagnostics') from error
                    else:
                        raise ValueError('explicit specialization escaped primary-template lookup')
                    specialization_rejected = True
                cases.append({'language': language, 'standard': standard,
                    'ownership': ownership, 'optimization': optimization,
                    'provider_source_removed': True, 'provider_compilations': 0,
                    'specialization_lookup_rejected': specialization_rejected,
                    'runtime_semantic': runtime_semantic,
                    **c17_ownership,
                    'interface_sha256': interface_sha, 'package_sha256': publication['content_sha256'],
                    'source_graph': first, 'reused_graph': repeated, 'consumer': consumed})
        if not c17_only and optimization_controls is None:
            raise ValueError('native package qualification omitted metadata optimization controls')
        report = {'schema': 'objc3c.native-async-packages.v1', 'status': 'PASS',
                  'scope': 'owned-c17' if c17_only else 'full',
                  'sdk_seal': manifest['seal_sha256'], 'target': manifest['target'],
                  'executions': 3 * len(cases),
                  'owned_c17_pch_executions': sum('owned_pch' in case for case in cases),
                  'metadata_optimization_controls': optimization_controls, 'cases': cases}
    except Exception as error:
        packages.write_json(receipt, {'schema': 'objc3c.native-async-packages.v1',
            'status': 'FAIL', 'sdk_seal': manifest['seal_sha256'], 'target': manifest.get('target'), 'cases': cases,
            'error': str(error)})
        raise
    packages.write_json(receipt, report)
    return report


def check_factory_metadata(metadata):
    """Validate the focused factory projection and template package surface."""
    projections={row['qualified_name'] for row in metadata['declarations']
                 if ';cxx-unnamed-record-projections:v2;' in row.get('canonical_type_identity','')}
    if not ('objc3.cxx-unnamed-record-projections.v2' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-unnamed-record-projections.v2' in metadata['required_semantics']")
    if not ({'NativeUnnamedTemplateProjections::First','NativeUnnamedTemplateProjections::Second',
            'NativeUnnamedTemplateProjections::Owned','NativeUnnamedTemplateProjections::Reader',
            'NativeUnnamedTemplateProjections::Wrapped','NativeUnnamedTemplateProjections::Ordered',
            'NativeUnnamedTemplateProjections::Kind','NativeUnnamedTemplateProjections::OtherKind',
            'NativeUnnamedTemplateProjections::EnumAnswer','NativeUnnamedTemplateProjections::OtherEnumAnswer',
            'NativeUnnamedTemplateProjections::MemberExplicit','NativeUnnamedTemplateProjections::EmptyMember',
            'NativeUnnamedTemplateProjections::Defaulted','NativeUnnamedTemplateProjections::TemplateDefault',
            'NativeUnnamedTemplateProjections::Answer','NativeUnnamedTemplateProjections::Different',
            'NativeUnnamedTemplateProjections::provider_first','NativeUnnamedTemplateProjections::provider_read'}<=projections):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeUnnamedTemplateProjections::First','NativeUnnamedTemplateProjections::Second',")
    incomplete={row['qualified_name'] for row in metadata['declarations']
                if ';cxx-incomplete-template-declarations:v2;' in row.get('canonical_type_identity','')}
    if ('objc3.cxx-incomplete-template-declarations.v2' not in metadata['required_semantics'] or
            not {'NativeIncompleteTemplates::Box','NativeIncompleteTemplates::Enclosing',
                 'NativeIncompleteTemplates::Wrapper','NativeIncompleteTemplates::value',
                 'NativeIncompleteTemplates::local','NativeIncompleteTemplates::Selection',
                 'NativeIncompleteTemplates::selected','NativeIncompleteTemplates::selected_local'} <= incomplete):
        raise ValueError('qualify_native_async_packages: incomplete template declaration metadata is incomplete')
    opaque_standard=[row for row in metadata['declarations']
                     if ';cxx-incomplete-template-declarations:v2;' in row.get('canonical_type_identity','')
                     and ';cxx-standard-library-specializations:v1;' in row.get('canonical_type_identity','')]
    if len(opaque_standard) < 2:
        raise ValueError('qualify_native_async_packages: opaque native standard specializations are missing')
    ordinary={'NativeUnnamedRecordProjections::First','NativeUnnamedRecordProjections::Second',
              'NativeUnnamedRecordProjections::Reader','NativeUnnamedRecordProjections::ReverseReader',
              'NativeUnnamedRecordProjections::NestedLeaf','NativeUnnamedRecordProjections::MemberExplicit',
              'NativeUnnamedRecordProjections::EnumAnswer','NativeUnnamedRecordProjections::OtherEnumAnswer',
              'NativeUnnamedRecordProjections::provider_read'}
    if not ordinary <= projections:
        raise ValueError('qualify_native_async_packages: ordinary unnamed-record projection metadata is incomplete')
    native_contracts={row['qualified_name'] for row in metadata['declarations']
                      if ';native-declaration-attributes:v6;' in row.get('canonical_type_identity','')}
    if not ({'NativeDeclarationAttributes::provider_object_size','NativeDeclarationAttributes::provider_dynamic_size',
            'NativeDeclarationAttributes::lifetime','NativeDeclarationAttributes::noescape',
            'NativeDeclarationAttributes::provider_callback','NativeDeclarationAttributes::provider_sentinel',
            'NativeDeclarationAttributes::checked','NativeDeclarationAttributes::checked_template',
            'NativeDeclarationAttributes::returns_twice','NativeDeclarationAttributes::provider_controlled',
            'NativeDeclarationAttributes::unoptimized','NativeDeclarationAttributes::enabled',
            'NativeDeclarationAttributes::inline_enabled','NativeDeclarationAttributes::enabled_template',
            'NativeDeclarationAttributes::EnabledMember::choose','NativeDeclarationAttributes::ordered',
            'NativeDeclarationAttributes::bounded','NativeDeclarationAttributes::renamed_enabled'}<=native_contracts):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeDeclarationAttributes::provider_object_size','NativeDeclarationAttributes::provider_dynamic_size',")
    standard_coroutines=[row for row in metadata['declarations']
                         if ';cxx-standard-coroutines:v1;' in row.get('canonical_type_identity','')]
    if not ('objc3.cxx-standard-coroutines.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-standard-coroutines.v1' in metadata['required_semantics']")
    if not ({'NativeStandardCoroutines::Task','NativeStandardCoroutines::External',
            'NativeStandardCoroutines::Promise','NativeStandardCoroutines::Handle',
            'NativeStandardCoroutines::erase','NativeStandardCoroutines::noop'}<= {row['qualified_name'] for row in standard_coroutines}):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeStandardCoroutines::Task','NativeStandardCoroutines::External',")
    traits=[row for row in standard_coroutines if ';cxx-coroutine-traits-specializations:v1;' in row['canonical_type_identity']]
    if not (len(traits)==2 and {row['kind'] for row in traits}=={'ClassTemplateSpecialization','ClassTemplatePartialSpecialization'}):
        raise ValueError("qualify_native_async_packages: required semantic check failed: len(traits)==2 and {row['kind'] for row in traits}=={'ClassTemplateSpecialization','ClassTemplatePartialSpecialization'}")
    if any(row.get('export_root') != 'NativeStandardCoroutines::External' for row in traits):
        raise ValueError('C++ package lost the exact external coroutine traits owner')
    native_attributes={row['qualified_name'] for row in metadata['declarations']
                       if ';native-declaration-attributes:v6;' in row.get('canonical_type_identity','')}
    if not ('objc3.native-declaration-attributes.v6' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.native-declaration-attributes.v6' in metadata['required_semantics']")
    if not ({'NativeDeclarationAttributes::Packet','NativeDeclarationAttributes::Aligned',
            'NativeDeclarationAttributes::Slot','NativeDeclarationAttributes::TypeAligned',
            'NativeDeclarationAttributes::Special','NativeDeclarationAttributes::partial',
            'NativeDeclarationAttributes::Compact','NativeDeclarationAttributes::Result',
            'NativeDeclarationAttributes::shared','NativeDeclarationAttributes::slow',
            'NativeDeclarationAttributes::fast','NativeDeclarationAttributes::answer'}<=native_attributes):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeDeclarationAttributes::Packet','NativeDeclarationAttributes::Aligned',")
    coroutine_bodies={row['qualified_name'] for row in metadata['declarations']
                      if ';cxx-coroutine-bodies:v1;' in row.get('canonical_type_identity','')}
    if not ('objc3.cxx-coroutine-bodies.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-coroutine-bodies.v1' in metadata['required_semantics']")
    if not ({'NativeCustomCoroutines::transformed','NativeCustomCoroutines::generic',
            'NativeCustomCoroutines::Worker::run','NativeCustomCoroutines::throwing',
            'NativeCustomCoroutines::closure'}<=coroutine_bodies):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeCustomCoroutines::transformed','NativeCustomCoroutines::generic',")
    foreign_attributes={row['qualified_name'] for row in metadata['declarations']
                        if ';foreign-import-attributes:v1;' in row.get('canonical_type_identity','')}
    if not ('objc3.foreign-import-attributes.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.foreign-import-attributes.v1' in metadata['required_semantics']")
    if not ({'NativeForeignAttributes::Value','NativeForeignAttributes::Handle',
            'NativeForeignAttributes::read','NativeForeignAttributes::increment',
            'NativeForeignAttributes::hidden'}<=foreign_attributes):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeForeignAttributes::Value','NativeForeignAttributes::Handle',")
    nested_types={row['qualified_name'] for row in metadata['declarations']
                  if ';cxx-nested-factory-types:v1;' in row.get('canonical_type_identity','')}
    if not ('objc3.cxx-nested-factory-types.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-nested-factory-types.v1' in metadata['required_semantics']")
    if not ({'NativeNestedFactoryTypes::Left','NativeNestedFactoryTypes::Right',
            'NativeNestedFactoryTypes::Code','NativeNestedFactoryTypes::Choice',
            'NativeNestedFactoryTypes::Integer','NativeNestedFactoryTypes::Wide',
            'NativeNestedFactoryTypes::Closure','NativeNestedFactoryTypes::Owned',
            'NativeNestedFactoryTypes::Wrapped','NativeNestedFactoryTypes::Holder',
            'NativeNestedFactoryTypes::shared','NativeNestedFactoryTypes::provider_owned'}<=nested_types):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeNestedFactoryTypes::Left','NativeNestedFactoryTypes::Right',")
    lambda_results={row['qualified_name'] for row in metadata['declarations']
                    if ';cxx-lambda-factory-results:v1;' in row.get('canonical_type_identity','')}
    if not ('objc3.cxx-lambda-factory-results.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-lambda-factory-results.v1' in metadata['required_semantics']")
    if not ({'NativeLambdaFactoryResults::First','NativeLambdaFactoryResults::Second',
            'NativeLambdaFactoryResults::Integer','NativeLambdaFactoryResults::Wide',
            'NativeLambdaFactoryResults::Outer','NativeLambdaFactoryResults::OuterWide',
            'NativeLambdaFactoryResults::Nested','NativeLambdaFactoryResults::Owned',
            'NativeLambdaFactoryResults::Wrapped','NativeLambdaFactoryResults::Holder',
            'NativeLambdaFactoryResults::shared','NativeLambdaFactoryResults::local',
            'NativeLambdaFactoryResults::Structural','NativeLambdaFactoryResults::provider_owned'}<=lambda_results):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeLambdaFactoryResults::First','NativeLambdaFactoryResults::Second',")
    closure_projections={row['qualified_name'] for row in metadata['declarations']
                         if ';cxx-closure-result-projections:v1;' in row.get('canonical_type_identity','')}
    if not ('objc3.cxx-closure-result-projections.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-closure-result-projections.v1' in metadata['required_semantics']")
    if not ({'NativeClosureResultProjections::First','NativeClosureResultProjections::Second',
            'NativeClosureResultProjections::Generic','NativeClosureResultProjections::Integer',
            'NativeClosureResultProjections::Wide','NativeClosureResultProjections::Owned',
            'NativeClosureResultProjections::Wrapped','NativeClosureResultProjections::Holder',
            'NativeClosureResultProjections::shared','NativeClosureResultProjections::local',
            'NativeClosureResultProjections::structural','NativeClosureResultProjections::provider_owned'}<=closure_projections):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeClosureResultProjections::First','NativeClosureResultProjections::Second',")
    value_arguments={row['qualified_name'] for row in metadata['declarations']
                     if ';cxx-factory-value-arguments:v1;' in row.get('canonical_type_identity','')}
    if not ('objc3.cxx-factory-value-arguments.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-factory-value-arguments.v1' in metadata['required_semantics']")
    if not ({'NativeFactoryValueArguments::First','NativeFactoryValueArguments::Other',
            'NativeFactoryValueArguments::Partial','NativeFactoryValueArguments::Generic',
            'NativeFactoryValueArguments::Packed','NativeFactoryValueArguments::Aliased',
            'NativeFactoryValueArguments::local','NativeFactoryValueArguments::provider_value'}<=value_arguments):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeFactoryValueArguments::First','NativeFactoryValueArguments::Other',")
    generic_factory_projections={row['qualified_name'] for row in metadata['declarations']
                       if ';cxx-generic-factory-projections:v1;' in row.get('canonical_type_identity','')}
    if not ('objc3.cxx-generic-factory-projections.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-generic-factory-projections.v1' in metadata['required_semantics']")
    if not ({'NativeGenericFactoryProjections::Integer','NativeGenericFactoryProjections::Wide',
            'NativeGenericFactoryProjections::Member','NativeGenericFactoryProjections::MemberWide',
            'NativeGenericFactoryProjections::Method','NativeGenericFactoryProjections::Owned',
            'NativeGenericFactoryProjections::Holder','NativeGenericFactoryProjections::Wrapped',
            'NativeGenericFactoryProjections::read','NativeGenericFactoryProjections::shared',
            'NativeGenericFactoryProjections::local','NativeGenericFactoryProjections::provider_owned'}<=generic_factory_projections):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeGenericFactoryProjections::Integer','NativeGenericFactoryProjections::Wide',")
    factory_template_arguments={row['qualified_name'] for row in metadata['declarations']
                       if ';cxx-factory-template-arguments:v1;' in row.get('canonical_type_identity','')}
    if not ('objc3.cxx-factory-template-arguments.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-factory-template-arguments.v1' in metadata['required_semantics']")
    if not ({'NativeFactoryTemplateArguments::Closed','NativeFactoryTemplateArguments::Nested',
            'NativeFactoryTemplateArguments::Other','NativeFactoryTemplateArguments::Packed',
            'NativeFactoryTemplateArguments::Aliased','NativeFactoryTemplateArguments::ArrayBox',
            'NativeFactoryTemplateArguments::MemberBox','NativeFactoryTemplateArguments::OwnedBox',
            'NativeFactoryTemplateArguments::deduced','NativeFactoryTemplateArguments::closed_lambda',
            'NativeFactoryTemplateArguments::provider_value','NativeFactoryTemplateArguments::provider_owned'}<=factory_template_arguments):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeFactoryTemplateArguments::Closed','NativeFactoryTemplateArguments::Nested',")
    factory_type_projections={row['qualified_name'] for row in metadata['declarations']
                       if ';cxx-factory-type-projections:v1;' in row.get('canonical_type_identity','')}
    if not ('objc3.cxx-factory-type-projections.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-factory-type-projections.v1' in metadata['required_semantics']")
    if not ({'NativeFactoryTypeProjections::First','NativeFactoryTypeProjections::Second',
            'NativeFactoryTypeProjections::Chosen','NativeFactoryTypeProjections::Reader',
            'NativeFactoryTypeProjections::ReverseReader','NativeFactoryTypeProjections::Holder',
            'NativeFactoryTypeProjections::Derived',
            'NativeFactoryTypeProjections::read','NativeFactoryTypeProjections::shared',
            'NativeFactoryTypeProjections::pointer','NativeFactoryTypeProjections::reference',
            'NativeFactoryTypeProjections::Member','NativeFactoryTypeProjections::member',
            'NativeFactoryTypeProjections::provider_read','NativeFactoryTypeProjections::provider_shared',
            'NativeFactoryTypeProjections::provider_chosen','NativeFactoryTypeProjections::Owned',
            'NativeFactoryTypeProjections::provider_owned','NativeFactoryTypeProjections::provider_owned_value'}<=factory_type_projections):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeFactoryTypeProjections::First','NativeFactoryTypeProjections::Second',")
    for name,marker in [('NativeFactoryValueArguments::slot','cxx-variable-specializations'),
                        ('NativeFactoryValueArguments::read','cxx-function-specializations'),
                        ('NativeFactoryValueArguments::Box','cxx-class-partial-specializations'),
                        ('NativeFactoryTemplateArguments::slot','cxx-variable-specializations'),
                        ('NativeFactoryTemplateArguments::read','cxx-function-specializations'),
                        ('NativeFactoryTemplateArguments::Box','cxx-class-partial-specializations')]:
        rows=[row for row in metadata['declarations'] if row['qualified_name']==name and
              ';'+marker+':v1;' in row.get('canonical_type_identity','')]
        if not (len(rows)==1 and rows[0].get('native_symbol_name')):
            raise ValueError(name+' lost its exact specialization owner')



def check_cpp_metadata(metadata):
    if not has_async(metadata['declarations']):
        raise ValueError('native async interface erased the callable effect')
    if not has_checked_async(metadata['declarations']):
        raise ValueError('native async interface erased checked error identity')
    members = [row for row in metadata['declarations']
               if row.get('kind') in ('CXXMethod', 'CXXConstructor',
                                      'CXXDestructor', 'CXXConversion')]
    if (not members or not has_checked_async(members)
            or 'objc3.cxx-member-interfaces.v1' not in metadata['required_semantics']
            or any(not row.get('native_symbol_name') for row in members
                   if ';deleted=1' not in row.get('canonical_type_identity', ''))):
        raise ValueError('native async interface lost owned C++ member contracts')
    objc_methods = [row for row in metadata['declarations']
                    if row.get('kind') == 'ObjCMethod']
    if not has_checked_async(objc_methods):
        raise ValueError('native async interface lost Objective-C method effects')
    names = {row['qualified_name']: row for row in metadata['declarations']}
    if 'objc3.cxx-async-definitions.v1' not in metadata['required_semantics']:
        raise ValueError('C++ package lost its async-definition capability')
    for name, abi in (('native_published_isolation_frame', 'c-frame-v1'),
                      ('native_published_isolation_task', 'cxx-task-v1'),
                      ('native_published_task_await', 'cxx-task-v1'),
                      ('native_published_task_entry_frame', 'c-frame-v1'),
                      ('native_published_task_entry', 'cxx-task-v1'),
                      ('native_published_frame_await', 'cxx-task-v1')):
        declaration = names.get(name, {})
        if (not has_async(declaration) or
                ';cxx-async-definitions:v1;' not in declaration.get('canonical_type_identity', '') or
                abi not in declaration.get('effects', {}).get('async_abi_identity', '')):
            raise ValueError('published async body lost its contract: ' + name)
    if 'objc3.sdk-runtime-declarations.v1' not in metadata['required_semantics']:
        raise ValueError('C++ package lost its pinned runtime-declaration capability')
    effectful_members=[row for row in metadata['declarations']
                       if ';cxx-effectful-template-members:v1;' in row.get('canonical_type_identity','')]
    if not ('objc3.cxx-effectful-template-members.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-effectful-template-members.v1' in metadata['required_semantics']")
    dependent_awaits={row['qualified_name'] for row in metadata['declarations']
        if ';native-dependent-await:v1;' in row.get('canonical_type_identity','')}
    if ('objc3.native-dependent-await.v1' not in metadata.get('required_semantics',[]) or
        not {'NativeExplicitStorage::generic','NativeExplicitStorage::member_generic','NativeExplicitStorage::task_generic','NativeExplicitStorage::raw_factory_group'}<=dependent_awaits):
        raise ValueError('C++ package lost native dependent await identity')
    check_factory_metadata(metadata)
    local_factory_results={row['qualified_name'] for row in metadata['declarations']
                       if ';cxx-local-factory-results:v1;' in row.get('canonical_type_identity','')}
    if not ('objc3.cxx-local-factory-results.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-local-factory-results.v1' in metadata['required_semantics']")
    if not ({'NativeLocalFactoryResults::named','NativeLocalFactoryResults::unnamed',
            'NativeLocalFactoryResults::owned','NativeLocalFactoryResults::enumeration',
            'NativeLocalFactoryResults::anonymous_enum','NativeLocalFactoryResults::union_value',
            'NativeLocalFactoryResults::nested','NativeLocalFactoryResults::closure',
            'NativeLocalFactoryResults::templated'}<=local_factory_results):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeLocalFactoryResults::named','NativeLocalFactoryResults::unnamed',")
    closure_factories={row['qualified_name'] for row in metadata['declarations']
                       if ';cxx-closure-factories:v1;' in row.get('canonical_type_identity','')}
    if not ('objc3.cxx-closure-factories.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-closure-factories.v1' in metadata['required_semantics']")
    if not ({'NativeClosureFactories::State','NativeClosureFactories::concrete',
            'NativeClosureFactories::generic','NativeClosureFactories::mutable_factory',
            'NativeClosureFactories::reference_factory','NativeClosureFactories::nested_factory',
            'NativeClosureFactories::owned_factory','NativeClosureFactories::task_factory',
            'NativeClosureFactories::frame_factory','NativeClosureFactories::checked_factory'}<=closure_factories):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeClosureFactories::State','NativeClosureFactories::concrete',")
    effectful_lambdas={row['qualified_name'] for row in metadata['declarations']
                      if ';cxx-effectful-lambdas:v1;' in row.get('canonical_type_identity','')}
    if not ('objc3.cxx-effectful-lambdas.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-effectful-lambdas.v1' in metadata['required_semantics']")
    if not ({'NativeEffectLambdas::task','NativeEffectLambdas::frame',
            'NativeEffectLambdas::checked','NativeEffectLambdas::checked_task',
            'NativeEffectLambdas::factory','NativeEffectLambdas::owned_factory'}<=effectful_lambdas):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeEffectLambdas::task','NativeEffectLambdas::frame',")
    address_arguments={row['qualified_name'] for row in metadata['declarations']
                       if ';cxx-address-template-arguments:v1;' in row.get('canonical_type_identity','')}
    if not ('objc3.cxx-address-template-arguments.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-address-template-arguments.v1' in metadata['required_semantics']")
    if not ({'NativeAddressArguments::Bound','NativeAddressArguments::Object',
            'NativeAddressArguments::Function','NativeAddressArguments::Member',
            'NativeAddressArguments::Ref','NativeAddressArguments::Element',
            'NativeAddressArguments::End'}<=address_arguments):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeAddressArguments::Bound','NativeAddressArguments::Object',")
    projections=[row for row in metadata['declarations']
                 if ';cxx-template-callable-projections:v1;' in row.get('canonical_type_identity','')]
    if not ('objc3.cxx-template-callable-projections.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-template-callable-projections.v1' in metadata['required_semantics']")
    projection_names={row['qualified_name'] for row in projections}
    if not ({'NativeCallableProjections::Callback','NativeCallableProjections::FrameCallback',
            'NativeCallableProjections::callback','NativeCallableProjections::dependent',
            'NativeCallableProjections::dependent_task','NativeCallableProjections::Family',
            'NativeCallableProjections::Concrete','NativeCallableProjections::Checked',
            'NativeCallableProjections::Member','NativeCallableProjections::member',
            'NativeCallableProjections::partial','NativeCallableProjections::stored'}<=projection_names):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {'NativeCallableProjections::Callback','NativeCallableProjections::FrameCallback',")

    effectful_member_names={row['qualified_name'] for row in effectful_members}
    if not (effectful_member_names=={
        'NativeEffectMembers::Family','NativeEffectMembers::Concrete',
        'NativeCallableProjections::Family','NativeCallableProjections::Concrete',
        'NativeExplicitStorage::MemberEntries'}):
        raise ValueError('effectful template-member inventory differs: '+
                         ', '.join(sorted(effectful_member_names)))
    for name,abi in [('Callback','cxx-task-v1'),('FrameCallback','c-frame-v1'),
                     ('Member','cxx-task-v1'),('callback','cxx-task-v1'),('member','cxx-task-v1')]:
        row=next(row for row in projections if row['qualified_name']=='NativeCallableProjections::'+name)
        if not (row['effects']['async'] and abi in row['effects']['async_abi_identity']):
            raise ValueError("qualify_native_async_packages: required semantic check failed: row['effects']['async'] and abi in row['effects']['async_abi_identity']")
    effectful_templates=[row for row in metadata['declarations']
                         if row['kind']=='FunctionTemplate' and
                         ';cxx-effectful-function-templates:v1;' in row.get('canonical_type_identity','')]
    if not ('objc3.cxx-effectful-function-templates.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-effectful-function-templates.v1' in metadata['required_semantics']")
    effectful_template_names={row['qualified_name'] for row in effectful_templates}
    if not (effectful_template_names=={
        'NativeEffectTemplates::task','NativeEffectTemplates::frame',
        'NativeEffectTemplates::checked','NativeEffectTemplates::checked_task',
        'NativeCallableProjections::task','NativeCallableProjections::frame',
        'NativeCallableProjections::provider','NativeCallableProjections::dependent',
        'NativeCallableProjections::dependent_task',
        'NativeExplicitStorage::factory_frame','NativeExplicitStorage::generic',
        'NativeExplicitStorage::member_generic','NativeExplicitStorage::raw_factory_group',
        'NativeExplicitStorage::task_generic'}):
        raise ValueError('effectful function-template inventory differs: '+
                         ', '.join(sorted(effectful_template_names)))
    closed_patterns=[row for row in metadata['declarations']
                     if ';cxx-closed-parent-patterns:v1;' in row.get('canonical_type_identity','')]
    if not ('objc3.cxx-closed-parent-patterns.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-closed-parent-patterns.v1' in metadata['required_semantics']")
    if not ({row['qualified_name'] for row in closed_patterns}=={'NativeClosedPatterns::Outer'}):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {row['qualified_name'] for row in closed_patterns}=={'NativeClosedPatterns::Outer'}")
    closed_members=[row for row in metadata['declarations']
                    if ';cxx-closed-parent-members:v1;' in row.get('canonical_type_identity','')]
    if not ('objc3.cxx-closed-parent-members.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-closed-parent-members.v1' in metadata['required_semantics']")
    if not ({row['qualified_name'] for row in closed_members}=={
        'NativeClosedParents::Outer','NativeCallableProjections::Family'}):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {row['qualified_name'] for row in closed_members}=={")
    dependent_partials=[row for row in metadata['declarations']
                        if ';cxx-dependent-member-partials:v1;' in row.get('canonical_type_identity','')]
    if not ('objc3.cxx-dependent-member-partials.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-dependent-member-partials.v1' in metadata['required_semantics']")
    if not ({row['qualified_name'] for row in dependent_partials}=={'NativeDependentPartials::Outer'}):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {row['qualified_name'] for row in dependent_partials}=={'NativeDependentPartials::Outer'}")
    special_member_specs=[row for row in metadata['declarations']
                          if ';cxx-concrete-special-member-specializations:v1;' in row.get('canonical_type_identity','')]
    if not ('objc3.cxx-concrete-special-member-specializations.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-concrete-special-member-specializations.v1' in metadata['required_semantics']")
    if not ({row['qualified_name'] for row in special_member_specs}=={'NativeConcreteOperators'}):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {row['qualified_name'] for row in special_member_specs}=={'NativeConcreteOperators'}")
    member_variable_specs=[row for row in metadata['declarations']
                           if ';cxx-concrete-member-variable-specializations:v1;' in row.get('canonical_type_identity','')]
    if not ('objc3.cxx-concrete-member-variable-specializations.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-concrete-member-variable-specializations.v1' in metadata['required_semantics']")
    if not ({row['qualified_name'] for row in member_variable_specs}=={'NativeDetached::Concrete'}):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {row['qualified_name'] for row in member_variable_specs}=={'NativeDetached::Concrete'}")
    member_function_specs=[row for row in metadata['declarations']
                           if ';cxx-concrete-member-function-specializations:v1;' in row.get('canonical_type_identity','')]
    if not ('objc3.cxx-concrete-member-function-specializations.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-concrete-member-function-specializations.v1' in metadata['required_semantics']")
    if not ({row['qualified_name'] for row in member_function_specs}=={
        'NativeDetached::Concrete','NativeConcreteOperators','NativeCallableProjections::Concrete'}):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {row['qualified_name'] for row in member_function_specs}=={")
    member_class_specs=[row for row in metadata['declarations']
                        if ';cxx-concrete-member-class-specializations:v1;' in row.get('canonical_type_identity','')]
    if not ('objc3.cxx-concrete-member-class-specializations.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-concrete-member-class-specializations.v1' in metadata['required_semantics']")
    if not ({row['qualified_name'] for row in member_class_specs}=={'NativeDetached::Concrete'}):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {row['qualified_name'] for row in member_class_specs}=={'NativeDetached::Concrete'}")
    detached_nested=[row for row in metadata['declarations']
                     if ';cxx-detached-nested-templates:v1;' in row.get('canonical_type_identity','')]
    if not ('objc3.cxx-detached-nested-templates.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-detached-nested-templates.v1' in metadata['required_semantics']")
    if not ({row['qualified_name'] for row in detached_nested}=={'NativeDetached::Family','NativeDetached::Concrete','NativePartialFamily'}):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {row['qualified_name'] for row in detached_nested}=={'NativeDetached::Family','NativeDetached::Concrete','NativePartialFamily'}")
    detached_data=[row for row in metadata['declarations']
                   if ';cxx-detached-static-data-templates:v1;' in row.get('canonical_type_identity','')]
    if not ('objc3.cxx-detached-static-data-templates.v1' in metadata['required_semantics']):
        raise ValueError("qualify_native_async_packages: required semantic check failed: 'objc3.cxx-detached-static-data-templates.v1' in metadata['required_semantics']")
    if not ({row['qualified_name'] for row in detached_data}=={'NativeDetached::Family','NativeDetached::Concrete','NativePartialFamily'}):
        raise ValueError("qualify_native_async_packages: required semantic check failed: {row['qualified_name'] for row in detached_data}=={'NativeDetached::Family','NativeDetached::Concrete','NativePartialFamily'}")
    detached_callables=[row for row in metadata['declarations']
                 if ';cxx-detached-callable-templates:v1;' in row.get('canonical_type_identity','')]
    if ('objc3.cxx-detached-callable-templates.v1' not in metadata['required_semantics'] or
            {row['qualified_name'] for row in detached_callables}!={'NativeDetached::Family','NativeDetached::Concrete','NativePartialFamily'}):
        raise ValueError('C++ package lost detached callable owner definitions')
    external_variables=[row for row in metadata['declarations']
                 if ';cxx-variable-specialization-storage:v1;' in row.get('canonical_type_identity','')]
    external_variable_names={row['qualified_name'] for row in external_variables}
    if ('objc3.cxx-variable-specialization-storage.v1' not in metadata['required_semantics'] or
            external_variable_names!={'native_external_object','native_external_special','native_external_tls','native_zero_special',
                'NativeCallableProjections::stored','NativeIncompleteTemplates::local',
                'NativeIncompleteTemplates::selected','NativeIncompleteTemplates::selected_local',
                'NativeIncompleteTemplates::value'}):
        raise ValueError('explicit specialization storage inventory differs: '+
                         ', '.join(sorted(external_variable_names)))
    partial_variables=[row for row in metadata['declarations']
                 if ';cxx-variable-partial-specializations:v1;' in row.get('canonical_type_identity','')]
    partial_variable_names={row['qualified_name'] for row in partial_variables}
    if ('objc3.cxx-variable-partial-specializations.v1' not in metadata['required_semantics'] or
            partial_variable_names!={'native_partial_shared','native_partial_tls','native_partial_count','native_partial_width','native_partial_auto','native_partial_size','native_partial_ordinary','NativeCallableProjections::partial','NativeDeclarationAttributes::partial','NativeIncompleteTemplates::selected','NativeIncompleteTemplates::selected_local'}):
        raise ValueError('partial variable-specialization inventory differs: '+
                         ', '.join(sorted(partial_variable_names)))
    partial_classes=[row for row in metadata['declarations']
                 if ';cxx-class-partial-specializations:v1;' in row.get('canonical_type_identity','')]
    partial_class_names={row['qualified_name'] for row in partial_classes}
    if ('objc3.cxx-class-partial-specializations.v1' not in metadata['required_semantics'] or
            partial_class_names!={'NativePartialFamily','NativePartialCount','NativePartialPack','NativePartialTemplate','NativeFactoryTemplateArguments::Box','NativeFactoryValueArguments::Box','NativeDeclarationAttributes::Projected','NativeUnnamedTemplateProjections::Box','NativeIncompleteTemplates::Selection'}):
        raise ValueError('partial class-specialization inventory differs: '+
                         ', '.join(sorted(partial_class_names)))
    class_specializations=[row for row in metadata['declarations']
                 if ';cxx-class-specializations:v1;' in row.get('canonical_type_identity','')]
    class_specialization_names={row['qualified_name'] for row in class_specializations}
    if ('objc3.cxx-class-specializations.v1' not in metadata['required_semantics'] or
            class_specialization_names!={'NativeExplicitFamily','NativeExplicitNumber','NativePartialFamily','NativePartialCount','NativePartialPack','NativePartialTemplate','NativeAddressArguments::Selection','NativeFactoryTemplateArguments::Box','NativeFactoryValueArguments::Box','NativeDeclarationAttributes::Special','NativeDeclarationAttributes::Projected','NativeUnnamedTemplateProjections::Box','NativeIncompleteTemplates::Selection'}):
        raise ValueError('class-specialization inventory differs: '+
                         ', '.join(sorted(class_specialization_names)))
    variable_specializations=[row for row in metadata['declarations']
                 if ';cxx-variable-specializations:v1;' in row.get('canonical_type_identity','')]
    variable_symbols = {row.get('native_symbol_name') for row in variable_specializations}
    if ('objc3.cxx-variable-specializations.v1' not in metadata['required_semantics'] or
            len(variable_specializations)!=17 or len(variable_symbols)!=17 or not all(variable_symbols)):
        raise ValueError('explicit variable-specialization binding inventory differs: '
                         f'rows={len(variable_specializations)}, symbols='
                         f'{len(variable_symbols)}, names='+
                         ', '.join(sorted(row['qualified_name'] for row in variable_specializations)))
    specialized=[row for row in metadata['declarations']
                 if ';cxx-function-specializations:v1;' in row.get('canonical_type_identity','')]
    function_symbols = {row.get('native_symbol_name') for row in specialized}
    if ('objc3.cxx-function-specializations.v1' not in metadata['required_semantics'] or
            len(specialized)!=12 or len(function_symbols)!=12 or not all(function_symbols)):
        raise ValueError('C++ package lost exact explicit function specialization bindings')
    for capability in ('objc3.cxx-template-template-parameters.v1',
                       'objc3.cxx-nominal-alias-templates.v1'):
        if capability not in metadata['required_semantics']:
            raise ValueError('C++ package lost template argument contract: '+capability)
    if not names.get('NativeTTAlias', {}).get('native_symbol_name', '').startswith('__objc3_m_'):
        raise ValueError('C++ package lost nominal alias ABI owner')
    if ('objc3.cxx-concrete-nested-templates.v1' not in metadata['required_semantics'] or
            ';cxx-concrete-nested-templates:v1;' not in names.get(
                'NativeConcreteTemplates', {}).get('canonical_type_identity', '')):
        raise ValueError('C++ package lost concrete nested class-template ownership')
    if ('objc3.cxx-concrete-member-templates.v1' not in metadata['required_semantics'] or
            ';cxx-concrete-member-templates:v1;' not in names.get(
                'NativeConcreteTemplates', {}).get('canonical_type_identity', '')):
        raise ValueError('C++ package lost concrete member template ownership')
    if 'objc3.cxx-variadic-templates.v1' not in metadata['required_semantics']:
        raise ValueError('C++ package lost variadic template publication capability')
    for name in ('native_variadic_sum', 'NativeVariadic'):
        if ';cxx-variadic-templates:v1;' not in names.get(name, {}).get('canonical_type_identity', ''):
            raise ValueError('C++ package lost variadic template identity: ' + name)
    for name in ('native_published_runtime', 'native_published_group',
                 'native_published_raw_task', 'native_published_actor',
                 'NativePublishedRuntime::run'):
        declaration = names.get(name, {})
        identity = declaration.get('canonical_type_identity', '')
        if (not has_async(declaration) or
                ';sdk-runtime-declarations:v1;' not in identity or
                ';cxx-async-definitions:v1;' not in identity or
                'cxx-task-v1' not in declaration.get('effects', {}).get('async_abi_identity', '')):
            raise ValueError('published runtime request lost its contract: ' + name)
    if ';sdk-runtime-declarations:v1;' not in names.get(
            'native_published_checkpoint', {}).get('canonical_type_identity', ''):
        raise ValueError('published runtime constant lost its contract')
    for name, contract in (
            ('NativeForeignRef', ':retainable-family'),
            ('NativeIntegratedRef', 'objc-integrated'),
            ('NativeIntegratedAlias', 'objc-integrated'),
            ('native_foreign_consume', 'family-release'),
            ('NativeForeignConsumer', ':cf-consumed'),
            ('native_foreign_consume', ':cf-consumed'),
            ('native_foreign_forward', ':cf-consumed'),
            ('NativeRetainedFactory', ':ns-returns-retained'),
            ('native_foreign_borrow', 'returns-borrowed')):
        declaration = names.get(name, {})
        if contract not in declaration.get('effects', {}).get('ownership_identity', ''):
            raise ValueError('source-free package lost callable ownership: ' + name)
    ownership_overloads = [row for row in metadata['declarations']
                           if row.get('qualified_name') == 'native_foreign_select']
    if (len(ownership_overloads) != 2 or
            len({row['stable_id'] for row in ownership_overloads}) != 2 or
            len({row.get('native_symbol_name') for row in ownership_overloads}) != 2):
        raise ValueError('foreign callback overloads lost distinct USRs or native symbols')
    scope = names.get('native_module_scoped', {})
    scope_effects = scope.get('effects', {})
    if (not has_async(scope) or
            'cxx-task-v1' not in scope_effects.get('async_abi_identity', '') or
            'task-boundary:4' not in scope_effects.get('actor_isolation_identity', '')):
        raise ValueError('C++ task scope lost its callable ABI or group contract')
    if 'objc3.cxx-class-lifecycles.v1' not in metadata['required_semantics']:
        raise ValueError('nontrivial C++ class package lost its lifecycle capability')
    for kind in ('CXXConstructor', 'CXXDestructor', 'CXXConversion'):
        if not any(row['kind'] == kind for row in metadata['declarations']):
            raise ValueError('nontrivial C++ class package lost declaration kind: ' + kind)
    for name in ('NativeClassValue', 'NativeMoveOnly', 'NativeDeletedMember'):
        if ';cxx-class-lifecycle:v1;' not in names.get(name, {}).get('canonical_type_identity', ''):
            raise ValueError('class package lost structural lifecycle identity: ' + name)
    deleted_member = names.get('NativeDeletedMember::number', {})
    if ';deleted=1' not in deleted_member.get('canonical_type_identity', ''):
        raise ValueError('deleted aggregate member lost its unavailable declaration identity')
    if 'objc3.cxx-class-structure.v1' not in metadata['required_semantics']:
        raise ValueError('C++ class package lost its base/defaulting capability')
    for name in ('NativeAggregate', 'NativeDefaultedValue', 'NativeDerivedValue', 'NativeAccessValue'):
        identity = names.get(name, {}).get('canonical_type_identity', '')
        if ';cxx-class-structure:v1;' not in identity or ';base=' not in identity:
            raise ValueError('C++ class package lost base layout identity: ' + name)
    if not any(';defaulted=1;' in row.get('canonical_type_identity', '')
               for row in metadata['declarations']):
        raise ValueError('C++ class package lost defaulted special member identity')
    access = names['NativeAccessValue']['canonical_type_identity']
    if ':access=private' not in access or ':access=protected' not in access:
        raise ValueError('C++ class package lost private/protected base access')
    if 'objc3.cxx-class-dispatch.v1' not in metadata['required_semantics']:
        raise ValueError('C++ class package lost its virtual dispatch capability')
    for name in ('NativeVirtualRoot', 'NativeVirtualLeft', 'NativeVirtualRight', 'NativeVirtualDiamond'):
        row = names.get(name, {})
        identity = row.get('canonical_type_identity', '')
        if (';cxx-class-dispatch:v1;' not in identity or
                not row.get('native_symbol_name', '').startswith('__objc3_m_')):
            raise ValueError('C++ class package lost dispatch/type ownership: ' + name)
    diamond = names['NativeVirtualDiamond']['canonical_type_identity']
    if ';vbase=' not in diamond or ';final=1' not in diamond:
        raise ValueError('C++ class package lost shared virtual base/final identity')
    root_score = names.get('NativeVirtualRoot::score', {}).get('canonical_type_identity', '')
    final_score = names.get('NativeVirtualDiamond::score', {}).get('canonical_type_identity', '')
    if ';pure=1' not in root_score or ';override=' not in final_score or ';final=1' not in final_score:
        raise ValueError('C++ class package lost pure/override/final member contracts')
    if 'objc3.cxx-namespaces.v1' not in metadata['required_semantics']:
        raise ValueError('C++ package lost its named namespace capability')
    for name in ('NativePublished', 'NativePublished::v1', 'NativePublished::v1::Value',
                 'NativePublished::v1::frame', 'NativeOther::Scalar'):
        if ';cxx-namespaces:v1;' not in names.get(name, {}).get('canonical_type_identity', ''):
            raise ValueError('C++ package lost namespace/inline scope identity: ' + name)
    aliases = [names.get(name, {}).get('stable_id')
               for name in ('NativePublished::v1::Scalar', 'NativeOther::Scalar')]
    if not all(aliases) or aliases[0] == aliases[1]:
        raise ValueError('C++ namespace aliases lost distinct native declaration identities')
    if 'objc3.cxx-nested-types.v1' not in metadata['required_semantics']:
        raise ValueError('C++ package lost its nested type capability')
    for name in ('NativeFamily','NativeFamily::Value','NativeFamily::Kind','NativeFamily::Result'):
        if ';cxx-nested-types:v1;' not in names.get(name,{}).get('canonical_type_identity',''):
            raise ValueError('C++ package lost nested type identity: '+name)
    if ';access=private' not in names.get('NativeFamily::Hidden',{}).get('canonical_type_identity',''):
        raise ValueError('C++ package lost private nested access')
    if 'objc3.cxx-using.v2' not in metadata['required_semantics']:
        raise ValueError('C++ package lost its using capability')
    if not any(row['kind']=='UsingDirective' for row in metadata['declarations']):
        raise ValueError('C++ package lost its using-directive')
    for semantic, name, marker in (
        ('objc3.cxx-block-expressions.v3', 'native_published_block', ';cxx-block-expressions:v3;'),
        ('objc3.cxx-block-expressions.v3', 'NativeBlockValues::exercise', ';cxx-block-expressions:v3;'),
        ('objc3.cxx-block-expressions.v3', 'NativeBlockValues::producer_exercise', ';cxx-block-expressions:v3;'),
        ('objc3.cxx-block-expressions.v3', 'NativeBlockValues::shared_producer_exercise', ';cxx-block-expressions:v3;'),
        ('objc3.automatic-owner-unwind.v2', 'NativeBlockValues::exercise', ';automatic-owner-unwind:v2;'),
        ('objc3.native-subobject-cleanup.v5', 'NativeBlockValues::Slots', ';native-subobject-cleanup:v5;'),
        ('objc3.cxx-statement-expressions.v1', 'native_published_statement', ';cxx-statement-expressions:v1;'),
        ('objc3.cxx-local-types.v2', 'native_published_local_type', ';cxx-local-types:v2;'),
        ('objc3.cxx-unnamed-local-types.v1', 'native_unnamed_nested', ';cxx-unnamed-local-types:v1;'),
        ('objc3.cxx-generic-local-lambdas.v2', 'native_generic_local', ';cxx-generic-local-lambdas:v2;'),
        ('objc3.cxx-union-values.v1', 'NativePlainUnion', ';cxx-union-values:v1;'),
        ('objc3.cxx-concepts.v2', 'NativeNumber', ';cxx-concepts:v2;'),
        ('objc3.cxx-function-templates.v2', 'native_template_add', ';cxx-function-templates:v2;'),
        ('objc3.cxx-alias-templates.v2', 'NativeTemplatePointer', ';cxx-alias-templates:v2;'),
        ('objc3.cxx-variable-templates.v2', 'native_template_answer', ';cxx-variable-templates:v2;'),
        ('objc3.cxx-class-templates.v4', 'NativeTemplateBox', ';cxx-class-templates:v4;'),
        ('objc3.cxx-template-structure.v1', 'NativeTemplateRoot', ';cxx-template-structure:v1;'),
        ('objc3.cxx-template-deduction.v1', 'native_template_deduced_add', ';cxx-template-deduction:v1;'),
    ):
        if semantic not in metadata.get('required_semantics', []):
            raise ValueError('missing local expression capability: ' + semantic)
        if marker not in names.get(name, {}).get('canonical_type_identity', ''):
            raise ValueError('missing local expression identity: ' + name)
    if 'objc3.cxx-friends.v3' not in metadata.get('required_semantics', []):
        raise ValueError('missing C++ friend capability')
    for name in ('NativeFriendValue', 'native_friend_reveal', 'native_friend_external', 'native_friend_delayed'):
        if ';cxx-friends:v3;' not in names.get(name, {}).get('canonical_type_identity', ''):
            raise ValueError('missing C++ friend identity: ' + name)
    if 'objc3.cxx-thread-local.v1' not in metadata.get('required_semantics', []):
        raise ValueError('missing C++ thread-local capability')
    for name in ('native_thread_value', 'native_inline_thread_value', 'NativeThreadState', 'native_local_thread_value'):
        if ';cxx-thread-local:v1;' not in names.get(name, {}).get('canonical_type_identity', ''):
            raise ValueError('missing C++ thread-local identity: ' + name)
    if 'objc3.cxx-lambda-expressions.v2' not in metadata.get('required_semantics', []):
        raise ValueError('C++ package lost its lambda-expression capability')
    for name in ('native_closure', 'NativeClosureDefaults', 'native_closure_frame'):
        if ';cxx-lambda-expressions:v2;' not in names.get(name, {}).get('canonical_type_identity', ''):
            raise ValueError('C++ package lost lambda-expression identity: ' + name)
    if 'objc3.cxx-namespace-attributes.v1' not in metadata.get('required_semantics', []):
        raise ValueError('C++ package lost its namespace attribute capability')
    for name in ('NativeHiddenScope', 'NativeVersioned::v2'):
        if ';cxx-namespace-attributes:v1;' not in names.get(name, {}).get('canonical_type_identity', ''):
            raise ValueError('C++ package lost namespace attribute identity: ' + name)
    if 'objc3.cxx-immediate-defaulting.v1' not in metadata.get('required_semantics', []):
        raise ValueError('C++ package lost its immediate defaulting capability')
    for name in ('NativeImmediate', 'NativeImmediateOut'):
        if ';cxx-immediate-defaulting:v1;' not in names.get(name, {}).get('canonical_type_identity', ''):
            raise ValueError('C++ package lost record-owned immediate defaulting: ' + name)
    if 'objc3.cxx-out-of-line-defaulting.v1' not in metadata.get('required_semantics', []):
        raise ValueError('C++ package lost its out-of-line defaulting capability')
    if ';cxx-out-of-line-defaulting:v1;' not in names.get('NativeOutOfLineDefaulted', {}).get('canonical_type_identity', ''):
        raise ValueError('C++ package lost record-owned out-of-line defaulting identity')
    if 'objc3.cxx-defaulted-comparisons.v1' not in metadata.get('required_semantics', []):
        raise ValueError('C++ package lost its defaulted-comparison capability')
    for name in ('NativeComparable', 'NativeFriendComparable', 'NativeDerivedComparable'):
        if ';cxx-defaulted-comparisons:v1;' not in names.get(name, {}).get('canonical_type_identity', ''):
            raise ValueError('C++ package lost record-owned defaulted comparisons: ' + name)
    if 'objc3.cxx-definitions.v1' not in metadata.get('required_semantics', []):
        raise ValueError('C++ package lost its inline/constexpr definition capability')
    if ';cxx-definitions:v1;' not in names.get('NativeInline::Value', {}).get('canonical_type_identity', ''):
        raise ValueError('C++ package lost its record-owned inline definition identity')
    if 'objc3.cxx-declaration-expressions.v1' not in metadata.get('required_semantics', []):
        raise ValueError('missing C++ declaration-expression capability')
    if ';cxx-declaration-expressions:v1;' not in names.get('NativeDefaults::Object', {}).get('canonical_type_identity', ''):
        raise ValueError('missing record-owned declaration-expression identity')
    if ';cxx-using:v2;' not in names.get('NativeInherited',{}).get('canonical_type_identity',''):
        raise ValueError('C++ package lost member using/inherited constructor identity')
    for name in ('native_module_reference', 'NativeModuleWorker::frame_borrow'):
        declaration = names.get(name, {})
        if (not has_async(declaration) or
                'c-frame-v1' not in declaration.get('effects', {}).get('async_abi_identity', '') or
                not declaration.get('native_symbol_name')):
            raise ValueError('native borrowed frame lost its callable/member identity: ' + name)
    for name in ('native_module_frame', 'native_module_object_frame',
                 'native_module_block_frame'):
        if name not in names:
            raise ValueError('native async C frame factory missing: ' + name)
    for name in ('native_module_record', 'native_module_complex_value',
                 'native_module_data_value'):
        if name not in names or not has_checked_async(names[name]):
            raise ValueError('native async value interface lost checked identity: ' + name)
    for name in ('native_module_async_factory', 'native_module_checked_factory',
                 'native_module_async_block', 'native_module_checked_block'):
        if name not in names or not has_async(names[name]):
            raise ValueError('native async Block interface lost effects: ' + name)
    if not has_checked_async(names['native_module_checked_block']):
        raise ValueError('native async Block interface lost checked error identity')


def metadata_controls(metadata: dict) -> dict:
    """Use a real provider as the positive control for single-field omissions."""
    check_cpp_metadata(metadata)
    outcomes = {}

    def observe(label, changed):
        try:
            check_cpp_metadata(changed)
        except (ValueError, KeyError) as error:
            outcomes[label] = f'{type(error).__name__}: {error}'
        else:
            outcomes[label] = None

    for field in ('required_semantics', 'declarations'):
        values = metadata[field]
        for index in range(len(values)):
            observe(f'{field}:{index}', {**metadata, field: values[:index] + values[index+1:]})
        if not any(error for label, error in outcomes.items() if label.startswith(field + ':')):
            raise ValueError(f'native metadata controls exercised no required {field}')
    rows = metadata['declarations']
    fields = {';cxx-function-specializations:v1;': ('native_symbol_name', ''),
              ';cxx-variable-specializations:v1;': ('native_symbol_name', ''),
              ';cxx-coroutine-traits-specializations:v1;': ('export_root', 'NativeStandardCoroutines::ExternalOther')}
    for marker, (field, replacement) in fields.items():
        count = 0
        for index, row in enumerate(rows):
            if marker not in row.get('canonical_type_identity', ''):
                continue
            label = f'{field}:{index}'
            observe(label, {**metadata, 'declarations': rows[:index] + [{**row, field: replacement}] + rows[index+1:]})
            if outcomes[label] is None:
                raise ValueError(f'native metadata controls accepted a substituted {field}')
            count += 1
        if not count:
            raise ValueError(f'native metadata controls omitted {marker}')
    return {'mutations': len(outcomes), 'rejections': sum(value is not None for value in outcomes.values()),
            'outcomes_sha256': hashlib.sha256(json.dumps(outcomes, sort_keys=True).encode()).hexdigest()}


def verify_metadata_modes(metadata_path: Path) -> dict:
    outcomes = []
    provider_sha256 = packages.digest(metadata_path)
    entry = (['-m', 'scripts.objc3c_toolchain.qualify_native_async_packages']
             if __package__ else [str(Path(__file__).resolve())])
    for mode in (0, 1, 2):
        result = json.loads(subprocess.check_output(
            [sys.executable, '-B', *entry, '--metadata-controls', str(metadata_path)],
            env={**os.environ, 'PYTHONOPTIMIZE': str(mode)}))
        if result.pop('optimize') != mode:
            raise ValueError('native metadata controls ran under a different Python optimization mode')
        if packages.digest(metadata_path) != provider_sha256:
            raise ValueError('native metadata provider changed during optimization controls')
        outcomes.append(result)
    if any(result != outcomes[0] for result in outcomes[1:]):
        raise ValueError('native metadata rejection differs under optimized Python')
    return {**outcomes[0], 'optimization_modes': [0, 1, 2],
            'provider_sha256': provider_sha256}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk-root', type=Path)
    parser.add_argument('--c17-only', action='store_true', help='Replay the complete owned C17 matrix')
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--output-dir', type=Path)
    selection.add_argument('--metadata-controls', type=Path)
    args = parser.parse_args(argv)
    if args.metadata_controls:
        if args.c17_only:
            parser.error('--c17-only requires --output-dir')
        print(json.dumps({**metadata_controls(json.loads(args.metadata_controls.read_bytes())),
                          'optimize': sys.flags.optimize}))
        return 0
    report = qualify(args.sdk_root or Path(__file__).resolve().parents[3], args.output_dir,
                     c17_only=args.c17_only)
    print(json.dumps({'status': report['status'], 'cases': len(report['cases']),
                      'executions': report['executions']}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
