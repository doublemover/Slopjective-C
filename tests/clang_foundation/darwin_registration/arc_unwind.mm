#include "arc_unwind_provider.h"

#include <cstdio>
#include <stdexcept>
#include <string_view>

extern "C" int darwin_cpp_boundary(int payload, const char *failure);
extern "C" int darwin_cpp_invoke(int (*callback)(void *), void *context,
                                 int *destroyed);

enum class Route { Normal, Constructor, Body, Callback };

struct Counts {
  int caller = 0;
  int member = 0;
  int complete = 0;
  int callback = 0;
  int dylib = 0;
};

struct Guard {
  int &destroyed;
  ~Guard() { ++destroyed; }
};

class Capture {
  Guard member;
  ARCUnwindWitness *owner;
  int (^read)(void);
  Counts &counts;

public:
  Capture(Counts &counts, ARCUnwindWitness *__weak &observer, bool fail)
      : member{counts.member}, owner(darwin_arc_create()), read(nullptr),
        counts(counts) {
    observer = owner;
    ARCUnwindWitness *captured = owner;
    read = ^{ return [captured answer]; };
    captured = nullptr;
    if (fail)
      (void)darwin_cpp_boundary(read(), "construction");
    // Subsequent calls require the copied Block's independent ownership.
    owner = nullptr;
  }

  ~Capture() { ++counts.complete; }
  int answer() const { return read(); }
};

struct Callback {
  Capture &capture;
  Counts &counts;
  bool fail;

  static int invoke(void *context) {
    auto &call = *static_cast<Callback *>(context);
    Guard guard{call.counts.callback};
    int answer = call.capture.answer();
    if (call.fail && answer == 42)
      throw std::logic_error("callback");
    return answer;
  }
};

static int call_boundary(Route route, Counts &counts,
                         ARCUnwindWitness *__weak &observer) {
  Guard guard{counts.caller};
  @autoreleasepool {
    Capture capture(counts, observer, route == Route::Constructor);
    if (route == Route::Body)
      return darwin_cpp_boundary(capture.answer(), "body");
    Callback callback{capture, counts, route == Route::Callback};
    return darwin_cpp_invoke(Callback::invoke, &callback, &counts.dylib);
  }
}

static bool exercise(Route route) {
  Counts counts;
  int destroyed = darwin_arc_destroyed();
  ARCUnwindWitness *__weak observer = nullptr;
  bool delivered = false;
  try {
    delivered = call_boundary(route, counts, observer) == 42 &&
                route == Route::Normal;
  } catch (const std::runtime_error &error) {
    std::string_view message = error.what();
    delivered = (route == Route::Constructor && message == "construction") ||
                (route == Route::Body && message == "body");
  } catch (const std::logic_error &error) {
    delivered = route == Route::Callback && std::string_view(error.what()) == "callback";
  }
  const bool invoked = route == Route::Normal || route == Route::Callback;
  return delivered && !observer && darwin_arc_destroyed() == destroyed + 1 &&
         counts.caller == 1 && counts.member == 1 &&
         counts.complete == (route != Route::Constructor) &&
         counts.callback == invoked && counts.dylib == invoked;
}

int main() {
  if (!exercise(Route::Normal))
    return 1;
  if (!exercise(Route::Constructor))
    return 2;
  if (!exercise(Route::Body))
    return 3;
  if (!exercise(Route::Callback))
    return 4;
  std::puts("owned Objective-C++ Darwin ARC and C++ unwinding: PASS");
  return 0;
}
