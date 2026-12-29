# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Philippe LEVEQUE
"""Sauvegarde de dossiers : copie les fichiers nouveaux ou modifiés, sans rien supprimer."""
import calendar
import contextlib
import fnmatch
import hashlib
import json
import ntpath
import os
import queue
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unicodedata
import urllib.request
import zipfile
import tkinter as tk
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

try:  # facultatif : icône dans la zone de notification
    import pystray
    from PIL import Image, ImageDraw
except Exception:
    pystray = None

# Windows : réglages dans « config », à côté de l'application (portable).
# Installée dans « Program Files » (lecture seule), elle les range dans %APPDATA%\SequoiaGuard.
BASE = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
INSTALLE = any(os.environ.get(v) and BASE.is_relative_to(Path(os.environ[v]).resolve())
               for v in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"))
DONNEES = (Path(os.environ.get("APPDATA") or Path.home()) / "SequoiaGuard"
           if INSTALLE else BASE)


def preparer_donnees():
    """Premier lancement installé : reprend les réglages et les listes déjà présents."""
    local = os.environ.get("LOCALAPPDATA")
    anciens = [BASE] + ([Path(local) / "Programs" / "SequoiaGuard"] if local else [])
    for nom in ("config", "Listes de tâches"):
        source = next((a / nom for a in anciens if (a / nom).is_dir()), None)
        if source and not (DONNEES / nom).exists():
            # copie du contenu seul : la protection en lecture seule ne doit pas suivre
            for fichier in source.rglob("*"):
                if fichier.is_file():
                    cible = DONNEES / nom / fichier.relative_to(source)
                    cible.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(fichier, cible)
    (DONNEES / "Langage").mkdir(parents=True, exist_ok=True)
    notice = BASE / "Langage" / "LISEZMOI.txt"
    if notice.is_file():
        shutil.copyfile(notice, DONNEES / "Langage" / notice.name)


if INSTALLE:
    try:
        preparer_donnees()
    except OSError:
        pass  # l'application signalera le dossier impossible à écrire
if os.name == "nt" or INSTALLE:
    CONFIG = DONNEES / "config" / "taches.json"
    OPTIONS = DONNEES / "config" / "options.json"
else:
    CONFIG = Path.home() / ".sauvegarde_dossiers.json"
    OPTIONS = Path.home() / ".sequoiaguard_options.json"

# Traductions : un fichier par langue dans le dossier « Langage » (voir Langage/LISEZMOI.txt)
LANGAGES = BASE / "Langage"
LANGAGES_PERSO = DONNEES / "Langage"  # traductions ajoutées par l'utilisateur
TRADUCTIONS = {}
LANGUE = "fr"


def fichiers_langues():
    """{code: fichier} ; celui de l'utilisateur remplace celui de l'application."""
    return {f.stem: f for dossier in (LANGAGES, LANGAGES_PERSO)
            for f in sorted(dossier.glob("*.json"))}


def langues():
    """{code: nom affiché} des fichiers de langage présents."""
    trouvees = {}
    for code, fichier in fichiers_langues().items():
        try:
            donnees = json.loads(fichier.read_text(encoding="utf-8-sig"))
            donnees["textes"].items()
            trouvees[code] = str(donnees.get("_langue", code))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass  # fichier illisible ou mal formé : ignoré
    return trouvees


def charger_langue(code):
    global LANGUE
    TRADUCTIONS.clear()
    LANGUE = code if code in langues() else "fr"
    try:
        fichier = fichiers_langues()[LANGUE]
        TRADUCTIONS.update(json.loads(fichier.read_text(encoding="utf-8-sig"))["textes"])
    except (OSError, ValueError, KeyError, TypeError):
        pass  # sans fichier, les textes français du programme sont utilisés


def T(texte, **valeurs):
    """Texte dans la langue choisie ; le français du programme sert de secours."""
    traduit = TRADUCTIONS.get(texte) or texte
    if not valeurs:
        return traduit
    try:
        return traduit.format(**valeurs)
    except (KeyError, ValueError, IndexError, AttributeError):  # traduction fautive
        return texte.format(**valeurs)


try:
    charger_langue(json.loads(OPTIONS.read_text(encoding="utf-8")).get("langue", "fr"))
except (OSError, ValueError, AttributeError):
    charger_langue("fr")
ICI = Path(__file__).resolve()
PORT = 47653
CACHE = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache") / "SequoiaGuard" / "cache"
VERSION = "1.2"
ATTENTE = timedelta(minutes=10)
FREQUENCES = ("Manuelle", "Chaque jour", "Chaque semaine", "Chaque mois")
JOURS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
SIMULATION = Path.home() / "SequoiaGuard_simulation.txt"


def changer_disque(taches, ancien, nouveau):
    """Remplace le début des chemins de toutes les tâches."""
    taches = json.loads(json.dumps(taches))
    for p in taches.values():
        for cle in ("sources", "destinations", "zip", "ignores"):
            if cle in p:
                p[cle] = [nouveau + c[len(ancien):] if c.upper().startswith(ancien.upper())
                          else c for c in p[cle]]
    return taches


def disque_portable():
    """Lettre du disque de l'application, si ce n'est pas celui de Windows."""
    disque = os.path.splitdrive(str(BASE))[0]
    systeme = os.environ.get("SystemDrive", "C:")
    return disque if os.name == "nt" and disque.upper() != systeme.upper() else ""


def vers_portable(taches):
    d = disque_portable()
    return changer_disque(taches, d, "?:") if d else taches


def depuis_portable(taches):
    d = os.path.splitdrive(str(BASE))[0]
    return changer_disque(taches, "?:", d) if os.name == "nt" else taches


DOSSIER_LISTES = DONNEES / "Listes de tâches"
POINTEUR = CONFIG.with_name("liste_courante.txt")


def charger():
    try:
        profils = json.loads(CONFIG.read_text(encoding="utf-8"))
        if profils:
            if "Mon profil" in profils:
                profils.setdefault(T('Ma tâche'), profils.pop('Mon profil'))
            return depuis_portable(profils)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        if CONFIG.exists():
            os.replace(CONFIG, CONFIG.with_suffix(".bak"))
    return {"Ma tâche": {"sources": [], "destinations": []}}


def nom_cible(source):
    p = Path(source)
    return p.name or "Disque_" + p.drive.rstrip(":").strip("\\")


def dossier_dans(source):
    """Nom dans la sauvegarde : les fichiers choisis un à un vont dans « Fichiers »."""
    return "Fichiers/" + nom_cible(source) if os.path.isfile(source) else nom_cible(source)


def contient(parent, enfant):
    a = os.path.normcase(os.path.realpath(parent))
    b = os.path.normcase(os.path.realpath(enfant))
    try:
        return os.path.commonpath([a, b]) == a
    except ValueError:  # disques différents
        return False


def a_copier(src, dst):
    if not os.path.exists(dst):
        return True
    s, d = os.stat(src), os.stat(dst)
    return s.st_size != d.st_size or abs(s.st_mtime - d.st_mtime) > 2


def est_admin():
    if os.name != "nt":
        return False
    import ctypes
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def powershell(script):
    r = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference='Stop'; " + script],
        capture_output=True, text=True, errors="replace", timeout=300,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode:
        raise OSError(r.stderr.strip() or T('échec de PowerShell'))
    return r.stdout.strip()


PAGE_MAJ = "https://github.com/Philippe-LEV/SequoiaGuard/releases/latest"
API_MAJ = "https://api.github.com/repos/Philippe-LEV/SequoiaGuard/releases/latest"


def version_nombres(texte):
    """« v1.2.0 » -> (1, 2) : les zéros finaux ne comptent pas."""
    nombres = [int(n) for n in re.findall(r"\d+", texte)]
    while nombres and not nombres[-1]:
        nombres.pop()
    return tuple(nombres)


def chercher_version():
    """Numéro de la dernière Release publiée sur GitHub."""
    requete = urllib.request.Request(API_MAJ, headers={"User-Agent": "SequoiaGuard/" + VERSION})
    with urllib.request.urlopen(requete, timeout=10) as reponse:
        return str(json.load(reponse)["tag_name"]).lstrip("vV")


def ordre_alpha(element):
    """Clé de tri des tâches : sans tenir compte des majuscules ni des accents."""
    nom = unicodedata.normalize("NFKD", element[0].casefold())
    return "".join(c for c in nom if not unicodedata.combining(c))


class Cliches:
    """Clichés instantanés Windows (VSS), créés seulement si un fichier résiste."""

    def __init__(self, msg):
        self.msg, self.volumes = msg, {}

    def chemin(self, src):
        lecteur, reste = ntpath.splitdrive(ntpath.abspath(src))
        lecteur = lecteur.upper()
        if not re.fullmatch("[A-Z]:", lecteur):
            raise OSError(T('cliché impossible hors disque local : {src}', src=src))
        if lecteur not in self.volumes:
            try:
                sortie = powershell(
                    "$r = Invoke-CimMethod -ClassName Win32_ShadowCopy -MethodName Create "
                    f"-Arguments @{{Volume='{lecteur}\\'; Context='ClientAccessible'}}; "
                    "if ($r.ReturnValue -ne 0) { throw \"code VSS $($r.ReturnValue)\" }; "
                    "$s = Get-CimInstance Win32_ShadowCopy | Where-Object ID -eq $r.ShadowID; "
                    "\"$($s.ID)|$($s.DeviceObject)\"")
                self.volumes[lecteur] = tuple(sortie.split("|", 1))
                self.msg(T('Cliché instantané créé ({lecteur})', lecteur=lecteur))
            except (OSError, subprocess.SubprocessError) as e:
                self.volumes[lecteur] = None
                self.msg(T('Cliché instantané impossible ({lecteur}) : {e}', lecteur=lecteur, e=e))
        if not self.volumes[lecteur]:
            raise OSError(T('fichier illisible, sans cliché : {src}', src=src))
        return self.volumes[lecteur][1] + reste

    def fermer(self):
        for lecteur, cliche in self.volumes.items():
            if not cliche:
                continue
            try:
                powershell(T("Get-CimInstance Win32_ShadowCopy | Where-Object ID -eq '{v}' | Remove-CimInstance", v=cliche[0]))
                self.msg(T('Cliché instantané supprimé ({lecteur})', lecteur=lecteur))
            except (OSError, subprocess.SubprocessError) as e:
                self.msg(T('ERREUR : cliché non supprimé ({lecteur}) {v} : {e}', lecteur=lecteur, v=cliche[0], e=e))
        self.volumes = {}


def copier(src, dst, cliches=None, octets=None):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".partiel"
    try:
        try:
            avant = os.stat(src)
            copier_contenu(src, tmp, octets)
            apres = os.stat(src)
            if (avant.st_size, avant.st_mtime_ns) != (apres.st_size, apres.st_mtime_ns):
                raise OSError(T('fichier modifié pendant la copie : {src}', src=src))
        except OSError:
            if not cliches:
                raise
            shutil.copy2(cliches.chemin(src), tmp)
        if os.path.exists(dst):
            os.chmod(dst, stat.S_IWRITE | stat.S_IREAD)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            os.chmod(tmp, stat.S_IWRITE | stat.S_IREAD)
            os.remove(tmp)


def lire_heures(texte):
    """« 8:00; 18:30 » -> ['08:00', '18:30'], triées et sans doublon."""
    morceaux = [m for m in re.split(r"[;,\s]+", texte) if m]
    if not morceaux:
        raise ValueError(T('aucune heure'))
    return sorted({datetime.strptime(m, "%H:%M").strftime("%H:%M") for m in morceaux})


def jours_semaine(p):
    """Jours d'une tâche hebdomadaire (les tâches 1.0 n'en ont qu'un : « jour »)."""
    return p.get("jours") or [p.get("jour", 0)]


def occurrences(p, t):
    """Dates prévues autour de l'instant t."""
    heures = [datetime.strptime(h, "%H:%M").time()
              for h in lire_heures(p.get("heure", "12:00"))]
    for k in range(-62, 63):
        d = t.date() + timedelta(k)
        freq, jour = p.get("freq"), p.get("jour", 0)
        if (freq == "Chaque jour"
                or freq == "Chaque semaine" and d.weekday() in jours_semaine(p)
                or freq == "Chaque mois"
                and d.day == min(jour, calendar.monthrange(d.year, d.month)[1])):
            for heure in heures:
                yield datetime.combine(d, heure)


def due(p, t):
    if p.get("freq", "Manuelle") == "Manuelle" or not p.get("repere"):
        return False
    repere = datetime.fromisoformat(p["repere"])
    return any(repere < d <= t for d in occurrences(p, t))


def prochaine(p, t):
    return next((d for d in occurrences(p, t) if d > t), None)


def exclu(nom, motifs):
    return any(fnmatch.fnmatch(nom.lower(), m.lower()) for m in motifs)


def est_erreur(texte):
    """Vrai si la ligne du journal doit apparaître en rouge."""
    return (texte.startswith(T('ERREUR'))
            or any(m in texte for m in (T('impossible'), T('refusés'), T('indisponible'), T('incomplète')))
            or bool(re.search(r"\b[1-9]\d* " + re.escape(T("erreur")), texte)))


def nom_liste():
    """Chemin daté et libre : Liste__2026-12-29_14h35.json"""
    base = "Liste__" + time.strftime("%Y-%m-%d_%Hh%M")
    chemin, rang = DOSSIER_LISTES / (base + ".json"), 1
    while chemin.exists():
        rang += 1
        chemin = DOSSIER_LISTES / f"{base}_{rang}.json"
    return chemin


def choisir_liste(chemin):
    """Fait de ce fichier la liste ouverte, rouverte au prochain lancement."""
    global CONFIG
    chemin = Path(chemin)
    POINTEUR.write_text(chemin.name if chemin.parent == DOSSIER_LISTES else str(chemin),
                        encoding="utf-8")
    CONFIG = chemin


def ouvrir_liste_courante():
    """Rouvre la dernière liste ; en crée une au premier lancement."""
    try:
        suivie = POINTEUR.read_text(encoding="utf-8").strip()
    except OSError:
        suivie = ""
    if suivie and (DOSSIER_LISTES / suivie).is_file():
        return choisir_liste(DOSSIER_LISTES / suivie)
    DOSSIER_LISTES.mkdir(parents=True, exist_ok=True)
    existantes = sorted(DOSSIER_LISTES.glob("Liste__*.json"), key=os.path.getmtime)
    if existantes:
        return choisir_liste(existantes[-1])
    neuve = nom_liste()
    if CONFIG.is_file():  # reprend les tâches déjà créées
        shutil.copy2(CONFIG, neuve)
    else:
        neuve.write_text(json.dumps({"Ma tâche": {"sources": [], "destinations": []}},
                                    ensure_ascii=False, indent=2), encoding="utf-8")
    choisir_liste(neuve)


def sauvegardes_de(p, nom):
    """([(date, type, taille, emplacement, chemin)], emplacements absents) d'une tâche."""
    propre = "".join("_" if c in '<>:"/\\|?*' else c for c in nom)
    archives, copies, absents = [], [], []

    def origine(chemin, defaut):
        connus = [c for _, c in lire_chemins(chemin)]
        return "\n".join(connus) if connus else "\n".join(defaut) + T(" (d'après la tâche)")

    for dest in p["destinations"]:
        try:
            for f in archives_de(dest, propre):
                chemin = os.path.join(dest, f)
                infos = os.stat(chemin)
                genre = T("différentielle" if "différentielle" in f[len(propre):] else "complète")
                if "INCOMPLET" in f[len(propre):]:
                    genre += T(' · INCOMPLET')
                archives.append((infos.st_mtime, (
                    time.strftime("%d/%m/%Y %H:%M", time.localtime(infos.st_mtime)), genre,
                    T('{v:.1f} Mo', v=infos.st_size / 1048576),
                    origine(chemin, p["sources"]), dest, chemin)))
        except OSError:
            absents.append(dest)
            continue
        vus = set()
        for source in p["sources"]:
            dedans = dossier_dans(source).split("/")[0]
            dossier = os.path.join(dest, dedans)
            if dedans not in vus and os.path.isdir(dossier):
                vus.add(dedans)
                copies.append(("—", T('copie sans compression : ') + dedans, "—",
                               origine(dossier, [source]), dest, dossier))
    return [v for _, v in sorted(archives, reverse=True)] + copies, absents


def lire_liste(chemin):
    """Relit une liste de tâches enregistrée au format .json."""
    with open(chemin, encoding="utf-8") as f:
        taches = json.load(f)
    if not (isinstance(taches, dict) and taches and all(
            isinstance(p, dict) and isinstance(p.get("sources"), list)
            and isinstance(p.get("destinations"), list) for p in taches.values())):
        raise ValueError(T("ce fichier n'est pas une liste de tâches SequoiaGuard"))
    for p in taches.values():  # ne pas lancer d'anciennes échéances dès l'ouverture
        p["repere"] = datetime.now().isoformat()
    return taches


def archives_de(dest, propre):
    """Archives d'une tâche, de la plus récente à la plus ancienne."""
    nom = re.escape(propre)
    motifs = (nom + r" - (\d{4}-\d\d-\d\d) -- (\d\d) H (\d\d) - (?:complète|différentielle)"
                    r"(?: \((\d+)\))?(?: - INCOMPLET)?\.(?:zip|tar\.zst|7z)",
              nom + r"_(\d{4}-\d\d-\d\d)_(\d\d)(\d\d)(\d\d)(?:_INCOMPLET)?\.(?:zip|tar\.zst|7z)")
    trouvees = []
    for f in os.listdir(dest):
        for motif in motifs:
            if m := re.fullmatch(motif, f):
                date, heure, minute, rang = m.groups()
                trouvees.append(((date, heure, minute, int(rang or 0)), f))
    return [f for _, f in sorted(trouvees, reverse=True)]


def nom_archive(propre, dests, fmt, genre="complète"):
    """« tâche - 2026-12-29 -- 09 H 00 - complète », numéroté si la minute est prise."""
    instant = propre + time.strftime(" - %Y-%m-%d -- %H H %M - ")
    base = instant + genre
    motif = re.escape(instant) + r"(?:complète|différentielle)(?: \((\d+)\))?(?: - INCOMPLET)?\.(?:zip|tar\.zst|7z)"
    rangs = [int(m[1] or 1) for d in dests for x in os.listdir(d)
             if (m := re.fullmatch(motif, x))]
    # toujours au-dessus du dernier numéro : un numéro libéré n'est pas repris
    return f"{base} ({max(rangs) + 1})" if rangs else base


def purger(dest, propre, garder):
    """Supprime les anciennes archives de cette tâche, jamais la dernière complète."""
    if garder < 1:
        return 0
    archives = archives_de(dest, propre)
    complete = next((f for f in archives if "INCOMPLET" not in f), None)
    gardees = set(archives[:garder]) | {complete}
    # la complète d'une différentielle conservée reste indispensable
    gardees |= {(lire_index(os.path.join(dest, f)) or {}).get("base") for f in list(gardees) if f}
    anciennes = [f for f in archives if f not in gardees]
    for f in anciennes:
        os.remove(os.path.join(dest, f))
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(dest, f + ".index.json"))
    return len(anciennes)


# format : (niveau minimum, maximum, par défaut)
NIVEAUX = {"tar.zst": (1, 19, 3), "zip": (1, 9, 6), "7z": (1, 9, 5)}


def niveau_valide(fmt, niveau):
    mini, maxi, defaut = NIVEAUX[fmt]
    return defaut if niveau is None else max(mini, min(maxi, int(niveau)))


def chemin_7z():
    """7-Zip intégré à l'exécutable Windows, sinon celui installé sur la machine."""
    integre = Path(__file__).with_name("7z.exe")
    if os.name == "nt" and integre.exists():
        return str(integre)
    installe = os.path.join(os.environ.get("ProgramFiles", ""), "7-Zip", "7z.exe")
    if os.name == "nt" and os.path.exists(installe):
        return installe
    for nom in ("7z", "7zz", "7za"):
        if trouve := shutil.which(nom):
            return trouve
    raise RuntimeError(T('7-Zip est introuvable'))


JOURNAL_7Z = Path.home() / "SequoiaGuard_7z.log"


def noter_7z(texte):
    """Ce que 7-Zip renvoie, pour comprendre un pourcentage bloqué."""
    try:
        neuf = JOURNAL_7Z.exists() and JOURNAL_7Z.stat().st_size > 200_000
        with open(JOURNAL_7Z, "w" if neuf else "a", encoding="utf-8") as f:
            f.write(texte + "\n")
    except OSError:
        pass


MDP = ""  # mot de passe des archives 7z de l'opération en cours
SIGNATURE_7Z = b"7z\xbc\xaf\x27\x1c"


def executer_7z(arguments, mdp=""):
    """7-Zip sans affichage ; le mot de passe passe par l'entrée standard."""
    return subprocess.run(
        [chemin_7z(), *arguments, "-y", "-sccUTF-8"], input=f"{mdp}\n{mdp}\n".encode(),
        capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode


def archive_chiffree(chemin):
    return executer_7z(["l", os.path.abspath(chemin), "-p?"]) != 0


def mot_de_passe_correct(chemin, mdp):
    return executer_7z(["l", os.path.abspath(chemin)], mdp) == 0


def index_chiffre(fichier):
    try:
        with open(fichier, "rb") as f:
            return f.read(6) == SIGNATURE_7Z
    except OSError:
        return False


def ecrire_index(fichier, index):
    if not MDP:
        with open(fichier, "w", encoding="utf-8") as f:
            json.dump(index, f)
        return
    with tempfile.TemporaryDirectory() as d:  # les noms de fichiers sont chiffrés aussi
        clair = os.path.join(d, "index.json")
        with open(clair, "w", encoding="utf-8") as f:
            json.dump(index, f)
        with contextlib.suppress(FileNotFoundError):
            os.remove(fichier)
        if executer_7z(["a", "-t7z", os.path.abspath(fichier), clair, "-p", "-mhe=on"], MDP):
            raise RuntimeError(T("chiffrement de l'index impossible"))


def lancer_7z(arguments, dossier=None, stop=None, pourcent=None, signal=None, mdp=""):
    """Exécute 7-Zip ; renvoie False si l'utilisateur a demandé l'arrêt."""
    with tempfile.TemporaryFile() as erreurs:
        p = subprocess.Popen(
            [chemin_7z(), *arguments, "-y", "-bsp1", "-bso0", *(["-sccUTF-8"] if mdp else [])], cwd=dossier,
            stdin=subprocess.PIPE if mdp else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=erreurs,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

        depart = time.monotonic()
        noter_7z(f"--- {time.strftime('%d/%m/%Y %H:%M:%S')}  {chemin_7z()} {arguments}")
        if mdp:
            with contextlib.suppress(OSError):
                p.stdin.write(f"{mdp}\n{mdp}\n".encode())
                p.stdin.close()

        reel = [0]  # dernier pourcentage donné par 7-Zip

        def suivre():
            reste = b""
            while bloc := p.stdout.read1(256):
                noter_7z(f"{time.monotonic() - depart:8.1f} s  {bloc!r}")
                reste += bloc
                if trouves := re.findall(rb"(\d+)%", reste):
                    reel[0] = int(trouves[-1])
                    reste = reste[reste.rfind(b"%") + 1:]

        lecteur = threading.Thread(target=suivre, daemon=True)
        lecteur.start()
        debut = time.monotonic()
        while True:
            try:
                p.wait(timeout=0.3)
                break
            except subprocess.TimeoutExpired:
                if stop and stop.is_set():
                    p.kill()
                    p.wait()
                    return False
            if pourcent:
                pourcent(reel[0])
            if signal:  # durée écoulée et pourcentage réel de 7-Zip
                signal(("7z", time.monotonic() - debut, reel[0]))
        lecteur.join()
        if p.returncode:
            erreurs.seek(0)
            raise RuntimeError(T('7-Zip (code {returncode}) : ', returncode=p.returncode)
                               + erreurs.read().decode(errors="replace").strip()[-300:])
    return True


class Archive7z:
    """Rassemble les copies vérifiées dans le cache, puis lance 7-Zip."""

    def __init__(self, chemin, niveau, cache, stop):
        self.chemin, self.niveau, self.stop = os.path.abspath(chemin), niveau, stop
        self.pourcent = self.signal = None
        self.dossier = os.path.join(cache, "a")
        os.makedirs(self.dossier, exist_ok=True)

    def write(self, copie, nom):
        try:
            cible = os.path.join(self.dossier, nom)
            os.makedirs(os.path.dirname(cible), exist_ok=True)
            os.replace(copie, cible)  # déplacement : pas de seconde copie
        except OSError as e:
            raise RuntimeError(T("préparation de l'archive impossible : {e}", e=e)) from e

    def close(self):
        try:
            if not self.stop.is_set():
                lancer_7z(["a", "-t7z", f"-mx={self.niveau}", self.chemin, "*",
                          *(["-p", "-mhe=on"] if MDP else [])],
                          self.dossier, self.stop, self.pourcent, self.signal, mdp=MDP)
        finally:
            effacer(self.dossier)


def effacer(dossier):
    if os.name == "nt":  # les fichiers en lecture seule bloquent la suppression
        for racine, _, fichiers in os.walk(dossier):
            for nom in fichiers:
                try:
                    os.chmod(os.path.join(racine, nom), stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
    shutil.rmtree(dossier, ignore_errors=True)


def exporter_taches(taches, chemin):
    """Enregistre la liste des tâches : texte lisible, ou copie complète en .json."""
    if str(chemin).lower().endswith(".json"):
        texte = json.dumps({n: {k: v for k, v in p.items() if k not in ("mdp", "cle")}
                            for n, p in taches.items()}, ensure_ascii=False, indent=2)
    else:
        lignes = [T('SequoiaGuard : liste des tâches ({v})', v=time.strftime('%d/%m/%Y %H:%M'))]
        for nom, p in taches.items():
            quand = p.get("freq", "Manuelle")
            if quand != "Manuelle":
                jour = p.get("jour", 0)
                if quand == "Chaque semaine":
                    quand += T(', le {v}', v=", ".join(T(JOURS[j]) for j in jours_semaine(p)))
                elif quand == "Chaque mois":
                    quand += T(', le {jour}', jour=jour)
                quand += f", à {p.get('heure', '')}"
            lignes += ["", T('Tâche : {nom}', nom=nom), T('  Programmation : {quand}', quand=T(quand)),
                       T('  Dossiers et fichiers à sauvegarder :')]
            lignes += [f"    {s}" for s in p["sources"]]
            lignes.append(T('  Emplacements de copie :'))
            for d in p["destinations"]:
                archive = d in zips_de(p)
                lignes.append(f"    {d}" + (f"  [{p.get('format', '7z')}]" if archive else ""))
            if p.get("exclus"):
                lignes.append(T('  Exclusions : ') + "; ".join(p["exclus"]))
            lignes.append(T('  Dernière exécution : ') + p.get("resultat", T('jamais')))
        texte = "\n".join(lignes) + "\n"
    with open(chemin, "w", encoding="utf-8") as f:
        f.write(texte)


def zstd_integre():
    """Vrai à partir de Python 3.14 ; sinon on passe par le module zstandard."""
    return "zst" in tarfile.TarFile.OPEN_METH


class ArchiveTarZst:
    """Archive .tar.zst en écriture, avec la même interface que ZipFile."""

    def __init__(self, chemin, niveau):
        self.flux = None
        if zstd_integre():
            self.tar = tarfile.open(chemin, "w:zst", level=niveau)
        else:
            import zstandard
            compresseur = zstandard.ZstdCompressor(level=niveau, write_checksum=True)
            self.flux = compresseur.stream_writer(open(chemin, "wb"))
            self.tar = tarfile.open(fileobj=self.flux, mode="w|")

    def write(self, chemin, nom, octets=None):
        try:
            if octets:
                info = self.tar.gettarinfo(chemin, arcname=nom)
                with open(chemin, "rb") as f:
                    self.tar.addfile(info, Lecture(f, octets))
            else:
                self.tar.add(chemin, arcname=nom, recursive=False)
        except OSError as e:  # archive abîmée : inutile de continuer
            raise RuntimeError(T("écriture de l'archive impossible : {e}", e=e)) from e

    def close(self):
        try:
            self.tar.close()
        finally:
            if self.flux:
                self.flux.close()


def lire_tar_zst(chemin):
    if zstd_integre():
        with tarfile.open(chemin, "r:zst") as tar:
            yield tar
    else:
        import zstandard
        with open(chemin, "rb") as f, \
                zstandard.ZstdDecompressor().stream_reader(f) as flux, \
                tarfile.open(fileobj=flux, mode="r|") as tar:
            yield tar


def extraire(origine, dossier, suivi):
    """Ajoute au dossier le contenu d'une sauvegarde."""
    if os.path.isfile(origine) and origine.lower().endswith(".7z"):
        lancer_7z(["x", os.path.abspath(origine), "-o" + dossier], mdp=MDP)
        for _, _, fichiers in os.walk(dossier):
            for _ in fichiers:
                suivi.avancer()
    elif os.path.isfile(origine) and origine.lower().endswith(".tar.zst"):
        with lire_tar_zst(origine) as tar:
            for membre in tar:
                try:
                    tar.extract(membre, dossier, filter="data")
                except Exception as e:
                    suivi.erreur(e)
                suivi.avancer()
    elif os.path.isfile(origine):
        with zipfile.ZipFile(origine) as z:
            for info in z.infolist():
                try:
                    z.extract(info, dossier)
                except Exception as e:
                    suivi.erreur(e)
                suivi.avancer()
    else:
        suivi.essayer(parcourir(origine, suivi.erreur),
                      lambda src, rel: copier(src, os.path.join(dossier, rel)))


def appliquer_suppressions(dossier, noms):
    """Retire les fichiers disparus depuis la complète, et rend le reste modifiable."""
    racine = os.path.realpath(dossier)
    for nom in noms:
        chemin = os.path.realpath(os.path.join(racine, nom))
        if contient(racine, chemin) and os.path.isfile(chemin):
            os.chmod(chemin, stat.S_IWRITE | stat.S_IREAD)
            os.remove(chemin)
            parent = os.path.dirname(chemin)
            while parent != racine and not os.listdir(parent):
                os.rmdir(parent)
                parent = os.path.dirname(parent)
    for d, _, fichiers in os.walk(racine):
        for f in fichiers:
            with contextlib.suppress(OSError):
                chemin = os.path.join(d, f)
                os.chmod(chemin, os.stat(chemin).st_mode | stat.S_IWRITE)


def extraire_tout(origine, dossier, msg, suivi):
    """Reconstitue une sauvegarde, différentielle comprise, dans un dossier."""
    index = lire_index(origine) if os.path.isfile(origine) else None
    if index and "base" in index:
        complete = os.path.join(os.path.dirname(origine), index["base"])
        if not os.path.isfile(complete):
            raise OSError(T('archive complète introuvable : ') + index["base"])
        msg(T('Différentielle : restauration de la complète, puis des changements'))
        extraire(complete, dossier, suivi)
        appliquer_suppressions(dossier, index.get("supprimes", []))
    elif os.path.isfile(origine) and " - différentielle" in os.path.basename(origine):
        raise OSError(T('fichier .index.json de la différentielle introuvable'))
    extraire(origine, dossier, suivi)


def remettre(origine, msg, suivi):
    """Replace chaque dossier à son emplacement d'origine, sans rien supprimer."""
    places = lire_chemins(origine)
    if not places:
        raise ValueError(T("cette sauvegarde ne contient pas les chemins d'origine"))
    temporaire = creer_cache() if os.path.isfile(origine) else None
    try:
        if temporaire:
            extraire_tout(origine, temporaire, msg, suivi)
            suivi.traites = 0
        for nom, chemin in places:
            depuis = os.path.join(temporaire or origine, nom)
            if os.path.isfile(depuis):
                msg(T('Remise en place : {chemin}', chemin=chemin))
                try:
                    if a_copier(depuis, chemin):
                        copier(depuis, chemin)
                        suivi.traites += 1
                except OSError as e:
                    suivi.erreur(e)
                continue
            if not os.path.isdir(depuis):
                continue
            msg(T('Remise en place : {chemin}', chemin=chemin))

            def remettre_fichier(src, rel):
                dst = os.path.join(chemin, rel)
                if rel != CHEMINS and a_copier(src, dst):
                    copier(src, dst)

            suivi.essayer(parcourir(depuis, suivi.erreur), remettre_fichier)
    finally:
        if temporaire:
            effacer(temporaire)


def restaurer(origine, cible, msg):
    """Copie une sauvegarde (dossier, ZIP, 7z ou tar.zst) dans un nouveau dossier."""
    suivi = Suivi(msg, threading.Event(), None)
    dossier = os.path.join(cible, time.strftime("Restauration_%Y-%m-%d_%H%M%S")) if cible else ""
    try:
        msg(T('Restauration : {origine} → {v}', origine=origine, v=dossier or T('emplacements d’origine')))
        if dossier:
            os.makedirs(dossier)
        if cible:
            extraire_tout(origine, dossier, msg, suivi)
        else:
            remettre(origine, msg, suivi)
    except Exception as e:
        suivi.erreur(e)
    msg(("compteur", suivi.traites))
    msg(T('Restauration terminée : {traites} fichier(s), {erreurs} erreur(s).', traites=suivi.traites, erreurs=suivi.erreurs))
    msg(None)


def parcourir(source, erreur, motifs=(), ignores=()):
    if os.path.isfile(source):  # fichier choisi : les exclusions ne s'appliquent pas
        yield source, ""
        return
    jonction = getattr(os.path, "isjunction", lambda p: False)
    for racine, dossiers, fichiers in os.walk(source, onerror=erreur):
        dossiers[:] = [d for d in dossiers if not exclu(d, motifs)
                       and not jonction(os.path.join(racine, d))
                       and not (ignores and cle_chemin(os.path.join(racine, d)) in ignores)]
        for f in fichiers:
            if exclu(f, motifs):
                continue
            src = os.path.join(racine, f)
            yield src, os.path.relpath(src, source)


class Suivi:
    """Envoie les messages principaux, le compteur et le détail d'une simulation."""

    def __init__(self, msg, stop, detail):
        self.msg, self.stop, self.detail = msg, stop, detail
        self.traites = self.erreurs = 0
        self.dernier = 0.0
        self.exclus, self.garder, self.cliches = (), 0, None
        self.ignores, self.differentielle, self.cycle = (), False, 7
        self.total = self.fait = 0
        self.vu = 0.0
        self.poids = None
        self.emis = 0
        self.chemins = {}

    def erreur(self, texte):
        self.erreurs += 1
        self.msg(T('ERREUR : ') + str(texte))

    def avancer(self):
        self.traites += 1
        if time.monotonic() - self.dernier > 0.2:
            self.dernier = time.monotonic()
            self.msg(("compteur", self.traites))

    def progresser(self, quantite):
        """Avancement exact, si les fichiers ont été mesurés au départ."""
        if not self.total:
            return
        self.fait += quantite
        if time.monotonic() - self.vu > 0.2:
            self.vu = time.monotonic()
            self.msg(("progres", max(0.0, min(self.fait / self.total, 1.0))))

    def octets(self, n):
        """Octets traités à l'intérieur du fichier en cours."""
        self.emis += n
        self.progresser(n)

    def suivre_octets(self):
        return self.octets if self.total else None

    def noter(self, texte):
        if self.detail:
            self.detail.write(texte + "\n")

    def essayer(self, taches, action):
        """Traite les fichiers, puis réessaie à la fin ceux qui ont échoué."""
        echecs = []
        for tache in taches:
            if self.stop.is_set():
                return 0
            self.emis = 0
            try:
                action(*tache)
            except OSError as e:
                echecs.append((tache, e))
            self.avancer()
            if self.poids:
                # le reste du fichier : inchangé, ou non mesurable
                self.progresser(max(0, self.poids(*tache) - self.emis))
        if not echecs:
            return 0
        self.msg(T('Nouvel essai de {v} fichier(s)', v=len(echecs)))
        self.stop.wait(2)
        restants = 0
        for tache, e in echecs:
            if not self.stop.is_set():
                try:
                    action(*tache)
                    continue
                except OSError as nouvelle:
                    e = nouvelle
            restants += 1
            self.erreur(e)
        return restants


def creer_cache():
    """Dossier de travail sur le disque du PC (et non dans /tmp, parfois en mémoire)."""
    os.makedirs(CACHE, exist_ok=True)
    dossier = tempfile.mkdtemp(dir=CACHE)
    return dossier


def nettoyer_cache():
    """Efface les restes laissés par une coupure de courant."""
    effacer(CACHE)


def empreinte(chemin, lu=None):
    h = hashlib.sha256()
    with open(chemin, "rb") as f:
        while bloc := f.read(1 << 20):
            h.update(bloc)
            if lu:
                lu(len(bloc) / 2)
    return h.digest()


def copier_archive(origine, tmp, stop, ecrit=None):
    """Copie l'archive par blocs (arrêt possible), puis la relit pour la comparer."""
    with open(origine, "rb") as src, open(tmp, "wb") as dst:
        while bloc := src.read(1 << 20):
            if stop.is_set():
                return False
            dst.write(bloc)
            if ecrit:
                ecrit(len(bloc))
        dst.flush()
        os.fsync(dst.fileno())
    if empreinte(origine, ecrit) != empreinte(tmp, ecrit):
        raise OSError(T("la copie de l'archive diffère de l'original"))
    return True


def cle_chemin(chemin):
    return os.path.normcase(os.path.abspath(chemin))


def zips_de(p):
    """Emplacements à compresser : tous, aucun, ou ceux d'une ancienne tâche."""
    if "compression" in p:
        sans = set(p.get("sans_zip", []))
        return [d for d in p["destinations"] if d not in sans] if p["compression"] else []
    return list(p.get("zip", []))


def dpapi(octets, proteger):
    """Chiffre ou déchiffre avec la session Windows de l'utilisateur."""
    import ctypes
    from ctypes import wintypes

    class Bloc(ctypes.Structure):
        _fields_ = [("n", wintypes.DWORD), ("p", ctypes.POINTER(ctypes.c_char))]

    tampon = ctypes.create_string_buffer(octets, len(octets))
    entree = Bloc(len(octets), ctypes.cast(tampon, ctypes.POINTER(ctypes.c_char)))
    sortie = Bloc()
    api = ctypes.windll.crypt32
    fonction = api.CryptProtectData if proteger else api.CryptUnprotectData
    if not fonction(ctypes.byref(entree), None, None, None, None, 1, ctypes.byref(sortie)):
        raise OSError("DPAPI")
    resultat = ctypes.string_at(sortie.p, sortie.n)
    ctypes.windll.kernel32.LocalFree(sortie.p)
    return resultat


def lire_mdp(p):
    try:
        return dpapi(bytes.fromhex(p["mdp"]), False).decode() if p.get("mdp") else ""
    except (OSError, ValueError):
        return ""


def reglages_de(p, options):
    """Réglages de la tâche et de l'application, transmis au moteur."""
    return {"progression": options.get("progression", False),
            "chemins": p.get("chemin_complet", False),
            "alerte_miroir": options.get("alerte_miroir", False),
            "seuil": options.get("seuil", 1024),
            "differentielle": p.get("differentielle", False), "cycle": p.get("cycle", 7),
            "ignores": list(p.get("ignores", [])),
            "chiffre": bool(p.get("chiffre") and p.get("format", "7z") == "7z")}


def sous_dossiers(chemin):
    try:
        with os.scandir(chemin) as entrees:
            return sorted((e.path for e in entrees if e.is_dir(follow_symlinks=False)),
                          key=str.lower)
    except OSError:
        return []


POIDS_7Z = 6  # la compression 7z est l'étape la plus longue
CHEMINS = "_SequoiaGuard_chemins.json"  # emplacements d'origine, dans un miroir


def copier_contenu(src, dst, octets=None):
    """Comme shutil.copy2, en signalant chaque bloc copié si on le demande."""
    if not octets:
        shutil.copy2(src, dst)
        return
    with open(src, "rb") as entree, open(dst, "wb") as sortie:
        while bloc := entree.read(1 << 20):
            sortie.write(bloc)
            octets(len(bloc))
    shutil.copystat(src, dst)


class Lecture:
    """Fichier dont chaque bloc lu fait avancer la progression."""

    def __init__(self, f, octets):
        self.f, self.octets = f, octets

    def read(self, taille=-1):
        bloc = self.f.read(taille)
        self.octets(len(bloc))
        return bloc


def lire_json(chemin):
    try:
        with open(chemin, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def noms_origine(sources):
    return {dossier_dans(s): os.path.abspath(s) for s in sources}


def lire_chemins(origine):
    """[(dossier dans la sauvegarde, emplacement d'origine)] ; vide si non enregistrés."""
    if os.path.isfile(origine):
        d = (lire_index(origine) or {}).get("chemins")
    else:
        d = lire_json(os.path.join(origine, CHEMINS))
        if not d:  # un seul des dossiers d'un miroir
            origine = os.path.normpath(origine)
            nom = os.path.basename(origine)
            tous = lire_json(os.path.join(os.path.dirname(origine), CHEMINS))
            d = {"": tous[nom]} if tous.get(nom) else {}
            if nom == "Fichiers":
                d.update({k[9:]: c for k, c in tous.items() if k.startswith("Fichiers/")})
    if not isinstance(d, dict):
        return []
    return [(n, c) for n, c in d.items()
            if isinstance(c, str) and os.path.isabs(c)
            and n.removeprefix("Fichiers/") not in (".", "..")
            and not set("/\\") & set(n.removeprefix("Fichiers/"))]


def lister(sources, suivi):
    """{nom dans l'archive: (fichier, taille, date)} pour tous les fichiers retenus."""
    liste = {}
    for source in sources:
        if not os.path.exists(source):
            suivi.erreur(T('source introuvable : {source}', source=source))
            continue
        for src, relatif in parcourir(source, suivi.erreur, suivi.exclus, suivi.ignores):
            if contient(CACHE, src):  # jamais notre propre cache
                continue
            nom = os.path.join(dossier_dans(source), relatif).rstrip(os.sep).replace(os.sep, "/")
            try:
                s = os.stat(src)
                liste[nom] = (src, s.st_size, s.st_mtime_ns)
            except OSError:  # l'erreur sera signalée à la copie
                liste[nom] = (src, 0, 0)
    return liste


def lire_index(archive):
    """Index d'une archive d'un cycle différentiel, ou None."""
    fichier = archive + ".index.json"
    try:
        with tempfile.TemporaryDirectory() as d:
            if index_chiffre(fichier):
                if not MDP or executer_7z(["x", os.path.abspath(fichier), "-o" + d], MDP):
                    return None
                fichier = os.path.join(d, "index.json")
            with open(fichier, encoding="utf-8") as f:
                index = json.load(f)
        return index if isinstance(index, dict) else None
    except (OSError, ValueError, RuntimeError):
        return None


def choisir_base(dests, propre, cycle):
    """(nom, fichiers, rang) de la complète commune aux emplacements, sinon None."""
    nom, fichiers, rang = None, None, 0
    for dest in dests:
        archives = archives_de(dest, propre)
        complete = next((f for f in archives if " - complète" in f), None)
        index = complete and lire_index(os.path.join(dest, complete))
        if (not index or "fichiers" not in index or nom not in (None, complete)
                or MDP and not index_chiffre(os.path.join(dest, complete + ".index.json"))):
            return None
        nom, fichiers = complete, index["fichiers"]
        for f in archives:
            autre = lire_index(os.path.join(dest, f))
            if autre and autre.get("base") == complete:
                rang = max(rang, autre.get("rang", 0))
    return None if nom is None or rang >= cycle else (nom, fichiers, rang)


def preparer_archive(sources, dests, nom, suivi, fmt):
    """Décide complète ou différentielle et liste les fichiers à compresser."""
    propre = "".join("_" if c in '<>:"/\\|?*' else c for c in nom)
    avant = suivi.erreurs
    liste = lister(sources, suivi)
    base = choisir_base(dests, propre, suivi.cycle) if suivi.differentielle else None
    contenu, supprimes, inutile = liste, [], False
    if base:
        contenu = {n: v for n, v in liste.items() if base[1].get(n) != [v[1], v[2]]}
        # en cas d'erreur de lecture, un fichier absent n'est pas un fichier supprimé
        if suivi.erreurs == avant:
            supprimes = sorted(set(base[1]) - set(liste))
        inutile = not contenu and not supprimes and base[2] == 0
    return {"propre": propre, "base": base, "contenu": contenu, "supprimes": supprimes,
            "inutile": inutile, "avant": avant,
            "taille": sum(v[1] + 1 for v in contenu.values())}


def zipper(contenu, tmp, cache, simulation, suivi, fmt="7z", niveau=None):
    """Construit l'archive tmp. Renvoie les noms des fichiers ajoutés."""
    copie = os.path.join(cache, "fichier") if cache else None
    ajoutes = []
    zf = None

    def ajouter(src, arcname):
        if zf:
            # copie vérifiée, puis ajout à l'archive
            copier(src, copie, suivi.cliches, suivi.suivre_octets())
            octets = suivi.suivre_octets()
            if isinstance(zf, ArchiveTarZst):
                zf.write(copie, arcname, octets)
            elif octets and isinstance(zf, zipfile.ZipFile):
                info = zipfile.ZipInfo.from_file(copie, arcname, strict_timestamps=False)
                info.compress_type = zipfile.ZIP_DEFLATED
                if hasattr(info, "compress_level"):
                    info.compress_level = zf.compresslevel
                else:
                    info._compresslevel = zf.compresslevel
                with open(copie, "rb") as f, zf.open(info, "w", force_zip64=True) as sortie:
                    shutil.copyfileobj(Lecture(f, octets), sortie, 1 << 20)
            else:
                zf.write(copie, arcname)
        else:
            suivi.noter(T('À compresser : ') + src)
        ajoutes.append(arcname)

    try:
        if not simulation and fmt == "7z":
            chemin_7z()  # signale tout de suite s'il manque
            zf = Archive7z(tmp, niveau_valide(fmt, niveau), cache, suivi.stop)
        elif not simulation and fmt == "tar.zst":
            zf = ArchiveTarZst(tmp, niveau_valide(fmt, niveau))
        elif not simulation:
            zf = zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED,
                                 strict_timestamps=False,
                                 compresslevel=niveau_valide(fmt, niveau))
        passes = 1 if fmt == "7z" else 2  # copie, puis compression
        suivi.poids = lambda src, nom: passes * contenu[nom][1] + 1
        suivi.essayer(((v[0], n) for n, v in contenu.items()), ajouter)
        if isinstance(zf, Archive7z):
            taille = sum(v[1] + 1 for v in contenu.values())
            vu = 0

            def pourcent(p):
                nonlocal vu
                suivi.progresser(POIDS_7Z * taille * (p - vu) / 100)
                vu = p

            zf.pourcent = pourcent
            zf.signal = suivi.msg
            try:
                zf.close()
            finally:
                suivi.msg(("7z", None, 0))
            zf = None
            pourcent(100)
    finally:
        suivi.poids = None
        if zf:
            zf.close()
    return ajoutes


def compresser(plan, dests, simulation, suivi, fmt="7z", niveau=None):
    """Compresse une fois en cache, copie vers chaque destination, efface le cache."""
    propre, base, contenu = plan["propre"], plan["base"], plan["contenu"]
    genre = "différentielle" if base else "complète"
    if plan["inutile"]:
        suivi.msg(T('Aucun changement depuis la dernière complète : pas de nouvelle archive.'))
        return
    if base:
        suivi.msg(T('Différentielle {v}/{cycle} depuis : {v2}', v=base[2] + 1, cycle=suivi.cycle, v2=base[0]))
    horodatage = nom_archive(propre, dests, fmt, genre)
    if simulation:
        nombre = len(zipper(contenu, None, None, True, suivi))
        suivi.msg(T('Terminé : {nombre} fichier(s) à compresser ({genre})', nombre=nombre, genre=genre))
        return
    cache = creer_cache()
    try:
        # le 7z a besoin des fichiers et de l'archive dans le cache
        direct = (shutil.disk_usage(CACHE).free
                  <= plan["taille"] * (2.05 if fmt == "7z" else 1.02) + 200_000_000)
        if direct and fmt == "7z":
            raise RuntimeError(T('place insuffisante sur le disque pour le 7z : choisissez tar.zst ou ZIP'))
        if direct:
            suivi.msg(T('Place insuffisante pour le cache : compression directe.'))
        archive = None  # (chemin en cache, nom final, fichiers ajoutés)
        for dest in dests:
            if suivi.stop.is_set():
                return
            tmp = os.path.join(dest, horodatage + f".{fmt}.partiel")
            try:
                if direct or not archive:
                    cible = tmp if direct else os.path.join(cache, "archive." + fmt)
                    if not direct:
                        suivi.msg(T('Compression dans le cache (niveau {v})', v=niveau_valide(fmt, niveau)))
                    ajoutes = zipper(contenu, cible, cache, False, suivi, fmt, niveau)
                    if suivi.stop.is_set():
                        return
                    fin = (" - INCOMPLET." if suivi.erreurs > plan["avant"] else ".") + fmt
                    archive = (cible, horodatage + fin, ajoutes)
                    suivi.msg(T('Terminé : {v} fichier(s) compressé(s)', v=len(ajoutes)))
                if not direct:
                    suivi.msg(T("Déplacement de l'archive compressée vers le dossier final : {dest}", dest=dest))
                    total = max(os.path.getsize(archive[0]), 1)
                    part = plan["taille"] / total
                    if not copier_archive(archive[0], tmp, suivi.stop,
                                          lambda n: suivi.progresser(n * part)):
                        return
                final = os.path.join(dest, archive[1])
                os.replace(tmp, final)
                suivi.msg(T('Archive créée : ') + final)
                if suivi.differentielle or suivi.chemins:
                    index = ({"base": base[0], "rang": base[2] + 1, "supprimes": plan["supprimes"]}
                             if base else
                             {"fichiers": {n: list(contenu[n][1:]) for n in archive[2]}}
                             if suivi.differentielle else {})
                    if suivi.chemins:
                        index["chemins"] = suivi.chemins
                    ecrire_index(final + ".index.json", index)
                if n := purger(dest, propre, suivi.garder):
                    suivi.msg(T('{n} ancienne(s) archive(s) supprimée(s)', n=n))
            except Exception as e:
                suivi.erreur(T('Archive impossible vers {dest} : {e}', dest=dest, e=e))
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
    finally:
        effacer(cache)


def copier_dossier(source, dest, simulation, suivi):
    copies = inchanges = 0

    def traiter(src, relatif):
        nonlocal copies, inchanges
        dst = os.path.normpath(os.path.join(dest, dossier_dans(source), relatif))
        if not a_copier(src, dst):
            inchanges += 1
            return
        if simulation:
            suivi.noter(T('À copier : ') + dst)
        else:
            copier(src, dst, suivi.cliches, suivi.suivre_octets())
        copies += 1

    def poids(src, relatif):
        try:
            return os.path.getsize(src) + 1
        except OSError:
            return 0

    suivi.poids = poids
    suivi.essayer(parcourir(source, suivi.erreur, suivi.exclus, suivi.ignores), traiter)
    suivi.poids = None
    if not suivi.stop.is_set():
        suivi.msg(T('Terminé : {copies} ', copies=copies) + (T('à copier') if simulation else T('copié(s)'))
                  + T(', {inchanges} inchangé(s)', inchanges=inchanges))


def verifier_miroir(sources, dest, seuil, msg):
    """Prévient si le miroir d'un emplacement dépasse le seuil (en Mo)."""
    taille = 0
    for nom in {dossier_dans(s).split("/")[0] for s in sources}:
        for racine, _, fichiers in os.walk(os.path.join(dest, nom)):
            for f in fichiers:
                with contextlib.suppress(OSError):
                    taille += os.lstat(os.path.join(racine, f)).st_size
    mo = taille / 1048576
    msg(T('Taille du miroir dans {dest} : {mo:.0f} Mo', dest=dest, mo=mo))
    if mo > seuil:
        msg(("alerte", T('Le miroir dans {dest} atteint {mo:.0f} Mo (seuil : {seuil} Mo)', dest=dest, mo=mo, seuil=seuil)))


def sauvegarder(sources, destinations, simulation, stop, msg, zips, nom, exclus=(), garder=0, vss=False, fmt="7z", niveau=None, reglages=None):
    global MDP
    r = reglages or {}
    MDP = r.get("mdp", "") if r.get("chiffre") else ""
    if r.get("chiffre") and not MDP:  # jamais d'archive en clair par défaut
        msg(T("ERREUR : mot de passe introuvable. Ouvrez la tâche et redéfinissez-le."))
        msg(("fin", 1, False))
        msg(None)
        return
    suivi = Suivi(msg, stop, None)
    suivi.exclus, suivi.garder = exclus, garder
    suivi.ignores = {cle_chemin(c) for c in r.get("ignores", ())}
    suivi.differentielle, suivi.cycle = r.get("differentielle", False), r.get("cycle", 7)
    suivi.chemins = noms_origine(sources) if r.get("chemins") else {}
    try:
        if vss and not simulation:
            if est_admin():
                suivi.cliches = Cliches(msg)
            else:
                msg(T('Shadow Copy ignoré : lancez SequoiaGuard en administrateur.'))
        msg((T('Simulation') if simulation else T('Début')) + T(' : tâche « {nom} »', nom=nom))
        if simulation:
            suivi.detail = open(SIMULATION, "w", encoding="utf-8", errors="replace")
        zippees, miroirs = [], []
        for dest in destinations:
            if not os.path.isdir(dest):
                suivi.erreur(T('destination absente (disque débranché ?) : {dest}', dest=dest))
            else:
                (zippees if dest in zips else miroirs).append(dest)
        plan = None
        if zippees:
            try:
                plan = preparer_archive(sources, zippees, nom, suivi, fmt)
            except Exception as e:
                suivi.erreur(T('Archive impossible : {e}', e=e))
        if r.get("progression") and not simulation:
            msg(T('Mesure des fichiers…'))
            muet = Suivi(lambda m: None, stop, None)
            muet.exclus, muet.ignores = suivi.exclus, suivi.ignores
            mesure = lister(sources, muet).values() if miroirs else ()
            suivi.total = len(miroirs) * sum(v[1] + 1 for v in mesure)
            if plan and not plan["inutile"]:
                # compression (deux passes en 7z), puis une copie par emplacement
                # préparation, compression, puis copie et relecture de chaque emplacement
                passes = 1 + (POIDS_7Z if fmt == "7z" else 1) + 2 * len(zippees)
                suivi.total += passes * plan["taille"]
            msg(T('Volume à traiter : {v:.1f} Mo', v=suivi.total / 1048576))
            msg(("progres", 0.0))
        for dest in miroirs:
            for source in sources:
                if stop.is_set():
                    break
                if not os.path.exists(source):
                    suivi.erreur(T('source introuvable : {source}', source=source))
                    continue
                msg(f"{nom_cible(source)} → {dest}")
                copier_dossier(source, dest, simulation, suivi)
            if suivi.chemins and not simulation and not stop.is_set():
                liste = os.path.join(dest, CHEMINS)
                try:
                    tous = {**lire_json(liste), **suivi.chemins}
                    with open(liste, "w", encoding="utf-8") as f:
                        json.dump(tous, f, ensure_ascii=False)
                except OSError as e:
                    suivi.erreur(T("chemins d'origine non enregistrés : {e}", e=e))
            if r.get("alerte_miroir") and not simulation and not stop.is_set():
                verifier_miroir(sources, dest, r.get("seuil", 1024), msg)
        if plan and not stop.is_set():
            msg(f"{fmt.upper()} → " + " ; ".join(zippees))
            try:
                compresser(plan, zippees, simulation, suivi, fmt, niveau)
            except Exception as e:
                suivi.erreur(T('Archive impossible : {e}', e=e))
        if suivi.total and not stop.is_set() and not suivi.erreurs:
            msg(("progres", 1.0))
    except Exception as e:
        suivi.erreur(e)
    finally:
        if suivi.cliches:
            suivi.cliches.fermer()
        if suivi.detail:
            suivi.detail.close()
            msg(T('Détail de la simulation : {SIMULATION}', SIMULATION=SIMULATION))
        etat = T('Arrêté') if stop.is_set() else T('Fin')
        msg(("compteur", suivi.traites))
        msg(T('{etat} : {erreurs} erreur(s).', etat=etat, erreurs=suivi.erreurs))
        msg(("fin", suivi.erreurs, stop.is_set()))
        msg(None)


def commande_demarrage():
    if getattr(sys, "frozen", False):
        return [sys.executable, "--reduit"]
    python = sys.executable.replace("python.exe", "pythonw.exe")
    return [python, str(ICI), "--reduit"]


def relancer_admin(arguments):
    """Relance le programme avec la demande d'autorisation Windows (UAC)."""
    import ctypes
    programme, *reste = commande_demarrage()
    reste = [a for a in reste if a != "--reduit"] + arguments
    return ctypes.windll.shell32.ShellExecuteW(
        None, "runas", programme, subprocess.list2cmdline(reste), None, 1) > 32


def deja_ouvert():
    """Affiche l'instance déjà lancée, s'il y en a une."""
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=2) as s:
            s.sendall(b"SG?")
            return s.recv(3) == b"SG!"
    except OSError:
        return False


def tache_elevee(actif):
    """Démarrage en administrateur, sans question, par le Planificateur de tâches."""
    if not actif:
        powershell("Get-ScheduledTask | Where-Object TaskName -eq 'SequoiaGuard' | "
                   "Unregister-ScheduledTask -Confirm:$false")
        return
    q = lambda t: "'" + t.replace("'", "''") + "'"
    programme, *arguments = commande_demarrage()
    powershell(
        "$u = [Security.Principal.WindowsIdentity]::GetCurrent().Name; "
        f"$a = New-ScheduledTaskAction -Execute {q(programme)} "
        f"-Argument {q(subprocess.list2cmdline(arguments))}; "
        "$t = New-ScheduledTaskTrigger -AtLogOn -User $u; "
        "$p = New-ScheduledTaskPrincipal -UserId $u -LogonType Interactive -RunLevel Highest; "
        "$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) "
        "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries; "
        "Register-ScheduledTask -TaskName 'SequoiaGuard' -Action $a -Trigger $t "
        "-Principal $p -Settings $s -Force | Out-Null")


def demarrage_auto(actif, eleve=False):
    if os.name == "nt":
        import winreg
        if est_admin():
            tache_elevee(eleve)
        actif = actif and not eleve
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run",
                            0, winreg.KEY_SET_VALUE) as cle:
            if actif:
                winreg.SetValueEx(cle, "SequoiaGuard", 0, winreg.REG_SZ,
                                  subprocess.list2cmdline(commande_demarrage()))
            else:
                try:
                    winreg.DeleteValue(cle, "SequoiaGuard")
                except FileNotFoundError:
                    pass
        return
    fichier = Path.home() / ".config/autostart/sequoiaguard.desktop"
    if actif:
        fichier.parent.mkdir(parents=True, exist_ok=True)
        ligne = " ".join(f'"{x}"' for x in commande_demarrage())
        fichier.write_text("[Desktop Entry]\nType=Application\nName=SequoiaGuard\n"
                           f"Exec={ligne}\n", encoding="utf-8")
    elif fichier.exists():
        fichier.unlink()


def instance_unique(ordres):
    """Retourne False si SequoiaGuard tourne déjà (et demande à l'afficher)."""
    serveur = socket.socket()
    try:
        serveur.bind(("127.0.0.1", PORT))
    except OSError:
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=2) as s:
                s.sendall(b"SG?")
                return s.recv(3) != b"SG!"
        except OSError:
            return True
    serveur.listen()

    def ecouter():
        while True:
            client, _ = serveur.accept()
            with client:
                try:
                    client.settimeout(2)
                    if client.recv(3) == b"SG?":
                        client.sendall(b"SG!")
                        ordres.put("ouvrir")
                except OSError:
                    pass

    threading.Thread(target=ecouter, daemon=True).start()
    return True


class ChoixTraduit(tk.StringVar):
    """Affiche une fréquence ou un jour traduit ; le programme garde la valeur française."""

    def set(self, valeur):
        super().set(T(valeur) if valeur in FREQUENCES + JOURS else valeur)

    def get(self):
        affiche = super().get()
        return next((v for v in FREQUENCES + JOURS if T(v) == affiche), affiche)


class Application(tk.Tk):
    def __init__(self, ordres, reduit=False):
        super().__init__()
        self.ordres = ordres
        self.icone = None
        self.tache = None
        self.vu = self.reprise = None
        try:
            self.options = json.loads(OPTIONS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.options = {}
        premier = "demarrage" not in self.options
        for cle in ("demarrage", "reduire", "manquees", "progression", "alerte_miroir", "maj"):
            self.options.setdefault(cle, True)
        for cle in ("admin", "vss"):
            self.options.setdefault(cle, False)  # décochés par défaut
        self.alerte = False
        self.title("SequoiaGuard")
        try:
            self.iconbitmap(default=str(Path(__file__).with_name("sequoiaguard.ico")))
        except tk.TclError:
            try:
                self.logo = tk.PhotoImage(file=str(ICI.with_name("sequoiaguard.png")))
                self.iconphoto(True, self.logo)
            except tk.TclError:
                pass
        self.geometry("920x740")
        self.minsize(760, 640)
        deplace = self.options.get("chemin") not in (None, str(BASE))
        if deplace:  # le démarrage automatique dépend de chaque PC
            self.options.update(demarrage=False, tache=False)
        self.options["chemin"] = str(BASE)
        try:
            CONFIG.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            messagebox.showerror(T('Configuration'), T('Dossier « config » impossible à créer : {e}', e=e))
        try:
            ouvrir_liste_courante()
        except OSError as e:
            messagebox.showwarning("Listes de tâches", T('Dossier des listes inutilisable : {e}', e=e))
        self.profils = charger()
        self.courant = next(iter(self.profils))
        self.messages = queue.Queue()
        self.stop = threading.Event()
        self.en_cours = False
        self.boutons = []
        self.listes = {}
        self.page, self.initial, self.phase_7z = "profils", None, False
        self.pages = {}

        menu = tk.Frame(self, bg="#1f2937", width=180)
        menu.pack(side="left", fill="y")
        menu.pack_propagate(False)
        tk.Label(menu, text="SequoiaGuard", bg="#1f2937", fg="#8FD694",
                 font=("Segoe UI", 15, "bold")).pack(pady=16)
        def entree(texte, action, cote="top"):
            tk.Button(menu, text=texte, command=action, anchor="w", bd=0, padx=16,
                      pady=10, bg="#1f2937", fg="white", activebackground="#374151",
                      activeforeground="white", justify="left", wraplength=150).pack(
                          fill="x", side=cote)

        entree(T('Mes tâches'), lambda: self.montrer("profils"))
        entree(T('Nouvelle tâche'), self.nouveau)
        entree(T('Ouvrir une liste de tâches'), self.ouvrir_liste)
        entree(T('Enregistrer la liste des tâches'), self.exporter)
        self.coches_taches, self.serie, self.bilan = set(), [], None
        self.bouton_serie = tk.Button(menu, text=T('Exécuter les tâches sélectionnées'),
                                      command=self.executer_selection, state="disabled", bd=0,
                                      padx=16, pady=10, bg="#2f6f43", fg="white", wraplength=150,
                                      activebackground="#374151", activeforeground="white")
        self.bouton_serie.pack(fill="x", pady=4)
        self.bouton_aucune = tk.Button(menu, text=T('Tout désélectionner'),
                                       command=self.deselectionner, state="disabled", bd=0,
                                       padx=16, pady=6, bg="#2f6f43", fg="white", wraplength=150,
                                       activebackground="#374151", activeforeground="white")
        self.bouton_aucune.pack(fill="x", pady=4)
        self.reduite = False
        self.bind("<Unmap>", self.noter_reduction, add="+")
        self.bind("<Map>", self.noter_retour, add="+")
        tk.Frame(menu, height=1, bg="#6b7280").pack(fill="x", padx=12, pady=8)
        entree(T('Paramètres'), lambda: self.montrer("options"))
        entree(T('À propos'), self.a_propos, "bottom")
        # affiché seulement quand une nouvelle version existe
        self.bouton_maj = tk.Button(menu, command=self.ouvrir_maj, bd=0, padx=16, pady=10,
                                    bg="#2f6f43", fg="white", wraplength=150)

        zone = ttk.Frame(self, padding=10)
        zone.pack(side="left", fill="both", expand=True)

        bas = ttk.Frame(zone)
        bas.pack(side="bottom", fill="x", pady=(8, 0))
        self.arret = ttk.Button(bas, text=T('Arrêter'), command=self.arreter,
                                state="disabled")
        self.arret.pack(side="left")
        self.compteur = ttk.Label(bas, width=24, anchor="e")
        self.compteur.pack(side="right")
        self.barre = ttk.Progressbar(bas, mode="indeterminate")
        self.barre.pack(side="left", fill="x", expand=True, padx=8)

        # Console en bas de fenêtre, toujours visible
        console = ttk.LabelFrame(zone, text=T('Journal'), padding=4)
        console.pack(side="bottom", fill="x", pady=(8, 0))
        self.journal = tk.Text(console, height=6, state="disabled", wrap="word")
        defil_journal = ttk.Scrollbar(console, command=self.journal.yview)
        self.journal.configure(yscrollcommand=defil_journal.set)
        defil_journal.pack(side="right", fill="y")
        self.journal.pack(side="left", fill="both", expand=True)

        for nom in ("profils", "edition", "options"):
            self.pages[nom] = ttk.Frame(zone)

        # Page des profils (liste défilante)
        page = self.pages["profils"]
        ttk.Label(page, text=T('Mes tâches'), font=("Segoe UI", 16)).pack(anchor="w")
        toile = tk.Canvas(page, highlightthickness=0)
        defil = ttk.Scrollbar(page, command=toile.yview)
        toile.configure(yscrollcommand=defil.set)
        defil.pack(side="right", fill="y")
        toile.pack(side="left", fill="both", expand=True)
        self.cartes = ttk.Frame(toile)
        fenetre = toile.create_window(0, 0, window=self.cartes, anchor="nw")
        self.cartes.bind("<Configure>",
                         lambda ev: toile.configure(scrollregion=toile.bbox("all")))
        toile.bind("<Configure>",
                   lambda ev: toile.itemconfigure(fenetre, width=ev.width))

        def molette(ev):
            # Molette sur la liste des tâches, seulement si elle dépasse la fenêtre
            if str(ev.widget).startswith(str(toile)) and toile.yview() != (0.0, 1.0):
                toile.yview_scroll(-1 if ev.delta > 0 else 1, "units")

        toile.configure(yscrollincrement=40)
        self.bind_all("<MouseWheel>", molette, add="+")

        # Page de modification d'un profil
        page = self.pages["edition"]
        self.titre = ttk.Label(page, font=("Segoe UI", 16))
        self.titre.pack(anchor="w")
        actions = ttk.Frame(page)
        actions.pack(side="bottom", fill="x")
        self.onglets = ttk.Notebook(page)
        self.onglets.pack(fill="both", expand=True, pady=4)
        dossiers = ttk.Frame(self.onglets, padding=4)
        cadre = ttk.Frame(self.onglets, padding=8)
        self.onglets.add(dossiers, text=T('Dossiers'))
        self.onglets.add(cadre, text=T('Réglages'))
        self.freq, self.jour = ChoixTraduit(), ChoixTraduit()
        self.heure, self.garder, self.exclus = (tk.StringVar() for _ in range(3))
        l1, l2, l3 = ttk.Frame(cadre), ttk.Frame(cadre), ttk.Frame(cadre)
        for ligne in (l1, l2, l3):
            ligne.pack(fill="x", pady=2)
        choix = ttk.Combobox(l1, textvariable=self.freq, values=[T(f) for f in FREQUENCES],
                             state="readonly", width=16)
        choix.pack(side="left")
        choix.bind("<<ComboboxSelected>>", lambda ev: self.choisir_frequence())
        ttk.Label(l1, text=T('  Jour ')).pack(side="left")
        self.choix_jour = ttk.Combobox(l1, textvariable=self.jour, width=10)
        self.semaine = ttk.Frame(l1.master)
        self.jours_coches = [tk.BooleanVar() for _ in JOURS]
        for j, v in zip(JOURS, self.jours_coches):
            ttk.Checkbutton(self.semaine, text=T(j)[:3].capitalize(), variable=v).pack(side="left", padx=(0, 8))
        self.ligne_frequence = l1
        self.choix_jour.pack(side="left")
        ttk.Label(l1, text="  ").pack(side="left")
        self.bouton_heures = ttk.Button(l1, text=T('Heures ▼'), command=self.choisir_heures)
        self.bouton_heures.pack(side="left")
        self.boutons.append(self.bouton_heures)
        ttk.Label(l1, textvariable=self.heure).pack(side="left", padx=6)
        ttk.Label(l2, text=T('Exclusions (ex. *.tmp; cache) ')).pack(side="left")
        ttk.Entry(l2, textvariable=self.exclus).pack(side="left", fill="x", expand=True)
        self.chemin_complet, self.compression, self.differentielle = (
            tk.BooleanVar() for _ in range(3))
        ttk.Checkbutton(l3, text=T('Enregistrer le chemin complet (restauration à la même place)'),
                        variable=self.chemin_complet).pack(side="left")

        ttk.Separator(cadre).pack(fill="x", pady=(8, 4))
        ttk.Label(cadre, text=T('Compression'), font=("Segoe UI", 11, "bold")).pack(anchor="w")
        ttk.Checkbutton(cadre, text=T('Activer la compression'), variable=self.compression,
                        command=self.activer_compression).pack(anchor="w")
        bloc = ttk.Frame(cadre, padding=(24, 0, 0, 0))
        bloc.pack(fill="x")
        self.format, self.niveau, self.cycle = tk.StringVar(), tk.StringVar(), tk.StringVar()
        lignes = [ttk.Frame(bloc) for _ in range(5)]
        for rang, texte in enumerate((T('Format'), T('Niveau de compression'),
                                      T('Archives à garder (0 = toutes)'), T('Type de sauvegarde'),
                                      T('Nouvelle complète après'))):
            ttk.Label(bloc, text=texte).grid(row=rang, column=0, sticky="w", pady=2)
            lignes[rang] = ttk.Frame(bloc)
            lignes[rang].grid(row=rang, column=1, sticky="w", padx=8)
        choix_format = ttk.Combobox(lignes[0], textvariable=self.format,
                                    values=("7z", "tar.zst", "zip"), state="readonly", width=8)
        choix_format.pack(side="left")
        self.chiffre = tk.BooleanVar()
        self.case_chiffre = ttk.Checkbutton(lignes[0], text=T('Protéger par mot de passe (7z)'),
                                            variable=self.chiffre)
        self.case_chiffre.pack(side="left", padx=(12, 6))
        self.changer = ttk.Button(lignes[0], text=T('Changer le mot de passe…'), command=self.definir_mdp)
        self.changer.pack(side="left")
        self.choix_niveau = ttk.Spinbox(lignes[1], textvariable=self.niveau, width=4)
        self.choix_niveau.pack(side="left")
        self.texte_niveau = ttk.Label(lignes[1])
        self.texte_niveau.pack(side="left", padx=6)
        self.format.trace_add("write", lambda *_: self.choisir_format())
        garder = ttk.Spinbox(lignes[2], from_=0, to=999, textvariable=self.garder, width=5)
        garder.pack(side="left")
        types = [ttk.Radiobutton(lignes[3], text=texte, variable=self.differentielle,
                                 value=valeur, command=self.activer_compression)
                 for texte, valeur in ((T('Complète'), False), (T('Différentielle'), True))]
        for b in types:
            b.pack(side="left", padx=(0, 12))
        self.choix_cycle = ttk.Spinbox(lignes[4], from_=1, to=99, textvariable=self.cycle, width=4)
        self.choix_cycle.pack(side="left")
        ttk.Label(lignes[4], text=T('différentielles')).pack(side="left", padx=6)
        self.champs_compression = [(choix_format, "readonly"), (self.choix_niveau, "normal"),
                                   (garder, "normal")] + [(b, "normal") for b in types]
        ttk.Separator(cadre).pack(fill="x", pady=(10, 6))
        ttk.Style(self).configure("Modifie.TButton", foreground="#c64600", font=("Segoe UI", 9, "bold"))
        self.enregistre = ttk.Button(cadre, text=T('Enregistrer les réglages'),
                                     command=self.valider, state="disabled")
        self.enregistre.pack(anchor="w")
        for cle, titre in (("sources", T('Dossiers et fichiers à sauvegarder')),
                           ("destinations", T('Emplacements de copie'))):
            cadre = ttk.LabelFrame(dossiers, text=titre, padding=6)
            cadre.pack(fill="both", expand=True, pady=4)
            liste = tk.Listbox(cadre, height=2, selectmode="extended")
            liste.pack(side="left", fill="both", expand=True)
            self.listes[cle] = liste
            cote = ttk.Frame(cadre)
            cote.pack(side="right", fill="y", padx=(6, 0))
            if cle == "sources":
                ajout = ttk.Menubutton(cote, text=T('Ajouter…'))
                menu_ajout = tk.Menu(ajout, tearoff=False)
                menu_ajout.add_command(label=T('Dossier…'), command=lambda: self.ajouter("sources"))
                menu_ajout.add_command(label=T('Fichiers…'), command=self.ajouter_fichiers)
                ajout["menu"] = menu_ajout
                ajout.pack(side="top", fill="x", pady=2)
                self.boutons.append(ajout)
            else:
                self.bouton(cote, T('Ajouter…'), lambda c=cle: self.ajouter(c), "top")
            self.bouton(cote, T('Retirer'), lambda c=cle: self.retirer(c), "top")
            if cle == "sources":
                self.bouton(cote, T('Sous-dossiers…'), self.choisir_sous_dossiers, "top")
            else:
                self.bouton(cote, T('Compresser oui/non'), self.basculer_compression, "top")
        self.bouton(actions, T('Simuler'), lambda: self.valider() and self.lancer(True))
        self.bouton(actions, T('Exécuter'), lambda: self.valider() and self.lancer(False))

        # Page des options
        page = self.pages["options"]
        ttk.Label(page, text=T('Paramètres'), font=("Segoe UI", 16)).pack(anchor="w")
        self.coches = {}
        choix_options = [
                ("demarrage", T('Lancement au démarrage, réduit')),
                ("reduire", T('Réduire dans la zone de notification à la fermeture')),
                ("manquees", T('Exécuter les tâches manquées (10 minutes après le démarrage)')),
                ("progression", T('Progression exacte (toutes les sauvegardes, mesure les fichiers avant)')),
                ("alerte_miroir", T('Notifier si un miroir dépasse le seuil (toutes les sauvegardes)')),
                ("maj", T('Rechercher les mises à jour au lancement'))]
        if os.name == "nt":
            choix_options.append(("admin", T('Lancer en administrateur')))
            choix_options.append(("vss", T('Fichiers ouverts : utiliser Shadow Copy (administrateur requis)')))
        for cle, texte in choix_options:
            self.coches[cle] = tk.BooleanVar(value=self.options.get(cle, False))
            ttk.Checkbutton(page, text=texte, variable=self.coches[cle],
                            command=self.changer_options).pack(anchor="w", pady=4)
        rangee = ttk.Frame(page)
        rangee.pack(anchor="w", pady=4)
        ttk.Label(rangee, text=T("Langue") + " ").pack(side="left")
        self.noms_langues = {nom: code for code, nom in langues().items()}
        self.langue = tk.StringVar(value=next(
            (nom for nom, code in self.noms_langues.items() if code == LANGUE), ""))
        liste = ttk.Combobox(rangee, textvariable=self.langue, values=list(self.noms_langues),
                             state="readonly", width=20)
        liste.pack(side="left")
        liste.bind("<<ComboboxSelected>>", lambda ev: self.changer_langue())
        rangee = ttk.Frame(page)
        rangee.pack(anchor="w", padx=24)
        ttk.Label(rangee, text=T('Seuil à ne pas dépasser (Mo) ')).pack(side="left")
        self.seuil = tk.StringVar(value=str(self.options.get("seuil", 1024)))
        champ = ttk.Spinbox(rangee, from_=1, to=100_000_000, increment=128,
                            textvariable=self.seuil, width=10, command=self.changer_options)
        champ.pack(side="left")
        champ.bind("<KeyRelease>", lambda ev: self.changer_options())
        rangee = ttk.Frame(page)
        rangee.pack(anchor="w", padx=24, pady=4)
        ttk.Label(rangee, text=T('Valeur minimale du seuil (Mo) ')).pack(side="left")
        self.seuil_min = tk.StringVar(value=str(self.options.get("seuil_min", 1)))
        champ_min = ttk.Spinbox(rangee, from_=1, to=100_000_000, increment=128,
                                textvariable=self.seuil_min, width=10,
                                command=self.changer_options)
        champ_min.pack(side="left")
        champ_min.bind("<KeyRelease>", lambda ev: self.changer_options())
        self.champs_seuil = (champ, champ_min)
        for c in self.champs_seuil:  # affiche la valeur retenue en quittant le champ
            for evenement in ("<Return>", "<FocusOut>"):
                c.bind(evenement, lambda ev: self.afficher_seuils())
        ttk.Button(page, text=T('Rechercher une mise à jour maintenant'),
                   command=lambda: self.verifier_maj(True)).pack(anchor="w", pady=(8, 0))
        ttk.Button(page, text=T('Désinstaller SequoiaGuard'),
                   command=self.desinstaller).pack(anchor="w", pady=(8, 0))
        ttk.Label(page, text=T('Les sauvegardes programmées ne se lancent que si SequoiaGuard est ouvert ou réduit.'), wraplength=520).pack(anchor="w", pady=8)

        self.protocol("WM_DELETE_WINDOW", self.croix)
        self.creer_icone()
        self.journal.tag_configure("erreur", foreground="#c01c28")
        self.bind("<FocusIn>", lambda e: self.alerte and self.alerter(False))
        if deplace:
            self.ecrire(T('Application déplacée : recochez « Lancement au démarrage » si besoin.'))
        self.afficher()
        self.montrer("profils")
        self.surveiller()
        if reduit:
            self.reduire()
        # crée la tâche de démarrage élevée dès qu'on a les droits
        o = self.options
        if (est_admin() and o.get("demarrage") and not o.get("tache")
                and (o.get("admin") or o.get("vss"))):
            try:
                demarrage_auto(True, True)
                o["tache"] = True
                OPTIONS.write_text(json.dumps(o), encoding="utf-8")
            except (OSError, subprocess.SubprocessError) as e:
                self.ecrire(T('Démarrage en administrateur impossible : {e}', e=e))
        if premier and not o.get("tache"):  # premier lancement : démarrage coché
            try:
                demarrage_auto(True, False)
                OPTIONS.write_text(json.dumps(o), encoding="utf-8")
            except OSError as e:
                self.ecrire(T('Lancement au démarrage impossible : {e}', e=e))
        self.after(200, self.ecouter)
        self.after(2000, self.planifier)
        self.rattrapage(datetime.now())
        if self.options["maj"]:  # laisse le réseau et l'icône se mettre en place
            self.after(15000, self.verifier_maj)

    def desinstaller(self):
        programme = BASE / "unins000.exe"  # créé par l'installateur
        if not (getattr(sys, "frozen", False) and programme.is_file()):
            self.dialogue_simple("SequoiaGuard", T('Cette copie n\'a pas été installée avec l\'installateur : fermez-la puis supprimez son dossier.'), ("OK",))
            return
        if self.en_cours:
            self.dialogue_simple("SequoiaGuard", T("Attendez la fin de l'opération en cours."), ("OK",))
            return
        if not self.quitter_reglages():
            return
        oui = T('Désinstaller')
        if self.dialogue_simple(
                "SequoiaGuard", T('Désinstaller SequoiaGuard ? Vos sauvegardes et vos listes de tâches sont conservées.'),
                (oui, T('Annuler'))) != oui:
            return
        q = lambda chemin: "'" + str(chemin).replace("'", "''") + "'"
        # attend la fermeture ; si l'autorisation Windows est refusée, l'application est relancée
        script = (f"Wait-Process -Id {os.getpid()} -ErrorAction SilentlyContinue; "
                  f"try {{ Start-Process -FilePath {q(programme)} -ArgumentList '/SILENT' -Verb RunAs -ErrorAction Stop }} "
                  f"catch {{ Start-Process -FilePath {q(sys.executable)} }}")
        try:
            subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
                             creationflags=subprocess.CREATE_NO_WINDOW, cwd=os.environ.get("TEMP") or None)
        except OSError as e:
            self.dialogue_simple("SequoiaGuard", str(e), ("OK",))
            return
        self.fermer()

    def verifier_maj(self, manuel=False):
        resultat = queue.Queue()

        def chercher():
            try:
                resultat.put((chercher_version(), None))
            except Exception as e:  # réseau absent, aucune Release…
                resultat.put((None, e))

        def attendre():
            if resultat.empty():
                self.after(200, attendre)
                return
            version, erreur = resultat.get()
            if erreur:
                if manuel:
                    messagebox.showwarning("SequoiaGuard", T('Recherche de mise à jour impossible : {e}', e=erreur))
            elif version_nombres(version) > version_nombres(VERSION):
                texte = T('Nouvelle version disponible : {v}', v=version)
                self.bouton_maj["text"] = texte
                self.bouton_maj.pack(fill="x", side="bottom")
                self.notifier(texte)
                if manuel and messagebox.askyesno("SequoiaGuard", texte + "\n" + T('Ouvrir la page de téléchargement ?')):
                    self.ouvrir_maj()
            elif manuel:
                messagebox.showinfo("SequoiaGuard", T('SequoiaGuard est à jour.'))

        threading.Thread(target=chercher, daemon=True).start()
        attendre()

    def ouvrir_maj(self):
        if os.name == "nt":  # par l'Explorateur : le navigateur n'hérite pas des droits administrateur
            subprocess.Popen(["explorer.exe", PAGE_MAJ])
        else:
            subprocess.Popen(["xdg-open", PAGE_MAJ])

    def creer_icone(self):
        if not pystray:
            return
        try:
            self.repos = Image.open(ICI.with_name("sequoiaguard.png")).convert("RGBA")
            self.rouge = Image.open(ICI.with_name("sequoiaguard_rouge.png")).convert("RGBA")
            self.images, self.image = [], 0
            for i in range(8):
                calque = Image.new("RGBA", (256, 256))
                dessin = ImageDraw.Draw(calque)
                dessin.ellipse((112, 112, 252, 252), fill=(31, 41, 55, 255))
                for k in (0, 180):
                    dessin.arc((134, 134, 230, 230), i * 22.5 + k, i * 22.5 + k + 120,
                               fill="white", width=22)
                self.images.append(Image.alpha_composite(
                    self.repos.resize((256, 256)), calque))
            self.icone = pystray.Icon(
                "sequoiaguard", self.repos,
                "SequoiaGuard", pystray.Menu(
                    pystray.MenuItem(T('Ouvrir'), lambda: self.ordres.put("ouvrir"),
                                     default=True),
                    pystray.MenuItem(T('Quitter'), lambda: self.ordres.put("quitter"))))
            threading.Thread(target=self.icone.run, daemon=True).start()
        except Exception as e:
            self.icone = None
            self.ecrire(T('Icône de notification indisponible : {e}', e=e))

    def reduire(self):
        if self.icone:
            self.withdraw()
        else:
            self.iconify()

    def croix(self):
        if not self.options.get("reduire"):
            self.fermer()
            return
        if not self.icone:
            self.ecrire(T('Zone de notification indisponible : fenêtre réduite.'))
        self.reduire()

    def noter_reduction(self, evenement):
        if evenement.widget is self:
            self.reduite = True

    def noter_retour(self, evenement):
        # retour depuis la barre des tâches ou la zone de notification
        if evenement.widget is self and self.reduite:
            self.reduite = False
            self.after_idle(self.vers_taches)

    def vers_taches(self):
        # des réglages non enregistrés restent affichés
        if not self.modifie():
            self.montrer("profils")

    def ecouter(self):
        while not self.ordres.empty():
            if self.ordres.get() == "quitter":
                self.fermer()
                return
            self.deiconify()
            self.lift()
            self.alerter(False)
            self.vers_taches()
        self.after(200, self.ecouter)

    def afficher_seuils(self):
        self.changer_options()
        self.seuil.set(str(self.options.get("seuil", 1024)))
        self.seuil_min.set(str(self.options.get("seuil_min", 1)))

    def changer_langue(self):
        self.changer_options()
        messagebox.showinfo(T("Paramètres"), T(
            "La nouvelle langue sera appliquée au prochain lancement de SequoiaGuard."))

    def changer_options(self):
        choix = {cle: v.get() for cle, v in self.coches.items()}
        choix["chemin"] = str(BASE)
        choix["langue"] = self.noms_langues.get(self.langue.get(), LANGUE)
        saisie = self.seuil.get().strip()
        mini = self.seuil_min.get().strip()
        choix["seuil_min"] = (int(mini) if mini.isdecimal() and int(mini) > 0
                              else self.options.get("seuil_min", 1))
        choix["seuil"] = max(choix["seuil_min"],
                             int(saisie) if saisie.isdecimal() and int(saisie) > 0
                             else self.options.get("seuil", 1024))
        if all(choix.get(k, False) == self.options.get(k, False)
               for k in ("demarrage", "admin", "vss")):  # rien à changer dans Windows
            choix["tache"] = self.options.get("tache", False)
            try:
                OPTIONS.write_text(json.dumps(choix), encoding="utf-8")
                self.options = choix
            except OSError as e:
                messagebox.showerror(T('Paramètres'), str(e))
            return
        try:
            eleve = os.name == "nt" and choix["demarrage"] and (
                choix.get("vss", False) or choix.get("admin", False))
            if self.options.get("tache") and not est_admin():
                raise OSError(T('Relancez SequoiaGuard en administrateur pour modifier ces options.'))
            eleve = eleve and est_admin()
            demarrage_auto(choix["demarrage"], eleve)
            choix["tache"] = eleve
            OPTIONS.write_text(json.dumps(choix), encoding="utf-8")
            self.options = choix
            if (os.name == "nt" and (choix.get("admin") or choix.get("vss"))
                    and not est_admin() and not self.en_cours
                    and messagebox.askyesno(T('Administrateur'), T('Relancer SequoiaGuard en administrateur maintenant ?'))):
                if relancer_admin(["--relance"]):
                    self.fermer()
        except (OSError, subprocess.SubprocessError) as e:
            for cle, v in self.coches.items():
                v.set(self.options.get(cle, False))
            messagebox.showerror(T('Options'), str(e))

    def rattrapage(self, maintenant):
        """Au démarrage ou au réveil : les sauvegardes manquées attendent 10 minutes."""
        # plus de 2 minutes entre deux contrôles : le PC était en veille
        if self.vu is None or maintenant - self.vu > timedelta(minutes=2):
            self.reprise = maintenant
            for nom, p in self.profils.items():
                if not due(p, maintenant):
                    continue
                if self.options.get("manquees", True):
                    heure = maintenant + ATTENTE
                    self.ecrire(T('Sauvegarde manquée : {nom}, lancement à {heure:%H:%M}', nom=nom, heure=heure))
                else:
                    p["repere"] = maintenant.isoformat()
                    self.enregistrer()
                    self.ecrire(T('Sauvegarde manquée ignorée : {nom}', nom=nom))
        self.vu = maintenant

    def planifier(self):
        maintenant = datetime.now()
        self.rattrapage(maintenant)
        if not self.en_cours:
            for nom, p in self.profils.items():
                if (maintenant < self.reprise + ATTENTE
                        and due(p, self.reprise)):
                    continue
                if due(p, maintenant):
                    p["repere"] = maintenant.isoformat()
                    self.enregistrer()
                    self.ecrire(T('Sauvegarde programmée : {nom}', nom=nom))
                    if p["sources"] and p["destinations"]:
                        self.lancer(False, nom, auto=True)
                    else:
                        self.notifier(T('La tâche : "{nom}" est incomplète', nom=nom))
                    break
        self.after(20000, self.planifier)

    def notifier(self, texte):
        self.ecrire(texte)
        try:
            if os.name != "nt":
                subprocess.Popen(["notify-send", "SequoiaGuard", texte])
            elif self.icone:
                self.icone.notify(texte, "SequoiaGuard")
            else:  # sans pystray : bulle Windows par PowerShell
                sur = texte.replace("'", "''")
                threading.Thread(daemon=True, target=powershell, args=(
                    "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
                    "$n = New-Object System.Windows.Forms.NotifyIcon; "
                    "$n.Icon = [System.Drawing.SystemIcons]::Information; "
                    "$n.Visible = $true; "
                    f"$n.ShowBalloonTip(5000, 'SequoiaGuard', '{sur}', 'Info'); "
                    "Start-Sleep 6; $n.Dispose()",)).start()
        except Exception:
            pass

    def animer(self):
        """Fait tourner l'icône tant qu'une tâche s'exécute."""
        if not self.icone:
            return
        if self.en_cours:
            self.image = (self.image + 1) % len(self.images)
            self.icone.icon = self.images[self.image]
            self.after(150, self.animer)
        else:
            self.icone.icon = self.rouge if self.alerte else self.repos

    def a_propos(self):
        try:
            licence = Path(__file__).with_name("7zip").joinpath("License.txt").read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            licence = (T('Licence GNU LGPL, avec des parties sous licence BSD et la restriction unRAR.\n'))
        fenetre = tk.Toplevel(self)
        fenetre.title(T('À propos'))
        fenetre.transient(self)
        texte = tk.Text(fenetre, width=84, height=24, wrap="word", padx=10, pady=10)
        texte.insert("end", T("SequoiaGuard {VERSION}\n© 2026 Philippe LEVEQUE\nLicence MIT\nAvec l'aide de Claude AI\n\nSequoiaGuard inclut 7-Zip, © Igor Pavlov (https://www.7-zip.org).\nLicence de 7-Zip :\n\n", VERSION=VERSION) + licence)
        texte["state"] = "disabled"
        texte.pack(fill="both", expand=True)
        ttk.Button(fenetre, text=T('Fermer'), command=fenetre.destroy).pack(pady=6)

    def alerter(self, actif):
        """Icône rouge après une erreur, verte dès que la fenêtre est consultée."""
        self.alerte = actif
        suffixe = "_rouge" if actif else ""
        try:
            self.iconbitmap(str(Path(__file__).with_name(f"sequoiaguard{suffixe}.ico")))
        except tk.TclError:
            pass
        if self.icone and not self.en_cours:
            self.icone.icon = self.rouge if actif else self.repos

    def ouvrir_liste(self):
        if not self.quitter_reglages():
            return
        if self.en_cours:
            return
        chemin = filedialog.askopenfilename(
            parent=self, title=T('Ouvrir une liste de tâches'), initialdir=DOSSIER_LISTES,
            filetypes=[(T('Liste de tâches'), "*.json")])
        if not chemin:
            return
        try:
            taches = depuis_portable(lire_liste(chemin))
            choisir_liste(chemin)
            self.profils, self.courant = taches, next(iter(taches))
            self.enregistrer()
        except (OSError, ValueError) as e:
            messagebox.showerror(T('Ouvrir une liste'), str(e))
            return
        self.afficher()
        self.montrer("profils")
        self.ecrire(T('Liste de tâches ouverte : ') + chemin)

    def exporter(self):
        chemin = filedialog.asksaveasfilename(
            parent=self, title=T('Enregistrer la liste des tâches'),
            initialdir=DOSSIER_LISTES, initialfile=nom_liste().name, defaultextension=".json",
            filetypes=[(T('Liste de tâches'), "*.json"), (T('Texte à lire seulement'), "*.txt")])
        if not chemin:
            return
        try:
            exporter_taches(vers_portable(self.profils) if chemin.lower().endswith(".json")
                            else self.profils, chemin)
            self.ecrire(T('Liste des tâches enregistrée : ') + chemin)
        except OSError as e:
            messagebox.showerror(T('Enregistrement'), str(e))

    def choisir_heures(self):
        """Liste déroulante de cases à cocher, toutes les 30 minutes."""
        choisies = set(lire_heures(self.heure.get())) if self.heure.get() else set()
        toutes = sorted(choisies | {f"{h:02d}:{m:02d}" for h in range(24) for m in (0, 30)})
        fenetre = tk.Toplevel(self)
        fenetre.title(T('Heures'))
        fenetre.resizable(False, False)
        fenetre.transient(self)
        cases = {h: tk.BooleanVar(value=h in choisies) for h in toutes}

        def noter():
            self.heure.set("; ".join(h for h, v in cases.items() if v.get()))

        def vider():
            for v in cases.values():
                v.set(False)
            noter()

        cadre = ttk.Frame(fenetre, padding=8)
        cadre.pack()
        lignes = (len(toutes) + 3) // 4
        for i, h in enumerate(toutes):
            ttk.Checkbutton(cadre, text=h, variable=cases[h], command=noter).grid(
                row=i % lignes, column=i // lignes, sticky="w", padx=8)
        bas = ttk.Frame(fenetre, padding=8)
        bas.pack(fill="x")
        ttk.Button(bas, text=T('Tout décocher'), command=vider).pack(side="left")
        ttk.Button(bas, text=T('OK'), command=fenetre.destroy).pack(side="right")

        # sous le bouton, sans sortir de l'écran
        fenetre.update_idletasks()
        x = self.bouton_heures.winfo_rootx()
        y = self.bouton_heures.winfo_rooty() + self.bouton_heures.winfo_height()
        try:
            y = max(0, min(y, fenetre.winfo_screenheight() - fenetre.winfo_reqheight() - 80))
            fenetre.geometry(f"+{x}+{y}")
            fenetre.grab_set()
        except (tk.TclError, TypeError):
            pass

    def activer_compression(self):
        actif = self.compression.get()
        etat = "normal" if actif and self.format.get() == "7z" else "disabled"
        self.case_chiffre.configure(state=etat)
        self.changer.configure(state=etat)
        for champ, etat in self.champs_compression:
            champ.configure(state=etat if actif else "disabled")
        self.choix_cycle.configure(
            state="normal" if actif and self.differentielle.get() else "disabled")

    def saisir_mdp(self, texte):
        return simpledialog.askstring("SequoiaGuard", texte, show="*", parent=self) or ""

    def definir_mdp(self):
        mdp = self.saisir_mdp(T("Mot de passe des archives (oublié, les sauvegardes sont perdues) :"))
        if not mdp:
            return False
        if self.saisir_mdp(T('Confirmez le mot de passe :')) != mdp:
            messagebox.showwarning("SequoiaGuard", T('Les deux saisies sont différentes.'))
            return False
        self.profil["mdp"] = dpapi(mdp.encode(), True).hex()
        self.enregistrer()
        return True

    def mdp_pour(self, origine):
        """Mot de passe d'une archive chiffrée ("" sinon), None si abandon."""
        if not (os.path.isfile(origine) and origine.lower().endswith(".7z")
                and archive_chiffree(origine)):
            return ""
        for p in self.profils.values():
            mdp = lire_mdp(p)
            if mdp and mot_de_passe_correct(origine, mdp):
                return mdp
        while mdp := self.saisir_mdp(T('Mot de passe de la sauvegarde :')):
            if mot_de_passe_correct(origine, mdp):
                return mdp
            messagebox.showwarning("SequoiaGuard", T('Mot de passe incorrect.'))
        return None

    def choisir_format(self):
        mini, maxi, defaut = NIVEAUX[self.format.get()]
        self.choix_niveau.configure(from_=mini, to=maxi)
        self.activer_compression()
        self.niveau.set(str(defaut))
        self.texte_niveau["text"] = T('{mini} (rapide) à {maxi} (petit), conseillé : {defaut}', mini=mini, maxi=maxi, defaut=defaut)

    def choisir_frequence(self):
        freq = self.freq.get()
        valeurs = (JOURS if freq == "Chaque semaine" else
                   [str(i) for i in range(1, 32)] if freq == "Chaque mois" else ())
        self.choix_jour.configure(values=[T(v) if v in JOURS else v for v in valeurs],
                                  state="readonly" if valeurs else "disabled")
        if freq == "Chaque semaine":
            self.choix_jour.configure(state="disabled")
            ligne = self.ligne_frequence
            infos = ligne.grid_info() if ligne.winfo_manager() == "grid" else None
            if infos:
                self.semaine.grid(row=int(infos["row"]) + 1, column=int(infos["column"]), columnspan=4, sticky="w")
            else:
                self.semaine.pack(after=ligne, anchor="w", pady=4)
        else:
            self.semaine.grid_forget() if self.semaine.winfo_manager() == "grid" else self.semaine.pack_forget()
        if valeurs and self.jour.get() not in valeurs:
            self.jour.set(valeurs[0])

    def charger_reglages(self):
        p = self.profil
        self.freq.set(p.get("freq", "Manuelle"))
        jour = p.get("jour", 0)
        self.jour.set(JOURS[jour] if self.freq.get() == "Chaque semaine" else str(jour))
        choisis = jours_semaine(p) if self.freq.get() == "Chaque semaine" else [0]
        for i, v in enumerate(self.jours_coches):
            v.set(i in choisis)
        self.heure.set(p.get("heure", "12:00"))
        self.garder.set(str(p.get("garder", 0)))
        self.format.set(p.get("format", "7z"))
        self.niveau.set(str(niveau_valide(self.format.get(), p.get("niveau"))))
        self.exclus.set("; ".join(p.get("exclus", [])))
        self.chemin_complet.set(p.get("chemin_complet", False))
        self.compression.set(p.get("compression", bool(p.get("zip"))))
        self.differentielle.set(p.get("differentielle", False))
        self.cycle.set(str(p.get("cycle", 7)))
        self.chiffre.set(p.get("chiffre", False))
        self.activer_compression()
        self.choisir_frequence()

    def valider(self):
        p = self.profil
        try:
            saisie = self.heure.get() or ("12:00" if self.freq.get() == "Manuelle" else "")
            heure = "; ".join(lire_heures(saisie))
            garder = max(0, int(self.garder.get()))
            niveau = niveau_valide(self.format.get(), self.niveau.get())
            cycle = max(1, min(99, int(self.cycle.get())))
        except ValueError:
            messagebox.showwarning(T('Réglages'), T('Cochez au moins une heure et vérifiez les nombres saisis.'))
            return False
        freq, jour = self.freq.get(), 0
        if freq == "Chaque semaine":
            jours = [i for i, v in enumerate(self.jours_coches) if v.get()]
            if not jours:
                messagebox.showwarning(T('Réglages'), T('Cochez au moins un jour.'))
                return False
            jour = jours[0]
        elif freq == "Chaque mois":
            jour = int(self.jour.get())
        horaire = {"freq": freq, "jour": jour, "heure": heure,
                   "jours": jours if freq == "Chaque semaine" else []}
        if any(p.get(k) != v for k, v in horaire.items()):
            p["repere"] = datetime.now().isoformat()
        p.update(chemin_complet=self.chemin_complet.get(), compression=self.compression.get(),
                 differentielle=self.differentielle.get(), cycle=cycle)
        if (self.chiffre.get() and self.compression.get() and self.format.get() == "7z"
                and not lire_mdp(p) and not self.definir_mdp()):
            return False
        p["chiffre"] = self.chiffre.get()
        p.update(horaire, garder=garder, format=self.format.get(), niveau=niveau,
                 exclus=[m.strip() for m in self.exclus.get().split(";") if m.strip()])
        self.enregistrer()
        self.initial = self.etat_reglages()
        self.afficher()
        return True

    def restauration(self, nom):
        lignes, absents = sauvegardes_de(self.profils[nom], nom)
        d = tk.Toplevel(self)
        d.title(T('Restaurer : ') + nom)
        d.transient(self)
        cadre = ttk.Frame(d, padding=10)
        cadre.pack(fill="both", expand=True)
        bas = ttk.Frame(cadre)
        bas.pack(side="bottom", fill="x", pady=(8, 0))
        if absents:
            ttk.Label(cadre, text=T('Emplacements absents : ') + " ; ".join(absents),
                      wraplength=820).pack(side="bottom", anchor="w")
        if not lignes:
            ttk.Label(cadre, text=T('Aucune sauvegarde de cette tâche trouvée.')).pack(side="bottom", anchor="w")
        vue = ttk.Treeview(cadre, columns=("date", "type", "taille", "origine", "ou"),
                           show="headings", selectmode="browse")
        for cle, titre, largeur in (("date", T('Date'), 120), ("type", T('Type'), 190),
                                    ("taille", T('Taille'), 70), ("origine", T("Dossier d'origine"), 320),
                                    ("ou", T('Emplacement de la sauvegarde'), 320)):
            vue.heading(cle, text=titre)
            vue.column(cle, width=largeur)
        for i, ligne in enumerate(lignes):
            vue.insert("", "end", iid=str(i), values=(*ligne[:3], ligne[3].replace("\n", " ; "), ligne[4]))
        detail = ttk.Label(cadre, justify="left", wraplength=1050)
        detail.pack(side="bottom", anchor="w", pady=(6, 0))

        def decrire(_evenement=None):
            if vue.selection():
                ligne = lignes[int(vue.selection()[0])]
                detail["text"] = T("Dossier d'origine :\n{v}\nSauvegarde :\n{v2}", v=ligne[3], v2=ligne[5])

        vue.bind("<<TreeviewSelect>>", decrire)
        defil = ttk.Scrollbar(cadre, command=vue.yview)
        vue.configure(yscrollcommand=defil.set)
        defil.pack(side="right", fill="y")
        vue.pack(side="left", fill="both", expand=True)

        def choisir():
            if vue.selection():
                origine = lignes[int(vue.selection()[0])][5]
                d.destroy()
                self.restaurer_depuis(origine)

        def parcourir_fichier():
            # dossier de la ligne choisie, sinon premier emplacement présent
            ligne = lignes[int(vue.selection()[0])] if vue.selection() else None
            depart = ligne[4] if ligne else next(
                (x for x in self.profils[nom]["destinations"] if os.path.isdir(x)), str(Path.home()))
            d.destroy()
            self.restaurer_fichier(depart)

        ttk.Button(bas, text=T('Fermer'), command=d.destroy).pack(side="right", padx=3)
        ttk.Button(bas, text=T('Restaurer cette sauvegarde'), command=choisir).pack(side="right", padx=3)
        ttk.Button(bas, text=T('Parcourir…'), command=parcourir_fichier).pack(side="left")
        vue.bind("<Double-1>", lambda e: choisir())
        if lignes:
            vue.selection_set("0")
        largeur = min(1100, d.winfo_screenwidth() - 80)
        hauteur = min(520, d.winfo_screenheight() - 120)
        d.geometry(f"{largeur}x{hauteur}+{(d.winfo_screenwidth() - largeur) // 2}"
                   f"+{(d.winfo_screenheight() - hauteur) // 2}")
        d.wait_visibility()
        d.grab_set()

    def restaurer_fichier(self, depart):
        origine = filedialog.askopenfilename(
            parent=self, title=T('Sauvegarde à restaurer'), initialdir=os.path.normpath(depart),
            filetypes=[(T('Archive 7z, tar.zst ou ZIP'), "*.7z *.tar.zst *.zip")])
        if origine:
            self.restaurer_depuis(origine)

    def restaurer_depuis(self, origine):
        global MDP
        if self.en_cours:
            return
        mdp = self.mdp_pour(origine)
        if mdp is None or self.en_cours:
            return
        MDP = mdp
        places = lire_chemins(origine)
        if places:
            liste = "\n".join(chemin for _, chemin in places)
            sur_place = messagebox.askyesnocancel(
                T('Restaurer'), T("Restaurer à l'emplacement d'origine ?\n") + liste + T("\n\nOui : les fichiers différents y sont remplacés par ceux de la sauvegarde, rien n'est supprimé.\nNon : choisir un autre dossier."), icon="warning")
            if sur_place is None:
                return
            if sur_place:
                if not self.en_cours:
                    MDP = mdp
                    self.demarrer(restaurer, (origine, "", self.messages.put), None)
                return
        cible = filedialog.askdirectory(title=T('Où restaurer ?'), mustexist=True)
        if not cible or self.en_cours:
            return
        if os.path.isdir(origine) and contient(origine, cible):
            messagebox.showwarning(T('Impossible'), T('Choisissez un dossier hors de la sauvegarde.'))
            return
        MDP = mdp
        self.demarrer(restaurer, (origine, cible, self.messages.put), None)

    def bouton(self, parent, texte, action, cote="left"):
        b = ttk.Button(parent, text=texte, command=action)
        b.pack(side=cote, padx=3, pady=2)
        self.boutons.append(b)

    def etat_reglages(self):
        return tuple(str(v.get()) for v in (
            self.freq, self.jour, self.heure, self.exclus, self.chemin_complet, self.compression,
            self.format, self.niveau, self.garder, self.differentielle, self.cycle, self.chiffre,
            *self.jours_coches))

    def modifie(self):
        return (self.page == "edition" and self.initial is not None
                and self.etat_reglages() != self.initial)

    def surveiller(self):
        change = self.modifie()
        self.enregistre.configure(
            text=("● " if change else "") + T('Enregistrer les réglages'),
            style="Modifie.TButton" if change else "TButton",
            state="normal" if change and not self.en_cours else "disabled")
        self.onglets.tab(1, text=T('Réglages *') if change else T('Réglages'))
        self.after(300, self.surveiller)

    def quitter_reglages(self):
        """False si l'utilisateur veut rester sur les réglages."""
        if not self.modifie():
            return True
        self.deiconify()
        choix = self.dialogue_simple(
            T('Réglages modifiés'), T('Les réglages de la tâche ne sont pas enregistrés.'),
            (T('Enregistrer'), T('Abandonner'), T('Annuler')))
        if choix == T("Enregistrer"):
            return bool(self.valider())
        if choix == T("Abandonner"):
            self.charger_reglages()
            self.initial = self.etat_reglages()
            return True
        return False

    def dialogue_simple(self, titre, texte, boutons, saisie=None):
        d = tk.Toplevel(self)
        d.title(titre)
        d.transient(self)
        d.resizable(False, False)
        cadre = ttk.Frame(d, padding=12)
        cadre.pack(fill="both", expand=True)
        ttk.Label(cadre, text=texte).pack(anchor="w")
        reponse = [None]
        valeur = tk.StringVar(value=saisie or "")

        def fin(choix):
            reponse[0] = valeur.get() if saisie is not None and choix == boutons[0] else choix
            if saisie is not None and choix != boutons[0]:
                reponse[0] = None
            d.destroy()

        if saisie is not None:
            champ = ttk.Entry(cadre, textvariable=valeur, width=65)
            champ.pack(fill="x", pady=6)
            champ.select_range(0, "end")
            champ.focus_set()
            d.bind("<Return>", lambda e: fin(boutons[0]))
        bas = ttk.Frame(cadre)
        bas.pack(anchor="e", pady=(8, 0))
        for b in boutons:
            ttk.Button(bas, text=b, command=lambda x=b: fin(x)).pack(side="left", padx=3)
        d.bind("<Escape>", lambda e: d.destroy())
        d.update_idletasks()
        largeur, hauteur = max(450, d.winfo_reqwidth()), d.winfo_reqheight()
        x = self.winfo_rootx() + max(0, (self.winfo_width() - largeur) // 2)
        y = self.winfo_rooty() + max(0, (self.winfo_height() - hauteur) // 3)
        d.geometry(f"{largeur}x{hauteur}+{x}+{y}")
        d.wait_visibility()
        d.grab_set()
        self.wait_window(d)
        return reponse[0]

    def montrer(self, nom):
        if nom != "edition" and not self.quitter_reglages():
            return
        self.page = nom
        for page in self.pages.values():
            page.pack_forget()
        self.pages[nom].pack(fill="both", expand=True)

    @property
    def profil(self):
        return self.profils[self.courant]

    def enregistrer(self):
        tmp = CONFIG.with_suffix(".tmp")
        tmp.write_text(json.dumps(vers_portable(self.profils), ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, CONFIG)

    def afficher(self):
        self.titre["text"] = T('Tâche : ') + self.courant
        for cle, liste in self.listes.items():
            liste.delete(0, "end")
            for chemin in self.profil[cle]:
                zippe = cle == "destinations" and chemin in zips_de(self.profil)
                if cle == "destinations" and chemin in self.profil.get("sans_zip", []):
                    chemin = T('[sans compression] ') + chemin
                liste.insert("end", (f"[{self.profil.get('format', '7z')}] " if zippe else "") + chemin)
        for carte in self.cartes.winfo_children():
            carte.destroy()
        etat = "disabled" if self.en_cours else "normal"
        for nom, p in sorted(self.profils.items(), key=ordre_alpha):
            entete = ttk.Frame(self.cartes)
            coche = tk.BooleanVar(value=nom in self.coches_taches)
            ttk.Checkbutton(entete, variable=coche, state=etat,
                            command=lambda n=nom, v=coche: self.cocher(n, v.get())).pack(side="left")
            ttk.Label(entete, text=nom, font=("Segoe UI", 12, "bold")).pack(side="left")
            carte = ttk.LabelFrame(self.cartes, labelwidget=entete, padding=10)
            entete.lift(carte)
            carte.pack(fill="x", pady=4, padx=(0, 6))
            resume = ttk.Label(carte, text=T('{v} élément(s), {v2} emplacement(s)\n', v=len(p['sources']), v2=len(p['destinations'])) + self.resume(p))
            resume.pack(fill="x", anchor="w")
            resume.bind("<Configure>", lambda ev: ev.widget.configure(wraplength=ev.width))
            rangee = ttk.Frame(carte)
            rangee.pack(fill="x", pady=(8, 0))
            for texte, action in ((T('Exécuter'), self.executer),
                                  (T('Restaurer'), self.restauration),
                                  (T('Modifier'), self.modifier),
                                  (T('Renommer'), self.renommer),
                                  (T('Effacer'), self.supprimer)):
                ttk.Button(rangee, text=texte, state=etat,
                           command=lambda a=action, n=nom: a(n)).pack(side="left", padx=(0, 6))
        self.maj_serie()

    def cocher(self, nom, actif):
        (self.coches_taches.add if actif else self.coches_taches.discard)(nom)
        self.maj_serie()

    def maj_serie(self):
        self.coches_taches &= set(self.profils)
        n = len(self.coches_taches)
        self.bouton_serie.configure(
            text=T('Exécuter les tâches sélectionnées') + (f" ({n})" if n else ""),
            state="normal" if n and not self.en_cours else "disabled")
        self.bouton_aucune.configure(state="normal" if n and not self.en_cours else "disabled")

    def deselectionner(self):
        self.coches_taches.clear()
        self.afficher()

    def executer_selection(self):
        if self.en_cours or not self.quitter_reglages():
            return
        self.serie = [n for n, _ in sorted(self.profils.items(), key=ordre_alpha) if n in self.coches_taches]
        self.bilan = [0, 0, 0]  # réussies, en erreur, ignorées
        self.montrer("profils")
        self.suite_serie()

    def suite_serie(self):
        while self.serie and not self.en_cours:
            nom = self.serie.pop(0)
            p = self.profils.get(nom)
            if p and p["sources"] and p["destinations"]:
                p["repere"] = datetime.now().isoformat()
                self.courant = nom
                self.lancer(False, nom)
            else:
                self.bilan[2] += 1
                self.ecrire(T('Tâche incomplète, ignorée : {nom}', nom=nom))
        if self.bilan and not self.en_cours:
            texte = T('Série terminée : {a} réussie(s), {b} en erreur, {c} ignorée(s).',
                      a=self.bilan[0], b=self.bilan[1], c=self.bilan[2])
            self.bilan = None
            self.ecrire(texte)
            self.notifier(texte)

    def arreter(self):
        if self.bilan:
            self.serie, self.bilan = [], None
            self.ecrire(T('Série de tâches interrompue.'))
        self.stop.set()

    def resume(self, p):
        texte = T('Dernière : ') + p.get("resultat", T('jamais'))
        suite = None
        if p.get("freq", "Manuelle") != "Manuelle":
            suite = prochaine(p, datetime.now())
        return texte + T(' | Prochaine : ') + (
            suite.strftime("%d/%m/%Y %H:%M") if suite else "manuelle")

    def modifier(self, nom, onglet=0):
        self.courant = nom
        self.afficher()
        self.charger_reglages()
        self.initial = self.etat_reglages()
        self.onglets.select(onglet)
        self.montrer("edition")

    def executer(self, nom):
        self.courant = nom
        self.afficher()
        self.lancer(False)

    def nouveau(self):
        if self.en_cours:
            return
        if not self.quitter_reglages():
            return
        nom = (self.dialogue_simple(T('Nouvelle tâche'), T('Nom de la tâche :'),
                                    (T('Créer'), T('Annuler')), "") or "").strip()
        if nom:
            self.profils.setdefault(nom, {"sources": [], "destinations": []})
            self.enregistrer()
            self.modifier(nom, 1)

    def renommer(self, nom):
        if self.en_cours:
            return
        nouveau = (self.dialogue_simple(T('Renommer la tâche'), T('Nouveau nom :'),
                                       (T('Renommer'), T('Annuler')), nom) or "").strip()
        if not nouveau or nouveau == nom:
            return
        if nouveau in self.profils:
            messagebox.showwarning(T('Renommer'), T('Une tâche porte déjà ce nom.'))
            return
        # reconstruit le dictionnaire pour garder l'ordre des tâches
        self.profils = {nouveau if k == nom else k: v for k, v in self.profils.items()}
        if self.courant == nom:
            self.courant = nouveau
        self.enregistrer()
        self.afficher()

    def supprimer(self, nom):
        if not messagebox.askyesno(
                T('Effacer'), T('Effacer la tâche « {nom} » ? Vos fichiers ne sont pas touchés.', nom=nom)):
            return
        del self.profils[nom]
        if not self.profils:
            self.profils["Ma tâche"] = {"sources": [], "destinations": []}
        if self.courant not in self.profils:
            self.courant = next(iter(self.profils))
        self.enregistrer()
        self.afficher()

    def ajouter_fichiers(self):
        for chemin in filedialog.askopenfilenames(parent=self, title=T('Choisir des fichiers')):
            self.ajouter("sources", chemin)

    def ajouter(self, cle, dossier=None):
        dossier = dossier or filedialog.askdirectory(parent=self, mustexist=True)
        if not dossier:
            return
        dossier = os.path.normpath(dossier)
        if dossier in self.profil[cle]:
            return
        autre = "destinations" if cle == "sources" else "sources"
        if any(contient(dossier, x) or contient(x, dossier) for x in self.profil[autre]):
            messagebox.showwarning(T('Impossible'), T("Une source et une destination ne peuvent pas être l'une dans l'autre."))
            return
        noms = [dossier_dans(x).lower() for x in self.profil["sources"]]
        nouveau = dossier_dans(dossier).lower()
        if cle == "sources" and (nouveau in noms
                or nouveau == "fichiers" and any(n.startswith("fichiers/") for n in noms)
                or nouveau.startswith("fichiers/") and "fichiers" in noms):
            messagebox.showwarning(T('Impossible'), T('Une source porte déjà ce nom. Utilisez une autre tâche.'))
            return
        self.profil[cle].append(dossier)
        self.enregistrer()
        self.afficher()

    def choisir_sous_dossiers(self):
        dossiers = [s for s in self.profil["sources"] if not os.path.isfile(s)]
        if not dossiers:
            messagebox.showinfo(T('Sous-dossiers'), T("Ajoutez d'abord un dossier à sauvegarder."))
            return
        ignores = {cle_chemin(c): c for c in self.profil.get("ignores", [])}
        fenetre = tk.Toplevel(self)
        fenetre.title(T('Sous-dossiers à sauvegarder'))
        x = max(0, (self.winfo_screenwidth() - 520) // 2)
        y = max(0, (self.winfo_screenheight() - 420) // 2)
        fenetre.geometry(f"520x420+{x}+{y}")
        fenetre.transient(self)
        bas = ttk.Frame(fenetre, padding=8)
        bas.pack(side="bottom", fill="x")
        vue = ttk.Treeview(fenetre, show="tree", selectmode="browse")
        defil = ttk.Scrollbar(fenetre, command=vue.yview)
        vue.configure(yscrollcommand=defil.set)
        defil.pack(side="right", fill="y")
        vue.pack(side="left", fill="both", expand=True)
        infos = {}  # ligne : (chemin, nom affiché, coché, modifiable)

        def dessiner(ligne):
            _, nom, coche, _ = infos[ligne]
            vue.item(ligne, text=("☑ " if coche else "☐ ") + nom)

        def ajouter(parent, chemin, inclus, racine=False):
            coche = inclus and cle_chemin(chemin) not in ignores
            ligne = vue.insert(parent, "end")
            infos[ligne] = (chemin, chemin if racine else os.path.basename(chemin),
                            coche, inclus and not racine)
            dessiner(ligne)
            if sous_dossiers(chemin):
                vue.insert(ligne, "end", text="…")  # chargé à l'ouverture
            return ligne

        def remplir(ligne):
            enfants = vue.get_children(ligne)
            if len(enfants) != 1 or enfants[0] in infos:
                return
            vue.delete(enfants[0])
            chemin, _, coche, _ = infos[ligne]
            for sous in sous_dossiers(chemin):
                ajouter(ligne, sous, coche)

        def basculer(ligne):
            if ligne not in infos or not infos[ligne][3]:
                return
            chemin, nom, coche, modifiable = infos[ligne]
            for cle in [k for k, c in ignores.items() if contient(chemin, c)]:
                del ignores[cle]
            if coche:
                ignores[cle_chemin(chemin)] = chemin
            infos[ligne] = (chemin, nom, not coche, modifiable)
            dessiner(ligne)
            if vue.get_children(ligne):
                vue.delete(*vue.get_children(ligne))
                vue.insert(ligne, "end", text="…")
                remplir(ligne)

        def clic(ev):
            if "indicator" not in vue.identify_element(ev.x, ev.y):
                basculer(vue.identify_row(ev.y))

        def valider():
            self.profil["ignores"] = sorted(ignores.values())
            self.enregistrer()
            fenetre.destroy()

        vue.bind("<<TreeviewOpen>>", lambda ev: remplir(vue.focus()))
        vue.bind("<ButtonRelease-1>", clic)
        vue.bind("<space>", lambda ev: basculer(vue.focus()))
        ttk.Button(bas, text=T('Valider'), command=valider).pack(side="right")
        ttk.Button(bas, text=T('Annuler'), command=fenetre.destroy).pack(side="right", padx=6)
        for source in dossiers:
            ligne = ajouter("", source, True, True)
            remplir(ligne)
            vue.item(ligne, open=True)
        with contextlib.suppress(tk.TclError):
            fenetre.grab_set()
        self.fenetre_dossiers = vue

    def basculer_compression(self):
        indices = self.listes["destinations"].curselection()
        if not indices:
            messagebox.showinfo(T('Compression'), T("Sélectionnez d'abord un emplacement de copie."))
            return
        sans = set(self.profil.get("sans_zip", [])) & set(self.profil["destinations"])
        sans ^= {self.profil["destinations"][i] for i in indices}
        self.profil["sans_zip"] = sorted(sans)
        self.enregistrer()
        self.afficher()

    def retirer(self, cle):
        for i in reversed(self.listes[cle].curselection()):
            chemin = self.profil[cle].pop(i)
            if cle == "destinations" and chemin in self.profil.get("sans_zip", []):
                self.profil["sans_zip"].remove(chemin)
            if cle == "sources":
                self.profil["ignores"] = [c for c in self.profil.get("ignores", [])
                                          if not contient(chemin, c)]
            if cle == "destinations" and chemin in self.profil.get("zip", []):
                self.profil["zip"].remove(chemin)
        self.enregistrer()
        self.afficher()

    def ecrire(self, texte):
        self.journal["state"] = "normal"
        erreur = est_erreur(texte)
        self.journal.insert("end", time.strftime("%H:%M  ") + texte + "\n",
                            ("erreur",) if erreur else ())
        if erreur:
            self.alerter(True)
        self.journal.see("end")
        self.journal["state"] = "disabled"

    def activer(self, en_cours):
        self.en_cours = en_cours
        self.phase_7z = False
        for b in self.boutons:
            b["state"] = "disabled" if en_cours else "normal"
        self.arret["state"] = "normal" if en_cours else "disabled"
        self.barre.start() if en_cours else self.barre.stop()
        if not en_cours:
            self.barre.configure(mode="indeterminate", value=0)
        self.afficher()

    def lancer(self, simulation, nom=None, auto=False):
        nom = nom or self.courant
        p = self.profils[nom]
        if self.en_cours:
            return
        if not p["sources"] or not p["destinations"]:
            messagebox.showinfo(T('Incomplet'), T('Ajoutez au moins un dossier et un emplacement.'))
            return
        reglages = reglages_de(p, self.options)
        if reglages["chiffre"]:
            reglages["mdp"] = lire_mdp(p)
        self.demarrer(sauvegarder, (
            list(p["sources"]), list(p["destinations"]), simulation,
            self.stop, self.messages.put, zips_de(p), nom,
            list(p.get("exclus", [])), p.get("garder", 0),
            self.options.get("vss", False), p.get("format", "7z"), p.get("niveau"), reglages),
            None if simulation else nom)
        if not auto:
            self.journal.see("end")

    def demarrer(self, fonction, arguments, tache):
        self.tache, self.pourcent = tache, ""
        self.stop.clear()
        self.compteur["text"] = ""
        self.barre.stop()
        self.barre.configure(mode="indeterminate")
        self.activer(True)
        self.animer()
        if tache:
            self.notifier(T('La tâche : "{tache}" a commencé', tache=tache))
        threading.Thread(target=fonction, daemon=True, args=arguments).start()
        self.suivre()

    def terminer(self, erreurs, arrete):
        p = self.profils.get(self.tache)
        if p is None:
            return
        if self.bilan:
            self.bilan[1 if erreurs else 0] += 1
            if not erreurs and not arrete:  # réussie : on la décoche
                self.coches_taches.discard(self.tache)
        etat = T('arrêtée') if arrete else T('{erreurs} erreur(s)', erreurs=erreurs) if erreurs else T('réussie')
        p["resultat"] = datetime.now().strftime("%d/%m/%Y %H:%M ") + etat
        self.enregistrer()
        fin = T('a été arrêtée') if arrete else T('est terminée')
        if erreurs:
            fin += T(' ({erreurs} erreur(s))', erreurs=erreurs)
        self.notifier(T('La tâche : "{tache}" {fin}', tache=self.tache, fin=fin))

    def suivre(self):
        for _ in range(200):
            try:
                m = self.messages.get_nowait()
            except queue.Empty:
                break
            if m is None:
                self.activer(False)
                if self.bilan:
                    self.suite_serie()
                return
            if isinstance(m, tuple) and m[0] == "fin":
                self.terminer(*m[1:])
            elif isinstance(m, tuple) and m[0] == "7z":
                self.phase_7z = m[1] is not None
                if self.phase_7z:
                    if str(self.barre["mode"]) != "indeterminate":
                        self.barre.configure(mode="indeterminate")
                        self.barre.start()
                    minutes, secondes = divmod(int(m[1]), 60)
                    self.compteur["text"] = T('Compression 7z… {minutes:02}:{secondes:02}', minutes=minutes, secondes=secondes) + (
                        T(' · 7-Zip : {v} %', v=m[2]) if m[2] else "")
            elif isinstance(m, tuple) and m[0] == "progres" and self.phase_7z:
                pass
            elif isinstance(m, tuple) and m[0] == "progres":
                self.barre.stop()
                self.barre.configure(mode="determinate", maximum=100, value=m[1] * 100)
                self.pourcent = f"{m[1]:.0%} · "
            elif isinstance(m, tuple) and m[0] == "alerte":
                self.alerter(True)
                self.notifier(m[1])
            elif isinstance(m, tuple):
                self.compteur["text"] = self.pourcent + T('{v} fichier(s)', v=m[1])
            else:
                self.ecrire(m)
        self.after(100, self.suivre)

    def fermer(self):
        if not self.quitter_reglages():
            return
        if self.en_cours:
            self.stop.set()
            self.after(200, self.fermer)
        else:
            if self.icone:
                self.icone.stop()
            self.destroy()


if __name__ == "__main__":
    ordres = queue.Queue()
    if "--relance" in sys.argv:
        time.sleep(3)  # laisse l'ancienne instance se fermer
    if os.name == "nt" and not est_admin() and "--relance" not in sys.argv:
        try:
            voulu = json.loads(OPTIONS.read_text(encoding="utf-8")).get("admin", False)
        except (OSError, ValueError):
            voulu = False
        if voulu:
            if deja_ouvert():
                sys.exit()
            if relancer_admin([a for a in sys.argv[1:]]):
                sys.exit()
    if instance_unique(ordres):
        nettoyer_cache()
        Application(ordres, "--reduit" in sys.argv).mainloop()
