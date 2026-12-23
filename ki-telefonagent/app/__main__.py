from __future__ import annotations

import logging
import os
import sys

import uvicorn


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for laut in ("httpx", "httpx2"):
        logging.getLogger(laut).setLevel(logging.WARNING)
    if not (os.getenv("AI_GATEWAY_API_KEY") or os.getenv("OPENAI_API_KEY")):
        sys.exit(
            "Es fehlt ein Schlüssel. Kopiere .env.example nach .env und trage AI_GATEWAY_API_KEY ein "
            "(kostenlos testen) oder OPENAI_API_KEY (mit Guthaben)."
        )
    if not os.getenv("SEITEN_PASSWORT"):
        sys.exit("SEITEN_PASSWORT fehlt. Kopiere .env.example nach .env und trage den Wert ein.")
    if len(os.environ["SEITEN_PASSWORT"]) < 10:
        sys.exit(
            "SEITEN_PASSWORT braucht mindestens 10 Zeichen. Auf der Seite stehen Namen und Nummern deiner Anrufer."
        )
    uvicorn.run("app.server:app", host="127.0.0.1", port=8000, reload=False)


if __name__ == "__main__":
    main()
