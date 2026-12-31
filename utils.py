import sys
from pathlib import Path

def get_resource_path(relative_path: str) -> str: 
    if hasattr(sys, '_MEIPASS'): # ptá se, jestli běží jako sbalené exe, pokud jo tak v sys._meipass leží cesta např. ke složce img kterou si vytvořil windows při spuštění; pokud ne tak ji hledá v normální složce img
        base_path = Path(getattr(sys, '_MEIPASS'))
    else:
        base_path = Path(__file__).resolve().parent # v __file__ obsahuje cestu k tomuhle souboru, resolve převede na absolutní cestu, parent odřízne název souboru a nechá jen cestu
    return (base_path / relative_path).as_posix() # as_posix předělává slashes z back na forward, aby to bylo univerzální mezi systémy a další

def normalize_url(url: object) -> str:
    return "" if url is None else str(url).strip().rstrip("/")