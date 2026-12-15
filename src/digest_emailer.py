"""
digest_emailer.py — sends digest, verification, and test emails via Resend.
"""

import html
import os
import resend
from dotenv import load_dotenv

load_dotenv()


def is_email_configured() -> bool:
    """Return True when RESEND_API_KEY is available in the environment."""
    return bool(os.getenv("RESEND_API_KEY", "").strip())


def _build_html(
    jobs: list[dict],
    unsubscribe_url: str = "",
    is_test: bool = False,
) -> str:
    """Render a clean HTML email body for the top job matches with unsubscribe link."""
    rows = ""
    for job in jobs[:10]:
        title = html.escape(str(job.get("title", "N/A")))
        company = html.escape(str(job.get("company", "N/A")))
        location = html.escape(str(job.get("location", "Remote")))
        score = int(job.get("score", 0))
        link = html.escape(str(job.get("link", "#")), quote=True)

        if score >= 60:
            badge_color = "#16a34a"
        elif score >= 30:
            badge_color = "#ca8a04"
        else:
            badge_color = "#dc2626"

        rows += f"""
        <tr>
          <td style="padding:12px 8px;border-bottom:1px solid #e5e7eb;">
            <strong style="font-size:15px;">{title}</strong><br>
            <span style="color:#6b7280;font-size:13px;">{company} &bull; {location}</span>
          </td>
          <td style="padding:12px 8px;border-bottom:1px solid #e5e7eb;text-align:center;">
            <span style="background:{badge_color};color:#fff;padding:4px 10px;
                         border-radius:9999px;font-size:13px;font-weight:700;">
              {score}%
            </span>
          </td>
          <td style="padding:12px 8px;border-bottom:1px solid #e5e7eb;text-align:center;">
            <a href="{link}"
               style="background:#2563eb;color:#fff;padding:6px 14px;border-radius:6px;
                      text-decoration:none;font-size:13px;font-weight:600;">
              Apply
            </a>
          </td>
        </tr>"""

    header_title = "Sample Daily Job Digest (Test)" if is_test else "Your Daily Job Digest"
    unsub_block = (
        f'<p style="margin:10px 0 0;"><a href="{html.escape(unsubscribe_url, quote=True)}" '
        f'style="color:#6b7280;text-decoration:underline;">Unsubscribe with one click</a></p>'
        if unsubscribe_url
        else '<p style="margin:10px 0 0;">Manage or delete your digest preferences anytime inside Job Search OS.</p>'
    )

    return f"""
<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"></head>
<body style="margin:0;padding:0;background:#f9fafb;font-family:sans-serif;">
  <div style="max-width:640px;margin:32px auto;background:#fff;
              border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">
    <div style="background:linear-gradient(135deg,#1e3a5f,#2563eb);
                padding:28px 32px;color:#fff;">
      <h1 style="margin:0;font-size:22px;font-weight:800;">
        {header_title}
      </h1>
      <p style="margin:6px 0 0;opacity:.9;font-size:14px;">
        {len(jobs[:10])} match{"es" if len(jobs[:10]) != 1 else ""} based on your preferences
      </p>
    </div>

    <div style="padding:24px 32px;">
      <table style="width:100%;border-collapse:collapse;">
        <thead>
          <tr style="background:#f3f4f6;">
            <th style="padding:10px 8px;text-align:left;font-size:12px;
                       color:#6b7280;text-transform:uppercase;letter-spacing:.05em;">Job</th>
            <th style="padding:10px 8px;text-align:center;font-size:12px;
                       color:#6b7280;text-transform:uppercase;letter-spacing:.05em;">Match</th>
            <th style="padding:10px 8px;text-align:center;font-size:12px;
                       color:#6b7280;text-transform:uppercase;letter-spacing:.05em;">Link</th>
          </tr>
        </thead>
        <tbody>{rows}</tbody>
      </table>
    </div>

    <div style="padding:20px 32px;background:#f9fafb;border-top:1px solid #e5e7eb;
                font-size:12px;color:#6b7280;text-align:center;">
      <p style="margin:0;">We use your email only to send job digests. You can unsubscribe or delete your data any time.</p>
      {unsub_block}
    </div>
  </div>
</body>
</html>"""


def send_digest_email(
    to_email: str,
    jobs: list[dict],
    unsubscribe_url: str = "",
    is_test: bool = False,
) -> bool:
    """Send the digest email to `to_email`. Returns False when jobs is empty."""
    if not jobs:
        return False

    api_key = os.getenv("RESEND_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("RESEND_API_KEY is not configured on the backend.")

    resend.api_key = api_key
    from_email = os.getenv("FROM_EMAIL", "digest@resend.dev")
    subject_prefix = "[Test] " if is_test else ""

    resend.Emails.send({
        "from": from_email,
        "to": [to_email],
        "subject": f"{subject_prefix}{len(jobs[:10])} job match{'es' if len(jobs[:10]) != 1 else ''} for you today",
        "html": _build_html(jobs, unsubscribe_url=unsubscribe_url, is_test=is_test),
    })
    return True


def send_verification_email(to_email: str, verify_url: str) -> bool:
    """Send double opt-in verification email via Resend."""
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("RESEND_API_KEY is not configured on the backend.")

    resend.api_key = api_key
    from_email = os.getenv("FROM_EMAIL", "digest@resend.dev")
    safe_url = html.escape(verify_url, quote=True)

    body = f"""
<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"></head>
<body style="margin:0;padding:0;background:#f9fafb;font-family:sans-serif;">
  <div style="max-width:560px;margin:32px auto;background:#fff;border-radius:12px;
              overflow:hidden;border:1px solid #e5e7eb;padding:32px;">
    <h1 style="margin:0 0 12px;font-size:20px;color:#111827;">Confirm your Daily Job Digest</h1>
    <p style="margin:0 0 20px;font-size:14px;color:#4b5563;line-height:1.5;">
      Click the button below to verify your email address and activate daily job digest emails.
    </p>
    <a href="{safe_url}"
       style="display:inline-block;background:#d97706;color:#ffffff;padding:12px 20px;
              border-radius:8px;text-decoration:none;font-size:14px;font-weight:700;">
      Confirm Email Address
    </a>
    <p style="margin:20px 0 0;font-size:12px;color:#6b7280;">
      If you did not request this, you can safely ignore this email.
    </p>
  </div>
</body>
</html>"""

    resend.Emails.send({
        "from": from_email,
        "to": [to_email],
        "subject": "Confirm your Daily Job Digest subscription",
        "html": body,
    })
    return True


def send_feedback_email(user_email: str, category: str, message: str) -> bool:
    """Forward user feedback to SUPPORT_EMAIL when Resend and SUPPORT_EMAIL are configured."""
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    support_email = os.getenv("SUPPORT_EMAIL", "").strip()
    if not api_key or not support_email:
        return False

    resend.api_key = api_key
    from_email = os.getenv("FROM_EMAIL", "digest@resend.dev")
    safe_user = html.escape(user_email or "anonymous")
    safe_cat = html.escape(category or "general")
    safe_msg = html.escape(message or "").replace("\n", "<br>")

    resend.Emails.send({
        "from": from_email,
        "to": [support_email],
        "subject": f"[Job Search OS Feedback] {category}",
        "html": (
            f"<p><strong>From:</strong> {safe_user}</p>"
            f"<p><strong>Category:</strong> {safe_cat}</p>"
            f"<p><strong>Message:</strong></p><p>{safe_msg}</p>"
        ),
    })
    return True
