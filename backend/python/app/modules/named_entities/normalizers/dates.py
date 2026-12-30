"""Date, range and duration normalization.

Common shapes are parsed here so the result does not depend on locale
guessing. Relative phrases ('next Friday') go through dateparser when it
is installed, anchored at the record's reference time. A date with no
year is kept as TIMEX and is not given a range.
"""

from __future__ import annotations

import calendar
import re
import threading
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.domain.values import DateRangeValue, DurationValue
from app.utils.time_conversion import resolve_zone

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from dateparser.conf import Settings
    from dateparser.date import DateDataParser

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_ISO_DATE = re.compile(
    r"^(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})"
    r"(?:[T ](?P<H>\d{2}):(?P<M>\d{2})(?::\d{2}(?:\.\d+)?)?"
    r"(?P<off>Z|[+-]\d{2}:?\d{2})?)?$"
)
_QUARTER = re.compile(r"^Q(?P<q>[1-4])\s*(?:FY\s*)?(?P<y>\d{2,4})$", re.IGNORECASE)
_MONTH_YEAR = re.compile(
    rf"^(?P<mon>{'|'.join(sorted(_MONTHS, key=len, reverse=True))})\.?\s+(?P<y>\d{{4}})$",
    re.IGNORECASE,
)
_MONTH_NAMES = "|".join(sorted(_MONTHS, key=len, reverse=True))
ORDINAL = r"(?:st|nd|rd|th)?"
_MONTH_DAY = re.compile(
    rf"^(?P<mon>{_MONTH_NAMES})\.?\s+(?P<d>\d{{1,2}}){ORDINAL}(?:(?:,\s*|\s+)(?P<y>\d{{4}}))?$",
    re.IGNORECASE,
)
_DAY_MONTH = re.compile(
    rf"^(?P<d>\d{{1,2}}){ORDINAL}\s+(?:of\s+)?(?P<mon>{_MONTH_NAMES})\.?(?:(?:,\s*|\s+)(?P<y>\d{{4}}))?$",
    re.IGNORECASE,
)
# The ends of a range may leave out what the other end states: "May 20–22, 2025",
# "9–11 September 2025", "Jan–Mar 2025".
_RANGE_END_MONTH = re.compile(rf"^(?P<mon>{_MONTH_NAMES})\.?(?:,?\s*(?P<y>\d{{4}}))?$", re.IGNORECASE)
_RANGE_END_DAY = re.compile(rf"^(?P<d>\d{{1,2}}){ORDINAL}(?:(?:,\s*|\s+)(?P<y>\d{{4}}))?$", re.IGNORECASE)
# A range's separator: a dash or slash with any spaces around it, or one of these words between spaces.
# Each word is matched as one literal under IGNORECASE, so it folds case as the regex it replaces did
# ("UNTIL", and "İ" or "ı" for the "i" of "until" and "till").
_RANGE_DASHES = frozenset("–—‒/-")
_RANGE_WORDS = tuple(re.compile(word, re.IGNORECASE) for word in ("to", "through", "thru", "until", "till"))
_FROM = re.compile(r"^from\s+", re.IGNORECASE)
_BETWEEN = re.compile(r"^between\s+", re.IGNORECASE)
# Only after a leading "between": "2024-01-01 and later" is no range.
_AND_WORDS = (re.compile("and", re.IGNORECASE),)
_YEAR_FIRST = re.compile(r"^(?P<y>\d{4})(?P<sep>[/.])(?P<m>\d{1,2})(?P=sep)(?P<d>\d{1,2})$")
# A dotted date is the European form, day first: dateparser reads "10.09.2026" as October 9.
_DOTTED = re.compile(r"^(?P<d>\d{1,2})\.(?P<m>\d{1,2})\.(?P<y>\d{4})$")
# Two-digit years ("1-Jan-99") stay with dateparser, which pivots the century.
_DAY_MON_YEAR = re.compile(rf"^(?P<d>\d{{1,2}})-(?P<mon>{_MONTH_NAMES})-(?P<y>\d{{4}})$", re.IGNORECASE)
# shortcut: calendar halves, as quarters are; upgrade with a fiscal-year start setting.
_HALF = re.compile(
    r"^(?:H(?P<h>[12])(?:[ ]?(?i:FY)[ ]?(?P<fy>\d{4}|\d{2})|['’](?P<ap>\d{2})|[ ](?P<y>\d{4}))"
    r"|(?P<h2>[12])H(?:(?!00)(?P<y2>\d{2})|[ ]?(?P<y4>\d{4})))$"
)
_FISCAL_YEAR = re.compile(r"^FY\s?(?P<y>\d{4}|\d{2})$", re.IGNORECASE)
_RELATIVE_PERIOD = re.compile(r"^(?P<which>next|last|this)\s+(?P<unit>week|month|quarter|year)$", re.IGNORECASE)
_DURATION = re.compile(
    r"^(?P<n>\d+(?:\.\d+)?)\s*(?P<u>days?|weeks?|months?|years?|hours?|hrs?|minutes?|mins?|seconds?|secs?|msecs?|ms|milliseconds?)$",
    re.IGNORECASE,
)
_RELATIVE = re.compile(
    r"^(?:next|last|this)\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|week|month|quarter|year)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class NormalizationContext:
    reference_time_ms: int | None = None
    tz: str = "UTC"
    # Give a date written without a year ("September 10") the year nearest the
    # reference time. Only where that time is when the text was written: a record's
    # creation, never an upload's (its own date comes from its content, afterwards).
    anchor_years: bool = False
    # Read "07/03/2026" as March 7, not July 3 (``writes_day_first``).
    day_first: bool = False


# A date in numbers with its year last: "26/08/2026", "n.7-3-26". A year-first date is matched whole and has no groups, so
# nothing inside "2024-01-01/2024-03-31" is taken for one. The dotted form is left out: it is day first anywhere.
# "07/03-2026" is a date, "10/12-15" more likely a span of days.
_YEAR_LAST = re.compile(r"(?<!\w)(?:\d{4}[/-]\d{1,2}[/-]\d{1,2}|(\d{1,2})([/-])(\d{1,2})(?:\2|[/-](?=\d{4}))(\d{4}|\d{2}))\b")
# What a text needs before its language decides. The detector is made for whole paragraphs: with "San Francisco" in it a
# short English line is detected as Italian. So most of its words must each be likelier in that language than in English,
# and it must use everyday words of such a language, more of them than of English.
# Left out of both lists are words the two sides share, and parts of many names: "il" (Illinois), "della", "de", "las".
_WORD = re.compile(r"[^\W\d_]+")
_LANGUAGE_LETTERS = 15  # "Due date" alone is detected as Italian
_LEAD_OVER_ENGLISH = 10  # how many times likelier than English
_WORDS_OF_LANGUAGE = 0.75
_WORDS_READ = 80
_DAY_FIRST_WORDS = frozenset("""
    una sono anche più che gli questo questa alla alle allo agli dalla nella nelle sul sulla è entro presso dopo
    prima fino viene nostro nostra vostro vostra grazie scade scadenza decorre contratto pagamento fattura consegna ricevuta
    riunione verbale preventivo trasporto importo canone offerta durata mesi giorni ordine locazione fornitura emessa mittente
    destinatario firmato ciao buongiorno gentile cordiali saluti confermo confermare appuntamento
    que por para como una este esta está muy pero también antes desde hasta según será más entre sus usted nuestro
    nuestra gracias debe vence vencimiento contrato factura entrega reunión empieza importe pago plazo días estimado estimada saludo saludos recordamos recordatorio pedido oferta
    vous nous votre notre pour une dans avec cette est sont pas depuis être leur merci bonjour toute échéance
    contrat facture réunion livraison montant durée mois jours commande paiement loyer cordialement veuillez confirmons envoi
    und für auf mit ist wird werden nicht eine einer einen sie wir ihr ihre unser unsere bitte auch vom zum zur nach durch sind
    über vertrag rechnung lieferung beginnt erfolgt betrag zahlung monate tage bestellung angebot hallo grüße grüßen freundlichen termin
    uma com não pelo pela até às são você nosso nossa obrigado seu sua reunião começa prazo dias proposta prezado prezada cumprimentos atenciosamente fatura encomenda
    het een voor niet naar dat wij uw onze ook tussen deze wordt zijn bij aan met factuur overeenkomst bedrag betaling maanden
    dagen bestelling groet groeten vriendelijke afspraak
    oraz jest że dnia przez nie się dla przy która który proszę umowa umowy faktura kwota miesięcy dni zamówienie dzień dobry cześć pozdrawiam poważaniem prosimy spotkanie
""".split())
# Not "office": "Rinnovo Microsoft Office" is Italian.
_ENGLISH_WORDS = frozenset(
    "the and of for to are were been by with from this that these it not have you your our they their if can shall any please"
    " after before until today tomorrow yesterday visit here there about which would could should".split()
)
# A small word right before a date counts as one of these words too: there it is no part of a name. Not "9 am 07/03/2026", and
# not "al" (Mobile, AL).
_BEFORE_DATE = re.compile(
    r"(?<!\d)(?<!\d )\b(?:il|dal|entro|fino|le|du|avant|el|del|antes|am|ab|vom|bis|em|op|od|do|dnia)\s+(?=\d{1,2}[/-]\d{1,2}[/-]\d)"
)
# What a mail's header adds in front of its text: labels, in English whatever the mail is written in, names and addresses.
# Of the subject, only the label goes.
# Bounded, so that a long run of blank lines or of letters without a space takes no longer than other text.
_MAIL_HEADER = re.compile(
    r"^[^\w\n]{0,9}(?:(?:from|sent|to|cc|bcc|date)[ \t]*:.*$|subject[ \t]*:)|[^\s@]{1,64}@\S+", re.IGNORECASE | re.MULTILINE
)
# In English and in each language read as day first here.
_HEADER_LABEL = re.compile(
    r"[^\w\n]{0,9}(?:(?P<subject>subject|oggetto|betreff|objet|asunto|assunto|onderwerp|temat|тема|الموضوع|موضوع|विषय|বিষয়)"
    r"|(?P<sender>from|da|von|de|van|od|от|من|منجانب|प्रेषक|প্রেরক)|sent|to|cc|bcc|date|inviato|data|a|gesendet"
    r"|datum|an|envoyé|à|enviado(?: el)?|enviada em|fecha|para|verzonden|aan|wysłano|do|отправлено|дата|кому|копия"
    r"|تم الإرسال|تاريخ الإرسال|التاريخ|إلى|بھیجا گیا|بنام|भेजा गया|दिनांक|प्रति|প্রেরিত|তারিখ|প্রাপক)\s*:(?P<value>.*)", re.IGNORECASE | re.DOTALL,
)
# Any other line of a mail's header ("Reply-To:", "Importance:"): it counts only between two of the lines above.
_OTHER_LABEL = re.compile(r"[^\w\n]{0,9}(?P<subject>)[^\W\d_][\w-]{0,30}(?: [\w-]{1,30}){0,2}\s*:(?P<value>.*)", re.DOTALL)
# The line above a quoted mail, which may be broken once: "On 08/26/2026 10:00 AM, John Smith <john@example.com> wrote:". The date
# stands at its start, after a weekday at most, and no whole sentence in it. In some languages Gmail begins with the weekday and may
# end with the address.
_WROTE = r"\b(?:wrote|ha scritto|schrieb|a écrit|escribió|escreveu|schreef|geschreven|napisał|napisała|pisze|كتب)\b"
_NO_SMALL_LETTER = r"(?-i:[^\W\d_a-zß-ÿа-яё])"
_QUOTED_BY = re.compile(
    r"^[^\w\n]{0,9}(?:on|il|am|le|el|em|op|w dniu|dnia|في)\b(?:[^\w\n]{1,5}[^\W\d_]{1,20}){0,2}[^\w\n]{1,5}\d"
    r"(?:(?![^\W\d_]{3}[.!?]\s)[^\n]){0,300}(?:(?<![.!?])(?<![.!?]\s)(?<![.!?]\s\s)\n[^\n]{0,100})?"
    + _WROTE + r"[^\n]{0,100}(?:\n[^\n]{0,100})??:[ \t]*$"
    r"|^[^\w\n]{0,9}(?P<gmail>пн|вт|ср|чт|пт|сб|вс|सोम|मंगल|बुध|गुरु|शुक्र|शनि|रवि|সোম|মঙ্গল|বুধ|বৃহস্পতি|শুক্র|শনি|রবি|پیر|منگل|بدھ|جمعرات|جمعہ|ہفتہ|اتوار"
    r"|pon|wt|śr|czw|pt|sob|niedz)\.?[,،] \d[^\n]{0,80}\d:\d\d[^\n]{0,200}(?:,|\s" + _NO_SMALL_LETTER
    + r"[^\s<]{0,60})\s{1,3}<[^\n]{0,200}@[^\n]{0,200}:[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
# There the address stands right before "wrote", or nothing but a name between the day or time and it; in some languages the name
# follows. "On 08/26/2026 the board wrote:" and "On 08/26/2026 I wrote to john@example.com:" are the document's own lines.
_NAME = r"[\"'“]?(?!(?:I|We|The|Il|Der|El)\s)" + _NO_SMALL_LETTER
_BY_AN_AUTHOR = re.compile(
    r"@\S*\s+(?:het volgende\s+)?" + _WROTE + r"(?:\(a\))?\s?:"
    + r"|(?:\d|\d\s?[AaPp]\.?[Mm]\.?),?\s+(?:heeft\s+)?" + _NAME + r"[\w.'’-]*[\"'”]?,?\s+(?:" + _NO_SMALL_LETTER
    + r"[\w.'’-]*[\"'”]?,?\s+){0,4}(?:het volgende\s+)?" + _WROTE + r"(?:\(a\))?\s?:"
    + r"|(?:\d|\d Uhr|\d\s?[AaPp]\.?[Mm]\.?),?\s+(?:schrieb|schreef)(?:\s[^\n<]{0,100}\s?<\s?\S*@\S*|\s+\S*@\S*|\s+" + _NAME + r"[\w.'’-]*[\"'”]?(?:\s+"
    + _NO_SMALL_LETTER + r"[\w.'’-]*[\"'”]?){0,4})\s?:"
    + r"|كتب\s[^\n]*@\S*:"
)
# A mail's subject or a heading. A mail file has its subject twice: as the title, and as the heading below it.
_TITLE = re.compile(r"^(.{1,300})\n\n(?=# \1$)|^#{1,6} .*$|^[^\w\n]{0,9}subject[ \t]*:.*$", re.IGNORECASE | re.MULTILINE)
# What a document opens with above its own header: nothing, or its title.
_OPENING = re.compile(r"\s*(?:(.{1,300})\n\n(?=# \1$))?(?:#{1,6} .*\s*)*", re.MULTILINE)
# The line a date is in, and its whole sentence: a PDF may break the line right before the date.
_AROUND_A_DATE = (re.compile(r"\n|(?<=[.!?])\s+"), re.compile(r"\n\s*\n|(?<=[.!?])\s+"))
_TOLD_BY_SCRIPT = frozenset({"ar", "bn", "hi", "ru", "ur"})  # day-first languages no name in Latin letters is taken for
# Languages whose own order for such a date is not day first, or not one order.
_NOT_DAY_FIRST = frozenset({"en", "zh", "ja", "ko"})


def _readings(found: re.Match[str]) -> tuple[date | None, date | None]:
    """A year-last date read day first, and read month first; ``None`` for a day the calendar does not have."""
    if not found[1]:
        return None, None
    first, second, year = int(found[1]), int(found[3]), int(found[4])
    if len(found[4]) == 2:
        year += 2000 if year < 69 else 1900  # the century dateparser gives it
    return _calendar_day(year, second, first), _calendar_day(year, first, second)


def _calendar_day(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def writes_day_first(texts: Sequence[str]) -> bool:
    """Whether a document writes the day before the month. A date that reads only one way settles it ("26/08/2026"),
    else the document's language does, when there is text enough to tell it."""
    # Some exports hold a line break as the two characters "\\n".
    text = "\n\n".join(texts).replace("\\n", "\n").replace("\r\n", "\n")
    if not _YEAR_LAST.search(text):
        return False
    # Leaves a mark: a header below it is not what the document opens with.
    own = _QUOTED_BY.sub(lambda line: "\n…\n" if line["gmail"] or _BY_AN_AUTHOR.search(line[0]) else line[0], text)
    own = _without_quoted_headers(own)
    settled = _settled(own)
    if settled is not None:
        return settled
    whole = _MAIL_HEADER.sub("\n", own)
    # A short mail may tell its language by the subject alone. English text with a date of its own needs no title.
    below = _MAIL_HEADER.sub("\n", _TITLE.sub("", own))
    if _YEAR_LAST.search(below) and _lead_over_english(_WORD.findall(below.casefold())) < 0:
        whole = below
    # Below a cover note in English, the text around the dates still tells. The day a quoted mail was sent tells last: a
    # mail program wrote it, not the author of the text above. It is what is left to go by in English, which has no one order.
    return (
        _in_a_day_first_language(whole)
        or any(_in_a_day_first_language("\n".join(part for part in end.split(whole) if _YEAR_LAST.search(part))) for end in _AROUND_A_DATE)
        or bool(_settled(text))
    )


def _without_quoted_headers(text: str) -> str:
    """``text`` without the headers of the mails it quotes: two header lines or more, the sender's among them, blank lines aside. Others may be
    the document's own ("Date: 08/26/2026", "To: warehouse"), and so is a header with nothing but the title above it."""
    lines = text.split("\n")
    opening = text.count("\n", 0, _OPENING.match(text).end())

    def text_from(at: int) -> int:
        while at < len(lines) and not lines[at].strip():
            at += 1
        return at

    kept, start = [], 0
    while start < len(lines):
        fields, end, at, apart, sender = 0, start, start, False, False
        while at < len(lines) and (label := _HEADER_LABEL.match(lines[at]) or (fields and _OTHER_LABEL.match(lines[at]))):
            known, at = label.re is _HEADER_LABEL, at + 1
            sender = sender or bool(known and label["sender"])
            if re.search(r"\w", label["value"]):
                while at < len(lines) and lines[at][:1].isspace() and lines[at].strip() and not _HEADER_LABEL.match(lines[at]):
                    at += 1  # a long address goes on in an indented line
            else:
                # An HTML mail can have a label and its value as two texts. Below an empty subject, though, the mail's text begins:
                # a text that ends as a sentence or a greeting does, or a second text that nothing follows, is the mail's.
                value = text_from(at)
                if value < len(lines) and not _HEADER_LABEL.match(lines[value]) and (
                    not label["subject"]
                    or (lines[value].rstrip()[-1] not in ".!?,;:" and (value == at or (apart and text_from(value + 1) < len(lines))))
                ):
                    at, apart = value + 1, True
            at = text_from(at)
            if known:
                fields, end = fields + 1, at
        end = max(end, start + 1)
        kept += [""] if fields > 1 and sender and start > opening else lines[start:end]
        start = end
    return "\n".join(kept)


def _settled(text: str) -> bool | None:
    """The order the dates that read only one way are in; ``None`` without one, or with both."""
    readings = [_readings(found) for found in _YEAR_LAST.finditer(text)]
    day_first = any(by_day and not by_month for by_day, by_month in readings)
    month_first = any(by_month and not by_day for by_day, by_month in readings)
    return day_first if day_first != month_first else None


def _lead_over_english(words: list[str]) -> int:
    """How many more everyday words of a day-first language there are than of English."""
    return sum(word in _DAY_FIRST_WORDS for word in words) - sum(word in _ENGLISH_WORDS for word in words)


def _in_a_day_first_language(text: str) -> bool:
    from app.modules.parsers.text_splitting import (
        _DETECTION_SAMPLE_CHARS,
        language_confidences,
    )

    sample = text.strip()[:_DETECTION_SAMPLE_CHARS]
    words = _WORD.findall(sample.casefold())
    if sum(map(len, words)) < _LANGUAGE_LETTERS:
        return False
    likely = language_confidences(sample)
    language = next(iter(likely), "en")
    # A language the detector does not know gives every other one 0.
    if language in _NOT_DAY_FIRST or likely[language] <= _LEAD_OVER_ENGLISH * likely.get("en", 0):
        return False
    if language in _TOLD_BY_SCRIPT:
        return True
    before_date = len(_BEFORE_DATE.findall(sample.casefold()))
    more = _lead_over_english(words) + before_date
    if more <= 0:
        return False
    each = [word for word in dict.fromkeys(words) if len(word) > 2][:_WORDS_READ]
    leaning = 0
    for word in each:
        alone = {} if word in _DAY_FIRST_WORDS else language_confidences(word)
        leaning += word in _DAY_FIRST_WORDS or alone.get(language, 0) > alone.get("en", 0)
    if more >= 3:
        return leaning * 3 >= 2 * len(each)
    if before_date > 0:
        return leaning >= _WORDS_OF_LANGUAGE * len(each)
    # "Merci beaucoup San Francisco office" is an English note too: one listed word tells only in a longer text.
    return len(each) >= (5 if more >= 2 else 7) and leaning > _WORDS_OF_LANGUAGE * len(each)


def _day_first_as_iso(found: re.Match[str]) -> str:
    by_day, _ = _readings(found)
    return by_day.isoformat() if by_day else found[0]


def _zone(name: str) -> ZoneInfo:
    return resolve_zone(name) or ZoneInfo("UTC")


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _start_of(year: int, month: int, day: int, tz: ZoneInfo) -> datetime:
    return datetime(year, month, day, tzinfo=tz)


def _add_months(moment: datetime, months: int) -> datetime:
    month = moment.month - 1 + months
    year = moment.year + month // 12
    month = month % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def normalize_temporal(
    kind: EntityKind, surface: str, ctx: NormalizationContext
) -> DateRangeValue | DurationValue | None:
    text = (surface or "").strip()
    if not text:
        return None
    if ctx.day_first:
        text = _YEAR_LAST.sub(_day_first_as_iso, text)
    if kind is EntityKind.DURATION or _DURATION.match(text):
        return _duration(text)
    quarter = _QUARTER.match(text.replace(" ", ""))
    if quarter is None:
        quarter = _QUARTER.match(re.sub(r"\s+", " ", text))
    if quarter:
        return _quarter(int(quarter.group("q")), quarter.group("y"), ctx)
    fiscal = _FISCAL_YEAR.match(text)
    if fiscal:
        year = int(fiscal.group("y"))
        return _year(year + 2000 if year < 100 else year, ctx)
    period = _RELATIVE_PERIOD.match(text)
    if period:
        return _period(period.group("which").casefold(), period.group("unit").casefold(), ctx)
    half = _HALF.match(text)
    if half:
        year = next(g for g in (half.group(n) for n in ("fy", "ap", "y", "y2", "y4")) if g)
        return _half(int(half.group("h") or half.group("h2")), year, ctx)
    numeric = _YEAR_FIRST.match(text) or _DOTTED.match(text)
    if numeric:
        return _day(int(numeric.group("y")), int(numeric.group("m")), int(numeric.group("d")), ctx, anchored=False)
    day_mon_year = _DAY_MON_YEAR.match(text)
    if day_mon_year:
        month = _MONTHS[day_mon_year.group("mon").casefold()]
        return _day(int(day_mon_year.group("y")), month, int(day_mon_year.group("d")), ctx, anchored=False)
    ends = _range_ends(text)
    if ends is not None:
        # Final even when None: dateparser reads "Sep 9 – 11" as 2011-09-09.
        return _range(*ends, kind, ctx)
    iso = _ISO_DATE.match(text)
    if iso:
        return _iso(iso, kind, ctx)
    month_year = _MONTH_YEAR.match(text)
    if month_year:
        return _month(int(month_year.group("y")), _MONTHS[month_year.group("mon").casefold()], ctx)
    month_day = _MONTH_DAY.match(text)
    if month_day:
        year = month_day.group("y")
        month = _MONTHS[month_day.group("mon").casefold()]
        day = int(month_day.group("d"))
        if not year:
            return _year_less_day(month, day, ctx)
        return _day(int(year), month, day, ctx, anchored=False)
    day_month = _DAY_MONTH.match(text)
    if day_month:
        year = day_month.group("y")
        month = _MONTHS[day_month.group("mon").casefold()]
        day = int(day_month.group("d"))
        if not 1 <= day <= 31:
            return None
        if not year:
            return _year_less_day(month, day, ctx)
        return _day(int(year), month, day, ctx, anchored=False)
    if _RELATIVE.match(text):
        return _relative(text, ctx)
    return _dateparser(text, kind, ctx)


def _half(h: int, year_raw: str, ctx: NormalizationContext) -> DateRangeValue:
    year = int(year_raw)
    if year < 100:
        year += 2000
    start = _start_of(year, 1 if h == 1 else 7, 1, _zone(ctx.tz))
    return DateRangeValue(
        start_ms=_ms(start),
        end_ms=_ms(_add_months(start, 6)),
        timex=f"{year}-H{h}",
        granularity="half",
        anchored=True,
        anchor_source="explicit",
    )


def _quarter(q: int, year_raw: str, ctx: NormalizationContext) -> DateRangeValue:
    year = int(year_raw)
    if year < 100:
        year += 2000
    start_month = (q - 1) * 3 + 1
    tz = _zone(ctx.tz)
    start = _start_of(year, start_month, 1, tz)
    end = _add_months(start, 3)
    return DateRangeValue(
        start_ms=_ms(start),
        end_ms=_ms(end),
        timex=f"{year}-Q{q}",
        granularity="quarter",
        anchored=True,
        anchor_source="explicit",
    )


_Part = tuple[int | None, int | None, int | None]


def _date_part(text: str) -> _Part | None:
    """(year, month, day) of one end of a range; any of them may be left out."""
    for pattern in (_MONTH_DAY, _DAY_MONTH, _RANGE_END_DAY, _RANGE_END_MONTH):
        match = pattern.match(text)
        if match:
            groups = match.groupdict()
            year, month, day = groups.get("y"), groups.get("mon"), groups.get("d")
            return (
                int(year) if year else None,
                _MONTHS[month.casefold()] if month else None,
                int(day) if day else None,
            )
    return None


def _skip_spaces(text: str, start: int) -> int:
    end = start
    while end < len(text) and text[end].isspace():
        end += 1
    return end


def _separators(
    text: str, words: tuple[re.Pattern[str], ...], dashes: frozenset[str] = frozenset(),
) -> list[tuple[int, int]]:
    """The ``(start, end)`` of each separator in ``text``, left to right: a dash
    with the spaces around it, or a word with spaces on both sides. What
    ``finditer`` gave for ``(?<!\\s)(?:\\s*[<dashes>]\\s*|\\s+(?:<words>)\\s+)``, in one
    pass: a separator starts only where no space precedes it, so each run of
    spaces is read once, however long, and none is rescanned from its spaces."""
    spans: list[tuple[int, int]] = []
    start = 0
    while start < len(text):
        if start and text[start - 1].isspace():
            start += 1
            continue
        word_start = _skip_spaces(text, start)
        end = None
        if word_start < len(text) and text[word_start] in dashes:
            end = _skip_spaces(text, word_start + 1)
        elif word_start > start:
            for word in words:
                found = word.match(text, word_start)
                if found and found.end() < len(text) and text[found.end()].isspace():
                    end = _skip_spaces(text, found.end())
                    break
        if end is None:
            start += 1
            continue
        spans.append((start, end))
        start = end
    return spans


def _range_ends(text: str) -> tuple[str, str] | None:
    """The two ends of a range, split at the first separator where both read as
    dates and one names a month ("12/25" is a day, not a range). ISO's own hyphens
    just fail to split."""
    text = _FROM.sub("", text)
    between = _BETWEEN.match(text)
    if between:
        text = text[between.end():]
    separators = [*_separators(text, _RANGE_WORDS, _RANGE_DASHES), *(_separators(text, _AND_WORDS) if between else ())]
    for start, end in separators:
        left, right = text[:start], text[end:]
        if _ISO_DATE.match(left) and _ISO_DATE.match(right):
            return left, right
        first, last = _date_part(left), _date_part(right)
        if first and last and (first[1] or last[1]):
            return left, right
    return None


def _range(left: str, right: str, kind: EntityKind, ctx: NormalizationContext) -> DateRangeValue | None:
    """A range whose ends fill each other's gaps: a bare day takes the other
    end's month, a missing year the other end's year. A range that runs
    backwards across a month wrap moves the borrowed year ("Dec 28 – Jan 3, 2026");
    any other backwards range is no range."""
    if _ISO_DATE.match(left):
        return _iso_interval(left, right, kind, ctx)
    first, last = _date_part(left), _date_part(right)
    if first is None or last is None:
        return None
    (year1, month1, day1), (year2, month2, day2) = first, last
    if (day1 is None) != (day2 is None):
        return None
    month1, month2 = month1 or month2, month2 or month1
    if month1 is None or month2 is None:
        return None
    backwards = (month1, day1 or 1) > (month2, day2 or 1)
    anchor_source = "explicit"
    if year1 is None and year2 is None:
        wraps = backwards and month1 != month2
        # The end must exist too: "Feb 28 - Feb 29" anchors to a leap year.
        year1 = _nearest_year(month1, day1 or 1, ctx, lambda year: _is_day(year + wraps, month2, day2 or 1))
        if year1 is None:
            return _unanchored_range(month1, day1, month2, day2)
        # A range that wraps the year ("Dec 28 - Jan 3") ends in the next one.
        year2 = year1 + 1 if backwards and month1 != month2 else year1
        anchor_source = "record"
    if year1 is None:
        year1 = year2 - 1 if backwards and month1 != month2 else year2
    elif year2 is None:
        year2 = year1 + 1 if backwards and month1 != month2 else year1
    if day1 is None or day2 is None:
        first_value, last_value = _month(year1, month1, ctx), _month(year2, month2, ctx)
    else:
        first_value, last_value = _day(year1, month1, day1, ctx, anchored=False), _day(year2, month2, day2, ctx, anchored=False)
    if first_value is None or last_value is None or last_value.end_ms <= first_value.start_ms:
        return None
    return DateRangeValue(
        start_ms=first_value.start_ms,
        end_ms=last_value.end_ms,
        timex=f"{first_value.timex}/{last_value.timex}",
        granularity=first_value.granularity,
        anchored=True,
        anchor_source=anchor_source,
    )


def _year_less_day(month: int, day: int, ctx: NormalizationContext) -> DateRangeValue:
    """A day written without a year: in the year nearest the reference when ``ctx``
    anchors years and one fits, otherwise kept unresolved as before."""
    year = _nearest_year(month, day, ctx)
    anchored = _day(year, month, day, ctx, anchored=True) if year is not None else None
    return anchored or DateRangeValue(timex=f"XXXX-{month:02d}-{day:02d}", ambiguous=True, granularity="day")


def _nearest_year(
    month: int, day: int, ctx: NormalizationContext, fits: Callable[[int], bool] = lambda _year: True,
) -> int | None:
    """The year that puts ``month``/``day`` nearest the reference day, in the record's
    time zone, among the years ``fits`` accepts; a tie goes to the past. None when years
    are not anchored, there is no reference, or no nearby year has the day (Feb 29)."""
    if not ctx.anchor_years or not ctx.reference_time_ms:
        return None
    reference = _base(ctx, _zone(ctx.tz))[0].date()
    found: list[tuple[int, date]] = []
    for year in (reference.year - 1, reference.year, reference.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if fits(year):
            found.append((abs((candidate - reference).days), candidate))
    return min(found)[1].year if found else None


def _is_day(year: int, month: int, day: int) -> bool:
    return 1 <= day <= calendar.monthrange(year, month)[1]


def _unanchored_range(month1: int, day1: int | None, month2: int, day2: int | None) -> DateRangeValue | None:
    """A range with no year, kept as TIMEX like a single date with no year. It may
    wrap the year ("Dec 28 – Jan 3"), but not run backwards within a month."""
    if month1 == month2 and (day1 or 1) > (day2 or 1):
        return None
    if day1 is None or day2 is None:
        return DateRangeValue(timex=f"XXXX-{month1:02d}/XXXX-{month2:02d}", ambiguous=True, granularity="month")
    # A leap year, so "Feb 29" stays possible.
    if not (1 <= day1 <= calendar.monthrange(2000, month1)[1] and 1 <= day2 <= calendar.monthrange(2000, month2)[1]):
        return None
    return DateRangeValue(
        timex=f"XXXX-{month1:02d}-{day1:02d}/XXXX-{month2:02d}-{day2:02d}", ambiguous=True, granularity="day",
    )


def _iso_interval(left: str, right: str, kind: EntityKind, ctx: NormalizationContext) -> DateRangeValue | None:
    """ISO 8601 ``start/end``; a date-only end covers that whole day."""
    first_match, last_match = _ISO_DATE.match(left.strip()), _ISO_DATE.match(right.strip())
    if first_match is None or last_match is None:
        return None
    first, last = _iso(first_match, kind, ctx), _iso(last_match, kind, ctx)
    if first is None or last is None or last.end_ms <= first.start_ms:
        return None
    minute = "minute" in (first.granularity, last.granularity)
    return DateRangeValue(
        start_ms=first.start_ms,
        end_ms=last.end_ms,
        timex=f"{first.timex}/{last.timex}",
        granularity="minute" if minute else "day",
        anchored=True,
        anchor_source="explicit",
    )


def _offset(raw: str | None) -> timezone | None:
    if not raw:
        return None
    if raw == "Z":
        return UTC
    sign = -1 if raw[0] == "-" else 1
    digits = raw[1:].replace(":", "")
    return timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:])))


def _iso(match: re.Match[str], kind: EntityKind, ctx: NormalizationContext) -> DateRangeValue | None:
    year, month, day = int(match.group("y")), int(match.group("m")), int(match.group("d"))
    hour, minute = match.group("H"), match.group("M")
    if hour is not None:
        try:
            start = datetime(
                year, month, day, int(hour), int(minute),
                tzinfo=_offset(match.group("off")) or _zone(ctx.tz),
            )
        except ValueError:
            return None
        end = start + timedelta(minutes=1)
        return DateRangeValue(
            start_ms=_ms(start),
            end_ms=_ms(end),
            timex=start.strftime("%Y-%m-%dT%H:%M"),
            granularity="minute",
            anchored=True,
            anchor_source="explicit",
        )
    return _day(year, month, day, ctx, anchored=False, kind=kind)


def _year(year: int, ctx: NormalizationContext) -> DateRangeValue:
    tz = _zone(ctx.tz)
    return DateRangeValue(
        start_ms=_ms(_start_of(year, 1, 1, tz)),
        end_ms=_ms(_start_of(year + 1, 1, 1, tz)),
        timex=f"{year}",
        granularity="year",
        anchored=True,
        anchor_source="explicit",
    )


def _base(ctx: NormalizationContext, tz: ZoneInfo) -> tuple[datetime, str]:
    if ctx.reference_time_ms:
        return datetime.fromtimestamp(ctx.reference_time_ms / 1000, tz=UTC).astimezone(tz), "record"
    return datetime.now(tz), "now"


def _period(which: str, unit: str, ctx: NormalizationContext) -> DateRangeValue:
    """'last week' is the whole previous week, not one day of it."""
    tz = _zone(ctx.tz)
    base, source = _base(ctx, tz)
    step = {"next": 1, "last": -1, "this": 0}[which]
    if unit == "week":
        monday = _start_of(base.year, base.month, base.day, tz) - timedelta(days=base.weekday())
        start = monday + timedelta(weeks=step)
        end = start + timedelta(weeks=1)
        iso_year, iso_week, _ = start.isocalendar()
        timex = f"{iso_year}-W{iso_week:02d}"
    elif unit == "year":
        start = _start_of(base.year + step, 1, 1, tz)
        end = _start_of(base.year + step + 1, 1, 1, tz)
        timex = f"{start.year}"
    else:
        months = 3 if unit == "quarter" else 1
        first = (base.month - 1) // months * months + 1
        start = _add_months(_start_of(base.year, first, 1, tz), step * months)
        end = _add_months(start, months)
        timex = f"{start.year}-Q{(start.month - 1) // 3 + 1}" if unit == "quarter" else f"{start.year}-{start.month:02d}"
    return DateRangeValue(
        start_ms=_ms(start),
        end_ms=_ms(end),
        timex=timex,
        granularity=unit,  # type: ignore[arg-type]
        anchored=True,
        anchor_source=source,
    )


def _month(year: int, month: int, ctx: NormalizationContext) -> DateRangeValue:
    tz = _zone(ctx.tz)
    start = _start_of(year, month, 1, tz)
    end = _add_months(start, 1)
    return DateRangeValue(
        start_ms=_ms(start),
        end_ms=_ms(end),
        timex=f"{year}-{month:02d}",
        granularity="month",
        anchored=True,
        anchor_source="explicit",
    )


def _day(
    year: int, month: int, day: int, ctx: NormalizationContext, *, anchored: bool, kind: EntityKind = EntityKind.DATE,
) -> DateRangeValue | None:
    tz = _zone(ctx.tz)
    try:
        start = _start_of(year, month, day, tz)
    except ValueError:
        return None
    end = start + timedelta(days=1)
    return DateRangeValue(
        start_ms=_ms(start),
        end_ms=_ms(end),
        timex=f"{year:04d}-{month:02d}-{day:02d}",
        granularity="day" if kind is not EntityKind.DATE_TIME else "minute",
        anchored=anchored,
        anchor_source="explicit" if not anchored else "record",
    )


_DURATION_UNITS = {
    "ms": "millisecond", "msec": "millisecond", "msecs": "millisecond",
    "milliseconds": "millisecond", "millisecond": "millisecond",
    "sec": "second", "secs": "second", "min": "minute", "mins": "minute", "hr": "hour", "hrs": "hour",
}


def _plain(number: float) -> str:
    return f"{number:.6f}".rstrip("0").rstrip(".")


def _duration(text: str) -> DurationValue | None:
    match = _DURATION.match(text.strip())
    if not match:
        return None
    # Decimal, so "1.1 hours" is 3960 seconds, not 3960.0000000000005: a filter
    # ending at 3960 must take it in.
    written = Decimal(match.group("n"))
    amount = float(written)
    unit = _DURATION_UNITS.get(match.group("u").casefold(), match.group("u").casefold().rstrip("s"))
    if unit == "millisecond":
        # ISO 8601 has no millisecond designator: fractional seconds.
        seconds = float(written / 1000)
        return DurationValue(iso=f"PT{_plain(seconds)}S", seconds=seconds, approx=False)
    seconds_map = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}
    if unit in seconds_map:
        seconds = float(written * seconds_map[unit])
        iso_unit = {"second": "S", "minute": "M", "hour": "H", "day": "D", "week": "W"}[unit]
        prefix = "PT" if unit in {"second", "minute", "hour"} else "P"
        number = int(amount) if amount == int(amount) else amount
        return DurationValue(iso=f"{prefix}{number}{iso_unit}", seconds=seconds, approx=False)
    # Months and years are calendar-relative; do not pretend they are exact seconds.
    iso = f"P{int(amount) if amount == int(amount) else amount}{'M' if unit == 'month' else 'Y'}"
    return DurationValue(iso=iso, seconds=None, approx=True)


_WEEKDAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}


def _relative(text: str, ctx: NormalizationContext) -> DateRangeValue | None:
    parts = text.casefold().split()
    if len(parts) == 2 and parts[0] in {"next", "last", "this"} and parts[1] in _WEEKDAYS:
        return _weekday(parts[0], _WEEKDAYS[parts[1]], ctx)
    parsed = _dateparser(text, EntityKind.DATE, ctx)
    if parsed is None or parsed.start_ms is None:
        return None
    parsed.anchored = True
    parsed.anchor_source = "record" if ctx.reference_time_ms else "now"
    return parsed


def _weekday(which: str, weekday: int, ctx: NormalizationContext) -> DateRangeValue:
    tz = _zone(ctx.tz)
    if ctx.reference_time_ms:
        base = datetime.fromtimestamp(ctx.reference_time_ms / 1000, tz=UTC).astimezone(tz)
        source = "record"
    else:
        base = datetime.now(tz)
        source = "now"
    start = _start_of(base.year, base.month, base.day, tz)
    delta = (weekday - start.weekday()) % 7
    if which == "next":
        delta = 7 if delta == 0 else delta
    elif which == "last":
        delta = -7 if delta == 0 else delta - 7
    start = start + timedelta(days=delta)
    end = start + timedelta(days=1)
    return DateRangeValue(
        start_ms=_ms(start),
        end_ms=_ms(end),
        timex=start.strftime("%Y-%m-%d"),
        granularity="day",
        anchored=True,
        anchor_source=source,
    )


_DATEPARSER_SETTINGS = {
    "RETURN_AS_TIMEZONE_AWARE": False,
    "STRICT_PARSING": True,
    "PREFER_DATES_FROM": "current_period",
}
_DATEPARSER_LOCK = threading.Lock()


@lru_cache(maxsize=1)
def _dateparser_engine() -> tuple[DateDataParser, Settings]:
    """One parser for every reference time. dateparser keys its per-locale word
    and regex caches on the whole settings, so a base passed in the settings
    rebuilt them, and registered new settings, for every record. The base is set
    on the shared settings under the lock instead: no dateparser cache reads it."""
    from dateparser.conf import settings
    from dateparser.date import DateDataParser

    shared = settings.replace(mod_settings=dict(_DATEPARSER_SETTINGS), **_DATEPARSER_SETTINGS)
    return DateDataParser(settings=shared), shared


def _parse_date_uncached(text: str, base: datetime) -> datetime | None:
    parser, shared = _dateparser_engine()
    with _DATEPARSER_LOCK:
        shared.RELATIVE_BASE = base
        data = parser.get_date_data(text)
    return data["date_obj"] if data else None


# Only a fixed reference time is memoized: without one the base is "now", which never repeats.
_parse_date = lru_cache(maxsize=4096)(_parse_date_uncached)


def _dateparser(text: str, kind: EntityKind, ctx: NormalizationContext) -> DateRangeValue | None:
    try:
        import dateparser  # noqa: F401
    except ImportError:
        return None
    tz = _zone(ctx.tz)
    if ctx.reference_time_ms:
        base = datetime.fromtimestamp(ctx.reference_time_ms / 1000, tz=UTC).astimezone(tz)
        parsed = _parse_date(text, base.replace(tzinfo=None))
    else:
        base = datetime.now(tz)
        parsed = _parse_date_uncached(text, base.replace(tzinfo=None))
    if parsed is None:
        return None
    start = parsed.replace(tzinfo=tz)
    if kind is EntityKind.DATE_TIME or (parsed.hour or parsed.minute):
        end = start + timedelta(minutes=1)
        granularity = "minute"
    else:
        start = start.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        granularity = "day"
    return DateRangeValue(
        start_ms=_ms(start),
        end_ms=_ms(end),
        timex=start.isoformat(),
        granularity=granularity,  # type: ignore[arg-type]
        anchored=True,
        anchor_source="record" if ctx.reference_time_ms else "now",
    )
