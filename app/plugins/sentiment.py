"""Deterministic 5-point customer sentiment scorer (-2..+2, 0 ms, zero LLM).

Scores each customer turn on a 5-point operational scale for the CDP Sentiment
Trend SVG chart and Service-State Gate:
- ``-2`` ``Frustrated`` (anger, repeated failure escalation, cancellation/manager demands)
- ``-1`` ``Concerned`` (fault/outage reports, broken/slow/offline symptoms, negated positives)
- ``0``  ``Neutral`` (greetings, factual answers, slot choices, polite declines)
- ``+1`` ``Relieved`` (confirming connection recovery or relief after a fix)
- ``+2`` ``Positive`` (warm appreciation, enthusiasm, upbeat commercial agreement)

Handles:
1. Negated positives (``"not happy"``, ``"not great"``, ``"not working"``, ``"no luck"``)
2. Contrast clauses (``"thanks, but it's still broken"``, ``"hi, thanks — internet is dead"``)
3. Intensity & multi-turn repetition escalation (``!!``/``??``, ALL-CAPS emphasis,
   multiple negative cues, or 2+ consecutive negative turns with ``"still"``/``"again"``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from app.plugins.greeting_guard import strip_customer_metadata_prefix
from app.plugins.redaction import scrub_text

SentimentLabel = Literal["Frustrated", "Concerned", "Neutral", "Relieved", "Positive"]
TrendDirection = Literal["dipping", "steady", "improving", "awaiting"]

SCORE_TO_LABEL: dict[int, SentimentLabel] = {
    -2: "Frustrated",
    -1: "Concerned",
    0: "Neutral",
    1: "Relieved",
    2: "Positive",
}

# -2 Frustrated explicit lexical & phrase cues
_FRUSTRATED_RE = re.compile(
    r"\b("
    r"frustrated|frustrating|annoyed|annoying|fed up|sick of|"
    r"ridiculous|unacceptable|not acceptable|useless|rubbish|pathetic|joke|"
    r"terrible|awful|horrible|appalling|disgusted|nightmare|worst|"
    r"disappointed|disappointing|angry|furious|livid|fuming|"
    r"waste of time|wasting my time|waiting ages|had enough|"
    r"not happy|unhappy|for goodness sake|seriously|come on|ugh|"
    r"complain|complained|complaint|formal complaint|ombudsman|"
    r"speak to a manager|want a manager|manager|escalate this|"
    r"cancel my|cancelling|cancel|leave nimbus|leaving nimbus|leave|"
    r"switch provider|switching provider|demand a refund|refund|"
    r"third time|fourth time|three times|again and again|every single day|"
    r"just book me"
    r")\b",
    re.IGNORECASE,
)

# -1 Concerned cues (including negated positives & everyday UK phrasing)
_CONCERNED_RE = re.compile(
    r"\b("
    r"completely dead|dead|not working|does not work|doesn't work|"
    r"did not work|didn't work|did not help|didn't help|"
    r"has not fixed|hasn't fixed|not fixed|not resolved|no luck|nothing works|"
    r"no internet|no connection|no service|no wifi|no wi-fi|no broadband|"
    r"offline|down|broken|dropped|dropping|keeps dropping|disconnect\w*|cut out|"
    r"slow|crawling|crawl\w*|weak|lag\w*|ping spike\w*|packet loss|crackl\w*|line noise|"
    r"red light|solid red|flashing red|amber light|los light|"
    r"still red|still offline|still down|still broken|still not working|still no|"
    r"issue|issues|problem|problems|fault|trouble|"
    r"can't work|cannot work|really need|urgent|worried|stuck|"
    r"not great|not good|not ideal|not fine"
    r")\b",
    re.IGNORECASE,
)

# Sad emoticons e.g. :(, :-(, ((
_SAD_EMOTICON_RE = re.compile(r"(?::-\(|:\(|\(\()")

# Neutral polite declines so "no thanks" never triggers +2 "thanks"
_POLITE_DECLINE_RE = re.compile(
    r"\b(no thanks|no thank you|not right now|maybe later|pass for now)\b",
    re.IGNORECASE,
)

# Persistence markers that escalate consecutive Concerned turns -> Frustrated
_PERSISTENCE_RE = re.compile(
    r"\b(still|again|either|neither|nothing|same problem|same issue)\b",
    re.IGNORECASE,
)

# Contrast splitters ("thanks, but it's still broken", "hi — my internet is dead")
_CONTRAST_SPLIT_RE = re.compile(
    r"\b(?:but|however|though|although|except|unfortunately|sadly)\b|\s+[\u2014\u2013-]\s+",
    re.IGNORECASE,
)

# Intensity markers: repeated !/? or ALL-CAPS emphasis words (excluding tech acronyms)
_INTENSE_PUNCT_RE = re.compile(r"(?:!{2,}|\?{2,}|!\?|\?!)")
_TECH_ACRONYMS: frozenset[str] = frozenset(
    {
        "ONT",
        "LOS",
        "WAN",
        "LAN",
        "LED",
        "LEDS",
        "PON",
        "WIFI",
        "SSID",
        "DHCP",
        "ADSL",
        "VDSL",
        "FTTP",
        "ASAP",
        "IPV4",
        "IPV6",
        "HTTP",
        "HTTPS",
    }
)
_ALL_CAPS_WORD_RE = re.compile(r"\b[A-Z]{4,}\b")

# +1 Relieved cues (service restored / fixed)
_RELIEVED_RE = re.compile(
    r"\b("
    r"back online|working now|works now|all green|solid green|fixed|sorted|"
    r"that worked|that fixed it|back up|connection is back|phew|relieved|"
    r"engineer finished|much better"
    r")\b",
    re.IGNORECASE,
)

# +2 Positive cues (appreciation / enthusiastic agreement — masked if negated)
_NEGATED_POSITIVE_MASK_RE = re.compile(
    r"\b(?:not|no|never|hardly|barely)\s+(?:very\s+|so\s+|really\s+|too\s+)?"
    r"(?:happy|great|good|fine|ideal|working|fixed|resolved|helpful|perfect|brilliant)\b",
    re.IGNORECASE,
)

_POSITIVE_RE = re.compile(
    r"\b("
    r"thank you|thanks so much|many thanks|thanks|appreciate|"
    r"brilliant|awesome|fantastic|wonderful|perfect|great|"
    r"sounds good|yes please|love to|happy with|very helpful"
    r")\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SentimentScore:
    """Deterministic score (-2..+2) and label for a single customer message."""

    score: int
    label: SentimentLabel


def _has_caps_emphasis(raw_body: str) -> bool:
    for match in _ALL_CAPS_WORD_RE.finditer(raw_body):
        word = match.group(0)
        if word not in _TECH_ACRONYMS:
            return True
    return False


def _score_clause(text: str) -> tuple[bool, int, bool, bool]:
    """Return ``(has_frustrated, concern_count, has_relieved, has_positive)``."""
    has_frust = bool(_FRUSTRATED_RE.search(text))
    concern_hits = {m.group(0).lower() for m in _CONCERNED_RE.finditer(text)}
    if _SAD_EMOTICON_RE.search(text):
        concern_hits.add(":(")

    # Mask negated positives and polite declines before checking positive/relief patterns
    masked = _NEGATED_POSITIVE_MASK_RE.sub(" ", text)
    masked = _POLITE_DECLINE_RE.sub(" ", masked)
    has_relieved = bool(_RELIEVED_RE.search(masked))
    has_positive = bool(_POSITIVE_RE.search(masked))
    return has_frust, len(concern_hits), has_relieved, has_positive


def score_sentiment(
    message: str,
    *,
    prior_history: list[dict[str, Any]] | None = None,
) -> SentimentScore:
    """Deterministically score customer sentiment on ``[-2, +2]`` in O(1) time."""
    body = strip_customer_metadata_prefix(message)
    if not body:
        return SentimentScore(score=0, label="Neutral")

    # Contrast-clause awareness: inspect post-contrast clause when present
    clauses = [c.strip() for c in _CONTRAST_SPLIT_RE.split(body) if c.strip()]
    full_frust, full_concern_n, full_relieved, full_pos = _score_clause(body)

    if len(clauses) >= 2:
        tail = clauses[-1]
        tail_frust, tail_concern_n, tail_relieved, tail_pos = _score_clause(tail)
        # Case A: "It was dead earlier, but now it's working!" -> post-contrast recovery wins
        if (tail_relieved or tail_pos) and not tail_frust and tail_concern_n == 0:
            if not full_frust:
                if tail_relieved and not tail_pos:
                    return SentimentScore(score=1, label="Relieved")
                if tail_relieved and tail_pos:
                    return SentimentScore(score=1, label="Relieved")
                return SentimentScore(score=2, label="Positive")
        # Case B: "Thanks, but it's still broken" -> negative post-contrast clause wins
        if tail_frust:
            return SentimentScore(score=-2, label="Frustrated")

    if full_frust:
        return SentimentScore(score=-2, label="Frustrated")

    if full_concern_n > 0:
        # Check intensity & consecutive-turn repetition escalation (-1 -> -2)
        intense = bool(_INTENSE_PUNCT_RE.search(body)) or _has_caps_emphasis(body)
        repeated_negative = False
        if prior_history and _PERSISTENCE_RE.search(body):
            last_pt = prior_history[-1]
            last_score = int(
                last_pt.get(
                    "score",
                    -1 if last_pt.get("label") in {"Concerned", "Frustrated"} else 0,
                )
            )
            if last_score <= -1:
                repeated_negative = True

        if full_concern_n >= 3 or intense or repeated_negative:
            return SentimentScore(score=-2, label="Frustrated")
        return SentimentScore(score=-1, label="Concerned")

    # Polite decline ("no thanks") stays Neutral when no problem or enthusiasm exists
    if _POLITE_DECLINE_RE.search(body) and not full_relieved:
        return SentimentScore(score=0, label="Neutral")

    if full_relieved:
        # Pure recovery ("phew, it's back online") = +1 Relieved;
        # recovery + warm appreciation ("working now, thank you so much!") can stay +1 or +2
        if full_pos and "thank" in body.lower() and "!" in body:
            return SentimentScore(score=2, label="Positive")
        return SentimentScore(score=1, label="Relieved")

    if full_pos:
        return SentimentScore(score=2, label="Positive")

    return SentimentScore(score=0, label="Neutral")


def classify_sentiment(
    message: str,
    *,
    prior_history: list[dict[str, Any]] | None = None,
) -> SentimentLabel:
    """Return the categorical 5-point ``SentimentLabel`` for ``message``."""
    return score_sentiment(message, prior_history=prior_history).label


def compute_sentiment_trend(
    history: list[dict[str, Any]],
) -> tuple[TrendDirection, str]:
    """Return ``(direction, display_label)`` from turn-by-turn sentiment scores."""
    if not history:
        return ("awaiting", "Awaiting")
    if len(history) == 1:
        return ("steady", "→ Steady")
    prev_score = int(history[-2].get("score", 0))
    curr_score = int(history[-1].get("score", 0))
    if curr_score < prev_score:
        return ("dipping", "↘ Dipping")
    if curr_score > prev_score:
        return ("improving", "↗ Improving")
    return ("steady", "→ Steady")


def append_sentiment_turn(
    session_state: dict[str, Any],
    *,
    turn_seq: int,
    message: str,
) -> list[dict[str, Any]]:
    """Score ``message`` and append ``{turn, score, label, snippet}`` to session history."""
    prior = list(session_state.get("sentiment_history") or [])
    res = score_sentiment(message, prior_history=prior)
    clean_body = strip_customer_metadata_prefix(message)
    scrubbed_snippet = scrub_text(clean_body).replace("\n", " ").strip()[:64]
    prior.append(
        {
            "turn": int(turn_seq),
            "score": res.score,
            "label": res.label,
            "snippet": scrubbed_snippet,
        }
    )
    session_state["sentiment_history"] = prior
    return prior
