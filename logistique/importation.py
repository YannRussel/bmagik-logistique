"""
Import des produits depuis un fichier Excel rempli par les magasiniers.

- generer_modele() : fabrique le fichier Excel vide (avec liste déroulante et mode d'emploi).
- importer_produits(fichier, user) : lit le fichier, vérifie TOUTES les lignes, et n'enregistre
  rien s'il y a la moindre erreur (on corrige le fichier puis on réimporte).

Un produit déjà présent (même référence, ou à défaut même nom) est mis à jour au lieu d'être recréé.
"""
import io
import re
import unicodedata

from django.db import transaction
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation

from .models import LigneSortie, Produit
from .services import ajuster_stock, entree_stock

FEUILLE = "Produits"
COLONNES = [
    # (en-tête, largeur, obligatoire, aide)
    ("Référence", 13, False, "Facultatif. Laisser vide pour une référence automatique (REL-001…). "
                             "Si la référence existe déjà, le produit est mis à jour."),
    ("Article", 34, True, "Nom du produit, tel qu'il apparaîtra dans l'application."),
    ("Catégorie", 22, True, "Choisir dans la liste : Produit d'entretien, Consommable, Matériel, Équipement / mobilier ou Emballage."),
    ("Unité", 13, True, "Ex. : flacon, bidon, pièce, paire, rouleau, paquet."),
    ("Prix unitaire (FCFA)", 19, True, "Prix d'achat (coût) d'une unité, en FCFA, sans espace ni décimale. 0 si inconnu."),
    ("Stock actuel au magasin", 22, False, "Quantité comptée aujourd'hui au dépôt. Vide = 0 pour un nouveau produit."),
    ("Seuil au magasin", 17, False, "Alerte quand le stock du dépôt descend à ce niveau. Vide = 10."),
    ("Prix de vente (FCFA)", 18, False, "Prix affiché à la caisse et sur les factures. Vide = on ne change pas le prix de vente."),
]
LIGNES_MAX = 1000
EXEMPLE = ["EXEMPLE", "Javel 5 L", "Produit d'entretien", "bidon", 4000, 40, 15, 5500]

BLEU = "0F3A6E"
POLICE = "Arial"


# ── Fabrication du modèle ───────────────────────────────────────────────────

def generer_modele():
    wb = Workbook()
    ws = wb.active
    ws.title = FEUILLE

    entete_font = Font(name=POLICE, bold=True, color="FFFFFF", size=11)
    entete_fill = PatternFill("solid", fgColor=BLEU)
    oblig_fill = PatternFill("solid", fgColor="1A56A6")
    fin = Side(style="thin", color="C9D4E5")
    bordure = Border(left=fin, right=fin, top=fin, bottom=fin)
    saisie_fill = PatternFill("solid", fgColor="FFFDE7")  # jaune pâle = cellules à remplir

    for i, (titre, largeur, obligatoire, aide) in enumerate(COLONNES, start=1):
        c = ws.cell(row=1, column=i, value=titre + (" *" if obligatoire else ""))
        c.font = entete_font
        c.fill = oblig_fill if obligatoire else entete_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = bordure
        c.comment = Comment(aide, "Bmagik")
        ws.column_dimensions[c.column_letter].width = largeur
    ws.row_dimensions[1].height = 34

    # Ligne d'exemple (ignorée à l'import grâce au mot EXEMPLE)
    gris = Font(name=POLICE, italic=True, color="8A94A6")
    for i, v in enumerate(EXEMPLE, start=1):
        c = ws.cell(row=2, column=i, value=v)
        c.font = gris
        c.border = bordure
        if i >= 5:
            c.number_format = "#,##0"
    ws.cell(row=2, column=1).comment = Comment(
        "Ligne d'exemple : elle est ignorée à l'import. Commencez à remplir à la ligne 3.", "Bmagik")

    # Zone de saisie
    normal = Font(name=POLICE, size=11)
    for r in range(3, LIGNES_MAX + 2):
        for i in range(1, len(COLONNES) + 1):
            c = ws.cell(row=r, column=i)
            c.font = normal
            c.border = bordure
            c.fill = saisie_fill
            if i >= 5:
                c.number_format = "#,##0"

    # Listes et contrôles de saisie
    categories = ",".join(nom for _, nom in Produit.CATEGORIES)
    dv_cat = DataValidation(type="list", formula1=f'"{categories}"', allow_blank=True,
                            showErrorMessage=True, errorTitle="Catégorie",
                            error="Choisissez une catégorie dans la liste.")
    dv_cat.add(f"C2:C{LIGNES_MAX + 1}")
    dv_num = DataValidation(type="whole", operator="greaterThanOrEqual", formula1="0", allow_blank=True,
                            showErrorMessage=True, errorTitle="Nombre",
                            error="Entrez un nombre entier positif (sans espace ni lettre).")
    dv_num.add(f"E2:G{LIGNES_MAX + 1}")
    ws.add_data_validation(dv_cat)
    ws.add_data_validation(dv_num)

    ws.freeze_panes = "A2"
    ws.sheet_view.zoomScale = 110

    # Impression : paysage, toutes les colonnes sur une page, en-tête répété
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "1:1"
    ws.print_area = "A1:G41"
    ws.print_options.horizontalCentered = True
    for r in range(3, LIGNES_MAX + 2):
        ws.row_dimensions[r].height = 20

    # Mode d'emploi
    aide = wb.create_sheet("Mode d'emploi")
    aide.column_dimensions["A"].width = 26
    aide.column_dimensions["B"].width = 90
    titre = aide.cell(row=1, column=1, value="Bmagik — import des produits")
    titre.font = Font(name=POLICE, bold=True, size=14, color=BLEU)
    lignes = [
        ("Où remplir", "Onglet « Produits », à partir de la ligne 3 (cellules jaunes). Une ligne = un produit."),
        ("Ligne 2", "C'est un exemple. Elle est ignorée à l'import : ne la modifiez pas."),
        ("Colonnes *", "Les colonnes en bleu vif avec une étoile sont obligatoires."),
        ("Catégorie", "Choisir dans la liste déroulante : Produit d'entretien, Consommable, Matériel, Équipement / mobilier ou Emballage."),
        ("Nombres", "Prix, stock et seuil : nombres entiers, sans espace, sans « FCFA »."),
        ("Produit déjà existant", "S'il a la même référence (ou le même nom), il est mis à jour : prix, unité, "
                                  "seuil, et le stock est remplacé par la quantité indiquée."),
        ("Erreurs", "Si une seule ligne est fausse, rien n'est importé : l'application indique les lignes à "
                    "corriger, vous corrigez le fichier et vous réimportez."),
        ("Importer", "Dans l'application : Stocks → Importer Excel."),
    ]
    for r, (a, b) in enumerate(lignes, start=3):
        ca = aide.cell(row=r, column=1, value=a)
        ca.font = Font(name=POLICE, bold=True)
        ca.alignment = Alignment(vertical="top")
        cb = aide.cell(row=r, column=2, value=b)
        cb.font = Font(name=POLICE)
        cb.alignment = Alignment(wrap_text=True, vertical="top")
        aide.row_dimensions[r].height = 32

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── Lecture du fichier rempli ───────────────────────────────────────────────

def _sans_accents(texte):
    t = unicodedata.normalize("NFKD", str(texte)).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", t).strip().lower().replace("’", "'")


CATEGORIES = {}
for code, nom in Produit.CATEGORIES:
    CATEGORIES[_sans_accents(nom)] = code
    CATEGORIES[_sans_accents(code)] = code
CATEGORIES.update({"produit entretien": Produit.ENTRETIEN, "produits d'entretien": Produit.ENTRETIEN,
                   "consommables": Produit.CONSOMMABLE})


def _texte(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _entier(v, nom, erreurs, ligne, defaut=None):
    """Accepte 2500, 2500.0, « 2 500 », « 2500 FCFA »."""
    if v is None or _texte(v) == "":
        return defaut
    if isinstance(v, (int, float)):
        if float(v) < 0 or not float(v).is_integer():
            erreurs.append(f"Ligne {ligne} : « {nom} » doit être un nombre entier positif.")
            return defaut
        return int(v)
    brut = re.sub(r"(?i)fcfa|f\b|\s| | ", "", str(v))
    if not brut.isdigit():
        erreurs.append(f"Ligne {ligne} : « {nom} » n'est pas un nombre ({v}).")
        return defaut
    return int(brut)


class ErreurImport(Exception):
    def __init__(self, erreurs):
        super().__init__("\n".join(erreurs))
        self.erreurs = erreurs


def lire_fichier(fichier):
    """Retourne la liste des lignes valides, ou lève ErreurImport avec toutes les erreurs."""
    try:
        wb = load_workbook(fichier, data_only=True, read_only=True)
    except Exception:
        raise ErreurImport(["Ce fichier n'est pas un fichier Excel valide (.xlsx). "
                            "Utilisez le modèle téléchargé depuis l'application."])
    ws = wb[FEUILLE] if FEUILLE in wb.sheetnames else wb.worksheets[0]

    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        raise ErreurImport(["Le fichier est vide."])
    entete = [_sans_accents(_texte(c)).rstrip(" *") for c in rows[0][:len(COLONNES)]]
    attendu = [_sans_accents(c[0]) for c in COLONNES]
    if entete[:2] != attendu[:2]:
        raise ErreurImport(["Les colonnes ne correspondent pas au modèle. "
                            "Téléchargez le modèle depuis l'application et recopiez-y vos produits."])

    erreurs, lignes, vus_ref, vus_nom = [], [], {}, {}
    for n, row in enumerate(rows[1:], start=2):
        row = list(row) + [None] * (len(COLONNES) - len(row))
        ref, nom, cat, unite = (_texte(v) for v in row[:4])
        if ref.upper() == "EXEMPLE":
            continue
        if not any(_texte(v) for v in row[:len(COLONNES)]):
            continue  # ligne vide

        nb_err = len(erreurs)
        if not nom:
            erreurs.append(f"Ligne {n} : le nom de l'article est obligatoire.")
        code_cat = CATEGORIES.get(_sans_accents(cat)) if cat else None
        if not cat:
            erreurs.append(f"Ligne {n} : la catégorie est obligatoire.")
        elif not code_cat:
            erreurs.append(f"Ligne {n} : catégorie « {cat} » inconnue (Produit d'entretien, Consommable, Matériel, Équipement / mobilier ou Emballage).")
        if not unite:
            erreurs.append(f"Ligne {n} : l'unité est obligatoire (flacon, pièce…).")
        prix = _entier(row[4], "Prix unitaire", erreurs, n)
        if prix is None and _texte(row[4]) == "":
            erreurs.append(f"Ligne {n} : le prix unitaire est obligatoire.")
        stock = _entier(row[5], "Stock actuel", erreurs, n)
        seuil = _entier(row[6], "Seuil au magasin", erreurs, n, 10)
        prix_vente = _entier(row[7], "Prix de vente", erreurs, n)

        if ref:
            if ref.upper() in vus_ref:
                erreurs.append(f"Ligne {n} : la référence {ref} est déjà utilisée ligne {vus_ref[ref.upper()]}.")
            vus_ref[ref.upper()] = n
        if nom:
            cle = _sans_accents(nom)
            if cle in vus_nom:
                erreurs.append(f"Ligne {n} : « {nom} » apparaît deux fois (déjà ligne {vus_nom[cle]}).")
            vus_nom[cle] = n

        if len(erreurs) == nb_err:
            lignes.append({"ligne": n, "reference": ref, "nom": nom[:150], "categorie": code_cat,
                           "unite": unite[:30], "prix": prix, "stock": stock, "seuil": seuil,
                           "prix_vente": prix_vente})
    wb.close()

    if erreurs:
        raise ErreurImport(erreurs)
    if not lignes:
        raise ErreurImport(["Aucun produit trouvé : remplissez le tableau à partir de la ligne 3."])
    return lignes


@transaction.atomic
def importer_produits(fichier, user):
    """Retourne {'crees': [...], 'maj': [...]}. Tout ou rien."""
    lignes = lire_fichier(fichier)
    crees, maj = [], []
    for l in lignes:
        p = None
        if l["reference"]:
            p = Produit.objects.filter(reference__iexact=l["reference"]).first()
        if p is None:
            p = Produit.objects.filter(nom__iexact=l["nom"]).first()

        nouveau = p is None
        if nouveau:
            p = Produit(reference=l["reference"] or "")
        p.nom = l["nom"]
        p.categorie = l["categorie"]
        p.unite = l["unite"]
        p.prix_unitaire = l["prix"]
        p.seuil_alerte = l["seuil"]
        if l.get("prix_vente") is not None:
            p.prix_vente = l["prix_vente"]
        p.actif = True
        p.save()
        if p.prix_unitaire:
            # Livraisons faites quand le prix n'était pas encore connu (0) : elles prennent ce prix,
            # sinon le coût par client resterait à 0 pour elles.
            LigneSortie.objects.filter(produit=p, prix_unitaire=0).update(prix_unitaire=p.prix_unitaire)

        if nouveau:
            if l["stock"]:
                entree_stock(p, l["stock"], user, "Import Excel — stock initial")
            crees.append(p)
        else:
            if l["stock"] is not None and l["stock"] != p.stock:
                ajuster_stock(p, l["stock"], user, "Import Excel — stock compté")
            maj.append(p)
    return {"crees": crees, "maj": maj}


# ═══ Liste de base des sites (dotations mensuelles) ═════════════════════════

FEUILLE_DOT = "Liste de base"
COLONNES_DOT = [
    ("Client", 30, True, "Nom du client, choisi dans la liste."),
    ("Produit", 38, True, "Choisir dans la liste (référence — nom)."),
    ("Quantité par mois", 18, True, "Quantité livrée normalement chaque mois. 0 = retirer le produit de la liste."),
]


def generer_modele_dotations():
    """Fichier Excel pré-rempli avec les listes de base actuelles de tous les clients."""
    from .models import DotationSite, Site

    wb = Workbook()
    ws = wb.active
    ws.title = FEUILLE_DOT
    fin = Side(style="thin", color="C9D4E5")
    bordure = Border(left=fin, right=fin, top=fin, bottom=fin)
    saisie = PatternFill("solid", fgColor="FFFDE7")
    for i, (titre, largeur, _, aide) in enumerate(COLONNES_DOT, start=1):
        c = ws.cell(row=1, column=i, value=titre + " *")
        c.font = Font(name=POLICE, bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1A56A6")
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = bordure
        c.comment = Comment(aide, "Bmagik")
        ws.column_dimensions[c.column_letter].width = largeur
    ws.row_dimensions[1].height = 26

    gris = Font(name=POLICE, italic=True, color="8A94A6")
    for i, v in enumerate(["EXEMPLE", "REL-004 — Javel 5 L", 6], start=1):
        c = ws.cell(row=2, column=i, value=v)
        c.font = gris
        c.border = bordure
    ws.cell(row=2, column=1).comment = Comment("Ligne d'exemple, ignorée à l'import.", "Bmagik")

    # Listes déroulantes (onglet caché)
    listes = wb.create_sheet("Listes")
    sites = list(Site.objects.filter(actif=True).order_by("nom").values_list("nom", flat=True))
    produits = [f"{p.reference} — {p.nom}" for p in Produit.objects.filter(actif=True).order_by("nom")]
    for r, nom in enumerate(sites, start=1):
        listes.cell(row=r, column=1, value=nom)
    for r, nom in enumerate(produits, start=1):
        listes.cell(row=r, column=2, value=nom)
    listes.sheet_state = "hidden"

    # Pré-remplissage avec les listes de base existantes
    r = 3
    for d in DotationSite.objects.select_related("site", "produit").order_by("site__nom", "produit__nom"):
        for i, v in enumerate([d.site.nom, f"{d.produit.reference} — {d.produit.nom}", d.quantite], start=1):
            ws.cell(row=r, column=i, value=v)
        r += 1
    derniere = max(r + 300, 500)
    for rr in range(3, derniere):
        for i in range(1, 4):
            c = ws.cell(row=rr, column=i)
            c.font = Font(name=POLICE)
            c.border = bordure
            c.fill = saisie
        ws.cell(row=rr, column=3).number_format = "#,##0"

    if sites:
        dv = DataValidation(type="list", formula1=f"=Listes!$A$1:$A${len(sites)}", allow_blank=True,
                            showErrorMessage=True, error="Choisissez un client dans la liste.")
        dv.add(f"A3:A{derniere}")
        ws.add_data_validation(dv)
    if produits:
        dv = DataValidation(type="list", formula1=f"=Listes!$B$1:$B${len(produits)}", allow_blank=True,
                            showErrorMessage=True, error="Choisissez un produit dans la liste.")
        dv.add(f"B3:B{derniere}")
        ws.add_data_validation(dv)
    dvn = DataValidation(type="whole", operator="greaterThanOrEqual", formula1="0", allow_blank=True,
                         showErrorMessage=True, error="Nombre entier positif.")
    dvn.add(f"C3:C{derniere}")
    ws.add_data_validation(dvn)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:C{max(r - 1, 2)}"

    aide = wb.create_sheet("Mode d'emploi", 1)
    aide.column_dimensions["A"].width = 24
    aide.column_dimensions["B"].width = 90
    aide.cell(row=1, column=1, value="Bmagik — liste de base des clients").font = Font(name=POLICE, bold=True, size=14, color=BLEU)
    for rr, (a, b) in enumerate([
        ("À quoi ça sert", "Pour chaque client : les produits et quantités livrés normalement chaque mois. "
                           "Ils pré-remplissent la demande d'approvisionnement du mois."),
        ("Remplir", "Onglet « Liste de base » : une ligne = un produit pour un client. Le fichier contient déjà "
                    "les listes actuelles : modifiez, ajoutez ou supprimez des lignes."),
        ("Remplacement", "Pour chaque client présent dans le fichier, sa liste de base est REMPLACÉE par celle du "
                         "fichier. Les clients absents du fichier ne changent pas."),
        ("Retirer un produit", "Supprimez sa ligne, ou mettez 0."),
        ("Importer", "Dans l'application : Clients → un client → « importer depuis Excel »."),
    ], start=3):
        aide.cell(row=rr, column=1, value=a).font = Font(name=POLICE, bold=True)
        c = aide.cell(row=rr, column=2, value=b)
        c.font = Font(name=POLICE)
        c.alignment = Alignment(wrap_text=True, vertical="top")
        aide.row_dimensions[rr].height = 32

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _trouver_produit(texte):
    t = _texte(texte)
    if not t:
        return None
    ref = re.split(r"\s+[—–-]\s+", t, maxsplit=1)[0].strip()
    p = Produit.objects.filter(reference__iexact=ref).first()
    if p:
        return p
    nom = re.split(r"\s+[—–-]\s+", t, maxsplit=1)[-1].strip()
    return Produit.objects.filter(nom__iexact=nom).first() or Produit.objects.filter(nom__iexact=t).first()


@transaction.atomic
def importer_dotations(fichier):
    """Remplace la liste de base de chaque client présent dans le fichier. Tout ou rien."""
    from .models import DotationSite, Site

    try:
        wb = load_workbook(fichier, data_only=True, read_only=True)
    except Exception:
        raise ErreurImport(["Ce fichier n'est pas un fichier Excel valide (.xlsx)."])
    ws = wb[FEUILLE_DOT] if FEUILLE_DOT in wb.sheetnames else wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    if not rows or _sans_accents(_texte(rows[0][0])).rstrip(" *") not in ("site", "client"):
        raise ErreurImport(["Les colonnes ne correspondent pas au modèle de liste de base. "
                            "Téléchargez-le depuis l'application."])

    sites = {_sans_accents(s.nom): s for s in Site.objects.all()}
    erreurs, par_site, vus = [], {}, {}
    for n, row in enumerate(rows[1:], start=2):
        row = list(row) + [None] * 3
        site_txt, prod_txt, qte = row[0], row[1], row[2]
        if _texte(site_txt).upper() == "EXEMPLE" or not any(_texte(v) for v in row[:3]):
            continue
        site = sites.get(_sans_accents(_texte(site_txt))) if _texte(site_txt) else None
        if not site:
            erreurs.append(f"Ligne {n} : client « {_texte(site_txt)} » inconnu." if _texte(site_txt)
                           else f"Ligne {n} : le client est obligatoire.")
        produit = _trouver_produit(prod_txt)
        if not produit:
            erreurs.append(f"Ligne {n} : produit « {_texte(prod_txt)} » introuvable." if _texte(prod_txt)
                           else f"Ligne {n} : le produit est obligatoire.")
        q = _entier(qte, "Quantité par mois", erreurs, n)
        if q is None and not _texte(qte):
            erreurs.append(f"Ligne {n} : la quantité est obligatoire.")
        if site and produit:
            cle = (site.pk, produit.pk)
            if cle in vus:
                erreurs.append(f"Ligne {n} : {produit.nom} est déjà indiqué pour {site.nom} (ligne {vus[cle]}).")
            vus[cle] = n
            if q is not None:
                par_site.setdefault(site, {})[produit.pk] = q
    wb.close()
    if erreurs:
        raise ErreurImport(erreurs)
    if not par_site:
        raise ErreurImport(["Aucune ligne trouvée dans le fichier."])

    resume = []
    for site, lignes in par_site.items():
        DotationSite.objects.filter(site=site).exclude(produit_id__in=[p for p, q in lignes.items() if q > 0]).delete()
        for pid, q in lignes.items():
            if q > 0:
                DotationSite.objects.update_or_create(site=site, produit_id=pid, defaults={"quantite": q})
        resume.append((site, sum(1 for q in lignes.values() if q > 0)))
    return resume
