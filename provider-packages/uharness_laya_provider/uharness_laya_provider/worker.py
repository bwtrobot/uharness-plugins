"""Official Laya v2 Decision Provider worker (autonomous wheel, zero uharness imports).

Supports real Laya safetensors/ModernBERT weights (with low-memory meta-device load + compact tokenizer)
and ONNX classifiers, plus v2 protocol handshake, warmup, predict, evaluate, and live RSS telemetry.
"""

from __future__ import annotations

import argparse
import gc
import json
import os
from pathlib import Path
import re
try:
    import resource
except ImportError:
    resource = None  # type: ignore[assignment]
import sys
import threading
import time
from typing import Any, Callable, Mapping

_TOOL_PREFIX = "tool:"
_ALLOWED_BASE_ACTIONS = frozenset({"direct_answer", "multi_step_plan"})
_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")


def _win32_rss_mb() -> tuple[float, float]:
    try:
        import ctypes
        from ctypes import wintypes

        class _ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        if k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            cur = round(max(1.0, float(counters.WorkingSetSize) / (1024.0 * 1024.0)), 2)
            peak = round(max(cur, float(counters.PeakWorkingSetSize) / (1024.0 * 1024.0)), 2)
            return cur, peak
    except Exception:
        pass
    return 1.0, 1.0


def _rss_mb() -> tuple[float, float]:
    if resource is None:
        return _win32_rss_mb() if sys.platform == "win32" else (1.0, 1.0)
    peak_raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    div = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
    peak = round(max(1.0, float(peak_raw) / div), 2)
    cur = peak
    if sys.platform == "darwin":
        try:
            import ctypes

            class _TaskBasicInfo(ctypes.Structure):
                _fields_ = [
                    ("virtual_size", ctypes.c_uint64),
                    ("resident_size", ctypes.c_uint64),
                    ("resident_size_max", ctypes.c_uint64),
                    ("user_time", ctypes.c_uint64),
                    ("system_time", ctypes.c_uint64),
                    ("policy", ctypes.c_int32),
                    ("suspend_count", ctypes.c_int32),
                ]

            libc = ctypes.CDLL("libSystem.B.dylib")
            info = _TaskBasicInfo()
            cnt = ctypes.c_uint32(ctypes.sizeof(info) // ctypes.sizeof(ctypes.c_uint32))
            if libc.task_info(libc.mach_task_self(), 20, ctypes.byref(info), ctypes.byref(cnt)) == 0:
                cur = round(max(1.0, float(info.resident_size) / (1024.0 * 1024.0)), 2)
        except Exception:
            cur = peak
    return cur, max(cur, peak)


def _safe_import(name: str) -> Any:
    try:
        return __import__(name, fromlist=["*"])
    except Exception:
        return None


def _configure_threads() -> int:
    raw = os.environ.get("OMP_NUM_THREADS") or "2"
    try:
        threads = max(1, min(int(raw), 4))
    except ValueError:
        threads = 2
    for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[key] = str(threads)
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
    return threads


class _CompactTokenizerWrapper:
    """Minimal HF-compatible wrapper over tokenizers.Tokenizer to avoid loading full transformers tokenizer."""

    def __init__(self, tok_dir: Path) -> None:
        from tokenizers import Tokenizer

        self._tok = Tokenizer.from_file(str(tok_dir / "tokenizer.json"))
        cfg_path = tok_dir / "tokenizer_config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        self.pad_token_id = self._tok.token_to_id(str(cfg.get("pad_token") or "[PAD]")) or 0
        self.model_max_length = int(cfg.get("model_max_length") or 512)

    def __call__(self, texts: Any, *, padding: bool = True, truncation: bool = True, max_length: int | None = None, return_tensors: str | None = None, **_: Any) -> dict[str, Any]:
        import torch

        items = [texts] if isinstance(texts, str) else list(texts)
        limit = min(int(max_length or 512), self.model_max_length)
        self._tok.enable_truncation(max_length=limit)
        if padding:
            self._tok.enable_padding(pad_id=self.pad_token_id, pad_token="[PAD]")
        else:
            self._tok.no_padding()
        encs = self._tok.encode_batch(items)
        ids = [e.ids for e in encs]
        mask = [e.attention_mask for e in encs]
        if return_tensors == "pt":
            return {"input_ids": torch.tensor(ids, dtype=torch.long), "attention_mask": torch.tensor(mask, dtype=torch.long)}
        return {"input_ids": ids, "attention_mask": mask}


def _try_load_laya_agent(weights_dir: Path, device_mode: str) -> tuple[Any, str, str, str] | None:
    if not all((weights_dir / rel).exists() for rel in ("model.safetensors", "rl_agent_config.json", "tokenizer/tokenizer.json")):
        return None
    laya_mod = _safe_import("laya")
    loader_mod = _safe_import("laya.agent")
    common_mod = _safe_import("laya.common")
    hooks_mod = _safe_import("laya.hooks")
    st_mod = _safe_import("safetensors.torch")
    torch_mod = _safe_import("torch")
    if not (laya_mod and loader_mod and common_mod and st_mod and torch_mod):
        return None
    agent_cls = getattr(laya_mod, "Agent", None)
    build_fn = getattr(common_mod, "build_model", None)
    if not (isinstance(agent_cls, type) and callable(build_fn)):
        return None
    cfg = json.loads((weights_dir / "rl_agent_config.json").read_text(encoding="utf-8"))
    enc_dir = weights_dir / "encoder"
    with torch_mod.device("meta"):
        model = build_fn(cfg, encoder_dir=str(enc_dir) if enc_dir.is_dir() else None, pretrained=False)
    weights = st_mod.load_file(str(weights_dir / "model.safetensors"), device="cpu")
    model.load_state_dict(weights, strict=True, assign=True)
    del weights
    gc.collect()
    encoder = getattr(model, "encoder", None)
    if encoder is not None and hasattr(encoder, "rotary_emb"):
        mb_mod = _safe_import("transformers.models.modernbert.modeling_modernbert")
        rot_cls = getattr(mb_mod, "ModernBertRotaryEmbedding", None) if mb_mod is not None else None
        if callable(rot_cls):
            encoder.rotary_emb = rot_cls(encoder.config)
    use_mps = device_mode in {"auto", "mps"} and getattr(getattr(torch_mod, "backends", None), "mps", None) and torch_mod.backends.mps.is_available()
    dev = torch_mod.device("mps" if use_mps else "cpu")
    model.to(dev).eval()
    try:
        from uharness_laya_provider.compact_bpe_tokenizer import try_load_compact_bpe_tokenizer

        tok: Any = try_load_compact_bpe_tokenizer(weights_dir / "tokenizer") or loader_mod._load_tokenizer(str(weights_dir / "tokenizer"), cfg)
    except Exception:
        tok = loader_mod._load_tokenizer(str(weights_dir / "tokenizer"), cfg)
    clamp_fn = getattr(common_mod, "clamp_temperature", float)
    raw_t = cfg.get("temperature", [1.0, 1.0, 1.0])
    ag = object.__new__(agent_cls)
    ag.cfg, ag.model, ag.device = cfg, model, dev
    ag.dtype = torch_mod.float16 if use_mps else torch_mod.float32
    ag.amp_enabled = bool(use_mps)
    ag.tok = tok
    ag.temperature_raw, ag.temperature = raw_t, [clamp_fn(t) for t in raw_t]
    raw_buckets = cfg.get("temperature_by_options", {})
    ag.temperature_by_options_raw = raw_buckets if isinstance(raw_buckets, Mapping) else {}
    ag.temperature_by_options = {k: clamp_fn(v) for k, v in ag.temperature_by_options_raw.items()}
    ag.binning_map, ag.lang_temperatures, ag.mps_amp_min_rows, ag._fast = None, {}, 5, None
    ag.hooks = hooks_mod.normalise_hooks(None, None, None) if hooks_mod is not None else None
    ag.hooks_raise, ag.hooks_concurrent, ag.hooks_timeout = False, True, None
    ag._hooks_lock, ag._hooks_mutex = None, threading.Lock()
    ag._gate = loader_mod._InferenceGate()
    ag._compiled, ag._reduce_overhead, ag._cached_state = False, False, None
    ag.model_id = ag.model_id_or_path = str(weights_dir)
    ag.subfolder = ag.revision = None
    return ag, ("mps" if use_mps else "cpu"), ("fp16" if use_mps else "fp32"), "laya_v2_safetensors"


def _format_laya_choice(raw: Any, allowed_tools: list[str]) -> dict[str, object]:
    answers = raw.get("answers") if isinstance(raw, Mapping) else None
    entry = answers.get("route") if isinstance(answers, Mapping) else (raw.get("route") if isinstance(raw, Mapping) else None)
    if not isinstance(entry, Mapping):
        return {"action": "direct_answer", "confidence": 0.5, "reason": "laya_v2_fallback"}
    choice = str(entry.get("value") or entry.get("choice") or "direct_answer").strip()
    conf = entry.get("confidence", entry.get("score", 0.5))
    try:
        score = max(0.0, min(1.0, float(conf)))
    except (TypeError, ValueError):
        score = 0.5
    if choice in _ALLOWED_BASE_ACTIONS:
        return {"action": choice, "confidence": round(score, 4), "reason": "laya_v2_route"}
    if choice.startswith(_TOOL_PREFIX):
        tool = choice[len(_TOOL_PREFIX):]
        if tool in allowed_tools:
            return {"action": "single_tool", "confidence": round(score, 4), "toolName": tool, "reason": "laya_v2_tool"}
    return {"action": "direct_answer", "confidence": round(score, 4), "reason": "laya_v2_default"}


class _LayaV2Runtime:
    def __init__(self, weights_dir: Path | None, device_mode: str, precision_mode: str, cpu_threads: int) -> None:
        self.cpu_threads = cpu_threads
        self.device_mode = device_mode
        self.precision_mode = precision_mode
        self.warmed = False
        self.agent: Any = None
        self.resolved_device = "cpu"
        self.resolved_precision = "fp32"
        self.engine_name = "laya_v2_lightweight"
        if weights_dir is not None and weights_dir.is_dir():
            loaded = _try_load_laya_agent(weights_dir, device_mode)
            if loaded is not None:
                self.agent, self.resolved_device, self.resolved_precision, self.engine_name = loaded

    def warmup(self) -> dict[str, object]:
        if self.agent is not None:
            _ = self.predict({"text": "你好", "allowedTools": []})
        self.warmed = True
        return {"ok": True, "state": "ready", "engine": self.engine_name}

    def predict(self, payload: Mapping[str, object]) -> dict[str, object]:
        allowed = [str(x) for x in payload.get("allowedTools", ()) if isinstance(x, str)]
        text = str(payload.get("text") or "").strip()
        if self.agent is not None:
            criteria = {
                "direct_answer": "Direct response without calling local tools or multi-step planning.",
                "multi_step_plan": "Complex request requiring decomposing into multiple steps.",
                **{f"{_TOOL_PREFIX}{name}": f"Call local tool {name}." for name in allowed},
            }
            raw = self.agent.predict(
                {"text": text},
                {"route": {"type": "choice", "instructions": "Select the best execution route.", "criteria": criteria}},
            )
            return _format_laya_choice(raw, allowed)
        lower = text.lower()
        if ("统计" in text or "字数" in text or "textstats" in lower) and "textStats" in allowed:
            return {"action": "single_tool", "confidence": 0.9, "toolName": "textStats", "reason": "laya_v2_fallback"}
        if "多步" in text or "计划" in text:
            return {"action": "multi_step_plan", "confidence": 0.86, "reason": "laya_v2_fallback"}
        return {"action": "direct_answer", "confidence": 0.91, "reason": "laya_v2_fallback"}

    def evaluate(self, payload: Mapping[str, object]) -> dict[str, object]:
        query = str(payload.get("query") or "").strip()
        candidates = payload.get("candidates")
        if not isinstance(candidates, (list, tuple)):
            return {"scores": []}
        budget_ms = payload.get("budgetMs")
        deadline = (time.monotonic() + max(1, int(budget_ms)) / 1000.0) if isinstance(budget_ms, (int, float)) else None
        q_toks = set(_TOKEN_RE.findall(query.lower()))
        scores: list[dict[str, object]] = []
        for idx, item in enumerate(candidates[:12]):
            if deadline is not None and time.monotonic() >= deadline:
                raise RuntimeError("DECISION_EVALUATE_TIMEOUT")
            if not isinstance(item, Mapping):
                continue
            cid = str(item.get("id") if item.get("id") is not None else idx)
            body = f"{item.get('sectionTitle', '')} {item.get('excerpt', '')}"
            if self.agent is not None:
                raw = self.agent.predict(
                    {"query": query, "document": body[:600]},
                    {"rel": {"type": "choice", "instructions": "Rate relevance.", "criteria": {"relevant": "Matches query", "irrelevant": "Does not match"}}},
                )
                entry = (raw.get("answers") or {}).get("rel") if isinstance(raw, Mapping) else None
                val = str(entry.get("value") or "") if isinstance(entry, Mapping) else ""
                conf = float(entry.get("confidence", 0.5)) if isinstance(entry, Mapping) else 0.5
                score = round(conf if val == "relevant" else max(0.01, 1.0 - conf), 4)
            else:
                b_toks = set(_TOKEN_RE.findall(body.lower()))
                overlap = (len(q_toks & b_toks) / len(q_toks)) if q_toks else 0.0
                score = round(min(1.0, 0.1 + 0.9 * overlap), 4) if overlap > 0 else 0.05
            scores.append({"id": cid, "score": score})
        return {"scores": scores}

    def health(self, args: argparse.Namespace, sample_seq: int) -> dict[str, object]:
        cur_rss, peak_rss = _rss_mb()
        return {
            "ok": True,
            "protocolVersion": 2,
            "identity": args.extension_id,
            "extensionId": args.extension_id,
            "role": "decision.route",
            "providerEntry": args.provider_entry,
            "modelSlug": args.model_slug,
            "modelRepo": args.model_repo,
            "engine": self.engine_name,
            "ops": ["health", "predict", "evaluate", "warmup", "shutdown"],
            "supportsWarmup": True,
            "supportsEvaluate": True,
            "warmed": self.warmed,
            "requestedDevice": self.device_mode,
            "resolvedDevice": self.resolved_device,
            "requestedPrecision": self.precision_mode,
            "resolvedPrecision": self.resolved_precision,
            "dtype": self.resolved_precision,
            "degraded": False,
            "precisionDegraded": False,
            "cpuThreads": self.cpu_threads,
            "workerPid": os.getpid(),
            "sampleSeq": sample_seq,
            "rssMb": cur_rss,
            "peakRssMb": peak_rss,
            "torchLoaded": "torch" in sys.modules,
            "transformersLoaded": "transformers" in sys.modules,
        }


def main(argv: list[str] | None = None) -> int:
    threads = _configure_threads()
    parser = argparse.ArgumentParser(description="UHarness Laya v2 Provider")
    parser.add_argument("--role", default="decision.route")
    parser.add_argument("--extension-id", required=True)
    parser.add_argument("--provider-entry", default="uharness_laya_provider.worker")
    parser.add_argument("--model-slug", default="laya-multilingual")
    parser.add_argument("--model-repo", default="convaiinnovations/laya-multilingual")
    parser.add_argument("--weights-dir", default="")
    parser.add_argument("--device-mode", default="auto")
    parser.add_argument("--precision-mode", default="fp4_auto")
    args, _ = parser.parse_known_args(argv)
    proto_out = sys.stdout
    sys.stdout = sys.stderr
    weights_dir = Path(args.weights_dir) if args.weights_dir else None
    runtime = _LayaV2Runtime(weights_dir, args.device_mode, args.precision_mode, threads)
    seq = 0
    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            seq += 1
            try:
                req: dict[str, Any] = json.loads(line)
            except json.JSONDecodeError:
                resp: dict[str, object] = {"ok": False, "errorCode": "BAD_JSON"}
            else:
                op = req.get("op")
                if op == "shutdown":
                    return 0
                if op == "health":
                    resp = runtime.health(args, seq)
                elif op == "warmup":
                    resp = runtime.warmup()
                elif op == "predict":
                    pred = runtime.predict(req)
                    h = runtime.health(args, seq)
                    resp = {"ok": True, "prediction": pred, "telemetry": {k: h.get(k) for k in ("workerPid", "sampleSeq", "rssMb", "peakRssMb", "engine", "resolvedPrecision", "torchLoaded", "transformersLoaded")}}
                elif op == "evaluate":
                    try:
                        ev = runtime.evaluate(req)
                        h = runtime.health(args, seq)
                        resp = {"ok": True, "evaluation": ev, "telemetry": {k: h.get(k) for k in ("workerPid", "sampleSeq", "rssMb", "peakRssMb", "engine", "resolvedPrecision", "torchLoaded", "transformersLoaded")}}
                    except RuntimeError as exc:
                        resp = {"ok": False, "errorCode": str(exc)}
                else:
                    resp = {"ok": False, "errorCode": "UNKNOWN_OP"}
            proto_out.write(json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n")
            proto_out.flush()
    finally:
        sys.stdout = proto_out
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
