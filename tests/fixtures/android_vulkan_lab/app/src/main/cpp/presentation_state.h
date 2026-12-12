// SPDX-License-Identifier: MIT
// Pure presentation lifecycle logic for the Android Vulkan lab.
//
// This header intentionally has no Vulkan, JNI or Android dependency so the
// exact state machine used by android_lab.cpp can be compiled and exercised
// on a host compiler (see ../../host_tests/presentation_state_test.cpp).
// It models *decisions and ordering rules only*: it never proves that a
// driver, presentation engine or display did anything. Evidence layers stay
// separate in the caller:
//   1. GPU submit completion      (fence wait result)
//   2. Present request acceptance (vkQueuePresentKHR VkResult)
//   3. Actual display             (NOT_OBSERVED without external evidence)
//   4. Presentation retirement    (swapchain/semaphore reuse safety)
#pragma once

#include <algorithm>
#include <cstdint>
#include <vector>

namespace v22present {

// VkResult values mirrored as plain integers; android_lab.cpp static_asserts
// these against the real Vulkan enums so the mirror cannot drift silently.
inline constexpr int32_t kVkSuccess = 0;
inline constexpr int32_t kVkTimeout = 2;
inline constexpr int32_t kVkSuboptimalKhr = 1000001003;
inline constexpr int32_t kVkErrorOutOfDateKhr = -1000001004;
inline constexpr int32_t kVkErrorSurfaceLostKhr = -1000000000;
inline constexpr uint32_t kExtentUndefined = 0xFFFFFFFFu;

enum class PresentOutcome {
  Accepted,        // VK_SUCCESS: request accepted, display NOT proven.
  AcceptedSuboptimal,  // Accepted, but swapchain should be recreated.
  RecreateRequired,    // OUT_OF_DATE: nothing presented; recreate first.
  SurfaceLost,         // Session must end; surface generation is dead.
  Failed,              // Any other negative result.
};

inline PresentOutcome classifyPresentResult(int32_t result) {
  if (result == kVkSuccess) return PresentOutcome::Accepted;
  if (result == kVkSuboptimalKhr) return PresentOutcome::AcceptedSuboptimal;
  if (result == kVkErrorOutOfDateKhr) return PresentOutcome::RecreateRequired;
  if (result == kVkErrorSurfaceLostKhr) return PresentOutcome::SurfaceLost;
  return PresentOutcome::Failed;
}

inline PresentOutcome classifyAcquireResult(int32_t result) {
  // Acquire shares the swapchain result vocabulary; VK_TIMEOUT means no
  // image became available in time and is not a presentation failure.
  if (result == kVkTimeout) return PresentOutcome::Failed;
  return classifyPresentResult(result);
}

inline bool acquireTimedOut(int32_t result) { return result == kVkTimeout; }

// ---------------------------------------------------------------------------
// Surface generation isolation.
//
// A generation is issued for every (re)created surface session. Invalidating
// (pause / surfaceDestroyed / zero-size surfaceChanged / destroy) retires the
// active generation: queued or running work for it must stop and its result
// must not be applied to a newer surface. Requesting stop is only a request;
// the worker confirms retirement by finishing, which the owner waits for
// with a bounded timeout (see MainActivity.stopSessionAndWait).
class GenerationTracker {
 public:
  // Issue and activate a new generation. Any previous generation is stale.
  int64_t begin() {
    active_ = ++issued_;
    stopRequested_ = false;
    return active_;
  }
  // Retire the active generation. Returns the retired id (0 if none).
  int64_t invalidate() {
    const int64_t previous = active_;
    active_ = 0;
    stopRequested_ = true;
    return previous;
  }
  bool isCurrent(int64_t generation) const {
    return generation != 0 && generation == active_;
  }
  bool stopRequestedFor(int64_t generation) const {
    return stopRequested_ || !isCurrent(generation);
  }
  int64_t active() const { return active_; }
  int64_t issued() const { return issued_; }

 private:
  int64_t issued_ = 0;
  int64_t active_ = 0;
  bool stopRequested_ = false;
};

// Coalescing decision for repeated schedule requests (onResume +
// surfaceChanged + resize storms). A request for the same surface identity
// and extent as the running session is merged; a size change is a resize of
// the running session, not a new session; only a new surface identity (or
// no running session) starts a new generation.
enum class ScheduleDecision { StartNewSession, Coalesce, ResizeRunning, IgnoreInvalid };

struct SurfaceRequest {
  int64_t surfaceIdentity = 0;  // Java identityHashCode of the Surface.
  uint32_t width = 0;
  uint32_t height = 0;
  bool resumed = false;
  bool valid = false;
};

inline ScheduleDecision decideSchedule(bool sessionRunning,
                                       const SurfaceRequest &running,
                                       const SurfaceRequest &request) {
  if (!request.resumed || !request.valid || request.width == 0 ||
      request.height == 0)
    return ScheduleDecision::IgnoreInvalid;
  if (!sessionRunning) return ScheduleDecision::StartNewSession;
  if (request.surfaceIdentity != running.surfaceIdentity)
    return ScheduleDecision::StartNewSession;
  if (request.width != running.width || request.height != running.height)
    return ScheduleDecision::ResizeRunning;
  return ScheduleDecision::Coalesce;
}

// ---------------------------------------------------------------------------
// Swapchain parameter selection (plain data; caller converts Vulkan structs).

struct Extent {
  uint32_t width = 0;
  uint32_t height = 0;
};

// currentExtent wins unless it is the undefined sentinel, in which case the
// requested extent is clamped into [minExtent, maxExtent]. A zero result
// means "do not create a swapchain now" (e.g. minimized / zero-size).
inline Extent chooseExtent(Extent current, Extent minExtent, Extent maxExtent,
                           Extent requested) {
  if (current.width != kExtentUndefined && current.height != kExtentUndefined)
    return current;
  Extent chosen;
  chosen.width = std::clamp(requested.width, minExtent.width, maxExtent.width);
  chosen.height =
      std::clamp(requested.height, minExtent.height, maxExtent.height);
  return chosen;
}

// desired is clamped to [minImageCount, maxImageCount]; maxImageCount == 0
// means no upper bound. Result is at least minImageCount and at least 1.
inline uint32_t chooseImageCount(uint32_t minImageCount, uint32_t maxImageCount,
                                 uint32_t desired) {
  uint32_t count = std::max(desired, minImageCount);
  if (maxImageCount != 0) count = std::min(count, maxImageCount);
  return std::max(count, 1u);
}

// Pick the first preferred code that the surface actually offers; fall back
// to the first offered code. Returns false when nothing is offered.
// Used for present modes and (format,colorSpace) pairs encoded by caller.
inline bool choosePreferred(const std::vector<uint32_t> &offered,
                            const std::vector<uint32_t> &preference,
                            uint32_t *chosen) {
  if (offered.empty() || chosen == nullptr) return false;
  for (uint32_t wanted : preference) {
    if (std::find(offered.begin(), offered.end(), wanted) != offered.end()) {
      *chosen = wanted;
      return true;
    }
  }
  *chosen = offered.front();
  return true;
}

// ---------------------------------------------------------------------------
// Per-image present-semaphore retirement tracking.
//
// A present semaphore is signaled by the submit that renders into swapchain
// image i and waited on by vkQueuePresentKHR for image i. Re-signaling it is
// only safe once the presentation engine is done with image i. Without
// VK_EXT_swapchain_maintenance1 present fences there is no direct fence for
// that; the conservative observable used here (and by Khronos samples) is
// that image i being handed back by a later vkAcquireNextImageKHR implies
// the previous present of i completed. This tracker enforces that ordering
// in code and refuses illegal transitions instead of assuming them:
//   Free --acquire--> Acquired --submit--> Submitted --present--> Presenting
//   Presenting --re-acquire--> Acquired   (only legal reuse point)
//   any state --retireAll (after device waitIdle)--> Free
// A submit fence alone never moves Presenting -> Free: submit completion is
// evidence layer 1, presentation retirement is layer 4.
enum class ImageState { Free, Acquired, Submitted, Presenting };

class PresentSemaphoreTracker {
 public:
  explicit PresentSemaphoreTracker(uint32_t imageCount = 0) { reset(imageCount); }

  void reset(uint32_t imageCount) {
    states_.assign(imageCount, ImageState::Free);
  }
  uint32_t imageCount() const { return static_cast<uint32_t>(states_.size()); }
  ImageState state(uint32_t image) const {
    return image < states_.size() ? states_[image] : ImageState::Free;
  }

  // Record vkAcquireNextImageKHR returning `image`. Legal from Free (first
  // use) and from Presenting (previous present retired by re-acquisition).
  bool onAcquire(uint32_t image) {
    if (image >= states_.size()) return false;
    if (states_[image] != ImageState::Free &&
        states_[image] != ImageState::Presenting)
      return false;
    states_[image] = ImageState::Acquired;
    return true;
  }
  // The submit rendering into `image` will signal its present semaphore.
  // Legal only for the currently acquired image; this is the check that
  // prevents re-signaling a semaphore whose present has not retired.
  bool onSubmitSignalPresentSemaphore(uint32_t image) {
    if (image >= states_.size() || states_[image] != ImageState::Acquired)
      return false;
    states_[image] = ImageState::Submitted;
    return true;
  }
  // vkQueuePresentKHR accepted (SUCCESS or SUBOPTIMAL) waiting on the
  // semaphore. OUT_OF_DATE / errors must use onPresentRejected instead.
  bool onPresentAccepted(uint32_t image) {
    if (image >= states_.size() || states_[image] != ImageState::Submitted)
      return false;
    states_[image] = ImageState::Presenting;
    return true;
  }
  // Present was rejected (e.g. OUT_OF_DATE): the wait may or may not have
  // been consumed, so the semaphore state is unknowable. The only safe
  // recovery is swapchain recreation after device waitIdle + retireAll().
  bool onPresentRejected(uint32_t image) {
    if (image >= states_.size() || states_[image] != ImageState::Submitted)
      return false;
    poisoned_ = true;
    return true;
  }
  bool poisoned() const { return poisoned_; }
  bool anyPresenting() const {
    return std::any_of(states_.begin(), states_.end(), [](ImageState s) {
      return s == ImageState::Presenting || s == ImageState::Submitted;
    });
  }
  // Call only after vkDeviceWaitIdle succeeded (or the device is lost and
  // being destroyed): every image/semaphore may be destroyed or reused.
  void retireAllAfterWaitIdle() {
    std::fill(states_.begin(), states_.end(), ImageState::Free);
    poisoned_ = false;
  }

 private:
  std::vector<ImageState> states_;
  bool poisoned_ = false;
};

// Frames-in-flight slot reuse: a slot's acquire semaphore and command buffer
// may be reused only after its submit fence was waited on. The fence proves
// submit completion (layer 1) for that slot only; it says nothing about
// presentation retirement of the image that slot presented.
class FrameSlotTracker {
 public:
  explicit FrameSlotTracker(uint32_t slots = 0) { reset(slots); }
  void reset(uint32_t slots) { busy_.assign(slots, false); }
  bool acquireSlot(uint32_t slot) {
    if (slot >= busy_.size() || busy_[slot]) return false;
    busy_[slot] = true;
    return true;
  }
  // Fence for this slot's submit was waited on successfully.
  bool retireSlotAfterFenceWait(uint32_t slot) {
    if (slot >= busy_.size() || !busy_[slot]) return false;
    busy_[slot] = false;
    return true;
  }
  bool busy(uint32_t slot) const {
    return slot < busy_.size() && busy_[slot];
  }

 private:
  std::vector<bool> busy_;
};

// Swapchain recreation decision after a frame outcome / resize request.
enum class SwapchainAction { Keep, Recreate, EndSession };

inline SwapchainAction actionAfterPresent(PresentOutcome outcome,
                                          bool resizePending) {
  switch (outcome) {
    case PresentOutcome::Accepted:
      return resizePending ? SwapchainAction::Recreate : SwapchainAction::Keep;
    case PresentOutcome::AcceptedSuboptimal:
    case PresentOutcome::RecreateRequired:
      return SwapchainAction::Recreate;
    case PresentOutcome::SurfaceLost:
    case PresentOutcome::Failed:
      return SwapchainAction::EndSession;
  }
  return SwapchainAction::EndSession;
}

inline SwapchainAction actionAfterAcquire(PresentOutcome outcome,
                                          bool timedOut) {
  if (timedOut) return SwapchainAction::Keep;  // Retry; not a failure.
  switch (outcome) {
    case PresentOutcome::Accepted:
    case PresentOutcome::AcceptedSuboptimal:
      return SwapchainAction::Keep;
    case PresentOutcome::RecreateRequired:
      return SwapchainAction::Recreate;
    case PresentOutcome::SurfaceLost:
    case PresentOutcome::Failed:
      return SwapchainAction::EndSession;
  }
  return SwapchainAction::EndSession;
}

}  // namespace v22present
