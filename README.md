# B.Magik Logistique — dépôt central et livraisons aux clients

Application Django de gestion du stock central et des livraisons vers les **clients** (résidences, hôpitaux, bureaux, centres commerciaux…).

## Le principe

1. **Le magasinier** fait une *sortie* du dépôt vers un client (menu « Sorties vers clients »).
   Le stock central baisse tout de suite. La livraison est « en attente de réception ».
2. **Le contrôleur du client**, sur son téléphone, ouvre « Mes réceptions », coche les produits
   réellement reçus (et corrige la quantité si besoin), puis confirme.
3. À la confirmation, **un email part automatiquement** avec la liste des produits reçus :
   - les super admins reçoivent la version **avec les prix** (coût et écart) ;
   - le magasinier, le contrôleur et les emails du client reçoivent la version **sans les prix**.
4. Chaque ligne garde le **prix du produit au moment de la sortie**. Le super admin voit donc dans
   « Coût par client » combien chaque client lui coûte, et combien s'est **perdu en route**
   (envoyé mais pas reçu). Export CSV possible (résumé ou détail par produit).

5. Ce qui est reçu entre dans le **stock du client**. Le contrôleur **note ses utilisations**
   (« Noter mes utilisations »), ce qui fait baisser le stock du client.
6. Chaque produit a **deux seuils** : un **au magasin** (alerte quand le dépôt se vide) et un
   **côté client** (modifiable client par client dans la fiche du client). Quand le stock d'un client passe
   sous son seuil, un **signalement** est créé automatiquement et le magasin reçoit un email.
7. Le contrôleur peut aussi **signaler un manque** lui-même. Une réception incomplète crée aussi
   un signalement. Depuis un signalement, le magasinier clique sur « Réapprovisionner » : la sortie
   est pré-remplie, et le signalement passe en « Traité » une fois la sortie faite.

Si une sortie est faite par erreur, le magasinier peut l'**annuler** tant que le contrôleur
ne l'a pas confirmée : les produits reviennent en stock.

## Ventes directes (caisse, factures, proformas)

Repris du système de vente INHPE, avec le design B.Magik (menu « Caisse » et « Ventes & factures ») :
- **Caisse** : recherche ou scan du code-barres, grille des produits par catégorie, kits promo, panier avec
  prix modifiable pour la vente (prix négocié), prix promo, article « à livrer plus tard ». Une vente n'est jamais
  bloquée par le stock : le stock du magasin descend au plus à 0 et l'article est marqué à livrer.
- **Validation** : payé / non payé / avance, TVA et C.A (C.A calculé sur la TVA, sur la facture), livraison payée
  par le client pour le livreur, date modifiable, client enregistré (les clients B.Magik) ou client de passage.
- **Documents** : ticket de caisse 80 mm (exemplaire client + magasin avec le résumé du jour), facture à l'écran
  et en PDF, bon de livraison PDF, proforma PDF.
- **Après la vente** : encaisser le reste, marquer un article remis, annuler (raison obligatoire, stock remis,
  email aux super admins).
- **Proformas** : ne touchent pas au stock ; modifiables depuis la caisse ; converties en vente en un clic.
- **Journal** par jour / semaine / mois, export Excel, **suivi des clients** (ce qu'ils doivent), **kits**.
- Coordonnées imprimées sur les documents : variables d'environnement `ENTREPRISE_TELEPHONE`,
  `ENTREPRISE_ADRESSE`, `ENTREPRISE_EMAIL`, `ENTREPRISE_NIU`, `ENTREPRISE_BANQUE`, `ENTREPRISE_MODALITES_PAIEMENT`.
- Le prix de vente se règle sur la fiche produit, ou par l'import produits (colonne « Prix de vente »).

## Rôles

Pas de contrôleurs chez les clients (`AVEC_CONTROLEURS` désactivé) : seulement **super admin** et **magasinier**.
Le magasinier ou le super admin confirme les livraisons (menu « Livraisons à confirmer »).

## Données de départ (inventaire + sorties de décembre 2026)

`python manage.py charger_donnees_bmagik` charge, en une seule fois et tout ou rien :
- l'inventaire du magasin (`logistique/donnees/Inventaire_produits_et_materiel.xlsx`, 153 articles, références
  PR-/MAT-/CON-/EQ-/EMB-, prix à 0 en attendant les vrais prix) ;
- le client **Ets Raïna Elota** et ses 4 bons de sortie de décembre
  (`logistique/donnees/Sorties_stock_decembre_2026.xlsx`), marqués « Reçus » : tout a été livré au client.

L'inventaire a été compté **avant** ces sorties : elles sont donc déduites du stock. Les articles sortis mais
absents de l'inventaire sont créés à part et régularisés (leur stock retombe à 0).
`build.sh` lance la commande avec `--si-vide` : elle ne fait rien si la base contient déjà des produits.

Prix : remplir le fichier d'import produits (Stocks → Importer) avec les prix ; la colonne stock laissée vide ne
change pas le stock. Les livraisons enregistrées avec un prix à 0 prennent alors le nouveau prix.

## Entrées fournisseurs, fournisseurs et inventaire

- **Fournisseurs** (menu « Fournisseurs ») : nom, contact, téléphone, email, adresse, NIU/RCCM,
  produits fournis, notes, et l'historique de toutes leurs livraisons.
- **Entrée de stock** (menu « Entrées fournisseurs » → « Nouvelle entrée ») : un bon par livraison,
  avec le fournisseur (ou « ➕ Nouveau fournisseur… » créé à la volée), le n° de facture / BL, la date,
  et **autant de lignes que nécessaire**. Une ligne peut être « ➕ Nouveau produit… » : on tape son nom,
  sa catégorie et son unité, il est créé avec sa référence REL-… en même temps que l'entrée.
  Le magasinier saisit le prix d'achat de la facture ; un nouveau produit doit avoir un prix.
  **Achat par lot** : sur une ligne, « Par lot » (ex. 2 ballons de 100 rouleaux à 17 000 F le ballon) :
  le stock augmente de 200 rouleaux et le prix unitaire est calculé (170 F). Le conditionnement est
  retenu sur le produit pour les prochaines entrées.
- **Inventaire** (Stocks → « Inventaire ») : on saisit le comptage de tous les produits sur une seule
  page ; seuls les écarts sont enregistrés.

## PDF et Excel

| Document | Où | Formats |
|---|---|---|
| Mouvements de stock (période, dates précises, type, article, client livré) | Mouvements | PDF, Excel |
| État du stock du magasin | Stocks | PDF, Excel |
| Bon de livraison (avec signatures magasinier / livreur / client) | Détail d'une sortie | PDF |
| Bon d'entrée fournisseur | Détail d'une entrée | PDF |
| Demande d'approvisionnement | Détail d'une demande | PDF |
| Approvisionnements du mois (tous clients) | Approvisionnements du mois | PDF, Excel |
| **Rapport d'un client** (par produit, livraisons, utilisations, demandes) | Fiche du client, liste des clients, ligne du mois, « Stock de mon client » | PDF, Excel |
| **Rapport par client** (une page / un onglet par client) | Clients, Approvisionnements du mois | PDF, Excel |
| Coût par client | Coût par client | CSV |

Les montants (valeur du stock, prix sur le bon de livraison) n'apparaissent que pour le super admin.
Un sous-contrôleur ne peut sortir que les rapports de ses propres clients. Les quantités « en route »
(livraison pas encore confirmée) ne sont jamais comptées comme perdues.
Les PDF utilisent WeasyPrint (déjà dans requirements.txt).

## Demandes d'approvisionnement et liste de base

- **Liste de base** : pour chaque client, les produits et quantités livrés normalement chaque mois.
  Elle se remplit dans la fiche du client (colonne « Liste de base / mois ») ou par Excel :
  Clients → « Liste de base (Excel) » (le fichier téléchargé contient les listes actuelles ;
  on le modifie et on le réimporte).
- **Demande d'approvisionnement** (contrôleurs) : menu « Demander des produits ». On ajoute
  autant de lignes que nécessaire et on envoie tout d'un coup.
  - « Approvisionnement du mois » : pré-rempli avec la liste de base du client (à partir du 20, le
    mois proposé est le mois suivant).
  - « Complément / urgence » : seulement les produits qui manquent.
- Le magasin reçoit la demande (Demandes → « Préparer ») : la sortie est pré-remplie, et la
  demande passe en « Servie ».
- **Plusieurs livraisons dans le mois** : chaque sortie est rattachée à un mois
  d'approvisionnement. Menu « Approvisionnements du mois » → « Générer le fichier Excel du mois »
  (récapitulatif par client, détail par produit, chaque livraison, chaque demande).

## Alertes sur téléphone / tablette

Relota s'installe comme une appli (icône sur l'écran d'accueil) et envoie des **notifications même
quand l'appli est fermée** :
- super admin et magasinier : manque signalé, seuil d'un client atteint, stock du magasin bas ou
  critique, réception incomplète ou confirmée ;
- contrôleur : livraison qui part vers son client, livraison annulée.

Chacun active les alertes une fois par appareil : menu **« Alertes sur mon téléphone »** →
**« Activer les alertes sur cet appareil »**, puis « Envoyer une alerte de test ».
- Android : Chrome, rien d'autre à faire (le bouton « Installer l'application » ajoute l'icône).
- iPhone / iPad (iOS 16.4 ou plus) : dans Safari, Partager → « Sur l'écran d'accueil », puis ouvrir
  Relota depuis l'icône et activer les alertes.

⚠️ Les alertes ne marchent que sur l'adresse **https://** de l'appli en ligne (Render), pas sur
`127.0.0.1` depuis un téléphone.

## Les 3 rôles

| Rôle | Ce qu'il voit / fait |
|---|---|
| Super admin | Tout : prix, valeur du stock, coût par client, utilisateurs et rôles |
| Magasinier | Stocks, entrées, sorties, clients, seuils, traitement des signalements — **pas** les montants |
| Contrôleur général | **Tous les clients** : réceptionner, noter les utilisations, demander des produits, fichier du mois |
| Sous-contrôleur | Seulement **les clients qui lui sont attribués** : réceptionner, noter ses utilisations, demander des produits |

Les comptes et les rôles se gèrent dans **Utilisateurs & rôles** (super admin). Pour un contrôleur,
on coche directement les clients qu'il contrôle.

## Lancer en local

```bash
python -m venv venv
source venv/bin/activate          # Windows : venv\Scripts\activate
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_demo        # données de démonstration (optionnel)
python manage.py runserver
```

Comptes de démo : `admin / admin123` (super admin), `magasinier / magasin123`,
contrôleurs `ndzie`, `malanda`, `okouri`, `koubemba`, `yoka`, `sita` / `controle123`.

Pour repartir de zéro sans démo : `python manage.py createsuperuser`.

En local, les emails ne sont pas envoyés : ils s'affichent dans le terminal.

Tests : `python manage.py test logistique`

## Déployer sur Render

- **Build command** : `./build.sh`
- **Start command** : `gunicorn relota.wsgi:application`
- Variables d'environnement :

| Variable | Exemple |
|---|---|
| `SECRET_KEY` | une longue chaîne aléatoire |
| `DEBUG` | `0` |
| `ALLOWED_HOSTS` | `relota-logistique.onrender.com` |
| `CSRF_TRUSTED_ORIGINS` | `https://relota-logistique.onrender.com` |
| `DATABASE_URL` | fourni par la base PostgreSQL Render |
| `SITE_URL` | `https://relota-logistique.onrender.com` (lien dans les emails) |
| `EMAIL_HOST` | `smtp.gmail.com` |
| `EMAIL_PORT` | `587` |
| `EMAIL_HOST_USER` | l'adresse d'envoi |
| `EMAIL_HOST_PASSWORD` | mot de passe d'application Gmail |
| `DEFAULT_FROM_EMAIL` | `Relota Logistique <adresse@gmail.com>` |
| `VAPID_PUBLIC_KEY` | généré par `python manage.py cles_notifications` |
| `VAPID_PRIVATE_KEY` | généré par la même commande (à garder secret) |
| `VAPID_EMAIL` | une adresse de contact |

Les clés de notification se génèrent **une seule fois**. Si on les change, chaque appareil doit
réactiver ses alertes.

## Organisation du code

```
logistique/
  models.py      Produit, Client, Sortie (+ LigneSortie), MouvementStock, Profil,
                 StockSite (stock + seuil par client), Utilisation, Signalement
  services.py    toutes les opérations de stock (entrée, sortie, réception, annulation, ajustement,
                 utilisations, seuils, signalements)
  emails.py      emails de réception (avec / sans prix) et de signalement
  notifications.py  alertes sur téléphone (Web Push)
  importation.py    modèle Excel et import des produits
  views.py       pages
  templates/     gabarits HTML (design vert Relota)
  management/commands/seed_demo.py   données de démo
  tests.py
```

Chart.js et les icônes Lucide sont inclus dans `static/logistique/vendor/` : l'application
n'a pas besoin d'un CDN pour s'afficher.
