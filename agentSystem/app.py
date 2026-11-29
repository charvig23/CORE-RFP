import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

import config
from database import Base, engine
from models import Agent, AgentExecution, Conversation, RFP, Tool  # noqa: F401 (register tables)
from routers import agents as agents_router
from routers import workflow as workflow_router
from services import tool_client

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

# Creates missing tables. It never alters existing ones (use a migration tool for that).
Base.metadata.create_all(bind=engine)

app = FastAPI(title="CORE-RFP Agent System")

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(agents_router.router)
app.include_router(workflow_router.router)


@app.get("/")
def root():
    return {"message": "CORE-RFP Agent System is running"}


@app.get("/health")
def health():
    """One call that shows whether every dependency is wired up (no secrets)."""
    return {
        "status": "healthy",
        "database": engine.dialect.name,
        "tool_service": "up" if tool_client.is_healthy() else "down",
        "auth_configured": bool(config.supabase_url() and config.supabase_anon_key()),
        "gemini_key_set": bool(config.gemini_api_key()),
    }
