#include <objc3_runtime_services.h>
#include <assert.h>
#include <stdio.h>

static void resume(objc3_task_t *task, void *frame) {
  ++*(int *)frame;
  const objc3_completion result = {
      .struct_size = sizeof(result), .version = OBJC3_SERVICE_ABI_VERSION,
      .kind = OBJC3_COMPLETION_SUCCESS, .has_payload = 0, .payload = NULL, .payload_ops = NULL,
      .error = NULL, .result_type = NULL,
  };
  assert(objc3_task_complete(task, &result) == OBJC3_SERVICE_OK);
}

static void destroy(void *frame) { ++*(int *)frame; }

int main(void) {
  objc3_executor_t *executor = NULL;
  objc3_task_group_t *group = NULL;
  objc3_task_t *task = NULL;
  int phases = 0;
  assert(objc3_executor_create(1, &executor) == OBJC3_SERVICE_OK);
  assert(objc3_task_group_create(NULL, &group) == OBJC3_SERVICE_OK);
  const objc3_task_start_options options = {
      .struct_size = sizeof(options), .version = OBJC3_SERVICE_ABI_VERSION,
      .executor = executor, .frame = &phases, .resume = resume, .destroy = destroy,
      .completion = NULL, .completion_context = NULL, .actor = NULL, .result_type = NULL,
  };
  assert(objc3_task_start(&options, &task) == OBJC3_SERVICE_OK);
  assert(objc3_task_group_add(group, task) == OBJC3_SERVICE_OK);
  assert(objc3_task_group_close(group) == OBJC3_SERVICE_OK);
  assert(objc3_task_group_join(group) == OBJC3_SERVICE_NOT_READY && phases == 0);
  uint32_t executed = 0;
  assert(objc3_executor_pump(executor, 2, &executed) == OBJC3_SERVICE_OK && executed == 1);
  assert(objc3_task_group_join(group) == OBJC3_SERVICE_OK && phases == 2);
  objc3_task_release(task);
  objc3_task_group_release(group);
  objc3_executor_release(executor);
  puts("task: PASS");
  return 0;
}
