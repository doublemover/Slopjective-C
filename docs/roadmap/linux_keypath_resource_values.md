# Resource-owning C++ key-path values

Source 2.126 / keypath 2.11 admits native by-value C++ resource owners through
key-path reads, writes, record traversal and nested writeback. A complete C++
record with a user-provided, nondeleted, nonthrowing destructor supplies its own
resource copy/move/destruction. Native overload resolution still checks each
required constructor and setter operation. Composed records and arrays retain
their members' individual lifetimes. Whole nontrivial C++ unions with an explicit
nonthrowing native lifetime are also admitted; their own copy/destructor pair
preserves the active scalar/resource arm.

This admission cannot waive borrowed storage. Raw resource values, raw-resource
aggregates without owning members, resource owners with throwing destructors and
resource contracts reached through arbitrary pointer types retain their gates.
Implicit/managed union ownership, traversal into a nontrivial union arm and
effectful/isolated accessors remain separate.
A raw resource field selected out of an otherwise admitted owner is still rejected.

The maintained witness checks exact open/close counts for whole values, composed
pairs, scalar fields and nested writeback. It injects each relevant copy failure
and setter failure, checks preservation of the old stored value, and verifies
that union copies retain their selected arm/value, failed union setters preserve
the old value, and that a nullable intermediate skips accessors while still evaluating and cleaning
up its independent owning argument. C++20/23, ARC/MRC and source/PCH execution
passes eight ASan/UBSan configurations / 60 commands. All 29 key-path compiler
cases pass, including 52 new commands across all four profiles, plus 48 AST controls.

Source-free signatures and published literal bodies require
`objc3.keypath-resource-values.v1`. Scalar final values also require it when their
accessor traverses a resource owner. Unpublished bodies do not require it.
Production catalog, emitter, contract validation and decoder share the capability;
older readers and missing/invented capability claims reject. Dependency traversal
also recognizes compiler-owned key-path records from type locations, preserving
logical Root/Value dependencies instead of requiring private generated record
names from another package. Four C++20/23 ARC/MRC source-free profiles pass, including signature-only,
scalar-body-only and unpublished-body controls. Nine adjacent frontend groups and
codec/isolation controls pass. Eleven real artifact families pass 220 exact
production decoder replays, including independent resource-record and nontrivial
union inputs, changed-byte rejection and unsupported-capability controls. All 51
open issue bodies/timestamps remain unchanged.

Native metadata remains descriptor ABI v2; extension ABI 24, native frame 1,
runtime services 4 and schema 2.2 are unchanged. These are development-source
receipts. Final package/profile consolidation and the replacement SDK remain open.

Source 2.261 / keypath 2.13 admits explicit by-value C++ resource owners
whose destructors may throw on native Linux with C++ exceptions enabled.
Typed accessor functions use ordinary C++ exception unwinding. The tested
inherited resource owner keeps its base cleanup even when the derived
destructor throws.

Whole-value reads, intermediate field reads and writeback, and skipped
nullable writes exercise exact resource counts and catch identity. A late
destructor after a successful setter preserves the completed update. A
skipped write evaluates and destroys its value without dispatching the
setter. Raw resource fields, erased borrowed ownership and compilation
without C++ exceptions still fail admission.

All 24 source/PCH native key-path configurations pass in 156 commands.
Eight smaller x86-64 executions and AArch64 IR cover the new destructor
path. Four interface replays retain the resource capability, and five
compiler controls cover positive and rejected cases.

## Checked accessors and writeback

On native x86-64 and AArch64 Linux, an inferred key path can carry the
synchronous checked error effect of a nonisolated property with a by-value
C++ resource owner. A checked access uses `tryValue(KeyPathSet(...))` or
`tryValue(KeyPathGet(...))` and the ordinary checked-error handling forms.
Each operation carries the error type of the accessors it invokes.
`KeyPathAsReadOnly` retains the read effect.

A nested field update reads an owning snapshot, updates that snapshot and
invokes the record property's setter once. A checked getter failure skips
the setter. A checked setter failure propagates the same error object and
releases the snapshot and setter argument. The witness setter checks for
failure before committing, so the failed write preserves the stored value.
A nullable receiver skips the later accessors after evaluating the
independent write value once and destroys its resources.

Published inline bodies that use checked key paths require
`objc3.keypath-checked-access.v1`. Source-free replay reconstructs the
accessors from the published method effects and the written key-path
operations. Use inferred paths with `KeyPathGet`, `KeyPathSet`, or typed
subscripts. Checked reads support `tryValue`, `tryForce` and `tryOptional`.
Simple subscript assignments use `tryValue(root[path] = value)` or
`tryForce(root[path] = value)`, preserving the established assignment result
after a successful setter or a nullable skip.

Source-free checked subscript bodies also require
`objc3.keypath-checked-subscripts.v1`. The installed package fixture runs
the published read and write bodies from a relocated provider interface
and object. It checks the original error identity, resource counts and
stored fields and verifies that a bare checked write fails after import.

Checked compound assignments and prefix/postfix updates support
`tryValue` and `tryForce`. Each accessor carries its own checked error
type. A getter failure stops the update before arithmetic or writeback.
A setter failure releases the live values without returning an assignment
result. Root, key and right-hand-side operands still evaluate once in that
order. Compound updates follow the established missing-receiver read
policy at the getter. Plain nullable writes retain their skip behavior.

Published checked update bodies require `objc3.keypath-checked-updates.v1`
in addition to the checked subscript capability. The package witnesses
exercise the published update on success and at both failure boundaries.

Public spellings for checked path types and checked object-routing
accessors are follow-up work. Actor hops remain a separate change.
