cmake_minimum_required(VERSION 4.0)
project(objc3_darwin_sample LANGUAGES C OBJC)

add_executable(objc3-sample main.m value.c)
set_target_properties(objc3-sample PROPERTIES
  C_STANDARD 17 C_STANDARD_REQUIRED YES C_EXTENSIONS NO
  OBJC_STANDARD 17 OBJC_STANDARD_REQUIRED YES OBJC_EXTENSIONS NO
  LINKER_LANGUAGE OBJC)
target_compile_options(objc3-sample PRIVATE -Wall -Wextra -Werror
  "$<$<COMPILE_LANGUAGE:OBJC>:-fno-objc-arc;-fno-objc-exceptions>")
install(TARGETS objc3-sample RUNTIME DESTINATION bin)
