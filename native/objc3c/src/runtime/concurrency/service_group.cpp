#include "service_group.h"

#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <list>
#include <memory>
#include <mutex>
#include <new>
#include <optional>
#include <unordered_map>
#include <utility>
#include <vector>

namespace objc3::services {

struct TaskGroup;
template<class Waiter> struct GroupAwaitRegistration;

struct GroupParentLink final {
  std::mutex mutex;
  TaskGroup *group{};
};

struct FailurePublicationState final {
  std::mutex mutex;
  // A tree-wide hint only. The failing subtree determines the join status.
  std::atomic<bool> publication_failed{false};
};

struct TaskGroup final {
  struct TaskEntry {
    objc3_task_t *task{};
    std::shared_ptr<ObjC3TaskScopeDependency> scope_dependency;
    bool completed{false};
    bool failed{false};
    bool scope_body{false};
    TaskEntry *next_ready{nullptr};
  };
  struct NextWaiter {
    ObjC3TaskAwaitContinuation continuation;
    std::shared_ptr<GroupAwaitRegistration<NextWaiter>> retirement;
    objc3_async_result_type expected{};
    std::string identity;
    bool typed{false};
    ObjC3TaskAwaitClaim claim;
    objc3_task_t *untransferred_result{nullptr};
  };
  struct JoinWaiter {
    ObjC3TaskAwaitContinuation continuation;
    std::shared_ptr<GroupAwaitRegistration<JoinWaiter>> retirement;
    objc3_service_status status{OBJC3_SERVICE_OK};
    bool cleanup{false};
    objc3_task_t *owned_parent{nullptr};
    std::shared_ptr<void> cleanup_owner;
    std::shared_ptr<ObjC3TaskGroupScope> scope;
    JoinWaiter() = default;
    JoinWaiter(const JoinWaiter &) = delete;
    ~JoinWaiter() {
      objc3_task_cleanup_release(owned_parent);
    }
  };

  std::atomic<uint32_t> references{1};
  unsigned depth{1};
  TaskGroup *reclaim_next{nullptr};
  std::mutex lifetime_mutex;
  mutable std::mutex mutex;
  std::shared_ptr<FailurePublicationState> failure_publication;
  std::shared_ptr<GroupParentLink> self_link;
  std::shared_ptr<GroupParentLink> parent_link;
  std::shared_ptr<objc3_task::AwaitTarget> scope_target;
  std::condition_variable changed;
  // Stable nodes preserve registration order across index growth and removal
  // of failed registrations. Publication and reservation never allocate.
  std::list<TaskEntry> tasks;
  std::unordered_map<objc3_task_t *, std::list<TaskEntry>::iterator> members;
  // Scope cancellation starts after close. Only rollback of an in-flight
  // registration can still remove a node while cancellation runs unlocked.
  std::optional<std::list<TaskEntry>::iterator> next_cancellation;
  TaskEntry *ready_head{nullptr};
  TaskEntry *ready_tail{nullptr};
  size_t completed_count{0};

  auto find_member_locked(objc3_task_t *task) {
    auto found = members.find(task);
    return found == members.end() ? tasks.end() : found->second;
  }

  void publish_locked(TaskEntry &entry) {
    entry.completed = true;
    ++completed_count;
    if (ready_tail) ready_tail->next_ready = &entry;
    else ready_head = &entry;
    ready_tail = &entry;
  }

  void consume_locked() {
    auto *entry = ready_head;
    ready_head = entry->next_ready;
    entry->next_ready = nullptr;
    if (!ready_head) ready_tail = nullptr;
  }

  std::vector<TaskGroup *> children;
  // The last pending child is a starting point, never a readiness cache.
  size_t join_cursor{0};
  std::weak_ptr<const ObjC3JoinMembers> join_members;
  std::list<JoinWaiter> join_waiters;
  // Cleanup waits are shielded and leave the queue only on notification.
  size_t cleanup_waiters{0};
  std::list<NextWaiter> next_waiters;
  uint32_t registrations_inflight{0};
  uint32_t child_closures_inflight{0};
  bool closed{false};
  bool cancelled{false};
  bool explicitly_cancelled{false};
  bool first_failure_seen{false};
  objc3_error_t *first_failure{nullptr};
  bool failure_propagation_failed{false};

  void mark_publication_failure_locked() {
    failure_propagation_failed = true;
    failure_publication->publication_failed.store(true, std::memory_order_release);
  }

  TaskGroup()
      : failure_publication(std::make_shared<FailurePublicationState>()),
        self_link(std::make_shared<GroupParentLink>()) {
    self_link->group = this;
  }

  ~TaskGroup() {
    {
      std::lock_guard<std::mutex> lock(self_link->mutex);
      if (self_link->group == this) self_link->group = nullptr;
    }
    for (const auto &entry : tasks) objc3_task_release(entry.task);
    for (auto *child : children) task_group_release(child);
    objc3_error_release(first_failure);
  }
};

template<class Waiter>
struct GroupAwaitRegistration {
  using Queue = std::list<Waiter> TaskGroup::*;
  const std::shared_ptr<GroupParentLink> link;
  const Queue queue;
  const typename std::list<Waiter>::iterator position;
  bool linked{false}; // Serialized by the group's mutex.

  GroupAwaitRegistration(TaskGroup *group, Queue queue,
                         typename std::list<Waiter>::iterator position)
      : link(group->self_link), queue(queue), position(position) {}

  static void unlink(void *opaque) noexcept {
    auto &registration = *static_cast<GroupAwaitRegistration *>(opaque);
    std::list<Waiter> retired;
    {
      std::lock_guard<std::mutex> lifetime(registration.link->mutex);
      if (auto *group = registration.link->group) {
        std::lock_guard<std::mutex> lock(group->mutex);
        if (registration.linked) {
          registration.linked = false;
          retired.splice(retired.end(), group->*registration.queue, registration.position);
        }
      }
    }
  }
};

} // namespace objc3::services

struct ObjC3TaskGroupScope final {
  objc3::services::TaskGroup *group{};
  std::list<objc3::services::TaskGroup::JoinWaiter> reservation;
  ObjC3TaskGroupScope() { reservation.emplace_back(); }
  ~ObjC3TaskGroupScope() { objc3::services::task_group_release(group); }
};

namespace objc3::services {

namespace {

struct ObserverContext { TaskGroup *group; objc3_task_t *task; };
#if defined(OBJC3_RUNTIME_SERVICE_TESTING)
thread_local void (*before_observers)(void *) = nullptr;
thread_local void *before_observers_context = nullptr;
std::atomic<TaskGroupFailurePropagationHook> failure_propagation_test_hook{nullptr};
std::atomic<void *> failure_propagation_test_context{nullptr};
#endif

TaskGroup *retain_if_alive(TaskGroup *group) {
  if (!group) return nullptr;
  std::lock_guard<std::mutex> lock(group->lifetime_mutex);
  if (!try_retain(group->references)) return nullptr;
  return group;
}

struct GroupOperationLease final {
  TaskGroup *group;
  explicit GroupOperationLease(TaskGroup *value) : group(retain_if_alive(value)) {}
  ~GroupOperationLease() { task_group_release(group); }
};

TaskGroup *retain_parent(TaskGroup *group, bool *retain_failed = nullptr) {
  if (retain_failed) *retain_failed = false;
  if (!group->parent_link) return nullptr;
  std::lock_guard<std::mutex> lock(group->parent_link->mutex);
  TaskGroup *parent = group->parent_link->group;
  if (!parent) return nullptr;
  parent = retain_if_alive(parent);
  if (!parent && retain_failed) *retain_failed = true;
  return parent;
}

struct AncestorLeases final {
  std::vector<TaskGroup *> groups;
  ~AncestorLeases() {
    for (auto *group : groups) task_group_release(group);
  }
};

objc3_service_status snapshot_failure_ancestors(TaskGroup *group,
                                                AncestorLeases &ancestors) {
  TaskGroup *child = group;
  for (;;) {
    bool retain_failed = false;
    TaskGroup *parent = retain_parent(child, &retain_failed);
    if (!parent) {
      if (retain_failed) return OBJC3_SERVICE_NOT_READY;
      return OBJC3_SERVICE_OK;
    }
    try {
      ancestors.groups.push_back(parent);
    } catch (...) {
      task_group_release(parent);
      return OBJC3_SERVICE_OUT_OF_MEMORY;
    }
    child = parent;
  }
}

void take_next_notifications_locked(TaskGroup *group,
                                    std::list<TaskGroup::NextWaiter> &ready);
void dispatch_next_notifications(std::list<TaskGroup::NextWaiter> &ready);

void publish_explicit_cancellation_locked(
    TaskGroup *group, std::list<TaskGroup::NextWaiter> &ready) {
  group->cancelled = true;
  group->explicitly_cancelled = true;
  take_next_notifications_locked(group, ready);
  group->changed.notify_all();
}

struct CancellationBatch {
  struct Entry { objc3_task_t *task; bool wake; };
  std::vector<Entry> entries;
  std::list<TaskGroup::NextWaiter> next;
  objc3_service_status request(objc3_task_t *task) {
    if (!objc3_task_retain(task)) return OBJC3_SERVICE_NOT_READY;
    try { entries.push_back({task, false}); }
    catch (...) {
      objc3_task_release(task);
      return OBJC3_SERVICE_OUT_OF_MEMORY;
    }
    entries.back().wake = objc3_task_mark_cancel(task);
    return OBJC3_SERVICE_OK;
  }
  ~CancellationBatch() {
    for (const auto &entry : entries) {
      if (entry.wake) objc3_task_wake_cancelled(entry.task);
      objc3_task_release(entry.task);
    }
    dispatch_next_notifications(next);
  }
};

objc3_service_status mark_group_cancel(TaskGroup *group,
                                       CancellationBatch &cancellations,
                                       bool automatic = false);

objc3_service_status cancel_group_siblings_locked(
    TaskGroup *group, CancellationBatch &cancellations,
    TaskGroup *failed_child = nullptr,
    objc3_task_t *failed_task = nullptr, bool automatic = false) {
  if (automatic) group->cancelled = true;
  else publish_explicit_cancellation_locked(group, cancellations.next);
  for (auto &entry : group->tasks)
    if (!entry.completed && entry.task != failed_task &&
        !(automatic && entry.scope_body)) {
      const auto status = cancellations.request(entry.task);
      if (status != OBJC3_SERVICE_OK) return status;
    }
  for (auto *child : group->children) {
    if (child == failed_child) continue;
    auto *retained = task_group_retain(child);
    if (!retained) return OBJC3_SERVICE_NOT_READY;
    const objc3_service_status status = mark_group_cancel(retained, cancellations,
                                                          automatic);
    task_group_release(retained);
    if (status != OBJC3_SERVICE_OK) return status;
  }
  return OBJC3_SERVICE_OK;
}

objc3_service_status mark_group_cancel(TaskGroup *group,
                                       CancellationBatch &cancellations,
                                       bool automatic) {
  std::lock_guard<std::mutex> lock(group->mutex);
  return cancel_group_siblings_locked(group, cancellations, nullptr, nullptr,
                                       automatic);
}

bool contains_task(TaskGroup *group, objc3_task_t *task) {
  std::lock_guard<std::mutex> lock(group->mutex);
  if (group->members.contains(task)) return true;
  for (auto *child : group->children)
    if (contains_task(child, task)) return true;
  return false;
}

bool all_tasks_complete_locked(const TaskGroup *group) {
  if (group->registrations_inflight || group->child_closures_inflight)
    return false;
  return group->completed_count == group->tasks.size();
}

enum class JoinState { Pending, Ready, Failed };

bool closed_tree_locked(const TaskGroup *group) {
  if (!group->closed || group->child_closures_inflight) return false;
  for (auto *child : group->children) {
    std::lock_guard<std::mutex> lock(child->mutex);
    if (!closed_tree_locked(child)) return false;
  }
  return true;
}

// A closed tree can still lose a member if observer registration fails.
// An in-flight snapshot is valid for this admission only. A stable snapshot
// remains reusable until the last overlapping suspension retires.
bool collect_join_members_locked(const TaskGroup *group, ObjC3JoinMembers &members) {
  bool stable = !group->registrations_inflight;
  for (const auto &entry : group->tasks)
    members.push_back(entry.task->await_target);
  for (auto *child : group->children) {
    std::lock_guard<std::mutex> lock(child->mutex);
    if (!collect_join_members_locked(child, members)) stable = false;
  }
  return stable;
}

std::shared_ptr<const ObjC3JoinMembers> join_members_locked(TaskGroup *group) {
  if (auto snapshot = group->join_members.lock()) return snapshot;
  auto snapshot = std::make_shared<ObjC3JoinMembers>();
  snapshot->reserve(group->tasks.size());
  if (collect_join_members_locked(group, *snapshot)) group->join_members = snapshot;
  return snapshot;
}

// Avoid taking every task lock on every notification while members are
// outstanding. Failed publication can leave a terminal task unpublished, so
// cleanup must still inspect the actual tasks in that case. Ordinary joins also
// check descendants when failure publication has been interrupted.
bool direct_completion_possible_locked(const TaskGroup *group) {
  if (!group->closed || group->registrations_inflight ||
      group->child_closures_inflight)
    return false;
  if (!group->failure_propagation_failed &&
      group->completed_count != group->tasks.size())
    return false;
  return true;
}

bool direct_members_quiescent_locked(const TaskGroup *group) {
  for (const auto &entry : group->tasks) {
    std::lock_guard<std::mutex> lock(entry.task->mutex);
    if (!entry.task->terminal || !entry.task->frame_destroyed ||
        entry.task->frame_destroying || entry.task->resume_active ||
        entry.task->callbacks_active || entry.task->continuation_owners_active)
      return false;
  }
  return true;
}

// Ordinary joins surface publication failures even while siblings are busy.
// Cleanup instead waits for every callback and frame before reporting failure.
// Once any publication fails, ordinary joins search their whole subtree for
// that failure. A failure in a different branch must not poison this join.
JoinState join_state_locked(TaskGroup *group, bool cleanup = false) {
  bool failed = group->failure_propagation_failed;
  if (failed && !cleanup) return JoinState::Failed;
  const auto can_stop_pending = [&] {
    return cleanup || !group->failure_publication->publication_failed.load(
                          std::memory_order_acquire);
  };
  bool pending = !direct_completion_possible_locked(group);
  if (pending && can_stop_pending()) return JoinState::Pending;

  // Children are append-only. Restart at the last blocker to avoid repeatedly
  // locking a growing prefix of finished siblings. Always wrap before declaring
  // readiness: even a terminal task can acquire a new completion callback.
  size_t index = group->join_cursor;
  for (size_t remaining = group->children.size(); remaining; --remaining) {
    auto *child = group->children[index];
    std::lock_guard<std::mutex> lock(child->mutex);
    switch (join_state_locked(child, cleanup)) {
    case JoinState::Failed:
      if (!cleanup) return JoinState::Failed;
      failed = true;
      break;
    case JoinState::Pending:
      group->join_cursor = index;
      if (can_stop_pending()) return JoinState::Pending;
      pending = true;
      break;
    case JoinState::Ready: break;
    }
    if (++index == group->children.size()) index = 0;
  }
  // Checking every direct task is only necessary once nested work settles.
  if (pending || !direct_members_quiescent_locked(group)) return JoinState::Pending;
  return failed ? JoinState::Failed : JoinState::Ready;
}

objc3_service_status no_completed_task_status_locked(const TaskGroup *group) {
  if (group->failure_propagation_failed) return OBJC3_SERVICE_NOT_READY;
  if (group->explicitly_cancelled) return OBJC3_SERVICE_CANCELLED;
  return group->closed && all_tasks_complete_locked(group)
             ? OBJC3_SERVICE_CLOSED : OBJC3_SERVICE_NOT_READY;
}

objc3_service_status completed_task_type_status(
    objc3_task_t *task, const objc3_async_result_type *expected_type) {
  if (!expected_type) return OBJC3_SERVICE_OK;
  const objc3_async_result_type *type = nullptr;
  if (objc3_task_get_result_type(task, &type) != OBJC3_SERVICE_OK ||
      !objc3_async_result_type_equal(type, expected_type))
    return OBJC3_SERVICE_TYPE_MISMATCH;
  return OBJC3_SERVICE_OK;
}

void take_next_notifications_locked(
    TaskGroup *group, std::list<TaskGroup::NextWaiter> &ready) {
  while (!group->next_waiters.empty()) {
    auto *entry = group->ready_head;
    auto &waiter = group->next_waiters.front();
    const auto *expected = waiter.typed ? &waiter.expected : nullptr;
    auto status = entry ? completed_task_type_status(entry->task, expected)
                        : no_completed_task_status_locked(group);
    if (!entry && status == OBJC3_SERVICE_NOT_READY &&
        !group->failure_propagation_failed)
      break;
    waiter.retirement->linked = false;
    objc3_task_t *result = nullptr;
    if (status == OBJC3_SERVICE_OK) {
      result = objc3_task_retain(entry->task);
      if (!result) status = OBJC3_SERVICE_NOT_READY;
    }
    waiter.claim = objc3_task_claim_await(waiter.continuation, status, result);
    if (waiter.claim.transferred_result)
      group->consume_locked();
    else
      waiter.untransferred_result = result;
    // Reuse registration nodes after reservation. Dispatch/release can invoke
    // arbitrary frame cleanup and must run after every group/link lock.
    ready.splice(ready.end(), group->next_waiters, group->next_waiters.begin());
  }
}

void dispatch_next_notifications(std::list<TaskGroup::NextWaiter> &ready) {
  for (auto &waiter : ready) {
    objc3_task_release(std::exchange(waiter.untransferred_result, nullptr));
    objc3_task_dispatch_await(waiter.claim);
    waiter.claim = {};
  }
}

void dispatch_join_notifications(std::list<TaskGroup::JoinWaiter> &waiters) {
  for (const auto &waiter : waiters) {
    if (!waiter.scope) {
      objc3_task_finish_await(waiter.continuation, waiter.status, waiter.cleanup_owner);
      continue;
    }
    auto *parent = waiter.owned_parent;
    objc3_task_retire_scope_dependencies(parent->await_target);
    bool forced;
    {
      std::lock_guard<std::mutex> lock(parent->mutex);
      forced = parent->group_scope_forced;
      // The notification owns the scope until after dispatch. Dropping this
      // association therefore cannot release group/task payloads under lock.
      parent->group_scope.reset();
      if (forced) {
        parent->awaiting = false;
        parent->await_status = nullptr;
        parent->await_result_task = nullptr;
        parent->await_cancellation_shielded = false;
      }
    }
    if (forced) {
      objc3_completion completion{};
      completion.struct_size = sizeof(completion);
      completion.version = OBJC3_SERVICE_ABI_VERSION;
      completion.kind = OBJC3_COMPLETION_CANCELLED;
      (void)objc3_task_complete(parent, &completion);
    } else {
      objc3_task_finish_await(waiter.continuation, waiter.status, waiter.scope);
    }
  }
  // Owned cleanup parent/group leases are released only after dispatch, with
  // every task/group/link/publication lock already dropped.
  waiters.clear();
}

std::shared_ptr<GroupParentLink> take_join_notifications(
    TaskGroup *group, std::list<TaskGroup::JoinWaiter> &waiters,
    std::list<TaskGroup::NextWaiter> &next) {
  std::lock_guard<std::mutex> lock(group->mutex);
  take_next_notifications_locked(group, next);
  if (!group->join_waiters.empty()) {
    const auto ordinary = group->join_waiters.size() > group->cleanup_waiters
                              ? join_state_locked(group) : JoinState::Pending;
    const auto cleanup = group->cleanup_waiters ? join_state_locked(group, true)
                                                : JoinState::Pending;
    if (ordinary != JoinState::Pending || cleanup != JoinState::Pending) {
      for (auto iterator = group->join_waiters.begin();
           iterator != group->join_waiters.end();) {
        auto current = iterator++;
        const auto state = current->cleanup ? cleanup : ordinary;
        if (state == JoinState::Pending) continue;
        if (current->cleanup) --group->cleanup_waiters;
        current->status = state == JoinState::Failed ? OBJC3_SERVICE_NOT_READY
                                                    : OBJC3_SERVICE_OK;
        if (current->retirement) current->retirement->linked = false;
        waiters.splice(waiters.end(), group->join_waiters, current);
      }
    }
  }
  group->changed.notify_all();
  return group->parent_link;
}

void notify_ancestors(std::shared_ptr<GroupParentLink> parent_link) {
  std::list<TaskGroup::JoinWaiter> waiters;
  std::list<TaskGroup::NextWaiter> next_waiters;
  while (parent_link) {
    waiters.clear();
    next_waiters.clear();
    std::shared_ptr<GroupParentLink> next;
    {
      // The link protects a raw ancestor through its destruction boundary.
      // No callbacks run under it, and no saturated reference count can lose
      // the final readiness notification.
      std::lock_guard<std::mutex> link_lock(parent_link->mutex);
      if (parent_link->group)
        next = take_join_notifications(parent_link->group, waiters, next_waiters);
    }
    dispatch_join_notifications(waiters);
    dispatch_next_notifications(next_waiters);
    parent_link = std::move(next);
  }
}

void notify_group_changed(TaskGroup *group) {
  std::list<TaskGroup::JoinWaiter> waiters;
  std::list<TaskGroup::NextWaiter> next;
  auto parent_link = take_join_notifications(group, waiters, next);
  dispatch_join_notifications(waiters);
  dispatch_next_notifications(next);
  notify_ancestors(std::move(parent_link));
}

void task_quiescent(void *opaque) {
  auto *link = static_cast<GroupParentLink *>(opaque);
  std::list<TaskGroup::JoinWaiter> waiters;
  std::list<TaskGroup::NextWaiter> next;
  std::shared_ptr<GroupParentLink> parent_link;
  {
    std::lock_guard<std::mutex> lock(link->mutex);
    if (link->group)
      parent_link = take_join_notifications(link->group, waiters, next);
  }
  dispatch_join_notifications(waiters);
  dispatch_next_notifications(next);
  notify_ancestors(std::move(parent_link));
}

objc3_service_status take_completed_locked(
    TaskGroup *group, const objc3_async_result_type *expected_type,
    objc3_task_t **out_task, bool *available = nullptr) {
  auto *next = group->ready_head;
  if (available) *available = next != nullptr;
  if (!next) return no_completed_task_status_locked(group);
  const auto status = completed_task_type_status(next->task, expected_type);
  if (status != OBJC3_SERVICE_OK) return status;
  *out_task = objc3_task_retain(next->task);
  if (!*out_task) return OBJC3_SERVICE_NOT_READY;
  group->consume_locked();
  return OBJC3_SERVICE_OK;
}

void task_completed(void *opaque, const objc3_completion *completion) {
  auto *observer = static_cast<ObserverContext *>(opaque);
  TaskGroup *group = observer->group;
  objc3_task_t *task = observer->task;
  bool propagate_failure = false;
  bool publish_completion = false;
  objc3_service_status propagation_status = OBJC3_SERVICE_OK;
  AncestorLeases ancestors;
  std::list<TaskGroup::NextWaiter> next_waiters;
  // Destroy after failure_order: cancellation flags publish under its lock,
  // while dispatch and any synchronous completion callbacks run without it.
  CancellationBatch cancellations;
  const bool is_failure = completion->kind == OBJC3_COMPLETION_ERROR;
  if (is_failure)
    propagation_status = snapshot_failure_ancestors(group, ancestors);
  std::unique_lock<std::mutex> failure_order(
      group->failure_publication->mutex, std::defer_lock);
  if (is_failure) failure_order.lock();
  {
    std::lock_guard<std::mutex> lock(group->mutex);
    auto found = group->find_member_locked(task);
    if (found != group->tasks.end() && !found->completed) {
      found->scope_dependency.reset();
      found->failed = completion->kind == OBJC3_COMPLETION_ERROR;
      publish_completion = !group->failure_propagation_failed &&
                           propagation_status == OBJC3_SERVICE_OK;
      if (found->failed && publish_completion) {
        if (!group->first_failure_seen) {
          group->first_failure_seen = true;
          group->first_failure = objc3_error_retain(completion->error);
          propagation_status = cancel_group_siblings_locked(
              group, cancellations, nullptr, task, true);
        }
        propagate_failure = propagation_status == OBJC3_SERVICE_OK;
      }
    }
  }
  if (propagate_failure && propagation_status == OBJC3_SERVICE_OK) {
#if defined(OBJC3_RUNTIME_SERVICE_TESTING)
    if (const auto hook = failure_propagation_test_hook.load(
            std::memory_order_acquire))
      hook(failure_propagation_test_context.load(std::memory_order_acquire));
#endif
    for (size_t index = 0; index < ancestors.groups.size(); ++index) {
      TaskGroup *parent = ancestors.groups[index];
      TaskGroup *failed_child = index == 0 ? group : ancestors.groups[index - 1];
      {
        std::lock_guard<std::mutex> lock(parent->mutex);
        // Check the failure state even if a prior child already set the
        // first-failure bit. A later child must not publish through a failed
        // ancestor whose earlier propagation could not be completed.
        if (parent->failure_propagation_failed) {
          propagation_status = OBJC3_SERVICE_NOT_READY;
        } else if (!parent->first_failure_seen) {
          parent->first_failure_seen = true;
          parent->first_failure = objc3_error_retain(completion->error);
          propagation_status = cancel_group_siblings_locked(
              parent, cancellations, failed_child, nullptr, true);
        }
      }
      parent->changed.notify_all();
      if (propagation_status != OBJC3_SERVICE_OK) {
        std::lock_guard<std::mutex> lock(parent->mutex);
        parent->mark_publication_failure_locked();
        break;
      }
    }
  }
  if (propagation_status != OBJC3_SERVICE_OK) {
    std::lock_guard<std::mutex> lock(group->mutex);
    group->mark_publication_failure_locked();
    publish_completion = false;
  }
  // Publish the child failure only after ancestor sibling cancellation. A
  // concurrent consumer may poll without waiting for the condition variable.
  if (publish_completion) {
    std::lock_guard<std::mutex> lock(group->mutex);
    auto found = group->find_member_locked(task);
    if (found != group->tasks.end() && !found->completed) {
      group->publish_locked(*found);
    }
    // Existing async consumers reserve under the same lock that publishes
    // completion, so a concurrent poll cannot overtake registered waiters.
    take_next_notifications_locked(group, next_waiters);
  }
  if (failure_order.owns_lock()) failure_order.unlock();
  dispatch_next_notifications(next_waiters);
  notify_group_changed(group);
  delete observer;
  task_group_release(group);
}

} // namespace

TaskGroup *task_group_retain(TaskGroup *group) {
  return retain_if_alive(group);
}

#if defined(OBJC3_RUNTIME_SERVICE_TESTING)
void task_group_test_before_observers(void (*hook)(void *), void *context) {
  before_observers = hook;
  before_observers_context = context;
}

void task_group_test_set_failure_propagation_hook(
    TaskGroupFailurePropagationHook hook, void *context) {
  failure_propagation_test_context.store(context, std::memory_order_release);
  failure_propagation_test_hook.store(hook, std::memory_order_release);
}

objc3_service_status task_group_test_set_references(TaskGroup *group,
                                                    uint32_t references) {
  if (!group || references == 0) return OBJC3_SERVICE_INVALID_ARGUMENT;
  std::lock_guard<std::mutex> lock(group->lifetime_mutex);
  group->references.store(references, std::memory_order_release);
  return OBJC3_SERVICE_OK;
}
#endif

void task_group_release(TaskGroup *group) {
  if (!group) return;
  bool destroy = false;
  {
    std::lock_guard<std::mutex> lock(group->lifetime_mutex);
    destroy = group->references.fetch_sub(1, std::memory_order_acq_rel) == 1;
  }
  if (!destroy) return;
  // A parent owns its child records. Releasing that association from the
  // destructor appends final references here instead of nesting delete calls.
  static thread_local TaskGroup *pending = nullptr;
  static thread_local bool draining = false;
  group->reclaim_next = pending;
  pending = group;
  if (draining) return;
  draining = true;
  while (pending) {
    TaskGroup *current = pending;
    pending = current->reclaim_next;
    current->reclaim_next = nullptr;
    delete current;
  }
  draining = false;
}

objc3_service_status task_group_create(TaskGroup *parent, TaskGroup **out_group) {
  if (!out_group) return OBJC3_SERVICE_INVALID_ARGUMENT;
  *out_group = nullptr;
  // Depth is immutable after admission. Reject before allocating or changing
  // the parent's child list; every recursive live-tree operation is bounded.
  if (parent && parent->depth >= OBJC3_TASK_GROUP_MAX_DEPTH)
    return OBJC3_SERVICE_INVALID_ARGUMENT;
  TaskGroup *group = nullptr;
  try { group = new (std::nothrow) TaskGroup; }
  catch (...) { return OBJC3_SERVICE_OUT_OF_MEMORY; }
  if (!group) return OBJC3_SERVICE_OUT_OF_MEMORY;
  bool cancelled = false, explicitly_cancelled = false;
  if (parent) {
    std::lock_guard<std::mutex> lock(parent->mutex);
    if (parent->closed) { delete group; return OBJC3_SERVICE_CLOSED; }
    group->depth = parent->depth + 1;
    if (!task_group_retain(group)) {
      delete group;
      return OBJC3_SERVICE_NOT_READY;
    }
    try { parent->children.push_back(group); }
    catch (...) {
      task_group_release(group); // release the unlinked parent association
      task_group_release(group); // release the new group's initial owner
      return OBJC3_SERVICE_OUT_OF_MEMORY;
    }
    group->failure_publication = parent->failure_publication;
    group->parent_link = parent->self_link;
    group->scope_target = parent->scope_target;
    cancelled = parent->cancelled;
    explicitly_cancelled = parent->explicitly_cancelled;
  }
  *out_group = group;
  if (cancelled) {
    CancellationBatch cancellations;
    (void)mark_group_cancel(group, cancellations, !explicitly_cancelled);
  }
  return OBJC3_SERVICE_OK;
}

objc3_service_status task_group_add_task(TaskGroup *group, objc3_task_t *task,
                                        bool scope_body) {
  if (!group || !task) return OBJC3_SERVICE_INVALID_ARGUMENT;
  // A compiler scope admits only its structured descendants, including
  // through nested groups or released intermediate task handles.
  if (group->scope_target) {
    bool child = false;
    for (auto target = task->await_target->structured_parent; target;
         target = target->structured_parent)
      if (target == group->scope_target) { child = true; break; }
    if (!child) return OBJC3_SERVICE_INVALID_ARGUMENT;
  }
  // Registering an already-terminal task invokes its observer synchronously.
  // That observer can dispatch user cleanup which drops the caller's last
  // group owner before registration bookkeeping below has finished.
  GroupOperationLease operation(group);
  if (!operation.group) return OBJC3_SERVICE_NOT_READY;
  auto *observer = new (std::nothrow) ObserverContext{group, task};
  if (!observer) return OBJC3_SERVICE_OUT_OF_MEMORY;
  std::shared_ptr<ObjC3TaskQuiescenceObserver> quiescence;
  try {
    quiescence = std::make_shared<ObjC3TaskQuiescenceObserver>();
    quiescence->notify = task_quiescent;
    quiescence->context = group->self_link;
  } catch (...) {
    delete observer;
    return OBJC3_SERVICE_OUT_OF_MEMORY;
  }
  if (!objc3_task_retain(task)) {
    delete observer;
    return OBJC3_SERVICE_NOT_READY;
  }
  if (!task_group_retain(group)) {
    objc3_task_release(task);
    delete observer;
    return OBJC3_SERVICE_NOT_READY;
  }
  bool cancelled = false;
  objc3_service_status insertion = OBJC3_SERVICE_OK;
  {
    std::lock_guard<std::mutex> lock(group->mutex);
    if (group->closed) insertion = OBJC3_SERVICE_CLOSED;
    else if (group->members.contains(task))
      insertion = OBJC3_SERVICE_INVALID_ARGUMENT;
    else {
      try {
        std::list<TaskGroup::TaskEntry> pending;
        auto &entry = pending.emplace_back();
        entry.task = task;
        entry.scope_body = scope_body;
        group->members.emplace(task, pending.begin());
        // Every member must finish before the scope's finalizer. Publish that
        // obligation with membership, so finalization needs no graph allocation
        // and cannot introduce a cycle after installing its cleanup waiter.
        if (group->scope_target)
          insertion = objc3_task_register_scope_dependency(group->scope_target,
              task->await_target, entry.scope_dependency);
        if (insertion == OBJC3_SERVICE_OK) {
          group->tasks.splice(group->tasks.end(), pending);
          ++group->registrations_inflight;
          cancelled = group->cancelled && (!scope_body || group->explicitly_cancelled);
        } else {
          group->members.erase(task);
        }
      } catch (...) {
        group->members.erase(task);
        insertion = OBJC3_SERVICE_OUT_OF_MEMORY;
      }
    }
  }
  if (insertion != OBJC3_SERVICE_OK) {
    objc3_task_release(task);
    task_group_release(group);
    delete observer;
    return insertion;
  }
#if defined(OBJC3_RUNTIME_SERVICE_TESTING)
  // Membership is visible, but the observer is still provisional. Run
  // outside both locks so a concurrent join can inspect the closed tree.
  if (auto hook = std::exchange(before_observers, nullptr))
    hook(std::exchange(before_observers_context, nullptr));
#endif
  if (cancelled) objc3_task_request_cancel(task);
  const objc3_service_status status =
      objc3_task_add_group_observers(task, task_completed, observer,
                                     std::move(quiescence));
  if (status != OBJC3_SERVICE_OK) {
    objc3_task_t *removed_task = nullptr;
    {
      std::lock_guard<std::mutex> lock(group->mutex);
      auto found = group->find_member_locked(task);
      if (found != group->tasks.end()) {
        removed_task = found->task;
        group->members.erase(task);
        if (group->next_cancellation == found)
          ++*group->next_cancellation;
        group->tasks.erase(found);
      }
      --group->registrations_inflight;
    }
    notify_group_changed(group);
    if (removed_task) objc3_task_release(removed_task);
    delete observer;
    task_group_release(group);
    return status;
  }
  bool cancel_after_registration = false;
  {
    std::lock_guard<std::mutex> lock(group->mutex);
    --group->registrations_inflight;
    auto found = group->find_member_locked(task);
    if (group->cancelled && found != group->tasks.end() && !found->completed &&
        (!found->scope_body || group->explicitly_cancelled))
      cancel_after_registration = true;
  }
  if (cancel_after_registration) objc3_task_request_cancel(task);
  notify_group_changed(group);
  return OBJC3_SERVICE_OK;
}

objc3_service_status task_group_close(TaskGroup *group) {
  if (!group) return OBJC3_SERVICE_INVALID_ARGUMENT;
  GroupOperationLease operation(group);
  if (!operation.group) return OBJC3_SERVICE_NOT_READY;
  std::unique_lock<std::mutex> lock(group->mutex);
  group->closed = true;
  size_t index = 0;
  while (index < group->children.size()) {
    auto *child = task_group_retain(group->children[index++]);
    if (!child) return OBJC3_SERVICE_NOT_READY;
    ++group->child_closures_inflight;
    lock.unlock();
    const auto status = task_group_close(child);
    task_group_release(child);
    lock.lock();
    --group->child_closures_inflight;
    group->changed.notify_all();
    if (status != OBJC3_SERVICE_OK) return status;
  }
  lock.unlock();
  notify_group_changed(group);
  return OBJC3_SERVICE_OK;
}

objc3_service_status task_group_cancel(TaskGroup *group) {
  if (!group) return OBJC3_SERVICE_INVALID_ARGUMENT;
  CancellationBatch cancellations;
  return mark_group_cancel(group, cancellations);
}

objc3_service_status task_group_next_completed(TaskGroup *group,
                                               objc3_task_t **out_task) {
  if (!group || !out_task) return OBJC3_SERVICE_INVALID_ARGUMENT;
  *out_task = nullptr;
  GroupOperationLease operation(group);
  if (!operation.group) return OBJC3_SERVICE_NOT_READY;
  objc3_task_t *current = objc3_task_current_callback();
  if (current && contains_task(group, current)) {
    std::lock_guard<std::mutex> lock(group->mutex);
    if (!group->ready_head)
      return group->explicitly_cancelled ? OBJC3_SERVICE_CANCELLED
                                         : OBJC3_SERVICE_NOT_READY;
  }
  std::unique_lock<std::mutex> lock(group->mutex);
  for (;;) {
    bool available = false;
    const auto result =
        take_completed_locked(group, nullptr, out_task, &available);
    if (result != OBJC3_SERVICE_NOT_READY || available || group->failure_propagation_failed)
      return result;
    if (executor_current_identity() != 0) return OBJC3_SERVICE_NOT_READY;
    group->changed.wait(lock, [group] {
      if (group->failure_propagation_failed || group->explicitly_cancelled) return true;
      if (group->closed && all_tasks_complete_locked(group)) return true;
      return group->ready_head != nullptr;
    });
  }
}

objc3_service_status task_group_try_next_completed(
    TaskGroup *group, objc3_task_t **out_task,
    const objc3_async_result_type *expected_type) {
  if (!out_task) return OBJC3_SERVICE_INVALID_ARGUMENT;
  *out_task = nullptr;
  if (!group) return OBJC3_SERVICE_INVALID_ARGUMENT;
  if (expected_type) {
    const auto status = objc3_async_result_type_validate(expected_type);
    if (status != OBJC3_SERVICE_OK) return status;
  }
  std::lock_guard<std::mutex> lock(group->mutex);
  return take_completed_locked(group, expected_type, out_task);
}

objc3_service_status task_group_join(TaskGroup *group) {
  if (!group) return OBJC3_SERVICE_INVALID_ARGUMENT;
  // Completion observers own their association only through publication,
  // whereas join also waits for native frame and callback cleanup. Keep the
  // group record alive throughout that longer quiescence operation.
  GroupOperationLease operation(group);
  if (!operation.group) return OBJC3_SERVICE_NOT_READY;
  objc3_task_t *current = objc3_task_current_callback();
  if (current && contains_task(group, current)) return OBJC3_SERVICE_NOT_READY;

  std::vector<objc3_task_t *> tasks;
  std::vector<TaskGroup *> children;
  objc3_service_status capture_status = OBJC3_SERVICE_OK;
  {
    std::unique_lock<std::mutex> lock(group->mutex);
    if (!group->closed) return OBJC3_SERVICE_NOT_READY;
    if (group->failure_propagation_failed) return OBJC3_SERVICE_NOT_READY;
    if ((group->registrations_inflight != 0 || group->child_closures_inflight != 0) &&
        executor_current_identity() != 0)
      return OBJC3_SERVICE_NOT_READY;
    group->changed.wait(lock, [group] {
      return group->registrations_inflight == 0 &&
             group->child_closures_inflight == 0;
    });
    if (group->failure_propagation_failed) return OBJC3_SERVICE_NOT_READY;
    try {
      tasks.reserve(group->tasks.size());
      children.reserve(group->children.size());
    } catch (...) {
      capture_status = OBJC3_SERVICE_OUT_OF_MEMORY;
    }
    if (capture_status == OBJC3_SERVICE_OK) {
      for (const auto &entry : group->tasks) {
        auto *task = objc3_task_retain(entry.task);
        if (!task) {
          capture_status = OBJC3_SERVICE_NOT_READY;
          break;
        }
        try { tasks.push_back(task); }
        catch (...) {
          objc3_task_release(task);
          capture_status = OBJC3_SERVICE_OUT_OF_MEMORY;
          break;
        }
      }
    }
    if (capture_status == OBJC3_SERVICE_OK) {
      for (auto *owned_child : group->children) {
        auto *child = task_group_retain(owned_child);
        if (!child) {
          capture_status = OBJC3_SERVICE_NOT_READY;
          break;
        }
        try { children.push_back(child); }
        catch (...) {
          task_group_release(child);
          capture_status = OBJC3_SERVICE_OUT_OF_MEMORY;
          break;
        }
      }
    }
    if (capture_status != OBJC3_SERVICE_OK) lock.unlock();
  }
  if (capture_status != OBJC3_SERVICE_OK) {
    for (auto *task : tasks) objc3_task_release(task);
    for (auto *child : children) task_group_release(child);
    return capture_status;
  }

  objc3_service_status status = OBJC3_SERVICE_OK;
  size_t child_index = 0;
  for (; child_index < children.size(); ++child_index) {
    status = task_group_join(children[child_index]);
    task_group_release(children[child_index]);
    if (status != OBJC3_SERVICE_OK) { ++child_index; break; }
  }
  for (; child_index < children.size(); ++child_index)
    task_group_release(children[child_index]);
  if (status == OBJC3_SERVICE_OK) {
    for (auto *task : tasks) {
      status = objc3_task_wait_quiescent(task);
      if (status != OBJC3_SERVICE_OK) break;
    }
  }
  for (auto *task : tasks) objc3_task_release(task);
  if (status == OBJC3_SERVICE_OK) {
    std::lock_guard<std::mutex> lock(group->mutex);
    if (group->failure_propagation_failed)
      status = OBJC3_SERVICE_NOT_READY;
  }
  return status;
}

namespace {
objc3_service_status await_group(TaskGroup *group, objc3_task_t *parent,
                                 objc3_service_status *out_status, bool cleanup) {
  if (!group || !parent || !out_status || objc3_task_current_callback() != parent)
    return OBJC3_SERVICE_INVALID_ARGUMENT;
  using Registration = GroupAwaitRegistration<TaskGroup::JoinWaiter>;
  std::list<TaskGroup::JoinWaiter> registration;
  try {
    registration.emplace_back();
    if (!cleanup)
      registration.front().retirement = std::make_shared<Registration>(
          group, &TaskGroup::join_waiters, registration.begin());
  } catch (...) { return OBJC3_SERVICE_OUT_OF_MEMORY; }
  auto &waiter = registration.front();
  waiter.cleanup = cleanup;
  if (cleanup) {
    if (!objc3_task_cleanup_retain(parent)) return OBJC3_SERVICE_NOT_READY;
    waiter.owned_parent = parent;
    auto *retained = task_group_retain(group);
    if (!retained) return OBJC3_SERVICE_NOT_READY;
    try {
      // shared_ptr invokes this deleter even if allocating its control block
      // fails. All ownership acquisition precedes suspension publication.
      waiter.cleanup_owner = std::shared_ptr<void>(retained, [](void *opaque) {
        task_group_release(static_cast<TaskGroup *>(opaque));
      });
    } catch (...) { return OBJC3_SERVICE_OUT_OF_MEMORY; }
  }
  bool notify = false;
  {
    std::lock_guard<std::mutex> lock(group->mutex);
    // Closing fixes membership before checking for a cyclic dependency. A
    // concurrent recursive close is safe: child locks serialize membership.
    if (!closed_tree_locked(group)) return OBJC3_SERVICE_NOT_READY;
    if (group->members.contains(parent)) return OBJC3_SERVICE_INVALID_ARGUMENT;
    for (auto *child : group->children)
      if (contains_task(child, parent)) return OBJC3_SERVICE_INVALID_ARGUMENT;
    const auto state = join_state_locked(group, cleanup);
    if (state == JoinState::Failed) waiter.status = OBJC3_SERVICE_NOT_READY;
    std::shared_ptr<ObjC3TaskAwaitEdges> edges;
    if (state == JoinState::Pending && (cleanup || !objc3_task_is_cancel_requested(parent))) {
      try {
        edges = std::make_shared<ObjC3TaskAwaitEdges>();
        edges->members = join_members_locked(group);
      } catch (...) {
        return OBJC3_SERVICE_OUT_OF_MEMORY;
      }
    }
    // Nodes, optional ownership and control blocks already exist. Splice and
    // prepare publish exactly one suspension owner without fallible work after.
    const auto status = objc3_task_prepare_await(
        parent, waiter.continuation, out_status, nullptr, cleanup,
        {waiter.retirement, Registration::unlink}, std::move(edges));
    if (status != OBJC3_SERVICE_OK) return status;
    // Check after publishing suspension so cancellation either sees this
    // waiter or is already visible to the registering task.
    notify = (!cleanup && objc3_task_is_cancel_requested(parent)) ||
             state != JoinState::Pending;
    if (!notify) {
      if (waiter.retirement) waiter.retirement->linked = true;
      if (cleanup) ++group->cleanup_waiters;
      group->join_waiters.splice(group->join_waiters.end(), registration);
    }
  }
  // Even an empty or previously joined group queues the continuation. Native
  // resumes remain serialized and keep the caller's selected destination.
  if (notify) dispatch_join_notifications(registration);
  return OBJC3_SERVICE_OK;
}
} // namespace

bool task_group_contains_target(
    TaskGroup *group, const std::shared_ptr<objc3_task::AwaitTarget> &target) {
  if (!group || !target) return false;
  std::lock_guard<std::mutex> lock(group->mutex);
  for (const auto &entry : group->tasks)
    if (entry.task->await_target == target) return true;
  for (auto *child : group->children)
    if (task_group_contains_target(child, target)) return true;
  return false;
}

objc3_service_status task_group_await(TaskGroup *group, objc3_task_t *parent,
                                      objc3_service_status *out_status) {
  return await_group(group, parent, out_status, false);
}

objc3_service_status task_group_checked_join_result(TaskGroup *group,
                                                    objc3_error_t **out_error) {
  std::lock_guard<std::mutex> lock(group->mutex);
  *out_error = group->first_failure;
  if (group->first_failure_seen && !*out_error)
    return OBJC3_SERVICE_OUT_OF_MEMORY;
  if (!*out_error && group->explicitly_cancelled)
    return OBJC3_SERVICE_CANCELLED;
  return OBJC3_SERVICE_OK;
}

objc3_service_status task_group_await_cleanup(TaskGroup *group,
                                              objc3_task_t *parent,
                                              objc3_service_status *out_status) {
  return await_group(group, parent, out_status, true);
}

namespace {
// The scope retains the root, which owns every descendant. Once a node is
// closed its child vector cannot grow, so no auxiliary ownership/snapshot
// allocation is needed while recursively closing or cancelling the tree.
void close_scope_tree(TaskGroup *group) {
  std::unique_lock<std::mutex> lock(group->mutex);
  group->closed = true;
  for (size_t index = 0; index != group->children.size(); ++index) {
    auto *child = group->children[index];
    ++group->child_closures_inflight;
    lock.unlock();
    close_scope_tree(child);
    lock.lock();
    --group->child_closures_inflight;
  }
  lock.unlock();
  notify_group_changed(group);
}

void cancel_scope_tree(TaskGroup *group) {
  std::list<TaskGroup::NextWaiter> ready;
  {
    std::lock_guard<std::mutex> lock(group->mutex);
    publish_explicit_cancellation_locked(group, ready);
    if (!group->next_cancellation)
      group->next_cancellation = group->tasks.begin();
  }
  for (;;) {
    objc3_task_t *task = nullptr;
    {
      std::lock_guard<std::mutex> lock(group->mutex);
      auto &cursor = *group->next_cancellation;
      while (cursor != group->tasks.end()) {
        auto &entry = *cursor++;
        if (entry.completed) continue;
        if (!objc3_task_internal_retain(entry.task)) std::terminate();
        task = entry.task;
        break;
      }
    }
    if (!task) break;
    // Cancellation and arbitrary frame destruction run outside group locks.
    objc3_task_request_cancel(task);
    objc3_task_internal_release(task);
  }
  size_t index = 0;
  for (;;) {
    TaskGroup *child;
    {
      std::lock_guard<std::mutex> lock(group->mutex);
      if (index == group->children.size()) break;
      child = group->children[index++];
    }
    cancel_scope_tree(child);
  }
  dispatch_next_notifications(ready);
}

void register_scope_join(const std::shared_ptr<ObjC3TaskGroupScope> &scope,
                         objc3_task_t *parent) {
  auto &waiter = scope->reservation.front();
  waiter.cleanup = true;
  if (!objc3_task_cleanup_retain(parent)) std::terminate();
  waiter.owned_parent = parent;
  waiter.scope = scope;
  waiter.continuation = {parent->await_target, UINT64_MAX};
  std::list<TaskGroup::JoinWaiter> ready;
  {
    std::lock_guard<std::mutex> lock(scope->group->mutex);
    const auto state = join_state_locked(scope->group, true);
    if (state == JoinState::Pending) {
      ++scope->group->cleanup_waiters;
      scope->group->join_waiters.splice(scope->group->join_waiters.end(),
                                        scope->reservation);
    } else {
      waiter.status = state == JoinState::Failed ? OBJC3_SERVICE_NOT_READY
                                                : OBJC3_SERVICE_OK;
      ready.splice(ready.end(), scope->reservation);
    }
  }
  dispatch_join_notifications(ready);
}

void prepare_scope_join_locked(objc3_task_t *parent,
                                objc3_service_status *out_status) {
  parent->group_scope_joining = true;
  parent->await_generation = UINT64_MAX;
  parent->awaiting = true;
  parent->await_status = out_status;
  parent->await_result_task = nullptr;
  parent->await_cancellation_shielded = true;
  parent->resume_requested = false;
}
} // namespace

objc3_service_status task_group_scope_enter(objc3_task_t *parent) {
  if (!parent || objc3_task_current_callback() != parent)
    return OBJC3_SERVICE_INVALID_ARGUMENT;
  {
    std::lock_guard<std::mutex> lock(parent->mutex);
    if (parent->terminal || parent->completion_claimed)
      return OBJC3_SERVICE_ALREADY_COMPLETED;
    if (!parent->resume_active || parent->awaiting || parent->resume_requested ||
        parent->group_scope_entered || !parent->frame || !parent->destroy ||
        !parent->await_target || parent->await_generation == UINT64_MAX)
      return OBJC3_SERVICE_INVALID_ARGUMENT;
  }
  std::shared_ptr<ObjC3TaskGroupScope> scope;
  try { scope = std::make_shared<ObjC3TaskGroupScope>(); }
  catch (...) { return OBJC3_SERVICE_OUT_OF_MEMORY; }
  auto status = task_group_create(nullptr, &scope->group);
  if (status != OBJC3_SERVICE_OK) return status;
  scope->group->scope_target = parent->await_target;
  {
    std::lock_guard<std::mutex> lock(parent->mutex);
    if (parent->terminal || parent->completion_claimed)
      return OBJC3_SERVICE_ALREADY_COMPLETED;
    parent->group_scope_entered = true;
    parent->group_scope_owner = scope;
    parent->group_scope = std::move(scope);
  }
  return OBJC3_SERVICE_OK;
}

TaskGroup *task_group_scope_current(objc3_task_t *parent) {
  if (!parent || objc3_task_current_callback() != parent) return nullptr;
  std::lock_guard<std::mutex> lock(parent->mutex);
  return parent->group_scope ? parent->group_scope->group : nullptr;
}

objc3_service_status task_group_scope_finish(objc3_task_t *parent, bool cancel,
                                             objc3_service_status *out_status) {
  if (!parent || !out_status || objc3_task_current_callback() != parent)
    return OBJC3_SERVICE_INVALID_ARGUMENT;
  std::shared_ptr<ObjC3TaskGroupScope> scope;
  {
    std::lock_guard<std::mutex> lock(parent->mutex);
    if (parent->terminal || parent->completion_claimed)
      return OBJC3_SERVICE_ALREADY_COMPLETED;
    if (!parent->resume_active || parent->awaiting || parent->resume_requested ||
        !parent->group_scope || parent->group_scope_joining)
      return OBJC3_SERVICE_INVALID_ARGUMENT;
    scope = parent->group_scope;
    prepare_scope_join_locked(parent, out_status);
  }
  close_scope_tree(scope->group);
  if (cancel || objc3_task_is_cancel_requested(parent))
    cancel_scope_tree(scope->group);
  register_scope_join(scope, parent);
  return OBJC3_SERVICE_OK;
}

bool task_group_scope_abort(objc3_task_t *parent) noexcept {
  std::shared_ptr<ObjC3TaskGroupScope> scope;
  ObjC3TaskAwaitRetirement interrupted;
  bool arm;
  bool earlier_cleanup = false;
  {
    std::lock_guard<std::mutex> lock(parent->mutex);
    if (!parent->group_scope) return false;
    if (parent->group_scope_forced) return true;
    scope = parent->group_scope;
    earlier_cleanup = parent->awaiting && parent->await_cancellation_shielded &&
                      !parent->group_scope_joining;
    if (earlier_cleanup) {
      // Do not replace a cleanup dependency installed by the body. Its
      // selected notification retries forced scope finalization afterwards.
      parent->cancel_after_cleanup = true;
      arm = false;
    } else {
      parent->group_scope_forced = true;
      arm = !parent->group_scope_joining;
      if (arm) {
        interrupted = std::exchange(parent->await_retirement, {});
        objc3_task_retire_await_edges_locked(parent);
        prepare_scope_join_locked(parent, nullptr);
      }
    }
  }
  interrupted.retire();
  objc3_task_request_cancel(parent);
  if (earlier_cleanup) return true;
  close_scope_tree(scope->group);
  cancel_scope_tree(scope->group);
  if (arm) register_scope_join(scope, parent);
  return true;
}

objc3_service_status task_group_await_next(
    TaskGroup *group, objc3_task_t *parent,
    const objc3_async_result_type *expected_type,
    objc3_service_status *out_status, objc3_task_t **out_task) {
  if (!group || !parent || !out_status || !out_task || *out_task ||
      objc3_task_current_callback() != parent)
    return OBJC3_SERVICE_INVALID_ARGUMENT;
  if (expected_type) {
    const auto status = objc3_async_result_type_validate(expected_type);
    if (status != OBJC3_SERVICE_OK) return status;
  }
  using Registration = GroupAwaitRegistration<TaskGroup::NextWaiter>;
  std::list<TaskGroup::NextWaiter> registration;
  try {
    registration.emplace_back();
    registration.front().retirement = std::make_shared<Registration>(
        group, &TaskGroup::next_waiters, registration.begin());
    if (expected_type) {
      auto &waiter = registration.front();
      waiter.expected = *expected_type;
      waiter.identity.assign(expected_type->identity, expected_type->identity_size);
      waiter.expected.identity = waiter.identity.c_str();
      waiter.typed = true;
    }
  } catch (...) {
    return OBJC3_SERVICE_OUT_OF_MEMORY;
  }
  std::list<TaskGroup::NextWaiter> ready;
  {
    std::lock_guard<std::mutex> lock(group->mutex);
    if (!closed_tree_locked(group)) return OBJC3_SERVICE_NOT_READY;
    if (group->members.contains(parent)) return OBJC3_SERVICE_INVALID_ARGUMENT;
    for (auto *child : group->children)
      if (contains_task(child, parent)) return OBJC3_SERVICE_INVALID_ARGUMENT;
    auto &waiter = registration.front();
    const auto status = objc3_task_prepare_await(
        parent, waiter.continuation, out_status, out_task, false,
        {waiter.retirement, Registration::unlink});
    if (status != OBJC3_SERVICE_OK) return status;
    // All descriptor/node allocation precedes suspension publication. Splice
    // and reservation cannot fail after the caller's output slots become live.
    if (objc3_task_is_cancel_requested(parent)) {
      waiter.claim = objc3_task_claim_await(waiter.continuation, OBJC3_SERVICE_CANCELLED);
      ready.splice(ready.end(), registration);
    } else {
      waiter.retirement->linked = true;
      group->next_waiters.splice(group->next_waiters.end(), registration);
      take_next_notifications_locked(group, ready);
    }
  }
  dispatch_next_notifications(ready);
  return OBJC3_SERVICE_OK;
}

} // namespace objc3::services
