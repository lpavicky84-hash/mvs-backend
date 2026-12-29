"""Conservative, offline help with an explicit step in the learner's last message.

Never evaluate expressions, infer a missing question, or quote free-form student text.
Numbers in replies come only from tightly bounded mathematical tokens.
"""
import math
import re
from fractions import Fraction

_QUESTION = re.compile(r"(?<![a-z0-9])(?:q(?:ues(?:tion)?|s?n)?|sawaa?l|prashn|प्रश्न|सवाल)"
                       r"\s*(?:\.?\s*(?:no\.?|number|संख्या|नंबर))?\s*[#.:–-]?\s*([0-9]{1,3})(?![0-9])")
_PART = re.compile(r"(?:\bpart|भाग|खंड|खण्ड)\s*[:.-]?\s*\(?([a-hकखगघङचछज]|i{1,3}|iv|v|[1-9])\)?(?![a-z0-9\u0900-\u097f])")
_ROOT = re.compile(r"(?:√|\b(?:under\s*)?(?:square\s*)?root(?:\s+of)?(?![a-z])|\bsqrt|वर्गमूल|रूट)"
                   r"\s*(?:\(\s*([0-9]{1,4})\s*\)|([0-9]{1,4}))(?![a-z0-9²³⁴]|[.,][0-9])")
_COMPARE = re.compile(r"\b(?:or|vs|versus|but|ya|par|lekin|instead|rather|difference|wrong|confus\w*|galat|kyu[n]?|why|which|ai|answer|ans|key|compare|sahi|alag|greater|smaller|larger)\b|या|और|जबकि|लेकिन|उत्तर|जवाब|क्यों|सही|अंतर|बड़ा|छोटा|≠")
_MORE = re.compile(r"\b(?:f[ua]rth?er|more|simpl\w*|exact|final|round\w*|decimal\w*|value|approx\w*|solve|a+gey?|likh\w*|kitn\w*)\b|आगे|दशमलव|हल|सरल|कितना|अंतिम|मान|लिख|निकाल")
_PLACES = re.compile(r"\b([1-6]|one|two|three|four|five|six|एक|दो|तीन|चार|पाँच|छह)\s*(?:decimal|दशमलव)")
_VERIFY = re.compile(r"\b(?:ans|answer|right|wrong|correct|th(?:i|ee)k|sahi|galat|confirm|verify|check|nikal\w*)\b|उत्तर|जवाब|सही|गलत|जाँच")
_STEP = re.compile(r"\b(?:step|sum|ans(?:wer)?|solv\w*|solut\w*|numerical|equation|deriv\w*|calcul\w*|workings?|how|why|explain|confus\w*|kyu[n]?|kaise|kese|kasie|sam[a-z]*jh\w*|smjh\w*|galat|nikal\w*)\b|समझ|क्यों|कैसे|निकाल|गलत|उत्तर|जवाब|समीकरण|गणना|हल|सॉल्व")
_PORTAL = re.compile(r"\b(?:link|access|downloa\w*|uploa\w*|submit\w*|pdf|login|available|missing|open|find|kab|kidhar|where|fee\w*|result\w*|revaluation|registration|deadline)\b|डाउनलोड|कहाँ|अपलोड|जमा|फीस|परिणाम|कब")
_BROAD = frozenset(("formula_notes", "practice", "portal_notes", "class_time", "nios_tma",
                    "nios_tma_lessons", "nios_past_papers", "nios_sample", "nios_books",
                    "nios_recheck", "study_gap", "write", "test_find", "homework", "previous",
                    "revision", "numerical", "formula_choose", "official", "expected_result"))
_SPEED = re.compile(r"(?:(?:please|sir|pls|plz|सर|convert|change|बदलें)[, ]+)*"
                    r"([0-9]{1,4}(?:\.[0-9]{1,3})?)\s*(km/?h(?:r)?|kmph|m/s(?:ec)?)"
                    r"\s*(?:(?:convert|into|to|in|ko|se|को|से|=|→)\s*)*"
                    r"(km/?h(?:r)?|kmph|m/s(?:ec)?)(?:\s+(?:mein|me|main|kaise|kare|karen|kru|convert|hoga|karu|please|sir|करें|में|कैसे|बदलें|बदले))*[?.!। ]*")


def reply_preview(body):
    """Push and bell are plain text. Only the doubt thread can typeset equations."""
    if re.search(r"\\(?:[\[(]|(?:[dt]?frac|sqrt|int|sum|lim|prod|partial|times|cdot)\b)"
                 r"|\$\$|\$[^$\n]{1,460}\$(?!\d)", body):
        return "Open My doubts to see the complete solution."
    return body[:120]


def _latest(context):
    entry = next((x for x in reversed(context.get("recent") or ()) if x.get("role") == "student"), None)
    text = entry.get("text") if entry is not None else context.get("question")
    source = context if entry is None else entry
    text = " ".join(str(text or "").casefold().split())
    return text.translate(str.maketrans("०१२३४५६७८९", "0123456789")), bool(source.get("image"))


def relevant(context, row):
    """Avoid treating a reference to the source of a problem as a request for it."""
    name = row.get("id")
    if name not in _BROAD:
        return True
    q, image = _latest(context)
    if name == "revision" and re.search(r"\bpreparation of\b|\bprepare (?:an? |the )?(?:solution|salt|gas|compound)\b", q):
        return False
    if name == "study_gap" and re.search(r"\b(?:work done|work[- ]energy|power|joule|velocity|force|newton)\b|कार्य ऊर्जा|किया गया कार्य", q):
        return False
    if name == "nios_recheck" and re.search(r"\b(?:my|mera|meri|is) (?:calculation|solution|answer|ans|sum)\b|मेरी गणना|मेरा उत्तर", q) and not re.search(r"\b(?:nios|marks|exam|result|fee|sheet)\b|अंक|परीक्षा", q):
        return False
    if _PORTAL.search(q) and not (_ROOT.search(q) or re.search(r"\bwhere (?:did|am|have) i\b", q)):
        return True
    specific = image or _QUESTION.search(q) or _PART.search(q) or re.search(r"[=×÷²³]|\d\s*(?:kg|m/s|km/h|n\b)", q)
    return not (_ROOT.search(q) or (specific and _STEP.search(q)))


def _reference(q, lang):
    question, part = _QUESTION.search(q), _PART.search(q)
    bits = []
    if question:
        bits.append(("प्रश्न " if lang == "hi" else "Q") + question[1])
    if part:
        bits.append(("भाग" if lang == "hi" else "part") + " (" + part[1] + ")")
    if not bits:
        return ""
    if bits[0].startswith("part"):
        bits[0] = bits[0].capitalize()
    return " ".join(bits) + " — "


def _roots(q):
    """Only standalone, non-negative integer radicands. Refuse to parse compound maths."""
    matches = list(_ROOT.finditer(q))
    if not 1 <= len(matches) <= 2 or ("√" in q and len(matches) != q.count("√")):
        return []
    for m in matches:
        before, after = _QUESTION.sub("", q[:m.start()]).rstrip(), q[m.end():].lstrip()
        if re.search(r"[+−\-×÷*/^0-9²³√∛π]$", before):
            return []
        if re.search(r"\b(?:cube|third|minus|negative|sin|cos|tan|log)$", before):
            return []
        if re.match(r"[+−×÷*/^²³√π]|-\s*[0-9a-z√]|\b(?:plus|minus|times|x|divided by)\b", after):
            return []
    return [int(m[1] or m[2]) for m in matches]


def _simplify(n):
    if n == 0:
        return "√0 = 0"
    factor = next(i for i in range(math.isqrt(n), 0, -1) if n % (i*i) == 0)
    rest = n // (factor*factor)
    if rest == 1:
        return f"√{n} = {factor}"
    exact = f"√{n}"
    if factor > 1:
        exact += f" = √({factor*factor} × {rest}) = {factor}√{rest}"
    return exact


def contextual(context, lang):
    q, image = _latest(context)
    prefix = _reference(q, lang)

    def draft(topic, mix, en, hi, *, ask=False):
        line = {"mix": mix, "en": en, "hi": hi}.get(lang, mix)
        return {"topic": topic, "kind": "ask" if ask else "answer", "text": prefix + line}

    roots = _roots(q)
    if len(roots) == 2 and roots[0] != roots[1] and _COMPARE.search(q):
        a, b = roots
        checks = f"(√{a})² = {a}, (√{b})² = {b}."
        if re.search(r"\b(?:larger|greater|bigger|smaller|chhota|bada)\b|बड़ा|छोटा", q):
            comparison = f"{min(roots)} < {max(roots)}"
            result = f"√{min(roots)} < √{max(roots)}."
            return draft("root_order", f"Dono positive ya zero hain. {comparison} hai, isliye {result}",
                         f"Both roots are non-negative. Since {comparison}, {result}",
                         f"दोनों मूल ऋणात्मक नहीं हैं। {comparison} है, इसलिए {result}")
        return draft("root_check",
                     f"Ye rounding ka fark nahi hai. {checks} Root lene se pehle wali line type kar dijiye. Usi se check kar sakte hain ki root ke andar {a} aayega ya {b}.",
                     f"These are different values. {checks} Could you type the line just before you took the square root? That’s the step to check before choosing between them.",
                     f"दोनों मान अलग हैं। {checks} सही उत्तर जाँचने के लिए वर्गमूल लेने से ठीक पहले वाली पंक्ति लिख दीजिए। उसी से पता चलेगा कि मूल के अंदर {a} आएगा या {b}।", ask=True)

    if len(roots) == 1 and (_MORE.search(q) or _ROOT.fullmatch(q)):
        n = roots[0]
        exact = _simplify(n)
        if math.isqrt(n)**2 == n:
            return draft("root_square", f"{exact}, kyunki {math.isqrt(n)}² = {n}.",
                         f"{exact}, since {math.isqrt(n)}² = {n}.",
                         f"{exact}, क्योंकि {math.isqrt(n)}² = {n}।")
        places = _PLACES.search(q)
        if places:
            token = places[1]
            count = int(token) if token.isdigit() else ("one two three four five six एक दो तीन चार पाँच छह".split().index(token) % 6 + 1)
            rounded = f"√{n} ≈ {math.sqrt(n):.{count}f}"
            return draft("root_decimal",
                         f"{count} decimal place{'s' if count > 1 else ''} tak {rounded}. Calculation ke beech mein √{n} hi rakhiye, rounding last step par kijiye.",
                         f"To {count} decimal place{'s' if count > 1 else ''}, {rounded}. Keep √{n} in your working and round only at the end.",
                         f"{count} दशमलव स्थान तक {rounded}। गणना के बीच में √{n} ही रखें और अंत में ही दशमलव में बदलें।")
        rounded = f"√{n} ≈ {math.sqrt(n):.3f}"
        simple = exact == f"√{n}"
        return draft("root_form",
                     (f"Agar √{n} aaya hai toh ise aur simplify karne ki zaroorat nahi hai. " if simple else f"Pehle perfect square bahar nikaaliye. {exact}. ")
                     + f"Decimal tabhi likhiye jab sawaal mein maanga ho. Teen decimal places tak {rounded}.",
                     (f"If you reached √{n}, it’s already in simplest form. " if simple else f"Take out the square factor first. {exact}. ")
                     + f"Only round it if the question asks for a decimal. To three decimal places, {rounded}.",
                     (f"अगर √{n} आया है, तो इसे और सरल करने की ज़रूरत नहीं है। " if simple else f"पहले पूर्ण वर्ग को अलग कीजिए। {exact}। ")
                     + f"दशमलव तभी लिखें जब सवाल में माँगा हो। तीन दशमलव स्थान तक {rounded}।")

    if len(roots) == 1 and _VERIFY.search(q):
        n = roots[0]
        return draft("root_verify",
                     f"(√{n})² = {n}. Aapne jis line se √{n} nikala tha, woh type kar dijiye. Tabhi check kar paayenge ki is sawaal mein ye answer sahi hai ya nahi.",
                     f"(√{n})² = {n}. Could you type the line that led to √{n}? That’s the step we need to check before confirming your answer.",
                     f"(√{n})² = {n}। आपने जिस पंक्ति से √{n} निकाला है, वह लिख दीजिए। तभी जाँच पाएँगे कि इस सवाल में यह उत्तर सही है या नहीं।", ask=True)

    conversion = _SPEED.fullmatch(q)
    if conversion and conversion[2].startswith("k") != conversion[3].startswith("k"):
        forward = conversion[2].startswith("k")
        fr, to, scale = ("km/h", "m/s", Fraction(5, 18)) if forward else ("m/s", "km/h", Fraction(18, 5))
        answer = Fraction(conversion[1]) * scale
        work = f"{conversion[1]} {fr} = ({conversion[1]} × {scale}) {to} = {answer} {to}."
        return draft("speed_units", f"1 km = 1000 m aur 1 h = 3600 s. Isliye {work}",
                     f"1 km = 1000 m and 1 h = 3600 s. So {work}",
                     f"1 km = 1000 m और 1 h = 3600 s। इसलिए {work}")

    if image and not _PORTAL.search(q) and (not q or _STEP.search(q) or prefix):
        return draft("photo_step",
                     "Photo mein jis step par aap atke hain, uske just pehle aur baad ki line type kar dijiye. Poora sawaal dobara likhne ki zaroorat nahi hai.",
                     "Could you type the two lines in the photo where the step stops making sense? You don’t need to copy the whole question.",
                     "फ़ोटो में जिस स्टेप पर आप अटके हैं, उसके ठीक पहले और बाद की पंक्ति लिख दीजिए। पूरा सवाल दोबारा लिखने की ज़रूरत नहीं है।", ask=True)
    if prefix and _STEP.search(q) and not _PORTAL.search(q):
        return draft("question_step",
                     "Sawaal mein kya diya hai aur aap kis line tak pahunche? Bas itna likh dijiye, phir wahin se agla step samjhenge.",
                     "What does this question give you, and what was the last line you got to? That’s enough to start from your step.",
                     "सवाल में क्या दिया है और आपने कहाँ तक हल किया है? बस इतना लिख दीजिए, फिर वहीं से अगला स्टेप समझेंगे।", ask=True)
    return None
