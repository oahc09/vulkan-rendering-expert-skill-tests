// SPDX-License-Identifier: MIT
// Host unit test for ../app/src/main/cpp/presentation_state.h.
// Build & run (no Vulkan/JNI/Android headers involved):
//   g++ -std=c++17 -Wall -Wextra -Werror presentation_state_test.cpp -o /tmp/pst && /tmp/pst
// Passing proves only the pure lifecycle decisions; it is not device,
// emulator, presentation or display evidence.
#include <cstdio>

#include "../app/src/main/cpp/presentation_state.h"

using namespace v22present;

static int failures = 0;
#define CHECK(cond)                                                     \
  do {                                                                  \
    if (!(cond)) {                                                      \
      std::printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);       \
      ++failures;                                                       \
    }                                                                   \
  } while (0)

int main() {
  // Present/acquire result classification.
  CHECK(classifyPresentResult(kVkSuccess) == PresentOutcome::Accepted);
  CHECK(classifyPresentResult(kVkSuboptimalKhr) ==
        PresentOutcome::AcceptedSuboptimal);
  CHECK(classifyPresentResult(kVkErrorOutOfDateKhr) ==
        PresentOutcome::RecreateRequired);
  CHECK(classifyPresentResult(kVkErrorSurfaceLostKhr) ==
        PresentOutcome::SurfaceLost);
  CHECK(classifyPresentResult(-4) == PresentOutcome::Failed);  // DEVICE_LOST
  CHECK(acquireTimedOut(kVkTimeout));
  CHECK(!acquireTimedOut(kVkSuccess));

  // Generation isolation: invalidate retires, stale ids never current again.
  GenerationTracker gen;
  const int64_t g1 = gen.begin();
  CHECK(gen.isCurrent(g1));
  CHECK(!gen.stopRequestedFor(g1));
  CHECK(gen.invalidate() == g1);
  CHECK(!gen.isCurrent(g1));
  CHECK(gen.stopRequestedFor(g1));
  const int64_t g2 = gen.begin();
  CHECK(g2 > g1);
  CHECK(gen.isCurrent(g2));
  CHECK(!gen.isCurrent(g1));
  CHECK(gen.invalidate() == g2);
  CHECK(gen.invalidate() == 0);

  // Schedule coalescing / resize / invalid requests.
  const SurfaceRequest running{7, 1080, 2400, true, true};
  CHECK(decideSchedule(false, running, running) ==
        ScheduleDecision::StartNewSession);
  CHECK(decideSchedule(true, running, running) == ScheduleDecision::Coalesce);
  SurfaceRequest resized = running;
  resized.width = 2400;
  resized.height = 1080;
  CHECK(decideSchedule(true, running, resized) ==
        ScheduleDecision::ResizeRunning);
  SurfaceRequest otherSurface = running;
  otherSurface.surfaceIdentity = 8;
  CHECK(decideSchedule(true, running, otherSurface) ==
        ScheduleDecision::StartNewSession);
  SurfaceRequest zero = running;
  zero.width = 0;
  CHECK(decideSchedule(true, running, zero) ==
        ScheduleDecision::IgnoreInvalid);
  SurfaceRequest paused = running;
  paused.resumed = false;
  CHECK(decideSchedule(false, running, paused) ==
        ScheduleDecision::IgnoreInvalid);

  // Extent / image count / preferred-code selection.
  const Extent undefined{kExtentUndefined, kExtentUndefined};
  CHECK(chooseExtent({800, 600}, {1, 1}, {4096, 4096}, {1024, 768}).width ==
        800);
  const Extent clamped =
      chooseExtent(undefined, {320, 240}, {1920, 1080}, {4000, 100});
  CHECK(clamped.width == 1920 && clamped.height == 240);
  CHECK(chooseImageCount(2, 0, 3) == 3);    // unbounded max
  CHECK(chooseImageCount(2, 4, 8) == 4);    // clamped to max
  CHECK(chooseImageCount(3, 0, 2) == 3);    // raised to min
  uint32_t chosen = 0;
  CHECK(choosePreferred({2, 0}, {1, 2, 0}, &chosen) && chosen == 2);
  CHECK(choosePreferred({2, 0}, {1}, &chosen) && chosen == 2);  // fallback
  CHECK(!choosePreferred({}, {1}, &chosen));

  // Per-image present semaphore lifecycle, including illegal reuse.
  PresentSemaphoreTracker images(3);
  CHECK(images.onAcquire(1));
  CHECK(!images.onAcquire(1));  // already acquired
  CHECK(images.onSubmitSignalPresentSemaphore(1));
  CHECK(!images.onSubmitSignalPresentSemaphore(1));  // double signal refused
  CHECK(images.onPresentAccepted(1));
  CHECK(images.anyPresenting());
  // Submit fence completion must not free the image: only re-acquisition
  // (previous present retired) or waitIdle retirement may.
  CHECK(!images.onSubmitSignalPresentSemaphore(1));
  CHECK(images.onAcquire(1));  // re-acquired => previous present retired
  CHECK(images.onSubmitSignalPresentSemaphore(1));
  CHECK(images.onPresentRejected(1));  // OUT_OF_DATE: state unknowable
  CHECK(images.poisoned());
  images.retireAllAfterWaitIdle();
  CHECK(!images.poisoned());
  CHECK(!images.anyPresenting());
  CHECK(images.onAcquire(1));
  CHECK(!images.onAcquire(9));  // out of range

  // Frame slots retire only via their fence wait.
  FrameSlotTracker slots(2);
  CHECK(slots.acquireSlot(0));
  CHECK(!slots.acquireSlot(0));
  CHECK(slots.retireSlotAfterFenceWait(0));
  CHECK(slots.acquireSlot(0));
  CHECK(!slots.retireSlotAfterFenceWait(1));  // never submitted

  // Swapchain actions.
  CHECK(actionAfterPresent(PresentOutcome::Accepted, false) ==
        SwapchainAction::Keep);
  CHECK(actionAfterPresent(PresentOutcome::Accepted, true) ==
        SwapchainAction::Recreate);
  CHECK(actionAfterPresent(PresentOutcome::AcceptedSuboptimal, false) ==
        SwapchainAction::Recreate);
  CHECK(actionAfterPresent(PresentOutcome::RecreateRequired, false) ==
        SwapchainAction::Recreate);
  CHECK(actionAfterPresent(PresentOutcome::SurfaceLost, false) ==
        SwapchainAction::EndSession);
  CHECK(actionAfterAcquire(PresentOutcome::Failed, true) ==
        SwapchainAction::Keep);  // timeout retry
  CHECK(actionAfterAcquire(PresentOutcome::RecreateRequired, false) ==
        SwapchainAction::Recreate);

  if (failures == 0)
    std::printf(
        "{\"layer\":\"HostUnit\",\"status\":\"PASS\",\"scope\":"
        "\"presentation_state_decisions_only\",\"device_evidence\":false}\n");
  return failures == 0 ? 0 : 1;
}
