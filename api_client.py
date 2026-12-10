import os
import json
import time
import copy
import uuid
import tempfile
from pathlib import Path
from typing import Any
from datetime import datetime, timezone
import requests
from requests.exceptions import HTTPError, RequestException
from PySide6.QtCore import QThread, Signal
import security

SECTION_META_KEYS = ("type", "section_type", "kind", "genre", "genres", "genre_id", "category", "categories", "filter", "landing_page")
AUTOMATIC_SECTION_TYPES = frozenset({"POPULAR", "WATCHING", "NEWEST", "ORIGINALS", "WATCHLIST"})
TRANSIENT_STATE_KEYS = ("preserve_recovery", "conflict_detected", "draft_invalidated", "post_uncertain", "uncertain_draft_id", "persist_failed")

class TokenExpiredError(Exception):
    pass

class UncertainRequestError(Exception):
    pass

class DeterministicHttpError(Exception):
    pass

class _PutAlreadyApplied(Exception):
    pass

def clean_persisted_state(state: dict[str, Any]) -> dict[str, Any]:
    return {k: copy.deepcopy(v) for k, v in state.items() if k not in TRANSIENT_STATE_KEYS}

def save_recovery_file_atomic(file_path: Path, state: dict[str, Any]) -> None:
    clean_state = clean_persisted_state(state)
    payload_text = json.dumps(clean_state, ensure_ascii=False, indent=4)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=str(file_path.parent), prefix=f"{file_path.stem}_", suffix=".tmp", delete=False) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(payload_text)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(str(tmp_path), str(file_path))
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise

def _is_valid_map_and_snaps(data: dict[str, Any], rec_payload: dict[str, Any], rec_done: list[int]) -> bool:
    rec_map = data.get("section_map")
    in_flight_sec = data.get("in_flight_section")
    if rec_map is not None:
        if not isinstance(rec_map, dict) or set(rec_map.keys()) != set(rec_payload.keys()):
            return False
        map_vals = list(rec_map.values())
        if not all(type(sid) is int and sid > 0 for sid in map_vals) or len(set(map_vals)) != len(map_vals):
            return False
        if not all(sid in map_vals for sid in rec_done):
            return False
    if in_flight_sec is not None:
        if not (type(in_flight_sec) is int and in_flight_sec > 0) or in_flight_sec in rec_done:
            return False
        if isinstance(rec_map, dict) and in_flight_sec not in rec_map.values():
            return False
    for snap_key in ("section_snapshots", "completed_snapshots"):
        snap_dict = data.get(snap_key)
        if snap_dict is not None:
            if not isinstance(snap_dict, dict) or not all(isinstance(k, str) and isinstance(v, dict) for k, v in snap_dict.items()):
                return False
    return True

def is_same_recovery_owner(state_a: Any, state_b: Any) -> bool:
    if not isinstance(state_a, dict) or not isinstance(state_b, dict):
        return False
    op_a = state_a.get("operation_id")
    op_b = state_b.get("operation_id")
    if isinstance(op_a, str) and op_a.strip() and isinstance(op_b, str) and op_b.strip():
        return op_a == op_b
    return (str(state_a.get("api_url", "")).strip().rstrip("/") == str(state_b.get("api_url", "")).strip().rstrip("/") and state_a.get("homepage") == state_b.get("homepage") and state_a.get("source_id") == state_b.get("source_id") and state_a.get("draft_id") == state_b.get("draft_id") and state_a.get("payload") == state_b.get("payload"))

def is_valid_recovery_data(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    op_id = data.get("operation_id")
    if op_id is not None and (not isinstance(op_id, str) or not op_id.strip()):
        return False
    rec_url = data.get("api_url")
    rec_hp = data.get("homepage")
    rec_draft = data.get("draft_id")
    rec_source = data.get("source_id")
    rec_payload = data.get("payload")
    rec_done = data.get("completed_sections")
    post_in_flight = data.get("post_in_flight", False)

    if rec_hp not in ("cz", "sk") or not isinstance(rec_url, str) or not rec_url.strip():
        return False
    if not (type(rec_source) is int and rec_source > 0) or type(post_in_flight) is not bool:
        return False
    if not isinstance(rec_payload, dict) or not rec_payload or not isinstance(rec_done, list):
        return False
    if not all(type(sid) is int and sid > 0 for sid in rec_done):
        return False
    for cat_key, f_list in rec_payload.items():
        if not isinstance(cat_key, str) or not cat_key.strip() or not isinstance(f_list, list):
            return False
        if not all(type(fid) is int and fid > 0 for fid in f_list) or len(f_list) != len(set(f_list)):
            return False
    if post_in_flight:
        if rec_draft is not None or rec_done or data.get("section_map") is not None or data.get("in_flight_section") is not None:
            return False
    elif not (type(rec_draft) is int and rec_draft > 0 and rec_draft != rec_source):
        return False
    return _is_valid_map_and_snaps(data, rec_payload, rec_done)

class ApiWorker(QThread):
    success = Signal(str)
    error = Signal(str, dict)
    token_expired = Signal(dict)
    status_info = Signal(str)
    state_persisted = Signal(dict)
    
    def __init__(self, api_url, token, homepage, payload, recovery_state = None, recovery_file: Path | str | None = None):
        super().__init__()
        self.api_url = api_url.strip().rstrip("/")
        self.token = token
        self.homepage = homepage
        self.payload = payload
        self.is_recovery = recovery_state is not None
        self.recovery_input = copy.deepcopy(recovery_state)
        self.recovery_file = Path(recovery_file) if recovery_file is not None else (security.APP_DIR / "recovery_state.json")
        self._last_etag: str | None = None
        self._session: requests.Session | None = None
        self._template_section_ids: set[int] = set()
        self._template_sections_raw: list[dict[str, Any]] = []
        self._operation_id: str = (recovery_state["operation_id"] if isinstance(recovery_state, dict) and isinstance(recovery_state.get("operation_id"), str) and recovery_state["operation_id"].strip()else uuid.uuid4().hex)
        self.state: dict[str, Any]
        if not self.is_recovery:
            self.state = {"operation_id": self._operation_id, "source_id": None, "draft_id": None, "post_in_flight": False, "in_flight_section": None, "completed_sections": [], "section_map": None, "section_snapshots": {}, "completed_snapshots": {}, "api_url": self.api_url, "homepage": self.homepage, "payload": self.payload,}
        else:
            self.state = {"preserve_recovery": True}

    def _check_recovery_file_ownership(self) -> bool:
        if not self.recovery_file.exists():
            return True
        try:
            existing = json.loads(self.recovery_file.read_text(encoding="utf-8"))
        except Exception:
            return False
        compare_target = self.recovery_input if (self.is_recovery and isinstance(self.recovery_input, dict)) else self.state
        return is_same_recovery_owner(existing, compare_target)

    def _persist_state(self) -> None:
        if self.recovery_file.exists() and not self._check_recovery_file_ownership():
            self.state["preserve_recovery"] = True
            self.state["persist_failed"] = True
            raise Exception("Na disku již existuje jiný uložený rozpracovaný přenos. " "Zápis byl zastaven, aby nedošlo k přepsání cizí obnovy.")
        clean_state = clean_persisted_state(self.state)
        try:
            save_recovery_file_atomic(self.recovery_file, clean_state)
        except Exception as e:
            self.state["persist_failed"] = True
            raise Exception(f"Kritická chyba ukládání stavu přenosu na disk: {e}")
        self.state_persisted.emit(copy.deepcopy(clean_state))

    def _clear_persisted_state(self) -> None:
        if self.recovery_file.exists() and not self._check_recovery_file_ownership():
            return
        try:
            self.recovery_file.unlink(missing_ok=True)
        except OSError:
            pass
        self.state_persisted.emit({})
            
    def _is_currently_published(self, hp_obj: Any) -> bool:
        if not isinstance(hp_obj, dict):
            return False
        pub_from = hp_obj.get("date_published_from")
        if not isinstance(pub_from, str) or not pub_from.strip():
            return False
        try:
            dt_from = datetime.fromisoformat(pub_from.strip().replace("Z", "+00:00"))
        except ValueError:
            return False
        now_from = datetime.now(timezone.utc) if dt_from.tzinfo is not None else datetime.now()
        if dt_from > now_from:
            return False

        pub_to = hp_obj.get("date_published_to")
        if pub_to is not None:
            if not isinstance(pub_to, str) or not pub_to.strip():
                return False
            try:
                dt_to = datetime.fromisoformat(pub_to.strip().replace("Z", "+00:00"))
            except ValueError:
                return False
            now_to = datetime.now(timezone.utc) if dt_to.tzinfo is not None else datetime.now()
            if dt_to <= now_to:
                return False
        return True
    
    def _is_unpublished_draft(self, hp_obj: Any, require_explicit: bool = True) -> bool:
        if not isinstance(hp_obj, dict) or hp_obj.get("date_published_to") is not None:
            return False
        if require_explicit:
            return ("date_published_from" in hp_obj and hp_obj["date_published_from"] is None)
        return ("date_published_from" not in hp_obj or hp_obj["date_published_from"] is None)
    
    def _describe_publication_state(self, hp_obj: Any) -> str:
        if not isinstance(hp_obj, dict):
            return "invalid"
        if "date_published_from" not in hp_obj:
            return "missing"
        pub_from = hp_obj.get("date_published_from")
        pub_to = hp_obj.get("date_published_to")
        if pub_from is None and pub_to is None:
            return "unpublished"
        if isinstance(pub_from, str) and pub_from.strip():
            try:
                dt_from = datetime.fromisoformat(pub_from.strip().replace("Z", "+00:00"))
                now_from = datetime.now(timezone.utc) if dt_from.tzinfo is not None else datetime.now()
                if dt_from > now_from:
                    return "scheduled"
            except ValueError:
                return "invalid"
        if self._is_currently_published(hp_obj):
            return "published"
        return "expired_or_invalid"

    def _raise_unexpected_draft_pub_state(self, hp_obj: Any, prefix: str, suffix: str = "") -> None:
        pub_state = self._describe_publication_state(hp_obj)
        if pub_state == "missing":
            raise Exception(f"{prefix} neobsahuje povinný průkaz stavu publikace ('date_published_from': null){suffix}.")
        if pub_state == "scheduled":
            raise Exception(f"{prefix} má naplánovanou publikaci na budoucí čas{suffix}.")
        if pub_state == "published":
            raise Exception(f"{prefix} je již publikován{suffix}.")
        raise Exception(f"{prefix} má nastavené nebo neplatné datum publikace{suffix}.")

    def _raise_unusable_source_pub_state(self, hp_obj: Any, label: str = "Zdrojová homepage v CMS") -> None:
        pub_state = self._describe_publication_state(hp_obj)
        if pub_state == "scheduled":
            raise Exception(f"Kritická chyba integrity: {label} zatím není publikovaná (je pouze naplánovaná do budoucna).")
        raise Exception(f"Kritická chyba integrity: {label} není skutečně publikovaná.")
    
    def _invalidate_draft_state(self) -> None:
        self._clear_persisted_state()
        self.state["draft_id"] = None
        self.state["source_id"] = None
        self.state["post_in_flight"] = False
        self.state["in_flight_section"] = None
        self.state["completed_sections"] = []
        self.state["section_map"] = None
        self.state["section_snapshots"] = {}
        self.state["completed_snapshots"] = {}
        self.state.pop("conflict_detected", None)
        self.state["draft_invalidated"] = True

    def _compare_section_metadata(
        self,
        cat_name: str,
        sec_a: dict[str, Any],
        sec_b: dict[str, Any],
        context_label: str,
        require_same_keys: bool = False,
    ) -> None:
        for key in SECTION_META_KEYS:
            in_a = key in sec_a
            in_b = key in sec_b
            if require_same_keys and (in_a != in_b):
                self.state["conflict_detected"] = True
                raise Exception(f"Konflikt nebo neshoda typu/parametru u sekce '{cat_name}' ({context_label}): chybějící atribut '{key}'.")
            if in_a and in_b and sec_a[key] != sec_b[key]:
                self.state["conflict_detected"] = True
                raise Exception(
                    f"Konflikt nebo neshoda typu/žánru u sekce '{cat_name}' ({context_label}): "
                    f"hodnota '{key}' se liší ({sec_a[key]!r} vs. {sec_b[key]!r})."
                )

    def _extract_template_sections(self, current_detail: dict[str, Any]) -> dict[str, dict[str, Any]]:
        raw_sections = current_detail.get("sections")
        if not isinstance(raw_sections, list):
            raise Exception("Kritická chyba integrity: Zdrojová homepage neobsahuje platný seznam sekcí.")
        seen_ids: set[int] = set()
        for s in raw_sections:
            if not isinstance(s, dict):
                raise Exception("Kritická chyba integrity: Zdrojová homepage obsahuje neplatný záznam sekce.")
            sid = s.get("id")
            if not (type(sid) is int and sid > 0) or sid in seen_ids:
                raise Exception("Kritická chyba integrity: Zdrojová homepage obsahuje neplatné nebo duplicitní ID sekce.")
            seen_ids.add(sid)
            
        self._template_section_ids = set(seen_ids)
        self._template_sections_raw = copy.deepcopy(raw_sections)
        template_by_cat: dict[str, dict[str, Any]] = {}
        for cat_name in self.payload.keys():
            matches = [s for s in raw_sections if isinstance(s, dict) and s.get("name") == cat_name]
            if len(matches) == 0:
                raise Exception(f"Kategorie '{cat_name}' na aktuální homepage neexistuje.")
            if len(matches) > 1:
                raise Exception(f"Kategorie '{cat_name}' se na homepage vyskytuje vícekrát ({len(matches)}x). Mapování není jednoznačné.")
            template_by_cat[cat_name] = matches[0]
        return template_by_cat

    def _verify_full_clone_structure(self, draft_detail: dict[str, Any]) -> None:
        if not self._template_sections_raw:
            return
        draft_sections = draft_detail.get("sections")
        if not isinstance(draft_sections, list):
            raise Exception("Kritická chyba integrity: Cílový draft neobsahuje platný seznam sekcí.")
        if len(draft_sections) != len(self._template_sections_raw):
            self.state["conflict_detected"] = True
            raise Exception(
                f"Konflikt nebo neúplný klon v CMS: Počet sekcí v draftu ({len(draft_sections)}) "
                f"neodpovídá zdrojové předloze ({len(self._template_sections_raw)})."
            )

        modified_ids = set(self.state.get("completed_sections", []))
        if type(self.state.get("in_flight_section")) is int:
            modified_ids.add(self.state["in_flight_section"])

        for idx, (t_sec, d_sec) in enumerate(zip(self._template_sections_raw, draft_sections), start=1):
            if not isinstance(t_sec, dict) or not isinstance(d_sec, dict):
                raise Exception("Kritická chyba integrity: Neplatný záznam sekce při kontrole klonu.")
            if d_sec.get("id") in self._template_section_ids:
                self.state["conflict_detected"] = True
                raise Exception(f"Kritická chyba integrity: Sekce v draftu (ID {d_sec.get('id')}) sdílí ID s publikovanou předlohou.")
            if t_sec.get("name") != d_sec.get("name"):
                self.state["conflict_detected"] = True
                raise Exception(
                    f"Konflikt nebo neúplný klon v CMS: Pořadí nebo název sekce na pozici {idx} "
                    f"neodpovídá předloze ({t_sec.get('name')!r} vs. {d_sec.get('name')!r})."
                )
            if ("position" in t_sec or "position" in d_sec) and t_sec.get("position") != d_sec.get("position"):
                self.state["conflict_detected"] = True
                raise Exception(
                    f"Konflikt nebo neúplný klon v CMS: Pozice sekce '{t_sec.get('name') or idx}' "
                    f"neodpovídá předloze ({t_sec.get('position')!r} vs. {d_sec.get('position')!r})."
                )
            sec_label = str(t_sec.get("name") or f"#{idx}")
            self._compare_section_metadata(sec_label, t_sec, d_sec, "kontrola klonu předlohy vs. draft", require_same_keys=True)

            if t_sec.get("type") not in AUTOMATIC_SECTION_TYPES and d_sec.get("id") not in modified_ids:
                if "items" in t_sec or "items" in d_sec:
                    t_items = t_sec.get("items")
                    d_items = d_sec.get("items")
                    if not isinstance(t_items, list) or not isinstance(d_items, list):
                        self.state["conflict_detected"] = True
                        raise Exception(f"Kritická chyba integrity: Ruční sekce '{sec_label}' nemá platný seznam 'items'.")
                    if not all(isinstance(i, dict) and type(i.get("play_id")) is int and i["play_id"] > 0 for i in t_items):
                        raise Exception(f"Kritická chyba integrity: Neplatné položky v předloze sekce '{sec_label}'.")
                    if not all(isinstance(i, dict) and type(i.get("play_id")) is int and i["play_id"] > 0 for i in d_items):
                        self.state["conflict_detected"] = True
                        raise Exception(f"Kritická chyba integrity: Neplatné položky v klonu sekce '{sec_label}'.")
                    t_pairs = [(i["play_id"], i.get("custom_names")) for i in t_items]
                    d_pairs = [(i["play_id"], i.get("custom_names")) for i in d_items]
                    if t_pairs != d_pairs:
                        self.state["conflict_detected"] = True
                        raise Exception(
                            f"Konflikt nebo poškozený klon v CMS: Obsah ruční sekce '{sec_label}' "
                            f"v draftu neodpovídá zdrojové předloze."
                        )

    def _verify_and_map_draft_sections(
        self,
        draft_detail: dict[str, Any],
        template_by_cat: dict[str, dict[str, Any]] | None = None,
    ) -> dict[int, dict[str, Any]]:
        raw_sections = draft_detail.get("sections")
        if not isinstance(raw_sections, list):
            raise Exception("Kritická chyba integrity: Cílový draft neobsahuje platný seznam sekcí.")

        sections_by_id: dict[int, dict[str, Any]] = {}
        for s in raw_sections:
            if not isinstance(s, dict):
                raise Exception("Kritická chyba integrity: Cílový draft obsahuje neplatný záznam sekce.")
            sid = s.get("id")
            if not (type(sid) is int and sid > 0) or sid in sections_by_id:
                raise Exception("Kritická chyba integrity: Cílový draft obsahuje neplatné nebo duplicitní ID sekce.")
            sections_by_id[sid] = s

        overlapping_ids = set(sections_by_id.keys()) & self._template_section_ids
        if overlapping_ids:
            self.state["conflict_detected"] = True
            raise Exception(f"Kritická chyba integrity: Cílový draft sdílí ID sekcí ({sorted(overlapping_ids)}) s publikovanou předlohou. Zápis byl zablokován.")

        existing_map = self.state.get("section_map")
        has_pinned_map = isinstance(existing_map, dict)
        new_map: dict[str, int] = {}

        for cat_name in self.payload.keys():
            matches = [s for s in raw_sections if isinstance(s, dict) and s.get("name") == cat_name]
            if has_pinned_map and isinstance(existing_map, dict):
                expected_sid = existing_map.get(cat_name)
                if not (type(expected_sid) is int and expected_sid > 0) or expected_sid not in sections_by_id:
                    self.state["conflict_detected"] = True
                    raise Exception(f"Konflikt v CMS: Cílová sekce '{cat_name}' (ID {expected_sid}) v draftu chybí nebo byla smazána.")
                mapped_sec = sections_by_id[expected_sid]
                if mapped_sec.get("name") != cat_name:
                    self.state["conflict_detected"] = True
                    raise Exception(
                        f"Konflikt v CMS: Cílová sekce ID {expected_sid} změnila název z '{cat_name}' na '{mapped_sec.get('name')}'."
                    )
                if len(matches) != 1 or matches[0].get("id") != expected_sid:
                    self.state["conflict_detected"] = True
                    raise Exception(
                        f"Konflikt v CMS: Pro kategorii '{cat_name}' existuje v draftu více cílových sekcí ({len(matches)}x). Mapování není jednoznačné."
                    )
            else:
                if len(matches) == 0:
                    self.state["conflict_detected"] = True
                    raise Exception(f"Konflikt v CMS: Kategorie '{cat_name}' v cílovém draftu neexistuje.")
                if len(matches) > 1:
                    self.state["conflict_detected"] = True
                    raise Exception(
                        f"Konflikt v CMS: Kategorie '{cat_name}' se v cílovém draftu vyskytuje vícekrát ({len(matches)}x). Mapování není jednoznačné."
                    )
                mapped_sec = matches[0]
                new_map[cat_name] = mapped_sec["id"]

            if template_by_cat is not None and cat_name in template_by_cat:
                self._compare_section_metadata(
                    cat_name,
                    template_by_cat[cat_name],
                    mapped_sec,
                    "předloha vs. draft",
                    require_same_keys=True,
                )

        if not has_pinned_map:
            if len(set(new_map.values())) != len(new_map):
                self.state["conflict_detected"] = True
                raise Exception("Kritická chyba integrity: Více kategorií ukazuje na stejné ID sekce.")
            for done_id in self.state.get("completed_sections", []):
                if done_id not in new_map.values():
                    self.state["conflict_detected"] = True
                    raise Exception(f"Kritická chyba integrity: Dříve uložená sekce ID {done_id} neodpovídá žádné vybrané kategorii.")
            self.state["section_map"] = new_map

        return sections_by_id
    
    def _is_valid_translation(self, obj: Any) -> bool:
        if not isinstance(obj, dict) or set(obj.keys()) != {"language", "value"}:
            return False
        return (isinstance(obj["language"], str) and bool(obj["language"].strip()) and isinstance(obj["value"], str) and len(obj["value"]) <= 5000)
    
    def _is_valid_names_list(self, names_val: Any) -> bool:
        if not isinstance(names_val, list) or not names_val:
            return False
        if not all(self._is_valid_translation(n_item) for n_item in names_val):
            return False
        return any(bool(n_item["value"].strip()) for n_item in names_val)
    
    def _is_valid_section_items(self, items_val: Any) -> bool:
        if not isinstance(items_val, list):
            return False
        for item in items_val:
            if not (isinstance(item, dict) and type(item.get("play_id")) is int and item["play_id"] > 0):
                return False
            if "custom_names" not in item or not isinstance(item["custom_names"], list):
                return False
            if not all(self._is_valid_translation(cn) for cn in item["custom_names"]):
              return False
        return True

    def _validate_and_snapshot_section(
        self,
        cat_name: str,
        section_id: int,
        draft_sec: dict[str, Any],
        section_detail: Any,
        template_sec: dict[str, Any] | None = None,
        etag: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(section_detail, dict):
            raise Exception(f"Kritická chyba integrity: Server vrátil neplatný detail sekce '{cat_name}' (ID {section_id}).")
        if section_id in self._template_section_ids:
            self.state["conflict_detected"] = True
            raise Exception(f"Kritická chyba integrity: Sekce '{cat_name}' (ID {section_id}) koliduje s ID sekce na živé předloze.")
        if section_detail.get("homepage") != self.state["draft_id"]:
            raise Exception(f"Kritická chyba integrity: Sekce '{cat_name}' (ID {section_id}) nepatří k cílovému draftu (ID {self.state['draft_id']}).")
        if "id" in section_detail and section_detail.get("id") != section_id:
            raise Exception(f"Kritická chyba integrity: Detail sekce '{cat_name}' vrátil nesouhlasné ID ({section_detail.get('id')} != {section_id}).")

        self._compare_section_metadata(cat_name, draft_sec, section_detail, "přehled draftu vs. detail sekce")
        if template_sec is not None:
            self._compare_section_metadata(cat_name, template_sec, section_detail, "předloha vs. detail sekce")

        lp_val = section_detail["landing_page"] if "landing_page" in section_detail else draft_sec.get("landing_page")
        if type(lp_val) is not bool:
            raise Exception(f"Kritická chyba integrity: Sekce '{cat_name}' (ID {section_id}) nemá platný údaj 'landing_page'.")

        names_val = section_detail.get("names")
        if not isinstance(names_val, list) or not self._is_valid_names_list(names_val):
            raise Exception(f"Kritická chyba integrity: Sekce '{cat_name}' (ID {section_id}) nemá platné lokalizované názvy ('names').")

        items_val = section_detail.get("items")
        if not isinstance(items_val, list) or not self._is_valid_section_items(items_val):
            raise Exception(
                f"Kritická chyba integrity: Sekce '{cat_name}' (ID {section_id}) nemá kompletní seznam položek ('items') a vlastních titulků ('custom_names')."
            )

        draft_items = draft_sec.get("items")
        if not isinstance(draft_items, list) or not all(isinstance(i, dict) and type(i.get("play_id")) is int and i["play_id"] > 0 for i in draft_items):
            raise Exception(f"Kritická chyba integrity: Přehled sekce '{cat_name}' (ID {section_id}) v draftu nemá platný seznam 'items'.")
        draft_plays = [i["play_id"] for i in draft_items]
        detail_plays = [i["play_id"] for i in items_val]
        if draft_plays != detail_plays:
            self.state["conflict_detected"] = True
            raise Exception(f"Konflikt souběžné úpravy u sekce '{cat_name}' (ID {section_id}): Seznam filmů se změnil během načítání.")

        meta = {
            k: copy.deepcopy(section_detail.get(k, draft_sec.get(k)))
            for k in SECTION_META_KEYS
            if k != "landing_page" and (k in section_detail or k in draft_sec)
        }
        return {
            "id": section_id,
            "homepage": section_detail.get("homepage"),
            "summary_name": draft_sec.get("name"),
            "landing_page": lp_val,
            "names": copy.deepcopy(names_val),
            "items": copy.deepcopy(items_val),
            "meta": meta,
            "etag": etag,
        }

    def _assert_no_section_conflict(self, cat_name: str, section_id: int, expected_snap: dict[str, Any], fresh_snap: dict[str, Any]) -> None:
        reasons: list[str] = []
        if expected_snap.get("id") != fresh_snap.get("id") or expected_snap.get("homepage") != fresh_snap.get("homepage"):
            reasons.append("změna identity sekce nebo draftu")
        if expected_snap.get("summary_name") != fresh_snap.get("summary_name") or expected_snap.get("names") != fresh_snap.get("names"):
            reasons.append("změna názvu nebo jazykového překladu")
        if expected_snap.get("landing_page") != fresh_snap.get("landing_page") or expected_snap.get("meta") != fresh_snap.get("meta"):
            reasons.append("změna typu, žánru nebo parametrů sekce")
        if expected_snap.get("items") != fresh_snap.get("items"):
            reasons.append("změna filmů nebo vlastních popisků v sekci")
        if expected_snap.get("etag") and fresh_snap.get("etag") and expected_snap.get("etag") != fresh_snap.get("etag"):
            reasons.append("změna verze záznamu (ETag)")

        if reasons:
            self.state["conflict_detected"] = True
            reason_str = ", ".join(reasons)
            raise Exception(
                f"Konflikt souběžné úpravy u sekce '{cat_name}' (ID {section_id}): "
                f"Od načtení došlo v CMS ke změně ({reason_str}). Přenos byl zastaven, aby nedošlo k přepsání změn editora."
            )

    def _is_own_applied_put(self, cat_name: str, saved_snap: dict[str, Any], fresh_snap: dict[str, Any]) -> bool:
        if (
            saved_snap.get("id") != fresh_snap.get("id")
            or saved_snap.get("homepage") != fresh_snap.get("homepage")
            or saved_snap.get("summary_name") != fresh_snap.get("summary_name")
            or saved_snap.get("names") != fresh_snap.get("names")
            or saved_snap.get("landing_page") != fresh_snap.get("landing_page")
            or saved_snap.get("meta") != fresh_snap.get("meta")
        ):
            return False
        fresh_items = fresh_snap.get("items", [])
        if [i["play_id"] for i in fresh_items] != self.payload.get(cat_name):
            return False
        orig_cnames = {i["play_id"]: (i.get("custom_names") or []) for i in saved_snap.get("items", [])}
        return all((i.get("custom_names") or []) == orig_cnames.get(i["play_id"], []) for i in fresh_items)

    def _build_completed_snapshot(
        self,
        cat_name: str,
        snap_source: dict[str, Any],
        plays_list: list[int],
        orig_items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        orig_cnames = {
            i["play_id"]: copy.deepcopy(i.get("custom_names") or [])
            for i in orig_items
            if isinstance(i, dict) and type(i.get("play_id")) is int
        }
        cnames_map = {str(pid): orig_cnames.get(pid, []) for pid in plays_list}
        return {
            "summary_name": cat_name,
            "landing_page": snap_source["landing_page"],
            "names": copy.deepcopy(snap_source["names"]),
            "plays": list(plays_list),
            "meta": copy.deepcopy(snap_source.get("meta", {})),
            "custom_names_map": cnames_map,
        }

    def _fetch_fresh_section_snap(
        self,
        country_id: int,
        cat_name: str,
        section_id: int,
        template_sec: dict[str, Any] | None,
        retry: bool = True,
    ) -> dict[str, Any]:
        cur_draft = self._verify_active_draft(country_id, expected_section_id=section_id, retry=retry)
        cur_by_id = {s["id"]: s for s in cur_draft.get("sections", []) if isinstance(s, dict) and type(s.get("id")) is int}
        if section_id not in cur_by_id:
            self.state["conflict_detected"] = True
            raise Exception(f"Konflikt v CMS: Sekce '{cat_name}' (ID {section_id}) v draftu chybí.")
        fresh_detail = self._make_request("GET", f"/admin/sections/{section_id}", retry=retry)
        fresh_etag = self._last_etag
        draft_sec = cur_by_id[section_id]
        if isinstance(fresh_detail, dict) and isinstance(fresh_detail.get("items"), list) and isinstance(draft_sec.get("items"), list):
            draft_plays = [i.get("play_id") for i in draft_sec["items"] if isinstance(i, dict)]
            detail_plays = [i.get("play_id") for i in fresh_detail["items"] if isinstance(i, dict)]
            if draft_plays != detail_plays and detail_plays == self.payload.get(cat_name):
                cur_draft = self._verify_active_draft(country_id, expected_section_id=section_id, retry=retry)
                cur_by_id = {s["id"]: s for s in cur_draft.get("sections", []) if isinstance(s, dict) and type(s.get("id")) is int}
                draft_sec = cur_by_id[section_id]
        return self._validate_and_snapshot_section(cat_name, section_id, draft_sec, fresh_detail, template_sec, etag=fresh_etag)

    def _verify_before_put_retry(
        self,
        country_id: int,
        cat_name: str,
        section_id: int,
        expected_snap: dict[str, Any],
        template_sec: dict[str, Any] | None,
    ) -> None:
        fresh_snap = self._fetch_fresh_section_snap(country_id, cat_name, section_id, template_sec, retry=True)
        if self._is_own_applied_put(cat_name, expected_snap, fresh_snap):
            raise _PutAlreadyApplied()
        self._assert_no_section_conflict(cat_name, section_id, expected_snap, fresh_snap)

    def _reconcile_uncertain_put(
        self,
        country_id: int,
        cat_name: str,
        section_id: int,
        expected_snap: dict[str, Any],
        template_sec: dict[str, Any] | None,
    ) -> bool:
        try:
            fresh_snap = self._fetch_fresh_section_snap(country_id, cat_name, section_id, template_sec, retry=False)
        except (UncertainRequestError, TokenExpiredError):
            return False
        if self._is_own_applied_put(cat_name, expected_snap, fresh_snap):
            return True
        self._assert_no_section_conflict(cat_name, section_id, expected_snap, fresh_snap)
        self.state["in_flight_section"] = None
        try:
            self._persist_state()
        except Exception:
            pass
        return False

    def _check_completed_items_in_draft(self, draft_detail: dict[str, Any], progress_note: str) -> None:
        sec_map = self.state.get("section_map")
        done_list = self.state.get("completed_sections")
        if not isinstance(sec_map, dict) or not isinstance(done_list, list) or not done_list:
            return
        id_to_cat = {sid: cname for cname, sid in sec_map.items()}
        by_id = {s.get("id"): s for s in draft_detail.get("sections", []) if isinstance(s, dict)}
        for done_id in done_list:
            done_name = id_to_cat.get(done_id)
            done_sec = by_id.get(done_id)
            if not done_name or not isinstance(done_sec, dict):
                self.state["conflict_detected"] = True
                raise Exception(f"Konflikt v CMS: Již uložená sekce ID {done_id} v draftu chybí{progress_note}.")
            done_items = done_sec.get("items")
            if not isinstance(done_items, list):
                self.state["conflict_detected"] = True
                raise Exception(f"Kritická chyba integrity: Již uložená sekce '{done_name}' (ID {done_id}) nemá v přehledu draftu seznam 'items'{progress_note}.")
            actual_plays = [i.get("play_id") for i in done_items if isinstance(i, dict)]
            if actual_plays != self.payload.get(done_name):
                self.state["conflict_detected"] = True
                raise Exception(
                    f"Konflikt v CMS: Obsah již uložené sekce '{done_name}' (ID {done_id}) byl v průběhu přenosu změněn{progress_note}."
                )

    def _verify_active_draft(self, country_id: int, expected_section_id: int | None = None, retry: bool = True) -> dict[str, Any]:
        expected_draft_id = self.state.get("draft_id")
        expected_source_id = self.state.get("source_id")
        done_cnt = len(self.state.get("completed_sections", []))
        progress_note = f" (před zastavením bylo zapsáno {done_cnt} z {len(self.payload)} sekcí)" if done_cnt > 0 else ""

        hp_list = self._make_request("GET", f"/admin/homepages?country={country_id}", retry=retry)
        if not (isinstance(hp_list, list) and len(hp_list) == 1 and isinstance(hp_list[0], dict)):
            raise Exception(f"Chyba vazby: Nepodařilo se jednoznačně ověřit aktivní slot homepage{progress_note}.")

        hp_slot = hp_list[0]
        if "current" not in hp_slot or "draft" not in hp_slot:
            raise Exception(f"Chyba vazby: Odpověď serveru neobsahuje úplnou informaci o slotech 'current' a 'draft'{progress_note}.")

        cur_obj = hp_slot["current"]
        drf_obj = hp_slot["draft"]

        if not isinstance(cur_obj, dict) or not (type(cur_obj.get("id")) is int and cur_obj["id"] > 0):
            raise Exception(f"Chyba vazby: Nepodařilo se jednoznačně ověřit aktivní produkční homepage{progress_note}.")

        if cur_obj.get("id") == expected_draft_id:
            self._invalidate_draft_state()
            raise Exception(f"Kritická chyba: Cílový draft (ID {expected_draft_id}) byl během přenosu publikován do živého vysílání{progress_note}!")

        if cur_obj.get("id") != expected_source_id:
            self._invalidate_draft_state()
            raise Exception(f"Chyba vazby: Během přenosu se změnila aktuální produkční verze homepage{progress_note}.")

        if ("country" in cur_obj and cur_obj.get("country") != country_id) or (
            "date_published_from" in cur_obj and not self._is_currently_published(cur_obj)
        ):
            raise Exception(f"Chyba vazby: Během přenosu se změnila nebo zneplatnila aktuální produkční verze homepage{progress_note}.")

        if "date_published_from" not in cur_obj or "country" not in cur_obj:
            cur_detail = self._make_request("GET", f"/admin/homepages/{expected_source_id}", retry=retry)
            if (
                not isinstance(cur_detail, dict)
                or cur_detail.get("id") != expected_source_id
                or cur_detail.get("country") != country_id
                or not self._is_currently_published(cur_detail)
            ):
                raise Exception(f"Chyba vazby: Detail produkční homepage již není platně publikován pro danou zemi{progress_note}.")

        if drf_obj is None:
            self._invalidate_draft_state()
            raise Exception(f"Chyba vazby: Cílový draft (ID {expected_draft_id}) již není aktivním draftem homepage{progress_note}.")

        if not isinstance(drf_obj, dict) or not (type(drf_obj.get("id")) is int and drf_obj["id"] > 0):
            raise Exception(f"Chyba vazby: Nepodařilo se jednoznačně ověřit aktivní draft homepage{progress_note}.")

        if drf_obj.get("id") != expected_draft_id or drf_obj.get("id") == expected_source_id:
            self._invalidate_draft_state()
            raise Exception(f"Chyba vazby: Cílový draft (ID {expected_draft_id}) již není aktivním draftem homepage{progress_note}.")

        if ("country" in drf_obj and drf_obj.get("country") != country_id) or ("parent" in drf_obj and drf_obj.get("parent") != expected_source_id):
            raise Exception(f"Kritická chyba integrity: Aktivní draft (ID {expected_draft_id}) neodpovídá zemi nebo zdrojové předloze{progress_note}.")

        if not self._is_unpublished_draft(drf_obj, require_explicit=False):
            if self._describe_publication_state(drf_obj) in ("scheduled", "published"):
                self._invalidate_draft_state()
            self._raise_unexpected_draft_pub_state(drf_obj, f"Kritická chyba: Cílový draft (ID {expected_draft_id})", progress_note)

        draft_detail = self._make_request("GET", f"/admin/homepages/{expected_draft_id}", retry=retry)
        if (
            not isinstance(draft_detail, dict)
            or draft_detail.get("id") != expected_draft_id
            or draft_detail.get("id") == expected_source_id
            or draft_detail.get("country") != country_id
            or draft_detail.get("parent") != expected_source_id
        ):
            raise Exception(f"Kritická chyba integrity: Detail draftu (ID {expected_draft_id}) neodpovídá očekávané identitě, zemi nebo předloze{progress_note}.")

        if not self._is_unpublished_draft(draft_detail, require_explicit=True):
            if self._describe_publication_state(draft_detail) in ("scheduled", "published"):
                self._invalidate_draft_state()
            self._raise_unexpected_draft_pub_state(draft_detail, f"Kritická chyba: Cílový draft (ID {expected_draft_id})", progress_note)

        self._verify_full_clone_structure(draft_detail)

        if isinstance(self.state.get("section_map"), dict):
            self._verify_and_map_draft_sections(draft_detail)
            self._check_completed_items_in_draft(draft_detail, progress_note)

        if expected_section_id is not None:
            draft_sec_ids = {s.get("id") for s in draft_detail.get("sections", []) if isinstance(s, dict)}
            if expected_section_id not in draft_sec_ids:
                self.state["conflict_detected"] = True
                raise Exception(f"Konflikt v CMS: Sekce ID {expected_section_id} již nepatří k cílovému draftu (ID {expected_draft_id}){progress_note}.")

        return draft_detail
        
    def _make_request(self, method: str, endpoint: str, retry: bool = True, before_retry = None, **kwargs):
        url = f"{self.api_url}{endpoint}"
        
        if self._session is None and "headers" not in kwargs:
            kwargs["headers"] = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json", "Accept-Language": "cs"}
            
        max_retries = 3 if retry else 1
        last_error = None
        
        for attempt in range(max_retries):
            if attempt > 0 and callable(before_retry):
                try:
                    before_retry()
                except _PutAlreadyApplied:
                    return {}
            try:
                requester = self._session if self._session is not None else requests
                response = requester.request(method, url, timeout = 10, **kwargs)
                response.raise_for_status()
                self._last_etag = response.headers.get("ETag")
                return response.json()
            except HTTPError as e:
                if e.response is None:
                    raise UncertainRequestError(f"Chyba komunikace (bez odpovědi serveru): {e}")
                status = e.response.status_code
                err_cause: str | None = None
                try:
                    err_body = e.response.json()
                    if isinstance(err_body, dict) and isinstance(err_body.get("cause"), str):
                        err_cause = err_body["cause"].strip()
                except ValueError:
                    pass
                if status == 401:
                    raise TokenExpiredError()
                elif status == 403:
                    if err_cause == "SECTION_DOES_NOT_EXIST" and "/admin/sections/" in endpoint:
                        self.state["conflict_detected"] = True
                        raise DeterministicHttpError("Konflikt v CMS (SECTION_DOES_NOT_EXIST): Cílová sekce v draftu neexistuje nebo byla odstraněna.")
                    raise DeterministicHttpError("Chyba oprávnění: Nemáte přístup k této akci.")
                elif status == 404 and "/admin/sections/" in endpoint:
                    if err_cause == "SECTION_IMMUTABLE":
                        raise DeterministicHttpError("Sekci nelze upravit (SECTION_IMMUTABLE): Obsah této sekce se v CMS generuje automaticky.")
                    self.state["conflict_detected"] = True
                    raise DeterministicHttpError("Konflikt v CMS (404): Cílová sekce byla v průběhu přenosu z draftu odstraněna.")
                elif status in (409, 412):
                    self.state["conflict_detected"] = True
                    raise DeterministicHttpError(f"Konflikt souběžné úpravy v CMS ({status}): {e.response.text}")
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
                        raise DeterministicHttpError("Chyba API (429): Server je přetížen, zkuste to prosím později.")
                elif status >= 500:
                    last_error = e
                else:
                    raise DeterministicHttpError(f"Chyba API ({status}): {e.response.text}")
            except (RequestException, ValueError) as e:
                last_error = e
                
            if retry and attempt < max_retries - 1:
                time.sleep(2)
        
        raise UncertainRequestError(f"Chyba komunikace s API: {max_retries} pokusů selhalo. Poslední chyba: {last_error}")
        
    def _init_recovery_state(self) -> None:
        data = self.recovery_input
        if not isinstance(data, dict) or not is_valid_recovery_data(data):
            raise Exception("Kritická chyba: Obnovená data mají neplatnou strukturu. Nelze pokračovat.")

        if data["api_url"].strip().rstrip("/") != self.api_url:
            raise Exception("Kritická chyba: Obnovená data mají jinou URL API než aktuální nastavení. Nelze pokračovat.")
        if data["homepage"] != self.homepage:
            raise Exception("Kritická chyba: Obnovená data mají jinou zemi než aktuální nastavení. Nelze pokračovat.")
        if data["payload"] != self.payload:
            raise Exception("Kritická chyba: Obnovená data mají jiný obsah než aktuální nastavení. Nelze pokračovat.")

        self.state = clean_persisted_state(data)
        self.state["operation_id"] = self._operation_id
        self.state.setdefault("post_in_flight", False)
        self.state.setdefault("in_flight_section", None)
        if not isinstance(self.state.get("section_snapshots"), dict):
            self.state["section_snapshots"] = {}
        if not isinstance(self.state.get("completed_snapshots"), dict):
            self.state["completed_snapshots"] = {}

    def _validate_payload_and_country(self) -> int:
        if not isinstance(self.payload, dict) or not self.payload:
            raise Exception("Kritická chyba: Nebyla vybrána žádná kategorie k odeslání.")
        for section_name, plays_list in self.payload.items():
            if not isinstance(section_name, str) or not section_name.strip() or not isinstance(plays_list, list):
                raise Exception("Kritická chyba: Neplatná struktura vstupních dat pro odeslání.")
            if not all(type(film_id) is int and film_id > 0 for film_id in plays_list):
                raise Exception(f"Kritická chyba: Do sekce '{section_name}' se snažíte odeslat nečíselné nebo nekladné ID.")
            if len(plays_list) != len(set(plays_list)):
                raise Exception(f"Kritická chyba: Do sekce '{section_name}' se snažíte odeslat duplicitní ID.")

        country_map = {"cz": 60, "sk": 202}
        if self.homepage not in country_map:
            raise Exception(f"Kritická chyba: Neplatný region '{self.homepage}'. Očekává se 'cz' nebo 'sk'.")
        return country_map[self.homepage]

    def _create_draft_post(self, country_id: int, draft_payload: dict[str, Any]) -> dict[str, Any]:
        try:
            post_draft_data = self._make_request("POST", "/admin/homepages", retry = False, json = draft_payload)
            if not (isinstance(post_draft_data, dict) and type(post_draft_data.get("id")) is int and post_draft_data["id"] > 0):
                raise UncertainRequestError("Při odesílání požadavku na vytvoření draftu server vrátil neplatnou odpověď.")
            return post_draft_data
        except (TokenExpiredError, DeterministicHttpError):
            self.state["post_in_flight"] = False
            self._clear_persisted_state()
            raise
        except UncertainRequestError as e:
            self.state["post_uncertain"] = True
            try:
                check_data = self._make_request("GET", f"/admin/homepages?country={country_id}")
            except TokenExpiredError:
                raise
            except Exception:
                self.state["post_uncertain"] = True
                raise Exception(f"Při vytváření draftu došlo k chybě spojení. Nelze ověřit stav draftu. Detail: {str(e)}")
            if not (
                isinstance(check_data, list)
                and len(check_data) == 1
                and isinstance(check_data[0], dict)
                and "draft" in check_data[0]
                and (check_data[0]["draft"] is None or isinstance(check_data[0]["draft"], dict))
            ):
                self.state["post_uncertain"] = True
                raise Exception(f"Při vytváření draftu došlo k chybě spojení. Nelze ověřit stav draftu. Detail: {str(e)}")
            if check_data[0]["draft"] is not None:
                found_id = check_data[0]["draft"].get("id")
                self.state["post_in_flight"] = False
                self._clear_persisted_state()
                self.state["post_uncertain"] = True
                self.state["uncertain_draft_id"] = found_id
                raise Exception(
                    f"Při vytváření draftu došlo k chybě spojení. Draft byl ale mezitím vytvořen (ID {found_id}) "
                    f"a nelze ověřit, zda patří k tomuto přenosu. Zkontrolujte v CMS."
                )
            cur_after = check_data[0].get("current")
            if not isinstance(cur_after, dict) or cur_after.get("id") != self.state.get("source_id"):
                self.state["post_in_flight"] = False
                self._clear_persisted_state()
                self.state["post_uncertain"] = True
                raise Exception(
                    "Při vytváření draftu došlo k chybě spojení a mezitím se v CMS změnila aktivní produkční homepage. Zkontrolujte stav v CMS."
                )
            raise Exception(f"Při vytváření draftu došlo k výpadku nebo vypršení spojení. Kontrolní čtení zatím draft neukázalo, server však může požadavek ještě dokončovat – výsledek je neověřen. Zkontrolujte stav v CMS. Detail: {str(e)}")

    def _finalize_created_draft(
        self,
        country_id: int,
        current_id: int,
        post_draft_data: dict[str, Any],
        template_by_cat: dict[str, dict[str, Any]],
    ) -> dict[int, dict[str, Any]]:
        new_draft_id = post_draft_data["id"]
        if new_draft_id == current_id:
            self._invalidate_draft_state()
            raise Exception("Kritická chyba integrity: Nový draft má stejné ID jako zdrojová produkční homepage.")
        if post_draft_data.get("country") != country_id:
            self._invalidate_draft_state()
            raise Exception("Kritická chyba integrity: Nový draft patří k jiné zemi.")
        if post_draft_data.get("parent") != current_id:
            self._invalidate_draft_state()
            raise Exception("Chyba vazby: Nový draft nevychází z očekávané produkční homepage.")
        if not self._is_unpublished_draft(post_draft_data, require_explicit=False):
            self._invalidate_draft_state()
            self._raise_unexpected_draft_pub_state(post_draft_data, "Chyba vazby: Nový draft")

        self.state["draft_id"] = new_draft_id
        self.state["source_id"] = current_id
        self.state["post_in_flight"] = False
        self._persist_state()

        post_sections_by_id: dict[int, dict[str, Any]] | None = None
        if "sections" in post_draft_data:
            self._verify_full_clone_structure(post_draft_data)
            post_sections_by_id = self._verify_and_map_draft_sections(post_draft_data, template_by_cat)

        draft_data = self._verify_active_draft(country_id)
        draft_sections_by_id = self._verify_and_map_draft_sections(draft_data, template_by_cat)
        self._persist_state()

        sec_map_check = self.state.get("section_map")
        if post_sections_by_id is not None and isinstance(sec_map_check, dict):
            for cat_name, sec_id in sec_map_check.items():
                p_sec = post_sections_by_id[sec_id]
                d_sec = draft_sections_by_id[sec_id]
                items_changed = (
                    "items" in p_sec
                    and "items" in d_sec
                    and [i.get("play_id") for i in p_sec.get("items", []) if isinstance(i, dict)]
                    != [i.get("play_id") for i in d_sec.get("items", []) if isinstance(i, dict)]
                )
                lp_changed = (
                    "landing_page" in p_sec
                    and "landing_page" in d_sec
                    and p_sec.get("landing_page") != d_sec.get("landing_page")
                )
                if items_changed or lp_changed:
                    self.state["conflict_detected"] = True
                    raise Exception(f"Konflikt souběžné úpravy: Sekce '{cat_name}' (ID {sec_id}) se změnila ihned po založení draftu.")

        return draft_sections_by_id

    def _setup_new_draft(self, country_id: int) -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
        homepages_data = self._make_request("GET", f"/admin/homepages?country={country_id}")
        if not isinstance(homepages_data, list) or not homepages_data:
            raise Exception("Pro tuto zemi nebyla nalezena žádná homepage.")
        if len(homepages_data) > 1 or not isinstance(homepages_data[0], dict):
            raise Exception("Server vrátil více homepages nebo neplatný formát. Výběr není jednoznačný.")
        homepage_info = homepages_data[0]
        if "current" not in homepage_info or "draft" not in homepage_info:
            raise Exception("Kritická chyba integrity: Odpověď serveru neobsahuje úplnou informaci o slotech 'current' a 'draft'.")
        if homepage_info["draft"] is not None:
            raise Exception("V CMS je už aktivní draft.")

        current_obj = homepage_info.get("current")
        current_id = current_obj.get("id") if isinstance(current_obj, dict) else None
        current_name = current_obj.get("name") if isinstance(current_obj, dict) else None
        if not (isinstance(current_obj, dict) and type(current_id) is int and current_id > 0 and isinstance(current_name, str) and bool(current_name.strip())):
            raise Exception("Kritická chyba integrity: Aktuální produkční verze homepage je neplatná.")
        if "country" in current_obj and current_obj.get("country") != country_id:
            raise Exception("Kritická chyba integrity: Produkční homepage ve slotu patří k jiné zemi.")
        if "date_published_from" in current_obj and not self._is_currently_published(current_obj):
            self._raise_unusable_source_pub_state(current_obj)

        current_detail = self._make_request("GET", f"/admin/homepages/{current_id}")
        if not isinstance(current_detail, dict) or current_detail.get("id") != current_id:
            raise Exception("Kritická chyba integrity: Nepodařilo se ověřit identitu detailu zdrojové homepage.")
        if current_detail.get("country") != country_id:
            raise Exception("Kritická chyba integrity: Detail zdrojové homepage patří k jiné zemi.")
        if not self._is_currently_published(current_detail):
            self._raise_unusable_source_pub_state(current_detail)

        template_by_cat = self._extract_template_sections(current_detail)

        # Před POST atomicky uloží záměr a zdroj
        self.state["source_id"] = current_id
        self.state["draft_id"] = None
        self.state["post_in_flight"] = True
        try:
            self._persist_state()
        except Exception:
            self.state["post_in_flight"] = False
            raise

        draft_payload = {"country": country_id, "name": current_name, "template": current_id}
        self.status_info.emit(f"Server: {self.api_url} | Země: {self.homepage.upper()} ({country_id}) | Zdrojová homepage ID: {current_id}")

        post_draft_data = self._create_draft_post(country_id, draft_payload)
        draft_sections_by_id = self._finalize_created_draft(country_id, current_id, post_draft_data, template_by_cat)
        return template_by_cat, draft_sections_by_id

    def _recover_in_flight_post(
        self,
        country_id: int,
        homepage_info: dict[str, Any],
        current_detail: dict[str, Any],
        template_by_cat: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
        if "draft" not in homepage_info:
            self.state = {"preserve_recovery": True}
            raise Exception("Kritická chyba integrity: Odpověď serveru neobsahuje informaci o slotu 'draft'.")
        drf_slot = homepage_info.get("draft")
        if drf_slot is not None:
            found_id = drf_slot.get("id") if isinstance(drf_slot, dict) else None
            self.state["post_in_flight"] = False
            self._clear_persisted_state()
            self.state["post_uncertain"] = True
            if found_id is not None:
                self.state["uncertain_draft_id"] = found_id
            raise Exception(
                f"Předchozí vytváření draftu bylo přerušeno před uložením ID. V CMS nyní existuje draft (ID {found_id}), "
                f"u kterého nelze ověřit autorství. Nebyl proveden žádný zápis – zkontrolujte stav v CMS."
            )

        self.state = {"preserve_recovery": True, "post_uncertain": True}
        raise Exception("Předchozí vytváření draftu skončilo s neověřeným výsledkem. Slot draftu se v CMS nyní jeví volný, ale aplikace z bezpečnostních důvodů neopakuje POST automaticky. Zkontrolujte stav v CMS a případně zvolte 'Nový přenos'.")

    def _verify_completed_recovery_sections(
        self,
        draft_sections_by_id: dict[int, dict[str, Any]],
        template_by_cat: dict[str, dict[str, Any]],
    ) -> None:
        rec_sec_map = self.state.get("section_map")
        if not isinstance(rec_sec_map, dict):
            raise Exception("Kritická chyba integrity: Mapa sekcí pro obnovu nebyla inicializována.")
        id_to_cat = {sid: cname for cname, sid in rec_sec_map.items()}

        for done_id in self.state["completed_sections"]:
            if done_id not in id_to_cat or done_id not in draft_sections_by_id:
                self.state["conflict_detected"] = True
                raise Exception(f"Kritická chyba integrity: Dříve uložená sekce ID {done_id} v draftu chybí.")
            done_name = id_to_cat[done_id]
            done_sec = draft_sections_by_id[done_id]
            done_items = done_sec.get("items")
            if not isinstance(done_items, list):
                self.state["conflict_detected"] = True
                raise Exception(f"Kritická chyba integrity: Dříve uložená sekce '{done_name}' (ID {done_id}) nemá v draftu seznam 'items'.")
            actual_plays = [i.get("play_id") for i in done_items if isinstance(i, dict)]
            if actual_plays != self.payload[done_name]:
                self.state["conflict_detected"] = True
                raise Exception(f"Konflikt v CMS: Obsah již uložené sekce '{done_name}' (ID {done_id}) byl mezitím změněn.")

            done_detail = self._make_request("GET", f"/admin/sections/{done_id}")
            done_snap = self._validate_and_snapshot_section(
                done_name, done_id, done_sec, done_detail, template_by_cat.get(done_name), etag=self._last_etag
            )
            if [i["play_id"] for i in done_snap["items"]] != self.payload[done_name]:
                self.state["conflict_detected"] = True
                raise Exception(f"Konflikt v CMS: Detail již uložené sekce '{done_name}' (ID {done_id}) neodpovídá odeslaným filmům.")
            comp_snap = self.state["completed_snapshots"].get(str(done_id))
            if isinstance(comp_snap, dict):
                if (
                    done_snap["names"] != comp_snap.get("names")
                    or done_snap["landing_page"] != comp_snap.get("landing_page")
                    or done_snap["meta"] != comp_snap.get("meta")
                ):
                    self.state["conflict_detected"] = True
                    raise Exception(
                        f"Konflikt v CMS: Názvy nebo parametry již uložené sekce '{done_name}' (ID {done_id}) byly mezitím upraveny jiným editorem."
                    )
                if "custom_names_map" in comp_snap:
                    actual_cnames_map = {str(i["play_id"]): (i.get("custom_names") or []) for i in done_snap["items"]}
                    if actual_cnames_map != comp_snap["custom_names_map"]:
                        self.state["conflict_detected"] = True
                        raise Exception(
                            f"Konflikt v CMS: Vlastní popisky filmů již uložené sekce '{done_name}' (ID {done_id}) byly mezitím upraveny jiným editorem."
                        )

    def _setup_recovered_draft(self, country_id: int) -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
        homepages_data = self._make_request("GET", f"/admin/homepages?country={country_id}")
        if not isinstance(homepages_data, list) or not homepages_data:
            self.state = {"preserve_recovery": True}
            raise Exception("Pro tuto zemi nebyla nalezena žádná homepage.")
        if len(homepages_data) > 1 or not isinstance(homepages_data[0], dict):
            self.state = {"preserve_recovery": True}
            raise Exception("Server vrátil více homepages nebo neplatný formát. Výběr není jednoznačný.")

        homepage_info = homepages_data[0]
        if "current" not in homepage_info or "draft" not in homepage_info:
            self.state = {"preserve_recovery": True}
            raise Exception("Kritická chyba integrity: Odpověď serveru neobsahuje klíče 'current' a 'draft'.")
        current_obj = homepage_info.get("current")
        if not isinstance(current_obj, dict):
            self.state = {"preserve_recovery": True}
            raise Exception("Kritická chyba integrity: Aktuální produkční verze homepage je neplatná.")
        if self.state.get("draft_id") is not None and current_obj.get("id") == self.state["draft_id"]:
            self._invalidate_draft_state()
            raise Exception("Přerušený draft již byl mezitím publikován do živého vysílání. Nelze pokračovat.")
        if not self.state.get("post_in_flight") and homepage_info.get("draft") is None and current_obj.get("id") in (self.state["source_id"], self.state["draft_id"]):
            self._invalidate_draft_state()
            raise Exception("Přerušený draft byl pravděpodobně smazán nebo publikován.")
        if current_obj.get("id") != self.state["source_id"]:
            self.state = {"preserve_recovery": True}
            raise Exception("Na serveru se mezitím změnila produkční verze. Nelze pokračovat.")
        if ("country" in current_obj and current_obj.get("country") != country_id) or (
            "date_published_from" in current_obj and not self._is_currently_published(current_obj)
        ):
            self.state = {"preserve_recovery": True}
            raise Exception("Kritická chyba integrity: Zdrojová produkční homepage není platně publikovaná pro danou zemi.")

        current_detail = self._make_request("GET", f"/admin/homepages/{self.state['source_id']}")
        if (
            not isinstance(current_detail, dict)
            or current_detail.get("id") != self.state["source_id"]
            or current_detail.get("country") != country_id
            or not self._is_currently_published(current_detail)
        ):
            self.state = {"preserve_recovery": True}
            raise Exception("Kritická chyba integrity: Detail zdrojové homepage neodpovídá zemi nebo není publikován.")

        template_by_cat = self._extract_template_sections(current_detail)

        if self.state.get("post_in_flight") and self.state.get("draft_id") is None:
            return self._recover_in_flight_post(country_id, homepage_info, current_detail, template_by_cat)

        if not isinstance(homepage_info.get("draft"), dict) or homepage_info["draft"].get("id") != self.state["draft_id"]:
            self.state = {"preserve_recovery": True}
            raise Exception("Na serveru byl mezitím vytvořen jiný draft. Nelze pokračovat.")

        if not self._is_unpublished_draft(homepage_info["draft"], require_explicit=False):
            if self._describe_publication_state(homepage_info["draft"]) in ("scheduled", "published"):
                self._invalidate_draft_state()
            else:
                self.state = {"preserve_recovery": True}
            self._raise_unexpected_draft_pub_state(homepage_info["draft"], "Přerušený draft", ". Nelze pokračovat")

        draft_data = self._make_request("GET", f"/admin/homepages/{self.state['draft_id']}")
        if not isinstance(draft_data, dict) or draft_data.get("id") != self.state["draft_id"] or draft_data.get("country") != country_id:
            self.state = {"preserve_recovery": True}
            raise Exception("Kritická chyba integrity: Přerušený draft patří k jiné zemi nebo má neplatnou identitu. Nelze pokračovat.")
        if draft_data.get("parent") != self.state["source_id"]:
            self.state = {"preserve_recovery": True}
            raise Exception("Kritická chyba integrity: Přerušený draft nepatří k původní živé homepage. Nelze pokračovat.")
        if not self._is_unpublished_draft(draft_data, require_explicit=True):
            if self._describe_publication_state(draft_data) in ("scheduled", "published"):
                self._invalidate_draft_state()
            else:
                self.state = {"preserve_recovery": True}
            self._raise_unexpected_draft_pub_state(draft_data, "Přerušený draft", ". Nelze pokračovat")

        self._verify_full_clone_structure(draft_data)
        was_unmapped = self.state.get("section_map") is None
        draft_sections_by_id = self._verify_and_map_draft_sections(draft_data, template_by_cat)
        if was_unmapped:
            self._persist_state()
        self._verify_completed_recovery_sections(draft_sections_by_id, template_by_cat)
        return template_by_cat, draft_sections_by_id

    def _fetch_section_valid_ids(self, cat_name: str, section_id: int) -> set[int]:
        valid_ids: set[int] = set()
        limit = 100
        offset = 0
        pages_fetched = 0
        max_pages = 500
        while True:
            pages_fetched += 1
            if pages_fetched > max_pages:
                raise Exception(f"Kritická chyba stránkování u sekce '{cat_name}': Překročen maximální počet stránek povolených filmů (hints).")
            hints_data = self._make_request("GET", f"/admin/sections/{section_id}/hints?limit={limit}&offset={offset}")
            if not isinstance(hints_data, list):
                raise Exception(f"Kritická chyba integrity: Server vrátil neplatný formát povolených filmů (hints) pro sekci '{cat_name}'.")
            if not hints_data:
                break
            before_count = len(valid_ids)
            for h_item in hints_data:
                if not (isinstance(h_item, dict) and type(h_item.get("id")) is int and h_item["id"] > 0):
                    raise Exception(f"Kritická chyba integrity: Záznam v hints sekce '{cat_name}' nemá platné ID filmu.")
                valid_ids.add(h_item["id"])
            if len(valid_ids) == before_count:
                raise Exception(f"Kritická chyba stránkování u sekce '{cat_name}': Server vrátil opakovanou stránku povolených filmů (hints) bez nových ID.")
            if len(hints_data) < limit:
                break
            offset += limit
        return valid_ids

    def _prepare_section_updates(
        self,
        draft_sections_by_id: dict[int, dict[str, Any]],
        template_by_cat: dict[str, dict[str, Any]],
    ) -> list[tuple[str, int, dict[str, Any]]]:
        section_map = self.state.get("section_map")
        if not isinstance(section_map, dict):
            raise Exception("Kritická chyba integrity: Mapa cílových sekcí není k dispozici.")

        pending_sections: list[tuple[str, int, dict[str, Any]]] = []
        state_dirty = False

        for cat_name in self.payload.keys():
            section_id = section_map[cat_name]
            if section_id in self.state["completed_sections"]:
                continue
            draft_sec = draft_sections_by_id[section_id]
            section_detail = self._make_request("GET", f"/admin/sections/{section_id}")
            snap = self._validate_and_snapshot_section(
                cat_name, section_id, draft_sec, section_detail, template_by_cat.get(cat_name), etag=self._last_etag
            )
            saved_snap = self.state["section_snapshots"].get(str(section_id))
            if isinstance(saved_snap, dict):
                if section_id == self.state.get("in_flight_section") and self._is_own_applied_put(cat_name, saved_snap, snap):
                    # Kontrolní čtení potvrdilo, že přerušený PUT se na serveru již uložil - neodesílá se znovu
                    self.state["completed_sections"].append(section_id)
                    self.state["completed_snapshots"][str(section_id)] = self._build_completed_snapshot(
                        cat_name, snap, self.payload[cat_name], saved_snap.get("items", [])
                    )
                    self.state["in_flight_section"] = None
                    state_dirty = True
                    continue
                self._assert_no_section_conflict(cat_name, section_id, saved_snap, snap)
                if section_id == self.state.get("in_flight_section"):
                    self.state["in_flight_section"] = None
                    state_dirty = True
            else:
                self.state["section_snapshots"][str(section_id)] = snap
                state_dirty = True
            pending_sections.append((cat_name, section_id, snap))

        if state_dirty:
            self._persist_state()

        prepared_updates: list[tuple[str, int, dict[str, Any]]] = []
        for cat_name, section_id, snap in pending_sections:
            valid_ids = self._fetch_section_valid_ids(cat_name, section_id)
            plays_list = self.payload[cat_name]
            for film_id in plays_list:
                if film_id not in valid_ids:
                    raise Exception(
                        f"Validace selhala u sekce '{cat_name}': Film s ID {film_id} neexistuje, nebo do této kategorie žánrově nepatří. Zkontrolujte zdrojový Excel."
                    )

            custom_names_list = [
                {"id": i["play_id"], "name": copy.deepcopy(custom_name)}
                for i in snap["items"]
                for custom_name in i["custom_names"]
                if i["play_id"] in plays_list
            ]
            update_payload = {
                "custom_names": custom_names_list,
                "landing_page": snap["landing_page"],
                "names": copy.deepcopy(snap["names"]),
                "plays": list(plays_list),
            }
            prepared_updates.append((cat_name, section_id, update_payload))
        return prepared_updates

    def _upload_and_verify_sections(
        self,
        country_id: int,
        prepared_updates: list[tuple[str, int, dict[str, Any]]],
        template_by_cat: dict[str, dict[str, Any]],
    ) -> None:
        section_map = self.state.get("section_map")
        if not isinstance(section_map, dict):
            raise Exception("Kritická chyba integrity: Mapa cílových sekcí není k dispozici.")

        self.status_info.emit(f"Server: {self.api_url} | Země: {self.homepage.upper()} ({country_id}) | Zdroj ID: {self.state['source_id']} | Draft ID: {self.state['draft_id']} | Nepublikujte draft během přenosu!")

        for cat_name, section_id, update_payload in prepared_updates:
            cur_draft = self._verify_active_draft(country_id, expected_section_id=section_id)
            cur_by_id = {s["id"]: s for s in cur_draft.get("sections", []) if isinstance(s, dict) and type(s.get("id")) is int}
            fresh_detail = self._make_request("GET", f"/admin/sections/{section_id}")
            fresh_snap = self._validate_and_snapshot_section(
                cat_name, section_id, cur_by_id[section_id], fresh_detail, template_by_cat.get(cat_name), etag=self._last_etag
            )
            expected_snap = self.state["section_snapshots"][str(section_id)]
            self._assert_no_section_conflict(cat_name, section_id, expected_snap, fresh_snap)

            self.state["in_flight_section"] = section_id
            try:
                self._persist_state()
            except Exception:
                self.state["in_flight_section"] = None
                raise

            req_kwargs: dict[str, Any] = {"json": update_payload}
            if isinstance(expected_snap.get("etag"), str) and expected_snap["etag"].strip():
                req_kwargs["headers"] = {
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                    "Accept-Language": "cs",
                    "If-Match": expected_snap["etag"],
                }

            retry_started = False

            def _on_put_retry(cn=cat_name, sid=section_id, es=expected_snap):
                nonlocal retry_started
                retry_started = True
                self._verify_before_put_retry(country_id, cn, sid, es, template_by_cat.get(cn))

            try:
                self._make_request(
                    "PUT",
                    f"/admin/sections/{section_id}",
                    before_retry=_on_put_retry,
                    **req_kwargs,
                )
            except UncertainRequestError:
                if not self._reconcile_uncertain_put(country_id, cat_name, section_id, expected_snap, template_by_cat.get(cat_name)):
                    raise
            except TokenExpiredError:
                if not retry_started:
                    self.state["in_flight_section"] = None
                    try:
                        self._persist_state()
                    except Exception:
                        pass
                raise
            except DeterministicHttpError:
                if not retry_started:
                    self.state["in_flight_section"] = None
                    if self.state.get("draft_id") is not None:
                        try:
                            self._persist_state()
                        except Exception:
                            pass
                self._verify_active_draft(country_id, expected_section_id=section_id)
                raise

            self.state["completed_sections"].append(section_id)
            self.state["completed_snapshots"][str(section_id)] = self._build_completed_snapshot(
                cat_name, expected_snap, update_payload["plays"], expected_snap.get("items", [])
            )
            self.state["in_flight_section"] = None
            self._persist_state()

        verify_draft = self._verify_active_draft(country_id)
        verify_by_id = {s["id"]: s for s in verify_draft.get("sections", []) if isinstance(s, dict) and type(s.get("id")) is int}

        for cat_name, expected_plays in self.payload.items():
            mapped_id = section_map[cat_name]
            if mapped_id not in verify_by_id:
                raise Exception(f"Kritická chyba: Cílová sekce '{cat_name}' (ID {mapped_id}) na serveru neexistuje.")
            if mapped_id not in self.state["completed_sections"]:
                raise Exception(f"Kritická chyba: Sekce '{cat_name}' (ID {mapped_id}) nebyla aktualizována.")

            actual_section = verify_by_id[mapped_id]
            actual_items = actual_section.get("items")
            if not isinstance(actual_items, list) or not all(isinstance(i, dict) and type(i.get("play_id")) is int for i in actual_items):
                raise Exception(f"Ověření selhalo! Sekce '{cat_name}' (ID {mapped_id}) na serveru nevrátila platný seznam 'items'.")
            uploaded_plays = [i["play_id"] for i in actual_items]
            if uploaded_plays != expected_plays:
                self.state["conflict_detected"] = True
                raise Exception(f"Ověření selhalo! Sekce '{cat_name}' (ID {mapped_id}) na serveru se neshoduje s odeslanými daty.")

            final_detail = self._make_request("GET", f"/admin/sections/{mapped_id}")
            final_snap = self._validate_and_snapshot_section(
                cat_name, mapped_id, actual_section, final_detail, template_by_cat.get(cat_name), etag=self._last_etag
            )
            comp_snap = self.state["completed_snapshots"].get(str(mapped_id))
            if not isinstance(comp_snap, dict):
                raise Exception(f"Kritická chyba integrity: Chybí kontrolní snímek dokončené sekce '{cat_name}' (ID {mapped_id}).")

            if actual_section.get("landing_page") is not comp_snap.get("landing_page") or final_snap["landing_page"] is not comp_snap.get("landing_page"):
                self.state["conflict_detected"] = True
                raise Exception(f"Ověření selhalo! U sekce '{cat_name}' (ID {mapped_id}) se po zápisu změnil parametr 'landing_page'.")

            if final_snap["names"] != comp_snap.get("names"):
                self.state["conflict_detected"] = True
                raise Exception(f"Ověření selhalo! U sekce '{cat_name}' (ID {mapped_id}) neodpovídají uložené jazykové překlady ('names').")

            expected_cnames_map = comp_snap.get("custom_names_map", {})
            detail_cnames_map = {str(i["play_id"]): (i.get("custom_names") or []) for i in final_snap["items"]}
            if detail_cnames_map != expected_cnames_map:
                self.state["conflict_detected"] = True
                raise Exception(f"Ověření selhalo! U sekce '{cat_name}' (ID {mapped_id}) neodpovídají vlastní popisky zachovaných filmů ('custom_names').")
            if any("custom_names" in i for i in actual_items):
                if not all(
                    isinstance(i.get("custom_names"), list) and all(self._is_valid_translation(cn) for cn in i["custom_names"])
                    for i in actual_items
                ):
                    self.state["conflict_detected"] = True
                    raise Exception(f"Ověření selhalo! Přehled draftu vrátil neplatné 'custom_names' u sekce '{cat_name}' (ID {mapped_id}).")
                draft_cnames_map = {str(i["play_id"]): i["custom_names"] for i in actual_items}
                if draft_cnames_map != expected_cnames_map:
                    self.state["conflict_detected"] = True
                    raise Exception(f"Ověření selhalo! Přehled draftu u sekce '{cat_name}' (ID {mapped_id}) neodpovídá odeslaným vlastním popiskům.")

    def run(self):
        try:
            if self.is_recovery:
                self._init_recovery_state()
            country_id = self._validate_payload_and_country()
            self._session = requests.Session()
            self._session.headers.update({"Authorization": f"Bearer {self.token}", "Content-Type": "application/json", "Accept-Language": "cs"})
            if not self.is_recovery:
                template_by_cat, draft_sections_by_id = self._setup_new_draft(country_id)
            else:
                template_by_cat, draft_sections_by_id = self._setup_recovered_draft(country_id)

            prepared_updates = self._prepare_section_updates(draft_sections_by_id, template_by_cat)
            self._upload_and_verify_sections(country_id, prepared_updates, template_by_cat)

            self._clear_persisted_state()
            sections_summary = ", ".join(self.payload.keys())
            self.success.emit(
                f"Data pro zemi {self.homepage.upper()} byla úspěšně odeslána!\n\n"
                f"Draft ID: {self.state['draft_id']}\n"
                f"Sekce ({len(self.payload)}): {sections_summary}\n\n"
                f"Draft nyní čeká v CMS. Zkontrolujte změny a ručně jej publikujte."
            )
        except TokenExpiredError:
            self.token_expired.emit(self.state)
        except Exception as e:
            self.error.emit(str(e), self.state)
        finally:
            if self._session is not None:
                self._session.close()
                self._session = None