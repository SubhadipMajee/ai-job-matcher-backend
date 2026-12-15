"""
Tests for AI Job Matcher backend.
Covers matching logic, diff engine, cache operations, and protected routes.
"""

import io
import time
import zipfile
import pdfplumber
import pytest
from docx import Document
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


def test_unhandled_exception_returns_cors_json_500(authed_client, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("api.get_applications", boom)
    monkeypatch.setattr("api.DEBUG", False)
    no_raise_client = TestClient(app, raise_server_exceptions=False)
    response = no_raise_client.get(
        "/tracker",
        headers={"Origin": "https://ai-job-matcher-frontend-ten.vercel.app"},
    )
    assert response.status_code == 500
    assert response.headers.get("access-control-allow-origin") == "https://ai-job-matcher-frontend-ten.vercel.app"
    assert "boom" not in response.json()["detail"]
    assert "Internal server error" in response.json()["detail"]

    evil_response = no_raise_client.get(
        "/tracker",
        headers={"Origin": "https://evil.example.com"},
    )
    assert evil_response.status_code == 500
    assert "access-control-allow-origin" not in evil_response.headers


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
    ("POST", "/export-resume", {"data": {"resume_text": "## Dev", "format": "pdf"}}),
])
def test_all_protected_endpoints_reject_unauthenticated(method, path, kwargs):
    app.dependency_overrides.clear()
    response = client.request(method, path, **kwargs)
    assert response.status_code == 401


def test_parse_resume_rejects_unauthenticated():
    app.dependency_overrides.clear()
    response = client.post("/parse-resume", files={"file": ("resume.pdf", b"%PDF-1.4", "application/pdf")})
    assert response.status_code == 401


def test_parse_resume_rejects_scanned_pdf(authed_client, monkeypatch):
    monkeypatch.setattr("api.extract_text_from_pdf", lambda path: "   ")
    response = authed_client.post(
        "/parse-resume",
        files={"file": ("scanned.pdf", b"%PDF-1.4", "application/pdf")},
    )
    assert response.status_code == 422
    assert "scanned PDF" in response.json()["detail"]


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


def test_endpoint_export_resume_pdf(authed_client):
    sample = "## Alex Rivera\nalex@example.com\n\n### Experience\n- Built **FastAPI** services.\n"
    response = authed_client.post(
        "/export-resume",
        data={
            "resume_text": sample,
            "format": "pdf",
            "company": "Acme Corp",
            "job_title": "Backend Engineer",
        },
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert 'filename="Acme_Corp_Backend_Engineer_Resume.pdf"' in response.headers["content-disposition"]
    assert response.content.startswith(b"%PDF-")

    with pdfplumber.open(io.BytesIO(response.content)) as pdf:
        extracted = "\n".join(page.extract_text() or "" for page in pdf.pages)
    assert "Alex Rivera" in extracted
    assert "FastAPI" in extracted


def test_endpoint_export_resume_docx(authed_client):
    sample = "## Alex Rivera\nalex@example.com\n\n### Skills\nPython, FastAPI\n"
    response = authed_client.post(
        "/export-resume",
        data={"resume_text": sample, "format": "docx"},
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert 'filename="Tailored_Resume.docx"' in response.headers["content-disposition"]

    with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
        assert "word/document.xml" in zf.namelist()
    doc = Document(io.BytesIO(response.content))
    assert any("Alex Rivera" in p.text for p in doc.paragraphs)


@pytest.mark.parametrize(
    "payload",
    [
        {"resume_text": "   ", "format": "pdf"},
        {"resume_text": "## Alex Rivera", "format": "txt"},
    ],
)
def test_endpoint_export_resume_validation_errors(authed_client, payload):
    response = authed_client.post("/export-resume", data=payload)
    assert response.status_code == 400


def test_supabase_client_forwards_user_jwt_for_publishable_key(monkeypatch):
    from src import supabase_client

    captured = {}

    def fake_create_client(url, key, options=None):
        captured["url"] = url
        captured["key"] = key
        captured["options"] = options
        return "mock-client"

    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "sb_publishable_test_key")
    monkeypatch.setattr(supabase_client, "create_client", fake_create_client)

    res = supabase_client._client(access_token="user-jwt-123")
    assert res == "mock-client"
    assert captured["options"] is not None
    assert captured["options"].headers["Authorization"] == "Bearer user-jwt-123"


def test_supabase_client_skips_user_jwt_override_for_secret_key(monkeypatch):
    from src import supabase_client

    captured = {}

    def fake_create_client(url, key, options=None):
        captured["options"] = options
        return "mock-client"

    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "sb_secret_test_key")
    monkeypatch.setattr(supabase_client, "create_client", fake_create_client)

    res = supabase_client._client(access_token="user-jwt-123")
    assert res == "mock-client"
    assert captured["options"] is None


def test_endpoint_tracker_passes_access_token(monkeypatch):
    app.dependency_overrides[get_current_user] = lambda: {
        "sub": "test-user-123",
        "email": "test@example.com",
        "aud": "authenticated",
        "_access_token": "user-jwt-abc",
    }
    captured = {}

    def fake_create_application(**kwargs):
        captured.update(kwargs)
        return {"id": "app-1", "job_id": kwargs["job_id"], "stage": kwargs["stage"]}

    monkeypatch.setattr("api.create_application", fake_create_application)
    try:
        response = client.post(
            "/tracker",
            json={
                "job_id": "python-dev|acme",
                "title": "Python Dev",
                "company": "Acme",
                "stage": "saved",
            },
        )
        assert response.status_code == 200
        assert captured["access_token"] == "user-jwt-abc"
    finally:
        app.dependency_overrides.clear()


def test_digest_preferences_validation_and_double_opt_in(authed_client, monkeypatch):
    monkeypatch.setattr("api.get_user_digest_settings", lambda email, access_token=None: None)

    # Reject invalid email
    r_bad_email = authed_client.post(
        "/digest",
        json={"email": "not-an-email", "roles": ["Full Stack Developer"], "skills": ["Python"]},
    )
    assert r_bad_email.status_code == 400

    # Reject missing skills when keyword_only is False
    r_no_skills = authed_client.post(
        "/digest",
        json={"email": "test@example.com", "roles": ["Full Stack Developer"], "skills": [], "keyword_only": False},
    )
    assert r_no_skills.status_code == 400

    # Valid save with keyword_only=True sends verification email and normalizes roles
    captured_upsert = {}
    captured_verify = {}

    def fake_upsert(lookup_email, payload, access_token=None):
        captured_upsert.update(payload)
        return ({**payload, "id": "dig-1"}, False)

    def fake_send_verify(to_email, verify_url):
        captured_verify["to"] = to_email
        captured_verify["url"] = verify_url
        return True

    monkeypatch.setattr("api.upsert_user_digest_settings", fake_upsert)
    monkeypatch.setattr("api.send_verification_email", fake_send_verify)

    r_ok = authed_client.post(
        "/digest",
        json={
            "email": "test@example.com",
            "roles": ["  full stack developer ", "FULL STACK DEVELOPER", "backend engineer"],
            "location": "Remote",
            "min_score": 40,
            "skills": [],
            "keyword_only": True,
            "timezone": "Asia/Kolkata",
        },
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["verification_email_sent"] is True
    assert body["setting"]["verified"] is False
    assert body["setting"]["roles"] == ["Full Stack Developer", "Backend Engineer"]
    assert captured_upsert["delivery_time_utc"] == "07:00"
    assert "/digest/verify?token=" in captured_verify["url"]


def test_digest_test_requires_verified_and_sends(authed_client, monkeypatch):
    monkeypatch.setattr(
        "api.get_user_digest_settings",
        lambda email, access_token=None: {"id": "d1", "email": "test@example.com", "verified": False},
    )
    r_unverified = authed_client.post("/digest/test")
    assert r_unverified.status_code == 400

    sent_payload = {}
    monkeypatch.setattr(
        "api.get_user_digest_settings",
        lambda email, access_token=None: {
            "id": "d1",
            "email": "test@example.com",
            "job_query": "Backend Engineer",
            "location": "Remote",
            "min_score": 40,
            "verified": True,
            "unsubscribe_token": "unsub-123",
        },
    )
    monkeypatch.setattr(
        "api.send_digest_email",
        lambda to_email, jobs, unsubscribe_url="", is_test=False: sent_payload.update(
            {"to": to_email, "jobs": jobs, "unsub": unsubscribe_url, "is_test": is_test}
        ) or True,
    )
    r_ok = authed_client.post("/digest/test")
    assert r_ok.status_code == 200
    assert sent_payload["is_test"] is True
    assert "token=unsub-123" in sent_payload["unsub"]


def test_digest_verify_unsubscribe_and_delete(authed_client, monkeypatch):
    monkeypatch.setattr("api.verify_digest_by_token", lambda tok: {"id": "d1"} if tok == "good" else None)
    assert client.get("/digest/verify?token=good").status_code == 200
    assert client.get("/digest/verify?token=bad").status_code == 400

    monkeypatch.setattr("api.unsubscribe_digest_by_token", lambda tok: {"id": "d1"} if tok == "u1" else None)
    assert client.get("/digest/unsubscribe?token=u1").status_code == 200
    assert client.get("/digest/unsubscribe?token=nope").status_code == 404

    deleted = {}
    monkeypatch.setattr(
        "api.delete_user_digest_settings",
        lambda email, access_token=None: deleted.setdefault("email", email),
    )
    r_del = authed_client.delete("/digest")
    assert r_del.status_code == 200
    assert deleted["email"] == "test@example.com"


def test_digest_keyword_only_matching(monkeypatch):
    from src.digest import get_matched_jobs

    monkeypatch.setattr(
        "src.digest.fetch_jobs",
        lambda role, location="", num_results=10: [
            {
                "title": "Senior Backend Engineer",
                "company": "Acme",
                "description": "Looking for a Backend Engineer building Python APIs.",
                "link": "https://example.com/1",
                "location": "Remote",
            }
        ],
    )
    matches = get_matched_jobs(
        skills=[],
        job_query="Backend Engineer",
        location="Remote",
        min_score=50,
        keyword_only=True,
    )
    assert len(matches) == 1
    assert matches[0]["score"] == 100


def test_parse_resume_validation_guards(authed_client):
    r_type = authed_client.post(
        "/parse-resume",
        files={"file": ("malware.exe", b"MZ\x90\x00", "application/octet-stream")},
    )
    assert r_type.status_code == 400

    r_sig = authed_client.post(
        "/parse-resume",
        files={"file": ("fake.pdf", b"not-a-pdf-header", "application/pdf")},
    )
    assert r_sig.status_code == 400

    oversized = b"%PDF-" + (b"0" * (5 * 1024 * 1024 + 32))
    r_big = authed_client.post(
        "/parse-resume",
        files={"file": ("big.pdf", oversized, "application/pdf")},
    )
    assert r_big.status_code == 413


def test_cache_clear_requires_admin_secret(authed_client, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "top-secret-123")
    r_forbidden = authed_client.post("/cache/clear")
    assert r_forbidden.status_code == 403

    r_ok = authed_client.post("/cache/clear", headers={"X-Admin-Secret": "top-secret-123"})
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "cache cleared"


def test_job_scraper_dedup_expiration_and_link_validation(monkeypatch):
    import datetime
    from src import job_scraper

    clear_job_cache()
    now = datetime.datetime.now(datetime.timezone.utc)
    fresh_iso = (now - datetime.timedelta(days=2)).isoformat().replace("+00:00", "Z")
    stale_iso = (now - datetime.timedelta(days=45)).isoformat().replace("+00:00", "Z")
    expired_iso = (now - datetime.timedelta(days=1)).isoformat().replace("+00:00", "Z")

    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "data": [
                    {
                        "job_id": "j1",
                        "job_title": "Backend Engineer",
                        "employer_name": "Acme",
                        "job_description": "Python FastAPI",
                        "job_apply_link": "https://acme.example.com/jobs/1",
                        "job_posted_at_datetime_utc": fresh_iso,
                    },
                    {
                        "job_id": "j1-dup",
                        "job_title": "Backend Engineer",
                        "employer_name": "Acme",
                        "job_description": "Duplicate listing",
                        "job_apply_link": "https://acme.example.com/jobs/1-dup",
                        "job_posted_at_datetime_utc": fresh_iso,
                    },
                    {
                        "job_id": "j-expired",
                        "job_title": "Old Role",
                        "employer_name": "Beta",
                        "job_description": "Python",
                        "job_apply_link": "https://beta.example.com/jobs/2",
                        "job_posted_at_datetime_utc": fresh_iso,
                        "job_offer_expiration_datetime_utc": expired_iso,
                    },
                    {
                        "job_id": "j-stale",
                        "job_title": "Stale Role",
                        "employer_name": "Gamma",
                        "job_description": "Python",
                        "job_apply_link": "https://gamma.example.com/jobs/3",
                        "job_posted_at_datetime_utc": stale_iso,
                    },
                    {
                        "job_id": "j-badlink",
                        "job_title": "No Link Engineer",
                        "employer_name": "Delta",
                        "job_description": "Python",
                        "job_apply_link": "#",
                        "job_posted_at_datetime_utc": fresh_iso,
                    },
                ]
            }

    monkeypatch.setenv("JSEARCH_API_KEY", "test-key")
    monkeypatch.setattr(job_scraper.requests, "get", lambda *a, **kw: FakeResp())

    jobs = job_scraper.fetch_jobs("Backend Engineer", location="Remote", resume_skills=["Python"])
    assert len(jobs) == 2
    by_id = {j["job_id"]: j for j in jobs}
    assert "j1" in by_id and by_id["j1"]["has_valid_link"] is True
    assert "j-badlink" in by_id and by_id["j-badlink"]["has_valid_link"] is False
    assert by_id["j-badlink"]["link"] == ""


def test_job_report_feedback_and_dpdp_delete_routes(authed_client, monkeypatch):
    monkeypatch.setattr("api.create_job_report", lambda **kw: kw)
    r_bad = authed_client.post(
        "/jobs/report",
        json={"job_id": "j1", "title": "Dev", "company": "Acme", "reason": "invalid_reason"},
    )
    assert r_bad.status_code == 400

    r_rep = authed_client.post(
        "/jobs/report",
        json={"job_id": "j1", "title": "Dev", "company": "Acme", "reason": "scam_or_fake"},
    )
    assert r_rep.status_code == 200
    assert r_rep.json()["status"] == "reported"

    monkeypatch.setattr("api.create_feedback", lambda **kw: kw)
    monkeypatch.setattr("api.send_feedback_email", lambda *a, **kw: False)
    r_fb_short = authed_client.post("/feedback", json={"category": "bug", "message": "hi"})
    assert r_fb_short.status_code == 400

    r_fb_ok = authed_client.post(
        "/feedback",
        json={"category": "bug", "message": "Filters look great on mobile."},
    )
    assert r_fb_ok.status_code == 200
    assert r_fb_ok.json()["status"] == "received"

    monkeypatch.setattr("api.delete_resume", lambda *a, **kw: None)
    assert authed_client.delete("/resume").status_code == 200

    monkeypatch.setattr(
        "api.delete_user_account_data",
        lambda *a, **kw: {"data_deleted": True, "auth_user_deleted": True},
    )
    r_acc = authed_client.delete("/account")
    assert r_acc.status_code == 200
    assert r_acc.json()["data_deleted"] is True
