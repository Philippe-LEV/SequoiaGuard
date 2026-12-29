# SequoiaGuard

La sauvegarde de vos dossiers, simple et programmable, pour Windows et Ubuntu.

- Sauvegardes manuelles ou programmées
- Copie simple ou archives 7z, tar.zst, ZIP
- Sauvegardes complètes ou différentielles
- Mot de passe facultatif pour les archives 7z (contenu et noms des fichiers chiffrés)
- Restauration intégrée
- Windows et Ubuntu, interface traduisible
- Aucune collecte de données

![Mes tâches](images/taches.png)

## Installation

- **Windows** : téléchargez l’installateur dans les Releases du dépôt, puis lancez-le.
- **Ubuntu** : `sudo apt install ./sequoiaguard_1_0_all.deb`

**Mot de passe oublié : les sauvegardes protégées sont irrécupérables.**

Pour compiler sous Windows (Python 3.14 ou plus récent) : `construire_exe.bat`, puis `SequoiaGuard.iss` avec Inno Setup.

## Utilisation

Voir le [mode d’emploi (PDF)](Mode_d_emploi_SequoiaGuard.pdf).

![Paramètres](images/parametres.png)

## Traductions

Copiez `fr.json` (dossier `Langage`), traduisez les valeurs et ajoutez-le au même dossier.

## Informations

[Licence MIT](LICENSE) · [Confidentialité](privacy.html) · [Conditions](terms.html)

Réalisé par Philippe LEVEQUE avec l’aide de Claude AI. Inclut 7-Zip © Igor Pavlov (version Windows).
