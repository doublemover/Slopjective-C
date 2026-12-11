// Manual ownership has no compiler-generated super-dealloc chain.
__attribute__((objc_root_class))
@interface FinalizerRoot
@end

@interface ManualChild : FinalizerRoot
@end

@implementation ManualChild
- (void)dealloc {}
@end
