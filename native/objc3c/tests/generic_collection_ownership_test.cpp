#include "owned_payload_ledger.h"
#include "runtime/public/objc3_text.h"
#include <string>
#include "runtime/public/generic_associative_service.h"
#include "runtime/public/generic_collection_service.h"

#include <array>
#include <cstddef>
#include <cstdio>
#include <limits>
#include <algorithm>
#include <condition_variable>
#include <thread>
#include <vector>

using namespace owned_payload_test;

extern "C" void *__real__Znwm(std::size_t);
extern "C" void *__wrap__Znwm(std::size_t size) {
  if (ledger.FailAllocation()) throw std::bad_alloc();
  auto expected = ledger.fail_allocation_after_copies.load();
  if (expected >= 0 && ledger.copies >= static_cast<unsigned>(expected) &&
      ledger.fail_allocation_after_copies.exchange(-1) >= 0) throw std::bad_alloc();
  return __real__Znwm(size);
}

extern "C" void *__real__ZnwmSt11align_val_tRKSt9nothrow_t(
    std::size_t, std::align_val_t, const std::nothrow_t &) noexcept;
extern "C" void *__wrap__ZnwmSt11align_val_tRKSt9nothrow_t(
    std::size_t size, std::align_val_t alignment, const std::nothrow_t &tag) noexcept {
  if (ledger.FailAllocation()) return nullptr;
  return __real__ZnwmSt11align_val_tRKSt9nothrow_t(size, alignment, tag);
}

#ifdef OBJC3_GENERIC_ARRAY_STORAGE_TESTING
extern "C" void objc3_test_array_storage_reset();
extern "C" std::uint64_t objc3_test_array_metadata_slots();
extern "C" std::uint64_t objc3_test_array_nodes();
extern "C" std::uint64_t objc3_test_array_chunks();
#endif
#ifdef OBJC3_GENERIC_ASSOCIATIVE_STORAGE_TESTING
extern "C" std::uint64_t objc3_test_associative_probes();
extern "C" std::size_t objc3_test_associative_token_count();
extern "C" std::size_t objc3_test_associative_live_count();
#endif

namespace {
constexpr auto ok = OBJC3_GENERIC_COLLECTION_OK;
auto Map() {
  return objc3_generic_map_descriptor{sizeof(objc3_generic_map_descriptor),
      OBJC3_GENERIC_ASSOCIATIVE_DESCRIPTOR_VERSION, Ops(true), Ops(), Hash, Equal};
}
auto Set() {
  return objc3_generic_set_descriptor{sizeof(objc3_generic_set_descriptor),
      OBJC3_GENERIC_ASSOCIATIVE_DESCRIPTOR_VERSION, Ops(true), Hash, Equal};
}
void CheckSources(const auto &sources) {
  for (const auto &source : sources) assert(source.instance == 0);
}

template <typename Handle, typename Create, typename Release>
void AssociativeConstructionFailures(Create create, Release release) {
  // Learn callback counts from the normal case, then fail every invocation,
  // including new-key/value and duplicate-value construction, under both status
  // mappings. No readback or output destruction can balance a missing rollback.
  ledger.Reset();
  Handle handle = nullptr;
#ifdef OBJC3_GENERIC_ASSOCIATIVE_STORAGE_TESTING
  const auto initial_tokens = objc3_test_associative_token_count();
  const auto initial_live = objc3_test_associative_live_count();
#endif
  assert(create(&handle) == ok && handle);
  const std::array<unsigned, 3> calls = {ledger.copies.load(), ledger.hashes, ledger.equals};
#ifdef OBJC3_GENERIC_ASSOCIATIVE_STORAGE_TESTING
  assert(objc3_test_associative_token_count() == initial_tokens + 1);
  assert(objc3_test_associative_live_count() == initial_live + 1);
#endif
  assert(release(handle) == ok);
  ledger.Balanced();
  for (unsigned kind = 0; kind != 3; ++kind)
    for (unsigned position = 0; position != calls[kind]; ++position)
      for (bool oom : {false, true}) {
        ledger.Reset();
        ledger.FailAt(static_cast<Callback>(kind), position, oom);
        handle = reinterpret_cast<Handle>(1);
        const auto status = create(&handle);
        assert(status == (oom ? OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY : OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT));
        assert(handle == nullptr);
#ifdef OBJC3_GENERIC_ASSOCIATIVE_STORAGE_TESTING
        assert(objc3_test_associative_token_count() == initial_tokens + 1);
        assert(objc3_test_associative_live_count() == initial_live);
#endif
        ledger.Balanced();
      }
  ledger.Reset();
  assert(create(&handle) == ok && handle);
  assert(release(handle) == ok);
  ledger.Balanced();
}

void Rollback() {
  const std::array<Payload, 4> keys = {{{1}, {2}, {1}, {3}}};
  const std::array<Payload, 4> values = {{{10}, {20}, {30}, {40}}};
  const auto descriptor = Map();
  const auto set_descriptor = Set();
  AssociativeConstructionFailures<objc3_generic_map_t>(
      [&](objc3_generic_map_t *out) {
        const auto status = objc3_generic_map_create(
            &descriptor, keys.data(), values.data(), keys.size(), out);
        CheckSources(keys);
        CheckSources(values);
        return status;
      }, objc3_generic_map_release);
  AssociativeConstructionFailures<objc3_generic_set_t>(
      [&](objc3_generic_set_t *out) {
        const auto status = objc3_generic_set_create(
            &set_descriptor, keys.data(), keys.size(), out);
        CheckSources(keys);
        return status;
      }, objc3_generic_set_release);

  auto ops = Ops();
  for (unsigned position = 0; position != values.size(); ++position) {
    ledger.Reset(); ledger.FailAt(Callback::Copy, position);
    objc3_generic_array_t array = reinterpret_cast<objc3_generic_array_t>(1);
    assert(objc3_generic_array_create(&ops, values.data(), values.size(), &array) == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT);
    assert(array == nullptr); ledger.Balanced(); CheckSources(values);
  }
  bool saw_failure = false, saw_success = false;
  for (unsigned position = 0; position != 8 && !saw_success; ++position) {
    ledger.Reset();
    objc3_generic_array_t array = nullptr;
    assert(objc3_generic_array_create(&ops, values.data(), 3, &array) == ok);
    const auto before = ledger.Live();
    ledger.FailAt(Callback::Copy, position);
    const auto status = objc3_generic_array_append(array, &values.back());
    ledger.FailAt(Callback::None, -1);
    if (status == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT) {
      saw_failure = true;
      assert(ledger.Live() == before && "failed mutation leaked candidates or retired published payloads");
    } else { assert(status == ok); saw_success = true; }
    assert(objc3_generic_array_release(array) == ok);
    ledger.Balanced(); CheckSources(values);
  }
  assert(saw_failure && saw_success);

  // The first ordinary allocation after all payload callbacks fails before
  // publication. The ledger itself allocates nothing in callbacks/destructors.
  for (bool associative : {false, true}) {
    ledger.Reset(); ledger.fail_allocation_after_copies = associative ? 8 : 4;
    if (associative) {
      const std::array<Payload, 4> distinct = {{{1}, {2}, {3}, {4}}};
      objc3_generic_map_t map = nullptr;
      assert(objc3_generic_map_create(&descriptor, distinct.data(), values.data(), 4, &map) == OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY);
      assert(!map);
    } else {
      objc3_generic_array_t array = nullptr;
      assert(objc3_generic_array_create(&ops, values.data(), 4, &array) == OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY);
      assert(!array);
    }
    assert(ledger.fail_allocation_after_copies == -1);
    ledger.Balanced();
  }
}

#ifdef OBJC3_GENERIC_ASSOCIATIVE_STORAGE_TESTING
void IndexedKeys() {
  constexpr unsigned n = 2048;
  std::array<std::int64_t, n> keys{};
  std::array<std::int32_t, n> values{};
  for (unsigned i = 0; i < n; ++i) {
    keys[i] = (static_cast<std::int64_t>(i) - n / 2) * (INT64_C(1) << 32);
    values[i] = static_cast<std::int32_t>(i);
  }
  auto descriptor = *objc3_generic_i64_map_descriptor();
  descriptor.value_ops = *objc3_generic_i32_value_ops();
  objc3_generic_map_t map = nullptr, fork = nullptr, merged = nullptr;
  const auto baseline = objc3_test_associative_probes();
  assert(objc3_generic_map_create(&descriptor, keys.data(), values.data(), n, &map) == ok);
  assert(objc3_generic_map_snapshot(map, &fork) == ok);
  std::uint64_t changed = 0;
  assert(objc3_generic_map_remove_many(map, keys.data(), n / 2, &changed) == ok && changed == n / 2);
  assert(objc3_generic_map_insert_many(map, keys.data(), values.data() + n / 2, n / 2, &changed) == ok &&
         changed == n / 2);
  assert(objc3_generic_map_merge(fork, map, &merged) == ok);
  assert(objc3_generic_map_release(map) == ok);
  for (unsigned i = 0; i < n; ++i) {
    int has = 0;
    std::int32_t value = -1;
    assert(objc3_generic_map_lookup(fork, &keys[i], &has, &value) == ok && has && value == values[i]);
    assert(objc3_generic_map_lookup(merged, &keys[i], &has, &value) == ok && has &&
           value == values[i < n / 2 ? i + n / 2 : i]);
    const auto missing = keys[i] + 1;
    assert(objc3_generic_map_lookup(merged, &missing, &has, &value) == ok && !has);
  }
  const auto probes = objc3_test_associative_probes() - baseline;
  assert(probes < 32 * n);
  std::printf("indexed-map-count=%u occupied-slot-probes=%llu\n", n,
              static_cast<unsigned long long>(probes));
  assert(objc3_generic_map_release(merged) == ok);
  assert(objc3_generic_map_release(fork) == ok);

  // Force a resize on the fifth entry. Any allocation failure must keep the
  // old index usable and the pending entry invisible.
  objc3_generic_set_t set = nullptr;
  assert(objc3_generic_set_create(objc3_generic_i32_set_descriptor(), values.data(), 4, &set) == ok);
  bool completed = false;
  for (int failure = 0; failure < 24 && !completed; ++failure) {
    ledger.allocation_failure_position = failure;
    int inserted = 0;
    auto status = objc3_generic_set_insert(set, &values[4], &inserted);
    ledger.allocation_failure_position = -1;
    completed = status == ok;
    assert(completed ? inserted == 1 : status == OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !inserted);
    for (unsigned i = 0; i < 5; ++i) {
      int has = 0;
      assert(objc3_generic_set_contains(set, &values[i], &has) == ok && has == (i < 4 || completed));
    }
  }
  assert(completed);
  int removed = 0;
  assert(objc3_generic_set_remove(set, &values[1], &removed) == ok && removed);
  int has = 0;
  assert(objc3_generic_set_contains(set, &values[4], &has) == ok && has);
  assert(objc3_generic_set_release(set) == ok);

  auto custom = *objc3_generic_i32_set_descriptor();
  custom.equal = [](const void *, const void *, int *out) {
    *out = 1;
    return OBJC3_SERVICE_OK;
  };
  assert(objc3_generic_set_create(&custom, values.data(), 2, &set) ==
         OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !set);

  std::array<objc3_text_v2_t, 512> names{};
  for (unsigned i = 0; i < names.size(); ++i) {
    const auto name = "item-" + std::to_string(i);
    assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(name.data(), name.size(), &names[i]) == 0);
  }
  const auto start = objc3_test_associative_probes();
  assert(objc3_generic_set_create(objc3_generic_text_set_descriptor(), names.data(), names.size(), &set) == ok);
  for (auto name : names) {
    assert(objc3_generic_set_contains(set, &name, &has) == ok && has);
    assert(objc3_runtime_stdlib_text_v2_release_checked(name) == 0);
  }
  assert(objc3_test_associative_probes() - start < 8 * names.size());
  assert(objc3_generic_set_release(set) == ok);
}
#endif

void BulkCopiesAndOrder() {
  auto map_descriptor = Map(); auto set_descriptor = Set();
  for (unsigned count : {0u, 1u, 32u, 128u, 512u, 2048u}) {
    ledger.Reset();
    std::vector<Payload> keys(count), values(count);
    for (unsigned i = 0; i != count; ++i) { keys[i].value = i; values[i].value = 3 * i; }
    objc3_generic_map_t map = nullptr;
    assert(objc3_generic_map_create(&map_descriptor, keys.data(), values.data(), count, &map) == ok);
    assert(ledger.key_copies == count && ledger.value_copies == count && ledger.copies == 2 * count);
    if (count) {
      objc3_generic_map_t fork = nullptr;
      assert(objc3_generic_map_snapshot(map, &fork) == ok);
      int inserted = 0, removed = 0;
      assert(objc3_generic_map_insert(map, &keys[count / 2], keys.data(), &inserted) == ok && !inserted);
      assert(objc3_generic_map_remove(map, keys.data(), &removed) == ok && removed);
      assert(ledger.key_copies == count && ledger.value_copies == count + 1);
      assert(objc3_generic_map_release(fork) == ok);
    }
    assert(objc3_generic_map_release(map) == ok); ledger.Balanced();
    ledger.Reset();
    objc3_generic_set_t set = nullptr;
    assert(objc3_generic_set_create(&set_descriptor, keys.data(), count, &set) == ok);
    assert(ledger.key_copies == count && ledger.value_copies == 0);
    assert(objc3_generic_set_release(set) == ok); ledger.Balanced();
    CheckSources(keys); CheckSources(values);
  }
  const std::array<Payload, 6> keys = {{{2}, {0}, {2}, {1}, {0}, {3}}};
  const std::array<Payload, 6> values = {{{10}, {20}, {30}, {40}, {50}, {0}}};
  for (bool collision : {false, true}) {
    ledger.Reset(); ledger.collisions = collision;
    objc3_generic_map_t map = nullptr;
    assert(objc3_generic_map_create(&map_descriptor, keys.data(), values.data(), 6, &map) == ok);
    assert(ledger.key_copies == 4 && ledger.value_copies == 6);
    objc3_generic_associative_iterator_t iterator = nullptr;
    assert(objc3_generic_map_iterator(map, &iterator) == ok);
    const std::array<std::int64_t, 4> expected_keys = {2, 0, 1, 3}, expected_values = {30, 50, 40, 0};
    for (unsigned i = 0; i != expected_keys.size(); ++i) {
      Payload key{}, value{}; int has = 0;
      assert(objc3_generic_associative_iterator_next(iterator, &has, &key, &value) == ok && has);
      assert(key.value == expected_keys[i] && value.value == expected_values[i]);
      Destroy(&key); Destroy(&value);
    }
    assert(objc3_generic_associative_iterator_release(iterator) == ok);
    assert(objc3_generic_map_release(map) == ok); ledger.Balanced();
    ledger.Reset(); ledger.collisions = collision;
    objc3_generic_set_t set = nullptr;
    assert(objc3_generic_set_create(&set_descriptor, keys.data(), keys.size(), &set) == ok);
    assert(ledger.copies == 4);
    assert(objc3_generic_set_release(set) == ok); ledger.Balanced();
  }
  ledger.Reset(); ledger.incoherent = true;
  const std::array<Payload, 4> incoherent = {{{1}, {2}, {3}, {11}}};
  objc3_generic_map_t map = nullptr;
  assert(objc3_generic_map_create(&map_descriptor, incoherent.data(), values.data(), 4, &map) == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT);
  assert(!map); ledger.Balanced();
}

void AssociativeBatches() {
  const std::array<Payload, 5> keys = {{{1}, {2}, {2}, {3}, {3}}};
  const std::array<Payload, 5> values = {{{10}, {20}, {21}, {30}, {31}}};
  const auto descriptor = Map();
  for (auto callback : {Callback::Copy, Callback::Hash, Callback::Equal}) {
    for (bool remove : {false, true}) {
      bool completed = false;
      for (int position = 0; position < 24 && !completed; ++position) {
        ledger.Reset();
        ledger.collisions = true;
        objc3_generic_map_t map = nullptr, fork = nullptr;
        assert(objc3_generic_map_create(&descriptor, keys.data(), values.data(), 2, &map) == ok);
        assert(objc3_generic_map_snapshot(map, &fork) == ok && fork != map);
        assert(ledger.copies == 4);
        const auto published = ledger.Live();
        objc3_generic_associative_iterator_t iterator = nullptr;
        assert(objc3_generic_map_iterator(map, &iterator) == ok);
        std::uint64_t delta = 99, count = 0;
        ledger.FailAt(callback, position, true);
        auto status = remove
            ? objc3_generic_map_remove_many(map, keys.data() + 1, 4, &delta)
            : objc3_generic_map_insert_many(map, keys.data() + 2, values.data() + 2, 3, &delta);
        ledger.FailAt(Callback::None, -1);
        Payload key{}, value{};
        int has = 0;
        assert(objc3_generic_map_count(map, &count) == ok);
        if (status == ok) {
          completed = true;
          assert((position > 0 || (remove && callback == Callback::Copy)) && delta == 1 && count == (remove ? 1u : 3u));
          assert(ledger.copies == (remove ? 4u : 8u));
          assert(objc3_generic_associative_iterator_next(iterator, &has, &key, &value) ==
                 OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION);
          if (!remove) {
            assert(objc3_generic_map_lookup(map, &keys[3], &has, &value) == ok && has);
            assert(value.value == 31);
            Destroy(&value);
          }
        } else {
          assert(status == OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY);
          assert(delta == 0 && count == 2 && ledger.Live() == published);
          assert(objc3_generic_associative_iterator_next(iterator, &has, &key, &value) == ok && has);
          assert(key.value == 1 && value.value == 10);
          Destroy(&key);
          Destroy(&value);
        }
        assert(objc3_generic_associative_iterator_release(iterator) == ok);
        assert(objc3_generic_map_release(map) == ok);
        assert(objc3_generic_map_lookup(fork, &keys[1], &has, &value) == ok && has);
        assert(value.value == 20);
        Destroy(&value);
        assert(objc3_generic_map_release(fork) == ok);
        ledger.Balanced();
      }
      assert(completed);
    }
  }

  ledger.Reset();
  const auto set_descriptor = Set();
  objc3_generic_set_t set = nullptr, fork = nullptr;
  assert(objc3_generic_set_create(&set_descriptor, keys.data(), 2, &set) == ok);
  assert(objc3_generic_set_snapshot(set, &fork) == ok && ledger.copies == 2);
  std::uint64_t delta = 0, count = 0;
  assert(objc3_generic_set_insert_many(set, keys.data(), 5, &delta) == ok && delta == 1);
  objc3_generic_associative_iterator_t iterator = nullptr;
  assert(objc3_generic_set_iterator(set, &iterator) == ok);
  assert(objc3_generic_set_insert_many(set, keys.data(), 5, &delta) == ok && !delta);
  assert(objc3_generic_set_remove_many(set, nullptr, 0, &delta) == ok && !delta);
  assert(objc3_generic_set_remove_many(set, nullptr, 1, &delta) == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT);
  Payload key{};
  int has = 0;
  assert(objc3_generic_associative_iterator_next(iterator, &has, &key, nullptr) == ok && has);
  Destroy(&key);
  assert(objc3_generic_associative_iterator_release(iterator) == ok);
  assert(objc3_generic_set_remove_many(set, keys.data() + 1, 4, &delta) == ok && delta == 2);
  assert(objc3_generic_set_count(set, &count) == ok && count == 1);
  assert(objc3_generic_set_count(fork, &count) == ok && count == 2);
  assert(objc3_generic_set_release(fork) == ok);
  assert(objc3_generic_set_release(set) == ok);
  ledger.Balanced();
}

void AssociativeCombinations() {
  const std::array<Payload, 3> left = {{{3}, {1}, {2}}}, right = {{{2}, {4}, {3}}};
  const auto descriptor = Set();
  const std::array operations = {objc3_generic_set_union, objc3_generic_set_intersection,
      objc3_generic_set_difference, objc3_generic_set_symmetric_difference};
  const std::array<std::vector<int>, 4> expected = {{{3, 1, 2, 4}, {3, 2}, {1}, {1, 4}}};
  for (unsigned i = 0; i < operations.size(); ++i) {
    ledger.Reset();
    ledger.collisions = true;
    objc3_generic_set_t a = nullptr, b = nullptr, result = nullptr;
    assert(objc3_generic_set_create(&descriptor, left.data(), 3, &a) == ok);
    assert(objc3_generic_set_create(&descriptor, right.data(), 3, &b) == ok);
    std::uint64_t count = 0;
    assert(operations[i](a, a, &result) == ok && result != a);
    assert(objc3_generic_set_count(result, &count) == ok && count == (i < 2 ? 3u : 0u));
    assert(objc3_generic_set_release(result) == ok);
    ledger.FailAt(Callback::Equal, 1);
    assert(operations[i](a, b, &result) == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !result);
    ledger.FailAt(Callback::Copy, 0);
    assert(operations[i](a, b, &result) == ok && result != a && result != b);
    assert(objc3_generic_set_release(a) == ok && objc3_generic_set_release(b) == ok);
    assert(ledger.copies == 6 && ledger.Live().size() == expected[i].size());
    ledger.FailAt(Callback::None, -1);
    objc3_generic_associative_iterator_t iterator = nullptr;
    assert(objc3_generic_set_iterator(result, &iterator) == ok);
    int has = 0;
    Payload key{};
    for (int value : expected[i]) {
      assert(objc3_generic_associative_iterator_next(iterator, &has, &key, nullptr) == ok && has);
      assert(key.value == value);
      Destroy(&key);
    }
    assert(objc3_generic_associative_iterator_next(iterator, &has, &key, nullptr) == ok && !has);
    assert(objc3_generic_associative_iterator_release(iterator) == ok);
    assert(objc3_generic_set_release(result) == ok);
    ledger.Balanced();
  }

  ledger.Reset();
  objc3_generic_set_t a = nullptr, b = nullptr, rejected = nullptr;
  auto incompatible = descriptor;
  incompatible.key_ops = Ops(false);
  assert(objc3_generic_set_create(&descriptor, left.data(), 1, &a) == ok);
  assert(objc3_generic_set_create(&incompatible, right.data(), 1, &b) == ok);
  assert(objc3_generic_set_union(a, b, &rejected) == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !rejected);
  assert(objc3_generic_set_release(b) == ok);
  const Payload thirteen{13};
  ledger.incoherent = true;
  assert(objc3_generic_set_create(&descriptor, &thirteen, 1, &b) == ok);
  assert(objc3_generic_set_union(a, b, &rejected) == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !rejected);
  assert(objc3_generic_set_release(a) == ok && objc3_generic_set_release(b) == ok);
  ledger.Reset();

  const auto map = Map();
  objc3_generic_map_t x = nullptr, y = nullptr, merged = nullptr;
  assert(objc3_generic_map_create(&map, left.data(), left.data(), 3, &x) == ok);
  assert(objc3_generic_map_create(&map, right.data(), left.data(), 3, &y) == ok);
  bool completed = false;
  for (int i = 0; i < 32 && !completed; ++i) {
    ledger.allocation_failure_position = i;
    const auto status = objc3_generic_map_merge(x, y, &merged);
    ledger.allocation_failure_position = -1;
    completed = status == ok;
    if (!completed) assert(status == OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !merged);
    assert(ledger.Live().size() == 12);
  }
  assert(completed && ledger.copies == 12);
  int changed = 0;
  assert(objc3_generic_map_insert(x, &left[1], &left[0], &changed) == ok && !changed);
  assert(ledger.copies == 13);
  assert(objc3_generic_map_remove(y, &right[0], &changed) == ok && changed);
  assert(ledger.copies == 13);
  assert(objc3_generic_map_release(x) == ok && objc3_generic_map_release(y) == ok);
  assert(ledger.Live().size() == 8);
  objc3_generic_associative_iterator_t iterator = nullptr;
  assert(objc3_generic_map_iterator(merged, &iterator) == ok);
  const std::array<int, 4> values = {2, 1, 3, 1};
  for (unsigned i = 0; i < values.size(); ++i) {
    Payload key{}, value{};
    int has = 0;
    assert(objc3_generic_associative_iterator_next(iterator, &has, &key, &value) == ok && has);
    assert(key.value == expected[0][i] && value.value == values[i]);
    Destroy(&key);
    Destroy(&value);
  }
  assert(objc3_generic_associative_iterator_release(iterator) == ok);
  assert(objc3_generic_map_release(merged) == ok);
  ledger.Balanced();
}

void AssociativeReplacementRollback() {
  const std::array<Payload, 3> keys = {{{1}, {2}, {3}}};
  const std::array<Payload, 3> values = {{{10}, {20}, {30}}};
  const Payload replacement{40};
  const auto descriptor = Map();
  bool completed = false;
  for (unsigned position = 0; position != 12 && !completed; ++position) {
    ledger.Reset();
    objc3_generic_map_t map = nullptr;
    assert(objc3_generic_map_create(&descriptor, keys.data(), values.data(), keys.size(), &map) == ok);
    objc3_generic_associative_iterator_t iterator = nullptr;
    assert(objc3_generic_map_iterator(map, &iterator) == ok);
    const auto published = ledger.Live();
    ledger.FailAt(Callback::Copy, position);
    int inserted = 1;
    const auto status = objc3_generic_map_insert(map, &keys[1], &replacement, &inserted);
    ledger.FailAt(Callback::None, -1);
    assert(!inserted);
    Payload key{}, value{};
    int has = 0;
    if (status == ok) {
      assert(position > 0);
      completed = true;
      assert(objc3_generic_associative_iterator_next(iterator, &has, &key, &value) ==
             OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION && !has);
    } else {
      assert(status == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && ledger.Live() == published);
      for (unsigned index = 0; index != keys.size(); ++index) {
        assert(objc3_generic_associative_iterator_next(iterator, &has, &key, &value) == ok && has);
        assert(key.value == keys[index].value && value.value == values[index].value);
        Destroy(&key);
        Destroy(&value);
      }
      assert(objc3_generic_associative_iterator_next(iterator, &has, &key, &value) == ok && !has);
    }
    assert(objc3_generic_associative_iterator_release(iterator) == ok);
    assert(objc3_generic_map_release(map) == ok);
    ledger.Balanced();
    CheckSources(keys);
    CheckSources(values);
    assert(!replacement.instance);
  }
  assert(completed);
}

const void *previous_zero_value = nullptr;
template <bool Key>
objc3_service_status CopyZero(void *destination, const void *source) {
  assert(destination && source && reinterpret_cast<std::uintptr_t>(destination) % 64 == 0 &&
         reinterpret_cast<std::uintptr_t>(source) % 64 == 0);
  if constexpr (!Key) assert(source != previous_zero_value);
  if (ledger.Fail(Callback::Copy)) return ledger.Failure();
  ledger.RegisterZero(destination);
  if constexpr (Key) ++ledger.key_copies; else ++ledger.value_copies;
  return OBJC3_SERVICE_OK;
}
void DestroyZero(void *destination) { ledger.DestroyZero(destination); }
objc3_service_status MoveZero(void *destination, void *source) { return CopyZero<false>(destination, source); }
objc3_service_status HashZero(const void *source, std::uint64_t *out) {
  assert(source && reinterpret_cast<std::uintptr_t>(source) % 64 == 0);
  if (ledger.Fail(Callback::Hash)) return ledger.Failure();
  *out = 0; return OBJC3_SERVICE_OK;
}
objc3_service_status EqualZero(const void *left, const void *right, int *out) {
  assert(left && right && reinterpret_cast<std::uintptr_t>(left) % 64 == 0 &&
         reinterpret_cast<std::uintptr_t>(right) % 64 == 0);
  if (ledger.Fail(Callback::Equal)) return ledger.Failure();
  *out = 1; return OBJC3_SERVICE_OK;
}
void ZeroSizedAndBounds() {
  const objc3_value_ops key_ops = {sizeof(objc3_value_ops), OBJC3_VALUE_OPS_VERSION, 0, 64,
      CopyZero<true>, MoveZero, DestroyZero};
  auto value_ops = key_ops; value_ops.copy_init = CopyZero<false>;
  const objc3_generic_map_descriptor descriptor = {sizeof(objc3_generic_map_descriptor),
      OBJC3_GENERIC_ASSOCIATIVE_DESCRIPTOR_VERSION, key_ops, value_ops, HashZero, EqualZero};
  const objc3_generic_set_descriptor set_descriptor = {sizeof(objc3_generic_set_descriptor),
      OBJC3_GENERIC_ASSOCIATIVE_DESCRIPTOR_VERSION, key_ops, HashZero, EqualZero};
  ledger.Reset(); objc3_generic_map_t map = nullptr;
  assert(objc3_generic_map_create(&descriptor, nullptr, nullptr, 3, &map) == ok);
  assert(ledger.key_copies == 1 && ledger.value_copies == 3 && ledger.Live().size() == 2);
  // The last constructed logical value is still live. A null replacement
  // must supply a fresh synthetic source instead of reading that value.
  const auto prior = ledger.Live();
  previous_zero_value = ledger.events[prior.back()].address;
  int inserted = -1;
  assert(objc3_generic_map_insert(map, nullptr, nullptr, &inserted) == ok && !inserted);
  previous_zero_value = nullptr;
  assert(ledger.value_copies == 4 && ledger.Live().size() == 2 && ledger.Live() != prior);
  assert(objc3_generic_map_release(map) == ok); ledger.Balanced();
  ledger.Reset(); objc3_generic_set_t set = nullptr;
  assert(objc3_generic_set_create(&set_descriptor, nullptr, 3, &set) == ok);
  assert(ledger.key_copies == 1 && ledger.Live().size() == 1);
  assert(objc3_generic_set_release(set) == ok); ledger.Balanced();
  ledger.Reset(); objc3_generic_array_t array = nullptr;
  assert(objc3_generic_array_create(&value_ops, nullptr, 33, &array) == ok);
  assert(ledger.Live().size() == 33);
  assert(objc3_generic_array_set(array, 31, nullptr) == ok);
  assert(objc3_generic_array_append(array, nullptr) == ok);
  assert(ledger.Live().size() == 34);
  assert(objc3_generic_array_get(array, 32, nullptr) == ok);
  assert(ledger.Live().size() == 34); // internal copy-out is also destroyed
  assert(objc3_generic_array_release(array) == ok); ledger.Balanced();
  for (unsigned position = 0; position != 4; ++position) {
    ledger.Reset(); ledger.FailAt(Callback::Copy, position);
    map = nullptr;
    assert(objc3_generic_map_create(&descriptor, nullptr, nullptr, 3, &map) == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT);
    assert(!map); ledger.Balanced();
  }
  ledger.Reset();
  constexpr std::uint64_t cap = 1u << 20;
  assert(objc3_generic_map_create(&descriptor, nullptr, nullptr, cap + 1, &map) == OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED && !map);
  assert(objc3_generic_set_create(&set_descriptor, nullptr, cap + 1, &set) == OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED && !set);
  assert(objc3_generic_array_create(&value_ops, nullptr, cap + 1, &array) == OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED && !array);
  // At the legal cap, controlled callback rejection occurs after admission.
  ledger.FailAt(Callback::Hash, 0);
  assert(objc3_generic_map_create(&descriptor, nullptr, nullptr, cap, &map) == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !map);
  ledger.FailAt(Callback::Hash, 0);
  assert(objc3_generic_set_create(&set_descriptor, nullptr, cap, &set) == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !set);
  auto invalid = value_ops; invalid.payload_alignment = std::numeric_limits<std::uint64_t>::max();
  assert(objc3_generic_array_create(&invalid, nullptr, 1, &array) == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !array);
  invalid = value_ops; invalid.payload_size = std::numeric_limits<std::uint64_t>::max();
  assert(objc3_generic_array_create(&invalid, nullptr, 2, &array) != ok && !array);
  ledger.Reset();
  ledger.FailAt(Callback::Hash, 0);
  const std::array<Payload, 2> inputs{};
  auto bad_map = Map();
  auto bad_set = Set();
  for (const auto overflow : {std::uint64_t{1} << 63, std::numeric_limits<std::uint64_t>::max()}) {
    bad_map.value_ops.payload_size = overflow;
    bad_set.key_ops.payload_size = overflow;
    assert(objc3_generic_map_create(&bad_map, inputs.data(), inputs.data(), 2, &map) ==
           OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !map);
    assert(objc3_generic_set_create(&bad_set, inputs.data(), 2, &set) ==
           OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !set);
  }
  bad_map = Map(); bad_map.value_ops.payload_alignment = 3;
  bad_set = Set(); bad_set.key_ops.payload_alignment = 3;
  assert(objc3_generic_map_create(&bad_map, inputs.data(), inputs.data(), 1, &map) ==
         OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !map);
  assert(objc3_generic_set_create(&bad_set, inputs.data(), 1, &set) ==
         OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !set);
  assert(!ledger.hashes && !ledger.equals && !ledger.copies);
  ledger.Balanced();
}

void AllocationSweeps() {
  auto ops = Ops(); auto map_descriptor = Map(); auto set_descriptor = Set();
  const std::array<Payload, 4> sources = {{{1}, {2}, {3}, {4}}};
  for (unsigned family = 0; family != 3; ++family) {
    bool completed = false; unsigned failures = 0;
    for (unsigned position = 0; position != 64 && !completed; ++position) {
#ifdef OBJC3_GENERIC_ASSOCIATIVE_STORAGE_TESTING
      const auto before_tokens = objc3_test_associative_token_count();
      const auto before_live = objc3_test_associative_live_count();
#endif
      ledger.Reset(); ledger.allocation_failure_position = position;
      objc3_generic_map_t map = nullptr; objc3_generic_set_t set = nullptr; objc3_generic_array_t array = nullptr;
      auto status = family == 0 ? objc3_generic_map_create(&map_descriptor, sources.data(), sources.data(), sources.size(), &map)
          : family == 1 ? objc3_generic_set_create(&set_descriptor, sources.data(), sources.size(), &set)
                        : objc3_generic_array_create(&ops, sources.data(), sources.size(), &array);
      ledger.allocation_failure_position = -1;
      if (status == ok) {
        completed = true;
        if (family == 0) assert(objc3_generic_map_release(map) == ok);
        if (family == 1) assert(objc3_generic_set_release(set) == ok);
        if (family == 2) assert(objc3_generic_array_release(array) == ok);
      } else {
        ++failures;
        assert(status == OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !map && !set && !array);
      }
#ifdef OBJC3_GENERIC_ASSOCIATIVE_STORAGE_TESTING
      assert(objc3_test_associative_token_count() == before_tokens + (family < 2 && completed));
      assert(objc3_test_associative_live_count() == before_live);
#endif
      ledger.Balanced(); CheckSources(sources);
    }
    assert(completed && failures > 0);
  }
}

void ArrayMutationSweeps() {
  auto ops = Ops();
  for (const bool fail_allocation : {false, true}) for (unsigned operation = 0; operation != 5; ++operation) {
    bool completed = false; unsigned failures = 0;
    for (unsigned position = 0; position != 64 && !completed; ++position) {
      ledger.Reset();
      std::array<Payload, 33> initial{};
      for (std::size_t index = 0; index < initial.size(); ++index) initial[index].value = index;
      objc3_generic_array_t array = nullptr;
      assert(objc3_generic_array_create(&ops, initial.data(), initial.size(), &array) == ok);
      objc3_generic_iterator_t iterator = nullptr;
      assert(objc3_generic_array_iterator(array, &iterator) == ok);
      const auto published = ledger.Live(); Payload replacement{99};
      if (fail_allocation) ledger.allocation_failure_position = position;
      else ledger.FailAt(Callback::Copy, position);
      const auto status = operation == 0 ? objc3_generic_array_set(array, 0, &replacement)
          : operation == 1 ? objc3_generic_array_append(array, &replacement)
          : operation == 2 ? objc3_generic_array_remove(array, 31)
          : operation == 3 ? objc3_generic_array_replace_range(array, 30, 2, initial.data(), 4)
                           : objc3_generic_array_append_many(array, initial.data(), 4);
      ledger.allocation_failure_position = -1;
      ledger.FailAt(Callback::None, -1);
      if (status == ok) completed = true;
      else {
        ++failures;
        assert(status == (fail_allocation ? OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY
                                         : OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT));
        assert(ledger.Live() == published && "failed mutation changed published ownership");
      }
      Payload output{}; int has = 0;
      const auto read = objc3_generic_iterator_next(iterator, &has, &output);
      if (completed) assert(read == OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION && !has && !output.instance);
      else {
        assert(read == ok && has && output.value == initial.front().value);
        Destroy(&output);
        for (std::size_t index = 1; index < initial.size(); ++index) {
          assert(objc3_generic_iterator_next(iterator, &has, &output) == ok && has);
          assert(output.value == initial[index].value);
          Destroy(&output);
        }
        assert(objc3_generic_iterator_next(iterator, &has, &output) == ok && !has);
      }
      assert(objc3_generic_iterator_release(iterator) == ok);
      assert(objc3_generic_array_release(array) == ok); ledger.Balanced(); CheckSources(initial);
    }
    assert(completed && failures > 0);
  }
}

void ArrayComposition() {
  ledger.Reset();
  auto ops = Ops();
  std::array<Payload, 96> values{};
  for (std::size_t i = 0; i < values.size(); ++i) values[i].value = i;
  objc3_generic_array_t a = nullptr, b = nullptr, joined = nullptr;
  assert(objc3_generic_array_create(&ops, values.data(), values.size(), &a) == ok);
  assert(objc3_generic_array_snapshot_range(a, 32, 64, &b) == ok);
  assert(objc3_generic_array_concat(b, a, &joined) == ok);
  assert(objc3_generic_array_append_array(b, b) == ok);
  assert(objc3_generic_array_replace_from(a, 32, 64, a, 0, 64) == ok);
  assert(objc3_generic_array_replace_from(joined, 64, 32, b, 32, 32) == ok);
  assert(ledger.copies == 96);
  auto verify = [](objc3_generic_array_t array, unsigned length, auto expected) {
    std::uint64_t size = 0;
    assert(objc3_generic_array_count(array, &size) == ok && size == length);
    for (unsigned i = 0; i < length; ++i) {
      Payload out{};
      assert(objc3_generic_array_get(array, i, &out) == ok);
      assert(out.value == expected(i));
      Destroy(&out);
    }
  };
  verify(a, 96, [](unsigned i) { return i < 32 ? i : i - 32; });
  verify(b, 128, [](unsigned i) { return 32 + i % 64; });
  assert(objc3_generic_array_release(a) == ok);
  assert(objc3_generic_array_release(b) == ok);
  assert(ledger.Live().size() == 64);
  verify(joined, 160, [](unsigned i) {
    return i < 64 ? i + 32 : i < 96 ? i : i - 64;
  });

  objc3_generic_array_t range = nullptr;
  assert(objc3_generic_array_snapshot_range(joined, 160, 0, &range) == ok);
  assert(objc3_generic_array_release(range) == ok);
  assert(objc3_generic_array_snapshot_range(joined, 161, 0, &range) ==
         OBJC3_GENERIC_COLLECTION_OUT_OF_BOUNDS && !range);
  assert(objc3_generic_array_replace_from(joined, 1, 0, joined, 1, UINT64_MAX) ==
         OBJC3_GENERIC_COLLECTION_OUT_OF_BOUNDS);
  auto different = Ops(true);
  assert(objc3_generic_array_create(&different, values.data(), 1, &range) == ok);
  assert(objc3_generic_array_append_array(joined, range) == OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT);
  assert(objc3_generic_array_release(range) == ok);
  objc3_generic_view_t view = nullptr;
  assert(objc3_generic_array_slice(joined, 0, 1, &view) == ok);
  const auto live = ledger.Live();
  ledger.FailAt(Callback::Copy, 33, true);
  assert(objc3_generic_array_replace_from(joined, 1, 5, joined, 2, 6) ==
         OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY);
  ledger.FailAt(Callback::None, -1);
  assert(ledger.Live() == live);
  std::uint64_t size = 0;
  assert(objc3_generic_view_count(view, &size) == ok && size == 1);
  assert(objc3_generic_array_snapshot_range(joined, 1, 45, &range) == ok);
  assert(objc3_generic_array_replace_from(range, 1, 5, range, 2, 6) == ok);
  assert(objc3_generic_array_release(joined) == ok);
  assert(objc3_generic_view_release(view) == ok);
  verify(range, 46, [](unsigned i) {
    return i == 0 ? 33u : i < 7 ? 34 + i : 32 + i;
  });
  assert(objc3_generic_array_release(range) == ok);
  ledger.Balanced();
}

void ArrayRangeSharing() {
  ledger.Reset();
  auto ops = Ops();
  std::array<Payload, 129> values{};
  for (std::size_t i = 0; i < values.size(); ++i) values[i].value = i;
  objc3_generic_array_t array = nullptr, snapshot = nullptr;
  assert(objc3_generic_array_create(&ops, values.data(), values.size(), &array) == ok);
  const auto copies = ledger.copies.load();
  assert(objc3_generic_array_snapshot(array, &snapshot) == ok && snapshot != array);
  objc3_generic_view_t view = nullptr;
  assert(objc3_generic_array_slice(array, 30, 5, &view) == ok);
  assert(objc3_generic_array_replace_range(array, 129, 0, nullptr, 0) == ok);
  assert(objc3_generic_array_replace_range(array, 130, 0, nullptr, 0) ==
         OBJC3_GENERIC_COLLECTION_OUT_OF_BOUNDS);
  assert(objc3_generic_array_replace_range(array, 1, UINT64_MAX, nullptr, 0) ==
         OBJC3_GENERIC_COLLECTION_OUT_OF_BOUNDS);
  assert(objc3_generic_array_append_many(array, values.data(), UINT64_MAX) ==
         OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED);
  std::uint64_t size = 0;
  assert(objc3_generic_view_count(view, &size) == ok && size == 5);
  assert(objc3_generic_array_replace_range(array, 32, 64, nullptr, 0) == ok);
  assert(ledger.copies.load() == copies);
  assert(objc3_generic_view_count(view, &size) == OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION);
  assert(objc3_generic_view_release(view) == ok);
  assert(objc3_generic_array_replace_range(array, 32, 0, values.data() + 32, 32) == ok);
  assert(ledger.copies.load() == copies + 32);
  assert(objc3_generic_array_append_many(array, values.data(), 3) == ok);
  assert(ledger.copies.load() == copies + 36);
  assert(objc3_generic_array_count(array, &size) == ok && size == 100);
  for (std::size_t i = 0; i < size; ++i) {
    Payload output{};
    assert(objc3_generic_array_get(array, i, &output) == ok);
    const auto expected = i < 64 ? i : i < 97 ? i + 32 : i - 97;
    assert(output.value == static_cast<std::int64_t>(expected));
    Destroy(&output);
  }
  assert(objc3_generic_array_release(array) == ok);
  assert(objc3_generic_array_count(snapshot, &size) == ok && size == values.size());
  for (std::size_t i = 0; i < size; ++i) {
    Payload output{};
    assert(objc3_generic_array_get(snapshot, i, &output) == ok);
    assert(output.value == static_cast<std::int64_t>(i));
    Destroy(&output);
  }
  assert(objc3_generic_array_replace_range(snapshot, 0, size, nullptr, 0) == ok);
  assert(objc3_generic_array_count(snapshot, &size) == ok && size == 0);
  assert(objc3_generic_array_release(snapshot) == ok);
  ledger.Balanced();
  CheckSources(values);
}

void ArrayScaling() {
  auto ops = Ops();
  for (unsigned count : {32u, 128u, 512u, 2048u}) {
    ledger.Reset();
    objc3_generic_array_t array = nullptr;
    assert(objc3_generic_array_create(&ops, nullptr, 0, &array) == ok);
#ifdef OBJC3_GENERIC_ARRAY_STORAGE_TESTING
    objc3_test_array_storage_reset();
#endif
    for (unsigned i = 0; i != count; ++i) {
      Payload source{static_cast<std::int64_t>(i)};
      assert(objc3_generic_array_append(array, &source) == ok && source.instance == 0);
    }
    const auto append_copies = ledger.copies.load();
    assert(append_copies >= count && append_copies <= 32 * count);
#ifdef OBJC3_GENERIC_ARRAY_STORAGE_TESTING
    assert(objc3_test_array_metadata_slots() <= 192 * count);
    assert(objc3_test_array_nodes() == 3 * count);
    assert(objc3_test_array_chunks() == count);
    objc3_test_array_storage_reset();
#endif
    const auto before = ledger.Live();
    const auto copies = ledger.copies.load();
    Payload replacement{-1};
    assert(objc3_generic_array_set(array, count / 2, &replacement) == ok);
    const auto set_copies = ledger.copies.load() - copies;
    assert(set_copies <= 32);
    std::printf("array-count=%u append-payload-copies=%u replacement-payload-copies=%u\n", count, append_copies, set_copies);
    const auto after = ledger.Live();
    unsigned preserved = 0;
    for (auto id : before) preserved += std::binary_search(after.begin(), after.end(), id);
    assert(preserved >= count - 32);
#ifdef OBJC3_GENERIC_ARRAY_STORAGE_TESTING
    assert(objc3_test_array_metadata_slots() <= 192);
    assert(objc3_test_array_nodes() == 3 && objc3_test_array_chunks() == 1);
#endif
    for (unsigned i : {0u, 31u, 32u, count / 2, count - 1}) {
      if (i >= count) continue;
      Payload output{};
      assert(objc3_generic_array_get(array, i, &output) == ok);
      assert(output.value == (i == count / 2 ? -1 : static_cast<std::int64_t>(i)));
      Destroy(&output);
    }
    assert(objc3_generic_array_release(array) == ok); ledger.Balanced();
    // Bulk input remains one ownership copy per element, with the same layout.
    ledger.Reset(); std::vector<Payload> source(count);
    assert(objc3_generic_array_create(&ops, source.data(), count, &array) == ok);
    assert(ledger.copies == count);
    assert(objc3_generic_array_release(array) == ok); ledger.Balanced();
  }
  ledger.Reset();
  std::vector<Payload> source(65);
  std::vector<std::int64_t> expected;
  for (unsigned i = 0; i != source.size(); ++i) { source[i].value = i; expected.push_back(i); }
  objc3_generic_array_t array = nullptr;
  assert(objc3_generic_array_create(&ops, source.data(), source.size(), &array) == ok);
  while (!expected.empty()) {
    const auto index = expected.size() > 32 ? 31 : expected.size() / 2;
    assert(objc3_generic_array_remove(array, index) == ok);
    expected.erase(expected.begin() + index);
    for (unsigned i = 0; i != expected.size(); ++i) {
      Payload output{};
      assert(objc3_generic_array_get(array, i, &output) == ok && output.value == expected[i]);
      Destroy(&output);
    }
  }
  std::uint64_t count = 99;
  assert(objc3_generic_array_count(array, &count) == ok && count == 0);
  assert(objc3_generic_array_release(array) == ok); ledger.Balanced();
}

std::mutex reader_mutex;
std::condition_variable reader_changed;
bool reader_entered = false, reader_continue = false;
thread_local bool gated_reader = false;
void GateReader() {
  if (!gated_reader) return;
  gated_reader = false;
  std::unique_lock lock(reader_mutex);
  reader_entered = true; reader_changed.notify_all();
  reader_changed.wait(lock, [] { return reader_continue; });
}
void ReaderRetirement() {
  auto ops = Ops(); auto descriptor = Map();
  for (unsigned route = 0; route != 4; ++route) {
    ledger.Reset();
    std::array<Payload, 40> sources{};
    for (unsigned i = 0; i != sources.size(); ++i) sources[i].value = i;
    objc3_generic_array_t array = nullptr;
    objc3_generic_map_t map = nullptr;
    objc3_generic_view_t view = nullptr;
    objc3_generic_iterator_t iterator = nullptr;
    objc3_generic_associative_iterator_t associative = nullptr;
    if (route == 3) {
      assert(objc3_generic_map_create(&descriptor, sources.data(), sources.data(), sources.size(), &map) == ok);
      assert(objc3_generic_map_iterator(map, &associative) == ok);
    } else {
      assert(objc3_generic_array_create(&ops, sources.data(), sources.size(), &array) == ok);
      if (route == 1) assert(objc3_generic_array_slice(array, 0, 1, &view) == ok);
      if (route == 2) assert(objc3_generic_array_iterator(array, &iterator) == ok);
    }
    const auto old_ids = ledger.Live();
    reader_entered = reader_continue = false;
    ledger.on_callback = GateReader;
    Payload output{}, output_key{}; int has = 0;
    auto status = OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT;
    std::thread reader([&] {
      gated_reader = true;
      if (route == 0) status = objc3_generic_array_get(array, 0, &output);
      if (route == 1) status = objc3_generic_view_get(view, 0, &output);
      if (route == 2) status = objc3_generic_iterator_next(iterator, &has, &output);
      if (route == 3) status = objc3_generic_associative_iterator_next(associative, &has, &output_key, &output);
    });
    { std::unique_lock lock(reader_mutex); reader_changed.wait(lock, [] { return reader_entered; }); }
    Payload replacement{999};
    if (route == 3) {
      int inserted = 1;
      assert(objc3_generic_map_insert(map, &sources[0], &replacement, &inserted) == ok && inserted == 0);
      assert(objc3_generic_map_release(map) == ok);
      assert(objc3_generic_associative_iterator_release(associative) == ok);
    } else {
      assert(objc3_generic_array_set(array, 0, &replacement) == ok);
      assert(objc3_generic_array_release(array) == ok);
      if (view) assert(objc3_generic_view_release(view) == ok);
      if (iterator) assert(objc3_generic_iterator_release(iterator) == ok);
    }
    // All old logical instances stay alive while the callback pins its version.
    const auto during = ledger.Live();
    for (auto id : old_ids) assert(std::binary_search(during.begin(), during.end(), id));
    { std::lock_guard lock(reader_mutex); reader_continue = true; }
    reader_changed.notify_all(); reader.join(); ledger.on_callback = nullptr;
    if (route == 0) {
      assert(status == ok && output.value == 0 && ledger.Live().size() == 1);
      Destroy(&output);
    } else {
      assert(status == OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION && !has);
      assert(!output.instance && !output_key.instance);
    }
    ledger.Balanced(); CheckSources(sources);
  }
}

objc3_generic_array_t reentrant_array = nullptr;
bool reentered_array = false;
void AppendReentrantly() {
  if (reentered_array) return;
  reentered_array = true;
  Payload next{777};
  assert(objc3_generic_array_append(reentrant_array, &next) == ok);
}
struct SortContext {
  int calls = 0;
  int fail_at = -1;
  bool reenter = false;
};
objc3_service_status CompareGroup(const void *a, const void *b, void *context, int *order) {
  auto &state = *static_cast<SortContext *>(context);
  if (state.calls++ == state.fail_at) return OBJC3_SERVICE_OUT_OF_MEMORY;
  if (state.reenter) AppendReentrantly();
  const auto left = static_cast<const Payload *>(a)->value / 10;
  const auto right = static_cast<const Payload *>(b)->value / 10;
  *order = (left > right) - (left < right);
  return OBJC3_SERVICE_OK;
}

void ArrayOrdering() {
  ledger.Reset();
  const auto ops = Ops();
  const Payload input[] = {{23}, {12}, {21}, {34}, {10}, {24}, {11}};
  objc3_generic_array_t source = nullptr, sorted = nullptr;
  assert(objc3_generic_array_create(&ops, input, 7, &source) == ok);
  SortContext state;
  std::array<uint64_t, 7> indices{};
  indices.fill(77);
  uint64_t count = 0, start = 0;
  assert(objc3_generic_array_sorted_indices(source, CompareGroup, &state, nullptr, 0, &count) == ok &&
         count == 7 && !state.calls);
  assert(objc3_generic_array_sorted_indices(source, CompareGroup, &state, indices.data(), 6, &count) ==
         OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED && count == 7 && !state.calls);
  state.fail_at = 4;
  assert(objc3_generic_array_sorted_indices(source, CompareGroup, &state, indices.data(), 7, &count) ==
         OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !count);
  for (auto index : indices) assert(index == 77);
  state = {};
  assert(objc3_generic_array_sorted_indices(source, CompareGroup, &state, indices.data(), 7, &count) == ok);
  const std::array<uint64_t, 7> expected = {1, 4, 6, 0, 2, 5, 3};
  assert(indices == expected && ledger.copies == 7);
  const auto live = ledger.Live();
  objc3_generic_view_t view = nullptr;
  assert(objc3_generic_array_slice(source, 0, 7, &view) == ok);
  for (int i = 0; i < 7; ++i) {
    ledger.FailAt(Callback::Copy, i, true);
    assert(objc3_generic_array_sort(source, CompareGroup, &state) == OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY);
    assert(ledger.Live() == live && objc3_generic_view_count(view, &count) == ok && count == 7);
  }
  ledger.FailAt(Callback::None, -1);
  bool completed = false;
  for (int i = 0; i < 32 && !completed; ++i) {
    ledger.allocation_failure_position = i;
    auto status = objc3_generic_array_sorted(source, CompareGroup, &state, &sorted);
    ledger.allocation_failure_position = -1;
    completed = status == ok;
    if (!completed) assert(status == OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !sorted && ledger.Live() == live);
  }
  assert(completed);
  for (unsigned i = 0; i < 7; ++i) {
    Payload output{};
    assert(objc3_generic_array_get(sorted, i, &output) == ok && output.value == input[expected[i]].value);
    Destroy(&output);
  }
  const Payload search{29};
  assert(objc3_generic_array_equal_range(sorted, &search, CompareGroup, &state, &start, &count) == ok &&
         start == 3 && count == 3);
  state = {0, 3, false};
  assert(objc3_generic_array_equal_range(sorted, &search, CompareGroup, &state, &start, &count) ==
         OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !start && !count);
  state = {};
  const Payload missing{40};
  assert(objc3_generic_array_equal_range(sorted, &missing, CompareGroup, &state, &start, &count) == ok &&
         start == 7 && count == 0);
  assert(objc3_generic_array_sort(source, CompareGroup, &state) == ok);
  assert(objc3_generic_view_count(view, &count) == OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION);
  assert(objc3_generic_view_release(view) == ok);
  assert(objc3_generic_array_slice(source, 0, 7, &view) == ok);
  auto copies = ledger.copies.load();
  assert(objc3_generic_array_sort(source, CompareGroup, &state) == ok && ledger.copies == copies);
  assert(objc3_generic_view_count(view, &count) == ok && count == 7);
  assert(objc3_generic_view_release(view) == ok);
  assert(objc3_generic_array_release(sorted) == ok);
  const uint64_t bad[] = {1, UINT64_MAX};
  assert(objc3_generic_array_gather(source, bad, 2, &sorted) == OBJC3_GENERIC_COLLECTION_OUT_OF_BOUNDS &&
         !sorted && ledger.copies == copies);
  const uint64_t repeat[] = {2, 2, 0};
  assert(objc3_generic_array_gather(source, repeat, 3, &sorted) == ok);
  assert(objc3_generic_array_release(source) == ok);
  Payload output{};
  assert(objc3_generic_array_get(sorted, 1, &output) == ok && output.value == 11);
  Destroy(&output);
  assert(objc3_generic_array_release(sorted) == ok);
  ledger.Balanced();

  // Swapping whole aligned chunks can reuse both payload blocks.
  ledger.Reset();
  Payload blocks[64]{};
  for (int i = 0; i < 64; ++i) blocks[i].value = 10 * ((i + 32) % 64);
  assert(objc3_generic_array_create(&ops, blocks, 64, &source) == ok);
  assert(objc3_generic_array_sorted(source, CompareGroup, &state, &sorted) == ok && ledger.copies == 64);
  assert(objc3_generic_array_release(sorted) == ok);
  reentered_array = false;
  reentrant_array = source;
  state.reenter = true;
  assert(objc3_generic_array_sort(source, CompareGroup, &state) ==
         OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION);
  assert(reentered_array && objc3_generic_array_count(source, &count) == ok && count == 65);
  assert(objc3_generic_array_get(source, 64, &output) == ok && output.value == 777);
  Destroy(&output);
  assert(objc3_generic_array_release(source) == ok);
  reentrant_array = nullptr;
  ledger.Balanced();
}

struct PredicateState {
  uint64_t calls = 0;
  uint64_t threshold = 32;
  uint64_t fail = UINT64_MAX;
  bool reenter = false;
};

objc3_service_status SelectPayload(const void *slot, uint64_t index, void *context, int *out) {
  auto &state = *static_cast<PredicateState *>(context);
  assert(state.calls++ == index);
  if (index == state.fail) return OBJC3_SERVICE_OUT_OF_MEMORY;
  if (state.reenter) AppendReentrantly();
  const auto &payload = *static_cast<const Payload *>(slot);
  ledger.Validate(payload);
  assert(payload.value == static_cast<int64_t>(index));
  *out = index >= state.threshold;
  return OBJC3_SERVICE_OK;
}

objc3_service_status MakePayload(const void *slot, uint64_t index, void *, void *out) {
  Payload value{*static_cast<const int32_t *>(slot) + static_cast<int64_t>(index)};
  return Copy<false>(out, &value);
}

void ArrayQueries() {
  ledger.Reset();
  const auto ops = Ops();
  auto integers = objc3_generic_i32_value_ops();
  std::array<int32_t, 65> input{};
  objc3_generic_array_t numbers = nullptr, source = nullptr, selected = nullptr;
  assert(objc3_generic_array_create(integers, input.data(), input.size(), &numbers) == ok);
  // Include failures on both sides of each physical chunk boundary.
  for (int fail : {0, 1, 31, 32, 33, 63, 64}) {
    ledger.FailAt(Callback::Copy, fail, true);
    assert(objc3_generic_array_map(numbers, integers, &ops, MakePayload, nullptr, &source) ==
           OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !source);
    ledger.Balanced();
  }
  ledger.FailAt(Callback::None, -1);
  bool complete = false;
  for (int i = 0; i < 48 && !complete; ++i) {
    ledger.allocation_failure_position = i;
    const auto status = objc3_generic_array_map(numbers, integers, &ops, MakePayload, nullptr, &source);
    ledger.allocation_failure_position = -1;
    complete = status == ok;
    if (!complete) {
      assert(status == OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !source);
      ledger.Balanced();
    }
  }
  assert(complete);
  assert(objc3_generic_array_release(numbers) == ok);
  const auto copies = ledger.copies.load();
  auto stop_visit = [](const void *slot, uint64_t index, void *context) {
    auto &visits = *static_cast<uint64_t *>(context);
    assert(index == visits++ && static_cast<const Payload *>(slot)->value == static_cast<int64_t>(index));
    return index == 32 ? OBJC3_SERVICE_INVALID_ARGUMENT : OBJC3_SERVICE_OK;
  };
  uint64_t visits = 0;
  assert(objc3_generic_array_for_each(source, &ops, stop_visit, &visits) ==
         OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && visits == 33);
  PredicateState state;
  uint64_t answer = 0;
  int truth = 0;
  assert(objc3_generic_array_first_index(source, &ops, SelectPayload, &state, &answer) == ok &&
         answer == 32 && state.calls == 33);
  state = {0, 66};
  assert(objc3_generic_array_first_index(source, &ops, SelectPayload, &state, &answer) ==
         OBJC3_GENERIC_COLLECTION_NOT_FOUND && answer == UINT64_MAX && state.calls == 65);
  state = {0, 0, 34};
  assert(objc3_generic_array_count_if(source, &ops, SelectPayload, &state, &answer) ==
         OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !answer);
  state = {};
  assert(objc3_generic_array_any(source, &ops, SelectPayload, &state, &truth) == ok &&
         truth && state.calls == 33);
  state = {};
  assert(objc3_generic_array_all(source, &ops, SelectPayload, &state, &truth) == ok &&
         !truth && state.calls == 1);
  state = {};
  assert(objc3_generic_array_filter(source, integers, SelectPayload, &state, &selected) ==
         OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !selected && !state.calls);
  auto malformed = [](const void *, uint64_t, void *, int *out) {
    *out = 2;
    return OBJC3_SERVICE_OK;
  };
  assert(objc3_generic_array_filter(source, &ops, malformed, nullptr, &selected) ==
         OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !selected);
  state = {0, 0};
  assert(objc3_generic_array_filter(source, &ops, SelectPayload, &state, &selected) == ok &&
         selected != source && state.calls == 65);
  assert(objc3_generic_array_release(selected) == ok);
  state = {0, 65};
  assert(objc3_generic_array_filter(source, &ops, SelectPayload, &state, &selected) == ok);
  state = {};
  assert(objc3_generic_array_all(selected, &ops, SelectPayload, &state, &truth) == ok && truth);
  assert(objc3_generic_array_any(selected, &ops, SelectPayload, &state, &truth) == ok && !truth);
  assert(!state.calls && ledger.copies == copies);
  assert(objc3_generic_array_release(selected) == ok);
  state = {0, 1};
  ledger.FailAt(Callback::Copy, 35, true);
  const auto live = ledger.Live();
  assert(objc3_generic_array_filter(source, &ops, SelectPayload, &state, &selected) ==
         OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !selected && ledger.Live() == live);
  ledger.FailAt(Callback::None, -1);
  reentrant_array = source;
  reentered_array = false;
  state = {0, 32, UINT64_MAX, true};
  assert(objc3_generic_array_filter(source, &ops, SelectPayload, &state, &selected) == ok);
  assert(state.calls == 65 && reentered_array);
  assert(objc3_generic_array_count(source, &answer) == ok && answer == 66);
  assert(objc3_generic_array_release(source) == ok);
  reentrant_array = nullptr;
  assert(objc3_generic_array_count(selected, &answer) == ok && answer == 33);
  for (unsigned i = 0; i < 33; ++i) {
    Payload element{};
    assert(objc3_generic_array_get(selected, i, &element) == ok && element.value == i + 32);
    Destroy(&element);
  }
  assert(objc3_generic_array_release(selected) == ok);
  ledger.Balanced();
}

void ArrayReentry() {
  for (bool range : {false, true}) for (bool destruction : {false, true}) {
    ledger.Reset(); reentered_array = false;
    auto ops = Ops(); std::array<Payload, 33> source{};
    assert(objc3_generic_array_create(&ops, source.data(), source.size(), &reentrant_array) == ok);
    if (destruction) ledger.on_destroy = AppendReentrantly;
    else ledger.on_callback = AppendReentrantly;
    Payload replacement{123};
    const auto status = range
        ? objc3_generic_array_replace_range(reentrant_array, 0, 1, &replacement, 1)
        : objc3_generic_array_set(reentrant_array, 0, &replacement);
    ledger.on_callback = ledger.on_destroy = nullptr;
    assert(reentered_array);
    assert(status == (destruction ? ok : OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION));
    std::uint64_t count = 0; Payload output{};
    assert(objc3_generic_array_count(reentrant_array, &count) == ok && count == 34);
    assert(objc3_generic_array_get(reentrant_array, 0, &output) == ok && output.value == (destruction ? 123 : 0));
    Destroy(&output);
    assert(objc3_generic_array_get(reentrant_array, 33, &output) == ok && output.value == 777);
    Destroy(&output);
    assert(objc3_generic_array_release(reentrant_array) == ok);
    reentrant_array = nullptr; ledger.Balanced();
  }
}

objc3_generic_map_t unrelated = nullptr;
bool entered = false;
void ReenterUnrelated() {
  if (entered) return;
  entered = true;
  std::uint64_t count = 0;
  assert(objc3_generic_map_count(unrelated, &count) == ok);
  Payload key{99}, value{100}; int inserted = 0;
  assert(objc3_generic_map_insert(unrelated, &key, &value, &inserted) == ok);
}
void PairedArrays() {
  ledger.Reset();
  const auto descriptor = Map();
  const auto key_descriptor = Set();
  const Payload keys[] = {{3}, {1}, {3}, {2}, {3}};
  const Payload values[] = {{30}, {10}, {31}, {20}, {32}};
  objc3_generic_array_t a = nullptr, b = nullptr, shorter = nullptr;
  assert(objc3_generic_array_create(&descriptor.key_ops, keys, 5, &a) == ok);
  assert(objc3_generic_array_create(&descriptor.value_ops, values, 5, &b) == ok);
  assert(objc3_generic_array_snapshot_range(b, 0, 4, &shorter) == ok);
  assert(objc3_generic_map_from_arrays(&descriptor, a, shorter, &unrelated) ==
         OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !unrelated);
  assert(objc3_generic_map_from_arrays(&descriptor, b, a, &unrelated) ==
         OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT && !unrelated);
  assert(objc3_generic_array_release(shorter) == ok);
  const auto live = ledger.Live();
  for (auto callback : {Callback::Hash, Callback::Equal, Callback::Copy}) {
    ledger.FailAt(callback, 1, true);
    assert(objc3_generic_map_from_arrays(&descriptor, a, b, &unrelated) ==
           OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !unrelated && ledger.Live() == live);
    ledger.FailAt(callback, 1, true);
    assert(objc3_generic_array_frequencies(&key_descriptor, a, &unrelated) ==
           OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !unrelated && ledger.Live() == live);
  }
  ledger.FailAt(Callback::None, -1);
  const auto before = ledger.key_copies;
  objc3_generic_set_t distinct = nullptr;
  assert(objc3_generic_set_from_array(&key_descriptor, a, &distinct) == ok);
  uint64_t count = 0;
  assert(objc3_generic_set_count(distinct, &count) == ok && count == 3);
  assert(ledger.key_copies == before + 3);
  assert(objc3_generic_set_release(distinct) == ok);
  objc3_generic_map_t counts = nullptr;
  assert(objc3_generic_array_frequencies(&key_descriptor, a, &counts) == ok);
  assert(ledger.key_copies == before + 6);
  int found = 0;
  int64_t frequency = 0;
  assert(objc3_generic_map_lookup(counts, keys, &found, &frequency) == ok && found && frequency == 3);
  assert(objc3_generic_map_release(counts) == ok);

  // Mutate the values array during the first hash callback. Both input
  // versions must already be pinned and the appended owner must stay out.
  reentrant_array = b;
  reentered_array = false;
  ledger.on_callback = AppendReentrantly;
  assert(objc3_generic_map_from_arrays(&descriptor, a, b, &unrelated) == ok && reentered_array);
  ledger.on_callback = nullptr;
  reentrant_array = nullptr;
  assert(objc3_generic_array_count(b, &count) == ok && count == 6);
  assert(objc3_generic_array_release(a) == ok && objc3_generic_array_release(b) == ok);
  const auto stored = ledger.Live();
  for (int i = 0; i < 6; ++i) {
    ledger.FailAt(Callback::Copy, i, true);
    assert(objc3_generic_map_entries(unrelated, &a, &b) == OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY);
    assert(!a && !b && ledger.Live() == stored);
  }
  ledger.FailAt(Callback::None, -1);
  bool success = false;
  for (int i = 0; i < 64 && !success; ++i) {
    ledger.allocation_failure_position = i;
    auto status = objc3_generic_map_entries(unrelated, &a, &b);
    ledger.allocation_failure_position = -1;
    success = status == ok;
    if (!success)
      assert(status == OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !a && !b && ledger.Live() == stored);
  }
  assert(success && objc3_generic_array_release(a) == ok && objc3_generic_array_release(b) == ok);
  entered = false;
  ledger.on_callback = ReenterUnrelated;
  assert(objc3_generic_map_entries(unrelated, &a, &b) == ok && entered);
  ledger.on_callback = nullptr;
  assert(objc3_generic_map_count(unrelated, &count) == ok && count == 4);
  assert(objc3_generic_map_release(unrelated) == ok);
  unrelated = nullptr;
  assert(objc3_generic_array_count(a, &count) == ok && count == 3);
  assert(objc3_generic_array_count(b, &count) == ok && count == 3);
  const int expected_keys[] = {3, 1, 2}, expected_values[] = {32, 10, 20};
  for (int i = 0; i < 3; ++i) {
    Payload key{}, value{};
    assert(objc3_generic_array_get(a, i, &key) == ok && key.value == expected_keys[i]);
    assert(objc3_generic_array_get(b, i, &value) == ok && value.value == expected_values[i]);
    Destroy(&key);
    Destroy(&value);
  }
  assert(objc3_generic_array_release(a) == ok && objc3_generic_array_release(b) == ok);
  ledger.Balanced();
}

void BulkReads() {
  ledger.Reset();
  auto descriptor = Map();
  const Payload keys[] = {{3}, {1}, {2}, {9}};
  const Payload values[] = {{30}, {10}, {20}};
  assert(objc3_generic_map_create(&descriptor, keys, values, 3, &unrelated) == ok);
  objc3_generic_array_t keys_out = nullptr, values_out = nullptr, result = nullptr;
  const auto live = ledger.Live();
  for (int i = 0; i < 3; ++i) {
    ledger.FailAt(Callback::Copy, i, true);
    assert(objc3_generic_map_values(unrelated, &result) == OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY);
    assert(!result && ledger.Live() == live);
    ledger.FailAt(Callback::Hash, i);
    std::array<uint8_t, 3> flags = {7, 7, 7};
    assert(objc3_generic_map_contains_many(unrelated, keys, 3, flags.data()) ==
           OBJC3_GENERIC_COLLECTION_INVALID_ARGUMENT);
    for (auto flag : flags) assert(flag == 7);
  }
  ledger.FailAt(Callback::None, -1);
  const auto copies = ledger.copies.load();
  assert(objc3_generic_map_lookup_many(unrelated, keys, 4, &result) ==
         OBJC3_GENERIC_COLLECTION_NOT_FOUND && !result && ledger.copies == copies);
  uint8_t flags[4] = {};
  assert(objc3_generic_map_contains_many(unrelated, keys, 4, flags) == ok);
  assert(flags[0] && flags[1] && flags[2] && !flags[3]);
  assert(objc3_generic_map_contains_many(unrelated, nullptr, 0, nullptr) == ok);
  assert(objc3_generic_map_lookup_many(unrelated, nullptr, 0, &result) == ok);
  std::uint64_t count = 1;
  assert(objc3_generic_array_count(result, &count) == ok && count == 0);
  assert(objc3_generic_array_release(result) == ok);
  assert(objc3_generic_map_lookup_many(unrelated, keys, UINT64_MAX, &result) ==
         OBJC3_GENERIC_COLLECTION_CAPACITY_EXCEEDED && !result);
  assert(objc3_generic_map_keys(unrelated, &keys_out) == ok);
  // A callback adds an entry while the output array is being populated.
  // All projected values must come from the original version.
  entered = false;
  ledger.on_callback = ReenterUnrelated;
  assert(objc3_generic_map_values(unrelated, &values_out) == ok);
  ledger.on_callback = nullptr;
  assert(entered && objc3_generic_map_count(unrelated, &count) == ok && count == 4);
  assert(objc3_generic_array_count(values_out, &count) == ok && count == 3);
  const Payload query[] = {{2}, {99}, {2}};
  assert(objc3_generic_map_lookup_many(unrelated, query, 3, &result) == ok);
  assert(objc3_generic_map_release(unrelated) == ok);
  unrelated = nullptr;
  for (int i = 0; i < 3; ++i) {
    Payload output{};
    assert(objc3_generic_array_get(keys_out, i, &output) == ok && output.value == keys[i].value);
    Destroy(&output);
    assert(objc3_generic_array_get(values_out, i, &output) == ok && output.value == values[i].value);
    Destroy(&output);
    assert(objc3_generic_array_get(result, i, &output) == ok && output.value == (i == 1 ? 100 : 20));
    Destroy(&output);
  }
  for (auto array : {keys_out, values_out, result}) assert(objc3_generic_array_release(array) == ok);
  ledger.Balanced();
}

void Reentry() {
  ledger.Reset();
  auto descriptor = Map();
  assert(objc3_generic_map_create_empty(&descriptor, &unrelated) == ok);
  ledger.on_callback = ReenterUnrelated; entered = false;
  Payload key{1}, value{2}; objc3_generic_map_t map = nullptr;
  assert(objc3_generic_map_create(&descriptor, &key, &value, 1, &map) == ok);
  assert(entered); ledger.on_callback = nullptr;
  assert(objc3_generic_map_release(map) == ok);
  // The same callback now edits the batch target after its snapshot is taken.
  // Start empty so only the inner key can survive the generation conflict.
  assert(objc3_generic_map_release(unrelated) == ok);
  assert(objc3_generic_map_create_empty(&descriptor, &unrelated) == ok);
  ledger.on_callback = ReenterUnrelated;
  entered = false;
  std::uint64_t delta = 99, count = 0;
  assert(objc3_generic_map_insert_many(unrelated, &key, &value, 1, &delta) ==
         OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION);
  ledger.on_callback = nullptr;
  assert(entered && !delta);
  assert(objc3_generic_map_count(unrelated, &count) == ok && count == 1);
  Payload inner{99}, result{};
  int found = 0;
  assert(objc3_generic_map_lookup(unrelated, &inner, &found, &result) == ok && found);
  assert(result.value == 100);
  Destroy(&result);
  const auto live = ledger.Live();
  bool completed = false;
  for (int i = 0; i < 32 && !completed; ++i) {
    ledger.allocation_failure_position = i;
    auto status = objc3_generic_map_insert_many(unrelated, &key, &value, 1, &delta);
    ledger.allocation_failure_position = -1;
    if (status == ok) {
      assert(delta == 1 && i > 0);
      completed = true;
    } else {
      assert(status == OBJC3_GENERIC_COLLECTION_OUT_OF_MEMORY && !delta);
      assert(ledger.Live() == live);
    }
  }
  assert(completed);
  assert(objc3_generic_map_release(unrelated) == ok);
  unrelated = nullptr; ledger.Balanced();
}
} // namespace

int main() {
  Rollback();
  BulkCopiesAndOrder();
#ifdef OBJC3_GENERIC_ASSOCIATIVE_STORAGE_TESTING
  IndexedKeys();
#endif
  AssociativeBatches();
  AssociativeCombinations();
  AssociativeReplacementRollback();
  ZeroSizedAndBounds();
  AllocationSweeps();
  ArrayMutationSweeps();
  ArrayRangeSharing();
  ArrayComposition();
  ArrayScaling();
  ReaderRetirement();
  ArrayOrdering();
  ArrayQueries();
  ArrayReentry();
  PairedArrays();
  BulkReads();
  Reentry();
  ledger.Balanced();
}
