#ifndef OBJC3_DARWIN_H
#define OBJC3_DARWIN_H

#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct class_record objc3_darwin_class;
typedef struct protocol_record objc3_darwin_protocol;

/* A published class and its borrowed metadata have process lifetime. The
 * registry retains the defining Mach-O image and dyld keeps its linked image
 * dependencies loaded. Closing an application dlopen handle releases only
 * that handle. Process exit retires registry ownership. A child exposes its
 * superclass once the superclass is registered. */
const objc3_darwin_class *objc3_darwin_class_v1(const char *name);
const objc3_darwin_class *objc3_darwin_object_class_v1(const void *object);
const objc3_darwin_class *objc3_darwin_superclass_v1(const objc3_darwin_class *cls);
const char *objc3_darwin_class_name_v1(const objc3_darwin_class *cls);
size_t objc3_darwin_instance_size_v1(const objc3_darwin_class *cls);

/* Protocol names resolve to a canonical process-lifetime reference. Class
 * conformance includes inherited class adoptions, registered categories and
 * inherited protocols. Null and unknown references report no match. */
const objc3_darwin_protocol *objc3_darwin_protocol_v1(const char *name);
const char *objc3_darwin_protocol_name_v1(const objc3_darwin_protocol *protocol);
int objc3_darwin_class_conforms_v1(const objc3_darwin_class *cls,
                                  const objc3_darwin_protocol *protocol);

/* Returns a zero-initialized instance with one owning reference. Under ARC,
 * transfer the result into an Objective-C reference with __bridge_transfer. */
void *objc3_darwin_allocate_v1(const objc3_darwin_class *cls);
void objc3_darwin_deallocate_v1(void *instance);

#ifdef __cplusplus
}
#endif

#endif
