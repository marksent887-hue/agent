"""Termine, Nachrichten und Anrufliste in einer SQLite-Datei.

Willst du einen anderen Kalender anbinden, ersetze die drei Funktionen freie_termine, buchen und absagen.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

from .einstellungen import Einstellungen, Leistung, gesprochen

TABELLEN = """
CREATE TABLE IF NOT EXISTS termine (
    id INTEGER PRIMARY KEY, beginn TEXT NOT NULL, ende TEXT NOT NULL, leistung TEXT NOT NULL,
    name TEXT NOT NULL, telefon TEXT, erstellt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS nachrichten (
    id INTEGER PRIMARY KEY, zeit TEXT NOT NULL, name TEXT NOT NULL, telefon TEXT, anliegen TEXT NOT NULL,
    dringend INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS anrufe (
    id TEXT PRIMARY KEY, quelle TEXT NOT NULL, nummer TEXT, beginn TEXT NOT NULL, ende TEXT, sekunden INTEGER,
    ki_hinweis_nach_s REAL, aufgenommen INTEGER NOT NULL DEFAULT 0, ergebnis TEXT);
"""


class Speicher:
    def __init__(self, pfad: Path, e: Einstellungen):
        pfad.parent.mkdir(parents=True, exist_ok=True)
        self.e = e
        self.db = sqlite3.connect(pfad, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("PRAGMA journal_mode=WAL;" + TABELLEN)

    def _liste(self, sql: str, *werte) -> list[dict]:
        return [dict(z) for z in self.db.execute(sql, werte)]

    # --- Termine -----------------------------------------------------------

    def leistung(self, name: str) -> Leistung | None:
        return next((x for x in self.e.leistungen if x.name.casefold() == name.strip().casefold()), None)

    def ist_frei(self, leistung: Leistung, beginn: datetime) -> bool:
        ende = beginn + timedelta(minutes=leistung.minuten)
        jetzt = self.e.jetzt()
        if beginn < jetzt + timedelta(hours=self.e.vorlauf_stunden):
            return False
        if (
            beginn.date() > jetzt.date() + timedelta(days=self.e.tage_im_voraus)
            or beginn.date() in self.e.geschlossen_am
        ):
            return False
        if not any(
            v <= beginn.time() and ende <= datetime.combine(beginn.date(), b)
            for v, b in self.e.zeiten[beginn.weekday()]
        ):
            return False
        belegt = self._liste(
            "SELECT beginn, ende FROM termine WHERE beginn < ? AND ende > ?", ende.isoformat(), beginn.isoformat()
        )
        # Die Auslastung ändert sich nur, wenn ein Termin beginnt. Es reicht, diese Zeitpunkte zu prüfen.
        zeitpunkte = [beginn.isoformat()] + [t["beginn"] for t in belegt if t["beginn"] > beginn.isoformat()]
        return all(sum(t["beginn"] <= z < t["ende"] for t in belegt) < self.e.gleichzeitig for z in zeitpunkte)

    def freie_termine(self, leistung: Leistung, ab: date, wunschzeit: str | None, anzahl: int = 6) -> list[datetime]:
        """Freie Zeiten ab einem Tag, höchstens drei pro Tag. Mit Wunschzeit kommen die nächstgelegenen zuerst."""
        ab = max(ab, self.e.jetzt().date())
        gefunden: list[datetime] = []
        for versatz in range(self.e.tage_im_voraus + 1):
            tag = ab + timedelta(days=versatz)
            frei = []
            for von, bis in self.e.zeiten[tag.weekday()]:
                t = datetime.combine(tag, von)
                while t + timedelta(minutes=leistung.minuten) <= datetime.combine(tag, bis):
                    if self.ist_frei(leistung, t):
                        frei.append(t)
                    t += timedelta(minutes=self.e.raster_minuten)
            if wunschzeit:
                ziel = datetime.fromisoformat(f"{tag}T{wunschzeit}")
                frei.sort(key=lambda t: abs(t - ziel))
                auswahl = frei[:3]
            else:  # über den Tag verteilt: früh, Mitte, spät
                auswahl = list(dict.fromkeys([frei[0], frei[len(frei) // 2], frei[-1]])) if frei else []
            gefunden += auswahl
            if len(gefunden) >= anzahl:
                break
        return gefunden[:anzahl]

    def buchen(self, leistung: Leistung, beginn: datetime, name: str, telefon: str | None) -> str:
        """Gibt "gebucht", "schon_gebucht" oder "belegt" zurück."""
        doppelt = self._liste(
            "SELECT id FROM termine WHERE beginn = ? AND leistung = ? AND name = ? COLLATE NOCASE",
            beginn.isoformat(),
            leistung.name,
            name.strip(),
        )
        if doppelt:
            return "schon_gebucht"
        if not self.ist_frei(leistung, beginn):
            return "belegt"
        ende = beginn + timedelta(minutes=leistung.minuten)
        self.db.execute(
            "INSERT INTO termine (beginn, ende, leistung, name, telefon, erstellt) VALUES (?, ?, ?, ?, ?, ?)",
            (beginn.isoformat(), ende.isoformat(), leistung.name, name.strip(), telefon, self.e.jetzt().isoformat()),
        )
        return "gebucht"

    def absagen(self, name: str, beginn: datetime) -> dict | None:
        """Löscht nur, wenn Uhrzeit und ein Namensteil passen. So kann niemand fremde Termine ausfragen."""
        gesucht = _namensteile(name)
        for t in self._liste("SELECT * FROM termine WHERE beginn = ?", beginn.isoformat()):
            if gesucht & _namensteile(t["name"]):
                self.db.execute("DELETE FROM termine WHERE id = ?", (t["id"],))
                return t
        return None

    # --- Nachrichten und Anrufe -------------------------------------------

    def nachricht(self, name: str, telefon: str | None, anliegen: str, dringend: bool) -> None:
        self.db.execute(
            "INSERT INTO nachrichten (zeit, name, telefon, anliegen, dringend) VALUES (?, ?, ?, ?, ?)",
            (self.e.jetzt().isoformat(), name, telefon, anliegen, int(dringend)),
        )

    def anruf_beginnt(self, id: str, quelle: str, nummer: str | None = None, aufgenommen: bool = False) -> bool:
        """False, wenn der Anruf schon bekannt ist. OpenAI kann denselben Anruf mehrfach melden."""
        return (
            self.db.execute(
                "INSERT OR IGNORE INTO anrufe (id, quelle, nummer, beginn, aufgenommen) VALUES (?, ?, ?, ?, ?)",
                (id, quelle, nummer, self.e.jetzt().isoformat(), int(aufgenommen)),
            ).rowcount
            == 1
        )

    def hinweis_gegeben(self, id: str, nach_s: float) -> None:
        self.db.execute("UPDATE anrufe SET ki_hinweis_nach_s = ? WHERE id = ?", (nach_s, id))

    def anruf_endet(self, id: str, sekunden: int | None, ergebnis: str) -> None:
        self.db.execute(
            "UPDATE anrufe SET ende = ?, sekunden = ?, ergebnis = ? WHERE id = ?",
            (self.e.jetzt().isoformat(), sekunden, ergebnis, id),
        )

    def offene_anrufe(self) -> list[dict]:
        """Gespräche, die beim letzten Beenden des Servers noch liefen. OpenAI trennt nach zwei Stunden."""
        grenze = (self.e.jetzt() - timedelta(hours=2)).isoformat()
        return self._liste("SELECT * FROM anrufe WHERE ende IS NULL AND beginn > ?", grenze)

    def stand(self) -> dict:
        return {
            "termine": [
                t | {"gesprochen": gesprochen(datetime.fromisoformat(t["beginn"]))}
                for t in self._liste(
                    "SELECT * FROM termine WHERE ende >= ? ORDER BY beginn LIMIT 50", self.e.jetzt().isoformat()
                )
            ],
            "nachrichten": self._liste("SELECT * FROM nachrichten ORDER BY id DESC LIMIT 50"),
            "anrufe": self._liste("SELECT * FROM anrufe ORDER BY beginn DESC LIMIT 50"),
        }

    def loeschen(self, liste: str, id: int) -> None:
        tabelle = {"termine": "termine", "nachrichten": "nachrichten"}[liste]
        self.db.execute(f"DELETE FROM {tabelle} WHERE id = ?", (id,))

    def aufraeumen(self) -> None:
        grenze = (self.e.jetzt() - timedelta(days=self.e.loeschen_nach_tagen)).isoformat()
        self.db.execute("DELETE FROM termine WHERE ende < ?", (grenze,))
        self.db.execute("DELETE FROM nachrichten WHERE zeit < ?", (grenze,))
        self.db.execute("DELETE FROM anrufe WHERE beginn < ?", (grenze,))


def _namensteile(name: str) -> set[str]:
    return set(re.findall(r"\w{2,}", name.casefold())) - {
        "herr",
        "frau",
        "doktor",
        "dr",
        "von",
        "van",
        "der",
        "de",
        "zu",
    }
