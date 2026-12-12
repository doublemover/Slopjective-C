#ifndef OBJC3_RUNTIME_STDLIB_COLLECTION_VALUE_OPS_H
#define OBJC3_RUNTIME_STDLIB_COLLECTION_VALUE_OPS_H

#include "runtime/public/generic_collection_service.h"
#include <span>

namespace objc3c::runtime::stdlib_runtime {
// The caller pins the sources until this transaction completes.
objc3_generic_collection_status CopyToArray(const objc3_value_ops &ops,
    std::span<const void *const> sources, objc3_generic_array_t *out);

// Owners can be shared only when both collections agree on their layout
// and every operation that can later observe or destroy the payload.
inline bool SameOperations(const objc3_value_ops &a, const objc3_value_ops &b) {
  return a.version == b.version && a.payload_size == b.payload_size &&
         a.payload_alignment == b.payload_alignment && a.copy_init == b.copy_init &&
         a.move_init == b.move_init && a.destroy == b.destroy;
}
}  // namespace objc3c::runtime::stdlib_runtime

#endif
