"""Who is speaking (issue #69): the candidate ("you") or an interviewer ("interviewer", "interviewer_2", ...).

- The role of a socket comes from its audio source: the web app opens one socket for the mic and one for the
  speaker (system/tab) audio. Mic = the candidate, unless the user switched the mic to "Interviewer" (interviewer
  in the same room); speaker audio = interviewers. A client may say so explicitly with `?role=you|interviewer`.
- Interviewer sockets ask the ASR provider to separate voices (diarization). The provider numbers voices per
  connection; SpeakerLabeler turns them into session labels in order of first appearance: the first voice is
  "interviewer", the next new one "interviewer_2", and so on. After an ASR reconnect the provider starts numbering
  again, so a reconnected connection's k-th voice reuses the session's k-th label (right for the common case of one
  main interviewer).
- Labels are allocated on final results only; interim results reuse a known label, so a stray interim guess can't
  create a phantom "Interviewer 3".
"""
from collections import Counter, OrderedDict
from typing import Dict, Iterable, List, Optional

ROLE_YOU = "you"
ROLE_INTERVIEWER = "interviewer"
_MAX_SESSIONS = 2000


def socket_role(channel: Optional[str], role: Optional[str]) -> str:
    r = (role or "").strip().lower()
    if r in ("you", "me", "candidate"):
        return ROLE_YOU
    if r == "interviewer":
        return ROLE_INTERVIEWER
    return ROLE_YOU if (channel or "").strip().lower() == "mic" else ROLE_INTERVIEWER


def display_label(speaker: str) -> str:
    if speaker == ROLE_YOU:
        return "You"
    if speaker.startswith("interviewer_"):
        return f"Interviewer {speaker.split('_', 1)[1]}"
    return "Interviewer"


def majority_speaker(indexes: Iterable[Optional[int]]) -> Optional[int]:
    """Most frequent provider speaker index among a segment's words (None when the provider sent none)."""
    counts = Counter(i for i in indexes if i is not None)
    if not counts:
        return None
    return counts.most_common(1)[0][0]


class SpeakerLabeler:
    """Per-session mapping of (connection, provider speaker index) -> stable session label."""

    def __init__(self) -> None:
        self.labels: List[str] = []                 # session labels, order of first appearance
        self._conn: Dict[str, Dict[int, str]] = {}  # connection id -> {provider index: label}
        self._last: Dict[str, str] = {}             # connection id -> last label used

    def label(self, conn_id: str, index: Optional[int], final: bool) -> str:
        mapping = self._conn.setdefault(conn_id, {})
        if index is None:
            return self._last.get(conn_id) or (self.labels[0] if self.labels else ROLE_INTERVIEWER)
        if index in mapping:
            lab = mapping[index]
        elif not final:
            return self._last.get(conn_id) or (self.labels[0] if self.labels else ROLE_INTERVIEWER)
        else:
            k = len(mapping)
            if k < len(self.labels):
                lab = self.labels[k]
            else:
                lab = ROLE_INTERVIEWER if not self.labels else f"interviewer_{len(self.labels) + 1}"
                self.labels.append(lab)
            mapping[index] = lab
        self._last[conn_id] = lab
        return lab

    def forget_connection(self, conn_id: str) -> None:
        self._conn.pop(conn_id, None)
        self._last.pop(conn_id, None)


_labelers: "OrderedDict[str, SpeakerLabeler]" = OrderedDict()


def labeler_for(session_id: str) -> SpeakerLabeler:
    lab = _labelers.get(session_id)
    if lab is None:
        lab = SpeakerLabeler()
        _labelers[session_id] = lab
        while len(_labelers) > _MAX_SESSIONS:
            _labelers.popitem(last=False)
    else:
        _labelers.move_to_end(session_id)
    return lab
