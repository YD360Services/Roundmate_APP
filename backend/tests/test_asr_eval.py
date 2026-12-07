"""LLD #23: word error rate scoring and the golden-recording evaluation script."""
import importlib.util
import json
import os

import pytest

from app.services.asr_eval import (
    align,
    corpus_wer,
    correct_utterances,
    golden_corpus_wer,
    normalize_words,
    term_recall,
    word_error_rate,
)

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "eval_asr.py")


def _script():
    spec = importlib.util.spec_from_file_location("eval_asr", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── scoring ───────────────────────────────────────────────────────────────────────────────────────

def test_identical_text_is_zero_wer():
    r = word_error_rate("Explain the CAP theorem.", "explain the cap theorem")
    assert r.errors == 0 and r.wer == 0.0


def test_substitution_deletion_insertion_counts():
    # ref 6 words; hyp: cat->bat (sub), "on" dropped (del), "very" added (ins)
    r = word_error_rate("the cat sat on the mat", "the bat sat the very mat")
    assert (r.substitutions, r.deletions, r.insertions) == (1, 1, 1)
    assert r.ref_words == 6 and r.errors == 3 and r.wer == pytest.approx(0.5)
    r2 = align(["a", "b", "c"], ["a", "c"])
    assert (r2.substitutions, r2.deletions, r2.insertions) == (0, 1, 0)
    r3 = align(["a", "c"], ["a", "b", "c"])
    assert (r3.substitutions, r3.deletions, r3.insertions) == (0, 0, 1)


def test_empty_cases():
    assert word_error_rate("", "").wer == 0.0
    assert word_error_rate("", "noise").wer == 1.0
    assert word_error_rate("two words", "").wer == 1.0


def test_normalization_keeps_tech_words_and_drops_fillers():
    assert normalize_words("Um, we used Node.js, C++ and C# — uh, real-time CI/CD.") == [
        "we", "used", "node.js", "c++", "and", "c#", "real", "time", "ci", "cd"]
    assert normalize_words("Don’t") == ["don't"]
    assert "um" in normalize_words("um yes", keep_fillers=True)


def test_corpus_wer_weights_by_words_not_files():
    a = word_error_rate("one two three four five six seven eight nine ten", "one two three four five six seven eight nine ten")
    b = word_error_rate("hello", "goodbye")
    c = corpus_wer([a, b])
    assert c["ref_words"] == 11 and c["errors"] == 1 and c["wer"] == pytest.approx(1 / 11, abs=1e-4)


def test_term_recall():
    tr = term_recall("We used Kubernetes and Kafka with Kubernetes", "we used kubernetes and cafe car with kubernetes",
                     ["Kubernetes", "Kafka", "Redis"])
    assert tr["expected"] == 3 and tr["found"] == 2 and tr["missed"] == ["Kafka"]
    assert term_recall("nothing technical", "nothing technical", ["Kafka"]) is None


def test_golden_corpus_correction_lowers_wer():
    rep = golden_corpus_wer()
    assert rep["raw"]["files"] == rep["corrected"]["files"] > 0
    assert rep["corrected"]["wer"] < rep["raw"]["wer"]


def test_correction_applies_per_utterance_with_confidence():
    utts = [{"transcript": "explain hoops concepts in java", "confidence": 0.9},
            {"transcript": "muffled hoops sequel", "confidence": 0.1}]
    out = correct_utterances(utts, software=True)
    assert "OOPS" in out and out.endswith("muffled hoops sequel")  # low confidence: left as heard
    assert correct_utterances(utts, software=False) == "explain hoops concepts in java muffled hoops sequel"


# ── script ────────────────────────────────────────────────────────────────────────────────────────

def test_script_uses_live_settings_without_streaming_options():
    mod = _script()
    params = dict(mod.live_params("en", software=True))
    for live_only in ("interim_results", "endpointing", "utterance_end_ms", "vad_events", "encoding", "sample_rate"):
        assert live_only not in params
    assert params["model"] == "nova-3" and params["language"] == "en" and params["utterances"] == "true"
    assert params["smart_format"] == "true"
    assert any(k == "keyterm" for k, _ in mod.live_params("en", software=True))
    assert not any(k == "keyterm" for k, _ in mod.live_params("en", software=False))


def _fake_deepgram(transcripts):
    calls = []

    def fake(audio_path, params, api_key):
        calls.append(os.path.basename(audio_path))
        text = transcripts[os.path.basename(audio_path)]
        return {
            "metadata": {"request_id": "req-1"},
            "results": {
                "channels": [{"alternatives": [{"transcript": text, "confidence": 0.9}]}],
                "utterances": [{"transcript": text, "confidence": 0.9}],
            },
        }
    return fake, calls


def test_script_end_to_end_with_cache(tmp_path):
    mod = _script()
    (tmp_path / "q1.wav").write_bytes(b"RIFF-fake-audio-1")
    (tmp_path / "q1.txt").write_text("Explain the four pillars of OOPS concepts in Java", encoding="utf-8")
    (tmp_path / "q2.mp3").write_bytes(b"fake-audio-2")
    (tmp_path / "q2.txt").write_text("How does Kafka handle consumer groups", encoding="utf-8")
    (tmp_path / "orphan.wav").write_bytes(b"no reference")
    fake, calls = _fake_deepgram({
        "q1.wav": "explain the four pillars of hoops concepts in java",
        "q2.mp3": "how does kafka handle consumer groups",
    })
    out = str(tmp_path / "report")

    assert mod.main([str(tmp_path), "--out", out], transcriber=fake) == 0
    rep = json.load(open(out + ".json", encoding="utf-8"))
    assert rep["missing_reference"] == ["orphan.wav"]
    by = {f["file"]: f for f in rep["files"]}
    assert by["q1.wav"]["raw"]["errors"] == 1 and by["q1.wav"]["corrected"]["errors"] == 0
    assert by["q2.mp3"]["raw"]["wer"] == 0.0
    assert rep["overall"]["corrected"]["wer"] < rep["overall"]["raw"]["wer"]
    md = open(out + ".md", encoding="utf-8").read()
    assert "| raw |" in md and "| corrected |" in md and "orphan.wav" in md
    assert sorted(calls) == ["q1.wav", "q2.mp3"]

    # Second run is served from .asr_cache: no new transcription calls.
    assert mod.main([str(tmp_path), "--out", out], transcriber=fake) == 0
    assert sorted(calls) == ["q1.wav", "q2.mp3"]
    assert all(f["cached"] for f in json.load(open(out + ".json", encoding="utf-8"))["files"])

    # --max-wer gates on the corrected corpus WER.
    fake_bad, _ = _fake_deepgram({"q1.wav": "something else entirely", "q2.mp3": "nope"})
    assert mod.main([str(tmp_path), "--out", out, "--no-cache", "--max-wer", "0.2"], transcriber=fake_bad) == 1


def test_script_reports_failed_files_and_continues(tmp_path):
    mod = _script()
    (tmp_path / "a.wav").write_bytes(b"x")
    (tmp_path / "a.txt").write_text("hello world", encoding="utf-8")

    def broken(*_):
        raise RuntimeError("Deepgram returned HTTP 401 INVALID_AUTH")
    out = str(tmp_path / "r")
    assert mod.main([str(tmp_path), "--out", out, "--no-cache"], transcriber=broken) == 1
    rep = json.load(open(out + ".json", encoding="utf-8"))
    assert rep["files"][0]["error"].startswith("Deepgram returned HTTP 401")


def test_script_text_only_needs_no_network(capsys):
    assert _script().main(["--text-only"]) == 0
    assert "corrected WER" in capsys.readouterr().out
