#ifndef OBJC3_COLLECTIONS_H
#define OBJC3_COLLECTIONS_H

#include "core.h"
#include "errors.h"
#include "text.h"
#include <objc3c/runtime/objc3_collections.h>

#define OBJC3_COLLECTIONS_MODULE_SEMVER_MAJOR 2u
#define OBJC3_COLLECTIONS_MODULE_SEMVER_MINOR 1u
#define OBJC3_COLLECTIONS_MODULE_SEMVER_PATCH 0u
#define OBJC3_COLLECTIONS_CAPABILITY_ID "objc3.cap.collections"
#include <objc3c/runtime/generic_collection_service.h>
#include <objc3c/runtime/generic_associative_service.h>

/* Failure remains observable while the caller's default is written. */
static inline int objc3_array_i32_get_or(objc3_array_i32_v2_t array,
    uint64_t index, int32_t fallback, int32_t *out_value) {
  if (!out_value) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_value = fallback;
  int32_t value = 0;
  int status = objc3_runtime_stdlib_array_i32_v2_get(array, index, &value);
  if (status == OBJC3_STDLIB_V2_OK) *out_value = value;
  return status;
}

static inline int objc3_array_i32_prefix_count(objc3_array_i32_v2_t array,
    uint64_t requested, uint64_t *out_count) {
  if (!out_count) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_count = 0;
  uint64_t count = 0;
  int status = objc3_runtime_stdlib_array_i32_v2_count(array, &count);
  if (status == OBJC3_STDLIB_V2_OK)
    *out_count = requested < count ? requested : count;
  return status;
}

static inline int objc3_map_i32_get_or(objc3_map_i32_i32_v2_t map,
    int32_t key, int32_t fallback, int32_t *out_value) {
  if (!out_value) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_value = fallback;
  int found = 0;
  int32_t value = 0;
  int status = objc3_runtime_stdlib_map_i32_i32_v2_get(map, key, &found, &value);
  if (status != OBJC3_STDLIB_V2_OK) return status;
  if (!found) return OBJC3_STDLIB_V2_NOT_FOUND;
  *out_value = value;
  return OBJC3_STDLIB_V2_OK;
}

/* Insert preserves replacement semantics and reports the current entry count.
 * All failures clear out_count; mutation failure never masquerades as a count. */
static inline int objc3_map_i32_insert_count(objc3_map_i32_i32_v2_t map,
    int32_t key, int32_t value, uint64_t *out_count) {
  return objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, key, value, out_count);
}

#if defined(__OBJC__) && defined(__BLOCKS__)
/* Blocks are borrowed synchronously. The runtime checks the array descriptor
 * before any typed element access. No Block or element pointer escapes. */
#define OBJC3_ARRAY_QUERY(width, name, result) \
  static inline objc3_generic_collection_status objc3_array_##width##_##name( \
      objc3_generic_array_t array, objc3_##width##_predicate predicate, result *out) { \
    return objc3_generic_array_##name(array, objc3_generic_##width##_value_ops(), \
        predicate ? objc3_##width##_test_element : 0, (__bridge void *)predicate, out); \
  }

#define OBJC3_ARRAY_BLOCKS(width, type) \
  typedef int (^objc3_##width##_predicate)(type value, uint64_t index); \
  typedef type (^objc3_##width##_transform)(type value, uint64_t index); \
  typedef type (^objc3_##width##_reducer)(type accumulator, type value, uint64_t index); \
  typedef struct { type value; void *block; } objc3_##width##_fold_state; \
  static inline objc3_service_status objc3_##width##_fold_element( \
      const void *slot, uint64_t index, void *context) { \
    objc3_##width##_fold_state *state = (objc3_##width##_fold_state *)context; \
    state->value = ((__bridge objc3_##width##_reducer)state->block)( \
        state->value, *(const type *)slot, index); \
    return OBJC3_SERVICE_OK; \
  } \
  static inline objc3_generic_collection_status objc3_array_##width##_reduce( \
      objc3_generic_array_t array, type initial, objc3_##width##_reducer combine, type *out) { \
    if (!out || !combine) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; \
    objc3_##width##_fold_state state = {initial, (__bridge void *)combine}; \
    objc3_generic_collection_status status = objc3_generic_array_for_each(array, \
        objc3_generic_##width##_value_ops(), objc3_##width##_fold_element, &state); \
    if (status == OBJC3_GENERIC_COLLECTION_OK) *out = state.value; \
    return status; \
  } \
  static inline objc3_service_status objc3_##width##_test_element( \
      const void *slot, uint64_t index, void *context, int *out) { \
    *out = !!((__bridge objc3_##width##_predicate)context)(*(const type *)slot, index); \
    return OBJC3_SERVICE_OK; \
  } \
  static inline objc3_service_status objc3_##width##_transform_element( \
      const void *slot, uint64_t index, void *context, void *out) { \
    *(type *)out = ((__bridge objc3_##width##_transform)context)(*(const type *)slot, index); \
    return OBJC3_SERVICE_OK; \
  } \
  static inline objc3_generic_collection_status objc3_array_##width##_map( \
      objc3_generic_array_t array, objc3_##width##_transform transform, \
      objc3_generic_array_t *out) { \
    const objc3_value_ops *ops = objc3_generic_##width##_value_ops(); \
    return objc3_generic_array_map(array, ops, ops, \
        transform ? objc3_##width##_transform_element : 0, (__bridge void *)transform, out); \
  } \
  OBJC3_ARRAY_QUERY(width, filter, objc3_generic_array_t) \
  OBJC3_ARRAY_QUERY(width, first_index, uint64_t) \
  OBJC3_ARRAY_QUERY(width, count_if, uint64_t) \
  OBJC3_ARRAY_QUERY(width, any, int) \
  OBJC3_ARRAY_QUERY(width, all, int)

OBJC3_ARRAY_BLOCKS(i32, int32_t)
OBJC3_ARRAY_BLOCKS(i64, int64_t)
#undef OBJC3_ARRAY_BLOCKS
#undef OBJC3_ARRAY_QUERY
#endif

#endif
