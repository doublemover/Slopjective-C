# Offline Linux source packages

The installed `objc3c-build` command builds an explicit local package graph with
the qualified native compiler. It resolves exact package identities, builds each
module once in dependency order, imports locked semantic interfaces and produces
libraries or a linked application. Application builds also run the result. No dependency is fetched or selected by version range.

```sh
cp -R "$OBJC3C_SDK_ROOT/share/objc3c/examples/packages" ./packages
objc3c-build --workspace ./packages/workspace.json \
  --output-dir ./package-build --optimization O2
```

The repository command is equivalent:

```sh
npm run objc3c -- build-packages --workspace ./packages/workspace.json \
  --output-dir ./package-build --optimization O2
```

Select an installed SDK with `OBJC3C_SDK_ROOT` or `--sdk-root`. The SDK is verified
before and after building. Sources and output must be outside that immutable SDK.
Output may live under the workspace, such as `packages/build`, but must be
separate from every package/application source root, including unused packages.
The installed example is copied to an editable workspace above.

An eager C++ import lists the admitted interface and sidecar paths in the
compiler's make depfile. Compiler-generated in-memory includes do not appear
as disk dependencies. The installed graph checks the complete transitive
artifact set before testing reuse and invalidation.

## Workspace and package contracts

A workspace uses `schema: "objc3c.source-workspace.v4"`, a `packages` array of
relative package-manifest paths, and one product declaration. Use `application`
for one executable, `applications` for named executables or `libraries` for
library roots. Each application specifies a relative `root`, relative `source`, explicit `language`, `standard`,
`ownership`, and `dependencies`.

Each package manifest uses `schema: "objc3c.source-package.v4"`, a canonical
module `name`, an exact opaque `package` identity, a relative `source`,
`language`, `standard`, `ownership`, `provider_ownership`, and `dependencies`. Its source root is the manifest's directory.
Application and package roots must be separate. Source paths and symbolic links
cannot escape their roots; source directory links are rejected.

Every dependency contains `name`, `package`, and `visibility` (`public` or
`private`). The package identity must match exactly. All edges currently require
the same language, standard and ownership mode. Cross-language imports require explicit adaptation. A closed C ABI provider can
select a different `provider_ownership` through the explicit
[ownership projection contract](linux_ownership_projections.md).
A plain C++ provider can specify `"provider_language": "c++"` and
`"provider_ownership": "none"` to export a checked C ABI to Objective-C++.
Its dependency-free provider source uses the same C++ standard as the application.
Unknown fields, duplicate modules/edges, unresolved locks and cycles are errors.
The planner validates unused declarations and builds the dependencies reachable
from the requested application or library roots.

Use `objc3c-build --workspace ./packages/workspace.json --plan` or
`npm run objc3c -- build-packages --workspace ./packages/workspace.json --plan`
to validate the same locks without invoking the compiler. The JSON includes
mode and visibility for every package, the selected dependency-first order,
unused packages, and the application and package readiness stages. For each node,
`visible_imports` lists its direct locks and the modules re-exported by those
locks. For each package, `reexports` lists the modules its importers can see via
public edges. Source-directed modes still need to import the relevant direct
module, and SPI grants apply only to their explicit locks. Paths are
relative to the workspace. The report hashes those manifests and gives the plan
its own SHA-256. The subsequent build records that SHA-256, including on a warm
parallel run. Lock failures identify the importing node, relative manifest and
expected identity. A mismatched identity also shows the declared identity,
visibility and provider manifest. Cycle diagnostics list the complete cycle
and identify the manifest, package and visibility of each import. Planning
needs no SDK or output directory.

Build failures print the native diagnostic and the path to the full log.
For a missing header, look in `lookup.log` for the preprocessing command.
For an invalid import, `compile.log` contains the compiler output and
`compile-result.json` records the command and exit status. Parallel builds
report errors from the other compilers already running in stable module
order. The builder skips dependent work after a failed compile. Relocatable
links write `combine.log` and application links write `link.log`.

The v4 manifests require every mode field and reject earlier versions. Supported modes are:

| Language        | Standard         | Ownership      | Source suffix         |
| --------------- | ---------------- | -------------- | --------------------- |
| `objective-c`   | `c17`            | `arc` or `mrc` | `.m`, `.objc3`        |
| `objective-c++` | `c++20`, `c++23` | `arc` or `mrc` | `.mm`                 |
| `c++`           | `c++20`, `c++23` | `none`         | `.cpp`, `.cc`, `.cxx` |

Regenerate manifests with explicit modes and rebuild package outputs. The compiler
interface identity must reproduce the requested language, standard, ownership and
runtime. Objective-C modes use source-directed imports; plain C++ uses the locked
imports supplied by its manifest.

An Objective-C or Objective-C++ provider may declare its owning module with
`@module fixture.Leaf;` in its primary source file. The compiler checks the
dotted name against the package selected by the workspace. A different name,
a second declaration, or a declaration in an included header is an error at
the source location. Source `@import` uses the same direct dependency locks
and visibility rules as the workspace. A standalone Clang invocation with a
source module declaration supplies the expected identity with
`-fmodule-name=fixture.Leaf`.

Native semantic imports enforce visibility. A public edge re-exports its module;
a private edge remains available to its declaring module. Physical availability
of a transitive artifact does not expose its declarations to an importer. The
installed diamond example uses a type through two public edges and separately
checks rejection of a private transitive module.

```mermaid
flowchart TD
  App[Application] -->|direct import| Top[fixture.Top]
  Top -->|public| Left[fixture.Left]
  Top -->|private| Right[fixture.Right]
  Left -->|public| Leaf[fixture.Leaf]
  Right -->|private| Leaf
```

## Check dependency declarations offline

Run this check before compiling or when editing package manifests. It reads
the complete workspace, including inactive products and installed package
inventories. It needs no SDK or network connection and writes no build files.

```sh
objc3c-build --workspace showcase/parcel-quotes/workspace.json --check-dependencies
```

The command prints an `objc3c.workspace-dependency-check.v1` JSON report.
It exits with status 0 on success or 1 when it finds problems. Once the
graph is available, it reports missing providers, package identity and
language mode mismatches, library lock errors and dependency cycles together.
A missing file, malformed manifest or invalid installed package can prevent
graph construction. In that case the report describes the blocking input.

Each diagnostic has a code, a message and a list of sites. A mismatched lock
points to the consumer's expected value and the provider's declaration.
Cycle sites follow the import chain and retain visibility and SPI grants.
Token sites include a JSON Pointer into the file as written, a source hash
and a one-based line and byte column. Normal builds also print these
locations when dependency validation fails.

Editors can use the `publishDiagnostics` entries with zero-based UTF-16
ranges. Related locations link to the other sites. Check file hashes before
using ranges and clear previously published entries absent from a new
snapshot. Errors without a reliable source position appear only in
`diagnostics`. This check validates declared edges. Compile the workspace to
check source-level `@module` and `@import` syntax and native visibility.

## Build several applications together

The development builder after Preview 3 can share modules across executables.
The [Parcel Quotes workspace](../../showcase/parcel-quotes/workspace.json)
builds a sample client, a smoke test and a rate audit against one Objective-C++ library.
From the repository root with the SDK activated, run the following commands.

```sh
python3 -B -m scripts.objc3c_toolchain build-packages \
  --workspace showcase/parcel-quotes/workspace.json --plan
python3 -B -m scripts.objc3c_toolchain build-packages \
  --workspace showcase/parcel-quotes/workspace.json --output-dir out/quotes --jobs 2
cat out/quotes/applications/Quotes/execution.log
```

Each key in `applications` is an ASCII identifier or a sequence of identifiers
separated by dots. Its value has the same fields as a single application.
Give each application its own source root. Refer to a named consumer as
`@application.Quotes` in a workspace registry lock.

Use `--product Smoke` to build just the smoke test. Repeat `--product` to select
several executables or several declared library roots. The planner validates
unselected manifests too. The selected products share one compilation of each
provider. Each executable has its own dependency order and links only its
transitive providers, including private dependencies needed at link time.
Inspect `applications` in the plan for visible imports and link order.

The builder runs up to `--jobs` compiler processes, then up to that many
linkers. All links must succeed before any executable is replaced or run.
Applications run in name order. Each gets its own `application.bin`,
`link.log` and `execution.log` under `applications/NAME/`. A failed execution
stops the build. Pass `--build-only` to skip execution, for example when the
application needs interactive input. The build report records `executed`
and the executable digest for each selected application.

When you switch products, the last successful report retains inactive
compilation records. The builder rechecks those records when you select
the product again. Inactive modules do not enter the current installation
inventory or the published package.

## Split a library or application across source files

Use `implementation_sources` for additional translation units. Keep exported
declarations in the primary package source or in headers it includes. Only
that source emits the public semantic interface. For example, this library
builds three Objective-C++ files and exposes one public function.

```json
{
  "schema": "objc3c.source-package.v4",
  "name": "Shipping.Rates",
  "package": "shipping-rates-v1",
  "source": "rates.mm",
  "implementation_sources": ["domestic/cost.mm", "international/cost.mm"],
  "language": "objective-c++",
  "standard": "c++20",
  "ownership": "arc",
  "provider_ownership": "arc",
  "dependencies": [],
  "exports": ["quote"]
}
```

All source files use the provider's language, standard and ownership mode.
Paths are relative to the package or application root. Each file must resolve
to a distinct source inside that root. Repeated basenames in different
directories have separate output paths. Private functions in library files
use the same module identity as the primary file. Put shared declarations
in headers inside the source root.

Each translation unit inherits the direct dependency list. Use `unit_imports`
to narrow it for a particular file. For example, the
[rate audit](../../showcase/parcel-quotes/audit/application.json) declares
`"unit_imports": {"main.mm": []}`. The entry point uses a local header and
`policy.mm` imports the quotes module. Keys are normalized relative paths.
Values must name distinct direct dependencies. An override can restrict any
application file or library implementation file. The library's primary source
keeps its complete public interface contract.

The builder schedules files within the existing worker budget and tracks
header lookups and dependencies per file. A private edit recompiles the
affected file and recombines the module with the SDK's relocatable linker.
The resulting package still contains one object, one interface and one
sidecar per module. The build report lists `translation_units`, the primary
compilation's `primary_reused` flag and the `combined` object's digest and
reuse status. An unchanged public interface permits reuse by importers.

## Reuse and retained records

Use `objc3c-build --jobs N` or `npm run objc3c -- build-packages --jobs N`
with the workspace and output options to compile independent packages in
parallel. The default is one worker. A provider starts once its direct
dependencies have produced their interfaces. Shared providers build once, and
the report and linker use the same dependency order at every worker count.
A failing provider prevents dependent compilation and linking. Running workers
finish before the builder releases the output directory lock. Among ready
modules, workers prioritize those blocking the deepest chain of consumers.
The same worker limit applies to the final header and artifact checks, after
all compilations and links have finished.

Compilation reuse checks SDK seal, recipe, command, source contents and directory
membership, dependency locks, native interface contents, Clang depfiles and every
retained output hash. Preserved timestamps do not preserve a cache hit after a
content change. Provider implementation edits rebuild their object; unchanged
semantic interfaces allow importers to reuse compilation. Changed public API
invalidates transitive importers. Linking always refreshes the host's CRT and
system-library selection, then the application executes.

`build-report.json` retains module identities, workspace-manifest hashes, node
inputs/outputs, reuse decisions and the executable hash. A compiler or linker
failure invalidates the pending successful build record. The native compiler's
publication boundary preserves earlier object/interface products on rejected
compilation. Manifest preflight rejection leaves the prior completed record
untouched; its retained manifest hashes identify the source state it describes.

`package-installation.json` v4 records each selected module's full identity,
explicit language/standard/ownership mode, direct
visibility locks and relative object/interface/sidecar paths with content hashes.
Its content identity is reproduced by unchanged builds. The record describes the
build output. The [immutable package workflow](linux_immutable_packages.md)
publishes and installs that inventory for consumers without provider sources.
The [hosted registry](linux_immutable_packages.md) uses the same admitted package identities.

Installed qualification covers all eight supported mode combinations at O0/O2,
with 112 builds and 44 rejected package, declaration, and visibility cases. It verifies cold/warm
builds, a shared diamond leaf,
provider body edits with preserved timestamps, private implementation edits,
damaged objects/interfaces, transitive API changes, wrong package locks and
private visibility rejection. Objective-C++ ARC cases also return an owned record
through the public Leaf/Left/Top chain, copy its strong and weak fields, verify
one final release and observe weak zeroing. The SDK's runtime headers are available
as system includes and participate in content-verified dependencies.
The suite runs outside the checkout with spaces
and quotes in source paths, and is included in SDK packaging and ordinary-user
fresh-distribution archive qualification. Independent mode cases have disjoint
source trees and logs; the standalone qualifier uses two workers by default.
With a budget of at least two, the qualifier also compares cold serial and
parallel artifacts and link order on the installed diamond. It verifies warm
reuse, leaf invalidation, a failing provider, and a retry against the same
verified artifacts.
Packaging reserves graph workers within its global compiler-process budget
and reduces the number of other concurrent gates accordingly.
A failed case joins the remaining workers and replaces any prior success receipt
with a failure report.

The Objective-C++20 ARC O2 diamond also compiles and runs its application with
a PCH and the same locked native imports. The PCH supplies an ordinary typedef.
The application resolves `@import fixture.Top;` against the selected interfaces
during each compilation. Native dependency records bind the admitted module
identities and show which imports are visible. The witness rejects missing or
mismatched package selection and malformed module declarations. A stale lock
or private transitive use must preserve the previous object. It then removes
the provider source and build tree, compares archive and relocated package
inspection, and runs the relocated source-free consumer.

The [acceptance receipt](../support/linux_explicit_source_graph_acceptance.json) records
the exact shipped archive, implementation hashes, test cases and distribution
results. Its public workflow check also verifies cold/warm compilation reuse
and an identical linked executable digest.

`ownership` always names the consumer interface mode. `provider_ownership` names
the actual object compilation mode and must be explicit for every package. Equal
modes produce an ordinary interface. Different ARC/MRC modes require a closed
provider with no dependencies and emit a provenance-checked projected interface.
The application has no separate provider mode.

Every package requires an `exports` array. Select native root declaration names
or use `["*"]` for the complete supported surface. See the
[public module surface contract](linux_public_module_surfaces.md) for private
type checks and incremental invalidation rules.

## Build libraries without an application

The development builder after Preview 3 accepts a nonempty `libraries` array
of exact module and package identities. Choose either libraries or an application
in one workspace. For example, save this manifest beside the installed package
example's `workspace.json`.

```json
{
  "schema": "objc3c.source-workspace.v4",
  "packages": ["leaf/package.json", "left/package.json", "right/package.json"],
  "libraries": [
    { "name": "fixture.Left", "package": "left-v1" },
    { "name": "fixture.Right", "package": "right-v1" }
  ]
}
```

```sh
objc3c-build --workspace ./packages/libraries.json --plan
objc3c-build --workspace ./packages/libraries.json --output-dir ./libraries --jobs 2
objc3c-package publish --build-dir ./libraries --store ./published \
  --module fixture.Left left-v1
```

The scheduler builds Leaf once, then Left and Right can compile concurrently.
There is no application compile, link or execution step. The report lists the
library identities and records null executable fields. The last command publishes
Left and Leaf. Omit `--module` to publish all three modules.

## Import installed packages into local libraries

A workspace can also declare a `binary_packages` array. Install or restore
packages under the workspace, separate from every source root and build output.
Each directory is relative to the workspace manifest. Use the full content digest
from the publisher for both occurrences of `CONTENT_SHA256` below.

```json
{
  "schema": "objc3c.source-workspace.v4",
  "packages": ["right/package.json", "top/package.json"],
  "binary_packages": [
    { "directory": "installed/CONTENT_SHA256", "content_sha256": "CONTENT_SHA256" }
  ],
  "libraries": [{ "name": "fixture.Top", "package": "top-v1" }]
}
```

With the Left publication above, Top imports installed Left and local Right.
Both branches share installed Leaf. Keep the usual dependency declarations,
visibility and package identities in the local manifests. The selected providers
must match the SDK seal, target and optimization. Identical modules shared by
installed packages are staged once. A local module with the same name as an
installed one is an error.

The plan records interface paths and content digests for installed providers.
The build verifies each supplied package, stages the selected objects and
interfaces, and checks them again before publication. Warm builds reuse unchanged
copies. Publishing Top includes its entire selected dependency graph, so the next
consumer can use the resulting package without either producer workspace.

## Test workspace applications

Save a JSON suite beside the workspace. The [log-summary suite](../../showcase/log-summary/tests.json)
checks both a valid file and a diagnostic with an expected nonzero exit.
Run these commands from the repository root with the development SDK activated.

```sh
objc3c-build --workspace showcase/log-summary/workspace.json \
  --output-dir build/log-summary --test-suite showcase/log-summary/tests.json --jobs 2
objc3c-build --workspace showcase/log-summary/workspace.json \
  --output-dir build/log-summary --test-suite showcase/log-summary/tests.json --case invalid
```

Use `@application` for a single executable or the product name for a named
application. Every case declares an argument array, UTF-8 standard input,
exact standard output and error (including newlines), and an exit code from
0 through 255. Signals always fail. The working directory is the workspace
directory. Concurrent tests share that directory, so give cases distinct
paths if they write files.

Repeat `--case` to select several tests. For CI workers use
`--test-shard 1 2` and `--test-shard 2 2` in separate output directories.
The builder groups cases by product and splits the selected list into
partitions differing by at most one case. Each worker compiles only the
applications its partition uses. Give every partition at least one case.

The builder links once per selected application, then runs up to `--jobs`
cases concurrently. A mismatch returns failure after all cases finish.
Collect `tests.xml` for JUnit, `tests.json` for the SDK, workspace, suite
and executable digests, and `tests/` for raw output. The build report
records compilation and linking independently so a test failure can reuse
successful compilation on the next run.

## Preview compiler fixes

After a compilation attempt, inspect the compiler's suggested edits without
modifying any files. The second command needs only the builder, the workspace
and the build directory. It works offline without loading the SDK.

```sh
objc3c-build --workspace showcase/parcel-quotes/workspace.json --output-dir out/quotes --jobs 4
objc3c-build --workspace showcase/parcel-quotes/workspace.json --preview-fixes out/quotes
```

The builder replaces `build-diagnostics.json` when compilation finishes, even
if a worker fails. The report includes [native diagnostics](linux_native_diagnostic_edits.md)
from each reporting unit, including reused units. Check `without_diagnostics`
for units that never produced a record, such as dependents of a failed provider.
`compile_success` covers compilation only. A later link or test can still fail.
A build that stops before compilation leaves the previous report in place.

The preview checks that the report belongs to this workspace. Each entry in
`actions` contains a complete diagnostic's edits in `edit.changes`, keyed by
physical file URI with zero-based UTF-16 positions. If any edit is stale,
outside the workspace or invalid, the whole suggestion goes into `skipped`
with a reason. Diagnostics without suggestions need no action.

Use `combined` for a single editor operation across the available actions.
It counts identical edits to a shared header once. If suggestions overlap
or compete at one insertion point, `conflicts` lists the affected file URIs
and `combined` is null. Individual actions remain available. Before applying
any operation, compare every buffer's exact bytes against its `source_sha256`
entry. Rebuild after editing to refresh the suggestions.

### Review a compiler patch with Git

Run these commands from the repository root. Patch paths start at the
workspace manifest's directory. For a nested workspace, pass that directory
to Git as shown here. Omit `--directory` for a workspace at the root.

```sh
objc3c-build --workspace showcase/parcel-quotes/workspace.json \
  --fix-patch out/quotes > out/quotes.patch
git apply --directory=showcase/parcel-quotes --check out/quotes.patch
git apply --directory=showcase/parcel-quotes --stat out/quotes.patch
```

Read the patch before applying it. To accept the changes, repeat the Git
command without `--check` or `--stat`, then rebuild. Patch generation reads
the recorded diagnostics and current files offline. It never writes to
the workspace. Git checks hunk context when applying a patch. Regenerate
the patch after any edit to repeat the full source digest checks.

By default, every suggested fix must be available and the edits must agree.
An unavailable edit, a conflict or an empty patch causes a nonzero exit with
no patch on stdout. To choose among alternatives, get the `unit` and zero-based
`index` from an action in `--preview-fixes` and append `--fix-only UNIT INDEX`
to the patch command. Repeat the option to select several diagnostics.
Each selection includes all of that diagnostic's edits across files. Shared
edits appear once. Patch output preserves untouched bytes, including CRLF
line endings and missing final newlines. Files containing NUL bytes cannot
be exported as text patches.

## Export compiler diagnostics to editors and CI

Read the same compilation record offline after a successful or failed build.
Both commands write JSON to standard output and leave source files alone.

```sh
objc3c-build --workspace showcase/parcel-quotes/workspace.json \
  --editor-diagnostics out/quotes > editor.json
objc3c-build --workspace showcase/parcel-quotes/workspace.json \
  --sarif out/quotes > compiler.sarif
```

Use `--editor-diagnostics` for a snapshot of Language Server Protocol
payloads. Each `publishDiagnostics` entry contains a document URI and its
diagnostics. Send empty lists too, so a successful rebuild clears old errors
on unchanged primary files. Entries in `codeActions` contain a quick fix,
its diagnostic and a workspace edit. Match `data.uri` to the document and
check the source hashes against editor buffers before publishing diagnostics
or applying edits. Positions are zero-based UTF-16. Macro diagnostics point to
the expansion and include the spelling site when available.

Use `--sarif` for a SARIF 2.1.0 log with workspace-relative artifact URIs,
SHA-256 hashes, one-based UTF-16 positions and checked replacements. Resolve
the URIs against the directory containing the workspace manifest. Compiler
diagnostic IDs identify rules within the recorded SDK. Each result retains
the unit name and reuse status. Import and publication errors preserve their
interface codes, stages and subjects.

Locations require a matching build input and a valid byte column. Stale,
external or unmapped locations stay in the editor's `unlocated` list and
appear without a primary location in SARIF. A physical fix can remain valid
even when a `#line` directive remaps the display location. Use
`--preview-fixes` to inspect those edits separately.

A successful export means the record could be read. Keep the original build
exit status in CI. Inspect `compile_success` and `without_diagnostics` at the
top level of the editor snapshot or in the SARIF run's `properties`. An
empty result list cannot establish that all units compiled or that the
linker and tests succeeded.

## Inspect incremental builds

Pass `--explain` when building to include an `actions` object in the JSON
summary. Each entry reports whether the builder compiled a file, staged an
installed module or reused an earlier result. For a multi-file owner,
`combine` separately records whether the builder relinked its relocatable
object. A private helper edit can leave the primary file unchanged.

The `timing` object in the report and `--explain` output separates SDK
verification, preparation, compilation, object combination, linking and
execution, and final input validation. All phase durations are wall-clock
seconds. Test cases have their own timings in `tests.json`.

Use `critical_path` to find the dependency chain with the largest sum of
measured compilation or staging times. Node durations include header lookup
and reuse checks. `critical_path_seconds` excludes time waiting for workers.
`worker_seconds` adds all node durations, including overlapping work. Neither
measure includes the final link or validation.

On a compile miss, `changed` lists the input groups whose fingerprints
changed. If the inputs still match, the builder identifies missing or altered
outputs and tracked dependencies by path. Reuse still requires verifying
the recorded files.

Every successful build writes `compile_commands.json` in the output directory.
The database contains the exact `objc3c` argument vector, working directory,
source and object path for each selected translation unit, including reused
files. Installed binary modules and inactive products have no entries.
Tools reading the database need to understand the SDK compiler's module
arguments. The build report records the database path and SHA-256 digest.

## Build apps and distribute libraries together

The [Parcel Quotes workspace](../../showcase/parcel-quotes/workspace.json)
declares three named applications and the library they share. A workspace
can combine `applications` with `libraries` when every product name is
unique. Use the named form for applications in a mixed workspace.

```sh
cd showcase/parcel-quotes
objc3c-build --workspace workspace.json --plan
objc3c-build --workspace workspace.json --output-dir build --jobs 4 \
  --product Parcel.Quotes --product Audit
objc3c-package publish --build-dir build --store published --libraries
```

The plan lists each library's complete dependency order in `library_modules`.
Each application links only its own modules. Shared providers compile once.
With `--libraries`, publication verifies the entire build and emits a separate
immutable package for each selected library, including its private dependencies.
The JSON result maps each product to its identity, digest, modules and directory.
Application-only dependencies stay out of these packages. Use `--module` for
an explicit group of modules in a single package.

## Split a test suite across CI workers

From `showcase/parcel-quotes`, generate a GitHub Actions matrix without an
installed SDK. Each row lists the products and cases assigned to one worker.

```sh
objc3c-build --workspace workspace.json --test-suite tests.json --test-matrix 2
```

Pass the JSON object to the job's `strategy.matrix` using `fromJSON`. On
each worker, set `INDEX` and `COUNT` from the matching matrix fields.

```sh
objc3c-build --workspace workspace.json --test-suite tests.json \
  --test-shard "$INDEX" "$COUNT" --jobs 4 --output-dir "worker-$INDEX"
```

Keep each worker's `tests.json`, `tests.xml` and `tests/` together. Download
the artifacts into separate directories on the final worker and run the
following command against the same checkout.

```sh
objc3c-build --workspace workspace.json --test-suite tests.json \
  --check-reports worker-1 worker-2
```

The final worker requires every selected case exactly once and checks the
product, exit status, raw stream files, SDK seal agreement, optimization,
suite and workspace inputs. Use the same `--case` selection on all workers.
Pass the same `--optimization` to execution and verification. The default
is `O2`. The checker reads logs relative to each downloaded directory.

Declare runtime data files in the optional `fixtures` array on the suite
for shared inputs or on each case that reads a specific input. Paths are
relative to the suite file. A file can appear in several cases. Do not also
declare it on the suite. Fixture bytes contribute to the suite digest even
when only one case runs. The runner checks them before and after execution.
Undeclared external inputs are outside this check.

For example, in [log-summary](../../showcase/log-summary/tests.json),
`--changed invalid.log` selects only the case that checks malformed input.
If a fixture lives under a source root, changes also select the applications
that depend on that root. The plan records fixture consumers in
`impact.fixture_cases`.

## Trace affected products and dependency paths

Use workspace-relative paths, including paths of removed files, to see which
products depend on a source root. Use a module name to trace a provider back
to its consumers. Both commands operate offline without compiling.

```sh
cd showcase/parcel-quotes
objc3c-build --workspace workspace.json --impact audit/policy.mm
objc3c-build --workspace workspace.json --why-module Parcel.Quotes
```

The first command selects the audit application. The second shows all three
applications and the library itself. Each edge records the locked identity,
visibility, SPI grants when present, and the local files allowed to import
that module. Private edges still propagate changes to downstream linkers.
The report distinguishes direct owners from transitively affected modules.

Unknown paths and installed package changes conservatively include all
products. The query models declared dependencies. Use a full build for
changes to the SDK, compiler flags or headers shared outside the declared
package graph.

## Plan and run tests for a change

From [parcel-quotes](../../showcase/parcel-quotes), inspect the selection
offline before compiling. Repeat `--changed` and `--changed-module` to
combine paths and modules in a single query.

```sh
objc3c-build --workspace workspace.json --test-suite tests.json \
  --changed audit/policy.mm --test-plan
objc3c-build --workspace workspace.json --test-suite tests.json \
  --changed-module Parcel.Quotes --test-matrix 8
```

The first command selects only Audit. The second selects all three cases
because each application uses the shared library. With change selection the
matrix size is an upper bound. Each emitted worker receives at least one
case. Use the same change arguments for matrix planning, worker execution
and report verification.

```sh
objc3c-build --workspace workspace.json --test-suite tests.json \
  --changed audit/policy.mm --output-dir audit-build
objc3c-build --workspace workspace.json --test-suite tests.json \
  --changed audit/policy.mm --check-reports audit-build
```

The plan lists selected cases, covered products, total weight, dependency
paths and any affected applications without tests in `uncovered`. An empty
selection or an uncovered affected application stops execution. Check the
plan before scheduling workers for a library-only edit. Changes to the suite
or a suite-level fixture select all applications, even when the file lives
inside one application's directory. Use a full run for changes outside the
declared graph. Explicit `--case` filters cannot narrow a change selection.

### Plan once from Git and run on independent workers

On a checkout with enough Git history to find a unique merge base, generate
a plan from committed changes under the workspace directory. For example,
run this from the workspace containing `workspace.json` and `tests.json`.

```sh
objc3c-build --workspace workspace.json --test-suite tests.json \
  --changed-since origin/main --test-plan > plan.json
objc3c-build --workspace workspace.json --test-suite tests.json \
  --from-plan plan.json --test-matrix 8
```

The comparison uses the merge base through `HEAD` and includes both paths
of a rename. The plan records the resolved commits under `impact.revision`.
By default this comparison covers committed changes only. Add local paths
explicitly with `--changed`, or include all workspace edits with
`--working-tree`. Use `--working-tree` alone to test just local changes.

```sh
objc3c-build --workspace workspace.json --test-suite tests.json \
  --working-tree --test-plan > ../local-plan.json
objc3c-build --workspace workspace.json --test-suite tests.json \
  --changed-since origin/main --working-tree --output-dir ../local-build
```

The local selection combines staged and unstaged changes with non-ignored
untracked files. A staged change still counts if you undo it in the working
copy. Workers build the files on disk. Unresolved conflicts stop planning.
Keep generated files, including redirected plans and build directories,
outside the workspace or ignore them in Git. An unknown workspace path
selects every application. For changes outside the workspace, run the full
suite. An empty diff selects no cases. Check `cases` and `uncovered` before
starting a matrix. A missing revision or merge base fails planning.

Send the same plan from the trusted planning job to every worker and the
report checker. Workers need the same workspace contents and suite, and can
use a different checkout path without Git history. For each matrix row use
its `index` and `count` to set `INDEX` and `COUNT`.

```sh
objc3c-build --workspace workspace.json --test-suite tests.json \
  --from-plan plan.json --test-shard "$INDEX" "$COUNT" --output-dir "worker-$INDEX"
objc3c-build --workspace workspace.json --test-suite tests.json \
  --from-plan plan.json --check-reports worker-*
```

Each invocation reconstructs the selection from the saved paths, modules
and cases. It checks the result, suite digest and workspace input digest.
It cannot independently verify the producer's Git comparison. Regenerate
the plan after editing sources or fixtures. Keep plan and worker artifacts
outside source roots so they do not change the inputs.

### Balance long tests

Verified reports include per-case `seconds` and `suggested_weights` rounded
to milliseconds with a minimum of one. These measure application execution
and exclude compilation. Compare several runs before adding a positive
integer `weight` to a case in the suite. Weights are relative. A case with
weight 10 costs as much as ten default cases.

To use measured costs without editing the suite, save one or more successful
`--check-reports` summaries. For example, after verifying two full-suite
workers, plan another run with the same suite.

```sh
objc3c-build --workspace workspace.json --test-suite tests.json \
  --check-reports worker-1 worker-2 > ../timings.json
objc3c-build --workspace workspace.json --test-suite tests.json \
  --weights-from ../timings.json --test-plan > ../balanced.json
objc3c-build --workspace workspace.json --test-suite tests.json \
  --from-plan ../balanced.json --test-matrix 2
```

Repeat `--weights-from` to use the median observed millisecond weight per
case, rounding half milliseconds up. Measured weights override suite weights
for this plan. Each selected case needs at least one observation. The suite
and fixture digest must still match. Source edits are allowed between the
timing run and planning. Use comparable machines and optimization modes.
The saved plan retains the samples and weights, so workers and report checks
use `--from-plan` without the timing files. The new run still has to pass
all checks against its own inputs.

When any selected case has a weight, the planner assigns the heaviest
remaining case to the least loaded worker. Ties favor a worker already
building that product, then the lower worker index. Each matrix row includes
its assigned weight. Without weights, workers balance case counts and keep
cases for the same product together where possible.

### Rerun failures after editing source

```sh
objc3c-build --workspace workspace.json --test-suite tests.json \
  --failed-from worker-1 --failed-from worker-2 --test-plan
objc3c-build --workspace workspace.json --test-suite tests.json \
  --failed-from worker-1 --failed-from worker-2 --output-dir retry
```

The runner reads case names from disjoint worker reports. It accepts source
edits so you can test a fix. Changing the suite or its fixtures requires a
fresh selection. Duplicate cases, inconsistent failure counts and a selection
with no failures are errors. Keep the original reports in separate directories
for retries. A passing retry covers only those selected cases. Run the full
suite against the final sources before treating the workspace as verified.
