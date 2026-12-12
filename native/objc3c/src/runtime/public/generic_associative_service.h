#ifndef OBJC3_RUNTIME_STDLIB_GENERIC_ASSOCIATIVE_SERVICE_H
#define OBJC3_RUNTIME_STDLIB_GENERIC_ASSOCIATIVE_SERVICE_H

#include "generic_collection_service.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct objc3_generic_map_opaque *objc3_generic_map_t;
typedef struct objc3_generic_set_opaque *objc3_generic_set_t;
typedef struct objc3_generic_associative_iterator_opaque
    *objc3_generic_associative_iterator_t;

typedef objc3_service_status (*objc3_generic_hash_fn)(const void *key,
                                                       uint64_t *out_hash);
typedef objc3_service_status (*objc3_generic_equal_fn)(const void *left,
    const void *right, int *out_equal);

/* The descriptor and callback code must outlive the map/set and its iterators.
 * Hash must be stable for an initialized key. Equal keys must have equal hashes.
 * Callbacks do not throw across this C ABI. */
typedef struct objc3_generic_map_descriptor {
  uint32_t struct_size;
  uint32_t version;
  objc3_value_ops key_ops;
  objc3_value_ops value_ops;
  objc3_generic_hash_fn hash;
  objc3_generic_equal_fn equal;
} objc3_generic_map_descriptor;

typedef struct objc3_generic_set_descriptor {
  uint32_t struct_size;
  uint32_t version;
  objc3_value_ops key_ops;
  objc3_generic_hash_fn hash;
  objc3_generic_equal_fn equal;
} objc3_generic_set_descriptor;

#define OBJC3_GENERIC_ASSOCIATIVE_DESCRIPTOR_VERSION 1u

/* Runtime-owned immutable descriptors for nonnull objc3_text_v2_t slots.
 * Pass addresses of handles. Copies retain, moves transfer, destruction
 * releases. Keys compare exact UTF-8 contents. Hashes are for lookup only.
 * Use the map descriptor by value to substitute a different value_ops. */
const objc3_value_ops *objc3_generic_text_value_ops(void);
const objc3_generic_map_descriptor *objc3_generic_text_map_descriptor(void);
const objc3_generic_set_descriptor *objc3_generic_text_set_descriptor(void);

/* Runtime-owned descriptors for signed integers. Maps initially use the
 * same type for keys and values. Copy the descriptor and change value_ops
 * to store a different value type. Built-in integer and text key operations
 * maintain a hash index alongside insertion order. */
const objc3_value_ops *objc3_generic_i32_value_ops(void);
const objc3_generic_map_descriptor *objc3_generic_i32_map_descriptor(void);
const objc3_generic_set_descriptor *objc3_generic_i32_set_descriptor(void);
const objc3_value_ops *objc3_generic_i64_value_ops(void);
const objc3_generic_map_descriptor *objc3_generic_i64_map_descriptor(void);
const objc3_generic_set_descriptor *objc3_generic_i64_set_descriptor(void);

/* Ascending order callbacks for arrays using the corresponding built-in
 * value operations. Context is ignored. Text compares Unicode scalar order. */
objc3_service_status objc3_generic_i32_compare(
    const void *left, const void *right, void *context, int *out_order);
objc3_service_status objc3_generic_i64_compare(
    const void *left, const void *right, void *context, int *out_order);
objc3_service_status objc3_generic_text_compare(
    const void *left, const void *right, void *context, int *out_order);

/* Read both arrays at one instant. Counts and descriptors must match.
 * The first occurrence fixes a key's position, the last supplies its value.
 * Paired extraction returns two independently owned arrays from one map
 * version. Output slots must be distinct. Failure returns no partial pair. */
objc3_generic_collection_status objc3_generic_map_from_arrays(
    const objc3_generic_map_descriptor *descriptor, objc3_generic_array_t keys,
    objc3_generic_array_t values, objc3_generic_map_t *out_map);
objc3_generic_collection_status objc3_generic_map_entries(
    objc3_generic_map_t map, objc3_generic_array_t *out_keys,
    objc3_generic_array_t *out_values);
/* Deduplicate or count a pinned array in first-occurrence order. Frequency
 * maps use the supplied key operations and signed 64-bit counts. */
objc3_generic_collection_status objc3_generic_set_from_array(
    const objc3_generic_set_descriptor *descriptor, objc3_generic_array_t array,
    objc3_generic_set_t *out_set);
objc3_generic_collection_status objc3_generic_array_frequencies(
    const objc3_generic_set_descriptor *descriptor, objc3_generic_array_t array,
    objc3_generic_map_t *out_map);

/* Each read uses one immutable version. Keys, values and set elements
 * follow iteration order. Lookup preserves input order and duplicates.
 * Missing keys return NOT_FOUND without publishing an array. Release each
 * successful result with objc3_generic_array_release. */
objc3_generic_collection_status objc3_generic_map_keys(
    objc3_generic_map_t map, objc3_generic_array_t *out_keys);
objc3_generic_collection_status objc3_generic_map_values(
    objc3_generic_map_t map, objc3_generic_array_t *out_values);
objc3_generic_collection_status objc3_generic_set_elements(
    objc3_generic_set_t set, objc3_generic_array_t *out_elements);
objc3_generic_collection_status objc3_generic_map_lookup_many(
    objc3_generic_map_t map, const void *keys, uint64_t count,
    objc3_generic_array_t *out_values);
/* Write one byte per query (0 or 1). Inputs use descriptor stride.
 * No output bytes change on failure. NULL spans are valid for zero queries. */
objc3_generic_collection_status objc3_generic_map_contains_many(
    objc3_generic_map_t map, const void *keys, uint64_t count, uint8_t *out_flags);
objc3_generic_collection_status objc3_generic_set_contains_many(
    objc3_generic_set_t set, const void *keys, uint64_t count, uint8_t *out_flags);

/* Independent results share immutable payloads. Both input descriptors must
 * use the same layout and callbacks, including hash and equality. Preserve
 * surviving left keys in order, then append right-only keys in order for
 * union, symmetric difference and merge. Merge takes the right value on
 * conflict. Neither input is modified. Release the result separately. */
objc3_generic_collection_status objc3_generic_set_union(
    objc3_generic_set_t left, objc3_generic_set_t right,
    objc3_generic_set_t *out);
objc3_generic_collection_status objc3_generic_set_intersection(
    objc3_generic_set_t left, objc3_generic_set_t right,
    objc3_generic_set_t *out);
objc3_generic_collection_status objc3_generic_set_difference(
    objc3_generic_set_t left, objc3_generic_set_t right,
    objc3_generic_set_t *out);
objc3_generic_collection_status objc3_generic_set_symmetric_difference(
    objc3_generic_set_t left, objc3_generic_set_t right,
    objc3_generic_set_t *out);
objc3_generic_collection_status objc3_generic_map_merge(
    objc3_generic_map_t left, objc3_generic_map_t right,
    objc3_generic_map_t *out);

objc3_generic_collection_status objc3_generic_map_create_empty(
    const objc3_generic_map_descriptor *descriptor,
    objc3_generic_map_t *out_map);
/* Keys and values are separate contiguous spans, each using its own descriptor
 * stride. Creation applies insert semantics in source order and publishes only
 * a complete record. Each distinct key is copied once; each input map value is
 * copied once (last duplicate value wins in the first key slot). Set duplicates
 * do not copy payloads. Strict hash-coherence diagnosis retains pairwise key
 * equality work in the worst case; these are ownership-copy bounds, not a
 * promise of linear total construction time. Callbacks run without runtime locks. */
objc3_generic_collection_status objc3_generic_map_create(
    const objc3_generic_map_descriptor *descriptor, const void *keys,
    const void *values, uint64_t count, objc3_generic_map_t *out_map);
/* Snapshots share immutable payloads until edited and own an independent
 * generation. Descriptors must be copyable. Batch spans use create strides.
 * A successful batch publishes once. Counts report distinct new or removed
 * keys, excluding replacements. Errors leave counts zero. */
objc3_generic_collection_status objc3_generic_map_snapshot(
    objc3_generic_map_t source, objc3_generic_map_t *out);
objc3_generic_collection_status objc3_generic_map_insert_many(
    objc3_generic_map_t handle, const void *keys, const void *values,
    uint64_t count, uint64_t *out_inserted);
objc3_generic_collection_status objc3_generic_map_remove_many(
    objc3_generic_map_t handle, const void *keys,
    uint64_t count, uint64_t *out_removed);
objc3_generic_collection_status objc3_generic_map_retain(
    objc3_generic_map_t map, objc3_generic_map_t *out_map);
objc3_generic_collection_status objc3_generic_map_release(
    objc3_generic_map_t map);
objc3_generic_collection_status objc3_generic_map_count(
    objc3_generic_map_t map, uint64_t *out_count);
/* inserted is one for a new key, zero for replacement. Duplicate replacement
 * keeps the original key slot and insertion order. */
objc3_generic_collection_status objc3_generic_map_insert(
    objc3_generic_map_t map, const void *key, const void *value,
    int *out_inserted);
objc3_generic_collection_status objc3_generic_map_lookup(
    objc3_generic_map_t map, const void *key, int *out_has_value,
    void *out_value);
/* out_has_value reports membership even if copying the found payload fails;
 * status describes that copy failure and out_value remains uninitialized. */
objc3_generic_collection_status objc3_generic_map_remove(
    objc3_generic_map_t map, const void *key, int *out_removed);
objc3_generic_collection_status objc3_generic_map_iterator(
    objc3_generic_map_t map, objc3_generic_associative_iterator_t *out_iterator);

objc3_generic_collection_status objc3_generic_set_create_empty(
    const objc3_generic_set_descriptor *descriptor,
    objc3_generic_set_t *out_set);
objc3_generic_collection_status objc3_generic_set_create(
    const objc3_generic_set_descriptor *descriptor, const void *values,
    uint64_t count, objc3_generic_set_t *out_set);
/* Snapshots share immutable payloads until edited and own an independent
 * generation. Descriptors must be copyable. Batch spans use create strides.
 * A successful batch publishes once. Counts report distinct new or removed
 * keys, excluding replacements. Errors leave counts zero. */
objc3_generic_collection_status objc3_generic_set_snapshot(
    objc3_generic_set_t source, objc3_generic_set_t *out);
objc3_generic_collection_status objc3_generic_set_insert_many(
    objc3_generic_set_t handle, const void *keys,
    uint64_t count, uint64_t *out_inserted);
objc3_generic_collection_status objc3_generic_set_remove_many(
    objc3_generic_set_t handle, const void *keys,
    uint64_t count, uint64_t *out_removed);
objc3_generic_collection_status objc3_generic_set_retain(
    objc3_generic_set_t set, objc3_generic_set_t *out_set);
objc3_generic_collection_status objc3_generic_set_release(
    objc3_generic_set_t set);
objc3_generic_collection_status objc3_generic_set_count(
    objc3_generic_set_t set, uint64_t *out_count);
objc3_generic_collection_status objc3_generic_set_insert(
    objc3_generic_set_t set, const void *value, int *out_inserted);
objc3_generic_collection_status objc3_generic_set_contains(
    objc3_generic_set_t set, const void *value, int *out_contains);
objc3_generic_collection_status objc3_generic_set_remove(
    objc3_generic_set_t set, const void *value, int *out_removed);
objc3_generic_collection_status objc3_generic_set_iterator(
    objc3_generic_set_t set, objc3_generic_associative_iterator_t *out_iterator);

objc3_generic_collection_status objc3_generic_associative_iterator_release(
    objc3_generic_associative_iterator_t iterator);
/* Map iterators initialize both outputs; set iterators initialize only key.
 * For zero-sized payloads the corresponding output may be null. */
objc3_generic_collection_status objc3_generic_associative_iterator_next(
    objc3_generic_associative_iterator_t iterator, int *out_has_value,
    void *out_key, void *out_value);

#ifdef __cplusplus
}
#endif
#endif
