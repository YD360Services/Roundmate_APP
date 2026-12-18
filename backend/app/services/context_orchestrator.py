import re
import json
import uuid
import logging
from typing import List, Dict, Any, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.db.models import JobDescription, Resume, KnowledgeDocument, QuestionAnswer
from app.db.repositories import ResumeRepository, JDRepository, KnowledgeRepository, QARepository
from app.cache.redis import redis_cache
from app.services.practice_memory import load_practice_answers, practice_context

# Older web builds sent the candidate's practice answers inline in knowledge_content under this marker.
CLIENT_PRACTICE_MARKER = "[CANDIDATE MOCK PRACTICE ANSWERS]:"
# The web app's answer-language instruction (config/languages.ts getLanguagePromptDirective), one line.
CLIENT_LANGUAGE_MARKER = "[CRITICAL MULTILINGUAL INSTRUCTION]:"
_CLIENT_LANGUAGE_DIRECTIVE = re.compile(re.escape(CLIENT_LANGUAGE_MARKER) + r"[^\n]*")
# A "doc_id:<ids>" / "prompt_id:<ids>" entry of knowledge_content (UUIDs, possibly comma-joined).
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_ID_ENTRY = re.compile(rf"(?:doc_id|prompt_id)\s*:\s*({_UUID}(?:\s*,\s*{_UUID})*)")
_ANY_ID_ENTRY = re.compile(r"(?:doc_id|prompt_id)\s*:\s*[^|\s]*")   # non-UUID (local-only) ids, stripped from text


def knowledge_selection(knowledge_content: Optional[str]) -> List[str]:
    """The doc/prompt ids a request selected, sorted and lower-cased (order and spelling don't matter)."""
    ids: set = set()
    for m in _ID_ENTRY.finditer(knowledge_content or ""):
        ids.update(v.strip().lower() for v in m.group(1).split(",") if v.strip())
    return sorted(ids)


# A pre-warmed packet is reused only if its partial question covers most of the final question's words and
# almost all of its own words appear in it (the interviewer finished the same question).
PREWARM_PARTIAL_IN_QUESTION = 0.8
PREWARM_QUESTION_COVERED = 0.6


def prewarm_packet_matches(packet: Dict[str, Any], question: str, knowledge_content: Optional[str]) -> bool:
    """Whether a pre-warmed context packet was built for this question and this doc/prompt selection."""
    from app.services.candidate_memory import tokenize_for_search
    built_for = packet.get("for_question")
    if not isinstance(built_for, str) or packet.get("selection") != knowledge_selection(knowledge_content):
        return False
    p, q = set(tokenize_for_search(built_for)), set(tokenize_for_search(question or ""))
    if not p or not q:
        return False
    shared = len(p & q)
    return shared / len(p) >= PREWARM_PARTIAL_IN_QUESTION and shared / len(q) >= PREWARM_QUESTION_COVERED

logger = logging.getLogger("roundmate.context_orchestrator")

# Per-user pointers to the active resume / JD, so a live question doesn't query Postgres for them each time.
# Cleared by invalidate_user_context() whenever a resume or JD is uploaded, activated or deleted.
ACTIVE_POINTER_TTL_S = 600


def _active_resume_key(user_id) -> str:
    return f"ctx:active_resume:{user_id}"


def _active_jd_key(user_id) -> str:
    return f"jd:active:{user_id}"


async def invalidate_user_context(user_id, jd_id=None) -> None:
    """Forget the cached active resume/JD for this user (and one JD's text). Never raises."""
    keys = [_active_resume_key(user_id), _active_jd_key(user_id)]
    if jd_id:
        keys.append(f"jd:{jd_id}")
    for k in keys:
        try:
            await redis_cache.delete_cached_item(k)
        except Exception as exc:
            logger.debug(f"[context] cache invalidation skipped ({type(exc).__name__})")

def rank_and_truncate_text(text: str, keywords: List[str], max_items: int) -> List[str]:
    if not text or text == "None loaded.":
        return []
    # Split by newlines, bullet symbols, or standalone dashes (not inside words)
    text_clean = re.sub(r'^\s*[\-\*•]\s*', '\n', text, flags=re.MULTILINE)
    text_clean = re.sub(r'\s*[\*•]\s*', '\n', text_clean)
    text_clean = re.sub(r'\s+-\s+', '\n', text_clean)
    raw_lines = text_clean.split('\n')
    lines = []
    for line in raw_lines:
        line_stripped = line.strip()
        if len(line_stripped) > 10:
            lines.append(line_stripped)
            
    if not lines:
        return []
        
    scored_lines = []
    kws_lower = [kw.lower() for kw in keywords]
    for line in lines:
        score = 0
        line_lower = line.lower()
        for kw in kws_lower:
            # Overlap scoring
            if kw in line_lower:
                score += 2
            # Check single word matches inside line
            words = line_lower.split()
            if any(w == kw for w in words):
                score += 1
        scored_lines.append((score, line))
        
    # Stable sort by overlap score descending
    scored_lines.sort(key=lambda x: x[0], reverse=True)
    return [item[1] for item in scored_lines[:max_items]]

class ContextOrchestrator:
    def __init__(self):
        pass

    async def get_session_active_resume(self, user_id: Optional[uuid.UUID], resume_content: Optional[str], resume_repo: ResumeRepository) -> str:
        # A short value is a resume id. It loads only if that resume belongs to user_id: the cache entry
        # carries no owner, so ownership is checked on the row (a primary-key lookup) before anything is used.
        if resume_content and len(resume_content) < 100:
            try:
                res_uuid = uuid.UUID(resume_content)
            except ValueError:
                res_uuid = None
            if res_uuid is not None and user_id is not None:
                try:
                    db_resume = await resume_repo.db.get(Resume, res_uuid)
                except Exception:
                    db_resume = None
                if db_resume is not None and db_resume.user_id == user_id:
                    cached_resume = await redis_cache.get_resume(str(res_uuid))
                    if cached_resume:
                        return cached_resume
                    await redis_cache.set_resume(str(res_uuid), db_resume.parsed_content)
                    return db_resume.parsed_content
                if db_resume is not None:
                    logger.warning("Resume id in request is not owned by the session's user; ignored")
        elif resume_content:
            return resume_content

        # Standard fetch active resume: the cached pointer first, so the live path skips the query.
        if user_id:
            try:
                active_id = await redis_cache.get_cached_item(_active_resume_key(user_id))
            except Exception:
                active_id = None
            if active_id:
                cached_resume = await redis_cache.get_resume(str(active_id))
                if cached_resume:
                    return cached_resume
            active_resume = await resume_repo.get_active(user_id)
            if active_resume:
                try:
                    await redis_cache.set_cached_item(_active_resume_key(user_id), str(active_resume.id),
                                                      ACTIVE_POINTER_TTL_S)
                except Exception:
                    pass
            if active_resume:
                cached_resume = await redis_cache.get_resume(str(active_resume.id))
                if cached_resume:
                    return cached_resume
                await redis_cache.set_resume(str(active_resume.id), active_resume.parsed_content)
                return active_resume.parsed_content
        return ""

    async def get_session_active_jd(self, user_id: Optional[uuid.UUID], session_jd_id: Optional[uuid.UUID], jd_repo: JDRepository) -> str:
        if session_jd_id:
            cache_key = f"jd:{session_jd_id}"
            cached_jd = await redis_cache.get_cached_item(cache_key)
            if cached_jd:
                return cached_jd
            db_jd = await jd_repo.db.get(JobDescription, session_jd_id)
            if db_jd:
                await redis_cache.set_cached_item(cache_key, db_jd.description)
                return db_jd.description
        if user_id:
            cache_key = _active_jd_key(user_id)
            cached_jd = await redis_cache.get_cached_item(cache_key)
            if cached_jd:
                return cached_jd
            active_jd = await jd_repo.get_active(user_id)
            if active_jd:
                await redis_cache.set_cached_item(cache_key, active_jd.description, ACTIVE_POINTER_TTL_S)
                return active_jd.description
        return ""

    async def _load_knowledge_doc(self, doc_id: str, knowledge_repo, user_id: Optional[uuid.UUID]) -> Optional[Dict[str, str]]:
        """A knowledge doc or custom prompt by id, only if it belongs to user_id (ACL before the prompt, LLD §8).
        The cache is used only when the entry records the same owner; older owner-less entries are re-read
        from the database, so a cached copy can never hand one user's document to another."""
        if user_id is None:
            return None
        try:
            doc_uuid = uuid.UUID(doc_id)
        except ValueError:
            return None
        cache_key = f"knowledge:{doc_uuid}"
        try:
            cached_doc = await redis_cache.get_cached_item(cache_key)
            if cached_doc:
                try:
                    data = json.loads(cached_doc)
                except Exception:
                    data = None
                if isinstance(data, dict) and data.get("owner_id") == str(user_id):
                    return {
                        "name": data.get("name", "Document"),
                        "type": data.get("type", "document"),
                        "content": data.get("content", ""),
                    }
            db_doc = await knowledge_repo.db.get(KnowledgeDocument, doc_uuid)
            if not db_doc:
                return None
            if db_doc.user_id != user_id:
                logger.warning("Knowledge doc id in request is not owned by the session's user; ignored")
                return None
            doc = {"name": db_doc.document_name, "type": db_doc.document_type, "content": db_doc.content}
            await redis_cache.set_cached_item(cache_key, json.dumps({**doc, "owner_id": str(user_id)}))
            return doc
        except Exception as e:
            logger.warning(f"Error fetching knowledge doc {doc_id}: {e}")
            return None

    async def get_custom_prompts(self, knowledge_content: Optional[str], db: AsyncSession,
                                 user_id: Optional[uuid.UUID] = None) -> List[Dict[str, str]]:
        """Only the custom prompts the user explicitly selected (document_type == "prompt") that user_id owns."""
        if not knowledge_content or ("doc_id:" not in knowledge_content and "prompt_id:" not in knowledge_content):
            return []
        docs = await self.get_session_knowledge_docs(user_id, knowledge_content, JDRepository(db))
        return [{"name": d["name"], "content": d["content"]} for d in docs if d.get("type") == "prompt" and d.get("content")]

    async def get_session_knowledge_docs(self, user_id: Optional[uuid.UUID], knowledge_content: Optional[str], knowledge_repo: JDRepository) -> List[Dict[str, str]]:
        docs = []
        # Older web builds append the candidate's practice answers last, under CLIENT_PRACTICE_MARKER. Drop that
        # tail: practice answers now come from the server for the authenticated user (prepare_context), and
        # client-held ones could belong to another account on the same browser.
        if knowledge_content and CLIENT_PRACTICE_MARKER in knowledge_content:
            knowledge_content = knowledge_content.split(CLIENT_PRACTICE_MARKER, 1)[0].strip() or None
        # The web app also appends its answer-language instruction here. The language now reaches the system prompt
        # from the request/session (prompt_builder.answer_language), so it is not reference-document text.
        if knowledge_content and CLIENT_LANGUAGE_MARKER in knowledge_content:
            knowledge_content = _CLIENT_LANGUAGE_DIRECTIVE.sub("", knowledge_content).strip() or None
        # If IDs format was sent: "doc_id:<id>|prompt_id:<id>|..." — the prefix is informational only,
        # the stored document_type decides whether a doc is a prompt. Older desktop builds join several
        # ids with commas inside one entry ("prompt_id:a,b|"), so split on commas too.
        if knowledge_content and ("doc_id:" in knowledge_content or "prompt_id:" in knowledge_content):
            # Only "doc_id:<uuid>[,<uuid>...]" / "prompt_id:..." entries are ids, wherever they sit: the web app
            # writes each id straight after that document's inline text ("...text\n\ndoc_id:<id>|"). The old
            # split on "|"/":"/"," read the text as ids, so neither the id nor the text survived.
            ids: List[str] = []
            for m in _ID_ENTRY.finditer(knowledge_content):
                ids.extend(v.strip() for v in m.group(1).split(",") if v.strip())
            for val in dict.fromkeys(ids):  # de-duplicate, keep selection order
                doc = await self._load_knowledge_doc(val, knowledge_repo, user_id)
                if doc:
                    docs.append(doc)
            # Inline text is a copy of the selected docs; use it only when no id resolved to a stored doc.
            inline_text = _ANY_ID_ENTRY.sub("", _ID_ENTRY.sub("", knowledge_content)).replace("|", "\n").strip()
            if not docs and inline_text:
                docs.append({"name": "Reference Document", "type": "document", "content": inline_text})
        elif knowledge_content:
            docs.append({"name": "Reference Document", "type": "document", "content": knowledge_content})
        elif user_id:
            # Nothing selected: fall back to the user's reference documents. Custom prompts are NOT
            # applied implicitly — they override answer style, so only explicitly selected ones count.
            try:
                stmt = (
                    select(KnowledgeDocument)
                    .where(KnowledgeDocument.user_id == user_id, KnowledgeDocument.document_type != "prompt")
                    .order_by(KnowledgeDocument.uploaded_at.desc())
                )
                res = await knowledge_repo.db.execute(stmt)
                db_docs = res.scalars().all()
                for kdoc in db_docs:
                    docs.append({
                        "name": kdoc.document_name,
                        "type": kdoc.document_type,
                        "content": kdoc.content
                    })
            except Exception as e:
                logger.error(f"Failed to load DB docs in orchestrator: {e}")
        return docs

    async def get_previous_qas(self, session_id: Optional[uuid.UUID], qa_repo: QARepository) -> List[Dict[str, str]]:
        if not session_id:
            return []
        try:
            cached_session = await redis_cache.get_session_state(str(session_id))
            if cached_session and "previous_context" in cached_session:
                prev_ctx = cached_session["previous_context"]
                if prev_ctx and prev_ctx != "None." and prev_ctx != "None":
                    qas = []
                    parts = prev_ctx.split("Q: ")
                    for part in parts:
                        if not part.strip():
                            continue
                        q_a = part.split("\nA: ", 1)
                        if len(q_a) == 2:
                            qas.append({
                                "question": q_a[0].strip(),
                                "answer": q_a[1].strip()
                            })
                    if qas:
                        return qas[-2:]
            
            db_qas = await qa_repo.list_by_session(session_id)
            qas = [{"question": qa.question, "answer": qa.answer} for qa in db_qas[-2:]]
            if qas:
                if not cached_session:
                    cached_session = {}
                cached_session["previous_context"] = "\n".join([f"Q: {qa['question']}\nA: {qa['answer']}" for qa in qas])
                await redis_cache.set_session_state(str(session_id), cached_session)
            return qas
        except Exception as e:
            logger.error(f"Error fetching previous QAs in orchestrator: {e}")
            return []

    async def prepare_context(
        self, 
        session_id: Optional[uuid.UUID],
        user_id: Optional[uuid.UUID],
        db: AsyncSession,
        keywords: List[str],
        technologies: List[str],
        resume_content: Optional[str] = None,
        knowledge_content: Optional[str] = None,
        session_jd_id: Optional[uuid.UUID] = None
    ) -> Dict[str, Any]:
        import asyncio

        resume_repo = ResumeRepository(db)
        jd_repo = JDRepository(db)
        knowledge_repo = JDRepository(db)  # Use repo as generic database runner
        qa_repo = QARepository(db)

        # --- PARALLEL fetch all context sources simultaneously ---
        resume_text, jd_text, knowledge_docs, previous_qas = await asyncio.gather(
            self.get_session_active_resume(user_id, resume_content, resume_repo),
            self.get_session_active_jd(user_id, session_jd_id, jd_repo),
            self.get_session_knowledge_docs(user_id, knowledge_content, knowledge_repo),
            self.get_previous_qas(session_id, qa_repo),
        )
        search_terms = keywords + technologies

        # 1. Optimize Resume Context
        is_coding = False
        coding_triggers = [
            "code", "coding", "function", "algorithm", "implement", "write a", "leetcode", "leet code",
            "binary tree", "linked list", "complexity", "array", "matrix", "string", "two sum", "most water"
        ]
        if any(t in [kw.lower() for kw in search_terms] for t in coding_triggers):
            is_coding = True

        optimized_resume = "Skipped for coding question."
        if not is_coding:
            # resume_text is already owner-checked and cached (get_session_active_resume); reuse it instead of
            # loading the row again. (The old second load fetched a request-supplied id without an owner check.)
            raw_resume = resume_text or ""
            resume_obj = None
            if not raw_resume and user_id:
                resume_obj = await resume_repo.get_active(user_id)

            # Use the candidate's real resume text. The AI-generated summaries are only a fallback:
            # feeding the model AI-written text about the candidate makes answers sound AI-written.
            if raw_resume:
                pass
            elif resume_obj and resume_obj.parsed_content:
                raw_resume = resume_obj.parsed_content
            elif resume_obj:
                parts = []
                if resume_obj.professional_summary:
                    parts.append(f"Professional Summary:\n{resume_obj.professional_summary}")
                if resume_obj.strengths:
                    parts.append(f"Core Strengths:\n{resume_obj.strengths}")
                if resume_obj.project_summary:
                    parts.append(f"Key Projects:\n{resume_obj.project_summary}")
                if parts:
                    optimized_resume = "\n\n".join(parts)
            elif resume_content:
                raw_resume = resume_content

            if raw_resume:
                # Compact token limit: top 12 most relevant resume lines
                ranked = rank_and_truncate_text(raw_resume, search_terms, max_items=12)
                if ranked:
                    optimized_resume = "\n".join(ranked)
                else:
                    optimized_resume = raw_resume[:1200]

        # 2. Optimize Job Description Context (compact limit: top 6 requirements)
        optimized_jd = "None loaded."
        if jd_text and jd_text != "None loaded.":
            ranked_jd = rank_and_truncate_text(jd_text, search_terms, max_items=6)
            if ranked_jd:
                optimized_jd = "\n".join(ranked_jd)
            else:
                optimized_jd = jd_text[:800]

        # 3. Optimize Candidate Memories & Reference Documents
        prompts = [d for d in knowledge_docs if d["type"] == "prompt"]
        documents = [d for d in knowledge_docs if d["type"] != "prompt"]

        knowledge_list = []

        # Dual-Loop: the candidate's own mock-interview answers, read server-side for the authenticated owner
        # only (never from the request), so web, desktop and pre-warmed context all get the same practice answers.
        if user_id is not None:
            practice = practice_context(
                await load_practice_answers(db, user_id),
                query=" ".join(search_terms),
                search_terms=search_terms,
            )
            if practice:
                knowledge_list.append(practice)

        # Reference documents only. A practice block sent by an older client is ignored: practice answers come
        # from the server above, and client-held ones could belong to another account on the same browser.
        ref_docs = [d for d in documents if CLIENT_PRACTICE_MARKER not in d.get("content", "")]
        doc_chunks = []
        for doc in ref_docs:
            chunks = re.split(r'[\n\r\t]+', doc["content"])
            for ch in chunks:
                ch_stripped = ch.strip()
                if len(ch_stripped) > 20:
                    doc_chunks.append((doc["name"], doc["type"], ch_stripped))

        if doc_chunks:
            scored_chunks = []
            for doc_name, doc_type, ch in doc_chunks:
                score = 0
                ch_lower = ch.lower()
                for term in search_terms:
                    if term.lower() in ch_lower:
                        score += 2
                scored_chunks.append((score, doc_name, doc_type, ch))

            scored_chunks.sort(key=lambda x: x[0], reverse=True)
            top_chunks = scored_chunks[:2]
            for score, name, doc_type, chunk in top_chunks:
                knowledge_list.append(f"Reference Document [{name}]: {chunk}")

        # Custom prompts are NOT mixed into reference material: they are returned separately
        # and placed in the system prompt by prompt_builder.build_system_prompt().

        # 4. Hybrid Session Context (Recent 2 verbatim turns + Rolling Summary of earlier turns)
        previous_str = "None."
        if previous_qas:
            followup_triggers = ["why", "how", "what was", "biggest challenge", "tradeoff", "elaborate", "scale", "edge case", "disagree"]
            is_followup = any(t in " ".join(search_terms).lower() for t in followup_triggers)
            last_qa = previous_qas[-1]

            # Verbatim recent turns (up to 2)
            recent_turns = previous_qas[-2:]
            recent_str = "\n".join([f"Q: {qa['question']}\nA: {qa['answer'][:220]}..." for qa in recent_turns])

            # Earlier turns (>2) condensed into an incremental rolling summary to preserve older context
            earlier_turns = previous_qas[:-2]
            summary_str = ""
            if earlier_turns:
                earlier_topics = [f"- Earlier Topic: '{q['question'][:70]}' (Candidate key point: {q['answer'][:80]}...)" for q in earlier_turns]
                summary_str = "[Rolling Summary of Earlier Interview Turns]:\n" + "\n".join(earlier_topics) + "\n\n"

            if is_followup and last_qa:
                previous_str = (
                    f"{summary_str}[Follow-Up Note: Interviewer is following up on previous topic]\n"
                    f"Previous Question: {last_qa['question']}\n"
                    f"Candidate's Previous Point: {last_qa['answer'][:250]}..."
                )
            else:
                previous_str = f"{summary_str}{recent_str}"

        # 5. Reasoning Focus logic
        reasoning_focus = "General technical review and validation."
        if any(t in ["Redis", "Kafka", "PostgreSQL"] for t in technologies):
            reasoning_focus = "Focus on cache strategy, data consistency, message durability, and system scaling."
        elif any(t in ["Snowflake", "Databricks", "Fabric", "ADF"] for t in technologies):
            reasoning_focus = "Focus on cloud data architecture, pipeline dependency routing, micro-partitioning, and lazy evaluation constraints."

        return {
            "resume_context": optimized_resume if optimized_resume else "None loaded.",
            "knowledge_context": "\n\n".join(knowledge_list) if knowledge_list else "None loaded.",
            "jd_context": optimized_jd if optimized_jd else "None loaded.",
            "previous_context": previous_str,
            "reasoning_focus": reasoning_focus,
            "custom_prompts": [{"name": p["name"], "content": p["content"]} for p in prompts if p.get("content")],
        }

    def classify_answerability_mode(
        self,
        question: str,
        candidate_projects_text: str = ""
    ) -> Dict[str, Any]:
        """
        LLD v1.3 3-Tier Answerability & Truthfulness Guard:
        Distinguishes between:
        1. practical_experience: First-person claim allowed only if verified evidence exists.
        2. applied_reasoning: Hypothetical ("How would you...") answered via architectural reasoning.
        3. technical_knowledge: Conceptual explanation without fabricating personal claims.
        """
        q_lower = question.lower()
        experience_triggers = ["have you", "tell me about a time", "your project", "did you implement", "in your experience", "have you built"]
        hypothetical_triggers = ["how would you", "suppose you", "if you had to", "design a", "how could we"]

        if any(t in q_lower for t in hypothetical_triggers):
            return {
                "mode": "applied_reasoning",
                "allow_first_person_claims": False,
                "guidance": "Answer with structured architectural reasoning and trade-offs. Do not fabricate past experience."
            }

        if any(t in q_lower for t in experience_triggers):
            # Verify that at least one domain/technical keyword from the question appears in candidate evidence
            stopwords = {
                "have", "you", "tell", "about", "time", "your", "project", "did", "implement",
                "experience", "built", "with", "that", "this", "what", "when", "where", "how",
                "the", "and", "for", "from", "into", "using", "work", "worked", "ever", "any",
            }
            q_terms = [
                w.strip("?.,!:;'\"()")
                for w in q_lower.split()
                if len(w.strip("?.,!:;'\"()")) >= 3 and w.strip("?.,!:;'\"()") not in stopwords
            ]
            cand_lower = (candidate_projects_text or "").lower()
            has_evidence = bool(
                cand_lower.strip()
                and len(cand_lower.strip()) > 20
                and (not q_terms or any(term in cand_lower for term in q_terms))
            )
            if has_evidence:
                return {
                    "mode": "practical_experience",
                    "allow_first_person_claims": True,
                    "guidance": "Ground answer strictly in verified candidate project facts; never invent metrics."
                }
            return {
                "mode": "technical_knowledge",
                "allow_first_person_claims": False,
                "guidance": "No direct project evidence found. Provide sound technical explanation without claiming personal implementation."
            }

        return {
            "mode": "technical_knowledge",
            "allow_first_person_claims": False,
            "guidance": "Provide concise, accurate conceptual explanation."
        }

    def resolve_pronoun_reference(
        self,
        question: str,
        active_entities: List[str],
        previous_question: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Resolves follow-up pronouns ('it', 'its', 'that', 'this') against active topic entities.
        Preserves ambiguity if confidence is low rather than silently binding incorrectly.
        """
        q_lower = question.lower()
        pronouns = [" it ", " its ", " that ", " this ", " they ", " them "]
        padded = f" {q_lower} "
        has_pronoun = any(p in padded for p in pronouns) or q_lower.endswith((" it?", " it", " that?", " that"))

        if not has_pronoun:
            return {"resolved": False, "resolved_question": question, "bound_entity": None,
                    "confidence": 1.0, "evidence": "no_pronoun"}

        if active_entities:
            primary_entity = active_entities[0]
            # Lower confidence when several entities are active: the binding is a guess between them.
            confidence = 0.85 if len(active_entities) == 1 else 0.6
            return {
                "resolved": True,
                "resolved_question": f"{question} [Context: referring to {primary_entity}]",
                "bound_entity": primary_entity,
                "confidence": confidence,
                "evidence": f"most_recent_active_entity_of_{len(active_entities)}",
            }

        return {"resolved": False, "resolved_question": question, "bound_entity": None,
                "confidence": 0.3, "evidence": "no_active_entities_ambiguous"}

    # ── Follow-ups: link to the previous question, keep every question asked (so "it" is never guessed) ──
    _FOLLOWUP_WORDS = {"it", "its", "that", "this", "they", "them", "those", "these"}
    _FOLLOWUP_STARTS = ("why", "how so", "and ", "what about", "so how", "so what", "then how", "then what",
                        "can you elaborate", "elaborate", "go deeper", "tell me more", "explain more", "what else",
                        "anything else", "for example", "such as", "like what")
    _FOLLOWUP_PHRASES = ("give an example", "give me an example", "an example of", "real world", "real time example",
                         "in practice", "use case", "how do you use", "how would you use", "where do you use",
                         "where would you use", "when would you use", "when do you use", "how did you use",
                         "more about", "more detail", "in your project", "in your last project")
    _BARE_FOLLOWUPS = {"how", "why", "example", "examples", "really", "meaning", "means", "and", "so", "then"}
    MAX_QUESTIONS_KEPT = 40
    MAX_QUESTION_CHARS = 160

    @staticmethod
    def _words(text: Optional[str]) -> List[str]:
        return re.findall(r"[a-z0-9']+", (text or "").lower())

    def is_followup(self, question: str) -> bool:
        """Rules only (no LLM): a pronoun, a follow-up phrase, or a bare "how?" / "why?" / "example?"."""
        words = self._words(question)
        if not words:
            return False
        if any(w in self._FOLLOWUP_WORDS for w in words):
            return True
        joined = " ".join(words)
        if joined.startswith(self._FOLLOWUP_STARTS) or any(p in joined for p in self._FOLLOWUP_PHRASES):
            return True
        return len(words) <= 2 and words[0] in self._BARE_FOLLOWUPS

    def link_followup(self, question: str, asked: List[str], active_entities: Optional[List[str]] = None
                      ) -> Dict[str, Any]:
        """Tie a follow-up to the previous question asked in this session, not to a guessed keyword: in an
        interview "it" nearly always means what was just discussed. The hint is soft ("possibly"), so a new
        question that happens to contain "it" still reads as itself. With no earlier question yet, falls back to
        the active-entity rule. Returns the resolution plus `search_query` for retrieval."""
        norm = " ".join(self._words(question))
        previous = next((q for q in reversed(asked or []) if " ".join(self._words(q)) != norm), None)
        if not asked:
            res = self.resolve_pronoun_reference(question, active_entities=active_entities or [])
            res["search_query"] = question
            return res
        if previous is None or not self.is_followup(question):
            return {"resolved": False, "resolved_question": question, "bound_entity": None, "confidence": 1.0,
                    "evidence": "not_a_followup" if previous else "no_previous_question", "search_query": question}
        return {
            "resolved": True,
            "resolved_question": (f'{question}\n[Possibly a follow-up to the previous question: "{previous}". '
                                  f'If so, "it", "that" and "this" refer to that topic.]'),
            "bound_entity": None,
            "confidence": 0.7,
            "evidence": "previous_question",
            "search_query": f"{previous} {question}",
        }

    async def record_question(self, session_id: Optional[str], question: Optional[str]) -> None:
        """Append a question that got a final answer to this session's list (consecutive repeats kept once)."""
        q = re.sub(r"\s+", " ", (question or "").strip())[: self.MAX_QUESTION_CHARS]
        if not session_id or not q:
            return
        key = f"rm:session:{session_id}:questions"
        try:
            raw = await redis_cache.get_cached_item(key)
            asked: List[str] = json.loads(raw) if raw else []
            if not asked or self._words(asked[-1]) != self._words(q):
                asked.append(q)
            await redis_cache.set_cached_item(key, json.dumps(asked[-self.MAX_QUESTIONS_KEPT:]), expire_seconds=14400)
        except Exception as exc:
            logger.debug(f"[Context] question list update skipped ({type(exc).__name__})")

    async def get_questions(self, session_id: Optional[str]) -> List[str]:
        if not session_id:
            return []
        try:
            raw = await redis_cache.get_cached_item(f"rm:session:{session_id}:questions")
            asked = json.loads(raw) if raw else []
            return [str(q) for q in asked if q] if isinstance(asked, list) else []
        except Exception:
            return []

    @staticmethod
    def format_questions(asked: List[str]) -> str:
        return "\n".join(f"{i}. {q}" for i, q in enumerate(asked, 1))

    async def update_conversation_state(
        self,
        session_id: str,
        active_topic: str,
        entities: List[str],
        turn_range: str = "1-1",
        summary_text: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        LLD v1.3 Item 28: Tracks structured active topic, entities/aliases,
        turn range, and versioned rolling summary in Valkey/cache.
        """
        key = f"rm:session:{session_id}:conv_state"
        raw = await redis_cache.get_cached_item(key)
        prev: Dict[str, Any] = json.loads(raw) if raw else {"summary_version": 0, "entities": []}
        merged_entities = list(dict.fromkeys(entities + prev.get("entities", [])))[:15]
        state = {
            "active_topic": active_topic,
            "entities": merged_entities,
            "turn_range": turn_range,
            "summary_version": prev.get("summary_version", 0) + 1,
            "rolling_summary": summary_text if summary_text is not None else prev.get("rolling_summary", ""),
        }
        await redis_cache.set_cached_item(key, json.dumps(state), expire_seconds=14400)
        return state

    async def get_conversation_state(self, session_id: str) -> Dict[str, Any]:
        key = f"rm:session:{session_id}:conv_state"
        raw = await redis_cache.get_cached_item(key)
        return json.loads(raw) if raw else {"active_topic": "", "entities": [], "summary_version": 0, "rolling_summary": ""}

context_orchestrator = ContextOrchestrator()


