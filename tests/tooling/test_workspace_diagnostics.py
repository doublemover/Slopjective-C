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
