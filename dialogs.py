from PySide6.QtWidgets import QMessageBox, QDialog, QVBoxLayout, QHBoxLayout, QFormLayout, QPushButton, QLineEdit, QLabel, QListWidget, QListWidgetItem
from PySide6.QtCore import Qt
from typing import TypedDict
from datetime import datetime, timezone
from urllib.parse import urlparse
import hashlib
from security import load_credentials
import data_types as dt
from utils import normalize_url
from config import SERVER_HOST_HASHES

class _RecoverySummary(TypedDict):
    region_upper: str
    country_id: int
    api_url: str
    locked_url: str
    source_id: str
    draft_label: str
    sec_names: list[str]
    secs_str: str
    total_cnt: int
    done_cnt: int
    prev_note: str
    
class CMSDialog(QDialog):
    def __init__(self, parent = None, clear_token: bool = False, region: str = "cz", payload: dict | None = None, recovery_state: dict | None = None, initial_api_url: str | None = None):
        super().__init__(parent)
        self._locked_url: str | None = None
        self.setMinimumWidth(350)
        layout = QVBoxLayout(self)
        form_layout = QFormLayout()
        self.api_url = QLineEdit(self)
        self.api_url.setPlaceholderText("Vložte URL API...")
        self.input_token = QLineEdit(self)
        self.input_token.setPlaceholderText("Vložte Access token...")
        self.input_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.saved_credentials = load_credentials()
        is_resume = isinstance(recovery_state, dict) and bool(recovery_state.get("draft_id") or recovery_state.get("post_in_flight"))
        
        if is_resume and isinstance(recovery_state, dict):
            info = _extract_recovery_summary(recovery_state, fallback_region=region)
            sec_names = info["sec_names"]
            title, btn_label = "Dokončit přenos do CMS", "Dokončit přenos"
            country_text = f"{info['region_upper']} (ID země: {info['country_id']})"
        else:
            info = None
            sec_names = list(payload.keys()) if isinstance(payload, dict) else []
            title, btn_label = "Odeslat do CMS", "Odeslat"
            country_text = f"{region.upper()} (ID země: {dt.COUNTRY_IDS.get(region, 202)})"
        
        self.setWindowTitle(title)
        self.btn_submit = QPushButton(btn_label)
        self.lbl_country = QLabel(country_text)
        self.lbl_sections = QLabel(f"{len(sec_names)} ({', '.join(sec_names)})" if sec_names else "-")
        self.lbl_sections.setWordWrap(True)
        form_layout.addRow("Země:", self.lbl_country)
        form_layout.addRow("Sekce:", self.lbl_sections)
        
        if info is not None:
            self.lbl_source_id = QLabel(info["source_id"])
            self.lbl_draft_id = QLabel(info["draft_label"])
            form_layout.addRow("Zdrojová homepage ID:", self.lbl_source_id)
            form_layout.addRow("Rozpracovaný draft ID:", self.lbl_draft_id)
            locked_url = info["locked_url"]
            self._locked_url = locked_url
            self.api_url.setText(locked_url)
            self.api_url.setReadOnly(True)

            if self.saved_credentials and not clear_token and normalize_url(self.saved_credentials.get("api_url", "")) == locked_url:
                self.input_token.setText(self.saved_credentials.get("token", ""))
            else:
                self.input_token.setFocus()
        elif isinstance(initial_api_url, str) and initial_api_url.strip():
            prefill_url = normalize_url(initial_api_url)
            self.api_url.setText(prefill_url)
            if (
                not clear_token
                and self.saved_credentials
                and normalize_url(self.saved_credentials.get("api_url", "")) == prefill_url
            ):
                self.input_token.setText(self.saved_credentials.get("token", ""))
            else:
                self.input_token.setFocus()
        elif self.saved_credentials:
            self.api_url.setText(self.saved_credentials.get("api_url", ""))
            
            if not clear_token:
                self.input_token.setText(self.saved_credentials.get("token", ""))
            else:
                self.input_token.setFocus()

        form_layout.addRow("API:", self.api_url)
        self.lbl_server = QLabel(self)
        form_layout.addRow("Server:", self.lbl_server)
        self.api_url.textChanged.connect(self._update_server_label)
        self._update_server_label()
        form_layout.addRow("Access token:", self.input_token)
        self.api_url.textEdited.connect(self.input_token.clear)
        self.btn_submit.clicked.connect(self.validate_and_submit)
        layout.addLayout(form_layout)
        layout.addWidget(self.btn_submit)
        
    def _update_server_label(self) -> None:
        try:
            host = urlparse(self.api_url.text().strip()).hostname
        except ValueError:
            host = None
        host_hash = hashlib.sha256(host.encode("utf-8")).hexdigest() if host else ""
        label, color = SERVER_HOST_HASHES.get(host_hash, ("NEZNÁMÝ SERVER", "#616161"))
        self.lbl_server.setText(label)
        self.lbl_server.setStyleSheet(f"background-color: {color}; color: white; font-weight: bold; padding: 4px;")
        
    def validate_and_submit(self):
        url = self.api_url.text().strip()
        
        if self._locked_url is not None and url.rstrip("/") != self._locked_url:
            QMessageBox.warning(self, "Chyba", "V režimu dokončení přenosu nelze měnit adresu serveru.")
            return
        if not url or not self.input_token.text().strip():
            QMessageBox.warning(self, "Chyba", "Chybí URL nebo Access token.")
            return
        try:        
            parsed_url = urlparse(url)
            if parsed_url.port == 0 or parsed_url.netloc.endswith(":"): raise ValueError()
        except ValueError:
            QMessageBox.warning(self, "Chyba", "Zadaná URL adresa nebo číslo portu má neplatný formát.")
            return
        if parsed_url.scheme not in ["http", "https"] or not parsed_url.hostname:
            QMessageBox.warning(self, "Chyba", "Zadejte platnou URL adresu serveru začínající 'http://' nebo 'https://'.")
            return
        if parsed_url.username or parsed_url.password or parsed_url.query or parsed_url.fragment:
            QMessageBox.warning(self, "Chyba", "Adresa obsahuje nepovolené parametry. Zadejte čistou adresu serveru.")
            return
        if parsed_url.scheme == "http" and parsed_url.hostname not in ["localhost", "127.0.0.1", "::1"]:
            QMessageBox.warning(self, "Chyba", "URL API musí být zabezpečená (https).")
            return
        self.accept()
        
    def get_data(self):
        return normalize_url(self.api_url.text()), self.input_token.text().strip()
    
class HomepageSelectDialog(QDialog):
    def __init__(self, parent = None, region: str = "cz", options: list[dict] | None = None):
        super().__init__(parent)
        self._selected_id: int | None = None
        self.setWindowTitle(f"Výběr zdrojové homepage ({region.upper()})")
        self.setMinimumWidth(540)
        raw_opts = list(options) if isinstance(options, list) else []

        layout = QVBoxLayout(self)
        lbl_intro = QLabel(
            f"V CMS bylo pro zemi {region.upper()} nalezeno více homepages ({len(raw_opts)}).\n"
            f"Vyberte publikovanou homepage, ze které se má vytvořit nový draft:"
        )
        lbl_intro.setWordWrap(True)
        layout.addWidget(lbl_intro)

        self.list_widget = QListWidget(self)
        self.list_widget.setMinimumHeight(180)
        pub_free = [o for o in raw_opts if o.get("selectable") and o.get("draft_id") is None]
        pub_busy = [o for o in raw_opts if o.get("selectable") and o.get("draft_id") is not None]
        unpub = [o for o in raw_opts if not o.get("selectable")]
        pub_free.sort(key=lambda o: (_parse_iso_sort_ts(o.get("date_published_from")), int(o.get("id") or 0)), reverse=True)
        pub_busy.sort(key=lambda o: (_parse_iso_sort_ts(o.get("date_published_from")), int(o.get("id") or 0)), reverse=True)
        sorted_opts = pub_free + pub_busy + unpub # U publikovaných řadíme od nejnověji publikované shora

        first_selectable_row: int | None = None
        for idx, opt in enumerate(sorted_opts):
            hp_id = opt.get("id")
            hp_name = str(opt.get("name") or f"Homepage {hp_id}")
            pub_short = _format_iso_short(opt.get("date_published_from"))
            pub_part = f" ({pub_short})" if pub_short else ""
            drf_id = opt.get("draft_id")

            if opt.get("selectable"):
                draft_part = f"má aktivní draft ID {drf_id}" if drf_id is not None else "volný slot pro draft"
                label = f"{hp_name}  (ID: {hp_id})  —  publikovaná{pub_part}, {draft_part}"
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, hp_id)
                if first_selectable_row is None:
                    first_selectable_row = idx
            else:
                draft_part = f", má draft ID {drf_id}" if drf_id is not None else ""
                state_txt = f"naplánovaná{pub_part}" if (opt.get("pub_state") == "scheduled" and pub_part) else "nepublikovaná"
                label = f"{hp_name}  (ID: {hp_id})  —  {state_txt}{draft_part}  [nelze použít]"
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, None)
                item.setFlags(Qt.ItemFlag.NoItemFlags)

            self.list_widget.addItem(item)

        layout.addWidget(self.list_widget)

        btn_row = QHBoxLayout()
        self.btn_confirm = QPushButton("Použít vybranou homepage", self)
        self.btn_cancel = QPushButton("Zrušit", self)
        self.btn_confirm.setDefault(True)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_confirm)
        btn_row.addWidget(self.btn_cancel)
        layout.addLayout(btn_row)

        self.list_widget.currentItemChanged.connect(self._update_confirm_enabled)
        self.list_widget.itemDoubleClicked.connect(self._on_item_double_clicked)
        self.btn_confirm.clicked.connect(self._confirm_selection)
        self.btn_cancel.clicked.connect(self.reject)

        if first_selectable_row is not None:
            self.list_widget.setCurrentRow(first_selectable_row)
        self._update_confirm_enabled()

    def _update_confirm_enabled(self) -> None:
        cur = self.list_widget.currentItem()
        val = cur.data(Qt.ItemDataRole.UserRole) if cur is not None else None
        self.btn_confirm.setEnabled(type(val) is int and val > 0)

    def _on_item_double_clicked(self, item: QListWidgetItem) -> None:
        val = item.data(Qt.ItemDataRole.UserRole)
        if type(val) is int and val > 0:
            self._selected_id = val
            self.accept()

    def _confirm_selection(self) -> None:
        cur = self.list_widget.currentItem()
        val = cur.data(Qt.ItemDataRole.UserRole) if cur is not None else None
        if type(val) is int and val > 0:
            self._selected_id = val
            self.accept()

    def selected_homepage_id(self) -> int | None:
        return self._selected_id
    
def _fit_message_box_buttons(msg_box: QMessageBox) -> None:
    msg_box.ensurePolished()
    buttons = msg_box.buttons()
    total_w = 0
    for btn in buttons:
        btn.ensurePolished()
        req_w = max(btn.sizeHint().width(), btn.fontMetrics().horizontalAdvance(btn.text()) + 36)
        btn.setMinimumWidth(req_w)
        total_w += req_w
    msg_label = msg_box.findChild(QLabel, "qt_msgbox_label")
    if isinstance(msg_label, QLabel) and total_w > 0:
        msg_label.setMinimumWidth(max(420, total_w + max(0, len(buttons) - 1) * 10 - 48))

def _extract_recovery_summary(state: dict, fallback_region: str = "") -> _RecoverySummary:
    region_code = str(state.get("homepage", fallback_region))
    rec_payload = state.get("payload")
    sec_names = [str(k) for k in rec_payload.keys()] if isinstance(rec_payload, dict) else []
    done_list = state.get("completed_sections")
    raw_draft = state.get("draft_id")
    api_url = str(state.get("api_url", ""))
    prev_note = ""
    prev_rec = state.get("previous_recovery")
    if isinstance(prev_rec, dict):
        p_reg = str(prev_rec.get("homepage", "")).upper()
        p_url = str(prev_rec.get("api_url", ""))
        p_src = str(prev_rec.get("source_id", "-"))
        p_raw_draft = prev_rec.get("draft_id")
        p_draft = str(p_raw_draft) if p_raw_draft else "nepotvrzeno (přerušeno při vytváření)"
        p_payload = prev_rec.get("payload")
        p_secs = [str(k) for k in p_payload.keys()] if isinstance(p_payload, dict) else []
        p_done_list = prev_rec.get("completed_sections")
        p_done = len(p_done_list) if isinstance(p_done_list, list) else 0
        prev_note = ( f"\n\nZálohovaný předchozí přenos:\n" f"Server: {p_url} | Země: {p_reg} | Draft ID: {p_draft} " f"(zdroj ID: {p_src}, sekce {p_done}/{len(p_secs)}: {', '.join(p_secs) if p_secs else '-'})")
    return {"region_upper": region_code.upper(), "country_id": dt.COUNTRY_IDS.get(region_code, 202), "api_url": api_url, "locked_url": normalize_url(api_url), "source_id": str(state.get("source_id", "-")), "draft_label": str(raw_draft) if raw_draft else "nepotvrzeno (přerušeno při vytváření)", "sec_names": sec_names, "secs_str": ", ".join(sec_names) if sec_names else "-", "total_cnt": len(sec_names), "done_cnt": len(done_list) if isinstance(done_list, list) else 0, "prev_note": prev_note}

def _format_discard_confirmation_text(state: dict, info: _RecoverySummary) -> str:
    prev_rec = state.get("previous_recovery")
    if isinstance(prev_rec, dict):
        p_info = _extract_recovery_summary(prev_rec)
        return ( f"Opravdu chcete trvale smazat oba lokální záznamy o přerušených přenosech?\n\n" f"1) Neověřený pokus: Země {info['region_upper']} | Server: {info['api_url']} | " f"Zdrojová homepage ID: {info['source_id']} | Draft ID: {info['draft_label']}\n" f"2) Zálohovaný přenos: Země {p_info['region_upper']} | Server: {p_info['api_url']} | " f"Zdrojová homepage ID: {p_info['source_id']} | Draft ID: {p_info['draft_label']}\n\n" f"V CMS mohly zůstat rozpracované drafty (automaticky se nemažou).")
    return ( f"Opravdu chcete trvale smazat lokální záznam o přerušeném přenosu?\n\n" f"Země: {info['region_upper']} | Server: {info['api_url']} | " f"Zdrojová homepage ID: {info['source_id']} | Draft ID: {info['draft_label']}\n\n" f"V CMS mohl zůstat rozpracovaný draft.")

def _format_iso_short(raw_ts: str | None) -> str:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return ""
    try:
        dt_val = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
        return dt_val.strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return ""

def _parse_iso_sort_ts(raw_ts: str | None) -> float:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return float("-inf")
    try:
        dt_val = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
        if dt_val.tzinfo is None:
            dt_val = dt_val.replace(tzinfo=timezone.utc)
        return dt_val.timestamp()
    except ValueError:
        return float("-inf")