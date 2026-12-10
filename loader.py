import openpyxl
import random
import math
from decimal import Decimal, InvalidOperation
import data_types as dt

def _is_empty_cell(val) -> bool: # náhrada za pd.isna()
    if val is None or val == "" or (isinstance(val, float) and math.isnan(val)):
        return True
    return False

def _get_cell(row_values: tuple, idx: int | None): # bezpečné čtení buňky v řádku
    if idx is None or idx >= len(row_values):
        return None
    return row_values[idx]
    
def _parse_exact_int(val) -> int | None: # náhrada za pd.to_numeric, převádí id a prioritu na čísla
    if isinstance(val, bool) or val is None:
        return None
    elif isinstance(val, int):
        return val
    elif isinstance(val, float) and not (math.isnan(val) or math.isinf(val)) and val.is_integer():
        return int(val)
    elif isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            if len(text) > 100: return None
            try:
                dec = Decimal(text)
            except InvalidOperation:
                return None
            _, digits, exp = dec.as_tuple()
            if not dec.is_finite() or not isinstance(exp, int) or len(digits) + exp > 50:
                return None
            if dec != int(dec): return None
            return int(dec)
    else:
        return None

def get_movie_categories(row_values: tuple, cat_indices: list[tuple[str, int]], excel_row, display_title, ignored_films) -> tuple[str, ...] | None:
    valid_cats = []
    truthy = {"true", "1", "1.0", "ano", "yes", "x", "y"}
    falsy = {"false", "0", "0.0", "ne", "no", "nan", "", "none", "n"}
    
    for cat, col_idx in cat_indices:
        raw_val = _get_cell(row_values, col_idx)
        if _is_empty_cell(raw_val):
            val = ""
        else:
            val = str(raw_val).strip().lower()
        
        if val in truthy:
            valid_cats.append(cat)
        elif val not in falsy:
            ignored_films.append(f"Řádek {excel_row}: '{display_title}' - Neplatná hodnota '{raw_val}' v kategorii '{cat}'.")
            return None # jakmile narazí na neplatnou hodnotu, ukončí celou funkci
        
    return tuple(valid_cats) #list s kategoriemi, do kterých daný film patří

def parse_headers(header_row: tuple | None) -> tuple[dict[str, int], list[str]]:
    required_cols = {'ID', 'Film', 'Priorita'}
    col_indices: dict[str, int] = {}
    
    if header_row is not None:
        for idx, col in enumerate(header_row):
            if col is None or isinstance(col, bool):
                continue
            col_name = str(col)
            if col_name.strip() == "" or col_name.startswith("Unnamed:"):
                continue
            if col_name in col_indices:
                raise ValueError("Některé sloupce mají duplicitní názvy.")
            col_indices[col_name] = idx
            
    if not required_cols.issubset(col_indices):  
        missing_cols = required_cols - set(col_indices)
        missing_str = ", ".join(missing_cols)
        raise ValueError(f"Vybraná databáze neobsahuje povinné sloupce. Chybí: {missing_str}")
    
    categories = [cat for cat in col_indices if cat not in required_cols and cat != "Dostupnost"]
    if not categories:
        raise ValueError("Databáze neobsahuje žádné sloupce s kategoriemi.")
    return col_indices, categories

def parse_region(val) -> tuple[str, ...]:
    if isinstance(val, bool):
        raise ValueError(f"Neplatná hodnota '{val}' ve sloupci 'Dostupnost'. Očekává se 'cz', 'sk', 'cz, sk' nebo prázdná hodnota.")
    if _is_empty_cell(val):
        return ("cz", "sk")
    
    cleaned_val = str(val).strip().lower()
    compact_val = "".join(cleaned_val.split())
    
    if not cleaned_val or cleaned_val == "nan" or compact_val in {"cz+sk", "cz/sk", "cz,sk", "cz;sk", "sk+cz", "sk/cz", "sk,cz", "sk;cz"}:
        return ("cz", "sk")
    if "cz" == cleaned_val:
        return ("cz",)
    elif "sk" == cleaned_val:
        return ("sk",)
    else:
        raise ValueError(f"Neplatná hodnota '{val}' ve sloupci 'Dostupnost'. Očekává se 'cz', 'sk', 'cz, sk' nebo prázdná hodnota.")

def load_database(file_path: str) -> tuple[list[dt.Film], list[dt.CategoryRule], list[str]]:
    ignored_films = []
    valid_films = []
    seen_ids = set()
    seen_titles_by_region: dict[str, set[str]] = {"cz": set(), "sk": set()}
    
    capacity_exceptions = {"Plná velikost 1": 1, "Plná velikost 2": 1, "Plná velikost 3": 1, "Náš výběr": 5}
    
    try:
        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
    except Exception as e:
        raise ValueError("Vybraný soubor nelze načíst. Ujistěte se, že jde o platnou databázi filmů ve formátu Excel.")
    
    try:
        ws = wb.active
        if ws is None: raise ValueError("Vybraný soubor neobsahuje žádný aktivní list.")
        rows_iter = ws.iter_rows(values_only=True)
        col_indices, categories = parse_headers(next(rows_iter, None))
        id_idx = col_indices["ID"]
        film_idx = col_indices["Film"]
        prio_idx = col_indices["Priorita"]
        reg_idx = col_indices.get("Dostupnost")
        cat_indices = [(cat, col_indices[cat]) for cat in categories]
    
        for excel_row, row_values in enumerate(rows_iter, start=2): # začíná se na 2. řádku, protože 1. je hlavička
            raw_id_val = _get_cell(row_values, id_idx)
            raw_title_val = _get_cell(row_values, film_idx)
            raw_prio_val = _get_cell(row_values, prio_idx)
        
            if _is_empty_cell(raw_id_val) and _is_empty_cell(raw_title_val) and _is_empty_cell(raw_prio_val):
                continue
            if _is_empty_cell(raw_title_val) or not str(raw_title_val).strip() or str(raw_title_val).strip().lower() == "nan" or isinstance(raw_title_val, bool):
                ignored_films.append(f"Řádek {excel_row}: Chybí název filmu.")
                continue
        
            raw_title = str(raw_title_val).strip()
            title_cf = raw_title.casefold() #casefold je agresivnější varianta lower(), prostě převede znaky na lowercase
        
            film_id = _parse_exact_int(raw_id_val)
            if film_id is None or film_id <= 0:
                ignored_films.append(f"Řádek {excel_row}: '{raw_title}' - ID musí být platné kladné celé číslo.")
                continue
            if film_id in seen_ids:
                ignored_films.append(f"Řádek {excel_row}: '{raw_title}' - Duplicitní ID ({film_id}).")
                continue
        
            priority = _parse_exact_int(raw_prio_val)
            if priority is None or not (1 <= priority <= 4):
                ignored_films.append(f"Řádek {excel_row}: '{raw_title}' - Priorita musí být celé číslo v rozsahu 1-4.")
                continue
        
            try:
                film_region = parse_region(_get_cell(row_values, reg_idx))
            except ValueError as e:
                ignored_films.append(f"Řádek {excel_row}: '{raw_title}' - {str(e)}")
                continue
        
            overlapping_regions = [reg for reg in film_region if title_cf in seen_titles_by_region[reg]]
            if overlapping_regions:
                reg_label = ", ".join(r.upper() for r in overlapping_regions)
                ignored_films.append(f"Řádek {excel_row}: '{raw_title}' - Duplicitní název filmu pro region {reg_label}.")
                continue
        
            film_cats = get_movie_categories(row_values, cat_indices, excel_row, raw_title, ignored_films)
            if film_cats is None:
                continue
        
            seen_ids.add(film_id)
            for reg in film_region:
                seen_titles_by_region[reg].add(title_cf)
            new_film = dt.Film(id = film_id, title = raw_title, priority = priority, categories = film_cats, region = film_region)
            valid_films.append(new_film)
    finally:
        wb.close()
        
    if not valid_films:
        raise ValueError("Databáze neobsahuje žádný platný film k zařazení.")
    
    random.shuffle(valid_films)
    category_rules = [dt.CategoryRule(name = cat, capacity = capacity_exceptions.get(cat, 10)) for cat in categories]
    
    for rule in category_rules:
        if not 0 <= rule.capacity <= 10:
            raise ValueError(f"Kapacita kategorie '{rule.name}' je nastavena na {rule.capacity}, ale systémový limit je 0 až 10 okýnek.")
        
    return valid_films, category_rules, ignored_films