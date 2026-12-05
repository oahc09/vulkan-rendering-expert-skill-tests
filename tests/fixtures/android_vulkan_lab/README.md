# v1.0.22 Android Vulkan Lab

这是独立的 Java Activity 和 JNI 承载。它复用相邻 `engine_scale_lab` 的 Vulkan 实验核心与着色器，不依赖游戏引擎。应用在 Java 工作线程串行处理 Surface 代际，JNI 获取 `ANativeWindow`，对实际所选物理设备建立 Android `VkSurfaceKHR` 并查询对应队列的呈现能力。

诊断在固定的 1000 实例场景比较 CPU、GPU fixed 和设备支持且已启用的 GPU Count 路径。输出包含内容比较、能力快照、独立 Trace section 和生命周期日志。Surface 重建时使用新代际，过期结果不能覆盖当前界面。窗口中的 Surface 区域留空，离屏内容以 Vulkan 读回确认。当前阶段未创建 swapchain 或提交 present。

## 构建与模拟器复验

环境为 JDK 17、Gradle 8.11.1、AGP 8.9.0、Android platform 35、Build Tools 35.0.0、NDK 27.0.12077973 和 CMake 3.22.1。SDK 路径由 `ANDROID_HOME` 或本地 Android Gradle 配置提供。将已有的 `glslangValidator` 和 `spirv-val` 加入 PATH，或设置 `V22_GLSLANG`、`V22_SPIRV_VAL` 指向对应程序。Gradle 编译并校验 Vulkan 1.2 SPIR-V，再将其放入 APK。最低安装 API 为 28，实际诊断需要提供 Vulkan 1.2 的设备。

在 Tests 仓根目录执行：

```sh
gradle -p tests/fixtures/android_vulkan_lab :app:assembleDebug
python tests/fixtures/android_vulkan_lab/verify_emulator.py --serial emulator-5554 \
  --apk tests/fixtures/android_vulkan_lab/app/build/outputs/apk/debug/app-debug.apk \
  --out reports/my-android-vulkan-emulator-run
```

验证器只接受指定模拟器和新的输出目录。它安装 APK、等待冷启动与后台恢复的原生结果、旋转重建 Activity 和 Surface、恢复原旋转设置，保留 ADB 退出码、进程日志、屏幕图和 SHA-256 回执。APK 含 x86_64 与 arm64-v8a，当前模拟器实际执行 x86_64。arm64 构建成功仍需物理设备安装与运行验证。
