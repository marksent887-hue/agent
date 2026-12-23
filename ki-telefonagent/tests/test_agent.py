import json
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException
from .nachbau import Nachbau, klingeln, laeuft, ruft


# --- Kostenlose Testgespräche über Vercel ------------------------------------------------


class Browser:
    """Die Testseite ohne Seite: schickt Ton und sammelt, was ankommt."""

    def __init__(self, ws):
        self.ws, self.ton, self.ereignisse = ws, b"", []

    async def hoeren(self) -> None:
        async for inhalt in self.ws:
            if isinstance(inhalt, bytes):
                self.ton += inhalt
            else:
                self.ereignisse.append(json.loads(inhalt))

    def arten(self) -> list[str]:
        return [x["type"] for x in self.ereignisse]


async def anmelden(adresse: str) -> str:
    async with httpx2.AsyncClient(auth=("x", "geheim")) as h:
        antwort = await h.post(f"{adresse}/api/testleitung")
    assert antwort.status_code == 200
    return f"{adresse.replace('http', 'ws')}/api/testleitung/{antwort.json()['id']}"


def spiele_kostenlos(e, tmp_path, drehbuch) -> tuple[Nachbau, Speicher]:
    """drehbuch(vercel, browser) läuft, sobald der Browser verbunden ist."""
    vercel, speicher = Nachbau(), Speicher(tmp_path / "gratis.db", e)

    async def ablauf():
        async with laeuft(vercel.app) as dort:
            async with laeuft(erstellen(e, vercel.client(dort), speicher, vercel.client(dort))) as adresse:
                async with connect(await anmelden(adresse)) as ws:
                    browser = Browser(ws)
                    hoeren = asyncio.create_task(browser.hoeren())
                    await drehbuch(vercel, browser)
                    await asyncio.wait_for(hoeren, 25)  # am Ende legt der Server die Leitung auf
                await asyncio.sleep(0.2)

    asyncio.run(ablauf())
    assert not vercel.fehler
    return vercel, speicher


def test_kostenlos_buchen_und_auflegen(e, tmp_path, schnell):
    buchung = {
        "leistung": "Herrenhaarschnitt",
        "beginn": "2027-03-03T10:30",
        "name": "Ben Ott",
        "telefon": None,
        "bestaetigt": True,
    }

    async def drehbuch(vercel, browser):
        stimme = await vercel.vercel()
        await stimme.sagt("agent", GRUSS)
        await browser.ws.send(b"\x01\x02" * 480)
        await stimme.sagt("anrufer", "Mittwoch halb elf, Herrenhaarschnitt, Ben Ott, ja, passt")
        vercel.gehirn = [ruft(("termin_buchen", buchung)), {"content": "Mittwoch um halb elf ist fest gebucht."}]
        await stimme.auftrag()
        assert await stimme.antwort() == "Mittwoch um halb elf ist fest gebucht."

        await stimme.sagt("anrufer", "Danke, tschüss!")
        vercel.gehirn = [ruft(("gespraech_beenden", {}))]
        await stimme.auftrag()
        await stimme.sagt("agent", "Bis Mittwoch, tschüss!")
        while "session.closed" not in browser.arten():
            await asyncio.sleep(0.05)
        assert stimme.ton == b"\x01\x02" * 480
        assert browser.ton.startswith(b"\x00\x20" * 480)
        assert "session.output_transcript.delta" in browser.arten()

    vercel, speicher = spiele_kostenlos(e, tmp_path, drehbuch)
    stand = speicher.stand()
    assert [t["name"] for t in stand["termine"]] == ["Ben Ott"]
    assert (stand["anrufe"][0]["ergebnis"], stand["anrufe"][0]["quelle"]) == ("Vom Agenten beendet", "test")
    assert stand["anrufe"][0]["ki_hinweis_nach_s"] is not None
    erste, _, letzte = vercel.gehirn_bekam
    assert erste["model"] == "openai/gpt-oss-120b"
    assert "Anrufer: Mittwoch halb elf" in erste["messages"][1]["content"]
    assert '"status": "gebucht"' in letzte["messages"][1]["content"]  # damit nichts doppelt gebucht wird


def test_kostenlos_ausfall_nach_der_buchung_wird_nicht_verschwiegen(e, tmp_path, schnell):
    async def drehbuch(vercel, browser):
        stimme = await vercel.vercel()
        await stimme.sagt("agent", GRUSS)
        nachricht = {"name": "Ben Ott", "anliegen": "Rückruf", "telefon": "+4915112345678", "dringend": False}
        vercel.gehirn = [429, ruft(("nachricht_aufnehmen", nachricht)), 500]
        await stimme.auftrag()
        assert "nichts gebucht" in await stimme.antwort()
        await stimme.auftrag()
        assert "notiert" in await stimme.antwort()
        await browser.ws.send("auflegen")

    _, speicher = spiele_kostenlos(e, tmp_path, drehbuch)
    assert len(speicher.stand()["nachrichten"]) == 1


@pytest.mark.parametrize("status, meldung", [(401, "Schlüssel"), (402, "aufgebraucht"), (429, "bremst")])
def test_kostenlos_sagt_warum_es_nicht_startet(e, tmp_path, status, meldung):
    gesehen = []

    async def drehbuch(vercel, browser):
        gesehen.append(browser)

    original = Nachbau.__init__

    def abweisend(self):
        original(self)
        self.ablehnen["vercel"] = status

    with pytest.MonkeyPatch.context() as m:
        m.setattr(Nachbau, "__init__", abweisend)
        _, speicher = spiele_kostenlos(e, tmp_path, drehbuch)
    assert meldung in gesehen[0].ereignisse[0]["text"]
    assert speicher.stand()["anrufe"][0]["ergebnis"] == "Kam nicht zustande"


def test_kostenlos_geschlossenes_fenster_beendet_die_sitzung(e, tmp_path):
    async def drehbuch(vercel, browser):
        await vercel.vercel()
        await browser.ws.close()

    _, speicher = spiele_kostenlos(e, tmp_path, drehbuch)
    assert speicher.stand()["anrufe"][0]["ergebnis"] == "Beendet"


def test_kostenlos_nur_mit_passwort_und_eintrittskarte(e, tmp_path):
    vercel = Nachbau()

    async def ablauf():
        async with laeuft(vercel.app) as dort:
            client = vercel.client(dort)
            async with laeuft(erstellen(e, client, Speicher(tmp_path / "p.db", e), client)) as adresse:
                async with httpx2.AsyncClient() as h:
                    assert (await h.post(f"{adresse}/api/testleitung")).status_code == 401
                    assert (await h.get(f"{adresse}/ton.js")).status_code == 401
                karte = await anmelden(adresse)
                async with connect(karte):
                    pass
                for falsch in (karte, karte[:-4] + "xxxx"):  # schon benutzt, erfunden
                    with pytest.raises(WebSocketException):
                        async with connect(falsch):
                            pass

    asyncio.run(ablauf())


def test_ohne_vercel_schluessel_bleibt_alles_beim_alten(e, tmp_path, monkeypatch):
    monkeypatch.delenv("AI_GATEWAY_API_KEY", raising=False)

    async def drehbuch(openai, client, adresse):
        async with httpx2.AsyncClient(auth=("x", "geheim")) as h:
            assert (await h.get(f"{adresse}/api/stand")).json()["kostenlos"] is False
            assert (await h.post(f"{adresse}/api/testleitung")).status_code == 409

    spiele(e, tmp_path, drehbuch)
