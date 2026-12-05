// Reuse the existing Vulkan context, buffer layout, submission and cleanup.
#define main engine_scale_lab_cli
#include "../engine_scale_lab/main.cpp"
#undef main

namespace {
constexpr uint32_t Segment = 128;
constexpr uint32_t InputCapacity = 100000;
constexpr uint32_t Guard = 0xdeadbeefu;

VkPipeline reductionPipeline(Vulkan &lab, uint32_t width) {
  const auto &limits = lab.properties.limits;
  if (width > limits.maxComputeWorkGroupSize[0] ||
      width > limits.maxComputeWorkGroupInvocations ||
      64 * sizeof(uint32_t) > limits.maxComputeSharedMemorySize)
    throw std::runtime_error("BLOCKED: reduction workgroup limits");
  VkSpecializationMapEntry entry{0, 0, sizeof(width)};
  VkSpecializationInfo info{1, &entry, sizeof(width), &width};
  return lab.compute("reduce.comp", &info);
}

void execute(Vulkan &lab, VkPipeline pipeline, uint32_t width, uint32_t count,
             uint32_t round, bool wrongReference) {
  auto *source = static_cast<Object *>(lab.buffers[0].map);
  auto *output = static_cast<Object *>(lab.buffers[1].map);
  const uint32_t groups = std::max(1u, (count + Segment - 1) / Segment);
  if (groups > lab.properties.limits.maxComputeWorkGroupCount[0])
    throw std::runtime_error("BLOCKED: reduction dispatch group limit");
  for (uint32_t i = 0; i < count; ++i)
    source[i].meta[0] = (i * 73u + 19u) & 1023u;
  for (uint32_t i = 0; i <= groups; ++i)
    output[i].meta[0] = Guard;

  Push push{};
  push.n = count;
  lab.begin();
  lab.barrier(VK_PIPELINE_STAGE_HOST_BIT, VK_ACCESS_HOST_WRITE_BIT,
              VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, VK_ACCESS_SHADER_READ_BIT |
                                                       VK_ACCESS_SHADER_WRITE_BIT);
  if (lab.timestamps) {
    vkCmdResetQueryPool(lab.cb, lab.queries, 0, 2);
    lab.stamp(0);
  }
  lab.bindCompute(pipeline, push, groups);
  if (lab.timestamps)
    lab.stamp(1);
  lab.barrier(VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, VK_ACCESS_SHADER_WRITE_BIT,
              VK_PIPELINE_STAGE_HOST_BIT, VK_ACCESS_HOST_READ_BIT);
  lab.submit();

  uint64_t total = 0;
  for (uint32_t group = 0; group < groups; ++group) {
    uint64_t expected = 0;
    for (uint32_t i = group * Segment; i < std::min(count, (group + 1) * Segment); ++i)
      expected += source[i].meta[0];
    if (wrongReference && group == 0)
      ++expected;
    if (output[group].meta[0] != expected)
      throw std::runtime_error("Reduction CPU reference mismatch");
    total += output[group].meta[0];
  }
  if (output[groups].meta[0] != Guard)
    throw std::runtime_error("Reduction output guard changed");
  std::cout << "{\"workgroup\":" << width << ",\"count\":" << count
            << ",\"groups\":" << groups << ",\"round\":" << round
            << ",\"total\":" << total << ",\"reference\":\"PASS\"";
  if (round == 0) {
    std::cout << ",\"segment_sums\":[";
    for (uint32_t group = 0; group < groups; ++group)
      std::cout << (group ? "," : "") << output[group].meta[0];
    std::cout << "]";
  }
  if (lab.timestamps) {
    uint64_t ticks[2][2]{};
    VK(vkGetQueryPoolResults(lab.device, lab.queries, 0, 2, sizeof(ticks),
                             ticks, sizeof(ticks[0]),
                             VK_QUERY_RESULT_64_BIT | VK_QUERY_RESULT_WITH_AVAILABILITY_BIT));
    if (!ticks[0][1] || !ticks[1][1])
      throw std::runtime_error("Reduction timestamp unavailable");
    std::cout << ",\"ticks\":[" << ticks[0][0] << "," << ticks[1][0] << "]";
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
    Vulkan lab(InputCapacity, argv[1], false, argv[2]);
    VkPhysicalDeviceSubgroupProperties subgroup{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_SUBGROUP_PROPERTIES};
    VkPhysicalDeviceProperties2 properties{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2};
    properties.pNext = &subgroup;
    vkGetPhysicalDeviceProperties2(lab.physical, &properties);
    std::cout << "{\"subgroup_size\":" << subgroup.subgroupSize
              << ",\"subgroup_supported_stages\":" << subgroup.supportedStages
              << ",\"subgroup_supported_operations\":" << subgroup.supportedOperations
              << ",\"subgroup_used\":false}\n";
    const auto a = reductionPipeline(lab, 32);
    const auto b = reductionPipeline(lab, 64);
    if (mode == "timing") {
      if (!lab.timestamps)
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
