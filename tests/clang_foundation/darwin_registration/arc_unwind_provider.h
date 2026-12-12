#ifndef ARC_UNWIND_PROVIDER_H
#define ARC_UNWIND_PROVIDER_H

__attribute__((objc_root_class))
@interface ARCUnwindWitness
- (int)answer;
@end

#ifdef __cplusplus
extern "C" {
#endif
ARCUnwindWitness *darwin_arc_create(void) __attribute__((ns_returns_retained));
int darwin_arc_destroyed(void);
#ifdef __cplusplus
}
#endif

#endif
