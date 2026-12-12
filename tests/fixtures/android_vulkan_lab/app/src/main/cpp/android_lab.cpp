// SPDX-License-Identifier: MIT
// Android Vulkan lab: offscreen GPU-driven diagnostic (engine_scale_lab
// core, embedded below) plus a real Surface/Swapchain/Present session.
//
// Evidence layers are logged separately and never substituted for each
// other:
//   1. submit_complete        - submit fence waited on successfully.
//   2. present_request        - vkQueuePresentKHR VkResult (accepted != shown).
//   3. display                - NOT_OBSERVED; no in-process proof exists.
//      A screenshot taken by the host verifier is external evidence and is
//      reported by that verifier, not claimed here.
//   4. presentation_retirement- old swapchain/semaphores destroyed only
//      after vkDeviceWaitIdle; per-image present semaphores are re-signaled
//      only after the same image is re-acquired (presentation_state.h).
// A submit fence is never used as presentation-retirement evidence.
//
// NOT YET COMPILE-VERIFIED on the authoring host (no JDK/SDK/NDK there);
// see README.md BLOCKED_ENVIRONMENT notes. Host-verified part is the pure
// lifecycle logic in presentation_state.h.
#include <jni.h>
#include <android/log.h>
#include <android/native_window_jni.h>
#include <atomic>
#include <cstdarg>
#include <chrono>
#include <memory>
#include <sstream>
#include <thread>

#define main engine_scale_lab_cli
#include "main.cpp"
#undef main

#include "presentation_state.h"

namespace {
constexpr const char *Tag = "V22VulkanLab";
constexpr uint32_t kFramesInFlight = 2;
constexpr uint32_t kPassFrames = 12;  // Accepted presents before present_pass.
constexpr uint64_t kFenceTimeoutNs = 5'000'000'000ull;   // < verifier timeout.
constexpr uint64_t kAcquireTimeoutNs = 1'000'000'000ull;

// The pure-logic mirror must match the real Vulkan result codes.
static_assert(v22present::kVkSuccess == VK_SUCCESS);
static_assert(v22present::kVkTimeout == VK_TIMEOUT);
static_assert(v22present::kVkSuboptimalKhr == VK_SUBOPTIMAL_KHR);
static_assert(v22present::kVkErrorOutOfDateKhr == VK_ERROR_OUT_OF_DATE_KHR);
static_assert(v22present::kVkErrorSurfaceLostKhr == VK_ERROR_SURFACE_LOST_KHR);

// Session control written from the Java main thread, read by the render
// worker. Generation-scoped so a stale stop/resize cannot kill a new
// surface session.
std::atomic<int64_t> gActiveGeneration{0};
std::atomic<bool> gStopRequested{false};
std::atomic<bool> gResizePending{false};
std::atomic<uint32_t> gPendingWidth{0};
std::atomic<uint32_t> gPendingHeight{0};

bool stopRequested(int64_t generation) {
  return gStopRequested.load() || gActiveGeneration.load() != generation;
}

void logInfo(const char *format, ...) {
  va_list args;
  va_start(args, format);
  __android_log_vprint(ANDROID_LOG_INFO, Tag, format, args);
  va_end(args);
}

// Java serializes native sessions for the process (single worker thread);
// stop/resize requests arrive via the atomics above.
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

template <typename Handle, typename Destroy>
void destroyHandle(Handle &handle, Destroy destroy) {
  if (handle) {
    destroy(handle);
    handle = {};
  }
}

// ---------------------------------------------------------------------------
// Swapchain presenter. Owns instance -> surface -> device -> swapchain in
// creation order and destroys in the reverse order, always after a checked
// vkDeviceWaitIdle. The ANativeWindow reference is owned by the caller and
// outlives this object.
struct Presenter {
  VkInstance instance{};
  VkDebugUtilsMessengerEXT messenger{};
  VkSurfaceKHR surface{};
  VkPhysicalDevice physical{};
  VkDevice device{};
  VkQueue queue{};
  uint32_t family = VK_QUEUE_FAMILY_IGNORED;
  bool validation = false;
  std::string deviceName;
  uint32_t apiVersion = 0;
  uint32_t driverVersion = 0;

  VkSwapchainKHR swapchain{};
  VkFormat format = VK_FORMAT_UNDEFINED;
  VkColorSpaceKHR colorSpace = VK_COLOR_SPACE_SRGB_NONLINEAR_KHR;
  VkPresentModeKHR presentMode = VK_PRESENT_MODE_FIFO_KHR;
  VkExtent2D extent{};
  std::vector<VkImage> images;
  std::vector<VkImageView> views;
  std::vector<VkFramebuffer> framebuffers;
  std::vector<VkSemaphore> presentSemaphores;  // One per swapchain image.
  VkRenderPass renderPass{};
  VkCommandPool pool{};
  struct Slot {
    VkCommandBuffer command{};
    VkFence fence{};
    VkSemaphore acquireSemaphore{};
  };
  std::array<Slot, kFramesInFlight> slots{};
  v22present::PresentSemaphoreTracker imageTracker;
  v22present::FrameSlotTracker slotTracker{kFramesInFlight};

  uint64_t recreations = 0;
  uint64_t presentsAccepted = 0;
  uint64_t presentsSuboptimal = 0;
  uint64_t presentsOutOfDate = 0;
  uint64_t fenceWaits = 0;
  bool recreatePending = false;

  Presenter() = default;
  Presenter(const Presenter &) = delete;
  Presenter &operator=(const Presenter &) = delete;
  ~Presenter() { teardown(); }

  void createInstanceAndSurface(ANativeWindow *window) {
    VkApplicationInfo app{VK_STRUCTURE_TYPE_APPLICATION_INFO};
    app.pApplicationName = "V22 Android Vulkan Lab";
    app.apiVersion = VK_API_VERSION_1_2;
    std::vector<const char *> extensions = {
        VK_KHR_SURFACE_EXTENSION_NAME, VK_KHR_ANDROID_SURFACE_EXTENSION_NAME};
    uint32_t layerCount = 0;
    VK(vkEnumerateInstanceLayerProperties(&layerCount, nullptr));
    std::vector<VkLayerProperties> layers(layerCount);
    VK(vkEnumerateInstanceLayerProperties(&layerCount, layers.data()));
    const char *layer = "VK_LAYER_KHRONOS_validation";
    validation = std::any_of(layers.begin(), layers.end(), [layer](const auto &l) {
      return std::string(l.layerName) == layer;
    });
    VkDebugUtilsMessengerCreateInfoEXT debug{
        VK_STRUCTURE_TYPE_DEBUG_UTILS_MESSENGER_CREATE_INFO_EXT};
    debug.messageSeverity = VK_DEBUG_UTILS_MESSAGE_SEVERITY_ERROR_BIT_EXT |
                            VK_DEBUG_UTILS_MESSAGE_SEVERITY_WARNING_BIT_EXT;
    debug.messageType = 7;
    debug.pfnUserCallback = debugCallback();
    VkInstanceCreateInfo info{VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO};
    info.pApplicationInfo = &app;
    if (validation) {
      info.enabledLayerCount = 1;
      info.ppEnabledLayerNames = &layer;
      extensions.push_back(VK_EXT_DEBUG_UTILS_EXTENSION_NAME);
      info.pNext = &debug;
    }
    info.enabledExtensionCount = uint32_t(extensions.size());
    info.ppEnabledExtensionNames = extensions.data();
    VkInstance created{};
    VK(vkCreateInstance(&info, nullptr, &created));
    instance = created;
    if (validation) {
      auto create = reinterpret_cast<PFN_vkCreateDebugUtilsMessengerEXT>(
          vkGetInstanceProcAddr(instance, "vkCreateDebugUtilsMessengerEXT"));
      if (!create)
        throw std::runtime_error("Enabled debug messenger entry point unavailable");
      VkDebugUtilsMessengerEXT createdMessenger{};
      VK(create(instance, &debug, nullptr, &createdMessenger));
      messenger = createdMessenger;
    }
    // Surface first: queue selection below is conditioned on present support
    // for this exact surface (fixes the old probe-after-selection order).
    VkAndroidSurfaceCreateInfoKHR surfaceInfo{
        VK_STRUCTURE_TYPE_ANDROID_SURFACE_CREATE_INFO_KHR};
    surfaceInfo.window = window;
    VkSurfaceKHR createdSurface{};
    VK(vkCreateAndroidSurfaceKHR(instance, &surfaceInfo, nullptr, &createdSurface));
    surface = createdSurface;
  }

  static PFN_vkDebugUtilsMessengerCallbackEXT debugCallback() {
    // Reuse the engine core callback: it counts errors in validationErrors.
    return debug;
  }

  void selectDeviceAndQueue() {
    uint32_t count = 0;
    VK(vkEnumeratePhysicalDevices(instance, &count, nullptr));
    if (!count) throw std::runtime_error("BLOCKED: no Vulkan physical device");
    std::vector<VkPhysicalDevice> devices(count);
    VK(vkEnumeratePhysicalDevices(instance, &count, devices.data()));
    for (VkPhysicalDevice candidate : devices) {
      uint32_t extCount = 0;
      VK(vkEnumerateDeviceExtensionProperties(candidate, nullptr, &extCount, nullptr));
      std::vector<VkExtensionProperties> exts(extCount);
      VK(vkEnumerateDeviceExtensionProperties(candidate, nullptr, &extCount, exts.data()));
      const bool swapchainExt = std::any_of(
          exts.begin(), exts.end(), [](const VkExtensionProperties &e) {
            return std::string(e.extensionName) == VK_KHR_SWAPCHAIN_EXTENSION_NAME;
          });
      if (!swapchainExt) continue;
      uint32_t familyCount = 0;
      vkGetPhysicalDeviceQueueFamilyProperties(candidate, &familyCount, nullptr);
      std::vector<VkQueueFamilyProperties> families(familyCount);
      vkGetPhysicalDeviceQueueFamilyProperties(candidate, &familyCount, families.data());
      for (uint32_t i = 0; i < familyCount; ++i) {
        if (!(families[i].queueFlags & VK_QUEUE_GRAPHICS_BIT) ||
            families[i].queueCount == 0)
          continue;
        VkBool32 presentSupported = VK_FALSE;
        VK(vkGetPhysicalDeviceSurfaceSupportKHR(candidate, i, surface, &presentSupported));
        // present_supported is a hard requirement, never a log-only probe:
        // a queue that cannot present must not produce a PASS (old D1).
        if (presentSupported != VK_TRUE) continue;
        physical = candidate;
        family = i;
        VkPhysicalDeviceProperties props{};
        vkGetPhysicalDeviceProperties(physical, &props);
        deviceName = props.deviceName;
        apiVersion = props.apiVersion;
        driverVersion = props.driverVersion;
        return;
      }
    }
    throw std::runtime_error(
        "BLOCKED: no graphics queue with present support and VK_KHR_swapchain");
  }

  void createDevice() {
    float priority = 1.f;
    VkDeviceQueueCreateInfo queueInfo{VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO};
    queueInfo.queueFamilyIndex = family;
    queueInfo.queueCount = 1;
    queueInfo.pQueuePriorities = &priority;
    const char *extensions[] = {VK_KHR_SWAPCHAIN_EXTENSION_NAME};
    VkDeviceCreateInfo info{VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO};
    info.queueCreateInfoCount = 1;
    info.pQueueCreateInfos = &queueInfo;
    info.enabledExtensionCount = 1;
    info.ppEnabledExtensionNames = extensions;
    VkDevice created{};
    VK(vkCreateDevice(physical, &info, nullptr, &created));
    device = created;
    vkGetDeviceQueue(device, family, 0, &queue);
    VkCommandPoolCreateInfo poolInfo{VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO};
    poolInfo.queueFamilyIndex = family;
    poolInfo.flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
    VkCommandPool createdPool{};
    VK(vkCreateCommandPool(device, &poolInfo, nullptr, &createdPool));
    pool = createdPool;
    for (auto &slot : slots) {
      VkCommandBufferAllocateInfo alloc{VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO};
      alloc.commandPool = pool;
      alloc.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
      alloc.commandBufferCount = 1;
      VK(vkAllocateCommandBuffers(device, &alloc, &slot.command));
      VkFenceCreateInfo fenceInfo{VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
      fenceInfo.flags = VK_FENCE_CREATE_SIGNALED_BIT;  // First reuse waits pass.
      VkFence createdFence{};
      VK(vkCreateFence(device, &fenceInfo, nullptr, &createdFence));
      slot.fence = createdFence;
      VkSemaphoreCreateInfo semInfo{VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO};
      VkSemaphore createdSem{};
      VK(vkCreateSemaphore(device, &semInfo, nullptr, &createdSem));
      slot.acquireSemaphore = createdSem;
    }
  }

  void chooseFormatAndPresentMode() {
    uint32_t formatCount = 0;
    VK(vkGetPhysicalDeviceSurfaceFormatsKHR(physical, surface, &formatCount, nullptr));
    if (!formatCount) throw std::runtime_error("BLOCKED: surface offers no formats");
    std::vector<VkSurfaceFormatKHR> formats(formatCount);
    VK(vkGetPhysicalDeviceSurfaceFormatsKHR(physical, surface, &formatCount, formats.data()));
    // Single undefined entry means "any format"; pick the preferred one.
    if (formatCount == 1 && formats[0].format == VK_FORMAT_UNDEFINED) {
      format = VK_FORMAT_B8G8R8A8_SRGB;
      colorSpace = VK_COLOR_SPACE_SRGB_NONLINEAR_KHR;
    } else {
      const VkSurfaceFormatKHR preferred[] = {
          {VK_FORMAT_B8G8R8A8_SRGB, VK_COLOR_SPACE_SRGB_NONLINEAR_KHR},
          {VK_FORMAT_R8G8B8A8_SRGB, VK_COLOR_SPACE_SRGB_NONLINEAR_KHR},
          {VK_FORMAT_B8G8R8A8_UNORM, VK_COLOR_SPACE_SRGB_NONLINEAR_KHR},
          {VK_FORMAT_R8G8B8A8_UNORM, VK_COLOR_SPACE_SRGB_NONLINEAR_KHR}};
      std::vector<uint32_t> offered(formatCount), preference;
      for (uint32_t i = 0; i < formatCount; ++i) offered[i] = i;
      for (const auto &want : preferred)
        for (uint32_t i = 0; i < formatCount; ++i)
          if (formats[i].format == want.format &&
              formats[i].colorSpace == want.colorSpace)
            preference.push_back(i);
      uint32_t chosen = 0;
      if (!v22present::choosePreferred(offered, preference, &chosen))
        throw std::runtime_error("BLOCKED: no usable surface format");
      format = formats[chosen].format;
      colorSpace = formats[chosen].colorSpace;
    }
    uint32_t modeCount = 0;
    VK(vkGetPhysicalDeviceSurfacePresentModesKHR(physical, surface, &modeCount, nullptr));
    if (!modeCount) throw std::runtime_error("BLOCKED: surface offers no present modes");
    std::vector<VkPresentModeKHR> modes(modeCount);
    VK(vkGetPhysicalDeviceSurfacePresentModesKHR(physical, surface, &modeCount, modes.data()));
    std::vector<uint32_t> offered(modeCount);
    for (uint32_t i = 0; i < modeCount; ++i) offered[i] = uint32_t(modes[i]);
    uint32_t chosenMode = 0;
    // FIFO is guaranteed by the spec and paces the loop; prefer it for a
    // deterministic lab, then MAILBOX, then IMMEDIATE.
    if (!v22present::choosePreferred(
            offered,
            {VK_PRESENT_MODE_FIFO_KHR, VK_PRESENT_MODE_MAILBOX_KHR,
             VK_PRESENT_MODE_IMMEDIATE_KHR},
            &chosenMode))
      throw std::runtime_error("BLOCKED: no usable present mode");
    presentMode = VkPresentModeKHR(chosenMode);
  }

  // Creates (or recreates with oldSwapchain) the swapchain and its views,
  // framebuffers and per-image present semaphores. Returns false when the
  // surface currently has zero extent; the caller waits for resize/stop
  // instead of creating an invalid swapchain.
  bool createSwapchain(int64_t generation, uint32_t requestedWidth,
                       uint32_t requestedHeight) {
    VkSurfaceCapabilitiesKHR caps{};
    VK(vkGetPhysicalDeviceSurfaceCapabilitiesKHR(physical, surface, &caps));
    if (!(caps.supportedUsageFlags & VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT))
      throw std::runtime_error("BLOCKED: swapchain images lack COLOR_ATTACHMENT usage");
    const auto chosen = v22present::chooseExtent(
        {caps.currentExtent.width, caps.currentExtent.height},
        {caps.minImageExtent.width, caps.minImageExtent.height},
        {caps.maxImageExtent.width, caps.maxImageExtent.height},
        {requestedWidth, requestedHeight});
    if (chosen.width == 0 || chosen.height == 0) {
      logInfo("swapchain_zero_extent generation=%lld requested=%ux%u action=wait_resize",
              static_cast<long long>(generation), requestedWidth, requestedHeight);
      return false;
    }
    VkSwapchainCreateInfoKHR info{VK_STRUCTURE_TYPE_SWAPCHAIN_CREATE_INFO_KHR};
    info.surface = surface;
    info.minImageCount =
        v22present::chooseImageCount(caps.minImageCount, caps.maxImageCount,
                                     caps.minImageCount + 1);
    info.imageFormat = format;
    info.imageColorSpace = colorSpace;
    info.imageExtent = {chosen.width, chosen.height};
    info.imageArrayLayers = 1;
    info.imageUsage = VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT;
    info.imageSharingMode = VK_SHARING_MODE_EXCLUSIVE;
    info.preTransform = caps.currentTransform;
    info.compositeAlpha =
        (caps.supportedCompositeAlpha & VK_COMPOSITE_ALPHA_OPAQUE_BIT_KHR) ||
                caps.supportedCompositeAlpha == 0
            ? VK_COMPOSITE_ALPHA_OPAQUE_BIT_KHR
            : VkCompositeAlphaFlagBitsKHR(caps.supportedCompositeAlpha &
                                          ~(caps.supportedCompositeAlpha - 1));
    info.presentMode = presentMode;
    info.clipped = VK_TRUE;
    info.oldSwapchain = swapchain;  // VK_NULL_HANDLE on first creation.
    VkSwapchainKHR created{};
    VK(vkCreateSwapchainKHR(device, &info, nullptr, &created));

    // Presentation retirement (layer 4): the old swapchain, its views,
    // framebuffers and present semaphores are destroyed only after a
    // checked vkDeviceWaitIdle. Without VK_EXT_swapchain_maintenance1
    // present fences this does not prove the presentation engine released
    // every old image; it is the conservative ordering available here and
    // is logged as such. A submit fence alone would prove less.
    VkSwapchainKHR old = swapchain;
    std::vector<VkImageView> oldViews = std::move(views);
    std::vector<VkFramebuffer> oldFramebuffers = std::move(framebuffers);
    std::vector<VkSemaphore> oldPresentSemaphores = std::move(presentSemaphores);
    VkResult idle = VK_SUCCESS;
    if (old) {
      idle = vkDeviceWaitIdle(device);
      if (idle != VK_SUCCESS)
        logInfo("presentation_retirement generation=%lld wait_idle_result=%d "
                "warning=destroying_old_swapchain_after_failed_wait_idle",
                static_cast<long long>(generation), int(idle));
      imageTracker.retireAllAfterWaitIdle();
    }
    for (auto fb : oldFramebuffers)
      destroyHandle(fb, [this](VkFramebuffer h) { vkDestroyFramebuffer(device, h, nullptr); });
    for (auto view : oldViews)
      destroyHandle(view, [this](VkImageView h) { vkDestroyImageView(device, h, nullptr); });
    for (auto sem : oldPresentSemaphores)
      destroyHandle(sem, [this](VkSemaphore h) { vkDestroySemaphore(device, h, nullptr); });
    destroyHandle(old, [this](VkSwapchainKHR h) { vkDestroySwapchainKHR(device, h, nullptr); });
    if (old) {
      ++recreations;
      logInfo("presentation_retirement generation=%lld old_swapchain_destroyed=1 "
              "wait_idle_result=%d recreations=%llu evidence=wait_idle_then_destroy "
              "display=NOT_OBSERVED",
              static_cast<long long>(generation), int(idle),
              static_cast<unsigned long long>(recreations));
    }

    swapchain = created;
    extent = info.imageExtent;
    uint32_t imageCount = 0;
    VK(vkGetSwapchainImagesKHR(device, swapchain, &imageCount, nullptr));
    images.assign(imageCount, VK_NULL_HANDLE);
    VK(vkGetSwapchainImagesKHR(device, swapchain, &imageCount, images.data()));
    if (!renderPass) createRenderPass();
    views.assign(imageCount, VK_NULL_HANDLE);
    framebuffers.assign(imageCount, VK_NULL_HANDLE);
    presentSemaphores.assign(imageCount, VK_NULL_HANDLE);
    for (uint32_t i = 0; i < imageCount; ++i) {
      VkImageViewCreateInfo viewInfo{VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO};
      viewInfo.image = images[i];
      viewInfo.viewType = VK_IMAGE_VIEW_TYPE_2D;
      viewInfo.format = format;
      viewInfo.subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1};
      VK(vkCreateImageView(device, &viewInfo, nullptr, &views[i]));
      VkFramebufferCreateInfo fbInfo{VK_STRUCTURE_TYPE_FRAMEBUFFER_CREATE_INFO};
      fbInfo.renderPass = renderPass;
      fbInfo.attachmentCount = 1;
      fbInfo.pAttachments = &views[i];
      fbInfo.width = extent.width;
      fbInfo.height = extent.height;
      fbInfo.layers = 1;
      VK(vkCreateFramebuffer(device, &fbInfo, nullptr, &framebuffers[i]));
      VkSemaphoreCreateInfo semInfo{VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO};
      VK(vkCreateSemaphore(device, &semInfo, nullptr, &presentSemaphores[i]));
    }
    imageTracker.reset(imageCount);
    recreatePending = false;
    logInfo("swapchain_created generation=%lld extent=%ux%u images=%u format=%d "
            "present_mode=%d recreations=%llu",
            static_cast<long long>(generation), extent.width, extent.height,
            imageCount, int(format), int(presentMode),
            static_cast<unsigned long long>(recreations));
    return true;
  }

  void createRenderPass() {
    VkAttachmentDescription attachment{};
    attachment.format = format;
    attachment.samples = VK_SAMPLE_COUNT_1_BIT;
    attachment.loadOp = VK_ATTACHMENT_LOAD_OP_CLEAR;
    attachment.storeOp = VK_ATTACHMENT_STORE_OP_STORE;
    attachment.stencilLoadOp = VK_ATTACHMENT_LOAD_OP_DONT_CARE;
    attachment.stencilStoreOp = VK_ATTACHMENT_STORE_OP_DONT_CARE;
    attachment.initialLayout = VK_IMAGE_LAYOUT_UNDEFINED;
    attachment.finalLayout = VK_IMAGE_LAYOUT_PRESENT_SRC_KHR;
    VkAttachmentReference ref{0, VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL};
    VkSubpassDescription subpass{};
    subpass.pipelineBindPoint = VK_PIPELINE_BIND_POINT_GRAPHICS;
    subpass.colorAttachmentCount = 1;
    subpass.pColorAttachments = &ref;
    std::array<VkSubpassDependency, 2> deps{};
    deps[0].srcSubpass = VK_SUBPASS_EXTERNAL;
    deps[0].dstSubpass = 0;
    deps[0].srcStageMask = VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT;
    deps[0].dstStageMask = VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT;
    deps[0].srcAccessMask = 0;
    deps[0].dstAccessMask = VK_ACCESS_COLOR_ATTACHMENT_WRITE_BIT;
    deps[1].srcSubpass = 0;
    deps[1].dstSubpass = VK_SUBPASS_EXTERNAL;
    deps[1].srcStageMask = VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT;
    deps[1].dstStageMask = VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT;
    deps[1].srcAccessMask = VK_ACCESS_COLOR_ATTACHMENT_WRITE_BIT;
    deps[1].dstAccessMask = 0;
    VkRenderPassCreateInfo info{VK_STRUCTURE_TYPE_RENDER_PASS_CREATE_INFO};
    info.attachmentCount = 1;
    info.pAttachments = &attachment;
    info.subpassCount = 1;
    info.pSubpasses = &subpass;
    info.dependencyCount = uint32_t(deps.size());
    info.pDependencies = deps.data();
    VkRenderPass created{};
    VK(vkCreateRenderPass(device, &info, nullptr, &created));
    renderPass = created;
  }

  // Present loop. Runs until stop is requested for this generation or
  // maxFrames presents were accepted (maxFrames == 0 means unbounded).
  // onPassReached fires once after kPassFrames accepted presents.
  template <typename OnPass>
  void presentLoop(int64_t generation, uint32_t maxFrames, OnPass &&onPassReached) {
    uint32_t slotIndex = 0;
    bool passLogged = false;
    while (!stopRequested(generation)) {
      if (maxFrames != 0 && presentsAccepted >= maxFrames) break;
      if (gResizePending.exchange(false)) {
        recreatePending = true;
        logInfo("resize_pending generation=%lld requested=%ux%u",
                static_cast<long long>(generation), gPendingWidth.load(),
                gPendingHeight.load());
      }
      if (recreatePending || !swapchain) {
        if (!createSwapchain(generation, gPendingWidth.load(), gPendingHeight.load())) {
          std::this_thread::sleep_for(std::chrono::milliseconds(50));
          continue;
        }
      }
      Slot &slot = slots[slotIndex];
      // Layer 1 evidence for this slot's previous submit. This wait also
      // makes the slot's acquire semaphore / command buffer reusable; it
      // says nothing about presentation retirement of the presented image.
      VkResult fenceResult =
          vkWaitForFences(device, 1, &slot.fence, VK_TRUE, kFenceTimeoutNs);
      if (fenceResult != VK_SUCCESS)
        throw std::runtime_error("submit fence wait failed: " +
                                 std::to_string(fenceResult));
      ++fenceWaits;
      if (slotTracker.busy(slotIndex) &&
          !slotTracker.retireSlotAfterFenceWait(slotIndex))
        throw std::runtime_error("frame slot retirement state error");
      if (!slotTracker.acquireSlot(slotIndex))
        throw std::runtime_error("frame slot reuse before fence retirement");

      uint32_t imageIndex = 0;
      VkResult acquireResult = vkAcquireNextImageKHR(
          device, swapchain, kAcquireTimeoutNs, slot.acquireSemaphore,
          VK_NULL_HANDLE, &imageIndex);
      if (v22present::acquireTimedOut(acquireResult)) {
        slotTracker.retireSlotAfterFenceWait(slotIndex);
        continue;  // Re-check stop/resize; timeout is not a failure.
      }
      const auto acquireOutcome = v22present::classifyAcquireResult(acquireResult);
      const auto acquireAction =
          v22present::actionAfterAcquire(acquireOutcome, false);
      if (acquireAction == v22present::SwapchainAction::Recreate) {
        ++presentsOutOfDate;
        logInfo("acquire_result generation=%lld result=%d action=recreate",
                static_cast<long long>(generation), int(acquireResult));
        slotTracker.retireSlotAfterFenceWait(slotIndex);
        recreatePending = true;
        continue;
      }
      if (acquireAction == v22present::SwapchainAction::EndSession)
        throw std::runtime_error("vkAcquireNextImageKHR failed: " +
                                 std::to_string(acquireResult));
      if (!imageTracker.onAcquire(imageIndex))
        throw std::runtime_error("acquired image in illegal semaphore state");
      const bool acquireSuboptimal =
          acquireOutcome == v22present::PresentOutcome::AcceptedSuboptimal;

      // Record a clear-only frame. Early frames cycle colors; after the
      // pass threshold the color is steady magenta so a host screenshot
      // (external evidence) can verify presented pixels.
      VkClearValue clear{};
      if (presentsAccepted < kPassFrames) {
        static constexpr float kCycle[3][3] = {
            {1.f, 0.f, 0.f}, {0.f, 1.f, 0.f}, {0.f, 0.f, 1.f}};
        const auto &c = kCycle[presentsAccepted % 3];
        clear.color = {{c[0], c[1], c[2], 1.f}};
      } else {
        clear.color = {{1.f, 0.f, 1.f, 1.f}};  // Magenta marker.
      }
      VK(vkResetCommandBuffer(slot.command, 0));
      VkCommandBufferBeginInfo begin{VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
      begin.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
      VK(vkBeginCommandBuffer(slot.command, &begin));
      VkRenderPassBeginInfo pass{VK_STRUCTURE_TYPE_RENDER_PASS_BEGIN_INFO};
      pass.renderPass = renderPass;
      pass.framebuffer = framebuffers[imageIndex];
      pass.renderArea = {{0, 0}, extent};
      pass.clearValueCount = 1;
      pass.pClearValues = &clear;
      vkCmdBeginRenderPass(slot.command, &pass, VK_SUBPASS_CONTENTS_INLINE);
      vkCmdEndRenderPass(slot.command);
      VK(vkEndCommandBuffer(slot.command));

      if (!imageTracker.onSubmitSignalPresentSemaphore(imageIndex))
        throw std::runtime_error("present semaphore would be re-signaled "
                                 "before presentation retirement");
      VK(vkResetFences(device, 1, &slot.fence));
      VkPipelineStageFlags waitStage = VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT;
      VkSubmitInfo submit{VK_STRUCTURE_TYPE_SUBMIT_INFO};
      submit.waitSemaphoreCount = 1;
      submit.pWaitSemaphores = &slot.acquireSemaphore;
      submit.pWaitDstStageMask = &waitStage;
      submit.commandBufferCount = 1;
      submit.pCommandBuffers = &slot.command;
      submit.signalSemaphoreCount = 1;
      submit.pSignalSemaphores = &presentSemaphores[imageIndex];
      VK(vkQueueSubmit(queue, 1, &submit, slot.fence));

      VkPresentInfoKHR present{VK_STRUCTURE_TYPE_PRESENT_INFO_KHR};
      present.waitSemaphoreCount = 1;
      present.pWaitSemaphores = &presentSemaphores[imageIndex];
      present.swapchainCount = 1;
      present.pSwapchains = &swapchain;
      present.pImageIndices = &imageIndex;
      VkResult presentResult = vkQueuePresentKHR(queue, &present);
      const auto outcome = v22present::classifyPresentResult(presentResult);
      // Resize requests are consumed at the loop top; passing the flag here
      // as well would recreate the swapchain twice for one resize.
      const auto action = v22present::actionAfterPresent(outcome, false);
      if (outcome == v22present::PresentOutcome::Accepted ||
          outcome == v22present::PresentOutcome::AcceptedSuboptimal) {
        if (!imageTracker.onPresentAccepted(imageIndex))
          throw std::runtime_error("present semaphore state error");
        ++presentsAccepted;
        if (outcome == v22present::PresentOutcome::AcceptedSuboptimal)
          ++presentsSuboptimal;
      } else {
        // Rejected present: semaphore consumption is unknowable; recreation
        // after waitIdle is the only safe recovery (tracker poisoned).
        imageTracker.onPresentRejected(imageIndex);
        if (outcome == v22present::PresentOutcome::RecreateRequired)
          ++presentsOutOfDate;
      }
      if (presentsAccepted <= kPassFrames || presentsAccepted % 60 == 0)
        logInfo("present_frame generation=%lld frame=%llu image=%u "
                "present_result=%d submit_fence_waits=%llu display=NOT_OBSERVED",
                static_cast<long long>(generation),
                static_cast<unsigned long long>(presentsAccepted), imageIndex,
                int(presentResult),
                static_cast<unsigned long long>(fenceWaits));
      if (!passLogged && presentsAccepted >= kPassFrames) {
        passLogged = true;
        onPassReached();
      }
      if (action == v22present::SwapchainAction::Recreate || acquireSuboptimal) {
        recreatePending = true;
      } else if (action == v22present::SwapchainAction::EndSession) {
        throw std::runtime_error("vkQueuePresentKHR failed: " +
                                 std::to_string(presentResult));
      }
      slotIndex = (slotIndex + 1) % kFramesInFlight;
      if (presentMode == VK_PRESENT_MODE_IMMEDIATE_KHR)
        std::this_thread::sleep_for(std::chrono::milliseconds(16));
    }
  }

  // Checked waitIdle, then destroy swapchain resources, device, surface,
  // instance — in that order. The surface is destroyed only after the
  // device that presented to it is gone.
  void teardown() noexcept {
    if (!device && !instance) return;
    VkResult idle = VK_SUCCESS;
    if (device) {
      idle = vkDeviceWaitIdle(device);
      imageTracker.retireAllAfterWaitIdle();
    }
    for (auto fb : framebuffers)
      destroyHandle(fb, [this](VkFramebuffer h) { vkDestroyFramebuffer(device, h, nullptr); });
    for (auto view : views)
      destroyHandle(view, [this](VkImageView h) { vkDestroyImageView(device, h, nullptr); });
    for (auto sem : presentSemaphores)
      destroyHandle(sem, [this](VkSemaphore h) { vkDestroySemaphore(device, h, nullptr); });
    framebuffers.clear();
    views.clear();
    presentSemaphores.clear();
    destroyHandle(renderPass,
                  [this](VkRenderPass h) { vkDestroyRenderPass(device, h, nullptr); });
    destroyHandle(swapchain,
                  [this](VkSwapchainKHR h) { vkDestroySwapchainKHR(device, h, nullptr); });
    for (auto &slot : slots) {
      destroyHandle(slot.acquireSemaphore,
                    [this](VkSemaphore h) { vkDestroySemaphore(device, h, nullptr); });
      destroyHandle(slot.fence, [this](VkFence h) { vkDestroyFence(device, h, nullptr); });
    }
    destroyHandle(pool, [this](VkCommandPool h) { vkDestroyCommandPool(device, h, nullptr); });
    destroyHandle(device, [](VkDevice h) { vkDestroyDevice(h, nullptr); });
    destroyHandle(surface,
                  [this](VkSurfaceKHR h) { vkDestroySurfaceKHR(instance, h, nullptr); });
    if (messenger) {
      auto destroy = reinterpret_cast<PFN_vkDestroyDebugUtilsMessengerEXT>(
          vkGetInstanceProcAddr(instance, "vkDestroyDebugUtilsMessengerEXT"));
      if (destroy)
        destroyHandle(messenger, [this, destroy](VkDebugUtilsMessengerEXT h) {
          destroy(instance, h, nullptr);
        });
    }
    destroyHandle(instance, [](VkInstance h) { vkDestroyInstance(h, nullptr); });
    logInfo("session_teardown wait_idle_result=%d "
            "order=wait_idle,swapchain,device,surface,instance "
            "display=NOT_OBSERVED",
            int(idle));
  }
};

std::string runOffscreenDiagnostic(const std::string &shaders, int64_t generation) {
  ScopedCoreLog coreLog;
  constexpr uint32_t instances = 1000;
  Vulkan lab(instances, shaders, false, {},
             {VK_KHR_SURFACE_EXTENSION_NAME, VK_KHR_ANDROID_SURFACE_EXTENSION_NAME});
  const auto scene = makeScene(instances, 0x5eed);
  Push push{};
  push.zoom = 1.f;
  push.viewX = .75f;
  push.tick = 1;
  auto baseline = run(lab, scene, push, "cpu");
  compare(baseline, run(lab, scene, push, "fixed"));
  if (lab.countEnabled) compare(baseline, run(lab, scene, push, "count"));
  logInfo("offscreen_pass generation=%lld instances=%u visible=%zu paths=%s "
          "validation_enabled=%u device=%s",
          static_cast<long long>(generation), instances, baseline.ids.size(),
          lab.countEnabled ? "cpu,fixed,count" : "cpu,fixed",
          static_cast<unsigned>(lab.validation), lab.properties.deviceName);
  return lab.countEnabled ? "cpu,fixed,count" : "cpu,fixed";
}

}  // namespace

extern "C" JNIEXPORT jstring JNICALL
Java_org_vulkanexpert_lab_MainActivity_nativeStart(JNIEnv *env, jclass,
                                                   jobject surface,
                                                   jstring shaderPath,
                                                   jlong generation,
                                                   jint presentFrames) {
  const char *path = env->GetStringUTFChars(shaderPath, nullptr);
  if (!path) return nullptr;  // Preserve the pending JNI exception.
  std::string shaders(path);
  env->ReleaseStringUTFChars(shaderPath, path);
  // Window reference outlives the presenter (declared first, released last).
  std::unique_ptr<ANativeWindow, decltype(&ANativeWindow_release)> window(
      ANativeWindow_fromSurface(env, surface), ANativeWindow_release);
  if (!window) {
    if (env->ExceptionCheck()) return nullptr;
    return env->NewStringUTF("BLOCKED: Surface is no longer available");
  }
  gActiveGeneration.store(generation);
  gStopRequested.store(false);
  gResizePending.store(false);
  gPendingWidth.store(uint32_t(std::max(ANativeWindow_getWidth(window.get()), 0)));
  gPendingHeight.store(uint32_t(std::max(ANativeWindow_getHeight(window.get()), 0)));
  try {
    validationErrors = 0;
    Presenter presenter;
    presenter.createInstanceAndSurface(window.get());
    presenter.selectDeviceAndQueue();  // Throws unless present_supported.
    presenter.createDevice();
    presenter.chooseFormatAndPresentMode();
    logInfo("surface_probe generation=%lld width=%d height=%d present_supported=1 "
            "queue_family=%u api_version=%u driver_version=%u "
            "format=%d present_mode=%d validation_enabled=%u device=%s",
            static_cast<long long>(generation), ANativeWindow_getWidth(window.get()),
            ANativeWindow_getHeight(window.get()), presenter.family,
            presenter.deviceName.c_str(), presenter.apiVersion,
            presenter.driverVersion, int(presenter.format),
            int(presenter.presentMode), static_cast<unsigned>(presenter.validation));
    const std::string paths = runOffscreenDiagnostic(shaders, generation);
    if (validationErrors)
      throw std::runtime_error("Vulkan validation errors before present loop");
    presenter.presentLoop(generation, presentFrames > 0 ? uint32_t(presentFrames) : 0,
                          [&] {
                            logInfo("present_pass generation=%lld frames_accepted=%llu "
                                    "presents_suboptimal=%llu presents_out_of_date=%llu "
                                    "submit_fence_waits=%llu recreations=%llu paths=%s "
                                    "validation_enabled=%u validation_errors=%u "
                                    "display=NOT_OBSERVED",
                                    static_cast<long long>(generation),
                                    static_cast<unsigned long long>(presenter.presentsAccepted),
                                    static_cast<unsigned long long>(presenter.presentsSuboptimal),
                                    static_cast<unsigned long long>(presenter.presentsOutOfDate),
                                    static_cast<unsigned long long>(presenter.fenceWaits),
                                    static_cast<unsigned long long>(presenter.recreations),
                                    paths.c_str(),
                                    static_cast<unsigned>(presenter.validation),
                                    validationErrors);
                          });
    const uint64_t accepted = presenter.presentsAccepted;
    const uint64_t recreations = presenter.recreations;
    const uint64_t fenceWaits = presenter.fenceWaits;
    presenter.teardown();
    if (validationErrors)
      throw std::runtime_error("Vulkan validation errors during present session");
    logInfo("session_stopped generation=%lld frames_accepted=%llu "
            "submit_fence_waits=%llu recreations=%llu display=NOT_OBSERVED",
            static_cast<long long>(generation),
            static_cast<unsigned long long>(accepted),
            static_cast<unsigned long long>(fenceWaits),
            static_cast<unsigned long long>(recreations));
    if (accepted < kPassFrames)
      return env->NewStringUTF(
          "FAIL: present session ended before pass threshold; see logcat");
    return env->NewStringUTF(
        "PASS: offscreen content verified; swapchain present accepted "
        "(display NOT_OBSERVED)");
  } catch (const std::exception &failure) {
    __android_log_print(ANDROID_LOG_ERROR, Tag, "native_fail generation=%lld %s",
                        static_cast<long long>(generation), failure.what());
    return env->NewStringUTF("FAIL: Vulkan diagnostic did not pass; see logcat");
  }
}

extern "C" JNIEXPORT void JNICALL
Java_org_vulkanexpert_lab_MainActivity_nativeRequestStop(JNIEnv *, jclass,
                                                         jlong generation) {
  if (gActiveGeneration.load() == generation) gStopRequested.store(true);
}

extern "C" JNIEXPORT void JNICALL
Java_org_vulkanexpert_lab_MainActivity_nativeResize(JNIEnv *, jclass,
                                                    jlong generation, jint width,
                                                    jint height) {
  if (gActiveGeneration.load() != generation || width <= 0 || height <= 0) return;
  gPendingWidth.store(uint32_t(width));
  gPendingHeight.store(uint32_t(height));
  gResizePending.store(true);
}
