# SequoiaGuard

**Philippe LEVEQUE, [licence MIT](license.html). Avec l’aide de Claude AI.**

Application de sauvegarde de dossiers pour Windows et Ubuntu (GTK).

![Liste des tâches](images/taches.png)

## Fonctions

- Des tâches de sauvegarde : plusieurs dossiers et fichiers vers un ou plusieurs emplacements.
- Lancement manuel, quotidien, hebdomadaire ou mensuel, avec rattrapage des sauvegardes manquées.
- Archives 7z, tar.zst ou ZIP, ou copie sans compression.
- Sauvegarde complète ou différentielle, protection par mot de passe en 7z.
- Restauration classée par emplacement de sauvegarde.
- Taille des données, espace libre, journal et notifications.

## Installation

Téléchargez la [dernière version](https://github.com).

- Windows : lancez `SequoiaGuard_Setup_1.3.exe`.
- Ubuntu : dans le dossier du paquet, lancez la commande ci-dessous.

```bash
sudo apt install ./sequoiaguard_1_3_all.deb
```

### Codes de retour de l'installateur Windows (Inno Setup)

Pour un déploiement automatisé (Microsoft Store, WinGet, Intune), l'installateur accepte les commutateurs silencieux `/VERYSILENT /SUPPRESSMSGBOXES /NORESTART` et renvoie les codes de sortie suivants :

| Code de retour | Signification |
|---|---|
| **0** | Installation réussie |
| **1** | Échec d'initialisation de l'installateur |
| **2** | Installation annulée par l'utilisateur |
| **3** | Erreur fatale lors de la préparation de l'étape suivante |
| **4** | Erreur fatale lors de l'exécution de l'installation |
| **5** | Installation annulée par l'utilisateur (invite de confirmation) |
| **6** | L'installateur a été arrêté de force par le débogueur |
| **7** | Échec de la préparation de l'installation (système incompatible) |
| **8** | Redémarrage requis pour terminer l'installation |

## Préparer une tâche

![Dossiers et sous-dossiers](images/liste_dossiers.png)

![Réglages d’une tâche](images/reglage_tache.png)

## Restauration

![Restaurer](images/restaurer.png)

## Paramètres

![Paramètres](images/parametres.png)

## Documents

- [Mode d’emploi (PDF)](Mode_emploi_SequoiaGuard.pdf)
- [Licence](license.html), [confidentialité](privacy.html), [conditions d’utilisation](terms.html)

## Licence

© 2026 Philippe LEVEQUE. Distribué sous [licence MIT](license.html). Avec l’aide de Claude AI.

