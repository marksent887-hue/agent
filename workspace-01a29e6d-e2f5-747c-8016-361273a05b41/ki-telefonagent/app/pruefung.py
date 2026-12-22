"""Astra hört sich ein aufgenommenes Testgespräch an und sagt, was den Agenten noch verrät."""

from __future__ import annotations

import asyncio
import base64
import io
import wave

from openai import AsyncOpenAI, NotFoundError

from .einstellungen import Einstellungen, prompt

HOECHSTENS = 5 * 60  # Sekunden, die Astra anhört

AUFTRAG = """Das ist ein Testgespräch am Telefon. Linker Kanal: der Tester. Rechter Kanal: der KI-Agent.
Der Agent soll klingen wie ein aufmerksamer Mensch am Empfang. Bewerte nur den Agenten, nicht den Tester.

Prüfe:
1. Tempo: Reagiert er schnell genug? Miss die längste Pause vor einer Antwort.
2. Zuhören: Kommen kurze Hörsignale an passenden Stellen, oder fehlen sie, sind sie zu viel, immer gleich?
3. Unterbrechungen: Hört er sofort auf, wenn der Tester spricht? Fällt er selbst ins Wort?
4. Gefühl: Passen Lachen, Mitgefühl und Ernst zum Anlass? Klingt etwas gespielt oder kommt zu spät?
5. Sprache: Was klingt nach Ansage, Schriftdeutsch oder Wiederholung?
6. Aussprache: Sind Namen, Zahlen und Uhrzeiten richtig betont?

Antworte auf Deutsch, ohne Markdown, in dieser Form:
Erste Zeile: eine Note von 1 bis 10 und ein Satz Begründung.
Dann höchstens fünf Beobachtungen, jede mit Zeitpunkt (Minute:Sekunde) und Zitat.
Zum Schluss höchstens drei Änderungen für die Regieanweisung, jeweils als fertiger Satz zum Einfügen.

Das ist die aktuelle Regieanweisung:

"""


async def bewerten(client: AsyncOpenAI, e: Einstellungen, session_id: str) -> str:
    ton = base64.b64encode(_kuerzen(await _aufnahme(client, session_id))).decode()
    antwort = await client.responses.create(
        model="gpt-6.3-astra",  # das einzige OpenAI-Modell, das Aufnahmen anhören kann
        reasoning={"effort": "medium"},
        store=False,
        input=[
            {
                "role": "user",
                "content": [
                    {"type": "input_audio", "audio_url": f"data:audio/wav;base64,{ton}"},
                    {"type": "input_text", "text": AUFTRAG + prompt("stimme.md", e, nummer_bekannt=False)},
                ],
            }
        ],
    )
    return antwort.output_text


async def _aufnahme(client: AsyncOpenAI, session_id: str) -> bytes:
    for _ in range(8):  # direkt nach dem Auflegen ist die Aufnahme noch nicht fertig
        try:
            return (await client.live.sessions.download_recording(session_id)).content
        except NotFoundError:
            await asyncio.sleep(3)
    return (await client.live.sessions.download_recording(session_id)).content


def _kuerzen(wav: bytes) -> bytes:
    ziel = io.BytesIO()
    with wave.open(io.BytesIO(wav)) as quelle, wave.open(ziel, "wb") as neu:
        neu.setparams(quelle.getparams())
        neu.writeframes(quelle.readframes(HOECHSTENS * quelle.getframerate()))
    return ziel.getvalue()
