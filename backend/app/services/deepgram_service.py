from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import quote
import random
import time
import re

from app.core.config import settings
from app.services.speaker_roles import majority_speaker

_LANG_CODE_RE = re.compile(r"^[a-z]{2,3}$")
_MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]{0,40}$")

# Raw PCM the proxy accepts besides the browser's containerized webm/opus (which Deepgram sniffs).
# The desktop app streams 16-bit little-endian mono PCM. Only these values reach the upstream URL.
RAW_PCM_ENCODINGS = {"linear16"}
RAW_PCM_SAMPLE_RATES = {8000, 16000, 24000, 44100, 48000}


def parse_raw_audio_format(encoding: Optional[str], sample_rate: Optional[str]) -> Optional[Dict[str, Any]]:
    """Validate the client's ?encoding=&sample_rate= query values.

    Returns {"encoding": "linear16", "sample_rate": 16000} for raw PCM, or None for
    containerized audio (no encoding given, or a value outside the allow-list).
    """
    enc = (encoding or "").strip().lower()
    if enc not in RAW_PCM_ENCODINGS:
        return None
    try:
        rate = int(str(sample_rate or "16000").strip())
    except (TypeError, ValueError):
        rate = 16000
    if rate not in RAW_PCM_SAMPLE_RATES:
        rate = 16000
    return {"encoding": enc, "sample_rate": rate}


@dataclass
class NormalizedTranscriptEvent:
    """Provider-neutral normalized ASR event (LLD v1.3 Item 19 & 21)."""
    provider: str
    raw_text: str
    confidence: float = 1.0
    is_final: bool = False
    speech_final: bool = False
    request_id: Optional[str] = None
    start_ms: Optional[float] = None
    duration_ms: Optional[float] = None
    is_gap: bool = False
    gap_reason: Optional[str] = None
    # Lower-ranked ASR hypotheses, best first (LLD #22). Empty unless the provider sent them.
    alternatives: List[str] = field(default_factory=list)
    # Provider voice number for this segment when diarization is on (majority of its words); issue #69.
    speaker_index: Optional[int] = None


class ASRReconnectManager:
    """
    LLD v1.3 Item 20: Bounded ASR reconnect backoff & discontinuity gap marker.
    Never invents missing words on disconnect; emits explicit gap markers.
    """

    def __init__(self, max_retries: int = 3, base_delay_s: float = 0.5, max_delay_s: float = 4.0):
        self.max_retries = max_retries
        self.base_delay_s = base_delay_s
        self.max_delay_s = max_delay_s
        self.attempts = 0
        self.last_disconnect_ts: Optional[float] = None

    def can_retry(self) -> bool:
        return self.attempts < self.max_retries

    def next_backoff_seconds(self) -> float:
        self.attempts += 1
        exp = min(self.max_delay_s, self.base_delay_s * (2 ** (self.attempts - 1)))
        jitter = random.uniform(0, 0.25 * exp)
        return round(exp + jitter, 3)

    def reset(self) -> None:
        self.attempts = 0
        self.last_disconnect_ts = None

    def record_disconnect(self) -> None:
        self.last_disconnect_ts = time.time()

    @staticmethod
    def create_gap_marker(provider: str, reason: str = "asr_disconnected") -> NormalizedTranscriptEvent:
        return NormalizedTranscriptEvent(
            provider=provider,
            raw_text="",
            confidence=0.0,
            is_final=True,
            speech_final=True,
            is_gap=True,
            gap_reason=reason,
        )


class DeepgramService:
    @staticmethod
    def get_websocket_url(language: str = "en", model: Optional[str] = None,
                          keyterms: Optional[List[str]] = None,
                          audio_format: Optional[Dict[str, Any]] = None, diarize: bool = False) -> str:
        """
        Deepgram streaming URL for the backend proxy (/ws/transcribe/...), used by the web app
        (webm/opus, no encoding params) and the desktop app (raw linear16 PCM via audio_format,
        a value from parse_raw_audio_format).
        """
        lang = (language or "en").strip().lower()
        if lang in ("multi", "auto"):
            lang_param = "multi"
        elif lang in ("en", "en-us", "english"):
            lang_param = "en"
        else:
            # The value comes from the client's query string: accept only a bare language code so it
            # can't smuggle extra Deepgram parameters (e.g. "en&callback=...") into the upstream URL.
            base = lang.split("-")[0]
            lang_param = base if _LANG_CODE_RE.match(base) else "en"

        model_param = model if (model and _MODEL_RE.match(model)) else "nova-3"

        keyterm_params = ""
        if keyterms and lang_param == "en" and model_param.startswith("nova-3"):
            keyterm_params = "".join(f"&keyterm={quote(t)}" for t in keyterms[:100])

        raw_params = ""
        if audio_format:
            raw_params = (
                f"&encoding={audio_format['encoding']}"
                f"&sample_rate={int(audio_format['sample_rate'])}"
                "&channels=1"
            )

        return (
            "wss://api.deepgram.com/v1/listen"
            f"?model={model_param}"
            f"&language={lang_param}"
            "&smart_format=true"
            "&interim_results=true"
            "&punctuate=true"
            "&endpointing=300"
            "&utterance_end_ms=1500"
            "&vad_events=true"
            f"{'&diarize=true' if diarize else ''}"
            f"{keyterm_params}"
            f"{raw_params}"
        )

    @staticmethod
    def get_auth_headers() -> dict:
        return {
            "Authorization": f"Token {settings.DEEPGRAM_API_KEY}"
        }

    @staticmethod
    def normalize_event(data: Dict[str, Any]) -> Optional[NormalizedTranscriptEvent]:
        """Normalizes a Deepgram JSON payload into a provider-neutral NormalizedTranscriptEvent."""
        if not isinstance(data, dict):
            return None

        channel_data = data.get("channel")
        if not isinstance(channel_data, dict):
            channels_list = data.get("channels")
            if isinstance(channels_list, list) and channels_list and isinstance(channels_list[0], dict):
                channel_data = channels_list[0]
            elif isinstance(channel_data, list) and channel_data and isinstance(channel_data[0], dict):
                channel_data = channel_data[0]
            else:
                return None

        alternatives = channel_data.get("alternatives", [])
        if not isinstance(alternatives, list) or not alternatives or not isinstance(alternatives[0], dict):
            return None

        alt = alternatives[0]
        transcript = str(alt.get("transcript", "")).strip()
        if not transcript:
            return None

        confidence = float(alt.get("confidence", 1.0))
        other_alts = [
            str(a.get("transcript", "")).strip() for a in alternatives[1:]
            if isinstance(a, dict) and str(a.get("transcript", "")).strip()
        ]
        metadata = data.get("metadata") or {}
        request_id = metadata.get("request_id") if isinstance(metadata, dict) else None
        start_s = data.get("start")
        dur_s = data.get("duration")
        raw_words = alt.get("words")
        words: List[Any] = raw_words if isinstance(raw_words, list) else []
        speaker_index = majority_speaker(
            int(w["speaker"]) for w in words
            if isinstance(w, dict) and isinstance(w.get("speaker"), (int, float)) and not isinstance(w.get("speaker"), bool)
        )

        return NormalizedTranscriptEvent(
            provider="deepgram",
            speaker_index=speaker_index,
            raw_text=transcript,
            confidence=confidence,
            is_final=bool(data.get("is_final")),
            speech_final=bool(data.get("speech_final")),
            request_id=request_id,
            start_ms=(float(start_s) * 1000.0) if start_s is not None else None,
            duration_ms=(float(dur_s) * 1000.0) if dur_s is not None else None,
            alternatives=other_alts[:4],
        )


def normalize_speechmatics_event(data: Dict[str, Any]) -> Optional[NormalizedTranscriptEvent]:
    """Speechmatics AddTranscript / AddPartialTranscript -> the same provider-neutral event (LLD #19),
    so the WS path never reads Speechmatics fields directly."""
    if not isinstance(data, dict):
        return None
    msg_type = data.get("message")
    if msg_type not in ("AddTranscript", "AddPartialTranscript"):
        return None
    raw_meta = data.get("metadata")
    meta: Dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    text = str(meta.get("transcript", "") or "").strip()
    raw_results = data.get("results")
    results: List[Any] = raw_results if isinstance(raw_results, list) else []
    confs: List[float] = []
    if not text and results:
        words = []
        for item in results:
            alts = item.get("alternatives") if isinstance(item, dict) else None
            if isinstance(alts, list) and alts and isinstance(alts[0], dict) and alts[0].get("content"):
                words.append(str(alts[0]["content"]))
                if alts[0].get("confidence") is not None:
                    confs.append(float(alts[0]["confidence"]))
        text = " ".join(words).strip()
    if not text:
        return None
    start_s = meta.get("start_time")
    end_s = meta.get("end_time")
    is_final = msg_type == "AddTranscript"
    sm_speakers: List[Optional[int]] = []
    for item in results:
        alts = item.get("alternatives") if isinstance(item, dict) else None
        spk = alts[0].get("speaker") if isinstance(alts, list) and alts and isinstance(alts[0], dict) else None
        # Speechmatics labels voices "S1", "S2", ... ("UU" = unknown)
        if isinstance(spk, str) and spk[:1] == "S" and spk[1:].isdigit():
            sm_speakers.append(int(spk[1:]) - 1)
    return NormalizedTranscriptEvent(
        provider="speechmatics",
        speaker_index=majority_speaker(sm_speakers),
        raw_text=text,
        confidence=(sum(confs) / len(confs)) if confs else 1.0,
        is_final=is_final,
        speech_final=is_final,  # AddTranscript is a complete finalized segment
        start_ms=(float(start_s) * 1000.0) if start_s is not None else None,
        duration_ms=((float(end_s) - float(start_s)) * 1000.0) if start_s is not None and end_s is not None else None,
    )
