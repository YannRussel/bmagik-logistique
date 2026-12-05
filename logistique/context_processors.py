from .models import Signalement, Sortie, StockSite
from .permissions import avec_controleurs, CONTROLEUR, CONTROLEUR_GENERAL, CONTROLEURS, MAGASINIER, SUPER_ADMIN, role_de
from .models import DemandeAppro


def role(request):
    r = role_de(getattr(request, "user", None))
    if r is None:
        return {"role": None}
    attente = Sortie.objects.filter(statut=Sortie.EN_TRANSIT)
    sigs = Signalement.objects.filter(statut=Signalement.OUVERT)
    ctx = {
        "role": r,
        "est_super_admin": r == SUPER_ADMIN,
        "est_magasinier": r == MAGASINIER,
        "est_controleur": r in CONTROLEURS,
        "est_controleur_general": r == CONTROLEUR_GENERAL,
        "est_sous_controleur": r == CONTROLEUR,
        "peut_gerer": r in (SUPER_ADMIN, MAGASINIER),
        "est_vendeur": r == "vendeur",
        "avec_controleurs": avec_controleurs(),
    }
    demandes = DemandeAppro.objects.filter(statut=DemandeAppro.EN_ATTENTE)
    if r in CONTROLEURS:
        stocks = StockSite.objects.filter(site__actif=True, produit__actif=True)
        if r == CONTROLEUR:  # sous-contrôleur : seulement ses sites
            attente = attente.filter(site__controleur=request.user)
            sigs = sigs.filter(site__controleur=request.user)
            demandes = demandes.filter(site__controleur=request.user)
            stocks = stocks.filter(site__controleur=request.user)
        ctx["nb_alertes_site"] = sum(1 for ss in stocks.select_related("produit") if ss.statut != "ok")
    if r == SUPER_ADMIN:
        from .models import Vente
        ctx["nb_annulations"] = Vente.objects.filter(statut=Vente.EN_ANNULATION).count()
    ctx["nb_en_attente"] = attente.count()
    ctx["nb_signalements"] = sigs.count()
    ctx["nb_demandes"] = demandes.count()
    return ctx
