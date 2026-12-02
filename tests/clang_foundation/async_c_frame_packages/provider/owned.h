#ifndef C_FRAME_OWNED_H
#define C_FRAME_OWNED_H

@protocol Error @end

__attribute__((objc_root_class))
@interface CFrameOwned <Error> {
  Class isa;
  unsigned identity;
}
+ (instancetype)newWithIdentity:(unsigned)value;
- (unsigned)identity;
- (CFrameOwned *)carry:(__attribute__((ns_consumed)) CFrameOwned *)argument
                 fail:(int)fail async throws(id<Error>);
@end

unsigned c_frame_owned_destroyed(unsigned identity);
unsigned c_frame_owned_entered(void);
unsigned c_frame_owned_cleaned(void);

#endif
