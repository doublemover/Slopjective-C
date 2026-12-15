# Linux nonblocking task-group joins

The Linux runtime implements `objc3_task_group_await`,
`objc3_task_group_await_next` and the retained C++ `objc3::task_group_handle`.
The installed coroutine/group matrix passes all 12 normal configurations. The
preceding [2.4.0 receipt](../support/linux_cxx_group_scope_acceptance.json) retains
its 12 dedicated sanitizer configurations with instrumented services and GNU
Objective-C runtime. Current frame-value/source-PCH instrumentation is bound
separately by the delivery receipt below. The coordinated SDK passes all 33 installed gates, including the
[native handle adapters](linux_async_handle_joins.md) and native ARC-only pool
policy. The [delivery receipt](../support/linux_cxx_frame_value_acceptance.json)
records exact source and archive evidence. Fresh Debian 13 and Ubuntu 26.04
qualification both pass, with ordinary-user consumers and owned-container cleanup.

```cpp
#include <objc3c/runtime/objc3_task.hpp>

objc3::task<int> finish_batch(objc3::task_group_handle group) {
  co_await group;
  co_return 42;
}

auto group = objc3::task_group_handle::create();
auto nested = group.child();
nested.add(work);
group.close();
auto result = finish_batch(group).start(executor);
```

Close fixes membership throughout the nested group tree before an await is
accepted. Joining a group that contains the awaiting task is rejected. Several
independent tasks can await the same group; group completion does not consume
the direct-child results returned by `objc3_task_group_next`.

Every successful await queues a continuation, including a previously completed
or empty group. The continuation retains its parent's current executor or actor
destination. Workers never block, and manual executors require their owner to
pump normally. Readiness includes nested groups, terminal tasks, native frame
destruction and completion callbacks active at the quiescence observation.
Callbacks registered after that observation do not invalidate a stored join
result. Persistent weak notifications also cover callbacks registered after a
task's earlier terminal completion.

In the development runtime, overlapping joins share one membership snapshot
once registration has settled throughout the closed tree. A join that arrives
while a nested registration can still fail uses its own snapshot. Each join
checks for cycles against the current dependencies and retires independently.
Cancelling an ordinary waiter leaves cleanup waits and other joins intact.
The group holds only a weak reference to the snapshot, so the last waiter
can release its storage even if the caller keeps the group handle.

For a stable group with N member entries and W suspended joins, the membership
and waiter records together use O(N + W) space. Each admission still examines
the dependency graph. Independent members need no extra traversal storage.
While both ordinary and cleanup joins remain pending, a member notification
can skip the entire waiter queue.

For nested groups, each readiness check starts with the child that last
blocked the join. This avoids repeatedly locking a growing list of finished
siblings as children complete in order. A successful join still checks every
branch, including earlier children that may have acquired a late callback.
The runtime checks individual direct tasks after nested work settles.

If the runtime cannot publish a failure to an ancestor, ordinary joins search
for that failure even when another sibling is still running. Only joins
covering the affected branch report the publication failure. Cleanup joins
wait for all frames and callbacks to finish before reporting it.

Closed groups also provide typed asynchronous result iteration:

```cpp
objc3::task<int> sum_batch(objc3::task_group_handle group) {
  int total = 0;
  while (auto completed = co_await group.next<int>())
    total += completed.result();
  co_await group;
  co_return total;
}
```

`next<T>()` returns one retained `task_handle<T>` or an empty handle when all
direct tasks have been consumed. Every operation queues a continuation,
including ready results and closed drain. Nested groups supply their own
iteration results. A group with only nested tasks can finish direct iteration
before its recursive join becomes ready. A returned task is terminal; frame
and callback cleanup remain covered by the separate group join.

Registered consumers reserve in FIFO order, selecting direct tasks by
completion order. Reservation occurs under the completion-publication lock,
so a polling consumer cannot steal a task already assigned to an async waiter.
Canonical type identity, representation and layout are checked before
consumption. A mismatch reports `service_failure(TYPE_MISMATCH)` and leaves that
task available for a matching consumer. The runtime owns copied expected-type
identity bytes through suspension. Failed and cancelled child tasks are also
returned as retained handles; their ordinary `result()` operations report the
failure or cancellation. First-failure sibling cancellation precedes result
reservation as it precedes ordinary group completion publication.

Hosts can poll the same stream with `objc3_task_group_next_typed` or
`group.try_next<T>()`. Both return immediately and may be used while the group
is still open. The type check and claim happen under the same lock as async
reservation. A type mismatch leaves the earliest result available, including
when a later result has the requested type. Async waiters keep any results
they have already reserved.

```cpp
auto observed = group.try_next<int>();
if (!observed) {
  // No result is ready. The host can retry after processing other work.
} else if (*observed) {
  consume(observed->result());
} else {
  // The closed group has no more direct results.
}
```

The C function returns `NOT_READY` for a pending poll and `CLOSED` for drain.
Only `OK` writes a retained task to the output slot. Explicit group cancellation
with no ready result returns `CANCELLED`; C++ throws `task_cancelled`. A child
that completes afterward can still be polled. Both APIs return failed or
cancelled children as terminal handles, so their underlying error or
cancellation can be observed through ordinary result access. Full tree and
frame quiescence still use the separate join operation. The typed C entrypoint
is additive to service ABI 4 and requires the matching runtime archive.

Cancellation before reservation consumes nothing. Once reservation assigns an
owned task to the live parent frame, that task remains consumed. Later parent
cancellation or dispatch failure releases the reserved owner through frame
cleanup. Releasing a pending consumer invalidates its suspension generation;
its late notification cannot consume a result or write an abandoned slot.

C frame providers call
`objc3_task_group_await(group, parent, &frame->join_status)` from the parent's
active resume. Successful registration requires suspension. The status slot
must remain in the frame until resumption. The runtime stores `OK`, `CANCELLED`,
or `NOT_READY` for failed failure publication before queueing that continuation.
Rejected registration preserves the slot. The scheduler protects slot access
with the parent's task lock and suspension generation; cancellation, terminal
completion and abandoned frames invalidate later notifications.

C providers use
`objc3_task_group_await_next(group, parent, expected_type, &frame->status, &frame->result)`
with an initially null result slot. The optional expected descriptor is copied
during registration. Both slots remain in the frame until resumption. `OK`
transfers one retained task, `CLOSED` returns a null result at direct-child
drain, and cancellation or mismatch transfers no task. Frame destruction must
release a nonnull reserved result, including when resumption never occurs.
Registration failure preserves both slots. The same closed-tree and membership
cycle checks apply to joins and result iteration.

This handle exposes shared library ownership. Callers explicitly close and join
groups before releasing their last owner. Cancellation of one waiting parent
leaves shared group tasks running; `group.cancel()` requests cancellation of the
group tree. Dispatch failure terminalizes an unreachable parent as cancellation.
Native C async definitions can now use typed task joins and
`objc3_task_group_join_async` through the shared frame ABI. The
[native C iteration helpers](linux_native_group_iteration.md) return owned
`Optional(T)` results through compiler-owned layout plans. Compiler-recognized
[native C-frame scopes](linux_native_group_scopes.md) and
[C++ task-coroutine scopes](linux_cxx_group_scopes.md) add implicit shielded
finalization. Public async/actor capabilities remain reserved. An ordinary adapter await
does not shield the original caller's scope cleanup from cancellation.

The new exported symbol requires the matching runtime archive. Service ABI 4
record layouts are unchanged, and there is no fallback to a blocking operation.
The updated runtime header changes the exact SDK frame-header identity, so
compilers, headers, source-free interfaces and runtime archives must be rebuilt
and packaged together.

The focused `objc3_task_group_await` CTest covers manual and worker executors,
nested groups, independent waiters, callback and destructor gates, late callback
registration, typed FIFO result reservation, descriptor copying, ownership,
cancellation before and after reservation, cycle rejection, actor resumption
and dispatch pressure. The installed coroutine qualifier includes this witness in
its C++20/23 and Objective-C++ ARC/MRC matrix. Its source-free provider also
contains a group-awaiting coroutine, and the sanitizer qualifier instruments
the dedicated witness with the runtime services.

The shared-frame fixture also implements both operations in C17 resume
callbacks. Its result adapter retains the selected task in a separate frame
slot, copies successful typed values, forwards owned error/cancellation
completions and releases the selected task during frame cleanup. The mixed
C/Objective-C provider and C++/Objective-C++ consumer matrix covers result
ordering, type rejection without consumption, queued drain, cancellation on
both sides of reservation, abandoned frames and actor-inherited private
children. Object and Block task handles remain usable after the producing
groups and original handles are released, including present nil results.
These witnesses pass in the source-free async C ABI and instrumented runtime
qualification paths recorded by the coordinated delivery receipts. The C++
group witness additionally covers `join_task<T>` with nontrivial results and
`finish_task_group`, including release of original handles and continuation on
a different executor. Source-free C++ consumers, DWARF validation and O0 debugger
checks remain enrolled in the installed coroutine gate.
