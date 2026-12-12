"""Assemble the published Linux capability evidence for human review."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .generate_features import PROFILES, generated
from .linux_host import HOSTS
from .qualify_linux_capabilities import (
    BEHAVIOR_FEATURES, BEHAVIOR_OUTPUT, LANGUAGES, OPTIMIZATIONS, RUNTIME,
    behavior_commands, consumer, query_command,
)
from .release_install import SHA256, published_archive, published_installs
from .sdk_example import digest, write_json


def _checked_matrix(rows: list[dict], fields: tuple[str, str], expected: set) -> dict:
    entries = {tuple(row[key] for key in fields): row for row in rows}
    if len(entries) != len(rows) or set(entries) != expected:
        raise ValueError('missing, repeated, or unexpected modes in the installed evidence')
    return entries


def archive_evidence(manifest: dict, host: str, directory: Path, fixture_sha: str) -> dict:
    archive = published_archive(manifest, host)
    catalog, receipt = (directory / file for file in ('catalog.json', 'queries.json'))
    _, rendered = generated(json.loads(catalog.read_bytes()))
    view = json.loads(rendered)
    report = json.loads(receipt.read_bytes())
    bound = {
        'schema': 'objc3c.linux-installed-capability-queries.v1', 'status': 'PASS',
        'target': archive['target'], 'runtime': RUNTIME, 'sdk_seal': archive['seal_sha256'],
        'source_build_id': archive['source_build_id'], 'authority_sha256': view['authority_sha256'],
        'release': {'tag': manifest['tag'], 'revision': manifest['revision'], 'archive_sha256': archive['sha256']},
    }
    if (any(report.get(key) != value for key, value in bound.items()) or
            archive['extension_abi'] != view['extension_abi_revision'] or
            not SHA256.fullmatch(report['compiler_sha256'])):
        raise ValueError(f'{host} feature queries differ from the published archive or catalog')
    target = archive['target']
    stds = dict(LANGUAGES)
    queries = _checked_matrix(report['commands'], ('language', 'profile'),
                              {(language, profile) for language in stds for profile in (*PROFILES, None)})
    sdk = Path(queries['objective-c', None]['argv'][0]).parent.parent
    if not sdk.is_absolute():
        raise ValueError(f'{host} evidence does not identify an installed SDK path')
    for (language, profile), row in queries.items():
        _, features = consumer(view, target, profile)
        if (row['features'] != features or
                row['argv'] != query_command(sdk, target, language, stds[language], profile)):
            raise ValueError(f'{host} capability assertions differ from the selected mode or catalog')

    behavior = report['behavior']
    _, compatibility = consumer(view, target, 'compatibility')
    proved_features = {row['feature'] for row in compatibility if row['advertised']}
    if (behavior['fixture_sha256'] != fixture_sha or behavior['features'] != list(BEHAVIOR_FEATURES) or
            proved_features != set(BEHAVIOR_FEATURES)):
        raise ValueError(f'{host} has no matching behavior witness for all advertised features')
    executions = _checked_matrix(behavior['commands'], ('language', 'optimization'),
                                 {(language, opt) for language in stds for opt in OPTIMIZATIONS})
    for (language, opt), row in executions.items():
        if (row['argv'] != behavior_commands(sdk, target, language, stds[language], opt) or
                row['stdout'] != BEHAVIOR_OUTPUT or not SHA256.fullmatch(row['executable_sha256'])):
            raise ValueError(f'{host} behavior result differs from the selected program or mode')

    return {
        'target': target, 'archive_sha256': archive['sha256'], 'sdk_seal': archive['seal_sha256'],
        'source_build_id': archive['source_build_id'], 'compiler_sha256': report['compiler_sha256'],
        'authority_sha256': view['authority_sha256'], 'catalog_sha256': digest(catalog),
        'receipt_sha256': digest(receipt), 'query_modes': len(queries), 'behavior_modes': len(executions),
        'features': compatibility,
        'clean_install_scopes': {row['distribution']: row['scopes']
                                 for row in published_installs(manifest, host, archive)},
    }


def assemble(manifest: dict, evidence: Path, fixture: Path) -> dict:
    expected = {f'published-capability-queries-{host.removeprefix("linux-")}' for host in HOSTS}
    if {path.name for path in evidence.iterdir()} != expected:
        raise ValueError('installed capability review requires exactly both native Linux archives')
    fixture_sha = digest(fixture)
    archives = {
        host: archive_evidence(manifest, host, evidence / f'published-capability-queries-{host.removeprefix("linux-")}',
                               fixture_sha)
        for host in HOSTS
    }
    if len({row['catalog_sha256'] for row in archives.values()}) != 1:
        raise ValueError('installed archives used different capability catalogs')
    return {'schema': 'objc3c.linux-capability-review.v1', 'status': 'READY_FOR_REVIEW',
            'tag': manifest['tag'], 'revision': manifest['revision'], 'runtime': RUNTIME,
            'fixture_sha256': fixture_sha, 'archives': archives}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('manifest', 'evidence', 'fixture', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if (output.is_relative_to(args.evidence.resolve()) or output in
            (args.fixture.resolve(), args.manifest.resolve())):
        parser.error('review output must be separate from its evidence and inputs')
    output.unlink(missing_ok=True)
    try:
        report = assemble(json.loads(args.manifest.read_bytes()), args.evidence, args.fixture)
        output.parent.mkdir(parents=True, exist_ok=True)
        write_json(output, report)
    except (OSError, KeyError, IndexError, TypeError, ValueError) as error:
        parser.exit(1, f'Cannot assemble Linux capability review: {error}\n')


if __name__ == '__main__':
    main()
