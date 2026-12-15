"""Genera el PDF y el Excel del presupuesto/factura.

Diseño: «Tarjetas» (design/tokens.json, boceto 08). Idioma del documento: castellano o valenciano (user["doc_lang"]).
"""
import json
import re
from datetime import date, timedelta
from pathlib import Path

from fpdf import FPDF
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from .config import FILES, ROOT
from . import nlu
from .nlu import UNIT_LABEL, money, vocab

TK = json.loads((ROOT / "design" / "tokens.json").read_text(encoding="utf-8"))
C = {k: tuple(int(v[i:i + 2], 16) for i in (1, 3, 5)) for k, v in TK["color"].items()}
S, SP, R = TK["font"]["size_pt"], TK["space_mm"], TK["radius_mm"]

L = {
    "es": dict(presupuesto="Presupuesto", factura="Factura", num="Nº", fecha="Fecha", valido="Válido hasta",
               cliente="Cliente", concepto="Concepto", cant="Cant.", ud="Ud.", precio="Precio", importe="Importe",
               base="Base imponible", iva="IVA", ret="Retención IRPF", total="Total", acepto="Acepto el presupuesto",
               firma="Firma y fecha del cliente", nif="NIF", tel="Tel.",
               val30="Presupuesto válido 30 días. Precios con materiales incluidos salvo indicación contraria.",
               pago="Forma de pago: transferencia a {iban}.", origen="Según presupuesto {n}.",
               iva10="IVA reducido del 10%: obra de renovación o reparación de vivienda (art. 91.Uno.2.10º Ley 37/1992)."),
    "ca": dict(presupuesto="Pressupost", factura="Factura", num="Núm.", fecha="Data", valido="Vàlid fins",
               cliente="Client", concepto="Concepte", cant="Quant.", ud="Ut.", precio="Preu", importe="Import",
               base="Base imposable", iva="IVA", ret="Retenció IRPF", total="Total", acepto="Accepte el pressupost",
               firma="Signatura i data del client", nif="NIF", tel="Tel.",
               val30="Pressupost vàlid 30 dies. Preus amb materials inclosos excepte indicació contrària.",
               pago="Forma de pagament: transferència a {iban}.", origen="Segons el pressupost {n}.",
               iva10="IVA reduït del 10%: obra de renovació o reparació d'habitatge (art. 91.U.2.10é Llei 37/1992)."),
}
UNIT_CA = {"ud": "ut."}


def _out(uid: str, name: str) -> Path:
    d = FILES / uid
    d.mkdir(parents=True, exist_ok=True)
    return d / name


def filename(doc: dict, ext: str) -> str:
    cli = (doc["cliente"].get("nombre") or "cliente").replace(" ", "_")
    return f"{doc['tipo'].capitalize()}_{doc['numero']}_{cli}.{ext}"


def _concepto(it: dict, lang: str) -> tuple[str, str]:
    """El concepto tal y como lo dijo el pintor (en su idioma). El lugar solo aparte si no lo dijo ya en el concepto."""
    est = nlu.estancia_extra(it)
    return it["concepto"], (_to_ca(est) if lang == "ca" else est)


def _to_ca(text: str) -> str:
    """Traduce palabras sueltas (sin distinguir mayúsculas) respetando la mayúscula inicial."""
    m = {k.strip().lower(): v.strip() for k, v in vocab().get("estancias_ca", {}).items()}
    if not m or not text:
        return text
    rx = re.compile(r"\b(" + "|".join(map(re.escape, sorted(m, key=len, reverse=True))) + r")\b", re.I)

    def rep(mt):
        src, dst = mt.group(0), m[mt.group(0).lower()]
        return (dst[:1].upper() if src[:1].isupper() else dst[:1].lower()) + dst[1:]

    return rx.sub(rep, text)


class _PDF(FPDF):
    def __init__(self, foot: str):
        super().__init__(format="A4")
        self.foot = foot
        files = TK["font"]["files"]
        self.add_font("J", "", str(ROOT / files["regular"]))
        self.add_font("J", "B", str(ROOT / files["semibold"]))
        self.add_font("JX", "", str(ROOT / files["extrabold"]))
        self.set_margins(SP["page_margin"], SP["page_margin"], SP["page_margin"])
        self.set_auto_page_break(True, margin=26)
        self.alias_nb_pages()

    def header(self):
        self.set_fill_color(*C["page"])
        self.rect(0, 0, self.w, self.h, style="F")

    def footer(self):
        self.set_y(-12)
        self.font(S["label"], color="muted")
        self.cell(0, 4, self.foot)
        self.cell(0, 4, f"{self.page_no()}/{{nb}}", align="R")

    def font(self, size, style="", color="ink", family="J"):
        self.set_font(family, style, size)
        self.set_text_color(*C[color])

    def card(self, x, y, w, h, fill="card", corners=True):
        self.set_fill_color(*C["shadow"])
        self.rect(x, y + 0.5, w, h, style="F", round_corners=corners, corner_radius=R["card"])
        self.set_fill_color(*C[fill])
        self.rect(x, y, w, h, style="F", round_corners=corners, corner_radius=R["card"])


def make_pdf(user: dict, doc: dict) -> Path:
    biz, lang = user["negocio"], user.get("doc_lang", "es")
    t = L[lang]
    M, W, PAD = SP["page_margin"], 210 - 2 * SP["page_margin"], SP["card_pad"]
    pdf = _PDF(f"{biz.get('nombre', '')} · {t['nif']} {biz.get('nif', '')}")
    pdf.add_page()

    # 1 · Cabecera: logo + datos del profesional
    lines = [x for x in (f"{t['nif']} {biz.get('nif', '')}", biz.get("direccion"),
                         " · ".join(x for x in (biz.get("telefono"), biz.get("email")) if x)) if x]
    hh = max(TK["logo_mm"] + 2 * PAD, 2 * PAD + 6 + 4.3 * len(lines))
    pdf.card(M, M, W, hh)
    lx, ly, ls = M + PAD, M + (hh - TK["logo_mm"]) / 2, TK["logo_mm"]
    logo = biz.get("logo")
    try:
        if not (logo and Path(logo).exists()):
            raise FileNotFoundError
        pdf.image(logo, x=lx, y=ly, h=ls, keep_aspect_ratio=True, w=ls * 2.5)
    except Exception:
        pdf.set_fill_color(*C["primary"])
        pdf.rect(lx, ly, ls, ls, style="F", round_corners=True, corner_radius=R["logo"])
        ini = "".join(w[0] for w in (biz.get("nombre") or "P").split() if len(w) > 2 and w[0].isalpha()).upper()[:2]
        pdf.font(13, color="on_primary", family="JX")
        pdf.set_xy(lx, ly)
        pdf.cell(ls, ls, ini, align="C")
    pdf.set_xy(M, M + PAD)
    pdf.font(S["business"], family="JX")
    pdf.cell(W - PAD, 6, biz.get("nombre", ""), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.font(S["small"] + 0.5, color="muted")
    for line in lines:
        pdf.cell(W - PAD, 4.3, line, align="R", new_x="LMARGIN", new_y="NEXT")

    # 2 · Título y datos del documento
    y = M + hh + 9
    pdf.set_xy(M, y)
    pdf.font(S["title"], family="JX")
    pdf.cell(0, 10, t[doc["tipo"]], new_x="LMARGIN", new_y="NEXT")
    hoy = date.fromisoformat(doc["fecha"])
    meta = [(f"{t['num']} ", "muted", ""), (doc["numero"], "primary", "B"),
            (f"     {t['fecha']}: {hoy.strftime('%d/%m/%Y')}", "muted", "")]
    if doc["tipo"] == "presupuesto":
        meta.append((f"     {t['valido']}: {(hoy + timedelta(days=30)).strftime('%d/%m/%Y')}", "muted", ""))
    pdf.set_y(pdf.get_y() + 1)
    for txt, col, st in meta:
        pdf.font(S["body"], st, col)
        pdf.cell(pdf.get_string_width(txt), 5, txt)
    y = pdf.get_y() + 10

    # 3 · Cliente
    c = doc["cliente"]
    clines = [x for x in (f"{t['nif']} {c['nif']}" if c.get("nif") else None, c.get("direccion"),
                          f"{t['tel']} {c['telefono']}" if c.get("telefono") else None) if x]
    ch = 2 * PAD + 4 + 5.5 + 4.6 * len(clines)
    pdf.card(M, y, W, ch)
    pdf.set_xy(M + PAD, y + PAD)
    pdf.set_char_spacing(1.2)
    pdf.font(S["label"], "B", "muted")
    pdf.cell(0, 4, t["cliente"].upper(), new_x="LMARGIN", new_y="NEXT")
    pdf.set_char_spacing(0)
    pdf.set_x(M + PAD)
    pdf.font(S["body"] + 1.5, "B")
    pdf.cell(0, 5.5, c.get("nombre") or "", new_x="LMARGIN", new_y="NEXT")
    pdf.font(S["body"], color="muted")
    for line in clines:
        pdf.set_x(M + PAD)
        pdf.cell(0, 4.6, line, new_x="LMARGIN", new_y="NEXT")
    y += ch + SP["gap"]

    # 4 · Partidas (tarjeta con cabecera lavanda)
    # Si todas las partidas son a precio cerrado (unidad "pa"), usamos tabla limpia de 2 columnas (Descripción | Importe)
    lump_sum_only = bool(doc["partidas"]) and all(it.get("unidad") == "pa" for it in doc["partidas"])
    if lump_sum_only:
        cols = [(t["concepto"], 144, "L"), (t["importe"], 38, "R")]
    else:
        cols = [(t["concepto"], 92, "L"), (t["cant"], 18, "R"), (t["ud"], 14, "C"), (t["precio"], 28, "R"), (t["importe"], 30, "R")]
    scale = W / sum(w for _, w, _ in cols)
    cols = [(n, w * scale, a) for n, w, a in cols]
    cw = cols[0][1] - 2 * PAD
    rows = []
    for it in doc["partidas"]:
        con, est = _concepto(it, lang)
        pdf.font(S["body"], "B")
        nl = len(pdf.multi_cell(cw, 4.4, con, dry_run=True, output="LINES"))
        rows.append((it, con, est, 2 * SP["row_pad"] + 4.4 * nl + (4 if est else 0)))
    head_h, limit = 8, pdf.h - 28

    def table_head(y):
        pdf.set_fill_color(*C["primary_soft"])
        pdf.rect(M, y, W, head_h, style="F", round_corners=("TOP_LEFT", "TOP_RIGHT"), corner_radius=R["card"])
        x = M
        pdf.set_char_spacing(0.8)
        pdf.font(S["label"], "B", "primary")
        for n, w, a in cols:
            pdf.set_xy(x + (PAD if a == "L" else 0), y)
            pdf.cell(w - (PAD if a != "C" else 0), head_h, n.upper(), align=a)
            x += w
        pdf.set_char_spacing(0)
        return y + head_h

    def start_chunk(y, k):
        """Tarjeta blanca + cabecera para las filas desde k que caben en esta página.
        Si la tabla no cabe entera, se parte en una tarjeta por página y se repite la cabecera."""
        h, j = 0, k
        while j < len(rows) and y + head_h + h + rows[j][3] <= limit:
            h += rows[j][3]
            j += 1
        pdf.card(M, y, W, head_h + h)
        return table_head(y)

    if y + head_h + rows[0][3] > limit:
        pdf.add_page()
        y = M
    y = start_chunk(y, 0)
    first = True
    for k, (it, con, est, h) in enumerate(rows):
        if y + h > limit:  # salto de página
            pdf.add_page()
            y = start_chunk(M, k)
            first = True
        if not first:
            pdf.set_draw_color(*C["line"])
            pdf.line(M + PAD, y, M + W - PAD, y)
        first = False
        pdf.set_xy(M + PAD, y + SP["row_pad"])
        pdf.font(S["body"], "B")
        pdf.multi_cell(cw, 4.4, con, align="L", new_x="LMARGIN", new_y="NEXT")
        if est:
            pdf.set_x(M + PAD)
            pdf.font(S["small"], color="muted")
            pdf.cell(cw, 4, est)
        unit = UNIT_LABEL.get(it["unidad"], it["unidad"])
        unit = UNIT_CA.get(it["unidad"], unit) if lang == "ca" else unit
        vals = [money(it["importe"])] if lump_sum_only else [
            f"{it['cantidad']:g}".replace(".", ","), unit, money(it["precio_unitario"]), money(it["importe"])
        ]
        x = M + cols[0][1]
        pdf.font(S["body"])
        for (n, w, a), v in zip(cols[1:], vals):
            pdf.set_xy(x, y + SP["row_pad"])
            if n == t["importe"]:
                pdf.font(S["body"], "B")
            pdf.cell(w - (PAD if a == "R" else 0), 4.4, v, align=a)
            x += w
        y += h
    y += SP["gap"]

    # 5 · Totales
    trs = [(t["base"], money(doc["base"])), (f"{t['iva']} {doc['iva']:g}%", money(doc["cuota_iva"]))]
    if doc.get("retencion"):
        trs.append((f"{t['ret']} {doc['retencion']:g}%", "-" + money(doc["cuota_retencion"])))
    tw, th = 84, 2 * PAD - 2 + 6 * len(trs) + 11
    if y + th > pdf.h - 30:
        pdf.add_page()
        y = M
    tx = M + W - tw
    pdf.card(tx, y, tw, th)
    yy = y + PAD - 1
    for label, val in trs:
        pdf.set_xy(tx + PAD, yy)
        pdf.font(S["body"], color="muted")
        pdf.cell(tw / 2, 6, label)
        pdf.font(S["body"], "B")
        pdf.cell(tw / 2 - 2 * PAD, 6, val, align="R")
        yy += 6
    pdf.set_fill_color(*C["primary"])
    pdf.rect(tx + 2, yy + 1, tw - 4, 10, style="F", round_corners=True, corner_radius=R["pill"])
    pdf.set_xy(tx + PAD, yy + 1)
    pdf.font(S["total"] - 2, color="on_primary", family="JX")
    pdf.cell(tw / 2, 10, t["total"])
    pdf.font(S["total"], color="on_primary", family="JX")
    pdf.cell(tw / 2 - 2 * PAD, 10, money(doc["total"]), align="R")
    y += th + 7

    # 6 · Notas
    notas = [doc["notas"]] if doc.get("notas") else []
    if doc["tipo"] == "presupuesto":
        notas.append(t["val30"])
    if biz.get("iban"):
        notas.insert(0, t["pago"].format(iban=biz["iban"]))
    if doc["iva"] == 10:
        notas.append(t["iva10"])
    if doc.get("origen"):
        notas.append(t["origen"].format(n=doc["origen"]))
    pdf.set_xy(M, y)
    pdf.font(S["small"], color="muted")
    for n in notas:
        pdf.multi_cell(W, 4, n, new_x="LMARGIN", new_y="NEXT")

    # 7 · Aceptación (solo presupuesto), abajo a la derecha
    if doc["tipo"] == "presupuesto":
        sy = max(pdf.get_y() + 8, pdf.h - 40)
        if sy > pdf.h - 30:
            pdf.add_page()
            sy = pdf.h - 40
        sx = M + W - 84
        pdf.set_draw_color(*C["ink"])
        pdf.line(sx, sy, M + W, sy)
        pdf.set_xy(sx, sy + 1.5)
        pdf.font(S["small"], "B")
        pdf.cell(84, 4, t["acepto"], new_x="LEFT", new_y="NEXT")
        pdf.font(S["small"], color="muted")
        pdf.cell(84, 4, t["firma"])

    path = _out(user["id"], filename(doc, "pdf"))
    pdf.output(str(path))
    return path


def make_xlsx(user: dict, doc: dict) -> Path:
    t = L[user.get("doc_lang", "es")]
    wb = Workbook()
    ws = wb.active
    ws.title = doc["numero"]
    primary = TK["color"]["primary"][1:]
    bold, head_fill = Font(bold=True), PatternFill("solid", fgColor=primary)
    thin = Side(style="thin", color="D0D7E2")
    ws["A1"] = f"{t[doc['tipo']].upper()} {doc['numero']}"
    ws["A1"].font = Font(bold=True, size=14, color=primary)
    ws["A2"] = f"{user['negocio'].get('nombre', '')} · NIF {user['negocio'].get('nif', '')}"
    ws["A3"] = f"{t['cliente']}: {doc['cliente'].get('nombre') or ''}   {doc['cliente'].get('direccion') or ''}"
    ws["A4"] = f"{t['fecha']}: {date.fromisoformat(doc['fecha']).strftime('%d/%m/%Y')}"
    hdr = [t["concepto"], "", t["cant"], t["ud"], t["precio"], t["importe"]]
    for col, h in enumerate(hdr, 1):
        cell = ws.cell(row=6, column=col, value=h)
        cell.font, cell.fill = Font(bold=True, color="FFFFFF"), head_fill
    r = 7
    for it in doc["partidas"]:
        con, est = _concepto(it, user.get("doc_lang", "es"))
        ws.cell(r, 1, con)
        ws.cell(r, 2, est)
        ws.cell(r, 3, it["cantidad"])
        ws.cell(r, 4, UNIT_LABEL.get(it["unidad"], it["unidad"]))
        ws.cell(r, 5, it["precio_unitario"]).number_format = '#,##0.00 "€"'
        ws.cell(r, 6, f"=C{r}*E{r}").number_format = '#,##0.00 "€"'
        for col in range(1, 7):
            ws.cell(r, col).border = Border(bottom=thin)
        r += 1
    last = r - 1
    r += 1
    totals = [(t["base"], f"=SUM(F7:F{last})"), (f"{t['iva']} {doc['iva']:g}%", f"=F{r}*{doc['iva'] / 100}")]
    if doc.get("retencion"):
        totals.append((f"{t['ret']} {doc['retencion']:g}%", f"=-F{r}*{doc['retencion'] / 100}"))
    for i, (label, formula) in enumerate(totals):
        ws.cell(r + i, 5, label).font = bold
        ws.cell(r + i, 6, formula).number_format = '#,##0.00 "€"'
    tr = r + len(totals)
    ws.cell(tr, 5, t["total"].upper()).font = Font(bold=True, size=12)
    cc = ws.cell(tr, 6, f"=SUM(F{r}:F{tr - 1})")
    cc.font, cc.number_format = Font(bold=True, size=12), '#,##0.00 "€"'
    for col, w in zip("ABCDEF", (52, 22, 11, 9, 16, 16)):
        ws.column_dimensions[col].width = w
    ws.cell(6, 1).alignment = Alignment(horizontal="left")
    path = _out(user["id"], filename(doc, "xlsx"))
    wb.save(path)
    return path
