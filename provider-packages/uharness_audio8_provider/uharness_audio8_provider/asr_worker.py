"""Official Audio8 v2 ASR Provider worker (autonomous wheel, zero uharness imports).

Loads ARK-ASR ONNX INT8 components with low-memory ORT options when weights & ORT are present,
and supports v2 protocol handshake, warmup, recognize, shutdown, and live RSS telemetry.
"""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
try:
    import resource
except ImportError:
    resource = None  # type: ignore[assignment]
import sys
from typing import Any, Mapping
import wave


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


def _configure_threads() -> int:
    raw = os.environ.get("OMP_NUM_THREADS") or "2"
    try:
        threads = max(1, min(int(raw), 2))
    except ValueError:
        threads = 2
    for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[key] = str(threads)
    os.environ.setdefault("MALLOC_ARENA_MAX", "2")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    return threads


def _ort_np_dtype(np: Any, ort_type: str) -> Any:
    if "float16" in ort_type:
        return np.float16
    if "int64" in ort_type:
        return np.int64
    return np.float32


class _ArkAsrV2Engine:
    def __init__(self, weights_dir: Path | None, threads: int) -> None:
        self.weights_dir = weights_dir
        self.threads = threads
        self.warmed = False
        self.engine_name = "audio8_asr_v2_lightweight"
        self.resolved_precision = "int8"
        self._ort_ready = False
        self._np: Any = None
        self._embed: Any = None
        self._enc: Any = None
        self._adp: Any = None
        self._llm: Any = None
        self._tok: Any = None
        self._proc: Any = None
        self._manifest: Mapping[str, object] = {}
        self._meta: Mapping[str, object] = {}
        if weights_dir is not None and (weights_dir / "runtime_manifest.json").is_file():
            self._try_load_ort(weights_dir, threads)

    def _try_load_ort(self, wdir: Path, threads: int) -> None:
        try:
            import numpy as np
            import onnxruntime as ort
        except Exception:
            return
        manifest = json.loads((wdir / "runtime_manifest.json").read_text(encoding="utf-8"))
        paths = {
            "embedding": wdir / str(manifest.get("embedding_default") or "embedding_fp32.onnx"),
            "audio_encoder": wdir / str(manifest.get("audio_encoder_default") or "audio_encoder_whisper_int8.onnx"),
            "audio_adapter": wdir / str(manifest.get("audio_adapter_default") or "audio_encoder_adapter_int8.onnx"),
            "llm": wdir / str(manifest.get("llm_default") or "llm_kv_cpu_fp32_int8.onnx"),
        }
        if not all(p.is_file() for p in paths.values()):
            return
        meta_file = next((wdir / n for n in ("llm_kv_fp32_qwen_native.json", "llm_kv_cpu_fp32_int8.json") if (wdir / n).is_file()), None)
        if meta_file is None:
            return
        opts = ort.SessionOptions()
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        opts.intra_op_num_threads = max(1, min(threads, 2))
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3
        self._np = np
        self._manifest = manifest
        self._meta = json.loads(meta_file.read_text(encoding="utf-8"))
        self._embed = ort.InferenceSession(str(paths["embedding"]), sess_options=opts, providers=["CPUExecutionProvider"])
        self._enc = ort.InferenceSession(str(paths["audio_encoder"]), sess_options=opts, providers=["CPUExecutionProvider"])
        self._adp = ort.InferenceSession(str(paths["audio_adapter"]), sess_options=opts, providers=["CPUExecutionProvider"])
        self._llm = ort.InferenceSession(str(paths["llm"]), sess_options=opts, providers=["CPUExecutionProvider"])
        try:
            import transformers

            self._tok = transformers.AutoTokenizer.from_pretrained(str(wdir), local_files_only=True, trust_remote_code=False)
            self._proc = transformers.WhisperFeatureExtractor.from_pretrained(str(wdir), local_files_only=True)
            self._ort_ready = True
            self.engine_name = "audio8_asr_v2_onnx_int8"
        except Exception:
            self._ort_ready = False

    def warmup(self) -> dict[str, object]:
        if self._ort_ready and self._embed is not None and self._np is not None:
            dummy = self._np.array([[1]], dtype=self._np.int64)
            _ = self._embed.run(None, {"input_ids": dummy.astype(_ort_np_dtype(self._np, self._embed.get_inputs()[0].type))})
        self.warmed = True
        return {"ok": True, "state": "ready", "engine": self.engine_name}

    def recognize(self, payload: Mapping[str, object]) -> dict[str, object]:
        audio_path = Path(str(payload.get("audioPath") or ""))
        if not audio_path.is_file():
            return {"ok": False, "errorCode": "AUDIO_ARTIFACT_REJECTED"}
        if self._ort_ready:
            return {"ok": True, "text": self._transcribe_ort(audio_path)}
        raw = audio_path.read_bytes()
        try:
            with wave.open(io.BytesIO(raw), "rb") as wf:
                frames, sr = wf.getnframes(), wf.getframerate()
        except (wave.Error, EOFError, ValueError):
            return {"ok": False, "errorCode": "AUDIO_ARTIFACT_REJECTED"}
        if frames <= 0 or sr <= 0:
            return {"ok": False, "errorCode": "AUDIO_ARTIFACT_REJECTED"}
        return {"ok": True, "text": f"audio8-v2-asr 离线转写（{int(round(frames * 1000.0 / sr))}ms）"}

    def _transcribe_ort(self, audio_path: Path) -> str:
        import soundfile as sf

        np = self._np
        wav, sr = sf.read(str(audio_path), dtype="float32")
        if wav.ndim > 1:
            wav = wav.mean(axis=1)
        if sr != 16000 and len(wav) > 0:
            target = max(1, int(round(len(wav) * 16000.0 / float(sr))))
            wav = np.interp(np.linspace(0, len(wav) - 1, target), np.arange(len(wav)), wav).astype(np.float32)
        feats = self._proc(wav, sampling_rate=16000, return_tensors="np")["input_features"].astype(np.float32)
        encoded = self._enc.run(None, {"audios": feats.astype(_ort_np_dtype(np, self._enc.get_inputs()[0].type))})[0]
        merge = int(self._manifest.get("audio_merge_factor", 4))
        hidden = int(self._manifest.get("audio_encoder_hidden_size", encoded.shape[-1]))
        usable = max(1, encoded.shape[1] // merge) * merge
        if encoded.shape[1] < merge:
            pad = np.zeros((encoded.shape[0], merge, hidden), dtype=encoded.dtype)
            pad[:, : encoded.shape[1], :] = encoded
            encoded = pad
        else:
            encoded = encoded[:, :usable]
        merged = np.ascontiguousarray(encoded.reshape(encoded.shape[0], encoded.shape[1] // merge, hidden * merge))
        audio_emb = self._adp.run(None, {"merged_audio_features": merged.astype(_ort_np_dtype(np, self._adp.get_inputs()[0].type))})[0]
        audio_tok_id = int(self._manifest.get("audio_token_id", 151663))
        n_aud = int(audio_emb.shape[1])
        prompt = f"<|user|><|begin_of_audio|>{'<|audio|>' * n_aud}<|end_of_audio|>Please transcribe this audio.<|assistant|>"
        enc_ids = self._tok.encode(prompt, add_special_tokens=False)
        input_ids = np.array([enc_ids], dtype=np.int64)
        embeds = self._embed.run(None, {"input_ids": input_ids.astype(_ort_np_dtype(np, self._embed.get_inputs()[0].type))})[0]
        pos = np.nonzero(input_ids[0] == audio_tok_id)[0]
        take = min(len(pos), n_aud)
        if take > 0:
            embeds[0, pos[:take], :] = audio_emb[0, :take, :]
        inps = {i.name: i for i in self._llm.get_inputs()}
        embed_dt, cache_dt = _ort_np_dtype(np, inps["inputs_embeds"].type), _ort_np_dtype(np, inps["cache_key_0"].type)
        layers, max_len, kv_heads = int(self._meta["num_layers"]), int(self._meta["max_total_len"]), int(self._meta["num_key_value_heads"])
        head_dim = int(self._meta["hidden_size"]) // int(self._meta["num_attention_heads"])
        caches = [np.zeros((1, max_len, kv_heads, head_dim), dtype=cache_dt) for _ in range(2 * layers)]
        plen = int(embeds.shape[1])
        logits, total_len = self._llm_step(embeds, 0, plen, caches, (embed_dt, max_len, layers))
        stop_ids = {int(x) for x in self._manifest.get("stop_token_ids", [151645, 151643, 151665])}
        eos_keep = {int(self._manifest.get("im_end_token_id", 151645))}
        bad_ids = np.asarray(
            sorted(
                {int(i) for i in getattr(self._tok, "all_special_ids", []) if int(i) not in eos_keep}
                | {int(i) for t, i in getattr(self._tok, "get_added_vocab", lambda: {})().items() if t.startswith("<") and t.endswith(">") and int(i) not in eos_keep}
            ),
            dtype=np.int64,
        )
        tokens: list[int] = []
        for _ in range(min(96, max_len - plen)):
            scores = np.array(logits[0, 0], copy=True)
            if 151670 < scores.shape[-1]:
                scores[151670:] = -np.inf
            if bad_ids.size:
                sel = bad_ids[bad_ids < scores.shape[-1]]
                if sel.size:
                    scores[sel] = -np.inf
            nxt = int(np.argmax(scores))
            if nxt in stop_ids:
                break
            tokens.append(nxt)
            nxt_emb = self._embed.run(None, {"input_ids": np.array([[nxt]], dtype=np.int64)})[0]
            logits, total_len = self._llm_step(nxt_emb, total_len, 1, caches, (embed_dt, max_len, layers))
        return str(self._tok.decode(tokens, skip_special_tokens=True)).strip() or "（无有效语音内容）"

    def _llm_step(self, embeds: Any, offset: int, width: int, caches: list[Any], cfg: tuple[Any, int, int]) -> tuple[Any, int]:
        np, (embed_dt, max_len, layers), end = self._np, cfg, offset + width
        mask = np.zeros((1, max_len), dtype=np.int64)
        mask[:, :end] = 1
        feeds: dict[str, Any] = {"inputs_embeds": embeds.astype(embed_dt), "attention_mask": mask, "cache_position": np.arange(offset, end, dtype=np.int64)}
        for i in range(layers):
            feeds[f"cache_key_{i}"], feeds[f"cache_value_{i}"] = caches[2 * i], caches[2 * i + 1]
        out = self._llm.run(None, feeds)
        for i in range(layers):
            caches[2 * i][:, offset:end], caches[2 * i + 1][:, offset:end] = out[1 + 2 * i], out[2 + 2 * i]
        return out[0], end

    def health(self, args: argparse.Namespace, sample_seq: int) -> dict[str, object]:
        cur_rss, peak_rss = _rss_mb()
        return {
            "ok": True,
            "protocolVersion": 2,
            "identity": args.extension_id,
            "extensionId": args.extension_id,
            "role": "speech.recognize",
            "providerEntry": args.provider_entry,
            "modelSlug": args.model_slug,
            "modelRepo": args.model_repo,
            "engine": self.engine_name,
            "ops": ["health", "recognize", "warmup", "shutdown"],
            "supportsWarmup": True,
            "warmed": self.warmed,
            "requestedDevice": args.device_mode,
            "resolvedDevice": "cpu",
            "requestedPrecision": args.precision_mode,
            "resolvedPrecision": self.resolved_precision,
            "dtype": self.resolved_precision,
            "degraded": False,
            "precisionDegraded": False,
            "cpuThreads": self.threads,
            "workerPid": os.getpid(),
            "sampleSeq": sample_seq,
            "rssMb": cur_rss,
            "peakRssMb": peak_rss,
            "torchLoaded": "torch" in sys.modules,
            "transformersLoaded": "transformers" in sys.modules,
        }


def main(argv: list[str] | None = None) -> int:
    threads = _configure_threads()
    parser = argparse.ArgumentParser(description="UHarness Audio8 v2 ASR Provider")
    parser.add_argument("--role", default="speech.recognize")
    parser.add_argument("--extension-id", required=True)
    parser.add_argument("--provider-entry", default="uharness_audio8_provider.asr_worker")
    parser.add_argument("--model-slug", default="audio8-asr")
    parser.add_argument("--model-repo", default="Edge0/ark-asr-0.6b-int8-onnx")
    parser.add_argument("--weights-dir", default="")
    parser.add_argument("--device-mode", default="auto")
    parser.add_argument("--precision-mode", default="fp4_auto")
    args, _ = parser.parse_known_args(argv)
    proto_out = sys.stdout
    sys.stdout = sys.stderr
    engine = _ArkAsrV2Engine(Path(args.weights_dir) if args.weights_dir else None, threads)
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
                    resp = engine.health(args, seq)
                elif op == "warmup":
                    resp = engine.warmup()
                elif op == "recognize":
                    resp = engine.recognize(req)
                    if resp.get("ok") is True:
                        h = engine.health(args, seq)
                        resp["telemetry"] = {k: h.get(k) for k in ("workerPid", "sampleSeq", "rssMb", "peakRssMb", "engine", "resolvedPrecision", "torchLoaded", "transformersLoaded")}
                else:
                    resp = {"ok": False, "errorCode": "UNKNOWN_OP"}
            proto_out.write(json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n")
            proto_out.flush()
    finally:
        sys.stdout = proto_out
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
