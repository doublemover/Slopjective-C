"""Read-only workspace previews for complete, source-bound native fix-it sets."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict, deque
import hashlib
from pathlib import Path
import re


class Source:
    def __init__(self, path):
        self.data = path.read_bytes()
        self.sha256 = hashlib.sha256(self.data).hexdigest()
        self.data.decode('utf-8')
        self.starts = [0]
        self.starts.extend(match.end() for match in re.finditer(rb'\r\n|\r|\n', self.data))

    def position(self, offset):
        if self.data[offset - 1:offset + 1] == b'\r\n':
            raise ValueError('edit splits a CRLF line ending')
        line = bisect_right(self.starts, offset) - 1
        prefix = self.data[self.starts[line]:offset].decode('utf-8')
        return {'line': line, 'character': len(prefix.encode('utf-16-le')) // 2}


def raw_bytes(value):
    if not isinstance(value, str) or len(value) % 2 or not re.fullmatch(r'[0-9a-fA-F]*', value):
        raise ValueError('invalid byte encoding in native edit')
    return bytes.fromhex(value)


def file_edits(source, edits):
    # Coalesce same-position insertions before handing them to an editor.
    # The LSP client must never have to guess Clang's insertion order.
    inserts, replacements = defaultdict(deque), []
    for edit in edits:
        if edit.get('source_sha256') != source.sha256:
            raise ValueError('source changed since compilation')
        start, end = edit.get('begin_offset'), edit.get('end_offset')
        before = edit.get('before_previous_insertions')
        if (type(start) is not int or type(end) is not int or type(before) is not bool
                or not 0 <= start <= end <= len(source.data)):
            raise ValueError('invalid native edit range or insertion order')
        text = raw_bytes(edit.get('replacement_bytes_hex')).decode('utf-8')
        if start == end:
            group = inserts[start]
            if before:
                group.appendleft(text)
            else:
                group.append(text)
        else:
            replacements.append((start, end, text))

    previous = 0
    merged = []
    for start, end, text in sorted(replacements):
        if start < previous:
            raise ValueError('overlapping native replacements')
        merged.append((start, end, ''.join(inserts.pop(start, ())) + text))
        previous = end
    merged.extend((offset, offset, ''.join(parts)) for offset, parts in inserts.items())
    result = []
    previous = 0
    for start, end, text in sorted(merged):
        if start < previous:
            raise ValueError('insertion inside a native replacement')
        result.append({'range': {'start': source.position(start), 'end': source.position(end)},
                       'newText': text})
        previous = end
    return result


def combine(actions):
    """Offer a single workspace edit only when every proposed change agrees."""
    def point(position):
        return position['line'], position['character']

    guards, files = {}, defaultdict(dict)
    for action in actions:
        guards.update(action['source_sha256'])
        for uri, edits in action['edit']['changes'].items():
            for edit in edits:
                span = edit['range']
                key = point(span['start']), point(span['end']), edit['newText']
                files[uri][key] = edit

    changes, conflicts = {}, []
    for uri, edits in sorted(files.items()):
        ordered = sorted(edits)
        # Clang supplies insertion ordering within a diagnostic only.
        for (start, end, _), (next_start, _, _) in zip(ordered, ordered[1:]):
            if next_start < end or next_start == start:
                conflicts.append(uri)
                break
        else:
            changes[uri] = [edits[key] for key in ordered]
    if conflicts or not changes:
        return None, conflicts
    return {'source_sha256': guards, 'edit': {'changes': changes}}, []


def preview(workspace: Path, report: dict) -> dict:
    workspace = workspace.resolve(strict=True)
    if (not isinstance(report, dict) or report.get('schema') != 'objc3c.workspace-diagnostics.v1'
            or report.get('workspace') != str(workspace) or not isinstance(report.get('units'), dict)):
        raise ValueError('expected compiler diagnostics from this workspace')
    actions, skipped, sources = [], [], {}
    for unit, row in sorted(report['units'].items()):
        native = row.get('native') if isinstance(row, dict) else None
        if (not isinstance(native, dict) or native.get('contract_id') != 'objc3c.native-diagnostics.v1'
                or not isinstance(native.get('diagnostics'), list)):
            raise ValueError('invalid native diagnostic record for ' + unit)
        for index, diagnostic in enumerate(native['diagnostics']):
            if not isinstance(diagnostic, dict) or not isinstance(diagnostic.get('edits'), list):
                raise ValueError('invalid native diagnostic for ' + unit)
            info = {'unit': unit, 'index': index, 'message': diagnostic.get('message'),
                    'location': diagnostic.get('expansion')}
            if diagnostic.get('edits_unavailable_reason'):
                skipped.append({**info, 'reason': diagnostic['edits_unavailable_reason']})
                continue
            if not diagnostic['edits']:
                continue
            try:
                changes, guards, files = {}, {}, defaultdict(list)
                for edit in diagnostic['edits']:
                    if not isinstance(edit, dict):
                        raise ValueError('invalid native edit')
                    filename = raw_bytes(edit.get('file_bytes_hex')).decode('utf-8')
                    path = Path(filename)
                    if (not path.is_absolute() or path.resolve(strict=True) != path
                            or not path.is_relative_to(workspace.parent) or not path.is_file()):
                        raise ValueError('edit does not name a physical workspace file')
                    files[path].append(edit)
                for path, edits in files.items():
                    if path not in sources:
                        sources[path] = Source(path)
                    changes[path.as_uri()] = file_edits(sources[path], edits)
                    guards[path.as_uri()] = sources[path].sha256
            except (OSError, ValueError, RuntimeError) as error:
                skipped.append({**info, 'reason': str(error)})
            else:
                actions.append({**info, 'source_sha256': guards, 'edit': {'changes': changes}})
    combined, conflicts = combine(actions)
    return {'schema': 'objc3c.workspace-fixes.v1', 'position_encoding': 'utf-16',
            'actions': actions, 'skipped': skipped, 'combined': combined, 'conflicts': conflicts}
