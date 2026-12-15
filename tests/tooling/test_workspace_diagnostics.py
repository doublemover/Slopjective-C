"""Workspace repair previews preserve Clang's physical source and byte contracts."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from scripts.objc3c_toolchain.workspace_diagnostics import preview


def edit(path, begin, end, text, before=False):
    return {'file_bytes_hex': bytes(path).hex(), 'source_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'begin_offset': begin, 'end_offset': end, 'replacement_bytes_hex': text.encode().hex(),
            'before_previous_insertions': before}


def report(workspace, *groups):
    rows = [{'message': 'missing token', 'expansion': {'file': 'logical.m', 'line': 300},
             'edits': group} for group in groups]
    return {'schema': 'objc3c.workspace-diagnostics.v1', 'workspace': str(workspace),
            'units': {'Module': {'native': {'contract_id': 'objc3c.native-diagnostics.v1', 'diagnostics': rows}}}}


@pytest.fixture
def files(tmp_path):
    root = tmp_path / 'workspace with spaces'
    root.mkdir()
    workspace = root / 'workspace.json'
    workspace.write_text('{}')
    source = root / 'tést.m'
    source.write_bytes('π\r\n🍐aB\n'.encode())
    return workspace, source


def test_translate_physical_bytes_and_clang_insertion_order(files):
    workspace, source = files
    record = report(workspace, [edit(source, 8, 8, 'b'), edit(source, 8, 8, 'a', True),
                                edit(source, 8, 8, 'c'), edit(source, 9, 10, '')])
    result = preview(workspace, record)
    assert not result['skipped']
    action, = result['actions']
    assert action['location']['file'] == 'logical.m'
    assert action['source_sha256'] == {source.as_uri(): hashlib.sha256(source.read_bytes()).hexdigest()}
    assert action['edit']['changes'] == {source.as_uri(): [
        {'range': {'start': {'line': 1, 'character': 2}, 'end': {'line': 1, 'character': 2}}, 'newText': 'abc'},
        {'range': {'start': {'line': 1, 'character': 3}, 'end': {'line': 1, 'character': 4}}, 'newText': ''}]}


@pytest.mark.parametrize('bad', [
    {'begin_offset': -1}, {'begin_offset': 9}, {'end_offset': 12}, {'end_offset': 7},
    {'begin_offset': 3}, {'begin_offset': True}, {'source_sha256': '0' * 64},
    {'before_previous_insertions': 1}, {'replacement_bytes_hex': 'ff'}, {'file_bytes_hex': 'x'},
])
def test_invalid_edit_withholds_entire_group_and_keeps_other_groups(files, bad):
    workspace, source = files
    first = edit(source, 0, 0, 'a')
    other = {**edit(source, 8, 8, 'b'), **bad}
    result = preview(workspace, report(workspace, [first, other], [first]))
    assert [item['index'] for item in result['skipped']] == [0]
    assert [item['index'] for item in result['actions']] == [1]


def test_overlaps_stale_sources_and_unavailable_hints_are_never_partial(files):
    workspace, source = files
    header = source.with_suffix('.h')
    header.write_bytes(b'original')
    record = report(workspace, [edit(source, 8, 10, 'x'), edit(source, 9, 10, 'b')],
                    [edit(source, 8, 10, 'x'), edit(source, 9, 9, 'b')],
                    [edit(header, 1, 2, 'y'), edit(source, 8, 10, 'x')], [])
    record['units']['Module']['native']['diagnostics'][-1]['edits_unavailable_reason'] = 'macro body'
    header.write_bytes(b'modified')
    result = preview(workspace, record)
    assert not result['actions']
    assert [item['reason'] for item in result['skipped']] == [
        'overlapping native replacements', 'insertion inside a native replacement',
        'source changed since compilation', 'macro body']


def test_standalone_preview_rejects_foreign_files_without_writing(files, tmp_path):
    workspace, source = files
    external = tmp_path / 'external.h'
    external.write_bytes(b'outside')
    alias = source.with_suffix('.h')
    alias.symlink_to(external)
    data = report(workspace, [edit(external, 0, 1, 'x')], [edit(alias, 0, 1, 'x')], [edit(source, 8, 9, 'π')])
    with pytest.raises(ValueError, match='this workspace'):
        preview(external, data)
    tools = Path(__file__).resolve().parents[2] / 'scripts/objc3c_toolchain'
    for name in ['source_graph.py', 'sdk_example.py', 'workspace_diagnostics.py']:
        shutil.copyfile(tools / name, tmp_path / name)
    (tmp_path / 'build-diagnostics.json').write_text(json.dumps(data))
    result = json.loads(subprocess.check_output([sys.executable, tmp_path / 'source_graph.py',
        '--workspace', workspace, '--preview-fixes', tmp_path], cwd=tmp_path))
    assert len(result['skipped']) == 2 and len(result['actions']) == 1
    assert source.read_bytes() == 'π\r\n🍐aB\n'.encode()
    assert external.read_bytes() == b'outside'
    assert not (tmp_path / '__pycache__').exists()


def test_shared_header_edits_are_deduplicated_and_sorted_across_units(files):
    workspace, source = files
    header = source.with_suffix('.h')
    header.write_bytes(b'abc')
    shared = edit(header, 1, 2, 'B')
    record = report(workspace, [shared, edit(source, 10, 10, ';')])
    record['units']['Other'] = report(workspace, [shared, edit(source, 8, 9, 'A')])['units']['Module']
    result = preview(workspace, record)
    assert len(result['actions']) == 2 and result['conflicts'] == []
    combined = result['combined']
    assert combined['source_sha256'] == result['actions'][0]['source_sha256']
    changes = combined['edit']['changes']
    assert [item['newText'] for item in changes[header.as_uri()]] == ['B']
    assert [item['newText'] for item in changes[source.as_uri()]] == ['A', ';']


@pytest.mark.parametrize('first,second', [((8, 8), (8, 8)), ((8, 8), (8, 9)),
                                          ((8, 10), (9, 9)), ((8, 10), (9, 10))])
def test_conflicts_block_combined_edit_but_keep_alternatives(files, first, second):
    workspace, source = files
    record = report(workspace, [edit(source, *first, 'x')], [edit(source, *second, 'y')])
    result = preview(workspace, record)
    assert len(result['actions']) == 2 and not result['skipped']
    assert result['combined'] is None and result['conflicts'] == [source.as_uri()]


def compilation(workspace, source):
    fix = edit(source, 8, 8, ';')
    result = report(workspace, [fix])
    result.update(compile_success=False, sdk_seal='a' * 64, without_diagnostics=['Blocked'])
    row = result['units']['Module']
    row.update(source=str(source), reused=False, location_sha256={str(source): fix['source_sha256']})
    row['native'].update(success=False, interface_diagnostics=[])
    row['native']['diagnostics'][0].update(id=17, severity=4,
        expansion={'file': str(source), 'line': 2, 'column': 5},
        spelling={'file': str(source), 'line': 1, 'column': 1})
    return result


def test_editor_and_sarif_use_correct_origins_and_macro_locations(files):
    from scripts.objc3c_toolchain.workspace_diagnostics import export
    workspace, source = files
    data = compilation(workspace, source)
    editor = export(workspace, data, sarif=False)
    publication, = editor['publishDiagnostics']
    diagnostic, = publication['diagnostics']
    assert publication['uri'] == source.as_uri()
    assert diagnostic['range']['start'] == {'line': 1, 'character': 2}
    assert diagnostic['relatedInformation'][0]['location']['range']['start'] == {'line': 0, 'character': 0}
    action, = editor['codeActions']
    assert action['diagnostics'] == [diagnostic]
    assert action['data']['source_sha256'] == editor['source_sha256']
    assert action['edit'] == preview(workspace, data)['actions'][0]['edit']
    run, = export(workspace, data, sarif=True)['runs']
    assert run['properties']['without_diagnostics'] == ['Blocked']
    assert run['columnKind'] == 'utf16CodeUnits'
    assert run['artifacts'] == [{'location': {'uri': 't%C3%A9st.m'},
                                 'hashes': {'sha-256': editor['source_sha256'][source.as_uri()]}}]
    result, = run['results']
    assert result['ruleId'] == 'clang-17' and result['level'] == 'error'
    assert result['relatedLocations'][0]['physicalLocation']['region']['startLine'] == 1
    change, = result['fixes'][0]['artifactChanges']
    region = result['locations'][0]['physicalLocation']['region']
    assert region == {'startLine': 2, 'startColumn': 3, 'endLine': 2, 'endColumn': 3}
    assert change['replacements'] == [{'deletedRegion': region, 'insertedContent': {'text': ';'}}]


@pytest.mark.parametrize('damage', ['edit', 'removed', 'line', 'utf8', 'column', 'crlf', 'logical'])
def test_unmappable_locations_never_get_guessed_editor_coordinates(files, damage):
    from scripts.objc3c_toolchain.workspace_diagnostics import export
    workspace, source = files
    data = compilation(workspace, source)
    diagnostic = data['units']['Module']['native']['diagnostics'][0]
    if damage == 'edit':
        source.write_text('updated')
    elif damage == 'removed':
        source.unlink()
    else:
        diagnostic['expansion'].update({'line': {'line': 900}, 'utf8': {'column': 2},
            'column': {'column': 100}, 'crlf': {'line': 1, 'column': 4},
            'logical': {'file': 'virtual.m'}}[damage])
    editor = export(workspace, data, sarif=False)
    assert not editor['codeActions'] and editor['unlocated'][0]['code'] == 'clang-17'
    result, = export(workspace, data, sarif=True)['runs'][0]['results']
    assert 'locations' not in result
    if damage in ('edit', 'removed'):
        assert 'fixes' not in result and not editor['publishDiagnostics']
    else:
        assert result['fixes']  # Physical edits are independent of presumed locations.


def test_interface_diagnostics_failure_fallback_and_clean_reuse(files):
    from scripts.objc3c_toolchain.workspace_diagnostics import export
    workspace, source = files
    data = compilation(workspace, source)
    row = data['units']['Module']
    native = row['native']
    native['diagnostics'] = []
    native['interface_diagnostics'] = [{'stage': stage, 'code': 'O3IFC138', 'subject': 'fixture.Module',
                                        'message': 'identity mismatch'} for stage in ('import', 'publication')]
    editor = export(workspace, data, sarif=False)
    assert [item['code'] for item in editor['unlocated']] == ['objc3-import-O3IFC138', 'objc3-publication-O3IFC138']
    native.update(interface_diagnostics=[], failure='invalid invocation')
    result, = export(workspace, data, sarif=True)['runs'][0]['results']
    assert result['message']['text'] == 'invalid invocation'
    native.update(success=True, failure='')
    row['reused'] = True
    data.update(compile_success=True, without_diagnostics=[])
    assert export(workspace, data, sarif=False)['publishDiagnostics'] == [
        {'uri': source.as_uri(), 'diagnostics': []}]
    assert not export(workspace, data, sarif=True)['runs'][0]['results']


@pytest.mark.parametrize('field', ['sdk_seal', 'compile_success', 'without_diagnostics', 'severity', 'id', 'reused'])
def test_diagnostic_exports_reject_incomplete_reports(files, field):
    from scripts.objc3c_toolchain.workspace_diagnostics import export
    data = compilation(*files)
    row = data['units']['Module']
    target = data if field in data else row if field in row else row['native']['diagnostics'][0]
    del target[field]
    with pytest.raises(ValueError):
        export(files[0], data, sarif=True)


def test_standalone_exports_warm_warning_and_header_repair_without_sdk(files, tmp_path):
    workspace, source = files
    data = compilation(workspace, source)
    header = source.with_name('a #1.h')
    header.write_bytes(b'int x;')
    row = data['units']['Module']
    row.update(reused=True)
    row['location_sha256'][str(header)] = hashlib.sha256(header.read_bytes()).hexdigest()
    data.update(compile_success=True, without_diagnostics=[])
    row['native']['success'] = True
    diagnostic = row['native']['diagnostics'][0]
    diagnostic.update(severity=3, spelling={'file': str(header), 'line': 1, 'column': 5})
    diagnostic['edits'].append(edit(header, 4, 5, 'value'))
    (tmp_path / 'build-diagnostics.json').write_text(json.dumps(data))
    tools = Path(__file__).resolve().parents[2] / 'scripts/objc3c_toolchain'
    for name in ['source_graph.py', 'sdk_example.py', 'workspace_diagnostics.py']:
        shutil.copyfile(tools / name, tmp_path / name)
    command = [sys.executable, tmp_path / 'source_graph.py', '--workspace', workspace]
    sarif = json.loads(subprocess.check_output([*command, '--sarif', tmp_path], cwd=tmp_path))
    result, = sarif['runs'][0]['results']
    assert result['level'] == 'warning' and result['properties']['reused']
    changes = result['fixes'][0]['artifactChanges']
    assert {row['artifactLocation']['uri'] for row in changes} == {'a%20%231.h', 't%C3%A9st.m'}
    header.write_bytes(b'int y;')
    editor = json.loads(subprocess.check_output([*command, '--editor-diagnostics', tmp_path], cwd=tmp_path))
    warning, = editor['publishDiagnostics'][0]['diagnostics']
    assert warning['severity'] == 2 and 'relatedInformation' not in warning
    assert 'source changed' in warning['data']['fixUnavailable'] and not editor['codeActions']
    assert not (tmp_path / '__pycache__').exists()


def test_patch_roundtrip_shared_edits_and_physical_paths(files):
    from scripts.objc3c_toolchain.workspace_diagnostics import fix_patch
    workspace, source = files
    header = source.with_name('shared "file"\twith spaces.h')
    header.write_bytes(b'one\rtwo\r\nthree')
    shared = edit(header, 4, 7, '2')
    record = report(workspace, [shared, edit(source, 8, 8, 'b'), edit(source, 8, 8, 'a', True)],
                    [shared, edit(source, 9, 11, 'π')])
    original = source.read_bytes()
    patch = fix_patch(workspace, record)
    assert patch.count(b'diff --git ') == 2
    assert patch.count(b'\\ No newline at end of file') == 2
    assert source.read_bytes() == original
    assert header.read_bytes() == b'one\rtwo\r\nthree'
    subprocess.run(['git', 'apply', '--check'], cwd=workspace.parent, input=patch, check=True)
    subprocess.run(['git', 'apply'], cwd=workspace.parent, input=patch, check=True)
    assert source.read_bytes() == 'π\r\n🍐abaπ'.encode()
    assert header.read_bytes() == b'one\r2\r\nthree'
    subprocess.run(['git', 'apply', '--reverse'], cwd=workspace.parent, input=patch, check=True)
    assert source.read_bytes() == original


def test_fix_patch_offline_selection_and_no_partial_stdout(files, tmp_path):
    workspace, source = files
    record = report(workspace, [edit(source, 8, 9, 'α')], [edit(source, 8, 9, 'β')],
                    [edit(source, 10, 10, ';')])
    path = tmp_path / 'build-diagnostics.json'
    path.write_text(json.dumps(record))
    script = Path(__file__).resolve().parents[2] / 'scripts/objc3c_toolchain/source_graph.py'

    def run(*args):
        return subprocess.run([sys.executable, script, '--workspace', workspace, '--fix-patch', tmp_path,
                               *args], cwd=tmp_path, capture_output=True)

    failed = run()
    assert failed.returncode and not failed.stdout and b'conflicting' in failed.stderr
    missing = run('--fix-only', 'Module', '0', '--fix-only', 'Module', '4')
    assert missing.returncode and not missing.stdout and b'unavailable' in missing.stderr
    record['units']['Module']['native']['diagnostics'][0]['edits'][0]['source_sha256'] = '0' * 64
    path.write_text(json.dumps(record))
    for args in [(), ('--fix-only', 'Module', '0')]:
        stale = run(*args)
        assert stale.returncode and not stale.stdout and b'unavailable' in stale.stderr
    chosen = run('--fix-only', 'Module', '1', '--fix-only', 'Module', '2')
    assert chosen.returncode == 0, chosen.stderr
    subprocess.run(['git', 'apply'], cwd=workspace.parent, input=chosen.stdout, check=True)
    assert source.read_bytes() == 'π\r\n🍐βB;\n'.encode()


@pytest.mark.parametrize('text,reason', [('a', 'unchanged'), ('\x00', 'NUL')])
def test_patch_rejects_empty_or_binary_change(files, text, reason):
    from scripts.objc3c_toolchain.workspace_diagnostics import fix_patch
    workspace, source = files
    with pytest.raises(ValueError, match=reason):
        fix_patch(workspace, report(workspace, [edit(source, 8, 9, text)]))


def test_repository_cli_patch_applies_to_nested_workspace(files, tmp_path):
    workspace, source = files
    empty = source.with_name('empty.h')
    empty.touch()
    source.write_bytes(b'line\n' * 30)
    record = report(workspace, [edit(empty, 0, 0, 'π'), edit(source, 0, 1, 'L'), edit(source, 145, 149, 'last')])
    (tmp_path / 'build-diagnostics.json').write_text(json.dumps(record))
    subprocess.run(['git', 'init', '-q'], cwd=tmp_path, check=True)
    command = [sys.executable, '-m', 'scripts.objc3c_toolchain', 'build-packages', '--workspace', workspace]
    repo = Path(__file__).resolve().parents[2]
    patch = subprocess.check_output([*command, '--fix-patch', tmp_path], cwd=repo)
    subprocess.run(['git', 'apply', '--directory=' + workspace.parent.name], cwd=tmp_path, input=patch, check=True)
    assert source.read_bytes() == b'Line\n' + b'line\n' * 28 + b'last\n'
    assert empty.read_bytes() == 'π'.encode()
    invalid = subprocess.run([*command, '--preview-fixes', tmp_path, '--fix-only', 'Module', '0'],
                             cwd=repo, capture_output=True)
    assert invalid.returncode and not invalid.stdout and b'--fix-only requires --fix-patch' in invalid.stderr
