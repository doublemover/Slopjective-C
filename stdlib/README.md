# Objective-C 3.0 standard library

The native Linux library uses Clang header modules. Compile in Objective-C 3.0
mode with `-fobjc-version=3 -fobjc-runtime=gnustep-2.2 -fblocks -fmodules`, add the
SDK's `include` directory, and import the canonical module you need.
Use `-std=c17` for Objective-C and `-std=c++20` for Objective-C++. The C++
module includes the coroutine headers even when importing only collections.

```objective-c
@import objc3.text;
@import objc3.errors;

int example(Optional(int) value) {
  Result(int, int) result = okOr(value, ^int { return 7; });
  return isOk(result);
}
```

Link runtime calls with `libobjc3_runtime_services.a`, the C++ standard library,
threads and the SDK's GNUstep runtime. The SDK contains the module map, public
headers, module inventory and a separately compiled runnable qualification.

[The inventory](module_inventory.json) records each canonical capability,
version, implemented surface and remaining obligations against the
[standard-library contract](../spec/STANDARD_LIBRARY_CONTRACT.md). Module version
2 is a hard cutover from the removed `module`/`fn` frontend. Those source files,
fake integer helpers and package metadata are no longer library inputs.

`objc3.core`, `objc3.errors`, `objc3.text`, `objc3.collections` and
`objc3.concurrency` are native imports. The development `objc3.system` module is
available under `-fobjc3-profile=strict-system` and supplies Linux resource
helpers. The partial native `objc3.keypath` module supplies typed paths and
immutable metadata; its development version is 2.14.0. Module presence does not claim a
complete Core or Strict profile.

Concrete and generic collections use opaque runtime identities, explicit
ownership and status-returning mutation and iteration. Public declarations live
in `native/objc3c/src/runtime/public`. Module headers live in `stdlib/include/objc3`.

## Collection batches and snapshots

The development version of `objc3.collections` is 2.1.0. Integer arrays,
maps and sets support ordered bulk reads. Pass a null buffer and zero
capacity to the corresponding `_copy` operation to query the current count.
The collection can grow before the next call. If the buffer is too small,
the operation reports the required size and leaves the buffer untouched.

The following example replaces one element with two and returns the final
element count from the same locked edit.

```objective-c
@import objc3.collections;

int split_item(objc3_array_i32_v2_t array, uint64_t index, uint64_t *size) {
  const int32_t items[] = {10, 20};
  return objc3_runtime_stdlib_array_i32_v2_replace_range(
      array, index, 1, items, 2, size);
}
```

Pass zero for the removal count to insert, or a null source and zero
input count to erase. Use `objc3_runtime_stdlib_array_i32_v2_append_many`
to append at the current end even when other threads are writing.

Map and set `_insert_many` and `_remove_many` operations commit a batch
together. Map entries use `objc3_map_entry_i32_i32_v2_t`. A repeated key
keeps its first position and takes its last value. Removals ignore missing
keys and preserve the order of survivors. Integer collections accept up to
1,048,576 elements per batch and per collection. Failed mutations and
batches with unchanged final contents preserve existing iterators.

The four set operations return new handles. Union and symmetric difference
append right-only elements after the surviving left elements. Intersection
and difference keep left-hand order. Release each result with
`objc3_runtime_stdlib_set_i32_v2_release`.

### Text keys and values

Import `objc3.text` and `objc3.collections` to store text handles in generic
collections. Use `objc3_generic_text_value_ops()` for arrays,
`objc3_generic_text_set_descriptor()` for sets and
`objc3_generic_text_map_descriptor()` for text-to-text maps. These descriptors
belong to the runtime. Each stored copy retains its handle. A successful
lookup produces another owned handle that the caller must release.

```c
int make_dictionary(objc3_text_v2_t key, objc3_text_v2_t value,
                    objc3_generic_map_t *out) {
  return objc3_generic_map_create(objc3_generic_text_map_descriptor(),
                                  &key, &value, 1, out);
}
```

A separately constructed key with identical UTF-8 bytes finds the same entry.
Embedded NULs participate in comparison. Precomposed and decomposed spellings
remain distinct. `objc3_runtime_stdlib_text_v2_compare` returns the ordering
through its last argument as −1, 0 or 1 in Unicode scalar order. The hash
callback is for in-memory lookup. Persist the text itself as the key.

### Generic maps and sets

Use `objc3_generic_map_snapshot` or `objc3_generic_set_snapshot` for an
independently editable copy. Both share storage in constant time and require
copyable descriptors. Release each handle separately. A retained handle
continues to observe edits to the original.

The generic `_insert_many` and `_remove_many` functions borrow contiguous
spans with the same strides as creation. They report the number of distinct
keys added or removed. Map replacements count as edits even when the key
count stays constant. Empty batches, missing removals and duplicate-only set
insertions preserve iterators. Edits rebuild the ordered list of
owners once and share unchanged payloads. Replacing one value copies just
that value. Removal copies no payloads. Both still cost linear time. Hash, equality and copy failures
discard the candidate. A competing commit during preparation prevents
publication and returns `OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION`.

Use `objc3_generic_map_merge` to combine two maps into a new one. A shared
key keeps its left position and takes the right value. The generic set
functions `objc3_generic_set_union`, `objc3_generic_set_intersection`,
`objc3_generic_set_difference` and `objc3_generic_set_symmetric_difference`
use the same ordering as integer sets. Both inputs must have matching layouts
and callback functions. Each operation reads both versions together and
shares payloads with the result. Release all three handles independently.
Built-in text, signed 32-bit and signed 64-bit keys use a hash index.
Snapshots share the index. Edits rebuild it alongside the ordered entries.
Custom key operations still check equality across hashes to catch inconsistent
descriptors. This can require comparing every left key with every right key.
Equality callbacks run outside collection locks.

To store 64-bit counts under text keys, copy the map descriptor by value.
The key operations remain unchanged, so lookup still uses the index.

```c
objc3_generic_map_descriptor counts = *objc3_generic_text_map_descriptor();
counts.value_ops = *objc3_generic_i64_value_ops();
```

Use `objc3_generic_i32_map_descriptor()` or `objc3_generic_i64_map_descriptor()`
for integer maps and the corresponding `_set_descriptor()` functions for sets.
Their defaults use the same integer width for keys and values.

### Reading several keys at once

`objc3_generic_map_lookup_many` takes a contiguous key span and returns an
owned generic array of values in query order, including duplicates. If any
key is absent, the call returns `OBJC3_GENERIC_COLLECTION_NOT_FOUND` and
leaves the output handle null. An empty query returns an empty array.

For membership alone, pass a byte buffer with room for one byte per query to
`objc3_generic_map_contains_many` or `objc3_generic_set_contains_many`.
A present key writes 1 and an absent key writes 0. On failure, the entire
buffer stays unchanged.

`objc3_generic_map_keys`, `objc3_generic_map_values` and
`objc3_generic_set_elements` copy entries in iteration order. Each call
pins one version even if a callback edits the source. Use
`objc3_generic_map_entries` to read matching keys and values together.
Both arrays come from the same version and remain valid after the map is
released. Release each with `objc3_generic_array_release`.

### Building collections from arrays

`objc3_generic_map_from_arrays` pairs keys and values by position. The arrays
must have equal lengths and their element descriptors must match the map.
Repeated keys keep their first position and take the last value.
`objc3_generic_set_from_array` keeps the first occurrence of each element.
For counts, pass a set descriptor and the input array to
`objc3_generic_array_frequencies`. The resulting map stores signed 64-bit
counts in first-seen key order.

The [frequency example](../tests/clang_foundation/stdlib/frequencies.objc3)
imports only `objc3.collections`. It sorts counts in descending order and
uses the resulting indices to print labels, preserving input order for ties.
Build it with a development SDK containing collections 2.1.0.

```sh
"$OBJC3C_SDK_ROOT/bin/objc3c" \
  "$OBJC3C_SDK_ROOT/share/objc3c/examples/stdlib/frequencies.objc3" \
  -fmodules -fmodules-cache-path=./modules -O2 -Wall -Wextra -Werror \
  "$OBJC3C_SDK_ROOT/lib/libobjc3_runtime_services.a" -lstdc++ -pthread -o frequencies
./frequencies café 茶 café '🍐' 茶 café
```

Each output line contains a count, a tab and the original label. The example
prints three occurrences of café, two of 茶 and one of 🍐.

### Generic array ownership

`objc3_generic_array_snapshot` creates an independently mutable array with
the same contents. It shares immutable storage without copying payloads.
Use `objc3_generic_array_retain` when both callers should observe the same
mutations. Both operations create a release obligation.

Use `objc3_generic_array_snapshot_range` for a subarray that survives edits
to its source. A view from `objc3_generic_array_slice` instead becomes stale
after an edit. `objc3_generic_array_concat` returns a new array, while
`objc3_generic_array_append_array` extends the destination in place.

To splice arrays, call `objc3_generic_array_replace_from(destination, start,
removed, source, offset, count)`. All indices count elements. The operation
reads both inputs together before editing, so a source range can overlap
the destination in the same array. Both descriptors must agree on layout
and callbacks. Aligned full chunks share ownership even across arrays.
A partial chunk is copied so that a small snapshot need not retain elements
outside its range.

`objc3_generic_array_replace_range` and `objc3_generic_array_append_many`
borrow input storage with the descriptor stride used by array creation.
Whole unchanged 32-element chunks can be shared. A shift by a nonmultiple
of 32 can require copying the entire suffix. Snapshot and nonempty range
edits require a copyable descriptor. A failed copy destroys initialized
temporary values. If a callback commits a competing edit, that edit survives
and the outer call reports `OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION`.
A successful nonempty edit invalidates the original handle's views and
iterators. An independent snapshot keeps its own generation.

### Using Blocks with integer arrays

Import `objc3.collections` with Blocks enabled. The `objc3_array_i32_*` and
`objc3_array_i64_*` Block helpers below operate on generic arrays created
with the matching built-in integer descriptor. Each call checks the element
type before invoking the Block. The Block receives a value and its zero-based
index and can capture local variables.

```objective-c
@import objc3.collections;

objc3_generic_collection_status scores_at_least(
    objc3_generic_array_t scores, int32_t minimum, objc3_generic_array_t *out) {
  return objc3_array_i32_filter(scores, ^int(int32_t score, uint64_t index) {
    (void)index;
    return score >= minimum;
  }, out);
}
```

- `filter` keeps matching values in order. `map` transforms each value.
  Both return a new array that the caller releases.
- `any`, `all` and `first_index` stop as soon as the answer is known.
  A missing first match returns `OBJC3_GENERIC_COLLECTION_NOT_FOUND` and
  writes `UINT64_MAX`. For empty input, `any` is false and `all` is true.
- `count_if` counts matches. `reduce` passes the accumulator, element and
  index to a Block in order. An empty array returns the initial accumulator.

For other payloads, use the `objc3_generic_array_*` callbacks. Each operation
reads one version even if a callback edits the original. A generic map can
change the element type. Its transform initializes one owned output slot
on success and leaves the slot uninitialized on failure. The runtime destroys
all earlier outputs if a later transform fails. Use `objc3_generic_array_for_each`
for a synchronous visitor with caller-owned state. Side effects of earlier
visits remain visible if a visitor returns an error.

### Sorting and searching arrays

Use `objc3_generic_array_sort` to reorder a copyable array in place or
`objc3_generic_array_sorted` to return a separately owned array. Equal
elements keep their original order. An already ordered input preserves
its views and needs no scratch storage. Sorting compares indices first,
then reuses complete aligned chunks and copies remaining elements once.
A failed comparison or copy leaves the original order intact.

For ascending order, use `objc3_generic_i32_compare`,
`objc3_generic_i64_compare` or `objc3_generic_text_compare` with the
matching element type. A custom comparator receives two borrowed elements,
a context pointer and an output pointer. Write a negative, zero or positive
integer for less than, equal or greater than and return `OBJC3_SERVICE_OK`.
Use one consistent ordering throughout each operation.

To reorder labels alongside scores, call `objc3_generic_array_sorted_indices`
on the scores, then pass those indices to `objc3_generic_array_gather` on
each array. Index zero in the output names the original position of the
first sorted score. Gather also supports subsets and repeated positions.
Keep the arrays stable between calls or use private snapshots.

On an array already sorted with the same comparator,
`objc3_generic_array_equal_range` uses two binary searches to return the
first matching position and the number of matches. A missing key returns
its insertion position and zero matches.

## Unicode text ranges

The development `objc3.text` module is version 2.1.0. It indexes immutable UTF-8
by Unicode scalar. Embedded NUL is data. A grapheme such as a letter followed
by a combining accent can span multiple scalars. `objc3_text_prefix`,
`objc3_text_suffix`, `objc3_text_drop_first` and `objc3_text_drop_last` clamp
the requested count. Release each successful snapshot with
`objc3_runtime_stdlib_text_v2_release_checked`.

Use `objc3_runtime_stdlib_text_v2_with_utf8` for immediate access to a
whole string or `objc3_runtime_stdlib_text_v2_with_scalars_utf8` for a range.
The callback receives a pointer, a byte count and your context. It runs once
for a valid range, including an empty one. The runtime returns its status
unchanged. Use the byte count even when writing to a C stream. The buffer
can contain NUL and has no guaranteed terminator. The bytes stay valid until
the callback returns, even if it releases the text. Copy any bytes you need
afterward.

For example, copy a single scalar into a four-byte buffer. The returned byte
count includes all bytes of the scalar. The function adds no terminator.

```objective-c
@import objc3.text;

int copy_scalar(objc3_text_v2_t text, uint64_t index,
                char bytes[4], uint64_t *length) {
  return objc3_runtime_stdlib_text_v2_copy_scalars_utf8(
      text, index, 1, bytes, 4, length);
}
```

For longer ranges, pass a null destination and zero capacity to query the
required size. An undersized buffer remains untouched. Use
`objc3_runtime_stdlib_text_v2_scalar_at_checked` for a code point,
`objc3_runtime_stdlib_text_v2_scalar_range_bytes` for a byte span, and
`objc3_runtime_stdlib_text_v2_scalar_index_at_byte` for the reverse lookup.
The end offset is valid. An offset inside a scalar returns
`OBJC3_STDLIB_V2_INVALID_ARGUMENT`.

`objc3_runtime_stdlib_text_v2_replace_scalars` returns an independent snapshot.
An empty range inserts text and an empty replacement deletes the range.
`objc3_runtime_stdlib_text_builder_v2_append_scalars` appends directly from
a source range. Both operations require an in-bounds range, including for
empty slices, and reuse validated scalar boundaries.

Use `objc3_runtime_stdlib_text_v2_count_matches` and
`objc3_runtime_stdlib_text_v2_replace_all` for exact, nonoverlapping matches.
Both take a nonempty text handle as the needle. Matching proceeds from left
to right without normalization or case folding. Replacing `aa` in `aaaaa`
with `b` produces `bba`. An empty replacement removes every match.
Replacement text is never searched again. The result is an owned snapshot,
including when there are no matches. Long needles use a prefix table to
bound search time to the combined input and needle lengths.

### Splitting and joining records

Use `objc3_runtime_stdlib_text_v2_match_ranges` for matching spans or
`objc3_runtime_stdlib_text_v2_split_ranges` for the fields between them.
A delimiter must be nonempty. Both functions count Unicode scalars and
return coordinates into the original text. Keep that text alive while
using the ranges. No field handles need releasing.

Pass a null range buffer and zero capacity to get the number of ranges.
A short buffer stays untouched and returns the required count. Leading,
adjacent and trailing delimiters produce empty fields. Empty input produces
one empty field. `objc3_runtime_stdlib_text_v2_line_ranges` treats CRLF as
one break and recognizes CR, LF, NEL, line separator and paragraph separator.

`objc3_runtime_stdlib_text_v2_join_ranges` copies selected fields into a new
owned text, inserting a separator between fields. Reorder or repeat ranges
to project records. Joining line ranges with LF normalizes line endings and
preserves a final newline. The result must fit in 1 MiB.

## Optional and error operations

`okOr(value, factory)` and `orThrow(value, factory)` infer the Optional payload,
evaluate the input once, and evaluate the factory expression only for None.
`orThrow` is a throwing Block call: use `tryValue`, `tryOptional` or `tryForce` as
for any checked throwing call. The factory returns `id<Error>` for `orThrow`;
`okOr` preserves the factory's concrete error type and lowers directly through
native matching, so a success path does not copy an inactive C++ callable.
`orThrow` supports payloads admitted by the compiler's Block call ABI; unsupported
types are diagnosed.

Strict profiles also check that error-factory results statically conform to
`Error`, including inherited protocols, class adoption and categories. Native
checking preserves the factory expression and its value/ownership recipe; it
introduces no runtime wrapper. Compatibility helpers retain their concrete error
types without claiming the constrained Core library contract.

The development headers also provide `resultFromStatus(status, successValue,
makeError)` for zero-success status APIs. The status runs once; the success
expression runs only for zero, and the error factory is constructed/called only
for nonzero with the original status. `statusOrThrow(status, makeError)` bridges
void-success operations to checked `id<Error>` propagation. `resultFromErrorOut(success, successValue, errorValue, makeError)` bridges
BOOL/error-out APIs: it runs the operation before capturing outputs, ignores
error storage on success, and lets the domain factory normalize even a missing
error on failure. It accepts NSError-style object slots without requiring a
Foundation dependency in the library. Domain-specific factories retain the API's error meaning. The native adapter controls cover positive and negative strict-profile factory
checking. Consult the inventory and matching SDK receipt for delivery status.

The concurrency module exposes the shared task/frame, group, cancellation,
executor and serial actor ABI. Include `<objc3c/runtime/objc3_task.hpp>` explicitly
for the C++ coroutine adapter. The development compiler accepts contextual public `async`/`await` spellings,
backed by the shared frame ABI. Public async/actor feature predicates remain
reserved until the complete language, interop and delivery contracts pass.

The development `objc3.system` header exposes `objc3_file_descriptor` and
`objc3_heap_buffer` with native cleanup, family and sentinel contracts. Descriptor
helpers adopt raw ownership explicitly, duplicate a borrowed descriptor into a
new owner, and close once with POSIX status/errno behavior. Close is not retried
after EINTR and is not declared nonthrowing because it is a cancellation point.
Heap-buffer helpers allocate, adopt and free ordinary libc storage. Adoption is
explicitly unsafe: the caller promises ownership and the correct deallocator.

```objective-c
@import objc3.system;

void allocate(void) {
  @resource(objc3_heap_buffer_free, invalid: (void *)0)
  objc3_heap_buffer buffer = objc3_heap_buffer_allocate(64);
  if (buffer == (void *)0) return;
  /* Use buffer. Scope exit frees it. */
}
```

The headers have focused native source/PCH, publication and runtime controls;
their existence does not establish complete profile or current-archive acceptance.
The installed gate is wired for C17/C++20/C++23, ARC/MRC, O0/O2, profile rejection
and ownership diagnostics. The compiler source now also implements native
`withLifetime(owner) { ... }` and `keepAlive(owner);` with strong precise owners
under ARC and MRC. These statements need no library import; `objc3.system`
imports retain their Strict System gate. Borrowed-pointer contracts and escape
checking are authored in the native compiler; remaining alias/diagnostic boundaries
and complete Strict System conformance remain outstanding. Source 2.263 / System 2.189 was an earlier development checkpoint. SDK 2.62 /
extension ABI 21 remains the last accepted archive; extension ABI 24 source
changes still require one fresh matching SDK campaign.

Run the installed integration gate with:

```sh
python3 -B SDK/share/objc3c/source-build/qualify_stdlib.py \
  --sdk-root SDK --output-dir out/native-validation/stdlib
```

Builds and tests use disposable directories under `TMPDIR`; receipts and logs
remain in the requested output directory.

The development `objc3.keypath` 2.12 module exposes native typed property literals,
get/set applications, readonly conversion and immutable metadata. Implemented
lanes include record-field writeback, dependent root/application/pack forms,
nullable traversal/writeback, native nontrivial records and explicitly owned C++
resource/union values. Copy, setter and nullable-chain failures retain native
cleanup contracts. Broader effect/isolation forms, extracted borrowed/raw-resource
lifetimes and implicit union active-arm cleanup remain in the inventory.

Structured runtime development includes parent cancellation propagation,
canonical main/global destinations and retained named executor lookup. The global
destination has four workers; explicitly created executors retain their serial
contract. Concrete task/group APIs, native ownership/cancellation lanes and
source-free callable graphs have focused controls. Complete profile and matching
SDK acceptance remain separate gates.

The [Linux roadmap](../docs/roadmap/linux_forward_development.md) links each source
milestone, its executable controls and its remaining boundaries. Development
module versions and historical receipts must not be treated as archive promotion.
