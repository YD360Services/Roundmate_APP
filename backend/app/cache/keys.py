"""
Valkey key catalogue (LLD #46).

Every key the backend writes is built here, so the namespace stays consistent and reviewable:

    rm:session:{session_id}:<field>          per live session (ownership is checked before use)
    rm:session:{session_id}:question:{qid}:<field>
    rm:user:{user_id}:<field>                per account
    rm:tenant:{tenant_id}:<field>            per tenant (today a tenant is one user account)
    rm:cache:{tenant_id}:<kind>:<fingerprint> tenant-scoped derived caches
    rm:generation:{generation_id}:<field>
    rm:arq:*  rm:ws_ticket:*  rm:revoked_jti:*  rm:idem:*  global infrastructure

Keys never contain content or PII (ids, hashes and day stamps only). Every key has a TTL.
"""


def _s(session_id) -> str:
    return f"rm:session:{session_id}"


class K:
    # ── per session ──────────────────────────────────────────────────────────────────────────
    @staticmethod
    def session_state(session_id) -> str:
        return f"{_s(session_id)}:state"

    @staticmethod
    def session_local_state(session_id) -> str:
        return f"{_s(session_id)}:local_state"

    @staticmethod
    def transcript(session_id) -> str:
        return f"{_s(session_id)}:transcript"

    @staticmethod
    def prepared_prompt(session_id) -> str:
        return f"{_s(session_id)}:prepared_prompt"

    @staticmethod
    def prediction(session_id) -> str:
        return f"{_s(session_id)}:prediction"

    @staticmethod
    def conv_state(session_id) -> str:
        return f"{_s(session_id)}:conv_state"

    @staticmethod
    def recent_turns(session_id) -> str:
        return f"{_s(session_id)}:recent_turns"

    @staticmethod
    def context_summary(session_id) -> str:
        return f"{_s(session_id)}:context_summary"

    @staticmethod
    def drain_checkpoint(session_id) -> str:
        return f"rm:drain_checkpoint:{session_id}"

    @staticmethod
    def metered_seconds(session_id) -> str:
        return f"{_s(session_id)}:metered_s"

    @staticmethod
    def fence_epoch(session_id) -> str:
        return f"{_s(session_id)}:fence_epoch"

    @staticmethod
    def fence_owner(session_id) -> str:
        return f"{_s(session_id)}:fence_owner"

    @staticmethod
    def session_seq(session_id) -> str:
        return f"{_s(session_id)}:seq"

    @staticmethod
    def lifecycle(session_id) -> str:
        return f"{_s(session_id)}:lifecycle"

    # ── per account / tenant ─────────────────────────────────────────────────────────────────
    @staticmethod
    def active_login(user_id) -> str:
        return f"rm:user:{user_id}:active_login"

    @staticmethod
    def active_device(user_id) -> str:
        return f"rm:user:{user_id}:active_device"

    @staticmethod
    def ws_count(user_id) -> str:
        return f"rm:user:{user_id}:ws_count"

    @staticmethod
    def rate_limit(tenant_id, bucket: str, window_index: int) -> str:
        return f"rm:tenant:{tenant_id}:rate_limit:{bucket}:{window_index}"

    @staticmethod
    def corpus_version(tenant_id) -> str:
        """Bumped whenever this tenant's retrievable chunks change ("public" for shared chunks)."""
        return f"rm:tenant:{tenant_id}:corpus_version"

    @staticmethod
    def corpus_epoch() -> str:
        """Global epoch: bumped by deletions that can't name a tenant, invalidating every evidence cache."""
        return "rm:cache:corpus_epoch"

    @staticmethod
    def evidence(tenant_id, fingerprint: str) -> str:
        return f"rm:cache:{tenant_id}:evidence:{fingerprint}"

    @staticmethod
    def resume_text(resume_id) -> str:
        return f"rm:resume:{resume_id}:text"

    # ── legacy names (read/deleted during the rename so old entries don't linger) ─────────────
    @staticmethod
    def legacy_session_keys(session_id) -> list:
        sid = str(session_id)
        return [f"session:{sid}", f"transcript:{sid}", f"prepared_prompt:{sid}", f"predictive:{sid}"]

    @staticmethod
    def legacy_user_keys(user_id) -> list:
        return [f"active_login:{user_id}", f"active_login_device:{user_id}"]


def session_keys(session_id) -> list:
    """Every key holding per-session state (used by deletion and retention)."""
    return [
        K.session_state(session_id), K.session_local_state(session_id), K.transcript(session_id),
        K.prepared_prompt(session_id), K.prediction(session_id), K.conv_state(session_id),
        K.recent_turns(session_id), K.context_summary(session_id), K.drain_checkpoint(session_id),
        K.metered_seconds(session_id), K.fence_epoch(session_id), K.fence_owner(session_id),
        K.lifecycle(session_id), K.session_seq(session_id),
        f"rm:manifest:{session_id}",
    ] + K.legacy_session_keys(session_id)
