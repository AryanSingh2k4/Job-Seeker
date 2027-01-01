"""Composite match scoring engine for JobSeeker (§6.2).

Normalize the available skill and experience weights. No model confidence is assumed.
"""

from __future__ import annotations

from typing import List, Set

from app.schemas.job import (
    HardGateDetail,
    ParsedJobProfile,
    ScoreBreakdown,
    ScoreComponents,
)
from app.schemas.profile import CandidateProfileOut


def compute_match_score(parsed_job: ParsedJobProfile, profile: CandidateProfileOut | None) -> ScoreBreakdown:
    if not profile:
        return ScoreBreakdown(
            final=0.0,
            hard_gate=HardGateDetail(passed=False, reasons=["no_candidate_profile"]),
            components=ScoreComponents(),
            matched_skills=[],
            missing_skills=parsed_job.required_hard_skills,
            degraded=True,
        )

    # 1. Candidate skills set (canonical + aliases lowercased)
    candidate_skills: Set[str] = set()
    total_candidate_years = 0.0
    for s in profile.skills:
        candidate_skills.add(s.canonical_name.strip().lower())
        for a in s.aliases:
            candidate_skills.add(a.strip().lower())
        total_candidate_years = max(total_candidate_years, s.years_of_experience)

    keywords = profile.target_preferences.get("resume_keywords", [])
    if isinstance(keywords, list):
        candidate_skills.update(k.strip().lower() for k in keywords if isinstance(k, str))
    for exp in [*profile.work_experiences, *profile.projects]:
        for tech in exp.technologies:
            candidate_skills.add(tech.strip().lower())

    # 2. Hard Gate Checks
    gate_passed = True
    gate_reasons: List[str] = []

    # Visa gate
    if profile.requires_sponsorship and parsed_job.visa_sponsorship_statement == "not_supported":
        gate_passed = False
        gate_reasons.append("visa_sponsorship_not_supported")

    # Seniority gap gate
    if total_candidate_years and parsed_job.min_years_experience and parsed_job.min_years_experience >= (total_candidate_years + 3.0):
        gate_passed = False
        gate_reasons.append(f"seniority_gap ({parsed_job.min_years_experience}y req vs {total_candidate_years}y cand)")

    # 3. Sub-scores computation
    # S_req
    req_skills = parsed_job.required_hard_skills or []
    matched_skills = [s for s in req_skills if s.strip().lower() in candidate_skills]
    missing_skills = [s for s in req_skills if s.strip().lower() not in candidate_skills]
    s_req = len(matched_skills) / len(req_skills) if req_skills else 1.0

    # S_pref
    pref_skills = parsed_job.preferred_hard_skills or []
    matched_pref = [s for s in pref_skills if s.strip().lower() in candidate_skills]
    s_pref = len(matched_pref) / len(pref_skills) if pref_skills else 1.0

    # A missing duration is unknown. Exceeding a minimum is not a penalty.
    job_years = parsed_job.min_years_experience
    has_experience = bool(job_years and total_candidate_years)
    s_exp = min(1.0, total_candidate_years / job_years) if has_experience else 0.0
    total_skills = len(req_skills) + len(pref_skills)
    s_vec = (len(matched_skills) + len(matched_pref)) / max(total_skills, 1)
    weights = []
    if req_skills:
        weights.append((0.35, s_req))
    if pref_skills:
        weights.append((0.15, s_pref))
    if total_skills:
        weights.append((0.20, s_vec))
    if has_experience:
        weights.append((0.10, s_exp))
    composite = 0.0
    if gate_passed and weights:
        composite = sum(w * score for w, score in weights) / sum(w for w, _ in weights)
    final_score = round(composite * 100.0, 1)

    return ScoreBreakdown(
        final=final_score,
        hard_gate=HardGateDetail(passed=gate_passed, reasons=gate_reasons),
        components=ScoreComponents(
            s_req=round(s_req, 2),
            s_pref=round(s_pref, 2),
            s_vec=round(s_vec, 2),
            s_llm=0.0,
            s_exp=round(s_exp, 2),
        ),
        matched_skills=matched_skills,
        missing_skills=missing_skills,
        degraded=True,
    )
