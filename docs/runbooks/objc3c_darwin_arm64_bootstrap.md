# Darwin arm64 bootstrap investigation

macOS arm64 support is blocked under [#8229](https://github.com/doublemover/Slopjective-C/issues/8229).
The current compiler, runtime, packaging and release qualification target
Linux x86-64 and AArch64. The runtime profile verifier rejects `macos-arm64`
until an owned Objective-C 3 runtime and native qualification exist.

## Hosted bootstrap evidence

The first hosted Apple Silicon run completed the pinned bootstrap probe with
39 recorded commands and native static and dynamic Mach-O execution after
relocation. The receipt records `bootstrap-verified`. Objective-C 3 support
requires the runtime and SDK qualification below. [Hosted probe](https://github.com/doublemover/Slopjective-C/actions/runs/45281294132)

The [Darwin arm64 bootstrap probe](../../.github/workflows/darwin-bootstrap.yml)
runs on relevant pull request changes and supports manual dispatch. It selects
the standard `macos-15` Apple Silicon runner and native CPython 3.15.0. Its
independent rows pair Xcode 16.4 build `16F6` with SDK 15.5 and Xcode 26.3
build `17C529` with SDK 26.2. Each row verifies the LLVM archive checksum and
calls the same probe used for a local replay. The `darwin-arm64-bootstrap-*`
artifact retains the host, download, and probe diagnostics on failure and the
receipt and fixture artifacts on success. The result records C toolchain
prerequisites with `support_truth: false`.

The November 27 workflow completed both experimental SDK rows at tested
revision `f1f6ea753554bd88e3741fb6788855a033ee6cec`. Each retained SDK terminal
receipt binds a fresh relocated install to a distinct archive and SDK seal.
The corresponding xsComic receipts report 188 core tests passed and a
separate qualified application archive. The four terminal ZIP digests match
GitHub's recorded transport digests. [Native workflow and artifacts](https://github.com/doublemover/Slopjective-C/actions/runs/46011468600)

| Xcode and SDK             | SDK terminal receipt SHA-256                                       | xsComic terminal receipt SHA-256                                   |
| ------------------------- | ------------------------------------------------------------------ | ------------------------------------------------------------------ |
| 16.4 (`16F6`), SDK 15.5   | `005f1308249cc3d1eb8bb7d0ed3f125db140096b146c0788ed4b0ea23c70a60b` | `7fe68acb325998a081c060746b27aae9d254ec78f06dee63d6deed668dbc41b6` |
| 26.3 (`17C529`), SDK 26.2 | `9657baafa780e8766b9572680f1769e1995aecd10d6f321be6fb45a6b71929fb` | `38faae94d8178f75ab1be703f503d3a949d195fab85b9da55e713a6137a2e8e2` |

## Native bootstrap probe

Run this prerequisite check on an Apple Silicon Mac with macOS 15 or later,
native arm64 Python 3.11 or later, and a selected Xcode or Command Line Tools
installation with macOS SDK 15 or later. Use a writable directory on the
filesystem intended for the SDK. The probe records the selected developer
directory, Apple Clang, Apple linker and tools, SDK version, filesystem case
sensitivity, and the exact LLVM and Clang identities. The initial deployment
target for the C probe is macOS 15.0.

Use `zstd` and the upstream
[`LLVM-23.1.5-macOS-ARM64.tar.zst`](https://github.com/llvm/llvm-project/releases/download/llvmorg-23.1.5/LLVM-23.1.5-macOS-ARM64.tar.zst)
bootstrap archive. Check the archive's SHA-256 before extracting it.

```sh
printf '%s  %s\n' \
  503de30ef90311e0b143623801b19af2250adac6d69faed65ad0051170202e3b \
  LLVM-23.1.5-macOS-ARM64.tar.zst | shasum -a 256 -c
mkdir llvm-darwin-bootstrap
zstd --long=30 -dc LLVM-23.1.5-macOS-ARM64.tar.zst | tar -xf - -C llvm-darwin-bootstrap --strip-components=1
python3 -B -m scripts.objc3c_toolchain darwin bootstrap \
  --llvm-root "$PWD/llvm-darwin-bootstrap" --output-dir "$PWD/darwin-bootstrap-result"
```

The probe checks that the bootstrap tools contain an arm64 slice. It then
emits a C fixture object with `llc`, creates a Darwin archive and a Mach-O
dylib, verifies DWARF and a dSYM, and runs both static- and dynamic-linked
consumers after moving their tree to a path containing a space. It records
the load paths and rejects an unexpected library, including Apple `libobjc`.
Retain `darwin-bootstrap-result/report.json` with the generated artifacts. The
receipt records the checkout revision and probe digest. It covers bootstrap
capability and has `support_truth: false`.

## Experimental Objective-C 3 registration

The `macos-arm64-registration-experimental` build uses a Darwin-only compiler
patch on top of the locked LLVM source. It emits one Mach-O initializer per
translation unit that defines a class. The initializer hands that unit's
class table to the owned runtime. Class sends use the metaclass method table,
and instance sends use the class method table through the live object's ISA.
Both lookups match the selector name and type encoding. The compiler emits
the indirect call with the declared ABI for scalar and plain C structure
arguments and results, including object pointers. The compiler
driver reserves `-fobjc-runtime=gnustep-2.99` for Objective-C 3 on macOS arm64
and rejects Apple runtime linking for this profile.

From the same checkout and Xcode configuration as the bootstrap probe, put
CMake and Ninja on `PATH` and run the explicit experimental qualification.

```sh
python3 -B -m scripts.objc3c_toolchain darwin build-sdk \
  --fetch \
  --bootstrap-report "$PWD/darwin-bootstrap-result/report.json" \
  --output-dir "$PWD/darwin-registration-result"
```

The command builds a native patched Clang with an AArch64 backend and limits
the compile pool to the host CPU and memory budget. It selects the active
Xcode libc++ headers and SDK link stub, then compiles, links and runs a
`std::hash<std::string>` probe before building Clang. The compiler build and
the native C++ service fixtures share that header and runtime pairing. The
receipts bind the bootstrap toolchain, compiler inputs, runtime source,
fixtures and outputs. The
native fixtures cover a stateless root class with Objective-C 3 `defer`, two
live instances, same-named class and instance methods, a nil send and nested
`self` dispatch. The provider's sibling class registers from the same archive
member. Late-loaded parent and child dylibs register in the same runtime. The
registry owns one dyld reference to each registered image until process exit,
including images that publish only protocols or categories. A child exposes
its superclass once the parent's registration is published. The consumer keeps
the same live child instance through repeated caller closes and reopens. It
checks the child and parent addresses, invokes saved method entries from both
images, and reads and writes the inherited ivar. Both executables run after
moving the install tree. The `stateless-super-v1` fixture covers inherited
class and instance selectors, the most-derived override, and explicit
`super` sends. Its static link places child metadata before base metadata.
Its relocated dynamic link puts the strong base reference in a separate
dylib. The controls check a missing runtime at link and load, the prior
GNUstep driver guard, a subclass with an added ivar, a root bit-field,
variadic methods, carrier arguments, Apple runtime linking, and a wrong
architecture.

The owned Mach-O initializer can publish a class, protocol and category batch.
Protocol lookup returns the first canonical record. Repeated definitions with
matching adoption and method tables share its identity. Conflicting definitions
are rejected. Class conformance walks the registered class ancestry, category
adoptions and protocol inheritance. Category records attach by registered class
name, even when the target class publishes later. A category method takes
precedence over a class method at that level of the hierarchy. Category names
must be unique per target. Competing category methods with the same selector
and type encoding are rejected separately for instance and class dispatch.
The admitted source surface covers named method-only categories and protocols
with method declarations. It uses the existing typed dispatch and lifecycle
rules.

Declared protocol adoptions can refer to an image that loads later. The
compiler emits a local name reference for a forward declaration. The registry
resolves it when a provider publishes the definition. Equivalent protocol
definitions share identity across different declaration orders. The relocated
SDK builds separate class, category and protocol images with only the owned
runtime as their common project dependency. The native probe loads them in
both orders, checks a live instance before and after the category attaches,
then calls the saved methods after application handles close. A separate
process checks that conflicting category selectors are rejected across images.

The installed qualification runs `/usr/bin/codesign --verify --strict` on
the runtime dylib, both linked clients and both late-loaded dylibs. It binds
each signature check to the image digest and records the size of its
`LC_CODE_SIGNATURE`. The independent verifier checks the install name
(`LC_ID_DYLIB`), imports (`LC_LOAD_DYLIB`) and ordered `LC_RPATH` values
against those images. A valid local signature provides integrity evidence.
Developer ID distribution and notarization require separate review.

The installed late-load witness compares the parent and child protocol and
category addresses with their Mach-O owners. The child image's `@protocol`
lookup returns the parent's canonical definition after duplicate registration.
Both the installed consumer and the plugin resolve the same owned runtime.
The receipt binds the native result and exact `nm` imports from the consumer,
child dylib and parent dylib. The Linux C control exercises category-before-class
registration, selector precedence, conformance, duplicate rejection and ARC
ownership of canonical protocol references. The expanded installed witness passed
[on both Apple Silicon Xcode rows](https://github.com/doublemover/Slopjective-C/actions/runs/49448606861).

The one- and two-argument fixtures use separate parent and child dylibs. Class
and instance overrides pass signed arguments through `super`. The two-argument
fixture distinguishes the argument positions, and nil sends evaluate each
argument once and return zero. Static, relocated dynamic, and ARC consumers
qualify the typed runtime lookups. The O0/O2 IR checks bind each lookup result
to an indirect call with the expected `i32` arguments. Runtime controls reject
the wrong selector encoding. A separate typed-method witness uses an object
return and a by-value 24-byte structure, a pointer, and an integer in one
send. The witness checks inherited dispatch, a `super` send, nil results,
and argument evaluation. The installed SDK recompiles and runs it with ARC
and records which installed runtime the executable loaded.

The `fixed-root-int-v1` fixture has one naturally aligned plain `int` in a
root class. Its child lives in a separate dylib and inherits the same field.
The static, relocated dylib, and ARC lifetime routes verify zero-initialized
storage, writes through `super`, and independence of live instances. The ARC
consumer checks that release zeros a weak reference while another instance
keeps its own value. DWARF checks a 16-byte class extent, the field at byte
8, and the child's base at byte 0.

For classes with ARC-owned ivars, declare `Class isa` as the first root
field. The runtime resolves each class's fields relative to the actual
superclass extent before allocation. A child built in a separate translation
unit therefore preserves its parent's private storage. The managed-layout
consumer checks inherited strong and weak fields, an added strong field,
custom `dealloc`, compiler-generated field destruction, and the allocation
and metadata functions declared in the installed `include/objc3_darwin.h`.

The ARC exercise compiles Objective-C C17 stateless classes with `-fobjc-arc`
at O0 and O2. It checks owned allocation, strong references, weak zeroing,
ordinary autoreleased returns, and nested pools. A second thread holds a weak
load across the original owner's release and drains its own pool while the
main thread's pool holds a different live object. The static and dynamic routes
verify the executable's imports and run after relocation. At O0 and O2 the
installed driver builds a C++20 ARC consumer with the selected Xcode libc++
headers and stub. A separate C17 MRC provider transfers ownership into a C++
member. The runtime invokes the root class's `- (void)dealloc` on final release.
An MRC subclass cannot define its own finalizer because it lacks ARC's
compiler-generated call to the superclass finalizer. The consumer copies an
owning Block and drops its other object
references before a cross-library callback. It checks weak zeroing and exact
destruction counts for the Objective-C object, initialized C++ members, and
complete C++ object.

Native C++ exception routes cover partial constructor unwinding, throwing
from the C++ dylib after construction, and throwing back through it from an
Objective-C++ callback. Both optimization modes bind the dependency files,
Mach-O imports, C++ personality, and paths of the actually loaded dylibs.
The controls reject Objective-C exception options and Apple runtime linkage.
ARC weak slots require native pointer alignment. Autoreleasing a live instance
requires an active pool on the calling thread.

With `-fblocks`, libSystem manages Block storage, forwarding and reference
counts. Clang's capture helpers retain owned objects and register weak
references with the Objective-C 3 runtime. The witness transfers a nested
Block to a worker, checks a forwarded by-reference result, and verifies
strong and weak capture lifetimes. It runs at O0 and O2 before packaging,
then recompiles and runs against the installed SDK.

Typed `throws`, `try`, and `handle` use the hidden error-output parameter
through native calls and message sends. The witness catches a subclass,
checks each invocation's `defer`, and verifies that draining the pool
finalizes the error once. The profile admits nonatomic accessors and
compile-time protocols alongside owned allocation and initialization.

The carrier witness calls a native C function returning a plain `Optional`
and sends owned `Optional` arguments and results. It checks nil sends,
active payload ownership, and automatic destruction of an ivar-held
payload. Each Xcode row keeps its Apple Silicon runner through the app tests.
After uploading the SDK evidence, the workflow moves the bootstrap tools,
compiler cache and first SDK installation out of their original paths.
It verifies the archive against the producer receipt, installs it in a fresh
directory and builds and executes the pinned xsComic
Objective-C 3 core suite. Its artifact retains the source commit, installed
SDK receipt, compiler version, Mach-O executable, loader paths, and results.

The qualifier also compiles the current concrete collection and text service
sources with the patched compiler and libc++. The existing map-count and text
boundary regressions run from the relocated tree with active checks. Their
`portable_services` receipt binds the source files, arm64 Mach-O objects,
executables and system C++ library dependencies.

Pull requests that change the experimental sources select the same workflow
step automatically. Manual dispatch selects it with `runtime_registration`.
The workflow uses `darwin build-sdk` to seal that same compiler and runtime,
then installs the archive into a fresh relocated root after removing the build
tree. The installed compiler recompiles the packaged consumers before the
runner checks their native execution and debug information.
An x86-64 replay built the modified driver and CodeGen translation units with
the preview toolchain. They emitted arm64 Mach-O provider and plugin objects
with startup initializers and owned runtime symbols. DWARF verified. The
class method lowers its deferred result to `42`, and the same-named instance
method returns `17`. The compiler diagnosed unsupported layouts and method
signatures. The allocation and lookup controls passed the separate
native Linux C runtime replay with ASan and UBSan.
The inheritance replay also emitted Mach-O startup records and the owned
`super` lookup symbol, verified both objects' DWARF, and linked the child dylib
with a strong dependency on the base dylib. The C runtime test exercised
child-first registration, missing and cyclic ancestors, and an invalid super
start under ASan and UBSan. The fixed-layout replay verified the arm64 field
loads and stores, DWARF, and the child's strong Mach-O base dependency.
The MRC and ARC fixtures also executed with the Darwin LLVM lowering
retargeted to x86-64 Linux and linked to the owned C runtime under ASan and
UBSan.

Both hosted rows have experimental native execution receipts. The receipts
carry `support_truth: false` and predate the expanded late-load witness.

The first hosted runtime build reached `clang-tblgen` and failed at link.
The compiler used upstream LLVM's bundled libc++ headers, which requested
`std::__1::__hash_memory` from the selected Xcode SDK libc++. The repaired
preflight checks the matching Xcode headers and SDK runtime before configuration.
[Failed hosted attempt](https://github.com/doublemover/Slopjective-C/actions/runs/45289344512/job/138093814031)

### Install and replay the experimental SDK

Use native arm64 Python on macOS 15 or later with the exact Xcode and SDK
pair used to build the archive. Keep the package archive and its producer receipt
together. The archive carries the patched compiler, runtime and resource
files. Installation verifies the active Apple tools, SDK settings, and libc++
headers and link stub against the seal.

```sh
package_dir="$PWD/darwin-registration-result/sdk/package"
archive="$package_dir/objc3-darwin-sdk.tar.gz"
checksum=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["archive_sha256"])' \
  "$package_dir/package.json")
python3 -B -m scripts.objc3c_toolchain darwin install \
  --archive "$archive" --archive-sha256 "$checksum" \
  --prefix "$PWD/Installed experimental SDK"
python3 -B -m scripts.objc3c_toolchain darwin qualify \
  --archive "$archive" --archive-sha256 "$checksum" \
  --output-dir "$PWD/Experimental SDK replay"
```

Choose a fresh prefix under a writable parent for each installation. Use a
new prefix for each newer experimental archive. The installer preserves an
existing path even if its SDK files are incomplete or damaged. Qualification
installs into a separate relocated directory, recompiles the packaged
consumers, and runs the installed driver's static and dynamic links. It
verifies each linked executable's UUID against its dSYM, resolves the actual
`main` address to a line in the installed source, and checks the DWARF units
in the original objects. The dynamic run records the exact installed runtime
and the two loaded registration dylibs. The receipt records rejection of a
wrong archive digest and a different required Apple linker digest, and
compares the destination hashes before and after attempts to reuse incomplete
and damaged prefixes. Package
and qualification receipts carry `support_truth: false`.

The installed `bin/objc3c` selects the same target, linker, SDK, resources and
owned runtime after moving the prefix. Use `--runtime-link=static` for a
standalone executable and the default dynamic linkage to share the runtime
with another image. The xsComic witness uses this entry point for compile and link.
The separate `libobjc3darwin_tasks.a` ships value-only task and group services at
service ABI 4. Its relocated C witness checks main-executor dispatch, cancellation,
group quiescence, exactly-once frame cleanup and worker-executor drain. It
cancels an already suspended nested task. The qualification receipt retains
the installed-header dependency and the static linker map, tying the C17
object to the sealed task archive and the executed Mach-O binary.

Use `--compiler-cache PATH` on `darwin build-sdk` to reuse patched Clang from
the same upstream commit, ordered patches, CMake configuration, target, Xcode,
SDK, libc++ header tree and bootstrap executable bytes. The workflow computes
the exact key on the native runner before restore. It verifies the key and the
compiler and license bytes before using the cache. The retained producer seal
ties those bytes to the SDK archive and app receipt for the selected row.
Cache reuse rebuilds the runtime, qualifies a fresh relocated SDK, and runs
the pinned xsComic consumer. A separate Linux job checks both artifacts
from the native job's attempt, even when only verification is retried.
Both Xcode rows passed the
[cold producer run](https://github.com/doublemover/Slopjective-C/actions/runs/48879794522)
and [subsequent reuse](https://github.com/doublemover/Slopjective-C/actions/runs/49448606861).

### Instance lifetime and the next ABI boundary

The experimental MRC entry points `objc3_darwin_allocate_v1` and
`objc3_darwin_deallocate_v1` allocate and reclaim an object whose ISA begins
at byte 0. The runtime keeps private reference and registry bookkeeping
before the object pointer. Allocation admits only the exact registered class
pointer. Constructors may register child and parent metadata in either order.
Name lookup, allocation, and dispatch require a complete acyclic chain.
`objc3_darwin_lookup_super_v1` starts at the compiler-selected ancestor and
keeps the original receiver. The owner keeps an instance live
for the entire send, including nested sends and calls from other threads.
Deallocation removes the live registry entry and releases the allocation.

Class metadata version 0 contributes zero additional bytes. Version 1
describes the fixed root's full 16-byte extent and an absolute offset for its
single `int`. Registration validates the extent, ivar record size, encoding,
alignment and offset. The runtime caches the admitted extent and allocates
zeroed storage using the registered root's layout. General subclass fields
would require resolving relative class sizes, offsets and alignment across
the lineage.

Broader ARC support requires native evidence for owned ivars, Blocks, custom
finalization, and exception-aware cleanup across images and threads.

## Evidence required for a port

- A native Apple Silicon host or a GitHub Actions `macos-15` arm64 runner,
  access to the pinned LLVM source and bootstrap dependencies, and permission to
  run and retain a full native qualification. The hosted route needs repository
  Actions workflow dispatch and artifact upload access. Local qualification
  needs no repository administration permission. The matrix uses the pinned
  Xcode and SDK installations on the
  [Apple Silicon macOS 15 runner image](https://github.com/actions/runner-images/blob/main/images/macos/macos-15-arm64-Readme.md).
- A single owned Objective-C 3 runtime ABI on Mach-O. The current GNUstep 2.2
  runtime and ARC, exceptions, async and carrier paths have Linux-specific
  gates. The released driver rejects GNUstep 2.2 for Mach-O. Its GNUstep
  registration emits ELF section boundaries, COMDAT groups and an ELF
  constructor section. The separate experimental compiler handles root
  classes, subclasses, ARC-owned ivars, and typed dispatch for scalar and
  plain C structure parameters and results. Runtime protocols, categories
  and cross-image runtime
  lifecycle still need a design and native workloads. Inspect the linked
  dependency closure for accidental Apple ObjC2 use. [Driver guard](https://github.com/llvm/llvm-project/blob/392dfff97d29b59d77e5cac6d4b6ef2585fe7117/clang/lib/Driver/ToolChains/Clang.cpp#L8628)
  · [Registration lowering](https://github.com/llvm/llvm-project/blob/392dfff97d29b59d77e5cac6d4b6ef2585fe7117/clang/lib/CodeGen/CGObjCGNU.cpp#L1518)
- A native patched Clang and runtime build plan, a Mach-O distribution layout
  and debug inspection, and an install/update/rollback/uninstall path with
  versioned receipts. Run the public compiler and package commands from clean
  installs, including hosts with case-insensitive paths and restrictive
  installation permissions.
- Native negative cases for unsupported SDK/tool combinations, wrong
  architecture, missing runtime, invalid loader path, mismatched debug data
  and failed installation. Bind the results to the exact build, package and
  install used for the positive runs. Review that evidence before changing
  `platform.darwin-arm64.unsupported`.
