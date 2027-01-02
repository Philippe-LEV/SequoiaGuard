#!/usr/bin/python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026-2027 Philippe LEVEQUE
"""SequoiaGuard : interface GTK pour GNOME."""
import copy
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import unicodedata
import urllib.request
import re
from datetime import datetime, timedelta
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk

try:  # icône dans la barre supérieure
    gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import AyatanaAppIndicator3 as AppIndicator
except (ImportError, ValueError):
    AppIndicator = None

import moteur
from moteur import T
from moteur import sous_dossiers

VERSION = "1.5.0"
ATTENTE = timedelta(minutes=10)
ICI = Path(__file__).resolve().parent
ICONES = ICI / "icones"
ASSISTANT = ICI / "assistant"
IMAGES = 8

gi.require_version("Secret", "1")
from gi.repository import Secret

SCHEMA = Secret.Schema.new("fr.leveque.SequoiaGuard", Secret.SchemaFlags.NONE,
                           {"cle": Secret.SchemaAttributeType.STRING})


def lire_mdp(p):
    """Mot de passe de la tâche, depuis le trousseau ; "" s'il est introuvable."""
    try:
        return (p.get("cle") and Secret.password_lookup_sync(SCHEMA, {"cle": p["cle"]}, None)) or ""
    except GLib.Error:
        return ""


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


class Administrateur:
    """Assistant lancé une fois par pkexec : un seul mot de passe par session."""

    def __init__(self, recevoir):
        self.pret = False
        self.processus = subprocess.Popen(
            ["pkexec", str(ASSISTANT)], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, text=True)
        threading.Thread(target=self.lire, args=(recevoir,), daemon=True).start()

    def lire(self, recevoir):
        for ligne in self.processus.stdout:
            recevoir(self, json.loads(ligne))
        self.processus.wait()
        recevoir(self, "PERDU")

    def envoyer(self, demande):
        try:
            self.processus.stdin.write(json.dumps(demande) + "\n")
            self.processus.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def fermer(self):
        try:
            self.processus.stdin.close()
        except OSError:
            pass


def bouton(boite, texte, action, fin=False):
    b = Gtk.Button(label=texte)
    b.connect("clicked", lambda *_: action())
    (boite.pack_end if fin else boite.pack_start)(b, False, False, 0)
    return b


def titre(texte):
    e = Gtk.Label(xalign=0)
    e.set_markup(f"<big><b>{GLib.markup_escape_text(texte)}</b></big>")
    e.get_style_context().add_class("sg-titre")
    return e


def vertical(marge=0):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, border_width=marge)


class Fenetre(Gtk.ApplicationWindow):
    def __init__(self, application):
        super().__init__(application=application, title="SequoiaGuard")
        self.set_default_size(920, 720)
        self.set_icon_name("sequoiaguard")
        Gtk.IconTheme.get_default().append_search_path(str(ICONES))
        try:
            self.options = json.loads(moteur.OPTIONS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.options = {}
        premier = "demarrage" not in self.options
        for cle in ("demarrage", "reduire", "manquees", "progression", "alerte_miroir", "maj"):
            self.options.setdefault(cle, True)
        for cle in ("admin", ):
            self.options.setdefault(cle, False)  # décochés par défaut
        self.alerte = False
        documents = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOCUMENTS)
        if documents:
            moteur.DOSSIER_LISTES = Path(documents) / "SequoiaGuard" / "Listes de tâches"
        erreur_liste = None
        try:
            moteur.ouvrir_liste_courante()
        except OSError as e:
            erreur_liste = T('Dossier des listes inutilisable : {e}', e=e)
        self.taches = moteur.charger()
        moteur.nettoyer_cache()
        self.courant = next(iter(self.taches))
        self.messages = queue.Queue()
        self.stop = threading.Event()
        self.en_cours = self.exacte = self.phase_7z = False
        self.tache = None  # nom de la sauvegarde en cours
        self.coches_taches, self.serie, self.bilan = set(), [], None
        self.travail = None  # (op, args) de la demande en cours
        self.admin = None
        self.par_admin = False
        self.image = 0
        self.vu = self.reprise = None
        self.initial = None
        self.indicateur = None

        entete = Gtk.HeaderBar(title="SequoiaGuard", show_close_button=True)
        self.roue = Gtk.Spinner()
        entete.pack_end(self.roue)
        self.set_titlebar(entete)

        racine = Gtk.Box()
        self.add(racine)
        self.pile = Gtk.Stack()
        menu = vertical(6)
        menu.set_border_width(6)
        menu.set_size_request(190, -1)
        bouton(menu, T('Mes tâches'), lambda: self.aller("taches"))
        bouton(menu, T('Nouvelle tâche'), self.nouvelle)
        bouton(menu, T('Ouvrir une liste de tâches'), self.ouvrir_liste)
        bouton(menu, T('Enregistrer la liste'), self.exporter)
        menu.pack_start(Gtk.Separator(), False, False, 4)
        bouton(menu, T('Paramètres'), lambda: self.aller("options"))
        bouton(menu, T('À propos'), self.a_propos, fin=True)
        # affiché seulement quand une nouvelle version existe
        self.bouton_maj = bouton(menu, "", self.ouvrir_maj, fin=True)
        self.bouton_maj.set_no_show_all(True)
        racine.pack_start(menu, False, False, 0)
        zone = vertical(10)
        racine.pack_start(zone, True, True, 0)
        zone.pack_start(self.pile, True, True, 0)

        self.page_taches()
        self.page_edition()
        self.page_options()
        self.connect("window-state-event", self.etat_fenetre)

        self.journal = Gtk.TextView(editable=False, wrap_mode=Gtk.WrapMode.WORD)
        defil = Gtk.ScrolledWindow(min_content_height=90)
        defil.add(self.journal)
        cadre = Gtk.Frame()
        titre = Gtk.Box(spacing=6)
        nom_journal = Gtk.Label(label=T('Journal'))
        nom_journal.get_style_context().add_class("sg-titre")
        titre.pack_start(nom_journal, False, False, 0)
        for texte, action in ((T('Ouvrir'), self.ouvrir_journal), (T('Effacer'), self.effacer_journal)):
            petit = Gtk.Button(label=texte, relief=Gtk.ReliefStyle.NONE)
            petit.connect("clicked", lambda _b, a=action: a())
            titre.pack_start(petit, False, False, 0)
        cadre.set_label_widget(titre)
        cadre.add(defil)
        zone.pack_start(cadre, False, False, 0)
        bas = Gtk.Box(spacing=8)
        self.arret = bouton(bas, T('Arrêter'), self.arreter)
        self.arret.set_sensitive(False)
        self.barre = Gtk.ProgressBar(valign=Gtk.Align.CENTER)
        bas.pack_start(self.barre, True, True, 0)
        self.compteur = Gtk.Label()
        bas.pack_start(self.compteur, False, False, 0)
        zone.pack_start(bas, False, False, 0)

        self.connect("delete-event", self.croix)
        self.journal.get_buffer().create_tag("erreur", foreground="#e01b24")
        self.journal.get_buffer().create_tag("avert", foreground="#b45309")
        self.connect("focus-in-event", lambda *_: setattr(self, "alerte", False))
        self.creer_indicateur()
        self.afficher()
        if erreur_liste:
            self.ecrire(T('ERREUR : ') + erreur_liste)
        self.show_all()
        self.pile.set_visible_child_name("taches")
        if premier:
            self.changer_options()  # crée le lancement au démarrage
        if self.options["admin"]:
            self.demander_admin()
        GLib.timeout_add(100, self.suivre)
        GLib.timeout_add(300, self.surveiller)
        GLib.timeout_add(150, self.animer)
        GLib.timeout_add_seconds(20, self.planifier)
        self.rattrapage(datetime.now())
        if self.options["maj"]:  # laisse le réseau se mettre en place
            GLib.timeout_add_seconds(15, lambda: self.verifier_maj() or False)

    # --- pages ---------------------------------------------------------
    def page_taches(self):
        self.cartes = vertical()
        style = Gtk.CssProvider()
        style.load_from_data(
            b".carte { background-color: @theme_base_color; border: 2px solid @borders;"
            b" border-radius: 8px; padding: 10px; }"
            b".carte.foncee { background-color: mix(@theme_base_color, rgb(46,125,60), 0.10); }"
            b".carte.choisie { background-color: mix(@theme_base_color, rgb(217,119,6), 0.25);"
            b" border: 4px solid #d97706; padding: 8px; }"
            b"checkbutton check:checked, checkbutton check:indeterminate { background-image: none;"
            b" background-color: #24572f; border-color: #24572f; color: white; }"
            b".cadre { border: 2px solid #9bb8a2; border-radius: 12px;"
            b" background-color: mix(@theme_bg_color, rgb(46,125,60), 0.05); }"
            b".cadre viewport { background: transparent; }"
            b"button.sg label { font-weight: bold; }"
            b"button.sg { background-image: none; text-shadow: none; box-shadow: none;"
            b" border-radius: 18px; padding: 6px 14px; }"
            b"button.sg-vert image, button.sg-rouge image { color: white; }"
            b"button.sg-contour image { color: #2f6f43; }"
            b"button.sg-contour:hover { background-color: #e3efe5; }"
            b"button.sg:disabled image { color: #8a908b; }"
            b"button.sg-vert { background-color: #2f6f43; border-color: #24572f; }"
            b"button.sg-vert label { color: white; font-weight: bold; }"
            b"button.sg-vert:hover { background-color: #3a8652; }"
            b"button.sg-rouge { background-color: #b42318; border-color: #8f1c13; }"
            b"button.sg-rouge label { color: white; font-weight: bold; }"
            b"button.sg-rouge:hover { background-color: #d02d20; }"
            b"button.sg-contour { background-color: white; border: 2px solid #2f6f43; }"
            b"button.sg-contour label { color: #2f6f43; font-weight: bold; }"
            b"button.sg:disabled { background-color: #eceeec; border: 1px solid #d3d7d3; }"
            b"button.sg:disabled label { color: #8a908b; }")
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), style, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        reglages = Gtk.Settings.get_default()
        sombre = (reglages.get_property("gtk-application-prefer-dark-theme")
                  or "dark" in (reglages.get_property("gtk-theme-name") or "").lower())
        if not sombre:  # gris-vert doux à la place du blanc ; un thème foncé reste tel quel
            doux = Gtk.CssProvider()
            doux.load_from_data(
                b".doux, .doux stack, .doux viewport, .doux scrolledwindow, .doux notebook,"
                b".doux notebook header, .doux notebook stack { background-color: #dcdfdd; }"
                b".doux entry, .doux textview text, .doux list, .doux spinbutton,"
                b".doux treeview.view { background-color: #eceeec; }"
                b".doux button:not(.sg):not(.flat) { background-image: none; background-color: #e6e9e6; }"
                b".doux button:not(.sg):not(.flat):hover { background-color: #eef0ee; }"
                b".doux button:not(.sg):checked { background-color: #c5cbc6; }"
                b".doux button.sg-contour { background-color: #eceeec; }"
                b".doux button.sg-contour:hover { background-color: #f3f4f3; }"
                b".doux button.sg:disabled { background-color: #d2d5d3; border-color: #bcc3be; }")
            Gtk.StyleContext.add_provider_for_screen(
                Gdk.Screen.get_default(), doux, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
            self.get_style_context().add_class("doux")
        vert = Gtk.CssProvider()  # titres en vert, plus clair sur un thème foncé
        teinte = b"#8fd19e" if sombre else b"#24572f"
        vert.load_from_data(b".sg-titre, frame > label"
                            b" { color: " + teinte + b"; font-weight: bold; }")
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), vert, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2)
        # Liste des tâches : mêmes couleurs en thème clair et foncé (la barre latérale ne change pas)
        css = (b".cadre { background-color: #cdd2ce; }"
               b".cadre scrolledwindow, .cadre viewport { background-color: transparent; }"
               b".cadre .carte { background-color: #eef0ee; border-color: #b3bbb5; }"
               b".cadre .carte.foncee { background-color: #d3ecd8; border-color: #9cc7a6; }"
               b".cadre .carte.choisie { background-color: #fdecc8; border-color: #d97706; }")
        if sombre:  # texte foncé et cases claires, lisibles sur ces fonds
            css += (b".cadre label, .cadre image { color: #1f2622; }"
                    b".cadre .sg-titre { color: #24572f; }"
                    b".cadre checkbutton check:not(:checked) { background-image: none;"
                    b" background-color: white; border-color: #6b7280; }")
        cartes = Gtk.CssProvider()
        cartes.load_from_data(css)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), cartes, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 3)
        defil = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        defil.add(self.cartes)
        entete = Gtk.Box(spacing=16)
        entete.pack_start(titre(T('Mes tâches')), False, False, 0)
        self.recherche = Gtk.SearchEntry(placeholder_text=T('Rechercher…'), width_chars=22,
                                         valign=Gtk.Align.CENTER)
        self.recherche.connect("changed", lambda *_: self.afficher())
        self.recherche.connect("stop-search", lambda *_: self.recherche.set_text(""))  # Échap
        entete.pack_end(self.recherche, False, False, 0)  # tout à droite
        barre = Gtk.Box(spacing=6)
        self.case_tout = Gtk.CheckButton(label=T('Tout'), margin_end=10)
        self.maj_tout = False
        self.case_tout.connect("toggled", lambda *_: None if self.maj_tout else self.basculer_tout())
        barre.pack_start(self.case_tout, False, False, 0)
        self.bouton_aucune = Gtk.Button(label=T('Désélectionner'), sensitive=False)
        self.bouton_aucune.connect("clicked", lambda *_: self.deselectionner())
        for classe in ("sg", "sg-contour"):
            self.bouton_aucune.get_style_context().add_class(classe)
        barre.pack_start(self.bouton_aucune, False, False, 0)
        barre.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL, margin_start=6,
                                       margin_end=6), False, False, 0)
        self.barre_taches = {}
        for action, texte in (("executer", T('Exécuter')), ("restauration", T('Restaurer')),
                              ("modifier", T('Modifier')), ("renommer", T('Renommer')),
                              ("supprimer", T('Effacer'))):
            icone = {"executer": "media-playback-start", "restauration": "edit-undo",
                     "modifier": "document-edit", "renommer": "insert-text",
                     "supprimer": "user-trash"}[action]
            b = Gtk.Button(label=texte, sensitive=False, always_show_image=True,
                           image=Gtk.Image.new_from_icon_name(icone + "-symbolic", Gtk.IconSize.BUTTON))
            b.connect("clicked", lambda _w, a=action: self.agir(a))
            for classe in ("sg", {"supprimer": "sg-rouge", "modifier": "sg-contour",
                                  "renommer": "sg-contour"}.get(action, "sg-vert")):
                b.get_style_context().add_class(classe)
            barre.pack_start(b, False, False, 0)
            self.barre_taches[action] = b
            # largeur fixe : mesurée avec le compteur, en gras (les boutons ne bougent plus)
            b.show_all()
            b.set_label(texte + (" (99)" if action == "executer" else ""))
            b.set_sensitive(True)
            b.set_size_request(b.get_preferred_width()[1], -1)
            b.set_label(texte)
            b.set_sensitive(False)
        self.info_selection = Gtk.Label(xalign=0, wrap=True)
        barre.pack_start(self.info_selection, True, True, 6)
        page = vertical()
        page.pack_start(entete, False, False, 0)
        page.pack_start(barre, False, False, 0)
        cadre = vertical()
        cadre.set_border_width(0)
        cadre.get_style_context().add_class("cadre")
        defil.set_margin_top(10)
        defil.set_margin_bottom(10)
        defil.set_margin_start(10)
        defil.set_margin_end(10)
        cadre.pack_start(defil, True, True, 0)
        page.pack_start(cadre, True, True, 0)
        self.pile.add_titled(page, "taches", T('Mes tâches'))

    def page_edition(self):
        page = vertical()
        self.titre_tache = titre("")
        entete = Gtk.Box(spacing=16)
        entete.pack_start(self.titre_tache, False, False, 0)
        self.enregistre = bouton(entete, T('Enregistrer la tâche'), self.enregistrer_tache)
        self.enregistre.get_style_context().add_class("enregistrer")
        page.pack_start(entete, False, False, 0)
        self.boutons = []
        self.listes = {}
        self.onglets = Gtk.Notebook()
        style = Gtk.CssProvider()
        style.load_from_data(b"notebook header tab { padding-left: 24px; padding-right: 24px; }"
                             b"notebook header tab label { font-weight: normal; }"
                             b"notebook header tab:checked label { font-weight: bold; }"
                             b"button.enregistrer { padding: 6px 16px; font-size: 107%; }"
                             b"button.enregistrer label { font-weight: normal; }"
                             b"button.enregistrer.modifie { background: #c01c28; border-color: #8f1520; }"
                             b"button.enregistrer.modifie label { color: white; text-shadow: none; font-weight: bold; }")
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), style, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        page.pack_start(self.onglets, True, True, 0)
        dossiers = vertical(8)
        self.onglets.append_page(dossiers, Gtk.Label(label=T('Dossiers')))
        for cle, texte in (("sources", T('Dossiers et fichiers à sauvegarder')),
                           ("destinations", T('Emplacements de copie'))):
            cadre = Gtk.Frame(label=texte)
            boite = Gtk.Box(spacing=6, border_width=6)
            cadre.add(boite)
            liste = Gtk.ListBox(selection_mode=Gtk.SelectionMode.MULTIPLE)
            defil = Gtk.ScrolledWindow(min_content_height=70)
            defil.add(liste)
            boite.pack_start(defil, True, True, 0)
            cote = vertical()
            boite.pack_start(cote, False, False, 0)
            if cle == "sources":
                self.boutons.append(self.menu_ajouter(cote))
            else:
                self.boutons.append(bouton(cote, T('Ajouter…'), lambda c=cle: self.ajouter(c)))
            self.boutons.append(bouton(cote, T('Retirer'), lambda c=cle: self.retirer(c)))
            if cle == "sources":
                self.boutons.append(bouton(cote, T('Sous-dossiers…'), self.choisir_sous_dossiers))
            else:
                self.boutons.append(bouton(cote, T('Compresser oui/non'), self.basculer_compression))
            liste.cadre = cadre
            self.listes[cle] = liste
            dossiers.pack_start(cadre, True, True, 0)

        grille = Gtk.Grid(column_spacing=8, row_spacing=6)
        grille.set_border_width(8)
        reglages = Gtk.ScrolledWindow()
        reglages.add(grille)
        self.onglets.append_page(reglages, Gtk.Label(label=T('Réglages')))
        self.freq = Gtk.ComboBoxText()
        for f in moteur.FREQUENCES:
            self.freq.append(f, T(f))
        self.freq.connect("changed", lambda *_: self.choisir_frequence())
        # dates du mois : plusieurs choix possibles
        self.mois = Gtk.Grid(column_spacing=10, no_show_all=True)
        self.cases_mois = [Gtk.CheckButton(label=str(j), visible=True) for j in range(1, 32)]
        for i, c in enumerate(self.cases_mois):
            self.mois.attach(c, i % 11, i // 11, 1, 1)
        self.semaine = Gtk.Box(spacing=8, no_show_all=True)
        self.cases_jours = [Gtk.CheckButton(label=T(j)[:3].capitalize(), visible=True) for j in moteur.JOURS]
        for c in self.cases_jours:
            self.semaine.add(c)
        self.heures = Gtk.MenuButton(label=T('Heures'))
        popover = Gtk.Popover()
        choix = Gtk.Grid(column_spacing=10, border_width=8)
        self.cases = {}
        for i in range(48):
            h = f"{i // 2:02d}:{i % 2 * 30:02d}"
            self.cases[h] = Gtk.CheckButton(label=h)
            self.cases[h].connect("toggled", lambda *_: self.noter_heures())
            choix.attach(self.cases[h], i // 12, i % 12, 1, 1)
        choix.show_all()
        popover.add(choix)
        self.heures.set_popover(popover)
        self.texte_heures = Gtk.Label(xalign=0, wrap=True, max_width_chars=30)
        ligne_frequence = Gtk.Box(spacing=8)
        for w in (self.freq, self.heures, self.texte_heures):
            ligne_frequence.pack_start(w, False, False, 0)
        grille.attach(ligne_frequence, 0, 0, 4, 1)
        grille.attach(self.semaine, 0, 1, 4, 1)
        grille.attach(self.mois, 0, 2, 4, 1)
        grille.set_row_spacing(4)
        self.exclus = Gtk.Entry(hexpand=True, placeholder_text="*.tmp; cache")
        grille.attach(Gtk.Label(label=T('Exclusions'), xalign=0), 0, 3, 1, 1)
        grille.attach(self.exclus, 1, 3, 3, 1)
        self.chemin_complet = Gtk.CheckButton(label=T('Enregistrer le chemin complet (restauration à la même place)'))
        grille.attach(self.chemin_complet, 0, 4, 4, 1)

        grille.attach(Gtk.Separator(margin_top=6, margin_bottom=2), 0, 5, 4, 1)
        entete_compression = Gtk.Label(xalign=0)
        entete_compression.set_markup("<b>Compression</b>")
        entete_compression.get_style_context().add_class("sg-titre")
        grille.attach(entete_compression, 0, 6, 4, 1)
        self.compression = Gtk.CheckButton(label=T('Activer la compression'))
        self.compression.connect("toggled", lambda *_: self.activer_compression())
        grille.attach(self.compression, 0, 7, 4, 1)
        self.format = Gtk.ComboBoxText()
        self.format.append("7z", T('Format 7z (7-Zip)'))
        self.format.append("tar.zst", T('Format tar.zst (rapide)'))
        self.format.append("zip", T('Format ZIP (universel)'))
        self.chiffre = Gtk.CheckButton(label=T('Protéger par mot de passe (7z)'))
        self.changer = Gtk.Button(label=T('Changer le mot de passe…'))
        self.changer.connect("clicked", lambda *_: self.definir_mdp())
        protection = Gtk.Box(spacing=8)
        protection.pack_start(self.chiffre, False, False, 0)
        protection.pack_start(self.changer, False, False, 0)
        grille.attach(protection, 3, 8, 1, 1)
        self.niveau = Gtk.SpinButton.new_with_range(1, 19, 1)
        self.texte_niveau = Gtk.Label(xalign=0)
        self.format.connect("changed", lambda *_: self.choisir_format())
        self.garder = Gtk.SpinButton.new_with_range(0, 999, 1)
        self.complete = Gtk.RadioButton.new_with_label(None, T('Complète'))
        self.differentielle = Gtk.RadioButton.new_with_label_from_widget(self.complete, T('Différentielle'))
        self.differentielle.connect("toggled", lambda *_: self.activer_compression())
        self.cycle = Gtk.SpinButton.new_with_range(1, 99, 1)
        types = Gtk.Box(spacing=12)
        types.pack_start(self.complete, False, False, 0)
        types.pack_start(self.differentielle, False, False, 0)
        self.zone_compression = []
        for ligne, (libelle, champ, suite) in enumerate((
                (T('Format'), self.format, None),
                (T('Niveau de compression'), self.niveau, self.texte_niveau),
                (T('Archives à garder (0 = toutes)'), self.garder, None),
                (T('Type de sauvegarde'), types, None),
                (T('Nouvelle complète après'), self.cycle,
                 Gtk.Label(label=T('différentielles'), xalign=0))), 8):
            etiquette = Gtk.Label(label=libelle, xalign=0, margin_start=24)
            grille.attach(etiquette, 0, ligne, 2, 1)
            grille.attach(champ, 2, ligne, 2 if champ is types else 1, 1)
            self.zone_compression += [etiquette, champ]
            if suite:
                grille.attach(suite, 3, ligne, 1, 1)
                self.zone_compression.append(suite)

        self.titre_reglages = self.onglets.get_tab_label(reglages)
        self.titre_dossiers = self.onglets.get_tab_label(dossiers)

        actions = Gtk.Box(spacing=6)
        self.boutons.append(bouton(
            actions, T('Exécuter'), lambda: self.valider() and self.lancer(False), fin=True))
        self.boutons.append(bouton(
            actions, T('Simuler'), lambda: self.valider() and self.lancer(True), fin=True))
        page.pack_start(actions, False, False, 0)
        self.pile.add_named(page, "edition")

    def page_options(self):
        page = vertical()
        page.pack_start(titre(T('Paramètres')), False, False, 0)
        self.coches = {}
        for cle, texte in (
                ("demarrage", T('Lancement au démarrage, réduit')),
                ("reduire", T('Réduire dans la barre supérieure à la fermeture')),
                ("manquees", T('Exécuter les tâches manquées (10 minutes après le démarrage)')),
                ("admin", T("Lancer en administrateur (mot de passe demandé à l'ouverture)")),
                ("progression", T('Progression exacte (toutes les sauvegardes, mesure les fichiers avant)')),
                ("alerte_miroir", T('Notifier si un miroir dépasse le seuil (toutes les sauvegardes)')),
                ("maj", T('Rechercher les mises à jour au lancement'))):
            c = Gtk.CheckButton(label=texte, active=self.options.get(cle, False))
            c.connect("toggled", lambda *_: self.changer_options())
            page.pack_start(c, False, False, 0)
            self.coches[cle] = c
        rangee = Gtk.Box(spacing=8)
        rangee.pack_start(Gtk.Label(label=T("Langue")), False, False, 0)
        self.langue = Gtk.ComboBoxText()
        for code, nom in moteur.langues().items():
            self.langue.append(code, nom)
        self.langue.set_active_id(moteur.LANGUE)
        self.langue.connect("changed", lambda *_: self.changer_langue())
        rangee.pack_start(self.langue, False, False, 0)
        page.pack_start(rangee, False, False, 0)
        rangee = Gtk.Box(spacing=8, margin_start=24)
        rangee.pack_start(Gtk.Label(label=T('Seuil à ne pas dépasser (Mo)')), False, False, 0)
        self.seuil = Gtk.SpinButton.new_with_range(self.options.get("seuil_min", 1), 100_000_000, 128)
        self.seuil.set_value(self.options.get("seuil", 1024))
        self.seuil.connect("value-changed", lambda *_: self.changer_options())
        rangee.pack_start(self.seuil, False, False, 0)
        page.pack_start(rangee, False, False, 0)
        rangee = Gtk.Box(spacing=8, margin_start=24)
        rangee.pack_start(Gtk.Label(label=T('Valeur minimale du seuil (Mo)')), False, False, 0)
        self.seuil_min = Gtk.SpinButton.new_with_range(1, 100_000_000, 128)
        self.seuil_min.set_value(self.options.get("seuil_min", 1))
        self.seuil_min.connect("value-changed", lambda *_: self.changer_seuil_min())
        rangee.pack_start(self.seuil_min, False, False, 0)
        page.pack_start(rangee, False, False, 0)
        bouton(page, T('Rechercher une mise à jour maintenant'), lambda: self.verifier_maj(True))
        bouton(page, T('Installer la mise à jour du dossier Téléchargements'), self.installer_telechargement)
        bouton(page, T('Désinstaller SequoiaGuard'), self.desinstaller)
        page.pack_start(Gtk.Label(
            label=T('Les sauvegardes programmées ne se lancent que si SequoiaGuard est ouvert ou réduit.'), xalign=0, wrap=True), False, False, 8)
        self.pile.add_titled(page, "options", T('Paramètres'))

    def installer_telechargement(self):
        dossier = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
        dossier = Path(dossier) if dossier else Path.home() / "Téléchargements"
        trouves = []
        for paquet in dossier.glob("*.deb"):
            try:
                champs = subprocess.run(["dpkg-deb", "-f", str(paquet), "Package", "Version"],
                                        capture_output=True, text=True, check=True).stdout
                infos = dict(l.split(": ", 1) for l in champs.splitlines() if ": " in l)
                if infos.get("Package") == "sequoiaguard":
                    trouves.append((version_nombres(infos["Version"]), paquet.stat().st_mtime,
                                    infos["Version"], paquet))
            except (OSError, KeyError, subprocess.CalledProcessError):
                pass  # paquet illisible ou incomplet
        if not trouves:
            self.dialogue(T('Aucun paquet SequoiaGuard dans {dossier}.', dossier=dossier))
            return
        nombres, _date, version, paquet = max(trouves)
        if nombres < version_nombres(VERSION):
            self.dialogue(T('Le paquet trouvé (version {v}) est plus ancien que celui installé.', v=version))
            return
        texte = T('Installer {fichier} (version {v}) puis redémarrer SequoiaGuard ?',
                  fichier=paquet.name, v=version)
        # à la fin, l'application est relancée, que l'installation ait réussi ou non
        self.apres_fermeture(texte, """
if pkexec /usr/bin/apt-get install -y --reinstall "$1"; then
    notify-send --app-name=SequoiaGuard SequoiaGuard "$2"
else
    notify-send --app-name=SequoiaGuard SequoiaGuard "$3"
fi
exec /usr/bin/sequoiaguard
""", [str(paquet), T('Mise à jour installée.'), T('Installation annulée ou échouée.')])

    def desinstaller(self):
        texte = T('Désinstaller SequoiaGuard ? Vos sauvegardes et vos listes de tâches sont conservées.')
        self.apres_fermeture(texte, """
if pkexec /usr/bin/apt-get remove -y sequoiaguard; then
    rm -f "$HOME/.config/autostart/sequoiaguard.desktop"
    notify-send --app-name=SequoiaGuard SequoiaGuard "$1"
else
    notify-send --app-name=SequoiaGuard SequoiaGuard "$2"
    exec /usr/bin/sequoiaguard
fi
""", [T('SequoiaGuard est désinstallé.'), T('Désinstallation annulée ou échouée.')])

    def apres_fermeture(self, question, script, valeurs):
        """Ferme l'application puis exécute le script, qui lui survit."""
        if self.en_cours:
            self.dialogue(T("Attendez la fin de l'opération en cours."), genre=Gtk.MessageType.WARNING)
            return
        if not self.quitter_reglages():
            return
        if self.dialogue(question, Gtk.ButtonsType.OK_CANCEL, Gtk.MessageType.QUESTION) != Gtk.ResponseType.OK:
            return
        attente = f"while kill -0 {os.getpid()} 2>/dev/null; do sleep 0.3; done\n"
        commande = ["sh", "-c", attente + script, "sequoiaguard-maj", *valeurs]
        if shutil.which("systemd-run"):  # hors du groupe de l'application, pour ne pas être arrêté avec elle
            commande = ["systemd-run", "--user", "--scope", "--quiet", "--collect", *commande]
        try:
            subprocess.Popen(commande, start_new_session=True, cwd="/",
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            self.dialogue(str(e), genre=Gtk.MessageType.ERROR)
            return
        self.quitter()

    def verifier_maj(self, manuel=False):
        def chercher():
            try:
                GLib.idle_add(self.resultat_maj, chercher_version(), None, manuel)
            except Exception as e:  # réseau absent, aucune Release…
                GLib.idle_add(self.resultat_maj, None, str(e), manuel)

        threading.Thread(target=chercher, daemon=True).start()

    def resultat_maj(self, version, erreur, manuel):
        if erreur:
            if manuel:
                self.dialogue(T('Recherche de mise à jour impossible : {e}', e=erreur), genre=Gtk.MessageType.ERROR)
        elif version_nombres(version) > version_nombres(VERSION):
            texte = T('Nouvelle version disponible : {v}', v=version)
            self.bouton_maj.set_label(texte)
            self.bouton_maj.show()
            self.notifier(texte)
            if manuel:
                self.dialogue(texte)
        elif manuel:
            self.dialogue(T('SequoiaGuard est à jour.'))
        return False

    def ouvrir_maj(self):
        try:
            Gio.AppInfo.launch_default_for_uri(PAGE_MAJ, None)
        except GLib.Error as e:
            self.dialogue(str(e), genre=Gtk.MessageType.ERROR)

    def a_propos(self):
        d = Gtk.AboutDialog(
            transient_for=self, modal=True, program_name="SequoiaGuard",
            version=VERSION, comments=T("Sauvegarde de dossiers programmable\nAvec l'aide de Claude AI\n\nUtilise 7-Zip © Igor Pavlov, installé avec l'application.\nLicence GNU LGPL (parties BSD, restriction unRAR) :\n/usr/share/doc/7zip/copyright"),
            copyright="© 2026-2027 Philippe LEVEQUE", authors=["Philippe LEVEQUE"],
            license_type=Gtk.License.MIT_X11, logo_icon_name="sequoiaguard")
        d.run()
        d.destroy()

    def ouvrir_liste(self):
        if not self.quitter_reglages():
            return
        if self.en_cours:
            return
        d = Gtk.FileChooserNative.new(
            T('Ouvrir une liste de tâches'), self, Gtk.FileChooserAction.OPEN,
            T('Ouvrir'), T('Annuler'))
        filtre = Gtk.FileFilter()
        filtre.set_name(T('Liste de tâches'))
        filtre.add_pattern("*.json")
        d.add_filter(filtre)
        d.set_current_folder(str(moteur.DOSSIER_LISTES))
        chemin = d.get_filename() if d.run() == Gtk.ResponseType.ACCEPT else None
        d.destroy()
        if not chemin:
            return
        try:
            taches = moteur.lire_liste(chemin)
            moteur.choisir_liste(chemin)
            self.taches, self.courant = taches, next(iter(taches))
            self.enregistrer()
        except (OSError, ValueError) as e:
            self.dialogue(str(e), genre=Gtk.MessageType.ERROR)
            return
        self.afficher()
        self.pile.set_visible_child_name("taches")
        self.ecrire(T('Liste de tâches ouverte : ') + chemin)

    def exporter(self):
        d = Gtk.FileChooserNative.new(
            T('Enregistrer la liste des tâches'), self, Gtk.FileChooserAction.SAVE,
            T('Enregistrer'), T('Annuler'))
        d.set_do_overwrite_confirmation(True)
        d.set_current_folder(str(moteur.DOSSIER_LISTES))
        d.set_current_name(moteur.nom_liste().name)
        chemin = d.get_filename() if d.run() == Gtk.ResponseType.ACCEPT else None
        d.destroy()
        if not chemin:
            return
        try:
            moteur.exporter_taches(self.taches, chemin)
            self.ecrire(T('Liste des tâches enregistrée : ') + chemin)
        except OSError as e:
            self.dialogue(str(e), genre=Gtk.MessageType.ERROR)

    def dialogue(self, texte, boutons=Gtk.ButtonsType.OK, genre=Gtk.MessageType.INFO):
        d = Gtk.MessageDialog(transient_for=self, modal=True, message_type=genre,
                              buttons=boutons, text=texte)
        reponse = d.run()
        d.destroy()
        return reponse

    # --- icône et notifications ----------------------------------------
    def creer_indicateur(self):
        if not AppIndicator:
            return
        self.indicateur = AppIndicator.Indicator.new(
            "sequoiaguard", "sg-repos", AppIndicator.IndicatorCategory.APPLICATION_STATUS)
        self.indicateur.set_icon_theme_path(str(ICONES))
        self.indicateur.set_icon_full("sg-repos", "SequoiaGuard")
        self.indicateur.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        menu = Gtk.Menu()
        for texte, action in ((T('Ouvrir'), self.ouvrir), (T('Quitter'), self.quitter)):
            element = Gtk.MenuItem(label=texte)
            element.connect("activate", lambda _w, a=action: a())
            menu.append(element)
        menu.show_all()
        self.indicateur.set_menu(menu)

    def animer(self):
        if self.en_cours:
            self.image = (self.image + 1) % IMAGES
            nom = f"sg-anim-{self.image}"
            if not self.exacte:
                self.barre.pulse()
        else:
            nom = "sg-rouge" if self.alerte else "sg-repos"
        if self.indicateur and self.indicateur.get_icon() != nom:
            self.indicateur.set_icon_full(nom, "SequoiaGuard")
        return True

    def notifier(self, texte):
        self.ecrire(texte)
        try:
            subprocess.Popen(["notify-send", "--app-name=SequoiaGuard",
                              "--icon=sequoiaguard", "SequoiaGuard", texte])
        except OSError:
            pass

    # --- fenêtre ---------------------------------------------------------
    def ouvrir(self):
        self.alerte = False
        self.show()
        self.present()
        self.vers_taches()

    def vers_taches(self):
        # des réglages non enregistrés restent affichés
        if not self.modifie():
            self.aller("taches")

    def etat_fenetre(self, _fenetre, evenement):
        reduite = Gdk.WindowState.ICONIFIED
        if evenement.changed_mask & reduite and not evenement.new_window_state & reduite:
            self.vers_taches()
        return False

    def croix(self, *_):
        if not self.options.get("reduire"):
            self.quitter()
        elif self.indicateur:
            self.hide()
        else:
            self.iconify()
        return True

    def quitter(self):
        if not self.quitter_reglages():
            return False
        if self.en_cours:
            self.arreter()
            GLib.timeout_add(200, self.quitter)
            return False
        if self.admin:
            self.admin.fermer()
        self.get_application().quit()
        return False

    def fichier_journal(self):
        return moteur.DOSSIER_LISTES.parent / "journal.log"

    def noter_journal(self, texte):
        """Ajoute la ligne au fichier ; au-delà de 1 Mo, une copie précédente est gardée."""
        fichier = self.fichier_journal()
        try:
            fichier.parent.mkdir(parents=True, exist_ok=True)
            if fichier.is_file() and fichier.stat().st_size > 1048576:
                fichier.replace(fichier.with_name("journal.ancien.log"))
            with open(fichier, "a", encoding="utf-8") as f:
                f.write(time.strftime("%d/%m/%Y %H:%M  ") + texte + "\n")
        except OSError:
            pass  # le journal reste affiché à l'écran

    def ouvrir_journal(self):
        fichier = self.fichier_journal()
        try:
            fichier.parent.mkdir(parents=True, exist_ok=True)
            fichier.touch()
            Gio.AppInfo.launch_default_for_uri(fichier.as_uri(), None)
        except (OSError, GLib.Error) as e:
            self.dialogue(T('Impossible d\'ouvrir le journal : {e}', e=e), genre=Gtk.MessageType.WARNING)

    def effacer_journal(self):
        if self.dialogue(T('Effacer le journal, à l\'écran et dans le fichier ?'),
                         Gtk.ButtonsType.YES_NO, Gtk.MessageType.WARNING) != Gtk.ResponseType.YES:
            return
        fichier = self.fichier_journal()
        try:
            for f in (fichier, fichier.with_name("journal.ancien.log")):
                f.unlink(missing_ok=True)
        except OSError as e:
            self.ecrire(T('ERREUR : journal non effacé : {v}', v=e))
            return
        self.journal.get_buffer().set_text("")
        self.alerte = False

    def ecrire(self, texte):
        self.noter_journal(texte)
        tampon = self.journal.get_buffer()
        ligne = time.strftime("%H:%M  ") + texte + "\n"
        if moteur.est_erreur(texte):
            self.alerte = True
            tampon.insert_with_tags_by_name(tampon.get_end_iter(), ligne, "erreur")
        elif moteur.est_avertissement(texte):
            tampon.insert_with_tags_by_name(tampon.get_end_iter(), ligne, "avert")
        else:
            tampon.insert(tampon.get_end_iter(), ligne)
        self.journal.scroll_to_mark(tampon.get_insert(), 0, False, 0, 0)
        tampon.place_cursor(tampon.get_end_iter())

    # --- administrateur ---------------------------------------------------
    def demander_admin(self):
        if self.admin:
            return
        try:
            self.admin = Administrateur(
                lambda source, m: self.messages.put((source, m)))
        except OSError as e:
            self.ecrire(T('Droits administrateur indisponibles : {e}', e=e))

    def changer_seuil_min(self):
        # un seuil trop bas est relevé automatiquement
        self.seuil.set_range(self.seuil_min.get_value_as_int(), 100_000_000)
        self.changer_options()

    def changer_langue(self):
        self.changer_options()
        self.dialogue(T("La nouvelle langue sera appliquée au prochain lancement de SequoiaGuard."))

    def changer_options(self):
        choix = {cle: c.get_active() for cle, c in self.coches.items()}
        choix["seuil"] = self.seuil.get_value_as_int()
        choix["seuil_min"] = self.seuil_min.get_value_as_int()
        choix["langue"] = self.langue.get_active_id() or moteur.LANGUE
        try:
            fichier = Path.home() / ".config/autostart/sequoiaguard.desktop"
            if choix["demarrage"]:
                fichier.parent.mkdir(parents=True, exist_ok=True)
                fichier.write_text(
                    "[Desktop Entry]\nType=Application\nName=SequoiaGuard\n"
                    "Exec=sequoiaguard --reduit\nIcon=sequoiaguard\n", encoding="utf-8")
            elif fichier.exists():
                fichier.unlink()
            moteur.OPTIONS.write_text(json.dumps(choix), encoding="utf-8")
        except OSError as e:
            self.dialogue(str(e), genre=Gtk.MessageType.ERROR)
            return
        self.options = choix
        if choix["admin"]:
            self.demander_admin()
        elif self.admin and not self.en_cours:
            self.admin.fermer()
            self.admin = None

    # --- tâches ------------------------------------------------------------
    @property
    def fiche(self):
        return self.taches[self.courant]

    def enregistrer(self):
        tmp = moteur.CONFIG.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.taches, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, moteur.CONFIG)

    mesures = None  # tailles des sources et espace libre des emplacements

    def cles_tailles(self, p):
        exclus, ignores = tuple(p.get("exclus", [])), tuple(sorted(p.get("ignores", [])))
        return [("taille", source, exclus, ignores) for source in p["sources"]]

    def actualiser_tailles(self, p):
        """Recalcule ; l'ancienne valeur reste affichée en attendant."""
        if self.mesures:
            for cle in self.cles_tailles(p) + [("libre", d) for d in p["destinations"]]:
                self.mesures.demander(cle, True)

    def nombre(self, valeur, decimales=0):
        texte = f"{valeur:,.{decimales}f}".replace(",", " ")
        return texte.replace(".", ",") if moteur.LANGUE.startswith("fr") else texte

    def octets(self, o):
        if o >= 1024 ** 3:
            return T('{v} Go', v=self.nombre(o / 1024 ** 3, 1))
        if o >= 1024 ** 2:
            return T('{v} Mo', v=self.nombre(o / 1024 ** 2, 1))
        return T('{v} Ko', v=self.nombre(o / 1024))

    def detail_taille(self, cle):
        if cle not in self.mesures.valeurs:
            return T('calcul en cours…')
        v = self.mesures.valeurs[cle]
        if v is None:
            return T('indisponible')
        return T('{taille} ({n} fichier(s))', taille=self.octets(v[0]), n=self.nombre(v[1]))

    def total_taches(self, p):
        """(texte du total, octets ou None tant que le calcul n'est pas fini)."""
        cles = self.cles_tailles(p)
        for cle in cles:
            self.mesures.demander(cle)
        if any(cle not in self.mesures.valeurs for cle in cles):
            return T('calcul en cours…'), None
        connues = [self.mesures.valeurs[c] for c in cles if self.mesures.valeurs[c] is not None]
        total = sum(v[0] for v in connues)
        texte = T('{taille} · {n} fichier(s)', taille=self.octets(total), n=self.nombre(sum(v[1] for v in connues)))
        if len(connues) < len(cles):
            texte += T(' · {n} élément(s) indisponible(s)', n=len(cles) - len(connues))
        return texte, total

    def libre(self, dest, total):
        """(texte de l'espace libre, vrai s'il paraît insuffisant)."""
        cle = ("libre", dest)
        self.mesures.demander(cle)
        if cle not in self.mesures.valeurs:
            return T('calcul en cours…'), False
        v = self.mesures.valeurs[cle]
        if v is None:
            return T('indisponible'), False
        return T('libre : {v}', v=self.octets(v)), total is not None and v < total

    def alertes_espace(self, p, total):
        lignes = []
        for dest in p["destinations"]:
            if self.libre(dest, total)[1]:
                lignes.append(T('ATTENTION : espace peut-être insuffisant sur {dest} ({v} libres)',
                                dest=dest, v=self.octets(self.mesures.valeurs[("libre", dest)])))
        return "\n".join(lignes)

    def lignes_listes(self):
        """{liste: (titre, [(texte, en rouge)])} pour les réglages de la tâche."""
        total_texte, total = self.total_taches(self.fiche_mesuree())
        sources = [(f"{base}   —   {self.detail_taille(cle)}", False) for base, cle in
                   zip(self.bases["sources"], self.cles_tailles(self.fiche_mesuree()))]
        destinations = []
        for base, dest in zip(self.bases["destinations"], self.fiche_mesuree()["destinations"]):
            texte, rouge = self.libre(dest, total)
            destinations.append((f"{base}   —   {texte}", rouge))
        return {"sources": (T('Dossiers et fichiers à sauvegarder') + "   —   " + T('Total : ') + total_texte, sources),
                "destinations": (T('Emplacements de copie'), destinations)}

    def suivre_mesures(self):
        if self.mesures.nouveau:
            self.mesures.nouveau = False
            self.maj_tailles()
        return True

    def fiche_mesuree(self):
        return self.fiche

    def maj_tailles(self):
        if self.mesures is None:
            self.mesures = moteur.Mesures()
            GLib.timeout_add(500, self.suivre_mesures)
        for cle, (titre, lignes) in self.lignes_listes().items():
            self.listes[cle].cadre.set_label(titre)
            for rangee, (texte, rouge) in zip(self.listes[cle].get_children(), lignes):
                if rouge:
                    rangee.get_child().set_markup(f"<span foreground='#e01b24'>{GLib.markup_escape_text(texte)}</span>")
                else:
                    rangee.get_child().set_text(texte)
        for nom, (etiquette, alerte) in self.etiquettes.items():
            p = self.taches.get(nom)
            if p:
                texte, total = self.total_taches(p)
                etiquette.set_text(T('Taille : ') + texte)
                avis = self.alertes_espace(p, total)
                alerte.set_markup(f"<span foreground='#e01b24'>{GLib.markup_escape_text(avis)}</span>")
                alerte.set_visible(bool(avis))

    def resume(self, p):
        suite = None
        if p.get("freq", "Manuelle") != "Manuelle":
            suite = moteur.prochaine(p, datetime.now())
        return (T('{v} élément(s), {v2} emplacement(s)\nDernière : {v3} | Prochaine : ', v=len(p['sources']), v2=len(p['destinations']), v3=p.get('resultat', T('jamais')))
                + (suite.strftime("%d/%m/%Y %H:%M") if suite else "manuelle"))

    def texte_recherche(self):
        return self.recherche.get_text()

    def visibles(self):
        """Tâches affichées : celles dont le nom contient le texte recherché."""
        def simple(texte):  # sans majuscules ni accents
            return "".join(c for c in unicodedata.normalize("NFKD", texte.casefold())
                           if not unicodedata.combining(c))
        cherche = simple(self.texte_recherche().strip())
        return [(n, p) for n, p in sorted(self.taches.items(), key=ordre_alpha) if cherche in simple(n)]

    def afficher(self):
        self.titre_tache.set_markup(
            T('<big><b>Tâche : {v}</b></big>', v=GLib.markup_escape_text(self.courant)))
        for cle, liste in self.listes.items():
            for enfant in liste.get_children():
                liste.remove(enfant)
            self.bases = getattr(self, "bases", {})
            self.bases[cle] = []
            for chemin in self.fiche[cle]:
                zippe = cle == "destinations" and chemin in moteur.zips_de(self.fiche)
                if cle == "destinations" and chemin in self.fiche.get("sans_zip", []):
                    chemin = T('[sans compression] ') + chemin
                self.bases[cle].append((f"[{self.fiche.get('format', '7z')}] " if zippe else "") + chemin)
                liste.add(Gtk.Label(label=self.bases[cle][-1], xalign=0))
            liste.show_all()
        self.etiquettes, self.cartes_taches = {}, {}
        for enfant in self.cartes.get_children():
            self.cartes.remove(enfant)
        visibles = self.visibles()
        if not visibles:
            self.cartes.pack_start(Gtk.Label(label=T('Aucune tâche trouvée.'), xalign=0), False, False, 0)
        for rang, (nom, p) in enumerate(visibles):
            coche = Gtk.CheckButton(active=nom in self.coches_taches, sensitive=not self.en_cours)
            libelle = Gtk.Label()
            libelle.set_markup(f"<span size='large' weight='bold'>{GLib.markup_escape_text(nom)}</span>")
            ligne = Gtk.Box(spacing=8)
            libelle.get_style_context().add_class("sg-titre")
            ligne.pack_start(libelle, False, False, 0)
            if p.get("freq", "Manuelle") != "Manuelle":  # tâche programmée : calendrier répété
                repete = Gtk.Image.new_from_icon_name("sg-repete-symbolic", Gtk.IconSize.MENU)
                repete.set_pixel_size(18)
                ligne.pack_start(repete, False, False, 0)
            coche.add(ligne)
            coche.connect("toggled", lambda c, n=nom: self.cocher(n, c.get_active()))
            boite = vertical(8)
            boite.set_border_width(0)
            style = boite.get_style_context()
            style.add_class("carte")
            if rang % 2:
                style.add_class("foncee")
            self.cartes_taches[nom] = (style, coche)
            boite.pack_start(coche, False, False, 0)
            boite.pack_start(Gtk.Label(label=self.resume(p), xalign=0, wrap=True),
                             False, False, 0)
            taille = Gtk.Label(xalign=0, wrap=True)
            alerte = Gtk.Label(xalign=0, wrap=True, no_show_all=True)
            boite.pack_start(taille, False, False, 0)
            boite.pack_start(alerte, False, False, 0)
            self.etiquettes[nom] = (taille, alerte)
            zone = Gtk.EventBox(visible_window=False)  # clic : sélectionner, double-clic : modifier
            zone.add(boite)
            zone.connect("button-press-event", lambda _w, e, n=nom: self.double_clic(e, n))
            self.cartes.pack_start(zone, False, False, 0)
        self.cartes.show_all()
        self.maj_serie()
        self.maj_tailles()

    def noter_heures(self):
        self.texte_heures.set_text(
            "; ".join(h for h, c in self.cases.items() if c.get_active()))

    def activer_compression(self):
        actif = self.compression.get_active()
        for w in self.zone_compression:
            w.set_sensitive(actif)
        self.cycle.set_sensitive(actif and self.differentielle.get_active())
        ok = self.compression.get_active() and self.format.get_active_id() == "7z"
        self.chiffre.set_sensitive(ok)
        self.changer.set_sensitive(ok)

    def saisir_mdp(self, double):
        d = Gtk.Dialog(title="SequoiaGuard", transient_for=self, modal=True)
        d.add_buttons(T('Annuler'), Gtk.ResponseType.CANCEL, "OK", Gtk.ResponseType.OK)
        d.set_default_response(Gtk.ResponseType.OK)
        zone = d.get_content_area()
        zone.add(Gtk.Label(label=T("Mot de passe des archives (oublié, les sauvegardes sont perdues) :") if double else T('Mot de passe de la sauvegarde :'), margin=8))
        champs = [Gtk.Entry(visibility=False, activates_default=True, margin=4)
                  for _ in range(2 if double else 1)]
        for c in champs:
            zone.add(c)
        d.show_all()
        valeurs = [c.get_text() for c in champs] if d.run() == Gtk.ResponseType.OK else []
        d.destroy()
        if not valeurs or not valeurs[0]:
            return ""
        if valeurs[0] != valeurs[-1]:
            self.dialogue(T('Les deux saisies sont différentes.'), genre=Gtk.MessageType.WARNING)
            return ""
        return valeurs[0]

    def definir_mdp(self):
        mdp = self.saisir_mdp(True)
        if not mdp:
            return False
        p = self.fiche
        cle = p.get("cle") or os.urandom(16).hex()
        try:
            Secret.password_store_sync(SCHEMA, {"cle": cle}, Secret.COLLECTION_DEFAULT,
                                       "SequoiaGuard", mdp, None)
        except GLib.Error as e:
            self.dialogue(str(e), genre=Gtk.MessageType.WARNING)
            return False
        p["cle"] = cle
        self.enregistrer()
        return True

    def mdp_pour(self, origine):
        """Mot de passe d'une archive chiffrée ("" sinon), None si abandon."""
        if not (os.path.isfile(origine) and origine.lower().endswith(".7z")
                and moteur.archive_chiffree(origine)):
            return ""
        for p in self.taches.values():
            mdp = lire_mdp(p)
            if mdp and moteur.mot_de_passe_correct(origine, mdp):
                return mdp
        while mdp := self.saisir_mdp(False):
            if moteur.mot_de_passe_correct(origine, mdp):
                return mdp
            self.dialogue(T('Mot de passe incorrect.'), genre=Gtk.MessageType.WARNING)
        return None

    def choisir_format(self):
        mini, maxi, defaut = moteur.NIVEAUX[self.format.get_active_id()]
        self.niveau.set_range(mini, maxi)
        self.activer_compression()
        self.niveau.set_value(defaut)
        self.texte_niveau.set_text(T('{mini} (rapide) à {maxi} (petit), conseillé : {defaut}', mini=mini, maxi=maxi, defaut=defaut))

    def choisir_frequence(self):
        freq = self.freq.get_active_id()
        self.semaine.set_visible(freq == "Chaque semaine")
        self.mois.set_visible(freq == "Chaque mois")

    CLES_DOSSIERS = ("sources", "destinations", "sans_zip", "zip", "ignores", "noms")

    def noter_initial(self):
        """Retient l'état enregistré, pour signaler les changements et pouvoir les abandonner."""
        self.initial = self.etat_reglages()
        self.dossiers_initiaux = {k: copy.deepcopy(self.fiche[k]) for k in self.CLES_DOSSIERS if k in self.fiche}

    def etat_dossiers(self):
        valeurs = [self.fiche.get(k) or None for k in self.CLES_DOSSIERS]
        valeurs[4] = sorted(valeurs[4] or [])
        return json.dumps(valeurs, sort_keys=True)

    def abandonner_dossiers(self):
        for k in self.CLES_DOSSIERS:
            self.fiche.pop(k, None)
        self.fiche.update(copy.deepcopy(self.dossiers_initiaux))
        self.enregistrer()
        self.afficher()

    def etat_reglages(self):
        return (tuple(c.get_active() for c in self.cases_jours), self.freq.get_active_id(), tuple(c.get_active() for c in self.cases_mois), self.texte_heures.get_text(),
                self.exclus.get_text(), self.chemin_complet.get_active(),
                self.compression.get_active(), self.format.get_active_id(), self.niveau.get_text(),
                self.garder.get_text(), self.differentielle.get_active(), self.cycle.get_text(),
                self.chiffre.get_active(), self.etat_dossiers())

    def modifie(self):
        return (self.pile.get_visible_child_name() == "edition" and self.initial is not None
                and self.etat_reglages() != self.initial)

    def surveiller(self):
        change = self.modifie()
        self.enregistre.set_label(("● " if change else "") + T('Enregistrer la tâche'))
        self.enregistre.set_sensitive(not self.en_cours)
        style = self.enregistre.get_style_context()
        (style.add_class if change else style.remove_class)("modifie")
        etat = self.etat_reglages() if change else None
        self.titre_reglages.set_text(T('Réglages *') if change and etat[:-1] != self.initial[:-1]
                                     else T('Réglages'))
        self.titre_dossiers.set_text(T('Dossiers') + (" *" if change and etat[-1] != self.initial[-1] else ""))
        return True

    def quitter_reglages(self):
        """False si l'utilisateur veut rester sur les réglages."""
        if not self.modifie():
            return True
        self.ouvrir()
        d = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                              text=T('Les réglages de la tâche ne sont pas enregistrés.'))
        d.add_buttons(T('Enregistrer'), 1, T('Abandonner'), 2, T('Annuler'), 3)
        choix = d.run()
        d.destroy()
        if choix == 1:
            return bool(self.valider())
        if choix == 2:
            self.abandonner_dossiers()
            self.charger_reglages()
            return True
        return False

    def aller(self, nom):
        if self.quitter_reglages():
            self.pile.set_visible_child_name(nom)

    def modifier(self, nom, onglet=0):
        self.courant = nom
        self.afficher()
        self.charger_reglages()
        self.actualiser_tailles(self.fiche)
        self.onglets.set_current_page(onglet)
        self.pile.set_visible_child_name("edition")

    def charger_reglages(self):
        p = self.fiche
        self.freq.set_active_id(p.get("freq", "Manuelle"))
        dates = moteur.jours_mois(p) if p.get("freq") == "Chaque mois" else [1]
        for j, c in enumerate(self.cases_mois, 1):
            c.set_active(j in dates)
        choisis = moteur.jours_semaine(p) if p.get("freq") == "Chaque semaine" else [0]
        for i, c in enumerate(self.cases_jours):
            c.set_active(i in choisis)
        choisies = moteur.lire_heures(p.get("heure", "12:00"))
        for h, c in self.cases.items():
            c.set_active(h in choisies)
        # conserve aussi les heures hors des demi-heures
        self.texte_heures.set_text("; ".join(choisies))
        self.garder.set_value(p.get("garder", 0))
        self.format.set_active_id(p.get("format", "7z"))
        self.choisir_format()
        self.niveau.set_value(moteur.niveau_valide(self.format.get_active_id(), p.get("niveau")))
        self.exclus.set_text("; ".join(p.get("exclus", [])))
        self.chemin_complet.set_active(p.get("chemin_complet", False))
        self.compression.set_active(p.get("compression", bool(p.get("zip"))))
        (self.differentielle if p.get("differentielle") else self.complete).set_active(True)
        self.cycle.set_value(p.get("cycle", 7))
        self.chiffre.set_active(p.get("chiffre", False))
        self.activer_compression()
        self.noter_initial()

    def valider(self):
        p = self.fiche
        freq, jour = self.freq.get_active_id(), 0
        saisie = self.texte_heures.get_text() or ("12:00" if freq == "Manuelle" else "")
        try:
            heure = "; ".join(moteur.lire_heures(saisie))
        except ValueError:
            self.dialogue(T('Cochez au moins une heure.'), genre=Gtk.MessageType.WARNING)
            return False
        if freq == "Chaque semaine":
            jours = [i for i, c in enumerate(self.cases_jours) if c.get_active()]
            if not jours:
                self.dialogue(T('Cochez au moins un jour.'), genre=Gtk.MessageType.WARNING)
                return False
            jour = jours[0]
        elif freq == "Chaque mois":
            dates = [j for j, c in enumerate(self.cases_mois, 1) if c.get_active()]
            if not dates:
                self.dialogue(T('Cochez au moins un jour.'), genre=Gtk.MessageType.WARNING)
                return False
            jour = dates[0]
        horaire = {"freq": freq, "jour": jour, "heure": heure,
                   "jours": jours if freq == "Chaque semaine" else [],
                   "jours_mois": dates if freq == "Chaque mois" else []}
        # les tâches de la 1.2 n'ont pas « jours_mois » : ne pas les croire modifiées
        avant = dict(p, jours_mois=moteur.jours_mois(p) if p.get("freq") == "Chaque mois" else [])
        if any(avant.get(k) != v for k, v in horaire.items()):
            p["repere"] = datetime.now().isoformat()
        for champ in (self.cycle, self.garder, self.niveau):
            champ.update()  # prend en compte une valeur tapée au clavier
        chiffre = self.chiffre.get_active()
        if (chiffre and self.compression.get_active() and self.format.get_active_id() == "7z"
                and not lire_mdp(p) and not self.definir_mdp()):
            return False
        p["chiffre"] = chiffre
        p.update(chemin_complet=self.chemin_complet.get_active(),
                 compression=self.compression.get_active(),
                 differentielle=self.differentielle.get_active(),
                 cycle=self.cycle.get_value_as_int())
        p.update(horaire, garder=self.garder.get_value_as_int(),
                 format=self.format.get_active_id(),
                 niveau=self.niveau.get_value_as_int(),
                 exclus=[m.strip() for m in self.exclus.get_text().split(";") if m.strip()])
        self.enregistrer()
        self.noter_initial()
        self.afficher()
        return True

    def enregistrer_tache(self):
        if self.valider():
            self.pile.set_visible_child_name("taches")

    def nouvelle(self):
        if self.en_cours:
            return
        if not self.quitter_reglages():
            return
        d = Gtk.Dialog(title=T('Nouvelle tâche'), transient_for=self, modal=True)
        d.set_default_size(450, -1)
        d.add_buttons(T('Annuler'), Gtk.ResponseType.CANCEL, T('Créer'), Gtk.ResponseType.OK)
        d.set_default_response(Gtk.ResponseType.OK)
        saisie = Gtk.Entry(activates_default=True, placeholder_text=T('Nom de la tâche'))
        d.get_content_area().add(saisie)
        d.show_all()
        nom = saisie.get_text().strip() if d.run() == Gtk.ResponseType.OK else ""
        d.destroy()
        if nom:
            self.recherche.set_text("")  # la nouvelle tâche doit être visible
            self.taches.setdefault(nom, {"sources": [], "destinations": []})
            self.enregistrer()
            self.modifier(nom, 1)

    def renommer(self, nom):
        if self.en_cours:
            return
        d = Gtk.Dialog(title=T('Renommer la tâche'), transient_for=self, modal=True)
        d.set_default_size(450, -1)
        d.add_buttons(T('Annuler'), Gtk.ResponseType.CANCEL, T('Renommer'), Gtk.ResponseType.OK)
        d.set_default_response(Gtk.ResponseType.OK)
        saisie = Gtk.Entry(activates_default=True)
        saisie.set_text(nom)
        d.get_content_area().add(saisie)
        d.show_all()
        nouveau = saisie.get_text().strip() if d.run() == Gtk.ResponseType.OK else ""
        d.destroy()
        if not nouveau or nouveau == nom:
            return
        if nouveau in self.taches:
            self.dialogue(T('Une tâche porte déjà ce nom.'), genre=Gtk.MessageType.WARNING)
            return
        # reconstruit le dictionnaire pour garder l'ordre des tâches
        self.taches = {nouveau if k == nom else k: v for k, v in self.taches.items()}
        if self.courant == nom:
            self.courant = nouveau
        if nom in self.coches_taches:
            self.coches_taches.discard(nom)
            self.coches_taches.add(nouveau)
        self.enregistrer()
        self.afficher()

    def supprimer(self, noms):
        if len(noms) == 1:
            question = T('Effacer la tâche « {nom} » ? Vos fichiers ne sont pas touchés.', nom=noms[0])
        else:
            question = T('Effacer les {n} tâches suivantes ? Vos fichiers ne sont pas touchés.\n\n{noms}',
                         n=len(noms), noms="\n".join(noms))
        if self.dialogue(question, Gtk.ButtonsType.YES_NO, Gtk.MessageType.QUESTION) != Gtk.ResponseType.YES:
            return
        for nom in noms:
            del self.taches[nom]
            self.coches_taches.discard(nom)
        if not self.taches:
            self.taches["Ma tâche"] = {"sources": [], "destinations": []}
        if self.courant not in self.taches:
            self.courant = next(iter(self.taches))
        self.enregistrer()
        self.afficher()

    def choisir(self, intitule, depart=None, zip_=False):
        d = Gtk.FileChooserNative.new(
            intitule, self, Gtk.FileChooserAction.OPEN if zip_
            else Gtk.FileChooserAction.SELECT_FOLDER, T('Choisir'), T('Annuler'))
        if depart:
            d.set_current_folder(depart)
        if zip_:
            filtre = Gtk.FileFilter()
            filtre.set_name(T('Archive 7z, tar.zst ou ZIP'))
            filtre.add_pattern("*.7z")
            filtre.add_pattern("*.tar.zst")
            filtre.add_pattern("*.zip")
            d.add_filter(filtre)
        chemin = d.get_filename() if d.run() == Gtk.ResponseType.ACCEPT else None
        d.destroy()
        return chemin

    def menu_ajouter(self, boite):
        menu = Gtk.Menu()
        for texte, action in ((T('Dossier…'), lambda: self.ajouter("sources")),
                              (T('Fichiers…'), self.ajouter_fichiers)):
            ligne = Gtk.MenuItem(label=texte)
            ligne.connect("activate", lambda _w, a=action: a())
            menu.append(ligne)
        menu.show_all()
        b = Gtk.MenuButton(label=T('Ajouter…'), popup=menu)
        boite.pack_start(b, False, False, 0)
        return b

    def ajouter_fichiers(self):
        d = Gtk.FileChooserNative.new(T('Choisir des fichiers'), self, Gtk.FileChooserAction.OPEN,
                                      T('Choisir'), T('Annuler'))
        d.set_select_multiple(True)
        chemins = d.get_filenames() if d.run() == Gtk.ResponseType.ACCEPT else []
        d.destroy()
        for chemin in chemins:
            self.ajouter("sources", chemin)

    def ajouter(self, cle, dossier=None):
        dossier = dossier or self.choisir(T('Choisir un dossier'))
        if not dossier or dossier in self.fiche[cle]:
            return
        autre = "destinations" if cle == "sources" else "sources"
        if any(moteur.contient(dossier, x) or moteur.contient(x, dossier)
               for x in self.fiche[autre]):
            self.dialogue(T("Une source et une destination ne peuvent pas être l'une dans l'autre."), genre=Gtk.MessageType.WARNING)
            return
        if cle == "sources":
            noms = self.fiche.setdefault("noms", {})
            nom = moteur.nom_libre(dossier, self.fiche["sources"], noms)
            if nom is None:
                self.dialogue(T('Une source porte déjà ce nom. Utilisez une autre tâche.'),
                              genre=Gtk.MessageType.WARNING)
                return
            noms.pop(dossier, None)
            if nom:  # même nom final qu'une autre source : on les distingue
                noms[dossier] = nom
                self.ecrire(T('{dossier} : rangé dans la sauvegarde sous « {nom} »',
                              dossier=dossier, nom=nom))
        self.fiche[cle].append(dossier)
        self.enregistrer()
        self.afficher()

    def choisir_sous_dossiers(self):
        dossiers = [s for s in self.fiche["sources"] if not os.path.isfile(s)]
        if not dossiers:
            self.dialogue(T("Ajoutez d'abord un dossier à sauvegarder."))
            return
        ignores = {moteur.cle_chemin(c): c for c in self.fiche.get("ignores", [])}
        # colonnes : coché, nom, chemin, modifiable
        arbre = Gtk.TreeStore(bool, str, str, bool)

        def ajouter(parent, chemin, inclus, racine=False):
            coche = inclus and moteur.cle_chemin(chemin) not in ignores
            ligne = arbre.append(parent, [coche, chemin if racine else os.path.basename(chemin),
                                          chemin, inclus and not racine])
            if sous_dossiers(chemin):
                arbre.append(ligne, [False, "…", "", False])  # chargé à l'ouverture
            return ligne

        def remplir(ligne):
            enfant = arbre.iter_children(ligne)
            if not enfant or arbre[enfant][2]:
                return
            for chemin in sous_dossiers(arbre[ligne][2]):
                ajouter(ligne, chemin, arbre[ligne][0])
            arbre.remove(enfant)

        def recharger(ligne):
            ouverte = vue.row_expanded(arbre.get_path(ligne))
            while enfant := arbre.iter_children(ligne):
                arbre.remove(enfant)
            arbre.append(ligne, [False, "…", "", False])
            remplir(ligne)
            if ouverte:
                vue.expand_row(arbre.get_path(ligne), False)

        def basculer(_rendu, position):
            ligne = arbre.get_iter(position)
            coche, _, chemin, modifiable = arbre[ligne]
            if not modifiable:
                return
            for cle in [k for k, c in ignores.items() if moteur.contient(chemin, c)]:
                del ignores[cle]
            if coche:
                ignores[moteur.cle_chemin(chemin)] = chemin
            arbre[ligne][0] = not coche
            if arbre.iter_has_child(ligne):
                recharger(ligne)

        vue = Gtk.TreeView(model=arbre, headers_visible=False)
        rendu = Gtk.CellRendererToggle()
        rendu.connect("toggled", basculer)
        colonne = Gtk.TreeViewColumn()
        colonne.pack_start(rendu, False)
        colonne.add_attribute(rendu, "active", 0)
        colonne.add_attribute(rendu, "sensitive", 3)
        texte = Gtk.CellRendererText()
        colonne.pack_start(texte, True)
        colonne.add_attribute(texte, "text", 1)
        vue.append_column(colonne)
        vue.connect("test-expand-row", lambda _v, ligne, _p: remplir(ligne))
        for source in dossiers:
            ligne = ajouter(None, source, True, True)
            remplir(ligne)
            vue.expand_row(arbre.get_path(ligne), False)
        d = Gtk.Dialog(title=T('Sous-dossiers à sauvegarder'), transient_for=self, modal=True)
        d.add_buttons(T('Annuler'), Gtk.ResponseType.CANCEL, T('Valider'), Gtk.ResponseType.OK)
        d.set_default_size(520, 420)
        d.set_position(Gtk.WindowPosition.CENTER_ALWAYS)
        defil = Gtk.ScrolledWindow()
        defil.add(vue)
        d.get_content_area().pack_start(defil, True, True, 0)
        d.show_all()
        if d.run() == Gtk.ResponseType.OK:
            self.fiche["ignores"] = sorted(ignores.values())
            self.enregistrer()
        d.destroy()

    def selection(self, cle):
        return [r.get_index() for r in self.listes[cle].get_selected_rows()]

    def basculer_compression(self):
        indices = self.selection("destinations")
        if not indices:
            self.dialogue(T("Sélectionnez d'abord un emplacement de copie."))
            return
        sans = set(self.fiche.get("sans_zip", [])) & set(self.fiche["destinations"])
        sans ^= {self.fiche["destinations"][i] for i in indices}
        self.fiche["sans_zip"] = sorted(sans)
        self.enregistrer()
        self.afficher()

    def retirer(self, cle):
        for i in sorted(self.selection(cle), reverse=True):
            chemin = self.fiche[cle].pop(i)
            if cle == "destinations" and chemin in self.fiche.get("sans_zip", []):
                self.fiche["sans_zip"].remove(chemin)
            if cle == "sources":
                self.fiche.get("noms", {}).pop(chemin, None)
                self.fiche["ignores"] = [c for c in self.fiche.get("ignores", [])
                                         if not moteur.contient(chemin, c)]
            if cle == "destinations" and chemin in self.fiche.get("zip", []):
                self.fiche["zip"].remove(chemin)
        self.enregistrer()
        self.afficher()

    # --- exécution ---------------------------------------------------------
    def restauration(self, nom):
        lignes, absents = moteur.sauvegardes_de(self.taches[nom], nom)
        # une ligne de séparation par emplacement, ses sauvegardes en dessous
        magasin = Gtk.TreeStore(str, str, str, str, str, str)
        for lieu in dict.fromkeys(ligne[4] for ligne in sorted(
                lignes, key=lambda x: self.taches[nom]["destinations"].index(x[4]))):
            titre = magasin.append(None, [lieu, "", "", "", lieu, ""])
            for ligne in lignes:
                if ligne[4] == lieu:
                    magasin.append(titre, list(ligne))
        vue = Gtk.TreeView(model=magasin)
        vue.set_show_expanders(False)
        vue.set_level_indentation(16)

        def separer(_colonne, cellule, modele, iterateur, _donnee=None):
            titre = not modele[iterateur][5]
            if titre:
                fond = "#b7d5c1"
            elif vue.get_selection().iter_is_selected(iterateur):
                fond = "#fdecc8"
            else:
                fond = "#d3ecd8" if modele.get_path(iterateur).get_indices()[-1] % 2 else "#eef0ee"
            cellule.set_property("cell-background", fond)
            cellule.set_property("foreground", "#14281f")
            cellule.set_property("weight", 700 if titre else 400)

        for i, entete in enumerate((T('Emplacement / date'), T('Type'), T('Taille'), T("Dossier d'origine"))):
            cellule = Gtk.CellRendererText()
            colonne = Gtk.TreeViewColumn(entete, cellule, text=i)
            colonne.set_cell_data_func(cellule, separer)
            colonne.set_resizable(True)
            vue.append_column(colonne)
        vue.expand_all()
        # les lignes de séparation ne se sélectionnent pas
        vue.get_selection().set_select_function(lambda _s, _m, chemin, *_: chemin.get_depth() == 2)
        d = Gtk.Dialog(title=T('Restaurer : ') + nom, transient_for=self, modal=True)
        d.add_buttons(T('Parcourir…'), 2, T('Fermer'), Gtk.ResponseType.CANCEL,
                      T('Restaurer cette sauvegarde'), 1)
        d.set_default_size(1000, 500)
        d.set_position(Gtk.WindowPosition.CENTER_ALWAYS)
        defil = Gtk.ScrolledWindow()
        defil.add(vue)
        zone = d.get_content_area()
        zone.pack_start(defil, True, True, 0)
        detail = Gtk.Label(xalign=0, wrap=True, selectable=True)
        zone.pack_start(detail, False, False, 4)

        def decrire(selection):
            modele, choisie = selection.get_selected()
            if choisie:
                detail.set_text(T("Dossier d'origine :\n{v}\nSauvegarde :\n{v2}", v=modele[choisie][3], v2=modele[choisie][5]))

        vue.get_selection().connect("changed", decrire)
        notes = [] if lignes else [T('Aucune sauvegarde de cette tâche trouvée.')]
        if absents:
            notes.append(T('Emplacements absents : ') + " ; ".join(absents))
        if notes:
            zone.pack_start(Gtk.Label(label="\n".join(notes), xalign=0, wrap=True), False, False, 4)
        for titre in magasin:  # sélectionne la sauvegarde la plus récente
            for enfant in titre.iterchildren():
                if enfant[5] == lignes[0][5]:
                    vue.get_selection().select_iter(enfant.iter)
        vue.connect("row-activated", lambda *_: d.response(1))
        d.show_all()
        reponse = d.run()
        modele, choisie = vue.get_selection().get_selected()
        origine = modele[choisie][5] if choisie else None
        depart = modele[choisie][4] if choisie else next(
            (x for x in self.taches[nom]["destinations"] if os.path.isdir(x)), str(Path.home()))
        d.destroy()
        if reponse == 1 and origine:
            self.restaurer_depuis(origine)
        elif reponse == 2:
            self.restaurer_fichier(depart)

    def restaurer_fichier(self, depart):
        origine = self.choisir(T('Sauvegarde à restaurer'), depart, True)
        if origine:
            self.restaurer_depuis(origine)

    def restaurer_depuis(self, origine):
        if self.en_cours:
            return
        mdp = self.mdp_pour(origine)
        if mdp is None or self.en_cours:
            return
        moteur.MDP = mdp
        places = moteur.lire_chemins(origine)
        if places:
            liste = "\n".join(chemin for _, chemin in places)
            reponse = self.dialogue(
                T("Restaurer à l'emplacement d'origine ?\n") + liste + T("\n\nOui : les fichiers différents y sont remplacés par ceux de la sauvegarde, rien n'est supprimé.\nNon : choisir un autre dossier."),
                Gtk.ButtonsType.YES_NO, Gtk.MessageType.WARNING)
            if reponse == Gtk.ResponseType.YES:
                if not self.en_cours:
                    self.demarrer("restaurer", [origine, ""], None,
                                  [origine] + [chemin for _, chemin in places], mdp)
                return
            if reponse != Gtk.ResponseType.NO:
                return
        cible = self.choisir(T('Où restaurer ?'))
        if not cible or self.en_cours:
            return
        if os.path.isdir(origine) and moteur.contient(origine, cible):
            self.dialogue(T('Choisissez un dossier hors de la sauvegarde.'),
                          genre=Gtk.MessageType.WARNING)
            return
        self.demarrer("restaurer", [origine, cible], None, [origine, cible], mdp)

    def cochees(self):
        return [n for n, _ in sorted(self.taches.items(), key=ordre_alpha) if n in self.coches_taches]

    def agir(self, action):
        """Bouton de la barre : agit sur la ou les tâches cochées."""
        noms = self.cochees()
        if self.en_cours or not noms:
            return
        if action == "executer":
            self.executer(noms[0]) if len(noms) == 1 else self.executer_selection()
        elif action == "supprimer":
            self.supprimer(noms)
        elif len(noms) == 1:
            getattr(self, action)(noms[0])

    def basculer_tout(self):
        visibles = {n for n, _ in self.visibles()}
        if visibles <= self.coches_taches:
            self.deselectionner()
        else:
            self.selectionner_tout()

    def cocher(self, nom, actif):
        (self.coches_taches.add if actif else self.coches_taches.discard)(nom)
        self.maj_serie()

    def maj_serie(self):
        self.coches_taches &= set(self.taches)
        n = len(self.coches_taches)
        visibles = {nom for nom, _ in self.visibles()}
        masquees = len(self.coches_taches - visibles)
        tout = bool(visibles) and visibles <= self.coches_taches
        info = (T('{n} sélectionnée(s), dont {m} masquée(s)', n=n, m=masquees) if masquees else "")
        permis = {action: bool(n) and not self.en_cours and (n == 1 or action in ("executer", "supprimer"))
                  for action in self.barre_taches}
        for action, b in self.barre_taches.items():
            b.set_sensitive(permis[action])
        self.barre_taches["executer"].set_label(T('Exécuter') + (f" ({n})" if n > 1 else ""))
        self.bouton_aucune.set_sensitive(bool(n) and not self.en_cours)
        self.maj_tout = True
        self.case_tout.set_active(tout)
        self.case_tout.set_inconsistent(bool(n) and not tout)
        self.case_tout.set_sensitive(bool(visibles) and not self.en_cours)
        self.maj_tout = False
        self.info_selection.set_text(info)
        for nom, (style, coche) in self.cartes_taches.items():
            choisie = nom in self.coches_taches
            (style.add_class if choisie else style.remove_class)("choisie")
            if coche.get_active() != choisie:
                coche.set_active(choisie)

    def double_clic(self, evenement, nom):
        """Un clic coche ou décoche la tâche ; un double-clic l'ouvre."""
        if evenement.button != 1 or self.en_cours:
            return False
        if evenement.type == Gdk.EventType.BUTTON_PRESS:
            self.cocher(nom, nom not in self.coches_taches)
        elif evenement.type == Gdk.EventType._2BUTTON_PRESS:
            self.modifier(nom)  # les deux clics qui précèdent se sont annulés
        return True

    def selectionner_tout(self):
        if self.en_cours or not self.quitter_reglages():
            return
        self.coches_taches |= {n for n, _ in self.visibles()}
        self.pile.set_visible_child_name("taches")
        self.afficher()

    def deselectionner(self):
        self.coches_taches.clear()
        self.afficher()

    lot = None  # série en cours : une seule notification au début et à la fin

    def texte_debut(self, noms):
        if len(noms) == 1:
            return T('Tâche « {nom} » démarrée', nom=noms[0])
        if len(noms) <= 3:
            return T('{n} tâches démarrées : {noms}', n=len(noms), noms=", ".join(noms))
        return T('{n} tâches démarrées', n=len(noms))

    def texte_fin(self, lot):
        noms, erreurs = lot["noms"], lot["erreurs"]
        rates = ", ".join(list(erreurs)[:3]) + (", …" if len(erreurs) > 3 else "")
        if lot["arret"] or lot["finies"] < len(noms):
            if len(noms) == 1:
                texte = T('Tâche « {nom} » arrêtée', nom=noms[0])
            else:
                texte = T('Sauvegarde arrêtée : {f} tâche(s) terminée(s) sur {n}', f=lot["finies"], n=len(noms))
            if erreurs:
                texte += T(', {e} en erreur : {noms}', e=len(erreurs), noms=rates)
        elif len(noms) == 1:
            if erreurs:
                texte = T('Tâche « {nom} » terminée avec {erreurs} erreur(s)', nom=noms[0], erreurs=erreurs[noms[0]])
            else:
                texte = T('Tâche « {nom} » terminée', nom=noms[0])
        elif erreurs:
            texte = T('{n} tâches terminées', n=len(noms)) + T(', {e} en erreur : {noms}', e=len(erreurs), noms=rates)
        elif len(noms) <= 3:
            texte = T('{n} tâches terminées : {noms}', n=len(noms), noms=", ".join(noms))
        else:
            texte = T('{n} tâches terminées', n=len(noms))
        absents = lot.get("absents", {})
        if absents:
            disques = ", ".join(dict.fromkeys(d for liste, _ in absents.values() for d in liste))
            non = [n for n, (_, aucun) in absents.items() if aucun and n not in erreurs]
            if len(noms) == 1 and non and not lot["arret"]:
                texte = T('Tâche « {nom} » non effectuée : disque indisponible ({disques})', nom=noms[0], disques=disques)
            else:
                if non and len(noms) > 1:
                    texte += T(', {c} non effectuée(s)', c=len(non))
                texte += T(' – disque indisponible : {disques}', disques=disques)
        return texte

    def executer_selection(self):
        if self.en_cours or not self.quitter_reglages():
            return
        self.serie = [n for n, _ in sorted(self.taches.items(), key=ordre_alpha) if n in self.coches_taches]
        self.bilan = [0, 0, 0, 0]  # réussies, en erreur, ignorées, non effectuées
        self.aller("taches")
        noms = [n for n in self.serie if self.taches[n]["sources"] and self.taches[n]["destinations"]]
        if noms:
            self.lot = {"noms": noms, "finies": 0, "erreurs": {}, "arret": False}
            self.notifier(self.texte_debut(noms))
        self.suite_serie()

    def suite_serie(self):
        while self.serie and not self.en_cours:
            nom = self.serie.pop(0)
            p = self.taches.get(nom)
            if p and p["sources"] and p["destinations"]:
                p["repere"] = datetime.now().isoformat()
                self.courant = nom
                self.lancer(False, nom)
            else:
                self.bilan[2] += 1
                self.ecrire(T('Tâche incomplète, ignorée : {nom}', nom=nom))
        if self.en_cours:
            return
        ignorees = 0
        if self.bilan:
            ignorees = self.bilan[2]
            self.ecrire(T('Série terminée : {a} réussie(s), {b} en erreur, {c} ignorée(s).',
                          a=self.bilan[0], b=self.bilan[1], c=ignorees))
            if self.bilan[3]:
                self.ecrire(T('{c} tâche(s) non effectuée(s) : disque indisponible', c=self.bilan[3]))
            self.bilan = None
        texte = ""
        if self.lot:
            texte, self.lot = self.texte_fin(self.lot), None
        if ignorees:
            texte += (", " if texte else "") + T('{c} tâche(s) incomplète(s) ignorée(s)', c=ignorees)
        if texte:
            self.notifier(texte)

    def executer(self, nom):
        self.courant = nom
        self.afficher()
        self.lancer(False)

    def lancer(self, simulation, nom=None):
        nom = nom or self.courant
        p = self.taches[nom]
        if self.en_cours:
            return
        if not p["sources"] or not p["destinations"]:
            self.dialogue(T('Ajoutez au moins un dossier et un emplacement.'))
            return
        args = [list(p["sources"]), list(p["destinations"]), simulation,
                moteur.zips_de(p), nom, list(p.get("exclus", [])),
                p.get("garder", 0), p.get("format", "7z"), p.get("niveau"),
                moteur.reglages_de(p, self.options)]
        if args[-1]["chiffre"]:
            args[-1]["mdp"] = lire_mdp(p)
        self.demarrer("sauvegarder", args, None if simulation else nom,
                      p["sources"] + p["destinations"])

    def demarrer(self, op, args, tache, chemins, mdp=""):
        self.tache, self.travail = tache, (op, args, mdp)
        self.stop.clear()
        self.exacte = self.phase_7z = False
        self.barre.set_show_text(False)
        self.compteur.set_text("")
        self.activer(True)
        if tache:
            if self.lot:
                self.ecrire(T('La tâche : "{tache}" a commencé', tache=tache))
            else:
                self.notifier(self.texte_debut([tache]))
        # root n'a pas accès aux montages GVfs (partages réseau, Google Drive…)
        gvfs = any(c.startswith("/run/user/") for c in chemins)
        if self.options["admin"] and gvfs:
            self.ecrire(T('Emplacement réseau : exécution sans droits administrateur.'))
        elif self.options["admin"]:
            self.demander_admin()
            if self.admin and self.admin.envoyer({"op": op, "args": args, "langue": moteur.LANGUE, "mdp": mdp}):
                self.par_admin = True
                if not self.admin.pret:
                    self.ecrire(T('En attente du mot de passe administrateur…'))
                return
        self.executer_ici()

    def executer_ici(self):
        self.par_admin = False
        op, a, moteur.MDP = self.travail
        envoyer = lambda m: self.messages.put((None, m))
        if op == "sauvegarder":
            fonction, args = moteur.sauvegarder, (*a[:3], self.stop, envoyer, *a[3:])
        else:
            fonction, args = moteur.restaurer, (*a, envoyer)
        threading.Thread(target=fonction, args=args, daemon=True).start()

    def arreter(self):
        if self.bilan:
            self.serie, self.bilan = [], None
            self.ecrire(T('Série de tâches interrompue.'))
        self.stop.set()
        if self.par_admin and self.admin:
            if self.admin.pret:
                self.admin.envoyer({"op": "stop"})
            else:  # encore devant la demande de mot de passe
                self.admin.processus.terminate()

    def activer(self, en_cours):
        self.en_cours = en_cours
        for b in self.boutons:
            b.set_sensitive(not en_cours)
        self.arret.set_sensitive(en_cours)
        self.roue.start() if en_cours else self.roue.stop()
        if not en_cours:
            self.exacte = False
            self.barre.set_show_text(False)
            self.barre.set_fraction(0)
        self.afficher()

    def terminer(self, erreurs, arrete, absents=(), aucun=False):
        p = self.taches.get(self.tache)
        if p is None:
            return
        if self.bilan:
            self.bilan[1 if erreurs else 3 if aucun else 0] += 1
            if not erreurs and not arrete and not aucun:  # réussie : on la décoche
                self.coches_taches.discard(self.tache)
        etat = T('arrêtée') if arrete else T('{erreurs} erreur(s)', erreurs=erreurs) if erreurs else T('réussie')
        if absents and not arrete and not erreurs:
            etat = (T('non effectuée : disque indisponible') if aucun
                    else T('réussie ({n} emplacement(s) indisponible(s))', n=len(absents)))
        self.actualiser_tailles(p)
        p["resultat"] = datetime.now().strftime("%d/%m/%Y %H:%M ") + etat
        self.enregistrer()
        seul = {"noms": [self.tache], "finies": 0, "erreurs": {}, "arret": False}
        lot = self.lot or seul
        if arrete:
            lot["arret"] = True
        else:
            lot["finies"] += 1
        if erreurs:
            lot["erreurs"][self.tache] = erreurs
        if absents:
            lot.setdefault("absents", {})[self.tache] = (absents, aucun)
        if self.lot:
            self.ecrire(T('La tâche : "{tache}" {fin}', tache=self.tache,
                          fin=T('a été arrêtée') if arrete else T('est terminée')))
        else:
            self.notifier(self.texte_fin(lot))

    def conclure(self):
        self.par_admin, self.travail = False, None
        self.activer(False)
        if self.bilan or self.lot:
            self.suite_serie()

    def admin_perdu(self):
        pret, self.admin = self.admin.pret, None
        if not (self.par_admin and self.en_cours):
            if not pret:
                self.ecrire(T('Droits administrateur refusés.'))
            return
        if pret:
            self.ecrire(T("ERREUR : l'assistant administrateur s'est arrêté."))
            self.terminer(1, self.stop.is_set())
            self.conclure()
        elif self.stop.is_set():
            self.terminer(0, True)
            self.conclure()
        else:
            self.ecrire(T('Droits administrateur refusés : exécution sans ces droits.'))
            self.executer_ici()

    def suivre(self):
        for _ in range(200):
            try:
                source, m = self.messages.get_nowait()
            except queue.Empty:
                break
            if source is not None and source is not self.admin:
                continue
            if m == "PRET":
                self.admin.pret = True
                self.ecrire(T('Droits administrateur accordés.'))
            elif m == "PERDU":
                self.admin_perdu()
            elif m is None:
                self.conclure()
            elif isinstance(m, str):
                self.ecrire(m)
            elif m[0] == "fin":
                self.terminer(*m[1:])
            elif m[0] == "7z":
                self.phase_7z = m[1] is not None
                if self.phase_7z:
                    self.exacte = False  # la barre va et vient pendant 7-Zip
                    self.barre.set_show_text(False)
                    minutes, secondes = divmod(int(m[1]), 60)
                    self.compteur.set_text(
                        T('Compression 7z… {minutes:02}:{secondes:02}', minutes=minutes, secondes=secondes)
                        + (T(' · 7-Zip : {v} %', v=m[2]) if m[2] else ""))
                else:
                    self.compteur.set_text("")
            elif m[0] == "progres" and self.phase_7z:
                pass
            elif m[0] == "progres":
                self.exacte = True
                self.barre.set_show_text(True)
                self.barre.set_fraction(m[1])
            elif m[0] == "alerte":
                self.alerte = True
                self.notifier(m[1])
            else:
                self.compteur.set_text(T('{v} fichier(s) traité(s)', v=m[1]))
        return True

    def rattrapage(self, maintenant):
        """Au démarrage ou au réveil : les sauvegardes manquées attendent 10 minutes."""
        # plus de 2 minutes entre deux contrôles : le PC était en veille
        if self.vu is None or maintenant - self.vu > timedelta(minutes=2):
            self.reprise = maintenant
            for nom, p in self.taches.items():
                if not moteur.due(p, maintenant):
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
            for nom, p in self.taches.items():
                if (maintenant < self.reprise + ATTENTE
                        and moteur.due(p, self.reprise)):
                    continue
                if moteur.due(p, maintenant):
                    p["repere"] = maintenant.isoformat()
                    self.enregistrer()
                    if p["sources"] and p["destinations"]:
                        self.lancer(False, nom)
                    else:
                        self.notifier(T('La tâche : "{nom}" est incomplète', nom=nom))
                    break
        return True


class Application(Gtk.Application):
    def __init__(self, reduit):
        super().__init__(application_id="fr.leveque.SequoiaGuard",
                         flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.reduit, self.fenetre = reduit, None

    def do_activate(self):
        if self.fenetre:  # deuxième lancement : on affiche la fenêtre
            self.fenetre.ouvrir()
            return
        self.fenetre = Fenetre(self)
        if self.reduit:
            self.fenetre.hide() if self.fenetre.indicateur else self.fenetre.iconify()


if __name__ == "__main__":
    GLib.set_prgname("sequoiaguard")
    sys.exit(Application("--reduit" in sys.argv).run(sys.argv[:1]))
