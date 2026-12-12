#ifndef OBJC3_STDLIB_TEST_PROVIDER_H
#define OBJC3_STDLIB_TEST_PROVIDER_H
@import objc3.collections;
// Keep this before any other imports. Collection clients need the callback
// descriptors and status constants without relying on module load order.
typedef objc3_service_status (*stdlib_key_hash)(const void *, uint64_t *);
enum { stdlib_service_ok = OBJC3_SERVICE_OK, stdlib_collection_ok = OBJC3_STDLIB_V2_OK };
@import objc3.core;
@import objc3.errors;
@import objc3.text;
@import objc3.concurrency;

#ifdef __cplusplus
extern "C" {
#endif
int stdlib_records(void);
int stdlib_tasks(void);
Result(int, int) stdlib_optional(Optional(int) value, int (^factory)(void));
Result(int, int) stdlib_status(int status, int value, int (^factory)(int));
Result(int, int) stdlib_error_out(int success, int raw_error, int (^factory)(int));
void stdlib_status_throwing(int status, id<Error> (^factory)(int)) throws(id<Error>);
int stdlib_throwing(Optional(int) value, id<Error> (^factory)(void))
    throws(id<Error>);
#ifdef __cplusplus
}
#endif
#endif
