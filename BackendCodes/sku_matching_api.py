"""
CORE-RFP tool service (Flask, port 8080).

Stateless helpers that the FastAPI orchestrator calls:
  GET  /api/health        service status + catalogue size
  POST /api/match-sku     rank catalogue products for one requirement
  POST /api/get-pricing   price a list of {sku, quantity} items
  POST /api/generate-pdf  render an approved proposal as a PDF download
"""
import io
import os
import re
from datetime import date
from difflib import SequenceMatcher
from xml.sax.saxutils import escape

import pandas as pd
from flask import Flask, jsonify, request, send_file
from flask_cors import CORS

app = Flask(__name__)
CORS(app)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TAX_RATE = float(os.getenv("TAX_RATE", "0.18"))
CURRENCY = "USD"

# --------------------------------------------------------------------------
# Catalogue
# --------------------------------------------------------------------------
REQUIRED_SKU_COLUMNS = {"sku", "product_name", "category", "description", "tags"}
REQUIRED_PRICE_COLUMNS = {"sku", "unit_price"}


def load_catalogue() -> pd.DataFrame:
    sku_df = pd.read_csv(os.path.join(BASE_DIR, "sku_master.csv"))
    pricing_df = pd.read_csv(os.path.join(BASE_DIR, "pricing.csv"))

    missing = (REQUIRED_SKU_COLUMNS - set(sku_df.columns)) | (
        REQUIRED_PRICE_COLUMNS - set(pricing_df.columns)
    )
    if missing:
        raise ValueError(f"Catalogue CSV is missing columns: {sorted(missing)}")

    merged = sku_df.merge(pricing_df[["sku", "unit_price"]], on="sku", how="left")
    merged["unit_price"] = merged["unit_price"].fillna(0).astype(float)
    merged["sku"] = merged["sku"].astype(str).str.strip().str.upper()
    return merged


df = load_catalogue()
print(f"✓ Loaded {len(df)} SKU records from CSV")

# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------
# Words that describe the situation, not the product. Leaving them in the query
# lowers the score of every product equally, so we drop them.
NOISE_WORDS = {
    "a", "an", "the", "for", "of", "and", "or", "to", "with", "in", "on", "at",
    "by", "per", "each", "all", "our", "your", "new", "unit", "units", "pcs",
    "piece", "pieces", "need", "needs", "needed", "required", "require",
    "including", "include", "total", "supply", "provide", "central", "one",
    "employee", "employees", "staff", "team", "user", "users", "member",
    "members", "student", "students", "floor", "floors", "department",
    "departments", "location", "locations", "store", "stores", "lab", "labs",
    "room", "rooms", "year", "years", "month", "months",
}
IRREGULAR_PLURALS = {"mice": "mouse"}


def normalize(text) -> str:
    text = str(text).lower()
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def stem(token: str) -> str:
    """Tiny plural handler: laptops -> laptop, switches -> switch."""
    if token in IRREGULAR_PLURALS:
        return IRREGULAR_PLURALS[token]
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 4 and token.endswith(("ches", "shes", "xes", "sses")):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
        return token[:-1]
    return token


def tokenize(text, is_query: bool = False) -> list:
    tokens = []
    for tok in normalize(text).split():
        if is_query and (tok in NOISE_WORDS or tok.isdigit()):
            continue  # quantities like "50" say how many, not what
        tokens.append(stem(tok))
    return tokens


df["search_tokens"] = (
    df["product_name"] + " " + df["description"] + " " + df["category"] + " " + df["tags"]
).apply(lambda t: set(tokenize(t)))
df["name_norm"] = df["product_name"].apply(lambda t: " ".join(tokenize(t)))


def score_match(query: str, search_tokens: set, name_norm: str) -> float:
    """70% word overlap + 30% fuzzy similarity to the product name (0..1)."""
    query_tokens = tokenize(query, is_query=True)
    if not query_tokens:
        return 0.0
    q_set = set(query_tokens)
    token_score = len(q_set & search_tokens) / len(q_set)
    fuzzy_score = SequenceMatcher(None, " ".join(query_tokens), name_norm).ratio()
    return (token_score * 0.7) + (fuzzy_score * 0.3)


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "healthy", "skus_loaded": int(len(df))})


@app.route("/api/match-sku", methods=["POST"])
def match_sku():
    data = request.get_json(silent=True) or {}
    query = str(data.get("query", "")).strip()
    if not query:
        return jsonify({"error": "query is required"}), 400

    try:
        top_n = max(1, min(int(data.get("top_n", 3)), 10))
        threshold = float(data.get("threshold", 0.3))
    except (TypeError, ValueError):
        return jsonify({"error": "top_n must be an integer and threshold a number"}), 400

    matches = []
    for row in df.itertuples():
        score = score_match(query, row.search_tokens, row.name_norm)
        if score >= threshold:
            matches.append({
                "sku": row.sku,
                "product_name": row.product_name,
                "category": row.category,
                "unit_price": float(row.unit_price),
                "confidence": round(score * 100, 1),
            })

    matches.sort(key=lambda m: m["confidence"], reverse=True)
    matches = matches[:top_n]
    return jsonify({"query": query, "matches": matches, "total_found": len(matches)})


@app.route("/api/get-pricing", methods=["POST"])
def get_pricing():
    data = request.get_json(silent=True) or {}

    # Preferred: {"items": [{"sku": "LAP-001", "quantity": 50}]}
    # Also accepted: {"skus": ["LAP-001", ...]} (quantity 1 each)
    items = data.get("items")
    if items is None:
        items = [{"sku": s, "quantity": 1} for s in data.get("skus", [])]
    if not items:
        return jsonify({"error": "provide 'items' [{sku, quantity}] or 'skus' [...]"}), 400

    quantities = {}
    for item in items:
        if isinstance(item, str):
            item = {"sku": item}
        sku_code = str(item.get("sku", "")).strip().upper()
        if not sku_code:
            continue
        try:
            qty = max(1, int(item.get("quantity", 1)))
        except (TypeError, ValueError):
            qty = 1
        quantities[sku_code] = quantities.get(sku_code, 0) + qty

    line_items, not_found = [], []
    subtotal = 0.0
    for sku_code, qty in quantities.items():
        match = df[df["sku"] == sku_code]
        if match.empty:
            not_found.append(sku_code)
            continue
        row = match.iloc[0]
        unit_price = float(row["unit_price"])
        line_total = round(unit_price * qty, 2)
        subtotal += line_total
        line_items.append({
            "sku": sku_code,
            "product_name": str(row["product_name"]),
            "quantity": qty,
            "unit_price": unit_price,
            "total": line_total,
        })

    subtotal = round(subtotal, 2)
    tax = round(subtotal * TAX_RATE, 2)
    return jsonify({
        "line_items": line_items,
        "not_found": not_found,
        "subtotal": subtotal,
        "tax_rate": TAX_RATE,
        "tax": tax,
        "total": round(subtotal + tax, 2),
        "currency": CURRENCY,
    })


PROPOSAL_SECTIONS = [
    ("Executive Summary", "executive_summary"),
    ("Company Introduction", "company_introduction"),
    ("Understanding of Requirements", "understanding_of_requirements"),
    ("Proposed Solution", "proposed_solution"),
    ("Technical Approach", "technical_approach"),
    ("Pricing Summary", "pricing_summary"),
    ("Timeline", "timeline"),
    ("Terms and Conditions", "terms_and_conditions"),
    ("Conclusion", "conclusion"),
]


def to_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(f"- {to_text(v)}" for v in value)
    if isinstance(value, dict):
        return "\n".join(f"{k.replace('_', ' ').title()}: {to_text(v)}" for k, v in value.items())
    return str(value)


def as_paragraph_markup(text: str) -> str:
    """ReportLab paragraphs parse XML-like markup, so escape user text first."""
    return escape(text).replace("\n", "<br/>")


@app.route("/api/generate-pdf", methods=["POST"])
def generate_pdf():
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    data = request.get_json(silent=True) or {}
    proposal = data.get("proposal")
    if not isinstance(proposal, dict) or not proposal:
        return jsonify({"error": "proposal (object) is required"}), 400

    rfp_id = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("rfp_id", "unknown"))) or "unknown"
    title = str(data.get("title") or "Business Proposal")
    pricing = data.get("pricing") if isinstance(data.get("pricing"), dict) else None

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=letter, title=title)
    styles = getSampleStyleSheet()
    story = [
        Paragraph(escape(title), styles["Title"]),
        Paragraph(f"Prepared on {date.today():%d %B %Y}", styles["Normal"]),
        Spacer(1, 18),
    ]

    for heading, key in PROPOSAL_SECTIONS:
        content = to_text(proposal.get(key)).strip()
        if not content:
            continue
        story.append(Paragraph(heading, styles["Heading2"]))
        story.append(Paragraph(as_paragraph_markup(content), styles["Normal"]))
        story.append(Spacer(1, 10))

        # Put the real catalogue pricing table right after the pricing summary.
        if key == "pricing_summary" and pricing and pricing.get("line_items"):
            cur = pricing.get("currency", CURRENCY)
            rows = [["SKU", "Product", "Qty", f"Unit ({cur})", f"Total ({cur})"]]
            for li in pricing["line_items"]:
                rows.append([
                    li.get("sku", ""), li.get("product_name", ""), li.get("quantity", ""),
                    f"{float(li.get('unit_price', 0)):,.2f}", f"{float(li.get('total', 0)):,.2f}",
                ])
            rows.append(["", "", "", "Subtotal", f"{float(pricing.get('subtotal', 0)):,.2f}"])
            rows.append(["", "", "", f"Tax ({float(pricing.get('tax_rate', TAX_RATE)):.0%})",
                         f"{float(pricing.get('tax', 0)):,.2f}"])
            rows.append(["", "", "", "Total", f"{float(pricing.get('total', 0)):,.2f}"])
            table = Table(rows, repeatRows=1)
            table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1a1a2e")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -4), 0.25, colors.lightgrey),
                ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("FONTNAME", (3, -1), (-1, -1), "Helvetica-Bold"),
            ]))
            story.extend([table, Spacer(1, 14)])

    doc.build(story)
    buffer.seek(0)
    return send_file(
        buffer, mimetype="application/pdf", as_attachment=True,
        download_name=f"proposal_{rfp_id}.pdf",
    )


if __name__ == "__main__":
    print("Starting Flask tool service on port 8080...")
    app.run(host="127.0.0.1", port=8080, debug=True)
