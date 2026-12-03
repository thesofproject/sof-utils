# SPDX-License-Identifier: BSD-3-Clause
"""Binary ALSA .tplg source identification and editable GraphViewModel reconstruction."""

from __future__ import annotations
from dataclasses import dataclass, field
import io
import os
import re
import shutil
import subprocess
import tarfile
from typing import Any, Dict, List, Optional, Set, Tuple

from .model import (
    CMakeTargetVariant,
    ConfigNode,
    GraphEdge,
    GraphNode,
    GraphPort,
    GraphViewModel,
    MachineTopologyEntry,
    PipelineContainer,
    TplgClassDef,
    discover_all_topology2_dirs,
    parse_abi_header_text,
    read_workspace_sof_abi,
    resolve_sof_and_workspace_roots,
)
from . import parser as _parser_mod
from . import tplg_ipc4 as _ipc4


# Fallback UUID -> Widget class mapping when workspace include/components is unavailable or incomplete
_KNOWN_UUID_CLASS_HINTS: Dict[str, str] = {
    "a8a9bc61d018184a8e7b2639219804b7": "gain",
    "b26e6539713b49408d3ff92cd5c43c09": "mixin",
    "5a50563cd7248f41bddcc1f5a3ac2ae0": "mixout",
    "e6c05051f927c84e8351c705b642d12f": "eq-iir",
    "e70ca943a5f3df41ac06ba98651ae6a3": "eq-fir",
    "dae46eb36f00f947a06dfecbe2d8b6ce": "drc",
    "491751ddfad95c45b3a713585693f1af": "tdfb",
    "1e967a16e48aea1189f1000c29ce1635": "kpb",
    "6c8a4f213a491e4b8b1e0d3b6f8a2c15": "ecns",
    "7d6c5b4a9f8e1b4a2c3d4e5f60718293": "wov-arbiter",
    "329ab5f7a5559f4c9004984c47678791": "mfcc",
    "a771e67a1746094abf6d9d2975b68791": "mww",
    "f9401882d5f24a4cb46842c24d262e12": "mww",
    "4fc35fd90f37c74abc86bfdc83f169a1": "wov",
    "6838be396ccb334694472379089c592f": "src",
}

_DAPM_TYPE_CLASS_HINTS: Dict[int, str] = {
    _ipc4.SND_SOC_TPLG_DAPM_AIF_IN: "host-copier",
    _ipc4.SND_SOC_TPLG_DAPM_AIF_OUT: "host-copier",
    _ipc4.SND_SOC_TPLG_DAPM_DAI_IN: "dai-copier",
    _ipc4.SND_SOC_TPLG_DAPM_DAI_OUT: "dai-copier",
    _ipc4.SND_SOC_TPLG_DAPM_BUFFER: "module-copier",
    _ipc4.SND_SOC_TPLG_DAPM_PGA: "gain",
    _ipc4.SND_SOC_TPLG_DAPM_MIXER: "mixin",
    _ipc4.SND_SOC_TPLG_DAPM_SRC: "src",
    _ipc4.SND_SOC_TPLG_DAPM_ASRC: "asrc",
    _ipc4.SND_SOC_TPLG_DAPM_SIGGEN: "siggen",
    _ipc4.SND_SOC_TPLG_DAPM_EFFECT: "process",
}

_PREFIX_CLASS_HINTS: Tuple[Tuple[str, str], ...] = (
    ("host-copier", "host-copier"),
    ("dai-copier", "dai-copier"),
    ("alh-copier", "alh-dai-copier"),
    ("alh-dai-copier", "alh-dai-copier"),
    ("module-copier", "module-copier"),
    ("copier.host", "host-copier"),
    ("copier.dai", "dai-copier"),
    ("copier.alh", "alh-dai-copier"),
    ("wov-arbiter", "wov-arbiter"),
    ("smart_amp", "smart_amp"),
    ("eqiir", "eq-iir"),
    ("eq-iir", "eq-iir"),
    ("eqfir", "eq-fir"),
    ("eq-fir", "eq-fir"),
    ("dcblock", "dcblock"),
    ("multiband_drc", "multiband_drc"),
    ("crossover", "crossover"),
    ("mixin", "mixin"),
    ("mixout", "mixout"),
    ("gain", "gain"),
    ("siggen", "siggen"),
    ("kpb", "kpb"),
    ("mfcc", "mfcc"),
    ("mww", "mww"),
    ("ecns", "ecns"),
    ("tdfb", "tdfb"),
    ("drc", "drc"),
    ("src", "src"),
    ("asrc", "asrc"),
    ("wov", "wov"),
    ("aria", "aria"),
)


@dataclass
class TplgDiffReport:
    """Structural & parameter comparison between a parsed .tplg binary and a source GraphViewModel."""

    similarity_pct: float = 0.0
    is_exact: bool = False
    missing_pipelines_in_source: List[int] = field(default_factory=list)
    extra_pipelines_in_source: List[int] = field(default_factory=list)
    missing_widgets_in_source: List[str] = field(default_factory=list)
    extra_widgets_in_source: List[str] = field(default_factory=list)
    missing_routes_in_source: List[Tuple[str, str]] = field(default_factory=list)
    extra_routes_in_source: List[Tuple[str, str]] = field(default_factory=list)
    param_diffs: List[str] = field(default_factory=list)
    summary: str = ""


@dataclass
class TplgBinaryVersionInfo:
    """Decoded ABI, protocol, and ALSA manifest version metadata extracted from a .tplg binary."""

    ipc_protocol: str = ""  # "IPC4", "IPC3", or ""
    sof_abi_major: Optional[int] = None
    sof_abi_minor: Optional[int] = None
    sof_abi_patch: Optional[int] = None
    sof_abi_str: str = ""
    sof_abi_bytes: bytes = b""
    tplg_abi_version: int = 0
    tplg_version: int = 0

    @property
    def sof_abi_tuple(self) -> Optional[Tuple[int, int, int]]:
        if (
            self.sof_abi_major is None
            or self.sof_abi_minor is None
            or self.sof_abi_patch is None
        ):
            return None
        return (self.sof_abi_major, self.sof_abi_minor, self.sof_abi_patch)

    @property
    def label(self) -> str:
        parts: List[str] = []
        if self.ipc_protocol:
            parts.append(self.ipc_protocol)
        if self.sof_abi_str:
            parts.append(f"SOF ABI {self.sof_abi_str}")
        if self.tplg_abi_version:
            parts.append(f"tplg ABI v{self.tplg_abi_version}")
        return " • ".join(parts) if parts else "Unknown binary version"


@dataclass
class WorkspaceVersionMatch:
    """Result of resolving a version-matched topology2 workspace for a compiled .tplg binary."""

    workspace: Optional[object] = None
    workspace_abi: Optional[Tuple[int, int, int]] = None
    binary_abi: Optional[Tuple[int, int, int]] = None
    status: str = "no_workspace"  # exact, compatible, git_snapshot, ipc3_unsupported, mismatch, unknown_binary_abi, no_workspace
    source_desc: str = ""
    snapshot_commit: str = ""


def extract_tplg_version_info(tplg: _ipc4.TplgIpc4Topology) -> TplgBinaryVersionInfo:
    """Extract protocol, SOF ABI version, and ALSA manifest version from a parsed .tplg."""
    sof_bytes = bytes(getattr(tplg, "sof_abi_bytes", b"") or b"")
    raw_maj = getattr(tplg, "sof_abi_major", None)
    raw_min = getattr(tplg, "sof_abi_minor", None)
    raw_pat = getattr(tplg, "sof_abi_patch", None)
    has_decoded_abi = bool(sof_bytes) and raw_maj is not None and int(raw_maj) > 0
    return TplgBinaryVersionInfo(
        ipc_protocol=str(getattr(tplg, "ipc_protocol", "") or ""),
        sof_abi_major=int(raw_maj) if has_decoded_abi else None,
        sof_abi_minor=int(raw_min) if (has_decoded_abi and raw_min is not None) else None,
        sof_abi_patch=int(raw_pat) if (has_decoded_abi and raw_pat is not None) else None,
        sof_abi_str=str(getattr(tplg, "sof_abi_str", "") or "") if has_decoded_abi else "",
        sof_abi_bytes=sof_bytes,
        tplg_abi_version=int(getattr(tplg, "abi_version", 0) or 0),
        tplg_version=int(getattr(tplg, "tplg_version", 0) or 0),
    )


VERSIONED_SNAPSHOT_SUBDIR = os.path.join("sof-builder", "versioned-sources")


def is_versioned_snapshot_path(path: str) -> bool:
    """Return True if path resides inside a read-only cached versioned-sources git snapshot."""
    if not path:
        return False
    abs_p = os.path.abspath(path)
    default_cache = os.path.abspath(os.path.join(os.path.expanduser("~"), ".cache", VERSIONED_SNAPSHOT_SUBDIR))
    try:
        if os.path.commonpath([abs_p, default_cache]) == default_cache:
            return True
    except ValueError:
        pass
    cur = os.path.dirname(abs_p) if not os.path.isdir(abs_p) else abs_p
    for _ in range(8):
        if os.path.isfile(os.path.join(cur, ".snapshot_ready")):
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return False


@dataclass
class TplgSourceMatchResult:
    """Candidate source .conf + CMake variant matched against a compiled .tplg binary."""

    conf_path: str
    rel_path: str
    entry: Optional[MachineTopologyEntry]
    variant: Optional[CMakeTargetVariant]
    match_reason: str
    diff: TplgDiffReport
    source_vm: Optional[GraphViewModel] = None
    version_info: Optional[TplgBinaryVersionInfo] = None
    version_match: Optional[WorkspaceVersionMatch] = None


_VERSIONED_WORKSPACE_CACHE: Dict[str, object] = {}


def _load_or_reuse_workspace(
    topology2_root: str,
    current_ws: Optional[object] = None,
) -> Optional[object]:
    """Return a scanned Topology2Workspace for topology2_root, reusing caches when available."""
    abs_root = os.path.abspath(topology2_root)
    if current_ws is not None and os.path.abspath(getattr(current_ws, "root_dir", "")) == abs_root:
        _VERSIONED_WORKSPACE_CACHE[abs_root] = current_ws
        return current_ws
    cached = _VERSIONED_WORKSPACE_CACHE.get(abs_root)
    if cached is not None:
        return cached
    if not os.path.isdir(abs_root):
        return None
    ws = _parser_mod.Topology2Workspace(abs_root)
    ws.scan_all()
    _VERSIONED_WORKSPACE_CACHE[abs_root] = ws
    return ws


def _git_top_level(path: str) -> str:
    """Return the enclosing git repository root for path, or '' if not a git repo."""
    if not path or not os.path.isdir(path):
        return ""
    try:
        res = subprocess.run(
            ["git", "-C", path, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
            timeout=3,
        )
        top = res.stdout.strip()
        return os.path.abspath(top) if top and os.path.isdir(top) else ""
    except Exception:
        return ""


def _git_show_abi(git_root: str, ref_spec: str, abi_rel: str) -> Optional[Tuple[int, int, int]]:
    """Read and parse kernel/abi.h from a specific git revision without touching working tree."""
    try:
        res = subprocess.run(
            ["git", "-C", git_root, "show", f"{ref_spec}:{abi_rel}"],
            capture_output=True,
            text=True,
            check=True,
            timeout=3,
        )
        return parse_abi_header_text(res.stdout)
    except Exception:
        return None


def _find_git_commit_for_abi(
    topology2_dir: str,
    target_abi: Tuple[int, int, int],
) -> Optional[Tuple[str, str, str, str]]:
    """Search read-only git history for a commit whose abi.h matches target_abi.

    Returns `(git_root, commit_sha, tplg_rel_subpath, abi_rel_path)` or None.
    """
    norm_t2 = os.path.abspath(topology2_dir)
    sof_root, _ = resolve_sof_and_workspace_roots(norm_t2)
    tplg_repo = _git_top_level(norm_t2)
    sof_repo = _git_top_level(sof_root) if sof_root else ""

    # Candidate pairs of (git_repo_root, abi_rel_path, tplg_rel_subpath)
    repo_specs: List[Tuple[str, str, str]] = []
    if sof_repo:
        t2_rel = os.path.relpath(norm_t2, sof_repo)
        if not t2_rel.startswith(".."):
            repo_specs.append((sof_repo, "src/include/kernel/abi.h", t2_rel))
    if tplg_repo and tplg_repo != sof_repo:
        t2_rel = os.path.relpath(norm_t2, tplg_repo)
        if not t2_rel.startswith(".."):
            for abi_cand in ("include/kernel/abi.h", "src/include/kernel/abi.h", "topology2/abi.h"):
                repo_specs.append((tplg_repo, abi_cand, t2_rel))

    for git_root, abi_rel, tplg_rel in repo_specs:
        try:
            log_res = subprocess.run(
                ["git", "-C", git_root, "log", "-n", "120", "--format=%H", "--", abi_rel],
                capture_output=True,
                text=True,
                check=True,
                timeout=5,
            )
        except Exception:
            continue
        commits = [c.strip() for c in log_res.stdout.splitlines() if c.strip()]
        seen_revs: Set[str] = set()
        revs_to_check: List[str] = []
        # Pass 1: direct commits touching abi.h (newest first, e.g. revert/bump target)
        for sha in commits:
            if sha not in seen_revs:
                seen_revs.add(sha)
                revs_to_check.append(sha)
        # Pass 2: parents right before an ABI bump commit
        for sha in commits:
            try:
                p_res = subprocess.run(
                    ["git", "-C", git_root, "rev-parse", "--verify", f"{sha}^"],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=3,
                )
                parent_sha = p_res.stdout.strip()
            except Exception:
                parent_sha = ""
            if parent_sha and parent_sha not in seen_revs:
                seen_revs.add(parent_sha)
                revs_to_check.append(parent_sha)

        for rev in revs_to_check:
            parsed = _git_show_abi(git_root, rev, abi_rel)
            if parsed == target_abi:
                chk = subprocess.run(
                    ["git", "-C", git_root, "cat-file", "-e", f"{rev}:{tplg_rel}"],
                    capture_output=True,
                    timeout=3,
                )
                if chk.returncode == 0:
                    return (git_root, rev, tplg_rel, abi_rel)
    return None


def _make_tree_readonly(root_dir: str) -> None:
    """Recursively mark snapshot files 0o444 and subdirectories 0o555 to keep cache immutable."""
    dir_paths: List[str] = []
    for cur_dir, _dirs, files in os.walk(root_dir):
        for fn in files:
            fpath = os.path.join(cur_dir, fn)
            try:
                os.chmod(fpath, 0o444)
            except OSError:
                pass
        if os.path.abspath(cur_dir) != os.path.abspath(root_dir):
            dir_paths.append(cur_dir)
    for dpath in reversed(dir_paths):
        try:
            os.chmod(dpath, 0o555)
        except OSError:
            pass


def _rmtree_writable(root_dir: str) -> None:
    if not os.path.exists(root_dir):
        return
    for cur_dir, dirs, files in os.walk(root_dir):
        try:
            os.chmod(cur_dir, 0o755)
        except OSError:
            pass
        for dn in dirs:
            try:
                os.chmod(os.path.join(cur_dir, dn), 0o755)
            except OSError:
                pass
        for fn in files:
            try:
                os.chmod(os.path.join(cur_dir, fn), 0o644)
            except OSError:
                pass
    shutil.rmtree(root_dir, ignore_errors=True)


def _materialize_git_topology_snapshot(
    git_root: str,
    commit_sha: str,
    tplg_rel: str,
    abi_rel: str,
    target_abi: Tuple[int, int, int],
    cache_root: Optional[str] = None,
) -> Optional[str]:
    """Extract historical topology2 + abi.h via `git archive` into a read-only cache dir."""
    base_cache = cache_root or os.path.join(
        os.path.expanduser("~"), ".cache", VERSIONED_SNAPSHOT_SUBDIR
    )
    ver_tag = f"{target_abi[0]}.{target_abi[1]}.{target_abi[2]}"
    snap_root = os.path.join(base_cache, f"{commit_sha[:12]}-abi-{ver_tag}")
    snap_tplg_dir = os.path.join(snap_root, tplg_rel)
    marker = os.path.join(snap_root, ".snapshot_ready")

    if os.path.isfile(marker) and os.path.isdir(snap_tplg_dir):
        return snap_tplg_dir

    tmp_root = f"{snap_root}.tmp.{os.getpid()}"
    try:
        _rmtree_writable(tmp_root)
        os.makedirs(tmp_root, exist_ok=True)
        proc = subprocess.run(
            ["git", "-C", git_root, "archive", "--format=tar", commit_sha, tplg_rel, abi_rel],
            capture_output=True,
            check=True,
            timeout=20,
        )
        with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
            # Safe extraction inside tmp_root (filter out any non-relative entries)
            safe_members = [
                m for m in tf.getmembers()
                if not m.name.startswith("/") and ".." not in m.name.split("/")
            ]
            try:
                tf.extractall(tmp_root, members=safe_members, filter="data")
            except TypeError:
                tf.extractall(tmp_root, members=safe_members)
        with open(os.path.join(tmp_root, ".snapshot_ready"), "w", encoding="utf-8") as mf:
            mf.write(f"{commit_sha}\n{ver_tag}\n")
        _make_tree_readonly(tmp_root)
        if os.path.isdir(snap_root):
            _rmtree_writable(snap_root)
        os.makedirs(os.path.dirname(snap_root), exist_ok=True)
        os.replace(tmp_root, snap_root)
        return snap_tplg_dir if os.path.isdir(snap_tplg_dir) else None
    except Exception:
        _rmtree_writable(tmp_root)
        return None


def resolve_workspace_for_binary(
    bin_ver: TplgBinaryVersionInfo,
    current_ws: Optional[object] = None,
    cache_root: Optional[str] = None,
) -> Tuple[Optional[object], WorkspaceVersionMatch]:
    """Locate or materialize the Topology2Workspace whose ABI best matches a .tplg binary."""
    preferred_dir = str(getattr(current_ws, "root_dir", "") or "")
    candidate_dirs = discover_all_topology2_dirs(preferred_dir=preferred_dir)
    if current_ws is not None and os.path.isdir(preferred_dir):
        abs_pref = os.path.abspath(preferred_dir)
        if abs_pref not in candidate_dirs:
            candidate_dirs.insert(0, abs_pref)

    if not candidate_dirs and current_ws is None:
        return (
            None,
            WorkspaceVersionMatch(
                workspace=None,
                binary_abi=bin_ver.sof_abi_tuple,
                status="no_workspace",
                source_desc="No topology2 source workspace found locally",
            ),
        )

    fallback_dir = preferred_dir or (candidate_dirs[0] if candidate_dirs else "")
    fallback_abi = read_workspace_sof_abi(fallback_dir) if fallback_dir else None

    if bin_ver.ipc_protocol == "IPC3":
        ws_obj = current_ws if current_ws is not None else _load_or_reuse_workspace(fallback_dir, current_ws)
        return (
            ws_obj,
            WorkspaceVersionMatch(
                workspace=ws_obj,
                workspace_abi=fallback_abi,
                binary_abi=bin_ver.sof_abi_tuple,
                status="ipc3_unsupported",
                source_desc=(
                    f"Binary uses {bin_ver.label}; topology2 sources only build IPC4 binaries "
                    "(opening decoded binary view)"
                ),
            ),
        )

    target_abi = bin_ver.sof_abi_tuple
    if target_abi is None:
        ws_obj = current_ws if current_ws is not None else _load_or_reuse_workspace(fallback_dir, current_ws)
        return (
            ws_obj,
            WorkspaceVersionMatch(
                workspace=ws_obj,
                workspace_abi=fallback_abi,
                binary_abi=None,
                status="unknown_binary_abi",
                source_desc="Binary manifest has no SOF ABI version; using local workspace",
            ),
        )

    # 1. Inspect local checkouts for exact SOF ABI match (major, minor, patch)
    local_entries: List[Tuple[str, Optional[Tuple[int, int, int]]]] = []
    for cdir in candidate_dirs:
        w_abi = read_workspace_sof_abi(cdir)
        local_entries.append((cdir, w_abi))
        if w_abi == target_abi:
            ws_obj = _load_or_reuse_workspace(cdir, current_ws)
            ver_s = f"{w_abi[0]}.{w_abi[1]}.{w_abi[2]}"
            return (
                ws_obj,
                WorkspaceVersionMatch(
                    workspace=ws_obj,
                    workspace_abi=w_abi,
                    binary_abi=target_abi,
                    status="exact",
                    source_desc=f"Exact ABI {ver_s} match ({cdir})",
                ),
            )

    # 2. Search read-only git history across known checkouts and cache a historical snapshot
    for cdir, _ in local_entries:
        found = _find_git_commit_for_abi(cdir, target_abi)
        if found is not None:
            git_root, sha, tplg_rel, abi_rel = found
            snap_dir = _materialize_git_topology_snapshot(
                git_root, sha, tplg_rel, abi_rel, target_abi, cache_root=cache_root
            )
            if snap_dir:
                ws_obj = _load_or_reuse_workspace(snap_dir, None)
                if ws_obj is not None:
                    ver_s = f"{target_abi[0]}.{target_abi[1]}.{target_abi[2]}"
                    return (
                        ws_obj,
                        WorkspaceVersionMatch(
                            workspace=ws_obj,
                            workspace_abi=target_abi,
                            binary_abi=target_abi,
                            status="git_snapshot",
                            snapshot_commit=sha,
                            source_desc=f"Git snapshot commit {sha[:10]} matching SOF ABI {ver_s}",
                        ),
                    )

    # 3. Choose closest compatible local checkout (same major.minor preferred)
    best_dir = fallback_dir
    best_abi = fallback_abi
    best_score = (99, 9999, 9999)
    for idx, (cdir, w_abi) in enumerate(local_entries):
        if w_abi is None:
            score = (10, 9999, idx)
        elif w_abi[0] == target_abi[0] and w_abi[1] == target_abi[1]:
            score = (0, abs(w_abi[2] - target_abi[2]), idx)
        elif w_abi[0] == target_abi[0]:
            score = (1, abs(w_abi[1] - target_abi[1]) * 100 + abs(w_abi[2] - target_abi[2]), idx)
        else:
            score = (2, abs(w_abi[0] - target_abi[0]) * 1000, idx)
        if score < best_score:
            best_score = score
            best_dir = cdir
            best_abi = w_abi

    ws_obj = _load_or_reuse_workspace(best_dir, current_ws)
    bin_s = f"{target_abi[0]}.{target_abi[1]}.{target_abi[2]}"
    ws_s = f"{best_abi[0]}.{best_abi[1]}.{best_abi[2]}" if best_abi else "unknown"
    if best_abi and best_abi[0] == target_abi[0] and best_abi[1] == target_abi[1]:
        return (
            ws_obj,
            WorkspaceVersionMatch(
                workspace=ws_obj,
                workspace_abi=best_abi,
                binary_abi=target_abi,
                status="compatible",
                source_desc=f"Compatible local workspace ABI {ws_s} (binary is {bin_s})",
            ),
        )

    return (
        ws_obj,
        WorkspaceVersionMatch(
            workspace=ws_obj,
            workspace_abi=best_abi,
            binary_abi=target_abi,
            status="mismatch",
            source_desc=f"ABI mismatch: binary is {bin_s}, local workspace is {ws_s}",
        ),
    )


def _uuid_str_to_hex(uuid_str: str) -> str:
    """Normalize colon-separated or dashed UUID strings to lowercase 32-hex chars."""
    cleaned = re.sub(r"[^0-9a-fA-F]", "", str(uuid_str or ""))
    return cleaned.lower() if len(cleaned) == 32 else ""


def _uuid_bytes_to_colon(uuid_bytes: bytes) -> str:
    return ":".join(f"{b:02X}" for b in uuid_bytes)


def _jaccard(a: set, b: set) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _extract_binary_fingerprint(tplg: _ipc4.TplgIpc4Topology) -> Tuple[Set[int], Set[str], Set[Tuple[str, str]], Set[int]]:
    pipe_ids = set(tplg.pipelines.keys())
    widgets = {
        w.name for w in tplg.widgets
        if w.pipeline_id in pipe_ids and any(w.orig_uuid_bytes)
    }
    routes = {
        (r.source_name, r.sink_name) for r in tplg.routes
        if r.source_name in widgets and r.sink_name in widgets
    }
    pcms = {p.pcm_id for p in tplg.pcms}
    return pipe_ids, widgets, routes, pcms


def _extract_vm_fingerprint(vm: GraphViewModel) -> Tuple[Set[int], Set[str], Set[Tuple[str, str]], Set[int]]:
    pipe_ids = set(vm.containers.keys())
    widgets = {
        nid for nid, n in vm.nodes.items()
        if n.class_category == "Widget" and n.class_name not in ("pipeline", "virtual")
    }
    routes = {
        (e.source_node, e.sink_node) for e in vm.edges
        if e.source_node in widgets and e.sink_node in widgets
    }
    pcms: Set[int] = set()
    for n in vm.nodes.values():
        if n.class_category == "Widget":
            raw_pid = n.config.get_scalar("pcm_id")
            if raw_pid is not None and str(raw_pid).lstrip("-").isdigit():
                pcms.add(int(str(raw_pid)))
    return pipe_ids, widgets, routes, pcms


def diff_binary_vs_source(tplg: _ipc4.TplgIpc4Topology, vm: GraphViewModel) -> TplgDiffReport:
    """Compute similarity score and structural differences between a .tplg binary and source VM."""
    b_pipes, b_widgets, b_routes, b_pcms = _extract_binary_fingerprint(tplg)
    s_pipes, s_widgets, s_routes, s_pcms = _extract_vm_fingerprint(vm)

    pipe_sim = _jaccard(b_pipes, s_pipes)
    wid_sim = _jaccard(b_widgets, s_widgets)
    route_sim = _jaccard(b_routes, s_routes)
    pcm_sim = _jaccard(b_pcms, s_pcms)

    score = 100.0 * (0.30 * pipe_sim + 0.40 * wid_sim + 0.15 * route_sim + 0.15 * pcm_sim)

    miss_p = sorted(b_pipes - s_pipes)
    extra_p = sorted(s_pipes - b_pipes)
    miss_w = sorted(b_widgets - s_widgets)
    extra_w = sorted(s_widgets - b_widgets)
    miss_r = sorted(b_routes - s_routes)
    extra_r = sorted(s_routes - b_routes)
    miss_pcm = sorted(b_pcms - s_pcms)
    extra_pcm = sorted(s_pcms - b_pcms)

    def _collect_src_pin_fmt_sets(
        cfg: ConfigNode, block_key: str, prefix: str
    ) -> Tuple[Set[int], Set[int], Set[int], Set[int], Set[str], Set[str]]:
        rates: Set[int] = set()
        chs: Set[int] = set()
        bds: Set[int] = set()
        vbds: Set[int] = set()
        stypes: Set[str] = set()
        ils: Set[str] = set()

        def _extract_node_scalars(item: ConfigNode, fname: str) -> List[str]:
            sub = item.get_child(fname)
            if sub is None:
                return []
            if sub.node_type == "scalar":
                sv = str(sub.value).strip()
                return [sv] if sv else []
            out: List[str] = []
            for x in sub.children:
                cand = str(x.value if str(x.value or "") != "" else x.key).strip()
                if cand:
                    out.append(cand)
            return out

        def _norm_st(raw_st: str) -> str:
            u = raw_st.strip().strip('"').strip("'").upper()
            if "FLOAT" in u or u == "4":
                return "float"
            if "UNSIGNED" in u or u == "3":
                return "unsigned"
            if "SIGNED" in u or u == "2":
                return "signed"
            if "MSB" in u or u == "0":
                return "msb"
            if "LSB" in u or u == "1":
                return "lsb"
            if "A_LAW" in u or u == "5":
                return "a_law"
            if "MU_LAW" in u or u == "6":
                return "mu_law"
            return u.lower()

        def _norm_il(raw_il: str) -> str:
            u = raw_il.strip().strip('"').strip("'").lower()
            if "non" in u or u == "1":
                return "non-interleaved"
            if "interleaved" in u or u == "0":
                return "interleaved"
            return u

        fmt_roots = [
            c for c in cfg.children
            if c.key in (block_key, f"CombineArrays.{block_key}") and c.children
        ]
        for fmt_root in fmt_roots:
            for item in fmt_root.children:
                for r_s in _extract_node_scalars(item, f"{prefix}rate"):
                    if r_s.isdigit() and int(r_s) > 0:
                        rates.add(int(r_s))
                for c_s in _extract_node_scalars(item, f"{prefix}channels"):
                    if c_s.isdigit() and int(c_s) > 0:
                        chs.add(int(c_s))
                for bd_s in _extract_node_scalars(item, f"{prefix}bit_depth"):
                    if bd_s.isdigit() and int(bd_s) > 0:
                        bds.add(int(bd_s))
                for vbd_s in _extract_node_scalars(item, f"{prefix}valid_bit_depth"):
                    if vbd_s.isdigit() and int(vbd_s) > 0:
                        vbds.add(int(vbd_s))
                for st_s in _extract_node_scalars(item, f"{prefix}sample_type"):
                    nst = _norm_st(st_s)
                    if nst:
                        stypes.add(nst)
                for il_s in _extract_node_scalars(item, f"{prefix}interleaving_style"):
                    nil = _norm_il(il_s)
                    if nil:
                        ils.add(nil)
        if fmt_roots:
            if not stypes:
                stypes.add("lsb")
            if not ils:
                ils.add("interleaved")
        return rates, chs, bds, vbds, stypes, ils

    _stype_idx_map = {
        0: "msb", 1: "lsb", 2: "signed", 3: "unsigned",
        4: "float", 5: "a_law", 6: "mu_law",
    }
    _curve_map = {
        "windows_no_fade": 0, "windows_fade": 1, "linear": 2,
        "log": 3, "linear_zc": 4, "log_zc": 5,
    }

    def _parse_int_opt(raw_v: Any) -> Optional[int]:
        s = str(raw_v or "").strip().strip('"').strip("'")
        if not s or s.startswith("$"):
            return None
        try:
            return int(s, 0)
        except ValueError:
            return None

    def _parse_bytes_hex_str(raw_v: str) -> Optional[bytes]:
        toks = [t for t in re.split(r"[\s,]+", str(raw_v or "").strip().strip('"').strip("'")) if t]
        if not toks:
            return None
        out = bytearray()
        for t in toks:
            try:
                v = int(t, 16) if t.lower().startswith("0x") or any(c in "abcdefABCDEF" for c in t) else int(t, 10)
            except ValueError:
                return None
            if not (0 <= v <= 255):
                return None
            out.append(v)
        return bytes(out)

    def _src_controls_for(sn: GraphNode) -> List[Tuple[str, ConfigNode]]:
        ctl_nodes = [
            (c.class_name, c.config)
            for c in vm.nodes.values()
            if c.parent_node_id == sn.id and c.class_category == "Control"
        ]
        if ctl_nodes:
            return ctl_nodes
        cg = sn.config.get_child("Object.Control")
        if cg is None:
            return []
        return [(ch.key.split(".", 1)[0], ch) for ch in cg.children]

    param_diffs: List[str] = []
    for bw in tplg.widgets:
        if bw.name not in vm.nodes:
            continue
        sn = vm.nodes[bw.name]
        s_in = len(sn.in_ports)
        s_out = len(sn.out_ports)
        if bw.num_input_pins != s_in:
            param_diffs.append(f"{bw.name}: input_pins bin={bw.num_input_pins} vs src={s_in}")
        if bw.num_output_pins != s_out:
            param_diffs.append(f"{bw.name}: output_pins bin={bw.num_output_pins} vs src={s_out}")
        b_cpc = bw.word_tokens.get(_ipc4.SOF_TKN_COMP_CPC, 0)
        s_cpc_raw = _parse_int_opt(sn.config.get_scalar("cpc", ""))
        if b_cpc and s_cpc_raw is not None and s_cpc_raw != b_cpc:
            param_diffs.append(f"{bw.name}: cpc bin={b_cpc} vs src={s_cpc_raw}")

        # Component-specific decoded parameters (gain/ramp, SRC, ASRC)
        if sn.class_name == "gain" or bw.orig_dapm_type == _ipc4.SND_SOC_TPLG_DAPM_PGA:
            if _ipc4.SOF_TKN_GAIN_RAMP_TYPE in bw.word_tokens or bw.pga_curve_type != 0:
                s_ct_raw = str(sn.config.get_scalar("curve_type", "") or "").strip().lower()
                s_ct = _curve_map.get(s_ct_raw, _parse_int_opt(s_ct_raw))
                if s_ct is not None and s_ct != bw.pga_curve_type:
                    param_diffs.append(f"{bw.name}: curve_type bin={bw.pga_curve_type} vs src={s_ct_raw}")
            if _ipc4.SOF_TKN_GAIN_RAMP_DURATION in bw.word_tokens or bw.pga_curve_duration != 0:
                s_cd = _parse_int_opt(sn.config.get_scalar("curve_duration", ""))
                if s_cd is not None and s_cd != bw.pga_curve_duration:
                    param_diffs.append(f"{bw.name}: curve_duration bin={bw.pga_curve_duration} vs src={s_cd}")
            if _ipc4.SOF_TKN_GAIN_VAL in bw.word_tokens or bw.pga_target_volume != 0x7FFFFFFF:
                s_iv = _parse_int_opt(sn.config.get_scalar("init_value", ""))
                if s_iv is not None and s_iv != bw.pga_target_volume:
                    param_diffs.append(f"{bw.name}: init_value bin={bw.pga_target_volume} vs src={s_iv}")
        elif sn.class_name == "src" or bw.orig_dapm_type == _ipc4.SND_SOC_TPLG_DAPM_SRC:
            if _ipc4.SOF_TKN_SRC_RATE_IN in bw.word_tokens:
                s_ri = _parse_int_opt(sn.config.get_scalar("rate_in", ""))
                b_ri = bw.word_tokens[_ipc4.SOF_TKN_SRC_RATE_IN]
                if s_ri is not None and s_ri != b_ri:
                    param_diffs.append(f"{bw.name}: src rate_in bin={b_ri} vs src={s_ri}")
            if _ipc4.SOF_TKN_SRC_RATE_OUT in bw.word_tokens or bw.src_sink_rate > 0:
                s_ro = _parse_int_opt(sn.config.get_scalar("rate_out", ""))
                b_ro = bw.src_sink_rate or bw.word_tokens.get(_ipc4.SOF_TKN_SRC_RATE_OUT, 0)
                if s_ro is not None and b_ro and s_ro != b_ro:
                    param_diffs.append(f"{bw.name}: src rate_out bin={b_ro} vs src={s_ro}")
        elif sn.class_name == "asrc" or bw.orig_dapm_type == _ipc4.SND_SOC_TPLG_DAPM_ASRC:
            if _ipc4.SOF_TKN_ASRC_RATE_OUT in bw.word_tokens or bw.asrc_out_freq > 0:
                s_ao = _parse_int_opt(sn.config.get_scalar("rate_out", ""))
                b_ao = bw.asrc_out_freq or bw.word_tokens.get(_ipc4.SOF_TKN_ASRC_RATE_OUT, 0)
                if s_ao is not None and b_ao and s_ao != b_ao:
                    param_diffs.append(f"{bw.name}: asrc rate_out bin={b_ao} vs src={s_ao}")
            if _ipc4.SOF_TKN_ASRC_OPERATION_MODE in bw.word_tokens or bw.asrc_mode != 0:
                s_am = _parse_int_opt(sn.config.get_scalar("operation_mode", ""))
                if s_am is not None and s_am != bw.asrc_mode:
                    param_diffs.append(f"{bw.name}: asrc mode bin={bw.asrc_mode} vs src={s_am}")

        # Compare kcontrol metadata and bytes-control payloads
        if bw.orig_kcontrols:
            src_ctls = _src_controls_for(sn)
            used_src_idxs: Set[int] = set()
            for kc in bw.orig_kcontrols:
                if kc.ops_info == _ipc4.SND_SOC_TPLG_CTL_BYTES or kc.ctl_type == _ipc4.SND_SOC_TPLG_TYPE_BYTES:
                    ktype = "bytes"
                elif kc.enum_texts or kc.ctl_type == _ipc4.SND_SOC_TPLG_TYPE_ENUM:
                    ktype = "enum"
                else:
                    ktype = "mixer"
                match_i = next(
                    (
                        i for i, (st, scfg) in enumerate(src_ctls)
                        if i not in used_src_idxs
                        and st == ktype
                        and str(scfg.get_scalar("name", "") or "").strip() == kc.name
                    ),
                    None,
                )
                if match_i is None:
                    match_i = next(
                        (i for i, (st, _scfg) in enumerate(src_ctls) if i not in used_src_idxs and st == ktype),
                        None,
                    )
                if match_i is None:
                    param_diffs.append(f"{bw.name}: missing {ktype} control '{kc.name}'")
                    continue
                used_src_idxs.add(match_i)
                _, scfg = src_ctls[match_i]
                if ktype == "bytes":
                    b_payload = kc.raw_priv_data or kc.abi_data
                    s_hex = str(scfg.get_scalar("bytes_hex", "") or "").strip()
                    if not s_hex:
                        data_grp = next((ch for ch in scfg.children if ch.key.startswith("Object.Base.data")), None)
                        if data_grp is not None:
                            s_hex = str(data_grp.get_scalar("bytes", "") or "").strip()
                    s_payload = _parse_bytes_hex_str(s_hex) if s_hex else None
                    if s_payload is not None:
                        if s_payload != b_payload:
                            param_diffs.append(f"{bw.name}: bytes control '{kc.name}' payload differs")
                    elif b_payload:
                        inc_p = str(scfg.get_scalar("included_param_file", "") or "").strip()
                        param_diffs.append(
                            f"{bw.name}: bytes control '{kc.name}' payload equivalence unverified ({inc_p or 'include'})"
                        )
                elif ktype == "mixer":
                    s_min = _parse_int_opt(scfg.get_scalar("min", ""))
                    s_max = _parse_int_opt(scfg.get_scalar("max", ""))
                    if s_min is not None and s_min != kc.min_val:
                        param_diffs.append(f"{bw.name}: mixer '{kc.name}' min bin={kc.min_val} vs src={s_min}")
                    if s_max is not None and s_max != kc.max_val:
                        param_diffs.append(f"{bw.name}: mixer '{kc.name}' max bin={kc.max_val} vs src={s_max}")
                    s_inv = str(scfg.get_scalar("invert", "") or "").strip().lower()
                    if s_inv in ("true", "1", "false", "0"):
                        if (s_inv in ("true", "1")) != bool(kc.invert):
                            param_diffs.append(f"{bw.name}: mixer '{kc.name}' invert differs")
                    if kc.scale_step > 0 or kc.scale_min != 0:
                        tlv = scfg.get_child("Object.Base.tlv.scale") or scfg.get_child("Object.Base.tlv")
                        scale_node = (tlv.get_child("Object.Base.scale") if tlv is not None else None) or tlv
                        if scale_node is not None:
                            st_min = _parse_int_opt(scale_node.get_scalar("min", ""))
                            st_step = _parse_int_opt(scale_node.get_scalar("step", ""))
                            if st_min is not None and st_min != kc.scale_min:
                                param_diffs.append(f"{bw.name}: mixer '{kc.name}' tlv min bin={kc.scale_min} vs src={st_min}")
                            if st_step is not None and st_step != kc.scale_step:
                                param_diffs.append(f"{bw.name}: mixer '{kc.name}' tlv step bin={kc.scale_step} vs src={st_step}")
                elif ktype == "enum" and kc.enum_texts:
                    s_opts_raw = str(scfg.get_scalar("enum_options", "") or "").strip()
                    if s_opts_raw:
                        s_opts = [o.strip() for o in s_opts_raw.split(",") if o.strip()]
                        if s_opts and s_opts != list(kc.enum_texts):
                            param_diffs.append(f"{bw.name}: enum '{kc.name}' options differ")

        # Compare input and output pin audio format parameters
        for _io_dir, pin_fmts, block_key, pfx in (
            ("in", bw.input_pin_fmts, "Object.Base.input_audio_format", "in_"),
            ("out", bw.output_pin_fmts, "Object.Base.output_audio_format", "out_"),
        ):
            if not pin_fmts:
                continue
            b_rates = {pf.audio_fmt.sampling_frequency for pf in pin_fmts if pf.audio_fmt.sampling_frequency > 0}
            b_chs = {pf.audio_fmt.channels_count for pf in pin_fmts if pf.audio_fmt.channels_count > 0}
            b_bds = {pf.audio_fmt.bit_depth for pf in pin_fmts if pf.audio_fmt.bit_depth > 0}
            b_vbds = {(pf.audio_fmt.valid_bit_depth or pf.audio_fmt.bit_depth) for pf in pin_fmts if (pf.audio_fmt.valid_bit_depth or pf.audio_fmt.bit_depth) > 0}
            b_stypes = {_stype_idx_map.get(pf.audio_fmt.s_type, str(pf.audio_fmt.s_type)) for pf in pin_fmts}
            b_ils = {"non-interleaved" if pf.audio_fmt.interleaving_style == 1 else "interleaved" for pf in pin_fmts}
            s_rates, s_chs, s_bds, s_vbds, s_stypes, s_ils = _collect_src_pin_fmt_sets(sn.config, block_key, pfx)
            if b_rates and s_rates and b_rates != s_rates:
                param_diffs.append(f"{bw.name}: {pfx}rate bin={sorted(b_rates)} vs src={sorted(s_rates)}")
            if b_chs and s_chs and b_chs != s_chs:
                param_diffs.append(f"{bw.name}: {pfx}channels bin={sorted(b_chs)} vs src={sorted(s_chs)}")
            if b_bds and s_bds and b_bds != s_bds:
                param_diffs.append(f"{bw.name}: {pfx}bit_depth bin={sorted(b_bds)} vs src={sorted(s_bds)}")
            if b_vbds and s_vbds and b_vbds != s_vbds:
                param_diffs.append(f"{bw.name}: {pfx}valid_bit_depth bin={sorted(b_vbds)} vs src={sorted(s_vbds)}")
            if b_stypes and s_stypes and b_stypes != s_stypes:
                param_diffs.append(f"{bw.name}: {pfx}sample_type bin={sorted(b_stypes)} vs src={sorted(s_stypes)}")
            if b_ils and s_ils and b_ils != s_ils:
                param_diffs.append(f"{bw.name}: {pfx}interleaving_style bin={sorted(b_ils)} vs src={sorted(s_ils)}")

    # Subtract a small tie-breaker penalty per parameter mismatch so exact 2ch/4ch variants outscore siblings
    score = max(0.0, score - min(10.0, 0.5 * len(param_diffs)))

    is_exact = (
        not miss_p
        and not extra_p
        and not miss_w
        and not extra_w
        and not miss_r
        and not extra_r
        and not miss_pcm
        and not extra_pcm
        and not param_diffs
    )

    parts: List[str] = []
    if is_exact:
        summary = "Exact structural match (0 differences)"
    else:
        if miss_p:
            parts.append(f"+{len(miss_p)} bin-only pipelines {miss_p[:4]}")
        if extra_p:
            parts.append(f"-{len(extra_p)} src-only pipelines {extra_p[:4]}")
        if miss_w:
            parts.append(f"+{len(miss_w)} bin-only widgets")
        if extra_w:
            parts.append(f"-{len(extra_w)} src-only widgets")
        if miss_r or extra_r:
            parts.append(f"routes diff (+{len(miss_r)}/-{len(extra_r)})")
        if miss_pcm or extra_pcm:
            parts.append(f"PCMs diff (+{len(miss_pcm)}/-{len(extra_pcm)})")
        if param_diffs:
            parts.append(f"{len(param_diffs)} param diffs")
        summary = "; ".join(parts) if parts else f"{score:.1f}% match"

    return TplgDiffReport(
        similarity_pct=score,
        is_exact=is_exact,
        missing_pipelines_in_source=miss_p,
        extra_pipelines_in_source=extra_p,
        missing_widgets_in_source=miss_w,
        extra_widgets_in_source=extra_w,
        missing_routes_in_source=miss_r,
        extra_routes_in_source=extra_r,
        param_diffs=param_diffs,
        summary=summary,
    )


def _stem_aliases(stem: str) -> List[str]:
    """Generate likely CMake target output_name aliases for vendor-bundled .tplg filenames."""
    aliases = [stem]
    plat_swaps = (
        ("sof-ptl-", "sof-wcl-"),
        ("sof-wcl-", "sof-ptl-"),
        ("sof-arl-", "sof-mtl-"),
        ("sof-mtl-", "sof-arl-"),
        ("sof-rpl-", "sof-adl-"),
        ("sof-adl-", "sof-tgl-"),
    )
    for src_pfx, dst_pfx in plat_swaps:
        if stem.startswith(src_pfx):
            aliases.append(dst_pfx + stem[len(src_pfx):])
    # Also strip trailing -idN vendor bundle suffixes (e.g. sof-sdca-2amp-id2 -> sof-sdca-2amp)
    stripped = re.sub(r"-id\d+$", "", stem)
    if stripped != stem:
        aliases.append(stripped)
        for src_pfx, dst_pfx in plat_swaps:
            if stripped.startswith(src_pfx):
                aliases.append(dst_pfx + stripped[len(src_pfx):])
    return aliases


def _pre_score_entry_text(conf_path: str, stem: str, tplg: _ipc4.TplgIpc4Topology) -> float:
    """Fast heuristic score on raw .conf text to prioritize candidates before full AST evaluation."""
    try:
        with open(conf_path, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read().lower()
    except Exception:
        return 0.0
    score = 0.0
    base = os.path.splitext(os.path.basename(conf_path))[0].lower()
    if base in stem.lower():
        score += 3.0
    # Match stream names, PCM names, and dai_types present in binary
    for p in tplg.pcms:
        if p.name and p.name.lower() in txt:
            score += 2.0
    for l in tplg.links:
        if l.name and l.name.lower() in txt:
            score += 1.5
    tokens = [tok for tok in re.split(r"[-_]", stem.lower()) if tok and tok not in ("sof", "tplg", "4ch", "2ch")]
    for tok in tokens:
        if tok in txt:
            score += 1.0
    return score


def identify_tplg_source(
    ws: Optional[_parser_mod.Topology2Workspace],
    tplg_path: str,
    tplg: _ipc4.TplgIpc4Topology,
) -> Optional[TplgSourceMatchResult]:
    """Identify the best matching source .conf and CMakeTargetVariant for a .tplg binary."""
    bin_ver = extract_tplg_version_info(tplg)
    if bin_ver.ipc_protocol == "IPC3":
        return None
    if ws is None or not (ws.machine_topologies or ws.platform_definitions):
        return None

    stem = os.path.splitext(os.path.basename(tplg_path))[0]
    aliases = _stem_aliases(stem)

    # Tier 1: Exact / aliased CMakeTargetVariant output_name or standalone .conf stem match
    tier1_candidates: List[Tuple[Optional[MachineTopologyEntry], str, Optional[CMakeTargetVariant], str]] = []
    seen_pairs: Set[Tuple[str, str]] = set()

    for entry in ws.machine_topologies:
        for var in entry.variants:
            if var.output_name in aliases:
                key = (os.path.abspath(entry.conf_path), var.output_name)
                if key not in seen_pairs:
                    seen_pairs.add(key)
                    reason = (
                        f"CMake target '{var.output_name}'"
                        if var.output_name == stem
                        else f"CMake target alias '{var.output_name}' for '{stem}'"
                    )
                    tier1_candidates.append((entry, entry.conf_path, var, reason))
        ebase = os.path.splitext(os.path.basename(entry.conf_path))[0]
        if ebase in aliases and not entry.variants:
            key = (os.path.abspath(entry.conf_path), ebase)
            if key not in seen_pairs:
                seen_pairs.add(key)
                tier1_candidates.append((entry, entry.conf_path, None, f"Filename stem '{ebase}.conf'"))

    for pdef in ws.platform_definitions:
        if pdef.get("has_objects") and pdef.get("stem") in aliases:
            ap = str(pdef.get("abs_path", ""))
            if ap and os.path.isfile(ap):
                key = (os.path.abspath(ap), str(pdef.get("stem")))
                if key not in seen_pairs:
                    seen_pairs.add(key)
                    tier1_candidates.append((None, ap, None, f"Platform conf '{pdef.get('name')}'"))

    best_match: Optional[TplgSourceMatchResult] = None

    def evaluate_candidate(
        entry: Optional[MachineTopologyEntry],
        conf_path: str,
        var: Optional[CMakeTargetVariant],
        reason: str,
    ) -> Optional[TplgSourceMatchResult]:
        try:
            vm = ws.build_graph_for_topology(conf_path, var)
        except Exception:
            return None
        diff = diff_binary_vs_source(tplg, vm)
        rel = os.path.relpath(conf_path, ws.root_dir)
        return TplgSourceMatchResult(
            conf_path=conf_path,
            rel_path=rel,
            entry=entry,
            variant=var,
            match_reason=reason,
            diff=diff,
            source_vm=vm,
            version_info=bin_ver,
        )

    for entry, cpath, var, reason in tier1_candidates:
        res = evaluate_candidate(entry, cpath, var, reason)
        if res is not None:
            if best_match is None or res.diff.similarity_pct > best_match.diff.similarity_pct:
                best_match = res
            if res.diff.is_exact:
                return res

    if best_match is not None and best_match.diff.similarity_pct >= 90.0:
        return best_match

    # Tier 2: Structural fingerprint search across top candidate .conf files (handles renamed .tplg)
    scored_entries: List[Tuple[float, Optional[MachineTopologyEntry], str, List[Optional[CMakeTargetVariant]]]] = []
    for entry in ws.machine_topologies:
        s = _pre_score_entry_text(entry.conf_path, stem, tplg)
        vars_list: List[Optional[CMakeTargetVariant]] = list(entry.variants[:4]) if entry.variants else [None]
        scored_entries.append((s, entry, entry.conf_path, vars_list))
    for pdef in ws.platform_definitions:
        if pdef.get("has_objects"):
            ap = str(pdef.get("abs_path", ""))
            if ap and os.path.isfile(ap):
                s = _pre_score_entry_text(ap, stem, tplg)
                scored_entries.append((s, None, ap, [None]))

    scored_entries.sort(key=lambda item: item[0], reverse=True)
    eval_budget = 28
    for rank, (_sc, entry, cpath, vars_list) in enumerate(scored_entries[:6]):
        cand_vars = list(entry.variants) if (entry and rank < 2 and entry.variants) else vars_list
        for var in cand_vars:
            if eval_budget <= 0:
                break
            vkey = (os.path.abspath(cpath), var.output_name if var else os.path.basename(cpath))
            if vkey in seen_pairs:
                continue
            seen_pairs.add(vkey)
            eval_budget -= 1
            res = evaluate_candidate(
                entry,
                cpath,
                var,
                f"Structural fingerprint ({var.output_name if var else os.path.basename(cpath)})",
            )
            if res is not None:
                if best_match is None or res.diff.similarity_pct > best_match.diff.similarity_pct:
                    best_match = res
                if res.diff.is_exact:
                    return res
        if eval_budget <= 0:
            break

    if best_match is not None and best_match.diff.similarity_pct >= 35.0:
        return best_match
    return None


def _build_uuid_index(ws: Optional[_parser_mod.Topology2Workspace]) -> Dict[str, List[Tuple[str, TplgClassDef]]]:
    idx: Dict[str, List[Tuple[str, TplgClassDef]]] = {}
    if ws is None:
        return idx
    for mname, cdef in ws.processing_modules.items():
        uhex = _uuid_str_to_hex(str(cdef.defaults.get("uuid", "")))
        if uhex:
            idx.setdefault(uhex, []).append((mname, cdef))
    return idx


def _resolve_widget_class_and_instance(
    w: _ipc4.TplgWidgetDesc,
    uuid_idx: Dict[str, List[Tuple[str, TplgClassDef]]],
    ws: Optional[_parser_mod.Topology2Workspace],
) -> Tuple[str, str, str, Optional[TplgClassDef]]:
    """Map binary widget UUID + DAPM type + name -> (wclass, winst, direction, cdef)."""
    uhex = w.orig_uuid_bytes.hex() if any(w.orig_uuid_bytes) else ""
    candidates = uuid_idx.get(uhex, [])
    lname = w.name.lower()

    # Copier UUID is shared across host-copier, dai-copier, alh-dai-copier, module-copier
    wclass = ""
    if len(candidates) > 1 or any("copier" in c[0] for c in candidates):
        if w.orig_dapm_type == _ipc4.SND_SOC_TPLG_DAPM_AIF_IN:
            wclass = "host-copier"
        elif w.orig_dapm_type == _ipc4.SND_SOC_TPLG_DAPM_AIF_OUT:
            wclass = "host-copier"
        elif w.orig_dapm_type in (_ipc4.SND_SOC_TPLG_DAPM_DAI_IN, _ipc4.SND_SOC_TPLG_DAPM_DAI_OUT):
            wclass = "alh-dai-copier" if "alh" in lname else "dai-copier"
        elif w.orig_dapm_type == _ipc4.SND_SOC_TPLG_DAPM_BUFFER:
            wclass = "module-copier"
    elif len(candidates) == 1:
        wclass = candidates[0][0]

    if not wclass and uhex in _KNOWN_UUID_CLASS_HINTS:
        wclass = _KNOWN_UUID_CLASS_HINTS[uhex]

    if not wclass:
        for pfx, mapped in _PREFIX_CLASS_HINTS:
            if lname.startswith(pfx):
                wclass = mapped
                break

    if not wclass:
        wclass = _DAPM_TYPE_CLASS_HINTS.get(w.orig_dapm_type, "process")

    if wclass == "alh-dai-copier" and ws and wclass not in ws.processing_modules and "alh-copier" in ws.processing_modules:
        wclass = "alh-copier"

    cdef = ws.processing_modules.get(wclass) if ws else None

    # Determine direction & instance ID
    direction = ""
    if w.orig_dapm_type in (_ipc4.SND_SOC_TPLG_DAPM_AIF_IN, _ipc4.SND_SOC_TPLG_DAPM_DAI_IN):
        direction = "playback"
    elif w.orig_dapm_type in (_ipc4.SND_SOC_TPLG_DAPM_AIF_OUT, _ipc4.SND_SOC_TPLG_DAPM_DAI_OUT):
        direction = "capture"
    elif ".capture" in lname:
        direction = "capture"
    elif ".playback" in lname:
        direction = "playback"

    parts = w.name.split(".")
    if parts[-1].isdigit():
        winst = parts[-1]
    elif len(parts) >= 2 and parts[1].isdigit():
        winst = parts[1]
    elif len(parts) >= 3:
        winst = parts[-2] if parts[-1].lower() in ("playback", "capture") else parts[-1]
    else:
        winst = str(w.comp_id)

    return wclass, winst, direction, cdef


def _dapm_type_str(dapm_type: int, wclass: str) -> str:
    rev = {
        _ipc4.SND_SOC_TPLG_DAPM_INPUT: "input",
        _ipc4.SND_SOC_TPLG_DAPM_OUTPUT: "output",
        _ipc4.SND_SOC_TPLG_DAPM_PGA: "pga",
        _ipc4.SND_SOC_TPLG_DAPM_MIXER: "mixer",
        _ipc4.SND_SOC_TPLG_DAPM_AIF_IN: "aif_in",
        _ipc4.SND_SOC_TPLG_DAPM_AIF_OUT: "aif_out",
        _ipc4.SND_SOC_TPLG_DAPM_DAI_IN: "dai_in",
        _ipc4.SND_SOC_TPLG_DAPM_DAI_OUT: "dai_out",
        _ipc4.SND_SOC_TPLG_DAPM_BUFFER: "buffer",
        _ipc4.SND_SOC_TPLG_DAPM_SCHEDULER: "scheduler",
        _ipc4.SND_SOC_TPLG_DAPM_EFFECT: "effect",
        _ipc4.SND_SOC_TPLG_DAPM_SIGGEN: "siggen",
        _ipc4.SND_SOC_TPLG_DAPM_SRC: "src",
        _ipc4.SND_SOC_TPLG_DAPM_ASRC: "asrc",
    }
    return rev.get(dapm_type, wclass)


def _fmt_to_ch_cfg(ch: int, ch_cfg_raw: int) -> str:
    if ch_cfg_raw == 0:
        return "0"
    return str(ch_cfg_raw)


_SAMPLE_TYPE_NAMES: Dict[int, str] = {
    0: "$SAMPLE_TYPE_MSB_INTEGER",
    1: "$SAMPLE_TYPE_LSB_INTEGER",
    2: "$SAMPLE_TYPE_SIGNED_INTEGER",
    3: "$SAMPLE_TYPE_UNSIGNED_INTEGER",
    4: "$SAMPLE_TYPE_FLOAT",
    5: "$SAMPLE_TYPE_A_LAW",
    6: "$SAMPLE_TYPE_MU_LAW",
}


def _fmt_sample_type_str(s_type: int) -> str:
    return _SAMPLE_TYPE_NAMES.get(int(s_type), str(s_type))


def _fmt_interleaving_str(style: int) -> str:
    if int(style) == 0:
        return "interleaved"
    if int(style) == 1:
        return "non-interleaved"
    return str(style)


def _populate_pin_formats_cfg(
    cfg: ConfigNode,
    key: str,
    pin_fmts: List[_ipc4.Ipc4PinFormat],
    is_output: bool,
) -> None:
    if not pin_fmts:
        return
    prefix = "out_" if is_output else "in_"
    bs_key = "obs" if is_output else "ibs"
    pin_key = "output_pin_index" if is_output else "input_pin_index"
    arr = ConfigNode(key=key, node_type="array", category_info=f"{len(pin_fmts)} formats", origin="instance")
    for idx, pf in enumerate(pin_fmts):
        af = pf.audio_fmt
        ch = af.channels_count or 2
        vb = af.valid_bit_depth or af.bit_depth or 32
        item = ConfigNode(key=f"[{idx}]", node_type="object", category_info="format", origin="instance")
        if len(pin_fmts) > 1 or pf.pin_index != 0:
            item.set_scalar(pin_key, str(pf.pin_index), origin="instance")
        item.set_scalar(f"{prefix}rate", str(af.sampling_frequency), origin="instance")
        item.set_scalar(f"{prefix}channels", str(ch), origin="instance")
        item.set_scalar(f"{prefix}bit_depth", str(af.bit_depth), origin="instance")
        item.set_scalar(f"{prefix}valid_bit_depth", str(vb), origin="instance")
        item.set_scalar(f"{prefix}ch_cfg", _fmt_to_ch_cfg(ch, af.ch_cfg), origin="instance")
        item.set_scalar(f"{prefix}ch_map", f"0x{af.ch_map:08x}", origin="instance")
        item.set_scalar(f"{prefix}interleaving_style", _fmt_interleaving_str(af.interleaving_style), origin="instance")
        item.set_scalar(f"{prefix}sample_type", _fmt_sample_type_str(af.s_type), origin="instance")
        if pf.buffer_size > 0:
            item.set_scalar(bs_key, str(pf.buffer_size), origin="instance")
        arr.children.append(item)
    cfg.children = [
        c for c in cfg.children
        if c.key not in (key, f"CombineArrays.{key}")
    ]
    cfg.children.append(arr)


def _fmt_bitmask_to_names(mask: int) -> str:
    bits = [
        (0, "S8"), (2, "S16_LE"), (6, "S24_LE"), (10, "S32_LE"), (14, "FLOAT_LE"), (32, "S24_3LE"),
    ]
    found = [name for bit, name in bits if mask & (1 << bit)]
    return ",".join(found) if found else "S16_LE,S32_LE"


def _rate_bitmask_to_names(mask: int, rmin: int, rmax: int) -> str:
    bits = [
        (0, "5512"), (1, "8000"), (2, "11025"), (3, "16000"), (4, "22050"),
        (5, "32000"), (6, "44100"), (7, "48000"), (8, "64000"), (9, "88200"),
        (10, "96000"), (11, "176400"), (12, "192000"),
    ]
    found = [name for bit, name in bits if mask & (1 << bit)]
    if found:
        return ",".join(found)
    if rmin and rmax and rmin == rmax:
        return str(rmin)
    return "48000"


def _populate_kcontrols_cfg(
    cfg: ConfigNode,
    kctls: List[_ipc4.TplgKcontrolDesc],
) -> None:
    if not kctls:
        return
    ctrl_group = cfg.get_child("Object.Control")
    if ctrl_group is None:
        ctrl_group = ConfigNode(key="Object.Control", node_type="object", category_info="controls", origin="instance")
        cfg.children.append(ctrl_group)
    else:
        ctrl_group.children.clear()

    counts = {"mixer": 0, "enum": 0, "bytes": 0}
    for kc in kctls:
        if kc.ops_info == _ipc4.SND_SOC_TPLG_CTL_BYTES or kc.ctl_type == _ipc4.SND_SOC_TPLG_TYPE_BYTES:
            counts["bytes"] += 1
            ckey = f"bytes.{counts['bytes']}"
            node = ConfigNode(key=ckey, node_type="object", category_info="Control.bytes", origin="instance")
            node.set_scalar("name", kc.name, origin="instance")
            if kc.abi_size > 0:
                node.set_scalar("max", str(kc.abi_size + 32), origin="instance")
                node.set_scalar("abi_type", str(kc.abi_type), origin="instance")
            payload = kc.raw_priv_data or kc.abi_data
            if payload:
                hex_bytes = ",".join(f"0x{b:02x}" for b in payload)
                node.set_scalar("bytes_hex", hex_bytes, category_info=f"{len(payload)} bytes", origin="instance")
            ctrl_group.children.append(node)
        elif kc.enum_texts or kc.ctl_type == _ipc4.SND_SOC_TPLG_TYPE_ENUM:
            counts["enum"] += 1
            ckey = f"enum.{counts['enum']}"
            node = ConfigNode(key=ckey, node_type="object", category_info="Control.enum", origin="instance")
            node.set_scalar("name", kc.name, origin="instance")
            if kc.enum_texts:
                node.set_scalar("enum_options", ",".join(kc.enum_texts), origin="instance", is_immutable=True)
                node.set_scalar("value", kc.enum_texts[0], origin="instance", valid_values=list(kc.enum_texts))
                texts_node = ConfigNode(key="texts", node_type="object", origin="instance")
                vals_node = ConfigNode(key="!values", node_type="array", origin="instance")
                for t in kc.enum_texts:
                    vals_node.children.append(ConfigNode(key=t, value=t, node_type="scalar", origin="instance"))
                texts_node.children.append(vals_node)
                node.children.append(texts_node)
            ctrl_group.children.append(node)
        else:
            counts["mixer"] += 1
            ckey = f"mixer.{counts['mixer']}"
            node = ConfigNode(key=ckey, node_type="object", category_info="Control.mixer", origin="instance")
            node.set_scalar("name", kc.name, origin="instance")
            node.set_scalar("min", str(kc.min_val), origin="instance")
            node.set_scalar("max", str(kc.max_val), origin="instance")
            if kc.invert:
                node.set_scalar("invert", "true", origin="instance")
            if kc.scale_step > 0 or kc.scale_min != 0:
                tlv = ConfigNode(key="Object.Base.tlv.scale", node_type="object", origin="instance")
                tlv.set_scalar("min", str(kc.scale_min), origin="instance")
                tlv.set_scalar("step", str(kc.scale_step), origin="instance")
                tlv.set_scalar("mute", str(kc.scale_mute), origin="instance")
                node.children.append(tlv)
            if kc.max_val == 1:
                node.set_scalar("value", "1", origin="instance")
            else:
                def_v = kc.default_step_value()
                chs = ",".join([str(def_v)] * max(1, kc.num_channels))
                node.set_scalar("value", chs, origin="instance")
            ctrl_group.children.append(node)


def attach_binary_manifest_metadata(
    vm: GraphViewModel,
    tplg: _ipc4.TplgIpc4Topology,
    bin_ver: Optional[TplgBinaryVersionInfo] = None,
    ver_match: Optional[WorkspaceVersionMatch] = None,
) -> None:
    """Attach decoded binary manifest ABI/protocol/version metadata onto vm.root_config."""
    if vm is None or vm.root_config is None:
        return
    if bin_ver is None:
        bin_ver = extract_tplg_version_info(tplg)
    if not (tplg.sof_abi_bytes or bin_ver.ipc_protocol or bin_ver.sof_abi_str or bin_ver.tplg_abi_version):
        return
    abi_node = vm.root_config.get_child("Object.Base.manifest")
    if abi_node is None:
        abi_node = ConfigNode(
            key="Object.Base.manifest",
            node_type="object",
            category_info="SOF Binary ABI",
            origin="instance",
        )
        vm.root_config.children.append(abi_node)
    if bin_ver.ipc_protocol:
        abi_node.set_scalar("ipc_protocol", bin_ver.ipc_protocol, origin="instance")
    if bin_ver.sof_abi_str:
        abi_node.set_scalar("sof_abi", bin_ver.sof_abi_str, origin="instance")
    abi_node.set_scalar("abi_version", str(bin_ver.tplg_abi_version), origin="instance")
    abi_node.set_scalar("tplg_version", str(bin_ver.tplg_version), origin="instance")
    if tplg.sof_abi_bytes:
        abi_node.set_scalar("sof_abi_bytes", ",".join(f"0x{b:02x}" for b in tplg.sof_abi_bytes), origin="instance")
    if ver_match is not None:
        abi_node.set_scalar("version_match", ver_match.status, origin="instance")
        if ver_match.workspace_abi:
            w_s = f"{ver_match.workspace_abi[0]}.{ver_match.workspace_abi[1]}.{ver_match.workspace_abi[2]}"
            abi_node.set_scalar("source_workspace_abi", w_s, origin="instance")


def build_graph_from_tplg(
    ws: Optional[_parser_mod.Topology2Workspace],
    tplg_path: str,
    tplg: Optional[_ipc4.TplgIpc4Topology] = None,
    match_result: Optional[TplgSourceMatchResult] = None,
    version_match: Optional[WorkspaceVersionMatch] = None,
) -> GraphViewModel:
    """Reconstruct an editable GraphViewModel directly from a parsed ALSA .tplg binary."""
    abs_path = os.path.abspath(tplg_path)
    if tplg is None:
        tplg = _ipc4.TplgIpc4Parser.parse_file(abs_path)

    bin_ver = (match_result.version_info if match_result and match_result.version_info else None) or extract_tplg_version_info(tplg)
    eff_ver_match = version_match or (match_result.version_match if match_result else None)

    uuid_idx = _build_uuid_index(ws)
    bname = os.path.basename(abs_path)
    defines: Dict[str, str] = {}
    if match_result and match_result.source_vm:
        for dk in ("PLATFORM", "NUM_DMICS", "DMIC_DRIVER_VERSION"):
            if dk in match_result.source_vm.defines:
                defines[dk] = str(match_result.source_vm.defines[dk])
    if "PLATFORM" not in defines:
        # Infer likely platform from binary stem or widget types
        low_b = bname.lower()
        for plat in ("ptl", "wcl", "lnl", "mtl", "arl", "nvl", "tgl", "adl"):
            if f"-{plat}" in low_b:
                defines["PLATFORM"] = "ptl" if plat in ("ptl", "wcl") else ("mtl" if plat == "arl" else plat)
                break
        if "PLATFORM" not in defines:
            defines["PLATFORM"] = ws.global_defines.get("PLATFORM", "mtl") if ws else "mtl"

    summary = match_result.diff.summary if match_result else "Decoded directly from .tplg binary"
    if eff_ver_match and eff_ver_match.source_desc:
        summary = f"{bin_ver.label} • {eff_ver_match.source_desc} • {summary}"
    elif bin_ver.label:
        summary = f"{bin_ver.label} • {summary}"

    subtitle = f"Binary .tplg  [{bname}]  •  {bin_ver.label}"
    if match_result:
        subtitle += f"  •  Source candidate: {match_result.rel_path} ({match_result.diff.similarity_pct:.0f}%)"

    root_cfg = ConfigNode(key=bname, node_type="object", category_info=subtitle)

    def_node = ConfigNode(key="Define (Active Variables)", node_type="define", category_info=f"{len(defines)} vars")
    for dk, dv in sorted(defines.items()):
        def_node.set_scalar(dk, dv, category_info="Define", origin="define")
    root_cfg.children.append(def_node)

    vm = GraphViewModel(
        title=bname,
        subtitle=subtitle,
        view_kind="topology",
        source_file="",
        defines=defines,
        root_config=root_cfg,
        source_tplg=abs_path,
        binary_match_summary=summary,
    )
    attach_binary_manifest_metadata(vm, tplg, bin_ver, eff_ver_match)

    # Determine pipeline directions from child AIF/DAI widgets before creating containers
    pipe_dir_hints: Dict[int, str] = {}
    for w in tplg.widgets:
        if w.pipeline_id not in tplg.pipelines:
            continue
        if w.orig_dapm_type in (_ipc4.SND_SOC_TPLG_DAPM_AIF_OUT, _ipc4.SND_SOC_TPLG_DAPM_DAI_OUT) or ".capture" in w.name.lower():
            pipe_dir_hints[w.pipeline_id] = "capture"
        elif w.pipeline_id not in pipe_dir_hints and (
            w.orig_dapm_type in (_ipc4.SND_SOC_TPLG_DAPM_AIF_IN, _ipc4.SND_SOC_TPLG_DAPM_DAI_IN) or ".playback" in w.name.lower()
        ):
            pipe_dir_hints[w.pipeline_id] = "playback"

    # Build PipelineContainers
    p_base = ws.processing_modules.get("pipeline") if ws else None
    for pid, pdesc in sorted(tplg.pipelines.items()):
        pdir = pipe_dir_hints.get(pid)
        if not pdir and pdesc.direction_valid:
            pdir = "capture" if pdesc.direction == 1 else "playback"
        pdir = pdir or "playback"
        pcfg = p_base.config_tree.clone() if p_base else ConfigNode("Object.Widget.pipeline", node_type="object")
        pcfg.set_scalar("index", str(pid), origin="instance", is_constructor=True)
        pcfg.set_scalar("priority", str(pdesc.priority), origin="instance")
        pcfg.set_scalar("lp_mode", str(pdesc.lp_mode), origin="instance")
        pcfg.set_scalar("core", str(pdesc.core_id), origin="instance")
        pcfg.set_scalar("dynamic_pipeline", str(pdesc.dynamic_pipeline), origin="instance")
        if pdesc.period:
            pcfg.set_scalar("period", str(pdesc.period), origin="instance")
        pcfg.set_scalar("time_domain", "timer" if pdesc.time_domain == 1 else "dma", origin="instance")
        en_by = f"Decoded from {bname} ({pdesc.name})"
        pcfg.set_scalar("enabled_by", en_by, category_info="Binary Source", origin="default", is_immutable=True)

        p_class = f"tplg-{pdir}" if pdesc.dynamic_pipeline else f"tplg-static-{pdir}"
        vm.containers[pid] = PipelineContainer(
            pipeline_id=pid,
            class_name=p_class,
            direction=pdir,
            enabled_by=en_by,
            config=pcfg,
        )

    # PCM stream -> pcm_id map for host-copier enrichment
    stream_to_pcm: Dict[str, _ipc4.TplgPcmDesc] = {}
    for pcm in tplg.pcms:
        if pcm.playback_stream_name:
            stream_to_pcm[pcm.playback_stream_name] = pcm
        if pcm.capture_stream_name:
            stream_to_pcm[pcm.capture_stream_name] = pcm

    # Build GraphNodes for active SOF widgets (skip dummy ALSA codec endpoint pins outside pipelines)
    reconstructed_widgets: Dict[str, _ipc4.TplgWidgetDesc] = {}
    for w in tplg.widgets:
        has_uuid = any(w.orig_uuid_bytes)
        if w.pipeline_id not in vm.containers:
            if not has_uuid:
                continue
            vm.containers[w.pipeline_id] = PipelineContainer(
                pipeline_id=w.pipeline_id,
                class_name="tplg-pipeline",
                direction=pipe_dir_hints.get(w.pipeline_id, "playback"),
                enabled_by=f"Decoded from {bname}",
            )
        if not has_uuid and w.orig_dapm_type in (
            _ipc4.SND_SOC_TPLG_DAPM_INPUT,
            _ipc4.SND_SOC_TPLG_DAPM_OUTPUT,
            _ipc4.SND_SOC_TPLG_DAPM_OUT_DRV,
        ):
            continue

        wclass, winst, wdir, cdef = _resolve_widget_class_and_instance(w, uuid_idx, ws)
        cfg = cdef.config_tree.clone() if cdef else ConfigNode(f"Class.Widget.{wclass}", node_type="object")
        pdir = vm.containers[w.pipeline_id].direction
        eff_dir = wdir or pdir

        cfg.set_scalar("index", str(w.pipeline_id), origin="pipeline", is_constructor=True)
        cfg.set_scalar("instance", winst, origin="pipeline", is_constructor=True)
        cfg.set_scalar("type", _dapm_type_str(w.orig_dapm_type, wclass), origin="instance")
        if has_uuid:
            cfg.set_scalar("uuid", _uuid_bytes_to_colon(w.orig_uuid_bytes), origin="instance")
        cfg.set_scalar("core_id", str(w.core_id), origin="instance")
        cfg.set_scalar("num_input_pins", str(w.num_input_pins), origin="instance")
        cfg.set_scalar("num_output_pins", str(w.num_output_pins), origin="instance")
        cfg.set_scalar("num_input_audio_formats", str(len(w.input_pin_fmts)), origin="instance")
        cfg.set_scalar("num_output_audio_formats", str(len(w.output_pin_fmts)), origin="instance")
        if _ipc4.SOF_TKN_COMP_CPC in w.word_tokens:
            cfg.set_scalar("cpc", str(w.word_tokens[_ipc4.SOF_TKN_COMP_CPC]), origin="instance")
        if _ipc4.SOF_TKN_COMP_IS_PAGES in w.word_tokens:
            cfg.set_scalar("is_pages", str(w.word_tokens[_ipc4.SOF_TKN_COMP_IS_PAGES]), origin="instance")
        if w.proc_domain == 1:
            cfg.set_scalar("scheduler_domain", "DP", origin="instance")
        if w.stream_name:
            cfg.set_scalar("stream_name", w.stream_name, origin="instance")
        if wclass in ("host-copier", "dai-copier", "alh-dai-copier", "alh-copier"):
            cfg.set_scalar("direction", eff_dir, origin="instance")
        if _ipc4.SOF_TKN_DAI_TYPE in w.str_tokens:
            dt = w.str_tokens[_ipc4.SOF_TKN_DAI_TYPE]
            cfg.set_scalar("dai_type", dt, origin="instance")
            cfg.set_scalar("copier_type", dt, origin="instance")
        if _ipc4.SOF_TKN_DAI_INDEX in w.word_tokens:
            cfg.set_scalar("dai_index", str(w.word_tokens[_ipc4.SOF_TKN_DAI_INDEX]), origin="instance")
        if _ipc4.SOF_TKN_COMP_NODE_TYPE in w.word_tokens:
            cfg.set_scalar("node_type", f"0x{w.word_tokens[_ipc4.SOF_TKN_COMP_NODE_TYPE]:x}", origin="instance")
        if _ipc4.SOF_TKN_DEEP_BUFFER_DMA_MS in w.word_tokens:
            cfg.set_scalar("deep_buffer_dma_ms", str(w.word_tokens[_ipc4.SOF_TKN_DEEP_BUFFER_DMA_MS]), origin="instance")
        if _ipc4.SOF_TKN_COMP_PERIOD_SINK_COUNT in w.word_tokens:
            cfg.set_scalar("period_sink_count", str(w.word_tokens[_ipc4.SOF_TKN_COMP_PERIOD_SINK_COUNT]), origin="instance")
        if _ipc4.SOF_TKN_COMP_PERIOD_SOURCE_COUNT in w.word_tokens:
            cfg.set_scalar("period_source_count", str(w.word_tokens[_ipc4.SOF_TKN_COMP_PERIOD_SOURCE_COUNT]), origin="instance")
        if _ipc4.SOF_TKN_INTEL_DMIC_DRIVER_VERSION in w.word_tokens:
            cfg.set_scalar("driver_version", str(w.word_tokens[_ipc4.SOF_TKN_INTEL_DMIC_DRIVER_VERSION]), origin="instance")

        # Component-specific decoded configuration parameters (PGA gain/ramp, SRC, ASRC)
        if wclass == "gain" or w.orig_dapm_type == _ipc4.SND_SOC_TPLG_DAPM_PGA:
            curve_names = {
                0: "windows_no_fade",
                1: "windows_fade",
                2: "linear",
                3: "log",
                4: "linear_zc",
                5: "log_zc",
            }
            if _ipc4.SOF_TKN_GAIN_RAMP_TYPE in w.word_tokens or w.pga_curve_type != 0:
                ct_name = curve_names.get(w.pga_curve_type, str(w.pga_curve_type))
                cfg.set_scalar("curve_type", ct_name, origin="instance")
            if _ipc4.SOF_TKN_GAIN_RAMP_DURATION in w.word_tokens or w.pga_curve_duration != 0:
                cfg.set_scalar("curve_duration", str(w.pga_curve_duration), origin="instance")
            if _ipc4.SOF_TKN_GAIN_VAL in w.word_tokens or w.pga_target_volume != 0x7FFFFFFF:
                cfg.set_scalar("init_value", str(w.pga_target_volume), origin="instance")
        elif wclass == "src" or w.orig_dapm_type == _ipc4.SND_SOC_TPLG_DAPM_SRC:
            if _ipc4.SOF_TKN_SRC_RATE_IN in w.word_tokens:
                cfg.set_scalar("rate_in", str(w.word_tokens[_ipc4.SOF_TKN_SRC_RATE_IN]), origin="instance")
            if _ipc4.SOF_TKN_SRC_RATE_OUT in w.word_tokens or w.src_sink_rate > 0:
                cfg.set_scalar("rate_out", str(w.src_sink_rate or w.word_tokens.get(_ipc4.SOF_TKN_SRC_RATE_OUT, 0)), origin="instance")
        elif wclass == "asrc" or w.orig_dapm_type == _ipc4.SND_SOC_TPLG_DAPM_ASRC:
            if _ipc4.SOF_TKN_ASRC_RATE_OUT in w.word_tokens or w.asrc_out_freq > 0:
                cfg.set_scalar("rate_out", str(w.asrc_out_freq or w.word_tokens.get(_ipc4.SOF_TKN_ASRC_RATE_OUT, 0)), origin="instance")
            if _ipc4.SOF_TKN_ASRC_OPERATION_MODE in w.word_tokens or w.asrc_mode != 0:
                cfg.set_scalar("operation_mode", str(w.asrc_mode), origin="instance")

        pcm_match = stream_to_pcm.get(w.stream_name)
        if pcm_match is not None and wclass == "host-copier":
            cfg.set_scalar("pcm_id", str(pcm_match.pcm_id), origin="instance")

        _populate_pin_formats_cfg(cfg, "Object.Base.input_audio_format", w.input_pin_fmts, is_output=False)
        _populate_pin_formats_cfg(cfg, "Object.Base.output_audio_format", w.output_pin_fmts, is_output=True)

        for pin_idx, target_wname in enumerate(w.input_pin_binding, start=1):
            if target_wname:
                bnode = ConfigNode(key=f"Object.Base.input_pin_binding.{pin_idx}", node_type="object", origin="instance")
                bnode.set_scalar("input_pin_binding_name", target_wname, origin="instance")
                cfg.children.append(bnode)
        for pin_idx, target_wname in enumerate(w.output_pin_binding, start=1):
            if target_wname:
                bnode = ConfigNode(key=f"Object.Base.output_pin_binding.{pin_idx}", node_type="object", origin="instance")
                bnode.set_scalar("output_pin_binding_name", target_wname, origin="instance")
                cfg.children.append(bnode)

        _populate_kcontrols_cfg(cfg, w.orig_kcontrols)

        in_badge = _parser_mod.Topology2Workspace.summarize_pin_audio_format(cfg, "in")
        out_badge = _parser_mod.Topology2Workspace.summarize_pin_audio_format(cfg, "out")
        wtype_s = str(cfg.get_scalar("type", wclass))
        w_sub = f"Pipe {w.pipeline_id} • {wclass} ({wtype_s})"
        if pcm_match is not None and wclass == "host-copier":
            w_sub += f" • PCM {pcm_match.pcm_id}"
        if w.stream_name:
            w_sub += f" ({w.stream_name})"

        badges: List[str] = []
        if w.orig_kcontrols:
            badges.append(f"{len(w.orig_kcontrols)} ctl")
        if w.proc_domain == 1:
            badges.append("DP")

        n_in = 0 if wclass == "siggen" else max(1, w.num_input_pins)
        n_out = max(1, w.num_output_pins)
        in_ports = [GraphPort(f"in{i}", f"in.{i}", "in", "audio") for i in range(n_in)]
        out_ports = [GraphPort(f"out{i}", f"out.{i}", "out", "audio") for i in range(n_out)]

        map_cat = _parser_mod.Topology2Workspace._map_category("Widget", wclass)
        wnode = GraphNode(
            id=w.name,
            title=w.name,
            subtitle=w_sub,
            category=map_cat,
            class_category="Widget",
            class_name=wclass,
            instance_id=winst,
            pipeline_id=w.pipeline_id,
            pipeline_class=vm.containers[w.pipeline_id].class_name,
            in_ports=in_ports,
            out_ports=out_ports,
            in_fmt_badge=in_badge,
            out_fmt_badge=out_badge,
            badges=badges,
            config=cfg,
            class_def=cdef,
            source_file="",
        )
        vm.nodes[wnode.id] = wnode
        reconstructed_widgets[w.name] = w
        if ws is not None:
            ws.attach_widget_kcontrol_nodes(vm, wnode)

    # Build GraphEdges from DAPM routes with pin binding resolution
    seen_edges: Set[Tuple[str, str]] = set()
    for ridx, r in enumerate(tplg.routes):
        if r.source_name not in vm.nodes or r.sink_name not in vm.nodes:
            continue
        if (r.source_name, r.sink_name) in seen_edges:
            continue
        seen_edges.add((r.source_name, r.sink_name))

        src_node = vm.nodes[r.source_name]
        snk_node = vm.nodes[r.sink_name]
        src_w = reconstructed_widgets.get(r.source_name)
        snk_w = reconstructed_widgets.get(r.sink_name)

        src_port = "out0"
        if src_w and src_w.output_pin_binding and r.sink_name in src_w.output_pin_binding:
            src_port = f"out{src_w.output_pin_binding.index(r.sink_name)}"
        snk_port = "in0"
        if snk_w and snk_w.input_pin_binding and r.source_name in snk_w.input_pin_binding:
            snk_port = f"in{snk_w.input_pin_binding.index(r.source_name)}"

        is_inter = (
            src_node.pipeline_id is not None
            and snk_node.pipeline_id is not None
            and src_node.pipeline_id != snk_node.pipeline_id
        )
        ecfg = ConfigNode("Object.Base.route", node_type="object")
        ecfg.set_scalar("source", r.source_name, origin="instance")
        ecfg.set_scalar("sink", r.sink_name, origin="instance")
        vm.edges.append(
            GraphEdge(
                id=f"edge_{ridx}",
                source_node=r.source_name,
                sink_node=r.sink_name,
                source_port=src_port,
                sink_port=snk_port,
                pipeline_id=src_node.pipeline_id,
                is_inter_pipeline=is_inter,
                config=ecfg,
            )
        )

    # Record decoded PCMs and DAI Backend Links in root_config
    for pcm in tplg.pcms:
        pnode = ConfigNode(key=f"Object.PCM.pcm.{pcm.pcm_id}", node_type="object", category_info="Binary PCM", origin="instance")
        pnode.set_scalar("id", str(pcm.pcm_id), origin="instance")
        pnode.set_scalar("name", pcm.name, origin="instance")
        direction = "duplex" if (pcm.playback and pcm.capture) else ("capture" if pcm.capture else "playback")
        pnode.set_scalar("direction", direction, origin="instance")
        if pcm.capture_compatible_d0i3:
            pnode.set_scalar("capture_compatible_d0i3", "true", origin="instance")
        if pcm.playback and pcm.playback_stream_name:
            pb_caps = ConfigNode(key="Object.PCM.pcm_caps.playback", node_type="object", origin="instance")
            pb_caps.set_scalar("name", pcm.playback_stream_name, origin="instance")
            pb_caps.set_scalar("formats", _fmt_bitmask_to_names(pcm.pb_formats), origin="instance")
            pb_caps.set_scalar("rates", _rate_bitmask_to_names(pcm.pb_rates, pcm.pb_rate_min, pcm.pb_rate_max), origin="instance")
            pb_caps.set_scalar("channels_min", str(pcm.pb_channels_min or 2), origin="instance")
            pb_caps.set_scalar("channels_max", str(pcm.pb_channels_max or 2), origin="instance")
            pnode.children.append(pb_caps)
        if pcm.capture and pcm.capture_stream_name:
            cap_caps = ConfigNode(key="Object.PCM.pcm_caps.capture", node_type="object", origin="instance")
            cap_caps.set_scalar("name", pcm.capture_stream_name, origin="instance")
            cap_caps.set_scalar("formats", _fmt_bitmask_to_names(pcm.cap_formats), origin="instance")
            cap_caps.set_scalar("rates", _rate_bitmask_to_names(pcm.cap_rates, pcm.cap_rate_min, pcm.cap_rate_max), origin="instance")
            cap_caps.set_scalar("channels_min", str(pcm.cap_channels_min or 2), origin="instance")
            cap_caps.set_scalar("channels_max", str(pcm.cap_channels_max or 2), origin="instance")
            pnode.children.append(cap_caps)
        root_cfg.children.append(pnode)

    # Enrich DAI links with stream direction hints from connected DAI copier widgets when missing
    dai_widget_hints: Dict[Tuple[str, int], Tuple[str, str]] = {}
    for w in tplg.widgets:
        dt_w = w.str_tokens.get(_ipc4.SOF_TKN_DAI_TYPE, "")
        di_w = w.word_tokens.get(_ipc4.SOF_TKN_DAI_INDEX)
        if dt_w and di_w is not None:
            w_dir = (
                "capture"
                if (
                    w.orig_dapm_type in (_ipc4.SND_SOC_TPLG_DAPM_DAI_OUT, _ipc4.SND_SOC_TPLG_DAPM_AIF_OUT)
                    or ".capture" in w.name.lower()
                    or "capture" in w.stream_name.lower()
                )
                else "playback"
            )
            dai_widget_hints[(dt_w.upper(), int(di_w))] = (w_dir, w.stream_name)

    _daifmt_names = {1: "I2S", 4: "DSP_A", 5: "DSP_B"}
    for link in tplg.links:
        lnode = ConfigNode(key=f"Object.Dai.link.{link.link_id}", node_type="object", category_info="Binary Backend Link", origin="instance")
        lnode.set_scalar("id", str(link.link_id), origin="instance")
        lnode.set_scalar("name", link.name or f"link_{link.link_id}", origin="instance")
        dt_l = link.str_tokens.get(_ipc4.SOF_TKN_DAI_TYPE, "")
        di_l = link.word_tokens.get(_ipc4.SOF_TKN_DAI_INDEX)
        if dt_l:
            lnode.set_scalar("dai_type", dt_l, origin="instance")
        if di_l is not None:
            lnode.set_scalar("dai_index", str(di_l), origin="instance")
        if dt_l and di_l is not None and (dt_l.upper(), int(di_l)) in dai_widget_hints:
            h_dir, h_sname = dai_widget_hints[(dt_l.upper(), int(di_l))]
            lnode.set_scalar("direction", h_dir, origin="instance")
            if h_sname and not link.name:
                lnode.set_scalar("name", h_sname, origin="instance")
        if link.hw_configs:
            lnode.set_scalar("default_hw_config_id", str(link.default_hw_config_id), origin="instance")
            sel_hw = next(
                (hc for hc in link.hw_configs if hc.config_id == link.default_hw_config_id),
                link.hw_configs[0],
            )
            if sel_hw.fsync_rate:
                lnode.set_scalar("fsync_rate", str(sel_hw.fsync_rate), origin="instance")
            if sel_hw.bclk_rate:
                lnode.set_scalar("bclk_rate", str(sel_hw.bclk_rate), origin="instance")
            if sel_hw.tdm_slots:
                lnode.set_scalar("tdm_slots", str(sel_hw.tdm_slots), origin="instance")
            if sel_hw.tdm_slot_width:
                lnode.set_scalar("tdm_slot_width", str(sel_hw.tdm_slot_width), origin="instance")
            base_hw_name = link.name or f"link_{link.link_id}"
            for hidx, hc in enumerate(link.hw_configs):
                hc_node = ConfigNode(
                    key=f'Object.Base.hw_config."{hidx + 1}"',
                    node_type="object",
                    category_info="Hardware Config",
                    origin="instance",
                )
                hc_node.set_scalar("id", str(hc.config_id), origin="instance")
                hc_name = base_hw_name if len(link.hw_configs) == 1 else f"{base_hw_name}_{hc.config_id}"
                hc_node.set_scalar("name", hc_name, origin="instance")
                fmt_name = _daifmt_names.get(hc.fmt & 0xF)
                if fmt_name:
                    hc_node.set_scalar("format", fmt_name, origin="instance")
                if hc.mclk_rate:
                    hc_node.set_scalar("mclk_freq", str(hc.mclk_rate), origin="instance")
                if hc.bclk_rate:
                    hc_node.set_scalar("bclk_freq", str(hc.bclk_rate), origin="instance")
                if hc.fsync_rate:
                    hc_node.set_scalar("fsync_freq", str(hc.fsync_rate), origin="instance")
                if hc.tdm_slots:
                    hc_node.set_scalar("tdm_slots", str(hc.tdm_slots), origin="instance")
                if hc.tdm_slot_width:
                    hc_node.set_scalar("tdm_slot_width", str(hc.tdm_slot_width), origin="instance")
                lnode.children.append(hc_node)
        root_cfg.children.append(lnode)

    if ws is not None:
        ws.attach_host_copier_io_nodes(vm)

    return vm
