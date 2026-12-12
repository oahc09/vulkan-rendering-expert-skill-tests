#include "../engine_scale_lab/vulkan_context.h"

#include <array>
#include <atomic>
#include <chrono>
#include <fstream>
#include <iostream>

namespace {
constexpr uint32_t Segment = 128;
constexpr uint32_t InputCapacity = 100000;
constexpr uint32_t Guard = 0xdeadbeefu;
std::atomic_uint32_t validationErrors{0};

VKAPI_ATTR VkBool32 VKAPI_CALL
debug(VkDebugUtilsMessageSeverityFlagBitsEXT severity, VkDebugUtilsMessageTypeFlagsEXT,
      const VkDebugUtilsMessengerCallbackDataEXT *data, void *) {
  if (severity >= VK_DEBUG_UTILS_MESSAGE_SEVERITY_ERROR_BIT_EXT)
    ++validationErrors;
  std::cerr << "VALIDATION: " << data->pMessage << "\n";
  return VK_FALSE;
}

struct Storage {
  VkBuffer buffer{};
  VkDeviceMemory memory{};
  void *mapped{};
};

struct ReductionContext : VulkanContext {
  VkPhysicalDeviceProperties properties{};
  std::array<Storage, 2> buffers{};
  VkDescriptorSetLayout setLayout{};
  VkDescriptorPool descriptors{};
  VkDescriptorSet set{};
  VkPipelineLayout layout{};
  VkShaderModule shader{};
  std::array<VkPipeline, 2> pipelines{};
  VkQueryPool queries{};
  uint32_t timestampBits{};

  ReductionContext(const std::string &directory, const std::string &uuid, bool timing) {
    try {
      createInstance("Compute Reduction Lab", {}, debug);
      selectDevice(uuid, VK_QUEUE_COMPUTE_BIT, true, timing);
      vkGetPhysicalDeviceProperties(physical, &properties);
      if (properties.apiVersion < VK_API_VERSION_1_2)
        throw std::runtime_error("BLOCKED: reduction requires Vulkan 1.2");
      createDevice();
      createSubmissionObjects();
      initializeReduction(directory);
    } catch (...) {
      releaseResources();
      throw;
    }
  }

  void createStorage(Storage &storage, VkDeviceSize size) {
    if (size > properties.limits.maxStorageBufferRange)
      throw std::runtime_error("BLOCKED: reduction storage range");
    VkBufferCreateInfo info{VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO};
    info.size = size;
    info.usage = VK_BUFFER_USAGE_STORAGE_BUFFER_BIT;
    VK_OWN(storage.buffer, "reduction_buffer", vkCreateBuffer, device, &info, nullptr);
    VkMemoryRequirements requirement{};
    vkGetBufferMemoryRequirements(device, storage.buffer, &requirement);
    VkPhysicalDeviceMemoryProperties memory{};
    vkGetPhysicalDeviceMemoryProperties(physical, &memory);
    constexpr auto flags = VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT;
    uint32_t type = 0;
    while (type < memory.memoryTypeCount &&
           (!(requirement.memoryTypeBits & (1u << type)) ||
            (memory.memoryTypes[type].propertyFlags & flags) != flags))
      ++type;
    if (type == memory.memoryTypeCount)
      throw std::runtime_error("BLOCKED: reduction coherent mapped storage unavailable");
    VkMemoryAllocateInfo allocation{VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO};
    allocation.allocationSize = requirement.size;
    allocation.memoryTypeIndex = type;
    VK_OWN(storage.memory, "reduction_memory", vkAllocateMemory, device, &allocation, nullptr);
    VK(vkBindBufferMemory(device, storage.buffer, storage.memory, 0));
    VK_OWN(storage.mapped, "reduction_mapping", vkMapMemory, device, storage.memory, 0, size, 0);
  }

  void initializeReduction(const std::string &directory) {
    constexpr size_t OutputCapacity = (InputCapacity + Segment - 1) / Segment + 1;
    const std::array<VkDeviceSize, 2> sizes{
        InputCapacity * sizeof(uint32_t), OutputCapacity * sizeof(uint32_t)};
    for (size_t i = 0; i < buffers.size(); ++i)
      createStorage(buffers[i], sizes[i]);
    std::array<VkDescriptorSetLayoutBinding, 2> bindings{};
    for (uint32_t i = 0; i < bindings.size(); ++i)
      bindings[i] = {i, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 1, VK_SHADER_STAGE_COMPUTE_BIT, nullptr};
    VkDescriptorSetLayoutCreateInfo setInfo{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO};
    setInfo.bindingCount = uint32_t(bindings.size());
    setInfo.pBindings = bindings.data();
    VK_OWN(setLayout, "reduction_set_layout", vkCreateDescriptorSetLayout, device, &setInfo, nullptr);
    VkDescriptorPoolSize poolSize{VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 2};
    VkDescriptorPoolCreateInfo poolInfo{VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO};
    poolInfo.maxSets = 1;
    poolInfo.poolSizeCount = 1;
    poolInfo.pPoolSizes = &poolSize;
    VK_OWN(descriptors, "reduction_descriptors", vkCreateDescriptorPool, device, &poolInfo, nullptr);
    VkDescriptorSetAllocateInfo setAllocation{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO};
    setAllocation.descriptorPool = descriptors;
    setAllocation.descriptorSetCount = 1;
    setAllocation.pSetLayouts = &setLayout;
    VK(vkAllocateDescriptorSets(device, &setAllocation, &set));
    std::array<VkDescriptorBufferInfo, 2> bufferInfo{};
    std::array<VkWriteDescriptorSet, 2> writes{};
    for (uint32_t i = 0; i < writes.size(); ++i) {
      bufferInfo[i] = {buffers[i].buffer, 0, sizes[i]};
      writes[i] = {VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET};
      writes[i].dstSet = set;
      writes[i].dstBinding = i;
      writes[i].descriptorCount = 1;
      writes[i].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
      writes[i].pBufferInfo = &bufferInfo[i];
    }
    vkUpdateDescriptorSets(device, uint32_t(writes.size()), writes.data(), 0, nullptr);
    VkPushConstantRange push{VK_SHADER_STAGE_COMPUTE_BIT, 0, sizeof(uint32_t)};
    VkPipelineLayoutCreateInfo layoutInfo{VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO};
    layoutInfo.setLayoutCount = 1;
    layoutInfo.pSetLayouts = &setLayout;
    layoutInfo.pushConstantRangeCount = 1;
    layoutInfo.pPushConstantRanges = &push;
    VK_OWN(layout, "reduction_layout", vkCreatePipelineLayout, device, &layoutInfo, nullptr);

    std::ifstream input(directory + "/reduce.comp.spv", std::ios::binary | std::ios::ate);
    const std::streamoff size = input.tellg();
    if (size <= 0 || size % 4 != 0)
      throw std::runtime_error("Missing or malformed reduction SPIR-V");
    std::vector<uint32_t> words(static_cast<size_t>(size) / sizeof(uint32_t));
    input.seekg(0);
    if (!input.read(reinterpret_cast<char *>(words.data()), size))
      throw std::runtime_error("Cannot read reduction SPIR-V");
    VkShaderModuleCreateInfo module{VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO};
    module.codeSize = size_t(size);
    module.pCode = words.data();
    VK_OWN(shader, "reduction_shader", vkCreateShaderModule, device, &module, nullptr);
    createPipeline(pipelines[0], 32);
    createPipeline(pipelines[1], 64);
    disposeChild(device, shader, "reduction_shader", vkDestroyShaderModule);
    timestampBits = queueProperties.timestampValidBits;
    if (timestampBits) {
      VkQueryPoolCreateInfo query{VK_STRUCTURE_TYPE_QUERY_POOL_CREATE_INFO};
      query.queryType = VK_QUERY_TYPE_TIMESTAMP;
      query.queryCount = 2;
      VK_OWN(queries, "reduction_queries", vkCreateQueryPool, device, &query, nullptr);
    }
  }

  void createPipeline(VkPipeline &pipeline, uint32_t width) {
    const auto &limits = properties.limits;
    if (width > limits.maxComputeWorkGroupSize[0] ||
        width > limits.maxComputeWorkGroupInvocations ||
        64 * sizeof(uint32_t) > limits.maxComputeSharedMemorySize)
      throw std::runtime_error("BLOCKED: reduction workgroup limits");
    VkSpecializationMapEntry entry{0, 0, sizeof(width)};
    VkSpecializationInfo specialization{1, &entry, sizeof(width), &width};
    VkComputePipelineCreateInfo info{VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO};
    info.stage = {VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO};
    info.stage.stage = VK_SHADER_STAGE_COMPUTE_BIT;
    info.stage.module = shader;
    info.stage.pName = "main";
    info.stage.pSpecializationInfo = &specialization;
    info.layout = layout;
    VK(vkCreateComputePipelines(device, VK_NULL_HANDLE, 1, &info, nullptr, &pipeline));
  }

  void barrier(VkPipelineStageFlags src, VkAccessFlags access, VkPipelineStageFlags dst,
               VkAccessFlags destination) {
    VkMemoryBarrier dependency{VK_STRUCTURE_TYPE_MEMORY_BARRIER};
    dependency.srcAccessMask = access;
    dependency.dstAccessMask = destination;
    vkCmdPipelineBarrier(cb, src, dst, 0, 1, &dependency, 0, nullptr, 0, nullptr);
  }

  void releaseResources() noexcept {
    if (!device)
      return;
    vkDeviceWaitIdle(device);
    disposeChild(device, queries, "reduction_queries", vkDestroyQueryPool);
    for (auto &pipeline : pipelines)
      disposeChild(device, pipeline, "reduction_pipeline", vkDestroyPipeline);
    disposeChild(device, shader, "reduction_shader", vkDestroyShaderModule);
    disposeChild(device, layout, "reduction_layout", vkDestroyPipelineLayout);
    disposeChild(device, descriptors, "reduction_descriptors", vkDestroyDescriptorPool);
    disposeChild(device, setLayout, "reduction_set_layout", vkDestroyDescriptorSetLayout);
    for (auto &storage : buffers) {
      dispose(storage.mapped, "reduction_mapping", [&](void *) { vkUnmapMemory(device, storage.memory); });
      disposeChild(device, storage.buffer, "reduction_buffer", vkDestroyBuffer);
      disposeChild(device, storage.memory, "reduction_memory", vkFreeMemory);
    }
  }
  ~ReductionContext() { releaseResources(); }
};

void execute(ReductionContext &lab, VkPipeline pipeline, uint32_t width, uint32_t count,
             uint32_t round, bool wrongReference) {
  auto *source = static_cast<uint32_t *>(lab.buffers[0].mapped);
  auto *output = static_cast<uint32_t *>(lab.buffers[1].mapped);
  const uint32_t groups = std::max(1u, (count + Segment - 1) / Segment);
  if (groups > lab.properties.limits.maxComputeWorkGroupCount[0])
    throw std::runtime_error("BLOCKED: reduction dispatch group limit");
  for (uint32_t i = 0; i < count; ++i)
    source[i] = (i * 73u + 19u) & 1023u;
  for (uint32_t i = 0; i <= groups; ++i)
    output[i] = Guard;

  // The host window encloses recording, submission and the observed fence
  // completion; replay rejects GPU intervals longer than it.
  const auto hostStart = std::chrono::steady_clock::now();
  lab.begin();
  lab.barrier(VK_PIPELINE_STAGE_HOST_BIT, VK_ACCESS_HOST_WRITE_BIT,
              VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, VK_ACCESS_SHADER_READ_BIT |
                                                       VK_ACCESS_SHADER_WRITE_BIT);
  if (lab.queries) {
    vkCmdResetQueryPool(lab.cb, lab.queries, 0, 2);
    vkCmdWriteTimestamp(lab.cb, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, lab.queries, 0);
  }
  vkCmdBindPipeline(lab.cb, VK_PIPELINE_BIND_POINT_COMPUTE, pipeline);
  vkCmdBindDescriptorSets(lab.cb, VK_PIPELINE_BIND_POINT_COMPUTE, lab.layout, 0, 1, &lab.set, 0, nullptr);
  vkCmdPushConstants(lab.cb, lab.layout, VK_SHADER_STAGE_COMPUTE_BIT, 0, sizeof(count), &count);
  vkCmdDispatch(lab.cb, groups, 1, 1);
  if (lab.queries)
    vkCmdWriteTimestamp(lab.cb, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, lab.queries, 1);
  lab.barrier(VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, VK_ACCESS_SHADER_WRITE_BIT,
              VK_PIPELINE_STAGE_HOST_BIT, VK_ACCESS_HOST_READ_BIT);
  lab.submit();
  const auto hostEnd = std::chrono::steady_clock::now();

  uint64_t total = 0;
  for (uint32_t group = 0; group < groups; ++group) {
    uint64_t expected = 0;
    for (uint32_t i = group * Segment; i < std::min(count, (group + 1) * Segment); ++i)
      expected += (i * 73u + 19u) & 1023u;
    if (wrongReference && group == 0)
      ++expected;
    if (output[group] != expected)
      throw std::runtime_error("Reduction CPU reference mismatch");
    total += output[group];
  }
  if (output[groups] != Guard)
    throw std::runtime_error("Reduction output guard changed");
  std::cout << "{\"workgroup\":" << width << ",\"count\":" << count
            << ",\"groups\":" << groups << ",\"round\":" << round
            << ",\"total\":" << total << ",\"reference\":\"PASS\"";
  if (round == 0) {
    std::cout << ",\"segment_sums\":[";
    for (uint32_t group = 0; group < groups; ++group)
      std::cout << (group ? "," : "") << output[group];
    std::cout << "]";
  }
  if (lab.queries) {
    uint64_t ticks[2][2]{};
    VK(vkGetQueryPoolResults(lab.device, lab.queries, 0, 2, sizeof(ticks),
                             ticks, sizeof(ticks[0]),
                             VK_QUERY_RESULT_64_BIT | VK_QUERY_RESULT_WITH_AVAILABILITY_BIT));
    if (!ticks[0][1] || !ticks[1][1])
      throw std::runtime_error("Reduction timestamp unavailable");
    const auto hostNs = [](std::chrono::steady_clock::time_point time) {
      return std::chrono::duration_cast<std::chrono::nanoseconds>(
                 time.time_since_epoch())
          .count();
    };
    std::cout << ",\"ticks\":[" << ticks[0][0] << "," << ticks[1][0]
              << "],\"available\":[" << ticks[0][1] << "," << ticks[1][1]
              << "],\"queue_index\":0"
              << ",\"host_start_ns\":" << hostNs(hostStart)
              << ",\"host_end_ns\":" << hostNs(hostEnd);
  }
  std::cout << "}\n";
}
} // namespace

int main(int argc, char **argv) {
  if (argc != 4)
    return 64;
  const std::string mode = argv[3];
  if (mode != "check" && mode != "timing" && mode != "wrong-reference")
    return 64;
  try {
    ReductionContext lab(argv[1], argv[2], mode == "timing");
    VkPhysicalDeviceSubgroupProperties subgroup{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_SUBGROUP_PROPERTIES};
    VkPhysicalDeviceDriverProperties driver{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_DRIVER_PROPERTIES};
    VkPhysicalDeviceIDProperties id{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_ID_PROPERTIES};
    id.pNext = &driver;
    driver.pNext = &subgroup;
    VkPhysicalDeviceProperties2 properties{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2};
    properties.pNext = &id;
    vkGetPhysicalDeviceProperties2(lab.physical, &properties);
    std::cout << "{\"device\":\"" << lab.properties.deviceName
              << "\",\"validation\":" << lab.validation << "}\n";
    std::cout << "{\"capability_snapshot\":{\"execution_path\":\"compute-only\",\"device_uuid\":\""
              << hexDeviceUUID(id.deviceUUID) << "\",\"driver_id\":" << driver.driverID
              << ",\"driver_version\":" << lab.properties.driverVersion
              << ",\"api_version\":" << lab.properties.apiVersion
              << ",\"queue_family\":" << lab.family
              << ",\"queue_flags\":" << lab.queueProperties.queueFlags
              << ",\"queue_has_graphics\":"
              << ((lab.queueProperties.queueFlags & VK_QUEUE_GRAPHICS_BIT) ? "true" : "false")
              << ",\"storage_bindings\":2"
              << ",\"timestamp_valid_bits\":" << lab.timestampBits
              << ",\"timestamp_period_ns\":" << lab.properties.limits.timestampPeriod
              << ",\"timestamps_selected\":" << (lab.queries ? "true" : "false") << "}}\n";
    std::cout << "{\"subgroup_size\":" << subgroup.subgroupSize
              << ",\"subgroup_supported_stages\":" << subgroup.supportedStages
              << ",\"subgroup_supported_operations\":" << subgroup.supportedOperations
              << ",\"subgroup_used\":false}\n";
    const auto a = lab.pipelines[0];
    const auto b = lab.pipelines[1];
    if (mode == "timing") {
      if (!lab.queries)
        throw std::runtime_error("BLOCKED: selected queue lacks timestamps");
      for (uint32_t round = 1; round <= 3; ++round) {
        const bool flip = (round % 2 == 0);
        for (uint32_t sample = 0; sample < 34; ++sample)
          execute(lab, flip ? b : a, flip ? 64 : 32, 65537, round, false);
        for (uint32_t sample = 0; sample < 34; ++sample)
          execute(lab, flip ? a : b, flip ? 32 : 64, 65537, round, false);
      }
    } else {
      for (uint32_t count : {0u, 1u, 127u, 128u, 129u, 997u}) {
        execute(lab, a, 32, count, 0, mode == "wrong-reference");
        execute(lab, b, 64, count, 0, false);
      }
    }
    if (validationErrors)
      throw std::runtime_error("Validation errors in reduction");
    std::cout << "{\"status\":\"PASS\",\"mode\":\"" << mode << "\"}\n";
    return 0;
  } catch (const std::exception &error) {
    std::cerr << "FAIL: " << error.what() << "\n";
    return 1;
  }
}
