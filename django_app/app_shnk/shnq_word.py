"""
"Word yuklab olish" uchun faylni tayyorlash: sahifaga sig'maydigan keng jadvallar albom (landscape)
sahifaga o'tkaziladi, qolgan sahifalar kitob (portrait) holatida qoladi.

    landscape_wide_tables(src, dst)  — sof funksiya (Django'siz), .docx -> .docx, o'zgargan jadvallar sonini qaytaradi
    word_download_path(edition)      — tahrir uchun tayyor fayl yo'li (keshda saqlanadi)

Qanday ishlaydi:
  - har bir jadvalning eni (w:gridCol yig'indisi) bo'limdagi matn eni (sahifa eni − chap/o'ng chekka) bilan solishtiriladi;
  - biroz kengroq jadval (≤ 12%) — shu sahifaga sig'diriladi (ustunlar proporsional toraytiriladi);
  - undan keng jadval — oldidan va keyinidan bo'lim uzilishi qo'yilib, albom sahifaga o'tkaziladi;
    jadval nomi ("5-jadval") va ostidagi izohlar ham u bilan birga o'tadi; ketma-ket keng jadvallar bitta albom bo'limida;
  - albom sahifaga ham sig'masa — ustunlar toraytiriladi, kerak bo'lsa shrift ham kichraytiriladi (eng kami 70%).
  - lex.uz dan kelgan HTML hujjat (.doc nomli): HTML_WIDE_COLUMNS va undan ko'p ustunli jadval Word'ning
    HTML bo'limiga (div.WordSectionLand, @page ... landscape) o'tkaziladi, fayl .doc bo'lib qoladi.
Asl fayl o'zgarmaydi: natija MEDIA_ROOT/FILES/shnq_word/ da saqlanadi va fayl o'zgarmaguncha qayta ishlatiladi.
"""
import copy
import glob
import hashlib
import logging
import os
import re
import tempfile

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

logger = logging.getLogger(__name__)

VERSION = "2"  # algoritm o'zgarsa oshiring — eski keshlar qayta yasaladi
FIT_SLACK = 1.02  # 2% gacha kengroq jadval — o'zgartirilmaydi (Word o'zi sig'diradi)
SHRINK_IN_PLACE = 1.12  # 12% gacha — kitob sahifada toraytiriladi, undan ko'pi — albom sahifa
FONT_MIN_FACTOR = 0.7
DEFAULT_PAGE = (11906, 16838)  # A4, twips
DEFAULT_MARGINS = (1701, 850)  # chap, o'ng (3 sm / 1.5 sm)

_CAPTION_RE = re.compile(r"^\s*(\d+[\s.\-–]*)?(jadval|жадвал|таблица|ilova|илова|приложение)", re.I)
_CAPTION_END_RE = re.compile(r"(jadval|жадвал|таблица)\s*$", re.I)
_NOTE_RE = re.compile(r"^\s*(\*|izoh|изоҳ|изох|eslatma|эслатма|примечани)", re.I)


# ---------------- yordamchilar ----------------
def _int(el, attr, default=None):
    if el is None:
        return default
    value = el.get(qn(attr))
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _text(el):
    return "".join(t.text or "" for t in el.iter(qn("w:t"))).strip()


def _is_empty_para(el):
    return el.tag == qn("w:p") and not _text(el) and el.find(".//" + qn("w:drawing")) is None and el.find(".//" + qn("w:pict")) is None


def _para_sectpr(el):
    if el.tag != qn("w:p"):
        return None
    ppr = el.find(qn("w:pPr"))
    return ppr.find(qn("w:sectPr")) if ppr is not None else None


def _page(sectpr):
    """(eni, bo'yi, chap chekka, o'ng chekka) twips'da."""
    pgsz = sectpr.find(qn("w:pgSz")) if sectpr is not None else None
    pgmar = sectpr.find(qn("w:pgMar")) if sectpr is not None else None
    w = _int(pgsz, "w:w", DEFAULT_PAGE[0])
    h = _int(pgsz, "w:h", DEFAULT_PAGE[1])
    left = _int(pgmar, "w:left", DEFAULT_MARGINS[0])
    right = _int(pgmar, "w:right", DEFAULT_MARGINS[1])
    return w, h, left, right


def _text_width(sectpr, landscape=False):
    w, h, left, right = _page(sectpr)
    if landscape:
        w = max(w, h)
    return max(w - left - right, 2000)


def _table_width(tbl):
    grid = tbl.find(qn("w:tblGrid"))
    if grid is not None:
        total = sum(_int(col, "w:w", 0) for col in grid.findall(qn("w:gridCol")))
        if total:
            return total
    best = 0
    for tr in tbl.findall(qn("w:tr")):
        row = 0
        for tc in tr.findall(qn("w:tc")):
            tcw = tc.find(qn("w:tcPr") + "/" + qn("w:tcW"))
            if tcw is not None and tcw.get(qn("w:type"), "dxa") == "dxa":
                row += _int(tcw, "w:w", 0)
        best = max(best, row)
    if best:
        return best
    tblw = tbl.find(qn("w:tblPr") + "/" + qn("w:tblW"))
    if tblw is not None and tblw.get(qn("w:type")) == "dxa":
        return _int(tblw, "w:w", 0)
    return 0


def _default_font_size(doc):
    """Hujjatning standart shrift o'lchami (yarim punktlarda)."""
    try:
        styles = doc.styles.element
        sz = styles.find(f"{qn('w:docDefaults')}/{qn('w:rPrDefault')}/{qn('w:rPr')}/{qn('w:sz')}")
        normal = None
        for st in styles.findall(qn("w:style")):
            if st.get(qn("w:type")) == "paragraph" and st.get(qn("w:default")) == "1":
                normal = st.find(f"{qn('w:rPr')}/{qn('w:sz')}")
                break
        for el in (normal, sz):
            value = _int(el, "w:val")
            if value:
                return value
    except Exception:  # noqa: BLE001 — uslublar buzuq bo'lsa ham fayl berilaveradi
        pass
    return 24  # 12 pt


def _set_attr(el, attr, value):
    el.set(qn(attr), str(int(round(value))))


def _shrink_table(tbl, target, base_size):
    """Jadval enini target (twips) ga tushiradi; juda tor bo'lsa shriftni ham kichraytiradi."""
    width = _table_width(tbl)
    if not width or width <= target:
        return
    k = target / width

    grid = tbl.find(qn("w:tblGrid"))
    if grid is not None:
        for col in grid.findall(qn("w:gridCol")):
            if col.get(qn("w:w")) is not None:
                _set_attr(col, "w:w", _int(col, "w:w", 0) * k)
    for tcw in tbl.iter(qn("w:tcW")):
        if tcw.get(qn("w:type"), "dxa") == "dxa" and tcw.get(qn("w:w")) is not None:
            _set_attr(tcw, "w:w", _int(tcw, "w:w", 0) * k)

    tblpr = tbl.find(qn("w:tblPr"))
    if tblpr is None:
        tblpr = OxmlElement("w:tblPr")
        tbl.insert(0, tblpr)
    tblw = tblpr.find(qn("w:tblW"))
    if tblw is not None and tblw.get(qn("w:type")) == "dxa":
        _set_attr(tblw, "w:w", target)
    ind = tblpr.find(qn("w:tblInd"))
    if ind is not None and _int(ind, "w:w", 0) < 0:
        _set_attr(ind, "w:w", 0)  # chapga chiqib turgan jadval chekkadan boshlanadi
    # Word ustunlarni matnga qarab qayta kengaytirmasin
    layout = tblpr.find(qn("w:tblLayout"))
    if layout is None:
        layout = OxmlElement("w:tblLayout")
        tblpr.append(layout)
    layout.set(qn("w:type"), "fixed")

    if k >= 0.9:
        return
    factor = max(FONT_MIN_FACTOR, k)
    for run in tbl.iter(qn("w:r")):
        rpr = run.find(qn("w:rPr"))
        if rpr is None:
            rpr = OxmlElement("w:rPr")
            run.insert(0, rpr)
        for tag in ("w:sz", "w:szCs"):
            el = rpr.find(qn(tag))
            if el is None:
                el = OxmlElement(tag)
                el.set(qn("w:val"), str(base_size))
                rpr.append(el)
            size = _int(el, "w:val", base_size)
            el.set(qn("w:val"), str(max(10, int(round(size * factor)))))


def _section_break_para(sectpr):
    """Bo'limni yakunlovchi (deyarli ko'rinmaydigan) bo'sh paragraf."""
    p = OxmlElement("w:p")
    ppr = OxmlElement("w:pPr")
    spacing = OxmlElement("w:spacing")
    spacing.set(qn("w:before"), "0")
    spacing.set(qn("w:after"), "0")
    spacing.set(qn("w:line"), "240")
    spacing.set(qn("w:lineRule"), "auto")
    ppr.append(spacing)
    rpr = OxmlElement("w:rPr")
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), "2")
    rpr.append(sz)
    ppr.append(rpr)
    ppr.append(sectpr)
    p.append(ppr)
    return p


def _remove(parent, tag):
    for el in parent.findall(qn(tag)):
        parent.remove(el)


def _landscape_copy(sectpr):
    land = copy.deepcopy(sectpr)
    _remove(land, "w:type")  # yangi sahifadan
    _remove(land, "w:titlePg")  # birinchi sahifa alohida kolontituli faqat hujjat boshida
    _remove(land, "w:pgNumType")
    w, h, _, _ = _page(sectpr)
    pgsz = land.find(qn("w:pgSz"))
    if pgsz is None:
        pgsz = OxmlElement("w:pgSz")
        land.insert(0, pgsz)
    pgsz.set(qn("w:w"), str(max(w, h)))
    pgsz.set(qn("w:h"), str(min(w, h)))
    pgsz.set(qn("w:orient"), "landscape")
    _remove(land, "w:cols")
    return land


def _sections(body):
    """Har bir yuqori darajadagi element uchun u tegishli bo'lgan sectPr."""
    children = list(body)
    result = [None] * len(children)
    current = body.find(qn("w:sectPr"))
    for i in range(len(children) - 1, -1, -1):
        own = _para_sectpr(children[i])
        if own is not None:
            current = own
        result[i] = current
    return children, result


def _small_gap(elements):
    """Ikki albom oraliq orasida faqat bir-ikki qisqa qator — ular uchun alohida kitob sahifa ochilmaydi."""
    texts = []
    for el in elements:
        if el.tag != qn("w:p") or _para_sectpr(el) is not None:
            return False
        text = _text(el)
        if text:
            texts.append(text)
    return len(texts) <= 2 and sum(len(t) for t in texts) <= 300


# ---------------- asosiy ish ----------------
def landscape_wide_tables(src, dst):
    """src (.docx) dagi keng jadvallarni albom sahifaga o'tkazib, dst ga yozadi. O'zgargan jadvallar soni."""
    doc = Document(src)
    body = doc.element.body
    base_size = _default_font_size(doc)
    children, sections = _sections(body)
    if body.find(qn("w:sectPr")) is None:
        return 0

    # 1) qaysi jadval nima bo'ladi
    regions = []  # [start_idx, end_idx, sectpr] — albom bo'limga o'tadigan oraliqlar
    changed = 0
    for i, el in enumerate(children):
        if el.tag != qn("w:tbl"):
            continue
        sectpr = sections[i]
        if sectpr is None:
            continue
        width = _table_width(el)
        portrait = _text_width(sectpr)
        w, h, _, _ = _page(sectpr)
        if not width or width <= portrait * FIT_SLACK:
            continue
        if w > h or width <= portrait * SHRINK_IN_PLACE:
            # bo'lim allaqachon albom yoki ozgina kengroq — shu yerning o'zida sig'diriladi
            _shrink_table(el, portrait, base_size)
            changed += 1
            continue
        _shrink_table(el, _text_width(sectpr, landscape=True), base_size)
        changed += 1

        start = end = i
        # jadval nomi ("5-jadval", "Jadval nomi ...") ham albom sahifaga
        j = i - 1
        while j >= 0 and i - j <= 3 and children[j].tag == qn("w:p") and _para_sectpr(children[j]) is None:
            text = _text(children[j])
            if not text:
                j -= 1
                continue
            if len(text) <= 300 and (_CAPTION_RE.search(text) or _CAPTION_END_RE.search(text) or i - j == 1 and len(text) <= 160):
                start = j
                j -= 1
                continue
            break
        # ostidagi izohlar
        j = i + 1
        while j < len(children) and j - i <= 8 and children[j].tag == qn("w:p") and _para_sectpr(children[j]) is None:
            text = _text(children[j])
            if text and not _NOTE_RE.search(text):
                break
            if text:
                end = j
            j += 1

        if regions and regions[-1][2] is sectpr and _small_gap(children[regions[-1][1] + 1:start]):
            regions[-1][1] = end  # ketma-ket keng jadvallar — bitta albom bo'lim
        else:
            regions.append([start, end, sectpr])

    # 2) bo'lim uzilishlari. Tartib bilan: bir bo'limda bir nechta albom oraliq bo'lsa, asl bo'lim boshi
    #    xossalari (titlePg, sahifa raqami boshlanishi, turi) faqat birinchi qismda qolishi kerak.
    for start, end, sectpr in regions:
        children[end].addnext(_section_break_para(_landscape_copy(sectpr)))
        before = copy.deepcopy(sectpr)  # bo'limning albomgacha qismi — asl xossalar shu yerda qoladi
        # albomdan keyingi qism — yangi sahifadan, birinchi sahifa sifatida emas
        _remove(sectpr, "w:type")
        _remove(sectpr, "w:titlePg")
        _remove(sectpr, "w:pgNumType")

        first = children[start]
        prev = first.getprevious()
        while prev is not None and _para_sectpr(prev) is None and _is_empty_para(prev):
            prev = prev.getprevious()
        if prev is None or _para_sectpr(prev) is not None:
            continue  # albom qism bo'lim boshida — oldidan bo'sh kitob sahifa qo'shilmaydi

        prev = first.getprevious()
        if prev.tag == qn("w:p") and _para_sectpr(prev) is None and _is_empty_para(prev):
            ppr = prev.find(qn("w:pPr"))
            if ppr is None:
                ppr = OxmlElement("w:pPr")
                prev.insert(0, ppr)
            ppr.append(before)  # mavjud bo'sh qatorni uzilishga aylantiramiz — ortiqcha bo'sh joy qolmaydi
        else:
            first.addprevious(_section_break_para(before))

    if changed:
        doc.save(dst)
    return changed


# ---------------- lex.uz HTML (.doc deb saqlangan) ----------------
HTML_WIDE_COLUMNS = 16  # shuncha va undan ko'p ustunli jadval — albom sahifaga (lex.uz da kenglik % da, ustun soni ishonchliroq)
_HTML_SECTION_BREAK = "<br clear=all style='page-break-before:always;mso-break-type:section-break'>"
_HTML_LAND_CSS = (
    "@page WordSectionLand {size:%s %s;mso-page-orientation:landscape;margin:%s;}"
    "div.WordSectionLand {page:WordSectionLand;}"
)


def _html_columns(table):
    rows = table.xpath("./tr|./tbody/tr|./thead/tr|./tfoot/tr")
    best = 0
    for row in rows:
        n = 0
        for cell in row.xpath("./td|./th"):
            try:
                n += max(1, int(cell.get("colspan") or 1))
            except ValueError:
                n += 1
        best = max(best, n)
    return best


def _split_before(root, node, include_node=True):
    """
    root ichini node oldidan (include_node=False bo'lsa — keyinidan) ikkiga bo'ladi: root da oldingi qism
    qoladi, keyingi qism root ning nusxasi sifatida qaytariladi (oraliqdagi ota elementlar ham nusxalanadi).
    """
    path = [node]
    while path[-1] is not root:
        path.append(path[-1].getparent())
    path.reverse()

    def shallow(el):
        clone = el.makeelement(el.tag, dict(el.attrib))
        return clone

    new_root = shallow(root)
    cursor = new_root
    for depth in range(1, len(path)):
        child = path[depth]
        following = list(child.itersiblings())
        if child is node:
            moving = ([child] if include_node else []) + following
            if not include_node and child.tail:
                tail, child.tail = child.tail, None
                cursor.text = (cursor.text or "") + tail
            for el in moving:
                cursor.append(el)
            break
        clone = shallow(child)
        cursor.append(clone)
        for el in following:
            cursor.append(el)
        cursor = clone
    return new_root


def landscape_wide_tables_html(src, dst):
    """lex.uz HTML hujjatidagi keng jadvallarni Word albom bo'limiga o'tkazadi. O'zgargan jadvallar soni."""
    import lxml.html

    raw = open(src, "rb").read()
    m = re.search(rb"charset\s*=\s*[\"']?([\w-]+)", raw[:4096], re.I)
    encoding = (m.group(1).decode() if m else "utf-8") or "utf-8"
    try:
        text = raw.decode(encoding)
    except (LookupError, UnicodeDecodeError):
        encoding = "utf-8"
        text = raw.decode("utf-8", errors="replace")

    page = re.search(r"@page\s+WordSection1\s*\{([^}]*)\}", text)
    if not page:
        return 0
    size = re.search(r"size\s*:\s*([\d.]+\w+)\s+([\d.]+\w+)", page.group(1))
    margin = re.search(r"margin\s*:\s*([^;]+)", page.group(1))
    if size:
        a, b = size.group(1), size.group(2)
        landscape_size = (b, a) if float(re.match(r"[\d.]+", a).group()) < float(re.match(r"[\d.]+", b).group()) else (a, b)
    else:
        landscape_size = ("297mm", "210mm")

    doc = lxml.html.document_fromstring(text)
    sections = doc.xpath("//div[contains(concat(' ', normalize-space(@class), ' '), ' WordSection1 ')]")
    if not sections:
        return 0

    changed = 0
    for table in doc.xpath("//table[not(ancestor::table)]"):
        if _html_columns(table) < HTML_WIDE_COLUMNS:
            continue
        section = next((a for a in table.iterancestors() if a in sections), None)
        if section is None:
            continue
        # lex.uz: jadval o'z blokida (<div class="TABLE_STD2"><div id=..>) — bo'linish shu blok chegarasida
        start = table
        while start.getparent() is not section and start.getparent().tag == "div" and len(start.getparent()) == 1:
            start = start.getparent()
        end = start
        sib = end.getnext()
        while sib is not None and _NOTE_RE.search(" ".join(sib.text_content().split())[:40] or "x"):
            end, sib = sib, sib.getnext()

        after = _split_before(section, end, include_node=False)
        middle = _split_before(section, start)
        middle.set("class", "WordSectionLand")
        for el in (middle, after):
            el.attrib.pop("id", None)
        after.tail, section.tail = section.tail, None
        section.addnext(middle)
        middle.addnext(after)
        for prev in (section, middle):
            prev.addnext(lxml.html.fragment_fromstring(_HTML_SECTION_BREAK))
        sections.append(after)
        changed += 1

    if not changed:
        return 0
    out = lxml.html.tostring(doc, encoding="unicode", method="html")
    css = _HTML_LAND_CSS % (landscape_size[0], landscape_size[1], margin.group(1).strip() if margin else "20mm")
    out = out.replace(page.group(0), page.group(0) + css, 1)
    with open(dst, "wb") as f:
        f.write(out.encode(encoding, errors="xmlcharrefreplace"))
    return changed


# ---------------- Django: tahrir uchun tayyor fayl ----------------
def word_download_path(edition):
    """
    Tahrirning "Word" fayli: keng jadvallar albom sahifada. O'zgartirish kerak bo'lmasa yoki
    ishlov berib bo'lmasa — asl fayl. (yo'l, yuklab olinadigan nom) qaytaradi.
    """
    from django.conf import settings

    from .shnq_docs import _convert_to_docx, _sniff

    src = edition.source_file.path
    original_name = os.path.basename(edition.source_file.name)
    stem = os.path.splitext(original_name)[0]
    kind = _sniff(src)
    if kind not in ("docx", "word97", "rtf", "html"):
        return src, original_name
    # lex.uz HTML hujjati .doc nomi bilan qoladi (Word uni shunday ochadi), qolganlari — .docx
    ext = ".doc" if kind == "html" else ".docx"
    download_name = f"{stem}{ext}"

    st = os.stat(src)
    key = hashlib.sha1(f"{VERSION}:{edition.source_file.name}:{st.st_size}:{int(st.st_mtime)}".encode()).hexdigest()[:12]
    folder = os.path.join(settings.MEDIA_ROOT, "FILES", "shnq_word")
    prefix = f"{edition._meta.model_name}-{edition.pk}-"
    target = os.path.join(folder, f"{prefix}{key}{ext}")
    marker = os.path.join(folder, f"{prefix}{key}.same")  # o'zgartirish kerak emasligi ma'lum — asl fayl
    if os.path.exists(target):
        return target, download_name
    if os.path.exists(marker):
        return src, original_name

    os.makedirs(folder, exist_ok=True)
    for old in glob.glob(os.path.join(folder, glob.escape(prefix) + "*")):
        try:
            os.remove(old)
        except OSError:
            pass

    with tempfile.TemporaryDirectory(prefix="shnq-word-") as tmp:
        out = os.path.join(tmp, "out" + ext)
        if kind == "html":
            changed = landscape_wide_tables_html(src, out)
        else:
            docx_path = src if kind == "docx" else _convert_to_docx(src, kind, tmp)
            changed = landscape_wide_tables(docx_path, out)
        if not changed:
            open(marker, "w").close()
            return src, original_name
        partial = target + f".{os.getpid()}.tmp"
        with open(out, "rb") as fin, open(partial, "wb") as fout:
            fout.write(fin.read())
        os.replace(partial, target)
    logger.info("Word: %s #%s — %s ta keng jadval albom sahifaga", edition._meta.model_name, edition.pk, changed)
    return target, download_name
