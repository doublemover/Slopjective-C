#include "runtime/public/generic_associative_service.h"
#include "runtime/stdlib/opaque_service_storage.h"
#include "runtime/stdlib/stdlib_service_contract.h"
#include "runtime/stdlib/text_utf8_decode.h"

#include <algorithm>
#include <cstdint>
#include <cstring>
#include <limits>
#include <memory>
#include <mutex>
#include <new>
#include <utility>
#include <vector>

namespace {
namespace storage = objc3c::runtime::stdlib_runtime;
using objc3c::runtime::text_utf8::TryDecodeUtf8Scalars;
struct TextV2Value {
  // Published text bytes and boundaries are immutable. Registry With leases
  // keep the complete value alive while trusted operations read either table.
  std::vector<unsigned char> bytes;
  std::vector<std::uint32_t> scalar_offsets;
};
struct TextBuilderV2Value {
  std::mutex mutex;
  std::vector<unsigned char> bytes;
  std::vector<std::uint32_t> scalar_offsets{0};
};
storage::OpaqueServiceStorage<TextV2Value> &TextV2Storage() {
  static storage::OpaqueServiceStorage<TextV2Value> storage;
  return storage;
}
storage::OpaqueServiceStorage<TextBuilderV2Value> &TextBuilderV2Storage() {
  static storage::OpaqueServiceStorage<TextBuilderV2Value> storage;
  return storage;
}
constexpr std::uint32_t kTextV2Kind = 1;
constexpr std::uint32_t kTextBuilderV2Kind = 2;
constexpr std::size_t kTextV2MaxBytes = 1U << 20;

int TextV2RegistryStatus(
    storage::OpaqueServiceStorage<TextV2Value>::Status status) {
  using RegistryStatus = storage::OpaqueServiceStorage<TextV2Value>::Status;
  switch (status) {
    case RegistryStatus::Ok: return OBJC3_STDLIB_V2_OK;
    case RegistryStatus::WrongKind: return OBJC3_STDLIB_V2_WRONG_KIND;
    case RegistryStatus::StaleHandle: return OBJC3_STDLIB_V2_STALE_HANDLE;
    case RegistryStatus::InvalidHandle:
    default: return OBJC3_STDLIB_V2_INVALID_HANDLE;
  }
}

int TextBuilderV2RegistryStatus(
    storage::OpaqueServiceStorage<TextBuilderV2Value>::Status status) {
  using RegistryStatus =
      storage::OpaqueServiceStorage<TextBuilderV2Value>::Status;
  switch (status) {
    case RegistryStatus::Ok: return OBJC3_STDLIB_V2_OK;
    case RegistryStatus::WrongKind: return OBJC3_STDLIB_V2_WRONG_KIND;
    case RegistryStatus::StaleHandle: return OBJC3_STDLIB_V2_STALE_HANDLE;
    case RegistryStatus::InvalidHandle:
    default: return OBJC3_STDLIB_V2_INVALID_HANDLE;
  }
}

#ifdef OBJC3_TEXT_CONSTRUCTION_TESTING
thread_local uint64_t text_copied_bytes = 0;
#endif
void RecordByteCopy(std::size_t bytes) {
#ifdef OBJC3_TEXT_CONSTRUCTION_TESTING
  text_copied_bytes += bytes;
#else
  (void)bytes;
#endif
}
template <class T>
void ReserveTextGrowth(std::vector<T> &values, std::size_t required,
                        std::size_t limit) {
  if (required <= values.capacity()) return;
  const auto grown = std::min(limit, std::max<std::size_t>(16, values.capacity() * 2));
  values.reserve(std::max(required, grown));
}
// Accept only complete, validated owned values. No unchecked caller bytes can
// reach publication without going through the authoritative decoder.
int PublishValidatedText(std::unique_ptr<TextV2Value> value, objc3_text_v2_t *out) {
  void *handle = TextV2Storage().Store(std::move(value), kTextV2Kind);
  if (!handle) return TextV2Storage().AtCapacity() ? OBJC3_STDLIB_V2_CAPACITY_EXCEEDED
                                                : OBJC3_STDLIB_V2_OUT_OF_MEMORY;
  *out = static_cast<objc3_text_v2_t>(handle);
  return OBJC3_STDLIB_V2_OK;
}
int AppendValidatedText(objc3_text_builder_v2_t builder,
                        const unsigned char *bytes, std::size_t byte_count,
                        const std::uint32_t *offsets, std::size_t offset_count) {
  int status = OBJC3_STDLIB_V2_OK;
  const bool found = TextBuilderV2Storage().With(builder, kTextBuilderV2Kind,
      [&](TextBuilderV2Value &value) {
        std::lock_guard<std::mutex> lock(value.mutex);
        const auto old_size = value.bytes.size();
        if (byte_count > kTextV2MaxBytes - old_size) {
          status = OBJC3_STDLIB_V2_CAPACITY_EXCEEDED;
          return;
        }
        // Reserve both tables before changing either logical sequence. A
        // failed reservation changes capacity only, never builder contents.
        const auto old_capacity = value.bytes.capacity();
        ReserveTextGrowth(value.bytes, old_size + byte_count, kTextV2MaxBytes);
        if (old_capacity != value.bytes.capacity()) RecordByteCopy(old_size);
        ReserveTextGrowth(value.scalar_offsets, value.scalar_offsets.size() + offset_count - 1,
                           kTextV2MaxBytes + 1);
        if (byte_count) value.bytes.insert(value.bytes.end(), bytes, bytes + byte_count);
        RecordByteCopy(byte_count);
        for (std::size_t i = 1; i < offset_count; ++i)
          value.scalar_offsets.push_back(static_cast<std::uint32_t>(old_size + offsets[i] - offsets[0]));
      });
  return found ? status : TextBuilderV2RegistryStatus(
      TextBuilderV2Storage().Inspect(builder, kTextBuilderV2Kind));
}


// The registry lease keeps both immutable tables alive throughout the callback.
template <class Operation>
int WithScalarRange(objc3_text_v2_t text, uint64_t start, uint64_t count,
                    Operation operation) {
  int status = OBJC3_STDLIB_V2_OUT_OF_BOUNDS;
  if (!TextV2Storage().With(text, kTextV2Kind, [&](const TextV2Value &value) {
        const auto available = value.scalar_offsets.size() - 1;
        if (start <= available && count <= available - start)
          status = operation(value, value.scalar_offsets[start],
                             value.scalar_offsets[start + count]);
      }))
    return TextV2RegistryStatus(TextV2Storage().Inspect(text, kTextV2Kind));
  return status;
}

void CopyScalarRange(TextV2Value &result, const TextV2Value &source,
                     std::size_t begin, std::size_t end) {
  const auto first = source.scalar_offsets[begin];
  const auto last = source.scalar_offsets[end];
  const auto base = result.bytes.size();
  result.bytes.insert(result.bytes.end(), source.bytes.begin() + first,
                      source.bytes.begin() + last);
  RecordByteCopy(last - first);
  for (auto i = begin + 1; i <= end; ++i)
    result.scalar_offsets.push_back(static_cast<uint32_t>(
        base + source.scalar_offsets[i] - first));
}

// Complete UTF-8 needles start on a lead byte and end at a scalar boundary.
// Use a bounded direct search for short needles and a prefix table for long
// ones so repeated prefixes cannot cause quadratic rescanning.
class TextPattern {
 public:
  TextPattern(const unsigned char *bytes, std::size_t length)
      : bytes_(bytes), length_(length) {
    if (length <= 16) return;
    prefix_.resize(length);
    for (std::size_t i = 1, matched = 0; i < length; ++i) {
      matched = Advance(matched, bytes[i]);
      prefix_[i] = static_cast<uint32_t>(matched);
    }
  }

  std::size_t Find(const std::vector<unsigned char> &source, std::size_t start) const {
    if (length_ > source.size() - start) return source.size();
    if (prefix_.empty()) {
      const auto begin = source.data() + start;
      const auto end = source.data() + source.size();
      return static_cast<std::size_t>(
          std::search(begin, end, bytes_, bytes_ + length_) - source.data());
    }
    for (std::size_t i = start, matched = 0; i < source.size(); ++i) {
      matched = Advance(matched, source[i]);
      if (matched == length_) return i + 1 - length_;
    }
    return source.size();
  }

  template <typename Callback>
  void Matches(const std::vector<unsigned char> &source, Callback callback) const {
    std::size_t start = 0;
    while (start < source.size()) {
      const auto match = Find(source, start);
      if (match == source.size()) break;
      callback(match);
      start = match + length_;
    }
  }

 private:
  std::size_t Advance(std::size_t matched, unsigned char byte) const {
    while (matched && bytes_[matched] != byte) matched = prefix_[matched - 1];
    return matched + (bytes_[matched] == byte);
  }

  const unsigned char *bytes_;
  std::size_t length_;
  std::vector<uint32_t> prefix_;
};

template <class Operation>
int WithText(objc3_text_v2_t text, Operation operation) {
  int status = OBJC3_STDLIB_V2_OK;
  if (!TextV2Storage().With(text, kTextV2Kind, [&](const TextV2Value &value) {
        status = operation(value);
      }))
    return TextV2RegistryStatus(TextV2Storage().Inspect(text, kTextV2Kind));
  return status;
}

int FindText(objc3_text_v2_t text, const char *needle, uint64_t length,
             uint64_t start, bool scalars, int *found, uint64_t *index) {
  if (!found || !index || (!needle && length)) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *found = 0;
  *index = 0;
  if (length > kTextV2MaxBytes) return OBJC3_STDLIB_V2_CAPACITY_EXCEEDED;
  const auto *bytes = reinterpret_cast<const unsigned char *>(needle);
  int decoded = 0;
  if (!TryDecodeUtf8Scalars(bytes, static_cast<int>(length), decoded, nullptr))
    return OBJC3_STDLIB_V2_INVALID_UTF8;
  try {
    return WithText(text, [&](const TextV2Value &value) {
      const auto &offsets = value.scalar_offsets;
      if (start > (scalars ? offsets.size() - 1 : value.bytes.size()))
        return OBJC3_STDLIB_V2_OUT_OF_BOUNDS;
      if (!length) {
        *found = 1;
        *index = start;
        return OBJC3_STDLIB_V2_OK;
      }
      const auto first = scalars ? offsets[start] : start;
      if (length > value.bytes.size() - first) return OBJC3_STDLIB_V2_OK;
      const auto match = TextPattern(bytes, length).Find(value.bytes, first);
      if (match != value.bytes.size()) {
        *found = 1;
        *index = scalars ? static_cast<uint64_t>(
            std::lower_bound(offsets.begin() + start, offsets.end(), match) - offsets.begin()) : match;
      }
      return OBJC3_STDLIB_V2_OK;
    });
  } catch (const std::bad_alloc &) { return OBJC3_STDLIB_V2_OUT_OF_MEMORY; }
}

template <typename Operation>
int WithMatches(objc3_text_v2_t text, objc3_text_v2_t needle, Operation operation) {
  try {
    return WithText(text, [&](const TextV2Value &source) {
      return WithText(needle, [&](const TextV2Value &key) -> int {
        if (key.bytes.empty()) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
        const TextPattern pattern(key.bytes.data(), key.bytes.size());
        std::size_t count = 0;
        pattern.Matches(source.bytes, [&](std::size_t) { ++count; });
        return operation(source, key, pattern, count);
      });
    });
  } catch (const std::bad_alloc &) { return OBJC3_STDLIB_V2_OUT_OF_MEMORY; }
}

// Advance through the scalar index once even for a match at every byte.
template <class Emit>
void ScalarMatches(const TextV2Value &source, const TextV2Value &key,
                   const TextPattern &pattern, Emit emit) {
  std::size_t scalar = 0;
  const auto width = key.scalar_offsets.size() - 1;
  pattern.Matches(source.bytes, [&](std::size_t byte) {
    while (source.scalar_offsets[scalar] < byte) ++scalar;
    emit(scalar, width);
    scalar += width;
  });
}

template <class Emit>
void LineRanges(const TextV2Value &source, Emit emit) {
  const auto size = source.scalar_offsets.size() - 1;
  std::size_t start = 0;
  for (std::size_t i = 0; i < size; ++i) {
    const auto byte = source.scalar_offsets[i];
    const auto *p = source.bytes.data() + byte;
    // Construction already checked UTF-8, so each lead byte guarantees
    // the continuation bytes inspected below are present.
    if (p[0] != 10 && p[0] != 13 && !(p[0] == 0xc2 && p[1] == 0x85) &&
        !(p[0] == 0xe2 && p[1] == 0x80 && (p[2] == 0xa8 || p[2] == 0xa9)))
      continue;
    emit(start, i - start);
    if (p[0] == 13 && i + 1 < size && p[1] == 10) ++i;
    start = i + 1;
  }
  emit(start, size - start);
}

template <class Scan>
int WriteRanges(objc3_text_range_v2_t *ranges, uint64_t capacity,
                uint64_t *out_count, std::size_t required, Scan scan) {
  *out_count = required;
  if (!ranges) return OBJC3_STDLIB_V2_OK;
  if (capacity < required) return OBJC3_STDLIB_V2_CAPACITY_EXCEEDED;
  std::size_t index = 0;
  scan([&](std::size_t start, std::size_t length) {
    ranges[index++] = {start, length};
  });
  return OBJC3_STDLIB_V2_OK;
}

int PatternRanges(objc3_text_v2_t text, objc3_text_v2_t needle, bool split,
                  objc3_text_range_v2_t *ranges, uint64_t capacity, uint64_t *out_count) {
  if (!out_count) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_count = 0;
  if (!ranges && capacity) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  return WithMatches(text, needle, [&](const auto &source, const auto &key,
                                       const auto &pattern, auto matches) {
    return WriteRanges(ranges, capacity, out_count, matches + split, [&](auto emit) {
      std::size_t cursor = 0;
      ScalarMatches(source, key, pattern, [&](auto start, auto width) {
        if (split) emit(cursor, start - cursor);
        else emit(start, width);
        cursor = start + width;
      });
      if (split) emit(cursor, source.scalar_offsets.size() - 1 - cursor);
    });
  });
}

}  // namespace

extern "C" objc3_text_v2_t objc3_runtime_stdlib_text_v2_create_utf8(
    const char *bytes, uint64_t count) {
  objc3_text_v2_t result = nullptr;
  if (objc3_runtime_stdlib_text_v2_create_utf8_checked(bytes, count,
                                                        &result) !=
      OBJC3_STDLIB_V2_OK) return nullptr;
  return result;
}

extern "C" objc3_text_v2_t objc3_runtime_stdlib_text_v2_retain(
    objc3_text_v2_t text) {
  return static_cast<objc3_text_v2_t>(
      TextV2Storage().Retain(text, kTextV2Kind));
}

extern "C" void objc3_runtime_stdlib_text_v2_release(objc3_text_v2_t text) {
  (void)TextV2Storage().Release(text, kTextV2Kind);
}

extern "C" int objc3_runtime_stdlib_text_v2_byte_count(
    objc3_text_v2_t text, uint64_t *out_count) {
  if (out_count == nullptr) return 0;
  return TextV2Storage().With(text, kTextV2Kind, [&](const TextV2Value &value) {
    *out_count = static_cast<uint64_t>(value.bytes.size());
  });
}

extern "C" int objc3_runtime_stdlib_text_v2_byte_at(
    objc3_text_v2_t text, uint64_t index, uint8_t *out_byte) {
  if (out_byte == nullptr) return 0;
  bool found = false;
  const bool valid = TextV2Storage().With(text, kTextV2Kind,
      [&](const TextV2Value &value) {
        if (index < value.bytes.size()) {
          *out_byte = value.bytes[static_cast<std::size_t>(index)];
          found = true;
        }
      });
  return valid && found;
}

static int CreateUtf8Checked(const char *bytes, uint64_t byte_count,
                            const uint64_t *expected_scalar_count,
                            objc3_text_v2_t *out_text) {
  if (!out_text) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_text = nullptr;
  if (byte_count > kTextV2MaxBytes || (!bytes && byte_count))
    return byte_count > kTextV2MaxBytes ? OBJC3_STDLIB_V2_CAPACITY_EXCEEDED
                                      : OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  try {
    std::vector<std::uint32_t> offsets;
    int scalar_count = 0;
    const auto *raw = reinterpret_cast<const unsigned char *>(bytes);
    if (!TryDecodeUtf8Scalars(raw, static_cast<int>(byte_count), scalar_count,
                               nullptr, nullptr, &offsets))
      return OBJC3_STDLIB_V2_INVALID_UTF8;
    if (expected_scalar_count && *expected_scalar_count !=
                                     static_cast<uint64_t>(scalar_count))
      return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
    auto value = std::make_unique<TextV2Value>();
    if (byte_count) value->bytes.assign(raw, raw + byte_count);
    RecordByteCopy(byte_count);
    value->scalar_offsets = std::move(offsets);
    return PublishValidatedText(std::move(value), out_text);
  } catch (const std::bad_alloc &) { return OBJC3_STDLIB_V2_OUT_OF_MEMORY; }
}

extern "C" int objc3_runtime_stdlib_text_v2_create_utf8_checked(
    const char *bytes, uint64_t byte_count, objc3_text_v2_t *out_text) {
  return CreateUtf8Checked(bytes, byte_count, nullptr, out_text);
}

extern "C" int objc3_runtime_stdlib_text_v2_create_utf8_record_checked(
    const char *bytes, uint64_t byte_count, uint64_t scalar_count,
    objc3_text_v2_t *out_text) {
  return CreateUtf8Checked(bytes, byte_count, &scalar_count, out_text);
}

extern "C" int objc3_runtime_stdlib_text_v2_retain_checked(
    objc3_text_v2_t text, objc3_text_v2_t *out_text) {
  if (out_text == nullptr) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_text = nullptr;
  if (TextV2Storage().Retain(text, kTextV2Kind) == nullptr) {
    const auto status = TextV2RegistryStatus(TextV2Storage().Inspect(text, kTextV2Kind));
    return status == OBJC3_STDLIB_V2_OK ? OBJC3_STDLIB_V2_CAPACITY_EXCEEDED : status;
  }
  *out_text = text;
  return OBJC3_STDLIB_V2_OK;
}

extern "C" int objc3_runtime_stdlib_text_v2_release_checked(
    objc3_text_v2_t text) {
  if (!TextV2Storage().Release(text, kTextV2Kind)) {
    return TextV2RegistryStatus(TextV2Storage().Inspect(text, kTextV2Kind));
  }
  return OBJC3_STDLIB_V2_OK;
}

extern "C" int objc3_runtime_stdlib_text_v2_compare(
    objc3_text_v2_t left, objc3_text_v2_t right, int *out_order) {
  if (!out_order) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_order = 0;
  return WithText(left, [&](const TextV2Value &a) {
    return WithText(right, [&](const TextV2Value &b) {
      // Valid UTF-8 preserves scalar order in unsigned byte order.
      const auto prefix = std::min(a.bytes.size(), b.bytes.size());
      const int cmp = prefix && &a != &b ? std::memcmp(a.bytes.data(), b.bytes.data(), prefix) : 0;
      *out_order = cmp ? (cmp < 0 ? -1 : 1) :
          (a.bytes.size() > b.bytes.size()) - (a.bytes.size() < b.bytes.size());
      return OBJC3_STDLIB_V2_OK;
    });
  });
}

namespace {
using Text = objc3_text_v2_t;

objc3_service_status CopyTextOwner(void *out, const void *input) {
  if (!out || !input || out == input) return OBJC3_SERVICE_INVALID_ARGUMENT;
  Text retained = nullptr;
  const int status = objc3_runtime_stdlib_text_v2_retain_checked(
      *static_cast<const Text *>(input), &retained);
  if (status != OBJC3_STDLIB_V2_OK) return OBJC3_SERVICE_INVALID_ARGUMENT;
  *static_cast<Text *>(out) = retained;
  return OBJC3_SERVICE_OK;
}

objc3_service_status MoveTextOwner(void *out, void *input) {
  if (!out || !input || out == input) return OBJC3_SERVICE_INVALID_ARGUMENT;
  auto &source = *static_cast<Text *>(input);
  if (TextV2RegistryStatus(TextV2Storage().Inspect(source, kTextV2Kind)) != OBJC3_STDLIB_V2_OK)
    return OBJC3_SERVICE_INVALID_ARGUMENT;
  *static_cast<Text *>(out) = std::exchange(source, nullptr);
  return OBJC3_SERVICE_OK;
}

void DestroyTextOwner(void *slot) {
  if (!slot) return;
  if (auto text = std::exchange(*static_cast<Text *>(slot), nullptr))
    objc3_runtime_stdlib_text_v2_release_checked(text);
}

objc3_service_status HashTextOwner(const void *input, uint64_t *out) {
  if (!input || !out) return OBJC3_SERVICE_INVALID_ARGUMENT;
  const int status = WithText(*static_cast<const Text *>(input), [&](const TextV2Value &value) {
    uint64_t hash = UINT64_C(14695981039346656037);
    for (const auto byte : value.bytes)
      hash = (hash ^ byte) * UINT64_C(1099511628211);
    *out = hash;
    return OBJC3_STDLIB_V2_OK;
  });
  return status == OBJC3_STDLIB_V2_OK ? OBJC3_SERVICE_OK : OBJC3_SERVICE_INVALID_ARGUMENT;
}

objc3_service_status EqualTextOwners(const void *a, const void *b, int *out) {
  if (!a || !b || !out) return OBJC3_SERVICE_INVALID_ARGUMENT;
  int order = 0;
  if (objc3_runtime_stdlib_text_v2_compare(*static_cast<const Text *>(a),
          *static_cast<const Text *>(b), &order) != OBJC3_STDLIB_V2_OK)
    return OBJC3_SERVICE_INVALID_ARGUMENT;
  *out = order == 0;
  return OBJC3_SERVICE_OK;
}

constexpr objc3_value_ops kTextOps = {sizeof(objc3_value_ops), OBJC3_VALUE_OPS_VERSION,
    sizeof(Text), alignof(Text), CopyTextOwner, MoveTextOwner, DestroyTextOwner};
constexpr objc3_generic_map_descriptor kTextMap = {sizeof(objc3_generic_map_descriptor),
    OBJC3_GENERIC_ASSOCIATIVE_DESCRIPTOR_VERSION, kTextOps, kTextOps, HashTextOwner, EqualTextOwners};
constexpr objc3_generic_set_descriptor kTextSet = {sizeof(objc3_generic_set_descriptor),
    OBJC3_GENERIC_ASSOCIATIVE_DESCRIPTOR_VERSION, kTextOps, HashTextOwner, EqualTextOwners};
}  // namespace

extern "C" objc3_service_status objc3_generic_text_compare(
    const void *a, const void *b, void *, int *out) {
  if (!a || !b || !out) return OBJC3_SERVICE_INVALID_ARGUMENT;
  const int status = objc3_runtime_stdlib_text_v2_compare(
      *static_cast<const Text *>(a), *static_cast<const Text *>(b), out);
  return status == OBJC3_STDLIB_V2_OK ? OBJC3_SERVICE_OK : OBJC3_SERVICE_INVALID_ARGUMENT;
}

extern "C" const objc3_value_ops *objc3_generic_text_value_ops() { return &kTextOps; }
extern "C" const objc3_generic_map_descriptor *objc3_generic_text_map_descriptor() {
  return &kTextMap;
}
extern "C" const objc3_generic_set_descriptor *objc3_generic_text_set_descriptor() {
  return &kTextSet;
}

extern "C" int objc3_runtime_stdlib_text_v2_byte_count_checked(
    objc3_text_v2_t text, uint64_t *out_count) {
  if (out_count == nullptr) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_count = 0;
  const bool found = TextV2Storage().With(text, kTextV2Kind,
      [&](const TextV2Value &value) {
        *out_count = value.bytes.size();
      });
  return found ? OBJC3_STDLIB_V2_OK :
      TextV2RegistryStatus(TextV2Storage().Inspect(text, kTextV2Kind));
}

extern "C" int objc3_runtime_stdlib_text_v2_byte_at_checked(
    objc3_text_v2_t text, uint64_t index, uint8_t *out_byte) {
  if (out_byte == nullptr) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_byte = 0;
  bool in_bounds = false;
  const bool found = TextV2Storage().With(text, kTextV2Kind,
      [&](const TextV2Value &value) {
        if (index < value.bytes.size()) {
          *out_byte = value.bytes[static_cast<std::size_t>(index)];
          in_bounds = true;
        }
      });
  if (!found) return TextV2RegistryStatus(
      TextV2Storage().Inspect(text, kTextV2Kind));
  return in_bounds ? OBJC3_STDLIB_V2_OK : OBJC3_STDLIB_V2_OUT_OF_BOUNDS;
}

extern "C" int objc3_runtime_stdlib_text_v2_scalar_count_checked(
    objc3_text_v2_t text, uint64_t *out_count) {
  if (out_count == nullptr) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_count = 0;
  const bool found = TextV2Storage().With(text, kTextV2Kind,
      [&](const TextV2Value &value) {
        *out_count = static_cast<uint64_t>(value.scalar_offsets.size() - 1);
      });
  return found ? OBJC3_STDLIB_V2_OK :
      TextV2RegistryStatus(TextV2Storage().Inspect(text, kTextV2Kind));
}

extern "C" int objc3_runtime_stdlib_text_v2_scalar_range_bytes(
    objc3_text_v2_t text, uint64_t start, uint64_t count,
    uint64_t *out_start, uint64_t *out_count) {
  if (!out_start || !out_count || out_start == out_count)
    return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_start = *out_count = 0;
  return WithScalarRange(text, start, count, [&](const auto &, auto first, auto last) {
    *out_start = first;
    *out_count = last - first;
    return OBJC3_STDLIB_V2_OK;
  });
}

extern "C" int objc3_runtime_stdlib_text_v2_scalar_index_at_byte(
    objc3_text_v2_t text, uint64_t byte, uint64_t *out_index) {
  if (!out_index) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_index = 0;
  int status = OBJC3_STDLIB_V2_OUT_OF_BOUNDS;
  if (!TextV2Storage().With(text, kTextV2Kind, [&](const TextV2Value &value) {
        if (byte > value.bytes.size()) return;
        const auto &offsets = value.scalar_offsets;
        const auto it = std::lower_bound(offsets.begin(), offsets.end(), byte);
        if (*it != byte) {
          status = OBJC3_STDLIB_V2_INVALID_ARGUMENT;
          return;
        }
        *out_index = static_cast<uint64_t>(it - offsets.begin());
        status = OBJC3_STDLIB_V2_OK;
      }))
    return TextV2RegistryStatus(TextV2Storage().Inspect(text, kTextV2Kind));
  return status;
}

extern "C" int objc3_runtime_stdlib_text_v2_scalar_at_checked(
    objc3_text_v2_t text, uint64_t index, uint32_t *out_scalar) {
  if (!out_scalar) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_scalar = 0;
  return WithScalarRange(text, index, 1, [&](const auto &value, auto first, auto last) {
    // Width and continuation bytes were checked at construction.
    constexpr unsigned masks[] = {0, 0x7f, 0x1f, 0x0f, 0x07};
    uint32_t scalar = value.bytes[first] & masks[last - first];
    while (++first < last)
      scalar = (scalar << 6) | (value.bytes[first] & 0x3f);
    *out_scalar = scalar;
    return OBJC3_STDLIB_V2_OK;
  });
}

namespace {
int VisitBytes(const TextV2Value &value, size_t first, size_t last,
               objc3_text_v2_utf8_visitor visitor, void *context) {
  const char *bytes = first == last ? "" :
      reinterpret_cast<const char *>(value.bytes.data() + first);
  return visitor(bytes, last - first, context);
}
}  // namespace

extern "C" int objc3_runtime_stdlib_text_v2_with_utf8(
    objc3_text_v2_t text, objc3_text_v2_utf8_visitor visitor, void *context) {
  if (!visitor) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  return WithText(text, [&](const auto &value) {
    return VisitBytes(value, 0, value.bytes.size(), visitor, context);
  });
}

extern "C" int objc3_runtime_stdlib_text_v2_with_scalars_utf8(
    objc3_text_v2_t text, uint64_t start, uint64_t count,
    objc3_text_v2_utf8_visitor visitor, void *context) {
  if (!visitor) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  return WithScalarRange(text, start, count, [&](const auto &value, auto first, auto last) {
    return VisitBytes(value, first, last, visitor, context);
  });
}

extern "C" int objc3_runtime_stdlib_text_v2_copy_scalars_utf8(
    objc3_text_v2_t text, uint64_t start, uint64_t count,
    char *destination, uint64_t capacity, uint64_t *out_count) {
  if (!out_count) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_count = 0;
  if (!destination && capacity) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  return WithScalarRange(text, start, count, [&](const auto &value, auto first, auto last) {
    *out_count = last - first;
    if (!destination) return OBJC3_STDLIB_V2_OK;
    if (capacity < last - first) return OBJC3_STDLIB_V2_CAPACITY_EXCEEDED;
    if (last != first) std::memcpy(destination, value.bytes.data() + first, last - first);
    RecordByteCopy(last - first);
    return OBJC3_STDLIB_V2_OK;
  });
}

extern "C" int objc3_runtime_stdlib_text_v2_slice_scalars(
    objc3_text_v2_t text, uint64_t start, uint64_t count, objc3_text_v2_t *out_text) {
  if (!out_text) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_text = nullptr;
  try {
    std::unique_ptr<TextV2Value> result;
    const int status = WithScalarRange(text, start, count,
        [&](const auto &value, auto first, auto last) {
          result = std::make_unique<TextV2Value>();
          result->bytes.reserve(last - first);
          result->scalar_offsets.reserve(count + 1);
          result->scalar_offsets.push_back(0);
          CopyScalarRange(*result, value, start, start + count);
          return OBJC3_STDLIB_V2_OK;
        });
    if (status != OBJC3_STDLIB_V2_OK) return status;
    return PublishValidatedText(std::move(result), out_text);
  } catch (const std::bad_alloc &) { return OBJC3_STDLIB_V2_OUT_OF_MEMORY; }
}

extern "C" int objc3_runtime_stdlib_text_v2_replace_scalars(
    objc3_text_v2_t text, uint64_t start, uint64_t count,
    objc3_text_v2_t replacement, objc3_text_v2_t *out_text) {
  if (!out_text) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_text = nullptr;
  try {
    std::unique_ptr<TextV2Value> result;
    const int status = WithScalarRange(text, start, count,
        [&](const auto &source, auto first, auto last) -> int {
          const auto kept = source.bytes.size() - (last - first);
          if (!TextV2Storage().With(replacement, kTextV2Kind, [&](const TextV2Value &insert) {
                if (insert.bytes.size() > kTextV2MaxBytes - kept) return;
                result = std::make_unique<TextV2Value>();
                result->bytes.reserve(kept + insert.bytes.size());
                result->scalar_offsets.reserve(source.scalar_offsets.size() - count +
                                               insert.scalar_offsets.size() - 1);
                result->scalar_offsets.push_back(0);
                CopyScalarRange(*result, source, 0, start);
                CopyScalarRange(*result, insert, 0, insert.scalar_offsets.size() - 1);
                CopyScalarRange(*result, source, start + count, source.scalar_offsets.size() - 1);
              }))
            return TextV2RegistryStatus(TextV2Storage().Inspect(replacement, kTextV2Kind));
          return result ? OBJC3_STDLIB_V2_OK : OBJC3_STDLIB_V2_CAPACITY_EXCEEDED;
        });
    if (status != OBJC3_STDLIB_V2_OK) return status;
    return PublishValidatedText(std::move(result), out_text);
  } catch (const std::bad_alloc &) { return OBJC3_STDLIB_V2_OUT_OF_MEMORY; }
}

extern "C" int objc3_runtime_stdlib_text_v2_find_bytes(
    objc3_text_v2_t text, const char *needle, uint64_t length,
    uint64_t start, int *found, uint64_t *index) {
  return FindText(text, needle, length, start, false, found, index);
}

extern "C" int objc3_runtime_stdlib_text_v2_find_scalars(
    objc3_text_v2_t text, const char *needle, uint64_t length,
    uint64_t start, int *found, uint64_t *index) {
  return FindText(text, needle, length, start, true, found, index);
}

extern "C" int objc3_runtime_stdlib_text_v2_count_matches(
    objc3_text_v2_t text, objc3_text_v2_t needle, uint64_t *out_count) {
  if (!out_count) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_count = 0;
  return WithMatches(text, needle, [&](const auto &, const auto &, const auto &, auto count) {
    *out_count = count;
    return OBJC3_STDLIB_V2_OK;
  });
}

extern "C" int objc3_runtime_stdlib_text_v2_match_ranges(
    objc3_text_v2_t text, objc3_text_v2_t needle, objc3_text_range_v2_t *ranges,
    uint64_t capacity, uint64_t *out_count) {
  return PatternRanges(text, needle, false, ranges, capacity, out_count);
}

extern "C" int objc3_runtime_stdlib_text_v2_split_ranges(
    objc3_text_v2_t text, objc3_text_v2_t delimiter, objc3_text_range_v2_t *ranges,
    uint64_t capacity, uint64_t *out_count) {
  return PatternRanges(text, delimiter, true, ranges, capacity, out_count);
}

extern "C" int objc3_runtime_stdlib_text_v2_line_ranges(
    objc3_text_v2_t text, objc3_text_range_v2_t *ranges,
    uint64_t capacity, uint64_t *out_count) {
  if (!out_count) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_count = 0;
  if (!ranges && capacity) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  return WithText(text, [&](const TextV2Value &source) {
    std::size_t required = 0;
    LineRanges(source, [&](auto, auto) { ++required; });
    return WriteRanges(ranges, capacity, out_count, required,
                       [&](auto emit) { LineRanges(source, emit); });
  });
}

extern "C" int objc3_runtime_stdlib_text_v2_join_ranges(
    objc3_text_v2_t text, const objc3_text_range_v2_t *ranges, uint64_t count,
    objc3_text_v2_t separator, objc3_text_v2_t *out_text) try {
  if (!out_text) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_text = nullptr;
  if (!ranges && count) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  if (count > kTextV2MaxBytes + 1) return OBJC3_STDLIB_V2_CAPACITY_EXCEEDED;
  return WithText(text, [&](const TextV2Value &source) {
    return WithText(separator, [&](const TextV2Value &sep) -> int {
      const auto gaps = count ? count - 1 : 0;
      if (gaps && sep.bytes.size() > kTextV2MaxBytes / gaps)
        return OBJC3_STDLIB_V2_CAPACITY_EXCEEDED;
      const auto available = source.scalar_offsets.size() - 1;
      auto bytes = gaps * sep.bytes.size();
      auto scalars = gaps * (sep.scalar_offsets.size() - 1);
      for (uint64_t i = 0; i < count; ++i) {
        const auto [start, length] = ranges[i];
        if (start > available || length > available - start)
          return OBJC3_STDLIB_V2_OUT_OF_BOUNDS;
        bytes += source.scalar_offsets[start + length] - source.scalar_offsets[start];
        if (bytes > kTextV2MaxBytes) return OBJC3_STDLIB_V2_CAPACITY_EXCEEDED;
        scalars += length;
      }
      auto result = std::make_unique<TextV2Value>();
      result->bytes.reserve(bytes);
      result->scalar_offsets.reserve(scalars + 1);
      result->scalar_offsets.push_back(0);
      for (uint64_t i = 0; i < count; ++i) {
        if (i) CopyScalarRange(*result, sep, 0, sep.scalar_offsets.size() - 1);
        const auto [start, length] = ranges[i];
        CopyScalarRange(*result, source, start, start + length);
      }
      return PublishValidatedText(std::move(result), out_text);
    });
  });
} catch (const std::bad_alloc &) { return OBJC3_STDLIB_V2_OUT_OF_MEMORY; }

extern "C" int objc3_runtime_stdlib_text_v2_replace_all(
    objc3_text_v2_t text, objc3_text_v2_t needle, objc3_text_v2_t replacement,
    objc3_text_v2_t *out_text) {
  if (!out_text) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_text = nullptr;
  return WithMatches(text, needle, [&](const TextV2Value &source, const TextV2Value &key,
                                       const TextPattern &pattern, std::size_t count) {
    return WithText(replacement, [&](const TextV2Value &insert) -> int {
      const auto kept = source.bytes.size() - count * key.bytes.size();
      if (count && insert.bytes.size() > (kTextV2MaxBytes - kept) / count)
        return OBJC3_STDLIB_V2_CAPACITY_EXCEEDED;
      const auto removed = key.scalar_offsets.size() - 1;
      const auto added = insert.scalar_offsets.size() - 1;
      auto result = std::make_unique<TextV2Value>();
      result->bytes.reserve(kept + count * insert.bytes.size());
      result->scalar_offsets.reserve(source.scalar_offsets.size() - count * removed + count * added);
      result->scalar_offsets.push_back(0);
      std::size_t cursor = 0;
      if (count) ScalarMatches(source, key, pattern, [&](auto scalar, auto width) {
        CopyScalarRange(*result, source, cursor, scalar);
        CopyScalarRange(*result, insert, 0, added);
        cursor = scalar + width;
      });
      CopyScalarRange(*result, source, cursor, source.scalar_offsets.size() - 1);
      return PublishValidatedText(std::move(result), out_text);
    });
  });
}

extern "C" int objc3_runtime_stdlib_text_v2_concat(
    objc3_text_v2_t left, objc3_text_v2_t right, objc3_text_v2_t *out_text) {
  if (!out_text) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_text = nullptr;
  try {
    std::unique_ptr<TextV2Value> result;
    int status = OBJC3_STDLIB_V2_OK;
    bool right_found = false;
    if (!TextV2Storage().With(left, kTextV2Kind, [&](TextV2Value &lhs) {
      // Nested registry leases protect both immutable operands, including
      // concat(x,x), without taking two arbitrarily ordered object mutexes.
      right_found = TextV2Storage().With(right, kTextV2Kind, [&](TextV2Value &rhs) {
        const auto prefix = lhs.bytes.size();
        if (rhs.bytes.size() > kTextV2MaxBytes - prefix) {
          status = OBJC3_STDLIB_V2_CAPACITY_EXCEEDED;
          return;
        }
        result = std::make_unique<TextV2Value>();
        result->bytes.reserve(prefix + rhs.bytes.size());
        result->bytes.insert(result->bytes.end(), lhs.bytes.begin(), lhs.bytes.end());
        result->bytes.insert(result->bytes.end(), rhs.bytes.begin(), rhs.bytes.end());
        RecordByteCopy(prefix + rhs.bytes.size());
        result->scalar_offsets.reserve(lhs.scalar_offsets.size() + rhs.scalar_offsets.size() - 1);
        result->scalar_offsets.insert(result->scalar_offsets.end(), lhs.scalar_offsets.begin(), lhs.scalar_offsets.end());
        for (std::size_t i = 1; i < rhs.scalar_offsets.size(); ++i)
          result->scalar_offsets.push_back(static_cast<std::uint32_t>(prefix + rhs.scalar_offsets[i]));
      });
    })) return TextV2RegistryStatus(TextV2Storage().Inspect(left, kTextV2Kind));
    if (!right_found) return TextV2RegistryStatus(TextV2Storage().Inspect(right, kTextV2Kind));
    if (status != OBJC3_STDLIB_V2_OK) return status;
    return PublishValidatedText(std::move(result), out_text);
  } catch (const std::bad_alloc &) { return OBJC3_STDLIB_V2_OUT_OF_MEMORY; }
}

extern "C" int objc3_runtime_stdlib_text_builder_v2_create(
    objc3_text_builder_v2_t *out_builder) {
  if (out_builder == nullptr) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_builder = nullptr;
  try {
    auto value = std::make_unique<TextBuilderV2Value>();
    void *handle = TextBuilderV2Storage().Store(std::move(value),
                                               kTextBuilderV2Kind);
    if (handle == nullptr) {
      return TextBuilderV2Storage().AtCapacity()
          ? OBJC3_STDLIB_V2_CAPACITY_EXCEEDED : OBJC3_STDLIB_V2_OUT_OF_MEMORY;
    }
    *out_builder = static_cast<objc3_text_builder_v2_t>(handle);
    return OBJC3_STDLIB_V2_OK;
  } catch (const std::bad_alloc &) {
    return OBJC3_STDLIB_V2_OUT_OF_MEMORY;
  }
}

extern "C" int objc3_runtime_stdlib_text_builder_v2_append_utf8(
    objc3_text_builder_v2_t builder, const char *bytes, uint64_t byte_count) {
  if (byte_count > kTextV2MaxBytes || (!bytes && byte_count))
    return byte_count > kTextV2MaxBytes ? OBJC3_STDLIB_V2_CAPACITY_EXCEEDED
                                      : OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  try {
    std::vector<std::uint32_t> offsets;
    int scalar_count = 0;
    const auto *raw = reinterpret_cast<const unsigned char *>(bytes);
    if (!TryDecodeUtf8Scalars(raw, static_cast<int>(byte_count), scalar_count,
                               nullptr, nullptr, &offsets))
      return OBJC3_STDLIB_V2_INVALID_UTF8;
    return AppendValidatedText(builder, raw, byte_count, offsets.data(), offsets.size());
  } catch (const std::bad_alloc &) { return OBJC3_STDLIB_V2_OUT_OF_MEMORY; }
}

extern "C" int objc3_runtime_stdlib_text_builder_v2_append_scalar(
    objc3_text_builder_v2_t builder, uint32_t scalar) {
  if (scalar > 0x10ffff || (scalar >= 0xd800 && scalar <= 0xdfff))
    return OBJC3_STDLIB_V2_INVALID_ARGUMENT;

  char bytes[4];
  std::size_t byte_count = 0;
  if (scalar <= 0x7f) {
    bytes[byte_count++] = static_cast<char>(scalar);
  } else if (scalar <= 0x7ff) {
    bytes[byte_count++] = static_cast<char>(0xc0 | (scalar >> 6));
    bytes[byte_count++] = static_cast<char>(0x80 | (scalar & 0x3f));
  } else if (scalar <= 0xffff) {
    bytes[byte_count++] = static_cast<char>(0xe0 | (scalar >> 12));
    bytes[byte_count++] = static_cast<char>(0x80 | ((scalar >> 6) & 0x3f));
    bytes[byte_count++] = static_cast<char>(0x80 | (scalar & 0x3f));
  } else {
    bytes[byte_count++] = static_cast<char>(0xf0 | (scalar >> 18));
    bytes[byte_count++] = static_cast<char>(0x80 | ((scalar >> 12) & 0x3f));
    bytes[byte_count++] = static_cast<char>(0x80 | ((scalar >> 6) & 0x3f));
    bytes[byte_count++] = static_cast<char>(0x80 | (scalar & 0x3f));
  }
  const std::uint32_t offsets[] = {0, static_cast<std::uint32_t>(byte_count)};
  try {
    return AppendValidatedText(builder, reinterpret_cast<const unsigned char *>(bytes),
                               byte_count, offsets, 2);
  } catch (const std::bad_alloc &) { return OBJC3_STDLIB_V2_OUT_OF_MEMORY; }
}

extern "C" int objc3_runtime_stdlib_text_builder_v2_append_scalars(
    objc3_text_builder_v2_t builder, objc3_text_v2_t text, uint64_t start, uint64_t count) {
  try {
    return WithScalarRange(text, start, count, [&](const auto &value, auto first, auto last) {
      return AppendValidatedText(builder, first == last ? nullptr : value.bytes.data() + first,
                                 last - first, value.scalar_offsets.data() + start, count + 1);
    });
  } catch (const std::bad_alloc &) { return OBJC3_STDLIB_V2_OUT_OF_MEMORY; }
}

extern "C" int objc3_runtime_stdlib_text_builder_v2_append_text(
    objc3_text_builder_v2_t builder, objc3_text_v2_t text) {
  try {
    int status = OBJC3_STDLIB_V2_OK;
    if (!TextV2Storage().With(text, kTextV2Kind, [&](TextV2Value &value) {
      status = AppendValidatedText(builder, value.bytes.data(), value.bytes.size(),
                                    value.scalar_offsets.data(), value.scalar_offsets.size());
    })) return TextV2RegistryStatus(TextV2Storage().Inspect(text, kTextV2Kind));
    return status;
  } catch (const std::bad_alloc &) { return OBJC3_STDLIB_V2_OUT_OF_MEMORY; }
}

extern "C" int objc3_runtime_stdlib_text_builder_v2_finish(
    objc3_text_builder_v2_t builder, objc3_text_v2_t *out_text) {
  if (!out_text) return OBJC3_STDLIB_V2_INVALID_ARGUMENT;
  *out_text = nullptr;
  try {
    std::unique_ptr<TextV2Value> result;
    if (!TextBuilderV2Storage().With(builder, kTextBuilderV2Kind, [&](TextBuilderV2Value &value) {
      std::lock_guard<std::mutex> lock(value.mutex);
      result = std::make_unique<TextV2Value>();
      result->bytes = value.bytes;
      RecordByteCopy(value.bytes.size());
      result->scalar_offsets = value.scalar_offsets;
    })) return TextBuilderV2RegistryStatus(TextBuilderV2Storage().Inspect(builder, kTextBuilderV2Kind));
    return PublishValidatedText(std::move(result), out_text);
  } catch (const std::bad_alloc &) { return OBJC3_STDLIB_V2_OUT_OF_MEMORY; }
}

extern "C" int objc3_runtime_stdlib_text_builder_v2_reset(
    objc3_text_builder_v2_t builder) {
  int status = OBJC3_STDLIB_V2_OK;
  const bool found = TextBuilderV2Storage().With(builder, kTextBuilderV2Kind,
      [&](TextBuilderV2Value &value) {
        std::lock_guard<std::mutex> lock(value.mutex);
        std::vector<unsigned char>().swap(value.bytes);
        value.scalar_offsets.resize(1);
        value.scalar_offsets[0] = 0;
      });
  if (!found) status = TextBuilderV2RegistryStatus(
      TextBuilderV2Storage().Inspect(builder, kTextBuilderV2Kind));
  return status;
}

extern "C" int objc3_runtime_stdlib_text_builder_v2_release(
    objc3_text_builder_v2_t builder) {
  if (!TextBuilderV2Storage().Release(builder, kTextBuilderV2Kind)) {
    return TextBuilderV2RegistryStatus(
        TextBuilderV2Storage().Inspect(builder, kTextBuilderV2Kind));
  }
  return OBJC3_STDLIB_V2_OK;
}

#ifdef OBJC3_TEXT_CONSTRUCTION_TESTING
extern "C" void objc3_test_text_construction_reset() {
  text_copied_bytes = 0;
  objc3c::runtime::text_utf8::decode_calls = 0;
  objc3c::runtime::text_utf8::decoded_input_bytes = 0;
}
extern "C" uint64_t objc3_test_text_copied_bytes() { return text_copied_bytes; }
extern "C" uint64_t objc3_test_text_decode_calls() { return objc3c::runtime::text_utf8::decode_calls; }
extern "C" uint64_t objc3_test_text_decoded_input_bytes() { return objc3c::runtime::text_utf8::decoded_input_bytes; }
extern "C" uint64_t objc3_test_text_token_count() { return TextV2Storage().TokenCount(); }
extern "C" uint64_t objc3_test_text_live_count() { return TextV2Storage().LiveCount(); }
#endif
