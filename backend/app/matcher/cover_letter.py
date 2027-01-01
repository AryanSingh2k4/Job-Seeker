"""Structured 3-paragraph cover letter generator (§6.2, §11.4)."""

from __future__ import annotations


def generate_cover_letter(
    candidate_name: str,
    job_title: str,
    company_name: str,
    top_bullet: str,
    tone: str = "technical_direct",
) -> str:
    """Generate structured 3-paragraph cover letter grounded in real verified facts."""
    greeting = f"Dear Hiring Team at {company_name},"
    opening = {
        "startup_collaborative": f"I’d love to join {company_name} as your next {job_title}.",
        "enterprise_formal": f"Please consider my application for the {job_title} position at {company_name}.",
    }.get(tone, f"I’m applying for the {job_title} position at {company_name}.")
    paragraphs = [greeting, opening]
    if top_bullet.strip():
        paragraphs.append(top_bullet.strip())
    paragraphs.extend([
        f"I would welcome the chance to discuss how I could contribute to {company_name}. Thank you for considering my application.",
        f"Sincerely,\n{candidate_name}",
    ])
    return "\n\n".join(paragraphs)
