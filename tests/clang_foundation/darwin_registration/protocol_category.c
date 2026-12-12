#include "darwin_registration.c"
#include <assert.h>
#include <sys/resource.h>

static const struct selector_record answer = {"answer", "i16@0:8"};
static const struct selector_record other_answer = {"otherAnswer", "i16@0:8"};
static const struct protocol_method_list requirements = {
    2, sizeof(struct protocol_method_record), {{&answer, "i16@0:8"}, {&other_answer, "i16@0:8"}}};
static const struct protocol_method_list reordered_requirements = {
    2, sizeof(struct protocol_method_record), {{&other_answer, "i16@0:8"}, {&answer, "i16@0:8"}}};
static const struct protocol_record readable = {
    .abi = (const void *)4, .name = "Readable", .methods = {&requirements}};
static const struct protocol_record readable_copy = {
    .abi = (const void *)4, .name = "Readable", .methods = {&reordered_requirements}};
static const struct protocol_record readable_conflict = {.abi = (const void *)4, .name = "Readable"};
static const struct protocol_record extra_reference = {.name = "Extra"};
static const struct protocol_record extra = {.abi = (const void *)4, .name = "Extra"};
static const struct protocol_list inherited = {NULL, 2, {&readable_copy, &extra_reference}};
static const struct protocol_list reordered_inherited = {NULL, 2, {&extra_reference, &readable_copy}};
static const struct protocol_record decorated = {
    .abi = (const void *)4, .name = "Decorated", .parents = &inherited};
static const struct protocol_record decorated_copy = {
    .abi = (const void *)4, .name = "Decorated", .parents = &reordered_inherited};
static const struct protocol_list adoption = {NULL, 1, {&decorated}};
static const struct protocol_list direct_adoption = {NULL, 1, {&readable_copy}};

static int base_answer(const void *receiver, const struct selector_record *selector) {
  return receiver && selector ? 9 : -1;
}

static int category_answer(const void *receiver, const struct selector_record *selector) {
  return receiver && selector ? 23 : -1;
}

static const struct method_list base_methods = {
    NULL, 1, sizeof(struct method_record), {{(method_address)base_answer, &answer, "i16@0:8"}}};
static const struct method_list category_methods = {
    NULL, 1, sizeof(struct method_record), {{(method_address)category_answer, &answer, "i16@0:8"}}};

static const struct category_record decoration = {
    "Decoration", "Root", &category_methods, &category_methods, &adoption};
static const struct category_record overlapping = {
    "Other", "Root", &category_methods, NULL, NULL};
static const struct class_record metaclass = {.flags = 1};
static const struct class_record root = {.isa = &metaclass, .name = "Root", .methods = &base_methods};
static const struct class_record derived = {.isa = &metaclass, .superclass = &root, .name = "Derived"};
static const struct class_record direct = {.isa = &metaclass, .name = "Direct", .protocols = &direct_adoption};

int main(int argc, char **argv) {
  struct rlimit no_core = {0, 0};
  setrlimit(RLIMIT_CORE, &no_core);
  const struct protocol_record *first[] = {&readable};
  const struct protocol_record *later[] = {&readable_copy, &decorated};
  const struct category_record *extensions[] = {&decoration};
  objc3_darwin_register_records_v1(NULL, 0, first, 1, NULL, 0);
  objc3_darwin_register_records_v1(NULL, 0, later, 2, extensions, 1);
  assert(objc3_darwin_protocol_v1("Readable") == &readable);
  assert(objc3_darwin_protocol_v1("Decorated") == &decorated);
  assert(strcmp(objc3_darwin_protocol_name_v1(&decorated), "Decorated") == 0);
  assert(!objc3_darwin_protocol_v1(NULL) && !objc3_darwin_protocol_name_v1(&readable_copy));
  assert(!objc3_darwin_class_v1("Root") && !objc3_darwin_class_conforms_v1(&root, &readable));

  const struct class_record *classes[] = {&derived, &root, &direct};
  objc3_darwin_register_v1(classes, 3);
  assert(objc3_darwin_class_conforms_v1(&root, &decorated));
  assert(objc3_darwin_class_conforms_v1(&derived, &decorated));
  assert(objc3_darwin_class_conforms_v1(&derived, &readable));
  assert(objc3_darwin_class_conforms_v1(&direct, &readable));
  assert(!objc3_darwin_class_conforms_v1(&direct, &decorated));
  assert(!objc3_darwin_class_conforms_v1(&direct, &readable_copy));
  assert(!objc3_darwin_protocol_v1("Extra"));
  const struct protocol_record *deferred[] = {&extra, &decorated_copy};
  objc3_darwin_register_records_v1(NULL, 0, deferred, 2, NULL, 0);
  assert(objc3_darwin_protocol_v1("Decorated") == &decorated);
  assert(objc3_darwin_protocol_v1("Extra") == &extra);
  assert(objc3_darwin_class_conforms_v1(&derived, &extra));
  assert(!objc3_darwin_class_conforms_v1(&direct, &extra));
  void *instance = objc3_darwin_allocate_v1(&derived);
  const struct super_record start = {instance, &root};
  assert(objc3_darwin_lookup_v1(instance, &answer)(instance, &answer) == 23);
  assert(objc3_darwin_lookup_super_v1(&start, &answer)(instance, &answer) == 23);
  assert(objc3_darwin_lookup_v1(&derived, &answer)(&derived, &answer) == 23);
  objc3_darwin_deallocate_v1(instance);

  void *protocol = (void *)objc3_darwin_protocol_v1("Readable");
  assert(objc3_darwin_arc_retain_v1(protocol) == protocol);
  assert(objc3_darwin_arc_autorelease_v1(protocol) == protocol);
  objc3_darwin_arc_release_v1(protocol);
  void *weak = NULL;
  assert(objc3_darwin_arc_init_weak_v1(&weak, protocol) == protocol);
  assert(objc3_darwin_arc_load_weak_retained_v1(&weak) == protocol);
  objc3_darwin_arc_destroy_weak_v1(&weak);

  if (argc == 2 && !strcmp(argv[1], "protocol")) {
    const struct protocol_record *conflict[] = {&readable_conflict};
    objc3_darwin_register_records_v1(NULL, 0, conflict, 1, NULL, 0);
  }
  if (argc == 2 && !strcmp(argv[1], "category"))
    objc3_darwin_register_records_v1(NULL, 0, NULL, 0, extensions, 1);
  if (argc == 2 && !strcmp(argv[1], "selector")) {
    const struct category_record *conflict[] = {&overlapping};
    objc3_darwin_register_records_v1(NULL, 0, NULL, 0, conflict, 1);
  }
  return 0;
}
