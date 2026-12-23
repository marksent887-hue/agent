"""Start mit: python -m app"""

import logging
import os
import sys

import uvicorn

from .einstellungen import Einstellungsfehler, laden


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for laut in ("httpx", "httpx2"):
        logging.getLogger(laut).setLevel(logging.WARNING)
    for name in ("OPENAI_API_KEY", "SEITEN_PASSWORT"):
        if not os.getenv(name):
            sys.exit(f"{name} fehlt. Kopiere .env.example nach .env und trage den Wert ein.")
    if len(os.environ["SEITEN_PASSWORT"]) < 10:
        sys.exit(
            "SEITEN_PASSWORT braucht mindestens 10 Zeichen. Auf der Seite stehen Namen und Nummern deiner Anrufer."
        )
    try:
        laden()
    except Einstellungsfehler as f:
        sys.exit(str(f))
    uvicorn.run(
        "app.server:erstellen",
        factory=True,
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
        access_log=False,
    )


main()
