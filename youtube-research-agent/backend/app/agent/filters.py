"""Campaign filters applied before Claude spends anything on a video:
Shorts and non-English videos can be skipped outright."""

from __future__ import annotations

import re
import unicodedata

SHORT_MAX_SECONDS = 180  # YouTube Shorts are at most 3 minutes long
SHORTS_TAG = re.compile(r"#shorts?\b", re.IGNORECASE)

# Very common words, used only when YouTube gives no language for the video.
_ENGLISH = set(
    "the a an and to of in on at for with is was are be her his him she he they them their my your you i we our "
    "who what when then but not this that from by into after before until about all new full movie story school "
    "girl boy rich poor".split()
)
_OTHER = set(
    "el la los las de en que una por para pero como del ella él está muy todos escuela pobre rica rico niña "  # Spanish
    "não você uma com mais ele ela sua seu foi mas na escola ninguém menina "  # Portuguese
    "les des est une pour dans avec elle sont qui "  # French
    "dan yang tidak ini itu dengan untuk di balik penuh sekolah dimulai buruk "  # Indonesian / Malay
    "hai mein aur ka ki ke ko ne kya jise sab se thay tha thi kaise kisne gareeb ghareeb ameer ladki ladka nafrat "  # Hindi/Urdu in English letters
    "und nicht ist mit sie ein eine das "  # German
    "ve bir ile için çok "  # Turkish
    "ng mga sa ang hindi "  # Tagalog
    "di che non della sono "  # Italian
    .split()
)


def is_short(title: str, description: str | None, tags: list[str] | None, duration_seconds: int | None) -> bool:
    if duration_seconds is not None and duration_seconds <= SHORT_MAX_SECONDS:
        return True
    text = " ".join([title or "", description or "", *[f"#{t}" for t in (tags or [])]])
    return bool(SHORTS_TAG.search(text))


def _non_latin_share(text: str) -> float:
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return 0.0
    other = sum(1 for ch in letters if not unicodedata.name(ch, "").startswith("LATIN"))
    return other / len(letters)


def is_english(title: str, description: str | None = None, language: str | None = None) -> bool:
    """YouTube's own language for the video when it has one; otherwise a
    judgement from the title (and the start of the description). Uploaders
    sometimes leave the language on English, so a title that is clearly in
    another language still counts as not English."""
    title_words = re.findall(r"[^\W\d_]+", (title or "").lower())
    title_english = sum(w in _ENGLISH for w in title_words)
    title_other = sum(w in _OTHER for w in title_words)
    clearly_other = _non_latin_share(title or "") > 0.3 or (title_other >= 3 and title_other > 2 * title_english)
    if language:
        code = language.lower()
        if code.startswith("en") or code in ("zxx", "und", "mul"):
            return not clearly_other
        return False
    if clearly_other:
        return False
    text = f"{title or ''} {(description or '')[:300]}"
    if _non_latin_share(text) > 0.5:
        return False
    words = re.findall(r"[^\W\d_]+", text.lower())
    english = sum(w in _ENGLISH for w in words)
    other = sum(w in _OTHER for w in words)
    return not (other >= 2 and other > english)


def skip_reason(settings, *, title: str, description: str | None = None, tags: list[str] | None = None,
                duration_seconds: int | None = None, language: str | None = None) -> str | None:
    """Why the campaign's filters rule this video out, or None."""
    if getattr(settings, "skip_shorts", False) and is_short(title, description, tags, duration_seconds):
        return "a Short"
    if getattr(settings, "english_only", False) and not is_english(title, description, language):
        return "not in English"
    return None
