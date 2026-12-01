from django.utils import timezone
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Produit, Profil, Signalement, Site, Sortie, StockSite, Utilisation
from .services import (StockError, annuler_sortie, confirmer_reception, creer_sortie, definir_seuil_site,
                       entree_stock, noter_utilisation, signaler_manque)


class FluxCompletTests(TestCase):
    def setUp(self):
        U = get_user_model()
        self.admin = U.objects.create_superuser("admin", "boss@ex.com", "x")
        self.mag = U.objects.create_user("mag", "mag@ex.com", "x")
        Profil.objects.create(user=self.mag, role=Profil.MAGASINIER)
        self.ctrl = U.objects.create_user("ctrl", "ctrl@ex.com", "x")
        Profil.objects.create(user=self.ctrl, role=Profil.CONTROLEUR)
        self.autre = U.objects.create_user("autre", "autre@ex.com", "x")
        Profil.objects.create(user=self.autre, role=Profil.CONTROLEUR)

        self.site = Site.objects.create(nom="CHU", controleur=self.ctrl, emails_notification="client@ex.com")
        self.p1 = Produit.objects.create(nom="Libala", prix_unitaire=3500, seuil_alerte=10)
        self.p2 = Produit.objects.create(nom="Gants", prix_unitaire=1000, seuil_alerte=10)
        entree_stock(self.p1, 50, self.mag)
        entree_stock(self.p2, 30, self.mag)

    def test_sortie_baisse_le_stock(self):
        creer_sortie(self.site, [(self.p1.pk, 10), (self.p2.pk, 5)], self.mag)
        self.p1.refresh_from_db()
        self.p2.refresh_from_db()
        self.assertEqual((self.p1.stock, self.p2.stock), (40, 25))
        self.assertEqual(self.p1.reference, "REL-001")

    def test_stock_insuffisant(self):
        with self.assertRaises(StockError):
            creer_sortie(self.site, [(self.p1.pk, 999)], self.mag)

    def test_reception_partielle_email_et_cout(self):
        s = creer_sortie(self.site, [(self.p1.pk, 10), (self.p2.pk, 5)], self.mag)
        l1, l2 = s.lignes.order_by("id")
        with self.captureOnCommitCallbacks(execute=True):
            confirmer_reception(s, self.ctrl, {l1.pk: 8, l2.pk: 5}, "2 bidons manquants")
        s.refresh_from_db()
        self.assertEqual(s.statut, Sortie.PARTIELLE)
        self.assertEqual(s.valeur_recue, 8 * 3500 + 5 * 1000)
        self.assertEqual(s.valeur_ecart, 2 * 3500)
        self.assertTrue(s.email_envoye)
        # 2 emails : un avec prix pour le super admin, un sans prix pour les autres
        self.assertEqual(len(mail.outbox), 2)
        admin_mail = next(m for m in mail.outbox if "boss@ex.com" in m.to)
        autres = next(m for m in mail.outbox if "client@ex.com" in m.to)
        self.assertIn("FCFA", admin_mail.body)
        self.assertNotIn("FCFA", autres.body)

    def test_annulation_remet_en_stock(self):
        s = creer_sortie(self.site, [(self.p1.pk, 10)], self.mag)
        annuler_sortie(s, self.mag)
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.stock, 50)

    def test_double_confirmation_impossible(self):
        s = creer_sortie(self.site, [(self.p1.pk, 1)], self.mag)
        confirmer_reception(s, self.ctrl, {s.lignes.get().pk: 1}, envoyer_email=False)
        with self.assertRaises(StockError):
            confirmer_reception(s, self.ctrl, {}, envoyer_email=False)

    def test_vues_et_permissions(self):
        s = creer_sortie(self.site, [(self.p1.pk, 4)], self.mag)
        ligne = s.lignes.get()

        # Un autre contrôleur ne voit pas ce bon
        self.client.force_login(self.autre)
        self.assertEqual(self.client.get(reverse("sortie_detail", args=[s.pk])).status_code, 404)
        self.assertRedirects(self.client.get(reverse("produit_list")), reverse("dashboard"), target_status_code=302)

        # Le bon contrôleur confirme depuis la page
        self.client.force_login(self.ctrl)
        self.assertRedirects(self.client.get(reverse("dashboard")), reverse("reception_list"))
        r = self.client.post(reverse("reception", args=[s.pk]), {f"recu_{ligne.pk}": "1", f"qte_{ligne.pk}": "4"})
        self.assertRedirects(r, reverse("sortie_detail", args=[s.pk]))
        s.refresh_from_db()
        self.assertEqual(s.statut, Sortie.RECUE)

        # Le magasinier n'a pas accès aux rapports d'argent
        self.client.force_login(self.mag)
        self.assertEqual(self.client.get(reverse("rapport")).status_code, 302)

        # Le super admin voit toutes les pages
        self.client.force_login(self.admin)
        for name in ["dashboard", "produit_list", "site_list", "sortie_list", "reception_list",
                     "mouvement_list", "rapport", "rapport_export", "sortie_create", "entree_create",
                     "produit_create", "site_create", "signalement_list", "demande_list",
                     "user_list", "user_create", "appro_mois", "appro_mois_excel", "dotation_import",
                     "modele_dotations"]:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        for name, pk in [("site_detail", self.site.pk), ("produit_detail", self.p1.pk), ("sortie_detail", s.pk),
                         ("user_update", self.ctrl.pk)]:
            self.assertEqual(self.client.get(reverse(name, args=[pk])).status_code, 200, name)

    def test_creation_sortie_par_formulaire(self):
        self.client.force_login(self.mag)
        r = self.client.post(reverse("sortie_create"), {
            "site": self.site.pk, "produit": [self.p1.pk, self.p2.pk], "quantite": ["3", "2"], "note": "",
        })
        s = Sortie.objects.get()
        self.assertRedirects(r, reverse("sortie_detail", args=[s.pk]))
        self.assertEqual(s.nb_articles, 5)


class CoteSiteTests(TestCase):
    """Stock du site, seuils, utilisations, signalements, rôles."""

    def setUp(self):
        U = get_user_model()
        self.admin = U.objects.create_superuser("admin", "boss@ex.com", "x")
        self.mag = U.objects.create_user("mag", "mag@ex.com", "x")
        Profil.objects.create(user=self.mag, role=Profil.MAGASINIER)
        self.ctrl = U.objects.create_user("ctrl", "ctrl@ex.com", "x")
        Profil.objects.create(user=self.ctrl, role=Profil.CONTROLEUR)
        self.site = Site.objects.create(nom="CHU", controleur=self.ctrl)
        self.p = Produit.objects.create(nom="Javel", prix_unitaire=4000, seuil_alerte=10, seuil_site=5)
        entree_stock(self.p, 100, self.mag)

    def _livrer(self, qte, recu=None):
        s = creer_sortie(self.site, [(self.p.pk, qte)], self.mag)
        confirmer_reception(s, self.ctrl, {s.lignes.get().pk: qte if recu is None else recu}, "manque",
                            envoyer_email=False)
        return s

    def test_reception_remplit_le_stock_du_site(self):
        self._livrer(12)
        self.assertEqual(StockSite.objects.get(site=self.site, produit=self.p).quantite, 12)

    def test_reception_partielle_cree_un_signalement(self):
        self._livrer(12, recu=9)
        sig = Signalement.objects.get()
        self.assertEqual(sig.type, Signalement.RECEPTION)
        self.assertIn("3 manquant", sig.message)

    def test_utilisation_baisse_le_stock_et_signale_le_seuil(self):
        self._livrer(12)
        with self.captureOnCommitCallbacks(execute=True):
            noter_utilisation(self.site, self.p, 4, self.ctrl)       # reste 8 > 5 : rien
        self.assertFalse(Signalement.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            noter_utilisation(self.site, self.p, 4, self.ctrl)       # reste 4 <= 5 : signalement auto
        sig = Signalement.objects.get()
        self.assertEqual(sig.type, Signalement.SEUIL)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("mag@ex.com", mail.outbox[0].to)
        noter_utilisation(self.site, self.p, 1, self.ctrl)           # pas de doublon tant qu'il est ouvert
        self.assertEqual(Signalement.objects.count(), 1)
        with self.assertRaises(StockError):
            noter_utilisation(self.site, self.p, 99, self.ctrl)      # pas plus que ce qu'il y a

    def test_seuil_propre_au_site(self):
        definir_seuil_site(self.site, self.p, 20)
        self._livrer(15)
        self.assertEqual(StockSite.objects.get().statut, "alerte")

    def test_reapprovisionnement_ferme_le_signalement(self):
        sig = signaler_manque(self.site, self.p, self.ctrl, 10, "plus rien", envoyer_email=False)
        self.client.force_login(self.mag)
        r = self.client.get(reverse("sortie_create") + f"?signalement={sig.pk}")
        self.assertContains(r, "Réapprovisionnement")
        self.client.post(reverse("sortie_create"), {"site": self.site.pk, "produit": [self.p.pk],
                                                    "quantite": ["10"], "signalement": [sig.pk]})
        sig.refresh_from_db()
        self.assertEqual(sig.statut, Signalement.TRAITE)
        self.assertIsNotNone(sig.sortie)

    def test_controleur_limite_a_son_role(self):
        self._livrer(10)
        self.client.force_login(self.ctrl)
        for name in ["reception_list", "mon_stock", "utilisation_create", "demande_create", "demande_list",
                     "signalement_list"]:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        # Pas d'accès aux pages du magasin
        for name in ["produit_list", "site_list", "sortie_list", "sortie_create", "user_list", "rapport"]:
            self.assertNotEqual(self.client.get(reverse(name)).status_code, 200, name)
        self.assertNotEqual(self.client.get(reverse("site_detail", args=[self.site.pk])).status_code, 200)
        # Noter une utilisation depuis la page
        self.client.post(reverse("utilisation_create"), {"site": self.site.pk, f"qte_{self.p.pk}": "3"})
        self.assertEqual(StockSite.objects.get().quantite, 7)
        self.assertEqual(Utilisation.objects.get().quantite, 3)
        # « Signaler un manque » mène maintenant à une demande à plusieurs lignes
        r = self.client.get(reverse("signalement_create"))
        self.assertIn(reverse("demande_create"), r["Location"])

    def test_creation_utilisateur_et_role(self):
        self.client.force_login(self.admin)
        site2 = Site.objects.create(nom="Braza Mall")
        r = self.client.post(reverse("user_create"), {
            "first_name": "Serge", "username": "", "email": "s@ex.com", "role": "controleur",
            "telephone": "+242 06 555 44 33",
            "sites": [site2.pk], "password": "secret12", "is_active": "on",
        })
        self.assertRedirects(r, reverse("user_list"))
        u = get_user_model().objects.get(username="065554433")
        self.assertEqual(u.profil.role, Profil.CONTROLEUR)
        site2.refresh_from_db()
        self.assertEqual(site2.controleur, u)
        self.assertTrue(u.check_password("secret12"))
        self.assertEqual(u.profil.telephone, "065554433")
        # Connexion avec le téléphone, quelle que soit l'écriture
        self.client.logout()
        for numero in ["06 555 44 33", "065554433", "+242065554433"]:
            r = self.client.post(reverse("login"), {"username": numero, "password": "secret12"})
            self.assertRedirects(r, reverse("dashboard"), fetch_redirect_response=False, msg_prefix=numero)
            self.client.logout()
        r = self.client.post(reverse("login"), {"username": "065554433", "password": "mauvais"})
        self.assertContains(r, "incorrect")
        # Le magasinier ne gère pas les utilisateurs
        self.client.force_login(self.mag)
        self.assertEqual(self.client.get(reverse("user_list")).status_code, 302)


class ImportExcelTests(TestCase):
    def setUp(self):
        U = get_user_model()
        self.mag = U.objects.create_user("mag", "mag@ex.com", "x")
        Profil.objects.create(user=self.mag, role=Profil.MAGASINIER)
        self.client.force_login(self.mag)

    def _fichier(self, lignes):
        import io
        from django.core.files.uploadedfile import SimpleUploadedFile
        from openpyxl import load_workbook
        from .importation import generer_modele
        wb = load_workbook(io.BytesIO(generer_modele()))
        ws = wb["Produits"]
        for r, ligne in enumerate(lignes, start=3):
            for c, v in enumerate(ligne, start=1):
                ws.cell(row=r, column=c, value=v)
        buf = io.BytesIO()
        wb.save(buf)
        return SimpleUploadedFile("produits.xlsx", buf.getvalue())

    def test_modele_telechargeable(self):
        r = self.client.get(reverse("modele_excel"))
        self.assertEqual(r.status_code, 200)
        self.assertIn("spreadsheetml", r["Content-Type"])

    def test_import_ok_puis_mise_a_jour(self):
        f = self._fichier([
            [None, "Libala", "Produit d'entretien", "bidon", 3500, 30, 20],
            ["", "Gants", "consommable", "paire", "1 000 FCFA", None, None],
        ])
        r = self.client.post(reverse("produit_import"), {"fichier": f})
        self.assertContains(r, "Import terminé")
        lib = Produit.objects.get(nom="Libala")
        self.assertEqual((lib.stock, lib.prix_unitaire, lib.seuil_alerte), (30, 3500, 20))
        gants = Produit.objects.get(nom="Gants")
        self.assertEqual((gants.categorie, gants.prix_unitaire, gants.stock, gants.seuil_alerte), ("consommable", 1000, 0, 10))
        # La ligne EXEMPLE n'est pas importée
        self.assertFalse(Produit.objects.filter(nom="Javel 5 L").exists())
        # Réimport : mise à jour, pas de doublon
        f = self._fichier([[lib.reference, "Libala", "Produit d'entretien", "bidon", 3800, 25, 20]])
        self.client.post(reverse("produit_import"), {"fichier": f})
        lib.refresh_from_db()
        self.assertEqual((Produit.objects.count(), lib.prix_unitaire, lib.stock), (2, 3800, 25))

    def test_erreurs_rien_importe(self):
        f = self._fichier([
            [None, "Libala", "Produit d'entretien", "bidon", 3500, 30, 20],
            [None, "", "Truc", "", "abc", None, None],
        ])
        r = self.client.post(reverse("produit_import"), {"fichier": f})
        self.assertContains(r, "été importé. Corrigez")
        self.assertContains(r, "Ligne 4")
        self.assertEqual(Produit.objects.count(), 0)

    def test_mauvais_fichier(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        r = self.client.post(reverse("produit_import"), {"fichier": SimpleUploadedFile("x.xlsx", b"pas un excel")})
        self.assertContains(r, "pas un fichier Excel")


class NotificationsTests(TestCase):
    """Alertes sur téléphone : on intercepte l'envoi réseau, mais signature + chiffrement sont réels."""

    def setUp(self):
        import base64
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        U = get_user_model()
        self.admin = U.objects.create_superuser("admin", "boss@ex.com", "x")
        self.mag = U.objects.create_user("mag", "mag@ex.com", "x")
        Profil.objects.create(user=self.mag, role=Profil.MAGASINIER)
        self.ctrl = U.objects.create_user("ctrl", "ctrl@ex.com", "x")
        Profil.objects.create(user=self.ctrl, role=Profil.CONTROLEUR)
        self.site = Site.objects.create(nom="CHU", controleur=self.ctrl)
        self.p = Produit.objects.create(nom="Javel", prix_unitaire=4000, seuil_alerte=10, seuil_site=5)
        entree_stock(self.p, 30, self.mag)

        # Faux navigateur : vraie paire de clés comme en produit
        b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
        cle = ec.generate_private_key(ec.SECP256R1())
        pub = cle.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        self.keys = {"p256dh": b64(pub), "auth": b64(b"0123456789abcdef")}

    def _abonner(self, user, n):
        from .models import PushAbonnement
        return PushAbonnement.objects.create(user=user, endpoint=f"https://fcm.googleapis.com/fcm/send/{user.username}{n}",
                                             **self.keys)

    def _capturer(self):
        """Remplace l'appel réseau par une capture ; retourne la liste des envois."""
        from unittest import mock
        envois = []

        class Rep:
            status_code = 201
            reason = "Created"
            text = ""
            headers = {}

        def faux_post(url, data=None, headers=None, timeout=None, **kw):
            envois.append({"url": url, "headers": headers, "data": data})
            return Rep()
        patch = mock.patch("requests.post", side_effect=faux_post)
        patch.start()
        self.addCleanup(patch.stop)
        return envois

    @override_settings(PUSH_SYNCHRONE=True)
    def test_alertes_metier(self):
        envois = self._capturer()
        self._abonner(self.mag, 1)
        self._abonner(self.ctrl, 1)
        mag_url, ctrl_url = "fcm.googleapis.com/fcm/send/mag1", "fcm.googleapis.com/fcm/send/ctrl1"

        # 1. Sortie vers le site : le contrôleur est prévenu ; le magasin passe sous le seuil (30 -> 8)
        with self.captureOnCommitCallbacks(execute=True):
            s = creer_sortie(self.site, [(self.p.pk, 22)], self.mag)
        urls = [e["url"] for e in envois]
        self.assertTrue(any(ctrl_url in u for u in urls), "contrôleur prévenu de la livraison")
        self.assertTrue(any(mag_url in u for u in urls), "magasin prévenu du stock bas")
        # Le message part bien signé et chiffré
        h = envois[0]["headers"]
        self.assertIn("vapid", h.get("Authorization", "").lower())
        self.assertEqual(h.get("Content-Encoding"), "aes128gcm")
        self.assertTrue(envois[0]["data"])

        # 2. Réception incomplète : la gestion est prévenue
        envois.clear()
        with self.captureOnCommitCallbacks(execute=True):
            confirmer_reception(s, self.ctrl, {s.lignes.get().pk: 20}, "2 manquants")
        self.assertTrue(any(mag_url in e["url"] for e in envois))

        # 3. Utilisation qui passe sous le seuil du site : signalement -> gestion
        envois.clear()
        with self.captureOnCommitCallbacks(execute=True):
            noter_utilisation(self.site, self.p, 16, self.ctrl)
        self.assertTrue(any(mag_url in e["url"] for e in envois))
        self.assertFalse(any(ctrl_url in e["url"] for e in envois), "le contrôleur ne reçoit pas les alertes du magasin")

    @override_settings(PUSH_SYNCHRONE=True)
    def test_appareil_desinstalle_supprime(self):
        from unittest import mock
        from .models import PushAbonnement
        from .notifications import envoyer
        self._abonner(self.mag, 1)

        class Rep:
            status_code = 410
            reason = "Gone"
            text = "gone"
            headers = {}
        with mock.patch("requests.post", return_value=Rep()):
            envoyer([self.mag.pk], "t", "m")
        self.assertFalse(PushAbonnement.objects.exists())

    def test_pages_et_abonnement(self):
        import json as _json
        from .models import PushAbonnement
        self.assertEqual(self.client.get(reverse("manifest")).status_code, 200)
        r = self.client.get(reverse("service_worker"))
        self.assertEqual(r["Service-Worker-Allowed"], "/")
        self.assertContains(r, "showNotification")

        self.client.force_login(self.ctrl)
        self.assertContains(self.client.get(reverse("notifications")), "Activer les alertes")
        sub = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": self.keys}
        r = self.client.post(reverse("push_abonner"), _json.dumps(sub), content_type="application/json")
        self.assertEqual(r.json()["ok"], True)
        self.client.post(reverse("push_abonner"), _json.dumps(sub), content_type="application/json")  # pas de doublon
        self.assertEqual(PushAbonnement.objects.filter(user=self.ctrl).count(), 1)
        r = self.client.post(reverse("push_abonner"), _json.dumps({"endpoint": "http://x"}), content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.client.post(reverse("push_desabonner"), _json.dumps({"endpoint": sub["endpoint"]}),
                         content_type="application/json")
        self.assertFalse(PushAbonnement.objects.exists())



class ApprovisionnementTests(TestCase):
    """Contrôleur général / sous-contrôleurs, liste de base, demandes multi-lignes, fichier du mois."""

    def setUp(self):
        U = get_user_model()
        self.admin = U.objects.create_superuser("admin", "boss@ex.com", "x")
        self.mag = U.objects.create_user("mag", "mag@ex.com", "x")
        Profil.objects.create(user=self.mag, role=Profil.MAGASINIER)
        self.general = U.objects.create_user("gen", "gen@ex.com", "x")
        Profil.objects.create(user=self.general, role=Profil.CONTROLEUR_GENERAL)
        self.sous = U.objects.create_user("sous", "sous@ex.com", "x")
        Profil.objects.create(user=self.sous, role=Profil.CONTROLEUR)
        self.site1 = Site.objects.create(nom="CHU", controleur=self.sous)
        self.site2 = Site.objects.create(nom="Braza Mall")  # pas au sous-contrôleur
        self.javel = Produit.objects.create(nom="Javel", prix_unitaire=4000)
        self.gants = Produit.objects.create(nom="Gants", prix_unitaire=1000)
        self.papier = Produit.objects.create(nom="Papier", prix_unitaire=3000)
        for p in (self.javel, self.gants, self.papier):
            entree_stock(p, 200, self.mag)

    def test_visibilite_des_controleurs(self):
        s2 = creer_sortie(self.site2, [(self.javel.pk, 3)], self.mag)
        # Le sous-contrôleur ne voit pas Braza Mall
        self.client.force_login(self.sous)
        self.assertEqual(self.client.get(reverse("sortie_detail", args=[s2.pk])).status_code, 404)
        self.assertNotContains(self.client.get(reverse("demande_create")), "Braza Mall")
        # Le contrôleur général voit tout et peut réceptionner partout
        self.client.force_login(self.general)
        self.assertContains(self.client.get(reverse("demande_create")), "Braza Mall")
        l = s2.lignes.get()
        r = self.client.post(reverse("reception", args=[s2.pk]), {f"recu_{l.pk}": "1", f"qte_{l.pk}": "3"})
        self.assertRedirects(r, reverse("sortie_detail", args=[s2.pk]))
        s2.refresh_from_db()
        self.assertEqual(s2.statut, Sortie.RECUE)
        self.assertEqual(self.client.get(reverse("appro_mois")).status_code, 200)

    def test_demande_plusieurs_produits_puis_sortie(self):
        from .models import DemandeAppro
        self.client.force_login(self.sous)
        r = self.client.post(reverse("demande_create"), {
            "site": self.site1.pk, "type": "complementaire", "mois": "2026-10-01",
            "produit": [self.javel.pk, self.gants.pk, self.papier.pk, self.javel.pk],
            "quantite": ["5", "10", "3", "2"], "message": "urgent",
        })
        d = DemandeAppro.objects.get()
        self.assertRedirects(r, reverse("demande_detail", args=[d.pk]))
        self.assertEqual(d.lignes.count(), 3)  # la javel en double est regroupée
        self.assertEqual(d.lignes.get(produit=self.javel).quantite, 7)

        # Le magasin prépare la sortie depuis la demande : lignes pré-remplies, demande servie
        self.client.force_login(self.mag)
        r = self.client.get(reverse("sortie_create") + f"?demande={d.pk}")
        self.assertContains(r, d.numero)
        self.client.post(reverse("sortie_create"), {
            "site": self.site1.pk, "demande": d.pk, "mois": "2026-10-01",
            "produit": [self.javel.pk, self.gants.pk], "quantite": ["7", "8"],
        })
        d.refresh_from_db()
        sortie = Sortie.objects.get()
        self.assertEqual(d.statut, DemandeAppro.SERVIE)
        self.assertEqual(sortie.demande, d)
        self.assertEqual(str(sortie.mois), "2026-10-01")

    def test_liste_de_base_pre_remplit_la_demande(self):
        from .models import DotationSite
        from .services import definir_dotation
        definir_dotation(self.site1, {self.javel.pk: 6, self.gants.pk: 12, self.papier.pk: 0})
        self.assertEqual(DotationSite.objects.filter(site=self.site1).count(), 2)
        # Depuis la fiche du site (magasin)
        self.client.force_login(self.mag)
        self.client.post(reverse("seuils_site", args=[self.site1.pk]),
                         {f"dot_{self.javel.pk}": "8", f"dot_{self.gants.pk}": "", f"dot_{self.papier.pk}": "4"})
        dot = dict(DotationSite.objects.filter(site=self.site1).values_list("produit_id", "quantite"))
        self.assertEqual(dot, {self.javel.pk: 8, self.papier.pk: 4})
        # La page de demande transmet la liste de base pour le pré-remplissage
        self.client.force_login(self.sous)
        r = self.client.get(reverse("demande_create") + "?type=mensuelle")
        self.assertEqual(r.context["donnees"]["dotations"][str(self.site1.pk)],
                         [{"produit": self.javel.pk, "quantite": 8}, {"produit": self.papier.pk, "quantite": 4}]
                         if self.javel.pk < self.papier.pk else r.context["donnees"]["dotations"][str(self.site1.pk)])

    def test_import_liste_de_base_excel(self):
        import io
        from django.core.files.uploadedfile import SimpleUploadedFile
        from openpyxl import load_workbook
        from .importation import generer_modele_dotations
        from .models import DotationSite
        wb = load_workbook(io.BytesIO(generer_modele_dotations()))
        ws = wb["Liste de base"]
        lignes = [["CHU", f"{self.javel.reference} — Javel", 6], ["chu", "Gants", 10], ["Braza Mall", "Papier", 3]]
        for r, l in enumerate(lignes, start=3):
            for c, v in enumerate(l, start=1):
                ws.cell(row=r, column=c, value=v)
        buf = io.BytesIO(); wb.save(buf)
        self.client.force_login(self.mag)
        r = self.client.post(reverse("dotation_import"), {"fichier": SimpleUploadedFile("b.xlsx", buf.getvalue())})
        self.assertContains(r, "importée pour 2 site")
        self.assertEqual(DotationSite.objects.filter(site=self.site1).count(), 2)
        # Erreur : site inconnu -> rien n'est importé
        ws.cell(row=6, column=1, value="Site fantôme"); ws.cell(row=6, column=2, value="Javel"); ws.cell(row=6, column=3, value=1)
        buf = io.BytesIO(); wb.save(buf)
        r = self.client.post(reverse("dotation_import"), {"fichier": SimpleUploadedFile("b.xlsx", buf.getvalue())})
        self.assertContains(r, "inconnu")

    def test_plusieurs_livraisons_dans_le_mois_dans_le_fichier(self):
        import io
        from datetime import date
        from openpyxl import load_workbook
        from .rapport_mensuel import donnees_mois, generer_excel_mois
        oct_ = date(2026, 10, 1)
        s1 = creer_sortie(self.site1, [(self.javel.pk, 5)], self.mag, mois=oct_)
        s2 = creer_sortie(self.site1, [(self.javel.pk, 3), (self.gants.pk, 2)], self.mag, mois=oct_)
        creer_sortie(self.site1, [(self.javel.pk, 9)], self.mag, mois=date(2026, 11, 1))  # autre mois
        confirmer_reception(s1, self.sous, {s1.lignes.get().pk: 5}, envoyer_email=False)
        lignes, detail, sorties, _ = donnees_mois(oct_)
        chu = next(l for l in lignes if l["site"] == self.site1)
        self.assertEqual((chu["nb_livraisons"], chu["envoye"], chu["recu"]), (2, 10, 5))
        wb = load_workbook(io.BytesIO(generer_excel_mois(oct_, avec_prix=True)))
        self.assertEqual(wb.sheetnames, ["Récapitulatif", "Par site et produit", "Livraisons", "Demandes"])
        self.assertEqual(wb["Livraisons"].max_row, 3 + 3)  # 3 lignes de produits sur 2 bons
        # Le magasinier n'a pas les prix dans son fichier
        self.client.force_login(self.mag)
        r = self.client.get(reverse("appro_mois_excel") + "?mois=2026-10-01")
        wb = load_workbook(io.BytesIO(r.content))
        self.assertNotIn("Valeur reçue (FCFA)", [c.value for c in wb["Récapitulatif"][3]])
        # Le sous-contrôleur n'a pas accès au fichier du mois
        self.client.force_login(self.sous)
        self.assertEqual(self.client.get(reverse("appro_mois")).status_code, 302)


class EntreeFournisseurTests(TestCase):
    """Bon d'entrée à plusieurs lignes, nouveaux produits, fournisseurs, inventaire."""

    def setUp(self):
        U = get_user_model()
        self.admin = U.objects.create_superuser("admin", "boss@ex.com", "x")
        self.mag = U.objects.create_user("mag", "mag@ex.com", "x")
        Profil.objects.create(user=self.mag, role=Profil.MAGASINIER)
        self.javel = Produit.objects.create(nom="Javel", prix_unitaire=4000, unite="bidon")
        self.gants = Produit.objects.create(nom="Gants", prix_unitaire=1000, unite="paire")

    def _post(self, **extra):
        data = {"fournisseur": "", "reference_fournisseur": "FAC-77", "date": "2026-10-20", "note": "",
                "produit": [], "quantite": [], "prix": [], "n_nom": [], "n_cat": [], "n_unite": []}
        data.update(extra)
        return self.client.post(reverse("entree_create"), data)

    def test_entree_plusieurs_lignes_nouveau_produit_et_nouveau_fournisseur(self):
        from .models import BonEntree, Fournisseur
        self.client.force_login(self.admin)
        r = self._post(fournisseur="__nouveau__", f_nom="Congo Hygiène", f_telephone="05 520 33 44", maj_prix="1",
                       produit=[self.javel.pk, self.gants.pk, "__nouveau__", ""],
                       quantite=["10", "25", "40", ""], prix=["3800", "", "1500", ""],
                       n_nom=["", "", "Éponge double face", ""], n_cat=["", "", "consommable", ""],
                       n_unite=["", "", "pièce", ""])
        bon = BonEntree.objects.get()
        self.assertRedirects(r, reverse("entree_detail", args=[bon.pk]))
        self.assertEqual(bon.fournisseur.nom, "Congo Hygiène")
        self.assertEqual(Fournisseur.objects.get().telephone, "05 520 33 44")
        self.assertEqual(bon.lignes.count(), 3)
        self.javel.refresh_from_db(); self.gants.refresh_from_db()
        self.assertEqual((self.javel.stock, self.javel.prix_unitaire), (10, 3800))  # prix mis à jour
        self.assertEqual(self.gants.stock, 25)
        eponge = Produit.objects.get(nom="Éponge double face")
        self.assertEqual((eponge.stock, eponge.categorie, eponge.unite, eponge.prix_unitaire), (40, "consommable", "pièce", 1500))
        self.assertTrue(eponge.reference.startswith("REL-"))
        self.assertTrue(bon.lignes.get(produit=eponge).nouveau_produit)
        self.assertEqual(eponge.mouvements.get().entree, bon)
        # Réutilisation : le même « nouveau » nom ne crée pas de doublon
        self._post(produit=["__nouveau__"], quantite=["5"], prix=[""], n_nom=["éponge double face"], n_cat=["consommable"], n_unite=["pièce"])
        self.assertEqual(Produit.objects.filter(nom__icontains="ponge double face").count(), 1)
        eponge.refresh_from_db()
        self.assertEqual(eponge.stock, 45)

    def test_magasinier_saisit_les_prix_et_nouveau_produit_sans_prix_refuse(self):
        from .models import BonEntree
        self.client.force_login(self.mag)
        self._post(produit=[self.javel.pk], quantite=["4"], prix=["3900"], n_nom=[""], n_cat=[""], n_unite=[""])
        self.javel.refresh_from_db()
        ligne = BonEntree.objects.get().lignes.get()
        self.assertEqual((self.javel.stock, ligne.prix_achat), (4, 3900))
        self.assertEqual(self.javel.prix_unitaire, 4000)  # prix du produit inchangé sans la case « mettre à jour »
        # Nouveau produit sans prix -> refusé, rien n'est enregistré
        r = self._post(produit=["__nouveau__"], quantite=["3"], prix=[""], n_nom=["Raclette"], n_cat=["materiel"], n_unite=["pièce"])
        self.assertEqual(BonEntree.objects.count(), 1)
        self.assertContains(r, "prix d")
        self.assertFalse(Produit.objects.filter(nom="Raclette").exists())
        # Nouveau produit sans nom -> refusé
        r = self._post(produit=["__nouveau__"], quantite=["3"], prix=["500"], n_nom=[""], n_cat=["entretien"], n_unite=[""])
        self.assertContains(r, "nom du nouveau produit")

    def test_achat_par_lot_ballon_de_100(self):
        """2 ballons de 100 rouleaux à 17 000 F le ballon -> +200 rouleaux à 170 F."""
        from .models import BonEntree
        self.client.force_login(self.mag)
        r = self._post(produit=["__nouveau__"], mode=["lot"], quantite=[""], prix=[""],
                       nb_lots=["2"], taille_lot=["100"], prix_lot=["17000"], lot_nom=["ballon"],
                       n_nom=["Papier hygiénique"], n_cat=["consommable"], n_unite=["rouleau"])
        bon = BonEntree.objects.get()
        self.assertRedirects(r, reverse("entree_detail", args=[bon.pk]))
        papier = Produit.objects.get(nom="Papier hygiénique")
        ligne = bon.lignes.get()
        self.assertEqual((papier.stock, papier.prix_unitaire, papier.unite), (200, 170, "rouleau"))
        self.assertEqual((papier.lot_nom, papier.lot_qte), ("ballon", 100))  # conditionnement retenu
        self.assertEqual((ligne.quantite, ligne.prix_achat, ligne.montant), (200, 170, 34000))
        self.assertContains(self.client.get(reverse("entree_detail", args=[bon.pk])), "2 ballon × 100")
        # Prix qui ne tombe pas juste : le montant de la facture reste exact
        self._post(produit=[papier.pk], mode=["lot"], quantite=[""], prix=[""], nb_lots=["3"], taille_lot=["6"],
                   prix_lot=["10000"], lot_nom=["paquet"], n_nom=[""], n_cat=[""], n_unite=[""])
        l2 = BonEntree.objects.latest("id").lignes.get()
        self.assertEqual((l2.quantite, l2.prix_achat, l2.montant), (18, 1667, 30000))
        papier.refresh_from_db()
        self.assertEqual(papier.stock, 218)
        # Lot incomplet (sans unités par lot) -> refusé
        r = self._post(produit=[papier.pk], mode=["lot"], quantite=[""], prix=[""], nb_lots=["2"], taille_lot=[""],
                       prix_lot=["17000"], lot_nom=["ballon"], n_nom=[""], n_cat=[""], n_unite=[""])
        self.assertContains(r, "combien d")

    def test_fournisseurs_et_inventaire(self):
        from .models import Fournisseur, MouvementStock
        self.client.force_login(self.mag)
        r = self.client.post(reverse("fournisseur_create"), {"nom": "Brazza Emballages", "telephone": "06 611 22 00",
                                                             "actif": "on"})
        f = Fournisseur.objects.get()
        self.assertRedirects(r, reverse("fournisseur_detail", args=[f.pk]))
        for name, args in [("fournisseur_list", []), ("fournisseur_detail", [f.pk]), ("fournisseur_update", [f.pk]),
                           ("entree_list", []), ("entree_create", []), ("inventaire", [])]:
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200, name)
        entree_stock(self.javel, 20, self.mag)
        entree_stock(self.gants, 10, self.mag)
        self.client.post(reverse("inventaire"), {f"compte_{self.javel.pk}": "17", f"compte_{self.gants.pk}": "10"})
        self.javel.refresh_from_db(); self.gants.refresh_from_db()
        self.assertEqual((self.javel.stock, self.gants.stock), (17, 10))
        self.assertEqual(MouvementStock.objects.filter(type=MouvementStock.AJUSTEMENT).count(), 1)  # seulement l'écart


class ExportsTests(TestCase):
    """PDF et Excel : mouvements (avec dates), état du stock, bons, mois."""

    def setUp(self):
        U = get_user_model()
        self.admin = U.objects.create_superuser("admin", "boss@ex.com", "x")
        self.mag = U.objects.create_user("mag", "mag@ex.com", "x")
        Profil.objects.create(user=self.mag, role=Profil.MAGASINIER)
        self.ctrl = U.objects.create_user("ctrl", "c@ex.com", "x")
        Profil.objects.create(user=self.ctrl, role=Profil.CONTROLEUR)
        self.site = Site.objects.create(nom="CHU", controleur=self.ctrl)
        self.p = Produit.objects.create(nom="Javel", prix_unitaire=4000)
        entree_stock(self.p, 50, self.mag)
        self.s = creer_sortie(self.site, [(self.p.pk, 5)], self.mag)

    def test_tout_se_genere(self):
        from .models import BonEntree, DemandeAppro
        from .services import creer_demande, creer_entree
        bon = creer_entree(None, [{"produit": self.p.pk, "quantite": 3, "prix": 3900}], self.mag)
        d = creer_demande(self.site, [(self.p.pk, 4)], self.ctrl, prevenir=False)
        self.client.force_login(self.admin)
        for url in [reverse("mouvement_export", args=["pdf"]), reverse("stock_export", args=["pdf"]),
                    reverse("sortie_pdf", args=[self.s.pk]), reverse("entree_pdf", args=[bon.pk]),
                    reverse("demande_pdf", args=[d.pk]), reverse("appro_mois_pdf")]:
            r = self.client.get(url)
            self.assertEqual(r["Content-Type"], "application/pdf", url)
            self.assertTrue(r.content.startswith(b"%PDF"), url)
        for url in [reverse("mouvement_export", args=["xlsx"]), reverse("stock_export", args=["xlsx"])]:
            r = self.client.get(url)
            self.assertIn("spreadsheetml", r["Content-Type"])

    def test_filtre_de_dates_et_prix(self):
        import io
        from datetime import timedelta
        from openpyxl import load_workbook
        from .models import MouvementStock
        vieux = timezone.now() - timedelta(days=90)
        MouvementStock.objects.filter(type=MouvementStock.ENTREE).update(date=vieux)
        self.client.force_login(self.mag)
        # Les 30 derniers jours : seulement la sortie
        wb = load_workbook(io.BytesIO(self.client.get(reverse("mouvement_export", args=["xlsx"]) + "?periode=30j").content))
        self.assertEqual(wb.active.max_row, 4 + 1 + 1)  # en-têtes + 1 mouvement + total
        # Dates choisies couvrant l'entrée
        du = (vieux - timedelta(days=1)).date().isoformat()
        wb = load_workbook(io.BytesIO(self.client.get(reverse("mouvement_export", args=["xlsx"]) + f"?du={du}").content))
        self.assertEqual(wb.active.max_row, 4 + 2 + 1)
        # Le magasinier n'a pas la valeur du stock
        wb = load_workbook(io.BytesIO(self.client.get(reverse("stock_export", args=["xlsx"])).content))
        self.assertNotIn("Valeur (FCFA)", [c.value for c in wb.active[4]])
        self.assertEqual(self.client.get(reverse("mouvement_list") + f"?du={du}").status_code, 200)

    def test_droits(self):
        autre = Site.objects.create(nom="Braza Mall")
        s2 = creer_sortie(autre, [(self.p.pk, 2)], self.mag)
        self.client.force_login(self.ctrl)
        self.assertEqual(self.client.get(reverse("sortie_pdf", args=[self.s.pk])).status_code, 200)  # son site
        self.assertEqual(self.client.get(reverse("sortie_pdf", args=[s2.pk])).status_code, 404)      # pas son site
        self.assertEqual(self.client.get(reverse("mouvement_export", args=["pdf"])).status_code, 302)
        self.assertEqual(self.client.get(reverse("stock_export", args=["xlsx"])).status_code, 302)


class RapportSiteTests(TestCase):
    def setUp(self):
        U = get_user_model()
        self.admin = U.objects.create_superuser("admin", "boss@ex.com", "x")
        self.mag = U.objects.create_user("mag", "m@ex.com", "x")
        Profil.objects.create(user=self.mag, role=Profil.MAGASINIER)
        self.sous = U.objects.create_user("sous", "s@ex.com", "x")
        Profil.objects.create(user=self.sous, role=Profil.CONTROLEUR)
        self.chu = Site.objects.create(nom="CHU", controleur=self.sous)
        self.braza = Site.objects.create(nom="Braza Mall")
        self.p = Produit.objects.create(nom="Javel", prix_unitaire=4000)
        entree_stock(self.p, 100, self.mag)
        s1 = creer_sortie(self.chu, [(self.p.pk, 10)], self.mag)
        confirmer_reception(s1, self.sous, {s1.lignes.get().pk: 8}, "2 cassés", envoyer_email=False)
        creer_sortie(self.chu, [(self.p.pk, 5)], self.mag)          # encore en route
        creer_sortie(self.braza, [(self.p.pk, 3)], self.mag)

    def test_en_route_n_est_pas_perdu(self):
        from .rapport_site import donnees_site
        d = donnees_site(self.chu, mois=timezone.localdate().replace(day=1))
        t = d["totaux"]
        self.assertEqual((t["envoye"], t["en_route"], t["recu"], t["ecart"], t["nb_livraisons"]), (15, 5, 8, 2, 2))

    def test_pdf_et_excel_par_site_et_droits(self):
        import io
        from openpyxl import load_workbook
        self.client.force_login(self.mag)
        for fmt in ("pdf", "xlsx"):
            self.assertEqual(self.client.get(reverse("site_rapport", args=[self.chu.pk, fmt])).status_code, 200)
        r = self.client.get(reverse("sites_rapport", args=["xlsx"]) + "?periode=mois")
        wb = load_workbook(io.BytesIO(r.content))
        self.assertEqual(wb.sheetnames, ["Sommaire", "Braza Mall", "CHU"])   # un onglet par site
        self.assertTrue(self.client.get(reverse("sites_rapport", args=["pdf"])).content.startswith(b"%PDF"))
        # Le sous-contrôleur : son site oui, l'autre non, et « tous mes sites » ne contient que les siens
        self.client.force_login(self.sous)
        self.assertEqual(self.client.get(reverse("site_rapport", args=[self.chu.pk, "pdf"])).status_code, 200)
        self.assertEqual(self.client.get(reverse("site_rapport", args=[self.braza.pk, "pdf"])).status_code, 404)
        wb = load_workbook(io.BytesIO(self.client.get(reverse("sites_rapport", args=["xlsx"])).content))
        self.assertEqual(wb.sheetnames, ["Sommaire", "CHU"])
        # Filtre « site » sur les mouvements
        self.client.force_login(self.mag)
        wb = load_workbook(io.BytesIO(self.client.get(reverse("mouvement_export", args=["xlsx"]) + f"?site={self.braza.pk}").content))
        self.assertEqual(wb.active.max_row, 4 + 1 + 1)
