"""
digest.py — reusable pipeline for the daily job digest.

get_matched_jobs() fetches jobs, extracts their required skills via Groq,
scores each one against a provided list of user skills, and returns only
jobs that meet the minimum score threshold. Supports multiple role queries
and keyword-only mode when no resume skills are present.
"""

from src.job_scraper import fetch_jobs
from src.skill_extractor import extract_skills
from src.matcher import match_skills


def parse_role_queries(job_query: str) -> list[str]:
    """Split comma-separated role queries into normalized non-empty terms."""
    if not job_query:
        return []
    seen = set()
    roles = []
    for part in str(job_query).split(","):
        cleaned = " ".join(part.strip().split())
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            roles.append(cleaned)
    return roles[:5]


def _keyword_score_job(job: dict, roles: list[str]) -> tuple[int, list[str]]:
    """Compute a deterministic keyword relevance score (0-100) for keyword-only mode."""
    haystack = f"{job.get('title', '')} {job.get('description', '')}".lower()
    tokens = []
    for role in roles:
        for tok in role.lower().split():
            if len(tok) > 1 and tok not in tokens:
                tokens.append(tok)
    if not tokens:
        return 0, []
    matched = [t for t in tokens if t in haystack]
    score = round((len(matched) / len(tokens)) * 100)
    return score, matched


def get_matched_jobs(
    skills: list[str],
    job_query: str,
    location: str = "",
    min_score: int = 0,
    num_results: int = 10,
    keyword_only: bool = False,
) -> list[dict]:
    """
    Full fetch-and-score pipeline from user skills (or keyword-only mode).

    Returns matched jobs sorted descending by score.
    """
    roles = parse_role_queries(job_query)
    if not roles:
        return []

    raw_jobs = []
    seen_raw_ids = set()
    per_role_limit = max(3, num_results // len(roles))

    for role in roles:
        fetched = fetch_jobs(role, location=location, num_results=per_role_limit)
        for job in fetched:
            title = (job.get("title") or "").strip()
            company = (job.get("company") or "").strip()
            dedupe_key = f"{title}|{company}".lower()
            if dedupe_key in seen_raw_ids:
                continue
            seen_raw_ids.add(dedupe_key)
            raw_jobs.append(job)

    scored_jobs = []
    use_keyword_only = keyword_only or not skills

    for job in raw_jobs:
        description = job.get("description") or ""
        if not description.strip():
            continue

        title = (job.get("title") or "").strip()
        company = (job.get("company") or "").strip()
        job_id = f"{title}|{company}".lower().replace(" ", "-")

        if use_keyword_only:
            score, matched_kw = _keyword_score_job(job, roles)
            if score < min_score:
                continue
            scored_jobs.append({
                **job,
                "job_id": job_id,
                "score": score,
                "matched_skills": matched_kw,
                "missing_skills": [],
            })
        else:
            job_skills = extract_skills(description, "job description")
            result = match_skills(skills, job_skills)
            if result["score"] < min_score:
                continue
            scored_jobs.append({
                **job,
                "job_id": job_id,
                "score": result["score"],
                "matched_skills": result["matched_skills"],
                "missing_skills": result["missing_skills"],
            })

    scored_jobs.sort(key=lambda j: j["score"], reverse=True)
    return scored_jobs
