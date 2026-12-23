"""Was der Agent im Hintergrund tun kann. Astra wählt das Werkzeug, dieser Code prüft und führt aus."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import smtplib
import ssl
from datetime import date, datetime
from email.message import EmailMessage

from .einstellungen import Einstellungen, gesprochen
from .speicher import Speicher

log = logging.getLogger("agent")
HOECHSTENS_TERMINE = 4  # pro Anruf


def _funktion(name: str, zweck: str, /, **felder: dict) -> dict:
    return {
        "type": "function",
        "name": name,
        "description": zweck,
        "strict": True,
        "parameters": {"type": "object", "properties": felder, "required": list(felder), "additionalProperties": False},
    }


def _text(zweck: str) -> dict:
    return {"type": "string", "description": zweck}


def _optional(zweck: str) -> dict:
    return {"type": ["string", "null"], "description": zweck}


def definitionen(e: Einstellungen) -> list[dict]:
    leistung = {"type": "string", "enum": [x.name for x in e.leistungen]}
    beginn = _text("Ortszeit im Format JJJJ-MM-TTTHH:MM, genau wie von freie_termine geliefert")
    telefon = _optional("Rückrufnummer. null = die Nummer, von der gerade angerufen wird")
    return [
        _funktion(
            "freie_termine",
            "Sucht freie Zeiten ab einem Tag.",
            leistung=leistung,
            ab_datum=_text("Erster möglicher Tag, JJJJ-MM-TT"),
            wunschzeit=_optional("Gewünschte Uhrzeit HH:MM, sonst null"),
        ),
        _funktion(
            "termin_buchen",
            "Bucht einen Termin, den der Anrufer ausdrücklich bestätigt hat.",
            leistung=leistung,
            beginn=beginn,
            name=_text("Vor- und Nachname, soweit genannt"),
            telefon=telefon,
            bestaetigt={
                "type": "boolean",
                "description": "true nur, wenn der Anrufer Leistung, Zeit und Name bejaht hat",
            },
        ),
        _funktion(
            "termin_absagen",
            "Sagt einen bestehenden Termin ab.",
            name=_text("Name, auf den der Termin läuft"),
            beginn=beginn,
        ),
        _funktion(
            "nachricht_aufnehmen",
            "Notiert eine Nachricht oder einen Rückrufwunsch für das Team.",
            name=_text("Name des Anrufers"),
            anliegen=_text("Das Anliegen in ein bis drei Sätzen"),
            telefon=telefon,
            dringend={"type": "boolean"},
        ),
        _funktion(
            "an_mensch_verbinden",
            "Gibt den Anruf an einen Menschen im Betrieb weiter.",
            grund=_text("Worum es geht, in wenigen Worten"),
        ),
        _funktion("gespraech_beenden", "Legt auf, sobald der letzte Satz gesprochen ist."),
    ]


class Werkzeuge:
    """Gehört zu genau einem Anruf. Verbinden und Auflegen übernimmt das Gespräch selbst."""

    def __init__(self, e: Einstellungen, speicher: Speicher, anrufer: str | None, gespraech):
        self.e, self.speicher, self.anrufer, self.gespraech = e, speicher, anrufer, gespraech
        self.gebucht = 0

    async def ausfuehren(self, name: str, argumente: str) -> dict | None:
        """Gibt das Ergebnis für Astra zurück, oder None, wenn aufgelegt wurde."""
        try:
            funktion = {d["name"]: getattr(self, d["name"]) for d in definitionen(self.e)}[name]
            async with asyncio.timeout(30):
                ergebnis = funktion(**json.loads(argumente or "{}"))
                ergebnis = await ergebnis if inspect.isawaitable(ergebnis) else ergebnis
        except (KeyError, TypeError, ValueError) as f:
            log.warning("Werkzeug %s mit unbrauchbaren Angaben: %s", name, f)
            return {
                "status": "fehler",
                "hinweis": "Die Angaben waren unvollständig oder falsch. Frag nach und versuch es noch einmal.",
            }
        except Exception:  # der Agent braucht immer ein Ergebnis, sonst wartet er stumm
            log.exception("Werkzeug %s ist ausgefallen", name)
            return {
                "status": "fehler",
                "hinweis": "Das System antwortet gerade nicht. Biete an, eine Nachricht aufzunehmen.",
            }
        log.info("Werkzeug %s: %s", name, (ergebnis or {}).get("status", "erledigt"))
        return ergebnis

    def freie_termine(self, leistung: str, ab_datum: str, wunschzeit: str | None) -> dict:
        ab = date.fromisoformat(ab_datum)
        frei = self.speicher.freie_termine(self._leistung(leistung), ab, wunschzeit)
        ergebnis = {"frei": [{"beginn": t.isoformat(timespec="minutes"), "gesprochen": gesprochen(t)} for t in frei]}
        if not frei:
            ergebnis["hinweis"] = f"In den nächsten {self.e.tage_im_voraus} Tagen ist nichts frei."
        elif frei[0].date() > ab:
            ergebnis["hinweis"] = "Am gewünschten Tag ist nichts frei. Das sind die nächsten Zeiten."
        return ergebnis

    def termin_buchen(self, leistung: str, beginn: str, name: str, telefon: str | None, bestaetigt: bool) -> dict:
        if not bestaetigt:
            return {
                "status": "nicht_gebucht",
                "hinweis": "Fass Leistung, Tag, Uhrzeit und Name zusammen und hol erst ein Ja.",
            }
        art, zeit = self._leistung(leistung), self._zeit(beginn)
        if self.gebucht >= HOECHSTENS_TERMINE:  # damit niemand den Kalender aus Spaß vollbucht
            return {
                "status": "nicht_gebucht",
                "hinweis": "Mehr Termine gehen pro Anruf nicht. Nimm den Rest als Nachricht auf.",
            }
        status = self.speicher.buchen(art, zeit, name, telefon or self.anrufer)
        if status == "belegt":
            andere = self.freie_termine(leistung, zeit.date().isoformat(), f"{zeit:%H:%M}")
            return {"status": "nicht_gebucht", "hinweis": "Diese Zeit ist nicht frei."} | {"frei": andere["frei"][:3]}
        if status == "gebucht":
            self.gebucht += 1
            melden(
                f"Neuer Termin: {name}, {gesprochen(zeit)}",
                f"{art.name}\n{gesprochen(zeit)}\n{name}\nTelefon: {telefon or self.anrufer or 'nicht angegeben'}",
            )
        return {"status": "gebucht", "gesprochen": gesprochen(zeit), "leistung": art.name, "name": name}

    def termin_absagen(self, name: str, beginn: str) -> dict:
        termin = self.speicher.absagen(name, self._zeit(beginn))
        if not termin:
            return {"status": "nicht_gefunden"}
        melden(f"Abgesagt: {termin['name']}, {gesprochen(self._zeit(beginn))}", termin["leistung"])
        return {"status": "abgesagt", "gesprochen": gesprochen(self._zeit(beginn))}

    def nachricht_aufnehmen(self, name: str, anliegen: str, telefon: str | None, dringend: bool) -> dict:
        nummer = telefon or self.anrufer
        self.speicher.nachricht(name, nummer, anliegen, dringend)
        melden(
            f"{'Dringend: ' if dringend else ''}Nachricht von {name}",
            f"{anliegen}\n\nTelefon: {nummer or 'nicht angegeben'}",
        )
        return {"status": "notiert", "rueckrufnummer_vorhanden": bool(nummer)}

    async def an_mensch_verbinden(self, grund: str) -> dict:
        if not self.e.weiterleitung:
            return {"status": "niemand_erreichbar", "hinweis": "Biete einen Rückruf an."}
        jetzt = self.e.jetzt()
        offen = jetzt.date() not in self.e.geschlossen_am and any(
            v <= jetzt.time() < b for v, b in self.e.zeiten[jetzt.weekday()]
        )
        if not offen:
            return {"status": "niemand_erreichbar", "hinweis": "Gerade ist geschlossen. Biete einen Rückruf an."}
        return await self.gespraech.verbinden()

    async def gespraech_beenden(self) -> dict | None:
        return await self.gespraech.beenden()

    def _leistung(self, name: str):
        if not (treffer := self.speicher.leistung(name)):
            raise ValueError(f"unbekannte Leistung {name!r}")
        return treffer

    def _zeit(self, text: str) -> datetime:
        zeit = datetime.fromisoformat(text)
        return zeit.astimezone(self.e.zone).replace(tzinfo=None) if zeit.tzinfo else zeit


_mails: set[asyncio.Task] = set()


def melden(betreff: str, text: str) -> None:
    """Schickt eine E-Mail, ohne das Gespräch aufzuhalten. Ohne SMTP-Angaben passiert nichts."""
    if os.getenv("SMTP_HOST") and os.getenv("MAIL_AN"):
        aufgabe = asyncio.create_task(asyncio.to_thread(_mail, betreff, text))
        _mails.add(aufgabe)
        aufgabe.add_done_callback(_mails.discard)


def _mail(betreff: str, text: str) -> None:
    mail = EmailMessage()
    mail["Subject"] = " ".join(betreff.split())
    mail["From"] = os.getenv("SMTP_BENUTZER") or os.environ["MAIL_AN"]
    mail["To"] = os.environ["MAIL_AN"]
    mail.set_content(text)
    host, port, tls = os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT") or 587), ssl.create_default_context()
    try:
        with (
            smtplib.SMTP_SSL(host, port, timeout=20, context=tls)
            if port == 465
            else smtplib.SMTP(host, port, timeout=20)
        ) as server:
            if port != 465:
                server.starttls(context=tls)
            if os.getenv("SMTP_BENUTZER"):
                server.login(os.environ["SMTP_BENUTZER"], os.getenv("SMTP_PASSWORT", ""))
            server.send_message(mail)
    except (OSError, smtplib.SMTPException):
        log.exception("E-Mail „%s“ ging nicht raus. Der Eintrag steht trotzdem auf der Seite.", betreff)
