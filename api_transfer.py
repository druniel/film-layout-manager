import copy
import json
import requests
from typing import Any
from recovery_store import clean_persisted_state, is_valid_recovery_data, has_nested_recovery_backup
from api_exceptions import TokenExpiredError, UncertainRequestError, DeterministicHttpError, _PutAlreadyApplied
from api_http import TransferCancelledError
from api_validation import ApiValidationWorker

class ApiTransferWorker(ApiValidationWorker):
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
        return self._validate_and_snapshot_section(
            cat_name, section_id, draft_sec, fresh_detail, template_sec, etag=fresh_etag, mode="in_flight"
        )

    def _verify_before_put_retry(
        self,
        country_id: int,
        cat_name: str,
        section_id: int,
        expected_snap: dict[str, Any],
        template_sec: dict[str, Any] | None,
    ) -> None:
        fresh_snap = self._fetch_fresh_section_snap(country_id, cat_name, section_id, template_sec, retry=True)
        if self._is_own_applied_put(cat_name, expected_snap, fresh_snap, template_sec):
            raise _PutAlreadyApplied()
        self._assert_no_section_conflict(cat_name, section_id, expected_snap, fresh_snap, template_sec)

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
        if self._is_own_applied_put(cat_name, expected_snap, fresh_snap, template_sec):
            return True
        self._assert_no_section_conflict(cat_name, section_id, expected_snap, fresh_snap, template_sec)
        self.state["in_flight_section"] = None
        try:
            self._persist_state()
        except Exception:
            pass
        return False
    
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
        if isinstance(self.state.get("previous_recovery"), dict):
            self._backup_recovery = copy.deepcopy(self.state["previous_recovery"])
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
            post_draft_data = self._make_request("POST", "/admin/homepages", retry = False, timeout = (3, 8), json = draft_payload)
            if not (isinstance(post_draft_data, dict) and type(post_draft_data.get("id")) is int and post_draft_data["id"] > 0):
                raise UncertainRequestError("Při odesílání požadavku na vytvoření draftu server vrátil neplatnou odpověď.")
            return post_draft_data
        except (TokenExpiredError, DeterministicHttpError):
            self.state["post_in_flight"] = False
            self.state.pop("previous_recovery", None)
            self._restore_or_clear_persisted_state(preserve_note=True)
            raise
        except UncertainRequestError as e:
            self.state["post_uncertain"] = True
            if self._network_unreachable or not self._is_server_tcp_reachable(timeout_sec=2.0):
                raise Exception(f"Při vytváření draftu došlo k chybě spojení. Nelze ověřit stav draftu. Detail: {str(e)}")
            try:
                check_data = self._make_request("GET", f"/admin/homepages?country={country_id}")
            except TokenExpiredError:
                raise
            except Exception:
                self.state["post_uncertain"] = True
                raise Exception(f"Při vytváření draftu došlo k chybě spojení. Nelze ověřit stav draftu. Detail: {str(e)}")
            if not (
                isinstance(check_data, list)
                and bool(check_data)
                and all(
                    isinstance(s, dict)
                    and isinstance(s.get("current"), dict)
                    and type(s["current"].get("id")) is int
                    and s["current"]["id"] > 0
                    and ("draft" not in s or s["draft"] is None or isinstance(s["draft"], dict))
                    for s in check_data
                )
                and len({s["current"]["id"] for s in check_data}) == len(check_data)
            ):
                self.state["post_uncertain"] = True
                raise Exception(f"Při vytváření draftu došlo k chybě spojení. Nelze ověřit stav draftu. Detail: {str(e)}")
            expected_src = self.state.get("source_id")
            matched_after = [s for s in check_data if s["current"].get("id") == expected_src]
            if not matched_after:
                self.state["post_in_flight"] = False
                self.state.pop("previous_recovery", None)
                self._restore_or_clear_persisted_state(preserve_note=False)
                self.state["post_uncertain"] = True
                raise Exception(
                    "Při vytváření draftu došlo k chybě spojení a mezitím se v CMS změnila aktivní produkční homepage. Zkontrolujte stav v CMS."
                )
            drf_after = matched_after[0].get("draft")
            if drf_after is not None:
                found_id = drf_after.get("id")
                self.state["post_in_flight"] = False
                self.state.pop("previous_recovery", None)
                self._restore_or_clear_persisted_state(preserve_note=False)
                self.state["post_uncertain"] = True
                self.state["uncertain_draft_id"] = found_id
                raise Exception(
                    f"Při vytváření draftu došlo k chybě spojení. Draft byl ale mezitím vytvořen (ID {found_id}) "
                    f"a nelze ověřit, zda patří k tomuto přenosu. Zkontrolujte v CMS."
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

    def _ensure_new_transfer_allowed(self) -> None:
        if self._replacement_block_reason is not None:
            self.state["preserve_recovery"] = True
            raise Exception(self._replacement_block_reason)
        if self.recovery_file.exists():
            try:
                existing = json.loads(self.recovery_file.read_text(encoding="utf-8"))
            except Exception:
                existing = None
            if has_nested_recovery_backup(existing):
                self.state["preserve_recovery"] = True
                raise Exception(
                    "Nelze zahájit další nový přenos, dokud není vyřešen předchozí neověřený pokus se zálohou rozpracovaného přenosu. "
                    "Nejprve zkontrolujte stav v CMS a zvolte 'Dokončit přenos' nebo 'Vrátit původní přenos'."
                )

    def _select_source_homepage_slot(self, country_id: int, homepages_data: list[Any]) -> dict[str, Any]:
        if not all(isinstance(s, dict) for s in homepages_data):
            raise Exception("Server vrátil více homepages nebo neplatný formát. Výběr není jednoznačný.")
        for s in homepages_data:
            if "current" not in s or ("draft" in s and s["draft"] is not None and not isinstance(s["draft"], dict)):
                raise Exception("Kritická chyba integrity: Odpověď serveru neobsahuje úplnou informaci o slotech 'current' a 'draft'.")

        if len(homepages_data) == 1:
            only_slot = homepages_data[0]
            if self.preferred_source_id is not None:
                c_only = only_slot.get("current")
                if not isinstance(c_only, dict) or c_only.get("id") != self.preferred_source_id:
                    raise Exception(f"Vybraná zdrojová homepage (ID {self.preferred_source_id}) již není v CMS dostupná.")
            return only_slot

        slots_by_id: dict[int, dict[str, Any]] = {}
        options: list[dict[str, Any]] = []
        for s in homepages_data:
            c_obj = s.get("current")
            cid = c_obj.get("id") if isinstance(c_obj, dict) else None
            cname = c_obj.get("name") if isinstance(c_obj, dict) else None
            if not (isinstance(c_obj, dict) and type(cid) is int and cid > 0 and isinstance(cname, str) and bool(cname.strip())):
                raise Exception("Kritická chyba integrity: Seznam homepages na serveru obsahuje neplatný záznam 'current'.")
            if cid in slots_by_id:
                raise Exception(f"Kritická chyba integrity: Server vrátil duplicitní homepage ID {cid} v seznamu.")
            slots_by_id[cid] = s
            is_country_ok = ("country" not in c_obj or c_obj.get("country") == country_id)
            is_pub = self._is_currently_published(c_obj)
            drf_obj = s.get("draft")
            drf_id = drf_obj.get("id") if isinstance(drf_obj, dict) else None
            options.append({
                "id": cid,
                "name": cname.strip(),
                "published": bool(is_pub),
                "pub_state": self._describe_publication_state(c_obj),
                "date_published_from": c_obj.get("date_published_from") if isinstance(c_obj.get("date_published_from"), str) else None,
                "updated": c_obj.get("updated") if isinstance(c_obj.get("updated"), str) else None,
                "draft_id": drf_id if (type(drf_id) is int and drf_id > 0) else None,
                "draft_name": drf_obj.get("name") if (isinstance(drf_obj, dict) and isinstance(drf_obj.get("name"), str)) else None,
                "selectable": bool(is_pub and is_country_ok),
            })

        if self.preferred_source_id is not None:
            if self.preferred_source_id not in slots_by_id:
                raise Exception(f"Vybraná zdrojová homepage (ID {self.preferred_source_id}) nebyla pro tuto zemi v CMS nalezena.")
            return slots_by_id[self.preferred_source_id]

        if not self.allow_homepage_prompt:
            raise Exception("Server vrátil více homepages nebo neplatný formát. Výběr není jednoznačný.")

        if not any(opt["selectable"] for opt in options):
            raise Exception("Pro tuto zemi nebyla v CMS nalezena žádná publikovaná homepage, ze které by bylo možné založit draft.")

        self._hp_select_event.clear()
        self._hp_selected_id = None
        self.homepage_selection_needed.emit(options)
        self._hp_select_event.wait()
        chosen_id = self._hp_selected_id
        if chosen_id is None:
            raise TransferCancelledError()
        if chosen_id not in slots_by_id:
            raise Exception(f"Vybraná zdrojová homepage (ID {chosen_id}) není platná.")
        self.preferred_source_id = chosen_id

        refreshed_data = self._make_request("GET", f"/admin/homepages?country={country_id}")
        if not isinstance(refreshed_data, list) or not refreshed_data or not all(isinstance(s, dict) for s in refreshed_data):
            raise Exception("Nepodařilo se znovu ověřit seznam homepages po výběru.")
        refreshed_by_id: dict[int, dict[str, Any]] = {}
        for s in refreshed_data:
            if "current" not in s or ("draft" in s and s["draft"] is not None and not isinstance(s["draft"], dict)):
                raise Exception("Kritická chyba integrity: Odpověď serveru po výběru neobsahuje úplnou informaci o slotech 'current' a 'draft'.")
            c_obj = s.get("current")
            cid = c_obj.get("id") if isinstance(c_obj, dict) else None
            cname = c_obj.get("name") if isinstance(c_obj, dict) else None
            if not (isinstance(c_obj, dict) and type(cid) is int and cid > 0 and isinstance(cname, str) and bool(cname.strip())):
                raise Exception("Kritická chyba integrity: Seznam homepages po výběru obsahuje neplatný záznam 'current'.")
            if cid in refreshed_by_id:
                raise Exception(f"Kritická chyba integrity: Server vrátil duplicitní homepage ID {cid} v seznamu.")
            refreshed_by_id[cid] = s

        if chosen_id not in refreshed_by_id:
            raise Exception(f"Vybraná zdrojová homepage (ID {chosen_id}) již není v CMS dostupná (stav se během výběru změnil).")
        refreshed_slot = refreshed_by_id[chosen_id]
        refreshed_cur = refreshed_slot["current"]
        if ("country" in refreshed_cur and refreshed_cur.get("country") != country_id) or not self._is_currently_published(refreshed_cur):
            self._raise_unusable_source_pub_state(refreshed_cur, label=f"Vybraná zdrojová homepage (ID {chosen_id})")
        return refreshed_slot

    def _setup_new_draft(self, country_id: int) -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
        self._ensure_new_transfer_allowed()
        homepages_data = self._make_request("GET", f"/admin/homepages?country={country_id}")
        if not isinstance(homepages_data, list) or not homepages_data:
            raise Exception("Pro tuto zemi nebyla nalezena žádná homepage.")
        homepage_info = self._select_source_homepage_slot(country_id, homepages_data)
        active_draft = homepage_info.get("draft")
        if active_draft is not None:
            active_draft_id = active_draft.get("id") if isinstance(active_draft, dict) else None
            if (
                isinstance(self.replaceable_owner, dict)
                and active_draft_id is not None
                and active_draft_id == self.replaceable_owner.get("draft_id")
                and str(self.replaceable_owner.get("api_url", "")).strip().rstrip("/") == self.api_url
                and self.replaceable_owner.get("homepage") == self.homepage
            ):
                self.state["preserve_recovery"] = True
                self.state["existing_recoverable_draft"] = True
                raise Exception(
                    f"V CMS je už aktivní draft (ID {active_draft_id} z vašeho rozpracovaného přenosu). "
                    f"Původní záznam obnovy zůstal zachován."
                )
            if self.replaceable_owner is not None:
                self.state["preserve_recovery"] = True
            if active_draft_id is not None:
                raise Exception(f"V CMS je už aktivní draft (ID {active_draft_id}).")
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
            self.state.pop("previous_recovery", None)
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
        if "draft" in homepage_info and homepage_info["draft"] is not None and not isinstance(homepage_info["draft"], dict):
            self.state = {"preserve_recovery": True}
            raise Exception("Kritická chyba integrity: Odpověď serveru neobsahuje platnou informaci o slotu 'draft'.")
        drf_slot = homepage_info.get("draft")
        if drf_slot is not None:
            found_id = drf_slot.get("id") if isinstance(drf_slot, dict) else None
            self.state["post_in_flight"] = False
            self.state.pop("previous_recovery", None)
            self._restore_or_clear_persisted_state(preserve_note=False)
            self.state["post_uncertain"] = True
            if found_id is not None:
                self.state["uncertain_draft_id"] = found_id
            raise Exception(
                f"Předchozí vytváření draftu bylo přerušeno před uložením ID. V CMS nyní existuje draft (ID {found_id}), "
                f"u kterého nelze ověřit autorství. Nebyl proveden žádný zápis – zkontrolujte stav v CMS."
            )

        has_backup = isinstance(self._backup_recovery, dict)
        self.state = {"preserve_recovery": True, "post_uncertain": True}
        next_step = (
            "Zkontrolujte stav v CMS a poté zvolte 'Vrátit původní přenos' nebo 'Trvale zahodit'."
            if has_backup
            else "Zkontrolujte stav v CMS a záznam případně trvale zahoďte před zahájením nového přenosu."
        )
        raise Exception(
            f"Předchozí vytváření draftu skončilo s neověřeným výsledkem. Slot draftu se v CMS nyní jeví volný, "
            f"ale aplikace z bezpečnostních důvodů neopakuje POST automaticky. {next_step}"
        )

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

            self._ensure_template_section_detail(done_name, template_by_cat.get(done_name))
            done_detail = self._make_request("GET", f"/admin/sections/{done_id}")
            done_snap = self._validate_and_snapshot_section(
                done_name, done_id, done_sec, done_detail, template_by_cat.get(done_name), etag=self._last_etag, mode="post_put"
            )
            if [i["play_id"] for i in done_snap["items"]] != self.payload[done_name]:
                self.state["conflict_detected"] = True
                raise Exception(f"Konflikt v CMS: Detail již uložené sekce '{done_name}' (ID {done_id}) neodpovídá odeslaným filmům.")
            comp_snap = self.state["completed_snapshots"].get(str(done_id))
            if isinstance(comp_snap, dict):
                if (
                    not self._translations_equal(done_snap["names"], comp_snap.get("names"))
                    or done_snap["landing_page"] != comp_snap.get("landing_page")
                    or done_snap["meta"] != comp_snap.get("meta")
                ):
                    self.state["conflict_detected"] = True
                    raise Exception(
                        f"Konflikt v CMS: Názvy nebo parametry již uložené sekce '{done_name}' (ID {done_id}) byly mezitím upraveny jiným editorem."
                    )
                if "custom_names_map" in comp_snap:
                    actual_cnames_map = {str(i["play_id"]): (i.get("custom_names") or []) for i in done_snap["items"]}
                    if not self._custom_names_maps_equal(actual_cnames_map, comp_snap["custom_names_map"]):
                        self.state["conflict_detected"] = True
                        raise Exception(
                            f"Konflikt v CMS: Vlastní popisky filmů již uložené sekce '{done_name}' (ID {done_id}) byly mezitím upraveny jiným editorem."
                        )

    def _setup_recovered_draft(self, country_id: int) -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
        homepages_data = self._make_request("GET", f"/admin/homepages?country={country_id}")
        if not isinstance(homepages_data, list) or not homepages_data:
            self.state = {"preserve_recovery": True}
            raise Exception("Pro tuto zemi nebyla nalezena žádná homepage.")
        if not all(isinstance(s, dict) for s in homepages_data):
            self.state = {"preserve_recovery": True}
            raise Exception("Server vrátil více homepages nebo neplatný formát. Výběr není jednoznačný.")

        seen_cids: set[int] = set()
        for s in homepages_data:
            if "current" not in s or ("draft" in s and s["draft"] is not None and not isinstance(s["draft"], dict)):
                self.state = {"preserve_recovery": True}
                raise Exception("Kritická chyba integrity: Odpověď serveru neobsahuje klíče 'current' a 'draft'.")
            c_item = s.get("current")
            if not isinstance(c_item, dict) or (len(homepages_data) > 1 and not (type(c_item.get("id")) is int and c_item["id"] > 0)):
                self.state = {"preserve_recovery": True}
                raise Exception("Kritická chyba integrity: Aktuální produkční verze homepage je neplatná.")
            cid = c_item.get("id")
            if type(cid) is int:
                if cid in seen_cids:
                    self.state = {"preserve_recovery": True}
                    raise Exception("Kritická chyba integrity: Server vrátil duplicitní ID homepage v seznamu.")
                seen_cids.add(cid)

        matched_draft_in_cur = next(
            (s["current"] for s in homepages_data if self.state.get("draft_id") is not None and s["current"].get("id") == self.state["draft_id"]),
            None,
        )
        if matched_draft_in_cur is not None:
            self._invalidate_draft_state()
            if self._describe_publication_state(matched_draft_in_cur) == "scheduled":
                raise Exception("Přerušený draft má naplánovanou publikaci na budoucí čas. Nelze pokračovat.")
            raise Exception("Přerušený draft již byl mezitím publikován do živého vysílání. Nelze pokračovat.")

        matched_slots = [s for s in homepages_data if s["current"].get("id") == self.state["source_id"]]
        if not matched_slots:
            self.state = {"preserve_recovery": True}
            raise Exception("Na serveru se mezitím změnila produkční verze. Nelze pokračovat.")

        homepage_info = matched_slots[0]
        current_obj = homepage_info["current"]
        if not self.state.get("post_in_flight") and homepage_info.get("draft") is None:
            known_draft_id = self.state.get("draft_id")
            terminal_reason = self._confirm_missing_draft_terminal(
                country_id, self.state.get("source_id"), known_draft_id
            )
            if terminal_reason == "published":
                self._invalidate_draft_state()
                raise Exception("Přerušený draft již byl mezitím publikován nebo naplánován k publikaci. Nelze pokračovat.")
            if terminal_reason == "deleted":
                self._invalidate_draft_state()
                raise Exception("Přerušený draft byl pravděpodobně smazán nebo publikován.")
            self.state = {"preserve_recovery": True}
            if terminal_reason == "still_exists":
                raise Exception(
                    f"Rozpor stavu v CMS: Přehled homepages neuvádí aktivní draft, ale detail rozpracovaného draftu "
                    f"(ID {known_draft_id}) na serveru stále existuje. Záznam obnovy zůstal zachován – zkontrolujte stav v CMS."
                )
            raise Exception(
                f"V přehledu homepages chybí rozpracovaný draft (ID {known_draft_id}), "
                f"ale jeho smazání se nepodařilo jednoznačně ověřit. Záznam obnovy zůstal zachován – zkontrolujte stav v CMS."
            )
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
        if (
            not isinstance(draft_data, dict)
            or draft_data.get("id") != self.state["draft_id"]
            or draft_data.get("country") != country_id
            or not (isinstance(draft_data.get("name"), str) and bool(draft_data["name"].strip()))
        ):
            self.state = {"preserve_recovery": True}
            raise Exception("Kritická chyba integrity: Přerušený draft patří k jiné zemi nebo má neplatnou identitu. Nelze pokračovat.")
        if draft_data.get("parent") != self.state["source_id"]:
            self.state = {"preserve_recovery": True}
            raise Exception("Kritická chyba integrity: Přerušený draft nepatří k původní živé homepage. Nelze pokračovat.")
        if not self._is_unpublished_draft(draft_data, require_explicit=False):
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
    
    def _fetch_section_valid_ids(self, cat_name: str, section_id: int, required_ids: set[int] | None = None) -> set[int]:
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
            if required_ids is not None and required_ids.issubset(valid_ids): break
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
            t_sec = template_by_cat.get(cat_name)
            self._ensure_template_section_detail(cat_name, t_sec)
            draft_sec = draft_sections_by_id[section_id]
            section_detail = self._make_request("GET", f"/admin/sections/{section_id}")
            is_in_flight = section_id == self.state.get("in_flight_section")
            snap_mode = "in_flight" if is_in_flight else "pre_put"
            snap = self._validate_and_snapshot_section(
                cat_name, section_id, draft_sec, section_detail, t_sec, etag=self._last_etag, mode=snap_mode
            )
            saved_snap = self.state["section_snapshots"].get(str(section_id))
            if isinstance(saved_snap, dict):
                if is_in_flight and self._is_own_applied_put(cat_name, saved_snap, snap, t_sec):
                    # Kontrolní čtení potvrdilo, že přerušený PUT se na serveru již uložil - neodesílá se znovu
                    self.state["completed_sections"].append(section_id)
                    self.state["completed_snapshots"][str(section_id)] = self._build_completed_snapshot(
                        cat_name, snap, self.payload[cat_name], saved_snap.get("items", [])
                    )
                    self.state["in_flight_section"] = None
                    state_dirty = True
                    continue
                self._assert_no_section_conflict(cat_name, section_id, saved_snap, snap, t_sec)
                if is_in_flight:
                    self.state["in_flight_section"] = None
                    state_dirty = True
            else:
                if is_in_flight:
                    self.state["conflict_detected"] = True
                    raise Exception(
                        f"Kritická chyba integrity: Chybí původní snímek pro ověření přerušeného zápisu sekce '{cat_name}' (ID {section_id})."
                    )
                self.state["section_snapshots"][str(section_id)] = snap
                state_dirty = True
            pending_sections.append((cat_name, section_id, snap))

        if state_dirty:
            self._persist_state()

        prepared_updates: list[tuple[str, int, dict[str, Any]]] = []
        for cat_name, section_id, snap in pending_sections:
            valid_ids = self._fetch_section_valid_ids(cat_name, section_id, required_ids=set(self.payload[cat_name]))
            plays_list = self.payload[cat_name]
            for film_id in plays_list:
                if film_id not in valid_ids:
                    raise Exception(
                        f"Validace selhala u sekce '{cat_name}': Film s ID {film_id} neexistuje, nebo do této kategorie žánrově nepatří. Zkontrolujte zdrojový Excel."
                    )

            custom_names_list = [
                {"id": i["play_id"], "name": {"language": custom_name["language"], "value": custom_name["value"]}}
                for i in snap["items"]
                for custom_name in i["custom_names"]
                if i["play_id"] in plays_list
            ]
            update_payload = {
                "custom_names": custom_names_list,
                "landing_page": snap["landing_page"],
                "names": self._normalize_translations_list(snap["names"]),
                "plays": list(plays_list),
            }
            prepared_updates.append((cat_name, section_id, update_payload))
        return prepared_updates
    
    def _upload_single_section(
        self,
        country_id: int,
        cat_name: str,
        section_id: int,
        update_payload: dict[str, Any],
        template_by_cat: dict[str, dict[str, Any]],
    ) -> None:
        t_sec = template_by_cat.get(cat_name)
        cur_draft = self._verify_active_draft(country_id, expected_section_id=section_id)
        cur_by_id = {s["id"]: s for s in cur_draft.get("sections", []) if isinstance(s, dict) and type(s.get("id")) is int}
        fresh_detail = self._make_request("GET", f"/admin/sections/{section_id}")
        fresh_snap = self._validate_and_snapshot_section(
            cat_name, section_id, cur_by_id[section_id], fresh_detail, t_sec, etag=self._last_etag, mode="pre_put"
        )
        expected_snap = self.state["section_snapshots"][str(section_id)]
        self._assert_no_section_conflict(cat_name, section_id, expected_snap, fresh_snap, t_sec)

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
        retry_check_uncertain = False

        def _on_put_retry(cn=cat_name, sid=section_id, es=expected_snap):
            nonlocal retry_started, retry_check_uncertain
            retry_started = True
            retry_check_uncertain = False
            try:
                self._verify_before_put_retry(country_id, cn, sid, es, template_by_cat.get(cn))
            except UncertainRequestError:
                retry_check_uncertain = True
                raise

        try:
            self._make_request("PUT", f"/admin/sections/{section_id}", before_retry=_on_put_retry, **req_kwargs)
        except UncertainRequestError:
            if self._network_unreachable or retry_check_uncertain or not self._reconcile_uncertain_put(country_id, cat_name, section_id, expected_snap, t_sec):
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

    def _verify_uploaded_sections(
        self,
        country_id: int,
        section_map: dict[str, int],
        template_by_cat: dict[str, dict[str, Any]],
    ) -> None:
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
                cat_name, mapped_id, actual_section, final_detail, template_by_cat.get(cat_name), etag=self._last_etag, mode="post_put"
            )
            comp_snap = self.state["completed_snapshots"].get(str(mapped_id))
            if not isinstance(comp_snap, dict):
                raise Exception(f"Kritická chyba integrity: Chybí kontrolní snímek dokončené sekce '{cat_name}' (ID {mapped_id}).")

            if actual_section.get("landing_page") is not comp_snap.get("landing_page") or final_snap["landing_page"] is not comp_snap.get("landing_page"):
                self.state["conflict_detected"] = True
                raise Exception(f"Ověření selhalo! U sekce '{cat_name}' (ID {mapped_id}) se po zápisu změnil parametr 'landing_page'.")

            if not self._translations_equal(final_snap["names"], comp_snap.get("names")):
                self.state["conflict_detected"] = True
                raise Exception(f"Ověření selhalo! U sekce '{cat_name}' (ID {mapped_id}) neodpovídají uložené jazykové překlady ('names').")

            expected_cnames_map = comp_snap.get("custom_names_map", {})
            detail_cnames_map = {str(i["play_id"]): (i.get("custom_names") or []) for i in final_snap["items"]}
            if not self._custom_names_maps_equal(detail_cnames_map, expected_cnames_map):
                self.state["conflict_detected"] = True
                raise Exception(f"Ověření selhalo! U sekce '{cat_name}' (ID {mapped_id}) neodpovídají vlastní popisky zachovaných filmů ('custom_names').")
            if any("custom_names" in i for i in actual_items):
                if not all(
                    self._translations_to_lang_map(i.get("custom_names"), allow_empty=True) is not None
                    for i in actual_items
                ):
                    self.state["conflict_detected"] = True
                    raise Exception(f"Ověření selhalo! Přehled draftu vrátil neplatné 'custom_names' u sekce '{cat_name}' (ID {mapped_id}).")
                draft_cnames_map = {str(i["play_id"]): i["custom_names"] for i in actual_items}
                if not self._custom_names_maps_equal(draft_cnames_map, expected_cnames_map):
                    self.state["conflict_detected"] = True
                    raise Exception(f"Ověření selhalo! Přehled draftu u sekce '{cat_name}' (ID {mapped_id}) neodpovídá odeslaným vlastním popiskům.")

    def _verify_final_draft_state(self, country_id: int, section_map: dict[str, int]) -> None:
        post_check_draft = self._verify_active_draft(country_id)
        post_by_id = {s["id"]: s for s in post_check_draft.get("sections", []) if isinstance(s, dict) and type(s.get("id")) is int}
        for cat_name, expected_plays in self.payload.items():
            mapped_id = section_map[cat_name]
            post_sec = post_by_id.get(mapped_id)
            comp_snap = self.state["completed_snapshots"].get(str(mapped_id))
            if not isinstance(post_sec, dict) or not isinstance(comp_snap, dict):
                raise Exception(f"Ověření selhalo! Sekce '{cat_name}' (ID {mapped_id}) při závěrečné kontrole draftu chybí.")
            post_items = post_sec.get("items")
            if not isinstance(post_items, list) or [i.get("play_id") for i in post_items if isinstance(i, dict)] != expected_plays:
                self.state["conflict_detected"] = True
                raise Exception(f"Ověření selhalo! Obsah sekce '{cat_name}' (ID {mapped_id}) se při závěrečné kontrole změnil.")
            if post_sec.get("landing_page") is not comp_snap.get("landing_page"):
                self.state["conflict_detected"] = True
                raise Exception(f"Ověření selhalo! Parametr 'landing_page' u sekce '{cat_name}' (ID {mapped_id}) se při závěrečné kontrole změnil.")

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
            self._upload_single_section(country_id, cat_name, section_id, update_payload, template_by_cat)

        self._verify_uploaded_sections(country_id, section_map, template_by_cat)
        self._verify_final_draft_state(country_id, section_map)
            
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
            self.success.emit(f"Data pro zemi {self.homepage.upper()} byla úspěšně odeslána!\n\n" f"Draft ID: {self.state['draft_id']}\n" f"Sekce ({len(self.payload)}): {sections_summary}\n\n" f"Draft je připravený v CMS k ruční publikaci.")
        except TransferCancelledError:
            self.cancelled.emit()
        except TokenExpiredError:
            self.token_expired.emit(self.state)
        except Exception as e:
            if (
                (self.replaceable_owner is not None or self._backup_recovery is not None)
                and not self.state.get("post_in_flight")
                and self.state.get("draft_id") is None
                and not self.state.get("restore_failed")
            ):
                self.state["preserve_recovery"] = True
            self.error.emit(str(e), self.state)
        finally:
            if self._session is not None:
                self._session.close()
                self._session = None