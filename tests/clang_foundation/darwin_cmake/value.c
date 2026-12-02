#if defined(__OBJC__) || defined(__OBJC3__) || __STDC_VERSION__ != 201710L
#error This translation unit requires ordinary C17
#endif

int project_value(int base) { return base + 2; }
