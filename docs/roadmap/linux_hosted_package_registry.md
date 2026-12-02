# Hosted immutable Linux packages

`objc3c-package registry-publish` prepares a static registry from a verified
[immutable package directory](linux_immutable_packages.md). Publish its
`archives/` directory and digest-named index snapshots at the same URL prefix.
`index.json` points to the latest index bytes. Use the `snapshot` path and
`index_sha256` from the publication receipt when recording a release's locks.
Keep earlier snapshots and archives available so consumers can resolve an older
release from an empty store after the latest index changes.

```sh
objc3c-package registry-publish --package ./published/CONTENT_SHA256 \
  --content-sha256 CONTENT_SHA256 --registry-dir ./registry

objc3c-package fetch \
  --index-url https://packages.example.org/index-INDEX_SHA256.json \
  --index-sha256 INDEX_SHA256 --content-sha256 CONTENT_SHA256 \
  --module fixture.Top top-v1 --store ./installed
```

Obtain the index digest, package digest, and native module identities from a
trusted release record. The `objc3c.package-registry.v1` index maps each package
content digest to its archive SHA-256 and byte count, producing SDK seal, target,
optimization, and native module identities. Fetch checks those locks and uses
the package installer to verify and publish the exact files. An absent lock,
unavailable archive, or mismatch makes the command fail.

Run the same fetch command with `--offline` to verify the pinned index and
installed package in the store without contacting the registry. Keep the entire
store, including its `.registry` directory, when moving it between compatible
hosts. Pass the fetched `package` path and the same content digest to
`objc3c-package consume`.

Installed binary package qualification publishes a real closure, deletes the
provider sources and build outputs, and fetches and executes the consumer
through the installed CLI. It stops the HTTP server, removes the hosted files,
relocates the store, and replays and executes from the cache. The qualification
receipt records both executions and the rejected missing content lock, wrong
module lock, and unavailable archive under `hosted_registry`.
