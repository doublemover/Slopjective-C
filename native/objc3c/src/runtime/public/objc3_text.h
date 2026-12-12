#ifndef OBJC3_RUNTIME_PUBLIC_OBJC3_TEXT_H
#define OBJC3_RUNTIME_PUBLIC_OBJC3_TEXT_H

#include "objc3_stdlib_status.h"

#ifdef __cplusplus
extern "C" {
#endif

// Typed opaque v2 domains. Values are opaque identities and are never native
// Objective-C object IDs or dereferenceable user pointers.
typedef struct objc3_text_v2_opaque *objc3_text_v2_t;
typedef struct objc3_text_builder_v2_opaque *objc3_text_builder_v2_t;

// Checked UTF-8 operations use byte lengths and byte offsets explicitly.
// Text inputs must be valid UTF-8; embedded NUL is ordinary data.
int objc3_runtime_stdlib_text_v2_create_utf8_checked(
    const char *bytes, uint64_t byte_count, objc3_text_v2_t *out_text);
// Imported metadata is checked against the decoded bytes before a token is
// published. Rejected scalar counts cannot consume permanent token capacity.
int objc3_runtime_stdlib_text_v2_create_utf8_record_checked(
    const char *bytes, uint64_t byte_count, uint64_t scalar_count,
    objc3_text_v2_t *out_text);
int objc3_runtime_stdlib_text_v2_retain_checked(objc3_text_v2_t text,
                                                 objc3_text_v2_t *out_text);
int objc3_runtime_stdlib_text_v2_release_checked(objc3_text_v2_t text);
// Exact lexicographic Unicode scalar ordering (-1, 0, 1). Embedded NUL
// participates. No normalization, case folding or locale comparison.
int objc3_runtime_stdlib_text_v2_compare(
    objc3_text_v2_t left, objc3_text_v2_t right, int *out_order);
int objc3_runtime_stdlib_text_v2_byte_count_checked(objc3_text_v2_t text,
                                                     uint64_t *out_count);
int objc3_runtime_stdlib_text_v2_byte_at_checked(objc3_text_v2_t text,
                                                  uint64_t index,
                                                  uint8_t *out_byte);
int objc3_runtime_stdlib_text_v2_scalar_count_checked(objc3_text_v2_t text,
                                                       uint64_t *out_count);
// A scalar range may be empty at the end. Byte offsets refer to the original
// UTF-8 bytes, including embedded NUL. Both outputs are zero on range errors.
int objc3_runtime_stdlib_text_v2_scalar_range_bytes(
    objc3_text_v2_t text, uint64_t start_scalar, uint64_t scalar_count,
    uint64_t *out_start_byte, uint64_t *out_byte_count);
// The byte offset must be a scalar boundary. The end maps to the scalar count.
int objc3_runtime_stdlib_text_v2_scalar_index_at_byte(
    objc3_text_v2_t text, uint64_t byte_offset, uint64_t *out_scalar_index);
int objc3_runtime_stdlib_text_v2_scalar_at_checked(
    objc3_text_v2_t text, uint64_t index, uint32_t *out_scalar);
// Borrow the immutable bytes synchronously, without copying. The pointer is
// non-null even for empty ranges and is valid only during the call. Use the
// length, since bytes may contain NUL and have no guaranteed terminator.
// On success the visitor runs once and its status is returned unchanged.
// Invalid arguments, handles and ranges never invoke the visitor.
typedef int (*objc3_text_v2_utf8_visitor)(const char *bytes, uint64_t byte_count,
                                          void *context);
int objc3_runtime_stdlib_text_v2_with_utf8(
    objc3_text_v2_t text, objc3_text_v2_utf8_visitor visitor, void *context);
int objc3_runtime_stdlib_text_v2_with_scalars_utf8(
    objc3_text_v2_t text, uint64_t start_scalar, uint64_t scalar_count,
    objc3_text_v2_utf8_visitor visitor, void *context);
// Copy a complete range without a terminator. Pass NULL and zero capacity to
// query the size. An undersized buffer is untouched and returns the required
// count with CAPACITY_EXCEEDED.
int objc3_runtime_stdlib_text_v2_copy_scalars_utf8(
    objc3_text_v2_t text, uint64_t start_scalar, uint64_t scalar_count,
    char *destination, uint64_t capacity, uint64_t *out_byte_count);
// Insert with scalar_count == 0, erase with an empty replacement. The result
// owns a new snapshot. The source and replacement may be the same handle.
int objc3_runtime_stdlib_text_v2_replace_scalars(
    objc3_text_v2_t text, uint64_t start_scalar, uint64_t scalar_count,
    objc3_text_v2_t replacement, objc3_text_v2_t *out_text);
int objc3_runtime_stdlib_text_v2_slice_scalars(
    objc3_text_v2_t text, uint64_t start_scalar, uint64_t scalar_count,
    objc3_text_v2_t *out_text);
// Scalar-index search only reports matches whose beginning and end are UTF-8
// scalar boundaries. start_scalar and the returned index count Unicode scalar
// values, not bytes or grapheme clusters. The needle must be valid UTF-8.
// Empty needles match start_scalar, including the end of the text. A start
// beyond the scalar count returns OUT_OF_BOUNDS; no match returns OK/found=0.
int objc3_runtime_stdlib_text_v2_find_scalars(
    objc3_text_v2_t text, const char *needle_utf8, uint64_t needle_byte_count,
    uint64_t start_scalar, int *out_found, uint64_t *out_scalar_index);
int objc3_runtime_stdlib_text_v2_find_bytes(
    objc3_text_v2_t text, const char *needle, uint64_t needle_byte_count,
    uint64_t start_byte, int *out_found, uint64_t *out_byte_index);
// Count and replace exact, nonoverlapping matches from left to right. Empty
// needles are invalid. Replacement bytes are never searched again.
int objc3_runtime_stdlib_text_v2_count_matches(
    objc3_text_v2_t text, objc3_text_v2_t needle, uint64_t *out_count);
// Coordinates are Unicode scalars in the original text. No retained owners.
// Pass NULL and zero capacity to query the required count. Short buffers
// remain untouched and return CAPACITY_EXCEEDED with the required count.
typedef struct objc3_text_range_v2 {
  uint64_t start;
  uint64_t count;
} objc3_text_range_v2_t;

// Nonempty literal needles match left to right without overlap. Splitting
// preserves empty fields, including the final field after a trailing delimiter.
int objc3_runtime_stdlib_text_v2_match_ranges(
    objc3_text_v2_t text, objc3_text_v2_t needle, objc3_text_range_v2_t *ranges,
    uint64_t capacity, uint64_t *out_count);
int objc3_runtime_stdlib_text_v2_split_ranges(
    objc3_text_v2_t text, objc3_text_v2_t delimiter, objc3_text_range_v2_t *ranges,
    uint64_t capacity, uint64_t *out_count);
// Same empty-field rules. CRLF is one break. Single CR, LF, NEL, LS and PS
// are breaks. Returned ranges exclude the line terminators.
int objc3_runtime_stdlib_text_v2_line_ranges(
    objc3_text_v2_t text, objc3_text_range_v2_t *ranges,
    uint64_t capacity, uint64_t *out_count);
// Join up to 1,048,577 ranges in caller order into one independently owned
// text. Ranges may repeat or overlap. Zero ranges produce an empty text.
int objc3_runtime_stdlib_text_v2_join_ranges(
    objc3_text_v2_t text, const objc3_text_range_v2_t *ranges, uint64_t count,
    objc3_text_v2_t separator, objc3_text_v2_t *out_text);

int objc3_runtime_stdlib_text_v2_replace_all(
    objc3_text_v2_t text, objc3_text_v2_t needle, objc3_text_v2_t replacement,
    objc3_text_v2_t *out_text);
int objc3_runtime_stdlib_text_v2_concat(
    objc3_text_v2_t left, objc3_text_v2_t right,
    objc3_text_v2_t *out_text);
int objc3_runtime_stdlib_text_builder_v2_create(
    objc3_text_builder_v2_t *out_builder);
int objc3_runtime_stdlib_text_builder_v2_append_utf8(
    objc3_text_builder_v2_t builder, const char *bytes, uint64_t byte_count);
// Appends one Unicode scalar, encoded as UTF-8. Surrogates and out-of-range
// code points return INVALID_ARGUMENT without changing the builder.
int objc3_runtime_stdlib_text_builder_v2_append_scalar(
    objc3_text_builder_v2_t builder, uint32_t scalar);
// Append an existing range atomically without creating an intermediate slice.
int objc3_runtime_stdlib_text_builder_v2_append_scalars(
    objc3_text_builder_v2_t builder, objc3_text_v2_t text,
    uint64_t start_scalar, uint64_t scalar_count);
int objc3_runtime_stdlib_text_builder_v2_append_text(
    objc3_text_builder_v2_t builder, objc3_text_v2_t text);
// Finish produces an independent text snapshot and preserves builder contents.
// Reset clears those contents. Both operations leave the builder reusable.
int objc3_runtime_stdlib_text_builder_v2_finish(
    objc3_text_builder_v2_t builder, objc3_text_v2_t *out_text);
int objc3_runtime_stdlib_text_builder_v2_reset(
    objc3_text_builder_v2_t builder);
int objc3_runtime_stdlib_text_builder_v2_release(
    objc3_text_builder_v2_t builder);


#ifdef __cplusplus
}
#endif
#endif
