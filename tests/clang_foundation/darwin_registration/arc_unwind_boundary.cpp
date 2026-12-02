#include <stdexcept>

extern "C" int darwin_cpp_boundary(int payload, const char *failure) {
  if (payload == 42)
    throw std::runtime_error(failure);
  return payload;
}

extern "C" int darwin_cpp_invoke(int (*callback)(void *), void *context,
                                 int *destroyed) {
  struct Guard {
    int *destroyed;
    ~Guard() { ++*destroyed; }
  } guard{destroyed};
  return callback(context);
}
