"""
Sequential four-agent pipeline: Sales -> Technical -> Pricing -> Proposal.

Design notes
  * The order never changes, so the orchestrator calls the stages directly
    instead of spending an extra LLM call per stage on "what runs next".
  * LLM for judgement, tools for facts: SKU candidates and all prices come from
    the Flask tool service. The model only chooses among real candidates, and
    the code rejects any SKU that was not offered (no invented products).
  * Failures are loud: a failed LLM or tool call marks that agent and the RFP
    as "error" with a readable message instead of continuing with empty output.
  * Every agent run is written to the agent_executions audit table.
"""
import json
import logging
import re
import time
from datetime import datetime, timezone

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from sqlalchemy.orm import Session

import config
from database import SessionLocal
from models import RFP, Agent, AgentExecution, Tool
from services import tool_client
from services.errors import GeminiError, PipelineError

log = logging.getLogger("core.pipeline")


def _now() -> datetime:
    """Naive UTC, matching the DB columns (datetime.utcnow is deprecated)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

STAGES = ("sales", "technical", "pricing", "proposal")
STAGE_COLUMN = {
    "sales": "sales_summary",
    "technical": "technical_matches",
    "pricing": "pricing_data",
    "proposal": "proposal_draft",
}
DEFAULT_ENDPOINTS = {"match_skus": "/api/match-sku", "get_pricing": "/api/get-pricing"}

PROPOSAL_KEYS = (
    "executive_summary", "company_introduction", "understanding_of_requirements",
    "proposed_solution", "technical_approach", "pricing_summary", "timeline",
    "terms_and_conditions", "conclusion",
)
SALES_DEFAULTS = {
    "objectives": [], "scope": "", "requirements": [], "timeline": "",
    "budget": "", "stakeholders": [], "evaluation_criteria": [],
}

RETRY_DELAYS = (2, 5)          # seconds between Gemini retries (429 / 5xx)
RETRYABLE_CODES = {429, 500, 502, 503, 504}
MAX_RFP_CHARS = 12000
MAX_REQUIREMENTS = 15
MIN_TEXT_CHARS = 20


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def as_text(value) -> str:
    """Turn whatever the model returned into readable text for a text box."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        parts = [as_text(v) for v in value]
        return "\n".join(f"- {p}" for p in parts if p)
    if isinstance(value, dict):
        parts = [(k.replace("_", " ").title(), as_text(v)) for k, v in value.items()]
        return "\n".join(f"{k}: {v}" for k, v in parts if v)
    return str(value)


def to_int(value, default: int = 1) -> int:
    try:
        return max(1, int(float(value)))
    except (TypeError, ValueError):
        return default


_AMOUNT = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(k|m|thousand|million)?\b", re.I)


def parse_amount(text) -> float | None:
    """'$150,000' -> 150000.0, '2.5M' -> 2500000.0, 'TBD' -> None."""
    match = _AMOUNT.search(str(text or ""))
    if not match:
        return None
    value = float(match.group(1).replace(",", ""))
    unit = (match.group(2) or "").lower()
    value *= {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6}.get(unit, 1)
    return value if (unit or value >= 100) else None


def requirement_texts(sales: dict) -> list:
    """Requirement phrases from the Sales output (objectives only as a fallback)."""
    found = []
    for key in ("requirements", "objectives"):
        items = sales.get(key) or []
        if isinstance(items, str):
            items = [items]
        for item in items:
            if isinstance(item, dict):
                item = (item.get("requirement") or item.get("description")
                        or item.get("name") or " ".join(str(v) for v in item.values()))
            text = str(item).strip()
            if text and text not in found:
                found.append(text)
        if found:
            break
    return found


def parse_json_response(text: str) -> dict:
    """Parse model output as a JSON object; tolerate markdown fences."""
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.S).strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("response is not JSON")
        data = json.loads(cleaned[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("response JSON is not an object")
    return data


def friendly_gemini_error(exc: genai_errors.APIError) -> str:
    code = getattr(exc, "code", None)
    if code == 429:
        return ("Gemini quota exceeded (HTTP 429). Check your API key and plan, or set "
                "GEMINI_MODEL in agentSystem/.env to a model your key can use.")
    if code == 404:
        return "Gemini model not found. Set GEMINI_MODEL in agentSystem/.env to a valid model name."
    if code in (401, 403):
        return "Gemini rejected the API key. Check GOOGLE_API_KEY in agentSystem/.env."
    detail = (getattr(exc, "message", None) or str(exc))[:200]
    return f"Gemini API error ({code}): {detail}"


# --------------------------------------------------------------------------
# Orchestrator
# --------------------------------------------------------------------------
class AgentOrchestrator:

    def __init__(self):
        self._client = None
        self._client_key = None

    # ---- Gemini ---------------------------------------------------------
    def _get_client(self):
        key = config.gemini_api_key()
        if not key or key.lower() in {"placeholder", "your_gemini_api_key_here"}:
            raise GeminiError(
                "GOOGLE_API_KEY is not set. Add your Gemini API key to agentSystem/.env "
                "and restart the server."
            )
        if self._client is None or self._client_key != key:
            self._client, self._client_key = genai.Client(api_key=key), key
        return self._client

    def _generate(self, agent: Agent, message: str) -> str:
        """One Gemini call in JSON mode, using the agent's stored system prompt."""
        response = self._get_client().models.generate_content(
            model=config.gemini_model(agent.model),
            contents=message,
            config=types.GenerateContentConfig(
                system_instruction=agent.system_prompt,
                temperature=0.2,
                response_mime_type="application/json",
            ),
        )
        if not response.text:
            raise ValueError("empty response")
        return response.text

    def call_agent(self, agent: Agent, message: str) -> dict:
        """Call Gemini and return a JSON object. Retries transient failures."""
        attempts = len(RETRY_DELAYS) + 1
        for attempt in range(attempts):
            last = attempt == attempts - 1
            try:
                return parse_json_response(self._generate(agent, message))
            except genai_errors.APIError as exc:
                if getattr(exc, "code", None) in RETRYABLE_CODES and not last:
                    log.warning("Gemini %s on attempt %d, retrying", exc.code, attempt + 1)
                    time.sleep(RETRY_DELAYS[attempt])
                    continue
                raise GeminiError(friendly_gemini_error(exc)) from exc
            except ValueError as exc:
                if not last:
                    log.warning("Gemini returned unusable output (%s), retrying", exc)
                    continue
                raise GeminiError(
                    f"{agent.name} returned output that is not valid JSON ({exc})."
                ) from exc

    # ---- Progress and audit --------------------------------------------
    def update_progress(self, db: Session, rfp_id: str, role: str, status: str, error: str | None = None):
        rfp = db.get(RFP, rfp_id)
        if not rfp:
            return
        # Assign a NEW dict: SQLAlchemy does not detect in-place changes to JSON.
        progress = dict(rfp.current_progress or {})
        progress[role] = status
        if error is not None:
            progress["error"] = error
        rfp.current_progress = progress
        db.commit()
        log.info("RFP %s: %s -> %s", rfp_id[:8], role, status)

    def _tool_endpoint(self, db: Session, tool_name: str) -> str:
        tool = db.query(Tool).filter(Tool.name == tool_name).first()
        return tool.endpoint if tool and tool.endpoint else DEFAULT_ENDPOINTS[tool_name]

    def _run_stage(self, db: Session, rfp: RFP, role: str, agent: Agent, stage_fn):
        execution = AgentExecution(
            rfp_id=rfp.id, agent_id=agent.id, agent_name=agent.name,
            status="running", started_at=_now(),
        )
        db.add(execution)
        db.commit()
        execution_id, rfp_id = execution.id, rfp.id
        self.update_progress(db, rfp_id, role, "running")
        log.info("RFP %s: running %s", rfp_id[:8], agent.name)

        try:
            input_data, output = stage_fn(db, rfp, agent)
            setattr(rfp, STAGE_COLUMN[role], output)
            execution = db.get(AgentExecution, execution_id)
            execution.status = "completed"
            execution.input_data = input_data
            execution.output_data = output
            execution.completed_at = _now()
            db.commit()
        except Exception as exc:
            db.rollback()
            message = str(exc) if isinstance(exc, PipelineError) else f"{type(exc).__name__}: {exc}"
            execution = db.get(AgentExecution, execution_id)
            if execution:
                execution.status = "error"
                execution.error_message = message
                execution.completed_at = _now()
                db.commit()
            self.update_progress(db, rfp_id, role, "error", error=f"{agent.name}: {message}")
            if not isinstance(exc, PipelineError):
                log.exception("Unexpected error in %s stage", role)
            raise

        self.update_progress(db, rfp_id, role, "completed")

    # ---- Stages: each returns (input_summary, output) ---------------------
    def _stage_sales(self, db: Session, rfp: RFP, agent: Agent):
        text = (rfp.raw_text or "").strip()
        if len(text) < MIN_TEXT_CHARS:
            raise PipelineError("The uploaded document has no readable text.")

        message = f"""Analyze this RFP document and extract the required information.

RFP CONTENT:
{text[:MAX_RFP_CHARS]}

Return ONLY a JSON object with exactly these keys:
{{"objectives": [], "scope": "", "requirements": [], "timeline": "", "budget": "", "stakeholders": [], "evaluation_criteria": []}}
"requirements" must list each distinct product or service the client needs as a short phrase, keeping any quantity (for example "50 business laptops")."""

        result = self.call_agent(agent, message)
        for key, default in SALES_DEFAULTS.items():
            if result.get(key) is None:
                result[key] = list(default) if isinstance(default, list) else default
        return {"document_chars": len(text)}, result

    def _stage_technical(self, db: Session, rfp: RFP, agent: Agent):
        sales = rfp.sales_summary or {}
        requirements = requirement_texts(sales)[:MAX_REQUIREMENTS]
        if not requirements:
            raise PipelineError("The Sales agent found no requirements in the document.")

        # Facts first: ask the catalogue tool for candidate products per requirement.
        endpoint = self._tool_endpoint(db, "match_skus")
        candidates = []
        for requirement in requirements:
            found = tool_client.call_tool(endpoint, {"query": requirement, "top_n": 3})
            candidates.append({"requirement": requirement, "candidates": found.get("matches", [])})
        offered = {c["sku"]: c for entry in candidates for c in entry["candidates"]}

        message = f"""SALES ANALYSIS:
{json.dumps(sales, indent=2)}

For each requirement, the product catalogue search returned these candidate products:
{json.dumps(candidates, indent=2)}

Choose the best candidate for each requirement. Rules:
- Use ONLY SKUs that appear in the candidates for that requirement. Never invent a SKU.
- "quantity" is the number the requirement asks for, as an integer; use 1 if none is stated.
- If no candidate fits, put the requirement in "unmatched_requirements" instead.

Return ONLY a JSON object with exactly these keys (this format overrides any other format you were given):
{{"technical_requirements": [], "matched_products": [{{"requirement": "", "sku": "", "quantity": 1, "reasoning": ""}}], "unmatched_requirements": [], "recommended_solutions": [], "implementation_notes": ""}}"""

        result = self.call_agent(agent, message)

        matched, rejected = [], []
        for item in result.get("matched_products") or []:
            if not isinstance(item, dict):
                continue
            sku = str(item.get("sku", "")).strip().upper()
            product = offered.get(sku)
            if not product:
                rejected.append(sku or "(empty)")
                continue
            matched.append({
                "requirement": as_text(item.get("requirement")),
                "sku": sku,
                "product_name": product["product_name"],
                "category": product["category"],
                "unit_price": product["unit_price"],
                "confidence": product["confidence"],
                "quantity": to_int(item.get("quantity")),
                "reasoning": as_text(item.get("reasoning")),
            })

        result["matched_products"] = matched
        result["rejected_skus"] = rejected          # SKUs the model made up are dropped
        for key in ("technical_requirements", "unmatched_requirements", "recommended_solutions"):
            if not isinstance(result.get(key), list):
                result[key] = []
        result["implementation_notes"] = as_text(result.get("implementation_notes"))
        result["sku_candidates"] = [
            {"requirement": e["requirement"],
             "candidates": [{"sku": c["sku"], "confidence": c["confidence"]} for c in e["candidates"]]}
            for e in candidates
        ]
        return {"requirements": requirements, "tool": "match_skus"}, result

    def _stage_pricing(self, db: Session, rfp: RFP, agent: Agent):
        matched = (rfp.technical_matches or {}).get("matched_products", [])
        items = [{"sku": m["sku"], "quantity": m["quantity"]} for m in matched]

        # Numbers come from the pricing tool, never from the model.
        if items:
            priced = tool_client.call_tool(self._tool_endpoint(db, "get_pricing"), {"items": items})
        else:
            priced = {"line_items": [], "not_found": [], "subtotal": 0, "tax_rate": 0,
                      "tax": 0, "total": 0, "currency": "USD"}

        sales = rfp.sales_summary or {}
        message = f"""Prices below were calculated by the catalogue pricing service. Do not change any number.

PRICING RESULT:
{json.dumps(priced, indent=2)}

CLIENT BUDGET (from the RFP): {sales.get("budget") or "not stated"}
UNMATCHED REQUIREMENTS: {json.dumps((rfp.technical_matches or {}).get("unmatched_requirements", []))}

Write short, factual pricing notes for the proposal: what is included, what is not priced (unmatched items), and how the total compares with the budget when one is stated.
Return ONLY a JSON object with exactly these keys: {{"pricing_notes": "", "validity_period": "30 days"}}"""

        notes = self.call_agent(agent, message)

        budget = parse_amount(sales.get("budget"))
        result = dict(priced)
        result["pricing_notes"] = as_text(notes.get("pricing_notes"))
        result["validity_period"] = as_text(notes.get("validity_period")) or "30 days"
        result["budget"] = budget
        result["within_budget"] = (priced["total"] <= budget) if (budget and items) else None
        return {"items": items, "tool": "get_pricing"}, result

    def _stage_proposal(self, db: Session, rfp: RFP, agent: Agent):
        sales = rfp.sales_summary or {}
        technical = rfp.technical_matches or {}
        pricing = rfp.pricing_data or {}

        products = [
            {k: m[k] for k in ("sku", "product_name", "quantity", "unit_price", "requirement")}
            for m in technical.get("matched_products", [])
        ]
        message = f"""Assemble a complete, professional proposal draft.

SALES ANALYSIS:
{json.dumps(sales, indent=2)}

PRODUCTS (from the catalogue):
{json.dumps(products, indent=2)}

REQUIREMENTS WITH NO CATALOGUE MATCH:
{json.dumps(technical.get("unmatched_requirements", []))}

PRICING (calculated by the pricing service):
{json.dumps({k: pricing.get(k) for k in ("subtotal", "tax_rate", "tax", "total", "currency", "pricing_notes", "validity_period", "within_budget")}, indent=2)}

Rules:
- Use exactly the products and figures above. Do not invent prices, products, statistics, awards or client names.
- Where our company name is needed, write [Company Name].
- Each value is plain text (use line breaks and "- " bullets inside the text if needed).

Return ONLY a JSON object with exactly these keys:
{{"executive_summary": "", "company_introduction": "", "understanding_of_requirements": "", "proposed_solution": "", "technical_approach": "", "pricing_summary": "", "timeline": "", "terms_and_conditions": "", "conclusion": ""}}"""

        result = self.call_agent(agent, message)
        draft = {key: as_text(result.get(key)) for key in PROPOSAL_KEYS}
        if not draft["pricing_summary"] and pricing.get("line_items"):
            draft["pricing_summary"] = (
                f"Total: {pricing['total']:,.2f} {pricing.get('currency', '')} "
                f"(subtotal {pricing['subtotal']:,.2f} + tax {pricing['tax']:,.2f})."
            )
        if not any(draft.values()):
            raise GeminiError("The Proposal agent returned an empty proposal.")
        return {"products": len(products), "total": pricing.get("total")}, draft

    # ---- Pipeline ------------------------------------------------------
    def run_pipeline(self, rfp_id: str):
        db = SessionLocal()
        try:
            rfp = db.get(RFP, rfp_id)
            if not rfp:
                log.error("RFP %s not found", rfp_id)
                return

            agents = {r: db.query(Agent).filter(Agent.role == r).first() for r in STAGES}
            missing = [r for r, a in agents.items() if a is None]
            if missing:
                raise PipelineError(
                    f"Agents not found for: {', '.join(missing)}. Run 'python setup_agents.py' once."
                )

            log.info("Starting pipeline for %s (%s)", rfp.filename, rfp_id[:8])
            rfp.status = "processing"
            rfp.current_progress = {role: "pending" for role in STAGES}
            db.commit()

            stage_fns = {
                "sales": self._stage_sales, "technical": self._stage_technical,
                "pricing": self._stage_pricing, "proposal": self._stage_proposal,
            }
            for role in STAGES:
                self._run_stage(db, rfp, role, agents[role], stage_fns[role])

            rfp.status = "awaiting_approval"
            db.commit()
            log.info("Pipeline complete for %s: awaiting approval", rfp_id[:8])

        except Exception as exc:
            db.rollback()
            message = str(exc) if isinstance(exc, PipelineError) else f"{type(exc).__name__}: {exc}"
            log.error("Pipeline failed for %s: %s", rfp_id[:8], message)
            rfp = db.get(RFP, rfp_id)
            if rfp:
                rfp.status = "error"
                progress = dict(rfp.current_progress or {})
                progress.setdefault("error", message)
                rfp.current_progress = progress
                db.commit()
        finally:
            db.close()


orchestrator = AgentOrchestrator()
