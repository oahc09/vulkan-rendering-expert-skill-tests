"""Host test for the Android present lifecycle state machine.

Compiles presentation_state_test.cpp (which includes the exact header
android_lab.cpp uses) with the host C++ compiler and runs it. This proves
pure lifecycle decisions only: no Vulkan, JNI, emulator or device evidence.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

LAB = Path(__file__).parent / 'fixtures' / 'android_vulkan_lab'
SOURCE = LAB / 'host_tests' / 'presentation_state_test.cpp'
HEADER = LAB / 'app' / 'src' / 'main' / 'cpp' / 'presentation_state.h'
ANDROID_LAB = LAB / 'app' / 'src' / 'main' / 'cpp' / 'android_lab.cpp'


@pytest.mark.host_unit
def test_presentation_state_host_binary(tmp_path):
    compiler = shutil.which('g++') or shutil.which('c++')
    if compiler is None:
        pytest.skip('no host C++ compiler; presentation state logic unverified')
    binary = tmp_path / 'presentation_state_test'
    build = subprocess.run(
        [compiler, '-std=c++17', '-Wall', '-Wextra', '-Werror',
         str(SOURCE), '-o', str(binary)],
        capture_output=True, text=True, timeout=120)
    assert build.returncode == 0, build.stderr
    run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stdout + run.stderr
    assert '"status":"PASS"' in run.stdout
    assert '"device_evidence":false' in run.stdout


@pytest.mark.host_unit
def test_android_lab_uses_shared_presentation_state():
    """The Android session must include the host-tested header, not a copy."""
    source = ANDROID_LAB.read_text(encoding='utf-8')
    assert '#include "presentation_state.h"' in source
    for symbol in ('PresentSemaphoreTracker', 'FrameSlotTracker',
                   'classifyPresentResult', 'chooseExtent', 'chooseImageCount'):
        assert f'v22present::{symbol}' in source, symbol
    # Mirror constants are checked against real Vulkan enums at compile time.
    assert 'static_assert(v22present::kVkErrorOutOfDateKhr == VK_ERROR_OUT_OF_DATE_KHR)' in source


@pytest.mark.host_unit
def test_android_lab_present_path_invariants():
    """Static guards for the FIX-07 contract (not compile/device evidence)."""
    source = ANDROID_LAB.read_text(encoding='utf-8')
    required = [
        'vkCreateAndroidSurfaceKHR',          # surface before queue selection
        'vkGetPhysicalDeviceSurfaceSupportKHR',
        'present_supported=1',                # asserted, not log-only (D1)
        'VK_KHR_SWAPCHAIN_EXTENSION_NAME',
        'vkGetPhysicalDeviceSurfaceFormatsKHR',
        'vkGetPhysicalDeviceSurfacePresentModesKHR',
        'vkGetPhysicalDeviceSurfaceCapabilitiesKHR',
        'vkCreateSwapchainKHR',
        'info.oldSwapchain = swapchain',      # recreation via oldSwapchain
        'vkAcquireNextImageKHR',
        'vkQueuePresentKHR',
        'display=NOT_OBSERVED',               # display never claimed in-app
        'vkDeviceWaitIdle',                   # checked retirement ordering
        'order=wait_idle,swapchain,device,surface,instance',
    ]
    for token in required:
        assert token in source, token
    # The old false-positive probe must not return.
    assert 'present_execution=NOT_RUN' not in source
    # Surface destruction happens after device destruction in teardown.
    teardown = source[source.index('void teardown()'):]
    assert teardown.index('vkDestroySwapchainKHR') < teardown.index('vkDestroyDevice')
    assert teardown.index('vkDestroyDevice') < teardown.index('vkDestroySurfaceKHR')
    assert teardown.index('vkDestroySurfaceKHR') < teardown.index('vkDestroyInstance')


@pytest.mark.host_unit
def test_main_activity_lifecycle_invariants():
    java = (LAB / 'app' / 'src' / 'main' / 'java' / 'org' / 'vulkanexpert'
            / 'lab' / 'MainActivity.java').read_text(encoding='utf-8')
    for token in ('UnsatisfiedLinkError',        # loadLibrary degradation (D7)
                  'native_result_null',          # null result handling (D7)
                  'surface_zero_size',           # zero-size invalidation (D4)
                  'schedule_coalesced',          # duplicate schedule merge (D5)
                  'schedule_resize',
                  'nativeRequestStop',           # generation cancellation (D3)
                  'session_stop_wait',           # bounded wait, not discard-only
                  'STOP_WAIT_SECONDS'):
        assert token in java, token
