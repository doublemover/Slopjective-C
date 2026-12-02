"""Admit exact compiler products independently of Darwin runtime sources."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import tempfile

from .darwin_bootstrap import verify_macho
from .package import _digest, inventory

SCHEMA = 'objc3c.darwin-compiler-producer.v2'
LICENSES = tuple(f'{project}/LICENSE.TXT' for project in ('llvm', 'clang', 'compiler-rt'))
FILES = {'bin/clang', *LICENSES}
DIRECTORIES = {str(Path(name).parent) for name in FILES}


def input_key(inputs: dict) -> str:
    return _digest(inputs)


def make_receipt(inputs: dict, files: dict) -> dict:
    receipt = {'schema': SCHEMA, 'input_key': input_key(inputs), 'inputs': inputs, 'files': files}
    return {**receipt, 'seal_sha256': _digest(receipt)}


def verify_receipt(receipt: dict) -> None:
    inputs, files = receipt.get('inputs', {}), receipt.get('files', {})
    if (not inputs or set(files) != FILES or any(
            row.get('kind') != 'file' or not re.fullmatch(r'[0-9a-f]{64}', row.get('sha256', '')) or
            row.get('mode') != (0o755 if name == 'bin/clang' else 0o644) for name, row in files.items()) or
            receipt != make_receipt(inputs, files)):
        raise ValueError('Darwin compiler producer receipt differs from its input or product seal')


def restore(root: Path | None, inputs: dict) -> Path | None:
    if root is None:
        return None
    if root.is_symlink():
        raise ValueError('Darwin compiler cache cannot contain symlinks')
    candidate = root / input_key(inputs)
    if not candidate.exists() and not candidate.is_symlink():
        return None
    if candidate.is_symlink() or (candidate / 'compiler.json').is_symlink():
        raise ValueError('Darwin compiler cache cannot contain symlinks')
    if {path.relative_to(candidate).as_posix() for path in candidate.rglob('*')} != FILES | DIRECTORIES | {'compiler.json'}:
        raise ValueError('Darwin compiler cache differs from its expected product inventory')
    receipt = json.loads((candidate / 'compiler.json').read_bytes())
    files = {name: row for name, row in inventory(candidate).items()
             if name != 'compiler.json' and row['kind'] != 'directory'}
    verify_receipt(receipt)
    if receipt['inputs'] != inputs or receipt['files'] != files:
        raise ValueError('Darwin compiler cache differs from its configuration or product seal')
    verify_macho(candidate / 'bin/clang', 'executable')
    return candidate


def save(root: Path, inputs: dict, clang: Path, source: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if existing := restore(root, inputs):
        return existing
    destination = root / input_key(inputs)
    with tempfile.TemporaryDirectory(prefix='.compiler-', dir=root) as directory:
        candidate = Path(directory) / 'products'
        for name, path in [('bin/clang', clang), *((name, source / name) for name in LICENSES)]:
            target = candidate / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target).chmod(0o755 if name == 'bin/clang' else 0o644)
        verify_macho(candidate / 'bin/clang', 'executable')
        receipt = make_receipt(inputs, {name: row for name, row in inventory(candidate).items()
                                       if row['kind'] != 'directory'})
        (candidate / 'compiler.json').write_text(json.dumps(receipt, sort_keys=True) + '\n')
        try:
            candidate.rename(destination)
        except OSError:
            if not restore(root, inputs):
                raise
    return destination
