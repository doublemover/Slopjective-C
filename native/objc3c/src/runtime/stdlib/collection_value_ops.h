#ifndef OBJC3_RUNTIME_STDLIB_COLLECTION_VALUE_OPS_H
#define OBJC3_RUNTIME_STDLIB_COLLECTION_VALUE_OPS_H

#include "runtime/public/objc3_runtime_services.h"

namespace objc3c::runtime::stdlib_runtime {
// Owners can be shared only when both collections agree on their layout
// and every operation that can later observe or destroy the payload.
inline bool SameOperations(const objc3_value_ops &a, const objc3_value_ops &b) {
  return a.version == b.version && a.payload_size == b.payload_size &&
         a.payload_alignment == b.payload_alignment && a.copy_init == b.copy_init &&
         a.move_init == b.move_init && a.destroy == b.destroy;
}
}  // namespace objc3c::runtime::stdlib_runtime

#endif
