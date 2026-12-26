"""
Honest, ATS-friendly resume tailoring strictly from facts in `profile.yaml`.

Rules (never violated):
- Never fabricates employers, degrees, certifications, years of experience,
  or skills that are NOT in `profile.yaml`.
- Scores the job description (JD) against the applicant's real skills,
  internships, and projects.
- When match score is below `resume_tailoring.min_match_score` (or
  `always_tailor: true`), generates a crisp single-page ATS PDF that:
    1. Sets the subtitle to the target job title
    2. Tailors the Professional Summary strictly from real profile facts
    3. Floats JD-matching skill categories and skills to the top
    4. Reorders real Internships & Projects so the most relevant appear first
    5. Keeps exact Education, CGPAs, and Certifications intact
- Missing JD skills are reported as skill gaps in logs only — never fabricated.
"""
import html
import re
from datetime import datetime
from pathlib import Path

from . import llm

_KNOWN_SKILLS = [
    "HTML5", "HTML", "CSS3", "CSS", "JavaScript", "TypeScript",
    "React.js", "React Hooks", "React", "Next.js", "Angular", "Vue", "Redux",
    "Bootstrap", "Tailwind CSS", "Tailwind", "Flexbox", "CSS Grid",
    "Responsive Web Design", "Cross-Browser Compatibility", "DOM Manipulation",
    "UI Development", "Web Performance Optimization", "JSON", "Fetch API", "AJAX",
    "Component-Based Architecture", "Accessibility",
    "Python", "FastAPI", "Django", "Flask", "Node.js", "Express", "JWT",
    "REST APIs", "REST API", "GraphQL",
    "API Testing", "REST Assured", "pytest",
    "Java", "Spring Boot", "C++", "C#", "Go", "Rust", "PHP", "Laravel",
    "SQL", "MySQL", "PostgreSQL", "MongoDB", "SQLite", "Redis",
    "Git", "GitHub", "npm", "VS Code", "Browser DevTools",
    "Agile Development", "Agile", "Debugging", "Testing",
    "Linux", "Docker", "Kubernetes", "AWS", "Azure", "GCP", "CI/CD",
    "Jest", "Cypress", "Selenium", "Playwright",
    "Machine Learning", "Data Analysis", "Pandas", "NumPy", "Figma", "UI/UX",
]


def _extract_jd_skills(jd_text: str) -> list[str]:
    low = (jd_text or "").lower()
    found: list[str] = []
    for skill in _KNOWN_SKILLS:
        pat = r"(?<![a-z0-9])" + re.escape(skill.lower()) + r"(?![a-z0-9])"
        if re.search(pat, low):
            if skill.lower() == "react" and "React.js" in found:
                continue
            if skill.lower() == "rest api" and "REST APIs" in found:
                continue
            if skill not in found:
                found.append(skill)
    return found


def _collect_real_skills(profile) -> list[str]:
    primary = [str(s).strip() for s in (profile.data.get("skills_primary") or []) if str(s).strip()]
    adjacent = [str(s).strip() for s in (profile.data.get("skills_adjacent") or []) if str(s).strip()]
    grouped: list[str] = []
    skill_groups = (profile.data.get("resume_details", {}) or {}).get("skill_groups", {}) or {}
    for items in skill_groups.values():
        for s in items or []:
            if str(s).strip():
                grouped.append(str(s).strip())

    out: list[str] = []
    seen: set[str] = set()
    for s in primary + adjacent + grouped:
        key = s.lower()
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out


def _matches_text(skill: str, text_low: str) -> bool:
    tokens = [skill.lower()]
    # Allow slight naming variants for matching real skills against JD wording
    base = re.sub(r"\s*\([^)]*\)", "", skill.lower()).strip()
    if base and base not in tokens:
        tokens.append(base)
    if base.endswith(".js"):
        tokens.append(base[:-3])
    if base in ("html5", "css3"):
        tokens.append(base[:-1])
    if base == "rest apis":
        tokens.append("rest api")
    for tok in tokens:
        if not tok:
            continue
        pat = r"(?<![a-z0-9])" + re.escape(tok) + r"(?![a-z0-9])"
        if re.search(pat, text_low):
            return True
    return False


def score_resume_match(jd_text: str, profile) -> dict:
    """Compares JD keywords against the applicant's REAL skills in profile.yaml."""
    all_real = _collect_real_skills(profile)
    jd_skills = _extract_jd_skills(jd_text)
    jd_low = (jd_text or "").lower()

    matched: list[str] = []
    for skill in all_real:
        if _matches_text(skill, jd_low) and skill not in matched:
            matched.append(skill)

    # Check if a JD skill is already covered by any real skill (handling React vs React.js, etc.)
    real_low_blob = " ".join(s.lower() for s in all_real)
    missing: list[str] = []
    for s in jd_skills:
        if not _matches_text(s, real_low_blob):
            missing.append(s)

    if not jd_skills:
        score = 1.0
    else:
        covered = max(0, len(jd_skills) - len(missing))
        score = round(min(1.0, covered / len(jd_skills)), 2)

    cfg = profile.data.get("resume_tailoring", {}) or {}
    min_score = float(cfg.get("min_match_score", 0.7))

    return {
        "score": score,
        "jd_skills": jd_skills,
        "matched_skills": matched,
        "missing_skills": missing,
        "all_real_skills": all_real,
        "needs_tailoring": bool(jd_skills) and score < min_score,
    }


def _relevance_score(item_text: str, jd_low: str, matched_skills: list[str]) -> int:
    low = (item_text or "").lower()
    score = 0
    for sk in matched_skills:
        if _matches_text(sk, low):
            score += 3
    for word in set(re.findall(r"[a-z]{4,}", jd_low)):
        if word in low and word not in {"with", "from", "that", "this", "have", "will", "your", "team", "work", "using"}:
            score += 1
    return score


def _build_summary(profile, job_title: str, company: str, matched_skills: list[str], jd_text: str) -> str:
    """Creates a concise tailored summary using ONLY real facts from profile.yaml."""
    cfg = profile.data.get("resume_tailoring", {}) or {}
    use_llm = bool(cfg.get("use_llm_summary", True))

    if use_llm and jd_text.strip():
        prompt = (
            f"Write a sharp 2-3 sentence ATS-friendly resume summary for the role "
            f"'{job_title}' at '{company}'. Highlight ONLY real skills matching the JD "
            f"({', '.join(matched_skills[:10]) or 'listed in profile'}) and real internships, "
            f"projects, and education from the profile. Do NOT invent any skill, tool, employer, "
            f"degree, or years of experience not present in the profile. "
            f"Job description snippet: {jd_text[:1000]}"
        )
        try:
            draft = llm.draft_answer(prompt, profile.data, f"{job_title} at {company}")
            if draft and not draft.startswith("[NEEDS_HUMAN_INPUT"):
                return draft.strip()
        except Exception:
            pass

    skills_txt = ", ".join(matched_skills[:8]) if matched_skills else ", ".join(
        str(s) for s in (profile.data.get("skills_primary") or [])[:6]
    )
    qual = str(profile.data.get("highest_qualification") or "").strip()
    details = profile.data.get("resume_details", {}) or {}
    exp_count = len(details.get("experience") or [])
    exp_phrase = f"with {exp_count} internships" if exp_count else "seeking entry-level software roles"
    parts = [
        f"Results-focused developer {exp_phrase} targeting the {job_title} role at {company}.",
    ]
    if skills_txt:
        parts.append(f"Hands-on experience relevant to this role includes {skills_txt}.")
    if qual:
        parts.append(f"Education: {qual}.")
    return " ".join(parts)


def _render_resume_html(
    profile,
    job_title: str,
    summary: str,
    matched_skills: list[str],
    all_real_skills: list[str],
    jd_text: str,
) -> str:
    jd_low = (jd_text or "").lower()
    applicant = profile.applicant_info()
    name = applicant.get("full_name") or "Candidate"
    contacts = [
        applicant.get("phone", ""),
        applicant.get("email", ""),
        applicant.get("linkedin_url", ""),
        applicant.get("github_url", ""),
        applicant.get("portfolio_url", ""),
    ]
    contact_line = " | ".join(html.escape(c) for c in contacts if c)

    details = profile.data.get("resume_details", {}) or {}

    # 1. Technical Skills — sort groups & skills so JD matches appear first
    skill_groups = details.get("skill_groups", {}) or {}
    if skill_groups:
        ranked_groups = []
        for grp_name, items in skill_groups.items():
            clean_items = [str(s).strip() for s in (items or []) if str(s).strip()]
            ordered_items = sorted(
                clean_items,
                key=lambda s: (0 if _matches_text(s, jd_low) else 1),
            )
            grp_hits = sum(1 for s in clean_items if _matches_text(s, jd_low))
            ranked_groups.append((grp_hits, grp_name, ordered_items))
        ranked_groups.sort(key=lambda x: -x[0])
        skills_html = "<ul class='compact'>" + "".join(
            f"<li><strong>{html.escape(g)}:</strong> {html.escape(', '.join(items))}</li>"
            for _, g, items in ranked_groups
        ) + "</ul>"
    else:
        matched_low = {s.lower() for s in matched_skills}
        ordered = list(matched_skills) + [s for s in all_real_skills if s.lower() not in matched_low]
        skills_html = "<p>" + html.escape(", ".join(ordered)) + "</p>"

    # 2. Experience — reorder internships by JD relevance while keeping exact real bullets
    exp_list = list(details.get("experience") or [])
    exp_list.sort(
        key=lambda e: -_relevance_score(
            f"{e.get('role', '')} {e.get('company', '')} {' '.join(e.get('bullets') or [])}",
            jd_low,
            matched_skills,
        )
    )
    exp_html = ""
    if exp_list:
        blocks = []
        for e in exp_list:
            bullets = "".join(f"<li>{html.escape(str(b))}</li>" for b in (e.get("bullets") or []))
            blocks.append(
                f"<div class='entry'><div class='entry-title'><strong>{html.escape(str(e.get('role', '')))}</strong>"
                f" | {html.escape(str(e.get('company', '')))}</div>"
                f"<ul class='compact'>{bullets}</ul></div>"
            )
        exp_html = f"<section><h2>Experience</h2>{''.join(blocks)}</section>"
    else:
        narrative = str(profile.data.get("work_history_narrative") or "").strip()
        if narrative:
            exp_html = f"<section><h2>Experience</h2><p>{html.escape(narrative)}</p></section>"

    # 3. Projects — reorder projects by JD relevance while keeping exact real bullets
    proj_list = list(details.get("projects") or [])
    proj_list.sort(
        key=lambda pr: -_relevance_score(
            f"{pr.get('name', '')} {pr.get('stack', '')} {' '.join(pr.get('bullets') or [])}",
            jd_low,
            matched_skills,
        )
    )
    proj_html = ""
    if proj_list:
        blocks = []
        for pr in proj_list:
            stack = f" | {html.escape(str(pr.get('stack')))}" if pr.get("stack") else ""
            bullets = "".join(f"<li>{html.escape(str(b))}</li>" for b in (pr.get("bullets") or []))
            blocks.append(
                f"<div class='entry'><div class='entry-title'><strong>{html.escape(str(pr.get('name', '')))}</strong>{stack}</div>"
                f"<ul class='compact'>{bullets}</ul></div>"
            )
        proj_html = f"<section><h2>Projects</h2>{''.join(blocks)}</section>"

    # 4. Education
    edu_list = list(details.get("education") or [])
    if edu_list:
        edu_items = "".join(f"<div class='edu-line'>{html.escape(str(line))}</div>" for line in edu_list)
        edu_html = f"<section><h2>Education</h2>{edu_items}</section>"
    else:
        qual = str(profile.data.get("highest_qualification") or "").strip()
        edu_html = f"<section><h2>Education</h2><p>{html.escape(qual)}</p></section>"

    # 5. Certifications
    certs = [str(c).strip() for c in (profile.data.get("certifications") or []) if str(c).strip()]
    certs_html = ""
    if certs:
        items = "".join(f"<li>{html.escape(c)}</li>" for c in certs)
        certs_html = f"<section><h2>Certifications</h2><ul class='compact'>{items}</ul></section>"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<style>
  @page {{ size: A4; margin: 12mm 14mm; }}
  body {{ font-family: Arial, Helvetica, sans-serif; color: #111827; margin: 0; line-height: 1.32; font-size: 9.4pt; }}
  header {{ text-align: center; margin-bottom: 8px; }}
  h1 {{ font-size: 18pt; margin: 0 0 2px 0; letter-spacing: 0.4px; text-transform: uppercase; }}
  .role {{ font-size: 10.5pt; font-weight: bold; color: #1f2937; margin: 0 0 3px 0; }}
  .contact {{ font-size: 8.6pt; color: #374151; }}
  h2 {{ font-size: 10pt; text-transform: uppercase; letter-spacing: 0.5px; color: #111827; border-bottom: 1.5px solid #111827; padding-bottom: 2px; margin: 9px 0 4px 0; }}
  p {{ margin: 0 0 4px 0; }}
  .entry {{ margin-bottom: 5px; }}
  .entry-title {{ font-size: 9.4pt; margin-bottom: 1px; }}
  ul.compact {{ margin: 2px 0 2px 0; padding-left: 16px; }}
  ul.compact li {{ margin-bottom: 1.5px; }}
  .edu-line {{ margin-bottom: 2px; font-size: 9.1pt; }}
</style>
</head>
<body>
  <header>
    <h1>{html.escape(name)}</h1>
    <div class="role">{html.escape(job_title)}</div>
    <div class="contact">{contact_line}</div>
  </header>

  <section>
    <h2>Professional Summary</h2>
    <p>{html.escape(summary)}</p>
  </section>

  <section>
    <h2>Technical Skills</h2>
    {skills_html}
  </section>

  {exp_html}
  {proj_html}
  {edu_html}
  {certs_html}
</body>
</html>"""


def generate_tailored_resume_pdf(
    browser_context,
    profile,
    job_title: str,
    company: str,
    jd_text: str,
) -> tuple[Path | None, dict]:
    """
    Scores JD match and, when enabled & below threshold (or always_tailor=true),
    generates a single-page ATS-friendly PDF resume tailored strictly from real
    facts in `profile.yaml`. Returns (pdf_path_or_None, match_report).
    """
    cfg = profile.data.get("resume_tailoring", {}) or {}
    report = score_resume_match(jd_text, profile)
    if not cfg.get("enabled", True):
        return None, report

    always = bool(cfg.get("always_tailor", False))
    if not report["needs_tailoring"] and not always:
        return None, report

    out_dir = Path(str(cfg.get("output_dir") or "tailored_resumes"))
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9]+", "_", f"{company}_{job_title}").strip("_")[:50] or "job"
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    html_path = out_dir / f"{slug}_{ts}.html"
    pdf_path = out_dir / f"{slug}_{ts}.pdf"

    summary = _build_summary(profile, job_title, company, report["matched_skills"], jd_text)
    doc_html = _render_resume_html(
        profile, job_title, summary, report["matched_skills"], report["all_real_skills"], jd_text
    )
    html_path.write_text(doc_html, encoding="utf-8")

    pdf_page = None
    try:
        pdf_page = browser_context.new_page()
        pdf_page.set_content(doc_html, wait_until="load")
        pdf_page.pdf(path=str(pdf_path), format="A4", print_background=True)
        print(
            f"  [Resume Tailor] Match {int(report['score'] * 100)}% — tailored PDF ready: {pdf_path.name}"
        )
        if report["missing_skills"]:
            print(
                f"  [Resume Tailor] Skill gaps (NOT fabricated): {', '.join(report['missing_skills'][:8])}"
            )
        return pdf_path, report
    except Exception as e:
        print(f"  [Resume Tailor] Could not export PDF (HTML saved at {html_path}): {e}")
        return None, report
    finally:
        if pdf_page:
            try:
                pdf_page.close()
            except Exception:
                pass
