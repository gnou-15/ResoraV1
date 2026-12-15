import sys
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import re
import os
import json
import io
import base64
# pyrefly: ignore [missing-import]
import time
import hashlib
from datetime import datetime, timezone, timedelta
# pyrefly: ignore [missing-import]
from dotenv import load_dotenv
# pyrefly: ignore [missing-import]
from fastapi import FastAPI, File, UploadFile, HTTPException, Header, Request
# pyrefly: ignore [missing-import]
from fastapi.middleware.cors import CORSMiddleware
# pyrefly: ignore [missing-import]
from pydantic import BaseModel
from typing import List, Dict, Any, Optional

load_dotenv()

app = FastAPI()

# ── Rate Limit Config ─────────────────────────────────────────────────────────
MAX_UPLOADS_PER_DAY = 2
RATE_LIMIT_WINDOW_SECONDS = 24 * 60 * 60  # 24 hours (1 day rolling window)

# In-memory fallback store (used when Supabase is not configured / unreachable)
# Keys are namespaced as "ip:<ip>" and "account:<user_id>"
RATE_LIMIT_STORE: Dict[str, List[float]] = {}

# Short-lived cache for verified Supabase JWTs: token_sha256 -> (user_id, expires_epoch)
_AUTH_TOKEN_CACHE: Dict[str, tuple[str, float]] = {}
_AUTH_TOKEN_CACHE_TTL = 300  # 5 minutes

# SHA-256 Parse Cache (still in-memory — this is fine, it's just a speed cache)
PARSED_PDF_CACHE: Dict[str, Dict[str, Any]] = {}
MAX_CACHE_ENTRIES = 500

# ── Supabase Client (optional — graceful fallback if not configured) ──────────
_supabase_client = None
try:
    _supabase_url = os.getenv("SUPABASE_URL", "")
    _supabase_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    if _supabase_url and _supabase_key and not _supabase_key.startswith("your-service"):
        # pyrefly: ignore [missing-import]
        from supabase import create_client  # type: ignore
        _supabase_client = create_client(_supabase_url, _supabase_key)
        print("[RATE-LIMIT] Supabase persistent rate limiter initialized.")
    else:
        print("[RATE-LIMIT] SUPABASE_SERVICE_ROLE_KEY not set - falling back to in-memory rate limiter.")
except Exception as _e:
    print(f"[RATE-LIMIT] Supabase init failed ({_e}) - falling back to in-memory rate limiter.")

def get_client_ip(request: Request) -> str:
    """Extract real client IP, respecting X-Forwarded-For when behind reverse proxies (Render, Cloudflare, etc.)."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip.strip()
    return request.client.host if request.client else "unknown"

def _decode_jwt_payload_unverified(token: str) -> Optional[Dict[str, Any]]:
    """Decode the payload segment of a JWT without signature verification."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        payload_b64 = parts[1]
        padding = "=" * (-len(payload_b64) % 4)
        decoded = base64.urlsafe_b64decode(payload_b64 + padding)
        data = json.loads(decoded.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None

def get_authenticated_user_id(request: Request) -> Optional[str]:
    """
    Extract the authenticated Supabase user ID from `Authorization: Bearer <jwt>`.
    - When Supabase is configured, the token is cryptographically verified via Supabase Auth
      (and cached briefly in memory to keep status checks fast).
    - When Supabase is NOT configured (e.g. offline/unit tests), the JWT `sub` claim is read
      so account-level rate limiting can still be tested deterministically.
    Returns None for anonymous/guest requests or invalid tokens.
    """
    auth_header = request.headers.get("authorization") or ""
    if not auth_header.lower().startswith("bearer "):
        return None
    token = auth_header[7:].strip()
    if not token:
        return None

    now = time.time()
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    cached = _AUTH_TOKEN_CACHE.get(token_hash)
    if cached and cached[1] > now:
        return cached[0]

    if _supabase_client is not None:
        try:
            user_resp = _supabase_client.auth.get_user(token)
            user_obj = getattr(user_resp, "user", None)
            user_id = getattr(user_obj, "id", None) if user_obj else None
            if user_id:
                payload = _decode_jwt_payload_unverified(token) or {}
                jwt_exp = float(payload.get("exp", now + _AUTH_TOKEN_CACHE_TTL))
                cache_until = min(now + _AUTH_TOKEN_CACHE_TTL, jwt_exp)
                if len(_AUTH_TOKEN_CACHE) >= 1000:
                    _AUTH_TOKEN_CACHE.clear()
                _AUTH_TOKEN_CACHE[token_hash] = (str(user_id), cache_until)
                return str(user_id)
        except Exception as e:
            print(f"⚠️  [AUTH] Failed to verify Bearer token with Supabase: {e}")
        return None

    # Offline / test fallback when Supabase client is unavailable
    payload = _decode_jwt_payload_unverified(token)
    if payload:
        sub = payload.get("sub")
        exp = payload.get("exp")
        if sub and (exp is None or float(exp) > now):
            return str(sub)
    return None

def _hash_ip(ip: str) -> str:
    """SHA-256 hash the IP so we never store raw IPs in Supabase."""
    return hashlib.sha256(ip.encode("utf-8")).hexdigest()

def _hash_account(user_id: str) -> str:
    """Namespaced SHA-256 hash of a user ID so it never collides with IP hashes in ip_rate_limits."""
    return hashlib.sha256(f"account:{user_id}".encode("utf-8")).hexdigest()

def _get_cutoff_iso() -> str:
    """ISO 8601 timestamp for exactly 24 hours ago (UTC), used in Supabase queries."""
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=RATE_LIMIT_WINDOW_SECONDS)
    return cutoff.isoformat()

def _compute_bucket_reset_seconds(valid_timestamps: List[float], now: float) -> int:
    """Seconds until a limited bucket drops below MAX_UPLOADS_PER_DAY."""
    if len(valid_timestamps) < MAX_UPLOADS_PER_DAY:
        return 0
    # The MAX_UPLOADS_PER_DAY-th most recent upload must expire before count < MAX_UPLOADS_PER_DAY
    sorted_desc = sorted(valid_timestamps, reverse=True)
    blocking_ts = sorted_desc[MAX_UPLOADS_PER_DAY - 1]
    return max(0, int((blocking_ts + RATE_LIMIT_WINDOW_SECONDS) - now))

def _format_reset_duration(reset_seconds: int) -> str:
    """Human-friendly remaining wait string for 429 error details."""
    if reset_seconds <= 60:
        return "less than a minute"
    hours, rem = divmod(reset_seconds, 3600)
    minutes = (rem + 59) // 60
    if minutes == 60:
        hours += 1
        minutes = 0
    if hours > 0 and minutes > 0:
        return f"{hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h"
    return f"{minutes}m"

def _evaluate_rate_limit_buckets(
    ip_timestamps: List[float],
    account_timestamps: Optional[List[float]],
    now: float,
) -> Dict[str, Any]:
    """
    Evaluate both IP and Account (if signed in) 24-hour rolling windows.
    Enforces a strict maximum of MAX_UPLOADS_PER_DAY (2) per account AND per IP address.
    """
    cutoff_epoch = now - RATE_LIMIT_WINDOW_SECONDS
    valid_ip = [t for t in ip_timestamps if t > cutoff_epoch]
    valid_account = (
        [t for t in account_timestamps if t > cutoff_epoch]
        if account_timestamps is not None
        else None
    )

    ip_used = len(valid_ip)
    account_used = len(valid_account) if valid_account is not None else 0
    ip_limited = ip_used >= MAX_UPLOADS_PER_DAY
    account_limited = valid_account is not None and account_used >= MAX_UPLOADS_PER_DAY

    effective_used = max(ip_used, account_used)
    remaining = max(0, MAX_UPLOADS_PER_DAY - effective_used)
    is_limited = ip_limited or account_limited

    if ip_limited and account_limited:
        limit_reason = "both"
    elif account_limited:
        limit_reason = "account"
    elif ip_limited:
        limit_reason = "ip"
    else:
        limit_reason = None

    ip_reset = _compute_bucket_reset_seconds(valid_ip, now) if ip_limited else 0
    account_reset = (
        _compute_bucket_reset_seconds(valid_account, now)
        if (valid_account is not None and account_limited)
        else 0
    )
    reset_seconds = max(ip_reset, account_reset) if is_limited else 0

    return {
        "maxUploads": MAX_UPLOADS_PER_DAY,
        "windowHours": 24,
        "usedUploads": effective_used,
        "remainingUploads": remaining,
        "isRateLimited": is_limited,
        "limitScope": "account_and_ip" if valid_account is not None else "ip",
        "limitReason": limit_reason,
        "ipUsed": ip_used,
        "accountUsed": account_used if valid_account is not None else None,
        "resetSeconds": reset_seconds,
    }

def _raise_rate_limit_429(status: Dict[str, Any]) -> None:
    """Raise a specific 429 HTTPException with Retry-After header."""
    reason = status.get("limitReason")
    reset_seconds = int(status.get("resetSeconds") or RATE_LIMIT_WINDOW_SECONDS)
    wait_str = _format_reset_duration(reset_seconds)

    if reason == "both":
        scope_text = "per account and IP address"
    elif reason == "account":
        scope_text = "per account"
    else:
        scope_text = "per IP address"

    raise HTTPException(
        status_code=429,
        detail=(
            f"Daily upload limit reached: Maximum {MAX_UPLOADS_PER_DAY} resume uploads "
            f"per 24 hours {scope_text}. Please try again in {wait_str}."
        ),
        headers={"Retry-After": str(reset_seconds)},
    )

# ── Supabase-backed rate limit ────────────────────────────────────────────────

def _supabase_fetch_timestamps(keys: List[str]) -> Dict[str, List[float]]:
    """Fetch 24-hour upload timestamps from Supabase ip_rate_limits for one or more hashed keys."""
    cutoff = _get_cutoff_iso()
    response = (
        _supabase_client.table("ip_rate_limits")
        .select("ip_hash, uploaded_at")
        .in_("ip_hash", keys)
        .gte("uploaded_at", cutoff)
        .execute()
    )
    grouped: Dict[str, List[float]] = {k: [] for k in keys}
    for row in (response.data or []):
        key = row.get("ip_hash")
        ts_str = row.get("uploaded_at")
        if key in grouped and ts_str:
            dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            grouped[key].append(dt.timestamp())
    return grouped

def _supabase_get_status(ip_hash: str, account_hash: Optional[str] = None) -> Dict[str, Any]:
    """Read-only 24-hour quota check against Supabase (IP + optional account)."""
    keys = [ip_hash] + ([account_hash] if account_hash else [])
    grouped = _supabase_fetch_timestamps(keys)
    now = time.time()
    return _evaluate_rate_limit_buckets(
        grouped[ip_hash],
        grouped[account_hash] if account_hash else None,
        now,
    )

def _supabase_check_and_record(ip_hash: str, account_hash: Optional[str] = None) -> Dict[str, Any]:
    """
    Check both IP and Account 24-hour quotas in Supabase.
    If either is at/over MAX_UPLOADS_PER_DAY (2), raise 429.
    Otherwise insert usage row(s) for IP (and Account if authenticated) and return updated status.
    """
    keys = [ip_hash] + ([account_hash] if account_hash else [])
    grouped = _supabase_fetch_timestamps(keys)
    now = time.time()
    status = _evaluate_rate_limit_buckets(
        grouped[ip_hash],
        grouped[account_hash] if account_hash else None,
        now,
    )
    if status["isRateLimited"]:
        _raise_rate_limit_429(status)

    rows_to_insert = [{"ip_hash": ip_hash}]
    if account_hash:
        rows_to_insert.append({"ip_hash": account_hash})
    _supabase_client.table("ip_rate_limits").insert(rows_to_insert).execute()

    grouped[ip_hash].append(now)
    if account_hash:
        grouped[account_hash].append(now)
    return _evaluate_rate_limit_buckets(
        grouped[ip_hash],
        grouped[account_hash] if account_hash else None,
        now,
    )

# ── In-memory fallback rate limit ─────────────────────────────────────────────

def _memory_prune_key(store_key: str, now: float) -> List[float]:
    cutoff_epoch = now - RATE_LIMIT_WINDOW_SECONDS
    valid = [t for t in RATE_LIMIT_STORE.get(store_key, []) if t > cutoff_epoch]
    if valid:
        RATE_LIMIT_STORE[store_key] = valid
    elif store_key in RATE_LIMIT_STORE:
        del RATE_LIMIT_STORE[store_key]
    return valid

def _memory_get_status(ip: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    now = time.time()
    ip_ts = _memory_prune_key(f"ip:{ip}", now)
    account_ts = _memory_prune_key(f"account:{user_id}", now) if user_id else None
    return _evaluate_rate_limit_buckets(ip_ts, account_ts, now)

def _memory_check_and_record(ip: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    now = time.time()
    ip_key = f"ip:{ip}"
    account_key = f"account:{user_id}" if user_id else None

    ip_ts = _memory_prune_key(ip_key, now)
    account_ts = _memory_prune_key(account_key, now) if account_key else None
    status = _evaluate_rate_limit_buckets(ip_ts, account_ts, now)
    if status["isRateLimited"]:
        _raise_rate_limit_429(status)

    ip_ts.append(now)
    RATE_LIMIT_STORE[ip_key] = ip_ts
    if account_key is not None and account_ts is not None:
        account_ts.append(now)
        RATE_LIMIT_STORE[account_key] = account_ts

    return _evaluate_rate_limit_buckets(ip_ts, account_ts, now)

# ── Public interface (routes call these functions) ────────────────────────────

def get_upload_rate_limit_status(ip: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """Read-only quota check for IP and optional authenticated user_id."""
    if _supabase_client is not None:
        try:
            return _supabase_get_status(_hash_ip(ip), _hash_account(user_id) if user_id else None)
        except Exception as e:
            print(f"⚠️  [RATE-LIMIT] Supabase error on status check, falling back to in-memory: {e}")
    return _memory_get_status(ip, user_id)

def check_upload_rate_limit(ip: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """Check quota and record an upload against IP (and account if signed in). Raises 429 if limit exceeded."""
    if _supabase_client is not None:
        try:
            return _supabase_check_and_record(_hash_ip(ip), _hash_account(user_id) if user_id else None)
        except HTTPException:
            raise  # let 429s propagate
        except Exception as e:
            print(f"⚠️  [RATE-LIMIT] Supabase error, falling back to in-memory: {e}")
    return _memory_check_and_record(ip, user_id)

def get_text_sha256(text: str) -> str:
    return hashlib.sha256(text.strip().encode('utf-8')).hexdigest()

# Enable CORS so the Vite React frontend can make requests
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Retry-After"],
)

@app.middleware("http")
async def log_requests(request: Request, call_next):
    start_time = time.time()
    response = await call_next(request)
    process_time = (time.time() - start_time) * 1000
    formatted_process_time = f"{process_time:.2f}ms"
    client_ip = request.client.host if request.client else "unknown"
    print(f"📊 [OBSERVABILITY] {request.method} {request.url.path} - Status: {response.status_code} - Latency: {formatted_process_time} - IP: {client_ip}")
    return response

@app.get("/health")
def health_check():
    return {"status": "online", "service": "Resora Python FastAPI Backend", "version": "2.5.5"}


@app.get("/api/rate-limit-status")
async def get_rate_limit_status(request: Request):
    """Check remaining daily uploads (max 2/24h) for the requesting account and IP without consuming quota."""
    ip = get_client_ip(request)
    user_id = get_authenticated_user_id(request)
    return get_upload_rate_limit_status(ip, user_id)

# --- Pydantic Data Models matching JS Resume schema ---

class Location(BaseModel):
    country: Optional[str] = ""
    state: Optional[str] = ""
    city: Optional[str] = ""
    barangay: Optional[str] = ""
    street: Optional[str] = ""

class Personal(BaseModel):
    fullName: Optional[str] = ""
    email: Optional[str] = ""
    phoneCountry: Optional[str] = ""
    phoneNumber: Optional[str] = ""
    location: Optional[Location] = None
    github: Optional[str] = ""
    linkedin: Optional[str] = ""
    portfolio: Optional[str] = ""

class EducationEntry(BaseModel):
    id: Optional[str] = ""
    school: Optional[str] = ""
    degree: Optional[str] = ""
    field: Optional[str] = ""
    endDate: Optional[str] = ""
    gpa: Optional[str] = ""
    coursework: Optional[str] = ""

class ProjectEntry(BaseModel):
    id: Optional[str] = ""
    name: Optional[str] = ""
    link: Optional[str] = ""
    stack: Optional[str] = ""
    bullets: Optional[List[str]] = []

class ExperienceEntry(BaseModel):
    id: Optional[str] = ""
    company: Optional[str] = ""
    title: Optional[str] = ""
    location: Optional[str] = ""
    startDate: Optional[str] = ""
    endDate: Optional[str] = ""
    current: Optional[bool] = False
    bullets: Optional[List[str]] = []

class CertEntry(BaseModel):
    id: Optional[str] = ""
    name: Optional[str] = ""
    issuer: Optional[str] = ""
    date: Optional[str] = ""

class AchievementEntry(BaseModel):
    id: Optional[str] = ""
    title: Optional[str] = ""
    organization: Optional[str] = ""
    date: Optional[str] = ""
    distinction: Optional[str] = ""
    bullets: Optional[List[str]] = []

class Resume(BaseModel):
    personal: Optional[Personal] = None
    headline: Optional[str] = ""
    summary: Optional[str] = ""
    technicalSkills: Optional[Dict[str, Any]] = {}
    skills: Optional[str] = ""
    clinicalSkills: Optional[List[str]] = []
    managementSkills: Optional[List[str]] = []
    subjects: Optional[List[str]] = []
    education: Optional[List[EducationEntry]] = []
    projects: Optional[List[ProjectEntry]] = []
    experience: Optional[List[ExperienceEntry]] = []
    certifications: Optional[List[CertEntry]] = []
    achievements: Optional[List[AchievementEntry]] = []
    userType: Optional[str] = "professional"

class AnalyzeRequest(BaseModel):
    resume: Resume
    profession: str = "it"

# --- AI Scorer Helpers & Mock Data ---

ACTION_VERBS = [
    'developed', 'led', 'designed', 'managed', 'optimized', 'built', 'created', 
    'implemented', 'improved', 'increased', 'decreased', 'delivered', 'automated', 
    'spearheaded', 'coordinated', 'engineered', 'launched', 'formulated', 'facilitated',
    'administered', 'structured', 'executed', 'directed', 'reduced'
]

def has_action_verb(text: str) -> bool:
    if not text:
        return False
    words = re.findall(r'\b\w+\b', text.lower())
    return any(word in ACTION_VERBS for word in words)

def has_metrics(text: str) -> bool:
    if not text:
        return False
    has_number = bool(re.search(r'\d+', text))
    has_metric_symbol = bool(re.search(r'[%$]', text))
    metric_keywords = [
        'percent', 'dollars', 'million', 'thousand', 'users', 'hours', 'weeks', 
        'months', 'years', 'increase', 'decrease', 'growth', 'reduction', 'revenue', 
        'speed', 'latency'
    ]
    has_metric_keywords = any(kw in text.lower() for kw in metric_keywords)
    return has_number or has_metric_symbol or (has_number and has_metric_keywords)

MOCK_JOBS = {
    'it': [
        { 'id': 'it-1', 'company': 'Google', 'title': 'Software Engineer', 'location': 'Mountain View, CA (Hybrid)', 'matchScore': 94, 'salary': '$135k - $175k', 'logoColor': '#4285F4' },
        { 'id': 'it-2', 'company': 'Canva', 'title': 'React Frontend Developer', 'location': 'Remote (US)', 'matchScore': 88, 'salary': '$100k - $130k', 'logoColor': '#7D2AE8' },
        { 'id': 'it-3', 'company': 'Stripe', 'title': 'Full Stack Engineer Intern', 'location': 'San Francisco, CA', 'matchScore': 78, 'salary': '$45 - $55/hr', 'logoColor': '#635BFF' },
        { 'id': 'it-4', 'company': 'AWS', 'title': 'Cloud Solutions Architect', 'location': 'Seattle, WA', 'matchScore': 65, 'salary': '$140k - $190k', 'logoColor': '#FF9900' }
    ],
    'healthcare': [
        { 'id': 'hc-1', 'company': 'Mayo Clinic', 'title': 'ICU Registered Nurse', 'location': 'Rochester, MN', 'matchScore': 95, 'salary': '$85k - $110k', 'logoColor': '#005CA9' },
        { 'id': 'hc-2', 'company': 'Cleveland Clinic', 'title': 'Clinical Nursing Supervisor', 'location': 'Cleveland, OH (On-site)', 'matchScore': 89, 'salary': '$95k - $120k', 'logoColor': '#00A499' },
        { 'id': 'hc-3', 'company': 'HCA Healthcare', 'title': 'Staff Nurse - Pediatrics', 'location': 'Nashville, TN', 'matchScore': 81, 'salary': '$75k - $90k', 'logoColor': '#D32F2F' }
    ],
    'education': [
        { 'id': 'edu-1', 'company': 'Oakridge Academy', 'title': 'High School Mathematics Teacher', 'location': 'Boston, MA', 'matchScore': 96, 'salary': '$55k - $72k', 'logoColor': '#1B5E20' },
        { 'id': 'edu-2', 'company': 'EdTech Solutions', 'title': 'Curriculum Development Specialist', 'location': 'Austin, TX (Remote)', 'matchScore': 87, 'salary': '$70k - $90k', 'logoColor': '#0D47A1' },
        { 'id': 'edu-3', 'company': 'STEM Charter School', 'title': 'Lead Robotics Instructor', 'location': 'Denver, CO', 'matchScore': 76, 'salary': '$60k - $75k', 'logoColor': '#E65100' }
    ],
    'management': [
        { 'id': 'mgt-1', 'company': 'Microsoft', 'title': 'Technical Project Manager', 'location': 'Redmond, WA (Hybrid)', 'matchScore': 93, 'salary': '$125k - $160k', 'logoColor': '#F25022' },
        { 'id': 'mgt-2', 'company': 'Salesforce', 'title': 'Agile Product Owner', 'location': 'San Francisco, CA', 'matchScore': 86, 'salary': '$110k - $145k', 'logoColor': '#00A1E0' },
        { 'id': 'mgt-3', 'company': 'Global Logistics Co.', 'title': 'Operations Lead Manager', 'location': 'Chicago, IL', 'matchScore': 74, 'salary': '$95k - $125k', 'logoColor': '#37474F' }
    ],
    'engineering': [
        { 'id': 'eng-1', 'company': 'Boeing', 'title': 'Mechanical Engineer', 'location': 'Seattle, WA (Hybrid)', 'matchScore': 92, 'salary': '$95k - $120k', 'logoColor': '#0033a0' },
        { 'id': 'eng-2', 'company': 'AECOM', 'title': 'Civil Engineer', 'location': 'Los Angeles, CA', 'matchScore': 86, 'salary': '$85k - $115k', 'logoColor': '#004B87' },
        { 'id': 'eng-3', 'company': 'Tesla', 'title': 'Electrical Design Engineer', 'location': 'Austin, TX', 'matchScore': 78, 'salary': '$110k - $145k', 'logoColor': '#CC0000' }
    ],
    'safety': [
        { 'id': 'safe-1', 'company': 'Chevron', 'title': 'EHS Manager / Safety Officer', 'location': 'Houston, TX (On-site)', 'matchScore': 93, 'salary': '$105k - $135k', 'logoColor': '#005C8F' },
        { 'id': 'safe-2', 'company': 'Turner Construction', 'title': 'Construction Safety Coordinator', 'location': 'New York, NY', 'matchScore': 87, 'salary': '$80k - $100k', 'logoColor': '#1A365D' },
        { 'id': 'safe-3', 'company': 'OSHA Solutions', 'title': 'Occupational Health Specialist', 'location': 'Chicago, IL', 'matchScore': 75, 'salary': '$75k - $95k', 'logoColor': '#4A5568' }
    ],
    'customs': [
        { 'id': 'cust-1', 'company': 'DHL Express', 'title': 'Customs Broker', 'location': 'Miami, FL (Hybrid)', 'matchScore': 91, 'salary': '$70k - $90k', 'logoColor': '#FFCC00' },
        { 'id': 'cust-2', 'company': 'FedEx Trade Networks', 'title': 'Import/Export Compliance Specialist', 'location': 'Memphis, TN', 'matchScore': 85, 'salary': '$75k - $95k', 'logoColor': '#4D148C' },
        { 'id': 'cust-3', 'company': 'Flexport', 'title': 'Trade Operations Coordinator', 'location': 'San Francisco, CA', 'matchScore': 79, 'salary': '$65k - $80k', 'logoColor': '#2D3748' }
    ],
    'business': [
        { 'id': 'biz-1', 'company': 'Deloitte', 'title': 'Staff Accountant / Auditor', 'location': 'Chicago, IL (Hybrid)', 'matchScore': 94, 'salary': '$75k - $95k', 'logoColor': '#86BC25' },
        { 'id': 'biz-2', 'company': 'Goldman Sachs', 'title': 'Senior Financial Analyst', 'location': 'New York, NY', 'matchScore': 88, 'salary': '$110k - $140k', 'logoColor': '#002E6E' },
        { 'id': 'biz-3', 'company': 'H&R Block', 'title': 'Tax Consultant Specialist', 'location': 'Remote (US)', 'matchScore': 77, 'salary': '$60k - $80k', 'logoColor': '#00A859' }
    ],
    'designer': [
        { 'id': 'dsgn-1', 'company': 'Figma', 'title': 'UI/UX Product Designer', 'location': 'San Francisco, CA (Hybrid)', 'matchScore': 93, 'salary': '$120k - $160k', 'logoColor': '#F24E1E' },
        { 'id': 'dsgn-2', 'company': 'Adobe', 'title': 'Senior Graphic Designer', 'location': 'San Jose, CA', 'matchScore': 89, 'salary': '$100k - $135k', 'logoColor': '#FF0000' },
        { 'id': 'dsgn-3', 'company': 'Mailchimp', 'title': 'Creative Specialist Intern', 'location': 'Atlanta, GA (Hybrid)', 'matchScore': 76, 'salary': '$35 - $45/hr', 'logoColor': '#FFE01B' }
    ],
    'data': [
        { 'id': 'data-1', 'company': 'Netflix', 'title': 'Data Scientist', 'location': 'Los Gatos, CA (Hybrid)', 'matchScore': 95, 'salary': '$160k - $210k', 'logoColor': '#E50914' },
        { 'id': 'data-2', 'company': 'Amazon', 'title': 'Business Intelligence Analyst', 'location': 'Seattle, WA', 'matchScore': 88, 'salary': '$95k - $130k', 'logoColor': '#FF9900' },
        { 'id': 'data-3', 'company': 'Uber', 'title': 'Data Analyst Intern', 'location': 'San Francisco, CA', 'matchScore': 80, 'salary': '$40 - $55/hr', 'logoColor': '#000000' }
    ],
    'sales': [
        { 'id': 'sales-1', 'company': 'Salesforce', 'title': 'Sales Account Executive', 'location': 'Chicago, IL (Hybrid)', 'matchScore': 92, 'salary': '$90k - $120k + Commission', 'logoColor': '#00A1E0' },
        { 'id': 'sales-2', 'company': 'HubSpot', 'title': 'Business Development Representative', 'location': 'Boston, MA', 'matchScore': 86, 'salary': '$65k - $85k base', 'logoColor': '#FF7A59' },
        { 'id': 'sales-3', 'company': 'ZoomInfo', 'title': 'Inside Sales Specialist', 'location': 'Vancouver, WA', 'matchScore': 78, 'salary': '$70k - $90k base', 'logoColor': '#1E3A8A' }
    ],
    'hr': [
        { 'id': 'hr-1', 'company': 'Meta', 'title': 'HR Business Partner (HRBP)', 'location': 'Menlo Park, CA (Hybrid)', 'matchScore': 91, 'salary': '$120k - $155k', 'logoColor': '#0668E1' },
        { 'id': 'hr-2', 'company': 'LinkedIn', 'title': 'Recruiting Coordinator', 'location': 'Sunnyvale, CA', 'matchScore': 87, 'salary': '$75k - $95k', 'logoColor': '#0A66C2' },
        { 'id': 'hr-3', 'company': 'Workday', 'title': 'Human Resources Generalist', 'location': 'Pleasanton, CA', 'matchScore': 79, 'salary': '$85k - $110k', 'logoColor': '#E28743' }
    ]
}

def calculate_job_suitability(resume: Resume, job_title: str, profession: str) -> float:
    text_content = []
    
    if resume.headline: text_content.append(resume.headline.lower())
    if resume.summary: text_content.append(resume.summary.lower())
    if resume.skills: text_content.append(resume.skills.lower())
    
    if resume.technicalSkills:
        for val in resume.technicalSkills.values():
            if isinstance(val, list):
                text_content.extend([str(s).lower() for s in val])
            elif val:
                text_content.append(str(val).lower())
                
    for exp in (resume.experience or []):
        if exp.title: text_content.append(exp.title.lower())
        if exp.company: text_content.append(exp.company.lower())
        for b in (exp.bullets or []):
            if b: text_content.append(b.lower())
            
    for proj in (resume.projects or []):
        if proj.name: text_content.append(proj.name.lower())
        if proj.stack: text_content.append(proj.stack.lower())
        for b in (proj.bullets or []):
            if b: text_content.append(b.lower())
            
    for cert in (resume.certifications or []):
        if cert.name: text_content.append(cert.name.lower())
        
    for edu in (resume.education or []):
        if edu.school: text_content.append(edu.school.lower())
        if edu.degree: text_content.append(edu.degree.lower())
        if edu.field: text_content.append(edu.field.lower())
        if edu.coursework: text_content.append(edu.coursework.lower())
        
    full_text = " ".join(text_content)
    title_lower = job_title.lower()
    
    if "cloud" in title_lower or "architect" in title_lower:
        keywords = ["aws", "azure", "gcp", "cloud", "devops", "kubernetes", "docker", "terraform"]
        if not any(kw in full_text for kw in keywords):
            return 0.25
            
    if "react" in title_lower or "frontend" in title_lower:
        keywords = ["react", "vue", "angular", "javascript", "typescript", "html", "css", "frontend"]
        if not any(kw in full_text for kw in keywords):
            return 0.35
            
    if "software engineer" in title_lower or "developer" in title_lower:
        keywords = ["developer", "engineer", "programming", "software", "code", "coding", "java", "python", "javascript", "c++", "c#", "php", "ruby", "go", "sql"]
        if not any(kw in full_text for kw in keywords):
            return 0.45
            
    return 1.0

# --- Core Analyzer Logic ---

def analyze_resume(resume: Resume, profession: str = "it") -> Dict[str, Any]:
    tips = []
    score_breakdown = {
        "contact": 0,
        "headline": 0,
        "summary": 0,
        "skills": 0,
        "experience": 0,
        "projects": 0
    }

    personal = resume.personal or Personal()
    headline = resume.headline or ""
    summary = resume.summary or ""
    technical_skills = resume.technicalSkills or {}
    education = resume.education or []
    projects = resume.projects or []
    experience = resume.experience or []
    certifications = resume.certifications or []
    achievements = resume.achievements or []
    is_student = resume.userType == "student"

    # 1. CONTACT INFO COMPLETENESS (Max 15 points)
    contact_points = 0
    if personal.email and personal.email.strip(): contact_points += 3
    else: tips.append({ "id": "email", "text": "Provide a professional email address", "impact": 3, "category": "contact", "type": "add" })

    if personal.phoneNumber and personal.phoneNumber.strip(): contact_points += 3
    else: tips.append({ "id": "phone", "text": "Add your phone number for recruiter outreach", "impact": 3, "category": "contact", "type": "add" })

    if personal.location and personal.location.city and personal.location.city.strip(): contact_points += 3
    else: tips.append({ "id": "location", "text": "Specify your location (City, Country)", "impact": 3, "category": "contact", "type": "add" })

    if personal.linkedin and personal.linkedin.strip(): contact_points += 3
    else: tips.append({ "id": "linkedin", "text": "Add your LinkedIn profile link to compare with industry benchmarks", "impact": 3, "category": "contact", "type": "add" })

    has_portfolio_or_github = (personal.github and personal.github.strip()) or (personal.portfolio and personal.portfolio.strip())
    if has_portfolio_or_github: contact_points += 3
    else:
        label = "GitHub or portfolio" if profession == "it" else "portfolio or website"
        tips.append({ "id": "portfolio", "text": f"Add a link to your {label} to showcase work", "impact": 3, "category": "contact", "type": "add" })
    score_breakdown["contact"] = contact_points

    # 2. HEADLINE & TARGET ROLE (Max 10 points)
    headline_points = 0
    if headline and headline.strip():
        if len(headline) >= 15:
            headline_points = 10
        else:
            headline_points = 6
            tips.append({ "id": "headline_len", "text": "Expand target role headline to include main keyword tags (e.g. React, Docker)", "impact": 4, "category": "headline", "type": "improve" })
    else:
        tips.append({ "id": "headline", "text": "Add a target role headline to capture ATS search filters", "impact": 10, "category": "headline", "type": "add" })
    score_breakdown["headline"] = headline_points

    # 3. PROFESSIONAL SUMMARY (Max 15 points)
    summary_points = 0
    if summary and summary.strip():
        length = len(summary)
        if 80 <= length <= 320:
            summary_points += 10
        elif length > 320:
            summary_points += 6
            tips.append({ "id": "summary_long", "text": "Shorten your summary to be more concise (under 320 characters)", "impact": 4, "category": "summary", "type": "improve" })
        else:
            summary_points += 6
            tips.append({ "id": "summary_short", "text": "Expand your summary to clearly highlight your objective and top competencies (min 80 characters)", "impact": 4, "category": "summary", "type": "improve" })

        if has_action_verb(summary):
            summary_points += 5
        else:
            tips.append({ "id": "summary_verbs", "text": "Incorporate active verbs (e.g. built, managed) in your professional summary", "impact": 5, "category": "summary", "type": "improve" })
    else:
        tips.append({ "id": "summary", "text": "Write a professional summary to quickly brief recruiters on your background", "impact": 15, "category": "summary", "type": "add" })
    score_breakdown["summary"] = summary_points

    # 4. KEY SKILLS ALIGNMENT (Max 20 points)
    skills_points = 0
    skills_count = 0

    if profession == "it":
        keys = ["languages", "frameworks", "tools", "databases", "cloud"]
        for k in keys:
            val = technical_skills.get(k, [])
            if isinstance(val, list):
                skills_count += len(val)
    else:
        raw_skills = resume.skills or ""
        if isinstance(raw_skills, str):
            skills_count = len([s for s in raw_skills.split(",") if s.strip()])
        elif isinstance(raw_skills, list):
            skills_count = len(raw_skills)

        if profession == "healthcare" and isinstance(resume.clinicalSkills, list):
            skills_count += len([s for s in resume.clinicalSkills if s])
        if profession == "management" and isinstance(resume.managementSkills, list):
            skills_count += len([s for s in resume.managementSkills if s])
        if profession == "education" and isinstance(resume.subjects, list):
            skills_count += len([s for s in resume.subjects if s])

    if skills_count >= 10:
        skills_points = 20
    elif skills_count >= 5:
        skills_points = 14
        tips.append({ "id": "skills_count_low", "text": "Include at least 10 core skills to increase ATS matching options", "impact": 6, "category": "skills", "type": "improve" })
    elif skills_count > 0:
        skills_points = 8
        tips.append({ "id": "skills_count_critical", "text": "Expand your key skills listing. Recruiters search directly for these terms", "impact": 12, "category": "skills", "type": "improve" })
    else:
        tips.append({ "id": "skills", "text": "Populate your skills list to enable industry match ranking calculations", "impact": 20, "category": "skills", "type": "add" })
    score_breakdown["skills"] = skills_points

    # 5. WORK EXPERIENCE BULLETS & QUALITY (Max 25 points)
    exp_points = 0
    filled_exp = [e for e in experience if e.company or e.title]
    
    # Collect metrics statistics and list of bullets that need metrics
    total_bullets = 0
    bullets_with_metrics = 0
    bullets_no_metrics_list = []

    for job in filled_exp:
        job_bullets = [b for b in (job.bullets or []) if b and b.strip()]
        total_bullets += len(job_bullets)
        
        for idx, bullet in enumerate(job_bullets):
            if has_metrics(bullet):
                bullets_with_metrics += 1
            else:
                bullets_no_metrics_list.append({
                    "jobId": job.id,
                    "company": job.company or "Current Role",
                    "bulletIndex": idx,
                    "text": bullet
                })

    metric_percentage = (bullets_with_metrics / total_bullets) if total_bullets > 0 else 0

    if is_student:
        # --- Student Experience Rubric (Max 25 points) ---
        if len(filled_exp) > 0:
            exp_points += 10 # has experience base

            # Bullets count check (min 2 bullets)
            if total_bullets >= 2:
                exp_points += 5
            else:
                tips.append({ "id": "exp_bullets_count", "text": "Add more descriptive bullet points under your experiences (minimum 2 total)", "impact": 5, "category": "experience", "type": "improve" })

            # Metrics check
            if metric_percentage >= 0.5:
                exp_points += 10
            elif metric_percentage >= 0.2:
                exp_points += 6
                tips.append({ 
                    "id": "exp_metrics_low", 
                    "text": "Add quantifiable metrics to your work or student Org bullets to prove impact!", 
                    "impact": 4, 
                    "category": "experience", 
                    "type": "improve",
                    "fixable": True,
                    "bulletsToFix": bullets_no_metrics_list
                })
            else:
                exp_points += 2
                tips.append({ 
                    "id": "exp_metrics_missing", 
                    "text": "Incorporate quantifiable results (percentages, sizes, frequencies) in experience bullets.", 
                    "impact": 8, 
                    "category": "experience", 
                    "type": "improve",
                    "fixable": True,
                    "bulletsToFix": bullets_no_metrics_list
                })
        else:
            # Students get a default 12 points floor so lack of formal work history doesn't tank their score
            exp_points = 12
            tips.append({ 
                "id": "experience", 
                "text": "Add internships, part-time jobs, or school Org leadership roles to demonstrate initial experience.", 
                "impact": 13, 
                "category": "experience", 
                "type": "add" 
            })
    else:
        # --- Professional Experience Rubric (Max 25 points) ---
        if len(filled_exp) > 0:
            exp_points += 10 # has experience base

            # Career depth: Multiple roles preferred
            if len(filled_exp) >= 2:
                exp_points += 5
            else:
                tips.append({ "id": "exp_roles_count", "text": "Add previous professional roles to demonstrate career progression.", "impact": 5, "category": "experience", "type": "improve" })

            # Bullets depth (min 3 per role or 5 total)
            if total_bullets >= 5:
                exp_points += 5
            else:
                tips.append({ "id": "exp_bullets_count", "text": "Add more accomplishments and bullet points under your professional experiences.", "impact": 5, "category": "experience", "type": "improve" })

            # Metrics checks
            if metric_percentage >= 0.5:
                exp_points += 5
            elif metric_percentage >= 0.2:
                exp_points += 3
                tips.append({ 
                    "id": "exp_metrics_low", 
                    "text": "Fewer than 50% of your experience bullets contain quantifiable results (%, numbers). Add metrics to prove impact!", 
                    "impact": 2, 
                    "category": "experience", 
                    "type": "improve",
                    "fixable": True,
                    "bulletsToFix": bullets_no_metrics_list
                })
            else:
                exp_points += 1
                tips.append({ 
                    "id": "exp_metrics_missing", 
                    "text": "Incorporate quantifiable results (percentages, revenue, savings, team scale) into your work experience bullets.", 
                    "impact": 4, 
                    "category": "experience", 
                    "type": "improve",
                    "fixable": True,
                    "bulletsToFix": bullets_no_metrics_list
                })
        else:
            # Professionals get no floor points if experience is empty
            exp_points = 0
            tips.append({ 
                "id": "experience", 
                "text": "Add your work experience history to demonstrate your career track record.", 
                "impact": 25, 
                "category": "experience", 
                "type": "add" 
            })
    score_breakdown["experience"] = exp_points

    # 6. PROJECTS & CERTIFICATIONS & EXTRA (Max 15 points in breakdown)
    projects_breakdown_points = 0
    filled_projects = [p for p in projects if p.name]
    filled_education = [e for e in education if e.school or e.degree]

    if is_student:
        # Student Rubric: Education (15) + Projects (10) + Achievements (5) + Certs (5) = 35 total raw points
        student_raw_extra = 0

        # Education
        if len(filled_education) > 0:
            student_raw_extra += 5
            has_gpa = any(e.gpa and e.gpa.strip() for e in filled_education)
            if has_gpa: student_raw_extra += 5
            else: tips.append({ "id": "edu_gpa", "text": "Include your GPA if it is 3.0 or higher.", "impact": 5, "category": "education", "type": "improve" })

            has_coursework = any(e.coursework and e.coursework.strip() for e in filled_education)
            if has_coursework: student_raw_extra += 5
            else: tips.append({ "id": "edu_coursework", "text": "Add relevant coursework to showcase your academic focus.", "impact": 5, "category": "education", "type": "improve" })
        else:
            tips.append({ "id": "education", "text": "Add your university or college education details.", "impact": 15, "category": "education", "type": "add" })

        # Projects
        if len(filled_projects) > 0:
            student_raw_extra += 5
            has_stack = any(p.stack and p.stack.strip() for p in filled_projects)
            if has_stack: student_raw_extra += 2
            else: tips.append({ "id": "proj_stack", "text": "Specify a tech stack for each of your projects", "impact": 2, "category": "projects", "type": "improve" })

            has_bullets = any(p.bullets and any(b and b.strip() for b in p.bullets) for p in filled_projects)
            if has_bullets: student_raw_extra += 3
        else:
            tips.append({ "id": "projects", "text": "Add relevant projects to showcase practical application of your skills.", "impact": 10, "category": "projects", "type": "add" })

        # Achievements
        filled_achievements = [a for a in achievements if a.title]
        if len(filled_achievements) > 0:
            student_raw_extra += 5
        else:
            tips.append({ "id": "achievements", "text": "Include honors, scholarship recognition, or coding competition achievements.", "impact": 5, "category": "projects", "type": "add" })

        # Certifications
        filled_certs = [c for c in certifications if c.name]
        if len(filled_certs) > 0:
            student_raw_extra += 5

        # Scale 35 max raw points to 15 max breakdown points
        projects_breakdown_points = round((student_raw_extra / 35) * 15)

    else:
        # Professional Rubric: Education (5) + Projects (10) + Certs (10) = 25 total raw points
        # Achievements/GPA/Coursework are hidden/ignored entirely
        prof_raw_extra = 0

        # Education
        if len(filled_education) > 0:
            prof_raw_extra += 5
        else:
            tips.append({ "id": "education", "text": "Add your university or college education details.", "impact": 5, "category": "education", "type": "add" })

        # Projects
        if len(filled_projects) > 0:
            prof_raw_extra += 5
            has_stack = any(p.stack and p.stack.strip() for p in filled_projects)
            if has_stack: prof_raw_extra += 2
            else: tips.append({ "id": "proj_stack", "text": "Specify a tech stack for each of your projects", "impact": 2, "category": "projects", "type": "improve" })

            has_bullets = any(p.bullets and any(b and b.strip() for b in p.bullets) for p in filled_projects)
            if has_bullets: prof_raw_extra += 3
        else:
            tips.append({ "id": "projects", "text": "Add relevant projects to showcase practical application of your skills.", "impact": 10, "category": "projects", "type": "add" })

        # Certifications
        filled_certs = [c for c in certifications if c.name]
        if len(filled_certs) > 0:
            prof_raw_extra += 10
        else:
            tips.append({ "id": "certifications", "text": "Add industry-standard certifications to prove expertise.", "impact": 10, "category": "projects", "type": "add" })

        # Scale 25 max raw points to 15 max breakdown points
        projects_breakdown_points = round((prof_raw_extra / 25) * 15)
    
    score_breakdown["projects"] = projects_breakdown_points

    # Calculate final score as the sum of all scaled scoreBreakdown values
    score_sum = sum(score_breakdown.values())
    final_score = max(15, min(100, round(score_sum)))

    # Generate percentiles and placement prompts
    placement = "Needs Optimization"
    placement_color = "#ef4444"
    acceptance_percentage = 15
    mascot_mood = "normal"

    if final_score >= 90:
        placement = "Top 5% of Applicants"
        placement_color = "#16a34a"
        acceptance_percentage = 95
        mascot_mood = "excited"
    elif final_score >= 75:
        placement = "Top 15% of Applicants"
        placement_color = "#10b981"
        acceptance_percentage = 85
        mascot_mood = "normal"
    elif final_score >= 60:
        placement = "Top 30% of Applicants"
        placement_color = "#eab308"
        acceptance_percentage = 65
        mascot_mood = "normal"
    elif final_score >= 40:
        placement = "Top 50% of Applicants"
        placement_color = "#f97316"
        acceptance_percentage = 42
        mascot_mood = "normal"
    else:
        placement = "Needs Structural Fixes (Bottom 50%)"
        placement_color = "#ef4444"
        acceptance_percentage = 18
        mascot_mood = "shy"

    # Fetch corresponding jobs
    jobs = MOCK_JOBS.get(profession, MOCK_JOBS['it'])
    calibrated_jobs = []
    for job in jobs:
        user_offset = round((final_score - 50) * 0.4)
        base_match = job['matchScore'] + user_offset
        
        # Calculate suitability based on resume keywords
        suitability = calculate_job_suitability(resume, job['title'], profession)
        final_match = round(base_match * suitability)
        
        dynamic_match = min(99, max(15, final_match))
        calibrated_jobs.append({**job, "matchScore": dynamic_match})

    return {
        "score": final_score,
        "placement": placement,
        "placementColor": placement_color,
        "acceptancePercentage": acceptance_percentage,
        "mascotMood": mascot_mood,
        "tips": tips,
        "scoreBreakdown": score_breakdown,
        "jobs": calibrated_jobs
    }

@app.get("/")
def read_root():
    return {"status": "online", "message": "Resora Resume Analyzer API is running!"}

@app.post("/analyze")
def analyze(req: AnalyzeRequest):
    return analyze_resume(req.resume, req.profession)


def clean_extracted_text(raw_text: str) -> str:
    """Normalize bullet symbols, quotes, and dashes to make parsing robust."""
    if not raw_text:
        return ""
    # Standardize bullet characters to •
    t = re.sub(r'[\u2022\u25cf\u25aa\u25cb\uf0b7\u2023\u2043\u25e6\u2219]', '• ', raw_text)
    # Standardize unicode dashes and quotes
    t = t.replace('\u2013', '-').replace('\u2014', '-').replace('\u2018', "'").replace('\u2019', "'").replace('\u201c', '"').replace('\u201d', '"')
    return t


def extract_text_from_file(filename: str, content: bytes) -> str:
    ext = filename.lower().split('.')[-1]
    if ext == 'pdf':
        try:
            import pypdf
            reader = pypdf.PdfReader(io.BytesIO(content))
            pages_text = []
            for page in reader.pages:
                txt = page.extract_text()
                if txt:
                    pages_text.append(txt)
            extracted = "\n".join(pages_text)
            if extracted.strip():
                cleaned = clean_extracted_text(extracted)
                print(f"📄 Extracted {len(cleaned)} characters from PDF via pypdf")
                return cleaned
        except Exception as e:
            print(f"❌ Error reading PDF with pypdf: {e}")

        # Fallback for PDFs where pypdf returns empty or errors out
        try:
            raw_text = content.decode('latin-1', errors='ignore')
            # Extract plain text words from stream
            cleaned = re.sub(r'[^\x20-\x7E\n\r\t]', ' ', raw_text)
            cleaned = re.sub(r'\s+', ' ', cleaned)
            if len(cleaned.strip()) > 50:
                cleaned = clean_extracted_text(cleaned)
                print(f"📄 Extracted {len(cleaned)} characters from PDF via raw stream fallback")
                return cleaned
        except Exception as e:
            print(f"❌ Error in raw PDF fallback: {e}")
        return ""
    elif ext in ['docx', 'doc']:
        try:
            import docx
            doc = docx.Document(io.BytesIO(content))
            parts = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
            # Also extract text from tables (common in formatted DOCX resumes)
            for table in doc.tables:
                for row in table.rows:
                    row_cells = []
                    seen_cell_ids = set()
                    for cell in row.cells:
                        cell_id = id(cell._tc)
                        if cell_id in seen_cell_ids:
                            continue
                        seen_cell_ids.add(cell_id)
                        cell_text = cell.text.strip()
                        if cell_text:
                            row_cells.append(cell_text)
                    if row_cells:
                        parts.append(" | ".join(row_cells))
            extracted = clean_extracted_text("\n".join(parts))
            print(f"📄 Extracted {len(extracted)} characters from DOCX")
            return extracted
        except Exception as e:
            print(f"❌ Error reading DOCX: {e}")
            return ""
    else:
        try:
            extracted = content.decode('utf-8', errors='ignore')
            print(f"📄 Extracted {len(extracted)} characters from plain text file")
            return extracted
        except Exception:
            return ""


def detect_profession_from_text(text: str) -> str:
    t = (text or "").lower()
    if not t.strip():
        return "general"

    CATEGORY_PATTERNS = {
        "it": [
            r'\b(developer|software|programmer|full[- ]stack|web|frontend|backend|react|node|coding|programming|tech|technology|computer|\bit\b|\bbsit\b|\bcs\b|software engineer|it engineer|systems engineer|devops|it consultant|information technology|sql|python|javascript|php|java|c\+\+|c#|git|docker|vite|aws|database)\b'
        ],
        "healthcare": [
            r'\b(nurse|doctor|clinic|health|patient|rn|lpn|clinical|medical|hospital|physician|phlebotomist|nursing|emr|medication)\b'
        ],
        "education": [
            r'\b(teacher|instructor|professor|tutor|education|school|teaching|classroom|curriculum|pedagogy|lesson plan|academic)\b'
        ],
        "management": [
            r'\b(project manager|product manager|operations manager|scrum master|agile|pmp|program manager|general manager|operations lead)\b'
        ],
        "engineering": [
            r'\b(civil engineer|mechanical engineer|electrical engineer|chemical engineer|industrial engineer|safety engineer|cad|autocad|structural engineer)\b'
        ],
        "safety": [
            r'\b(safety officer|safety coordinator|ehs|occupational safety|safety inspector|osha|site safety)\b'
        ],
        "customs": [
            r'\b(customs broker|tariff|declarant|import/export|customs compliance|trade compliance|customs clearance)\b'
        ],
        "business": [
            r'\b(accountant|accountancy|cpa|bookkeeper|financial analyst|business admin|finance|auditor|accounting|tax consultant)\b'
        ],
        "designer": [
            r'\b(graphic designer|ui/ux|ux designer|ui designer|illustrator|creative director|art director|photoshop|figma|adobe)\b'
        ],
        "data": [
            r'\b(data analyst|data scientist|business intelligence|bi analyst|machine learning|data engineer|data mining|tableau|power bi)\b'
        ],
        "sales": [
            r'\b(sales representative|account executive|business development|inside sales|telemarketing|sales manager|consultative selling)\b'
        ],
        "hr": [
            r'\b(human resources|hrbp|recruiter|onboarding|recruitment|psychology|psychologist|counselor|social worker|therapist|behavioral health)\b'
        ]
    }

    scores = {cat: 0 for cat in CATEGORY_PATTERNS}

    for cat, patterns in CATEGORY_PATTERNS.items():
        for pat in patterns:
            matches = re.findall(pat, t)
            scores[cat] += len(matches)

    best_cat, best_score = max(scores.items(), key=lambda item: item[1])

    if best_score > 0:
        return best_cat
    return "general"


def parse_resume_fields(text: str) -> Dict[str, Any]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return {"profession": "general", "resume": {}}

    full_name = lines[0].strip()

    headline = ""
    if len(lines) > 1 and not re.search(r'[@\+0-9]', lines[1]) and not any(kw in lines[1].upper() for kw in ['SUMMARY', 'EXPERIENCE', 'EDUCATION', 'SKILLS']):
        headline = lines[1].strip()

    email = ""
    phone = ""
    location_str = ""
    github = ""
    linkedin = ""
    portfolio = ""

    for l in lines[1:8]:
        em = re.search(r'[\w\.-]+@[\w\.-]+\.\w+', l)
        if em and not email:
            email = em.group(0)
        ph = re.search(r'(\+?\d{1,3}[\s\.-]?)?\(?\d{2,4}\)?[\s\.-]?\d{3,4}[\s\.-]?\d{3,4}', l)
        if ph and not phone:
            phone = ph.group(0).strip()
        gh = re.search(r'github\.com/([\w-]+)', l, re.IGNORECASE)
        if gh and not github:
            github = f"github.com/{gh.group(1)}"
        li = re.search(r'linkedin\.com/(?:in/)?([\w-]+)', l, re.IGNORECASE)
        if li and not linkedin:
            linkedin = f"linkedin.com/in/{li.group(1)}"
        loc = re.search(r'([A-Za-z\s-]+,\s*[A-Za-z\s-]+,\s*[A-Za-z\s-]+)', l)
        if loc and not location_str:
            location_str = loc.group(0)

    city, state, country = "", "", ""
    if location_str:
        parts = [p.strip() for p in location_str.split(',')]
        if len(parts) >= 3:
            city, state, country = parts[0], parts[1], parts[2]
        elif len(parts) == 2:
            city, country = parts[0], parts[1]

    SECTION_HEADERS = {
        'SUMMARY': ['PROFESSIONAL SUMMARY', 'SUMMARY', 'ABOUT ME', 'PROFILE', 'OBJECTIVE'],
        'SKILLS': ['TECHNICAL SKILLS', 'SKILLS', 'CORE COMPETENCIES', 'COMPETENCIES'],
        'EDUCATION': ['EDUCATION', 'ACADEMIC BACKGROUND'],
        'PROJECTS': ['TECHNICAL PROJECTS', 'PROJECTS', 'KEY PROJECTS'],
        'ACHIEVEMENTS': ['ACHIEVEMENTS', 'HONORS & AWARDS', 'AWARDS & ACHIEVEMENTS', 'HONORS'],
        'EXPERIENCE': ['EXPERIENCE', 'WORK EXPERIENCE', 'EMPLOYMENT HISTORY', 'WORK HISTORY']
    }

    def match_header(line):
        upper_line = line.upper().strip()
        for sec_key, keywords in SECTION_HEADERS.items():
            if upper_line in keywords or any(upper_line == kw for kw in keywords):
                return sec_key
        return None

    sections = {}
    current_section = "HEADER"
    sections[current_section] = []

    for line in lines:
        matched = match_header(line)
        if matched:
            current_section = matched
            if current_section not in sections:
                sections[current_section] = []
        else:
            sections.setdefault(current_section, []).append(line)

    summary = " ".join(sections.get('SUMMARY', []))

    skills_lines = sections.get('SKILLS', [])
    technical_skills = {}
    general_skills = []

    for sl in skills_lines:
        if ':' in sl:
            cat, val = sl.split(':', 1)
            cat_key = cat.strip().lower()
            technical_skills[cat_key] = val.strip()
            general_skills.append(val.strip())
        else:
            general_skills.append(sl.strip())

    edu_lines = sections.get('EDUCATION', [])
    education_entries = []
    if edu_lines:
        school = ""
        degree = ""
        gpa = ""
        end_date = ""
        for el in edu_lines:
            if re.search(r'GPA|Grade|Honors', el, re.IGNORECASE):
                parts = [p.strip() for p in el.split('|')]
                degree = parts[0]
                for p in parts[1:]:
                    if 'GPA' in p.upper():
                        raw_gpa = p.split(':')[-1].strip()
                        date_m = re.search(r'((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec|\d{4})[\s\w-]*\d{4}|\b(?:19|20)\d{2}\b)', raw_gpa, re.IGNORECASE)
                        if date_m:
                            end_date = date_m.group(0).strip()
                            gpa = re.sub(re.escape(end_date), '', raw_gpa).strip()
                        else:
                            gpa = raw_gpa
            elif any(w in el.lower() for w in ['university', 'college', 'school', 'academy', 'institute']):
                school = el
            elif re.search(r'(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec|\d{4})', el):
                end_date = el
            elif not degree:
                degree = el

        if school or degree:
            education_entries.append({
                "id": "edu-1",
                "school": school,
                "degree": degree,
                "field": "",
                "endDate": end_date,
                "gpa": gpa,
                "coursework": ""
            })

    proj_lines = sections.get('PROJECTS', [])
    project_entries = []
    if proj_lines:
        curr_proj = None
        for pl in proj_lines:
            pl_clean = pl.strip()
            if not pl_clean:
                continue

            is_bullet = pl_clean.startswith('•') or pl_clean.startswith('-') or pl_clean.startswith('*')

            if is_bullet:
                bullet_txt = re.sub(r'^[•\-\*\s]+', '', pl_clean).strip()
                if curr_proj:
                    curr_proj['bullets'].append(bullet_txt)
                else:
                    curr_proj = {"id": f"proj-{len(project_entries)+1}", "name": "Project", "link": "", "stack": "", "bullets": [bullet_txt]}
            elif pl_clean.lower().startswith('tech stack:'):
                if curr_proj:
                    curr_proj['stack'] = pl_clean.split(':', 1)[1].strip()
            elif '|' in pl_clean or (any(ext in pl_clean.lower() for ext in ['.com', '.dev', '.app', '.io', 'http', 'github'])):
                if curr_proj:
                    project_entries.append(curr_proj)
                parts = [p.strip() for p in pl_clean.split('|')]
                name = parts[0]
                link = parts[1] if len(parts) > 1 else ""
                curr_proj = {"id": f"proj-{len(project_entries)+1}", "name": name, "link": link, "stack": "", "bullets": []}
            elif curr_proj:
                if curr_proj['bullets']:
                    # Wrap continuation of previous bullet point
                    curr_proj['bullets'][-1] = (curr_proj['bullets'][-1] + " " + pl_clean).strip()
                elif not curr_proj['name']:
                    curr_proj['name'] = pl_clean
                elif not curr_proj['stack']:
                    curr_proj['stack'] = pl_clean

        if curr_proj:
            project_entries.append(curr_proj)

    achieve_lines = sections.get('ACHIEVEMENTS', [])
    achievement_entries = []
    if achieve_lines:
        curr_ach = None
        for al in achieve_lines:
            al_clean = al.strip()
            if not al_clean:
                continue

            is_bullet = al_clean.startswith('•') or al_clean.startswith('-') or al_clean.startswith('*')
            date_match = re.search(r'((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec|\d{4})[\s\w-]*\d{4}|\b(?:19|20)\d{2}\b)', al_clean, re.IGNORECASE)

            if is_bullet:
                bullet_txt = re.sub(r'^[•\-\*\s]+', '', al_clean).strip()
                if curr_ach:
                    curr_ach['bullets'].append(bullet_txt)
                else:
                    curr_ach = {"id": f"ach-{len(achievement_entries)+1}", "title": "Achievement", "organization": "", "date": "", "bullets": [bullet_txt]}
            elif curr_ach and curr_ach['bullets']:
                normalized_spaces = re.sub(r'\s+', ' ', al_clean)
                has_role_keyword = any(kw in normalized_spaces.lower() for kw in ['president', 'adviser', 'finalist', 'place', 'champion', 'winner', 'lead', 'manager', 'officer', 'director', 'congress', 'competition', 'hackathon', 'award', 'honor'])
                has_date_and_not_sentence = bool(date_match and not al_clean.endswith('.'))
                is_short_title = bool(has_role_keyword and len(normalized_spaces) <= 65 and not al_clean.endswith('.'))

                if has_date_and_not_sentence or is_short_title:
                    # Save previous achievement entry and begin new one
                    if curr_ach['title'] or curr_ach['bullets']:
                        achievement_entries.append(curr_ach)
                    extracted_date = date_match.group(0).strip() if date_match else ""
                    title_text = re.sub(re.escape(extracted_date), '', al_clean).strip() if extracted_date else al_clean
                    curr_ach = {
                        "id": f"ach-{len(achievement_entries)+1}",
                        "title": title_text or al_clean,
                        "organization": "",
                        "date": extracted_date,
                        "bullets": []
                    }
                else:
                    # Wrapped line belonging to previous bullet!
                    curr_ach['bullets'][-1] = (curr_ach['bullets'][-1] + " " + al_clean).strip()
            else:
                # No bullets yet for curr_ach: setting title, organization, or date
                extracted_date = date_match.group(0).strip() if date_match else ""
                clean_title = re.sub(re.escape(extracted_date), '', al_clean).strip() if extracted_date else al_clean

                if not curr_ach:
                    curr_ach = {
                        "id": f"ach-{len(achievement_entries)+1}",
                        "title": clean_title or al_clean,
                        "organization": "",
                        "date": extracted_date,
                        "bullets": []
                    }
                elif not curr_ach['organization']:
                    curr_ach['organization'] = clean_title or al_clean
                    if extracted_date and not curr_ach['date']:
                        curr_ach['date'] = extracted_date
                else:
                    if extracted_date and not curr_ach['date']:
                        curr_ach['date'] = extracted_date
                    else:
                        if curr_ach['bullets']:
                            curr_ach['bullets'][-1] = (curr_ach['bullets'][-1] + " " + al_clean).strip()
                        else:
                            curr_ach['bullets'].append(al_clean)

        if curr_ach and (curr_ach['title'] or curr_ach['bullets']):
            achievement_entries.append(curr_ach)

    exp_lines = sections.get('EXPERIENCE', [])
    experience_entries = []
    if exp_lines:
        curr_exp = None
        for el in exp_lines:
            el_clean = el.strip()
            if not el_clean:
                continue

            is_bullet = el_clean.startswith('•') or el_clean.startswith('-') or el_clean.startswith('*')
            date_match = re.search(r'((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec|\d{4})[\s\w-]*\d{4}|\b(?:19|20)\d{2}\b)', el_clean, re.IGNORECASE)

            if is_bullet:
                bullet_txt = re.sub(r'^[•\-\*\s]+', '', el_clean).strip()
                if curr_exp:
                    curr_exp['bullets'].append(bullet_txt)
                else:
                    curr_exp = {
                        "id": f"exp-{len(experience_entries)+1}",
                        "company": "",
                        "title": "Experience",
                        "location": "",
                        "startDate": "",
                        "endDate": "",
                        "current": False,
                        "bullets": [bullet_txt]
                    }
            elif curr_exp and curr_exp['bullets']:
                # If we already have bullets, check if this is a new job header or a wrapped bullet continuation
                if '|' in el_clean or (date_match and len(el_clean) <= 45 and not el_clean.endswith('.')):
                    if curr_exp['title'] or curr_exp['company'] or curr_exp['bullets']:
                        experience_entries.append(curr_exp)
                    curr_exp = {
                        "id": f"exp-{len(experience_entries)+1}",
                        "company": "",
                        "title": el_clean,
                        "location": "",
                        "startDate": "",
                        "endDate": "",
                        "current": False,
                        "bullets": []
                    }
                else:
                    curr_exp['bullets'][-1] = (curr_exp['bullets'][-1] + " " + el_clean).strip()
            elif '|' in el_clean and curr_exp:
                parts = [p.strip() for p in el_clean.split('|')]
                curr_exp['company'] = parts[0]
            elif not curr_exp:
                extracted_date = date_match.group(0).strip() if date_match else ""
                title_txt = re.sub(re.escape(extracted_date), '', el_clean).strip() if extracted_date else el_clean
                start_d, end_d = "", ""
                if extracted_date:
                    if '-' in extracted_date:
                        d_parts = extracted_date.split('-', 1)
                        start_d = d_parts[0].strip()
                        end_d = d_parts[1].strip()
                    else:
                        end_d = extracted_date
                curr_exp = {
                    "id": f"exp-{len(experience_entries)+1}",
                    "company": "",
                    "title": title_txt or el_clean,
                    "location": "",
                    "startDate": extracted_date.split('-')[0].strip() if '-' in extracted_date else "",
                    "endDate": extracted_date.split('-')[-1].strip() if extracted_date else "",
                    "current": "present" in el_clean.lower(),
                    "bullets": []
                }
            elif curr_exp and not curr_exp['company']:
                curr_exp['company'] = el_clean
            elif curr_exp:
                if curr_exp['bullets']:
                    curr_exp['bullets'][-1] = (curr_exp['bullets'][-1] + " " + el_clean).strip()
                else:
                    curr_exp['bullets'].append(el_clean)

        if curr_exp:
            experience_entries.append(curr_exp)

    detected_prof = detect_profession_from_text(text)

    is_ph = "+63" in phone or "Philippines" in text
    return {
        "profession": detected_prof,
        "rawText": text,
        "resume": {
            "personal": {
                "fullName": full_name,
                "email": email,
                "phoneCountry": "+63" if is_ph else "+1",
                "phoneNumber": re.sub(r'^\+(?:63|1)\s*', '', phone) if phone else "",
                "location": {
                    "country": country or ("Philippines" if is_ph else "USA"),
                    "state": state,
                    "city": city,
                    "barangay": "",
                    "street": ""
                },
                "github": github,
                "linkedin": linkedin,
                "portfolio": portfolio
            },
            "headline": headline,
            "summary": summary,
            "skills": ", ".join(general_skills),
            "technicalSkills": technical_skills,
            "education": education_entries,
            "projects": project_entries,
            "achievements": achievement_entries,
            "experience": experience_entries,
            # Student detection: no real work experience (company+title) but has education
            "userType": "student" if (
                not any(
                    (e.get("company", "") or "").strip() and (e.get("title", "") or "").strip()
                    for e in experience_entries
                ) and education_entries
            ) else "professional"
        }
    }


GROQ_SYSTEM_PROMPT = """
You are an expert AI Resume Parser. Your task is to extract structured JSON data from raw resume text with 100% precision.

Return ONLY a valid JSON object matching the exact schema below.

JSON SCHEMA:
{
  "profession": "<one of: 'it', 'healthcare', 'education', 'management', 'engineering', 'safety', 'customs', 'business', 'designer', 'data', 'sales', 'hr', 'general'>",
  "resume": {
    "personal": {
      "fullName": "<string>",
      "email": "<string>",
      "phoneCountry": "<country code, e.g. +63 or +1>",
      "phoneNumber": "<string without country code, e.g. 9292232800>",
      "location": {
        "country": "<string, e.g. Philippines>",
        "state": "<string, e.g. Cebu>",
        "city": "<string, e.g. Lapu-Lapu>",
        "barangay": "",
        "street": ""
      },
      "github": "<string, e.g. github.com/username>",
      "linkedin": "<string, e.g. linkedin.com/in/username>",
      "portfolio": "<string, e.g. personal website or portfolio link>"
    },
    "headline": "<string, target role or headline below name, e.g. IT Consultant | Project Manager>",
    "summary": "<string, complete professional summary paragraph>",
    "skills": "<comma-separated list of all core skills>",
    "technicalSkills": {
      "languages": "<comma separated, e.g. PHP, Python, SQL, C++, Java, C#, JavaScript>",
      "frameworks": "<comma separated, e.g. React, Express, Next.js>",
      "tools": "<comma separated, e.g. Git, Vite, npm, GitHub Actions, Docker>",
      "databases": "<comma separated, e.g. MySQL, PostgreSQL, SQLite>",
      "cloud": "<comma separated, e.g. AWS>"
    },
    "education": [
      {
        "id": "edu-1",
        "school": "<string, e.g. University of Cebu Lapu-Lapu & Mandaue>",
        "degree": "<string, e.g. B.S. Information Technology>",
        "field": "<string>",
        "endDate": "<string, e.g. June 2026>",
        "gpa": "<string, e.g. 1.3>",
        "coursework": "<string>"
      }
    ],
    "projects": [
      {
        "id": "proj-1",
        "name": "<string, project title>",
        "link": "<string, project url/domain>",
        "stack": "<string, technologies used>",
        "bullets": ["<complete, un-truncated sentence 1>", "<complete, un-truncated sentence 2>"]
      }
    ],
    "achievements": [
      {
        "id": "ach-1",
        "title": "<string, the role or award title, e.g. Student Adviser, Project Manager — 3rd Place, President, Grand Finalist>",
        "organization": "<string, the organization or event name, e.g. Philippine Society of Information Technology Students, UC ICT Congress - Lightning Pitch Competition, PropTech Philippines Hackathon>",
        "date": "<string, date range, e.g. Aug 2025 - Aug 2026, Apr 2026, Jan 2026>",
        "bullets": ["<complete, un-truncated bullet point description>"]
      }
    ],
    "certifications": [
      {
        "id": "cert-1",
        "name": "<string, certification name>",
        "issuer": "<string, issuing organization>",
        "date": "<string, date issued>"
      }
    ],
    "experience": [
      {
        "id": "exp-1",
        "company": "<string, company or organization name>",
        "title": "<string, job title/role>",
        "location": "<string, company location>",
        "startDate": "<string, e.g. Aug 2020>",
        "endDate": "<string, e.g. Jul 2022 or Present>",
        "current": false,
        "bullets": ["<complete, un-truncated bullet point description>"]
      }
    ],
    "userType": "<'student' if the person has NO paid work experience (experience array empty or all entries lack a real company+title) AND has education entries; otherwise 'professional'>"
  }
}

CRITICAL RULES:
1. UNWRAP MULTI-LINE BULLETS: In PDF text, long sentences wrap across multiple lines. You MUST join these wrapped lines into a single, cohesive, complete bullet point. NEVER truncate a sentence or turn the continuation of a sentence into a new title or item!
2. ACHIEVEMENTS & AWARDS:
   - 'title': The specific award or role (e.g. "Student Adviser", "Project Manager — 3rd Place", "Project Manager — Grand Finalist", "President").
   - 'organization': The organization, competition, or hackathon (e.g. "Philippine Society of Information Technology Students", "UC ICT Congress - Lightning Pitch Competition", "PropTech Philippines Hackathon").
   - 'date': The exact date or range (e.g. "Aug 2025 - Aug 2026", "Apr 2026", "Jan 2026", "Aug 2024 - Aug 2025").
   - 'bullets': Contains the full descriptive text of what was accomplished without cutting off words.
3. PROFESSION DETECTION: Detect profession from: 'it', 'healthcare', 'education', 'management', 'engineering', 'safety', 'customs', 'business', 'designer', 'data', 'sales', 'hr', or 'general'.
4. TECHNICAL SKILLS: Extract categorized skills into languages, frameworks, tools, databases, cloud arrays or comma-separated lists.
5. USER TYPE DETECTION: Set userType='student' if the person has NO real paid work experience (experience array is empty OR all entries have empty company/title). Set userType='professional' if they have at least one real job (company + title both present). A student may still have internships, org roles, or academic projects — these do NOT count as professional work experience.
6. NO MARKDOWN: Output pure JSON only.
"""

def parse_with_groq_ai(text: str, api_key: str) -> Dict[str, Any]:
    # Priority: active high-accuracy Groq models with graceful fallback
    models_to_try = [
        os.getenv("GROQ_MODEL", "").strip(),
        "openai/gpt-oss-120b",
        "qwen/qwen3.6-27b",
        "openai/gpt-oss-20b",
        "groq/compound",
        "llama-3.3-70b-versatile",
        "llama-3.1-8b-instant",
    ]
    seen = set()
    models_to_try = [m for m in models_to_try if m and not (m in seen or seen.add(m))]

    # Hard deadline: don't spend more than 20 seconds on AI parsing total
    deadline = time.time() + 20.0

    try:
        from groq import Groq
        client = Groq(api_key=api_key)
        for model_name in models_to_try:
            if time.time() >= deadline:
                print("⚠️ Global AI parse deadline exceeded — falling back to heuristic parser.")
                break
            remaining = max(1.0, deadline - time.time())
            try:
                print(f"🤖 Requesting Groq AI parsing with model '{model_name}' (timeout {remaining:.1f}s)...")
                chat_completion = client.chat.completions.create(
                    messages=[
                        {"role": "system", "content": GROQ_SYSTEM_PROMPT},
                        {"role": "user", "content": f"Extract resume JSON from this raw text:\n\n{text}"}
                    ],
                    model=model_name,
                    temperature=0.1,
                    response_format={"type": "json_object"},
                    timeout=min(10.0, remaining)
                )
                res_text = chat_completion.choices[0].message.content
                parsed = json.loads(res_text)
                if parsed and "resume" in parsed:
                    print(f"✅ Groq AI parse succeeded with model '{model_name}'")
                    return parsed
                else:
                    print(f"⚠️ Groq model '{model_name}' returned invalid schema — trying next model")
            except Exception as e:
                print(f"⚠️ Groq AI parse error with model '{model_name}': {e}")
                continue
    except Exception as e:
        print(f"❌ Groq AI client initialization error: {e}")
    return {}


@app.post("/api/parse-resume")
async def parse_resume_endpoint(
    request: Request,
    file: UploadFile = File(...),
    groq_key: Optional[str] = Header(None, alias="X-Groq-Api-Key")
):
    try:
        client_ip = get_client_ip(request)
        user_id = get_authenticated_user_id(request)

        # 1. Fail fast BEFORE reading/parsing if account or IP already hit 2 uploads / 24h
        pre_status = get_upload_rate_limit_status(client_ip, user_id)
        if pre_status["isRateLimited"]:
            _raise_rate_limit_429(pre_status)

        content = await file.read()

        if len(content) > 5 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="File size exceeds the 5MB limit. Please upload a smaller PDF resume.")

        extracted_text = extract_text_from_file(file.filename or "resume.txt", content)
        if not extracted_text.strip():
            raise HTTPException(status_code=400, detail="Could not extract readable text from uploaded file.")

        # 2. File is valid and readable — now atomically check & record 1 upload against IP + Account
        rate_limit_info = check_upload_rate_limit(client_ip, user_id)

        text_hash = get_text_sha256(extracted_text)
        if text_hash in PARSED_PDF_CACHE:
            print(f"⚡ Returning cached PDF parse result (<5ms) for hash {text_hash[:8]}...")
            return {"success": True, "filename": file.filename, "rateLimit": rate_limit_info, **PARSED_PDF_CACHE[text_hash]}

        active_groq_key = groq_key or os.getenv("GROQ_API_KEY", "")

        parsed = {}
        if active_groq_key and not active_groq_key.startswith("gsk_your"):
            print(f"🤖 Using Groq AI for resume parsing (Key: {active_groq_key[:8]}...)...")
            parsed = parse_with_groq_ai(extracted_text, active_groq_key)
        else:
            print("⚠️ No valid GROQ_API_KEY found in .env! Please add your key to backend-python/.env")

        if not parsed or "resume" not in parsed:
            print("⚡ Falling back to local heuristic parser...")
            parsed = parse_resume_fields(extracted_text)

        # Verify resume has at least some meaningful content
        resume_obj = parsed.get("resume", {})
        has_content = bool(
            (resume_obj.get("personal", {}) or {}).get("fullName", "").strip() or
            resume_obj.get("headline", "").strip() or
            resume_obj.get("skills", "").strip() or
            any((e.get("title") or e.get("company")) for e in (resume_obj.get("experience") or [])) or
            any(e.get("school") for e in (resume_obj.get("education") or []))
        )
        if not has_content:
            # Return with 'general' profession so frontend doesn't default to IT
            print("⚠️ Parsed resume appears empty — returning as 'general' profession")
            parsed["profession"] = "general"

        if parsed and "resume" in parsed:
            if len(PARSED_PDF_CACHE) >= MAX_CACHE_ENTRIES:
                first_key = next(iter(PARSED_PDF_CACHE))
                del PARSED_PDF_CACHE[first_key]
            PARSED_PDF_CACHE[text_hash] = parsed

        return {"success": True, "filename": file.filename, "rateLimit": rate_limit_info, **parsed}
    except HTTPException:
        raise
    except Exception as e:
        print(f"Upload parse error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


