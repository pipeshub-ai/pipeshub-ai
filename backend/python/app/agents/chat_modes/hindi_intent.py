"""Whether a Hindi or Hinglish request asks about a whole document (a summary, every item, a list, the key points), on
a fixed-tool Private turn, where the router's own check (`record_escalation.policy.needs_whole_document`) reads English
only.

A word alone decides nothing: "पूरा नाम", "har mahine" and "pure profit" are pinpoint questions. The rule is
structural, on whole words (letters with their combining marks, so Devanagari words stay whole):

- a quantifier (सब, सभी, हर, पूरा, sab, saare, har, poora, …) counts only when a document, part or list word follows
  within two words ("हर शर्त", "पूरी प्रस्तुति", "saare rules");
- a summary word (सारांश, सार, निचोड़, saransh, saar, khulasa, …) counts only beside a request verb (दो, बताओ, do,
  batao, …);
- "मुख्य बिंदु" counts as it is; a doubled question counts only right before a document or item word or "लिखा"
  ("क्या-क्या लिखा है", "कौन-कौन सी मदें"); "संक्षेप में" / "short mein" counts unless a pinpoint question word
  follows ("संक्षेप में बताओ बजट कितना है");
- no rule counts in a who, when or where question ("पूरी रिपोर्ट किसने लिखी?", "सभी नियम कब लागू हुए?");
- Latin words count only in a request with Hinglish function words (ka, ki, ke, mein, …): plain English stays with the
  English check alone.
"""

from __future__ import annotations

from typing import Final

import regex

_WORD_RE: Final = regex.compile(r"[\p{L}\p{M}\p{N}‍]+")
_DEVANAGARI_RE: Final = regex.compile(r"\p{Devanagari}")

QUANTIFIERS: Final = frozenset({
    "सब", "सभी", "हर", "पूरा", "पूरी", "पूरे", "सारे", "सारी", "सारा", "समस्त", "संपूर्ण", "प्रत्येक",
    "sab", "sabhi", "saare", "saari", "saara", "sare", "sari", "har", "poora", "pura", "poori", "puri", "poore",
    "pure", "sampurn", "samast", "pratyek",
})
# Words naming a document, a part of one, or its items: what a quantifier must be about.
DOCUMENT_WORDS: Final = frozenset({
    "रिपोर्ट", "दस्तावेज़", "दस्तावेज", "फ़ाइल", "फाइल", "योजना", "खंड", "खंडों", "अध्याय", "अध्यायों", "बिंदु",
    "बिंदुओं", "मद", "मदें", "मदों", "दायित्व", "दायित्वों", "निष्कर्ष", "निष्कर्षों", "जोखिम", "जोखिमों", "नियम",
    "नियमों", "शर्त", "शर्तें", "शर्तों", "बदलाव", "बदलावों", "चरण", "चरणों", "लक्ष्य", "लक्ष्यों", "निर्णय",
    "निर्णयों", "नीति", "मैनुअल", "समझौता", "समझौते", "अनुबंध", "प्रस्तुति", "कार्यवृत्त", "मानक", "पुस्तिका",
    "रजिस्टर", "रोडमैप", "बजट", "जानकारी", "विवरण", "सूची", "प्रावधान", "प्रावधानों", "पन्ने", "पृष्ठ",
    "document", "documents", "report", "reports", "file", "files", "plan", "section", "sections", "chapter",
    "chapters", "items", "item", "obligations", "findings", "risks", "rules", "terms", "changes", "actions",
    "phases", "goals", "decisions", "points", "policy", "manual", "agreement", "contract", "presentation",
    "minutes", "standard", "handbook", "register", "roadmap", "deck", "slides", "pages", "clauses", "list",
    "shart", "sharten", "niyam", "jaankari", "jankari", "vivran", "adhyay", "bindu", "soochi", "suchi",
})
SUMMARY_WORDS: Final = frozenset({
    "सारांश", "सार", "निचोड़", "saransh", "saar", "khulasa", "nichod",
})
REQUEST_VERBS: Final = frozenset({
    "दो", "दें", "दीजिए", "दीजिये", "बताओ", "बताइए", "बताइये", "बताएं", "लिखो", "निकालो", "गिनाओ", "समझाओ",
    "चाहिए", "करो", "कीजिए",
    "do", "dijiye", "batao", "bataiye", "batayein", "likho", "nikalo", "ginao", "samjhao", "chahiye", "karo",
    "kijiye",
})
# A who or when question about a summary is not a request for one.
# A who, when or where question is about a fact, not a whole document, whatever else it holds ("पूरी रिपोर्ट किसने
# लिखी?", "सभी नियम कब लागू हुए?").
_ABOUT_IT: Final = frozenset({
    "किसने", "कौन", "कब", "कहाँ", "कहां", "किसका", "किसकी", "kisne", "kaun", "kab", "kahan", "kahaan", "kiska",
    "kiski", "who", "whom", "whose", "when", "where",
})
# Words of a pinpoint question: "संक्षेप में" followed by one is a short answer to it, not a summary.
_PINPOINT: Final = frozenset({
    "कितना", "कितनी", "कितने", "kitna", "kitni", "kitne", *_ABOUT_IT,
})
_PAIRS: Final = frozenset({("मुख्य", "बिंदु"), ("mukhya", "bindu")})
_BRIEFLY: Final = frozenset({("संक्षेप", "में"), ("short", "mein")})
# A doubled question word asks for a document's items only right before one ("कौन-कौन सी मदें", "क्या-क्या लिखा
# है"); "कौन कौन बैठक में आया" asks about people.
_DOUBLED: Final = frozenset({"क्या", "कौन", "kya", "kaun"})
_DOUBLED_LINKS: Final = frozenset({"सी", "से", "सा", "si", "se", "sa"})
_WRITTEN: Final = frozenset({"लिखा", "लिखी", "likha", "likhi"})
# Words of a Hinglish sentence an English one does not use ("do", "me" and "se" are English words too).
_HINGLISH: Final = frozenset({
    "ka", "ki", "ke", "mein", "batao", "kya", "hai", "hain", "karo", "ko", "aur", "bhi", "wala", "wali", "chahiye",
    "dijiye", "bataiye", "samjhao", "kitna", "kitni", "kaun", "kab", "kis",
})
_WINDOW: Final = 2


def _doubled_at(words: list[str]) -> list[int]:
    """Where a doubled question word asks for a document's items: the word after it (past "सी"/"se") is a document
    or item word, or "लिखा"."""
    found = []
    for i in range(len(words) - 1):
        if words[i] == words[i + 1] and words[i] in _DOUBLED:
            rest = [w for w in words[i + 2: i + 4] if w not in _DOUBLED_LINKS][:1]
            if rest and (rest[0] in DOCUMENT_WORDS or rest[0] in _WRITTEN):
                found.append(i)
    return found


def whole_document_in_hindi(request_text: str) -> bool:
    """Whether a Hindi or Hinglish request asks about a whole document (see the module's rule)."""
    words = _WORD_RE.findall(request_text.casefold())
    if not words:
        return False
    # Latin words count only in a Hinglish request: "pure", "sari", "har" in English do not.
    if not _DEVANAGARI_RE.search(request_text) and not _HINGLISH.intersection(words):
        return False
    doubled = _doubled_at(words)
    # The doubled word itself ("कौन-कौन सी मदें") is no who-question.
    rest = [w for i, w in enumerate(words) if not any(i in (d, d + 1) for d in doubled)]
    if _ABOUT_IT.intersection(rest):
        return False
    if doubled:
        return True
    for i, word in enumerate(words):
        if word in QUANTIFIERS:
            after = words[i + 1: i + 1 + _WINDOW]
            if any(w in DOCUMENT_WORDS or w in SUMMARY_WORDS for w in after):
                return True
    if any(pair in _PAIRS for pair in zip(words, words[1:])):
        return True
    for i, pair in enumerate(zip(words, words[1:])):
        if pair in _BRIEFLY and not _PINPOINT.intersection(words[i + 2:]):
            return True
    asked = set(words)
    return bool(asked & SUMMARY_WORDS) and bool(asked & REQUEST_VERBS)


__all__ = ["whole_document_in_hindi"]
