import csv
import json
from collections import defaultdict
from datetime import date, datetime, timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, F, IntegerField, Max, Q, Sum
from django.db.models.functions import TruncDate
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .rapport_mensuel import donnees_mois, generer_excel_mois, libelle_mois
from . import exports
from .rapport_site import donnees_site, excel_site, excel_sites
from .importation import (ErreurImport, generer_modele, generer_modele_dotations, importer_dotations,
                          importer_produits)
from .forms import AjustementForm, EntreeForm, FournisseurForm, ProduitForm, SignalementForm, SiteForm, UtilisateurForm
from . import notifications as notif
from .models import (BonEntree, Fournisseur, DemandeAppro, DotationSite, LigneEntree, LigneSortie, PushAbonnement, premier_du_mois, MouvementStock, Produit, Profil, Signalement, Site, Sortie, StockSite,
                     Utilisation)
from .permissions import (pages_controleurs, avec_controleurs, roles_disponibles, CONTROLEUR, CONTROLEUR_GENERAL, CONTROLEURS, GESTION, SUPER_ADMIN, peut_receptionner,
                          role_de, role_requis, sites_visibles)
from .services import (StockError, creer_entree, faire_inventaire, creer_demande, definir_dotation, refuser_demande, ajuster_stock, annuler_sortie, confirmer_reception, creer_sortie,
                       definir_seuil_site, entree_stock, noter_utilisation, signaler_manque, traiter_signalement)

User = get_user_model()

VALEUR = Sum(F("quantite_recue") * F("prix_unitaire"), output_field=IntegerField())
VALEUR_ENVOYEE = Sum(F("quantite_envoyee") * F("prix_unitaire"), output_field=IntegerField())
VALEUR_UTILISEE = Sum(F("quantite") * F("produit__prix_unitaire"), output_field=IntegerField())
# Coût de la liste de base : quantité mensuelle × prix actuel du produit (ne dépend d'aucune livraison)
COUT_DOTATION = Sum(F("quantite") * F("produit__prix_unitaire"), output_field=IntegerField())


# ── Outils ──────────────────────────────────────────────────────────────────

PERIODES = [("mois", "Ce mois-ci"), ("30j", "30 derniers jours"), ("annee", "Cette année"), ("tout", "Depuis le début")]


def lire_periode(request, defaut="mois"):
    """Retourne (code, libellé, date_debut, date_fin) d'après ?periode= ou ?du=&au=."""
    aujourdhui = timezone.localdate()
    du, au = request.GET.get("du"), request.GET.get("au")
    if du or au:
        try:
            debut = datetime.strptime(du, "%Y-%m-%d").date() if du else None
            fin = datetime.strptime(au, "%Y-%m-%d").date() if au else aujourdhui
            libelle = f"du {debut:%d/%m/%Y} au {fin:%d/%m/%Y}" if debut else f"jusqu'au {fin:%d/%m/%Y}"
            return "perso", libelle, debut, fin
        except ValueError:
            pass
    code = request.GET.get("periode", defaut)
    # Retour en arrière : une année entière (a2025) ou un mois précis (m2025-09)
    try:
        if code.startswith("a") and code[1:].isdigit():
            an = int(code[1:])
            return code, f"Année {an}", date(an, 1, 1), min(date(an, 12, 31), aujourdhui)
        if code.startswith("m") and len(code) == 8:
            m = datetime.strptime(code[1:], "%Y-%m").date()
            fin = (m + timedelta(days=32)).replace(day=1) - timedelta(days=1)
            return code, libelle_mois(m), m, min(fin, aujourdhui)
    except ValueError:
        pass
    debuts = {
        "mois": aujourdhui.replace(day=1),
        "30j": aujourdhui - timedelta(days=29),
        "annee": aujourdhui.replace(month=1, day=1),
        "tout": None,
    }
    if code not in debuts:
        code = defaut
    return code, dict(PERIODES)[code], debuts[code], aujourdhui


def lignes_recues(debut=None, fin=None):
    qs = LigneSortie.objects.filter(sortie__statut__in=Sortie.STATUTS_RECUS)
    if debut:
        qs = qs.filter(sortie__date_reception__date__gte=debut)
    if fin:
        qs = qs.filter(sortie__date_reception__date__lte=fin)
    return qs


def utilisations(debut=None, fin=None):
    qs = Utilisation.objects.all()
    if debut:
        qs = qs.filter(date__date__gte=debut)
    if fin:
        qs = qs.filter(date__date__lte=fin)
    return qs


def sorties_visibles(user):
    qs = Sortie.objects.select_related("site", "cree_par", "recu_par").prefetch_related("lignes__produit")
    if role_de(user) == CONTROLEUR:
        qs = qs.filter(site__controleur=user)
    return qs


def sites_du_controleur(user):
    return sites_visibles(user)


def stock_site_complet(site):
    """Tous les produits actifs avec leur quantité et seuil chez ce client (0 si jamais livré)."""
    existants = {s.produit_id: s for s in StockSite.objects.filter(site=site).select_related("produit")}
    lignes = []
    for p in Produit.objects.filter(actif=True).order_by("nom"):
        ss = existants.get(p.pk) or StockSite(site=site, produit=p, quantite=0)
        lignes.append(ss)
    return lignes


def alertes_par_site():
    """{site_id: nombre de produits sous le seuil} — seulement pour les produits déjà présents chez le client."""
    res = defaultdict(int)
    for ss in StockSite.objects.select_related("produit").filter(produit__actif=True):
        if ss.statut != "ok":
            res[ss.site_id] += 1
    return res


def nom_utilisateur(u):
    return (u.get_full_name() or u.username) if u else "—"


# ── Tableau de bord ─────────────────────────────────────────────────────────

@login_required
def dashboard(request):
    role = role_de(request.user)
    if role in CONTROLEURS:
        return redirect("reception_list")
    if role == Profil.VENDEUR:
        return redirect("caisse")
    if role is None:
        return render(request, "logistique/sans_role.html")

    code, libelle, debut, fin = lire_periode(request)
    produits = Produit.objects.filter(actif=True)
    alertes = [p for p in produits if p.statut != "ok"]
    alertes.sort(key=lambda p: (p.statut != "critique", p.stock))

    # Consommation par produit = ce que les contrôleurs ont noté comme utilisé
    conso = list(
        utilisations(debut, fin).values("produit__nom")
        .annotate(qte=Sum("quantite")).order_by("-qte")[:8]
    )

    aujourdhui = timezone.localdate()
    depart = aujourdhui - timedelta(days=29)
    par_jour = dict(
        MouvementStock.objects.filter(type=MouvementStock.SORTIE, date__date__gte=depart)
        .annotate(jour=TruncDate("date")).values("jour")
        .annotate(total=Sum("quantite")).values_list("jour", "total")
    )
    jours = [depart + timedelta(days=i) for i in range(30)]

    cout_sites = []
    if role == SUPER_ADMIN:
        cout_sites = list(
            lignes_recues(debut, fin).values("sortie__site__nom")
            .annotate(valeur=VALEUR).order_by("-valeur")[:8]
        )

    signalements = Signalement.objects.filter(statut=Signalement.OUVERT).select_related("site", "produit")
    ctx = {
        "page": "dashboard",
        "periodes": PERIODES, "periode": code, "periode_libelle": libelle,
        "stock_total": produits.aggregate(t=Sum("stock"))["t"] or 0,
        "nb_produits": produits.count(),
        "nb_alertes": len(alertes),
        "nb_attente": Sortie.objects.filter(statut=Sortie.EN_TRANSIT).count(),
        "nb_signalements": signalements.count(),
        "nb_sites_alerte": len(alertes_par_site()),
        "valeur_consommee": lignes_recues(debut, fin).aggregate(v=VALEUR)["v"] or 0,
        "alertes": alertes[:6],
        "signalements": signalements[:5],
        "demandes_attente": DemandeAppro.objects.filter(statut=DemandeAppro.EN_ATTENTE).select_related("site")
                                                 .prefetch_related("lignes")[:5],
        "nb_demandes_attente": DemandeAppro.objects.filter(statut=DemandeAppro.EN_ATTENTE).count(),
        "en_attente": sorties_visibles(request.user).filter(statut=Sortie.EN_TRANSIT)[:6],
        "chart_conso": {"labels": [c["produit__nom"] for c in conso], "values": [c["qte"] for c in conso]},
        "chart_courbe": {
            "labels": [j.strftime("%d/%m") for j in jours],
            "values": [abs(par_jour.get(j, 0) or 0) for j in jours],
        },
        "chart_sites": {
            "labels": [c["sortie__site__nom"] for c in cout_sites],
            "values": [c["valeur"] or 0 for c in cout_sites],
        },
    }
    return render(request, "logistique/dashboard.html", ctx)


# ── Stocks (magasin) ────────────────────────────────────────────────────────

@role_requis(*GESTION)
def produit_list(request):
    produits = Produit.objects.all()
    cat = request.GET.get("cat", "")
    q = request.GET.get("q", "").strip()
    if cat in dict(Produit.CATEGORIES):
        produits = produits.filter(categorie=cat)
    if q:
        produits = produits.filter(Q(nom__icontains=q) | Q(reference__icontains=q))
    produits = list(produits)
    if cat == "alertes":
        produits = [p for p in produits if p.actif and p.statut != "ok"]

    tous = Produit.objects.filter(actif=True)
    repartition = [{"nom": nom, "nb": tous.filter(categorie=code).count()} for code, nom in Produit.CATEGORIES]

    debut = timezone.localdate().replace(day=1)
    plus_sortis = (
        LigneSortie.objects.filter(sortie__date_sortie__date__gte=debut).exclude(sortie__statut=Sortie.ANNULEE)
        .values("produit__nom").annotate(qte=Sum("quantite_envoyee")).order_by("-qte")[:5]
    )
    ctx = {
        "page": "stocks",
        "produits": produits, "cat": cat, "q": q, "categories": Produit.CATEGORIES,
        "nb_produits": tous.count(),
        "stock_total": tous.aggregate(t=Sum("stock"))["t"] or 0,
        "nb_alertes": sum(1 for p in tous if p.statut != "ok"),
        "valeur_stock": sum(p.valeur_stock for p in tous),
        "repartition": repartition,
        "chart_repartition": {"labels": [r["nom"] for r in repartition], "values": [r["nb"] for r in repartition]},
        "plus_sortis": list(plus_sortis),
        "mouvements": MouvementStock.objects.select_related("produit")[:5],
    }
    return render(request, "logistique/produit_list.html", ctx)


@role_requis(*GESTION)
def produit_form(request, pk=None):
    produit = get_object_or_404(Produit, pk=pk) if pk else None
    form = ProduitForm(request.POST or None, instance=produit)
    if request.method == "POST" and form.is_valid():
        p = form.save()
        stock_initial = int(request.POST.get("stock_initial") or 0)
        if not produit and stock_initial > 0:
            entree_stock(p, stock_initial, request.user, "Stock initial")
        messages.success(request, f"Produit « {p.nom} » enregistré.")
        return redirect("produit_detail", pk=p.pk)
    return render(request, "logistique/produit_form.html", {"page": "stocks", "form": form, "produit": produit})


@role_requis(*GESTION)
def produit_detail(request, pk):
    produit = get_object_or_404(Produit, pk=pk)
    sur_sites = StockSite.objects.filter(produit=produit).select_related("site").order_by("site__nom")
    ctx = {
        "page": "stocks", "produit": produit,
        "mouvements": produit.mouvements.select_related("utilisateur", "sortie")[:50],
        "sur_sites": sur_sites,
        "ajustement_form": AjustementForm(initial={"stock_compte": produit.stock}),
    }
    return render(request, "logistique/produit_detail.html", ctx)


@role_requis(*GESTION)
def entree_create(request):
    """Bon d'entrée : un fournisseur, plusieurs produits, et éventuellement de nouveaux produits."""
    est_sa = role_de(request.user) == SUPER_ADMIN
    fournisseurs = Fournisseur.objects.filter(actif=True)
    if request.method == "POST":
        P = request.POST
        # Fournisseur existant ou créé à la volée
        fournisseur = None
        fid = P.get("fournisseur", "")
        if fid == "__nouveau__":
            nom_f = P.get("f_nom", "").strip()
            if nom_f:
                fournisseur = Fournisseur.objects.filter(nom__iexact=nom_f).first() or Fournisseur.objects.create(
                    nom=nom_f[:150], telephone=P.get("f_telephone", "").strip()[:60])
        elif fid.isdigit():
            fournisseur = Fournisseur.objects.filter(pk=fid).first()

        noms = ("produit", "mode", "quantite", "prix", "nb_lots", "taille_lot", "prix_lot", "lot_nom",
                "n_nom", "n_cat", "n_unite")
        cols = [P.getlist(k) for k in noms]
        nb = max((len(c) for c in cols), default=0)
        cols = [c + [""] * (nb - len(c)) for c in cols]
        lignes = []
        for produit, mode, qte, prix, nb_lots, taille, prix_lot, lot_nom, n_nom, n_cat, n_unite in zip(*cols):
            if not produit and not qte and not nb_lots:
                continue
            ligne = {"quantite": qte or 0, "prix": prix or None}
            if mode == "lot":
                ligne["lot"] = {"nb": nb_lots, "taille": taille, "prix": prix_lot, "nom": lot_nom}
            if produit == "__nouveau__":
                ligne["produit"] = None
                ligne["nouveau"] = {"nom": n_nom, "categorie": n_cat, "unite": n_unite}
            else:
                ligne["produit"] = produit or None
                if not produit:
                    ligne["nouveau"] = {"nom": ""}
            lignes.append(ligne)
        date_rec = None
        if P.get("date"):
            try:
                date_rec = timezone.make_aware(datetime.strptime(P["date"], "%Y-%m-%d").replace(hour=12))
            except ValueError:
                pass
        try:
            if fid == "__nouveau__" and not fournisseur:
                raise StockError("Donnez le nom du nouveau fournisseur.")
            bon = creer_entree(fournisseur, lignes, request.user, date=date_rec,
                               reference_fournisseur=P.get("reference_fournisseur", "").strip()[:80],
                               note=P.get("note", ""), maj_prix=bool(P.get("maj_prix")))
            nouveaux = sum(1 for l in bon.lignes.all() if l.nouveau_produit)
            messages.success(request, f"Entrée {bon.numero} enregistrée : {bon.lignes.count()} produit(s), "
                                      f"{bon.nb_articles} article(s)" + (f", dont {nouveaux} nouveau(x) produit(s) créé(s)." if nouveaux else "."))
            return redirect("entree_detail", pk=bon.pk)
        except (StockError, ValueError, Produit.DoesNotExist) as e:
            messages.error(request, str(e) if not isinstance(e, Produit.DoesNotExist) else "Produit introuvable.")
    prerempli = [{"produit": request.GET["produit"], "quantite": ""}] if request.GET.get("produit", "").isdigit() else []
    return render(request, "logistique/entree_form.html", {
        "page": "entrees", "fournisseurs": fournisseurs,
        "fournisseur_choisi": request.POST.get("fournisseur") or request.GET.get("fournisseur", ""),
        "produits": Produit.objects.filter(actif=True).order_by("nom"),
        "categories": Produit.CATEGORIES, "prerempli": prerempli,
        "aujourdhui": timezone.localdate().isoformat(),
    })


@role_requis(*GESTION)
def entree_list(request):
    entrees = BonEntree.objects.select_related("fournisseur", "cree_par").prefetch_related("lignes__produit")
    fid = request.GET.get("fournisseur", "")
    if fid.isdigit():
        entrees = entrees.filter(fournisseur_id=fid)
    return render(request, "logistique/entree_list.html", {
        "page": "entrees", "entrees": entrees[:200], "fournisseurs": Fournisseur.objects.all(), "fournisseur_id": fid,
    })


@role_requis(*GESTION)
def entree_detail(request, pk):
    bon = get_object_or_404(BonEntree.objects.select_related("fournisseur", "cree_par"), pk=pk)
    return render(request, "logistique/entree_detail.html", {
        "page": "entrees", "bon": bon, "lignes": bon.lignes.select_related("produit"),
    })


@role_requis(*GESTION)
def fournisseur_list(request):
    q = request.GET.get("q", "").strip()
    fournisseurs = Fournisseur.objects.annotate(nb_entrees=Count("entrees"), derniere=Max("entrees__date"))
    if q:
        fournisseurs = fournisseurs.filter(Q(nom__icontains=q) | Q(contact__icontains=q) | Q(produits_fournis__icontains=q))
    return render(request, "logistique/fournisseur_list.html", {"page": "fournisseurs", "fournisseurs": fournisseurs, "q": q})


@role_requis(*GESTION)
def fournisseur_form(request, pk=None):
    f = get_object_or_404(Fournisseur, pk=pk) if pk else None
    form = FournisseurForm(request.POST or None, instance=f)
    if request.method == "POST" and form.is_valid():
        f = form.save()
        messages.success(request, f"Fournisseur « {f.nom} » enregistré.")
        return redirect("fournisseur_detail", pk=f.pk)
    return render(request, "logistique/fournisseur_form.html", {"page": "fournisseurs", "form": form, "fournisseur": f})


@role_requis(*GESTION)
def fournisseur_detail(request, pk):
    f = get_object_or_404(Fournisseur, pk=pk)
    entrees = f.entrees.select_related("cree_par").prefetch_related("lignes__produit")
    produits = (LigneEntree.objects.filter(entree__fournisseur=f).values("produit__nom", "produit__unite")
                .annotate(qte=Sum("quantite"), n=Count("entree", distinct=True)).order_by("-qte"))
    return render(request, "logistique/fournisseur_detail.html", {
        "page": "fournisseurs", "f": f, "entrees": entrees[:50], "produits": produits,
        "total_achats": sum(e.montant for e in entrees),
    })


@role_requis(*GESTION)
def inventaire(request):
    """Comptage de tout le magasin en une seule page."""
    produits = Produit.objects.filter(actif=True).order_by("categorie", "nom")
    if request.method == "POST":
        comptages = {}
        for p in produits:
            brut = request.POST.get(f"compte_{p.pk}", "").strip()
            if brut != "":
                if not brut.isdigit():
                    messages.error(request, f"{p.nom} : « {brut} » n'est pas un nombre entier.")
                    break
                comptages[p.pk] = int(brut)
        else:
            if not comptages:
                messages.error(request, "Saisissez au moins une quantité comptée.")
            else:
                note = request.POST.get("note", "").strip() or f"Inventaire du {timezone.localdate():%d/%m/%Y}"
                modifies = faire_inventaire(comptages, request.user, note)
                messages.success(request, f"Inventaire enregistré : {len(comptages)} produit(s) comptés, "
                                          f"{len(modifies)} stock(s) corrigé(s).")
                return redirect("produit_list")
    return render(request, "logistique/inventaire.html", {"page": "stocks", "produits": produits,
                                                           "categories": dict(Produit.CATEGORIES)})


@role_requis(*GESTION)
def ajustement(request, pk):
    produit = get_object_or_404(Produit, pk=pk)
    form = AjustementForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        ajuster_stock(produit, form.cleaned_data["stock_compte"], request.user, form.cleaned_data["note"])
        messages.success(request, "Stock ajusté.")
    return redirect("produit_detail", pk=pk)


@role_requis(*GESTION)
def produit_import(request):
    """Import des produits depuis le fichier Excel rempli par les magasiniers."""
    resultat, erreurs = None, []
    if request.method == "POST":
        fichier = request.FILES.get("fichier")
        if not fichier:
            erreurs = ["Choisissez un fichier Excel (.xlsx)."]
        elif fichier.size > 5 * 1024 * 1024:
            erreurs = ["Fichier trop lourd (5 Mo maximum)."]
        else:
            try:
                resultat = importer_produits(fichier, request.user)
                messages.success(request, f"Import terminé : {len(resultat['crees'])} produit(s) créé(s), "
                                          f"{len(resultat['maj'])} mis à jour.")
            except ErreurImport as e:
                erreurs = e.erreurs
    return render(request, "logistique/produit_import.html", {
        "page": "stocks", "resultat": resultat, "erreurs": erreurs,
    })


@role_requis(*GESTION)
def modele_excel(request):
    response = HttpResponse(
        generer_modele(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="Bmagik_modele_import_produits.xlsx"'
    return response


@role_requis(*GESTION)
def dotation_import(request):
    """Import de la liste de base (dotation mensuelle) de chaque client depuis Excel."""
    resultat, erreurs = None, []
    if request.method == "POST":
        fichier = request.FILES.get("fichier")
        if not fichier:
            erreurs = ["Choisissez un fichier Excel (.xlsx)."]
        else:
            try:
                resultat = importer_dotations(fichier)
                messages.success(request, f"Liste de base importée pour {len(resultat)} client(s).")
            except ErreurImport as e:
                erreurs = e.erreurs
    return render(request, "logistique/dotation_import.html", {
        "page": "sites", "resultat": resultat, "erreurs": erreurs,
    })


@role_requis(*GESTION)
def modele_dotations(request):
    response = HttpResponse(
        generer_modele_dotations(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="Bmagik_liste_de_base_sites.xlsx"'
    return response


def _mouvements_filtres(request):
    """Mouvements filtrés par période (?periode= ou ?du=&au=), type et produit."""
    code, libelle, debut, fin = lire_periode(request, defaut="30j")
    qs = MouvementStock.objects.select_related("produit", "utilisateur", "sortie__site", "entree")
    if debut:
        qs = qs.filter(date__date__gte=debut)
    if fin:
        qs = qs.filter(date__date__lte=fin)
    t = request.GET.get("type", "")
    if t in dict(MouvementStock.TYPES):
        qs = qs.filter(type=t)
    pid = request.GET.get("produit", "")
    produit = Produit.objects.filter(pk=pid).first() if pid.isdigit() else None
    if produit:
        qs = qs.filter(produit=produit)
    sid = request.GET.get("site", "")
    site = Site.objects.filter(pk=sid).first() if sid.isdigit() else None
    if site:
        qs = qs.filter(sortie__site=site)
    return qs, {"periode": code, "periode_libelle": libelle, "type": t, "produit_id": pid, "produit": produit,
                "site_id": sid, "site": site,
                "du": request.GET.get("du", ""), "au": request.GET.get("au", "")}


@role_requis(*GESTION)
def mouvement_list(request):
    mouvements, f = _mouvements_filtres(request)
    params = request.GET.copy()
    return render(request, "logistique/mouvement_list.html", {
        "page": "mouvements", "mouvements": mouvements[:500], "nb_total": mouvements.count(),
        "types": MouvementStock.TYPES, "periodes": PERIODES,
        "produits": Produit.objects.order_by("nom"), "sites": Site.objects.order_by("nom"),
        "query": params.urlencode(), **f,
    })


@role_requis(*GESTION)
def mouvement_export(request, fmt):
    mouvements, f = _mouvements_filtres(request)
    mouvements = list(mouvements.order_by("date", "id"))
    libelle = f"Période : {f['periode_libelle']}"
    suffixe = timezone.localdate().strftime("%Y-%m-%d")
    if fmt == "xlsx":
        return exports.excel_response(exports.excel_mouvements(mouvements, libelle), f"Bmagik_mouvements_{suffixe}.xlsx")
    resume = {}
    for m in mouvements:
        d = resume.setdefault(m.produit_id, {"p": m.produit, "entree": 0, "sortie": 0, "ajustement": 0, "retour": 0})
        d[m.type] += m.quantite
    for d in resume.values():
        d["sortie"] = -d["sortie"]
        d["variation"] = d["entree"] - d["sortie"] + d["ajustement"] + d["retour"]
    return exports.pdf_response("logistique/pdf/mouvements.html", {
        "mouvements": mouvements, "periode": libelle,
        "filtre_type": dict(MouvementStock.TYPES).get(f["type"], ""),
        "filtre_produit": " · ".join(x for x in [f["produit"].nom if f["produit"] else "",
                                                  f"client {f['site'].nom}" if f["site"] else ""] if x),
        "total_entrees": sum(m.quantite for m in mouvements if m.type == MouvementStock.ENTREE),
        "total_sorties": -sum(m.quantite for m in mouvements if m.type == MouvementStock.SORTIE),
        "total_ajust": sum(m.quantite for m in mouvements if m.type in (MouvementStock.AJUSTEMENT, MouvementStock.RETOUR)),
        "resume": sorted(resume.values(), key=lambda d: d["p"].nom) if len(resume) > 1 else [],
    }, f"Bmagik_mouvements_{suffixe}.pdf", request)


@role_requis(*GESTION)
def stock_export(request, fmt):
    produits = list(Produit.objects.filter(actif=True).order_by("categorie", "nom"))
    avec_prix = role_de(request.user) == SUPER_ADMIN
    suffixe = timezone.localdate().strftime("%Y-%m-%d")
    if fmt == "xlsx":
        return exports.excel_response(exports.excel_stock(produits, avec_prix), f"Bmagik_etat_stock_{suffixe}.xlsx")
    return exports.pdf_response("logistique/pdf/stock.html", {
        "produits": produits, "avec_prix": avec_prix,
        "total_stock": sum(p.stock for p in produits), "valeur": sum(p.valeur_stock for p in produits),
        "nb_alertes": sum(1 for p in produits if p.statut != "ok"),
    }, f"Bmagik_etat_stock_{suffixe}.pdf", request)


def _periode_rapport(request):
    """?mois=AAAA-MM-01 (mois d'approvisionnement) ou ?periode= / ?du=&au= ; retourne (kwargs, libellé, query)."""
    if request.GET.get("mois"):
        mois = _lire_mois(request.GET["mois"], premier_du_mois())
        suiv = (mois + timedelta(days=32)).replace(day=1)
        return {"mois": mois, "debut": mois, "fin": suiv - timedelta(days=1)}, \
            f"Approvisionnement de {libelle_mois(mois)}", f"{mois:%Y-%m}"
    code, libelle, debut, fin = lire_periode(request, defaut="mois")
    return {"debut": debut, "fin": fin}, libelle[:1].upper() + libelle[1:], (debut or fin).strftime("%Y-%m-%d")


@login_required
def site_rapport(request, pk, fmt):
    """Rapport d'un client : PDF ou Excel."""
    role = role_de(request.user)
    if role is None:
        return redirect("dashboard")
    site = get_object_or_404(sites_visibles(request.user) if role in CONTROLEURS else Site.objects.all(), pk=pk)
    kw, libelle, suffixe = _periode_rapport(request)
    d = donnees_site(site, **kw)
    avec_prix = role == SUPER_ADMIN
    nom = "".join(c if c.isalnum() else "_" for c in site.nom)
    if fmt == "xlsx":
        return exports.excel_response(excel_site(d, libelle, avec_prix), f"Bmagik_{nom}_{suffixe}.xlsx")
    return exports.pdf_response("logistique/pdf/site.html", {
        "d": d, "libelle": libelle, "avec_prix": avec_prix, "avec_detail": True,
    }, f"Bmagik_{nom}_{suffixe}.pdf", request)


@login_required
def sites_rapport(request, fmt):
    """Tous les clients visibles, un chapitre (PDF) ou un onglet (Excel) par client."""
    role = role_de(request.user)
    if role is None:
        return redirect("dashboard")
    sites = sites_visibles(request.user).select_related("controleur").order_by("nom")
    kw, libelle, suffixe = _periode_rapport(request)
    rapports = [donnees_site(s, **kw) for s in sites]
    avec_prix = role == SUPER_ADMIN
    if fmt == "xlsx":
        return exports.excel_response(excel_sites(rapports, libelle, avec_prix), f"Bmagik_par_site_{suffixe}.xlsx")
    return exports.pdf_response("logistique/pdf/sites.html", {
        "rapports": rapports, "libelle": libelle, "avec_prix": avec_prix, "avec_detail": False,
    }, f"Bmagik_par_site_{suffixe}.pdf", request)


@login_required
def sortie_pdf(request, pk):
    sortie = get_object_or_404(sorties_visibles(request.user), pk=pk)
    return exports.pdf_response("logistique/pdf/sortie.html", {
        "sortie": sortie, "lignes": sortie.lignes.select_related("produit"),
        "avec_prix": role_de(request.user) == SUPER_ADMIN,
    }, f"Bon_livraison_{sortie.numero}.pdf", request)


@role_requis(*GESTION)
def entree_pdf(request, pk):
    bon = get_object_or_404(BonEntree.objects.select_related("fournisseur", "cree_par"), pk=pk)
    return exports.pdf_response("logistique/pdf/entree.html", {
        "bon": bon, "lignes": bon.lignes.select_related("produit"), "avec_prix": True,
    }, f"Bon_entree_{bon.numero}.pdf", request)


@login_required
@pages_controleurs
def demande_pdf(request, pk):
    d = get_object_or_404(demandes_visibles(request.user), pk=pk)
    dotation = dict(DotationSite.objects.filter(site=d.site).values_list("produit_id", "quantite"))
    lignes = list(d.lignes.select_related("produit"))
    for l in lignes:
        l.dotation = dotation.get(l.produit_id)
    return exports.pdf_response("logistique/pdf/demande.html", {"d": d, "lignes": lignes},
                                f"Demande_{d.numero}.pdf", request)


# ── Sites (vue gestion) ─────────────────────────────────────────────────────

@role_requis(*GESTION)
def site_list(request):
    code, libelle, debut, fin = lire_periode(request)
    filtre = request.GET.get("type", "")
    q = request.GET.get("q", "").strip()

    valeur_par_site = dict(
        lignes_recues(debut, fin).values("sortie__site").annotate(v=VALEUR).values_list("sortie__site", "v")
    )
    dotation_par_site = dict(
        DotationSite.objects.filter(produit__actif=True).values("site")
        .annotate(c=COUT_DOTATION).values_list("site", "c")
    )
    alertes = alertes_par_site()
    sig_ouverts = dict(
        Signalement.objects.filter(statut=Signalement.OUVERT).values("site")
        .annotate(n=Count("id")).values_list("site", "n")
    )
    sites = Site.objects.select_related("controleur").annotate(
        derniere=Max("sorties__date_reception"),
        attente=Count("sorties", filter=Q(sorties__statut=Sortie.EN_TRANSIT), distinct=True),
    )
    if filtre in dict(Site.TYPES):
        sites = sites.filter(type_site=filtre)
    if q:
        sites = sites.filter(Q(nom__icontains=q) | Q(zone__icontains=q))
    sites = list(sites)
    for s in sites:
        s.valeur = valeur_par_site.get(s.pk, 0) or 0
        s.cout_dotation = dotation_par_site.get(s.pk, 0) or 0
        s.nb_alertes = alertes.get(s.pk, 0)
        s.nb_signalements = sig_ouverts.get(s.pk, 0)
    if filtre == "alerte":
        sites = [s for s in sites if s.nb_alertes or s.nb_signalements]

    actifs = Site.objects.filter(actif=True)
    ids_actifs = set(actifs.values_list("pk", flat=True))
    total_dotation = sum(c or 0 for sid, c in dotation_par_site.items() if sid in ids_actifs)
    nb_avec_dotation = sum(1 for sid, c in dotation_par_site.items() if sid in ids_actifs and c)
    repartition = [{"nom": nom, "nb": actifs.filter(type_site=c).count()} for c, nom in Site.TYPES]
    repartition = [r for r in repartition if r["nb"]]
    classement = sorted([s for s in sites if s.valeur or s.cout_dotation],
                        key=lambda s: -max(s.valeur, s.cout_dotation))[:8]

    ctx = {
        "page": "sites",
        "sites": sites, "types": Site.TYPES, "type_site": filtre, "q": q,
        "periodes": PERIODES, "periode": code, "periode_libelle": libelle,
        "nb_sites": actifs.count(),
        "total_dotation": total_dotation,
        "moyenne_dotation": round(total_dotation / nb_avec_dotation) if nb_avec_dotation else 0,
        "nb_sites_alerte": len(set(alertes) | set(sig_ouverts)),
        "nb_livraisons": Sortie.objects.filter(statut__in=Sortie.STATUTS_RECUS,
                                               date_reception__date__gte=debut or date(2000, 1, 1)).count(),
        "nb_controleurs": actifs.exclude(controleur=None).values("controleur").distinct().count(),
        "chart_types": {"labels": [r["nom"] for r in repartition], "values": [r["nb"] for r in repartition]},
        "chart_sites": {"labels": [s.nom for s in classement], "values": [s.valeur for s in classement],
                        "dotation": [s.cout_dotation for s in classement]},
        "en_attente": Sortie.objects.filter(statut=Sortie.EN_TRANSIT).select_related("site")
                                    .prefetch_related("lignes")[:6],
    }
    return render(request, "logistique/site_list.html", ctx)


@role_requis(*GESTION)
def site_form(request, pk=None):
    site = get_object_or_404(Site, pk=pk) if pk else None
    form = SiteForm(request.POST or None, instance=site)
    if request.method == "POST" and form.is_valid():
        s = form.save()
        messages.success(request, f"Client « {s.nom} » enregistré.")
        return redirect("site_detail", pk=s.pk)
    return render(request, "logistique/site_form.html", {"page": "sites", "form": form, "site": site})


@role_requis(*GESTION)
def site_detail(request, pk):
    site = get_object_or_404(Site.objects.select_related("controleur"), pk=pk)
    code, libelle, debut, fin = lire_periode(request)

    utilise = dict(
        utilisations(debut, fin).filter(site=site).values("produit").annotate(q=Sum("quantite"))
        .values_list("produit", "q")
    )
    recu = {
        r["produit"]: r for r in lignes_recues(debut, fin).filter(sortie__site=site).values("produit")
        .annotate(qte=Sum("quantite_recue"), envoye=Sum("quantite_envoyee"), valeur=VALEUR, ve=VALEUR_ENVOYEE)
    }
    stock = stock_site_complet(site)
    dotation = dict(site.dotations.values_list("produit_id", "quantite"))
    for ss in stock:
        ss.dotation = dotation.get(ss.produit_id)
        ss.cout_dotation = (ss.dotation or 0) * ss.produit.prix_unitaire
        r = recu.get(ss.produit_id, {})
        ss.recu = r.get("qte") or 0
        ss.ecart = (r.get("envoye") or 0) - ss.recu
        ss.valeur_recue = r.get("valeur") or 0
        ss.utilise = utilise.get(ss.produit_id, 0)
    # On montre d'abord les produits présents ou en alerte
    stock.sort(key=lambda s: (0 if s.dotation else 1,
                              {"critique": 0, "alerte": 1, "ok": 2}[s.statut] if s.pk else 3, s.produit.nom))

    totaux = lignes_recues(debut, fin).filter(sortie__site=site).aggregate(valeur=VALEUR, envoyee=VALEUR_ENVOYEE)
    conso = sorted([s for s in stock if s.utilise], key=lambda s: -s.utilise)[:10]
    ctx = {
        "page": "sites", "site": site,
        "periodes": PERIODES, "periode": code, "periode_libelle": libelle,
        "stock": stock,
        "nb_alertes": sum(1 for s in stock if s.pk and s.statut != "ok"),
        "valeur_recue": totaux["valeur"] or 0,
        "valeur_ecart": (totaux["envoyee"] or 0) - (totaux["valeur"] or 0),
        "valeur_utilisee": utilisations(debut, fin).filter(site=site).aggregate(v=VALEUR_UTILISEE)["v"] or 0,
        "sorties": sorties_visibles(request.user).filter(site=site)[:20],
        "utilisations": Utilisation.objects.filter(site=site).select_related("produit", "controleur")[:15],
        "signalements": site.signalements.select_related("produit", "cree_par")[:10],
        "nb_dotation": len(dotation),
        "cout_dotation": sum(ss.cout_dotation for ss in stock),
        "demandes": site.demandes.prefetch_related("lignes")[:8],
        "chart_conso": {"labels": [s.produit.nom for s in conso], "values": [s.utilise for s in conso]},
    }
    return render(request, "logistique/site_detail.html", ctx)


@role_requis(*GESTION)
def seuils_site(request, pk):
    """Enregistre les seuils produit par produit pour un client."""
    site = get_object_or_404(Site, pk=pk)
    if request.method == "POST":
        # Liste de base (dotation mensuelle)
        dot = {}
        for p in Produit.objects.filter(actif=True):
            cle = f"dot_{p.pk}"
            if cle in request.POST:
                brut = request.POST[cle].strip()
                dot[p.pk] = int(brut) if brut.isdigit() else 0
        if dot:
            definir_dotation(site, dot)
        n = 0
        for p in Produit.objects.filter(actif=True):
            cle = f"seuil_{p.pk}"
            if cle not in request.POST:
                continue
            brut = request.POST[cle].strip()
            seuil = int(brut) if brut.isdigit() else None
            existe = StockSite.objects.filter(site=site, produit=p).first()
            if existe is None and seuil is None:
                continue
            if existe is None or existe.seuil != seuil:
                definir_seuil_site(site, p, seuil)
                n += 1
        messages.success(request, "Liste de base et seuils du client enregistrés.")
    return redirect("site_detail", pk=pk)


# ── Sorties vers les sites ──────────────────────────────────────────────────

@role_requis(*GESTION)
def sortie_list(request):
    sorties = sorties_visibles(request.user)
    statut = request.GET.get("statut", "")
    site_id = request.GET.get("site", "")
    if statut in dict(Sortie.STATUTS):
        sorties = sorties.filter(statut=statut)
    if site_id.isdigit():
        sorties = sorties.filter(site_id=site_id)
    return render(request, "logistique/sortie_list.html", {
        "page": "sorties", "sorties": sorties[:200], "statuts": Sortie.STATUTS, "statut": statut,
        "sites": Site.objects.all(), "site_id": site_id,
    })


@login_required
def reception_list(request):
    """Écran d'accueil du contrôleur : ses livraisons à confirmer."""
    role = role_de(request.user)
    if role is None:
        return redirect("dashboard")
    qs = sorties_visibles(request.user)
    ctx = {
        "page": "receptions",
        "a_confirmer": qs.filter(statut=Sortie.EN_TRANSIT).order_by("date_sortie"),
        "historique": qs.exclude(statut=Sortie.EN_TRANSIT)[:15],
    }
    if role in CONTROLEURS:
        sites = sites_du_controleur(request.user)
        ctx["mes_sites"] = sites
        ctx["alertes_site"] = [
            ss for ss in StockSite.objects.filter(site__in=sites).select_related("site", "produit")
            if ss.statut != "ok"
        ]
    return render(request, "logistique/reception_list.html", ctx)


@role_requis(*GESTION)
def sortie_create(request):
    sites = Site.objects.filter(actif=True)
    produits = Produit.objects.filter(actif=True, stock__gt=0)
    # Préremplissage depuis une demande d'approvisionnement (?demande=12) ...
    did = request.POST.get("demande") or request.GET.get("demande")
    demande = DemandeAppro.objects.filter(pk=did, statut=DemandeAppro.EN_ATTENTE).select_related("site").first() \
        if did and str(did).isdigit() else None
    # ... ou depuis des signalements (?signalement=3&signalement=4)
    sig_ids = [i for i in request.GET.getlist("signalement") + request.POST.getlist("signalement") if i.isdigit()]
    sigs = list(Signalement.objects.filter(pk__in=sig_ids, statut=Signalement.OUVERT).select_related("produit", "site"))
    if demande:
        prerempli = [{"produit": l.produit_id, "quantite": l.quantite} for l in demande.lignes.all()]
    else:
        prerempli = [{"produit": s.produit_id, "quantite": s.quantite_souhaitee or ""} for s in sigs if s.produit_id]
    mois_defaut = demande.mois if demande else premier_du_mois()
    mois = _lire_mois(request.POST.get("mois") or request.GET.get("mois"), mois_defaut)

    if request.method == "POST":
        site = Site.objects.filter(pk=request.POST.get("site"), actif=True).first()
        lignes = list(zip(request.POST.getlist("produit"), request.POST.getlist("quantite")))
        lignes = [(p, q) for p, q in lignes if p and q]
        if not site:
            messages.error(request, "Choisissez un client.")
        else:
            try:
                sortie = creer_sortie(site, lignes, request.user, request.POST.get("note", ""),
                                      signalements=[s.pk for s in sigs], demande=demande, mois=mois)
                ctrl = nom_utilisateur(site.controleur) if site.controleur else None
                messages.success(
                    request,
                    f"Sortie {sortie.numero} créée (approvisionnement de {sortie.mois:%m/%Y}). "
                    + ("Confirmez la livraison quand le client a reçu les produits." if not avec_controleurs()
                       else f"{ctrl} doit maintenant confirmer la réception." if ctrl
                       else "Le contrôleur général doit confirmer la réception."),
                )
                return redirect("sortie_detail", pk=sortie.pk)
            except (StockError, ValueError) as e:
                messages.error(request, str(e))
    site_choisi = (request.POST.get("site") or request.GET.get("site", "")
                   or (str(demande.site_id) if demande else "") or (str(sigs[0].site_id) if sigs else ""))
    return render(request, "logistique/sortie_form.html", {
        "page": "sorties", "sites": sites, "produits": produits, "site_choisi": site_choisi,
        "signalements": sigs, "demande": demande, "prerempli": prerempli,
        "mois_proposes": _mois_proposes(mois),
    })


@require_POST
@role_requis(SUPER_ADMIN)
def sortie_prix(request, pk):
    """Le super admin met ou corrige les prix d'une sortie déjà faite (ex. sorties enregistrées à 0 F)."""
    from .services import modifier_prix_sortie
    sortie = get_object_or_404(Sortie, pk=pk)
    lignes = list(sortie.lignes.select_related("produit"))
    if request.POST.get("action") == "prix_vente":
        prix = {l.pk: l.produit.prix_vente for l in lignes if not l.prix_unitaire and l.produit.prix_vente}
    else:
        prix = {}
        for l in lignes:
            brut = (request.POST.get(f"prix_{l.pk}") or "").replace(" ", "").replace("\u202f", "")
            if brut.isdigit():
                prix[l.pk] = int(brut)
    n = modifier_prix_sortie(sortie, prix, maj_prix_vente=request.POST.get("maj_prix_vente") == "on")
    if n:
        messages.success(request, f"{n} prix modifié{'s' if n > 1 else ''} sur {sortie.numero}. Le stock n'a pas bougé.")
    elif request.POST.get("action") == "prix_vente":
        messages.info(request, "Aucune ligne à 0 F n'a de prix de vente sur sa fiche produit pour l'instant.")
    else:
        messages.info(request, "Aucun prix n'a changé.")
    return redirect("sortie_detail", pk=pk)


@login_required
def sortie_detail(request, pk):
    sortie = get_object_or_404(sorties_visibles(request.user), pk=pk)
    return render(request, "logistique/sortie_detail.html", {
        "page": "receptions" if role_de(request.user) in CONTROLEURS else "sorties", "sortie": sortie,
        "lignes": sortie.lignes.select_related("produit"),
        "peut_receptionner": peut_receptionner(request.user, sortie.site),
    })


@login_required
def reception(request, pk):
    """Le contrôleur coche ce qu'il a reçu."""
    role = role_de(request.user)
    sortie = get_object_or_404(sorties_visibles(request.user), pk=pk)
    if not peut_receptionner(request.user, sortie.site):
        messages.error(request, "Seul le magasinier ou le super admin peut confirmer la livraison." if not avec_controleurs()
                       else "Seul le contrôleur de ce client (ou le contrôleur général) peut confirmer la réception.")
        return redirect("sortie_detail", pk=pk)
    if not sortie.est_en_attente:
        messages.info(request, "Cette livraison a déjà été traitée.")
        return redirect("sortie_detail", pk=pk)

    if request.method == "POST":
        recues = {}
        for ligne in sortie.lignes.all():
            if request.POST.get(f"recu_{ligne.pk}"):
                try:
                    recues[ligne.pk] = int(request.POST.get(f"qte_{ligne.pk}") or 0)
                except ValueError:
                    recues[ligne.pk] = 0
        try:
            s = confirmer_reception(sortie, request.user, recues, request.POST.get("commentaire", ""))
            msg = "Réception confirmée. Un email récapitulatif a été envoyé."
            if s.statut == Sortie.PARTIELLE:
                msg += " Le manque a été signalé au magasin."
            messages.success(request, msg)
            return redirect("sortie_detail", pk=pk)
        except StockError as e:
            messages.error(request, str(e))
    return render(request, "logistique/reception_form.html", {"page": "receptions", "sortie": sortie})


@role_requis(*GESTION)
def sortie_annuler(request, pk):
    sortie = get_object_or_404(Sortie, pk=pk)
    if request.method == "POST":
        try:
            annuler_sortie(sortie, request.user, request.POST.get("motif", ""))
            messages.success(request, f"Sortie {sortie.numero} annulée, les produits sont revenus en stock.")
        except StockError as e:
            messages.error(request, str(e))
    return redirect("sortie_detail", pk=pk)


# ── Côté contrôleur : stock du site, utilisations, signalements ─────────────

def _site_choisi(request, sites):
    sid = request.GET.get("site") or request.POST.get("site")
    site = sites.filter(pk=sid).first() if sid and str(sid).isdigit() else None
    return site or sites.first()


@login_required
@pages_controleurs
def mon_stock(request):
    role = role_de(request.user)
    if role in GESTION:
        return redirect("site_list")
    if role not in CONTROLEURS:
        return redirect("dashboard")
    sites = sites_du_controleur(request.user)
    site = _site_choisi(request, sites)
    stock = []
    if site:
        stock = list(StockSite.objects.filter(site=site, produit__actif=True).select_related("produit"))
        stock.sort(key=lambda s: ({"critique": 0, "alerte": 1, "ok": 2}[s.statut], s.produit.nom))
    return render(request, "logistique/mon_stock.html", {
        "page": "mon_stock", "sites": sites, "site": site, "stock": stock,
        "nb_alertes": sum(1 for s in stock if s.statut != "ok"),
        "utilisations": Utilisation.objects.filter(site=site).select_related("produit")[:15] if site else [],
    })


@login_required
@pages_controleurs
def utilisation_create(request):
    """Le contrôleur note ce qui a été utilisé (plusieurs produits d'un coup)."""
    role = role_de(request.user)
    if role not in CONTROLEURS:
        messages.info(request, "Les utilisations sont notées par le contrôleur du client.")
        return redirect("dashboard")
    sites = sites_du_controleur(request.user)
    site = _site_choisi(request, sites)
    if not site:
        messages.error(request, "Aucun client ne vous est affecté.")
        return redirect("reception_list")
    stock = list(StockSite.objects.filter(site=site, produit__actif=True, quantite__gt=0)
                 .select_related("produit").order_by("produit__nom"))

    if request.method == "POST":
        note = request.POST.get("note", "")
        saisies = []
        for ss in stock:
            brut = (request.POST.get(f"qte_{ss.produit_id}") or "").strip()
            if brut and brut != "0":
                saisies.append((ss.produit, brut))
        if not saisies:
            messages.error(request, "Indiquez au moins une quantité utilisée.")
        else:
            try:
                with transaction.atomic():
                    for produit, qte in saisies:
                        noter_utilisation(site, produit, int(qte), request.user, note)
                messages.success(request, f"{len(saisies)} utilisation(s) enregistrée(s) pour {site.nom}.")
                return redirect(f"{request.path}?site={site.pk}&ok=1")
            except (StockError, ValueError) as e:
                messages.error(request, str(e))
    return render(request, "logistique/utilisation_form.html", {
        "page": "utilisation", "sites": sites, "site": site, "stock": stock,
        "focus": request.GET.get("produit", ""),
        "dernieres": Utilisation.objects.filter(site=site).select_related("produit")[:8],
    })


@login_required
@pages_controleurs
def signalement_list(request):
    role = role_de(request.user)
    if role is None:
        return redirect("dashboard")
    sigs = Signalement.objects.select_related("site", "produit", "cree_par", "traite_par", "sortie")
    if role == CONTROLEUR:
        sigs = sigs.filter(site__controleur=request.user)
    statut = request.GET.get("statut", Signalement.OUVERT)
    if statut in dict(Signalement.STATUTS):
        sigs = sigs.filter(statut=statut)
    return render(request, "logistique/signalement_list.html", {
        "page": "signalements", "signalements": sigs[:200], "statut": statut, "statuts": Signalement.STATUTS,
    })


@login_required
@pages_controleurs
def signalement_create(request):
    """Ancien « signaler un manque » : c'est maintenant une demande complémentaire à plusieurs lignes."""
    from urllib.parse import urlencode
    params = {"type": DemandeAppro.COMPLEMENTAIRE}
    for k in ("site", "produit"):
        if request.GET.get(k):
            params[k] = request.GET[k]
    return redirect(reverse("demande_create") + "?" + urlencode(params))


@role_requis(*GESTION)
@pages_controleurs
def signalement_traiter(request, pk):
    sig = get_object_or_404(Signalement, pk=pk)
    if request.method == "POST":
        try:
            traiter_signalement(sig, request.user, request.POST.get("reponse", ""))
            messages.success(request, "Signalement marqué comme traité.")
        except StockError as e:
            messages.error(request, str(e))
    return redirect("signalement_list")


# ── Utilisateurs et rôles (super admin) ─────────────────────────────────────

@role_requis(SUPER_ADMIN)
def user_list(request):
    users = User.objects.select_related("profil").prefetch_related("sites_controles").order_by("-is_active", "first_name")
    role = request.GET.get("role", "")
    if role in dict(Profil.ROLES):
        users = users.filter(Q(profil__role=role) | (Q(is_superuser=True) if role == SUPER_ADMIN else Q(pk=None)))
    lignes = [{"u": u, "role": role_de(u)} for u in users]
    return render(request, "logistique/user_list.html", {
        "page": "utilisateurs", "lignes": lignes, "roles": Profil.ROLES, "role_filtre": role,
    })


@role_requis(SUPER_ADMIN)
def user_form(request, pk=None):
    instance = get_object_or_404(User, pk=pk) if pk else None
    initial = {"role": Profil.CONTROLEUR if avec_controleurs() else Profil.MAGASINIER, "is_active": True}
    if instance:
        initial = {
            "first_name": instance.first_name, "last_name": instance.last_name, "username": instance.username,
            "email": instance.email, "role": role_de(instance) or Profil.CONTROLEUR, "is_active": instance.is_active,
            "telephone": getattr(getattr(instance, "profil", None), "telephone", ""),
            "sites": list(instance.sites_controles.values_list("pk", flat=True)),
        }
    form = UtilisateurForm(request.POST or None, instance=instance, initial=initial)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        if instance == request.user and (not d["is_active"] or d["role"] != SUPER_ADMIN):
            messages.error(request, "Vous ne pouvez pas retirer votre propre accès super admin.")
        else:
            with transaction.atomic():
                u = instance or User()
                for champ in ("first_name", "last_name", "username", "email", "is_active"):
                    setattr(u, champ, d[champ])
                if d["password"]:
                    u.set_password(d["password"])
                u.is_staff = d["role"] == SUPER_ADMIN  # accès aux Paramètres
                u.save()
                Profil.objects.update_or_create(user=u, defaults={"role": d["role"], "telephone": d["telephone"]})
                choisis = d.get("sites") if d["role"] == CONTROLEUR else Site.objects.none()
                Site.objects.filter(controleur=u).exclude(pk__in=[s.pk for s in choisis]).update(controleur=None)
                Site.objects.filter(pk__in=[s.pk for s in choisis]).update(controleur=u)
            messages.success(request, f"Utilisateur « {u.get_full_name() or u.username} » enregistré.")
            return redirect("user_list")
    # Liste des sites à cocher, avec le contrôleur actuel de chacun
    if form.is_bound:
        coches = set(request.POST.getlist("sites"))
    else:
        coches = {str(pk) for pk in initial.get("sites", [])}
    sites_choix = []
    for s in Site.objects.filter(actif=True).select_related("controleur").order_by("nom"):
        autre = s.controleur if s.controleur_id and (instance is None or s.controleur_id != instance.pk) else None
        sites_choix.append({"pk": s.pk, "nom": s.nom, "zone": s.zone, "coche": str(s.pk) in coches,
                            "autre": (autre.get_full_name() or autre.username) if autre else ""})
    return render(request, "logistique/user_form.html", {"page": "utilisateurs", "form": form, "instance": instance,
                                                         "sites_choix": sites_choix})


# ── Rapports (super admin) ──────────────────────────────────────────────────

def _rapport_sites(debut, fin):
    data = list(
        lignes_recues(debut, fin).values("sortie__site", "sortie__site__nom", "sortie__site__type_site")
        .annotate(
            livraisons=Count("sortie", distinct=True),
            valeur_envoyee=VALEUR_ENVOYEE,
            valeur_recue=VALEUR,
            qte=Sum("quantite_recue"),
        ).order_by("-valeur_recue")
    )
    utilise = dict(utilisations(debut, fin).values("site").annotate(v=VALEUR_UTILISEE).values_list("site", "v"))
    types = dict(Site.TYPES)
    for d in data:
        d["valeur_ecart"] = (d["valeur_envoyee"] or 0) - (d["valeur_recue"] or 0)
        d["valeur_utilisee"] = utilise.get(d["sortie__site"], 0) or 0
        d["type"] = types.get(d["sortie__site__type_site"], "")
    return data


@role_requis(SUPER_ADMIN)
def rapport(request):
    code, libelle, debut, fin = lire_periode(request)
    data = _rapport_sites(debut, fin)
    total_recu = sum(d["valeur_recue"] or 0 for d in data)
    attente = Sortie.objects.filter(statut=Sortie.EN_TRANSIT).prefetch_related("lignes")
    par_produit = list(
        lignes_recues(debut, fin).values("produit__nom")
        .annotate(qte=Sum("quantite_recue"), valeur=VALEUR).order_by("-valeur")[:10]
    )
    ctx = {
        "page": "rapports",
        "periodes": PERIODES, "periode": code, "periode_libelle": libelle,
        "du": request.GET.get("du", ""), "au": request.GET.get("au", ""),
        "data": data, "total_recu": total_recu,
        "total_ecart": sum(d["valeur_ecart"] for d in data),
        "total_utilise": sum(d["valeur_utilisee"] for d in data),
        "valeur_en_route": sum(s.valeur_envoyee for s in attente),
        "nb_en_route": attente.count(),
        "par_produit": par_produit,
        "chart_sites": {"labels": [d["sortie__site__nom"] for d in data[:10]],
                        "recu": [d["valeur_recue"] or 0 for d in data[:10]],
                        "ecart": [d["valeur_ecart"] for d in data[:10]]},
    }
    return render(request, "logistique/rapport.html", ctx)


@role_requis(SUPER_ADMIN)
def rapport_export(request):
    code, libelle, debut, fin = lire_periode(request)
    detail = request.GET.get("detail") == "1"
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="bmagik_cout_par_site_{code}.csv"'
    response.write("﻿")  # pour qu'Excel lise bien les accents
    w = csv.writer(response, delimiter=";")
    w.writerow([f"Période : {libelle}"])
    if detail:
        w.writerow(["Client", "Produit", "Qté envoyée", "Qté reçue", "Valeur reçue (FCFA)", "Écart (FCFA)"])
        rows = (
            lignes_recues(debut, fin).values("sortie__site__nom", "produit__nom")
            .annotate(env=Sum("quantite_envoyee"), rec=Sum("quantite_recue"), v=VALEUR, ve=VALEUR_ENVOYEE)
            .order_by("sortie__site__nom", "-v")
        )
        for r in rows:
            w.writerow([r["sortie__site__nom"], r["produit__nom"], r["env"], r["rec"], r["v"] or 0,
                        (r["ve"] or 0) - (r["v"] or 0)])
    else:
        w.writerow(["Client", "Type", "Livraisons", "Articles reçus", "Valeur envoyée (FCFA)",
                    "Valeur reçue (FCFA)", "Écart / perte (FCFA)", "Valeur utilisée (FCFA)"])
        for d in _rapport_sites(debut, fin):
            w.writerow([d["sortie__site__nom"], d["type"], d["livraisons"], d["qte"], d["valeur_envoyee"] or 0,
                        d["valeur_recue"] or 0, d["valeur_ecart"], d["valeur_utilisee"]])
    return response


# ── Application installable + notifications sur le téléphone ────────────────

def manifest(request):
    from django.templatetags.static import static
    return JsonResponse({
        "name": "Bmagik",
        "short_name": "Bmagik",
        "description": "Stocks, livraisons, caisse et factures",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#5a44c8",
        "lang": "fr",
        "icons": [
            {"src": static("logistique/icones/icone-192.png") + "?v=2", "sizes": "192x192", "type": "image/png"},
            {"src": static("logistique/icones/icone-512.png") + "?v=2", "sizes": "512x512", "type": "image/png"},
            {"src": static("logistique/icones/icone-maskable-512.png") + "?v=2", "sizes": "512x512", "type": "image/png",
             "purpose": "maskable"},
        ],
    }, content_type="application/manifest+json")


@never_cache
def service_worker(request):
    response = render(request, "logistique/sw.js", content_type="application/javascript")
    response["Service-Worker-Allowed"] = "/"
    return response


@login_required
def notifications_page(request):
    role = role_de(request.user)
    if role is None:
        return redirect("dashboard")
    return render(request, "logistique/notifications.html", {
        "page": "notifications",
        "cle_publique": notif.cles_vapid()[0],
        "appareils": PushAbonnement.objects.filter(user=request.user).order_by("-cree_le"),
    })


@login_required
@require_POST
def push_abonner(request):
    try:
        d = json.loads(request.body)
        endpoint, keys = d["endpoint"], d["keys"]
        p256dh, auth = keys["p256dh"], keys["auth"]
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"ok": False, "erreur": "Abonnement invalide"}, status=400)
    if not str(endpoint).startswith("https://"):
        return JsonResponse({"ok": False, "erreur": "Adresse invalide"}, status=400)
    PushAbonnement.objects.update_or_create(endpoint=endpoint, defaults={
        "user": request.user, "p256dh": p256dh, "auth": auth,
        "appareil": request.META.get("HTTP_USER_AGENT", "")[:255],
    })
    return JsonResponse({"ok": True})


@login_required
@require_POST
def push_desabonner(request):
    try:
        endpoint = json.loads(request.body).get("endpoint", "")
    except ValueError:
        endpoint = ""
    q = PushAbonnement.objects.filter(user=request.user)
    if endpoint:
        q = q.filter(endpoint=endpoint)
    elif request.POST.get("id", "").isdigit():
        q = q.filter(pk=request.POST["id"])
    n = q.count()
    q.delete()
    if request.headers.get("Content-Type", "").startswith("application/json"):
        return JsonResponse({"ok": True, "supprimes": n})
    messages.success(request, "Appareil retiré : il ne recevra plus d'alertes.")
    return redirect("notifications")


@login_required
@require_POST
def push_test(request):
    n = notif.envoyer([request.user.pk], "🔔 Test Bmagik", "Les alertes arrivent bien sur cet appareil.",
                      url="/notifications/", tag="test", attendre=True)
    if request.headers.get("Accept", "").startswith("application/json"):
        return JsonResponse({"ok": n > 0, "appareils": n})
    if n:
        messages.success(request, f"Notification de test envoyée à {n} appareil(s).")
    else:
        messages.error(request, "Aucun appareil abonné : activez d'abord les alertes sur votre téléphone.")
    return redirect("notifications")


# ── Demandes d'approvisionnement (plusieurs produits à la fois) ─────────────

def _mois_proposes(defaut):
    """Mois proposés dans les listes : le mois dernier, celui-ci et les deux suivants."""
    base = premier_du_mois()
    res = []
    for k in (-1, 0, 1, 2):
        m, a = base.month + k, base.year
        while m < 1:
            m, a = m + 12, a - 1
        while m > 12:
            m, a = m - 12, a + 1
        d = date(a, m, 1)
        res.append((d.isoformat(), d, d == defaut))
    return res


def _lire_mois(valeur, defaut):
    try:
        return datetime.strptime(valeur, "%Y-%m-%d").date().replace(day=1)
    except (TypeError, ValueError):
        return defaut


def mois_par_defaut_demande():
    """L'approvisionnement de fin de mois sert au mois suivant (à partir du 20)."""
    aujourdhui = timezone.localdate()
    base = premier_du_mois(aujourdhui)
    if aujourdhui.day >= 20:
        return (base + timedelta(days=32)).replace(day=1)
    return base


def demandes_visibles(user):
    qs = DemandeAppro.objects.select_related("site", "cree_par", "traite_par").prefetch_related("lignes__produit", "sorties")
    if role_de(user) == CONTROLEUR:
        qs = qs.filter(site__controleur=user)
    return qs


@login_required
@pages_controleurs
def demande_list(request):
    if role_de(request.user) is None:
        return redirect("dashboard")
    qs = demandes_visibles(request.user)
    statut = request.GET.get("statut", DemandeAppro.EN_ATTENTE)
    if statut in dict(DemandeAppro.STATUTS):
        qs = qs.filter(statut=statut)
    return render(request, "logistique/demande_list.html", {
        "page": "demandes", "demandes": qs[:200], "statut": statut, "statuts": DemandeAppro.STATUTS,
    })


@login_required
@pages_controleurs
def demande_create(request):
    role = role_de(request.user)
    if role is None:
        return redirect("dashboard")
    sites = sites_du_controleur(request.user)
    if not sites.exists():
        messages.error(request, "Aucun client ne vous est attribué.")
        return redirect("reception_list")
    site = _site_choisi(request, sites)
    type_d = request.POST.get("type") or request.GET.get("type") or DemandeAppro.MENSUELLE
    if type_d not in dict(DemandeAppro.TYPES):
        type_d = DemandeAppro.MENSUELLE
    mois_defaut = mois_par_defaut_demande() if type_d == DemandeAppro.MENSUELLE else premier_du_mois()
    mois = _lire_mois(request.POST.get("mois") or request.GET.get("mois"), mois_defaut)

    if request.method == "POST":
        lignes = list(zip(request.POST.getlist("produit"), request.POST.getlist("quantite")))
        lignes = [(p, q) for p, q in lignes if p and q]
        try:
            d = creer_demande(site, lignes, request.user, type_d, mois, request.POST.get("message", ""))
            messages.success(request, f"Demande {d.numero} envoyée au magasin ({d.lignes.count()} produit(s)).")
            return redirect("demande_detail", pk=d.pk)
        except StockError as e:
            messages.error(request, str(e))

    # Pré-remplissage : liste de base du site pour la demande du mois, sinon le produit demandé
    dotations = {}
    for dsite in DotationSite.objects.filter(site__in=sites).select_related("produit"):
        if dsite.produit.actif:
            dotations.setdefault(dsite.site_id, []).append({"produit": dsite.produit_id, "quantite": dsite.quantite})
    stock_site = {}
    for ss in StockSite.objects.filter(site__in=sites):
        stock_site.setdefault(ss.site_id, {})[ss.produit_id] = ss.quantite
    produit_force = request.GET.get("produit", "")
    deja = DemandeAppro.objects.filter(site=site, mois=mois, type=DemandeAppro.MENSUELLE).exclude(
        statut=DemandeAppro.REFUSEE).first() if site else None
    return render(request, "logistique/demande_form.html", {
        "page": "demander", "sites": sites, "site": site, "type": type_d, "types": DemandeAppro.TYPES,
        "mois_proposes": _mois_proposes(mois),
        "produits": Produit.objects.filter(actif=True).order_by("nom"),
        "donnees": {"dotations": {str(k): v for k, v in dotations.items()},
                    "stock_site": {str(k): {str(p): q for p, q in v.items()} for k, v in stock_site.items()},
                    "produit_force": produit_force},
        "deja": deja,
    })


@login_required
@pages_controleurs
def demande_detail(request, pk):
    d = get_object_or_404(demandes_visibles(request.user), pk=pk)
    lignes = list(d.lignes.select_related("produit"))
    dotation = dict(DotationSite.objects.filter(site=d.site).values_list("produit_id", "quantite"))
    stock_site = dict(StockSite.objects.filter(site=d.site).values_list("produit_id", "quantite"))
    for l in lignes:
        l.dotation = dotation.get(l.produit_id)
        l.sur_site = stock_site.get(l.produit_id, 0)
        l.dispo = l.produit.stock
        l.manque = l.quantite > l.produit.stock
    return render(request, "logistique/demande_detail.html", {
        "page": "demandes" if role_de(request.user) in GESTION else "mes_demandes",
        "d": d, "lignes": lignes, "manque_stock": any(l.manque for l in lignes),
    })


@role_requis(*GESTION)
@pages_controleurs
def demande_refuser(request, pk):
    d = get_object_or_404(DemandeAppro, pk=pk)
    if request.method == "POST":
        try:
            refuser_demande(d, request.user, request.POST.get("motif", ""))
            messages.success(request, f"Demande {d.numero} refusée.")
        except StockError as e:
            messages.error(request, str(e))
    return redirect("demande_detail", pk=pk)


# ── Approvisionnements du mois (page + fichier Excel) ───────────────────────

def _mois_disponibles(n=12):
    base = premier_du_mois()
    res = []
    for k in range(-n + 2, 2):  # 10 mois passés … le mois prochain
        m, a = base.month + k, base.year
        while m < 1:
            m, a = m + 12, a - 1
        while m > 12:
            m, a = m - 12, a + 1
        res.append(date(a, m, 1))
    return list(reversed(res))


@role_requis(SUPER_ADMIN, Profil.MAGASINIER, CONTROLEUR_GENERAL)
def appro_mois(request):
    mois = _lire_mois(request.GET.get("mois"), premier_du_mois())
    lignes, detail, sorties, demandes = donnees_mois(mois)
    totaux = {k: sum(l[k] for l in lignes) for k in ("base", "cout_base", "demande", "envoye", "recu", "valeur", "nb_livraisons")}
    return render(request, "logistique/appro_mois.html", {
        "page": "appro_mois", "mois": mois, "libelle": libelle_mois(mois),
        "mois_dispo": [(m.isoformat(), libelle_mois(m), m == mois) for m in _mois_disponibles()],
        "lignes": lignes, "totaux": totaux, "nb_demandes": len(demandes),
        "sorties": sorties,
    })


@role_requis(SUPER_ADMIN, Profil.MAGASINIER, CONTROLEUR_GENERAL)
def appro_mois_pdf(request):
    mois = _lire_mois(request.GET.get("mois"), premier_du_mois())
    lignes, detail, sorties, demandes = donnees_mois(mois)
    totaux = {k: sum(l[k] for l in lignes) for k in ("base", "cout_base", "demande", "envoye", "recu", "valeur", "nb_livraisons")}
    return exports.pdf_response("logistique/pdf/mois.html", {
        "libelle": libelle_mois(mois), "lignes": lignes, "totaux": totaux, "sorties": sorties,
        "avec_prix": role_de(request.user) == SUPER_ADMIN,
    }, f"Bmagik_approvisionnements_{mois:%Y-%m}.pdf", request)


@role_requis(SUPER_ADMIN, Profil.MAGASINIER, CONTROLEUR_GENERAL)
def appro_mois_excel(request):
    mois = _lire_mois(request.GET.get("mois"), premier_du_mois())
    contenu = generer_excel_mois(mois, avec_prix=role_de(request.user) == SUPER_ADMIN)
    response = HttpResponse(contenu, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="Bmagik_approvisionnements_{mois:%Y-%m}.xlsx"'
    return response

# ── Budget de dotation : combien prévoir chaque mois, site par site ─────────

@role_requis(SUPER_ADMIN)
def budget_dotation(request):
    """Prix total à prévoir pour chaque client d'après sa liste de base, pour le mois choisi.
    Fonctionne même si rien n'a encore été livré."""
    mois = _lire_mois(request.GET.get("mois"), premier_du_mois())

    prevu = {
        site: (cout or 0, nb)
        for site, cout, nb in DotationSite.objects.filter(produit__actif=True, quantite__gt=0)
        .values("site").annotate(c=COUT_DOTATION, n=Count("id")).values_list("site", "c", "n")
    }
    envoye = dict(
        LigneSortie.objects.filter(sortie__mois=mois).exclude(sortie__statut=Sortie.ANNULEE)
        .values("sortie__site").annotate(v=VALEUR_ENVOYEE).values_list("sortie__site", "v")
    )

    lignes = []
    for s in Site.objects.filter(actif=True).order_by("nom"):
        cout, nb = prevu.get(s.pk, (0, 0))
        dej = envoye.get(s.pk, 0) or 0
        lignes.append({"site": s, "nb": nb, "prevu": cout, "envoye": dej, "reste": max(cout - dej, 0)})

    total_prevu = sum(l["prevu"] for l in lignes)
    total_envoye = sum(l["envoye"] for l in lignes)

    # Matrice produit × site : quantité et montant de chaque case, total par produit (tous sites)
    colonnes = [l["site"] for l in lignes]
    par_produit = {}
    for d in DotationSite.objects.filter(site__actif=True, produit__actif=True, quantite__gt=0).select_related("produit"):
        par_produit.setdefault(d.produit_id, {"produit": d.produit, "qte": {}})["qte"][d.site_id] = d.quantite
    matrice = []
    for p in sorted(par_produit.values(), key=lambda x: x["produit"].nom.lower()):
        pu = p["produit"].prix_unitaire
        cases = [{"qte": p["qte"].get(s.pk, 0), "cout": p["qte"].get(s.pk, 0) * pu} for s in colonnes]
        qte = sum(c["qte"] for c in cases)
        matrice.append({"produit": p["produit"], "cases": cases, "qte": qte, "pu": pu, "cout": qte * pu})

    if request.GET.get("export") == "xlsx":
        return exports.excel_response(exports.excel_budget_dotation(libelle_mois(mois), lignes, colonnes, matrice),
                                      f"Bmagik_budget_dotation_{mois:%Y-%m}.xlsx")

    return render(request, "logistique/budget_dotation.html", {
        "page": "sites", "mois": mois, "libelle": libelle_mois(mois),
        "mois_dispo": [(m.isoformat(), libelle_mois(m), m == mois) for m in _mois_disponibles()],
        "lignes": lignes, "colonnes": colonnes, "matrice": matrice,
        "total_prevu": total_prevu, "total_envoye": total_envoye,
        "total_reste": max(total_prevu - total_envoye, 0),
        "nb_sites_sans_liste": sum(1 for l in lignes if not l["nb"]),
    })