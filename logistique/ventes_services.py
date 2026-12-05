"""
Ventes directes : caisse, paiements, annulation, livraison différée, proformas.

Même logique que le système de vente INHPE :
  - une vente n'est jamais refusée pour manque de stock : le stock du magasin descend au plus à 0,
    et l'article peut être marqué « à livrer plus tard » ;
  - seul l'argent réellement reçu entre en caisse (EncaissementVente) ;
  - TVA sur le total produits, C.A sur la TVA, livraison payée par le client et reversée au livreur ;
  - une proforma ne touche jamais au stock ; le stock ne bouge qu'à sa conversion en vente.
"""
from decimal import Decimal, InvalidOperation

from django.db import models, transaction
from django.utils import timezone

from . import notifications as notif
from .models import (EncaissementVente, LigneProforma, LigneVente, MouvementStock, Produit, Proforma, Site, Vente,
                     VersionVente)


class VenteError(Exception):
    pass


def verifier_prix(lignes):
    sans_prix = [l["produit"].nom for l in lignes if not l.get("kit_groupe") and l["prix_unitaire"] <= 0]
    if sans_prix:
        raise VenteError("Prix à 0 pour : " + ", ".join(sans_prix)
                         + ". Mettez un prix de vente sur la fiche produit ou tapez le prix dans le panier.")


def decimal_ou(v, defaut=Decimal("0")):
    try:
        return Decimal(str(v).replace(" ", "").replace(" ", "").replace(",", ".").strip() or "0")
    except (InvalidOperation, TypeError):
        return defaut


def taux(v):
    """Taux TVA / C.A : 0 si vide ou invalide, borné entre 0 et 100."""
    return min(max(decimal_ou(v), Decimal("0")), Decimal("100"))


def _sortir_du_stock(produit, quantite, vente, user, note):
    """Retire jusqu'à `quantite` du stock du magasin (jamais en dessous de 0). Retourne ce qui a été retiré."""
    p = Produit.objects.select_for_update().get(pk=produit.pk)
    retire = min(quantite, max(p.stock, 0))
    if retire <= 0:
        return 0
    statut_avant = p.statut
    p.stock -= retire
    p.save(update_fields=["stock"])
    MouvementStock.objects.create(produit=p, type=MouvementStock.VENTE, quantite=-retire, stock_apres=p.stock,
                                  utilisateur=user, note=note, vente=vente, date=vente.date_vente)
    notif.alerte_stock_magasin(p, statut_avant)
    return retire


@transaction.atomic
def creer_vente(lignes, user, client=None, client_nom="", client_telephone="", client_adresse="", note="",
                date=None, avec_livraison=False, frais_livraison=0, adresse_livraison="",
                taux_tva=0, taux_ca=0, statut_paiement=Vente.PAYE, montant_avance=0):
    """
    lignes : liste de dicts {produit, quantite, prix_unitaire, promo_activee, kit, kit_groupe, a_livrer}.
    Le prix de chaque ligne est celui de CETTE vente (catalogue, promo, kit ou négocié) :
    il n'est jamais recopié sur la fiche produit.
    """
    if not lignes:
        raise VenteError("Le panier est vide : ajoutez au moins un produit.")
    verifier_prix(lignes)
    vente = Vente.objects.create(
        client=client, client_nom=client_nom, client_telephone=client_telephone, client_adresse=client_adresse,
        note=note, vendeur=user, date_vente=date or timezone.now(),
        avec_livraison=avec_livraison, frais_livraison=Decimal(frais_livraison or 0) if avec_livraison else 0,
        adresse_livraison=adresse_livraison if avec_livraison else "",
        taux_tva=taux(taux_tva), taux_ca=taux(taux_ca),
    )
    _creer_lignes(vente, lignes, user)
    appliquer_paiement(vente, statut_paiement, montant_avance)
    return vente


def _creer_lignes(vente, lignes, user, deja_livres=None):
    """Crée les lignes de la vente et sort les produits du stock du magasin."""
    deja_livres = deja_livres or {}
    for l in lignes:
        produit, qte = l["produit"], l["quantite"]
        promo = bool(l.get("promo_activee")) and produit.a_reduction and not l.get("kit_groupe")
        a_livrer = bool(l.get("a_livrer"))
        livre_le = deja_livres.get(produit.pk) if a_livrer else None
        LigneVente.objects.create(
            vente=vente, produit=produit, quantite=qte, prix_unitaire=l["prix_unitaire"],
            prix_reduit=(l.get("prix_reduit") or produit.prix_reduit) if promo else None, reduction_activee=promo,
            kit=l.get("kit"), kit_groupe=l.get("kit_groupe", ""),
            kit_nom_snapshot=(l["kit"].nom if l.get("kit") else l.get("kit_nom", "")), a_livrer=a_livrer,
            livre=livre_le is not None, date_livraison=livre_le,
        )
        note_mvt = f"{vente.numero}" + (" (à livrer plus tard)" if a_livrer else "")
        _sortir_du_stock(produit, qte, vente, user, note_mvt)


def _remettre_en_stock(vente, user, note):
    """Remet au magasin ce que la vente a retiré au total (sorties moins remises déjà faites)."""
    net = {}
    for m in vente.mouvements.filter(type__in=[MouvementStock.VENTE, MouvementStock.ANNULATION_VENTE]):
        net[m.produit_id] = net.get(m.produit_id, 0) + m.quantite
    for pid, q in net.items():
        if q >= 0:
            continue
        p = Produit.objects.select_for_update().get(pk=pid)
        p.stock += -q
        p.save(update_fields=["stock"])
        MouvementStock.objects.create(produit=p, type=MouvementStock.ANNULATION_VENTE, quantite=-q, stock_apres=p.stock,
                                      utilisateur=user, vente=vente, note=note)


def photo_vente(vente):
    """État complet d'une vente, pour l'historique des modifications."""
    vente = Vente.objects.prefetch_related("lignes__produit", "encaissements").get(pk=vente.pk)
    return {
        "date_vente": timezone.localtime(vente.date_vente).strftime("%d/%m/%Y %H:%M"),
        "client": vente.nom_client_display, "client_telephone": vente.client_telephone,
        "client_adresse": vente.client_adresse, "note": vente.note,
        "avec_livraison": vente.avec_livraison, "frais_livraison": float(vente.montant_livraison),
        "adresse_livraison": vente.adresse_livraison,
        "taux_tva": float(vente.taux_tva), "taux_ca": float(vente.taux_ca),
        "total": float(vente.total), "tva": float(vente.montant_tva), "ca": float(vente.montant_ca),
        "total_ttc": float(vente.total_ttc), "encaisse": float(vente.montant_encaisse),
        "reste": float(vente.reste_a_payer), "paiement": vente.get_statut_paiement_display(),
        "lignes": [{
            "produit_id": l.produit_id, "produit": l.produit.nom, "reference": l.produit.reference,
            "quantite": l.quantite, "prix": float(l.prix_applique), "sous_total": float(l.sous_total),
            "promo": l.reduction_activee, "kit": l.kit_nom_snapshot, "a_livrer": l.a_livrer,
        } for l in vente.lignes.all()],
    }


@transaction.atomic
def modifier_vente(vente, lignes, user, motif="", client=None, client_nom="", client_telephone="",
                   client_adresse="", note="", date=None, avec_livraison=False, frais_livraison=0,
                   adresse_livraison="", taux_tva=0, taux_ca=0):
    """
    Remplace le contenu d'une vente : le stock est corrigé (anciens produits remis, nouveaux sortis),
    l'argent déjà encaissé est gardé et le statut de paiement recalculé.
    L'ancienne et la nouvelle version sont gardées dans VersionVente avec le nom de la personne.
    """
    vente = Vente.objects.select_for_update().get(pk=vente.pk)
    if vente.statut != Vente.VALIDEE:
        raise VenteError("Une vente annulée ou en demande d'annulation ne peut pas être modifiée.")
    if not lignes:
        raise VenteError("Le panier est vide : une vente doit garder au moins un produit.")
    verifier_prix(lignes)
    avant = photo_vente(vente)

    _remettre_en_stock(vente, user, f"Modification {vente.numero} : anciens produits remis en stock")
    deja_livres = {l.produit_id: l.date_livraison for l in vente.lignes.filter(a_livrer=True, livre=True)}
    vente.lignes.all().delete()

    vente.client, vente.client_nom = client, client_nom
    vente.client_telephone, vente.client_adresse = client_telephone, client_adresse
    vente.note = note
    if date:
        vente.date_vente = date
    vente.avec_livraison = avec_livraison
    vente.frais_livraison = Decimal(frais_livraison or 0) if avec_livraison else 0
    vente.adresse_livraison = adresse_livraison if avec_livraison else ""
    vente.taux_tva, vente.taux_ca = taux(taux_tva), taux(taux_ca)
    vente.save()
    _creer_lignes(vente, lignes, user, deja_livres)

    # Paiement : on garde l'argent déjà reçu, le statut suit le nouveau total
    recu = sum((e.montant for e in vente.encaissements.all()), Decimal("0"))
    total = vente.total_ttc
    if recu >= total:
        vente.statut_paiement, vente.montant_avance = Vente.PAYE, total
    elif recu > 0:
        vente.statut_paiement, vente.montant_avance = Vente.AVANCE, recu
    else:
        vente.statut_paiement, vente.montant_avance = Vente.NON_PAYE, Decimal("0")
    vente.save(update_fields=["statut_paiement", "montant_avance"])

    numero = (vente.versions.aggregate(m=models.Max("numero"))["m"] or 0) + 1
    VersionVente.objects.create(
        vente=vente, numero=numero, modifie_par=user, motif=(motif or "").strip(),
        modifie_par_nom=((user.get_full_name() or user.get_username()) if user else "")[:150],
        avant=avant, apres=photo_vente(vente),
    )
    return vente, max(recu - total, Decimal("0"))  # trop-perçu éventuel à rendre au client


def appliquer_paiement(vente, statut, avance=0):
    """Payé / non payé / avance. Une avance égale au total = payé, une avance à 0 = non payé."""
    if statut not in dict(Vente.STATUTS_PAIEMENT):
        statut = Vente.PAYE
    avance = decimal_ou(avance) if statut == Vente.AVANCE else Decimal("0")
    total = vente.total_ttc
    if statut == Vente.AVANCE:
        if avance <= 0:
            statut, avance = Vente.NON_PAYE, Decimal("0")
        elif avance >= total:
            statut, avance = Vente.PAYE, total
    vente.statut_paiement, vente.montant_avance = statut, avance
    vente.save(update_fields=["statut_paiement", "montant_avance"])
    recu = total if statut == Vente.PAYE else avance
    if recu > 0:
        EncaissementVente.objects.create(vente=vente, montant=recu, date=vente.date_vente, note="À la vente")


@transaction.atomic
def encaisser(vente, montant):
    vente = Vente.objects.select_for_update().get(pk=vente.pk)
    if vente.statut != Vente.VALIDEE:
        raise VenteError("Vente annulée ou en demande d'annulation : aucun encaissement possible.")
    montant = decimal_ou(montant)
    if montant <= 0:
        raise VenteError("Montant invalide.")
    montant = min(montant, vente.reste_a_payer)
    if montant <= 0:
        raise VenteError("Cette vente est déjà payée.")
    vente.enregistrer_paiement(montant)
    return vente, montant


@transaction.atomic
def demander_annulation(vente, user, motif):
    """
    Vendeur / magasinier : demande d'annulation avec sa raison. La vente sort tout de suite des totaux
    (seules les ventes « Validée » comptent) ; le stock ne bouge qu'à la validation par le super admin.
    """
    vente = Vente.objects.select_for_update().get(pk=vente.pk)
    if vente.statut != Vente.VALIDEE:
        raise VenteError("Cette vente est déjà annulée ou a déjà une demande d'annulation en cours.")
    motif = (motif or "").strip()
    if not motif:
        raise VenteError("Indiquez la raison de la demande d'annulation.")
    vente.statut = Vente.EN_ANNULATION
    vente.motif_annulation = motif
    vente.annulation_demandee_par = user
    vente.annulation_demandee_le = timezone.now()
    vente.reponse_annulation = ""
    vente.save(update_fields=["statut", "motif_annulation", "annulation_demandee_par", "annulation_demandee_le",
                              "reponse_annulation"])
    return vente


@transaction.atomic
def refuser_annulation(vente, user, reponse=""):
    """Super admin : la vente redevient « Validée » et revient dans les totaux."""
    vente = Vente.objects.select_for_update().get(pk=vente.pk)
    if vente.statut != Vente.EN_ANNULATION:
        raise VenteError("Il n'y a pas de demande d'annulation en cours pour cette vente.")
    vente.statut = Vente.VALIDEE
    vente.reponse_annulation = (reponse or "").strip() or "Annulation refusée."
    vente.save(update_fields=["statut", "reponse_annulation"])
    return vente


@transaction.atomic
def annuler_vente(vente, user, motif=""):
    """Super admin : annule (ou valide une demande d'annulation). Remet en stock ce que la vente avait retiré."""
    vente = Vente.objects.select_for_update().get(pk=vente.pk)
    if vente.statut == Vente.ANNULEE:
        raise VenteError("Cette vente est déjà annulée.")
    motif = (motif or "").strip() or vente.motif_annulation  # validation d'une demande : on garde sa raison
    if not motif:
        raise VenteError("Indiquez la raison de l'annulation.")
    _remettre_en_stock(vente, user, f"Annulation {vente.numero}")
    vente.statut = Vente.ANNULEE
    vente.motif_annulation = motif
    vente.date_annulation = timezone.now()
    vente.annulee_par = ((user.get_full_name() or user.get_username()) if user else "")[:150]
    vente.save(update_fields=["statut", "motif_annulation", "date_annulation", "annulee_par"])
    return vente


def livrer_ligne(ligne):
    if not ligne.a_livrer:
        raise VenteError("Cet article n'était pas marqué « à livrer plus tard ».")
    if ligne.livre:
        raise VenteError("Cet article a déjà été livré.")
    ligne.livre = True
    ligne.date_livraison = timezone.now()
    ligne.save(update_fields=["livre", "date_livraison"])
    return ligne


# ── Proformas ───────────────────────────────────────────────────────────────

@transaction.atomic
def enregistrer_proforma(lignes, user, proforma=None, client=None, client_nom="", client_telephone="",
                         client_adresse="", note="", avec_livraison=False, frais_livraison=0, adresse_livraison="",
                         valide_jusqu_au=None, taux_tva=0, taux_ca=0):
    if not lignes:
        raise VenteError("Le panier est vide : ajoutez au moins un produit.")
    verifier_prix(lignes)
    if proforma is None:
        proforma = Proforma(cree_par=user)
    proforma.client, proforma.client_nom = client, client_nom
    proforma.client_telephone, proforma.client_adresse = client_telephone, client_adresse
    proforma.note = note
    proforma.avec_livraison = avec_livraison
    proforma.frais_livraison = Decimal(frais_livraison or 0) if avec_livraison else 0
    proforma.adresse_livraison = adresse_livraison if avec_livraison else ""
    proforma.valide_jusqu_au = valide_jusqu_au
    proforma.taux_tva, proforma.taux_ca = taux(taux_tva), taux(taux_ca)
    proforma.save()
    proforma.lignes.all().delete()
    for l in lignes:
        produit, prix = l["produit"], l["prix_unitaire"]
        if l.get("promo_activee") and produit.a_reduction and not l.get("kit_groupe"):
            prix = Decimal(produit.prix_reduit)  # prix promo du moment, figé
        LigneProforma.objects.create(
            proforma=proforma, produit=produit, quantite=l["quantite"], prix_unitaire=prix,
            prix_catalogue=produit.prix_vente, kit=l.get("kit"), kit_groupe=l.get("kit_groupe", ""),
            kit_nom_snapshot=l["kit"].nom if l.get("kit") else "",
        )
    return proforma


@transaction.atomic
def convertir_proforma(proforma, user, statut_paiement=Vente.PAYE, montant_avance=0, date=None):
    proforma = Proforma.objects.select_for_update().get(pk=proforma.pk)
    if proforma.statut != Proforma.EN_COURS:
        raise VenteError("Cette proforma a déjà été convertie ou annulée.")
    lignes = [{"produit": l.produit, "quantite": l.quantite, "prix_unitaire": l.prix_unitaire, "promo_activee": False,
               "kit": l.kit, "kit_groupe": l.kit_groupe, "a_livrer": False}
              for l in proforma.lignes.select_related("produit", "kit")]
    vente = creer_vente(
        lignes, user, client=proforma.client, client_nom=proforma.client_nom,
        client_telephone=proforma.client_telephone, client_adresse=proforma.client_adresse,
        note=(proforma.note + "\n" if proforma.note else "") + f"Issue de la proforma {proforma.numero}",
        date=date, avec_livraison=proforma.avec_livraison, frais_livraison=proforma.frais_livraison,
        adresse_livraison=proforma.adresse_livraison, taux_tva=proforma.taux_tva, taux_ca=proforma.taux_ca,
        statut_paiement=statut_paiement, montant_avance=montant_avance,
    )
    for lv in vente.lignes.select_related("produit"):  # rupture : l'article sera livré plus tard
        if lv.produit.stock <= 0 and not vente.mouvements.filter(produit=lv.produit).exists():
            lv.a_livrer = True
            lv.save(update_fields=["a_livrer"])
    proforma.statut, proforma.vente = Proforma.CONVERTIE, vente
    proforma.save(update_fields=["statut", "vente"])
    return vente


def client_depuis_saisie(client_id, nom, telephone):
    """Client enregistré choisi dans la liste, sinon retrouvé par son nom exact. None = client de passage."""
    if client_id and str(client_id).isdigit():
        c = Site.objects.filter(pk=int(client_id)).first()
        if c:
            return c
    if nom:
        return Site.objects.filter(nom__iexact=nom.strip()).first()
    return None
