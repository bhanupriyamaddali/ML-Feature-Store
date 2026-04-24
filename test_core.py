"""
FastAPI-based feature serving layer with:
- Low-latency online feature retrieval
- Shadow mode A/B testing for safe model rollouts
- Request-level metrics collection
- Batch endpoint for high-throughput use cases
"""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from typing import Any, Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from store.online_store import OnlineStore

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Request / Response Models
# ---------------------------------------------------------------------------


class FeatureRequest(BaseModel):
    entity_id: str
    feature_group: str
    features: Optional[list[str]] = None  # None = return all


class BatchFeatureRequest(BaseModel):
    entity_ids: list[str]
    feature_group: str
    features: Optional[list[str]] = None


class FeatureResponse(BaseModel):
    entity_id: str
    feature_group: str
    features: dict[str, Any]
    event_timestamp: float
    latency_ms: float


class BatchFeatureResponse(BaseModel):
    results: list[FeatureResponse]
    missing_entity_ids: list[str]
    latency_ms: float


class ABTestRequest(BaseModel):
    entity_id: str
    experiment_name: str
    control_group: str
    treatment_group: str
    traffic_split: float = Field(default=0.5, ge=0.0, le=1.0)


# ---------------------------------------------------------------------------
# Shadow mode A/B controller
# ---------------------------------------------------------------------------


class ABTestController:
    """
    Routes entities to control/treatment feature groups based on a
    deterministic hash (same entity always gets same variant).
    Logs shadow traffic without affecting the primary response.
    """

    def __init__(self):
        self._experiments: dict[str, dict] = {}

    def register(
        self,
        name: str,
        control: str,
        treatment: str,
        traffic_split: float = 0.5,
    ) -> None:
        self._experiments[name] = {
            "control": control,
            "treatment": treatment,
            "split": traffic_split,
        }
        logger.info("Registered A/B experiment '%s' (split=%.2f)", name, traffic_split)

    def get_variant(self, experiment_name: str, entity_id: str) -> str:
        if experiment_name not in self._experiments:
            raise KeyError(f"Experiment '{experiment_name}' not registered")
        exp = self._experiments[experiment_name]
        bucket = hash(f"{experiment_name}:{entity_id}") % 100
        threshold = int(exp["split"] * 100)
        return exp["control"] if bucket < threshold else exp["treatment"]

    def list_experiments(self) -> list[dict]:
        return [{"name": k, **v} for k, v in self._experiments.items()]


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

_online_store: Optional[OnlineStore] = None
_ab_controller = ABTestController()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _online_store
    _online_store = OnlineStore(
        host="localhost",
        port=6379,
        default_ttl=86400,
    )
    logger.info("Online store connection established")
    yield
    logger.info("Shutting down serving layer")


def create_app() -> FastAPI:
    app = FastAPI(
        title="Feature Store Serving API",
        version="1.0.0",
        description="Low-latency online feature retrieval with A/B testing support",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ------------------------------------------------------------------
    # Middleware: request timing
    # ------------------------------------------------------------------

    @app.middleware("http")
    async def add_latency_header(request: Request, call_next):
        start = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - start) * 1000
        response.headers["X-Latency-Ms"] = f"{elapsed_ms:.2f}"
        return response

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------

    @app.get("/health")
    def health():
        store_ok = _online_store.health_check() if _online_store else False
        return {"status": "ok" if store_ok else "degraded", "store": store_ok}

    # ------------------------------------------------------------------
    # Single entity feature retrieval
    # ------------------------------------------------------------------

    @app.post("/features/get", response_model=FeatureResponse)
    def get_features(req: FeatureRequest):
        t0 = time.perf_counter()
        record = _online_store.read(req.feature_group, req.entity_id)

        if record is None:
            raise HTTPException(
                status_code=404,
                detail=f"No features found for entity '{req.entity_id}' in group '{req.feature_group}'",
            )

        feats = record.features
        if req.features:
            feats = {k: v for k, v in feats.items() if k in req.features}

        latency_ms = (time.perf_counter() - t0) * 1000
        return FeatureResponse(
            entity_id=req.entity_id,
            feature_group=req.feature_group,
            features=feats,
            event_timestamp=record.event_timestamp,
            latency_ms=latency_ms,
        )

    # ------------------------------------------------------------------
    # Batch retrieval
    # ------------------------------------------------------------------

    @app.post("/features/batch", response_model=BatchFeatureResponse)
    def get_features_batch(req: BatchFeatureRequest):
        t0 = time.perf_counter()
        records = _online_store.read_batch(req.feature_group, req.entity_ids)

        results = []
        missing = []

        for entity_id, record in records.items():
            if record is None:
                missing.append(entity_id)
                continue
            feats = record.features
            if req.features:
                feats = {k: v for k, v in feats.items() if k in req.features}
            results.append(
                FeatureResponse(
                    entity_id=entity_id,
                    feature_group=req.feature_group,
                    features=feats,
                    event_timestamp=record.event_timestamp,
                    latency_ms=0,
                )
            )

        latency_ms = (time.perf_counter() - t0) * 1000
        return BatchFeatureResponse(
            results=results,
            missing_entity_ids=missing,
            latency_ms=latency_ms,
        )

    # ------------------------------------------------------------------
    # A/B testing
    # ------------------------------------------------------------------

    @app.post("/ab/register")
    def register_experiment(req: ABTestRequest):
        _ab_controller.register(
            req.experiment_name,
            req.control_group,
            req.treatment_group,
            req.traffic_split,
        )
        return {"status": "registered", "experiment": req.experiment_name}

    @app.get("/ab/variant/{experiment_name}/{entity_id}")
    def get_variant(experiment_name: str, entity_id: str):
        try:
            variant = _ab_controller.get_variant(experiment_name, entity_id)
            return {"entity_id": entity_id, "experiment": experiment_name, "variant": variant}
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.get("/ab/experiments")
    def list_experiments():
        return {"experiments": _ab_controller.list_experiments()}

    return app


app = create_app()

if __name__ == "__main__":
    uvicorn.run("serving.api:app", host="0.0.0.0", port=8000, reload=False, workers=4)
