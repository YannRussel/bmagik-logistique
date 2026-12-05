"""
Ventes directes Bmagik : caisse, tickets, factures, bons de livraison, encaissements,
annulations, proformas, kits promotionnels, journal des ventes et suivi des clients.
Repris du système de vente INHPE (même logique), avec le design Bmagik.
"""
import io
import json
from collections import OrderedDict
from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from . import exports
from .models import (AdresseNotification, EncaissementVente, Kit, LigneKit, LigneVente, Produit, Proforma, Site, Vente)
from .permissions import GESTION, SUPER_ADMIN, VENTES, role_de, role_requis
from .ventes_services import (VenteError, annuler_vente, client_depuis_saisie, convertir_proforma, creer_vente,
                              decimal_ou, demander_annulation, encaisser, enregistrer_proforma, livrer_ligne,
                              modifier_vente, refuser_annulation)

JOURS = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
MOIS = ["", "janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
        "novembre", "décembre"]


def _logo_pdf():
    import base64
    chemin = settings.BASE_DIR / "logistique" / "static" / "logistique" / "img" / "logo-bmagik.png"
    try:
        return "data:image/png;base64," + base64.b64encode(chemin.read_bytes()).decode()
    except OSError:
        return ""


def _infos_entreprise():
    return {
        "nom": getattr(settings, "ENTREPRISE_NOM", "Bmagik"),
        "telephone": getattr(settings, "ENTREPRISE_TELEPHONE", ""),
        "adresse": getattr(settings, "ENTREPRISE_ADRESSE", ""),
        "email": getattr(settings, "ENTREPRISE_EMAIL", ""),
        "niu": getattr(settings, "ENTREPRISE_NIU", ""),
        "paiement": getattr(settings, "ENTREPRISE_MODALITES_PAIEMENT", "Espèces - Chèque - Virement"),
        "banque": getattr(settings, "ENTREPRISE_BANQUE", ""),
    }


def _bornes_jour(d):
    debut = timezone.make_aware(datetime.combine(d, datetime.min.time()))
    return debut, debut + timedelta(days=1)


def _ventes_avec_lignes():
    return Vente.objects.select_related("client", "vendeur").annotate(nb_modifs=Count("versions", distinct=True)).prefetch_related(
        Prefetch("lignes", queryset=LigneVente.objects.select_related("produit", "kit")), "encaissements")


def _resume(ventes, debut=None, fin=None):
    """Nombre de ventes, total vendu (TTC), encaissé sur la période, livraisons (pour le livreur), reste dû."""
    ventes = [v for v in ventes if v.statut == Vente.VALIDEE]
    encaisse = EncaissementVente.total_entre(debut, fin) if debut is not None else \
        EncaissementVente.total_entre(ventes_ids=[v.pk for v in ventes])
    return {
        "nb": len(ventes),
        "vendu": sum((v.total_ttc for v in ventes), Decimal("0")),
        "encaisse": encaisse,
        "livraisons": sum((v.montant_livraison for v in ventes), Decimal("0")),
        "reste": sum((v.reste_a_payer for v in ventes), Decimal("0")),
    }


# ── Caisse ──────────────────────────────────────────────────────────────────

def _lignes_du_panier(request):
    """Lignes envoyées par la caisse ; le prix de chaque ligne vaut pour cette opération uniquement."""
    ids = request.POST.getlist("produit_id")
    qtes = request.POST.getlist("quantite")
    promos = request.POST.getlist("promo_activee")
    prix = request.POST.getlist("prix_unitaire")
    kits = request.POST.getlist("kit_id")
    groupes = request.POST.getlist("kit_groupe")
    differes = request.POST.getlist("a_livrer")
    reduits = request.POST.getlist("prix_reduit")
    noms_kits = request.POST.getlist("kit_nom")
    produits = {str(p.pk): p for p in Produit.objects.filter(pk__in=[i for i in ids if i.isdigit()])}
    kits_cache, lignes = {}, []
    for i, (pid, q) in enumerate(zip(ids, qtes)):
        produit = produits.get(pid)
        try:
            qte = int(q)
        except (TypeError, ValueError):
            continue
        if produit is None or qte <= 0:
            continue
        pu = decimal_ou(prix[i] if i < len(prix) else "", Decimal(produit.prix_vente))
        if pu < 0:
            pu = Decimal(produit.prix_vente)
        kid = kits[i] if i < len(kits) else ""
        if kid and kid not in kits_cache:
            kits_cache[kid] = Kit.objects.filter(pk=kid).first() if kid.isdigit() else None
        lignes.append({
            "produit": produit, "quantite": qte, "prix_unitaire": pu,
            "promo_activee": i < len(promos) and promos[i] == "1",
            "kit": kits_cache.get(kid) if kid else None,
            "kit_groupe": groupes[i] if i < len(groupes) else "",
            "a_livrer": i < len(differes) and differes[i] == "1",
            "prix_reduit": decimal_ou(reduits[i], None) if i < len(reduits) and reduits[i] else None,
            "kit_nom": noms_kits[i] if i < len(noms_kits) else "",
        })
    return lignes


def _contexte_caisse(proforma=None, vente=None):
    produits = Produit.objects.filter(actif=True, est_vendable=True).order_by("nom")
    produits_json = [{
        "id": str(p.pk), "nom": p.nom, "ref": p.reference, "cat": p.get_categorie_display(), "unite": p.unite,
        "prix": p.prix_vente, "prixReduit": p.prix_reduit, "aReduction": p.a_reduction,
        "codeBarre": p.code_barre, "stock": p.stock,
    } for p in produits]
    kits = Kit.objects.filter(est_actif=True).prefetch_related("lignes__produit")
    kits_json = []
    for k in kits:
        pn = k.prix_normal
        kits_json.append({
            "id": str(k.pk), "nom": k.nom, "prixKit": k.prix_kit, "prixNormal": pn,
            "lignes": [{
                "produitId": str(l.produit_id), "nom": l.produit.nom, "quantite": l.quantite, "unite": l.produit.unite,
                "prixNormal": l.produit.prix_vente,
                # remise du kit répartie proportionnellement sur chaque produit
                "prixAjuste": round(l.produit.prix_vente * k.prix_kit / pn, 2) if pn > 0 else l.produit.prix_vente,
            } for l in k.lignes.all()],
        })
    clients = list(Site.objects.filter(actif=True).order_by("nom").values("id", "nom", "adresse", "zone"))
    passages = (Vente.objects.filter(client__isnull=True).exclude(client_nom="")
                .order_by("-date_vente").values_list("client_nom", "client_telephone", "client_adresse")[:300])
    vus = set()
    for nom, tel, adr in passages:
        cle = (nom.strip().lower(), tel)
        if cle not in vus:
            vus.add(cle)
            clients.append({"id": "", "nom": nom, "telephone": tel, "adresse": adr, "zone": ""})

    pf = None
    if proforma is not None:
        pf = {
            "id": proforma.pk, "numero": proforma.numero, "clientId": proforma.client_id or "",
            "clientNom": proforma.client_nom, "clientTel": proforma.client_telephone,
            "clientAdresse": proforma.client_adresse, "note": proforma.note,
            "avecLivraison": proforma.avec_livraison, "fraisLivraison": float(proforma.frais_livraison or 0),
            "adresseLivraison": proforma.adresse_livraison,
            "valideJusquAu": proforma.valide_jusqu_au.isoformat() if proforma.valide_jusqu_au else "",
            "tauxTva": float(proforma.taux_tva or 0), "tauxCa": float(proforma.taux_ca or 0),
            "lignes": [{
                "produitId": str(l.produit_id), "quantite": l.quantite, "prix": float(l.prix_unitaire),
                "kitId": str(l.kit_id or ""), "kitGroupe": l.kit_groupe, "kitNom": l.kit_nom_snapshot,
            } for l in proforma.lignes.all()],
        }

    if vente is not None:
        pf = {
            "id": vente.pk, "numero": vente.numero, "modification": True, "clientId": vente.client_id or "",
            "clientNom": vente.client_nom or (vente.client.nom if vente.client_id else ""),
            "clientTel": vente.client_telephone, "clientAdresse": vente.client_adresse, "note": vente.note,
            "avecLivraison": vente.avec_livraison, "fraisLivraison": float(vente.frais_livraison or 0),
            "adresseLivraison": vente.adresse_livraison,
            "dateVente": timezone.localtime(vente.date_vente).strftime("%Y-%m-%dT%H:%M"),
            "tauxTva": float(vente.taux_tva or 0), "tauxCa": float(vente.taux_ca or 0),
            "encaisse": float(vente.montant_encaisse),
            "lignes": [{
                "produitId": str(l.produit_id), "nom": l.produit.nom, "unite": l.produit.unite,
                "quantite": l.quantite, "prix": float(l.prix_unitaire),
                "promo": l.reduction_activee, "prixReduit": float(l.prix_reduit) if l.prix_reduit is not None else None,
                "kitId": str(l.kit_id or ""), "kitGroupe": l.kit_groupe, "kitNom": l.kit_nom_snapshot,
                "aLivrer": l.a_livrer,
            } for l in vente.lignes.select_related("produit")],
        }

    debut, fin = _bornes_jour(timezone.localdate())
    du_jour = list(_ventes_avec_lignes().filter(date_vente__gte=debut, date_vente__lt=fin, statut=Vente.VALIDEE))
    return {
        "page": "caisse", "proforma": proforma, "vente_modif": vente,
        "produits": produits, "kits": kits,
        "donnees_caisse": {"produits": produits_json, "kits": kits_json, "clients": clients, "proforma": pf},
        "jour": _resume(du_jour, debut, fin), "dernieres_ventes": du_jour[:5],
    }


@role_requis(*VENTES)
def caisse(request):
    proforma = vente_modif = None
    vid = request.POST.get("vente_id") or request.GET.get("vente")
    if vid:
        vente_modif = Vente.objects.filter(pk=vid).exclude(statut=Vente.ANNULEE).first()
        if vente_modif is None:
            messages.error(request, "Cette vente n'existe pas ou a été annulée : elle ne peut pas être modifiée.")
            return redirect("vente_list")
    pid = request.POST.get("proforma_id") or request.GET.get("proforma")
    if pid:
        proforma = Proforma.objects.filter(pk=pid, statut=Proforma.EN_COURS).first()
        if proforma is None:
            messages.error(request, "Cette proforma n'existe pas ou n'est plus modifiable.")

    if request.method == "POST":
        lignes = _lignes_du_panier(request)
        client = client_depuis_saisie(request.POST.get("client_id"), request.POST.get("client_nom", ""),
                                      request.POST.get("client_telephone", ""))
        commun = {
            "client": client,
            "client_nom": request.POST.get("client_nom", "").strip(),
            "client_telephone": request.POST.get("client_telephone", "").strip(),
            "client_adresse": request.POST.get("client_adresse", "").strip(),
            "note": request.POST.get("note", "").strip(),
            "avec_livraison": request.POST.get("avec_livraison") == "on",
            "frais_livraison": decimal_ou(request.POST.get("frais_livraison")),
            "adresse_livraison": request.POST.get("adresse_livraison", "").strip(),
            "taux_tva": request.POST.get("taux_tva"), "taux_ca": request.POST.get("taux_ca"),
        }
        try:
            if vente_modif is not None:
                date_vente = None
                try:
                    date_vente = timezone.make_aware(datetime.strptime(request.POST.get("date_vente", ""), "%Y-%m-%dT%H:%M"))
                except ValueError:
                    pass
                vente, trop = modifier_vente(vente_modif, lignes, request.user, motif=request.POST.get("motif", ""),
                                             date=date_vente, **commun)
                messages.success(request, f"{vente.numero} modifiée — nouveau total {vente.total_ttc:,.0f} FCFA."
                                 .replace(",", " ") + (f" Reste à encaisser : {vente.reste_a_payer:,.0f} FCFA.".replace(",", " ")
                                                       if vente.reste_a_payer else ""))
                if trop:
                    messages.warning(request, f"Le client a déjà payé {trop:,.0f} FCFA de plus que le nouveau total : "
                                              "à lui rendre.".replace(",", " "))
                return redirect("vente_detail", pk=vente.pk)
            if request.POST.get("action") == "proforma":
                valide = None
                try:
                    valide = datetime.strptime(request.POST.get("valide_jusqu_au", ""), "%Y-%m-%d").date()
                except ValueError:
                    pass
                pf = enregistrer_proforma(lignes, request.user, proforma=proforma, valide_jusqu_au=valide, **commun)
                messages.success(request, f"Proforma {pf.numero} {'mise à jour' if proforma else 'créée'} — "
                                          f"total {pf.total_net:,.0f} FCFA. Le stock n'a pas bougé.".replace(",", " "))
                return redirect("proforma_detail", pk=pf.pk)

            date_vente = timezone.now()
            brut = request.POST.get("date_vente", "").strip()
            if brut:
                try:
                    date_vente = timezone.make_aware(datetime.strptime(brut, "%Y-%m-%dT%H:%M"))
                except ValueError:
                    messages.warning(request, "Date de vente invalide : la date et l'heure actuelles ont été utilisées.")
            vente = creer_vente(lignes, request.user, date=date_vente,
                                statut_paiement=request.POST.get("statut_paiement", Vente.PAYE),
                                montant_avance=request.POST.get("montant_avance"), **commun)
        except VenteError as e:
            messages.error(request, str(e))
            return render(request, "logistique/ventes/caisse.html", _contexte_caisse(proforma, vente_modif))

        if vente.statut_paiement != Vente.PAYE:
            messages.info(request, f"{vente.numero} : {vente.get_statut_paiement_display().lower()} — "
                                   f"reste à payer {vente.reste_a_payer:,.0f} FCFA.".replace(",", " "))
        if vente.a_articles_en_attente:
            messages.warning(request, f"{vente.numero} enregistrée. Un ou plusieurs articles restent à livrer au client.")
        else:
            messages.success(request, f"{vente.numero} enregistrée — total {vente.total_ttc:,.0f} FCFA".replace(",", " ")
                             + (f" + livraison {vente.frais_livraison:,.0f} FCFA".replace(",", " ")
                                if vente.avec_livraison else "") + ".")
        return redirect(f"{reverse('vente_ticket', args=[vente.pk])}?autoprint=1")

    return render(request, "logistique/ventes/caisse.html", _contexte_caisse(proforma, vente_modif))


# ── Documents ───────────────────────────────────────────────────────────────

def _vente(pk):
    return get_object_or_404(_ventes_avec_lignes(), pk=pk)


@role_requis(*VENTES)
def vente_ticket(request, pk):
    """
    Ticket de caisse thermique (rouleau 58 mm), repris tel quel d'INHPE :
    - navigateur : impression @page 50 mm avec 2 mm de marge à gauche (le bord gauche n'est plus coupé) ;
    - appli Android (WebView avec window.AndroidPrinter) : texte brut de 32 caractères envoyé à l'imprimante
      USB / Bluetooth ;
    - ?autoprint=1 : imprime tout seul puis revient à la caisse.
    """
    vente = _vente(pk)
    return render(request, "logistique/ventes/ticket.html", {
        "vente": vente, "lignes_affichage": vente.lignes_affichage, "entreprise": _infos_entreprise(),
    })


def _contexte_facture(vente):
    return {"vente": vente, "lignes": vente.lignes_affichage, "entreprise": _infos_entreprise(),
            "total_net": vente.montant_client}


@role_requis(*VENTES)
def vente_facture(request, pk):
    vente = _vente(pk)
    return render(request, "logistique/ventes/facture.html", {**_contexte_facture(vente), "page": "ventes"})


@role_requis(*VENTES)
def vente_facture_pdf(request, pk):
    vente = _vente(pk)
    return exports.pdf_response("logistique/pdf/facture_vente.html", {**_contexte_facture(vente), "logo_doc": _logo_pdf()},
                                f"Facture_{vente.numero}.pdf", request, telecharger=request.GET.get("voir") != "1")


@role_requis(*VENTES)
def vente_bon_livraison_pdf(request, pk):
    """Bon de livraison : chaque produit et sa quantité, sans prix (les produits d'un kit un par un)."""
    vente = _vente(pk)
    lignes = [{"nom": l.produit.nom, "reference": l.produit.reference, "unite": l.produit.unite,
               "quantite": l.quantite, "kit": l.kit_nom_snapshot, "en_attente": l.a_livrer and not l.livre}
              for l in vente.lignes.all()]
    return exports.pdf_response("logistique/pdf/bon_livraison_vente.html", {
        "vente": vente, "lignes": lignes, "nb_articles": sum(l["quantite"] for l in lignes),
        "entreprise": _infos_entreprise(), "logo_doc": _logo_pdf(),
    }, f"Bon_livraison_{vente.numero}.pdf", request, telecharger=request.GET.get("voir") != "1")


# ── Liste, détail, encaissement, annulation ─────────────────────────────────

def _fenetre(mode):
    aujourd_hui = timezone.localdate()
    if mode == "jour":
        return _bornes_jour(aujourd_hui) + (f"{JOURS[aujourd_hui.weekday()]} {aujourd_hui:%d/%m/%Y}",)
    if mode == "semaine":
        lundi = aujourd_hui - timedelta(days=aujourd_hui.weekday())
        debut, _ = _bornes_jour(lundi)
        return debut, debut + timedelta(days=7), f"Semaine du {lundi:%d/%m} au {lundi + timedelta(days=6):%d/%m/%Y}"
    if mode == "mois":
        premier = aujourd_hui.replace(day=1)
        debut, _ = _bornes_jour(premier)
        suivant, _ = _bornes_jour((premier + timedelta(days=32)).replace(day=1))
        return debut, suivant, f"{MOIS[premier.month].capitalize()} {premier.year}"
    return None, None, ""


def _ventes_filtrees(request):
    mode = request.GET.get("mode", "all")
    ventes = _ventes_avec_lignes()
    debut, fin, libelle = _fenetre(mode)
    if debut:
        ventes = ventes.filter(date_vente__gte=debut, date_vente__lt=fin)
    f = {k: request.GET.get(k, "").strip() for k in ("q", "statut", "paiement", "livraison", "du", "au", "client")}
    if f["q"]:
        q = f["q"].upper().replace("VTE-", "")
        ventes = ventes.filter(Q(client_nom__icontains=f["q"]) | Q(client_telephone__icontains=f["q"])
                               | Q(client__nom__icontains=f["q"]) | Q(lignes__produit__nom__icontains=f["q"])
                               | Q(note__icontains=f["q"]) | Q(pk=int(q) if q.isdigit() else -1)).distinct()
    if f["statut"]:
        ventes = ventes.filter(statut=f["statut"])
    elif mode == "all":
        ventes = ventes.exclude(statut=Vente.ANNULEE)  # les demandes d'annulation restent visibles (badge)  # les annulées restent visibles via le filtre Statut
    if f["paiement"] in dict(Vente.STATUTS_PAIEMENT):
        ventes = ventes.filter(statut_paiement=f["paiement"])
    elif f["paiement"] == "a_encaisser":
        ventes = ventes.filter(statut_paiement__in=[Vente.NON_PAYE, Vente.AVANCE])
    if f["livraison"] in ("0", "1"):
        ventes = ventes.filter(avec_livraison=f["livraison"] == "1")
    if f["client"].isdigit():
        ventes = ventes.filter(client_id=int(f["client"]))
    for cle, op in (("du", "gte"), ("au", "lt")):
        if f[cle]:
            try:
                d = datetime.strptime(f[cle], "%Y-%m-%d").date() + timedelta(days=1 if cle == "au" else 0)
                ventes = ventes.filter(**{f"date_vente__{op}": _bornes_jour(d)[0]})
            except ValueError:
                pass
    return mode, ventes, f, libelle, debut, fin


@role_requis(*VENTES)
def vente_list(request):
    mode, ventes, f, libelle, debut, fin = _ventes_filtrees(request)
    ventes = list(ventes)
    tri = request.GET.get("tri", "recent")
    if tri == "montant":
        ventes.sort(key=lambda v: v.total_ttc, reverse=True)
    elif tri == "ancien":
        ventes.sort(key=lambda v: v.date_vente)
    return render(request, "logistique/ventes/vente_list.html", {
        "page": "ventes", "ventes": ventes[:300], "nb_total": len(ventes), "mode": mode, "f": f, "tri": tri,
        "libelle": libelle, "resume": _resume(ventes, debut, fin) if debut else _resume(ventes),
        "clients": Site.objects.filter(actif=True).order_by("nom"),
        "query": request.GET.urlencode(),
    })


@role_requis(*VENTES)
def vente_detail(request, pk):
    vente = _vente(pk)
    est_admin = role_de(request.user) == SUPER_ADMIN
    return render(request, "logistique/ventes/vente_detail.html", {
        "page": "ventes", "vente": vente, "lignes": vente.lignes.all(),
        "versions": vente.versions.select_related("modifie_par") if est_admin else None,
        "encaissements": vente.encaissements.all(), "mouvements": vente.mouvements.select_related("produit"),
    })


def _retour(request, defaut):
    suivant = request.POST.get("next", "")
    if suivant and url_has_allowed_host_and_scheme(suivant, allowed_hosts={request.get_host()}):
        return redirect(suivant)
    return redirect(defaut)


@require_POST
@role_requis(*VENTES)
def vente_encaisser(request, pk):
    vente = get_object_or_404(Vente, pk=pk)
    montant = vente.reste_a_payer if request.POST.get("tout") == "1" else request.POST.get("montant")
    try:
        vente, recu = encaisser(vente, montant)
        if vente.statut_paiement == Vente.PAYE:
            messages.success(request, f"{vente.numero} soldée ({recu:,.0f} FCFA encaissés).".replace(",", " "))
        else:
            messages.success(request, f"{recu:,.0f} FCFA encaissés — reste {vente.reste_a_payer:,.0f} FCFA."
                             .replace(",", " "))
    except VenteError as e:
        messages.error(request, str(e))
    return _retour(request, reverse("vente_detail", args=[pk]))


@require_POST
@role_requis(*VENTES)
def ligne_vente_livrer(request, pk):
    ligne = get_object_or_404(LigneVente, pk=pk)
    try:
        livrer_ligne(ligne)
        messages.success(request, f"{ligne.produit.nom} marqué comme remis au client.")
    except VenteError as e:
        messages.error(request, str(e))
    return redirect("vente_detail", pk=ligne.vente_id)


def _prevenir(vente, evenement):
    from . import notifications as notif
    from .emails import envoyer_email_annulation_vente
    transaction.on_commit(lambda: envoyer_email_annulation_vente(vente.pk, evenement))
    if evenement == "demande":
        from .permissions import SUPER_ADMIN as SA
        from django.contrib.auth import get_user_model
        from django.db.models import Q as Q_
        ids = list(get_user_model().objects.filter(Q_(is_superuser=True) | Q_(profil__role=SA), is_active=True)
                   .values_list("pk", flat=True))
        notif.notifier(ids, f"Annulation à valider — {vente.numero}", vente.motif_annulation[:120],
                       reverse("vente_detail", args=[vente.pk]))


@require_POST
@role_requis(SUPER_ADMIN)
def vente_annuler(request, pk):
    """Super admin : annule directement, ou valide la demande d'annulation."""
    vente = get_object_or_404(Vente, pk=pk)
    validation = vente.statut == Vente.EN_ANNULATION
    try:
        annuler_vente(vente, request.user, request.POST.get("motif", ""))
        _prevenir(vente, "validee")
        messages.success(request, f"{vente.numero} annulée{' (demande validée)' if validation else ''} — les produits "
                                  "sont revenus en stock. Les adresses de notification sont prévenues par email.")
    except VenteError as e:
        messages.error(request, str(e))
    return _retour(request, reverse("vente_detail", args=[pk]))


@require_POST
@role_requis(*VENTES)
def vente_demander_annulation(request, pk):
    vente = get_object_or_404(Vente, pk=pk)
    try:
        demander_annulation(vente, request.user, request.POST.get("motif", ""))
        _prevenir(vente, "demande")
        messages.success(request, f"Demande d'annulation de {vente.numero} envoyée au super admin. "
                                  "En attendant, la vente ne compte plus dans les totaux.")
    except VenteError as e:
        messages.error(request, str(e))
    return redirect("vente_detail", pk=pk)


@require_POST
@role_requis(SUPER_ADMIN)
def vente_refuser_annulation(request, pk):
    vente = get_object_or_404(Vente, pk=pk)
    try:
        refuser_annulation(vente, request.user, request.POST.get("reponse", ""))
        _prevenir(vente, "refusee")
        messages.success(request, f"Annulation de {vente.numero} refusée : la vente reste valable.")
    except VenteError as e:
        messages.error(request, str(e))
    return redirect("vente_detail", pk=pk)


@role_requis(SUPER_ADMIN)
def adresses_notification(request):
    """Super admin : les adresses email prévenues des annulations de ventes (au moins 4 recommandées)."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email
    if request.method == "POST":
        if request.POST.get("supprimer", "").isdigit():
            AdresseNotification.objects.filter(pk=int(request.POST["supprimer"])).delete()
            messages.success(request, "Adresse retirée.")
        elif request.POST.get("basculer", "").isdigit():
            a = AdresseNotification.objects.filter(pk=int(request.POST["basculer"])).first()
            if a:
                a.active = not a.active
                a.save(update_fields=["active"])
        else:
            ajoutees, erreurs = 0, []
            for email, nom in zip(request.POST.getlist("email"), request.POST.getlist("nom")):
                email = email.strip().lower()
                if not email:
                    continue
                try:
                    validate_email(email)
                except ValidationError:
                    erreurs.append(email)
                    continue
                _, cree = AdresseNotification.objects.get_or_create(email=email, defaults={"nom": nom.strip()[:100]})
                ajoutees += cree
            if ajoutees:
                messages.success(request, f"{ajoutees} adresse{'s' if ajoutees > 1 else ''} ajoutée{'s' if ajoutees > 1 else ''}.")
            if erreurs:
                messages.error(request, "Adresse(s) invalide(s) : " + ", ".join(erreurs))
        return redirect("adresses_notification")
    adresses = list(AdresseNotification.objects.all())
    from .emails import _emails_super_admins
    return render(request, "logistique/ventes/adresses_notification.html", {
        "page": "notif_emails", "adresses": adresses, "nb_actives": sum(a.active for a in adresses),
        "lignes_vides": range(max(4 - len(adresses), 1)), "super_admins": sorted(_emails_super_admins()),
    })


# ── Journal des ventes ──────────────────────────────────────────────────────

@role_requis(*VENTES)
def journal_ventes(request):
    """Ventes regroupées par jour, semaine ou mois, avec les produits les plus vendus."""
    vue = request.GET.get("vue", "jour")
    aujourd_hui = timezone.localdate()
    try:
        au = datetime.strptime(request.GET.get("au", ""), "%Y-%m-%d").date()
    except ValueError:
        au = aujourd_hui
    try:
        du = datetime.strptime(request.GET.get("du", ""), "%Y-%m-%d").date()
    except ValueError:
        du = {"jour": au - timedelta(days=29), "semaine": au - timedelta(weeks=11),
              "mois": (au.replace(day=1) - timedelta(days=330)).replace(day=1)}.get(vue, au - timedelta(days=29))
    debut, fin = _bornes_jour(du)[0], _bornes_jour(au)[1]
    ventes = list(_ventes_avec_lignes().filter(date_vente__gte=debut, date_vente__lt=fin, statut=Vente.VALIDEE)
                  .order_by("date_vente"))
    encaissements = EncaissementVente.objects.filter(vente__statut=Vente.VALIDEE, date__gte=debut, date__lt=fin)

    def cle(d):
        d = timezone.localtime(d).date() if isinstance(d, datetime) else d
        if vue == "semaine":
            lundi = d - timedelta(days=d.weekday())
            return lundi, f"Semaine du {lundi:%d/%m/%Y}"
        if vue == "mois":
            return d.replace(day=1), f"{MOIS[d.month].capitalize()} {d.year}"
        return d, f"{JOURS[d.weekday()]} {d:%d/%m/%Y}"

    groupes = OrderedDict()
    for v in ventes:
        k, lib = cle(v.date_vente)
        g = groupes.setdefault(k, {"libelle": lib, "nb": 0, "vendu": Decimal("0"), "encaisse": Decimal("0"),
                                   "livraisons": Decimal("0"), "reste": Decimal("0"), "articles": 0})
        g["nb"] += 1
        g["vendu"] += v.total_ttc
        g["livraisons"] += v.montant_livraison
        g["reste"] += v.reste_a_payer
        g["articles"] += sum(l.quantite for l in v.lignes.all())
    for e in encaissements:
        k, lib = cle(e.date)
        g = groupes.setdefault(k, {"libelle": lib, "nb": 0, "vendu": Decimal("0"), "encaisse": Decimal("0"),
                                   "livraisons": Decimal("0"), "reste": Decimal("0"), "articles": 0})
        g["encaisse"] += e.montant
    lignes = [groupes[k] for k in sorted(groupes)]

    top = {}
    for v in ventes:
        for l in v.lignes.all():
            t = top.setdefault(l.produit_id, {"nom": l.produit.nom, "unite": l.produit.unite, "qte": 0,
                                              "montant": Decimal("0")})
            t["qte"] += l.quantite
            t["montant"] += l.sous_total
    top = sorted(top.values(), key=lambda t: t["montant"], reverse=True)[:10]
    totaux = {k: sum((g[k] for g in lignes), Decimal("0")) for k in ("vendu", "encaisse", "livraisons", "reste")}
    totaux["nb"] = sum(g["nb"] for g in lignes)
    return render(request, "logistique/ventes/journal.html", {
        "page": "journal_ventes", "vue": vue, "du": du, "au": au, "lignes": lignes, "top": top, "totaux": totaux,
        "chart": {"labels": [g["libelle"] for g in lignes], "vendu": [float(g["vendu"]) for g in lignes],
                  "encaisse": [float(g["encaisse"]) for g in lignes]},
    })


@role_requis(*VENTES)
def export_ventes_excel(request):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    mode, ventes, f, libelle, debut, fin = _ventes_filtrees(request)
    ventes = list(ventes.order_by("date_vente"))
    wb = Workbook()
    ws = wb.active
    ws.title = "Ventes"
    ws["A1"] = f"Bmagik — ventes {libelle or ''}".strip()
    ws["A1"].font = Font(name="Arial", bold=True, size=14, color="4A35B8")
    titres = ["N°", "Date", "Client", "Téléphone", "Articles", "Total HT", "TVA", "C.A", "Total TTC", "Livraison",
              "Encaissé", "Reste à payer", "Paiement", "Statut", "Vendeur", "Note"]
    for i, t in enumerate(titres, start=1):
        c = ws.cell(3, i, t)
        c.font = Font(name="Arial", bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="5A44C8")
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for r, v in enumerate(ventes, start=4):
        valeurs = [v.numero, timezone.localtime(v.date_vente).replace(tzinfo=None), v.nom_client_display,
                   v.client_telephone, ", ".join(f"{l['nom']} ×{l['quantite']}" for l in v.lignes_affichage),
                   float(v.total), float(v.montant_tva), float(v.montant_ca), float(v.total_ttc),
                   float(v.montant_livraison), float(v.montant_encaisse), float(v.reste_a_payer),
                   v.get_statut_paiement_display(), v.get_statut_display(),
                   (v.vendeur.get_full_name() or v.vendeur.username) if v.vendeur else "", v.note]
        for i, val in enumerate(valeurs, start=1):
            c = ws.cell(r, i, val)
            c.font = Font(name="Arial", size=10)
            if i == 2:
                c.number_format = "dd/mm/yyyy hh:mm"
            elif 6 <= i <= 12:
                c.number_format = "#,##0"
    n = len(ventes) + 3
    if ventes:
        t = n + 1
        ws.cell(t, 1, "TOTAL (ventes validées)").font = Font(name="Arial", bold=True)
        for col in "FGHIJKL":
            c = ws[f"{col}{t}"]
            c.value = f'=SUMIF($N$4:$N${n},"Validée",{col}4:{col}{n})'  # ni annulées ni demandes d'annulation
            c.font = Font(name="Arial", bold=True)
            c.number_format = "#,##0"
    for col, w in zip("ABCDEFGHIJKLMNOP", [11, 16, 26, 14, 50, 12, 10, 10, 13, 11, 12, 13, 11, 10, 18, 30]):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A4"
    buf = io.BytesIO()
    wb.save(buf)
    r = HttpResponse(buf.getvalue(), content_type=exports.XLSX)
    r["Content-Disposition"] = f'attachment; filename="Ventes_{timezone.localdate():%Y-%m-%d}.xlsx"'
    return r


# ── Proformas ───────────────────────────────────────────────────────────────

@role_requis(*VENTES)
def proforma_list(request):
    statut = request.GET.get("statut", "")
    q = request.GET.get("q", "").strip()
    qs = Proforma.objects.select_related("client", "vente").prefetch_related("lignes__produit")
    if statut:
        qs = qs.filter(statut=statut)
    if q:
        num = q.upper().replace("PRF-", "")
        qs = qs.filter(Q(client_nom__icontains=q) | Q(client__nom__icontains=q) | Q(client_telephone__icontains=q)
                       | Q(pk=int(num) if num.isdigit() else -1))
    return render(request, "logistique/ventes/proforma_list.html", {
        "page": "proformas", "proformas": qs[:300], "statut": statut, "q": q, "statuts": Proforma.STATUTS})


def _contexte_proforma(pf):
    return {"proforma": pf, "lignes": pf.lignes_affichage, "entreprise": _infos_entreprise()}


@role_requis(*VENTES)
def proforma_detail(request, pk):
    pf = get_object_or_404(Proforma.objects.prefetch_related("lignes__produit", "lignes__kit"), pk=pk)
    return render(request, "logistique/ventes/proforma_detail.html", {**_contexte_proforma(pf), "page": "proformas"})


@role_requis(*VENTES)
def proforma_pdf(request, pk):
    pf = get_object_or_404(Proforma.objects.prefetch_related("lignes__produit", "lignes__kit"), pk=pk)
    return exports.pdf_response("logistique/pdf/proforma.html", {**_contexte_proforma(pf), "logo_doc": _logo_pdf()},
                                f"Proforma_{pf.numero}.pdf",
                                request, telecharger=request.GET.get("voir") != "1")


@require_POST
@role_requis(*VENTES)
def proforma_convertir(request, pk):
    pf = get_object_or_404(Proforma, pk=pk)
    try:
        vente = convertir_proforma(pf, request.user, request.POST.get("statut_paiement", Vente.PAYE),
                                   request.POST.get("montant_avance"))
    except VenteError as e:
        messages.error(request, str(e))
        return redirect("proforma_detail", pk=pk)
    messages.success(request, f"Proforma {pf.numero} convertie en vente {vente.numero} — le stock a été mis à jour.")
    if vente.a_articles_en_attente:
        messages.warning(request, "Certains articles étaient en rupture : ils sont marqués « à livrer plus tard ».")
    return redirect("vente_detail", pk=vente.pk)


@require_POST
@role_requis(*GESTION)
def proforma_annuler(request, pk):
    pf = get_object_or_404(Proforma, pk=pk)
    if pf.statut != Proforma.EN_COURS:
        messages.error(request, "Cette proforma n'est plus en cours.")
    else:
        pf.statut = Proforma.ANNULEE
        pf.save(update_fields=["statut"])
        messages.success(request, f"Proforma {pf.numero} annulée.")
    return redirect("proforma_detail", pk=pk)


# ── Kits promotionnels ──────────────────────────────────────────────────────

@role_requis(*GESTION)
def kit_list(request):
    kits = Kit.objects.prefetch_related("lignes__produit")
    return render(request, "logistique/ventes/kit_list.html", {"page": "kits", "kits": kits})


def _enregistrer_kit(request, kit):
    nom = request.POST.get("nom", "").strip()
    prix = decimal_ou(request.POST.get("prix_kit"))
    lignes = {}
    for pid, q in zip(request.POST.getlist("produit"), request.POST.getlist("quantite")):
        if pid.isdigit():
            try:
                qte = int(q)
            except ValueError:
                qte = 0
            if qte > 0:
                lignes[int(pid)] = lignes.get(int(pid), 0) + qte
    erreurs = []
    if not nom:
        erreurs.append("Donnez un nom au kit.")
    if prix <= 0:
        erreurs.append("Indiquez le prix du kit.")
    if len(lignes) < 1:
        erreurs.append("Ajoutez au moins un produit au kit.")
    if erreurs:
        return erreurs
    with transaction.atomic():
        kit.nom, kit.prix_kit = nom, int(prix)
        kit.description = request.POST.get("description", "").strip()
        kit.est_actif = request.POST.get("est_actif") == "on"
        kit.save()
        kit.lignes.all().delete()
        for pid, qte in lignes.items():
            LigneKit.objects.create(kit=kit, produit_id=pid, quantite=qte)
    return []


@role_requis(*GESTION)
def kit_form(request, pk=None):
    kit = get_object_or_404(Kit, pk=pk) if pk else Kit(est_actif=True)
    erreurs = []
    if request.method == "POST":
        erreurs = _enregistrer_kit(request, kit)
        if not erreurs:
            messages.success(request, f"Kit « {kit.nom} » enregistré.")
            return redirect("kit_list")
    produits = Produit.objects.filter(actif=True, est_vendable=True).order_by("nom")
    lignes = ([{"produit": int(p), "quantite": q} for p, q in zip(request.POST.getlist("produit"),
                                                                 request.POST.getlist("quantite")) if p.isdigit()]
              if request.method == "POST" else
              [{"produit": l.produit_id, "quantite": l.quantite} for l in kit.lignes.all()] if kit.pk else [])
    return render(request, "logistique/ventes/kit_form.html", {
        "page": "kits", "kit": kit, "erreurs": erreurs,
        "produits_json": json.dumps([{"id": p.pk, "nom": p.nom, "prix": p.prix_vente, "unite": p.unite}
                                     for p in produits], ensure_ascii=False),
        "lignes_json": json.dumps(lignes),
    })


@require_POST
@role_requis(*GESTION)
def kit_dupliquer(request, pk):
    kit = get_object_or_404(Kit, pk=pk)
    with transaction.atomic():
        copie = Kit.objects.create(nom=f"{kit.nom} (copie)", description=kit.description, prix_kit=kit.prix_kit,
                                   est_actif=False)
        for l in kit.lignes.all():
            LigneKit.objects.create(kit=copie, produit=l.produit, quantite=l.quantite)
    messages.success(request, f"Kit dupliqué : « {copie.nom} » (désactivé, à vérifier).")
    return redirect("kit_update", pk=copie.pk)


@require_POST
@role_requis(*GESTION)
def kit_supprimer(request, pk):
    kit = get_object_or_404(Kit, pk=pk)
    nom = kit.nom
    kit.delete()  # les ventes gardent le nom du kit (kit_nom_snapshot)
    messages.success(request, f"Kit « {nom} » supprimé. Les ventes passées gardent son nom.")
    return redirect("kit_list")


# ── Suivi des clients (créances) ────────────────────────────────────────────

def _cle_client(v):
    if v.client_id:
        return ("id", v.client_id)
    return ("nom", (v.client_nom or "").strip().lower(), (v.client_telephone or "").strip())


@role_requis(*GESTION)
def suivi_clients(request):
    from django.http import QueryDict
    q = request.GET.get("q", "").strip()
    filtre = request.GET.get("filtre", "doivent")
    ventes = _ventes_avec_lignes().filter(statut=Vente.VALIDEE)
    if q:
        ventes = ventes.filter(Q(client_nom__icontains=q) | Q(client_telephone__icontains=q) | Q(client__nom__icontains=q))
    clients = {}
    for v in ventes:
        k = _cle_client(v)
        c = clients.get(k)
        if c is None:
            params = QueryDict(mutable=True)
            if v.client_id:
                params["client"] = v.client_id
            else:
                params["nom"], params["tel"] = v.client_nom or "", v.client_telephone or ""
            c = clients[k] = {"nom": v.client.nom if v.client_id else (v.client_nom or "Client de passage"),
                              "telephone": v.client_telephone, "enregistre": bool(v.client_id),
                              "params": params.urlencode(), "nb_ventes": 0, "nb_impayees": 0,
                              "achete": Decimal("0"), "paye": Decimal("0"), "reste": Decimal("0"),
                              "derniere": v.date_vente, "plus_ancienne_dette": None}
        ttc, reste = v.total_ttc, v.reste_a_payer
        c["nb_ventes"] += 1
        c["achete"] += ttc
        c["paye"] += ttc - reste
        c["reste"] += reste
        c["derniere"] = max(c["derniere"], v.date_vente)
        if v.client_telephone and not c["telephone"]:
            c["telephone"] = v.client_telephone
        if reste > 0:
            c["nb_impayees"] += 1
            if c["plus_ancienne_dette"] is None or v.date_vente < c["plus_ancienne_dette"]:
                c["plus_ancienne_dette"] = v.date_vente
    liste = list(clients.values())
    maintenant = timezone.now()
    for c in liste:
        c["dette_jours"] = (maintenant - c["plus_ancienne_dette"]).days if c["plus_ancienne_dette"] else 0
    total_du = sum((c["reste"] for c in liste), Decimal("0"))
    nb_debiteurs = sum(1 for c in liste if c["reste"] > 0)
    if filtre != "tous":
        liste = sorted((c for c in liste if c["reste"] > 0), key=lambda c: c["reste"], reverse=True)
    else:
        liste.sort(key=lambda c: (-c["reste"], c["nom"].lower()))
    return render(request, "logistique/ventes/suivi_clients.html", {
        "page": "suivi_clients", "clients": liste, "q": q, "filtre": filtre, "total_du": total_du,
        "nb_debiteurs": nb_debiteurs})


@role_requis(*GESTION)
def suivi_client_detail(request):
    ventes = _ventes_avec_lignes().filter(statut=Vente.VALIDEE)
    fiche = None
    cid = request.GET.get("client", "").strip()
    if cid.isdigit():
        fiche = Site.objects.filter(pk=int(cid)).first()
        ventes = ventes.filter(client_id=int(cid))
    else:
        nom, tel = request.GET.get("nom", "").strip(), request.GET.get("tel", "").strip()
        ventes = ventes.filter(client__isnull=True, client_nom__iexact=nom, client_telephone=tel)
    ventes = list(ventes.order_by("-date_vente"))
    if not ventes and fiche is None:
        messages.info(request, "Aucune vente trouvée pour ce client.")
        return redirect("suivi_clients")
    premiere = ventes[-1] if ventes else None
    achete = sum((v.total_ttc for v in ventes), Decimal("0"))
    reste = sum((v.reste_a_payer for v in ventes), Decimal("0"))
    impayees = [v for v in ventes if v.reste_a_payer > 0]
    statut = request.GET.get("statut", "")
    affichees = impayees if statut == "impayees" else [v for v in ventes if v.reste_a_payer <= 0] \
        if statut == "payees" else ventes
    params = request.GET.copy()
    params.pop("statut", None)
    return render(request, "logistique/ventes/suivi_client_detail.html", {
        "page": "suivi_clients", "fiche": fiche,
        "nom": fiche.nom if fiche else (premiere.client_nom if premiere else "Client"),
        "telephone": next((v.client_telephone for v in ventes if v.client_telephone), ""),
        "adresse": (fiche.adresse if fiche else "") or next((v.client_adresse for v in ventes if v.client_adresse), ""),
        "ventes": affichees, "nb_ventes": len(ventes), "nb_impayees": len(impayees),
        "achete": achete, "paye": achete - reste, "reste": reste, "statut": statut, "params": params.urlencode(),
        "retour": request.get_full_path(),
    })


@role_requis(SUPER_ADMIN)
def vente_historique(request, pk):
    """Super admin : qui a modifié la vente, quand, pourquoi, et la comparaison avant / après."""
    vente = get_object_or_404(Vente, pk=pk)
    versions = list(vente.versions.select_related("modifie_par"))
    comparaisons = []
    for v in versions:
        av = {l["produit_id"]: l for l in v.avant["lignes"]}
        ap = {l["produit_id"]: l for l in v.apres["lignes"]}
        lignes = []
        for pid in list(av) + [p for p in ap if p not in av]:
            a, b = av.get(pid), ap.get(pid)
            etat = "retire" if b is None else "ajoute" if a is None else \
                "modifie" if (a["quantite"], a["prix"]) != (b["quantite"], b["prix"]) else "pareil"
            lignes.append({"produit": (a or b)["produit"], "reference": (a or b)["reference"], "avant": a, "apres": b,
                           "etat": etat})
        champs = []
        for cle, lib in [("date_vente", "Date"), ("client", "Client"), ("client_telephone", "Téléphone"),
                         ("client_adresse", "Adresse"), ("note", "Note"), ("frais_livraison", "Livraison"),
                         ("taux_tva", "TVA (%)"), ("taux_ca", "C.A (%)"), ("total_ttc", "Total"),
                         ("encaisse", "Encaissé"), ("reste", "Reste à payer"), ("paiement", "Paiement")]:
            champs.append({"libelle": lib, "avant": v.avant.get(cle), "apres": v.apres.get(cle),
                           "change": v.avant.get(cle) != v.apres.get(cle)})
        comparaisons.append({"version": v, "lignes": lignes, "champs": champs})
    return render(request, "logistique/ventes/vente_historique.html", {
        "page": "ventes", "vente": vente, "comparaisons": list(reversed(comparaisons))})
