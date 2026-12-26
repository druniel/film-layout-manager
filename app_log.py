import logging
import sys
from logging.handlers import RotatingFileHandler
from security import APP_DIR

log = logging.getLogger("filmana")

def setup_logging(version: str) -> None:
    if log.handlers: return
    try:
        handler = RotatingFileHandler(APP_DIR / "filmana.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    except OSError:
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    
    def _handle_uncaught(t, v, tb):
        log.critical("Neošetřená chyba", exc_info=(t, v, tb))
        sys.__excepthook__(t, v, tb)
    
    sys.excepthook = _handle_uncaught
    log.info("Start aplikace, verze %s", version)