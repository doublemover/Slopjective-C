#include <objc/runtime.h>

static int order;
static int parent_initializations;
static int child_initializations;

__attribute__((objc_root_class))
@interface InitializationParent
+ (int)value;
@end

@implementation InitializationParent
+ (void)initialize {
  if (self == objc_getClass("InitializationParent")) {
    ++parent_initializations;
    order = order * 10 + 1;
  }
}
+ (int)value { return 40; }
@end

@interface InitializationChild : InitializationParent
@end

@implementation InitializationChild
+ (void)initialize {
  if (self == objc_getClass("InitializationChild")) {
    ++child_initializations;
    order = order * 10 + 2;
  }
}
+ (int)value { return [super value] + 2; }
@end

__attribute__((objc_root_class))
@interface InitializationPlain
+ (int)value;
@end

@implementation InitializationPlain
+ (int)value { return 7; }
@end

int main(void) {
  if ([InitializationChild value] != 42 || order != 12)
    return 1;
  if ([InitializationChild value] != 42 || [InitializationParent value] != 40 ||
      parent_initializations != 1 || child_initializations != 1)
    return 2;
  if ([InitializationPlain value] != 7 || [InitializationPlain value] != 7 || order != 12)
    return 3;
  return 0;
}
