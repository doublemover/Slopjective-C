# Linux SDK releases

The [Linux SDK v0.1.0-preview.2 release](https://github.com/doublemover/Slopjective-C/releases/tag/v0.1.0-preview.2)
provides binary archives for x86-64 and AArch64. Check the
[release support table](preview-support.md) for distributions and ABI minimums.
The release manifest records the source commit, archive digests, SDK seals,
compiler identities and qualification runs. For a compiler source build, see
the [maintainer workflow](../runbooks/objc3c_maintainer_workflows.md).

## Install and run

On the release page, download `install-linux.sh`, `install-sdk.py`,
`linux-release.json`, `SHA256SUMS`, and the archive for your architecture. Keep
the files together under their published names.
The installer supports a user-owned location and a system location.

```sh
(
  set -eu
  arch=$(uname -m)
  case "$arch" in
    x86_64|aarch64) ;;
    *) printf 'Unsupported Linux architecture\n' >&2; exit 1 ;;
  esac
  archive="objc3-sdk-v0.1.0-preview.2-linux-$arch.tar.zst"
  for file in install-linux.sh install-sdk.py linux-release.json "$archive"; do
    awk -v file="$file" '$2 == file { print }' SHA256SUMS | sha256sum --check --strict
  done
  checksum=$(awk -v archive="$archive" '$2 == archive { print $1 }' SHA256SUMS)
  sh install-linux.sh --archive "$archive" --sha256 "$checksum" --root "$HOME/.local/objc3c"
)
```

If prerequisites are missing, run the verified installer with `--provision` as
root and use `--root /opt/objc3c` for a system installation. The installer uses
the distribution's apt repositories to install its dependencies. An existing
installation root keeps its administrator-set permissions.

Verify the downloads before running the bootstrap. It checks for the installer
companion and verifies the archive checksum before invoking apt. It skips
package setup when all prerequisites are already installed. The installer also
checks glibc and system libstdc++ requirements before activation. If the host
falls below those minimums, use a qualified distribution or update its
libstdc++ package.

After activating the SDK, follow [Getting started](../tutorials/getting_started.md)
to compile your first program from a fresh working directory.

## Update, roll back, and remove

Use the same `--root` and run the verified installer with the new release
archive and checksum. It verifies the new generation before atomically changing
`current`. When a shell sources `activate.sh`, it selects one concrete SDK
generation. Source the script again to select the updated SDK in an existing
shell.

To roll back, run the installer with the earlier verified release archive and
checksum at the same root. Keep that archive and checksum for as long as you
need its generation. If verification or host admission fails, the selected
generation stays active.

To remove the SDK, close shells using it and remove the dedicated installation
directory chosen with `--root`. That directory contains `activate.sh`, the
`current` symlink, every SDK generation under `sdks/`, and the installation
lock. Dependencies installed through `--provision` are distribution packages
and can be used by other software.

## Symbolize application diagnostics

The SDK includes `bin/llvm-symbolizer` from its own LLVM build. After activating
the SDK, the symbolizer is available on `PATH`. To make the association explicit,
set `ASAN_SYMBOLIZER_PATH` or the debugger's `external_symbolizer_path` option to
`$OBJC3C_SDK_ROOT/bin/llvm-symbolizer`. The latter option works in
`UBSAN_OPTIONS` and `TSAN_OPTIONS`. Compile the application with `-g` for
source file and line information.

## License and source

The release includes the [GPLv2 project license](../../LICENSE).
Installed SDKs place the project license and bundled third-party notices
under `share/licenses/`. The release includes separate source archives for
Slopjective-C, LLVM, libobjc2, and robin-map. The Slopjective-C source archive
contains the patches, toolchain manifests, and build scripts used for the SDK.
Verify the source downloads with `SHA256SUMS` and check their revisions in
`linux-release.json`. To rebuild, use a Git checkout of the listed
Slopjective-C revision and follow the
[maintainer workflow](../runbooks/objc3c_maintainer_workflows.md). The source
preparation commands use Git metadata to verify the pinned dependencies.

## Release owner checklist

1. Finish native x86-64 and AArch64 qualification for the revision to ship.
   Check the terminal gates and clean Debian 13 and Ubuntu 26.04 installs.
2. Run **Stage Linux SDK release draft** from that commit on `main`, passing
   both qualification run IDs and a new preview version. The workflow verifies
   the source, archive hashes, seals, and installer pair before creating a
   draft. The release manifest preserves both distributions' installation
   receipts, image digests, and the exact qualification attempt's job outcomes
   and timings for each architecture. Bulk qualification artifacts expire seven
   days after upload. For a new qualification attempt, use
   **Re-run all jobs** or dispatch the same revision again.
3. Review the draft release notes, archive permissions, asset names, and
   published reporting route. Confirm the terms for distributing the combined
   SDK and provide the corresponding source required by the GPL for any
   GPL-covered binaries. Require passing draft-download rehearsals on both
   architectures and a passing source downloads check. Each native rehearsal
   matches the downloaded installer pair to the qualified archive's sealed
   inventory before executing it, then checks the active SDK's seal and source
   build against the release manifest. Resume a partial upload
   with the same version, revision, and qualification runs. The staging owner
   verifies the existing bundle and draft asset hashes, preserves completed
   assets, and retries only missing assets and confirmed empty upload placeholders.
4. Reconcile the release receipts with the [tracked Linux acceptance work](../roadmap/linux_acceptance_followups.md).
   Review workload observations under [#8291](https://github.com/doublemover/Slopjective-C/issues/8291).
   Publish after the owner has reviewed the release. Open the public release
   and verify the asset links and installation guide from a signed-out session.

Before making a conformance claim, assemble the matching
[profile evidence](../../spec/conformance/profile_release_evidence_checklist.md)
from tests executed against the shipped archive, including the required
independent review. The preview release manifest carries an empty profile claim list.

To verify the compiler feature queries, activate the installed SDK and run the
following from a checkout containing the release's capability catalog. Run it
on each native architecture. For an older release, pass `--authority` with
`schemas/objc3-language-capabilities.json` from the corresponding source tag.

```sh
python3 -m scripts.objc3c_toolchain.qualify_linux_capabilities \
  --sdk-root "$OBJC3C_SDK_ROOT" --output "linux-$(uname -m)-capability-queries.json"
```

The report records the SDK seal, compiler digest, catalog identity and each
advertised feature's witness references. For new candidates, clean-install
qualification runs the same probe outside the source tree as an unprivileged
consumer. The feature-scope transcript includes the report, and the distribution
receipt binds that transcript to the archive SHA-256 and SDK seal.

The Linux catalog advertises `defer`, optionals, `result`, and `throws` in
Objective-C 3 compatibility mode with `-fobjc-version=3`,
`-fobjc3-profile=compatibility`, and `-fobjc-runtime=gnustep-2.2`. The installed
evidence pairs these queries with execution of deferred cleanup at `-O0` and
`-O2`, carrier storage and package boundaries, and managed throws and cleanup.
The report checks both Objective-C and Objective-C++ with the same catalog.
The advertised feature set excludes async and actors. Strict profiles and
full Core conformance have separate acceptance criteria.

The published SDK examples workflow runs the installed
[language behavior witness](../../tests/clang_foundation/installed_sdk/preview-language.objc3)
on both Linux architectures. It exercises both Optional arms, both Result
arms, typed error identity and LIFO cleanup on normal and checked exits. Each
architecture compiles, links and executes the same source as Objective-C C17
and Objective-C++ C++20 at `-O0` and `-O2` with ARC and manual reference counting.
An unprivileged user runs the checks outside the checkout in a fresh directory
for each build. The terminal job binds all ten query modes and eight behavior
executions per architecture to the released archive, SDK seal, catalog and
clean-install scopes.

| Compatibility feature | What the installed program checks                                          |
| --------------------- | -------------------------------------------------------------------------- |
| `optionals`           | The present arm binds 40. The absent arm returns 0 without incrementing.   |
| `result`              | The success arm binds 42. The error arm checks code 7 before throwing.     |
| `throws`              | The handler receives the original error object by identity.                |
| `defer`               | Inner cleanup records 2 before outer cleanup records 1 on all three paths. |

These observations cover scalar carriers and local checked control flow.
They do not establish resource transfer across package boundaries, strict
profile behavior or full Core conformance.

### Recheck a published capability review

Download and extract the `published-capability-review` artifact. Set `bundle` to
the extracted directory. From the checkout at the workflow commit, run the
following to check the retained receipts offline and compare the result with
the original review. The release revision in the manifest identifies the SDK.
The workflow commit identifies the review tool.

```sh
replay=$(mktemp -d)
python3 -m scripts.objc3c_toolchain.linux_capability_review \
  --manifest "$bundle/preview-manifest.json" \
  --fixture "$bundle/preview-language.objc3" \
  --evidence "$bundle/evidence" \
  --output "$replay/review.json" --print-summary > "$replay/README.md"
cmp "$bundle/published-capability-review.json" "$replay/review.json"
cmp "$bundle/README.md" "$replay/README.md"
```

The review regenerates the feature assertions and checks their digests, flags,
recorded results and executable identities. It does not rerun native code.

For a Core profile claim, the release reviewer also needs the Part 12 report,
executed conformance buckets with their counts and traceability, and the
runtime and ABI manifest validations for that release. Record the independent
conformance, spec and release reviews in the same release evidence bundle.
[Profile release evidence checklist](../../spec/conformance/profile_release_evidence_checklist.md)
