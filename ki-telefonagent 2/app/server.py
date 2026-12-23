"""Webserver: nimmt Anrufe von OpenAI entgegen, startet Testgespräche im Browser und zeigt die Übersicht."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from openai import APIError, AsyncOpenAI, ConflictError, InvalidWebhookSignatureError
from pydantic import BaseModel, Field

from .einstellungen import WURZEL, Einstellungen, fehlende_angaben, laden, sitzung
from .gespraech import Gespraech
from .pruefung import bewerten
from .speicher import Speicher
from .werkzeuge import definitionen

log = logging.getLogger("agent")

# Diese Nummern setzt Twilio ein, wenn jemand seine Nummer unterdrückt (ANONYMOUS, RESTRICTED, BLOCKED ...).
UNTERDRUECKT = {"266696687", "7378742833", "2562533", "8656696", "86282452253"}


class Angebot(BaseModel):
    sdp: str = Field(min_length=1, max_length=100_000)
    aufnehmen: bool = False


def angemeldet(
    request: Request, eingabe: Annotated[HTTPBasicCredentials, Depends(HTTPBasic(realm="KI-Telefonagent"))]
) -> None:
    if not secrets.compare_digest(eingabe.password.encode(), os.environ["SEITEN_PASSWORT"].encode()):
        raise HTTPException(401, "Falsches Passwort", {"WWW-Authenticate": 'Basic realm="KI-Telefonagent"'})
    herkunft = request.headers.get("origin")
    if request.method != "GET" and herkunft and urlsplit(herkunft).netloc != request.headers["host"]:
        raise HTTPException(403, "Anfrage kam von einer fremden Seite")


def erstellen(
    e: Einstellungen | None = None, client: AsyncOpenAI | None = None, speicher: Speicher | None = None
) -> FastAPI:
    e = e or laden()
    client = client or AsyncOpenAI()
    speicher = speicher or Speicher(WURZEL / "daten" / "agent.db", e)
    sitzung(
        e, definitionen(e), nummer_bekannt=True
    )  # Fehler in den Prompts sollen beim Start auffallen, nicht im Anruf
    gespraeche: dict[str, Gespraech] = {}
    aufgaben: set[asyncio.Task] = set()

    def im_hintergrund(arbeit) -> None:
        aufgabe = asyncio.create_task(arbeit)
        aufgaben.add(aufgabe)
        aufgabe.add_done_callback(aufgaben.discard)

    async def fuehren(g: Gespraech) -> None:
        try:
            await g.fuehren()
        except Exception:
            log.exception("Gespräch %s ist abgestürzt", g.id)
        finally:
            gespraeche.pop(g.id, None)

    def neues_gespraech(session_id: str, **angaben) -> Gespraech:
        gespraeche[session_id] = Gespraech(client, e, speicher, session_id, **angaben)
        return gespraeche[session_id]

    # --- Telefon ---------------------------------------------------------------

    async def annehmen(session_id: str, nummer: str | None) -> None:
        if len(gespraeche) >= e.max_gleichzeitig:
            speicher.anruf_endet(session_id, None, "Alle Leitungen belegt")
            await client.live.sessions.reject(session_id, status_code=486)
            return
        gespraech = neues_gespraech(session_id, telefon=True, anrufer=nummer)
        einstellung = sitzung(e, definitionen(e), nummer_bekannt=bool(nummer))
        if nummer:  # so sperrt OpenAI bei Missbrauch den einen Anrufer und nicht dein ganzes Konto
            einstellung["safety_identifier"] = hmac.new(
                client.api_key.encode(), nummer.encode(), hashlib.sha256
            ).hexdigest()
        try:
            await client.live.sessions.accept(session_id, session={"type": "live", **einstellung})
        except ConflictError:
            pass  # schon angenommen: Die Antwort auf den ersten Versuch ging unterwegs verloren
        except APIError as f:
            log.error("Anruf konnte nicht angenommen werden: %s", f)
            gespraeche.pop(session_id)
            speicher.anruf_endet(session_id, None, "Fehler beim Annehmen")
            await client.live.sessions.reject(session_id, status_code=480)
            return
        await fuehren(gespraech)

    async def taeglich_aufraeumen() -> None:
        while True:
            speicher.aufraeumen()
            await asyncio.sleep(24 * 60 * 60)

    @asynccontextmanager
    async def lebenszyklus(_: FastAPI):
        im_hintergrund(taeglich_aufraeumen())
        for a in speicher.offene_anrufe():  # nach einem Neustart in laufende Gespräche zurück
            im_hintergrund(
                fuehren(
                    neues_gespraech(
                        a["id"],
                        telefon=a["quelle"] == "telefon",
                        anrufer=a["nummer"],
                        hinweis_nach_s=a["ki_hinweis_nach_s"],
                    )
                )
            )
        yield
        for aufgabe in list(aufgaben):
            aufgabe.cancel()

    app = FastAPI(lifespan=lebenszyklus, docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/webhook")
    async def webhook(request: Request) -> Response:
        """OpenAI meldet hier jeden Anruf. Nur Meldungen mit gültiger Signatur zählen."""
        if not client.webhook_secret:
            raise HTTPException(503, "OPENAI_WEBHOOK_SECRET fehlt in .env")
        try:
            ereignis = client.webhooks.unwrap(await request.body(), request.headers)
        except (InvalidWebhookSignatureError, ValueError):
            raise HTTPException(400, "Signatur ungültig") from None
        if ereignis.type == "live.transport.incoming" and ereignis.data.type == "sip":
            nummer = anrufernummer(ereignis.data.sip_headers)
            if speicher.anruf_beginnt(ereignis.data.session_id, "telefon", nummer):
                im_hintergrund(annehmen(ereignis.data.session_id, nummer))
        return Response(status_code=200)

    # --- Übersicht und Test im Browser, nur mit Passwort --------------------------

    geschuetzt = [Depends(angemeldet)]

    @app.get("/", dependencies=geschuetzt)
    async def seite() -> FileResponse:
        return FileResponse(WURZEL / "app" / "seite.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/stand", dependencies=geschuetzt)
    async def stand() -> dict:
        return {
            "agent": e.agent,
            "betrieb": e.betrieb,
            "fehlt": fehlende_angaben(e),
            "laufend": len(gespraeche),
        } | speicher.stand()

    @app.post("/api/testgespraech", dependencies=geschuetzt)
    async def testgespraech(angebot: Angebot) -> dict:
        try:
            antwort = await client.with_options(max_retries=0).live.create(
                session=sitzung(e, definitionen(e), nummer_bekannt=False, aufnehmen=angebot.aufnehmen),
                transport={"type": "webrtc", "sdp": angebot.sdp},
            )
        except APIError as f:
            log.error("Testgespräch konnte nicht starten: %s", f)
            raise HTTPException(502, f"OpenAI hat abgelehnt: {f.message}") from f
        speicher.anruf_beginnt(antwort.session.id, "test", aufgenommen=angebot.aufnehmen)
        im_hintergrund(fuehren(neues_gespraech(antwort.session.id, telefon=False)))
        return {"id": antwort.session.id, "sdp": antwort.transport.sdp}

    @app.post("/api/bewertung/{session_id}", dependencies=geschuetzt)
    async def bewertung(session_id: str) -> dict:
        try:
            return {"text": await bewerten(client, e, session_id)}
        except APIError as f:
            raise HTTPException(502, f"Die Bewertung ging nicht: {f.message}") from f

    @app.delete("/api/{liste}/{id}", dependencies=geschuetzt)
    async def loeschen(liste: Literal["termine", "nachrichten"], id: int) -> Response:
        speicher.loeschen(liste, id)
        return Response(status_code=204)

    return app


def anrufernummer(kopfzeilen) -> str | None:
    """Die Nummer aus der From-Zeile. Sie lässt sich fälschen und beweist nicht, wer anruft."""
    von = next((k.value for k in kopfzeilen if k.name.lower() == "from"), "")
    treffer = re.search(r"\b(?:sips?|tel):(\+?\d{5,15})(?=[@;>]|$)", von)
    return treffer[1] if treffer and treffer[1].lstrip("+") not in UNTERDRUECKT else None
