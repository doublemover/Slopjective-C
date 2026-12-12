#include "runtime/public/generic_associative_service.h"
#include "runtime/stdlib/stdlib_service_contract.h"

#include <algorithm>
#include <cassert>
#include <cstdint>
#include <vector>
#include <atomic>
#include <new>
#include <thread>
#include <mutex>
#include <condition_variable>
#include <chrono>
#include <string>
#include <string_view>
#include <utility>

#ifdef OBJC3_TEXT_CONSTRUCTION_TESTING
extern "C" void objc3_test_text_construction_reset();
extern "C" uint64_t objc3_test_text_copied_bytes();
extern "C" uint64_t objc3_test_text_decode_calls();
extern "C" uint64_t objc3_test_text_decoded_input_bytes();
extern "C" uint64_t objc3_test_text_token_count();
extern "C" uint64_t objc3_test_text_live_count();
static std::atomic<long> fail_text_allocation{-1};
static std::atomic<std::size_t> pause_text_allocation{0};
static std::size_t observed_allocation_size = 0;
static unsigned observed_allocations = 0;
static std::mutex text_gate_mutex;
static std::condition_variable text_gate_changed;
static bool text_gate_entered = false, text_gate_continue = false;
extern "C" void *__real__Znwm(std::size_t);
extern "C" void *__wrap__Znwm(std::size_t size) {
  if (observed_allocation_size && size == observed_allocation_size) ++observed_allocations;
  if (fail_text_allocation.load() >= 0 && fail_text_allocation.fetch_sub(1) == 0)
    throw std::bad_alloc();
  if (size && size == pause_text_allocation.load()) {
    std::unique_lock lock(text_gate_mutex);
    pause_text_allocation = 0;
    text_gate_entered = true;
    text_gate_changed.notify_all();
    text_gate_changed.wait(lock, [] { return text_gate_continue; });
  }
  return __real__Znwm(size);
}
#endif

namespace {
std::vector<std::uint8_t> Bytes(objc3_text_v2_t text) {
  std::uint64_t count = 0;
  assert(objc3_runtime_stdlib_text_v2_byte_count_checked(text, &count) ==
         OBJC3_STDLIB_V2_OK);
  std::vector<std::uint8_t> result(static_cast<std::size_t>(count));
  for (std::uint64_t index = 0; index < count; ++index)
    assert(objc3_runtime_stdlib_text_v2_byte_at_checked(
               text, index, &result[static_cast<std::size_t>(index)]) ==
           OBJC3_STDLIB_V2_OK);
  return result;
}
#ifdef OBJC3_TEXT_CONSTRUCTION_TESTING
void Observe(std::size_t payload_size) {
  observed_allocation_size = payload_size;
  observed_allocations = 0;
  objc3_test_text_construction_reset();
}
void TrustedCopy(std::size_t bytes) {
  assert(objc3_test_text_decode_calls() == 0);
  assert(objc3_test_text_copied_bytes() == bytes);
  assert(!bytes || observed_allocations == 1);
}
void RawInputRejection() {
  const std::string_view invalid_inputs[] = {
      "\xff" "A", "A\x80" "B", "AB\xff", "\xc2", "\xe2\x82",
      "\xf0\x9f\x99", "\xc0\x80", "\xe0\x80\x80",
      "\xed\xa0\x80", "\xf4\x90\x80\x80"};
  const auto tokens = objc3_test_text_token_count();
  const auto live = objc3_test_text_live_count();
  for (const auto input : invalid_inputs) {
    auto *out = reinterpret_cast<objc3_text_v2_t>(1);
    Observe(0);
    assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(
               input.data(), input.size(), &out) == OBJC3_STDLIB_V2_INVALID_UTF8);
    assert(!out && objc3_test_text_decode_calls() == 1 &&
           objc3_test_text_copied_bytes() == 0);
  }
  auto *out = reinterpret_cast<objc3_text_v2_t>(1);
  assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(nullptr, 1, &out) ==
         OBJC3_STDLIB_V2_INVALID_ARGUMENT && !out);
  assert(objc3_test_text_token_count() == tokens && objc3_test_text_live_count() == live);
}
void ConstructionTransactions() {
  const std::vector<char> sample = {'A', char(0xc2), char(0xa2), char(0xe2), char(0x82), char(0xac),
      char(0xf0), char(0x9f), char(0x99), char(0x82), 0};
  const unsigned offsets[] = {0, 1, 3, 6, 10, 11};
  const auto tokens = objc3_test_text_token_count();
  const auto live = objc3_test_text_live_count();
  for (unsigned trial = 0; trial < 4096; ++trial) {
    objc3_text_v2_t rejected = reinterpret_cast<objc3_text_v2_t>(1);
    assert(objc3_runtime_stdlib_text_v2_create_utf8_record_checked(
               sample.data(), sample.size(), trial % 2 ? 4 : UINT64_MAX,
               &rejected) == OBJC3_STDLIB_V2_INVALID_ARGUMENT);
    assert(!rejected);
  }
  assert(objc3_test_text_token_count() == tokens && objc3_test_text_live_count() == live);
  objc3_text_v2_t accepted = nullptr;
  assert(objc3_runtime_stdlib_text_v2_create_utf8_record_checked(
             sample.data(), sample.size(), 5, &accepted) == OBJC3_STDLIB_V2_OK);
  assert(accepted && objc3_test_text_token_count() == tokens + 1 &&
         objc3_test_text_live_count() == live + 1);
  assert(objc3_runtime_stdlib_text_v2_release_checked(accepted) == OBJC3_STDLIB_V2_OK);
  assert(objc3_test_text_live_count() == live);
  objc3_text_v2_t rejected = nullptr;
  assert(objc3_runtime_stdlib_text_v2_create_utf8_record_checked(
             "\xff", 1, 1, &rejected) == OBJC3_STDLIB_V2_INVALID_UTF8 && !rejected);
  assert(objc3_runtime_stdlib_text_v2_create_utf8_record_checked(
             nullptr, 0, 1, &rejected) == OBJC3_STDLIB_V2_INVALID_ARGUMENT && !rejected);
  assert(objc3_runtime_stdlib_text_v2_create_utf8_record_checked(
             nullptr, 0, 0, nullptr) == OBJC3_STDLIB_V2_INVALID_ARGUMENT);
  assert(objc3_test_text_token_count() == tokens + 1 && objc3_test_text_live_count() == live);
  objc3_text_v2_t source = nullptr, empty = nullptr;
  Observe(sample.size());
  assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(sample.data(), sample.size(), &source) == 0);
  assert(objc3_test_text_decode_calls() == 1 && objc3_test_text_decoded_input_bytes() == sample.size());
  assert(objc3_test_text_copied_bytes() == sample.size() && observed_allocations == 1);
  assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(nullptr, 0, &empty) == 0);
  const std::pair<objc3_text_v2_t, objc3_text_v2_t> operands[] = {
      {empty, source}, {source, empty}, {source, source}};
  for (auto [left, right] : operands) {
    const bool equal = left == right;
    objc3_text_v2_t joined = nullptr;
    const auto size = sample.size() * (equal ? 2 : 1);
    Observe(size);
    assert(objc3_runtime_stdlib_text_v2_concat(left, right, &joined) == 0);
    TrustedCopy(size);
    auto expected = std::vector<std::uint8_t>(sample.begin(), sample.end());
    if (equal) expected.insert(expected.end(), sample.begin(), sample.end());
    assert(Bytes(joined) == expected);
    assert(objc3_runtime_stdlib_text_v2_release_checked(joined) == 0);
  }
  for (unsigned start = 0; start <= 5; ++start) for (unsigned count = 0; count <= 5 - start; ++count) {
    objc3_text_v2_t slice = nullptr;
    const auto length = offsets[start + count] - offsets[start];
    Observe(length);
    assert(objc3_runtime_stdlib_text_v2_slice_scalars(source, start, count, &slice) == 0);
    TrustedCopy(length);
    assert(Bytes(slice) == std::vector<std::uint8_t>(sample.begin() + offsets[start], sample.begin() + offsets[start + count]));
    uint64_t actual = 0;
    assert(objc3_runtime_stdlib_text_v2_scalar_count_checked(slice, &actual) == 0 && actual == count);
    assert(objc3_runtime_stdlib_text_v2_release_checked(slice) == 0);
  }
  objc3_text_builder_v2_t builder = nullptr;
  assert(objc3_runtime_stdlib_text_builder_v2_create(&builder) == 0);
  Observe(0);
  assert(objc3_runtime_stdlib_text_builder_v2_append_text(builder, source) == 0);
  assert(objc3_test_text_decode_calls() == 0 && objc3_test_text_copied_bytes() == sample.size());
  std::vector<objc3_text_v2_t> snapshots;
  for (unsigned i = 0; i != 3; ++i) {
    objc3_text_v2_t snapshot = nullptr;
    Observe(sample.size());
    assert(objc3_runtime_stdlib_text_builder_v2_finish(builder, &snapshot) == 0);
    TrustedCopy(sample.size());
    snapshots.push_back(snapshot);
  }
  assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(builder, 'Z') == 0);
  assert(objc3_runtime_stdlib_text_builder_v2_reset(builder) == 0);
  assert(objc3_runtime_stdlib_text_builder_v2_release(builder) == 0);
  for (auto *snapshot : snapshots) {
    assert(Bytes(snapshot) == std::vector<std::uint8_t>(sample.begin(), sample.end()));
    assert(objc3_runtime_stdlib_text_v2_release_checked(snapshot) == 0);
  }
  // Offset collection may run out of memory before a malformed final byte.
  // Invalid UTF-8 retains precedence and cannot publish a partial value.
  auto invalid = sample; invalid.push_back(char(0xff));
  bool saw_success = false, saw_failure = false;
  for (long fail_at = 0; fail_at < 32; ++fail_at) {
    auto *out = reinterpret_cast<objc3_text_v2_t>(1);
    const auto before_tokens = objc3_test_text_token_count();
    const auto before_live = objc3_test_text_live_count();
    fail_text_allocation = fail_at;
    const auto rejected = objc3_runtime_stdlib_text_v2_create_utf8_checked(invalid.data(), invalid.size(), &out);
    fail_text_allocation = -1;
    assert(rejected == OBJC3_STDLIB_V2_INVALID_UTF8 && !out);
    fail_text_allocation = fail_at;
    const auto status = objc3_runtime_stdlib_text_v2_create_utf8_checked(sample.data(), sample.size(), &out);
    fail_text_allocation = -1;
    if (status == 0) {
      saw_success = true;
      assert(objc3_test_text_token_count() == before_tokens + 1);
      assert(objc3_runtime_stdlib_text_v2_release_checked(out) == 0);
    } else {
      saw_failure = true;
      assert(status == OBJC3_STDLIB_V2_OUT_OF_MEMORY && !out);
      assert(objc3_test_text_token_count() == before_tokens);
    }
    assert(objc3_test_text_live_count() == before_live);
    assert(Bytes(source) == std::vector<std::uint8_t>(sample.begin(), sample.end()));
  }
  assert(saw_success && saw_failure);
  // Fail byte, boundary and publication allocations for every trusted route.
  for (unsigned operation = 0; operation != 6; ++operation) {
    bool passed = false, failed = false;
    for (long fail_at = 0; fail_at != 16; ++fail_at) {
      objc3_text_builder_v2_t scratch = nullptr;
      assert(objc3_runtime_stdlib_text_builder_v2_create(&scratch) == 0);
      if (operation == 2) assert(objc3_runtime_stdlib_text_builder_v2_append_text(scratch, source) == 0);
      objc3_text_v2_t out = nullptr;
      const auto before_tokens = objc3_test_text_token_count();
      const auto before_live = objc3_test_text_live_count();
      fail_text_allocation = fail_at;
      const int status = operation == 0 ? objc3_runtime_stdlib_text_v2_concat(source, source, &out) :
          operation == 1 ? objc3_runtime_stdlib_text_v2_slice_scalars(source, 1, 3, &out) :
          operation == 2 ? objc3_runtime_stdlib_text_builder_v2_finish(scratch, &out) :
          operation == 3 ? objc3_runtime_stdlib_text_builder_v2_append_text(scratch, source) :
          operation == 4 ? objc3_runtime_stdlib_text_v2_replace_scalars(source, 1, 2, source, &out) :
                           objc3_runtime_stdlib_text_builder_v2_append_scalars(scratch, source, 1, 3);
      fail_text_allocation = -1;
      if (status == 0) { passed = true; if (out) assert(objc3_runtime_stdlib_text_v2_release_checked(out) == 0); }
      else { failed = true; assert(status == OBJC3_STDLIB_V2_OUT_OF_MEMORY && !out); }
      assert(objc3_test_text_token_count() == before_tokens + (status == 0 && (operation < 3 || operation == 4)));
      assert(objc3_test_text_live_count() == before_live);
      objc3_text_v2_t snapshot = nullptr;
      assert(objc3_runtime_stdlib_text_builder_v2_finish(scratch, &snapshot) == 0);
      const auto expected_size = operation == 2 || (operation == 3 && status == 0) ? sample.size() :
                                 operation == 5 && status == 0 ? 9u : 0u;
      assert(Bytes(snapshot).size() == expected_size);
      assert(objc3_runtime_stdlib_text_v2_release_checked(snapshot) == 0);
      assert(objc3_runtime_stdlib_text_builder_v2_release(scratch) == 0);
    }
    assert(passed && failed);
  }
  assert(objc3_runtime_stdlib_text_v2_release_checked(source) == 0);
  assert(objc3_runtime_stdlib_text_v2_release_checked(empty) == 0);
  observed_allocation_size = 0;
}
void ConcurrentSourceRelease() {
  const std::vector<char> bytes(4096, 'x');
  objc3_text_v2_t input = nullptr, result = nullptr;
  assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(bytes.data(), bytes.size(), &input) == 0);
  pause_text_allocation = bytes.size() * 2;
  std::thread worker([&] { assert(objc3_runtime_stdlib_text_v2_concat(input, input, &result) == 0); });
  {
    std::unique_lock lock(text_gate_mutex);
    assert(text_gate_changed.wait_for(lock, std::chrono::seconds(5), [] { return text_gate_entered; }));
    assert(objc3_runtime_stdlib_text_v2_release_checked(input) == 0);
    text_gate_continue = true;
  }
  text_gate_changed.notify_all();
  worker.join();
  assert(Bytes(result) == std::vector<std::uint8_t>(bytes.size() * 2, 'x'));
  assert(objc3_runtime_stdlib_text_v2_release_checked(result) == 0);
}
#endif

void ScalarRanges() {
  const char bytes[] = "A\xc2\xa2\xe2\x82\xac\xf0\x9f\x99\x82\0\xf4\x8f\xbf\xbf";
  constexpr uint32_t scalars[] = {'A', 0xa2, 0x20ac, 0x1f642, 0, 0x10ffff};
  constexpr uint64_t offsets[] = {0, 1, 3, 6, 10, 11, 15};
  objc3_text_v2_t source = nullptr, empty = nullptr;
  assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(bytes, 15, &source) == 0);
  assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(nullptr, 0, &empty) == 0);
  for (uint64_t byte = 0; byte <= 15; ++byte) {
    uint64_t index = UINT64_MAX;
    const auto status = objc3_runtime_stdlib_text_v2_scalar_index_at_byte(source, byte, &index);
    const auto *boundary = std::find(offsets, offsets + 7, byte);
    if (boundary == offsets + 7)
      assert(status == OBJC3_STDLIB_V2_INVALID_ARGUMENT && index == 0);
    else
      assert(status == 0 && offsets[index] == byte);
  }
  for (uint64_t begin = 0; begin <= 6; ++begin) {
    uint32_t scalar = UINT32_MAX;
    const auto read = objc3_runtime_stdlib_text_v2_scalar_at_checked(source, begin, &scalar);
    if (begin == 6) assert(read == OBJC3_STDLIB_V2_OUT_OF_BOUNDS && scalar == 0);
    else assert(read == 0 && scalar == scalars[begin]);
    for (uint64_t end = begin; end <= 6; ++end) {
      const auto count = end - begin;
      const auto size = offsets[end] - offsets[begin];
      uint64_t first = 0, length = 0;
      assert(objc3_runtime_stdlib_text_v2_scalar_range_bytes(source, begin, count, &first, &length) == 0);
      assert(first == offsets[begin] && length == size);
      char buffer[16] = {};
      std::fill_n(buffer, 16, '!');
      assert(objc3_runtime_stdlib_text_v2_copy_scalars_utf8(source, begin, count, nullptr, 0, &length) == 0);
      assert(length == size);
      if (size) {
        assert(objc3_runtime_stdlib_text_v2_copy_scalars_utf8(source, begin, count, buffer, size - 1, &length)
               == OBJC3_STDLIB_V2_CAPACITY_EXCEEDED);
        assert(length == size && std::all_of(buffer, buffer + 16, [](char c) { return c == '!'; }));
      }
      assert(objc3_runtime_stdlib_text_v2_copy_scalars_utf8(source, begin, count, buffer, size, &length) == 0);
      assert(std::equal(buffer, buffer + length, bytes + first) && buffer[size] == '!');
      objc3_text_builder_v2_t builder = nullptr;
      assert(objc3_runtime_stdlib_text_builder_v2_create(&builder) == 0);
      assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(builder, 'X') == 0);
      assert(objc3_runtime_stdlib_text_builder_v2_append_scalars(builder, source, begin, count) == 0);
      assert(objc3_runtime_stdlib_text_builder_v2_append_scalars(builder, source, begin, UINT64_MAX)
             == OBJC3_STDLIB_V2_OUT_OF_BOUNDS);
      objc3_text_v2_t built = nullptr;
      assert(objc3_runtime_stdlib_text_builder_v2_finish(builder, &built) == 0);
      assert(objc3_runtime_stdlib_text_builder_v2_release(builder) == 0);
      std::vector<uint8_t> expected{'X'};
      expected.insert(expected.end(), bytes + first, bytes + first + size);
      assert(Bytes(built) == expected);
      assert(objc3_runtime_stdlib_text_v2_scalar_range_bytes(built, 1, count, &first, &length) == 0);
      assert(first == 1 && length == size);
      assert(objc3_runtime_stdlib_text_v2_release_checked(built) == 0);
      for (auto replacement : {empty, source}) {
        objc3_text_v2_t edited = nullptr;
        assert(objc3_runtime_stdlib_text_v2_replace_scalars(source, begin, count, replacement, &edited) == 0);
        expected.assign(bytes, bytes + offsets[begin]);
        if (replacement == source) expected.insert(expected.end(), bytes, bytes + 15);
        expected.insert(expected.end(), bytes + offsets[end], bytes + 15);
        assert(Bytes(edited) == expected);
        assert(objc3_runtime_stdlib_text_v2_scalar_count_checked(edited, &length) == 0);
        assert(length == 6 - count + (replacement == source ? 6 : 0));
        assert(objc3_runtime_stdlib_text_v2_release_checked(edited) == 0);
      }
    }
  }
  objc3_text_v2_t out = source;
  assert(objc3_runtime_stdlib_text_v2_replace_scalars(source, UINT64_MAX, 1, empty, &out)
         == OBJC3_STDLIB_V2_OUT_OF_BOUNDS && !out);
  assert(objc3_runtime_stdlib_text_v2_release_checked(empty) == 0);
  assert(objc3_runtime_stdlib_text_v2_replace_scalars(source, 0, 0, empty, &out)
         == OBJC3_STDLIB_V2_STALE_HANDLE && !out);
  assert(objc3_runtime_stdlib_text_v2_release_checked(source) == 0);
}

void TextPatterns() {
  auto make = [](std::string_view bytes) {
    objc3_text_v2_t result = nullptr;
    assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(bytes.data(), bytes.size(), &result) == 0);
    return result;
  };
  auto check = [&](std::string_view input, std::string_view pattern, std::string_view replacement,
                   std::string_view expected, uint64_t matches) {
    auto source = make(input), needle = make(pattern), insert = make(replacement);
    objc3_text_v2_t result = nullptr;
    uint64_t count = UINT64_MAX;
#ifdef OBJC3_TEXT_CONSTRUCTION_TESTING
    objc3_test_text_construction_reset();
#endif
    assert(objc3_runtime_stdlib_text_v2_count_matches(source, needle, &count) == 0 && count == matches);
    assert(objc3_runtime_stdlib_text_v2_replace_all(source, needle, insert, &result) == 0);
#ifdef OBJC3_TEXT_CONSTRUCTION_TESTING
    assert(objc3_test_text_decode_calls() == 0 && objc3_test_text_copied_bytes() == expected.size());
#endif
    for (auto text : {source, needle, insert})
      assert(objc3_runtime_stdlib_text_v2_release_checked(text) == 0);
    assert(Bytes(result) == std::vector<uint8_t>(expected.begin(), expected.end()));
    auto reference = make(expected);
    uint64_t length = 0, actual = 0;
    assert(objc3_runtime_stdlib_text_v2_scalar_count_checked(reference, &length) == 0);
    assert(objc3_runtime_stdlib_text_v2_scalar_count_checked(result, &actual) == 0 && length == actual);
    for (uint64_t i = 0; i < length; ++i) {
      uint32_t left = 0, right = 0;
      assert(objc3_runtime_stdlib_text_v2_scalar_at_checked(reference, i, &left) == 0);
      assert(objc3_runtime_stdlib_text_v2_scalar_at_checked(result, i, &right) == 0 && left == right);
    }
    assert(objc3_runtime_stdlib_text_v2_release_checked(reference) == 0);
    assert(objc3_runtime_stdlib_text_v2_release_checked(result) == 0);
  };
  check("aaaaa", "aa", "b", "bba", 2);
  check("aaa", "a", "aa", "aaaaaa", 3);
  check("xyz", "xyzw", "", "xyz", 0);
  check("", "x", "a", "", 0);
  check("a🙂雪🙂b", "🙂", "", "a雪b", 2);
  check(std::string_view("a\0b\0", 4), std::string_view("\0", 1), "é", "aébé", 2);
  const std::string long_key = std::string(8192, 'a') + 'b';
  check(long_key + long_key + "x", long_key, "🙂", "🙂🙂x", 2);
  const std::string prefix(131072, 'a');
  auto text = make("雪" + prefix + "b");
  auto needle = make(long_key);
  auto empty = make("");
  uint64_t count = UINT64_MAX;
  int found = 0;
  assert(objc3_runtime_stdlib_text_v2_find_bytes(text, long_key.data(), long_key.size(),
      0, &found, &count) == 0 && found && count == prefix.size() + 3 - 8192);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(text, long_key.data(), long_key.size(),
      1, &found, &count) == 0 && found && count == prefix.size() + 1 - 8192);
  assert(objc3_runtime_stdlib_text_v2_count_matches(text, empty, &count) ==
         OBJC3_STDLIB_V2_INVALID_ARGUMENT && !count);
  auto one = make("a");
  objc3_text_v2_t result = text;
  assert(objc3_runtime_stdlib_text_v2_replace_all(text, one, text, &result) ==
         OBJC3_STDLIB_V2_CAPACITY_EXCEEDED && !result);
#ifdef OBJC3_TEXT_CONSTRUCTION_TESTING
  fail_text_allocation = 0;
  const int status = objc3_runtime_stdlib_text_v2_replace_all(text, needle, empty, &result);
  fail_text_allocation = -1;
  assert(status == OBJC3_STDLIB_V2_OUT_OF_MEMORY && !result);
#endif
  for (auto handle : {text, needle, empty, one})
    assert(objc3_runtime_stdlib_text_v2_release_checked(handle) == 0);
}
void TextOwners() {
  const auto *ops = objc3_generic_text_value_ops();
  const auto *map = objc3_generic_text_map_descriptor();
  const auto *set = objc3_generic_text_set_descriptor();
  assert(map->key_ops.copy_init == ops->copy_init && map->value_ops.destroy == ops->destroy);
  assert(set->hash == map->hash && set->equal == map->equal);
  using namespace std::string_view_literals;
  for (auto input : {""sv, "a\0b"sv, "é"sv, "🙂"sv}) {
    objc3_text_v2_t a = nullptr, b = nullptr, copied = nullptr, moved = nullptr;
    assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(input.data(), input.size(), &a) == 0);
    assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(input.data(), input.size(), &b) == 0 && a != b);
    int equal = 0;
    uint64_t x = 0, y = 0;
    assert(map->equal(&a, &b, &equal) == OBJC3_SERVICE_OK && equal);
    assert(map->hash(&a, &x) == OBJC3_SERVICE_OK && set->hash(&b, &y) == OBJC3_SERVICE_OK && x == y);
    assert(ops->copy_init(&copied, &a) == OBJC3_SERVICE_OK && copied == a);
    const auto old = a;
    ops->destroy(&a);
    assert(!a && ops->move_init(&moved, &copied) == OBJC3_SERVICE_OK && !copied);
    ops->destroy(&copied);
    assert(map->equal(&moved, &b, &equal) == OBJC3_SERVICE_OK && equal);
    ops->destroy(&moved);
    assert(ops->copy_init(&copied, &old) == OBJC3_SERVICE_INVALID_ARGUMENT && !copied);
    assert(set->hash(&old, &x) == OBJC3_SERVICE_INVALID_ARGUMENT);
    assert(set->equal(&b, &old, &equal) == OBJC3_SERVICE_INVALID_ARGUMENT);
    ops->destroy(&b);
  }
  const std::string_view ordered[] = {""sv, "a"sv, "a\0"sv, "a\0b"sv, "e\u0301"sv, "é"sv, "🙂"sv};
  for (auto left : ordered) for (auto right : ordered) {
    objc3_text_v2_t a = nullptr, b = nullptr;
    assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(left.data(), left.size(), &a) == 0);
    assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(right.data(), right.size(), &b) == 0);
    int order = 99, equal = -1;
    assert(objc3_runtime_stdlib_text_v2_compare(a, b, &order) == 0);
    assert(order == (left > right) - (left < right));
    assert(set->equal(&a, &b, &equal) == OBJC3_SERVICE_OK && equal == (left == right));
    ops->destroy(&a);
    ops->destroy(&b);
  }
}

void RecordRanges() {
  auto make = [](std::string_view bytes) {
    objc3_text_v2_t text = nullptr;
    assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(bytes.data(), bytes.size(), &text) == 0);
    return text;
  };
  auto release = [](objc3_text_v2_t text) {
    assert(objc3_runtime_stdlib_text_v2_release_checked(text) == 0);
  };
  const auto empty = make("");
  const auto comma = make(",");
  const auto lines = make("A\r\n🙂\n\rα\u0085β\u2028γ\u2029");
  objc3_text_range_v2_t fields[8] = {{99, 99}};
  uint64_t n = 0;
  assert(objc3_runtime_stdlib_text_v2_line_ranges(lines, nullptr, 0, &n) == 0 && n == 7);
  assert(objc3_runtime_stdlib_text_v2_line_ranges(lines, fields, 6, &n) ==
         OBJC3_STDLIB_V2_CAPACITY_EXCEEDED && n == 7 && fields[0].start == 99);
  assert(objc3_runtime_stdlib_text_v2_line_ranges(lines, fields, 7, &n) == 0);
  const objc3_text_range_v2_t expected[] = {{0,1}, {3,1}, {5,0}, {6,1}, {8,1}, {10,1}, {12,0}};
  for (unsigned i = 0; i < n; ++i)
    assert(fields[i].start == expected[i].start && fields[i].count == expected[i].count);
  objc3_text_v2_t joined = nullptr;
#ifdef OBJC3_TEXT_CONSTRUCTION_TESTING
  const auto live = objc3_test_text_live_count();
  bool completed = false;
  for (int i = 0; i < 32 && !completed; ++i) {
    fail_text_allocation = i;
    const auto status = objc3_runtime_stdlib_text_v2_join_ranges(lines, fields, n, comma, &joined);
    fail_text_allocation = -1;
    completed = status == 0;
    if (completed) release(joined);
    else assert(status == OBJC3_STDLIB_V2_OUT_OF_MEMORY && !joined);
    assert(objc3_test_text_live_count() == live);
  }
  assert(completed);
  objc3_test_text_construction_reset();
#endif
  assert(objc3_runtime_stdlib_text_v2_join_ranges(lines, fields, n, comma, &joined) == 0);
  const std::string normalized = "A,🙂,,α,β,γ,";
#ifdef OBJC3_TEXT_CONSTRUCTION_TESTING
  assert(objc3_test_text_copied_bytes() == normalized.size() && objc3_test_text_decode_calls() == 0);
#endif
  release(lines);
  assert(Bytes(joined) == std::vector<uint8_t>(normalized.begin(), normalized.end()));
  release(joined);
  assert(objc3_runtime_stdlib_text_v2_line_ranges(lines, fields, 8, &n) ==
         OBJC3_STDLIB_V2_STALE_HANDLE && n == 0);
  assert(objc3_runtime_stdlib_text_v2_line_ranges(empty, fields, 8, &n) == 0 &&
         n == 1 && fields[0].count == 0);
  assert(objc3_runtime_stdlib_text_v2_split_ranges(comma, empty, fields, 8, &n) ==
         OBJC3_STDLIB_V2_INVALID_ARGUMENT && !n);
  assert(objc3_runtime_stdlib_text_v2_join_ranges(empty, nullptr, 0, comma, &joined) == 0);
  assert(Bytes(joined).empty());
  release(joined);
  for (const auto &pattern : {std::string("🙂α"), std::string("aa"), std::string(37, 'x'),
                              std::string("\0", 1)}) {
    const auto needle = make(pattern);
    const auto input = pattern + "é" + pattern + pattern + "a" + pattern;
    const auto source = make(input);
    assert(objc3_runtime_stdlib_text_v2_match_ranges(source, needle, nullptr, 0, &n) == 0 && n == 4);
    assert(objc3_runtime_stdlib_text_v2_match_ranges(source, needle, fields, 4, &n) == 0);
    const auto width = pattern == "🙂α" ? 2 : pattern.size();
    assert(fields[1].start == width + 1 && fields[1].count == width);
    assert(objc3_runtime_stdlib_text_v2_split_ranges(source, needle, fields, 4, &n) ==
           OBJC3_STDLIB_V2_CAPACITY_EXCEEDED && n == 5 && fields[0].count == width);
    assert(objc3_runtime_stdlib_text_v2_split_ranges(source, needle, fields, 5, &n) == 0);
    assert(objc3_runtime_stdlib_text_v2_join_ranges(source, fields, n, needle, &joined) == 0);
    assert(Bytes(joined) == Bytes(source));
    release(joined);
    fields[3] = {1, UINT64_MAX};
    assert(objc3_runtime_stdlib_text_v2_join_ranges(source, fields, n, empty, &joined) ==
           OBJC3_STDLIB_V2_OUT_OF_BOUNDS && !joined);
    release(source);
    release(needle);
  }
  const auto huge = make(std::string(1 << 20, ','));
  assert(objc3_runtime_stdlib_text_v2_split_ranges(huge, comma, nullptr, 0, &n) == 0 &&
         n == (1 << 20) + 1);
  const objc3_text_range_v2_t repeated[] = {{0, 1 << 19}, {0, 1 << 19}};
  assert(objc3_runtime_stdlib_text_v2_join_ranges(huge, repeated, 2, empty, &joined) == 0);
  release(joined);
  assert(objc3_runtime_stdlib_text_v2_join_ranges(huge, repeated, 2, comma, &joined) ==
         OBJC3_STDLIB_V2_CAPACITY_EXCEEDED && !joined);
  release(huge);
  release(empty);
  release(comma);
}
}  // namespace

static void TestBorrowedText() {
  constexpr char input[] = "A茶\0🍐";
  struct Read {
    objc3_text_v2_t text = nullptr;
    unsigned visits = 0;
  } read;
  assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(
      input, sizeof(input) - 1, &read.text) == 0);
  auto empty = [](const char *bytes, uint64_t length, void *) {
    assert(bytes && !length);
    return 17;
  };
  auto visit = [](const char *bytes, uint64_t length, void *context) {
    auto &read = *static_cast<Read *>(context);
    ++read.visits;
    assert(length == sizeof(input) - 1);
    auto nested = [](const char *range, uint64_t size, void *base) {
      assert(range == *static_cast<const char **>(base) + 1);
      assert(std::string_view(range, size) == std::string_view("茶\0", 4));
      return 23;
    };
    assert(objc3_runtime_stdlib_text_v2_with_scalars_utf8(
        read.text, 1, 2, nested, &bytes) == 23);
    assert(objc3_runtime_stdlib_text_v2_release_checked(read.text) == 0);
    assert(std::string_view(bytes, length) == std::string_view("A茶\0🍐", 9));
    return 42;
  };
#ifdef OBJC3_TEXT_CONSTRUCTION_TESTING
  objc3_test_text_construction_reset();
#endif
  assert(objc3_runtime_stdlib_text_v2_with_utf8(read.text, nullptr, nullptr) ==
         OBJC3_STDLIB_V2_INVALID_ARGUMENT);
  assert(objc3_runtime_stdlib_text_v2_with_scalars_utf8(
      read.text, 4, 0, empty, nullptr) == 17);
  assert(objc3_runtime_stdlib_text_v2_with_scalars_utf8(
      read.text, 1, UINT64_MAX, visit, &read) == OBJC3_STDLIB_V2_OUT_OF_BOUNDS);
  assert(objc3_runtime_stdlib_text_v2_with_utf8(read.text, visit, &read) == 42);
  assert(objc3_runtime_stdlib_text_v2_with_utf8(read.text, visit, &read) ==
         OBJC3_STDLIB_V2_STALE_HANDLE);
  assert(read.visits == 1);
#ifdef OBJC3_TEXT_CONSTRUCTION_TESTING
  assert(objc3_test_text_copied_bytes() == 0 && objc3_test_text_decode_calls() == 0);
#endif
  assert(objc3_runtime_stdlib_text_v2_create_utf8_checked("", 0, &read.text) == 0);
  assert(objc3_runtime_stdlib_text_v2_with_utf8(read.text, empty, nullptr) == 17);
  assert(objc3_runtime_stdlib_text_v2_release_checked(read.text) == 0);
}

int main() {
  TestBorrowedText();
  ScalarRanges();
  TextPatterns();
  RecordRanges();
  TextOwners();
#ifdef OBJC3_TEXT_CONSTRUCTION_TESTING
  RawInputRejection();
  ConstructionTransactions();
  ConcurrentSourceRelease();
#endif
  const char sample[] = {'A', static_cast<char>(0xf0), static_cast<char>(0x9f),
                         static_cast<char>(0x99), static_cast<char>(0x82),
                         '\0', 'B'};
  objc3_text_v2_t text = nullptr;
  assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(
             sample, sizeof(sample), &text) == OBJC3_STDLIB_V2_OK);

  std::uint64_t count = 0;
  assert(objc3_runtime_stdlib_text_v2_scalar_count_checked(text, &count) ==
         OBJC3_STDLIB_V2_OK);
  assert(count == 4);  // A, U+1F642, embedded NUL, B.

  const char face[] = {static_cast<char>(0xf0), static_cast<char>(0x9f),
                       static_cast<char>(0x99), static_cast<char>(0x82)};
  int found = 0;
  std::uint64_t scalar_index = UINT64_MAX;
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, face, sizeof(face), 0, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_OK);
  assert(found == 1 && scalar_index == 1);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, face, sizeof(face), 2, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_OK);
  assert(found == 0 && scalar_index == 0);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, face, sizeof(face), count, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_OK);
  assert(found == 0 && scalar_index == 0);

  const char nul[] = {'\0'};
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, nul, sizeof(nul), 0, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_OK);
  assert(found == 1 && scalar_index == 2);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, nullptr, 0, count, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_OK);
  assert(found == 1 && scalar_index == count);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, nullptr, 0, count + 1, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_OUT_OF_BOUNDS);
  assert(found == 0 && scalar_index == 0);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, nullptr, 0, UINT64_MAX, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_OUT_OF_BOUNDS);
  assert(found == 0 && scalar_index == 0);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, face, UINT64_MAX, 0, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_CAPACITY_EXCEEDED);
  assert(found == 0 && scalar_index == 0);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, nullptr, 1, 0, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_INVALID_ARGUMENT);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, face, sizeof(face), 0, nullptr, &scalar_index) ==
         OBJC3_STDLIB_V2_INVALID_ARGUMENT);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, face, sizeof(face), 0, &found, nullptr) ==
         OBJC3_STDLIB_V2_INVALID_ARGUMENT);

  const char malformed[] = {static_cast<char>(0x80)};
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, malformed, sizeof(malformed), 0, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_INVALID_UTF8);
  assert(found == 0 && scalar_index == 0);
  // Neither a leading continuation byte nor a truncated scalar can be a
  // scalar-search needle, even when those bytes occur in the haystack.
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, face + 1, sizeof(face) - 1, 0, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_INVALID_UTF8);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, face, sizeof(face) - 1, 0, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_INVALID_UTF8);

  std::uint64_t byte_index = 0;
  assert(objc3_runtime_stdlib_text_v2_find_bytes(
             text, nullptr, 0, sizeof(sample), &found, &byte_index) ==
         OBJC3_STDLIB_V2_OK);
  assert(found == 1 && byte_index == sizeof(sample));
  assert(objc3_runtime_stdlib_text_v2_find_bytes(
             text, nullptr, 0, sizeof(sample) + 1, &found, &byte_index) ==
         OBJC3_STDLIB_V2_OUT_OF_BOUNDS);
  assert(found == 0 && byte_index == 0);
  assert(objc3_runtime_stdlib_text_v2_find_bytes(
             text, "B", 1, sizeof(sample) - 1, &found, &byte_index) ==
         OBJC3_STDLIB_V2_OK);
  assert(found == 1 && byte_index == sizeof(sample) - 1);

  objc3_text_v2_t slice = nullptr;
  assert(objc3_runtime_stdlib_text_v2_slice_scalars(text, 1, 1, &slice) ==
         OBJC3_STDLIB_V2_OK);
  assert((Bytes(slice) == std::vector<std::uint8_t>{0xf0, 0x9f, 0x99, 0x82}));
  objc3_text_v2_t empty = nullptr;
  assert(objc3_runtime_stdlib_text_v2_slice_scalars(text, count, 0, &empty) ==
         OBJC3_STDLIB_V2_OK);
  assert(Bytes(empty).empty());
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             empty, nullptr, 0, 0, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_OK);
  assert(found == 1 && scalar_index == 0);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             empty, face, sizeof(face), 0, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_OK);
  assert(found == 0 && scalar_index == 0);
  objc3_text_v2_t invalid_slice = text;
  assert(objc3_runtime_stdlib_text_v2_slice_scalars(
             text, 1, UINT64_MAX, &invalid_slice) ==
         OBJC3_STDLIB_V2_OUT_OF_BOUNDS);
  assert(invalid_slice == nullptr);
  invalid_slice = text;
  assert(objc3_runtime_stdlib_text_v2_slice_scalars(
             text, UINT64_MAX, 0, &invalid_slice) ==
         OBJC3_STDLIB_V2_OUT_OF_BOUNDS);
  assert(invalid_slice == nullptr);

  objc3_text_builder_v2_t builder = nullptr;
  assert(objc3_runtime_stdlib_text_builder_v2_create(&builder) ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(builder, 0x1f642) ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(builder, 0xd800) ==
         OBJC3_STDLIB_V2_INVALID_ARGUMENT);
  assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(builder, 0xdfff) ==
         OBJC3_STDLIB_V2_INVALID_ARGUMENT);
  assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(builder, 0x110000) ==
         OBJC3_STDLIB_V2_INVALID_ARGUMENT);
  objc3_text_v2_t built = nullptr;
  assert(objc3_runtime_stdlib_text_builder_v2_finish(builder, &built) ==
         OBJC3_STDLIB_V2_OK);
  assert((Bytes(built) == std::vector<std::uint8_t>{0xf0, 0x9f, 0x99, 0x82}));
  // Finish snapshots the contents rather than consuming/resetting the builder.
  assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(builder, 'B') ==
         OBJC3_STDLIB_V2_OK);
  objc3_text_v2_t continued = nullptr;
  assert(objc3_runtime_stdlib_text_builder_v2_finish(builder, &continued) ==
         OBJC3_STDLIB_V2_OK);
  assert((Bytes(continued) ==
          std::vector<std::uint8_t>{0xf0, 0x9f, 0x99, 0x82, 'B'}));
  assert((Bytes(built) == std::vector<std::uint8_t>{0xf0, 0x9f, 0x99, 0x82}));
  assert(objc3_runtime_stdlib_text_builder_v2_reset(builder) ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(builder, 0) ==
         OBJC3_STDLIB_V2_OK);
  objc3_text_v2_t reused = nullptr;
  assert(objc3_runtime_stdlib_text_builder_v2_finish(builder, &reused) ==
         OBJC3_STDLIB_V2_OK);
  assert((Bytes(reused) == std::vector<std::uint8_t>{0}));

  assert(objc3_runtime_stdlib_text_builder_v2_reset(builder) ==
         OBJC3_STDLIB_V2_OK);
  const std::uint32_t scalar_edges[] = {
      0x7f, 0x80, 0x7ff, 0x800, 0xd7ff, 0xe000, 0xffff, 0x10000, 0x10ffff};
  for (const auto scalar : scalar_edges)
    assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(builder, scalar) ==
           OBJC3_STDLIB_V2_OK);
  objc3_text_v2_t edges = nullptr;
  assert(objc3_runtime_stdlib_text_builder_v2_finish(builder, &edges) ==
         OBJC3_STDLIB_V2_OK);
  assert((Bytes(edges) == std::vector<std::uint8_t>{
      0x7f, 0xc2, 0x80, 0xdf, 0xbf, 0xe0, 0xa0, 0x80,
      0xed, 0x9f, 0xbf, 0xee, 0x80, 0x80, 0xef, 0xbf, 0xbf,
      0xf0, 0x90, 0x80, 0x80, 0xf4, 0x8f, 0xbf, 0xbf}));
  std::uint64_t edge_count = 0;
  assert(objc3_runtime_stdlib_text_v2_scalar_count_checked(edges, &edge_count) ==
         OBJC3_STDLIB_V2_OK);
  assert(edge_count == sizeof(scalar_edges) / sizeof(scalar_edges[0]));
  const char last_scalar[] = {static_cast<char>(0xf4), static_cast<char>(0x8f),
                            static_cast<char>(0xbf), static_cast<char>(0xbf)};
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             edges, last_scalar, sizeof(last_scalar), 1, &found,
             &scalar_index) == OBJC3_STDLIB_V2_OK);
  assert(found == 1 && scalar_index == edge_count - 1);

  assert(objc3_runtime_stdlib_text_builder_v2_reset(builder) ==
         OBJC3_STDLIB_V2_OK);
  const std::vector<char> capacity_bytes((1U << 20) - 1, 'a');
  assert(objc3_runtime_stdlib_text_builder_v2_append_utf8(
             builder, capacity_bytes.data(), capacity_bytes.size()) ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(builder, 0x80) ==
         OBJC3_STDLIB_V2_CAPACITY_EXCEEDED);
  // A rejected two-byte scalar must leave enough room for a one-byte scalar.
  assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(builder, 'b') ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(builder, 0) ==
         OBJC3_STDLIB_V2_CAPACITY_EXCEEDED);
  objc3_text_v2_t capacity_text = nullptr;
  assert(objc3_runtime_stdlib_text_builder_v2_finish(builder, &capacity_text) ==
         OBJC3_STDLIB_V2_OK);
  std::uint64_t capacity_count = 0;
  assert(objc3_runtime_stdlib_text_v2_byte_count_checked(
             capacity_text, &capacity_count) == OBJC3_STDLIB_V2_OK);
  assert(capacity_count == 1U << 20);
  std::uint8_t last_byte = 0;
  assert(objc3_runtime_stdlib_text_v2_byte_at_checked(
             capacity_text, capacity_count - 1, &last_byte) ==
         OBJC3_STDLIB_V2_OK);
  assert(last_byte == 'b');
  objc3_text_v2_t prefix = nullptr, joined = nullptr;
  assert(objc3_runtime_stdlib_text_v2_slice_scalars(
             capacity_text, 0, capacity_count - 1, &prefix) == OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_v2_concat(prefix, reused, &joined) ==
         OBJC3_STDLIB_V2_OK);
  std::uint64_t joined_count = 0;
  assert(objc3_runtime_stdlib_text_v2_scalar_count_checked(joined, &joined_count) ==
         OBJC3_STDLIB_V2_OK && joined_count == capacity_count);
  assert(objc3_runtime_stdlib_text_v2_byte_at_checked(joined, joined_count - 1, &last_byte) ==
         OBJC3_STDLIB_V2_OK && last_byte == 0);
  assert(objc3_runtime_stdlib_text_v2_release_checked(joined) == OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_v2_concat(capacity_text, reused, &joined) ==
         OBJC3_STDLIB_V2_CAPACITY_EXCEEDED && !joined);
  assert(objc3_runtime_stdlib_text_v2_release_checked(prefix) == OBJC3_STDLIB_V2_OK);

  assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(nullptr, 'a') ==
         OBJC3_STDLIB_V2_INVALID_HANDLE);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             nullptr, nullptr, 0, 0, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_INVALID_HANDLE);
  assert(found == 0 && scalar_index == 0);

  assert(objc3_runtime_stdlib_text_v2_release_checked(reused) ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_v2_release_checked(built) ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_v2_release_checked(continued) ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_v2_release_checked(edges) ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_v2_release_checked(capacity_text) ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_builder_v2_release(builder) ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_builder_v2_append_scalar(builder, 'a') ==
         OBJC3_STDLIB_V2_STALE_HANDLE);
  assert(objc3_runtime_stdlib_text_v2_release_checked(empty) ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_v2_release_checked(slice) ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_v2_release_checked(text) ==
         OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_v2_find_scalars(
             text, nullptr, 0, 0, &found, &scalar_index) ==
         OBJC3_STDLIB_V2_STALE_HANDLE);
  assert(found == 0 && scalar_index == 0);
}
