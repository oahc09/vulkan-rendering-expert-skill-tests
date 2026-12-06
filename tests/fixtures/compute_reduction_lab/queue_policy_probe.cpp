#include "../engine_scale_lab/vulkan_context.h"

#include <iostream>

VkQueueFamilyProperties family(VkQueueFlags flags, uint32_t count, uint32_t bits) {
  VkQueueFamilyProperties properties{};
  properties.queueFlags = flags;
  properties.queueCount = count;
  properties.timestampValidBits = bits;
  return properties;
}

int main() {
  const auto graphics = VK_QUEUE_GRAPHICS_BIT;
  const auto compute = VK_QUEUE_COMPUTE_BIT;
  const auto unavailable = VK_QUEUE_FAMILY_IGNORED;
  if (selectQueueFamily({family(graphics, 1, 64)}, compute, true, false) != unavailable ||
      selectQueueFamily({family(compute, 0, 64)}, compute, true, false) != unavailable ||
      selectQueueFamily({family(compute, 1, 64)}, graphics | compute, false, false) != unavailable ||
      selectQueueFamily({family(graphics | compute, 1, 64), family(compute, 1, 64)},
                        compute, true, true) != 1 ||
      selectQueueFamily({family(graphics | compute, 1, 64), family(compute, 1, 0)},
                        compute, true, true) != 0 ||
      selectQueueFamily({family(compute, 1, 0)}, compute, true, true) != unavailable ||
      selectQueueFamily({family(compute, 1, 0)}, compute, true, false) != 0) {
    std::cerr << "FAIL: compute queue policy\n";
    return 1;
  }
  std::cout << "{\"status\":\"PASS\",\"queue_policy_cases\":7,\"device_execution\":\"NOT_RUN\"}\n";
}
