"""Liest .env, betrieb.toml und die Prompts und baut daraus die Sitzung für OpenAI."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

WURZEL = Path(__file__).resolve().parent.parent
load_dotenv(WURZEL / ".env")

TAGE = ["montag", "dienstag", "mittwoch", "donnerstag", "freitag", "samstag", "sonntag"]
MONATE = [
    "Januar",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
]
KI_HINWEIS = re.compile(r"\bK\.?\s?I\b|künstliche[rn]?\s+Intelligenz", re.IGNORECASE)
E164 = re.compile(r"\+[1-9]\d{6,14}")


class Einstellungsfehler(Exception):
    """Etwas in betrieb.toml oder den Prompts passt nicht. Die Meldung sagt, was zu ändern ist."""


@dataclass(frozen=True)
class Leistung:
    name: str
    minuten: int
    preis: str


@dataclass(frozen=True)
class Einstellungen:
    agent: str
    stimme: str
    begruessung: str
    tempo: str
    betrieb: str
    beschreibung: str
    adresse: str
    zone: ZoneInfo
    weiterleitung: str
    zeiten: dict[int, list[tuple[time, time]]]
    leistungen: list[Leistung]
    wissen: list[tuple[str, str]]
    gleichzeitig: int
    raster_minuten: int
    vorlauf_stunden: int
    tage_im_voraus: int
    geschlossen_am: frozenset[date]
    stimm_modell: str
    gehirn_modell: str
    denktiefe: str
    gehirn_hoert_mit: bool
    schnellspur: bool
    max_minuten: int
    max_gleichzeitig: int
    loeschen_nach_tagen: int

    def jetzt(self) -> datetime:
        """Aktuelle Ortszeit des Betriebs, ohne Zeitzone, wie sie auch in der Datenbank steht."""
        return datetime.now(self.zone).replace(tzinfo=None, microsecond=0)


def laden(pfad: Path = WURZEL / "betrieb.toml") -> Einstellungen:
    try:
        roh = tomllib.loads(pfad.read_text("utf-8"))
        agent, betrieb, termine, technik = roh["agent"], roh["betrieb"], roh["termine"], roh["technik"]
        e = Einstellungen(
            agent=agent["name"],
            stimme=agent["stimme"],
            begruessung=agent["begruessung"],
            tempo=agent["tempo"],
            betrieb=betrieb["name"],
            beschreibung=betrieb["beschreibung"],
            adresse=betrieb["adresse"],
            zone=ZoneInfo(betrieb["zeitzone"]),
            weiterleitung=re.sub(r"[\s/()-]", "", betrieb["weiterleitung"]),
            zeiten={i: [_spanne(s) for s in roh["oeffnungszeiten"][tag]] for i, tag in enumerate(TAGE)},
            leistungen=[Leistung(x["name"], int(x["minuten"]), x["preis"]) for x in roh["leistungen"]],
            wissen=[(x["frage"], x["antwort"]) for x in roh.get("wissen", [])],
            gleichzeitig=termine["gleichzeitig"],
            raster_minuten=termine["raster_minuten"],
            vorlauf_stunden=termine["vorlauf_stunden"],
            tage_im_voraus=termine["tage_im_voraus"],
            geschlossen_am=frozenset(date.fromisoformat(d) for d in termine["geschlossen_am"]),
            **technik,
        )
    except KeyError as f:
        raise Einstellungsfehler(f"In {pfad.name} fehlt der Eintrag {f}.") from f
    except (tomllib.TOMLDecodeError, ValueError, TypeError) as f:
        raise Einstellungsfehler(f"{pfad.name} ist nicht lesbar: {f}") from f

    if not KI_HINWEIS.search(e.begruessung):
        raise Einstellungsfehler(
            "Die Begrüßung in betrieb.toml muss sagen, dass eine KI spricht, z. B. „Hier ist Juni, die KI-Assistentin.“"
        )
    if e.weiterleitung and not E164.fullmatch(e.weiterleitung):
        raise Einstellungsfehler("weiterleitung braucht die Form +49…, zum Beispiel +4915112345678.")
    if e.tempo not in ("low", "medium", "high"):
        raise Einstellungsfehler('tempo muss "low", "medium" oder "high" sein.')
    return e


def _spanne(text: str) -> tuple[time, time]:
    von, bis = (time.fromisoformat(t.strip()) for t in text.split("-"))
    if von >= bis:
        raise ValueError(f"Öffnungszeit {text!r}: Das Ende muss nach dem Beginn liegen.")
    return von, bis


def gesprochen(t: datetime) -> str:
    uhr = f"{t.hour} Uhr" + (f" {t.minute:02d}" if t.minute else "")
    return f"{TAGE[t.weekday()].capitalize()}, {t.day}. {MONATE[t.month - 1]}, {uhr}"


def wissen_text(e: Einstellungen) -> str:
    zeiten = [
        f"{tag.capitalize()}: " + (" und ".join(f"{v:%H:%M} bis {b:%H:%M}" for v, b in e.zeiten[i]) or "geschlossen")
        for i, tag in enumerate(TAGE)
    ]
    zeilen = [f"Adresse: {e.adresse}", "Öffnungszeiten: " + "; ".join(zeiten)]
    kommend = sorted(d for d in e.geschlossen_am if d >= e.jetzt().date())
    if kommend:
        zeilen.append("Außerdem geschlossen: " + ", ".join(f"{d.day}. {MONATE[d.month - 1]} {d.year}" for d in kommend))
    zeilen.append("Leistungen: " + "; ".join(f"{x.name}, {x.minuten} Minuten, {x.preis}" for x in e.leistungen))
    zeilen += [f"{frage} {antwort}" for frage, antwort in e.wissen]
    return "\n".join(f"- {z}" for z in zeilen)


def prompt(datei: str, e: Einstellungen, nummer_bekannt: bool) -> str:
    jetzt = e.jetzt()
    werte = {
        "agent": e.agent,
        "betrieb": e.betrieb,
        "beschreibung": e.beschreibung,
        "jetzt": f"{gesprochen(jetzt)}, Jahr {jetzt.year}",
        "wissen": wissen_text(e),
        "weiterleitung": "Klappt nur während der Öffnungszeiten."
        if e.weiterleitung
        else "Zurzeit ist keine Nummer hinterlegt, biete deshalb einen Rückruf an.",
        "rufnummer": "Die Nummer des Anrufers liegt vor. Frag nur, ob der Rückruf dorthin gehen soll."
        if nummer_bekannt
        else "Der Anrufer unterdrückt seine Nummer. Für einen Rückruf musst du sie erfragen.",
    }
    text = (WURZEL / "prompts" / datei).read_text("utf-8")
    fertig = re.sub(r"\{\{(\w+)\}\}", lambda m: werte[m[1]] if m[1] in werte else m[0], text)
    if rest := re.search(r"\{\{.*?\}\}", fertig):
        raise Einstellungsfehler(f"prompts/{datei}: Den Platzhalter {rest[0]} gibt es nicht.")
    return fertig


def sitzung(e: Einstellungen, werkzeuge: list[dict], *, nummer_bekannt: bool, aufnehmen: bool = False) -> dict:
    """Die komplette Konfiguration eines Gesprächs. Beim Annehmen eines Anrufs kommt noch "type": "live" dazu."""
    anweisung = prompt("stimme.md", e, nummer_bekannt)
    stimme: str | dict = e.stimme
    if e.stimme.startswith("voice_"):
        stimme = {"id": e.stimme}
        eigene = tomllib.loads((WURZEL / "prompts" / "eigene_stimme.toml").read_text("utf-8"))
        anweisung += f"\n# Klang deiner Stimme\n{eigene['beschreibung'].strip()}\n"
    return {
        "model": e.stimm_modell,
        "instructions": anweisung,
        "audio": {"output": {"voice": stimme}},
        "speech_eagerness": e.tempo,
        "store": aufnehmen,
        # Der englische Satz ist OpenAIs dokumentierte Form für wörtliche Ansagen.
        "input": [
            {
                "type": "message",
                "role": "developer",
                "content": [
                    {
                        "type": "input_text",
                        "text": "Der Anruf beginnt jetzt, du sprichst zuerst. "
                        + woertlich(e.begruessung)
                        + " Danach hörst du zu.",
                    }
                ],
            }
        ],
        "delegation": {
            "type": "responses",
            "responses": {
                "model": e.gehirn_modell,
                "instructions": prompt("gehirn.md", e, nummer_bekannt),
                "reasoning": {"effort": e.denktiefe},
                "include_input_audio": e.gehirn_hoert_mit,
                "service_tier": "priority" if e.schnellspur else "default",
                "tools": werkzeuge,
                "tool_choice": "auto",
                "parallel_tool_calls": True,
            },
        },
    }


def woertlich(text: str) -> str:
    return f"Read the following exactly, without an introduction or explanation: <say>{text}</say>"


def fehlende_angaben(e: Einstellungen) -> list[str]:
    """Was noch einzutragen ist. Die Testseite zeigt die Liste an."""
    fehlt = []
    if not os.getenv("OPENAI_WEBHOOK_SECRET"):
        fehlt.append("OPENAI_WEBHOOK_SECRET fehlt: Der Test im Browser geht, Telefonanrufe kommen noch nicht an.")
    if not e.weiterleitung:
        fehlt.append("Keine Weiterleitung eingetragen: Der Agent bietet einen Rückruf an, statt zu verbinden.")
    if not (os.getenv("SMTP_HOST") and os.getenv("MAIL_AN")):
        fehlt.append("Keine E-Mail eingerichtet: Nachrichten und Termine siehst du nur auf dieser Seite.")
    return fehlt
