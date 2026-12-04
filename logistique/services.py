"""
Toutes les opérations qui touchent au stock passent par ici,
dans une transaction, pour que le stock reste toujours juste.
"""
from collections import OrderedDict

from django.db import transaction
from django.utils import timezone

from . import notifications as notif

from .models import (BonEntree, DemandeAppro, LigneEntree, DotationSite, LigneDemande, LigneSortie, MouvementStock, Produit, Signalement,
                     Sortie, StockSite, Utilisation, premier_du_mois)


class StockError(Exception):
    pass


@transaction.atomic
def entree_stock(produit, quantite, user, note="", date=None):
    if quantite <= 0:
        raise StockError("La quantité doit être supérieure à 0.")
    p = Produit.objects.select_for_update().get(pk=produit.pk)
    p.stock += quantite
    p.save(update_fields=["stock"])
    MouvementStock.objects.create(
        produit=p, type=MouvementStock.ENTREE, quantite=quantite, stock_apres=p.stock,
        utilisateur=user, note=note, date=date or timezone.now(),
    )
    return p


@transaction.atomic
def ajuster_stock(produit, stock_compte, user, note=""):
    """Inventaire : on remplace le stock théorique par le stock compté."""
    if stock_compte < 0:
        raise StockError("Le stock compté ne peut pas être négatif.")
    p = Produit.objects.select_for_update().get(pk=produit.pk)
    ecart = stock_compte - p.stock
    if ecart == 0:
        return p
    statut_avant = p.statut
    p.stock = stock_compte
    p.save(update_fields=["stock"])
    MouvementStock.objects.create(
        produit=p, type=MouvementStock.AJUSTEMENT, quantite=ecart, stock_apres=p.stock,
        utilisateur=user, note=note or "Ajustement d'inventaire",
    )
    notif.alerte_stock_magasin(p, statut_avant)
    return p


@transaction.atomic
def creer_sortie(site, lignes, user, note="", date=None, signalements=None, demande=None, mois=None):
    """
    lignes : liste de (produit_id, quantite).
    Le stock central baisse tout de suite ; la sortie attend la validation du contrôleur.
    """
    regroupees = OrderedDict()
    for produit_id, qte in lignes:
        qte = int(qte or 0)
        if qte > 0:
            regroupees[int(produit_id)] = regroupees.get(int(produit_id), 0) + qte
    if not regroupees:
        raise StockError("Ajoutez au moins un produit avec une quantité.")

    produits = {p.pk: p for p in Produit.objects.select_for_update().filter(pk__in=regroupees.keys())}
    manques = []
    for pid, qte in regroupees.items():
        p = produits.get(pid)
        if p is None:
            raise StockError("Produit introuvable.")
        if qte > p.stock:
            manques.append(f"{p.nom} (demandé {qte}, disponible {p.stock})")
    if manques:
        raise StockError("Stock insuffisant : " + ", ".join(manques))

    date = date or timezone.now()
    if demande is not None and demande.site_id != site.pk:
        raise StockError("La demande ne correspond pas à ce client.")
    sortie = Sortie.objects.create(site=site, cree_par=user, note=note, date_sortie=date,
                                   mois=(mois or (demande.mois if demande else None)), demande=demande)
    for pid, qte in regroupees.items():
        p = produits[pid]
        statut_avant = p.statut
        LigneSortie.objects.create(sortie=sortie, produit=p, quantite_envoyee=qte, prix_unitaire=p.prix_unitaire)
        p.stock -= qte
        p.save(update_fields=["stock"])
        MouvementStock.objects.create(
            produit=p, type=MouvementStock.SORTIE, quantite=-qte, stock_apres=p.stock,
            utilisateur=user, note=f"{sortie.numero} → {site.nom}", sortie=sortie, date=date,
        )
        notif.alerte_stock_magasin(p, statut_avant)
    # Les signalements à l'origine de cette sortie sont marqués comme traités
    if signalements:
        Signalement.objects.filter(pk__in=signalements, site=site, statut=Signalement.OUVERT).update(
            statut=Signalement.TRAITE, traite_par=user, traite_le=timezone.now(), sortie=sortie,
            reponse=f"Réapprovisionné par {sortie.numero}",
        )
    if demande is not None and demande.statut == DemandeAppro.EN_ATTENTE:
        demande.statut = DemandeAppro.SERVIE
        demande.traite_par = user
        demande.traite_le = timezone.now()
        demande.reponse = f"Servie par {sortie.numero}"
        demande.save(update_fields=["statut", "traite_par", "traite_le", "reponse"])
        notif.alerte_demande_traitee(demande)
    notif.alerte_nouvelle_livraison(sortie)
    return sortie


@transaction.atomic
def confirmer_reception(sortie, user, quantites_recues, commentaire="", date=None, envoyer_email=True):
    """
    quantites_recues : {ligne_id: quantité reçue}. Une ligne absente = rien reçu.
    """
    sortie = Sortie.objects.select_for_update().get(pk=sortie.pk)
    if sortie.statut != Sortie.EN_TRANSIT:
        raise StockError("Cette sortie a déjà été traitée.")

    complet = True
    total_recu = 0
    manquants = []
    for ligne in sortie.lignes.select_related("produit"):
        qte = int(quantites_recues.get(ligne.pk, 0) or 0)
        if qte < 0 or qte > ligne.quantite_envoyee:
            raise StockError(
                f"{ligne.produit.nom} : la quantité reçue doit être entre 0 et {ligne.quantite_envoyee}."
            )
        if qte < ligne.quantite_envoyee:
            complet = False
            manquants.append(f"{ligne.produit.nom} : {ligne.quantite_envoyee - qte} manquant(s)")
        total_recu += qte
        ligne.quantite_recue = qte
        ligne.save(update_fields=["quantite_recue"])
        if qte:
            ss, _ = StockSite.objects.select_for_update().get_or_create(site=sortie.site, produit=ligne.produit)
            ss.quantite += qte
            ss.save(update_fields=["quantite"])

    if total_recu == 0 and not commentaire.strip():
        raise StockError("Aucun produit coché : expliquez pourquoi dans le commentaire.")

    sortie.statut = Sortie.RECUE if complet else Sortie.PARTIELLE
    sortie.recu_par = user
    sortie.date_reception = date or timezone.now()
    sortie.commentaire_reception = commentaire
    sortie.save(update_fields=["statut", "recu_par", "date_reception", "commentaire_reception"])

    if manquants:
        Signalement.objects.create(
            site=sortie.site, type=Signalement.RECEPTION, cree_par=user, cree_le=sortie.date_reception,
            message=f"Bon {sortie.numero} — " + " ; ".join(manquants)
                    + (f". {commentaire}" if commentaire.strip() else ""),
        )

    if envoyer_email:
        from .emails import envoyer_email_reception

        pk = sortie.pk
        transaction.on_commit(lambda: envoyer_email_reception(pk))
        notif.alerte_reception(sortie)
    return sortie


@transaction.atomic
def annuler_sortie(sortie, user, motif=""):
    """Annule une sortie pas encore reçue : les produits reviennent dans le stock central."""
    sortie = Sortie.objects.select_for_update().get(pk=sortie.pk)
    if sortie.statut != Sortie.EN_TRANSIT:
        raise StockError("Seule une sortie en attente de réception peut être annulée.")
    for ligne in sortie.lignes.select_related("produit"):
        p = Produit.objects.select_for_update().get(pk=ligne.produit_id)
        p.stock += ligne.quantite_envoyee
        p.save(update_fields=["stock"])
        MouvementStock.objects.create(
            produit=p, type=MouvementStock.RETOUR, quantite=ligne.quantite_envoyee, stock_apres=p.stock,
            utilisateur=user, note=f"Annulation {sortie.numero}" + (f" — {motif}" if motif else ""), sortie=sortie,
        )
    sortie.statut = Sortie.ANNULEE
    sortie.commentaire_reception = motif
    sortie.save(update_fields=["statut", "commentaire_reception"])
    notif.alerte_livraison_annulee(sortie)
    return sortie


# ── Côté site : utilisations, seuils, signalements ─────────────────────────

def _signaler_seuil_si_besoin(stock_site, user, envoyer_email=True, date=None):
    """Crée un signalement automatique si le stock du client est sous son seuil (un seul ouvert à la fois)."""
    if stock_site.statut == "ok":
        return None
    deja = Signalement.objects.filter(site=stock_site.site, produit=stock_site.produit,
                                      statut=Signalement.OUVERT).exists()
    if deja:
        return None
    sig = Signalement.objects.create(
        site=stock_site.site, produit=stock_site.produit, type=Signalement.SEUIL, cree_par=user,
        cree_le=date or timezone.now(),
        quantite_souhaitee=max(stock_site.seuil_effectif * 2 - stock_site.quantite, 1),
        message=f"Il reste {stock_site.quantite} {stock_site.produit.unite} (seuil : {stock_site.seuil_effectif}).",
    )
    if envoyer_email:
        from .emails import envoyer_email_signalement

        transaction.on_commit(lambda: envoyer_email_signalement(sig.pk))
        notif.alerte_signalement(sig)
    return sig


@transaction.atomic
def noter_utilisation(site, produit, quantite, user, note="", date=None, envoyer_email=True):
    quantite = int(quantite or 0)
    if quantite <= 0:
        raise StockError("La quantité utilisée doit être supérieure à 0.")
    ss, _ = StockSite.objects.select_for_update().get_or_create(site=site, produit=produit)
    if quantite > ss.quantite:
        raise StockError(
            f"Il ne reste que {ss.quantite} {produit.unite} de {produit.nom} chez le client. "
            "Si le stock est faux, faites un signalement."
        )
    ss.quantite -= quantite
    ss.save(update_fields=["quantite"])
    u = Utilisation.objects.create(site=site, produit=produit, quantite=quantite, controleur=user,
                                   note=note, date=date or timezone.now())
    _signaler_seuil_si_besoin(ss, user, envoyer_email, date)
    return u


@transaction.atomic
def signaler_manque(site, produit, user, quantite=None, message="", envoyer_email=True):
    if not produit and not message.strip():
        raise StockError("Choisissez un produit ou écrivez un message.")
    sig = Signalement.objects.create(site=site, produit=produit, type=Signalement.MANQUE, cree_par=user,
                                     quantite_souhaitee=quantite or None, message=message)
    if envoyer_email:
        from .emails import envoyer_email_signalement

        transaction.on_commit(lambda: envoyer_email_signalement(sig.pk))
        notif.alerte_signalement(sig)
    return sig


def traiter_signalement(signalement, user, reponse=""):
    if not signalement.est_ouvert:
        raise StockError("Ce signalement est déjà traité.")
    signalement.statut = Signalement.TRAITE
    signalement.traite_par = user
    signalement.traite_le = timezone.now()
    signalement.reponse = reponse
    signalement.save(update_fields=["statut", "traite_par", "traite_le", "reponse"])
    return signalement


@transaction.atomic
def definir_seuil_site(site, produit, seuil):
    """seuil=None → on revient au seuil par défaut du produit."""
    ss, _ = StockSite.objects.get_or_create(site=site, produit=produit)
    ss.seuil = seuil
    ss.save(update_fields=["seuil"])
    return ss



# ── Liste de base et demandes d'approvisionnement ──────────────────────────

@transaction.atomic
def definir_dotation(site, quantites):
    """quantites : {produit_id: quantité}. 0 ou vide = le produit sort de la liste de base."""
    for pid, q in quantites.items():
        q = int(q or 0)
        if q > 0:
            DotationSite.objects.update_or_create(site=site, produit_id=pid, defaults={"quantite": q})
        else:
            DotationSite.objects.filter(site=site, produit_id=pid).delete()


def _regrouper(lignes):
    res = {}
    for pid, q in lignes:
        try:
            pid, q = int(pid), int(q or 0)
        except (TypeError, ValueError):
            raise StockError("Quantité invalide.")
        if q < 0:
            raise StockError("Une quantité ne peut pas être négative.")
        if q > 0:
            res[pid] = res.get(pid, 0) + q
    return res


@transaction.atomic
def creer_demande(site, lignes, user, type_demande=DemandeAppro.MENSUELLE, mois=None, message="", prevenir=True):
    """lignes : [(produit_id, quantité), ...] — plusieurs produits d'un coup."""
    regroupees = _regrouper(lignes)
    if not regroupees:
        raise StockError("Ajoutez au moins un produit avec une quantité.")
    produits = set(Produit.objects.filter(pk__in=regroupees, actif=True).values_list("pk", flat=True))
    if len(produits) != len(regroupees):
        raise StockError("Un des produits n'existe pas ou n'est plus actif.")
    d = DemandeAppro.objects.create(site=site, type=type_demande, mois=premier_du_mois(mois),
                                    message=message, cree_par=user)
    for pid, q in regroupees.items():
        LigneDemande.objects.create(demande=d, produit_id=pid, quantite=q)
    if prevenir:
        notif.alerte_demande(d)
    return d


def refuser_demande(demande, user, motif=""):
    if not demande.est_en_attente:
        raise StockError("Cette demande a déjà été traitée.")
    demande.statut = DemandeAppro.REFUSEE
    demande.traite_par = user
    demande.traite_le = timezone.now()
    demande.reponse = motif
    demande.save(update_fields=["statut", "traite_par", "traite_le", "reponse"])
    notif.alerte_demande_traitee(demande)
    return demande



# ── Entrées fournisseur (plusieurs lignes) et inventaire ───────────────────

def trouver_produit_par_nom(nom):
    """Cherche un produit par son nom, sans tenir compte des majuscules ni des espaces (accents compris)."""
    cle = " ".join(nom.split()).casefold()
    p = Produit.objects.filter(nom__iexact=nom).first()
    if p:
        return p
    for p in Produit.objects.only("pk", "nom"):
        if " ".join(p.nom.split()).casefold() == cle:
            return p
    return None


def _entier_ou_none(v, quoi, i):
    if v in (None, ""):
        return None
    try:
        n = int(str(v).replace(" ", "").replace("\u202f", ""))
    except ValueError:
        raise StockError(f"Ligne {i} : {quoi} doit être un nombre entier.")
    if n < 0:
        raise StockError(f"Ligne {i} : {quoi} ne peut pas être négatif.")
    return n


@transaction.atomic
def creer_entree(fournisseur, lignes, user, date=None, reference_fournisseur="", note="", maj_prix=False):
    """
    lignes : liste de dicts
        {"produit": <id> ou None, "quantite": int, "prix": prix unitaire ou None,
         "lot": {"nb": nb de lots, "taille": unités par lot, "prix": prix d'un lot, "nom": "ballon"} (facultatif),
         "nouveau": {"nom", "categorie", "unite"} si produit est None}
    - Achat par lot : stock = nb × taille (en unités), prix unitaire = prix du lot ÷ taille.
    - Un nouveau produit doit avoir un prix ; il est créé dans la même opération
      (ou réutilisé s'il existe déjà sous ce nom).
    - maj_prix : le prix d'achat devient le prix unitaire des produits existants (coût des clients).
    """
    propres = []
    for i, l in enumerate(lignes, start=1):
        lot = l.get("lot") or {}
        nb_lots = _entier_ou_none(lot.get("nb"), "le nombre de lots", i)
        if nb_lots:
            taille = _entier_ou_none(lot.get("taille"), "le nombre d'unités par lot", i)
            if not taille:
                raise StockError(f"Ligne {i} : indiquez combien d'unités contient un lot.")
            prix_lot = _entier_ou_none(lot.get("prix"), "le prix du lot", i)
            q = nb_lots * taille
            prix = round(prix_lot / taille) if prix_lot is not None else None
            info_lot = {"nb": nb_lots, "taille": taille, "prix": prix_lot,
                        "nom": (lot.get("nom") or "lot").strip()[:30]}
        else:
            q = _entier_ou_none(l.get("quantite"), "la quantité", i) or 0
            prix = _entier_ou_none(l.get("prix"), "le prix", i)
            info_lot = None
        if q <= 0:
            continue
        est_nouveau = not l.get("produit")
        if est_nouveau and not (l.get("nouveau") or {}).get("nom", "").strip():
            raise StockError(f"Ligne {i} : choisissez un produit ou donnez le nom du nouveau produit.")
        if est_nouveau and not prix and not trouver_produit_par_nom(l["nouveau"]["nom"]):
            raise StockError(f"Ligne {i} : indiquez le prix d'achat du nouveau produit « {l['nouveau']['nom'].strip()} ».")
        propres.append((l, q, prix, info_lot))
    if not propres:
        raise StockError("Ajoutez au moins un produit avec une quantité.")

    date = date or timezone.now()
    bon = BonEntree.objects.create(fournisseur=fournisseur, date=date, cree_par=user,
                                   reference_fournisseur=reference_fournisseur, note=note)
    nom_f = fournisseur.nom if fournisseur else "sans fournisseur"
    for l, q, prix, info_lot in propres:
        nouveau = False
        if l.get("produit"):
            p = Produit.objects.select_for_update().get(pk=int(l["produit"]))
        else:
            n = l["nouveau"]
            nom = " ".join(n["nom"].split())[:150]
            p = trouver_produit_par_nom(nom)
            if p is not None:
                p = Produit.objects.select_for_update().get(pk=p.pk)
            else:
                cats = dict(Produit.CATEGORIES)
                p = Produit.objects.create(
                    nom=nom, categorie=n.get("categorie") if n.get("categorie") in cats else Produit.ENTRETIEN,
                    unite=(n.get("unite") or "unité").strip()[:30], prix_unitaire=prix or 0,
                    seuil_alerte=int(n.get("seuil") or 10),
                )
                p = Produit.objects.select_for_update().get(pk=p.pk)
                nouveau = True
        statut_avant = p.statut
        LigneEntree.objects.create(
            entree=bon, produit=p, quantite=q, prix_achat=prix, nouveau_produit=nouveau,
            lot_nom=info_lot["nom"] if info_lot else "", nb_lots=info_lot["nb"] if info_lot else None,
            taille_lot=info_lot["taille"] if info_lot else None, prix_lot=info_lot["prix"] if info_lot else None,
        )
        p.stock += q
        champs = ["stock"]
        if prix and (maj_prix or nouveau or not p.prix_unitaire) and p.prix_unitaire != prix:
            p.prix_unitaire = prix
            champs.append("prix_unitaire")
        if info_lot and (p.lot_qte != info_lot["taille"] or p.lot_nom != info_lot["nom"]):
            p.lot_qte, p.lot_nom = info_lot["taille"], info_lot["nom"]  # on retient le conditionnement
            champs += ["lot_qte", "lot_nom"]
        if not p.actif:
            p.actif = True
            champs.append("actif")
        p.save(update_fields=champs)
        detail = f" ({info_lot['nb']} {info_lot['nom']} de {info_lot['taille']})" if info_lot else ""
        MouvementStock.objects.create(
            produit=p, type=MouvementStock.ENTREE, quantite=q, stock_apres=p.stock, utilisateur=user,
            note=f"{bon.numero} — {nom_f}{detail}", entree=bon, date=date,
        )
    return bon


@transaction.atomic
def faire_inventaire(comptages, user, note=""):
    """comptages : {produit_id: stock compté}. Seuls les écarts créent un mouvement d'ajustement."""
    modifies = []
    for pid, compte in comptages.items():
        p = Produit.objects.get(pk=pid)
        if int(compte) != p.stock:
            ajuster_stock(p, int(compte), user, note or "Inventaire")
            modifies.append(p)
    return modifies


@transaction.atomic
def modifier_prix_sortie(sortie, prix_par_ligne, maj_prix_vente=False):
    """
    prix_par_ligne : {ligne_id: prix}. Change le prix des lignes d'une sortie déjà faite
    (le stock ne bouge pas). maj_prix_vente : le prix devient aussi le prix de vente du produit
    quand celui-ci n'en a pas encore. Retourne le nombre de lignes modifiées.
    """
    n = 0
    for ligne in sortie.lignes.select_related("produit"):
        if ligne.pk not in prix_par_ligne:
            continue
        prix = prix_par_ligne[ligne.pk]
        if prix is None or prix < 0:
            continue
        if prix != ligne.prix_unitaire:
            ligne.prix_unitaire = prix
            ligne.save(update_fields=["prix_unitaire"])
            n += 1
        if maj_prix_vente and prix > 0 and not ligne.produit.prix_vente:
            Produit.objects.filter(pk=ligne.produit_id).update(prix_vente=prix)
    return n
