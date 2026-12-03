# SPDX-License-Identifier: BSD-3-Clause
"""Topology2 (.conf) serializer and standalone testbench harness generator."""

from __future__ import annotations
import os
import re
from typing import Dict, List, Set, Tuple

from .model import ConfigNode, GraphNode, GraphViewModel


# Non-instance metadata attributes that belong to Class definitions rather than Object instances
CLASS_ONLY_SCALARS = {
    "uuid",
    "type",
    "index",
    "instance",
    "direction",
    "is_pages",
    "bss_size",
    "cpc",
    "no_pm",
    "num_input_pins",
    "num_output_pins",
    "num_input_audio_formats",
    "num_output_audio_formats",
    "included_param_file",
    "included_conf",
}


def serialize_config_node(node: ConfigNode, indent: int = 0) -> str:
    """Serialize a ConfigNode tree into alsaconf / topology2 text."""
    pad = "\t" * indent
    if node.node_type == "scalar":
        val_str = str(node.value)
        if val_str == "":
            return ""
        if "$" in val_str and any(c in val_str for c in (" ", "\t")) and not (
            val_str.startswith('"') or val_str.startswith("'")
        ):
            val_str = f"'{val_str}'"
        else:
            val_str = _fmt_conf_scalar(val_str)
        return f"{pad}{node.key}\t{val_str}\n"

    if node.node_type == "array":
        lines = [f"{pad}{node.key} [\n"]
        for ch in node.children:
            if ch.node_type == "scalar" or (
                not ch.children and ch.key != "{}" and not ch.key.startswith("[")
            ):
                elem_v = ch.value if str(ch.value) != "" else ch.key
                if str(elem_v) != "":
                    lines.append(f"{pad}\t{_fmt_conf_scalar(str(elem_v))}\n")
                continue
            lines.append(f"{pad}\t{{\n")
            for sub in ch.children:
                s = serialize_config_node(sub, indent + 2)
                if s:
                    lines.append(s)
            lines.append(f"{pad}\t}}\n")
        lines.append(f"{pad}]\n")
        return "".join(lines)

    lines = [f"{pad}{node.key} {{\n"]
    for ch in node.children:
        s = serialize_config_node(ch, indent + 1)
        if s:
            lines.append(s)
    lines.append(f"{pad}}}\n")
    return "".join(lines)


def _extract_active_pipeline_ids(vm: GraphViewModel) -> List[int]:
    """Return the ordered active testbench pipeline IDs from enabled TestbenchIO nodes,
    ordered top-to-bottom by the vertical (y) positions of the PCMs in the Main Graph.
    When both testbench-source and testbench-sink nodes are enabled, returns the pipelines
    lying on paths between enabled sources and enabled sinks.
    """
    enabled_sources = [
        node
        for node in vm.nodes.values()
        if node.class_category == "TestbenchIO"
        and node.class_name == "testbench-source"
        and str(node.config.get_scalar("enabled", "false")).lower() == "true"
    ]
    enabled_sinks = [
        node
        for node in vm.nodes.values()
        if node.class_category == "TestbenchIO"
        and node.class_name == "testbench-sink"
        and str(node.config.get_scalar("enabled", "false")).lower() == "true"
    ]
    enabled_sources.sort(key=lambda n: (n.y, n.x))
    enabled_sinks.sort(key=lambda n: (n.y, n.x))

    src_pids: List[int] = []
    for node in enabled_sources:
        tp_str = str(node.config.get_scalar("target_pipelines", "")).strip()
        for m in re.findall(r"\d+", tp_str):
            pid = int(m)
            if pid not in src_pids:
                src_pids.append(pid)

    snk_pids: List[int] = []
    for node in enabled_sinks:
        tp_str = str(node.config.get_scalar("target_pipelines", "")).strip()
        for m in re.findall(r"\d+", tp_str):
            pid = int(m)
            if pid not in snk_pids:
                snk_pids.append(pid)

    if src_pids and snk_pids:
        snk_set = set(snk_pids)
        inter = [p for p in src_pids if p in snk_set]
        if inter:
            return inter
        combined = list(src_pids)
        for p in snk_pids:
            if p not in combined:
                combined.append(p)
        return combined
    if src_pids:
        return src_pids
    if snk_pids:
        return snk_pids

    pipe_ids = sorted(vm.containers.keys())
    if 1 in pipe_ids and 2 in pipe_ids:
        return [1, 2]
    if 0 in pipe_ids and 1 in pipe_ids:
        return [0, 1]
    if len(pipe_ids) >= 2:
        return pipe_ids[:2]
    if len(pipe_ids) == 1:
        return pipe_ids
    return [1, 2]


def _has_structural_or_param_edits(vm: GraphViewModel) -> bool:
    """Return True if modules, routes, or control_bytes parameter files were modified on a topology graph."""
    if getattr(vm, "graph_structure_modified", False):
        return True
    if any(e.id.startswith("user_edge_") for e in vm.edges):
        return True
    if any(
        c.class_name == "custom" or c.enabled_by == "Added from Object View"
        for c in vm.containers.values()
    ):
        return True
    return False


def _extract_ordered_proc_nodes(vm: GraphViewModel, active_pids: List[int]) -> List[GraphNode]:
    """Extract processing Widget nodes along the active pipeline chain in signal-flow order."""
    from collections import deque

    copier_classes = {
        "host-copier",
        "dai-copier",
        "alh-dai-copier",
        "alh-copier",
        "mixin",
        "mixout",
        "module-copier",
        "pipeline",
        "virtual",
    }

    def is_proc_widget(n: GraphNode) -> bool:
        return n.class_category == "Widget" and n.class_name not in copier_classes

    # Build adjacency map from audio/TestbenchIO edges
    adj: Dict[str, List[str]] = {}
    for e in vm.edges:
        u = vm.nodes.get(e.source_node)
        v = vm.nodes.get(e.sink_node)
        if not u or not v:
            continue
        if u.class_category == "Control" or v.class_category == "Control":
            continue
        adj.setdefault(u.id, []).append(v.id)

    ordered: List[GraphNode] = []
    visited_nids: Set[str] = set()

    # 1. Start BFS/walk from enabled testbench-source node(s)
    enabled_sources = [
        n for n in vm.nodes.values()
        if n.class_category == "TestbenchIO"
        and n.class_name == "testbench-source"
        and str(n.config.get_scalar("enabled", "false")).lower() == "true"
    ]
    queue: deque[str] = deque()
    for snode in enabled_sources:
        queue.append(snode.id)
        if snode.parent_node_id and snode.parent_node_id in vm.nodes:
            queue.append(snode.parent_node_id)

    while queue:
        curr_id = queue.popleft()
        if curr_id in visited_nids:
            continue
        visited_nids.add(curr_id)
        curr_node = vm.nodes.get(curr_id)
        if curr_node and is_proc_widget(curr_node):
            ordered.append(curr_node)
        for nxt_id in adj.get(curr_id, []):
            if nxt_id not in visited_nids:
                queue.append(nxt_id)

    # 2. Include any additional processing widgets in active_pids (or custom pipelines, or all if non-topology)
    target_pid_set = set(active_pids)
    for pid, cont in vm.containers.items():
        if cont.class_name == "custom" or cont.enabled_by == "Added from Object View":
            target_pid_set.add(pid)

    remaining: List[GraphNode] = []
    for node in vm.nodes.values():
        if not is_proc_widget(node) or node in ordered:
            continue
        if vm.view_kind != "topology" or not target_pid_set or node.pipeline_id in target_pid_set:
            remaining.append(node)

    if remaining:
        def _sort_key(n: GraphNode) -> Tuple[int, float]:
            pid = n.pipeline_id if n.pipeline_id is not None else 0
            cont = vm.containers.get(pid)
            is_cap = bool(cont and "capture" in cont.direction.lower())
            return (pid, -n.x if is_cap else n.x)

        remaining.sort(key=_sort_key)
        ordered.extend(remaining)

    return ordered


def _resolve_bytes_param_include(
    pfile: str,
    wclass: str,
    topology2_root: str,
) -> str:
    """Resolve a Control.bytes included_param_file path to a topology2_root-relative include string."""
    raw = pfile.strip().strip('"').strip("'")
    if not raw or raw.startswith("Choose ") or raw.startswith("("):
        return ""
    if os.path.isabs(raw):
        try:
            rel = os.path.relpath(raw, topology2_root)
            if not rel.startswith("..") and os.path.isfile(os.path.join(topology2_root, rel)):
                return rel
        except ValueError:
            pass
    for prefix in ("", "include/", "include/components/", f"include/components/{wclass}/"):
        cand = prefix + (os.path.basename(raw) if prefix.endswith(f"{wclass}/") else raw)
        if os.path.isfile(os.path.join(topology2_root, cand)):
            return cand
    return ""


def generate_compilable_conf(
    vm: GraphViewModel,
    topology2_root: str,
    target_platform: str = "mtl",
    target_harness: str = "hda_analog",
    extra_platform_conf: str = "",
    prefer_full_topology: bool = False,
) -> Tuple[str, str, List[int]]:
    """Generate a compilable Topology2 .conf string for the current GraphViewModel.

    Returns:
        (conf_text, defines_str, pipeline_ids_for_testbench)
    """
    if prefer_full_topology and vm.view_kind == "topology":
        return _generate_full_topology_conf(
            vm,
            topology2_root,
            target_platform=target_platform,
        )
    if (
        vm.view_kind == "topology"
        and vm.source_file
        and os.path.isfile(vm.source_file)
        and not _has_structural_or_param_edits(vm)
    ):
        return _generate_modified_topology_conf(
            vm,
            topology2_root,
            target_platform=target_platform,
            extra_platform_conf=extra_platform_conf,
        )
    return _generate_standalone_harness_conf(
        vm,
        topology2_root,
        target_platform=target_platform,
        target_harness=target_harness,
        extra_platform_conf=extra_platform_conf,
    )


def _generate_modified_topology_conf(
    vm: GraphViewModel,
    topology2_root: str,
    target_platform: str = "mtl",
    extra_platform_conf: str = "",
) -> Tuple[str, str, List[int]]:
    """Serialize the machine topology with any user edits applied."""
    with open(vm.source_file, "r", encoding="utf-8", errors="replace") as f:
        base_text = f.read()

    defines_parts = []
    if vm.target_variant and vm.target_variant.defines_str:
        defines_parts.append(vm.target_variant.defines_str)
    if target_platform and not any("PLATFORM=" in p for p in defines_parts):
        if "IncludeByKey.PLATFORM" in base_text or "PLATFORM" in base_text:
            defines_parts.append(f"PLATFORM={target_platform}")

    extra_blocks: List[str] = []
    def_node = vm.root_config.get_child("Define (Active Variables)")
    if def_node and vm.dirty:
        def_lines = ["Define {\n"]
        for ch in def_node.children:
            if ch.node_type == "scalar" and ch.origin == "instance" and ch.value != "":
                val_s = str(ch.value).strip()
                if val_s.lstrip("-").isdigit() or val_s.startswith("0x"):
                    def_lines.append(f"\t{ch.key}\t{val_s}\n")
                elif (val_s.startswith("'") and val_s.endswith("'")) or (
                    val_s.startswith('"') and val_s.endswith('"')
                ):
                    def_lines.append(f"\t{ch.key}\t{val_s}\n")
                else:
                    def_lines.append(f"\t{ch.key}\t'{val_s}'\n")
        if len(def_lines) > 1:
            def_lines.append("}\n")
            extra_blocks.append("".join(def_lines))

    tb_pipes = _extract_active_pipeline_ids(vm)

    full_text = base_text
    if extra_blocks:
        full_text = base_text + "\n# --- GUI Edits ---\n" + "\n".join(extra_blocks)
    full_text = ensure_manifest_metadata_header(full_text, vm)

    return (full_text, ",".join(defines_parts), tb_pipes)


def _generate_standalone_harness_conf(
    vm: GraphViewModel,
    topology2_root: str,
    target_platform: str = "mtl",
    target_harness: str = "hda_analog",
    extra_platform_conf: str = "",
) -> Tuple[str, str, List[int]]:
    """Generate a self-contained, compilable Topology2 testbench harness wrapping the current graph.

    Uses the topology2/include/bench/ pattern so any Processing Module or Pipeline graph can
    be compiled by alsatplg -p and executed in sof-testbench4 -p 1,2 immediately.
    """
    active_pids = _extract_active_pipeline_ids(vm)
    proc_nodes = _extract_ordered_proc_nodes(vm, active_pids)
    if not proc_nodes:
        # Default to a single gain widget if the selection has no processing modules
        proc_nodes = [
            GraphNode(
                id="gain.1.1",
                title="gain.1.1",
                subtitle="Widget.gain",
                category="widget",
                class_category="Widget",
                class_name="gain",
                instance_id="1",
                pipeline_id=1,
            )
        ]

    comp_includes: Set[str] = {"include/components/gain.conf"}
    for n in proc_nodes:
        for sub_dir in ("include/components", "include/components/cavs"):
            inc_rel = f"{sub_dir}/{n.class_name}.conf"
            if os.path.isfile(os.path.join(topology2_root, inc_rel)):
                comp_includes.add(inc_rel)
                break
    inc_lines = "\n".join(f"<{inc}>" for inc in sorted(comp_includes))

    w_blocks: List[str] = []
    chain_names: List[str] = ["host-copier.0.playback"]
    used_counts: Dict[str, int] = {}
    used_kctl_names: Set[str] = set()

    for idx, n in enumerate(proc_nodes):
        wclass = n.class_name
        inst_num = used_counts.get(wclass, 0) + 1
        used_counts[wclass] = inst_num

        # Inspect child Control nodes attached to `n` on the graph
        child_ctrls = [
            cnode for cnode in vm.nodes.values()
            if cnode.parent_node_id == n.id and cnode.class_category == "Control"
        ]
        bytes_cnode = next((c for c in child_ctrls if c.class_name == "bytes"), None)
        mixer_cnode = next((c for c in child_ctrls if c.class_name == "mixer" and c.instance_id == "1"), None)
        if mixer_cnode is None:
            mixer_cnode = next((c for c in child_ctrls if c.class_name == "mixer"), None)
        enum_cnode = next((c for c in child_ctrls if c.class_name == "enum"), None)

        raw_pfile = ""
        if bytes_cnode is not None:
            raw_pfile = str(bytes_cnode.config.get_scalar("included_param_file", "")).strip()
        if not raw_pfile:
            ctrl_grp = n.config.get_child("Object.Control")
            if ctrl_grp:
                b_cfg = ctrl_grp.get_child("bytes.1")
                if b_cfg:
                    raw_pfile = str(b_cfg.get_scalar("included_param_file", "")).strip()

        resolved_bytes_inc = _resolve_bytes_param_include(raw_pfile, wclass, topology2_root)

        custom_ctrl_blocks: List[str] = []
        if resolved_bytes_inc:
            b_name = ""
            if bytes_cnode is not None:
                b_name = str(bytes_cnode.config.get_scalar("name", "")).strip().strip('"').strip("'")
            if not b_name or b_name in used_kctl_names:
                suffix = f" {inst_num}" if inst_num > 1 else ""
                b_name = f"Analog Playback {wclass.upper()}{suffix} bytes"
            used_kctl_names.add(b_name)
            if bytes_cnode is not None:
                bytes_cnode.config.set_scalar("name", b_name, origin="instance")
            custom_ctrl_blocks.append(
                f'\tObject.Control.bytes."1" {{\n\t\tname\t\'{b_name}\'\n\t\t<{resolved_bytes_inc}>\n\t}}'
            )

        if mixer_cnode is not None and (wclass == "gain" or resolved_bytes_inc):
            m_name = str(mixer_cnode.config.get_scalar("name", "")).strip().strip('"').strip("'")
            if not m_name or m_name in used_kctl_names:
                is_sw = str(mixer_cnode.config.get_scalar("max", "")).strip() == "1"
                mkind = "switch" if is_sw else "volume"
                suffix = f" {inst_num}" if inst_num > 1 else ""
                m_name = f"Analog Playback {wclass.upper()}{suffix} {mkind}"
            used_kctl_names.add(m_name)
            mixer_cnode.config.set_scalar("name", m_name, origin="instance")
            custom_ctrl_blocks.append(
                f'\tObject.Control.mixer."1" {{\n\t\tname\t\'{m_name}\'\n\t}}'
            )

        if enum_cnode is not None and resolved_bytes_inc:
            e_name = str(enum_cnode.config.get_scalar("name", "")).strip().strip('"').strip("'")
            if not e_name or e_name in used_kctl_names:
                suffix = f" {inst_num}" if inst_num > 1 else ""
                e_name = f"Analog Playback {wclass.upper()}{suffix} enum"
            used_kctl_names.add(e_name)
            enum_cnode.config.set_scalar("name", e_name, origin="instance")
            custom_ctrl_blocks.append(
                f'\tObject.Control.enum."1" {{\n\t\tname\t\'{e_name}\'\n\t}}'
            )

        if custom_ctrl_blocks:
            ctrl_inc = "\n" + "\n".join(custom_ctrl_blocks)
        else:
            # Fallback to include/bench/ control bytes or controls config for this component
            ctrl_inc = ""
            for cand in (
                f"include/bench/{wclass}_control_bytes_playback.conf",
                f"include/bench/{wclass}_controls_playback.conf",
            ):
                if os.path.isfile(os.path.join(topology2_root, cand)):
                    if inst_num == 1:
                        ctrl_inc = f"\n\t<{cand}>"
                    break

        custom_scalars: List[str] = []
        for ch in n.config.children:
            if (
                ch.node_type == "scalar"
                and ch.origin == "instance"
                and ch.key not in CLASS_ONLY_SCALARS
                and not ch.key.startswith("num_")
                and ch.value != ""
            ):
                val_s = str(ch.value)
                if not val_s.lstrip("-").isdigit() and not val_s.startswith("0x"):
                    val_s = f'"{val_s}"'
                custom_scalars.append(f"\t{ch.key}\t{val_s}")
        extra_s = ("\n" + "\n".join(custom_scalars)) if custom_scalars else ""

        w_blocks.append(
            f"""Object.Widget.{wclass}.{inst_num} {{
\tindex $BENCH_PLAYBACK_HOST_PIPELINE
\t<include/bench/one_input_output_format_s32.conf>{ctrl_inc}{extra_s}
}}"""
        )
        chain_names.append(f"{wclass}.1.{inst_num}")

    chain_names.append("dai-copier.HDA.Analog.playback")

    # Add capture passthrough gain widget on pipeline 3 so sof-testbench4's capture setup succeeds
    cap_gain_inst = used_counts.get("gain", 0) + 1
    w_blocks.append(
        f"""Object.Widget.gain.{cap_gain_inst} {{
\tindex $BENCH_CAPTURE_HOST_PIPELINE
\t<include/bench/one_input_output_format_s32.conf>
\t<include/bench/gain_controls_capture.conf>
}}"""
    )

    widgets_text = "\n\n".join(w_blocks)

    route_entries: List[str] = []
    for i in range(len(chain_names) - 1):
        u = chain_names[i]
        v = chain_names[i + 1]
        route_entries.append(f'\t{{\n\t\tsource\t"{u}"\n\t\tsink\t"{v}"\n\t}}')
    route_entries.append(
        f'\t{{\n\t\tsource\t"dai-copier.HDA.Analog.capture"\n\t\tsink\t"gain.3.{cap_gain_inst}"\n\t}}'
    )
    route_entries.append(
        f'\t{{\n\t\tsource\t"gain.3.{cap_gain_inst}"\n\t\tsink\t"host-copier.0.capture"\n\t}}'
    )
    routes_text = "\n".join(route_entries)

    plat_key = (target_platform or vm.defines.get("PLATFORM", "mtl") or "mtl").strip().lower()
    if plat_key not in ("tgl", "adl", "mtl", "lnl", "ptl", "nvl"):
        plat_key = "mtl"

    extra_plat_includes: List[str] = []
    harness_defaults = {
        "hda_generic": ["dmic-default.conf", "hdmi-default.conf", "deep-buffer-default.conf", "compr-default.conf"],
        "ssp_nocodec": ["ssp-default.conf", "dmic-default.conf", "deep-buffer-default.conf"],
        "dmic_capture": ["dmic-default.conf"],
        "hdmi_playback": ["hdmi-default.conf", "hdmi-in-default.conf"],
        "bt_ssp": ["bt-default.conf", "ssp-default.conf"],
        "deep_buffer": ["deep-buffer-default.conf", "efx-default.conf"],
    }
    for def_inc in harness_defaults.get(target_harness, []):
        if os.path.isfile(os.path.join(topology2_root, "platform", "intel", def_inc)):
            extra_plat_includes.append(f"<{def_inc}>")
    if extra_platform_conf and extra_platform_conf.endswith("-default.conf"):
        base_inc = os.path.basename(extra_platform_conf)
        tag = f"<{base_inc}>"
        if tag not in extra_plat_includes and os.path.isfile(os.path.join(topology2_root, extra_platform_conf)):
            extra_plat_includes.append(tag)
    extra_plat_inc_block = ("\n" + "\n".join(extra_plat_includes)) if extra_plat_includes else ""

    conf_text = f"""<searchdir:include>
<searchdir:include/common>
<searchdir:include/components>
<searchdir:include/controls>
<searchdir:include/dais>
<searchdir:include/pipelines>
<searchdir:include/pipelines/cavs>
<searchdir:platform>
<searchdir:platform/intel>

<vendor-token.conf>
<tokens.conf>
<virtual.conf>
<mixer.conf>
<bytes.conf>
<enum.conf>
<host-gateway-playback.conf>
<host-gateway-capture.conf>
<dai-copier.conf>
<io-gateway.conf>
<io-gateway-capture.conf>
<data.conf>
<pcm.conf>
<pcm_caps.conf>
<fe_dai.conf>
<hda.conf>
<hw_config_simple.conf>
<manifest.conf>
<route.conf>
<common_definitions.conf>{extra_plat_inc_block}
{inc_lines}

Define {{
\tPLATFORM\t\t\t"{plat_key}"
\tANALOG_PLAYBACK_PCM\t\t'Analog Playback'
\tANALOG_CAPTURE_PCM\t\t'Analog Capture'
\tHDA_ANALOG_DAI_NAME\t\t'Analog'
\tHDA_ANALOG_CAPTURE_RATE\t\t48000
\tHDA_ANALOG_PLAYBACK_RATE\t48000
\tBENCH_PLAYBACK_HOST_PIPELINE\t1
\tBENCH_PLAYBACK_DAI_PIPELINE\t2
\tBENCH_CAPTURE_HOST_PIPELINE\t3
\tBENCH_CAPTURE_DAI_PIPELINE\t4
\tBENCH_PLAYBACK_DAI_COPIER\t"dai-copier.HDA.Analog.playback"
\tBENCH_CAPTURE_DAI_COPIER\t"dai-copier.HDA.Analog.capture"
\tBENCH_PCM_CHANNELS_MIN\t\t2
\tBENCH_PCM_CHANNELS_MAX\t\t2
\tBENCH_MODULE_FORMAT\t\t"s32"
\tBENCH_EQIIR_PARAMS\t\t"bandpass"
\tBENCH_EQFIR_PARAMS\t\t"loudness"
\tBENCH_DRC_PARAMS\t\t"enabled"
\tBENCH_MULTIBAND_DRC_PARAMS\t"default"
\tBENCH_DCBLOCK_PARAMS\t\t"default"
\tBENCH_TDFB_PARAMS\t\t"default"
\tBENCH_MICSEL_PARAMS\t\t"passthrough"
\tBENCH_ARIA_PARAMS\t\t"param_2"
}}

IncludeByKey.PLATFORM {{
\t"tgl"\t"platform/intel/tgl.conf"
\t"adl"\t"platform/intel/tgl.conf"
\t"mtl"\t"platform/intel/mtl.conf"
\t"lnl"\t"platform/intel/lnl.conf"
\t"ptl"\t"platform/intel/ptl.conf"
\t"nvl"\t"platform/intel/ptl.conf"
}}

Object.Dai.HDA [
\t{{
\t\tname $HDA_ANALOG_DAI_NAME
\t\tdai_index 0
\t\tid 4
\t\tdefault_hw_conf_id 4
\t\tObject.Base.hw_config.1 {{
\t\t\tname\t"HDA0"
\t\t}}
\t\tdirection duplex
\t}}
]

Object.PCM.pcm [
\t{{
\t\tid 0
\t\tname 'HDA Analog'
\t\tObject.Base.fe_dai.1 {{
\t\t\tname "HDA Analog"
\t\t}}
\t\tObject.PCM.pcm_caps.1 {{
\t\t\tdirection\t"playback"
\t\t\tname $ANALOG_PLAYBACK_PCM
\t\t\tformats 'S32_LE,S24_LE,S16_LE'
\t\t\trates "8000,11025,16000,22050,24000,32000,44100,48000,64000,88200,96000,176400,192000"
\t\t\tchannels_min $BENCH_PCM_CHANNELS_MIN
\t\t\tchannels_max $BENCH_PCM_CHANNELS_MAX
\t\t}}
\t\tObject.PCM.pcm_caps.2 {{
\t\t\tdirection\t"capture"
\t\t\tname $ANALOG_CAPTURE_PCM
\t\t\tformats 'S32_LE,S24_LE,S16_LE'
\t\t\trates "8000,11025,16000,22050,24000,32000,44100,48000,64000,88200,96000,176400,192000"
\t\t\tchannels_min $BENCH_PCM_CHANNELS_MIN
\t\t\tchannels_max $BENCH_PCM_CHANNELS_MAX
\t\t}}
\t\tdirection duplex
\t}}
]

Object.Pipeline {{
\tio-gateway [
\t\t{{
\t\t\tindex $BENCH_PLAYBACK_DAI_PIPELINE
\t\t\tdirection playback
\t\t\tObject.Widget.dai-copier.1 {{
\t\t\t\tnode_type $HDA_LINK_OUTPUT_CLASS
\t\t\t\tstream_name $HDA_ANALOG_DAI_NAME
\t\t\t\tdai_type "HDA"
\t\t\t\tcopier_type "HDA"
\t\t\t\tnum_input_pins 1
\t\t\t\tnum_input_audio_formats 1
\t\t\t\tnum_output_audio_formats 1
\t\t\t\tObject.Base.input_audio_format [
\t\t\t\t\t{{
\t\t\t\t\t\tin_bit_depth\t\t32
\t\t\t\t\t\tin_valid_bit_depth\t32
\t\t\t\t\t}}
\t\t\t\t]
\t\t\t\tObject.Base.output_audio_format [
\t\t\t\t\t{{
\t\t\t\t\t\tout_bit_depth\t\t32
\t\t\t\t\t\tout_valid_bit_depth\t32
\t\t\t\t\t}}
\t\t\t\t]
\t\t\t}}
\t\t}}
\t]
\tio-gateway-capture [
\t\t{{
\t\t\tindex $BENCH_CAPTURE_DAI_PIPELINE
\t\t\tdirection capture
\t\t\tObject.Widget.dai-copier.1 {{
\t\t\t\tdai_type\t"HDA"
\t\t\t\ttype\t\t"dai_out"
\t\t\t\tcopier_type\t"HDA"
\t\t\t\tstream_name\t$HDA_ANALOG_DAI_NAME
\t\t\t\tnode_type\t$HDA_LINK_INPUT_CLASS
\t\t\t\tnum_output_pins 1
\t\t\t\tnum_input_audio_formats 1
\t\t\t\tnum_output_audio_formats 1
\t\t\t\tObject.Base.input_audio_format [
\t\t\t\t\t{{
\t\t\t\t\t\tin_bit_depth\t\t32
\t\t\t\t\t\tin_valid_bit_depth\t32
\t\t\t\t\t}}
\t\t\t\t]
\t\t\t\tObject.Base.output_audio_format [
\t\t\t\t\t{{
\t\t\t\t\t\tout_bit_depth\t\t32
\t\t\t\t\t\tout_valid_bit_depth\t32
\t\t\t\t\t}}
\t\t\t\t]
\t\t\t}}
\t\t}}
\t]
}}

{widgets_text}

<include/bench/host_gateway_pipelines_s32.conf>

Object.Base.route [
{routes_text}
]
"""
    return (conf_text, "", [1, 2])


def get_editable_conf_text_for_vm(vm: GraphViewModel, topology2_root: str = "") -> str:
    """Return the Topology2 (.conf) source text for viewing/editing in the per-tab Text Editor.

    If the graph is unmodified from an existing .conf file on disk, returns the disk file's
    exact contents (preserving comments and includes). Otherwise serializes the current
    GraphViewModel state into .conf text.
    """
    if vm.source_file and os.path.isfile(vm.source_file) and not vm.dirty:
        try:
            with open(vm.source_file, "r", encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except Exception:
            pass
    return serialize_graph_for_save(vm, topology2_root)


def _format_manifest_metadata_comment(vm: GraphViewModel) -> str:
    """Serialize binary manifest ABI & provenance metadata as a round-trippable comment header."""
    kv_parts: List[str] = []
    if vm.root_config is not None:
        mnode = vm.root_config.get_child("Object.Base.manifest")
        if mnode is not None:
            for mk in (
                "ipc_protocol",
                "sof_abi",
                "abi_version",
                "tplg_version",
                "sof_abi_bytes",
                "version_match",
                "source_workspace_abi",
            ):
                mv = str(mnode.get_scalar(mk, "") or "").strip()
                if mv:
                    kv_parts.append(f'{mk}="{mv}"')
    if getattr(vm, "source_tplg", ""):
        kv_parts.append(f'source_tplg="{vm.source_tplg}"')
    if not kv_parts:
        return ""
    return "# @sof-builder-manifest: " + " ".join(kv_parts) + "\n"


def ensure_manifest_metadata_header(conf_text: str, vm: GraphViewModel) -> str:
    """Insert or refresh `# @sof-builder-manifest:` header without duplicating stale lines."""
    cleaned_lines = [
        ln for ln in conf_text.splitlines(keepends=True)
        if not ln.lstrip().startswith("# @sof-builder-manifest:")
    ]
    body = "".join(cleaned_lines)
    manifest_hdr = _format_manifest_metadata_comment(vm)
    if not manifest_hdr:
        return body
    lines = body.splitlines(keepends=True)
    insert_idx = 1 if (lines and "SPDX-License-Identifier" in lines[0]) else 0
    return "".join(lines[:insert_idx]) + manifest_hdr + "".join(lines[insert_idx:])


def _extract_pcm_nodes_for_export(root_cfg: ConfigNode) -> List[ConfigNode]:
    """Return PCM ConfigNodes produced either by the binary decoder or Topology2Workspace parser."""
    out: List[ConfigNode] = []
    for ch in root_cfg.children:
        if ch.key.startswith("Object.PCM.pcm.") or ch.key == "Object.PCM.pcm" or ch.key.startswith("Object.PCM.pcm "):
            out.append(ch)
    return out


_DAI_CLASS_META: Dict[str, Tuple[str, str]] = {
    "HDA": ("HDA", "include/dais/hda.conf"),
    "DMIC": ("DMIC", "include/dais/dmic.conf"),
    "SSP": ("SSP", "include/dais/ssp.conf"),
    "I2S": ("SSP", "include/dais/ssp.conf"),
    "ALH": ("ALH", "include/dais/alh.conf"),
    "SAI": ("SAI", "include/dais/sai.conf"),
    "UAOL": ("UAOL", "include/dais/uaol.conf"),
}
_CARDINAL_BCLK_VALS = {"12288000", "6144000", "3072000", "1536000", "768000", "384000", "256000", "128000"}


def _serialize_dai_sections(
    vm: GraphViewModel,
    topology2_root: str,
    seen_inc: Set[str],
    inc_set: List[str],
) -> Tuple[str, bool]:
    """Serialize Object.Dai.* entries (both binary links and parsed DAI blocks) into valid .conf text."""
    grouped: Dict[str, List[str]] = {}
    need_cardinal_hw = False

    def _add_inc(rel_p: str) -> None:
        if rel_p and os.path.isfile(os.path.join(topology2_root, rel_p)) and rel_p not in seen_inc:
            seen_inc.add(rel_p)
            inc_set.append(rel_p)

    for idx, ch in enumerate(vm.root_config.children):
        if not (ch.key.startswith("Object.Dai.") or ch.key.startswith("Class.Dai.")):
            continue
        raw_dtype = str(ch.get_scalar("dai_type", "") or "").strip()
        if not raw_dtype and not ch.key.startswith("Object.Dai.link."):
            kparts = ch.key.split(".")
            if len(kparts) >= 3:
                raw_dtype = kparts[2].split()[0].strip("\"'")
        cls_name, dai_inc = _DAI_CLASS_META.get(raw_dtype.upper(), ("", ""))
        if not cls_name or not os.path.isfile(os.path.join(topology2_root, dai_inc)):
            continue
        _add_inc(dai_inc)

        did = str(ch.get_scalar("id", str(idx)) or str(idx)).strip()
        dname = str(ch.get_scalar("name", f"{cls_name}{did}") or f"{cls_name}{did}").strip()
        dindex = str(ch.get_scalar("dai_index", did if did.lstrip("-").isdigit() else str(idx))).strip()
        ddir = str(ch.get_scalar("direction", "playback") or "playback").strip()

        lines: List[str] = ["\t{"]
        if dindex.lstrip("-").isdigit() or dindex.startswith("$"):
            lines.append(f"\t\tdai_index\t{dindex}")
        if cls_name != "ALH" or ch.get_scalar("id") is not None:
            if did:
                lines.append(f"\t\tid\t{_fmt_conf_scalar(did)}")
        if cls_name != "DMIC" and ddir:
            lines.append(f"\t\tdirection\t{_fmt_conf_scalar(ddir)}")
        if dname:
            lines.append(f"\t\tname\t{_fmt_conf_scalar(dname)}")

        # Satisfy mandatory attributes per DAI class (matching topology2/include/dais/*.conf)
        def_hw = str(
            ch.get_scalar("default_hw_config_id", ch.get_scalar("default_hw_conf_id", "")) or ""
        ).strip()
        if def_hw:
            lines.append(f"\t\tdefault_hw_config_id\t{_fmt_conf_scalar(def_hw)}")
        if cls_name == "DMIC":
            npdm = str(ch.get_scalar("num_pdm_active", "2") or "2").strip()
            lines.append(f"\t\tnum_pdm_active\t{npdm}")
            drv_v = str(ch.get_scalar("driver_version", "") or "").strip()
            if drv_v:
                lines.append(f"\t\tdriver_version\t{drv_v}")
        elif cls_name == "ALH":
            fmt_s = str(ch.get_scalar("format", "S32_LE") or "S32_LE").strip()
            rate_s = str(ch.get_scalar("rate", ch.get_scalar("fsync_rate", "48000")) or "48000").strip()
            ch_s = str(ch.get_scalar("ch", ch.get_scalar("channels", ch.get_scalar("tdm_slots", "2"))) or "2").strip()
            lines.append(f"\t\tformat\t{_fmt_conf_scalar(fmt_s)}")
            lines.append(f"\t\trate\t{rate_s}")
            lines.append(f"\t\tch\t{ch_s}")
        elif cls_name in ("SSP", "SAI"):
            sbits = str(ch.get_scalar("sample_bits", ch.get_scalar("tdm_slot_width", "32")) or "32").strip()
            lines.append(f"\t\tsample_bits\t{sbits}")
            if cls_name == "SSP":
                for opt_k in ("io_clk", "quirks", "bclk_delay", "mclk_id"):
                    opt_v = str(ch.get_scalar(opt_k, "") or "").strip()
                    if opt_v:
                        lines.append(f"\t\t{opt_k}\t{_fmt_conf_scalar(opt_v)}")

        # Preserve or synthesize child hw_config / pdm_config blocks
        hw_children = [
            sub for sub in ch.children
            if sub.key.startswith("Object.Base.hw_config") or sub.key.startswith("Object.Base.pdm_config")
        ]
        if hw_children:
            for sub in hw_children:
                if sub.key.startswith("Object.Base.hw_config") and (
                    sub.get_scalar("bclk_freq") is not None
                    or sub.get_scalar("tdm_slot_width") is not None
                    or sub.get_scalar("mclk_freq") is not None
                    or sub.get_scalar("fsync_freq") is not None
                    or sub.get_scalar("tdm_slots") is not None
                    or sub.get_scalar("format") is not None
                    or sub.get_child("Object.Base.link_config") is not None
                ):
                    need_cardinal_hw = True
                lines.append(serialize_config_node(sub, indent=2).rstrip("\n"))
        else:
            hw_id = did if did.lstrip("-").isdigit() else str(idx)
            bclk_s = str(ch.get_scalar("bclk_rate", "") or "").strip()
            tsw_s = str(ch.get_scalar("tdm_slot_width", "") or "").strip()
            hw_lines = [
                f'\t\tObject.Base.hw_config."1" {{',
                f"\t\t\tid\t{hw_id}",
                f"\t\t\tname\t{_fmt_conf_scalar(dname)}",
            ]
            if cls_name == "SSP" and bclk_s in _CARDINAL_BCLK_VALS:
                need_cardinal_hw = True
                hw_lines.append(f"\t\t\tbclk_freq\t{bclk_s}")
                if tsw_s.isdigit():
                    hw_lines.append(f"\t\t\ttdm_slot_width\t{tsw_s}")
            hw_lines.append("\t\t}")
            lines.append("\n".join(hw_lines))
            if cls_name == "DMIC":
                _add_inc("include/dais/pdm_config.conf")
                lines.append(
                    '\t\tObject.Base.pdm_config."0" {\n'
                    "\t\t\tctrl_id\t0\n"
                    "\t\t\tmic_a_enable\t1\n"
                    "\t\t\tmic_b_enable\t1\n"
                    "\t\t\tpolarity_a\t0\n"
                    "\t\t\tpolarity_b\t0\n"
                    "\t\t\tclk_edge\t0\n"
                    "\t\t\tskew\t0\n"
                    "\t\t}"
                )

        lines.append("\t}")
        grouped.setdefault(cls_name, []).append("\n".join(lines))

    sections: List[str] = []
    for cls_name in sorted(grouped.keys()):
        sections.append(f"\nObject.Dai.{cls_name} [\n" + "\n".join(grouped[cls_name]) + "\n]\n")
    return ("".join(sections), need_cardinal_hw)


def serialize_graph_for_save(vm: GraphViewModel, topology2_root: str) -> str:
    """Serialize a GraphViewModel into Topology2 (.conf) text according to its view_kind:
    - 'module' -> Class.Widget.<name> definition
    - 'pipeline' -> Class.Pipeline.<name> feature topology definition
    - 'function_topology' -> Reusable multi-pipeline function topology block
    - 'topology' -> Full monolithic machine topology .conf
    """
    if vm.view_kind == "module":
        mod_node = next(
            (n for n in vm.nodes.values() if n.class_category == "Widget"),
            None,
        )
        mname = vm.title.replace("Class.Widget.", "").strip() or (mod_node.class_name if mod_node else "custom-module")
        if mod_node:
            uuid_val = mod_node.config.get_scalar("uuid", "97:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00")
            wtype = mod_node.config.get_scalar("type", "effect")
            cpc = mod_node.config.get_scalar("cpc", "1600")
            bss = mod_node.config.get_scalar("bss_size", "512")
            in_pins = mod_node.config.get_scalar("num_input_pins", str(len(mod_node.in_ports) or 1))
            out_pins = mod_node.config.get_scalar("num_output_pins", str(len(mod_node.out_ports) or 1))
        else:
            uuid_val = "97:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00"
            wtype = "effect"
            cpc = "1600"
            bss = "512"
            in_pins = "1"
            out_pins = "1"

        return ensure_manifest_metadata_header(f"""# SPDX-License-Identifier: BSD-3-Clause
# Generated by SOF Topology2 Visual Graph Editor (Module)

Class.Widget."{mname}" {{
\tDefineAttribute."instance" {{}}
\tDefineAttribute."index" {{}}
\tDefineAttribute."type" {{}}
\tDefineAttribute."uuid" {{}}
\tDefineAttribute."cpc" {{}}
\tDefineAttribute."bss_size" {{}}
\tDefineAttribute."num_input_pins" {{}}
\tDefineAttribute."num_output_pins" {{}}

\tattributes {{
\t\t!constructor [
\t\t\t"index"
\t\t\t"instance"
\t\t]
\t\t!mandatory [
\t\t\t"num_input_audio_formats"
\t\t\t"num_output_audio_formats"
\t\t]
\t\tunique\t"instance"
\t}}

\ttype\t\t\t"{wtype}"
\tuuid\t\t\t"{uuid_val}"
\tcpc\t\t\t{cpc}
\tbss_size\t\t{bss}
\tnum_input_pins\t\t{in_pins}
\tnum_output_pins\t\t{out_pins}
}}
""", vm)

    if vm.view_kind == "pipeline":
        pname = vm.title.replace("Class.Pipeline.", "").strip() or "custom-feature-pipeline"
        cont = next(iter(vm.containers.values()), None)
        pdir = cont.direction if cont else "playback"
        wnodes = [
            n for n in vm.nodes.values()
            if n.class_category not in ("Control", "TestbenchIO")
        ]
        w_blocks: List[str] = []
        for wn in wnodes:
            w_blocks.append(f'\t\t{wn.class_name}."{wn.instance_id}" {{\n\t\t}}')
        routes_blocks: List[str] = []
        for e in vm.edges:
            u = vm.nodes.get(e.source_node)
            v = vm.nodes.get(e.sink_node)
            if not u or not v or u.class_category in ("Control", "TestbenchIO") or v.class_category in ("Control", "TestbenchIO"):
                continue
            routes_blocks.append(f'\t\t{{\n\t\t\tsource\t"{u.id}"\n\t\t\tsink\t"{v.id}"\n\t\t}}')

        w_str = "\n".join(w_blocks)
        r_str = "\n".join(routes_blocks)
        return ensure_manifest_metadata_header(f"""# SPDX-License-Identifier: BSD-3-Clause
# Generated by SOF Topology2 Visual Graph Editor (Feature Topology Pipeline)

Class.Pipeline."{pname}" {{
\tDefineAttribute."index" {{}}
\tDefineAttribute."direction" {{
\t\tvalue\t"{pdir}"
\t}}
\tattributes {{
\t\t!constructor [
\t\t\t"index"
\t\t]
\t\tunique\t"index"
\t}}
\tObject.Widget {{
\t\tpipeline."1" {{
\t\t\tindex $index
\t\t}}
{w_str}
\t}}
\tObject.Base.route [
{r_str}
\t]
}}
""", vm)

    if vm.view_kind == "function_topology":
        pipe_blocks: List[str] = []
        for pid, cont in sorted(vm.containers.items()):
            w_in_p = [
                n for n in vm.nodes.values()
                if n.pipeline_id == pid and n.class_category not in ("Control", "TestbenchIO")
            ]
            w_lines: List[str] = []
            for wn in w_in_p:
                w_lines.append(f'\t\t\tObject.Widget.{wn.class_name}."{wn.instance_id}" {{\n\t\t\t\tindex {pid}\n\t\t\t}}')
            w_joined = "\n".join(w_lines)
            pipe_blocks.append(
                f"""\t{cont.class_name} [
\t\t{{
\t\t\tindex {pid}
\t\t\tdirection {cont.direction}
{w_joined}
\t\t}}
\t]"""
            )
        r_blocks: List[str] = []
        for e in vm.edges:
            u = vm.nodes.get(e.source_node)
            v = vm.nodes.get(e.sink_node)
            if not u or not v or u.class_category in ("Control", "TestbenchIO") or v.class_category in ("Control", "TestbenchIO"):
                continue
            r_blocks.append(f'\t{{\n\t\tsource\t"{u.id}"\n\t\tsink\t"{v.id}"\n\t}}')
        p_str = "\n".join(pipe_blocks)
        r_str = "\n".join(r_blocks)
        return ensure_manifest_metadata_header(f"""# SPDX-License-Identifier: BSD-3-Clause
# Generated by SOF Topology2 Visual Graph Editor (Function Topology)

Object.Pipeline {{
{p_str}
}}

Object.Base.route [
{r_str}
]
""", vm)

    conf_text, _, _ = generate_compilable_conf(
        vm, topology2_root, prefer_full_topology=(vm.view_kind == "topology")
    )
    return ensure_manifest_metadata_header(conf_text, vm)


def _fmt_conf_scalar(val: str) -> str:
    v = str(val).strip()
    if v.startswith('"') or v.startswith("'") or v.startswith("$") or v.lstrip("-").isdigit() or v.startswith("0x"):
        return v
    if v.lower() in ("true", "false"):
        return v.lower()
    return f'"{v}"'


def _infer_node_type_macro(wclass: str, copier_type: str, direction: str) -> str:
    is_cap = direction.lower() == "capture"
    if wclass == "host-copier":
        return "$HDA_HOST_INPUT_CLASS" if is_cap else "$HDA_HOST_OUTPUT_CLASS"
    ct = copier_type.upper()
    if ct == "DMIC":
        return "$DMIC_LINK_INPUT_CLASS"
    if ct in ("SSP", "I2S"):
        return "$I2S_LINK_INPUT_CLASS" if is_cap else "$I2S_LINK_OUTPUT_CLASS"
    if ct == "ALH":
        return "$ALH_UAOL_STREAM_LINK_INPUT_CLASS" if is_cap else "$ALH_UAOL_STREAM_LINK_OUTPUT_CLASS"
    return "$HDA_LINK_INPUT_CLASS" if is_cap else "$HDA_LINK_OUTPUT_CLASS"


def _serialize_audio_format_block(node: GraphNode, cfg_key: str, indent: int = 1) -> str:
    fmt_nodes = [
        c for c in node.config.children
        if c.key in (cfg_key, f"CombineArrays.{cfg_key}") and c.children
    ]
    if not fmt_nodes:
        return ""
    blocks: List[str] = []
    for fmt_node in fmt_nodes:
        blocks.append(serialize_config_node(fmt_node, indent=indent))
    return "".join(blocks)


def _serialize_widget_controls(node: GraphNode, vm: GraphViewModel, topology2_root: str, indent: int = 1) -> str:
    pad = "\t" * indent
    blocks: List[str] = []
    # Prefer attached Control GraphNodes (which reflect live edits), falling back to node.config Object.Control
    ctl_nodes = [
        c for c in vm.nodes.values()
        if c.parent_node_id == node.id and c.class_category == "Control"
    ]
    if not ctl_nodes:
        ctrl_grp = node.config.get_child("Object.Control")
        if ctrl_grp is None:
            return ""
        for ch in ctrl_grp.children:
            ctype = ch.key.split(".", 1)[0]
            cinst = ch.key.split(".", 1)[1] if "." in ch.key else "1"
            blocks.append(_serialize_single_ctrl_cfg(ctype, cinst, ch, node.class_name, topology2_root, indent))
        return "".join(blocks)

    for cnode in ctl_nodes:
        blocks.append(
            _serialize_single_ctrl_cfg(
                cnode.class_name, cnode.instance_id, cnode.config, node.class_name, topology2_root, indent
            )
        )
    return "".join(blocks)


def _serialize_single_ctrl_cfg(
    ctype: str,
    cinst: str,
    ctrl_cfg: ConfigNode,
    parent_wclass: str,
    topology2_root: str,
    indent: int,
) -> str:
    pad = "\t" * indent
    lines = [f'{pad}Object.Control.{ctype}."{cinst}" {{\n']
    cname = str(ctrl_cfg.get_scalar("name", "")).strip()
    if cname:
        lines.append(f"{pad}\tname\t'{cname}'\n")
    pfile_node = ctrl_cfg.get_child("included_param_file")
    pfile_origin = pfile_node.origin if pfile_node is not None else "default"
    pfile = _resolve_bytes_param_include(
        str(pfile_node.value if pfile_node is not None else ""),
        parent_wclass,
        topology2_root,
    )
    if ctype == "bytes":
        max_v = str(ctrl_cfg.get_scalar("max", "")).strip()
        if max_v.isdigit():
            lines.append(f"{pad}\tmax\t{max_v}\n")
        bhex = str(ctrl_cfg.get_scalar("bytes_hex", "")).strip()
        if bhex and (pfile_origin == "default" or not pfile):
            lines.append(f'{pad}\tObject.Base.data."1" {{\n{pad}\t\tbytes\t"{bhex}"\n{pad}\t}}\n')
        elif pfile:
            lines.append(f"{pad}\t<{pfile}>\n")
        elif bhex:
            lines.append(f'{pad}\tObject.Base.data."1" {{\n{pad}\t\tbytes\t"{bhex}"\n{pad}\t}}\n')
    elif ctype == "mixer":
        min_v = str(ctrl_cfg.get_scalar("min", "")).strip()
        max_v = str(ctrl_cfg.get_scalar("max", "")).strip()
        inv_v = str(ctrl_cfg.get_scalar("invert", "")).strip().lower()
        if min_v.lstrip("-").isdigit():
            lines.append(f"{pad}\tmin\t{min_v}\n")
        if max_v.lstrip("-").isdigit():
            lines.append(f"{pad}\tmax\t{max_v}\n")
        if inv_v in ("true", "1"):
            lines.append(f"{pad}\tinvert\ttrue\n")
        tlv = ctrl_cfg.get_child("Object.Base.tlv.scale")
        if tlv is not None:
            lines.append(f'{pad}\tObject.Base.tlv.scale {{\n')
            for tk in ("min", "step", "mute"):
                tv = str(tlv.get_scalar(tk, "")).strip()
                if tv:
                    lines.append(f"{pad}\t\t{tk}\t{tv}\n")
            lines.append(f"{pad}\t}}\n")
    elif ctype == "enum":
        opts_raw = str(ctrl_cfg.get_scalar("enum_options", "")).strip()
        opts = [o.strip() for o in opts_raw.split(",") if o.strip()]
        vals_s = "\n".join(f'{pad}\t\t\t"{o}"' for o in opts)
        if opts:
            lines.append(
                f'{pad}\tObject.Base.text."1" {{\n'
                f'{pad}\t\tname\t"enum_{cinst}"\n'
                f'{pad}\t\t!values [\n{vals_s}\n{pad}\t\t]\n'
                f'{pad}\t}}\n'
            )
    lines.append(f"{pad}}}\n")
    return "".join(lines)


def _generate_full_topology_conf(
    vm: GraphViewModel,
    topology2_root: str,
    target_platform: str = "mtl",
) -> Tuple[str, str, List[int]]:
    """Serialize a multi-pipeline GraphViewModel (e.g. from a .tplg binary) to compilable Topology2 .conf."""
    base_includes = [
        "include/common/vendor-token.conf",
        "include/common/tokens.conf",
        "include/common/virtual.conf",
        "include/common/data.conf",
        "include/common/pcm.conf",
        "include/common/pcm_caps.conf",
        "include/common/fe_dai.conf",
        "include/common/route.conf",
        "include/common/manifest.conf",
        "include/common/common_definitions.conf",
        "platform/intel/common_definitions.conf",
        "include/common/input_audio_format.conf",
        "include/common/output_audio_format.conf",
        "include/common/input_pin_binding.conf",
        "include/common/output_pin_binding.conf",
        "include/common/text.conf",
        "include/controls/mixer.conf",
        "include/controls/bytes.conf",
        "include/controls/enum.conf",
        "include/components/pipeline.conf",
        "include/components/host-copier.conf",
        "include/components/dai-copier.conf",
        "include/dais/hw_config_simple.conf",
        "include/dais/hda.conf",
        "include/dais/dmic.conf",
        "include/dais/pdm_config.conf",
        "include/dais/ssp.conf",
        "include/dais/alh.conf",
    ]
    inc_set: List[str] = []
    seen_inc: Set[str] = set()
    for rel in base_includes:
        if os.path.isfile(os.path.join(topology2_root, rel)) and rel not in seen_inc:
            seen_inc.add(rel)
            inc_set.append(rel)

    custom_classes: Dict[str, GraphNode] = {}
    for n in vm.nodes.values():
        if n.class_category != "Widget" or n.class_name in ("pipeline", "virtual"):
            continue
        found = False
        for sub_dir in ("include/components", "include/components/cavs"):
            cand = f"{sub_dir}/{n.class_name}.conf"
            if os.path.isfile(os.path.join(topology2_root, cand)):
                if cand not in seen_inc:
                    seen_inc.add(cand)
                    inc_set.append(cand)
                found = True
                break
        if not found and n.class_name not in custom_classes:
            custom_classes[n.class_name] = n

    inc_lines = "\n".join(f"<{rel}>" for rel in inc_set)

    plat_key = (target_platform or vm.defines.get("PLATFORM", "mtl") or "mtl").strip().lower()
    if plat_key not in ("tgl", "adl", "mtl", "lnl", "ptl", "nvl"):
        plat_key = "mtl"

    inline_class_blocks: List[str] = []
    for cname, sample_node in sorted(custom_classes.items()):
        uuid_v = str(sample_node.config.get_scalar("uuid", "00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00"))
        wtype_v = str(sample_node.config.get_scalar("type", "effect"))
        inline_class_blocks.append(
            f"""Class.Widget."{cname}" {{
\tDefineAttribute."index" {{}}
\tDefineAttribute."instance" {{}}
\t<include/components/widget-common.conf>
\tattributes {{
\t\t!constructor [
\t\t\t"index"
\t\t\t"instance"
\t\t]
\t\tunique "instance"
\t}}
\ttype "{wtype_v}"
\tuuid "{uuid_v}"
}}"""
        )
    inline_cls_txt = ("\n\n" + "\n\n".join(inline_class_blocks)) if inline_class_blocks else ""

    pipe_container_cls = ""
    if os.path.isfile(os.path.join(topology2_root, "include/pipelines/pipeline-common.conf")):
        pipe_container_cls = """
Class.Pipeline."tplg-container" {
\t<include/pipelines/pipeline-common.conf>
\tattributes {
\t\t!constructor [
\t\t\t"index"
\t\t]
\t\tunique "instance"
\t}
\tdirection "playback"
}"""

    # Group pipeline scheduler + widgets inside Object.Pipeline."tplg-container" per pipeline_id
    # so identical widget instance numbers (e.g. gain.1 vs gain.2) stay namespaced per pipeline.
    widgets_by_pid: Dict[int, List[GraphNode]] = {}
    for nid, n in sorted(vm.nodes.items(), key=lambda kv: (kv[1].pipeline_id or 0, kv[0])):
        if n.class_category != "Widget" or n.class_name in ("pipeline", "virtual"):
            continue
        pid = n.pipeline_id if n.pipeline_id is not None else 0
        widgets_by_pid.setdefault(pid, []).append(n)

    all_pids = sorted(set(vm.containers.keys()) | set(widgets_by_pid.keys()))
    pipeline_entries: List[str] = []
    for pid in all_pids:
        cont = vm.containers.get(pid)
        pdir_c = cont.direction if cont else "playback"
        p_entry_lines = [
            "\t{",
            f"\t\tindex\t{pid}",
            f'\t\tdirection\t"{pdir_c}"',
        ]
        sched_lines = ['\t\tObject.Widget.pipeline."1" {', f"\t\t\tindex\t{pid}"]
        if cont is not None:
            core_val = str(cont.config.get_scalar("core", cont.config.get_scalar("core_id", "")) or "").strip()
            if core_val != "":
                sched_lines.append(f"\t\t\tcore\t{_fmt_conf_scalar(core_val)}")
            for pk in ("priority", "lp_mode", "period", "time_domain", "dynamic_pipeline"):
                pv = str(cont.config.get_scalar(pk, "")).strip()
                if pv != "":
                    sched_lines.append(f"\t\t\t{pk}\t{_fmt_conf_scalar(pv)}")
        sched_lines.append("\t\t}")
        p_entry_lines.append("\n".join(sched_lines))

        for n in widgets_by_pid.get(pid, []):
            wclass = n.class_name
            inst_hdr = n.instance_id
            if wclass in ("host-copier", "dai-copier", "alh-dai-copier", "alh-copier"):
                inst_hdr = n.id
            wlines = [f'\t\tObject.Widget.{wclass}."{inst_hdr}" {{', f"\t\t\tindex\t{pid}"]

            cdef = n.class_def
            skip_keys = {
                "index",
                "instance",
                "direction",
                "included_param_file",
                "included_conf",
                "enum_options",
                "value",
                "bytes_hex",
                "num_input_pins",
                "num_output_pins",
                "num_input_audio_formats",
                "num_output_audio_formats",
            }
            if cdef is not None:
                for aname, adef in cdef.attributes.items():
                    if adef.is_immutable:
                        skip_keys.add(aname)
                # Emit uuid when mandatory or not marked immutable and missing a class default
                if "uuid" in skip_keys or (
                    not (cdef.attributes.get("uuid") and cdef.attributes["uuid"].is_mandatory)
                    and cdef.defaults.get("uuid")
                ):
                    skip_keys.add("uuid")
                if "type" in skip_keys or cdef.defaults.get("type"):
                    skip_keys.add("type")
            else:
                skip_keys.update({"uuid", "type"})

            wdir = str(n.config.get_scalar("direction", pdir_c))
            ctype_dai = str(n.config.get_scalar("copier_type", n.config.get_scalar("dai_type", "HDA")))
            if wclass in ("host-copier", "dai-copier", "alh-dai-copier", "alh-copier"):
                if str(n.config.get_scalar("node_type", "")).strip() == "":
                    n.config.set_scalar("node_type", _infer_node_type_macro(wclass, ctype_dai, wdir), origin="instance")
            if wclass == "host-copier":
                pcm_id_v = str(n.config.get_scalar("pcm_id", "")).strip() or (n.instance_id if n.instance_id.isdigit() else "0")
                wlines.append(f"\t\t\tpcm_id\t{pcm_id_v}")
                wlines.append(f"\t\t\tdirection\t{_fmt_conf_scalar(wdir)}")
                skip_keys.update({"pcm_id", "direction"})
            elif wclass in ("dai-copier", "alh-dai-copier", "alh-copier"):
                sname_v = str(n.config.get_scalar("stream_name", "")).strip() or n.instance_id
                wlines.append(f"\t\t\tcopier_type\t{_fmt_conf_scalar(ctype_dai)}")
                wlines.append(f"\t\t\tstream_name\t{_fmt_conf_scalar(sname_v)}")
                wlines.append(f"\t\t\tdirection\t{_fmt_conf_scalar(wdir)}")
                skip_keys.update({"copier_type", "stream_name", "direction"})

            for pk in ("num_input_pins", "num_output_pins", "num_input_audio_formats", "num_output_audio_formats"):
                pv = str(n.config.get_scalar(pk, "")).strip()
                if pv != "":
                    wlines.append(f"\t\t\t{pk}\t{pv}")

            for sc in n.config.children:
                if sc.node_type != "scalar" or sc.origin != "instance":
                    continue
                if sc.key in skip_keys or str(sc.value) == "":
                    continue
                if sc.key in ("index", "instance"):
                    continue
                wlines.append(f"\t\t\t{sc.key}\t{_fmt_conf_scalar(str(sc.value))}")

            for ch in n.config.children:
                if ch.key.startswith("Object.Base.input_pin_binding.") or ch.key.startswith("Object.Base.output_pin_binding."):
                    wlines.append(serialize_config_node(ch, indent=3).rstrip("\n"))

            in_fmt_txt = _serialize_audio_format_block(n, "Object.Base.input_audio_format", indent=3)
            if in_fmt_txt:
                wlines.append(in_fmt_txt.rstrip("\n"))
            out_fmt_txt = _serialize_audio_format_block(n, "Object.Base.output_audio_format", indent=3)
            if out_fmt_txt:
                wlines.append(out_fmt_txt.rstrip("\n"))

            ctl_txt = _serialize_widget_controls(n, vm, topology2_root, indent=3)
            if ctl_txt:
                wlines.append(ctl_txt.rstrip("\n"))

            wlines.append("\t\t}")
            p_entry_lines.append("\n".join(wlines))

        p_entry_lines.append("\t}")
        pipeline_entries.append("\n".join(p_entry_lines))

    pipelines_section = 'Object.Pipeline."tplg-container" [\n' + "\n".join(pipeline_entries) + "\n]"

    # Routes
    route_lines: List[str] = []
    for e in vm.edges:
        u = vm.nodes.get(e.source_node)
        v = vm.nodes.get(e.sink_node)
        if not u or not v or u.class_category in ("Control", "TestbenchIO") or v.class_category in ("Control", "TestbenchIO"):
            continue
        route_lines.append(f'\t{{\n\t\tsource\t"{u.id}"\n\t\tsink\t"{v.id}"\n\t}}')

    # PCMs (support both binary decoder Object.PCM.pcm.<id> and workspace parser keys)
    pcm_blocks: List[str] = []
    for ch in _extract_pcm_nodes_for_export(vm.root_config):
        pid_s = str(ch.get_scalar("id", "0"))
        pname_s = str(ch.get_scalar("name", f"PCM {pid_s}"))
        pdir_s = str(ch.get_scalar("direction", "playback"))
        fe_node = ch.get_child("Object.Base.fe_dai")
        fe_name = str(fe_node.get_scalar("name", pname_s)) if fe_node is not None else pname_s
        plines = [
            f'\t{{',
            f'\t\tid\t{pid_s}',
            f'\t\tname\t{_fmt_conf_scalar(pname_s)}',
            f'\t\tdirection\t{_fmt_conf_scalar(pdir_s)}',
            f'\t\tObject.Base.fe_dai."1" {{\n\t\t\tname\t{_fmt_conf_scalar(fe_name)}\n\t\t}}',
        ]
        d0i3 = str(ch.get_scalar("capture_compatible_d0i3", "")).strip().lower()
        if d0i3 in ("true", "1"):
            plines.append("\t\tcapture_compatible_d0i3\ttrue")
        for sub in ch.children:
            if sub.key.startswith("Object.PCM.pcm_caps.") or sub.key == "Object.PCM.pcm_caps" or sub.key.startswith("Object.PCM.pcm_caps "):
                cap_s = str(sub.get_scalar("name", pname_s))
                fmts_s = str(sub.get_scalar("formats", "S16_LE,S32_LE"))
                rates_s = str(sub.get_scalar("rates", "48000"))
                cmin_s = str(sub.get_scalar("channels_min", "2"))
                cmax_s = str(sub.get_scalar("channels_max", "2"))
                cdir_raw = str(sub.get_scalar("direction", "") or "").strip()
                cdir = cdir_raw or ("capture" if "capture" in sub.key else "playback")
                plines.append(
                    f'\t\tObject.PCM.pcm_caps."{cdir}" {{\n'
                    f'\t\t\tdirection\t"{cdir}"\n'
                    f'\t\t\tname\t"{cap_s}"\n'
                    f'\t\t\tformats\t"{fmts_s}"\n'
                    f'\t\t\trates\t"{rates_s}"\n'
                    f'\t\t\tchannels_min\t{cmin_s}\n'
                    f'\t\t\tchannels_max\t{cmax_s}\n'
                    f'\t\t}}'
                )
        plines.append("\t}")
        pcm_blocks.append("\n".join(plines))

    dai_section, need_cardinal_hw = _serialize_dai_sections(vm, topology2_root, seen_inc, inc_set)
    if need_cardinal_hw and os.path.isfile(os.path.join(topology2_root, "platform/intel/hw_config_cardinal_clk.conf")):
        inc_set = [p for p in inc_set if p != "include/dais/hw_config_simple.conf"]
        seen_inc.discard("include/dais/hw_config_simple.conf")
        if "platform/intel/hw_config_cardinal_clk.conf" not in seen_inc:
            seen_inc.add("platform/intel/hw_config_cardinal_clk.conf")
            inc_set.append("platform/intel/hw_config_cardinal_clk.conf")
    inc_lines = "\n".join(f"<{rel}>" for rel in inc_set)

    pcm_section = f"\nObject.PCM.pcm [\n" + "\n".join(pcm_blocks) + "\n]\n" if pcm_blocks else ""
    route_section = f"\nObject.Base.route [\n" + "\n".join(route_lines) + "\n]\n" if route_lines else ""
    manifest_hdr = _format_manifest_metadata_comment(vm)

    conf_text = f"""{manifest_hdr}<searchdir:include>
<searchdir:include/common>
<searchdir:include/components>
<searchdir:include/controls>
<searchdir:include/dais>
<searchdir:include/pipelines>
<searchdir:include/pipelines/cavs>
<searchdir:platform>
<searchdir:platform/intel>

{inc_lines}

Define {{
\tPLATFORM\t"{plat_key}"
}}

IncludeByKey.PLATFORM {{
\t"tgl"\t"platform/intel/tgl.conf"
\t"adl"\t"platform/intel/tgl.conf"
\t"mtl"\t"platform/intel/mtl.conf"
\t"lnl"\t"platform/intel/lnl.conf"
\t"ptl"\t"platform/intel/ptl.conf"
\t"nvl"\t"platform/intel/ptl.conf"
}}{pipe_container_cls}{inline_cls_txt}

""" + pipelines_section + route_section + pcm_section + dai_section

    return (conf_text, f"PLATFORM={plat_key}", _extract_active_pipeline_ids(vm))
