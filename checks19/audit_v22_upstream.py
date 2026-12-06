"""Map the fixed 368→370 Registry and Valid Usage changes to v22 review scope."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET


PINS = {
    "vk-368.xml": "d56ff7f1613c36b820998dbd8e184b79ec49dc44db63390185205fa15ebcd444",
    "vk-370.xml": "c063bcdbd06e9df7285044913bee4ac1588246141ababe7dec7028e89aa68b09",
    "validusage-368.json": "52698009f8357a1401e797aaed4f264991ed1c34d159eaba9a8da320ae675c94",
    "validusage-370.json": "a496c2b7778f8703c4e37c5e823d719307198bdfcfe025f916edcfad891b5321",
}

CONDITIONS = (
    (r"portability.?subset|portability_subset", "portability feature or legacy enumeration",
     "surface / hard_rules", "PENDING_APPLE_TARGET"),
    (r"cooperative.?vector|convert_cooperative_vector", "NV/EXT matrix conversion or cooperative-vector SPIR-V",
     "compute_pipeline / pipeline_barrier", "CONDITIONAL_PATH"),
    (r"descriptor.?heap|descriptor_mapping|resourceheap|samplerheap|untypedimagetexelpointer",
     "heap-based descriptors or explicit descriptor mapping",
     "descriptor / shader interface", "CONDITIONAL_PATH"),
    (r"drm.?syncobj", "DRM syncobj and timeline semaphore interop",
     "semaphore / external interop", "CONDITIONAL_PATH"),
    (r"shader.?early.?and.?late|earlyandlatefragment", "early/late fragment tests extension",
     "graphics pipeline / shader", "CONDITIONAL_PATH"),
    (r"ycbcr|Y′CBCR", "YCbCr conversion format with mipmaps",
     "image / sampled descriptor", "CONDITIONAL_PATH"),
    (r"AMDX|VkAccelerationStructure|vk.*AccelerationStructure|VkResourceDescriptorInfoEXT",
     "specific acceleration structure, ray/graph shader or descriptor",
     "ray tracing / descriptor", "CONDITIONAL_PATH"),
    (r"separate stencil usage", "defined layout transition on shader-read image with relevant aspect",
     "image_memory_barrier", "KNOWLEDGE_UPDATED"),
    (r"12556|09298|12562", "plane clear or imageless 2D view from a 3D image",
     "render_pass", "KNOWLEDGE_UPDATED"),
    (r"12569", "device extension with applicable instance extension dependency",
     "logical_device", "KNOWLEDGE_UPDATED"),
    (r"pointsize|07726|07724", "tessellation/geometry point-size interface",
     "graphics_pipeline", "CONDITIONAL_PATH"),
    (r"primitiveShadingRate|cooperativeMatrixSupportedStages|OpAbortKHR|DATA_GRAPH_BIT_ARM",
     "specialized shader stage or queue capability",
     "shader / device capability", "CONDITIONAL_PATH"),
    (r"BindIndexBufferIndirectCommand", "generated indexed command and indexType feature",
     "indirect draw / generated commands", "CONDITIONAL_PATH"),
    (r"robustBufferAccess2|CmdBindVertexBuffers2", "indexed or bound vertex-buffer range",
     "buffer bounds / indexed draw", "CONDITIONAL_PATH"),
    (r"CopyQueryPoolResultsToMemoryKHR", "host-visible query retrieval entry and graphics/compute queue",
     "query_pool", "CONDITIONAL_PATH"),
    (r"imageCreateMaxMipLevels|pNext-pNext|vkCreateEvent",
     "target-spec image limits, structure chain, or event valid usage",
     "API call-site check", "VERIFY_AT_CALL_SITE"),
)


def checked_sources(path):
    sources = {name: (path / name).read_bytes() for name in PINS}
    for name, expected in PINS.items():
        if hashlib.sha256(sources[name]).hexdigest() != expected:
            raise ValueError(f"upstream source hash mismatch: {name}")
    return sources


def vuid_map(raw, version):
    document = json.loads(raw)
    if document["version info"]["api version"] != version:
        raise ValueError(f"wrong Valid Usage version: {version}")
    result = {}
    for owner, groups in document["validation"].items():
        for condition, entries in groups.items():
            for row in entries:
                identity = (owner, condition, row["vuid"])
                if identity in result:
                    raise ValueError(f"duplicate Valid Usage coordinate: {identity}")
                result[identity] = row["text"]
    return result


def review(path):
    source = checked_sources(path)
    before = vuid_map(source["validusage-368.json"], "1.4.368")
    after = vuid_map(source["validusage-370.json"], "1.4.370")
    changes = {
        "added": after.keys() - before.keys(),
        "removed": before.keys() - after.keys(),
        "changed": {key for key in before.keys() & after.keys() if before[key] != after[key]},
    }
    records = []
    for change, identities in changes.items():
        for identity in sorted(identities):
            searchable = " ".join((*identity, re.sub(r"<[^>]*>", "", before.get(identity, "")),
                                   re.sub(r"<[^>]*>", "", after.get(identity, ""))))
            condition, affected, status = next(
                ((condition, area, status) for pattern, condition, area, status in CONDITIONS
                 if re.search(pattern, searchable, re.I)),
                ("needs explicit owner/condition review", "unassigned", "PENDING_SEMANTIC_REVIEW"),
            )
            records.append(dict(zip(("owner", "condition", "vuid"), identity)) |
                           {"change": change, "applies_if": condition, "review_area": affected,
                            "status": status, "target_execution": "NOT_RUN_FOR_THIS_VUID"})
    registries = []
    for version in ("368", "370"):
        registry = ET.fromstring(source[f"vk-{version}.xml"])
        registries.append({entry.attrib["name"]: entry.attrib for entry in registry.findall("./extensions/extension")})
    previous, current = registries
    registry_records = {}
    for name in sorted(previous.keys() ^ current.keys() | {"VK_KHR_portability_subset"}):
        revision = current.get(name) or previous[name]
        replacement = next((entry["name"] for entry in current.values()
                            if entry["number"] == revision["number"] and entry["name"] != name), None)
        registry_records[name] = {"before": previous.get(name), "after": current.get(name),
                                  "number_reused_by": replacement,
                                  "target_execution": "NOT_RUN"}
    return {"scope": "PINNED_SPEC_APPLICABILITY", "sources": PINS,
            "vuid_counts": {key: len(value) for key, value in changes.items()},
            "vuid_review_counts": Counter(row["status"] for row in records),
            "registry_changes": registry_records, "vuid_review": records}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("sources", type=Path)
    args = cli.parse_args()
    print(json.dumps(review(args.sources), ensure_ascii=False, indent=2))
