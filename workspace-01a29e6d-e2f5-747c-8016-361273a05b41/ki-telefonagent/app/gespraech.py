"""Ein laufendes Gespräch. Der Ton fließt direkt zwischen Telefon und OpenAI; dieser Code ist nebenbei
zugeschaltet ("Sideband"): Er führt Werkzeuge aus, verbindet, legt auf und achtet auf den KI-Hinweis.

Was gesprochen wird, bleibt nur während des Gesprächs im Arbeitsspeicher und wird nicht gespeichert.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections import deque
from time import monotonic

from openai import APIError, AsyncOpenAI, OpenAIError
from websockets.exceptions import ConnectionClosed, WebSocketException

from .einstellungen import KI_HINWEIS, Einstellungen
from .speicher import Speicher
from .werkzeuge import Werkzeuge

log = logging.getLogger("agent")

HOERBAR = 600  # Ausschlag im Ton des Agenten, ab dem er wirklich spricht (von 32768)
HINWEIS_FRIST = 6  # Sekunden je Versuch, in denen der KI-Hinweis fallen muss
STILLE = 40  # Sekunden ohne ein Wort, bis der Agent nachfragt
ANTWORT_FRIST = 20  # Sekunden, die er danach auf eine Antwort wartet
SATZENDE = 1.2  # Sekunden Ruhe, nach denen ein Satz als beendet gilt

ENDE = {
    "remote_hangup": "Anrufer hat aufgelegt",
    "close_requested": "Beendet",
    "expired": "Höchstdauer von OpenAI erreicht",
    "content": "Vom Sicherheitsfilter beendet",
    "connection_lost": "Leitung abgebrochen",
}


class Gespraech:
    def __init__(
        self,
        client: AsyncOpenAI,
        e: Einstellungen,
        speicher: Speicher,
        id: str,
        *,
        telefon: bool,
        anrufer: str | None = None,
        hinweis_nach_s: float | None = None,
    ):
        self.client, self.e, self.speicher, self.id = client, e, speicher, id
        self.telefon = telefon  # False = Testgespräch im Browser
        self.leitung = None
        self.werkzeuge = Werkzeuge(e, speicher, anrufer, self)
        self.hinweis_nach_s = hinweis_nach_s
        self.beginn = self.agent_zuletzt = self.anrufer_zuletzt = monotonic()
        self.agent_text = ""
        self.anrufer_worte: list[tuple[int, str]] = []  # (Millisekunde im Gespräch, Text)
        self.auftrag_seit: dict[str, int] = {}  # wann die Stimme welchen Auftrag an Astra gegeben hat
        self.abschied_seit = self.gehoert_bis = 0
        self.gesehen: deque[str] = deque(maxlen=2000)
        self.wartend: list[dict] = []  # Werkzeugaufrufe, deren Antwort noch nicht abgeschlossen ist
        self.in_arbeit = 0
        self.aufgaben: set[asyncio.Task] = set()
        self.grund = ""  # gesetzt, wenn dieser Code das Gespräch beendet
        self.ergebnis = "Verbindung zu OpenAI abgebrochen"
        self.sekunden: int | None = None
        self.laeuft_weiter = False

    async def fuehren(self) -> None:
        """Läuft, bis das Gespräch zu Ende ist."""
        try:
            if not await self._zuschalten():
                self.ergebnis = "Server konnte sich nicht zuschalten"
                await self.auflegen()  # ohne Aufsicht und Werkzeuge läuft kein Gespräch
                return
            self._starten(self._ki_hinweis_sichern())
            self._starten(self._stille_und_dauer())
            async for ereignis in self.leitung:
                ereignis = ereignis if isinstance(ereignis, dict) else ereignis.to_dict()
                try:
                    self._verarbeiten(ereignis)
                except (KeyError, TypeError, ValueError):
                    log.exception("Gespräch %s: unerwartete Form von %s", self.id, ereignis.get("type"))
                if ereignis.get("type") == "session.closed":
                    break
        except ConnectionClosed as f:
            log.warning("Gespräch %s: Verbindung zu OpenAI verloren (%s)", self.id, f)
            await self.auflegen()
        except asyncio.CancelledError:
            self.laeuft_weiter = True  # nur dieser Server startet neu, das Gespräch läuft bei OpenAI weiter
            raise
        finally:
            for aufgabe in list(self.aufgaben):
                aufgabe.cancel()
            if not self.laeuft_weiter:
                self.speicher.anruf_endet(self.id, self.sekunden, self.grund or self.ergebnis)
            if self.leitung:
                await self.leitung.close()

    async def _zuschalten(self) -> bool:
        for versuch in range(5):
            try:
                self.leitung = await self.client.live.sideband.connect(
                    session_id=self.id, on_reconnecting=lambda _: None
                ).enter()
                return True
            except (WebSocketException, OSError, OpenAIError) as f:
                log.warning("Zuschalten zu %s, Versuch %d: %s", self.id, versuch + 1, f)
                await asyncio.sleep(0.25 * 2**versuch)
        return False

    # --- Was OpenAI meldet ---------------------------------------------------

    def _verarbeiten(self, ereignis: dict) -> None:
        # Beim Zuschalten kommen die letzten drei Sekunden noch einmal. Nichts doppelt ausführen.
        if kennung := ereignis.get("event_id"):
            if kennung in self.gesehen:
                return
            self.gesehen.append(kennung)

        match ereignis["type"]:
            case "session.output_audio.delta":
                if _ausschlag(ereignis["delta"]) > HOERBAR:
                    self.agent_zuletzt = monotonic()
            case "session.output_transcript.delta":
                self.agent_text += ereignis["delta"]
                if self.hinweis_nach_s is None and KI_HINWEIS.search(self.agent_text):
                    self.hinweis_nach_s = round(ereignis["end_ms"] / 1000, 1)
                    self.speicher.hinweis_gegeben(self.id, self.hinweis_nach_s)
            case "session.input_transcript.delta":
                self.anrufer_worte.append((ereignis["start_ms"], ereignis["delta"]))
                self.anrufer_zuletzt = monotonic()
            case "session.delegation.created":
                self.auftrag_seit[ereignis["delegation"]["id"]] = ereignis["offset_ms"]
            case "response.event":
                self._antwort_von_astra(ereignis["event"], ereignis.get("delegation_id"))
            case "session.closed":
                self.sekunden = round(ereignis["usage"]["seconds"])
                self.ergebnis = ENDE.get(ereignis["reason"], ereignis["reason"])
            case "error":
                log.warning("Gespräch %s, Meldung von OpenAI: %s", self.id, ereignis["error"])

    def _antwort_von_astra(self, ereignis: dict, auftrag: str | None) -> None:
        art = ereignis.get("type")
        if art == "response.output_item.done" and ereignis["item"].get("type") == "function_call":
            self.wartend.append(ereignis["item"])
            if ereignis["item"]["name"] == "gespraech_beenden":
                self.abschied_seit = self.auftrag_seit.get(auftrag, self._letztes_wort() + 1)
        elif art in ("response.completed", "response.incomplete", "response.failed"):
            if art != "response.completed":
                log.warning("Gespräch %s: Antwort im Hintergrund endete mit %s", self.id, art)
            if self.wartend:
                aufrufe, self.wartend = self.wartend, []
                self._starten(self._werkzeuge_ausfuehren(aufrufe))

    async def _werkzeuge_ausfuehren(self, aufrufe: list[dict]) -> None:
        """Jeder Aufruf bekommt genau ein Ergebnis, danach geht es mit einem einzigen response.create weiter."""
        self.in_arbeit += 1
        ergebnisse = await asyncio.gather(*(self.werkzeuge.ausfuehren(a["name"], a["arguments"]) for a in aufrufe))
        self.in_arbeit -= 1
        if None in ergebnisse:
            return  # aufgelegt
        for aufruf, ergebnis in zip(aufrufe, ergebnisse, strict=True):
            await self.leitung.response.item.create(
                item={
                    "type": "function_call_output",
                    "call_id": aufruf["call_id"],
                    "output": json.dumps(ergebnis, ensure_ascii=False),
                }
            )
        if not self.in_arbeit and not self.wartend:
            await self.leitung.response.create()

    # --- Verbinden und auflegen ----------------------------------------------

    async def verbinden(self) -> dict:
        await self._ruhe_abwarten()
        if not self.telefon:
            return {
                "status": "nur_test",
                "hinweis": "Testgespräch im Browser. Sag, dass du am Telefon jetzt verbinden würdest.",
            }
        try:
            await self.client.live.sessions.refer(self.id, target_uri=f"tel:{self.e.weiterleitung}")
        except APIError as f:
            log.error("Verbinden fehlgeschlagen: %s", f)
            return {"status": "niemand_erreichbar", "hinweis": "Biete einen Rückruf an."}
        self.grund = "An einen Menschen weitergegeben"
        await self._anweisen(
            "Der Anruf wird gerade an einen Menschen weitergegeben. Sag ab jetzt nichts mehr. "
            "Spricht der Anrufer dich wieder an, war niemand erreichbar: Biete dann einen Rückruf an."
        )
        return {"status": "wird_verbunden"}

    async def beenden(self) -> dict | None:
        """Legt auf, außer der Anrufer hat nach dem Abschied noch etwas gesagt."""
        await self._ruhe_abwarten()
        ab = max(self.abschied_seit, self.gehoert_bis)
        nachgeschoben = "".join(text for ms, text in self.anrufer_worte if ms >= ab).strip()
        if len(nachgeschoben.split()) > 4:
            self.gehoert_bis = self._letztes_wort() + 1  # beim nächsten Versuch zählt nur noch Neues
            return {
                "status": "nicht_aufgelegt",
                "zuletzt_gesagt": nachgeschoben,
                "hinweis": "Der Anrufer hat noch etwas gesagt. Geh darauf ein. War es nur ein Abschied, leg jetzt auf.",
            }
        self.grund = "Vom Agenten beendet"
        await self.auflegen()
        return None

    def _letztes_wort(self) -> int:
        return self.anrufer_worte[-1][0] if self.anrufer_worte else -1

    async def auflegen(self) -> None:
        try:
            if self.telefon:
                await self.client.live.sessions.hangup(self.id)
            elif self.leitung:
                await self.leitung.session.close()
        except (APIError, ConnectionClosed) as f:
            log.info("Auflegen bei %s nicht mehr nötig: %s", self.id, f)

    async def _ruhe_abwarten(self, anlauf: float = 1.5) -> None:
        """Wartet, bis der letzte Satz gesprochen ist, höchstens 15 Sekunden."""
        await asyncio.sleep(anlauf)
        spaetestens = monotonic() + 15
        while monotonic() - max(self.agent_zuletzt, self.anrufer_zuletzt) < SATZENDE and monotonic() < spaetestens:
            await asyncio.sleep(0.1)

    # --- Aufsicht --------------------------------------------------------------

    async def _ki_hinweis_sichern(self) -> None:
        """Kein Gespräch läuft ohne den KI-Hinweis weiter: zweimal nachfordern, dann auflegen."""
        for _ in range(2):
            await asyncio.sleep(HINWEIS_FRIST)
            if self.hinweis_nach_s is not None:
                return
            # Wortlaut nach der OpenAI-Anleitung "Deliver a disclosure"
            await self._anweisen(
                "Immediately say the following disclosure exactly and in full before responding to the "
                f"caller: Kurz vorweg: Sie sprechen mit einer KI. Ich bin {self.e.agent} und nehme hier "
                f"die Anrufe für {self.e.betrieb} an."
            )
        await asyncio.sleep(HINWEIS_FRIST)
        if self.hinweis_nach_s is None:
            log.error("Gespräch %s: Der KI-Hinweis ist nicht gefallen, es wird beendet.", self.id)
            self.grund = "Beendet, weil der KI-Hinweis fehlte"
            await self.auflegen()

    async def _stille_und_dauer(self) -> None:
        while True:
            await asyncio.sleep(1)
            if monotonic() - self.beginn > self.e.max_minuten * 60:
                await self._verabschieden(
                    "Die Zeit für dieses Gespräch ist um. Sag in einem Satz, was vereinbart ist, "
                    "und verabschiede dich.",
                    "Höchstdauer erreicht",
                )
                return
            still_seit = monotonic() - max(self.agent_zuletzt, self.anrufer_zuletzt)
            if still_seit > STILLE and not self.grund:  # beim Verbinden ist Stille normal
                vorher = self.anrufer_zuletzt
                await self._anweisen(
                    "Es ist seit einer Weile still. Frag kurz und freundlich, ob der Anrufer noch da ist."
                )
                await asyncio.sleep(ANTWORT_FRIST)
                if self.anrufer_zuletzt == vorher:
                    await self._verabschieden(
                        "Es antwortet niemand. Verabschiede dich in einem kurzen Satz.", "Niemand hat geantwortet"
                    )
                    return

    async def _verabschieden(self, anweisung: str, grund: str) -> None:
        await self._anweisen(anweisung)
        await self._ruhe_abwarten(anlauf=3)
        self.grund = grund
        await self.auflegen()

    async def _anweisen(self, text: str) -> None:
        await self.leitung.session.instructions.append(content=text, delegation_id=None)

    def _starten(self, arbeit) -> None:
        aufgabe = asyncio.create_task(arbeit)
        self.aufgaben.add(aufgabe)
        aufgabe.add_done_callback(self._fertig)

    def _fertig(self, aufgabe: asyncio.Task) -> None:
        self.aufgaben.discard(aufgabe)
        if not aufgabe.cancelled() and (f := aufgabe.exception()) and not isinstance(f, ConnectionClosed):
            log.error("Gespräch %s: unerwarteter Fehler", self.id, exc_info=f)


def _ausschlag(ton: str) -> int:
    """Lautester Wert in einem Stück PCM16-Ton. Jeder achte Wert genügt."""
    roh = base64.b64decode(ton)
    return max(map(abs, memoryview(roh[: len(roh) // 2 * 2]).cast("h")[::8]), default=0)
