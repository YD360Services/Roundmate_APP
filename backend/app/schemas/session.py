from pydantic import BaseModel, Field
from typing import Optional
import uuid
from datetime import datetime

class SessionCreate(BaseModel):
    session_name: Optional[str] = None
    company_name: str
    role_name: str
    job_description_id: Optional[uuid.UUID] = None
    # The JD text from the Start Session wizard; saved as a job_descriptions row linked to this session.
    job_description: Optional[str] = Field(None, max_length=50000)
    language: Optional[str] = "English"
    audio_source: Optional[str] = "browser_tab_audio"
    # True when a live session is starting now (web Launch, desktop start): its first token block is charged
    # here. False for records saved after the fact (finished mock interviews, history sync), which cost nothing.
    live: bool = False

class SessionUpdate(BaseModel):
    status: Optional[str] = None
    session_name: Optional[str] = None
    summary: Optional[str] = None
    duration_seconds: Optional[int] = None
    company_name: Optional[str] = None
    role_name: Optional[str] = None
    job_description_id: Optional[uuid.UUID] = None
    job_description: Optional[str] = Field(None, max_length=50000)


class SessionJDResponse(BaseModel):
    session_id: uuid.UUID
    job_description_id: Optional[uuid.UUID] = None
    description: Optional[str] = None


class SessionResponse(BaseModel):
    id: uuid.UUID
    user_id: Optional[uuid.UUID]
    session_name: str
    company_name: str
    role_name: str
    job_description_id: Optional[uuid.UUID]
    language: str
    audio_source: str
    status: str
    started_at: datetime
    ended_at: Optional[datetime]
    duration_seconds: int
    ai_usage: int = 0
    summary: Optional[str] = None
    created_at: datetime
    updated_at: datetime



    class Config:
        from_attributes = True
