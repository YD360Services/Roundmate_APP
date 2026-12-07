from dataclasses import dataclass
from typing import Optional, Tuple
import math
import struct
import time

# LLD #17 client frame format ("rm1"), opted into with ?framing=rm1 on the live socket.
# Every binary frame = 16-byte little-endian header + audio payload:
#   bytes 0-3   magic b"RMA1"
#   bytes 4-7   uint32 sequence number (starts at 0 on each socket, +1 per frame)
#   bytes 8-15  float64 capture timestamp, epoch milliseconds
FRAME_MAGIC = b"RMA1"
FRAME_HEADER = struct.Struct("<4sId")
FRAME_HEADER_BYTES = FRAME_HEADER.size  # 16


def build_frame(sequence: int, timestamp_ms: float, payload: bytes) -> bytes:
    """Encode one rm1 frame (used by tests and tooling; clients build the same bytes)."""
    return FRAME_HEADER.pack(FRAME_MAGIC, sequence & 0xFFFFFFFF, float(timestamp_ms)) + payload


def parse_frame(data: bytes) -> Optional[Tuple[int, float, bytes]]:
    """Decode an rm1 frame into (sequence, timestamp_ms, payload), or None if it isn't one."""
    if not data or len(data) <= FRAME_HEADER_BYTES:
        return None
    magic, seq, ts = FRAME_HEADER.unpack_from(data, 0)
    if magic != FRAME_MAGIC:
        return None
    return seq, ts, bytes(data[FRAME_HEADER_BYTES:])


@dataclass
class AudioFrameValidationResult:
    valid: bool
    reason: Optional[str] = None
    is_duplicate: bool = False
    is_out_of_order: bool = False
    gap_detected: bool = False
    expected_sequence: Optional[int] = None
    received_sequence: Optional[int] = None


class AudioFrameValidator:
    """
    LLD v1.3 Item 17: Validates incoming audio frames per session.
    Enforces frame-size bounds, negotiated format constraints, and sequence/timestamp continuity.
    """

    def __init__(
        self,
        max_frame_bytes: int = 65536,
        min_frame_bytes: int = 1,
        expected_sample_rate: int = 16000,
        expected_channels: int = 1,
        expected_format: str = "pcm_s16le",
        framed: bool = False,
        pcm: bool = False,
    ):
        """framed: frames carry the rm1 header (sequence + capture timestamp) and must have it.
        pcm: payloads are 16-bit PCM, so their length must be even."""
        self.max_frame_bytes = max_frame_bytes
        self.min_frame_bytes = min_frame_bytes
        self.expected_sample_rate = expected_sample_rate
        self.expected_channels = expected_channels
        self.expected_format = expected_format
        self.framed = framed
        self.pcm = pcm
        self.bad_header_count: int = 0
        self.timestamp_regression_count: int = 0
        self._last_seq: Optional[int] = None
        self._last_ts_ms: Optional[float] = None
        self.total_frames: int = 0
        self.gap_count: int = 0
        self.duplicate_count: int = 0
        self.out_of_order_count: int = 0

    def validate_format(self, sample_rate: int, channels: int, fmt: str) -> bool:
        return (
            sample_rate == self.expected_sample_rate
            and channels == self.expected_channels
            and fmt == self.expected_format
        )

    def validate_frame(
        self,
        payload: bytes,
        sequence: Optional[int] = None,
        timestamp_ms: Optional[float] = None,
    ) -> AudioFrameValidationResult:
        if not payload or len(payload) < self.min_frame_bytes:
            return AudioFrameValidationResult(valid=False, reason="EMPTY_FRAME")
        if len(payload) > self.max_frame_bytes:
            return AudioFrameValidationResult(
                valid=False,
                reason=f"FRAME_TOO_LARGE:{len(payload)}>{self.max_frame_bytes}",
            )

        self.total_frames += 1
        is_dup = False
        is_ooo = False
        gap = False
        expected_seq = (self._last_seq + 1) if self._last_seq is not None else None

        if sequence is not None:
            if self._last_seq is not None:
                if sequence == self._last_seq:
                    is_dup = True
                    self.duplicate_count += 1
                elif sequence < self._last_seq:
                    is_ooo = True
                    self.out_of_order_count += 1
                elif sequence > self._last_seq + 1:
                    gap = True
                    self.gap_count += 1
                    self._last_seq = sequence
                else:
                    self._last_seq = sequence
            else:
                self._last_seq = sequence

        ts_bad = False
        if timestamp_ms is not None and not (is_dup or is_ooo):
            if not math.isfinite(timestamp_ms) or timestamp_ms <= 0:
                ts_bad = True
            elif self._last_ts_ms is not None and timestamp_ms < self._last_ts_ms:
                # Capture time must not run backwards within one stream.
                ts_bad = True
            if ts_bad:
                self.timestamp_regression_count += 1
            else:
                self._last_ts_ms = timestamp_ms
        elif timestamp_ms is None:
            self._last_ts_ms = time.time() * 1000.0

        reason = None
        if is_dup:
            reason = "DUPLICATE_FRAME"
        elif is_ooo:
            reason = "OUT_OF_ORDER_FRAME"
        elif ts_bad:
            reason = "TIMESTAMP_REGRESSION"
        return AudioFrameValidationResult(
            valid=not is_dup and not is_ooo and not ts_bad,
            reason=reason,
            is_duplicate=is_dup,
            is_out_of_order=is_ooo,
            gap_detected=gap,
            expected_sequence=expected_seq,
            received_sequence=sequence,
        )

    def accept(self, data: bytes) -> Tuple[Optional[bytes], AudioFrameValidationResult]:
        """Validate one client frame and return (payload to forward to ASR or None, result).

        Framed streams must carry the rm1 header; it is stripped and its sequence and capture
        timestamp are checked. Unframed (legacy) streams are only size-checked.
        """
        sequence: Optional[int] = None
        timestamp_ms: Optional[float] = None
        payload = data
        if self.framed:
            parsed = parse_frame(data)
            if parsed is None:
                self.bad_header_count += 1
                return None, AudioFrameValidationResult(valid=False, reason="BAD_FRAME_HEADER")
            sequence, timestamp_ms, payload = parsed
        if self.pcm and len(payload) % 2:
            return None, AudioFrameValidationResult(valid=False, reason="ODD_PCM_LENGTH")
        result = self.validate_frame(payload, sequence=sequence, timestamp_ms=timestamp_ms)
        return (payload if result.valid else None), result

    def summary(self) -> dict:
        return {
            "frames": self.total_frames,
            "gaps": self.gap_count,
            "duplicates": self.duplicate_count,
            "out_of_order": self.out_of_order_count,
            "bad_headers": self.bad_header_count,
            "timestamp_regressions": self.timestamp_regression_count,
        }
