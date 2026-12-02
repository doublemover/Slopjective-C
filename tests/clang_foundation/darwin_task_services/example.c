#include <objc3_runtime_services.h>
#include <stdio.h>
#include <stdlib.h>

struct observation {
  objc3_executor_t *executor;
  objc3_task_t *dependency;
  int resumes;
  int in_resume;
  int completions;
  int destructions;
  objc3_completion_kind kind;
};

static void require(int condition) {
  if (!condition)
    abort();
}

static void resume(objc3_task_t *task, void *frame) {
  struct observation *entry = frame;
  require(objc3_executor_is_current(entry->executor));
  require(!entry->in_resume && !entry->completions && !entry->destructions);
  entry->in_resume = 1;
  ++entry->resumes;
  const int cancelled = objc3_task_is_cancel_requested(task);
  require(cancelled == objc3_task_current_cancel_requested());
  if (entry->dependency && entry->resumes == 1) {
    require(!cancelled);
    require(objc3_task_await(task, entry->dependency) == OBJC3_SERVICE_OK);
  } else {
    const objc3_completion outcome = {
        .struct_size = sizeof(outcome), .version = OBJC3_SERVICE_ABI_VERSION,
        .kind = cancelled ? OBJC3_COMPLETION_CANCELLED : OBJC3_COMPLETION_SUCCESS,
    };
    require(objc3_task_complete(task, &outcome) == OBJC3_SERVICE_OK);
    require(!entry->destructions);
  }
  entry->in_resume = 0;
}

static void completion(void *context, const objc3_completion *outcome) {
  struct observation *entry = context;
  require(!entry->completions && !entry->destructions);
  ++entry->completions;
  entry->kind = outcome->kind;
}

static void destroy(void *frame) {
  struct observation *entry = frame;
  require(!entry->in_resume && entry->completions == 1 && !entry->destructions);
  ++entry->destructions;
}

static objc3_task_t *start(struct observation *entry) {
  objc3_task_t *task = NULL;
  const objc3_task_start_options options = {
      .struct_size = sizeof(options), .version = OBJC3_SERVICE_ABI_VERSION,
      .executor = entry->executor, .frame = entry, .resume = resume,
      .destroy = destroy, .completion = completion, .completion_context = entry,
  };
  require(objc3_task_start(&options, &task) == OBJC3_SERVICE_OK && task);
  require(!entry->resumes && !entry->completions && !entry->destructions);
  return task;
}

static void pump(objc3_executor_t *executor, uint32_t expected) {
  uint32_t executed = 0;
  require(objc3_executor_pump(executor, expected + 1, &executed) == OBJC3_SERVICE_OK);
  require(executed == expected);
}

static void finished(const struct observation *entry, objc3_task_t *task,
                     int resumes, objc3_completion_kind kind) {
  objc3_completion outcome = {0};
  require(objc3_task_get_completion(task, &outcome) == OBJC3_SERVICE_OK);
  require(outcome.kind == kind && outcome.version == OBJC3_SERVICE_ABI_VERSION);
  require(entry->resumes == resumes && entry->completions == 1 && entry->destructions == 1);
  require(entry->kind == kind);
}

static void group_result(objc3_task_group_t *group, objc3_task_t *expected) {
  objc3_task_t *result = NULL;
  require(objc3_task_group_next(group, &result) == OBJC3_SERVICE_OK && result == expected);
  objc3_task_release(result);
}

static void verify_nested_cancellation(void) {
  objc3_executor_t *main_executor = NULL;
  objc3_executor_t *dependency_executor = NULL;
  objc3_task_group_t *root = NULL;
  objc3_task_group_t *nested = NULL;
  require(objc3_executor_get_main(&main_executor) == OBJC3_SERVICE_OK);
  require(objc3_executor_create(1, &dependency_executor) == OBJC3_SERVICE_OK);
  require(objc3_task_group_create(NULL, &root) == OBJC3_SERVICE_OK);
  require(objc3_task_group_create(root, &nested) == OBJC3_SERVICE_OK);

  struct observation ordinary = {.executor = main_executor};
  struct observation shared = {.executor = dependency_executor};
  objc3_task_t *completed = start(&ordinary);
  objc3_task_t *dependency = start(&shared);
  struct observation suspended = {.executor = main_executor, .dependency = dependency};
  objc3_task_t *waiting = start(&suspended);
  require(objc3_task_group_add(root, completed) == OBJC3_SERVICE_OK);
  require(objc3_task_group_add(nested, waiting) == OBJC3_SERVICE_OK);
  require(objc3_task_group_close(root) == OBJC3_SERVICE_OK);
  require(objc3_task_group_join(root) == OBJC3_SERVICE_NOT_READY);
  pump(main_executor, 2);
  finished(&ordinary, completed, 1, OBJC3_COMPLETION_SUCCESS);
  group_result(root, completed);
  objc3_task_release(completed);
  require(suspended.resumes == 1 && !suspended.completions && !suspended.destructions);
  require(objc3_task_group_join(root) == OBJC3_SERVICE_NOT_READY);
  require(!objc3_task_is_cancel_requested(waiting));
  require(objc3_task_group_cancel(root) == OBJC3_SERVICE_OK);
  require(objc3_task_is_cancel_requested(waiting) && !objc3_task_is_cancel_requested(dependency));
  pump(main_executor, 1);
  require(objc3_task_group_join(root) == OBJC3_SERVICE_OK);
  finished(&suspended, waiting, 2, OBJC3_COMPLETION_CANCELLED);
  group_result(nested, waiting);
  objc3_task_release(waiting);
  objc3_task_group_release(nested);
  objc3_task_group_release(root);

  pump(dependency_executor, 1);
  finished(&shared, dependency, 1, OBJC3_COMPLETION_SUCCESS);
  objc3_task_release(dependency);
  pump(main_executor, 0);
  require(suspended.resumes == 2 && suspended.completions == 1 && suspended.destructions == 1);
  objc3_executor_release(dependency_executor);
  objc3_executor_release(main_executor);
  puts("Darwin nested task cancellation and group quiescence: PASS");
}

static void count_work(void *context) {
  int *count = context;
  ++*count;
}

static void verify_worker_drain(void) {
  objc3_executor_t *worker = NULL;
  int drained = 0;
  require(objc3_executor_create(0, &worker) == OBJC3_SERVICE_OK);
  for (int i = 0; i != 3; ++i)
    require(objc3_executor_enqueue(worker, count_work, &drained) == OBJC3_SERVICE_OK);
  objc3_executor_release(worker);
  require(drained == 3);
  puts("Darwin task executor release and drain: PASS");
}

int main(void) {
  verify_nested_cancellation();
  verify_worker_drain();
  puts("owned Objective-C 3 Darwin task services: PASS");
  return 0;
}
