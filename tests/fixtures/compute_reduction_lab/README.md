# V22-14 integer workgroup reduction

This desktop probe shares Vulkan context ownership, queue selection, submission
and fence retirement with the Engine Scale Lab. Its independent compute
initializer creates two storage buffers, a descriptor set and compute
pipelines. It needs only one SPIR-V module and specializes constant 0 to choose
either 32 or 64 local invocations. Input length, segment size (128), shared array size, input
distribution and expected integer results remain fixed. No subgroup operations
are used. The probe records the device-reported subgroup size, stages and
operations separately from the workgroup width.

Prepare a fresh shader directory containing only `reduce.comp.spv`. Compile it with
`glslangValidator -V --target-env vulkan1.2 reduce.comp -o <shader-dir>/reduce.comp.spv`.
Validate with `spirv-val --target-env vulkan1.2` and keep the disassembly.
Build `probe.cpp` with C++17, Vulkan headers and the platform loader. Build
`queue_policy_probe.cpp` separately as a host-only control for compute-capable
queue selection. The reduction prefers a dedicated compute queue and can
dispatch on a graphics-capable queue when it also supports compute. Run
`reduce <shader-dir> <device-uuid> check` and
`reduce <shader-dir> <device-uuid> wrong-reference` with the validation layer.
The latter deliberately changes the CPU expected value and must fail. Running
`check` against an empty shader directory must also fail.
Run `reduce <shader-dir> <device-uuid> timing` separately with the validation
layer inactive. Archive stdout, stderr and the exit code per attempt.

The boundary cases cover 0, 1, 127, 128, 129 and 997 elements. Exact per-segment
GPU readback must match the CPU integer reference. The output immediately
after the dispatched range must retain its sentinel. The timing run dispatches
65,537 elements, uses three 32/64 comparisons with alternating order, and
excludes two warm-up samples on each side of each comparison. The host verifies
all reductions after the fence, outside the GPU timestamp interval.

| Producer | Consumer | Dependency and range |
|---|---|---|
| Coherent host writes to input and guard | Reduction reads input and writes output | HOST_WRITE → COMPUTE_SHADER read/write, with prior submission retired |
| Lane writes in the workgroup | Following tree step reads shared values | Uniform workgroup barrier at initialization and each reduction step |
| Compute writes to output | CPU verification | SHADER_WRITE → HOST_READ plus queue submission fence |
| Two queue timestamps | Host reads queries | Fence, explicit availability, queue valid bits and timestamp period |

The timing result is a modulo difference between two timestamps on the same
queue. It covers the bounded dispatch interval and neither thermal steady
state nor presentation. The result does not compare subgroup algorithms.
