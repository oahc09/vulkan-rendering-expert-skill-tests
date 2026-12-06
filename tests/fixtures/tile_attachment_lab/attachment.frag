#version 450
layout(location = 0) out vec4 color;
#if defined(INPUT_ATTACHMENT)
layout(input_attachment_index = 0, set = 0, binding = 0) uniform subpassInput source;
#elif defined(SAMPLED_IMAGE)
layout(set = 0, binding = 0) uniform sampler2D source;
#endif

void main() {
    uvec2 pixel = uvec2(gl_FragCoord.xy);
#if defined(INPUT_ATTACHMENT)
    color = subpassLoad(source).brga;
#elif defined(SAMPLED_IMAGE)
    color = texelFetch(source, ivec2(pixel), 0).brga;
#else
    color = vec4(pixel.x & 255u, pixel.y & 255u, (pixel.x ^ pixel.y) & 255u, 255u) / 255.0;
#endif
}
