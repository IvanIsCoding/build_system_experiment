#!/usr/bin/env python3
"""Vendor zig-minisign (0.1.14) and its dependencies into an absolute directory
(default: /usr/share/zig) and build offline using `zig build --system` and `--fork`.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any


DEFAULT_REPO = "https://github.com/jedisct1/zig-minisign.git"
DEFAULT_TAG = "0.1.14"
DEFAULT_VENDOR_DIR = "/usr/share/zig"


def resolve_zonq_cmd(zon_tools_dir: str | None) -> list[str]:
    """Resolve how to invoke zonq without installing anything to PATH locally."""
    if shutil.which("zonq"):
        return ["zonq"]

    candidates: list[Path] = []
    if zon_tools_dir:
        candidates.append(Path(zon_tools_dir))
    candidates.extend([
        Path.home() / "Projects" / "zon-tools",
        Path.home() / "zon-tools",
    ])
    for candidate in candidates:
        if candidate.is_dir():
            return ["go", "-C", str(candidate), "run", "./cmd/zonq"]

    return ["go", "run", "github.com/IvanIsCoding/zon-tools/cmd/zonq@latest"]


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


def zon_object_fields(node: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if node.get("kind") != "object":
        return {}
    fields: dict[str, dict[str, Any]] = {}
    for entry in node.get("value", []):
        name = entry.get("name")
        if isinstance(name, str):
            fields[name] = entry["value"]
    return fields


def zon_scalar_str(node: dict[str, Any] | None) -> str | None:
    if not node:
        return None
    if node.get("kind") in ("string", "enum") and isinstance(node.get("value"), str):
        return node["value"]
    return None


def clone_and_export_git(repo_url: str, rev: str, work_dir: Path, stage_dir: Path, *, is_tag: bool = False) -> None:
    """Clone a git repo without triggering background gc/maintenance and export a clean tree."""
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


def vendor_directory(src_dir: Path, dest_dir: Path) -> None:
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    shutil.copytree(src_dir, dest_dir)


def vendor_dependencies(
    manifest_path: Path,
    vendor_dir: Path,
    work_dir: Path,
    zonq_cmd: list[str],
    fork_dirs: list[Path],
    seen_pkgs: set[str],
) -> None:
    root = query_zon_json(zonq_cmd, ".", manifest_path)
    fields = zon_object_fields(root)
    deps_node = fields.get("dependencies")
    if not deps_node:
        return

    for dep_key, dep_node in zon_object_fields(deps_node).items():
        dep_fields = zon_object_fields(dep_node)
        dep_url = zon_scalar_str(dep_fields.get("url"))
        dep_hash = zon_scalar_str(dep_fields.get("hash"))
        if not dep_url:
            continue

        print(f"==> Found dependency '{dep_key}': url={dep_url} hash={dep_hash}")

        if not dep_url.startswith("git+"):
            raise RuntimeError(f"Unsupported dependency URL scheme: {dep_url}")

        git_spec = dep_url[len("git+"):]
        if "#" not in git_spec:
            raise RuntimeError(f"Git dependency URL missing #rev fragment: {dep_url}")
        git_repo, git_rev = git_spec.split("#", 1)
        if not git_rev:
            raise RuntimeError(f"Git dependency URL has empty #rev fragment: {dep_url}")

        dep_stage = work_dir / f"dep-{dep_key}"
        clone_and_export_git(git_repo, git_rev, work_dir, dep_stage, is_tag=False)

        dep_pkg_name = dep_key
        dep_manifest = dep_stage / "build.zig.zon"
        if dep_manifest.is_file():
            dep_root = query_zon_json(zonq_cmd, ".", dep_manifest)
            dep_pkg_name = zon_scalar_str(zon_object_fields(dep_root).get("name")) or dep_key

        dep_vendor_dir = vendor_dir / dep_pkg_name
        if dep_pkg_name not in seen_pkgs:
            vendor_directory(dep_stage, dep_vendor_dir)
            seen_pkgs.add(dep_pkg_name)
            print(f"==> Vendored {dep_pkg_name} to {dep_vendor_dir}")
            fork_dirs.append(dep_vendor_dir)

            if (dep_vendor_dir / "build.zig.zon").is_file():
                vendor_dependencies(
                    dep_vendor_dir / "build.zig.zon",
                    vendor_dir,
                    work_dir,
                    zonq_cmd,
                    fork_dirs,
                    seen_pkgs,
                )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Vendor zig-minisign and its dependencies and build offline with --system and --fork."
    )
    parser.add_argument("--repo", default=os.environ.get("MINISIGN_REPO", DEFAULT_REPO))
    parser.add_argument("--tag", default=os.environ.get("MINISIGN_TAG", DEFAULT_TAG))
    parser.add_argument("--vendor-dir", default=os.environ.get("ZIG_VENDOR_DIR", DEFAULT_VENDOR_DIR))
    parser.add_argument("--out-dir", default=os.environ.get("BUILD_OUT_DIR", str(Path.cwd() / "zig-out")))
    parser.add_argument("--cache-dir", default=os.environ.get("BUILD_CACHE_DIR", str(Path.cwd() / ".zig-cache")))
    parser.add_argument("--zon-tools-dir", default=os.environ.get("ZON_TOOLS_DIR"))
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    vendor_dir = Path(args.vendor_dir)
    if not vendor_dir.is_absolute():
        print(f"error: --vendor-dir / ZIG_VENDOR_DIR must be an absolute path (got: {vendor_dir})", file=sys.stderr)
        return 1

    out_dir = Path(args.out_dir).resolve()
    cache_dir = Path(args.cache_dir).resolve()
    zonq_cmd = resolve_zonq_cmd(args.zon_tools_dir)

    vendor_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="minizign-build-") as tmp:
        work_dir = Path(tmp)

        print(f"==> Cloning zig-minisign {args.tag}")
        minisign_stage = work_dir / "zig-minisign"
        clone_and_export_git(args.repo, args.tag, work_dir, minisign_stage, is_tag=True)

        minisign_manifest = minisign_stage / "build.zig.zon"
        root_fields = zon_object_fields(query_zon_json(zonq_cmd, ".", minisign_manifest))
        pkg_name = zon_scalar_str(root_fields.get("name"))
        pkg_version = zon_scalar_str(root_fields.get("version"))
        if not pkg_name:
            raise RuntimeError("Could not determine .name from zig-minisign build.zig.zon")
        print(f"==> Discovered root package: {pkg_name} ({pkg_version})")

        minisign_vendor_dir = vendor_dir / pkg_name
        vendor_directory(minisign_stage, minisign_vendor_dir)
        print(f"==> Vendored {pkg_name} to {minisign_vendor_dir}")

        fork_dirs: list[Path] = []
        seen_pkgs: set[str] = {pkg_name}
        vendor_dependencies(
            minisign_vendor_dir / "build.zig.zon",
            vendor_dir,
            work_dir,
            zonq_cmd,
            fork_dirs,
            seen_pkgs,
        )

    fork_args = [f"--fork={d}" for d in fork_dirs]
    common_zig_args = [
        "--verbose",
        "--system",
        str(vendor_dir),
        *fork_args,
        "--cache-dir",
        str(cache_dir),
        "--prefix",
        str(out_dir),
    ]

    print(f"==> Building {pkg_name} offline with --system and --fork")
    run_cmd(["zig", "build", *common_zig_args], cwd=minisign_vendor_dir)

    print("==> Running unit tests offline with --system and --fork")
    run_cmd(["zig", "build", "test", *common_zig_args], cwd=minisign_vendor_dir)

    print("==> Verifying built binary")
    run_cmd([str(out_dir / "bin" / "minizign"), "-v"])

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
