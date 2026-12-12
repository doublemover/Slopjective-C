#ifndef OBJC3_RUNTIME_STDLIB_GENERIC_COLLECTION_SERVICE_H
#define OBJC3_RUNTIME_STDLIB_GENERIC_COLLECTION_SERVICE_H

#include "objc3_runtime_services.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct objc3_generic_array_opaque *objc3_generic_array_t;
typedef struct objc3_generic_view_opaque *objc3_generic_view_t;
typedef struct objc3_generic_iterator_opaque *objc3_generic_iterator_t;

typedef enum objc3_generic_collection_status {
  OBJC3_GENERIC_COLLECTION_OK = 0,
  OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT = 1,
  OBJC3_GENERIC_COLLECTION_INVALID_HANDLE = 2,
  OBJC3_GENERIC_COLLECTION_WRONG_KIND = 3,
  OBJC3_GENERIC_COLLECTION_STALE_HANDLE = 4,
  OBJC3_GENERIC_COLLECTION_OUT_OF_BOUNDS = 5,
  OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED = 6,
  OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY = 7,
  OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION = 8,
  OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION = 9,
  OBJC3_GENERIC_COLLECTION_CONCURRENT_ADVANCE = 10,
  OBJC3_GENERIC_COLLECTION_NOT_FOUND = 11
} objc3_generic_collection_status;

/* Source and destination elements use descriptor stride align_up(size,
 * alignment). For a zero-sized payload, each callback still receives a valid,
 * aligned one-byte slot. create copies; create_move transfers each element
 * only as its move_init succeeds. Failed creation destroys only initialized
 * destination elements. All descriptor callbacks run without runtime locks. */
objc3_generic_collection_status objc3_generic_array_create(
    const objc3_value_ops *ops, const void *elements, uint64_t count,
    objc3_generic_array_t *out_array);
objc3_generic_collection_status objc3_generic_array_create_move(
    const objc3_value_ops *ops, void *elements, uint64_t count,
    objc3_generic_array_t *out_array);
objc3_generic_collection_status objc3_generic_array_retain(
    objc3_generic_array_t array, objc3_generic_array_t *out_array);
objc3_generic_collection_status objc3_generic_array_release(
    objc3_generic_array_t array);
objc3_generic_collection_status objc3_generic_array_count(
    objc3_generic_array_t array, uint64_t *out_count);
/* out_element must point to suitably aligned, uninitialized storage when the
 * payload has nonzero size. For a zero-sized payload it may be null; status
 * reports success and iterator has_value reports presence. Success initializes
 * caller storage, which the caller must later destroy with ops->destroy;
 * failures leave it uninitialized. */
objc3_generic_collection_status objc3_generic_array_get(
    objc3_generic_array_t array, uint64_t index, void *out_element);
/* These operations pin one array version and visit elements in index order
 * without holding locks. input_ops must match the stored layout and callbacks.
 * Borrowed input slots and context must not escape the call. A predicate writes
 * 0 or 1. A transform initializes one owned destination only on success.
 * No callback may throw across the C ABI. */
typedef objc3_service_status (*objc3_generic_predicate_fn)(
    const void *element, uint64_t index, void *context, int *out_matches);
typedef objc3_service_status (*objc3_generic_transform_fn)(
    const void *element, uint64_t index, void *context, void *destination);

/* Visit a pinned version in order. A failed visit stops traversal. Earlier
 * changes made by the visitor to its own context remain visible. */
typedef objc3_service_status (*objc3_generic_visit_fn)(
    const void *element, uint64_t index, void *context);
objc3_generic_collection_status objc3_generic_array_for_each(
    objc3_generic_array_t array, const objc3_value_ops *input_ops,
    objc3_generic_visit_fn visit, void *context);

/* Filter preserves order. Map may change the element type. Release each
 * successful output independently. Failure publishes no partial array. */
objc3_generic_collection_status objc3_generic_array_filter(
    objc3_generic_array_t array, const objc3_value_ops *input_ops,
    objc3_generic_predicate_fn predicate, void *context, objc3_generic_array_t *out);
objc3_generic_collection_status objc3_generic_array_map(
    objc3_generic_array_t array, const objc3_value_ops *input_ops,
    const objc3_value_ops *output_ops, objc3_generic_transform_fn transform,
    void *context, objc3_generic_array_t *out);
/* First index returns NOT_FOUND and UINT64_MAX on a miss. Any and all
 * short-circuit. An empty array satisfies all and does not satisfy any. */
objc3_generic_collection_status objc3_generic_array_first_index(
    objc3_generic_array_t array, const objc3_value_ops *input_ops,
    objc3_generic_predicate_fn predicate, void *context, uint64_t *out_index);
objc3_generic_collection_status objc3_generic_array_count_if(
    objc3_generic_array_t array, const objc3_value_ops *input_ops,
    objc3_generic_predicate_fn predicate, void *context, uint64_t *out_count);
objc3_generic_collection_status objc3_generic_array_any(
    objc3_generic_array_t array, const objc3_value_ops *input_ops,
    objc3_generic_predicate_fn predicate, void *context, int *out_any);
objc3_generic_collection_status objc3_generic_array_all(
    objc3_generic_array_t array, const objc3_value_ops *input_ops,
    objc3_generic_predicate_fn predicate, void *context, int *out_all);

/* Compare borrowed, initialized elements using a consistent total order.
 * Set out_order negative, zero or positive. Context is borrowed for the call.
 * Callbacks run outside locks and must not throw or mutate the input slots. */
typedef objc3_service_status (*objc3_generic_compare_fn)(
    const void *left, const void *right, void *context, int *out_order);

/* Stable sorting compares one pinned version. In-place sort preserves views
 * when already ordered and checks for competing edits before publication.
 * Sorted and gather return independent arrays requiring release. */
objc3_generic_collection_status objc3_generic_array_sort(
    objc3_generic_array_t array, objc3_generic_compare_fn compare, void *context);
objc3_generic_collection_status objc3_generic_array_sorted(
    objc3_generic_array_t array, objc3_generic_compare_fn compare, void *context,
    objc3_generic_array_t *out_array);
/* Query length with NULL indices and zero capacity. On success, indices[i]
 * names the original position of sorted element i. Short buffers and failed
 * comparisons leave indices untouched. Gather accepts repeats and subsets. */
objc3_generic_collection_status objc3_generic_array_sorted_indices(
    objc3_generic_array_t array, objc3_generic_compare_fn compare, void *context,
    uint64_t *indices, uint64_t capacity, uint64_t *out_count);
objc3_generic_collection_status objc3_generic_array_gather(
    objc3_generic_array_t array, const uint64_t *indices, uint64_t count,
    objc3_generic_array_t *out_array);
/* Binary search requires an array already sorted by compare. On a miss,
 * start is the insertion position and count is zero. */
objc3_generic_collection_status objc3_generic_array_equal_range(
    objc3_generic_array_t array, const void *key, objc3_generic_compare_fn compare,
    void *context, uint64_t *out_start, uint64_t *out_count);

/* Arrays keep immutable 32-element chunks behind a persistent index. Append
 * and set copy at most 32 payloads and one three-node metadata path; readers
 * retain their original snapshot until completion. Range edits share unchanged
 * aligned chunks and copy inserted or shifted payloads and edge chunks.
 * Publication checks the captured generation. Callbacks and retired-payload
 * destruction run outside runtime locks. */
/* Snapshot creates an independently mutable handle sharing immutable storage.
 * Release it with objc3_generic_array_release. Requires a copyable descriptor.
 * Range edits borrow elements using the same stride as create. Empty edits
 * preserve the generation. Failed copies never publish a partial change. */
objc3_generic_collection_status objc3_generic_array_snapshot(
    objc3_generic_array_t array, objc3_generic_array_t *out_snapshot);
/* Range snapshots and concatenations return independent arrays. Two-array
 * operations require matching layouts and callbacks. Read both inputs before
 * editing, even for overlapping ranges of the same array. Complete aligned
 * chunks are shared. Copy failures leave the destination unchanged. */
objc3_generic_collection_status objc3_generic_array_snapshot_range(
    objc3_generic_array_t array, uint64_t start, uint64_t count,
    objc3_generic_array_t *out_snapshot);
objc3_generic_collection_status objc3_generic_array_concat(
    objc3_generic_array_t left, objc3_generic_array_t right,
    objc3_generic_array_t *out_array);
objc3_generic_collection_status objc3_generic_array_append_array(
    objc3_generic_array_t array, objc3_generic_array_t source);
objc3_generic_collection_status objc3_generic_array_replace_from(
    objc3_generic_array_t array, uint64_t start, uint64_t removed,
    objc3_generic_array_t source, uint64_t offset, uint64_t count);
objc3_generic_collection_status objc3_generic_array_replace_range(
    objc3_generic_array_t array, uint64_t start, uint64_t removed,
    const void *elements, uint64_t count);
objc3_generic_collection_status objc3_generic_array_append_many(
    objc3_generic_array_t array, const void *elements, uint64_t count);
objc3_generic_collection_status objc3_generic_array_set(
    objc3_generic_array_t array, uint64_t index, const void *element);
objc3_generic_collection_status objc3_generic_array_append(
    objc3_generic_array_t array, const void *element);
objc3_generic_collection_status objc3_generic_array_remove(
    objc3_generic_array_t array, uint64_t index);
objc3_generic_collection_status objc3_generic_array_slice(
    objc3_generic_array_t array, uint64_t start, uint64_t count,
    objc3_generic_view_t *out_view);
objc3_generic_collection_status objc3_generic_view_release(
    objc3_generic_view_t view);
objc3_generic_collection_status objc3_generic_view_count(
    objc3_generic_view_t view, uint64_t *out_count);
objc3_generic_collection_status objc3_generic_view_get(
    objc3_generic_view_t view, uint64_t index, void *out_element);
objc3_generic_collection_status objc3_generic_array_iterator(
    objc3_generic_array_t array, objc3_generic_iterator_t *out_iterator);
objc3_generic_collection_status objc3_generic_iterator_release(
    objc3_generic_iterator_t iterator);
/* has_value explicitly distinguishes exhaustion from a present zero/null
 * payload. out_element is initialized only when has_value becomes one. */
objc3_generic_collection_status objc3_generic_iterator_next(
    objc3_generic_iterator_t iterator, int *out_has_value, void *out_element);

#ifdef __cplusplus
}
#endif
#endif
