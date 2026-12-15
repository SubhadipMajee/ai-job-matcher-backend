from fastapi import FastAPI, UploadFile, File, Form, Header, HTTPException, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, HTMLResponse
try:
    from slowapi import Limiter, _rate_limit_exceeded_handler
    from slowapi.util import get_remote_address
    from slowapi.errors import RateLimitExceeded
    has_slowapi = True
except ImportError:
    has_slowapi = False

import shutil, os, json, tempfile, re, secrets, logging, uuid, html

try:
    import sentry_sdk
except ImportError:
    sentry_sdk = None

from src.resume_parser import extract_text_from_pdf
from src.job_scraper import fetch_jobs, JobFetchError
from src.skill_extractor import extract_skills, ats_score, skill_roadmap
from src.matcher import match_skills
from src.resume_optimizer import optimize_resume, tailor_resume
from src.email_generator import generate_email
from src.digest import get_matched_jobs, parse_role_queries
from src.supabase_client import (
    get_active_settings,
    get_sent_job_ids,
    insert_sent_jobs,
    get_user_digest_settings,
    upsert_user_digest_settings,
    delete_user_digest_settings,
    verify_digest_by_token,
    unsubscribe_digest_by_token,
    record_digest_sent,
)
from src.digest_emailer import (
    send_digest_email,
    send_verification_email,
    send_feedback_email,
    is_email_configured,
)
from src.auth import get_current_user
from src.user_store import (
    save_resume, get_resume, delete_resume,
    save_search, get_searches, delete_search,
    save_job, get_saved_jobs, delete_saved_job,
    create_job_report, get_user_reported_job_ids,
    create_feedback, delete_user_account_data,
)
from src.tracker_store import (
    create_application, get_applications,
    update_application, delete_application,
)
from src.diff_engine import compute_diff, diff_summary
from src.semantic_matcher import match_skills_semantic
from src.interview_prep import generate_interview_prep
from src.assisted_apply import generate_apply_pack
from src.cache import get_cache_info, clear_job_cache
from src.resume_exporter import (
    build_export_filename,
    export_resume_docx,
    export_resume_pdf,
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("job_matcher.api")

DEBUG = os.getenv("DEBUG", "false").lower() == "true"
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://ai-job-matcher-frontend-ten.vercel.app").strip().rstrip("/")
_DEFAULT_ORIGINS = f"{FRONTEND_URL},http://localhost:5173,http://127.0.0.1:5173,http://localhost:4173"
ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.getenv("ALLOWED_ORIGINS", _DEFAULT_ORIGINS).split(",")
    if origin.strip()
]

_SENTRY_DSN = os.getenv("SENTRY_DSN", "").strip()
if _SENTRY_DSN and sentry_sdk is not None:
    sentry_sdk.init(
        dsn=_SENTRY_DSN,
        environment=os.getenv("ENVIRONMENT", "production"),
        traces_sample_rate=float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.1")),
    )

MAX_RESUME_BYTES = 5 * 1024 * 1024  # 5 MB

app = FastAPI(
    title="AI Job Matcher API",
    version="2.0.0",
    docs_url="/docs" if DEBUG else None,
    redoc_url="/redoc" if DEBUG else None,
)

if has_slowapi:
    limiter = Limiter(key_func=get_remote_address)
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


def _rate_limit(rule: str):
    """Apply slowapi rate limit decorator when slowapi is installed."""
    return limiter.limit(rule) if has_slowapi else (lambda fn: fn)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Digest-Secret", "X-Admin-Secret"],
)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Log unhandled errors safely and return CORS-compliant JSON without leaking stack details in prod."""
    error_id = uuid.uuid4().hex[:8]
    logger.exception("Unhandled error [%s] on %s %s", error_id, request.method, request.url.path)
    if _SENTRY_DSN and sentry_sdk is not None:
        sentry_sdk.capture_exception(exc)

    origin = (request.headers.get("origin") or "").rstrip("/")
    headers = {"Access-Control-Allow-Origin": origin} if origin in ALLOWED_ORIGINS else {}
    detail = (
        f"Internal server error ({error_id}): {type(exc).__name__}: {exc}"
        if DEBUG
        else f"Internal server error (ref: {error_id}). Please try again."
    )
    return JSONResponse(status_code=500, content={"detail": detail}, headers=headers)

@app.get("/health")
async def health_check():
    return {"status": "ok"}

@app.post("/parse-resume")
@_rate_limit("10/minute")
async def parse_resume(
    request: Request,
    file: UploadFile = File(...),
    user: dict = Depends(get_current_user),
):
    filename = (file.filename or "").lower()
    content_type = (file.content_type or "").lower()
    if not filename.endswith(".pdf") and content_type != "application/pdf":
        raise HTTPException(status_code=400, detail="Only PDF files are accepted.")

    tmp_path = None
    try:
        total_bytes = 0
        first_chunk = True
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
            tmp_path = tmp.name
            while True:
                chunk = await file.read(64 * 1024)
                if not chunk:
                    break
                if first_chunk:
                    if not chunk.startswith(b"%PDF-"):
                        raise HTTPException(status_code=400, detail="Invalid PDF file signature.")
                    first_chunk = False
                total_bytes += len(chunk)
                if total_bytes > MAX_RESUME_BYTES:
                    raise HTTPException(status_code=413, detail="Resume PDF exceeds the 5 MB size limit.")
                tmp.write(chunk)

        if total_bytes == 0:
            raise HTTPException(status_code=400, detail="Uploaded PDF file is empty.")

        text = extract_text_from_pdf(tmp_path)
        if not text or not text.strip():
            raise HTTPException(
                status_code=422,
                detail="This looks like a scanned PDF. Please upload a text-based PDF.",
            )
        skills = extract_skills(text, "resume")
        return {"resume_text": text, "resume_skills": skills}
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)

@app.post("/fetch-jobs")
@_rate_limit("20/minute")
async def get_jobs(
    request: Request,
    job_role: str = Form(...),
    location: str = Form(""),
    job_type: str = Form(""),
    company_type: str = Form(""),
    experience_level: str = Form(""),
    resume_skills: str = Form("[]"),
    page: int = Form(1),
    user: dict = Depends(get_current_user),
):
    role_clean = job_role.strip()
    if not role_clean:
        raise HTTPException(status_code=400, detail="Target job role is required.")
    if len(role_clean) > 120:
        raise HTTPException(status_code=400, detail="Target job role is too long (max 120 chars).")

    try:
        parsed_skills = json.loads(resume_skills) if resume_skills else []
        if not isinstance(parsed_skills, list):
            parsed_skills = []
    except Exception:
        parsed_skills = []

    try:
        jobs = fetch_jobs(
            role_clean,
            location=location,
            job_type=job_type,
            company_type=company_type,
            experience_level=experience_level,
            resume_skills=parsed_skills,
            page=max(1, min(10, int(page))),
        )
    except JobFetchError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    reported_ids = get_user_reported_job_ids(user["sub"], access_token=user.get("_access_token"))
    if reported_ids:
        jobs = [j for j in jobs if j.get("job_id") not in reported_ids]

    return {"jobs": jobs, "page": max(1, min(10, int(page)))}

@app.post("/match")
@_rate_limit("30/minute")
async def get_match(
    request: Request,
    resume_skills: str = Form(...),
    job_skills: str | None = Form(None),
    job_description: str | None = Form(None),
    user: dict = Depends(get_current_user),
):
    try:
        r_skills = json.loads(resume_skills)
    except Exception:
        r_skills = [s.strip() for s in resume_skills.split(",") if s.strip()]

    if job_skills:
        try:
            j_skills = json.loads(job_skills)
        except Exception:
            j_skills = [s.strip() for s in job_skills.split(",") if s.strip()]
    elif job_description:
        j_skills = extract_skills(job_description, "job description")
    else:
        raise HTTPException(status_code=400, detail="Either job_skills or job_description must be provided")

    result = match_skills(r_skills, j_skills)
    result["match_score"] = result["score"]
    result["job_skills"] = j_skills
    return result

@app.post("/job-skills")
@_rate_limit("30/minute")
async def get_job_skills(
    request: Request,
    job_description: str = Form(...),
    user: dict = Depends(get_current_user),
):
    skills = extract_skills(job_description, "job description")
    return {"job_skills": skills}

@app.post("/optimize-resume")
@_rate_limit("10/minute")
async def improve_resume(
    request: Request,
    resume_text: str = Form(...),
    missing_skills: str = Form(...),
    user: dict = Depends(get_current_user),
):
    improved = optimize_resume(resume_text, json.loads(missing_skills))
    return {"improved_resume": improved}

@app.post("/generate-email")
@_rate_limit("10/minute")
async def get_email(
    request: Request,
    resume_text: str = Form(...),
    job_title: str = Form(...),
    company: str = Form(...),
    user: dict = Depends(get_current_user),
):
    email = generate_email(resume_text, job_title, company)
    return {"email": email}

@app.post("/ats-score")
@_rate_limit("10/minute")
async def get_ats(
    request: Request,
    resume_text: str = Form(...),
    job_description: str = Form(...),
    user: dict = Depends(get_current_user),
):
    result = ats_score(resume_text, job_description)
    return result

@app.post("/skill-roadmap")
@_rate_limit("10/minute")
async def get_roadmap(
    request: Request,
    missing_skills: str = Form(...),
    user: dict = Depends(get_current_user),
):
    skills = json.loads(missing_skills)
    result = skill_roadmap(skills)
    return {"roadmap": result}

@app.post("/tailor-resume")
@_rate_limit("10/minute")
async def tailor_resume_endpoint(
    request: Request,
    resume_text: str = Form(...),
    job_description: str = Form(...),
    user: dict = Depends(get_current_user),
):
    result = tailor_resume(resume_text, job_description)
    return {"tailored_resume": result}


# ── Daily digest endpoints ───────────────────────────────────────────────────

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _normalize_roles(roles: list[str] | str) -> list[str]:
    if isinstance(roles, str):
        raw_list = parse_role_queries(roles)
    else:
        raw_list = parse_role_queries(",".join(roles or []))
    return [r.title() if r.islower() or r.isupper() else r for r in raw_list][:5]


def _public_digest_payload(row: dict | None, user_email: str = "") -> dict | None:
    if not row:
        return None
    roles = _normalize_roles(row.get("job_query", ""))
    return {
        "id": row.get("id"),
        "email": row.get("email") or user_email,
        "job_query": row.get("job_query") or "",
        "roles": roles,
        "location": row.get("location") or "",
        "min_score": int(row.get("min_score", 40)),
        "skills": row.get("skills") or [],
        "active": row.get("active", True),
        "verified": row.get("verified", True if "verified" not in row else False),
        "timezone": row.get("timezone") or "UTC",
        "delivery_time_utc": row.get("delivery_time_utc") or "07:00",
        "keyword_only": bool(row.get("keyword_only", False)),
        "last_sent_at": row.get("last_sent_at"),
        "last_sent_count": row.get("last_sent_count"),
        "created_at": row.get("created_at"),
        "cron_schedule_utc": "07:00",
        "email_provider_configured": is_email_configured(),
    }


def _build_backend_url(request: Request, path: str, token: str) -> str:
    base = str(request.base_url).rstrip("/")
    return f"{base}{path}?token={token}"


@app.get("/digest")
async def get_digest_preferences(user: dict = Depends(get_current_user)):
    """Fetch saved digest preferences for the authenticated user."""
    user_email = user.get("email") or ""
    row = get_user_digest_settings(user_email, access_token=user.get("_access_token"))
    return {
        "setting": _public_digest_payload(row, user_email=user_email),
        "cron_schedule_utc": "07:00",
        "email_provider_configured": is_email_configured(),
    }


@app.post("/digest")
@_rate_limit("10/minute")
async def save_digest_preferences(
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Save digest preferences with validation, rate limiting, and double opt-in."""
    body = await request.json()
    email = (body.get("email") or user.get("email") or "").strip()
    if not _EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")

    roles = _normalize_roles(body.get("roles") or body.get("job_query") or [])
    if not roles:
        raise HTTPException(status_code=400, detail="Enter at least one target role (up to 5).")

    skills = body.get("skills") or []
    keyword_only = bool(body.get("keyword_only", False))
    if not skills and not keyword_only:
        raise HTTPException(
            status_code=400,
            detail="Upload a resume in Job Matcher or enable keyword-only mode.",
        )

    min_score = max(0, min(100, int(body.get("min_score", 40))))
    location = " ".join(str(body.get("location") or "").strip().split())
    active = bool(body.get("active", True))
    timezone_name = str(body.get("timezone") or "UTC").strip() or "UTC"
    delivery_time_utc = "07:00"  # Fixed by GitHub Actions cron (0 7 * * *)

    lookup_email = user.get("email") or email
    existing = get_user_digest_settings(lookup_email, access_token=user.get("_access_token"))
    if not existing and lookup_email != email:
        existing = get_user_digest_settings(email, access_token=user.get("_access_token"))

    email_changed = not existing or (existing.get("email", "").lower() != email.lower())
    already_verified = bool(existing.get("verified")) if existing else False

    payload = {
        "email": email,
        "job_query": ", ".join(roles),
        "location": location,
        "min_score": min_score,
        "skills": skills,
        "active": active,
        "timezone": timezone_name,
        "delivery_time_utc": delivery_time_utc,
        "keyword_only": keyword_only,
        "unsubscribe_token": (existing or {}).get("unsubscribe_token") or secrets.token_urlsafe(24),
    }

    verification_token = None
    if email_changed or not already_verified:
        verification_token = secrets.token_urlsafe(24)
        payload["verified"] = False
        payload["verification_token"] = verification_token

    saved, migration_needed = upsert_user_digest_settings(
        lookup_email=existing.get("email") if existing else lookup_email,
        payload=payload,
        access_token=user.get("_access_token"),
    )

    verification_email_sent = False
    verification_warning = None
    if verification_token:
        verify_url = _build_backend_url(request, "/digest/verify", verification_token)
        try:
            send_verification_email(email, verify_url)
            verification_email_sent = True
        except Exception as exc:
            verification_warning = str(exc)

    return {
        "setting": _public_digest_payload({**payload, **saved}, user_email=email),
        "verification_email_sent": verification_email_sent,
        "verification_warning": verification_warning,
        "schema_migration_needed": migration_needed,
    }


@app.post("/digest/resend-verification")
@_rate_limit("3/minute")
async def resend_digest_verification(
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Resend double opt-in verification email."""
    user_email = user.get("email") or ""
    row = get_user_digest_settings(user_email, access_token=user.get("_access_token"))
    if not row:
        raise HTTPException(status_code=404, detail="Save your digest preferences first.")

    token = secrets.token_urlsafe(24)
    saved, migration_needed = upsert_user_digest_settings(
        lookup_email=row["email"],
        payload={"verified": False, "verification_token": token},
        access_token=user.get("_access_token"),
    )
    verify_url = _build_backend_url(request, "/digest/verify", token)
    try:
        send_verification_email(row["email"], verify_url)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Could not send verification email: {exc}")

    return {
        "status": "sent",
        "setting": _public_digest_payload(saved, user_email=row["email"]),
        "schema_migration_needed": migration_needed,
    }


@app.post("/digest/test")
@_rate_limit("3/minute")
async def send_test_digest(
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Send a sample digest email to the verified recipient."""
    user_email = user.get("email") or ""
    row = get_user_digest_settings(user_email, access_token=user.get("_access_token"))
    if not row:
        raise HTTPException(status_code=404, detail="Save your digest preferences before sending a test email.")
    if "verified" in row and not row.get("verified"):
        raise HTTPException(status_code=400, detail="Verify your email address before sending a test email.")

    roles = _normalize_roles(row.get("job_query", ""))
    sample_role = roles[0] if roles else "Full Stack Developer"
    sample_location = row.get("location") or "Remote"
    sample_jobs = [
        {
            "title": f"{sample_role} (Sample Digest Match)",
            "company": "Job Search OS Demo",
            "location": sample_location,
            "score": max(int(row.get("min_score", 40)), 82),
            "link": FRONTEND_URL,
        }
    ]
    unsub_token = row.get("unsubscribe_token") or ""
    unsub_url = _build_backend_url(request, "/digest/unsubscribe", unsub_token) if unsub_token else ""
    try:
        send_digest_email(row["email"], sample_jobs, unsubscribe_url=unsub_url, is_test=True)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Test email failed: {exc}")

    return {"status": "sent", "email": row["email"]}


@app.delete("/digest")
async def delete_digest(user: dict = Depends(get_current_user)):
    """Delete the user's digest preferences and email history."""
    user_email = user.get("email") or ""
    delete_user_digest_settings(user_email, access_token=user.get("_access_token"))
    return {"status": "deleted"}


@app.get("/digest/verify", response_class=HTMLResponse)
async def verify_digest_email_endpoint(token: str = ""):
    """One-click email verification link handler."""
    if not token:
        return HTMLResponse("<h1>Invalid verification link</h1>", status_code=400)
    updated = verify_digest_by_token(token)
    if not updated:
        return HTMLResponse(
            "<h1>Verification link expired or invalid</h1><p>Please request a new verification email from Daily Digest.</p>",
            status_code=400,
        )
    safe_home = html.escape(FRONTEND_URL, quote=True)
    return HTMLResponse(
        "<html><body style='font-family:sans-serif;background:#080C14;color:#f8fafc;padding:40px;text-align:center;'>"
        "<h1 style='color:#10b981;'>Email Verified</h1>"
        "<p>Your Daily Job Digest is now confirmed.</p>"
        f"<p><a href='{safe_home}' style='color:#fbbf24;'>Return to Job Search OS</a></p>"
        "</body></html>"
    )


@app.get("/digest/unsubscribe", response_class=HTMLResponse)
async def unsubscribe_digest_endpoint(token: str = ""):
    """One-click unsubscribe link handler."""
    if not token:
        return HTMLResponse("<h1>Invalid unsubscribe link</h1>", status_code=400)
    updated = unsubscribe_digest_by_token(token)
    if not updated:
        return HTMLResponse("<h1>Unsubscribe link not found</h1>", status_code=404)
    safe_home = html.escape(FRONTEND_URL, quote=True)
    return HTMLResponse(
        "<html><body style='font-family:sans-serif;background:#080C14;color:#f8fafc;padding:40px;text-align:center;'>"
        "<h1 style='color:#fbbf24;'>Unsubscribed</h1>"
        "<p>You have been unsubscribed from Daily Job Digest emails.</p>"
        f"<p><a href='{safe_home}' style='color:#fbbf24;'>Manage preferences in Job Search OS</a></p>"
        "</body></html>"
    )


@app.post("/run-digest")
async def run_digest(request: Request, x_digest_secret: str = Header(default="")):
    """
    Protected endpoint called daily by GitHub Actions at 07:00 UTC.
    """
    expected_secret = os.getenv("DIGEST_SECRET", "")
    if not expected_secret or x_digest_secret != expected_secret:
        raise HTTPException(status_code=401, detail="Invalid or missing digest secret")

    settings      = get_active_settings()
    emails_sent   = 0
    errors        = []

    for setting in settings:
        sid = setting["id"]
        if "verified" in setting and not setting.get("verified"):
            continue
        try:
            all_matches = get_matched_jobs(
                skills       = setting.get("skills") or [],
                job_query    = setting.get("job_query", ""),
                location     = setting.get("location", ""),
                min_score    = setting.get("min_score", 0),
                keyword_only = bool(setting.get("keyword_only", False)),
            )

            already_sent = get_sent_job_ids(sid)
            new_matches  = [j for j in all_matches if j["job_id"] not in already_sent]
            unsub_token  = setting.get("unsubscribe_token") or ""
            unsub_url    = _build_backend_url(request, "/digest/unsubscribe", unsub_token) if unsub_token else ""

            sent = send_digest_email(setting["email"], new_matches, unsubscribe_url=unsub_url)

            if sent:
                sent_batch = new_matches[:10]
                insert_sent_jobs(sid, [j["job_id"] for j in sent_batch])
                record_digest_sent(sid, len(sent_batch))
                emails_sent += 1

        except Exception as exc:
            errors.append({"settings_id": sid, "error": str(exc)})

    return JSONResponse({
        "settings_processed": len(settings),
        "emails_sent":        emails_sent,
        "errors":             errors,
    })


# ── Feature 1: Auth & Persistence ────────────────────────────────────────────
#
# All endpoints here require a valid Supabase JWT in the Authorization header.
# The frontend obtains the token via supabase.auth.signInWithPassword() and
# attaches it as:  Authorization: Bearer <access_token>
#
# Sign-up and login are handled entirely by the Supabase JS client on the
# frontend — no backend endpoints needed for those operations.


# ── Resume ───────────────────────────────────────────────────────────────────

@app.post("/resume/save")
async def save_resume_endpoint(
    resume_text: str = Form(...),
    resume_skills: str = Form(...),          # JSON-encoded list of strings
    user: dict = Depends(get_current_user),
):
    """
    Persist the user's parsed resume text and extracted skills.
    Call this right after /parse-resume succeeds on the frontend.
    """
    skills = json.loads(resume_skills)
    save_resume(user["sub"], resume_text, skills, access_token=user.get("_access_token"))
    return {"status": "saved"}


@app.get("/resume")
async def get_resume_endpoint(user: dict = Depends(get_current_user)):
    """
    Fetch the user's previously saved resume.
    Returns null fields if they haven't saved one yet.
    """
    data = get_resume(user["sub"], access_token=user.get("_access_token"))
    if not data:
        return {"resume_text": None, "resume_skills": [], "updated_at": None}
    return data


@app.delete("/resume")
async def delete_resume_endpoint(user: dict = Depends(get_current_user)):
    """Erase the authenticated user's stored resume text and skills."""
    delete_resume(user["sub"], access_token=user.get("_access_token"))
    return {"status": "deleted"}


@app.delete("/account")
@_rate_limit("3/minute")
async def delete_account_endpoint(
    request: Request,
    user: dict = Depends(get_current_user),
):
    """DPDP Act right to erasure: delete all user data and Auth account when permitted."""
    result = delete_user_account_data(
        user["sub"],
        user_email=user.get("email") or "",
        access_token=user.get("_access_token"),
    )
    return {"status": "deleted", **result}


# ── Saved searches ────────────────────────────────────────────────────────────

@app.post("/searches/save")
async def save_search_endpoint(
    job_query: str = Form(...),
    location:  str = Form(""),
    user: dict = Depends(get_current_user),
):
    """Save a job search query so the user can re-run it later."""
    row = save_search(user["sub"], job_query, location, access_token=user.get("_access_token"))
    return row


@app.get("/searches")
async def list_searches_endpoint(user: dict = Depends(get_current_user)):
    """Return all saved searches for the logged-in user, newest first."""
    return {"searches": get_searches(user["sub"], access_token=user.get("_access_token"))}


@app.delete("/searches/{search_id}")
async def delete_search_endpoint(
    search_id: str,
    user: dict = Depends(get_current_user),
):
    """Delete a saved search (only succeeds if it belongs to this user)."""
    delete_search(user["sub"], search_id, access_token=user.get("_access_token"))
    return {"status": "deleted"}


# ── Saved (bookmarked) jobs ───────────────────────────────────────────────────

@app.post("/jobs/save")
async def save_job_endpoint(
    job_data: str = Form(...),               # full job dict, JSON-encoded
    user: dict = Depends(get_current_user),
):
    """
    Bookmark a job listing.
    job_data should be the JSON-stringified job object from /fetch-jobs,
    including at minimum: job_id, title, company, link, location, score.
    """
    job = json.loads(job_data)
    row = save_job(user["sub"], job, access_token=user.get("_access_token"))
    return row


@app.get("/jobs/saved")
async def list_saved_jobs_endpoint(user: dict = Depends(get_current_user)):
    """Return all bookmarked jobs for the logged-in user, newest first."""
    return {"jobs": get_saved_jobs(user["sub"], access_token=user.get("_access_token"))}


@app.delete("/jobs/saved/{job_id}")
async def delete_saved_job_endpoint(
    job_id: str,
    user: dict = Depends(get_current_user),
):
    """Remove a bookmarked job (only succeeds if it belongs to this user)."""
    delete_saved_job(user["sub"], job_id, access_token=user.get("_access_token"))
    return {"status": "deleted"}


# ── Feature 3: Application Tracker ───────────────────────────────────────────
#
# Kanban stages in order: saved → applied → interview → offer / rejected
#
# The frontend groups GET /tracker results by the 'stage' field to render
# each kanban column. Moving a card = PATCH /tracker/{id} with { stage: "..." }

from pydantic import BaseModel

class ApplicationIn(BaseModel):
    """Body for POST /tracker — add a job to the kanban board."""
    job_id:     str
    title:      str
    company:    str
    link:       str = ""
    stage:      str = "saved"
    notes:      str = ""
    applied_at: str | None = None   # ISO date string e.g. "2024-03-15"


class ApplicationUpdate(BaseModel):
    """
    Body for PATCH /tracker/{id} — all fields optional.
    Send only the fields you want to change.
    """
    stage:      str | None = None
    notes:      str | None = None
    applied_at: str | None = None


@app.post("/tracker")
async def add_to_tracker(
    body: ApplicationIn,
    user: dict = Depends(get_current_user),
):
    """
    Add a job to the application tracker.
    Calling this twice with the same job_id is safe (upsert, no duplicate).
    """
    entry = create_application(
        user_id      = user["sub"],
        job_id       = body.job_id,
        title        = body.title,
        company      = body.company,
        link         = body.link,
        stage        = body.stage,
        notes        = body.notes,
        applied_at   = body.applied_at,
        access_token = user.get("_access_token"),
    )
    return entry


@app.get("/tracker")
async def list_tracker(user: dict = Depends(get_current_user)):
    """
    Return all tracker entries for the logged-in user, sorted by most recently
    updated. The frontend groups them by 'stage' for the kanban columns.
    """
    entries = get_applications(user["sub"], access_token=user.get("_access_token"))
    return {"applications": entries}


@app.patch("/tracker/{application_id}")
async def update_tracker(
    application_id: str,
    body: ApplicationUpdate,
    user: dict = Depends(get_current_user),
):
    """
    Update stage, notes, or applied_at on a tracker entry.
    Used when the user drags a card to a new column or edits notes.
    Only sends the fields that are actually provided (not None).
    """
    # Build a dict of only the non-None fields the caller sent
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    if not updates:
        return {"detail": "Nothing to update"}

    entry = update_application(
        user["sub"],
        application_id,
        updates,
        access_token=user.get("_access_token"),
    )
    if not entry:
        raise HTTPException(status_code=404, detail="Application not found")
    return entry


@app.delete("/tracker/{application_id}")
async def delete_tracker(
    application_id: str,
    user: dict = Depends(get_current_user),
):
    """Remove an entry from the tracker."""
    delete_application(user["sub"], application_id, access_token=user.get("_access_token"))
    return {"status": "deleted"}


# ── Feature 4: Better AI (Diff View, Semantic Match, Interview Prep) ─────────

@app.post("/diff-resume")
async def get_resume_diff(
    original_text: str = Form(...),
    tailored_text: str = Form(...),
    user: dict = Depends(get_current_user),
):
    """
    Compute structured line-by-line diff comparing original vs tailored resume.
    Returns added, removed, and unchanged chunks plus summary stats.
    """
    chunks = compute_diff(original_text, tailored_text)
    summary = diff_summary(chunks)
    return {"diff": chunks, "summary": summary}


@app.post("/semantic-match")
@_rate_limit("10/minute")
async def get_semantic_match(
    request: Request,
    resume_skills: str = Form(...),
    job_description: str = Form(...),
    threshold: int = Form(50),
    user: dict = Depends(get_current_user),
):
    """
    Perform semantic skill matching via Groq LLM.
    Handles related skills & synonyms (e.g. React ↔ frontend frameworks).
    """
    try:
        skills = json.loads(resume_skills)
    except Exception:
        skills = [s.strip() for s in resume_skills.split(",") if s.strip()]

    result = match_skills_semantic(skills, job_description, threshold=threshold)
    return result


@app.post("/interview-prep")
@_rate_limit("10/minute")
async def get_interview_prep(
    request: Request,
    resume_text: str = Form(...),
    job_description: str = Form(...),
    user: dict = Depends(get_current_user),
):
    """
    Generate customized interview preparation questions, behavioral questions,
    and gap mitigation strategies tailored to the candidate's resume and job requirements.
    """
    result = generate_interview_prep(resume_text, job_description)
    return result


# ── Feature 5: Cache Management ──────────────────────────────────────────────

@app.get("/cache/info")
async def cache_info(user: dict = Depends(get_current_user)):
    """Return in-memory JSearch cache stats."""
    return get_cache_info()


@app.post("/cache/clear")
async def cache_clear(
    x_admin_secret: str = Header(default=""),
    user: dict = Depends(get_current_user),
):
    """Clear in-memory cache (requires admin/digest secret header)."""
    expected_secret = os.getenv("ADMIN_SECRET", "").strip() or os.getenv("DIGEST_SECRET", "").strip()
    if not expected_secret or not secrets.compare_digest(x_admin_secret, expected_secret):
        raise HTTPException(status_code=403, detail="Admin secret required to clear cache.")
    clear_job_cache()
    return {"status": "cache cleared"}


# ── Feature 6: Assisted Apply ────────────────────────────────────────────────

@app.post("/apply-pack")
@_rate_limit("10/minute")
async def get_apply_pack(
    request: Request,
    resume_text: str = Form(...),
    job_title: str = Form(...),
    company: str = Form(...),
    job_description: str = Form(...),
    link: str = Form(""),
    user: dict = Depends(get_current_user),
):
    """
    Generate an Assisted Apply Pack for the candidate:
      - Tailored resume highlighting relevant skills and keywords
      - Customized cover/application email
      - Direct apply link
      - Pre-application verification checklist
    """
    pack = generate_apply_pack(
        resume_text=resume_text,
        job_title=job_title,
        company=company,
        job_description=job_description,
        link=link,
    )
    return pack


# ── Feature 7: Resume Export (PDF & DOCX) ────────────────────────────────────

_EXPORT_MEDIA_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


@app.post("/export-resume")
@_rate_limit("15/minute")
async def export_resume_endpoint(
    request: Request,
    resume_text: str = Form(...),
    format: str = Form("pdf"),
    company: str = Form(""),
    job_title: str = Form(""),
    user: dict = Depends(get_current_user),
):
    """Export tailored or optimized Markdown resume text as ATS-friendly PDF or DOCX."""
    fmt = format.strip().lower()
    if fmt not in _EXPORT_MEDIA_TYPES:
        raise HTTPException(
            status_code=400,
            detail="Unsupported format. Use 'pdf' or 'docx'.",
        )

    try:
        exporter = export_resume_pdf if fmt == "pdf" else export_resume_docx
        file_bytes = exporter(resume_text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    filename = build_export_filename(company=company, job_title=job_title, ext=fmt)
    return Response(
        content=file_bytes,
        media_type=_EXPORT_MEDIA_TYPES[fmt],
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Feature 8: Job Quality Reporting & User Feedback ─────────────────────────

_REPORT_REASONS = {"expired", "broken_link", "scam_or_fake", "duplicate", "other"}
_FEEDBACK_CATEGORIES = {"bug", "feature", "data_quality", "privacy", "other"}


class JobReportIn(BaseModel):
    job_id: str
    title: str
    company: str
    link: str = ""
    reason: str = "other"
    details: str = ""


class FeedbackIn(BaseModel):
    category: str = "other"
    message: str


@app.post("/jobs/report")
@_rate_limit("10/minute")
async def report_job_endpoint(
    request: Request,
    body: JobReportIn,
    user: dict = Depends(get_current_user),
):
    """Flag a fake, expired, duplicate, or broken-link job listing."""
    reason = body.reason.strip().lower()
    if reason not in _REPORT_REASONS:
        raise HTTPException(status_code=400, detail="Invalid report reason.")
    if not body.job_id.strip():
        raise HTTPException(status_code=400, detail="job_id is required.")

    details = body.details.strip()[:1000]
    try:
        create_job_report(
            user_id=user["sub"],
            job_id=body.job_id.strip(),
            title=body.title.strip()[:200],
            company=body.company.strip()[:200],
            link=body.link.strip()[:500],
            reason=reason,
            details=details,
            access_token=user.get("_access_token"),
        )
    except Exception as exc:
        logger.warning("Failed to persist job report in Supabase: %s", exc)
    logger.info("Job reported by user=%s job_id=%s reason=%s", user["sub"], body.job_id, reason)
    return {"status": "reported", "job_id": body.job_id.strip()}


@app.post("/feedback")
@_rate_limit("5/minute")
async def submit_feedback_endpoint(
    request: Request,
    body: FeedbackIn,
    user: dict = Depends(get_current_user),
):
    """Collect user feedback/support requests and optionally forward via Resend."""
    msg = body.message.strip()
    if len(msg) < 5 or len(msg) > 2000:
        raise HTTPException(status_code=400, detail="Feedback message must be 5 to 2000 characters.")
    category = body.category.strip().lower()
    if category not in _FEEDBACK_CATEGORIES:
        category = "other"

    user_email = user.get("email") or ""
    stored = False
    emailed = False
    try:
        create_feedback(
            user_id=user["sub"],
            email=user_email,
            category=category,
            message=msg,
            access_token=user.get("_access_token"),
        )
        stored = True
    except Exception as exc:
        logger.warning("Failed to persist feedback in Supabase: %s", exc)

    try:
        emailed = send_feedback_email(user_email, category, msg)
    except Exception as exc:
        logger.warning("Failed to email feedback: %s", exc)

    logger.info("Feedback received user=%s category=%s stored=%s emailed=%s", user["sub"], category, stored, emailed)
    return {"status": "received", "stored": stored, "emailed": emailed}
