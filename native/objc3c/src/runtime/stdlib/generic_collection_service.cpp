#include "runtime/public/generic_collection_service.h"

#include "runtime/stdlib/collection_value_ops.h"
#include "runtime/stdlib/opaque_service_storage.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <limits>
#include <memory>
#include <mutex>
#include <new>
#include <utility>
#include <vector>

namespace storage = objc3c::runtime::stdlib_runtime;
namespace {
using Status = objc3_generic_collection_status;
constexpr std::uint32_t kArrayKind = 0x47434131U;
constexpr std::uint32_t kViewKind = 0x47435631U;
constexpr std::uint32_t kIteratorKind = 0x47434931U;
constexpr std::uint64_t kMaxElements = 1U << 20;

bool IsAligned(const void *pointer, std::size_t alignment) {
  return pointer != nullptr &&
      (reinterpret_cast<std::uintptr_t>(pointer) & (alignment - 1)) == 0;
}

std::size_t ElementStride(const objc3_value_ops &ops) {
  const auto size = static_cast<std::size_t>(ops.payload_size);
  const auto alignment = static_cast<std::size_t>(ops.payload_alignment);
  const auto effective_size = std::max<std::size_t>(1, size);
  if (effective_size > std::numeric_limits<std::size_t>::max() - (alignment - 1))
    return 0;
  const auto remainder = effective_size % alignment;
  return remainder == 0 ? effective_size : effective_size + alignment - remainder;
}

constexpr std::size_t kChunkElements = 32;
constexpr unsigned kTreeLevel = 2;
constexpr std::size_t kBranchSlots = 32;
static_assert(kMaxElements == (1u << 20));
#ifdef OBJC3_GENERIC_ARRAY_STORAGE_TESTING
std::atomic<std::uint64_t> metadata_slots_copied{0};
std::atomic<std::uint64_t> nodes_allocated{0};
std::atomic<std::uint64_t> chunks_allocated{0};
#endif

struct Chunk final {
  objc3_value_ops ops{};
  std::size_t stride = 1;
  std::size_t alignment = alignof(std::max_align_t);
  std::size_t initialized = 0;
  void *data = nullptr;
  ~Chunk() noexcept {
    if (!data) return;
    for (std::size_t i = initialized; i > 0; --i) {
      try { ops.destroy(static_cast<std::byte *>(data) + (i - 1) * stride); }
      catch (...) {}
    }
    ::operator delete(data, std::align_val_t(alignment));
  }
  void *At(std::size_t index) const {
    return static_cast<std::byte *>(data) + index * stride;
  }
};
std::shared_ptr<Chunk> AllocateChunk(const objc3_value_ops &ops, std::size_t count) {
  auto chunk = std::make_shared<Chunk>();
  chunk->ops = ops;
  chunk->stride = ElementStride(ops);
  chunk->alignment = std::max<std::size_t>(alignof(std::max_align_t), ops.payload_alignment);
  if (!chunk->stride || count > std::numeric_limits<std::size_t>::max() / chunk->stride)
    return nullptr;
  chunk->data = ::operator new(count * chunk->stride,
                               std::align_val_t(chunk->alignment), std::nothrow);
  if (!chunk->data) return nullptr;
#ifdef OBJC3_GENERIC_ARRAY_STORAGE_TESTING
  ++chunks_allocated;
#endif
  return chunk;
}

// Three bounded levels index 32,768 immutable payload chunks. Publication never
// mutates a shared node/chunk: append/set replace one chunk and copy one path.
struct Node final {
  std::array<std::shared_ptr<Node>, kBranchSlots> children{};
  std::array<std::shared_ptr<Chunk>, kBranchSlots> chunks{};
};
std::shared_ptr<Node> NewNode(const std::shared_ptr<Node> &source = {}) {
#ifdef OBJC3_GENERIC_ARRAY_STORAGE_TESTING
  ++nodes_allocated;
  if (source) metadata_slots_copied += 2 * kBranchSlots;
#endif
  return source ? std::make_shared<Node>(*source) : std::make_shared<Node>();
}
std::size_t Slot(std::size_t chunk, unsigned level) {
  return (chunk >> (5 * level)) & (kBranchSlots - 1);
}
void PutUnpublishedChunk(std::shared_ptr<Node> &node, unsigned level,
                         std::size_t index, std::shared_ptr<Chunk> chunk) {
  if (!node) node = NewNode();
  if (!level) { node->chunks[Slot(index, 0)] = std::move(chunk); return; }
  PutUnpublishedChunk(node->children[Slot(index, level)], level - 1, index,
                      std::move(chunk));
}
std::shared_ptr<Node> ReplaceChunk(const std::shared_ptr<Node> &source,
                                  unsigned level, std::size_t index,
                                  const std::shared_ptr<Chunk> &chunk) {
  auto node = NewNode(source);
  if (!level) node->chunks[Slot(index, 0)] = chunk;
  else node->children[Slot(index, level)] = ReplaceChunk(
      source ? source->children[Slot(index, level)] : nullptr,
      level - 1, index, chunk);
  return node;
}
struct Buffer final {
  objc3_value_ops ops{};
  std::size_t stride = 1;
  std::size_t alignment = alignof(std::max_align_t);
  std::size_t count = 0;
  std::shared_ptr<Node> root;
  const std::shared_ptr<Chunk> &ChunkAt(std::size_t index) const {
    const Node *node = root.get();
    for (unsigned level = kTreeLevel; level; --level)
      node = node->children[Slot(index / kChunkElements, level)].get();
    return node->chunks[Slot(index / kChunkElements, 0)];
  }
  void *At(std::size_t index) const { return ChunkAt(index)->At(index % kChunkElements); }
  void MarkInitialized(std::size_t index) { ++ChunkAt(index)->initialized; }
};
std::shared_ptr<Buffer> AllocateBuffer(const objc3_value_ops &ops, std::size_t count) {
  auto result = std::make_shared<Buffer>();
  result->ops = ops;
  result->stride = ElementStride(ops);
  if (!result->stride || count > std::numeric_limits<std::size_t>::max() / result->stride)
    return nullptr;
  result->alignment = std::max<std::size_t>(alignof(std::max_align_t), ops.payload_alignment);
  result->count = count;
  for (std::size_t start = 0; start < count; start += kChunkElements) {
    auto chunk = AllocateChunk(ops, std::min(kChunkElements, count - start));
    if (!chunk) return nullptr;
    PutUnpublishedChunk(result->root, kTreeLevel, start / kChunkElements, std::move(chunk));
  }
  return result;
}

Status CopyElement(const objc3_value_ops &ops, void *destination,
                   const void *source) {
  const auto alignment = static_cast<std::size_t>(ops.payload_alignment);
  if (!IsAligned(destination, alignment))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  if (!source && ops.payload_size != 0)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  if (source && !IsAligned(source, alignment))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  void *zero_source = nullptr;
  if (!source) {
    zero_source = ::operator new(1, std::align_val_t(alignment), std::nothrow);
    if (!zero_source) return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
    std::memset(zero_source, 0, 1);
    source = zero_source;
  }
  Status result = OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  try {
    const auto status = ops.copy_init(destination, source);
    result = status == OBJC3_SERVICE_OK
        ? OBJC3_GENERIC_COLLECTION_OK
        : status == OBJC3_SERVICE_OUT_OF_MEMORY
            ? OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY
            : OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  }
  catch (...) {
    if (zero_source) ::operator delete(zero_source,
        std::align_val_t(alignment));
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  }
  if (zero_source) ::operator delete(zero_source,
      std::align_val_t(alignment));
  return result;
}

Status ValidateOps(const objc3_value_ops *ops, bool require_copy) {
  if (!ops || ops->struct_size < sizeof(objc3_value_ops))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  if (ops->version != OBJC3_VALUE_OPS_VERSION)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  if (ops->payload_alignment == 0 ||
      (ops->payload_alignment & (ops->payload_alignment - 1)) != 0 ||
      ops->payload_alignment > std::numeric_limits<std::size_t>::max() ||
      ops->payload_size > std::numeric_limits<std::size_t>::max() ||
      (require_copy && !ops->copy_init) || !ops->move_init || !ops->destroy)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  return OBJC3_GENERIC_COLLECTION_OK;
}

struct Array final {
  std::mutex mutex;
  std::shared_ptr<Buffer> buffer;
  std::uint64_t generation = 0;
};
struct View final {
  void *owner = nullptr;
  std::uint64_t generation = 0;
  std::size_t start = 0;
  std::size_t count = 0;
  ~View() {
    if (owner) {
      try { (void)ArrayStorage().Release(owner, kArrayKind); }
      catch (...) {}
    }
  }
  static storage::OpaqueServiceStorage<Array> &ArrayStorage();
};
struct Iterator final {
  std::mutex mutex;
  void *owner = nullptr;
  std::uint64_t generation = 0;
  std::size_t position = 0;
  ~Iterator() {
    if (owner) {
      try { (void)ArrayStorage().Release(owner, kArrayKind); }
      catch (...) {}
    }
  }
  static storage::OpaqueServiceStorage<Array> &ArrayStorage();
};

storage::OpaqueServiceStorage<Array> &ArrayStorage() {
  static storage::OpaqueServiceStorage<Array> value;
  return value;
}
storage::OpaqueServiceStorage<View> &ViewStorage() {
  static storage::OpaqueServiceStorage<View> value;
  return value;
}
storage::OpaqueServiceStorage<Iterator> &IteratorStorage() {
  static storage::OpaqueServiceStorage<Iterator> value;
  return value;
}
storage::OpaqueServiceStorage<Array> &View::ArrayStorage() { return ::ArrayStorage(); }
storage::OpaqueServiceStorage<Array> &Iterator::ArrayStorage() { return ::ArrayStorage(); }

template <typename T>
Status MapStatus(typename storage::OpaqueServiceStorage<T>::Status status) {
  using S = typename storage::OpaqueServiceStorage<T>::Status;
  switch (status) {
    case S::Ok: return OBJC3_GENERIC_COLLECTION_OK;
    case S::WrongKind: return OBJC3_GENERIC_COLLECTION_WRONG_KIND;
    case S::StaleHandle: return OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
    default: return OBJC3_GENERIC_COLLECTION_INVALID_HANDLE;
  }
}

Status InspectArray(const void *handle) {
  return MapStatus<Array>(ArrayStorage().Inspect(handle, kArrayKind));
}
Status InspectView(const void *handle) {
  return MapStatus<View>(ViewStorage().Inspect(handle, kViewKind));
}
Status InspectIterator(const void *handle) {
  return MapStatus<Iterator>(IteratorStorage().Inspect(handle, kIteratorKind));
}

Status RetainArrayOwner(void *owner) {
  if (ArrayStorage().Retain(owner, kArrayKind))
    return OBJC3_GENERIC_COLLECTION_OK;
  const Status status = InspectArray(owner);
  return status == OBJC3_GENERIC_COLLECTION_OK
      ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED : status;
}

Status BuildArray(const objc3_value_ops &ops, const void *elements,
                  std::size_t count, bool move, std::shared_ptr<Buffer> &out) {
  if (!move && !ops.copy_init) return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
  if (move && !ops.move_init) return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
  if (count && elements &&
      !IsAligned(elements, static_cast<std::size_t>(ops.payload_alignment)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  auto candidate = AllocateBuffer(ops, count);
  if (!candidate) return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
  void *zero_source = nullptr;
  if (count != 0 && ops.payload_size == 0 && elements == nullptr) {
    zero_source = ::operator new(1, std::align_val_t(candidate->alignment),
                                 std::nothrow);
    if (!zero_source) return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
    std::memset(zero_source, 0, 1);
  }
  const auto *source_bytes = static_cast<const std::byte *>(elements);
  const auto stride = candidate->stride;
  for (std::size_t i = 0; i < count; ++i) {
    const void *source = source_bytes ? source_bytes + i * stride : zero_source;
    Status status;
    try {
      if (move) {
        const auto move_status = ops.move_init(candidate->At(i),
            const_cast<void *>(source));
        status = move_status == OBJC3_SERVICE_OK
            ? OBJC3_GENERIC_COLLECTION_OK
            : move_status == OBJC3_SERVICE_OUT_OF_MEMORY
                ? OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY
                : OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
      } else {
        status = CopyElement(ops, candidate->At(i), source);
      }
    } catch (...) { status = OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
    if (status != OBJC3_GENERIC_COLLECTION_OK) {
      if (zero_source) ::operator delete(zero_source,
          std::align_val_t(candidate->alignment));
      return status;
    }
    candidate->MarkInitialized(i);
  }
  if (zero_source) ::operator delete(zero_source,
      std::align_val_t(candidate->alignment));
  out = std::move(candidate);
  return OBJC3_GENERIC_COLLECTION_OK;
}

Status Snapshot(Array &array, std::shared_ptr<Buffer> &buffer,
                std::uint64_t &generation) {
  std::lock_guard<std::mutex> lock(array.mutex);
  buffer = array.buffer;
  generation = array.generation;
  return buffer ? OBJC3_GENERIC_COLLECTION_OK
                : OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
}

Status Commit(Array &array, std::uint64_t expected,
              std::shared_ptr<Buffer> candidate) {
  std::shared_ptr<Buffer> retired;
  {
    std::lock_guard<std::mutex> lock(array.mutex);
    if (array.generation != expected)
      return OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION;
    if (array.generation == std::numeric_limits<std::uint64_t>::max())
      return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
    retired = std::move(array.buffer);
    array.buffer = std::move(candidate);
    ++array.generation;
  }
  retired.reset();
  return OBJC3_GENERIC_COLLECTION_OK;
}

Status CloneRange(const std::shared_ptr<Buffer> &source, std::uint64_t start,
                  std::uint64_t removed, const void *elements, std::uint64_t count,
                  std::shared_ptr<Buffer> &candidate,
                  const Buffer *donor = nullptr, std::uint64_t offset = 0) {
  if (donor) {
    if (!storage::SameOperations(source->ops, donor->ops))
      return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
    if (offset > donor->count || count > donor->count - offset)
      return OBJC3_GENERIC_COLLECTION_OUT_OF_BOUNDS;
  }
  if (start > source->count || removed > source->count - start)
    return OBJC3_GENERIC_COLLECTION_OUT_OF_BOUNDS;
  const auto retained = source->count - removed;
  if (count > kMaxElements - retained) return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
  if (!removed && !count) return OBJC3_GENERIC_COLLECTION_OK;
  const auto &ops = source->ops;
  if (!ops.copy_init) return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
  if (!donor && count && ((!elements && ops.payload_size) ||
                (elements && !IsAligned(elements, ops.payload_alignment))))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  const auto size = retained + count;
  if (size > std::numeric_limits<std::size_t>::max() / source->stride)
    return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
  const auto *bytes = static_cast<const std::byte *>(elements);
  candidate = std::make_shared<Buffer>(*source);
  candidate->root.reset();
  candidate->count = size;
  for (std::size_t begin = 0; begin < size; begin += kChunkElements) {
    const auto end = std::min<std::size_t>(begin + kChunkElements, size);
    // Reuse complete source chunks only. Retaining a truncated chunk would
    // keep removed owners alive and expose the wrong initialized count.
    const Buffer *origin = nullptr;
    std::size_t old = 0;
    if (end <= start || begin >= start + count) {
      origin = source.get();
      old = end <= start ? begin : begin - count + removed;
    } else if (donor && begin >= start && end <= start + count) {
      origin = donor;
      old = offset + (begin - start);
    }
    if (origin && old % kChunkElements == 0) {
      const auto &chunk = origin->ChunkAt(old);
      if (chunk->initialized == end - begin) {
        PutUnpublishedChunk(candidate->root, kTreeLevel, begin / kChunkElements, chunk);
        continue;
      }
    }
    auto chunk = AllocateChunk(ops, end - begin);
    if (!chunk) return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
    for (auto i = begin; i < end; ++i) {
      const void *from = nullptr;
      if (i < start) from = source->At(i);
      else if (i >= start + count) from = source->At(i - count + removed);
      else if (donor) from = donor->At(offset + (i - start));
      else if (bytes) from = bytes + (i - start) * source->stride;
      const auto status = CopyElement(ops, chunk->At(i - begin), from);
      if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
      ++chunk->initialized;
    }
    PutUnpublishedChunk(candidate->root, kTreeLevel, begin / kChunkElements, std::move(chunk));
  }
  return OBJC3_GENERIC_COLLECTION_OK;
}

Status CloneWithReplacement(const std::shared_ptr<Buffer> &source,
                            std::size_t replacement_index,
                            const void *replacement, bool append,
                            std::shared_ptr<Buffer> &candidate) {
  const auto &ops = source->ops;
  if (!ops.copy_init) return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
  const std::size_t new_count = source->count + (append ? 1 : 0);
  const auto changed_index = append ? source->count : replacement_index;
  const auto start = (changed_index / kChunkElements) * kChunkElements;
  const auto chunk_count = std::min(kChunkElements, new_count - start);
  auto chunk = AllocateChunk(ops, chunk_count);
  if (!chunk) return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
  for (std::size_t i = 0; i < chunk_count; ++i) {
    const auto index = start + i;
    const void *from = index == changed_index ? replacement : source->At(index);
    const Status status = CopyElement(ops, chunk->At(i), from);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    ++chunk->initialized;
  }
  candidate = std::make_shared<Buffer>(*source);
  candidate->count = new_count;
  candidate->root = ReplaceChunk(source->root, kTreeLevel,
                                  changed_index / kChunkElements, chunk);

  return OBJC3_GENERIC_COLLECTION_OK;
}

Status GetFromBuffer(const std::shared_ptr<Buffer> &buffer, std::size_t index,
                     void *out_element) {
  if (!out_element && buffer->ops.payload_size != 0)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  if (index >= buffer->count) return OBJC3_GENERIC_COLLECTION_OUT_OF_BOUNDS;
  if (!buffer->ops.copy_init) return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
  if (out_element) return CopyElement(buffer->ops, out_element, buffer->At(index));
  void *empty_result = ::operator new(1, std::align_val_t(buffer->alignment),
                                      std::nothrow);
  if (!empty_result) return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
  Status status = CopyElement(buffer->ops, empty_result, buffer->At(index));
  if (status == OBJC3_GENERIC_COLLECTION_OK) {
    try { buffer->ops.destroy(empty_result); } catch (...) {}
  }
  ::operator delete(empty_result, std::align_val_t(buffer->alignment));
  return status;
}

Status ViewSnapshot(View &view, std::shared_ptr<Buffer> &buffer) {
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  ArrayStorage().With(view.owner, kArrayKind, [&](Array &array) {
    std::uint64_t generation = 0;
    std::shared_ptr<Buffer> current;
    result = Snapshot(array, current, generation);
    if (result != OBJC3_GENERIC_COLLECTION_OK) return;
    if (generation != view.generation) {
      result = OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION;
      return;
    }
    buffer = std::move(current);
  });
  return result;
}

Status StoreView(void *owner, std::uint64_t generation, std::size_t start,
                 std::size_t count, objc3_generic_view_t *out_view) {
  const Status retain_status = RetainArrayOwner(owner);
  if (retain_status != OBJC3_GENERIC_COLLECTION_OK) return retain_status;
  std::unique_ptr<View> value;
  try {
    value = std::make_unique<View>();
  } catch (const std::bad_alloc &) {
    (void)ArrayStorage().Release(owner, kArrayKind);
    return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
  }
  value->owner = owner;
  value->generation = generation;
  value->start = start;
  value->count = count;
  try {
    void *handle = ViewStorage().Store(std::move(value), kViewKind);
    if (!handle) return ViewStorage().AtCapacity()
        ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED
        : OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
    *out_view = static_cast<objc3_generic_view_t>(handle);
    return OBJC3_GENERIC_COLLECTION_OK;
  } catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
}

Status StoreIterator(void *owner, std::uint64_t generation,
                     objc3_generic_iterator_t *out_iterator) {
  const Status retain_status = RetainArrayOwner(owner);
  if (retain_status != OBJC3_GENERIC_COLLECTION_OK) return retain_status;
  std::unique_ptr<Iterator> value;
  try {
    value = std::make_unique<Iterator>();
  } catch (const std::bad_alloc &) {
    (void)ArrayStorage().Release(owner, kArrayKind);
    return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
  }
  value->owner = owner;
  value->generation = generation;
  try {
    void *handle = IteratorStorage().Store(std::move(value), kIteratorKind);
    if (!handle) return IteratorStorage().AtCapacity()
        ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED
        : OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
    *out_iterator = static_cast<objc3_generic_iterator_t>(handle);
    return OBJC3_GENERIC_COLLECTION_OK;
  } catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
}
}  // namespace

extern "C" Status objc3_generic_array_create(const objc3_value_ops *ops,
    const void *elements, std::uint64_t count, objc3_generic_array_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_array_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  if (!IsAligned(ops, alignof(objc3_value_ops)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  const auto valid = ValidateOps(ops, false);
  if (valid != OBJC3_GENERIC_COLLECTION_OK) return valid;
  if (!ops->copy_init) return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
  if (count > kMaxElements || (count && ops->payload_size && !elements))
    return count > kMaxElements ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED
                                : OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  try {
    std::shared_ptr<Buffer> buffer;
    Status status = BuildArray(*ops, elements, static_cast<std::size_t>(count),
                               false, buffer);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    auto array = std::make_unique<Array>();
    array->buffer = std::move(buffer);
    void *handle = ArrayStorage().Store(std::move(array), kArrayKind);
    if (!handle) return ArrayStorage().AtCapacity()
        ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED
        : OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
    *out = static_cast<objc3_generic_array_t>(handle);
    return OBJC3_GENERIC_COLLECTION_OK;
  } catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

extern "C" Status objc3_generic_array_create_move(const objc3_value_ops *ops,
    void *elements, std::uint64_t count, objc3_generic_array_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_array_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  if (!IsAligned(ops, alignof(objc3_value_ops)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  const auto valid = ValidateOps(ops, false);
  if (valid != OBJC3_GENERIC_COLLECTION_OK) return valid;
  if (count > kMaxElements || (count && ops->payload_size && !elements))
    return count > kMaxElements ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED
                                : OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  try {
    std::shared_ptr<Buffer> buffer;
    Status status = BuildArray(*ops, elements, static_cast<std::size_t>(count),
                               true, buffer);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    auto array = std::make_unique<Array>();
    array->buffer = std::move(buffer);
    void *handle = ArrayStorage().Store(std::move(array), kArrayKind);
    if (!handle) return ArrayStorage().AtCapacity()
        ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED
        : OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
    *out = static_cast<objc3_generic_array_t>(handle);
    return OBJC3_GENERIC_COLLECTION_OK;
  } catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

extern "C" Status objc3_generic_array_retain(objc3_generic_array_t array,
    objc3_generic_array_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_array_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  if (!ArrayStorage().Retain(array, kArrayKind)) {
    const Status status = InspectArray(array);
    return status == OBJC3_GENERIC_COLLECTION_OK
        ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED : status;
  }
  *out = array;
  return OBJC3_GENERIC_COLLECTION_OK;
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_array_release(objc3_generic_array_t array) try {
  return ArrayStorage().Release(array, kArrayKind) ? OBJC3_GENERIC_COLLECTION_OK
                                                   : InspectArray(array);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_array_count(objc3_generic_array_t array,
    std::uint64_t *out) try {
  if (!IsAligned(out, alignof(std::uint64_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = 0;
  bool found = ArrayStorage().With(array, kArrayKind, [&](Array &value) {
    std::shared_ptr<Buffer> buffer; std::uint64_t generation = 0;
    if (Snapshot(value, buffer, generation) == OBJC3_GENERIC_COLLECTION_OK)
      *out = buffer->count;
  });
  return found ? OBJC3_GENERIC_COLLECTION_OK : InspectArray(array);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_array_get(objc3_generic_array_t array,
    std::uint64_t index, void *out) try {
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  bool found = ArrayStorage().With(array, kArrayKind, [&](Array &value) {
    std::shared_ptr<Buffer> buffer; std::uint64_t generation = 0;
    result = Snapshot(value, buffer, generation);
    if (result == OBJC3_GENERIC_COLLECTION_OK)
      result = GetFromBuffer(buffer, static_cast<std::size_t>(index), out);
  });
  return found ? result : InspectArray(array);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

namespace {
template <typename Mutation>
Status Mutate(objc3_generic_array_t handle, Mutation mutation) {
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  try {
    bool found = ArrayStorage().With(handle, kArrayKind, [&](Array &array) {
      std::shared_ptr<Buffer> snapshot; std::uint64_t generation = 0;
      result = Snapshot(array, snapshot, generation);
      if (result != OBJC3_GENERIC_COLLECTION_OK) return;
      std::shared_ptr<Buffer> candidate;
      result = mutation(snapshot, candidate);
      if (result == OBJC3_GENERIC_COLLECTION_OK && candidate)
        result = Commit(array, generation, std::move(candidate));
    });
    return found ? result : InspectArray(handle);
  } catch (const std::bad_alloc &) {
    return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
  } catch (...) {
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  }
}
}
extern "C" Status objc3_generic_array_set(objc3_generic_array_t array,
    std::uint64_t index, const void *element) try {
  return Mutate(array, [&](const std::shared_ptr<Buffer> &source,
                           std::shared_ptr<Buffer> &candidate) {
    if ((!element && source->ops.payload_size) ||
        (element && !IsAligned(element, static_cast<std::size_t>(
             source->ops.payload_alignment))))
      return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
    if (index >= source->count) return OBJC3_GENERIC_COLLECTION_OUT_OF_BOUNDS;
    return CloneWithReplacement(source, static_cast<std::size_t>(index),
                                element, false, candidate);
  });
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_array_append(objc3_generic_array_t array,
    const void *element) try {
  return Mutate(array, [&](const std::shared_ptr<Buffer> &source,
                           std::shared_ptr<Buffer> &candidate) {
    if ((!element && source->ops.payload_size) ||
        (element && !IsAligned(element, static_cast<std::size_t>(
             source->ops.payload_alignment))))
      return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
    if (source->count >= kMaxElements) return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
    return CloneWithReplacement(source, source->count, element, true,
                                candidate);
  });
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
namespace {
Status StoreSnapshot(std::shared_ptr<Buffer> buffer, objc3_generic_array_t *out) {
  auto snapshot = std::make_unique<Array>();
  snapshot->buffer = std::move(buffer);
  void *stored = ArrayStorage().Store(std::move(snapshot), kArrayKind);
  if (!stored) return ArrayStorage().AtCapacity()
      ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED : OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
  *out = static_cast<objc3_generic_array_t>(stored);
  return OBJC3_GENERIC_COLLECTION_OK;
}

template <class Operation>
Status ReadArray(objc3_generic_array_t handle, Operation operation) try {
  std::shared_ptr<Buffer> source;
  std::uint64_t generation = 0;
  Status status = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  if (!ArrayStorage().With(handle, kArrayKind, [&](Array &array) {
        status = Snapshot(array, source, generation);
      })) return InspectArray(handle);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  return operation(source);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

struct Ordering {
  objc3_generic_compare_fn compare;
  void *context;

  Status Compare(const void *a, const void *b, int &order) const {
    order = 0;
    const auto status = compare(a, b, context, &order);
    if (status == OBJC3_SERVICE_OK) return OBJC3_GENERIC_COLLECTION_OK;
    return status == OBJC3_SERVICE_OUT_OF_MEMORY ? OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY
                                                : OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  }
};

// A bounded merge avoids moving live objects through comparison callbacks.
// Empty order denotes identity. Already sorted input needs no scratch space.
Status StableOrder(const Buffer &source, Ordering ordering,
                   std::vector<std::uint32_t> &order) {
  const auto n = source.count;
  for (std::size_t i = 1; i < n; ++i) {
    int cmp;
    auto status = ordering.Compare(source.At(i - 1), source.At(i), cmp);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    if (cmp > 0) {
      order.resize(n);
      break;
    }
  }
  if (order.empty()) return OBJC3_GENERIC_COLLECTION_OK;
  for (std::size_t i = 0; i < n; ++i) order[i] = static_cast<std::uint32_t>(i);
  std::vector<std::uint32_t> scratch(n);
  for (std::size_t width = 1; width < n; width *= 2) {
    for (std::size_t first = 0; first < n; first += 2 * width) {
      const auto middle = std::min(first + width, n);
      const auto end = std::min(first + 2 * width, n);
      auto left = first, right = middle;
      for (auto out = first; out < end; ++out) {
        int cmp = 0;
        if (left < middle && right < end) {
          auto status = ordering.Compare(source.At(order[left]), source.At(order[right]), cmp);
          if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
        }
        const bool take_left = left < middle && (right == end || cmp <= 0);
        scratch[out] = take_left ? order[left++] : order[right++];
      }
    }
    order.swap(scratch);
  }
  return OBJC3_GENERIC_COLLECTION_OK;
}

template <class Index>
Status Gather(const Buffer &source, const Index *indices, std::size_t count,
              std::shared_ptr<Buffer> &candidate) {
  if (!source.ops.copy_init) return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
  for (std::size_t i = 0; i < count; ++i)
    if (indices[i] >= source.count) return OBJC3_GENERIC_COLLECTION_OUT_OF_BOUNDS;
  candidate = std::make_shared<Buffer>(source);
  candidate->root.reset();
  candidate->count = count;
  for (std::size_t begin = 0; begin < count; begin += kChunkElements) {
    const auto length = std::min(kChunkElements, count - begin);
    const auto first = indices[begin];
    const auto &original = source.ChunkAt(first);
    bool share = first % kChunkElements == 0 && original->initialized == length;
    for (std::size_t j = 1; share && j < length; ++j)
      share = indices[begin + j] == first + j;
    auto chunk = share ? original : AllocateChunk(source.ops, length);
    if (!chunk) return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
    if (!share) {
      for (std::size_t j = 0; j < length; ++j) {
        auto status = CopyElement(source.ops, chunk->At(j), source.At(indices[begin + j]));
        if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
        ++chunk->initialized;
      }
    }
    PutUnpublishedChunk(candidate->root, kTreeLevel, begin / kChunkElements, std::move(chunk));
  }
  return OBJC3_GENERIC_COLLECTION_OK;
}

Status CallbackStatus(objc3_service_status status) {
  if (status == OBJC3_SERVICE_OK) return OBJC3_GENERIC_COLLECTION_OK;
  return status == OBJC3_SERVICE_OUT_OF_MEMORY ? OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY
                                              : OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
}

template <typename Operation>
Status ReadTyped(objc3_generic_array_t array, const objc3_value_ops *ops,
                 Operation operation) {
  if (!IsAligned(ops, alignof(objc3_value_ops)) ||
      ValidateOps(ops, false) != OBJC3_GENERIC_COLLECTION_OK)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  return ReadArray(array, [&](const auto &source) -> Status {
    if (!storage::SameOperations(source->ops, *ops))
      return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
    return operation(source);
  });
}

enum class Selection { Filter, First, Count, Any, All };

struct SelectionResult {
  uint64_t number = 0;
  int truth = 0;
  objc3_generic_array_t array = nullptr;
};

Status Select(objc3_generic_array_t array, const objc3_value_ops *ops,
              objc3_generic_predicate_fn predicate, void *context,
              Selection mode, SelectionResult &result) {
  if (!predicate) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  return ReadTyped(array, ops, [&](const auto &source) -> Status {
    if (mode == Selection::Filter && !source->ops.copy_init)
      return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
    std::vector<std::uint32_t> selected;
    for (std::size_t i = 0; i < source->count; ++i) {
      int match = -1;
      auto status = CallbackStatus(predicate(source->At(i), i, context, &match));
      if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
      if (match != 0 && match != 1) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
      if (mode == Selection::All && !match) return OBJC3_GENERIC_COLLECTION_OK;
      if (!match) continue;
      switch (mode) {
        case Selection::First:
          result.number = i;
          return OBJC3_GENERIC_COLLECTION_OK;
        case Selection::Any:
          result.truth = 1;
          return OBJC3_GENERIC_COLLECTION_OK;
        case Selection::Count:
          ++result.number;
          break;
        case Selection::Filter:
          selected.push_back(static_cast<std::uint32_t>(i));
          break;
        case Selection::All: break;
      }
    }
    if (mode == Selection::First) return OBJC3_GENERIC_COLLECTION_NOT_FOUND;
    if (mode == Selection::All) result.truth = 1;
    if (mode != Selection::Filter) return OBJC3_GENERIC_COLLECTION_OK;
    if (selected.size() == source->count) return StoreSnapshot(source, &result.array);
    std::shared_ptr<Buffer> candidate;
    auto status = Gather(*source, selected.data(), selected.size(), candidate);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    return StoreSnapshot(std::move(candidate), &result.array);
  });
}

template <class T>
Status Query(objc3_generic_array_t array, const objc3_value_ops *ops,
             objc3_generic_predicate_fn predicate, void *context,
             Selection mode, T *out, T SelectionResult::*field, T initial = {}) {
  if (!IsAligned(out, alignof(T))) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = initial;
  SelectionResult result;
  const auto status = Select(array, ops, predicate, context, mode, result);
  if (status == OBJC3_GENERIC_COLLECTION_OK) *out = result.*field;
  return status;
}

Status SortedBuffer(const std::shared_ptr<Buffer> &source, Ordering ordering,
                    std::shared_ptr<Buffer> &candidate) {
  if (!source->ops.copy_init) return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
  std::vector<std::uint32_t> order;
  auto status = StableOrder(*source, ordering, order);
  if (status != OBJC3_GENERIC_COLLECTION_OK || order.empty()) return status;
  return Gather(*source, order.data(), order.size(), candidate);
}

Status ArraySnapshot(objc3_generic_array_t handle, objc3_generic_array_t *out,
                     bool whole, std::uint64_t start, std::uint64_t count) try {
  if (!IsAligned(out, alignof(objc3_generic_array_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  std::shared_ptr<Buffer> buffer;
  std::uint64_t generation = 0;
  Status status = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  if (!ArrayStorage().With(handle, kArrayKind, [&](Array &array) {
        status = Snapshot(array, buffer, generation);
      })) return InspectArray(handle);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  if (!buffer->ops.copy_init) return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
  if (!whole && (start || count != buffer->count)) {
    std::shared_ptr<Buffer> range;
    status = CloneRange(buffer, 0, buffer->count, nullptr, count, range, buffer.get(), start);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    buffer = std::move(range);
  }
  return StoreSnapshot(std::move(buffer), out);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

Status PinPair(Array &array, objc3_generic_array_t target, objc3_generic_array_t donor,
               std::shared_ptr<Buffer> &before, std::shared_ptr<Buffer> &input,
               std::uint64_t &generation) {
  if (target == donor) {
    auto status = Snapshot(array, before, generation);
    input = before;
    return status;
  }
  if (!ArrayStorage().With(donor, kArrayKind, [&](Array &other) {
        std::scoped_lock lock(array.mutex, other.mutex);
        before = array.buffer;
        generation = array.generation;
        input = other.buffer;
      })) return InspectArray(donor);
  return before && input ? OBJC3_GENERIC_COLLECTION_OK : OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
}

enum class ArrayEdit { Replace, Append, Concat };

Status EditFrom(objc3_generic_array_t target, objc3_generic_array_t donor,
                ArrayEdit edit, std::uint64_t start, std::uint64_t removed,
                std::uint64_t offset, std::uint64_t count, objc3_generic_array_t *out) try {
  Status status = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  if (!ArrayStorage().With(target, kArrayKind, [&](Array &array) {
    std::shared_ptr<Buffer> before, input;
    std::uint64_t generation = 0;
    status = PinPair(array, target, donor, before, input, generation);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return;
    if (edit != ArrayEdit::Replace) {
      start = before->count;
      count = input->count;
    }
    std::shared_ptr<Buffer> candidate;
    status = CloneRange(before, start, removed, nullptr, count, candidate, input.get(), offset);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return;
    if (edit == ArrayEdit::Concat) {
      if (!before->ops.copy_init) {
        status = OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
        return;
      }
      status = StoreSnapshot(candidate ? candidate : before, out);
    } else if (candidate) {
      status = Commit(array, generation, std::move(candidate));
    }
  })) return InspectArray(target);
  return status;
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
}  // namespace

Status storage::VisitArrayPairs(objc3_generic_array_t left, const objc3_value_ops &left_ops,
                                objc3_generic_array_t right, const objc3_value_ops &right_ops,
                                PairVisitor visit, void *context) {
  std::shared_ptr<Buffer> a, b;
  std::uint64_t generation = 0;
  Status status = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  if (!ArrayStorage().With(left, kArrayKind, [&](Array &array) {
        status = PinPair(array, left, right, a, b, generation);
      })) return InspectArray(left);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  if (a->count != b->count || !SameOperations(a->ops, left_ops) ||
      !SameOperations(b->ops, right_ops)) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  for (std::size_t i = 0; i < a->count; ++i) {
    status = visit(a->At(i), b->At(i), context);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  }
  return OBJC3_GENERIC_COLLECTION_OK;
}

Status storage::CopyToArray(const objc3_value_ops &ops,
    std::span<const void *const> sources, objc3_generic_array_t *out) {
  if (!ops.copy_init) return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
  if (sources.size() > kMaxElements) return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
  auto buffer = AllocateBuffer(ops, sources.size());
  if (!buffer) return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
  for (std::size_t i = 0; i < sources.size(); ++i) {
    const auto status = CopyElement(ops, buffer->At(i), sources[i]);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    buffer->MarkInitialized(i);
  }
  return StoreSnapshot(std::move(buffer), out);
}

extern "C" Status objc3_generic_array_for_each(objc3_generic_array_t array,
    const objc3_value_ops *ops, objc3_generic_visit_fn visit, void *context) {
  if (!visit) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  return ReadTyped(array, ops, [&](const auto &source) -> Status {
    for (std::size_t i = 0; i < source->count; ++i) {
      auto status = CallbackStatus(visit(source->At(i), i, context));
      if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    }
    return OBJC3_GENERIC_COLLECTION_OK;
  });
}

extern "C" Status objc3_generic_array_filter(objc3_generic_array_t array,
    const objc3_value_ops *ops, objc3_generic_predicate_fn predicate,
    void *context, objc3_generic_array_t *out) {
  return Query(array, ops, predicate, context, Selection::Filter, out, &SelectionResult::array);
}

extern "C" Status objc3_generic_array_first_index(objc3_generic_array_t array,
    const objc3_value_ops *ops, objc3_generic_predicate_fn predicate,
    void *context, uint64_t *out) {
  return Query(array, ops, predicate, context, Selection::First, out, &SelectionResult::number, UINT64_MAX);
}

extern "C" Status objc3_generic_array_count_if(objc3_generic_array_t array,
    const objc3_value_ops *ops, objc3_generic_predicate_fn predicate,
    void *context, uint64_t *out) {
  return Query(array, ops, predicate, context, Selection::Count, out, &SelectionResult::number);
}

extern "C" Status objc3_generic_array_any(objc3_generic_array_t array,
    const objc3_value_ops *ops, objc3_generic_predicate_fn predicate,
    void *context, int *out) {
  return Query(array, ops, predicate, context, Selection::Any, out, &SelectionResult::truth);
}

extern "C" Status objc3_generic_array_all(objc3_generic_array_t array,
    const objc3_value_ops *ops, objc3_generic_predicate_fn predicate,
    void *context, int *out) {
  return Query(array, ops, predicate, context, Selection::All, out, &SelectionResult::truth);
}

extern "C" Status objc3_generic_array_map(objc3_generic_array_t array,
    const objc3_value_ops *input_ops, const objc3_value_ops *output_ops,
    objc3_generic_transform_fn transform, void *context, objc3_generic_array_t *out) {
  if (!IsAligned(out, alignof(objc3_generic_array_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  if (!transform || !IsAligned(output_ops, alignof(objc3_value_ops)) ||
      ValidateOps(output_ops, false) != OBJC3_GENERIC_COLLECTION_OK)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  const auto destination = *output_ops;
  return ReadTyped(array, input_ops, [&](const auto &source) -> Status {
    const auto stride = ElementStride(destination);
    if (!stride || source->count > std::numeric_limits<std::size_t>::max() / stride)
      return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
    auto buffer = AllocateBuffer(destination, source->count);
    if (!buffer) return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
    for (std::size_t i = 0; i < source->count; ++i) {
      auto status = CallbackStatus(transform(source->At(i), i, context, buffer->At(i)));
      if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
      buffer->MarkInitialized(i);
    }
    return StoreSnapshot(std::move(buffer), out);
  });
}

extern "C" Status objc3_generic_array_sort(objc3_generic_array_t array,
    objc3_generic_compare_fn compare, void *context) {
  if (!compare) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  return Mutate(array, [&](const auto &source, auto &candidate) {
    return SortedBuffer(source, {compare, context}, candidate);
  });
}

extern "C" Status objc3_generic_array_sorted(objc3_generic_array_t array,
    objc3_generic_compare_fn compare, void *context, objc3_generic_array_t *out) {
  if (!IsAligned(out, alignof(objc3_generic_array_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  if (!compare) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  return ReadArray(array, [&](const auto &source) {
    std::shared_ptr<Buffer> candidate;
    auto status = SortedBuffer(source, {compare, context}, candidate);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    return StoreSnapshot(candidate ? candidate : source, out);
  });
}

extern "C" Status objc3_generic_array_sorted_indices(objc3_generic_array_t array,
    objc3_generic_compare_fn compare, void *context, uint64_t *indices,
    uint64_t capacity, uint64_t *out_count) {
  if (!IsAligned(out_count, alignof(uint64_t))) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out_count = 0;
  if (!compare || (!indices && capacity) || (indices && !IsAligned(indices, alignof(uint64_t))))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  return ReadArray(array, [&](const auto &source) -> Status {
    if (!indices || capacity < source->count) {
      *out_count = source->count;
      return indices ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED : OBJC3_GENERIC_COLLECTION_OK;
    }
    std::vector<std::uint32_t> order;
    auto status = StableOrder(*source, {compare, context}, order);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    for (std::size_t i = 0; i < source->count; ++i) indices[i] = order.empty() ? i : order[i];
    *out_count = source->count;
    return OBJC3_GENERIC_COLLECTION_OK;
  });
}

extern "C" Status objc3_generic_array_gather(objc3_generic_array_t array,
    const uint64_t *indices, uint64_t count, objc3_generic_array_t *out) {
  if (!IsAligned(out, alignof(objc3_generic_array_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  if (count > kMaxElements) return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
  if (count && !IsAligned(indices, alignof(uint64_t))) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  return ReadArray(array, [&](const auto &source) {
    std::shared_ptr<Buffer> candidate;
    auto status = Gather(*source, indices, count, candidate);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    return StoreSnapshot(std::move(candidate), out);
  });
}

extern "C" Status objc3_generic_array_equal_range(objc3_generic_array_t array,
    const void *key, objc3_generic_compare_fn compare, void *context,
    uint64_t *out_start, uint64_t *out_count) {
  if (!IsAligned(out_start, alignof(uint64_t)) || !IsAligned(out_count, alignof(uint64_t)) ||
      out_start == out_count) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out_start = *out_count = 0;
  if (!compare) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  return ReadArray(array, [&](const auto &source) -> Status {
    if (!IsAligned(key, source->ops.payload_alignment))
      return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
    const Ordering ordering{compare, context};
    std::size_t first = 0, low = 0;
    for (bool upper : {false, true}) {
      auto high = source->count;
      while (low < high) {
        const auto mid = low + (high - low) / 2;
        int cmp;
        auto status = ordering.Compare(source->At(mid), key, cmp);
        if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
        if (cmp < 0 || (upper && !cmp)) low = mid + 1;
        else high = mid;
      }
      if (!upper) first = low;
    }
    *out_start = first;
    *out_count = low - first;
    return OBJC3_GENERIC_COLLECTION_OK;
  });
}

extern "C" Status objc3_generic_array_snapshot(objc3_generic_array_t handle,
    objc3_generic_array_t *out) {
  return ArraySnapshot(handle, out, true, 0, 0);
}

extern "C" Status objc3_generic_array_snapshot_range(objc3_generic_array_t handle,
    std::uint64_t start, std::uint64_t count, objc3_generic_array_t *out) {
  return ArraySnapshot(handle, out, false, start, count);
}

extern "C" Status objc3_generic_array_concat(objc3_generic_array_t left,
    objc3_generic_array_t right, objc3_generic_array_t *out) {
  if (!IsAligned(out, alignof(objc3_generic_array_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  return EditFrom(left, right, ArrayEdit::Concat, 0, 0, 0, 0, out);
}

extern "C" Status objc3_generic_array_append_array(objc3_generic_array_t array,
    objc3_generic_array_t source) {
  return EditFrom(array, source, ArrayEdit::Append, 0, 0, 0, 0, nullptr);
}

extern "C" Status objc3_generic_array_replace_from(objc3_generic_array_t array,
    std::uint64_t start, std::uint64_t removed, objc3_generic_array_t source,
    std::uint64_t offset, std::uint64_t count) {
  return EditFrom(array, source, ArrayEdit::Replace, start, removed, offset, count, nullptr);
}

extern "C" Status objc3_generic_array_replace_range(objc3_generic_array_t array,
    std::uint64_t start, std::uint64_t removed, const void *elements, std::uint64_t count) {
  return Mutate(array, [&](const auto &source, auto &candidate) {
    return CloneRange(source, start, removed, elements, count, candidate);
  });
}

extern "C" Status objc3_generic_array_append_many(objc3_generic_array_t array,
    const void *elements, std::uint64_t count) {
  return Mutate(array, [&](const auto &source, auto &candidate) {
    return CloneRange(source, source->count, 0, elements, count, candidate);
  });
}

extern "C" Status objc3_generic_array_remove(objc3_generic_array_t array,
    std::uint64_t index) {
  return objc3_generic_array_replace_range(array, index, 1, nullptr, 0);
}

extern "C" Status objc3_generic_array_slice(objc3_generic_array_t array,
    std::uint64_t start, std::uint64_t count, objc3_generic_view_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_view_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  std::uint64_t generation = 0; std::size_t size = 0;
  bool found = ArrayStorage().With(array, kArrayKind, [&](Array &value) {
    std::shared_ptr<Buffer> buffer;
    result = Snapshot(value, buffer, generation);
    if (result != OBJC3_GENERIC_COLLECTION_OK) return;
    size = buffer->count;
    if (start > size || count > size - static_cast<std::size_t>(start))
      result = OBJC3_GENERIC_COLLECTION_OUT_OF_BOUNDS;
  });
  if (!found) return InspectArray(array);
  if (result != OBJC3_GENERIC_COLLECTION_OK) return result;
  return StoreView(array, generation, static_cast<std::size_t>(start),
                   static_cast<std::size_t>(count), out);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_view_release(objc3_generic_view_t view) try {
  return ViewStorage().Release(view, kViewKind) ? OBJC3_GENERIC_COLLECTION_OK
                                                 : InspectView(view);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_view_count(objc3_generic_view_t view,
    std::uint64_t *out) try {
  if (!IsAligned(out, alignof(std::uint64_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = 0;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  bool found = ViewStorage().With(view, kViewKind, [&](View &value) {
    std::shared_ptr<Buffer> buffer;
    result = ViewSnapshot(value, buffer);
    if (result == OBJC3_GENERIC_COLLECTION_OK) *out = value.count;
  });
  return found ? result : InspectView(view);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_view_get(objc3_generic_view_t view,
    std::uint64_t index, void *out) try {
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  bool found = ViewStorage().With(view, kViewKind, [&](View &value) {
    if (index >= value.count) { result = OBJC3_GENERIC_COLLECTION_OUT_OF_BOUNDS; return; }
    std::shared_ptr<Buffer> buffer;
    result = ViewSnapshot(value, buffer);
    if (result == OBJC3_GENERIC_COLLECTION_OK)
      result = GetFromBuffer(buffer, value.start + static_cast<std::size_t>(index), out);
    if (result == OBJC3_GENERIC_COLLECTION_OK) {
      std::shared_ptr<Buffer> after_copy;
      result = ViewSnapshot(value, after_copy);
      if (result != OBJC3_GENERIC_COLLECTION_OK && out) {
        try { buffer->ops.destroy(out); } catch (...) {}
      }
    }
  });
  return found ? result : InspectView(view);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_array_iterator(objc3_generic_array_t array,
    objc3_generic_iterator_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_iterator_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  std::uint64_t generation = 0;
  bool found = ArrayStorage().With(array, kArrayKind, [&](Array &value) {
    std::shared_ptr<Buffer> buffer;
    result = Snapshot(value, buffer, generation);
  });
  if (!found) return InspectArray(array);
  if (result != OBJC3_GENERIC_COLLECTION_OK) return result;
  return StoreIterator(array, generation, out);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_iterator_release(objc3_generic_iterator_t iterator) try {
  return IteratorStorage().Release(iterator, kIteratorKind)
      ? OBJC3_GENERIC_COLLECTION_OK : InspectIterator(iterator);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_iterator_next(objc3_generic_iterator_t iterator,
    int *has_value, void *out) try {
  if (!IsAligned(has_value, alignof(int)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *has_value = 0;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  bool found = IteratorStorage().With(iterator, kIteratorKind, [&](Iterator &value) {
    std::size_t position = 0;
    {
      std::lock_guard<std::mutex> lock(value.mutex);
      position = value.position;
    }
    std::shared_ptr<Buffer> buffer;
    std::uint64_t generation = 0;
    bool owner_found = ArrayStorage().With(value.owner, kArrayKind, [&](Array &array) {
      result = Snapshot(array, buffer, generation);
    });
    if (!owner_found) { result = InspectArray(value.owner); return; }
    if (result != OBJC3_GENERIC_COLLECTION_OK) return;
    if (generation != value.generation) {
      result = OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION; return;
    }
    if (position >= buffer->count) { result = OBJC3_GENERIC_COLLECTION_OK; return; }
    result = GetFromBuffer(buffer, position, out);
    if (result != OBJC3_GENERIC_COLLECTION_OK) return;
    std::shared_ptr<Buffer> current;
    std::uint64_t after_copy_generation = 0;
    bool still_live = ArrayStorage().With(value.owner, kArrayKind, [&](Array &array) {
      result = Snapshot(array, current, after_copy_generation);
    });
    if (!still_live || result != OBJC3_GENERIC_COLLECTION_OK ||
        after_copy_generation != value.generation) {
      if (out) { try { buffer->ops.destroy(out); } catch (...) {} }
      *has_value = 0;
      result = OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION;
      return;
    }
    bool conflict = false;
    {
      std::lock_guard<std::mutex> lock(value.mutex);
      conflict = value.position != position;
      if (!conflict) ++value.position;
    }
    // Copy/destruction and owner checks stay outside the iterator lock. The
    // owner generation check is the successful read's linearization point;
    // only then is the cursor advanced if no concurrent next() won first.
    if (conflict) {
      if (out) { try { buffer->ops.destroy(out); } catch (...) {} }
      result = OBJC3_GENERIC_COLLECTION_CONCURRENT_ADVANCE;
      return;
    }
    *has_value = 1;
  });
  return found ? result : InspectIterator(iterator);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

#ifdef OBJC3_GENERIC_ARRAY_STORAGE_TESTING
extern "C" void objc3_test_array_storage_reset() {
  metadata_slots_copied = 0; nodes_allocated = 0; chunks_allocated = 0;
}
extern "C" std::uint64_t objc3_test_array_metadata_slots() { return metadata_slots_copied; }
extern "C" std::uint64_t objc3_test_array_nodes() { return nodes_allocated; }
extern "C" std::uint64_t objc3_test_array_chunks() { return chunks_allocated; }
#endif
