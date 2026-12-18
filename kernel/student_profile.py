"""M3.1 Student capability profiling keyed by provider, model_id, model_version, and task_signature."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CAPABILITY_DIMENSIONS: tuple[str, ...] = (
    "semantic_understanding",
    "information_extraction",
    "numerical_reasoning",
    "temporal_reasoning",
    "multi_record_processing",
    "structured_output",
    "evidence_grounding",
    "policy_compliance",
    "stop_condition_detection",
    "tool_usage",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _confidence_for(sample_count: int) -> str:
    if sample_count <= 0:
        return "unknown"
    if sample_count < 3:
        return "low"
    if sample_count < 8:
        return "medium"
    return "high"


@dataclass
class StudentCapabilityProfile:
    """Empirical capability profile derived strictly from observed execution outcomes."""

    provider: str
    model_id: str
    model_version: str | None
    task_signature: str
    capabilities: dict[str, dict[str, Any]] = field(default_factory=dict)
    observed_successes: int = 0
    observed_failures: int = 0
    infrastructure_failures: int = 0
    sample_count: int = 0
    confidence: str = "unknown"
    last_updated: str = ""

    def __post_init__(self) -> None:
        clean_caps: dict[str, dict[str, Any]] = {}
        for dim in CAPABILITY_DIMENSIONS:
            existing = self.capabilities.get(dim)
            if isinstance(existing, dict):
                clean_caps[dim] = {
                    "score": existing.get("score", "unknown"),
                    "successes": int(existing.get("successes", 0)),
                    "failures": int(existing.get("failures", 0)),
                    "samples": int(existing.get("samples", 0)),
                }
            else:
                clean_caps[dim] = {
                    "score": "unknown",
                    "successes": 0,
                    "failures": 0,
                    "samples": 0,
                }
        self.capabilities = clean_caps
        self.confidence = _confidence_for(self.sample_count)

    @property
    def profile_key(self) -> tuple[str, str, str, str]:
        return (
            str(self.provider),
            str(self.model_id),
            str(self.model_version or "unversioned"),
            str(self.task_signature),
        )

    def record_observation(
        self,
        *,
        passed: bool,
        capability_outcomes: dict[str, bool] | None = None,
        infra_error: bool = False,
    ) -> None:
        """Update empirical capability statistics; infrastructure errors are counted separately."""
        if infra_error:
            self.infrastructure_failures += 1
            self.last_updated = _utc_now_iso()
            return

        self.sample_count += 1
        if passed:
            self.observed_successes += 1
        else:
            self.observed_failures += 1

        for dim, ok in (capability_outcomes or {}).items():
            if dim not in self.capabilities:
                continue
            slot = self.capabilities[dim]
            slot["samples"] += 1
            if ok:
                slot["successes"] += 1
            else:
                slot["failures"] += 1
            slot["score"] = round(slot["successes"] / slot["samples"], 4) if slot["samples"] > 0 else "unknown"

        self.confidence = _confidence_for(self.sample_count)
        self.last_updated = _utc_now_iso()

    def weak_capabilities(self, threshold: float = 0.75) -> list[str]:
        """Return observed capability dimensions below `threshold`."""
        weak: list[str] = []
        for dim in CAPABILITY_DIMENSIONS:
            sc = self.capabilities[dim]["score"]
            if isinstance(sc, (int, float)) and sc < threshold:
                weak.append(dim)
        return weak

    def is_proficient(self, *, min_samples: int = 1, min_pass_rate: float = 1.0) -> bool:
        """True only when enough real executions succeeded cleanly without observed failures."""
        if self.sample_count < min_samples:
            return False
        return (self.observed_successes / max(1, self.sample_count)) >= min_pass_rate

    def to_dict(self) -> dict[str, Any]:
        pass_rate = round(self.observed_successes / self.sample_count, 4) if self.sample_count > 0 else "unknown"
        payload: dict[str, Any] = {
            "provider": self.provider,
            "model_id": self.model_id,
            "model_version": self.model_version,
            "task_signature": self.task_signature,
            "observed_pass_rate": pass_rate,
            "observed_successes": self.observed_successes,
            "observed_failures": self.observed_failures,
            "infrastructure_failures": self.infrastructure_failures,
            "sample_count": self.sample_count,
            "confidence": self.confidence,
            "last_updated": self.last_updated,
        }
        for dim in CAPABILITY_DIMENSIONS:
            payload[dim] = self.capabilities[dim]["score"]
        payload["capability_details"] = self.capabilities
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StudentCapabilityProfile":
        details = data.get("capability_details") or {}
        caps = {}
        for dim in CAPABILITY_DIMENSIONS:
            if isinstance(details.get(dim), dict):
                caps[dim] = dict(details[dim])
            else:
                caps[dim] = {"score": data.get(dim, "unknown"), "successes": 0, "failures": 0, "samples": 0}
        return cls(
            provider=str(data.get("provider") or "unknown"),
            model_id=str(data.get("model_id") or "unknown"),
            model_version=data.get("model_version"),
            task_signature=str(data.get("task_signature") or "unknown"),
            capabilities=caps,
            observed_successes=int(data.get("observed_successes", 0)),
            observed_failures=int(data.get("observed_failures", 0)),
            infrastructure_failures=int(data.get("infrastructure_failures", 0)),
            sample_count=int(data.get("sample_count", 0)),
            confidence=str(data.get("confidence", "unknown")),
            last_updated=str(data.get("last_updated", "")),
        )


class StudentProfileStore:
    """In-memory and disk-serializable store of StudentCapabilityProfile isolated by model_version."""

    def __init__(self) -> None:
        self._profiles: dict[tuple[str, str, str, str], StudentCapabilityProfile] = {}

    @staticmethod
    def make_key(
        *,
        provider: str,
        model_id: str,
        model_version: str | None,
        task_signature: str,
    ) -> tuple[str, str, str, str]:
        return (
            str(provider),
            str(model_id),
            str(model_version or "unversioned"),
            str(task_signature),
        )

    def get_or_create(
        self,
        *,
        provider: str,
        model_id: str,
        model_version: str | None,
        task_signature: str,
    ) -> StudentCapabilityProfile:
        key = self.make_key(
            provider=provider,
            model_id=model_id,
            model_version=model_version,
            task_signature=task_signature,
        )
        if key not in self._profiles:
            self._profiles[key] = StudentCapabilityProfile(
                provider=provider,
                model_id=model_id,
                model_version=model_version,
                task_signature=task_signature,
            )
        return self._profiles[key]

    def get(
        self,
        *,
        provider: str,
        model_id: str,
        model_version: str | None,
        task_signature: str,
    ) -> StudentCapabilityProfile | None:
        return self._profiles.get(
            self.make_key(
                provider=provider,
                model_id=model_id,
                model_version=model_version,
                task_signature=task_signature,
            )
        )

    def all_profiles(self) -> list[StudentCapabilityProfile]:
        return [self._profiles[k] for k in sorted(self._profiles)]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "student-profile-store-v1",
            "profiles": [p.to_dict() for p in self.all_profiles()],
        }

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "StudentProfileStore":
        store = cls()
        if not path.is_file():
            return store
        doc = json.loads(path.read_text("utf-8"))
        for row in doc.get("profiles") or []:
            prof = StudentCapabilityProfile.from_dict(row)
            store._profiles[prof.profile_key] = prof
        return store
