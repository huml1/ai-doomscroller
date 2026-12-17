"""Multimodal scoring evaluators: Gemini Decisions API + Standard Gemini Structured JSON + DryRun.

Supports two live backends using the exact same YAML rubric (`prompts/*.yaml`):
1. `gemini-decision` (`gemini-decision-1` via `client.decisions.create`):
   Native calibrated probabilities (`noul` yes/no + `score` rubrics) at minimal token cost.
2. `gemini-json` (any standard Gemini model such as `gemini-2.5-flash` via `client.models.generate_content`):
   Universal fallback using `response_mime_type='application/json'` and a dynamically built JSON schema.
"""

from __future__ import annotations

import base64
import json
import os
import random
import time
from dataclasses import dataclass, field
from typing import Any

from .adb_controller import ReelSnapshot

TRANSIENT_ERROR_CODES = (
    "503",
    "429",
    "UNAVAILABLE",
    "RESOURCE_EXHAUSTED",
    "timeout",
    "Timeout",
    "EOF",
    "SSL",
    "ConnectError",
    "ReadError",
    "RemoteProtocolError",
)


@dataclass
class DecisionResult:
    action: str  # "skip" | "watch" | "save" | "top"
    score: float
    answers: dict[str, Any] = field(default_factory=dict)
    tokens_used: int = 0
    reason: str = ""


def format_reel_context(snap: ReelSnapshot, transcript: str = "") -> str:
    parts = [f"Author: @{snap.author or 'unknown'}"]
    if snap.author_bio:
        parts.append(f"Author profile title: {snap.author_bio}")
    if snap.post_date:
        parts.append(f"Posted: {snap.post_date}")
    metrics = []
    if snap.likes is not None:
        metrics.append(f"likes={snap.likes}")
    if snap.comments_count is not None:
        metrics.append(f"comments={snap.comments_count}")
    if snap.shares is not None:
        metrics.append(f"shares={snap.shares}")
    if snap.saves is not None:
        metrics.append(f"saves={snap.saves}")
    ratio = snap.save_to_like_ratio()
    if ratio is not None:
        metrics.append(f"save_to_like_ratio={ratio}")
    if metrics:
        parts.append("Metrics: " + ", ".join(metrics))
    caption = snap.caption_full or snap.caption_preview
    if caption:
        parts.append(f"Caption:\n{caption}")
    if snap.top_comments:
        parts.append("Top comments:\n" + "\n".join(f"- {c}" for c in snap.top_comments))
    tr = (transcript or "").strip()
    if tr:
        parts.append(f"Audio transcript (spoken words in the video):\n{tr[:2400]}")
    return "\n\n".join(parts)


class DryRunEvaluator:
    """Offline mock evaluator for verifying ADB scrolling, caption extraction, and Copy Link with 0 API calls."""

    def __init__(self, simulate_save_first: bool = False) -> None:
        self.simulate_save_first = simulate_save_first
        self._count = 0

    def evaluate(self, snap: ReelSnapshot, images_jpeg: list[bytes], transcript: str = "") -> DecisionResult:
        return self.evaluate_text(format_reel_context(snap, transcript=transcript), images_jpeg)

    def evaluate_text(self, context_text: str, images_jpeg: list[bytes] | None = None) -> DecisionResult:
        self._count += 1
        if self.simulate_save_first and self._count == 1:
            return DecisionResult(
                action="save",
                score=0.78,
                answers={"dry_run": True},
                reason="dry-run simulated save (verifying Copy Link)",
            )
        return DecisionResult(
            action="skip",
            score=0.0,
            answers={"dry_run": True},
            reason="dry-run mode (no LLM API call)",
        )


class _BaseGeminiEvaluator:
    """Shared proxy setup, retry logic, and weighted probability + veto aggregation."""

    def __init__(self, cfg: dict[str, Any], default_model: str) -> None:
        self.cfg = cfg
        self.model = str(cfg.get("model") or default_model)
        self.questions: dict[str, Any] = cfg.get("questions", {})
        self.thresholds: dict[str, float] = cfg.get("thresholds", {})
        self.weights: dict[str, float] = cfg.get("weights", {}) or {}
        self.max_retries = int(cfg.get("max_retries", 4))
        self.retry_base_sec = float(cfg.get("retry_base_sec", 4.0))

        api_key_env = str(cfg.get("api_key_env", "GEMINI_API_KEY"))
        self.api_key = os.environ.get(api_key_env, "").strip()
        if not self.api_key:
            raise RuntimeError(
                f"API key not found in environment variable {api_key_env}. "
                f"Add it to .env (see .env.example) or run with --dry-run."
            )

        proxy = (cfg.get("proxy") or "").strip()
        if proxy:
            os.environ.setdefault("HTTP_PROXY", proxy)
            os.environ.setdefault("HTTPS_PROXY", proxy)

    def evaluate(self, snap: ReelSnapshot, images_jpeg: list[bytes], transcript: str = "") -> DecisionResult:
        return self.evaluate_text(format_reel_context(snap, transcript=transcript), images_jpeg)

    def evaluate_text(self, context_text: str, images_jpeg: list[bytes] | None = None) -> DecisionResult:
        raise NotImplementedError

    def _call_with_retry(self, fn: Any) -> Any:
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                return fn()
            except Exception as exc:
                last_err = exc
                msg = str(exc)
                transient = any(code in msg for code in TRANSIENT_ERROR_CODES)
                if not transient or attempt == self.max_retries - 1:
                    raise
                wait = self.retry_base_sec * (2**attempt) + random.uniform(0.5, 2.0)
                print(f"  [API retry {attempt + 1}/{self.max_retries}] transient error, sleeping {wait:.1f}s: {msg[:120]}")
                time.sleep(wait)
        raise RuntimeError(f"Gemini call failed: {last_err}")

    def _decide_action(self, answers: dict[str, Any], tokens: int) -> DecisionResult:
        th = self.thresholds
        skip_below = float(th.get("skip_below", 0.35))
        save_above = float(th.get("save_above", 0.62))
        top_above = float(th.get("top_above", 0.82))
        veto_reject = float(th.get("veto_reject_above", 0.70))

        # 1. Hard veto checks (any question key starting with `veto_`)
        veto_probs: dict[str, float] = {}
        for k, v in answers.items():
            if k.startswith("veto_") and "noul" in v:
                veto_probs[k] = min(1.0, max(0.0, float(v["noul"])))

        max_veto_name, max_veto_prob = ("", 0.0)
        if veto_probs:
            max_veto_name, max_veto_prob = max(veto_probs.items(), key=lambda kv: kv[1])
            if max_veto_prob >= veto_reject:
                return DecisionResult(
                    action="skip",
                    score=round(max(0.0, 1.0 - max_veto_prob), 3),
                    answers=answers,
                    tokens_used=tokens,
                    reason=f"VETO {max_veto_name} (p={max_veto_prob:.2f})",
                )

        # 2. Aggregate positive signals (weighted average if `weights:` provided, else uniform mean)
        weighted_sum = 0.0
        total_weight = 0.0
        parts: list[str] = []

        for k, v in answers.items():
            if k in veto_probs:
                continue
            w = float(self.weights.get(k, 1.0))
            if w <= 0:
                continue
            if "noul" in v:
                val = min(1.0, max(0.0, float(v["noul"])))
                weighted_sum += val * w
                total_weight += w
                parts.append(f"{k}={val:.2f}")
            elif "score" in v:
                q_crit = self.questions.get(k, {}).get("criteria", [])
                max_idx = max(1, len(q_crit) - 1) if isinstance(q_crit, list) else 3
                raw_s = float(v["score"])
                norm = min(1.0, max(0.0, raw_s / max_idx))
                weighted_sum += norm * w
                total_weight += w
                parts.append(f"{k}={raw_s:.2f}/{max_idx}")

        base = (weighted_sum / total_weight) if total_weight > 0 else 0.0
        # Soft penalty proportional to non-triggering veto probability
        score = round(base * (1.0 - 0.55 * max_veto_prob), 3)
        if veto_probs:
            parts.append(f"veto={max_veto_prob:.2f}")
        reason = f"score={score:.2f} " + " ".join(parts)

        if score >= top_above:
            action = "top"
        elif score >= save_above:
            action = "save"
        elif score >= skip_below:
            action = "watch"
        else:
            action = "skip"

        return DecisionResult(
            action=action,
            score=score,
            answers=answers,
            tokens_used=tokens,
            reason=reason,
        )


class GeminiDecisionEvaluator(_BaseGeminiEvaluator):
    """Evaluates content via Google Gemini Decisions API (`gemini-decision-1`)."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        super().__init__(cfg, default_model="gemini-decision-1")
        self.image_resolution = str(cfg.get("image_resolution", "medium"))

        from google import genai

        self.client = genai.Client(api_key=self.api_key, http_options={"api_version": "v1beta"})

    def evaluate_text(self, context_text: str, images_jpeg: list[bytes] | None = None) -> DecisionResult:
        input_blocks: list[dict[str, Any]] = [{"type": "text", "text": context_text}]
        for img_bytes in images_jpeg or []:
            input_blocks.append(
                {
                    "type": "image",
                    "data": base64.b64encode(img_bytes).decode("ascii"),
                    "mime_type": "image/jpeg",
                    "resolution": self.image_resolution,
                }
            )

        response = self._call_with_retry(
            lambda: self.client.decisions.create(
                model=self.model,
                input=input_blocks,
                questions=self.questions,
            )
        )

        parsed: dict[str, Any] = {}
        for q_name, ans in (response.answers or {}).items():
            entry: dict[str, Any] = {
                "type": getattr(ans, "type", None),
                "confidence": round(float(getattr(ans, "confidence", 0.0) or 0.0), 4),
            }
            if getattr(ans, "noul", None) is not None:
                entry["noul"] = round(float(ans.noul), 4)
            if getattr(ans, "choice", None) is not None:
                entry["choice"] = ans.choice
            if getattr(ans, "score", None) is not None:
                entry["score"] = round(float(ans.score), 4)
            if getattr(ans, "probabilities", None):
                entry["probabilities"] = {k: round(float(v), 4) for k, v in ans.probabilities.items()}
            parsed[q_name] = entry

        tokens = int(getattr(getattr(response, "usage", None), "total_input_tokens", 0) or 0)
        return self._decide_action(parsed, tokens)


class GeminiJsonEvaluator(_BaseGeminiEvaluator):
    """Universal multimodal evaluator using standard Gemini models with JSON Response Schema.

    Works with any standard Gemini API key (`gemini-2.5-flash`, `gemini-3-flash`, etc.)
    and consumes the exact same YAML prompt files (`noul`, `score`, `veto_*`) as `gemini-decision-1`.
    """

    def __init__(self, cfg: dict[str, Any]) -> None:
        super().__init__(cfg, default_model="gemini-2.5-flash")
        from google import genai

        self.client = genai.Client(api_key=self.api_key)
        self._schema = self._build_json_schema()
        self._rubric_prompt = self._build_rubric_prompt()

    def _build_json_schema(self) -> dict[str, Any]:
        properties: dict[str, Any] = {}
        required: list[str] = []
        for q_name, q_spec in self.questions.items():
            q_type = str(q_spec.get("type", "noul")).lower()
            if q_type == "score":
                crit = q_spec.get("criteria", [])
                max_val = max(1, len(crit) - 1) if isinstance(crit, list) else 3
                properties[q_name] = {
                    "type": "number",
                    "minimum": 0,
                    "maximum": max_val,
                    "description": f"Rubric score from 0 to {max_val}.",
                }
            else:
                properties[q_name] = {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 1.0,
                    "description": "Calibrated probability from 0.0 (definitely false) to 1.0 (definitely true).",
                }
            required.append(q_name)

        return {
            "type": "object",
            "properties": properties,
            "required": required,
        }

    def _build_rubric_prompt(self) -> str:
        lines = [
            "You are a strict multimodal content evaluator.",
            "Score the social media post/video below against EVERY rubric question.",
            "Be well-calibrated: use values near 0.0 or 1.0 when clear, and intermediate values when uncertain.",
            "",
            "RUBRIC QUESTIONS:",
        ]
        for q_name, q_spec in self.questions.items():
            q_type = str(q_spec.get("type", "noul")).lower()
            instr = str(q_spec.get("instructions", "")).strip()
            crit = q_spec.get("criteria")
            if q_type == "score":
                max_val = max(1, len(crit) - 1) if isinstance(crit, list) else 3
                lines.append(f"- `{q_name}` (numeric score 0..{max_val}): {instr}")
                if isinstance(crit, list):
                    for item in crit:
                        lines.append(f"    * {item}")
            else:
                lines.append(f"- `{q_name}` (probability 0.0..1.0): {instr}")
                if isinstance(crit, dict):
                    if crit.get("true_description"):
                        lines.append(f"    * 1.0 (true): {crit['true_description']}")
                    if crit.get("false_description"):
                        lines.append(f"    * 0.0 (false): {crit['false_description']}")
        return "\n".join(lines)

    def evaluate_text(self, context_text: str, images_jpeg: list[bytes] | None = None) -> DecisionResult:
        from google.genai import types

        contents: list[Any] = [
            f"{self._rubric_prompt}\n\nCONTENT TO EVALUATE:\n{context_text}",
        ]
        for img_bytes in images_jpeg or []:
            contents.append(types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"))

        response = self._call_with_retry(
            lambda: self.client.models.generate_content(
                model=self.model,
                contents=contents,
                config=types.GenerateContentConfig(
                    temperature=0.0,
                    response_mime_type="application/json",
                    response_json_schema=self._schema,
                ),
            )
        )

        raw_text = (response.text or "{}").strip()
        data = json.loads(raw_text)

        parsed: dict[str, Any] = {}
        for q_name, q_spec in self.questions.items():
            if q_name not in data or data[q_name] is None:
                continue
            q_type = str(q_spec.get("type", "noul")).lower()
            val = float(data[q_name])
            if q_type == "score":
                parsed[q_name] = {"type": "score", "score": round(val, 4)}
            else:
                parsed[q_name] = {"type": "noul", "noul": round(min(1.0, max(0.0, val)), 4)}

        usage = getattr(response, "usage_metadata", None)
        tokens = int(getattr(usage, "total_token_count", 0) or getattr(usage, "prompt_token_count", 0) or 0)
        return self._decide_action(parsed, tokens)


def create_evaluator(cfg: dict[str, Any]) -> _BaseGeminiEvaluator:
    """Instantiate the configured Gemini evaluator backend."""
    backend = str(cfg.get("backend") or "").strip().lower()
    model = str(cfg.get("model") or "").strip().lower()
    if backend in ("gemini-json", "json", "generate-content", "flash"):
        return GeminiJsonEvaluator(cfg)
    if backend in ("gemini-decision", "decision", "decisions"):
        return GeminiDecisionEvaluator(cfg)
    # Auto-infer from model name when backend is omitted
    if model.startswith("gemini-decision"):
        return GeminiDecisionEvaluator(cfg)
    return GeminiJsonEvaluator(cfg)
