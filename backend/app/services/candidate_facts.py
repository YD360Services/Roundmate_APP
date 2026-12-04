"""
Candidate facts from resumes, with provenance (LLD #13, non-negotiable #2).

Rules-based extraction only (no LLM): every stored fact carries the resume id and the exact source
line it came from, so an answer can only claim first-person experience that is traceable to the
candidate's own document. Imported facts are `verified=False` / `verification_status="imported"`
until the user confirms them; a job title alone is never treated as project evidence.
"""
import json
import re
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CandidateProfile, CandidateProject, Resume
from app.services.transcript_intelligence import transcript_engine

_SECTION_RE = re.compile(r"^\s*(skills|technical skills|core skills|technologies|tech stack|projects|key projects|personal projects|"
                         r"experience|work experience|professional experience|employment|education|certifications|summary|"
                         r"profile|achievements|awards|languages|interests)\s*:?\s*$", re.IGNORECASE)
_BULLET_RE = re.compile(r"^\s*([-•*▪●◦·]|\d+[.)])\s+")
_OWNERSHIP_VERBS = [
    ("led", "led"), ("owned", "owner"), ("architected", "architect"), ("designed", "designer"),
    ("built", "builder"), ("developed", "developer"), ("implemented", "implementer"),
    ("created", "creator"), ("migrated", "implementer"), ("optimized", "implementer"), ("contributed", "contributor"),
]
_MAX_QUOTE = 220


def _sections(text: str) -> Dict[str, List[str]]:
    current = "header"
    out: Dict[str, List[str]] = {current: []}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _SECTION_RE.match(line)
        if m:
            current = m.group(1).lower()
            out.setdefault(current, [])
            continue
        out.setdefault(current, []).append(line)
    return out


def _skills(sections: Dict[str, List[str]], full_text: str) -> List[Dict[str, Any]]:
    found: Dict[str, Dict[str, Any]] = {}
    for key in ("skills", "technical skills", "core skills", "technologies", "tech stack"):
        for line in sections.get(key, []):
            body = line.split(":", 1)[-1]
            for token in re.split(r"[,|/;•]", body):
                name = token.strip(" -*•\t")
                if 1 < len(name) <= 40 and name.lower() not in found:
                    found[name.lower()] = {"value": name, "quote": line[:_MAX_QUOTE]}
    # Technologies mentioned anywhere (canonical names), with the first line that mentions them.
    lines = full_text.splitlines()
    for tech in transcript_engine.detect_technologies(full_text.lower()):
        if tech.lower() in found:
            continue
        quote = next((ln.strip() for ln in lines if tech.lower() in ln.lower()), "")
        found[tech.lower()] = {"value": tech, "quote": quote[:_MAX_QUOTE]}
    return list(found.values())


def _ownership(lines: List[str]) -> str:
    joined = " ".join(lines).lower()
    for verb, role in _OWNERSHIP_VERBS:
        if re.search(rf"\b{verb}\b", joined):
            return role
    return "unspecified"


def _projects(sections: Dict[str, List[str]]) -> List[Dict[str, Any]]:
    projects: List[Dict[str, Any]] = []
    for key in ("projects", "key projects", "personal projects"):
        current: Optional[Dict[str, Any]] = None
        for line in sections.get(key, []):
            is_bullet = bool(_BULLET_RE.match(line))
            clean = _BULLET_RE.sub("", line).strip()
            if not is_bullet and len(clean) <= 90:
                if current:
                    projects.append(current)
                current = {"name": clean.split("|")[0].split("–")[0].split(" - ")[0].strip(" :"), "lines": []}
            elif current is not None:
                current["lines"].append(clean)
        if current:
            projects.append(current)

    out = []
    for p in projects:
        if not p["name"] or not p["lines"]:
            continue  # a bare title with no description is not evidence
        body = " ".join(p["lines"])
        out.append({
            "name": p["name"][:255],
            "ownership_role": _ownership(p["lines"]),
            "tech_stack": transcript_engine.detect_technologies(body.lower()),
            "summary": body[:1000],
            "quote": p["lines"][0][:_MAX_QUOTE],
        })
    return out


def extract_resume_facts(resume_text: str) -> Dict[str, Any]:
    sections = _sections(resume_text)
    return {"skills": _skills(sections, resume_text or ""), "projects": _projects(sections)}


async def refresh_profile_from_active_resume(db: AsyncSession, user_id: str) -> Dict[str, Any]:
    """Rebuild resume-sourced facts for a user from their active resume. User-confirmed facts are kept."""
    try:
        uid = uuid.UUID(str(user_id))
    except ValueError:
        return {"status": "skipped", "reason": "bad_user_id"}

    resume = (await db.execute(
        select(Resume).where(Resume.user_id == uid, Resume.is_active.is_(True)).order_by(Resume.uploaded_at.desc()).limit(1)
    )).scalar_one_or_none()

    profile = (await db.execute(select(CandidateProfile).where(CandidateProfile.user_id == str(uid)))).scalar_one_or_none()
    if profile is None:
        profile = CandidateProfile(user_id=str(uid), tenant_id=str(uid), profile_version=0)
        db.add(profile)
        await db.flush()

    # Drop previously imported resume facts; keep anything the user confirmed or said in a session.
    await db.execute(delete(CandidateProject).where(CandidateProject.user_id == str(uid), CandidateProject.evidence_source == "resume"))
    kept_facts = [f for f in json.loads(profile.verified_facts_json or "[]") if f.get("source") != "resume"]

    facts = extract_resume_facts(resume.parsed_content) if resume else {"skills": [], "projects": []}
    rid = str(resume.id) if resume else None
    new_facts = kept_facts + [
        {"type": "skill", "value": s["value"], "source": "resume", "resume_id": rid, "quote": s["quote"], "verified": False}
        for s in facts["skills"]
    ] + [
        {"type": "project", "value": p["name"], "source": "resume", "resume_id": rid, "quote": p["quote"], "verified": False}
        for p in facts["projects"]
    ]
    for p in facts["projects"]:
        db.add(CandidateProject(
            profile_id=profile.id, user_id=str(uid), project_name=p["name"], ownership_role=p["ownership_role"],
            evidence_source="resume", tech_stack_json=json.dumps(p["tech_stack"]), summary=p["summary"], verified=False,
        ))

    profile.skills_json = json.dumps(sorted({s["value"] for s in facts["skills"]}))
    profile.verified_facts_json = json.dumps(new_facts)
    profile.verification_status = "imported" if resume else "empty"
    profile.profile_version = (profile.profile_version or 0) + 1
    profile.updated_at = datetime.utcnow()
    await db.commit()
    return {"status": "refreshed", "skills": len(facts["skills"]), "projects": len(facts["projects"]),
            "profile_version": profile.profile_version}


async def candidate_evidence_text(db: AsyncSession, user_id: str, limit: int = 6) -> str:
    """Compact, provenance-tagged project evidence for the prompt (evidence, not truth)."""
    rows = (await db.execute(
        select(CandidateProject).where(CandidateProject.user_id == str(user_id)).order_by(CandidateProject.verified.desc()).limit(limit)
    )).scalars().all()
    lines = []
    for r in rows:
        tag = "confirmed" if r.verified else f"from {r.evidence_source}, unconfirmed"
        stack = ", ".join(json.loads(r.tech_stack_json or "[]"))
        lines.append(f"- {r.project_name} (role: {r.ownership_role}; {tag}){f' [{stack}]' if stack else ''}: {r.summary[:240]}")
    return "\n".join(lines)
