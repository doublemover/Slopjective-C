"""Replay the parcel consumer against a local registry and a relocated offline cache."""
from __future__ import annotations

import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sdk', type=Path)
    parser.add_argument('example_output', type=Path, help='completed output directory from run.sh')
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[2]
    root = args.example_output.resolve(strict=True)
    client = root / 'client/application.json'
    digest = json.loads((root / 'publication.json').read_bytes())['content_sha256']
    output = root / 'registry-replay'
    output.mkdir()
    store = output / 'cache'
    lock = output / 'dependencies.lock.json'

    def package(*arguments: str | Path) -> dict:
        command = [sys.executable, '-B', '-m', 'scripts.objc3c_toolchain', 'packages',
                   '--sdk-root', args.sdk.resolve(strict=True), *arguments]
        return json.loads(subprocess.check_output(command, cwd=repo,
                          env={**os.environ, 'NO_PROXY': '127.0.0.1', 'no_proxy': '127.0.0.1'}))

    with TemporaryDirectory() as host:
        publication = package('registry-publish', '--package', root / 'published' / digest,
                              '--content-sha256', digest, '--registry-dir', host)
        handler = partial(SimpleHTTPRequestHandler, directory=host)
        with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/{Path(publication['snapshot']).name}"
                pins = package('lock', '--application', client, '--index-url', url,
                               '--index-sha256', publication['index_sha256'], '--resolve')
                lock.write_text(json.dumps(pins, indent=2, sort_keys=True) + '\n')
                package('restore', '--lock-file', lock, '--store', store)
            finally:
                server.shutdown()
                thread.join()

    moved = store.rename(output / 'relocated cache')
    build = output / 'build'
    result = package('build', '--offline', '--lock-file', lock, '--store', moved,
                     '--application', client, '--output-dir', build)
    if (result['module_package_content_sha256'] != {'Parcel.Quotes': digest} or
            result['provider_compilations'] or not result['registry']['packages'][0]['cache_hit']):
        raise SystemExit('offline build did not reuse the published Parcel.Quotes object')
    quotes = (build / 'execution.log').read_bytes()
    if quotes != (root / 'consumer-build/execution.log').read_bytes():
        raise SystemExit('offline quote output differs from the original consumer')
    sys.stdout.buffer.write(quotes)


if __name__ == '__main__':
    main()
