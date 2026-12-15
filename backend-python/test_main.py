"""
Resora Python Backend Test Suite
=================================
Tests cover the exact failure modes that allowed bugs to reach production:

1. detect_profession_from_text() returning wrong value for empty/edge-case input
2. parse_resume_fields() returning a dict with correct keys even for minimal input
3. /api/parse-resume endpoint returning profession='general' for empty-ish content
4. /api/parse-resume endpoint basic schema validation

Run with:
    pytest test_main.py -v
"""

import base64
import io
import json
import time
from unittest.mock import patch

import docx
import pytest
from fastapi.testclient import TestClient

# Patch Supabase and Groq keys to empty before importing the app so unit tests
# run fast and deterministically against the in-memory limiter and heuristic parser.
with patch.dict("os.environ", {"SUPABASE_SERVICE_ROLE_KEY": "", "GROQ_API_KEY": ""}):
    import main as _main_module

    # Force the module-level client to None so tests always use in-memory
    _main_module._supabase_client = None

from main import (
    MAX_UPLOADS_PER_DAY,
    PARSED_PDF_CACHE,
    RATE_LIMIT_STORE,
    RATE_LIMIT_WINDOW_SECONDS,
    _AUTH_TOKEN_CACHE,
    app,
    detect_profession_from_text,
    parse_resume_fields,
)

client = TestClient(app)


def _make_test_jwt(user_id: str) -> str:
    """Create a minimal unsigned JWT with a `sub` claim for offline unit tests."""
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": user_id, "exp": int(time.time()) + 3600}).encode()
    ).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


@pytest.fixture(autouse=True)
def reset_in_memory_state(monkeypatch):
    """Reset the rate limiter, auth cache, and parse cache between every test."""
    monkeypatch.setenv("GROQ_API_KEY", "")
    RATE_LIMIT_STORE.clear()
    PARSED_PDF_CACHE.clear()
    _AUTH_TOKEN_CACHE.clear()
    yield
    RATE_LIMIT_STORE.clear()
    PARSED_PDF_CACHE.clear()
    _AUTH_TOKEN_CACHE.clear()


# ── Health Check ──────────────────────────────────────────────────────────────

def test_health_check():
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "online"
    assert "service" in data


# ── detect_profession_from_text ───────────────────────────────────────────────

def test_detect_profession_empty_string_returns_general():
    """Empty input must return 'general', never a specific profession like 'it'."""
    assert detect_profession_from_text("") == "general"


def test_detect_profession_whitespace_only_returns_general():
    assert detect_profession_from_text("   \n\t  ") == "general"


def test_detect_profession_no_keywords_returns_general():
    assert detect_profession_from_text("John Doe, 1234 Main Street") == "general"


def test_detect_profession_it_keywords():
    text = "Software Developer with experience in React, Node.js, and Python"
    result = detect_profession_from_text(text)
    assert result == "it"


def test_detect_profession_healthcare_keywords():
    text = "Registered Nurse with 5 years of clinical experience in hospital settings"
    result = detect_profession_from_text(text)
    assert result == "healthcare"


def test_detect_profession_education_keywords():
    text = "Teacher with curriculum development experience in classroom environments"
    result = detect_profession_from_text(text)
    assert result == "education"


def test_detect_profession_data_keywords():
    text = "Data Scientist specializing in machine learning and power bi dashboards"
    result = detect_profession_from_text(text)
    assert result == "data"


def test_detect_profession_business_keywords():
    text = "CPA and financial analyst with 8 years in accounting and auditing"
    result = detect_profession_from_text(text)
    assert result == "business"


# ── parse_resume_fields ───────────────────────────────────────────────────────

def test_parse_resume_fields_returns_expected_schema():
    """parse_resume_fields must always return a dict with 'resume' and 'profession' keys."""
    text = "John Smith\nSoftware Engineer at Acme Corp\nSkills: Python, React"
    result = parse_resume_fields(text)

    assert isinstance(result, dict), "Should return a dict"
    assert "resume" in result, "Must contain 'resume' key"
    assert "profession" in result, "Must contain 'profession' key"


def test_parse_resume_fields_empty_text_returns_general():
    """Empty text must produce profession='general', not 'it'."""
    result = parse_resume_fields("")
    assert result.get("profession") == "general"


def test_parse_resume_fields_empty_text_resume_is_dict():
    result = parse_resume_fields("")
    assert isinstance(result.get("resume"), dict)


def test_parse_resume_fields_has_correct_resume_subkeys():
    """The resume object should have personal section at minimum."""
    text = "Maria Santos\nRN, Clinical Nurse Specialist\nmaria@email.com\n09171234567"
    result = parse_resume_fields(text)
    resume = result.get("resume", {})
    # Must have a personal section
    assert "personal" in resume or resume == {}, \
        "resume must have 'personal' key or be empty dict"


# ── /api/parse-resume endpoint ────────────────────────────────────────────────

SAMPLE_TEXT_RESUME = b"""Daniel Kane Mapano
Software Developer
daniel@mapano.dev | 09171234567 | Manila, Philippines
github.com/mapano-daniel

SUMMARY
Full-stack developer with 3 years of experience building React and Node.js applications.

EXPERIENCE
Software Engineer | Acme Corp | Jun 2022 - Present
- Developed React frontend serving 50,000 daily active users
- Built REST APIs using Node.js and Express
- Reduced page load time by 40% through optimization

EDUCATION
BS Information Technology | Polytechnic University of the Philippines | 2022

SKILLS
JavaScript, React, Node.js, Python, PostgreSQL, Docker, AWS
"""


def test_parse_resume_endpoint_returns_200_with_text_file():
    """POST a plain text resume and assert 200 response with basic schema."""
    response = client.post(
        "/api/parse-resume",
        files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
    )
    assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"


def test_parse_resume_endpoint_returns_success_true():
    response = client.post(
        "/api/parse-resume",
        files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
    )
    data = response.json()
    assert data.get("success") is True


def test_parse_resume_endpoint_returns_resume_key():
    """The response must always include a 'resume' key — even if AI parsing fails."""
    response = client.post(
        "/api/parse-resume",
        files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
    )
    data = response.json()
    assert "resume" in data, f"Missing 'resume' key in response: {list(data.keys())}"


def test_parse_resume_endpoint_returns_profession_key():
    """The response must always include a 'profession' key."""
    response = client.post(
        "/api/parse-resume",
        files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
    )
    data = response.json()
    assert "profession" in data, f"Missing 'profession' key in response: {list(data.keys())}"


def test_parse_resume_endpoint_profession_is_valid_value():
    """profession must be one of the known values, never None or empty string."""
    VALID_PROFESSIONS = {
        "it", "healthcare", "education", "management", "engineering",
        "safety", "customs", "business", "designer", "data", "sales",
        "hr", "general"
    }
    response = client.post(
        "/api/parse-resume",
        files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
    )
    data = response.json()
    profession = data.get("profession")
    assert profession in VALID_PROFESSIONS, \
        f"Got unexpected profession value: '{profession}'"


def test_parse_resume_endpoint_empty_content_returns_general():
    """
    Critical regression test:
    Uploading a file with no meaningful resume content must return profession='general',
    NOT 'it' or any other specific profession.
    This was the bug: empty parse results defaulted to 'it'.
    """
    empty_content = b"   \n   \n   "
    response = client.post(
        "/api/parse-resume",
        files={"file": ("empty.txt", io.BytesIO(empty_content), "text/plain")},
    )
    # Empty file should either error (400) or return general
    if response.status_code == 200:
        data = response.json()
        profession = data.get("profession")
        assert profession == "general", \
            f"Empty content should yield 'general' profession, got '{profession}'"
    else:
        # 400 is also acceptable for empty content
        assert response.status_code == 400


def test_parse_resume_endpoint_rejects_oversized_file():
    """Files over 5MB must return 400."""
    large_content = b"x" * (5 * 1024 * 1024 + 1)
    response = client.post(
        "/api/parse-resume",
        files={"file": ("big.txt", io.BytesIO(large_content), "text/plain")},
    )
    assert response.status_code == 400


def test_parse_resume_endpoint_rate_limit_daily():
    """After 2 uploads from the same IP within 24 hours, the 3rd must return 429."""
    for i in range(MAX_UPLOADS_PER_DAY):
        res = client.post(
            "/api/parse-resume",
            files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
        )
        assert res.status_code == 200
        rl = res.json()["rateLimit"]
        assert rl["usedUploads"] == i + 1
        assert rl["remainingUploads"] == MAX_UPLOADS_PER_DAY - (i + 1)

    # 3rd request from the same IP should be rate-limited
    response = client.post(
        "/api/parse-resume",
        files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
    )
    assert response.status_code == 429
    assert "Maximum 2 resume uploads per 24 hours" in response.json().get("detail", "")
    assert int(response.headers.get("retry-after", "0")) > 0


def test_parse_resume_endpoint_rate_limit_x_forwarded_for():
    """Different client IPs via X-Forwarded-For header should have separate daily limits."""
    headers_a = {"x-forwarded-for": "203.0.113.195, 10.0.0.1"}
    headers_b = {"x-forwarded-for": "198.51.100.42"}

    # Use up IP A's 2 daily uploads
    for _ in range(2):
        res = client.post(
            "/api/parse-resume",
            files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
            headers=headers_a,
        )
        assert res.status_code == 200

    # 3rd for IP A should be blocked
    res_a_3 = client.post(
        "/api/parse-resume",
        files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
        headers=headers_a,
    )
    assert res_a_3.status_code == 429

    # IP B should still be allowed
    res_b_1 = client.post(
        "/api/parse-resume",
        files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
        headers=headers_b,
    )
    assert res_b_1.status_code == 200


def test_parse_resume_rate_limit_blocks_same_account_across_ips():
    """Switching IP addresses with the same account cannot bypass the 2/day limit."""
    token_user_a = _make_test_jwt("user-uuid-alpha")
    headers_ip1 = {
        "x-forwarded-for": "203.0.113.10",
        "authorization": f"Bearer {token_user_a}",
    }
    headers_ip2 = {
        "x-forwarded-for": "198.51.100.99",
        "authorization": f"Bearer {token_user_a}",
    }

    # Account Alpha uploads twice from IP 1
    for _ in range(2):
        res = client.post(
            "/api/parse-resume",
            files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
            headers=headers_ip1,
        )
        assert res.status_code == 200

    # Same account on a brand-new IP 2 must be blocked by the account limit
    res_blocked = client.post(
        "/api/parse-resume",
        files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
        headers=headers_ip2,
    )
    assert res_blocked.status_code == 429
    assert "per account" in res_blocked.json().get("detail", "").lower()

    # Status check for same account on IP 2 must also report rate limited
    status_res = client.get("/api/rate-limit-status", headers=headers_ip2)
    assert status_res.status_code == 200
    status_data = status_res.json()
    assert status_data["isRateLimited"] is True
    assert status_data["remainingUploads"] == 0
    assert status_data["limitReason"] == "account"


def test_parse_resume_rate_limit_blocks_same_ip_across_accounts():
    """Switching accounts or logging out on the same IP cannot bypass the 2/day limit."""
    headers_user_a = {
        "x-forwarded-for": "203.0.113.55",
        "authorization": f"Bearer {_make_test_jwt('user-uuid-one')}",
    }
    headers_user_b = {
        "x-forwarded-for": "203.0.113.55",
        "authorization": f"Bearer {_make_test_jwt('user-uuid-two')}",
    }
    headers_guest = {"x-forwarded-for": "203.0.113.55"}

    # User A uploads twice from IP 203.0.113.55
    for _ in range(2):
        res = client.post(
            "/api/parse-resume",
            files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
            headers=headers_user_a,
        )
        assert res.status_code == 200

    # User B on the same IP must be blocked by IP limit
    res_user_b = client.post(
        "/api/parse-resume",
        files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
        headers=headers_user_b,
    )
    assert res_user_b.status_code == 429
    assert "per ip address" in res_user_b.json().get("detail", "").lower()

    # Logged-out guest on the same IP must also be blocked
    res_guest = client.post(
        "/api/parse-resume",
        files={"file": ("resume.txt", io.BytesIO(SAMPLE_TEXT_RESUME), "text/plain")},
        headers=headers_guest,
    )
    assert res_guest.status_code == 429


def test_invalid_uploads_do_not_consume_daily_quota():
    """400 errors (oversized or empty files) should not burn one of the 2 daily upload slots."""
    headers = {"x-forwarded-for": "192.0.2.88"}

    # Empty file -> 400
    res_empty = client.post(
        "/api/parse-resume",
        files={"file": ("empty.txt", io.BytesIO(b"   \n "), "text/plain")},
        headers=headers,
    )
    assert res_empty.status_code == 400

    # Oversized file -> 400
    res_big = client.post(
        "/api/parse-resume",
        files={"file": ("big.txt", io.BytesIO(b"x" * (5 * 1024 * 1024 + 1)), "text/plain")},
        headers=headers,
    )
    assert res_big.status_code == 400

    # Quota should still be untouched at 2/2
    status = client.get("/api/rate-limit-status", headers=headers).json()
    assert status["remainingUploads"] == 2
    assert status["usedUploads"] == 0


def test_daily_quota_resets_after_24_hours():
    """Uploads older than 24 hours expire and restore daily quota."""
    ip = "192.0.2.99"
    user_id = "user-uuid-reset"
    headers = {
        "x-forwarded-for": ip,
        "authorization": f"Bearer {_make_test_jwt(user_id)}",
    }
    expired_ts = time.time() - RATE_LIMIT_WINDOW_SECONDS - 10
    RATE_LIMIT_STORE[f"ip:{ip}"] = [expired_ts, expired_ts]
    RATE_LIMIT_STORE[f"account:{user_id}"] = [expired_ts, expired_ts]

    status = client.get("/api/rate-limit-status", headers=headers).json()
    assert status["remainingUploads"] == 2
    assert status["isRateLimited"] is False


def test_parse_resume_endpoint_accepts_docx_file():
    """Verify DOCX file upload (paragraphs + table cells) parses cleanly."""
    doc = docx.Document()
    doc.add_paragraph("Elena Cruz")
    doc.add_paragraph("Software Engineer")
    doc.add_paragraph("elena@example.com | +63 9171234567")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "SKILLS"
    table.cell(0, 1).text = "Python, React, FastAPI, PostgreSQL"
    buf = io.BytesIO()
    doc.save(buf)

    res = client.post(
        "/api/parse-resume",
        files={
            "file": (
                "resume.docx",
                io.BytesIO(buf.getvalue()),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
        headers={"x-forwarded-for": "192.0.2.120"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert data["profession"] == "it"
    assert data["resume"]["personal"]["fullName"] == "Elena Cruz"
    assert data["rateLimit"]["remainingUploads"] == 1


def test_parse_resume_endpoint_accepts_pdf_file():
    """Verify minimal valid PDF file upload extracts text and parses cleanly."""
    # Minimal single-page PDF containing plain text stream
    pdf_bytes = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n"
        b"4 0 obj << /Length 98 >> stream\n"
        b"BT /F1 12 Tf 72 720 Td (Mark Rivera) Tj 0 -20 Td (Software Developer React Python) Tj ET\n"
        b"endstream endobj\n"
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
        b"xref\n0 6\n"
        b"0000000000 65535 f \n"
        b"0000000009 00000 n \n"
        b"0000000058 00000 n \n"
        b"0000000115 00000 n \n"
        b"0000000241 00000 n \n"
        b"0000000391 00000 n \n"
        b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n461\n%%EOF\n"
    )
    res = client.post(
        "/api/parse-resume",
        files={"file": ("resume.pdf", io.BytesIO(pdf_bytes), "application/pdf")},
        headers={"x-forwarded-for": "192.0.2.121"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert data["profession"] == "it"
    assert "Mark Rivera" in data["resume"]["personal"]["fullName"]


def test_parse_achievements_unwraps_multiline_bullets():
    """Verify that multi-line wrapped bullet points in achievements are merged properly without creating phantom items."""
    sample_text = """DANIEL KANE MAPANO
IT Consultant | Project Manager
daniel@example.com | +63 9292232800 | Cebu, Philippines

ACHIEVEMENTS
Student Adviser                                     Aug 2025 - Aug 2026
Philippine Society of Information Technology Students
• Served as the strategic catalyst for organizational growth, mentoring student leaders in redefining their operational culture and
establishing a scalable framework for future leadership terms.

Project Manager — 3rd Place                          Apr 2026
UC ICT Congress - Lightning Pitch Competition
• Architected the strategic framework for Project Copra, transforming coconut waste into alternative energy and shifting the
standard for high-impact competition pitches.
"""
    result = parse_resume_fields(sample_text)
    resume = result.get("resume", {})
    achievements = resume.get("achievements", [])

    assert len(achievements) == 2, f"Expected exactly 2 achievements, got {len(achievements)}"
    
    first_ach = achievements[0]
    assert "Student Adviser" in first_ach.get("title", "")
    assert len(first_ach.get("bullets", [])) == 1
    # Check that the wrapped line was merged into the single bullet point
    assert "establishing a scalable framework for future leadership terms." in first_ach["bullets"][0]

    second_ach = achievements[1]
    assert "Project Manager" in second_ach.get("title", "")
    assert len(second_ach.get("bullets", [])) == 1
    assert "standard for high-impact competition pitches." in second_ach["bullets"][0]


def test_rate_limit_status_endpoint():
    """Verify rate-limit-status returns correct daily quota (2/24h) and rate limited flag."""
    ip_headers = {"x-forwarded-for": "192.0.2.77"}
    res = client.get("/api/rate-limit-status", headers=ip_headers)
    assert res.status_code == 200
    data = res.json()
    assert data["maxUploads"] == 2
    assert data["windowHours"] == 24
    assert data["remainingUploads"] == 2
    assert data["isRateLimited"] is False
    assert data["limitScope"] == "ip"
