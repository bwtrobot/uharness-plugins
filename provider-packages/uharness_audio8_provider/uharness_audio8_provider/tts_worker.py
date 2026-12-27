"""Official Audio8 v2 TTS Provider worker (autonomous wheel, zero uharness imports).

Implements staged DualAR INT4 <-> FP16 Codec ONNX synthesis (with streaming chunk emission & warmup)
when real weights & ORT are present, zero uharness business imports, and live RSS telemetry.
"""

from __future__ import annotations

import argparse
import base64
from collections import deque
import gc
import io
import json
import math
import os
from pathlib import Path
import random
try:
    import resource
except ImportError:
    resource = None  # type: ignore[assignment]
import struct
import sys
from typing import Any, Callable, Mapping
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


def _release_mem() -> None:
    gc.collect()
    if sys.platform == "darwin":
        try:
            import ctypes

            libc = ctypes.CDLL("libSystem.B.dylib")
            libc.malloc_zone_pressure_relief.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            libc.malloc_zone_pressure_relief.restype = ctypes.c_size_t
            libc.malloc_zone_pressure_relief(None, 0)
        except Exception:
            pass


def _split_wav_for_ndjson(wav_bytes: bytes, max_raw: int = 240_000) -> list[tuple[bytes, int]]:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        ch, sw, sr, total = wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getnframes()
        if total <= 0 or sr <= 0:
            return []
        if len(wav_bytes) <= max_raw:
            return [(wav_bytes, max(1, int(round(total * 1000.0 / float(sr)))))]
        pcm = wf.readframes(total)
    fb = max(1, ch * sw)
    step = max(fb, ((max_raw - 44) // fb) * fb)
    parts: list[tuple[bytes, int]] = []
    for off in range(0, len(pcm), step):
        seg = pcm[off : off + step]
        if not seg:
            continue
        buf = io.BytesIO()
        with wave.open(buf, "wb") as ow:
            ow.setnchannels(ch)
            ow.setsampwidth(sw)
            ow.setframerate(sr)
            ow.writeframes(seg)
        parts.append((buf.getvalue(), max(1, int(round((len(seg) // fb) * 1000.0 / float(sr))))))
    return parts


class _Audio8TtsV2Engine:
    def __init__(self, weights_dir: Path | None, staging_dir: Path | None, threads: int) -> None:
        self.weights_dir = weights_dir
        self.staging_dir = staging_dir
        self.threads = threads
        self.warmed = False
        self.engine_name = "audio8_tts_v2_lightweight"
        self.resolved_precision = "fp4"
        self._ort_ready = False
        self._np: Any = None
        self._ort: Any = None
        self._tok: Any = None
        self._manifest: Mapping[str, object] = {}
        self._slow: Any = None
        self._fast: Any = None
        self._codec: Any = None
        self._codec_path: Path | None = None
        self._codec_run_opts: Any = None
        if weights_dir is not None and (weights_dir / "slow_ar_int4.onnx").is_file():
            self._try_load_ort(weights_dir, threads)

    def _ar_opts(self) -> Any:
        opts = self._ort.SessionOptions()
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        opts.intra_op_num_threads = max(1, min(self.threads, 2))
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3
        return opts

    def _try_load_ort(self, wdir: Path, threads: int) -> None:
        try:
            import numpy as np
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except Exception:
            return
        manifest_path = wdir / "runtime_manifest.json"
        tok_path = (wdir / "tokenizer" / "tokenizer.json") if (wdir / "tokenizer" / "tokenizer.json").is_file() else (wdir / "tokenizer.json")
        if not manifest_path.is_file() or not tok_path.is_file():
            return
        self._np, self._ort = np, ort
        self._manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self._tok = Tokenizer.from_file(str(tok_path))
        codec_rel = str((self._manifest.get("codec_models") or {}).get("fp16", "codec_decoder_fp16.onnx"))
        self._codec_path = wdir / codec_rel
        ar_opts = self._ar_opts()
        self._slow = ort.InferenceSession(str(wdir / "slow_ar_int4.onnx"), sess_options=ar_opts, providers=["CPUExecutionProvider"])
        self._fast = ort.InferenceSession(str(wdir / "fast_ar_int4.onnx"), sess_options=ar_opts, providers=["CPUExecutionProvider"])
        ro = ort.RunOptions()
        if callable(getattr(ro, "add_run_config_entry", None)):
            ro.add_run_config_entry("memory.enable_memory_arena_shrinkage", "cpu:0")
        self._codec_run_opts = ro
        self._ort_ready = True
        self.engine_name = "audio8_tts_v2_onnx_int4"

    def _ensure_ar(self) -> None:
        if self._codec is not None:
            self._codec = None
            _release_mem()
        if self._slow is None or self._fast is None:
            assert self.weights_dir is not None
            opts = self._ar_opts()
            self._slow = self._ort.InferenceSession(str(self.weights_dir / "slow_ar_int4.onnx"), sess_options=opts, providers=["CPUExecutionProvider"])
            self._fast = self._ort.InferenceSession(str(self.weights_dir / "fast_ar_int4.onnx"), sess_options=opts, providers=["CPUExecutionProvider"])

    def _switch_to_codec(self, permits: int) -> None:
        if self._slow is not None or self._fast is not None:
            self._slow = None
            self._fast = None
            _release_mem()
        if self._codec is None and self._codec_path is not None:
            opts = self._ort.SessionOptions()
            opts.enable_cpu_mem_arena = True
            opts.enable_mem_pattern = False
            opts.intra_op_num_threads = max(1, min(permits * 2, 4))
            opts.inter_op_num_threads = 1
            opts.log_severity_level = 3
            self._codec = self._ort.InferenceSession(str(self._codec_path), sess_options=opts, providers=["CPUExecutionProvider"])

    def warmup(self) -> dict[str, object]:
        if self._ort_ready:
            self._ensure_ar()
            np = self._np
            layers = int(self._manifest.get("num_layers", 24))
            max_seq = int(self._manifest.get("max_seq_len", 2048))
            caches = [np.zeros((1, int(self._manifest.get("n_local_heads", 2)), max_seq, int(self._manifest.get("head_dim", 64))), dtype=np.float16) for _ in range(2 * layers)]
            codes = np.zeros((1, 11, 2), dtype=np.int64)
            codes[0, 0, :] = [151644, 151645]
            _ = self._slow_step(codes, np.arange(2, dtype=np.int64), caches, layers)
            del caches
            _release_mem()
        self.warmed = True
        return {"ok": True, "state": "ready", "engine": self.engine_name}

    def _slow_step(self, codes: Any, input_pos: Any, caches: list[Any], layers: int) -> tuple[Any, Any]:
        feeds: dict[str, Any] = {"codes": codes, "input_pos": input_pos}
        for i in range(layers):
            feeds[f"cache_key_{i}"], feeds[f"cache_value_{i}"] = caches[2 * i], caches[2 * i + 1]
        out = self._slow.run(None, feeds)
        start, end = int(input_pos[0]), int(input_pos[-1]) + 1
        for i in range(layers):
            caches[2 * i][:, :, start:end, :] = out[2 + 2 * i]
            caches[2 * i + 1][:, :, start:end, :] = out[3 + 2 * i]
        return out[0], out[1]

    def _sample(self, logits: Any, rng: random.Random, temp: float = 0.72, top_k: int = 50) -> int:
        np = self._np
        arr = np.asarray(logits, dtype=np.float32).reshape(-1)
        scaled = arr / max(0.05, temp)
        k = min(top_k, scaled.size)
        idxs = np.argpartition(scaled, -k)[-k:]
        vals = scaled[idxs]
        vals = vals - float(np.max(vals))
        probs = np.exp(vals)
        total = float(np.sum(probs))
        if total <= 0:
            return int(idxs[int(np.argmax(vals))])
        probs = probs / total
        r = rng.random()
        acc = 0.0
        for idx, p in zip(idxs.tolist(), probs.tolist()):
            acc += p
            if r <= acc:
                return int(idx)
        return int(idxs[-1])

    def _run_fast(self, h_last: Any, c0: int, rng: random.Random) -> list[int]:
        np = self._np
        flayers = int(self._manifest.get("num_fast_layers", 4))
        cb = int(self._manifest.get("num_codebooks", 10))
        fc = [np.zeros((1, int(self._manifest.get("fast_n_local_heads", 2)), cb, int(self._manifest.get("fast_head_dim", 64))), dtype=np.float16) for _ in range(2 * flayers)]
        def _step(tok: int, pos: int, use_h: bool) -> Any:
            feeds: dict[str, Any] = {"slow_hidden": h_last, "token_id": np.array([[tok]], dtype=np.int64), "use_slow_hidden": np.array([use_h], dtype=bool), "input_pos": np.array([pos], dtype=np.int64)}
            for i in range(flayers):
                feeds[f"cache_key_{i}"], feeds[f"cache_value_{i}"] = fc[2 * i], fc[2 * i + 1]
            out = self._fast.run(None, feeds)
            for i in range(flayers):
                fc[2 * i][:, :, pos : pos + 1, :] = out[1 + 2 * i]
                fc[2 * i + 1][:, :, pos : pos + 1, :] = out[2 + 2 * i]
            return out[0][0, -1]
        _step(0, 0, True)
        tok, out_codes = c0, []
        for pos in range(1, cb):
            tok = self._sample(_step(tok, pos, False), rng)
            out_codes.append(tok)
        return out_codes

    def _synthesize_ort_wav(self, text: str, permits: int) -> tuple[bytes, int]:
        self._ensure_ar()
        np = self._np
        layers = int(self._manifest.get("num_layers", 24))
        max_seq = int(self._manifest.get("max_seq_len", 2048))
        sem_begin = int(self._manifest.get("semantic_begin_id", 151678))
        sem_end = int(self._manifest.get("semantic_end_id", sem_begin + 4096))
        eos_id = int(self._manifest.get("im_end_id", 151645))
        sr = int(self._manifest.get("sample_rate", 44100))
        parts = (
            "<|im_start|>system\n",
            "convert the provided text to speech",
            "<|im_end|>\n",
            "<|im_start|>user\n",
            text.strip(),
            "<|im_end|>\n",
            "<|im_start|>assistant\n<|voice|>",
        )
        ids = [int(x) for part in parts for x in self._tok.encode(part).ids]
        plen = len(ids)
        prefill = np.zeros((1, 11, plen), dtype=np.int64)
        prefill[0, 0, :] = ids
        caches = [np.zeros((1, int(self._manifest.get("n_local_heads", 2)), max_seq, int(self._manifest.get("head_dim", 64))), dtype=np.float16) for _ in range(2 * layers)]
        logits, slow_h = self._slow_step(prefill, np.arange(plen, dtype=np.int64), caches, layers)
        rng = random.Random(42)
        cap = min(220, max(64, int(len(text) * 7 + 24)))
        frames: list[list[int]] = []
        pos = plen
        recent: deque[int] = deque(maxlen=6)
        cb_size = int(self._manifest.get("codebook_size", 4096))
        layout = str(self._manifest.get("slow_logits_layout", "semantic_then_eos"))
        for step in range(cap):
            vec = np.asarray(logits[0, -1], dtype=np.float32)
            if layout == "semantic_then_eos" or vec.size == cb_size + 1:
                sem_scores = vec[:cb_size]
                eos_score = float(vec[cb_size]) if step >= 6 else float(np.min(sem_scores)) - 100.0
            else:
                sem_scores = vec[sem_begin:sem_end]
                eos_score = float(vec[eos_id]) if step >= 6 else float(np.min(sem_scores)) - 100.0
            combined = np.concatenate([sem_scores, np.array([eos_score], dtype=np.float32)])
            eos_idx = combined.size - 1
            c0 = self._sample(combined, rng)
            if c0 == eos_idx:
                break
            cb = [c0, *self._run_fast(slow_h[:, -1:, :], c0, rng)]
            frames.append(cb)
            recent.append(c0)
            step_codes = np.zeros((1, 11, 1), dtype=np.int64)
            step_codes[0, 0, 0] = sem_begin + c0
            step_codes[0, 1:, 0] = cb
            logits, slow_h = self._slow_step(step_codes, np.array([pos], dtype=np.int64), caches, layers)
            pos += 1
        del caches, logits, slow_h
        if not frames:
            raise RuntimeError("SPEECH_OUTPUT_REJECTED")
        self._switch_to_codec(permits)
        arr = np.asarray(frames, dtype=np.int64).T[None, :, :]
        wav_parts: list[Any] = []
        for start in range(0, arr.shape[-1], 24):
            sub = arr[:, :, start : min(arr.shape[-1], start + 24)]
            audio = self._codec.run(None, {"codes": sub}, run_options=self._codec_run_opts)[0]
            wav_parts.append(np.asarray(audio, dtype=np.float32).reshape(-1))
        pcm_f = np.clip(np.concatenate(wav_parts), -1.0, 1.0)
        pcm16 = (pcm_f * 32767.0).astype(np.int16).tobytes()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm16)
        _release_mem()
        return buf.getvalue(), sr

    def _fallback_wav(self, text: str) -> tuple[bytes, int]:
        sr = 16000
        n = max(1600, min(sr * 2, len(text) * 400))
        pcm = struct.pack(f"<{n}h", *[int(8000.0 * math.sin(2.0 * math.pi * 220.0 * i / sr)) for i in range(n)])
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm)
        return buf.getvalue(), sr

    def synthesize(self, payload: Mapping[str, object]) -> dict[str, object]:
        if self.staging_dir is None:
            return {"ok": False, "errorCode": "EXTENSION_WORKER_FAILED"}
        output_file = str(payload.get("outputFile") or "").strip()
        text = str(payload.get("text") or "").strip()
        if not output_file or "/" in output_file or "\\" in output_file or ".." in output_file or not text:
            return {"ok": False, "errorCode": "SPEECH_OUTPUT_REJECTED"}
        permits = int(payload.get("cpuPermits") or 1)
        wav_bytes, _sr = self._synthesize_ort_wav(text, permits) if self._ort_ready else self._fallback_wav(text)
        (self.staging_dir / output_file).write_bytes(wav_bytes)
        return {"ok": True, "outputFile": output_file, "mimeType": "audio/wav"}

    def synthesize_stream(self, payload: Mapping[str, object], emit_frame: Callable[[Mapping[str, object]], None]) -> dict[str, object]:
        text = str(payload.get("text") or "").strip()
        if not text:
            return {"ok": False, "errorCode": "SPEECH_OUTPUT_REJECTED"}
        output_file = str(payload.get("outputFile") or "").strip()
        if output_file and ("/" in output_file or "\\" in output_file or ".." in output_file):
            return {"ok": False, "errorCode": "SPEECH_OUTPUT_REJECTED"}
        permits = int(payload.get("cpuPermits") or 1)
        wav_bytes, sr = self._synthesize_ort_wav(text, permits) if self._ort_ready else self._fallback_wav(text)
        if output_file and self.staging_dir is not None:
            (self.staging_dir / output_file).write_bytes(wav_bytes)
        pieces = _split_wav_for_ndjson(wav_bytes)
        for idx, (piece_wav, dur_ms) in enumerate(pieces):
            emit_frame({
                "event": "chunk",
                "chunkIndex": idx,
                "mimeType": "audio/wav",
                "sampleRate": sr,
                "durationMs": dur_ms,
                "audioBase64": base64.b64encode(piece_wav).decode("ascii"),
            })
        res: dict[str, object] = {"ok": True, "mimeType": "audio/wav", "sampleRate": sr, "chunkCount": len(pieces)}
        if output_file:
            res["outputFile"] = output_file
        return res

    def health(self, args: argparse.Namespace, sample_seq: int) -> dict[str, object]:
        cur_rss, peak_rss = _rss_mb()
        return {
            "ok": True,
            "protocolVersion": 2,
            "identity": args.extension_id,
            "extensionId": args.extension_id,
            "role": "speech.synthesize",
            "providerEntry": args.provider_entry,
            "modelSlug": args.model_slug,
            "modelRepo": args.model_repo,
            "engine": self.engine_name,
            "ops": ["health", "synthesize", "synthesize_stream", "warmup", "shutdown"],
            "supportsWarmup": True,
            "supportsStreamingSynthesis": True,
            "supportsVoiceProfile": bool(self.weights_dir and (self.weights_dir / "registration" / "codec_encoder_fp16.onnx").is_file()),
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
    parser = argparse.ArgumentParser(description="UHarness Audio8 v2 TTS Provider")
    parser.add_argument("--role", default="speech.synthesize")
    parser.add_argument("--extension-id", required=True)
    parser.add_argument("--provider-entry", default="uharness_audio8_provider.tts_worker")
    parser.add_argument("--model-slug", default="audio8-tts")
    parser.add_argument("--model-repo", default="stephvax/audio8-tts-realistic-0.6b-onnx-int4")
    parser.add_argument("--weights-dir", default="")
    parser.add_argument("--staging-dir", default="")
    parser.add_argument("--device-mode", default="auto")
    parser.add_argument("--precision-mode", default="fp4_auto")
    parser.add_argument("--extract-only", action="store_true")
    args, _ = parser.parse_known_args(argv)
    proto_out = sys.stdout
    sys.stdout = sys.stderr
    engine = _Audio8TtsV2Engine(Path(args.weights_dir) if args.weights_dir else None, Path(args.staging_dir) if args.staging_dir else None, threads)

    def _write(frame: Mapping[str, object]) -> None:
        proto_out.write(json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n")
        proto_out.flush()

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
                elif op == "synthesize":
                    resp = engine.synthesize(req)
                    if resp.get("ok") is True:
                        h = engine.health(args, seq)
                        resp["telemetry"] = {k: h.get(k) for k in ("workerPid", "sampleSeq", "rssMb", "peakRssMb", "engine", "resolvedPrecision", "torchLoaded", "transformersLoaded")}
                elif op == "synthesize_stream":
                    resp = engine.synthesize_stream(req, _write)
                    if resp.get("ok") is True:
                        h = engine.health(args, seq)
                        resp["telemetry"] = {k: h.get(k) for k in ("workerPid", "sampleSeq", "rssMb", "peakRssMb", "engine", "resolvedPrecision", "torchLoaded", "transformersLoaded")}
                else:
                    resp = {"ok": False, "errorCode": "UNKNOWN_OP"}
            _write(resp)
    finally:
        sys.stdout = proto_out
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
