#include "runtime/public/objc3_collections.h"

#include <algorithm>
#include <array>
#include <cstdio>
#include <cstdlib>
#include <cstdint>
#include <thread>
#include <map>
#include <atomic>
#include <new>
#include <limits>
#include <vector>

static void check(bool condition) {
  if (!condition) {
    std::fputs("concurrent map-count contract failed\n", stderr);
    std::abort();
  }
}

#ifdef OBJC3_RUNTIME_I32_INDEX_TESTING
static std::atomic<long> fail_allocation_after{-1};
static unsigned allocations_before_failure = 0;
extern "C" void *__real__Znwm(std::size_t);
extern "C" void *__wrap__Znwm(std::size_t size) {
  const auto remaining = fail_allocation_after.load();
  if (remaining >= 0) {
    if (fail_allocation_after.fetch_sub(1) == 0) throw std::bad_alloc();
    ++allocations_before_failure;
  }
  return __real__Znwm(size);
}
static void index_allocation_rollback() {
  bool failed_after_preparation = false, succeeded = false;
  for (bool map_case : {false, true}) for (long fail_at = 0; fail_at != 8; ++fail_at) {
    objc3_map_i32_i32_v2_t map = nullptr;
    objc3_set_i32_v2_t set = nullptr;
    objc3_iterator_i32_v2_t iterator = nullptr;
    if (map_case) {
      check(objc3_runtime_stdlib_map_i32_i32_v2_create(&map) == 0);
      check(objc3_runtime_stdlib_map_i32_i32_v2_iterator(map, &iterator) == 0);
    } else {
      check(objc3_runtime_stdlib_set_i32_v2_create(&set) == 0);
      check(objc3_runtime_stdlib_set_i32_v2_iterator(set, &iterator) == 0);
    }
    uint64_t inserted_count = 99;
    int inserted = -1;
    allocations_before_failure = 0;
    fail_allocation_after = fail_at;
    const auto status = map_case ?
        objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, 42, 17, &inserted_count) :
        objc3_runtime_stdlib_set_i32_v2_insert(set, 42, &inserted);
    fail_allocation_after = -1;
    check(status == 0 || status == OBJC3_STDLIB_V2_OUT_OF_MEMORY);
    uint64_t count = 99;
    int found = -1, has_value = -1;
    int32_t key = -1, value = -1;
    if (map_case) {
      check(objc3_runtime_stdlib_map_i32_i32_v2_count(map, &count) == 0);
      check(objc3_runtime_stdlib_map_i32_i32_v2_contains(map, 42, &found) == 0);
    } else {
      check(objc3_runtime_stdlib_set_i32_v2_count(set, &count) == 0);
      check(objc3_runtime_stdlib_set_i32_v2_contains(set, 42, &found) == 0);
    }
    if (status == 0) {
      succeeded = true;
      check(count == 1 && found == 1);
    } else {
      failed_after_preparation |= allocations_before_failure != 0;
      check(count == 0 && found == 0);
      check(map_case ? inserted_count == 0 : inserted == 0);
      // Failed allocating preparation cannot publish a semantic mutation.
      check((map_case ? objc3_runtime_stdlib_map_i32_i32_v2_iterator_next(iterator, &has_value, &key, &value) :
             objc3_runtime_stdlib_iterator_i32_v2_next(iterator, &has_value, &key)) == 0 && !has_value);
      if (map_case) check(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, 42, 17, &inserted_count) == 0 && inserted_count == 1);
      else check(objc3_runtime_stdlib_set_i32_v2_insert(set, 42, &inserted) == 0 && inserted == 1);
    }
    check((map_case ? objc3_runtime_stdlib_map_i32_i32_v2_iterator_next(iterator, &has_value, &key, &value) :
           objc3_runtime_stdlib_iterator_i32_v2_next(iterator, &has_value, &key)) == OBJC3_STDLIB_V2_MUTATED_DURING_ITERATION);
    check(objc3_runtime_stdlib_iterator_i32_v2_release(iterator) == 0);
    if (map_case) check(objc3_runtime_stdlib_map_i32_i32_v2_release(map) == 0);
    else check(objc3_runtime_stdlib_set_i32_v2_release(set) == 0);
  }
  check(failed_after_preparation && succeeded);
}
extern "C" void objc3_test_i32_index_reset();
extern "C" uint64_t objc3_test_i32_index_hash_calls();
extern "C" uint64_t objc3_test_i32_index_equal_calls();
static void indexed_work() {
  objc3_map_i32_i32_v2_t map = nullptr;
  objc3_set_i32_v2_t set = nullptr;
  check(objc3_runtime_stdlib_map_i32_i32_v2_create(&map) == 0);
  check(objc3_runtime_stdlib_set_i32_v2_create(&set) == 0);
  constexpr int32_t size = 16384;
  // Count each operation independently so a scan in one service cannot hide
  // behind index probes from a different service or operation.
  const auto measure = [&](const char *operation, auto action) {
    objc3_test_i32_index_reset();
    for (int32_t key = 0; key < size; ++key) action(key);
    const auto hashes = objc3_test_i32_index_hash_calls();
    const auto probes = hashes + objc3_test_i32_index_equal_calls();
    check(hashes >= size && probes < 64 * size);
    std::printf("i32 %s: %d entries, %llu probes\n", operation, size,
                static_cast<unsigned long long>(probes));
  };
  measure("map insert", [&](int32_t key) {
    uint64_t count = 0;
    check(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, key, key ^ 42, &count) == 0);
    check(count == static_cast<uint64_t>(key + 1));
  });
  measure("set insert", [&](int32_t key) {
    int inserted = 0;
    check(objc3_runtime_stdlib_set_i32_v2_insert(set, key, &inserted) == 0 && inserted == 1);
  });
  measure("map duplicate", [&](int32_t key) {
    uint64_t count = 0;
    check(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, key, key ^ 42, &count) == 0);
    check(count == size);
  });
  measure("set duplicate", [&](int32_t key) {
    int inserted = -1;
    check(objc3_runtime_stdlib_set_i32_v2_insert(set, key, &inserted) == 0 && inserted == 0);
  });
  measure("map get", [&](int32_t key) {
    int found = 0;
    int32_t value = 0;
    check(objc3_runtime_stdlib_map_i32_i32_v2_get(map, key, &found, &value) == 0);
    check(found == 1 && value == (key ^ 42));
    check(objc3_runtime_stdlib_map_i32_i32_v2_get(map, -key - 1, &found, &value) == 0);
    check(found == 0 && value == 0);
  });
  measure("map contains", [&](int32_t key) {
    int found = 0;
    check(objc3_runtime_stdlib_map_i32_i32_v2_contains(map, key, &found) == 0 && found == 1);
    check(objc3_runtime_stdlib_map_i32_i32_v2_contains(map, -key - 1, &found) == 0 && found == 0);
  });
  measure("set contains", [&](int32_t key) {
    int found = 0;
    check(objc3_runtime_stdlib_set_i32_v2_contains(set, key, &found) == 0 && found == 1);
    check(objc3_runtime_stdlib_set_i32_v2_contains(set, -key - 1, &found) == 0 && found == 0);
  });
  check(objc3_runtime_stdlib_map_i32_i32_v2_release(map) == 0);
  check(objc3_runtime_stdlib_set_i32_v2_release(set) == 0);
}

static void index_capacity() {
  constexpr int32_t capacity = 1 << 20;
  objc3_map_i32_i32_v2_t map = nullptr;
  check(objc3_runtime_stdlib_map_i32_i32_v2_create(&map) == OBJC3_STDLIB_V2_OK);
  uint64_t count = 0;
  for (int32_t key = 0; key != capacity; ++key) {
    check(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, key, key, &count) ==
          OBJC3_STDLIB_V2_OK && count == static_cast<uint64_t>(key + 1));
  }
  // Make room for only the first new key. Neither that insertion nor the
  // replacement of an existing key may be observable after capacity failure.
  int removed = 0;
  check(objc3_runtime_stdlib_map_i32_i32_v2_remove(map, capacity - 1, &removed) == 0 && removed);
  const objc3_map_entry_i32_i32_v2_t batch[] = {{0, -5}, {capacity, 8}, {capacity + 1, 9}};
  check(objc3_runtime_stdlib_map_i32_i32_v2_insert_many(map, batch, 3, &count) ==
        OBJC3_STDLIB_V2_CAPACITY_EXCEEDED && !count);
  int present = 0;
  int32_t unchanged = -1;
  check(objc3_runtime_stdlib_map_i32_i32_v2_get(map, 0, &present, &unchanged) == 0 && present && !unchanged);
  check(objc3_runtime_stdlib_map_i32_i32_v2_contains(map, capacity, &present) == 0 && !present);
  check(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, capacity - 1, capacity - 1, &count) == 0 &&
        count == capacity);
  objc3_iterator_i32_v2_t iterator = nullptr;
  check(objc3_runtime_stdlib_map_i32_i32_v2_iterator(map, &iterator) == OBJC3_STDLIB_V2_OK);
  check(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, capacity, -1, &count) ==
        OBJC3_STDLIB_V2_CAPACITY_EXCEEDED && count == 0);
  int has = 0;
  int32_t key = -1, value = -1;
  check(objc3_runtime_stdlib_map_i32_i32_v2_iterator_next(iterator, &has, &key, &value) ==
        OBJC3_STDLIB_V2_OK && has && key == 0 && value == 0);
  check(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, 0, -1, &count) ==
        OBJC3_STDLIB_V2_OK && count == capacity);
  check(objc3_runtime_stdlib_map_i32_i32_v2_iterator_next(iterator, &has, &key, &value) ==
        OBJC3_STDLIB_V2_MUTATED_DURING_ITERATION);
  check(objc3_runtime_stdlib_map_i32_i32_v2_get(map, 0, &has, &value) ==
        OBJC3_STDLIB_V2_OK && has && value == -1);
  check(objc3_runtime_stdlib_iterator_i32_v2_release(iterator) == OBJC3_STDLIB_V2_OK);
  check(objc3_runtime_stdlib_map_i32_i32_v2_release(map) == OBJC3_STDLIB_V2_OK);

  objc3_set_i32_v2_t set = nullptr;
  check(objc3_runtime_stdlib_set_i32_v2_create(&set) == OBJC3_STDLIB_V2_OK);
  int inserted = 0;
  for (int32_t item = 0; item != capacity; ++item) {
    check(objc3_runtime_stdlib_set_i32_v2_insert(set, item, &inserted) ==
          OBJC3_STDLIB_V2_OK && inserted == 1);
  }
  check(objc3_runtime_stdlib_set_i32_v2_iterator(set, &iterator) == OBJC3_STDLIB_V2_OK);
  check(objc3_runtime_stdlib_set_i32_v2_insert(set, capacity, &inserted) ==
        OBJC3_STDLIB_V2_CAPACITY_EXCEEDED && inserted == 0);
  check(objc3_runtime_stdlib_set_i32_v2_insert(set, 0, &inserted) ==
        OBJC3_STDLIB_V2_OK && inserted == 0);
  check(objc3_runtime_stdlib_iterator_i32_v2_next(iterator, &has, &key) ==
        OBJC3_STDLIB_V2_OK && has && key == 0);
  check(objc3_runtime_stdlib_set_i32_v2_count(set, &count) ==
        OBJC3_STDLIB_V2_OK && count == capacity);
  check(objc3_runtime_stdlib_iterator_i32_v2_release(iterator) == OBJC3_STDLIB_V2_OK);
  check(objc3_runtime_stdlib_set_i32_v2_release(set) == OBJC3_STDLIB_V2_OK);
}
#endif
static void ordered_index_oracle() {
  objc3_map_i32_i32_v2_t map = nullptr;
  objc3_set_i32_v2_t set = nullptr;
  check(objc3_runtime_stdlib_map_i32_i32_v2_create(&map) == 0);
  check(objc3_runtime_stdlib_set_i32_v2_create(&set) == 0);
  std::map<int32_t, int32_t> expected;
  std::vector<int32_t> order;
  uint32_t random = 0x4f424a33;
  constexpr auto low = std::numeric_limits<int32_t>::min();
  constexpr auto high = std::numeric_limits<int32_t>::max();
  constexpr std::array prefix_keys{low, -1, 0, 1, high, 0, low, high, 0};
  for (unsigned step = 0; step != 2400; ++step) {
    random ^= random << 13; random ^= random >> 17; random ^= random << 5;
    // The prefix erases the middle, first and last slots, then reinserts the
    // middle key. The generated suffix exercises growing and changing orders.
    const auto key = step < prefix_keys.size() ? prefix_keys[step] :
        step % 97 == 0 ? low : step % 89 == 0 ? high : static_cast<int32_t>(random % 257) - 128;
    const auto operation = step < 5 || step == 8 ? 0U : step < 8 ? 2U : random & 3U;
    const auto value = static_cast<int32_t>(random & 0xffff);
    if (operation < 2) {
      const bool inserted = !expected.count(key);
      if (inserted) order.push_back(key);
      expected[key] = value;
      uint64_t count = 0;
      int set_inserted = -1;
      check(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, key, value, &count) == 0);
      check(count == expected.size());
      check(objc3_runtime_stdlib_set_i32_v2_insert(set, key, &set_inserted) == 0);
      check(set_inserted == inserted);
    } else if (operation == 2) {
      const bool erased = expected.erase(key);
      if (erased) std::erase(order, key);
      int removed = -1;
      check(objc3_runtime_stdlib_map_i32_i32_v2_remove(map, key, &removed) == 0 && removed == erased);
      check(objc3_runtime_stdlib_set_i32_v2_remove(set, key, &removed) == 0 && removed == erased);
    }
    int found = -1;
    int32_t observed = -1;
    const auto item = expected.find(key);
    const bool present = item != expected.end();
    check(objc3_runtime_stdlib_map_i32_i32_v2_get(map, key, &found, &observed) == 0);
    check(found == present && observed == (present ? item->second : 0));
    check(objc3_runtime_stdlib_map_i32_i32_v2_contains(map, key, &found) == 0 && found == present);
    check(objc3_runtime_stdlib_set_i32_v2_contains(set, key, &found) == 0 && found == present);
    uint64_t count = 0;
    check(objc3_runtime_stdlib_map_i32_i32_v2_count(map, &count) == 0 && count == expected.size());
    check(objc3_runtime_stdlib_set_i32_v2_count(set, &count) == 0 && count == expected.size());
    objc3_iterator_i32_v2_t map_it = nullptr, set_it = nullptr;
    check(objc3_runtime_stdlib_map_i32_i32_v2_iterator(map, &map_it) == 0);
    check(objc3_runtime_stdlib_set_i32_v2_iterator(set, &set_it) == 0);
    // All three no-op mutations preserve the iterators and insertion order.
    if (!order.empty()) {
      uint64_t ignored = 0;
      int inserted = -1;
      check(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, order[0], expected.at(order[0]), &ignored) == 0);
      check(objc3_runtime_stdlib_set_i32_v2_insert(set, order[0], &inserted) == 0 && inserted == 0);
    }
    int removed = -1;
    check(objc3_runtime_stdlib_map_i32_i32_v2_remove(map, 1000000, &removed) == 0 && removed == 0);
    check(objc3_runtime_stdlib_set_i32_v2_remove(set, 1000000, &removed) == 0 && removed == 0);
    for (int32_t key : order) {
      int has_value = 0;
      int32_t observed_key = 0, observed_value = 0;
      check(objc3_runtime_stdlib_map_i32_i32_v2_iterator_next(map_it, &has_value, &observed_key, &observed_value) == 0);
      check(has_value == 1 && observed_key == key && observed_value == expected.at(key));
      check(objc3_runtime_stdlib_iterator_i32_v2_next(set_it, &has_value, &observed_key) == 0);
      check(has_value == 1 && observed_key == key);
    }
    int has_value = 1;
    int32_t observed_key = -1, observed_value = -1;
    check(objc3_runtime_stdlib_map_i32_i32_v2_iterator_next(map_it, &has_value, &observed_key, &observed_value) == 0 && !has_value);
    check(objc3_runtime_stdlib_iterator_i32_v2_next(set_it, &has_value, &observed_key) == 0 && !has_value);
    uint64_t ignored = 0;
    check(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, 1000000, 42, &ignored) == 0);
    int inserted = 0;
    check(objc3_runtime_stdlib_set_i32_v2_insert(set, 1000000, &inserted) == 0 && inserted == 1);
    check(objc3_runtime_stdlib_map_i32_i32_v2_iterator_next(map_it, &has_value, &observed_key, &observed_value) == OBJC3_STDLIB_V2_MUTATED_DURING_ITERATION);
    check(objc3_runtime_stdlib_iterator_i32_v2_next(set_it, &has_value, &observed_key) == OBJC3_STDLIB_V2_MUTATED_DURING_ITERATION);
    check(objc3_runtime_stdlib_map_i32_i32_v2_remove(map, 1000000, &removed) == 0 && removed == 1);
    check(objc3_runtime_stdlib_set_i32_v2_remove(set, 1000000, &removed) == 0 && removed == 1);
    check(objc3_runtime_stdlib_iterator_i32_v2_release(map_it) == 0);
    check(objc3_runtime_stdlib_iterator_i32_v2_release(set_it) == 0);
  }
  check(objc3_runtime_stdlib_map_i32_i32_v2_release(map) == 0);
  check(objc3_runtime_stdlib_set_i32_v2_release(set) == 0);
}

using Entry = objc3_map_entry_i32_i32_v2_t;

static void bulk_arrays() {
  objc3_array_i32_v2_t array = nullptr;
  const int32_t initial[] = {1, 2, 3, 4};
  check(objc3_runtime_stdlib_array_i32_v2_create(initial, 4, &array) == 0);
  objc3_slice_i32_v2_t slice = nullptr;
  check(objc3_runtime_stdlib_array_i32_v2_slice(array, 1, 2, &slice) == 0);
  uint64_t count = 99;
  check(objc3_runtime_stdlib_array_i32_v2_replace_range(array, 1, 2, initial + 1, 2, &count) == 0 && count == 4);
  check(objc3_runtime_stdlib_array_i32_v2_replace_range(array, 1, UINT64_MAX, nullptr, 0, &count) ==
        OBJC3_STDLIB_V2_OUT_OF_BOUNDS && !count);
  check(objc3_runtime_stdlib_array_i32_v2_append_many(array, initial, UINT64_MAX, &count) ==
        OBJC3_STDLIB_V2_CAPACITY_EXCEEDED && !count);
  check(objc3_runtime_stdlib_slice_i32_v2_count(slice, &count) == 0 && count == 2);
  check(objc3_runtime_stdlib_array_i32_v2_replace_range(array, 1, 1, initial, 3, &count) == 0 && count == 6);
  check(objc3_runtime_stdlib_slice_i32_v2_count(slice, &count) == OBJC3_STDLIB_V2_MUTATED_DURING_ITERATION);
  check(objc3_runtime_stdlib_slice_i32_v2_release(slice) == 0);
  check(objc3_runtime_stdlib_array_i32_v2_replace_range(array, 2, 3, nullptr, 0, &count) == 0 && count == 3);
  check(objc3_runtime_stdlib_array_i32_v2_append_many(array, initial, 2, &count) == 0 && count == 5);
  std::array<int32_t, 5> copy{};
  check(objc3_runtime_stdlib_array_i32_v2_copy(array, nullptr, 0, &count) == 0 && count == 5);
  check(objc3_runtime_stdlib_array_i32_v2_copy(array, copy.data(), 4, &count) ==
        OBJC3_STDLIB_V2_CAPACITY_EXCEEDED && count == 5 && copy == std::array<int32_t, 5>{});
  check(objc3_runtime_stdlib_array_i32_v2_copy(array, copy.data(), 5, &count) == 0);
  check(copy == std::array<int32_t, 5>{1, 1, 4, 1, 2});
  check(objc3_runtime_stdlib_array_i32_v2_release(array) == 0);
  check(objc3_runtime_stdlib_array_i32_v2_copy(array, copy.data(), 5, &count) ==
        OBJC3_STDLIB_V2_STALE_HANDLE && !count);
}

static void concurrent_batches() {
  objc3_array_i32_v2_t array = nullptr;
  check(objc3_runtime_stdlib_array_i32_v2_create(nullptr, 0, &array) == 0);
  constexpr int workers = 4, batches = 64, width = 8, total = workers * batches;
  std::array<uint64_t, total> counts{};
  std::atomic<bool> ready{false};
  std::vector<std::thread> threads;
  for (int worker = 0; worker < workers; ++worker) {
    threads.emplace_back([&, worker] {
      while (!ready.load()) std::this_thread::yield();
      for (int n = 0; n < batches; ++n) {
        const int id = worker * batches + n;
        std::array<int32_t, width> batch;
        batch.fill(id);
        check(objc3_runtime_stdlib_array_i32_v2_append_many(array, batch.data(), width, &counts[id]) == 0);
      }
    });
  }
  std::array<int32_t, total * width> values{};
  ready = true;
  auto read = [&] {
    uint64_t count = 0;
    check(objc3_runtime_stdlib_array_i32_v2_copy(array, values.data(), values.size(), &count) == 0);
    check(count % width == 0 && count <= values.size());
    for (uint64_t i = 0; i < count; ++i) check(values[i] == values[i - i % width]);
    return count;
  };
  for (int i = 0; i < batches; ++i) read();
  for (auto &thread : threads) thread.join();
  check(read() == values.size());
  for (std::size_t i = 0; i < values.size(); i += width) {
    check(values[i] >= 0 && values[i] < total);
    check(counts[values[i]] == i + width);
  }
  check(objc3_runtime_stdlib_array_i32_v2_release(array) == 0);
}

static void bulk_maps() {
  objc3_map_i32_i32_v2_t map = nullptr;
  check(objc3_runtime_stdlib_map_i32_i32_v2_create(&map) == 0);
  const Entry initial[] = {{5, 10}, {7, 9}, {5, 12}, {-1, 50}, {9, 23}};
  uint64_t count = 0;
  check(objc3_runtime_stdlib_map_i32_i32_v2_insert_many(map, initial, 5, &count) == 0 && count == 4);
  objc3_iterator_i32_v2_t iterator = nullptr;
  check(objc3_runtime_stdlib_map_i32_i32_v2_iterator(map, &iterator) == 0);
  check(objc3_runtime_stdlib_map_i32_i32_v2_insert_many(map, initial, 5, &count) == 0);
  int has = 0;
  int32_t key = 0, value = 0;
  check(objc3_runtime_stdlib_map_i32_i32_v2_iterator_next(iterator, &has, &key, &value) == 0);
  check(has && key == 5 && value == 12);
  const int32_t keys[] = {5, 5, -1, 99};
  check(objc3_runtime_stdlib_map_i32_i32_v2_remove_many(map, keys, 4, &count) == 0 && count == 2);
  check(objc3_runtime_stdlib_map_i32_i32_v2_iterator_next(iterator, &has, &key, &value) ==
        OBJC3_STDLIB_V2_MUTATED_DURING_ITERATION);
  check(objc3_runtime_stdlib_iterator_i32_v2_release(iterator) == 0);
  Entry copy[2]{};
  check(objc3_runtime_stdlib_map_i32_i32_v2_copy(map, copy, 2, &count) == 0 && count == 2);
  check(copy[0].key == 7 && copy[1].key == 9);
  check(objc3_runtime_stdlib_map_i32_i32_v2_get(map, 9, &has, &value) == 0 && has && value == 23);
  check(objc3_runtime_stdlib_map_i32_i32_v2_release(map) == 0);
}

static void ordered_sets() {
  objc3_set_i32_v2_t a = nullptr, b = nullptr;
  check(objc3_runtime_stdlib_set_i32_v2_create(&a) == 0);
  check(objc3_runtime_stdlib_set_i32_v2_create(&b) == 0);
  const int32_t left[] = {4, 2, 4, 1, 3}, right[] = {3, 5, 2, -9};
  uint64_t count = 0;
  check(objc3_runtime_stdlib_set_i32_v2_insert_many(a, left, 5, &count) == 0 && count == 4);
  check(objc3_runtime_stdlib_set_i32_v2_insert_many(b, right, 4, &count) == 0 && count == 4);
  auto verify = [](auto op, auto first, auto second, std::vector<int32_t> expected) {
    objc3_set_i32_v2_t result = nullptr;
    check(op(first, second, &result) == 0 && result != first && result != second);
    std::vector<int32_t> copy(expected.size());
    uint64_t size = 0;
    check(objc3_runtime_stdlib_set_i32_v2_copy(result, copy.data(), copy.size(), &size) == 0);
    check(size == expected.size() && copy == expected);
    check(objc3_runtime_stdlib_set_i32_v2_release(result) == 0);
  };
  verify(objc3_runtime_stdlib_set_i32_v2_union, a, b, {4, 2, 1, 3, 5, -9});
  verify(objc3_runtime_stdlib_set_i32_v2_intersection, a, b, {2, 3});
  verify(objc3_runtime_stdlib_set_i32_v2_difference, a, b, {4, 1});
  verify(objc3_runtime_stdlib_set_i32_v2_symmetric_difference, a, b, {4, 1, 5, -9});
  verify(objc3_runtime_stdlib_set_i32_v2_intersection, a, a, {4, 2, 1, 3});
  verify(objc3_runtime_stdlib_set_i32_v2_difference, b, b, {});
  std::thread reverse([&] {
    for (int i = 0; i < 128; ++i)
      verify(objc3_runtime_stdlib_set_i32_v2_intersection, b, a, {3, 2});
  });
  for (int i = 0; i < 128; ++i)
    verify(objc3_runtime_stdlib_set_i32_v2_difference, a, b, {4, 1});
  reverse.join();
  check(objc3_runtime_stdlib_set_i32_v2_remove_many(a, right, 4, &count) == 0 && count == 2);
  verify(objc3_runtime_stdlib_set_i32_v2_union, a, a, {4, 1});
  check(objc3_runtime_stdlib_set_i32_v2_release(a) == 0);
  check(objc3_runtime_stdlib_set_i32_v2_release(b) == 0);
}

#ifdef OBJC3_RUNTIME_I32_INDEX_TESTING
static void bulk_rollback() {
  for (long failure = 0; failure < 64; ++failure) {
    objc3_map_i32_i32_v2_t map = nullptr;
    check(objc3_runtime_stdlib_map_i32_i32_v2_create(&map) == 0);
    check(objc3_runtime_stdlib_map_i32_i32_v2_insert(map, 5, 10) == 0);
    objc3_iterator_i32_v2_t iterator = nullptr;
    check(objc3_runtime_stdlib_map_i32_i32_v2_iterator(map, &iterator) == 0);
    const Entry batch[] = {{5, 12}, {7, 10}, {9, 11}, {7, 14}};
    uint64_t count = 99;
    fail_allocation_after = failure;
    const auto status = objc3_runtime_stdlib_map_i32_i32_v2_insert_many(map, batch, 4, &count);
    fail_allocation_after = -1;
    if (status) {
      check(status == OBJC3_STDLIB_V2_OUT_OF_MEMORY && count == 0);
      int has = 0;
      int32_t key = 0, value = 0;
      check(objc3_runtime_stdlib_map_i32_i32_v2_iterator_next(iterator, &has, &key, &value) == 0);
      check(has && key == 5 && value == 10);
      check(objc3_runtime_stdlib_map_i32_i32_v2_contains(map, 7, &has) == 0 && !has);
      check(objc3_runtime_stdlib_map_i32_i32_v2_count(map, &count) == 0 && count == 1);
    }
    check(objc3_runtime_stdlib_iterator_i32_v2_release(iterator) == 0);
    check(objc3_runtime_stdlib_map_i32_i32_v2_release(map) == 0);
    if (!status) { check(failure > 0 && count == 3); return; }
  }
  check(false);
}
#endif

int main() {
  bulk_arrays();
  concurrent_batches();
  bulk_maps();
  ordered_sets();
  ordered_index_oracle();
#ifdef OBJC3_RUNTIME_I32_INDEX_TESTING
  bulk_rollback();
  index_allocation_rollback();
  indexed_work();
  index_capacity();
#endif
  objc3_map_i32_i32_v2_t map = nullptr;
  check(objc3_runtime_stdlib_map_i32_i32_v2_create(&map) == OBJC3_STDLIB_V2_OK);
  constexpr unsigned workers = 4, per_worker = 64;
  std::array<uint64_t, workers * per_worker> counts{};
  std::vector<std::thread> threads;
  for (unsigned worker = 0; worker != workers; ++worker) {
    threads.emplace_back([&, worker] {
      for (unsigned item = 0; item != per_worker; ++item) {
        const unsigned key = worker * per_worker + item;
        check(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(
                   map, static_cast<int32_t>(key), 42, &counts[key]) ==
               OBJC3_STDLIB_V2_OK);
      }
    });
  }
  for (auto &thread : threads) thread.join();
  // Each insertion's result must belong to its own locked mutation. Separate
  // insert/count operations can duplicate or omit counts under this schedule.
  std::sort(counts.begin(), counts.end());
  for (unsigned index = 0; index != counts.size(); ++index)
    check(counts[index] == index + 1);
  uint64_t count = 0;
  check(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, 0, 43, &count) == 0);
  check(count == counts.size());
  check(objc3_runtime_stdlib_map_i32_i32_v2_release(map) == 0);
  count = 99;
  check(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, 0, 44, &count) ==
         OBJC3_STDLIB_V2_STALE_HANDLE);
  check(count == 0);
}
