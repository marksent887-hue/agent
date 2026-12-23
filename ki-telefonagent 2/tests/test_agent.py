"""Start mit: python -m pytest"""

import asyncio
import dataclasses
import os
from datetime import date, datetime, time
from pathlib import Path

import httpx2
import pytest

from app import gespraech
from app.einstellungen import Einstellungen, Einstellungsfehler, laden, sitzung
from app.server import anrufernummer, erstellen
from app.speicher import Speicher
from app.werkzeuge import definitionen

from .nachbau import Nachbau, klingeln, laeuft

BETRIEB = Path(__file__).with_name("betrieb.toml")
DIENSTAG = datetime(2027, 3, 2, 10, 0)
GRUSS = "Salon Lindenhof, guten Tag! Hier ist Juni, die KI-Assistentin."
IMMER_OFFEN = {tag: [(time(0), time(23, 59))] for tag in range(7)}


@pytest.fixture
def e(monkeypatch) -> Einstellungen:
    monkeypatch.setattr(Einstellungen, "jetzt", lambda self: DIENSTAG)
    monkeypatch.setitem(os.environ, "SEITEN_PASSWORT", "geheim")
    return dataclasses.replace(laden(BETRIEB), weiterleitung="+4915100000000", zeiten=IMMER_OFFEN)


@pytest.fixture
def schnell(monkeypatch):
    for name, wert in dict(HINWEIS_FRIST=0.4, ANTWORT_FRIST=0.5, SATZENDE=0.3).items():
        monkeypatch.setattr(gespraech, name, wert)


def spiele(e, tmp_path, drehbuch) -> tuple[Nachbau, Speicher]:
    """Startet Agent und OpenAI-Nachbau und lässt das Drehbuch laufen."""
    openai, speicher = Nachbau(), Speicher(tmp_path / "test.db", e)

    async def ablauf():
        async with laeuft(openai.app) as openai_adresse:
            client = openai.client(openai_adresse)
            async with laeuft(erstellen(e, client, speicher)) as adresse:
                await drehbuch(openai, client, adresse)
                await asyncio.sleep(0.3)

    asyncio.run(ablauf())
    assert not openai.fehler
    return openai, speicher


# --- Kalender ------------------------------------------------------------------


@pytest.fixture
def kalender(e, tmp_path) -> Speicher:
    return Speicher(
        tmp_path / "k.db",
        dataclasses.replace(
            e,
            zeiten={**{t: [] for t in range(7)}, 1: [(time(9), time(12)), (time(13), time(18))]},
            gleichzeitig=1,
            geschlossen_am=frozenset({date(2027, 3, 9)}),
        ),
    )


def test_freie_termine_halten_zeiten_vorlauf_und_feiertage_ein(kalender):
    schnitt = kalender.leistung("herrenhaarschnitt")
    frei = kalender.freie_termine(schnitt, DIENSTAG.date(), None)
    assert frei[0] == datetime(2027, 3, 2, 13, 0)  # 12:00 liegt in der Pause, vorher greift der Vorlauf
    assert {t.date() for t in frei} == {date(2027, 3, 2), date(2027, 3, 16)}  # der 9. ist geschlossen
    assert kalender.freie_termine(schnitt, DIENSTAG.date(), "15:00")[0] == datetime(2027, 3, 2, 15, 0)
    assert not kalender.ist_frei(schnitt, datetime(2027, 3, 2, 17, 45))  # würde nach Ladenschluss enden


def test_belegte_zeit_wird_nicht_doppelt_vergeben(kalender):
    schnitt, zeit = kalender.leistung("Herrenhaarschnitt"), datetime(2027, 3, 2, 14, 0)
    assert kalender.buchen(schnitt, zeit, "Anna Kern", None) == "gebucht"
    assert kalender.buchen(schnitt, zeit, "anna kern", None) == "schon_gebucht"
    assert kalender.buchen(schnitt, datetime(2027, 3, 2, 14, 15), "Ben Ott", None) == "belegt"
    assert kalender.buchen(schnitt, datetime(2027, 3, 2, 14, 30), "Ben Ott", None) == "gebucht"


def test_zwei_stuehle_zaehlen_die_gleichzeitige_auslastung(e, tmp_path):
    k = Speicher(tmp_path / "z.db", e)  # zwei gleichzeitig
    kurz, lang = k.leistung("Herrenhaarschnitt"), k.leistung("Färben mit Schnitt")
    for stunde in (14, 15):  # nacheinander auf demselben Stuhl
        assert k.buchen(kurz, datetime(2027, 3, 2, stunde), f"Gast {stunde}", None) == "gebucht"
    assert k.buchen(lang, datetime(2027, 3, 2, 14), "Lena Vogt", None) == "gebucht"  # zweiter Stuhl
    assert k.buchen(kurz, datetime(2027, 3, 2, 14), "Omar Can", None) == "belegt"


def test_absagen_nur_mit_passendem_namen(kalender):
    schnitt, zeit = kalender.leistung("Herrenhaarschnitt"), datetime(2027, 3, 2, 14, 0)
    kalender.buchen(schnitt, zeit, "Dr. Anna Kern", None)
    assert kalender.absagen("Frau Dr. Meier", zeit) is None
    assert kalender.absagen("Frau Kern", zeit)["name"] == "Dr. Anna Kern"
    assert kalender.stand()["termine"] == []


# --- Einstellungen ---------------------------------------------------------------


def test_sitzung_verbindet_stimme_mit_astra(e):
    s = sitzung(e, definitionen(e), nummer_bekannt=True)
    astra = s["delegation"]["responses"]
    assert (s["model"], astra["model"], astra["include_input_audio"]) == ("gpt-live-1.2", "gpt-6.3-astra", True)
    assert s["store"] is False
    assert "{{" not in s["instructions"] + astra["instructions"]
    assert "KI-Assistentin" in s["input"][0]["content"][0]["text"]


def test_begruessung_ohne_ki_hinweis_startet_nicht(tmp_path):
    text = BETRIEB.read_text("utf-8").replace("die KI-Assistentin", "vom Empfang")
    (tmp_path / "betrieb.toml").write_text(text, "utf-8")
    with pytest.raises(Einstellungsfehler, match="KI"):
        laden(tmp_path / "betrieb.toml")


@pytest.mark.parametrize(
    "von, nummer",
    [
        ('"Max" <sip:+4915112345678@x.pstn.twilio.com>;tag=1', "+4915112345678"),
        ("<tel:+493012345>", "+493012345"),
        ('"Anonymous" <sip:anonymous@anonymous.invalid>;tag=9', None),
        ("<sip:+266696687@x.pstn.twilio.com>;tag=2", None),
    ],
)
def test_anrufernummer(von, nummer):
    from types import SimpleNamespace as N

    assert anrufernummer([N(name="Via", value="x"), N(name="FROM", value=von)]) == nummer


# --- Ganze Gespräche ----------------------------------------------------------------


def test_anruf_mit_buchung_und_auflegen(e, tmp_path, schnell):
    async def drehbuch(openai, client, adresse):
        assert await klingeln(client, adresse, "live_a") == 200
        assert await klingeln(client, adresse, "live_a") == 200  # OpenAI meldet denselben Anruf noch einmal
        leitung = await openai.leitung("live_a")
        await leitung.sagt("agent", GRUSS)
        await leitung.sagt("anrufer", "Hallo, ich bräuchte einen Haarschnitt")
        await leitung.astra_ruft(
            ("freie_termine", {"leistung": "Herrenhaarschnitt", "ab_datum": "2027-03-03", "wunschzeit": "10:30"}),
            doppelt=True,
        )
        [frei] = await leitung.ergebnisse()
        assert frei["frei"][0] == {"beginn": "2027-03-03T10:30", "gesprochen": "Mittwoch, 3. März, 10 Uhr 30"}

        buchung = {"leistung": "Herrenhaarschnitt", "beginn": "2027-03-03T10:30", "name": "Ben Ott", "telefon": None}
        await leitung.astra_ruft(("termin_buchen", buchung | {"bestaetigt": False}))
        assert (await leitung.ergebnisse())[0]["status"] == "nicht_gebucht"
        await leitung.astra_ruft(
            ("termin_buchen", buchung | {"bestaetigt": True}),
            (
                "nachricht_aufnehmen",
                {"name": "Ben Ott", "anliegen": "Bitte kurz halten.", "telefon": None, "dringend": False},
            ),
        )
        gebucht, notiert = await leitung.ergebnisse()
        assert (gebucht["status"], notiert) == ("gebucht", {"status": "notiert", "rueckrufnummer_vorhanden": True})

        await leitung.sagt("anrufer", "Nein, das war alles, vielen Dank, tschüss!")
        auftrag = await leitung.auftrag()
        await leitung.sagt("agent", "Prima, bis Mittwoch, tschüss!")
        await leitung.sagt("anrufer", "Tschüss!")
        await leitung.astra_ruft(("gespraech_beenden", {}), auftrag=auftrag)
        while not openai.was("hangup"):
            await asyncio.sleep(0.1)

    openai, speicher = spiele(e, tmp_path, drehbuch)
    assert len(openai.was("accept")) == len(openai.was("hangup")) == 1
    [angenommen] = openai.was("accept")
    assert angenommen["session"]["type"] == "live" and len(angenommen["session"]["safety_identifier"]) == 64
    stand = speicher.stand()
    assert [t["telefon"] for t in stand["termine"]] == ["+4915112345678"]
    [anruf] = stand["anrufe"]
    assert (anruf["ergebnis"], anruf["sekunden"], anruf["ki_hinweis_nach_s"]) == ("Vom Agenten beendet", 61, 1.8)


def test_ein_anrufer_kann_den_kalender_nicht_vollbuchen(e, tmp_path, schnell):
    async def drehbuch(openai, client, adresse):
        await klingeln(client, adresse, "live_v")
        leitung = await openai.leitung("live_v")
        await leitung.sagt("agent", GRUSS)
        await leitung.astra_ruft(
            *[
                (
                    "termin_buchen",
                    {
                        "leistung": "Herrenhaarschnitt",
                        "beginn": f"2027-03-03T{std}:00",
                        "name": "Ben Ott",
                        "telefon": None,
                        "bestaetigt": True,
                    },
                )
                for std in range(10, 16)
            ]
        )
        assert [r["status"] for r in await leitung.ergebnisse()] == ["gebucht"] * 4 + ["nicht_gebucht"] * 2
        await leitung.endet()

    spiele(e, tmp_path, drehbuch)


def test_legt_nicht_auf_wenn_noch_etwas_kommt(e, tmp_path, schnell):
    async def drehbuch(openai, client, adresse):
        await klingeln(client, adresse, "live_b")
        leitung = await openai.leitung("live_b")
        await leitung.sagt("agent", GRUSS)
        auftrag = await leitung.auftrag()
        await leitung.sagt("anrufer", "Ach, Moment, eine Frage hätte ich noch.")
        await leitung.astra_ruft(("gespraech_beenden", {}), auftrag=auftrag)
        [ergebnis] = await leitung.ergebnisse()
        assert ergebnis["status"] == "nicht_aufgelegt" and "Frage" in ergebnis["zuletzt_gesagt"]
        assert not openai.was("hangup")
        await leitung.sende(
            type="session.input_transcript.delta", delta="ohne Zeitangabe"
        )  # kaputte Meldung stört nicht
        await leitung.astra_ruft(("gespraech_beenden", {}), auftrag=auftrag)  # zweiter Versuch im selben Auftrag
        while not openai.was("hangup"):
            await asyncio.sleep(0.1)

    _, speicher = spiele(e, tmp_path, drehbuch)
    assert speicher.stand()["anrufe"][0]["ergebnis"] == "Vom Agenten beendet"


def test_ausgefallenes_werkzeug_laesst_den_agenten_nicht_haengen(e, tmp_path, schnell, monkeypatch):
    monkeypatch.setattr(Speicher, "nachricht", lambda *_: 1 / 0)

    async def drehbuch(openai, client, adresse):
        await klingeln(client, adresse, "live_w")
        leitung = await openai.leitung("live_w")
        await leitung.sagt("agent", GRUSS)
        await leitung.astra_ruft(
            ("nachricht_aufnehmen", {"name": "Eva", "anliegen": "Rückruf", "telefon": None, "dringend": False}),
            ("gibt_es_nicht", {}),
            ("freie_termine", {"leistung": "Dauerwelle", "ab_datum": "2027-03-03", "wunschzeit": None}),
        )
        assert [r["status"] for r in await leitung.ergebnisse()] == ["fehler"] * 3
        await leitung.endet()

    spiele(e, tmp_path, drehbuch)


@pytest.mark.parametrize("status, erwartet", [(None, "wird_verbunden"), (500, "niemand_erreichbar")])
def test_verbinden(e, tmp_path, schnell, status, erwartet):
    async def drehbuch(openai, client, adresse):
        if status:
            openai.ablehnen["refer"] = status
        await klingeln(client, adresse, "live_c")
        leitung = await openai.leitung("live_c")
        await leitung.sagt("agent", GRUSS)
        await leitung.astra_ruft(("an_mensch_verbinden", {"grund": "Beschwerde"}))
        assert (await leitung.ergebnisse())[0]["status"] == erwartet
        await leitung.endet()

    openai, _ = spiele(e, tmp_path, drehbuch)
    assert openai.was("refer") == [{"target_uri": "tel:+4915100000000"}]


def test_ohne_ki_hinweis_wird_nachgefordert_und_dann_aufgelegt(e, tmp_path, schnell):
    async def drehbuch(openai, client, adresse):
        await klingeln(client, adresse, "live_d")
        leitung = await openai.leitung("live_d")
        await leitung.sagt("agent", "Guten Tag, was kann ich für Sie tun?")
        await asyncio.sleep(1.8)
        assert len(leitung.anweisungen) == 2 and "Sie sprechen mit einer KI" in leitung.anweisungen[0]

    openai, speicher = spiele(e, tmp_path, drehbuch)
    assert len(openai.was("hangup")) == 1
    assert speicher.stand()["anrufe"][0]["ergebnis"] == "Beendet, weil der KI-Hinweis fehlte"


def test_stille_fuehrt_zu_nachfrage_und_abschied(e, tmp_path, schnell, monkeypatch):
    monkeypatch.setattr(gespraech, "STILLE", 1)

    async def drehbuch(openai, client, adresse):
        await klingeln(client, adresse, "live_e")
        leitung = await openai.leitung("live_e")
        await leitung.sagt("agent", GRUSS)
        await asyncio.sleep(7)
        assert ["noch da" in a or "Verabschiede" in a for a in leitung.anweisungen] == [True, True]

    openai, speicher = spiele(e, tmp_path, drehbuch)
    assert speicher.stand()["anrufe"][0]["ergebnis"] == "Niemand hat geantwortet"


def test_besetzt_und_falsche_signatur(e, tmp_path, schnell):
    voll = dataclasses.replace(e, max_gleichzeitig=1)

    async def drehbuch(openai, client, adresse):
        assert await klingeln(client, adresse, "live_x", geheimnis="whsec_ZmFsc2No") == 400
        await klingeln(client, adresse, "live_1")
        leitung = await openai.leitung("live_1")
        await klingeln(client, adresse, "live_2")
        await asyncio.sleep(0.2)
        await leitung.endet()

    openai, _ = spiele(voll, tmp_path, drehbuch)
    assert openai.was("reject") == [{"status_code": 486}]
    assert len(openai.was("accept")) == 1


def test_neustart_mitten_im_gespraech(e, tmp_path, schnell):
    openai = Nachbau()

    async def ablauf():
        async with laeuft(openai.app) as openai_adresse:
            client = openai.client(openai_adresse)
            async with laeuft(erstellen(e, client, Speicher(tmp_path / "test.db", e))) as adresse:
                await klingeln(client, adresse, "live_f")
                leitung = await openai.leitung("live_f")
                await leitung.sagt("agent", GRUSS)
                await asyncio.sleep(0.2)
            del openai.leitungen["live_f"]
            async with laeuft(erstellen(e, client, Speicher(tmp_path / "test.db", e))):
                leitung = await openai.leitung("live_f")
                await leitung.astra_ruft(
                    ("nachricht_aufnehmen", {"name": "Eva", "anliegen": "Rückruf", "telefon": None, "dringend": True})
                )
                assert (await leitung.ergebnisse())[0]["status"] == "notiert"
                await asyncio.sleep(1)
                assert not leitung.anweisungen  # der KI-Hinweis war vor dem Neustart schon gefallen
                await leitung.endet()
                await asyncio.sleep(0.2)

    asyncio.run(ablauf())
    stand = Speicher(tmp_path / "test.db", e).stand()
    assert stand["nachrichten"][0]["telefon"] == "+4915112345678"
    assert stand["anrufe"][0]["ergebnis"] == "Anrufer hat aufgelegt"


def test_abgerissene_verbindung_wird_wieder_aufgebaut(e, tmp_path, schnell):
    async def drehbuch(openai, client, adresse):
        await klingeln(client, adresse, "live_g")
        leitung = await openai.leitung("live_g")
        await leitung.sagt("agent", GRUSS)
        del openai.leitungen["live_g"]
        await leitung.ws.close(code=1011)
        leitung = await openai.leitung("live_g")
        await leitung.astra_ruft(
            ("nachricht_aufnehmen", {"name": "Eva", "anliegen": "Rückruf", "telefon": None, "dringend": False})
        )
        assert (await leitung.ergebnisse())[0]["status"] == "notiert"
        await leitung.endet()

    _, speicher = spiele(e, tmp_path, drehbuch)
    assert speicher.stand()["anrufe"][0]["ergebnis"] == "Anrufer hat aufgelegt"


def test_seite_nur_mit_passwort_und_nur_von_der_eigenen_adresse(e, tmp_path):
    async def drehbuch(openai, client, adresse):
        async with httpx2.AsyncClient(base_url=adresse) as h:
            assert (await h.get("/")).status_code == 401
            assert (await h.get("/api/stand", auth=("ich", "falsch"))).status_code == 401
            assert (await h.get("/api/stand", auth=("ich", "geheim"))).json()["betrieb"] == "Salon Lindenhof"
            fremd = await h.delete(
                "/api/termine/1", auth=("ich", "geheim"), headers={"Origin": "https://boese.example"}
            )
            assert fremd.status_code == 403
            assert (await h.delete("/api/anrufe/1", auth=("ich", "geheim"))).status_code == 422

    spiele(e, tmp_path, drehbuch)
