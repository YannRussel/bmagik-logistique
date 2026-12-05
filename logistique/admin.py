from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin

from .models import LigneSortie, MouvementStock, Produit, Profil, Signalement, Site, Sortie, StockSite, Utilisation

User = get_user_model()


class ProfilInline(admin.StackedInline):
    model = Profil
    can_delete = False
    verbose_name_plural = "Rôle dans Bmagik"


admin.site.unregister(User)


@admin.register(User)
class UtilisateurAdmin(UserAdmin):
    inlines = [ProfilInline]
    list_display = ("username", "first_name", "last_name", "email", "role", "is_active")

    @admin.display(description="Rôle")
    def role(self, obj):
        if obj.is_superuser:
            return "Super admin (Django)"
        return getattr(getattr(obj, "profil", None), "get_role_display", lambda: "—")()


@admin.register(Produit)
class ProduitAdmin(admin.ModelAdmin):
    list_display = ("reference", "nom", "categorie", "stock", "seuil_alerte", "seuil_site", "prix_unitaire", "actif")
    list_filter = ("categorie", "actif")
    search_fields = ("reference", "nom")
    readonly_fields = ("stock",)


@admin.register(Site)
class SiteAdmin(admin.ModelAdmin):
    list_display = ("nom", "type_site", "zone", "controleur", "actif")
    list_filter = ("type_site", "actif")
    search_fields = ("nom", "zone")


class LigneInline(admin.TabularInline):
    model = LigneSortie
    extra = 0
    readonly_fields = ("produit", "quantite_envoyee", "quantite_recue", "prix_unitaire")
    can_delete = False


@admin.register(Sortie)
class SortieAdmin(admin.ModelAdmin):
    list_display = ("numero", "site", "date_sortie", "statut", "recu_par", "date_reception", "email_envoye")
    list_filter = ("statut", "site")
    inlines = [LigneInline]
    readonly_fields = ("numero", "statut", "recu_par", "date_reception", "email_envoye")


@admin.register(MouvementStock)
class MouvementAdmin(admin.ModelAdmin):
    list_display = ("date", "produit", "type", "quantite", "stock_apres", "utilisateur", "note")
    list_filter = ("type",)

    def has_add_permission(self, request):
        return False  # tout passe par l'application pour garder un stock juste

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(StockSite)
class StockSiteAdmin(admin.ModelAdmin):
    list_display = ("site", "produit", "quantite", "seuil")
    list_filter = ("site",)
    readonly_fields = ("quantite",)


@admin.register(Utilisation)
class UtilisationAdmin(admin.ModelAdmin):
    list_display = ("date", "site", "produit", "quantite", "controleur", "note")
    list_filter = ("site",)

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Signalement)
class SignalementAdmin(admin.ModelAdmin):
    list_display = ("cree_le", "site", "produit", "type", "statut", "cree_par")
    list_filter = ("statut", "type", "site")


from .models import PushAbonnement  # noqa: E402


@admin.register(PushAbonnement)
class PushAbonnementAdmin(admin.ModelAdmin):
    list_display = ("user", "appareil", "cree_le", "dernier_envoi")
    readonly_fields = ("endpoint", "p256dh", "auth", "appareil", "cree_le", "dernier_envoi")


from .models import BonEntree, Fournisseur, LigneEntree  # noqa: E402


@admin.register(Fournisseur)
class FournisseurAdmin(admin.ModelAdmin):
    list_display = ("nom", "contact", "telephone", "email", "actif")
    search_fields = ("nom", "contact", "produits_fournis")


class LigneEntreeInline(admin.TabularInline):
    model = LigneEntree
    extra = 0
    readonly_fields = ("produit", "quantite", "prix_achat", "nouveau_produit")
    can_delete = False


@admin.register(BonEntree)
class BonEntreeAdmin(admin.ModelAdmin):
    list_display = ("numero", "date", "fournisseur", "reference_fournisseur", "cree_par")
    list_filter = ("fournisseur",)
    inlines = [LigneEntreeInline]
    readonly_fields = ("numero",)


#################### Ajout des lignes pour la gestion des commandes et tout

from .models import DemandeAppro, DotationSite, LigneDemande  # noqa: E402


class LigneDemandeInline(admin.TabularInline):
    model = LigneDemande
    extra = 0  # modifiable et supprimable, pour pouvoir corriger


@admin.register(DemandeAppro)
class DemandeApproAdmin(admin.ModelAdmin):
    list_display = ("numero", "site", "type", "mois", "statut", "cree_par", "cree_le")
    list_filter = ("statut", "type", "site")
    search_fields = ("numero", "site__nom")
    inlines = [LigneDemandeInline]
    readonly_fields = ("numero",)


@admin.register(DotationSite)
class DotationSiteAdmin(admin.ModelAdmin):
    list_display = ("site", "produit", "quantite")
    list_filter = ("site",)

# ── Ventes directes ──
from .models import EncaissementVente, Kit, LigneKit, LigneProforma, LigneVente, Proforma, Vente  # noqa: E402


class LigneVenteInline(admin.TabularInline):
    model = LigneVente
    extra = 0


class EncaissementInline(admin.TabularInline):
    model = EncaissementVente
    extra = 0


@admin.register(Vente)
class VenteAdmin(admin.ModelAdmin):
    list_display = ("numero", "date_vente", "client_nom", "client", "statut", "statut_paiement")
    list_filter = ("statut", "statut_paiement")
    search_fields = ("client_nom", "client_telephone")
    inlines = [LigneVenteInline, EncaissementInline]


class LigneProformaInline(admin.TabularInline):
    model = LigneProforma
    extra = 0


@admin.register(Proforma)
class ProformaAdmin(admin.ModelAdmin):
    list_display = ("numero", "date_creation", "client_nom", "statut")
    inlines = [LigneProformaInline]


class LigneKitInline(admin.TabularInline):
    model = LigneKit
    extra = 1


@admin.register(Kit)
class KitAdmin(admin.ModelAdmin):
    list_display = ("nom", "prix_kit", "est_actif")
    inlines = [LigneKitInline]


from .models import AdresseNotification  # noqa: E402


@admin.register(AdresseNotification)
class AdresseNotificationAdmin(admin.ModelAdmin):
    list_display = ("email", "nom", "active")
