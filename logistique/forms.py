from django import forms
from django.contrib.auth import get_user_model

from .backends import normaliser_telephone
from .models import Fournisseur, Produit, Profil, Site

User = get_user_model()


class ProduitForm(forms.ModelForm):
    class Meta:
        model = Produit
        fields = ["reference", "nom", "categorie", "unite", "prix_unitaire", "prix_vente", "montant_reduction",
                  "est_vendable", "code_barre", "lot_nom", "lot_qte", "seuil_alerte", "seuil_site", "actif"]
        labels = {"prix_unitaire": "Prix d'achat / coût (FCFA)"}


class SiteForm(forms.ModelForm):
    class Meta:
        model = Site
        fields = ["nom", "type_site", "zone", "adresse", "controleur", "emails_notification", "actif"]
        widgets = {"emails_notification": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["controleur"].queryset = User.objects.filter(
            profil__role=Profil.CONTROLEUR, is_active=True
        ).order_by("first_name", "username")
        self.fields["controleur"].label_from_instance = lambda u: u.get_full_name() or u.username
        from .permissions import avec_controleurs
        if not avec_controleurs():
            del self.fields["controleur"]


class EntreeForm(forms.Form):
    produit = forms.ModelChoiceField(Produit.objects.filter(actif=True), label="Produit")
    quantite = forms.IntegerField(label="Quantité reçue", min_value=1)
    note = forms.CharField(label="Fournisseur / n° de bon", required=False, max_length=255)


class AjustementForm(forms.Form):
    stock_compte = forms.IntegerField(label="Stock compté", min_value=0)
    note = forms.CharField(label="Motif", required=False, max_length=255)


class SignalementForm(forms.Form):
    site = forms.ModelChoiceField(Site.objects.none(), label="Client")
    produit = forms.ModelChoiceField(Produit.objects.filter(actif=True), label="Produit qui manque",
                                     required=False, empty_label="— Plusieurs produits / autre —")
    quantite = forms.IntegerField(label="Quantité souhaitée", min_value=1, required=False)
    message = forms.CharField(label="Message", required=False,
                              widget=forms.Textarea(attrs={"rows": 3, "placeholder": "Ex. : plus de javel depuis ce matin"}))

    def __init__(self, *args, sites=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["site"].queryset = sites if sites is not None else Site.objects.filter(actif=True)


class UtilisateurForm(forms.Form):
    first_name = forms.CharField(label="Prénom", max_length=150)
    last_name = forms.CharField(label="Nom", max_length=150, required=False)
    username = forms.CharField(label="Identifiant (facultatif)", max_length=150, required=False,
                               help_text="Laisser vide : le numéro de téléphone sera utilisé")
    email = forms.EmailField(label="Email", required=False,
                             help_text="Pour recevoir les emails de réception et de signalement")
    telephone = forms.CharField(label="Téléphone (sert à se connecter)", max_length=30,
                                widget=forms.TextInput(attrs={"type": "tel", "placeholder": "06 123 45 67"}))
    role = forms.ChoiceField(label="Rôle", choices=Profil.ROLES)
    sites = forms.ModelMultipleChoiceField(
        Site.objects.filter(actif=True), label="Clients contrôlés", required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text="Seulement pour un sous-contrôleur (le contrôleur général voit tous les clients)",
    )
    password = forms.CharField(label="Mot de passe", required=False, widget=forms.PasswordInput,
                               help_text="Laisser vide pour ne pas changer")
    is_active = forms.BooleanField(label="Compte actif", required=False, initial=True)

    def __init__(self, *args, instance=None, **kwargs):
        self.instance = instance
        super().__init__(*args, **kwargs)
        from .permissions import avec_controleurs, roles_disponibles
        self.fields["role"].choices = roles_disponibles()
        if not avec_controleurs():
            del self.fields["sites"]
        if instance is None:
            self.fields["password"].required = True
            self.fields["password"].help_text = "Au moins 6 caractères"

    def clean_username(self):
        u = self.cleaned_data["username"].strip()
        if not u:
            return ""
        qs = User.objects.filter(username__iexact=u)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError("Cet identifiant est déjà pris.")
        return u

    def clean_telephone(self):
        numero = normaliser_telephone(self.cleaned_data["telephone"])
        if len(numero) < 6:
            raise forms.ValidationError("Numéro de téléphone invalide.")
        qs = Profil.objects.filter(telephone=numero)
        if self.instance:
            qs = qs.exclude(user=self.instance)
        if qs.exists():
            raise forms.ValidationError("Ce numéro est déjà utilisé par un autre compte.")
        return numero

    def clean_password(self):
        p = self.cleaned_data.get("password")
        if p and len(p) < 6:
            raise forms.ValidationError("Au moins 6 caractères.")
        return p

    def clean(self):
        data = super().clean()
        if not data.get("username") and data.get("telephone"):
            if self.instance and self.instance.username:
                data["username"] = self.instance.username
            else:
                base, n = data["telephone"], 1
                data["username"] = base
                while User.objects.filter(username=data["username"]).exists():
                    n += 1
                    data["username"] = f"{base}-{n}"
        return data


class FournisseurForm(forms.ModelForm):
    class Meta:
        model = Fournisseur
        fields = ["nom", "contact", "telephone", "email", "adresse", "niu", "produits_fournis", "notes", "actif"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 3})}
