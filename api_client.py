import time
import requests
from requests.exceptions import HTTPError, RequestException
from PySide6.QtCore import QThread, Signal

class TokenExpiredError(Exception):
    pass

class UncertainRequestError(Exception):
    pass

class ApiWorker(QThread):
    success = Signal(str)
    error = Signal(str, dict)
    token_expired = Signal(dict)
    
    def __init__(self, api_url, token, homepage, payload, recovery_state = None):
        super().__init__()
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.homepage = homepage
        self.payload = payload
        self.state = recovery_state if recovery_state and isinstance(recovery_state, dict) and recovery_state.get("api_url") == self.api_url and recovery_state.get("homepage") == self.homepage and recovery_state.get("payload") == self.payload else {"draft_id": None, "completed_sections": [], "api_url": self.api_url, "homepage": self.homepage, "payload": self.payload} # pokud appka předtím spadla a uživatel teď chce poslat data na stejnou homepage, tak se načte minulý stav - draft id a to co se už stihlo odeslat, jinak se vytvoří nový prázdný stav
        
    def _make_request(self, method: str, endpoint: str, retry: bool = True, **kwargs):
        url = f"{self.api_url}{endpoint}"
        
        if "headers" not in kwargs:
            kwargs["headers"] = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json", "Accept-Language": "cs"}
            
        max_retries = 3 if retry else 1
        last_error = None
        
        for attempt in range(max_retries):
            try:
                response = requests.request(method, url, timeout = 10, **kwargs)
                response.raise_for_status()
                return response.json()
            except HTTPError as e:
                if e.response is None:
                    raise UncertainRequestError(f"Chyba komunikace (bez odpovědi serveru): {e}")
                status = e.response.status_code
                if status == 401:
                    raise TokenExpiredError()
                elif status == 403:
                    raise Exception("Chyba oprávnění: Nemáte přístup k této akci.")
                elif status == 429:
                    if retry and attempt < max_retries - 1:
                        try:
                            retry_time = int(e.response.headers.get("Retry-After", 5))
                        except (ValueError, TypeError):
                            retry_time = 5
                        retry_time = min(max(retry_time, 1), 30)
                        last_error = e
                        time.sleep(retry_time)
                        continue
                    else:
                        raise Exception("Chyba API (429): Server je přetížen, zkuste to prosím později.")
                elif status >= 500:
                    last_error = e
                else:
                    raise Exception(f"Chyba API ({status}): {e.response.text}")
            except (RequestException, ValueError) as e:
                last_error = e
                
            if retry and attempt < max_retries - 1:
                time.sleep(2)
        
        raise UncertainRequestError(f"Chyba komunikace s API: {max_retries} pokusů selhalo. Poslední chyba: {last_error}")
        
    def run(self):
        try:
            for section_name, plays_list in self.payload.items():
                if not all(isinstance(film_id, int) for film_id in plays_list):
                    raise Exception(f"Kritická chyba: Do sekce '{section_name}' se snažíte odeslat nečíselné ID.")
                if len(plays_list) != len(set(plays_list)):
                    raise Exception(f"Kritická chyba: Do sekce '{section_name}' se snažíte odeslat duplicitní ID.")
                
            country_map = {"cz": 60, "sk": 202}
            if self.homepage not in country_map:
                raise Exception(f"Kritická chyba: Neplatný region '{self.homepage}'. Očekává se 'cz' nebo 'sk'.")
            country_id = country_map[self.homepage]
            prepared_updates = []
            
            if not self.state["draft_id"]: # začíná tvořit nový draft
                homepages_data = self._make_request("GET", f"/admin/homepages?country={country_id}")
                if not homepages_data:
                    raise Exception("Pro tuto zemi nebyla nalezena žádná homepage.")    
                if len(homepages_data) > 1:
                    raise Exception("Server vrátil více homepages. Výběr není jednoznačný.")
                homepage_info = homepages_data[0]
                if homepage_info.get("draft"):
                    raise Exception("V CMS je už aktivní draft.")

                current_id = homepage_info["current"]["id"]
                current_name = homepage_info["current"]["name"]
                current_detail = self._make_request("GET", f"/admin/homepages/{current_id}")
                server_section_names = [s.get("name") for s in current_detail.get("sections", [])]
            
                for cat_name in self.payload.keys(): # Ověří, že všechny kategorie z aplikace fyzicky existují v redakčním systému
                    occurrences = server_section_names.count(cat_name)
                    if occurrences == 0:
                        raise Exception(f"Kategorie '{cat_name}' na aktuální homepage neexistuje.")
                    elif occurrences > 1:
                        raise Exception(f"Kategorie '{cat_name}' se na homepage vyskytuje vícekrát ({occurrences}x). Mapování není jednoznačné.")
            
                draft_payload = {"country": country_id, "name": current_name, "template": current_id} # základ pro draft
                
                try:
                    draft_data = self._make_request("POST", "/admin/homepages", retry = False, json = draft_payload) # požadavek na vytvoření draftu, neopakuje se při chybě, aby se nevytvořilo draftů víc
                    if not (isinstance(draft_data,dict) and type(draft_data.get("id")) is int and draft_data["id"] > 0):
                        raise UncertainRequestError("Při odesílání požadavku na vytvoření draftu server vrátil neplatnou odpověď.")
                except UncertainRequestError as e: # Pokud vytvoření selhalo, zkusíme zjistit, jestli se draft náhodou nevytvořil (např. chyba spojení při přijímání odpovědi)
                    try:
                        check_data = self._make_request("GET", f"/admin/homepages?country={country_id}")
                    except Exception:
                        self.state["post_uncertain"] = True
                        raise Exception(f"Při vytváření draftu došlo k chybě spojení. Nelze ověřit stav draftu. Detail: {str(e)}")
                    if not (isinstance(check_data, list) and len(check_data) == 1 and isinstance(check_data[0], dict) and "draft" in check_data[0] and (check_data[0]["draft"] is None or isinstance(check_data[0]["draft"], dict))):
                        self.state["post_uncertain"] = True
                        raise Exception(f"Při vytváření draftu došlo k chybě spojení. Nelze ověřit stav draftu. Detail: {str(e)}")
                    if check_data[0]["draft"] is not None:
                        found_id = check_data[0]["draft"].get("id")
                        self.state["post_uncertain"] = True
                        self.state["uncertain_draft_id"] = found_id
                        raise Exception(f"Při vytváření draftu došlo k chybě spojení. Draft byl ale mezitím vytvořen (ID {found_id}) a nelze ověřit, zda patří k tomuto přenosu. Zkontrolujte v CMS.")
                    
                    raise Exception(f"Nepodařilo se vytvořit draft. Detail: {str(e)}")
                    
                new_draft_id = draft_data["id"]
                self.state["draft_id"] = new_draft_id # Uloží ID draftu do paměti (pro případ pádu aplikace)
                verify_hp_data = self._make_request("GET", f"/admin/homepages?country={country_id}")
                if not verify_hp_data or len(verify_hp_data) > 1:
                    self.state["draft_id"] = None
                    raise Exception("Chyba vazby: Nepodařilo se jednoznačně ověřit stav homepage.")
                
                v_hp = verify_hp_data[0]
                
                if not v_hp.get("draft") or v_hp["draft"]["id"] != new_draft_id:
                    self.state["draft_id"] = None
                    raise Exception("Chyba vazby: Nový draft se nepropsal jako aktivní draft dané homepage.")
                if v_hp["current"]["id"] != current_id:
                    self.state["draft_id"] = None
                    raise Exception("Chyba vazby: Během tvorby draftu se změnila aktuální produkční verze.")
                if v_hp["draft"].get("date_published_from") is not None:
                    self.state["draft_id"] = None
                    raise Exception("Chyba vazby: Nový draft byl mezitím publikován.")
            else: # Draft už existuje (aplikace dříve spadla a teď se obnovuje)
                homepages_data = self._make_request("GET", f"/admin/homepages?country={country_id}")
                if not homepages_data:
                    self.state["draft_id"] = None
                    self.state["completed_sections"] = []
                    raise Exception("Pro tuto zemi nebyla nalezena žádná homepage.")    
                if len(homepages_data) > 1:
                    self.state["draft_id"] = None
                    self.state["completed_sections"] = []
                    raise Exception("Server vrátil více homepages. Výběr není jednoznačný.")
                homepage_info = homepages_data[0]
                if not homepage_info.get("draft"):
                    self.state["draft_id"] = None
                    self.state["completed_sections"] = []
                    raise Exception("Přerušený draft byl pravděpodobně smazán nebo publikován.")
                if homepage_info["draft"]["id"] != self.state["draft_id"]:
                    self.state["draft_id"] = None
                    self.state["completed_sections"] = []
                    raise Exception("Na serveru byl mezitím vytvořen jiný draft. Nelze pokračovat.")
                
                draft_data = self._make_request("GET", f"/admin/homepages/{self.state['draft_id']}") # Stáhne data rozpracovaného draftu
                if draft_data.get("country") != country_id:
                    self.state["draft_id"] = None
                    self.state["completed_sections"] = []
                    raise Exception("Kritická chyba integrity: Přerušený draft patří k jiné zemi. Nelze pokračovat.")
                if draft_data.get("date_published_from") is not None:
                    self.state["draft_id"] = None
                    self.state["completed_sections"] = []
                    raise Exception("Přerušený draft již byl mezitím publikován. Nelze pokračovat.")
            
            for section in draft_data.get("sections", []): # příprava dat pro aktualizaci sekcí, provádí se u nového i navazovaného draftu
                section_name = section.get("name")
                section_id = section.get("id")
                is_landing_page = section.get("landing_page", False)
                
                if section_name in self.payload and section_id not in self.state["completed_sections"]: # Řeší jen sekce v payloadu, a ty, které ještě nebyly úspěšně odeslány
                    section_detail = self._make_request("GET", f"/admin/sections/{section_id}")
                    if section_detail.get("homepage") != self.state["draft_id"]:
                        raise Exception(f"Kritická chyba integrity: Sekce '{section_name}' (ID {section_id}) nepatří k našemu draftu (ID {self.state['draft_id']}).")
                    valid_ids = set() 
                    limit = 100
                    offset = 0
                    while True: # stáhne povolené filmy pro danou sekci, max 100 položek naráz
                        hints_data = self._make_request("GET", f"/admin/sections/{section_id}/hints?limit={limit}&offset={offset}")
                        if not hints_data:
                            break
                        
                        valid_ids.update({item["id"] for item in hints_data})
                        
                        if len(hints_data) < limit: # pokud se vrátilo míň než 100 položek, je to konec
                            break
                        
                        offset += limit
                        
                    plays_list = self.payload[section_name]
                    
                    for film_id in plays_list: # Zkontroluje, že každý film, který chceme odeslat, redakční systém v této sekci dovolí
                        if film_id not in valid_ids:
                            raise Exception(f"Validace selhala u sekce '{section_name}': Film s ID {film_id} neexistuje, nebo do této kategorie žánrově nepatří. Zkontrolujte zdrojový Excel.")
                    
                    custom_names_list = [{"id": i["play_id"], "name": custom_name} for i in section_detail.get("items", []) for custom_name in i.get("custom_names", []) if i["play_id"] in plays_list] # Zachová existující "custom_names" (vlastní popisky filmů)
                    update_payload = {"custom_names": custom_names_list, "landing_page": is_landing_page, "names": section_detail.get("names", []), "plays": plays_list} # data co půjdou na server
                    prepared_updates.append((section_id, update_payload))
            
            for section_id, update_payload in prepared_updates: # odesílání na server
                self._make_request("PUT", f"/admin/sections/{section_id}", json = update_payload)
                self.state["completed_sections"].append(section_id)
                    
            verify_draft = self._make_request("GET", f"/admin/homepages/{self.state['draft_id']}") # stahuje data ze serveru pro zpětnou kontrolu
            if verify_draft.get("date_published_from") is not None:
                self.state["draft_id"] = None
                self.state["completed_sections"] = []
                raise Exception("Kritická chyba: Draft byl publikován!")
            
            server_sections = {s.get("name"): s for s in verify_draft.get("sections", [])}
            
            for name, expected_plays in self.payload.items(): # kontrola že data na serveru = odeslaná data
                if name not in server_sections:
                    raise Exception(f"Kritická chyba: Sekce '{name}' na serveru neexistuje.")
                
                actual_section = server_sections[name]
                uploaded_plays = [i["play_id"] for i in actual_section.get("items", [])]
                
                if uploaded_plays != expected_plays:
                    raise Exception(f"Ověření selhalo! Sekce '{name}' na serveru se neshoduje s odeslanými daty.")
                if actual_section.get("id") not in self.state["completed_sections"]:
                    raise Exception(f"Kritická chyba: Sekce '{name}' nebyla aktualizována.")
            
            self.success.emit(f"Data pro zemi {self.homepage.upper()} byla úspěšně odeslána!\n\nDraft ID: {self.state['draft_id']}\n\nDraft nyní čeká v CMS. Zkontrolujte změny a ručně jej publikujte.")
           
        except TokenExpiredError:
            self.token_expired.emit(self.state)
        except Exception as e:
            self.error.emit(str(e), self.state)