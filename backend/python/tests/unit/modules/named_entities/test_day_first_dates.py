"""A date written in numbers is read in the order the document writes its dates."""

from __future__ import annotations

import pytest

from app.models.blocks import Block, BlockType, DataFormat
from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.extractor import (
    NamedEntityExtractor,
    NamedEntityRequest,
)
from app.modules.named_entities.normalizers.dates import (
    NormalizationContext,
    normalize_temporal,
    writes_day_first,
)
from tests.support.cpu_budget import thread_cpu

pytest.importorskip("dateparser")

ITALIAN = "Il presente contratto di fornitura decorre dal 07/03/2026 e ha durata di dodici mesi, salvo disdetta scritta."
ENGLISH = "This supply agreement starts on 07/03/2026 and stays in force for twelve months unless either party ends it."


@pytest.mark.parametrize(("texts", "expected"), [
    ([ITALIAN], True),
    ([ENGLISH], False),
    ([ENGLISH, "Signed on 26/08/2026."], True),  # its own dates settle it before its language does
    ([ITALIAN, "Consegna 08/26/2026."], False),
    ([ITALIAN, "Rif. 26/08/2026, invoice 08/26/2026."], True),  # they disagree, so the language does
    (["Il contratto decorre dal 7 marzo 2026."], False),  # nothing to settle
    ([ENGLISH, "Sort code 12-34-56."], False),  # not a date
    ([ENGLISH, "Lot 31/02/2026, lot 26/00/2026."], False),  # days no calendar has settle nothing
    (["Il contratto n.07/03/2026 è valido per dodici mesi dalla firma delle parti."], True),
    ([ITALIAN, "Periodo 2026-03-26/2026-04-01."], True),  # an ISO interval holds no year-last date
    (["Periodo 07/03/2026-26/08/2026"], True),  # both ends of a compact range count
    (["Period 07/03/2026-08/26/2026"], False),
    ([" " * 3000 + ITALIAN], True),
    (["Due date: 07/03/2026"], False),  # too short for its language to be told
    (["Expires 07/03/2026"], False),
    (["Maria Rossi, start date 07/03/2026"], False),  # an English line with foreign names in it
    (["Notes from 07/03/2026 call with Giulia Bianchi"], False),
    (["The San Francisco office opens on 07/03/2026."], False),
    (["Minutes 07/03/2026 San Francisco office"], False),
    (["LOS ANGELES OFFICE OPENS 07/03/2026"], False),
    (["los angeles office opens 07/03/2026"], False),
    (["Visit the san francisco office on 07/03/2026."], False),
    (["the office in san francisco opens on 07/03/2026 for visitors and staff."], False),
    (["santa monica office hours 07/03/2026"], False),
    (["The pizza and pasta order is due 07/03/2026."], False),
    (["Peoria IL, Moline IL, Aurora IL branch hours 07/03/2026"], False),  # "il" is no Italian word here
    (["vincenzo della valle interview 07/03/2026"], False),
    (["auf wiedersehen party 07/03/2026"], False),  # a title in another language
    (["entre nous boutique opens 07/03/2026"], False),
    (["ciao bella pizzeria opens 07/03/2026"], False),
    # Three or four words and a date are too little to tell a mail from an English note with a foreign name in it.
    (["bonjour paris tour 07/03/2026"], False),
    (["Ciao San Francisco office 07/03/2026"], False),
    # One word of another language tells only in a longer text.
    (["Hallo zusammen San Francisco office 07/03/2026"], False),
    (["Merci beaucoup San Francisco office 07/03/2026"], False),
    (["Grazie San Francisco office visit 07/03/2026"], False),
    (["Merci beaucoup San Francisco office visit tomorrow 07/03/2026"], False),
    (["San Francisco office: merci beaucoup 07/03/2026 visit tomorrow"], False),
    (["bonjour merci San Francisco office visit 07/03/2026"], False),
    (["Merci, cordialement. San Francisco. 07/03/2026"], False),
    (["Rinnovo licenza Microsoft Office: contratto in scadenza il 07/03/2026, cordiali saluti"], True),
    (["Rinnovo Microsoft Office il 07/03/2026."], True),
    (["Die Office-Lizenz läuft am 07/03/2026 ab."], True),
    (["Che Guevara talk San Francisco 07/03/2026"], False),
    (["Una Mas menu 07/03/2026 San Francisco"], False),
    (["Con Edison invoice due 07/03/2026 San Francisco"], False),
    (["Pourriez-vous confirmer la date du 07/03/2026 ?"], True),
    (["Der Termin findet am 07/03/2026 statt."], True),
    (["Come visit San Francisco office 07/03/2026"], False),
    (["Non-profit San Francisco office opens 07/03/2026"], False),
    (["une femme premiere 07/03/2026"], False),
    (["Ciao, ci vediamo 07/03/2026 in ufficio. A presto."], False),
    (["standup 9 am 07/03/2026 san francisco"], False),  # "am" is German only when no hour is before it
    (["mobile al 07/03/2026 pensacola 07/04/2026"], False),
    (["Please forward the fattura and the contratto to our Milan team before 07/03/2026."], False),
    (["san diego padres tickets 07/03/2026 costa mesa clinic visit santa barbara wine tour rio de janeiro flight"], False),
    (["계약 시작일은 07/03/2026 입니다. 양 당사자가 서명합니다."], False),  # a language the detector does not know
    (["Il contratto decorre dal 07/03/2026."], True),  # one short sentence is enough
    (["il pagamento della fattura scade il 07/03/2026"], True),
    (["Le contrat commence le 07/03/2026."], True),
    (["Bonjour, veuillez trouver ci-joint la facture. Cordialement. 07/03/2026"], True),  # "facture" alone looks English
    (["Veuillez répondre avant le 07/03/2026."], True),  # told by the word before the date
    (["Il treno parte il 07/03/2026 a mezzogiorno."], True),
    (["Der Zug fährt am 07/03/2026 um zwölf."], True),
    (["La data di inizio è il 07/03/2026."], True),
    (["Wir informieren Sie, dass der Dienst ab dem 07/03/2026 wegen Wartung unterbrochen wird."], True),
    (["Het contract begint op 07/03/2026 en duurt twaalf maanden."], True),
    (["Estimado cliente, le recordamos que debe responder antes del 07/03/2026. Un saludo"], True),
    (["Geachte klant, wij herinneren u eraan om vóór 07/03/2026 te antwoorden. Met vriendelijke groet"], True),
    (["Caro cliente, la merce arriva il 07/03/2026 presso la nostra sede. Grazie."], True),
    (["Die Lieferung erfolgt voraussichtlich am 07/03/2026."], True),
    (["Der Vertrag beginnt am 07/03/2026."], True),
    (["Scadenza 07/03/2026"], False),  # one word is too little to tell
    (["Договор начинается 07/03/2026 года"], True),  # its script tells it
    (["El contrato empieza el 07/03/2026."], True),
    (["The contract starts on 07/03/2026."], False),
    ([], False),
])
def test_the_order_a_document_writes_its_dates_in(texts: list[str], expected: bool) -> None:
    assert writes_day_first(texts) is expected


@pytest.mark.parametrize(("surface", "day"), [
    ("07/03/2026", "2026-03-07"),
    ("7/3/26", "2026-03-07"),
    ("07-03-2026", "2026-03-07"),
    ("07/03/2026 14:30", "2026-03-07"),
    ("26/08/2026", "2026-08-26"),
    ("26/08/09", "2009-08-26"),
    ("08/26/2026", "2026-08-26"),  # no day-first reading
    ("08/26/09", "2009-08-26"),
    ("09/18/09", "2009-09-18"),
    ("09/18-09", "2009-09-18"),
    ("2026-3-7", "2026-03-07"),  # year first stays year first
    ("2026-03-07.", "2026-03-07"),
    ("2026-03-07 UTC", "2026-03-07"),
    ("2026/03/07 14:30", "2026-03-07"),
    ("2026-03-07", "2026-03-07"),
    ("March 7, 2026", "2026-03-07"),
    ("7 marzo 2026", "2026-03-07"),
])
def test_a_day_first_document_reads_each_date(surface: str, day: str) -> None:
    value = normalize_temporal(EntityKind.DATE, surface, NormalizationContext(day_first=True))
    assert value is not None and value.timex[:10] == day


_HEADER = "From: records@example.com\nTo: legal@example.com\nSubject: Supply agreement\n"


@pytest.mark.parametrize(("text", "day"), [
    (ITALIAN, "2026-03-07"),
    (ENGLISH, "2026-07-03"),
    ("La riunione è fissata per il 07/03/2026.", "2026-03-07"),
    ("The San Francisco office opens on 07/03/2026.", "2026-07-03"),
    ("Visit the san francisco office on 07/03/2026.", "2026-07-03"),
    ("los angeles office opens 07/03/2026", "2026-07-03"),
    ("Los Angeles office opens 07/03/2026 for visitors.", "2026-07-03"),
    ("Hallo zusammen San Francisco office 07/03/2026", "2026-07-03"),
    ("Grazie mille San Francisco office 07/03/2026", "2026-07-03"),
    ("Merci beaucoup San Francisco office visit tomorrow 07/03/2026", "2026-07-03"),
    (f"{_HEADER}Il presente contratto di fornitura decorre dal 07/03/2026 e ha durata di dodici mesi.", "2026-03-07"),
    (f"{_HEADER}Le contrat commence le 07/03/2026 et reste en vigueur pendant douze mois.", "2026-03-07"),
    (f"{_HEADER}Der Vertrag beginnt am 07/03/2026 und gilt zwölf Monate.", "2026-03-07"),
    ("**From:** Marco Rossi\n**To:** Anna Bianchi\n**Subject:** Riunione\nCiao Anna, confermo la riunione del 07/03/2026.", "2026-03-07"),
    ("From: Marco Rossi\nTo: Anna Bianchi\nSubject: Meeting\nHi Anna, the meeting is on 07/03/2026 at 10.", "2026-07-03"),
    ("From: Marco Rossi\nTo: Anna Bianchi\nSubject: Notre Dame vs Stanford 07/03/2026", "2026-07-03"),
    ("From: Marco Rossi\nTo: Anna Bianchi\nSubject: Riunione del 07/03/2026\nCiao Anna, confermo.", "2026-03-07"),
    ("From: Marco Rossi\nTo: Anna Bianchi\nSubject: Contratto di fornitura e scadenza pagamento\nOk per il 07/03/2026, grazie.", "2026-03-07"),
    ("From: Marco Rossi\nTo: Anna Bianchi\nSubject: Contratto di fornitura e scadenza pagamento del 07/03/2026\nHi Anna, the meeting is on 07/03/2026 at 10.", "2026-07-03"),
    ("Contratto di fornitura e scadenza pagamento\n\n# Contratto di fornitura e scadenza pagamento\n**From:** marco@example.com\n\n**To:** anna@example.com\n\nOk per il 07/03/2026, grazie.", "2026-03-07"),
    ("Contratto di fornitura e scadenza pagamento\n\n# Contratto di fornitura e scadenza pagamento\n**From:** marco@example.com\n\n**To:** anna@example.com\n\nHi Anna, the meeting is on 07/03/2026 at 10.", "2026-07-03"),
    ("# Contratto di fornitura e scadenza pagamento\nHi Anna, the meeting is on 07/03/2026 at 10.", "2026-07-03"),
    ("Il contratto di fornitura decorre dal 07/03-2026 e dura un anno.", "2026-03-07"),
    ("The supply agreement starts on 07/03-2026 and lasts for a year.", "2026-07-03"),
    ("Subject: Contratto di fornitura e scadenza pagamento\nHi Anna, the meeting is on 07/03/2026 at 10.", "2026-07-03"),
    (_HEADER.replace("\n", "\\n") + "Il contratto di fornitura decorre dal 07/03/2026 e dura un anno.", "2026-03-07"),
    ("Please see the attached agreement.\nIl contratto di fornitura decorre\ndal 07/03/2026\ne ha durata di dodici mesi.", "2026-03-07"),
    ("Please see the attached agreement.\nLe contrat commence le 07/03/2026 et reste en vigueur pendant douze mois.", "2026-03-07"),
    ("Please see the attached agreement. Der Vertrag beginnt am 07/03/2026 und gilt zwölf Monate.", "2026-03-07"),
    (f"{'Please route this agreement to the legal department. ' * 45}\nIl contratto di fornitura decorre dal 07/03/2026.", "2026-03-07"),
    ("Met Gala tickets 07/03/2026 San Francisco", "2026-07-03"),
    ("The vendor sent contratto, fattura and pagamento on 07/03/2026.", "2026-07-03"),
    ("Le contrat commence le 07/03/2026.", "2026-03-07"),
    ("Veuillez répondre avant le 07/03/2026.", "2026-03-07"),
    ("Bonjour, veuillez trouver ci-joint la facture. Cordialement. 07/03/2026", "2026-03-07"),
    ("Ciao, ti scrivo per confermare l'appuntamento del 07/03/2026. A presto.", "2026-03-07"),
    ("Nous confirmons la date. Cordialement. 07/03/2026", "2026-03-07"),
    ("Veuillez trouver ci-joint la facture du 07/03/2026.", "2026-03-07"),
    ("Prezado cliente, o pagamento vence em 07/03/2026.", "2026-03-07"),
    ("Hallo, ik schrijf je om de afspraak te bevestigen. Tot snel. 07/03/2026", "2026-03-07"),
    ("El tren sale el 07/03/2026 al mediodía.", "2026-03-07"),
    ("La data di inizio è il 07/03/2026.", "2026-03-07"),
    ("Nous vous informons que le service sera interrompu à partir du 07/03/2026 pour maintenance.", "2026-03-07"),
    ("Estimado cliente, le recordamos que debe responder antes del 07/03/2026. Un saludo", "2026-03-07"),
    ("Bonjour, merci pour votre demande. Vous trouverez ci-joint notre devis. Nous restons à votre disposition pour toute"
     " question. Cordialement. Date d'envoi: 07/03/2026", "2026-03-07"),
    ("계약 시작일은 07/03/2026 입니다. 양 당사자가 서명합니다.", "2026-07-03"),
])
async def test_extraction_reads_the_documents_order(text: str, day: str) -> None:
    block = Block(id="b0", index=0, type=BlockType.TEXT, format=DataFormat.TXT, data=text)
    extraction = await NamedEntityExtractor().extract(NamedEntityRequest(blocks=[block]))
    assert [e.value.timex[:10] for e in extraction.entities if e.kind is EntityKind.DATE] == [day]


@pytest.mark.parametrize(("text", "day"), [
    ("Ciao Anna, confermo la riunione del 07/03/2026.\n\nFrom: John Smith\nSent: 08/26/2026 10:00\nTo: Marco Rossi\nSubject: Meeting\n\nPlease confirm.", "2026-03-07"),
    ("Hi Anna, the meeting is on 07/03/2026.\n\nFrom: John Smith\nSent: 08/26/2026 10:00\nTo: Marco Rossi\nSubject: Meeting\n\nPlease confirm.", "2026-07-03"),
    ("The supply agreement starts on 07/03/2026.\nDate: 26/08/2026", "2026-03-07"),
    # One such line alone is the document's own, so it settles the order as any other date does.
    ("Il contratto di fornitura decorre dal 07/03/2026 e prosegue fino alla scadenza.\nDate: 08/26/2026", "2026-07-03"),
])
async def test_a_quoted_mails_header_tells_the_order_last(text: str, day: str) -> None:
    block = Block(id="b0", index=0, type=BlockType.TEXT, format=DataFormat.TXT, data=text)
    extraction = await NamedEntityExtractor().extract(NamedEntityRequest(blocks=[block]))
    assert {e.value.timex[:10] for e in extraction.entities if e.kind is EntityKind.DATE} == {day, "2026-08-26"}


@pytest.mark.parametrize("year", ["00", "26", "68", "69", "99"])
def test_a_short_year_gets_the_same_century_in_either_order(year: str) -> None:
    by_day = normalize_temporal(EntityKind.DATE, f"07/03/{year}", NormalizationContext(day_first=True))
    by_month = normalize_temporal(EntityKind.DATE, f"03/07/{year}", NormalizationContext())
    assert by_day is not None and by_month is not None
    assert (by_day.start_ms, by_day.end_ms) == (by_month.start_ms, by_month.end_ms)


@pytest.mark.parametrize("day_first", [True, False])
def test_an_iso_interval_reads_the_same_in_either_order(day_first: bool) -> None:
    value = normalize_temporal(EntityKind.DATE_RANGE, "2024-01-01/2024-03-31", NormalizationContext(day_first=day_first))
    assert value is not None and value.timex == "2024-01-01/2024-03-31"


@pytest.mark.parametrize("run", ["1/1/1", "1/1/1\n", "1/1/1@", "on a", "on a.", "ср, ", "\n", " \n", "-\n", "-", "a", "@", "a@", "from ", "\n    "])
def test_a_long_run_of_one_thing_takes_no_longer_than_text(run: str) -> None:
    """200,000 of them: well under a second in time that grows with the length, minutes in time that grows with its square."""
    with thread_cpu() as cpu:
        writes_day_first([run * 200_000 + " il 07/03/2026"])
    assert cpu.seconds < 10


@pytest.mark.parametrize("quoted", [
    "On 08/26/2026 10:00 AM, John Smith <john@example.com> wrote:",
    "> On 8/26/2026, John Smith wrote:",
    "On 08/26/2026 10:00 AM, John Smith\n<john@example.com> wrote:",
    "From: John Smith\nSubject: Meeting 08/26/2026",
    "Da: John Smith\nInviato: 08/26/2026 10:00",
    "Von: John Smith\nGesendet: 08/26/2026 10:00",
    "De : John Smith\nEnvoyé : 08/26/2026 10:00",
    "De: John Smith\nEnviado el: 08/26/2026 10:00",
    "De: John Smith\nEnviada em: 08/26/2026 10:00",
    "Van: John Smith\nVerzonden: 08/26/2026 10:00\nAan: Anna Rossi",
    "Od: John Smith\nWysłano: 08/26/2026 10:00\nDo: Anna Rossi",
    "Van: John Smith\nOnderwerp: Meeting 08/26/2026",
    "Od: John Smith\nTemat: Meeting 08/26/2026",
    "Op 08/26/2026 10:00, John Smith schreef:",
    "Op 08/26/2026 om 10:00 schreef John Smith <john@example.com>:",
    "Op 08/26/2026 om 10:00 heeft John Smith het volgende geschreven:",
    "От: John Smith\nОтправлено: 08/26/2026 10:00\nКому: Anna Rossi\nТема: Meeting",
    "**От:**\n\nJohn Smith\n\n**Отправлено:**\n\n08/26/2026 10:00",
    "من: John Smith\nتم الإرسال: 08/26/2026 10:00\nإلى: Anna Rossi",
    "منجانب: John Smith\nبھیجا گیا: 08/26/2026 10:00",
    "प्रेषक: John Smith\nभेजा गया: 08/26/2026 10:00",
    "প্রেরক: John Smith\nপ্রেরিত: 08/26/2026 10:00",
    "ср, 08/26/2026 в 10:00, John Smith <john@example.com> написал:",
    "في 08/26/2026 الساعة 10:00، كتب John Smith <john@example.com>:",
    "ср, 08/26/2026 в 10:00, John Smith\n<john@example.com> написал:",
    "ср, 08/26/2026 г. в 10:00, John Smith <[john@example.com](mailto:john@example.com)>:",
    "सोम, 08/26/2026 को 10:00 बजे John Smith <john@example.com> ने लिखा:",
    "সোম, 08/26/2026 এ 10:00 টায় তারিখে John Smith <john@example.com> লিখেছেন:",
    "پیر، 08/26/2026 کو 10:00 بجے John Smith <john@example.com> نے لکھا:",
    "W dniu 08/26/2026 10:00, John Smith napisał(a):",
    "Am 08/26/2026 um 10:00 schrieb John Smith:",
    "Am 08/26/2026 um 10:00 AM schrieb John Smith:",
    "Am 08/26/2026 um 10:00 schrieb <john@example.com>:",
    "Op 08/26/2026 om 10:00 schreef john@example.com:",
    "Am 08/26/2026 um 10:00 Uhr schrieb Hans von Berg <\nhans@example.com>:",
    "Am 08/26/2026 um 10:00 schrieb John Smith\n<john@example.com>:",
    "On 08/26/2026 at 10:00\u202fAM John Smith wrote:",
    "On 08/26/2026 10:00 AM, John Smith wrote:\r",
    "ср, 08/26/2026 в 10:00, John Smith <john@example.com>:\r",
    "सोम, 08/26/2026 को 10:00 बजे राहुल शर्मा <rahul@example.com> ने लिखा:",
    "সোম, 08/26/2026 এ 10:00 টায় তারিখে রাহুল শর্মা <rahul@example.com> লিখেছেন:",
    "Op wo 08/26/2026 om 10:00 schreef John Smith <john@example.com>:",
    "śr., 08/26/2026 o 10:00 John Smith <john@example.com> napisał(a):",
    "ср, 08/26/2026 в 10:00, <john@example.com>:",
    "On 08/26/2026 at 10:00, john@example.com wrote:",
    "From: John Smith\nTo: Anna Rossi\n  <anna@example.com>\nSent: 08/26/2026 10:00",
    "  From: John Smith\n  Sent: 08/26/2026 10:00",
    "From: John Smith\nSent:\n08/26/2026 10:00",
    "**From:** John Smith\n\n**Sent:**\n\n08/26/2026 10:00 AM\n\n**To:** Anna Rossi",
    "**From:** John Smith\n\n**Sent:**\n\n08/26/2026 10:00 AM",
    "**From:**\n\nJohn Smith\n\n**Date:**\n\n08/26/2026 10:00 AM",
    "**From:**\n\nJohn Smith\n\n**Subject:**\n\nMeeting 08/26/2026",
    "From: John Smith\r\n\r\nSent: 08/26/2026\r\n",
    "From: John Smith\n\xa0\nSent: 08/26/2026",
    "De\xa0: John Smith\nEnvoyé\xa0: 08/26/2026 10:00",
    # Lines of a header this list does not know, before the day it was sent.
    "From: John Smith\nReply-To: john@example.com\nSent: 08/26/2026 10:00 AM",
    "**From:** John Smith\n**Importance:** High\n**Sent:** 08/26/2026 10:00 AM",
    "**From:**\n\nJohn Smith\n\n**Reply-To:**\n\njohn@example.com\n\n**Date:**\n\n08/26/2026 10:00 AM",
    # What the HTML parser makes of a header whose lines stand loose in the body.
    "**From:**\n\nJohn Smith\n\n**Sent:**\n\n08/26/2026 10:00 AM\n\n**To:**\n\nAnna Rossi",
])
def test_the_day_a_quoted_mail_was_sent_does_not_settle_the_reply_above_it(quoted: str) -> None:
    assert writes_day_first([f"Ciao Anna, confermo la riunione del 07/03/2026.\n\n{quoted}\n\nCan we meet?"])


@pytest.mark.parametrize("text", [
    # A whole sentence above the line that names the quoted author, a document that opens with its own header.
    "Il contratto decorre dal 07/03/2026.\n\nIl 08/26/2026 abbiamo firmato il contratto.\nMarco ha scritto:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nIl 08/26/2026 abbiamo firmato il contratto.  \nMarco ha scritto:\n\nVa bene.",
    "From: Marco Rossi\nDate: 08/26/2026\nSubject: Contratto\n\nIl contratto decorre dal 07/03/2026.",
    # A mail file has its subject twice above its own header.
    "Contratto\n\n# Contratto\n\n**From:** Marco Rossi\n\n**Date:** 08/26/2026 10:00 AM\n\nIl contratto decorre dal 07/03/2026.",
    # An empty subject does not take the first line of the text below it.
    "Il contratto decorre dal 07/03/2026.\n\nFrom: John Smith\nSent: 26/08/2026 10:00\nSubject:\n\nConsegna 08/26/2026.",
    "Il contratto decorre dal 07/03/2026.\n\n**From:**\n\nJohn Smith\n\n**Sent:**\n\n26/08/2026\n\n**Subject:**\n\nConsegna 08/26/2026.",
    "Il contratto decorre dal 07/03/2026.\n\n**From:**\n\nJohn Smith\n\n**Sent:**\n\n26/08/2026\n\n**Subject:**\n\nConsegna 08/26/2026.\n\nCan we meet?",
    "Il contratto decorre dal 07/03/2026.\n\n**From:** John Smith\n**Sent:** 26/08/2026\n**Subject:**\nConsegna 08/26/2026.\n\nCan we meet?",
    "Il contratto decorre dal 07/03/2026.\n\nIl 08/26/2026 abbiamo firmato il contratto. Marco ha scritto:\n\nVa bene.",
    # A mail program writes the address or nothing but the name before "wrote", and no words before the date.
    "Il contratto decorre dal 07/03/2026.\n\nOn 08/26/2026, The Board wrote:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nOn 08/26/2026, I wrote:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nOn 08/26/2026 I wrote to john@example.com:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nIl 08/26/2026 Marco ha scritto a john@example.com:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nAm 08/26/2026 schrieb Marco an john@example.com:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nOp 08/26/2026 schreef Marco aan john@example.com:\n\nVa bene.",
    "Contratto\r\n\r\n# Contratto\r\n\r\n**From:** Marco Rossi\r\n\r\n**Date:** 08/26/2026\r\n\r\nIl contratto decorre dal 07/03/2026.",
    "Il contratto decorre dal 07/03/2026.\n\nOn 08/26/2026 contact john@example.com, as Marco wrote:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nср, 08/26/2026 10:00, писать на <john@example.com>:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nOn 08/26/2026 at 10:00 the board wrote:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nOn 08/26/2026, I told Anna that Marco wrote:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nср, 08/26/2026 10:00:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nср, 08/26/2026, доставка:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nOn 08/26/2026 the board wrote:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nIl 08/26/2026 il consiglio ha scritto:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nIl termine è il 08/26/2026 alle 10:00, come Marco ha scritto:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nOn 08/26/2026 I told Anna that Marco wrote:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nср, доставка 08/26/2026 10:00:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nср, 08/26/2026:\n\nVa bene.",
    # Labelled lines without a sender are the document's own.
    "Il contratto decorre dal 07/03/2026.\n\nDate: 08/26/2026\nTo: warehouse",
    "Il contratto decorre dal 07/03/2026.\n\nData: 08/26/2026\nOggetto: consegna",
    # A line that names an address to write to is no line above a quoted mail.
    "Il contratto decorre dal 07/03/2026.\n\nConsegna 08/26/2026, scrivere a ordini@example.com:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nConsegna 08/26/2026, scrivere a <ordini@example.com>:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nConsegna 08/26/2026 <ordini@example.com> a oggi:\n\nVa bene.",
    "Il contratto decorre dal 07/03/2026.\n\nConsegna 08/26/2026 10:00 a <ordini@example.com> oggi:\n\nVa bene.",
    # Nor does a header take a labelled line of the text below it.
    "Il contratto decorre dal 07/03/2026.\n\nFrom: John Smith\nTo: Anna Rossi\n\nConsegna: 08/26/2026",
])
def test_a_date_outside_a_quoted_header_still_settles_the_order(text: str) -> None:
    assert not writes_day_first([text])


def test_a_quoted_header_tells_the_order_of_an_english_reply_whose_language_does_not() -> None:
    reply = "Hi Anna, the meeting is on 07/03/2026."
    assert not writes_day_first([reply])
    assert writes_day_first([f"{reply}\n\nFrom: John Smith\nSent: 26/08/2026 10:00\nTo: Marco Rossi"])
    assert not writes_day_first([f"{reply}\n\nFrom: John Smith\nSent: 08/26/2026 10:00\nTo: Marco Rossi"])


def test_a_header_below_the_line_that_names_the_quoted_author_is_a_quoted_one() -> None:
    quoted = "On 08/20/2026 at 9:00 AM John Smith wrote:\n\nFrom: John Smith\nSent: 08/26/2026 10:00 AM\nTo: Anna Rossi"
    assert writes_day_first([f"{quoted}\n\nCiao Anna, confermo la riunione del 07/03/2026 per il contratto."])


def test_the_subject_of_a_quoted_mail_does_not_tell_the_language_of_the_reply_above_it() -> None:
    subject = "Oggetto: Conferma della riunione per il rinnovo del contratto di fornitura e delle condizioni di pagamento"
    assert not writes_day_first([f"Hi Anna, I confirm the meeting on 07/03/2026.\n\nDa: Marco Rossi\nA: Anna\n{subject}\n\nA presto."])
