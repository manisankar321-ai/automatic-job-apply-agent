"""
Run this once per job portal before running apply_all.py (or the portal script).

It opens a real, visible browser window using a persistent profile stored at
`browser_profiles/<engine>/<portal>/` (keeping ALL cookies, localStorage,
sessionStorage, and IndexedDB intact across runs). It also saves a backup
snapshot to `session_<portal>.json` — ONLY after verifying you actually left
the login/challenge screen.

Usage:
    python login_capture.py --check                # Test which portals are currently signed in
    python login_capture.py --missing              # Capture login for every portal missing a session
    python login_capture.py --fresh <portal>       # Wipe that portal's old profile & start fresh
    python login_capture.py --fresh --all          # Wipe all portals' old profiles & re-login fresh
    python login_capture.py <portal>               # Capture login for one portal
"""
import shutil
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

from common.browser import (
    get_profile_dir,
    normalize_browser_engine,
    open_portal_context,
    page_has_stop_signal,
    portal_has_saved_session,
)
from common.profile import Profile

SITES = {
    "naukri": "https://www.naukri.com/nlogin/login",
    "linkedin": "https://www.linkedin.com/login",
    "indeed": "https://secure.indeed.com/auth",
    "internshala": "https://internshala.com/login",
    "foundit": "https://www.foundit.in/rio/login",
    "glassdoor": "https://www.glassdoor.co.in/profile/login_input.htm",
    "wellfound": "https://wellfound.com/login",
}

CHECK_URLS = {
    "naukri": ("https://www.naukri.com/mnjuser/homepage", ("/nlogin", "/login")),
    "linkedin": ("https://www.linkedin.com/feed/", ("/login", "/checkpoint", "/authwall")),
    "indeed": ("https://in.indeed.com/account/view", ("secure.indeed.com/auth", "/login")),
    "internshala": ("https://internshala.com/student/dashboard", ("/login",)),
    "foundit": ("https://www.foundit.in/seeker/dashboard", ("/login", "/rio/login")),
    "glassdoor": ("https://www.glassdoor.co.in/member/home/index.htm", ("/profile/login", "/login")),
    "wellfound": ("https://wellfound.com/jobs/home", ("/login",)),
}


def capture_site(p, profile, site: str, fresh: bool = False) -> None:
    url = SITES[site]
    out_path = f"session_{site}.json"
    engine = normalize_browser_engine(profile.data.get("browser_engine", "chromium"))
    profile_dir = get_profile_dir(profile, site)

    if fresh and profile_dir.exists():
        shutil.rmtree(profile_dir, ignore_errors=True)
        print(f"[{site}] Cleared old profile folder: {profile_dir}")

    # When starting fresh, do not seed old cookies back from session_<site>.json.
    seed_file = None if fresh else out_path
    context = open_portal_context(
        p, profile, site, session_file=seed_file, slow_mo=0, force_visible=True
    )
    page = context.pages[0] if context.pages else context.new_page()
    page.goto(url)

    print(f"\n[{site}] Opened {'FRESH ' if fresh else ''}persistent {engine} profile ({profile_dir}) at {url}")
    print("Sign in by hand (Email + Password / OTP — NOT 'Continue with Google').")
    print("Wait until you can clearly see your logged-in homepage/dashboard.")
    resp = input(
        f"Press Enter when signed into {site} to save (or type 'skip' + Enter to skip): "
    ).strip().lower()

    if resp == "skip":
        print(f"Skipped {site}.")
    else:
        _, login_hints = CHECK_URLS.get(site, ("", ()))
        cur_url = (page.url or "").lower()
        stop = page_has_stop_signal(page)
        if stop:
            print(f"WARNING [{site}]: Page still shows a bot check/error ({stop}). Not overwriting {out_path}.")
        elif any(h in cur_url for h in login_hints):
            print(f"WARNING [{site}]: Browser is still on a login page ({page.url}). Not overwriting {out_path}.")
        else:
            try:
                context.storage_state(path=out_path)
            except Exception:
                pass
            print(f"Saved persistent profile at {profile_dir} (backup: {out_path}). Keep private.")
    context.close()


def check_sessions(p, profile) -> None:
    print("\n=== Checking Saved Portal Logins ===")
    for site, (check_url, login_hints) in CHECK_URLS.items():
        session_file = f"session_{site}.json"
        if not portal_has_saved_session(profile, site, session_file):
            print(f"  - {site:12s}: MISSING — run: python login_capture.py {site}")
            continue
        context = None
        try:
            context = open_portal_context(p, profile, site, session_file=session_file, slow_mo=0)
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(check_url, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(2000)
            stop = page_has_stop_signal(page)
            cur = (page.url or "").lower()
            if stop:
                print(f"  - {site:12s}: BLOCKED ({stop})")
            elif any(h in cur for h in login_hints):
                print(f"  - {site:12s}: NEEDS LOGIN (redirected to {page.url})")
            else:
                print(f"  - {site:12s}: LOGGED IN ({page.url})")
        except Exception as e:
            print(f"  - {site:12s}: CHECK FAILED ({e})")
        finally:
            if context:
                try:
                    context.close()
                except Exception:
                    pass


def main():
    args = [a.strip().lower() for a in sys.argv[1:]]
    if not args:
        print(f"Usage: python login_capture.py [--check|--missing|--fresh <portal>|--fresh --all|{'|'.join(SITES)}]")
        sys.exit(1)

    fresh = False
    if "--fresh" in args:
        fresh = True
        args = [a for a in args if a != "--fresh"]
        if not args:
            print("Specify a portal name or --all with --fresh, e.g.: python login_capture.py --fresh glassdoor")
            sys.exit(1)

    try:
        profile = Profile.load()
    except Exception:
        profile = Profile({"browser_engine": "chromium", "browser_mode": "visible"})

    if args == ["--check"]:
        with sync_playwright() as p:
            check_sessions(p, profile)
        return

    if args == ["--all"]:
        targets = list(SITES.keys())
    elif args == ["--missing"]:
        targets = [s for s in SITES if not portal_has_saved_session(profile, s, f"session_{s}.json")]
        if not targets:
            print("All portal sessions already exist! Run `python login_capture.py --check` to verify them.")
            return
        print(f"Missing sessions for: {', '.join(targets)}")
    elif len(args) == 1 and args[0] in SITES:
        targets = [args[0]]
    else:
        print(f"Usage: python login_capture.py [--check|--missing|--fresh <portal>|--fresh --all|{'|'.join(SITES)}]")
        sys.exit(1)

    with sync_playwright() as p:
        for site in targets:
            capture_site(p, profile, site, fresh=fresh)


if __name__ == "__main__":
    main()
