# Native compiler maintainer workflows

Use the [current CLI appendix](objc3c_public_command_surface.md) and
[contributor checks](../../CONTRIBUTING.md). The source owners are the native
compiler/frontend/runtime, maintained LLVM patches and their focused fixtures.

## Native compiler edits

Prepare the pinned development tree using the README instructions. Edit its
real source files, then export the paths you changed into the maintained patch
stack. For an edit to `SemaExpr.cpp`, the export command is:

```sh
python -B -m scripts.objc3c_toolchain.export_development_patches --paths clang/lib/Sema/SemaExpr.cpp
python -B -m scripts.objc3c_toolchain seal-development
python -B -m scripts.objc3c_toolchain verify-development
```

Include all changed native source, headers and tests in the export. Commit the
maintained patches and manifest with the frontend/runtime integration and
fixtures. Do not commit the nested LLVM checkout or add a parallel draft tree.

Run these before building Clang. The diagnostic check downloads only the pinned
diagnostic tables and validates references in the Linux and Darwin patches.
The header checks use stock `clang` on `PATH` and a relocated SDK layout.

```sh
uv run python -m scripts.objc3c_toolchain.check_llvm_patch_application --diagnostics-only
uv run pytest -q tests/tooling/test_darwin_registration.py tests/tooling/test_darwin_sdk.py \
  -k 'declared or relocated_compiler'
```

Inspect the Linux build plan before a substantial compiler build:

```sh
python -B -m scripts.objc3c_toolchain check-host-tools --runtime
python -B -m scripts.objc3c_toolchain build-plan build --host linux-x86_64
```

Use bounded compile/link pools and focused checks while implementing a coherent
span. Native changes require a matching sealed/staged foundation before rebinding
the facade. Frontend/runtime work uses the affected CMake targets and tooling
pytest suites; document any postponed validation until it is completed.

## Documentation and onboarding

For site source changes, regenerate the checked-in page with
`python -B scripts/build_pages.py`. Run the route guard and focused tests:

```sh
python -B -m scripts.objc3c_toolchain.check_onboarding
python -B -m pytest -q tests/tooling/test_current_onboarding.py
```

The contributor guide and both command appendices are maintained documentation,
not outputs of the historical command generators. Reader routes must use the
current native CLI and supported helper entrypoints.

## Editor workspace checks

Run the language-service replay and focused index tests.

```sh
uv run python -m scripts.objc3c_workflow validate-language-service
uv run pytest -q tests/tooling/test_developer_tooling_source_graph_surface.py \
  tests/tooling/test_developer_tooling_source_index_surface.py \
  tests/tooling/test_developer_tooling_workspace_index_surface.py \
  tests/tooling/test_developer_tooling_language_service_core.py
```

The workspace index reads the [showcase catalog](../../showcase/portfolio.json),
the standard library module inventory and native package manifests. The catalog
can name a source entry inside a project directory, as it does for the installed
managed example. Workspace manifests supply the application source, declared
providers and dependency locks. The index records which providers the
application selects. Lexical imports stay unverified until the compiler supplies
resolution evidence. Workspace symbol requests return an explicit unavailable
result when the semantic index lacks a compiler manifest or its package checks
fail.

## Coordinated Linux delivery

When an implementation batch is ready, finish its postponed validation and run:

```sh
python -B -m scripts.objc3c_toolchain build-sdk
```

This operation builds/tests the foundation, runtime and facade, runs installed
qualification, seals an archive and activates the qualified installation. Reuse a
verified foundation when it has the same compiler source/build identity. Keep
source, scripts and fixtures fixed throughout the candidate run.

Fresh Debian/Ubuntu archive qualification is a separate operation owned by
`scripts/qualify_linux_distributions.py`; inspect its `--help` for the release
receipt and requested qualification scope. Record the archive checksum, SDK
seal, native build identity and actual checks in the acceptance receipt.

The native PR, preview calibration, and installed LLVM assurance jobs can
restore one compressed preview archive by native host and its reviewed
SHA-256. The installer checks the archive, source build, and seal before
activation. Manual preview calibration or installed LLVM assurance runs can
populate the cache after success. Native PR jobs remove the compressed file
after installation to leave room for compilation.

Hosted builds, qualification, artifact transfers, and evidence gates use the
GitHub Actions job deadline. Coverage records elapsed work. Test fixtures can
declare a liveness deadline when nontermination is a test failure. Network
provisioning detects stalled transfers. Optional LLVM IR, reduction, and
expensive-check commands accept a deadline when requested by the caller.

For public delivery use the [Linux release owner checklist](../releases/linux.md#release-owner-checklist).
The draft workflow accepts two successful native qualification runs for its
checked-out revision. The release owner reviews and publishes the draft.

Do not repeat SDK/archive qualification for prose-only edits. Reclaim completed
test executables and duplicate stages through their existing owners, retain the
active SDK/archive, and keep build products and temporary evidence ignored.

For diagnostics that can discard their scratch output on exit, run
`python -B -m scripts.objc3c_toolchain.workspace_cleanup --run COMMAND`.
Keep evidence you want to retain in an explicit output directory. Run the same
module without arguments for allocated sizes and a list of expired, unlocked
scratch directories. Add `--apply` to reclaim those owned directories.
