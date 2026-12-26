"""Registry of supported job portals and career-page runners."""
PORTAL_SESSION_FILES = {
    "naukri": "session_naukri.json",
    "linkedin": "session_linkedin.json",
    "indeed": "session_indeed.json",
    "internshala": "session_internshala.json",
    "foundit": "session_foundit.json",
    "glassdoor": "session_glassdoor.json",
    "wellfound": "session_wellfound.json",
    "career_pages": None,  # no login session needed for public career pages
}

SUPPORTED_PORTALS = list(PORTAL_SESSION_FILES.keys())

