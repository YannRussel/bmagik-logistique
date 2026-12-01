"""
Connexion avec le numéro de téléphone + mot de passe.

Le numéro est comparé sans espaces ni tirets, et avec ou sans l'indicatif +242 :
« 06 123 45 67 », « 061234567 » et « +242 06 123 45 67 » donnent le même résultat.
"""
import re

from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend

from .models import Profil


def normaliser_telephone(numero):
    chiffres = re.sub(r"\D", "", numero or "")
    if chiffres.startswith("00"):
        chiffres = chiffres[2:]
    if chiffres.startswith("242") and len(chiffres) > 9:
        chiffres = chiffres[3:]
    return chiffres


class TelephoneBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        numero = normaliser_telephone(username)
        if not numero or not password or len(numero) < 6:
            return None
        profils = Profil.objects.filter(telephone=numero).select_related("user")
        if profils.count() != 1:
            # numéro inconnu ou utilisé deux fois : on refuse par sécurité
            get_user_model()().set_password(password)  # même durée de calcul, pour ne rien laisser deviner
            return None
        user = profils.first().user
        if user.check_password(password) and self.user_can_authenticate(user):
            return user
        return None
