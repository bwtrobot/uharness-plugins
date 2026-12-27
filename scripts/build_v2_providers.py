"""构建 uharness-plugins 的三槽 v2 参考包、独立替代引擎示例、v2 模板与兼容索引（index-v2.json）。

重要安全与兼容约束：
1. v1 兼容索引 index.json 仅保留 plugins/ 下的 schemaVersion=1 包，旧宿主查询绝不收到 v2 包；
2. plugins-v2/ 与 dist/*-v2*.zip 严禁携带任何松散 .py/.sh/.so 文件，全部代码以确定性纯 Python .whl 位于 wheels/；
3. 所有参考与独立引擎 wheel 零 import uharness，完全经标准 JSON-RPC v2 线协议与宿主对接。
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import zipfile

from build_index import DEFAULT_BASE_URL, build_repository, pack_extension

_FIXED_ZIP_TIME = (2026, 12, 21, 0, 0, 0)
_TEXT_WHEEL_SUFFIXES = frozenset({".py", ".json", ".md", ".txt", ".toml", ".cfg", ".ini"})


def _record_hash(data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    return "sha256=" + base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_deterministic_wheel(src_root: Path, dist_name: str, version: str, out_dir: Path) -> Path:
    """纯标准库构建确定性 PEP 427 纯 Python wheel（含 METADATA / WHEEL / RECORD）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    norm = re.sub(r"[-_.]+", "_", dist_name)
    wheel_path = out_dir / f"{norm}-{version}-py3-none-any.whl"
    dist_info = f"{norm}-{version}.dist-info"
    files: list[tuple[str, bytes]] = []
    for path in sorted(src_root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        raw = path.read_bytes()
        if path.suffix.lower() in _TEXT_WHEEL_SUFFIXES and b"\r\n" in raw:
            raw = raw.replace(b"\r\n", b"\n")
        files.append((path.relative_to(src_root).as_posix(), raw))
    metadata = (
        f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n"
        "Summary: UHarness autonomous v2 capability provider\nRequires-Python: >=3.11\n"
    ).encode("utf-8")
    wheel_meta = (
        "Wheel-Version: 1.0\nGenerator: uharness-plugins-v2-builder\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    ).encode("utf-8")
    files.append((f"{dist_info}/METADATA", metadata))
    files.append((f"{dist_info}/WHEEL", wheel_meta))
    record_lines = [f"{rel},{_record_hash(data)},{len(data)}" for rel, data in files]
    record_lines.append(f"{dist_info}/RECORD,,")
    files.append((f"{dist_info}/RECORD", ("\n".join(record_lines) + "\n").encode("utf-8")))
    with zipfile.ZipFile(wheel_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, data in files:
            info = zipfile.ZipInfo(rel, date_time=_FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, data)
    return wheel_path


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def _base_manifest(ext_id: str, display_name: str, version: str, capability: str) -> dict[str, object]:
    return {
        "extensionId": ext_id,
        "extensionKind": "plugin",
        "displayName": display_name,
        "version": version,
        "hostApiVersion": "1",
        "trustTier": "verified_market",
        "executionMode": "sandboxed_subprocess",
        "permissions": ["process_spawn", "workspace_read"],
        "capabilities": [capability],
        "capabilitySchemas": {},
        "skills": [],
        "mcpServers": [],
        "dependencies": [],
        "integrity": {"sha256": "0" * 64},
        "signature": {"algorithm": "sha256-digest", "value": "0" * 64},
    }


def _v2_package_specs() -> list[dict[str, object]]:
    return [
        {
            "dir": "laya-multilingual",
            "wheel_pkg": ("uharness_laya_provider", "uharness-laya-provider", "0.2.0"),
            "manifest": _base_manifest("laya-multilingual", "Laya Multilingual 决策插件 (v2)", "0.2.0", "decision.route"),
            "desc_file": "decision-plugin.json",
            "descriptor": {
                "schemaVersion": 2,
                "role": "decision.route",
                "capability": "decision.route",
                "providerEntry": "uharness_laya_provider.worker",
                "modelSlug": "laya-multilingual",
                "modelRepo": "convaiinnovations/laya-multilingual",
                "modelReposBySource": {
                    "modelscope": "convaiinnovations/laya-multilingual",
                    "huggingface": "convaiinnovations/laya-multilingual",
                },
                "displayModelName": "Laya Multilingual v2 (Autonomous Wheel)",
                "requestTimeoutMs": 60000,
                "maxLineBytes": 524288,
                "defaultDeviceMode": "auto",
                "defaultPrecisionMode": "fp4_auto",
                "bundledWeightsSubdir": "weights",
                "bundledWheelsSubdir": "wheels",
                "features": {"supportsWarmup": True, "supportsEvaluate": True},
                "runtimeDeps": ["uharness-laya-provider==0.2.0", "laya", "onnxruntime", "torch", "transformers", "safetensors", "tokenizers", "huggingface-hub", "modelscope"],
            },
        },
        {
            "dir": "laya-0.5-plus",
            "wheel_pkg": ("uharness_laya_provider", "uharness-laya-provider", "0.2.0"),
            "manifest": _base_manifest("laya-0.5-plus", "Laya 0.5 Plus 决策插件 (v2)", "0.2.0", "decision.route"),
            "desc_file": "decision-plugin.json",
            "descriptor": {
                "schemaVersion": 2,
                "role": "decision.route",
                "capability": "decision.route",
                "providerEntry": "uharness_laya_provider.worker",
                "modelSlug": "laya-0.5-plus",
                "modelRepo": "convaiinnovations/laya",
                "modelReposBySource": {
                    "modelscope": "convaiinnovations/laya",
                    "huggingface": "convaiinnovations/laya",
                },
                "displayModelName": "Laya 0.5 Plus v2 (Autonomous Wheel)",
                "requestTimeoutMs": 60000,
                "maxLineBytes": 524288,
                "defaultDeviceMode": "auto",
                "defaultPrecisionMode": "fp4_auto",
                "bundledWeightsSubdir": "weights",
                "bundledWheelsSubdir": "wheels",
                "features": {"supportsWarmup": True, "supportsEvaluate": True},
                "runtimeDeps": ["uharness-laya-provider==0.2.0", "laya", "onnxruntime", "torch", "transformers", "safetensors", "tokenizers", "huggingface-hub", "modelscope"],
            },
        },
        {
            "dir": "audio8-asr",
            "wheel_pkg": ("uharness_audio8_provider", "uharness-audio8-provider", "0.2.0"),
            "manifest": _base_manifest("audio8-asr", "Audio8 语音识别插件 (v2)", "0.2.0", "speech.recognize"),
            "desc_file": "speech-plugin.json",
            "descriptor": {
                "schemaVersion": 2,
                "role": "speech.recognize",
                "capability": "speech.recognize",
                "providerEntry": "uharness_audio8_provider.asr_worker",
                "modelSlug": "audio8-asr",
                "modelRepo": "Edge0/ark-asr-0.6b-int8-onnx",
                "modelReposBySource": {
                    "modelscope": "Edge0/ark-asr-0.6b-int8-onnx",
                    "huggingface": "Edge0/ark-asr-0.6b-int8-onnx",
                },
                "displayModelName": "Audio8 / ARK-ASR 0.6B v2 (ONNX INT8)",
                "requestTimeoutMs": 120000,
                "maxLineBytes": 524288,
                "defaultDeviceMode": "auto",
                "defaultPrecisionMode": "fp4_auto",
                "bundledWeightsSubdir": "weights",
                "bundledWheelsSubdir": "wheels",
                "features": {"supportsWarmup": True},
                "runtimeDeps": ["uharness-audio8-provider==0.2.0", "onnxruntime", "tokenizers>=0.21,<0.24", "numpy", "soundfile", "huggingface-hub", "modelscope", "transformers>=4.57.0,<5"],
            },
        },
        {
            "dir": "audio8-tts",
            "wheel_pkg": ("uharness_audio8_provider", "uharness-audio8-provider", "0.2.0"),
            "manifest": _base_manifest("audio8-tts", "Audio8 语音合成插件 (v2)", "0.2.0", "speech.synthesize"),
            "desc_file": "speech-plugin.json",
            "descriptor": {
                "schemaVersion": 2,
                "role": "speech.synthesize",
                "capability": "speech.synthesize",
                "providerEntry": "uharness_audio8_provider.tts_worker",
                "modelSlug": "audio8-tts",
                "modelRepo": "stephvax/audio8-tts-realistic-0.6b-onnx-int4",
                "modelReposBySource": {
                    "modelscope": "Edge0/Audio8-TTS-Preview-0.6B-ONNX-INT4",
                    "huggingface": "stephvax/audio8-tts-realistic-0.6b-onnx-int4",
                },
                "displayModelName": "Audio8 TTS 0.6B v2 (ONNX INT4)",
                "requestTimeoutMs": 120000,
                "maxLineBytes": 524288,
                "defaultDeviceMode": "auto",
                "defaultPrecisionMode": "fp4_auto",
                "bundledWeightsSubdir": "weights",
                "bundledWheelsSubdir": "wheels",
                "features": {"supportsWarmup": True, "supportsStreamingSynthesis": True, "supportsVoiceProfile": True},
                "actions": [{"actionId": "read_aloud", "appliesTo": "completed_assistant_message"}],
                "runtimeDeps": ["uharness-audio8-provider==0.2.0", "onnxruntime", "tokenizers>=0.21,<0.24", "numpy", "soundfile", "huggingface-hub", "modelscope"],
            },
        },
        {
            "dir": "alt-decision-rule-v2",
            "wheel_pkg": ("alt_decision_engine", "alt-decision-engine", "0.1.0"),
            "manifest": _base_manifest("alt-decision-rule-v2", "独立词法决策引擎 (v2 示例)", "0.1.0", "decision.route"),
            "desc_file": "decision-plugin.json",
            "descriptor": {
                "schemaVersion": 2,
                "role": "decision.route",
                "capability": "decision.route",
                "providerEntry": "alt_decision_engine.worker",
                "modelSlug": "alt-decision-rule-v2",
                "modelRepo": "builtin/alt-decision",
                "displayModelName": "独立词法决策引擎 (v2)",
                "requestTimeoutMs": 10000,
                "maxLineBytes": 524288,
                "defaultDeviceMode": "cpu",
                "defaultPrecisionMode": "fp32",
                "bundledWheelsSubdir": "wheels",
                "features": {"supportsWarmup": True, "supportsEvaluate": True},
                "runtimeDeps": ["alt-decision-engine==0.1.0"],
            },
        },
        {
            "dir": "alt-asr-dsp-v2",
            "wheel_pkg": ("alt_asr_engine", "alt-asr-engine", "0.1.0"),
            "manifest": _base_manifest("alt-asr-dsp-v2", "独立声学特征识别引擎 (v2 示例)", "0.1.0", "speech.recognize"),
            "desc_file": "speech-plugin.json",
            "descriptor": {
                "schemaVersion": 2,
                "role": "speech.recognize",
                "capability": "speech.recognize",
                "providerEntry": "alt_asr_engine.worker",
                "modelSlug": "alt-asr-dsp-v2",
                "modelRepo": "builtin/alt-asr",
                "displayModelName": "独立声学特征识别引擎 (v2)",
                "requestTimeoutMs": 15000,
                "maxLineBytes": 524288,
                "defaultDeviceMode": "cpu",
                "defaultPrecisionMode": "fp32",
                "bundledWheelsSubdir": "wheels",
                "features": {"supportsWarmup": True},
                "runtimeDeps": ["alt-asr-engine==0.1.0"],
            },
        },
        {
            "dir": "alt-tts-synth-v2",
            "wheel_pkg": ("alt_tts_engine", "alt-tts-engine", "0.1.0"),
            "manifest": _base_manifest("alt-tts-synth-v2", "独立共振峰合成引擎 (v2 示例)", "0.1.0", "speech.synthesize"),
            "desc_file": "speech-plugin.json",
            "descriptor": {
                "schemaVersion": 2,
                "role": "speech.synthesize",
                "capability": "speech.synthesize",
                "providerEntry": "alt_tts_engine.worker",
                "modelSlug": "alt-tts-synth-v2",
                "modelRepo": "builtin/alt-tts",
                "displayModelName": "独立共振峰合成引擎 (v2)",
                "requestTimeoutMs": 15000,
                "maxLineBytes": 524288,
                "defaultDeviceMode": "cpu",
                "defaultPrecisionMode": "fp32",
                "bundledWheelsSubdir": "wheels",
                "supportedVoices": [
                    {"id": "neutral_synth", "label": "中性合成音色"},
                    {"id": "bright_synth", "label": "明亮合成音色"},
                ],
                "defaultVoice": "neutral_synth",
                "features": {"supportsWarmup": True, "supportsStreamingSynthesis": True},
                "actions": [{"actionId": "read_aloud", "appliesTo": "completed_assistant_message"}],
                "runtimeDeps": ["alt-tts-engine==0.1.0"],
            },
        },
    ]


def _write_v2_templates(repo_root: Path) -> None:
    templates = {
        "provider-decision-v2-example": (
            _base_manifest("provider-decision-v2-example", "Decision v2 提供方模板", "0.1.0", "decision.route"),
            "decision-plugin.json",
            {
                "schemaVersion": 2,
                "role": "decision.route",
                "capability": "decision.route",
                "providerEntry": "my_decision_provider.worker",
                "modelSlug": "my-decision-v2",
                "modelRepo": "builtin/my-decision",
                "displayModelName": "My Decision Provider v2",
                "bundledWheelsSubdir": "wheels",
                "features": {"supportsWarmup": True, "supportsEvaluate": True},
                "runtimeDeps": [],
            },
        ),
        "provider-asr-v2-example": (
            _base_manifest("provider-asr-v2-example", "ASR v2 提供方模板", "0.1.0", "speech.recognize"),
            "speech-plugin.json",
            {
                "schemaVersion": 2,
                "role": "speech.recognize",
                "capability": "speech.recognize",
                "providerEntry": "my_asr_provider.worker",
                "modelSlug": "my-asr-v2",
                "modelRepo": "builtin/my-asr",
                "displayModelName": "My ASR Provider v2",
                "bundledWheelsSubdir": "wheels",
                "features": {"supportsWarmup": True},
                "runtimeDeps": [],
            },
        ),
        "provider-tts-v2-example": (
            _base_manifest("provider-tts-v2-example", "TTS v2 提供方模板", "0.1.0", "speech.synthesize"),
            "speech-plugin.json",
            {
                "schemaVersion": 2,
                "role": "speech.synthesize",
                "capability": "speech.synthesize",
                "providerEntry": "my_tts_provider.worker",
                "modelSlug": "my-tts-v2",
                "modelRepo": "builtin/my-tts",
                "displayModelName": "My TTS Provider v2",
                "bundledWheelsSubdir": "wheels",
                "features": {"supportsWarmup": True, "supportsStreamingSynthesis": True},
                "actions": [{"actionId": "read_aloud", "appliesTo": "completed_assistant_message"}],
                "runtimeDeps": [],
            },
        ),
    }
    for name, (manifest, desc_file, descriptor) in templates.items():
        tdir = repo_root / "templates" / name
        tdir.mkdir(parents=True, exist_ok=True)
        _write_json(tdir / "uharness-extension.json", manifest)
        _write_json(tdir / desc_file, descriptor)
        (tdir / "README.md").write_text(
            f"# {name}\n\nUHarness v2 自治能力提供方模板（零散落脚本，代码以独立 wheel 位于 `wheels/`）。\n",
            encoding="utf-8",
            newline="\n",
        )


def build_all_v2(repo_root: Path, *, index_version: int = 12, valid_days: int = 365, base_url: str = DEFAULT_BASE_URL) -> tuple[Path, Path]:
    v2_root = repo_root / "plugins-v2"
    pkg_root = repo_root / "provider-packages"
    dist_dir = repo_root / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    v2_entries: dict[str, dict[str, object]] = {}
    for spec in _v2_package_specs():
        target = v2_root / str(spec["dir"])
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True, exist_ok=True)
        pkg_dir_name, dist_name, pkg_ver = spec["wheel_pkg"]  # type: ignore[misc]
        build_deterministic_wheel(pkg_root / pkg_dir_name, dist_name, pkg_ver, target / "wheels")
        _write_json(target / "uharness-extension.json", spec["manifest"])  # type: ignore[arg-type]
        _write_json(target / str(spec["desc_file"]), spec["descriptor"])  # type: ignore[arg-type]
        (target / "README.md").write_text(
            f"# {spec['dir']} (v2)\n\nUHarness v2 自治能力提供方。\n",
            encoding="utf-8",
            newline="\n",
        )
        manifest, archive_path, artifact_sha = pack_extension(target, dist_dir, expected_kind="plugin")
        v2_entries[str(manifest["extensionId"])] = {
            "manifest": manifest,
            "artifactUrl": f"{base_url.rstrip('/')}/{archive_path.name}",
            "artifactSha256": artifact_sha,
        }
    _write_v2_templates(repo_root)
    # 先重建严格 v1 兼容索引 index.json（只包含 plugins/ 下的 v1 包）
    v1_index_path = build_repository(repo_root, index_version=index_version, valid_days=valid_days, base_url=base_url)
    v1_payload = json.loads(v1_index_path.read_text(encoding="utf-8"))
    merged: list[dict[str, object]] = []
    for entry in v1_payload["extensions"]:
        eid = str(entry["manifest"]["extensionId"])
        merged.append(v2_entries.pop(eid, entry))
    for eid in sorted(v2_entries):
        merged.append(v2_entries[eid])
    expires_at = (datetime.now(timezone.utc) + timedelta(days=valid_days)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    v2_index_path = repo_root / "index-v2.json"
    _write_json(
        v2_index_path,
        {
            "indexVersion": index_version,
            "capabilitySchemaVersion": 2,
            "expiresAt": expires_at,
            "extensions": merged,
        },
    )
    return v1_index_path, v2_index_path


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    v1_path, v2_path = build_all_v2(root)
    print(f"已构建 v1 兼容索引：{v1_path}")
    print(f"已构建 v2 能力接缝索引：{v2_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
