from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Barrier, Lock

import pytest

from scripts.objc3c_toolchain.source_graph import APP, _build_nodes, build_graph, load_graph, source_inputs, validate_exports, locks, workspace_plan


@pytest.mark.parametrize('values', [None, [], [''], ['*', 'answer'], ['x', 'x'],
                                   ['space name'], [7], ['x\n'], ['x' * 257]])
def test_rejects_invalid_export_policies(values):
    with pytest.raises(ValueError, match='exports'):
        validate_exports(values)


def test_export_selection_is_canonical():
    assert validate_exports(['answer', 'API']) == ['API', 'answer']
    assert validate_exports(['*']) == ['*']


def test_export_policy_supports_large_library_boundaries():
    names = ['export_' + str(index) for index in range(4096)]
    assert validate_exports(names) == sorted(names)
    with pytest.raises(ValueError, match='exports'):
        validate_exports([*names, 'one_too_many'])

FIXTURE = Path(__file__).resolve().parents[1] / 'clang_foundation/source_graph'


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "sources with spaces 'and quotes"
    shutil.copytree(FIXTURE, root)
    return root / 'workspace.json'


def edit(path, action):
    data = json.loads(path.read_text())
    action(data)
    path.write_text(json.dumps(data))


def test_resolves_locked_diamond_once_in_dependency_order(workspace):
    graph = load_graph(workspace)
    assert graph['order'] == ['fixture.Leaf', 'fixture.Left', 'fixture.Right', 'fixture.Top']
    assert graph['packages']['fixture.Left']['dependencies'][0]['visibility'] == 'public'
    assert graph['packages']['fixture.Right']['dependencies'][0]['visibility'] == 'private'


def test_workspace_plan_reports_the_locked_graph_without_sdk_or_build_products(workspace, tmp_path):
    unused = workspace.parent / 'unused'
    shutil.copytree(workspace.parent / 'leaf', unused)
    unused_manifest = unused / 'package.json'
    edit(unused_manifest, lambda data: data.update(name='fixture.Unused', package='unused-v1'))
    edit(workspace, lambda data: data['packages'].append('unused/package.json'))
    repo = Path(__file__).resolve().parents[2]
    arguments = ['--workspace', str(workspace), '--plan', '--sdk-root', str(tmp_path / 'absent')]
    result = subprocess.run([sys.executable, '-B', '-m', 'scripts.objc3c_toolchain', 'build-packages',
                             *arguments], cwd=repo, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report == workspace_plan(workspace)
    assert report['selected'] == ['fixture.Leaf', 'fixture.Left', 'fixture.Right', 'fixture.Top']
    assert report['unused'] == ['fixture.Unused']
    assert report['readiness_stages'] == [
        ['fixture.Leaf'], ['fixture.Left', 'fixture.Right'], ['fixture.Top'], [APP]]
    assert report['packages']['fixture.Unused']['manifest'] == 'unused/package.json'
    assert report['packages']['fixture.Right']['dependencies'][0]['visibility'] == 'private'
    assert report['application']['visible_imports'] == ['fixture.Leaf', 'fixture.Left', 'fixture.Top']
    assert report['packages']['fixture.Top']['visible_imports'] == [
        'fixture.Leaf', 'fixture.Left', 'fixture.Right']
    assert report['packages']['fixture.Top']['reexports'] == ['fixture.Leaf', 'fixture.Left']
    assert report['packages']['fixture.Right']['visible_imports'] == ['fixture.Leaf']
    assert report['packages']['fixture.Right']['reexports'] == []
    assert report['packages']['fixture.Unused']['visible_imports'] == []
    assert report['manifests']['unused/package.json'] == hashlib.sha256(unused_manifest.read_bytes()).hexdigest()
    unsigned = {key: value for key, value in report.items() if key != 'plan_sha256'}
    assert report['plan_sha256'] == hashlib.sha256(json.dumps(unsigned, sort_keys=True,
        separators=(',', ':')).encode()).hexdigest()
    assert not (tmp_path / 'absent').exists()
    assert sorted(path.name for path in workspace.parent.iterdir()) == [
        'app', 'leaf', 'left', 'pch', 'right', 'top', 'unused', 'workspace.json']

    moved = tmp_path / 'relocated'
    workspace.parent.rename(moved)
    assert workspace_plan(moved / workspace.name) == report
    edit(moved / 'unused/package.json', lambda data: data.update(dependencies=[
        {'name': 'fixture.Leaf', 'package': 'stale-v0', 'visibility': 'private'}]))
    with pytest.raises(ValueError, match=r"fixture.Unused -> fixture.Leaf \(unused/package.json\), expected 'stale-v0', declared 'leaf-v1'"):
        workspace_plan(moved / workspace.name)
    edit(moved / 'unused/package.json', lambda data: data.update(dependencies=[], standard='c++23'))
    with pytest.raises(ValueError, match='unsupported standard'):
        workspace_plan(moved / workspace.name)


def test_workspace_cycle_reports_every_edge_independently_of_manifest_order(workspace):
    edit(workspace.parent / 'leaf/package.json', lambda data: data.update(dependencies=[
        {'name': 'fixture.Top', 'package': 'top-v1', 'visibility': 'private'}]))
    error = r'cyclic source-package dependency: fixture.Leaf -> fixture.Top -> fixture.Left -> fixture.Leaf'
    with pytest.raises(ValueError, match=error) as failure:
        workspace_plan(workspace)
    assert 'leaf/package.json imports fixture.Top (top-v1, private)' in str(failure.value)
    assert 'top/package.json imports fixture.Left' in str(failure.value)
    assert 'left/package.json imports fixture.Leaf' in str(failure.value)
    edit(workspace, lambda data: data['packages'].reverse())
    with pytest.raises(ValueError, match=error):
        workspace_plan(workspace)


@pytest.mark.parametrize('fail', [False, True])
def test_package_workers_overlap_only_ready_nodes_and_join_on_failure(workspace, fail):
    graph = load_graph(workspace)
    configs = {name: graph['packages'][name] for name in graph['order']}
    configs[APP] = graph['application']
    siblings = {'fixture.Left', 'fixture.Right'}
    barrier = Barrier(2, timeout=5)
    lock = Lock()
    started, finished = [], set()

    def compile_node(name, config, imports):
        with lock:
            started.append(name)
            expected = {dep['name'] for dep in config['dependencies']}
            assert expected <= finished
            assert imports == {dep: f'identity-{dep}' for dep in expected}
        if name in siblings:
            barrier.wait()
        if fail and name == 'fixture.Left':
            raise ValueError('left provider failed')
        with lock:
            finished.add(name)
        return {}, f'identity-{name}', ()

    if fail:
        with pytest.raises(ValueError, match='left provider failed'):
            _build_nodes(configs, compile_node, 2)
        assert set(started) == {'fixture.Leaf', *siblings}
        assert finished == {'fixture.Leaf', 'fixture.Right'}
    else:
        assert list(_build_nodes(configs, compile_node, 2)) == list(configs)
        assert started[0] == 'fixture.Leaf'
        assert set(started[1:3]) == siblings
        assert started[3:] == ['fixture.Top', APP]


@pytest.mark.parametrize('jobs', [0, -1, True, 1.5])
def test_package_workers_require_a_positive_integer(workspace, tmp_path, jobs):
    with pytest.raises(ValueError, match='positive integer'):
        build_graph(tmp_path / 'sdk', workspace, tmp_path / 'build', jobs=jobs)


@pytest.mark.parametrize('case,match', [
    ('unknown', 'identity lock'), ('identity', 'identity lock'), ('ownership', 'ownership lock'),
    ('cycle', 'cyclic'), ('duplicate', 'duplicate'), ('unknown-field', 'expected fields'),
    ('visibility', 'dependency lock'), ('app-overlap', 'source roots'),
    ('root-overlap', 'source roots'), ('escape', 'inside'),
])
def test_graph_rejects_invalid_locks_and_source_boundaries(workspace, tmp_path, case, match):
    top = workspace.parent / 'top/package.json'
    if case == 'unknown':
        edit(top, lambda data: data['dependencies'][0].update(name='fixture.Absent'))
    elif case == 'identity':
        edit(top, lambda data: data['dependencies'][0].update(package='wrong'))
    elif case == 'ownership':
        edit(top, lambda data: data.update(ownership='mrc'))
    elif case == 'cycle':
        edit(workspace.parent / 'leaf/package.json', lambda data: data['dependencies'].append(
            {'name':'fixture.Top', 'package':'top-v1', 'visibility':'private'}))
    elif case == 'duplicate':
        edit(workspace, lambda data: data['packages'].append('top/package.json'))
    elif case == 'unknown-field':
        edit(top, lambda data: data.update(fetch='https://example.invalid'))
    elif case == 'visibility':
        edit(top, lambda data: data['dependencies'][0].update(visibility='automatic'))
    elif case == 'app-overlap':
        edit(workspace, lambda data: data['application'].update(root='top'))
    elif case == 'root-overlap':
        nested = top.parent / 'nested'
        nested.mkdir()
        shutil.copyfile(top, nested / 'package.json')
        shutil.copyfile(top.parent / 'module.m', nested / 'module.m')
        edit(nested / 'package.json', lambda data: data.update(name='fixture.Nested'))
        edit(workspace, lambda data: data['packages'].append('top/nested/package.json'))
    elif case == 'escape':
        external = tmp_path / 'external.m'
        external.write_text('int escaped;')
        (top.parent / 'module.m').unlink()
        (top.parent / 'module.m').symlink_to(external)
    with pytest.raises(ValueError, match=match):
        load_graph(workspace)


def test_only_application_closure_is_built(workspace):
    edit(workspace, lambda data: data['application']['dependencies'].__setitem__(0,
         {'name':'fixture.Leaf', 'package':'leaf-v1', 'visibility':'private'}))
    assert load_graph(workspace)['order'] == ['fixture.Leaf']


def test_declaration_order_does_not_change_dependency_order(workspace):
    expected = load_graph(workspace)['order']
    edit(workspace, lambda data: data['packages'].reverse())
    assert load_graph(workspace)['order'] == expected


def test_unused_package_lock_is_still_validated(workspace):
    edit(workspace, lambda data: data['application']['dependencies'].__setitem__(0,
         {'name':'fixture.Leaf', 'package':'leaf-v1', 'visibility':'private'}))
    edit(workspace.parent / 'top/package.json', lambda data: data['dependencies'][0].update(package='wrong'))
    with pytest.raises(ValueError, match='identity lock'):
        load_graph(workspace)


def test_package_sources_keep_the_qualified_objective_c_boundary(workspace):
    root = workspace.parent / 'leaf'
    (root / 'other.c').write_text('int value;')
    edit(root / 'package.json', lambda data: data.update(source='other.c'))
    with pytest.raises(ValueError, match='Objective-C'):
        load_graph(workspace)


def test_source_content_and_membership_invalidate_preserved_timestamps(workspace):
    import os
    root = workspace.parent / 'leaf'
    path = root / 'module.m'
    original = source_inputs(root)
    stamp = path.stat()
    path.write_text(path.read_text() + '\n// changed\n')
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert source_inputs(root) != original
    (root / 'shadow.h').write_text('')
    assert str(root / 'shadow.h') in source_inputs(root)


def test_source_directory_links_are_rejected(workspace):
    root = workspace.parent / 'leaf'
    (root / 'alias').symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError, match='directory links'):
        source_inputs(root)


def test_output_cannot_modify_a_source_root(workspace, tmp_path):
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    with pytest.raises(ValueError, match='separate'):
        build_graph(sdk, workspace, workspace.parent / 'leaf/build')


def test_output_also_protects_unselected_source_roots(workspace, tmp_path):
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    edit(workspace, lambda data: data['application']['dependencies'].__setitem__(0,
         {'name':'fixture.Leaf', 'package':'leaf-v1', 'visibility':'private'}))
    with pytest.raises(ValueError, match='separate'):
        build_graph(sdk, workspace, workspace.parent / 'right/build')


def test_standalone_builder_does_not_write_bytecode_into_sdk(tmp_path):
    import os
    import subprocess
    import sys
    helper_root = Path(__file__).resolve().parents[2] / 'scripts/objc3c_toolchain'
    for source, destination in [('source_graph.py', 'build.py'), ('sdk_example.py', 'sdk_example.py')]:
        shutil.copyfile(helper_root / source, tmp_path / destination)
    environment = dict(os.environ)
    environment.pop('PYTHONDONTWRITEBYTECODE', None)
    result = subprocess.run([sys.executable, str(tmp_path / 'build.py'), '--help'],
                            env=environment, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / '__pycache__').exists()


def set_mode(workspace, language, standard, ownership):
    suffix = {'objective-c': '.m', 'objective-c++': '.mm', 'c++': '.cpp'}[language]
    for manifest in workspace.parent.glob('*/package.json'):
        data = json.loads(manifest.read_text())
        old = manifest.parent / data['source']
        new = old.with_suffix(suffix)
        if old != new:
            old.rename(new)
        data.update(language=language, standard=standard, ownership=ownership, provider_ownership=ownership, source=new.name)
        manifest.write_text(json.dumps(data))
    data = json.loads(workspace.read_text())
    old = workspace.parent / data['application']['root'] / data['application']['source']
    new = old.with_suffix(suffix)
    if old != new:
        old.rename(new)
    data['application'].update(language=language, standard=standard, ownership=ownership, source=new.name)
    workspace.write_text(json.dumps(data))


@pytest.mark.parametrize('language,standard,ownership', [
    ('objective-c', 'c17', 'arc'), ('objective-c', 'c17', 'mrc'),
    ('objective-c++', 'c++20', 'arc'), ('objective-c++', 'c++20', 'mrc'),
    ('objective-c++', 'c++23', 'arc'), ('objective-c++', 'c++23', 'mrc'),
    ('c++', 'c++20', 'none'), ('c++', 'c++23', 'none'),
])
def test_explicit_language_and_standard_modes_resolve_the_diamond(workspace, language, standard, ownership):
    set_mode(workspace, language, standard, ownership)
    graph = load_graph(workspace)
    assert len(graph['order']) == 4
    assert all(graph['packages'][name]['language'] == language and
               graph['packages'][name]['standard'] == standard for name in graph['order'])
    assert graph['application']['ownership'] == ownership


@pytest.mark.parametrize('case,match', [
    ('old-workspace', 'schema'), ('old-package', 'identity'), ('missing-mode', 'expected fields'),
    ('unknown-language', 'source language'), ('malformed-language', 'source language'),
    ('old-standard', 'standard'), ('cpp-arc', 'ownership'),
    ('language-edge', 'language lock'), ('standard-edge', 'standard lock'),
])
def test_mode_cutover_and_incompatible_edges_fail_before_compilation(workspace, case, match):
    leaf = workspace.parent / 'leaf/package.json'
    if case == 'old-workspace':
        edit(workspace, lambda data: data.update(schema='objc3c.source-workspace.v3'))
    elif case == 'old-package':
        edit(leaf, lambda data: data.update(schema='objc3c.source-package.v3'))
    elif case == 'missing-mode':
        edit(leaf, lambda data: data.pop('language'))
    elif case == 'unknown-language':
        edit(leaf, lambda data: data.update(language='automatic'))
    elif case == 'malformed-language':
        edit(leaf, lambda data: data.update(language=[]))
    elif case == 'old-standard':
        set_mode(workspace, 'c++', 'c++17', 'none')
    elif case == 'cpp-arc':
        set_mode(workspace, 'c++', 'c++20', 'arc')
    elif case == 'language-edge':
        source = leaf.parent / 'module.m'
        source.rename(source.with_suffix('.mm'))
        edit(leaf, lambda data: data.update(source='module.mm', language='objective-c++', standard='c++20'))
    elif case == 'standard-edge':
        set_mode(workspace, 'objective-c++', 'c++20', 'arc')
        edit(leaf, lambda data: data.update(standard='c++23'))
    with pytest.raises(ValueError, match=match):
        load_graph(workspace)


def test_parallel_graph_failure_replaces_a_stale_receipt_and_joins_cases(tmp_path, monkeypatch):
    from scripts.objc3c_toolchain import qualify_source_graph

    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    output = tmp_path / 'evidence'
    output.mkdir()
    (output / 'qualification.json').write_text('{"status":"PASS"}')
    completed = []

    def case(sdk, output, language, standard, ownership, optimization):
        completed.append((language, standard, ownership, optimization))
        if language == 'objective-c' and ownership == 'arc' and optimization == 'O0':
            raise ValueError('real compiler gate failed; see compile.log')
        return [], []

    monkeypatch.setattr(qualify_source_graph, 'qualify_case', case)
    with pytest.raises(ValueError, match='qualification failed'):
        qualify_source_graph.qualify(sdk, output, jobs=2)
    report = json.loads((output / 'qualification.json').read_text())
    assert report['status'] == 'FAIL' and len(report['failures']) == 1
    assert len(completed) == 16
    assert 'compile.log' in report['failures'][0]['error']


def test_explicit_projection_keeps_consumer_mode_and_records_provider_mode(workspace):
    edit(workspace.parent / 'leaf/package.json', lambda d: d.update(provider_ownership='mrc'))
    graph = load_graph(workspace)
    leaf = graph['packages']['fixture.Leaf']
    assert leaf['ownership'] == 'arc' and leaf['provider_ownership'] == 'mrc'
    assert graph['application']['ownership'] == 'arc'


@pytest.mark.parametrize('provider', ['automatic', None, True, 'none'])
def test_provider_ownership_requires_a_supported_explicit_mode(workspace, provider):
    edit(workspace.parent / 'leaf/package.json', lambda d: d.update(provider_ownership=provider))
    with pytest.raises(ValueError, match='provider ownership'):
        load_graph(workspace)


def test_projected_provider_rejects_a_dependency_closure(workspace):
    edit(workspace.parent / 'top/package.json', lambda d: d.update(provider_ownership='mrc'))
    with pytest.raises(ValueError, match='closed provider'):
        load_graph(workspace)


@pytest.mark.parametrize('groups', [None, [], [''], ['*'], ['Two Words'], ['a', 'a'],
                                      ['x' * 65], ['é'], [1], [{}], ['a'] * 65])
def test_spi_dependency_grants_are_bounded(groups):
    with pytest.raises(ValueError, match='SPI'):
        locks([{'name': 'Example', 'package': 'v1', 'visibility': 'private', 'spi': groups}], 'test')


def test_spi_grants_are_canonical_without_mutating_the_lock():
    edge = {'name': 'Example', 'package': 'v1', 'visibility': 'public', 'spi': ['Testing', 'Diagnostics']}
    canonical = locks([edge], 'test')
    assert canonical[0]['spi'] == ['Diagnostics', 'Testing']
    assert edge['spi'] == ['Testing', 'Diagnostics']
    assert canonical != [edge]


@pytest.mark.parametrize('case', ['optional', 'shadow', 'include-next'])
def test_fresh_header_discovery_detects_changes_outside_source_root(tmp_path, case):
    import os
    from scripts.objc3c_toolchain.source_graph import discover_lookup
    compiler = shutil.which('clang')
    if not compiler:
        pytest.skip('header discovery control requires Clang')
    sdk = tmp_path / 'sdk'
    (sdk / 'bin').mkdir(parents=True)
    (sdk / 'bin/clang').symlink_to(compiler)
    source = tmp_path / 'source/main.cpp'
    source.parent.mkdir()
    external = tmp_path / 'external'
    earlier, later = external / 'earlier', external / 'later'
    earlier.mkdir(parents=True)
    later.mkdir()
    if case == 'optional':
        source.write_text('#if __has_include("optional.h")\n#include "optional.h"\n#else\nint answer = 40;\n#endif\n')
        new = earlier / 'optional.h'
    elif case == 'shadow':
        source.write_text('#include "value.h"\n')
        (later / 'value.h').write_text('int answer = 40;\n')
        new = earlier / 'value.h'
    else:
        source.write_text('#include "value.h"\n')
        (earlier / 'value.h').write_text('#include_next "optional.h"\n')
        # Create a third, lower-priority root to witness include_next shadowing.
        final = external / 'final'
        final.mkdir()
        (final / 'optional.h').write_text('int answer = 40;\n')
        new = later / 'optional.h'
    flags = ['-std=c++20', '-I'+str(earlier), '-I'+str(later)]
    if case == 'include-next':
        flags.append('-I'+str(final))
    flags += ['-MD', '-MF', str(tmp_path / 'unused.d')]
    config = {'input': source, 'language': 'c++', 'ownership': 'none'}
    output = tmp_path / 'build'
    output.mkdir()
    def lookup():
        return discover_lookup(sdk, config, flags, 'x86_64-unknown-linux-gnu', output, output, os.environ)
    before = lookup()
    assert lookup() == before
    new.write_text('int answer = 42;\n')
    after = lookup()
    assert after != before
    assert str(new) in after[str(source)]['dependencies']
    assert lookup() == after
    new.unlink()
    assert lookup() == before


def test_transitive_interface_lookup_replays_virtual_aliases_with_stable_dependencies(tmp_path):
    import os
    from scripts.objc3c_toolchain.source_graph import discover_lookup
    compiler = shutil.which('clang')
    if not compiler:
        pytest.skip('interface lookup control requires Clang')
    sdk = tmp_path / 'sdk'
    (sdk / 'bin').mkdir(parents=True)
    (sdk / 'bin/clang').symlink_to(compiler)
    source = tmp_path / 'main.cpp'
    source.write_text('int main() { return 0; }\n')
    external = tmp_path / "interfaces with 'quotes"
    leaf, left, top = [external / name / (name+'.objc3i') for name in ('Leaf', 'Left', 'Top')]
    for path in (leaf, left, top):
        path.parent.mkdir(parents=True)
    header = external / 'definition.h'
    header.write_text('#define ANSWER 40\n')
    leaf.write_text('#pragma once\n#include "'+str(header)+'"\nint leaf = ANSWER;\n')
    left.write_text('#include "__objc3_imports/m-'+b'Leaf'.hex()+'.objc3i"\n')
    top.write_text('#include "__objc3_imports/m-'+b'Left'.hex()+'.objc3i"\n')
    output = tmp_path / 'build'
    output.mkdir()
    config = {'input': source, 'language': 'c++', 'ownership': 'none'}
    def lookup():
        return discover_lookup(sdk, config, ['-std=c++20', '-MD'], 'x86_64-unknown-linux-gnu',
                               output, output, os.environ, interfaces=[leaf, left, top])
    before = lookup()
    assert lookup() == before
    assert {str(leaf), str(left), str(top), str(header)} <= set(before[str(top)]['dependencies'])
    assert all('.lookup-' not in path for row in before.values() for path in row['dependencies'])
    header.write_text('#define ANSWER 42\n')
    assert lookup() != before


def test_locked_metaprogramming_is_a_content_sensitive_source_input(workspace):
    import os
    from scripts.objc3c_toolchain.source_graph import metaprogramming_inputs
    root = workspace.parent / 'leaf'
    (root / 'meta').mkdir()
    manifest = root / 'meta/objc3-meta.json'
    manifest.write_text('{}')
    lock = root / 'meta.lock'
    lock.write_text('{}')
    edit(root / 'package.json', lambda data: data.update(
        metaprogramming={'packages': ['meta/objc3-meta.json'], 'lock': 'meta.lock'}))
    config = load_graph(workspace)['packages']['fixture.Leaf']
    assert metaprogramming_inputs(config, root) == [manifest, lock]
    original = source_inputs(root)
    stamp = manifest.stat()
    manifest.write_text('{"changed":true}')
    os.utime(manifest, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert source_inputs(root) != original


@pytest.mark.parametrize('case', ['duplicate', 'escape', 'unknown', 'empty', 'lock-alias', 'cpp'])
def test_metaprogramming_locks_keep_source_graph_boundaries(workspace, case):
    from scripts.objc3c_toolchain.source_graph import metaprogramming_inputs
    root = workspace.parent / 'leaf'
    (root / 'objc3-meta.json').write_text('{}')
    (root / 'meta.lock').write_text('{}')
    config = {'language': 'objective-c', 'metaprogramming': {
        'packages': ['objc3-meta.json'], 'lock': 'meta.lock'}}
    value = config['metaprogramming']
    if case == 'duplicate':
        value['packages'] *= 2
    elif case == 'escape':
        value['lock'] = '../workspace.json'
    elif case == 'unknown':
        value['ambient_search'] = True
    elif case == 'empty':
        value['packages'] = []
    elif case == 'lock-alias':
        value['lock'] = 'objc3-meta.json'
    elif case == 'cpp':
        config['language'] = 'c++'
    with pytest.raises(ValueError):
        metaprogramming_inputs(config, root)


def test_library_plan_selects_exact_products_without_an_application(workspace):
    data = json.loads(workspace.read_text())
    del data['application']
    shutil.rmtree(workspace.parent / 'app')
    data['libraries'] = [{'name': 'fixture.Right', 'package': 'right-v1'},
                         {'name': 'fixture.Left', 'package': 'left-v1'}]
    workspace.write_text(json.dumps(data))
    plan = workspace_plan(workspace)
    assert plan['application'] is None
    assert plan['libraries'] == {'fixture.Left': 'left-v1', 'fixture.Right': 'right-v1'}
    assert plan['selected'] == ['fixture.Leaf', 'fixture.Left', 'fixture.Right']
    assert plan['unused'] == ['fixture.Top']
    assert plan['readiness_stages'] == [['fixture.Leaf'], ['fixture.Left', 'fixture.Right']]
    data['libraries'].reverse()
    workspace.write_text(json.dumps(data))
    assert workspace_plan(workspace)['selected'] == plan['selected']


@pytest.mark.parametrize('libraries, diagnostic', [
    ([], 'nonempty'), (None, 'nonempty'), ({}, 'nonempty'),
    ([{'name': 'fixture.Top'}], 'expected fields'),
    ([{'name': 'fixture.Top', 'package': 'stale'}], 'identity lock'),
    ([{'name': 'Absent', 'package': 'absent'}], 'identity lock'),
    ([{'name': 'fixture.Left', 'package': 'left-v1'}] * 2, 'duplicate library'),
])
def test_library_products_reject_partial_or_invalid_roots(workspace, libraries, diagnostic):
    data = json.loads(workspace.read_text())
    del data['application']
    data['libraries'] = libraries
    workspace.write_text(json.dumps(data))
    with pytest.raises(ValueError, match=diagnostic):
        workspace_plan(workspace)


def test_library_and_application_roots_are_mutually_exclusive(workspace):
    edit(workspace, lambda data: data.update(libraries=[{'name': 'fixture.Top', 'package': 'top-v1'}]))
    with pytest.raises(ValueError, match='expected fields'):
        workspace_plan(workspace)


@pytest.fixture
def applications(workspace):
    data = json.loads(workspace.read_text())
    app = data.pop('application')
    data['applications'] = {}
    for name in ('Right', 'Left'):
        shutil.copytree(workspace.parent / 'app', workspace.parent / ('client' + name))
        data['applications'][name] = {
            **app, 'root': 'client' + name,
            'dependencies': [{'name': 'fixture.' + name, 'package': name.lower() + '-v1', 'visibility': 'private'}]}
    workspace.write_text(json.dumps(data))
    return workspace


def test_named_product_plan_separates_links_and_imports(applications):
    plan = workspace_plan(applications)
    assert plan['selected'] == ['fixture.Leaf', 'fixture.Left', 'fixture.Right']
    assert plan['unused'] == ['fixture.Top']
    assert plan['readiness_stages'] == [['fixture.Leaf'], ['fixture.Left', 'fixture.Right'],
                                        ['@application.Left', '@application.Right']]
    assert plan['applications']['Right']['visible_imports'] == ['fixture.Right']
    assert plan['applications']['Left']['visible_imports'] == ['fixture.Leaf', 'fixture.Left']
    assert plan['applications']['Right']['link_order'] == ['fixture.Leaf', 'fixture.Right']
    assert plan == workspace_plan(applications, products=('Right', 'Left'))
    subset = workspace_plan(applications, products=('Left',))
    assert list(subset['applications']) == ['Left']
    assert subset['selected'] == ['fixture.Leaf', 'fixture.Left']
    assert subset['plan_sha256'] != plan['plan_sha256']


@pytest.mark.parametrize('names', [('Left', 'Left'), ('Absent',), ('fixture.Leaf',), ('../app',)])
def test_product_selection_requires_declared_unique_roots(applications, names):
    with pytest.raises(ValueError, match='unknown or duplicate product'):
        workspace_plan(applications, products=names)


@pytest.mark.parametrize('name', ['', '.', '..', 'foo/bar', '@application', 'Example..Tool', 'Example.'])
def test_named_products_require_valid_identifiers(applications, name):
    edit(applications, lambda data: data['applications'].update({name: data['applications'].pop('Right')}))
    with pytest.raises(ValueError, match='invalid application product'):
        load_graph(applications)


def test_duplicate_named_products_are_diagnosed_before_json_overwrite(applications):
    applications.write_text(applications.read_text().replace('"applications": {', '"applications": {"Right": {},'))
    with pytest.raises(ValueError, match='duplicate manifest key: Right'):
        workspace_plan(applications)


def test_unselected_products_are_validated_and_protected(applications, tmp_path):
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    with pytest.raises(ValueError, match='separate'):
        build_graph(sdk, applications, applications.parent / 'clientRight/out', products=('Left',))
    edit(applications, lambda data: data['applications']['Right']['dependencies'][0].update(package='wrong'))
    with pytest.raises(ValueError, match='@application.Right -> fixture.Right'):
        workspace_plan(applications, products=('Left',))


def test_library_selection_keeps_only_its_transitive_closure(workspace):
    data = json.loads(workspace.read_text())
    del data['application']
    data['libraries'] = [{'name': 'fixture.Left', 'package': 'left-v1'},
                         {'name': 'fixture.Right', 'package': 'right-v1'}]
    workspace.write_text(json.dumps(data))
    plan = workspace_plan(workspace, products=('fixture.Right',))
    assert plan['libraries'] == {'fixture.Right': 'right-v1'}
    assert plan['selected'] == ['fixture.Leaf', 'fixture.Right']


def test_sibling_link_failure_preserves_previous_executables_and_never_runs(tmp_path, monkeypatch):
    from scripts.objc3c_toolchain import source_graph
    keys = ('@application.First', '@application.Second')
    directories = {name: tmp_path / name for name in (*keys, 'Shared')}
    for directory in directories.values():
        directory.mkdir()
        (directory / 'application.bin').write_bytes(b'prior build')
    barrier = Barrier(2)

    def link(command, **kwargs):
        assert '-fuse-ld=lld' in command
        candidate = Path(command[-1])
        assert str(directories['Shared'] / 'module.o') in command
        assert str(directories[candidate.name] / 'module.o') in command
        barrier.wait(timeout=10)
        candidate.write_bytes(b'new')
        return subprocess.CompletedProcess(command, int(candidate.name == keys[1]))

    monkeypatch.setattr(source_graph.subprocess, 'run', link)
    with pytest.raises(subprocess.CalledProcessError):
        source_graph.link_applications(tmp_path, tmp_path, directories, {key: ['Shared'] for key in keys},
                                       'example-target', {}, 2, True)
    assert not list(tmp_path.glob('.link-*'))
    for key in keys:
        assert (directories[key] / 'application.bin').read_bytes() == b'prior build'
        assert not (directories[key] / 'execution.log').exists()


def test_sibling_selection_does_not_change_search_path_order(applications):
    from scripts.objc3c_toolchain.source_graph import import_order
    data = json.loads(applications.read_text())
    apps = data['applications']
    del apps['Left']
    apps['Whole'] = {**apps['Right'], 'root': 'app', 'dependencies': [
        {'name': 'fixture.Top', 'package': 'top-v1', 'visibility': 'private'}]}
    applications.write_text(json.dumps(data))
    full = load_graph(applications)
    selected = load_graph(applications, products=('Whole',))
    assert full['order'] != selected['order']
    for graph in (full, selected):
        imports = graph['applications']['@application.Whole']['dependencies']
        assert import_order(graph['packages'], imports) == graph['link_orders']['@application.Whole']
        assert import_order(graph['packages'], graph['packages']['fixture.Top']['dependencies']) == [
            'fixture.Leaf', 'fixture.Left', 'fixture.Right']


def test_implementation_units_have_independent_imports_and_collision_free_names(workspace):
    root = workspace.parent
    for subdir in ('one', 'two'):
        (root / 'left' / subdir).mkdir()
        (root / 'left' / subdir / 'same.m').write_text('int helper(void);')
    edit(root / 'left/package.json', lambda data: data.update(
        implementation_sources=['one/same.m', 'two/same.m'], unit_imports={'one/same.m': []}))
    plan = workspace_plan(workspace)
    left = plan['packages']['fixture.Left']
    assert left['implementation_sources'] == ['left/one/same.m', 'left/two/same.m']
    assert left['unit_imports'] == {'one/same.m': []}
    assert '@unit:fixture.Left:one/same.m' in plan['readiness_stages'][0]
    assert '@unit:fixture.Left:two/same.m' in plan['readiness_stages'][1]
    assert not any(key.startswith('@unit:') for key in plan['selected'])


@pytest.mark.parametrize('units, overrides, reason', [
    ([], {}, 'nonempty'), ('helper.m', {}, 'nonempty'), ([None], {}, 'relative path'),
    (['module.m'], {}, 'duplicate translation unit'),
    (['helper.m', './helper.m'], {}, 'duplicate translation unit'),
    (['../right/module.m'], {}, 'inside its source root'),
    (['helper.cpp'], {}, 'suffix'),
    (['helper.m'], {'module.m': []}, 'declared implementation'),
    (['helper.m'], {'absent.m': []}, 'declared implementation'),
    (['helper.m'], {'helper.m': ['fixture.Right']}, 'unique direct dependencies'),
    (['helper.m'], {'helper.m': ['fixture.Leaf', 'fixture.Leaf']}, 'unique direct dependencies'),
    (['helper.m'], {'helper.m': [None]}, 'unique direct dependencies'),
])
def test_invalid_implementation_contracts_fail_before_compilation(workspace, units, overrides, reason):
    provider = workspace.parent / 'left'
    (provider / 'helper.m').touch()
    (provider / 'helper.cpp').touch()
    edit(provider / 'package.json', lambda data: data.update(implementation_sources=units, unit_imports=overrides))
    with pytest.raises(ValueError, match=reason):
        workspace_plan(workspace)


def test_relocatable_link_reuse_damage_and_failure_preservation(tmp_path, monkeypatch):
    from scripts.objc3c_toolchain.source_graph import combine_objects
    inputs = [tmp_path / 'primary.o', tmp_path / 'private.o']
    for path in inputs:
        path.write_bytes(path.name.encode())
    calls = []

    def combine(argv, **kwargs):
        calls.append(argv)
        assert argv[1:3] == ['-r', '--threads=1']
        assert argv[3:5] == list(map(str, inputs))
        Path(argv[-1]).write_bytes(b'combined')
        if len(calls) == 3:
            raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(subprocess, 'run', combine)
    cold = combine_objects(tmp_path, tmp_path, inputs, {}, {})
    assert not cold['reused']
    assert combine_objects(tmp_path, tmp_path, inputs, {}, cold)['reused']
    product = tmp_path / 'module.o'
    product.write_bytes(b'changed')
    assert not combine_objects(tmp_path, tmp_path, inputs, {}, cold)['reused']
    inputs[1].write_bytes(b'bad edit')
    with pytest.raises(subprocess.CalledProcessError):
        combine_objects(tmp_path, tmp_path, inputs, {}, cold)
    assert product.read_bytes() == b'combined'
    assert len(calls) == 3


def write_suite(root, **cases):
    path = root / 'suite.json'
    path.write_text(json.dumps({'schema': 'objc3c.workspace-tests.v1', 'cases': {
        name: {'product': 'Left', 'args': [], 'stdin': '', 'stdout': '', 'stderr': '', 'exit': 0, **overrides}
        for name, overrides in cases.items()}}))
    return path


@pytest.mark.parametrize('case', [
    {'exit': True}, {'exit': -1}, {'exit': 256}, {'args': 'x'}, {'args': ['a\0b']},
    {'stdin': 42}, {'stdout': None}, {'stderr': []}, {'product': '../app'}, {'extra': 1},
])
def test_invalid_case_rejected_even_if_unselected(tmp_path, case):
    from scripts.objc3c_toolchain.source_graph import read_suite
    with pytest.raises(ValueError):
        read_suite(write_suite(tmp_path, Good={}, Other=case), ('Good',))


def test_shards_balance_cases_and_group_products(tmp_path):
    from scripts.objc3c_toolchain.source_graph import read_suite
    suite = write_suite(tmp_path, A={}, B={'product': 'Right'}, C={}, D={'product': 'Right'}, E={'product': 'Right'})
    first, pin = read_suite(suite, (), (1, 2))
    second, other = read_suite(suite, (), (2, 2))
    assert pin == other
    assert list(first) == ['A', 'C']
    assert list(second) == ['B', 'D', 'E']
    for selection, shard in [((), (0, 2)), ((), (3, 2)), (('A',), (1, 2)), (('X',), ()), (('A', 'A'), ())]:
        with pytest.raises(ValueError):
            read_suite(suite, selection, shard)


def test_suite_collects_all_failures_and_raw_streams(tmp_path, applications, monkeypatch):
    from scripts.objc3c_toolchain import source_graph
    import xml.etree.ElementTree as ET

    output = tmp_path / 'out'
    suite = write_suite(tmp_path, Pass={'args': ['a b'], 'stdin': 'one\n', 'stdout': 'one\na b', 'exit': 2},
                        Fail={'product': 'Right', 'stdout': 'x'}, Signal={'args': ['signal']})
    program = tmp_path / 'program'
    program.write_text(f'#!{sys.executable}\n' + """import os, signal, sys
if len(sys.argv) == 1:
    sys.stderr.buffer.write(b'bad\\xff')
elif sys.argv[1] == 'signal':
    os.kill(os.getpid(), signal.SIGTERM)
else:
    print(sys.stdin.read() + sys.argv[1], end='')
    sys.exit(2)
""")
    program.chmod(0o755)

    def build(sdk, graph, output, optimization, jobs, execute):
        assert not execute
        return {'applications': {key.removeprefix(APP + '.'): {'executable': str(program),
                'executable_sha256': source_graph.digest(program)} for key in graph['applications']},
                'workspace_plan_sha256': 'a' * 64, 'sdk_seal': 'b' * 64}

    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    monkeypatch.setattr(source_graph, '_build', build)
    with pytest.raises(ValueError, match='2 workspace tests failed'):
        build_graph(sdk, applications, output, jobs=3, test_suite=suite)
    rows = json.loads((output / 'tests.json').read_text())['cases']
    assert list(rows) == ['Fail', 'Pass', 'Signal']
    assert source_graph.failed_cases(suite, [output]) == ['Fail', 'Signal']
    assert len(rows['Fail']['errors']) == 2 and not rows['Pass']['errors']
    assert rows['Signal']['exit'] < 0
    assert (output / 'tests/Fail.stderr').read_bytes() == b'bad\xff'
    assert ET.parse(output / 'tests.xml').getroot().get('failures') == '2'
    report = build_graph(sdk, applications, output, test_suite=suite, cases=('Pass',))
    assert list(report['applications']) == ['Left']
    assert report['tests']['count'] == 1
    assert ET.parse(output / 'tests.xml').getroot().get('failures') == '0'


def test_compile_database_keeps_exact_argument_vectors_and_excludes_installed_and_inactive(tmp_path):
    from scripts.objc3c_toolchain.source_graph import compilation_database, build_actions
    argv = ['objc3c', 'name with "quotes".mm', '--emit-object', 'objects/primary.o', '--', '-std=c++20']
    nodes = {'Installed': {'binary_sha256': 'a' * 64, 'reused': False},
             'Local': {'argv': argv, 'reused': False, 'primary_reused': True, 'combined': {'reused': False}}}
    assert compilation_database(nodes, tmp_path) == [
        {'file': argv[1], 'output': argv[3], 'arguments': argv, 'directory': str(tmp_path)}]
    assert build_actions(nodes) == {
        'Installed': {'action': 'stage', 'changed': []},
        'Local': {'action': 'reuse', 'changed': [], 'combine': 'link'}}


def test_explain_distinguishes_recipe_inputs_and_artifacts(tmp_path):
    from scripts.objc3c_toolchain.source_graph import rebuild_reasons
    old = {'sources': 'a', 'imports': 'b', 'recipe': 'c'}
    header = tmp_path / 'header.h'
    obj = tmp_path / 'module.o'
    header.write_bytes(b'new')
    saved = {'fingerprints': old, 'dependencies': {str(header): hashlib.sha256(b'old').hexdigest()},
             'outputs': {str(obj): hashlib.sha256(b'obj').hexdigest()}}
    assert rebuild_reasons({}, old) == ['first build']
    assert rebuild_reasons(saved, {**old, 'imports': 'd', 'recipe': 'e'}) == ['imports', 'recipe']
    assert rebuild_reasons(saved, old) == [f'outputs: {obj}', f'dependencies: {header}']
    obj.write_bytes(b'obj')
    assert rebuild_reasons(saved, old) == [f'dependencies: {header}']


def test_named_apps_and_library_products_share_exact_closures(applications):
    edit(applications, lambda data: data.update(libraries=[{'name': 'fixture.Top', 'package': 'top-v1'}]))
    plan = workspace_plan(applications)
    assert plan['library_modules']['fixture.Top'] == ['fixture.Leaf', 'fixture.Left', 'fixture.Right', 'fixture.Top']
    assert plan['selected'] == plan['library_modules']['fixture.Top']
    assert plan['applications']['Right']['link_order'] == ['fixture.Leaf', 'fixture.Right']
    library = workspace_plan(applications, products=('fixture.Top',))
    assert 'applications' not in library
    assert library['libraries'] == plan['libraries']
    app = workspace_plan(applications, products=('Right',))
    assert 'libraries' not in app and app['selected'] == ['fixture.Leaf', 'fixture.Right']
    both = workspace_plan(applications, products=('Right', 'fixture.Top'))
    assert both['selected'] == ['fixture.Leaf', 'fixture.Right', 'fixture.Left', 'fixture.Top']
    assert both['library_modules'] == plan['library_modules']
    assert list(both['applications']) == ['Right']


def test_library_product_cannot_shadow_application(applications):
    def collide(data):
        data['applications']['fixture.Top'] = data['applications'].pop('Left')
        data['libraries'] = [{'name': 'fixture.Top', 'package': 'top-v1'}]
    edit(applications, collide)
    with pytest.raises(ValueError, match='ambiguous library and application'):
        workspace_plan(applications, products=('Right',))


def test_suite_matrix_and_relocated_report_validation(applications, tmp_path, monkeypatch):
    from scripts.objc3c_toolchain import source_graph as graph
    suite = write_suite(tmp_path, Alpha={}, Beta={'product': 'Right'}, Gamma={})
    matrix = graph.suite_matrix(applications, suite, 2)
    assert matrix['include'] == [
        {'index': 1, 'count': 2, 'cases': ['Alpha'], 'products': ['Left']},
        {'index': 2, 'count': 2, 'cases': ['Beta', 'Gamma'], 'products': ['Left', 'Right']}]
    for count in (0, 4):
        with pytest.raises(ValueError, match='matrix size'):
            graph.suite_matrix(applications, suite, count)
    sdk = tmp_path / 'sdk'
    sdk.mkdir()

    def build(sdk, selected, output, optimization, jobs, execute):
        return {'applications': {key.removeprefix(APP + '.'): {'executable': '/bin/true',
                'executable_sha256': graph.digest(Path('/bin/true'))} for key in selected['applications']},
                'workspace_plan_sha256': 'a' * 64, 'sdk_seal': 'b' * 64}

    monkeypatch.setattr(graph, '_build', build)
    directories = []
    for row in matrix['include']:
        output = tmp_path / 'worker'
        build_graph(sdk, applications, output, test_suite=suite, test_shard=(row['index'], row['count']))
        directories.append(output.rename(tmp_path / str(row['index'])))
    verify = graph.check_reports
    first, second = directories
    assert verify(applications, suite, directories[::-1], 'O2')['cases'] == ['Alpha', 'Beta', 'Gamma']
    with pytest.raises(ValueError, match='missing test'):
        verify(applications, suite, [first], 'O2')
    with pytest.raises(ValueError, match='duplicate test'):
        verify(applications, suite, [first, first], 'O2')
    with pytest.raises(ValueError, match='stale'):
        verify(applications, suite, directories, 'O0')
    path = second / 'tests.json'
    original = path.read_bytes()
    edit(path, lambda data: data['cases']['Gamma'].update(seconds=1.25))
    verified = verify(applications, suite, directories, 'O2')
    assert verified['suggested_weights']['Gamma'] == 1250
    assert all(value >= 1 for value in verified['suggested_weights'].values())
    for bad_time in (True, -1, '1', None, float('inf'), float('nan')):
        edit(path, lambda data: data['cases']['Gamma'].update(seconds=bad_time))
        with pytest.raises(ValueError, match='elapsed time'):
            verify(applications, suite, directories, 'O2')
    path.write_bytes(original)
    edit(path, lambda data: data.update(sdk_seal='f' * 64))
    with pytest.raises(ValueError, match='different SDKs'):
        verify(applications, suite, directories, 'O2')
    path.write_bytes(original)
    edit(path, lambda data: data['cases']['Gamma'].update(exit=1))
    with pytest.raises(ValueError, match='result differs'):
        verify(applications, suite, directories, 'O2')
    path.write_bytes(original)
    stream = first / 'tests/Alpha.stderr'
    stream.write_bytes(b'extra')
    with pytest.raises(ValueError, match='stderr differs'):
        verify(applications, suite, directories, 'O2')
    stream.write_bytes(b'')
    moved = tmp_path / 'copy'
    shutil.copytree(applications.parent, moved)
    assert verify(moved / applications.name, suite, directories, 'O2')['reports'] == 2
    (moved / 'clientLeft/main.m').write_text('int main() { return 1; }')
    with pytest.raises(ValueError, match='stale'):
        verify(moved / applications.name, suite, directories, 'O2')


def test_test_suite_identity_tracks_fixture_bytes_across_relocation(tmp_path):
    from scripts.objc3c_toolchain.source_graph import read_suite
    root = tmp_path / 'original'
    root.mkdir()
    suite = write_suite(root, Example={})
    (root / 'input.txt').write_bytes(b'one')
    edit(suite, lambda data: data.update(fixtures=['input.txt']))
    _, pin = read_suite(suite, ())
    moved = tmp_path / 'moved'
    shutil.copytree(root, moved)
    assert read_suite(moved / suite.name, ())[1] == pin
    (root / 'input.txt').write_bytes(b'two')
    assert read_suite(suite, ())[1] != pin
    for invalid in ([], 'input.txt', ['input.txt', 'input.txt'], ['suite.json'], ['../moved/input.txt']):
        edit(suite, lambda data: data.update(fixtures=invalid))
        with pytest.raises(ValueError):
            read_suite(suite, ())


def test_dependency_impact_includes_private_edges_and_library_roots(applications):
    from scripts.objc3c_toolchain.source_graph import dependency_impact
    edit(applications, lambda data: data.update(libraries=[{'name': 'fixture.Top', 'package': 'top-v1'}]))
    leaf = dependency_impact(applications, modules=['fixture.Leaf'])
    assert leaf['products'] == ['Left', 'Right', 'fixture.Top']
    assert {row['consumer']: row['visibility'] for row in leaf['edges'] if row['name'] == 'fixture.Leaf'} == {
        'fixture.Left': 'public', 'fixture.Right': 'private'}
    right = dependency_impact(applications, ['right/deleted-header.h'])
    assert right['products'] == ['Right', 'fixture.Top']
    assert right['affected_modules'] == ['fixture.Right', 'fixture.Top']
    assert dependency_impact(applications, ['clientRight/main.m'])['products'] == ['Right']
    assert dependency_impact(applications, ['clientLeft/main.m', 'clientRight/main.m'])['libraries'] == []
    assert dependency_impact(applications, ['workspace.json'])['products'] == leaf['products']
    assert dependency_impact(applications, ['unknown.h'])['global_inputs'] == ['unknown.h']
    with pytest.raises(ValueError, match='workspace relative'):
        dependency_impact(applications, ['../outside'])
    with pytest.raises(ValueError, match='unknown workspace modules'):
        dependency_impact(applications, modules=['Missing'])


def test_dependency_impact_identifies_actual_importing_translation_units():
    from scripts.objc3c_toolchain.source_graph import dependency_impact
    workspace = Path(__file__).resolve().parents[2] / 'showcase/parcel-quotes/workspace.json'
    impact = dependency_impact(workspace, modules=['Parcel.Quotes'])
    assert impact['libraries'] == ['Parcel.Quotes']
    assert impact['applications'] == ['Audit', 'Quotes', 'Smoke']
    assert next(row for row in impact['edges'] if row['consumer'] == '@application.Audit')['importing_files'] == [
        'audit/policy.mm']


def run_suite_cli(workspace, suite, *options):
    import argparse
    from scripts.objc3c_toolchain.source_graph import add_build_arguments, run_workspace
    parser = argparse.ArgumentParser()
    add_build_arguments(parser)
    return run_workspace(parser.parse_args(['--workspace', str(workspace), '--test-suite', str(suite), *options]))


def test_affected_planning_and_matrix(applications, tmp_path):
    suite = write_suite(tmp_path, A={}, B={'product': 'Right'}, C={})
    def run(*args):
        return run_suite_cli(applications, suite, *args)

    plan = run('--test-plan', '--changed', 'right/deleted.h')
    assert plan['cases'] == ['B'] and plan['products'] == ['Right'] and not plan['uncovered']
    assert run('--test-matrix', '8', '--changed-module', 'fixture.Right')['include'] == [
        {'index': 1, 'count': 1, 'products': ['Right'], 'cases': ['B']}]
    for args in [('--changed', 'clientLeft/main.m', '--changed-module', 'fixture.Right'),
                 ('--changed-module', 'fixture.Leaf'), ('--changed', 'shared.h')]:
        assert run('--test-plan', *args)['cases'] == ['A', 'B', 'C']
    with pytest.raises(ValueError, match='narrow'):
        run('--test-plan', '--case', 'B', '--changed', 'clientLeft/main.m')
    write_suite(tmp_path, A={})
    assert run('--test-plan', '--changed', 'right/deleted.h')['uncovered'] == ['Right']
    with pytest.raises(ValueError, match='without test cases'):
        run('--test-matrix', '1', '--changed', 'right/deleted.h')


def test_shared_test_inputs_expand_selection(applications):
    root = applications.parent
    suite = write_suite(root / 'clientLeft', A={}, B={'product': 'Right'})
    (suite.parent / 'fixture.txt').write_text('shared')
    edit(suite, lambda data: data.update(fixtures=['fixture.txt']))
    for change in ['clientLeft/fixture.txt', 'clientLeft/suite.json']:
        plan = run_suite_cli(applications, suite, '--changed', change, '--test-plan')
        assert plan['cases'] == ['A', 'B']
        assert plan['impact']['global_inputs'] == [change]


@pytest.mark.parametrize('weight', [True, False, None, 0, -1, 1.2, '3'])
def test_invalid_weights_even_when_not_selected(tmp_path, weight):
    from scripts.objc3c_toolchain.source_graph import read_suite
    with pytest.raises(ValueError, match='positive integer'):
        read_suite(write_suite(tmp_path, A={}, B={'weight': weight}), ('A',))


def test_weighted_shards_match_matrix_and_balance_cost(applications, tmp_path):
    from scripts.objc3c_toolchain.source_graph import read_suite
    suite = write_suite(tmp_path, A={'weight': 9}, B={'weight': 5}, C={'weight': 3}, D={})
    rows = run_suite_cli(applications, suite, '--test-matrix', '2')['include']
    assert [row['weight'] for row in rows] == [9, 9]
    assert [row['cases'] for row in rows] == [['A'], ['B', 'C', 'D']]
    for row in rows:
        assert list(read_suite(suite, (), (row['index'], row['count']))[0]) == row['cases']
    for n in range(1, 5):
        rows = run_suite_cli(applications, suite, '--test-matrix', str(n))['include']
        assert all(row['cases'] for row in rows)
        assert sorted(name for row in rows for name in row['cases']) == list('ABCD')


def test_failed_selection_is_disjoint_and_cannot_become_full_suite(applications, tmp_path):
    from scripts.objc3c_toolchain.source_graph import read_suite
    suite = write_suite(tmp_path, A={}, B={}, C={})
    _, signature = read_suite(suite, ())
    for name in 'ABC':
        directory = tmp_path / name
        directory.mkdir()
        errors = [] if name == 'B' else ['stdout differs']
        (directory / 'tests.json').write_text(json.dumps({
            'schema': 'objc3c.workspace-test-report.v1', 'suite_sha256': signature,
            'status': 'FAIL' if errors else 'PASS', 'failed': len(errors),
            'cases': {name: {'product': 'Left', 'errors': errors}}}))

    def run(*names):
        flags = [part for name in names for part in ('--failed-from', str(tmp_path / name))]
        return run_suite_cli(applications, suite, '--test-plan', *flags)

    assert run('C', 'A', 'B')['cases'] == ['A', 'C']
    with pytest.raises(ValueError, match='no failed'):
        run('B')
    with pytest.raises(ValueError, match='duplicate'):
        run('A', 'A')
    edit(tmp_path / 'A/tests.json', lambda data: data.update(failed=0))
    with pytest.raises(ValueError, match='inconsistent'):
        run('A')
    write_suite(tmp_path, C={'stdout': 'changed'})
    with pytest.raises(ValueError, match='stale'):
        run('C')


def test_compiler_diagnostics_preserve_sibling_locations_and_exit_codes(tmp_path):
    from scripts.objc3c_toolchain.sdk_example import diagnostic_log, ToolFailure
    barrier = Barrier(2, timeout=5)
    configs = {'Z': {'dependencies': []}, 'A': {'dependencies': []},
               'Blocked': {'dependencies': [{'name': 'A'}]}}

    def compile_node(name, config, imports):
        assert name != 'Blocked'
        barrier.wait()
        with diagnostic_log('compiling ' + name, tmp_path / (name + '.log')) as stream:
            stream.write(f'{name}.mm:7:11: error: unknown module\n')
            raise subprocess.CalledProcessError(2 if name == 'A' else 1, ['tool', name])

    with pytest.raises(ToolFailure) as failure:
        _build_nodes(configs, compile_node, 2)
    assert failure.value.returncode == 2 and failure.value.cmd == ['tool', 'A']
    text = str(failure.value)
    assert text.index('A.mm:7:11: error') < text.index('Z.mm:7:11: error')
    assert 'exit 1' in text and 'exit 2' in text
    assert text.count('unknown module') == 2


def test_preprocessor_failure_only_echoes_current_diagnostics(tmp_path):
    from scripts.objc3c_toolchain.sdk_example import diagnostic_log, ToolFailure
    log = tmp_path / 'lookup.log'
    log.write_text('old interface warning\n')
    with pytest.raises(ToolFailure) as failure:
        with diagnostic_log('lookup', log, command=['clang', 'long-flags']) as stream:
            stream.buffer.write(b'file.m:3:1: fatal error: missing header \xff\n')
            raise subprocess.CalledProcessError(-6, ['clang'])
    message = str(failure.value)
    assert 'signal 6' in message and 'file.m:3:1: fatal error: missing header' in message
    assert 'old interface' not in message and 'long-flags' not in message
    assert b'long-flags' in log.read_bytes() and b'\xff' in log.read_bytes()


def test_deep_source_and_binary_chains_share_order_and_cycle_diagnostics(tmp_path):
    from scripts.objc3c_toolchain import binary_packages, source_graph
    names = [f'Node{i:05}' for i in range(4096)]

    def edge(name):
        return {'name': name, 'package': name, 'visibility': 'private'}

    rows = {name: {'language': 'objective-c', 'ownership': 'arc', 'standard': 'c17',
                   'module': {'package_identity': name}, 'package': name,
                   'manifest': tmp_path / name / 'package.json',
                   'dependencies': [edge(names[i + 1])] if i + 1 < len(names) else []}
            for i, name in enumerate(names)}
    workspace = tmp_path / 'workspace.json'
    source_graph.validate_source_edges(workspace, rows, {})
    expected = names[::-1]
    # Direct and transitive imports of the same node share one link input.
    roots = [names[0], names[-1]]
    assert source_graph.import_order(rows, list(map(edge, roots))) == expected
    assert binary_packages.closure(rows, roots) == expected
    rows[names[-1]]['dependencies'] = [edge(names[-3])]
    cycle = ' -> '.join([*names[-3:], names[-3]])
    with pytest.raises(ValueError, match=cycle) as exc:
        source_graph.validate_source_edges(workspace, rows, {})
    assert exc.value.args[0].count('package.json imports') == 3
    with pytest.raises(ValueError, match=cycle):
        binary_packages.closure(rows, roots)


def test_scheduler_prioritizes_longest_blocked_chain_without_changing_product_order():
    from scripts.objc3c_toolchain.source_graph import compile_timing
    deps = {'App': ['Top'], 'Idle': [], 'Top': ['Left', 'Right'], 'Right': ['Leaf'],
            'Left': ['Leaf'], 'Leaf': []}
    configs = {name: {'dependencies': [{'name': dep} for dep in edges]} for name, edges in deps.items()}
    starts = []

    def compile_node(name, config, imports):
        starts.append(name)
        assert set(imports) == set(deps[name])
        return {}, name, None

    result = _build_nodes(configs, compile_node, 1)
    assert list(result) == list(configs)
    assert starts == ['Leaf', 'Left', 'Right', 'Top', 'App', 'Idle']
    nodes = {name: {'elapsed_seconds': 0.125} for name in configs}
    nodes['Right']['elapsed_seconds'] = 0.5
    timing = compile_timing(configs, nodes)
    assert timing == {'critical_path': ['Leaf', 'Right', 'Top', 'App'],
                      'critical_path_seconds': 0.875, 'worker_seconds': 1.125}
    nodes['Left']['elapsed_seconds'] = 0.5
    assert compile_timing(configs, nodes)['critical_path'] == ['Leaf', 'Left', 'Top', 'App']
    nodes['Idle']['elapsed_seconds'] = 1
    assert compile_timing(configs, nodes)['critical_path'] == ['Idle']


def test_case_fixture_selection_and_identity(applications):
    root = applications.parent
    for name in ('input.txt', 'other.txt', 'clientLeft/config.txt'):
        (root / name).write_text('one')
    suite = write_suite(root, A={'fixtures': ['input.txt']}, B={'product': 'Right', 'fixtures': [
        'input.txt', 'clientLeft/config.txt']}, C={'fixtures': ['other.txt']}, D={'product': 'Right'})

    def run(*args):
        return run_suite_cli(applications, suite, *args)

    plan = run('--test-plan', '--changed', 'input.txt')
    assert plan['impact']['fixture_cases'] == {'input.txt': ['A', 'B']}
    assert plan['cases'] == ['A', 'B'] and plan['products'] == ['Left', 'Right']
    assert run('--test-plan', '--changed', 'clientLeft/config.txt')['cases'] == ['A', 'B', 'C']
    assert run('--test-plan', '--changed', 'other.txt', '--changed-module', 'fixture.Right')['cases'] == ['B', 'C', 'D']
    assert run('--test-matrix', '5', '--changed', 'other.txt')['include'] == [
        {'index': 1, 'count': 1, 'products': ['Left'], 'cases': ['C']}]
    (root / 'other.txt').write_text('two')
    assert run('--test-plan')['suite_sha256'] != plan['suite_sha256']
    edit(suite, lambda data: data.update(fixtures=['input.txt']))
    with pytest.raises(ValueError, match='duplicate'):
        run('--test-plan')


@pytest.mark.parametrize('invalid', [[], None, 'input.txt', ['suite.json'], ['input.txt', 'input.txt'], ['./input.txt']])
def test_case_fixture_validation_even_when_unselected(applications, invalid):
    root = applications.parent
    (root / 'input.txt').write_text('one')
    suite = write_suite(root, A={}, B={'fixtures': invalid})
    with pytest.raises(ValueError, match='fixture'):
        run_suite_cli(applications, suite, '--test-plan', '--case', 'A')


def test_git_change_selection_from_diverged_history(applications, tmp_path):
    root = applications.parent
    suite = write_suite(root, A={}, B={'product': 'Right'})
    old = root / 'clientLeft' / 'old name\nwith newline.txt'
    new = root / 'clientRight' / 'new name.txt'
    old.write_text('moved')

    def git(*args):
        return subprocess.check_output(['git', '-C', tmp_path, '-c', 'user.name=Test',
            '-c', 'user.email=test@example.org', '-c', 'commit.gpgsign=false', *args], text=True).strip()

    def run(*args):
        return run_suite_cli(applications, suite, '--changed-since', 'target', *args)

    git('init', '-q', '-b', 'target')
    git('add', '.')
    git('commit', '-qm', 'base')
    base = git('rev-parse', 'HEAD')
    git('branch', 'feature')
    (root / 'shared.txt').write_text('target only')
    git('add', '.')
    git('commit', '-qm', 'unrelated target change')
    git('checkout', '-q', 'feature')
    (tmp_path / 'outside.txt').write_text('outside')
    git('add', '.')
    git('commit', '-qm', 'outside workspace')
    assert run('--test-plan')['cases'] == []
    with pytest.raises(ValueError, match='no affected'):
        run('--test-matrix', '2')
    old.rename(new)
    assert run('--test-plan')['cases'] == []
    assert run('--test-plan', '--changed', 'clientRight/new name.txt')['cases'] == ['B']
    git('add', '.')
    git('commit', '-qm', 'move')
    plan = run('--test-plan')
    assert plan['cases'] == ['A', 'B']
    assert plan['impact']['revision'] == {'head': git('rev-parse', 'HEAD'), 'merge_base': base,
                                          'target': git('rev-parse', 'target')}
    assert set(plan['impact']['owners']) == {str(path.relative_to(root)) for path in (old, new)}
    new.unlink()
    git('commit', '-qam', 'remove')
    assert run('--test-matrix', '4')['include'] == [
        {'index': 1, 'count': 1, 'products': ['Left'], 'cases': ['A']}]
    with pytest.raises(ValueError, match='Git history'):
        run_suite_cli(applications, suite, '--test-plan', '--changed-since', 'missing-ref')


def test_plan_median_weights_drive_matrix_and_workers(applications, tmp_path, monkeypatch):
    from scripts.objc3c_toolchain import source_graph as graph
    suite = write_suite(tmp_path, A={'weight': 200}, B={}, C={'product': 'Right'})
    signature = graph.read_suite(suite, ())[1]
    args = []
    for i, weights in enumerate([{'A': 3, 'B': 7, 'C': 10}, {'A': 99, 'B': 6, 'C': 12},
                                 {'A': 4, 'B': 5, 'C': 11}]):
        path = tmp_path / f'timings-{i}.json'
        path.write_text(json.dumps({'status': 'PASS', 'suite_sha256': signature, 'cases': sorted(weights),
                                    'suggested_weights': weights,
                                    'seconds': {key: value / 1000 for key, value in weights.items()}}))
        args.extend(['--weights-from', str(path)])
    plan = run_suite_cli(applications, suite, '--test-plan', *args)
    assert plan['weights'] == {'A': 4, 'B': 6, 'C': 11}
    assert plan['weight'] == 21
    partial = run_suite_cli(applications, suite, '--test-plan', '--changed', 'clientLeft/main.m', *args[:4])
    assert partial['weights'] == {'A': 51, 'B': 7}
    assert set(partial['timing_samples']) == {'A', 'B'}
    for path in tmp_path.glob('timings-*.json'):
        path.unlink()
    saved = tmp_path / 'saved.json'
    saved.write_text(json.dumps(plan))
    matrix = run_suite_cli(applications, suite, '--from-plan', str(saved), '--test-matrix', '2')
    assert [row['cases'] for row in matrix['include']] == [['C'], ['A', 'B']]
    assert [row['weight'] for row in matrix['include']] == [11, 10]

    def build(sdk, selected, output, optimization, jobs, execute):
        return {'applications': {key.removeprefix(APP + '.'): {'executable': '/bin/true',
                'executable_sha256': graph.digest(Path('/bin/true'))} for key in selected['applications']},
                'workspace_plan_sha256': 'a' * 64, 'sdk_seal': 'b' * 64}

    monkeypatch.setattr(graph, '_build', build)
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    workers = []
    for row in matrix['include']:
        worker = tmp_path / str(row['index'])
        graph.build_graph(sdk, applications, worker, test_suite=suite, cases=plan['cases'],
                          expected_plan=plan, test_shard=(row['index'], row['count']))
        assert sorted(json.loads((worker / 'tests.json').read_bytes())['cases']) == row['cases']
        workers.append(str(worker))
    result = run_suite_cli(applications, suite, '--from-plan', str(saved), '--check-reports', *workers)
    assert result['cases'] == plan['cases']
    edit(saved, lambda data: data['weights'].update(A=300))
    with pytest.raises(ValueError, match='stale or inconsistent'):
        run_suite_cli(applications, suite, '--from-plan', str(saved), '--test-matrix', '2')


@pytest.mark.parametrize('damage', ['failed', 'suite', 'missing', 'boolean', 'wrong', 'time'])
def test_timing_summary_rejections(applications, tmp_path, damage):
    from scripts.objc3c_toolchain import source_graph as graph
    suite = write_suite(tmp_path, A={}, B={})
    summary = {'status': 'PASS', 'suite_sha256': graph.read_suite(suite, ())[1], 'cases': ['A'],
               'suggested_weights': {'A': 1}, 'seconds': {'A': 0.001}}
    if damage == 'failed':
        summary['status'] = 'FAIL'
    elif damage == 'suite':
        summary['suite_sha256'] = 'd' * 64
    elif damage == 'boolean':
        summary['suggested_weights']['A'] = True
    elif damage == 'wrong':
        summary['suggested_weights']['A'] = 50
    elif damage == 'time':
        summary['seconds']['A'] = -1
    path = tmp_path / 'timings.json'
    path.write_text(json.dumps(summary))
    selection = [] if damage == 'missing' else ['--case', 'A']
    with pytest.raises(ValueError, match='timing|elapsed'):
        run_suite_cli(applications, suite, '--test-plan', '--weights-from', str(path), *selection)


def test_working_tree_selection_and_git_free_replay(applications, tmp_path):
    root = applications.parent
    fixture = root / 'expected output.txt'
    fixture.write_text('initial')
    suite = write_suite(root, A={}, B={'product': 'Right', 'fixtures': [fixture.name]},
                        C={'product': 'Right'})
    left = root / 'clientLeft' / 'first line\nsecond line.h'
    left.write_text('original')
    (root / '.gitignore').write_text('*.ignored\n')

    def git(*args):
        return subprocess.check_output(['git', '-C', tmp_path, '-c', 'user.name=Test',
            '-c', 'user.email=test@example.org', '-c', 'commit.gpgsign=false', *args], text=True).strip()

    def plan(*args):
        return run_suite_cli(applications, suite, '--working-tree', '--test-plan', *args)

    git('init', '-q', '-b', 'target')
    git('add', '.')
    git('commit', '-qm', 'base')
    base = git('rev-parse', 'HEAD')
    (tmp_path / 'outside.txt').write_text('outside workspace')
    (root / 'ignored.ignored').write_text('ignored')
    assert plan()['cases'] == []
    fixture.write_text('updated')
    assert plan()['cases'] == ['B']
    left.write_text('staged')
    git('add', str(left))
    left.write_text('original')
    assert plan()['cases'] == ['A', 'B']
    git('restore', '--staged', str(left))
    assert plan()['cases'] == ['B']
    git('commit', '-qam', 'fixture change')
    assert plan()['cases'] == []
    left.unlink()
    assert plan()['cases'] == ['A']
    combined = plan('--changed-since', base)
    assert combined['cases'] == ['A', 'B']
    assert combined['selector']['revision'] == {'target': base, 'merge_base': base,
                                                 'head': git('rev-parse', 'HEAD'), 'working_tree': True}
    right = root / 'clientRight' / 'new header.h'
    right.write_text('untracked')
    assert plan()['cases'] == ['A', 'B', 'C']
    assert plan()['selector']['paths'] == ['clientLeft/' + left.name, 'clientRight/' + right.name]
    right.unlink()

    saved = tmp_path / 'saved.json'
    saved.write_text(json.dumps(combined))
    shutil.rmtree(tmp_path / '.git')
    matrix = run_suite_cli(applications, suite, '--from-plan', str(saved), '--test-matrix', '4')
    assert sorted(name for row in matrix['include'] for name in row['cases']) == ['A', 'B']
    combined['selector']['revision']['working_tree'] = 1
    saved.write_text(json.dumps(combined))
    with pytest.raises(ValueError, match='working tree selector'):
        run_suite_cli(applications, suite, '--from-plan', str(saved), '--test-matrix', '4')


def test_working_tree_rejects_unmerged_inputs(applications, tmp_path):
    root = applications.parent
    suite = write_suite(root, Left={}, Right={'product': 'Right'})
    subprocess.run(['git', 'init', '-q', tmp_path], check=True)
    git = ['git', '-C', tmp_path]
    subprocess.run([*git, 'add', '.'], check=True)
    subprocess.run([*git, '-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                    '-c', 'commit.gpgsign=false', 'commit', '-qm', 'base'], check=True)
    path = (root / 'clientRight' / 'conflicted.h').relative_to(tmp_path)
    blob = subprocess.check_output([*git, 'hash-object', '-w', '--stdin'], input=b'conflict').decode().strip()
    subprocess.run([*git, 'update-index', '--index-info'], input=f'100644 {blob} 2\t{path}\n',
                   text=True, check=True)
    with pytest.raises(ValueError, match='unmerged workspace paths'):
        run_suite_cli(applications, suite, '--working-tree', '--test-plan')


def test_plan_replay_after_relocation_rechecks_all_inputs(applications, tmp_path):
    root = applications.parent
    suite = write_suite(root, A={}, B={'product': 'Right', 'fixtures': ['data.txt']})
    (root / 'data.txt').write_text('one')
    plan = run_suite_cli(applications, suite, '--test-plan', '--changed', 'data.txt')
    saved = tmp_path / 'plan.json'
    saved.write_text(json.dumps(plan))
    moved = tmp_path / 'moved'
    shutil.copytree(root, moved)

    def replay(*args):
        return run_suite_cli(moved / applications.name, moved / suite.name, '--from-plan', str(saved),
                             '--test-matrix', '8', *args)

    assert replay()['include'] == [{'index': 1, 'count': 1, 'products': ['Right'], 'cases': ['B']}]
    with pytest.raises(ValueError, match='replaces'):
        replay('--case', 'B')
    for changes in [{'cases': ['A']}, {'weight': True}, {'selector': {**plan['selector'], 'paths': 'data.txt'}}]:
        saved.write_text(json.dumps({**plan, **changes}))
        with pytest.raises(ValueError, match='test plan'):
            replay()
    saved.write_text(json.dumps(plan))
    for source in (moved / 'clientLeft/main.m', moved / 'data.txt', moved / suite.name):
        original = source.read_bytes()
        source.write_bytes(original + b' ')
        with pytest.raises(ValueError, match='stale'):
            replay()
        source.write_bytes(original)


def test_git_plan_worker_needs_no_history(applications, tmp_path, monkeypatch):
    from scripts.objc3c_toolchain import source_graph
    suite = write_suite(applications.parent, A={}, B={'product': 'Right'})
    revision = {key: 'a' * 40 for key in ('target', 'merge_base', 'head')}
    monkeypatch.setattr(source_graph, 'committed_changes', lambda *_: (['clientLeft/main.m'], revision))
    plan = run_suite_cli(applications, suite, '--test-plan', '--changed-since', 'target')
    saved = tmp_path / 'plan.json'
    saved.write_text(json.dumps(plan))
    monkeypatch.setattr(source_graph, 'committed_changes', lambda *_: pytest.fail('unexpected Git call'))
    assert run_suite_cli(applications, suite, '--from-plan', str(saved), '--test-matrix', '2')['include'] == [
        {'index': 1, 'count': 1, 'products': ['Left'], 'cases': ['A']}]


def test_saved_plan_cannot_outlive_selection_during_build_or_report_check(applications, tmp_path):
    from scripts.objc3c_toolchain.source_graph import check_reports, plan_tests
    suite = write_suite(applications.parent, A={}, B={'product': 'Right'})
    plan = plan_tests(applications, suite, paths=['clientLeft/main.m'])
    assert plan == run_suite_cli(applications, suite, '--test-plan', '--changed', 'clientLeft/main.m')
    sdk = tmp_path / 'sdk'
    sdk.mkdir()
    (applications.parent / 'clientRight/main.m').write_text('int main() { return 0; }')
    with pytest.raises(ValueError, match='changed after test selection'):
        build_graph(sdk, applications, tmp_path / 'out', test_suite=suite, cases=plan['cases'], expected_plan=plan)
    with pytest.raises(ValueError, match='changed after test selection'):
        check_reports(applications, suite, [], 'O2', plan['cases'], expected_plan=plan)


def test_dependency_check_recovers_written_order_unicode_and_escaped_tokens(applications):
    from scripts.objc3c_toolchain.source_graph import check_dependencies
    data = json.loads(applications.read_bytes())
    left = data['applications']['Left']
    left['dependencies'].insert(0, {'name': 'zed', 'package': '🍐', 'visibility': 'private'})
    left['dependencies'][1].update(package='stale', spi=['Tools'])
    raw = json.dumps(data, ensure_ascii=False).replace('"dependencies"', '"dependenc\\u0069es"')
    raw = raw.replace('"stale"', '"st\\u0061le"').replace('"Left": {', '\r\n"Left": {')
    applications.write_bytes(raw.encode())
    report = check_dependencies(applications)
    assert report['status'] == 'FAIL'
    mismatch, missing = report['diagnostics']
    assert [mismatch['code'], missing['code']] == ['package-mismatch', 'missing-provider']
    assert mismatch['dependency']['spi'] == ['Tools']
    assert missing['sites'][0]['location']['pointer'] == '/applications/Left/dependencies/0/name'
    site, provider = mismatch['sites']
    assert provider['location']['pointer'] == '/package'
    assert provider['manifest'] == 'left/package.json'
    location = site['location']
    assert location['pointer'] == '/applications/Left/dependencies/1/package'
    assert location['uri'] == applications.as_uri()
    assert location['source_sha256'] == hashlib.sha256(raw.encode()).hexdigest()
    line = raw.splitlines()[1]
    start = line.index('"st\\u0061le"')
    assert location['line'] == 2 and location['byte_column'] == len(line[:start].encode()) + 1
    offset = len(line[:start].encode('utf-16-le')) // 2
    assert location['range'] == {'start': {'line': 1, 'character': offset},
                                 'end': {'line': 1, 'character': offset + len('"st\\u0061le"')}}
    document, = report['publishDiagnostics']
    assert document['uri'] == applications.as_uri()
    assert document['diagnostics'][0]['relatedInformation'][0]['location']['uri'] == provider['location']['uri']
    with pytest.raises(ValueError, match='package identity') as failure:
        workspace_plan(applications)
    assert f"workspace.json:2:{location['byte_column']}:" in str(failure.value)


def test_dependency_check_reports_independent_cycles_and_modes(workspace):
    from scripts.objc3c_toolchain.source_graph import check_dependencies
    for name in ['Left', 'Right']:
        edge = {'name': 'fixture.' + name, 'package': name.lower() + '-v1', 'visibility': 'public'}
        edit(workspace.parent / name.lower() / 'package.json', lambda data: data.update(dependencies=[edge]))
    edit(workspace, lambda data: data['application'].update(ownership='mrc'))
    report = check_dependencies(workspace)
    assert [item['code'] for item in report['diagnostics']] == ['cycle', 'cycle', 'ownership-mismatch']
    for cycle in report['diagnostics'][:2]:
        assert cycle['sites'][0]['location']['pointer'] == '/dependencies/0/name'
        assert cycle['sites'][0]['dependency']['visibility'] == 'public'
    consumer, provider = report['diagnostics'][-1]['sites']
    assert consumer['location']['pointer'] == '/application/ownership'
    assert provider['location']['pointer'] == '/ownership'
    edit(workspace, lambda data: data['packages'].reverse())
    assert report['diagnostics'][:2] == check_dependencies(workspace)['diagnostics'][:2]


def test_dependency_check_cli_in_checkout_and_standalone(workspace, tmp_path):
    tools = Path(__file__).resolve().parents[2] / 'scripts/objc3c_toolchain'
    for name in ['source_graph.py', 'sdk_example.py', 'workspace_diagnostics.py']:
        shutil.copyfile(tools / name, tmp_path / name)
    commands = [[sys.executable, '-m', 'scripts.objc3c_toolchain', 'build-packages'],
                [sys.executable, tmp_path / 'source_graph.py']]
    args = ['--workspace', workspace, '--check-dependencies']
    for command in commands:
        assert json.loads(subprocess.check_output([*command, *args]))['status'] == 'PASS'
    data = json.loads(workspace.read_bytes())
    data.pop('application')
    data['libraries'] = [{'name': 'fixture.Top', 'package': 'v0'}, {'name': 'Absent', 'package': 'v1'}]
    workspace.write_text(json.dumps(data))
    for command in commands:
        result = subprocess.run([*command, *args], capture_output=True)
        assert result.returncode == 1 and not result.stderr
        report = json.loads(result.stdout)
        assert [row['sites'][0]['location']['pointer'] for row in report['diagnostics']] == [
            '/libraries/1/package', '/libraries/0/package']
    assert not (tmp_path / '__pycache__').exists()


def test_dependency_check_syntax_failure_is_located_and_missing_input_is_unlocated(workspace):
    from scripts.objc3c_toolchain.source_graph import check_dependencies
    path = workspace.parent / 'leaf/package.json'
    prefix = '{\r\n"note":"🍐", "dependencies": '
    path.write_bytes((prefix + ']}').encode())
    result = check_dependencies(workspace)
    diagnostic, = result['diagnostics']
    assert diagnostic['code'] == 'manifest-syntax' and result['status'] == 'FAIL'
    location = diagnostic['sites'][0]['location']
    assert location['uri'] == path.as_uri()
    tail = prefix.splitlines()[-1]
    assert location['line'] == 2 and location['byte_column'] == len(tail.encode()) + 1
    point = {'line': 1, 'character': len(tail.encode('utf-16-le')) // 2}
    assert result['publishDiagnostics'][0]['diagnostics'][0]['range'] == {'start': point, 'end': point}
    path.unlink()
    result = check_dependencies(workspace)
    assert result['status'] == 'FAIL' and not result['publishDiagnostics']
    assert result['diagnostics'][0]['code'] == 'workspace-input'
    assert 'package.json' in result['diagnostics'][0]['message']
