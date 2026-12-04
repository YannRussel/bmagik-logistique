"""
Approvisionnements d'un mois : données de la page et fichier Excel.

Toutes les livraisons rattachées au mois sont comptées (un client peut être approvisionné plusieurs
fois dans le mois : chaque livraison apparaît dans l'onglet « Livraisons »).
"""
import io
from collections import defaultdict

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .models import DemandeAppro, DotationSite, LigneDemande, LigneSortie, Site, Sortie

POLICE = "Arial"
BLEU = "0F3A6E"
MOIS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre",
           "octobre", "novembre", "décembre"]


def libelle_mois(m):
    return f"{MOIS_FR[m.month - 1]} {m.year}"


def donnees_mois(mois, sites=None):
    """Retourne (lignes_sites, detail[site_id][produit_id], sorties, demandes)."""
    sites = list(sites if sites is not None else Site.objects.filter(actif=True).select_related("controleur"))
    ids = [s.pk for s in sites]

    sorties = list(Sortie.objects.filter(mois=mois, site_id__in=ids).exclude(statut=Sortie.ANNULEE)
                   .select_related("site", "demande").prefetch_related("lignes__produit").order_by("date_sortie"))
    demandes = list(DemandeAppro.objects.filter(mois=mois, site_id__in=ids).select_related("site", "cree_par")
                    .prefetch_related("lignes__produit").order_by("cree_le"))

    detail = defaultdict(dict)  # site_id -> produit_id -> dict

    def case(site_id, produit):
        d = detail[site_id].get(produit.pk)
        if d is None:
            d = detail[site_id][produit.pk] = {"produit": produit, "base": 0, "demande": 0, "envoye": 0, "en_route": 0,
                                               "recu": 0, "valeur": 0, "prix": produit.prix_unitaire, "cout_base": 0}
        return d

    for dot in DotationSite.objects.filter(site_id__in=ids).select_related("produit"):
        c = case(dot.site_id, dot.produit)
        c["base"] = dot.quantite
        c["cout_base"] = dot.quantite * dot.produit.prix_unitaire  # budget de la liste de base (prix actuel)
    for dmd in demandes:
        if dmd.statut == DemandeAppro.REFUSEE:
            continue
        for l in dmd.lignes.all():
            case(dmd.site_id, l.produit)["demande"] += l.quantite
    for s in sorties:
        for l in s.lignes.all():
            c = case(s.site_id, l.produit)
            c["envoye"] += l.quantite_envoyee
            if s.statut == Sortie.EN_TRANSIT:
                c["en_route"] += l.quantite_envoyee
            c["recu"] += l.quantite_recue or 0
            c["valeur"] += (l.quantite_recue or 0) * l.prix_unitaire
            c["prix"] = l.prix_unitaire

    lignes_sites = []
    for site in sites:
        cases = detail.get(site.pk, {}).values()
        ss = [s for s in sorties if s.site_id == site.pk]
        lignes_sites.append({
            "site": site,
            "nb_demandes": sum(1 for d in demandes if d.site_id == site.pk and d.statut != DemandeAppro.REFUSEE),
            "nb_livraisons": len(ss),
            "nb_attente": sum(1 for s in ss if s.statut == Sortie.EN_TRANSIT),
            "base": sum(c["base"] for c in cases),
            "cout_base": sum(c["cout_base"] for c in cases),
            "demande": sum(c["demande"] for c in cases),
            "envoye": sum(c["envoye"] for c in cases),
            "en_route": sum(c["en_route"] for c in cases),
            "recu": sum(c["recu"] for c in cases),
            "valeur": sum(c["valeur"] for c in cases),
        })
        lignes_sites[-1]["ecart_base"] = lignes_sites[-1]["recu"] - lignes_sites[-1]["base"]
    return lignes_sites, detail, sorties, demandes


# ── Fichier Excel ───────────────────────────────────────────────────────────

def _entete(ws, titres, largeurs):
    fin = Side(style="thin", color="C9D4E5")
    for i, (t, w) in enumerate(zip(titres, largeurs), start=1):
        c = ws.cell(row=3, column=i, value=t)
        c.font = Font(name=POLICE, bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=BLEU)
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = Border(left=fin, right=fin, top=fin, bottom=fin)
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[3].height = 32
    ws.freeze_panes = "A4"


def _titre(ws, texte, sous_titre):
    ws.cell(row=1, column=1, value=texte).font = Font(name=POLICE, bold=True, size=14, color=BLEU)
    ws.cell(row=2, column=1, value=sous_titre).font = Font(name=POLICE, italic=True, color="5B667A")


def _ligne(ws, r, valeurs, formats=None, gras=False, fond=None):
    fin = Side(style="thin", color="E3E8F0")
    for i, v in enumerate(valeurs, start=1):
        c = ws.cell(row=r, column=i, value=v)
        c.font = Font(name=POLICE, bold=gras)
        c.border = Border(bottom=fin)
        if fond:
            c.fill = PatternFill("solid", fgColor=fond)
        if formats and formats.get(i):
            c.number_format = formats[i]


def generer_excel_mois(mois, avec_prix=False, sites=None):
    lignes_sites, detail, sorties, demandes = donnees_mois(mois, sites)
    lib = libelle_mois(mois)
    N = "#,##0"
    wb = Workbook()

    # 1. Récapitulatif par site
    ws = wb.active
    ws.title = "Récapitulatif"
    _titre(ws, f"Bmagik — approvisionnements de {lib}",
           "Toutes les livraisons du mois sont comptées, même s'il y en a eu plusieurs pour un client.")
    titres = ["Client", "Sous-contrôleur", "Demandes", "Livraisons", "Liste de base (articles)", "Demandé",
              "Envoyé", "En route (non confirmé)", "Reçu", "Perdu en route", "Reçu − liste de base"]
    largeurs = [28, 22, 11, 11, 15, 11, 11, 13, 11, 13, 15]
    if avec_prix:
        titres += ["Valeur reçue (FCFA)", "Budget liste de base (FCFA)"]
        largeurs += [18, 20]
    _entete(ws, titres, largeurs)
    r = 4
    for l in lignes_sites:
        ctrl = l["site"].controleur
        vals = [l["site"].nom, (ctrl.get_full_name() or ctrl.username) if ctrl else "—", l["nb_demandes"],
                l["nb_livraisons"], l["base"], l["demande"], l["envoye"], l["en_route"], l["recu"],
                f"=G{r}-H{r}-I{r}", f"=I{r}-E{r}"]
        if avec_prix:
            vals += [l["valeur"], l["cout_base"]]
        _ligne(ws, r, vals, {i: N for i in range(3, len(vals) + 1)})
        r += 1
    if r > 4:
        tot = ["TOTAL", ""] + [f"=SUM({get_column_letter(c)}4:{get_column_letter(c)}{r - 1})" for c in range(3, len(titres) + 1)]
        _ligne(ws, r, tot, {i: N for i in range(3, len(tot) + 1)}, gras=True, fond="E5EEFB")

    # 2. Détail par site et produit
    ws = wb.create_sheet("Par client et produit")
    _titre(ws, f"Détail par client et par produit — {lib}", "Liste de base = ce qu'on livre normalement chaque mois.")
    titres = ["Client", "Produit", "Unité", "Liste de base", "Demandé", "Envoyé", "Reçu", "Reçu − liste de base"]
    largeurs = [26, 30, 11, 13, 11, 11, 11, 15]
    if avec_prix:
        titres += ["Prix unitaire (FCFA)", "Valeur reçue (FCFA)", "Budget liste de base (FCFA)"]
        largeurs += [16, 18, 20]
    _entete(ws, titres, largeurs)
    r = 4
    for l in lignes_sites:
        cases = sorted(detail.get(l["site"].pk, {}).values(), key=lambda c: c["produit"].nom)
        for c in cases:
            vals = [l["site"].nom, c["produit"].nom, c["produit"].unite, c["base"], c["demande"], c["envoye"],
                    c["recu"], f"=G{r}-D{r}"]
            if avec_prix:
                vals += [c["prix"], f"=G{r}*I{r}", c["cout_base"]]
            _ligne(ws, r, vals, {i: N for i in range(4, len(vals) + 1)})
            r += 1
    ws.auto_filter.ref = f"A3:{get_column_letter(len(titres))}{max(r - 1, 3)}"

    # 3. Chaque livraison (plusieurs par mois possibles)
    ws = wb.create_sheet("Livraisons")
    _titre(ws, f"Livraisons rattachées à {lib}", "Une ligne par produit livré.")
    _entete(ws, ["Date de sortie", "N° bon", "Client", "Demande", "Produit", "Envoyé", "Reçu", "Statut", "Date de réception"],
            [16, 15, 26, 15, 30, 10, 10, 20, 17])
    r = 4
    for s in sorties:
        for l in s.lignes.all():
            _ligne(ws, r, [s.date_sortie.replace(tzinfo=None), s.numero, s.site.nom,
                           s.demande.numero if s.demande else "—", l.produit.nom, l.quantite_envoyee,
                           l.quantite_recue if l.quantite_recue is not None else "", s.get_statut_display(),
                           s.date_reception.replace(tzinfo=None) if s.date_reception else ""],
                   {1: "dd/mm/yyyy hh:mm", 6: N, 7: N, 9: "dd/mm/yyyy hh:mm"})
            r += 1
    ws.auto_filter.ref = f"A3:I{max(r - 1, 3)}"

    # 4. Demandes des contrôleurs
    ws = wb.create_sheet("Demandes")
    _titre(ws, f"Demandes d'approvisionnement pour {lib}", "Une ligne par produit demandé.")
    _entete(ws, ["Date", "N° demande", "Client", "Type", "Statut", "Demandé par", "Produit", "Quantité"],
            [16, 15, 26, 24, 12, 22, 30, 10])
    r = 4
    for d in demandes:
        par = (d.cree_par.get_full_name() or d.cree_par.username) if d.cree_par else "—"
        for l in d.lignes.all():
            _ligne(ws, r, [d.cree_le.replace(tzinfo=None), d.numero, d.site.nom, d.get_type_display(),
                           d.get_statut_display(), par, l.produit.nom, l.quantite], {1: "dd/mm/yyyy hh:mm", 8: N})
            r += 1
    ws.auto_filter.ref = f"A3:H{max(r - 1, 3)}"

    for feuille in wb.worksheets:
        feuille.page_setup.orientation = "landscape"
        feuille.page_setup.fitToWidth = 1
        feuille.page_setup.fitToHeight = 0
        feuille.sheet_properties.pageSetUpPr.fitToPage = True
        feuille.print_title_rows = "3:3"
    wb.calculation.fullCalcOnLoad = True

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()