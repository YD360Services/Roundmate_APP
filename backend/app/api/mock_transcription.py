"""Mock-interview mic transcription over Speechmatics.

The mock interview page practises answers locally (its session is not a backend session), so it can't use the
live copilot socket (/ws/audio/{session_id}: ownership checks, interview pipeline, predictions, persistence).
This socket is transcription only:

  POST /api/v1/mock-interview/asr-ticket   (Bearer)  -> {"ticket", "expires_in", "max_seconds"}
  WS   /ws/mock/transcribe?ticket=...&language=en&encoding=linear16&sample_rate=16000&framing=rm1

Client -> server: binary rm1 PCM frames (same framing as the live path), optional {"event": "heartbeat.ping"}.
Server -> client: {"type": "transcript", "event": "transcript.partial|final", "text", "is_final"}, status
events, and errors with WS_REJECTED / ASR_UNAVAILABLE codes.

Nothing is stored: no transcript rows, no Valkey transcript, no answers. Limits: single-use 60 s ticket, the
allowed Origins, one live mock socket per user, MOCK_ASR_MAX_SECONDS per connection. The candidate's own voice
only (mic); the Speechmatics key never leaves the server.
"""
import asyncio
import json
import logging
import time
from typing import Any, Dict

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect

from app.cache.redis import ValkeySessionCoordinator, redis_cache
from app.core.config import settings
from app.core.deps import get_current_user
from app.core.traffic_limits import SocketGuard
from app.services.audio_validator import AudioFrameValidator
from app.services.deepgram_service import normalize_speechmatics_event, parse_raw_audio_format

logger = logging.getLogger("roundmate.mock_asr")
router = APIRouter()

MOCK_TICKET_SCOPE = "mock-asr"   # stored as the ticket's session_id so a live ticket can't open this socket
TICKET_TTL_S = 60


def _metric(name: str, amount: int = 1) -> None:
    try:
        from app.core.telemetry import metrics_registry
        metrics_registry.incr(name, amount)
    except Exception:
        pass


def mock_asr_available() -> bool:
    return bool((settings.SPEECHMATICS_API_KEY or "").strip())


@router.post("/api/v1/mock-interview/asr-ticket")
async def issue_mock_asr_ticket(current_user=Depends(get_current_user)) -> Dict[str, Any]:
    """Single-use handshake ticket for the mock-interview transcription socket."""
    from fastapi import HTTPException
    if not mock_asr_available():
        raise HTTPException(status_code=503, detail="Mock interview transcription is not configured.")
    ticket = await ValkeySessionCoordinator.issue_ws_ticket(
        session_id=MOCK_TICKET_SCOPE, user_id=str(current_user.id), ttl_seconds=TICKET_TTL_S)
    return {"ticket": ticket, "expires_in": TICKET_TTL_S, "max_seconds": int(settings.MOCK_ASR_MAX_SECONDS)}


def _origin_allowed(ws: WebSocket) -> bool:
    origin = ws.headers.get("origin")
    if not origin or (getattr(settings, "ENVIRONMENT", "local") or "local") not in ("production", "staging"):
        return True
    allowed = settings.get_cors_origins()
    return "*" in allowed or origin in allowed


async def _send(ws: WebSocket, payload: Dict[str, Any]) -> bool:
    try:
        await ws.send_text(json.dumps(payload))
        return True
    except Exception:
        return False


async def _refuse(ws: WebSocket, close_code: int, message: str) -> None:
    """Same refusal contract as the live socket (WS_REJECTED event, then close)."""
    from app.api.websockets import reject_ws
    await reject_ws(ws, close_code, message)


@router.websocket("/ws/mock/transcribe")
async def mock_transcribe_ws(ws: WebSocket) -> None:
    if not _origin_allowed(ws):
        await _refuse(ws, 4401, "Origin not allowed")
        return
    data = await ValkeySessionCoordinator.consume_ws_ticket(
        ws.query_params.get("ticket") or "", expected_session_id=MOCK_TICKET_SCOPE)
    user_id = (data or {}).get("user_id")
    if not user_id:
        await _refuse(ws, 4401, "Unauthorized: get a ticket from /api/v1/mock-interview/asr-ticket")
        return
    if not mock_asr_available():
        await _refuse(ws, 1013, "Mock interview transcription is not configured")
        return
    max_s = int(settings.MOCK_ASR_MAX_SECONDS)
    slot_key = f"mock:{user_id}"
    if not await redis_cache.acquire_user_ws_slot(slot_key, limit=1, ttl_seconds=max_s + 60):
        await _refuse(ws, 4429, "A mock interview microphone is already open for this account")
        return
    await ws.accept()
    _metric("mock_asr.sessions")
    started = time.monotonic()
    try:
        await _run(ws, max_s)
    finally:
        await redis_cache.release_user_ws_slot(slot_key)
        _metric("mock_asr.seconds", int(time.monotonic() - started))
        try:
            await ws.close()
        except Exception:
            pass


async def _run(ws: WebSocket, max_s: int) -> None:
    import websockets
    raw_audio = parse_raw_audio_format(ws.query_params.get("encoding"), ws.query_params.get("sample_rate"))
    validator = AudioFrameValidator(framed=(ws.query_params.get("framing") or "").lower() == "rm1",
                                    pcm=raw_audio is not None)
    lang = (ws.query_params.get("language") or "en").split("-")[0].lower()[:5] or "en"
    try:
        sm = await websockets.connect(
            settings.SPEECHMATICS_RT_URL,
            additional_headers={"Authorization": f"Bearer {settings.SPEECHMATICS_API_KEY}"},
            max_size=10_000_000, open_timeout=10)
    except Exception as exc:
        logger.warning("[MockASR] Speechmatics connect failed (%s)", type(exc).__name__)
        _metric("mock_asr.provider_failed")
        await _send(ws, {"type": "error", "event": "error", "code": "ASR_UNAVAILABLE", "retryable": True,
                         "message": "Transcription is unavailable right now."})
        return
    try:
        await sm.send(json.dumps({
            "message": "StartRecognition",
            "audio_format": ({"type": "raw", "encoding": "pcm_s16le", "sample_rate": raw_audio["sample_rate"]}
                             if raw_audio else {"type": "file"}),
            "transcription_config": {"language": lang, "operating_point": "enhanced", "enable_partials": True,
                                     "max_delay": 2.0},
        }))
        await _send(ws, {"type": "status", "message": "Listening"})
        chunks_sent = {"n": 0}

        guarded = SocketGuard(ws)

        async def uplink() -> None:
            try:
                while True:
                    msg = await guarded.receive()
                    if msg.get("type") == "websocket.disconnect":
                        return
                    if msg.get("bytes"):
                        audio, _res = validator.accept(msg["bytes"])
                        if audio is None:
                            continue
                        await sm.send(audio)
                        chunks_sent["n"] += 1
                    elif msg.get("text"):
                        try:
                            evt = json.loads(msg["text"])
                        except ValueError:
                            continue
                        name = evt.get("event") or evt.get("type") if isinstance(evt, dict) else None
                        if name in ("heartbeat.ping", "ping", "heartbeat"):
                            await _send(ws, {"event": "heartbeat.pong", "payload": {"timestamp": time.time()}})
                        elif name in ("session.end", "stop"):
                            return
            except WebSocketDisconnect:
                return
            finally:
                try:
                    await sm.send(json.dumps({"message": "EndOfStream", "last_seq_no": chunks_sent["n"]}))
                except Exception:
                    pass

        async def downlink() -> None:
            async for raw in sm:
                try:
                    data = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if isinstance(data, dict) and data.get("message") == "Error":
                    logger.warning("[MockASR] Speechmatics error type=%s", data.get("type"))
                    _metric("mock_asr.provider_failed")
                    await _send(ws, {"type": "error", "event": "error", "code": "ASR_UNAVAILABLE",
                                     "retryable": True, "message": "Transcription stopped."})
                    return
                if isinstance(data, dict) and data.get("message") == "EndOfTranscript":
                    return
                norm = normalize_speechmatics_event(data)
                if norm is None:
                    continue
                await _send(ws, {"type": "transcript",
                                 "event": "transcript.final" if norm.is_final else "transcript.partial",
                                 "text": norm.raw_text, "is_final": norm.is_final,
                                 "speech_final": norm.speech_final, "provider": "speechmatics"})

        up = asyncio.create_task(uplink())
        down = asyncio.create_task(downlink())
        done, _pending = await asyncio.wait({up, down}, timeout=max_s, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            await _send(ws, {"type": "error", "event": "error", "code": "MOCK_ASR_TIME_LIMIT", "retryable": False,
                             "message": "Microphone session time limit reached. Start again to keep speaking."})
        if up in done and not down.done():
            # Client stopped: let Speechmatics flush the last words (EndOfStream was sent), briefly.
            await asyncio.wait({down}, timeout=3)
        for t in (up, down):
            if not t.done():
                t.cancel()
        await asyncio.gather(up, down, return_exceptions=True)
    finally:
        try:
            await sm.close()
        except Exception:
            pass
