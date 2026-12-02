#include <assert.h>
#include <objc3c/runtime/objc3_runtime_services.h>
#include <string.h>
#if !__has_feature(objc_arc)
#include <objc/runtime.h>
#include <objc/objc-arc.h>
#endif

#ifdef C_FRAME_HEADER_REPLAY
#define C_FRAME_API(name) name
#else
@import fixture.CFrame;
#define C_FRAME_API(name) @fixture.CFrame.name
#endif

typedef CFrameOwned Owned;
extern void *__objc3_task_error_object(const objc3_error_t *);

enum owned_route {
  DISPOSE_UNSTARTED,
  CANCEL_BEFORE_ENTRY,
  CANCEL_WHILE_SUSPENDED,
  DESTROY_WHILE_SUSPENDED,
  RETURN_OWNED,
  THROW_OWNED,
};

static objc3_async_frame make_owned_frame(int fail, const void **identity) {
  Owned *receiver = [Owned newWithIdentity:0];
  Owned *argument = [Owned newWithIdentity:1];
  *identity = (__bridge const void *)argument;
#if !__has_feature(objc_arc)
  objc_retain(argument); // The consumed send transfers this independent +1.
#endif
  objc3_async_frame frame = [receiver carry:argument fail:fail];
#if !__has_feature(objc_arc)
  objc_release(argument);
  objc_release(receiver);
#endif
  return frame;
}

static void exercise_owned_frame(enum owned_route route) {
  const unsigned receiver = C_FRAME_API(c_frame_owned_destroyed)(0);
  const unsigned argument = C_FRAME_API(c_frame_owned_destroyed)(1);
  const unsigned entered = C_FRAME_API(c_frame_owned_entered)();
  const unsigned cleaned = C_FRAME_API(c_frame_owned_cleaned)();
  const void *identity;
  void *result = 0;
  objc3_error_t *error = 0;
  @autoreleasepool {
    objc3_async_frame frame = make_owned_frame(route == THROW_OWNED, &identity);
    assert(C_FRAME_API(c_frame_owned_destroyed)(0) == receiver);
    assert(C_FRAME_API(c_frame_owned_destroyed)(1) == argument);
    assert(C_FRAME_API(c_frame_owned_entered)() == entered);
    if (route == DISPOSE_UNSTARTED) {
      assert(objc3_async_frame_dispose(&frame) == OBJC3_SERVICE_OK);
      assert(!frame.context);
    } else {
      objc3_executor_t *executor = 0;
      objc3_actor_t *actor = 0;
      objc3_task_t *task = 0;
      assert(objc3_executor_create(1, &executor) == OBJC3_SERVICE_OK);
      if (route == DESTROY_WHILE_SUSPENDED)
        assert(objc3_actor_create(executor, &actor) == OBJC3_SERVICE_OK);
      assert(objc3_async_frame_start(&frame, actor ? 0 : executor, actor, &task) ==
             OBJC3_SERVICE_OK);
      assert(!frame.context);
      uint32_t count = 0;
      if (route != CANCEL_BEFORE_ENTRY) {
        assert(objc3_executor_pump(executor, 1, &count) == OBJC3_SERVICE_OK);
        assert(count == 1);
        assert(C_FRAME_API(c_frame_owned_entered)() == entered + 1);
        assert(C_FRAME_API(c_frame_owned_cleaned)() == cleaned);
        assert(C_FRAME_API(c_frame_owned_destroyed)(0) == receiver);
        assert(C_FRAME_API(c_frame_owned_destroyed)(1) == argument);
        objc3_completion pending = {0};
        assert(objc3_task_get_completion(task, &pending) ==
               OBJC3_SERVICE_NOT_READY);
      }
      if (actor) {
        // Reject the cancelled frame's resume so destruction runs in place.
        assert(objc3_actor_close(actor) == OBJC3_SERVICE_OK);
        objc3_task_request_cancel(task);
        objc3_completion dropped = {0};
        assert(objc3_task_get_completion(task, &dropped) == OBJC3_SERVICE_OK);
        assert(dropped.kind == OBJC3_COMPLETION_CANCELLED);
        assert(C_FRAME_API(c_frame_owned_cleaned)() == cleaned + 1);
      } else if (route == CANCEL_BEFORE_ENTRY || route == CANCEL_WHILE_SUSPENDED) {
        objc3_task_request_cancel(task);
      }
      assert(objc3_executor_pump(executor, 100, &count) == OBJC3_SERVICE_OK);
      objc3_completion completion = {0};
      assert(objc3_task_get_completion(task, &completion) == OBJC3_SERVICE_OK);
      if (route == RETURN_OWNED) {
        assert(completion.kind == OBJC3_COMPLETION_SUCCESS);
        assert(completion.has_payload && !completion.error);
        const objc3_async_result_type *type = 0;
        assert(objc3_task_get_result_type(task, &type) == OBJC3_SERVICE_OK);
        assert(type->kind == OBJC3_ASYNC_OBJECT);
        assert(objc3_task_copy_result(task, type,
            objc3_async_reference_ops(OBJC3_ASYNC_OBJECT), &result) ==
            OBJC3_SERVICE_OK);
        assert(result == identity);
      } else if (route == THROW_OWNED) {
        assert(completion.kind == OBJC3_COMPLETION_ERROR);
        assert(completion.error && !completion.has_payload);
        error = objc3_error_retain(completion.error);
        assert(__objc3_task_error_object(error) == identity);
      } else {
        assert(completion.kind == OBJC3_COMPLETION_CANCELLED);
        assert(!completion.has_payload);
      }
      objc3_task_release(task);
      if (actor) {
        assert(objc3_actor_join(actor) == OBJC3_SERVICE_OK);
        objc3_actor_release(actor);
      }
      objc3_executor_release(executor);
    }
  }
  const unsigned ran = route >= CANCEL_WHILE_SUSPENDED;
  assert(C_FRAME_API(c_frame_owned_entered)() == entered + ran);
  assert(C_FRAME_API(c_frame_owned_cleaned)() == cleaned + ran);
  assert(C_FRAME_API(c_frame_owned_destroyed)(0) == receiver + 1);
  assert(C_FRAME_API(c_frame_owned_destroyed)(1) ==
         argument + (route != RETURN_OWNED && route != THROW_OWNED));
  if (result) {
    assert([(__bridge Owned *)result identity] == 1);
    objc3_async_reference_ops(OBJC3_ASYNC_OBJECT)->destroy(&result);
  }
  if (error) {
    void *object = __objc3_task_error_object(error);
    assert(object == identity && [(__bridge Owned *)object identity] == 1);
    objc3_error_release(error);
  }
  assert(C_FRAME_API(c_frame_owned_destroyed)(1) == argument + 1);
}

#ifndef C_FRAME_HEADER_REPLAY
static objc3_service_status copy_int(void *destination, const void *source) {
  memcpy(destination, source, sizeof(int));
  return OBJC3_SERVICE_OK;
}
static void destroy_int(void *value) { (void)value; }
static objc3_service_status move_int(void *destination, void *source) {
  return copy_int(destination, source);
}

static void exercise_scalar_frames(void) {
  const objc3_async_result_type expected = {
      sizeof(objc3_async_result_type),
      OBJC3_ASYNC_ABI_VERSION,
      sizeof(int),
      _Alignof(int),
      OBJC3_ASYNC_VALUE,
      0,
      __builtin_objc3_type_identity((int *)0),
      sizeof(__builtin_objc3_type_identity((int *)0)) - 1,
      0};
  const objc3_value_ops consumer = {sizeof(objc3_value_ops),
                                    OBJC3_VALUE_OPS_VERSION,
                                    sizeof(int),
                                    _Alignof(int),
                                    copy_int,
                                    move_int,
                                    destroy_int};
  objc3_async_frame dropped = @fixture.CFrame.c_frame_factory(0);
  assert(objc3_async_frame_dispose(&dropped) == OBJC3_SERVICE_OK);
  assert(!dropped.context && @fixture.CFrame.c_frame_destroyed() == 1);
  objc3_executor_t *executor = 0;
  assert(objc3_executor_create(1, &executor) == OBJC3_SERVICE_OK);
  objc3_async_frame frame = @fixture.CFrame.c_frame_factory(42);
  objc3_task_t *task = 0;
  assert(objc3_async_frame_start(&frame, executor, 0, &task) ==
         OBJC3_SERVICE_OK);
  assert(!frame.context);
  uint32_t executed = 0;
  assert(objc3_executor_pump(executor, 100, &executed) == OBJC3_SERVICE_OK);
  assert(executed == 2);
  int value = 0;
  assert(objc3_task_copy_result(task, &expected, &consumer, &value) ==
         OBJC3_SERVICE_OK);
  assert(value == 42);
  objc3_task_release(task);
  assert(@fixture.CFrame.c_frame_destroyed() == 2);
  objc3_async_frame scoped = @fixture.CFrame.c_frame_scoped(42);
  assert(objc3_async_frame_start(&scoped, executor, 0, &task) == OBJC3_SERVICE_OK);
  assert(objc3_executor_pump(executor, 100, &executed) == OBJC3_SERVICE_OK);
  value = 0;
  assert(objc3_task_copy_result(task, &expected, &consumer, &value) == OBJC3_SERVICE_OK);
  assert(value == 42);
  objc3_task_release(task);
  objc3_executor_release(executor);
}
#endif

int main(void) {
  exercise_owned_frame(DISPOSE_UNSTARTED);
  exercise_owned_frame(CANCEL_BEFORE_ENTRY);
  exercise_owned_frame(CANCEL_WHILE_SUSPENDED);
  exercise_owned_frame(DESTROY_WHILE_SUSPENDED);
  exercise_owned_frame(RETURN_OWNED);
  exercise_owned_frame(THROW_OWNED);
#ifndef C_FRAME_HEADER_REPLAY
  exercise_scalar_frames();
#endif
  return 0;
}
