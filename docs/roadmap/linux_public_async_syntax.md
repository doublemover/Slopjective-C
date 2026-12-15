# Public async source spellings

Source 2.239 / System 2.165 accepts contextual `async` suffixes and `await`
expressions in Objective-C 3.0 development mode. Free functions, function-pointer
and Block types, Objective-C methods, C++ methods and lambdas share the existing
checked function-effect machinery. Function declarators, lambda specifiers,
method-selector termination and C++ tentative parsing recognize the same syntax.
Ordinary `async`/`await` names and calls outside active effect contexts remain
ordinary identifiers; unambiguous await prefixes outside async bodies diagnose.

`async` selects the persistent shared `objc3_async_frame` physical entry in C and
C++, matching `__objc3_async_frame`. Existing internal C++ task entries retain
their separate `__objc3_async` representation. Canonical publication normalizes
the public spelling to the established ABI-specific intrinsic form; no new frame
layout or runtime service ABI is introduced. Type printing also keeps the C++
task spelling explicit, preventing a printed task type from reparsing as the
new public frame spelling. PCH and imported interfaces preserve that distinction.

This is source implementation, not full portable async acceptance. Public
async/actor feature predicates remain reserved. Source 2.240 adds
[explicit C completion exports](linux_async_c_completion_exports.md). Broader
ownership and isolation cases, full Part 7/11 profiles and matching SDK and
native ARM qualification remain open.

Maintained compiler controls cover public free/indirect/Block/method/lambda
forms, ordinary identifier reuse, duplicate effects, outside-context diagnostics,
PCH replay and distinct frame/task type printing. Native source-free controls
compile public provider objects, prove intrinsic interface equivalence, remove
the provider source and execute lazy nested/indirect/void/cancelled frames in
C17/C23/C++20/C++23 ARC/MRC. All eight native programs, 96 source/PCH commands,
126 AST controls, six selected publisher groups and 100 focused tooling checks
pass. Native execution also uncovered a C23 opaque-tag import failure: separately
checked translation units now match corresponding named incomplete tags while
retaining tag, attribute, incompatible-definition and same-AST scope rejection.
The preceding structural comparator fails the new positive C23 unit control;
all four new opaque/type-printing controls pass after the repair. Existing async
AST dump expectations retain the explicit task spelling. Fresh maintained-patch
reconstruction reproduces every changed compiler/control file.

The installed C17 witness sends a checked async Objective-C message from a
separately compiled consumer. The method owns its receiver and consumes its
argument. The consumer releases both of its claims before running the frame and
checks unstarted disposal, cancellation before entry, cancellation at a
confirmed suspension, and destruction when a closed actor rejects the suspended
frame's resume. Entry, lexical cleanup and each object's destruction have
separate counters. The MRC method balances the consumed argument in a native
`defer`.

Successful return and checked failure publish the original argument as the
result or error. Each completion runs with zero, one and two readers. With
zero readers, releasing the task and draining the pool must destroy the
argument. With two readers, the second copy or retained error must preserve
the object's identity after the first reader releases its claim. The last
release must destroy it exactly once.

Attempts to copy a result before entry or during suspension must return
`NOT_READY`. Cancelled and failed tasks must report `CANCELLED` and `FAILED`
respectively. Each unsuccessful read must leave the destination unchanged.
A late cancellation request must preserve the terminal completion.

The C17 qualification checks all ten routes under ARC and MRC at O0 and O2.
Each mode runs a cold source build, a fully reused build, a declaration-only
PCH consumer linked with a separate provider object and a relocated package
consumer. Clang embeds the declaration header in the PCH. The qualifier
removes the provider implementation, header and source build before compiling
either independent consumer. The semantic interface must retain the method's
C-frame ABI, typed `id<Error>` effect and consumed parameter contract.

All 160 route checks passed on Linux x86-64 using the checkout fixture and
Preview 2 SDK. The focused PR check runs the source and PCH paths at ARC O2.
Fresh archive verification on x86-64 and AArch64 remains open in
[#8358](https://github.com/doublemover/Slopjective-C/issues/8358). This
evidence covers the owned C17 method above. Broader public async feature
predicates remain reserved.
