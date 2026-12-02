#ifndef OBJC3_TYPED_KEYPATH_RUNTIME_FIXTURE_H
#define OBJC3_TYPED_KEYPATH_RUNTIME_FIXTURE_H
@import objc3.keypath;
@import objc3.errors;
#include <objc/runtime.h>
#include <objc/objc-arc.h>
#include <objc/blocks_runtime.h>

@class RuntimePathNode;
typedef struct PathRoute { __unsafe_unretained RuntimePathNode * _Nullable next; } PathRoute;
typedef struct PathPair { long first, second; } PathPair;
typedef union PathUnion {long value;double other;} PathUnion;
typedef struct PathBits { unsigned value:3; signed small:5; unsigned sibling:7; } PathBits;
#ifdef __cplusplus
struct PathLeft { int left; };
struct PathRight { long right; };
struct PathInherited : PathLeft, PathRight { int tail; };
#endif
typedef int (^PathCallback)(void);
extern int path_child_reads, path_count_reads, path_count_sets;
extern int path_copies, path_destroyed;
extern int path_pair_reads, path_pair_sets;
extern int path_bits_reads, path_bits_sets, path_inherited_reads, path_inherited_sets;
extern int path_throw_pair_getter, path_throw_pair_setter;
extern int path_optional_reads, path_value_reads, path_callback_reads;
extern int path_throw_optional_value, path_throw_optional_setter;
extern int path_value_sets, path_callback_sets, path_route_reads, path_route_sets;
extern __unsafe_unretained RuntimePathNode *path_clear_optional_parent;

__attribute__((objc_root_class))
@interface RuntimePathNode {
  Class isa;
  int _count;
  RuntimePathNode *_child;
  RuntimePathNode *_copied;
  RuntimePathNode *_optionalNext;
  RuntimePathNode *_optionalValue;
  PathCallback _callback;
#if __has_feature(objc_arc)
  __weak RuntimePathNode *_observer;
#endif
  PathPair _pair;
  PathUnion _unionValue;
  PathRoute _route;
  PathBits _bits;
#ifdef __cplusplus
  PathInherited _inherited;
#endif
}
+ (instancetype)newWithCount:(int)count;
@property(nonatomic, getter=readCount, setter=writeCount:) int count;
@property(nonatomic, readonly) int identity;
@property(nonatomic) int checkedProjection;
- (void)setCheckedProjection:(int)value __objc3_throws(id<Error>);
@property(nonatomic) int affineProjection;
- (void)setAffineProjection:(int)value __attribute__((objc_executor(main)));
@property(nonatomic, strong, getter=readChild, setter=writeChild:)
    RuntimePathNode * _Nonnull child;
@property(nonatomic, copy) RuntimePathNode * _Nullable copied;
@property(nonatomic) PathPair pair;
@property(nonatomic) PathUnion unionValue;
@property(nonatomic) PathRoute route;
@property(nonatomic) PathBits bits;
#ifdef __cplusplus
@property(nonatomic) PathInherited inherited;
#endif
@property(nonatomic, strong, getter=readOptionalNext, setter=writeOptionalNext:)
    RuntimePathNode * _Nullable optionalNext;
@property(nonatomic, strong, getter=readOptionalValue, setter=writeOptionalValue:)
    RuntimePathNode * _Nullable optionalValue;
@property(nonatomic, copy, getter=readCallback, setter=writeCallback:)
    PathCallback _Nullable callback;
@property(nonatomic, readonly, getter=ownedValue)
    RuntimePathNode * _Nullable produced;
- (RuntimePathNode * _Nullable)ownedValue __attribute__((ns_returns_retained));
#if __has_feature(objc_arc)
@property(nonatomic, weak) RuntimePathNode * _Nullable observer;
#endif
- (id)copyWithZone:(void *)zone;
- (id)copy;
- (WritableKeyPath<RuntimePathNode *, int>)selfPath;
- (void)dealloc;
@end

WritableKeyPath<RuntimePathNode *, int> runtime_nested_path(void);
KeyPath<RuntimePathNode *, int> runtime_identity_path(void);
KeyPath<RuntimePathNode *, int> runtime_checked_projection(void);
WritableKeyPath<RuntimePathNode *, PathPair> runtime_pair_path(void);
WritableKeyPath<RuntimePathNode *, unsigned> runtime_bits_path(void);
#ifdef __cplusplus
WritableKeyPath<RuntimePathNode *, long> runtime_inherited_path(void);
#endif

@interface NSString : RuntimePathNode {const char *_kvcBytes;}
+ (instancetype)stringWithUTF8String:(const char *)bytes;
- (const char *)UTF8String;
@end
#ifdef __cplusplus
struct PathResourceValue;
struct PathThrowingResource;
struct PathResourcePair;
union PathResourceUnion;

@interface RuntimePathResourceError : RuntimePathNode <Error>
@end
@protocol RuntimePathReadError <Error> @end
@protocol RuntimePathWriteError <Error> @end
@interface RuntimePathReadFailure : RuntimePathNode <RuntimePathReadError>
@end
@interface RuntimePathWriteFailure : RuntimePathNode <RuntimePathWriteError>
@end
@interface RuntimeResourcePathNode : RuntimePathNode {
  __unsafe_unretained RuntimeResourcePathNode *_resourceNext;
}
@property(nonatomic) PathResourceValue resource;
@property(nonatomic) PathThrowingResource throwingResource;
@property(nonatomic) PathResourcePair resources;
@property(nonatomic) PathResourcePair checkedResources;
- (PathResourcePair)checkedResources __objc3_throws(id<Error>);
- (void)setCheckedResources:(PathResourcePair)value __objc3_throws(id<Error>);
@property(nonatomic) PathResourceValue splitResource;
- (PathResourceValue)splitResource __objc3_throws(id<RuntimePathReadError>);
- (void)setSplitResource:(PathResourceValue)value __objc3_throws(id<RuntimePathWriteError>);
@property(nonatomic) PathResourceUnion activeResource;
@property(nonatomic,assign) RuntimeResourcePathNode * _Nullable resourceNext;
@end
#endif

#endif
