import logging
import sys
from logging.handlers import RotatingFileHandler
from security import APP_DIR

log = logging.getLogger("filmana") # vrátí existující logger nazvaný filmana, nebo vytvoří nový, je to taková ústředna

def setup_logging(version: str) -> None:
    if log.handlers: return # pojistka proti napojení dvou handlerů zapisujících do jednoho souboru na logger, prostě ochrana proti zdvojeným řádkům
    try:
        handler = RotatingFileHandler(APP_DIR / "filmana.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8") # otevírá soubor logu, hlídá velikost max 1 mb, potom tvoří nový soubor a drží max 3 soubory, potom přepisuje, je to takový doručovatel který fyzicky zapisuje údaje z ústředny
    except OSError: # pokud spadne na úrovni OS, např oprávnění nebo plnýmu disku, prostě se tiše neprovede
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s")) # formát zápisů, čas, závažnost, zpráva
    log.addHandler(handler) # připojí logování k soubru aby věděl kam fyzicky zapisovat
    log.setLevel(logging.INFO) # všechno od závažnosti info se zapisuje
    
    def _handle_uncaught(t, v, tb): # zachytává neočekávané pády, předává type - třída výjimky, value - popis chyby, traceback - konkrétní soubory a čísla řádků chyby
        log.critical("Neošetřená chyba", exc_info=(t, v, tb)) # zapíše chybu do logu se závažnosti critical
        sys.__excepthook__(t, v, tb) # kvůli výpisu chyby do terminálu ve vývojovém prostředí
    
    sys.excepthook = _handle_uncaught # oznamuje pythonu že tahle funkce je záchytnej bod pro neošetřený výjimky v hlavním vlákně
    log.info("Start aplikace, verze %s", version) # zapíše se vždy při startu aplikace