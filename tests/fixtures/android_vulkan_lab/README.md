# v1.0.22 Android Vulkan Lab

独立的 Java Activity + JNI 承载，不依赖游戏引擎。每个 Surface 代际运行一个
native 会话：先复用相邻 `engine_scale_lab` 核心做 1000 实例 CPU / GPU fixed /
（设备支持且已启用时）GPU Count 离屏内容对照，再进入真实
Surface/Swapchain/Present 循环（clear-only 帧，前 12 帧红/绿/蓝轮换，之后
稳态品红标记色供宿主截屏校验），直到 Java 侧请求停止。

## 呈现路径（FIX-07）

- Surface 先建，再按该 Surface 的 present 支持选 graphics 队列；
  `present_supported` 是硬断言，无 present 队列直接 BLOCKED，不再假阳性 PASS。
- 启用 `VK_KHR_swapchain`，查询 capabilities / formats / present modes 后选参
  （格式偏好 sRGB、present mode 偏好 FIFO、image count = min+1 夹取）。
- acquire / submit / present 循环，2 帧 in-flight；acquire semaphore 按帧槽、
  present semaphore 按 swapchain image 分配。present semaphore 仅在同一 image
  被重新 acquire（上一次 present 已退休的可观测信号）后才允许再次 signal，
  由 `presentation_state.h` 的状态机强制；OUT_OF_DATE 拒绝的 present 使信号量
  状态不可知，唯一恢复路径是 waitIdle 后重建 swapchain。
- `VK_SUBOPTIMAL_KHR` / `VK_ERROR_OUT_OF_DATE_KHR` / resize 触发以
  `oldSwapchain` 重建；旧 swapchain、view、framebuffer、present semaphore
  在检查过的 `vkDeviceWaitIdle` 之后才销毁。销毁顺序固定为
  waitIdle → swapchain 资源 → device → surface → instance，`ANativeWindow`
  引用最后释放。
- Java 侧：代际失效（onPause / surfaceDestroyed / 零尺寸 surfaceChanged /
  onDestroy）请求 native 停止并有界等待（10s）worker 退休，不只是丢弃结果；
  同 Surface 同尺寸重复调度合并，尺寸变化走 native resize 重建 swapchain，
  新 Surface 身份才开新代际。`loadLibrary` 失败降级为可见 FAIL，native 返回
  null 按失败处理。
- 纯逻辑（代际、调度合并、extent/imageCount/format 选择、present 结果分类、
  per-image 信号量退休、帧槽退休）在 `presentation_state.h`，Android 代码与
  Host 测试共用同一份语义：`host_tests/presentation_state_test.cpp` 可用
  `g++ -std=c++17` 直接编译运行，pytest 入口为
  `tests/test_v22_android_presentation_state.py`。

## 四层证据（不得相互替代）

| 层 | 证据 | 边界 |
|---|---|---|
| ① GPU 提交完成 | `present_pass` 的 `submit_fence_waits` | 只证明 submit 完成，不证明呈现退休 |
| ② Present 请求被接受 | `frames_accepted`、`present_result`、suboptimal/out_of_date 计数 | 接受 ≠ 显示 |
| ③ 实际画面显示 | 宿主验证器截屏品红标记像素占比 | App 内恒为 `display=NOT_OBSERVED`；截屏是外部证据 |
| ④ Presentation 资源退休 | `presentation_retirement`、`session_teardown order=wait_idle,swapchain,device,surface,instance` | 无 `VK_EXT_swapchain_maintenance1` present fence 时，waitIdle+销毁顺序是保守证据，不证明呈现引擎已释放每个旧 image |

## 当前状态：BLOCKED_ENVIRONMENT（真机与编译均未验证）

本轮开发主机无 JDK / Gradle / Android SDK / NDK / glslang / adb / 物理设备，
因此：

- **已开发未编译验证**：Java/JNI/C++ 呈现路径仅做静态审查；纯逻辑头文件已
  Host 编译运行通过。首次在工具链齐备环境构建时若有编译错误，属预期内待修，
  不得把本 README 的设计描述当作已运行证据。
- **模拟器呈现未复跑**：`verify_emulator.py` 已补 present_supported /
  validation / 截屏像素 / 退休顺序断言，但未在本机执行。
- **真机 BLOCKED_ENVIRONMENT**：`verify_physical_device.py` 已实现身份采集
  （型号/SoC/GPU/driver/Vulkan）、feature 支持/启用/执行三态、四层断言、
  前后台与旋转重建、持续运行温度/频率/电池采样、三组对照框架与归档结构；
  无 adb 或无授权设备时写 `BLOCKED_ENVIRONMENT` 回执并以 exit 2 退出，
  不模拟。GPU-driven 有界 A/B 计时与 tile 对照在 Android 承载上尚未接线，
  回执中明确记 `NOT_WIRED`；离屏 cpu/fixed/count 只证明内容正确性。
  USB 传输预算 ≤250 MB（脚本强制累计检查）。
- 模拟器 x86_64 通过 ≠ 真机呈现通过；arm64 构建成功 ≠ 真机可运行；
  软件 Vulkan / Mock ICD 结果不扩大为物理 GPU 结论。

## 构建与复验（工具链齐备时）

环境为 JDK 17、Gradle 8.11.1、AGP 8.9.0、Android platform 35、
Build Tools 35.0.0、NDK 27.0.12077973 和 CMake 3.22.1。SDK 路径由
`ANDROID_HOME` 或本地 Android Gradle 配置提供。将已有的 `glslangValidator`
和 `spirv-val` 加入 PATH，或设置 `V22_GLSLANG`、`V22_SPIRV_VAL`。
最低安装 API 为 28，实际诊断需要提供 Vulkan 1.2 的设备
（Manifest 以 `required=false` 声明 Vulkan 1.2 feature，不满足的设备
安装后报告 BLOCKED 而非被静默过滤）。

在 Tests 仓根目录执行：

```sh
gradle -p tests/fixtures/android_vulkan_lab :app:assembleDebug

# 模拟器：冷启动 present + 截屏像素、后台退休、恢复、旋转重建
python tests/fixtures/android_vulkan_lab/verify_emulator.py --serial emulator-5554 \
  --apk tests/fixtures/android_vulkan_lab/app/build/outputs/apk/debug/app-debug.apk \
  --out reports/my-android-vulkan-emulator-run

# 物理设备：身份/feature/四层/前后台/旋转 + 持续采样（可选）
python tests/fixtures/android_vulkan_lab/verify_physical_device.py --serial <adb-serial> \
  --apk tests/fixtures/android_vulkan_lab/app/build/outputs/apk/debug/app-debug.apk \
  --out reports/my-android-vulkan-physical-run \
  --sustain-seconds 300 --sample-interval-seconds 10
```

验证器只接受新的输出目录。真机归档结构为
`identity/ logs/ screenshots/ traces/ performance/ receipt.json`
（trace 目录当前记 `NOT_CAPTURED`，未配置 Perfetto 时不伪造）。
`--present-frames N` 可给会话设有限 present 帧数（经 Intent extra 下发）；
`--require-validation` 要求 validation layer 实际启用，否则只记录
`validation_enabled` 并断言 `validation_errors=0`。
