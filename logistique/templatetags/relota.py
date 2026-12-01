from datetime import timedelta

from django import template

register = template.Library()


@register.filter
def espace(valeur):
    """1245000 → 1 245 000"""
    try:
        n = int(round(float(valeur)))
    except (TypeError, ValueError):
        return valeur
    return f"{n:,}".replace(",", " ")


@register.filter
def fcfa(valeur):
    return f"{espace(valeur or 0)} FCFA"


@register.filter
def pourcent(valeur, total):
    try:
        return round(float(valeur) * 100 / float(total))
    except (TypeError, ValueError, ZeroDivisionError):
        return 0


@register.filter
def nom(user, defaut="—"):
    """Nom affiché d'un utilisateur, même s'il n'y en a pas (site sans sous-contrôleur…)."""
    if not user:
        return defaut
    return user.get_full_name() or user.username


@register.simple_tag
def periodes_passees():
    """Mois et années passés à proposer dans le sélecteur de période,
    depuis la première activité enregistrée (sortie ou mouvement de stock)."""
    from django.db.models import Min
    from django.utils import timezone

    from ..models import MouvementStock, Sortie
    from ..rapport_mensuel import libelle_mois

    aujourdhui = timezone.localdate()
    dates = [Sortie.objects.aggregate(d=Min("date_sortie"))["d"],
             MouvementStock.objects.aggregate(d=Min("date"))["d"]]
    dates = [timezone.localtime(d).date() for d in dates if d]
    debut = min(dates) if dates else aujourdhui

    mois = []
    m = aujourdhui.replace(day=1)
    while len(mois) < 36:
        m = (m - timedelta(days=1)).replace(day=1)  # mois précédent
        if m < debut.replace(day=1):
            break
        mois.append((f"m{m:%Y-%m}", libelle_mois(m)))
    annees = [(f"a{a}", f"Année {a}") for a in range(aujourdhui.year - 1, debut.year - 1, -1)]
    return {"mois": mois, "annees": annees}


@register.filter
def get_item(d, cle):
    return d.get(cle, "") if hasattr(d, "get") else ""