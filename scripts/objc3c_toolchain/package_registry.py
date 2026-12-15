"""Publish and resolve exact immutable native package locks over static HTTP."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Lock
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit
from urllib.request import urlopen

if __package__:
    from . import binary_packages as packages, source_graph as graph
    from .source_graph import source_package, validate_language_mode
else:
    import binary_packages as packages
    import build as graph
    from build import source_package, validate_language_mode

LOCK_SCHEMA = 'objc3c.registry-lock.v1'
WORKSPACE_LOCK_SCHEMA = 'objc3c.workspace-registry-lock.v1'
SCHEMA = 'objc3c.package-registry.v1'
ENTRY = {'archive_sha256', 'archive_bytes', 'sdk_seal', 'target', 'optimization', 'modules'}


def unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError('duplicate package registry field: ' + name)
        fields[name] = value
    return fields


def load_index(data: bytes) -> dict:
    index = json.loads(data, object_pairs_hook=unique_fields)
    packages.fields(index, {'schema', 'packages'}, 'package registry')
    if index['schema'] != SCHEMA or not isinstance(index['packages'], dict):
        raise ValueError('unsupported package registry schema')
    for signature, entry in index['packages'].items():
        packages.check_hash(signature)
        packages.fields(entry, ENTRY, 'package registry entry')
        packages.check_hash(entry['archive_sha256'])
        packages.check_hash(entry['sdk_seal'])
        if (type(entry['archive_bytes']) is not int or entry['archive_bytes'] < 1 or
                not isinstance(entry['target'], str) or not entry['target'] or
                entry['optimization'] not in ('O0', 'O2') or
                not isinstance(entry['modules'], dict) or not entry['modules'] or
                any(not packages.NAME.fullmatch(name) or not isinstance(identity, str) or not identity.strip()
                    for name, identity in entry['modules'].items())):
            raise ValueError('invalid package registry compatibility or module identity')
    return index


def package_entry(inspection: dict) -> dict:
    return {**{name: inspection[name] for name in ('sdk_seal', 'target', 'optimization')},
            'modules': {row['module']['canonical_name']: row['module']['package_identity']
                        for row in inspection['modules']}}


def existing_index(path: Path) -> bytes | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError('registry index must be an ordinary file: ' + str(path))
    return path.read_bytes()


def write_pinned_index(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    previous = existing_index(path)
    if previous is None:
        with tempfile.NamedTemporaryFile(dir=path.parent) as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            try:
                os.link(stream.name, path)
            except FileExistsError:
                previous = existing_index(path)
            else:
                return
    if previous != data:
        raise ValueError('existing registry index differs from its content lock: ' + str(path))


def publish_snapshot(directory: Path, data: bytes) -> tuple[Path, str]:
    signature = hashlib.sha256(data).hexdigest()
    snapshot = directory / f'index-{signature}.json'
    write_pinned_index(snapshot, data, mode=0o644)
    return snapshot, signature


def publish(source: Path, expected: str, directory: Path) -> dict:
    directory = directory.resolve()
    packages.disjoint(directory, source.resolve(strict=True))
    entry = package_entry(packages.inspect(source, expected, []))
    index_path = directory / 'index.json'
    with packages.lock(directory, '.registry.lock'), tempfile.TemporaryDirectory(dir=directory) as scratch:
        previous_data = existing_index(index_path)
        index = load_index(previous_data) if previous_data is not None else {'schema': SCHEMA, 'packages': {}}
        temporary = Path(scratch) / 'package.zip'
        exported = packages.export_archive(source, expected, temporary)
        entry.update(archive_sha256=exported['archive_sha256'], archive_bytes=temporary.stat().st_size)
        previous = index['packages'].setdefault(expected, entry)
        if previous != entry:
            raise ValueError('immutable registry entry differs from its existing archive lock')
        archive = directory / 'archives' / (entry['archive_sha256'] + '.zip')
        if archive.parent.is_symlink():
            raise ValueError('registry archives directory cannot be a symbolic link')
        archive.parent.mkdir(exist_ok=True)
        if archive.exists() or archive.is_symlink():
            if archive.is_symlink() or not archive.is_file() or packages.digest(archive) != entry['archive_sha256']:
                raise ValueError('existing registry archive differs from its content lock')
        else:
            temporary.chmod(0o644)
            temporary.rename(archive)
        # Keep the former alias bytes, including indexes made by older publishers.
        if previous_data is not None:
            publish_snapshot(directory, previous_data)
        candidate = Path(scratch) / 'index.json'
        packages.write_json(candidate, index, compact=True)
        data = candidate.read_bytes()
        snapshot, signature = publish_snapshot(directory, data)
        if data != previous_data:
            candidate.chmod(0o644)
            candidate.replace(index_path)
        return {'status': 'PASS', 'index': str(index_path), 'snapshot': str(snapshot), 'index_sha256': signature,
                'content_sha256': expected, 'archive_sha256': entry['archive_sha256'], 'archive': str(archive)}


def http_url(url: str) -> str:
    if not isinstance(url, str) or any(c.isspace() for c in url):
        raise ValueError('expected an HTTP(S) index URL')
    parts = urlsplit(url)
    if parts.port == 0:
        raise ValueError('invalid registry port')
    if parts.scheme not in ('https', 'http') or not parts.hostname or parts.username is not None or parts.password is not None or parts.fragment:
        raise ValueError('package registry requires an HTTP(S) index URL without credentials or a fragment')
    return url


@contextmanager
def registry_response(url: str, label: str):
    try:
        with urlopen(url, timeout=30) as response:
            http_url(response.geturl())
            yield response
    except (OSError, HTTPException) as error:
        raise ValueError(f'registry {label} is unavailable: {error}') from error


def verify_entry(inspected: dict, entry: dict) -> None:
    if package_entry(inspected) != {key: entry[key] for key in ENTRY - {'archive_bytes', 'archive_sha256'}}:
        raise ValueError('registry compatibility or module inventory differs from the verified package')


def fetch(sdk: Path, index_url: str, index_sha256: str, expected: str, modules: list,
          store: Path, *, offline: bool = False, mirror=None) -> dict:
    return fetch_many(sdk, index_url, index_sha256, {expected: modules}, store, offline=offline, mirror=mirror)[0]


def pinned_index(url: str, signature: str, *, cached: bytes | None = None, offline: bool = False) -> tuple[bytes, dict]:
    http_url(url)
    packages.check_hash(signature)
    data = cached
    if data is None:
        if offline:
            raise ValueError('offline registry replay requires the pinned index in the cache')
        with registry_response(url, 'index') as response:
            data = response.read()
    if hashlib.sha256(data).hexdigest() != signature:
        label = 'cached registry index' if cached is not None else 'registry index SHA-256'
        raise ValueError(label + ' differs from the requested lock')
    return data, load_index(data)


def fetch_many(sdk: Path, index_url: str, index_sha256: str, requests: dict, store: Path,
               *, offline: bool, contract: dict | None = None, jobs: int = 1, mirror=None) -> list[dict]:
    plan = prepare_fetch(sdk, index_url, index_sha256, requests, store, offline=offline, mirror=mirror)
    return install_plans([plan], contract=contract, jobs=jobs)


class FetchPlan(NamedTuple):
    url: str
    pin: str
    entries: dict
    store: Path
    offline: bool
    cached_index: Path
    cached: bytes | None
    data: bytes
    mirror: Path | None


def prepare_fetch(sdk, index_url, index_sha256, requests, store, *, offline, sdk_data=None, snapshots=None, mirror=None) -> FetchPlan:
    """Check every requested identity against one snapshot before downloading any media."""
    http_url(index_url)
    packages.check_hash(index_sha256)
    for expected in requests:
        packages.check_hash(expected)
    sdk, store = sdk.resolve(strict=True), store.resolve()
    packages.disjoint(store, sdk)
    if mirror is not None:
        mirror = mirror.resolve(strict=True)
        packages.disjoint(store, mirror)
        offline = True
    if sdk_data is None:
        sdk_data = packages.sdk_identity(sdk)
    cache = store / '.registry'
    if cache.is_symlink():
        raise ValueError('registry index cache directory cannot be a symbolic link')
    cached_index = cache / (index_sha256 + '.json')
    cached = existing_index(cached_index)
    # Every existing cache must verify independently. Only online misses can
    # share a previously verified response across separate stores.
    key = (index_url, index_sha256)
    if snapshots is not None and cached is None and not offline and key in snapshots:
        data, index = snapshots[key]
    else:
        snapshot = cached
        if snapshot is None and mirror is not None:
            snapshot = existing_index(mirror / f'index-{index_sha256}.json')
            if snapshot is None:
                raise ValueError('missing mirrored registry snapshot: ' + index_sha256)
        data, index = pinned_index(index_url, index_sha256, cached=snapshot, offline=offline)
        if snapshots is not None:
            snapshots[key] = (data, index)
    selected = select_entries(index, requests, sdk_data)
    return FetchPlan(index_url, index_sha256, selected, store, offline, cached_index, cached, data, mirror)


def select_entries(index, requests, sdk_data=None):
    selected = {}
    for expected, modules in requests.items():
        entry = index['packages'].get(expected)
        if entry is None:
            raise ValueError('registry does not contain the requested package content lock')
        if (not modules or len({name for name, _ in modules}) != len(modules) or
                any(entry['modules'].get(name) != identity for name, identity in modules)):
            raise ValueError('registry entry does not match the requested module identity locks')
        if sdk_data is not None and (entry['target'] != sdk_data['target'] or entry['sdk_seal'] != sdk_data['seal_sha256']):
            raise ValueError('registry entry requires the exact producing SDK seal and target')
        selected[expected] = entry
    check_module_inventory(selected.values(), {})
    if len({entry['optimization'] for entry in selected.values()}) != 1:
        raise ValueError('consumer packages must share the same optimization')
    if len({(entry['target'], entry['sdk_seal']) for entry in selected.values()}) != 1:
        raise ValueError('consumer packages must share the same target and SDK seal')
    return selected


def parallel_map(operation, items, jobs):
    """Keep results and errors in input order regardless of completion order."""
    if jobs == 1 or len(items) <= 1:
        return list(map(operation, items))
    with ThreadPoolExecutor(max_workers=min(jobs, len(items))) as workers:
        return list(workers.map(operation, items))


def transfer_groups(plans):
    """Prefer existing copies, irrespective of the order of the workspace consumers."""
    tasks = [(plan, expected, entry) for plan in plans for expected, entry in plan.entries.items()]
    groups = {}
    for offset, (_, expected, _) in enumerate(tasks):
        groups.setdefault(expected, []).append(offset)

    for expected, offsets in groups.items():
        offsets.sort(key=lambda offset: not (tasks[offset][0].store / expected).exists())
    return tasks, groups


def inspect_cached(installed, expected, entry):
    if installed.is_symlink() or not installed.is_dir():
        raise ValueError('cached registry package must be a verified directory')
    inspection = packages.inspect(installed, expected, [])
    verify_entry(inspection, entry)
    return inspection


def describe_transfers(plans, *, jobs=1):
    """Verify cache hits and account for distinct transfers without installing anything."""
    tasks, groups = transfer_groups(plans)

    def describe(group):
        expected, offsets = group
        available, rows = {}, {}
        for offset in offsets:
            plan, _, entry = tasks[offset]
            installed = plan.store / expected
            if installed in available:
                prior, cached = available[installed]
                action = 'cached' if cached else 'shared'
                if prior is not None:
                    verify_entry(prior, entry)
            elif installed.exists() or installed.is_symlink():
                available[installed] = (inspect_cached(installed, expected, entry), True)
                action = 'cached'
            elif plan.mirror is not None:
                archive = mirror_archive(plan.mirror, entry)
                available[installed] = (inspect_archive(archive, expected, entry), False)
                action = 'mirror'
            elif plan.offline:
                raise ValueError('offline registry replay requires the locked package in the cache')
            else:
                action = 'copy' if available else 'download'
                available[installed] = (None, False)
            rows[offset] = {'action': action, 'package': str(installed), 'content_sha256': expected,
                            'index_sha256': plan.pin, 'archive_sha256': entry['archive_sha256'],
                            'download_bytes': entry['archive_bytes'] if action == 'download' else 0,
                            **{key: entry[key] for key in ('target', 'sdk_seal', 'optimization', 'modules')}}
        return rows

    rows = {}
    for batch in parallel_map(describe, groups.items(), jobs):
        rows.update(batch)
    return {'schema': 'objc3c.registry-restore-plan.v1', 'status': 'PLANNED',
            'download_bytes': sum(row['download_bytes'] for row in rows.values()),
            'packages': [rows[i] for i in range(len(tasks))]}


def install_plans(plans, *, jobs, contract=None):
    """Fetch distinct content concurrently and commit receipts in lock order."""
    tasks, groups = transfer_groups(plans)
    stores = {plan.store: Lock() for plan in plans}

    def transfer(offsets):
        # A digest can appear in several stores or registry snapshots. Verify
        # each entry, but only transfer the bytes once during an online run.
        source = None
        completed = []
        for offset in offsets:
            plan, expected, entry = tasks[offset]
            result = install_entry(plan.url, plan.pin, expected, entry, plan.store,
                                   offline=plan.offline, publication=stores[plan.store], source=source, mirror=plan.mirror)
            source = Path(result[0]['package'])
            completed.append((offset, result))
        return completed

    completed = parallel_map(transfer, groups.values(), jobs)
    ordered = dict(pair for group in completed for pair in group)
    results, rows = [], {}
    for offset in range(len(tasks)):
        result, inspection = ordered[offset]
        results.append(result)
        if contract is not None:
            packages.merge_modules(rows, {row['module']['canonical_name']: row for row in inspection['modules']})
    if contract is not None:
        packages.consumer_order(rows, contract, contract['dependencies'])
    for plan in plans:
        if plan.cached is None:
            plan.cached_index.parent.mkdir(parents=True, exist_ok=True)
            write_pinned_index(plan.cached_index, plan.data)
    return results


def mirror_archive(root, entry):
    archives = root / 'archives'
    if archives.is_symlink():
        raise ValueError('mirror archives directory cannot be a symbolic link')
    return archives / (entry['archive_sha256'] + '.zip')


def inspect_archive(archive, expected, entry):
    if archive.is_symlink() or not archive.is_file():
        raise ValueError('missing or invalid registry archive: ' + str(archive))
    if archive.stat().st_size != entry['archive_bytes'] or packages.digest(archive) != entry['archive_sha256']:
        raise ValueError('registry archive differs from its size or SHA-256 lock')
    inspection = packages.inspect(archive, expected, [])
    verify_entry(inspection, entry)
    return inspection


def download_archive(index_url, archive, expected, entry):
    url = urljoin(index_url, 'archives/' + entry['archive_sha256'] + '.zip')
    with registry_response(url, 'archive') as response:
        return receive_archive(response, archive, expected, entry)


def receive_archive(response, archive, expected, entry):
    with archive.open('xb') as target:
        received = 0
        while chunk := response.read(1024 * 1024):
            received += len(chunk)
            if received > entry['archive_bytes']:
                raise ValueError('registry archive exceeds the pinned byte count')
            target.write(chunk)
    return inspect_archive(archive, expected, entry)


def install_entry(index_url: str, index_sha256: str, expected: str, entry: dict, store: Path,
                  *, offline: bool, publication, source: Path | None, mirror=None) -> tuple[dict, dict]:
    installed = store / expected
    cache_hit = installed.exists() or installed.is_symlink()
    if cache_hit:
        inspection = inspect_cached(installed, expected, entry)
    elif mirror is not None:
        archive = mirror_archive(mirror, entry)
        inspection = inspect_archive(archive, expected, entry)
        with publication:
            packages.install(archive, expected, store)
    elif offline:
        raise ValueError('offline registry replay requires the locked package in the cache')
    elif source is not None:
        inspection = packages.inspect(source, expected, [])
        verify_entry(inspection, entry)
        with publication:
            packages.install(source, expected, store)
    else:
        store.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.package-fetch-', dir=store.parent) as temporary:
            archive = Path(temporary) / 'package.zip'
            inspection = download_archive(index_url, archive, expected, entry)
            with publication:
                packages.install(archive, expected, store)
    return {'status': 'PASS', 'index_sha256': index_sha256, 'content_sha256': expected,
            'archive_sha256': entry['archive_sha256'], 'package': str(installed), 'cache_hit': cache_hit}, inspection


def validate_lock(value: dict) -> dict:
    packages.fields(value, {'schema', 'index_url', 'index_sha256', 'contract', 'providers'}, 'registry lock')
    if value['schema'] != LOCK_SCHEMA:
        raise ValueError('unsupported registry lock schema')
    http_url(value['index_url'])
    packages.check_hash(value['index_sha256'])
    contract = value['contract']
    packages.fields(contract, {*packages.MODE, 'dependencies'}, 'registry consumer contract')
    validate_language_mode(contract)
    direct = packages.locks(contract['dependencies'], 'registry lock')
    providers = value['providers']
    if not direct or not isinstance(providers, dict) or set(providers) != {edge['name'] for edge in direct}:
        raise ValueError('registry lock requires exactly one provider for every direct dependency')
    contract['dependencies'] = direct
    for signature in providers.values():
        packages.check_hash(signature)
    return value


def resolve_providers(index, direct, selected, *, target=None, sdk_seal=None, optimization=None):
    """Require a common build for every import, including explicitly pinned providers."""
    candidates = {(edge['name'], edge['package']): {} for edge in direct}
    if not candidates or selected.keys() - {name for name, _ in candidates}:
        raise ValueError('registry lock requires exactly one provider for every direct dependency')
    for signature, entry in index['packages'].items():
        build = (entry['target'], entry['sdk_seal'], entry['optimization'])
        if any(wanted is not None and wanted != actual
               for wanted, actual in zip((target, sdk_seal, optimization), build)):
            continue
        for key in entry['modules'].items():
            if key in candidates and selected.get(key[0], signature) == signature:
                candidates[key].setdefault(build, []).append(signature)
    for (name, identity), builds in candidates.items():
        if not builds:
            raise ValueError(f'no matching registry provider for {name} ({identity})')
    common = set.intersection(*(set(builds) for builds in candidates.values()))
    if not common:
        raise ValueError('registry providers share no common target, SDK seal and optimization')
    if len(common) > 1:
        choices = ', '.join(' '.join(build) for build in sorted(common))
        raise ValueError('ambiguous registry build, select --target, --sdk-seal or --optimization from ' + choices)
    build = common.pop()
    resolved = {}
    for (name, identity), builds in candidates.items():
        matches = builds[build]
        if len(matches) > 1:
            raise ValueError(f'ambiguous provider for {name} ({identity}), select --provider {name} '
                             'with one of ' + ', '.join(sorted(matches)))
        resolved[name] = matches[0]
    return resolved


def workspace_contracts(local, applications):
    """Collect imports once while retaining each consumer's visibility and SPI grants."""
    contracts, imports, modes = {}, {}, {}
    for owner, config in sorted({**local, **applications}.items()):
        direct = graph.hosted_dependencies(config, local)
        if not direct:
            continue
        contracts[owner] = packages.consumer_contract(config, direct)
        for edge in direct:
            name = edge['name']
            if imports.setdefault(name, edge)['package'] != edge['package']:
                raise ValueError(f'conflicting workspace package identities for {name} at {owner}')
            mode = tuple(config[key] for key in sorted(packages.MODE))
            if modes.setdefault(name, mode) != mode:
                raise ValueError(f'conflicting workspace consumer modes for {name} at {owner}')
    if not imports:
        raise ValueError('workspace has no hosted dependencies')
    return contracts, [imports[name] for name in sorted(imports)]


def workspace_lock(value, contracts, direct):
    packages.fields(value, {'schema', 'index_url', 'index_sha256', 'consumers', 'providers'},
                    'workspace registry lock')
    if value['schema'] != WORKSPACE_LOCK_SCHEMA:
        raise ValueError('unsupported workspace registry lock schema')
    http_url(value['index_url'])
    packages.check_hash(value['index_sha256'])
    consumers = value['consumers']
    if not isinstance(consumers, dict) or consumers.keys() != contracts.keys():
        raise ValueError('workspace registry consumer list differs from hosted imports')
    for owner, contract in contracts.items():
        if consumers[owner] != contract:
            raise ValueError('workspace registry contract differs for ' + owner)
    providers = value['providers']
    if not isinstance(providers, dict) or providers.keys() != {edge['name'] for edge in direct}:
        raise ValueError('workspace lock requires exactly one provider per hosted module')
    for signature in providers.values():
        packages.check_hash(signature)
    return value


def read_workspace_lock(path, local, applications):
    contracts, direct = workspace_contracts(local, applications)
    data = path.read_bytes()
    value = workspace_lock(json.loads(data, object_pairs_hook=unique_fields), contracts, direct)
    locks = {}
    for owner, contract in contracts.items():
        providers = {edge['name']: value['providers'][edge['name']] for edge in contract['dependencies']}
        locks[owner] = {'schema': LOCK_SCHEMA, 'contract': contract, 'providers': providers,
                        'index_url': value['index_url'], 'index_sha256': value['index_sha256']}
    return locks, hashlib.sha256(data).hexdigest()


def check_module_inventory(entries, local):
    """Reject conflicts already visible in the indexes before transferring archives."""
    identities = {}
    for entry in entries:
        for name, identity in entry['modules'].items():
            if name in local:
                raise ValueError('registry provider overlaps local module: ' + name)
            if identities.setdefault(name, identity) != identity:
                raise ValueError('registry providers disagree on package identity: ' + name)
    return identities


def check_workspace_lock(workspace, index_file=None):
    workspace = workspace.resolve(strict=True)
    data, _, manifests, local, applications, roots = graph.workspace_sources(workspace)
    graph.validate_source_edges(workspace, local, applications, allow_external=True)
    entries = data.get('binary_packages')
    if (not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict)
            or 'workspace_lock' not in entries[0]):
        raise ValueError('check-lock requires a single workspace_lock entry')
    _, locks, stores = graph.workspace_installs(workspace.parent, entries, manifests, local,
                                                applications, restoring=True)
    path = graph.within(workspace.parent, entries[0]['workspace_lock'], 'workspace lock')
    packages.disjoint(next(iter(stores.values())), *roots, *manifests)
    providers = {name: digest for lock in locks.values() for name, digest in lock['providers'].items()}
    result = {'status': 'PASS', 'lock_sha256': manifests[path], 'consumers': sorted(locks),
              'modules': sorted(providers), 'index_checked': False}
    if index_file is not None:
        lock = next(iter(locks.values()))
        _, index = pinned_index(lock['index_url'], lock['index_sha256'], cached=index_file.read_bytes(),
                                offline=True)
        direct = [edge for item in locks.values() for edge in item['contract']['dependencies']]
        resolve_providers(index, direct, providers)
        selected = [index['packages'][sha] for sha in sorted(set(providers.values()))]
        inventory = check_module_inventory(selected, local)
        result.update(index_checked=True, index_sha256=lock['index_sha256'], inventory=inventory,
                      archive_bytes=sum(entry['archive_bytes'] for entry in selected),
                      **{key: selected[0][key] for key in ('target', 'sdk_seal', 'optimization')})
    return result


def previous_lock(path, shared):
    """Validate a historical lock independently of the current source manifests."""
    return validate_previous(json.loads(path.read_bytes(), object_pairs_hook=unique_fields), shared)


def validate_previous(value, shared):
    if not shared:
        return validate_lock(value)
    consumers = value.get('consumers') if isinstance(value, dict) else None
    if not isinstance(consumers, dict) or not consumers:
        raise ValueError('expected a previous shared workspace lock')
    for owner, contract in consumers.items():
        if owner != graph.APP and not packages.NAME.fullmatch(owner.removeprefix(graph.APP + '.')):
            raise ValueError('invalid previous workspace consumer: ' + owner)
        packages.fields(contract, {*packages.MODE, 'dependencies'}, 'previous consumer contract')
        validate_language_mode(contract)
        edges = packages.locks(contract['dependencies'], 'previous consumer')
        if not edges:
            raise ValueError('previous workspace consumer has no imports: ' + owner)
        contract['dependencies'] = edges
    contracts, direct = workspace_contracts({}, consumers)
    return workspace_lock(value, contracts, direct)


def preserve_providers(previous, direct, selected, updates):
    current = {edge['name']: edge['package'] for edge in direct}
    old = previous['providers']
    if len(set(updates)) != len(updates):
        raise ValueError('duplicate --update module')
    for name in updates:
        if name not in current or name not in old:
            raise ValueError('--update requires an existing import in both locks: ' + name)
        if name in selected:
            raise ValueError('choose either --provider or --update for ' + name)
    contracts = (previous['consumers'].values() if 'consumers' in previous else [previous['contract']])
    retained = {}
    for contract in contracts:
        for edge in contract['dependencies']:
            name = edge['name']
            if name not in current or name in selected or name in updates:
                continue
            if edge['package'] != current[name]:
                raise ValueError('package identity changed for ' + name + ', specify --update or --provider')
            retained[name] = old[name]
    return retained


def lock_review(previous, candidate):
    def changes(before, after):
        return {key: {'before': before.get(key), 'after': after.get(key)}
                for key in sorted(before.keys() | after.keys()) if before.get(key) != after.get(key)}

    snapshot = ('index_url', 'index_sha256')
    before, after = previous['providers'], candidate['providers']
    consumers = (changes(previous['consumers'], candidate['consumers']) if 'consumers' in candidate
                 else changes({'consumer': previous['contract']}, {'consumer': candidate['contract']}))
    return {'schema': 'objc3c.registry-lock-review.v1',
            'snapshot_changes': changes({k: previous[k] for k in snapshot}, {k: candidate[k] for k in snapshot}),
            'provider_changes': changes(before, after), 'consumer_changes': consumers,
            'unchanged_modules': sorted(name for name in after if after[name] == before.get(name)),
            'lock': candidate}


def make_lock(application: Path, url: str, pin: str, providers: list, *, resolve: bool = False,
              library: bool = False, consumer: str | None = None, workspace: bool = False,
              index_file: Path | None = None, target: str | None = None,
              sdk_seal: str | None = None, optimization: str | None = None,
              previous: Path | None = None, updates=(), review=False) -> dict:
    if previous is None and (updates or review):
        raise ValueError('--update and --review require --previous-lock')
    if previous is not None and not resolve:
        raise ValueError('--previous-lock requires --resolve')
    if not resolve and any(value is not None for value in (index_file, target, sdk_seal, optimization)):
        raise ValueError('index file and registry build filters require --resolve')
    if sdk_seal is not None:
        packages.check_hash(sdk_seal)
    if workspace or consumer is not None:
        _, _, _, local, applications, _ = graph.workspace_sources(application)
        graph.validate_source_edges(application.resolve(), local, applications, allow_external=True)
    if workspace and consumer is None:
        contracts, direct = workspace_contracts(local, applications)
    elif consumer is not None:
        config = applications.get(consumer) or local.get(consumer)
        if not config:
            raise ValueError('registry lock requires a local consumer: ' + consumer)
        direct = graph.hosted_dependencies(config, local)
        if not direct:
            raise ValueError('consumer has no hosted dependencies: ' + consumer)
    elif library:
        config, _ = source_package(application.resolve(strict=True))
        direct = config['dependencies']
    else:
        config, _, direct = packages.read_consumer(application.resolve(strict=True))
    selected = dict(providers)
    if len(selected) != len(providers):
        raise ValueError('duplicate registry provider')
    shared = workspace and consumer is None
    prior = previous_lock(previous, shared) if previous is not None else None
    retained = preserve_providers(prior, direct, selected, updates) if prior else {}
    if resolve:
        if index_file is None:
            _, index = pinned_index(url, pin)
        else:
            _, index = pinned_index(url, pin, cached=index_file.read_bytes(), offline=True)
        for edge in direct:
            name = edge['name']
            if name in retained:
                entry = index['packages'].get(retained[name])
                if not entry or entry['modules'].get(name) != edge['package']:
                    raise ValueError(f'previous provider unavailable for {name}, specify --update or --provider')
        selected = resolve_providers(index, direct, {**retained, **selected}, target=target,
                                     sdk_seal=sdk_seal, optimization=optimization)
        check_module_inventory((index['packages'][sha] for sha in sorted(set(selected.values()))),
                               local if workspace or consumer is not None else {})
    value = {'index_url': url, 'index_sha256': pin, 'providers': selected}
    if shared:
        candidate = workspace_lock({**value, 'schema': WORKSPACE_LOCK_SCHEMA, 'consumers': contracts},
                                   contracts, direct)
    else:
        candidate = validate_lock({**value, 'schema': LOCK_SCHEMA,
                                   'contract': packages.consumer_contract(config, direct)})
    return lock_review(prior, candidate) if review else candidate


def read_lock(path: Path) -> tuple[dict, str]:
    data = path.read_bytes()
    return validate_lock(json.loads(data, object_pairs_hook=unique_fields)), hashlib.sha256(data).hexdigest()


def restore_workspace(sdk: Path, workspace: Path, *, offline: bool = False, jobs: int = 1, plan_only=False, mirror=None) -> dict:
    """Resolve shared stores once and validate the resulting graph before reporting success."""
    if type(jobs) is not int or jobs < 1:
        raise ValueError('jobs must be a positive integer')
    workspace = workspace.resolve(strict=True)
    data, _, manifests, local, applications, roots = graph.workspace_sources(workspace)
    graph.validate_source_edges(workspace, local, applications, allow_external=True)
    _, contracts, stores = graph.workspace_installs(
        workspace.parent, data.get('binary_packages', []), manifests, local, applications, restoring=True)
    if not contracts:
        raise ValueError('workspace has no registry locks')
    graph.check_contracts(contracts, applications, local)
    batches = {}
    for name, lock in sorted(contracts.items()):
        store = stores[name]
        packages.disjoint(store, *roots, *manifests)
        key = (lock['index_url'], lock['index_sha256'], store)
        requests = batches.setdefault(key, {})
        for edge in lock['contract']['dependencies']:
            signature = lock['providers'][edge['name']]
            requests.setdefault(signature, set()).add((edge['name'], edge['package']))

    # Check every snapshot before the first archive transfer, including later stores.
    by_snapshot = {}
    sdk_data = packages.sdk_identity(sdk.resolve(strict=True))
    # Seed online resolution with local indexes even if their consumers come
    # last. prepare_fetch rechecks every file and enforces offline isolation.
    def missing_index(key):
        _, pin, store = key
        return not (store / '.registry' / (pin + '.json')).is_file()

    for key in sorted(batches, key=missing_index):
        by_snapshot.setdefault(key[:2], []).append(key)

    def prepare_snapshot(keys):
        # Keep stores for a single pin on one worker. Hits seed later misses
        # without a shared mutable cache or duplicate concurrent downloads.
        snapshots, prepared = {}, {}
        for key in keys:
            url, pin, store = key
            requests = {signature: sorted(edges) for signature, edges in sorted(batches[key].items())}
            prepared[key] = prepare_fetch(sdk, url, pin, requests, store, offline=offline,
                                          sdk_data=sdk_data, snapshots=snapshots, mirror=mirror)
        return prepared

    prepared = {}
    for batch in parallel_map(prepare_snapshot, by_snapshot.values(), jobs):
        prepared.update(batch)
    plans = [prepared[key] for key in batches]
    check_module_inventory((entry for plan in plans for entry in plan.entries.values()), local)
    if len({entry['optimization'] for plan in plans for entry in plan.entries.values()}) != 1:
        raise ValueError('workspace packages must share the same optimization')
    if plan_only:
        result = describe_transfers(plans, jobs=jobs)
        if any(packages.digest(path) != signature for path, signature in manifests.items()):
            raise ValueError('workspace manifest or registry lock changed during planning')
        return {**result, 'consumers': sorted(contracts), 'workspace_sha256': manifests[workspace]}
    results = install_plans(plans, jobs=jobs)
    resolved = graph.load_graph(workspace)
    if any(resolved['manifests'].get(path) != signature for path, signature in manifests.items()):
        raise ValueError('workspace manifest or registry lock changed during restore')
    return {'status': 'PASS', 'consumers': sorted(contracts), 'packages': results,
            'workspace_sha256': manifests[workspace], 'selected': resolved['order']}


def restore(sdk: Path, lock_file: Path, store: Path, *, offline: bool = False,
            application: Path | None = None, jobs: int = 1, plan_only=False, mirror=None) -> dict:
    if type(jobs) is not int or jobs < 1:
        raise ValueError('jobs must be a positive integer')
    packages.disjoint(store.resolve(), lock_file.resolve(strict=True))
    value, signature_lock = read_lock(lock_file)
    contract = value['contract']
    if application is not None:
        config, _, direct = packages.read_consumer(application)
        if packages.consumer_contract(config, direct) != contract:
            raise ValueError('consumer dependencies or mode differ from the registry lock')
    requests = {}
    for edge in contract['dependencies']:
        signature = value['providers'][edge['name']]
        requests.setdefault(signature, []).append((edge['name'], edge['package']))
    plan = prepare_fetch(sdk, value['index_url'], value['index_sha256'], requests, store, offline=offline, mirror=mirror)
    if plan_only:
        result = describe_transfers([plan], jobs=jobs)
        if packages.digest(lock_file) != signature_lock:
            raise ValueError('registry lock changed during planning')
        return {**result, 'lock_sha256': signature_lock, 'providers': value['providers']}
    results = install_plans([plan], contract=contract, jobs=jobs)
    if packages.digest(lock_file) != signature_lock:
        raise ValueError('registry lock changed during restore')
    return {'status': 'PASS', 'lock_sha256': signature_lock, 'contract': contract,
            'index_sha256': value['index_sha256'], 'providers': value['providers'], 'packages': results}


def build(sdk: Path, lock_file: Path, store: Path, application: Path, output: Path,
          *, offline: bool = False, execute: bool = True, jobs: int = 1, mirror=None) -> dict:
    if type(jobs) is not int or jobs < 1:
        raise ValueError('jobs must be a positive integer')
    application = application.resolve(strict=True)
    store, output = store.resolve(), output.resolve()
    packages.disjoint(store, application.parent)
    packages.disjoint(output, store, application.parent, sdk.resolve(strict=True), lock_file.resolve(strict=True))
    packages.disjoint(store, sdk.resolve(strict=True), lock_file.resolve(strict=True))
    if mirror is not None:
        packages.disjoint(output, mirror.resolve(strict=True))
    with packages.consumer_output(output) as report_path:
        resolution = restore(sdk, lock_file, store, offline=offline, application=application, jobs=jobs, mirror=mirror)
        primary, *additional = [(Path(row['package']), row['content_sha256']) for row in resolution['packages']]
        return packages.consume(sdk, *primary, application, output, additional=tuple(additional), execute=execute, jobs=jobs,
                                registry_lock=packages.RegistryBuild(lock_file, resolution, report_path))


def mirror_locks(lock_files, directory, *, offline=False, jobs=1, plan_only=False, seeds=(), allow_downloads=False):
    """Collect only pinned media, independently of the host architecture and SDK."""
    if not lock_files or type(jobs) is not int or jobs < 1:
        raise ValueError('mirror requires registry locks and a positive integer worker count')
    directory = directory.resolve()
    if offline and seeds:
        raise ValueError('--offline verifies only the destination, omit it to copy from local mirrors')
    if allow_downloads and not seeds:
        raise ValueError('--allow-downloads requires --from-mirror')
    seeds = tuple(dict.fromkeys(path.resolve(strict=True) for path in seeds))
    packages.disjoint(directory, *seeds)
    if any(not path.is_dir() for path in seeds):
        raise ValueError('expected a directory for each input mirror')
    local_only = bool(seeds) and not allow_downloads
    inputs, locks, sources, transfers = {}, {}, {}, {}
    consumers = []
    for path in lock_files:
        path = path.resolve(strict=True)
        packages.disjoint(directory, path)
        data = path.read_bytes()
        signature = hashlib.sha256(data).hexdigest()
        if inputs.setdefault(path, signature) != signature:
            raise ValueError('registry lock changed during mirroring')
        if signature in locks:
            continue
        value = json.loads(data, object_pairs_hook=unique_fields)
        shared = isinstance(value, dict) and value.get('schema') == WORKSPACE_LOCK_SCHEMA
        value = validate_previous(value, shared)
        contracts = list(value['consumers'].values()) if shared else [value['contract']]
        locks[signature] = (value, contracts)
        sources.setdefault(value['index_sha256'], value['index_url'])

    def resolve(pin):
        name = f'index-{pin}.json'
        for root in (directory, *seeds):
            cached = existing_index(root / name)
            if cached is not None:
                data, index = pinned_index(sources[pin], pin, cached=cached)
                return data, index, 'cached' if root == directory else 'copy'
        data, index = pinned_index(sources[pin], pin, offline=offline or local_only)
        return data, index, 'download'

    snapshots = dict(zip(sources, parallel_map(resolve, sources, jobs), strict=True))
    owners = {}
    for signature, (value, contracts) in locks.items():
        url, pin = value['index_url'], value['index_sha256']
        requests = {}
        for contract in contracts:
            for edge in contract['dependencies']:
                expected = value['providers'][edge['name']]
                requests.setdefault(expected, set()).add((edge['name'], edge['package']))
        entries = select_entries(snapshots[pin][1], requests)
        archives = []
        for expected, entry in entries.items():
            sha = entry['archive_sha256']
            _, prior, metadata = transfers.setdefault(sha, (url, expected, entry))
            if prior != expected or metadata != entry:
                raise ValueError('conflicting registry locks for archive ' + sha)
            archives.append(sha)
            owners.setdefault(sha, set()).add(signature)
        consumers.append((signature, contracts, archives))

    def collect(sha):
        url, expected, entry = transfers[sha]
        archive = mirror_archive(directory, entry)
        if archive.exists() or archive.is_symlink() or (offline and not plan_only):
            return inspect_archive(archive, expected, entry), 'cached'
        for root in seeds:
            source = mirror_archive(root, entry)
            if source.exists() or source.is_symlink():
                if source.is_symlink() or not source.is_file():
                    raise ValueError('missing or invalid registry archive: ' + str(source))
                if plan_only:
                    return inspect_archive(source, expected, entry), 'copy'
                break
        else:
            source = None
            if plan_only:
                return None, 'missing' if local_only else 'download'
            if local_only:
                raise ValueError('missing registry archive in local mirrors: ' + sha)
        archive.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=archive.parent) as temporary:
            staged = Path(temporary) / 'package.zip'
            if source is None:
                inspection = download_archive(url, staged, expected, entry)
            else:
                # Publish independent bytes. A later edit to the source mirror
                # must never change a verified destination archive.
                with source.open('rb') as stream:
                    inspection = receive_archive(stream, staged, expected, entry)
            try:
                os.link(staged, archive)
            except FileExistsError:
                inspection = inspect_archive(archive, expected, entry)
        return inspection, 'copy' if source is not None else 'download'

    names = sorted(transfers)
    collected = dict(zip(names, parallel_map(collect, names, jobs), strict=True))
    pending = []
    for signature, contracts, archives in consumers:
        if any(collected[sha][0] is None for sha in archives):
            pending.append(signature)
            continue
        rows = {}
        for sha in archives:
            inspection = collected[sha][0]
            packages.merge_modules(rows, {row['module']['canonical_name']: row for row in inspection['modules']})
        for contract in contracts:
            packages.consumer_order(rows, contract, contract['dependencies'])
    if any(packages.digest(path) != signature for path, signature in inputs.items()):
        raise ValueError('registry lock changed during mirroring')
    inventory = {'locks': sorted(locks), 'indexes': sorted(snapshots), 'archives': names,
                 'archive_bytes': sum(entry['archive_bytes'] for _, _, entry in transfers.values()),
                 'download_bytes': sum(transfers[sha][2]['archive_bytes'] for sha in names
                                       if collected[sha][1] == 'download')}
    if seeds:
        inventory.update(
            copied_indexes=sorted(pin for pin, (_, _, action) in snapshots.items() if action == 'copy'),
            copied_archives=[sha for sha in names if collected[sha][1] == 'copy'],
            copy_bytes=sum(transfers[sha][2]['archive_bytes'] for sha in names if collected[sha][1] == 'copy'),
            copy_index_bytes=sum(len(data) for data, _, action in snapshots.values() if action == 'copy'),
            download_index_bytes=sum(len(data) for data, _, action in snapshots.values() if action == 'download'))
    if plan_only:
        media = []
        for sha in names:
            _, expected, entry = transfers[sha]
            media.append({'action': collected[sha][1],
                          'content_sha256': expected, 'locks': sorted(owners[sha]), **entry})
        return {'schema': 'objc3c.registry-mirror-plan.v1', 'status': 'PLANNED', **inventory,
                'missing_indexes': sorted(pin for pin, (_, _, action) in snapshots.items() if action != 'cached'),
                'index_bytes': sum(len(data) for data, _, _ in snapshots.values()),
                'missing_index_bytes': sum(len(data) for data, _, action in snapshots.values() if action != 'cached'),
                'pending_contracts': sorted(pending), 'media': media}
    if not offline:
        for data, _, _ in snapshots.values():
            publish_snapshot(directory, data)
    return {'schema': 'objc3c.registry-mirror.v1', 'status': 'PASS', **inventory}
