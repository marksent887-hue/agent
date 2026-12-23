class VercelLeitung(Leitung):
    """Die Stimme bei Vercel AI Gateway: eigener Start, Ton über die Leitung, Aufträge gehen an die Anwendung."""

    def __init__(self, ws: WebSocket):
        super().__init__(ws)
        self.sitzung: dict = {}
        self.ton = b""
        self.auftraege: set[str] = set()
        self.antworten: asyncio.Queue[str] = asyncio.Queue()

    async def beginnen(self) -> None:
        start = json.loads(await self.ws.receive_text())
        assert start["type"] == "session.start", "vor session.start kam etwas anderes"
        self.sitzung = start["session"]
        assert self.sitzung["model"].startswith("openai/gpt-live-"), "Modell ohne Anbieter"
        assert self.sitzung["delegation"] == {"type": "client"}, "Vercel kann nur Client-Delegation"
        assert self.sitzung["store"] is False
        assert self.sitzung["audio"]["format"] == {"type": "audio/pcm", "rate": 24000}
        await self.sende(type="session.started", session={"id": "live_v"})

    async def auftrag(self) -> str:
        kennung = f"del_{next(nummer)}"
        self.auftraege.add(kennung)
        await self.sende(
            type="session.delegation.created",
            offset_ms=self.ms,
            delegation={"id": kennung, "type": "delegation", "target": "client"},
        )
        return kennung

    async def antwort(self) -> str:
        return await asyncio.wait_for(self.antworten.get(), 25)

    async def empfange(self) -> None:
        async for text in self.ws.iter_text():
            ereignis = json.loads(text)
            match ereignis["type"]:
                case "session.input_audio.append":
                    ton = base64.b64decode(ereignis["audio"], validate=True)
                    assert ton and len(ton) % 2 == 0, "leerer oder halber Tonwert"
                    self.ton += ton
                case "session.commentary.append":
                    assert ereignis["delegation_id"] in self.auftraege, "fremder oder doppelt beantworteter Auftrag"
                    self.auftraege.discard(ereignis["delegation_id"])
                    self.antworten.put_nowait(ereignis["content"])
                case "session.instructions.append":
                    assert ereignis["delegation_id"] is None
                    self.anweisungen.append(ereignis["content"])
                case "session.close":
                    await self.endet("close_requested")
                case art:
                    raise AssertionError(f"{art} gibt es bei Vercel nicht")


def ruft(*aufrufe: tuple[str, dict]) -> dict:
    """Antwort des Textmodells, die Werkzeuge benutzt."""
    return {
        "content": None,
        "tool_calls": [
            {"id": f"call_{next(nummer)}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
            for n, a in aufrufe
        ],
    }


        self.vercel_leitungen: asyncio.Queue[VercelLeitung] = asyncio.Queue()
        self.gehirn: list[dict | int] = []  # was das Textmodell der Reihe nach antwortet (int = HTTP-Fehler)
        self.gehirn_bekam: list[dict] = []
        @self.app.websocket("/v1/live/sessions")
        async def vercel(ws: WebSocket):
            if status := self.ablehnen.get("vercel"):
                await ws.send_denial_response(JSONResponse({"error": {"message": "abgelehnt"}}, status))
                return
            await ws.accept()
            leitung = VercelLeitung(ws)
            try:
                await leitung.beginnen()
                self.vercel_leitungen.put_nowait(leitung)
                await leitung.empfange()
            except (WebSocketDisconnect, RuntimeError):
                pass
            except AssertionError as f:
                self.fehler.append(str(f))

        @self.app.post("/v1/chat/completions")
        async def denken(request: Request):
            anfrage = await request.json()
            self.gehirn_bekam.append(anfrage)
            offen: set[str] = set()
            for n in anfrage["messages"]:
                offen |= {a["id"] for a in n.get("tool_calls", [])}
                offen -= {n.get("tool_call_id")}
            if offen:
                self.fehler.append(f"Werkzeugaufrufe ohne Ergebnis: {offen}")
            antwort = self.gehirn.pop(0)
            if isinstance(antwort, int):
                return JSONResponse({"error": {"message": "abgelehnt"}}, antwort)
            return {
                "id": "c1",
                "object": "chat.completion",
                "created": 1,
                "model": anfrage["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant"} | antwort}],
            }

    async def vercel(self) -> "VercelLeitung":
        return await asyncio.wait_for(self.vercel_leitungen.get(), 10)

