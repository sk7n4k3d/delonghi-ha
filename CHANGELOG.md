# Changelog

All notable changes to this integration are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), versions follow [SemVer](https://semver.org/).

## [Unreleased]

## [1.9.16] — 2026-12-19

### Fixed

- **Eau chaude servie deux fois sur PrimaDonna Soul (#107, #139).** Une
  requête LAN journalisée pouvait déclencher un second service d'eau chaude.
  Le correctif de atom2558 idempotente la commande : après une boisson
  demandée, la demande LAN immédiate suivante ne redémarre plus le cycle.
- **Correctif lint W605 dans la commande brew (#140).** Échappement hexadécimal
  mis en minuscules dans la vérification de la commande de brassage
  (`coordinator.py`, `b"\xF0"` → `b"\xf0"`). Octets identiques, aucun
  changement de comportement.

## [1.9.15] — 2026-12-14

### Added

- **Âge de l'instantané des compteurs (#135).** Chaque capteur de compteur expose
  maintenant l'âge de sa photo (heure locale, heure UTC et epoch Unix) pour
  détecter un instantané figé ; rafraîchi à chaque cycle de polling, l'attribut
  `counter_snapshot_at` est également ajouté aux entités capteurs de compteur.
- **Capteur de dureté de l'eau sur Magnita/Specialita (#145, ferme les PRs
  communautaires #104 et #112).** `sensor.water_hardness` (BPM, état
  `unavailable` tant que l'appareil ne l'a pas rapportée) et boussole
  d'entretien `binary_sensor.water_hardness_alert` (seuil ≥ 60 BPM par
  défaut). Configuration : `water_hardness_source` (`auto`, `app` ou
  `manual`), `water_hardness_bpm`, `water_hardness_alert_threshold` —
  tout optionnel, désactivé par défaut.
- **Restauration de la dureté de l'eau après redémarrage (#145).** Le
  capteur et la boussole restaurent la dernière dureté et la dernière
  alerte via `restore_state`.
- **Évitements de doublons sur les cartes Miele/De'Longhi (@eaandrea, #142).**
  Les cartes partagent désormais des données d'état évitements propres à
  chaque carte — plus de doublons quand plusieurs instances sont
  configurées.
- **`_attr_unit` exposé sur les capteurs d'intensité du café (@eaandrea,
  #142).** Unités explicites (`g`, `ml`) sur les capteurs d'intensité
  d'extraction.
- **Prise en charge d'Heimplanet (@eaandrea, #142).** Ajout du modèle
  `heimplanet` (config flow, mapping de capacités).
- **Boutons d'arrêt manuel (option « Manual Stop Buttons », @eaandrea,
  #142, ferme #53).** Boutons « Stop Extraction », « Stop Milk/Hot Water »
  et « Stop Steam » dans l'UI (visibles uniquement si l'option est
  activée) ; la vérification du statut de la machine est ignorée pour ces
  commandes (la machine peut être occupée), et un second appui pendant un
  arrêt en cours est ignoré.
- **Gestionnaire d'évitements unifié (@eaandrea, #142).** Les timers
  d'évitements d'extraction et de préchauffage sont gérés par un
  gestionnaire central avec une TTL configurable ; les timers sont
  correctement annulés quand les capteurs sont supprimés, et les
  attributs TTL des capteurs sont rafraîchis pendant les cycles d'évitements.
- **Évitements de préchauffage (@eaandrea, #142).** La carte ne déclenche
  plus le préchauffage sur les changements de `connection_status` et ne
  se déclenche plus quand la machine est hors ligne.

### Changed

- **Version de Python minimum : 3.11 → 3.12 (#144).** Nécessaire pour la
  famille de syntaxe PEP 695.
- **Dépendances de dev épinglées sur des revisions de commit
  (@dependabot, #141).** `ruff` (0.15.x → 0.16a6), `pre-commit-hooks`
  (v6.0.0 → 90352d3) et `home-assistant/actions/hassfest`
  (e343de0) sont maintenant épinglés sur des revisions complètes —
  durcissement de la supply-chain.

### Fixed

- **Capteurs de dureté de l'eau absents sur les modèles
  Magnita/Specialita (#145, ferme les PRs communautaires #104 et
  #112).** Voir « Added » ci-dessus.
- **Le message d'état reste affiché quand un capteur `message` existe
  (#138).** `DeLonghiEntity.name` ne renvoie plus `None` quand un
  message d'état existe — la bannière reste visible sur la carte de la
  machine.
- **Évitements de préchauffage ignorés sur les changements de statut de
  connexion (@eaandrea, #142).** Voir « Added ».
- **Évitements de doublons sur les cartes partagées (@eaandrea,
  #142).** Voir « Added ».
- **Second appui ignoré pendant un arrêt manuel en cours
  (@eaandrea, #142).** Voir « Added ».

## [1.9.15] — 2026-12-14

### Added

- **Âge de l'instantané des compteurs (#135).** Chaque capteur de compteur expose
  maintenant l'âge de sa photo (heure locale, heure UTC et epoch Unix) pour
  détecter un instantané figé ; rafraîchi à chaque cycle de polling, l'attribut
  `counter_snapshot_at` est également ajouté aux entités capteurs de compteur.