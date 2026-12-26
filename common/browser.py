"""Shared Playwright, filtering, and safety helpers for all portals & career pages."""
from datetime import datetime
from pathlib import Path
import re

STOP_PHRASES = [
    "too many requests",
    "unusual activity",
    "verify you are human",
    "verify it's you",
    "captcha",
    "recaptcha",
    "hcaptcha",
    "turnstile",
    "security verification",
    "attention required! | cloudflare",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "just a moment...",
    "temporarily blocked",
    "we've restricted",
    "easy apply limit",
    "please try again later and reduce",
    "there was an error while processing your request",
]

SENSITIVE_FIELD_HINTS = [
    "date of birth", "dob", "pan number", "pan card", "aadhar", "aadhaar",
    "passport", "bank account", "ifsc", "father's name", "father name",
    "mother's name", "mother name", "marital status", "blood group",
    "emergency contact", "voter id", "driving licence", "driving license",
    "ssn", "social security", "citizenship", "visa sponsorship", "disability",
    "veteran", "race", "ethnicity", "gender",
]

TRIGGER_PHRASES = {
    "years_experience": ["years of experience", "total experience", "how many years", "work experience", "overall experience", "experience in years"],
    "notice_period": ["notice period", "when can you join", "joining time", "availability to join"],
    "current_ctc": ["current ctc", "current salary", "current compensation", "present ctc", "present salary"],
    "expected_ctc": ["expected ctc", "expected salary", "expected compensation", "salary expectation"],
    "current_employer": ["current employer", "present employer", "current company"],
    "country": ["country"],
    "postal_code": ["postal code", "zip code", "pincode", "pin code"],
    "skill_set": ["skill set", "key skills", "technical skills", "skills"],
    "current_city": ["current city", "current location", "which city", "current place", "location", "city"],
    "relocate": ["relocate", "relocation", "willing to move"],
    "night_shift": ["night shift"],
    "weekend_work": ["weekend"],
}


class StopRun(Exception):
    """Account-risking signal (CAPTCHA, login expiry, rate limit). Stops current portal/run."""


class SkipJob(Exception):
    """Single listing cannot be completed safely. Skips listing and continues."""


def normalize_browser_engine(engine: str | None) -> str:
    val = str(engine or "chromium").strip().lower()
    aliases = {
        "safari": "webkit",
        "webkit": "webkit",
        "chrome": "chromium",
        "chromium": "chromium",
        "firefox": "firefox",
    }
    if val not in aliases:
        raise ValueError(
            f"Unsupported browser_engine '{engine}'. Use one of: safari, webkit, chromium, firefox."
        )
    return aliases[val]


def get_profile_dir(profile, portal_name: str) -> Path:
    raw_engine = profile.data.get("browser_engine", "chromium") if profile is not None else "chromium"
    engine_name = normalize_browser_engine(raw_engine)
    return Path("browser_profiles") / engine_name / portal_name


def portal_has_saved_session(profile, portal_name: str, session_file: str | None) -> bool:
    raw_engine = profile.data.get("browser_engine", "chromium") if profile is not None else "chromium"
    engine_name = normalize_browser_engine(raw_engine)
    if engine_name != "webkit":
        profile_dir = get_profile_dir(profile, portal_name)
        if profile_dir.exists() and any(profile_dir.iterdir()):
            return True
    return bool(session_file and Path(session_file).exists())


def open_portal_context(
    playwright,
    profile,
    portal_name: str,
    session_file: str | None = None,
    slow_mo: int = 150,
    force_visible: bool = False,
):
    """
    Opens a browser context for `portal_name`.
    - Uses `launch_persistent_context` on Chromium/Firefox so cookies
      (__Secure-*, HttpOnly), localStorage, sessionStorage, and IndexedDB stay
      intact across runs.
    - Playwright 1.47's WebKit (Safari engine) does not support persistent
      contexts on macOS (`Browser started with no default context`), so on
      WebKit it cleanly uses `launch()` + `new_context(storage_state=...)` and
      wraps `context.close()` so the underlying browser is closed too.
    """
    import json

    raw_engine = profile.data.get("browser_engine", "chromium") if profile is not None else "chromium"
    engine_name = normalize_browser_engine(raw_engine)
    browser_type = getattr(playwright, engine_name)

    browser_mode = "visible" if force_visible else str(profile.data.get("browser_mode", "visible")).lower()
    launch_kwargs: dict = {
        "headless": browser_mode == "headless",
        "slow_mo": slow_mo,
    }
    if engine_name == "chromium" and browser_mode == "minimized":
        launch_kwargs["args"] = ["--start-minimized"]

    def _open_with_storage_state():
        try:
            browser = browser_type.launch(**launch_kwargs)
        except Exception as e:
            if "executable doesn't exist" in str(e).lower():
                raise RuntimeError(
                    f"Playwright browser '{engine_name}' (configured as '{raw_engine}') is not installed yet. "
                    f"Run: playwright install {engine_name}"
                ) from e
            raise
        ctx_kwargs = {}
        if session_file and Path(session_file).exists():
            ctx_kwargs["storage_state"] = session_file
        ctx = browser.new_context(**ctx_kwargs)
        orig_close = ctx.close

        def _close_both():
            try:
                orig_close()
            finally:
                try:
                    browser.close()
                except Exception:
                    pass

        ctx.close = _close_both
        return ctx

    # Playwright 1.47 WebKit on macOS fails on launch_persistent_context.
    if engine_name == "webkit":
        return _open_with_storage_state()

    profile_dir = get_profile_dir(profile, portal_name)
    is_new_profile = not profile_dir.exists()
    profile_dir.mkdir(parents=True, exist_ok=True)

    try:
        context = browser_type.launch_persistent_context(str(profile_dir.resolve()), **launch_kwargs)
    except Exception as e:
        msg = str(e).lower()
        if "executable doesn't exist" in msg:
            raise RuntimeError(
                f"Playwright browser '{engine_name}' (configured as '{raw_engine}') is not installed yet. "
                f"Run: playwright install {engine_name}"
            ) from e
        if "no default context" in msg or "setdownloadbehavior" in msg:
            print(f"  [{portal_name}] Persistent context unsupported on {engine_name}; falling back to session file.")
            return _open_with_storage_state()
        raise

    # Seed cookies from legacy session_<portal>.json on first use of a new persistent profile
    if is_new_profile and session_file and Path(session_file).exists():
        try:
            state = json.loads(Path(session_file).read_text(encoding="utf-8"))
            cookies = state.get("cookies", [])
            if cookies:
                context.add_cookies(cookies)
        except Exception as e:
            print(f"  [{portal_name}] (could not seed cookies from {session_file}: {e})")

    return context


def launch_browser(playwright, profile, slow_mo: int = 150, force_visible: bool = False):
    raw_engine = profile.data.get("browser_engine", "chromium") if profile is not None else "chromium"
    engine_name = normalize_browser_engine(raw_engine)
    browser_type = getattr(playwright, engine_name)

    browser_mode = "visible" if force_visible else str(profile.data.get("browser_mode", "visible")).lower()
    launch_kwargs: dict = {"headless": browser_mode == "headless", "slow_mo": slow_mo}
    # --start-minimized is Chromium-only; passing it to WebKit/Firefox errors out.
    if engine_name == "chromium" and browser_mode == "minimized":
        launch_kwargs["args"] = ["--start-minimized"]

    try:
        return browser_type.launch(**launch_kwargs)
    except Exception as e:
        if "executable doesn't exist" in str(e).lower():
            raise RuntimeError(
                f"Playwright browser '{engine_name}' (configured as '{raw_engine}') is not installed yet. "
                f"Run: playwright install {engine_name}"
            ) from e
        raise


def safe_evaluate(page, script, arg=None, default=None):
    """Runs page.evaluate without letting transient navigation errors crash the run."""
    try:
        return page.evaluate(script, arg) if arg is not None else page.evaluate(script)
    except Exception as e:
        print(f"  (page.evaluate failed, continuing anyway: {e})")
        return default


def page_has_stop_signal(page, login_url_hints: tuple[str, ...] = ()) -> str | None:
    try:
        text = page.inner_text("body").lower()
    except Exception:
        return None
    for phrase in STOP_PHRASES:
        if phrase in text:
            return phrase
    url = (page.url or "").lower()
    for hint in login_url_hints:
        if hint.lower() in url:
            return f"session expired / login prompt ({hint})"
    return None


def is_sensitive_field(question: str) -> bool:
    lower_q = (question or "").lower()
    return any(hint in lower_q for hint in SENSITIVE_FIELD_HINTS)


def title_matches_role(title: str, profile, role: str | None = None) -> tuple[bool, str]:
    """Checks if a job title matches the given role or any target role."""
    title_l = (title or "").lower()
    if not title_l:
        return False, "empty job title"

    req_map = profile.data.get("role_required_keywords", {}) or {}
    roles_to_check = [role] if role else list(profile.data.get("target_roles", []))
    for r in roles_to_check:
        required_keywords = req_map.get(r)
        if not required_keywords:
            generic = {"engineer", "developer", "administrator", "analyst", "senior", "junior", "lead"}
            required_keywords = [w for w in r.lower().split() if w not in generic]
        if required_keywords and any(kw.lower() in title_l for kw in required_keywords):
            return True, ""

    target = role or "configured target_roles"
    return False, f"title doesn't match role keywords ({target})"


_INDIA_MARKERS = (
    "india", "pan india", "anywhere in india", "remote india", "remote - india",
    "bengaluru", "bangalore", "hyderabad", "chennai", "pune", "mumbai", "navi mumbai",
    "thane", "delhi", "new delhi", "ncr", "noida", "greater noida", "gurugram",
    "gurgaon", "faridabad", "ghaziabad", "kolkata", "ahmedabad", "visakhapatnam",
    "vizag", "kochi", "cochin", "coimbatore", "jaipur", "indore", "chandigarh",
    "mohali", "panchkula", "trivandrum", "thiruvananthapuram", "bhubaneswar",
    "nagpur", "surat", "vadodara", "mysuru", "mysore", "vijayawada", "mangalore",
    "mangaluru", "lucknow", "patna", "bhopal", "nashik", "rajkot", "madurai",
    "tiruchirappalli", "trichy", "warangal", "guntur", "kakinada", "tirupati",
    "andhra pradesh", "telangana", "karnataka", "tamil nadu", "maharashtra",
    "gujarat", "kerala", "west bengal", "uttar pradesh", "haryana", "rajasthan",
    "madhya pradesh", "odisha", "punjab",
)

_NON_INDIA_LOCATION_PATTERNS = (
    r"\busa\b", r"\bu\.s\.a\.?\b", r"\bu\.s\.?\b", r"\(us\)", r"\bunited states\b",
    r"\buk\b", r"\bu\.k\.?\b", r"\(uk\)", r"\bunited kingdom\b", r"\bengland\b",
    r"\bcanada\b", r"\bgermany\b", r"\beurope\b", r"\bemea\b", r"\blatam\b",
    r"\baustralia\b", r"\bsingapore\b", r"\bdubai\b", r"\buae\b",
    r"\bnetherlands\b", r"\bfrance\b", r"\bireland\b", r"\bpoland\b",
    r"\bbrazil\b", r"\bmexico\b", r"\bjapan\b", r"\bphilippines\b",
    r"\bnorth america\b", r"\bsan francisco\b", r"\bnew york\b", r"\bnyc\b",
    r"\bseattle\b", r"\baustin\b", r"\bboston\b", r"\bchicago\b",
    r"\bcalifornia\b", r"\btexas\b", r"\blondon\b", r"\btoronto\b",
    r"\bberlin\b", r"\bamsterdam\b", r"\bsydney\b", r"\bmelbourne\b",
)


def is_india_only_match(title: str = "", location: str = "") -> tuple[bool, str]:
    """
    Returns (True, "") if the job appears to be in India (or unspecified without
    non-India markers). Rejects roles whose title or location explicitly tags a
    non-India country/city unless India is also explicitly listed.
    """
    combined = f"{title or ''} {location or ''}".lower()
    has_india = any(m in combined for m in _INDIA_MARKERS)
    if has_india:
        return True, ""

    for pat in _NON_INDIA_LOCATION_PATTERNS:
        if re.search(pat, combined):
            loc_label = (location or "").strip() or (title or "").strip()
            return False, f"location outside India ({loc_label[:60]})"

    return True, ""


def passes_filters(card: dict, profile, role: str | None = None) -> tuple[bool, str]:
    title = (card.get("title") or "").strip()
    company = (card.get("company") or "").lower()
    location = (card.get("location") or "").strip()

    # Check against ALL configured target roles so e.g. a "Software Engineer"
    # returned while searching "Frontend Developer" is kept instead of wrongly skipped.
    match_all = bool((profile.data.get("portals", {}) or {}).get("match_any_target_role", True))
    ok, reason = title_matches_role(title, profile, None if match_all else role)
    if not ok:
        return False, reason

    country_only = str(profile.data.get("country_only") or "").strip().lower()
    if country_only == "india":
        ok_loc, loc_reason = is_india_only_match(title=title, location=location)
        if not ok_loc:
            return False, loc_reason

    for excl in profile.data.get("company_exclude", []) or []:
        if excl.lower() in company:
            return False, f"company excluded ({excl})"

    include_only = profile.data.get("company_include_only", []) or []
    if include_only:
        if not any(inc.lower() in company for inc in include_only):
            return False, "not in include-only list"

    exp_text = card.get("exp") or ""
    ceiling = profile.data.get("seniority_ceiling_years", 99)
    if exp_text:
        nums = [int(n) for n in re.findall(r"\d+", exp_text)]
        if len(nums) >= 2:
            lo, hi = nums[0], nums[1]
            floor = profile.data.get("seniority_floor_years", 0)
            if hi < floor or lo > ceiling:
                return False, f"experience range mismatch ({exp_text})"
    elif ceiling <= 2:
        # When a portal (like LinkedIn/Wellfound) doesn't show numeric years on the
        # card, still skip clearly senior/mid-level titles for freshers.
        senior_pats = (
            r"\bsenior\b", r"\bsr\.?\b", r"\bstaff\b", r"\bprincipal\b",
            r"\barchitect\b", r"\blead\b", r"\bmanager\b", r"\bdirector\b",
            r"\bsde[\s-]*(ii|iii|iv|2|3|4)\b", r"\btech\s+lead\b",
        )
        t_low = title.lower()
        for pat in senior_pats:
            if re.search(pat, t_low):
                return False, f"senior role skipped for {ceiling}y ceiling ({title})"

    return True, ""


def is_browser_closed_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return (
        "target page, context or browser has been closed" in msg
        or "browser has been closed" in msg
        or "context closed" in msg
    )


def save_debug_screenshot(page, job_title: str, prefix: str = "") -> str:
    debug_dir = Path("debug_screenshots")
    debug_dir.mkdir(exist_ok=True)
    name = f"{prefix}_{job_title}" if prefix else (job_title or "unknown")
    safe_name = "".join(c if c.isalnum() else "_" for c in name)[:60]
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    png_path = debug_dir / f"{safe_name}_{timestamp}.png"
    html_path = debug_dir / f"{safe_name}_{timestamp}.html"
    try:
        page.screenshot(path=str(png_path))
    except Exception as e:
        print(f"  (couldn't save debug screenshot: {e})")
    try:
        html_path.write_text(page.content(), encoding="utf-8")
    except Exception as e:
        print(f"  (couldn't save debug HTML: {e})")
    return str(png_path)

