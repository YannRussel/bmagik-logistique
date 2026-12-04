"""
Charge le stock de départ de B.Magik et les sorties de décembre 2026 vers Ets Raïna Elota.

    python manage.py charger_donnees_bmagik            # refuse si la base contient déjà des produits
    python manage.py charger_donnees_bmagik --si-vide  # ne fait rien (sans erreur) si déjà chargé — pour build.sh

Sources (dossier logistique/donnees/) :
  - Inventaire_produits_et_materiel.xlsx : inventaire compté AVANT les sorties de décembre.
  - Sorties_stock_decembre_2026.xlsx     : registre des sorties de décembre (dotation + 1er et 2 décembre).

Ce que fait la commande, en une seule transaction (tout ou rien) :
  1. Crée chaque produit de l'inventaire (référence PR-/MAT-/CON-/EQ-/EMB-, prix 0 en attendant les vrais prix)
     et enregistre son stock compté comme « Inventaire initial » au 30/11/2026.
  2. Crée le client « Ets Raïna Elota ».
  3. Les articles sortis mais absents de l'inventaire (ou comptés dans une autre unité) sont créés à part,
     avec une régularisation égale à la quantité sortie : leur stock retombe à 0 après la sortie.
  4. Enregistre 4 bons de sortie (dotation de décembre, prestation du 01/12, ENEX du 01/12, sorties du 02/12).
     Tout a été livré à Ets Raïna Elota : chaque bon est marqué « Reçu » en entier, à sa date de sortie
     (sans email), et les quantités entrent dans le stock du client.
"""
import re
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook

from logistique import notifications as notif
from logistique.models import MouvementStock, Produit, Site, Sortie
from logistique.services import confirmer_reception, creer_sortie

DOSSIER = Path(__file__).resolve().parents[2] / "donnees"
INVENTAIRE = DOSSIER / "Inventaire_produits_et_materiel.xlsx"
SORTIES = DOSSIER / "Sorties_stock_decembre_2026.xlsx"

CLIENT = "Ets Raïna Elota"
DATE_INVENTAIRE = datetime(2026, 11, 30, 18, 0)

ONGLETS = OrderedDict([
    ("Produits", Produit.ENTRETIEN),
    ("Matériel nettoyage", Produit.MATERIEL),
    ("Consommables et EPI", Produit.CONSOMMABLE),
    ("Équipements et mobilier", Produit.EQUIPEMENT),
    ("Emballages", Produit.EMBALLAGE),
])
SEUILS = {Produit.ENTRETIEN: 10, Produit.CONSOMMABLE: 10}  # 0 pour le matériel, les équipements, les emballages

UNITES = {
    "unité (non précisée)": "unité", "pot (?)": "pot", "bidon": "bidon", "flacon": "flacon", "carton": "carton",
    "paire": "paire", "pièce": "pièce", "rouleau": "rouleau", "sac": "sac", "ballot": "ballot",
}

# Article du registre des sorties → référence de l'inventaire, ou nouveau produit (nom, catégorie, unité).
# Les « nouveaux » ne figurent pas dans l'inventaire, ou y sont comptés dans une autre unité.
N = "nouveau"
CORRESPONDANCES = {
    ("Papier toilette", None): (N, "Papier toilette", Produit.CONSOMMABLE, "ballot"),
    ("Sacs poubelle", "100 L"): (N, "Sac poubelle 100 L (rouleau)", Produit.CONSOMMABLE, "rouleau"),
    ("Sacs poubelle", "30 L"): (N, "Sac poubelle 30 L (rouleau)", Produit.CONSOMMABLE, "rouleau"),
    ("Sacs poubelle", "50 L"): (N, "Sac poubelle 50 L (rouleau)", Produit.CONSOMMABLE, "rouleau"),
    ("Cache-nez", None): (N, "Cache-nez", Produit.CONSOMMABLE, "paquet"),
    ("Gants", None): "CON-012",
    ("Disque vert", None): "CON-008",
    ("Cube urinoir", None): "PR-043",
    ("DNO Fraise", "5 L"): "PR-017",
    ("DNO Fruitée", "5 L"): "PR-018",
    ("DNO Lavande", "5 L"): "PR-019",
    ("DNO Mangue", "5 L"): "PR-020",
    ("Libala Fraise", "5 L"): (N, "Libala Fraise 5 L", Produit.ENTRETIEN, "bidon"),
    ("Libala Mangue", "5 L"): (N, "Libala Mangue 5 L", Produit.ENTRETIEN, "bidon"),
    ("Libala Été indien", "5 L"): (N, "Libala Été indien 5 L", Produit.ENTRETIEN, "bidon"),
    ("Liquide vaisselle", "5 L"): "PR-002",
    ("Magic poudre", "1 kg"): "PR-027",
    ("Magic’Cuv", "Pot"): "PR-026",
    ("Nettoyant vitre", "5 L"): "PR-004",
    ("PA Citron vert", None): "PR-035",
    ("PA Florale", None): "PR-036",
    ("PA Mangue", None): "PR-037",
    ("PA Pamplemousse", None): "PR-038",
    ("Poudre linge", None): (N, "Poudre linge", Produit.ENTRETIEN, "unité"),
    ("SP Citron vert", None): "PR-047",
    ("SP Été indien", None): "PR-048",
    ("SP Fraise", None): "PR-049",
    ("SP Mangue", None): "PR-050",
    ("SP Menthe fraîche", None): "PR-051",
    ("Savon liquide", "5 L"): (N, "Savon liquide 5 L", Produit.ENTRETIEN, "bidon"),
    ("Shampoing MOC", None): "PR-034",
    ("Raclette", None): "MAT-051",
    ("Lame", None): (N, "Lame (à l'unité)", Produit.CONSOMMABLE, "unité"),
    ("Papier verre", None): (N, "Papier de verre (au mètre)", Produit.CONSOMMABLE, "mètre"),
}


def _txt(v):
    return "" if v is None else str(v).strip()


def nom_produit(designation, fmt, etat):
    nom = designation
    if fmt and fmt.lower() not in designation.lower():
        nom += f" {fmt}"
    if etat and etat != "Non précisé":
        nom += f" ({etat.lower()})"
    return " ".join(nom.split())[:150]


def lire_inventaire():
    wb = load_workbook(INVENTAIRE, data_only=True, read_only=True)
    lignes = []
    for onglet, cat in ONGLETS.items():
        for r in wb[onglet].iter_rows(values_only=True):
            r = list(r) + [None] * 10
            ref = _txt(r[0])
            if not re.fullmatch(r"(PR|MAT|CON|EQ|EMB)-\d{3}", ref):
                continue  # titres, en-têtes, lignes vides
            lignes.append({
                "ref": ref, "categorie": cat, "nom": nom_produit(_txt(r[2]), _txt(r[3]), _txt(r[6])),
                "quantite": int(r[4]) if r[4] is not None else 0,
                "unite": UNITES.get(_txt(r[5]).lower(), _txt(r[5]).lower() or "unité"),
            })
    wb.close()
    return lignes


def lire_sorties():
    wb = load_workbook(SORTIES, data_only=True, read_only=True)
    lignes = []
    for r in wb["Sorties"].iter_rows(values_only=True):
        r = list(r) + [None] * 10
        if not _txt(r[3]) or not isinstance(r[5], (int, float)):
            continue  # titres, en-têtes, lignes vides
        q = float(r[5])
        if not q.is_integer():
            raise CommandError(f"Quantité non entière pour {r[3]} : {q}")
        lignes.append({
            "date": r[0], "destination": _txt(r[1]), "article": _txt(r[3]), "format": _txt(r[4]) or None,
            "quantite": int(q), "statut": _txt(r[7]),
        })
    wb.close()
    return lignes


def bon_de(ligne):
    """Regroupe les lignes du registre en bons de sortie."""
    d = ligne["date"]
    if d is None:
        return ("dotation", datetime(2026, 12, 1, 8, 0), "Dotation mensuelle de décembre 2026 "
                                                         "(date non indiquée dans le cahier).")
    if ligne["destination"] == "ENEX":
        return ("enex", d.replace(hour=10), "ENEX — date présumée mardi 01/12 (cahier : « mardi /11/2026 »).")
    if ligne["destination"] == "Prestation":
        return ("prestation", d.replace(hour=9), "Prestation — date présumée mardi 01/12 (cahier : « mardi /11/2026 »).")
    return (f"jour-{d:%d}", d.replace(hour=9), f"Sorties du {d:%d/%m/%Y}.")


class Command(BaseCommand):
    help = "Charge l'inventaire de départ B.Magik et les sorties de décembre 2026 vers Ets Raïna Elota."

    def add_arguments(self, parser):
        parser.add_argument("--si-vide", action="store_true",
                            help="Ne rien faire (sans erreur) si la base contient déjà des produits ou des sorties.")

    def handle(self, *args, si_vide=False, **opts):
        if Produit.objects.exists() or Sortie.objects.exists():
            if si_vide:
                self.stdout.write("Données B.Magik : base déjà remplie, rien à charger.")
                return
            raise CommandError("La base contient déjà des produits ou des sorties : rien n'a été chargé.")

        notifier_avant = notif.notifier
        notif.notifier = lambda *a, **k: None  # pas d'alertes sur les téléphones pendant le chargement
        try:
            with transaction.atomic():
                bilan = self.charger()
        finally:
            notif.notifier = notifier_avant

        self.stdout.write(self.style.SUCCESS(
            f"Chargé : {bilan['produits']} produits de l'inventaire, {bilan['nouveaux']} articles ajoutés "
            f"depuis les sorties, client « {CLIENT} », {bilan['bons']} bons de sortie ({', '.join(bilan['numeros'])})."))

    def charger(self):
        tz = timezone.get_current_timezone()
        date_inv = timezone.make_aware(DATE_INVENTAIRE, tz)

        # 1. Inventaire
        produits = {}
        for l in lire_inventaire():
            p = Produit.objects.create(reference=l["ref"], nom=l["nom"], categorie=l["categorie"], unite=l["unite"],
                                       prix_unitaire=0, seuil_alerte=SEUILS.get(l["categorie"], 0),
                                       est_vendable=l["categorie"] not in (Produit.EQUIPEMENT, Produit.EMBALLAGE))
            if l["quantite"]:
                p.stock = l["quantite"]
                p.save(update_fields=["stock"])
                MouvementStock.objects.create(produit=p, type=MouvementStock.AJUSTEMENT, quantite=l["quantite"],
                                              stock_apres=p.stock, date=date_inv,
                                              note="Inventaire initial (cahier du magasin)")
            produits[l["ref"]] = p
        nb_inventaire = len(produits)

        # 2. Client
        client = Site.objects.create(nom=CLIENT, type_site="entreprise", zone="Brazzaville")

        # 3. Sorties : correspondance avec l'inventaire, regroupement par bon
        bons = OrderedDict()
        a_regulariser = OrderedDict()
        for l in lire_sorties():
            cible = CORRESPONDANCES.get((l["article"], l["format"]))
            if cible is None:
                raise CommandError(f"Article du registre sans correspondance : {l['article']} ({l['format']})")
            if isinstance(cible, tuple):
                _, nom, cat, unite = cible
                if nom not in produits:
                    produits[nom] = Produit.objects.create(nom=nom, categorie=cat, unite=unite, prix_unitaire=0,
                                                           seuil_alerte=SEUILS.get(cat, 0))
                p = produits[nom]
                a_regulariser[p.pk] = a_regulariser.get(p.pk, 0) + l["quantite"]
            else:
                p = produits[cible]
            cle, date, note = bon_de(l)
            bon = bons.setdefault(cle, {"date": timezone.make_aware(date, tz), "note": note, "lignes": [],
                                        "a_confirmer": []})
            bon["lignes"].append((p.pk, l["quantite"]))
            if l["statut"] != "Confirmée":
                bon["a_confirmer"].append(f"{l['article']}{' ' + l['format'] if l['format'] else ''} × {l['quantite']}")

        for pid, q in a_regulariser.items():
            p = Produit.objects.get(pk=pid)
            p.stock += q
            p.save(update_fields=["stock"])
            MouvementStock.objects.create(produit=p, type=MouvementStock.AJUSTEMENT, quantite=q, stock_apres=p.stock,
                                          date=date_inv, note="Régularisation : sorti en décembre mais absent de "
                                                              "l'inventaire (ou compté dans une autre unité)")

        numeros = []
        for bon in sorted(bons.values(), key=lambda b: b["date"]):
            note = bon["note"]
            if bon["a_confirmer"]:
                note += " Lignes à confirmer (lecture du cahier) : " + ", ".join(bon["a_confirmer"]) + "."
            s = creer_sortie(client, bon["lignes"], None, note=note, date=bon["date"],
                             mois=bon["date"].date().replace(day=1))
            confirmer_reception(s, None, {l.pk: l.quantite_envoyee for l in s.lignes.all()},
                                commentaire=f"Livré à {CLIENT} (registre des sorties de décembre 2026).",
                                date=bon["date"], envoyer_email=False)
            numeros.append(s.numero)

        return {"produits": nb_inventaire, "nouveaux": len(a_regulariser), "bons": len(numeros), "numeros": numeros}
