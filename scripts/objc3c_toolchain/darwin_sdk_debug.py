"""Bind relocated Darwin source locations to the exact linked Mach-O images."""
from __future__ import annotations

from pathlib import Path
import re
import struct
from uuid import UUID

from .darwin_bootstrap import MACHO_TYPES, verify_macho


ROLE_SOURCES = ('main', 'provider')
ROUTES = ('static', 'dynamic')
NM = '/usr/bin/nm'
RUNTIME_SOURCE = '/native/objc3c/src/runtime/platform/darwin_registration.c'


def image_uuid(path: Path, kind: str) -> str:
    """Read a single LC_UUID from a thin Apple Silicon image."""
    with path.open('rb') as image:
        header = image.read(32)
        if len(header) != 32:
            raise ValueError(f'missing Mach-O header at {path}')
        magic, cpu, _, file_type, count, size, _, _ = struct.unpack('<8I', header)
        end = len(header) + size
        if (magic != 0xfeedfacf or cpu != 0x0100000c or file_type != MACHO_TYPES[kind] or
                not count or size < count * 8 or end > path.stat().st_size):
            raise ValueError(f'expected a thin arm64 Mach-O {kind} at {path}')
        identity = None
        for _ in range(count):
            start = image.tell()
            if start + 8 > end:
                raise ValueError(f'incomplete Mach-O load commands at {path}')
            command, length = struct.unpack('<2I', image.read(8))
            if length < 8 or length % 8 or start + length > end:
                raise ValueError(f'invalid Mach-O load command size at {path}')
            if command == 0x1B:  # LC_UUID
                if identity is not None or length != 24:
                    raise ValueError(f'invalid or duplicate Mach-O UUID at {path}')
                identity = UUID(bytes=image.read(16))
            image.seek(start + length)
        if image.tell() != end or identity is None or not identity.int:
            raise ValueError(f'missing exact Mach-O UUID at {path}')
        return str(identity)


def paired_uuid(executable: Path, debug: Path) -> str:
    identity = image_uuid(executable, 'executable')
    if image_uuid(debug, 'debug_info') != identity:
        raise ValueError(f'Mach-O executable and dSYM UUIDs differ for {executable.name}')
    return identity


def compile_units(transcript: str, sources: tuple[Path, ...], *, static_runtime: bool = False) -> list[str]:
    units = re.findall(r'(?m)^Verifying unit: [0-9]+ / [0-9]+, "(.+)"$', transcript)
    runtime = [unit for unit in units if static_runtime and unit.endswith(RUNTIME_SOURCE)]
    expected = sorted(map(str, sources))
    if (len(runtime) > 1 or sorted(unit for unit in units if unit not in runtime) != expected or
            'No errors.' not in transcript.splitlines()):
        raise ValueError('verified Mach-O DWARF does not contain exactly its installed source units')
    return sorted(units)


def entry_pc(symbols: str) -> str:
    matches = re.findall(r'(?m)^([0-9a-fA-F]+) [Tt] _main$', symbols)
    if len(matches) != 1 or not int(matches[0], 16):
        raise ValueError('linked Mach-O executable lacks one defined main symbol')
    return hex(int(matches[0], 16))


def source_location(transcript: str, address: str, source: Path) -> dict:
    source_name = re.escape(str(source))
    declarations = re.findall(r'(?m)^\s*DW_AT_decl_file\s+\("' + source_name + r'"\)$',
                              transcript)
    lines = re.findall(r"(?m)^Line info: file '(.+)', line ([0-9]+),", transcript)
    entries = re.findall(r'(?m)^\s*DW_AT_decl_line\s+\(([0-9]+)\)$', transcript)
    if (not re.search(r'(?m)^\s*DW_AT_name\s+\("main"\)$', transcript) or
            len(declarations) != 1 or len(entries) != 1 or not int(entries[0]) or
            len(lines) != 1 or Path(lines[0][0]).name != source.name or not int(lines[0][1])):
        raise ValueError(f'Mach-O entry address {address} did not resolve to installed {source}')
    return {'address': address, 'source': str(source),
            'declaration_line': int(entries[0]), 'line': int(lines[0][1])}


def qualify(native, dwarf: Path, dsymutil: str | Path, project: Path, source_dir: Path) -> dict:
    sources = tuple(source_dir / (name + '.m') for name in ROLE_SOURCES)
    objects = {}
    for name, source in zip(ROLE_SOURCES, sources):
        obj = project / (name + '.o')
        objects[name] = verify_macho(obj, 'object')
        objects[name]['source_units'] = compile_units(native(dwarf, '--verify', obj), (source,))

    executables = {}
    for name in ROUTES:
        binary = project / name
        bundle = project / (name + '.dSYM')
        debug = bundle / 'Contents/Resources/DWARF' / name
        native(dsymutil, binary, '-o', bundle)
        artifact = verify_macho(debug, 'debug_info')
        identity = paired_uuid(binary, debug)
        sources_verified = compile_units(native(dwarf, '--verify', debug), sources,
                                         static_runtime=name == 'static')
        address = entry_pc(native(NM, '-n', '-g', '-U', binary))
        location = source_location(native(dwarf, '--lookup=' + address, debug), address, sources[0])
        executables[name] = {'uuid': identity, 'dwarf': artifact, 'source_units': sources_verified,
                             'entry': location}
    if executables['static']['uuid'] == executables['dynamic']['uuid']:
        raise ValueError('static and dynamic Darwin links share a Mach-O UUID')
    return {'objects': objects, 'executables': executables}


def verify_retained(root: Path, directory: str, qualified: dict) -> None:
    from .darwin_evidence import PRODUCT_BYTES, require_macho, retained
    from .darwin_sdk import DEMO, DRIVER

    installed = qualified['installation']
    prefix = Path(installed['prefix'])
    dwarf, driver = prefix / 'bin/llvm-dwarfdump', prefix / DRIVER
    dsymutil = installed['host']['tools']['dsymutil']['path']
    artifacts, commands = qualified['artifacts'], qualified['commands']
    debug = artifacts['debug']
    project = Path(artifacts['static']['path']).parent
    sources = tuple(prefix / DEMO / (name + '.m') for name in ROLE_SOURCES)

    def transcript(*argv):
        args = list(map(str, argv))
        matches = [row['stdout'].strip() for row in commands
                   if row['argv'] == args and row['exit_status'] == 0]
        if len(matches) != 1:
            raise ValueError(f'Darwin retained debug evidence missed a command for {args[-1]}')
        return matches[0]

    if set(debug['objects']) != set(ROLE_SOURCES) or set(debug['executables']) != set(ROUTES):
        raise ValueError('Darwin retained debug evidence lacks both object and link routes')
    for name, source in zip(ROLE_SOURCES, sources):
        obj = project / (name + '.o')
        record = debug['objects'][name]
        require_macho(root, directory + obj.name, record, 'object')
        if (record['path'] != str(obj) or
                record['source_units'] != compile_units(transcript(dwarf, '--verify', obj), (source,)) or
                not any(row['argv'][0] == str(driver) and row['exit_status'] == 0 and
                        '-gdwarf-4' in row['argv'] and
                        row['argv'][-4:] == ['-c', str(source), '-o', obj.name]
                        for row in commands)):
            raise ValueError(f'Darwin retained object cannot be traced to its installed source: {name}')
    if debug['objects']['provider']['sha256'] != artifacts['provider.o']['sha256']:
        raise ValueError('Darwin retained provider debug evidence does not match the linked object')

    uuids = set()
    for name in ROUTES:
        binary = project / name
        bundle = project / (name + '.dSYM')
        path = bundle / 'Contents/Resources/DWARF' / name
        record = debug['executables'][name]
        relative = directory + path.relative_to(project).as_posix()
        require_macho(root, relative, record['dwarf'], 'debug_info')
        identity = paired_uuid(retained(root, directory + name, limit=PRODUCT_BYTES),
                               retained(root, relative, limit=PRODUCT_BYTES))
        transcript(dsymutil, binary, '-o', bundle)
        address = entry_pc(transcript(NM, '-n', '-g', '-U', binary))
        link = [str(driver)]
        if name == 'static':
            link += ['--runtime-link=static']
        link += ['main.o', 'libprovider.a', '-o', name]
        if (artifacts[name]['path'] != str(binary) or record['dwarf']['path'] != str(path) or
                record['uuid'] != identity or identity in uuids or
                record['source_units'] != compile_units(transcript(dwarf, '--verify', path), sources,
                                                        static_runtime=name == 'static') or
                record['entry'] != source_location(transcript(dwarf, '--lookup=' + address, path),
                                                   address, sources[0]) or
                not any(row['argv'] == link and row['exit_status'] == 0 for row in commands)):
            raise ValueError(f'Darwin retained dSYM does not map the linked {name} executable to its installed source')
        uuids.add(identity)
