from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect

from .models import Profil

SUPER_ADMIN = Profil.SUPER_ADMIN
MAGASINIER = Profil.MAGASINIER
CONTROLEUR = Profil.CONTROLEUR
GESTION = (SUPER_ADMIN, MAGASINIER)


def role_de(user):
    if not user or not user.is_authenticated:
        return None
    if user.is_superuser:
        return SUPER_ADMIN
    try:
        return user.profil.role
    except Profil.DoesNotExist:
        return None


def role_requis(*roles):
    def decorateur(vue):
        @login_required
        @wraps(vue)
        def enveloppe(request, *args, **kwargs):
            if role_de(request.user) not in roles:
                messages.error(request, "Vous n'avez pas accès à cette page.")
                return redirect("dashboard")
            return vue(request, *args, **kwargs)

        return enveloppe

    return decorateur


CONTROLEUR_GENERAL = Profil.CONTROLEUR_GENERAL
CONTROLEURS = (CONTROLEUR, CONTROLEUR_GENERAL)


def sites_visibles(user):
    """Sites qu'un utilisateur peut voir côté terrain.
    Contrôleur général, magasinier, super admin : tous. Sous-contrôleur : seulement les siens."""
    from .models import Site

    r = role_de(user)
    if r == CONTROLEUR:
        return Site.objects.filter(controleur=user, actif=True)
    if r is None:
        return Site.objects.none()
    return Site.objects.filter(actif=True)


def peut_receptionner(user, site):
    r = role_de(user)
    return r in (SUPER_ADMIN, CONTROLEUR_GENERAL) or (r == CONTROLEUR and site.controleur_id == user.pk)
