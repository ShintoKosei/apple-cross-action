cmake_minimum_required(VERSION 3.28)
project(RpathDemo LANGUAGES C OBJC)

add_library(demo SHARED src/demo_lib.m)
set_target_properties(demo PROPERTIES
    OUTPUT_NAME "demo"
    INSTALL_NAME_DIR "@rpath"
    BUILD_WITH_INSTALL_NAME_DIR ON
    MACOSX_RPATH ON
)
target_compile_options(demo PRIVATE
    "-fobjc-arc"
    "-Wno-unused-command-line-argument"
)
target_link_options(demo PRIVATE
    "SHELL:-framework Foundation"
)

add_executable(RpathDemo src/main.m)
set_target_properties(RpathDemo PROPERTIES
    SKIP_BUILD_RPATH FALSE
    BUILD_WITH_INSTALL_RPATH TRUE
    INSTALL_RPATH "@executable_path/../Frameworks"
)
target_compile_options(RpathDemo PRIVATE
    "-fobjc-arc"
    "-Wno-unused-command-line-argument"
)
target_link_libraries(RpathDemo PRIVATE demo)
target_link_options(RpathDemo PRIVATE
    "SHELL:-framework Foundation"
)
