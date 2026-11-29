"""Thin HTTP client for the Flask tool service (SKU matching, pricing, PDF)."""
import httpx

import config
from services.errors import ToolServiceError


def _post(endpoint: str, payload: dict):
    try:
        return httpx.post(f"{config.TOOL_SERVICE_URL}{endpoint}", json=payload, timeout=30)
    except httpx.HTTPError as exc:
        raise ToolServiceError(
            f"Tool service is unreachable at {config.TOOL_SERVICE_URL}. "
            "Start it with 'python sku_matching_api.py' in the BackendCodes folder."
        ) from exc


def _detail(response) -> str:
    try:
        body = response.json()
        if isinstance(body, dict) and body.get("error"):
            return str(body["error"])
    except Exception:
        pass
    return (getattr(response, "text", "") or "")[:200]


def call_tool(endpoint: str, payload: dict) -> dict:
    response = _post(endpoint, payload)
    if response.status_code >= 400:
        raise ToolServiceError(
            f"Tool service error {response.status_code} on {endpoint}: {_detail(response)}"
        )
    return response.json()


def render_pdf(payload: dict) -> bytes:
    response = _post("/api/generate-pdf", payload)
    if response.status_code >= 400:
        raise ToolServiceError(f"PDF generation failed: {_detail(response)}")
    return response.content


def is_healthy() -> bool:
    try:
        return httpx.get(f"{config.TOOL_SERVICE_URL}/api/health", timeout=1.5).status_code == 200
    except httpx.HTTPError:
        return False
