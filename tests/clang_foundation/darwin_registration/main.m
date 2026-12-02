#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE 1
#endif
#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE 1
#endif
#include "late_api.h"
#include <dlfcn.h>
#include <stdio.h>
#include <string.h>

struct selector_record {
  const char *name;
  const char *type;
};
typedef int (*int_method)(const void *, const struct selector_record *);
extern int_method objc3_darwin_lookup_v1(const void *, const struct selector_record *);

static int owns_address(const void *record, const void *address) {
  Dl_info record_image, address_image;
  return dladdr(record, &record_image) && dladdr(address, &address_image) &&
         record_image.dli_fbase == address_image.dli_fbase;
}

int main(int argc, char **argv) {
  if (!objc3_darwin_class_v1("DarwinRegistrationRoot") ||
      !objc3_darwin_class_v1("DarwinRegistrationSibling") ||
      objc3_darwin_class_v1("DarwinRegistrationLateParent") ||
      objc3_darwin_class_v1("DarwinRegistrationLate") ||
      objc3_darwin_protocol_v1("DarwinLateReadable") ||
      objc3_darwin_protocol_v1("DarwinLateDecorated"))
    return 1;
  if ([DarwinRegistrationRoot answer] != 42)
    return 2;

  const struct class_record *root = objc3_darwin_class_v1("DarwinRegistrationRoot");
  DarwinRegistrationRoot *first = objc3_darwin_allocate_v1(root);
  DarwinRegistrationRoot *second = objc3_darwin_allocate_v1(root);
  if (!first || !second || first == second || [first answer] != 17 || [second combined] != 20)
    return 3;
  objc3_darwin_deallocate_v1(first);
  DarwinRegistrationRoot *empty = (DarwinRegistrationRoot *)0;
  if ([empty answer] != 0 || [second combined] != 20)
    return 4;
  objc3_darwin_deallocate_v1(second);

  if (argc == 2) {
    void *plugin = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (!plugin) {
      fprintf(stderr, "%s\n", dlerror());
      return 5;
    }
    if (dlsym(plugin, "objc3_darwin_class_v1") != (const void *)objc3_darwin_class_v1)
      return 10;
    int (*answer)(void) = (int (*)(void))dlsym(plugin, "darwin_registration_late_answer");
    int (*instance_answer)(void) = (int (*)(void))dlsym(plugin, "darwin_registration_late_instance_answer");
    const objc3_darwin_protocol *(*protocol_ref)(void) =
        (const objc3_darwin_protocol *(*)(void))dlsym(plugin, "darwin_registration_late_protocol");
    const struct class_record *late = objc3_darwin_class_v1("DarwinRegistrationLate");
    const struct class_record *late_parent = objc3_darwin_class_v1("DarwinRegistrationLateParent");
    DarwinRegistrationLateParent *live = objc3_darwin_allocate_v1(late);
    if (!late || !late_parent || objc3_darwin_superclass_v1(late) != late_parent ||
        !live || !answer || answer() != 7 ||
        !instance_answer || instance_answer() != 23)
      return 6;
    const struct selector_record answer_selector = {"answer", "i16@0:8"};
    const struct selector_record stored_selector = {"storedValue", "i16@0:8"};
    const struct selector_record category_selector = {"categoryValue", "i16@0:8"};
    const struct selector_record category_class_selector = {"categoryClassAnswer", "i16@0:8"};
    int_method saved_answer = objc3_darwin_lookup_v1(live, &answer_selector);
    int_method saved_stored = objc3_darwin_lookup_v1(live, &stored_selector);
    int_method saved_category = objc3_darwin_lookup_v1(live, &category_selector);
    int_method saved_category_class = objc3_darwin_lookup_v1(late, &category_class_selector);
    const objc3_darwin_protocol *readable = objc3_darwin_protocol_v1("DarwinLateReadable");
    const objc3_darwin_protocol *decorated = objc3_darwin_protocol_v1("DarwinLateDecorated");
    const char *protocol_name = objc3_darwin_protocol_name_v1(decorated);
    size_t size = objc3_darwin_instance_size_v1(late);
    if (owns_address(late_parent, late) ||
        !owns_address(late, (const void *)saved_answer) ||
        !owns_address(late_parent, (const void *)saved_stored) ||
        !owns_address(late, (const void *)saved_category) ||
        !owns_address(late, (const void *)saved_category_class) ||
        !readable || !decorated || !protocol_ref || protocol_ref() != readable ||
        !owns_address(late_parent, readable) || !owns_address(late, decorated) ||
        !protocol_name || strcmp(protocol_name, "DarwinLateDecorated") ||
        !objc3_darwin_class_conforms_v1(late_parent, readable) ||
        !objc3_darwin_class_conforms_v1(late_parent, decorated) ||
        !objc3_darwin_class_conforms_v1(late, decorated) ||
        objc3_darwin_class_conforms_v1(root, decorated) ||
        size <= sizeof(void *) || [live store:31] != 31)
      return 7;
    for (int attempt = 0; attempt < 3; ++attempt) {
      if (dlclose(plugin) || objc3_darwin_object_class_v1(live) != late ||
          objc3_darwin_class_v1("DarwinRegistrationLate") != late ||
          objc3_darwin_class_v1("DarwinRegistrationLateParent") != late_parent ||
          objc3_darwin_superclass_v1(late) != late_parent ||
          objc3_darwin_instance_size_v1(late) != size ||
          objc3_darwin_protocol_v1("DarwinLateReadable") != readable ||
          objc3_darwin_protocol_v1("DarwinLateDecorated") != decorated ||
          protocol_ref() != readable || !objc3_darwin_class_conforms_v1(late, readable) ||
          saved_category(live, &category_selector) != 131 ||
          saved_category_class(late, &category_class_selector) != 71 ||
          saved_stored(live, &stored_selector) != 31 ||
          saved_answer(live, &answer_selector) != 23 ||
          [live storedValue] != 19 || [live store:31] != 31 || answer() != 7)
        return 8;
      if (attempt != 2) {
        plugin = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!plugin || objc3_darwin_class_v1("DarwinRegistrationLate") != late)
          return 9;
      }
    }
    objc3_darwin_deallocate_v1(live);
  }
  puts("owned Objective-C 3 Darwin registration: PASS");
  puts("owned Objective-C 3 Darwin instances: PASS");
  if (argc == 2)
    puts("owned Objective-C 3 Darwin runtime protocols and categories: PASS");
  return 0;
}
