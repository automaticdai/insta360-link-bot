cmake_minimum_required(VERSION 3.16)
project(linkbot CXX)

set(CMAKE_CXX_STANDARD 14)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

set(LINK_SDK_DIR "${CMAKE_SOURCE_DIR}/third_party/Link-SDK/UVCCamera_Linux"
    CACHE PATH "Path to the Insta360 Link SDK Linux folder")
if(NOT EXISTS "${LINK_SDK_DIR}/include/uvc_camera.h")
  message(FATAL_ERROR "Link SDK not found at ${LINK_SDK_DIR}. Run scripts/fetch_sdk.sh first.")
endif()

add_library(UVCCamera SHARED IMPORTED)
set_target_properties(UVCCamera PROPERTIES
  IMPORTED_LOCATION "${LINK_SDK_DIR}/bin/libUVCCamera.so"
  INTERFACE_INCLUDE_DIRECTORIES "${LINK_SDK_DIR}/include")

add_library(linkbot SHARED native/linkbot.cpp)
target_include_directories(linkbot PUBLIC native)
target_link_libraries(linkbot PRIVATE UVCCamera)
target_compile_options(linkbot PRIVATE -Wall -Wextra)
# Find libUVCCamera.so next to liblinkbot.so after install into the Python package.
set_target_properties(linkbot PROPERTIES BUILD_RPATH "$ORIGIN;${LINK_SDK_DIR}/bin" INSTALL_RPATH "$ORIGIN")

install(TARGETS linkbot LIBRARY DESTINATION "${CMAKE_SOURCE_DIR}/linkbot/_lib")
install(FILES "${LINK_SDK_DIR}/bin/libUVCCamera.so" DESTINATION "${CMAKE_SOURCE_DIR}/linkbot/_lib")
