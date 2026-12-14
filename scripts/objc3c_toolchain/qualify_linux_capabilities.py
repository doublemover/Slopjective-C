"""Check the advertised feature queries of an installed Linux SDK."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from itertools import product
from pathlib import Path
import subprocess
import tempfile

if __package__:
    from .generate_features import AUTHORITY, PROFILES, generated
    from .sdk_example import digest, environment, runtime_link_flags, sdk_verification, write_json
else:
    from generate_features import PROFILES, generated
    from sdk_example import digest, environment, runtime_link_flags, sdk_verification, write_json

    AUTHORITY = Path(__file__).with_name('objc3-language-capabilities.json')

LINUX_TARGETS = ('x86_64-unknown-linux-gnu', 'aarch64-unknown-linux-gnu')
RUNTIME = 'gnustep-2.2'
LANGUAGES = (('objective-c', 'c17'), ('objective-c++', 'c++20'))
OPTIMIZATIONS = ('O0', 'O2')
BEHAVIOR_FEATURES = ('defer', 'optionals', 'result', 'throws')
OWNERSHIP = {'arc': '-fobjc-arc', 'mrc': '-fno-objc-arc'}
BEHAVIOR_OUTPUT = ('Some Ok value=42 cleanup=21\n'
                   'None value=0 cleanup=21\n'
                   'Some Err caught_same_error=1 cleanup=21\n')


def consumer(view: dict, target: str, profile: str | None) -> tuple[str, list[dict]]:
    """Build assertions for every canonical spelling and alias in this mode."""
    checks = []

    def require(condition: str, message: str) -> None:
        checks.extend((f'#if !({condition})', f'#error {message}', '#endif'))

    if profile is None:
        require('!defined(__OBJC3__)', 'Objective-C 3 requires opt-in')
    else:
        for macro, expected in (
            ('__OBJC3__', 1),
            ('__OBJC_VERSION__', 3),
            ('__OBJC3_LANGUAGE_REVISION__', view['language_revision']),
            ('__OBJC3_EXTENSION_ABI_REVISION__', view['extension_abi_revision']),
            ('__OBJC3_PROFILE__', PROFILES.index(profile)),
        ):
            require(f'defined({macro}) && {macro} == {expected}', f'{macro} must equal {expected}')

    rows = []
    for feature in view['features']:
        selected = next((item for item in feature['qualified_targets']
                         if (item['triple'], item['runtime'], item['profile']) ==
                         (target, RUNTIME, profile)), None)
        enabled = int(selected is not None)
        spellings = [(feature['public_macro'], feature['feature_query'])]
        spellings.extend((f'__OBJC3_FEATURE_{alias}__', f'objc3_{alias.lower()}')
                         for alias in feature['aliases'])
        for macro, query in spellings:
            if profile is None:
                require(f'!defined({macro})', f'{macro} requires Objective-C 3')
            else:
                require(f'defined({macro}) && {macro} == {enabled}', f'{macro} must equal {enabled}')
            for builtin in ('__has_feature', '__has_extension'):
                require(f'{builtin}({query}) == {enabled}', f'{builtin}({query}) must equal {enabled}')
        rows.append({'feature': feature['name'], 'advertised': bool(enabled),
                     'witnesses': selected['evidence'] if selected else []})
    return '\n'.join([*checks, '']), rows


def query_command(sdk: Path, target: str, language: str, standard: str, profile: str | None) -> list[str]:
    options = ['-fobjc-version=3', '-fobjc3-profile=' + profile] if profile is not None else []
    return [str(sdk / 'bin/clang'), *options, '--no-default-config', '--target=' + target,
            '-x', language, '-std=' + standard, '-fobjc-runtime=' + RUNTIME, '-fsyntax-only', '-Werror', '-']


def behavior_commands(sdk: Path, target: str, language: str, standard: str,
                      optimization: str, ownership: str) -> list[list[str]]:
    return [
        [str(sdk / 'bin/clang'), '--no-default-config', '--target=' + target, '-x', language,
         '-std=' + standard, '-fobjc-version=3', '-fobjc3-profile=compatibility', '-fobjc-runtime=' + RUNTIME,
         OWNERSHIP[ownership], '-fobjc-exceptions', '-Werror', '-' + optimization, '-isystem', str(sdk / 'include'),
         '-c', 'preview-language.objc3', '-o', 'application.o'],
        [str(sdk / 'bin/clang++'), '--no-default-config', '--target=' + target, '-fuse-ld=lld',
         'application.o', '-L' + str(sdk / 'lib'), *runtime_link_flags(sdk),
         '-Wl,-rpath,' + str(sdk / 'lib'), '-o', 'application'],
        ['./application'],
    ]


def execute_behavior(sdk: Path, target: str, source: Path, env: dict) -> dict:
    commands = []
    run_env = {key: value for key, value in env.items() if key != 'LD_LIBRARY_PATH'}
    with tempfile.TemporaryDirectory(prefix='objc3-preview-language-') as temporary:
        work = Path(temporary)
        program = source.read_bytes()
        source_sha = hashlib.sha256(program).hexdigest()
        for language, standard in LANGUAGES:
            for optimization, ownership in product(OPTIMIZATIONS, OWNERSHIP):
                mode = work / f'{language}-{optimization}-{ownership}'
                mode.mkdir()
                (mode / 'preview-language.objc3').write_bytes(program)
                binary = mode / 'application'
                invocations = behavior_commands(sdk, target, language, standard, optimization, ownership)
                for cmd, process_env in zip(invocations, (env, env, run_env), strict=True):
                    result = subprocess.run(cmd, cwd=mode, env=process_env, capture_output=True, text=True)
                    if result.returncode:
                        raise ValueError(f'{language} {optimization} {ownership} behavior command failed: {cmd[0]}\n'
                                         f'{result.stderr}{result.stdout}')
                if result.stdout != BEHAVIOR_OUTPUT or result.stderr:
                    raise ValueError(f'{language} {optimization} {ownership} behavior output differs from the witness')
                commands.append({'language': language, 'optimization': optimization,
                                 'ownership': ownership, 'argv': invocations,
                                 'executable_sha256': digest(binary), 'stdout': result.stdout})
    return {'fixture_sha256': source_sha, 'features': list(BEHAVIOR_FEATURES), 'commands': commands}


def qualify(sdk: Path, authority: Path, output: Path, *, behavior_source: Path | None = None) -> dict:
    sdk, output = sdk.resolve(strict=True), output.resolve()
    if output.is_relative_to(sdk) or sdk.is_relative_to(output):
        raise ValueError('capability report must be disjoint from the sealed SDK')
    if output == authority.resolve() or (behavior_source and output == behavior_source.resolve()):
        raise ValueError('capability report must be separate from its source inputs')
    output.parent.mkdir(parents=True, exist_ok=True)
    output.unlink(missing_ok=True)
    _, rendered = generated(json.loads(authority.read_text(encoding='utf-8')))
    view = json.loads(rendered)
    commands = []
    with sdk_verification(sdk):
        manifest = json.loads((sdk / 'objc3-sdk.json').read_text())
        target = manifest['target']
        if target not in LINUX_TARGETS:
            raise ValueError(f'unsupported Linux SDK capability target: {target}')
        compiler = sdk / 'bin/clang'
        compiler_sha = digest(compiler)
        env = environment(sdk)
        for language, standard in LANGUAGES:
            for profile in (*PROFILES, None):
                program, rows = consumer(view, target, profile)
                cmd = query_command(sdk, target, language, standard, profile)
                result = subprocess.run(cmd, cwd=output.parent, env=env, input=program,
                                        capture_output=True, text=True)
                if result.returncode:
                    raise ValueError(f'{target} {language} {profile or "default"} feature queries failed:\n'
                                     f'{result.stderr}{result.stdout}')
                commands.append({'language': language, 'profile': profile, 'argv': cmd,
                                 'source_sha256': hashlib.sha256(program.encode()).hexdigest(), 'features': rows})
        behavior = None
        if behavior_source is not None:
            _, features = consumer(view, target, 'compatibility')
            if {row['feature'] for row in features if row['advertised']} != set(BEHAVIOR_FEATURES):
                raise ValueError('compatibility catalog differs from the installed behavior witness')
            behavior = execute_behavior(sdk, target, behavior_source, env)
    report = {'schema': 'objc3c.linux-installed-capability-queries.v2', 'status': 'PASS',
              'target': target, 'runtime': RUNTIME, 'sdk_seal': manifest['seal_sha256'],
              'source_build_id': manifest['source_build_id'], 'compiler_sha256': compiler_sha,
              'authority_sha256': view['authority_sha256'], 'effective_uid': os.geteuid(), 'commands': commands}
    if behavior is not None:
        report['behavior'] = behavior
    write_json(output, report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk-root', type=Path, required=True)
    parser.add_argument('--authority', type=Path, default=AUTHORITY)
    parser.add_argument('--behavior-source', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        report = qualify(args.sdk_root, args.authority, args.output, behavior_source=args.behavior_source)
    except subprocess.CalledProcessError as error:
        diagnostic = (error.stderr or b'').decode(errors='replace')
        parser.exit(1, f'SDK verification failed: {error}\n{diagnostic}')
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')
    print(f'{report["target"]} installed capability queries: PASS ({len(report["commands"])} modes)')


if __name__ == '__main__':
    main()
