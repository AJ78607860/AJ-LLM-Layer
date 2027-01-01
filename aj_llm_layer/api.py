"""Public-safe service skeleton; no inference or user-content endpoints."""
from fastapi import FastAPI
from pydantic import BaseModel, Field

from .ranking import Candidate, rank

app = FastAPI(title="AJ LLM Layer", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/healthz")
def healthz():
    return {"status": "ok", "service": "aj-llm-layer"}


class BenchmarkCandidate(BaseModel):
    provider: str
    model: str
    cost_per_validated_success_usd: float = Field(ge=0)
    validated_success_lower_bound: float = Field(ge=0, le=1)
    latency_p95_ms: float = Field(ge=0)


# No public ranking endpoint yet: internal authentication, tenant isolation,
# data provenance and provider approval must precede any externally callable route.


# Execution gateway: /v1/complete and /v1/status. Returns 404 unless
# AJ_LLM_GATEWAY_ENABLED=true; per-app keys in AJ_LLM_GATEWAY_KEYS.
from .gateway.http import router as gateway_router
app.include_router(gateway_router)

# Owner's dashboard: /dashboard (a page with no data in it) and read-only /v1/admin/usage/*, behind AJ_LLM_ADMIN_KEY.
from .gateway.dashboard import router as dashboard_router
app.include_router(dashboard_router)

# Metadata-only internal shadow endpoint; no model execution.
from .shadow import router as shadow_router
app.include_router(shadow_router)
from .observability import ReceiverEnvelope
app.add_middleware(ReceiverEnvelope)

# Staging-only synthetic certification (404 outside staging/development; signed credentials only;
# off unless AJ_LLM_LAYER_CERTIFICATION_ENABLED=true). Never executes inference.
from .certification.api import router as certification_router
app.include_router(certification_router)
import logging
from contextlib import asynccontextmanager

from .gateway import brain as _brain
from .gateway import http as _gateway_http
from .certification.diagnostics import log_startup as _log_certification_config


def _show_calls() -> None:
    """Python prints only warnings unless told otherwise, so the line for each answered call (labels and counts, no
    content) was never seen."""
    log = logging.getLogger("aj.llm_layer.gateway")
    if not log.handlers:
        log.addHandler(logging.StreamHandler())
    log.setLevel(logging.INFO)


_base_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _lifespan(application):
    _show_calls()
    # One content-free readiness line per process start (diagnostics never raise).
    _log_certification_config()
    # The brain works in its own thread, so no call waits for it. Only a live gateway has one.
    stop = _brain.start(_gateway_http.get_gateway) if _gateway_http._enabled() else None
    try:
        async with _base_lifespan(application) as state:
            yield state
    finally:
        if stop:
            stop.set()


app.router.lifespan_context = _lifespan
