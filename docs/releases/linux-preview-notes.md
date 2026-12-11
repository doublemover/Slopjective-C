# Objective-C 3.0 Linux SDK preview

This preview ships the native Clang-based compiler and GNUstep runtime for
Linux x86-64 and AArch64. The attached `linux-release.json` identifies the
qualified source revision, archives, SDK seals, Linux ABI minimums, and hosted
qualification runs. The distribution matrix covers Debian 13 and Ubuntu 26.04.

Download the archive for your architecture, the two installer files, and
`SHA256SUMS`. Follow the [Linux install guide](https://github.com/doublemover/Slopjective-C/blob/main/docs/releases/linux.md#install-and-run).

The attached source archives contain Slopjective-C, including the build
scripts and patches, and the pinned revisions of LLVM, libobjc2, and robin-map.
Use `linux-release.json` to identify the revisions and `SHA256SUMS` to verify
the downloads. Report suspected vulnerabilities through
[GitHub private vulnerability reporting](https://github.com/doublemover/Slopjective-C/security/advisories/new).

Public features include `defer`, `Optional`, `Result`, and typed `throws` in
the modes recorded in the
[language capability catalog](https://github.com/doublemover/Slopjective-C/blob/main/schemas/objc3-language-capabilities.json).
Public async/await and actors remain reserved. Preview qualification covers the
distributed products and the tested features and does not assert whole-profile
conformance.

## Preview 3 changes

- A locked package can declare its owner with `@module Example.Parser;` and
  import a dependency with `@import Example.Dependency;`. The compiler
  diagnoses self-imports and declarations that disagree with the package lock.
- Package resolution supports immutable registry snapshots and offline reuse
  of verified archives. Workspace indexing uses the same package inventory
  and reports where imported declarations came from.
- Objective-C++ key-path updates on resource-owning values propagate checked
  getter and setter errors. Compound assignments and increment and decrement
  evaluate each operand once. Isolated accessors remain outside this scope.
- C++ and Objective-C++ packages can share an explicitly selected C interface
  with compatible layouts. The projection excludes native C++ types that
  cannot cross the boundary.
- Generated Swift overlays can transfer owned opaque results through checked
  calls and async continuations using the declared lifetime contract.

The compiler extension ABI remains 24. Rebuild objects, precompiled headers,
semantic interfaces and dependent packages with the selected SDK. Earlier
interface readers cannot consume the new checked key-path capabilities.
