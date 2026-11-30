#!/usr/bin/env python3
"""Vendor zine (v0.14.1) and its full dependency tree into an absolute directory
(default: /usr/share/zig) and build offline using `zig build --system` and `--fork`.

Optionally (--link-system-c), patches vendored supermd and tree_sitter build.zig
to dynamically link Ubuntu/system C libraries (libcmark-gfm, libcmark-gfm-extensions,
and libtree-sitter) instead of compiling their bundled C sources statically.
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
import urllib.request


DEFAULT_REPO = "https://github.com/kristoff-it/zine.git"
DEFAULT_TAG = "v0.14.1"
DEFAULT_VENDOR_DIR = "/usr/share/zig"
ZON_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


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
    """Align a dependency's .url and .hash in build.zig.zon via zon-edit.

    Workaround for Zig 0.17.1 Maker.zig bug where two distinct hashes mapping to
    the same --fork (for a package that itself has dependencies, e.g. translate_c)
    trigger `putAssumeCapacityNoClobber` panic (SIGABRT).
    """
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
    """Download a .tar.gz/.tar.xz archive and strip the single top-level directory if present."""
    archive_path = work_dir / f"archive-{stage_dir.name}"
    urllib.request.urlretrieve(url, archive_path)

    extract_dir = work_dir / f"extract-{stage_dir.name}"
    extract_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, mode="r:*") as tf:
        if sys.version_info >= (3, 12):
            tf.extractall(path=extract_dir, filter="data")
        else:
            tf.extractall(path=extract_dir)

    entries = list(extract_dir.iterdir())
    if len(entries) == 1 and entries[0].is_dir():
        shutil.copytree(entries[0], stage_dir)
    else:
        shutil.copytree(extract_dir, stage_dir)


def fetch_dependency(url: str, work_dir: Path, stage_dir: Path) -> None:
    if url.startswith("git+"):
        git_spec = url[len("git+"):]
        if "#" not in git_spec:
            raise RuntimeError(f"Git dependency URL missing #rev fragment: {url}")
        repo_part, git_rev = git_spec.split("#", 1)
        if not git_rev:
            raise RuntimeError(f"Git dependency URL has empty #rev fragment: {url}")
        # Strip optional ?ref=... query parameter used by Zig's fetcher.
        git_repo = repo_part.split("?", 1)[0]
        clone_and_export_git(git_repo, git_rev, work_dir, stage_dir, is_tag=False)
    elif url.startswith(("https://", "http://")):
        download_and_extract_tarball(url, work_dir, stage_dir)
    else:
        raise RuntimeError(f"Unsupported dependency URL scheme: {url}")


def vendor_directory(src_dir: Path, dest_dir: Path) -> None:
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    shutil.copytree(src_dir, dest_dir)


def patch_for_system_c_libs(vendor_dir: Path) -> None:
    """Patch vendored supermd and tree_sitter to dynamically link system C libraries."""
    supermd_build = vendor_dir / "supermd" / "build.zig"
    if supermd_build.is_file():
        src = supermd_build.read_text(encoding="utf-8")
        replacements = [
            (
                '    t.linkLibrary(gfm.artifact("cmark-gfm"));\n'
                '    t.linkLibrary(gfm.artifact("cmark-gfm-extensions"));',
                '    t.addIncludePath(gfm.path("."));\n'
                '    t.addSystemIncludePath(.{ .cwd_relative = "/usr/include" });',
            ),
            (
                '    supermd.linkLibrary(gfm.artifact("cmark-gfm"));\n'
                '    supermd.linkLibrary(gfm.artifact("cmark-gfm-extensions"));',
                '    supermd.linkSystemLibrary("cmark-gfm", .{});\n'
                '    supermd.linkSystemLibrary("cmark-gfm-extensions", .{});',
            ),
            (
                '    unit_tests.root_module.linkLibrary(gfm.artifact("cmark-gfm"));\n'
                '    unit_tests.root_module.linkLibrary(gfm.artifact("cmark-gfm-extensions"));',
                '    unit_tests.root_module.linkSystemLibrary("cmark-gfm", .{});\n'
                '    unit_tests.root_module.linkSystemLibrary("cmark-gfm-extensions", .{});',
            ),
        ]
        for old, new in replacements:
            if old not in src:
                raise RuntimeError(f"Expected snippet not found in {supermd_build}: {old!r}")
            src = src.replace(old, new, 1)
        supermd_build.write_text(src, encoding="utf-8")
        print(f"==> Patched {supermd_build} to dynamically link system libcmark-gfm & libcmark-gfm-extensions")

    ts_build = vendor_dir / "tree_sitter" / "build.zig"
    if ts_build.is_file():
        src = ts_build.read_text(encoding="utf-8")
        replacements = [
            (
                '        .name = "tree-sitter",',
                '        .name = "tree-sitter-grammars",',
            ),
            (
                '    lib.root_module.addCSourceFiles(.{ .files = &.{"tree-sitter/lib/src/lib.c"}, .flags = &flags });',
                '    lib.root_module.linkSystemLibrary("tree-sitter", .{});',
            ),
        ]
        for old, new in replacements:
            if old not in src:
                raise RuntimeError(f"Expected snippet not found in {ts_build}: {old!r}")
            src = src.replace(old, new, 1)
        ts_build.write_text(src, encoding="utf-8")
        print(f"==> Patched {ts_build} to dynamically link system libtree-sitter")


def vendor_dependencies_bfs(
    root_manifest: Path,
    vendor_dir: Path,
    work_dir: Path,
    zonq_cmd: list[str],
    zon_edit_cmd: list[str],
    root_pkg_name: str,
) -> list[Path]:
    """BFS-traverse build.zig.zon dependencies so root-level pins win on duplicate ProjectIds."""
    fork_dirs: list[Path] = []
    seen_pkgs: set[str] = {root_pkg_name}
    canonical_pins: dict[str, tuple[str, str]] = {}
    seen_hashes: set[str] = set()
    queue: deque[Path] = deque([root_manifest])
    counter = 0

    while queue:
        manifest_path = queue.popleft()
        root_node = query_zon_json(zonq_cmd, ".", manifest_path)
        deps_node = zon_object_fields(root_node).get("dependencies")
        if not deps_node:
            continue

        for dep_key, dep_node in zon_object_fields(deps_node).items():
            dep_fields = zon_object_fields(dep_node)
            dep_url = zon_scalar(dep_fields.get("url"))
            dep_hash = zon_scalar(dep_fields.get("hash"))
            dep_lazy = bool(zon_scalar(dep_fields.get("lazy")))

            if not dep_url:
                continue

            # Skip lazy deps except xcode-frameworks on macOS.
            if dep_lazy and not (dep_key == "frameworks" and sys.platform == "darwin"):
                print(f"==> Skipping lazy dependency '{dep_key}'")
                continue

            if dep_hash and dep_hash in seen_hashes:
                continue

            # Named Zig packages have hashes like "<name>-<ver>-..."; raw packages start with "N-V-".
            is_raw_pkg = bool(dep_hash and dep_hash.startswith("N-V-"))
            if not is_raw_pkg and dep_hash:
                # Extract Zig package name prefix if already vendored (e.g. translate_c 2.0.2 vs 0.0.0).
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
                    queue.append(dep_vendor_dir / "build.zig.zon")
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
        description="Vendor zine v0.14.1 and its dependencies and build offline with --system and --fork."
    )
    parser.add_argument("--repo", default=os.environ.get("ZINE_REPO", DEFAULT_REPO))
    parser.add_argument("--tag", default=os.environ.get("ZINE_TAG", DEFAULT_TAG))
    parser.add_argument("--vendor-dir", default=os.environ.get("ZIG_VENDOR_DIR", DEFAULT_VENDOR_DIR))
    parser.add_argument("--out-dir", default=os.environ.get("BUILD_OUT_DIR", str(Path.cwd() / "zig-out")))
    parser.add_argument("--cache-dir", default=os.environ.get("BUILD_CACHE_DIR", str(Path.cwd() / ".zig-cache")))
    parser.add_argument("--zon-tools-dir", default=os.environ.get("ZON_TOOLS_DIR"))
    parser.add_argument(
        "--link-system-c",
        action="store_true",
        default=os.environ.get("LINK_SYSTEM_C", "").lower() in ("1", "true", "yes"),
        help="Patch supermd and tree_sitter to dynamically link system libcmark-gfm and libtree-sitter",
    )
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

    with tempfile.TemporaryDirectory(prefix="zine-build-") as tmp:
        work_dir = Path(tmp)

        print(f"==> Cloning zine {args.tag}")
        zine_stage = work_dir / "zine"
        clone_and_export_git(args.repo, args.tag, work_dir, zine_stage, is_tag=True)

        zine_manifest = zine_stage / "build.zig.zon"
        root_fields = zon_object_fields(query_zon_json(zonq_cmd, ".", zine_manifest))
        pkg_name = zon_scalar(root_fields.get("name"))
        pkg_version = zon_scalar(root_fields.get("version"))
        if not pkg_name:
            raise RuntimeError("Could not determine .name from zine build.zig.zon")
        print(f"==> Discovered root package: {pkg_name} ({pkg_version})")

        zine_vendor_dir = vendor_dir / pkg_name
        vendor_directory(zine_stage, zine_vendor_dir)
        print(f"==> Vendored {pkg_name} to {zine_vendor_dir}")

        fork_dirs = vendor_dependencies_bfs(
            zine_vendor_dir / "build.zig.zon",
            vendor_dir,
            work_dir,
            zonq_cmd,
            zon_edit_cmd,
            pkg_name,
        )

    if args.link_system_c:
        patch_for_system_c_libs(vendor_dir)

    fork_args = [f"--fork={d}" for d in fork_dirs]
    zig_build_cmd = [
        "zig",
        "build",
        "--verbose",
        f"-Dversion={pkg_version}",
        "--system",
        str(vendor_dir),
        *fork_args,
        "--cache-dir",
        str(cache_dir),
        "--prefix",
        str(out_dir),
    ]

    print(f"==> Building {pkg_name} offline with --system and --fork")
    run_cmd(zig_build_cmd, cwd=zine_vendor_dir)

    zine_bin = out_dir / "bin" / "zine"
    print("==> Verifying built binary")
    run_cmd([str(zine_bin), "--version"])

    if sys.platform.startswith("linux") and shutil.which("ldd"):
        print("==> Inspecting dynamic library links (ldd)")
        ldd_out = run_cmd(["ldd", str(zine_bin)], capture_output=True).stdout.decode("utf-8")
        print(ldd_out)
        if args.link_system_c:
            for expected_lib in ("libcmark-gfm", "libcmark-gfm-extensions", "libtree-sitter"):
                if expected_lib not in ldd_out:
                    raise RuntimeError(f"Expected {expected_lib} to be dynamically linked in {zine_bin}")
            print("==> Verified dynamic linking to libcmark-gfm, libcmark-gfm-extensions, and libtree-sitter")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
