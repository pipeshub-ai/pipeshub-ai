"""A Unicode -> Kruti Dev 010 encoder close to the real font's layout (half forms, the i sign before its cluster, the
reph after its syllable, rakar as z, the common conjunct glyphs), so legacy-font detection is tested on what a Kruti
Dev PDF's text layer holds, not on a layer that writes every halant as "~"."""

import re

CONJ = [("क्ष", "{k"), ("त्र", "="), ("ज्ञ", "K"), ("श्र", "J"), ("द्ध", ")"), ("द्व", "}"), ("द्य", "|"),
        ("क्र", "Ø"), ("प्र", "iz"), ("त्त", "Ùk"), ("ह्म", "à"), ("ट्ट", "ê"), ("न्न", "Uu")]
CONS = {"क": "d", "ख": "[k", "ग": "x", "घ": "?k", "ङ": "³", "च": "p", "छ": "N", "ज": "t", "झ": ">", "ञ": "¥",
        "ट": "V", "ठ": "B", "ड": "M", "ढ": "<", "ण": ".k", "त": "r", "थ": "Fk", "द": "n", "ध": "/k", "न": "u",
        "प": "i", "फ": "Q", "ब": "c", "भ": "Hk", "म": "e", "य": ";", "र": "j", "ल": "y", "व": "o", "श": "'k",
        "ष": '"k', "स": "l", "ह": "g", "ळ": "G"}
HALF = {"क": "D", "ख": "[", "ग": "X", "घ": "?", "च": "P", "ज": "T", "ण": ".", "त": "R", "थ": "F", "ध": "/",
        "न": "U", "प": "I", "फ": "¶", "ब": "C", "भ": "H", "म": "E", "य": "¸", "ल": "Y", "व": "O", "श": "'", "ष": '"',
        "स": "L"}
VOW = {"अ": "v", "आ": "vk", "इ": "b", "ई": "bZ", "उ": "m", "ऊ": "Å", "ऋ": "_", "ए": ",", "ऐ": ",s", "ओ": "vks",
       "औ": "vkS"}
MATRA = {"ा": "k", "ी": "h", "ु": "q", "ू": "w", "ृ": "`", "े": "s", "ै": "S", "ो": "ks", "ौ": "kS", "ं": "a",
         "ँ": "¡", "ः": "%", "़": "+"}
NUKTA = {"क़": "क़", "ख़": "ख़", "ग़": "ग़", "ज़": "ज़", "ड़": "ड़", "ढ़": "ढ़", "फ़": "फ़"}
HALANT = "्"
C = "[क-ह]"


def _code_at(s: str, i: int) -> tuple[str, int]:
    """The Kruti code for the text at ``s[i:]`` and how many characters it takes."""
    hit = next(((u, k) for u, k in CONJ if s.startswith(u, i)), None)
    if hit:
        return hit[1], len(hit[0])
    ch = s[i]
    nxt = s[i + 1] if i + 1 < len(s) else ""
    if ch in CONS:
        if nxt == HALANT and i + 2 < len(s) and s[i + 2] == "र":
            return CONS[ch] + "z", 3  # rakar
        if nxt == HALANT and i + 2 < len(s) and re.match(C, s[i + 2]):
            return HALF.get(ch, CONS[ch] + "~"), 2
        if nxt == HALANT:
            return CONS[ch] + "~", 2
        return CONS[ch], 1
    if ch in VOW:
        return VOW[ch], 1
    if ch in MATRA:
        return MATRA[ch], 1
    return {"।": "A", "॥": "AA"}.get(ch, ch), 1


def to_kruti(text: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFC", text)
    for a, b in NUKTA.items():
        s = s.replace(a, b)
    # reph: र् + cluster (+ matras) -> cluster (+ matras) + Z
    s = re.sub(rf"र्((?:{C}़?्)*{C}़?[ािीुूृेैोौ]?[ंँ]?)", r"\1Z", s)
    # i-matra before its cluster
    s = re.sub(rf"((?:{C}़?्)*{C}़?)ि", r"f\1", s)
    out = []
    i = 0
    while i < len(s):
        piece, used = _code_at(s, i)
        out.append(piece)
        i += used
    return "".join(out)


HINDI = [
    "भारत सरकार के वित्त मंत्रालय ने नई अधिसूचना जारी की है।",
    "आवेदन पत्र के साथ पहचान प्रमाण-पत्र की प्रतिलिपि संलग्न करें।",
    "कृपया अपना स्थायी पता और मोबाइल नंबर स्पष्ट अक्षरों में लिखें।",
    "विद्यार्थियों की परीक्षा अगले सप्ताह शुक्रवार से प्रारंभ होगी।",
    "ज़िला अधिकारी ने बाढ़ प्रभावित क्षेत्रों का निरीक्षण किया।",
    "क्षेत्रीय कार्यालय में ग्राहक सेवा केंद्र सुबह दस बजे खुलता है।",
    "श्रमिकों के स्वास्थ्य बीमा हेतु राष्ट्रीय योजना लागू की गई।",
    "उत्तर प्रदेश, मध्य प्रदेश और राजस्थान में वर्षा कम हुई।",
    "कृषि उपज मंडी में गेहूँ का समर्थन मूल्य बढ़ाया गया।",
    "न्यायालय ने याचिका पर अगली सुनवाई की तिथि तय की।",
    "फ़ाइल में ग़लती सुधारने के बाद दोबारा जमा करें।",
    "बच्चों के लिए पुस्तकालय में नई किताबें आई हैं॥",
    "सड़क निर्माण का कार्य तीन महीने में पूरा होगा।",
    "द्वितीय श्रेणी के यात्रियों हेतु अतिरिक्त डिब्बे जोड़े गए।",
    "अस्पताल में आपातकालीन चिकित्सा सुविधा चौबीसों घंटे उपलब्ध है।",
    "संविधान के अनुच्छेद २१ में जीवन का अधिकार दिया गया है।",
    "दुःख की बात है कि पुल की मरम्मत अभी शुरू नहीं हुई।",
    "प्रधानाचार्य ने वार्षिकोत्सव में पुरस्कार वितरित किए।",
    "ऋण की किस्त प्रत्येक माह की पाँच तारीख़ तक जमा करनी होगी।",
    "विज्ञान और प्रौद्योगिकी विभाग ने शोध अनुदान स्वीकृत किया।",
]
