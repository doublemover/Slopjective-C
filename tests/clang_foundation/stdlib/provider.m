#include "provider.h"
#include <assert.h>

Result(int, int) stdlib_optional(Optional(int) value, int (^factory)(void)) {
  return okOr(value, factory);
}
Result(int, int) stdlib_status(int status, int value, int (^factory)(int)) {
  return resultFromStatus(status, value, factory);
}
Result(int, int) stdlib_error_out(int success, int raw_error, int (^factory)(int)) {
  return resultFromErrorOut(success, 42, raw_error, factory);
}
void stdlib_status_throwing(int status, id<Error> (^factory)(int)) throws(id<Error>) {
  tryValue(statusOrThrow(status, factory));
}
int stdlib_throwing(Optional(int) value, id<Error> (^factory)(void))
    throws(id<Error>) {
  return tryValue(orThrow(value, factory));
}

static void text_array_snapshot(void) {
  const objc3_value_ops *ops = objc3_generic_text_value_ops();
  objc3_text_v2_t words[2] = {0, 0};
  assert(objc3_text_from_utf8_record("left", 4, 4, &words[0]) == 0);
  assert(objc3_text_from_utf8_record("right", 5, 5, &words[1]) == 0);
  objc3_generic_array_t array = 0, snapshot = 0;
  assert(objc3_generic_array_create(ops, 0, 0, &array) == 0);
  assert(objc3_generic_array_append_many(array, words, 2) == 0);
  assert(objc3_generic_array_snapshot(array, &snapshot) == 0);
  assert(objc3_generic_array_replace_range(array, 0, 2, &words[1], 1) == 0);
  objc3_text_v2_t duplicate = 0;
  assert(objc3_text_from_utf8_record("left", 4, 4, &duplicate) == 0 && duplicate != words[0]);
  int order = 0;
  assert(objc3_runtime_stdlib_text_v2_compare(words[0], duplicate, &order) == 0 && order == 0);
  objc3_generic_set_t set = 0;
  assert(objc3_generic_set_create(objc3_generic_text_set_descriptor(), words, 2, &set) == 0);
  int inserted = 1;
  assert(objc3_generic_set_insert(set, &duplicate, &inserted) == 0 && !inserted);
  uint8_t present[2] = {0, 0};
  assert(objc3_generic_set_contains_many(set, words, 2, present) == 0 && present[0] && present[1]);
  objc3_generic_array_t elements = 0;
  assert(objc3_generic_set_elements(set, &elements) == 0);
  assert(objc3_generic_set_release(set) == 0);
  assert(objc3_generic_array_release(elements) == 0);

  objc3_generic_map_descriptor counts = *objc3_generic_text_map_descriptor();
  counts.value_ops = *objc3_generic_i64_value_ops();
  const int64_t totals[2] = {INT64_MIN, INT64_MAX};
  objc3_generic_map_t frequencies = 0;
  assert(objc3_generic_map_create(&counts, words, totals, 2, &frequencies) == 0);
  const objc3_text_v2_t query[3] = {words[1], duplicate, words[1]};
  objc3_generic_array_t results = 0;
  assert(objc3_generic_map_lookup_many(frequencies, query, 3, &results) == 0);
  assert(objc3_generic_map_release(frequencies) == 0);
  for (int i = 0; i < 3; ++i) {
    int64_t value = 0;
    assert(objc3_generic_array_get(results, i, &value) == 0 && value == totals[i == 1 ? 0 : 1]);
  }
  uint64_t order_indices[3] = {0, 0, 0};
  uint64_t first_index = 0, matches = 0;
  assert(objc3_generic_array_sorted_indices(results, objc3_generic_i64_compare, 0,
      order_indices, 3, &matches) == 0 && matches == 3);
  assert(order_indices[0] == 1 && order_indices[1] == 0 && order_indices[2] == 2);
  assert(objc3_generic_array_sort(results, objc3_generic_i64_compare, 0) == 0);
  assert(objc3_generic_array_equal_range(results, &totals[1], objc3_generic_i64_compare,
      0, &first_index, &matches) == 0 && first_index == 1 && matches == 2);
  assert(objc3_generic_array_release(results) == 0);
  objc3_generic_array_t labels = 0, reordered = 0, sorted = 0;
  assert(objc3_generic_array_create(ops, query, 3, &labels) == 0);
  assert(objc3_generic_array_gather(labels, order_indices, 3, &reordered) == 0);
  assert(objc3_generic_array_sorted(labels, objc3_generic_text_compare, 0, &sorted) == 0);
  objc3_generic_set_t distinct = 0;
  assert(objc3_generic_set_from_array(objc3_generic_text_set_descriptor(), labels, &distinct) == 0);
  assert(objc3_generic_set_count(distinct, &matches) == 0 && matches == 2);
  assert(objc3_generic_set_release(distinct) == 0);
  objc3_generic_map_t histogram = 0, restored = 0;
  assert(objc3_generic_array_frequencies(objc3_generic_text_set_descriptor(), labels, &histogram) == 0);
  assert(objc3_generic_array_release(labels) == 0);
  objc3_generic_array_t names = 0, amounts = 0;
  assert(objc3_generic_map_entries(histogram, &names, &amounts) == 0);
  assert(objc3_generic_map_release(histogram) == 0);
  assert(objc3_generic_map_from_arrays(&counts, names, amounts, &restored) == 0);
  assert(objc3_generic_array_release(names) == 0);
  assert(objc3_generic_array_release(amounts) == 0);
  int64_t frequency = 0;
  int present_key = 0;
  assert(objc3_generic_map_lookup(restored, words + 1, &present_key, &frequency) == 0 &&
         present_key && frequency == 2);
  assert(objc3_generic_map_release(restored) == 0);
  for (int i = 0; i < 3; ++i) {
    objc3_text_v2_t a = 0, b = 0;
    assert(objc3_generic_array_get(reordered, i, &a) == 0);
    assert(objc3_generic_array_get(sorted, i, &b) == 0 && a == b);
    ops->destroy(&a);
    ops->destroy(&b);
  }
  assert(objc3_generic_array_release(sorted) == 0);
  assert(objc3_generic_array_release(reordered) == 0);
  objc3_generic_map_t left = 0, right = 0, merged = 0;
  uint64_t changed = 0;
  assert(objc3_generic_map_create(objc3_generic_text_map_descriptor(), words, words, 1, &left) == 0);
  assert(objc3_generic_map_snapshot(left, &right) == 0);
  assert(objc3_generic_map_insert_many(right, &duplicate, words + 1, 1, &changed) == 0 && !changed);
  assert(objc3_generic_map_merge(left, right, &merged) == 0);
  assert(objc3_generic_map_remove_many(right, words, 1, &changed) == 0 && changed == 1);
  assert(objc3_generic_map_release(left) == 0);
  assert(objc3_generic_map_release(right) == 0);
  objc3_generic_array_t suffix = 0, joined = 0;
  assert(objc3_generic_array_snapshot_range(snapshot, 1, 1, &suffix) == 0);
  assert(objc3_generic_array_concat(suffix, snapshot, &joined) == 0);
  assert(objc3_generic_array_append_array(joined, suffix) == 0);
  assert(objc3_generic_array_replace_from(joined, 0, 1, joined, 1, 2) == 0);
  assert(objc3_generic_array_release(suffix) == 0);
  const objc3_text_v2_t original[2] = {words[0], words[1]};
  ops->destroy(&words[0]);
  ops->destroy(&words[1]);
  assert(objc3_generic_array_release(array) == 0);
  objc3_text_v2_t retained = 0;
  assert(objc3_generic_array_get(snapshot, 0, &retained) == 0);
  assert(objc3_generic_array_release(snapshot) == 0);
  uint64_t length = 0;
  assert(objc3_generic_array_count(joined, &length) == 0 && length == 5);
  objc3_text_v2_t first = 0;
  assert(objc3_generic_array_get(joined, 0, &first) == 0 && first == retained);
  assert(objc3_generic_array_release(joined) == 0);
  ops->destroy(&first);
  uint64_t size = 0;
  assert(objc3_runtime_stdlib_text_v2_byte_count_checked(retained, &size) == 0 && size == 4);
  objc3_text_v2_t found = 0;
  int has = 0;
  assert(objc3_generic_map_lookup(merged, &duplicate, &has, &found) == 0 && has);
  assert(objc3_generic_map_release(merged) == 0);
  assert(objc3_runtime_stdlib_text_v2_byte_count_checked(found, &size) == 0 && size == 5);
  ops->destroy(&found);
  ops->destroy(&retained);
  ops->destroy(&duplicate);
  assert(objc3_runtime_stdlib_text_v2_byte_count_checked(original[0], &size) == OBJC3_STDLIB_V2_STALE_HANDLE);
  assert(objc3_runtime_stdlib_text_v2_byte_count_checked(original[1], &size) == OBJC3_STDLIB_V2_STALE_HANDLE);
}

static void block_queries(void) {
  const int32_t input[] = {2, -3, 4, 1, 9};
  objc3_generic_array_t source = 0, selected = 0, mapped = 0;
  assert(objc3_generic_array_create(objc3_generic_i32_value_ops(), input, 5, &source) == 0);
  const int32_t minimum = 3;
  const int32_t *original = input;
  __block int calls = 0;
  objc3_i32_predicate enough = ^int(int32_t value, uint64_t index) {
    ++calls;
    assert(original[index] == value);
    return value >= minimum;
  };
  int found = 0;
  assert(objc3_array_i32_any(source, enough, &found) == 0 && found && calls == 3);
  assert(objc3_array_i32_all(source, enough, &found) == 0 && !found && calls == 4);
  uint64_t count = 0;
  assert(objc3_array_i32_first_index(source, enough, &count) == 0 && count == 2);
  assert(objc3_array_i32_count_if(source, enough, &count) == 0 && count == 2);
  assert(objc3_array_i32_filter(source, enough, &selected) == 0);
  assert(objc3_generic_array_release(source) == 0);
  assert(objc3_array_i32_map(selected, ^int32_t(int32_t value, uint64_t index) {
    return value * minimum + (int32_t)index;
  }, &mapped) == 0);
  assert(objc3_generic_array_release(selected) == 0);
  int32_t result = 0;
  assert(objc3_generic_array_get(mapped, 0, &result) == 0 && result == 12);
  assert(objc3_generic_array_get(mapped, 1, &result) == 0 && result == 28);
  assert(objc3_array_i64_any(mapped, ^int(int64_t value, uint64_t index) {
    ++calls;
    return value == (int64_t)index;
  }, &found) == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && calls == 17);
  assert(objc3_array_i32_reduce(mapped, 1, ^int32_t(int32_t total, int32_t value, uint64_t index) {
    return total * 10 + value + (int32_t)index;
  }, &result) == 0 && result == 249);
  assert(objc3_generic_array_release(mapped) == 0);
  assert(objc3_generic_array_create(objc3_generic_i64_value_ops(), 0, 0, &source) == 0);
  int64_t empty_sum = 0;
  assert(objc3_array_i64_reduce(source, INT64_MAX, ^int64_t(int64_t total, int64_t value, uint64_t index) {
    ++calls;
    return total + value + (int64_t)index;
  }, &empty_sum) == 0 && empty_sum == INT64_MAX && calls == 17);
  assert(objc3_generic_array_release(source) == 0);
}

int stdlib_records(void) {
  block_queries();
  text_array_snapshot();
  const char bytes[] = {'A', (char)0xf0, (char)0x9f, (char)0x99, (char)0x82, 0};
  objc3_text_v2_t text = 0, prefix = 0, joined = 0;
  assert(objc3_text_from_utf8_record(bytes, sizeof(bytes), 4, &text) == OBJC3_STDLIB_V2_INVALID_ARGUMENT && !text);
  assert(objc3_text_from_utf8_record(bytes, sizeof(bytes), 3, &text) == 0);
  uint64_t count = 0;
  assert(objc3_runtime_stdlib_text_v2_byte_count_checked(text, &count) == 0 && count == 6);
  assert(objc3_runtime_stdlib_text_v2_scalar_count_checked(text, &count) == 0 && count == 3);
  uint32_t scalar = 0;
  uint64_t start = 0;
  char copied[5];
  assert(objc3_runtime_stdlib_text_v2_scalar_at_checked(text, 1, &scalar) == 0 && scalar == 0x1f642);
  assert(objc3_runtime_stdlib_text_v2_scalar_range_bytes(text, 1, 2, &start, &count) == 0);
  assert(start == 1 && count == 5);
  assert(objc3_runtime_stdlib_text_v2_scalar_index_at_byte(text, 5, &start) == 0 && start == 2);
  assert(objc3_runtime_stdlib_text_v2_copy_scalars_utf8(text, 1, 2, copied, sizeof(copied), &count) == 0);
  assert(count == 5 && copied[0] == bytes[1] && copied[4] == 0);
  assert(objc3_text_suffix(text, 2, &prefix) == 0);
  assert(objc3_runtime_stdlib_text_v2_scalar_at_checked(prefix, 0, &scalar) == 0 && scalar == 0x1f642);
  assert(objc3_runtime_stdlib_text_v2_count_matches(text, prefix, &count) == 0 && count == 1);
  objc3_text_range_v2_t fields[2];
  assert(objc3_runtime_stdlib_text_v2_line_ranges(text, fields, 2, &count) == 0 && count == 1);
  assert(fields[0].count == 3);
  assert(objc3_runtime_stdlib_text_v2_match_ranges(text, prefix, fields, 2, &count) == 0 && count == 1);
  assert(fields[0].start == 1 && fields[0].count == 2);
  assert(objc3_runtime_stdlib_text_v2_split_ranges(text, prefix, fields, 2, &count) == 0 && count == 2);
  assert(fields[0].count == 1 && fields[1].start == 3 && fields[1].count == 0);
  assert(objc3_runtime_stdlib_text_v2_join_ranges(text, fields, count, prefix, &joined) == 0);
  assert(objc3_runtime_stdlib_text_v2_copy_scalars_utf8(joined, 1, 2, copied, sizeof(copied), &count) == 0);
  assert(count == 5 && copied[0] == bytes[1] && copied[4] == 0);
  assert(objc3_runtime_stdlib_text_v2_release_checked(joined) == 0);
  assert(objc3_runtime_stdlib_text_v2_replace_all(text, prefix, text, &joined) == 0);
  assert(objc3_runtime_stdlib_text_v2_scalar_count_checked(joined, &count) == 0 && count == 4);
  assert(objc3_runtime_stdlib_text_v2_release_checked(joined) == 0);
  assert(objc3_runtime_stdlib_text_v2_replace_scalars(text, 0, 1, prefix, &joined) == 0);
  assert(objc3_runtime_stdlib_text_v2_scalar_count_checked(joined, &count) == 0 && count == 4);
  assert(objc3_runtime_stdlib_text_v2_release_checked(joined) == 0);
  assert(objc3_runtime_stdlib_text_v2_release_checked(prefix) == 0);
  assert(objc3_text_drop_first(text, UINT64_MAX, &prefix) == 0);
  assert(objc3_runtime_stdlib_text_v2_byte_count_checked(prefix, &count) == 0 && count == 0);
  assert(objc3_runtime_stdlib_text_v2_release_checked(prefix) == 0);
  assert(objc3_text_drop_last(text, 1, &prefix) == 0);
  assert(objc3_runtime_stdlib_text_v2_byte_count_checked(prefix, &count) == 0 && count == 5);
  assert(objc3_runtime_stdlib_text_v2_release_checked(prefix) == 0);
  assert(objc3_text_prefix(text, 2, &prefix) == 0);
  assert(objc3_runtime_stdlib_text_v2_byte_count_checked(prefix, &count) == 0 && count == 5);
  assert(objc3_runtime_stdlib_text_v2_concat(prefix, text, &joined) == 0);
  assert(objc3_runtime_stdlib_text_v2_scalar_count_checked(joined, &count) == 0 && count == 5);
  assert(objc3_runtime_stdlib_text_v2_release_checked(joined) == 0);
  assert(objc3_runtime_stdlib_text_v2_release_checked(prefix) == 0);
  assert(objc3_text_prefix(text, UINT64_MAX, &prefix) == 0);
  assert(objc3_runtime_stdlib_text_v2_byte_count_checked(prefix, &count) == 0 && count == 6);
  assert(objc3_runtime_stdlib_text_v2_release_checked(prefix) == 0);
  assert(objc3_runtime_stdlib_text_v2_release_checked(text) == 0);
  assert(objc3_text_prefix(text, 1, &prefix) == OBJC3_STDLIB_V2_STALE_HANDLE && !prefix);
  const char malformed[] = {(char)0xc0, (char)0x80};
  assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(malformed, 2, &text) == OBJC3_STDLIB_V2_INVALID_UTF8 && !text);

  int32_t values[] = {11, 22, 33}, value = 0;
  objc3_array_i32_v2_t array = 0;
  assert(objc3_runtime_stdlib_array_i32_v2_create(values, 3, &array) == 0);
  assert(objc3_array_i32_get_or(array, 1, -1, &value) == 0 && value == 22);
  assert(objc3_array_i32_get_or(array, 3, -7, &value) == OBJC3_STDLIB_V2_OUT_OF_BOUNDS && value == -7);
  assert(objc3_array_i32_prefix_count(array, UINT64_MAX, &count) == 0 && count == 3);
  assert(objc3_array_i32_prefix_count(array, 1, &count) == 0 && count == 1);
  int32_t snapshot[6];
  assert(objc3_runtime_stdlib_array_i32_v2_append_many(array, values, 3, &count) == 0 && count == 6);
  assert(objc3_runtime_stdlib_array_i32_v2_replace_range(array, 1, 3, values, 1, &count) == 0 && count == 4);
  assert(objc3_runtime_stdlib_array_i32_v2_copy(array, snapshot, 6, &count) == 0 && snapshot[2] == 22);
  assert(objc3_runtime_stdlib_array_i32_v2_release(array) == 0);
  objc3_set_i32_v2_t set = 0, other = 0;
  assert(objc3_runtime_stdlib_set_i32_v2_create(&set) == 0);
  assert(objc3_runtime_stdlib_set_i32_v2_insert_many(set, values, 3, &count) == 0 && count == 3);
  assert(objc3_runtime_stdlib_set_i32_v2_union(set, set, &other) == 0);
  assert(objc3_runtime_stdlib_set_i32_v2_remove_many(set, values, 3, &count) == 0 && count == 0);
  assert(objc3_runtime_stdlib_set_i32_v2_copy(other, snapshot, 6, &count) == 0 && count == 3);
  assert(objc3_runtime_stdlib_set_i32_v2_release(other) == 0);
  assert(objc3_runtime_stdlib_set_i32_v2_release(set) == 0);
  objc3_map_i32_i32_v2_t map = 0;
  assert(objc3_runtime_stdlib_map_i32_i32_v2_create(&map) == 0);
  assert(objc3_map_i32_insert_count(map, 8, 41, &count) == 0 && count == 1);
  assert(objc3_map_i32_insert_count(map, 8, 42, &count) == 0 && count == 1);
  assert(objc3_runtime_stdlib_map_i32_i32_v2_count(map, &count) == 0 && count == 1);
  assert(objc3_map_i32_get_or(map, 8, -1, &value) == 0 && value == 42);
  assert(objc3_map_i32_get_or(map, 9, -3, &value) == OBJC3_STDLIB_V2_NOT_FOUND && value == -3);
  assert(objc3_map_i32_insert_count(map, 9, 43, &count) == 0 && count == 2);
  assert(objc3_map_i32_insert_count(map, 9, 43, 0) == OBJC3_STDLIB_V2_INVALID_ARGUMENT);
  objc3_map_entry_i32_i32_v2_t pairs[] = {{9, 44}, {11, 45}, {9, 46}};
  assert(objc3_runtime_stdlib_map_i32_i32_v2_insert_many(map, pairs, 3, &count) == 0 && count == 3);
  assert(objc3_runtime_stdlib_map_i32_i32_v2_copy(map, pairs, 3, &count) == 0);
  assert(pairs[1].key == 9 && pairs[1].value == 46 && pairs[2].key == 11);
  assert(objc3_runtime_stdlib_map_i32_i32_v2_remove_many(map, values, 3, &count) == 0 && count == 2);
  assert(objc3_runtime_stdlib_map_i32_i32_v2_release(map) == 0);
  count = 99;
  assert(objc3_map_i32_insert_count(map, 8, 1, &count) == OBJC3_STDLIB_V2_STALE_HANDLE && count == 0);
  assert(objc3_map_i32_get_or(map, 8, -5, &value) == OBJC3_STDLIB_V2_STALE_HANDLE && value == -5);
  return 42;
}

static void resumed(objc3_task_t *task, void *context) {
  ++*(int *)context;
  assert(objc3_task_is_cancel_requested(task));
  objc3_completion cancelled = {0};
  cancelled.struct_size = sizeof(cancelled);
  cancelled.version = OBJC3_SERVICE_ABI_VERSION;
  cancelled.kind = OBJC3_COMPLETION_CANCELLED;
  assert(objc3_task_complete(task, &cancelled) == OBJC3_SERVICE_OK);
}
static void destroy_frame(void *context) { (void)context; }
int stdlib_tasks(void) {
  objc3_executor_t *executor = 0;
  objc3_task_group_t *group = 0;
  objc3_task_t *task = 0;
  int called = 0;
  assert(objc3_executor_create(1, &executor) == OBJC3_SERVICE_OK);
  assert(objc3_task_group_create(0, &group) == OBJC3_SERVICE_OK);
  objc3_task_start_options options = {0};
  options.struct_size = sizeof(options);
  options.version = OBJC3_SERVICE_ABI_VERSION;
  options.executor = executor;
  options.frame = &called;
  options.resume = resumed;
  options.destroy = destroy_frame;
  assert(objc3_task_start(&options, &task) == OBJC3_SERVICE_OK);
  assert(objc3_task_group_add(group, task) == OBJC3_SERVICE_OK);
  assert(objc3_task_group_cancel(group) == OBJC3_SERVICE_OK);
  assert(objc3_task_group_close(group) == OBJC3_SERVICE_OK);
  uint32_t executed = 0;
  assert(objc3_executor_pump(executor, 1, &executed) == OBJC3_SERVICE_OK && executed == 1);
  assert(objc3_task_wait(task) == OBJC3_SERVICE_OK);
  objc3_completion completion = {0};
  assert(objc3_task_get_completion(task, &completion) == OBJC3_SERVICE_OK);
  assert(completion.kind == OBJC3_COMPLETION_CANCELLED && called == 1);
  assert(objc3_task_group_join(group) == OBJC3_SERVICE_OK);
  objc3_task_release(task);
  objc3_task_group_release(group);
  objc3_executor_release(executor);
  return called;
}
