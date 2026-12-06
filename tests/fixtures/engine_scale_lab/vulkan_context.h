#pragma once

#include <stdexcept>
#include <string>
#include <vulkan/vulkan.h>

#define VK(call)                                                               \
  do {                                                                         \
    VkResult checked_result_ = (call);                                          \
    if (checked_result_ != VK_SUCCESS)                                          \
      throw std::runtime_error(std::string(#call) + ": " +                       \
                               std::to_string(checked_result_));                \
  } while (0)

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

  void submit() {
    VK(vkEndCommandBuffer(cb));
    VK(vkResetFences(device, 1, &fence));
    VkSubmitInfo si{VK_STRUCTURE_TYPE_SUBMIT_INFO};
    si.commandBufferCount = 1;
    si.pCommandBuffers = &cb;
    VK(vkQueueSubmit(queue, 1, &si, fence));
    VK(vkWaitForFences(device, 1, &fence, VK_TRUE, 30'000'000'000ull));
  }

  ~VulkanContext() {
    disposeChild(device, fence, "fence", vkDestroyFence);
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
