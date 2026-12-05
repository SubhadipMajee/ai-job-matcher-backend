"""
Tests for AI Job Matcher backend.
Covers matching logic, diff engine, cache operations, and protected routes.
"""

import time
import pytest
from fastapi.testclient import TestClient
from jose import jwt
from api import app
from src.auth import get_current_user, _get_jwks
from src.matcher import match_skills
from src.diff_engine import compute_diff, diff_summary
from src.cache import (
    clear_job_cache,
    set_cached_jobs,
    get_cached_jobs,
    make_job_cache_key,
)

client = TestClient(app)


# ── 1. Unit Tests: Skill Matching ───────────────────────────────────────────

def test_match_skills_full_overlap():
    resume_skills = ["Python", "FastAPI", "Docker"]
    job_skills = ["python", "docker"]
    result = match_skills(resume_skills, job_skills)
    assert result["score"] == 100.0
    assert set(result["matched_skills"]) == {"python", "docker"}
    assert result["missing_skills"] == []


def test_match_skills_partial_overlap():
    resume_skills = ["Python"]
    job_skills = ["Python", "Kubernetes"]
    result = match_skills(resume_skills, job_skills)
    assert result["score"] == 50.0
    assert result["matched_skills"] == ["python"]
    assert result["missing_skills"] == ["kubernetes"]


def test_match_skills_zero_overlap():
    resume_skills = ["Ruby"]
    job_skills = ["Go", "Rust"]
    result = match_skills(resume_skills, job_skills)
    assert result["score"] == 0.0
    assert len(result["missing_skills"]) == 2


# ── 2. Unit Tests: Diff Engine ──────────────────────────────────────────────

def test_diff_engine_identical():
    text = "Software Engineer\nPython, FastAPI"
    chunks = compute_diff(text, text)
    summary = diff_summary(chunks)
    assert summary["lines_added"] == 0
    assert summary["lines_removed"] == 0
    assert summary["lines_unchanged"] == 2


def test_diff_engine_modified():
    orig = "Python Developer\nAWS"
    tailored = "Senior Python Developer\nAWS, Docker"
    chunks = compute_diff(orig, tailored)
    summary = diff_summary(chunks)
    assert summary["lines_added"] > 0
    assert summary["lines_removed"] > 0


# ── 3. Unit Tests: TTL Cache ────────────────────────────────────────────────

def test_job_cache_lifecycle():
    clear_job_cache()
    key = make_job_cache_key("python developer", "remote")
    assert get_cached_jobs(key) is None

    mock_jobs = [{"title": "Python Dev", "company": "Acme"}]
    set_cached_jobs(key, mock_jobs)
    assert get_cached_jobs(key) == mock_jobs

    clear_job_cache()
    assert get_cached_jobs(key) is None


# ── 4. API Integration & Auth Tests ─────────────────────────────────────────

@pytest.fixture
def authed_client():
    app.dependency_overrides[get_current_user] = lambda: {
        "sub": "test-user-123",
        "email": "test@example.com",
        "aud": "authenticated",
    }
    yield client
    app.dependency_overrides.clear()


def test_endpoint_health_public():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_endpoint_cache_info(authed_client):
    response = authed_client.get("/cache/info")
    assert response.status_code == 200
    data = response.json()
    assert "cached_queries_count" in data


def test_endpoint_match(authed_client):
    response = authed_client.post(
        "/match",
        data={
            "resume_skills": '["Python", "FastAPI"]',
            "job_skills": '["Python", "React"]',
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["score"] == 50.0
    assert "python" in data["matched_skills"]
    assert data["match_score"] == 50.0


def test_endpoint_match_with_job_description(authed_client, monkeypatch):
    monkeypatch.setattr("api.extract_skills", lambda desc, source: ["python", "react"])
    response = authed_client.post(
        "/match",
        data={
            "resume_skills": '["Python", "FastAPI"]',
            "job_description": "We need Python and React",
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["score"] == 50.0
    assert "python" in data["matched_skills"]
    assert data["match_score"] == 50.0


def test_endpoint_diff_resume(authed_client):
    response = authed_client.post(
        "/diff-resume",
        data={
            "original_text": "Skill: Python",
            "tailored_text": "Skill: Python, FastAPI",
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert "diff" in data
    assert "summary" in data


@pytest.mark.parametrize("method,path,kwargs", [
    ("GET", "/resume", {}),
    ("GET", "/tracker", {}),
    ("GET", "/searches", {}),
    ("GET", "/jobs/saved", {}),
    ("GET", "/cache/info", {}),
    ("POST", "/cache/clear", {}),
    ("POST", "/fetch-jobs", {"data": {"job_role": "developer"}}),
    ("POST", "/match", {"data": {"resume_skills": '["Python"]', "job_skills": '["Python"]'}}),
    ("POST", "/job-skills", {"data": {"job_description": "Python"}}),
    ("POST", "/optimize-resume", {"data": {"resume_text": "dev", "missing_skills": '["AWS"]'}}),
    ("POST", "/generate-email", {"data": {"resume_text": "dev", "job_title": "SWE", "company": "Acme"}}),
    ("POST", "/ats-score", {"data": {"resume_text": "dev", "job_description": "Python"}}),
    ("POST", "/skill-roadmap", {"data": {"missing_skills": '["AWS"]'}}),
    ("POST", "/tailor-resume", {"data": {"resume_text": "dev", "job_description": "Python"}}),
    ("POST", "/diff-resume", {"data": {"original_text": "a", "tailored_text": "b"}}),
    ("POST", "/semantic-match", {"data": {"resume_skills": '["Python"]', "job_description": "Python"}}),
    ("POST", "/interview-prep", {"data": {"resume_text": "dev", "job_description": "Python"}}),
    ("POST", "/apply-pack", {"data": {"resume_text": "dev", "job_title": "SWE", "company": "Acme", "job_description": "Python"}}),
])
def test_all_protected_endpoints_reject_unauthenticated(method, path, kwargs):
    app.dependency_overrides.clear()
    response = client.request(method, path, **kwargs)
    assert response.status_code == 401


def test_parse_resume_rejects_unauthenticated():
    app.dependency_overrides.clear()
    response = client.post("/parse-resume", files={"file": ("resume.pdf", b"%PDF-1.4", "application/pdf")})
    assert response.status_code == 401


def test_expired_and_invalid_tokens_rejected(monkeypatch):
    app.dependency_overrides.clear()
    secret = "test-secret-key"
    mock_jwks = {"keys": [{"kid": "test-kid", "kty": "oct", "k": "dGVzdC1zZWNyZXQta2V5"}]}
    monkeypatch.setattr("src.auth._get_jwks", lambda: mock_jwks)

    # 1. Completely malformed token
    r_bad = client.get("/cache/info", headers={"Authorization": "Bearer not-a-jwt"})
    assert r_bad.status_code == 401

    # 2. Expired token
    expired_token = jwt.encode(
        {"sub": "u1", "aud": "authenticated", "exp": int(time.time()) - 60},
        secret,
        algorithm="HS256",
        headers={"kid": "test-kid"},
    )
    r_exp = client.get("/cache/info", headers={"Authorization": f"Bearer {expired_token}"})
    assert r_exp.status_code == 401

    # 3. Wrong audience
    wrong_aud_token = jwt.encode(
        {"sub": "u1", "aud": "anon", "exp": int(time.time()) + 300},
        secret,
        algorithm="HS256",
        headers={"kid": "test-kid"},
    )
    r_aud = client.get("/cache/info", headers={"Authorization": f"Bearer {wrong_aud_token}"})
    assert r_aud.status_code == 401


def test_valid_token_accepted_end_to_end(monkeypatch):
    app.dependency_overrides.clear()
    secret = "test-secret-key"
    mock_jwks = {"keys": [{"kid": "test-kid", "kty": "oct", "k": "dGVzdC1zZWNyZXQta2V5"}]}
    monkeypatch.setattr("src.auth._get_jwks", lambda: mock_jwks)

    valid_token = jwt.encode(
        {"sub": "u1", "email": "user@example.com", "aud": "authenticated", "exp": int(time.time()) + 300},
        secret,
        algorithm="HS256",
        headers={"kid": "test-kid"},
    )
    r_ok = client.get("/cache/info", headers={"Authorization": f"Bearer {valid_token}"})
    assert r_ok.status_code == 200
    assert "cached_queries_count" in r_ok.json()


def test_jwks_refresh_on_unknown_kid(monkeypatch):
    app.dependency_overrides.clear()
    secret = "test-secret-key"
    calls = {"count": 0}

    def fake_get_jwks():
        calls["count"] += 1
        if calls["count"] == 1:
            return {"keys": [{"kid": "old-kid", "kty": "oct", "k": "dGVzdC1zZWNyZXQta2V5"}]}
        return {"keys": [{"kid": "new-kid", "kty": "oct", "k": "dGVzdC1zZWNyZXQta2V5"}]}

    fake_get_jwks.cache_clear = lambda: None
    monkeypatch.setattr("src.auth._get_jwks", fake_get_jwks)

    token = jwt.encode(
        {"sub": "u1", "aud": "authenticated", "exp": int(time.time()) + 300},
        secret,
        algorithm="HS256",
        headers={"kid": "new-kid"},
    )
    r_ok = client.get("/cache/info", headers={"Authorization": f"Bearer {token}"})
    assert r_ok.status_code == 200
    assert calls["count"] == 2


def test_endpoint_digest_without_secret():
    # Should reject with 401 when X-Digest-Secret is missing
    response = client.post("/run-digest")
    assert response.status_code == 401
