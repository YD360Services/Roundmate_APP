"""Measure transcription word error rate (WER) on real recordings (LLD #23).

Put each recording next to a plain-text reference transcript with the same name:

    golden/
      q01_system_design.wav     q01_system_design.txt
      q02_java_oops.mp3         q02_java_oops.txt

Each recording is sent once to Deepgram with the live path's settings (model, language, smart_format,
punctuate, role keyterms: taken from DeepgramService.get_websocket_url, minus streaming-only options).
Two WERs are reported per file and for the whole set:
  raw        Deepgram's transcript vs the reference
  corrected  after the live path's correction step (transcript_vocab), applied per utterance with
             Deepgram's confidence, the same way the live socket corrects each final segment
plus technical-term recall (how many of the role keyterms said in the reference were recognized).

    # from Sutra-AI-APP/backend; DEEPGRAM_API_KEY comes from the backend env / .env (never printed)
    python scripts/eval_asr.py path/to/golden
    python scripts/eval_asr.py path/to/golden --language hi --no-software --out report
    python scripts/eval_asr.py path/to/golden --max-wer 0.15      # exit 1 if corpus WER is above 15%
    python scripts/eval_asr.py --text-only                        # built-in text corpus, no network

Deepgram responses are cached in <folder>/.asr_cache/ so re-runs don't transcribe (or bill) again;
pass --no-cache to force fresh calls. Reports: <out>.json (per file, with transcripts) and <out>.md.
"""
import argparse
import hashlib
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
sys.path.insert(0, BACKEND)
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

from app.services.asr_eval import (  # noqa: E402
    corpus_wer,
    correct_utterances,
    golden_corpus_wer,
    term_recall,
    word_error_rate,
)
from app.services.deepgram_service import DeepgramService  # noqa: E402
from app.services.transcript_vocab import keyterms  # noqa: E402

DEEPGRAM_LISTEN = "https://api.deepgram.com/v1/listen"
AUDIO_TYPES = {
    ".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".mp4": "audio/mp4",
    ".webm": "audio/webm", ".ogg": "audio/ogg", ".opus": "audio/ogg", ".flac": "audio/flac",
}
# Live-only options: meaningless (or rejected) for a recorded file.
STREAMING_ONLY = {"interim_results", "endpointing", "utterance_end_ms", "vad_events", "encoding", "sample_rate", "channels"}


def live_params(language: str, software: bool) -> List[Tuple[str, str]]:
    """The live socket's Deepgram query, minus streaming-only options, plus utterances (for per-utterance
    confidence). A list of pairs, because keyterm repeats."""
    url = DeepgramService.get_websocket_url(language=language, keyterms=keyterms(software))
    params = [(k, v) for k, v in parse_qsl(urlparse(url).query, keep_blank_values=True) if k not in STREAMING_ONLY]
    params.append(("utterances", "true"))
    return params


def find_pairs(folder: str) -> Tuple[List[Tuple[str, str]], List[str]]:
    """(audio, reference) pairs, and audio files that have no reference .txt."""
    pairs, missing = [], []
    for name in sorted(os.listdir(folder)):
        stem, ext = os.path.splitext(name)
        if ext.lower() not in AUDIO_TYPES:
            continue
        ref = os.path.join(folder, stem + ".txt")
        (pairs.append((os.path.join(folder, name), ref)) if os.path.isfile(ref) else missing.append(name))
    return pairs, missing


def parse_response(data: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]], Optional[str]]:
    """(full transcript, utterances [{transcript, confidence}], request_id) from a Deepgram response."""
    results = data.get("results") or {}
    channels = results.get("channels") or [{}]
    alts = channels[0].get("alternatives") or [{}]
    transcript = alts[0].get("transcript") or ""
    utterances = [
        {"transcript": u.get("transcript") or "", "confidence": u.get("confidence", 1.0)}
        for u in (results.get("utterances") or [])
    ]
    if not utterances and transcript:
        utterances = [{"transcript": transcript, "confidence": alts[0].get("confidence", 1.0)}]
    request_id = (data.get("metadata") or {}).get("request_id")
    return transcript, utterances, request_id


def transcribe(audio_path: str, params: List[Tuple[str, str]], api_key: str, timeout_s: float = 180.0) -> Dict[str, Any]:
    import httpx
    ctype = AUDIO_TYPES[os.path.splitext(audio_path)[1].lower()]
    with open(audio_path, "rb") as f:
        body = f.read()
    resp = httpx.post(
        DEEPGRAM_LISTEN, params=params, content=body, timeout=timeout_s,
        headers={"Authorization": f"Token {api_key}", "Content-Type": ctype},
    )
    if resp.status_code >= 400:
        # Status and Deepgram's error code only; the key is never in the message.
        try:
            err = resp.json().get("err_code") or resp.json().get("error") or ""
        except ValueError:
            err = ""
        raise RuntimeError(f"Deepgram returned HTTP {resp.status_code} {err}".strip())
    return resp.json()


def _cache_key(audio_path: str, params: List[Tuple[str, str]]) -> str:
    h = hashlib.sha256()
    with open(audio_path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    h.update(json.dumps(params).encode())
    return h.hexdigest()[:24]


def transcribe_cached(audio_path: str, params, api_key: str, cache_dir: Optional[str], transcriber=transcribe):
    if cache_dir:
        path = os.path.join(cache_dir, _cache_key(audio_path, params) + ".json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f), True
    data = transcriber(audio_path, params, api_key)
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
    return data, False


def evaluate_folder(folder: str, language: str, software: bool, api_key: str, use_cache: bool = True,
                    transcriber=transcribe) -> Dict[str, Any]:
    params = live_params(language, software)
    terms = keyterms(software)
    pairs, missing = find_pairs(folder)
    cache_dir = os.path.join(folder, ".asr_cache") if use_cache else None
    files, raw_all, cor_all = [], [], []
    term_expected = term_found = 0
    for audio, ref_path in pairs:
        with open(ref_path, encoding="utf-8") as f:
            reference = f.read()
        name = os.path.basename(audio)
        try:
            data, cached = transcribe_cached(audio, params, api_key, cache_dir, transcriber)
        except Exception as exc:  # one bad file doesn't stop the run
            files.append({"file": name, "error": str(exc)})
            continue
        raw_text, utterances, request_id = parse_response(data)
        corrected_text = correct_utterances(utterances, software)
        raw = word_error_rate(reference, raw_text)
        cor = word_error_rate(reference, corrected_text)
        raw_all.append(raw)
        cor_all.append(cor)
        tr = term_recall(reference, raw_text, terms) if terms else None
        tr_c = term_recall(reference, corrected_text, terms) if terms else None
        if tr_c:
            term_expected += tr_c["expected"]
            term_found += tr_c["found"]
        files.append({
            "file": name, "cached": cached, "request_id": request_id,
            "raw": raw.to_dict(), "corrected": cor.to_dict(),
            "term_recall_raw": tr, "term_recall_corrected": tr_c,
            "reference": reference.strip(), "raw_transcript": raw_text, "corrected_transcript": corrected_text,
        })
    return {
        "language": language, "software": software,
        "deepgram_params": [p for p in params if p[0] != "keyterm"] + [("keyterm", f"{len(terms)} terms")] * bool(terms),
        "missing_reference": missing,
        "overall": {
            "raw": corpus_wer(raw_all), "corrected": corpus_wer(cor_all),
            "term_recall_corrected": round(term_found / term_expected, 4) if term_expected else None,
        },
        "files": files,
    }


def _pct(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def to_markdown(report: Dict[str, Any]) -> str:
    o = report["overall"]
    lines = [
        "# ASR word error rate (LLD #23)",
        "",
        f"Language `{report['language']}`, software role: {report['software']}. "
        f"Files scored: {o['raw']['files']}; reference words: {o['raw']['ref_words']}.",
        "",
        "| | WER | Errors | Subs | Dels | Ins |",
        "|---|---|---|---|---|---|",
    ]
    for label in ("raw", "corrected"):
        r = o[label]
        lines.append(f"| {label} | **{_pct(r['wer'])}** | {r['errors']} | {r['substitutions']} | {r['deletions']} | {r['insertions']} |")
    lines += ["", f"Technical-term recall (corrected): {_pct(o['term_recall_corrected'])}", "",
              "| File | Ref words | Raw WER | Corrected WER | Term recall | Note |", "|---|---|---|---|---|---|"]
    for f in report["files"]:
        if "error" in f:
            lines.append(f"| {f['file']} | | | | | failed: {f['error']} |")
            continue
        tr = f["term_recall_corrected"]
        lines.append(
            f"| {f['file']} | {f['raw']['ref_words']} | {_pct(f['raw']['wer'])} | {_pct(f['corrected']['wer'])} | "
            f"{_pct(tr['recall']) if tr else 'n/a'} | {'cached' if f.get('cached') else ''} |"
        )
    if report["missing_reference"]:
        lines += ["", "Skipped (no matching .txt reference): " + ", ".join(report["missing_reference"])]
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None, transcriber=transcribe) -> int:
    ap = argparse.ArgumentParser(description="Word error rate of Deepgram (+ correction) on golden recordings.")
    ap.add_argument("folder", nargs="?", help="folder of audio files with same-named .txt references")
    ap.add_argument("--language", default="en")
    ap.add_argument("--no-software", action="store_true", help="non-software role: no keyterms, no correction")
    ap.add_argument("--out", default="asr_eval_report", help="report path without extension (.json and .md)")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--max-wer", type=float, help="exit 1 if the corrected corpus WER is above this (0-1)")
    ap.add_argument("--text-only", action="store_true", help="score the built-in text corpus; no audio, no network")
    args = ap.parse_args(argv)

    if args.text_only:
        report = golden_corpus_wer()
        print(f"Text corpus: raw WER {_pct(report['raw']['wer'])}, corrected WER {_pct(report['corrected']['wer'])} "
              f"over {report['raw']['ref_words']} words in {report['raw']['files']} cases")
        return 0
    if not args.folder or not os.path.isdir(args.folder):
        ap.error("give a folder of recordings (or --text-only)")

    from app.core.config import settings
    api_key = (settings.DEEPGRAM_API_KEY or "").strip()
    if not api_key and transcriber is transcribe:
        print("DEEPGRAM_API_KEY is not set (backend env or .env).", file=sys.stderr)
        return 2

    report = evaluate_folder(args.folder, args.language, not args.no_software, api_key,
                             use_cache=not args.no_cache, transcriber=transcriber)
    with open(args.out + ".json", "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    with open(args.out + ".md", "w", encoding="utf-8") as f:
        f.write(to_markdown(report))

    o = report["overall"]
    failed = sum(1 for f in report["files"] if "error" in f)
    print(f"Scored {o['raw']['files']} files ({o['raw']['ref_words']} reference words); "
          f"raw WER {_pct(o['raw']['wer'])}, corrected WER {_pct(o['corrected']['wer'])}, "
          f"term recall {_pct(o['term_recall_corrected'])}. Failed: {failed}. "
          f"Skipped (no reference): {len(report['missing_reference'])}.")
    print(f"Reports: {args.out}.md, {args.out}.json")
    if args.max_wer is not None and o["corrected"]["ref_words"] and o["corrected"]["wer"] > args.max_wer:
        print(f"Corrected WER is above --max-wer {args.max_wer:.2f}", file=sys.stderr)
        return 1
    return 1 if failed and not o["raw"]["files"] else 0


if __name__ == "__main__":
    sys.exit(main())
