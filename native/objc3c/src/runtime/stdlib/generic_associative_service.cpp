#include "runtime/public/generic_associative_service.h"

#include "runtime/services/value_storage.h"
#include "runtime/stdlib/collection_value_ops.h"
#include "runtime/stdlib/opaque_service_storage.h"

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <memory>
#include <mutex>
#include <new>
#include <type_traits>
#include <utility>
#include <vector>

namespace storage = objc3c::runtime::stdlib_runtime;
namespace {
using Status = objc3_generic_collection_status;
using Payload = objc3::services::ValueStorage;
constexpr std::uint32_t kMapKind = 0x474d5031U;
constexpr std::uint32_t kSetKind = 0x47535431U;
constexpr std::uint32_t kIteratorKind = 0x47414931U;
constexpr std::uint64_t kMaxEntries = 1U << 20;

bool IsAligned(const void *pointer, std::size_t alignment) {
  return pointer != nullptr &&
      (reinterpret_cast<std::uintptr_t>(pointer) & (alignment - 1)) == 0;
}

Status MapServiceStatus(objc3_service_status status) {
  if (status == OBJC3_SERVICE_OK) return OBJC3_GENERIC_COLLECTION_OK;
  if (status == OBJC3_SERVICE_OUT_OF_MEMORY)
    return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
  return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
}

Status ValidateValueOps(const objc3_value_ops &ops) {
  if (ops.struct_size < sizeof(objc3_value_ops) ||
      ops.version != OBJC3_VALUE_OPS_VERSION || ops.payload_alignment == 0 ||
      (ops.payload_alignment & (ops.payload_alignment - 1)) != 0 ||
      ops.payload_alignment > std::numeric_limits<std::size_t>::max() ||
      ops.payload_size > std::numeric_limits<std::size_t>::max() ||
      !ops.move_init || !ops.destroy)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  return OBJC3_GENERIC_COLLECTION_OK;
}

std::size_t Stride(const objc3_value_ops &ops) {
  const std::size_t alignment = static_cast<std::size_t>(ops.payload_alignment);
  const std::size_t size = std::max<std::size_t>(1,
      static_cast<std::size_t>(ops.payload_size));
  if (size > std::numeric_limits<std::size_t>::max() - (alignment - 1))
    return 0;
  const std::size_t remainder = size % alignment;
  return remainder == 0 ? size : size + alignment - remainder;
}

using Owner = std::shared_ptr<const Payload>;

Status CopyPayload(Owner &destination, const void *source,
                   const objc3_value_ops &ops) {
  if (!ops.copy_init) return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
  if (!source && ops.payload_size != 0)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  if (source &&
      !IsAligned(source, static_cast<std::size_t>(ops.payload_alignment)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  auto payload = std::make_shared<Payload>();
  void *empty_source = nullptr;
  if (!source) {
    empty_source = ::operator new(1, std::align_val_t(
        static_cast<std::size_t>(ops.payload_alignment)), std::nothrow);
    if (!empty_source) return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
    *static_cast<unsigned char *>(empty_source) = 0;
    source = empty_source;
  }
  objc3_service_status result = OBJC3_SERVICE_INVALID_ARGUMENT;
  try { result = payload->Copy(source, &ops); }
  catch (const std::bad_alloc &) { result = OBJC3_SERVICE_OUT_OF_MEMORY; }
  catch (...) { result = OBJC3_SERVICE_INVALID_ARGUMENT; }
  if (result == OBJC3_SERVICE_OK) destination = std::move(payload);
  if (empty_source) ::operator delete(empty_source, std::align_val_t(
      static_cast<std::size_t>(ops.payload_alignment)));
  return MapServiceStatus(result);
}

Status CopyOut(const objc3_value_ops &ops, const void *source, void *out) {
  const std::size_t alignment = static_cast<std::size_t>(ops.payload_alignment);
  if (!out && ops.payload_size != 0)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  if (out && !IsAligned(out, alignment))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  if (!ops.copy_init) return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
  if (out) {
    objc3_service_status result;
    try { result = ops.copy_init(out, source); }
    catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
    return MapServiceStatus(result);
  }
  void *temporary = ::operator new(1, std::align_val_t(alignment), std::nothrow);
  if (!temporary) return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
  objc3_service_status result;
  try { result = ops.copy_init(temporary, source); }
  catch (...) {
    ::operator delete(temporary, std::align_val_t(alignment));
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  }
  if (result == OBJC3_SERVICE_OK) {
    try { ops.destroy(temporary); } catch (...) {}
  }
  ::operator delete(temporary, std::align_val_t(alignment));
  return MapServiceStatus(result);
}

template <class T>
struct IntegerOps {
  static objc3_service_status Copy(void *out, const void *input) {
    if (!out || !input) return OBJC3_SERVICE_INVALID_ARGUMENT;
    *static_cast<T *>(out) = *static_cast<const T *>(input);
    return OBJC3_SERVICE_OK;
  }
  static objc3_service_status Move(void *out, void *input) { return Copy(out, input); }
  static void Destroy(void *) {}
  static objc3_service_status Hash(const void *input, uint64_t *out) {
    if (!out || !input) return OBJC3_SERVICE_INVALID_ARGUMENT;
    *out = static_cast<uint64_t>(*static_cast<const T *>(input));
    return OBJC3_SERVICE_OK;
  }
  static objc3_service_status Compare(const void *a, const void *b, int *out) {
    if (!a || !b || !out) return OBJC3_SERVICE_INVALID_ARGUMENT;
    const auto left = *static_cast<const T *>(a);
    const auto right = *static_cast<const T *>(b);
    *out = (left > right) - (left < right);
    return OBJC3_SERVICE_OK;
  }
  static objc3_service_status Equal(const void *a, const void *b, int *out) {
    if (!a || !b || !out) return OBJC3_SERVICE_INVALID_ARGUMENT;
    *out = *static_cast<const T *>(a) == *static_cast<const T *>(b);
    return OBJC3_SERVICE_OK;
  }
  static constexpr objc3_value_ops ops = {sizeof(objc3_value_ops), OBJC3_VALUE_OPS_VERSION,
      sizeof(T), alignof(T), Copy, Move, Destroy};
  static constexpr objc3_generic_map_descriptor map = {sizeof(objc3_generic_map_descriptor),
      OBJC3_GENERIC_ASSOCIATIVE_DESCRIPTOR_VERSION, ops, ops, Hash, Equal};
  static constexpr objc3_generic_set_descriptor set = {sizeof(objc3_generic_set_descriptor),
      OBJC3_GENERIC_ASSOCIATIVE_DESCRIPTOR_VERSION, ops, Hash, Equal};
};

#ifdef OBJC3_GENERIC_ASSOCIATIVE_STORAGE_TESTING
thread_local std::uint64_t key_probes = 0;
#endif

struct Entry final {
  Owner key;
  Owner value;
  std::uint64_t hash = 0;
};
// Slots store one-based positions in insertion order. A private candidate
// only grows, so it needs no tombstones. Published versions never change.
struct Snapshot final {
  explicit Snapshot(bool indexed = false) : indexed(indexed) {}
  const bool indexed;
  std::vector<Entry> entries;
  std::vector<std::uint32_t> slots;

  std::size_t Bucket(std::uint64_t hash) const {
    // Mix high bits into the low bits for aligned and regularly spaced keys.
    hash = (hash ^ (hash >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    hash = (hash ^ (hash >> 27)) * UINT64_C(0x94d049bb133111eb);
    return (hash ^ (hash >> 31)) & (slots.size() - 1);
  }

  void Place(std::size_t index) {
    auto slot = Bucket(entries[index].hash);
    while (slots[slot]) slot = (slot + 1) & (slots.size() - 1);
    slots[slot] = static_cast<std::uint32_t>(index + 1);
  }

  void Append(Entry entry) {
    if (indexed && entries.size() >= slots.size() / 2) {
      slots.assign(std::max<std::size_t>(8, 2 * slots.size()), 0);
      for (std::size_t i = 0; i < entries.size(); ++i) Place(i);
    }
    entries.push_back(std::move(entry));
    if (indexed) Place(entries.size() - 1);
  }
};
struct AssociativeRecord final {
  std::mutex mutex;
  std::uint32_t kind = 0;
  bool is_set = false;
  objc3_generic_map_descriptor map_descriptor{};
  objc3_generic_set_descriptor set_descriptor{};
  std::shared_ptr<Snapshot> snapshot;
  std::uint64_t generation = 0;
};
storage::OpaqueServiceStorage<AssociativeRecord> &AssociativeStorage() {
  static storage::OpaqueServiceStorage<AssociativeRecord> value;
  return value;
}
struct AssocIterator final {
  std::mutex mutex;
  void *owner = nullptr;
  std::uint32_t owner_kind = 0;
  std::uint64_t generation = 0;
  std::size_t position = 0;
  ~AssocIterator() {
    if (owner) {
      try { (void)AssociativeStorage().Release(owner, owner_kind); }
      catch (...) {}
    }
  }
};
storage::OpaqueServiceStorage<AssocIterator> &IteratorStorage() {
  static storage::OpaqueServiceStorage<AssocIterator> value;
  return value;
}

Status Inspect(std::uint32_t kind, const void *handle) {
  using S = storage::OpaqueServiceStorage<AssociativeRecord>::Status;
  const auto status = AssociativeStorage().Inspect(handle, kind);
  switch (status) {
    case S::Ok: return OBJC3_GENERIC_COLLECTION_OK;
    case S::WrongKind: return OBJC3_GENERIC_COLLECTION_WRONG_KIND;
    case S::StaleHandle: return OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
    default: return OBJC3_GENERIC_COLLECTION_INVALID_HANDLE;
  }
}
Status InspectIterator(const void *handle) {
  using S = storage::OpaqueServiceStorage<AssocIterator>::Status;
  const auto status = IteratorStorage().Inspect(handle, kIteratorKind);
  switch (status) {
    case S::Ok: return OBJC3_GENERIC_COLLECTION_OK;
    case S::WrongKind: return OBJC3_GENERIC_COLLECTION_WRONG_KIND;
    case S::StaleHandle: return OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
    default: return OBJC3_GENERIC_COLLECTION_INVALID_HANDLE;
  }
}

Status ValidateMapDescriptor(const objc3_generic_map_descriptor *descriptor) {
  if (!IsAligned(descriptor, alignof(objc3_generic_map_descriptor)) ||
      descriptor->struct_size < sizeof(*descriptor) ||
      descriptor->version != OBJC3_GENERIC_ASSOCIATIVE_DESCRIPTOR_VERSION ||
      !descriptor->hash || !descriptor->equal)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  Status status = ValidateValueOps(descriptor->key_ops);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  return ValidateValueOps(descriptor->value_ops);
}
Status ValidateSetDescriptor(const objc3_generic_set_descriptor *descriptor) {
  if (!IsAligned(descriptor, alignof(objc3_generic_set_descriptor)) ||
      descriptor->struct_size < sizeof(*descriptor) ||
      descriptor->version != OBJC3_GENERIC_ASSOCIATIVE_DESCRIPTOR_VERSION ||
      !descriptor->hash || !descriptor->equal)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  return ValidateValueOps(descriptor->key_ops);
}

const objc3_value_ops &KeyOps(const AssociativeRecord &record) {
  return record.is_set ? record.set_descriptor.key_ops
                       : record.map_descriptor.key_ops;
}
const objc3_value_ops &ValueOps(const AssociativeRecord &record) {
  return record.map_descriptor.value_ops;
}
objc3_generic_hash_fn HashFn(const AssociativeRecord &record) {
  return record.is_set ? record.set_descriptor.hash : record.map_descriptor.hash;
}
objc3_generic_equal_fn EqualFn(const AssociativeRecord &record) {
  return record.is_set ? record.set_descriptor.equal : record.map_descriptor.equal;
}

Status ComputeHash(const AssociativeRecord &record, const void *key,
                   std::uint64_t &out_hash) {
  const auto &ops = KeyOps(record);
  if (!key && ops.payload_size != 0)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  if (key &&
      !IsAligned(key, static_cast<std::size_t>(ops.payload_alignment)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  void *empty = nullptr;
  if (!key) {
    empty = ::operator new(1, std::align_val_t(
        static_cast<std::size_t>(ops.payload_alignment)), std::nothrow);
    if (!empty) return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
    *static_cast<unsigned char *>(empty) = 0;
    key = empty;
  }
  objc3_service_status status = OBJC3_SERVICE_INVALID_ARGUMENT;
  try { status = HashFn(record)(key, &out_hash); }
  catch (...) { status = OBJC3_SERVICE_INVALID_ARGUMENT; }
  if (empty) ::operator delete(empty, std::align_val_t(
      static_cast<std::size_t>(ops.payload_alignment)));
  return MapServiceStatus(status);
}

Status KeysEqual(const AssociativeRecord &record, const void *left,
                 const void *right, int &out_equal) {
  objc3_service_status status = OBJC3_SERVICE_INVALID_ARGUMENT;
  out_equal = 0;
  try { status = EqualFn(record)(left, right, &out_equal); }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
  if (status != OBJC3_SERVICE_OK) return MapServiceStatus(status);
  if (out_equal != 0 && out_equal != 1)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  return OBJC3_GENERIC_COLLECTION_OK;
}

Status SnapshotRecord(AssociativeRecord &record,
                      std::shared_ptr<Snapshot> &snapshot,
                      std::uint64_t &generation) {
  std::lock_guard<std::mutex> lock(record.mutex);
  snapshot = record.snapshot;
  generation = record.generation;
  return snapshot ? OBJC3_GENERIC_COLLECTION_OK
                  : OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
}

Status FindEntry(const AssociativeRecord &record,
                 const std::shared_ptr<Snapshot> &snapshot, const void *key,
                 std::uint64_t hash, std::size_t &index, bool &found) {
  found = false;
  if (snapshot->indexed) {
    if (snapshot->slots.empty()) return OBJC3_GENERIC_COLLECTION_OK;
    auto slot = snapshot->Bucket(hash);
    while (const auto position = snapshot->slots[slot]) {
#ifdef OBJC3_GENERIC_ASSOCIATIVE_STORAGE_TESTING
      ++key_probes;
#endif
      const auto &entry = snapshot->entries[position - 1];
      if (entry.hash == hash) {
        int equal = 0;
        const auto status = KeysEqual(record, entry.key->data(), key, equal);
        if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
        if (equal) {
          found = true;
          index = position - 1;
          break;
        }
      }
      slot = (slot + 1) & (snapshot->slots.size() - 1);
    }
    return OBJC3_GENERIC_COLLECTION_OK;
  }
  const void *query = key;
  void *empty = nullptr;
  const auto &ops = KeyOps(record);
  if (!query) {
    empty = ::operator new(1, std::align_val_t(
        static_cast<std::size_t>(ops.payload_alignment)), std::nothrow);
    if (!empty) return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
    *static_cast<unsigned char *>(empty) = 0;
    query = empty;
  }
  for (std::size_t i = 0; i < snapshot->entries.size(); ++i) {
#ifdef OBJC3_GENERIC_ASSOCIATIVE_STORAGE_TESTING
    ++key_probes;
#endif
    int equal = 0;
    Status status = KeysEqual(record, snapshot->entries[i].key->data(), query,
                              equal);
    if (status != OBJC3_GENERIC_COLLECTION_OK) {
      if (empty) ::operator delete(empty, std::align_val_t(
          static_cast<std::size_t>(ops.payload_alignment)));
      return status;
    }
    if (!equal) continue;
    if (snapshot->entries[i].hash != hash) {
      if (empty) ::operator delete(empty, std::align_val_t(
          static_cast<std::size_t>(ops.payload_alignment)));
      return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
    }
    index = i;
    found = true;
    break;
  }
  if (empty) ::operator delete(empty, std::align_val_t(
      static_cast<std::size_t>(ops.payload_alignment)));
  return OBJC3_GENERIC_COLLECTION_OK;
}

Status Commit(AssociativeRecord &record, std::uint64_t expected,
              std::shared_ptr<Snapshot> replacement) {
  std::shared_ptr<Snapshot> retired;
  {
    std::lock_guard<std::mutex> lock(record.mutex);
    if (record.generation != expected)
      return OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION;
    if (record.generation == std::numeric_limits<std::uint64_t>::max())
      return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
    retired = std::move(record.snapshot);
    record.snapshot = std::move(replacement);
    ++record.generation;
  }
  retired.reset();
  return OBJC3_GENERIC_COLLECTION_OK;
}

Status Insert(AssociativeRecord &record, const void *key, const void *value,
              int *out_inserted) {
  if (!record.is_set) {
    const auto &ops = ValueOps(record);
    if ((!value && ops.payload_size != 0) ||
        (value && !IsAligned(value, static_cast<std::size_t>(ops.payload_alignment))))
      return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  }
  std::shared_ptr<Snapshot> before;
  std::uint64_t generation = 0;
  Status status = SnapshotRecord(record, before, generation);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  std::uint64_t hash = 0;
  status = ComputeHash(record, key, hash);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  std::size_t found_index = 0;
  bool found = false;
  status = FindEntry(record, before, key, hash, found_index, found);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  if (found && record.is_set) {
    if (out_inserted) *out_inserted = 0;
    return OBJC3_GENERIC_COLLECTION_OK;
  }
  if ((!found && !KeyOps(record).copy_init) ||
      (!record.is_set && !ValueOps(record).copy_init))
    return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
  if (!found && before->entries.size() >= kMaxEntries)
    return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
  auto candidate = std::make_shared<Snapshot>(before->indexed);
  candidate->entries.reserve(before->entries.size() + (found ? 0 : 1));
  for (const auto &entry : before->entries) candidate->Append(entry);
  if (found) {
    // The key owner and insertion position survive a replacement. Null is a
    // valid input for a zero-sized value and still requests a fresh copy.
    status = CopyPayload(candidate->entries[found_index].value, value, ValueOps(record));
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  } else {
    Entry entry;
    status = CopyPayload(entry.key, key, KeyOps(record));
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    entry.hash = hash;
    if (!record.is_set) {
      status = CopyPayload(entry.value, value, ValueOps(record));
      if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    }
    candidate->Append(std::move(entry));
  }
  status = Commit(record, generation, std::move(candidate));
  if (status == OBJC3_GENERIC_COLLECTION_OK && out_inserted)
    *out_inserted = found ? 0 : 1;
  return status;
}

Status Remove(AssociativeRecord &record, const void *key, int *out_removed) {
  std::shared_ptr<Snapshot> before;
  std::uint64_t generation = 0;
  Status status = SnapshotRecord(record, before, generation);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  std::uint64_t hash = 0;
  status = ComputeHash(record, key, hash);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  std::size_t found_index = 0;
  bool found = false;
  status = FindEntry(record, before, key, hash, found_index, found);
  if (status != OBJC3_GENERIC_COLLECTION_OK || !found) return status;
  auto candidate = std::make_shared<Snapshot>(before->indexed);
  candidate->entries.reserve(before->entries.size() - 1);
  for (std::size_t i = 0; i < before->entries.size(); ++i)
    if (i != found_index) candidate->Append(before->entries[i]);
  status = Commit(record, generation, std::move(candidate));
  if (status == OBJC3_GENERIC_COLLECTION_OK && out_removed) *out_removed = 1;
  return status;
}

Status StoreRecord(std::unique_ptr<AssociativeRecord> record,
                   std::uint32_t kind, void **out) {
  void *handle = AssociativeStorage().Store(std::move(record), kind);
  if (!handle) return AssociativeStorage().AtCapacity()
      ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED
      : OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
  *out = handle;
  return OBJC3_GENERIC_COLLECTION_OK;
}

template <typename Descriptor>
std::unique_ptr<AssociativeRecord> MakeUnpublishedRecord(
    const Descriptor &descriptor, std::uint32_t kind, bool is_set) {
  auto record = std::make_unique<AssociativeRecord>();
  record->kind = kind;
  record->is_set = is_set;
  if constexpr (std::is_same_v<Descriptor, objc3_generic_set_descriptor>)
    record->set_descriptor = descriptor;
  else
    record->map_descriptor = descriptor;
  // Arbitrary callbacks must still diagnose equal keys with different
  // hashes. Only the exact runtime key contracts guarantee coherence.
  const auto matches = [&](const objc3_generic_set_descriptor &known) {
    return descriptor.hash == known.hash && descriptor.equal == known.equal &&
           storage::SameOperations(descriptor.key_ops, known.key_ops);
  };
  const bool indexed = matches(IntegerOps<int32_t>::set) || matches(IntegerOps<int64_t>::set) ||
                       matches(*objc3_generic_text_set_descriptor());
  record->snapshot = std::make_shared<Snapshot>(indexed);
  return record;
}

template <typename Descriptor>
Status CreateEmpty(const Descriptor &descriptor, std::uint32_t kind,
                   bool is_set, void **out) {
  return StoreRecord(MakeUnpublishedRecord(descriptor, kind, is_set), kind, out);
}

// Private candidates may accumulate counts without constructing a new
// owned integer for every repeat. No callbacks can see a half-built map.
Status AddEntry(AssociativeRecord &record, const void *key, const void *value,
                std::vector<int64_t> *counts = nullptr) {
  auto &snapshot = record.snapshot;
  std::uint64_t hash = 0;
  Status status = ComputeHash(record, key, hash);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  std::size_t position = 0;
  bool found = false;
  status = FindEntry(record, snapshot, key, hash, position, found);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  if (found) {
    if (counts) ++(*counts)[position];
    else if (!record.is_set) {
      Owner replacement;
      status = CopyPayload(replacement, value, ValueOps(record));
      if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
      snapshot->entries[position].value = std::move(replacement);
    }
    return OBJC3_GENERIC_COLLECTION_OK;
  }
  if (snapshot->entries.size() >= kMaxEntries)
    return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
  Entry entry;
  status = CopyPayload(entry.key, key, KeyOps(record));
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  entry.hash = hash;
  if (counts) counts->push_back(1);
  else if (!record.is_set) {
    status = CopyPayload(entry.value, value, ValueOps(record));
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  }
  snapshot->Append(std::move(entry));
  return OBJC3_GENERIC_COLLECTION_OK;
}

// Construction and batch insertion both operate on a private candidate.
Status BuildUnpublished(AssociativeRecord &record, const void *keys,
                        const void *values, std::size_t count,
                        std::size_t key_stride, std::size_t value_stride) {
  auto &snapshot = record.snapshot;
  snapshot->entries.reserve(count);
  for (std::size_t i = 0; i < count; ++i) {
    const auto *key = keys ? static_cast<const std::byte *>(keys) + i * key_stride : nullptr;
    const auto *value = values ? static_cast<const std::byte *>(values) + i * value_stride : nullptr;
    const auto status = AddEntry(record, key, value);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  }
  return OBJC3_GENERIC_COLLECTION_OK;
}

void CopyDescriptor(AssociativeRecord &target, const AssociativeRecord &source) {
  target.kind = source.kind;
  target.is_set = source.is_set;
  target.map_descriptor = source.map_descriptor;
  target.set_descriptor = source.set_descriptor;
}

template <typename Handle>
Status ForkRecord(Handle source, std::uint32_t kind, Handle *out) try {
  if (!IsAligned(out, alignof(Handle)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  Status status = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  std::unique_ptr<AssociativeRecord> fork;
  if (!AssociativeStorage().With(source, kind, [&](AssociativeRecord &record) {
        if (!KeyOps(record).copy_init ||
            (!record.is_set && !ValueOps(record).copy_init)) {
          status = OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;
          return;
        }
        fork = std::make_unique<AssociativeRecord>();
        CopyDescriptor(*fork, record);
        std::uint64_t generation = 0;
        status = SnapshotRecord(record, fork->snapshot, generation);
      })) return Inspect(kind, source);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  void *handle = nullptr;
  status = StoreRecord(std::move(fork), kind, &handle);
  if (status == OBJC3_GENERIC_COLLECTION_OK) *out = static_cast<Handle>(handle);
  return status;
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

enum class Combination { Union, Intersection, Difference, SymmetricDifference, Merge };

Status CombineRecords(AssociativeRecord &left, AssociativeRecord &right,
                      Combination op, void **out) {
  if (!storage::SameOperations(KeyOps(left), KeyOps(right)) ||
      HashFn(left) != HashFn(right) || EqualFn(left) != EqualFn(right) ||
      (!left.is_set && !storage::SameOperations(ValueOps(left), ValueOps(right))))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  if (!KeyOps(left).copy_init || (!left.is_set && !ValueOps(left).copy_init))
    return OBJC3_GENERIC_COLLECTION_UNSUPPORTED_OPERATION;

  // Pin both versions at the same instant. Equality callbacks can edit or
  // release either handle, so all descriptor calls happen after unlocking.
  std::shared_ptr<Snapshot> a, b;
  if (&left == &right) {
    std::lock_guard lock(left.mutex);
    a = b = left.snapshot;
  } else {
    std::scoped_lock lock(left.mutex, right.mutex);
    a = left.snapshot;
    b = right.snapshot;
  }

  auto result = std::make_unique<AssociativeRecord>();
  CopyDescriptor(*result, left);
  if (a == b) {
    result->snapshot = op == Combination::Difference || op == Combination::SymmetricDifference
        ? std::make_shared<Snapshot>(a->indexed) : a;
    return StoreRecord(std::move(result), left.kind, out);
  }

  // Preserve the first key owner and slot. A merge selects the right value
  // for a match. Compare across hashes too to diagnose incoherent equality.
  const auto missing = b->entries.size();
  std::vector<std::size_t> match(a->entries.size(), missing);
  std::vector<bool> consumed(b->entries.size());
  std::size_t common = 0;
  for (std::size_t i = 0; i < a->entries.size(); ++i) {
    const auto &entry = a->entries[i];
    bool found = false;
    Status status = FindEntry(left, b, entry.key->data(), entry.hash, match[i], found);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    if (found) {
      if (consumed[match[i]]) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
      consumed[match[i]] = true;
      ++common;
    }
  }

  const bool keep_shared = op == Combination::Intersection ||
                           op == Combination::Union || op == Combination::Merge;
  const bool keep_left = op != Combination::Intersection;
  const bool keep_right = op != Combination::Intersection && op != Combination::Difference;
  const auto count = (keep_shared ? common : 0) +
                     (keep_left ? a->entries.size() - common : 0) +
                     (keep_right ? b->entries.size() - common : 0);
  if (count > kMaxEntries) return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
  result->snapshot = std::make_shared<Snapshot>(a->indexed);
  auto &entries = result->snapshot->entries;
  entries.reserve(count);
  for (std::size_t i = 0; i < match.size(); ++i) {
    const bool shared = match[i] != missing;
    if (!(shared ? keep_shared : keep_left)) continue;
    result->snapshot->Append(a->entries[i]);
    if (shared && op == Combination::Merge)
      entries.back().value = b->entries[match[i]].value;
  }
  if (keep_right) {
    for (std::size_t i = 0; i < consumed.size(); ++i)
      if (!consumed[i]) result->snapshot->Append(b->entries[i]);
  }
  return StoreRecord(std::move(result), left.kind, out);
}

template <typename Handle>
Status Combine(Handle left, Handle right, std::uint32_t kind,
               Combination op, Handle *out) try {
  if (!IsAligned(out, alignof(Handle)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  void *handle = nullptr;
  Status status = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  if (!AssociativeStorage().With(left, kind, [&](AssociativeRecord &a) {
        if (!AssociativeStorage().With(right, kind, [&](AssociativeRecord &b) {
              status = CombineRecords(a, b, op, &handle);
            })) status = Inspect(kind, right);
      })) return Inspect(kind, left);
  if (status == OBJC3_GENERIC_COLLECTION_OK) *out = static_cast<Handle>(handle);
  return status;
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

bool ValidSpan(const objc3_value_ops &ops, const void *data, std::size_t count) {
  const auto stride = Stride(ops);
  return stride && count <= std::numeric_limits<std::size_t>::max() / stride &&
         (data ? IsAligned(data, ops.payload_alignment) : !ops.payload_size);
}

enum class ReadKind { Keys, Values, Lookup, Contains };

Status ReadVersion(AssociativeRecord &record, ReadKind read, const void *keys,
                   std::size_t count, objc3_generic_array_t *out, uint8_t *flags) {
  std::shared_ptr<Snapshot> version;
  std::uint64_t generation = 0;
  Status status = SnapshotRecord(record, version, generation);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  std::vector<const void *> sources;
  if (read == ReadKind::Keys || read == ReadKind::Values) {
    sources.reserve(version->entries.size());
    for (const auto &entry : version->entries)
      sources.push_back((read == ReadKind::Keys ? entry.key : entry.value)->data());
  } else {
    if (count && !ValidSpan(KeyOps(record), keys, count))
      return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
    std::vector<uint8_t> staged;
    if (read == ReadKind::Contains) staged.reserve(count);
    else sources.reserve(count);
    const auto stride = Stride(KeyOps(record));
    for (std::size_t i = 0; i < count; ++i) {
      const auto *key = keys ? static_cast<const std::byte *>(keys) + i * stride : nullptr;
      std::uint64_t hash = 0;
      status = ComputeHash(record, key, hash);
      if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
      std::size_t index = 0;
      bool found = false;
      status = FindEntry(record, version, key, hash, index, found);
      if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
      if (read == ReadKind::Contains) staged.push_back(found);
      else if (!found) return OBJC3_GENERIC_COLLECTION_NOT_FOUND;
      else sources.push_back(version->entries[index].value->data());
    }
    if (read == ReadKind::Contains) {
      if (count) std::copy(staged.begin(), staged.end(), flags);
      return OBJC3_GENERIC_COLLECTION_OK;
    }
  }
  // Resolve every key before invoking any value copy callbacks.
  return storage::CopyToArray(read == ReadKind::Keys ? KeyOps(record) : ValueOps(record),
                              sources, out);
}

Status BulkRead(void *handle, std::uint32_t kind, ReadKind read, const void *keys,
                std::uint64_t count, objc3_generic_array_t *out, uint8_t *flags) try {
  if (read == ReadKind::Contains) {
    if (count && !flags) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  } else {
    if (!IsAligned(out, alignof(objc3_generic_array_t)))
      return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
    *out = nullptr;
  }
  if (count > kMaxEntries) return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  if (!AssociativeStorage().With(handle, kind, [&](AssociativeRecord &record) {
        result = ReadVersion(record, read, keys, count, out, flags);
      })) return Inspect(kind, handle);
  return result;
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

Status EditBatch(AssociativeRecord &record, const void *keys, const void *values,
                 std::size_t count, bool remove, std::uint64_t *changed) {
  if (!count) return OBJC3_GENERIC_COLLECTION_OK;
  if (!ValidSpan(KeyOps(record), keys, count) ||
      (!remove && !record.is_set && !ValidSpan(ValueOps(record), values, count)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  const auto stride = Stride(KeyOps(record));
  std::shared_ptr<Snapshot> before;
  std::uint64_t generation = 0;
  Status status = SnapshotRecord(record, before, generation);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  const auto size = before->entries.size();
  std::vector<bool> excluded;
  std::size_t removed = 0;
  if (remove) {
    excluded.resize(size);
    for (std::size_t i = 0; i < count; ++i) {
      const auto *key = keys ? static_cast<const std::byte *>(keys) + i * stride : nullptr;
      std::uint64_t hash = 0;
      status = ComputeHash(record, key, hash);
      if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
      bool found = false;
      std::size_t index = 0;
      status = FindEntry(record, before, key, hash, index, found);
      if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
      if (found && !excluded[index]) {
        excluded[index] = true;
        ++removed;
      }
    }
    if (!removed) return OBJC3_GENERIC_COLLECTION_OK;
  }

  // Share unchanged payloads across versions. A callback can reenter
  // the source, so Commit checks the generation captured before any callback.
  AssociativeRecord candidate;
  CopyDescriptor(candidate, record);
  candidate.snapshot = std::make_shared<Snapshot>(before->indexed);
  auto &entries = candidate.snapshot->entries;
  entries.reserve(remove ? size - removed : std::min<std::size_t>(kMaxEntries, size + count));
  for (std::size_t i = 0; i < size; ++i) {
    if (remove && excluded[i]) continue;
    candidate.snapshot->Append(before->entries[i]);
  }
  if (!remove) {
    status = BuildUnpublished(candidate, keys, values, count, stride,
                              record.is_set ? 0 : Stride(ValueOps(record)));
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
    if (record.is_set && entries.size() == size) return OBJC3_GENERIC_COLLECTION_OK;
  }
  const auto delta = remove ? removed : entries.size() - size;
  status = Commit(record, generation, std::move(candidate.snapshot));
  if (status == OBJC3_GENERIC_COLLECTION_OK) *changed = delta;
  return status;
}

Status Batch(void *handle, std::uint32_t kind, const void *keys,
             const void *values, std::uint64_t count, bool remove,
             std::uint64_t *changed) try {
  if (!IsAligned(changed, alignof(std::uint64_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *changed = 0;
  if (count > kMaxEntries) return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
  Status status = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  if (!AssociativeStorage().With(handle, kind, [&](AssociativeRecord &record) {
        status = EditBatch(record, keys, values, static_cast<std::size_t>(count),
                           remove, changed);
      })) return Inspect(kind, handle);
  return status;
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

Status StoreIterator(void *owner, std::uint32_t owner_kind,
                     std::uint64_t generation,
                     objc3_generic_associative_iterator_t *out) {
  if (!AssociativeStorage().Retain(owner, owner_kind)) {
    Status status = Inspect(owner_kind, owner);
    return status == OBJC3_GENERIC_COLLECTION_OK
        ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED : status;
  }
  std::unique_ptr<AssocIterator> iterator;
  try { iterator = std::make_unique<AssocIterator>(); }
  catch (const std::bad_alloc &) {
    (void)AssociativeStorage().Release(owner, owner_kind);
    return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
  }
  iterator->owner = owner;
  iterator->owner_kind = owner_kind;
  iterator->generation = generation;
  void *handle = IteratorStorage().Store(std::move(iterator), kIteratorKind);
  if (!handle) return IteratorStorage().AtCapacity()
      ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED
      : OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY;
  *out = static_cast<objc3_generic_associative_iterator_t>(handle);
  return OBJC3_GENERIC_COLLECTION_OK;
}

Status Count(std::uint32_t kind, const void *handle, std::uint64_t *out) {
  if (!IsAligned(out, alignof(std::uint64_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = 0;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  bool found = AssociativeStorage().With(handle, kind, [&](AssociativeRecord &record) {
    std::shared_ptr<Snapshot> snapshot; std::uint64_t generation = 0;
    result = SnapshotRecord(record, snapshot, generation);
    if (result == OBJC3_GENERIC_COLLECTION_OK) *out = snapshot->entries.size();
  });
  return found ? result : Inspect(kind, handle);
}

Status IteratorNext(AssocIterator &iterator, int *out_has, void *out_key,
                    void *out_value) {
  std::size_t position = 0;
  {
    std::lock_guard<std::mutex> lock(iterator.mutex);
    position = iterator.position;
  }
  std::shared_ptr<Snapshot> snapshot;
  std::uint64_t generation = 0;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  bool owner_found = AssociativeStorage().With(iterator.owner,
      iterator.owner_kind, [&](AssociativeRecord &record) {
        result = SnapshotRecord(record, snapshot, generation);
      });
  if (!owner_found) return Inspect(iterator.owner_kind, iterator.owner);
  if (result != OBJC3_GENERIC_COLLECTION_OK) return result;
  if (generation != iterator.generation)
    return OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION;
  if (position >= snapshot->entries.size()) return OBJC3_GENERIC_COLLECTION_OK;

  objc3_value_ops key_ops{};
  objc3_value_ops value_ops{};
  bool is_set = false;
  owner_found = AssociativeStorage().With(iterator.owner, iterator.owner_kind,
      [&](AssociativeRecord &record) {
        key_ops = KeyOps(record);
        is_set = record.is_set;
        if (!is_set) value_ops = ValueOps(record);
      });
  if (!owner_found) return Inspect(iterator.owner_kind, iterator.owner);
  result = CopyOut(key_ops, snapshot->entries[position].key->data(), out_key);
  if (result != OBJC3_GENERIC_COLLECTION_OK) return result;
  bool key_owned_by_caller = out_key != nullptr;
  bool value_owned_by_caller = false;
  if (!is_set) {
    result = CopyOut(value_ops, snapshot->entries[position].value->data(), out_value);
    if (result != OBJC3_GENERIC_COLLECTION_OK) {
      if (key_owned_by_caller) { try { key_ops.destroy(out_key); } catch (...) {} }
      return result;
    }
    value_owned_by_caller = out_value != nullptr;
  }

  std::shared_ptr<Snapshot> after;
  std::uint64_t after_generation = 0;
  bool still_live = AssociativeStorage().With(iterator.owner,
      iterator.owner_kind, [&](AssociativeRecord &record) {
        result = SnapshotRecord(record, after, after_generation);
      });
  if (!still_live || result != OBJC3_GENERIC_COLLECTION_OK ||
      after_generation != iterator.generation) {
    if (key_owned_by_caller) { try { key_ops.destroy(out_key); } catch (...) {} }
    if (value_owned_by_caller) { try { value_ops.destroy(out_value); } catch (...) {} }
    return OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION;
  }
  bool conflict = false;
  {
    std::lock_guard<std::mutex> lock(iterator.mutex);
    conflict = iterator.position != position;
    if (!conflict) ++iterator.position;
  }
  if (conflict) {
    if (key_owned_by_caller) { try { key_ops.destroy(out_key); } catch (...) {} }
    if (value_owned_by_caller) { try { value_ops.destroy(out_value); } catch (...) {} }
    return OBJC3_GENERIC_COLLECTION_CONCURRENT_ADVANCE;
  }
  *out_has = 1;
  return OBJC3_GENERIC_COLLECTION_OK;
}

Status IteratorNextApi(objc3_generic_associative_iterator_t iterator,
                       int *out_has, void *out_key, void *out_value) {
  if (!IsAligned(out_has, alignof(int)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out_has = 0;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  bool found = IteratorStorage().With(iterator, kIteratorKind,
      [&](AssocIterator &value) {
        result = IteratorNext(value, out_has, out_key, out_value);
      });
  return found ? result : InspectIterator(iterator);
}

template <typename Handle>
Status RetainRecord(std::uint32_t kind, Handle handle, Handle *out) {
  if (!IsAligned(out, alignof(Handle)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  if (!AssociativeStorage().Retain(handle, kind)) {
    Status result = Inspect(kind, handle);
    return result == OBJC3_GENERIC_COLLECTION_OK
        ? OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED : result;
  }
  *out = handle;
  return OBJC3_GENERIC_COLLECTION_OK;
}

}  // namespace

#ifdef OBJC3_GENERIC_ASSOCIATIVE_STORAGE_TESTING
extern "C" std::uint64_t objc3_test_associative_probes() { return key_probes; }
extern "C" std::size_t objc3_test_associative_token_count() {
  return AssociativeStorage().TokenCount();
}
extern "C" std::size_t objc3_test_associative_live_count() {
  return AssociativeStorage().LiveCount();
}
#endif

extern "C" objc3_service_status objc3_generic_i32_compare(
    const void *a, const void *b, void *, int *out) {
  return IntegerOps<int32_t>::Compare(a, b, out);
}
extern "C" objc3_service_status objc3_generic_i64_compare(
    const void *a, const void *b, void *, int *out) {
  return IntegerOps<int64_t>::Compare(a, b, out);
}

extern "C" const objc3_value_ops *objc3_generic_i32_value_ops() {
  return &IntegerOps<int32_t>::ops;
}
extern "C" const objc3_generic_map_descriptor *objc3_generic_i32_map_descriptor() {
  return &IntegerOps<int32_t>::map;
}
extern "C" const objc3_generic_set_descriptor *objc3_generic_i32_set_descriptor() {
  return &IntegerOps<int32_t>::set;
}
extern "C" const objc3_value_ops *objc3_generic_i64_value_ops() {
  return &IntegerOps<int64_t>::ops;
}
extern "C" const objc3_generic_map_descriptor *objc3_generic_i64_map_descriptor() {
  return &IntegerOps<int64_t>::map;
}
extern "C" const objc3_generic_set_descriptor *objc3_generic_i64_set_descriptor() {
  return &IntegerOps<int64_t>::set;
}
namespace {
template <typename Handle>
Status FromArrays(std::unique_ptr<AssociativeRecord> record, objc3_generic_array_t keys,
                  objc3_generic_array_t values, bool frequencies, Handle *out) {
  struct Builder {
    AssociativeRecord &record;
    std::vector<int64_t> *counts;
  };
  std::vector<int64_t> counts;
  Builder builder{*record, frequencies ? &counts : nullptr};
  auto visit = [](const void *key, const void *value, void *context) {
    auto &state = *static_cast<Builder *>(context);
    return AddEntry(state.record, key, value, state.counts);
  };
  const auto &value_ops = frequencies || record->is_set ? KeyOps(*record) : ValueOps(*record);
  auto status = storage::VisitArrayPairs(keys, KeyOps(*record), values, value_ops, visit, &builder);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  for (std::size_t i = 0; i < counts.size(); ++i) {
    status = CopyPayload(record->snapshot->entries[i].value, &counts[i], ValueOps(*record));
    if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  }
  const auto kind = record->kind;
  void *stored = nullptr;
  status = StoreRecord(std::move(record), kind, &stored);
  if (status == OBJC3_GENERIC_COLLECTION_OK) *out = static_cast<Handle>(stored);
  return status;
}
}  // namespace

extern "C" Status objc3_generic_map_from_arrays(const objc3_generic_map_descriptor *descriptor,
    objc3_generic_array_t keys, objc3_generic_array_t values, objc3_generic_map_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_map_t))) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  const auto status = ValidateMapDescriptor(descriptor);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  return FromArrays(MakeUnpublishedRecord(*descriptor, kMapKind, false), keys, values, false, out);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

extern "C" Status objc3_generic_set_from_array(const objc3_generic_set_descriptor *descriptor,
    objc3_generic_array_t array, objc3_generic_set_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_set_t))) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  const auto status = ValidateSetDescriptor(descriptor);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  return FromArrays(MakeUnpublishedRecord(*descriptor, kSetKind, true), array, array, false, out);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

extern "C" Status objc3_generic_array_frequencies(const objc3_generic_set_descriptor *descriptor,
    objc3_generic_array_t array, objc3_generic_map_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_map_t))) return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  const auto status = ValidateSetDescriptor(descriptor);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  const objc3_generic_map_descriptor map = {sizeof(objc3_generic_map_descriptor),
      OBJC3_GENERIC_ASSOCIATIVE_DESCRIPTOR_VERSION, descriptor->key_ops,
      IntegerOps<int64_t>::ops, descriptor->hash, descriptor->equal};
  return FromArrays(MakeUnpublishedRecord(map, kMapKind, false), array, array, true, out);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

extern "C" Status objc3_generic_map_entries(objc3_generic_map_t map,
    objc3_generic_array_t *keys, objc3_generic_array_t *values) try {
  if (!IsAligned(keys, alignof(objc3_generic_array_t)) ||
      !IsAligned(values, alignof(objc3_generic_array_t)) || keys == values)
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *keys = *values = nullptr;
  Status status = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  if (!AssociativeStorage().With(map, kMapKind, [&](AssociativeRecord &record) {
    std::shared_ptr<Snapshot> version;
    std::uint64_t generation = 0;
    status = SnapshotRecord(record, version, generation);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return;
    std::vector<const void *> sources;
    sources.reserve(version->entries.size());
    for (const auto &entry : version->entries) sources.push_back(entry.key->data());
    objc3_generic_array_t first = nullptr;
    status = storage::CopyToArray(KeyOps(record), sources, &first);
    if (status != OBJC3_GENERIC_COLLECTION_OK) return;
    std::unique_ptr<objc3_generic_array_opaque, decltype(&objc3_generic_array_release)>
        cleanup(first, objc3_generic_array_release);
    sources.clear();
    for (const auto &entry : version->entries) sources.push_back(entry.value->data());
    status = storage::CopyToArray(ValueOps(record), sources, values);
    if (status == OBJC3_GENERIC_COLLECTION_OK) *keys = cleanup.release();
  })) return Inspect(kMapKind, map);
  return status;
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

extern "C" Status objc3_generic_map_keys(objc3_generic_map_t map, objc3_generic_array_t *out) {
  return BulkRead(map, kMapKind, ReadKind::Keys, nullptr, 0, out, nullptr);
}
extern "C" Status objc3_generic_map_values(objc3_generic_map_t map, objc3_generic_array_t *out) {
  return BulkRead(map, kMapKind, ReadKind::Values, nullptr, 0, out, nullptr);
}
extern "C" Status objc3_generic_set_elements(objc3_generic_set_t set, objc3_generic_array_t *out) {
  return BulkRead(set, kSetKind, ReadKind::Keys, nullptr, 0, out, nullptr);
}
extern "C" Status objc3_generic_map_lookup_many(objc3_generic_map_t map,
    const void *keys, uint64_t count, objc3_generic_array_t *out) {
  return BulkRead(map, kMapKind, ReadKind::Lookup, keys, count, out, nullptr);
}
extern "C" Status objc3_generic_map_contains_many(objc3_generic_map_t map,
    const void *keys, uint64_t count, uint8_t *flags) {
  return BulkRead(map, kMapKind, ReadKind::Contains, keys, count, nullptr, flags);
}
extern "C" Status objc3_generic_set_contains_many(objc3_generic_set_t set,
    const void *keys, uint64_t count, uint8_t *flags) {
  return BulkRead(set, kSetKind, ReadKind::Contains, keys, count, nullptr, flags);
}

extern "C" Status objc3_generic_set_union(
    objc3_generic_set_t left, objc3_generic_set_t right,
    objc3_generic_set_t *out) {
  return Combine(left, right, kSetKind, Combination::Union, out);
}

extern "C" Status objc3_generic_set_intersection(
    objc3_generic_set_t left, objc3_generic_set_t right,
    objc3_generic_set_t *out) {
  return Combine(left, right, kSetKind, Combination::Intersection, out);
}

extern "C" Status objc3_generic_set_difference(
    objc3_generic_set_t left, objc3_generic_set_t right,
    objc3_generic_set_t *out) {
  return Combine(left, right, kSetKind, Combination::Difference, out);
}

extern "C" Status objc3_generic_set_symmetric_difference(
    objc3_generic_set_t left, objc3_generic_set_t right,
    objc3_generic_set_t *out) {
  return Combine(left, right, kSetKind, Combination::SymmetricDifference, out);
}

extern "C" Status objc3_generic_map_merge(
    objc3_generic_map_t left, objc3_generic_map_t right,
    objc3_generic_map_t *out) {
  return Combine(left, right, kMapKind, Combination::Merge, out);
}

extern "C" Status objc3_generic_map_create_empty(
    const objc3_generic_map_descriptor *descriptor,
    objc3_generic_map_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_map_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  Status status = ValidateMapDescriptor(descriptor);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  void *handle = nullptr;
  status = CreateEmpty(*descriptor, kMapKind, false, &handle);
  if (status == OBJC3_GENERIC_COLLECTION_OK)
    *out = static_cast<objc3_generic_map_t>(handle);
  return status;
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

extern "C" Status objc3_generic_map_create(
    const objc3_generic_map_descriptor *descriptor, const void *keys,
    const void *values, std::uint64_t count, objc3_generic_map_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_map_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  Status status = ValidateMapDescriptor(descriptor);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  if (count > kMaxEntries) return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
  const std::size_t key_stride = Stride(descriptor->key_ops);
  const std::size_t value_stride = Stride(descriptor->value_ops);
  if (key_stride == 0 || value_stride == 0 ||
      (key_stride != 0 && count > std::numeric_limits<std::size_t>::max() / key_stride) ||
      (value_stride != 0 && count > std::numeric_limits<std::size_t>::max() / value_stride) ||
      (count && descriptor->key_ops.payload_size && !keys) ||
      (count && descriptor->value_ops.payload_size && !values) ||
      (keys && count &&
       !IsAligned(keys, static_cast<std::size_t>(descriptor->key_ops.payload_alignment))) ||
      (values && count &&
       !IsAligned(values, static_cast<std::size_t>(descriptor->value_ops.payload_alignment))))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  auto record = MakeUnpublishedRecord(*descriptor, kMapKind, false);
  status = BuildUnpublished(*record, keys, values, static_cast<std::size_t>(count), key_stride, value_stride);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  void *handle = nullptr;
  status = StoreRecord(std::move(record), kMapKind, &handle);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  *out = static_cast<objc3_generic_map_t>(handle);
  return OBJC3_GENERIC_COLLECTION_OK;
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

extern "C" Status objc3_generic_map_snapshot(
    objc3_generic_map_t source, objc3_generic_map_t *out) {
  return ForkRecord(source, kMapKind, out);
}

extern "C" Status objc3_generic_map_insert_many(
    objc3_generic_map_t handle, const void *keys, const void *values,
    std::uint64_t count, std::uint64_t *out_inserted) {
  return Batch(handle, kMapKind, keys, values, count, false, out_inserted);
}

extern "C" Status objc3_generic_map_remove_many(
    objc3_generic_map_t handle, const void *keys,
    std::uint64_t count, std::uint64_t *out_removed) {
  return Batch(handle, kMapKind, keys, nullptr, count, true, out_removed);
}

extern "C" Status objc3_generic_map_retain(objc3_generic_map_t map,
    objc3_generic_map_t *out) try {
  return RetainRecord(kMapKind, map, out);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_map_release(objc3_generic_map_t map) try {
  return AssociativeStorage().Release(map, kMapKind)
      ? OBJC3_GENERIC_COLLECTION_OK : Inspect(kMapKind, map);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_map_count(objc3_generic_map_t map,
    std::uint64_t *out) try {
  return Count(kMapKind, map, out);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_map_insert(objc3_generic_map_t map,
    const void *key, const void *value, int *out_inserted) try {
  if (!IsAligned(out_inserted, alignof(int)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out_inserted = 0;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  bool found = AssociativeStorage().With(map, kMapKind,
      [&](AssociativeRecord &record) { result = Insert(record, key, value, out_inserted); });
  return found ? result : Inspect(kMapKind, map);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_map_lookup(objc3_generic_map_t map,
    const void *key, int *out_has, void *out_value) try {
  if (!IsAligned(out_has, alignof(int)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out_has = 0;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  bool found = AssociativeStorage().With(map, kMapKind,
      [&](AssociativeRecord &record) {
        std::shared_ptr<Snapshot> snapshot; std::uint64_t generation = 0;
        result = SnapshotRecord(record, snapshot, generation);
        if (result != OBJC3_GENERIC_COLLECTION_OK) return;
        std::uint64_t hash = 0;
        result = ComputeHash(record, key, hash);
        if (result != OBJC3_GENERIC_COLLECTION_OK) return;
        std::size_t index = 0; bool present = false;
        result = FindEntry(record, snapshot, key, hash, index, present);
        if (result != OBJC3_GENERIC_COLLECTION_OK || !present) return;
        *out_has = 1;
        result = CopyOut(ValueOps(record), snapshot->entries[index].value->data(),
                         out_value);
      });
  return found ? result : Inspect(kMapKind, map);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_map_remove(objc3_generic_map_t map,
    const void *key, int *out_removed) try {
  if (!IsAligned(out_removed, alignof(int)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out_removed = 0;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  bool found = AssociativeStorage().With(map, kMapKind,
      [&](AssociativeRecord &record) { result = Remove(record, key, out_removed); });
  return found ? result : Inspect(kMapKind, map);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_map_iterator(objc3_generic_map_t map,
    objc3_generic_associative_iterator_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_associative_iterator_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  std::uint64_t generation = 0;
  bool found = AssociativeStorage().With(map, kMapKind,
      [&](AssociativeRecord &record) {
        std::shared_ptr<Snapshot> snapshot;
        result = SnapshotRecord(record, snapshot, generation);
      });
  if (!found) return Inspect(kMapKind, map);
  if (result != OBJC3_GENERIC_COLLECTION_OK) return result;
  return StoreIterator(map, kMapKind, generation, out);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }

extern "C" Status objc3_generic_set_create_empty(
    const objc3_generic_set_descriptor *descriptor,
    objc3_generic_set_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_set_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  Status status = ValidateSetDescriptor(descriptor);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  void *handle = nullptr;
  status = CreateEmpty(*descriptor, kSetKind, true, &handle);
  if (status == OBJC3_GENERIC_COLLECTION_OK)
    *out = static_cast<objc3_generic_set_t>(handle);
  return status;
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_set_create(const objc3_generic_set_descriptor *descriptor,
    const void *values, std::uint64_t count, objc3_generic_set_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_set_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  Status status = ValidateSetDescriptor(descriptor);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  const std::size_t stride = Stride(descriptor->key_ops);
  if (count > kMaxEntries) return OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED;
  if (stride == 0 || count > std::numeric_limits<std::size_t>::max() / stride ||
      (count && descriptor->key_ops.payload_size && !values) ||
      (values && count &&
       !IsAligned(values, static_cast<std::size_t>(descriptor->key_ops.payload_alignment))))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  auto record = MakeUnpublishedRecord(*descriptor, kSetKind, true);
  status = BuildUnpublished(*record, values, nullptr, static_cast<std::size_t>(count), stride, 0);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  void *handle = nullptr;
  status = StoreRecord(std::move(record), kSetKind, &handle);
  if (status != OBJC3_GENERIC_COLLECTION_OK) return status;
  *out = static_cast<objc3_generic_set_t>(handle);
  return OBJC3_GENERIC_COLLECTION_OK;
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_set_snapshot(
    objc3_generic_set_t source, objc3_generic_set_t *out) {
  return ForkRecord(source, kSetKind, out);
}

extern "C" Status objc3_generic_set_insert_many(
    objc3_generic_set_t handle, const void *keys,
    std::uint64_t count, std::uint64_t *out_inserted) {
  return Batch(handle, kSetKind, keys, nullptr, count, false, out_inserted);
}

extern "C" Status objc3_generic_set_remove_many(
    objc3_generic_set_t handle, const void *keys,
    std::uint64_t count, std::uint64_t *out_removed) {
  return Batch(handle, kSetKind, keys, nullptr, count, true, out_removed);
}

extern "C" Status objc3_generic_set_retain(objc3_generic_set_t set,
    objc3_generic_set_t *out) try {
  return RetainRecord(kSetKind, set, out);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_set_release(objc3_generic_set_t set) try {
  return AssociativeStorage().Release(set, kSetKind)
      ? OBJC3_GENERIC_COLLECTION_OK : Inspect(kSetKind, set);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_set_count(objc3_generic_set_t set,
    std::uint64_t *out) try {
  return Count(kSetKind, set, out);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_set_insert(objc3_generic_set_t set,
    const void *value, int *out_inserted) try {
  if (!IsAligned(out_inserted, alignof(int)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out_inserted = 0;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  bool found = AssociativeStorage().With(set, kSetKind,
      [&](AssociativeRecord &record) { result = Insert(record, value, nullptr, out_inserted); });
  return found ? result : Inspect(kSetKind, set);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_set_contains(objc3_generic_set_t set,
    const void *value, int *out_contains) try {
  if (!IsAligned(out_contains, alignof(int)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out_contains = 0;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  bool found = AssociativeStorage().With(set, kSetKind,
      [&](AssociativeRecord &record) {
        std::shared_ptr<Snapshot> snapshot; std::uint64_t generation = 0;
        result = SnapshotRecord(record, snapshot, generation);
        if (result != OBJC3_GENERIC_COLLECTION_OK) return;
        std::uint64_t hash = 0;
        result = ComputeHash(record, value, hash);
        if (result != OBJC3_GENERIC_COLLECTION_OK) return;
        std::size_t index = 0; bool present = false;
        result = FindEntry(record, snapshot, value, hash, index, present);
        if (result == OBJC3_GENERIC_COLLECTION_OK) *out_contains = present ? 1 : 0;
      });
  return found ? result : Inspect(kSetKind, set);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_set_remove(objc3_generic_set_t set,
    const void *value, int *out_removed) try {
  if (!IsAligned(out_removed, alignof(int)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out_removed = 0;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  bool found = AssociativeStorage().With(set, kSetKind,
      [&](AssociativeRecord &record) { result = Remove(record, value, out_removed); });
  return found ? result : Inspect(kSetKind, set);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_set_iterator(objc3_generic_set_t set,
    objc3_generic_associative_iterator_t *out) try {
  if (!IsAligned(out, alignof(objc3_generic_associative_iterator_t)))
    return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
  *out = nullptr;
  Status result = OBJC3_GENERIC_COLLECTION_STALE_HANDLE;
  std::uint64_t generation = 0;
  bool found = AssociativeStorage().With(set, kSetKind,
      [&](AssociativeRecord &record) {
        std::shared_ptr<Snapshot> snapshot;
        result = SnapshotRecord(record, snapshot, generation);
      });
  if (!found) return Inspect(kSetKind, set);
  if (result != OBJC3_GENERIC_COLLECTION_OK) return result;
  return StoreIterator(set, kSetKind, generation, out);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_associative_iterator_release(
    objc3_generic_associative_iterator_t iterator) try {
  return IteratorStorage().Release(iterator, kIteratorKind)
      ? OBJC3_GENERIC_COLLECTION_OK : InspectIterator(iterator);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
extern "C" Status objc3_generic_associative_iterator_next(
    objc3_generic_associative_iterator_t iterator, int *out_has,
    void *out_key, void *out_value) try {
  return IteratorNextApi(iterator, out_has, out_key, out_value);
} catch (const std::bad_alloc &) { return OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY; }
  catch (...) { return OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT; }
