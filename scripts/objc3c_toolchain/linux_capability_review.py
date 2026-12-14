"""Assemble the published Linux capability evidence for human review."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from .generate_features import PROFILES, generated
from .linux_host import HOSTS
from .qualify_linux_capabilities import (
    BEHAVIOR_FEATURES, BEHAVIOR_OUTPUT, LANGUAGES, OPTIMIZATIONS, OWNERSHIP, RUNTIME,
    behavior_commands, consumer, query_command,
)
from .release_install import SHA256, published_archive, published_installs
from .sdk_example import digest, write_json


def _checked_matrix(rows: list[dict], fields: tuple[str, ...], expected: set) -> dict:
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
        'schema': 'objc3c.linux-installed-capability-queries.v2', 'status': 'PASS',
        'target': archive['target'], 'runtime': RUNTIME, 'sdk_seal': archive['seal_sha256'],
        'source_build_id': archive['source_build_id'], 'authority_sha256': view['authority_sha256'],
        'release': {'tag': manifest['tag'], 'revision': manifest['revision'], 'archive_sha256': archive['sha256']},
    }
    if (any(report.get(key) != value for key, value in bound.items()) or
            archive['extension_abi'] != view['extension_abi_revision'] or
            not SHA256.fullmatch(report['compiler_sha256'])):
        raise ValueError(f'{host} feature queries differ from the published archive or catalog')
    if type(report['effective_uid']) is not int or report['effective_uid'] <= 0:
        raise ValueError(f'{host} requires an unprivileged installed consumer')
    target = archive['target']
    stds = dict(LANGUAGES)
    queries = _checked_matrix(report['commands'], ('language', 'profile'),
                              {(language, profile) for language in stds for profile in (*PROFILES, None)})
    sdk = Path(queries['objective-c', None]['argv'][0]).parent.parent
    if not sdk.is_absolute():
        raise ValueError(f'{host} evidence does not identify an installed SDK path')
    for (language, profile), row in queries.items():
        program, features = consumer(view, target, profile)
        if (row['source_sha256'] != hashlib.sha256(program.encode()).hexdigest() or
                row['features'] != features or
                row['argv'] != query_command(sdk, target, language, stds[language], profile)):
            raise ValueError(f'{host} capability assertions differ from the selected mode or catalog')

    behavior = report['behavior']
    profiles = {
        profile or 'no-opt-in': [feature['feature'] for feature in queries['objective-c', profile]['features']
                                 if feature['advertised']]
        for profile in (*PROFILES, None)
    }
    compatibility = queries['objective-c', 'compatibility']['features']
    proved_features = {row['feature'] for row in compatibility if row['advertised']}
    if (behavior['fixture_sha256'] != fixture_sha or behavior['features'] != list(BEHAVIOR_FEATURES) or
            proved_features != set(BEHAVIOR_FEATURES)):
        raise ValueError(f'{host} has no matching behavior witness for all advertised features')
    if any(enabled for profile, enabled in profiles.items() if profile != 'compatibility'):
        raise ValueError(f'{host} has no installed behavior witness outside compatibility mode')
    executions = _checked_matrix(behavior['commands'], ('language', 'optimization', 'ownership'),
                                 {(language, opt, ownership) for language in stds
                                  for opt in OPTIMIZATIONS for ownership in OWNERSHIP})
    for (language, opt, ownership), row in executions.items():
        if (row['argv'] != behavior_commands(sdk, target, language, stds[language], opt, ownership) or
                row['stdout'] != BEHAVIOR_OUTPUT or not SHA256.fullmatch(row['executable_sha256'])):
            raise ValueError(f'{host} behavior result differs from the selected program or mode')

    return {
        'target': target, 'archive_sha256': archive['sha256'], 'sdk_seal': archive['seal_sha256'],
        'source_build_id': archive['source_build_id'], 'compiler_sha256': report['compiler_sha256'],
        'authority_sha256': view['authority_sha256'], 'catalog_sha256': digest(catalog),
        'receipt_sha256': digest(receipt), 'query_modes': len(queries), 'behavior_modes': len(executions),
        'features': compatibility, 'profiles': profiles, 'effective_uid': report['effective_uid'],
        'executions': [executions[key] for key in sorted(executions)],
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
    return {'schema': 'objc3c.linux-capability-review.v2', 'status': 'READY_FOR_REVIEW',
            'tag': manifest['tag'], 'revision': manifest['revision'], 'runtime': RUNTIME,
            'fixture_sha256': fixture_sha, 'archives': archives}


def summary(report: dict) -> str:
    """Render only validated results. This is evidence, not release approval."""
    lines = [
        '## Installed Linux language evidence',
        '',
        f"Review candidate `{report['tag']}` at `{report['revision']}`. Public claims remain unchanged.",
        '',
        f"Runtime `{report['runtime']}`. The compatibility witness runs in Objective-C C17 and "
        'Objective-C++ C++20 under ARC and manual reference counting at O0 and O2.',
        '',
        '| Target | Consumer UID | Query modes | Executions | Archive SHA-256 |',
        '| --- | ---: | ---: | ---: | --- |',
    ]
    for host in HOSTS:
        row = report['archives'][host]
        lines.append(f"| `{row['target']}` | {row['effective_uid']} | {row['query_modes']} | "
                     f"{row['behavior_modes']} | `{row['archive_sha256']}` |")
    lines += ['', '| Profile | Advertised features |', '| --- | --- |']
    first = report['archives'][next(iter(HOSTS))]
    for profile in (*PROFILES, 'no-opt-in'):
        enabled = first['profiles'][profile]
        lines.append(f"| {profile} | {', '.join(enabled) or 'None'} |")
    excluded = [row['feature'] for row in first['features'] if not row['advertised']]
    lines += [
        '', '### Observed compatibility behavior', '',
        '- Optional and Result matching select Some and Ok with value 42, None with value 0, '
        'and Err with the checked code 7.',
        '- The checked throw and catch preserve the original error object.',
        '- Nested defer blocks run inner first on both returns and the checked error exit.',
        '', '```text', BEHAVIOR_OUTPUT.rstrip(), '```', '',
        f"Excluded features include {', '.join(excluded) or 'none'}. "
        'The scalar witness does not establish resource ownership across package boundaries '
        'or full Core conformance.', '',
        f"Fixture SHA-256 `{report['fixture_sha256']}`. The evidence bundle contains the source, "
        'catalogs, commands, executable digests and installation identities.', '',
    ]
    return '\n'.join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('manifest', 'evidence', 'fixture', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--print-summary', action='store_true', help='Print the verified Markdown review')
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
        if args.print_summary:
            print(summary(report), end='')
    except (OSError, KeyError, IndexError, TypeError, ValueError) as error:
        parser.exit(1, f'Cannot assemble Linux capability review: {error}\n')


if __name__ == '__main__':
    main()
