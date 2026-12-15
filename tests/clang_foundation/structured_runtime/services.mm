// Exercise public service entry points against the owned, instrumented archive.
#include "generic_associative_service.h"
#include "objc3_collections.h"
#include "objc3_keypath.h"
#include "objc3_text.h"

#include <atomic>
#include <barrier>
#include <cassert>
#include <cstdio>
#include <cstring>
#include <memory>
#include <thread>

extern "C" id (*objc_msg_lookup(id, SEL))(id, SEL, ...);
extern "C" Class objc_getClass(const char *);
extern "C" id class_createInstance(Class, size_t);
extern "C" id object_dispose(id);
extern "C" void objc_release(id);

static bool received_path;
static unsigned destroyed_objects;

__attribute__((objc_root_class))
@interface NSString { Class isa; }
+ (id)stringWithUTF8String:(const char *)bytes;
@end

@implementation NSString
+ (id)stringWithUTF8String:(const char *)bytes {
  received_path = std::strcmp(bytes, "title") == 0;
  return (id)self;
}
@end

__attribute__((objc_root_class))
@interface ObjC3ServiceObject { Class isa; }
+ (instancetype)new;
- (void)dealloc;
@end

@implementation ObjC3ServiceObject
+ (instancetype)new { return class_createInstance(self, 0); }
- (void)dealloc { ++destroyed_objects; object_dispose(self); }
@end

// Each service route runs in a fresh process. Do not send a message to
// these classes before the workers race their first lookup.
static std::atomic<unsigned> initialization_order{0};

__attribute__((objc_root_class))
@interface PublicationParent
+ (int)publicationValue;
@end
@implementation PublicationParent
+ (void)initialize {
  assert(self == objc_getClass("PublicationParent"));
  assert(initialization_order.fetch_add(1, std::memory_order_relaxed) == 0);
}
+ (int)publicationValue { return 40; }
@end

@interface PublicationChild : PublicationParent
@end
@implementation PublicationChild
+ (void)initialize {
  assert(self == objc_getClass("PublicationChild"));
  assert(initialization_order.fetch_add(1, std::memory_order_relaxed) == 1);
}
+ (int)publicationValue {
  assert(initialization_order.load(std::memory_order_relaxed) == 2);
  return [super publicationValue] + 2;
}
@end

__attribute__((objc_root_class))
@interface PublicationPlain
+ (int)publicationValue;
@end
@implementation PublicationPlain
+ (int)publicationValue { return 7; }
@end

namespace {
void concurrent_initialization() {
  constexpr unsigned workers = 8;
  std::barrier start(workers);
  std::thread threads[workers];
  const SEL selector = @selector(publicationValue);
  const Class child = objc_getClass("PublicationChild");
  const Class plain = objc_getClass("PublicationPlain");
  assert(child && plain && initialization_order.load() == 0);
  for (unsigned index = 0; index < workers; ++index) {
    threads[index] = std::thread([&, index] {
      for (Class receiver : {child, plain}) {
        start.arrive_and_wait();
        for (unsigned pass = 0; pass < 64; ++pass) {
          int value;
          if ((index + pass) % 2) {
            auto send = reinterpret_cast<int (*)(id, SEL)>(objc_msg_lookup(receiver, selector));
            value = send(receiver, selector);
          } else {
            value = [receiver publicationValue];
          }
          assert(value == (receiver == child ? 42 : 7));
        }
      }
    });
  }
  for (auto &thread : threads) thread.join();
  assert(initialization_order.load() == 2);
}

void text() {
  const char sample[] = {'a', static_cast<char>(0xc3), static_cast<char>(0xa9)};
  objc3_text_v2_t value = nullptr, slice = nullptr;
  uint64_t count = 0;
  uint8_t byte = 0;
  assert(objc3_runtime_stdlib_text_v2_create_utf8_checked(sample, sizeof(sample), &value) == OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_v2_scalar_count_checked(value, &count) == OBJC3_STDLIB_V2_OK && count == 2);
  assert(objc3_runtime_stdlib_text_v2_slice_scalars(value, 1, 1, &slice) == OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_v2_byte_count_checked(slice, &count) == OBJC3_STDLIB_V2_OK && count == 2);
  assert(objc3_runtime_stdlib_text_v2_byte_at_checked(slice, 1, &byte) == OBJC3_STDLIB_V2_OK && byte == 0xa9);
  assert(objc3_runtime_stdlib_text_v2_byte_at_checked(slice, 2, &byte) == OBJC3_STDLIB_V2_OUT_OF_BOUNDS);
  assert(objc3_runtime_stdlib_text_v2_release_checked(slice) == OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_text_v2_release_checked(value) == OBJC3_STDLIB_V2_OK);
}

objc3_service_status copy_int(void *dst, const void *src) {
  std::memcpy(dst, src, sizeof(int32_t));
  return OBJC3_SERVICE_OK;
}

objc3_service_status move_int(void *dst, void *src) { return copy_int(dst, src); }
void destroy_int(void *) {}

objc3_service_status hash_int(const void *key, uint64_t *hash) {
  *hash = static_cast<uint32_t>(*static_cast<const int32_t *>(key));
  return OBJC3_SERVICE_OK;
}

objc3_service_status equal_int(const void *left, const void *right, int *equal) {
  *equal = *static_cast<const int32_t *>(left) == *static_cast<const int32_t *>(right);
  return OBJC3_SERVICE_OK;
}

void collections() {
  int found = 0;
  int32_t observed = 0;
  const int32_t key = 7, original = 12, replacement = 19, missing = 23;
  uint64_t count = 0;
  objc3_map_i32_i32_v2_t map = nullptr;
  assert(objc3_runtime_stdlib_map_i32_i32_v2_create(&map) == OBJC3_STDLIB_V2_OK);
  assert(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, key, original, &count) == OBJC3_STDLIB_V2_OK && count == 1);
  assert(objc3_runtime_stdlib_map_i32_i32_v2_insert_count(map, key, replacement, &count) == OBJC3_STDLIB_V2_OK && count == 1);
  assert(objc3_runtime_stdlib_map_i32_i32_v2_get(map, key, &found, &observed) == OBJC3_STDLIB_V2_OK && found && observed == replacement);
  assert(objc3_runtime_stdlib_map_i32_i32_v2_release(map) == OBJC3_STDLIB_V2_OK);

  const objc3_value_ops ops{sizeof(ops), OBJC3_VALUE_OPS_VERSION, sizeof(int32_t),
                           alignof(int32_t), copy_int, move_int, destroy_int};
  objc3_generic_array_t array = nullptr;
  objc3_generic_view_t view = nullptr;
  assert(objc3_generic_array_create(&ops, &original, 1, &array) == OBJC3_GENERIC_COLLECTION_OK);
  assert(objc3_generic_array_slice(array, 0, 1, &view) == OBJC3_GENERIC_COLLECTION_OK);
  assert(objc3_generic_view_get(view, 0, &observed) == OBJC3_GENERIC_COLLECTION_OK && observed == original);
  ops.destroy(&observed);
  assert(objc3_generic_array_set(array, 0, &replacement) == OBJC3_GENERIC_COLLECTION_OK);
  assert(objc3_generic_view_get(view, 0, &observed) == OBJC3_GENERIC_COLLECTION_MUTATED_DURING_ITERATION);
  assert(objc3_generic_array_get(array, 0, &observed) == OBJC3_GENERIC_COLLECTION_OK && observed == replacement);
  ops.destroy(&observed);
  assert(objc3_generic_view_release(view) == OBJC3_GENERIC_COLLECTION_OK);
  assert(objc3_generic_array_release(array) == OBJC3_GENERIC_COLLECTION_OK);

  const objc3_generic_map_descriptor descriptor{sizeof(descriptor), OBJC3_GENERIC_ASSOCIATIVE_DESCRIPTOR_VERSION,
                                               ops, ops, hash_int, equal_int};
  objc3_generic_map_t generic = nullptr;
  int inserted = 0;
  assert(objc3_generic_map_create_empty(&descriptor, &generic) == OBJC3_GENERIC_COLLECTION_OK);
  assert(objc3_generic_map_insert(generic, &key, &original, &inserted) == OBJC3_GENERIC_COLLECTION_OK && inserted);
  assert(objc3_generic_map_insert(generic, &key, &replacement, &inserted) == OBJC3_GENERIC_COLLECTION_OK && !inserted);
  assert(objc3_generic_map_lookup(generic, &key, &found, &observed) == OBJC3_GENERIC_COLLECTION_OK && found && observed == replacement);
  ops.destroy(&observed);
  assert(objc3_generic_map_lookup(generic, &missing, &found, &observed) == OBJC3_GENERIC_COLLECTION_OK && !found);
  assert(objc3_generic_map_release(generic) == OBJC3_GENERIC_COLLECTION_OK);
}

void keypath() {
  const objc3_keypath_component_v2 component{
      "ObjC3ServiceObject *", "ObjC3ServiceObject", "title", "NSString *", "title", "",
      OBJC3_KEYPATH_COMPONENT_READONLY | OBJC3_KEYPATH_COMPONENT_RETAINABLE, 0};
  const objc3_keypath_descriptor_v2 descriptor{
      OBJC3_KEYPATH_ABI_VERSION, OBJC3_KEYPATH_KVC_COMPATIBLE, 1,
      "ObjC3ServiceObject *", "NSString *", "title", &component};
  const objc3_keypath_component_v2 *selected = nullptr;
  assert(objc3_keypath_validate_v2(&descriptor) == OBJC3_KEYPATH_OK);
  assert(objc3_keypath_component_v2_at(&descriptor, 0, &selected) == OBJC3_KEYPATH_OK && selected == &component);
  assert(objc3_keypath_component_v2_at(&descriptor, 1, &selected) == OBJC3_KEYPATH_OUT_OF_BOUNDS && !selected);
  assert(objc3_keypath_kvc_string(&descriptor) == (id)objc_getClass("NSString") && received_path);
  auto non_kvc = descriptor;
  non_kvc.flags = 0;
  assert(objc3_keypath_validate_v2(&non_kvc) == OBJC3_KEYPATH_OK);
  assert(!objc3_keypath_kvc_string(&non_kvc));
}

void native_ownership() {
  objc3_executor_t *executor = nullptr;
  objc3_actor_t *actor = nullptr;
  assert(objc3_executor_create(1, &executor) == OBJC3_SERVICE_OK);
  @autoreleasepool {
    ObjC3ServiceObject *instance = [ObjC3ServiceObject new];
    assert(instance);
    void *borrowed = (void *)instance;
    void *owned = nullptr;
    auto *object_ops = objc3_async_reference_ops(OBJC3_ASYNC_OBJECT);
    assert(object_ops && object_ops->copy_init(&owned, &borrowed) == OBJC3_SERVICE_OK && owned == borrowed);
    objc_release(instance);
    assert(destroyed_objects == 0);
    objc3_actor_t *same = nullptr;
    assert(objc3_actor_get_or_create_for_object(owned, executor, &actor) == OBJC3_SERVICE_OK && actor);
    assert(objc3_actor_get_or_create_for_object(owned, executor, &same) == OBJC3_SERVICE_OK && same == actor);
    objc3_actor_release(same);
    object_ops->destroy(&owned);
  }
  assert(destroyed_objects == 1);
  assert(objc3_actor_join(actor) == OBJC3_SERVICE_OK);
  objc3_actor_release(actor);
  objc3_executor_release(executor);

  auto *block_ops = objc3_async_reference_ops(OBJC3_ASYNC_BLOCK);
  assert(block_ops);
  void *retained_block = nullptr;
  std::weak_ptr<int> capture;
  {
    auto value = std::make_shared<int>(42);
    capture = value;
    int (^block)() = ^{ return *value; };
    void *block_view = (void *)block;
    assert(block_ops->copy_init(&retained_block, &block_view) == OBJC3_SERVICE_OK && retained_block);
  }
  assert(!capture.expired() && ((int (^)())retained_block)() == 42);
  block_ops->destroy(&retained_block);
  assert(capture.expired());
}

constexpr struct {
  const char *name;
  void (*run)();
} routes[] = {{"text", text}, {"collections", collections}, {"keypath-kvc", keypath}, {"native-ownership", native_ownership},
              {"concurrent-initialization", concurrent_initialization}};
} // namespace

int main(int argc, const char *argv[]) {
  if (argc != 2) return 2;
  for (const auto &route : routes) {
    if (std::strcmp(route.name, argv[1]) == 0) {
      @autoreleasepool { route.run(); }
      std::printf("%s: PASS\n", route.name);
      return 0;
    }
  }
  return 2;
}
