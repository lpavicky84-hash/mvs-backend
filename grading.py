"""
Auto-grading + AI helpers for the Exam/Test feature.
 - MCQ:        instant, compares selected option to correct_option.
 - Subjective: reads the student's HANDWRITTEN uploaded image with Gemini Vision.
 - Also: screenshot OCR, paste auto-format, Word-doc structuring.
No external pip deps (uses urllib). Needs env var GEMINI_API_KEY on the server.

NOTE: Gemini 2.0 Flash was shut down on 2026-06-01 (returns 404). Default model is
now gemini-3.5-flash (GA) with a fallback chain so grading keeps working.
"""
import os, json, re, time, urllib.request, urllib.error

GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")

_DEFAULT_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
GEMINI_MODELS = []
for _m in [_DEFAULT_MODEL, "gemini-3.5-flash", "gemini-2.5-flash", "gemini-flash-latest"]:
    if _m and _m not in GEMINI_MODELS:
        GEMINI_MODELS.append(_m)

LAST_ERROR = ""


def _gemini_url(model):
    return "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % model


# HTTP codes worth retrying (transient: overload / rate-limit / server hiccup).
_RETRY_CODES = (429, 500, 502, 503)
_MAX_TRIES = 3


def _gemini_generate(parts, max_tokens=4096, timeout=90):
    """Try each model in GEMINI_MODELS until one responds, retrying transient
    errors (high demand / rate limit) with backoff. Returns text or None.
    Records the failure reason in grading.LAST_ERROR."""
    global LAST_ERROR
    if not GEMINI_KEY:
        LAST_ERROR = "GEMINI_API_KEY is not set on the server"
        return None
    body = {"contents": [{"parts": parts}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": max_tokens}}
    data = json.dumps(body).encode("utf-8")
    last = ""
    for model in GEMINI_MODELS:
        for attempt in range(_MAX_TRIES):
            try:
                req = urllib.request.Request(
                    _gemini_url(model) + "?key=" + GEMINI_KEY,
                    data=data, headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    resp = json.loads(r.read().decode("utf-8"))
                LAST_ERROR = ""
                return resp["candidates"][0]["content"]["parts"][0]["text"].strip()
            except urllib.error.HTTPError as e:
                try:
                    detail = e.read().decode("utf-8")[:200]
                except Exception:
                    detail = "HTTP %s" % e.code
                last = "%s -> %s" % (model, detail)
                if e.code in _RETRY_CODES and attempt < _MAX_TRIES - 1:
                    time.sleep(1.5 * (attempt + 1))   # 1.5s, 3s backoff
                    continue
                break  # non-retryable or out of tries -> next model
            except Exception as e:
                last = "%s -> %s" % (model, e)
                if attempt < _MAX_TRIES - 1:
                    time.sleep(1.0)
                    continue
                break
    LAST_ERROR = last or "All Gemini models failed"
    return None


def _strip_json(text):
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text[:4].lower() == "json":
            text = text[4:]
        text = text.strip()
    return text


def _split_image(image_b64, fallback_mime="image/jpeg"):
    """Return (clean_base64, mime). Auto-detects mime from a data URL prefix so we
    never send PNG/PDF bytes labelled as JPEG (which Gemini rejects)."""
    if image_b64 and image_b64.startswith("data:") and "," in image_b64:
        header, b = image_b64.split(",", 1)
        try:
            mime = header.split(":", 1)[1].split(";", 1)[0]
        except Exception:
            mime = fallback_mime
        return b.strip(), (mime or fallback_mime)
    return (image_b64 or "").strip(), fallback_mime


def _choice_matches(question, selected, correct):
    """Prefer exact option text. Only allow an unambiguous legacy case variant."""
    from unicodedata import normalize
    def clean(value):
        return normalize("NFC", str(value).strip()) if value is not None else ""
    val, key = clean(selected), clean(correct)
    if not val or not key:
        return False
    if val == key:
        return True
    if val.lower() != key.lower():
        return False
    variants = {clean(o) for o in (getattr(question, "options", None) or [])
                if clean(o).lower() == key.lower()}
    return len(variants) <= 1


def grade_mcq(questions, mcq_answers):
    ans = mcq_answers or {}
    results, total = [], 0.0
    for q in questions:
        sel = ans.get(str(q.q_no), ans.get(q.q_no))
        correct = (q.correct_option or "").strip()
        ok = _choice_matches(q, sel, correct)
        awarded = float(q.max_marks) if ok else 0.0
        total += awarded
        results.append({
            "q_no": q.q_no, "marks": awarded, "max": q.max_marks,
            "remark": "Correct" if ok else ("Incorrect. Correct answer: %s" % correct),
        })
    return results, total


def score_objective(questions, mcq_answers, exam_mode="NORMAL",
                    mark_correct=1.0, mark_wrong=0.0, mark_unanswered=0.0):
    """CENTRAL objective (MCQ) scoring service — one source of truth for marks.

    NORMAL  : har question apne OWN max_marks ka — correct = +max_marks, wrong/blank = 0.
              (grade_mcq jaisa bilkul same — Normal tests pe koi asar nahi.)
    COMPETITIVE: har question ke uniform marks — correct = +mark_correct,
              wrong = mark_wrong (negative ho sakta hai, jaise JEE -1),
              blank = mark_unanswered. Per-question max_marks scoring me ignore;
              display max = mark_correct.

    Returns (results, totals):
      results: [{q_no, marks, max, status('correct'|'wrong'|'blank'),
                 correct_option, remark}]
      totals : {total_awarded, total_possible, correct, wrong, unanswered, q_total}

    Ye function kabhi exception nahi deta — har value defensively parse hoti hai.
    """
    ans = mcq_answers or {}
    comp = ((exam_mode or "NORMAL").strip().upper() == "COMPETITIVE")

    def _f(v, d):
        try:
            return float(v)
        except Exception:
            return d
    mc = _f(mark_correct, 1.0)
    mw = _f(mark_wrong, 0.0)
    mu = _f(mark_unanswered, 0.0)

    results = []
    total = 0.0
    possible = 0.0
    n_correct = n_wrong = n_blank = 0
    qlist = list(questions or [])
    for q in qlist:
        sel = ans.get(str(q.q_no), ans.get(q.q_no))
        answered = sel is not None and str(sel).strip() != ""
        correct = (q.correct_option or "").strip()
        is_correct = _choice_matches(q, sel, correct)
        qmax = _f(getattr(q, "max_marks", 0), 0.0)
        if comp:
            per_max = mc
            awarded = mc if is_correct else (mw if answered else mu)
        else:
            per_max = qmax
            awarded = qmax if is_correct else 0.0
        if is_correct:
            n_correct += 1
            status, remark = "correct", "Correct"
        elif answered:
            n_wrong += 1
            status = "wrong"
            remark = (("Incorrect (%+g). Correct answer: %s" % (awarded, correct))
                      if (comp and awarded) else ("Incorrect. Correct answer: %s" % correct))
        else:
            n_blank += 1
            status, remark = "blank", ("Not answered. Correct answer: %s" % correct)
        total += awarded
        possible += per_max
        results.append({"q_no": q.q_no, "marks": awarded, "max": per_max,
                        "status": status, "correct_option": correct, "remark": remark})
    totals = {"total_awarded": round(total, 2), "total_possible": round(possible, 2),
              "correct": n_correct, "wrong": n_wrong, "unanswered": n_blank,
              "q_total": len(qlist)}
    return results, totals


def grade_subjective(questions, image_b64, mime_type="image/jpeg"):
    if not GEMINI_KEY:
        return None, 0.0, "GEMINI_API_KEY is not set", ""
    if not image_b64:
        return None, 0.0, "no_image", ""
    qlist = "\n".join(
        "Q%d (max %d marks): %s\nModel answer: %s"
        % (q.q_no, q.max_marks, q.question_text or "", (q.model_answer or "N/A"))
        for q in questions
    )
    prompt = (
        "You are a strict but fair exam evaluator. The attached image is a student's "
        "HANDWRITTEN answer sheet. Read the handwriting carefully, match each answer to "
        "the correct question number, and grade it against the model answer.\n"
        "For EACH question: award marks from 0 to its max (half marks allowed) and write a "
        "short remark (what was correct, what was missing or wrong). Be encouraging.\n"
        "The answers may be in Hindi (Devanagari), English, or a mix - grade in whichever "
        "language the student used; do not penalise the language choice.\n"
        "After all questions, write overall 'feedback' (2 short sentences addressed to the "
        "student) and a 'verdict' that is exactly one of: Excellent, Good, Needs Improvement.\n\n"
        "QUESTIONS:\n" + qlist + "\n\n"
        'Return ONLY valid JSON, no markdown fences, in exactly this shape: '
        '{"results":[{"q_no":1,"marks":3.5,"remark":"..."}],"feedback":"...","verdict":"Good"}'
    )
    img, mime = _split_image(image_b64, mime_type or "image/jpeg")
    out = _gemini_generate([{"text": prompt},
                            {"inline_data": {"mime_type": mime, "data": img}}])
    if not out:
        return None, 0.0, (LAST_ERROR or "api_error"), ""
    try:
        data = json.loads(_strip_json(out))
    except Exception:
        return None, 0.0, "Could not parse AI response", ""
    rmap = {}
    for x in data.get("results", []):
        try:
            rmap[int(x.get("q_no"))] = x
        except Exception:
            pass
    results, total = [], 0.0
    for q in questions:
        x = rmap.get(q.q_no, {})
        try:
            mk = float(x.get("marks", 0) or 0)
        except Exception:
            mk = 0.0
        mk = max(0.0, min(mk, float(q.max_marks)))
        total += mk
        results.append({"q_no": q.q_no, "marks": mk, "max": q.max_marks,
                        "remark": x.get("remark", "")})
    return results, total, data.get("feedback", ""), (data.get("verdict", "") or "")


_LANG_NOTE = ("Preserve the original language EXACTLY (it may be Hindi in Devanagari, English, "
              "or a mix of both) - do NOT translate or change the medium. ")
_FMT_NOTE = ("Convert any mathematics to LaTeX wrapped in $...$ and any chemistry formula or reaction "
             "to \\ce{...} wrapped in $...$ (e.g. $\\ce{2H2 + O2 -> 2H2O}$). ")

# Shared instruction: force the model to emit REAL line breaks between structural
# parts instead of one run-on paragraph. This is what makes the textarea preview
# and the exported PDF display cleanly, one logical line at a time - matching how
# a student would see it on a properly formatted worksheet.
_STRUCT_RULES = (
    "Statement: <the question statement> ; then a blank heading 'Given Data:' on its "
    "OWN line ; then EACH given value on its OWN line as '- item' ; then 'Step 1:' "
    "(short title) on its OWN line, its explanation sentence on its OWN line, then the "
    "equation ALONE on its OWN line, then 'Substitute the values:' on its OWN line "
    "with the substituted equation ALONE on its OWN line ; repeat Step 2, Step 3 etc. "
    "the same way ; then 'Final Answer:' on its OWN line with each result as '- item' "
    "on its OWN line. Never write two sentences, a heading plus its content, or two "
    "bullet items on the same line. Never merge two words together without a space."
)
_STRUCT_NOTE = (
    "FORMAT WITH REAL LINE BREAKS (very important): insert an actual newline character "
    "between every distinct part so it reads cleanly line-by-line, in this structure - " +
    _STRUCT_RULES + " "
)
_STRUCT_NOTE_JSON = (
    "FORMAT WITH LINE BREAKS INSIDE THE JSON STRING (very important): within each JSON "
    "string value, separate distinct parts using an escaped newline \\n (backslash-n, "
    "valid inside a JSON string) so the text displays cleanly line-by-line, in this "
    "structure - " + _STRUCT_RULES + " "
)


def ocr_extract_question(image_b64, test_type="subjective", mime_type="image/jpeg"):
    if not GEMINI_KEY or not image_b64:
        return None
    if test_type == "mcq":
        schema = ('{"question":"...","options":["opt1","opt2","opt3","opt4"],'
                  '"correct_option":"exact text of the correct option, or empty if not shown"}')
        extra = "Extract the multiple-choice question, all answer options, and the correct option if indicated. "
    else:
        schema = '{"question":"...","model_answer":"the full answer or solution if present, else empty"}'
        extra = "Extract the question text and its answer/solution if present. "
    prompt = ("You are reading a screenshot of an exam question. " + extra + _LANG_NOTE + _FMT_NOTE +
              _STRUCT_NOTE_JSON +
              "Return ONLY valid JSON, no markdown fences: " + schema)
    img, mime = _split_image(image_b64, mime_type or "image/jpeg")
    out = _gemini_generate([{"text": prompt},
                            {"inline_data": {"mime_type": mime, "data": img}}])
    if not out:
        return None
    try:
        return json.loads(_strip_json(out))
    except Exception:
        return None


def format_text_latex(text):
    if not GEMINI_KEY or not (text or "").strip():
        return None
    prompt = ("Reformat the following exam text for clean display. " + _FMT_NOTE + _LANG_NOTE + _STRUCT_NOTE +
              "Keep the wording identical - only add formatting (including line breaks) where needed. "
              "Return ONLY the reformatted text, nothing else - no markdown fences.\n\nTEXT:\n" + text)
    return _gemini_generate([{"text": prompt}])


LAST_TRUNCATED = False


def _parse_json_array(text):
    """Parse a JSON array from AI output. Salvages the common failure modes:
    markdown fences, prose around the array, trailing commas, and a TRUNCATED
    array (output hit the token limit) - in that case the complete leading
    items are recovered instead of losing everything. Sets LAST_TRUNCATED."""
    global LAST_TRUNCATED
    LAST_TRUNCATED = False
    t = _strip_json(text)
    i = t.find("[")
    if i < 0:
        return None
    t = t[i:]
    j = t.rfind("]")
    if j >= 0:
        cand = re.sub(r",\s*([\]}])", r"\1", t[:j + 1])
        try:
            data = json.loads(cand)
            if isinstance(data, list):
                return data
        except Exception:
            pass
    # truncated: cut back to the last complete object and close the array
    k = t.rfind("}")
    while k > 0:
        cand = re.sub(r",\s*([\]}])", r"\1", t[:k + 1].rstrip().rstrip(",") + "]")
        try:
            data = json.loads(cand)
            if isinstance(data, list) and data:
                LAST_TRUNCATED = True
                return data
        except Exception:
            pass
        k = t.rfind("}", 0, k)
    return None


_QSTART_RE = re.compile(
    r"(?m)^\s*(?:Q\.?\s*(?:No\.?\s*)?)?(\d{1,3})\s*[\.\)]\s+\S|^\s*Q\s*(\d{1,3})\b")
# strict variant: only explicit question markers (Q1. / Q.No. 5 / प्र. 3 / प्रश्न 3) -
# preferred for chunk boundaries so numbered SOLUTION STEPS ('1. Molar mass...')
# inside an answer never split a question away from its own solution
_QSTART_STRICT_RE = re.compile(
    r"(?m)^\s*(?:Q|\u092a\u094d\u0930\u0936\u094d\u0928|\u092a\u094d\u0930)"
    r"\.?\s*(?:No\.?\s*)?\d{1,3}(?:_ALT)?\s*[\.\):]?\s")


def _boundary_starts(text):
    strict = [m.start() for m in _QSTART_STRICT_RE.finditer(text)]
    if len(strict) >= 3:
        return strict
    return [m.start() for m in _QSTART_RE.finditer(text)]


# ---------- per-question import (used when the paper has clear Q-markers) ----------
_PAGEFOOT_RE = re.compile(
    r"(?im)^\s*(?:.{0,40}page\s+\d+\s+of\s+\d+.*|page\s+\d+|\[\d+\]|\(\d\))\s*$")
_SECTION_LINE_RE = re.compile(r"(?im)^.*\bsection\b.*\bmarks?\b.*$")


def _clean_segment(seg):
    lines = [l for l in seg.splitlines() if not _PAGEFOOT_RE.match(l)]
    return "\n".join(lines).strip()


def _split_questions(text):
    """Split the paper into one text segment per question using the explicit
    question markers (Q1., Q.No. 5, प्र. 3 ...). Returns (segments, paper_context)
    or (None, None) when the paper has no reliable markers. '_ALT' internal-choice
    blocks are merged into the question they belong to."""
    starts = [m.start() for m in _QSTART_STRICT_RE.finditer(text)]
    if len(starts) < 4:
        return None, None
    segs = []
    for i, s in enumerate(starts):
        e = starts[i + 1] if i + 1 < len(starts) else len(text)
        seg = _clean_segment(text[s:e])
        if seg:
            segs.append(seg)
    merged = []
    for s in segs:
        if re.match(r"\s*(?:Q\.?\s*)?\d+_ALT", s) and merged:
            merged[-1] += "\n[OR / \u0905\u0925\u0935\u093e]\n" + s
        else:
            merged.append(s)
    header = _clean_segment(text[:starts[0]])
    sections = "\n".join(_SECTION_LINE_RE.findall(text))
    ctx = (header + "\n" + sections).strip()[:1200]
    return merged, ctx


def _guess_marks(seg, test_type):
    m = re.search(r"\((\d+)\s*Marks?\)", seg, re.I) or re.search(r"\[(\d+)\]", seg)
    if m:
        try:
            return int(m.group(1))
        except Exception:
            pass
    return 1 if test_type == "mcq" else 3


def _fallback_item(seg, test_type):
    """If the AI cannot format one question even alone, keep its raw text so the
    teacher still gets the question instead of it silently disappearing."""
    item = {"question": seg[:4000], "question_hi": None,
            "model_answer": "", "model_answer_hi": None,
            "max_marks": _guess_marks(seg, test_type)}
    if test_type == "mcq":
        item.update({"options": [], "options_hi": [], "correct_option": ""})
    return item


def _type_schema(test_type):
    if test_type == "mcq":
        schema = ('[{"question":"...","question_hi":"Hindi version or null",'
                  '"options":["a","b","c","d"],"options_hi":["...x4 or null"],'
                  '"correct_option":"exact correct option text","max_marks":1}]')
        extra = ("Each item is a multiple-choice question with its options and correct option. "
                 "BILINGUAL: if the paper has both languages, English goes in question/options and "
                 "Hindi (Devanagari) in question_hi/options_hi; if the PDF's Hindi is garbled, "
                 "translate the English into clean Hindi yourself; if English-only, set *_hi null. ")
    else:
        schema = ('[{"question":"...","question_hi":"Hindi version or null",'
                  '"model_answer":"...","model_answer_hi":"Hindi version or null","max_marks":5}]')
        extra = ("Each item has the full question text and a model answer. " + _MIXED_NOTE)
    return schema, extra


def _structure_batch(segs, test_type, ctx):
    """Format a small batch of pre-split questions. The output array must have
    exactly one item per question - anything else counts as a failure so the
    caller can retry with a smaller batch."""
    schema, extra = _type_schema(test_type)
    numbered = "\n\n".join("<<QUESTION %d OF %d>>\n%s" % (i + 1, len(segs), s)
                           for i, s in enumerate(segs))
    prompt = ("Below are %d question(s) from one exam paper, already separated. Convert EACH into "
              "exactly ONE JSON object - the output array MUST contain exactly %d item(s), in the "
              "same order, one per <<QUESTION>> block. Never merge or split them. "
              % (len(segs), len(segs))
              + extra + _LANG_NOTE + _FMT_NOTE + _STRUCT_NOTE_JSON
              + ("PAPER CONTEXT (title / sections - use it to set max_marks correctly):\n" + ctx + "\n\n"
                 if ctx else "")
              + "Return ONLY a JSON array: " + schema + "\n\nQUESTIONS:\n" + numbered)
    out = _gemini_generate([{"text": prompt}], max_tokens=8192, timeout=150)
    if not out:
        return None
    arr = _parse_json_array(out)
    if arr is None or LAST_TRUNCATED or len(arr) != len(segs):
        return None
    return arr


def _structure_by_questions(segs, test_type, ctx):
    """Batch-of-3 processing with automatic fallback: failed batch -> each
    question retried alone -> still failing -> raw-text fallback item. Every
    question in the paper is therefore ALWAYS present in the result."""
    out, fallbacks = [], 0
    B = 3
    i = 0
    while i < len(segs):
        batch = segs[i:i + B]
        arr = _structure_batch(batch, test_type, ctx)
        if arr is None:
            arr = []
            for s in batch:
                one = _structure_batch([s], test_type, ctx)
                if one:
                    arr.extend(one)
                else:
                    arr.append(_fallback_item(s, test_type))
                    fallbacks += 1
        out.extend(arr)
        i += B
    return out, fallbacks


def _chunk_exam_text(full_text, budget=4200):
    """Split a long question paper into chunks small enough that each chunk's
    JSON output (question + full model answer, BOTH languages) fits comfortably
    in the model's output-token limit. The old 9000-char budget produced replies
    that hit the limit and got truncated - that is why big papers imported only
    the first few questions. Splits at question boundaries so no question
    straddles two chunks; falls back to overlapping windows without markers."""
    text = full_text or ""
    if len(text) <= budget:
        return [text]
    starts = _boundary_starts(text)
    if len(starts) >= 3:
        pieces, chunk_start = [], 0
        prev = starts[0]
        for pos in starts[1:] + [len(text)]:
            if pos - chunk_start > budget and prev > chunk_start:
                pieces.append(text[chunk_start:prev])
                chunk_start = prev
            prev = pos
        pieces.append(text[chunk_start:])
    else:
        pieces, i = [], 0
        while i < len(text):
            pieces.append(text[i:i + budget])
            i += budget - 600
    # a piece can still be oversize (e.g. dense marking-scheme tables) - window it
    out = []
    for p in pieces:
        if len(p) <= budget * 1.4:
            if p.strip():
                out.append(p)
        else:
            i = 0
            while i < len(p):
                out.append(p[i:i + budget])
                i += budget - 600
    return out


_KEY_SPLIT_RE = re.compile(
    r"(?i)marking\s+scheme|answer\s+key|\u0909\u0924\u094d\u0924\u0930\s*"
    r"\u0915\u0941\u0902\u091c\u0940|\u0905\u0902\u0915\u0928\s*\u092f\u094b\u091c\u0928\u093e")


def _split_answer_key(full_text):
    """If the paper carries its marking scheme / answer key after the questions,
    split it off so questions and answers can be handled in two passes (chunked
    single-pass processing would otherwise separate a question from its answer)."""
    text = full_text or ""
    m = _KEY_SPLIT_RE.search(text, int(len(text) * 0.30))
    if m:
        return text[:m.start()], text[m.start():]
    return text, ""


def _fill_answers_from_key(questions, key_text):
    """Second pass: read the marking-scheme text and fill model_answer for the
    already-extracted questions by question number. Best-effort - on any failure
    the questions are returned as-is."""
    try:
        for chunk in _chunk_exam_text(key_text):
            prompt = (
                "Below is the MARKING SCHEME / ANSWER KEY portion of an exam paper. For every "
                "question number answered in it, produce its model answer. " + _LANG_NOTE +
                _FMT_NOTE + _STRUCT_NOTE_JSON +
                "For MCQ answers, write the correct option letter and text plus the brief "
                "explanation if given. If the scheme is bilingual, put English in model_answer and "
                "Hindi in model_answer_hi (null when absent). Return ONLY a JSON array: "
                '[{"q_no": 1, "model_answer": "...", "model_answer_hi": null}]\n\nMARKING SCHEME TEXT:\n' + chunk)
            out = _gemini_generate([{"text": prompt}], max_tokens=8192, timeout=150)
            for item in (_parse_json_array(out) or []):
                try:
                    qn = int(item.get("q_no"))
                except Exception:
                    continue
                ans = (item.get("model_answer") or "").strip()
                ans_hi = (item.get("model_answer_hi") or "").strip()
                if 1 <= qn <= len(questions):
                    if ans:
                        cur = (questions[qn - 1].get("model_answer") or "").strip()
                        if not cur or len(ans) > len(cur):
                            questions[qn - 1]["model_answer"] = ans
                    if ans_hi and not (questions[qn - 1].get("model_answer_hi") or "").strip():
                        questions[qn - 1]["model_answer_hi"] = ans_hi
    except Exception:
        pass
    return questions


_MIXED_NOTE = (
    "The document may be a MIXED question paper containing several sections: multiple-choice "
    "questions, objective questions (fill in the blanks, match the following, true/false, "
    "passage-based sub-questions), short-answer and long-answer questions, and it may also "
    "contain answers/solutions inline after each question. Handle it as follows: "
    "(1) Extract EVERY question in order, whatever its type - do not skip any. "
    "(2) FORMAT EACH TYPE properly, each element on its OWN line: "
    "MCQ -> question stem, then each option as '(A) ...' '(B) ...' '(C) ...' '(D) ...' on its own "
    "line; its model_answer starts 'Correct Answer: (B) ...' on its own line, then 'Explanation:' "
    "on its own line followed by the explanation. "
    "FILL IN THE BLANKS -> keep the word-bank bracket [ ... ] on its own line, then each sub-part "
    "'(a) ...' with '__________' for the blank on its own line; model_answer lists '(a) <word>' "
    "'(b) <word>' each on its own line, then 'Explanation:' lines. "
    "MATCH THE FOLLOWING -> 'Column-I:' heading then each item '(a) ...' on its own line, then "
    "'Column-II:' heading with each item '(i) ...' on its own line; model_answer lists each pairing "
    "'(a) \\u2192 (ii)' on its own line with a one-line reason. "
    "TRUE/FALSE -> each statement '(a) ...' on its own line; model_answer '(a) True/False - reason' "
    "per line. "
    "NUMERICAL/SUBJECTIVE -> model_answer as a clean step-by-step solution (Given Data / Steps / "
    "Final Answer structure). "
    "(3) If the question or its solution is printed in the document, copy it fully - keep every "
    "step of the printed solution in model_answer. "
    "(4) A question with an internal choice ('OR' / '\\u0905\\u0925\\u0935\\u093e') is ONE question - keep both "
    "alternatives inside the same question text separated by a line 'OR', and both solutions in "
    "model_answer separated by a line 'OR'. "
    "(5) Skip page headers/footers, section headings, watermarks and general instructions - they are "
    "not questions. "
    "(6) Take max_marks from markers like [1], (2), '1 X 2', 'carrying 3 marks each'. "
    "(7) BILINGUAL: if the paper carries both English and Hindi versions, put the ENGLISH version in "
    "'question'/'model_answer' and the HINDI (Devanagari) version in 'question_hi'/'model_answer_hi' - "
    "never mix the two languages in one field. If the Hindi text in the PDF is garbled/mojibake "
    "(broken font encoding - random symbols where Hindi should be), DISCARD the garbage and instead "
    "TRANSLATE the English question and answer into clean Hindi yourself for the *_hi fields, using "
    "standard NIOS textbook terminology. If the paper is English-only, set the *_hi fields to null. "
    "(8) Never copy garbage/mojibake characters into any output field. ")


def _structure_chunk(chunk_text, test_type, part_note):
    schema, extra = _type_schema(test_type)
    prompt = ("Below is text extracted from an exam question paper (PDF/Word). Split it into a "
              "list of questions. " + part_note + extra + _LANG_NOTE + _FMT_NOTE + _STRUCT_NOTE_JSON +
              "Infer max_marks if written, else use a sensible default. "
              "Return ONLY a JSON array: " + schema + "\n\nDOCUMENT TEXT:\n" + chunk_text)
    out = _gemini_generate([{"text": prompt}], max_tokens=8192, timeout=150)
    if not out:
        return None
    return _parse_json_array(out)


def structure_docx_questions(full_text, test_type="subjective"):
    """Structure a question paper (possibly long, mixed-type, bilingual) into a
    question list. When the paper has explicit question markers (Q1., Q.No. 5,
    प्र. 3 ...) it is split locally and formatted in small batches with retry +
    raw-text fallback, so EVERY question is always imported. Papers without
    markers fall back to chunked processing."""
    global LAST_ERROR
    if not GEMINI_KEY:
        LAST_ERROR = "GEMINI_API_KEY is not set on the server"
        return None
    if not (full_text or "").strip():
        LAST_ERROR = "No text to structure"
        return None
    qtext, key_text = _split_answer_key(full_text) if test_type != "mcq" else (full_text, "")

    segs, ctx = _split_questions(qtext)
    if segs:
        merged, fallbacks = _structure_by_questions(segs, test_type, ctx)
        merged = [q for q in merged if isinstance(q, dict) and (q.get("question") or "").strip()]
        if not merged:
            if not LAST_ERROR:
                LAST_ERROR = "AI reply could not be parsed as a question list"
            return None
        if key_text.strip():
            merged = _fill_answers_from_key(merged, key_text)
        LAST_ERROR = ("All %d questions imported; %d imported as raw text - "
                      "please add their answers manually" % (len(merged), fallbacks)) if fallbacks else ""
        return merged

    # ---- no reliable markers: chunked processing (previous behaviour)
    chunks = _chunk_exam_text(qtext)
    merged, ok_chunks, trimmed = [], 0, 0
    for ci, chunk in enumerate(chunks):
        note = ("This is PART %d of %d of the same paper - extract only the questions "
                "visible in this part. " % (ci + 1, len(chunks))) if len(chunks) > 1 else ""
        qs = _structure_chunk(chunk, test_type, note)
        if qs:
            merged.extend(q for q in qs if isinstance(q, dict) and (q.get("question") or "").strip())
            ok_chunks += 1
            if LAST_TRUNCATED:
                trimmed += 1
    if not merged:
        if not LAST_ERROR:
            LAST_ERROR = "AI reply could not be parsed as a question list"
        return None
    if key_text.strip():
        merged = _fill_answers_from_key(merged, key_text)
    if ok_chunks < len(chunks) or trimmed:
        LAST_ERROR = ("Imported %d questions, but some parts were trimmed - "
                      "please review that none are missing" % len(merged))
    else:
        LAST_ERROR = ""
    return merged


def _subject_hint(subject):
    """Return NIOS Hindi-medium terminology guidance for the given subject so the
    translation uses the words students actually see in their Hindi textbooks."""
    s = (subject or "").lower()
    hints = {
        ("physics", "भौतिक"): "Physics (भौतिक विज्ञान): force=बल, velocity=वेग, speed=चाल, acceleration=त्वरण, momentum=संवेग, angular momentum=कोणीय संवेग, energy=ऊर्जा, work=कार्य, power=शक्ति, mass=द्रव्यमान, displacement=विस्थापन, dipole moment=द्विध्रुव आघूर्ण, torque=बल आघूर्ण, charge=आवेश, electric current=विद्युत धारा, potential difference=विभवांतर, resistance=प्रतिरोध, capacitance=धारिता, electric field=विद्युत क्षेत्र, magnetic field=चुंबकीय क्षेत्र, wavelength=तरंगदैर्ध्य, frequency=आवृत्ति. In Physics, 'current' means विद्युत धारा (not a generic word).",
        ("chemistry", "रसायन"): "Chemistry (रसायन विज्ञान): reaction=अभिक्रिया, rate of reaction=अभिक्रिया की दर, compound=यौगिक, element=तत्व, bond=आबंध, chemical bond=रासायनिक बंध, mole=मोल, molarity=मोलरता, molality=मोललता, oxidation=ऑक्सीकरण, reduction=अपचयन, electrolysis=विद्युत अपघटन, electrode=इलेक्ट्रोड, electrolyte=विद्युत अपघट्य, catalyst=उत्प्रेरक, equilibrium=साम्यावस्था, activation energy=सक्रियण ऊर्जा, acid=अम्ल, base=क्षार, salt=लवण. Keep chemical formulae and element symbols (H2O, CO2, NaCl, H2SO4, KMnO4) exactly in English.",
        ("bio", "जीव"): "Biology (जीव विज्ञान): cell=कोशिका, tissue=ऊतक, nucleus=केंद्रक, mitochondria=माइटोकॉन्ड्रिया, gene=जीन, chromosome=गुणसूत्र, respiration=श्वसन, photosynthesis=प्रकाश संश्लेषण, transpiration=वाष्पोत्सर्जन, osmosis=परासरण, diffusion=विसरण, enzyme=एंजाइम, organism=जीव. Keep DNA=डीएनए, RNA=आरएनए. Keep scientific (Latin) names like Homo sapiens exactly in English.",
        ("math", "गणित"): "Mathematics (गणित): equation=समीकरण, differential equation=अवकल समीकरण, function=फलन, derivative=अवकलज, differentiation=अवकलन, integration=समाकलन, integral=समाकल, limit=सीमा, continuity=सातत्य, probability=प्रायिकता, matrix=आव्यूह, determinant=सारणिक, vector=सदिश, scalar=अदिश, triangle=त्रिभुज, ratio=अनुपात. Keep ALL symbols, variables, operators, numbers, LaTeX, matrices and fractions exactly unchanged (e.g. dy/dx = 2x stays as-is).",
        ("history", "इतिहास"): "History (इतिहास): revolution=क्रांति, Industrial Revolution=औद्योगिक क्रांति, nationalism=राष्ट्रवाद, colonialism=उपनिवेशवाद, imperialism=साम्राज्यवाद, empire=साम्राज्य, civilization=सभ्यता, movement=आंदोलन, Non-Cooperation Movement=असहयोग आंदोलन, Civil Disobedience Movement=सविनय अवज्ञा आंदोलन. Preserve names, dates, places, treaties and organizations as commonly written in Hindi.",
        ("geograph", "भूगोल"): "Geography (भूगोल): climate=जलवायु, weather=मौसम, river=नदी, plateau=पठार, plain=मैदान, latitude=अक्षांश, longitude=देशांतर, equator=भूमध्य रेखा, atmosphere=वायुमंडल, monsoon=मानसून, alluvial soil=जलोढ़ मृदा, population density=जनसंख्या घनत्व. Do not mistranslate geographical proper names.",
        ("politic", "राजन", "civics"): "Political Science (राजनीति विज्ञान): democracy=लोकतंत्र, constitution=संविधान, fundamental rights=मौलिक अधिकार, parliament=संसद, federalism=संघवाद, judiciary=न्यायपालिका, legislature=विधायिका, executive=कार्यपालिका, secularism=धर्मनिरपेक्षता, political party=राजनीतिक दल.",
        ("econom", "अर्थ"): "Economics (अर्थशास्त्र): demand=मांग, supply=पूर्ति, market=बाजार, inflation=मुद्रास्फीति, poverty=गरीबी. Keep GDP, GNP as English abbreviations.",
        ("account", "लेखा"): "Accountancy (लेखाशास्त्र): debit=नामे, credit=जमा, ledger=खाताबही, balance sheet=तुलन पत्र, journal=रोजनामचा, capital=पूंजी.",
        ("business",): "Business Studies (व्यवसाय अध्ययन): management=प्रबंधन, marketing=विपणन, partnership=साझेदारी, organisation=संगठन.",
        ("home science", "गृह विज्ञान"): "Home Science (गृह विज्ञान): nutrition=पोषण, vitamin=विटामिन, hygiene=स्वच्छता, balanced diet=संतुलित आहार.",
        ("psycholog", "मनोविज्ञान"): "Psychology (मनोविज्ञान): behaviour=व्यवहार, memory=स्मृति, perception=प्रत्यक्ष, motivation=अभिप्रेरणा, learning=अधिगम.",
        ("sociolog", "समाजशास्त्र"): "Sociology (समाजशास्त्र): society=समाज, culture=संस्कृति, socialization=समाजीकरण, institution=संस्था, community=समुदाय.",
        ("computer", "data entry", "कंप्यू"): "Computer/Data Entry: keep technical computing terms (software, hardware, keyboard, file, database, spreadsheet, operating system) in English; translate only the surrounding explanation into simple Hindi.",
        ("environment", "पर्यावरण"): "Environmental Science (पर्यावरण विज्ञान): ecosystem=पारिस्थितिकी तंत्र, pollution=प्रदूषण, biodiversity=जैव विविधता, conservation=संरक्षण, food chain=खाद्य श्रृंखला.",
        ("general science", "सामान्य विज्ञान", "science"): "General Science (सामान्य विज्ञान): use the standard NIOS Hindi term for each concept from Physics/Chemistry/Biology as appropriate to the question's context.",
        ("social",): "Social Science (सामाजिक विज्ञान): use the correct History/Geography/Political Science/Economics Hindi terminology based on the question's context.",
        ("english", "hindi", "language"): "Language subject: translate naturally; keep grammar terms standard.",
    }
    for keys, hint in hints.items():
        if any(k in s for k in keys):
            return hint
    return ("Use standard NIOS Hindi-medium textbook terminology for this subject; keep "
            "technical terms exactly as they are commonly written in Hindi textbooks.")


def _fix_hi_ordinals(s):
    """Join a number to a following Hindi ordinal suffix so options like
    '12th century' -> '12वीं शताब्दी' don't split ('12 वीं शताब्दी') on render.
    Only joins genuine ordinal suffixes (वीं/वाँ/वां/वें), never other words."""
    if not s or not isinstance(s, str):
        return s
    return re.sub(r'(\d)[ \t\u00A0]+(?=(?:वीं|वाँ|वां|वें|वीँ))', r'\1', s)


def translate_question_to_hindi(question_text, model_answer="", options=None, subject="",
                                chapter="", db=None):
    """Translate an exam question (question + model answer + mcq options) into accurate,
    subject-aware Hindi for NIOS bilingual tests. Keeps LaTeX/chemistry/numbers/units
    intact and uses the correct Hindi technical terminology for the subject.
    When a db session is passed, the approved glossary is injected and the result is
    validated (adds 'confidence' 0-100 and 'issues' to the return).
    Returns {"question","answer","options":[...],"confidence","issues"} or None."""
    options = options or []
    try:
        import translation_engine as _te
    except Exception:
        _te = None
    gloss_rows = _te.glossary_rows(db, subject, chapter) if (_te and db is not None) else []
    gloss_block = _te.glossary_prompt(gloss_rows) if _te else ""
    payload = {
        "question": question_text or "",
        "answer": model_answer or "",
        "options": [str(o) for o in options],
    }
    prompt = (
        "You are an expert NIOS (National Institute of Open Schooling) Hindi-medium "
        "teacher and translator for the subject '" + (subject or "this subject") + "'. "
        "Translate the exam content from English into accurate, natural, exam-appropriate "
        "Hindi (Devanagari), exactly as it would appear in an official NIOS Hindi-medium "
        "textbook or question paper.\n\n"
        "SUBJECT TERMINOLOGY GUIDE:\n" + _subject_hint(subject) + "\n\n"
        + (gloss_block + "\n" if gloss_block else "") +
        "STRICT RULES:\n"
        "1. Use the correct, standard Hindi technical term for every concept in THIS "
        "subject. Do NOT translate literally word-by-word - translate the MEANING using "
        "the terminology a NIOS Hindi-medium student expects. Avoid wrong or awkward "
        "coined words.\n"
        "2. Keep the following EXACTLY unchanged (never translate or alter): LaTeX "
        "($...$, \\frac{}{}, \\sqrt{}, ^, _), \\ce{...} chemistry, chemical formulae and "
        "element symbols, equations, numbers, units (m/s, kg, mol, N, J, ...), single "
        "variable letters, and proper nouns / names.\n"
        "3. Where a technical English term is universally used by Hindi-medium students "
        "(e.g. GDP, DNA, software), keep it in English inside the Hindi sentence instead "
        "of forcing a rare Hindi word.\n"
        "4. Translate structural headings to their standard Hindi equivalents: "
        "'Given Data:' -> 'दिया गया:', 'Step 1:' -> 'चरण 1:', 'Final Answer:' -> "
        "'अंतिम उत्तर:', 'Solution:' -> 'हल:', 'Formula:' -> 'सूत्र:'.\n"
        "4b. ORDINALS: attach the Hindi ordinal suffix DIRECTLY to the digits with NO "
        "space between them: '12th century' -> '12वीं शताब्दी' (never '12 वीं शताब्दी'), "
        "'20th' -> '20वाँ', '19th' -> '19वें', '1st' -> '1ला/पहला', '3rd' -> '3रा/तीसरा'. "
        "The number and its Hindi suffix must stay together as one token.\n"
        "4c. CONSISTENCY: use the SAME preferred Hindi term every time a technical term "
        "repeats within this content - do not switch between synonyms.\n"
        "5. Do NOT add, remove, explain, or solve anything. Translate only.\n"
        "6. Keep the SAME number of options in the SAME order.\n"
        "7. " + _STRUCT_NOTE_JSON + "If the source 'answer' text already has line breaks "
        "between its parts, KEEP the exact same line breaks in the same places in the "
        "Hindi translation - do not merge lines together.\n"
        "8. Return ONLY valid JSON with the SAME keys (no markdown, no commentary):\n"
        '{"question": "...", "answer": "...", "options": ["..."]}\n\n'
        "Translate this JSON:\n" + json.dumps(payload, ensure_ascii=False)
    )
    out = _gemini_generate([{"text": prompt}])
    if not out:
        return None
    try:
        data = json.loads(_strip_json(out))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    q_hi = _fix_hi_ordinals((data.get("question") or "").strip())
    a_hi = _fix_hi_ordinals((data.get("answer") or "").strip())
    o_hi = [_fix_hi_ordinals(str(o).strip()) for o in (data.get("options") or [])]
    if _te and gloss_rows:
        q_hi = _te.enforce_glossary(q_hi, question_text or "", gloss_rows)
        a_hi = _te.enforce_glossary(a_hi, model_answer or "", gloss_rows)
        o_hi = [_te.enforce_glossary(o_hi[i], str(options[i]) if i < len(options) else "", gloss_rows)
                for i in range(len(o_hi))]
    result = {"question": q_hi, "answer": a_hi, "options": o_hi}
    if _te:
        try:
            v = _te.validate_pack(question_text or "", q_hi, model_answer or "", a_hi,
                                  [str(o) for o in options], o_hi)
            result["confidence"] = v["confidence"]
            result["issues"] = v["issues"]
        except Exception:
            pass
    return result


# ================================================================ FREE local parser
# Structures a question paper WITHOUT any AI call - pure regex. Used by the
# Word/PDF import so creating a question paper costs nothing. It understands
# Q1./Q.No./प्र. markers, Answer:/Solution: blocks, MCQ options (A)-(D),
# Explanation: blocks, bilingual (English/Devanagari) lines and per-section marks.

_ANS_SPLIT_RE = re.compile(
    r"(?im)^\s*(?:answer(?:s)?(?:\s+matching)?|ans|solution"
    r"|\u0909\u0924\u094d\u0924\u0930|\u0939\u0932)\s*[:.\-\u0903]")
_EXPL_RE = re.compile(
    r"(?im)^\s*(?:explanation|\u0935\u094d\u092f\u093e\u0916\u094d\u092f\u093e)\s*[:.\-\u0903]\s*")
_OPT_INLINE_RE = re.compile(r"\(([A-Da-d])\)\s*")
_CORRECT_LETTER_RE = re.compile(r"\(([A-Da-d])\)")
_SECTION_MARKS_RE = re.compile(
    r"(?im)^.*\bsection\b.*?(\d+)\s*mark(?:s)?\s*each.*$")
_QNUM_LINE_RE = re.compile(r"^\s*(?:Q|\u092a\u094d\u0930\u0936\u094d\u0928|\u092a\u094d\u0930)\.?\s*(?:No\.?\s*)?\d{1,3}(?:_ALT)?\s*[\.\):]?\s*", re.I)


def _is_garbage_line(line):
    """Detects mojibake lines (broken embedded-font Hindi extracts as random
    Latin-extended symbols). A line with several such stray symbols is dropped
    entirely - partially-corrupted Hindi reads worse than no Hindi. Genuine
    English and genuine Devanagari lines are kept."""
    s = line.strip()
    if not s:
        return False
    # IPA / Latin-Extended-B / combining-block symbols never appear in genuine
    # exam text - even ONE of them means the embedded font mangled this line
    if re.search(r"[\u0180-\u036f\u1d00-\u1dbf]", s):
        return True
    ok_extra = "\u2192\u2190\u00d7\u00f7\u03bb\u03bc\u0394\u03b8\u03c0\u2265\u2264\u00b7\u2022\u20b9\u2018\u2019\u201c\u201d\u2013\u2014\u0964\u2032\u2260\u221a\u00b0\u00b1\u00bd"
    bad = sum(1 for ch in s if not (ch.isascii() or "\u0900" <= ch <= "\u097F" or ch in ok_extra))
    # an ASCII letter/digit/punct sandwiched INSIDE a Devanagari word (क्9ांटम)
    # is another mojibake signature - genuine mixed text has spaces around ASCII
    bad += len(re.findall(r"[\u0900-\u097F][A-Za-z0-9:;#@&][\u0900-\u097F]", s))
    if bad >= 2 or (len(s) > 0 and bad / len(s) > 0.12):
        return True
    return False


def _split_en_hi(block):
    """Separate a text block into English lines and Devanagari-majority lines."""
    en, hi = [], []
    for line in block.splitlines():
        s = line.strip()
        if not s or _is_garbage_line(s):
            continue
        dev = sum(1 for ch in s if "\u0900" <= ch <= "\u097F")
        (hi if dev > len(s) * 0.3 else en).append(s)
    return "\n".join(en).strip(), "\n".join(hi).strip()


def _section_marks_map(text):
    """[(position, marks_each)] from section headings, in document order."""
    out = []
    for m in re.finditer(r"(?im)^.*\bsection\b.*$", text):
        line = m.group(0)
        mm = re.search(r"(\d+)\s*marks?\s*each", line, re.I)
        if mm:
            out.append((m.start(), int(mm.group(1))))
    return out


def _marks_for(seg, seg_pos, sec_map, test_type):
    # inline sub-part marks like "(3 Marks) ... (2 Marks)" add up to the question total
    inline = [int(x) for x in re.findall(r"\((\d+)\s*Marks?\)", seg, re.I)]
    if inline:
        return sum(inline)
    best = None
    for pos, mk in sec_map:
        if pos <= seg_pos:
            best = mk
    if best:
        return best
    return 1 if test_type == "mcq" else 3


def _parse_mcq_options(qtext):
    """Split '(A) x (B) y ...' (inline or multi-line) into stem + options list."""
    parts = _OPT_INLINE_RE.split(qtext)
    if len(parts) < 5:
        return qtext.strip(), []
    stem = parts[0].strip()
    opts = []
    for i in range(1, len(parts) - 1, 2):
        val = parts[i + 1].strip().rstrip("|").strip()
        opts.append(val)
    return stem, opts[:4]


def local_structure_questions(full_text, test_type="subjective"):
    """FREE import: structure the paper with pure regex - no AI, no cost,
    instant. Returns the same shape the AI importer produced, so the frontend
    needs no changes. Sets LAST_ERROR to '' or a friendly note."""
    global LAST_ERROR
    LAST_ERROR = ""
    text = full_text or ""
    if not text.strip():
        LAST_ERROR = "No text found in the file"
        return None
    starts = [m.start() for m in _QSTART_STRICT_RE.finditer(text)]
    if len(starts) < 1:
        starts = [m.start() for m in _QSTART_RE.finditer(text)]
    if len(starts) < 1:
        LAST_ERROR = ("No question markers found - please number the questions as "
                      "Q1., Q2., ... (or 1., 2., ...) in the file")
        return None
    sec_map = _section_marks_map(text)
    raw = []
    for i, s in enumerate(starts):
        e = starts[i + 1] if i + 1 < len(starts) else len(text)
        raw.append((s, _clean_segment(text[s:e])))
    out = []
    for pos, seg in raw:
        is_alt = bool(re.match(r"\s*(?:Q\.?\s*)?\d+_ALT", seg))
        seg_body = _QNUM_LINE_RE.sub("", seg, count=1)
        # split question vs answer at the first Answer:/Solution:/उत्तर: marker
        am = _ANS_SPLIT_RE.search(seg_body)
        if am:
            qpart, apart = seg_body[:am.start()], seg_body[am.end():]
        else:
            qpart, apart = seg_body, ""
        # pull the Explanation: block out of the answer
        expl = ""
        em = _EXPL_RE.search(apart)
        if em:
            expl = apart[em.end():].strip()
            apart_core = apart[:em.start()].strip()
        else:
            apart_core = apart.strip()
        q_en, q_hi = _split_en_hi(qpart)
        a_en, a_hi = _split_en_hi(apart_core)
        e_en, e_hi = _split_en_hi(expl)
        marks = _marks_for(seg, pos, sec_map, test_type)
        if test_type == "mcq":
            stem, opts = _parse_mcq_options(q_en)
            correct = ""
            cm = _CORRECT_LETTER_RE.search(a_en or "")
            if cm and opts:
                idx = "ABCD".index(cm.group(1).upper())
                if idx < len(opts):
                    correct = opts[idx]
            if not correct and a_en:
                correct = a_en.splitlines()[0].strip()[:255]
            stem_hi, opts_hi = _parse_mcq_options(q_hi) if q_hi else ("", [])
            out.append({"question": stem, "question_hi": stem_hi or None,
                        "options": (opts + ["", "", "", ""])[:4],
                        "options_hi": ((opts_hi + ["", "", "", ""])[:4] if opts_hi else None),
                        "correct_option": correct,
                        "explanation": e_en or None, "explanation_hi": e_hi or None,
                        "max_marks": marks})
        else:
            model = a_en
            if e_en:
                model = (model + "\nExplanation:\n" + e_en).strip()
            model_hi = a_hi
            if e_hi:
                model_hi = (model_hi + "\n\u0935\u094d\u092f\u093e\u0916\u094d\u092f\u093e:\n" + e_hi).strip()
            item = {"question": q_en, "question_hi": q_hi or None,
                    "model_answer": model, "model_answer_hi": model_hi or None,
                    "max_marks": marks}
            if is_alt and out:
                # internal-choice alternative: question with question, answer with
                # answer of the parent - separated by an OR line (both languages)
                prev = out[-1]
                prev["question"] = (prev["question"] + "\n\nOR\n\n" + item["question"]).strip()
                if item.get("question_hi"):
                    prev["question_hi"] = ((prev.get("question_hi") or "") +
                                           "\n\n\u0905\u0925\u0935\u093e\n\n" + item["question_hi"]).strip()
                prev["model_answer"] = (prev.get("model_answer", "") +
                                        "\n\nOR\n\n" + item["model_answer"]).strip()
                if item.get("model_answer_hi"):
                    prev["model_answer_hi"] = ((prev.get("model_answer_hi") or "") +
                                               "\n\n\u0905\u0925\u0935\u093e\n\n" + item["model_answer_hi"]).strip()
                continue
            out.append(item)
    out = [q for q in out if (q.get("question") or "").strip()]
    if not out:
        LAST_ERROR = "Could not read any questions from the file"
        return None
    return out
