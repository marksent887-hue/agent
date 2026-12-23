from contextlib import asynccontextmanager, suppress
from time import monotonic
from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket
from . import kostenlos
    e: Einstellungen | None = None,
    client: AsyncOpenAI | None = None,
    speicher: Speicher | None = None,
    gratis: AsyncOpenAI | None = None,
    client = client or AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY") or "fehlt")
    gratis = gratis or (kostenlos.verbindung() if kostenlos.aktiv() else None)
    einlass: dict[str, float] = {}  # ID eines angemeldeten Testgesprächs -> gültig bis
            if a["id"].startswith(kostenlos.KENNUNG):
                speicher.anruf_endet(a["id"], None, "Server neu gestartet")
                continue
    @app.get("/ton.js", dependencies=geschuetzt)
    async def ton() -> FileResponse:
        return FileResponse(
            WURZEL / "app" / "ton.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"}
        )

            "kostenlos": bool(gratis),
    @app.post("/api/testleitung", dependencies=geschuetzt)
    async def testleitung() -> dict:
        """Meldet ein kostenloses Testgespräch an. Browser schicken das Passwort bei WebSockets nicht zuverlässig mit,
        deshalb gilt die ID als Eintrittskarte: einmal und nur kurz."""
        if not gratis:
            raise HTTPException(409, "AI_GATEWAY_API_KEY fehlt in .env")
        if len(gespraeche) >= e.max_gleichzeitig:
            raise HTTPException(503, "Alle Leitungen sind belegt.")
        id = kostenlos.KENNUNG + secrets.token_urlsafe(24)
        einlass[id] = monotonic() + 30
        return {"id": id}

    @app.websocket("/api/testleitung/{id}")
    async def testton(ws: WebSocket, id: str) -> None:
        if einlass.pop(id, 0) < monotonic():
            await ws.close(1008)
            return
        await ws.accept()
        speicher.anruf_beginnt(id, "test")
        gespraeche[id] = kostenlos.Testgespraech(gratis, e, speicher, id, ws)
        await fuehren(gespraeche[id])
        with suppress(RuntimeError):  # der Browser war schneller
            await ws.close()

