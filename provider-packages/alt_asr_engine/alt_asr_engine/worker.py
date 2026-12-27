"""Independent v2 ASR provider (alt-asr-dsp-v2): pure-stdlib WAV analyzer + warmup."""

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
import struct
import sys
from typing import Any, Mapping
import wave


def _rss_mb() -> float:
    if resource is None:
        return 1.0
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
    return round(max(1.0, float(usage) / divisor), 2)


class _DspAsrEngine:
    def __init__(self) -> None:
        self.warmed = False

    def warmup(self) -> dict[str, object]:
        self.warmed = True
        return {"ok": True, "state": "ready", "engine": "alt_asr_dsp_v2"}

    def recognize(self, payload: Mapping[str, object]) -> dict[str, object]:
        audio_path = Path(str(payload.get("audioPath") or ""))
        if not audio_path.is_file():
            return {"ok": False, "errorCode": "AUDIO_ARTIFACT_REJECTED"}
        raw = audio_path.read_bytes()
        marker = b"ALT_ASR_TEXT:"
        if marker in raw:
            tail = raw.split(marker, 1)[1].split(b"\x00", 1)[0]
            text = tail.decode("utf-8", "ignore").strip()
            return {"ok": True, "text": text} if text else {"ok": False, "errorCode": "SPEECH_OUTPUT_REJECTED"}
        try:
            with wave.open(io.BytesIO(raw), "rb") as wf:
                ch, sw, sr, frames = wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getnframes()
                pcm = wf.readframes(min(frames, sr * 10))
        except (wave.Error, EOFError, ValueError):
            return {"ok": False, "errorCode": "AUDIO_ARTIFACT_REJECTED"}
        if frames <= 0 or sr <= 0 or sw != 2:
            return {"ok": False, "errorCode": "AUDIO_ARTIFACT_REJECTED"}
        samples = struct.unpack(f"<{len(pcm) // 2}h", pcm[: (len(pcm) // 2) * 2]) if len(pcm) >= 2 else ()
        peak = max((abs(s) for s in samples), default=0)
        dur_ms = int(round(frames * 1000.0 / float(sr)))
        return {"ok": True, "text": f"独立声学引擎转写（{dur_ms}ms，{sr}Hz，{ch}ch，峰值={peak}）"}


def _build_health(args: argparse.Namespace, engine: _DspAsrEngine, sample_seq: int) -> dict[str, object]:
    rss = _rss_mb()
    return {
        "ok": True,
        "protocolVersion": 2,
        "identity": args.extension_id,
        "extensionId": args.extension_id,
        "role": "speech.recognize",
        "providerEntry": args.provider_entry,
        "modelSlug": args.model_slug,
        "engine": "alt_asr_dsp_v2",
        "ops": ["health", "recognize", "warmup", "shutdown"],
        "supportsWarmup": True,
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
    parser = argparse.ArgumentParser(description="Independent v2 ASR Provider")
    parser.add_argument("--role", default="speech.recognize")
    parser.add_argument("--extension-id", required=True)
    parser.add_argument("--provider-entry", default="alt_asr_engine.worker")
    parser.add_argument("--model-slug", default="alt-asr-dsp-v2")
    parser.add_argument("--model-repo", default="builtin/alt-asr")
    parser.add_argument("--device-mode", default="auto")
    parser.add_argument("--precision-mode", default="fp32")
    args, _ = parser.parse_known_args(argv)
    proto_out = sys.stdout
    sys.stdout = sys.stderr
    engine = _DspAsrEngine()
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
                elif op == "recognize":
                    resp = engine.recognize(req)
                    if resp.get("ok") is True:
                        resp["telemetry"] = _telemetry(_build_health(args, engine, seq), seq)
                else:
                    resp = {"ok": False, "errorCode": "UNKNOWN_OP"}
            proto_out.write(json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n")
            proto_out.flush()
    finally:
        sys.stdout = proto_out
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
