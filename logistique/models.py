"""
Modèles Relota Logistique.

Logique métier :
  1. Le magasinier fait une SORTIE du stock central vers un SITE (le stock central baisse tout de suite).
  2. La sortie reste « en attente de réception » tant que le contrôleur du site n'a pas validé.
  3. Le contrôleur coche les produits réellement reçus (et la quantité).
  4. À la confirmation, un email part avec la liste des produits reçus.
  5. Chaque ligne garde le prix du produit au moment de la sortie → le super admin
     voit combien chaque site lui coûte (valeur reçue) et ce qui s'est perdu en route (écart).
  6. Ce qui est reçu entre dans le STOCK DU SITE. Le contrôleur note ses UTILISATIONS,
     ce qui fait baisser le stock du site.
  7. Chaque produit a deux seuils : un au magasin, un côté site. Quand le stock du site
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
    ROLES = [
        (SUPER_ADMIN, "Super administrateur"),
        (MAGASINIER, "Magasinier"),
        (CONTROLEUR_GENERAL, "Contrôleur général (tous les sites)"),
        (CONTROLEUR, "Sous-contrôleur (sites attribués)"),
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
    CATEGORIES = [
        (ENTRETIEN, "Produit d'entretien"),
        (CONSOMMABLE, "Consommable"),
        (MATERIEL, "Matériel"),
    ]

    reference = models.CharField("Référence", max_length=20, unique=True, blank=True,
                                 help_text="Laisser vide pour générer automatiquement (REL-001…)")
    nom = models.CharField("Article", max_length=150)
    categorie = models.CharField("Catégorie", max_length=20, choices=CATEGORIES, default=ENTRETIEN)
    unite = models.CharField("Unité", max_length=30, default="unité")
    prix_unitaire = models.PositiveIntegerField("Prix unitaire (FCFA)", default=0)
    stock = models.IntegerField("Stock central", default=0, editable=False)
    seuil_alerte = models.PositiveIntegerField("Seuil au magasin", default=10,
                                               help_text="Alerte quand le stock central descend à ce niveau")
    seuil_site = models.PositiveIntegerField("Seuil côté site", default=5,
                                             help_text="Quantité minimale à garder sur chaque site "
                                                       "(modifiable site par site)")
    lot_nom = models.CharField("Conditionnement d'achat", max_length=30, blank=True,
                               help_text="Ex. : ballon, carton, paquet (si on l'achète par lot)")
    lot_qte = models.PositiveIntegerField("Unités par lot", null=True, blank=True,
                                          help_text="Ex. : 100 rouleaux dans un ballon")
    actif = models.BooleanField("Actif", default=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["reference"]
        verbose_name = "Produit"

    def __str__(self):
        return f"{self.reference} — {self.nom}"

    def save(self, *args, **kwargs):
        if not self.reference:
            n = Produit.objects.count() + 1
            while Produit.objects.filter(reference=f"REL-{n:03d}").exists():
                n += 1
            self.reference = f"REL-{n:03d}"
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


class Site(models.Model):
    TYPES = [
        ("residence", "Résidence"),
        ("hopital", "Hôpital / Clinique"),
        ("bureau", "Bureaux"),
        ("commerce", "Centre commercial"),
        ("culture", "Culture / Public"),
        ("autre", "Autre"),
    ]

    nom = models.CharField("Nom du site", max_length=150)
    type_site = models.CharField("Type", max_length=20, choices=TYPES, default="autre")
    zone = models.CharField("Zone / quartier", max_length=100, blank=True)
    adresse = models.CharField("Adresse", max_length=255, blank=True)
    controleur = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="sites_controles",
        verbose_name="Sous-contrôleur du site",
    )
    emails_notification = models.TextField(
        "Emails à prévenir", blank=True,
        help_text="Adresses supplémentaires qui reçoivent le mail de réception, séparées par des virgules.",
    )
    actif = models.BooleanField("Actif", default=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["nom"]
        verbose_name = "Site"

    def __str__(self):
        return self.nom

    def liste_emails(self):
        return [e.strip() for e in self.emails_notification.replace(";", ",").split(",") if e.strip()]


class Sortie(models.Model):
    """Bon de sortie : du stock central vers un site."""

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
        verbose_name = "Sortie vers site"
        verbose_name_plural = "Sorties vers sites"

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
    TYPES = [
        (ENTREE, "Entrée de stock"),
        (SORTIE, "Sortie vers site"),
        (AJUSTEMENT, "Ajustement inventaire"),
        (RETOUR, "Retour (sortie annulée)"),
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

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "Mouvement de stock"

    def __str__(self):
        return f"{self.get_type_display()} {self.quantite:+d} {self.produit.nom}"


class StockSite(models.Model):
    """Ce qu'il reste sur un site pour un produit."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="stocks")
    produit = models.ForeignKey(Produit, on_delete=models.CASCADE, related_name="stocks_sites")
    quantite = models.IntegerField("Quantité sur site", default=0)
    seuil = models.PositiveIntegerField("Seuil pour ce site", null=True, blank=True,
                                        help_text="Vide = seuil côté site du produit")

    class Meta:
        unique_together = ("site", "produit")
        ordering = ["produit__nom"]
        verbose_name = "Stock du site"
        verbose_name_plural = "Stocks des sites"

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
    """Le contrôleur note ce qui a été utilisé sur son site."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="utilisations")
    produit = models.ForeignKey(Produit, on_delete=models.PROTECT, related_name="utilisations")
    quantite = models.PositiveIntegerField("Quantité utilisée")
    date = models.DateTimeField(default=timezone.now)
    controleur = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="utilisations")
    note = models.CharField("Note", max_length=255, blank=True)

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "Utilisation sur site"

    def __str__(self):
        return f"{self.site} — {self.produit.nom} × {self.quantite}"

    @property
    def valeur(self):
        return self.quantite * self.produit.prix_unitaire


class Signalement(models.Model):
    """Manque signalé par le contrôleur (ou automatique quand le seuil du site est atteint)."""

    MANQUE = "manque"
    SEUIL = "seuil"
    RECEPTION = "reception"
    TYPES = [
        (MANQUE, "Manque signalé"),
        (SEUIL, "Seuil du site atteint"),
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
    """Liste de base : ce qu'on livre normalement à un site chaque mois."""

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
