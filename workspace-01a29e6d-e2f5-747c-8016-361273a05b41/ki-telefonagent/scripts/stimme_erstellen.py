"""Legt aus prompts/eigene_stimme.toml eine eigene Stimme bei OpenAI an.

Start mit: python -m scripts.stimme_erstellen
Mehrmals starten lohnt sich: Jeder Lauf ergibt eine andere Stimme. Nimm die, die dir am besten gefällt.
"""

import sys
import tomllib

from openai import APIError, OpenAI

from app.einstellungen import WURZEL


def main() -> None:
    vorlage = tomllib.loads((WURZEL / "prompts" / "eigene_stimme.toml").read_text("utf-8"))
    try:
        stimme = OpenAI().audio.voices.create(
            type="prompt",
            model="auto",
            name=vorlage["name"],
            prompt=vorlage["beschreibung"].strip(),
            script_hint=vorlage["beispieltext"].strip(),
        )
    except APIError as f:
        sys.exit(f"OpenAI hat abgelehnt: {f.message}")
    print(f'Fertig. Trag in betrieb.toml unter [agent] ein:\n\nstimme = "{stimme.id}"\n\nund starte den Server neu.')


if __name__ == "__main__":
    main()
