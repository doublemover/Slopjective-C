#ifndef OBJC3_TEXT_H
#define OBJC3_TEXT_H

#include "core.h"
#include <objc3c/runtime/objc3_text.h>

#define OBJC3_TEXT_MODULE_SEMVER_MAJOR 2u
#define OBJC3_TEXT_MODULE_SEMVER_MINOR 1u
#define OBJC3_TEXT_MODULE_SEMVER_PATCH 0u
#define OBJC3_TEXT_CAPABILITY_ID "objc3.cap.text"

/* Literal/imported metadata supplies both counts. Validate bytes and the
 * declared scalar shape before transferring ownership to the caller. */
static inline int objc3_text_from_utf8_record(const char *bytes,
    uint64_t byte_count, uint64_t scalar_count, objc3_text_v2_t *out_text) {
  return objc3_runtime_stdlib_text_v2_create_utf8_record_checked(
      bytes, byte_count, scalar_count, out_text);
}

/* Prefix counts are Unicode scalar counts, never byte or grapheme counts.
 * The result owns an independent immutable snapshot. */
static inline int objc3_text_prefix(objc3_text_v2_t text, uint64_t requested,
                                   objc3_text_v2_t *out_text) {
  uint64_t count = 0;
  if (!out_text) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_text = (objc3_text_v2_t)0;
  int status = objc3_runtime_stdlib_text_v2_scalar_count_checked(text, &count);
  if (status != OBJC3_STDLIB_V2_OK) return status;
  return objc3_runtime_stdlib_text_v2_slice_scalars(
      text, 0, requested < count ? requested : count, out_text);
}

/* Suffix and drop operations clamp large requests to the scalar count. */
static inline int objc3_text_suffix(objc3_text_v2_t text, uint64_t requested,
                                   objc3_text_v2_t *out_text) {
  if (!out_text) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_text = (objc3_text_v2_t)0;
  uint64_t count = 0;
  int status = objc3_runtime_stdlib_text_v2_scalar_count_checked(text, &count);
  if (status != OBJC3_STDLIB_V2_OK) return status;
  uint64_t length = requested < count ? requested : count;
  return objc3_runtime_stdlib_text_v2_slice_scalars(text, count - length, length, out_text);
}

static inline int objc3_text_drop_first(objc3_text_v2_t text, uint64_t requested,
                                       objc3_text_v2_t *out_text) {
  if (!out_text) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_text = (objc3_text_v2_t)0;
  uint64_t count = 0;
  int status = objc3_runtime_stdlib_text_v2_scalar_count_checked(text, &count);
  if (status != OBJC3_STDLIB_V2_OK) return status;
  uint64_t start = requested < count ? requested : count;
  return objc3_runtime_stdlib_text_v2_slice_scalars(text, start, count - start, out_text);
}

static inline int objc3_text_drop_last(objc3_text_v2_t text, uint64_t requested,
                                      objc3_text_v2_t *out_text) {
  if (!out_text) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_text = (objc3_text_v2_t)0;
  uint64_t count = 0;
  int status = objc3_runtime_stdlib_text_v2_scalar_count_checked(text, &count);
  if (status != OBJC3_STDLIB_V2_OK) return status;
  return objc3_runtime_stdlib_text_v2_slice_scalars(
      text, 0, requested < count ? count - requested : 0, out_text);
}

#endif
