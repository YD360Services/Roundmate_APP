"""LLD #17: rm1 audio framing (sequence number + capture timestamp) on the live socket."""
from app.services.audio_validator import (
    FRAME_HEADER_BYTES,
    AudioFrameValidator,
    build_frame,
    parse_frame,
)

PCM = b"\x01\x00" * 4000  # 250 ms of 16 kHz mono s16le


def test_frame_round_trip():
    frame = build_frame(7, 1_700_000_000_123.5, PCM)
    assert len(frame) == FRAME_HEADER_BYTES + len(PCM)
    assert parse_frame(frame) == (7, 1_700_000_000_123.5, PCM)


def test_parse_rejects_non_frames():
    assert parse_frame(b"") is None
    assert parse_frame(PCM) is None  # raw PCM, no magic
    assert parse_frame(b"\x1a\x45\xdf\xa3" + b"\x00" * 40) is None  # webm/EBML header
    assert parse_frame(build_frame(1, 1.0, b"")) is None  # header only, no audio


def test_framed_stream_strips_header_and_forwards_pcm():
    v = AudioFrameValidator(framed=True, pcm=True)
    t = 1_700_000_000_000.0
    for seq in range(3):
        audio, res = v.accept(build_frame(seq, t + seq * 250, PCM))
        assert res.valid and audio == PCM
    assert v.summary()["frames"] == 3 and v.summary()["gaps"] == 0


def test_framed_stream_drops_duplicates_reordering_and_bad_headers():
    v = AudioFrameValidator(framed=True, pcm=True)
    t = 1_700_000_000_000.0
    assert v.accept(build_frame(0, t, PCM))[0] is not None
    assert v.accept(build_frame(1, t + 250, PCM))[0] is not None

    audio, res = v.accept(build_frame(1, t + 250, PCM))
    assert audio is None and res.reason == "DUPLICATE_FRAME"
    audio, res = v.accept(build_frame(0, t, PCM))
    assert audio is None and res.reason == "OUT_OF_ORDER_FRAME"
    audio, res = v.accept(PCM)  # a framed stream must carry the header
    assert audio is None and res.reason == "BAD_FRAME_HEADER"

    s = v.summary()
    assert s["duplicates"] == 1 and s["out_of_order"] == 1 and s["bad_headers"] == 1


def test_framed_stream_detects_gaps_but_keeps_audio():
    v = AudioFrameValidator(framed=True, pcm=True)
    t = 1_700_000_000_000.0
    v.accept(build_frame(0, t, PCM))
    audio, res = v.accept(build_frame(4, t + 1000, PCM))
    assert audio == PCM and res.gap_detected
    assert res.expected_sequence == 1 and res.received_sequence == 4
    assert v.summary()["gaps"] == 1


def test_capture_timestamp_must_not_run_backwards():
    v = AudioFrameValidator(framed=True, pcm=True)
    t = 1_700_000_000_000.0
    v.accept(build_frame(0, t, PCM))
    audio, res = v.accept(build_frame(1, t - 5, PCM))
    assert audio is None and res.reason == "TIMESTAMP_REGRESSION"
    audio, res = v.accept(build_frame(2, float("nan"), PCM))
    assert audio is None and res.reason == "TIMESTAMP_REGRESSION"
    # The stream continues normally afterwards.
    audio, res = v.accept(build_frame(3, t + 750, PCM))
    assert audio == PCM and res.valid
    assert v.summary()["timestamp_regressions"] == 2


def test_pcm_payload_must_be_whole_samples():
    v = AudioFrameValidator(framed=True, pcm=True)
    audio, res = v.accept(build_frame(0, 1_700_000_000_000.0, PCM + b"\x00"))
    assert audio is None and res.reason == "ODD_PCM_LENGTH"


def test_unframed_legacy_stream_passes_through():
    # Old clients (web webm/opus, older desktop builds) send no header and keep working.
    v = AudioFrameValidator()
    webm = b"\x1a\x45\xdf\xa3" + b"\x00" * 100
    audio, res = v.accept(webm)
    assert audio == webm and res.valid
