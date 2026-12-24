import copy
from typing import Any
from datetime import datetime, timezone
from api_exceptions import SECTION_META_KEYS, AUTOMATIC_SECTION_TYPES, VALID_OPENAPI_LANGUAGES, TokenExpiredError, DeterministicHttpError
from api_http import ApiHttpWorker

class ApiValidationWorker(ApiHttpWorker):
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
    
    def _is_unpublished_draft(self, hp_obj: Any, require_explicit: bool = False) -> bool:
        if not isinstance(hp_obj, dict) or hp_obj.get("date_published_to") is not None:
            return False
        if require_explicit:
            return ("date_published_from" in hp_obj and hp_obj["date_published_from"] is None)
        return ("date_published_from" not in hp_obj or hp_obj["date_published_from"] is None)
    
    def _describe_publication_state(self, hp_obj: Any, require_explicit: bool = False) -> str:
        if not isinstance(hp_obj, dict):
            return "invalid"
        if require_explicit and "date_published_from" not in hp_obj:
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

    def _raise_unexpected_draft_pub_state(self, hp_obj: Any, prefix: str, suffix: str = "", require_explicit: bool = False) -> None:
        pub_state = self._describe_publication_state(hp_obj, require_explicit=require_explicit)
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
                
    def _index_sections(
        self,
        raw_sections: Any,
        missing_msg: str,
        invalid_item_msg: str,
        invalid_id_msg: str,
    ) -> tuple[dict[int, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        if not isinstance(raw_sections, list):
            raise Exception(missing_msg)
        by_id: dict[int, dict[str, Any]] = {}
        by_name: dict[str, list[dict[str, Any]]] = {}
        for s in raw_sections:
            if not isinstance(s, dict):
                raise Exception(invalid_item_msg)
            sid = s.get("id")
            if not (type(sid) is int and sid > 0) or sid in by_id:
                raise Exception(invalid_id_msg)
            by_id[sid] = s
            sname = s.get("name")
            if isinstance(sname, str):
                by_name.setdefault(sname, []).append(s)
        return by_id, by_name

    def _extract_template_sections(self, current_detail: dict[str, Any]) -> dict[str, dict[str, Any]]:
        raw_sections = current_detail.get("sections")
        by_id, by_name = self._index_sections(
            raw_sections,
            "Kritická chyba integrity: Zdrojová homepage neobsahuje platný seznam sekcí.",
            "Kritická chyba integrity: Zdrojová homepage obsahuje neplatný záznam sekce.",
            "Kritická chyba integrity: Zdrojová homepage obsahuje neplatné nebo duplicitní ID sekce.",
        )
        self._template_section_ids = set(by_id.keys())
        self._template_sections_raw = copy.deepcopy(list(by_id.values()))
        template_by_cat: dict[str, dict[str, Any]] = {}
        for cat_name in self.payload.keys():
            matches = by_name.get(cat_name, [])
            if len(matches) == 0:
                raise Exception(f"Kategorie '{cat_name}' na aktuální homepage neexistuje.")
            if len(matches) > 1:
                raise Exception(f"Kategorie '{cat_name}' se na homepage vyskytuje vícekrát ({len(matches)}x). Mapování není jednoznačné.")
            matched_sec = matches[0]
            if matched_sec.get("type") in AUTOMATIC_SECTION_TYPES:
                raise Exception( f"Kategorii '{cat_name}' nelze ručně upravit (typ '{matched_sec.get('type')}'). " f"Obsah této sekce se v CMS generuje automaticky.")
            template_by_cat[cat_name] = matched_sec
        return template_by_cat

    def _fetch_raw_template_section_detail(self, sec_label: str, template_sec_id: int) -> dict[str, Any]:
        if template_sec_id in self._raw_template_detail_by_id:
            return self._raw_template_detail_by_id[template_sec_id]
        raw_td = self._make_request("GET", f"/admin/sections/{template_sec_id}")
        if not isinstance(raw_td, dict):
            raise Exception(f"Kritická chyba integrity: Server vrátil neplatný detail zdrojové sekce '{sec_label}' (ID {template_sec_id}).")
        expected_source = self.state.get("source_id")
        if expected_source is not None and raw_td.get("homepage") != expected_source:
            raise Exception(
                f"Kritická chyba integrity: Detail zdrojové sekce '{sec_label}' (ID {template_sec_id}) "
                f"nepatří ke zdrojové homepage (ID {expected_source})."
            )
        if "id" in raw_td and raw_td.get("id") != template_sec_id:
            raise Exception(f"Kritická chyba integrity: Detail zdrojové sekce '{sec_label}' vrátil nesouhlasné ID.")
        self._raw_template_detail_by_id[template_sec_id] = raw_td
        return raw_td

    def _ensure_template_section_detail(self, cat_name: str, template_sec: dict[str, Any] | None) -> dict[str, Any] | None:
        if template_sec is None:
            return None
        if cat_name in self._template_details_by_cat:
            return self._template_details_by_cat[cat_name]
        t_sid = template_sec.get("id")
        if not (type(t_sid) is int and t_sid > 0):
            raise Exception(f"Kritická chyba integrity: Zdrojová sekce '{cat_name}' nemá platné ID.")
        raw_td = self._fetch_raw_template_section_detail(cat_name, t_sid)
        self._compare_section_metadata(cat_name, template_sec, raw_td, "přehled předlohy vs. detail sekce předlohy")
        
        if raw_td.get("type") in AUTOMATIC_SECTION_TYPES:
            raise Exception( f"Kategorii '{cat_name}' nelze ručně upravit (typ '{raw_td.get('type')}'). " f"Obsah této sekce se v CMS generuje automaticky.")

        t_names = raw_td.get("names")
        t_names_map = self._translations_to_lang_map(t_names, allow_empty=False, require_nonblank=True)
        if not isinstance(t_names, list) or t_names_map is None:
            raise Exception(f"Kritická chyba integrity: Zdrojová sekce '{cat_name}' (ID {t_sid}) nemá platné lokalizované názvy ('names').")

        t_summary_name = template_sec.get("name")
        if isinstance(t_summary_name, str) and t_summary_name.strip():
            if "cs" in t_names_map and t_names_map["cs"] != t_summary_name:
                raise Exception(
                    f"Kritická chyba integrity: Český název v detailu předlohy sekce '{cat_name}' ({t_names_map['cs']!r}) "
                    f"neodpovídá názvu v přehledu předlohy ({t_summary_name!r})."
                )
            if "cs" not in t_names_map and t_summary_name not in t_names_map.values():
                raise Exception(
                    f"Kritická chyba integrity: Název zdrojové sekce '{cat_name}' ({t_summary_name!r}) se nenachází v jejích překladech."
                )

        t_items = raw_td.get("items")
        if not isinstance(t_items, list) or not self._is_valid_section_items(t_items):
            raise Exception(
                f"Kritická chyba integrity: Detail zdrojové sekce '{cat_name}' (ID {t_sid}) nemá platný seznam položek ('items') a vlastních popisků ('custom_names')."
            )

        if "items" in template_sec:
            ts_items = template_sec.get("items")
            if not isinstance(ts_items, list) or not all(isinstance(i, dict) and type(i.get("play_id")) is int and i["play_id"] > 0 for i in ts_items):
                raise Exception(f"Kritická chyba integrity: Přehled zdrojové sekce '{cat_name}' (ID {t_sid}) nemá platný seznam 'items'.")
            if [i["play_id"] for i in ts_items] != [i["play_id"] for i in t_items]:
                raise Exception(f"Kritická chyba integrity: Seznam filmů ve zdrojové sekci '{cat_name}' (ID {t_sid}) se liší mezi přehledem a detailem.")
            for ts_i, td_i in zip(ts_items, t_items):
                if "custom_names" in ts_i:
                    if self._translations_to_lang_map(ts_i["custom_names"], allow_empty=True) is None:
                        raise Exception(
                            f"Kritická chyba integrity: Přehled zdrojové sekce '{cat_name}' obsahuje neplatné popisky u filmu ID {td_i['play_id']}."
                        )
                    if not self._translations_equal(ts_i["custom_names"], td_i["custom_names"]):
                        raise Exception(
                            f"Kritická chyba integrity: Vlastní popisky ve zdrojové sekci '{cat_name}' u filmu ID {td_i['play_id']} "
                            f"se liší mezi přehledem a detailem předlohy."
                        )

        cnames_by_pid: dict[int, list[dict[str, str]]] = {}
        norm_items: list[dict[str, Any]] = []
        for td_i in t_items:
            pid = td_i["play_id"]
            norm_cn = self._normalize_translations_list(td_i["custom_names"])
            if pid in cnames_by_pid and not self._translations_equal(cnames_by_pid[pid], norm_cn):
                raise Exception(f"Kritická chyba integrity: Duplicitní film ID {pid} s rozdílnými popisky ve zdrojové sekci '{cat_name}'.")
            cnames_by_pid[pid] = norm_cn
            norm_items.append({"play_id": pid, "custom_names": norm_cn})

        normalized_td = {
            "id": t_sid,
            "homepage": raw_td.get("homepage"),
            "names": self._normalize_translations_list(t_names),
            "items": norm_items,
            "custom_names_by_play": cnames_by_pid,
        }
        self._template_details_by_cat[cat_name] = normalized_td
        return normalized_td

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
        expected_draft_hp_id = draft_detail.get("id", self.state.get("draft_id"))

        t_positions: list[int] = [
            s["position"]
            for s in self._template_sections_raw
            if isinstance(s, dict) and type(s.get("position")) is int
        ]
        d_positions: list[int] = [
            s["position"]
            for s in draft_sections
            if isinstance(s, dict) and type(s.get("position")) is int
        ]
        allow_normalized_pos = (
            len(t_positions) == len(draft_sections)
            and len(d_positions) == len(draft_sections)
            and t_positions == sorted(set(t_positions))
            and d_positions == list(range(len(draft_sections)))
        )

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
            if not allow_normalized_pos and ("position" in t_sec or "position" in d_sec) and t_sec.get("position") != d_sec.get("position"):
                self.state["conflict_detected"] = True
                raise Exception(
                    f"Konflikt nebo neúplný klon v CMS: Pozice sekce '{t_sec.get('name') or idx}' "
                    f"neodpovídá předloze ({t_sec.get('position')!r} vs. {d_sec.get('position')!r})."
                )
            sec_label = str(t_sec.get("name") or f"#{idx}")
            self._compare_section_metadata(sec_label, t_sec, d_sec, "kontrola klonu předlohy vs. draft", require_same_keys=True)

            if t_sec.get("type") not in AUTOMATIC_SECTION_TYPES and d_sec.get("id") not in modified_ids:
                t_items = t_sec.get("items") if "items" in t_sec else None
                d_items = d_sec.get("items") if "items" in d_sec else None

                if t_items is None:
                    t_sid = t_sec.get("id")
                    if type(t_sid) is int and t_sid > 0:
                        raw_td = self._fetch_raw_template_section_detail(sec_label, t_sid)
                        t_items = raw_td.get("items")
                if d_items is None:
                    d_sid = d_sec.get("id")
                    if type(d_sid) is int and d_sid > 0:
                        raw_dd = self._make_request("GET", f"/admin/sections/{d_sid}")
                        if not isinstance(raw_dd, dict) or (expected_draft_hp_id is not None and raw_dd.get("homepage") != expected_draft_hp_id):
                            self.state["conflict_detected"] = True
                            raise Exception(f"Kritická chyba integrity: Neplatný detail klonované ruční sekce '{sec_label}' (ID {d_sid}).")
                        d_items = raw_dd.get("items")

                if not isinstance(t_items, list) or not isinstance(d_items, list):
                    self.state["conflict_detected"] = True
                    raise Exception(f"Kritická chyba integrity: Ruční sekce '{sec_label}' nemá platný seznam 'items'.")
                if not all(isinstance(i, dict) and type(i.get("play_id")) is int and i["play_id"] > 0 for i in t_items):
                    raise Exception(f"Kritická chyba integrity: Neplatné položky v předloze sekce '{sec_label}'.")
                if not all(isinstance(i, dict) and type(i.get("play_id")) is int and i["play_id"] > 0 for i in d_items):
                    self.state["conflict_detected"] = True
                    raise Exception(f"Kritická chyba integrity: Neplatné položky v klonu sekce '{sec_label}'.")

                if [i["play_id"] for i in t_items] != [i["play_id"] for i in d_items]:
                    self.state["conflict_detected"] = True
                    raise Exception(
                        f"Konflikt nebo poškozený klon v CMS: Obsah ruční sekce '{sec_label}' "
                        f"v draftu neodpovídá zdrojové předloze."
                    )

                if any(("custom_names" in ti) != ("custom_names" in di) for ti, di in zip(t_items, d_items)):
                    t_sid = t_sec.get("id")
                    d_sid = d_sec.get("id")
                    if any("custom_names" not in ti for ti in t_items) and type(t_sid) is int and t_sid > 0:
                        t_items = self._fetch_raw_template_section_detail(sec_label, t_sid).get("items")
                    if any("custom_names" not in di for di in d_items) and type(d_sid) is int and d_sid > 0:
                        raw_dd = self._make_request("GET", f"/admin/sections/{d_sid}")
                        if not isinstance(raw_dd, dict) or (expected_draft_hp_id is not None and raw_dd.get("homepage") != expected_draft_hp_id):
                            self.state["conflict_detected"] = True
                            raise Exception(f"Kritická chyba integrity: Neplatný detail klonované ruční sekce '{sec_label}' (ID {d_sid}).")
                        d_items = raw_dd.get("items")
                    if not isinstance(t_items, list) or not isinstance(d_items, list) or [i.get("play_id") for i in t_items] != [i.get("play_id") for i in d_items]:
                        self.state["conflict_detected"] = True
                        raise Exception(f"Kritická chyba integrity: Nelze ověřit popisky položek ruční sekce '{sec_label}'.")

                for ti, di in zip(t_items, d_items):
                    if "custom_names" in ti or "custom_names" in di:
                        if "custom_names" not in ti or "custom_names" not in di:
                            self.state["conflict_detected"] = True
                            raise Exception(f"Kritická chyba integrity: Chybí údaj 'custom_names' u filmu ID {ti['play_id']} v ruční sekci '{sec_label}'.")
                        t_cn_map = self._translations_to_lang_map(ti["custom_names"], allow_empty=True)
                        d_cn_map = self._translations_to_lang_map(di["custom_names"], allow_empty=True)
                        if t_cn_map is None or d_cn_map is None:
                            self.state["conflict_detected"] = True
                            raise Exception(f"Kritická chyba integrity: Neplatné vlastní popisky u filmu ID {ti['play_id']} v ruční sekci '{sec_label}'.")
                        if t_cn_map != d_cn_map:
                            self.state["conflict_detected"] = True
                            raise Exception(
                                f"Konflikt nebo poškozený klon v CMS: Vlastní popisky u filmu ID {ti['play_id']} "
                                f"v ruční sekci '{sec_label}' neodpovídají zdrojové předloze."
                            )

    def _verify_and_map_draft_sections(
        self,
        draft_detail: dict[str, Any],
        template_by_cat: dict[str, dict[str, Any]] | None = None,
    ) -> dict[int, dict[str, Any]]:
        sections_by_id, by_name = self._index_sections(
            draft_detail.get("sections"),
            "Kritická chyba integrity: Cílový draft neobsahuje platný seznam sekcí.",
            "Kritická chyba integrity: Cílový draft obsahuje neplatný záznam sekce.",
            "Kritická chyba integrity: Cílový draft obsahuje neplatné nebo duplicitní ID sekce.",
        )

        overlapping_ids = set(sections_by_id.keys()) & self._template_section_ids
        if overlapping_ids:
            self.state["conflict_detected"] = True
            raise Exception(f"Kritická chyba integrity: Cílový draft sdílí ID sekcí ({sorted(overlapping_ids)}) s publikovanou předlohou. Zápis byl zablokován.")

        existing_map = self.state.get("section_map")
        has_pinned_map = isinstance(existing_map, dict)
        new_map: dict[str, int] = {}

        for cat_name in self.payload.keys():
            matches = by_name.get(cat_name, [])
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
        if not isinstance(obj, dict) or "language" not in obj or "value" not in obj:
            return False
        return (
            isinstance(obj["language"], str)
            and obj["language"] in VALID_OPENAPI_LANGUAGES
            and isinstance(obj["value"], str)
            and len(obj["value"]) <= 5000
        )

    def _translations_to_lang_map(
        self,
        raw_list: Any,
        allow_empty: bool = True,
        require_nonblank: bool = False,
    ) -> dict[str, str] | None:
        if not isinstance(raw_list, list):
            return None
        if not allow_empty and not raw_list:
            return None
        lang_map: dict[str, str] = {}
        for item in raw_list:
            if not self._is_valid_translation(item):
                return None
            lang = item["language"]
            if lang in lang_map:
                return None
            lang_map[lang] = item["value"]
        if require_nonblank and not any(bool(v.strip()) for v in lang_map.values()):
            return None
        return lang_map

    def _normalize_translations_list(self, raw_list: list[dict[str, Any]]) -> list[dict[str, str]]:
        return [{"language": item["language"], "value": item["value"]} for item in raw_list]

    def _translations_equal(self, list_a: Any, list_b: Any) -> bool:
        map_a = self._translations_to_lang_map(list_a, allow_empty=True)
        map_b = self._translations_to_lang_map(list_b, allow_empty=True)
        return map_a is not None and map_b is not None and map_a == map_b

    def _custom_names_maps_equal(self, map_a: Any, map_b: Any) -> bool:
        if not isinstance(map_a, dict) or not isinstance(map_b, dict):
            return False
        norm_a = {str(k): v for k, v in map_a.items()}
        norm_b = {str(k): v for k, v in map_b.items()}
        if set(norm_a.keys()) != set(norm_b.keys()):
            return False
        return all(self._translations_equal(norm_a[k], norm_b[k]) for k in norm_a.keys())
    
    def _is_valid_section_items(self, items_val: Any) -> bool:
        if not isinstance(items_val, list):
            return False
        for item in items_val:
            if not (isinstance(item, dict) and type(item.get("play_id")) is int and item["play_id"] > 0):
                return False
            if "custom_names" not in item or self._translations_to_lang_map(item["custom_names"], allow_empty=True) is None:
                return False
        return True

    def _validate_and_snapshot_section( self, cat_name: str, section_id: int, draft_sec: dict[str, Any], section_detail: Any, template_sec: dict[str, Any] | None = None, etag: str | None = None, mode: str = "pre_put", ) -> dict[str, Any]:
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
        
        if section_detail.get("type") in AUTOMATIC_SECTION_TYPES:
            raise Exception( f"Kategorii '{cat_name}' nelze ručně upravit (typ '{section_detail.get('type')}'). " f"Obsah této sekce se v CMS generuje automaticky.")
        if template_sec is not None:
            self._compare_section_metadata(cat_name, template_sec, section_detail, "předloha vs. detail sekce")

        lp_val = section_detail["landing_page"] if "landing_page" in section_detail else draft_sec.get("landing_page")
        if type(lp_val) is not bool:
            raise Exception(f"Kritická chyba integrity: Sekce '{cat_name}' (ID {section_id}) nemá platný údaj 'landing_page'.")

        names_val = section_detail.get("names")
        names_map = self._translations_to_lang_map(names_val, allow_empty=False, require_nonblank=True)
        if not isinstance(names_val, list) or names_map is None:
            raise Exception(f"Kritická chyba integrity: Sekce '{cat_name}' (ID {section_id}) nemá platné lokalizované názvy ('names').")

        summary_name = draft_sec.get("name")
        if isinstance(summary_name, str) and summary_name.strip():
            if "cs" in names_map and names_map["cs"] != summary_name:
                self.state["conflict_detected"] = True
                raise Exception(
                    f"Konflikt nebo neshoda názvu u sekce '{cat_name}' (ID {section_id}): "
                    f"český překlad v detailu ({names_map['cs']!r}) neodpovídá názvu v přehledu draftu ({summary_name!r})."
                )
            if "cs" not in names_map and summary_name not in names_map.values():
                self.state["conflict_detected"] = True
                raise Exception(
                    f"Konflikt nebo neshoda názvu u sekce '{cat_name}' (ID {section_id}): "
                    f"název v přehledu draftu ({summary_name!r}) chybí v překladech detailu sekce."
                )

        tmpl_detail = self._ensure_template_section_detail(cat_name, template_sec) if template_sec is not None else self._template_details_by_cat.get(cat_name)
        if isinstance(tmpl_detail, dict):
            if not self._translations_equal(names_val, tmpl_detail["names"]):
                self.state["conflict_detected"] = True
                raise Exception(
                    f"Konflikt nebo ztráta překladu názvu u sekce '{cat_name}' (ID {section_id}): "
                    f"lokalizované názvy v detailu sekce neodpovídají zdrojové předloze."
                )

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

        for d_item, det_item in zip(draft_items, items_val):
            if "custom_names" in d_item:
                if self._translations_to_lang_map(d_item["custom_names"], allow_empty=True) is None:
                    raise Exception(
                        f"Kritická chyba integrity: Přehled sekce '{cat_name}' (ID {section_id}) obsahuje neplatné popisky u filmu ID {det_item['play_id']}."
                    )
                if not self._translations_equal(d_item["custom_names"], det_item["custom_names"]):
                    self.state["conflict_detected"] = True
                    raise Exception(
                        f"Konflikt nebo ztráta vlastního popisku u sekce '{cat_name}' (ID {section_id}), film ID {det_item['play_id']}: "
                        f"přehled draftu a detail sekce vracejí odlišné 'custom_names'."
                    )

        if mode == "pre_put":
            ref_t_items = tmpl_detail["items"] if isinstance(tmpl_detail, dict) else (template_sec.get("items") if isinstance(template_sec, dict) else None)
            if isinstance(ref_t_items, list):
                tmpl_plays = [i["play_id"] for i in ref_t_items if isinstance(i, dict) and type(i.get("play_id")) is int]
                if detail_plays != tmpl_plays:
                    self.state["conflict_detected"] = True
                    raise Exception(
                        f"Konflikt v CMS u sekce '{cat_name}' (ID {section_id}): "
                        f"Seznam nebo pořadí filmů v draftu neodpovídá zdrojové předloze před prvním zápisem."
                    )
                for t_item, det_item in zip(ref_t_items, items_val):
                    if "custom_names" in t_item and not self._translations_equal(t_item["custom_names"], det_item["custom_names"]):
                        self.state["conflict_detected"] = True
                        raise Exception(
                            f"Konflikt nebo ztráta vlastního popisku u sekce '{cat_name}' (ID {section_id}), film ID {det_item['play_id']}: "
                            f"vlastní popisky v draftu neodpovídají zdrojové předloze."
                        )
        elif mode == "post_put" and isinstance(tmpl_detail, dict):
            tmpl_cnames_by_pid = tmpl_detail["custom_names_by_play"]
            for det_item in items_val:
                pid = det_item["play_id"]
                expected_cn = tmpl_cnames_by_pid.get(pid, [])
                if not self._translations_equal(det_item["custom_names"], expected_cn):
                    self.state["conflict_detected"] = True
                    raise Exception(
                        f"Ověření selhalo u sekce '{cat_name}' (ID {section_id}), film ID {pid}: "
                        f"uložené vlastní popisky ('custom_names') neodpovídají zdrojové předloze."
                    )

        clean_names = self._normalize_translations_list(names_val)
        clean_items = [
            {"play_id": i["play_id"], "custom_names": self._normalize_translations_list(i["custom_names"])}
            for i in items_val
        ]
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
            "names": clean_names,
            "items": clean_items,
            "meta": meta,
            "etag": etag,
        }

    def _assert_no_section_conflict(
        self,
        cat_name: str,
        section_id: int,
        expected_snap: dict[str, Any],
        fresh_snap: dict[str, Any],
        template_sec: dict[str, Any] | None = None,
    ) -> None:
        reasons: list[str] = []
        if expected_snap.get("id") != fresh_snap.get("id") or expected_snap.get("homepage") != fresh_snap.get("homepage"):
            reasons.append("změna identity sekce nebo draftu")
        if expected_snap.get("summary_name") != fresh_snap.get("summary_name") or not self._translations_equal(
            expected_snap.get("names"), fresh_snap.get("names")
        ):
            reasons.append("změna názvu nebo jazykového překladu")
        if expected_snap.get("landing_page") != fresh_snap.get("landing_page") or expected_snap.get("meta") != fresh_snap.get("meta"):
            reasons.append("změna typu, žánru nebo parametrů sekce")

        exp_items = expected_snap.get("items")
        fr_items = fresh_snap.get("items")
        if not isinstance(exp_items, list) or not isinstance(fr_items, list) or not self._is_valid_section_items(exp_items) or not self._is_valid_section_items(fr_items):
            reasons.append("neplatná struktura položek sekce")
        else:
            exp_plays = [i["play_id"] for i in exp_items]
            fr_plays = [i["play_id"] for i in fr_items]
            if exp_plays != fr_plays:
                reasons.append("změna filmů nebo jejich pořadí v sekci")
            else:
                for e_it, f_it in zip(exp_items, fr_items):
                    if not self._translations_equal(e_it["custom_names"], f_it["custom_names"]):
                        reasons.append(f"změna vlastních popisků u filmu ID {f_it['play_id']}")
                        break

        tmpl_detail = self._ensure_template_section_detail(cat_name, template_sec) if template_sec is not None else self._template_details_by_cat.get(cat_name)
        if isinstance(tmpl_detail, dict):
            if not self._translations_equal(expected_snap.get("names"), tmpl_detail["names"]):
                reasons.append("nesoulad uloženého snímku překladů s předlohou")
            if isinstance(fr_items, list) and self._is_valid_section_items(fr_items):
                t_items = tmpl_detail["items"]
                if [i["play_id"] for i in fr_items] != [i["play_id"] for i in t_items]:
                    reasons.append("nesoulad filmů s původní předlohou")
                else:
                    for t_it, f_it in zip(t_items, fr_items):
                        if not self._translations_equal(t_it["custom_names"], f_it["custom_names"]):
                            reasons.append(f"nesoulad popisků s předlohou u filmu ID {f_it['play_id']}")
                            break

        if expected_snap.get("etag") and fresh_snap.get("etag") and expected_snap.get("etag") != fresh_snap.get("etag"):
            reasons.append("změna verze záznamu (ETag)")

        if reasons:
            self.state["conflict_detected"] = True
            reason_str = ", ".join(reasons)
            raise Exception(
                f"Konflikt souběžné úpravy u sekce '{cat_name}' (ID {section_id}): "
                f"Od načtení došlo v CMS ke změně ({reason_str}). Přenos byl zastaven, aby nedošlo k přepsání změn editora."
            )

    def _is_own_applied_put(
        self,
        cat_name: str,
        saved_snap: dict[str, Any],
        fresh_snap: dict[str, Any],
        template_sec: dict[str, Any] | None = None,
    ) -> bool:
        if (
            saved_snap.get("id") != fresh_snap.get("id")
            or saved_snap.get("homepage") != fresh_snap.get("homepage")
            or saved_snap.get("summary_name") != fresh_snap.get("summary_name")
            or not self._translations_equal(saved_snap.get("names"), fresh_snap.get("names"))
            or saved_snap.get("landing_page") != fresh_snap.get("landing_page")
            or saved_snap.get("meta") != fresh_snap.get("meta")
        ):
            return False
        saved_items = saved_snap.get("items")
        fresh_items = fresh_snap.get("items")
        if not isinstance(saved_items, list) or not isinstance(fresh_items, list) or not self._is_valid_section_items(saved_items) or not self._is_valid_section_items(fresh_items):
            return False
        if [i["play_id"] for i in fresh_items] != self.payload.get(cat_name):
            return False
        orig_cnames = {i["play_id"]: i["custom_names"] for i in saved_items}
        if not all(self._translations_equal(i["custom_names"], orig_cnames.get(i["play_id"], [])) for i in fresh_items):
            return False
        tmpl_detail = self._ensure_template_section_detail(cat_name, template_sec) if template_sec is not None else self._template_details_by_cat.get(cat_name)
        if isinstance(tmpl_detail, dict):
            if not self._translations_equal(tmpl_detail["names"], fresh_snap.get("names")):
                return False
            tmpl_cnames = tmpl_detail["custom_names_by_play"]
            if not all(self._translations_equal(i["custom_names"], tmpl_cnames.get(i["play_id"], [])) for i in fresh_items):
                return False
        return True

    def _build_completed_snapshot(
        self,
        cat_name: str,
        snap_source: dict[str, Any],
        plays_list: list[int],
        orig_items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        orig_cnames = {
            i["play_id"]: self._normalize_translations_list(i.get("custom_names") or [])
            for i in orig_items
            if isinstance(i, dict) and type(i.get("play_id")) is int
        }
        cnames_map = {str(pid): orig_cnames.get(pid, []) for pid in plays_list}
        return {
            "summary_name": cat_name,
            "landing_page": snap_source["landing_page"],
            "names": self._normalize_translations_list(snap_source["names"]),
            "plays": list(plays_list),
            "meta": copy.deepcopy(snap_source.get("meta", {})),
            "custom_names_map": cnames_map,
        }
        
    def _check_completed_items_in_draft(self, draft_detail: dict[str, Any], progress_note: str, sections_by_id: dict[int, dict[str, Any]] | None = None) -> None:
        sec_map = self.state.get("section_map")
        done_list = self.state.get("completed_sections")
        if not isinstance(sec_map, dict) or not isinstance(done_list, list) or not done_list:
            return
        id_to_cat = {sid: cname for cname, sid in sec_map.items()}
        by_id = sections_by_id if sections_by_id is not None else {s.get("id"): s for s in draft_detail.get("sections", []) if isinstance(s, dict)}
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

    def _confirm_missing_draft_terminal(
        self,
        country_id: int,
        expected_source_id: int | None,
        expected_draft_id: int | None,
        retry: bool = True,
    ) -> str:
        if not (type(expected_draft_id) is int and expected_draft_id > 0):
            return "unconfirmed"
        detail_not_found = False
        detail_pub_terminal = False
        try:
            detail_obj = self._make_request("GET", f"/admin/homepages/{expected_draft_id}", retry=retry)
            if isinstance(detail_obj, dict) and detail_obj.get("id") == expected_draft_id:
                if self._describe_publication_state(detail_obj) in ("published", "scheduled"):
                    detail_pub_terminal = True
                else:
                    return "still_exists"
            else:
                return "unconfirmed"
        except TokenExpiredError:
            raise
        except DeterministicHttpError as det_err:
            if getattr(det_err, "status_code", None) == 404:
                detail_not_found = True
            else:
                return "unconfirmed"
        except Exception:
            return "unconfirmed"

        try:
            recheck_list = self._make_request("GET", f"/admin/homepages?country={country_id}", retry=retry)
        except TokenExpiredError:
            raise
        except Exception:
            return "unconfirmed"

        if not (isinstance(recheck_list, list) and bool(recheck_list) and all(isinstance(s, dict) for s in recheck_list)):
            return "unconfirmed"
        seen_ids: set[int] = set()
        for s in recheck_list:
            if "current" not in s or ("draft" in s and s["draft"] is not None and not isinstance(s["draft"], dict)):
                return "unconfirmed"
            c_item = s["current"]
            c_id = c_item.get("id") if isinstance(c_item, dict) else None
            if not isinstance(c_item, dict) or not (type(c_id) is int and c_id > 0) or c_id in seen_ids:
                return "unconfirmed"
            seen_ids.add(c_id)

        if any(s["current"].get("id") == expected_draft_id for s in recheck_list):
            return "published"

        matched = [s for s in recheck_list if s["current"].get("id") == expected_source_id]
        if len(matched) != 1:
            return "published" if detail_pub_terminal else "unconfirmed"

        recheck_drf = matched[0].get("draft")
        if detail_not_found and recheck_drf is None:
            return "deleted"
        if detail_pub_terminal and (recheck_drf is None or recheck_drf.get("id") != expected_draft_id):
            return "published"
        if isinstance(recheck_drf, dict) and recheck_drf.get("id") == expected_draft_id:
            return "still_exists"
        return "unconfirmed"

    def _verify_active_draft(self, country_id: int, expected_section_id: int | None = None, retry: bool = True) -> dict[str, Any]:
        expected_draft_id = self.state.get("draft_id")
        expected_source_id = self.state.get("source_id")
        done_cnt = len(self.state.get("completed_sections", []))
        progress_note = f" (před zastavením bylo zapsáno {done_cnt} z {len(self.payload)} sekcí)" if done_cnt > 0 else ""

        hp_list = self._make_request("GET", f"/admin/homepages?country={country_id}", retry=retry)
        if not (isinstance(hp_list, list) and bool(hp_list) and all(isinstance(s, dict) for s in hp_list)):
            raise Exception(f"Chyba vazby: Nepodařilo se jednoznačně ověřit aktivní slot homepage{progress_note}.")

        seen_cur_ids: set[int] = set()
        for s in hp_list:
            if "current" not in s or ("draft" in s and s["draft"] is not None and not isinstance(s["draft"], dict)):
                raise Exception(f"Chyba vazby: Odpověď serveru neobsahuje úplnou informaci o slotech 'current' a 'draft'{progress_note}.")
            c_item = s["current"]
            c_id = c_item.get("id") if isinstance(c_item, dict) else None
            if not isinstance(c_item, dict) or not (type(c_id) is int and c_id > 0) or c_id in seen_cur_ids:
                raise Exception(f"Chyba vazby: Nepodařilo se jednoznačně ověřit aktivní produkční homepage{progress_note}.")
            seen_cur_ids.add(c_id)

        matched_draft_in_cur = next(
            (s["current"] for s in hp_list if expected_draft_id is not None and s["current"].get("id") == expected_draft_id),
            None,
        )
        if matched_draft_in_cur is not None:
            self._invalidate_draft_state()
            if self._describe_publication_state(matched_draft_in_cur) == "scheduled":
                self._raise_unexpected_draft_pub_state(matched_draft_in_cur, f"Kritická chyba: Cílový draft (ID {expected_draft_id})", progress_note)
            raise Exception(f"Kritická chyba: Cílový draft (ID {expected_draft_id}) byl během přenosu publikován do živého vysílání{progress_note}!")

        matched_slots = [s for s in hp_list if s["current"].get("id") == expected_source_id]
        if len(matched_slots) != 1:
            self._invalidate_draft_state()
            raise Exception(f"Chyba vazby: Během přenosu se změnila aktuální produkční verze homepage{progress_note}.")

        hp_slot = matched_slots[0]
        cur_obj = hp_slot["current"]
        drf_obj = hp_slot.get("draft")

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
            terminal_reason = self._confirm_missing_draft_terminal(country_id, expected_source_id, expected_draft_id, retry=retry)
            if terminal_reason == "published":
                self._invalidate_draft_state()
                raise Exception(f"Kritická chyba: Cílový draft (ID {expected_draft_id}) byl během přenosu publikován nebo naplánován k publikaci{progress_note}!")
            if terminal_reason == "deleted":
                self._invalidate_draft_state()
                raise Exception(f"Chyba vazby: Cílový draft (ID {expected_draft_id}) již není aktivním draftem homepage{progress_note}.")
            if terminal_reason == "still_exists":
                raise Exception(
                    f"Rozpor stavu v CMS: Přehled homepages neuvádí aktivní draft, ale detail cílového draftu (ID {expected_draft_id}) "
                    f"na serveru stále existuje{progress_note}."
                )
            raise Exception(
                f"Chyba vazby: V přehledu homepages chybí cílový draft (ID {expected_draft_id}) a jeho stav se nepodařilo jednoznačně ověřit{progress_note}."
            )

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
            or not (isinstance(draft_detail.get("name"), str) and bool(draft_detail["name"].strip()))
        ):
            raise Exception(f"Kritická chyba integrity: Detail draftu (ID {expected_draft_id}) neodpovídá očekávané identitě, zemi nebo předloze{progress_note}.")

        if not self._is_unpublished_draft(draft_detail, require_explicit=False):
            if self._describe_publication_state(draft_detail) in ("scheduled", "published"):
                self._invalidate_draft_state()
            self._raise_unexpected_draft_pub_state(draft_detail, f"Kritická chyba: Cílový draft (ID {expected_draft_id})", progress_note)

        self._verify_full_clone_structure(draft_detail)

        mapped_by_id: dict[int, dict[str, Any]] | None = None
        if isinstance(self.state.get("section_map"), dict):
            mapped_by_id = self._verify_and_map_draft_sections(draft_detail)
            self._check_completed_items_in_draft(draft_detail, progress_note, sections_by_id=mapped_by_id)

        if expected_section_id is not None:
            draft_sec_ids = set(mapped_by_id.keys()) if mapped_by_id is not None else {s.get("id") for s in draft_detail.get("sections", []) if isinstance(s, dict)}
            if expected_section_id not in draft_sec_ids:
                self.state["conflict_detected"] = True
                raise Exception(f"Konflikt v CMS: Sekce ID {expected_section_id} již nepatří k cílovému draftu (ID {expected_draft_id}){progress_note}.")

        return draft_detail