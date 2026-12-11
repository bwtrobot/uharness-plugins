"""流式打包包含本地模型权重（与可选离线 wheels/）的自包含 Release zip，并生成 Release index.json。"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import zipfile

CHUNK_BYTES = 1024 * 1024
DEFAULT_RELEASE_BASE_URL = "https://github.com/bwtrobot/uharness-plugins/releases/download/v1.0.0"
FORBIDDEN_SUFFIXES = frozenset(
    {".py", ".pyc", ".pyo", ".sh", ".bash", ".zsh", ".so", ".dylib", ".dll", ".exe", ".bat", ".cmd", ".ps1"}
)
UNCOMPRESSED_SUFFIXES = frozenset({".safetensors", ".onnx", ".onnx_data", ".data", ".bin", ".pt", ".pth", ".gguf", ".npz", ".whl"})
DESCRIPTOR_FILENAMES = ("decision-plugin.json", "laya-plugin.json", "speech-plugin.json")


def _iter_regular_files(root: Path, prefix: str, *, wheels_subdir: str = "wheels") -> list[tuple[str, Path]]:
    items: list[tuple[str, Path]] = []
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"目录无效或为符号链接: {root}")
    wheels_prefix = wheels_subdir.strip().strip("/") or "wheels"
    for current_root, dir_names, file_names in os.walk(root, followlinks=False):
        current = Path(current_root)
        for d in dir_names:
            if (current / d).is_symlink():
                raise ValueError(f"禁止符号链接目录: {current / d}")
        for name in file_names:
            path = current / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"只能包含普通文件: {path}")
            rel = path.relative_to(root).as_posix()
            arc_name = f"{prefix}/{rel}" if prefix else rel
            if arc_name == "uharness-extension.json":
                continue
            suffix = path.suffix.lower()
            if suffix in FORBIDDEN_SUFFIXES:
                raise ValueError(f"自包含发布包禁止携带可执行脚本或原生库: {arc_name}")
            if suffix == ".whl" and not arc_name.startswith(f"{wheels_prefix}/"):
                raise ValueError(f"wheel 仅允许位于 {wheels_prefix}/ 子目录: {arc_name}")
            items.append((arc_name, path))
    return items


def _read_descriptor_subdirs(plugin_dir: Path) -> tuple[str, str]:
    for name in DESCRIPTOR_FILENAMES:
        path = plugin_dir / name
        if path.is_file() and not path.is_symlink():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                w_sub = str(raw.get("bundledWeightsSubdir") or "weights").strip().strip("/") or "weights"
                wh_sub = str(raw.get("bundledWheelsSubdir") or "wheels").strip().strip("/") or "wheels"
                return w_sub, wh_sub
    return "weights", "wheels"


def _merge_unique_entries(base_entries: list[tuple[str, Path]], extra_entries: list[tuple[str, Path]]) -> list[tuple[str, Path]]:
    merged: dict[str, Path] = {}
    for arc_name, path in base_entries:
        if arc_name in merged:
            raise ValueError(f"插件目录内出现重复归档路径: {arc_name}")
        merged[arc_name] = path
    for arc_name, path in extra_entries:
        if arc_name in merged and merged[arc_name].resolve() != path.resolve():
            raise ValueError(f"归档路径重复且来源冲突（请勿同时在插件目录与外部参数提供同名文件）: {arc_name}")
        merged[arc_name] = path
    return sorted(merged.items(), key=lambda item: item[0])


def _stream_payload_sha256(entries: list[tuple[str, Path]]) -> str:
    digest = hashlib.sha256()
    for arc_name, path in sorted(entries, key=lambda item: item[0]):
        digest.update(arc_name.encode("utf-8"))
        digest.update(b"\0")
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


def _stream_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def build_release_bundle(
    plugin_dir: Path,
    weights_dir: Path | None,
    dist_dir: Path,
    *,
    wheels_dir: Path | None = None,
    release_base_url: str = DEFAULT_RELEASE_BASE_URL,
) -> dict[str, object]:
    manifest_path = plugin_dir / "uharness-extension.json"
    if not manifest_path.is_file():
        raise ValueError(f"插件目录缺少 uharness-extension.json: {plugin_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    weights_subdir, wheels_subdir = _read_descriptor_subdirs(plugin_dir)
    base_entries = _iter_regular_files(plugin_dir, "", wheels_subdir=wheels_subdir)
    extra_entries: list[tuple[str, Path]] = []
    if weights_dir is not None:
        extra_entries.extend(_iter_regular_files(weights_dir, weights_subdir, wheels_subdir=wheels_subdir))
    if wheels_dir is not None:
        extra_entries.extend(_iter_regular_files(wheels_dir, wheels_subdir, wheels_subdir=wheels_subdir))
    entries = _merge_unique_entries(base_entries, extra_entries)

    payload_sha256 = _stream_payload_sha256(entries)
    bundle_manifest = dict(manifest)
    bundle_manifest["integrity"] = {"sha256": payload_sha256}
    bundle_manifest["signature"] = {"algorithm": "sha256-digest", "value": payload_sha256}

    dist_dir.mkdir(parents=True, exist_ok=True)
    archive_name = f"{bundle_manifest['extensionId']}-{bundle_manifest['version']}-bundle.zip"
    archive_path = dist_dir / archive_name
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
        archive.writestr("uharness-extension.json", json.dumps(bundle_manifest, ensure_ascii=False, indent=2) + "\n")
        for arc_name, path in entries:
            compress = zipfile.ZIP_STORED if path.suffix.lower() in UNCOMPRESSED_SUFFIXES else zipfile.ZIP_DEFLATED
            archive.write(path, arc_name, compress_type=compress)

    artifact_sha256 = _stream_file_sha256(archive_path)
    (dist_dir / f"{archive_name}.sha256").write_text(f"{artifact_sha256}  {archive_name}\n", encoding="utf-8")
    return {
        "manifest": bundle_manifest,
        "artifactUrl": f"{release_base_url.rstrip('/')}/{archive_name}",
        "artifactSha256": artifact_sha256,
        "archivePath": str(archive_path),
    }


KIND_DIR_MAP = {"plugin": "plugins", "tool": "tools", "mcp": "mcps", "skill": "skills"}


def main() -> int:
    parser = argparse.ArgumentParser(description="流式构建含模型权重/离线 wheels 的 uHarness 自包含扩展 Release zip")
    parser.add_argument("--kind", choices=("plugin", "tool", "mcp", "skill"), default="plugin")
    parser.add_argument("--plugin", required=True)
    parser.add_argument("--weights-dir", type=Path, default=None)
    parser.add_argument("--wheels-dir", type=Path, default=None)
    parser.add_argument("--release-base-url", default=DEFAULT_RELEASE_BASE_URL)
    parser.add_argument("--index-version", type=int, default=5)
    parser.add_argument("--valid-days", type=int, default=365)
    parser.add_argument("--output-index", type=Path, default=None)
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[1]
    plugin_dir = repo_root / KIND_DIR_MAP[args.kind] / args.plugin
    result = build_release_bundle(
        plugin_dir, args.weights_dir, repo_root / "dist", wheels_dir=args.wheels_dir, release_base_url=args.release_base_url
    )
    print(f"已流式生成自包含发布包：{result['archivePath']}")
    print(f"artifactSha256: {result['artifactSha256']}")
    if args.output_index is not None:
        expires_at = (datetime.now(timezone.utc) + timedelta(days=args.valid_days)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        index_payload = {
            "indexVersion": args.index_version,
            "expiresAt": expires_at,
            "extensions": [{"manifest": result["manifest"], "artifactUrl": result["artifactUrl"], "artifactSha256": result["artifactSha256"]}],
        }
        args.output_index.parent.mkdir(parents=True, exist_ok=True)
        args.output_index.write_text(json.dumps(index_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已生成 Release 索引：{args.output_index}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
