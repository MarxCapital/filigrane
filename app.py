import io
import re
import math
import base64
import zipfile
import streamlit as st
import streamlit.components.v1 as components
import pikepdf
import pdfplumber
from pypdf import PdfReader, PdfWriter, Transformation
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib import colors
from reportlab.pdfgen import canvas
from reportlab.lib.colors import white, black
from reportlab.pdfbase.pdfmetrics import stringWidth

# =============================================================================
# MISE EN FORME AUTOMATIQUE (max 2 pages par fiche)
# =============================================================================
#
# Objectif : lire un PDF contenant plusieurs fiches de lecons a la suite,
# reperer ou commence et ou finit chaque fiche, et recomposer celles qui
# depassent 2 pages pour qu'elles tiennent en 2 pages maximum, SANS changer
# un seul mot du contenu original (seules la police/les marges changent).
#
# Detection des fiches : le marqueur "Cours : CI/CP/CE1/CE2/CM1/CM2" apparait
# toujours au debut de chaque fiche, quel que soit le champ de formation.
# C'est ce marqueur qui sert a decouper le PDF fiche par fiche.

COURS_RE = re.compile(r"Cours\s*:\s*(CI|CP|CE1|CE2|CM1|CM2)\b")
MAX_PAGES_PER_FICHE = 2


def detect_fiches_from_pages(pages):
    """Retourne une liste de (start_idx, end_idx) 0-based : les bornes de
    pages de chaque fiche detectee, a partir d'une liste de pages
    pdfplumber DEJA OUVERTES (pour eviter de reparser le PDF plusieurs
    fois)."""
    starts = []
    n = len(pages)
    for i, page in enumerate(pages):
        text = page.extract_text() or ""
        if COURS_RE.search(text):
            starts.append(i)
    if not starts:
        return [(0, n - 1)] if n else []
    if starts[0] != 0:
        starts = [0] + starts
    ranges = []
    for idx, s in enumerate(starts):
        e = (starts[idx + 1] - 1) if idx + 1 < len(starts) else n - 1
        ranges.append((s, e))
    return ranges



# Les polices standard de reportlab (Helvetica) ne contiennent que le jeu de
# caracteres WinAnsi (cp1252). Les puces des fiches d'origine (Wingdings /
# Symbol, caracteres "zone privee" U+F0xx, carres ▪, coches ✓...) n'y existent
# pas : elles s'affichaient comme des caracteres bizarres (carres noirs, etc.).
# On les remplace donc par une vraie puce "•", et on normalise tout autre
# caractere non supporte (ligatures, espaces speciales...) de facon sure.
_BULLET_LIKE = set("▪▫■□●○◦‣⁃∙·▸►▶➢➤✓✔✗✘★☆❖◆◇")
_SPACE_LIKE = {"\u00a0": " ", "\u202f": " ", "\u2009": " ", "\u200a": " ",
               "\u2002": " ", "\u2003": " ", "\u200b": "", "\u200c": "",
               "\u200d": "", "\ufeff": "", "\u00ad": ""}


def sanitize_text(text: str) -> str:
    out = []
    for ch in text or "":
        o = ord(ch)
        if ch in _SPACE_LIKE:
            out.append(_SPACE_LIKE[ch])
        elif 0xE000 <= o <= 0xF8FF or ch in _BULLET_LIKE:
            out.append("•")
        elif ch in "\n\r\t":
            out.append(" ")
        elif o < 32:
            continue
        else:
            try:
                ch.encode("cp1252")
                out.append(ch)
            except UnicodeEncodeError:
                import unicodedata
                dec = unicodedata.normalize("NFKD", ch)
                dec = "".join(c for c in dec if not unicodedata.combining(c))
                try:
                    dec.encode("cp1252")
                    out.append(dec)
                except UnicodeEncodeError:
                    out.append("•" if unicodedata.category(ch).startswith("S") else "")
    return "".join(out)


def clean_join(text):
    """Recolle un texte multi-lignes (cellule de tableau) en une seule
    ligne, toujours avec une espace. On ne tente jamais de deviner une
    coupure de mot (risque de fusionner par erreur deux mots distincts) :
    au pire, un mot coupe par la mise en page d'origine garde un espace au
    milieu, exactement comme il apparaissait deja coupe visuellement dans
    le document source."""
    if not text:
        return ""
    parts = [p.strip() for p in text.split("\n")]
    return " ".join(p for p in parts if p).strip()


# --- Extraction enrichie : on garde le gras / l'italique d'origine (sous forme
# de balises reportlab <b>/<i>) pour pouvoir reproduire fidelement la mise en
# page, SANS changer un seul mot. Les caracteres du filigrane diagonal (non
# droits) sont ignores : ils polluaient auparavant le texte extrait. ---

_FOOTER_LINE_RE = re.compile(r"^\s*R[ée]alis[ée]e?\s+(?:et\s+con[çc]ue\s+)?par\b", re.I)
_PAGE_NUM_RE = re.compile(r"^\s*(?:page\s*)?\d+\s*(?:/|sur)\s*\d+\s*$", re.I)
_TAG_RE = re.compile(r"<[^>]+>")


def _visible_page(page):
    """Page sans les caracteres tournes (= filigrane diagonal existant)."""
    try:
        def _keep(o):
            if o.get("object_type") != "char":
                return True
            m = o.get("matrix")
            if m and (abs(m[1]) > 0.05 or abs(m[2]) > 0.05):
                return False  # glyphe tourne (filigrane diagonal)
            return o.get("upright", True)

        return page.filter(_keep)
    except Exception:
        return page


def _style_of(fontname):
    f = (fontname or "").lower()
    bold = ("bold" in f) or ("black" in f) or ("heavy" in f) or f.endswith("-bd")
    italic = ("italic" in f) or ("oblique" in f)
    return bold, italic


def _esc_markup(text):
    """Texte -> markup reportlab sur : caracteres non supportes normalises,
    &, <, > echappes, et la fleche -> dessinee avec la police Symbol (elle
    n'existe pas dans Helvetica)."""
    out = []
    for ch in text or "":
        if ch == "→":
            out.append('<font name="Symbol">→</font>')
            continue
        s = sanitize_text(ch)
        s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        out.append(s)
    return "".join(out)


def _lines_from_words(words, tol=2.5):
    words = sorted(words, key=lambda w: (w["top"], w["x0"]))
    lines = []
    for w in words:
        for ln in lines:
            if abs(ln["top"] - w["top"]) <= tol:
                ln["words"].append(w)
                break
        else:
            lines.append({"top": w["top"], "words": [w]})
    lines.sort(key=lambda l: l["top"])
    for ln in lines:
        ln["words"].sort(key=lambda w: w["x0"])
    return lines


def _line_markup(words):
    """Markup d'une ligne : les mots consecutifs de meme style sont regroupes
    dans une seule balise <b>/<i>."""
    runs = []
    cur_style, buf = None, []

    def flush():
        if not buf:
            return
        txt = " ".join(buf)
        b, i = cur_style
        if b:
            txt = f"<b>{txt}</b>"
        if i:
            txt = f"<i>{txt}</i>"
        runs.append(txt)

    for w in words:
        t = _esc_markup(w["text"])
        if not t.strip():
            continue
        st = _style_of(w.get("fontname"))
        if st != cur_style:
            flush()
            buf = []
            cur_style = st
        buf.append(t)
    flush()
    return " ".join(runs)


def _plain(markup):
    return re.sub(r"\s+", " ", _TAG_RE.sub("", markup)).strip()


def _strip_bi(markup):
    """Retire seulement le gras/italique et les retours a la ligne (pour les
    libelles, toujours affiches en gras)."""
    return re.sub(r"\s+", " ", re.sub(r"</?[bi]>|<br/>", " ", markup)).strip()


def _cell_markup(crop, keep_lines=False):
    """Markup d'une cellule (plusieurs lignes). Les lignes sont recollees avec
    une espace, sauf quand une nouvelle ligne commence par un mot en GRAS
    (« Je fais : », « Tu fais : », « Titre : »...) : on garde alors le retour
    a la ligne d'origine, comme dans le document source."""
    words = crop.extract_words(extra_attrs=["fontname"], keep_blank_chars=False)
    lines = _lines_from_words(words)
    parts, prev_plain = [], ""
    for ln in lines:
        mk = _line_markup(ln["words"])
        if not mk:
            continue
        first = ln["words"][0]
        first_bold = _style_of(first.get("fontname"))[0] and not re.fullmatch(
            r"\d+[.)]?", first["text"].strip()
        )
        if parts:
            ends_sentence = re.search(r"[.;!?»…)]\s*$", prev_plain)
            if first_bold and (keep_lines or ends_sentence):
                parts.append("<br/>")
            else:
                parts.append(" ")
        parts.append(mk)
        prev_plain = " ".join(w["text"] for w in ln["words"])
    return "".join(parts).strip()


def extract_page_blocks(page):
    """Retourne les blocs de contenu d'une page, ordonnes verticalement :
      ('header', top, gauche, droite) : cadre « FICHE n° ... / Cours : ... »
      ('row', top, label, description) : ligne de tableau (label en texte
          brut, description en markup reportlab)
      ('para', top, markup) : texte hors tableau."""
    page = _visible_page(page)
    tables = page.find_tables()
    blocks = []

    for t in tables:
        for row in t.rows:
            cells_bbox = row.cells
            valid_boxes = [c for c in cells_bbox if c]
            if not valid_boxes:
                continue
            row_top = min(c[1] for c in valid_boxes)
            cell_markups = []
            for c in cells_bbox:
                if c is None:
                    cell_markups.append("")
                    continue
                x0, top, x1, bottom = c
                crop = page.within_bbox((x0, top, x1, bottom))
                cell_markups.append(_cell_markup(crop, keep_lines=False))
            if not any(m.strip() for m in cell_markups):
                continue
            first_plain = _plain(cell_markups[0])
            if len(cell_markups) >= 2 and re.match(r"^FICHE\b", first_plain):
                # cadre d'en-tete : on garde les retours a la ligne d'origine
                hc = []
                for c in cells_bbox[:2]:
                    if c is None:
                        hc.append("")
                    else:
                        hc.append(_cell_markup(page.within_bbox(tuple(c)), keep_lines=True))
                blocks.append(("header", row_top, hc[0], hc[1]))
            elif len(cell_markups) >= 2:
                blocks.append(
                    ("row", row_top, _strip_bi(cell_markups[0]),
                     " ".join(m for m in cell_markups[1:] if m).strip())
                )
            elif first_plain:
                blocks.append(("para", row_top, cell_markups[0]))

    def in_any_table(word):
        for t in tables:
            x0, top, x1, bottom = t.bbox
            if word["x0"] >= x0 - 1 and word["x1"] <= x1 + 1 and word["top"] >= top - 1 and word["bottom"] <= bottom + 1:
                return True
        return False

    words = [
        w for w in page.extract_words(extra_attrs=["fontname"]) if not in_any_table(w)
    ]
    for line in _lines_from_words(words):
        mk = _line_markup(line["words"])
        if mk:
            blocks.append(("para", line["top"], mk))

    blocks.sort(key=lambda b: b[1])
    # on retire les pieds de page / numeros de page d'origine : ils sont
    # remplaces par la bande « Realisee et concue par ... » de l'application
    cleaned = []
    for b in blocks:
        if b[0] == "para":
            p = _plain(b[2])
            if _FOOTER_LINE_RE.match(p) or _PAGE_NUM_RE.match(p):
                continue
        cleaned.append(b)
    return cleaned


# --- Fiches dont les « ELEMENTS DE PLANIFICATION » sont du texte libre ------
# Certaines fiches d'origine n'ont pas de tableau pour la partie planification :
# tout (titres, FICHE / Titre / Cours / Date, Durée, Contenus, Stratégies,
# Matériel, Objectif) est écrit en lignes centrées. On retrouve ici les
# rubriques grâce à leurs intitulés pour les ranger dans le même cadre que le
# modèle (libellé à gauche, contenu à droite). Aucun mot n'est modifié.

_FREE_BAR1_RE = re.compile(r"\b([IVXL]+)\s*-\s*([ÉE]L[ÉE]MENTS\s+DE\s+PLANIFICATION)", re.I)
_FREE_BAR2_RE = re.compile(r"\b([IVXL]+)\s*-\s*(D[ÉE]ROULEMENT)", re.I)
_FREE_FIELD_RE = re.compile(
    r"(?:(?P<n>\d+)\s*-\s*)?(?P<name>Dur[ée]e|Contenus?\s+de\s+formation"
    r"|Strat[ée]gies\s+d.enseignement\s*/\s*apprentissage\s*/\s*[ée]valuation"
    r"|Mat[ée]riel|Objectifs?(?:\s*\(s\))?\s+de\s+la\s+s[ée]quence)\s*:?",
    re.I,
)
_FREE_SUB_RE = re.compile(
    r"(?:^|\s)-\s*(?=(?:Comp[ée]tences?\s+\w+|Connaissances\s+et\s+techniques)\s*:)"
)


def _fmt_contenus(value):
    parts = [p.strip() for p in _FREE_SUB_RE.split(value) if p.strip()]
    out = []
    for p in parts:
        m = re.match(r"^([^:]{2,60}:)\s*(.*)$", p)
        out.append(f"<b>{m.group(1)}</b> {m.group(2)}".strip() if m else p)
    return "<br/>".join(out)


def restructure_free_text(blocks):
    """Si le début de la fiche est du texte libre (pas de tableau pour la
    planification), le convertit en : titres, cadre d'en-tête, bandeau
    « I- ELEMENTS DE PLANIFICATION » et lignes libellé | contenu. Sinon
    (ou en cas de doute) retourne les blocs inchangés."""
    try:
        first = next((i for i, b in enumerate(blocks) if b[0] in ("row", "header")), len(blocks))
        lead = blocks[:first]
        paras = [b for b in lead if b[0] == "para"]
        if not paras:
            return blocks
        texts = [_plain(b[2]) for b in paras]
        full = " ".join(texts)
        if not (_FREE_BAR1_RE.search(full) and _FREE_BAR2_RE.search(full)):
            return blocks
        fi = next((i for i, t in enumerate(texts) if re.match(r"^FICHE\b", t, re.I)), None)
        if fi is None:
            return blocks

        # 1) titres centres (discipline / semaine-jour / thème)
        merged = []
        for t in texts[:fi]:
            if merged and t.startswith(":"):
                merged[-1] += " " + t
            else:
                merged.append(t)
        titles = []
        for t in merged:
            m = re.match(r"^(.*?\S)\s+(\d+\s*(?:[èe]me|[èe]re|re|er|e)\s+semaine\b.*)$", t, re.I)
            titles.extend([m.group(1), m.group(2)] if m else [t])

        # 2) cadre d'en-tête
        body = " ".join(texts[fi:])
        b1 = _FREE_BAR1_RE.search(body)
        b2 = _FREE_BAR2_RE.search(body)
        m_t = re.search(r"\bTitre\s*:", body, re.I)
        m_c = re.search(r"\bCours\s*:", body, re.I)
        m_d = re.search(r"\bDate\s+de\s+d[ée]roulement\s*:", body, re.I)
        if not (b1 and b2 and m_t and m_c and m_d) or not (m_t.start() < m_c.start() < m_d.start() < b1.start() < b2.start()):
            return blocks
        fiche = body[: m_t.start()].strip()
        titre = body[m_t.end(): m_c.start()].strip()
        cours = body[m_c.end(): m_d.start()].strip()
        date = body[m_d.end(): b1.start()].strip() or "……………………"
        left = f"<b>{fiche}</b><br/><b>Titre :</b> {titre}"
        right = f"<b>Cours :</b> {cours}<br/><b>Date de déroulement :</b> {date}"

        # 3) rubriques de la planification
        plan = body[b1.end(): b2.start()]
        marks = []
        for m in _FREE_FIELD_RE.finditer(plan):
            is_mat = re.match(r"mat", m.group("name"), re.I)
            if (is_mat and ":" in m.group(0)) or (not is_mat and m.group("n")):
                marks.append(m)
        if not marks:
            return blocks
        rows = []
        for k, m in enumerate(marks):
            end = marks[k + 1].start() if k + 1 < len(marks) else len(plan)
            value = plan[m.end(): end].strip()
            name = re.sub(r"\s+", " ", m.group("name"))
            label = (f"{m.group('n')}- " if m.group("n") else "") + name
            if re.match(r"contenus?", name, re.I):
                value = _fmt_contenus(value)
            rows.append(("prow", 0, label, value))

        out = [("para", 0, t) for t in titles]
        out.append(("header", 0, left, right))
        out.append(("row", 0, re.sub(r"\s+", " ", b1.group(0)).strip(), ""))
        out.extend(rows)
        out.append(("row", 0, re.sub(r"\s+", " ", b2.group(0)).strip(), ""))
        return out + blocks[first:]
    except Exception:
        return blocks


def extract_fiche_blocks_from_pages(pages, start_idx, end_idx):
    """Extrait, dans l'ordre de lecture, tous les blocs (paragraphes et
    lignes de tableau) des pages [start_idx, end_idx] d'une fiche, a
    partir d'une liste de pages pdfplumber DEJA OUVERTES."""
    all_blocks = []
    for i in range(start_idx, end_idx + 1):
        all_blocks.extend(extract_page_blocks(pages[i]))
    return restructure_free_text(all_blocks)


# =============================================================================
# FILIGRANE DIAGONAL (modele actuel, applique a toutes les fiches)
# =============================================================================

DIAGONAL_COVERAGE = 0.78
DIAGONAL_FONT_NAME = "Helvetica-Bold"


def draw_diagonal_watermark(canvas_obj, page_w, page_h, text):
    """Dessine un filigrane diagonal (coin bas-gauche -> coin haut-droit),
    centre, en une seule ligne (nom + mention "Realisee et concue par ..."
    deja combines par l'appelant dans `text`).

    Rendu en CONTOUR NOIR PUR (mode de rendu de texte "stroke", sans
    remplissage) : seul le bord des lettres est trace en noir, l'interieur
    reste transparent, exactement comme un tampon. Deux avantages par
    rapport a un remplissage plein ou a une transparence /ca :
      - un contour vectoriel reste net sur TOUS les lecteurs PDF (aucune
        transparence n'est utilisee, donc rien qui puisse etre mal gere
        par un lecteur PDF) ;
      - l'interieur transparent des lettres laisse voir le contenu/fond de
        la page a travers, meme si ce filigrane est place au premier plan."""
    if not text:
        return
    angle_rad = math.atan2(page_h, page_w)
    angle_deg = math.degrees(angle_rad)
    diag_len = math.hypot(page_w, page_h)
    target_span = DIAGONAL_COVERAGE * diag_len

    font_size = 40.0
    local_width = stringWidth(text, DIAGONAL_FONT_NAME, font_size)
    if local_width <= 0:
        local_width = font_size * max(len(text), 1) * 0.5
    scale = target_span / local_width
    final_font_size = font_size * scale
    final_width = local_width * scale
    line_width = max(0.5, final_font_size * 0.016)

    canvas_obj.saveState()
    canvas_obj.translate(page_w / 2, page_h / 2)
    canvas_obj.rotate(angle_deg)
    canvas_obj.setLineWidth(line_width)
    canvas_obj.setStrokeColor(colors.black)

    text_obj = canvas_obj.beginText(-final_width / 2, -final_font_size * 0.35)
    text_obj.setFont(DIAGONAL_FONT_NAME, final_font_size)
    text_obj.setTextRenderMode(1)  # 1 = contour seul (stroke), pas de remplissage
    text_obj.setStrokeColor(colors.black)
    text_obj.textOut(text)
    canvas_obj.drawText(text_obj)

    canvas_obj.restoreState()


# =============================================================================
# MISE EN PAGE « FICHE » (modele de reference)
# =============================================================================
#
# Reproduit la presentation des fiches de reference : 3 titres centres en
# gras, cadre d'en-tete (« FICHE n° ... / Titre ... » | « Cours ... / Date ... »),
# puis des tableaux quadrilles avec bandeaux gris pour chaque grande partie
# (I- ELEMENTS DE PLANIFICATION, II- DEROULEMENT, RETOUR ET PROJECTION),
# bandeaux clairs pour les sous-parties, libelles en gras a gauche.
# Seules les donnees changent : tout le texte vient de la fiche d'origine.

_BAR_BG = colors.Color(0.902, 0.902, 0.902)
_SUB_BG = colors.Color(0.953, 0.953, 0.953)
_ROMAN_BAR_RE = re.compile(r"^[IVXLC]+\s*[-–.)]\s*\S")
_BAR_KEYS_RE = re.compile(
    r"^(RETOUR ET PROJECTION|R[ÉE]INVESTISSEMENT|[ÉE]L[ÉE]MENTS DE PLANIFICATION|D[ÉE]ROULEMENT)\b"
)


def _slash(text):
    """« a/b » -> « a / b » dans les libelles : permet le retour a la ligne
    (comme dans le modele : d'enseignement / d'apprentissage / d'evaluation)."""
    return re.sub(r"\s*/\s*", " / ", text)


def _is_section_bar(text):
    t = _plain(text)
    if not t or t != t.upper():
        return False
    return bool(_ROMAN_BAR_RE.match(t) or _BAR_KEYS_RE.match(t))


def _label_ratio(bar_text):
    u = _plain(bar_text).upper()
    if "PLANIFICATION" in u:
        return 0.195
    if "ROULEMENT" in u:
        return 0.145
    if "RETOUR" in u or "INVESTISSEMENT" in u or "PROJECTION" in u:
        return 0.175
    return 0.18


def render_fiche_pages(blocks, font_size=9.5, leading_factor=1.18,
                        margin=1.5 * cm, page_size=A4, watermark_text=None):
    """Recompose les blocs en 1 ou 2 pages via reportlab, avec la mise en
    page de reference. Retourne (pdf_bytes, nb_pages)."""
    buf = io.BytesIO()
    side = max(margin, 1.2 * cm)
    bottom = max(margin, 1.9 * cm)  # on laisse la place a la bande de pied de page
    doc = SimpleDocTemplate(
        buf, pagesize=page_size,
        leftMargin=side, rightMargin=side,
        topMargin=margin, bottomMargin=bottom,
    )
    fs = font_size
    lead = fs * leading_factor
    avail = page_size[0] - 2 * side

    body = ParagraphStyle("f_body", fontName="Helvetica", fontSize=fs, leading=lead)
    label = ParagraphStyle("f_label", parent=body, fontName="Helvetica-Bold")
    sub = ParagraphStyle("f_sub", parent=body, fontName="Helvetica-Bold")
    bar = ParagraphStyle("f_bar", parent=body, fontName="Helvetica-Bold",
                         fontSize=fs * 1.22, leading=fs * 1.22 * leading_factor)
    head = ParagraphStyle("f_head", parent=body, alignment=1, fontName="Helvetica-Bold")
    t_sizes = [min(fs * 1.65, 17), min(fs * 1.45, 14.5), min(fs * 1.33, 12.5)]
    titles = [
        ParagraphStyle(f"f_title{i}", fontName="Helvetica-Bold", fontSize=sz,
                       leading=sz * 1.2, alignment=1, spaceAfter=fs * 0.15)
        for i, sz in enumerate(t_sizes)
    ]

    pad = [
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 2.4), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.4),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.6, colors.black),
    ]

    story = []

    # ---- 1) titres centres + cadre d'en-tete -------------------------------
    first_row = next((i for i, b in enumerate(blocks) if b[0] in ("row", "header")), len(blocks))
    lead_paras = [b for b in blocks[:first_row] if b[0] == "para"]
    rest = [b for b in blocks[first_row:]] if first_row < len(blocks) else []
    for k, b in enumerate(lead_paras):
        story.append(Paragraph(_plain(b[2]), titles[min(k, 2)]))
    if lead_paras:
        story.append(Spacer(1, fs * 0.5))

    # ---- 2) corps : une table par grande partie ---------------------------
    sec = {"bar": None, "rows": [], "ratio": 0.18, "strat": False}
    header_done = [False]

    def flush():
        rows = sec["rows"]
        if not rows:
            return
        if (sec["bar"] and "ROULEMENT" in _plain(sec["bar"]).upper()
                and not sec["strat"] and rows and rows[0][0] == "bar"):
            rows.insert(1, ("strat", "Stratégies", "Description"))
        c1 = avail * sec["ratio"]
        # colonne des libelles assez large pour que les libelles courts
        # (« NOUS FAISONS », « Rappel (5 min) »...) tiennent sur une ligne
        labels = [_slash(_plain(a)) for k, a, _b in rows if k == "row" and _plain(a)]
        short = [t for t in labels if len(t) <= 16]
        need = 0
        if short:
            need = max(stringWidth(t, "Helvetica-Bold", fs) for t in short) + 9
        words = [w for t in labels for w in t.split()]
        if words:  # aucun mot de libelle ne doit etre coupe en deux
            need = max(need, max(stringWidth(w, "Helvetica-Bold", fs) for w in words) + 9)
        c1 = max(c1, min(need, avail * 0.28))
        data, cmds = [], list(pad)
        for r, (kind, a, b) in enumerate(rows):
            if kind == "bar":
                data.append([Paragraph(a, bar), ""])
                cmds += [("SPAN", (0, r), (1, r)), ("BACKGROUND", (0, r), (1, r), _BAR_BG)]
            elif kind == "sub":
                data.append([Paragraph(a, sub), ""])
                cmds += [("SPAN", (0, r), (1, r)), ("BACKGROUND", (0, r), (1, r), _SUB_BG)]
            elif kind == "strat":
                data.append([Paragraph(a, head), Paragraph(b, head)])
                cmds.append(("BACKGROUND", (0, r), (1, r), _SUB_BG))
            elif kind == "full":
                data.append([Paragraph(b, body), ""])
                cmds.append(("SPAN", (0, r), (1, r)))
            else:
                data.append([Paragraph(_slash(a), label), Paragraph(b, body)])
        tbl = Table(data, colWidths=[c1, avail - c1])
        tbl.setStyle(TableStyle(cmds))
        story.append(tbl)
        story.append(Spacer(1, fs * 0.65))
        sec["rows"] = []

    for b in rest:
        kind = b[0]
        if kind == "header":
            if header_done[0]:
                continue  # en-tete repete sur une page suivante : ignore
            header_done[0] = True
            flush()
            left = Paragraph(b[2], body)
            right = Paragraph(b[3], body)
            ht = Table([[left, right]], colWidths=[avail * 0.667, avail * 0.333])
            ht.setStyle(TableStyle(pad))
            story.append(ht)
            story.append(Spacer(1, fs * 0.65))
        elif kind == "prow":
            sec["rows"].append(("row", b[2], b[3]))
        elif kind == "row":
            lab, desc = b[2], b[3]
            if not desc.strip() and lab.strip():
                if _is_section_bar(lab):
                    flush()
                    sec["bar"], sec["ratio"], sec["strat"] = lab, _label_ratio(lab), False
                    sec["rows"].append(("bar", lab, ""))
                else:
                    sec["rows"].append(("sub", lab, ""))
            elif _plain(lab).lower().startswith("stratégies") and _plain(desc).lower() == "description":
                if not sec["strat"]:
                    sec["strat"] = True
                    sec["rows"].append(("strat", lab, desc))
            elif not lab.strip():
                sec["rows"].append(("full", "", desc))
            else:
                sec["rows"].append(("row", lab, desc))
        else:  # paragraphe isole (hors tableau)
            flush()
            story.append(Paragraph(b[2], body))
            story.append(Spacer(1, fs * 0.3))
    flush()

    diagonal_text = f"Réalisée et conçue par {watermark_text}" if watermark_text else None
    page_counter = {"n": 0}

    def _on_page(c, d):
        page_counter["n"] += 1
        draw_diagonal_watermark(c, page_size[0], page_size[1], diagonal_text)

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    buf.seek(0)
    return buf.read(), page_counter["n"]


def fit_fiche_to_two_pages(blocks, max_pages=MAX_PAGES_PER_FICHE, watermark_text=None):
    """Cherche la plus GRANDE taille de police (donc la plus lisible) qui
    fait tenir la fiche dans max_pages pages.

    Optimisation : plutot que de tester les tailles de police une par une
    en partant de la plus grande (jusqu'a 12 rendus complets dans le pire
    cas), on procede par recherche dichotomique sur la liste ordonnee des
    candidats. Le nombre de pages ne peut que diminuer (ou rester egal)
    quand on descend dans la liste (police/marges plus petites), donc
    quelques rendus (environ log2(12) ~= 4) suffisent au lieu de 12,
    pour un resultat strictement identique."""
    candidates = [
        (10.5, 1.20, 1.4 * cm),
        (10.0, 1.19, 1.3 * cm),
        (9.5, 1.18, 1.3 * cm),
        (9.0, 1.17, 1.2 * cm),
        (8.5, 1.15, 1.2 * cm),
        (8.0, 1.13, 1.2 * cm),
        (7.5, 1.11, 1.1 * cm),
        (7.0, 1.08, 1.0 * cm),
        (6.5, 1.06, 0.9 * cm),
    ]
    n = len(candidates)
    cache = {}

    def render(i):
        if i not in cache:
            font_size, leading_factor, margin = candidates[i]
            data, nb_pages = render_fiche_pages(
                blocks, font_size, leading_factor, margin, watermark_text=watermark_text
            )
            cache[i] = (data, nb_pages, font_size)
        return cache[i]

    lo, hi = 0, n - 1
    best = None
    while lo <= hi:
        mid = (lo + hi) // 2
        data, nb_pages, font_size = render(mid)
        if nb_pages <= max_pages:
            best = (data, nb_pages, font_size)
            hi = mid - 1
        else:
            lo = mid + 1

    if best is not None:
        return best
    # Aucun candidat ne suffit (fiche vraiment tres longue) : on garde le
    # plus petit essaye plutot que de produire une fiche vide.
    return render(n - 1)


def reformat_pdf(pdf_bytes, watermark_text=None, max_pages=MAX_PAGES_PER_FICHE):
    """Repere chaque fiche dans le PDF et la recompose avec la mise en page
    standard (titres centres, cadres, bandeaux gris), en limitant chaque
    fiche a max_pages pages. Toutes les fiches sont recomposees, meme celles
    qui ne depassent pas la limite. Retourne (pdf_bytes, rapport, pages_recomposees)
    ou rapport est une liste de dicts (une entree par fiche) et
    pages_recomposees est l'ensemble des indices 0-based, dans le PDF de
    sortie, des pages regenerees par reportlab (elles contiennent deja le
    filigrane correct, dessine directement, et ne doivent donc pas etre
    signalees comme "filigrane non trouve" lors de l'etape suivante).

    Le PDF source n'est ouvert avec pdfplumber qu'UNE SEULE FOIS."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    writer = PdfWriter()
    report = []
    reflowed_pages = set()
    out_idx = 0

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        pages = pdf.pages
        ranges = detect_fiches_from_pages(pages)

        for idx, (s, e) in enumerate(ranges):
            nb_orig = e - s + 1

            blocks = extract_fiche_blocks_from_pages(pages, s, e)
            if not blocks:
                # Echec d'extraction : on garde les pages originales plutot que
                # de produire une fiche vide.
                for p in range(s, e + 1):
                    writer.add_page(reader.pages[p])
                    out_idx += 1
                report.append({"fiche": idx + 1, "pages_avant": nb_orig, "pages_apres": nb_orig, "modifiee": False})
                continue

            # Toutes les fiches passent par la mise en page standard. Une fiche
            # d'1 page vise 1 page ; si elle n'y tient pas, on autorise max_pages.
            target = max(1, min(nb_orig, max_pages))
            data, nb_pages, font_size = fit_fiche_to_two_pages(blocks, target, watermark_text)
            if nb_pages > target and target < max_pages:
                data, nb_pages, font_size = fit_fiche_to_two_pages(blocks, max_pages, watermark_text)
            sub_reader = PdfReader(io.BytesIO(data))
            for p in sub_reader.pages:
                writer.add_page(p)
                reflowed_pages.add(out_idx)
                out_idx += 1
            report.append({
                "fiche": idx + 1, "pages_avant": nb_orig, "pages_apres": nb_pages,
                "modifiee": True, "police": font_size,
            })

    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    return out.read(), report, reflowed_pages


# =============================================================================
# DETECTION GENERIQUE DES ARTEFACTS DE PAGINATION
# (pied de page / en-tete / filigrane), quel que soit leur format d'origine
# =============================================================================
#
# Les logiciels d'export PDF marquent le pied de page / en-tete / filigrane
# comme un bloc "Artifact" balise par /Artifact <<...>> BDC ... EMC, avec
# /Type /Pagination et un /Subtype parmi /Footer, /Header ou /Watermark.
# Le contenu peut etre du texte direct, un Form XObject, ou une IMAGE
# (tampon matriciel) : plutot que d'essayer de reecrire le texte dans
# chacun de ces formats (fragile), on supprime purement et simplement tout
# bloc marque /Artifact /Pagination, quel que soit son contenu, puis on
# ajoute le filigrane "maison" par-dessus, de facon uniforme.

ARTIFACT_RE = re.compile(
    rb"/Artifact\s*<<(?P<dict>[^>]*)>>\s*BDC(?P<body>.*?)EMC",
    re.DOTALL,
)

PAGINATION_SUBTYPES = (b"/Footer", b"/Header", b"/Watermark")


def is_pagination_artifact(dict_bytes: bytes) -> bool:
    return b"/Pagination" in dict_bytes and any(
        s in dict_bytes for s in PAGINATION_SUBTYPES
    )


def strip_pagination_artifacts(page: pikepdf.Page) -> bool:
    """Retire de la page tous les blocs marques /Artifact /Pagination
    (pied de page, en-tete, filigrane), quel que soit leur contenu
    (texte direct, Form XObject ou Image XObject). Retourne True si au
    moins un bloc a ete retire."""
    page.contents_coalesce()
    contents = page.obj["/Contents"]
    data = contents.read_bytes()

    matches = list(ARTIFACT_RE.finditer(data))
    if not matches:
        return False

    removed = False
    new_data = data
    for m in reversed(matches):
        if is_pagination_artifact(m.group("dict")):
            new_data = new_data[: m.start()] + new_data[m.end():]
            removed = True

    if removed:
        contents.write(new_data)
    return removed


def personalize_artifacts(pdf_bytes: bytes):
    """Parcourt toutes les pages et retire tous les filigranes / pieds de
    page / en-tetes detectes, quel que soit leur format d'origine."""
    pdf = pikepdf.open(io.BytesIO(pdf_bytes))
    pages_without_marker = []
    for i, page in enumerate(pdf.pages):
        found = strip_pagination_artifacts(page)
        if not found:
            pages_without_marker.append(i + 1)
    out = io.BytesIO()
    pdf.save(out)
    out.seek(0)
    return out.read(), pages_without_marker


def build_watermark_overlay(page_w: float, page_h: float, diagonal_text: str) -> bytes:
    """Construit un calque PDF (1 page) contenant uniquement le filigrane
    diagonal, aux dimensions reelles de la page."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(page_w, page_h))
    draw_diagonal_watermark(c, page_w, page_h, diagonal_text)
    c.save()
    buf.seek(0)
    return buf.read()


def add_diagonal_watermark_overlay(pdf_bytes: bytes, new_name: str, skip_pages=None) -> bytes:
    """Ajoute le filigrane diagonal "maison" (nom + mention "Realisee et
    concue par ..." sur une seule ligne) sur toutes les pages, sauf celles
    listees dans `skip_pages` (indices 0-based) : ce sont les pages deja
    recomposees par la mise en forme automatique, qui contiennent deja ce
    filigrane, dessine directement lors de leur generation."""
    skip_pages = skip_pages or set()
    diagonal_text = f"Réalisée et conçue par {new_name}"
    reader = PdfReader(io.BytesIO(pdf_bytes))
    writer = PdfWriter()

    overlay_cache = {}
    for idx, page in enumerate(reader.pages):
        if idx in skip_pages:
            writer.add_page(page)
            continue

        left = float(page.mediabox.left)
        bottom = float(page.mediabox.bottom)
        w = float(page.mediabox.width)
        h = float(page.mediabox.height)
        key = (round(w, 1), round(h, 1))
        if key not in overlay_cache:
            overlay_bytes = build_watermark_overlay(w, h, diagonal_text)
            overlay_cache[key] = PdfReader(io.BytesIO(overlay_bytes)).pages[0]

        # IMPORTANT (compatibilite pypdf >= 7.0) : on attache d'abord la
        # page a l'ecrivain (writer.add_page), puis on fusionne le calque
        # sur CETTE page deja attachee. Fusionner directement sur une page
        # issue du lecteur, avant qu'elle soit attachee a un writer, est
        # une methode devenue invalide avec pypdf 7.0 ("Calling
        # PageObject.replace_contents() for pages not assigned to a writer
        # ... has been removed in pypdf 7.0.0").
        attached_page = writer.add_page(page)
        # over=False : le filigrane est place SOUS le contenu reel de la
        # page (et non par-dessus). Le texte d'origine reste donc
        # parfaitement net et lisible ; le contour du filigrane apparait
        # partout ailleurs (zones blanches de la page).
        if left or bottom:
            attached_page.merge_transformed_page(
                overlay_cache[key], Transformation().translate(left, bottom), over=False
            )
        else:
            attached_page.merge_page(overlay_cache[key], over=False)

    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    return out.read()


# =============================================================================
# PIED DE PAGE CALIBRE (gabarit A4) : ajoute "Realisee et concue par ..."
# en bas de chaque page, quel que soit son contenu d'origine.
# =============================================================================

REF_PAGE_W = 595.32
REF_PAGE_H = 841.92
FOOTER_TOP_FROM_TOP = 795.216
FOOTER_BOTTOM_FROM_TOP = 806.256


def build_overlay(page_w: float, page_h: float, new_text: str) -> bytes:
    """Construit un calque PDF (1 page) : rectangle blanc + nouveau texte,
    positionne proportionnellement a la taille reelle de la page. La bande
    couvre presque toute la largeur (pour effacer tout residu existant) et
    la taille du texte s'adapte pour toujours tenir et rester bien centree,
    quelle que soit la longueur du nom."""
    scale_y = page_h / REF_PAGE_H

    margin = 12
    rect_x0 = margin
    rect_x1 = page_w - margin
    rect_y0 = page_h - (FOOTER_BOTTOM_FROM_TOP * scale_y) - 3
    rect_y1 = page_h - (FOOTER_TOP_FROM_TOP * scale_y) + 3

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(page_w, page_h))
    c.setFillColor(white)
    c.rect(rect_x0, rect_y0, rect_x1 - rect_x0, rect_y1 - rect_y0, fill=1, stroke=0)

    available_width = (rect_x1 - rect_x0) - 20
    font_size = 11.0
    min_font_size = 6.0
    tw = stringWidth(new_text, "Helvetica", font_size)
    if tw > available_width and available_width > 0:
        font_size = max(min_font_size, font_size * available_width / tw)
        tw = stringWidth(new_text, "Helvetica", font_size)

    c.setFillColor(black)
    c.setFont("Helvetica", font_size)
    baseline_y = page_h - (FOOTER_BOTTOM_FROM_TOP * scale_y) + 2.2
    c.drawString((page_w - tw) / 2, baseline_y, new_text)
    c.save()
    buf.seek(0)
    return buf.read()


def add_footer_band(pdf_bytes: bytes, new_name: str) -> bytes:
    new_text = f"Réalisée et conçue par {new_name}"
    reader = PdfReader(io.BytesIO(pdf_bytes))
    writer = PdfWriter()

    overlay_cache = {}
    for page in reader.pages:
        left = float(page.mediabox.left)
        bottom = float(page.mediabox.bottom)
        w = float(page.mediabox.width)
        h = float(page.mediabox.height)
        key = (round(w, 1), round(h, 1))
        if key not in overlay_cache:
            overlay_bytes = build_overlay(w, h, new_text)
            overlay_cache[key] = PdfReader(io.BytesIO(overlay_bytes)).pages[0]

        # Meme remarque que dans add_diagonal_watermark_overlay : on
        # attache d'abord la page au writer, puis on fusionne dessus
        # (compatibilite pypdf >= 7.0).
        attached_page = writer.add_page(page)
        if left or bottom:
            attached_page.merge_transformed_page(
                overlay_cache[key], Transformation().translate(left, bottom)
            )
        else:
            attached_page.merge_page(overlay_cache[key])

    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    return out.read()


def process_pdf(pdf_bytes: bytes, new_name: str, watermark_mode: str, add_footer: bool, reformat: bool = False):
    """watermark_mode controle ce qui est fait du filigrane existant :
      - "replace" : le filigrane (quel que soit son format d'origine) est
        supprime puis remplace par le nouveau filigrane diagonal (nom du
        client + mention "Realisee et concue par ...").
      - "remove"  : le filigrane est supprime, sans qu'aucun nouveau
        filigrane ne soit ajoute.
      - "keep"    : le filigrane d'origine n'est pas touche.
    `add_footer` reste independant : il ajoute (ou pas) la bande
    "Realisee et concue par ..." en bas de page, quel que soit le
    traitement applique au filigrane."""
    reformat_report = None
    reflowed_pages = set()
    if reformat:
        pdf_bytes, reformat_report, reflowed_pages = reformat_pdf(
            pdf_bytes,
            watermark_text=(new_name if watermark_mode == "replace" else None),
            max_pages=MAX_PAGES_PER_FICHE,
        )

    pages_without_marker = []
    if watermark_mode in ("replace", "remove"):
        stripped_bytes, pages_without_marker = personalize_artifacts(pdf_bytes)
        pages_without_marker = [
            p for p in pages_without_marker if (p - 1) not in reflowed_pages
        ]
        if watermark_mode == "replace":
            final_bytes_wm = add_diagonal_watermark_overlay(stripped_bytes, new_name, skip_pages=reflowed_pages)
        else:
            final_bytes_wm = stripped_bytes
    else:  # "keep"
        final_bytes_wm = pdf_bytes

    final_bytes = add_footer_band(final_bytes_wm, new_name) if add_footer else final_bytes_wm
    return final_bytes, pages_without_marker, reformat_report


def make_zip(files: list[tuple[str, bytes]]) -> bytes:
    """Construit une archive .zip en memoire a partir d'une liste (nom, contenu)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files:
            zf.writestr(name, data)
    buf.seek(0)
    return buf.read()


def make_direct_download_link(data: bytes, filename: str, mime: str, label: str) -> str:
    """Construit un lien <a> de telechargement direct, avec le fichier
    encode en base64 et integre directement dans le HTML (data URI),
    rendu via un composant HTML isole (pas via st.markdown, dont le
    filtrage de securite peut supprimer les liens data:)."""
    b64 = base64.b64encode(data).decode()
    return (
        '<div style="margin:0;padding:2px;font-family:sans-serif;">'
        f'<a download="{filename}" href="data:{mime};base64,{b64}" '
        f'style="display:inline-block;padding:0.55rem 1.1rem;border-radius:10px;'
        f'border:1.5px solid #1E6FD9;color:#0B3D91;background:#FFFFFF;'
        f'text-decoration:none;font-weight:600;">{label}</a>'
        '</div>'
    )


# =============================================================================
# Interface Streamlit
# =============================================================================

st.set_page_config(
    page_title="Nettoyeur de fiches",
    page_icon="📄",
    layout="centered",
    initial_sidebar_state="collapsed",
)

st.markdown(
    """
    <style>
        :root {
            --bleu-fonce: #0B3D91;
            --bleu: #1E6FD9;
            --bleu-clair: #EAF2FE;
            --bleu-bordure: #C7DCFB;
        }

        .stApp {
            background: linear-gradient(180deg, #F3F8FF 0%, #FFFFFF 320px);
        }

        .app-header {
            background: linear-gradient(120deg, var(--bleu-fonce), var(--bleu));
            padding: 2rem 2rem 1.6rem 2rem;
            border-radius: 18px;
            color: #FFFFFF;
            margin-bottom: 1.8rem;
            box-shadow: 0 8px 24px rgba(11, 61, 145, 0.18);
        }
        .app-header h1 {
            color: #FFFFFF;
            font-size: 1.6rem;
            margin: 0 0 0.4rem 0;
        }
        .app-header p {
            color: #DCE9FF;
            margin: 0;
            font-size: 0.95rem;
        }

        .section-card {
            background: #FFFFFF;
            border: 1px solid var(--bleu-bordure);
            border-radius: 14px;
            padding: 1.4rem 1.5rem;
            margin-bottom: 1.2rem;
            box-shadow: 0 2px 10px rgba(11, 61, 145, 0.05);
        }
        .section-card h3 {
            color: var(--bleu-fonce);
            font-size: 1.05rem;
            margin-top: 0;
            margin-bottom: 0.8rem;
        }

        .stTextInput input, .stFileUploader, div[data-testid="stFileUploaderDropzone"] {
            border-radius: 10px !important;
        }
        div[data-testid="stFileUploaderDropzone"] {
            background-color: var(--bleu-clair) !important;
            border: 1.5px dashed var(--bleu-bordure) !important;
        }

        .stButton > button[kind="primary"] {
            background-color: var(--bleu);
            border: none;
            border-radius: 10px;
            padding: 0.55rem 1.4rem;
            font-weight: 600;
            box-shadow: 0 4px 14px rgba(30, 111, 217, 0.3);
        }
        .stButton > button[kind="primary"]:hover {
            background-color: var(--bleu-fonce);
        }

        .stDownloadButton > button {
            background-color: #FFFFFF;
            color: var(--bleu-fonce);
            border: 1.5px solid var(--bleu);
            border-radius: 10px;
            font-weight: 600;
        }
        .stDownloadButton > button:hover {
            background-color: var(--bleu-clair);
        }

        div[data-testid="stVerticalBlockBorderWrapper"] {
            border-radius: 12px !important;
            border-color: var(--bleu-bordure) !important;
            background-color: #FBFDFF;
        }

        .stCaption, .stMarkdown small {
            color: #4A6D9C;
        }
    </style>

    <div class="app-header">
        <h1>📄 Personnalisation de fiches pedagogiques</h1>
        <p>Detection automatique du filigrane existant : remplacement, suppression pure, ou pied de page (nom du client) sur un ou plusieurs PDF.</p>
    </div>
    """,
    unsafe_allow_html=True,
)

st.markdown('<div class="section-card">', unsafe_allow_html=True)
st.markdown("### 1. Fiches à traiter")
uploaded_files = st.file_uploader(
    "Depose ici un ou plusieurs fichiers PDF",
    type=["pdf"],
    accept_multiple_files=True,
    label_visibility="collapsed",
    key="pdf_uploader",
)
if uploaded_files:
    st.caption(f"✅ {len(uploaded_files)} fichier(s) sélectionné(s).")
    _suspect_files = []
    with st.expander("Voir le détail des fichiers sélectionnés", expanded=False):
        for f in uploaded_files:
            size_kb = len(f.getvalue()) / 1024
            if size_kb < 1:
                _suspect_files.append(f.name)
                st.write(f"⚠️ **{f.name}** — {size_kb:.1f} Ko (semble vide/incomplet)")
            else:
                st.write(f"✅ {f.name} — {size_kb:.0f} Ko")
    if _suspect_files:
        st.warning(
            "Le transfert de certains fichiers semble incomplet : "
            f"{', '.join(_suspect_files)}. Retire-les puis resélectionne-les "
            "avant de lancer le traitement."
        )
st.markdown("</div>", unsafe_allow_html=True)

st.markdown('<div class="section-card">', unsafe_allow_html=True)
st.markdown("### 2. Nom du nouveau client")
new_name = st.text_input(
    "Nom a afficher",
    placeholder="ex : TOHOUINDJI E. Alice",
    label_visibility="collapsed",
)
st.markdown("**Filigrane existant**")
_WATERMARK_MODE_LABELS = {
    "replace": "Le remplacer par un nouveau filigrane (nom du client)",
    "remove": "Le supprimer, sans en ajouter un nouveau",
    "keep": "Ne pas y toucher",
}
watermark_mode_label = st.radio(
    "Que faire du filigrane existant ?",
    list(_WATERMARK_MODE_LABELS.values()),
    index=0,
    label_visibility="collapsed",
)
watermark_mode = next(
    k for k, v in _WATERMARK_MODE_LABELS.items() if v == watermark_mode_label
)
add_footer = st.checkbox(
    "Ajouter aussi une bande « Réalisée et conçue par ... » en bas de chaque page",
    value=True,
)
reformat = st.checkbox(
    "Appliquer la mise en page standard à toutes les fiches "
    "(titres centrés, cadres et bandeaux gris ; 2 pages max, "
    "police ajustée, sans changer le texte)",
    value=True,
)
st.markdown("</div>", unsafe_allow_html=True)

col_btn = st.columns([1, 1, 1])[1]
with col_btn:
    lancer = st.button("✨ Générer", type="primary", use_container_width=True)

if lancer:
    if not uploaded_files:
        st.error("Merci d'ajouter au moins un fichier PDF.")
    elif not new_name.strip():
        st.error("Merci de saisir un nom.")
    elif watermark_mode == "keep" and not add_footer:
        st.error("Merci de sélectionner au moins une action (filigrane et/ou pied de page).")
    else:
        results = []  # (nom_fichier, bytes, pages_sans_marqueur, erreur)
        progress = st.progress(0.0, text="Traitement en cours...")
        for i, uploaded_file in enumerate(uploaded_files):
            progress.progress(
                i / len(uploaded_files),
                text=f"Traitement de {uploaded_file.name} ({i + 1}/{len(uploaded_files)})...",
            )
            try:
                pdf_bytes = uploaded_file.read()
                if not pdf_bytes:
                    raise ValueError(
                        "Ce fichier est arrivé vide (transfert incomplet depuis ton téléphone). "
                        "Retire-le du sélecteur puis resélectionne-le avant de relancer."
                    )
                if not pdf_bytes.lstrip()[:5].startswith(b"%PDF-"):
                    raise ValueError(
                        "Ce fichier ne semble pas être un PDF valide (transfert probablement "
                        "incomplet). Resélectionne-le puis réessaie."
                    )
                final_bytes, pages_without_marker, reformat_report = process_pdf(
                    pdf_bytes, new_name.strip(), watermark_mode, add_footer, reformat
                )
            except Exception as e:
                results.append((uploaded_file.name, None, None, None, str(e)))
            else:
                base_name = uploaded_file.name.rsplit(".", 1)[0]
                out_filename = f"{base_name}_{new_name.strip().replace(' ', '_')}.pdf"
                results.append((out_filename, final_bytes, pages_without_marker, reformat_report, None))
        progress.progress(1.0, text="Termine !")
        progress.empty()

        st.session_state["results"] = results
        st.session_state["results_name"] = new_name.strip()
        st.session_state["results_watermark_mode"] = watermark_mode

results = st.session_state.get("results")

if results:
    n_ok = sum(1 for r in results if r[4] is None)
    n_err = sum(1 for r in results if r[4] is not None)
    if n_err:
        st.warning(f"{n_ok} fichier(s) traite(s), {n_err} en erreur.")
    else:
        st.success(f"{n_ok} fichier(s) traite(s) avec succes !")

    ok_files = [(name, data) for name, data, _, _, err in results if err is None]
    if len(ok_files) > 1:
        zip_bytes = make_zip(ok_files)
        zip_name = f"fiches_{st.session_state['results_name'].replace(' ', '_')}.zip"
        st.download_button(
            "⬇️ Telecharger tous les fichiers (.zip)",
            data=zip_bytes,
            file_name=zip_name,
            mime="application/zip",
            key="dl_zip",
        )
        try:
            st.caption("Le bouton ci-dessus ne fonctionne pas / donne une erreur de connexion ?")
            components.html(
                make_direct_download_link(zip_bytes, zip_name, "application/zip", "⬇️ Lien direct (.zip)"),
                height=60,
            )
        except Exception as e:
            st.caption(f"(Lien de secours indisponible : {e})")

    st.markdown("### 3. Résultats")

    if st.button("🔄 Nouveau lot (effacer ces résultats)"):
        del st.session_state["results"]
        st.rerun()

    for out_filename, final_bytes, pages_without_marker, reformat_report, error in results:
        if error is not None:
            st.error(f"❌ {out_filename} : {error}")
            continue

        with st.container(border=True):
            st.write(f"**{out_filename}**")
            _mode = st.session_state.get("results_watermark_mode", "replace")
            if _mode == "keep":
                st.caption("Filigrane non modifie (option « Ne pas y toucher »).")
            elif _mode == "remove":
                if pages_without_marker:
                    st.caption(
                        "ℹ️ Aucun filigrane detecte sur la ou les page(s) : "
                        f"{', '.join(map(str, pages_without_marker))} (rien a supprimer)."
                    )
                else:
                    st.caption("🧹 Filigrane supprime sur toutes les pages (aucun nouveau filigrane ajoute).")
            else:  # "replace"
                if pages_without_marker:
                    st.caption(
                        "ℹ️ Aucun ancien filigrane detecte sur la ou les page(s) : "
                        f"{', '.join(map(str, pages_without_marker))} (rien a supprimer). "
                        "Le nouveau filigrane a tout de meme ete ajoute par-dessus sur ces pages."
                    )
                else:
                    st.caption("Ancien filigrane detecte, supprime et remplace par le nouveau sur toutes les pages.")

            if reformat_report:
                modifiees = [r for r in reformat_report if r["modifiee"]]
                if modifiees:
                    details = " · ".join(
                        f"fiche {r['fiche']} ({r['pages_avant']}→{r['pages_apres']} pages, "
                        f"police {r['police']:.1f}pt)"
                        for r in modifiees
                    )
                    st.caption(f"🗜️ Mise en page standard appliquee : {details}")
                else:
                    st.caption("🗜️ Aucune fiche n'a pu etre recomposee (extraction impossible) : pages d'origine conservees.")

            st.download_button(
                "⬇️ Telecharger ce PDF",
                data=final_bytes,
                file_name=out_filename,
                mime="application/pdf",
                key=f"dl_{out_filename}",
            )
            try:
                st.caption("Erreur de connexion / téléchargement suspendu avec le bouton ci-dessus ?")
                components.html(
                    make_direct_download_link(final_bytes, out_filename, "application/pdf", "⬇️ Lien direct"),
                    height=60,
                )
            except Exception as e:
                st.caption(f"(Lien de secours indisponible : {e})")
