"""Gemini AI JD evaluator for Instahyre."""

from __future__ import annotations

import json
import logging
import os
import random
import time
from typing import Any

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, Field

logger = logging.getLogger("instahyre_gemini")


class JDEvaluation(BaseModel):
    match_score: int = Field(..., ge=0, le=100)
    should_apply: bool
    reason: str


class GeminiBrain:
    def __init__(self, api_key: str | None = None, model_name: str | None = None) -> None:
        self.api_key = (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY is required.")
        self.model_name = (model_name or os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")).strip()
        self.fallback_models = [
            m.strip() for m in os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite,gemini-3.5-flash,gemini-3.6-flash").split(",")
            if m.strip()
        ]
        self.client = genai.Client(api_key=self.api_key)

    def _generate_structured(self, contents: str, schema_cls: type[BaseModel], system_instruction: str) -> Any:
        cfg = types.GenerateContentConfig(
            system_instruction=system_instruction,
            response_mime_type="application/json",
            response_schema=schema_cls,
            temperature=0.2,
        )
        candidates = [self.model_name] + [m for m in self.fallback_models if m != self.model_name]
        model_idx = 0
        for attempt in range(5):
            active_model = candidates[min(model_idx, len(candidates) - 1)]
            try:
                resp = self.client.models.generate_content(model=active_model, contents=contents, config=cfg)
                if getattr(resp, "parsed", None) is not None:
                    return resp.parsed
                return schema_cls.model_validate_json(resp.text)
            except genai_errors.APIError as exc:
                if exc.code in (429, 404) and model_idx + 1 < len(candidates):
                    model_idx += 1
                    logger.warning("Gemini model %s unavailable (%s); falling back to %s", active_model, exc.code, candidates[model_idx])
                    time.sleep(0.5)
                    continue
                if exc.code in (429, 500, 503, 504) and attempt < 4:
                    time.sleep((2 ** attempt) + random.uniform(0.3, 1.0))
                    continue
                raise

    def evaluate_jd(self, title: str, company: str, location: str, jd_text: str, profile: dict[str, Any]) -> JDEvaluation:
        cand = profile.get("candidate", {})
        min_score = int(profile.get("limits", {}).get("min_match_score", 66))
        sys_inst = (
            "Evaluate an Instahyre job opportunity for Ravi Sangwan (Python/FastAPI/Django/Flask backend + AI/ML/GenAI, 2.2 yrs exp, M.Tech AI/ML, "
            "preferred NCR/Remote/Hybrid, open to relocating to Bengaluru/Hyderabad/Pune for strong product/tech companies, expected 12 LPA). "
            "Score 70-92 for strong Python/Backend/AI-ML/Full-Stack roles asking 0-4 yrs (or 3-5 yrs stretch) without penalizing Bangalore/Hyderabad/Pune locations; "
            "score < 60 for non-Python stacks (Java/Spring-only, .NET, iOS/Android, 6+ yrs lead). "
            f"Set should_apply=true if match_score >= {min_score} and no dealbreakers ({profile.get('search', {}).get('dealbreakers', [])})."
        )
        prompt = f"Job: {title} at {company} ({location})\n\nJD:\n{jd_text[:5000]}\n\nCandidate:\n{json.dumps({'exp': cand.get('total_experience_years'), 'skills': cand.get('skills'), 'preferred_locations': cand.get('preferred_locations'), 'resume_summary': cand.get('resume_summary')}, indent=2)}"
        res: JDEvaluation = self._generate_structured(prompt, JDEvaluation, sys_inst)
        if res.match_score < min_score:
            res.should_apply = False
        return res
