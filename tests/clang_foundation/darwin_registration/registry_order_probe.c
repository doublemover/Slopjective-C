#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE 1
#endif
#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE 1
#endif
#include <objc3_darwin.h>
#include <assert.h>
#include <dlfcn.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include <unistd.h>

struct selector_record {
  const char *name;
  const char *type;
};

typedef int (*int_method)(const void *, const struct selector_record *);
typedef const objc3_darwin_protocol *(*protocol_lookup)(void);
extern int_method objc3_darwin_lookup_v1(const void *, const struct selector_record *);

static const char target_name[] = "DarwinRegistryOrderTarget";
static const char child_name[] = "DarwinRegistryOrderChild";
static const char parent_name[] = "DarwinRegistryOrderParent";
static const struct selector_record answer = {"answer", "i16@0:8"};

static void *open_image(const char *path) {
  void *image = dlopen(path, RTLD_NOW | RTLD_LOCAL);
  if (!image)
    fprintf(stderr, "%s\n", dlerror());
  assert(image);
  return image;
}

static const void *owner_of(const void *address) {
  Dl_info info;
  assert(dladdr(address, &info) && info.dli_fbase);
  return info.dli_fbase;
}

static void verify_order(char **argv, int category_first) {
  assert(!objc3_darwin_class_v1(target_name));
  assert(!objc3_darwin_protocol_v1(child_name) && !objc3_darwin_protocol_v1(parent_name));

  void *target_image, *category_image, *protocol_image;
  const objc3_darwin_class *target;
  const objc3_darwin_protocol *parent;
  const objc3_darwin_protocol *child;
  void *instance;
  int_method original = NULL;
  if (category_first) {
    category_image = open_image(argv[3]);
    assert(!objc3_darwin_class_v1(target_name) && !objc3_darwin_protocol_v1(parent_name));
    child = objc3_darwin_protocol_v1(child_name);
    assert(child);
    target_image = open_image(argv[2]);
    target = objc3_darwin_class_v1(target_name);
    instance = objc3_darwin_allocate_v1(target);
    assert(instance && objc3_darwin_class_conforms_v1(target, child));
    assert(!objc3_darwin_protocol_v1(parent_name));
    protocol_image = open_image(argv[4]);
    parent = objc3_darwin_protocol_v1(parent_name);
    assert(parent && objc3_darwin_class_conforms_v1(target, parent));
  } else {
    target_image = open_image(argv[2]);
    target = objc3_darwin_class_v1(target_name);
    instance = objc3_darwin_allocate_v1(target);
    assert(instance);
    original = objc3_darwin_lookup_v1(instance, &answer);
    assert(original(instance, &answer) == 7);
    protocol_image = open_image(argv[4]);
    parent = objc3_darwin_protocol_v1(parent_name);
    assert(parent && !objc3_darwin_class_conforms_v1(target, parent));
    category_image = open_image(argv[3]);
    child = objc3_darwin_protocol_v1(child_name);
  }

  protocol_lookup from_category =
      (protocol_lookup)dlsym(category_image, "darwin_registry_order_protocol");
  int_method override = objc3_darwin_lookup_v1(instance, &answer);
  assert(child && from_category && from_category() == child);
  assert(objc3_darwin_class_conforms_v1(target, child));
  assert(objc3_darwin_class_conforms_v1(target, parent));
  assert(owner_of(target) != owner_of(child) && owner_of(target) != owner_of(parent));
  assert(owner_of(parent) != owner_of(child) && owner_of(child) == owner_of((const void *)override));
  assert(!dlclose(target_image) && !dlclose(category_image) && !dlclose(protocol_image));
  assert(objc3_darwin_object_class_v1(instance) == target && override(instance, &answer) == 23);
  assert(objc3_darwin_class_conforms_v1(target, parent) && from_category() == child);
  if (original)
    assert(owner_of((const void *)original) == owner_of(target) && original(instance, &answer) == 7);
  objc3_darwin_deallocate_v1(instance);
  puts(category_first ? "Darwin registry category first: PASS" : "Darwin registry target first: PASS");
}

static void verify_duplicate(char **argv) {
  int channel[2];
  assert(!pipe(channel));
  pid_t child = fork();
  assert(child >= 0);
  if (!child) {
    close(channel[0]);
    if (dup2(channel[1], STDERR_FILENO) < 0)
      _exit(125);
    close(channel[1]);
    char *arguments[] = {argv[0], "duplicate-child", argv[2], argv[3], argv[4], argv[5], NULL};
    execv(argv[0], arguments);
    _exit(125);
  }
  close(channel[1]);
  FILE *errors = fdopen(channel[0], "r");
  assert(errors);
  char message[192];
  int diagnosed = 0;
  while (fgets(message, sizeof(message), errors))
    if (strstr(message, "duplicate category selector on a class"))
      diagnosed = 1;
  fclose(errors);
  int status;
  assert(waitpid(child, &status, 0) == child && WIFSIGNALED(status) && WTERMSIG(status) == SIGABRT);
  assert(diagnosed);
  puts("Darwin registry cross-image duplicate rejected: PASS");
}

int main(int argc, char **argv) {
  assert(argc == 6);
  if (!strcmp(argv[1], "duplicate-child")) {
    const struct rlimit no_core = {0, 0};
    setrlimit(RLIMIT_CORE, &no_core);
    open_image(argv[3]);
    open_image(argv[5]);
    return 1;
  }
  if (!strcmp(argv[1], "duplicate"))
    verify_duplicate(argv);
  else {
    assert(!strcmp(argv[1], "target-first") || !strcmp(argv[1], "category-first"));
    verify_order(argv, !strcmp(argv[1], "category-first"));
  }
  return 0;
}
