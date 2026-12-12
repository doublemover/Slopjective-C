#include "registry_order_api.h"
#include <objc3_darwin.h>

#if defined(DARWIN_REGISTRY_DUPLICATE)
#define CATEGORY_NAME RegistryConflict
#else
#define CATEGORY_NAME RegistryExtension
#endif

@protocol DarwinRegistryOrderParent;
@protocol DarwinRegistryOrderChild <DarwinRegistryOrderParent>
- (int)answer;
@end

@interface DarwinRegistryOrderTarget (CATEGORY_NAME) <DarwinRegistryOrderChild>
@end

@implementation DarwinRegistryOrderTarget (CATEGORY_NAME)
- (int)answer { return 23; }
@end

const objc3_darwin_protocol *darwin_registry_order_protocol(void) {
  return (const objc3_darwin_protocol *)@protocol(DarwinRegistryOrderChild);
}
