"""Publish and resolve exact immutable native package locks over static HTTP."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import stat
import tempfile
from urllib.parse import urljoin, urlsplit
from urllib.request import urlopen

if __package__:
    from . import binary_packages as packages
else:
    import binary_packages as packages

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
    parts = urlsplit(url)
    if parts.scheme not in ('https', 'http') or not parts.hostname or parts.username or parts.password or parts.fragment:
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
          store: Path, *, offline: bool = False) -> dict:
    http_url(index_url)
    packages.check_hash(index_sha256)
    packages.check_hash(expected)
    sdk, store = sdk.resolve(strict=True), store.resolve()
    packages.disjoint(store, sdk)
    sdk_data = packages.sdk_identity(sdk)
    cache = store / '.registry'
    if cache.is_symlink():
        raise ValueError('registry index cache directory cannot be a symbolic link')
    cached_index = cache / (index_sha256 + '.json')
    installed = store / expected
    data = existing_index(cached_index)
    index_hit = data is not None
    if not index_hit:
        if offline:
            raise ValueError('offline registry replay requires the pinned index in the cache')
        with registry_response(index_url, 'index') as response:
            data = response.read()
    if hashlib.sha256(data).hexdigest() != index_sha256:
        label = 'cached registry index' if index_hit else 'registry index SHA-256'
        raise ValueError(label + ' differs from the requested lock')
    index = load_index(data)
    entry = index['packages'].get(expected)
    if entry is None:
        raise ValueError('registry does not contain the requested package content lock')
    if (not modules or len({name for name, _ in modules}) != len(modules) or
            any(entry['modules'].get(name) != identity for name, identity in modules)):
        raise ValueError('registry entry does not match the requested module identity locks')
    if entry['target'] != sdk_data['target'] or entry['sdk_seal'] != sdk_data['seal_sha256']:
        raise ValueError('registry entry requires the exact producing SDK seal and target')

    cache_hit = installed.exists() or installed.is_symlink()
    if cache_hit:
        if installed.is_symlink() or not installed.is_dir():
            raise ValueError('cached registry package must be a verified directory')
        verify_entry(packages.inspect(installed, expected, []), entry)
    elif offline:
        raise ValueError('offline registry replay requires the locked package in the cache')
    else:
        store.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.package-fetch-', dir=store.parent) as temporary:
            archive = Path(temporary) / 'package.zip'
            url = urljoin(index_url, 'archives/' + entry['archive_sha256'] + '.zip')
            with archive.open('xb') as target, registry_response(url, 'archive') as response:
                received = 0
                while chunk := response.read(1024 * 1024):
                    received += len(chunk)
                    if received > entry['archive_bytes']:
                        raise ValueError('registry archive exceeds the pinned byte count')
                    target.write(chunk)
            if received != entry['archive_bytes'] or packages.digest(archive) != entry['archive_sha256']:
                raise ValueError('registry archive differs from its size or SHA-256 lock')
            verify_entry(packages.inspect(archive, expected, []), entry)
            packages.install(archive, expected, store)
    if not index_hit:
        cache.mkdir(parents=True, exist_ok=True)
        write_pinned_index(cached_index, data)
    return {'status': 'PASS', 'index_sha256': index_sha256, 'content_sha256': expected,
            'archive_sha256': entry['archive_sha256'], 'package': str(installed), 'cache_hit': cache_hit}
