cmake_minimum_required(VERSION 3.22)
project(SmokeObjCApp LANGUAGES OBJC)

add_executable(SmokeObjCApp src/main.m)

target_compile_options(SmokeObjCApp PRIVATE
    "-fobjc-arc"
    "-Wno-unused-command-line-argument"
)

target_link_options(SmokeObjCApp PRIVATE
    "SHELL:-framework AppKit"
    "SHELL:-framework Foundation"
    "SHELL:-framework Metal"
)
