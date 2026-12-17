"""
SHNQ hujjatlarini lex.uz ko'rinishida ko'rsatish uchun yordamchi modul.

1. parse_document()  — .docx faylni bloklar ro'yxatiga aylantiradi
   (paragraf, sarlavha, jadval, rasm). Lex.uz dan olingan Word fayldagi
   "(... tahririda)" izohlari oldingi bandga biriktiriladi, ishlamaydigan
   "Oldingi tahrirga qarang" yozuvlari olib tashlanadi.
2. rebuild_chain()   — bitta SHNQ ning bitta tildagi barcha tahrirlarini sana
   bo'yicha tartiblab, har birini oldingisi bilan solishtiradi va o'zgargan
   bandlarga tarix (hist) yozadi: qachon, qaysi hujjat bilan, oldingi matn.

Blok tuzilishi:
    {
        "id": "b12",
        "t": "p" | "h" | "table" | "removed",
        "html": "...",                  # xavfsiz, server o'zi yasagan HTML
        "align": "left|center|right|justify",
        "lvl": 1 | 2,                   # faqat sarlavhalar uchun
        "text": "...",                  # faqat sarlavhalar uchun (mundarija)
        "notes": ["(... tahririda)"],   # Word fayldagi izohlar
        "lexprev": true,                # Word faylda "Oldingi tahrirga qarang" bo'lgan
        "hist": [{"e", "date", "note", "kind": changed|added|removed, "prev"}],
        "key": "..."                    # solishtirish kaliti (API ga berilmaydi)
    }
Rasm manzillari HTML ichida "{{MEDIA}}FILES/..." ko'rinishida saqlanadi,
frontend uni MEDIA_URL bilan almashtiradi.
"""
import hashlib
import html
import logging
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
from difflib import SequenceMatcher

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = (".docx", ".doc", ".rtf", ".htm", ".html")
MEDIA_PLACEHOLDER = "{{MEDIA}}"

M_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
A_BLIP = "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
V_IMAGEDATA = "{urn:schemas-microsoft-com:vml}imagedata"
R_EMBED = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
R_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
WP_NS = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
MC_NS = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
V_NS = "{urn:schemas-microsoft-com:vml}"
EMU_PER_PT = 12700
COL_BREAK = "\x01"  # ko'p ustunli bo'limdagi ustun uzilishi (vaqtinchalik belgi, natijada qolmaydi)
# VML o'lcham birliklari -> punkt
_VML_UNITS = {"pt": 1, "in": 72, "cm": 72 / 2.54, "mm": 72 / 25.4, "px": 0.75, "pc": 12, "": 0.75}

WEB_IMAGE_EXT = {"png", "jpg", "jpeg", "gif", "bmp", "webp", "svg"}

_APOS = str.maketrans({"‘": "'", "’": "'", "ʻ": "'", "ʼ": "'", "`": "'", "´": "'"})

PREV_LINK_RE = re.compile(
    r"^(oldingi tahrirga qarang|олдинги таҳрирга қаранг|см\.? предыдущую редакцию)\.?$"
)
NOTE_KEYWORDS_RE = re.compile(
    r"tahririda|таҳририда|редакци|to'ldirilgan|тўлдирилган|дополнен|chiqarilgan|чиқарилган|"
    r"исключен|o'zgartirilgan|ўзгартирилган|изменен|kuchini yo'qotgan|кучини йўқотган|утратил"
)
CHAPTER_RE = re.compile(
    r"^("
    r"(\d+|[ivxlc]+)\s*[-‑–]?\s*(bob|боб|bo'lim|бўлим|qism|қисм|глава|раздел|часть)\b"
    r"|(глава|раздел|часть|bob|боб)\s+(\d+|[ivxlc]+)\b"
    r"|(\d+\s*[-‑–]?\s*)?(ilova|илова|приложение)\b"
    r")"
)
HEADING_STYLE_RE = re.compile(r"^(heading|заголовок)\s*(\d)")


LANG_CODES = ("uz", "kr", "ru")
_LATIN_RE = re.compile(r"[a-z]")
_CYR_RE = re.compile(r"[а-яёўқғҳ]")
_UZ_CYR_RE = re.compile(r"[ўқғҳ]")
_RU_ONLY_RE = re.compile(r"[ыщ]")


def detect_lang(blocks):
    """
    Matn tilini aniqlaydi: "uz" (o'zbek lotin), "kr" (o'zbek kirill) yoki "ru".
    Kirillda o'zbekcha uchun ў/қ/ғ/ҳ, ruscha uchun ы/щ harflari hal qiladi.
    """
    text = " ".join(b.get("key", "") for b in blocks)[:300000]
    latin = len(_LATIN_RE.findall(text))
    cyr = len(_CYR_RE.findall(text))
    if latin > cyr:
        return "uz"
    return "kr" if len(_UZ_CYR_RE.findall(text)) > len(_RU_ONLY_RE.findall(text)) else "ru"


def resolve_lang(chosen, raw_blocks):
    """
    Admin tanlagan til bilan matndan aniqlangan tilni solishtiradi.
    "auto" yoki noma'lum bo'lsa — aniqlangani. O'zbekcha tanlanib, yozuvi (lotin/kirill)
    noto'g'ri bo'lsa ham aniqlangani olinadi; ruscha/o'zbekcha tanlovi esa hurmat qilinadi.
    """
    detected = detect_lang(raw_blocks)
    if chosen not in LANG_CODES:
        return detected
    if chosen in ("uz", "kr") and detected in ("uz", "kr"):
        return detected
    return chosen


def normalize(text):
    return re.sub(r"\s+", " ", (text or "").translate(_APOS)).strip().lower()


# ---------------- kirill -> lotin (o'zbek) ----------------
_CYR2LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "ё": "yo", "ж": "j", "з": "z",
    "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p",
    "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "x", "ч": "ch", "ш": "sh",
    "щ": "sh", "ъ": "ʼ", "ы": "i", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "ў": "oʻ", "қ": "q", "ғ": "gʻ", "ҳ": "h",
}
_CYR_VOWELS = set("аеёиоуэюяўы")
_CYR_WORD_RE = re.compile(r"[а-яёўқғҳ]+", re.IGNORECASE)
_HTML_TOKEN_RE = re.compile(r"(<[^>]*>|&#?\w+;)")


def _latin_word(word):
    return "".join(_latin_chars(word))


def _latin_chars(word):
    """Har bir kirill harfning lotincha ko'rinishi (ro'yxat uzunligi = so'z uzunligi)."""
    out = []
    for i, ch in enumerate(word):
        low = ch.lower()
        prev = word[i - 1].lower() if i else ""
        if low == "е":
            lat = "ye" if not prev or prev in _CYR_VOWELS or prev in "ъь" else "e"
        elif low == "ц":
            lat = "ts" if prev and prev in _CYR_VOWELS else "s"
        else:
            lat = _CYR2LAT.get(low, ch)
        if ch != low and lat:
            # Butun so'z katta harfda bo'lsa (ШНҚ) — "SH", aks holda "Sh"
            neighbours = word[max(i - 1, 0):i] + word[i + 1:i + 2]
            whole_upper = any(c.isalpha() and c.isupper() for c in neighbours) and len(word) > 1
            lat = lat.upper() if whole_upper else lat[0].upper() + lat[1:]
        out.append(lat)
    return out


# ---------------- gradus belgisi: "˚S", "°С" (kirill С), "º C" -> "°C" ----------------
# Kirill С lotinga "S" bo'lib o'girilib ketardi (0 ˚S gacha); ba'zi fayllarda ° o'rniga ˚ (U+02DA) yoki º ishlatilgan.
# Gradus va harf orasida bo'shliq yoki HTML teg (<sup>...</sup>) bo'lishi mumkin — ular saqlanadi.
# Word da gradus ko'pincha yuqori indeksdagi "о"/"0" harfi bilan yoziladi: t<sup>о</sup>С
_DEG_MARK = r"(?:[°˚º]|&deg;|&#176;|&#x[bB]0;|<sup>\s*[оОoO0°˚º]\s*</sup>)"
_DEG_GAP = r"((?:\s|&nbsp;|&#160;|<[^<>]*>)*?)"
_DEG_END = r"(?![A-Za-zА-Яа-яЁёЎўҚқҒғҲҳʻʼ'’`])"
_DEG_C_RE = re.compile(_DEG_MARK + _DEG_GAP + "[СSCсc]" + _DEG_END)
_DEG_C_KEY_RE = re.compile(_DEG_MARK + _DEG_GAP + "[сsc]" + _DEG_END)  # key — kichik harfli normallashgan matn


def fix_degrees(text, key=False):
    """Selsiy gradusini bir xil "°C" ko'rinishiga keltiradi; ˚ -> °. HTML da ham, oddiy matnda ham ishlaydi."""
    if not text or not isinstance(text, str) or not ("°" in text or "˚" in text or "º" in text or "&" in text or "<sup>" in text):
        return text
    regex = _DEG_C_KEY_RE if key else _DEG_C_RE
    text = regex.sub(lambda m: "°" + m.group(1) + ("c" if key else "C"), text)
    return text.replace("˚", "°")


def fix_degrees_deep(value, key=False):
    """JSON (raw_blocks, blocks, toc) ichidagi barcha matnlarni tuzatadi. "key" maydonlari — kichik harfda."""
    if isinstance(value, str):
        return fix_degrees(value, key=key)
    if isinstance(value, list):
        return [fix_degrees_deep(v) for v in value]
    if isinstance(value, dict):
        return {k: fix_degrees_deep(v, key=(k == "key")) for k, v in value.items()}
    return value


def to_latin(text):
    """O'zbekcha kirill matnni lotinga o'giradi (lotin harflar, raqamlar o'zgarmaydi)."""
    if not text:
        return text
    text = fix_degrees(text)  # avval: "°С" dagi kirill С lotincha "S" bo'lib qolmasin
    return _CYR_WORD_RE.sub(lambda m: _latin_word(m.group(0)), text)


def html_to_latin(markup):
    """HTML ichidagi faqat matnni o'giradi — teglar, atributlar va &entity; lar tegilmaydi."""
    if not markup:
        return markup
    markup = fix_degrees(markup)  # gradus va С teg bilan ajralgan bo'lishi mumkin (°<span>С</span>)
    return "".join(
        part if _HTML_TOKEN_RE.fullmatch(part) else to_latin(part)
        for part in _HTML_TOKEN_RE.split(markup)
    )


def blocks_to_latin(blocks):
    """raw_blocks nusxasini lotinga o'girib qaytaradi (key qayta normallashtiriladi)."""
    result = []
    for block in blocks:
        b = dict(block)
        if b.get("html"):
            b["html"] = html_to_latin(b["html"])
        if b.get("text"):
            b["text"] = to_latin(b["text"])
        if b.get("notes"):
            b["notes"] = [html_to_latin(n) for n in b["notes"]]
        if b.get("key"):
            b["key"] = normalize(to_latin(b["key"]))
        result.append(b)
    return result


def _esc(text):
    return html.escape(text, quote=False)


def _flag(rpr, tag):
    """w:b, w:i kabi bayroq: True/False, yoki belgilanmagan bo'lsa None."""
    if rpr is None:
        return None
    el = rpr.find(qn(tag))
    if el is None:
        return None
    return el.get(qn("w:val")) not in ("0", "false", "off", "none")


class _Out:
    """Paragraf ichidagi bo'laklar: (format, html) va statistikasi."""

    def __init__(self):
        self.segs = []
        self.plain = []
        self.bold_chars = 0
        self.total_chars = 0

    def add_text(self, fmt, text):
        if not text:
            return
        self.segs.append((fmt, _esc(text)))
        self.plain.append(text)
        n = len(text.strip())
        self.total_chars += n
        if fmt and fmt[0]:
            self.bold_chars += n

    def add_raw(self, raw_html, plain=""):
        self.segs.append((None, raw_html))
        if plain:
            self.plain.append(plain)

    def extend(self, other):
        self.segs.extend(other.segs)
        self.plain.extend(other.plain)
        self.bold_chars += other.bold_chars
        self.total_chars += other.total_chars

    def render(self):
        # Bir xil formatdagi qo'shni bo'laklarni birlashtiramiz
        merged = []
        for fmt, piece in self.segs:
            if merged and merged[-1][0] == fmt and fmt is not None:
                merged[-1] = (fmt, merged[-1][1] + piece)
            else:
                merged.append((fmt, piece))
        parts = []
        for fmt, piece in merged:
            if fmt:
                bold, italic, underline, strike, valign = fmt[:5]
                size, caps, color = (tuple(fmt[5:8]) + (None, False, None))[:3]
                css = []
                if size and abs(size - 1) >= 0.05:
                    css.append(f"font-size:{size:.2f}em")
                if caps:
                    css.append("text-transform:uppercase")
                if color:
                    css.append(f"color:#{color}")
                if css:
                    piece = f'<span style="{";".join(css)}">{piece}</span>'
                if valign == "superscript":
                    piece = f"<sup>{piece}</sup>"
                elif valign == "subscript":
                    piece = f"<sub>{piece}</sub>"
                if strike:
                    piece = f"<s>{piece}</s>"
                if underline:
                    piece = f"<u>{piece}</u>"
                if italic:
                    piece = f"<i>{piece}</i>"
                if bold:
                    piece = f"<b>{piece}</b>"
            parts.append(piece)
        # Sahifa uzilishidan qolgan bosh/oxirdagi <br> lar kerak emas
        return re.sub(r"^(\s*<br>)+|(<br>\s*)+$", "", "".join(parts).strip()).strip()

    @property
    def text(self):
        return re.sub(r"\s+", " ", "".join(self.plain)).strip()


def _val(el, tag, attr="w:val"):
    """el ichidagi <tag w:val="..."> qiymati (bo'lmasa None)."""
    if el is None:
        return None
    child = el.find(qn(tag))
    return None if child is None else child.get(qn(attr))


_RU_LETTERS = "абвгдежзиклмнопрстуфхцчшщэюя"  # Word "russianLower" ro'yxati (ё, й, ъ, ы, ь siz)


def _roman(n):
    out = ""
    for value, letters in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
                           (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while n >= value:
            out += letters
            n -= value
    return out


def _num_text(n, fmt):
    if fmt in ("lowerLetter", "upperLetter"):
        letter = "abcdefghijklmnopqrstuvwxyz"[(n - 1) % 26] * ((n - 1) // 26 + 1)
        return letter.upper() if fmt == "upperLetter" else letter
    if fmt in ("russianLower", "russianUpper"):
        letter = _RU_LETTERS[(n - 1) % len(_RU_LETTERS)] * ((n - 1) // len(_RU_LETTERS) + 1)
        return letter.upper() if fmt == "russianUpper" else letter
    if fmt in ("lowerRoman", "upperRoman"):
        roman = _roman(n)
        return roman.upper() if fmt == "upperRoman" else roman
    if fmt == "decimalZero":
        return f"{n:02d}"
    return str(n)


class _Numbering:
    """
    Word avtomatik raqamlashi (1., 1.1., a), б), I. ...). Bu raqamlar matnda yo'q — numbering.xml
    dagi qoidalar bo'yicha hisoblanadi. Hisoblagich abstractNum bo'yicha yuritiladi (Word kabi:
    bir ro'yxatning turli numId lari raqamlashni davom ettiradi), startOverride bo'lsa — alohida.
    """

    def __init__(self, doc):
        self.nums = {}
        self.counters = {}
        try:
            root = doc.part.numbering_part.element
        except Exception:
            return
        abstract = {}
        for an in root.findall(qn("w:abstractNum")):
            levels = {}
            for lvl in an.findall(qn("w:lvl")):
                try:
                    ilvl = int(lvl.get(qn("w:ilvl"), "0"))
                    start = int(_val(lvl, "w:start") or 1)
                except ValueError:
                    continue
                text_el = lvl.find(qn("w:lvlText"))
                levels[ilvl] = {
                    "fmt": _val(lvl, "w:numFmt") or "decimal",
                    "text": text_el.get(qn("w:val"), "") if text_el is not None else f"%{ilvl + 1}.",
                    "start": start,
                    "suff": _val(lvl, "w:suff") or "tab",
                    "legal": lvl.find(qn("w:isLgl")) is not None,
                    "ppr": lvl.find(qn("w:pPr")),
                }
            abstract[an.get(qn("w:abstractNumId"))] = levels
        for num in root.findall(qn("w:num")):
            aid = _val(num, "w:abstractNumId")
            levels = {k: dict(v) for k, v in abstract.get(aid, {}).items()}
            restart = False
            for ov in num.findall(qn("w:lvlOverride")):
                start = _val(ov, "w:startOverride")
                try:
                    ilvl = int(ov.get(qn("w:ilvl"), "0"))
                except ValueError:
                    continue
                if start is not None and ilvl in levels:
                    levels[ilvl]["start"] = int(start)
                    restart = True
            nid = num.get(qn("w:numId"))
            self.nums[nid] = {"levels": levels, "key": f"n{nid}" if restart else f"a{aid}"}

    def level(self, num_id, ilvl):
        num = self.nums.get(num_id)
        return num["levels"].get(ilvl) if num else None

    def label(self, num_id, ilvl):
        num = self.nums.get(num_id)
        if not num or ilvl not in num["levels"]:
            return ""
        levels = num["levels"]
        counters = self.counters.setdefault(num["key"], {})
        level = levels[ilvl]
        counters[ilvl] = counters[ilvl] + 1 if ilvl in counters else level["start"]
        for deeper in [k for k in counters if k > ilvl]:
            del counters[deeper]
        if level["fmt"] == "none":
            return ""
        if level["fmt"] == "bullet":
            text = "•"
        else:
            def part(m):
                i = int(m.group(1)) - 1
                lv = levels.get(i, {"start": 1, "fmt": "decimal"})
                n = counters.get(i, lv["start"])
                return _num_text(n, "decimal" if level["legal"] else lv["fmt"])

            text = re.sub(r"%([1-9])", part, level["text"])
        if not text.strip():
            return ""
        return text + {"nothing": "", "space": " "}.get(level["suff"], " ")


def _twips(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


class DocxParser:
    """
    Word (.docx) -> bloklar. Hujjat Word'dagidek ko'rinishi uchun har bir paragrafning
    tekislanishi, chekinishlari, oraliqlari, avtomatik raqami, shrift o'lchami, qalin/kursiv/
    bosh harf va rangi olinadi. Har bir xususiyat Word qoidasi bo'yicha qidiriladi:
    paragrafning o'zi -> raqamlash darajasi -> uslub (basedOn zanjiri) -> hujjat standarti (docDefaults).
    """

    def __init__(self, path, image_saver):
        self.doc = Document(path)
        self.part = self.doc.part
        self.image_saver = image_saver
        styles = self.doc.styles.element
        self.style_el = {s.get(qn("w:styleId")): s for s in styles.findall(qn("w:style"))}
        self.default_pstyle = next(
            (sid for sid, s in self.style_el.items()
             if s.get(qn("w:type")) == "paragraph" and s.get(qn("w:default")) in ("1", "true", "on")),
            None,
        )
        defaults = styles.find(qn("w:docDefaults"))
        self.ppr_default = defaults.find(f"{qn('w:pPrDefault')}/{qn('w:pPr')}") if defaults is not None else None
        self.rpr_default = defaults.find(f"{qn('w:rPrDefault')}/{qn('w:rPr')}") if defaults is not None else None
        self.numbering = _Numbering(self.doc)
        self._chains = {}
        base = self._prop(self._rpr_chain(None, self.default_pstyle), "w:sz")
        self.base_hp = _twips(base) or 22  # yarim punktlarda; standart 11 pt
        self.base_pt = self.base_hp / 2
        self._build_sections()

    # ---------- uslublar zanjiri ----------
    def _chain(self, style_id):
        if style_id in self._chains:
            return self._chains[style_id]
        chain, seen, sid = [], set(), style_id
        while sid and sid not in seen and sid in self.style_el:
            seen.add(sid)
            el = self.style_el[sid]
            chain.append(el)
            sid = _val(el, "w:basedOn")
        self._chains[style_id] = chain
        return chain

    def _style_name(self, style_id):
        chain = self._chain(style_id)
        return ((_val(chain[0], "w:name") or "") if chain else "").lower()

    @staticmethod
    def _prop(prs, tag, attr="w:val"):
        """Birinchi aniqlangan qiymat (atribut bo'yicha — Word ham shunday birlashtiradi)."""
        for pr in prs:
            if pr is None:
                continue
            el = pr.find(qn(tag))
            if el is not None and el.get(qn(attr)) is not None:
                return el.get(qn(attr))
        return None

    @staticmethod
    def _on(prs, tag):
        """Yoqilgan/o'chirilgan bayroq (w:b, w:caps ...): True/False, aniqlanmasa None."""
        for pr in prs:
            if pr is None:
                continue
            el = pr.find(qn(tag))
            if el is not None:
                return el.get(qn("w:val")) not in ("0", "false", "off", "none")
        return None

    def _rpr_chain(self, rpr, pstyle_id, rstyle_id=None):
        prs = [rpr]
        prs += [s.find(qn("w:rPr")) for s in self._chain(rstyle_id)] if rstyle_id else []
        prs += [s.find(qn("w:rPr")) for s in self._chain(pstyle_id)]
        prs.append(self.rpr_default)
        return prs

    # ---------- bo'limlar (sahifa o'lchami, hoshiyalar) ----------
    def _build_sections(self):
        """Har bir yuqori darajadagi element -> o'z bo'limining (sahifa eni, chap, o'ng hoshiya) twips."""
        body = self.doc.element.body

        def metrics(sect):
            """{"page_w", "mar_l", "mar_r", "cols": [(boshlanish, eni), ...]} — hammasi twips."""
            pg = sect.find(qn("w:pgSz")) if sect is not None else None
            mar = sect.find(qn("w:pgMar")) if sect is not None else None
            page_w = (_twips(pg.get(qn("w:w"))) if pg is not None else None) or 11906
            mar_l = (_twips(mar.get(qn("w:left"))) if mar is not None else None) or 0
            mar_r = (_twips(mar.get(qn("w:right"))) if mar is not None else None) or 0
            text_w = max(1, page_w - mar_l - mar_r)
            cols_el = sect.find(qn("w:cols")) if sect is not None else None
            cols = [(0, text_w)]
            if cols_el is not None:
                num = _twips(cols_el.get(qn("w:num"))) or 1
                space = _twips(cols_el.get(qn("w:space"))) or 720
                explicit = cols_el.findall(qn("w:col"))
                if num > 1 and explicit and cols_el.get(qn("w:equalWidth")) in ("0", "false", "off"):
                    cols, x = [], 0
                    for c in explicit:
                        w = _twips(c.get(qn("w:w"))) or 0
                        cols.append((x, w))
                        x += w + (_twips(c.get(qn("w:space"))) or 0)
                elif num > 1:
                    w = max(1, (text_w - space * (num - 1)) // num)
                    cols = [(i * (w + space), w) for i in range(num)]
            typ = sect.find(qn("w:type")) if sect is not None else None
            return {
                "page_w": page_w, "mar_l": mar_l, "mar_r": mar_r, "text_w": text_w, "cols": cols,
                "type": (typ.get(qn("w:val")) if typ is not None else None) or "nextPage",
            }

        sect_of, pending = {}, []
        for ch in body:
            if ch.tag == qn("w:sectPr"):
                continue
            pending.append(ch)
            ppr = ch.find(qn("w:pPr")) if ch.tag == qn("w:p") else None
            sect = ppr.find(qn("w:sectPr")) if ppr is not None else None
            if sect is not None:
                m = metrics(sect)
                for el in pending:
                    sect_of[el] = m
                pending = []
        m = metrics(body.find(qn("w:sectPr")))
        for el in pending:
            sect_of[el] = m
        self._sect_of = sect_of
        self._sect = m
        self._col = 0  # ko'p ustunli bo'limda joriy ustun (ustun uzilishida oshadi)
        self._para_ind = (0, 0)  # joriy paragrafning chap/o'ng chekinishi (twips)

    def _emu_em(self, emu):
        return round(emu / EMU_PER_PT / self.base_pt, 3)

    # ---------- rasm va shakllar ----------
    def _image_src(self, rid):
        """Rasmni saqlaydi: (src, digest) yoki brauzer ko'rsatolmaydigan bo'lsa None."""
        if not rid or rid not in self.part.related_parts:
            return None
        img_part = self.part.related_parts[rid]
        ext = os.path.splitext(str(img_part.partname))[1].lstrip(".").lower()
        if ext not in WEB_IMAGE_EXT:
            return None  # EMF/WMF brauzerda ko'rinmaydi
        blob = img_part.blob
        digest = hashlib.sha1(blob).hexdigest()[:12]
        name = self.image_saver(blob, ext, digest)
        return f"{MEDIA_PLACEHOLDER}{_esc(name)}", digest

    def _objects(self, el, out):
        """w:drawing / w:pict / w:object / mc:AlternateContent -> rasm/shakl HTML.
        AlternateContent'da faqat bitta variant olinadi (avval Choice, bo'sh bo'lsa Fallback) —
        aks holda bitta pechat ikki marta (ustma-ust) chiqadi."""
        tag = el.tag
        if tag == f"{MC_NS}AlternateContent":
            for variant in (el.find(f"{MC_NS}Choice"), el.find(f"{MC_NS}Fallback")):
                if variant is None:
                    continue
                before = len(out.segs)
                for ch in variant:
                    self._objects(ch, out)
                if len(out.segs) > before:
                    return
        elif tag == qn("w:drawing"):
            for ch in el:
                if ch.tag in (f"{WP_NS}inline", f"{WP_NS}anchor"):
                    self._dml_object(ch, out)
        elif tag in (qn("w:pict"), qn("w:object")):
            self._vml_object(el, out)

    def _dml_object(self, holder, out):
        ext = holder.find(f"{WP_NS}extent")
        try:
            cx, cy = int(ext.get("cx")), int(ext.get("cy"))
        except (AttributeError, TypeError, ValueError):
            cx = cy = 0
        gdata = holder.find(f"{A_NS}graphic/{A_NS}graphicData")
        if gdata is None or not cx or not cy:
            return
        plain = []
        inner = ""
        for ch in gdata:
            inner += self._dml_node(ch, plain, None)
        if not inner:
            return
        w_em, h_em = self._emu_em(cx), self._emu_em(cy)
        box_style = f"width:{w_em}em;aspect-ratio:{cx}/{cy}"
        if holder.tag == f"{WP_NS}anchor":
            html_ = self._anchored(holder, cx, cy, box_style, inner)
        else:
            html_ = f'<span class="docx-obj" style="{box_style}">{inner}</span>'
        out.add_raw(html_, " ".join(p for p in plain if p))

    def _anchored(self, anchor, cx, cy, box_style, inner):
        """Suzib yuruvchi (anchor) rasm: Word'dagi joyiga qo'yiladi — pechatlar imzo ustida turadi."""
        sect = self._sect
        cols = sect["cols"]
        col_x, col_w0 = cols[min(self._col, len(cols) - 1)]
        mar_l = sect["mar_l"] + col_x  # joriy ustunning sahifadagi chap cheti
        ind_l, ind_r = self._para_ind
        col_w = max(1, col_w0 - ind_l - ind_r)  # twips
        obj_w = cx / EMU_PER_PT * 20

        def offset(pos):
            if pos is None:
                return None, None
            off = pos.find(f"{WP_NS}posOffset")
            align = pos.find(f"{WP_NS}align")
            try:
                value = int(off.text) / EMU_PER_PT * 20 if off is not None else None
            except (TypeError, ValueError):
                value = None
            return value, (align.text if align is not None else None)

        h_pos = anchor.find(f"{WP_NS}positionH")
        h_off, h_align = offset(h_pos)
        h_from = h_pos.get("relativeFrom") if h_pos is not None else "column"
        if h_off is not None:
            if h_from in ("page", "leftMargin", "outsideMargin", "insideMargin"):
                left = h_off - mar_l - ind_l
            elif h_from == "margin":
                left = h_off - col_x - ind_l
            else:  # column, character
                left = h_off - ind_l
        elif h_align in ("right", "outside"):
            left = col_w - obj_w
        elif h_align == "center":
            left = (col_w - obj_w) / 2
        else:
            left = 0
        # Paragraf chekinishidan chapga chiqishi mumkin (ustun chetigacha), o'ngdan ustundan chiqmaydi
        left_pct = round(max(-ind_l, min(left, col_w - obj_w)) / col_w * 100, 2)

        v_pos = anchor.find(f"{WP_NS}positionV")
        v_off, _ = offset(v_pos)
        v_from = v_pos.get("relativeFrom") if v_pos is not None else "paragraph"
        top_em = 0
        if v_off is not None and v_from in ("paragraph", "line"):
            top_em = round(v_off / 20 / self.base_pt, 3)

        wrap = next(
            (ch.tag[len(WP_NS):] for ch in anchor if ch.tag.startswith(WP_NS) and ch.tag[len(WP_NS):].startswith("wrap")),
            "wrapNone",
        )
        behind = anchor.get("behindDoc") in ("1", "true")
        if wrap == "wrapNone" or behind:
            z = 0 if behind else 2
            return (
                f'<span class="docx-obj docx-abs" style="{box_style};left:{left_pct}%;top:{top_em}em;z-index:{z}">'
                f"{inner}</span>"
            )
        if wrap == "wrapTopAndBottom":
            return f'<span class="docx-obj docx-block" style="{box_style};margin-left:{left_pct}%">{inner}</span>'
        side = "right" if left + obj_w / 2 > col_w / 2 else "left"
        return f'<span class="docx-obj docx-float-{side}" style="{box_style}">{inner}</span>'

    @staticmethod
    def _xfrm(sppr):
        xfrm = sppr.find(f"{A_NS}xfrm") if sppr is not None else None
        if xfrm is None:
            return None
        off, ext = xfrm.find(f"{A_NS}off"), xfrm.find(f"{A_NS}ext")
        try:
            return (
                int(off.get("x")) if off is not None else 0,
                int(off.get("y")) if off is not None else 0,
                int(ext.get("cx")),
                int(ext.get("cy")),
            )
        except (AttributeError, TypeError, ValueError):
            return None

    @staticmethod
    def _color(fill_parent):
        """a:solidFill/a:srgbClr -> '#RRGGBB'; to'ldirish yo'q bo'lsa None."""
        if fill_parent is None:
            return None
        fill = fill_parent.find(f"{A_NS}solidFill")
        if fill is None:
            return None
        rgb = fill.find(f"{A_NS}srgbClr")
        val = (rgb.get("val") or "").upper() if rgb is not None else ""
        return f"#{val}" if re.fullmatch(r"[0-9A-F]{6}", val) else "#000000"

    def _dml_node(self, node, plain, frame):
        """
        DrawingML element -> HTML. frame — guruh ichida bo'lsa (chOffX, chOffY, chExtX, chExtY):
        element guruh ichida foizlarda absolyut joylashadi; frame=None — butun quti (100%).
        """
        local = node.tag.rsplit("}", 1)[-1]
        if local == "pic":
            sppr = node.find("{http://schemas.openxmlformats.org/drawingml/2006/picture}spPr")
            blip = node.find(f".//{A_BLIP}")
            src = self._image_src(blip.get(R_EMBED)) if blip is not None else None
            if not src:
                return ""
            plain.append(f"[img:{src[1]}]")
            return f'<img src="{src[0]}" alt="" loading="lazy" style="{self._place(sppr, frame)}">'
        if local in ("wgp", "grpSp"):
            gsppr = node.find(f"{node.tag.rsplit('}', 1)[0]}}}grpSpPr")
            xfrm = gsppr.find(f"{A_NS}xfrm") if gsppr is not None else None
            ch_frame = None
            if xfrm is not None:
                choff, chext = xfrm.find(f"{A_NS}chOff"), xfrm.find(f"{A_NS}chExt")
                try:
                    ch_frame = (int(choff.get("x")), int(choff.get("y")), int(chext.get("cx")), int(chext.get("cy")))
                except (AttributeError, TypeError, ValueError):
                    ch_frame = None
            if not ch_frame or not ch_frame[2] or not ch_frame[3]:
                ext = self._xfrm(gsppr)
                ch_frame = (0, 0, ext[2], ext[3]) if ext and ext[2] and ext[3] else (0, 0, 1, 1)
            inner = "".join(self._dml_node(ch, plain, ch_frame) for ch in node)
            if local == "wgp":
                return inner
            return f'<span class="docx-grp" style="{self._place(gsppr, frame)}">{inner}</span>'
        if local == "wsp":
            return self._shape(node, plain, frame)
        return ""

    def _place(self, sppr, frame):
        if frame is None:
            return "left:0;top:0;width:100%;height:100%"
        box = self._xfrm(sppr)
        if not box:
            return "left:0;top:0;width:100%;height:100%"
        fx, fy, fw, fh = frame
        x, y, w, h = box
        pct = lambda v, total: round(v / total * 100, 3)  # noqa: E731
        return f"left:{pct(x - fx, fw)}%;top:{pct(y - fy, fh)}%;width:{pct(w, fw)}%;height:{pct(h, fh)}%"

    def _shape(self, wsp, plain, frame):
        ns = wsp.tag.rsplit("}", 1)[0] + "}"
        sppr = wsp.find(f"{ns}spPr")
        place = self._place(sppr, frame)
        parts = []
        box = self._xfrm(sppr)
        fill = self._color(sppr)
        ln = sppr.find(f"{A_NS}ln") if sppr is not None else None
        stroke = None if ln is None or ln.find(f"{A_NS}noFill") is not None else self._color(ln)
        try:
            ln_w = int(ln.get("w")) if ln is not None and ln.get("w") else 9525
        except ValueError:
            ln_w = 9525

        cust = sppr.find(f"{A_NS}custGeom") if sppr is not None else None
        if cust is not None and (fill or stroke):
            # Vektor shakl (ramka, chiziq) -> SVG
            for path in cust.iter(f"{A_NS}path"):
                try:
                    pw = int(path.get("w") or (box[2] if box else 0))
                    ph = int(path.get("h") or (box[3] if box else 0))
                except ValueError:
                    continue
                if not pw or not ph:
                    continue
                d = []
                for cmd in path:
                    name = cmd.tag.rsplit("}", 1)[-1]
                    pts = " ".join(f'{p.get("x")} {p.get("y")}' for p in cmd.findall(f"{A_NS}pt"))
                    code = {"moveTo": "M", "lnTo": "L", "cubicBezTo": "C", "quadBezTo": "Q", "close": "Z"}.get(name)
                    if code:
                        d.append(f"{code}{pts}")
                if not d:
                    continue
                sw = ln_w * pw / box[2] if box and box[2] else ln_w
                parts.append(
                    f'<svg viewBox="0 0 {pw} {ph}" preserveAspectRatio="none" overflow="visible">'
                    f'<path d="{" ".join(d)}" fill="{fill or "none"}" '
                    f'stroke="{stroke or "none"}" stroke-width="{round(sw)}"/></svg>'
                )
        elif fill or stroke:
            css = []
            if fill:
                css.append(f"background:{fill}")
            if stroke:
                css.append(f"border:{max(1, round(ln_w / 9525))}px solid {stroke}")
            prst = sppr.find(f"{A_NS}prstGeom")
            if prst is not None and prst.get("prst") in ("ellipse", "flowChartConnector"):
                css.append("border-radius:50%")
            parts.append(f'<span class="docx-fill" style="{";".join(css)}"></span>')

        txbx = wsp.find(f"{ns}txbx/{qn('w:txbxContent')}")
        if txbx is not None:
            body_pr = wsp.find(f"{ns}bodyPr")
            ins = []
            for attr, default in (("tIns", 45720), ("rIns", 91440), ("bIns", 45720), ("lIns", 91440)):
                try:
                    v = int(body_pr.get(attr)) if body_pr is not None and body_pr.get(attr) else default
                except ValueError:
                    v = default
                ins.append(f"{self._emu_em(v)}em")
            text_html, text_plain = self._txbx(txbx)
            if text_html:
                plain.append(text_plain)
                parts.append(f'<span class="docx-txbx" style="padding:{" ".join(ins)}">{text_html}</span>')
        if not parts:
            return ""
        return f'<span class="docx-shape" style="{place}">{"".join(parts)}</span>'

    def _txbx(self, txbx):
        """Matn qutisi ichidagi paragraflar (pechat ichidagi yozuv va h.k.)."""
        saved = self._para_ind
        lines, plain = [], []
        for ch in txbx:
            if ch.tag != qn("w:p"):
                continue
            b = self._paragraph(ch)
            plain.append(b["plain"])
            fmt = b.get("fmt") or {}
            css = [f"text-align:{b['align']}"]
            if fmt.get("ti"):
                css.append(f"text-indent:{fmt['ti']}em")
            if fmt.get("ml"):
                css.append(f"margin-left:{fmt['ml']}em")
            lines.append(f'<span class="docx-line" style="{";".join(css)}">{b["html"] or "&nbsp;"}</span>')
        self._para_ind = saved
        return "".join(lines), " ".join(p for p in plain if p)

    def _vml_object(self, el, out):
        """Eski (VML) rasm: v:shape style="width:..;height:.." + v:imagedata."""
        for imd in el.iter(V_IMAGEDATA):
            src = self._image_src(imd.get(R_ID))
            if not src:
                continue
            shape = imd.getparent()
            style = dict(
                (k.strip().lower(), v.strip())
                for k, v in (s.split(":", 1) for s in (shape.get("style") or "").split(";") if ":" in s)
            )
            css = ""
            width = re.fullmatch(r"([\d.]+)\s*([a-z]*)", style.get("width", ""))
            if width and width.group(2) in _VML_UNITS and shape.getparent().tag != f"{V_NS}group":
                pt = float(width.group(1)) * _VML_UNITS[width.group(2)]
                css = f' style="width:{round(pt / self.base_pt, 3)}em"'
            out.add_raw(f'<img src="{src[0]}" alt="" loading="lazy"{css}>', f"[img:{src[1]}]")
            if shape.getparent().tag == f"{V_NS}group":
                return  # guruhdan bitta rasm yetarli

    # ---------- matn ----------
    def _run_format(self, r, pstyle_id):
        rpr = r.find(qn("w:rPr"))
        prs = self._rpr_chain(rpr, pstyle_id, _val(rpr, "w:rStyle"))
        if self._on(prs, "w:vanish"):
            return None  # yashirin matn
        valign = self._prop(prs, "w:vertAlign")
        underline = self._prop(prs, "w:u")
        size = _twips(self._prop(prs, "w:sz"))
        color = (self._prop(prs, "w:color") or "").upper()
        if not re.fullmatch(r"[0-9A-F]{6}", color) or color in ("000000", "FFFFFF"):
            color = None  # avtomatik / qora — sayt matn rangi; oq — fonda ko'rinmaydi
        return (
            bool(self._on(prs, "w:b")),
            bool(self._on(prs, "w:i")),
            bool(underline and underline != "none"),
            bool(self._on(prs, "w:strike") or self._on(prs, "w:dstrike")),
            valign if valign in ("superscript", "subscript") else None,
            round(size / self.base_hp, 2) if size else None,
            bool(self._on(prs, "w:caps") or self._on(prs, "w:smallCaps")),
            color,
        )

    def _run(self, r, pstyle_id, out):
        fmt = self._run_format(r, pstyle_id)
        if fmt is None:
            return
        for ch in r:
            tag = ch.tag
            if tag == qn("w:t"):
                out.add_text(fmt, ch.text or "")
            elif tag in (qn("w:tab"), qn("w:ptab")):
                out.add_text(fmt, " ")
            elif tag == qn("w:br") and ch.get(qn("w:type")) == "column":
                # Ustun uzilishi: ko'p ustunli bo'limda keyingi ustunga o'tiladi (parse() ajratadi)
                if len(self._sect["cols"]) > 1:
                    self._col += 1
                    out.add_raw(COL_BREAK)
                else:
                    out.add_raw("<br>", " ")
            elif tag in (qn("w:br"), qn("w:cr")):
                out.add_raw("<br>", " ")  # sahifa uzilishi ham: matn yopishib qolmasin
            elif tag == qn("w:noBreakHyphen"):
                out.add_text(fmt, "-")
            elif tag == qn("w:softHyphen"):
                continue
            elif tag == qn("w:sym"):
                code = ch.get(qn("w:char"))
                try:
                    out.add_text(fmt, chr(int(code, 16)))
                except (TypeError, ValueError):
                    pass
            elif tag in (qn("w:drawing"), qn("w:pict"), qn("w:object")) or tag.endswith("AlternateContent"):
                self._objects(ch, out)

    def _math(self, el, out):
        text = "".join(t.text or "" for t in el.iter(f"{M_NS}t"))
        if text:
            out.add_raw(f'<span class="math">{_esc(text)}</span>', text)

    def _inline(self, el, pstyle_id, out):
        for ch in el:
            tag = ch.tag
            if tag == qn("w:r"):
                self._run(ch, pstyle_id, out)
            elif tag == qn("w:hyperlink"):
                sub = _Out()
                self._inline(ch, pstyle_id, sub)
                href = None
                rid = ch.get(R_ID)
                if rid and rid in self.part.rels:
                    rel = self.part.rels[rid]
                    if rel.is_external:
                        href = rel.target_ref
                inner = sub.render()
                if href and href.startswith(("http://", "https://")) and inner:
                    sub.segs = [(None, f'<a href="{html.escape(href)}" target="_blank" rel="noopener noreferrer">{inner}</a>')]
                out.extend(sub)
            elif tag in (f"{M_NS}oMath", f"{M_NS}oMathPara"):
                self._math(ch, out)
            elif tag == f"{MC_NS}AlternateContent":
                choice = ch.find(f"{MC_NS}Choice")
                if choice is not None:
                    self._inline(choice, pstyle_id, out)
            elif tag in (
                qn("w:ins"), qn("w:moveTo"), qn("w:smartTag"), qn("w:customXml"), qn("w:sdt"),
                qn("w:sdtContent"), qn("w:fldSimple"),
            ):
                self._inline(ch, pstyle_id, out)

    def _em(self, twips, low, high):
        if twips is None:
            return 0
        return max(low, min(high, round(twips / 20 / self.base_pt, 2)))

    def _paragraph(self, p):
        ppr = p.find(qn("w:pPr"))
        style_id = _val(ppr, "w:pStyle") or self.default_pstyle
        style_prs = [s.find(qn("w:pPr")) for s in self._chain(style_id)]

        # Avtomatik raqam: numPr paragrafning o'zida yoki uslubida (sarlavha uslublari ko'pincha raqamli)
        num_prs = [pr.find(qn("w:numPr")) if pr is not None else None for pr in [ppr] + style_prs]
        num_id = self._prop(num_prs, "w:numId")
        ilvl = _twips(self._prop(num_prs, "w:ilvl")) or 0
        level = self.numbering.level(num_id, ilvl) if num_id and num_id != "0" else None
        prs = [ppr] + ([level["ppr"]] if level else []) + style_prs + [self.ppr_default]

        jc = self._prop(prs, "w:jc")
        align = {
            "center": "center", "right": "right", "end": "right",
            "both": "justify", "distribute": "justify", "lowKashida": "justify",
            "mediumKashida": "justify", "highKashida": "justify",
        }.get(jc, "left")

        left = _twips(self._prop(prs, "w:ind", "w:left") or self._prop(prs, "w:ind", "w:start"))
        right = _twips(self._prop(prs, "w:ind", "w:right") or self._prop(prs, "w:ind", "w:end"))
        hanging = _twips(self._prop(prs, "w:ind", "w:hanging"))
        first = -hanging if hanging else _twips(self._prop(prs, "w:ind", "w:firstLine"))
        fmt = {
            "ml": self._em(left, -5, 25),
            "mr": self._em(right, -5, 25),
            "ti": self._em(first, -10, 20),
            "mt": self._em(_twips(self._prop(prs, "w:spacing", "w:before")), 0, 5),
            "mb": self._em(_twips(self._prop(prs, "w:spacing", "w:after")), 0, 5),
        }
        if self._on(prs, "w:pageBreakBefore"):
            fmt["pb"] = True
        has_text = any((t.text or "").strip() for t in p.iter(qn("w:t")))
        if not has_text and any(br.get(qn("w:type")) == "page" for br in p.iter(qn("w:br"))):
            fmt["pb"] = True  # faqat sahifa uzilishidan iborat paragraf

        self._para_ind = (max(0, left or 0), max(0, right or 0))
        out = _Out()
        if level:
            label = self.numbering.label(num_id, ilvl)
            if label:
                first_fmt = self._run_format(p.find(qn("w:r")), style_id) if p.find(qn("w:r")) is not None else None
                out.add_text(first_fmt or (False,) * 5, label)
        self._inline(p, style_id, out)
        return {
            "t": "p",
            "html": out.render(),
            "plain": out.text,
            "align": align,
            "bold": (out.bold_chars / out.total_chars) if out.total_chars else 0,
            "style": self._style_name(style_id),
            "fmt": {k: v for k, v in fmt.items() if v},
            "has_break": ppr is not None and ppr.find(qn("w:sectPr")) is not None,
        }

    # ---------- jadval ----------
    def _cell_html(self, tc):
        parts = []
        for ch in tc:
            if ch.tag == qn("w:p"):
                b = self._paragraph(ch)
                if b["html"]:
                    parts.append(f'<p data-align="{b["align"]}">{b["html"]}</p>')
            elif ch.tag == qn("w:tbl"):
                parts.append(self._table(ch)["html"])
            elif ch.tag == qn("w:sdt"):
                content = ch.find(qn("w:sdtContent"))
                if content is not None:
                    parts.append(self._cell_html(content))
        return "".join(parts)

    def _table(self, tbl):
        rows = []
        for tr in tbl.iter(qn("w:tr")):
            if tr.getparent() is not tbl:
                continue
            cells, col = [], 0
            for tc in tr.findall(qn("w:tc")):
                tcpr = tc.find(qn("w:tcPr"))
                span, vmerge = 1, None
                if tcpr is not None:
                    gs = tcpr.find(qn("w:gridSpan"))
                    if gs is not None:
                        try:
                            span = max(1, int(gs.get(qn("w:val"))))
                        except (TypeError, ValueError):
                            span = 1
                    vm = tcpr.find(qn("w:vMerge"))
                    if vm is not None:
                        vmerge = vm.get(qn("w:val")) or "continue"
                cells.append({"col": col, "span": span, "vmerge": vmerge, "tc": tc})
                col += span
            rows.append(cells)

        html_rows, plain = [], []
        for r_idx, cells in enumerate(rows):
            tds = []
            for cell in cells:
                if cell["vmerge"] == "continue":
                    continue
                rowspan = 1
                if cell["vmerge"] == "restart":
                    for nxt in rows[r_idx + 1:]:
                        if any(c["col"] == cell["col"] and c["vmerge"] == "continue" for c in nxt):
                            rowspan += 1
                        else:
                            break
                content = self._cell_html(cell["tc"])
                plain.append(re.sub(r"<[^>]+>", " ", content))
                attrs = ""
                if cell["span"] > 1:
                    attrs += f' colspan="{cell["span"]}"'
                if rowspan > 1:
                    attrs += f' rowspan="{rowspan}"'
                tds.append(f"<td{attrs}>{content}</td>")
            html_rows.append(f"<tr>{''.join(tds)}</tr>")
        return {
            "t": "table",
            "html": f"<table><tbody>{''.join(html_rows)}</tbody></table>",
            "plain": re.sub(r"\s+", " ", " ".join(plain)).strip(),
            "align": "left",
            "fmt": {},
        }

    # ---------- butun hujjat ----------
    def _body_items(self, container):
        for ch in container:
            if ch in self._sect_of and self._sect_of[ch] is not self._sect:
                self._sect = self._sect_of[ch]
                self._col = 0
            if ch.tag == qn("w:p"):
                yield self._paragraph(ch)
            elif ch.tag == qn("w:tbl"):
                yield self._table(ch)
            elif ch.tag == qn("w:sdt"):
                content = ch.find(qn("w:sdtContent"))
                if content is not None:
                    yield from self._body_items(content)

    def parse(self):
        """
        Bo'sh paragraflar (Word'da oraliq uchun bosilgan Enter) alohida blok bo'lmaydi —
        ularning balandligi keyingi blokning yuqori oralig'iga qo'shiladi; sahifa/bo'lim
        uzilishi keyingi blokda "pb" belgisi bo'ladi (saytda ingichka chiziq).
        Ko'p ustunli bo'lim (imzo qismi: lavozim | QR-pechat | F.I.Sh.) bitta blok bo'ladi —
        ustunlar yonma-yon, Word'dagidek.
        """
        stream, prev_sect = [], None
        group, group_sect = [], None
        for b in self._body_items(self.doc.element.body):
            sect = self._sect
            b.pop("has_break", None)
            if sect is not prev_sect and prev_sect is not None and sect.get("type") != "continuous":
                b.setdefault("fmt", {})
                b["fmt"] = dict(b["fmt"], pb=True)  # yangi sahifadan boshlanadigan bo'lim
            prev_sect = sect
            if group and sect is not group_sect:
                stream.append(self._columns_block(group, group_sect))
                group = []
            if len(sect["cols"]) > 1:
                group.append(b)
                group_sect = sect
                continue
            if COL_BREAK in b["html"]:
                b["html"] = b["html"].replace(COL_BREAK, "")
            stream.append(b)
        if group:
            stream.append(self._columns_block(group, group_sect))

        items, gap, page_break = [], 0.0, False
        for b in stream:
            fmt = b.get("fmt") or {}
            if not b["html"]:
                gap += 1.2 + fmt.get("mt", 0) + fmt.get("mb", 0)
                page_break = page_break or bool(fmt.get("pb"))
                continue
            if gap or page_break:
                fmt = dict(fmt)
                if gap:
                    fmt["mt"] = round(min(fmt.get("mt", 0) + gap, 6), 2)
                if page_break:
                    fmt["pb"] = True
                b["fmt"] = fmt
            page_break = False
            gap = 0.0
            items.append(b)
        return _postprocess(items)

    @staticmethod
    def _para_span(b, html_):
        fmt = b.get("fmt") or {}
        if not html_.strip():
            h = round(1.2 + fmt.get("mt", 0) + fmt.get("mb", 0), 2)
            return f'<span class="docx-para" style="height:{h}em"></span>'
        css = [f"text-align:{b.get('align') or 'left'}"]
        for key, prop in (("mt", "margin-top"), ("mb", "margin-bottom"), ("ml", "margin-left"),
                          ("mr", "margin-right"), ("ti", "text-indent")):
            if fmt.get(key):
                css.append(f"{prop}:{fmt[key]}em")
        return f'<span class="docx-para" style="{";".join(css)}">{html_}</span>'

    def _columns_block(self, group, sect):
        """Ko'p ustunli bo'limdagi paragraflar -> yonma-yon ustunlar (ustun uzilishi bo'yicha)."""
        cols = sect["cols"]
        text_w = sect["text_w"]
        content = [[] for _ in cols]
        idx = 0
        for b in group:
            pieces = b["html"].split(COL_BREAK)
            for n, piece in enumerate(pieces):
                if n:
                    idx = min(idx + 1, len(cols) - 1)
                    piece = re.sub(r"^(\s*<br>)+", "", piece)
                if n and not piece.strip():
                    continue
                if not piece.strip() and len(pieces) > 1:
                    continue
                content[idx].append(self._para_span(b, piece))
        parts, prev_end = [], 0
        for (x, w), paras in zip(cols, content):
            ml = round((x - prev_end) / text_w * 100, 3)
            prev_end = x + w
            parts.append(
                f'<span class="docx-col" style="width:{round(w / text_w * 100, 3)}%;margin-left:{ml}%">'
                f'{"".join(paras)}</span>'
            )
        first_fmt = group[0].get("fmt") or {}
        return {
            "t": "p",
            "html": f'<span class="docx-cols">{"".join(parts)}</span>' if any(content) else "",
            "plain": " ".join(b["plain"] for b in group if b.get("plain")),
            "align": "left",
            "bold": 0,
            "style": "",
            "fmt": {"pb": True} if first_fmt.get("pb") else {},
        }


# ---------------- lex.uz HTML (.doc) ----------------
# lex.uz "Word formatida yuklab olish" aslida HTML fayl beradi:
#   <div id="divCont"><div class="ACT_TEXT"><a id="6655917">matn</a></div>...</div>
LEX_HEADING_CLASSES = {"TEXT_HEADER_DEFAULT", "TEXT_HEADER_AFTER_SRC", "ACT_TITLE_APPL"}
LEX_CLAUSE_CLASSES = {"CLAUSE_DEFAULT", "CLAUSE_AFTER_SRC"}
LEX_NOTE_CLASSES = {"CHANGES_ORIGINS"}
LEX_CLASS_STYLE = {
    "ACCEPTING_BODY": ("center", "title"),
    "ACT_FORM": ("center", "title"),
    "ACT_FORM_LAW": ("center", "title"),
    "ACT_TITLE": ("center", "title"),
    "DEPARTMENTAL": ("center", "bold"),
    "EXTRACT": ("center", "bold"),
    "TEXT_BOLD": ("justify", "bold"),
    "TEXT_BOLD_CENTER": ("center", "bold"),
    "TEXT_BOLD_RIGHT": ("right", "bold"),
    "TEXT_CENTER": ("center", None),
    "TEXT_RIGHT": ("right", None),
    "TEXT_ITALIC": ("justify", "italic"),
    "SIGNATURE": ("right", "bold"),
    "SIGNATURE_WITH_BOLD": ("right", "bold"),
    "ACT_ESSENTIAL_ELEMENTS": ("left", "small"),
    "ACT_ESSENTIAL_ELEMENTS_NUM": ("left", "small"),
    "APPL_BANNER_LANDSCAPE_TITLE": ("right", "banner"),
    "APPL_BANNER_LANDSCAPE_TEXT": ("right", "banner"),
    "APPL_BANNER_PORTRAIT_TITLE": ("right", "banner"),
    "APPL_BANNER_PORTRAIT_TEXT": ("right", "banner"),
    "GRIF_PARLAMENT": ("right", "banner"),
    "COMMENT": ("justify", "comment"),
    "COMMENT_FOR_WARNING": ("justify", "comment"),
    "EXPLANATION": ("justify", "comment"),
    "FOOTNOTE": ("justify", "footnote"),
    "PUBLICATION_ORIGIN": ("left", "source"),
    "OFFICIAL_SOUR_TEXT": ("left", "source"),
    "INDEXES_ON_REF": ("left", "source"),
    "ACT_TEXT": ("justify", "indent"),
}
LEX_RENAME = {"strong": "b", "em": "i", "strike": "s", "del": "s"}
LEX_KEEP = {"b", "i", "u", "s", "sup", "sub"}
LEX_DROP = {"script", "style", "xml", "head", "title", "meta", "label", "o:p"}


class LexHtmlParser:
    def __init__(self, raw_bytes, image_saver):
        import lxml.html

        text = None
        for enc in ("utf-8-sig", "cp1251"):
            try:
                text = raw_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            text = raw_bytes.decode("utf-8", errors="replace")
        self.root = lxml.html.fromstring(text)
        self.image_saver = image_saver
        self._img_cache = {}

    def _image_src(self, src):
        src = (src or "").strip()
        if not src or src.startswith("data:"):
            return None
        if src.startswith("//"):
            src = "https:" + src
        if src.startswith("/"):
            src = "https://lex.uz" + src
        if not src.startswith(("http://", "https://")):
            return None
        if src in self._img_cache:
            return self._img_cache[src]
        result = src.replace("http://", "https://", 1)
        try:
            import urllib.request

            req = urllib.request.Request(result, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                blob = resp.read(15 * 1024 * 1024)
                ctype = (resp.headers.get("Content-Type") or "").lower()
            ext = {"image/png": "png", "image/gif": "gif", "image/webp": "webp", "image/svg+xml": "svg",
                   "image/bmp": "bmp"}.get(ctype.split(";")[0].strip(), "jpg")
            if blob:
                digest = hashlib.sha1(blob).hexdigest()[:12]
                result = MEDIA_PLACEHOLDER + self.image_saver(blob, ext, digest)
        except Exception:
            pass  # yuklab bo'lmasa lex.uz dagi manzilni qoldiramiz
        self._img_cache[src] = result
        return result

    def _render_children(self, el):
        parts = [_esc(el.text or "")]
        for ch in el:
            parts.append(self._render(ch))
            parts.append(_esc(ch.tail or ""))
        return "".join(parts)

    def _render(self, el):
        if not isinstance(el.tag, str):
            return ""  # izoh (comment) va h.k.
        tag = el.tag.lower()
        if tag in LEX_DROP:
            return ""
        tag = LEX_RENAME.get(tag, tag)
        if tag == "br":
            return "<br>"
        if tag == "img":
            src = self._image_src(el.get("src"))
            return f'<img src="{html.escape(src)}" alt="" loading="lazy">' if src else ""

        inner = self._render_children(el)
        if tag == "a":
            href = el.get("href") or ""
            m = re.search(r"scrollText\((-?\d+)\)", href)
            if m:
                return f'<a href="#l{m.group(1)}" data-anchor="{m.group(1)}">{inner}</a>'
            if href.startswith(("http://", "https://")):
                href = re.sub(r"^http://(www\.)?lex\.uz", "https://lex.uz", href)
                return f'<a href="{html.escape(href)}" target="_blank" rel="noopener noreferrer">{inner}</a>'
            return inner
        if tag in ("td", "th"):
            attrs = ""
            for name in ("colspan", "rowspan"):
                val = (el.get(name) or "").strip()
                if val.isdigit() and int(val) > 1:
                    attrs += f' {name}="{val}"'
            return f"<{tag}{attrs}>{inner}</{tag}>"
        if tag in ("table", "thead", "tbody", "tr"):
            return f"<{tag}>{inner}</{tag}>"
        if tag in ("p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6"):
            align = (el.get("align") or "").lower()
            if not align:
                m = re.search(r"text-align\s*:\s*(\w+)", el.get("style") or "", re.I)
                align = m.group(1).lower() if m else "left"
            if align not in ("left", "center", "right", "justify"):
                align = "left"
            return f'<p data-align="{align}">{inner}</p>' if inner.strip() else ""
        if tag in LEX_KEEP:
            return f"<{tag}>{inner}</{tag}>" if inner else ""
        return inner  # span, font va boshqalar — faqat ichidagi matn

    def parse(self):
        cont = self.root.get_element_by_id("divCont", None)
        if cont is None:
            cont = self.root.find(".//body")
        if cont is None:
            cont = self.root
        items = []
        for div in cont:
            if not isinstance(div.tag, str) or div.tag.lower() != "div":
                continue
            cls = (div.get("class") or "").strip().split(" ")[0].upper()
            # Asosiy matn <a id="..."> (eski eksport) yoki <div id="..."> (yangi eksport) ichida bo'ladi
            anchor_el = None
            for ch in div:
                if isinstance(ch.tag, str) and ch.tag.lower() in ("a", "div") and ch.get("id"):
                    anchor_el = ch
                    break
            body = self._render_children(anchor_el) if anchor_el is not None else self._render_children(div)
            if anchor_el is not None and len(div) > 1:
                body += "".join(self._render(ch) + _esc(ch.tail or "") for ch in div if ch is not anchor_el)
            body = re.sub(r"(<br>\s*)+$", "", body.strip())
            body = re.sub(r"\s*(</?(?:table|tbody|thead|tr|td|th|p)\b[^>]*>)\s*", r"\1", body)
            plain = re.sub(r"\s+", " ", div.text_content()).strip()
            if not body or (not plain and "<img" not in body and "<table" not in body):
                continue
            if "<img" in body and not plain:
                plain = "[img:" + hashlib.sha1(body.encode()).hexdigest()[:12] + "]"

            item = {"html": body, "plain": plain, "fixed": True}
            if anchor_el is not None:
                item["anchor"] = anchor_el.get("id")
            align, style = LEX_CLASS_STYLE.get(cls, ("justify", None))
            if "<table" in body:
                item.update(t="table", align="left")
            elif cls in LEX_NOTE_CLASSES:
                item.update(t="p", align="justify", kind="note")
            elif cls in LEX_HEADING_CLASSES:
                is_para = re.match(r"^\d+\s*[-‑–]?\s*§|^§", plain)
                item.update(t="h", align="center", lvl=2 if is_para else 1)
            elif cls in LEX_CLAUSE_CLASSES:
                item.update(t="h", align="left", lvl=2)
            else:
                item.update(t="p", align=align)
                if style:
                    item["cls"] = style
            items.append(item)
        return _postprocess(items)


def _sniff(path):
    with open(path, "rb") as f:
        return _sniff_bytes(f.read(2048))


def _sniff_bytes(data):
    head = data[:2048]
    if head.startswith(b"PK"):
        return "docx"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "word97"
    if head.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"{\\rtf"):
        return "rtf"  # Word'da "RTF" turida saqlangan .doc
    probe = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if probe.startswith((b"<html", b"<!doctype", b"<?xml", b"<head", b"<div", b"<meta")) or b"<html" in probe:
        return "html"
    return "unknown"


def _is_note(norm_text):
    if len(norm_text) > 1500 or not norm_text.startswith("("):
        return False
    if not norm_text.rstrip(".;").endswith(")"):
        return False
    return bool(NOTE_KEYWORDS_RE.search(norm_text))


def _postprocess(items):
    blocks = []
    pending_lexprev = False
    for item in items:
        # Gradus belgisi yuklash paytidayoq bir xil "°C" bo'ladi
        for field in ("html", "plain"):
            if isinstance(item.get(field), str):
                item[field] = fix_degrees(item[field])
        n = normalize(item["plain"])
        if item["t"] == "p":
            if PREV_LINK_RE.match(n):
                pending_lexprev = True
                continue
            if blocks and (item.get("kind") == "note" or _is_note(n)):
                blocks[-1].setdefault("notes", []).append(item["html"])
                continue
        block = dict(item)
        block.pop("kind", None)
        block["key"] = n
        if pending_lexprev:
            block["lexprev"] = True
            pending_lexprev = False
        blocks.append(block)

    # Sarlavhalarni aniqlash (lex.uz fayllarida sinflar bo'yicha allaqachon aniqlangan)
    candidates = []
    has_chapters = any(b.get("fixed") for b in blocks)
    for idx, b in enumerate(blocks):
        if b["t"] != "p" or b.get("fixed"):
            continue
        plain = b["plain"]
        m = HEADING_STYLE_RE.match(b.get("style", ""))
        if m:
            b["t"], b["lvl"] = "h", 1 if m.group(2) == "1" else 2
        elif CHAPTER_RE.match(b["key"]) and len(plain) < 300 and (b["bold"] > 0.6 or b["align"] == "center"):
            b["t"], b["lvl"] = "h", 1
            has_chapters = True
        elif (
            b["align"] == "center" and b["bold"] > 0.8 and len(plain) < 250
            and not plain.endswith((";", ",", ":"))
        ):
            candidates.append(idx)

    if has_chapters:
        first_chapter = next((i for i, b in enumerate(blocks) if b.get("lvl") == 1 and b["t"] == "h"), len(blocks))
    else:
        # Hujjat boshidagi markazlashgan qalin qatorlar — sarlavha (buyruq nomi), bo'lim emas
        first_chapter = 0
        while first_chapter < len(blocks) and first_chapter in candidates:
            first_chapter += 1
    for idx in candidates:
        if idx >= first_chapter:
            blocks[idx]["t"], blocks[idx]["lvl"] = "h", 2

    for b in blocks:
        if b["t"] == "h":
            b["text"] = b["plain"][:300]
        for k in ("plain", "bold", "style", "fixed"):
            b.pop(k, None)
    return blocks


# ---------------- .doc -> .docx ----------------
def _find_soffice():
    for name in ("soffice", "libreoffice"):
        path = shutil.which(name)
        if path:
            return path
    for path in (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        "/usr/bin/soffice",
        "/usr/lib/libreoffice/program/soffice",
    ):
        if os.path.exists(path):
            return path
    return None


def parse_document(path, image_saver):
    ext = os.path.splitext(path)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError("Faqat .doc, .docx, .rtf yoki .html fayl yuklash mumkin")
    kind = _sniff(path)
    if kind == "html":
        with open(path, "rb") as f:
            return LexHtmlParser(f.read(), image_saver).parse()
    if kind == "docx":
        return DocxParser(path, image_saver).parse()
    if kind not in ("word97", "rtf"):
        raise ValueError("Fayl formati tanilmadi. lex.uz dan yuklangan .doc yoki Word .doc/.docx fayl yuklang")

    with tempfile.TemporaryDirectory(prefix="shnq-conv-") as tmp:
        converted = _convert_to_docx(path, kind, tmp)
        return DocxParser(converted, image_saver).parse()


def _convert_to_docx(path, kind, tmp):
    """
    Word 97-2003 (.doc) yoki RTF faylni LibreOffice bilan .docx ga o'giradi, natija yo'lini qaytaradi.
    - Fayl nomi kirill/bo'shliqli bo'lishi mumkin ("ШНК 1.01.01-09-LOTINCHA.doc"): supervisor ostida
      locale yo'q, LibreOffice bunday nomni ocholmay jim qoladi — shuning uchun lotincha nom bilan nusxalanadi.
    - Har bir o'girish uchun alohida profil va HOME: bir vaqtda bir nechta yuklash bir-biriga xalaqit bermaydi.
    """
    soffice = _find_soffice()
    if not soffice:
        raise ValueError(
            ".doc formatini o'qish uchun serverda LibreOffice o'rnatilmagan "
            "(sudo apt install libreoffice-writer). Yoki faylni Word'da ochib .docx qilib saqlang."
        )
    if not _writer_installed(soffice):
        raise ValueError(
            "Serverda LibreOffice'ning Word qismi o'rnatilmagan, .doc faylni ochib bo'lmaydi. "
            "Administrator: sudo apt install -y libreoffice-writer"
        )
    source = os.path.join(tmp, "source.rtf" if kind == "rtf" else "source.doc")
    shutil.copyfile(path, source)
    profile = pathlib.Path(tmp, "profile").resolve().as_uri()
    env = dict(os.environ, HOME=tmp, LANG="C.UTF-8", LC_ALL="C.UTF-8")
    converted = os.path.join(tmp, "source.docx")

    # Avval avtomatik aniqlash, keyin import filtrini aniq ko'rsatib (eski Word 6.0/95 va
    # sarlavhasi g'alati .doc fayllar avtomatik tanilmaydi: "source file could not be loaded")
    if kind == "rtf":
        filters = [None, "Rich Text Format"]
    else:
        filters = [None, None, "MS Word 97", "MS WinWord 6.0", "MS Word 95", "Rich Text Format"]
    outputs = []
    for infilter in filters:
        cmd = [soffice, f"-env:UserInstallation={profile}", "--headless", "--norestore", "--nolockcheck"]
        if infilter:
            cmd.append(f"--infilter={infilter}")
        cmd += ["--convert-to", "docx:MS Word 2007 XML", "--outdir", tmp, source]
        try:
            proc = subprocess.run(cmd, env=env, timeout=240, capture_output=True, text=True, errors="replace")
            output = (proc.stderr or proc.stdout or "").strip()
        except subprocess.TimeoutExpired:
            output = "LibreOffice 4 daqiqada javob bermadi"
        if os.path.exists(converted) and os.path.getsize(converted) > 0:
            return converted
        outputs.append(f"[{infilter or 'auto'}] {output}")

    logger.warning("LibreOffice .doc -> .docx o'girmadi (%s): %s", os.path.basename(path), " | ".join(outputs))
    last = outputs[-1] if outputs else ""
    detail = last.splitlines()[-1][:200] if last else "LibreOffice natija bermadi"
    raise ValueError(
        f".doc faylni .docx ga o'girib bo'lmadi ({detail}). Fayl shikastlangan yoki parol bilan himoyalangan "
        "bo'lishi mumkin — uni Word'da ochib, «Saqlash» → .docx qilib yuklang."
    )


def _writer_installed(soffice):
    """
    LibreOffice Writer (Word fayllarini ochadigan qism) bormi. Faqat libreoffice-core o'rnatilgan
    serverda soffice ishlaydi, lekin .doc ni "source file could not be loaded" bilan ocholmaydi.
    Aniqlab bo'lmasa — True (o'girishga urinib ko'riladi).
    """
    program = os.path.dirname(os.path.realpath(soffice))
    try:
        names = os.listdir(program)
    except OSError:
        return True
    if not any(n.startswith(("libmergedlo", "libsofficeapp", "mergedlo", "sofficeapp")) for n in names):
        return True  # LibreOffice papkasi emas (masalan, o'ralgan skript) — tekshirib bo'lmaydi
    return any(n.startswith(("libswlo", "swlo", "libsw", "sw.dll")) for n in names)


# ---------------- tahrirlarni solishtirish ----------------
def block_outer_html(block):
    if block["t"] == "table" or block["t"] == "removed":
        inner = block["html"]
    else:
        tag = "h4" if block["t"] == "h" else "p"
        inner = f'<{tag} data-align="{block.get("align", "left")}">{block["html"]}</{tag}>'
    notes = "".join(f'<p class="note">{n}</p>' for n in block.get("notes", []))
    return inner + notes


def _entry(edition, kind, prev_html=None):
    return {
        "e": edition.id,
        "date": edition.edition_date.isoformat(),
        "note": edition.note or "",
        "kind": kind,
        "prev": prev_html,
    }


def diff_blocks(prev, raw, edition):
    """prev — oldingi tahrir bloklari (hist bilan), raw — yangi tahrirning toza bloklari."""
    a = [b["key"] for b in prev]
    b_keys = [b["key"] for b in raw]
    sm = SequenceMatcher(None, a, b_keys, autojunk=False)
    out = []
    counts = {"changed": 0, "added": 0, "removed": 0}

    def new_block(j, hist):
        nb = dict(raw[j])
        nb["hist"] = hist
        out.append(nb)

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(j2 - j1):
                new_block(j1 + k, list(prev[i1 + k].get("hist", [])))
        elif tag == "insert":
            for j in range(j1, j2):
                new_block(j, [_entry(edition, "added")])
                counts["added"] += 1
        elif tag == "delete":
            old_html = "".join(block_outer_html(b) for b in prev[i1:i2])
            out.append({
                "t": "removed", "html": old_html, "align": "left", "key": "",
                "hist": [_entry(edition, "removed", old_html)],
            })
            counts["removed"] += 1
        else:  # replace
            old, new_range = prev[i1:i2], range(j1, j2)
            if len(old) == len(new_range):
                for o, j in zip(old, new_range):
                    new_block(j, list(o.get("hist", [])) + [_entry(edition, "changed", block_outer_html(o))])
                    counts["changed"] += 1
            else:
                old_html = "".join(block_outer_html(o) for o in old)
                for n, j in enumerate(new_range):
                    if n == 0:
                        new_block(j, list(old[0].get("hist", [])) + [_entry(edition, "changed", old_html)])
                        counts["changed"] += 1
                    else:
                        new_block(j, [_entry(edition, "added")])
                        counts["added"] += 1
    return out, counts


def content_hash(raw_blocks):
    return hashlib.sha1("\n".join(b.get("key", "") for b in raw_blocks).encode("utf-8")).hexdigest()


def rebuild_chain(owner_id, lang, model=None):
    """
    Hujjatning bitta tildagi barcha tahrirlarini qaytadan solishtirib chiqadi.
    model — ShnkEdition (standart) yoki LawEdition; owner_id — shnk_id / law_id.
    """
    if model is None:
        from .models import ShnkEdition as model

    editions = model.objects.filter(**{model.OWNER_FIELD: owner_id}, lang=lang).order_by("edition_date", "id")
    prev = None
    for edition in editions:
        raw = edition.raw_blocks or []
        if not raw:
            edition.blocks, edition.toc = [], []
            edition.stats = {"blocks": 0}
            edition.save(update_fields=["blocks", "toc", "stats", "updated_at"])
            continue

        if prev is None:
            blocks = [dict(b, hist=[]) for b in raw]
            counts = {"changed": 0, "added": 0, "removed": 0}
            is_original = True
        else:
            blocks, counts = diff_blocks(prev, raw, edition)
            is_original = False

        toc = []
        for idx, b in enumerate(blocks):
            b["id"] = f"b{idx}"
            if b["t"] == "h":
                toc.append({"id": b["id"], "text": b.get("text", ""), "lvl": b.get("lvl", 1)})

        edition.blocks = blocks
        edition.toc = toc
        edition.stats = dict(counts, blocks=len(blocks), headings=len(toc), original=is_original)
        edition.save(update_fields=["blocks", "toc", "stats", "updated_at"])
        prev = [b for b in blocks if b["t"] != "removed"]

    if model.__name__ == "ShnkEdition":
        from .shnq_search import safe_index_shnk

        safe_index_shnk(owner_id)


def process_edition(edition):
    """Yuklangan faylni o'qib raw_blocks ga yozadi. Xato bo'lsa ValueError."""
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage

    folder = f"FILES/shnq_editions/{edition.media_folder()}/img"

    def save_image(blob, ext, digest):
        name = f"{folder}/{digest}.{ext}"
        if not default_storage.exists(name):
            name = default_storage.save(name, ContentFile(blob))
        return name

    try:
        raw = parse_document(edition.source_file.path, save_image)
    except ValueError:
        raise
    except Exception as exc:  # buzilgan fayl va h.k.
        raise ValueError(f"Faylni o'qib bo'lmadi: {exc}") from exc
    if not raw:
        raise ValueError("Faylda matn topilmadi")

    edition.raw_blocks = raw
    edition.content_hash = content_hash(raw)
    edition.parse_error = ""
    edition.save(update_fields=["raw_blocks", "content_hash", "parse_error", "updated_at"])
    return raw
