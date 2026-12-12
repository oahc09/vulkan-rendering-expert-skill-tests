// Exercise the real fixture constructor and cleanup in one desktop process.
#define main engine_scale_lab_cli
#include "main.cpp"
#undef main

#include <map>

namespace {
struct InjectedFailure {};
const char *failAfter;
std::array<const char *, 256> acquisitions, releases;
size_t acquiredCount, releasedCount;

void created(const char *name) {
  acquisitions.at(acquiredCount++) = name;
  if (std::strcmp(name, failAfter) == 0)
    throw InjectedFailure{};
}

void destroyed(const char *name) noexcept {
  if (releasedCount >= releases.size())
    std::abort();
  releases[releasedCount++] = name;
}

void verifyOrder(const std::map<std::string, size_t> &firstRelease,
                 const std::map<std::string, size_t> &lastRelease,
                 const char *child, const char *parent) {
  if (lastRelease.count(child) && firstRelease.count(parent) &&
      lastRelease.at(child) >= firstRelease.at(parent))
    throw std::runtime_error(std::string(child) + " released after " + parent);
}

void verifyBalanced(const char *stage) {
  std::map<std::string, size_t> made, freed, firstRelease, lastRelease;
  for (size_t i = 0; i < acquiredCount; ++i)
    ++made[acquisitions[i]];
  for (size_t i = 0; i < releasedCount; ++i) {
    ++freed[releases[i]];
    firstRelease.emplace(releases[i], i);
    lastRelease[releases[i]] = i;
  }
  if (made != freed || validationErrors)
    throw std::runtime_error("Unbalanced cleanup or validation error at " +
                             std::string(stage));
  verifyOrder(firstRelease, lastRelease, "device", "instance");
  verifyOrder(firstRelease, lastRelease, "debug_messenger", "instance");
  // Per-slot orders (framebuffer before its image views, sets before their
  // pool) cannot be expressed as last-before-first once several frame-ring
  // slots release interleaved; they are checked on the single-slot stages.
  if (std::strcmp(stage, "frame_ring_slot") != 0) {
    verifyOrder(firstRelease, lastRelease, "framebuffer", "image_view");
    verifyOrder(firstRelease, lastRelease, "descriptor_set", "descriptor_pool");
  }
  verifyOrder(firstRelease, lastRelease, "framebuffer", "render_pass");
  verifyOrder(firstRelease, lastRelease, "pipeline", "pipeline_layout");
  verifyOrder(firstRelease, lastRelease, "pipeline_layout", "set_layout");
  verifyOrder(firstRelease, lastRelease, "descriptor_pool", "sampler");
  verifyOrder(firstRelease, lastRelease, "command_buffer", "command_pool");
  verifyOrder(firstRelease, lastRelease, "command_pool", "device");
  std::cout << "{\"rollback\":\"" << stage << "\",\"created\":" << acquiredCount
            << ",\"released\":" << releasedCount << "}\n";
}
}

int main(int argc, char **argv) {
  if (argc != 3)
    return 64;
  try {
    for (auto stage : {"instance", "debug_messenger", "device", "command_pool",
                       "command_buffer", "fence", "buffer", "buffer_memory",
                       "buffer_mapping", "image", "image_memory", "image_view",
                       "sampler", "set_layout", "pipeline_layout", "descriptor_pool",
                       "descriptor_set", "render_pass", "framebuffer", "queries",
                       "pipeline_cache", "shader_module", "pipeline",
                       "graphics_shader_module", "warm_cache"}) {
      failAfter = stage;
      acquiredCount = releasedCount = 0;
      try {
        Vulkan fixture(1000, argv[1], false, argv[2], {}, {created, destroyed});
        throw std::runtime_error("Unreached failpoint: " + std::string(stage));
      } catch (const InjectedFailure &) {
        verifyBalanced(stage);
      }
    }
    {
      // Frame-ring incremental creation: fail after the first extra slot is
      // complete, then destroy the fixture and require balanced rollback of
      // every slot resource in dependency order.
      failAfter = "frame_ring_slot";
      acquiredCount = releasedCount = 0;
      bool injected = false;
      try {
        Vulkan fixture(1000, argv[1], false, argv[2], {}, {created, destroyed});
        fixture.createFrameRing(3, makeScene(1000, 0x5eed));
      } catch (const InjectedFailure &) {
        injected = true;
      }
      if (!injected)
        throw std::runtime_error("Unreached failpoint: frame_ring_slot");
      verifyBalanced("frame_ring_slot");
    }
    {
      Vulkan retried(1000, argv[1], false, argv[2]);
      const auto scene = makeScene(1000, 0x5eed);
      Push push{};
      push.zoom = 1;
      compare(run(retried, scene, push, "cpu"), run(retried, scene, push, "fixed"));
    }
    if (validationErrors)
      throw std::runtime_error("Validation errors on retry");
    std::cout << "{\"status\":\"PASS\",\"retried_in_process\":true}\n";
    return 0;
  } catch (const std::exception &error) {
    std::cerr << "FAIL: " << error.what() << "\n";
    return 1;
  }
}
