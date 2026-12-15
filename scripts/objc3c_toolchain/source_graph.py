"""Build a locked offline source-package graph with the installed native SDK."""
from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import fcntl
from graphlib import TopologicalSorter
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
from threading import Lock
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

if __package__:
    from .sdk_example import ToolFailure, diagnostic_log, tool_results, coroutine_compile_flags, native_module_compile_flags, runtime_link_flags, discover_lookup, dependencies, digest, environment, hashes, reusable, verify_installed_sdk, write_json
else:
    # Standalone helpers live in a sealed, possibly user-owned SDK. Keep
    # bytecode out of that installation without changing library callers.
    sys.dont_write_bytecode = True
    from sdk_example import ToolFailure, diagnostic_log, tool_results, coroutine_compile_flags, native_module_compile_flags, runtime_link_flags, discover_lookup, dependencies, digest, environment, hashes, reusable, verify_installed_sdk, write_json

MAX_EXPORT_NAMES = 4096
WORKSPACE = 'objc3c.source-workspace.v4'
PACKAGE = 'objc3c.source-package.v4'
REPORT = 'objc3c.source-graph-build.v4'
APP = '@application'
NAME = re.compile(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*', re.ASCII)


def fields(value: dict, required: set[str], label: str) -> None:
    if not isinstance(value, dict) or set(value) != required:
        raise ValueError(f'{label}: expected fields {sorted(required)}')


class ManifestSyntaxError(ValueError):
    def __init__(self, path, error, signature):
        self.path, self.error, self.signature = path, error, signature
        super().__init__(f'{path}:{error.lineno}:{error.colno}: {error.msg}')


def _read_manifest(path: Path) -> tuple[dict, str]:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'{path}: duplicate manifest key: {key}')
            result[key] = value
        return result

    content = path.read_bytes()
    signature = hashlib.sha256(content).hexdigest()
    try:
        return json.loads(content.decode('utf-8'), object_pairs_hook=unique_object), signature
    except json.JSONDecodeError as error:
        raise ManifestSyntaxError(path, error, signature) from error


def within(root: Path, name: str, label: str, *, directory=False) -> Path:
    if not isinstance(name, str) or not name or Path(name).is_absolute():
        raise ValueError(f'{label}: expected a relative path')
    path = (root / name).resolve(strict=True)
    if not path.is_relative_to(root) or (not path.is_dir() if directory else not path.is_file()):
        raise ValueError(f'{label}: path must remain inside its source root')
    return path


def locks(values, label: str) -> list[dict]:
    if not isinstance(values, list):
        raise ValueError(f'{label}: dependencies must be an array')
    seen = set()
    canonical = []
    for value in values:
        value = dict(value) if isinstance(value, dict) else value
        fields(value, {'name', 'package', 'visibility'} | ({'spi'} if isinstance(value, dict) and 'spi' in value else set()), label)
        if 'spi' in value:
            groups = value['spi']
            if (not isinstance(groups, list) or not groups or len(groups) > 64 or
                    any(not isinstance(g, str) or len(g) > 64 or not re.fullmatch(r'[A-Za-z_]\w*', g, re.ASCII) for g in groups) or
                    len(set(groups)) != len(groups)):
                raise ValueError(f'{label}: SPI grants require distinct ASCII group identifiers')
            value['spi'] = sorted(groups)
        name, identity = value['name'], value['package']
        if (not isinstance(name, str) or not NAME.fullmatch(name) or name in seen or
                not isinstance(identity, str) or not identity.strip() or
                value['visibility'] not in ('public', 'private')):
            raise ValueError(f'{label}: invalid or duplicate dependency lock')
        seen.add(name)
        canonical.append(value)
    return sorted(canonical, key=lambda row: row['name'])



def validate_mode(config: dict, source: Path) -> None:
    language = config['language']
    suffixes = {'objective-c': ('.m', '.objc3'), 'objective-c++': ('.mm',),
                'c++': ('.cpp', '.cc', '.cxx')}
    if not isinstance(language, str) or language not in suffixes or source.suffix not in suffixes[language]:
        raise ValueError('source language must match its Objective-C, Objective-C++, or C++ suffix')
    validate_language_mode(config)


def validate_language_mode(config: dict) -> None:
    language, standard, ownership = config['language'], config['standard'], config['ownership']
    if language not in ('objective-c', 'objective-c++', 'c++'):
        raise ValueError('invalid consumer language')
    standards = ('c17',) if language == 'objective-c' else ('c++20', 'c++23')
    if standard not in standards:
        raise ValueError(f'unsupported standard for {language}: {standard}')
    if ownership not in (('none',) if language == 'c++' else ('arc', 'mrc')):
        raise ValueError('ownership must be arc/mrc for Objective-C modes or none for C++')


def metaprogramming_inputs(config: dict, root: Path) -> list[Path]:
    if 'metaprogramming' not in config:
        return []
    value = config['metaprogramming']
    fields(value, {'packages', 'lock'}, 'metaprogramming')
    packages = value['packages']
    if (config['language'] not in ('objective-c', 'objective-c++') or
            not isinstance(packages, list) or not 1 <= len(packages) <= 64):
        raise ValueError('metaprogramming requires 1..64 explicit Objective-C package manifests')
    manifests = [within(root, name, 'metaprogramming manifest') for name in packages]
    if len(set(manifests)) != len(manifests) or any(path.name != 'objc3-meta.json' for path in manifests):
        raise ValueError('metaprogramming manifests must be distinct objc3-meta.json files')
    lock = within(root, value['lock'], 'metaprogramming lock')
    if lock in manifests:
        raise ValueError('metaprogramming lock must be separate from its manifests')
    return [*manifests, lock]


def validate_provider(config: dict) -> None:
    mode = config['provider_ownership']
    language = config.get('provider_language', config['language'])
    if 'provider_language' in config and (language, config['language']) != ('c++', 'objective-c++'):
        raise ValueError('language projection requires a C++ provider and an Objective-C++ consumer')
    if mode not in (('none',) if language == 'c++' else ('arc', 'mrc')):
        raise ValueError('provider ownership must be explicit and match the language')
    if mode != config['ownership'] and config['dependencies']:
        raise ValueError('ownership lock projection requires a closed provider without dependencies')


def validate_exports(values) -> list[str]:
    if (not isinstance(values, list) or not values or len(values) > MAX_EXPORT_NAMES or
            any(not isinstance(name, str) or not name or len(name.encode('utf-8')) > 256 or
                any(ord(char) < 33 or ord(char) == 127 for char in name) for name in values) or
            len(set(values)) != len(values) or ('*' in values and len(values) != 1)):
        raise ValueError('exports require distinct declaration names or a single wildcard')
    return sorted(values)


def binary_inventory(root: Path, entries: list) -> tuple[dict, dict]:
    """Verify complete installed closures before combining them with local declarations."""
    if not entries:
        return {}, {}
    # The standalone package verifier also imports the workspace mode validators.
    if __package__:
        from .binary_packages import merge_modules, package_rows, verify_package
    else:
        from binary_packages import merge_modules, package_rows, verify_package

    rows, owners, signatures, manifests = {}, {}, {}, {}
    for entry in entries:
        fields(entry, {'directory', 'content_sha256'}, 'installed package lock')
        directory = within(root, entry['directory'], 'installed package', directory=True)
        if directory in manifests or (root / entry['directory']).is_symlink():
            raise ValueError('duplicate or symlinked installed package directory')
        signature = entry['content_sha256']
        manifest = verify_package(directory, signature)
        manifests[directory] = signature
        incoming = package_rows(manifest)
        merge_modules(rows, incoming)
        for name in incoming:
            owners.setdefault(name, (directory, signature, manifest))
            signatures.setdefault(name, set()).add(signature)
    providers = {}
    for name, row in rows.items():
        directory, signature, manifest = owners[name]
        providers[name] = {**row, 'name': name, 'root': directory, 'binary_owners': signatures[name],
                           'manifest': directory / 'package.json',
                           'input': directory / 'modules' / name / (name + '.objc3i'),
                           'package': row['module']['package_identity'], 'binary_sha256': signature,
                           'sdk_seal': manifest['sdk_seal'], 'target': manifest['target'],
                           'optimization': manifest['optimization']}
    return providers, manifests


def stage_binary(config: dict, output: Path, saved: dict) -> dict:
    """Materialize only the selected native module, preserving the installation layout."""
    tick = time.monotonic()
    files = config['artifacts']
    expected = {str(output / name): sha for name, sha in files.items()}
    dependencies = {str(config['root'] / name): sha for name, sha in files.items()}
    key = config['binary_sha256']
    reused = (saved.get('outputs') == expected and saved.get('dependencies') == dependencies
              and reusable(saved, key))
    if not reused:
        with tempfile.TemporaryDirectory(dir=output) as scratch:
            for name, signature in files.items():
                candidate = Path(scratch) / Path(name).name
                shutil.copyfile(config['root'] / name, candidate)
                if digest(candidate) != signature:
                    raise ValueError('installed package changed during staging: ' + name)
            for name in files:
                (Path(scratch) / Path(name).name).replace(output / name)
    return {'key': key, 'binary_sha256': key, 'reused': reused, 'outputs': expected,
            'dependencies': dependencies, 'elapsed_seconds': round(time.monotonic() - tick, 6)}


def implementation_sources(config: dict, root: Path, primary: Path) -> list[Path]:
    """Resolve additional translation units in link order, with the provider's actual mode."""
    if 'implementation_sources' not in config:
        if 'unit_imports' in config:
            raise ValueError('unit_imports requires implementation_sources')
        return []
    names = config['implementation_sources']
    if not isinstance(names, list) or not names:
        raise ValueError('implementation_sources requires a nonempty array of relative source paths')
    mode = {**config, 'language': config.get('provider_language', config['language']),
            'ownership': config.get('provider_ownership', config['ownership'])}
    seen = {primary}
    sources = []
    for name in names:
        source = within(root, name, 'implementation source')
        if source in seen:
            raise ValueError('duplicate translation unit: ' + str(name))
        validate_mode(mode, source)
        seen.add(source)
        sources.append(source)
    overrides = config.get('unit_imports', {})
    allowed = {path.relative_to(root).as_posix() for path in sources}
    if 'provider_ownership' not in config:
        allowed.add(primary.relative_to(root).as_posix())
    if not isinstance(overrides, dict) or overrides.keys() - allowed:
        raise ValueError('unit_imports requires declared implementation or application paths')
    available = {edge['name'] for edge in config['dependencies']}
    for path, imports in overrides.items():
        if (not isinstance(imports, list) or any(not isinstance(name, str) for name in imports)
                or len(set(imports)) != len(imports) or set(imports) - available):
            raise ValueError('unit_imports requires unique direct dependencies: ' + path)
    return sources


def unit_dependencies(config: dict, root: Path, source: Path) -> list[dict]:
    selected = config.get('unit_imports', {}).get(source.relative_to(root).as_posix())
    return [edge for edge in config['dependencies'] if selected is None or edge['name'] in selected]


def unit_name(owner: str, config: dict, source: Path) -> str:
    return '@unit:' + owner + ':' + source.relative_to(config['root']).as_posix()


def source_package(path: Path) -> tuple[dict, str]:
    config, manifest_hash = _read_manifest(path)
    optional = {'metaprogramming', 'provider_language', 'implementation_sources', 'unit_imports'} & config.keys() if isinstance(config, dict) else set()
    fields(config, {'schema', 'name', 'package', 'source', 'ownership', 'provider_ownership', 'exports', 'language', 'standard', 'dependencies'} | optional, str(path))
    config['exports'] = validate_exports(config['exports'])
    module = config['name']
    if (config['schema'] != PACKAGE or not isinstance(module, str) or not NAME.fullmatch(module) or
            not isinstance(config['package'], str) or not config['package'].strip()):
        raise ValueError('invalid or duplicate source package identity')
    directory = path.parent
    source = within(directory, config['source'], 'package source')
    if 'provider_language' in config:
        validate_mode(config, Path('consumer.mm'))
        validate_mode({**config, 'language': config['provider_language'],
                       'ownership': config['provider_ownership']}, source)
        if 'metaprogramming' in config:
            raise ValueError('a plain C++ ABI projection cannot invoke Objective-C metaprogramming')
    else:
        validate_mode(config, source)
    config['dependencies'] = locks(config['dependencies'], module)
    validate_provider(config)
    metaprogramming_inputs(config, directory)
    return {**config, 'root': directory, 'input': source, 'manifest': path,
            'units': implementation_sources(config, directory, source)}, manifest_hash


def workspace_installs(root: Path, entries: list, manifests: dict, local, applications, *, restoring=False) -> tuple[list, dict, dict]:
    """Expand checked-in registry locks into exact local directories without contacting the host."""
    if not isinstance(entries, list):
        raise ValueError('binary_packages must be an array of installed package locks')
    directories, contracts, stores = [], {}, {}
    restored = set()
    for item in entries:
        if not isinstance(item, dict) or not {'lock_file', 'workspace_lock'}.intersection(item):
            directories.append(item)
            continue
        if __package__:
            from .package_registry import read_lock, read_workspace_lock
        else:
            from package_registry import read_lock, read_workspace_lock
        if 'workspace_lock' in item:
            if len(entries) != 1:
                raise ValueError('workspace_lock must be the only binary_packages entry')
            fields(item, {'workspace_lock', 'store'}, 'workspace registry lock')
            path = within(root, item['workspace_lock'], 'workspace lock')
            batch, signature = read_workspace_lock(path, local, applications)
        else:
            fields(item, {'consumer', 'lock_file', 'store'}, 'workspace registry lock')
            name = item['consumer']
            if not isinstance(name, str) or name in contracts:
                raise ValueError('invalid or duplicate workspace registry consumer')
            path = within(root, item['lock_file'], 'registry lock')
            lock, signature = read_lock(path)
            batch = {name: lock}
        if restoring:
            value = item['store']
            if not isinstance(value, str) or not value or Path(value).is_absolute() or '..' in Path(value).parts:
                raise ValueError('registry store requires a relative workspace path')
            store = (root / value).resolve()
            if not store.is_relative_to(root) or (store.exists() and not store.is_dir()):
                raise ValueError('registry store must remain inside the workspace')
        else:
            store = within(root, item['store'], 'registry store', directory=True)
        stores.update(dict.fromkeys(batch, store))
        manifests[path] = signature
        contracts.update(batch)
        for digest_value in sorted({sha for lock in batch.values() for sha in lock['providers'].values()}):
            directory = (store / digest_value).relative_to(root).as_posix()
            if directory not in restored:
                directories.append({'directory': directory, 'content_sha256': digest_value})
                restored.add(directory)
    return directories, contracts, stores


def application_config(root: Path, app: dict, source_roots: list[Path], label: str) -> dict:
    optional = {'metaprogramming', 'implementation_sources', 'unit_imports'} & app.keys() if isinstance(app, dict) else set()
    fields(app, {'root', 'source', 'ownership', 'language', 'standard', 'dependencies'} | optional, label)
    app_root = within(root, app['root'], 'application root', directory=True)
    if any(app_root.is_relative_to(other) or other.is_relative_to(app_root) for other in source_roots):
        raise ValueError('application and package source roots must be separate')
    source_roots.append(app_root)
    app = {**app, 'root': app_root, 'input': within(app_root, app['source'], 'application source'),
           'dependencies': locks(app['dependencies'], label)}
    validate_mode(app, app['input'])
    metaprogramming_inputs(app, app_root)
    app['units'] = implementation_sources(app, app_root, app['input'])
    return app


def workspace_sources(workspace: Path):
    workspace = workspace.resolve(strict=True)
    data, workspace_hash = _read_manifest(workspace)
    optional = {'binary_packages'} if isinstance(data, dict) and 'binary_packages' in data else set()
    if isinstance(data, dict) and 'applications' in data and 'libraries' in data:
        optional.add('libraries')
    product = next((key for key in ('applications', 'libraries') if isinstance(data, dict) and key in data),
                   'application')
    fields(data, {'schema', 'packages', product} | optional, 'workspace')
    if data['schema'] != WORKSPACE or not isinstance(data['packages'], list):
        raise ValueError('unsupported source workspace schema')
    root = workspace.parent
    manifests = {workspace: workspace_hash}
    packages, source_roots = {}, []
    for name in data['packages']:
        path = within(root, name, 'package manifest')
        config, manifest_hash = source_package(path)
        module = config['name']
        if module in packages:
            raise ValueError('invalid or duplicate source package identity')
        directory = path.parent
        if any(directory.is_relative_to(other) or other.is_relative_to(directory) for other in source_roots):
            raise ValueError('package source roots must be separate')
        source_roots.append(directory)
        packages[module] = config
        manifests[path] = manifest_hash
    applications = {}
    if product == 'applications':
        if not isinstance(data['applications'], dict) or not data['applications']:
            raise ValueError('applications requires a nonempty object of named products')
        for name, config in sorted(data['applications'].items()):
            if not NAME.fullmatch(name):
                raise ValueError('invalid application product name: ' + name)
            key = APP + '.' + name
            applications[key] = application_config(root, config, source_roots, key)
    elif product == 'application':
        applications[APP] = application_config(root, data['application'], source_roots, 'application')
    return data, product, manifests, packages, applications, source_roots


def hosted_dependencies(config: dict, local: dict) -> list:
    direct = []
    for edge in config['dependencies']:
        provider = local.get(edge['name'])
        if provider is None:
            direct.append(edge)
        elif provider['package'] != edge['package']:
            raise ValueError('local package identity lock cannot be resolved: ' + edge['name'])
    return direct


def check_contracts(contracts, applications, packages):
    for name, lock in contracts.items():
        consumer = applications.get(name) or packages.get(name)
        if consumer is None or 'binary_sha256' in consumer:
            raise ValueError('registry lock requires a local consumer: ' + name)
        consumer = {**consumer, 'dependencies': hosted_dependencies(consumer, packages)}
        if any(consumer[key] != value for key, value in lock['contract'].items()):
            raise ValueError('registry contract differs from workspace consumer: ' + name)


def dependency_order(roots, children, *, kind, on_cycle=None):
    """Depth-first postorder with one iterator per active module, independent of Python stack depth."""
    active, ordered = {}, {}
    stack = [(None, iter(roots))]
    while stack:
        owner, edges = stack[-1]
        try:
            name = next(edges)
        except StopIteration:
            stack.pop()
            if owner is not None:
                del active[owner]
                ordered[owner] = None
            continue
        if name in ordered:
            continue
        if name in active:
            chain = [node for node, _ in stack[active[name]:]] + [name]
            if on_cycle is None:
                raise ValueError(f'cyclic {kind} dependency: ' + ' -> '.join(chain))
            on_cycle(chain)
            continue
        active[name] = len(stack)
        stack.append((name, iter(children(name))))
    return list(ordered)


class DependencyError(ValueError):
    def __init__(self, diagnostics):
        self.diagnostics = diagnostics
        lines = []
        for diagnostic in diagnostics:
            lines.append(diagnostic['message'])
            for site in diagnostic['sites']:
                location = site.get('location')
                label = site['manifest']
                if location:
                    label += f":{location['line']}:{location['byte_column']}"
                lines.append(f"  {label}: {site['description']}")
        super().__init__('\n'.join(lines))


def validate_source_edges(workspace, packages, applications, *, allow_external=False, libraries=(), manifests=None):
    """Check every declared edge and collect independent errors before scheduling work."""
    root = workspace.parent
    diagnostics, documents = [], {}

    def site(owner, key, value, description, dependency=None):
        if owner == '@library':
            path, keys = workspace, ['libraries', ('name', dependency)]
        elif owner in applications:
            path = workspace
            keys = ['application'] if owner == APP else ['applications', owner.removeprefix(APP + '.')]
        else:
            config = packages[owner]
            path, keys = config['manifest'], []
            if 'binary_sha256' in config:
                keys = ['packages', ('module', owner)]
                if key == 'package' and dependency is None:
                    keys.append('module')
                    key = 'package_identity'
        if dependency is not None and owner != '@library':
            keys.extend(['dependencies', ('name', dependency)])
        result = {'manifest': path.relative_to(root).as_posix(), 'owner': owner, 'description': description}
        if path not in documents and path.is_file():
            if __package__:
                from .workspace_diagnostics import ManifestLocations
            else:
                from workspace_diagnostics import ManifestLocations
            documents[path] = ManifestLocations(path)
            if manifests and documents[path].source.sha256 != manifests[path]:
                raise ValueError('manifest changed during dependency validation: ' + str(path))
        if path in documents:
            result['location'] = documents[path].locate([*keys, key], value)
        return result

    def children(owner):
        config = packages[owner] if owner in packages else applications[owner]
        manifest = config.get('manifest', workspace).relative_to(root).as_posix()
        for dependency in config['dependencies']:
            name, expected = dependency['name'], dependency['package']
            selected = packages.get(name)
            if selected is None and allow_external:
                continue
            edge = f'{owner} -> {name} ({manifest})'
            if selected is None:
                message = f'package identity lock cannot be resolved: {edge}, missing package {expected!r}'
                diagnostics.append({'code': 'missing-provider', 'message': message, 'dependency': dependency,
                                    'sites': [site(owner, 'name', name, f'missing {dependency["visibility"]} provider {name}', name)]})
                continue
            for key in ('package', 'language', 'standard', 'ownership'):
                wanted = expected if key == 'package' else config[key]
                if selected[key] != wanted:
                    provider = selected['manifest'].relative_to(root).as_posix()
                    issue = ('package identity lock cannot be resolved' if key == 'package'
                             else f'{key} lock differs across package edge')
                    message = (f'{issue}: {edge}, expected {wanted!r}, declared {selected[key]!r} '
                               f'[{dependency["visibility"]}, provider {provider}]')
                    diagnostics.append({'code': key + '-mismatch', 'message': message, 'dependency': dependency,
                        'sites': [site(owner, key, wanted, f'{owner} requires {key} {wanted!r}',
                                       name if key == 'package' else None),
                                  site(name, key, selected[key], f'{name} declares {key} {selected[key]!r}')]})
            yield name

    def cycle(chain):
        sites = []
        for owner, target in zip(chain, chain[1:]):
            config = packages[owner]
            manifest = config['manifest'].relative_to(root).as_posix()
            edge = next(dep for dep in config['dependencies'] if dep['name'] == target)
            text = f'{manifest} imports {target} ({edge["package"]}, {edge["visibility"]})'
            sites.append({**site(owner, 'name', target, text, target), 'dependency': edge})
        message = 'cyclic source-package dependency: ' + ' -> '.join(chain)
        diagnostics.append({'code': 'cycle', 'message': message, 'chain': chain, 'sites': sites})

    for name in sorted(libraries):
        if name not in packages or packages[name]['package'] != libraries[name]:
            sites = [site('@library', 'package', libraries[name], f'library {name} package lock', name)]
            if name in packages:
                sites.append(site(name, 'package', packages[name]['package'], f'{name} provider identity'))
            diagnostics.append({'code': 'library-mismatch', 'sites': sites,
                                'message': f'library identity lock cannot be resolved: {name!r}'})
    dependency_order([*sorted(packages), *applications], children, kind='source-package', on_cycle=cycle)
    if diagnostics:
        raise DependencyError(diagnostics)


def check_dependencies(workspace):
    try:
        load_graph(workspace)
    except DependencyError as error:
        diagnostics = error.diagnostics
    except ManifestSyntaxError as failure:
        error = failure.error
        prefix = error.doc[:error.pos]
        lines = re.split(r'\r\n|\r|\n', prefix)
        point = {'line': len(lines) - 1, 'character': len(lines[-1].encode('utf-16-le')) // 2}
        site = {'manifest': failure.path.relative_to(workspace.resolve().parent).as_posix(),
                'description': error.msg, 'location': {
                    'uri': failure.path.as_uri(), 'line': len(lines), 'byte_column': len(lines[-1].encode()) + 1,
                    'source_sha256': failure.signature, 'range': {'start': point, 'end': point}}}
        diagnostics = [{'code': 'manifest-syntax', 'message': error.msg, 'sites': [site]}]
    except (OSError, ValueError) as error:
        # An unreadable or malformed input can prevent constructing the graph.
        diagnostics = [{'code': 'workspace-input', 'message': str(error), 'sites': []}]
    else:
        diagnostics = []
    documents = {}
    for index, diagnostic in enumerate(diagnostics):
        if not diagnostic['sites']:
            continue
        primary, *related = diagnostic['sites']
        if 'location' not in primary:
            continue
        location = primary['location']
        record = {'source': 'objc3c-build', 'severity': 1, 'code': diagnostic['code'],
                  'message': diagnostic['message'], 'range': location['range'], 'data': {'index': index}}
        if related:
            record['relatedInformation'] = [
                {'location': {key: site['location'][key] for key in ('uri', 'range')},
                 'message': site['description']} for site in related if 'location' in site]
        documents.setdefault(location['uri'], []).append(record)
    return {'schema': 'objc3c.workspace-dependency-check.v1', 'position_encoding': 'utf-16',
            'status': 'FAIL' if diagnostics else 'PASS', 'diagnostics': diagnostics,
            'publishDiagnostics': [{'uri': uri, 'diagnostics': rows} for uri, rows in sorted(documents.items())]}


def load_graph(workspace: Path, *, products: tuple[str, ...] = ()) -> dict:
    workspace = workspace.resolve(strict=True)
    root = workspace.parent
    data, product, manifests, packages, applications, source_roots = workspace_sources(workspace)
    entries, contracts, _ = workspace_installs(root, data.get('binary_packages', []), manifests, packages, applications)
    check_contracts(contracts, applications, packages)
    binaries, installed = binary_inventory(root, entries)
    if binaries.keys() & packages.keys():
        raise ValueError('invalid or duplicate source package identity')
    packages.update(binaries)
    for directory in installed:
        if any(directory.is_relative_to(other) or other.is_relative_to(directory) for other in source_roots):
            raise ValueError('package source roots must be separate')
        manifest_path = directory / 'package.json'
        manifests[manifest_path] = digest(manifest_path)
    source_roots.extend(installed)
    libraries = {}
    if 'libraries' in data:
        if not isinstance(data['libraries'], list) or not data['libraries']:
            raise ValueError('libraries requires a nonempty array of module and package locks')
        for item in data['libraries']:
            fields(item, {'name', 'package'}, 'library root')
            name = item['name']
            if not isinstance(name, str) or not isinstance(item['package'], str):
                raise ValueError(f'library identity lock cannot be resolved: {name!r}')
            if name in libraries:
                raise ValueError('duplicate library root: ' + name)
            if APP + '.' + name in applications:
                raise ValueError('ambiguous library and application product: ' + name)
            libraries[name] = item['package']
    available = set(libraries) | {key.removeprefix(APP + '.') for key in applications}
    if len(set(products)) != len(products) or set(products) - available:
        raise ValueError('unknown or duplicate product selection, available products: ' + ', '.join(sorted(available)))
    for lock in contracts.values():
        for module, signature in lock['providers'].items():
            if signature not in packages.get(module, {}).get('binary_owners', set()):
                raise ValueError('registry provider does not contain the locked module: ' + module)
    validate_source_edges(workspace, packages, applications, libraries=libraries, manifests=manifests)
    # Preserve each executable's own link order. A sibling's private dependencies
    # must never become available to the linker for this product.
    selected, orders, union = {}, {}, {}
    for key, app in applications.items():
        if not products or key.removeprefix(APP + '.') in products:
            selected[key] = app
            orders[key] = import_order(packages, app['dependencies'])
            union.update(dict.fromkeys(orders[key]))
    declared_nodes = set(packages) | set(applications)
    for owner, config in {**packages, **applications}.items():
        declared_nodes.update(unit_name(owner, config, source) for source in config.get('units', []))
    libraries = {name: libraries[name] for name in sorted(libraries) if not products or name in products}
    library_orders = {}
    for name in libraries:
        library_orders[name] = import_order(packages, [{'name': name}])
        union.update(dict.fromkeys(library_orders[name]))
    return {'workspace': workspace, 'libraries': libraries, 'packages': packages,
            'application': selected.get(APP), 'applications': selected, 'link_orders': orders,
            'library_orders': library_orders,
            'source_roots': source_roots, 'declared_nodes': declared_nodes,
            'order': list(union), 'manifests': manifests, 'installed': installed}


def source_inputs(root: Path) -> dict:
    selected = []
    for path in sorted(root.rglob('*')):
        if path.is_symlink() and not path.resolve(strict=True).is_relative_to(root):
            raise ValueError(f'source link escapes package root: {path}')
        if path.is_symlink() and path.is_dir():
            raise ValueError(f'source directory links are unsupported: {path}')
        if path.is_file():
            selected.append(path)
    return hashes(selected)


def suite_document(path: Path):
    data, signature = _read_manifest(path)
    optional = {'fixtures'} if isinstance(data, dict) and 'fixtures' in data else set()
    fields(data, {'schema', 'cases'} | optional, 'test suite')
    root = path.resolve(strict=True).parent
    users = {}

    def register(record, case):
        if not isinstance(record, dict) or 'fixtures' not in record:
            return
        fixtures = record['fixtures']
        if not isinstance(fixtures, list) or not fixtures:
            raise ValueError('test fixtures require a nonempty list of relative file names')
        for name in fixtures:
            fixture = within(root, name, 'test fixture')
            consumers = users.setdefault(fixture, set())
            if (case in consumers or None in consumers or fixture == path.resolve()
                    or fixture.relative_to(root).as_posix() != name):
                raise ValueError('duplicate or noncanonical test fixture: ' + name)
            consumers.add(case)

    register(data, None)
    if isinstance(data['cases'], dict):
        for name, case in data['cases'].items():
            register(case, name)
    if users:
        inventory = {key.relative_to(root).as_posix(): digest(key) for key in users}
        signature = hashlib.sha256(json.dumps([signature, inventory], sort_keys=True).encode()).hexdigest()
    return data, signature, users


def read_suite(path: Path, selection: tuple[str, ...], shard=()) -> tuple[dict, str]:
    cases, signature, _ = _validated_suite(path, selection)
    return select_cases(cases, selection, shard), signature


def _validated_suite(path, selection):
    data, signature, fixtures = suite_document(path)
    cases = data['cases']
    if data['schema'] != 'objc3c.workspace-tests.v1' or not isinstance(cases, dict) or not cases:
        raise ValueError('expected a nonempty objc3c.workspace-tests.v1 suite')
    for name, case in cases.items():
        optional = {'weight', 'fixtures'} & case.keys() if isinstance(case, dict) else set()
        fields(case, {'product', 'args', 'stdin', 'stdout', 'stderr', 'exit'} | optional, 'test ' + name)
        if 'weight' in optional and (type(case['weight']) is not int or case['weight'] < 1):
            raise ValueError('expected a positive integer test weight: ' + name)
        if (not NAME.fullmatch(name) or not isinstance(case['product'], str) or
                (case['product'] != APP and not NAME.fullmatch(case['product']))):
            raise ValueError('invalid test or product name: ' + name)
        args = case['args']
        if not isinstance(args, list) or any(not isinstance(arg, str) or '\0' in arg for arg in args):
            raise ValueError('invalid test arguments: ' + name)
        if type(case['exit']) is not int or not 0 <= case['exit'] <= 255:
            raise ValueError('expected test exit must be an integer from 0 through 255: ' + name)
        for key in ('stdin', 'stdout', 'stderr'):
            if not isinstance(case[key], str):
                raise ValueError('expected UTF-8 test streams: ' + name)
            case[key].encode()
        for arg in args:
            arg.encode()
    if len(selection) != len(set(selection)) or set(selection) - cases.keys():
        raise ValueError('unknown or duplicate test selection')
    return cases, signature, fixtures


def partition_cases(cases, count):
    names = sorted(cases)
    if not 1 <= count <= len(names):
        raise ValueError('test shard requires 1 <= INDEX <= COUNT <= selected test count')
    if not any('weight' in case for case in cases.values()):
        names.sort(key=lambda name: cases[name]['product'])
        return [sorted(names[i * len(names) // count:(i + 1) * len(names) // count])
                for i in range(count)]

    # Longest processing time first. Prefer reusing a product on equally busy workers.
    groups = [[] for _ in range(count)]
    totals = [0] * count
    products = [set() for _ in groups]
    for name in sorted(names, key=lambda n: -cases[n].get('weight', 1)):
        product = cases[name]['product']
        slot = min(range(count), key=lambda i: (totals[i], product not in products[i], i))
        groups[slot].append(name)
        totals[slot] += cases[name].get('weight', 1)
        products[slot].add(product)
    return [sorted(group) for group in groups]


def select_cases(cases, selection, shard):
    names = sorted(selection or cases)
    if shard:
        index, count = shard
        if not 1 <= index <= count <= len(names):
            raise ValueError('test shard requires 1 <= INDEX <= COUNT <= selected test count')
        names = partition_cases({name: cases[name] for name in names}, count)[index - 1]
    return {name: cases[name] for name in names}


def suite_inputs(graph):
    """Bind a sharded run to the same checkout even when workers live at different paths."""
    root = graph['workspace'].parent
    inputs = {path.relative_to(root).as_posix(): digest(path) for path in graph['manifests']}
    for directory in graph['source_roots']:
        if directory not in graph['installed']:
            inputs.update({Path(path).relative_to(root).as_posix(): sha
                           for path, sha in source_inputs(directory).items()})
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def failed_cases(suite, directories):
    """Select names only. Rebuilt source and current expectations determine the new results."""
    cases, signature = read_suite(suite, ())
    failures, seen = set(), set()
    for directory in directories:
        report, _ = _read_manifest(directory / 'tests.json')
        if (not isinstance(report, dict) or report.get('schema') != 'objc3c.workspace-test-report.v1'
                or report.get('suite_sha256') != signature or not isinstance(report.get('cases'), dict)
                or not report['cases'] or type(report.get('failed')) is not int):
            raise ValueError(f'invalid or stale rerun report: {directory}')
        count = 0
        for name, row in report['cases'].items():
            if (name in seen or name not in cases or not isinstance(row, dict)
                    or row.get('product') != cases[name]['product'] or not isinstance(row.get('errors'), list)
                    or any(not isinstance(error, str) or not error for error in row['errors'])):
                raise ValueError('invalid or duplicate rerun case: ' + name)
            seen.add(name)
            if row['errors']:
                failures.add(name)
                count += 1
        if count != report['failed'] or report.get('status') != ('FAIL' if count else 'PASS'):
            raise ValueError(f'inconsistent rerun report: {directory}')
    if not failures:
        raise ValueError('no failed cases in supplied reports')
    return sorted(failures)


def plan_tests(workspace, suite, selection=(), paths=(), modules=()):
    cases, signature, fixtures = _validated_suite(suite, selection)
    graph = load_graph(workspace)
    plan = _plan_tests(graph, suite, cases, signature, fixtures, selection, paths, modules)
    plan['inputs_sha256'] = suite_inputs(graph)
    return plan


def _plan_tests(graph, suite, cases, signature, fixtures, selection, paths, modules, revision=None):
    selector = {'cases': sorted(selection), 'paths': sorted(set(paths)), 'modules': sorted(set(modules)),
                'revision': revision}
    products = {key.removeprefix(APP + '.') for key in graph['applications']}
    unknown = {case['product'] for case in cases.values()} - products
    if unknown:
        raise ValueError('unknown test applications: ' + ', '.join(sorted(unknown)))
    impact = None
    if paths or modules or revision:
        if selection:
            raise ValueError('cannot narrow affected tests with --case')
        # A shared fixture inside one application can affect all products.
        shared = {suite.resolve()} | {path for path, users in fixtures.items() if None in users}
        scoped = {path: users for path, users in fixtures.items() if None not in users}
        impact = _dependency_impact(graph, paths, modules, shared, scoped)
        if revision:
            impact['revision'] = revision
        products = set(impact['applications'])
        selected = {name for name, case in cases.items() if case['product'] in products}
        for users in impact['fixture_cases'].values():
            selected.update(users)
        selection = sorted(selected)
    elif selection:
        products = {cases[name]['product'] for name in selection}
    else:
        selection = list(cases)
    names = sorted(selection)
    covered = {cases[name]['product'] for name in names}
    return {'schema': 'objc3c.workspace-test-plan.v1', 'suite_sha256': signature, 'selector': selector,
            'cases': names, 'products': sorted(covered), 'uncovered': sorted(products - covered),
            'weight': sum(cases[name].get('weight', 1) for name in names), 'impact': impact}


def elapsed_weight(seconds, name):
    if (type(seconds) not in (float, int) or seconds < 0 or seconds > sys.float_info.max / 1000
            or not math.isfinite(seconds)):
        raise ValueError('invalid elapsed time for test: ' + name)
    return max(1, round(seconds * 1000))


def timing_samples(paths, plan, cases):
    """Use verified report summaries as scheduling hints across source edits."""
    samples = {name: [] for name in plan['cases']}
    for path in paths:
        report, _ = _read_manifest(path)
        seconds = report.get('seconds') if isinstance(report, dict) else None
        if (not isinstance(seconds, dict) or not seconds or report.get('status') != 'PASS'
                or report.get('suite_sha256') != plan['suite_sha256']
                or report.get('cases') != sorted(seconds) or seconds.keys() - cases.keys()):
            raise ValueError(f'invalid or stale test timing summary: {path}')
        weights = {name: elapsed_weight(value, name) for name, value in seconds.items()}
        if (report.get('suggested_weights') != weights or
                any(type(value) is not int for value in report['suggested_weights'].values())):
            raise ValueError(f'inconsistent test timing weights: {path}')
        for name in samples.keys() & weights.keys():
            samples[name].append(weights[name])
    return samples


def apply_timing_samples(plan, samples):
    fields(samples, set(plan['cases']), 'test timing samples')
    weights, ordered_samples = {}, {}
    for name, values in samples.items():
        if not isinstance(values, list) or not values or any(type(v) is not int or v < 1 for v in values):
            raise ValueError('missing or invalid timing samples for test: ' + name)
        ordered = sorted(values)
        ordered_samples[name] = ordered
        middle = len(ordered) // 2
        weights[name] = (ordered[middle] + ordered[(len(ordered) - 1) // 2] + 1) // 2
    plan['timing_samples'] = ordered_samples
    plan['weights'] = weights
    plan['weight'] = sum(weights.values())


def weighted_cases(cases, plan):
    if not plan or 'weights' not in plan:
        return cases
    return {name: {**cases[name], 'weight': weight} for name, weight in plan['weights'].items()}


def replay_test_plan(path, graph, suite, cases, signature, fixtures):
    """Reconstruct selection from the producer's inputs without needing Git on a worker."""
    saved, _ = _read_manifest(path)
    selector = saved.get('selector') if isinstance(saved, dict) else None
    fields(selector, {'cases', 'paths', 'modules', 'revision'}, 'test plan selector')
    for key in ('cases', 'paths', 'modules'):
        values = selector[key]
        if (not isinstance(values, list) or any(not isinstance(value, str) for value in values)
                or values != sorted(set(values))):
            raise ValueError('invalid test plan selector: ' + key)
    if set(selector['cases']) - cases.keys():
        raise ValueError('stale test plan case selection')
    revision = selector['revision']
    if revision is not None:
        keys = {'head', 'target', 'merge_base'}
        if isinstance(revision, dict) and 'working_tree' in revision:
            if revision['working_tree'] is not True:
                raise ValueError('invalid test plan working tree selector')
            keys.add('working_tree')
        fields(revision, keys, 'test plan revision')
        if any(not isinstance(oid, str) or not re.fullmatch('[0-9a-f]{40}(?:[0-9a-f]{24})?', oid)
               for name, oid in revision.items() if name != 'working_tree'):
            raise ValueError('invalid test plan revision')
    plan = _plan_tests(graph, suite, cases, signature, fixtures, selector['cases'],
                       selector['paths'], selector['modules'], revision)
    if 'timing_samples' in saved:
        apply_timing_samples(plan, saved['timing_samples'])
    plan['inputs_sha256'] = suite_inputs(graph)
    if json.dumps(plan, sort_keys=True) != json.dumps(saved, sort_keys=True):
        raise ValueError('stale or inconsistent test plan, regenerate with --test-plan')
    return plan


def suite_matrix(workspace, suite, count, selection=()):
    cases, signature, fixtures = _validated_suite(suite, selection)
    plan = _plan_tests(load_graph(workspace), suite, cases, signature, fixtures, selection, (), ())
    return _matrix({name: cases[name] for name in plan['cases']}, count)


def _matrix(cases, count):
    if not 1 <= count <= len(cases):
        raise ValueError('matrix size must be between one and the number of selected cases')
    rows = []
    weighted = any('weight' in case for case in cases.values())
    for index, names in enumerate(partition_cases(cases, count), 1):
        row = {'index': index, 'count': count, 'cases': names,
               'products': sorted({cases[name]['product'] for name in names})}
        if weighted:
            row['weight'] = sum(cases[name].get('weight', 1) for name in names)
        rows.append(row)
    return {'include': rows}


def check_reports(workspace, suite, directories, optimization, selection=(), *, expected_plan=None):
    """Recheck portable reports against local manifests, source files and exact stream bytes."""
    cases, signature = read_suite(suite, selection)
    graph = load_graph(workspace)
    inputs = suite_inputs(graph)
    check_plan_inputs(expected_plan, signature, inputs)
    applications = {key.removeprefix(APP + '.') for key in graph['applications']}
    seen, seals = set(), set()
    timings, weights = {}, {}
    for directory in directories:
        result, _ = _read_manifest(directory / 'tests.json')
        if (not isinstance(result, dict) or result.get('schema') != 'objc3c.workspace-test-report.v1'
                or result.get('suite_sha256') != signature or result.get('inputs_sha256') != inputs
                or result.get('optimization') != optimization or result.get('status') != 'PASS'
                or type(result.get('failed')) is not int or result['failed'] != 0
                or not isinstance(result.get('cases'), dict)
                or not result['cases']):
            raise ValueError(f'stale, incomplete or failed test report: {directory}')
        seal = result.get('sdk_seal')
        if not isinstance(seal, str) or not re.fullmatch('[0-9a-f]{64}', seal):
            raise ValueError('invalid SDK seal in test report')
        seals.add(seal)
        for name, row in result['cases'].items():
            if name not in cases or name in seen:
                raise ValueError('unexpected or duplicate test case: ' + name)
            seen.add(name)
            expected = cases[name]
            if (not isinstance(row, dict) or row.get('product') != expected['product']
                    or expected['product'] not in applications or type(row.get('exit')) is not int
                    or row['exit'] != expected['exit'] or row.get('errors') != []
                    or not isinstance(row.get('executable_sha256'), str)
                    or not re.fullmatch('[0-9a-f]{64}', row['executable_sha256'])):
                raise ValueError('test result differs from suite: ' + name)
            seconds = row.get('seconds')
            weights[name] = elapsed_weight(seconds, name)
            timings[name] = seconds
            for key in ('stdout', 'stderr'):
                sha = hashlib.sha256(expected[key].encode()).hexdigest()
                if (not isinstance(row.get(key), dict) or row[key].get('sha256') != sha
                        or digest(directory / 'tests' / (name + '.' + key)) != sha):
                    raise ValueError(f'{name} {key} differs from the expected bytes')
    if seen != cases.keys():
        raise ValueError('missing test cases: ' + ', '.join(sorted(cases.keys() - seen)))
    if len(seals) != 1:
        raise ValueError('test reports were produced by different SDKs')
    return {'status': 'PASS', 'suite_sha256': signature, 'inputs_sha256': inputs, 'sdk_seal': seals.pop(),
            'optimization': optimization, 'cases': sorted(seen), 'reports': len(directories),
            'seconds': {name: timings[name] for name in sorted(timings, key=lambda n: (-timings[n], n))},
            'suggested_weights': {name: weights[name] for name in sorted(timings)}}


def run_cases(sdk, graph, output, report, cases, signature, jobs, inputs, optimization, suite_path):
    root = graph['workspace'].parent
    env = environment(sdk)
    env.pop('LD_LIBRARY_PATH', None)
    logs = output / 'tests'
    logs.mkdir(exist_ok=True)

    def run(name):
        case = cases[name]
        product = report['applications'][case['product']]
        command = [product['executable'], *case['args']]
        started = time.monotonic()
        result = subprocess.run(command, cwd=root, env=env, input=case['stdin'].encode(), capture_output=True)
        elapsed = round(time.monotonic() - started, 6)
        errors = []
        if result.returncode != case['exit']:
            errors.append(f"expected exit {case['exit']}, got {result.returncode}")
        streams = {}
        for key in ('stdout', 'stderr'):
            actual = getattr(result, key)
            expected = case[key].encode()
            path = logs / (name + '.' + key)
            path.write_bytes(actual)
            streams[key] = {'path': str(path), 'sha256': hashlib.sha256(actual).hexdigest()}
            if actual != expected:
                offset = next((i for i, (a, b) in enumerate(zip(actual, expected)) if a != b),
                              min(len(actual), len(expected)))
                errors.append(f'{key} differs at byte {offset} (expected {len(expected)}, got {len(actual)} bytes)')
        return {'product': case['product'], 'executable_sha256': product['executable_sha256'],
                'exit': result.returncode, 'errors': errors, 'seconds': elapsed, **streams}

    with ThreadPoolExecutor(max_workers=min(jobs, len(cases))) as workers:
        rows = dict(zip(cases, workers.map(run, cases), strict=True))
    if suite_inputs(graph) != inputs or suite_document(suite_path)[1] != signature:
        raise ValueError('workspace inputs changed during testing')
    failed = sum(bool(row['errors']) for row in rows.values())
    suite = ET.Element('testsuite', name='objc3c', tests=str(len(rows)), failures=str(failed))
    for name, row in rows.items():
        case = ET.SubElement(suite, 'testcase', classname=row['product'], name=name, time=str(row['seconds']))
        if row['errors']:
            ET.SubElement(case, 'failure', message=', '.join(row['errors']))
    ET.ElementTree(suite).write(output / 'tests.xml', encoding='utf-8', xml_declaration=True)
    result = {'schema': 'objc3c.workspace-test-report.v1', 'status': 'FAIL' if failed else 'PASS',
              'inputs_sha256': inputs, 'optimization': optimization,
              'suite_sha256': signature, 'workspace_plan_sha256': report['workspace_plan_sha256'],
              'sdk_seal': report['sdk_seal'], 'failed': failed, 'cases': rows}
    path = output / 'tests.json'
    write_json(path, result)
    if failed:
        names = ', '.join(name for name, row in rows.items() if row['errors'])
        raise ValueError(f'{failed} workspace tests failed ({names}), see {path}')
    return {'count': len(rows), 'report': str(path), 'junit': str(output / 'tests.xml')}


def check_plan_inputs(plan, signature, inputs):
    if plan and (plan['suite_sha256'] != signature or plan.get('inputs_sha256', inputs) != inputs):
        raise ValueError('workspace or suite changed after test selection')


def build_graph(sdk: Path, workspace: Path, output: Path, optimization='O2', *, jobs: int = 1,
                products: tuple[str, ...] = (), execute: bool = True,
                test_suite: Path | None = None, cases: tuple[str, ...] = (), test_shard=(), expected_plan=None) -> dict:
    if type(jobs) is not int or jobs < 1:
        raise ValueError('jobs must be a positive integer')
    sdk = sdk.resolve(strict=True)
    if (cases or test_shard) and not test_suite:
        raise ValueError('--case and --test-shard require --test-suite')
    if test_suite:
        if products:
            raise ValueError('select tests with --case instead of --product')
        test_suite = test_suite.resolve(strict=True)
        definitions, signature, _ = _validated_suite(test_suite, cases)
        tests = select_cases(weighted_cases(definitions, expected_plan), cases, test_shard)
        requested = {test['product'] for test in tests.values()}
        products = tuple(sorted(requested - {APP}))
    graph = load_graph(workspace, products=products)
    if test_suite and requested != {key.removeprefix(APP + '.') for key in graph['applications']}:
        raise ValueError('test suite must select application products')
    output = output.resolve()
    if optimization not in ('O0', 'O2'):
        raise ValueError('optimization must be O0 or O2')
    # Build directories may live in the workspace, but never inside (or above)
    # a source root. Protect unused packages as well as the selected closure.
    protected = [sdk, *graph['source_roots'], *graph['manifests']]
    if test_suite:
        protected.append(test_suite)
        protected.extend(suite_document(test_suite)[2])
    for source in protected:
        if output.is_relative_to(source) or source.is_relative_to(output):
            raise ValueError('build output must be separate from the SDK and every source root')
    output.mkdir(parents=True, exist_ok=True)
    with (output / '.build.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not test_suite:
            return _build(sdk, graph, output, optimization, jobs, execute)
        for name in ('tests.json', 'tests.xml'):
            (output / name).unlink(missing_ok=True)
        inputs = suite_inputs(graph)
        check_plan_inputs(expected_plan, signature, inputs)
        report = _build(sdk, graph, output, optimization, jobs, False)
        if suite_document(test_suite)[1] != signature:
            raise ValueError('test suite changed during compilation')
        report['tests'] = run_cases(sdk, graph, output, report, tests, signature, jobs, inputs, optimization, test_suite)
        for product in report['applications'].values():
            product['executed'] = True
        return report


def import_order(packages: dict, direct: list[dict]) -> list[str]:
    """Keep compiler search paths stable when sibling products change selection."""
    return dependency_order((edge['name'] for edge in direct),
                            lambda name: (edge['name'] for edge in packages[name]['dependencies']),
                            kind='source-package')


def dependency_graph(configs: dict) -> dict:
    return {name: tuple(edge['name'] for edge in config['dependencies'])
            for name, config in configs.items()}


def workspace_plan(workspace: Path, *, products: tuple[str, ...] = ()) -> dict:
    return _workspace_plan(load_graph(workspace, products=products))


def dependency_impact(workspace: Path, paths=(), modules=()) -> dict:
    """Return all declared paths from products to changed providers without enumerating walks."""
    return _dependency_impact(load_graph(workspace), paths, modules)


def _dependency_impact(graph, paths, modules, shared=(), scoped=None):
    root = graph['workspace'].parent
    configs = {**graph['packages'], **graph['applications']}
    unknown = set(modules) - graph['packages'].keys()
    if unknown:
        raise ValueError('unknown workspace modules: ' + ', '.join(sorted(unknown)))
    direct = set(modules)
    global_inputs = []
    owners = {}
    fixture_cases = {}
    for value in paths:
        if not value or Path(value).is_absolute() or '..' in Path(value).parts:
            raise ValueError('impact paths must be workspace relative')
        path = (root / value).resolve()
        if not path.is_relative_to(root):
            raise ValueError('impact path escapes workspace: ' + value)
        locations = sorted(name for name, config in configs.items() if path.is_relative_to(config['root']))
        owners[value] = locations
        installed = any(path.is_relative_to(d) for d in graph['installed'])
        if scoped and path in scoped:
            fixture_cases[value] = sorted(scoped[path])
            # A runtime input under a source root can also be a compiler input.
            if not locations and path not in graph['manifests'] and not installed:
                continue
        if not locations or path in shared or path == graph['workspace'] or installed:
            # Unknown files can be shared headers, build configuration or registry metadata.
            global_inputs.append(value)
        direct.update(locations)
    impacted = set(configs) if global_inputs else set(direct)
    edges = []
    for owner in TopologicalSorter(dependency_graph(configs)).static_order():
        config = configs[owner]
        for edge in config['dependencies']:
            if edge['name'] not in impacted:
                continue
            impacted.add(owner)
            row = {'consumer': owner, **edge}
            if 'binary_sha256' not in config:
                files = [config['input'], *config['units']]
                row['importing_files'] = [path.relative_to(root).as_posix() for path in files
                                          if edge in unit_dependencies(config, config['root'], path)]
            edges.append(row)
    apps = sorted(key.removeprefix(APP + '.') for key in graph['applications'] if key in impacted)
    libraries = sorted(graph['libraries'].keys() & impacted)
    return {'schema': 'objc3c.workspace-impact.v1', 'status': 'PASS', 'owners': owners,
            **({'fixture_cases': fixture_cases} if scoped is not None else {}),
            'global_inputs': sorted(set(global_inputs)), 'direct': sorted(direct),
            'affected_modules': sorted(graph['packages'].keys() & impacted),
            'applications': apps, 'libraries': libraries, 'products': sorted(apps + libraries),
            'edges': sorted(edges, key=lambda row: (row['consumer'], row['name']))}


def _workspace_plan(graph: dict) -> dict:
    configs, order = graph['packages'], graph['order']
    selected = {name: configs[name] for name in order}
    scheduled = {**selected, **graph['applications']}
    for owner, config in list(scheduled.items()):
        for source in config.get('units', []):
            scheduled[unit_name(owner, config, source)] = {
                **config, 'dependencies': unit_dependencies(config, config['root'], source)}
        if config.get('units'):
            scheduled[owner] = {**config, 'dependencies': unit_dependencies(config, config['root'], config['input'])}
    schedule = TopologicalSorter(dependency_graph(scheduled))
    schedule.prepare()
    stages = []
    while schedule.is_active():
        ready = schedule.get_ready()
        stages.append(list(ready))
        schedule.done(*ready)

    reexports = {}

    def visible_imports(edges):
        visible = set()
        for edge in edges:
            name = edge['name']
            visible.add(name)
            visible.update(reexports[name])
        return sorted(visible)

    for name in TopologicalSorter(dependency_graph(configs)).static_order():
        reexports[name] = visible_imports(edge for edge in configs[name]['dependencies']
                                         if edge['visibility'] == 'public')

    workspace = graph['workspace']
    root = workspace.parent
    mode = ('language', 'standard', 'ownership')
    keys = (*mode, 'dependencies')
    applications = {}
    for key, config in graph['applications'].items():
        description = {field: config[field] for field in keys}
        description['source'] = config['input'].relative_to(root).as_posix()
        if 'unit_imports' in config:
            description['unit_imports'] = config['unit_imports']
        if config.get('units'):
            description['implementation_sources'] = [path.relative_to(root).as_posix() for path in config['units']]
        description['visible_imports'] = visible_imports(description['dependencies'])
        if key != APP:
            description['link_order'] = graph['link_orders'][key]
        applications[key.removeprefix(APP + '.')] = description
    app = applications.pop(APP, None)
    packages = {}
    for name, config in sorted(configs.items()):
        packages[name] = {key: config[key] for key in (*keys, 'package', 'provider_ownership', 'exports')}
        if 'provider_language' in config:
            packages[name]['provider_language'] = config['provider_language']
        packages[name]['manifest'] = config['manifest'].relative_to(root).as_posix()
        if 'binary_sha256' in config:
            packages[name]['binary_sha256'] = config['binary_sha256']
            packages[name]['interface'] = config['input'].relative_to(root).as_posix()
        else:
            packages[name]['source'] = config['input'].relative_to(root).as_posix()
        if 'unit_imports' in config:
            packages[name]['unit_imports'] = config['unit_imports']
        if config.get('units'):
            packages[name]['implementation_sources'] = [path.relative_to(root).as_posix() for path in config['units']]
        packages[name]['visible_imports'] = visible_imports(config['dependencies'])
        packages[name]['reexports'] = reexports[name]
    plan = {'schema': 'objc3c.source-workspace-plan.v1', 'status': 'PASS',
            'workspace': workspace.name, 'application': app, 'packages': packages,
            'selected': order, 'unused': sorted(configs.keys() - selected.keys()),
            'readiness_stages': stages,
            'manifests': {path.relative_to(root).as_posix(): signature
                          for path, signature in sorted(graph['manifests'].items())}}
    if applications:
        plan['applications'] = applications
    if graph['libraries']:
        plan['libraries'] = graph['libraries']
        plan['library_modules'] = graph['library_orders']
    return {**plan, 'plan_sha256': hashlib.sha256(
        json.dumps(plan, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}


def downstream_depths(dependencies):
    """Prioritize providers that still block a long chain of compilations."""
    depths = dict.fromkeys(dependencies, 0)
    for name in reversed(list(TopologicalSorter(dependencies).static_order())):
        for provider in dependencies[name]:
            depths[provider] = max(depths[provider], depths[name] + 1)
    return depths


def compile_timing(configs, nodes):
    """Longest measured dependency chain, excluding worker queues and final linking."""
    dependencies = dependency_graph(configs)
    cumulative, parents = {}, {}
    for name in TopologicalSorter(dependencies).static_order():
        provider = min(dependencies[name], key=lambda key: (-cumulative[key], key), default=None)
        parents[name] = provider
        cumulative[name] = round(nodes[name]['elapsed_seconds'] * 1_000_000) + cumulative.get(provider, 0)
    last = min(cumulative, key=lambda key: (-cumulative[key], key))
    chain = []
    current = last
    while current is not None:
        chain.append(current)
        current = parents[current]
    return {'critical_path': chain[::-1], 'critical_path_seconds': cumulative[last] / 1_000_000,
            'worker_seconds': round(sum(node['elapsed_seconds'] for node in nodes.values()), 6)}


def _build_nodes(configs, compile_node, jobs):
    dependencies = dependency_graph(configs)
    schedule = TopologicalSorter(dependencies)
    schedule.prepare()
    depths = downstream_depths(dependencies)
    ready = [(-depths[name], name) for name in schedule.get_ready()]
    heapq.heapify(ready)
    results = {}
    active = {}
    with ThreadPoolExecutor(max_workers=min(jobs, len(configs))) as workers:
        while ready or active:
            while ready and len(active) < jobs:
                _, name = heapq.heappop(ready)
                imports = {module: results[module][1] for module in dependencies[name]}
                active[workers.submit(compile_node, name, configs[name], imports)] = name
            finished, _ = wait(active, return_when=FIRST_COMPLETED)
            for completed in sorted(finished, key=active.__getitem__):
                name = active.pop(completed)
                try:
                    results[name] = completed.result()
                except ToolFailure:
                    # Stop scheduling dependents but report siblings already running.
                    pending = {owner: sibling for sibling, owner in active.items()}
                    pending[name] = completed
                    tool_results(dict(sorted(pending.items())))
                    raise
                schedule.done(name)
            for name in schedule.get_ready():
                heapq.heappush(ready, (-depths[name], name))
    return {name: results[name] for name in configs}


def combine_objects(sdk: Path, directory: Path, objects: list[Path], env: dict, saved: dict) -> dict:
    """Keep one relocatable object per module without exposing private units as new imports."""
    target = directory / 'module.o'
    command = [str(sdk / 'bin/ld.lld'), '-r', '--threads=1', *map(str, objects)]
    inputs = hashes(objects)
    if (saved.get('argv') == command and saved.get('inputs') == inputs and
            target.is_file() and digest(target) == saved.get('sha256')):
        return {**saved, 'reused': True}
    with tempfile.TemporaryDirectory(dir=directory) as scratch:
        candidate = Path(scratch) / 'module.o'
        with diagnostic_log(f'combining {directory.name}', directory / 'combine.log') as stream:
            subprocess.run([*command, '-o', str(candidate)], env=env, stdout=stream,
                           stderr=subprocess.STDOUT, check=True)
        if hashes(objects) != inputs:
            raise ValueError('translation units changed during relocatable link')
        candidate.replace(target)
    return {'argv': command, 'inputs': inputs, 'sha256': digest(target), 'reused': False}


def link_applications(sdk: Path, output: Path, directories: dict, orders: dict, target: str,
                      env: dict, jobs: int, execute: bool) -> dict:
    """Link disjoint outputs concurrently and run only after all links succeed."""
    if not orders:
        return {}
    with tempfile.TemporaryDirectory(dir=output, prefix='.link-') as temporary:
        def link(key):
            candidate = Path(temporary) / key
            objects = [str(directories[name] / 'module.o') for name in [*orders[key], key]]
            command = [str(sdk / 'bin/clang++'), '--no-default-config', '--target=' + target,
                       '-fuse-ld=lld', *objects, '-L' + str(sdk / 'lib'), *runtime_link_flags(sdk),
                       '-Wl,-rpath,' + str(sdk / 'lib'), '-o', str(candidate)]
            log = directories[key] / 'link.log'
            with diagnostic_log(f'{key} link', log) as stream:
                result = subprocess.run(command, env=env, stdout=stream, stderr=subprocess.STDOUT)
                result.check_returncode()
            return candidate

        with ThreadPoolExecutor(max_workers=min(jobs, len(orders))) as workers:
            candidates = tool_results({key: workers.submit(link, key) for key in orders})
        products = {}
        for key, candidate in candidates.items():
            executable = (output if key == APP else directories[key]) / 'application.bin'
            candidate.replace(executable)
            products[key] = {'executable': str(executable), 'executable_sha256': digest(executable),
                             'modules': orders[key], 'executed': False}
    if execute:
        run_env = dict(env)
        run_env.pop('LD_LIBRARY_PATH', None)
        for key, product in products.items():
            if key == APP:
                subprocess.run([product['executable']], env=run_env, check=True)
            else:
                log = directories[key] / 'execution.log'
                with log.open('w') as stream:
                    result = subprocess.run([product['executable']], env=run_env,
                                            stdout=stream, stderr=subprocess.STDOUT)
                if result.returncode:
                    print(f'{key} execution failed, see {log}', file=sys.stderr)
                    result.check_returncode()
                product['execution_log'] = str(log)
            product['executed'] = True
    return products


def rebuild_reasons(saved: dict, fingerprints: dict) -> list[str]:
    """Explain a known cache miss without extra file reads on cache hits."""
    if not saved:
        return ['first build']
    previous = saved.get('fingerprints', {})
    changes = [label for label, value in fingerprints.items() if previous.get(label) != value]
    if changes:
        return changes
    for group in ('outputs', 'dependencies'):
        for filename, expected in saved.get(group, {}).items():
            try:
                if digest(Path(filename)) == expected:
                    continue
            except OSError:
                pass
            changes.append(f'{group}: {filename}')
    return changes or ['incomplete cache record']


def compilation_database(nodes: dict, output: Path) -> list[dict]:
    """Record actual facade commands. Installed modules have no compile invocation."""
    rows = []
    for name, node in sorted(nodes.items()):
        if 'binary_sha256' in node:
            continue
        argv = node['argv']
        rows.append({'directory': str(output), 'file': argv[1], 'arguments': argv,
                     'output': argv[argv.index('--emit-object') + 1]})
    return rows


def build_actions(nodes: dict) -> dict:
    actions = {}
    for name, node in nodes.items():
        if 'binary_sha256' in node:
            action = 'reuse' if node['reused'] else 'stage'
        else:
            action = 'reuse' if node.get('primary_reused', node['reused']) else 'compile'
        row = {'action': action, 'changed': node.get('changed', [])}
        if 'combined' in node:
            row['combine'] = 'reuse' if node['combined']['reused'] else 'link'
        actions[name] = row
    return actions


def _build(sdk: Path, graph: dict, output: Path, optimization: str, jobs: int, execute: bool) -> dict:
    started = boundary = time.monotonic()
    phases = {}

    def finish_phase(name):
        nonlocal boundary
        now = time.monotonic()
        phases[name] = round(now - boundary, 6)
        boundary = now

    env = environment(sdk)
    env.pop('LD_AUDIT', None)

    def verify():
        verify_installed_sdk(sdk, env=env)

    verify()
    finish_phase('sdk_before')
    sdk_data = json.loads((sdk / 'objc3-sdk.json').read_text())
    target, seal = sdk_data['target'], sdk_data['seal_sha256']
    report_path = output / 'build-report.json'
    prior = json.loads(report_path.read_text()) if report_path.exists() else {}
    previous = {}
    if prior.get('schema') == REPORT and prior.get('status') == 'PASS':
        previous.update(prior.get('inactive_nodes', {}))
        previous.update(prior['nodes'])
    packages, app = graph['packages'], graph['application']
    configs = {name: packages[name] for name in graph['order']}
    configs.update(graph['applications'])
    for name, config in configs.items():
        if 'binary_sha256' in config:
            if config['sdk_seal'] != seal or config['target'] != target:
                raise ValueError('installed provider requires the exact producing SDK seal and target: ' + name)
            if config['optimization'] != optimization:
                raise ValueError('installed provider optimization differs from the workspace: ' + name)
    snapshots = {name: source_inputs(config['root']) for name, config in configs.items()
              if 'binary_sha256' not in config}
    recipe = hashes([Path(__file__), Path(__file__).with_name('sdk_example.py')])
    directories = {name: output / 'modules' / name for name in graph['order']}
    paths = {name: directories[name] / (name + '.objc3i') for name in directories}
    for directory in directories.values():
        directory.mkdir(parents=True, exist_ok=True)
    for key in graph['applications']:
        directories[key] = output / ('application' if key == APP else 'applications')
        if key != APP:
            directories[key] /= key.removeprefix(APP + '.')
        directories[key].mkdir(parents=True, exist_ok=True)
        (directories[key] / 'execution.log').unlink(missing_ok=True)

    inputs = dict(snapshots)
    groups = {}
    for owner, config in list(configs.items()):
        if not config.get('units'):
            continue
        sources = [config['input'], *config['units']]
        groups[owner] = [owner]
        # Track each implementation independently. A sibling included as a header
        # still participates through the native depfile and preprocessing replay.
        siblings = set(map(str, sources))
        common = {name: sha for name, sha in snapshots[owner].items() if name not in siblings}
        for source in sources:
            name = owner if source == config['input'] else unit_name(owner, config, source)
            inputs[name] = {**common, str(source): snapshots[owner][str(source)]}
            direct = unit_dependencies(config, config['root'], source)
            if name == owner:
                configs[owner] = {**config, 'dependencies': direct}
                continue
            groups[owner].append(name)
            configs[name] = {**config, 'input': source, 'units': [], 'unit_owner': owner, 'dependencies': direct,
                             'language': config.get('provider_language', config['language']),
                             'ownership': config.get('provider_ownership', config['ownership'])}
            directories[name] = directories[owner] / 'units' / hashlib.sha256(name.encode()).hexdigest()
            directories[name].mkdir(parents=True, exist_ok=True)

    diagnostics = {}
    diagnostics_lock = Lock()
    diagnostic_path = output / 'build-diagnostics.json'

    def record_diagnostics(name, payload, success, reused):
        if (not isinstance(payload, dict) or payload.get('contract_id') != 'objc3c.native-diagnostics.v1'
                or payload.get('success') is not success or not isinstance(payload.get('diagnostics'), list)
                or not isinstance(payload.get('interface_diagnostics'), list)):
            raise ValueError('invalid native diagnostic record for ' + name)
        # Keep only referenced source hashes, including headers. A presumed
        # filename from #line is not permission to read an arbitrary file.
        primary = str(configs[name]['input'])
        locations = {primary: inputs[name][primary]}
        for diagnostic in payload['diagnostics']:
            if not isinstance(diagnostic, dict):
                raise ValueError('invalid native diagnostic for ' + name)
            for kind in ('expansion', 'spelling'):
                location = diagnostic.get(kind)
                path = location.get('file') if isinstance(location, dict) else None
                if isinstance(path, str) and path in inputs[name]:
                    locations[path] = inputs[name][path]
        with diagnostics_lock:
            diagnostics[name] = {'source': primary, 'reused': reused, 'native': payload,
                                 'location_sha256': locations}

    def compile_node(name, config, imported_identities):
        tick = time.monotonic()
        if 'binary_sha256' in config:
            return stage_binary(config, output, previous.get(name, {})), config['module'], None
        directory = directories[name]
        obj = directory / ('primary.o' if name in groups else 'module.o')
        depfile = directory / 'module.d'
        command = [str(sdk / 'bin/objc3c'), str(config['input']),
                   '--target', target, '--emit-object', str(obj), '--diagnostics-json']
        provider_language = config.get('provider_language', config['language'])
        if provider_language != 'c++':
            command += ['--objc3', '--runtime', 'gnustep-2.2']
        if provider_language == 'objective-c++':
            command.append('--objcxx')
        provider_mode = config.get('provider_ownership', config['ownership'])
        if provider_mode == 'arc':
            command.append('--arc')
        if provider_language != config['language']:
            command += ['--project-objcxx', config['ownership']]
        elif provider_mode != config['ownership']:
            command += ['--project-ownership', config['ownership']]
        meta_inputs = metaprogramming_inputs(config, config['root'])
        if meta_inputs:
            for manifest in meta_inputs[:-1]:
                command += ['--meta-package', str(manifest)]
            command += ['--meta-lock', str(meta_inputs[-1])]
        products = [obj, depfile]
        owner = config.get('unit_owner', name)
        if owner in packages:
            command += ['--module', owner, '--package', config['package'], '--module-owned-names',
                        '--module-source-root', str(config['root'])]
        if name in packages:
            interface = paths[name]
            sidecar = interface.with_suffix('.objc3i.json')
            command += ['--emit-interface', str(interface)]
            products += [interface, sidecar]
        direct = config['dependencies']
        # Every transitive artifact is physically available, while only direct
        # roots and native re-export edges grant semantic visibility.
        imported_inputs = []
        closure = import_order(packages, direct)
        if direct:
            if config['language'] != 'c++':
                command.append('--source-imports')
            for module in closure:
                command += ['--module-search-path', str(directories[module])]
                imported_inputs += [paths[module], paths[module].with_suffix('.objc3i.json')]
            for dependency in direct:
                module = dependency['name']
                identity = imported_identities[module]
                command += ['--import-module', module, identity['semantic_fingerprint'], dependency['package']]
                command.append('--reexport-import' if dependency['visibility'] == 'public' else '--private-import')
                for group in dependency.get('spi', []):
                    command += ['--import-spi', group]
        if direct or meta_inputs:
            dependency_record = directory / 'dependencies.json'
            command += ['--emit-dependency-record', str(dependency_record)]
            products.append(dependency_record)
        if name in packages:
            for declaration in config['exports']:
                command += ['--export-declaration', declaration]
        command += ['--', '--no-default-config', '-std=' + config['standard'], *coroutine_compile_flags(config['language']),
                    *native_module_compile_flags(provider_language, output), '-fblocks', '-' + optimization,
                    '-isystem', str(sdk / 'include'),
                    '-MD', '-MF', str(depfile), '-MT', 'dependencies']
        flags = command[command.index('--') + 1:]
        modules = sorted(closure)
        interfaces = [path for path in imported_inputs if path.suffix == '.objc3i']
        lookup_inputs = discover_lookup(sdk, config, flags, target, output, directory, env, modules, interfaces)
        # A source implementation edit rebuilds that package. Importers depend
        # on interface contents rather than the implementation object bytes.
        imported_hashes = hashes(imported_inputs)
        components = {'sdk_seal': seal, 'recipe': recipe, 'argv': command, 'sources': inputs[name],
                      'imports': imported_hashes, 'locks': direct, 'header_lookup': lookup_inputs}
        fingerprints = {label: hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
                        for label, value in components.items()}
        key = hashlib.sha256(json.dumps(fingerprints, sort_keys=True).encode()).hexdigest()
        saved = previous.get(name, {})
        if reusable(saved, key) and 'diagnostics' in saved:
            record_diagnostics(name, saved['diagnostics'], True, True)
            node = {**saved, 'reused': True, 'changed': [], 'argv': command}
            for field in ('primary_reused', 'combined', 'translation_units'):
                node.pop(field, None)
        else:
            changed = rebuild_reasons(saved, fingerprints)
            log = directory / 'compile.log'
            outcome = directory / 'compile-result.json'
            outcome.unlink(missing_ok=True)
            with diagnostic_log(f'compiling {name}', log) as stream:
                completed = subprocess.run(command, cwd=output, env=env, stdout=subprocess.PIPE,
                                           stderr=stream, check=False)
                outcome.write_text(json.dumps({'argv': command, 'exit_code': completed.returncode}) + '\n')
                try:
                    payload = json.loads(completed.stdout)
                    record_diagnostics(name, payload, completed.returncode == 0, False)
                except ValueError:
                    # Preserve the process failure and its log when no JSON was emitted.
                    completed.check_returncode()
                    raise
                completed.check_returncode()
            tracked = dependencies(depfile, output) + list(map(Path, inputs[name])) + imported_inputs
            node = {'key': key, 'reused': False, 'argv': command,
                    'header_lookup': lookup_inputs, 'fingerprints': fingerprints, 'changed': changed,
                    'diagnostics': payload,
                    'outputs': hashes(products), 'dependencies': hashes(tracked)}
        node['elapsed_seconds'] = round(time.monotonic() - tick, 6)
        identity = None
        if name in packages:
            identity = json.loads(sidecar.read_text())['module']
            runtime = ('no-objc-runtime' if config['language'] == 'c++' else 'gnustep-2.2') + ';' + ('arc' if config['ownership'] == 'arc' else 'manual-reference-counting')
            if (identity['canonical_name'] != name or identity['package_identity'] != config['package'] or
                    identity['target_triple'] != target or identity['runtime_abi'] != runtime or
                    ';language=' + config['language'] + ';' not in identity['language_profile'] or
                    ';standard=' + config['standard'] + ';' not in identity['language_profile']):
                raise ValueError(f'compiled interface identity differs from package lock: {name}')
        return node, identity, (flags, modules, interfaces)

    # Preflight has succeeded. Clear previous completion records before any
    # worker can change a product and join all workers before releasing the lock.
    inventory_path = output / 'package-installation.json'
    report_path.unlink(missing_ok=True)
    inventory_path.unlink(missing_ok=True)
    database_path = output / 'compile_commands.json'
    database_path.unlink(missing_ok=True)
    finish_phase('prepare')
    diagnostic_path.unlink(missing_ok=True)
    compiled = False
    try:
        built = _build_nodes(configs, compile_node, jobs)
        compiled = True
    finally:
        # _build_nodes joins every worker before returning or propagating a failure.
        sources = {name for name, config in configs.items() if 'binary_sha256' not in config}
        write_json(diagnostic_path, {
            'schema': 'objc3c.workspace-diagnostics.v1', 'workspace': str(graph['workspace']),
            'sdk_seal': seal, 'compile_success': compiled, 'units': diagnostics,
            'without_diagnostics': sorted(sources - diagnostics.keys())}, compact=True)
    finish_phase('compile')
    nodes = {name: row[0] for name, row in built.items()}
    identities = {name: built[name][1] for name in graph['order']}
    def combine(owner):
        objects = [directories[owner] / 'primary.o', *[directories[name] / 'module.o' for name in groups[owner][1:]]]
        saved = previous.get(owner, {}).get('combined', {})
        combined = combine_objects(sdk, directories[owner], objects, env, saved)
        nodes[owner]['primary_reused'] = nodes[owner]['reused']
        nodes[owner]['combined'] = combined
        nodes[owner]['translation_units'] = groups[owner]
        nodes[owner]['reused'] = all(nodes[name]['reused'] for name in groups[owner]) and combined['reused']

    if groups:
        with ThreadPoolExecutor(max_workers=min(jobs, len(groups))) as workers:
            tool_results({owner: workers.submit(combine, owner) for owner in groups})
    finish_phase('combine')
    products = link_applications(sdk, output, directories, graph['link_orders'], target, env, jobs, execute)
    finish_phase('link_and_run')
    executable = products.get(APP, {}).get('executable')
    if hashes(graph['manifests']) != {str(path): sha for path, sha in graph['manifests'].items()}:
        raise ValueError('workspace/package manifests changed during compilation')

    def validate_node(name):
        config = configs[name]
        node, _, lookup = built[name]
        if lookup is None:
            if not reusable(node, config['binary_sha256']):
                raise ValueError('installed provider changed during compilation: ' + name)
            return
        flags, modules, interfaces = lookup
        if name in groups and digest(directories[name] / 'module.o') != node['combined']['sha256']:
            raise ValueError('combined module changed during build: ' + name)
        if ((name in snapshots and source_inputs(config['root']) != snapshots[name]) or not reusable(node, node['key'])
                or discover_lookup(sdk, config, flags, target, output, directories[name], env, modules, interfaces)
                != node['header_lookup']):
            raise ValueError(f'package inputs or products changed during compilation: {name}')

    # Every node owns its lookup log and temporary overlay directory. All
    # imports are immutable here because compilation and linking have joined.
    with ThreadPoolExecutor(max_workers=min(jobs, len(configs))) as workers:
        tool_results({name: workers.submit(validate_node, name) for name in configs})
    if graph['installed']:
        current = load_graph(graph['workspace'])
        if current['installed'] != graph['installed'] or current['manifests'] != graph['manifests']:
            raise ValueError('installed package selection changed during compilation')
    for key, product in products.items():
        if digest(Path(product['executable'])) != product['executable_sha256']:
            raise ValueError('executable changed during build: ' + key)
    finish_phase('validate')
    verify()
    finish_phase('sdk_after')
    # Relocatable installation inventory: identities and direct visibility locks
    # accompany content hashes of each installed object/interface/sidecar.
    inventory = {'schema': 'objc3c.package-installation.v4', 'sdk_seal': seal,
                 'target': target, 'optimization': optimization,
                 'application_mode': {key: app[key] for key in ('language', 'standard', 'ownership')} if app else None,
                 'packages': [
                     {'module': identities[name], 'language': packages[name]['language'],
                      'standard': packages[name]['standard'], 'ownership': packages[name]['ownership'],
                      'provider_ownership': packages[name]['provider_ownership'], 'exports': packages[name]['exports'],
                      **({'provider_language': packages[name]['provider_language']} if 'provider_language' in packages[name] else {}),
                      'dependencies': packages[name]['dependencies'],
                      'artifacts': {str(path.relative_to(output)): digest(path) for path in
                                    (directories[name] / 'module.o', paths[name], paths[name].with_suffix('.objc3i.json'))}}
                     for name in graph['order']]}
    if graph['libraries']:
        inventory['libraries'] = graph['libraries']
    inventory['content_sha256'] = hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()
    write_json(inventory_path, inventory)
    report = {'schema': REPORT, 'status': 'PASS', 'sdk_seal': seal, 'target': target,
              'workspace_plan_sha256': _workspace_plan(graph)['plan_sha256'],
              'workspace_manifests': {str(path): sha for path, sha in graph['manifests'].items()},
              'nodes': nodes, 'order': graph['order'], 'modules': identities,
              'executable': str(executable) if executable else None,
              'executable_sha256': products.get(APP, {}).get('executable_sha256'),
              'diagnostic_report': {'path': str(diagnostic_path), 'sha256': digest(diagnostic_path)},
              'timing': {'phases': phases, **compile_timing(configs, nodes)},
              'installation': inventory, 'jobs': jobs, 'elapsed_seconds': round(time.monotonic() - started, 6)}
    # Keep candidates across product selections. Every reactivated node still
    # passes fresh lookup discovery and the usual input and output hash checks.
    inactive = {name: previous[name] for name in sorted(graph['declared_nodes'] - nodes.keys()) if name in previous}
    if inactive:
        report['inactive_nodes'] = inactive
    if products:
        report['applications'] = {key.removeprefix(APP + '.'): value for key, value in products.items()}
    if graph['libraries']:
        report['libraries'] = graph['libraries']
        report['library_modules'] = graph['library_orders']
    write_json(database_path, compilation_database(nodes, output))
    report['compilation_database'] = {'path': str(database_path), 'sha256': digest(database_path)}
    write_json(report_path, report)
    return report


def committed_changes(workspace, base, working_tree=False):
    """Pin both endpoints and preserve both sides of moves within the workspace."""
    root = workspace.resolve(strict=True).parent

    def git(*args):
        result = subprocess.run(['git', '--no-optional-locks', '-C', str(root), *args], capture_output=True)
        if result.returncode:
            detail = result.stderr.decode(errors='replace').strip()
            raise ValueError('cannot determine workspace changes, check Git history: ' + detail)
        return result.stdout

    def commit(ref):
        return git('rev-parse', '--verify', '--end-of-options', ref + '^{commit}').decode().strip()

    def names(raw):
        return {os.fsdecode(path) for path in raw.split(b'\0') if path}

    def diff(*endpoints):
        return names(git('diff', '--relative', '--no-renames', '--no-ext-diff', '--ignore-submodules=none',
                         '--name-only', '-z', *endpoints, '--', '.'))

    head = commit('HEAD')
    target = commit(base) if base is not None else head
    bases = git('merge-base', '--all', target, head).decode().splitlines() if target != head else [head]
    if len(bases) != 1:
        raise ValueError('expected a unique Git merge base for --changed-since')
    paths = diff(bases[0], head) if bases[0] != head else set()
    revision = {'target': target, 'merge_base': bases[0], 'head': head}
    if working_tree:
        if git('ls-files', '--unmerged', '-z', '--', '.'):
            raise ValueError('resolve unmerged workspace paths before selecting tests')
        # Keep both sides of moves and staged changes undone in the working
        # copy. The two diffs also cover tracked files matched by ignore rules.
        paths.update(diff('--cached', head))
        paths.update(diff())
        paths.update(names(git('ls-files', '--others', '--exclude-standard', '-z', '--', '.')))
        if commit('HEAD') != head:
            raise ValueError('Git HEAD changed during test selection')
        revision['working_tree'] = True
    return sorted(paths), revision


def add_build_arguments(parser):
    parser.add_argument('--sdk-root', type=Path)
    parser.add_argument('--workspace', type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--output-dir', type=Path)
    action.add_argument('--check-dependencies', action='store_true', help='report manifest dependency errors with token ranges')
    action.add_argument('--impact', nargs='+', metavar='PATH', help='show products affected by workspace-relative paths')
    action.add_argument('--why-module', nargs='+', metavar='NAME', help='trace reverse imports to application and library roots')
    action.add_argument('--sarif', type=Path, metavar='BUILD_DIR',
                        help='export the recorded compiler diagnostics and checked fixes as SARIF 2.1.0')
    action.add_argument('--editor-diagnostics', type=Path, metavar='BUILD_DIR',
                        help='export UTF-16 LSP diagnostics and quick fixes for workspace files')
    action.add_argument('--fix-patch', type=Path, metavar='BUILD_DIR',
                        help='write checked compiler fixes to stdout as a Git patch')
    parser.add_argument('--fix-only', nargs=2, action='append', metavar=('UNIT', 'INDEX'),
                        help='include one diagnostic in --fix-patch, repeatable')
    action.add_argument('--preview-fixes', type=Path, metavar='BUILD_DIR',
                        help='show source-checked compiler edits without modifying files')
    action.add_argument('--test-plan', action='store_true', help='list tests and uncovered applications offline')
    parser.add_argument('--from-plan', type=Path, metavar='FILE',
                        help='verify and reuse a saved --test-plan without Git history')
    parser.add_argument('--failed-from', action='append', type=Path, default=[], metavar='DIR',
                        help='rerun failed tests from a worker report directory, repeatable')
    parser.add_argument('--changed', action='append', default=[], metavar='PATH',
                        help='select tests affected by a workspace-relative file, repeatable')
    parser.add_argument('--changed-since', metavar='REF',
                        help='select tests for committed workspace changes from the Git merge base to HEAD')
    parser.add_argument('--weights-from', type=Path, action='append', default=[], metavar='SUMMARY',
                        help='balance a saved test plan using previous --check-reports JSON, repeatable')
    parser.add_argument('--working-tree', action='store_true',
                        help='include staged, unstaged and non-ignored untracked workspace files')
    parser.add_argument('--changed-module', action='append', default=[], metavar='NAME',
                        help='select tests affected by a provider, repeatable')
    action.add_argument('--test-matrix', type=int, metavar='COUNT', help='print a GitHub Actions test matrix')
    action.add_argument('--check-reports', type=Path, nargs='+', metavar='DIR',
                        help='verify complete, disjoint test results from relocated worker directories')
    action.add_argument('--plan', action='store_true', help='validate and print the locked graph without building')
    parser.add_argument('--optimization', choices=('O0', 'O2'), default='O2')
    parser.add_argument('--jobs', type=int, default=1, help='maximum concurrent compiler or linker workers')
    parser.add_argument('--product', action='append', default=[], help='select a named application or library, repeatable')
    parser.add_argument('--explain', action='store_true', help='show compilation, staging and object reuse decisions')
    parser.add_argument('--test-suite', type=Path, help='build and check applications against a JSON test suite')
    parser.add_argument('--test-shard', type=int, nargs=2, metavar=('INDEX', 'COUNT'),
                        help='run one balanced partition of selected cases, starting at 1')
    parser.add_argument('--case', action='append', default=[], help='select a test case, repeatable')
    parser.add_argument('--build-only', action='store_true', help='link applications without executing them')


def run_workspace(args):
    if args.weights_from and not args.test_plan:
        raise ValueError('--weights-from requires --test-plan')
    affected = args.changed or args.changed_module or args.changed_since is not None or args.working_tree
    plan = None
    if args.fix_only and not args.fix_patch:
        raise ValueError('--fix-only requires --fix-patch')
    recorded = args.fix_patch or args.preview_fixes or args.sarif or args.editor_diagnostics
    if args.from_plan and (affected or args.failed_from or args.case or recorded or args.test_plan):
        raise ValueError('--from-plan replaces test selectors and requires a matrix, worker or report check')
    if args.check_dependencies:
        if (affected or args.failed_from or args.test_suite or args.case or args.test_shard or args.from_plan or
                args.explain or args.build_only or args.product):
            raise ValueError('--check-dependencies inspects the entire workspace without selecting products or tests')
        return check_dependencies(args.workspace)
    if recorded:
        if (affected or args.failed_from or args.test_suite or args.case or args.test_shard or
                args.explain or args.build_only or args.product):
            raise ValueError('diagnostic export reads an existing compilation without selecting products or tests')
        if __package__:
            from . import workspace_diagnostics
        else:
            import workspace_diagnostics
        report, _ = _read_manifest(recorded / 'build-diagnostics.json')
        if args.fix_patch:
            return workspace_diagnostics.fix_patch(args.workspace, report, args.fix_only)
        if args.preview_fixes:
            return workspace_diagnostics.preview(args.workspace, report)
        return workspace_diagnostics.export(args.workspace, report, sarif=bool(args.sarif))
    if args.failed_from:
        if not args.test_suite or args.case or affected:
            raise ValueError('--failed-from requires a suite and cannot be combined with another selector')
        args.case = failed_cases(args.test_suite, args.failed_from)
    if args.test_plan or affected or args.failed_from or args.from_plan:
        if (not args.test_suite or args.product or args.build_only or args.plan or args.impact
                or args.why_module or (args.test_plan and (args.test_shard or args.explain))):
            raise ValueError('test planning and change selection require --test-suite and select their own products')
        cases, signature, fixtures = _validated_suite(args.test_suite, args.case)
        graph = load_graph(args.workspace)
        if args.from_plan:
            plan = replay_test_plan(args.from_plan, graph, args.test_suite, cases, signature, fixtures)
        else:
            paths, revision = [], None
            if args.changed_since is not None or args.working_tree:
                if args.changed_since == '' or not args.test_suite.resolve().is_relative_to(args.workspace.resolve().parent):
                    raise ValueError('Git selection requires a valid revision and a suite within the workspace')
                paths, revision = committed_changes(args.workspace, args.changed_since, args.working_tree)
            plan = _plan_tests(graph, args.test_suite, cases, signature, fixtures,
                               args.case, sorted(set(paths + args.changed)), args.changed_module, revision)
        if args.test_plan:
            if args.weights_from:
                apply_timing_samples(plan, timing_samples(args.weights_from, plan, cases))
            plan['inputs_sha256'] = suite_inputs(graph)
            return plan
        if plan['uncovered']:
            raise ValueError('affected applications without test cases: ' + ', '.join(plan['uncovered']))
        if not plan['cases']:
            raise ValueError('no affected application tests, inspect --test-plan')
        if args.test_matrix is not None:
            if args.test_shard or args.explain:
                raise ValueError('matrix planning selects its own shards and does not build')
            cases = weighted_cases(cases, plan)
            return _matrix({name: cases[name] for name in plan['cases']},
                           min(args.test_matrix, len(plan['cases'])))
        args.case = plan['cases']
    if args.impact or args.why_module:
        if args.product or args.explain or args.build_only or args.test_suite or args.test_shard or args.case:
            raise ValueError('dependency queries inspect the entire workspace without building or running tests')
        return dependency_impact(args.workspace, args.impact or (), args.why_module or ())
    if args.test_matrix is not None or args.check_reports:
        if not args.test_suite or args.test_shard or args.product or args.build_only or args.explain:
            raise ValueError('matrix planning and report checks require --test-suite and select their own products')
        if args.check_reports:
            return check_reports(args.workspace, args.test_suite, args.check_reports, args.optimization, args.case,
                                 expected_plan=plan)
        return suite_matrix(args.workspace, args.test_suite, args.test_matrix, args.case)
    if (args.case or args.test_shard) and not args.test_suite:
        raise ValueError('--case and --test-shard require --test-suite')
    if args.test_suite and (args.plan or args.build_only or args.product):
        raise ValueError('--test-suite requires --output-dir and selects its own products and execution')
    if args.plan and args.explain:
        raise ValueError('--explain requires --output-dir')
    if args.plan and args.build_only:
        raise ValueError('--build-only requires --output-dir')
    if args.plan:
        return workspace_plan(args.workspace, products=tuple(args.product))
    sdk = args.sdk_root
    if sdk is None:
        default = (Path.cwd() / 'out/toolchains/linux-sdk/current' if __package__
                   else Path(__file__).resolve().parents[3])
        sdk = Path(os.environ.get('OBJC3C_SDK_ROOT', default))
    report = build_graph(sdk, args.workspace, args.output_dir, args.optimization, jobs=args.jobs,
                         products=tuple(args.product), execute=not args.build_only,
                         test_suite=args.test_suite, cases=tuple(args.case), test_shard=args.test_shard,
                         expected_plan=plan)
    return {'status': report['status'], 'report': str(args.output_dir / 'build-report.json'),
            **({'applications': report['applications']} if 'applications' in report else {}),
            **({'actions': build_actions(report['nodes']), 'timing': report['timing']} if args.explain else {}),
            'diagnostic_report': report['diagnostic_report'],
            **({'tests': report['tests']} if 'tests' in report else {}),
            'reused': [name for name, node in report['nodes'].items() if node['reused']]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_build_arguments(parser)
    args = parser.parse_args()
    try:
        result = run_workspace(args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'package build failed: {error}\n')
    if args.fix_patch:
        sys.stdout.buffer.write(result)
        return
    print(json.dumps(result))
    if args.check_dependencies and result['status'] != 'PASS':
        raise SystemExit(1)


if __name__ == '__main__':
    main()
