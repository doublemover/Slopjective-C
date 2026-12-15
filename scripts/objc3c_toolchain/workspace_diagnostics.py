"""Source-checked workspace diagnostic snapshots, editor actions and SARIF reports."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict, deque
import difflib
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import quote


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
        character = len(prefix.encode('utf-16-le')) // 2
        return {'line': line, 'character': character}


def raw_bytes(value):
    if not isinstance(value, str) or len(value) % 2 or not re.fullmatch(r'[0-9a-fA-F]*', value):
        raise ValueError('invalid byte encoding in native edit')
    return bytes.fromhex(value)


def file_edits(source, edits, *, include_offsets=False):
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
        change = {'range': {'start': source.position(start), 'end': source.position(end)}, 'newText': text}
        if include_offsets:
            change['offsets'] = (start, end)
        result.append(change)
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
    return _preview(workspace, report, {})


def _preview(workspace, report, sources, *, include_offsets=False):
    workspace = workspace.resolve(strict=True)
    if (not isinstance(report, dict) or report.get('schema') != 'objc3c.workspace-diagnostics.v1'
            or report.get('workspace') != str(workspace) or not isinstance(report.get('units'), dict)):
        raise ValueError('expected compiler diagnostics from this workspace')
    actions, skipped = [], []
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
                    changes[path.as_uri()] = file_edits(sources[path], edits, include_offsets=include_offsets)
                    guards[path.as_uri()] = sources[path].sha256
            except (OSError, ValueError, RuntimeError) as error:
                skipped.append({**info, 'reason': str(error)})
            else:
                actions.append({**info, 'source_sha256': guards, 'edit': {'changes': changes}})
    combined, conflicts = combine(actions)
    return {'schema': 'objc3c.workspace-fixes.v1', 'position_encoding': 'utf-16',
            'actions': actions, 'skipped': skipped, 'combined': combined, 'conflicts': conflicts}


def patch_path(prefix, relative):
    # Git's quoted path format uses octal escapes for individual bytes.
    raw = (prefix + '/' + relative).encode()
    if all(33 <= byte <= 126 and byte not in (34, 92) for byte in raw):
        return raw
    return b'"' + b''.join(bytes([byte]) if 32 <= byte <= 126 and byte not in (34, 92)
                           else b'\\%03o' % byte for byte in raw) + b'"'


def patch_lines(data):
    # Only LF delimits lines in a Git patch. Preserve CR and missing final LF.
    lines = data.split(b'\n')
    return [line + b'\n' for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])


def fix_patch(workspace, report, selection=()):
    """Render complete checked diagnostics from one immutable source snapshot."""
    sources = {}
    result = _preview(workspace, report, sources, include_offsets=True)
    actions = result['actions']
    if selection:
        keys = {(unit, index) for unit, index in selection}
        actions = [row for row in actions if (row['unit'], str(row['index'])) in keys]
        if len(actions) != len(keys):
            raise ValueError('unknown or unavailable fix, inspect --preview-fixes')
        combined, conflicts = combine(actions)
    else:
        if result['skipped']:
            raise ValueError('unavailable compiler fixes, inspect --preview-fixes or select --fix-only')
        combined, conflicts = result['combined'], result['conflicts']
    if conflicts:
        raise ValueError('conflicting compiler fixes, select --fix-only for ' + ', '.join(conflicts))
    if not combined:
        raise ValueError('no compiler fixes to export')

    root = workspace.resolve(strict=True).parent
    files = {path.as_uri(): (path, source) for path, source in sources.items()}
    patch = bytearray()
    for uri, edits in combined['edit']['changes'].items():
        path, source = files[uri]
        chunks, cursor = [], 0
        for edit in edits:
            start, end = edit['offsets']
            chunks.extend((source.data[cursor:start], edit['newText'].encode()))
            cursor = end
        updated = b''.join([*chunks, source.data[cursor:]])
        if updated == source.data:
            continue
        if b'\0' in source.data or b'\0' in updated:
            raise ValueError('cannot represent NUL bytes in a text patch')
        relative = path.relative_to(root).as_posix()
        before, after = patch_path('a', relative), patch_path('b', relative)
        patch.extend(b'diff --git ' + before + b' ' + after + b'\n')
        for line in difflib.diff_bytes(difflib.unified_diff, patch_lines(source.data),
                                       patch_lines(updated), before, after):
            patch.extend(line)
            if not line.endswith(b'\n'):
                patch.extend(b'\n\\ No newline at end of file\n')
    if not patch:
        raise ValueError('compiler fixes would leave all files unchanged')
    return bytes(patch)


def checked_location(root, hashes, location, sources):
    """Translate a presumed Clang byte column only against matching build inputs."""
    if not isinstance(location, dict):
        return None
    name, line, column = (location.get(key) for key in ('file', 'line', 'column'))
    if (not isinstance(name, str) or name not in hashes or type(line) is not int or line < 1
            or type(column) is not int or column < 1):
        return None
    path = Path(name)
    try:
        if not path.is_relative_to(root) or path.resolve(strict=True) != path or not path.is_file():
            return None
        if path not in sources:
            sources[path] = Source(path)
        source = sources[path]
        if source.sha256 != hashes[name] or line > len(source.starts):
            return None
        offset = source.starts[line - 1] + column - 1
        if offset > len(source.data) or (line < len(source.starts) and offset >= source.starts[line]):
            return None
        point = source.position(offset)
        return {'uri': path.as_uri(), 'range': {'start': point, 'end': point}}
    except (OSError, ValueError, RuntimeError):
        return None


def records(report, root, sources, fixes):
    actions = {(row['unit'], row['index']): row for row in fixes['actions']}
    skipped = {(row['unit'], row['index']): row['reason'] for row in fixes['skipped']}
    for unit, row in sorted(report['units'].items()):
        native = row['native']
        hashes = row.get('location_sha256', {})
        interfaces = native.get('interface_diagnostics')
        if (not isinstance(hashes, dict) or not isinstance(interfaces, list)
                or type(row.get('reused')) is not bool or type(native.get('success')) is not bool
                or not isinstance(row.get('source'), str) or not isinstance(native.get('failure', ''), str)):
            raise ValueError('invalid diagnostic inventory for ' + unit)
        for index, item in enumerate(native['diagnostics']):
            level = item.get('severity')
            if (type(level) is not int or level not in range(1, 6) or type(item.get('id')) is not int
                    or not isinstance(item.get('message'), str)):
                raise ValueError('invalid compiler diagnostic for ' + unit)
            data = {'unit': unit, 'index': index, 'reused': row['reused'], 'nativeSeverity': level}
            if (unit, index) in skipped:
                data['fixUnavailable'] = skipped[unit, index]
            primary = checked_location(root, hashes, item.get('expansion'), sources)
            spelling = checked_location(root, hashes, item.get('spelling'), sources)
            if not primary:
                data['expansion'] = item.get('expansion')
            yield {'code': 'clang-' + str(item['id']), 'message': item['message'],
                   'severity': 1 if level >= 4 else 2 if level == 3 else 3,
                   'location': primary, 'related': spelling if spelling != primary else None,
                   'action': actions.get((unit, index)), 'data': data}
        for item in interfaces:
            if (not isinstance(item, dict) or item.get('stage') not in ('import', 'publication')
                    or not isinstance(item.get('message'), str) or type(item.get('code')) not in (str, int)):
                raise ValueError('invalid interface diagnostic for ' + unit)
            yield {'code': 'objc3-' + item['stage'] + '-' + str(item['code']), 'message': item['message'],
                   'severity': 1 if not native['success'] else 2, 'location': None, 'related': None,
                   'action': None, 'data': {'unit': unit, 'subject': item.get('subject'), 'reused': row['reused']}}
        if not native['success'] and not interfaces and not any(d['severity'] >= 4 for d in native['diagnostics']):
            yield {'code': 'objc3-compile', 'message': native.get('failure') or 'Compilation failed',
                   'severity': 1, 'location': None, 'related': None, 'action': None, 'data': {'unit': unit}}


def editor_report(items, metadata, guards, primary):
    documents = {uri: [] for uri in primary}
    unlocated, actions = [], []
    for item in items:
        location = item['location']
        diagnostic = {'source': 'objc3c', 'code': item['code'], 'message': item['message'],
                      'severity': item['severity'], 'data': item['data']}
        if not location:
            unlocated.append(diagnostic)
            continue
        diagnostic['range'] = location['range']
        if item['related']:
            diagnostic['relatedInformation'] = [{'location': item['related'], 'message': 'Spelled here'}]
        documents.setdefault(location['uri'], []).append(diagnostic)
        action = item['action']
        if action:
            actions.append({'title': 'Fix: ' + item['message'], 'kind': 'quickfix',
                            'diagnostics': [diagnostic], 'edit': action['edit'],
                            'data': {'uri': location['uri'], 'source_sha256': action['source_sha256']}})
    return {'schema': 'objc3c.workspace-editor-diagnostics.v1', 'position_encoding': 'utf-16',
            **metadata, 'source_sha256': guards, 'unlocated': unlocated, 'codeActions': actions,
            'publishDiagnostics': [{'uri': uri, 'diagnostics': rows} for uri, rows in sorted(documents.items())]}


def sarif_region(span):
    return {end + suffix: span[end][key] + 1 for end in ('start', 'end')
            for suffix, key in [('Line', 'line'), ('Column', 'character')]}


def sarif_report(items, metadata, guards, paths):
    def artifact(uri):
        return {'uri': paths[uri]}

    def physical(location):
        return {'artifactLocation': artifact(location['uri']), 'region': sarif_region(location['range'])}

    results = []
    for item in items:
        result = {'ruleId': item['code'], 'level': {1: 'error', 2: 'warning', 3: 'note'}[item['severity']],
                  'message': {'text': item['message']}, 'properties': item['data']}
        if item['location']:
            result['locations'] = [{'physicalLocation': physical(item['location'])}]
        if item['related']:
            result['relatedLocations'] = [{'id': 1, 'physicalLocation': physical(item['related']),
                                           'message': {'text': 'Spelled here'}}]
        if item['action']:
            changes = []
            for uri, edits in sorted(item['action']['edit']['changes'].items()):
                replacements = [{'deletedRegion': sarif_region(edit['range']),
                                 'insertedContent': {'text': edit['newText']}} for edit in edits]
                changes.append({'artifactLocation': artifact(uri), 'replacements': replacements})
            result['fixes'] = [{'description': {'text': item['message']}, 'artifactChanges': changes}]
        results.append(result)
    driver = {'name': 'objc3c', 'rules': [{'id': code} for code in sorted({r['ruleId'] for r in results})]}
    return {'version': '2.1.0', '$schema': 'https://json.schemastore.org/sarif-2.1.0.json',
            'runs': [{'tool': {'driver': driver}, 'columnKind': 'utf16CodeUnits', 'properties': metadata,
                      'artifacts': [{'location': artifact(uri), 'hashes': {'sha-256': digest}}
                                    for uri, digest in sorted(guards.items())], 'results': results}]}


def export(workspace: Path, report: dict, *, sarif: bool) -> dict:
    sources = {}
    fixes = _preview(workspace, report, sources)
    root = workspace.resolve(strict=True).parent
    if (type(report.get('compile_success')) is not bool or not isinstance(report.get('sdk_seal'), str)
            or not isinstance(report.get('without_diagnostics'), list)
            or any(not isinstance(unit, str) for unit in report['without_diagnostics'])):
        raise ValueError('missing or invalid workspace compilation metadata')
    metadata = {key: report[key] for key in ('sdk_seal', 'compile_success', 'without_diagnostics')}
    items = list(records(report, root, sources, fixes))
    used = {loc['uri'] for item in items for loc in (item['location'], item['related']) if loc}
    for action in fixes['actions']:
        used.update(action['source_sha256'])
    primary = set()
    if not sarif:
        # Explicitly clear old diagnostics on unchanged, now clean primary files.
        for row in report['units'].values():
            location = checked_location(root, row.get('location_sha256', {}),
                                        {'file': row['source'], 'line': 1, 'column': 1}, sources)
            if location:
                primary.add(location['uri'])
        used.update(primary)
    guards = {path.as_uri(): source.sha256 for path, source in sources.items() if path.as_uri() in used}
    if not sarif:
        return editor_report(items, metadata, guards, primary)
    paths = {path.as_uri(): quote(path.relative_to(root).as_posix()) for path in sources}
    return sarif_report(items, metadata, guards, paths)


class ManifestLocations:
    """Locate JSON value tokens in the original file, before dependency sorting."""

    def __init__(self, path):
        self.source = Source(path)
        self.text = self.source.data.decode('utf-8')
        self.uri = path.as_uri()
        self.decoder = json.JSONDecoder()
        self.children = {}
        self.names = {}

    def members(self, start):
        # The manifest has already passed schema and duplicate-key checks.
        # Decode each direct child once, including any escaped keys or strings.
        if start not in self.children:
            space = re.compile(r'[ \t\r\n]*')
            obj = self.text[start] == '{'
            pos = space.match(self.text, start + 1).end()
            entries = {}
            while self.text[pos] not in ']}':
                key = len(entries)
                if obj:
                    key, pos = self.decoder.raw_decode(self.text, pos)
                    pos = space.match(self.text, pos).end()
                    pos = space.match(self.text, pos + 1).end()
                value, end = self.decoder.raw_decode(self.text, pos)
                entries[key] = (value, pos, end)
                pos = space.match(self.text, end).end()
                if self.text[pos] != ',':
                    break
                pos = space.match(self.text, pos + 1).end()
            self.children[start] = entries
        return self.children[start]

    def locate(self, keys, value):
        start = len(self.text) - len(self.text.lstrip())
        pointer = []
        for key in keys:
            entries = self.members(start)
            if isinstance(key, tuple):
                # Resolve by module identity, never by the normalized graph index.
                field, name = key
                if start not in self.names:
                    self.names[start] = {
                        (row['module']['canonical_name'] if field == 'module' else row['name']): i
                        for i, (row, _, _) in entries.items()}
                key = self.names[start][name]
            actual, start, end = entries[key]
            pointer.append(str(key).replace('~', '~0').replace('/', '~1'))
        if actual != value:
            raise ValueError('manifest changed while locating dependency: ' + self.uri)
        offset = len(self.text[:start].encode())
        limit = offset + len(self.text[start:end].encode())
        first = self.source.position(offset)
        return {'uri': self.uri, 'pointer': '/' + '/'.join(pointer), 'source_sha256': self.source.sha256,
                'line': first['line'] + 1, 'byte_column': offset - self.source.starts[first['line']] + 1,
                'range': {'start': first, 'end': self.source.position(limit)}}
