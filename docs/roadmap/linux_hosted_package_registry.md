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

## Lock and build an application

Use a [binary consumer manifest](linux_immutable_packages.md) to declare direct
dependencies. The following commands require the development package CLI after
Preview 3. Run them from the directory containing the `client` source root.
Replace the URL and digest with the snapshot and SHA-256 from your publisher.

```sh
objc3c-package lock --application client/application.json \
  --index-url https://packages.example.org/index-INDEX_SHA256.json \
  --index-sha256 INDEX_SHA256 --resolve > dependencies.lock.json

objc3c-package build --application client/application.json \
  --lock-file dependencies.lock.json --store ./installed --output-dir ./build
```

Commit the resulting lock alongside the application. It records one snapshot,
the language, standard, ownership, dependency identities, visibility, SPI grants
and the exact content digest supplying each direct module. It contains no local
paths. Source edits and changes in dependency order preserve the lock. Changing
an import's identity, visibility or grants requires regenerating it.

`--resolve` downloads the pinned index only. It matches the module name and
package identity exactly. If the same module occurs in multiple closures, choose
one with `--provider fixture.Top CONTENT_SHA256`. Repeat that option for each
ambiguous module. To create a lock without any network access, omit `--resolve`
and specify every direct provider. Neither form requires a compiler or SDK.
Review the generated lock before replacing an existing one.

For separate download and compilation steps, populate a store on a connected
host and move the complete store to a host with the same SDK.

```sh
objc3c-package restore --lock-file dependencies.lock.json --store ./installed
objc3c-package build --offline --application client/application.json \
  --lock-file dependencies.lock.json --store ./installed --output-dir ./build
```

Restore checks all requested identities, the SDK seal, target and optimization
against one verified index before fetching archives. It fetches each distinct
package once and checks shared modules for conflicting providers. A failed
restore can leave individually verified packages in the store for a retry.
Both commands accept `--offline` and recheck cached files. Keep the store and
build output separate from each other, the SDK and the application source tree.

Build compiles, links and runs the application. Its `consumer-report.json`
records the lock digest, package cache hits, selected module owners and executable
digest. A shared provider contributes one object to the link. The installed
qualification exercises two independent publishers with a common dependency,
removes the registry, moves the store and runs the application offline.

## Restore dependencies for a source library

A local library can import installed providers and publish its own interface.
Use `--library` to read the library's source package manifest. The lock covers
all direct dependencies of that library. For example, the SDK's `fixture.Top`
library imports `fixture.Left` and `fixture.Right`. With both packages published
in the same snapshot, run these commands from a copy of the example workspace.

```sh
objc3c-package lock --library top/package.json --resolve \
  --index-url https://packages.example.org/index-INDEX_SHA256.json \
  --index-sha256 INDEX_SHA256 > top.lock.json
objc3c-package restore --lock-file top.lock.json --store installed
```

Save this workspace as `libraries.json` beside `top.lock.json`.

```json
{
  "schema": "objc3c.source-workspace.v4",
  "packages": ["top/package.json"],
  "binary_packages": [
    { "consumer": "fixture.Top", "lock_file": "top.lock.json", "store": "installed" }
  ],
  "libraries": [{ "name": "fixture.Top", "package": "top-v1" }]
}
```

```sh
objc3c-build --workspace libraries.json --plan
objc3c-build --workspace libraries.json --output-dir build --optimization O2
objc3c-package publish --build-dir build --store published
```

Both planning and building operate offline. They read the restored directories,
check the module identities against the lock and require the same consumer mode,
visibility and SPI grants. The workspace plan includes the lock file digest.
The published result includes Top and its installed dependencies. Use the same
optimization as the providers.

Use `"consumer": "@application"` for a matching application lock. Use
`@application.Viewer` for a named product called `Viewer`.

## Lock an entire workspace to one snapshot

For a workspace that takes all hosted imports from one registry, declare
one shared lock and store. Use this array as the value of `binary_packages`
in the [source workspace](linux_source_packages.md).

```json
[{ "workspace_lock": "dependencies.lock.json", "store": "installed" }]
```

Generate the lock from all local packages and applications. The lock file
and store can both be absent when you run this command.

```sh
objc3c-package lock --workspace workspace.json --resolve \
  --index-url "$INDEX_URL" --index-sha256 "$INDEX_SHA256" > proposed.lock.json
```

Review the result and save it as `dependencies.lock.json`. Each hosted
module has one provider across the workspace. The resolver chooses a common
target, SDK seal and optimization for all imports. It keeps each consumer's
visibility and SPI grants separate. Local imports stay in the workspace
manifests. Source edits and dependency reordering leave the lock unchanged.

```sh
objc3c-package check-lock --workspace workspace.json
objc3c-package check-lock --workspace workspace.json --index-file snapshot.json
objc3c-package restore --workspace workspace.json --jobs 4
objc3c-build --workspace workspace.json --output-dir build
```

Both checks run offline without an SDK or an installed store. The first
checks declarations and store placement. It reports `index_checked` as
false. The second also verifies the snapshot digest, finds each locked
provider in that snapshot and checks the common build. It lists the
transitive module inventory and counts each distinct archive once. Restore
verifies the archive bytes and installed modules against the selected SDK.

Use the shared lock as the only entry in `binary_packages`. If consumers
use separate snapshots or stores, give them individual locks instead.

## Restore a workspace with individual locks

A consumer can mix local and hosted dependencies. List the local package
manifests in `packages` and declare one registry entry per consumer in
`binary_packages`. For example, a local library and a named application can
share one store.

```json
[
  { "consumer": "fixture.Top", "lock_file": "top.lock.json", "store": "installed" },
  { "consumer": "@application.Viewer", "lock_file": "viewer.lock.json", "store": "installed" }
]
```

Generate each lock from the workspace. Local dependencies stay pinned by the
workspace manifests. The lock covers all remaining direct imports, including
their visibility and SPI grants. Lock generation works before the store or
the other lock files exist.

```sh
objc3c-package lock --workspace workspace.json --consumer fixture.Top --resolve \
  --index-url "$INDEX_URL" --index-sha256 "$INDEX_SHA256" > top.lock.json
objc3c-package lock --workspace workspace.json --consumer @application.Viewer --resolve \
  --index-url "$INDEX_URL" --index-sha256 "$INDEX_SHA256" > viewer.lock.json
objc3c-package restore --workspace workspace.json
objc3c-package restore --workspace workspace.json --offline
objc3c-build --workspace workspace.json --output-dir build --product Viewer
```

Restore checks all contracts and pinned indexes before fetching archives.
Consumers sharing a store and snapshot fetch a common archive once. The
command validates the assembled graph before reporting success. A failed
transfer can leave verified packages available for retry. Keep stores separate
from the SDK, source directories and manifest files. Offline replay requires
the cached index and installed packages in each declared store.

## Choose a build from a multi-architecture index

Resolution requires the same target triple, producing SDK seal and
optimization mode for every direct dependency. If only one build supplies
all imports, the resolver uses it. An explicit provider also constrains the
remaining imports. If several builds still match, the diagnostic lists
them. Supply the filters needed to select one. Multiple providers for the
same module within that build still require an explicit provider choice.

```sh
objc3c-package lock --workspace workspace.json --consumer fixture.Top \
  --resolve --index-url "$INDEX_URL" --index-sha256 "$INDEX_SHA256" \
  --index-file ./snapshot.json --target x86_64-unknown-linux-gnu \
  --sdk-seal "$SDK_SEAL" --optimization O2 > top.lock.json
```

With `--index-file`, resolution reads a local snapshot and verifies its exact
bytes against the index digest without making a network request. The lock
retains the hosted URL. The same snapshot and choices produce the same lock
online and offline. Omit `--index-file` to fetch the snapshot from the URL.
The three build filters also work for standalone applications and libraries.

## Preview restore costs

```sh
objc3c-package restore --workspace workspace.json --plan
objc3c-package restore --lock-file dependencies.lock.json --store ./installed --offline --plan
```

Planning checks the index, SDK identity and contents of cached packages.
It writes nothing to the stores and downloads no archives. Online planning
can fetch a missing index. The `download_bytes` total counts archive bytes
only. Use the per-package action to distinguish a verified cache hit
(`cached`), a new transfer (`download`), a copy to another store (`copy`)
and reuse of a destination already in the plan (`shared`). A later consumer's
cached package or index can satisfy an earlier consumer's online request.

An offline plan requires each store to have its own verified inputs.
A successful plan reports `PLANNED`. Run restore to install the packages
and check the assembled dependency graph.

## Restore providers in parallel

Use `--jobs` on a workspace or a single lock. A locked build uses the same
worker limit for restore and compilation. The two phases run in order.

```sh
objc3c-package restore --workspace workspace.json --jobs 4
objc3c-package restore --workspace workspace.json --jobs 4 --offline
```

Restore defaults to one worker. With multiple workers, independent snapshots
resolve concurrently before the first archive transfer. Restore and restore
planning can then verify independent packages in parallel. Each store
serializes publication.
Report entries stay in request order even when transfers finish out of order.

During online restore, consumers in separate stores can share a pinned index
response and a verified package with the same content digest. Each store
gets its own copy. Offline restore checks every store independently and
fails if a required index or package is missing. If a transfer fails, rerun
the command to reuse any packages already installed and verified.

## Refresh a lock without changing unrelated providers

When a publisher adds a second build of an existing package, a fresh
resolution may need an explicit choice. Use the committed lock to preserve
the content digests of existing imports while resolving new ones. The next
snapshot must still contain each retained provider with its locked module
identity. Build filters and the common target, SDK seal and optimization
checks apply to the entire selection.

For example, review a new snapshot before updating a shared workspace lock.

```sh
objc3c-package lock --workspace workspace.json --resolve \
  --previous-lock dependencies.lock.json --review \
  --index-url "$INDEX_URL" --index-sha256 "$INDEX_SHA256" \
  --index-file snapshot.json > review.json
jq 'del(.lock)' review.json
```

The review shows the old and new index pins, changes to provider digests,
unchanged module names and both versions of any changed consumer contracts.
Check visibility, SPI grants and ownership even if the provider digests
match. Removed imports disappear from the proposed lock. Shared imports
remain pinned as long as any consumer still needs them.

To reconsider a specific module, repeat the command with
`--update MODULE`. If the new snapshot offers several compatible choices,
use `--provider MODULE CONTENT_SHA256` instead. A changed package identity
or missing provider requires one of these explicit choices. Updating one
module cannot silently switch another module to a different SDK build.

After review, extract the proposed lock from that same result. This avoids
a second resolution. Keep the previous lock separate from command output
so shell redirection cannot truncate it before the command reads it.

```sh
jq -e '.lock' review.json > dependencies.next.json &&
  mv dependencies.next.json dependencies.lock.json
objc3c-package check-lock --workspace workspace.json --index-file snapshot.json
```

Without `--review`, the command prints the proposed lock directly. The same
refresh options work with `--application`, `--library` and individual
workspace consumers. Use a previous lock of the corresponding kind.
Resolution checks the pinned index. Restore verifies the archives and
installed files.

## Prepare an offline mirror for empty stores

Use `mirror` on a connected machine to collect the exact snapshots and
archives required by one or more locks. The command needs the package CLI
and the lock files. It does not need the producing SDK, workspace sources
or a populated package store. Repeat `--lock-file` for application, library
or shared workspace locks.

Preview the transfer before collecting files. Both commands accept the same
worker limit for independent snapshots and archives.

```sh
objc3c-package mirror --plan --lock-file dependencies.lock.json \
  --lock-file tools.lock.json --mirror-dir ./media --jobs 4
objc3c-package mirror --lock-file dependencies.lock.json \
  --lock-file tools.lock.json --mirror-dir ./media --jobs 4
```

A plan reads missing indexes over HTTP, verifies any existing media and
leaves the mirror untouched. Its `media` entries identify each distinct archive,
the locks that require it and the action (`cached` or `download`). Add
`missing_index_bytes` and `download_bytes` to estimate the additional file
bytes for collection. An empty mirror needs `index_bytes` plus `archive_bytes`.
These sizes exclude filesystem overhead and temporary staging space.

Use `--offline --plan` to inventory an interrupted transfer with no HTTP.
All pinned indexes must already be present. Missing archives appear in the
plan, while damaged files fail verification. The `pending_contracts` list
identifies locks whose full dependency checks require missing archives.
A plan reports `PLANNED` even when all files are present. Use `--offline`
without `--plan` to require complete media and verify every contract.

The mirror contains `index-INDEX_SHA256.json` snapshots and
`archives/ARCHIVE_SHA256.zip` files. It retains the complete pinned index
bytes but downloads only the archives selected by the locks. Locks can
target different SDKs. Each lock must resolve to a compatible set of
providers. The receipt lists distinct lock, index and archive digests.
`archive_bytes` counts required archives once each. `download_bytes`
counts archive bytes fetched during this invocation.

For CI, transfer the mirror as one artifact and use the original committed
locks on each worker. Verify the media without network access or writes,
then preview and perform a workspace restore.

```sh
objc3c-package mirror --offline --mirror-dir ./media \
  --lock-file dependencies.lock.json --lock-file tools.lock.json
objc3c-package restore --workspace workspace.json --mirror-dir ./media --plan
objc3c-package restore --workspace workspace.json --mirror-dir ./media --jobs 4
```

`--mirror-dir` on `restore`, `fetch` or `build` disables HTTP requests.
An existing valid store entry takes priority. For a cache miss the worker
checks the pinned snapshot, archive size and digest, package contents,
module identities and compatibility with its SDK. A restore plan marks
these transfers as `mirror` with zero download bytes. Missing or damaged
media fails the operation. Keep the mirror outside the destination store
and build directory.

After restoration the store works with `--offline` alone. To build a single
locked client directly from a mirror, use the following command.

```sh
objc3c-package build --application client/application.json \
  --lock-file dependencies.lock.json --mirror-dir ./media \
  --store ./installed --output-dir ./build --jobs 4
```

Reusing a mirror directory verifies existing media and fetches only missing
files. Interrupted collections can leave verified archives for retry.
Snapshots are published after the selected archives and consumer contracts
verify. Use a fresh directory to distribute only the current selection.

### Assemble a smaller mirror from existing media

Use `--from-mirror` to collect just the files required by the selected locks
in a fresh destination. Repeat it to combine separate CI artifacts. One
input can supply an index and another can supply the matching archive.
No SDK or network access is required.

```sh
objc3c-package mirror --lock-file dependencies.lock.json --mirror-dir ./selected \
  --from-mirror ./previous --from-mirror ./worker --plan
objc3c-package mirror --lock-file dependencies.lock.json --mirror-dir ./selected \
  --from-mirror ./previous --from-mirror ./worker --jobs 4
objc3c-package mirror --lock-file dependencies.lock.json --mirror-dir ./selected --offline
```

The destination takes priority, followed by the input directories in command
order. The first matching file must verify. A damaged file stops collection
even when another copy is available. The builder copies independent bytes,
checks each staged archive against its lock and publishes the required
snapshots after validating the consumers. You can move or delete the input
mirrors afterwards. Keep the destination separate from every input. Existing
unrelated destination files are left alone.

With `--from-mirror`, a plan labels archives `cached`, `copy` or `missing`.
All pinned indexes must be available to resolve the locks. Collection fails
if any required media is missing. Add `--allow-downloads` to both the plan
and collection commands to fill gaps from the locked registry. The plan
then fetches missing indexes and labels missing archives `download` without
fetching them. The separate `--offline` command above verifies the completed
destination on its own.

For a collection with local inputs, `copy_bytes` and `download_bytes` count
archive traffic. `copy_index_bytes` and `download_index_bytes` count snapshot
traffic. Shared files count once. The plan's `missing_index_bytes` includes
both local and remote snapshots absent from the destination.
