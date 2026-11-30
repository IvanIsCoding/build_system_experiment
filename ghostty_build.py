#!/usr/bin/env python3
"""Vendor Ghostty (v1.4.0) and its Linux dependency tree into an absolute directory
(default: /usr/share/zig) and build offline using `zig build --system` and `--fork`.

Ghostty natively supports Zig's `--system` integration for C/C++ libraries
(freetype, harfbuzz, fontconfig, libpng, zlib, oniguruma, glslang, spirv-cross,
gtk4-layer-shell, simdutf, highway, gtk4, libadwaita, wayland, x11, etc.), so
this script vendors:
  - Ghostty itself at `<vendor_dir>/ghostty`
  - Required named Zig packages at `<vendor_dir>/<pkg_name>` (passed via `--fork`)
  - Required non-system raw `N-V-*` packages (dcimgui, wuffs, pixels, fonts,
    themes, wayland protocol XMLs) at `<vendor_dir>/<hash>` (resolved via `--system`)
"""

from __future__ import annotations

import argparse
from collections import deque
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from typing import Any


DEFAULT_REPO = "https://github.com/ghostty-org/ghostty.git"
DEFAULT_TAG = "v1.4.0"
DEFAULT_VENDOR_DIR = "/usr/share/zig"
ZON_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Lazy dependencies in Ghostty's root/pkg build.zig.zon that are required for a
# Linux GTK4+Wayland+X11 build with `--system` (all other C libs come from apt).
LINUX_REQUIRED_LAZY_ROOT_DEPS = {
    # Named Zig packages (passed via --fork)
    "libxev",
    "vaxis",
    "z2d",
    "zig_wayland",
    "zf",
    "gobject",
    # Local ./pkg/* wrappers that still need raw non-system N-V-* assets/headers
    "dcimgui",
    "wuffs",
    "gtk4_layer_shell",
    "opengl",
    "glslang",
    "spirv_cross",
    # Raw N-V-* data/protocol packages resolved via --system
    "wayland",
    "wayland_protocols",
    "plasma_wayland_protocols",
    "jetbrains_mono",
    "nerd_fonts_symbols_only",
    "iterm2_themes",
}

# Lazy N-V-* dependencies inside Ghostty's ./pkg/* wrappers that are requested
# during configure/build even with `--system` (no system package or header translate).
LINUX_REQUIRED_LAZY_PKG_DEPS = {
    "bindings",
    "imgui",
    "wuffs",
    "pixels",
    "glslang",
    "spirv_cross",
}


def resolve_zon_tool_cmd(tool: str, zon_tools_dir: str | None) -> list[str]:
    """Resolve how to invoke a zon-tools CLI without installing to PATH locally."""
    if shutil.which(tool):
        return [tool]

    candidates: list[Path] = []
    if zon_tools_dir:
        candidates.append(Path(zon_tools_dir))
    candidates.extend([
        Path.home() / "Projects" / "zon-tools",
        Path.home() / "zon-tools",
    ])
    for candidate in candidates:
        if candidate.is_dir():
            return ["go", "-C", str(candidate), "run", f"./cmd/{tool}"]

    return ["go", "run", f"github.com/IvanIsCoding/zon-tools/cmd/{tool}@latest"]


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    input_bytes: bytes | None = None,
    capture_output: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        input=input_bytes,
        capture_output=capture_output,
        check=True,
    )


def query_zon_json(zonq_cmd: list[str], expr: str, manifest_path: Path) -> dict[str, Any]:
    """Query a ZON file via `zonq --json` (passed on stdin so `go -C` works cleanly)."""
    result = run_cmd(
        [*zonq_cmd, "--json", expr],
        input_bytes=manifest_path.read_bytes(),
        capture_output=True,
    )
    return json.loads(result.stdout.decode("utf-8"))


def format_zon_ident(name: str) -> str:
    if ZON_IDENT_RE.match(name):
        return name
    return f"@{json.dumps(name)}"


def align_dependency_pin(
    zon_edit_cmd: list[str],
    manifest_path: Path,
    dep_key: str,
    canonical_url: str,
    canonical_hash: str,
) -> None:
    """Align a dependency's .url and .hash in build.zig.zon via zon-edit."""
    dep_path = f".dependencies.{format_zon_ident(dep_key)}"
    run_cmd([
        *zon_edit_cmd,
        "--file",
        str(manifest_path.resolve()),
        "set",
        f"{dep_path}.url",
        json.dumps(canonical_url),
        "--then",
        "set",
        f"{dep_path}.hash",
        json.dumps(canonical_hash),
    ])


def zon_object_fields(node: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if node.get("kind") != "object":
        return {}
    fields: dict[str, dict[str, Any]] = {}
    for entry in node.get("value", []):
        name = entry.get("name")
        if isinstance(name, str):
            fields[name] = entry["value"]
    return fields


def zon_scalar(node: dict[str, Any] | None) -> Any:
    if not node:
        return None
    if node.get("kind") in ("string", "enum", "bool"):
        return node.get("value")
    return None


def clone_and_export_git(
    repo_url: str,
    rev: str,
    work_dir: Path,
    stage_dir: Path,
    *,
    is_tag: bool = False,
) -> None:
    """Clone a git repo without background gc/maintenance and export a clean tree."""
    repo_dir = work_dir / f"repo-{stage_dir.name}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    git_base = ["git", "-c", "gc.auto=0", "-c", "maintenance.auto=false"]

    if is_tag:
        run_cmd([*git_base, "clone", "--depth", "1", "--branch", rev, repo_url, str(repo_dir)])
        archive_ref = "HEAD"
    else:
        run_cmd([*git_base, "clone", "--filter=blob:none", "--no-checkout", repo_url, str(repo_dir)])
        archive_ref = rev

    archive = run_cmd(
        ["git", "-C", str(repo_dir), "archive", "--format=tar", archive_ref],
        capture_output=True,
    )
    run_cmd(["tar", "-xf", "-", "-C", str(stage_dir)], input_bytes=archive.stdout)


def download_and_extract_tarball(url: str, work_dir: Path, stage_dir: Path) -> None:
    """Download a .tar.gz/.tgz/.tar.xz/.tar.zst archive and strip single top-level dir."""
    suffix = ""
    for ext in (".tar.zst", ".tar.gz", ".tar.xz", ".tgz"):
        if url.endswith(ext):
            suffix = ext
            break
    archive_path = work_dir / f"archive-{stage_dir.name}{suffix}"
    run_cmd(["curl", "-fsSL", "-o", str(archive_path), url])

    extract_dir = work_dir / f"extract-{stage_dir.name}"
    extract_dir.mkdir(parents=True, exist_ok=True)

    if url.endswith(".tar.zst"):
        run_cmd(["tar", "--zstd", "-xf", str(archive_path), "-C", str(extract_dir)])
    else:
        with tarfile.open(archive_path, mode="r:*") as tf:
            if sys.version_info >= (3, 12):
                tf.extractall(path=extract_dir, filter="data")
            else:
                tf.extractall(path=extract_dir)

    entries = list(extract_dir.iterdir())
    if len(entries) == 1 and entries[0].is_dir():
        shutil.copytree(entries[0], stage_dir, symlinks=True)
    else:
        shutil.copytree(extract_dir, stage_dir, symlinks=True)


def fetch_dependency(url: str, work_dir: Path, stage_dir: Path) -> None:
    if url.startswith("git+"):
        git_spec = url[len("git+"):]
        if "#" not in git_spec:
            raise RuntimeError(f"Git dependency URL missing #rev fragment: {url}")
        repo_part, git_rev = git_spec.split("#", 1)
        if not git_rev:
            raise RuntimeError(f"Git dependency URL has empty #rev fragment: {url}")
        git_repo = repo_part.split("?", 1)[0]
        clone_and_export_git(git_repo, git_rev, work_dir, stage_dir, is_tag=False)
    elif url.startswith(("https://", "http://")):
        download_and_extract_tarball(url, work_dir, stage_dir)
    else:
        raise RuntimeError(f"Unsupported dependency URL scheme: {url}")


def vendor_directory(src_dir: Path, dest_dir: Path) -> None:
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    shutil.copytree(src_dir, dest_dir, symlinks=True)


def vendor_dependencies_bfs(
    root_manifest: Path,
    vendor_dir: Path,
    work_dir: Path,
    zonq_cmd: list[str],
    zon_edit_cmd: list[str],
    root_pkg_name: str,
) -> list[Path]:
    """BFS-traverse Ghostty's build.zig.zon and local ./pkg/* manifests."""
    fork_dirs: list[Path] = []
    seen_pkgs: set[str] = {root_pkg_name}
    canonical_pins: dict[str, tuple[str, str]] = {}
    seen_hashes: set[str] = set()
    seen_manifests: set[Path] = {root_manifest.resolve()}

    # Queue entries: (manifest_path, scope) where scope is "root", "local_pkg", or "remote".
    queue: deque[tuple[Path, str]] = deque([(root_manifest, "root")])
    counter = 0

    while queue:
        manifest_path, scope = queue.popleft()
        root_node = query_zon_json(zonq_cmd, ".", manifest_path)
        deps_node = zon_object_fields(root_node).get("dependencies")
        if not deps_node:
            continue

        for dep_key, dep_node in zon_object_fields(deps_node).items():
            dep_fields = zon_object_fields(dep_node)
            dep_path = zon_scalar(dep_fields.get("path"))
            dep_url = zon_scalar(dep_fields.get("url"))
            dep_hash = zon_scalar(dep_fields.get("hash"))
            dep_lazy = bool(zon_scalar(dep_fields.get("lazy")))

            # Handle local path dependencies (e.g. ./pkg/translate-c, ./pkg/wuffs, ./pkg/dcimgui).
            if dep_path:
                if dep_lazy and not (scope == "root" and dep_key in LINUX_REQUIRED_LAZY_ROOT_DEPS):
                    continue
                sub_manifest = (manifest_path.parent / dep_path / "build.zig.zon").resolve()
                if sub_manifest.is_file() and sub_manifest not in seen_manifests:
                    seen_manifests.add(sub_manifest)
                    queue.append((sub_manifest, "local_pkg"))
                continue

            if not dep_url:
                continue

            if dep_lazy:
                if scope == "root" and dep_key in LINUX_REQUIRED_LAZY_ROOT_DEPS:
                    pass
                elif scope == "local_pkg" and dep_key in LINUX_REQUIRED_LAZY_PKG_DEPS:
                    pass
                else:
                    print(f"==> Skipping lazy dependency '{dep_key}' (scope={scope})")
                    continue

            if dep_hash and dep_hash in seen_hashes:
                continue

            is_raw_pkg = bool(dep_hash and dep_hash.startswith("N-V-"))
            if not is_raw_pkg and dep_hash:
                hash_pkg_name = dep_hash.split("-", 1)[0]
                if hash_pkg_name in canonical_pins:
                    canon_url, canon_hash = canonical_pins[hash_pkg_name]
                    if dep_hash != canon_hash:
                        print(
                            f"==> Aligning {manifest_path} dependency '{dep_key}' "
                            f"({dep_hash} -> {canon_hash}) via zon-edit"
                        )
                        align_dependency_pin(zon_edit_cmd, manifest_path, dep_key, canon_url, canon_hash)
                    seen_hashes.add(dep_hash)
                    continue

            print(f"==> Fetching dependency '{dep_key}': url={dep_url} hash={dep_hash}")
            counter += 1
            dep_stage = work_dir / f"dep-{counter}-{dep_key}"
            fetch_dependency(dep_url, work_dir, dep_stage)

            dep_manifest = dep_stage / "build.zig.zon"
            if dep_manifest.is_file() and not is_raw_pkg:
                dep_root = query_zon_json(zonq_cmd, ".", dep_manifest)
                dep_pkg_name = zon_scalar(zon_object_fields(dep_root).get("name")) or dep_key
                if dep_pkg_name in seen_pkgs:
                    if dep_pkg_name in canonical_pins and dep_hash:
                        canon_url, canon_hash = canonical_pins[dep_pkg_name]
                        if dep_hash != canon_hash:
                            print(
                                f"==> Aligning {manifest_path} dependency '{dep_key}' "
                                f"({dep_hash} -> {canon_hash}) via zon-edit"
                            )
                            align_dependency_pin(zon_edit_cmd, manifest_path, dep_key, canon_url, canon_hash)
                else:
                    dep_vendor_dir = vendor_dir / dep_pkg_name
                    vendor_directory(dep_stage, dep_vendor_dir)
                    seen_pkgs.add(dep_pkg_name)
                    if dep_hash:
                        canonical_pins[dep_pkg_name] = (dep_url, dep_hash)
                    fork_dirs.append(dep_vendor_dir)
                    next_manifest = (dep_vendor_dir / "build.zig.zon").resolve()
                    seen_manifests.add(next_manifest)
                    queue.append((next_manifest, "remote"))
                    print(f"==> Vendored Zig package '{dep_pkg_name}' to {dep_vendor_dir}")
            else:
                if not dep_hash:
                    raise RuntimeError(f"Non-ZON dependency '{dep_key}' is missing a .hash")
                dep_vendor_dir = vendor_dir / dep_hash
                vendor_directory(dep_stage, dep_vendor_dir)
                print(f"==> Vendored raw package '{dep_key}' to {dep_vendor_dir}")

            if dep_hash:
                seen_hashes.add(dep_hash)

    return fork_dirs


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Vendor Ghostty v1.4.0 and its dependencies and build offline with --system and --fork."
    )
    parser.add_argument("--repo", default=os.environ.get("GHOSTTY_REPO", DEFAULT_REPO))
    parser.add_argument("--tag", default=os.environ.get("GHOSTTY_TAG", DEFAULT_TAG))
    parser.add_argument("--vendor-dir", default=os.environ.get("ZIG_VENDOR_DIR", DEFAULT_VENDOR_DIR))
    parser.add_argument("--out-dir", default=os.environ.get("BUILD_OUT_DIR", str(Path.cwd() / "zig-out")))
    parser.add_argument("--cache-dir", default=os.environ.get("BUILD_CACHE_DIR", str(Path.cwd() / ".zig-cache")))
    parser.add_argument("--optimize", default=os.environ.get("GHOSTTY_OPTIMIZE", "ReleaseFast"))
    parser.add_argument("--zon-tools-dir", default=os.environ.get("ZON_TOOLS_DIR"))
    return parser.parse_args()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)

    args = parse_args()

    vendor_dir = Path(args.vendor_dir)
    if not vendor_dir.is_absolute():
        print(f"error: --vendor-dir / ZIG_VENDOR_DIR must be an absolute path (got: {vendor_dir})", file=sys.stderr)
        return 1

    out_dir = Path(args.out_dir).resolve()
    cache_dir = Path(args.cache_dir).resolve()
    zonq_cmd = resolve_zon_tool_cmd("zonq", args.zon_tools_dir)
    zon_edit_cmd = resolve_zon_tool_cmd("zon-edit", args.zon_tools_dir)

    vendor_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="ghostty-build-") as tmp:
        work_dir = Path(tmp)

        print(f"==> Cloning ghostty {args.tag}")
        ghostty_stage = work_dir / "ghostty"
        clone_and_export_git(args.repo, args.tag, work_dir, ghostty_stage, is_tag=True)

        ghostty_manifest = ghostty_stage / "build.zig.zon"
        root_fields = zon_object_fields(query_zon_json(zonq_cmd, ".", ghostty_manifest))
        pkg_name = zon_scalar(root_fields.get("name"))
        pkg_version = zon_scalar(root_fields.get("version"))
        if not pkg_name:
            raise RuntimeError("Could not determine .name from ghostty build.zig.zon")
        print(f"==> Discovered root package: {pkg_name} ({pkg_version})")

        ghostty_vendor_dir = vendor_dir / pkg_name
        vendor_directory(ghostty_stage, ghostty_vendor_dir)
        print(f"==> Vendored {pkg_name} to {ghostty_vendor_dir}")

        fork_dirs = vendor_dependencies_bfs(
            ghostty_vendor_dir / "build.zig.zon",
            vendor_dir,
            work_dir,
            zonq_cmd,
            zon_edit_cmd,
            pkg_name,
        )

    fork_args = [f"--fork={d}" for d in fork_dirs]
    zig_build_cmd = [
        "zig",
        "build",
        "--verbose",
        f"-Doptimize={args.optimize}",
        "-Dcpu=baseline",
        f"-Dversion-string={pkg_version}",
        "-Dsentry=false",
        "-Demit-docs=false",
        "-fsys=highway",
        "--system",
        str(vendor_dir),
        *fork_args,
        "--cache-dir",
        str(cache_dir),
        "--prefix",
        str(out_dir),
    ]

    print(f"==> Building {pkg_name} offline with --system and --fork")
    run_cmd(zig_build_cmd, cwd=ghostty_vendor_dir)

    ghostty_bin = out_dir / "bin" / "ghostty"
    print("==> Verifying built binary")
    run_cmd([str(ghostty_bin), "+version"])

    if sys.platform.startswith("linux") and shutil.which("ldd"):
        print("==> Inspecting dynamic library links (ldd)")
        ldd_out = run_cmd(["ldd", str(ghostty_bin)], capture_output=True).stdout.decode("utf-8")
        print(ldd_out)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
