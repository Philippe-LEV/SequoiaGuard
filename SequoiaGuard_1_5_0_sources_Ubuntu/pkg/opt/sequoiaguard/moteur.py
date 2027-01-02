# SPDX-License-Identifier: MIT
# Copyright (c) 2026-2027 Philippe LEVEQUE
"""Moteur de SequoiaGuard : copie les fichiers nouveaux ou modifiés, sans rien supprimer."""
import calendar
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

CONFIG = Path.home() / ".sauvegarde_dossiers.json"
OPTIONS = Path.home() / ".sequoiaguard_options.json"

# Traductions : un fichier par langue dans le dossier « Langage » (voir Langage/LISEZMOI.txt)
LANGAGES = Path(__file__).resolve().parent / "Langage"
TRADUCTIONS = {}
LANGUE = "fr"


def langues():
    """{code: nom affiché} des fichiers de langage présents."""
    trouvees = {}
    for fichier in sorted(LANGAGES.glob("*.json")):
        try:
            donnees = json.loads(fichier.read_text(encoding="utf-8-sig"))
            donnees["textes"].items()
            trouvees[fichier.stem] = str(donnees.get("_langue", fichier.stem))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass  # fichier illisible ou mal formé : ignoré
    return trouvees


def charger_langue(code):
    global LANGUE
    TRADUCTIONS.clear()
    LANGUE = code if code in langues() else "fr"
    try:
        fichier = LANGAGES / (LANGUE + ".json")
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
FREQUENCES = ("Manuelle", "Chaque jour", "Chaque semaine", "Chaque mois")
JOURS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
SIMULATION = Path.home() / "SequoiaGuard_simulation.txt"
CACHE = Path.home() / ".cache" / "sequoiaguard"
PROPRIETAIRE = None  # (uid, gid) : renseigné par l'assistant administrateur


def donner(chemin):
    """Rend à l'utilisateur un fichier créé par l'administrateur."""
    if PROPRIETAIRE:
        try:
            os.chown(chemin, *PROPRIETAIRE, follow_symlinks=False)
        except OSError:  # disques FAT, NTFS, réseau…
            pass


def creer_dossiers(chemin):
    manquants = []
    p = os.path.abspath(chemin)
    while not os.path.exists(p):
        manquants.append(p)
        p = os.path.dirname(p)
    os.makedirs(chemin, exist_ok=True)
    for d in reversed(manquants):
        donner(d)


DOSSIER_LISTES = Path.home() / "Documents" / "SequoiaGuard" / "Listes de tâches"
POINTEUR = Path.home() / ".sequoiaguard_liste.txt"


def charger():
    try:
        profils = json.loads(CONFIG.read_text(encoding="utf-8"))
        if profils:
            if "Mon profil" in profils:
                profils.setdefault(T('Ma tâche'), profils.pop('Mon profil'))
            return profils
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        if CONFIG.exists():
            os.replace(CONFIG, CONFIG.with_suffix(".bak"))
    return {"Ma tâche": {"sources": [], "destinations": []}}


# {source: nom choisi} quand deux sources d'une tâche se terminent pareil
NOMS = {}


def nom_cible(source, noms=None):
    nom = (NOMS if noms is None else noms).get(source)
    if nom:
        return nom
    p = Path(source)
    return p.name or "Racine"


def nom_libre(source, sources, noms):
    """"" si le nom du dossier est libre, sinon « nom (dossier parent) » ; None si impossible."""
    def pris(nom):
        dedans = ("fichiers/" if os.path.isfile(source) else "") + nom.lower()
        existants = [dossier_dans(s, noms).lower() for s in sources]
        return (dedans in existants
                or dedans == "fichiers" and any(e.startswith("fichiers/") for e in existants)
                or dedans.startswith("fichiers/") and "fichiers" in existants)

    base = nom_cible(source, {})
    if not pris(base):
        return ""
    if os.path.isfile(source) and any(dossier_dans(s, noms).lower() == "fichiers" for s in sources):
        return None
    racine, ext = os.path.splitext(base) if os.path.isfile(source) else (base, "")
    parent = Path(source).parent
    detail = parent.name or parent.drive.rstrip(":").strip("\\") or "Racine"
    nom, rang = f"{racine} ({detail}){ext}", 2
    while pris(nom):
        nom, rang = f"{racine} ({detail} {rang}){ext}", rang + 1
    return nom


def dossier_dans(source, noms=None):
    """Nom dans la sauvegarde : les fichiers choisis un à un vont dans « Fichiers »."""
    nom = nom_cible(source, noms)
    return "Fichiers/" + nom if os.path.isfile(source) else nom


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


def copier(src, dst, octets=None):
    creer_dossiers(os.path.dirname(dst))
    tmp = dst + ".partiel"
    try:
        avant = os.stat(src)
        copier_contenu(src, tmp, octets)
        apres = os.stat(src)
        if (avant.st_size, avant.st_mtime_ns) != (apres.st_size, apres.st_mtime_ns):
            raise OSError(T('fichier modifié pendant la copie : {src}', src=src))
        if os.path.exists(dst):
            os.chmod(dst, stat.S_IWRITE | stat.S_IREAD)
        os.replace(tmp, dst)
        donner(dst)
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


def jours_mois(p):
    """Dates d'une tâche mensuelle (jusqu'à la 1.2, une seule : « jour »)."""
    return p.get("jours_mois") or [p.get("jour") or 1]


def occurrences(p, t):
    """Dates prévues autour de l'instant t."""
    heures = [datetime.strptime(h, "%H:%M").time()
              for h in lire_heures(p.get("heure", "12:00"))]
    for k in range(-62, 63):
        d = t.date() + timedelta(k)
        freq = p.get("freq")
        if (freq == "Chaque jour"
                or freq == "Chaque semaine" and d.weekday() in jours_semaine(p)
                or freq == "Chaque mois"
                # une date absente du mois (31 février) passe au dernier jour
                and d.day in {min(j, calendar.monthrange(d.year, d.month)[1])
                              for j in jours_mois(p)}):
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


def est_avertissement(texte):
    """Disque indisponible, sans autre erreur : en orange, sans alerte."""
    return (not texte.startswith(T('ERREUR'))
            and not re.search(r"\b[1-9]\d* " + re.escape(T("erreur")), texte)
            and any(T(m).lower() in texte.lower() for m in ('disque indisponible', 'emplacement(s) indisponible(s)')))


def est_erreur(texte):
    """Vrai si la ligne du journal doit apparaître en rouge."""
    if est_avertissement(texte):
        return False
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
            dedans = dossier_dans(source, p.get("noms", {})).split("/")[0]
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


def lancer_7z(arguments, dossier=None, stop=None, pourcent=None, taille=0, mdp="", signal=None):
    """Exécute 7-Zip ; renvoie False si l'utilisateur a demandé l'arrêt."""
    with tempfile.TemporaryFile() as erreurs:
        p = subprocess.Popen(
            [chemin_7z(), *arguments, "-y", "-bsp1", "-bso0", *(["-sccUTF-8"] if mdp else [])], cwd=dossier,
            stdin=subprocess.PIPE if mdp else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=erreurs,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

        if mdp:
            with contextlib.suppress(OSError):
                p.stdin.write(f"{mdp}\n{mdp}\n".encode())
                p.stdin.close()

        reel = [0]  # dernier pourcentage donné par 7-Zip

        def suivre():
            reste = b""
            while bloc := p.stdout.read1(256):
                reste += bloc
                if trouves := re.findall(rb"(\d+)%", reste):
                    reel[0] = int(trouves[-1])
                    reste = reste[reste.rfind(b"%") + 1:]

        lecteur = threading.Thread(target=suivre, daemon=True)
        lecteur.start()
        debut, affiche = time.monotonic(), 0
        duree = 2 + taille / 8_000_000  # durée supposée, en secondes
        while True:
            try:
                p.wait(timeout=0.3)
                break
            except subprocess.TimeoutExpired:
                if stop and stop.is_set():
                    p.kill()
                    p.wait()
                    return False
            if pourcent:  # estimation entre deux réponses de 7-Zip, plafonnée à 95 %
                t = time.monotonic() - debut
                affiche = max(affiche, reel[0], 95 * t / (t + duree))
                pourcent(affiche)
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
        creer_dossiers(self.dossier)

    def write(self, copie, nom):
        try:
            cible = os.path.join(self.dossier, nom)
            creer_dossiers(os.path.dirname(cible))
            os.replace(copie, cible)  # déplacement : pas de seconde copie
        except OSError as e:
            raise RuntimeError(T("préparation de l'archive impossible : {e}", e=e)) from e

    def close(self):
        try:
            if not self.stop.is_set():
                taille = sum(os.path.getsize(os.path.join(r, x))
                             for r, _, fs in os.walk(self.dossier) for x in fs)
                lancer_7z(["a", "-t7z", f"-mx={self.niveau}", self.chemin, "*",
                          *(["-p", "-mhe=on"] if MDP else [])],
                          self.dossier, self.stop, self.pourcent, taille, mdp=MDP, signal=self.signal)
        finally:
            effacer(self.dossier)


def effacer_cache(cache, suivi):
    """Efface le cache d'une tâche et le note dans le journal."""
    taille = 0
    for racine, _, fichiers in os.walk(cache):
        for nom in fichiers:
            try:
                taille += os.path.getsize(os.path.join(racine, nom))
            except OSError:
                pass
    effacer(cache)
    if os.path.exists(cache):
        suivi.msg(T('ERREUR : cache non effacé : {v}', v=cache))
    else:
        suivi.msg(T('Cache effacé ({v:.1f} Mo libérés)', v=taille / 1048576))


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
                if quand == "Chaque semaine":
                    quand += T(', le {v}', v=", ".join(T(JOURS[j]) for j in jours_semaine(p)))
                elif quand == "Chaque mois":
                    quand += T(', le {jour}', jour=", ".join(map(str, jours_mois(p))))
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
            creer_dossiers(dossier)
        if cible:
            extraire_tout(origine, dossier, msg, suivi)
        else:
            remettre(origine, msg, suivi)
    except Exception as e:
        suivi.erreur(e)
    for racine, sous, fichiers in os.walk(dossier):
        for nom in sous + fichiers:
            donner(os.path.join(racine, nom))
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
        self.exclus, self.garder = (), 0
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
    creer_dossiers(str(CACHE))
    dossier = tempfile.mkdtemp(dir=CACHE)
    donner(dossier)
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


def mesurer(cle):
    """("taille", source, exclus, ignorés) -> (octets, fichiers) ; ("libre", dossier) -> octets.
    None si l'élément est indisponible."""
    try:
        if cle[0] == "libre":
            return shutil.disk_usage(cle[1]).free if os.path.isdir(cle[1]) else None
        _, source, exclus, ignores = cle
        if not os.path.exists(source):
            return None
        octets = nombre = 0
        for chemin, _ in parcourir(source, lambda e: None, exclus, {cle_chemin(c) for c in ignores}):
            try:
                octets += os.path.getsize(chemin)
                nombre += 1
            except OSError:
                pass
        return octets, nombre
    except OSError:
        return None


class Mesures:
    """Calcule les tailles et l'espace libre en arrière-plan."""

    def __init__(self):
        import queue
        self.valeurs, self.attente, self.nouveau = {}, set(), False
        # deux files : un gros dossier ne retarde pas l'espace libre
        self.files = {genre: queue.Queue() for genre in ("taille", "libre")}
        for file in self.files.values():
            threading.Thread(target=self.boucle, args=(file,), daemon=True).start()

    def demander(self, cle, forcer=False):
        if cle not in self.attente and (forcer or cle not in self.valeurs):
            self.attente.add(cle)
            self.files[cle[0]].put(cle)

    def boucle(self, file):
        while True:
            cle = file.get()
            try:
                self.valeurs[cle] = mesurer(cle)
            except Exception:
                self.valeurs[cle] = None
            self.attente.discard(cle)
            self.nouveau = True


def cle_chemin(chemin):
    return os.path.normcase(os.path.abspath(chemin))


def zips_de(p):
    """Emplacements à compresser : tous, aucun, ou ceux d'une ancienne tâche."""
    if "compression" in p:
        sans = set(p.get("sans_zip", []))
        return [d for d in p["destinations"] if d not in sans] if p["compression"] else []
    return list(p.get("zip", []))


def reglages_de(p, options):
    """Réglages de la tâche et de l'application, transmis au moteur."""
    return {"progression": options.get("progression", False),
            "chemins": p.get("chemin_complet", False),
            "alerte_miroir": options.get("alerte_miroir", False),
            "seuil": options.get("seuil", 1024),
            "differentielle": p.get("differentielle", False), "cycle": p.get("cycle", 7),
            "ignores": list(p.get("ignores", [])),
            "noms": dict(p.get("noms", {})),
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
            copier(src, copie, suivi.suivre_octets())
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
                donner(final)
                suivi.msg(T('Archive créée : ') + final)
                if suivi.differentielle or suivi.chemins:
                    index = ({"base": base[0], "rang": base[2] + 1, "supprimes": plan["supprimes"]}
                             if base else
                             {"fichiers": {n: list(contenu[n][1:]) for n in archive[2]}}
                             if suivi.differentielle else {})
                    if suivi.chemins:
                        index["chemins"] = suivi.chemins
                    ecrire_index(final + ".index.json", index)
                    donner(final + ".index.json")
                if n := purger(dest, propre, suivi.garder):
                    suivi.msg(T('{n} ancienne(s) archive(s) supprimée(s)', n=n))
            except Exception as e:
                suivi.erreur(T('Archive impossible vers {dest} : {e}', dest=dest, e=e))
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
    finally:
        effacer_cache(cache, suivi)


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
            copier(src, dst, suivi.suivre_octets())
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


def sauvegarder(sources, destinations, simulation, stop, msg, zips, nom, exclus=(), garder=0, fmt="7z", niveau=None, reglages=None):
    global MDP
    r = reglages or {}
    NOMS.clear()
    NOMS.update(r.get("noms", {}))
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
    absents = []  # emplacements débranchés
    try:
        msg((T('Simulation') if simulation else T('Début')) + T(' : tâche « {nom} »', nom=nom))
        if simulation:
            suivi.detail = open(SIMULATION, "w", encoding="utf-8", errors="replace")
            donner(SIMULATION)
        zippees, miroirs = [], []
        for dest in destinations:
            if not os.path.isdir(dest):
                absents.append(dest)  # un avertissement, pas une erreur
                msg(T('Disque indisponible : {dest} (non sauvegardé)', dest=dest))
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
            # taille réelle des fichiers, chacun compté une seule fois
            taille = (sum(v[1] + 1 for v in mesure) if miroirs
                      else plan["taille"] if plan and not plan["inutile"] else 0)
            msg(T('Fichiers à sauvegarder : {v:.1f} Mo', v=taille / 1048576))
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
                    donner(liste)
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
        if suivi.detail:
            suivi.detail.close()
            msg(T('Détail de la simulation : {SIMULATION}', SIMULATION=SIMULATION))
        etat = T('Arrêté') if stop.is_set() else T('Fin')
        msg(("compteur", suivi.traites))
        msg(T('{etat} : {erreurs} erreur(s).', etat=etat, erreurs=suivi.erreurs))
        msg(("fin", suivi.erreurs, stop.is_set(), absents,
             bool(absents) and len(absents) == len(destinations)))
        msg(None)
