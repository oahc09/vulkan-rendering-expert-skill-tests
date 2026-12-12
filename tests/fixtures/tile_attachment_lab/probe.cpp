// SPDX-License-Identifier: MIT
#include "../engine_scale_lab/vulkan_context.h"
#include <array>
#include <atomic>
#include <chrono>
#include <filesystem>
#include <fstream>
#include <iostream>

namespace {
constexpr VkExtent2D Extent{65, 49};
constexpr VkFormat Format = VK_FORMAT_R8G8B8A8_UNORM;
constexpr VkDeviceSize ImageBytes = Extent.width * Extent.height * 4;
std::atomic_uint32_t validationErrors{0};

VKAPI_ATTR VkBool32 VKAPI_CALL debug(VkDebugUtilsMessageSeverityFlagBitsEXT severity,
                                    VkDebugUtilsMessageTypeFlagsEXT,
                                    const VkDebugUtilsMessengerCallbackDataEXT *message, void *) {
  if (severity >= VK_DEBUG_UTILS_MESSAGE_SEVERITY_ERROR_BIT_EXT)
    ++validationErrors;
  std::cerr << message->pMessage << '\n';
  return VK_FALSE;
}

struct Image {
  VkImage image{};
  VkDeviceMemory memory{};
  VkImageView view{};
};

struct Lab : VulkanContext {
  VkPhysicalDeviceProperties properties{};
  Image source, output;
  VkBuffer readback{};
  VkDeviceMemory readMemory{};
  void *mapped{};
  VkSampler sampler{};
  VkDescriptorSetLayout setLayout{};
  VkDescriptorPool descriptors{};
  VkDescriptorSet set{};
  VkPipelineLayout layout{};
  VkRenderPass producerPass{}, consumerPass{};
  VkFramebuffer producerFrame{}, consumerFrame{};
  VkPipeline producer{}, consumer{};
  VkQueryPool query{};
  bool inputSupported{}, input{}, keepIntermediate{}, creationFallback{};

  Lab(const std::string &uuid, const std::filesystem::path &shaders, const std::string &mode) {
    try {
      createInstance("Attachment Access Lab", {}, debug);
      selectDevice(uuid, VK_QUEUE_GRAPHICS_BIT, false, true);
      vkGetPhysicalDeviceProperties(physical, &properties);
      inputSupported = supportsImage(VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT | VK_IMAGE_USAGE_INPUT_ATTACHMENT_BIT)
                       && properties.limits.maxPerStageDescriptorInputAttachments > 0
                       && properties.limits.maxDescriptorSetInputAttachments > 0;
      input = inputSupported && (mode == "auto" || mode == "input-store");
      keepIntermediate = !input || mode == "input-store";
      const auto sourceUsage = VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT |
                              (input ? VK_IMAGE_USAGE_INPUT_ATTACHMENT_BIT : VK_IMAGE_USAGE_SAMPLED_BIT);
      const auto outputUsage = VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT | VK_IMAGE_USAGE_TRANSFER_SRC_BIT;
      if (properties.apiVersion < VK_API_VERSION_1_2 || !supportsImage(sourceUsage) || !supportsImage(outputUsage))
        throw std::runtime_error("BLOCKED: Vulkan 1.2 and RGBA8 attachment usage required");
      createDevice();
      createSubmissionObjects();
      try {
        createPath(shaders);
      } catch (...) {
        if (!input)
          throw;
        // Creation-time failure of the input-attachment path falls back to
        // the sampled path; the capability-layer decision is unchanged and
        // the fallback is reported in the info row, never silent.
        release();
        input = false;
        keepIntermediate = true;
        creationFallback = true;
        createPath(shaders);
      }
    } catch (...) {
      release();
      throw;
    }
  }

  void createPath(const std::filesystem::path &shaders) {
    const auto sourceUsage = VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT |
                             (input ? VK_IMAGE_USAGE_INPUT_ATTACHMENT_BIT
                                    : VK_IMAGE_USAGE_SAMPLED_BIT);
    const auto outputUsage = VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT |
                             VK_IMAGE_USAGE_TRANSFER_SRC_BIT;
    createImage(source, sourceUsage);
    createImage(output, outputUsage);
    createReadback();
    createDescriptors();
    if (input) {
      producerPass = makePass(true, false);
      producerFrame = makeFrame(producerPass, {source.view, output.view});
    } else {
      producerPass = makePass(false, false);
      producerFrame = makeFrame(producerPass, {source.view});
      consumerPass = makePass(false, true);
      consumerFrame = makeFrame(consumerPass, {output.view});
    }
    producer = makePipeline(shaders, "producer.spv", producerPass, 0);
    consumer = makePipeline(shaders, input ? "input.spv" : "sampled.spv",
                            input ? producerPass : consumerPass, input ? 1 : 0);
    VkQueryPoolCreateInfo info{VK_STRUCTURE_TYPE_QUERY_POOL_CREATE_INFO};
    info.queryType = VK_QUERY_TYPE_TIMESTAMP;
    info.queryCount = 2;
    VK_OWN(query, "timestamps", vkCreateQueryPool, device, &info, nullptr);
  }

  bool supportsImage(VkImageUsageFlags usage) const {
    VkImageFormatProperties supported{};
    VkResult result = vkGetPhysicalDeviceImageFormatProperties(
        physical, Format, VK_IMAGE_TYPE_2D, VK_IMAGE_TILING_OPTIMAL, usage, 0, &supported);
    if (result == VK_ERROR_FORMAT_NOT_SUPPORTED)
      return false;
    VK(result);
    return supported.maxExtent.width >= Extent.width && supported.maxExtent.height >= Extent.height
           && (supported.sampleCounts & VK_SAMPLE_COUNT_1_BIT);
  }

  VkDeviceMemory allocate(VkMemoryRequirements requirement, VkMemoryPropertyFlags flags) {
    VkPhysicalDeviceMemoryProperties memory{};
    vkGetPhysicalDeviceMemoryProperties(physical, &memory);
    for (uint32_t type = 0; type < memory.memoryTypeCount; ++type) {
      if ((requirement.memoryTypeBits & (1u << type)) &&
          (memory.memoryTypes[type].propertyFlags & flags) == flags) {
        VkMemoryAllocateInfo info{VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO};
        info.allocationSize = requirement.size;
        info.memoryTypeIndex = type;
        VkDeviceMemory result{};
        VK(vkAllocateMemory(device, &info, nullptr, &result));
        return result;
      }
    }
    throw std::runtime_error("BLOCKED: required memory type unavailable");
  }

  void createImage(Image &image, VkImageUsageFlags usage) {
    VkImageCreateInfo info{VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO};
    info.imageType = VK_IMAGE_TYPE_2D;
    info.format = Format;
    info.extent = {Extent.width, Extent.height, 1};
    info.mipLevels = info.arrayLayers = 1;
    info.samples = VK_SAMPLE_COUNT_1_BIT;
    info.tiling = VK_IMAGE_TILING_OPTIMAL;
    info.usage = usage;
    VK_OWN(image.image, "image", vkCreateImage, device, &info, nullptr);
    VkMemoryRequirements requirement{};
    vkGetImageMemoryRequirements(device, image.image, &requirement);
    image.memory = allocate(requirement, VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT);
    VK(vkBindImageMemory(device, image.image, image.memory, 0));
    VkImageViewCreateInfo view{VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO};
    view.image = image.image;
    view.viewType = VK_IMAGE_VIEW_TYPE_2D;
    view.format = Format;
    view.subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1};
    VK_OWN(image.view, "view", vkCreateImageView, device, &view, nullptr);
  }

  void createReadback() {
    VkBufferCreateInfo info{VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO};
    info.size = ImageBytes;
    info.usage = VK_BUFFER_USAGE_TRANSFER_DST_BIT;
    VK_OWN(readback, "readback", vkCreateBuffer, device, &info, nullptr);
    VkMemoryRequirements requirement{};
    vkGetBufferMemoryRequirements(device, readback, &requirement);
    readMemory = allocate(requirement, VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT);
    VK(vkBindBufferMemory(device, readback, readMemory, 0));
    VK(vkMapMemory(device, readMemory, 0, ImageBytes, 0, &mapped));
  }

  void createDescriptors() {
    const auto type = input ? VK_DESCRIPTOR_TYPE_INPUT_ATTACHMENT : VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER;
    VkDescriptorSetLayoutBinding binding{0, type, 1, VK_SHADER_STAGE_FRAGMENT_BIT, nullptr};
    VkDescriptorSetLayoutCreateInfo setInfo{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO};
    setInfo.bindingCount = 1;
    setInfo.pBindings = &binding;
    VK_OWN(setLayout, "descriptor layout", vkCreateDescriptorSetLayout, device, &setInfo, nullptr);
    VkPipelineLayoutCreateInfo layoutInfo{VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO};
    layoutInfo.setLayoutCount = 1;
    layoutInfo.pSetLayouts = &setLayout;
    VK_OWN(layout, "pipeline layout", vkCreatePipelineLayout, device, &layoutInfo, nullptr);
    VkDescriptorPoolSize size{type, 1};
    VkDescriptorPoolCreateInfo poolInfo{VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO};
    poolInfo.maxSets = poolInfo.poolSizeCount = 1;
    poolInfo.pPoolSizes = &size;
    VK_OWN(descriptors, "descriptor pool", vkCreateDescriptorPool, device, &poolInfo, nullptr);
    VkDescriptorSetAllocateInfo allocation{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO};
    allocation.descriptorPool = descriptors;
    allocation.descriptorSetCount = 1;
    allocation.pSetLayouts = &setLayout;
    VK(vkAllocateDescriptorSets(device, &allocation, &set));
    if (!input) {
      VkSamplerCreateInfo info{VK_STRUCTURE_TYPE_SAMPLER_CREATE_INFO};
      VK_OWN(sampler, "sampler", vkCreateSampler, device, &info, nullptr);
    }
    VkDescriptorImageInfo image{sampler, source.view, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL};
    VkWriteDescriptorSet write{VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET};
    write.dstSet = set;
    write.descriptorCount = 1;
    write.descriptorType = type;
    write.pImageInfo = &image;
    vkUpdateDescriptorSets(device, 1, &write, 0, nullptr);
  }

  VkRenderPass makePass(bool combined, bool second) {
    const VkAttachmentDescription intermediate{0, Format, VK_SAMPLE_COUNT_1_BIT,
        VK_ATTACHMENT_LOAD_OP_DONT_CARE, keepIntermediate ? VK_ATTACHMENT_STORE_OP_STORE : VK_ATTACHMENT_STORE_OP_DONT_CARE,
        VK_ATTACHMENT_LOAD_OP_DONT_CARE, VK_ATTACHMENT_STORE_OP_DONT_CARE,
        VK_IMAGE_LAYOUT_UNDEFINED, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL};
    auto target = intermediate;
    target.storeOp = VK_ATTACHMENT_STORE_OP_STORE;
    target.finalLayout = VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL;
    std::array<VkAttachmentDescription, 2> attachments{second ? target : intermediate, target};
    const VkAttachmentReference firstColor{0, VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL};
    const VkAttachmentReference secondColor{1, VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL};
    const VkAttachmentReference inputRef{0, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL};
    std::array<VkSubpassDescription, 2> subpasses{};
    for (auto &subpass : subpasses) {
      subpass.pipelineBindPoint = VK_PIPELINE_BIND_POINT_GRAPHICS;
      subpass.colorAttachmentCount = 1;
    }
    subpasses[0].pColorAttachments = &firstColor;
    subpasses[1].pColorAttachments = &secondColor;
    subpasses[1].inputAttachmentCount = 1;
    subpasses[1].pInputAttachments = &inputRef;
    const VkSubpassDependency outputDependency{
        combined ? 1u : 0u, VK_SUBPASS_EXTERNAL, VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT,
        VkPipelineStageFlags(second || combined ? VK_PIPELINE_STAGE_TRANSFER_BIT : VK_PIPELINE_STAGE_FRAGMENT_SHADER_BIT),
        VK_ACCESS_COLOR_ATTACHMENT_WRITE_BIT,
        VkAccessFlags(second || combined ? VK_ACCESS_TRANSFER_READ_BIT : VK_ACCESS_SHADER_READ_BIT), 0};
    const std::array<VkSubpassDependency, 2> dependencies{{
        outputDependency,
        {0, 1, VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT,
         VK_PIPELINE_STAGE_FRAGMENT_SHADER_BIT | VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT,
         VK_ACCESS_COLOR_ATTACHMENT_WRITE_BIT,
         VK_ACCESS_INPUT_ATTACHMENT_READ_BIT | VK_ACCESS_COLOR_ATTACHMENT_WRITE_BIT,
         VK_DEPENDENCY_BY_REGION_BIT},
    }};
    VkRenderPassCreateInfo info{VK_STRUCTURE_TYPE_RENDER_PASS_CREATE_INFO};
    info.attachmentCount = info.subpassCount = info.dependencyCount = combined ? 2 : 1;
    info.pAttachments = attachments.data();
    info.pSubpasses = subpasses.data();
    info.pDependencies = dependencies.data();
    VkRenderPass pass{};
    VK(vkCreateRenderPass(device, &info, nullptr, &pass));
    return pass;
  }

  VkFramebuffer makeFrame(VkRenderPass pass, std::initializer_list<VkImageView> attachments) {
    VkFramebufferCreateInfo info{VK_STRUCTURE_TYPE_FRAMEBUFFER_CREATE_INFO};
    info.renderPass = pass;
    info.attachmentCount = uint32_t(attachments.size());
    info.pAttachments = attachments.begin();
    info.width = Extent.width;
    info.height = Extent.height;
    info.layers = 1;
    VkFramebuffer result{};
    VK(vkCreateFramebuffer(device, &info, nullptr, &result));
    return result;
  }

  VkShaderModule shader(const std::filesystem::path &path) {
    std::ifstream file(path, std::ios::binary | std::ios::ate);
    const auto length = file.tellg();
    if (length <= 0 || size_t(length) % sizeof(uint32_t))
      throw std::runtime_error("Invalid shader: " + path.string());
    std::vector<uint32_t> words(size_t(length) / sizeof(uint32_t));
    if (!file.seekg(0).read(reinterpret_cast<char *>(words.data()), length))
      throw std::runtime_error("Shader read failed: " + path.string());
    VkShaderModuleCreateInfo info{VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO};
    info.codeSize = size_t(length);
    info.pCode = words.data();
    VkShaderModule result{};
    VK(vkCreateShaderModule(device, &info, nullptr, &result));
    return result;
  }

  VkPipeline makePipeline(const std::filesystem::path &dir, const char *fragment, VkRenderPass pass, uint32_t subpass) {
    struct Modules {
      VkDevice device;
      VkShaderModule vertex{}, fragment{};
      ~Modules() {
        if (vertex) vkDestroyShaderModule(device, vertex, nullptr);
        if (fragment) vkDestroyShaderModule(device, fragment, nullptr);
      }
    } modules{device};
    modules.vertex = shader(dir / "fullscreen.spv");
    modules.fragment = shader(dir / fragment);
    const std::array<VkPipelineShaderStageCreateInfo, 2> stages{{
        {VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO, nullptr, 0, VK_SHADER_STAGE_VERTEX_BIT, modules.vertex, "main"},
        {VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO, nullptr, 0, VK_SHADER_STAGE_FRAGMENT_BIT, modules.fragment, "main"},
    }};
    VkPipelineVertexInputStateCreateInfo vertices{VK_STRUCTURE_TYPE_PIPELINE_VERTEX_INPUT_STATE_CREATE_INFO};
    VkPipelineInputAssemblyStateCreateInfo assembly{VK_STRUCTURE_TYPE_PIPELINE_INPUT_ASSEMBLY_STATE_CREATE_INFO};
    assembly.topology = VK_PRIMITIVE_TOPOLOGY_TRIANGLE_LIST;
    const VkViewport viewport{0, 0, float(Extent.width), float(Extent.height), 0, 1};
    const VkRect2D rect{{0, 0}, Extent};
    VkPipelineViewportStateCreateInfo view{VK_STRUCTURE_TYPE_PIPELINE_VIEWPORT_STATE_CREATE_INFO};
    view.viewportCount = view.scissorCount = 1;
    view.pViewports = &viewport;
    view.pScissors = &rect;
    VkPipelineRasterizationStateCreateInfo raster{VK_STRUCTURE_TYPE_PIPELINE_RASTERIZATION_STATE_CREATE_INFO};
    raster.polygonMode = VK_POLYGON_MODE_FILL;
    raster.lineWidth = 1;
    VkPipelineMultisampleStateCreateInfo samples{VK_STRUCTURE_TYPE_PIPELINE_MULTISAMPLE_STATE_CREATE_INFO};
    samples.rasterizationSamples = VK_SAMPLE_COUNT_1_BIT;
    VkPipelineColorBlendAttachmentState write{};
    write.colorWriteMask = 0xf;
    VkPipelineColorBlendStateCreateInfo blend{VK_STRUCTURE_TYPE_PIPELINE_COLOR_BLEND_STATE_CREATE_INFO};
    blend.attachmentCount = 1;
    blend.pAttachments = &write;
    VkGraphicsPipelineCreateInfo info{VK_STRUCTURE_TYPE_GRAPHICS_PIPELINE_CREATE_INFO};
    info.stageCount = uint32_t(stages.size());
    info.pStages = stages.data();
    info.pVertexInputState = &vertices;
    info.pInputAssemblyState = &assembly;
    info.pViewportState = &view;
    info.pRasterizationState = &raster;
    info.pMultisampleState = &samples;
    info.pColorBlendState = &blend;
    info.layout = layout;
    info.renderPass = pass;
    info.subpass = subpass;
    VkPipeline result{};
    VK(vkCreateGraphicsPipelines(device, VK_NULL_HANDLE, 1, &info, nullptr, &result));
    return result;
  }

  void beginPass(VkRenderPass pass, VkFramebuffer frame) {
    VkRenderPassBeginInfo info{VK_STRUCTURE_TYPE_RENDER_PASS_BEGIN_INFO};
    info.renderPass = pass;
    info.framebuffer = frame;
    info.renderArea.extent = Extent;
    vkCmdBeginRenderPass(cb, &info, VK_SUBPASS_CONTENTS_INLINE);
  }

  void draw(bool validatePixels, bool negative, unsigned long frameIndex = 0) {
    begin();
    vkCmdResetQueryPool(cb, query, 0, 2);
    vkCmdWriteTimestamp(cb, VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT, query, 0);
    beginPass(producerPass, producerFrame);
    vkCmdBindPipeline(cb, VK_PIPELINE_BIND_POINT_GRAPHICS, producer);
    vkCmdDraw(cb, 3, 1, 0, 0);
    if (input) {
      vkCmdNextSubpass(cb, VK_SUBPASS_CONTENTS_INLINE);
    } else {
      vkCmdEndRenderPass(cb);
      beginPass(consumerPass, consumerFrame);
    }
    vkCmdBindPipeline(cb, VK_PIPELINE_BIND_POINT_GRAPHICS, consumer);
    vkCmdBindDescriptorSets(cb, VK_PIPELINE_BIND_POINT_GRAPHICS, layout, 0, 1, &set, 0, nullptr);
    vkCmdDraw(cb, 3, 1, 0, 0);
    vkCmdEndRenderPass(cb);
    vkCmdWriteTimestamp(cb, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, query, 1);
    if (validatePixels) {
      VkBufferImageCopy region{};
      region.imageSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1};
      region.imageExtent = {Extent.width, Extent.height, 1};
      vkCmdCopyImageToBuffer(cb, output.image, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL, readback, 1, &region);
      VkMemoryBarrier barrier{VK_STRUCTURE_TYPE_MEMORY_BARRIER};
      barrier.srcAccessMask = VK_ACCESS_TRANSFER_WRITE_BIT;
      barrier.dstAccessMask = VK_ACCESS_HOST_READ_BIT;
      vkCmdPipelineBarrier(cb, VK_PIPELINE_STAGE_TRANSFER_BIT, VK_PIPELINE_STAGE_HOST_BIT, 0, 1, &barrier,
                           0, nullptr, 0, nullptr);
    }
    // The host window encloses submission through the observed fence
    // completion; the runner rejects GPU intervals longer than it.
    const auto hostStart = std::chrono::steady_clock::now();
    submit();
    const auto hostEnd = std::chrono::steady_clock::now();
    if (validatePixels) {
      const auto *pixels = static_cast<const uint8_t *>(mapped);
      for (uint32_t y = 0; y < Extent.height; ++y)
        for (uint32_t x = 0; x < Extent.width; ++x) {
          const auto offset = 4 * (y * Extent.width + x);
          const uint8_t expected = uint8_t((x ^ y) + (negative && offset == 0));
          if (pixels[offset] != expected || pixels[offset + 1] != x || pixels[offset + 2] != y ||
              pixels[offset + 3] != 255)
            throw std::runtime_error("pixel oracle mismatch");
        }
    } else {
      uint64_t observed[4]{};
      VK(vkGetQueryPoolResults(device, query, 0, 2, sizeof(observed), observed, 2 * sizeof(uint64_t),
                               VK_QUERY_RESULT_64_BIT | VK_QUERY_RESULT_WITH_AVAILABILITY_BIT));
      if (!observed[1] || !observed[3])
        throw std::runtime_error("unavailable timestamp after fence");
      const auto hostNs = [](std::chrono::steady_clock::time_point time) {
        return std::chrono::duration_cast<std::chrono::nanoseconds>(
                   time.time_since_epoch())
            .count();
      };
      std::cout << "{\"frame_index\":" << frameIndex
                << ",\"ticks\":[" << observed[0] << ',' << observed[2]
                << "],\"available\":[" << observed[1] << ',' << observed[3]
                << "],\"host_start_ns\":" << hostNs(hostStart)
                << ",\"host_end_ns\":" << hostNs(hostEnd) << "}\n";
    }
  }

  void release() noexcept {
    if (!device) return;
    vkDeviceWaitIdle(device);
    if (mapped) { vkUnmapMemory(device, readMemory); mapped = nullptr; }
    disposeChild(device, query, "timestamps", vkDestroyQueryPool);
    disposeChild(device, consumer, "consumer pipeline", vkDestroyPipeline);
    disposeChild(device, producer, "producer pipeline", vkDestroyPipeline);
    disposeChild(device, consumerFrame, "consumer framebuffer", vkDestroyFramebuffer);
    disposeChild(device, producerFrame, "producer framebuffer", vkDestroyFramebuffer);
    disposeChild(device, consumerPass, "consumer render pass", vkDestroyRenderPass);
    disposeChild(device, producerPass, "producer render pass", vkDestroyRenderPass);
    disposeChild(device, descriptors, "descriptor pool", vkDestroyDescriptorPool);
    set = {};
    disposeChild(device, sampler, "sampler", vkDestroySampler);
    disposeChild(device, layout, "pipeline layout", vkDestroyPipelineLayout);
    disposeChild(device, setLayout, "descriptor layout", vkDestroyDescriptorSetLayout);
    for (auto *image : {&source, &output}) {
      disposeChild(device, image->view, "view", vkDestroyImageView);
      disposeChild(device, image->image, "image", vkDestroyImage);
      disposeChild(device, image->memory, "image memory", vkFreeMemory);
    }
    disposeChild(device, readback, "readback", vkDestroyBuffer);
    disposeChild(device, readMemory, "readback memory", vkFreeMemory);
  }
  ~Lab() { release(); }
};
}

int main(int argc, char **argv) {
  try {
    if (argc < 5 || argc > 7)
      throw std::runtime_error("usage: tile_probe SHADERS UUID sampled|auto|input-store|force-fallback FRAMES [wrong-reference] [RUN_ID]");
    const std::string uuid = argv[2];
    const std::string mode = argv[3];
    const std::string number = argv[4];
    bool wrongReference = false;
    std::string runId;
    for (int i = 5; i < argc; ++i) {
      const std::string extra = argv[i];
      if (extra == "wrong-reference" && !wrongReference)
        wrongReference = true;
      else if (runId.empty() && extra.size() == VK_UUID_SIZE * 2 &&
               extra.find_first_not_of("0123456789abcdef") == std::string::npos)
        runId = extra;
      else
        throw std::runtime_error("invalid probe configuration");
    }
    if (uuid.size() != VK_UUID_SIZE * 2 || uuid.find_first_not_of("0123456789abcdef") != std::string::npos ||
        (mode != "sampled" && mode != "auto" && mode != "input-store" && mode != "force-fallback") ||
        number.empty() || number.size() > 5 ||
        number.find_first_not_of("0123456789") != std::string::npos)
      throw std::runtime_error("invalid probe configuration");
    const auto frames = std::stoul(number);
    {
      Lab lab(uuid, argv[1], mode);
      std::cout << "{\"device_uuid\":\"" << uuid << "\",\"driver_version\":" << lab.properties.driverVersion
                << ",\"queue_family\":" << lab.family << ",\"queue_index\":0"
                << ",\"validation\":" << lab.validation
                << ",\"input_supported\":" << lab.inputSupported << ",\"selected\":\""
                << (lab.input ? "input_attachment" : "sampled_image")
                << "\",\"intermediate_store\":\"" << (lab.keepIntermediate ? "STORE" : "DONT_CARE")
                << "\",\"fallback\":" << (mode != "sampled" && !lab.input)
                << ",\"creation_fallback\":" << lab.creationFallback
                << (runId.empty() ? "" : ",\"run_id\":\"" + runId + "\"")
                << ",\"timestamp_valid_bits\":" << lab.queueProperties.timestampValidBits
                << ",\"timestamp_period_ns\":" << lab.properties.limits.timestampPeriod << "}\n";
      lab.draw(true, wrongReference);
      for (unsigned long i = 0; i < frames; ++i)
        lab.draw(false, false, i);
      if (frames) lab.draw(true, false);
    }
    if (validationErrors)
      throw std::runtime_error("validation errors: " + std::to_string(validationErrors));
    std::cout << "{\"status\":\"PASS\",\"pixel_count\":" << Extent.width * Extent.height << "}\n";
    return 0;
  } catch (const std::exception &error) {
    std::cerr << error.what() << '\n';
    return 1;
  }
}
