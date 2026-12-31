"""Candidate Profile routes for JobSeeker (§7.1)."""

from __future__ import annotations

import re
import uuid
from datetime import date
from io import BytesIO
from typing import List

from fastapi import APIRouter, Depends, File, UploadFile, status
from pypdf import PdfReader
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_db
from app.errors import AppException
from app.matcher.extract import extract_skills
from app.matcher.service import invalidate_worker_scores
from app.models.candidate import (
    CandidateProfile,
    Certification,
    Education,
    ExperienceBullet,
    Project,
    QAKnowledgeBase,
    ResumeImportDraft,
    Skill,
    WorkExperience,
)
from app.schemas.profile import (
    CandidateProfileIn,
    CandidateProfileOut,
    QAKnowledgeItem,
    ResumeImportConfirmIn,
    ResumeImportDraftOut,
)

router = APIRouter(prefix="/profile", tags=["profile"])


@router.get("", response_model=CandidateProfileOut)
def get_profile(db: Session = Depends(get_db)) -> CandidateProfileOut:
    profile = db.query(CandidateProfile).first()
    if not profile:
        raise AppException(
            code="not_found",
            message="No candidate profile configured yet",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    return CandidateProfileOut.model_validate(profile)


@router.post("", response_model=CandidateProfileOut)
def upsert_profile(payload: CandidateProfileIn, db: Session = Depends(get_db)) -> CandidateProfileOut:
    profile = db.query(CandidateProfile).first()
    scalar_fields = payload.model_dump(exclude={
        "skills", "work_experiences", "education", "projects", "certifications"
    }, exclude_unset=profile is not None)
    if profile is None:
        profile = CandidateProfile(id=str(uuid.uuid4()), **scalar_fields)
        db.add(profile)
    else:
        for key, value in scalar_fields.items():
            setattr(profile, key, value)

    db.flush()

    # Sync skills
    if "skills" in payload.model_fields_set:
        db.query(Skill).filter(Skill.candidate_id == profile.id).delete()
        for s in payload.skills:
            db.add(
                Skill(
                    id=str(uuid.uuid4()),
                    candidate_id=profile.id,
                    canonical_name=s.canonical_name,
                    category=s.category,
                    proficiency=s.proficiency,
                    years_of_experience=s.years_of_experience,
                    last_used_year=s.last_used_year,
                    aliases=s.aliases,
                )
            )

    # Sync work experiences + bullets
    if "work_experiences" in payload.model_fields_set:
        db.query(WorkExperience).filter(WorkExperience.candidate_id == profile.id).delete()
        for exp in payload.work_experiences:
            exp_id = str(uuid.uuid4())
            db.add(
                WorkExperience(
                    id=exp_id,
                    candidate_id=profile.id,
                    company_name=exp.company_name,
                    company_url=exp.company_url,
                    role_title=exp.role_title,
                    location=exp.location,
                    location_type=exp.location_type,
                    start_date=exp.start_date,
                    end_date=exp.end_date,
                    is_current=exp.is_current,
                    technologies=exp.technologies,
                )
            )
            for b in exp.bullets:
                db.add(
                    ExperienceBullet(
                        id=str(uuid.uuid4()),
                        experience_id=exp_id,
                        raw_text=b.raw_text,
                        action_verb=b.action_verb,
                        skills_used=b.skills_used,
                        metrics_quantified=b.metrics_quantified,
                        domain_tags=b.domain_tags,
                        verified=b.verified,
                        priority_score=b.priority_score,
                    )
                )

    # Sync education
    if "education" in payload.model_fields_set:
        db.query(Education).filter(Education.candidate_id == profile.id).delete()
        for edu in payload.education:
            db.add(
                Education(
                    id=str(uuid.uuid4()),
                    candidate_id=profile.id,
                    institution=edu.institution,
                    degree=edu.degree,
                    field_of_study=edu.field_of_study,
                    start_date=edu.start_date,
                    end_date=edu.end_date,
                    gpa=edu.gpa,
                    honors=edu.honors,
                    relevant_coursework=edu.relevant_coursework,
                )
            )

    # Sync projects
    if "projects" in payload.model_fields_set:
        db.query(Project).filter(Project.candidate_id == profile.id).delete()
        for proj in payload.projects:
            proj_id = str(uuid.uuid4())
            db.add(
                Project(
                    id=proj_id,
                    candidate_id=profile.id,
                    name=proj.name,
                    role=proj.description,
                    repo_url=proj.url,
                    live_url=proj.live_url,
                    technologies=proj.technologies,
                    start_date=proj.start_date,
                    end_date=proj.end_date,
                )
            )
            for b in proj.bullets:
                db.add(
                    ExperienceBullet(
                        id=str(uuid.uuid4()),
                        project_id=proj_id,
                        raw_text=b.raw_text,
                        action_verb=b.action_verb,
                        skills_used=b.skills_used,
                        metrics_quantified=b.metrics_quantified,
                        domain_tags=b.domain_tags,
                        verified=b.verified,
                        priority_score=b.priority_score,
                    )
                )

    # Sync certifications
    if "certifications" in payload.model_fields_set:
        db.query(Certification).filter(Certification.candidate_id == profile.id).delete()
        for cert in payload.certifications:
            db.add(
                Certification(
                    id=str(uuid.uuid4()),
                    candidate_id=profile.id,
                    name=cert.name,
                    issuing_organization=cert.issuing_organization,
                    issue_date=cert.issue_date,
                    expiration_date=cert.expiration_date,
                    credential_id=cert.credential_id,
                    verification_url=cert.credential_url,
                )
            )

    db.flush()
    invalidate_worker_scores(db)
    db.refresh(profile)
    return CandidateProfileOut.model_validate(profile)


def _parse_resume(content: bytes) -> dict:
    try:
        if content.startswith(b"%PDF-"):
            reader = PdfReader(BytesIO(content))
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
        else:
            text = content.decode("utf-8-sig")
    except Exception as exc:
        raise AppException("validation_error", "Choose a readable PDF or UTF-8 text file", 422) from exc
    text = text.strip()
    if not text or "\0" in text or len(text) >= 500_000:
        raise AppException("validation_error", "Choose a readable résumé under 500,000 characters", 422)

    fields = {"status": "DRAFT", "skills": [
        {"id": str(uuid.uuid4()), "canonical_name": name, "verified": False}
        for name in extract_skills(text)
    ]}
    first = text.splitlines()[0].strip()
    if 2 <= len(first.split()) <= 5 and all(c.isalpha() or c in " .'-" for c in first):
        fields["full_name"] = first
    email = re.search(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", text)
    phone = re.search(r"(?<!\d)\+?\d[ \d().-]{7,22}\d(?!\d)", text)
    if email:
        fields["email"] = email.group()
    if phone:
        fields["phone"] = phone.group()
    if not fields["skills"] and not email and not phone:
        raise AppException("validation_error", "No contact details or recognized skills found", 422)
    return fields


@router.post("/import-resume", response_model=ResumeImportDraftOut)
async def import_resume(file: UploadFile = File(...), db: Session = Depends(get_db)) -> ResumeImportDraftOut:
    content = await file.read(5_000_001)
    if len(content) > 5_000_000:
        raise AppException("validation_error", "Select a file under 5 MB", 413)
    data = await run_in_threadpool(_parse_resume, content)
    draft = ResumeImportDraft(file_name=(file.filename or "resume")[:255], parsed_json=data)
    db.add(draft)
    db.commit()
    return ResumeImportDraftOut(draft_id=draft.id, draft=data)


@router.post("/import-resume/confirm", response_model=CandidateProfileOut)
def confirm_import_resume(payload: ResumeImportConfirmIn, db: Session = Depends(get_db)) -> CandidateProfileOut:
    draft = db.get(ResumeImportDraft, payload.draft_id)
    if not draft:
        raise AppException("not_found", "Resume import draft not found", 404)
    if draft.status != "DRAFT":
        raise AppException("invalid_state", "This draft is no longer pending", 409)

    profile = db.query(CandidateProfile).first()
    data = draft.parsed_json
    accepted = set(payload.accepted.get("skill_ids", []))
    available = {s["id"]: s["canonical_name"] for s in data.get("skills", []) if "id" in s}
    if not accepted.issubset(available) or any(
        ids for key, ids in payload.accepted.items() if key != "skill_ids"
    ):
        raise AppException("validation_error", "Select only items from this draft", 422)

    required = {"full_name", "phone", "email", "city", "state", "country", "work_authorization"}
    edits = payload.edits or {}
    if any(key not in required or not isinstance(value, str) or not value.strip()
           for key, value in edits.items()):
        raise AppException("validation_error", "Invalid contact or work authorization edits", 422)
    fields = {key: value.strip() for key, value in edits.items()}
    if profile is None:
        fields = {**{k: data[k] for k in ("full_name", "phone", "email") if data.get(k)}, **fields}
        missing = required.difference(fields)
        if missing:
            raise AppException("validation_error", "Complete missing profile fields in edits", 422,
                               {"missing": sorted(missing)})
    if "email" in fields and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", fields["email"]):
        raise AppException("validation_error", "Enter a valid email address", 422)

    claimed = db.query(ResumeImportDraft).filter_by(id=draft.id, status="DRAFT").update({"status": "CONFIRMED"})
    if not claimed:
        raise AppException("invalid_state", "This draft is no longer pending", 409)
    if profile is None:
        profile = CandidateProfile(**fields, summary_baseline="")
        db.add(profile)
        db.flush()
    else:
        for key, value in fields.items():
            setattr(profile, key, value)
    draft.candidate_id = profile.id
    known = {s.canonical_name.casefold() for s in profile.skills}
    for key, name in available.items():
        if key in accepted and name.casefold() not in known:
            profile.skills.append(Skill(canonical_name=name, category="technical",
                                        proficiency="unspecified", years_of_experience=0,
                                        last_used_year=date.today().year))
            known.add(name.casefold())
    db.flush()
    invalidate_worker_scores(db)
    db.refresh(profile)
    return CandidateProfileOut.model_validate(profile)


@router.get("/qa", response_model=List[QAKnowledgeItem])
def list_qa(db: Session = Depends(get_db)) -> List[QAKnowledgeItem]:
    profile = db.query(CandidateProfile).first()
    if not profile:
        return []
    items = db.query(QAKnowledgeBase).filter(QAKnowledgeBase.candidate_id == profile.id).all()
    return [
        QAKnowledgeItem(
            id=q.id,
            category=q.category,
            question_canonical=q.question_canonical,
            question_patterns=q.question_patterns or [],
            answer_value=q.answer_value,
            answer_type=q.answer_type,
            source=q.source,
            confidence_score=q.confidence_score,
        )
        for q in items
    ]


@router.post("/qa", response_model=QAKnowledgeItem)
def upsert_qa(payload: QAKnowledgeItem, db: Session = Depends(get_db)) -> QAKnowledgeItem:
    profile = db.query(CandidateProfile).first()
    if not profile:
        raise AppException("not_found", "Save a profile before adding answers", 404)

    row = (
        db.query(QAKnowledgeBase)
        .filter(
            QAKnowledgeBase.candidate_id == profile.id,
            QAKnowledgeBase.question_canonical == payload.question_canonical,
        )
        .first()
    )

    if not row:
        row = QAKnowledgeBase(
            id=str(uuid.uuid4()),
            candidate_id=profile.id,
            category=payload.category,
            question_canonical=payload.question_canonical,
            question_patterns=payload.question_patterns,
            answer_value=payload.answer_value,
            answer_type=payload.answer_type,
            source="USER_VERIFIED",
            confidence_score=payload.confidence_score,
        )
        db.add(row)
    else:
        row.category = payload.category
        row.question_patterns = payload.question_patterns
        row.answer_value = payload.answer_value
        row.answer_type = payload.answer_type
        row.source = "USER_VERIFIED"
        row.confidence_score = payload.confidence_score

    db.commit()
    db.refresh(row)
    return QAKnowledgeItem(
        id=row.id,
        category=row.category,
        question_canonical=row.question_canonical,
        question_patterns=row.question_patterns or [],
        answer_value=row.answer_value,
        answer_type=row.answer_type,
        source=row.source,
        confidence_score=row.confidence_score,
    )
