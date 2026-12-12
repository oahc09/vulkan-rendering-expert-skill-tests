# Desktop attachment access lab

The fixture renders an identical 65×49 RGBA8 pattern with two paths. The
sampled baseline uses a separate producer pass and a pixel-aligned texel fetch.
The candidate uses a traditional two-subpass render pass with an input
attachment and a framebuffer-region dependency. The path comparison holds
intermediate store at `STORE`. A separate input-attachment comparison varies
only the intermediate store operation between `STORE` and `DONT_CARE`.
Both paths compare every output byte with a
CPU pixel oracle before and after measurement.

Compile `probe.cpp` as C++17 against the Vulkan loader. Compile the vertex
shader as `fullscreen.spv` and the fragment shader three times as
`producer.spv`, `sampled.spv` (`-DSAMPLED_IMAGE=1`) and `input.spv`
(`-DINPUT_ATTACHMENT=1`), using Vulkan 1.2 as the SPIR-V target. Validate all
four binaries with `spirv-val`. Select an adapter by Vulkan device UUID.

```sh
# Enable the installed Khronos Validation Layer with synchronization validation.
python run.py --exe /build/tile_probe --shaders /build/shaders --device "$uuid" --out /new/check
# Use the same device and build with the Validation Layer absent for timing.
python run.py --exe /build/tile_probe --shaders /build/shaders --device "$uuid" --out /new/time --timing
```

The correctness run checks actual input-attachment selection, forced sampled
fallback, and refusal of a deliberately wrong pixel reference. Unsupported
input-attachment capability leaves the result at sampled fallback. Timing
preserves raw same-queue timestamps and reports medians for three rounds.
The interval covers both render passes or both subpasses. The fixture
does not observe tile residency, external memory traffic, mobile thermals or
presentation. It does not exercise Dynamic Rendering Local Read, MSAA or
vendor-specific tile extensions.

The intermediate attachment keeps `finalLayout` at
`VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL` in both store modes: `DONT_CARE`
drops the content-preservation obligation after the render pass, it does
not skip the layout transition, and neither setting by itself proves that
tile memory stayed on chip or that external traffic fell. Only the
store operation differs between the `input-store` and `auto` arms.

Each timed sample records its frame index, raw ticks, availability and the
enclosing host window (submission through observed fence completion); the
runner and offline replay reject GPU intervals longer than that window.
The plan records the run identity and the validation-layer environment
(`VK_LAYER_ENABLES` and related variables) actually present, so a
synchronization-validation claim can be checked against what was
requested. If creating the input-attachment path fails, the probe falls
back to the sampled path and reports `creation_fallback` in the info row;
capability-based fallback semantics are unchanged. A run directory packs
with `checks19/replay_v22_bundle.py pack tile_attachment <run-dir> <zip>`;
replay re-judges the raw trial bytes without executing archived commands
or binaries. Shader hashes are verified only when the `.spv` files are
packed under `shaders/`; the probe binary hash is recorded identity only.
