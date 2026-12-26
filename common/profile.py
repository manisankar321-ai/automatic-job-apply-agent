"""Loads and validates the applicant profile from profile.yaml."""
import yaml
from pathlib import Path


class Profile:
    def __init__(self, data: dict):
        self.data = data

    @classmethod
    def load(cls, path: str = "profile.yaml") -> "Profile":
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(
                f"{path} not found. Copy profile.yaml and fill in your real details first."
            )
        with p.open() as f:
            data = yaml.safe_load(f)
        cls._validate(data)
        return cls(data)

    @staticmethod
    def _validate(data: dict):
        required_blocking = [
            "total_experience_years",
            "notice_period_days",
            "current_ctc_lpa",
            "expected_ctc_lpa",
            "resume_file_name",
        ]
        missing = [k for k in required_blocking if data.get(k) in (None, "")]
        if missing:
            raise ValueError(
                "profile.yaml is missing required fields before this can run safely: "
                + ", ".join(missing)
                + ". These gate real screening questions — fill them in with your real numbers."
            )

    def __getattr__(self, item):
        if item in self.data:
            return self.data[item]
        raise AttributeError(item)

    @staticmethod
    def _format_lpa(value) -> str:
        s = str(value).strip()
        if not s:
            return ""
        return s if "lpa" in s.lower() else f"{s} LPA"

    def applicant_info(self) -> dict:
        """Contact details used on direct company career pages and email notifications."""
        a = self.data.get("applicant", {}) or {}
        cleaned = {}
        placeholders = {
            "your name", "your.email@example.com", "your@email.com",
            "+91-0000000000", "https://linkedin.com/in/your-profile",
            "https://github.com/your-username", "https://your-portfolio.example.com",
        }
        for key in ("full_name", "email", "phone", "linkedin_url", "github_url", "portfolio_url"):
            val = str(a.get(key) or "").strip()
            cleaned[key] = "" if val.lower() in placeholders else val
        return cleaned

    def answer_library(self) -> dict:
        """Common recurring screening-question answers, pre-computed once."""
        d = self.data
        applicant = self.applicant_info()
        primary = [str(s).strip() for s in (d.get("skills_primary") or []) if str(s).strip()]
        adjacent = [str(s).strip() for s in (d.get("skills_adjacent") or []) if str(s).strip()]
        skill_set = ", ".join(dict.fromkeys(primary + adjacent))
        return {
            "years_experience": str(d["total_experience_years"]),
            "notice_period": (
                "Immediately available" if d.get("immediately_available")
                else f"{d['notice_period_days']} days"
            ),
            "current_ctc": (
                "Prefer to discuss" if d.get("ctc_disclosure_policy") == "negotiable"
                else self._format_lpa(d["current_ctc_lpa"])
            ),
            "expected_ctc": (
                "Negotiable" if d.get("ctc_disclosure_policy") == "negotiable"
                else self._format_lpa(d["expected_ctc_lpa"])
            ),
            "current_employer": str(d.get("current_employer") or "Student / Fresher").strip(),
            "country": str(d.get("country_only") or "India").strip(),
            "postal_code": str(d.get("postal_code") or "").strip(),
            "skill_set": skill_set,
            "current_city": d.get("current_city", ""),
            "relocate": "Yes" if d.get("relocate_cities") else "No",
            "night_shift": "Yes" if d.get("night_shift_ok") else "No",
            "weekend_work": "Yes" if d.get("weekend_ok") else "No",
            "full_name": applicant.get("full_name", ""),
            "email": applicant.get("email", ""),
            "phone": applicant.get("phone", ""),
            "linkedin_url": applicant.get("linkedin_url", ""),
            "github_url": applicant.get("github_url", ""),
            "portfolio_url": applicant.get("portfolio_url", ""),
        }

    def resume_path(self) -> Path | None:
        name = str(self.data.get("resume_file_name") or "").strip()
        if not name:
            return None
        p = Path(name)
        return p if p.exists() else None
