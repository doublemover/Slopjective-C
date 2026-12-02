#include "late_api.h"

@protocol DarwinLateReadable
- (int)storedValue;
@end

@interface DarwinRegistrationLateParent () <DarwinLateReadable>
@end

@implementation DarwinRegistrationLateParent
- (int)store:(int)value { return stored = value; }
- (int)storedValue { return stored; }
@end
