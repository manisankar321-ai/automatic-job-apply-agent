"""
Unified multi-portal + company career page auto-apply runner.

By default runs all ready portals IN PARALLEL so LinkedIn, Naukri, Indeed,
Internshala, Foundit, Glassdoor, Wellfound, and Career Pages open and automate
at the same time instead of waiting for one portal to finish first.

Usage:
    python apply_all.py                              # Run all ready portals in parallel
    python apply_all.py --sequential                 # Run portals one after another
    python apply_all.py --portals naukri,linkedin    # Run selected portals only
    python apply_all.py --portals career_pages       # Run direct company career pages only
    python apply_all.py --dry-run                    # Validate config, sessions, and email setup
    python apply_all.py --test-email                 # Send a test confirmation email and exit
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import career_page_apply
import linkedin_apply
import naukri_apply
from common import browser, logger, notifier, skill_gap
from common.profile import Profile
from portals import (
    PORTAL_SESSION_FILES,
    SUPPORTED_PORTALS,
    foundit_apply,
    glassdoor_apply,
    indeed_apply,
    internshala_apply,
    wellfound_apply,
)

PORTAL_RUNNERS = {
    "naukri": naukri_apply.run,
    "linkedin": linkedin_apply.run,
    "indeed": indeed_apply.run,
    "internshala": internshala_apply.run,
    "foundit": foundit_apply.run,
    "glassdoor": glassdoor_apply.run,
    "wellfound": wellfound_apply.run,
    "career_pages": career_page_apply.run,
}


def print_status_report(profile: Profile, selected_portals: list[str]) -> list[str]:
    print("\n=== Multi-Portal Job Auto-Apply Status ===")
    print(f"Target roles: {len(profile.target_roles)} configured")
    print(f"Country filter: {profile.data.get('country_only') or 'ALL'}")
    print(f"Global limit: {profile.stop_after_n_applications}")
    portals_cfg = profile.data.get("portals", {}) or {}
    print(f"Per-portal limit: {portals_cfg.get('per_portal_limit')}")
    print(f"Execution mode: {'PARALLEL' if portals_cfg.get('parallel', True) else 'SEQUENTIAL'}")
    raw_engine = profile.data.get("browser_engine", "chromium")
    engine_resolved = browser.normalize_browser_engine(raw_engine)
    print(f"Browser engine: {raw_engine} ({engine_resolved})")
    print(f"External career pages from portals: {portals_cfg.get('apply_external_career_pages', True)}")
    print(f"Skip already applied: {portals_cfg.get('skip_already_applied', True)}")

    applied_urls, applied_pairs = logger.load_applied_keys()
    print(f"Already applied history: {len(applied_pairs)} title/company pairs, {len(applied_urls)} URLs")

    email_ok, email_reason = notifier.is_email_configured(profile)
    print(f"Email confirmations: {'READY' if email_ok else f'NOT CONFIGURED ({email_reason})'}")

    cp_urls = (profile.data.get("career_pages", {}) or {}).get("urls", []) or []
    print(f"Direct career pages configured: {len(cp_urls)}")

    ready_portals: list[str] = []
    print("\nPortals:")
    for name in selected_portals:
        session_file = PORTAL_SESSION_FILES.get(name)
        if name == "career_pages":
            if cp_urls:
                state = f"READY ({len(cp_urls)} URL(s) configured)"
                ready_portals.append(name)
            else:
                state = "0 URL(s) configured in profile.yaml -> career_pages.urls"
        elif browser.portal_has_saved_session(profile, name, session_file):
            profile_dir = browser.get_profile_dir(profile, name)
            detail = f"persistent: {profile_dir}" if profile_dir.exists() else f"session: {session_file}"
            state = f"READY ({detail})"
            ready_portals.append(name)
        else:
            state = f"missing session — run: python login_capture.py {name}"
        print(f"  - {name:14s}: {state}")

    return ready_portals


def _run_one_portal(name: str, profile: Profile, portal_limit: int, applied_urls, applied_pairs) -> tuple[str, list[dict]]:
    print(f"\n================ Starting portal: {name} (limit {portal_limit}) ================")
    runner = PORTAL_RUNNERS[name]
    try:
        applied_here = runner(
            profile=profile,
            limit=portal_limit,
            applied_urls=applied_urls,
            applied_pairs=applied_pairs,
        ) or []
    except Exception as e:
        print(f"[{name}] Failed unexpectedly (other portals keep running): {e}")
        applied_here = []
    print(f"================ Finished portal: {name} ({len(applied_here)} applied) ================")
    return name, applied_here


def main():
    parser = argparse.ArgumentParser(description="Multi-portal + career page job auto-apply")
    parser.add_argument(
        "--portals",
        type=str,
        default="",
        help=f"Comma-separated portals to run ({','.join(SUPPORTED_PORTALS)})",
    )
    parser.add_argument("--limit", type=int, default=None, help="Override global max applications")
    parser.add_argument("--per-portal", type=int, default=None, help="Override per-portal max applications")
    parser.add_argument("--parallel", action="store_true", help="Run all ready portals simultaneously (default)")
    parser.add_argument("--sequential", action="store_true", help="Run portals one after another")
    parser.add_argument("--dry-run", action="store_true", help="Check config, sessions, and email setup without applying")
    parser.add_argument("--test-email", action="store_true", help="Send a test confirmation email and exit")
    parser.add_argument("--skill-gaps", action="store_true", help="Print missing skills & shortlist mismatch report and exit")
    args = parser.parse_args()

    if args.skill_gaps:
        skill_gap.print_report()
        return

    profile = Profile.load()

    if args.test_email:
        ok, note = notifier.send_test_email(profile)
        if ok:
            print(f"Test email succeeded: {note}")
        else:
            raise SystemExit(f"Test email failed: {note}")
        return

    portals_cfg = profile.data.get("portals", {}) or {}
    if args.portals:
        selected = [p.strip().lower() for p in args.portals.split(",") if p.strip()]
    else:
        selected = [str(p).strip().lower() for p in portals_cfg.get("enabled", SUPPORTED_PORTALS)]

    invalid = [p for p in selected if p not in PORTAL_RUNNERS]
    if invalid:
        raise SystemExit(f"Unknown portal(s): {', '.join(invalid)}. Valid options: {', '.join(SUPPORTED_PORTALS)}")

    ready_portals = print_status_report(profile, selected)
    if args.dry_run:
        return

    if not ready_portals:
        print("\nNo portals are ready to run yet. Capture logins with: python login_capture.py --missing")
        return

    run_parallel = bool(portals_cfg.get("parallel", True))
    if args.sequential:
        run_parallel = False
    elif args.parallel:
        run_parallel = True

    global_limit = args.limit if args.limit is not None else int(profile.stop_after_n_applications)
    per_portal_cfg = args.per_portal if args.per_portal is not None else portals_cfg.get("per_portal_limit")
    per_portal_limit = int(per_portal_cfg) if per_portal_cfg not in (None, "") else global_limit

    applied_urls, applied_pairs = logger.load_applied_keys()
    all_applied: list[dict] = []
    per_portal_counts: dict[str, int] = {}

    if run_parallel and len(ready_portals) > 1:
        print(f"\nLaunching {len(ready_portals)} portals IN PARALLEL: {', '.join(ready_portals)}")
        with ThreadPoolExecutor(max_workers=len(ready_portals)) as pool:
            futures = {
                pool.submit(_run_one_portal, name, profile, per_portal_limit, applied_urls, applied_pairs): name
                for name in ready_portals
            }
            for fut in as_completed(futures):
                name, applied_here = fut.result()
                per_portal_counts[name] = len(applied_here)
                all_applied.extend(applied_here)
    else:
        for name in ready_portals:
            remaining = global_limit - len(all_applied)
            if remaining <= 0:
                print("\nReached global stop_after_n_applications limit.")
                break
            portal_limit = min(remaining, per_portal_limit)
            _, applied_here = _run_one_portal(name, profile, portal_limit, applied_urls, applied_pairs)
            per_portal_counts[name] = len(applied_here)
            all_applied.extend(applied_here)

    print("\n=== Run Complete ===")
    print(f"Total applications confirmed this run: {len(all_applied)}")
    for name, count in per_portal_counts.items():
        print(f"  - {name}: {count}")

    skill_gap.print_report(top_n=10)

    notifier.send_run_summary(
        profile,
        {
            "total_applied": len(all_applied),
            "per_portal": per_portal_counts,
            "applied_jobs": all_applied,
        },
    )


if __name__ == "__main__":
    main()
