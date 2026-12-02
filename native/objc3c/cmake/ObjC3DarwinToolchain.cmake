# Resolve the installed SDK even when this file is reached through current.
get_filename_component(_objc3_sdk "${CMAKE_CURRENT_LIST_DIR}/../../.." REALPATH)
set(_objc3_driver "${_objc3_sdk}/bin/objc3c")
if(NOT EXISTS "${_objc3_driver}" OR NOT EXISTS "${_objc3_sdk}/objc3-sdk.json")
  message(FATAL_ERROR "The Objective-C 3 toolchain file must be used from the installed Darwin SDK.")
endif()

foreach(_objc3_flag IN ITEMS
    CMAKE_OSX_ARCHITECTURES CMAKE_OSX_DEPLOYMENT_TARGET CMAKE_OSX_SYSROOT
    CMAKE_SYSROOT CMAKE_SYSROOT_COMPILE CMAKE_SYSROOT_LINK
    CMAKE_C_COMPILER_TARGET CMAKE_OBJC_COMPILER_TARGET)
  if(NOT "${${_objc3_flag}}" STREQUAL "")
    message(FATAL_ERROR "${_objc3_flag} is selected by the installed Objective-C 3 driver.")
  endif()
endforeach()
# Keep CMake from inheriting the corresponding Apple settings from the shell.
foreach(_objc3_flag IN ITEMS CMAKE_OSX_ARCHITECTURES CMAKE_OSX_DEPLOYMENT_TARGET CMAKE_OSX_SYSROOT)
  set(${_objc3_flag} "" CACHE STRING "Selected by the installed Objective-C 3 driver")
endforeach()
foreach(_objc3_language IN ITEMS C OBJC)
  set(_objc3_compiler "CMAKE_${_objc3_language}_COMPILER")
  if(DEFINED ${_objc3_compiler} AND NOT "${${_objc3_compiler}}" STREQUAL "${_objc3_driver}")
    message(FATAL_ERROR "${_objc3_compiler} must use the installed Objective-C 3 driver. Configure a fresh build directory.")
  endif()
  set(${_objc3_compiler} "${_objc3_driver}" CACHE FILEPATH "Objective-C 3 Darwin SDK compiler")
endforeach()
set(CMAKE_AR "${_objc3_sdk}/bin/llvm-ar" CACHE FILEPATH "Objective-C 3 Darwin SDK archiver")
