from django.utils import timezone
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Produit, Profil, Signalement, Site, Sortie, StockSite, Utilisation
from .services import (StockError, annuler_sortie, confirmer_reception, creer_sortie, definir_seuil_site,
                       entree_stock, noter_utilisation, signaler_manque)


@override_settings(AVEC_CONTROLEURS=True)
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
        self.assertEqual(self.p1.reference, "BMG-001")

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


@override_settings(AVEC_CONTROLEURS=True)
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


@override_settings(AVEC_CONTROLEURS=True)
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


@override_settings(AVEC_CONTROLEURS=True)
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



@override_settings(AVEC_CONTROLEURS=True)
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
        self.assertContains(r, "importée pour 2 client")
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
        self.assertEqual(wb.sheetnames, ["Récapitulatif", "Par client et produit", "Livraisons", "Demandes"])
        self.assertEqual(wb["Livraisons"].max_row, 3 + 3)  # 3 lignes de produits sur 2 bons
        # Le magasinier n'a pas les prix dans son fichier
        self.client.force_login(self.mag)
        r = self.client.get(reverse("appro_mois_excel") + "?mois=2026-10-01")
        wb = load_workbook(io.BytesIO(r.content))
        self.assertNotIn("Valeur reçue (FCFA)", [c.value for c in wb["Récapitulatif"][3]])
        # Le sous-contrôleur n'a pas accès au fichier du mois
        self.client.force_login(self.sous)
        self.assertEqual(self.client.get(reverse("appro_mois")).status_code, 302)


@override_settings(AVEC_CONTROLEURS=True)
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
        self.assertTrue(eponge.reference.startswith("BMG-"))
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


@override_settings(AVEC_CONTROLEURS=True)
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


@override_settings(AVEC_CONTROLEURS=True)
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


class ChargementBmagikTests(TestCase):
    """Chargement de l'inventaire de départ et des sorties de décembre vers Ets Raïna Elota."""

    def test_chargement_complet_puis_refus(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError
        from io import StringIO

        call_command("charger_donnees_bmagik", stdout=StringIO())
        self.assertEqual(Produit.objects.filter(reference__regex=r"^(PR|MAT|CON|EQ|EMB)-").count(), 153)
        client = Site.objects.get(nom="Ets Raïna Elota")
        self.assertEqual(client.sorties.count(), 4)
        self.assertEqual(sum(s.nb_articles for s in client.sorties.all()), 255)
        self.assertFalse(Produit.objects.filter(stock__lt=0).exists())
        # inventaire 327 DNO Fraise, 4 sortis
        self.assertEqual(Produit.objects.get(reference="PR-017").stock, 323)
        # PA Mangue : 34 comptés, 6 en dotation + 2 le 02/12
        self.assertEqual(Produit.objects.get(reference="PR-037").stock, 26)
        # Article absent de l'inventaire : régularisé puis sorti
        self.assertEqual(Produit.objects.get(nom="Papier toilette").stock, 0)
        self.assertTrue(all(s.statut == Sortie.RECUE for s in client.sorties.all()))
        self.assertEqual(sum(client.stocks.values_list("quantite", flat=True)), 255)

        out = StringIO()
        call_command("charger_donnees_bmagik", "--si-vide", stdout=out)
        self.assertIn("rien à charger", out.getvalue())
        with self.assertRaises(CommandError):
            call_command("charger_donnees_bmagik", stdout=StringIO())
        self.assertEqual(Sortie.objects.count(), 4)

    def test_prix_importes_appliques_aux_livraisons_sans_prix(self):
        from django.core.management import call_command
        from io import BytesIO, StringIO
        from openpyxl import load_workbook
        from .importation import generer_modele, importer_produits

        call_command("charger_donnees_bmagik", stdout=StringIO())
        stock_avant = Produit.objects.get(reference="PR-017").stock
        wb = load_workbook(BytesIO(generer_modele()))
        ws = wb["Produits"]
        for i, v in enumerate(["PR-017", "DNO Fraise", "Produit d'entretien", "bidon", 6000, None, 10], start=1):
            ws.cell(3, i, v)
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        importer_produits(buf, None)
        p = Produit.objects.get(reference="PR-017")
        self.assertEqual((p.prix_unitaire, p.stock), (6000, stock_avant))
        self.assertEqual(set(p.lignes_sortie.values_list("prix_unitaire", flat=True)), {6000})


class SansControleursTests(TestCase):
    """Bmagik : seulement super admin et magasinier ; le magasinier confirme les livraisons."""

    def setUp(self):
        from django.contrib.auth.models import User
        self.mag = User.objects.create_user("mag2", password="x")
        Profil.objects.create(user=self.mag, role=Profil.MAGASINIER)
        self.site = Site.objects.create(nom="Client A")
        self.p = Produit.objects.create(nom="Savon", prix_unitaire=100)
        entree_stock(self.p, 10, self.mag)
        self.client.force_login(self.mag)

    def test_magasinier_confirme_et_pages_cachees(self):
        s = creer_sortie(self.site, [(self.p.pk, 4)], self.mag)
        r = self.client.get(reverse("reception", args=[s.pk]))
        self.assertEqual(r.status_code, 200)
        ligne = s.lignes.get()
        r = self.client.post(reverse("reception", args=[s.pk]), {f"recu_{ligne.pk}": "on", f"qte_{ligne.pk}": "4"})
        self.assertRedirects(r, reverse("sortie_detail", args=[s.pk]))
        s.refresh_from_db()
        self.assertEqual(s.statut, Sortie.RECUE)
        for nom in ("demande_list", "signalement_list", "mon_stock", "utilisation_create"):
            self.assertEqual(self.client.get(reverse(nom)).status_code, 404, nom)
        page = self.client.get(reverse("dashboard")).content.decode()
        self.assertNotIn("Signalements", page)
        self.assertIn("Livraisons à confirmer", page)

    def test_roles_proposes(self):
        from .forms import UtilisateurForm
        f = UtilisateurForm()
        self.assertEqual([c for c, _ in f.fields["role"].choices], [Profil.SUPER_ADMIN, Profil.MAGASINIER, Profil.VENDEUR])
        self.assertNotIn("sites", f.fields)


class VentesTests(TestCase):
    """Caisse, paiements, annulation, livraison différée, proformas, kits, documents."""

    def setUp(self):
        from django.contrib.auth.models import User
        self.mag = User.objects.create_user("vendeur", password="x", first_name="Awa")
        Profil.objects.create(user=self.mag, role=Profil.MAGASINIER)
        self.savon = Produit.objects.create(nom="Savon 5 L", prix_vente=6000, montant_reduction=500, prix_unitaire=4000)
        self.gants = Produit.objects.create(nom="Gants", prix_vente=1000, unite="paire")
        entree_stock(self.savon, 10, self.mag)
        entree_stock(self.gants, 2, self.mag)
        self.client.force_login(self.mag)

    def _vendre(self, **extra):
        data = {"action": "vente", "produit_id": [self.savon.pk, self.gants.pk], "quantite": ["3", "5"],
                "promo_activee": ["1", "0"], "prix_unitaire": ["6000", "1000"], "kit_id": ["", ""],
                "kit_groupe": ["", ""], "a_livrer": ["0", "1"], "statut_paiement": "paye",
                "client_nom": "Mme Okemba", "client_telephone": "066000000"}
        data.update(extra)
        return self.client.post(reverse("caisse"), data)

    def test_vente_payee_promo_et_rupture(self):
        from .models import Vente
        r = self._vendre()
        v = Vente.objects.get()
        self.assertRedirects(r, reverse("vente_ticket", args=[v.pk]) + "?autoprint=1", fetch_redirect_response=False)
        self.assertEqual(v.total, 3 * 5500 + 5 * 1000)   # promo appliquée sur le savon
        self.assertEqual(v.statut_paiement, Vente.PAYE)
        self.assertEqual(v.encaissements.get().montant, v.total_ttc)
        self.savon.refresh_from_db(); self.gants.refresh_from_db()
        self.assertEqual((self.savon.stock, self.gants.stock), (7, 0))   # jamais négatif
        self.assertTrue(v.a_articles_en_attente)
        ligne = v.lignes.get(produit=self.gants)
        self.client.post(reverse("ligne_vente_livrer", args=[ligne.pk]))
        self.assertFalse(v.a_articles_en_attente)
        for nom in ("vente_ticket", "vente_facture", "vente_detail", "vente_facture_pdf", "vente_bon_livraison_pdf"):
            self.assertEqual(self.client.get(reverse(nom, args=[v.pk])).status_code, 200, nom)
        for nom in ("caisse", "vente_list", "journal_ventes", "suivi_clients", "proforma_list", "kit_list",
                    "export_ventes_excel"):
            self.assertEqual(self.client.get(reverse(nom)).status_code, 200, nom)

    def test_avance_taxes_encaissement_et_annulation(self):
        from decimal import Decimal
        from .models import MouvementStock, Vente
        self._vendre(statut_paiement="avance", montant_avance="5000", taux_tva="18", taux_ca="5",
                     promo_activee=["0", "0"], a_livrer=["0", "0"], quantite=["2", "1"])
        v = Vente.objects.get()
        self.assertEqual(v.total, Decimal("13000"))
        self.assertEqual(v.montant_tva, Decimal("2340.00"))
        self.assertEqual(v.montant_ca, Decimal("117.00"))     # C.A sur la TVA
        self.assertEqual(v.reste_a_payer, Decimal("15457.00") - 5000)
        self.client.post(reverse("vente_encaisser", args=[v.pk]), {"tout": "1"})
        v.refresh_from_db()
        self.assertEqual((v.statut_paiement, v.reste_a_payer), (Vente.PAYE, 0))
        r = self.client.post(reverse("vente_annuler", args=[v.pk]), {"motif": ""})
        v.refresh_from_db()
        self.assertEqual(v.statut, Vente.VALIDEE)  # raison obligatoire
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_superuser("chef", "c@x.cg", "x"))  # l'annulation : super admin
        self.client.post(reverse("vente_annuler", args=[v.pk]), {"motif": "Erreur de saisie"})
        v.refresh_from_db(); self.savon.refresh_from_db(); self.gants.refresh_from_db()
        self.assertEqual(v.statut, Vente.ANNULEE)
        self.assertEqual((self.savon.stock, self.gants.stock), (10, 2))
        self.assertEqual(MouvementStock.objects.filter(type=MouvementStock.ANNULATION_VENTE).count(), 2)

    def test_proforma_sans_stock_puis_conversion(self):
        from .models import Proforma, Vente
        self._vendre(action="proforma", a_livrer=["0", "0"], quantite=["2", "1"], prix_unitaire=["5800", "1000"],
                     promo_activee=["0", "0"])
        pf = Proforma.objects.get()
        self.savon.refresh_from_db()
        self.assertEqual(self.savon.stock, 10)
        self.assertEqual(pf.total, 2 * 5800 + 1000)   # prix négocié gardé
        self.assertEqual(self.client.get(reverse("proforma_pdf", args=[pf.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("caisse") + f"?proforma={pf.pk}").status_code, 200)
        self.client.post(reverse("proforma_convertir", args=[pf.pk]), {"statut_paiement": "non_paye"})
        pf.refresh_from_db(); self.savon.refresh_from_db()
        self.assertEqual(pf.statut, Proforma.CONVERTIE)
        self.assertEqual(self.savon.stock, 8)
        self.assertEqual(pf.vente.statut_paiement, Vente.NON_PAYE)
        self.assertContains(self.client.get(reverse("suivi_clients")), "Mme Okemba")

    def test_kit(self):
        from .models import Kit, Vente
        self.client.post(reverse("kit_create"), {"nom": "Pack ménage", "prix_kit": "6000", "est_actif": "on",
                                                 "produit": [self.savon.pk, self.gants.pk], "quantite": ["1", "2"]})
        kit = Kit.objects.get()
        self.assertEqual((kit.prix_normal, kit.remise_montant), (8000, 2000))
        self._vendre(produit_id=[self.savon.pk, self.gants.pk], quantite=["1", "2"], promo_activee=["0", "0"],
                     prix_unitaire=["4500", "750"], kit_id=[kit.pk, kit.pk], kit_groupe=["g1", "g1"],
                     a_livrer=["0", "0"])
        v = Vente.objects.get()
        self.assertEqual(v.total, 6000)
        self.assertEqual(len(v.lignes_affichage), 1)

    def test_prix_zero_refuse_et_import_prix_vente(self):
        from io import BytesIO
        from openpyxl import load_workbook
        from .importation import generer_modele, importer_produits
        from .models import Vente
        sans_prix = Produit.objects.create(nom="Sans prix")
        entree_stock(sans_prix, 3, self.mag)
        r = self._vendre(produit_id=[sans_prix.pk], quantite=["1"], prix_unitaire=["0"], promo_activee=["0"],
                         kit_id=[""], kit_groupe=[""], a_livrer=["0"])
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Vente.objects.exists())
        sans_prix.refresh_from_db()
        self.assertEqual(sans_prix.stock, 3)
        wb = load_workbook(BytesIO(generer_modele()))
        for i, v in enumerate([sans_prix.reference, "Sans prix", "Consommable", "unité", 0, None, 10, 2500], start=1):
            wb["Produits"].cell(3, i, v)
        buf = BytesIO(); wb.save(buf); buf.seek(0)
        importer_produits(buf, None)
        sans_prix.refresh_from_db()
        self.assertEqual((sans_prix.prix_vente, sans_prix.stock), (2500, 3))


class PrixSortieTests(TestCase):
    def test_super_admin_corrige_les_prix_d_une_sortie(self):
        from django.contrib.auth.models import User
        admin = User.objects.create_superuser("chef", "c@x.cg", "x")
        site = Site.objects.create(nom="Ets Raïna Elota")
        p1 = Produit.objects.create(nom="DNO Fraise")
        p2 = Produit.objects.create(nom="SP Mangue", prix_vente=2500)
        entree_stock(p1, 10, admin); entree_stock(p2, 10, admin)
        s = creer_sortie(site, [(p1.pk, 4), (p2.pk, 2)], admin)
        l1, l2 = s.lignes.order_by("id")
        self.client.force_login(admin)
        self.assertContains(self.client.get(reverse("sortie_detail", args=[s.pk])), "Enregistrer les prix")
        self.client.post(reverse("sortie_prix", args=[s.pk]), {"action": "prix_vente"})
        l2.refresh_from_db()
        self.assertEqual(l2.prix_unitaire, 2500)
        self.client.post(reverse("sortie_prix", args=[s.pk]), {"action": "prix", f"prix_{l1.pk}": "6500",
                                                                f"prix_{l2.pk}": "2500", "maj_prix_vente": "on"})
        l1.refresh_from_db(); p1.refresh_from_db()
        self.assertEqual((l1.prix_unitaire, p1.prix_vente, p1.stock), (6500, 6500, 6))
        s.refresh_from_db()
        self.assertEqual(s.valeur_envoyee, 4 * 6500 + 2 * 2500)


class VendeurEtModificationTests(TestCase):
    """Vendeur : caisse, export, modification. Chaque modification est tracée pour le super admin."""

    def setUp(self):
        from django.contrib.auth.models import User
        self.vendeur = User.objects.create_user("awa", password="x", first_name="Awa", last_name="Moukala")
        Profil.objects.create(user=self.vendeur, role=Profil.VENDEUR)
        self.admin = User.objects.create_superuser("chef", "c@x.cg", "x")
        self.a = Produit.objects.create(nom="DNO Fraise", prix_vente=6500)
        self.b = Produit.objects.create(nom="SP Mangue", prix_vente=2500)
        entree_stock(self.a, 20, self.admin); entree_stock(self.b, 20, self.admin)

    def _post_caisse(self, lignes, **extra):
        data = {"produit_id": [p.pk for p, q, pu in lignes], "quantite": [str(q) for p, q, pu in lignes],
                "prix_unitaire": [str(pu) for p, q, pu in lignes], "promo_activee": ["0"] * len(lignes),
                "kit_id": [""] * len(lignes), "kit_groupe": [""] * len(lignes), "a_livrer": ["0"] * len(lignes),
                "client_nom": "Mme Okemba"}
        data.update(extra)
        return self.client.post(reverse("caisse"), data)

    def test_vendeur_vend_modifie_et_admin_voit_l_historique(self):
        from .models import Vente, VersionVente
        self.client.force_login(self.vendeur)
        self.assertRedirects(self.client.get(reverse("dashboard")), reverse("caisse"))
        self.assertEqual(self.client.get(reverse("journal_ventes")).status_code, 200)
        for nom in ("produit_list", "sortie_list", "suivi_clients", "kit_list"):
            self.assertNotEqual(self.client.get(reverse(nom)).status_code, 200, nom)
        self.assertEqual(self.client.get(reverse("export_ventes_excel")).status_code, 200)
        self._post_caisse([(self.a, 2, 6500)], action="vente", statut_paiement="paye")
        v = Vente.objects.get()
        self.assertEqual(self.client.get(reverse("caisse") + f"?vente={v.pk}").status_code, 200)
        # le client rend 1 DNO et prend 3 SP Mangue
        r = self._post_caisse([(self.a, 1, 6500), (self.b, 3, 2500)], action="modifier", vente_id=v.pk,
                              motif="Le client a échangé un bidon")
        self.assertRedirects(r, reverse("vente_detail", args=[v.pk]))
        v.refresh_from_db(); self.a.refresh_from_db(); self.b.refresh_from_db()
        self.assertEqual((self.a.stock, self.b.stock), (19, 17))
        self.assertEqual(v.total, 6500 + 7500)
        self.assertEqual(v.statut_paiement, Vente.AVANCE)   # 13 000 déjà payés sur 14 000
        self.assertEqual(v.reste_a_payer, 1000)
        version = VersionVente.objects.get()
        self.assertEqual((version.modifie_par, version.avant["total"], version.apres["total"]), (self.vendeur, 13000, 14000))
        # le vendeur ne voit pas l'historique ni l'annulation
        self.assertNotContains(self.client.get(reverse("vente_detail", args=[v.pk])), "Historique")
        self.assertNotEqual(self.client.get(reverse("vente_historique", args=[v.pk])).status_code, 200)
        self.client.post(reverse("vente_annuler", args=[v.pk]), {"motif": "x"})
        v.refresh_from_db()
        self.assertEqual(v.statut, Vente.VALIDEE)   # le vendeur ne peut pas annuler directement
        # le super admin voit qui a modifié et la comparaison
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("vente_detail", args=[v.pk])), "Awa Moukala")
        page = self.client.get(reverse("vente_historique", args=[v.pk]))
        self.assertContains(page, "Le client a échangé un bidon")
        self.assertContains(page, "ajouté")
        # annuler après modification remet exactement le stock de départ
        self.client.post(reverse("vente_annuler", args=[v.pk]), {"motif": "test"})
        self.a.refresh_from_db(); self.b.refresh_from_db()
        self.assertEqual((self.a.stock, self.b.stock), (20, 20))

    def test_role_vendeur_propose(self):
        from .forms import UtilisateurForm
        self.assertIn(Profil.VENDEUR, [c for c, _ in UtilisateurForm().fields["role"].choices])



class DemandeAnnulationTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from .models import AdresseNotification
        self.vendeur = User.objects.create_user("awa", password="x", first_name="Awa", email="awa@bmagik.cg")
        Profil.objects.create(user=self.vendeur, role=Profil.VENDEUR)
        self.admin = User.objects.create_superuser("chef", "chef@bmagik.cg", "x")
        for i in range(4):
            AdresseNotification.objects.create(email=f"notif{i}@bmagik.cg")
        self.p = Produit.objects.create(nom="DNO Fraise", prix_vente=6500)
        entree_stock(self.p, 10, self.admin)

    def _vente(self):
        from .ventes_services import creer_vente
        return creer_vente([{"produit": self.p, "quantite": 2, "prix_unitaire": 6500}], self.vendeur, client_nom="X")

    def test_demande_validee(self):
        from django.core import mail
        from .models import Vente
        v = self._vente()
        self.client.force_login(self.vendeur)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("vente_demander_annulation", args=[v.pk]), {"motif": "Erreur de client"})
        v.refresh_from_db(); self.p.refresh_from_db()
        self.assertEqual((v.statut, self.p.stock), (Vente.EN_ANNULATION, 8))   # stock pas encore remis
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(set(mail.outbox[0].to), {f"notif{i}@bmagik.cg" for i in range(4)} | {"chef@bmagik.cg"})
        # hors des totaux pendant la demande
        page = self.client.get(reverse("vente_list") + "?mode=jour")
        self.assertEqual(page.context["resume"]["nb"], 0)
        self.assertEqual(page.context["resume"]["encaisse"], 0)
        self.assertEqual(self.client.get(reverse("caisse")).context["jour"]["vendu"], 0)
        # le super admin lit la raison et valide
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("vente_detail", args=[v.pk])), "Erreur de client")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("vente_annuler", args=[v.pk]))
        v.refresh_from_db(); self.p.refresh_from_db()
        self.assertEqual((v.statut, self.p.stock, v.motif_annulation), (Vente.ANNULEE, 10, "Erreur de client"))
        self.assertIn("awa@bmagik.cg", mail.outbox[-1].to)
        self.assertIn("Vente annulée", mail.outbox[-1].subject)

    def test_demande_refusee(self):
        from .models import Vente
        v = self._vente()
        self.client.force_login(self.vendeur)
        self.client.post(reverse("vente_demander_annulation", args=[v.pk]), {"motif": "Doublon"})
        self.client.post(reverse("vente_refuser_annulation", args=[v.pk]), {"reponse": "non"})  # vendeur : interdit
        v.refresh_from_db()
        self.assertEqual(v.statut, Vente.EN_ANNULATION)
        self.client.force_login(self.admin)
        self.client.post(reverse("vente_refuser_annulation", args=[v.pk]), {"reponse": "Le client a payé"})
        v.refresh_from_db(); self.p.refresh_from_db()
        self.assertEqual((v.statut, self.p.stock), (Vente.VALIDEE, 8))
        self.assertEqual(self.client.get(reverse("vente_list") + "?mode=jour").context["resume"]["nb"], 1)

    def test_page_adresses(self):
        from .models import AdresseNotification
        self.client.force_login(self.admin)
        self.client.post(reverse("adresses_notification"), {"email": ["compta@bmagik.cg", "pas-un-email"], "nom": ["Compta", ""]})
        self.assertTrue(AdresseNotification.objects.filter(email="compta@bmagik.cg").exists())
        self.assertEqual(AdresseNotification.objects.count(), 5)
        self.client.force_login(self.vendeur)
        self.assertNotEqual(self.client.get(reverse("adresses_notification")).status_code, 200)
