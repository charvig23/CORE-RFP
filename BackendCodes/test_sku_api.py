"""Tests for the Flask tool service. Run from this folder:  python -m pytest"""
import pytest

from sku_matching_api import app


@pytest.fixture
def client():
    return app.test_client()


def top_sku(client, query):
    matches = client.post("/api/match-sku", json={"query": query}).get_json()["matches"]
    return matches[0]["sku"] if matches else None


def test_health(client):
    body = client.get("/api/health").get_json()
    assert body["status"] == "healthy" and body["skus_loaded"] == 20


@pytest.mark.parametrize("query, expected_prefix", [
    ("50 laptop computers for employees", "LAP-"),
    ("Network switches for 3 floors (24 port)", "NET-001"),
    ("Wireless access points throughout the office", "NET-003"),
    ("30 wireless mice", "ACC-002"),
    ("Color printer for each floor", "PRN-002"),
    ("IT support and installation services", "SVC-"),
    ("1 central file server for document storage", "SRV-001"),
])
def test_match_finds_the_right_product(client, query, expected_prefix):
    assert top_sku(client, query).startswith(expected_prefix)


def test_match_ignores_quantities_and_plurals(client):
    assert top_sku(client, "laptops") == top_sku(client, "500 laptop")


def test_match_returns_nothing_for_off_catalogue_requirements(client):
    assert client.post("/api/match-sku", json={"query": "exterior weatherproof paint"}).get_json()["matches"] == []


def test_match_respects_top_n_and_validates_input(client):
    body = client.post("/api/match-sku", json={"query": "laptop", "top_n": 2}).get_json()
    assert len(body["matches"]) == 2 and body["matches"][0]["confidence"] >= body["matches"][1]["confidence"]
    assert client.post("/api/match-sku", json={}).status_code == 400
    assert client.post("/api/match-sku", json={"query": "x", "top_n": "abc"}).status_code == 400


def test_pricing_applies_quantities_and_tax(client):
    body = client.post("/api/get-pricing", json={"items": [
        {"sku": "lap-001", "quantity": 50}, {"sku": "NET-001", "quantity": 3}, {"sku": "ZZZ-9"},
    ]}).get_json()
    assert body["subtotal"] == 50 * 1200 + 3 * 450
    assert body["tax"] == round(body["subtotal"] * 0.18, 2)
    assert body["total"] == round(body["subtotal"] + body["tax"], 2)
    assert body["not_found"] == ["ZZZ-9"]
    assert {li["sku"] for li in body["line_items"]} == {"LAP-001", "NET-001"}


def test_pricing_accepts_plain_sku_list_and_merges_duplicates(client):
    assert client.post("/api/get-pricing", json={"skus": ["LAP-002"]}).get_json()["subtotal"] == 650
    merged = client.post("/api/get-pricing", json={"items": [
        {"sku": "ACC-003", "quantity": 2}, {"sku": "ACC-003", "quantity": 3}]}).get_json()
    assert merged["line_items"][0]["quantity"] == 5


def test_pricing_validation(client):
    assert client.post("/api/get-pricing", json={}).status_code == 400


def test_pdf_is_returned_as_a_download_and_survives_special_characters(client):
    pricing = client.post("/api/get-pricing", json={"items": [{"sku": "LAP-001", "quantity": 2}]}).get_json()
    response = client.post("/api/generate-pdf", json={
        "rfp_id": "abc/../123",
        "proposal": {"executive_summary": "R&D <b>& more</b>\nsecond line", "pricing_summary": ["a", "b"]},
        "pricing": pricing,
    })
    assert response.status_code == 200 and response.mimetype == "application/pdf"
    assert response.data.startswith(b"%PDF")
    assert "proposal_abc123.pdf" in response.headers["Content-Disposition"]   # id was sanitised


def test_pdf_requires_a_proposal(client):
    assert client.post("/api/generate-pdf", json={}).status_code == 400
