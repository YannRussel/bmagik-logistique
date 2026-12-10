"""
Exports PDF (WeasyPrint) et Excel (openpyxl).

- Mouvements de stock sur une période (avec filtres type / produit)
- État du stock du magasin à l'instant T
- Bons imprimables : bon de livraison (sortie), bon d'entrée, demande d'approvisionnement
- Rapport du mois en PDF (le fichier Excel du mois existe déjà dans rapport_mensuel.py)
"""
import base64
import io
import re
from datetime import datetime

from django.conf import settings
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink

POLICE = "Arial"
BLEU = "5a44c8"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


# ── PDF ─────────────────────────────────────────────────────────────────────

def _logo_base64():
    chemin = settings.BASE_DIR / "logistique" / "static" / "logistique" / "img" / "logo-bmagik.png"
    try:
        return "data:image/png;base64," + base64.b64encode(chemin.read_bytes()).decode()
    except OSError:
        return ""


def pdf_response(template, contexte, nom_fichier, request=None, telecharger=False):
    from weasyprint import HTML

    ctx = {"logo": _logo_base64(), "genere_le": timezone.localtime(), **contexte}
    if request is not None:
        ctx["genere_par"] = request.user
    html = render_to_string(template, ctx, request=request)
    pdf = HTML(string=html, base_url=str(settings.BASE_DIR)).write_pdf()
    r = HttpResponse(pdf, content_type="application/pdf")
    r["Content-Disposition"] = f'{"attachment" if telecharger else "inline"}; filename="{nom_fichier}"'
    return r


# ── Excel ───────────────────────────────────────────────────────────────────

def excel_response(wb, nom_fichier):
    buf = io.BytesIO()
    wb.save(buf)
    r = HttpResponse(buf.getvalue(), content_type=XLSX)
    r["Content-Disposition"] = f'attachment; filename="{nom_fichier}"'
    return r


def nom_onglet(texte, deja_pris=()):
    """Nom d'onglet valide pour Excel : 31 caractères max, sans [ ] : * ? / \\ et unique dans le classeur."""
    nom = re.sub(r"[\[\]:*?/\\]", "-", texte).strip("' ")[:31] or "Feuille"
    base, i = nom, 2
    while nom.lower() in {n.lower() for n in deja_pris}:
        suffixe = f" ({i})"
        nom = base[:31 - len(suffixe)] + suffixe
        i += 1
    return nom


def feuille(wb, titre, sous_titre, colonnes, premiere=False):
    """colonnes : [(en-tête, largeur, format)] ; retourne (ws, n° de la première ligne de données)."""
    ws = wb.active if premiere else wb.create_sheet()
    ws.title = nom_onglet(titre, [f.title for f in wb.worksheets if f is not ws])
    ws.cell(row=1, column=1, value=f"Bmagik — {titre}").font = Font(name=POLICE, bold=True, size=14, color=BLEU)
    ws.cell(row=2, column=1, value=sous_titre).font = Font(name=POLICE, italic=True, color="5B667A")
    fin = Side(style="thin", color="C9D4E5")
    for i, (t, w, _) in enumerate(colonnes, start=1):
        c = ws.cell(row=4, column=i, value=t)
        c.font = Font(name=POLICE, bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=BLEU)
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = Border(left=fin, right=fin, top=fin, bottom=fin)
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[4].height = 30
    ws.freeze_panes = "A5"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "4:4"
    return ws, 5


def ecrire_ligne(ws, r, valeurs, colonnes, gras=False, fond=None):
    fin = Side(style="thin", color="E3E8F0")
    for i, v in enumerate(valeurs, start=1):
        if isinstance(v, datetime) and timezone.is_aware(v):
            v = timezone.localtime(v).replace(tzinfo=None)
        c = ws.cell(row=r, column=i, value=v)
        c.font = Font(name=POLICE, bold=gras)
        c.border = Border(bottom=fin)
        if fond:
            c.fill = PatternFill("solid", fgColor=fond)
        fmt = colonnes[i - 1][2] if i <= len(colonnes) else None
        if fmt:
            c.number_format = fmt


def fin_feuille(ws, derniere_ligne, nb_colonnes):
    if derniere_ligne >= 5:
        ws.auto_filter.ref = f"A4:{get_column_letter(nb_colonnes)}{derniere_ligne}"


# ── Mouvements ──────────────────────────────────────────────────────────────

def excel_mouvements(mouvements, libelle_periode):
    from .models import MouvementStock

    wb = Workbook()
    cols = [("Date", 17, "dd/mm/yyyy hh:mm"), ("Réf.", 10, None), ("Article", 30, None), ("Unité", 10, None),
            ("Type", 22, None), ("Ajouté (+)", 11, "#,##0"), ("Retiré (−)", 11, "#,##0"), ("Stock après", 12, "#,##0"),
            ("Pièce / détail", 40, None), ("Par", 20, None)]
    ws, r0 = feuille(wb, "Mouvements de stock", libelle_periode, cols, premiere=True)
    r = r0
    for m in mouvements:
        par = (m.utilisateur.get_full_name() or m.utilisateur.username) if m.utilisateur else ""
        ecrire_ligne(ws, r, [m.date, m.produit.reference, m.produit.nom, m.produit.unite, m.get_type_display(),
                             m.quantite if m.quantite > 0 else None, -m.quantite if m.quantite < 0 else None,
                             m.stock_apres, m.note, par], cols)
        r += 1
    if r > r0:
        ecrire_ligne(ws, r, ["TOTAL", "", "", "", "", f"=SUM(F{r0}:F{r - 1})", f"=SUM(G{r0}:G{r - 1})", "", "", ""],
                     cols, gras=True, fond="E5EEFB")
    fin_feuille(ws, r - 1, len(cols))

    # Résumé par article
    cols2 = [("Réf.", 10, None), ("Article", 30, None), ("Unité", 10, None), ("Entrées", 11, "#,##0"),
             ("Sorties vers clients", 14, "#,##0"), ("Ajustements", 12, "#,##0"), ("Retours", 10, "#,##0"),
             ("Variation", 11, "#,##0")]
    ws2, r = feuille(wb, "Résumé par article", libelle_periode, cols2)
    resume = {}
    for m in mouvements:
        d = resume.setdefault(m.produit_id, {"p": m.produit, "entree": 0, "sortie": 0, "ajustement": 0, "retour": 0})
        d[m.type] = d.get(m.type, 0) + m.quantite
    debut = r
    for d in sorted(resume.values(), key=lambda d: d["p"].nom):
        ecrire_ligne(ws2, r, [d["p"].reference, d["p"].nom, d["p"].unite, d["entree"], -d["sortie"], d["ajustement"],
                              d["retour"], f"=D{r}-E{r}+F{r}+G{r}"], cols2)
        r += 1
    fin_feuille(ws2, r - 1, len(cols2))
    wb.calculation.fullCalcOnLoad = True
    return wb


# ── État du stock ───────────────────────────────────────────────────────────

def _feuille_stock(wb, titre, sous_titre, produits, avec_prix, avec_categorie, premiere=False):
    """Une feuille « état du stock » pour une liste de produits ; retourne la feuille."""
    cols = [("Réf.", 10, None), ("Article", 32, None)]
    if avec_categorie:
        cols.append(("Catégorie", 20, None))
    cols += [("Unité", 10, None), ("Stock", 10, "#,##0"), ("Seuil", 9, "#,##0"), ("Statut", 11, None)]
    if avec_prix:
        cols += [("Prix unitaire (FCFA)", 15, "#,##0"), ("Valeur (FCFA)", 16, "#,##0")]
    L = get_column_letter
    c_stock = 4 + avec_categorie          # colonne « Stock »
    c_prix = c_stock + 3                  # colonne « Prix unitaire »
    statuts = {"ok": "OK", "alerte": "Alerte", "critique": "Critique"}
    ws, r0 = feuille(wb, titre, sous_titre, cols, premiere=premiere)
    r = r0
    for p in produits:
        vals = [p.reference, p.nom] + ([p.get_categorie_display()] if avec_categorie else []) \
            + [p.unite, p.stock, p.seuil_alerte, statuts[p.statut]]
        if avec_prix:
            vals += [p.prix_unitaire, f"={L(c_stock)}{r}*{L(c_prix)}{r}"]
        ecrire_ligne(ws, r, vals, cols, fond="FDECEC" if p.statut == "critique" else ("FDF1E3" if p.statut == "alerte" else None))
        r += 1
    if r > r0:
        tot = ["TOTAL"] + [""] * (c_stock - 2) + [f"=SUM({L(c_stock)}{r0}:{L(c_stock)}{r - 1})", "", ""]
        if avec_prix:
            tot += ["", f"=SUM({L(c_prix + 1)}{r0}:{L(c_prix + 1)}{r - 1})"]
        ecrire_ligne(ws, r, tot, cols, gras=True, fond="E5EEFB")
    fin_feuille(ws, r - 1, len(cols))
    return ws


def excel_stock(produits, avec_prix):
    """Classeur de l'état du stock :
    1. « Résumé » : une ligne par catégorie (nombre d'articles, alertes, stock, valeur), avec lien vers son onglet
    2. un onglet par catégorie (seulement celles qui ont des articles)
    3. « Tout le stock » : la liste complète, comme avant
    """
    from .models import Produit

    wb = Workbook()
    date = f"au {timezone.localtime():%d/%m/%Y à %H:%M}"

    par_cat = {}
    for p in produits:
        par_cat.setdefault(p.categorie, []).append(p)
    ordre = [code for code, _ in Produit.CATEGORIES if code in par_cat] + \
        [code for code in par_cat if code not in dict(Produit.CATEGORIES)]
    libelles = dict(Produit.CATEGORIES)

    # 1. Résumé (rempli après la création des onglets pour connaître leurs noms)
    cols = [("Catégorie", 26, None), ("Articles", 10, "#,##0"), ("En alerte", 10, "#,##0"),
            ("Critiques", 10, "#,##0"), ("Stock total", 12, "#,##0")]
    if avec_prix:
        cols.append(("Valeur (FCFA)", 18, "#,##0"))
    resume, r0 = feuille(wb, "Résumé", f"Stock du magasin {date} — par catégorie", cols, premiere=True)

    # 2. Un onglet par catégorie
    onglets = {}
    for code in ordre:
        libelle = libelles.get(code, code or "Sans catégorie")
        ws = _feuille_stock(wb, libelle, f"{libelle} — stock {date}", par_cat[code], avec_prix, avec_categorie=False)
        onglets[code] = ws.title

    # 3. Tout le stock
    _feuille_stock(wb, "Tout le stock", f"Stock du magasin {date}", produits, avec_prix, avec_categorie=True)

    r = r0
    for code in ordre:
        lst = par_cat[code]
        vals = [libelles.get(code, code or "Sans catégorie"), len(lst),
                sum(1 for p in lst if p.statut == "alerte"), sum(1 for p in lst if p.statut == "critique"),
                sum(p.stock for p in lst)]
        if avec_prix:
            vals.append(sum(p.stock * p.prix_unitaire for p in lst))
        ecrire_ligne(resume, r, vals, cols)
        lien = resume.cell(row=r, column=1)
        lien.hyperlink = Hyperlink(ref=lien.coordinate, location=f"'{onglets[code].replace(chr(39), chr(39) * 2)}'!A1",
                                   tooltip="Ouvrir l'onglet de cette catégorie")
        lien.font = Font(name=POLICE, color=BLEU, underline="single")
        r += 1
    if r > r0:
        tot = ["TOTAL"] + [f"=SUM({get_column_letter(c)}{r0}:{get_column_letter(c)}{r - 1})" for c in range(2, len(cols) + 1)]
        ecrire_ligne(resume, r, tot, cols, gras=True, fond="E5EEFB")

    wb.calculation.fullCalcOnLoad = True
    return wb


# ── Budget de dotation (liste de base × prix) ───────────────────────────────

def excel_budget_dotation(libelle, lignes, colonnes, matrice):
    """lignes : budget par client ; colonnes : clients (ordre des colonnes) ; matrice : un dict par produit
    {produit, cases:[{qte, cout}], pu}. Trois onglets : budget par client, quantités, montants."""
    N = "#,##0"
    wb = Workbook()
    sous = f"Budget de dotation — {libelle} — prix actuels des produits"

    # 1. Budget par site
    cols = [("Client", 30, None), ("Produits dans la liste", 14, N), ("Budget à prévoir (FCFA)", 20, N),
            ("Déjà envoyé (FCFA)", 18, N), ("Reste à envoyer (FCFA)", 20, N)]
    ws, r0 = feuille(wb, "Budget par client", sous, cols, premiere=True)
    r = r0
    for l in lignes:
        ecrire_ligne(ws, r, [l["site"].nom, l["nb"], l["prevu"], l["envoye"], f"=MAX(C{r}-D{r},0)"], cols)
        r += 1
    if r > r0:
        ecrire_ligne(ws, r, ["TOTAL", "", f"=SUM(C{r0}:C{r - 1})", f"=SUM(D{r0}:D{r - 1})", f"=SUM(E{r0}:E{r - 1})"],
                     cols, gras=True, fond="E5EEFB")
    fin_feuille(ws, r - 1, len(cols))

    # 2. Quantités : un produit par ligne, un site par colonne
    n = len(colonnes)
    premiere_col, col_tot = 3, 3 + n
    col_pu, col_cout = col_tot + 1, col_tot + 2
    L = get_column_letter
    nom_qte = "Quantités par client"
    cols = ([("Produit", 32, None), ("Unité", 10, None)] + [(s.nom, 14, N) for s in colonnes]
            + [("Total tous clients", 14, N), ("Prix unitaire (FCFA)", 16, N), ("Coût total (FCFA)", 18, N)])
    ws, r0 = feuille(wb, nom_qte, sous, cols)
    r = r0
    for m in matrice:
        somme = f"=SUM({L(premiere_col)}{r}:{L(col_tot - 1)}{r})" if n else 0
        ecrire_ligne(ws, r, [m["produit"].nom, m["produit"].unite] + [c["qte"] or None for c in m["cases"]]
                     + [somme, m["pu"], f"={L(col_tot)}{r}*{L(col_pu)}{r}"], cols)
        r += 1
    if r > r0:
        fin = r - 1
        tot = ["TOTAL (quantités)", ""] + [f"=SUM({L(c)}{r0}:{L(c)}{fin})" for c in range(premiere_col, col_tot + 1)] \
            + ["", f"=SUM({L(col_cout)}{r0}:{L(col_cout)}{fin})"]
        ecrire_ligne(ws, r, tot, cols, gras=True, fond="E5EEFB")
        budget = ["Budget du client (FCFA)", ""] \
            + [f"=SUMPRODUCT({L(c)}{r0}:{L(c)}{fin},${L(col_pu)}{r0}:${L(col_pu)}{fin})" for c in range(premiere_col, col_tot)] \
            + [f"=SUM({L(premiere_col)}{r + 1}:{L(col_tot - 1)}{r + 1})" if n else 0, "", ""]
        ecrire_ligne(ws, r + 1, budget, cols, gras=True, fond="E5EEFB")
    fin_feuille(ws, r - 1, len(cols))
    ws.freeze_panes = "C5"

    # 3. Montants : quantité × prix, pour chaque produit et chaque site
    cols = [("Produit", 32, None), ("Unité", 10, None)] + [(s.nom, 14, N) for s in colonnes] + [("Total (FCFA)", 18, N)]
    ws, r0 = feuille(wb, "Montants par client", sous + " (FCFA)", cols)
    r = r0
    for m in matrice:
        vals = [m["produit"].nom, m["produit"].unite]
        for c in range(premiere_col, col_tot):
            vals.append(f"='{nom_qte}'!{L(c)}{r}*'{nom_qte}'!${L(col_pu)}{r}")
        vals.append(f"=SUM({L(premiere_col)}{r}:{L(col_tot - 1)}{r})" if n else 0)
        ecrire_ligne(ws, r, vals, cols)
        r += 1
    if r > r0:
        tot = ["TOTAL (FCFA)", ""] + [f"=SUM({L(c)}{r0}:{L(c)}{r - 1})" for c in range(premiere_col, col_tot + 1)]
        ecrire_ligne(ws, r, tot, cols, gras=True, fond="E5EEFB")
    fin_feuille(ws, r - 1, len(cols))
    ws.freeze_panes = "C5"

    wb.calculation.fullCalcOnLoad = True
    return wb