"""
Email envoyé dès qu'un contrôleur confirme une réception.

- Les super admins reçoivent la version AVEC les prix (valeur reçue, écart).
- Les autres (magasinier, contrôleur, emails du client) reçoivent la version SANS les prix.
"""
import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import EmailMultiAlternatives
from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse

from .models import Profil, Signalement, Sortie

logger = logging.getLogger("logistique")


def _emails_super_admins():
    User = get_user_model()
    return set(
        User.objects.filter(Q(is_superuser=True) | Q(profil__role=Profil.SUPER_ADMIN), is_active=True)
        .exclude(email="")
        .values_list("email", flat=True)
    )


def _emails_gestion():
    """Super admins + magasiniers : ceux qui doivent réagir à un signalement."""
    User = get_user_model()
    return set(
        User.objects.filter(
            Q(is_superuser=True) | Q(profil__role__in=[Profil.SUPER_ADMIN, Profil.MAGASINIER]), is_active=True
        ).exclude(email="").values_list("email", flat=True)
    )


def _envoyer(sujet, contexte, destinataires, modele="reception"):
    if not destinataires:
        return
    texte = render_to_string(f"logistique/emails/{modele}.txt", contexte)
    html = render_to_string(f"logistique/emails/{modele}.html", contexte)
    msg = EmailMultiAlternatives(sujet, texte, settings.DEFAULT_FROM_EMAIL, to=sorted(destinataires))
    msg.attach_alternative(html, "text/html")
    msg.send()


def envoyer_email_reception(sortie_id):
    try:
        sortie = (
            Sortie.objects.select_related("site", "cree_par", "recu_par")
            .prefetch_related("lignes__produit")
            .get(pk=sortie_id)
        )
        admins = _emails_super_admins()
        autres = set(sortie.site.liste_emails())
        for u in (sortie.cree_par, sortie.recu_par):
            if u and u.email:
                autres.add(u.email)
        autres -= admins

        lien = settings.SITE_URL.rstrip("/") + reverse("sortie_detail", args=[sortie.pk])
        statut = "complète" if sortie.statut == Sortie.RECUE else "partielle"
        sujet = f"[Bmagik] Réception {statut} — {sortie.site.nom} ({sortie.numero})"
        base = {"sortie": sortie, "lignes": sortie.lignes.all(), "lien": lien}

        _envoyer(sujet, {**base, "avec_prix": True}, admins)
        _envoyer(sujet, {**base, "avec_prix": False}, autres)

        Sortie.objects.filter(pk=sortie.pk).update(email_envoye=True)
        logger.info("Email de réception envoyé pour %s", sortie.numero)
    except Exception:  # un email raté ne doit jamais bloquer la réception
        logger.exception("Échec de l'envoi de l'email de réception (sortie %s)", sortie_id)


def envoyer_email_signalement(signalement_id):
    try:
        sig = Signalement.objects.select_related("site", "produit", "cree_par").get(pk=signalement_id)
        lien = settings.SITE_URL.rstrip("/") + reverse("signalement_list")
        quoi = sig.produit.nom if sig.produit else "produits"
        sujet = f"[Bmagik] {sig.get_type_display()} — {sig.site.nom} ({quoi})"
        _envoyer(sujet, {"sig": sig, "lien": lien}, _emails_gestion(), modele="signalement")
        logger.info("Email de signalement envoyé (%s)", sig.pk)
    except Exception:
        logger.exception("Échec de l'envoi de l'email de signalement %s", signalement_id)


def emails_notification():
    """Adresses réglées par le super admin (Utilisateurs & rôles → Emails de notification) + les super admins."""
    from .models import AdresseNotification
    return set(AdresseNotification.objects.filter(active=True).values_list("email", flat=True)) | _emails_super_admins()


def envoyer_email_annulation_vente(vente_id, evenement="validee"):
    """
    evenement : « demande » (un vendeur demande l'annulation, à valider), « validee » (vente annulée),
    « refusee » (la vente reste valable). Envoyé à toutes les adresses de notification.
    """
    from .models import Vente
    try:
        vente = Vente.objects.select_related("annulation_demandee_par").prefetch_related("lignes__produit").get(pk=vente_id)
        lien = settings.SITE_URL.rstrip("/") + reverse("vente_detail", args=[vente.pk])
        titres = {"demande": "Demande d'annulation à valider", "validee": "Vente annulée", "refusee": "Annulation refusée"}
        sujet = f"[Bmagik] {titres[evenement]} — {vente.numero} ({vente.nom_client_display})"
        dest = emails_notification()
        demandeur = vente.annulation_demandee_par
        if evenement != "demande" and demandeur and demandeur.email:
            dest.add(demandeur.email)
        _envoyer(sujet, {"vente": vente, "lien": lien, "evenement": evenement, "titre": titres[evenement]},
                 dest, modele="annulation_vente")
    except Exception:
        logger.exception("Échec de l'envoi de l'email d'annulation de la vente %s", vente_id)
