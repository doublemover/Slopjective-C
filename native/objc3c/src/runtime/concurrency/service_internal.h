#ifndef OBJC3_RUNTIME_SERVICE_INTERNAL_H
#define OBJC3_RUNTIME_SERVICE_INTERNAL_H

#include "../public/objc3_runtime_services.h"
#include "service_ref_count.h"
#include "service_checked_lock.h"

#include <atomic>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <list>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <utility>
#include <vector>

namespace objc3::services {

// These are logical scheduler facts. They never expose or infer physical
// thread identity.
uint64_t executor_current_identity() noexcept;
bool executor_is_current_identity(uint64_t identity) noexcept;
// Only inside an executor callback. Reuse its queue node at the back of the
// queue after callback cleanup, without allocation or public queue admission.
void executor_reschedule_current_callback() noexcept;

} // namespace objc3::services

struct objc3_executor final {
  struct WorkItem {
    objc3_executor_callback callback;
    void *context;
  };

  std::atomic<uint32_t> references{1};
  std::atomic<uint32_t> public_references{1};
  const uint64_t identity;
  const bool manual;
  bool main_thread_only{false};
  bool worker_slot{false};
  objc3::services::ExecutorQueueMutex mutex;
  // Separate from the queue lock so callbacks remain reentrant-safe. A pump
  // attempted while another pump is active returns NOT_READY.
  std::mutex pump_mutex;
  std::condition_variable ready;
  std::list<WorkItem> queue OBJC3_GUARDED_BY(mutex);
  bool stopping OBJC3_GUARDED_BY(mutex){false};
  std::vector<std::thread> workers;

  explicit objc3_executor(bool is_manual, uint64_t logical_identity)
      : identity(logical_identity), manual(is_manual) {}
};

// Immutable after publication. A shared linked snapshot lets notification run
// without allocation or runtime locks; a group context holds only its weak
// lifetime link, so persistent observations cannot retain a task/group cycle.
struct ObjC3TaskQuiescenceObserver {
  void (*notify)(void *context);
  std::shared_ptr<void> context;
  std::shared_ptr<ObjC3TaskQuiescenceObserver> next;
};

struct ObjC3TaskGroupScope;
struct ObjC3TaskDependencyWaiter;
struct ObjC3TaskAwaitEdges;
struct ObjC3TaskScopeDependency;

// The retirement context owns a registration ticket, independent of the
// source task and awaited owner. Unlink only after dropping task locks.
struct ObjC3TaskAwaitRetirement {
  std::shared_ptr<void> ticket;
  void (*unlink)(void *) noexcept = nullptr;

  void retire() const noexcept { if (ticket) unlink(ticket.get()); }
};

struct objc3_task final {
  struct AwaitTarget {
    std::mutex mutex;
    objc3_task_t *task;
    // Cancellation ancestry outlives intermediate task records, without
    // owning a task or native frame. Descendants retain their ancestor token;
    // ancestors keep only weak descendant tokens.
    bool cancel_requested{false};
    std::shared_ptr<AwaitTarget> structured_parent;
    // Read and reindexed only under structured_parent's mutex.
    size_t structured_index{0};
    std::vector<std::weak_ptr<AwaitTarget>> structured_children;
    // Task dependency graph edges never own the frame or registration.
    std::weak_ptr<ObjC3TaskAwaitEdges> waiting_dependencies;
    // A scoped group owns membership tickets. The graph lock serializes both
    // this list and publication of ordinary task and closed-group awaits.
    std::vector<std::weak_ptr<ObjC3TaskScopeDependency>> scope_dependencies;
    explicit AwaitTarget(objc3_task_t *value) : task(value) {}
    ~AwaitTarget();
  };
  struct Waiter {
    objc3_completion_callback callback;
    void *context;
    // Runtime-owned await registrations hold callback context independently
    // of the originating frame. Public callback context remains caller-owned.
    std::shared_ptr<ObjC3TaskDependencyWaiter> registration;
  };

  std::atomic<uint32_t> references{1};
  // Cleanup waiters keep records alive without disguising the loss of all
  // ordinary task owners. Serialize release-side liveness decisions separately
  // from task/group state; cancellation and destruction run outside this lock.
  std::mutex reference_mutex;
  uint32_t cleanup_references{0};
  std::atomic<bool> cancel_requested{false};
  // One intrusive wake reservation, transferred to its draining thread. The
  // queue owns a task lease and clears next before releasing the reservation.
  std::atomic<bool> wake_pending{false};
  std::atomic<bool> wake_cancel{false};
  objc3_task_t *wake_next{nullptr};
  mutable std::mutex mutex;
  std::condition_variable completed;
  objc3_executor_t *executor{nullptr};
  objc3_actor_t *actor{nullptr};
  void *frame{nullptr};
  objc3_task_resume resume{nullptr};
  objc3_frame_destroy destroy{nullptr};
  // Completion-only submission owns the initial reference until all terminal
  // callbacks finish. Set before the first resume is queued.
  bool completion_owned{false};
  bool terminal{false};
  bool completion_claimed{false};
  bool resume_after_completion_claim{false};
  bool resume_queued{false};
  bool resume_active{false};
  bool resume_requested{false};
  bool awaiting{false};
  bool await_cancellation_shielded{false};
  bool cancel_after_cleanup{false};
  bool cancel_wake_pending{false};
  // A compiler scope reserves its finalization waiter before executing user
  // work. The reservation itself does not keep a suspended task alive.
  std::shared_ptr<ObjC3TaskGroupScope> group_scope;
  std::shared_ptr<void> group_scope_owner;
  bool group_scope_entered{false};
  bool group_scope_joining{false};
  bool group_scope_forced{false};
  uint64_t await_generation{0};
  objc3_service_status *await_status{nullptr};
  objc3_task_t **await_result_task{nullptr};
  std::shared_ptr<AwaitTarget> await_target;
  std::shared_ptr<ObjC3TaskAwaitEdges> await_edges;
  ObjC3TaskAwaitRetirement await_retirement;
  ObjC3TaskAwaitRetirement cancel_retirement;
  std::shared_ptr<void> continuation_owner;
  // Releasing a cleanup-join lease can destroy group-owned task/error payloads.
  // That work remains part of this task's quiescence after its frame is gone.
  uint32_t continuation_owners_active{0};
  uint32_t callbacks_active{0};
  bool frame_destroying{false};
  bool frame_destroyed{true};
  objc3_completion_kind kind{OBJC3_COMPLETION_CANCELLED};
  bool has_payload{false};
  void *payload{nullptr};
  objc3_value_ops payload_ops{};
  bool payload_ops_set{false};
  objc3_async_result_type declared_result_type{};
  std::string declared_result_identity;
  bool declared_result_type_set{false};
  objc3_async_result_type result_type{};
  std::string result_identity;
  bool result_type_set{false};
  objc3_error_t *error{nullptr};
  std::list<Waiter> waiters;
  // Internal observers run after terminal publication, native frame cleanup,
  // and completion callbacks. They never execute while holding the task lock.
  std::shared_ptr<ObjC3TaskQuiescenceObserver> quiescence_observers;

  ~objc3_task();
};

bool objc3_executor_internal_retain(objc3_executor_t *executor);
void objc3_executor_internal_release(objc3_executor_t *executor);
bool objc3_task_internal_retain(objc3_task_t *task);
void objc3_task_internal_release(objc3_task_t *task);
bool objc3_task_cleanup_retain(objc3_task_t *task);
void objc3_task_cleanup_release(objc3_task_t *task);
void objc3_service_run_task_resume(void *context);
void objc3_task_destroy_frame(void *frame, objc3_frame_destroy destroy);
objc3_task_t *objc3_task_current_callback() noexcept;
objc3_service_status objc3_task_wait_quiescent(objc3_task_t *task);
// Atomically register both observations. A failed registration invokes neither
// callback. Completion consumes context; quiescence is a persistent, weak
// notification, including callbacks added after terminal publication.
objc3_service_status objc3_task_add_group_observers(
    objc3_task_t *task, objc3_completion_callback completion, void *context,
    std::shared_ptr<ObjC3TaskQuiescenceObserver> quiescence);

// Suspension tokens never own the suspended task or its native frame. Late
// notifications use generation identity and cannot revive an abandoned await.
struct ObjC3TaskAwaitContinuation {
  std::shared_ptr<objc3_task::AwaitTarget> target;
  uint64_t generation{0};
};
// Concurrent joins can share immutable membership. Each suspension still
// retires its own edge independently. No token owns a task.
using ObjC3JoinMembers = std::vector<std::shared_ptr<objc3_task::AwaitTarget>>;
struct ObjC3TaskAwaitEdges {
  std::shared_ptr<objc3_task::AwaitTarget> direct;
  std::shared_ptr<const ObjC3JoinMembers> members;
  std::atomic<bool> active{false};
};
struct ObjC3TaskScopeDependency {
  std::shared_ptr<objc3_task::AwaitTarget> member;
};
objc3_service_status objc3_task_register_scope_dependency(
    const std::shared_ptr<objc3_task::AwaitTarget> &owner,
    const std::shared_ptr<objc3_task::AwaitTarget> &member,
    std::shared_ptr<ObjC3TaskScopeDependency> &registration);
void objc3_task_retire_scope_dependencies(const std::shared_ptr<objc3_task::AwaitTarget> &owner);
// Called with the task state lock, or after exclusive destruction begins.
inline void objc3_task_retire_await_edges_locked(objc3_task_t *task) noexcept {
  if (auto edges = std::move(task->await_edges))
    edges->active.store(false, std::memory_order_release);
}
objc3_service_status objc3_task_prepare_await(
    objc3_task_t *parent, ObjC3TaskAwaitContinuation &continuation,
    objc3_service_status *status = nullptr, objc3_task_t **result_task = nullptr,
    bool cancellation_shielded = false, ObjC3TaskAwaitRetirement retirement = {},
    std::shared_ptr<ObjC3TaskAwaitEdges> edges = {});
struct ObjC3TaskAwaitClaim {
  objc3_task_t *parent{nullptr};
  bool wake{false};
  bool transferred_result{false};
  bool cancel_after_cleanup{false};
};
// Claiming invokes no callbacks and releases no task references. Dispatch and
// its retained parent release must happen after all group/publication locks.
ObjC3TaskAwaitClaim objc3_task_claim_await(
    const ObjC3TaskAwaitContinuation &continuation, objc3_service_status status,
    objc3_task_t *owned_result = nullptr,
    std::shared_ptr<void> continuation_owner = {});
void objc3_task_dispatch_await(ObjC3TaskAwaitClaim claim);
void objc3_task_finish_await(
    const ObjC3TaskAwaitContinuation &continuation,
    objc3_service_status status = OBJC3_SERVICE_OK,
    std::shared_ptr<void> continuation_owner = {});
// Marking cannot invoke callbacks. Wake only after releasing group/publication
// locks; failed dispatch can synchronously complete the task and its observers.
bool objc3_task_mark_cancel(objc3_task_t *task);
void objc3_task_wake_cancelled(objc3_task_t *task);

#endif
