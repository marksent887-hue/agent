"""Testgespräche im Browser über das Gratis-Guthaben von Vercel AI Gateway statt über ein OpenAI-Konto.

Stimme, Regie, Werkzeuge und Aufsicht sind dieselben wie am Telefon. Zwei Dinge sind anders:
- Vercel bietet kein WebRTC. Der Ton läuft deshalb vom Browser über diesen Server zur Stimme und zurück.
- Astra gehört nicht zum Gratis-Kontingent. Die Aufträge der Stimme erledigt ein anderes Modell (test_gehirn),
  und das bekommt nur die Mitschrift, keinen Ton.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from itertools import groupby
from time import monotonic

from fastapi import WebSocket, WebSocketDisconnect
from openai import APIConnectionError, APIStatusError, AsyncOpenAI, OpenAIError
from websockets.exceptions import InvalidStatus, WebSocketException

from .einstellungen import Einstellungen, prompt, sitzung
from .gespraech import Gespraech
from .speicher import Speicher
from .werkzeuge import definitionen

log = logging.getLogger("agent")

ADRESSE = "https://ai-gateway.vercel.sh/v1"
KENNUNG = "gratis_"  # so beginnen die IDs dieser Gespräche in der Anrufliste
STARTFRIST = 20  # Sekunden, bis die Stimme bereit sein muss
SCHLUSSFRIST = 8  # Sekunden, die nach dem Auflegen auf die Abrechnung gewartet wird
HOECHSTENS_RUNDEN = 6  # Werkzeugrunden pro Auftrag
HOECHSTENS_ZEICHEN = 1200  # die Stimme nimmt höchstens 500 Tokens am Stück an

NUR_MITSCHRIFT = """

# Dieses Testgespräch
Du bekommst keinen Originalton, nur die Mitschrift. Sie kann Hörfehler enthalten: Ist ein Name oder eine Zahl
unklar, frag danach, statt zu raten. Erledige nur, was zuletzt gewünscht wurde und noch offen ist. Was unter
„Bisherige Werkzeugaufrufe“ als gebucht, abgesagt oder notiert steht, führst du nicht noch einmal aus."""

AUSFALL = (
    "Das hat gerade nicht geklappt, das System antwortet nicht. Mit diesem Auftrag wurde nichts gebucht, abgesagt "
    "oder notiert. Sag das kurz und bitte darum, es gleich noch einmal zu versuchen."
)


class Startfehler(Exception):
    """Das Gespräch kam nicht zustande. Die Meldung steht danach auf der Testseite."""


def aktiv() -> bool:
    return bool(os.getenv("AI_GATEWAY_API_KEY"))


def verbindung() -> AsyncOpenAI:
    return AsyncOpenAI(api_key=os.environ["AI_GATEWAY_API_KEY"], base_url=ADRESSE, max_retries=1, timeout=20)


def testsitzung(e: Einstellungen) -> dict:
    """Dieselbe Sitzung wie am Telefon, nur dass dieser Server die Aufträge selbst erledigt."""
    s = sitzung(e, definitionen(e), nummer_bekannt=False)
    s["model"] = f"openai/{e.stimm_modell}"
    s["audio"]["format"] = {"type": "audio/pcm", "rate": 24000}
    s["delegation"] = {"type": "client"}
    if e.stimme.startswith("voice_"):  # eigene Stimmen liegen im OpenAI-Konto, Vercel kennt sie nicht
        s["audio"]["output"]["voice"] = "juni"
    return s


def erklaerung(status: int | None) -> str:
    return {
        401: "Vercel kennt den Schlüssel nicht. Prüf AI_GATEWAY_API_KEY in .env und starte den Server neu.",
        402: "Dein Gratis-Guthaben bei Vercel ist aufgebraucht. Vercel füllt es monatlich auf.",
        403: "Vercel lehnt ab: Das Konto ist noch nicht freigeschaltet oder das Modell gehört nicht zum "
        "Gratis-Kontingent. Näheres steht bei Vercel unter „AI Gateway“.",
        429: "Vercel bremst gerade (Gratis-Konten haben engere Grenzen). Warte eine Minute und versuch es noch einmal.",
    }.get(status, "Vercel ist gerade nicht erreichbar. Versuch es in ein paar Minuten noch einmal.")


class Testgespraech(Gespraech):
    ueberlebt_neustart = False  # ohne diesen Server fehlt der Tonweg

    def __init__(self, client: AsyncOpenAI, e: Einstellungen, speicher: Speicher, id: str, browser: WebSocket):
        super().__init__(client, e, speicher, id, telefon=False)
        self.browser = browser
        self.post: asyncio.Queue[bytes | dict | None] = asyncio.Queue()  # was noch zum Browser muss
        self.mitschrift: list[tuple[int, str, str]] = []  # (Millisekunde, wer, Text)
        self.aufrufe: list[str] = []  # Werkzeugaufrufe dieses Gesprächs mit Ergebnis
        self.spielt_bis = 0.0  # wann der gelieferte Ton im Browser zu Ende gespielt ist
        self.nacheinander = asyncio.Lock()
        self.ergebnis = "Verbindung zu Vercel abgebrochen"

    async def fuehren(self) -> None:
        zusteller = asyncio.create_task(self._zustellen())
        try:
            await super().fuehren()
        except Startfehler as f:
            log.error("Testgespräch konnte nicht starten: %s", f)
            self.post.put_nowait({"type": "fehler", "text": str(f)})
        finally:
            self.post.put_nowait(None)
            await zusteller

    async def _zuschalten(self) -> bool:
        self.ergebnis = "Kam nicht zustande"
        try:
            async with asyncio.timeout(STARTFRIST):
                self.leitung = await self.client.live.connect().enter()
                await self.leitung.session.start(session=testsitzung(self.e))
                while (ereignis := (await self.leitung.recv()).to_dict())["type"] != "session.started":
                    if ereignis["type"] == "error":
                        raise Startfehler(f"Vercel hat abgelehnt: {ereignis['error'].get('message', 'ohne Angabe')}")
        except InvalidStatus as f:
            raise Startfehler(erklaerung(f.response.status_code)) from f
        except (WebSocketException, OSError, OpenAIError) as f:  # OSError umfasst auch die abgelaufene Frist
            log.warning("Vercel nicht erreichbar: %r", f)
            raise Startfehler(erklaerung(None)) from f
        self.ergebnis = "Verbindung zu Vercel abgebrochen"
        self._verarbeiten(ereignis)
        self._starten(self._mikrofon())
        return True

    # --- Ton und Mitschrift zwischen Browser und Stimme -----------------------------

    async def _mikrofon(self) -> None:
        """Ton kommt als PCM16 mit 24 kHz, alles andere heißt auflegen."""
        try:
            while True:
                nachricht = await self.browser.receive()
                if nachricht["type"] == "websocket.disconnect":
                    break
                if ton := nachricht.get("bytes"):
                    await self.leitung.session.input_audio.append(audio=base64.b64encode(ton[: len(ton) & ~1]).decode())
                elif nachricht.get("text"):
                    break
        except (WebSocketDisconnect, RuntimeError):
            pass
        await self.auflegen()

    async def _zustellen(self) -> None:
        while (inhalt := await self.post.get()) is not None:
            try:
                if isinstance(inhalt, bytes):
                    await self.browser.send_bytes(inhalt)
                else:
                    await self.browser.send_text(json.dumps(inhalt))
            except (WebSocketDisconnect, RuntimeError):
                pass  # Fenster geschlossen: _mikrofon legt auf

    def _verarbeiten(self, ereignis: dict) -> None:
        vorher = monotonic()
        super()._verarbeiten(ereignis)
        match ereignis["type"]:
            case "session.output_audio.delta":
                ton = base64.b64decode(ereignis["delta"])
                self.post.put_nowait(ton)
                # Der Ton darf schneller kommen, als er gespielt wird. Aufgelegt wird erst nach dem letzten Wort.
                self.spielt_bis = max(self.spielt_bis, monotonic()) + len(ton) / 48000
                if self.agent_zuletzt >= vorher:
                    self.agent_zuletzt = self.spielt_bis
            case "session.input_transcript.delta" | "session.output_transcript.delta" as art:
                wer = "Anrufer" if "input" in art else self.e.agent
                self.mitschrift.append((ereignis["start_ms"], wer, ereignis["delta"]))
                self.post.put_nowait({k: ereignis[k] for k in ("type", "delta", "start_ms", "end_ms")})
            case "session.delegation.created":
                self._starten(self._auftrag(ereignis["delegation"]["id"]))
            case "session.started":
                self.post.put_nowait({"type": "session.started"})
            case "session.closed":
                self.post.put_nowait({"type": "session.closed", "usage": {"seconds": self.sekunden}})
            case "error":
                self.post.put_nowait({"type": "hinweis", "text": f"Vercel meldet: {ereignis['error'].get('message')}"})

    async def auflegen(self) -> None:
        await super().auflegen()
        self._starten(self._notfalls_trennen())

    async def _notfalls_trennen(self) -> None:
        """Bleibt die Bestätigung aus, wird die Leitung gekappt. Eine offene Leitung verbraucht Guthaben."""
        await asyncio.sleep(SCHLUSSFRIST)
        if self.leitung:
            await self.leitung.close()

    # --- Was sonst Astra erledigt ------------------------------------------------------

    async def _auftrag(self, auftrag: str) -> None:
        async with self.nacheinander:
            await asyncio.sleep(0.3)  # die letzten Worte kommen manchmal erst nach dem Auftrag an
            bisher = len(self.aufrufe)
            try:
                antwort = await self._nachdenken(auftrag)
            except (APIStatusError, APIConnectionError) as f:
                status = getattr(f, "status_code", None)
                log.error("Gespräch %s: Das Gehirn antwortet nicht: %s", self.id, f)
                self.post.put_nowait({"type": "hinweis", "text": erklaerung(status)})
                antwort = self._ausfall(bisher)
            except Exception:  # ohne Antwort würde die Stimme stumm warten
                log.exception("Gespräch %s: Auftrag fehlgeschlagen", self.id)
                antwort = self._ausfall(bisher)
        if antwort:
            await self.leitung.session.commentary.append(content=antwort[:HOECHSTENS_ZEICHEN], delegation_id=auftrag)

    async def _nachdenken(self, auftrag: str) -> str | None:
        """Werkzeuge benutzen, bis eine Antwort feststeht. None heißt: Es wurde aufgelegt."""
        verlauf = [
            {"role": "system", "content": prompt("gehirn.md", self.e, nummer_bekannt=False) + NUR_MITSCHRIFT},
            {"role": "user", "content": self._lage()},
        ]
        werkzeuge = [
            {"type": "function", "function": {k: v for k, v in d.items() if k != "type"}} for d in definitionen(self.e)
        ]
        for _ in range(HOECHSTENS_RUNDEN):
            ergebnis = await self.client.chat.completions.create(
                model=self.e.test_gehirn,
                messages=verlauf,
                tools=werkzeuge,
                extra_body={"reasoning": {"effort": self.e.denktiefe}},
            )
            nachricht = ergebnis.choices[0].message
            if not nachricht.tool_calls:
                if text := (nachricht.content or "").strip():
                    return text
                break
            aufrufe = [
                {
                    "id": a.id,
                    "type": "function",
                    "function": {"name": a.function.name, "arguments": a.function.arguments},
                }
                for a in nachricht.tool_calls
            ]
            verlauf.append({"role": "assistant", "content": nachricht.content or "", "tool_calls": aufrufe})
            for aufruf in aufrufe:
                name, argumente = aufruf["function"]["name"], aufruf["function"]["arguments"]
                if name == "gespraech_beenden":
                    self.abschied_seit = self.auftrag_seit.get(auftrag, self._letztes_wort() + 1)
                antwort = await self.werkzeuge.ausfuehren(name, argumente)
                if antwort is None:
                    return None
                text = json.dumps(antwort, ensure_ascii=False)
                self.aufrufe.append(f"{name} {argumente} ergab {text}")
                verlauf.append({"role": "tool", "tool_call_id": aufruf["id"], "content": text})
        raise RuntimeError("Das Modell hat keine Antwort formuliert")

    def _ausfall(self, bisher: int) -> str:
        """Fiel das Modell erst nach einer Buchung aus, darf die Stimme sie nicht verschweigen."""
        if neu := [a for a in self.aufrufe[bisher:] if not a.startswith("freie_termine")]:
            return f"Das System ist mittendrin ausgefallen. Sag kurz, was davon geklappt hat: {'; '.join(neu)}"
        return AUSFALL

    def _lage(self) -> str:
        zeilen = [
            f"{wer}: {''.join(text for _, _, text in worte).strip()}"
            for wer, worte in groupby(sorted(self.mitschrift, key=lambda w: w[0]), key=lambda w: w[1])
        ]
        return (
            "Gespräch bis jetzt:\n"
            + "\n".join(zeilen)
            + "\n\nBisherige Werkzeugaufrufe:\n"
            + ("\n".join(self.aufrufe) or "keine")
        )
