"""Independent v2 TTS provider (alt-tts-synth-v2): harmonic formant PCM16 WAV synthesizer + streaming + warmup."""

from __future__ import annotations

import argparse
import base64
import io
import json
import math
import os
from pathlib import Path
try:
    import resource
except ImportError:
    resource = None  # type: ignore[assignment]
import struct
import sys
from typing import Any, Callable, Mapping
import wave

_SAMPLE_RATE = 16_000


def _rss_mb() -> float:
    if resource is None:
        return 1.0
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
    return round(max(1.0, float(usage) / divisor), 2)


class _FormantTtsEngine:
    def __init__(self, staging_dir: Path | None) -> None:
        self.staging_dir = staging_dir
        self.warmed = False
        self._table: tuple[float, ...] = ()

    def warmup(self) -> dict[str, object]:
        self._table = tuple(math.sin(2.0 * math.pi * i / 256.0) for i in range(256))
        self.warmed = True
        return {"ok": True, "state": "ready", "engine": "alt_tts_formant_v2"}

    def _render_pcm(self, text: str, voice: str) -> bytes:
        n_chars = max(2, min(len(text.strip()), 80))
        base_freq = 260.0 if voice == "bright_synth" else 195.0
        n_samples = max(1_600, min(_SAMPLE_RATE * 2, n_chars * 480))
        samples: list[int] = []
        for idx in range(n_samples):
            t = idx / float(_SAMPLE_RATE)
            env = min(1.0, idx / 320.0, (n_samples - idx) / 320.0)
            freq = base_freq + 35.0 * math.sin(2.0 * math.pi * 2.5 * t)
            val = 0.35 * math.sin(2.0 * math.pi * freq * t) + 0.15 * math.sin(2.0 * math.pi * (freq * 2.0) * t)
            samples.append(max(-32767, min(32767, int(round(val * env * 22000.0)))))
        return struct.pack(f"<{len(samples)}h", *samples)

    def _wav_bytes(self, pcm: bytes) -> tuple[bytes, int]:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(_SAMPLE_RATE)
            wf.writeframes(pcm)
        dur_ms = max(1, int(round((len(pcm) // 2) * 1000.0 / float(_SAMPLE_RATE))))
        return buf.getvalue(), dur_ms

    def synthesize(self, payload: Mapping[str, object]) -> dict[str, object]:
        if self.staging_dir is None:
            return {"ok": False, "errorCode": "EXTENSION_WORKER_FAILED"}
        output_file = str(payload.get("outputFile") or "").strip()
        if not output_file or "/" in output_file or "\\" in output_file or ".." in output_file:
            return {"ok": False, "errorCode": "SPEECH_OUTPUT_REJECTED"}
        text = str(payload.get("text") or "").strip()
        if not text:
            return {"ok": False, "errorCode": "SPEECH_OUTPUT_REJECTED"}
        voice = str(payload.get("voice") or "neutral_synth")
        wav_bytes, _dur = self._wav_bytes(self._render_pcm(text, voice))
        (self.staging_dir / output_file).write_bytes(wav_bytes)
        return {"ok": True, "outputFile": output_file, "mimeType": "audio/wav"}

    def synthesize_stream(
        self, payload: Mapping[str, object], emit_frame: Callable[[Mapping[str, object]], None]
    ) -> dict[str, object]:
        text = str(payload.get("text") or "").strip()
        if not text:
            return {"ok": False, "errorCode": "SPEECH_OUTPUT_REJECTED"}
        output_file = str(payload.get("outputFile") or "").strip()
        if output_file and ("/" in output_file or "\\" in output_file or ".." in output_file):
            return {"ok": False, "errorCode": "SPEECH_OUTPUT_REJECTED"}
        voice = str(payload.get("voice") or "neutral_synth")
        pcm = self._render_pcm(text, voice)
        if output_file and self.staging_dir is not None:
            full_wav, _ = self._wav_bytes(pcm)
            (self.staging_dir / output_file).write_bytes(full_wav)
        half = max(2, (len(pcm) // 4) * 2)
        chunks = [pcm[:half], pcm[half:]] if len(pcm) > half else [pcm]
        for idx, part in enumerate(chunks):
            wav_bytes, dur_ms = self._wav_bytes(part)
            emit_frame({
                "event": "chunk",
                "chunkIndex": idx,
                "mimeType": "audio/wav",
                "sampleRate": _SAMPLE_RATE,
                "durationMs": dur_ms,
                "audioBase64": base64.b64encode(wav_bytes).decode("ascii"),
            })
        res: dict[str, object] = {"ok": True, "mimeType": "audio/wav", "sampleRate": _SAMPLE_RATE, "chunkCount": len(chunks)}
        if output_file:
            res["outputFile"] = output_file
        return res


def _build_health(args: argparse.Namespace, engine: _FormantTtsEngine, sample_seq: int) -> dict[str, object]:
    rss = _rss_mb()
    return {
        "ok": True,
        "protocolVersion": 2,
        "identity": args.extension_id,
        "extensionId": args.extension_id,
        "role": "speech.synthesize",
        "providerEntry": args.provider_entry,
        "modelSlug": args.model_slug,
        "engine": "alt_tts_formant_v2",
        "ops": ["health", "synthesize", "synthesize_stream", "warmup", "shutdown"],
        "supportsWarmup": True,
        "supportsStreamingSynthesis": True,
        "supportsVoiceProfile": False,
        "warmed": engine.warmed,
        "requestedDevice": args.device_mode,
        "resolvedDevice": "cpu",
        "requestedPrecision": args.precision_mode,
        "resolvedPrecision": "fp32",
        "degraded": False,
        "precisionDegraded": False,
        "cpuThreads": 1,
        "workerPid": os.getpid(),
        "sampleSeq": sample_seq,
        "rssMb": rss,
        "peakRssMb": rss,
        "torchLoaded": False,
        "transformersLoaded": False,
    }


def _telemetry(health: Mapping[str, object], sample_seq: int) -> dict[str, object]:
    return {
        "workerPid": os.getpid(),
        "sampleSeq": sample_seq,
        "rssMb": health.get("rssMb"),
        "peakRssMb": health.get("peakRssMb"),
        "engine": health.get("engine"),
        "resolvedPrecision": health.get("resolvedPrecision"),
        "torchLoaded": False,
        "transformersLoaded": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Independent v2 TTS Provider")
    parser.add_argument("--role", default="speech.synthesize")
    parser.add_argument("--extension-id", required=True)
    parser.add_argument("--provider-entry", default="alt_tts_engine.worker")
    parser.add_argument("--model-slug", default="alt-tts-synth-v2")
    parser.add_argument("--model-repo", default="builtin/alt-tts")
    parser.add_argument("--staging-dir", default="")
    parser.add_argument("--device-mode", default="auto")
    parser.add_argument("--precision-mode", default="fp32")
    args, _ = parser.parse_known_args(argv)
    proto_out = sys.stdout
    sys.stdout = sys.stderr
    engine = _FormantTtsEngine(Path(args.staging_dir) if args.staging_dir else None)

    def _write_frame(frame: Mapping[str, object]) -> None:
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
                    resp = _build_health(args, engine, seq)
                elif op == "warmup":
                    resp = engine.warmup()
                elif op == "synthesize":
                    resp = engine.synthesize(req)
                    if resp.get("ok") is True:
                        resp["telemetry"] = _telemetry(_build_health(args, engine, seq), seq)
                elif op == "synthesize_stream":
                    resp = engine.synthesize_stream(req, _write_frame)
                    if resp.get("ok") is True:
                        resp["telemetry"] = _telemetry(_build_health(args, engine, seq), seq)
                else:
                    resp = {"ok": False, "errorCode": "UNKNOWN_OP"}
            _write_frame(resp)
    finally:
        sys.stdout = proto_out
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
