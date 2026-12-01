"""
Remplit la base avec des données de démonstration (produits, sites, utilisateurs, livraisons).

    python manage.py seed_demo
"""
import random
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.utils import timezone

from logistique.models import (BonEntree, Fournisseur, DemandeAppro, DotationSite, Produit, Profil, Signalement, Site, Sortie, StockSite,
                               Utilisation)
from logistique.services import (StockError, confirmer_reception, creer_demande, creer_entree, creer_sortie, entree_stock,
                                 noter_utilisation, signaler_manque)

PRODUITS = [
    ("Nettoyant magique 1 L", "entretien", "flacon", 2500, 20),
    ("Libala", "entretien", "bidon", 3500, 30),
    ("Magic'cuv", "entretien", "flacon", 3000, 25),
    ("Javel 5 L", "entretien", "bidon", 4000, 15),
    ("Désinfectant sol", "entretien", "bidon", 4500, 15),
    ("Microfibre", "consommable", "pièce", 1500, 50),
    ("Gants", "consommable", "paire", 1000, 50),
    ("Sacs poubelle 100 L", "consommable", "rouleau", 2000, 40),
    ("Papier toilette", "consommable", "paquet", 3000, 30),
    ("Balai plat", "materiel", "pièce", 8000, 5),
    ("Pulvérisateur vide", "materiel", "pièce", 1500, 20),
    ("Seau essoreur", "materiel", "pièce", 12000, 4),
]

SITES = [
    ("Résidence Les Balcons", "residence", "Centre-ville", "ndzie"),
    ("CHU", "hopital", "Moungali", "malanda"),
    ("Musée Mpila", "culture", "Mpila", "okouri"),
    ("Braza Mall", "commerce", "Centre-ville", "koubemba"),
    ("Tour Nabemba", "bureau", "Centre-ville", "yoka"),
    ("Clinique Verano", "hopital", "Bacongo", "sita"),
]

CONTROLEURS = {
    "ndzie": ("Paul", "Ndzié"), "malanda": ("Grâce", "Malanda"), "okouri": ("Jean", "Okouri"),
    "koubemba": ("Serge", "Koubemba"), "yoka": ("Chantal", "Yoka"), "sita": ("Ruth", "Sita"),
}


class Command(BaseCommand):
    help = "Crée des données de démonstration"

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="Supprime d'abord les données existantes")

    def handle(self, *args, **opts):
        User = get_user_model()
        if opts["reset"]:
            Signalement.objects.all().delete()
            Sortie.objects.update(demande=None)
            DemandeAppro.objects.all().delete()
            BonEntree.objects.all().delete()
            DotationSite.objects.all().delete()
            Utilisation.objects.all().delete()
            StockSite.objects.all().delete()
            Sortie.objects.all().delete()
            Produit.objects.all().delete()
            Site.objects.all().delete()

        random.seed(42)

        def compte(username, prenom, nom, role, mdp, email, tel, superuser=False):
            u, cree = User.objects.get_or_create(username=username, defaults={
                "first_name": prenom, "last_name": nom, "email": email,
                "is_staff": superuser, "is_superuser": superuser,
            })
            if cree:
                u.set_password(mdp)
                u.save()
            Profil.objects.update_or_create(user=u, defaults={"role": role, "telephone": tel})
            return u

        admin = compte("admin", "Jessica", "Elota", Profil.SUPER_ADMIN, "admin123", "direction@example.com", "060000001", True)
        mag = compte("magasinier", "Didier", "Mabiala", Profil.MAGASINIER, "magasin123", "magasin@example.com", "060000002")
        ctrls = {
            k: compte(k, p, n, Profil.CONTROLEUR, "controle123", f"{k}@example.com", f"0600000{i:02d}")
            for i, (k, (p, n)) in enumerate(CONTROLEURS.items(), start=10)
        }

        general = compte("general", "Arsène", "Mavoungou", Profil.CONTROLEUR_GENERAL, "controle123",
                         "general@example.com", "060000020")

        produits = []
        for nom, cat, unite, prix, seuil in PRODUITS:
            p, _ = Produit.objects.get_or_create(nom=nom, defaults={
                "categorie": cat, "unite": unite, "prix_unitaire": prix, "seuil_alerte": seuil,
                "seuil_site": max(2, seuil // 8),
            })
            produits.append(p)

        sites = []
        for nom, type_site, zone, ctrl in SITES:
            s, _ = Site.objects.get_or_create(nom=nom, defaults={
                "type_site": type_site, "zone": zone, "controleur": ctrls[ctrl],
            })
            sites.append(s)

        fournisseurs = [
            Fournisseur.objects.get_or_create(nom=nom, defaults=d)[0] for nom, d in [
                ("B.Magik", {"contact": "Service commercial", "telephone": "06 500 10 10", "adresse": "Brazzaville",
                             "produits_fournis": "Nettoyant magique, Magic'cuv, Libala"}),
                ("Congo Hygiène Distribution", {"contact": "M. Batchi", "telephone": "05 520 33 44",
                                                "email": "commandes@example.com", "adresse": "Avenue de la Paix, Poto-Poto",
                                                "niu": "M2026000123456", "produits_fournis": "Javel, désinfectant, gants, microfibre"}),
                ("Brazza Emballages", {"contact": "Mme Ngoma", "telephone": "06 611 22 00",
                                       "produits_fournis": "Sacs poubelle, papier toilette"}),
            ]
        ]

        # Liste de base : 4 à 6 produits par site
        for site in sites:
            for p in random.sample(produits[:9], random.randint(4, 6)):
                DotationSite.objects.get_or_create(site=site, produit=p, defaults={"quantite": random.randint(3, 12)})

        if Sortie.objects.exists():
            self.stdout.write(self.style.WARNING("Des sorties existent déjà : historique non régénéré (utilisez --reset)."))
            return

        maintenant = timezone.now()
        debut = maintenant - timedelta(days=45)
        for p in produits:
            entree_stock(p, random.randint(120, 260) if p.categorie != "materiel" else random.randint(15, 40),
                         admin, "Stock initial", date=debut)

        # 45 jours d'activité
        for jour in range(44, 0, -1):
            date = maintenant - timedelta(days=jour, hours=random.randint(0, 6))
            if jour % 9 == 0:
                f = random.choice(fournisseurs)
                creer_entree(f, [{"produit": p.pk, "quantite": random.randint(30, 80), "prix": p.prix_unitaire - 200}
                                 for p in random.sample(produits, 4)], mag, date=date,
                             reference_fournisseur=f"FAC-{date:%m%d}-{random.randint(10, 99)}")
            for site in random.sample(sites, random.randint(1, 2)):
                choix = random.sample(produits, random.randint(2, 5))
                lignes = []
                for p in choix:
                    p.refresh_from_db()
                    qte = min(random.randint(2, 12), max(p.stock - 5, 0))
                    if qte > 0:
                        lignes.append((p.pk, qte))
                if not lignes:
                    continue
                sortie = creer_sortie(site, lignes, mag, date=date)
                recues = {}
                for l in sortie.lignes.all():
                    # environ 1 ligne sur 8 arrive incomplète
                    recues[l.pk] = l.quantite_envoyee if random.random() > .12 else max(l.quantite_envoyee - random.randint(1, 3), 0)
                commentaire = "" if all(recues[l.pk] == l.quantite_envoyee for l in sortie.lignes.all()) else "Colis incomplet à l'arrivée"
                confirmer_reception(sortie, site.controleur, recues, commentaire,
                                    date=date + timedelta(hours=random.randint(1, 5)), envoyer_email=False)

            # chaque jour, les contrôleurs notent ce qu'ils ont utilisé
            for site in sites:
                for ss in StockSite.objects.filter(site=site, quantite__gt=0).select_related("produit"):
                    if random.random() < .25:
                        qte = random.randint(1, max(1, ss.quantite // 6))
                        try:
                            noter_utilisation(site, ss.produit, qte, site.controleur, "",
                                              date=date + timedelta(hours=7), envoyer_email=False)
                        except StockError:
                            pass

        # quelques livraisons encore en route
        for site in sites[:3]:
            lignes = []
            for p in random.sample(produits[:9], 3):
                p.refresh_from_db()
                if p.stock > 3:
                    lignes.append((p.pk, min(random.randint(3, 8), p.stock - 2)))
            if lignes:
                creer_sortie(site, lignes, mag)

        # Demandes d'approvisionnement en attente (une mensuelle pré-remplie, une complémentaire)
        from logistique.views import mois_par_defaut_demande
        s0 = sites[1]
        creer_demande(s0, [(d.produit_id, d.quantite) for d in s0.dotations.all()], s0.controleur,
                      DemandeAppro.MENSUELLE, mois_par_defaut_demande(), "Demande de fin de mois", prevenir=False)
        creer_demande(sites[4], [(produits[6].pk, 10), (produits[7].pk, 5), (produits[0].pk, 4)], general,
                      DemandeAppro.COMPLEMENTAIRE, None, "Grand nettoyage prévu samedi", prevenir=False)

        # anciens signalements traités (on ne garde ouverts que les plus récents)
        Signalement.objects.filter(cree_le__lt=maintenant - timedelta(days=4)).update(
            statut=Signalement.TRAITE, traite_par=mag, traite_le=maintenant - timedelta(days=3),
            reponse="Réapprovisionné")
        signaler_manque(sites[3], produits[8], ctrls["koubemba"], 20,
                        "Plus de papier toilette dans les sanitaires du 1er étage.", envoyer_email=False)

        # quelques articles en alerte pour la démo
        for p in produits[:3]:
            p.refresh_from_db()
            from logistique.services import ajuster_stock
            ajuster_stock(p, max(int(p.seuil_alerte * random.choice([.25, .5, .8])), 1), admin, "Inventaire mensuel")

        self.stdout.write(self.style.SUCCESS(
            "Données de démo créées.\n"
            "Connexion avec le téléphone + mot de passe :\n"
            "  Super admin : 06 000 00 01 / admin123\n"
            "  Magasinier  : 06 000 00 02 / magasin123\n"
            "  Contrôleur général : 06 000 00 20 / controle123\n"
            "  Sous-contrôleurs : 06 000 00 10 à 06 000 00 15 / controle123"
        ))
