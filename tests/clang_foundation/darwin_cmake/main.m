#include <objc3_darwin.h>
#include <stdio.h>

#if !defined(__OBJC3__) || __OBJC3__ != 1
#error Objective-C 3 language mode is required
#endif

int project_value(int base);

__attribute__((objc_root_class))
@interface InstalledCMakeSample
- (int)value;
@end

@implementation InstalledCMakeSample
- (int)value { return project_value(40); }
@end

int main(void) {
  const objc3_darwin_class *type = objc3_darwin_class_v1("InstalledCMakeSample");
  InstalledCMakeSample *owner = objc3_darwin_allocate_v1(type);
  if (!owner)
    return 1;
  int value = [owner value];
  objc3_darwin_deallocate_v1(owner);
  if (value != 42)
    return 2;
  puts("relocated Objective-C 3 CMake application: PASS");
  return 0;
}
