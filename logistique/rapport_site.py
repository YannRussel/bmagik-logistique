"""
Rapport d'un client sur une période (ou un mois d'approvisionnement) : PDF et Excel.

Contient : résumé par produit (liste de base, demandé, reçu, utilisé, stock actuel),
chaque livraison avec ses lignes, les utilisations notées et les demandes.
"""
from openpyxl import Workbook

from . import exports
from .models import DemandeAppro, DotationSite, LigneSortie, Sortie, StockSite, Utilisation


def donnees_site(site, debut=None, fin=None, mois=None):
    """mois (1er du mois) : livraisons et demandes rattachées à ce mois d'approvisionnement.
    Sinon : livraisons sorties entre debut et fin, demandes créées entre debut et fin."""
    sorties = Sortie.objects.filter(site=site).exclude(statut=Sortie.ANNULEE)
    demandes = DemandeAppro.objects.filter(site=site)
    utilisations = Utilisation.objects.filter(site=site)
    if mois:
        sorties = sorties.filter(mois=mois)
        demandes = demandes.filter(mois=mois)
    else:
        if debut:
            sorties = sorties.filter(date_sortie__date__gte=debut)
            demandes = demandes.filter(cree_le__date__gte=debut)
        if fin:
            sorties = sorties.filter(date_sortie__date__lte=fin)
            demandes = demandes.filter(cree_le__date__lte=fin)
    if debut:
        utilisations = utilisations.filter(date__date__gte=debut)
    if fin:
        utilisations = utilisations.filter(date__date__lte=fin)

    sorties = list(sorties.select_related("cree_par", "recu_par", "demande").prefetch_related("lignes__produit")
                   .order_by("date_sortie"))
    demandes = list(demandes.select_related("cree_par").prefetch_related("lignes__produit").order_by("cree_le"))
    utilisations = list(utilisations.select_related("produit", "controleur").order_by("date"))

    par_produit = {}

    def case(p):
        if p.pk not in par_produit:
            par_produit[p.pk] = {"produit": p, "base": 0, "demande": 0, "envoye": 0, "recu": 0, "utilise": 0,
                                 "en_route": 0, "envoye_confirme": 0,
                                 "stock": 0, "valeur_recue": 0, "valeur_utilisee": 0}
        return par_produit[p.pk]

    for d in DotationSite.objects.filter(site=site).select_related("produit"):
        case(d.produit)["base"] = d.quantite
    for d in demandes:
        if d.statut != DemandeAppro.REFUSEE:
            for l in d.lignes.all():
                case(l.produit)["demande"] += l.quantite
    for s in sorties:
        for l in s.lignes.all():
            c = case(l.produit)
            c["envoye"] += l.quantite_envoyee
            if s.statut == Sortie.EN_TRANSIT:
                c["en_route"] += l.quantite_envoyee   # pas encore confirmé : ni reçu, ni perdu
            else:
                c["envoye_confirme"] += l.quantite_envoyee
                c["recu"] += l.quantite_recue or 0
                c["valeur_recue"] += (l.quantite_recue or 0) * l.prix_unitaire
    for u in utilisations:
        c = case(u.produit)
        c["utilise"] += u.quantite
        c["valeur_utilisee"] += u.valeur
    for ss in StockSite.objects.filter(site=site).select_related("produit"):
        if ss.quantite or ss.produit_id in par_produit:
            case(ss.produit)["stock"] = ss.quantite
    lignes = sorted(par_produit.values(), key=lambda c: c["produit"].nom)
    for c in lignes:
        c["ecart"] = c["envoye_confirme"] - c["recu"]  # perdu en route (livraisons confirmées seulement)
        c["cout_dotation"] = c["base"] * c["produit"].prix_unitaire  # budget de la liste de base (prix actuel)

    totaux = {k: sum(c[k] for c in lignes) for k in
              ("base", "demande", "envoye", "en_route", "recu", "utilise", "stock", "valeur_recue", "valeur_utilisee", "ecart",
               "cout_dotation")}
    totaux["nb_livraisons"] = len(sorties)
    totaux["nb_attente"] = sum(1 for s in sorties if s.statut == Sortie.EN_TRANSIT)
    totaux["nb_demandes"] = sum(1 for d in demandes if d.statut != DemandeAppro.REFUSEE)
    return {"site": site, "lignes": lignes, "sorties": sorties, "demandes": demandes,
            "utilisations": utilisations, "totaux": totaux}


def excel_site(d, libelle, avec_prix):
    site, N, DT = d["site"], "#,##0", "dd/mm/yyyy hh:mm"
    sous = f"{site.nom} — {libelle}"
    wb = Workbook()

    cols = [("Réf.", 10, None), ("Produit", 30, None), ("Unité", 10, None), ("Liste de base", 12, N),
            ("Demandé", 10, N), ("Envoyé", 10, N), ("En route (non confirmé)", 13, N), ("Reçu", 10, N),
            ("Perdu en route", 12, N), ("Utilisé", 10, N), ("Stock actuel chez le client", 14, N)]
    if avec_prix:
        cols += [("Valeur reçue (FCFA)", 16, N), ("Valeur utilisée (FCFA)", 16, N),
                 ("Budget dotation / mois (FCFA)", 18, N)]
    ws, r0 = exports.feuille(wb, "Résumé par produit", sous, cols, premiere=True)
    r = r0
    for c in d["lignes"]:
        vals = [c["produit"].reference, c["produit"].nom, c["produit"].unite, c["base"] or None, c["demande"],
                c["envoye"], c["en_route"], c["recu"], f"=F{r}-G{r}-H{r}", c["utilise"], c["stock"]]
        if avec_prix:
            vals += [c["valeur_recue"], c["valeur_utilisee"], c["cout_dotation"]]
        exports.ecrire_ligne(ws, r, vals, cols)
        r += 1
    if r > r0:
        lettres = "DEFGHIJKLMN"[:len(cols) - 3]
        tot = ["TOTAL", "", ""] + [f"=SUM({x}{r0}:{x}{r - 1})" for x in lettres]
        exports.ecrire_ligne(ws, r, tot, cols, gras=True, fond="E5EEFB")
    exports.fin_feuille(ws, r - 1, len(cols))

    cols = [("Date de sortie", 17, DT), ("N° bon", 15, None), ("Demande", 14, None), ("Produit", 30, None),
            ("Envoyé", 10, N), ("Reçu", 10, N), ("Statut", 20, None), ("Reçu le", 17, DT), ("Reçu par", 20, None)]
    ws, r = exports.feuille(wb, "Livraisons", sous, cols)
    for s in d["sorties"]:
        par = (s.recu_par.get_full_name() or s.recu_par.username) if s.recu_par else ""
        for l in s.lignes.all():
            exports.ecrire_ligne(ws, r, [s.date_sortie, s.numero, s.demande.numero if s.demande else "", l.produit.nom,
                                         l.quantite_envoyee, l.quantite_recue, s.get_statut_display(),
                                         s.date_reception, par], cols)
            r += 1
    exports.fin_feuille(ws, r - 1, len(cols))

    cols = [("Date", 17, DT), ("Produit", 30, None), ("Quantité", 10, N), ("Noté par", 22, None), ("Note", 40, None)]
    ws, r = exports.feuille(wb, "Utilisations", sous, cols)
    for u in d["utilisations"]:
        par = (u.controleur.get_full_name() or u.controleur.username) if u.controleur else ""
        exports.ecrire_ligne(ws, r, [u.date, u.produit.nom, u.quantite, par, u.note], cols)
        r += 1
    exports.fin_feuille(ws, r - 1, len(cols))

    cols = [("Date", 17, DT), ("N° demande", 15, None), ("Type", 24, None), ("Statut", 12, None),
            ("Produit", 30, None), ("Quantité", 10, N)]
    ws, r = exports.feuille(wb, "Demandes", sous, cols)
    for dm in d["demandes"]:
        for l in dm.lignes.all():
            exports.ecrire_ligne(ws, r, [dm.cree_le, dm.numero, dm.get_type_display(), dm.get_statut_display(),
                                         l.produit.nom, l.quantite], cols)
            r += 1
    exports.fin_feuille(ws, r - 1, len(cols))
    wb.calculation.fullCalcOnLoad = True
    return wb


def excel_sites(rapports, libelle, avec_prix):
    """Un classeur : un onglet Sommaire + un onglet par client."""
    N = "#,##0"
    wb = Workbook()
    cols = [("Client", 28, None), ("Sous-contrôleur", 22, None), ("Livraisons", 11, N), ("Liste de base", 12, N),
            ("Demandé", 10, N), ("Envoyé", 10, N), ("En route", 10, N), ("Reçu", 10, N), ("Perdu en route", 12, N),
            ("Utilisé", 10, N)]
    if avec_prix:
        cols += [("Coût du client (FCFA)", 16, N), ("Dotation mensuelle prévue (FCFA)", 18, N)]
    ws, r0 = exports.feuille(wb, "Sommaire", libelle, cols, premiere=True)
    r = r0
    for d in rapports:
        t, ctrl = d["totaux"], d["site"].controleur
        vals = [d["site"].nom, (ctrl.get_full_name() or ctrl.username) if ctrl else "—", t["nb_livraisons"], t["base"],
                t["demande"], t["envoye"], t["en_route"], t["recu"], f"=F{r}-G{r}-H{r}", t["utilise"]]
        if avec_prix:
            vals += [t["valeur_recue"], t["cout_dotation"]]
        exports.ecrire_ligne(ws, r, vals, cols)
        r += 1
    if r > r0:
        tot = ["TOTAL", ""] + [f"=SUM({x}{r0}:{x}{r - 1})" for x in "CDEFGHIJKL"[:len(cols) - 2]]
        exports.ecrire_ligne(ws, r, tot, cols, gras=True, fond="E5EEFB")
    exports.fin_feuille(ws, r - 1, len(cols))

    cols = [("Produit", 30, None), ("Unité", 10, None), ("Liste de base", 12, N), ("Demandé", 10, N),
            ("Envoyé", 10, N), ("En route", 10, N), ("Reçu", 10, N), ("Perdu en route", 12, N), ("Utilisé", 10, N),
            ("Stock chez le client", 12, N)]
    if avec_prix:
        cols += [("Valeur reçue (FCFA)", 16, N), ("Budget dotation / mois (FCFA)", 18, N)]
    noms = set()
    for d in rapports:
        nom = "".join(c for c in d["site"].nom if c not in '[]:*?/\\')[:28] or "Client"
        base, k = nom, 2
        while nom.lower() in noms:
            nom, k = f"{base[:25]} {k}", k + 1
        noms.add(nom.lower())
        ws, r0 = exports.feuille(wb, nom, f"{d['site'].nom} — {libelle}", cols)
        r = r0
        for c in d["lignes"]:
            vals = [c["produit"].nom, c["produit"].unite, c["base"] or None, c["demande"], c["envoye"], c["en_route"],
                    c["recu"], f"=E{r}-F{r}-G{r}", c["utilise"], c["stock"]]
            if avec_prix:
                vals += [c["valeur_recue"], c["cout_dotation"]]
            exports.ecrire_ligne(ws, r, vals, cols)
            r += 1
        if r > r0:
            tot = ["TOTAL", ""] + [f"=SUM({x}{r0}:{x}{r - 1})" for x in "CDEFGHIJKL"[:len(cols) - 2]]
            exports.ecrire_ligne(ws, r, tot, cols, gras=True, fond="E5EEFB")
        exports.fin_feuille(ws, r - 1, len(cols))
    wb.calculation.fullCalcOnLoad = True
    return wb