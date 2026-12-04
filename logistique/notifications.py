"""
Notifications sur le téléphone / la tablette (Web Push).

L'appareil s'abonne une fois depuis la page « Alertes sur mon téléphone ». Ensuite, les alertes
arrivent même quand l'application est fermée, comme les notifications d'une appli classique.

Qui reçoit quoi :
  - Super admin + magasinier : signalements (manque, seuil du client atteint), stock du magasin
    qui passe sous le seuil, réceptions confirmées (surtout les incomplètes).
  - Contrôleur : nouvelle livraison envoyée vers son client, livraison annulée.

Les clés VAPID (la « signature » de l'application auprès de Google/Apple/Mozilla) viennent des
variables d'environnement VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY. En local, si elles manquent,
elles sont générées une fois et gardées dans le fichier cles_notifications.json.
"""
import base64
import json
import logging
import threading

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Profil, PushAbonnement

logger = logging.getLogger("logistique")

RANG = {"ok": 0, "alerte": 1, "critique": 2}


# ── Clés ────────────────────────────────────────────────────────────────────

def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def generer_cles():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    cle = ec.generate_private_key(ec.SECP256R1())
    privee = _b64(cle.private_numbers().private_value.to_bytes(32, "big"))
    publique = _b64(cle.public_key().public_bytes(serialization.Encoding.X962,
                                                   serialization.PublicFormat.UncompressedPoint))
    return publique, privee


_cache = {}


def cles_vapid():
    if getattr(settings, "VAPID_PUBLIC_KEY", "") and getattr(settings, "VAPID_PRIVATE_KEY", ""):
        return settings.VAPID_PUBLIC_KEY, settings.VAPID_PRIVATE_KEY
    if "cles" not in _cache:
        fichier = settings.BASE_DIR / "cles_notifications.json"
        if fichier.exists():
            d = json.loads(fichier.read_text())
        else:
            pub, priv = generer_cles()
            d = {"VAPID_PUBLIC_KEY": pub, "VAPID_PRIVATE_KEY": priv}
            fichier.write_text(json.dumps(d, indent=2))
            logger.warning("Clés de notification générées dans %s (à mettre en variables "
                           "d'environnement en production).", fichier)
        _cache["cles"] = (d["VAPID_PUBLIC_KEY"], d["VAPID_PRIVATE_KEY"])
    return _cache["cles"]


# ── Destinataires ───────────────────────────────────────────────────────────

def ids_gestion():
    User = get_user_model()
    return list(User.objects.filter(
        Q(is_superuser=True) | Q(profil__role__in=[Profil.SUPER_ADMIN, Profil.MAGASINIER]), is_active=True
    ).values_list("pk", flat=True))


def ids_controleurs_site(site):
    """Le sous-contrôleur du client + tous les contrôleurs généraux."""
    User = get_user_model()
    ids = set(User.objects.filter(profil__role=Profil.CONTROLEUR_GENERAL, is_active=True).values_list("pk", flat=True))
    if site.controleur_id:
        ids.add(site.controleur_id)
    return list(ids)


# ── Envoi ───────────────────────────────────────────────────────────────────

def _envoyer_maintenant(abonnements, payload):
    from pywebpush import WebPushException, webpush

    _, privee = cles_vapid()
    claims = {"sub": f"mailto:{getattr(settings, 'VAPID_EMAIL', '') or 'admin@bmagik.local'}"}
    for ab in abonnements:
        try:
            webpush(
                subscription_info={"endpoint": ab.endpoint, "keys": {"p256dh": ab.p256dh, "auth": ab.auth}},
                data=payload, vapid_private_key=privee, vapid_claims=dict(claims), ttl=86400,
            )
            PushAbonnement.objects.filter(pk=ab.pk).update(dernier_envoi=timezone.now())
        except WebPushException as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (404, 410):  # l'appareil s'est désabonné ou l'appli a été désinstallée
                PushAbonnement.objects.filter(pk=ab.pk).delete()
            else:
                logger.warning("Notification non envoyée (%s) : %s", code, e)
        except Exception:
            logger.exception("Erreur d'envoi de notification")


def envoyer(user_ids, titre, message, url="/", tag=None, attendre=False):
    """Envoie tout de suite (dans un fil séparé pour ne pas ralentir la page)."""
    abonnements = list(PushAbonnement.objects.filter(user_id__in=set(user_ids), user__is_active=True))
    if not abonnements:
        return 0
    payload = json.dumps({"title": titre, "body": message, "url": url, "tag": tag or url})
    if attendre or getattr(settings, "PUSH_SYNCHRONE", False):
        _envoyer_maintenant(abonnements, payload)
    else:
        threading.Thread(target=_envoyer_maintenant, args=(abonnements, payload), daemon=True).start()
    return len(abonnements)


def notifier(user_ids_ou_fonction, titre, message, url="/", tag=None):
    """Programme l'envoi pour quand l'opération est bien enregistrée en base."""
    def _go():
        try:
            ids = user_ids_ou_fonction() if callable(user_ids_ou_fonction) else user_ids_ou_fonction
            envoyer(ids, titre, message, url, tag)
        except Exception:
            logger.exception("Erreur lors de la préparation d'une notification")
    transaction.on_commit(_go)


# ── Les alertes métier ──────────────────────────────────────────────────────

def alerte_signalement(sig):
    from django.urls import reverse

    quoi = sig.produit.nom if sig.produit else "produits"
    titres = {"seuil": "⚠️ Seuil atteint", "manque": "📣 Manque signalé", "reception": "📦 Manque à la réception"}
    texte = f"{sig.site.nom} — {quoi}"
    if sig.quantite_souhaitee:
        texte += f" (souhaité : {sig.quantite_souhaitee})"
    if sig.message:
        texte += f"\n{sig.message[:140]}"
    notifier(ids_gestion, titres.get(sig.type, "Signalement"), texte, reverse("signalement_list"), f"sig-{sig.pk}")


def alerte_stock_magasin(produit, statut_avant):
    """Prévient quand le stock du dépôt passe sous le seuil (ou tombe en critique)."""
    from django.urls import reverse

    if RANG[produit.statut] <= RANG[statut_avant]:
        return
    if produit.statut == "critique":
        titre = "🔴 Stock critique au magasin"
    else:
        titre = "🟠 Stock bas au magasin"
    notifier(ids_gestion, titre,
             f"{produit.nom} : plus que {produit.stock} {produit.unite} (seuil {produit.seuil_alerte}).",
             reverse("produit_detail", args=[produit.pk]), f"stock-{produit.pk}")


def alerte_nouvelle_livraison(sortie):
    from django.urls import reverse

    nb = sum(l.quantite_envoyee for l in sortie.lignes.all())
    site = sortie.site
    notifier(lambda: ids_controleurs_site(site), "🚚 Livraison en route",
             f"{nb} article(s) envoyés vers {sortie.site.nom}. Confirmez la réception à l'arrivée.",
             reverse("reception", args=[sortie.pk]), f"sortie-{sortie.pk}")


def alerte_livraison_annulee(sortie):
    from django.urls import reverse

    site = sortie.site
    if True:
        notifier(lambda: ids_controleurs_site(site), "Livraison annulée",
                 f"Le bon {sortie.numero} vers {sortie.site.nom} a été annulé.",
                 reverse("sortie_detail", args=[sortie.pk]), f"sortie-{sortie.pk}")


def alerte_reception(sortie):
    from django.urls import reverse

    if sortie.statut == "partielle":
        titre = "📦 Réception incomplète"
        texte = f"{sortie.site.nom} : {sortie.nb_recus}/{sortie.nb_articles} articles reçus ({sortie.numero})."
    else:
        titre = "✅ Réception confirmée"
        texte = f"{sortie.site.nom} a bien reçu la livraison {sortie.numero}."
    notifier(ids_gestion, titre, texte, reverse("sortie_detail", args=[sortie.pk]), f"sortie-{sortie.pk}")


def alerte_demande(demande):
    from django.urls import reverse

    nb = sum(l.quantite for l in demande.lignes.all())
    nbp = demande.lignes.count()
    titre = "📋 Demande d'approvisionnement" if demande.type == "mensuelle" else "📋 Demande complémentaire"
    texte = f"{demande.site.nom} : {nbp} produit(s), {nb} article(s)."
    if demande.message:
        texte += f"\n{demande.message[:140]}"
    notifier(ids_gestion, titre, texte, reverse("demande_detail", args=[demande.pk]), f"demande-{demande.pk}")


def alerte_demande_traitee(demande):
    from django.urls import reverse

    if not demande.cree_par_id:
        return
    if demande.statut == "servie":
        titre, texte = "✅ Demande servie", f"Votre demande {demande.numero} ({demande.site.nom}) est en route."
    else:
        titre, texte = "Demande refusée", f"{demande.numero} ({demande.site.nom}) : {demande.reponse or 'voir le détail'}"
    notifier([demande.cree_par_id], titre, texte, reverse("demande_detail", args=[demande.pk]), f"demande-{demande.pk}")
