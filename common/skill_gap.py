"""
Aggregates missing-skill & shortlist-gap signals across job applications.

Strictly honest:
- Separates skills into:
    1. `add_to_portal_profile`: skills you ACTUALLY HAVE (in profile.yaml) that
       appeared in job descriptions/keyskills — safe to add to Naukri/LinkedIn.
    2. `unlearned_skill_gaps`: skills requested by jobs that are NOT in your
       profile yet — NEVER fabricated onto your resume or portal profile;
       ranked by frequency so you know which real skills to learn next.
- Also tracks Naukri "What may work for you?" mismatches (e.g., Keyskills,
  Industry, Department).
"""
import json
import re
import threading
from datetime import datetime
from pathlib import Path

from . import resume_tailor

REPORT_PATH = Path("skill_gaps_report.json")
_LOCK = threading.Lock()


def _load_report(path: Path) -> dict:
    if not path.exists():
        return {
            "updated_at": "",
            "jobs_analyzed": 0,
            "add_to_portal_profile": {},   # skill -> count of jobs needing it
            "unlearned_skill_gaps": {},    # skill -> count of jobs needing it
            "shortlist_mismatches": {},    # criterion (e.g. Keyskills, Industry) -> count
            "recent_jobs": [],
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("jobs_analyzed", 0)
            data.setdefault("add_to_portal_profile", {})
            data.setdefault("unlearned_skill_gaps", {})
            data.setdefault("shortlist_mismatches", {})
            data.setdefault("recent_jobs", [])
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {
        "updated_at": "",
        "jobs_analyzed": 0,
        "add_to_portal_profile": {},
        "unlearned_skill_gaps": {},
        "shortlist_mismatches": {},
        "recent_jobs": [],
    }


def _save_report(path: Path, data: dict) -> None:
    data["updated_at"] = datetime.now().isoformat(sep=" ", timespec="seconds")
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def analyze_and_record(
    profile,
    source: str,
    title: str,
    company: str,
    jd_text: str,
    keyskills: list[str] | None = None,
    mismatched_criteria: list[str] | None = None,
    report_path: Path | None = None,
) -> dict:
    """
    Analyzes a single job's JD + portal keyskills against profile.yaml and
    updates skill_gaps_report.json thread-safely.
    """
    combined = f"{jd_text or ''}\n{' '.join(keyskills or [])}"
    match = resume_tailor.score_resume_match(combined, profile)
    all_real = match["all_real_skills"]
    real_blob = " ".join(s.lower() for s in all_real)

    # Also evaluate explicit Naukri keyskill chips that may not be in _KNOWN_SKILLS
    extra_missing: list[str] = []
    extra_real_hits: list[str] = []
    for chip in keyskills or []:
        chip_clean = re.sub(r"\s+", " ", str(chip).strip())
        if not chip_clean or len(chip_clean) > 40:
            continue
        if resume_tailor._matches_text(chip_clean, real_blob):
            if chip_clean not in extra_real_hits:
                extra_real_hits.append(chip_clean)
        elif chip_clean.lower() not in {m.lower() for m in match["missing_skills"]}:
            if chip_clean not in extra_missing:
                extra_missing.append(chip_clean)

    real_to_highlight = list(dict.fromkeys(list(match["matched_skills"]) + extra_real_hits))
    unlearned = list(dict.fromkeys(list(match["missing_skills"]) + extra_missing))

    path = Path(report_path) if report_path else REPORT_PATH
    with _LOCK:
        data = _load_report(path)
        data["jobs_analyzed"] = int(data.get("jobs_analyzed", 0)) + 1

        for sk in real_to_highlight:
            data["add_to_portal_profile"][sk] = int(data["add_to_portal_profile"].get(sk, 0)) + 1
        for sk in unlearned:
            data["unlearned_skill_gaps"][sk] = int(data["unlearned_skill_gaps"].get(sk, 0)) + 1
        for crit in mismatched_criteria or []:
            c = str(crit).strip()
            if c:
                data["shortlist_mismatches"][c] = int(data["shortlist_mismatches"].get(c, 0)) + 1

        data["recent_jobs"].append({
            "timestamp": datetime.now().isoformat(sep=" ", timespec="seconds"),
            "source": source,
            "title": title,
            "company": company,
            "match_score": match["score"],
            "real_skills_matched": real_to_highlight[:12],
            "unlearned_gaps": unlearned[:12],
            "mismatched_criteria": list(mismatched_criteria or []),
        })
        data["recent_jobs"] = data["recent_jobs"][-50:]
        _save_report(path, data)

    return {
        "score": match["score"],
        "real_skills_matched": real_to_highlight,
        "unlearned_gaps": unlearned,
        "mismatched_criteria": list(mismatched_criteria or []),
    }


def print_report(report_path: Path | None = None, top_n: int = 15) -> None:
    path = Path(report_path) if report_path else REPORT_PATH
    data = _load_report(path)
    total = data.get("jobs_analyzed", 0)
    print(f"\n=== Skill & Shortlist Gap Report ({total} job(s) analyzed) ===")
    if not total:
        print("No jobs analyzed yet. Run `python apply_all.py` to populate this report.")
        return

    print("\n1. REAL skills you already have (make sure ALL are added to Naukri/LinkedIn Keyskills):")
    real_sorted = sorted(data.get("add_to_portal_profile", {}).items(), key=lambda x: -x[1])
    for sk, cnt in real_sorted[:top_n]:
        print(f"   - {sk:30s}: {cnt} job(s)")
    if not real_sorted:
        print("   (none recorded yet)")

    print("\n2. Unlearned skill gaps (requested by jobs, NOT in your resume — do NOT fake; learn next):")
    gap_sorted = sorted(data.get("unlearned_skill_gaps", {}).items(), key=lambda x: -x[1])
    for sk, cnt in gap_sorted[:top_n]:
        print(f"   - {sk:30s}: {cnt} job(s)")
    if not gap_sorted:
        print("   (none recorded yet)")

    mismatches = sorted(data.get("shortlist_mismatches", {}).items(), key=lambda x: -x[1])
    if mismatches:
        print("\n3. Portal shortlist mismatches seen ('What may work for you?' red X items):")
        for crit, cnt in mismatches:
            print(f"   - {crit:30s}: {cnt} job(s)")

