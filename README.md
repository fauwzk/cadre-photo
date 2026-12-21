# 🖼️ Cadre photo

Transformez une tablette ou un vieil iPhone en **cadre photo connecté**, hébergé chez vous (sur un NAS ou un PC).

- Albums de photos et vidéos, choisis **appareil par appareil**
- **Albums partagés iCloud** synchronisés automatiquement (la famille ajoute des photos depuis son iPhone)
- Date, lieu et auteur de chaque photo, heure et **météo**, **mode nuit**
- **Aperçu** de chaque appareil à sa vraie résolution, **relance à distance**
- Aucun compte ni service payant ; Python seul, sans dépendance

## Installation sur un NAS (Docker)

Avec Docker Compose (Synology Container Manager, QNAP Container Station, Unraid, Portainer…) :

```yaml
services:
  cadre-photo:
    image: ghcr.io/fauwzk/cadre-photo:latest
    container_name: cadre-photo
    restart: unless-stopped
    ports:
      - "8080:8080"
    environment:
      - TZ=Europe/Paris
    volumes:
      - ./data:/data
```

Ce fichier est fourni dans le dépôt : [`docker-compose.yml`](docker-compose.yml).
Pour changer le **port** (s'il est déjà pris) ou le **dossier des données**, copiez [`.env.example`](.env.example) en `.env` et modifiez
`CADRE_HTTP_PORT` et `CADRE_DATA_PATH`. Il contient aussi les options en commentaire : mot de passe, dossier photos du NAS et utilisateur.
L'image est construite automatiquement pour les NAS Intel/AMD (amd64) et ARM (arm64, armv7).

Pour construire l'image vous-même plutôt que de la télécharger :

```sh
git clone https://github.com/fauwzk/cadre-photo.git
cd cadre-photo
docker compose up -d --build   # après avoir remplacé « image: » par « build: . »
```

**Données** : tout est rangé dans le volume `/data` : `media/` (albums), `data.json` (appareils), `icloud.json` et `meta.json` (caches).
Pour que les photos soient sur un partage du NAS, montez-le sur `/data/media`.

### Variables d'environnement

| Variable | Rôle |
|---|---|
| `TZ` | Fuseau horaire (ex. `Europe/Paris`) |
| `CADRE_PASSWORD` | Mot de passe de la page d'administration (le nom d'utilisateur est libre) |
| `CADRE_NO_GEOCODE=1` | N'envoie pas les coordonnées GPS des photos à OpenStreetMap (le lieu ne s'affiche plus) |
| `CADRE_PORT` | Port d'écoute dans le conteneur (8080 par défaut) |
| `CADRE_MEDIA_DIR` | Dossier des albums (défaut : `/data/media`) |

## Installation sur un PC Windows (sans Docker)

Installez Python 3, puis double-cliquez sur `demarrer.bat`. Au premier lancement, autorisez Python sur le **réseau privé**.

## Utilisation

- **Sur la tablette ou l'iPhone** (même Wi-Fi), ouvrez simplement l'adresse du serveur, par exemple `http://192.168.1.20:8080`,
  puis touchez **▶ Lancer le diaporama**. Un appareil déjà connu démarre tout seul après 10 secondes.
  Ajoutez la page à l'écran d'accueil pour lancer le cadre en un geste, en plein écran.
- **Administration** : `http://IP-du-serveur:8080/admin`, ou le bouton ⚙️ de la page d'accueil.

### Albums
- Glissez des photos et vidéos dans un album. Elles sont gardées en taille originale par défaut ;
  la case « Réduire à 2560 px » les allège pour les vieux appareils, en gardant la date et le lieu.
- **☁️ Importer un album partagé iCloud** : sur l'iPhone, Photos → l'album partagé → bouton de partage → **Copier le lien**,
  puis collez ce lien. Le nouveau format (`https://photos.icloud.com/shared/album/…`) et l'ancien
  (`https://www.icloud.com/sharedalbum/#…`) fonctionnent tous les deux. Vous pouvez importer autant d'albums que vous voulez.
  L'album est vérifié toutes les 15 minutes : les photos ajoutées ou retirées dans iCloud le sont aussi sur le cadre.
  Une photo supprimée dans l'admin n'est pas téléchargée à nouveau.
  - À l'import, choisissez **Tout importer** (les nouvelles photos arrivent seules) ou **Choisir les photos**
    (vignettes à cocher ; les nouvelles ne sont pas ajoutées sans vous), et si les **vidéos** doivent être importées.
    Le bouton « Choisir les photos… » de l'album permet de changer d'avis à tout moment.
  - Nouveau format : photos **originales**, avec leur date. Les photos HEIC sont prises en JPEG et les vidéos en version compatible quand Apple les fournit.
  - Ancien format : qualité « album partagé » (environ 2048 px), avec le prénom de la personne qui a ajouté la photo et sa légende.
  - *Limites* : ces interfaces sont celles des pages web d'Apple, non officielles, et peuvent changer.
    Le lieu n'est affiché que si la photo contient encore ses coordonnées GPS.

### Appareils

Pour chaque appareil : **ordre des photos** (aléatoire, chronologique ou plus récentes d'abord, d'après la date de prise de vue)
et **Afficher les vidéos** (décochez pour n'afficher que les photos de ses albums).

**Nouvelles photos** : quand des photos ou vidéos arrivent dans les albums d'un appareil (envoi, nouvel album coché,
synchro iCloud), le cadre affiche un petit message, joue un léger son, puis les montre en premier. Les deux se désactivent
par appareil. Le cadre essaie d'activer le son dès le chargement. Quand le navigateur l'interdit (iPhone/iPad : toujours), un message
demande de toucher l'écran une fois. Pour l'avoir sans toucher : sur Android, ajoutez le cadre à l'écran d'accueil depuis
Chrome ; sur PC avec Firefox, cadenas de l'adresse → Lecture automatique → « Autoriser l'audio et la vidéo ».
Jamais de son en mode nuit.

**Ordre des photos** : aléatoire, plus anciennes ou plus récentes d'abord. Avec plusieurs albums cochés, deux cases
s'activent : **Album par album** (les albums passent l'un après l'autre, tirés au hasard) et **Afficher le nom de l'album**.

**Police** : moderne, classique, arrondie, étroite, machine à écrire ou manuscrite (polices de l'appareil : le rendu varie un peu
entre iPhone et Android).

**Orientation** : « Automatique » suit l'appareil quand on le tourne (le verrou de rotation doit être désactivé).
Si l'appareil reste bloqué dans un sens (support, verrou de rotation), choisissez Paysage ou Portrait : l'affichage est
tourné par le cadre lui-même ; « sens inverse » tourne de l'autre côté. L'admin affiche la zone utilisée par chaque appareil.

**Mode nuit** : la case « Activer le mode nuit » l'allume ou l'éteint sans perdre les heures choisies. En « Horloge seule », l'horloge change de place chaque minute (protège les écrans OLED) et sa luminosité est
réglable ; en « Photos assombries », l'heure reste à pleine luminosité. Une page web ne peut pas régler le rétroéclairage :
baissez aussi la luminosité de l'appareil si besoin.

**Taille du texte** (petite à très grande) et **disposition** : classique (date à gauche, heure à droite), inversée,
heure en haut, centrée (heure en haut, date en bas) ou minimale (heure seule). Le bouton « Aperçu » montre le résultat.

**Notifications** : son (carillon, clochette, doux, bulle, trois notes), volume, durée du pop-up, bouton ▶ pour écouter le son dans l'admin, bouton
« Tester sur l'appareil », et pop-up « Réglages mis à jour » sur l'appareil après chaque enregistrement (désactivable).

**Sur le cadre**, le bouton 🌙 / ☀️ des commandes (touchez l'écran) active ou désactive le mode nuit de l'appareil.

**État de l'appareil** (dans l'admin) : modèle, batterie et charge (Android ; les iPhone/iPad ne la communiquent pas),
réseau, lancement depuis l'écran d'accueil ou le navigateur, son autorisé ou non, mode nuit, photo affichée.

**Son des vidéos** : « Coupé, activé en touchant l'écran » (par défaut), « Toujours coupé » ou « Activé dès le début ».
Chaque appareil apparaît dans l'onglet **Appareils** dès sa première connexion. Il garde son identité grâce à son adresse
`…/frame?id=…`, au stockage du navigateur et à un cookie. On y règle :
- les **albums affichés** ;
- **Changer d'image toutes les** … secondes, minutes ou heures (de 3 s à 1 jour) ;
- le cadrage (photo entière / remplir l'écran) et l'ordre aléatoire ;
- la **date, le lieu et l'auteur** de chaque photo ;
- l'**heure** et la **météo** d'une ville (Open-Meteo). Si la ville est dans un autre fuseau horaire, son heure s'affiche aussi ;
- le **mode nuit** : écran noir, horloge seule ou photos assombries (luminosité réglable), sur une plage horaire ;
- **Aperçu** : affiche le cadre tel que l'appareil le voit, à sa vraie résolution (ex. iPhone 7 : 750 × 1334 px), avec un bouton pour le pivoter ;
- **↻ Relancer** : redémarre le diaporama sur l'appareil, en 30 secondes au plus.

Sur le cadre, touchez l'écran pour afficher le nom de l'appareil et les boutons précédent, suivant, relancer et plein écran.

### Conseils
- **iPhone / iPad** : Réglages → Luminosité → *Verrouillage auto* : **Jamais**. Avec *Accès guidé* (Accessibilité), l'appareil reste bloqué sur le cadre.
- **Android** : activez « Rester activé » (options pour les développeurs) et laissez l'appareil branché.
- Vidéos : préférez le **MP4 (H.264)**. Elles démarrent sans le son, car les navigateurs bloquent la lecture automatique avec le son.
- Le mode nuit ne peut pas régler le rétroéclairage : baissez aussi la luminosité de l'appareil si besoin.

## Vie privée
Tout reste sur votre serveur. Seules ces requêtes sortent vers Internet :
- les coordonnées des photos, arrondies à environ 1 km, vers OpenStreetMap pour trouver le nom des lieux (désactivable) ;
- la ville choisie pour la météo, vers Open-Meteo ;
- les albums partagés iCloud que vous avez importés.

## Cadrage et disposition

**Cadrage** (par appareil, avec un bouton « Appliquer ce cadrage à tous les appareils ») :
- *Automatique* : la photo remplit l'écran si on n'en coupe pas plus que le pourcentage choisi (25 % par défaut), sinon elle reste entière.
- *Photo entière* ou *Remplir l'écran*.
- Bandes autour d'une photo entière : noires ou **photo floutée** (plus de barres noires).

**Point à garder** (pour toutes les photos, tous appareils) : bouton 🎯 sur une photo dans l'onglet Albums, puis touchez
ce qui compte (un visage…). Quand la photo est recadrée, cette zone reste visible. Aperçus paysage et portrait inclus.

**Éditeur de disposition** (bouton « ✏️ Éditeur de disposition… » sur chaque appareil) : faites glisser l'heure,
la date/le lieu de la photo et le nom de l'album sur un aperçu à la taille de l'écran de l'appareil, réglez la taille de
chaque bloc, positions rapides et aimant au centre. Enregistrer passe l'appareil en disposition « Personnalisée ».

