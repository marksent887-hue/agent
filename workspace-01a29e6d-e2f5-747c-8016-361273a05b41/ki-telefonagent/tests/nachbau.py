"""Ein kleiner Nachbau der OpenAI-Live-API: Tests ohne Schlüssel, ohne Telefon und ohne Kosten.

Er setzt die dokumentierte Regel durch, an der Telefonagenten am häufigsten hängen bleiben: Jeder
Werkzeugaufruf braucht genau ein Ergebnis, erst dann darf response.create kommen.
"""

import asyncio
import base64
import contextlib
import itertools
import json

import httpx2
import uvicorn
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from openai import AsyncOpenAI

GEHEIMNIS = "whsec_" + base64.b64encode(b"nur-fuer-tests").decode()
LAUT = base64.b64encode(b"\x00\x20" * 480).decode()
LEISE = base64.b64encode(b"\x05\x00" * 480).decode()
nummer = itertools.count(1)


class Leitung:
    """Das andere Ende eines Gesprächs. Die Tests spielen darüber Anrufer, Stimme und Astra."""

    def __init__(self, ws: WebSocket):
        self.ws, self.ms = ws, 0
        self.offen: dict[str, dict | None] = {}  # call_id -> Ergebnis
        self.runden: asyncio.Queue[list[dict]] = asyncio.Queue()
        self.anweisungen: list[str] = []
        self.beenden = asyncio.Event()

    async def sende(self, **ereignis) -> dict:
        if ereignis["type"] not in ("session.output_audio.delta", "session.input_audio.append"):
            ereignis.setdefault("event_id", f"event_{next(nummer)}")
        await self.ws.send_text(json.dumps(ereignis))
        return ereignis

    async def sagt(self, wer: str, text: str) -> None:
        art = "input" if wer == "anrufer" else "output"
        for wort in text.split(" "):
            await self.sende(
                type=f"session.{art}_transcript.delta", delta=f" {wort}", start_ms=self.ms, end_ms=self.ms + 200
            )
            if wer == "agent":
                await self.sende(type="session.output_audio.delta", delta=LAUT, start_ms=self.ms, end_ms=self.ms + 200)
            self.ms += 200
        await self.sende(type="session.output_audio.delta", delta=LEISE, start_ms=self.ms, end_ms=self.ms + 20)

    async def auftrag(self) -> str:
        """Die Stimme gibt etwas an Astra weiter. Bis zu den Werkzeugaufrufen kann noch gesprochen werden."""
        kennung = f"del_{next(nummer)}"
        await self.sende(
            type="session.delegation.created",
            offset_ms=self.ms,
            delegation={"id": kennung, "type": "delegation", "target": "responses"},
        )
        return kennung

    async def astra_ruft(self, *aufrufe: tuple[str, dict], auftrag: str | None = None, doppelt: bool = False) -> None:
        auftrag = auftrag or await self.auftrag()
        for name, argumente in aufrufe:
            kennung = f"call_{next(nummer)}"
            self.offen[kennung] = None
            ereignis = await self.sende(
                type="response.event",
                delegation_id=auftrag,
                event={
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "type": "function_call",
                        "id": f"fc_{kennung}",
                        "call_id": kennung,
                        "name": name,
                        "arguments": json.dumps(argumente),
                        "status": "completed",
                    },
                },
            )
            if doppelt:  # wie beim Zuschalten: dasselbe Ereignis noch einmal
                await self.sende(**ereignis)
        await self.sende(
            type="response.event",
            delegation_id=auftrag,
            event={"type": "response.completed", "response": {"id": "resp_1", "output": []}},
        )

    async def ergebnisse(self) -> list[dict]:
        return await asyncio.wait_for(self.runden.get(), 25)

    async def endet(self, grund: str = "remote_hangup", sekunden: int = 61) -> None:
        await self.sende(type="session.closed", reason=grund, usage={"seconds": sekunden}, session={"id": "live_1"})

    async def empfange(self) -> None:
        async for text in self.ws.iter_text():
            ereignis = json.loads(text)
            match ereignis["type"]:
                case "response.item.create":
                    ergebnis = ereignis["item"]
                    assert self.offen.get(ergebnis["call_id"], "unbekannt") is None, "doppeltes oder fremdes Ergebnis"
                    self.offen[ergebnis["call_id"]] = json.loads(ergebnis["output"])
                case "response.create":
                    assert self.offen and None not in self.offen.values(), "response.create vor allen Ergebnissen"
                    await self.runden.put(list(self.offen.values()))
                    self.offen = {}
                case "session.instructions.append":
                    assert ereignis["delegation_id"] is None
                    self.anweisungen.append(ereignis["content"])
                case "session.close":
                    await self.endet("close_requested")


class Nachbau:
    def __init__(self):
        self.app = FastAPI()
        self.anfragen: list[tuple[str, str, dict]] = []
        self.leitungen: dict[str, asyncio.Future[Leitung]] = {}
        self.ablehnen: dict[str, int] = {}  # Aktion -> HTTP-Status, um Fehler zu spielen
        self.fehler: list[str] = []

        @self.app.post("/v1/live/sessions/{sid}/{aktion}")
        async def aktion(sid: str, aktion: str, request: Request):
            roh = await request.body()
            self.anfragen.append((aktion, sid, json.loads(roh) if roh else {}))
            if status := self.ablehnen.get(aktion):
                return JSONResponse({"error": {"message": "abgelehnt", "code": "test"}}, status)
            if aktion == "hangup":
                await (await self.leitung(sid)).endet("close_requested")
            return Response(status_code=200)

        @self.app.websocket("/v1/live/sessions/{sid}/attach")
        async def attach(ws: WebSocket, sid: str):
            await ws.accept()
            leitung = Leitung(ws)
            zukunft = self.leitungen.setdefault(sid, asyncio.get_running_loop().create_future())
            if zukunft.done():
                self.leitungen[sid] = zukunft = asyncio.get_running_loop().create_future()
            zukunft.set_result(leitung)
            try:
                await leitung.empfange()
            except (WebSocketDisconnect, RuntimeError):
                pass
            except AssertionError as f:
                self.fehler.append(str(f))

    async def leitung(self, sid: str) -> Leitung:
        zukunft = self.leitungen.setdefault(sid, asyncio.get_running_loop().create_future())
        return await asyncio.wait_for(asyncio.shield(zukunft), 10)

    def was(self, aktion: str) -> list[dict]:
        return [inhalt for a, _, inhalt in self.anfragen if a == aktion]

    def client(self, adresse: str) -> AsyncOpenAI:
        return AsyncOpenAI(api_key="test", base_url=f"{adresse}/v1", webhook_secret=GEHEIMNIS, max_retries=0)


@contextlib.asynccontextmanager
async def laeuft(app: FastAPI):
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="error", timeout_graceful_shutdown=1))
    aufgabe = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        await aufgabe


async def klingeln(
    client: AsyncOpenAI, adresse: str, sid: str, von: str = "+4915112345678", geheimnis: str = GEHEIMNIS
) -> int:
    """Schickt die Meldung, die OpenAI bei einem Anruf schickt, mit echter Signatur."""
    import hashlib
    import hmac
    import time

    inhalt = json.dumps(
        {
            "id": f"evt_{sid}",
            "object": "event",
            "type": "live.transport.incoming",
            "created_at": int(time.time()),
            "data": {
                "type": "sip",
                "session_id": sid,
                "sip_headers": [
                    {"name": "From", "value": f'"{von}" <sip:{von}@beispiel.pstn.twilio.com>;tag=1'},
                    {"name": "To", "value": "<sip:proj_test@sip.api.openai.com>"},
                ],
            },
        }
    )
    kennung, jetzt = f"wh_{sid}", str(int(time.time()))
    schluessel = base64.b64decode(geheimnis.removeprefix("whsec_"))
    unterschrift = base64.b64encode(
        hmac.new(schluessel, f"{kennung}.{jetzt}.{inhalt}".encode(), hashlib.sha256).digest()
    ).decode()
    async with httpx2.AsyncClient() as h:
        antwort = await h.post(
            f"{adresse}/webhook",
            content=inhalt,
            headers={"webhook-id": kennung, "webhook-timestamp": jetzt, "webhook-signature": f"v1,{unterschrift}"},
        )
    return antwort.status_code
