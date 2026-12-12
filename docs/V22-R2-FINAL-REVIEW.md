# Vulkan Expert Skill v1.0.22 R2 最终复审：缺陷、修复依据与独立复审要点

本文逐项记录 FIX-01..11 的问题、证据、修复、验证与剩余限制，供另一位 Agent 独立复审。结算口径见 [`V22-R2-FINAL-STATUS.md`](V22-R2-FINAL-STATUS.md) 与 [`coverage/v1.0.22/verification-matrix-r2-final.json`](../coverage/v1.0.22/verification-matrix-r2-final.json)。版本为 1.0.22 candidate-blocked；最终两仓 SHA 与 CI 见 `r2-final-pair.json` 与 PR CI 回执，本文不编造。

## FIX-01 GPU Timestamp 异常区间校验（P0）

- 问题：frame_ring、static/dynamic、diagnostic、tile、reduction 等路径的 GPU 区间只有有效位取模、无 host 窗口上界。反例：timestampValidBits=32、period=1 ns、host 窗口 60 ns、ticks 8→1，旧计算得 4,294,967,289 ns 并进入性能汇总；static 路径同样接受（host 2 ms、GPU span 4294.967289 ms）。仓库已有正确模型 `tools/query19.py` 的 `consume()`（identity/availability/upper_bound 全校验），但测量代码未复用。
- 证据：审计反例实测（修复前接受、合法 wrap 250→5@bits8 通过、availability=0 已拒绝、query19 对同一反例返回 INCONSISTENT_BOUND）。
- 修复：新增纯函数 `tests/fixtures/engine_scale_lab/timestamp_interval.py` 的 bound 校验并接入帧环、静态/动态、诊断、tile、reduction 等复用相同计算的模块：GPU 区间须不超过对应提交到 fence 完成观察的 host 外包窗口时长加容差；保留合法 wrap；区分逆序/不可用 query/跨队列/身份错误；只比较时长，不相减未校准的 CPU/GPU 绝对时间戳。旧归档缺 host bound 字段时标 bound 未验证，不冒充通过。
- 验证：`tests/test_v22_timestamp_interval.py`（正常、合法 wrap、不可能长区间、bound 缺失、availability 缺失/0/负数、非法 bits/period/tick、容差边界）、`tests/test_v22_frame_ring.py`（impossible interval、跨 run、跨 frame、错误 queue）、`tests/test_v22_static_measurement.py`、`tests/test_v22_reduction_timestamps.py`。修复前失败、修复后通过的反例保留在测试中。
- 剩余限制：修复后 GPU 重测未跑（本机无 GPU/glslang）；历史样本未按新判据复算（原始归档不可达）。V22-08 由 FAIL 升 PARTIAL。

## FIX-02 GPU Frame Ring 证据索引（P0）

- 问题：`evidence-index-r2-closeout.json` 无 frame-ring 条目；48,000 帧与四份回放 ZIP 只出现在状态文档文字中，仓内无 ZIP、无哈希、无回执（`reports/*` 被忽略）；本地工作树验收的身份（运行时 SHA、diff、二进制/Shader 哈希、GPU/Driver/OS/工具版本、轮次与失败记录）全部缺失。仅登记本机路径不能宣称独立可复核。
- 证据：干净克隆中 `reports/` 无 v22 目录；verify 脚本在干净克隆因本机归档缺失失败。
- 修复：最终证据索引 `coverage/v1.0.22/evidence-index-r2-final.json` 由主 agent 写入；48,000 帧与四 ZIP 在结算中明确标 `EVIDENCE_UNAVAILABLE` 并写解除条件（作者提供经脱敏可移交归档后由脚本从 plan/report/stdout 提取字段登记，再以回放复算）。旧两份索引冻结不改（哈希 pin，见下文）。
- 验证：结算文档与矩阵的证据可达性逐项标注；不补造哈希。
- 剩余限制：原件未取得前，帧环百分比结论不可独立复算；V22-09/10/13 保持 PARTIAL。

## FIX-03 Tile Attachment 统一归档与回放（P0）

- 问题：`checks19/replay_v22_bundle.py` 的 KINDS 只有五类，`pack tile_attachment` 被拒绝；tile 运行器判定与子进程执行耦合，样本无 run/frame/host/availability 身份，失败轮次不落记录。
- 修复：KINDS 增加 `tile_attachment`（六类齐全）；运行器抽纯判定函数供运行与回放共用，避免两套语义；覆盖 sampled 基线、input attachment、STORE/DONT_CARE 对照、强制 fallback、错误像素负控、时间戳与采样身份、完整轮次与失败记录。回放只读数据，不执行归档中携带的命令和二进制；保留外层 ZIP 哈希 pin、条目去重、展开上限与路径白名单。
- 验证：`tests/test_v22_tile_replay.py`（正常归档重建报告、错误 hash 拒绝、跨运行混入拒绝、缺失轮次/失败记录识别）；原有五类格式继续兼容；无 GPU 的 Host 环境可复算。
- 剩余限制：历史 tile 原始归档不可达，无法对旧归档复算；V22-13 保持 PARTIAL。

## FIX-04 任务台账与版本状态收敛（P0）

- 问题：台账停留在 DONE 4 / IN_PROGRESS 14 / NOT_STARTED 3 / BLOCKED 1，与实际代码脱节（tile 实验、回放、题集冻结、closeout 配对均已落地未同步）；证据引用在干净克隆全部不可达；版本停在 1.0.21。
- 修复：不直接改写冻结台账（哈希绑定，见下文），新增验证矩阵与最终结算文档逐项重审 22 项（八层状态、证据引用、可达性、剩余限制）；原 DONE 的 V22-14/16/18 统一降 PARTIAL 并注明子范围；Skill 升 1.0.22 candidate-blocked（本地提交 `2ed1ea6`），发布门槛未满足不宣称正式发布；旧配对与原始回执保留历史身份。
- 验证：矩阵 JSON 可解析且汇总计数与逐项一致（PASS 1 / PARTIAL 18 / BLOCKED 2 / UNVERIFIED 1）；分母 22、R2 12 包、历史 36、12 题均冻结，排除项 SCOPE-V22-01 不计分子。
- 剩余限制：最终配对与 CI 回执待主 agent 完成（FIX-11）；V22-21 候选 PARTIAL / 发布 BLOCKED。

## FIX-05 GPU-driven 实验复核（P1）

- 问题：容量边界仅测 capacity=0/8（无 visible、visible-1、n-1、>n）；feature 强制禁用三项一并关闭无法隔离单项；初始化失败点不含 sampler/set_layout/pipeline_layout/descriptor set/command buffer/frame-ring 创建；GPU Count 的 written 计数 Host 未读回校验；状态文档「容量边界通过」措辞强于覆盖。
- 修复：代码缺口补齐（容量边界用例、单项禁用组合、失败点补全、written 读回校验、判定不对称性说明）；结论语义保持不变：候选更慢或证据不足时保留 `KEEP_BASELINE` / `NEEDS_MEASUREMENT`，不预设 GPU-driven 优于 CPU。已验证且未受影响的实验优先复算归档，不重复完整 GPU 测量。
- 验证：Host 判定逻辑与合成复算（comparison/decision 方向与文档结论一致）；C++ 未编译、GPU 未重测。
- 剩余限制：原始样本本机归档，百分比不可复算；桌面单队列，持续热稳态/呈现/移动未测。V22-10/11/12 PARTIAL。

## FIX-06 移动 Tile 实验准备与验证（P1）

- 问题：sampled 与 input 路径为多变量对照；runner 不记录 validation layer 启用项，Sync Validation 声称仓内不可核验；input 创建期失败无回退；时间戳取模无 host 校验；无 Host 单元测试。
- 修复：判定函数抽取与 Host 测试（见 FIX-03）；plan 记录 validation 启用项、样本身份与 host 窗口；STORE/DONT_CARE 单变量对照与 fallback 三元组判定保留；不强制厂商专有扩展。
- 验证：Host 三元组/负控/中位数与回放测试通过；C++ 未编译，桌面 GPU 未重测。
- 剩余限制：桌面实验不证明移动 GPU 片上驻留或片外流量降低；无移动硬件与计数器，只保留已观察时间与逻辑附件访问结论。V22-13 PARTIAL。

## FIX-07 Android 真实 Surface / Swapchain / Present（P1）

- 问题：原承载是「Surface 探针 + 离屏诊断」，无 swapchain、无 acquire/present、无 semaphore；present 支持只打日志不强制（PASS 可假阳性）；代际隔离只隔离 UI 结果不取消 native 工作；零尺寸 surfaceChanged 不失效代际；验证器截屏不校验像素。submit fence 未被冒充 presentation 退休（因根本无 presentation），但加 present 后沿用 fence+waitIdle 模式将构成替代错误。
- 修复：新写呈现路径（选 present 队列、VK_KHR_swapchain、format/presentMode/capabilities 查询、acquire/submit/present、per-image semaphore、oldSwapchain 重建、OUT_OF_DATE/SUBOPTIMAL 处理、销毁改序、present_supported 强制断言）；区分 GPU 提交完成、Present 请求被接受、实际画面显示、Presentation 资源退休四层；生命周期状态机抽纯逻辑（`presentation_state.h`）并有 Host 测试（`tests/test_v22_android_presentation_state.py`）。
- 验证：Host 纯逻辑测试；**未编译、未运行**（本机无 JDK/Gradle/SDK/NDK/glslang/adb）。
- 剩余限制：编译与模拟器/真机呈现验证待工具链环境；V22-16 PARTIAL。

## FIX-08 真实 Android GPU 验证（P1）

- 问题：无物理设备、无 adb、无工具链；`BLOCKED_ENVIRONMENT` 登记名此前未落地；现有验证器硬拒绝非模拟器。
- 修复：实现真机验证器 `tests/fixtures/android_vulkan_lab/verify_physical_device.py`（设备/GPU/Driver 身份、feature 与执行路径采集入口；无 adb 或无授权设备时写 `BLOCKED_ENVIRONMENT` 回执并以 exit 2 退出），Host 测试 `tests/test_v22_android_verify.py` 覆盖阻塞回执；README 登记当前状态与最小复现命令。
- 验证：Host 阻塞路径测试；真机未执行。
- 剩余限制：GPU-driven 有界 A/B、tile 对照、三组性能对照、持续/温度/频率/功耗、前后台与 Surface 重建、日志画面 Trace 归档全部待已授权真机。V22-17 BLOCKED（BLOCKED_ENVIRONMENT），不阻塞其他任务，不伪造通过。

## FIX-09 实际技能行为测试（P1）

- 问题：V22-03 六题与 rubric 已冻结且文件隔离，但未接入 runner；无真实 Live 结果；12 题效率对照与 36 项零执行；隔离依赖流程纪律（rubric 与题面同仓共置、wrapper 无沙箱）；触发/R1–R5/G1–G6/路由正确性无自动验证。
- 修复：V22-03 独立 cohort 接线（六题注册、prompt 仅 id/prompt 校验、人工评分表生成、轨迹检查），Host 测试 `tests/test_v22_live_cohort.py`；评分标准与参考答案与被测模型输入隔离登记。
- 验证：Host 接线与隔离校验测试；**Live 未执行**，无模型原始回答/usage，不以模拟回答冒充。
- 剩余限制：真实触发、硬规则读取与遵守、路由命中、R1–R5/G1–G6、幻觉检查与可执行验证路径均待真实宿主环境。V22-20 UNVERIFIED；36 项全 UNVERIFIED；12 题未测。

## FIX-10 技能包最终一致性审查（P1）

- 问题：结构计数属实（197 参考 Markdown、41 案例入口、103 路由目标/104 处引用、200 文件包、19 硬规则、八模块、R1–R5、G1–G6，导航与静态检查通过，相对链接 0 失效）；真实问题为案例证据标注覆盖不足（41 例仅 11 例有设计/非真机标注）、个别无绑定量化的「实测」表述、入口层「真实案例」措辞与正文构成不一致、AGENSI_RELEASE.md 版本过期、check-skill --max-files 口径陷阱（213 全树 vs 200 白名单包）。
- 修复：Skill 升 1.0.22 candidate-blocked 并补案例证据标注与时间戳 bound 知识判据（提交 `2ed1ea6`）；不为降低文件数删除有效知识，不另建重复知识体系；旧版本兼容分支保留。
- 验证：结构计数与链接检查（审计实跑）；最终静态/导航检查随 FIX-11 完整回归执行。
- 剩余限制：案例标注与绝对化表述仍有剩余项，独立专家复核未做；Knowledge 封板 PARTIAL。

## FIX-11 精确配对与完整回归（待主 agent 完成）

- 状态：**尚未完成，不得声称已通过。** 最终配对（`r2-final-pair.json`）、候选包 manifest、Skill 静态检查、Host 合同检查、单元测试、导航与知识索引检查、新增定向测试、完整离线回归、运行时包构建（文件数量、逐文件 SHA-256、ZIP CRC）与远端 CI 回归，由主 agent 在授权提交与 CI 流程中完成并归档原始证据；结论以 PR CI 回执为准。禁止使用旧配对 PASS 证明新代码通过；如完整回归失败，先定位根因、最小修复、重跑受影响测试，最后重跑完整回归。

## 独立复审要点（复跑命令）

在 Tests 仓根目录执行（需 Python 3；pytest 需另行安装，CI 以 pip 安装 pytest+pyyaml 后运行）：

```sh
# 定向测试：时间戳 bound、帧环、静态测量、reduction、tile 回放、Android 状态机与验证器、Live cohort 接线
python3 -m pytest tests/test_v22_timestamp_interval.py tests/test_v22_frame_ring.py \
  tests/test_v22_static_measurement.py tests/test_v22_reduction_timestamps.py \
  tests/test_v22_tile_replay.py tests/test_v22_replay_bundle.py \
  tests/test_v22_android_presentation_state.py tests/test_v22_android_verify.py \
  tests/test_v22_live_cohort.py

# 归档回放（只读数据，不执行归档内命令/二进制；pack 的 kind 含 tile_attachment）
python3 checks19/replay_v22_bundle.py pack tile_attachment <root> <archive.zip>
python3 checks19/replay_v22_bundle.py replay <archive.zip> --expected-sha256 <zip-sha256>

# 证据索引校验（本机归档缺失时应结构化报告不可用，而非冒充通过）
python3 checks19/verify_v22_evidence_index.py coverage/v1.0.22/evidence-index-r2-closeout.json --root .

# 历史配对校验（旧配对保留历史身份；最终配对见 r2-final-pair.json 与 PR CI 回执）
python3 checks19/check_pair.py --pair v1.0.22-r2-closeout --skill ../vulkan-rendering-expert-skill

# 导航/案例/路由/包计数（Skill 仓）
python3 scripts/check_r2_navigation.py
python3 checks19/verify_r2_navigation.py ../vulkan-rendering-expert-skill

# 矩阵自检：JSON 可解析且汇总计数与逐项一致
python3 -c "import json,collections; d=json.load(open('coverage/v1.0.22/verification-matrix-r2-final.json')); c=collections.Counter(t['layers']['final'] for t in d['tasks']); assert dict(c)==d['summary']['final_counts'] and sum(c.values())==22; print(c)"
```

复审时注意：原始桌面归档多为 LOCAL_ONLY / EVIDENCE_UNAVAILABLE，干净克隆中不可达是已登记事实，不是复审失败；不得把 SKIP 计为 PASS，不得把模拟器/软件 Vulkan 结果扩大为真机结论。

## 哈希绑定处理说明

实测 SHA-256：`tasks.json` = `226201dbf1171c663f75e5c05d389f5c98fac8f067d6aa9d6b2c29394e55ac36`，恰为三个 R2 pair 文件中的 `v22_task_registry_sha256`；`evidence-index-r2.json` 与 `evidence-index-r2-closeout.json` 亦为 pair 对应 pin。`checks19/check_pair.py` 在校验任一 R2 pair 时比对当前工作区这三个文件的哈希。因此：

- `tasks.json` 与旧两份 evidence index **冻结不改**，保留为原登记与历史身份；直接编辑会使 r2-a / r2-04 / r2-closeout 三个历史配对在当前树上校验失败。
- 最终结算由新文件承接：`verification-matrix-r2-final.json`（引用 tasks.json 的 SHA-256 并声明其为冻结登记）、`evidence-index-r2-final.json`（主 agent 写入）、`V22-R2-FINAL-STATUS.md` / 本文件。
- 旧版本固定配对与原始回执不覆盖；最终配对以新清单 `r2-final-pair.json` 与 PR CI 回执为准。

## 未完成项及阻塞原因

| 未完成项 | 阻塞原因 | 解除条件 |
|---|---|---|
| FIX-11 最终配对、完整回归、PR 与 CI 回执 | 待主 agent 在授权流程中完成 | 以 `r2-final-pair.json` 与 PR CI 回执为准 |
| 48,000 帧与四份回放 ZIP 证据闭环 | 原件未随仓交付，EVIDENCE_UNAVAILABLE | 作者提供脱敏可移交归档后登记并回放复算 |
| FIX-05/06 修复后 GPU 重测 | 本机无 GPU/glslang，C++ 未编译 | 桌面 Vulkan 设备 + shader 编译器 |
| FIX-07 Android 编译与呈现运行验证 | 无 JDK/Gradle/SDK/NDK/glslang/adb | 工具链齐备 + 模拟器或真机 |
| V22-17 真机持续/热/呈现 | BLOCKED_ENVIRONMENT，无已授权物理设备 | 已授权物理 Android 设备 |
| V22-20 Live 六题、12 题效率对照、36 项 | 无真实模型/宿主环境 | 真实宿主 + 机械隔离部署后执行并评分 |
| 案例证据标注与绝对化表述剩余项、独立专家复核 | 本轮收敛范围外剩余 | 后续版本逐例标注与独立复核 |
