import logging
import sys
from logging.handlers import RotatingFileHandler
from security import APP_DIR

log = logging.getLogger("filmana")

def setup_logging(version: str) -> None:
    handler = RotatingFileHandler(APP_DIR / "filmana.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    sys.excepthook = lambda t, v, tb: log.critical("Neošetřená chyba", exc_info=(t, v, tb))
    log.info("Start aplikace, verze %s", version)