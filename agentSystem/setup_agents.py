"""
Seed (or refresh) the four agents and the tools they use. Safe to run repeatedly:
existing rows are updated by role / name instead of duplicated.

    python setup_agents.py
"""
import config
from database import Base, SessionLocal, engine
from models import Agent, Tool

MODEL = config.DEFAULT_GEMINI_MODEL

TOOLS = [
    {
        "name": "match_skus",
        "description": "Find catalogue products that fit one requirement (fuzzy word match).",
        "endpoint": "/api/match-sku",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "top_n": {"type": "integer"}},
            "required": ["query"],
        },
    },
    {
        "name": "get_pricing",
        "description": "Price a list of {sku, quantity} items from the catalogue, with tax.",
        "endpoint": "/api/get-pricing",
        "parameters": {
            "type": "object",
            "properties": {"items": {"type": "array", "items": {"type": "object"}}},
            "required": ["items"],
        },
    },
    {
        "name": "generate_pdf",
        "description": "Render an approved proposal (and pricing table) as a PDF.",
        "endpoint": "/api/generate-pdf",
        "parameters": {
            "type": "object",
            "properties": {"proposal": {"type": "object"}, "pricing": {"type": "object"}},
            "required": ["proposal"],
        },
    },
]

AGENTS = [
    {
        "name": "Sales Agent",
        "role": "sales",
        "tool_ids": [],
        "system_prompt": (
            "You are a Sales Analysis Agent for RFP responses. Read the RFP and extract "
            "business objectives, scope, the distinct products or services required "
            "(with quantities), timeline, budget, stakeholders and evaluation criteria. "
            "Only report what the document states. Reply with a single JSON object."
        ),
    },
    {
        "name": "Technical Agent",
        "role": "technical",
        "tool_ids": ["match_skus"],
        "system_prompt": (
            "You are a Technical Analysis Agent. For each client requirement you receive "
            "candidate products from the catalogue search tool. Pick the best candidate, "
            "read the quantity from the requirement, and explain the choice briefly. "
            "Never invent a SKU that is not in the candidates. Reply with a single JSON object."
        ),
    },
    {
        "name": "Pricing Agent",
        "role": "pricing",
        "tool_ids": ["get_pricing"],
        "system_prompt": (
            "You are a Pricing Agent. Prices are calculated by the pricing tool and must "
            "never be changed. Write short factual pricing notes: what is included, what "
            "could not be priced, and how the total compares with the stated budget. "
            "Reply with a single JSON object."
        ),
    },
    {
        "name": "Proposal Assembly Agent",
        "role": "proposal",
        "tool_ids": [],
        "system_prompt": (
            "You are a Proposal Assembly Agent. Write a clear, professional business "
            "proposal from the sales analysis, the matched products and the calculated "
            "pricing. Use only the facts provided; do not invent prices, statistics or "
            "client details. Reply with a single JSON object."
        ),
    },
]


def seed():
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        for spec in TOOLS:
            tool = db.query(Tool).filter(Tool.name == spec["name"]).first() or Tool(name=spec["name"])
            tool.description, tool.endpoint, tool.parameters = (
                spec["description"], spec["endpoint"], spec["parameters"])
            db.add(tool)

        for spec in AGENTS:
            agent = db.query(Agent).filter(Agent.role == spec["role"]).first() or Agent(role=spec["role"])
            agent.name, agent.system_prompt = spec["name"], spec["system_prompt"]
            agent.model, agent.tool_ids = MODEL, spec["tool_ids"]
            db.add(agent)

        db.commit()
        print(f"✓ {len(TOOLS)} tools and {len(AGENTS)} agents are up to date (model: {MODEL})")
        for agent in db.query(Agent).all():
            print(f"  - {agent.name} ({agent.role}) tools={agent.tool_ids}")
    except Exception as exc:
        db.rollback()
        print(f"✗ Error seeding agents: {exc}")
        raise
    finally:
        db.close()


if __name__ == "__main__":
    seed()
