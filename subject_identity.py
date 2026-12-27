"""Read NIOS identities from the effective syllabus. Never create an enrolment by guessing."""
import re
import unicodedata
import json
from functools import lru_cache
from collections import defaultdict
from syllabus_data import SUBJECTS

_CORE = {str(s["code"]): (str(level), s["name"])
         for level, subjects in SUBJECTS.items() for s in subjects}
_ALIASES = {
    "201 301": ["hin", "हिन्दी", "हिंदी"], "202 302": ["eng", "english language", "अंग्रेजी"],
    "211 311": ["math", "maths", "mathematic", "mathamatics", "mathmatics", "गणित"],
    "212": ["science", "sci", "science technology", "science and tech", "science tech", "sci tech",
            "sci and tech", "sci and technology", "science and tecnology", "विज्ञान", "विज्ञान और प्रौद्योगिकी"],
    "213": ["sst", "social studies", "social sci", "scoial science", "social sciences", "सामाजिक विज्ञान"],
    "214 318": ["eco", "economic"], "215 319": ["bst", "business study", "bus studies", "बिजनेस स्टडीज"],
    "216 321": ["home sci"], "224 320": ["acc", "accounts", "account", "accounting"],
    "229 336": ["deo", "data entry", "date entry", "data entry op", "data entry ops", "data entry operation"],
    "312": ["phy", "phys", "physic", "phycics", "physis", "physcis", "phisycs", "भौतिकी", "भौतिक विज्ञान"],
    "313": ["chem", "chemisty", "chemestry", "रसायन विज्ञान"], "314": ["bio", "biolgy", "जीव विज्ञान"],
    "315": ["hist"], "316": ["geo", "geog"], "317": ["pol sci", "pol science", "political sci", "political sc"],
    "330": ["cs", "computer sci", "comp science", "comp sci", "computer"],
    "373": ["physical education", "physical education yoga", "physical ed and yoga", "pe yoga", "pe and yoga", "physical edu"],
    "333": ["evs", "environment science"], "338": ["intro to law"],
}
_NAMES = defaultdict(list)
for codes, aliases in _ALIASES.items():
    for code in codes.split():
        _NAMES[code].extend(aliases)

@lru_cache(maxsize=512)
def _level(text):
    text = text.strip().casefold()
    hits = set(re.findall(r"(?<![a-z0-9])(10|12)(?:th)?(?![0-9a-z])", text))
    hits.update(re.findall(r"(?:class|std|grade)\s*(10|12)(?:th)?(?!\d)", text))
    if not hits:
        group = re.fullmatch(r"(?:(?:class|grade|std)\s*)?(10|12)\s*[-.]?\s*[a-z]",text)
        if group: return group.group(1)
    if len(hits) == 1:
        return next(iter(hits))
    if hits:
        return ""
    if text in ("x", "class x", "secondary", "matric", "class xth"): return "10"
    if text in ("xii", "class xii", "senior secondary", "sr secondary", "class xiith"): return "12"
    return ""

def normalize_class(value):
    return _level(str(value or ""))

def name_key(text):
    value = unicodedata.normalize("NFKC", str(text or "")).casefold().replace("&", " and ")
    return "".join(x for x in value if x.isalnum() or unicodedata.category(x).startswith('M'))

def _text(value):
    if isinstance(value, dict):
        name = str(value.get("name") or value.get("subject") or value.get("subject_name") or "").strip()
        code = str(value.get("code") or value.get("subject_code") or "").strip()
        lev = normalize_class(value.get("class") or value.get("class_level") or value.get("class_name"))
        return " ".join(p for p in (name, code, "Class "+lev if lev else "") if p)
    return str(value or "").strip()

def _strings(values):
    if isinstance(values,str) and values.strip().startswith("["):
        try: values = json.loads(values)
        except (ValueError, RecursionError): pass
    if not isinstance(values,(list,tuple,set)): values = (values,)
    return tuple(v for v in map(_text,values) if v)

_CODE = re.compile(r"(?<!\d)\d{3}(?!\d)")
_CLASS = re.compile(r"(?i)(?:(?:\bclass|\bgrade|\bstd)\s*[-.:]?\s*(10|12|xii|x)(?:th)?\b|\b(10|12)th\b|\(\s*(10|12)\s*\))")
_DECOR = re.compile(r"(?i)[(\[]\s*(?:theory|practical|recorded|live|english medium|hindi medium)\s*[\])]")
_ENUM = re.compile(r"^\s*\d{1,2}\s*[.)\-:]\s*")
_SPLIT = re.compile(r"[,;|\n/+•]+")
def _info(value):
    value = unicodedata.normalize("NFKC", value)
    value = re.sub(r"^\s*(10|12)\s*[-:]\s*", r"Class \1 ", value)
    value = _ENUM.sub("", value)
    levels = {normalize_class(next(x for x in m.groups() if x)) for m in _CLASS.finditer(value)}
    if len(levels) > 1: return None
    clean = _DECOR.sub(' ', _CLASS.sub(" ",value))
    codes = set(_CODE.findall(clean))
    if len(codes) > 1: return None
    label = _CODE.sub(" ",clean)
    if codes:
        label=re.sub(r"(?i)\b(?:nios|subject|code)\b"," ",label)
    if re.search(r"\d",label): return None
    return name_key(label),next(iter(codes),""),next(iter(levels),"")

class SubjectCatalog:
    def __init__(self, records):
        self.by_code = {}
        self.names = defaultdict(set)
        self.titles = defaultdict(set)
        for level, s in records:
            code = str(s.get('code') or '').strip()
            name = str(s.get('name') or '').strip()
            if not name or not re.fullmatch(r"\d{3}", code): continue
            core = _CORE.get(code)
            if core and core[0] != level: continue
            if code[0] in "23" and level != {'2':'10','3':'12'}[code[0]]: continue
            if code in self.by_code: continue
            item = {"class":level, "code":code, "name":name}
            self.by_code[code] = item
            self.titles[(level, name_key(name))].add(code)
            for v in [name, core[1] if core else "", *_NAMES.get(code, ())]:
                if v: self.names[name_key(v)].add(code)
        self.entries = list(self.by_code.values())
        # No global student data or ORM objects in the memo. Discard on transaction change.
        self._one = lru_cache(maxsize=4096)(self._match)
        self._many = lru_cache(maxsize=2048)(self._resolve_all)
        self.signature = tuple((x["class"], x["code"], x["name"]) for x in self.entries)

    def _match(self, text, level):
        parts = _info(text)
        if not parts: return None
        label, code, explicit = parts
        if explicit and level and explicit != level: return None
        level = level or explicit
        candidates = self.names.get(label, ())
        if code:
            item = self.by_code.get(code)
            if not item or (level and item['class'] != level): return None
            # An explicit code wins over an unknown spelling, never a competing known name.
            if candidates and code not in candidates: return None
            return item
        hits = [self.by_code[c] for c in candidates if not level or level==self.by_code[c]['class']]
        return hits[0] if len(hits)==1 else None

    def resolve(self, value, cls=""):
        return self._one(_text(value), normalize_class(cls))

    def _sequence(self, text, level):
        # Legacy admissions sometimes put a whole list in one cell. Accept only
        # an unambiguous full parse. Never match "Science" inside "Home Science".
        if not level or len(text)>300 or _CLASS.search(text): return ()
        words = text.split()
        if _CODE.search(text) and not all(_CODE.fullmatch(w) for w in words): return ()
        if not 2<=len(words)<=18: return ()
        paths = {len(words): [()]}
        for i in reversed(range(len(words))):
            paths[i] = []
            for j in range(i+1,min(len(words),i+6)+1):
                if not paths[j]: continue
                part = " ".join(words[i:j])
                if _CODE.search(part) and not part.isdigit(): continue
                obj = self._one(part,level)
                if not obj: continue
                for rest in paths[j]:
                    seq = (obj['code'],)+rest
                    if seq not in paths[i]: paths[i].append(seq)
                if len(paths[i])>1: break
        return paths[0][0] if len(paths[0])==1 else ()

    def _resolve_all(self, strings, level):
        codes,issues = {}, {}
        for text in strings:
            # Split multi-subject cells before any fallback from a spelling
            # to a code. A code on the last item cannot identify the whole list.
            parts = [x.strip() for x in _SPLIT.split(text) if x.strip()]
            if not parts: continue
            if len(parts)>1:
                markers = {normalize_class(next(x for x in m.groups() if x))
                           for m in _CLASS.finditer(text)}
                if len(markers)>1 or (markers and level and level not in markers):
                    issues[text]=None
                    continue
                info = _info(text)
                if info and info[0] in self.names:
                    item = self._one(text,level)
                    if item:
                        codes[item['code']]=None
                        continue
                    if info[1] and any(_CODE.fullmatch(x) for x in parts):
                        issues[text]=None
                        continue
            for part in parts:
                item = self._one(part,level)
                if item: codes[item['code']] = None
                else:
                    seq = self._sequence(part,level)
                    if seq:
                        for c in seq: codes[c]=None
                    else: issues[part]=None
        return tuple(codes),tuple(issues)

    def resolve_many(self, values, cls=""):
        strings = tuple(values) if isinstance(values,(list,tuple)) and all(isinstance(x,str) for x in values) else _strings(values)
        codes, issues = self._many(strings, normalize_class(cls))
        return [self.by_code[c] for c in codes],list(issues)

    def class_for(self, values, cls="", class_name=""):
        stored = normalize_class(cls)
        if stored: return stored
        if str(cls or "").strip().lower() not in ("","?","unknown","none","null","-"): return ""
        named = normalize_class(class_name)
        if named: return named
        unique,_ = self.resolve_many(values, "")
        levels = {s["class"] for s in unique}
        return next(iter(levels)) if len(levels)==1 else ""

    def display(self,item):
        if len(self.titles[(item["class"],name_key(item["name"]))])>1:
            return item["name"]+" ("+item["code"]+")"
        return item["name"]

    def enrolled(self, values, cls="", class_name=""):
        level=self.class_for(values,cls,class_name)
        if not level: return "",[],list(dict.fromkeys(_strings(values)))
        found,issues=self.resolve_many(values,level)
        return level,found,issues

    def labels(self, values, cls="", class_name="", preserve=False):
        _,found,issues=self.enrolled(values,cls,class_name)
        return [self.display(s) for s in found]+(issues if preserve else [])

def catalog(db, include_hidden=False):
    from syllabus_routes import subject_list
    cache = db.info
    key = ("mvs-subject-catalog",bool(include_hidden))
    old = cache.get(key)
    if old and old[0] is db.get_transaction() and old[0] is not None: return old[1]
    cat = SubjectCatalog((level,s) for level in ("10","12")
                         for s in subject_list(db,level,include_hidden=include_hidden))
    cache[key]=(db.get_transaction(),cat)
    return cat


def active_options(db, level):
    """Only active course offerings. Preserve staff-set mode and the actual row ID."""
    from models import AvailableSubject as A
    cls = normalize_class(level)
    if not cls: return []
    cat = catalog(db)
    rows = db.query(A).filter(A.is_active.is_(True), A.class_level==cls).order_by(A.id)
    result = {}
    for row in rows:
        item = cat.resolve({"name":row.name,"code":row.code},cls)
        if not item: continue
        c = item["code"]
        if c not in result:
            result[c] = dict(id=row.id, name=cat.display(item), code=c, mode=row.mode or "live")
    return list(result.values())

def validated_labels(db, level, subjects, previous=(), *, active_only=False):
    """Reject new unknown subjects. An unrelated profile edit may retain a legacy label."""
    from fastapi import HTTPException
    cls = normalize_class(level)
    if not isinstance(subjects,list):
        raise HTTPException(422,"Choose subjects from the list.")
    if not subjects: return []
    cat = catalog(db)
    if not cls:
        raise HTTPException(422,"Select Class 10 or Class 12 before choosing subjects.")
    items, issues = cat.resolve_many(subjects,cls)
    old = set(cat.labels(previous,cls,preserve=True)) if previous else set()
    if any(x not in old for x in issues) or not (items or issues):
        raise HTTPException(422,"Choose a registered subject for Class "+cls+". Check the class and subject code.")
    if active_only:
        offered = {x["code"] for x in active_options(db,cls)}
        if any(x['code'] not in offered and cat.display(x) not in old for x in items):
            raise HTTPException(422,"Choose an available subject for Class "+cls+".")
    return [cat.display(x) for x in items]+issues

