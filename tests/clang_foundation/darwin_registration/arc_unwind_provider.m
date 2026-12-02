#include <objc3_darwin.h>
#include "arc_unwind_provider.h"

static int destroyed;

@implementation ARCUnwindWitness
- (int)answer { return 42; }
- (void)dealloc { ++destroyed; }
@end

ARCUnwindWitness *darwin_arc_create(void) {
  const objc3_darwin_class *cls = objc3_darwin_class_v1("ARCUnwindWitness");
  return (ARCUnwindWitness *)objc3_darwin_allocate_v1(cls);
}

int darwin_arc_destroyed(void) { return destroyed; }
