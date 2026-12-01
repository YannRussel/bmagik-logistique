"""
Génère les clés des notifications (à faire UNE seule fois, puis à mettre sur Render).

    python manage.py cles_notifications
"""
from django.core.management.base import BaseCommand

from logistique.notifications import generer_cles


class Command(BaseCommand):
    help = "Génère les clés VAPID pour les notifications sur téléphone"

    def handle(self, *args, **opts):
        pub, priv = generer_cles()
        self.stdout.write(self.style.SUCCESS("Ajoutez ces variables d'environnement (Render → Environment) :\n"))
        self.stdout.write(f"VAPID_PUBLIC_KEY={pub}")
        self.stdout.write(f"VAPID_PRIVATE_KEY={priv}")
        self.stdout.write("VAPID_EMAIL=votre-adresse@exemple.com\n")
        self.stdout.write(self.style.WARNING(
            "Gardez toujours les mêmes clés : si vous les changez, chaque appareil devra réactiver les alertes."))
