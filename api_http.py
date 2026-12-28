import json
import re
import time
import copy
import uuid
import socket
import threading
import requests
import security
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from requests.adapters import HTTPAdapter
from requests.exceptions import HTTPError, RequestException
from requests.utils import get_environ_proxies
from PySide6.QtCore import QThread, Signal
from app_log import log
from utils import normalize_url
from recovery_store import clean_persisted_state, save_recovery_file_atomic, is_same_recovery_owner, is_valid_recovery_data, has_nested_recovery_backup, select_confirmed_backup
from api_exceptions import TokenExpiredError, UncertainRequestError, DeterministicHttpError, _PutAlreadyApplied

# Kódy používané pro homepage a sekce. Neznámá odpověď zůstane jen pod HTTP statusem.
_CMS_CAUSES = frozenset({"UNKNOWN", "INTERNAL_ERROR", "UNAUTHORIZED", "VALIDATION", "NOT_ENOUGH_PERMISSIONS", "NOT_IMPLEMENTED", "CONFLICT", "STATE_INVALID", "UNSUPPORTED_CONTENT_TYPE", "HOMEPAGE_DOES_NOT_EXIST", "HOMEPAGE_HAS_ALREADY_DRAFT", "HOMEPAGE_IS_DRAFT", "HOMEPAGE_INVALID_PUBLICATION", "SECTION_DOES_NOT_EXIST", "SECTION_IMMUTABLE", "SECTION_CONTENT_MISMATCH", "COUNTRY_DOES_NOT_EXIST", "COUNTRY_NOT_ALLOWED", "GENRE_DOES_NOT_EXIST", "PLAY_DOES_NOT_EXIST", "NO_TRANSLATIONS_PROVIDED", "LENGTH_OUT_OF_BOUNDS", "INVALID_INTERVAL"})
_TRACE_ID = re.compile(r"[0-9a-fA-F]{16,32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _error_metadata(response: requests.Response, token: str) -> tuple[str | None, str | None]: #Z chybové odpovědi čte jen známý kód a běžný formát ID pro dohledání v CMS.
    try:
        body = response.json()
    except (ValueError, RecursionError):
        return None, None
    if not isinstance(body, dict):
        return None, None
    cause = body.get("cause")
    cause = cause.strip() if isinstance(cause, str) else None
    if cause not in _CMS_CAUSES:
        cause = None
    trace = body.get("traceId")
    if not isinstance(trace, str) or not _TRACE_ID.fullmatch(trace) or (token and token in trace):
        trace = None
    return cause, trace

class TransferCancelledError(Exception):
    pass

class ApiHttpWorker(QThread):
    success = Signal(str)
    error = Signal(str, dict)
    token_expired = Signal(dict)
    status_info = Signal(str)
    state_persisted = Signal(dict)
    homepage_selection_needed = Signal(list)
    cancelled = Signal()
    
    def __init__(self, api_url, token, homepage, payload, recovery_state = None, recovery_file: Path | str | None = None, replaceable_owner: dict[str, Any] | None = None, preferred_source_id: int | None = None, allow_homepage_prompt: bool = False):
        super().__init__()
        self.api_url = normalize_url(api_url)
        self.token = token
        self.homepage = homepage
        self.payload = payload
        self.is_recovery = recovery_state is not None
        self.recovery_input = copy.deepcopy(recovery_state)
        self.replaceable_owner = copy.deepcopy(replaceable_owner) if (recovery_state is None and isinstance(replaceable_owner, dict)) else None
        self.preferred_source_id: int | None = preferred_source_id if (type(preferred_source_id) is int and preferred_source_id > 0) else None
        self.allow_homepage_prompt: bool = bool(allow_homepage_prompt)
        self._hp_select_event = threading.Event()
        self._hp_selected_id: int | None = None
        self._backup_recovery: dict[str, Any] | None = None
        self._replacement_block_reason: str | None = None
        if self.replaceable_owner is not None:
            if has_nested_recovery_backup(self.replaceable_owner):
                self._replacement_block_reason = ("Nelze zahájit další nový přenos, dokud není vyřešen předchozí neověřený pokus se zálohou rozpracovaného přenosu. Nejprve zkontrolujte stav v CMS a zvolte 'Dokončit přenos' nebo 'Vrátit původní přenos'.")
            elif is_valid_recovery_data(self.replaceable_owner):
                self._backup_recovery = select_confirmed_backup(self.replaceable_owner)
        self.recovery_file = Path(recovery_file) if recovery_file is not None else (security.APP_DIR / "recovery_state.json")
        self._last_etag: str | None = None
        self._session: requests.Session | None = None
        self._network_unreachable: bool = False
        self._template_section_ids: set[int] = set()
        self._template_sections_raw: list[dict[str, Any]] = []
        self._template_details_by_cat: dict[str, dict[str, Any]] = {}
        self._raw_template_detail_by_id: dict[int, dict[str, Any]] = {}
        self._operation_id: str = (recovery_state["operation_id"] if isinstance(recovery_state, dict) and isinstance(recovery_state.get("operation_id"), str) and recovery_state["operation_id"].strip()else uuid.uuid4().hex)
        self.state: dict[str, Any]
        if not self.is_recovery:
            self.state = {"operation_id": self._operation_id, "source_id": None, "draft_id": None, "post_in_flight": False, "in_flight_section": None, "completed_sections": [], "section_map": None, "section_snapshots": {}, "completed_snapshots": {}, "api_url": self.api_url, "homepage": self.homepage, "payload": self.payload,}
        else:
            self.state = {"preserve_recovery": True}
            
    def provide_selected_homepage(self, source_id: int | None) -> None:
        self._hp_selected_id = source_id if (type(source_id) is int and source_id > 0) else None
        self._hp_select_event.set()
    
    def _check_recovery_file_ownership(self, allow_replaceable: bool = False) -> bool:
        if not self.recovery_file.exists():
            return True
        try:
            existing = json.loads(self.recovery_file.read_text(encoding="utf-8"))
        except Exception:
            return False
        compare_target = self.recovery_input if (self.is_recovery and isinstance(self.recovery_input, dict)) else self.state
        if is_same_recovery_owner(existing, compare_target):
            return True
        if allow_replaceable and not self.is_recovery and isinstance(self.replaceable_owner, dict):
            return is_same_recovery_owner(existing, self.replaceable_owner)
        return False
    
    def _persist_state(self) -> None:
        if self._replacement_block_reason is not None:
            self.state["preserve_recovery"] = True
            raise Exception(self._replacement_block_reason)

        if self.recovery_file.exists():
            if not self._check_recovery_file_ownership(allow_replaceable=True):
                if self.state.get("draft_id") is None and not self.state.get("post_in_flight"):
                    self.state["preserve_recovery"] = True
                raise Exception("Na disku již existuje jiný uložený rozpracovaný přenos. Zápis byl zastaven, aby nedošlo k přepsání cizí obnovy.")
            if not self.is_recovery and isinstance(self.replaceable_owner, dict):
                try:
                    existing = json.loads(self.recovery_file.read_text(encoding="utf-8"))
                except Exception:
                    existing = None
                if isinstance(existing, dict) and is_same_recovery_owner(existing, self.replaceable_owner):
                    try:
                        self._backup_recovery = select_confirmed_backup(existing)
                    except ValueError as ve:
                        if self.state.get("draft_id") is None:
                            self.state["preserve_recovery"] = True
                        raise Exception(str(ve))

        clean_state = clean_persisted_state(self.state)
        if clean_state.get("post_in_flight") and clean_state.get("draft_id") is None and isinstance(self._backup_recovery, dict):
            clean_state["previous_recovery"] = copy.deepcopy(self._backup_recovery)
        elif clean_state.get("draft_id") is not None:
            clean_state.pop("previous_recovery", None)

        try:
            save_recovery_file_atomic(self.recovery_file, clean_state, already_clean=True)
        except Exception as e:
            if (self.replaceable_owner is not None or self._backup_recovery is not None) and self.state.get("draft_id") is None and not self.state.get("post_in_flight"):
                self.state["preserve_recovery"] = True
            raise Exception(f"Kritická chyba ukládání stavu přenosu na disk: {e}")

        if "previous_recovery" in clean_state:
            self.state["previous_recovery"] = copy.deepcopy(clean_state["previous_recovery"])
        else:
            self.state.pop("previous_recovery", None)

        if clean_state.get("draft_id") is not None:
            self.replaceable_owner = None
            self._backup_recovery = None
        self.state_persisted.emit(clean_state)

    def _restore_or_clear_persisted_state(self, preserve_note: bool = True) -> None:
        if not isinstance(self._backup_recovery, dict):
            self._clear_persisted_state()
            return
        restored = copy.deepcopy(self._backup_recovery)
        if self.recovery_file.exists() and not self._check_recovery_file_ownership(allow_replaceable=True):
            return
        try:
            save_recovery_file_atomic(self.recovery_file, restored, already_clean=True)
        except OSError:
            self.state["restore_failed"] = True
            return
        if preserve_note:
            self.state["preserve_recovery"] = True
        self.state_persisted.emit(restored)
    
    def _clear_persisted_state(self) -> None:
        if self.recovery_file.exists() and not self._check_recovery_file_ownership():
            return
        try:
            self.recovery_file.unlink(missing_ok=True)
        except OSError:
            return
        self.state_persisted.emit({})
    
    def _invalidate_draft_state(self) -> None:
        if self._backup_recovery is not None and self.state.get("draft_id") is None:
            self._restore_or_clear_persisted_state(preserve_note=False)
        else:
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
        
    @staticmethod
    def _build_deterministic_http_error(message: str, status: int, cause: str | None = None) -> DeterministicHttpError:
        err = DeterministicHttpError(message)
        setattr(err, "status_code", status)
        setattr(err, "cause_code", cause)
        return err
        
    def _is_server_tcp_reachable(self, timeout_sec: float = 2.0) -> bool:
        if self._session is None or type(self._session) is not requests.Session:
            return True
        if getattr(self._session.request, "__func__", None) is not requests.Session.request:
            return True
        adapter = self._session.get_adapter(self.api_url)
        if type(adapter) is not HTTPAdapter or getattr(adapter.send, "__func__", None) is not HTTPAdapter.send:
            return True
        if get_environ_proxies(self.api_url):
            return True
        parsed = urlparse(self.api_url)
        host = parsed.hostname
        if not host:
            return True
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        result_ok = False
        done_evt = threading.Event()

        def _probe() -> None:
            nonlocal result_ok
            try:
                infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
                for af, socktype, proto, _canon, sa in infos[:2]:
                    sock = socket.socket(af, socktype, proto)
                    try:
                        sock.settimeout(timeout_sec)
                        sock.connect(sa)
                        result_ok = True
                        return
                    except OSError:
                        pass
                    finally:
                        sock.close()
            except OSError:
                pass
            finally:
                done_evt.set()

        probe_thread = threading.Thread(target=_probe, daemon=True)
        probe_thread.start()
        done_evt.wait(timeout=timeout_sec)
        return result_ok

    def _make_request(self, method: str, endpoint: str, retry: bool = True, before_retry = None, **kwargs):
        url = f"{self.api_url}{endpoint}"
            
        if self._session is None:
            base_headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json", "Accept-Language": "cs"}
            extra_headers = kwargs.get("headers")
            kwargs["headers"] = {**base_headers, **extra_headers} if isinstance(extra_headers, dict) else base_headers
                
        max_retries = 3 if retry else 1
        last_error = None
        req_timeout = kwargs.pop("timeout", (2.5, 5))
        self._network_unreachable = False
            
        for attempt in range(max_retries):
            transport_failed = False
            if attempt > 0 and callable(before_retry):
                try:
                    before_retry()
                except _PutAlreadyApplied:
                    return {}
            try:
                requester = self._session if self._session is not None else requests
                response = requester.request(method, url, timeout = req_timeout, **kwargs)
                response.raise_for_status()
                log.info("%s %s -> %s", method, endpoint, response.status_code)
                self._last_etag = response.headers.get("ETag")
                return response.json()
            except HTTPError as e:
                if e.response is None:
                    raise UncertainRequestError("Chyba komunikace s API: chybí odpověď serveru.") from None

                status = e.response.status_code
                err_cause, trace_id = _error_metadata(e.response, self.token)
                log.warning("%s %s -> %s, cause=%s, traceId=%s", method, endpoint, status, err_cause or "-", trace_id or "-")
                cause_note = f", {err_cause}" if err_cause else ""

                if status == 401:
                    raise TokenExpiredError() from None
                elif status == 403:
                    if err_cause == "SECTION_DOES_NOT_EXIST" and "/admin/sections/" in endpoint:
                        self.state["conflict_detected"] = True
                        raise self._build_deterministic_http_error("Konflikt v CMS (SECTION_DOES_NOT_EXIST): Cílová sekce v draftu neexistuje nebo byla odstraněna.", status, err_cause) from None
                    raise self._build_deterministic_http_error("Chyba oprávnění: Nemáte přístup k této akci.", status, err_cause) from None
                elif status == 404 and "/admin/sections/" in endpoint:
                    if err_cause == "SECTION_IMMUTABLE":
                        raise self._build_deterministic_http_error("Sekci nelze upravit (SECTION_IMMUTABLE): Obsah této sekce se v CMS generuje automaticky.", status, err_cause) from None
                    self.state["conflict_detected"] = True
                    raise self._build_deterministic_http_error("Konflikt v CMS (404): Cílová sekce byla v průběhu přenosu z draftu odstraněna.", status, err_cause) from None
                elif status in (409, 412):
                    self.state["conflict_detected"] = True
                    raise self._build_deterministic_http_error(f"Konflikt souběžné úpravy v CMS ({status}{cause_note}).", status, err_cause) from None
                elif status == 429:
                    if retry and attempt < max_retries - 1:
                        try:
                            retry_time = int(e.response.headers.get("Retry-After", 5))
                        except (ValueError, TypeError):
                            retry_time = 5

                        retry_time = min(max(retry_time, 1), 30)
                        time.sleep(retry_time)
                        continue
                    else:
                        raise self._build_deterministic_http_error("Chyba API (429): Server je přetížen, zkuste to prosím později.", status, err_cause) from None
                elif status >= 500:
                    last_error = f"HTTP {status}{cause_note}"
                else:
                    raise self._build_deterministic_http_error(f"Chyba API ({status}{cause_note}): Server požadavek odmítl.", status, err_cause) from None
            except RequestException as e:
                log.warning("%s %s: %s", method, endpoint, type(e).__name__)

                if isinstance(e, requests.exceptions.InvalidHeader):
                    last_error = "Neplatná hlavička požadavku. Zkontrolujte vložený access token."
                elif isinstance(e, requests.exceptions.Timeout):
                    last_error = "Vypršel časový limit požadavku."
                elif isinstance(e, requests.exceptions.SSLError):
                    last_error = "Nepodařilo se ověřit zabezpečené spojení."
                elif isinstance(e, requests.exceptions.ConnectionError):
                    last_error = "Nepodařilo se spojit se serverem."
                elif isinstance(e, requests.exceptions.JSONDecodeError):
                    last_error = "Server vrátil neplatnou odpověď."
                else:
                    last_error = "Chyba při komunikaci se serverem."

                transport_failed = True
            except ValueError:
                last_error = "Neplatný formát požadavku nebo odpovědi."

            if retry and attempt < max_retries - 1:
                time.sleep(1)
                if transport_failed and not self._is_server_tcp_reachable(timeout_sec=2.0):
                    self._network_unreachable = True
                    break
        if self._network_unreachable:
            raise UncertainRequestError(f"Chyba komunikace s API (server je nedostupný): {last_error}")
        raise UncertainRequestError(f"Chyba komunikace s API (počet pokusů: {max_retries}). Poslední chyba: {last_error}")