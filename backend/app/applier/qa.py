"""Intelligent Q&A Answering Engine (§5, §12).

Two-tier resolution:
  Tier 1: Deterministic regex/fuzzy mapping against candidate profile.
  Tier 2: LLM fallback (strictly truthfulness-constrained, profile-grounded).
CRITICAL RULE (Amendment 2):
  High-stakes questions (work-auth, visa sponsorship, criminal history,
  security clearance, exact years of experience) are NEVER LLM-guessed.
  They must be answered from verified profile data or flagged UNRESOLVED.
"""

from __future__ import annotations

import difflib
import logging
import re
from dataclasses import dataclass, field

from app.llm.router import TaskKind, complete
from app.schemas.profile import CandidateProfileOut

logger = logging.getLogger(__name__)

# Patterns for High-Stakes Screening Questions (Non-negotiable gate)
HIGH_STAKES_PATTERNS = [
    re.compile(r"\bsponsor(?:ship)?\b|\bvisa\b|\bcitizen(?:ship)?\b|work eligibility", re.IGNORECASE),
    re.compile(r"\byears?\b.*\bexperience\b|\btotal years\b", re.IGNORECASE),
    re.compile(r"\b(consent|agree|certify|attest|acknowledge)\b", re.IGNORECASE),
    re.compile(r"authorized\s+to\s+work|legally\s+authorized|work\s+authorization|right\s+to\s+work", re.IGNORECASE),
    re.compile(r"require\s+(visa\s+)?sponsorship|sponsor\s*(now|in\s+the\s+future)|future\s+sponsorship", re.IGNORECASE),
    re.compile(r"criminal|convicted|felony|misdemeanor|background\s+check", re.IGNORECASE),
    re.compile(r"security\s+clearance|polygraph|secret\s+clearance|top\s+secret", re.IGNORECASE),
    re.compile(r"years\s+of(\s+professional)?\s+experience|how\s+many\s+years|years\s+experience", re.IGNORECASE),
]


@dataclass
class ScreeningQuestion:
    text: str
    field_type: str = "text"  # text, select, radio, checkbox, number, textarea
    name: str = ""
    field_id: str = ""
    options: list[str] = field(default_factory=list)
    required: bool = False


@dataclass
class QAResolution:
    question_text: str
    answer_value: str
    resolution_tier: str  # "DETERMINISTIC" | "LLM_GENERATED" | "UNRESOLVED"
    confidence_score: float
    is_high_stakes: bool
    user_verified: bool = False


def is_high_stakes_question(question_text: str) -> bool:
    """Check if the question matches any high-stakes pattern."""
    for pat in HIGH_STAKES_PATTERNS:
        if pat.search(question_text):
            return True
    return False


def snap_option(target_value: str, available_options: list[str]) -> str | None:
    """Snap a resolved value to the closest matching option in available_options."""
    if not available_options:
        return target_value

    clean_target = target_value.lower().strip()

    # 1. Exact match (case-insensitive)
    for opt in available_options:
        if opt.lower().strip() == clean_target:
            return opt

    # 2. Boolean / Yes-No canonical mappings
    bool_map = {
        "yes": ["yes", "true", "y", "authorized", "eligible"],
        "no": ["no", "false", "n", "not authorized", "ineligible"],
    }
    if clean_target in ("yes", "true", "1"):
        for opt in available_options:
            if opt.lower().strip() in bool_map["yes"]:
                return opt
    elif clean_target in ("no", "false", "0"):
        for opt in available_options:
            if opt.lower().strip() in bool_map["no"]:
                return opt

    # 3. Substring / Token containment
    for opt in available_options:
        clean_opt = opt.lower().strip()
        # e.g., target "us_citizen" in "U.S. citizen"
        normalized_target = re.sub(r"[^a-z0-9]", "", clean_target)
        normalized_opt = re.sub(r"[^a-z0-9]", "", clean_opt)
        if normalized_target in normalized_opt or normalized_opt in normalized_target:
            return opt

    # 4. Fuzzy SequenceMatcher (threshold >= 0.75)
    best_match = None
    best_score = 0.0
    for opt in available_options:
        score = difflib.SequenceMatcher(None, clean_target, opt.lower().strip()).ratio()
        if score > best_score:
            best_score = score
            best_match = opt

    if best_match and best_score >= 0.75:
        return best_match

    return None


class QAResolver:
    """Intelligent Question & Answer resolver with safety gates."""

    def __init__(self, profile: CandidateProfileOut) -> None:
        self.profile = profile

    async def resolve(self, q: ScreeningQuestion) -> QAResolution:
        """Resolve answer with Tier 1 deterministic router, then Tier 2 LLM fallback."""
        label = " ".join((q.text, q.name, q.field_id)).replace("_", " ")
        high_stakes = is_high_stakes_question(label)

        # --- Tier 1: Deterministic Router ---
        tier1_ans = self._resolve_deterministic(q)
        if tier1_ans and high_stakes and q.options:
            # Fuzzy matches can map an answer to its opposite (e.g. "not authorized").
            def normalized(value: str) -> str:
                return re.sub(r"[\s._-]", "", value.casefold())

            tier1_ans = next((o for o in q.options if normalized(o) == normalized(tier1_ans)), None)
        if tier1_ans:
            snapped = snap_option(tier1_ans, q.options) if q.options else tier1_ans
            return QAResolution(
                question_text=q.text,
                answer_value=snapped or tier1_ans,
                resolution_tier="DETERMINISTIC",
                confidence_score=1.0,
                is_high_stakes=high_stakes,
                user_verified=True,
            )

        # --- High-Stakes Gate ---
        # High-stakes questions must NEVER be guessed by an LLM!
        if not high_stakes and re.search(r"hear about us|referral|\bsource\b", label, re.IGNORECASE):
            return QAResolution(q.text, "", "UNRESOLVED", 0.0, False)
        if high_stakes:
            logger.warning(
                "High-stakes question '%s' could not be resolved from verified profile. Halting.",
                q.text,
            )
            return QAResolution(
                question_text=q.text,
                answer_value="",
                resolution_tier="UNRESOLVED",
                confidence_score=0.0,
                is_high_stakes=True,
                user_verified=False,
            )

        # --- Tier 2: LLM Fallback (Non-high-stakes only) ---
        tier2_ans = await self._resolve_llm(q)
        if tier2_ans:
            snapped = snap_option(tier2_ans, q.options) if q.options else tier2_ans
            return QAResolution(
                question_text=q.text,
                answer_value=snapped or tier2_ans,
                resolution_tier="LLM_GENERATED",
                confidence_score=0.85,
                is_high_stakes=False,
                user_verified=False,
            )

        return QAResolution(
            question_text=q.text,
            answer_value="",
            resolution_tier="UNRESOLVED",
            confidence_score=0.0,
            is_high_stakes=False,
            user_verified=False,
        )

    def _resolve_deterministic(self, q: ScreeningQuestion) -> str | None:
        """Rule-based pattern matching against profile attributes."""
        text_lower = q.text.lower()
        name_lower = q.name.lower()
        id_lower = q.field_id.lower()
        combined = f"{text_lower} {name_lower} {id_lower}"

        combined = combined.replace("_", " ")
        if re.search(r"\b(consent|agree|certify|attest|acknowledge)\b", combined):
            return None
        for answer in self.profile.qa:
            if (answer.source == "USER_VERIFIED"
                    and answer.question_canonical.strip().casefold() == q.text.strip().casefold()):
                return answer.answer_value

        if re.search(r"authorized\s+to\s+work|legally\s+authorized|work\s+authorization", combined):
            auth = re.sub(r"[._]", "", self.profile.work_authorization.lower().replace("_", " ")).strip()
            if re.search(r"\b(not|without|except|sponsorship|sponsor)\b", combined):
                return None
            # Never infer citizenship from a residence permit or an unfamiliar label.
            us_options = {
                "us citizen": "us_citizen", "united states citizen": "us_citizen",
                "us permanent resident": "us_permanent_resident",
                "us work visa": "us_work_visa", "us work visa (h-1b)": "us_work_visa",
            }
            value = us_options.get(auth)
            if not value:
                return None
            if re.search(r"\bin\s+", text_lower) and not re.search(
                r"\bin\s+(?:the\s+)?(?:united states|u\.?s\.?a?)\b", text_lower
            ):
                return None
            if any(re.sub(r"[\s._-]", "", o.lower()) == value.replace("_", "") for o in q.options):
                return value
            return "Yes" if re.search(r"\b(united states|u\.?s\.?a?)\b", text_lower) else None

        if re.search(r"require\s+(visa\s+)?sponsorship|sponsor\s*(now|in\s+the\s+future)", combined):
            if re.search(r"\b(not|without)\b", combined):
                return None
            needed = self.profile.requires_sponsorship or (
                "future" in combined and self.profile.requires_future_sponsorship
            )
            return "yes" if needed else "no"

        skill_match = re.search(r"years\s+of\s+(?:professional\s+)?(.+?)\s+experience\b", text_lower)
        if skill_match:
            target = skill_match.group(1).strip()
            for skill in self.profile.skills:
                if target in {name.strip().lower() for name in [skill.canonical_name, *skill.aliases]}:
                    if skill.proficiency == "unspecified":
                        return None
                    return f"{skill.years_of_experience:g}"
            return None

        if is_high_stakes_question(combined):
            return None

        # 4. Relocation
        if re.search(r"relocate|relocation", combined):
            if hasattr(self.profile, "willing_to_relocate"):
                return "yes" if self.profile.willing_to_relocate else "no"
            pref = (getattr(self.profile, "relocation_preference", "") or "").lower()
            if "no" in pref or "remote" in pref:
                return "no"
            return "yes"

        # 8. Standard personal fields
        parts = self.profile.full_name.split()
        first_name = getattr(self.profile, "first_name", parts[0] if parts else "")
        last_name = getattr(self.profile, "last_name", parts[-1] if len(parts) > 1 else "")
        loc = getattr(self.profile, "location", None) or f"{getattr(self.profile, 'city', '')}, {getattr(self.profile, 'state', '')}".strip(", ")

        if re.search(r"^first\s*name", combined):
            return first_name
        if re.search(r"^last\s*name", combined):
            return last_name
        if re.search(r"\b(email)\b", combined):
            return self.profile.email
        if re.search(r"\b(phone|tel|telephone|mobile)\b", combined):
            return self.profile.phone
        if re.search(r"location|city|address", combined):
            return loc
        if re.search(r"linkedin", combined):
            return self.profile.linkedin_url or ""
        if re.search(r"github", combined):
            return self.profile.github_url or ""

        return None

    async def _resolve_llm(self, q: ScreeningQuestion) -> str | None:
        """Call LLM router for non-high-stakes questions grounded in candidate profile."""
        prompt = f"""You are answering a job application screening question for a candidate.
Question: {q.text}
Field Type: {q.field_type}
Options available: {q.options}

Candidate Summary:
Name: {self.profile.full_name}
Target titles: {self.profile.target_preferences.get('target_titles', [])}
Skills: {[s.canonical_name for s in self.profile.skills]}
Experiences: {[e.company_name + ': ' + e.role_title for e in self.profile.work_experiences]}

Answer concisely, truthfully, and professionally based strictly on the candidate profile.
Return ONLY the raw answer string, without quotes or explanation.
"""
        try:
            res = await complete(
                task=TaskKind.QA_ANSWER,
                messages=[
                    {"role": "system", "content": "You are a precise job application assistant. Be concise and truthful."},
                    {"role": "user", "content": prompt},
                ],
            )
            return res.strip() if isinstance(res, str) else None
        except Exception as e:
            logger.warning("LLM question answering failed: %s", e)
            return None
