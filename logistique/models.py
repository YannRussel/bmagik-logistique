"""
Modèles Bmagik.

Logique métier :
  1. Le magasinier fait une SORTIE du stock central vers un CLIENT (le stock central baisse tout de suite).
  2. La sortie reste « en attente de réception » tant que le contrôleur du client n'a pas validé.
  3. Le contrôleur coche les produits réellement reçus (et la quantité).
  4. À la confirmation, un email part avec la liste des produits reçus.
  5. Chaque ligne garde le prix du produit au moment de la sortie → le super admin
     voit combien chaque client lui coûte (valeur reçue) et ce qui s'est perdu en route (écart).
  6. Ce qui est reçu entre dans le STOCK DU CLIENT. Le contrôleur note ses UTILISATIONS,
     ce qui fait baisser le stock du client.
  7. Chaque produit a deux seuils : un au magasin, un côté client. Quand le stock du client
     passe sous son seuil, un SIGNALEMENT est créé automatiquement. Le contrôleur peut aussi
     signaler un manque lui-même.
"""
from django.conf import settings
from django.db import models
from django.utils import timezone

User = settings.AUTH_USER_MODEL


class Profil(models.Model):
    SUPER_ADMIN = "super_admin"
    MAGASINIER = "magasinier"
    CONTROLEUR_GENERAL = "controleur_general"
    CONTROLEUR = "controleur"
    VENDEUR = "vendeur"
    ROLES = [
        (SUPER_ADMIN, "Super administrateur"),
        (MAGASINIER, "Magasinier"),
        (VENDEUR, "Vendeur (caisse uniquement)"),
        (CONTROLEUR_GENERAL, "Contrôleur général (tous les clients)"),
        (CONTROLEUR, "Sous-contrôleur (clients attribués)"),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profil")
    role = models.CharField("Rôle", max_length=20, choices=ROLES, default=CONTROLEUR)
    telephone = models.CharField("Téléphone", max_length=30, blank=True)

    class Meta:
        verbose_name = "Profil"

    def __str__(self):
        return f"{self.user} — {self.get_role_display()}"


class Produit(models.Model):
    ENTRETIEN = "entretien"
    CONSOMMABLE = "consommable"
    MATERIEL = "materiel"
    EQUIPEMENT = "equipement"
    EMBALLAGE = "emballage"
    CATEGORIES = [
        (ENTRETIEN, "Produit d'entretien"),
        (CONSOMMABLE, "Consommable"),
        (MATERIEL, "Matériel"),
        (EQUIPEMENT, "Équipement / mobilier"),
        (EMBALLAGE, "Emballage"),
    ]

    reference = models.CharField("Référence", max_length=20, unique=True, blank=True,
                                 help_text="Laisser vide pour générer automatiquement (BMG-001…)")
    nom = models.CharField("Article", max_length=150)
    categorie = models.CharField("Catégorie", max_length=20, choices=CATEGORIES, default=ENTRETIEN)
    unite = models.CharField("Unité", max_length=30, default="unité")
    prix_unitaire = models.PositiveIntegerField("Prix unitaire (FCFA)", default=0)
    stock = models.IntegerField("Stock central", default=0, editable=False)
    seuil_alerte = models.PositiveIntegerField("Seuil au magasin", default=10,
                                               help_text="Alerte quand le stock central descend à ce niveau")
    seuil_site = models.PositiveIntegerField("Seuil côté client", default=5,
                                             help_text="Quantité minimale à garder chez chaque client "
                                                       "(modifiable client par client)")
    lot_nom = models.CharField("Conditionnement d'achat", max_length=30, blank=True,
                               help_text="Ex. : ballon, carton, paquet (si on l'achète par lot)")
    lot_qte = models.PositiveIntegerField("Unités par lot", null=True, blank=True,
                                          help_text="Ex. : 100 rouleaux dans un ballon")
    actif = models.BooleanField("Actif", default=True)
    # ── Vente directe (caisse) ──
    prix_vente = models.PositiveIntegerField("Prix de vente (FCFA)", default=0,
                                             help_text="Prix affiché à la caisse et sur les factures")
    montant_reduction = models.PositiveIntegerField("Réduction promo (FCFA)", default=0,
                                                    help_text="Le vendeur peut appliquer ce prix promo à la caisse")
    est_vendable = models.BooleanField("Proposé à la caisse", default=True)
    code_barre = models.CharField("Code-barres", max_length=50, blank=True,
                                  help_text="Pour ajouter le produit en le scannant à la caisse")
    cree_le = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["reference"]
        verbose_name = "Produit"

    def __str__(self):
        return f"{self.reference} — {self.nom}"

    def save(self, *args, **kwargs):
        if not self.reference:
            n = Produit.objects.count() + 1
            while Produit.objects.filter(reference=f"BMG-{n:03d}").exists():
                n += 1
            self.reference = f"BMG-{n:03d}"
        super().save(*args, **kwargs)

    @property
    def statut(self):
        if self.stock <= 0 or self.stock <= self.seuil_alerte * 0.3:
            return "critique"
        if self.stock <= self.seuil_alerte:
            return "alerte"
        return "ok"

    @property
    def valeur_stock(self):
        return max(self.stock, 0) * self.prix_unitaire

    @property
    def prix_reduit(self):
        return max(self.prix_vente - self.montant_reduction, 0)

    @property
    def a_reduction(self):
        return self.montant_reduction > 0


class Site(models.Model):
    TYPES = [
        ("entreprise", "Entreprise"),
        ("residence", "Résidence"),
        ("hopital", "Hôpital / Clinique"),
        ("bureau", "Bureaux"),
        ("commerce", "Centre commercial"),
        ("culture", "Culture / Public"),
        ("autre", "Autre"),
    ]

    nom = models.CharField("Nom du client", max_length=150)
    type_site = models.CharField("Type", max_length=20, choices=TYPES, default="autre")
    zone = models.CharField("Zone / quartier", max_length=100, blank=True)
    adresse = models.CharField("Adresse", max_length=255, blank=True)
    controleur = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="sites_controles",
        verbose_name="Sous-contrôleur du client",
    )
    emails_notification = models.TextField(
        "Emails à prévenir", blank=True,
        help_text="Adresses supplémentaires qui reçoivent le mail de réception, séparées par des virgules.",
    )
    actif = models.BooleanField("Actif", default=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["nom"]
        verbose_name = "Client"

    def __str__(self):
        return self.nom

    def liste_emails(self):
        return [e.strip() for e in self.emails_notification.replace(";", ",").split(",") if e.strip()]


class Sortie(models.Model):
    """Bon de sortie : du stock central vers un client."""

    EN_TRANSIT = "en_transit"
    RECUE = "recue"
    PARTIELLE = "partielle"
    ANNULEE = "annulee"
    STATUTS = [
        (EN_TRANSIT, "En attente de réception"),
        (RECUE, "Reçue"),
        (PARTIELLE, "Reçue partiellement"),
        (ANNULEE, "Annulée"),
    ]
    STATUTS_RECUS = (RECUE, PARTIELLE)

    numero = models.CharField("N° de bon", max_length=30, unique=True, blank=True)
    site = models.ForeignKey(Site, on_delete=models.PROTECT, related_name="sorties")
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="sorties_creees",
                                 verbose_name="Magasinier")
    date_sortie = models.DateTimeField("Date de sortie", default=timezone.now)
    note = models.TextField("Note du magasinier", blank=True)
    statut = models.CharField(max_length=20, choices=STATUTS, default=EN_TRANSIT)
    recu_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="receptions", verbose_name="Confirmé par")
    date_reception = models.DateTimeField("Date de réception", null=True, blank=True)
    commentaire_reception = models.TextField("Commentaire du contrôleur", blank=True)
    email_envoye = models.BooleanField(default=False)
    mois = models.DateField("Mois d'approvisionnement", null=True, blank=True,
                            help_text="Mois auquel cette livraison est rattachée (1er jour du mois)")
    demande = models.ForeignKey("DemandeAppro", on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="sorties", verbose_name="Demande d'origine")

    class Meta:
        ordering = ["-date_sortie"]
        verbose_name = "Sortie vers client"
        verbose_name_plural = "Sorties vers clients"

    def __str__(self):
        return f"{self.numero} → {self.site}"

    def save(self, *args, **kwargs):
        if not self.numero:
            annee = timezone.localdate().year
            prefixe = f"BS-{annee}-"
            n = Sortie.objects.filter(numero__startswith=prefixe).count() + 1
            while Sortie.objects.filter(numero=f"{prefixe}{n:04d}").exists():
                n += 1
            self.numero = f"{prefixe}{n:04d}"
        if not self.mois:
            d = timezone.localtime(self.date_sortie).date() if timezone.is_aware(self.date_sortie) else self.date_sortie.date()
            self.mois = d.replace(day=1)
        super().save(*args, **kwargs)

    # Les totaux se calculent sur les lignes (pensez à prefetch_related("lignes")).
    @property
    def nb_articles(self):
        return sum(l.quantite_envoyee for l in self.lignes.all())

    @property
    def nb_recus(self):
        return sum(l.quantite_recue or 0 for l in self.lignes.all())

    @property
    def valeur_envoyee(self):
        return sum(l.valeur_envoyee for l in self.lignes.all())

    @property
    def valeur_recue(self):
        return sum(l.valeur_recue for l in self.lignes.all())

    @property
    def valeur_ecart(self):
        if self.statut not in self.STATUTS_RECUS:
            return 0
        return self.valeur_envoyee - self.valeur_recue

    @property
    def est_en_attente(self):
        return self.statut == self.EN_TRANSIT


class LigneSortie(models.Model):
    sortie = models.ForeignKey(Sortie, on_delete=models.CASCADE, related_name="lignes")
    produit = models.ForeignKey(Produit, on_delete=models.PROTECT, related_name="lignes_sortie")
    quantite_envoyee = models.PositiveIntegerField("Quantité envoyée")
    quantite_recue = models.PositiveIntegerField("Quantité reçue", null=True, blank=True)
    prix_unitaire = models.PositiveIntegerField("Prix unitaire au moment de la sortie")

    class Meta:
        verbose_name = "Ligne de sortie"

    def __str__(self):
        return f"{self.produit.nom} × {self.quantite_envoyee}"

    @property
    def valeur_envoyee(self):
        return self.quantite_envoyee * self.prix_unitaire

    @property
    def valeur_recue(self):
        return (self.quantite_recue or 0) * self.prix_unitaire

    @property
    def ecart(self):
        if self.quantite_recue is None:
            return 0
        return self.quantite_envoyee - self.quantite_recue


class MouvementStock(models.Model):
    """Historique de chaque mouvement du stock central."""

    ENTREE = "entree"
    SORTIE = "sortie"
    AJUSTEMENT = "ajustement"
    RETOUR = "retour"
    VENTE = "vente"
    ANNULATION_VENTE = "annulation_vente"
    TYPES = [
        (ENTREE, "Entrée de stock"),
        (SORTIE, "Sortie vers client"),
        (AJUSTEMENT, "Ajustement inventaire"),
        (RETOUR, "Retour (sortie annulée)"),
        (VENTE, "Vente (caisse)"),
        (ANNULATION_VENTE, "Annulation de vente"),
    ]

    produit = models.ForeignKey(Produit, on_delete=models.CASCADE, related_name="mouvements")
    type = models.CharField(max_length=20, choices=TYPES)
    quantite = models.IntegerField(help_text="Positif = ajout, négatif = retrait")
    stock_apres = models.IntegerField()
    utilisateur = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    date = models.DateTimeField(default=timezone.now)
    note = models.CharField(max_length=255, blank=True)
    sortie = models.ForeignKey(Sortie, on_delete=models.SET_NULL, null=True, blank=True, related_name="mouvements")
    entree = models.ForeignKey("BonEntree", on_delete=models.SET_NULL, null=True, blank=True, related_name="mouvements")
    vente = models.ForeignKey("Vente", on_delete=models.SET_NULL, null=True, blank=True, related_name="mouvements")

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "Mouvement de stock"

    def __str__(self):
        return f"{self.get_type_display()} {self.quantite:+d} {self.produit.nom}"


class StockSite(models.Model):
    """Ce qu'il reste chez un client pour un produit."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="stocks")
    produit = models.ForeignKey(Produit, on_delete=models.CASCADE, related_name="stocks_sites")
    quantite = models.IntegerField("Quantité chez le client", default=0)
    seuil = models.PositiveIntegerField("Seuil pour ce client", null=True, blank=True,
                                        help_text="Vide = seuil côté client du produit")

    class Meta:
        unique_together = ("site", "produit")
        ordering = ["produit__nom"]
        verbose_name = "Stock du client"
        verbose_name_plural = "Stocks des clients"

    def __str__(self):
        return f"{self.site} — {self.produit.nom} : {self.quantite}"

    @property
    def seuil_effectif(self):
        return self.seuil if self.seuil is not None else self.produit.seuil_site

    @property
    def statut(self):
        if self.quantite <= 0:
            return "critique"
        if self.quantite <= self.seuil_effectif:
            return "alerte"
        return "ok"


class Utilisation(models.Model):
    """Le contrôleur note ce qui a été utilisé chez son client."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="utilisations")
    produit = models.ForeignKey(Produit, on_delete=models.PROTECT, related_name="utilisations")
    quantite = models.PositiveIntegerField("Quantité utilisée")
    date = models.DateTimeField(default=timezone.now)
    controleur = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="utilisations")
    note = models.CharField("Note", max_length=255, blank=True)

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "Utilisation chez le client"

    def __str__(self):
        return f"{self.site} — {self.produit.nom} × {self.quantite}"

    @property
    def valeur(self):
        return self.quantite * self.produit.prix_unitaire


class Signalement(models.Model):
    """Manque signalé par le contrôleur (ou automatique quand le seuil du client est atteint)."""

    MANQUE = "manque"
    SEUIL = "seuil"
    RECEPTION = "reception"
    TYPES = [
        (MANQUE, "Manque signalé"),
        (SEUIL, "Seuil du client atteint"),
        (RECEPTION, "Manque à la réception"),
    ]
    OUVERT = "ouvert"
    TRAITE = "traite"
    STATUTS = [(OUVERT, "À traiter"), (TRAITE, "Traité")]

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="signalements")
    produit = models.ForeignKey(Produit, on_delete=models.CASCADE, null=True, blank=True,
                                related_name="signalements")
    type = models.CharField(max_length=20, choices=TYPES, default=MANQUE)
    quantite_souhaitee = models.PositiveIntegerField("Quantité souhaitée", null=True, blank=True)
    message = models.TextField("Message", blank=True)
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="signalements")
    cree_le = models.DateTimeField(default=timezone.now)
    statut = models.CharField(max_length=20, choices=STATUTS, default=OUVERT)
    traite_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="signalements_traites")
    traite_le = models.DateTimeField(null=True, blank=True)
    reponse = models.CharField("Réponse", max_length=255, blank=True)
    sortie = models.ForeignKey("Sortie", on_delete=models.SET_NULL, null=True, blank=True,
                               related_name="signalements", verbose_name="Sortie de réapprovisionnement")

    class Meta:
        ordering = ["statut", "-cree_le"]
        verbose_name = "Signalement"

    def __str__(self):
        return f"{self.get_type_display()} — {self.site}"

    @property
    def est_ouvert(self):
        return self.statut == self.OUVERT


class PushAbonnement(models.Model):
    """Un téléphone / une tablette / un navigateur qui a accepté de recevoir les notifications."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="push_abonnements")
    endpoint = models.URLField(max_length=1000, unique=True)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    appareil = models.CharField("Appareil", max_length=255, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)
    dernier_envoi = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Appareil abonné aux notifications"
        verbose_name_plural = "Appareils abonnés aux notifications"

    def __str__(self):
        return f"{self.user} — {self.appareil[:40]}"



def premier_du_mois(d=None):
    d = d or timezone.localdate()
    return d.replace(day=1)


class DotationSite(models.Model):
    """Liste de base : ce qu'on livre normalement à un client chaque mois."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="dotations")
    produit = models.ForeignKey(Produit, on_delete=models.CASCADE, related_name="dotations")
    quantite = models.PositiveIntegerField("Quantité mensuelle")

    class Meta:
        unique_together = ("site", "produit")
        ordering = ["produit__nom"]
        verbose_name = "Liste de base (dotation mensuelle)"
        verbose_name_plural = "Listes de base (dotations mensuelles)"

    def __str__(self):
        return f"{self.site} — {self.produit.nom} × {self.quantite}"


class DemandeAppro(models.Model):
    """Demande d'approvisionnement faite par un contrôleur (plusieurs produits à la fois)."""

    MENSUELLE = "mensuelle"
    COMPLEMENTAIRE = "complementaire"
    TYPES = [(MENSUELLE, "Approvisionnement du mois"), (COMPLEMENTAIRE, "Complément / urgence")]
    EN_ATTENTE = "en_attente"
    SERVIE = "servie"
    REFUSEE = "refusee"
    STATUTS = [(EN_ATTENTE, "En attente"), (SERVIE, "Servie"), (REFUSEE, "Refusée")]

    numero = models.CharField("N° de demande", max_length=30, unique=True, blank=True)
    site = models.ForeignKey(Site, on_delete=models.PROTECT, related_name="demandes")
    type = models.CharField(max_length=20, choices=TYPES, default=MENSUELLE)
    mois = models.DateField("Mois concerné", default=premier_du_mois)
    message = models.TextField("Message", blank=True)
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="demandes")
    cree_le = models.DateTimeField(default=timezone.now)
    statut = models.CharField(max_length=20, choices=STATUTS, default=EN_ATTENTE)
    traite_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="demandes_traitees")
    traite_le = models.DateTimeField(null=True, blank=True)
    reponse = models.CharField("Réponse du magasin", max_length=255, blank=True)

    class Meta:
        ordering = ["-cree_le"]
        verbose_name = "Demande d'approvisionnement"
        verbose_name_plural = "Demandes d'approvisionnement"

    def __str__(self):
        return f"{self.numero} — {self.site}"

    def save(self, *args, **kwargs):
        if not self.numero:
            prefixe = f"DA-{timezone.localdate().year}-"
            n = DemandeAppro.objects.filter(numero__startswith=prefixe).count() + 1
            while DemandeAppro.objects.filter(numero=f"{prefixe}{n:04d}").exists():
                n += 1
            self.numero = f"{prefixe}{n:04d}"
        if self.mois:
            self.mois = self.mois.replace(day=1)
        super().save(*args, **kwargs)

    @property
    def nb_articles(self):
        return sum(l.quantite for l in self.lignes.all())

    @property
    def est_en_attente(self):
        return self.statut == self.EN_ATTENTE


class LigneDemande(models.Model):
    demande = models.ForeignKey(DemandeAppro, on_delete=models.CASCADE, related_name="lignes")
    produit = models.ForeignKey(Produit, on_delete=models.PROTECT, related_name="lignes_demande")
    quantite = models.PositiveIntegerField("Quantité demandée")

    class Meta:
        verbose_name = "Ligne de demande"

    def __str__(self):
        return f"{self.produit.nom} × {self.quantite}"



class Fournisseur(models.Model):
    nom = models.CharField("Nom / raison sociale", max_length=150)
    contact = models.CharField("Personne à contacter", max_length=150, blank=True)
    telephone = models.CharField("Téléphone", max_length=60, blank=True)
    email = models.EmailField("Email", blank=True)
    adresse = models.CharField("Adresse", max_length=255, blank=True)
    niu = models.CharField("NIU / RCCM", max_length=80, blank=True)
    produits_fournis = models.CharField("Produits fournis", max_length=255, blank=True,
                                        help_text="Ex. : produits d'entretien, gants, sacs poubelle")
    notes = models.TextField("Notes", blank=True)
    actif = models.BooleanField("Actif", default=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["nom"]
        verbose_name = "Fournisseur"

    def __str__(self):
        return self.nom


class BonEntree(models.Model):
    """Réception d'une livraison fournisseur au magasin : plusieurs produits à la fois."""

    numero = models.CharField("N° d'entrée", max_length=30, unique=True, blank=True)
    fournisseur = models.ForeignKey(Fournisseur, on_delete=models.PROTECT, null=True, blank=True,
                                    related_name="entrees")
    date = models.DateTimeField("Date de réception", default=timezone.now)
    reference_fournisseur = models.CharField("N° facture / bon de livraison", max_length=80, blank=True)
    note = models.TextField("Note", blank=True)
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="entrees")

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "Bon d'entrée"
        verbose_name_plural = "Bons d'entrée"

    def __str__(self):
        return f"{self.numero} — {self.fournisseur or 'sans fournisseur'}"

    def save(self, *args, **kwargs):
        if not self.numero:
            prefixe = f"BE-{timezone.localdate().year}-"
            n = BonEntree.objects.filter(numero__startswith=prefixe).count() + 1
            while BonEntree.objects.filter(numero=f"{prefixe}{n:04d}").exists():
                n += 1
            self.numero = f"{prefixe}{n:04d}"
        super().save(*args, **kwargs)

    @property
    def nb_articles(self):
        return sum(l.quantite for l in self.lignes.all())

    @property
    def montant(self):
        return sum(l.montant for l in self.lignes.all())


class LigneEntree(models.Model):
    entree = models.ForeignKey(BonEntree, on_delete=models.CASCADE, related_name="lignes")
    produit = models.ForeignKey(Produit, on_delete=models.PROTECT, related_name="lignes_entree")
    quantite = models.PositiveIntegerField("Quantité reçue")
    prix_achat = models.PositiveIntegerField("Prix d'achat unitaire (FCFA)", null=True, blank=True)
    nouveau_produit = models.BooleanField("Produit créé avec cette entrée", default=False)
    # Achat par lot (ex. 2 ballons de 100 rouleaux à 17 000 F le ballon)
    lot_nom = models.CharField("Conditionnement", max_length=30, blank=True)
    nb_lots = models.PositiveIntegerField("Nombre de lots", null=True, blank=True)
    taille_lot = models.PositiveIntegerField("Unités par lot", null=True, blank=True)
    prix_lot = models.PositiveIntegerField("Prix d'un lot (FCFA)", null=True, blank=True)

    class Meta:
        verbose_name = "Ligne d'entrée"

    def __str__(self):
        return f"{self.produit.nom} × {self.quantite}"

    @property
    def par_lot(self):
        return bool(self.nb_lots and self.taille_lot)

    @property
    def montant(self):
        if self.par_lot and self.prix_lot is not None:
            return self.nb_lots * self.prix_lot  # le vrai montant de la facture, sans arrondi
        return (self.prix_achat or 0) * self.quantite



# ═══ Ventes directes (caisse, factures, proformas, kits) ════════════════════
# Repris du système de vente INHPE : même logique, adapté au stock central de Bmagik.
from decimal import ROUND_HALF_UP, Decimal  # noqa: E402

DEUX = Decimal("0.01")


def _arrondi(v):
    return Decimal(v).quantize(DEUX, rounding=ROUND_HALF_UP)


class Kit(models.Model):
    """Ensemble de produits vendu à un prix global réduit ; la remise est répartie sur chaque produit."""

    nom = models.CharField("Nom du kit", max_length=200)
    description = models.TextField("Description", blank=True)
    prix_kit = models.PositiveIntegerField("Prix du kit (FCFA)", help_text="Prix total du kit (après réduction)")
    est_actif = models.BooleanField("Actif", default=True)
    date_creation = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["nom"]
        verbose_name = "Kit promotionnel"
        verbose_name_plural = "Kits promotionnels"

    def __str__(self):
        return f"{self.nom} — {self.prix_kit} FCFA"

    @property
    def prix_normal(self):
        return sum(l.produit.prix_vente * l.quantite for l in self.lignes.all())

    @property
    def remise_montant(self):
        return self.prix_normal - self.prix_kit

    @property
    def remise_pct(self):
        return round(self.remise_montant * 100 / self.prix_normal, 1) if self.prix_normal > 0 else 0


class LigneKit(models.Model):
    kit = models.ForeignKey(Kit, on_delete=models.CASCADE, related_name="lignes")
    produit = models.ForeignKey(Produit, on_delete=models.PROTECT, related_name="lignes_kit")
    quantite = models.PositiveIntegerField(default=1)

    class Meta:
        unique_together = ("kit", "produit")
        verbose_name = "Ligne de kit"

    def __str__(self):
        return f"{self.quantite}× {self.produit.nom}"

    @property
    def prix_normal_ligne(self):
        return self.produit.prix_vente * self.quantite


class _Taxes:
    """TVA sur le total produits, C.A (contribution additionnelle) calculée sur la TVA."""

    @property
    def montant_tva(self):
        return _arrondi(Decimal(self.total) * Decimal(self.taux_tva or 0) / 100)

    @property
    def montant_ca(self):
        return _arrondi(self.montant_tva * Decimal(self.taux_ca or 0) / 100)

    @property
    def a_taxes(self):
        return bool(self.taux_tva) or bool(self.taux_ca)

    @property
    def total_ttc(self):
        return Decimal(self.total) + self.montant_tva + self.montant_ca

    @property
    def montant_livraison(self):
        return self.frais_livraison if self.avec_livraison else Decimal("0")

    @property
    def nom_client_display(self):
        if self.client_nom:
            return self.client_nom
        if self.client_id:
            return self.client.nom
        return "Client de passage"

    @property
    def telephone_client(self):
        return self.client_telephone

    @property
    def adresse_client(self):
        return self.client_adresse or (self.client.adresse if self.client_id else "")

    def _lignes_affichage(self, prix_attr):
        """Les lignes d'un même kit sont regroupées en une ligne « Nom du kit »."""
        groupes, resultat = {}, []
        for l in self.lignes.all():
            if l.kit_groupe:
                g = groupes.get(l.kit_groupe)
                if g is None:
                    g = groupes[l.kit_groupe] = {
                        "est_kit": True, "quantite": 1, "sous_total": Decimal("0"),
                        "nom": l.kit_nom_snapshot or (l.kit.nom if l.kit_id else "Kit promotionnel"),
                    }
                    resultat.append(g)
                g["sous_total"] += l.sous_total
            else:
                resultat.append({
                    "est_kit": False, "nom": l.produit.nom, "unite": l.produit.unite, "reference": l.produit.reference,
                    "quantite": l.quantite, "prix_applique": getattr(l, prix_attr), "sous_total": l.sous_total,
                    "reduction_activee": getattr(l, "reduction_activee", False),
                    "prix_catalogue": getattr(l, "prix_catalogue", None),
                    "prix_modifie": getattr(l, "prix_modifie", False),
                })
        return resultat


class Vente(_Taxes, models.Model):
    VALIDEE = "validee"
    EN_ANNULATION = "demande_annulation"
    ANNULEE = "annulee"
    STATUTS = [(VALIDEE, "Validée"), (EN_ANNULATION, "Annulation demandée"), (ANNULEE, "Annulée")]
    PAYE, NON_PAYE, AVANCE = "paye", "non_paye", "avance"
    STATUTS_PAIEMENT = [(PAYE, "Payé"), (NON_PAYE, "Non payé"), (AVANCE, "Avance")]

    client = models.ForeignKey(Site, on_delete=models.SET_NULL, null=True, blank=True, related_name="ventes",
                               verbose_name="Client enregistré")
    client_nom = models.CharField("Nom du client", max_length=150, blank=True)
    client_telephone = models.CharField("Téléphone", max_length=30, blank=True)
    client_adresse = models.TextField("Adresse", blank=True)
    date_vente = models.DateTimeField("Date de la vente", default=timezone.now)
    statut = models.CharField(max_length=20, choices=STATUTS, default=VALIDEE)
    note = models.TextField("Note", blank=True)
    vendeur = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="ventes")

    avec_livraison = models.BooleanField(default=False)
    frais_livraison = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    adresse_livraison = models.TextField(blank=True)

    statut_paiement = models.CharField(max_length=10, choices=STATUTS_PAIEMENT, default=PAYE)
    montant_avance = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    taux_tva = models.DecimalField("Taux TVA (%)", max_digits=5, decimal_places=2, default=0)
    taux_ca = models.DecimalField("Taux C.A (%)", max_digits=5, decimal_places=2, default=0)

    motif_annulation = models.TextField(blank=True)
    date_annulation = models.DateTimeField(null=True, blank=True)
    annulee_par = models.CharField(max_length=150, blank=True)
    # Demande d'annulation (vendeur / magasinier) à valider par le super admin
    annulation_demandee_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                                related_name="annulations_demandees")
    annulation_demandee_le = models.DateTimeField(null=True, blank=True)
    reponse_annulation = models.TextField("Réponse du super admin", blank=True)

    class Meta:
        ordering = ["-date_vente"]
        verbose_name = "Vente"

    def __str__(self):
        return f"{self.numero} — {self.nom_client_display}"

    @property
    def numero(self):
        return f"VTE-{self.pk:05d}" if self.pk else "VTE-—"

    @property
    def total(self):
        return sum((l.sous_total for l in self.lignes.all()), Decimal("0"))

    @property
    def total_brut(self):
        """Somme des prix de la vente avant prix promo (pour afficher la remise sur la facture)."""
        return sum((l.prix_unitaire * l.quantite for l in self.lignes.all()), Decimal("0"))

    @property
    def remise(self):
        return self.total_brut - self.total

    @property
    def montant_encaisse(self):
        if self.statut_paiement == self.PAYE:
            return self.total_ttc
        if self.statut_paiement == self.AVANCE:
            return min(self.montant_avance or 0, self.total_ttc)
        return Decimal("0")

    @property
    def reste_a_payer(self):
        return max(self.total_ttc - self.montant_encaisse, Decimal("0"))

    @property
    def montant_client(self):
        """Ce que paie le client : articles (TTC) + livraison (reversée au livreur)."""
        return self.total_ttc + self.montant_livraison

    @property
    def reste_client(self):
        if self.statut_paiement == self.PAYE:
            return Decimal("0")
        return self.reste_a_payer + self.montant_livraison

    @property
    def a_articles_en_attente(self):
        return self.lignes.filter(a_livrer=True, livre=False).exists()

    @property
    def lignes_affichage(self):
        return self._lignes_affichage("prix_applique")

    def enregistrer_paiement(self, montant, date=None, note=""):
        """Ajoute un encaissement daté ; la vente passe « Payé » quand le total TTC est atteint."""
        montant = Decimal(montant)
        if montant > 0:
            EncaissementVente.objects.create(vente=self, montant=montant, date=date or timezone.now(), note=note)
        nouveau = Decimal(self.montant_encaisse) + montant
        if nouveau >= self.total_ttc:
            self.statut_paiement, self.montant_avance = self.PAYE, self.total_ttc
        elif nouveau > 0:
            self.statut_paiement, self.montant_avance = self.AVANCE, nouveau
        self.save(update_fields=["statut_paiement", "montant_avance"])


class LigneVente(models.Model):
    vente = models.ForeignKey(Vente, on_delete=models.CASCADE, related_name="lignes")
    produit = models.ForeignKey(Produit, on_delete=models.PROTECT, related_name="lignes_vente")
    quantite = models.PositiveIntegerField(default=1)
    prix_unitaire = models.DecimalField(max_digits=12, decimal_places=2)
    # Prix promo du produit figé au moment de la vente (utilisé si la réduction est activée)
    prix_reduit = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    reduction_activee = models.BooleanField(default=False)
    # Article facturé mais remis au client plus tard (rupture de stock ou livraison différée)
    a_livrer = models.BooleanField(default=False)
    livre = models.BooleanField(default=False)
    date_livraison = models.DateTimeField(null=True, blank=True)
    kit = models.ForeignKey(Kit, on_delete=models.SET_NULL, null=True, blank=True, related_name="lignes_vente")
    kit_groupe = models.CharField(max_length=40, blank=True)
    kit_nom_snapshot = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["id"]
        verbose_name = "Ligne de vente"

    def __str__(self):
        return f"{self.quantite}× {self.produit.nom}"

    @property
    def prix_applique(self):
        if self.reduction_activee and self.prix_reduit is not None:
            return self.prix_reduit
        return self.prix_unitaire

    @property
    def sous_total(self):
        return self.prix_applique * (self.quantite or 0)


class EncaissementVente(models.Model):
    """Argent réellement reçu pour une vente, avec sa date : c'est la seule source de la caisse."""

    vente = models.ForeignKey(Vente, on_delete=models.CASCADE, related_name="encaissements")
    montant = models.DecimalField(max_digits=12, decimal_places=2)
    date = models.DateTimeField(default=timezone.now)
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["date"]
        verbose_name = "Encaissement"

    def __str__(self):
        return f"{self.montant} FCFA — {self.vente.numero}"

    @classmethod
    def total_entre(cls, debut=None, fin=None, ventes_ids=None):
        qs = cls.objects.filter(vente__statut=Vente.VALIDEE)
        if debut is not None:
            qs = qs.filter(date__gte=debut)
        if fin is not None:
            qs = qs.filter(date__lt=fin)
        if ventes_ids is not None:
            qs = qs.filter(vente_id__in=ventes_ids)
        return qs.aggregate(t=models.Sum("montant"))["t"] or Decimal("0")


class Proforma(_Taxes, models.Model):
    """Devis préparé depuis la caisse : mêmes produits, kits et prix, mais aucun mouvement de stock."""

    EN_COURS, CONVERTIE, ANNULEE = "en_cours", "convertie", "annulee"
    STATUTS = [(EN_COURS, "En cours"), (CONVERTIE, "Convertie en vente"), (ANNULEE, "Annulée")]

    client = models.ForeignKey(Site, on_delete=models.SET_NULL, null=True, blank=True, related_name="proformas")
    client_nom = models.CharField(max_length=150, blank=True)
    client_telephone = models.CharField(max_length=30, blank=True)
    client_adresse = models.TextField(blank=True)
    date_creation = models.DateTimeField(default=timezone.now)
    valide_jusqu_au = models.DateField("Valable jusqu'au", null=True, blank=True)
    statut = models.CharField(max_length=20, choices=STATUTS, default=EN_COURS)
    note = models.TextField(blank=True)
    cree_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="proformas")

    avec_livraison = models.BooleanField(default=False)
    frais_livraison = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    adresse_livraison = models.TextField(blank=True)

    taux_tva = models.DecimalField("Taux TVA (%)", max_digits=5, decimal_places=2, default=0)
    taux_ca = models.DecimalField("Taux C.A (%)", max_digits=5, decimal_places=2, default=0)

    vente = models.OneToOneField(Vente, on_delete=models.SET_NULL, null=True, blank=True, related_name="proforma_source")
    date_modification = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date_creation"]
        verbose_name = "Proforma"

    def __str__(self):
        return f"{self.numero} — {self.nom_client_display}"

    @property
    def numero(self):
        return f"PRF-{self.pk:05d}" if self.pk else "PRF-—"

    @property
    def total(self):
        return sum((l.sous_total for l in self.lignes.all()), Decimal("0"))

    @property
    def total_catalogue(self):
        return sum((l.prix_catalogue * l.quantite for l in self.lignes.all()), Decimal("0"))

    @property
    def total_net(self):
        return self.total_ttc + self.montant_livraison

    @property
    def est_expiree(self):
        return bool(self.valide_jusqu_au and self.valide_jusqu_au < timezone.localdate())

    @property
    def lignes_affichage(self):
        return self._lignes_affichage("prix_unitaire")


class LigneProforma(models.Model):
    proforma = models.ForeignKey(Proforma, on_delete=models.CASCADE, related_name="lignes")
    produit = models.ForeignKey(Produit, on_delete=models.PROTECT, related_name="lignes_proforma")
    quantite = models.PositiveIntegerField(default=1)
    prix_unitaire = models.DecimalField(max_digits=12, decimal_places=2)
    prix_catalogue = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    kit = models.ForeignKey(Kit, on_delete=models.SET_NULL, null=True, blank=True, related_name="lignes_proforma")
    kit_groupe = models.CharField(max_length=40, blank=True)
    kit_nom_snapshot = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["id"]
        verbose_name = "Ligne de proforma"

    @property
    def sous_total(self):
        return (self.prix_unitaire or 0) * (self.quantite or 0)

    @property
    def prix_modifie(self):
        return not self.kit_groupe and self.prix_unitaire != self.prix_catalogue



class VersionVente(models.Model):
    """
    Trace de chaque modification d'une vente : qui, quand, pourquoi, et la vente avant / après.
    Visible uniquement par le super admin.
    """

    vente = models.ForeignKey(Vente, on_delete=models.CASCADE, related_name="versions")
    numero = models.PositiveIntegerField("Modification n°")
    date = models.DateTimeField(default=timezone.now)
    modifie_par = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="ventes_modifiees")
    modifie_par_nom = models.CharField(max_length=150, blank=True)
    motif = models.TextField("Raison de la modification", blank=True)
    avant = models.JSONField("Vente avant la modification")
    apres = models.JSONField("Vente après la modification")

    class Meta:
        ordering = ["vente", "numero"]
        unique_together = ("vente", "numero")
        verbose_name = "Modification de vente"
        verbose_name_plural = "Modifications de ventes"

    def __str__(self):
        return f"{self.vente.numero} — modification {self.numero}"



class AdresseNotification(models.Model):
    """Adresses email prévenues des événements importants (annulations de ventes…), réglées par le super admin."""

    email = models.EmailField("Adresse email", unique=True)
    nom = models.CharField("Nom / fonction", max_length=100, blank=True)
    active = models.BooleanField("Active", default=True)

    class Meta:
        ordering = ["email"]
        verbose_name = "Adresse de notification"
        verbose_name_plural = "Adresses de notification"

    def __str__(self):
        return self.email
