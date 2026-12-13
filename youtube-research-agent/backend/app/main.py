import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.deps import require_token
from app.api.routes import router
from app.api.nexlev_routes import router as nexlev_router
from app.api.youtube_routes import router as youtube_router
from app.config import get_settings
from app.db import session_scope

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from app.bootstrap import ensure_defaults

    try:
        with session_scope() as db:
            ensure_defaults(db)
    except Exception:  # database may not be migrated yet; logged, not fatal
        logging.getLogger(__name__).exception("Bootstrap failed (run `alembic upgrade head`)")
    yield


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        lifespan=lifespan,
        title="YouTube Niche Research Agent",
        version="1.0.0",
        description="Single-device YouTube niche research assistant. Research is read-only; comments are "
        "posted only when a person approves each one.",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(router, dependencies=[Depends(require_token)])
    app.include_router(youtube_router, dependencies=[Depends(require_token)])
    app.include_router(nexlev_router, dependencies=[Depends(require_token)])

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    return app


app = create_app()
