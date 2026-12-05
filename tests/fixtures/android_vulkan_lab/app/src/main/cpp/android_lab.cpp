#include <jni.h>
#include <android/log.h>
#include <android/native_window_jni.h>
#include <memory>
#include <sstream>

#define main engine_scale_lab_cli
#include "main.cpp"
#undef main

namespace {
constexpr const char *Tag = "V22VulkanLab";

struct SurfaceHandle {
  VkInstance instance{};
  VkSurfaceKHR value{};
  ~SurfaceHandle() {
    if (value)
      vkDestroySurfaceKHR(instance, value, nullptr);
  }
};

// Java serializes all native calls for the process, including Activity recreation.
struct ScopedCoreLog {
  std::ostringstream stream;
  std::streambuf *previous = std::cout.rdbuf(stream.rdbuf());
  ~ScopedCoreLog() {
    std::cout.rdbuf(previous);
    std::istringstream lines(stream.str());
    for (std::string line; std::getline(lines, line);)
      __android_log_write(ANDROID_LOG_INFO, Tag, line.c_str());
  }
};
} // namespace

extern "C" JNIEXPORT jstring JNICALL
Java_org_vulkanexpert_lab_MainActivity_nativeRun(JNIEnv *env, jclass, jobject surface,
                                                 jstring shaderPath, jlong generation) {
  const char *path = env->GetStringUTFChars(shaderPath, nullptr);
  if (!path)
    return nullptr; // Preserve the pending JNI exception.
  std::string shaders(path);
  env->ReleaseStringUTFChars(shaderPath, path);
  std::unique_ptr<ANativeWindow, decltype(&ANativeWindow_release)> window(
      ANativeWindow_fromSurface(env, surface), ANativeWindow_release);
  if (!window) {
    if (env->ExceptionCheck())
      return nullptr;
    return env->NewStringUTF("BLOCKED: Surface is no longer available");
  }

  try {
    ScopedCoreLog coreLog;
    validationErrors = 0;
    constexpr uint32_t instances = 1000;
    Vulkan lab(instances, shaders, false, {},
               {VK_KHR_SURFACE_EXTENSION_NAME, VK_KHR_ANDROID_SURFACE_EXTENSION_NAME});
    SurfaceHandle target{lab.instance};
    VkAndroidSurfaceCreateInfoKHR info{VK_STRUCTURE_TYPE_ANDROID_SURFACE_CREATE_INFO_KHR};
    info.window = window.get();
    VK(vkCreateAndroidSurfaceKHR(lab.instance, &info, nullptr, &target.value));
    VkBool32 presentSupported = VK_FALSE;
    VK(vkGetPhysicalDeviceSurfaceSupportKHR(lab.physical, lab.family, target.value, &presentSupported));
    VkSurfaceCapabilitiesKHR capabilities{};
    VK(vkGetPhysicalDeviceSurfaceCapabilitiesKHR(lab.physical, target.value, &capabilities));
    __android_log_print(ANDROID_LOG_INFO, Tag,
        "surface_probe generation=%lld width=%d height=%d present_supported=%u min_images=%u present_execution=NOT_RUN",
        static_cast<long long>(generation), ANativeWindow_getWidth(window.get()),
        ANativeWindow_getHeight(window.get()), presentSupported, capabilities.minImageCount);

    const auto scene = makeScene(instances, 0x5eed);
    Push push{};
    push.zoom = 1.f;
    push.viewX = .75f;
    push.tick = 1;
    auto baseline = run(lab, scene, push, "cpu");
    compare(baseline, run(lab, scene, push, "fixed"));
    if (lab.countEnabled)
      compare(baseline, run(lab, scene, push, "count"));
    if (validationErrors)
      throw std::runtime_error("Vulkan validation errors");
    __android_log_print(ANDROID_LOG_INFO, Tag,
        "native_pass generation=%lld instances=%u visible=%zu paths=%s validation_enabled=%u present_execution=NOT_RUN",
        static_cast<long long>(generation), instances, baseline.ids.size(),
        lab.countEnabled ? "cpu,fixed,count" : "cpu,fixed", static_cast<unsigned>(lab.validation));
    return env->NewStringUTF("PASS: offscreen Vulkan content verified");
  } catch (const std::exception &failure) {
    __android_log_print(ANDROID_LOG_ERROR, Tag, "native_fail generation=%lld %s",
                        static_cast<long long>(generation), failure.what());
    return env->NewStringUTF("FAIL: Vulkan diagnostic did not pass; see logcat");
  }
}
