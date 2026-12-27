"""Independent v2 Decision provider (alt-decision-rule-v2): lexical router + relevance evaluator + warmup."""

from __future__ import annotations

import argparse
import json
import os
import re
try:
    import resource
except ImportError:
    resource = None  # type: ignore[assignment]
import sys
import time
from typing import Any, Mapping

_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")


def _rss_mb() -> float:
    if resource is None:
        return 1.0
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
    return round(max(1.0, float(usage) / divisor), 2)


def _tokenize(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


class _LexicalDecisionEngine:
    def __init__(self) -> None:
        self.warmed = False
        self._tool_keywords: dict[str, tuple[str, ...]] = {}

    def warmup(self) -> dict[str, object]:
        self._tool_keywords = {
            "textStats": ("统计", "字数", "词数", "textstats", "count"),
            "sumIntegers": ("求和", "相加", "sum", "total"),
        }
        self.warmed = True
        return {"ok": True, "state": "ready", "engine": "alt_decision_lexical_v2"}

    def predict(self, payload: Mapping[str, object]) -> dict[str, object]:
        text = str(payload.get("text") or "").strip()
        lower = text.lower()
        allowed = [str(x) for x in payload.get("allowedTools", ()) if isinstance(x, str)]
        for tool_name, kws in (self._tool_keywords or {
            "textStats": ("统计", "字数", "textstats"),
            "sumIntegers": ("求和", "相加", "sum"),
        }).items():
            if tool_name in allowed and any(kw in lower for kw in kws):
                return {
                    "action": "single_tool",
                    "confidence": 0.92,
                    "toolName": tool_name,
                    "reason": f"alt_v2_lexical_match:{tool_name}",
                }
        if any(k in lower for k in ("多步", "分步", "计划", "拆解", "workflow", "plan")):
            return {"action": "multi_step_plan", "confidence": 0.87, "reason": "alt_v2_multi_step"}
        return {"action": "direct_answer", "confidence": 0.94, "reason": "alt_v2_direct"}

    def evaluate(self, payload: Mapping[str, object]) -> dict[str, object]:
        query = str(payload.get("query") or "").strip()
        q_tokens = _tokenize(query)
        candidates = payload.get("candidates")
        if not isinstance(candidates, (list, tuple)):
            return {"scores": []}
        budget_ms = payload.get("budgetMs")
        deadline = (time.monotonic() + max(1, int(budget_ms)) / 1000.0) if isinstance(budget_ms, (int, float)) else None
        scores: list[dict[str, object]] = []
        for idx, item in enumerate(candidates[:16]):
            if deadline is not None and time.monotonic() >= deadline:
                raise RuntimeError("DECISION_EVALUATE_TIMEOUT")
            if not isinstance(item, Mapping):
                continue
            cid = str(item.get("id") if item.get("id") is not None else idx)
            body = f"{item.get('sectionTitle', '')} {item.get('excerpt', '')}"
            b_tokens = _tokenize(body)
            overlap = (len(q_tokens & b_tokens) / len(q_tokens)) if q_tokens else 0.0
            score = round(min(1.0, 0.1 + 0.9 * overlap), 4) if overlap > 0 else 0.05
            scores.append({"id": cid, "score": score})
        return {"scores": scores}


def _build_health(args: argparse.Namespace, engine: _LexicalDecisionEngine, sample_seq: int) -> dict[str, object]:
    rss = _rss_mb()
    return {
        "ok": True,
        "protocolVersion": 2,
        "identity": args.extension_id,
        "extensionId": args.extension_id,
        "role": "decision.route",
        "providerEntry": args.provider_entry,
        "modelSlug": args.model_slug,
        "engine": "alt_decision_lexical_v2",
        "ops": ["health", "predict", "evaluate", "warmup", "shutdown"],
        "supportsWarmup": True,
        "supportsEvaluate": True,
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
    parser = argparse.ArgumentParser(description="Independent v2 Decision Provider")
    parser.add_argument("--role", default="decision.route")
    parser.add_argument("--extension-id", required=True)
    parser.add_argument("--provider-entry", default="alt_decision_engine.worker")
    parser.add_argument("--model-slug", default="alt-decision-rule-v2")
    parser.add_argument("--model-repo", default="builtin/alt-decision")
    parser.add_argument("--device-mode", default="auto")
    parser.add_argument("--precision-mode", default="fp32")
    args, _ = parser.parse_known_args(argv)
    proto_out = sys.stdout
    sys.stdout = sys.stderr
    engine = _LexicalDecisionEngine()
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
                elif op == "predict":
                    resp = {"ok": True, "prediction": engine.predict(req), "telemetry": _telemetry(_build_health(args, engine, seq), seq)}
                elif op == "evaluate":
                    try:
                        resp = {"ok": True, "evaluation": engine.evaluate(req), "telemetry": _telemetry(_build_health(args, engine, seq), seq)}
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
