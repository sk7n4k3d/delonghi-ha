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
  désormais `snapshot_at` (l'horodatage Ayla `data_updated_at` de la propriété
  qui l'alimente) et `snapshot_age_min` (l'ancienneté en minutes). #112 a établi
  que la machine publie ses compteurs selon son propre rythme — une fois par
  semaine sur DL-millcore, irrégulièrement sur DL-striker-cb — donc un chiffre
  immobile peut être parfaitement sain ; sans âge visible, l'utilisateur ne peut
  pas distinguer ce cas d'un pipeline mort. L'âge est **par compteur** et non
  global : un total sommé sur plusieurs propriétés rapporte l'âge de son entrée
  la plus ancienne, une somme n'étant jamais plus fraîche que son addend le plus
  vieux. Les deux attributs décrivent le datapoint cloud : ils sont donc omis
  quand la propriété ne porte pas d'horodatage, et retirés tant qu'un repli
  `set_baseline_from_screen` est ce que le capteur affiche — un âge frais à côté
  d'un nombre saisi à la main le ferait passer pour une mesure. Ils reviennent
  d'eux-mêmes quand le cloud rattrape le repli ou qu'il est supprimé. Aucun
  changement de comportement : cadence de rafraîchissement inchangée.
- **Le correctif #112 est un diagnostic, pas un bug.** La section « Forcing Data
  Refresh » du README était trop optimiste : le ping rafraîchit le moniteur et
  l'état, pas les compteurs sur DL-millcore, où un `get_properties` juste après
  une boisson renvoie les mêmes valeurs.

## [1.9.14] — 2026-12-13

### Added

- **Diagnostics de fraîcheur du moniteur LAN (#97).** Les diagnostics exposent
  désormais l'âge du dernier moniteur LAN, pour distinguer un moniteur figé d'une
  machine réellement silencieuse.
- **Inférence des phases café sur DL-millcore (#113).** Sur PrimaDonna Soul,
  l'état *Brewing* est déduit des moniteurs LAN frais et vérifiés (actions
  listées dans l'issue), sans toucher au chemin cloud Eletta ni aux états lait,
  nettoyage et repos ; les échantillons mélangés, périmés ou malformés sont
  rejetés.
- **Expérience optionnelle de sélection de grains F0 (DL-millcore uniquement,
  #109).** Service dédié envoyant un paquet B9 F0 (CRC + timestamp, sans
  signature ECAM ni repli cloud), sur les index capteur exacts 0-6. Désactivé
  par défaut, la sélection historique et l'authentification transport sont
  préservées.

### Fixed