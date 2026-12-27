"""重算四类扩展（plugins / tools / mcps / skills）的 payload SHA-256、校验清单、打包 dist/*.zip 并生成 uHarness 兼容 index.json。"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
import zipfile

DEFAULT_BASE_URL = "https://raw.githubusercontent.com/bwtrobot/uharness-plugins/main/dist"
CHUNK_BYTES = 1024 * 1024

KIND_DIRECTORIES: dict[str, str] = {
    "plugins": "plugin",
    "tools": "tool",
    "mcps": "mcp",
    "skills": "skill",
}
ALLOWED_MANIFEST_FIELDS = frozenset(
    {
        "extensionId",
        "extensionKind",
        "displayName",
        "version",
        "hostApiVersion",
        "trustTier",
        "executionMode",
        "permissions",
        "capabilities",
        "capabilitySchemas",
        "skills",
        "mcpServers",
        "dependencies",
        "secretHeaders",
        "commands",
        "companionPages",
        "integrity",
        "signature",
    }
)
ALLOWED_EXECUTION_MODES = frozenset({"none_data_only", "in_process_pure", "sandboxed_subprocess", "remote_mcp", "remote_speech"})
ALLOWED_REMOTE_SPEECH_PROTOCOLS = frozenset({"bailian_qwen_asr_realtime_v1", "bailian_qwen_tts_realtime_v1", "funasr_ws_v1"})
ALLOWED_MCP_TRANSPORTS = frozenset({"stdio", "sse", "streamable_http"})
FORBIDDEN_SUFFIXES = frozenset(
    {".py", ".pyc", ".pyo", ".sh", ".bash", ".zsh", ".so", ".dylib", ".dll", ".exe", ".bat", ".cmd", ".ps1"}
)
ALLOWED_ML_RUNTIME_PACKAGES = frozenset(
    {
        "laya", "torch", "transformers", "safetensors", "onnxruntime", "onnxruntime-silicon",
        "onnx", "onnx-ir", "tokenizers", "numpy", "mlx", "audio8", "torchaudio", "soundfile",
        "scipy", "librosa", "sentencepiece", "einops", "accelerate", "huggingface-hub",
        "modelscope", "vegaml", "cryptography", "protobuf",
    }
)
ALLOWED_RUNTIME_PACKAGES = ALLOWED_ML_RUNTIME_PACKAGES
ALLOWED_TOOL_MCP_RUNTIME_PACKAGES = frozenset(
    {
        "mcp", "anyio", "pydantic", "pydantic-core", "httpx", "httpx-sse", "sse-starlette",
        "starlette", "uvicorn", "typing-extensions", "annotated-types", "sniffio", "idna",
        "certifi", "h11", "httpcore",
    }
)
_SAFE_ENTRYPOINT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_FORBIDDEN_STDLIB = frozenset(
    {
        "builtins", "code", "codeop", "ctypes", "ensurepip", "ftplib", "http", "imaplib",
        "importlib", "multiprocessing", "os", "pdb", "pip", "poplib", "pty", "runpy",
        "shutil", "site", "smtplib", "socket", "socketserver", "subprocess", "sys",
        "telnetlib", "tempfile", "urllib", "venv", "webbrowser", "xmlrpc",
    }
)
_PEP508_WHITELIST_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]{0,63})"
    r"(?P<spec>(?:(?:==|!=|>=|<=|>|<|~=|===)[A-Za-z0-9.*_+!-]+)(?:,(?:==|!=|>=|<=|>|<|~=|===)[A-Za-z0-9.*_+!-]+)*)?$"
)
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")


def validate_manifest(manifest: dict[str, object], *, expected_kind: str | None = None) -> None:
    """按 uHarness ExtensionManifest 契约校验 plugin / tool / mcp / skill 四类清单。"""
    unknown = set(manifest) - ALLOWED_MANIFEST_FIELDS
    if unknown:
        raise ValueError(f"清单包含不支持字段: {sorted(unknown)}")
    _validate_secret_headers_and_commands(manifest)
    _validate_companion_pages(manifest)
    ext_id = manifest.get("extensionId")
    ext_kind = manifest.get("extensionKind")
    version = manifest.get("version")
    exec_mode = manifest.get("executionMode")
    if not isinstance(ext_id, str) or not _ID_RE.fullmatch(ext_id):
        raise ValueError(f"extensionId 格式无效: {ext_id!r}")
    if expected_kind is not None and ext_kind != expected_kind:
        raise ValueError(f"{ext_id}: extensionKind={ext_kind!r} 与目录分类 {expected_kind!r} 不一致")
    if not isinstance(version, str) or not _SEMVER_RE.fullmatch(version):
        raise ValueError(f"{ext_id}: version 必须是 SemVer: {version!r}")
    if exec_mode not in ALLOWED_EXECUTION_MODES:
        raise ValueError(f"{ext_id}: 不支持的 executionMode: {exec_mode!r}")

    capabilities = manifest.get("capabilities", [])
    schemas = manifest.get("capabilitySchemas", {})
    skills = manifest.get("skills", [])
    mcp_servers = manifest.get("mcpServers", [])
    if not isinstance(capabilities, list) or not isinstance(schemas, dict) or not isinstance(skills, list) or not isinstance(mcp_servers, list):
        raise ValueError(f"{ext_id}: capabilities/capabilitySchemas/skills/mcpServers 类型无效")

    if ext_kind == "skill":
        if not skills:
            raise ValueError(f"{ext_id}: skill 必须声明非空 skills")
        if exec_mode != "none_data_only":
            raise ValueError(f"{ext_id}: 纯数据 skill 必须使用 executionMode='none_data_only'")
    elif ext_kind == "tool":
        if not capabilities:
            raise ValueError(f"{ext_id}: tool 必须声明非空 capabilities")
        for cap in capabilities:
            schema = schemas.get(cap)
            if not isinstance(schema, dict) or schema.get("type") != "object":
                raise ValueError(f"{ext_id}: tool 能力 {cap!r} 必须提供根为 type='object' 的 capabilitySchemas")
    elif ext_kind == "mcp":
        _validate_mcp_manifest(ext_id, str(exec_mode), capabilities, schemas, mcp_servers)


_RESERVED_COMMANDS = frozenset({"help", "doctor", "compact", "learn", "foxglove"})
_REGISTERED_SPA_COMPANION_PATHS = frozenset({"/companion/foxglove", "/?view=robotics"})
_COMPANION_PAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_COMPANION_PAGE_FIELDS = frozenset({"pageId", "title", "url", "description"})


def _validate_secret_headers_and_commands(manifest: dict[str, object]) -> None:
    ext_id = manifest.get("extensionId")
    sec_headers = manifest.get("secretHeaders")
    if sec_headers is not None:
        exec_mode = manifest.get("executionMode")
        ext_kind = manifest.get("extensionKind")
        allowed_sec = exec_mode in {"remote_mcp", "remote_speech"} or (
            ext_kind == "tool" and exec_mode == "sandboxed_subprocess"
        )
        if not allowed_sec:
            raise ValueError(f"{ext_id}: secretHeaders 仅限 remote_mcp、remote_speech 或 sandboxed_subprocess tool")
        if not isinstance(sec_headers, list) or len(sec_headers) > 8:
            raise ValueError(f"{ext_id}: secretHeaders 最多 8 项")
    cmds = manifest.get("commands")
    if cmds is not None:
        if not isinstance(cmds, list) or len(cmds) > 8:
            raise ValueError(f"{ext_id}: commands 最多 8 项")
        for c in cmds:
            if not isinstance(c, dict) or not isinstance(c.get("name"), str) or c["name"] in _RESERVED_COMMANDS:
                raise ValueError(f"{ext_id}: 非法或冲突 commands 条目: {c!r}")


def _validate_companion_pages(manifest: dict[str, object]) -> None:
    if "companionPages" not in manifest:
        return
    ext_id = manifest.get("extensionId")
    pages = manifest.get("companionPages")
    if not isinstance(pages, list) or len(pages) > 8:
        raise ValueError(f"{ext_id}: companionPages 必须是最多 8 项的对象数组")
    seen_ids: set[str] = set()
    for item in pages:
        if not isinstance(item, dict) or (set(item) - _COMPANION_PAGE_FIELDS):
            raise ValueError(f"{ext_id}: companionPages 条目字段非法: {item!r}")
        pid = item.get("pageId")
        title = item.get("title")
        url = item.get("url")
        desc = item.get("description", "")
        if not isinstance(pid, str) or not _COMPANION_PAGE_ID_RE.fullmatch(pid) or pid in seen_ids:
            raise ValueError(f"{ext_id}: companionPages.pageId 无效或重复: {pid!r}")
        seen_ids.add(pid)
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 80:
            raise ValueError(f"{ext_id}: companionPages.title 必须为 1-80 字符")
        if not isinstance(desc, str) or len(desc.strip()) > 200:
            raise ValueError(f"{ext_id}: companionPages.description 超出长度上限")
        if not isinstance(url, str) or not url.strip() or len(url.strip()) > 512 or "\\" in url or any(ch.isspace() for ch in url.strip()):
            raise ValueError(f"{ext_id}: companionPages.url 格式非法: {url!r}")
        cleaned_url = url.strip()
        if cleaned_url.startswith("/"):
            if cleaned_url not in _REGISTERED_SPA_COMPANION_PATHS:
                raise ValueError(f"{ext_id}: companionPages 未注册的站内路径: {cleaned_url!r}")
        else:
            parsed = urlsplit(cleaned_url)
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.password is not None or "*" in parsed.netloc:
                raise ValueError(f"{ext_id}: companionPages 外部地址非法: {cleaned_url!r}")


def _validate_mcp_manifest(
    ext_id: str,
    exec_mode: str,
    capabilities: list[object],
    schemas: dict[str, object],
    mcp_servers: list[object],
) -> None:
    if not mcp_servers:
        raise ValueError(f"{ext_id}: mcp 必须声明非空 mcpServers")
    server_ids: set[str] = set()
    transports: set[str] = set()
    for srv in mcp_servers:
        if not isinstance(srv, dict):
            raise ValueError(f"{ext_id}: mcpServers 条目必须是对象")
        sid = srv.get("serverId")
        transport = srv.get("transport")
        if not isinstance(sid, str) or not _ID_RE.fullmatch(sid) or sid in server_ids:
            raise ValueError(f"{ext_id}: mcpServers.serverId 无效或重复: {sid!r}")
        if transport not in ALLOWED_MCP_TRANSPORTS:
            raise ValueError(f"{ext_id}: 不支持的 MCP transport: {transport!r}")
        server_ids.add(sid)
        transports.add(str(transport))
        if transport == "stdio":
            if not isinstance(srv.get("command"), str) or not str(srv.get("command")).strip():
                raise ValueError(f"{ext_id}: stdio MCP 必须声明 command")
        else:
            url = srv.get("url")
            if not isinstance(url, str) or not url.startswith("https://"):
                raise ValueError(f"{ext_id}: 远端 MCP 必须使用 HTTPS URL")
            parsed = urlsplit(url)
            if parsed.username is not None or parsed.password is not None:
                raise ValueError(f"{ext_id}: 远端 MCP URL 禁止 userinfo")
    if "stdio" in transports and exec_mode != "sandboxed_subprocess":
        raise ValueError(f"{ext_id}: stdio MCP 必须使用 executionMode='sandboxed_subprocess'")
    if transports <= {"sse", "streamable_http"} and exec_mode != "remote_mcp":
        raise ValueError(f"{ext_id}: 远端 MCP 必须使用 executionMode='remote_mcp'")
    for cap in capabilities:
        if not isinstance(cap, str) or not any(cap.startswith(f"mcp.{sid}.") and cap.removeprefix(f"mcp.{sid}.").strip() for sid in server_ids):
            raise ValueError(f"{ext_id}: MCP 能力名必须匹配 mcp.<serverId>.<toolName>: {cap!r}")
        schema = schemas.get(cap)
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ValueError(f"{ext_id}: MCP 能力 {cap!r} 必须提供根为 type='object' 的 capabilitySchemas")


def compute_payload_sha256(extension_dir: Path) -> str:
    """按与 uHarness ExtensionStore._payload_sha256 完全一致的 1 MiB 流式口径计算载荷摘要。"""
    digest = hashlib.sha256()
    rel_paths: list[Path] = []
    for current_root, directory_names, file_names in os.walk(extension_dir, followlinks=False):
        current = Path(current_root)
        for directory_name in directory_names:
            if (current / directory_name).is_symlink():
                raise ValueError(f"禁止符号链接目录: {current / directory_name}")
        for file_name in file_names:
            if file_name == "uharness-extension.json":
                continue
            path = current / file_name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"只能包含普通文件: {path}")
            rel = path.relative_to(extension_dir)
            suffix = path.suffix.lower()
            if suffix in FORBIDDEN_SUFFIXES:
                raise ValueError(f"禁止携带可执行脚本或原生库: {rel.as_posix()}")
            if suffix == ".whl" and (len(rel.parts) < 2 or rel.parts[0] != "wheels"):
                raise ValueError(f".whl 仅允许位于 wheels/ 子目录: {rel.as_posix()}")
            rel_paths.append(rel)
    # 与 uHarness stream_payload_sha256 一致：按 as_posix() 字典序，避免 Windows Path 大小写不敏感排序分叉。
    for relative_path in sorted(rel_paths, key=lambda item: item.as_posix()):
        digest.update(relative_path.as_posix().encode("utf-8"))
        digest.update(b"\0")
        with (extension_dir / relative_path).open("rb") as handle:
            while chunk := handle.read(CHUNK_BYTES):
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


def _validate_v2_provider_fields(ext_id: str, raw: dict[str, object], is_speech: bool) -> None:
    schema_ver = raw.get("schemaVersion")
    if schema_ver not in {None, 1, "1", 2, "2"}:
        raise ValueError(f"{ext_id}: 不支持的 schemaVersion: {schema_ver!r}")
    if schema_ver in {2, "2"}:
        ep = str(raw.get("providerEntry") or "")
        if not _SAFE_ENTRYPOINT_RE.fullmatch(ep) or ep.split(".")[0].lower() in (_FORBIDDEN_STDLIB | {"uharness"}):
            raise ValueError(f"{ext_id}: v2 providerEntry 非法: {ep!r}")
        actions = raw.get("actions")
        if actions is not None:
            if not isinstance(actions, list):
                raise ValueError(f"{ext_id}: actions 必须是数组")
            for act in actions:
                if not isinstance(act, dict) or act.get("actionId") != "read_aloud" or not is_speech:
                    raise ValueError(f"{ext_id}: 非法声明式动作: {act!r}")


def _validate_plugin_descriptors(extension_dir: Path, manifest: dict[str, object]) -> None:
    ext_id = str(manifest.get("extensionId") or "")
    caps = set(manifest.get("capabilities") or ())
    desc_files = [extension_dir / name for name in ("decision-plugin.json", "laya-plugin.json", "speech-plugin.json") if (extension_dir / name).is_file()]
    if not desc_files:
        return
    if len(desc_files) > 1:
        raise ValueError(f"{ext_id}: 不允许同时包含多个决策/语音插件描述符")
    raw = json.loads(desc_files[0].read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{ext_id}: 描述符必须是 JSON 对象")
    is_speech = desc_files[0].name == "speech-plugin.json"
    _validate_v2_provider_fields(ext_id, raw, is_speech)
    slug = raw.get("modelSlug")
    if not isinstance(slug, str) or ".." in slug or not _ID_RE.fullmatch(slug):
        raise ValueError(f"{ext_id}: modelSlug 格式无效: {slug!r}")
    if is_speech:
        role = str(raw.get("role") or "").strip().lower()
        role_short = "asr" if role in {"asr", "speech.recognize"} else ("tts" if role in {"tts", "speech.synthesize"} else "")
        expected_cap = "speech.recognize" if role_short == "asr" else ("speech.synthesize" if role_short == "tts" else "")
        if not expected_cap or expected_cap not in caps or any(c.startswith("decision.") for c in caps):
            raise ValueError(f"{ext_id}: speech-plugin.json role={role!r} 与 capabilities={sorted(caps)} 不匹配")
        if raw.get("adapter") == "speech_remote_ws":
            if manifest.get("executionMode") != "remote_speech":
                raise ValueError(f"{ext_id}: speech_remote_ws 必须声明 executionMode='remote_speech'")
            if raw.get("protocol") not in ALLOWED_REMOTE_SPEECH_PROTOCOLS:
                raise ValueError(f"{ext_id}: 不支持的远端语音协议: {raw.get('protocol')!r}")
            if raw.get("runtimeDeps"):
                raise ValueError(f"{ext_id}: remote_speech 插件不得声明 runtimeDeps")
            return
    elif "decision.route" not in caps or any(c.startswith("speech.") for c in caps):
        raise ValueError(f"{ext_id}: 决策插件必须声明 decision.route 且禁止混入 speech.*")
    deps = raw.get("runtimeDeps") or []
    _validate_runtime_deps(ext_id, deps, extension_kind="plugin", wheels_dir=_resolve_wheels_dir(extension_dir, raw))


def _resolve_wheels_dir(extension_dir: Path, raw: dict[str, object]) -> Path | None:
    subdir = str(raw.get("bundledWheelsSubdir") or "wheels").strip().strip("/")
    if not subdir or ".." in subdir.split("/"):
        return None
    cand = extension_dir / subdir
    if cand.is_dir() and not cand.is_symlink() and any(p.is_file() and p.suffix.lower() == ".whl" for p in cand.iterdir()):
        return cand
    return None


def _extract_wheel_names(wheels_dir: Path) -> frozenset[str]:
    names: set[str] = set()
    for p in sorted(wheels_dir.iterdir()):
        if p.is_file() and p.suffix.lower() == ".whl":
            names.add(re.sub(r"[-_.]+", "-", p.name.split("-")[0]).lower())
    return frozenset(names)


def _validate_runtime_deps(ext_id: str, deps: object, *, extension_kind: str, wheels_dir: Path | None) -> None:
    if not isinstance(deps, list):
        raise ValueError(f"{ext_id}: runtimeDeps 必须是数组")
    wheel_names = _extract_wheel_names(wheels_dir) if wheels_dir is not None else None
    if extension_kind in {"tool", "mcp"} and wheel_names is not None and not deps:
        raise ValueError(f"{ext_id}: 携带 wheels/ 的 tool/mcp 必须声明非空 runtimeDeps")
    allowed = (
        (ALLOWED_ML_RUNTIME_PACKAGES | (wheel_names or frozenset()))
        if extension_kind == "plugin"
        else (wheel_names if wheel_names is not None else ALLOWED_TOOL_MCP_RUNTIME_PACKAGES)
    )
    for dep in deps:
        spec = str(dep).strip()
        match = _PEP508_WHITELIST_RE.fullmatch(spec) if spec and not spec.startswith("-") and "://" not in spec and "[" not in spec else None
        if match is None:
            raise ValueError(f"{ext_id}: runtimeDeps 包含非法依赖: {dep!r}")
        pkg = re.sub(r"[-_.]+", "-", match.group("name")).lower()
        if pkg not in allowed:
            raise ValueError(f"{ext_id}: runtimeDeps 包含未授权包名: {pkg}")


_ALLOWED_TOOL_CALLBACKS = frozenset(
    {
        "decision.evaluate",
        "host.resources.read",
        "host.http.request",
        "host.ws.session",
        "foxglove.image.subscribe",
        "foxglove.odom.subscribe",
        "foxglove.cmd_vel.publish",
        "foxglove.estop",
        "foxglove.navigation.goal",
        "foxglove.navigation.cancel",
    }
)


def _validate_outbound_hosts(ext_id: str, raw_hosts: object) -> list[str]:
    if raw_hosts is None:
        return []
    if not isinstance(raw_hosts, list) or len(raw_hosts) > 16:
        raise ValueError(f"{ext_id}: outboundHosts 必须是最多 16 项的数组")
    valid: list[str] = []
    for item in raw_hosts:
        if not isinstance(item, str) or not item.strip() or any(c.isspace() for c in item.strip()) or "*" in item:
            raise ValueError(f"{ext_id}: outboundHosts 条目非法: {item!r}")
        parsed = urlsplit(item.strip())
        if parsed.scheme.lower() not in {"https", "wss"} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError(f"{ext_id}: outboundHosts 仅允许无凭据 https:// 或 wss:// 精确源: {item!r}")
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ValueError(f"{ext_id}: outboundHosts 不得包含路径、查询串或片段: {item!r}")
        valid.append(item.strip())
    return valid


def _validate_tool_or_mcp_descriptor(extension_dir: Path, manifest: dict[str, object]) -> None:
    ext_id = str(manifest.get("extensionId") or "")
    kind = str(manifest.get("extensionKind") or "")
    tool_cfg = extension_dir / "tool-plugin.json"
    mcp_cfg = extension_dir / "mcp-plugin.json"
    if kind == "tool":
        if not tool_cfg.is_file() or tool_cfg.is_symlink():
            raise ValueError(f"{ext_id}: tool 扩展必须包含合法 tool-plugin.json")
        raw = json.loads(tool_cfg.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("adapter") != "tool_local_sandbox":
            raise ValueError(f"{ext_id}: tool-plugin.json adapter 必须为 tool_local_sandbox")
        ep = str(raw.get("entrypoint") or "")
        if not _SAFE_ENTRYPOINT_RE.fullmatch(ep) or ep.split(".")[0].lower() in _FORBIDDEN_STDLIB:
            raise ValueError(f"{ext_id}: tool-plugin.json entrypoint 非法: {ep!r}")
        raw_cbs = raw.get("allowedCallbacks")
        if raw_cbs is not None:
            if not isinstance(raw_cbs, list) or any(m not in _ALLOWED_TOOL_CALLBACKS for m in raw_cbs):
                raise ValueError(f"{ext_id}: tool-plugin.json allowedCallbacks 包含未授权方法: {raw_cbs!r}")
        raw_corpus = raw.get("corpusAccess")
        if raw_corpus is not None and raw_corpus not in {"none", "knowledge_only", "workspace_readonly"}:
            raise ValueError(f"{ext_id}: tool-plugin.json corpusAccess 非法: {raw_corpus!r}")
        outbound = _validate_outbound_hosts(ext_id, raw.get("outboundHosts"))
        if manifest.get("secretHeaders") and not outbound:
            raise ValueError(f"{ext_id}: 声明 secretHeaders 的沙箱 tool 必须在 tool-plugin.json 中配置非空 outboundHosts")
        _validate_runtime_deps(ext_id, raw.get("runtimeDeps") or [], extension_kind="tool", wheels_dir=_resolve_wheels_dir(extension_dir, raw))
    elif kind == "mcp" and (mcp_cfg.exists() or mcp_cfg.is_symlink()):
        if not mcp_cfg.is_file() or mcp_cfg.is_symlink():
            raise ValueError(f"{ext_id}: mcp-plugin.json 不得为软链")
        raw = json.loads(mcp_cfg.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"{ext_id}: mcp-plugin.json 必须是 JSON 对象")
        raw_mcp_corpus = raw.get("corpusAccess")
        if raw_mcp_corpus is not None and raw_mcp_corpus not in {"none", "workspace_readonly"}:
            raise ValueError(f"{ext_id}: mcp-plugin.json corpusAccess 非法: {raw_mcp_corpus!r}")
        _validate_runtime_deps(ext_id, raw.get("runtimeDeps") or [], extension_kind="mcp", wheels_dir=_resolve_wheels_dir(extension_dir, raw))


def pack_extension(extension_dir: Path, dist_dir: Path, *, expected_kind: str) -> tuple[dict[str, object], Path, str]:
    manifest_path = extension_dir / "uharness-extension.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    validate_manifest(manifest, expected_kind=expected_kind)
    if expected_kind == "plugin":
        _validate_plugin_descriptors(extension_dir, manifest)
    elif expected_kind in {"tool", "mcp"}:
        _validate_tool_or_mcp_descriptor(extension_dir, manifest)
    payload_sha256 = compute_payload_sha256(extension_dir)
    manifest["integrity"] = {"sha256": payload_sha256}
    manifest["signature"] = {"algorithm": "sha256-digest", "value": payload_sha256}
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    dist_dir.mkdir(parents=True, exist_ok=True)
    archive_name = f"{manifest['extensionId']}-{manifest['version']}.zip"
    archive_path = dist_dir / archive_name
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(manifest_path, "uharness-extension.json")
        for path in sorted(extension_dir.rglob("*")):
            if path.is_file() and path != manifest_path:
                archive.write(path, path.relative_to(extension_dir).as_posix())
    file_digest = hashlib.sha256()
    with archive_path.open("rb") as handle:
        while chunk := handle.read(CHUNK_BYTES):
            file_digest.update(chunk)
    return manifest, archive_path, file_digest.hexdigest()


def validate_templates(repo_root: Path) -> int:
    templates_dir = repo_root / "templates"
    if not templates_dir.is_dir():
        return 0
    count = 0
    for item in sorted(p for p in templates_dir.iterdir() if p.is_dir()):
        manifest_path = item / "uharness-extension.json"
        if not manifest_path.is_file():
            continue
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        validate_manifest(manifest, expected_kind=None)
        kind = manifest.get("extensionKind")
        if kind == "plugin":
            _validate_plugin_descriptors(item, manifest)
        elif kind in {"tool", "mcp"}:
            _validate_tool_or_mcp_descriptor(item, manifest)
        count += 1
    return count


def build_repository(
    repo_root: Path,
    *,
    index_version: int,
    valid_days: int,
    base_url: str,
    allow_version_downgrade: bool = False,
) -> Path:
    index_path = repo_root / "index.json"
    if index_path.is_file() and not allow_version_downgrade:
        try:
            existing_data = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing_data = {}
        existing_ver = existing_data.get("indexVersion") if isinstance(existing_data, dict) else None
        if isinstance(existing_ver, int) and index_version < existing_ver:
            raise ValueError(f"拒绝 indexVersion 单调回退: 请求 {index_version} < 现行 {existing_ver}（需显式 --allow-version-downgrade）")
    dist_dir = repo_root / "dist"
    entries: list[dict[str, object]] = []
    seen_ids: set[str] = set()
    for dir_name, expected_kind in KIND_DIRECTORIES.items():
        category_dir = repo_root / dir_name
        if not category_dir.is_dir():
            continue
        for ext_dir in sorted(p for p in category_dir.iterdir() if p.is_dir()):
            if not (ext_dir / "uharness-extension.json").is_file():
                continue
            manifest, archive_path, artifact_sha256 = pack_extension(ext_dir, dist_dir, expected_kind=expected_kind)
            ext_id = str(manifest["extensionId"])
            if ext_id in seen_ids:
                raise ValueError(f"跨分类出现重复 extensionId: {ext_id}")
            seen_ids.add(ext_id)
            entries.append(
                {
                    "manifest": manifest,
                    "artifactUrl": f"{base_url.rstrip('/')}/{archive_path.name}",
                    "artifactSha256": artifact_sha256,
                }
            )
    expires_at = (datetime.now(timezone.utc) + timedelta(days=valid_days)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    index_payload = {
        "indexVersion": index_version,
        "expiresAt": expires_at,
        "extensions": entries,
    }
    index_path = repo_root / "index.json"
    index_path.write_text(
        json.dumps(index_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return index_path


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 uharness-plugins 四类扩展（plugins/tools/mcps/skills）制品与 index.json")
    parser.add_argument("--index-version", type=int, default=1)
    parser.add_argument("--valid-days", type=int, default=365)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--allow-version-downgrade", action="store_true", help="显式允许 indexVersion 低于现行 index.json")
    parser.add_argument("--validate-templates", action="store_true", help="同步校验 templates/ 下全部示例清单")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    index_path = build_repository(
        root,
        index_version=args.index_version,
        valid_days=args.valid_days,
        base_url=args.base_url,
        allow_version_downgrade=args.allow_version_downgrade,
    )
    print(f"已生成官方插件索引（覆盖 plugins/tools/mcps/skills）：{index_path}")
    if args.validate_templates:
        checked = validate_templates(root)
        print(f"模板清单校验通过：{checked} 项")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
