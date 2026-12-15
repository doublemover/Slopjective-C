# Linux structured runtime development

The [Source 2.150 group checkpoint](linux_deduced_task_groups.md) now preserves
inferred callback results and source-free task-header group helpers. The required
create/add/iterate/implicit-join surface has concrete C/C++ APIs. Historical
references below to remaining abstract group-library forms are superseded by
this checkpoint; remaining spawn/capture/value contracts and profile acceptance
remain open.

This file tracks maintained runtime work following the task-destination and
nonblocking group-await milestones. The coordinated Linux checkpoint passes the
standalone runtime suites, native feature matrices and installed structured,
task/group-await, async and spawn consumers. Development instrumentation passes
ASan/UBSan and TSan for the structured runtime, task/group-await and five-family
feature matrices. See the [integration acceptance receipt](../support/linux_native_feature_integration_acceptance.json)
for the historical binaries, archive and scope. Compiler-owned scopes now cover
native C frames and ordinary C++ task coroutines. Remaining abstract group-library
forms and complete profile admission stay open.

## Native handle adapters and Linux pool policy

[Native task/group joins](linux_async_handle_joins.md) bridge existing retained
handles into native C async definitions and C++ lazy tasks. They preserve result
and error identity, retain independent leases, queue nonblocking continuations,
and reject hidden own/direct-parent dependency cycles. Group construction leaves
registration open; first resume closes the tree and joins complete quiescence.
The concurrency module is 2.5.0; service ABI 4 and frame ABI 1 are unchanged.

Full GNU runtime instrumentation exposed a lazy global autorelease-mode race.
The Linux patch now uses native per-thread ARC pools exclusively, with no
Foundation mode switch or legacy retained-return slot. Native tokens remain
valid across late `NSAutoreleasePool` class registration. Nil return-value
claiming preserves an empty pool. All nine GNUstep client tests and five
standalone service suites pass; the latter also pass under ASan/UBSan and TSan.
The [current delivery record](../support/linux_cxx_frame_value_acceptance.json)
binds source reports and the coordinated SDK status. Compiler-owned
[C++ task-coroutine scopes](linux_cxx_group_scopes.md) retain pending values and
errors through shielded finalization without resuming a completed coroutine.
[Native C-frame scopes](linux_native_group_scopes.md) now supply shielded
finalization and forced-abandonment cleanup.
Native C group-result iteration is delivered through the typed helpers linked below.

## Structured child cancellation

`objc3_task_start_child`, including `objc3_async_frame_start_child`, now registers
the child's cancellation ancestry before publishing its first resume. The child
inherits the parent's current destination and cancellation state. A later parent
request marks every live structured descendant before dispatching wakeups;
suspended descendants resume at their cancellation observation point. Cancelling
one child leaves its ancestors and siblings alone. `objc3_task_start` remains an
independent start without inherited cancellation.

Cancellation links retain ancestry tokens, with weak links toward descendants
and weak task pointers. They retain no task handle, result, executor, or native
frame. Consequently parent cancellation still reaches a live grandchild after
the intermediate child has completed and its last handle has been released.
Registration and cancellation share a token lock, so a worker cannot observe an
uncancelled child created after its parent's request. Cancellation marking never
invokes callbacks or releases retained task records under group/publication
locks. Wake dispatch and failure cleanup run after those locks have been dropped.

The installed C frame fixture authors witnesses for cancellation before spawn,
cancellation of already-suspended descendants, child-only cancellation, detached
independence, and a released intermediate child. The actor-scheduling fixture
authors a worker registration race with a cancellation request made during the
active parent resume. These witnesses use existing maintained suite entrypoints
and pass in the coordinated batch. Public service ABI layouts and versions are unchanged.

Cancellation ancestry is a cancellation relationship. The shared task API still
requires callers to join owned work explicitly; it does not introduce automatic
structured scope finalization or compiler actor isolation.

Cancellation marking, wake traversal, and final ancestry-token reclamation use
allocation-free iterative walks. A deep structured tree no longer adds one
native call frame per child while requesting cancellation or releasing its last
descendant. A 1,536-frame native C chain exercises queue admission, cancellation,
cleanup and late notifications through final ancestry reclamation.

The development runtime appends child links in amortized constant time.
When storage fills, registration compacts the links if at least half have
expired. Otherwise the vector grows. This also reclaims expired links when a
cancelled parent continues spawning children. A cancellation walk keeps its
current token alive and reads its updated sibling position under the parent
lock. Compaction preserves live sibling order across unlocked wake dispatch.

Scope dependency tickets use the same space policy. Cycle checks discard
expired tickets as they walk the dependency graph. After the last obligation
retires, checking a direct await chain can again proceed without allocating.
The runtime tests cover registration during cancellation, repeated short-lived
children and cycle rejection across ticket compaction.

## Lost continuations and frame cleanup

Actor-discarded resumes, deferred dispatch failures, and last-owner abandonment
now publish task cancellation and request cancellation of structured descendants
before terminalizing the unreachable parent. A child that has hopped to a
different executor is still reached. The active resume flag continues protecting
native frame access until the originating callback and its autorelease pool have
finished. An unexpected exception from a resume callback is contained and follows
the same cancellation cleanup path, rather than stranding the frame silently.

Maintained fixtures author abandoned-parent, cancelled-actor, closed-hop, and
throwing-resume witnesses. They check descendant wakes on another executor,
exactly-once frame cleanup, and harmless late dependency notifications. These
paths pass in the coordinated runtime and installed-consumer batch.

## Canonical main and global executors

Part 7 §7.4.2 now has concrete C runtime destinations:
`objc3_executor_get_main(&executor)` and
`objc3_executor_get_global(&executor)`. Each accessor returns a retained handle;
repeated access preserves the same logical executor identity. A process-lifetime
runtime lease prevents the last client release from closing shared scheduling.
Initialization errors are reported through the ordinary service status and may
be retried. The global executor has a bounded pool of four workers, allowing
independent callbacks to run concurrently. Its reserved workers do not consume
any of the eight caller-created serial worker slots. Actor mailbox jobs and
native task resumes retain their own exclusion rules. Partial pool creation
failure stops and joins already-created workers before returning the error;
no partially initialized destination is published.

The main executor is manual. Linux process main-thread identity, rather than
the thread that first asks for the handle, governs pumping. A non-main thread
receives `NOT_READY` with zero executed callbacks; it cannot execute main-affine
work. Hosts pump main work through the existing executor API. Explicitly created
manual executors retain their existing serialized pumping rules. No struct
layout or service ABI version changes accompany the additive accessors.

Authored C and C++ witnesses cover stable destinations, initialization from a
worker, rejection of pumping on another thread, current logical identities,
four simultaneously active global callbacks, and releasing all client handles
while shared work is pending. Compiler attributes and imported isolation metadata can now identify
these real destinations, but implicit cross-executor call lowering remains a
compiler responsibility. Runtime destination witnesses pass.

## Operation lifetime and nonblocking runtime waits

Group registration, recursive close, blocking completion iteration, and join
hold operation leases separately from their task observers. In particular,
registering an already-terminal task can invoke a synchronous failure observer
which releases the last caller group reference. Registration bookkeeping still
owns the group until it finishes. Group join keeps that ownership through native
frame and callback quiescence after task completion publication. Actor joins
likewise keep an internal operation lease while context cleanup finishes.

Pending task waits on manual destinations return `NOT_READY`, allowing the owner
to pump. Pending actor joins and the internal blocking group-next operation also
return `NOT_READY` from any runtime executor callback, including a different
executor. Such callbacks may be needed to unblock the target's future work.
Completed observations remain immediately available. Authored witnesses cover
reentrant last-owner release during terminal registration, manual-task waits,
and a pending cross-executor actor join. These runtime witnesses pass.

The canonical-global fixture also authors two simultaneously active actor
mailboxes, repeated mailbox cleanup, and a task that repeatedly yields on the
four-worker pool. These distinguish allowed concurrency between independent
actors from required exclusion within each actor and each native task frame.

## Named executor identity and lifetime

`objc3_executor_register_named(name, executor)` retains an executor under an
owned exact-byte name. Names use the ordinary string bytes accepted by
`objc_executor(named("..."))`, without Unicode normalization or case folding.
An active duplicate naming the same executor returns `OK`; a conflicting
destination returns `INVALID_ARGUMENT`. Concurrent registrations publish one
binding. The named namespace is independent of canonical main/global.

`objc3_executor_get_named(name, &executor)` returns a retained destination,
`NOT_READY` for an unregistered name, or `CLOSED` for a retired name.
`objc3_executor_unregister_named(name)` permanently retires a binding and drops
its registry owner after releasing the registry lock. Repeat retirement is
idempotent. Retained task/client destinations remain valid and finish under
ordinary executor ownership rules. A retired name cannot be rebound: lexical
same-name executor proofs must not silently identify old and new destinations.
Hosts retire names explicitly. Names and retirement tombstones have process
lifetime, avoiding automatic shutdown races with executing callbacks.

`objc3_executor_identity` and `objc3_executor_is_current` expose the logical
executor identity and current execution affinity for retained destinations.
They are independent of physical worker identity. Same executor affinity does
not prove same actor instance isolation. C and C++ fixtures author owned-name,
case-sensitive identity, idempotence/conflict, registration-race, retained-client
retirement, and reentrant registry access during last-worker shutdown witnesses.
The runtime and installed structured/task qualification gates pass.

## Allocation-independent async service failures

Native C frame service failures use
`objc3_async_error_create_service(status, &error)` and
`objc3_async_error_get_service(error, &status)`. Each bounded nonzero service
failure has an immutable process-owned error in static placement storage.
Materializing or retaining it allocates nothing and cannot saturate a reference
count, including while reporting `OUT_OF_MEMORY`. Ordinary owned-error
retain/release usage remains valid. `OK`, `CANCELLED`, and unknown statuses are
rejected, preserving genuine cancellation as its distinct completion kind.

The private Objective-C checked-error bridge also materializes this service
transport when either native error-record or payload allocation fails. It still
consumes the supplied native +1 exactly once; null input reports
`INVALID_ARGUMENT`. A standalone authored ownership witness injects both
allocation failures and checks that neither becomes a null cancellation carrier.

C++ task results and awaits recognize this transport and throw
`service_failure(status)` before considering native exception or generic task
error payloads. Native empty-child/invalid-await failures can therefore retain
their original status through independent C frames and C++ consumers. Authored
witnesses cover all service statuses, independent shared error owners, ordinary
error mismatch, and C-frame publication observed by both C++ result access and
suspended awaiters. These async/runtime witnesses pass.

C++ promise publication uses the same transport when result copying or native
exception-error allocation fails. Missing foreign exception carriers and failed
owned-error retention also remain explicit service failures. Only an actual
cancellation representation produces a cancelled completion. An authored
throwing-copy witness checks that `OUT_OF_MEMORY` survives result publication
and native frame cleanup rather than becoming cancellation.

## Cancellation-shielded scope cleanup joins

`objc3_task_group_await_cleanup(group, parent, &frame_status)` supplies the
mandatory quiescence wait needed after a structured scope has requested child
cancellation. It requires a closed group tree and rejects parent membership
cycles and overlapping suspensions. Callers first close/cancel their scope and
handle errors from those operations. Registration failure preserves the status
slot. The C++ owner-aware request `co_await group.cancel_and_join()` performs
those operations and registers the cleanup join through its active promise.

Only this wait is shielded. The owner's monotonic cancellation bit remains set,
and the next ordinary checkpoint still observes cancellation. Cleanup success
always queues a continuation after nested task completion, foreign completion
callbacks, and native frame cleanup. A failure-publication error is reported only
after actual quiescence, even when its completion queue entry was suppressed.

The cleanup waiter retains its parent and group independently of caller handles.
When ready, the group lease transfers through deferred publication into the
selected resume slice. Frame cleanup on actor discard or failed dispatch still
owns that lease. Manual resume/completion requests return `NOT_READY` while
cleanup is pending; forced runtime cancellation waits until quiescence before
reclaiming the parent. Dispatch and all retained-owner release happen outside
task/group/link locks. Empty groups also suspend and queue.

Releasing the transferred scope lease remains active task work after native
frame destruction. This includes group-owned child error and value payload
destructors. Outer joins observe quiescence only after that release finishes;
reentrant cleanup keeps the parent callback identity and cannot wait on itself.
An authored nested-scope witness blocks an inner error destructor after parent
completion and verifies that its outer join still cannot resume.

Authored C17 and C++ witnesses cover cancellation already set on entry, repeated
cancellation, rejected overlapping suspension and premature wake/completion,
abandoned parent/group owners, nested groups, actor resumption and discard,
foreign callback/destructor gates, empty deferred publication, and the C++
cleanup request followed by a normal cancellation checkpoint. These backing
hooks do not claim compiler automatic structured-scope finalization. The runtime
and task/group-await witnesses pass, including the separate sanitizer batch.

## Explicit structured child entry destinations

`objc3_task_start_child_on` and `objc3_async_frame_start_child_on` start an active
parent's structured child on an explicitly retained executor or actor. They
inherit cancellation ancestry before the child's first queue publication and
preserve the parent's own destination. The inherited-destination child APIs
retain their existing contract. These hooks support awaited entries annotated
with main/global/named affinity without temporarily changing the caller's
continuation destination. Frame ownership transfers only on successful start.

Authored C and shared-frame C++ witnesses cover explicit actor/executor entry,
cross-executor parent resumption, cancellation before child creation, initial
child cancellation observation, invalid-destination ownership preservation, and
exactly-once frame cleanup. These runtime witnesses pass. Bounded compiler
attribute lowering and awaited entry are also exercised by the isolation matrix.

## Explicit Objective-C object actor associations

`objc3_actor_bind_object(object, actor)` pins a live Objective-C object and its
mailbox. Duplicate binding to the same actor is idempotent; a conflicting active
actor is rejected. `objc3_actor_get_for_object` returns a retained actor,
`NOT_READY` for an absent association, or `CLOSED` for a retired association.
There is no pointer-address guess or automatically inferred actor instance.

`objc3_actor_unbind_object` requires the old actor already closed and quiescent.
Its check never pumps or blocks. Successful retirement drops object and actor
owners outside every runtime mutex. The old actor cannot accept further jobs,
so a still-live object may subsequently be bound to another mailbox without
overlapping old isolated segments. Repeated unbind reports `CLOSED`. Hosts pair
every successful binding with explicit unbind; compiler setup/teardown must own
that pairing before automatic actor lifetime can be claimed.

Object pins reside in their own runtime archive member. Pure value task/actor
clients retain their libobjc-free link. The maintained native async ARC/MRC
provider authors real object deallocation, reentrant lookup during deallocation,
pending mailbox cleanup, independent retained lookups, conflicting concurrent
registration, and closed-old-mailbox rebinding witnesses. Its existing
instrumented native-runtime source list includes the new member. Native async
instrumentation and installed async/structured/package gates pass.

`objc3_actor_get_executor(actor, &executor)` returns the actor's exact immutable
backing destination with an independent retained lease, including after mailbox
closure. Its identity agrees with `objc3_actor_executor_identity`; sharing a
backing executor never proves that distinct actor instances share isolation.
Compiler entry lowering can compare this destination against canonical
main/global/named affinity before entering an explicitly bound actor. Authored
witnesses cover concurrent queries, distinct actors on one destination, and
using the retained executor after all actor/caller executor handles are gone.

## Ambient child and detached frame starts

`objc3_async_frame_spawn` starts a child of the active runtime task, inheriting
its current actor/executor and cancellation ancestry before first publication.
An invocation outside task execution reports `NOT_READY`. The operation does
not derive a parent from physical thread or destination identity.
`objc3_async_frame_detach` starts independently on the canonical global pool;
neither initial nor later parent cancellation becomes its cancellation source.
Both operations preserve the owned frame on startup failure and clear it only
on successful ownership transfer. The C++ lazy task adapter exposes matching
`start_child()` and `detach()` operations.

These carrier operations back the standard header's Block-taking APIs; only
that recognized source boundary applies capture diagnostics. A C17 witness
authors active actor inheritance, cancellation set before spawn, global detached
independence, explicit group quiescence, and failure-side carrier cleanup.
These runtime and spawn witnesses pass.

## Recognized standard spawn APIs and macros

`objc3.concurrency` now declares Block-taking `objc3_task_spawn` and
`objc3_task_detached` functions carrying the canonical compiler attributes.
`OBJC_TASK_SPAWN(e)` and `OBJC_TASK_DETACHED(e)` expand directly to those calls,
evaluating the argument once and preserving its original capture provenance for
Sendable checks and unused-child diagnostics. Lazy native Block factories own
their captures in both ARC and MRC before the source expression can expire.

The C convenience overloads accept void async-frame Blocks, with distinct
nonthrowing and bare checked-throws callable types. They return one owned task
or null on invalid input/start failure and dispose a failed-start frame. C
nonvoid and typed checked-error effects remain available through the lower-level
owned frame API. C++ overloads preserve generic logical results and distinguish
ordinary C++ async-task from explicit C-frame callable types. Startup failures
throw `service_failure`, with native frames reclaimed by their lazy owner.
Separate bare and typed-E checked-effect overloads retain the Block effect and
transport its owned error in the resulting task; they never convert checked
failure to cancellation or erase it into a nonthrowing Block type.

The canonical compiler implements the C++ typed-E overload dependency:
deduction of ObjC3 function-effect `ErrorType`, exact async/frame effect matching,
and used-template-parameter tracking. Header overload resolution and execution
pass in the spawn matrix. Bounded ordinary C++ raw-frame definitions admit value
parameters and nontrivial results through the [typed value hooks](linux_cxx_frame_values.md),
including move-only parameters and shared private-result descriptors. References
and implicit C++ `this` retain targeted diagnostics.

`tests/clang_foundation/task_spawning` authors C17 and C++20/23 direct/macro
equivalence, cancellation before spawn, preserved actor affinity through
suspension, global detached independence, typed result joins, raw-frame joins,
checked error identity, capture deallocation, failed-start ownership cleanup,
and strict diagnostic parity. All 24 source/PCH configurations pass across
ARC/MRC, O0/O2 and C17/C++20/C++23, both normally and under ASan/UBSan and TSan.
The installed feature gate covers the same matrix.
These APIs retain explicit task/group joining outside admitted native C-frame
or C++ task-coroutine scopes and `with_task_group`. Remaining abstract group-library
forms stay open.

## Compiler-owned C and C++ scopes

[Native C-frame scopes](linux_native_group_scopes.md) now implement the bounded
function/method contract in Part 7 §7.5.2.3. A fresh group, descendant admission
and a preallocated cleanup guard protect pending frame results/errors through
normal exit, cancellation and lost continuations. Scoped C-frame providers also
survive source-free package publication and relocation. Explicit adapter awaits
remain independent of this compiler-owned scope.

[C++ task-coroutine scopes](linux_cxx_group_scopes.md) extend this protocol to
ordinary coroutine and native C++ async bodies. A reserved promise entry hook
establishes the scope before source entry. Final suspension retains pending
return/exception owners until complete quiescence; the notification publishes
without resuming the completed coroutine. Actor/executor affinity and nested
cleanup order survive cancellation, abandonment and failed dispatch.

`with_task_group` owns its callable through callback-frame cleanup. Atomic
grouped starts register membership before dispatch. Its private root owns the
callback; a separate user group supports result iteration and joins. Automatic
sibling-error cancellation preserves the callback's error-handling path, while
explicit cancellation still cancels the complete scope. Cleanup leases cannot
hide loss of the last ordinary task owner.

Source/PCH, source-free packages, nontrivial result ownership, normal/throwing
and cancelled exits, actor/manual/worker destinations, failed allocation and
abandoned frames have maintained witnesses. Remaining abstract group forms,
nontrivial class semantic-package projections and broader profile admission stay
open. The [2.6.0 delivery](linux_dynamic_frame_storage.md) adds dynamic storage. Public async/actor and full-profile predicates stay reserved.

Typed async callback deduction treats ErrorType as a deducible type position,
requires exact async/frame representation, and preserves throwing domains.
Function-address matching uses its established reverse conversion direction.
Native source/specialization/PCH fixtures pass alongside the bounded C++ frame
and spawn runtime matrices. The compiler-owned scopes described above join
their members on exit. Callers manage joins for independent task handles.
