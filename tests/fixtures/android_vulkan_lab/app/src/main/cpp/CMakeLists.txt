cmake_minimum_required(VERSION 3.22.1)
project(vulkan_android_lab LANGUAGES CXX)

add_library(vulkan_android_lab SHARED android_lab.cpp)
target_compile_features(vulkan_android_lab PRIVATE cxx_std_17)
target_compile_definitions(vulkan_android_lab PRIVATE VK_USE_PLATFORM_ANDROID_KHR)
target_include_directories(vulkan_android_lab PRIVATE ../../../../../engine_scale_lab)
target_link_libraries(vulkan_android_lab PRIVATE android log vulkan)
