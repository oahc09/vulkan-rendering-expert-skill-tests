#pragma once

#include <algorithm>
#include <stdexcept>
#include <string>
#include <vector>
#include <vulkan/vulkan.h>

#define VK(call)                                                               \
  do {                                                                         \
    VkResult checked_result_ = (call);                                          \
    if (checked_result_ != VK_SUCCESS)                                          \
      throw std::runtime_error(std::string(#call) + ": " +                       \
                               std::to_string(checked_result_));                \
  } while (0)

// Adopt an output handle only when the Vulkan call succeeds.
#define VK_OWN(owner, label, fn, ...)                                           \
  do {                                                                         \
    decltype(owner) created{};                                                 \
    VK(fn(__VA_ARGS__, &created));                                             \
    owner = created;                                                           \
    acquired(label);                                                           \
  } while (0)

inline std::string hexDeviceUUID(const uint8_t (&bytes)[VK_UUID_SIZE]) {
  const char hex[] = "0123456789abcdef";
  std::string result;
  result.reserve(2 * VK_UUID_SIZE);
  for (uint8_t byte : bytes) {
    result += hex[byte >> 4];
    result += hex[byte & 15];
  }
  return result;
}

inline uint32_t selectQueueFamily(const std::vector<VkQueueFamilyProperties> &families,
                                  VkQueueFlags required, bool preferComputeOnly,
                                  bool requireTimestamps) {
  uint32_t first = VK_QUEUE_FAMILY_IGNORED;
  for (uint32_t index = 0; index < families.size(); ++index) {
    const auto &candidate = families[index];
    if (candidate.queueCount == 0 || (candidate.queueFlags & required) != required ||
        (requireTimestamps && candidate.timestampValidBits == 0))
      continue;
    if (first == VK_QUEUE_FAMILY_IGNORED)
      first = index;
    if (!preferComputeOnly || !(candidate.queueFlags & VK_QUEUE_GRAPHICS_BIT))
      return index;
  }
  return first;
}

struct InitAudit {
  void (*created)(const char *){};
  void (*destroyed)(const char *) noexcept{};
};

// Roots, queue submission and retirement are independent of graphics resources.
// Derived fixtures retire their work and release their resources before this
// owner destroys the command pool, device and instance.
struct VulkanContext {
  VkInstance instance{};
  VkDebugUtilsMessengerEXT messenger{};
  VkPhysicalDevice physical{};
  VkDevice device{};
  VkQueue queue{};
  uint32_t family{};
  VkQueueFamilyProperties queueProperties{};
  bool validation{};
  VkCommandPool pool{};
  VkCommandBuffer cb{};
  VkFence fence{};
  InitAudit initAudit;

  explicit VulkanContext(InitAudit audit = {}) : initAudit(audit) {}
  VulkanContext(const VulkanContext &) = delete;
  VulkanContext &operator=(const VulkanContext &) = delete;

  void acquired(const char *name) const {
    if (initAudit.created)
      initAudit.created(name);
  }

  void createInstance(const char *name, std::vector<const char *> extensions,
                      PFN_vkDebugUtilsMessengerCallbackEXT callback) {
    VkApplicationInfo app{VK_STRUCTURE_TYPE_APPLICATION_INFO};
    app.pApplicationName = name;
    app.apiVersion = VK_API_VERSION_1_2;
    VkInstanceCreateInfo info{VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO};
    info.pApplicationInfo = &app;
    uint32_t count = 0;
    VK(vkEnumerateInstanceLayerProperties(&count, nullptr));
    std::vector<VkLayerProperties> layers(count);
    VK(vkEnumerateInstanceLayerProperties(&count, layers.data()));
    const char *layer = "VK_LAYER_KHRONOS_validation";
    validation = std::any_of(layers.begin(), layers.end(), [layer](const auto &l) {
      return std::string(l.layerName) == layer;
    });
    VkDebugUtilsMessengerCreateInfoEXT debug{VK_STRUCTURE_TYPE_DEBUG_UTILS_MESSENGER_CREATE_INFO_EXT};
    debug.messageSeverity = VK_DEBUG_UTILS_MESSAGE_SEVERITY_ERROR_BIT_EXT |
                            VK_DEBUG_UTILS_MESSAGE_SEVERITY_WARNING_BIT_EXT;
    debug.messageType = 7;
    debug.pfnUserCallback = callback;
    if (validation) {
      info.enabledLayerCount = 1;
      info.ppEnabledLayerNames = &layer;
      extensions.push_back(VK_EXT_DEBUG_UTILS_EXTENSION_NAME);
      info.pNext = &debug;
    }
    info.enabledExtensionCount = uint32_t(extensions.size());
    info.ppEnabledExtensionNames = extensions.data();
    VK_OWN(instance, "instance", vkCreateInstance, &info, nullptr);
    if (validation) {
      auto create = reinterpret_cast<PFN_vkCreateDebugUtilsMessengerEXT>(
          vkGetInstanceProcAddr(instance, "vkCreateDebugUtilsMessengerEXT"));
      if (!create)
        throw std::runtime_error("Enabled debug messenger entry point is unavailable");
      VK_OWN(messenger, "debug_messenger", create, instance, &debug, nullptr);
    }
  }

  void selectDevice(const std::string &uuid, VkQueueFlags required,
                    bool preferComputeOnly = false, bool requireTimestamps = false) {
    uint32_t count = 0;
    VK(vkEnumeratePhysicalDevices(instance, &count, nullptr));
    if (!count)
      throw std::runtime_error("BLOCKED: no Vulkan device");
    std::vector<VkPhysicalDevice> devices(count);
    VK(vkEnumeratePhysicalDevices(instance, &count, devices.data()));
    if (!uuid.empty()) {
      auto matches = [&](VkPhysicalDevice device) {
        VkPhysicalDeviceIDProperties id{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_ID_PROPERTIES};
        VkPhysicalDeviceProperties2 query{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2};
        query.pNext = &id;
        vkGetPhysicalDeviceProperties2(device, &query);
        return hexDeviceUUID(id.deviceUUID) == uuid;
      };
      devices.erase(std::remove_if(devices.begin(), devices.end(),
                                  [&](VkPhysicalDevice d) { return !matches(d); }), devices.end());
      if (devices.size() != 1)
        throw std::runtime_error("BLOCKED: requested device UUID is absent or ambiguous");
    }
    for (auto device : devices) {
      vkGetPhysicalDeviceQueueFamilyProperties(device, &count, nullptr);
      std::vector<VkQueueFamilyProperties> families(count);
      vkGetPhysicalDeviceQueueFamilyProperties(device, &count, families.data());
      families.resize(count);
      const auto index = selectQueueFamily(families, required, preferComputeOnly, requireTimestamps);
      if (index != VK_QUEUE_FAMILY_IGNORED) {
        physical = device;
        family = index;
        queueProperties = families[index];
        return;
      }
    }
    throw std::runtime_error("BLOCKED: no queue for requested capabilities");
  }

  void createDevice(const VkPhysicalDeviceFeatures *features = nullptr,
                    const void *featureChain = nullptr) {
    float priority = 1.f;
    VkDeviceQueueCreateInfo qi{VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO};
    qi.queueFamilyIndex = family;
    qi.queueCount = 1;
    qi.pQueuePriorities = &priority;
    VkDeviceCreateInfo dc{VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO};
    dc.pNext = featureChain;
    dc.pEnabledFeatures = features;
    dc.queueCreateInfoCount = 1;
    dc.pQueueCreateInfos = &qi;
    VK_OWN(device, "device", vkCreateDevice, physical, &dc, nullptr);
    vkGetDeviceQueue(device, family, 0, &queue);
  }

  void createSubmissionObjects() {
    VkCommandPoolCreateInfo pc{VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO};
    pc.queueFamilyIndex = family;
    pc.flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
    VK_OWN(pool, "command_pool", vkCreateCommandPool, device, &pc, nullptr);
    VkCommandBufferAllocateInfo ca{VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO};
    ca.commandPool = pool;
    ca.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
    ca.commandBufferCount = 1;
    VK(vkAllocateCommandBuffers(device, &ca, &cb));
    acquired("command_buffer");
    VkFenceCreateInfo fc{VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
    VK_OWN(fence, "fence", vkCreateFence, device, &fc, nullptr);
  }

  template <typename Handle, typename Destroy>
  void dispose(Handle &handle, const char *name, Destroy destroy) noexcept {
    if (handle) {
      destroy(handle);
      handle = {};
      if (initAudit.destroyed)
        initAudit.destroyed(name);
    }
  }

  template <typename Parent, typename Handle, typename Destroy>
  void disposeChild(Parent parent, Handle &handle, const char *name,
                    Destroy destroy) noexcept {
    dispose(handle, name, [&](Handle h) { destroy(parent, h, nullptr); });
  }

  void begin() {
    VK(vkResetCommandBuffer(cb, 0));
    VkCommandBufferBeginInfo bi{VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    bi.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
    VK(vkBeginCommandBuffer(cb, &bi));
  }

  void submitCommands() {
    VK(vkEndCommandBuffer(cb));
    VK(vkResetFences(device, 1, &fence));
    VkSubmitInfo si{VK_STRUCTURE_TYPE_SUBMIT_INFO};
    si.commandBufferCount = 1;
    si.pCommandBuffers = &cb;
    VK(vkQueueSubmit(queue, 1, &si, fence));
  }

  void waitForSubmission() {
    VK(vkWaitForFences(device, 1, &fence, VK_TRUE, 30'000'000'000ull));
  }

  void submit() {
    submitCommands();
    waitForSubmission();
  }

  ~VulkanContext() {
    disposeChild(device, fence, "fence", vkDestroyFence);
    // The command buffer is freed implicitly with its pool; this only
    // balances the acquisition audit.
    dispose(cb, "command_buffer", [](VkCommandBuffer) {});
    disposeChild(device, pool, "command_pool", vkDestroyCommandPool);
    dispose(device, "device", [](VkDevice h) { vkDestroyDevice(h, nullptr); });
    if (messenger) {
      auto destroy = reinterpret_cast<PFN_vkDestroyDebugUtilsMessengerEXT>(
          vkGetInstanceProcAddr(instance, "vkDestroyDebugUtilsMessengerEXT"));
      disposeChild(instance, messenger, "debug_messenger", destroy);
    }
    dispose(instance, "instance", [](VkInstance h) { vkDestroyInstance(h, nullptr); });
  }
};
