#ifdef __cplusplus
@protocol Error @end
#endif
@import objc3.keypath;
#include <objc/runtime.h>
#include <objc/objc-arc.h>
typedef struct PackagePathPair { long first, second; } PackagePathPair;
typedef struct PackagePathBits { unsigned value:3; signed small:5; unsigned sibling:7; } PackagePathBits;
__attribute__((objc_root_class))
@interface PackagePathRoot { Class isa; int _count; PackagePathPair _pair; PackagePathBits _bits; PackagePathRoot *_next, *_value; }
+ (instancetype)new;
@property(nonatomic) int count;
@property(nonatomic, strong) PackagePathRoot * _Nullable next;
@property(nonatomic, strong) PackagePathRoot * _Nullable value;
@property(nonatomic, readonly) int identity;
@property(nonatomic) PackagePathPair pair;
@property(nonatomic) PackagePathBits bits;
- (void)dealloc;
@end
static unsigned live_roots;
unsigned package_live_roots(void) { return live_roots; }
@implementation PackagePathRoot
@synthesize count = _count, pair = _pair, bits = _bits, next = _next, value = _value;
+ (instancetype)new {
  PackagePathRoot *root = class_createInstance(self, 0);
  ++live_roots;
  return root;
}
- (int)identity { return _count + 100; }
- (void)dealloc {
#if !__has_feature(objc_arc)
  objc_release(_next); objc_release(_value);
#endif
  --live_roots; object_dispose(self);
}
@end
WritableKeyPath<PackagePathRoot *, int> package_count_path(void) {
  return @keypath(PackagePathRoot, count);
}
KeyPath<PackagePathRoot *, int> package_identity_path(void) {
  return @keypath(PackagePathRoot, identity);
}
WritableKeyPath<PackagePathRoot *, long> package_field_path(void) {
  return @keypath(PackagePathRoot, pair.first);
}

KeyPath<PackagePathRoot *, int> package_narrowed_path(void) {
  return package_count_path();
}

WritableKeyPath<PackagePathRoot *, unsigned> package_bits_path(void) {
  return @keypath(PackagePathRoot, bits.value);
}

int package_indexed_update(PackagePathRoot *_Nonnull root,
    WritableKeyPath<PackagePathRoot*,int> path,int value) {
  int assigned=(root[path]=value);int increased=(root[path]+=2);
  int before=root[path]++;int after=++root[path];
  return assigned+increased+before+after;
}

WritableKeyPath<PackagePathRoot *, PackagePathRoot * _Nullable> package_nullable_path(void) {
  return @keypath(PackagePathRoot, next.value);
}

#ifdef __cplusplus
namespace PackageDependentPaths {
template<class Root, class Value> Value typed_read(KeyPath<Root, Value> path, Root root) {
  return KeyPathGet(path, root);
}
template<class Root, class Value>
void typed_write(WritableKeyPath<Root, Value> path, Root root, Value value) {
  KeyPathSet(path, root, value);
}
template<class Root, class Value>
KeyPath<Root, Value> typed_narrow(WritableKeyPath<Root, Value> path) {return path;}
template<class Root> WritableKeyPath<Root, int> typed_make() {
  return @keypath(Root, count);
}
template<class Root, class Value> struct TypedHolder {
  KeyPath<Root, Value> read;
  WritableKeyPath<Root, Value> write;
  Value get(Root root) const {return KeyPathGet(read, root);}
  void set(Root root, Value value) const {KeyPathSet(write, root, value);}
};

template<class Root> auto literal_count_path() {
  return @keypath(Root, count);
}
template<class Root> auto literal_read_count(Root root) {
  return KeyPathGet(@keypath(Root, count), root);
}
template<class Root> auto literal_checked_path() {
  return @keypath(Root, next.count);
}

template<class Path, class Root> auto read(Path path, Root root) {
  return KeyPathGet(path, root);
}
template<class Path, class Root, class Value>
void write(Path path, Root root, Value value) {
  KeyPathSet(path, root, value);
}
template<class Path> auto readonly(Path path) {
  return KeyPathAsReadOnly(path);
}
template<class Path> auto metadata(Path path) {
  return KeyPathMetadata(path);
}
template<class Path, class... Roots> auto packed_read(Path path, Roots... roots) {
  return KeyPathGet(path, roots...);
}
template<class... Arguments> auto all_read(Arguments... arguments) {
  return KeyPathGet(arguments...);
}
template<class... Arguments> void all_write(Arguments... arguments) {
  KeyPathSet(arguments...);
}
template<class Path, class Root> void braced_write(Path path, Root root) {
  KeyPathSet(path, {root}, {13, 17});
}
}
#endif

WritableKeyPath<PackagePathRoot *, int> package_checked_scalar_path(void) {
  return @keypath(PackagePathRoot, next.count);
}
WritableKeyPath<PackagePathRoot *, PackagePathPair> package_checked_record_path(void) {
  return @keypath(PackagePathRoot, next.pair);
}
inline int package_checked_read(PackagePathRoot *_Nonnull root) {
  return KeyPathGet(@keypath(PackagePathRoot, next.count), root);
}

#ifdef __cplusplus
#include <assert.h>

static unsigned checked_opened, checked_closed, checked_gets, checked_sets;
static int checked_stored = 13;
static unsigned checked_fault;
static __unsafe_unretained id<Error> checked_error;
static bool checked_active[64];

void package_path_close(int handle) noexcept {
  if (handle == -1)
    return;
  assert(handle > 0 && handle < 64 && checked_active[handle]);
  checked_active[handle] = false;
  ++checked_closed;
}
typedef int PackagePathHandle __attribute__((objc_requires_cleanup(package_path_close),
    objc_resource_family(PackagePathHandles), objc_invalid(-1)));

struct PackagePathOwner {
  PackagePathHandle handle;
  int value;
  explicit PackagePathOwner(int);
  PackagePathOwner(const PackagePathOwner &);
  PackagePathOwner(PackagePathOwner &&) noexcept;
  ~PackagePathOwner() noexcept;
};

PackagePathOwner::PackagePathOwner(int initial) : handle(++checked_opened), value(initial) {
  assert(handle < 64);
  checked_active[handle] = true;
}
PackagePathOwner::PackagePathOwner(const PackagePathOwner &source) : PackagePathOwner(source.value) {}
PackagePathOwner::PackagePathOwner(PackagePathOwner &&source) noexcept
    : handle(source.handle), value(source.value) {
  source.handle = -1;
}
PackagePathOwner::~PackagePathOwner() noexcept { package_path_close(handle); }

struct PackagePathOwners {
  PackagePathOwner first, second;
};

@interface PackageCheckedPathError : PackagePathRoot <Error>
@end
@implementation PackageCheckedPathError
@end

@interface PackageCheckedPathRoot : PackagePathRoot {
  __unsafe_unretained PackageCheckedPathRoot *_checkedNext;
}
@property(nonatomic, assign) PackageCheckedPathRoot *_Nullable checkedNext;
@property(nonatomic) PackagePathOwners owners;
- (PackagePathOwners)owners throws(id<Error>);
- (void)setOwners:(PackagePathOwners)value throws(id<Error>);
@end
@implementation PackageCheckedPathRoot
@synthesize checkedNext = _checkedNext;
- (PackagePathOwners)owners throws(id<Error>) {
  ++checked_gets;
  PackagePathOwners snapshot{PackagePathOwner(checked_stored), PackagePathOwner(32)};
  if (checked_fault == 1)
    throwError(checked_error);
  return snapshot;
}
- (void)setOwners:(PackagePathOwners)value throws(id<Error>) {
  ++checked_sets;
  assert(checked_opened == checked_closed + 4 && value.second.value == 32);
  if (checked_fault == 2)
    throwError(checked_error);
  checked_stored = value.first.value;
}
@end

void package_checked_path_fault(unsigned fault, id<Error> _Nullable error) {
  checked_fault = fault;
  checked_error = error;
}

struct PackageCheckedPathState {
  unsigned opened, closed, gets, sets;
  int stored;
};

PackageCheckedPathState package_checked_path_state(void) {
  return {checked_opened, checked_closed, checked_gets, checked_sets, checked_stored};
}

inline int package_write_checked_resource(PackageCheckedPathRoot *_Nonnull root, int value)
    throws(id<Error>) {
  auto path = @keypath(PackageCheckedPathRoot, checkedNext.owners.first.value);
  return tryValue(root[path] = value);
}

inline int package_read_checked_resource(PackageCheckedPathRoot *_Nonnull root)
    throws(id<Error>) {
  return tryValue(root[@keypath(PackageCheckedPathRoot, owners.first.value)]);
}

inline int package_update_checked_resource(PackageCheckedPathRoot *_Nonnull root, int amount)
    throws(id<Error>) {
  return tryValue(root[@keypath(PackageCheckedPathRoot, owners.first.value)] += amount);
}
#endif
