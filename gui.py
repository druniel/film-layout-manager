from PySide6.QtWidgets import QMainWindow, QMessageBox, QFileDialog, QHeaderView, QApplication, QCheckBox, QDialog, QVBoxLayout, QHBoxLayout, QFormLayout, QPushButton, QLineEdit, QProgressDialog, QLabel, QListWidget, QListWidgetItem
from PySide6.QtCore import Qt, QSize, QItemSelectionModel, QThread, QTimer, QEvent, QItemSelection, QPoint, QObject
from PySide6.QtGui import QShortcut, QKeySequence, QIcon
import os
import copy
import json
import subprocess
from typing import TypedDict
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import urlparse
import data_types as dt
from ui_main import Ui_MainWindow
from utils import get_resource_path
from security import save_credentials, load_credentials, APP_DIR
from workers import LoaderWorker, BuilderWorker
from models import FilmTableModel, strip_accents
from config import CURRENT_APP_VERSION, GITHUB_OWNER, GITHUB_REPO
from updater import UpdateCheckerWorker, UpdateDownloadWorker, InstallerVerifyWorker, verify_installer_signature
from recovery_store import clean_persisted_state, save_recovery_file_atomic, is_valid_recovery_data, is_same_recovery_owner, extract_recovery_owner, has_nested_recovery_backup
from config import EXPECTED_PUBLISHER, EXPECTED_SIGNER_THUMBPRINT

def _find_regional_replacement(raw_title: str, new_region: str, films_by_title: dict[str, dt.Film]) -> dt.Film | None:
    base_title = " ".join(raw_title.lower().split())
    for suffix in (" cz", "-cz", " (cz)", " sk", "-sk", " (sk)"):
        if base_title.endswith(suffix):
            base_title = base_title[:-len(suffix)].strip()
            if base_title.endswith("-"):
                base_title = base_title[:-1].strip()
            break
    candidates = (f"{base_title} {new_region}", f"{base_title} ({new_region})", f"{base_title}-{new_region}", f"{base_title} - {new_region}", base_title)
    return next((films_by_title[c] for c in candidates if c in films_by_title), None)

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

def _load_icon(name: str) -> QIcon:
    icon = QIcon(get_resource_path(f"img/icons/{name}.svg"))
    icon.addFile(get_resource_path(f"img/icons/{name}_disabled.svg"), QSize(), QIcon.Mode.Disabled)
    return icon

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
    return {"region_upper": region_code.upper(), "country_id": 60 if region_code == "cz" else 202, "api_url": api_url, "locked_url": api_url.strip().rstrip("/"), "source_id": str(state.get("source_id", "-")), "draft_label": str(raw_draft) if raw_draft else "nepotvrzeno (přerušeno při vytváření)", "sec_names": sec_names, "secs_str": ", ".join(sec_names) if sec_names else "-", "total_cnt": len(sec_names), "done_cnt": len(done_list) if isinstance(done_list, list) else 0, "prev_note": prev_note}

def _format_discard_confirmation_text(state: dict, info: _RecoverySummary) -> str:
    prev_rec = state.get("previous_recovery")
    if isinstance(prev_rec, dict):
        p_info = _extract_recovery_summary(prev_rec)
        return ( f"Opravdu chcete trvale smazat oba lokální záznamy o přerušených přenosech?\n\n" f"1) Neověřený pokus: Země {info['region_upper']} | Server: {info['api_url']} | " f"Zdrojová homepage ID: {info['source_id']} | Draft ID: {info['draft_label']}\n" f"2) Zálohovaný přenos: Země {p_info['region_upper']} | Server: {p_info['api_url']} | " f"Zdrojová homepage ID: {p_info['source_id']} | Draft ID: {p_info['draft_label']}\n\n" f"V CMS mohly zůstat rozpracované drafty (automaticky se nemažou).")
    return ( f"Opravdu chcete trvale smazat lokální záznam o přerušeném přenosu?\n\n" f"Země: {info['region_upper']} | Server: {info['api_url']} | " f"Zdrojová homepage ID: {info['source_id']} | Draft ID: {info['draft_label']}\n\n" f"V CMS mohl zůstat rozpracovaný draft.")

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
            country_text = f"{region.upper()} (ID země: {60 if region == 'cz' else 202})"
        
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

            if self.saved_credentials and not clear_token and self.saved_credentials.get("api_url", "").strip().rstrip("/") == locked_url:
                self.input_token.setText(self.saved_credentials.get("token", ""))
            else:
                self.input_token.setFocus()
        elif isinstance(initial_api_url, str) and initial_api_url.strip():
            prefill_url = initial_api_url.strip().rstrip("/")
            self.api_url.setText(prefill_url)
            if (
                not clear_token
                and self.saved_credentials
                and self.saved_credentials.get("api_url", "").strip().rstrip("/") == prefill_url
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
        form_layout.addRow("Access token:", self.input_token)
        self.api_url.textEdited.connect(self.input_token.clear)
        self.btn_submit.clicked.connect(self.validate_and_submit)
        layout.addLayout(form_layout)
        layout.addWidget(self.btn_submit)
        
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
        return self.api_url.text().strip().rstrip("/"), self.input_token.text().strip()
    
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
        
class MainWindow(QMainWindow):
    STYLE_COLLAPSED = """
        QPushButton {background-color: transparent; border: none; color: white; text-align: center; padding: 8px;} 
        QPushButton:hover {background-color: rgba(255, 255, 255, 0.1); border-radius: 0px;}
        QPushButton:disabled {color: gray;}
    """
    STYLE_EXPANDED = """
        QPushButton {background-color: transparent; border: none; color: white; text-align: left; font-weight: bold; font-size: 14px; padding: 8px;} 
        QPushButton:hover {background-color: rgba(255, 255, 255, 0.1); border-radius: 0px;}
        QPushButton:disabled {color: gray;}
    """
    STYLE_LANG_BTN_ACTIVE = """
        QPushButton {background-color: rgba(255, 255, 255, 0.2); color: white; font-weight: bold; border-radius: 0px; padding: 7px 0px; text-align: center;}
        QPushButton:disabled {background-color: rgba(255, 255, 255, 0.05); color: rgba(255, 255, 255, 0.3);}
    """
    STYLE_LANG_BTN_INACTIVE = """
        QPushButton {background-color: transparent; color: white; font-weight: normal; border: none; padding: 7px 0px; text-align: center;}
        QPushButton:hover {background-color: rgba(255, 255, 255, 0.1);}
        QPushButton:disabled {color: rgba(255, 255, 255, 0.3);}
    """
    STYLE_LANG_COLLAPSED = """
        QPushButton {text-align: center; padding: 7px 0px; background-color: transparent; color: white; border: none; font-weight: bold;}
        QPushButton:hover {background-color: rgba(255, 255, 255, 0.1); border-radius: 0px;}
    """  
    STYLE_SEARCH_FIELD_STATIC = """
        QLineEdit {background-color: rgba(255, 255, 255, 0.1); color: white; border: 1px solid rgba(255, 255, 255, 0.2); border-radius: 4px; padding: 5px; margin: 10px 5px;}
    """     
    STYLE_SEARCH_FIELD_FLOATING = """
        QLineEdit {background-color: rgba(25, 25, 25, 0.90); color: white; border: 1px solid rgba(255, 255, 255, 0.3); border-radius: 4px; padding: 5px;}
    """
    
    def __init__(self):
        super().__init__()
        self.films: list[dt.Film] = []
        self.category_rules: list[dt.CategoryRule] = []
        self.column_checkboxes = []
        self.current_layout: dt.LayoutResult | None = None
        self.region_layouts: dict[str, dt.LayoutResult | None] = {"cz": None, "sk": None}
        self.worker: QThread | None = None
        self.is_busy = False
        self.is_menu_expanded = False
        self.table_model = None
        self.current_api_url = None
        self.current_token = None
        self.current_region = "cz"
        self.recovery_state = None
        self.update_worker: UpdateCheckerWorker | None = None
        self.download_worker = None
        self.verify_worker: InstallerVerifyWorker | None = None
        self.progress_dialog = None
        self._pending_update_prompt: tuple[str, str, str] | None = None
        self._pending_install_path: str | None = None
        self._token_expired_pending = False
        self._expired_upload_context = None
        self._expired_replace_recovery = False
        self._expired_api_url: str | None = None
        self._pending_resume_prompt: tuple[str, dict] | None = None
        self._active_upload_owner: dict | None = None
        self._quarantined_recovery_info: tuple[Path, dict | None, str, str | None] | None = None
        self.recovery_file = APP_DIR / "recovery_state.json" 
        
        if self.recovery_file.exists():
            parsed_recovery = None
            try:
                with open(self.recovery_file, "r", encoding="utf-8") as f:
                    parsed_recovery = json.load(f)
                if is_valid_recovery_data(parsed_recovery):
                    self.recovery_state = parsed_recovery
                else:
                    self._quarantine_invalid_recovery_file( parsed_recovery, reason="neplatná nebo neúplná struktura záznamu (např. starší formát)")
            except Exception as e:
                self._quarantine_invalid_recovery_file(parsed_recovery, reason=f"soubor nelze přečíst nebo parsovat ({e})")
        
        self.ui = Ui_MainWindow()
        self.ui.setupUi(self) # načte design z ui_main.py
        self.setWindowTitle("Filmana - generátor rozvržení filmů")
        self._cb_container = getattr(self.ui, "checkbox_container", None) or self.ui.checkbox_layout.parentWidget()
        header = self.ui.tableView.horizontalHeader()
        header.sectionResized.connect(self._sync_checkbox_positions)
        header.geometriesChanged.connect(self._sync_checkbox_positions)
        self.ui.tableView.horizontalScrollBar().valueChanged.connect(self._sync_checkbox_positions)
        self.ui.tableView.horizontalScrollBar().rangeChanged.connect(self._sync_checkbox_positions)
        
        raw_targets = (self._cb_container, self.ui.tableView.viewport(), header, header.viewport())
        self._checkbox_sync_targets = tuple(w for w in raw_targets if w is not None)
        for watched_w in self._checkbox_sync_targets:
            watched_w.installEventFilter(self)
                
        self.ui.tableView.verticalHeader().setVisible(False)
        self._icon_bars = _load_icon("bars")
        self._icon_chevron_left = _load_icon("chevron-left")
        self.ui.btn_menu.setIcon(self._icon_bars)
        self.ui.btn_load.setIcon(_load_icon('folder-open'))
        self.ui.btn_create.setIcon(_load_icon('star'))
        self.ui.btn_rebuffer.setIcon(_load_icon('puzzle-piece'))
        self.ui.btn_reset.setIcon(_load_icon('sync-alt'))
        self.ui.btn_send.setIcon(_load_icon('cloud-upload-alt'))
        self.ui.btn_search.setIcon(_load_icon('search'))
        self.ui.btn_exit.setIcon(_load_icon('times'))
        self.ui.search_field.setStyleSheet(self.STYLE_SEARCH_FIELD_STATIC)
        self.ui.tableView.setStyleSheet("QHeaderView::section {font-weight: bold; font-size: 14px;}")
        self.ui.tableView.setWordWrap(True)
        self.ui.btn_cz.clicked.connect(lambda: self.switch_region("cz"))
        self.ui.btn_sk.clicked.connect(lambda: self.switch_region("sk"))
        self.ui.btn_lang_collapsed.clicked.connect(lambda: self.switch_region("sk" if self.current_region == "cz" else "cz"))
        self.ui.btn_lang_collapsed.setStyleSheet(self.STYLE_LANG_COLLAPSED)
        self.ui.btn_menu.clicked.connect(self.toggle_menu)
        self.ui.btn_load.clicked.connect(self.load_database)
        self.ui.btn_create.clicked.connect(self.create_unique_films)
        self.ui.btn_rebuffer.clicked.connect(self.fill_from_rebuffer)
        self.ui.btn_reset.clicked.connect(self.reset_table)
        self.ui.btn_send.clicked.connect(self.send_to_cms)
        self.ui.btn_search.clicked.connect(self.show_floating_search)
        self.ui.search_field.textChanged.connect(self.search_film)
        self._original_mouse_press = self.ui.search_field.mousePressEvent
        self.ui.search_field.mousePressEvent = self._on_search_click
        self.shortcut_search = QShortcut(QKeySequence("Ctrl+F"), self)
        self.shortcut_search.activated.connect(self.focus_search)
        self.shortcut_menu = QShortcut(QKeySequence("Ctrl+M"), self)
        self.shortcut_menu.activated.connect(self.toggle_menu)
        self.shortcut_esc = QShortcut(QKeySequence("Esc"), self)
        self.shortcut_esc.activated.connect(self.hide_floating_search)
        self.ui.search_field.editingFinished.connect(self.hide_floating_search)
        self.ui.btn_exit.clicked.connect(self.close)
        self._apply_menu_state()
        self.set_ui_busy(False) # povypíná tlačítka, protože zatím nemáme data
        QTimer.singleShot(100, self._check_startup_recovery) # počká s případným zobrazením dotazu na dokončení přerušeného přenosu až se appka načte
        QTimer.singleShot(500, self._start_update_check)
        
    def switch_region(self, new_region):
        if self.is_busy or self.current_region == new_region:
            return
        self.ui.search_field.clear()
        old_region = self.current_region
        self.current_region = new_region
        self._update_lang_buttons_style()
        self.ui.btn_lang_collapsed.setText(new_region.upper())
        self.statusBar().showMessage(f"Přepnuto na homepage: {new_region.upper()}", 5000)
        
        if self.current_layout: # Uloží současnou tabulku do paměti pod starým regionem
            self.region_layouts[old_region] = self.current_layout
        
        saved_new = self.region_layouts.get(new_region)
        saved_old = self.region_layouts.get(old_region)
            
        if saved_new is not None: # pokud už existuje tabulka regionu kam se přepíná, tak si jen natáhne to už vygenerovaný rozvržení
            self.current_layout = saved_new
            status_msg = f"Obnoveno předchozí rozvržení pro {new_region.upper()}."
        elif self.films and self.category_rules and saved_old is not None: # pokud tabulka neexistuje, tak se snaží najít ty samé filmy v tom druhém jazyku, což je potřeba, pokud ten samý film musí být z nějakého důvodu zveřejněný zvlášť pro cz a sk
            valid_films = [f for f in self.films if new_region in f.region]
            self.current_layout = self._smart_swap_layout(saved_old, valid_films, new_region)
            self.region_layouts[new_region] = self.current_layout
            status_msg = f"Tabulka byla úspěšně upravena pro {new_region.upper()}."
        else: # není co zobrazit
            return  
               
        if self.table_model and self.current_layout:
            self.table_model.update_data(self.current_layout.result_table)
        self.statusBar().showMessage(status_msg, 5000)
            
    def toggle_menu(self):
        self.is_menu_expanded = not self.is_menu_expanded
        self._apply_menu_state()
        
    def _run_background_worker(self, worker: LoaderWorker | BuilderWorker, status_msg: str, on_finished) -> None:
        self.statusBar().showMessage(status_msg)
        self.set_ui_busy(True)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        self.worker = worker
        worker.finished_signal.connect(on_finished)
        worker.error_signal.connect(self._on_worker_error)
        worker.finished.connect(self._cleanup_worker)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def load_database(self):
        if self.is_busy: return
        file_name, _ = QFileDialog.getOpenFileName(self, "Vyberte soubor", "", "Excel soubory (*.xlsx)")
        if not file_name: return
        self._run_background_worker(LoaderWorker(file_name), "Načítám a validuji databázi, prosím čekejte...", self._on_load_finished)
                
    def create_unique_films(self):
        if self.is_busy: return
        if not self.films or not self.category_rules:
            QMessageBox.information(self, "Upozornění", "Nejdříve načtěte data z Excelu.")
            return
        for cb in self.column_checkboxes:
            cb.setChecked(False)
        valid_films = [f for f in self.films if self.current_region in f.region] # Filtruje filmy povolené pro aktuální region
        self._run_background_worker(BuilderWorker(phase = 1, films = valid_films, category_rules = self.category_rules), "Algoritmus hledá optimální unikátní rozvržení...", self._on_phase1_finished)
        
    def fill_from_rebuffer(self):
        if self.is_busy: return
        if not self.current_layout:
            QMessageBox.information(self, "Upozornění", "Doplňování lze spustit až po vytvoření unikátního rozvrhu.")
            return
        valid_films = [f for f in self.films if self.current_region in f.region]
        self._run_background_worker(BuilderWorker(phase = 2, films = valid_films, category_rules = self.category_rules, layout_backup = self.current_layout.clone()), "Doplňuji prázdná místa z rebufferu...", self._on_phase2_finished)
        
    def reset_table(self): # vymaže data v tabulce i v paměti
        if self.is_busy: return
        self.ui.search_field.clear()
        self.current_layout = None
        self.region_layouts = {"cz": None, "sk": None}
        
        for cb in self.column_checkboxes:
            cb.setChecked(False)
        
        if self.table_model and self.category_rules:
            empty_table = [["" for _ in range(len(self.category_rules))] for _ in range(dt.MAX_ROWS)]
            self.table_model.update_data(empty_table)
            self.set_ui_busy(False)
            self.statusBar().showMessage("Tabulka resetována.", 5000)
        
    def send_to_cms(self):
        if self.is_busy: return
        replace_previous_recovery = False

        if self._has_active_recovery() and isinstance(self.recovery_state, dict):
            info = _extract_recovery_summary(self.recovery_state)
            msg_box = QMessageBox(self)
            msg_box.setWindowTitle("Rozpracovaný přenos")
            msg_box.setIcon(QMessageBox.Icon.Question)
            has_prev_backup = has_nested_recovery_backup(self.recovery_state)
            prompt_tail = ( "Další nový přenos nelze zahájit, dokud není vyřešen tento neověřený pokus se zálohou. " "Chcete zkontrolovat/dokončit přenos, vrátit původní přenos, nebo oba záznamy trvale zahodit?" if has_prev_backup else "Chcete dokončit tento přenos, nebo zahájit nový přenos?" )
            msg_box.setText(f"Existuje nedokončený přenos:\n\n" f"Server: {info['api_url']}\n" f"Země: {info['region_upper']}\n" f"Sekce ({info['total_cnt']}): {info['secs_str']}\n" f"Zdrojová homepage ID: {info['source_id']}\n" f"Draft ID: {info['draft_label']}\n" f"Hotových sekcí: {info['done_cnt']} / {info['total_cnt']}{info['prev_note']}\n\n" f"{prompt_tail}")
            btn_resume = msg_box.addButton("Dokončit přenos", QMessageBox.ButtonRole.AcceptRole)
            btn_new = msg_box.addButton("Nový přenos", QMessageBox.ButtonRole.ActionRole) if not has_prev_backup else None
            btn_restore_prev = msg_box.addButton("Vrátit původní přenos", QMessageBox.ButtonRole.ResetRole) if has_prev_backup else None
            btn_discard = msg_box.addButton("Trvale zahodit", QMessageBox.ButtonRole.DestructiveRole)
            msg_box.addButton("Zrušit", QMessageBox.ButtonRole.RejectRole)
            msg_box.setDefaultButton(btn_resume)
            _fit_message_box_buttons(msg_box)
            try:
                msg_box.exec()
                clicked = msg_box.clickedButton()
                if clicked == btn_resume:
                    choice = "resume"
                elif btn_new is not None and clicked == btn_new:
                    choice = "new"
                elif btn_restore_prev is not None and clicked == btn_restore_prev:
                    choice = "restore_prev"
                elif clicked == btn_discard:
                    choice = "discard"
                else:
                    choice = "cancel"
            finally:
                msg_box.deleteLater()

            if choice == "restore_prev":
                self._confirm_and_restore_previous_recovery(info)
                return
            if choice == "resume":
                self._start_cms_upload(self.recovery_state["homepage"], self.recovery_state["payload"], resume=True)
                return
            elif choice == "discard":
                confirm = QMessageBox.question( self, "Potvrdit zahození obnovy", _format_discard_confirmation_text(self.recovery_state, info), QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
                if confirm == QMessageBox.StandardButton.Yes:
                    if self._clear_recovery_state(expected_owner=self.recovery_state, manual_discard=True):
                        self.statusBar().showMessage("Záznam o přerušeném přenosu byl odstraněn.", 5000)
                    self.set_ui_busy(False)
                return
            elif choice == "new":
                selected_ready = bool(self.current_layout and any(cb.isChecked() for cb in self.column_checkboxes))
                if not selected_ready:
                    QMessageBox.warning( self, "Chyba", "Pro zahájení nového přenosu nejprve vygenerujte rozvržení a vyberte alespoň jednu kategorii.\n\n" "Původní záznam o rozpracovaném přenosu zůstal zachován.")
                    return
                confirm_replace = QMessageBox.question( self, "Nahradit rozpracovaný přenos", f"Existuje rozpracovaný přenos (Server: {info['api_url']}, Země: {info['region_upper']}, Draft ID: {info['draft_label']}).\n\n" f"Pokud bude možné nový přenos v CMS zahájit, původní lokální záznam obnovy bude při založení nového draftu nahrazen " f"(existující draft v CMS se nikdy automaticky nemaže).\n\n" f"Chcete pokračovat?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
                if confirm_replace != QMessageBox.StandardButton.Yes:
                    return
                replace_previous_recovery = True
            else:
                return

        if not self.current_layout:
            QMessageBox.warning(self, "Chyba", "Nejprve musíte vygenerovat rozvržení.")
            return

        selected_indices = [i for i, checkbox in enumerate(self.column_checkboxes) if checkbox.isChecked()]
        if not selected_indices:
            QMessageBox.warning(self, "Chyba", "Nejprve vyberte alespoň jednu kategorii pro odeslání.")
            return

        payload = {self.category_rules[col_index].name: [row[col_index] for row in self.current_layout.id_table if row[col_index] is not None] for col_index in selected_indices}
        empty_categories = [cat_name for cat_name, film_ids in payload.items() if not film_ids]
        
        if empty_categories:
            empty_cats_str = ", ".join(empty_categories)
            question = QMessageBox.question(self,"Prázdné kategorie", f"Následující vybrané kategorie jsou v tabulce prázdné a v CMS se vymaže jejich obsah:\n\n{empty_cats_str}\n\nChcete přesto pokračovat?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if question != QMessageBox.StandardButton.Yes:
                return

        self._start_cms_upload(self.current_region, payload, replace_previous_recovery=replace_previous_recovery)
            
    def search_film(self): 
        if not self.table_model: return
        text = self.ui.search_field.text().strip()
        
        if not text:
            self.ui.tableView.clearSelection()
            self.statusBar().clearMessage()
            return
        
        if not self.current_layout: return    
        sel_model = self.ui.tableView.selectionModel()
        if not sel_model: return
        search_query = strip_accents(text.lower())
        selection = QItemSelection()
        first_match = None
            
        for r, row in enumerate(self.table_model.search_matrix): # hledá shodu buňku po buňce
            for c, clean_cell in enumerate(row):
                if clean_cell and search_query in clean_cell:
                    index = self.table_model.index(r, c)
                    selection.select(index, index)
                    if first_match is None:
                        first_match = index

        sel_model.select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)
            
        if first_match is not None:
            self.ui.tableView.scrollTo(first_match)
            self.statusBar().showMessage(f"Hledání pro '{text}' dokončeno.", 5000)
        else:
            self.statusBar().showMessage(f"Film '{text}' nebyl nalezen.", 5000)
            
    def _ensure_search_ready(self) -> bool:
        if not self.table_model or not self.current_layout or not self.current_layout.used_films:
            QMessageBox.information(self, "Hledání", "Není možné hledat, protože tabulka není načtena, nebo vyplněna.")
            return False
        return True

    def focus_search(self): # akce při stisku ctrl + f
        if not self._ensure_search_ready() or not self.ui.search_field.isEnabled():
            return
        if self.is_menu_expanded:
            self.ui.search_field.setFocus()
        else:
            self.show_floating_search()
            
    def show_floating_search(self): # zobrazení vyhledávacího políčka v případě, že je manu sbalené
        if not self._ensure_search_ready():
            return
        if self.ui.search_field.isVisible() and self.ui.search_field.parent() == self.ui.centralwidget:
            self.ui.search_field.setFocus()
            return
        
        self.ui.search_field.setParent(self.ui.centralwidget)
        self.ui.search_field.setGeometry(50, self.ui.btn_search.y(), 200, 25)
        self.ui.search_field.setFixedHeight(25)
        self.ui.search_field.setStyleSheet(self.STYLE_SEARCH_FIELD_FLOATING)
        self.ui.search_field.show()
        self.ui.search_field.raise_()
        self.ui.search_field.setFocus()
        app = QApplication.instance()
        if app:
            app.installEventFilter(self) # zapne zachytávání událostí pomocí eventfilter metody
    
    def hide_floating_search(self): # když je manu sbalené a je vidět vyhledávací pole, toto ho po stisku esc nebo odkliknutí pryč schová
        app = QApplication.instance()
        if app:
            app.removeEventFilter(self) # když plovoucí vyhledávací pole zmizí, vypne se i zachytávání událostí pomocí metody eventfilter
        if not self.is_menu_expanded:
            self.ui.search_field.hide()
            self.ui.search_field.clearFocus() # odebere kurzor z už skrytého vyhledávacího pole
                
    def set_ui_busy(self, busy: bool): # chrání aplikaci proti zběsilému klikání uživatele - tlačítka se vypnou
        self.is_busy = busy
        has_db = not busy and bool(self.films and self.category_rules)
        has_layout = not busy and bool(self.current_layout)
        widget_states = ((self.ui.btn_load, not busy), (self.ui.btn_exit, not busy), (self.ui.search_field, not busy), (self.ui.btn_search, not busy), (self.ui.btn_create, has_db), (self.ui.btn_cz, has_db), (self.ui.btn_sk, has_db), (self.ui.btn_lang_collapsed, has_db), (self.ui.btn_rebuffer, has_layout), (self.ui.btn_reset, has_layout), (self.ui.btn_send, not busy and bool(self.current_layout or self._has_active_recovery())))
        for widget, enabled in widget_states:
            widget.setEnabled(enabled)
        for cb in self.column_checkboxes:
            cb.setEnabled(not busy)
                
    def closeEvent(self, event): # Pokud aplikace zrovna pracuje na pozadí, nezavře se
        if getattr(self, "is_busy", False):
            QMessageBox.warning(self, "Probíhá výpočet", "Aplikaci nelze zavřít, dokud probíhá načítání nebo výpočet.\nProsím, vyčkejte na dokončení.")
            event.ignore()
        else:
            if self.update_worker and self.update_worker.isRunning(): # počká na doběhnutí kontroly aktualizace pokud se stane že is busy je false
                try:
                    self.update_worker.update_available.disconnect()
                except (RuntimeError, TypeError):
                    pass
                self.update_worker.wait()
            if self.download_worker and self.download_worker.isRunning(): # bezpečně zruší případné stahování aktualizace
                self.download_worker.cancel()
                for signal in (self.download_worker.progress_signal, self.download_worker.finished_signal, self.download_worker.error_signal):
                    try:
                        signal.disconnect()
                    except (RuntimeError, TypeError):
                        pass
                self._cleanup_update_process()
                self.download_worker.wait()
            if self.verify_worker and self.verify_worker.isRunning():
                try:
                    self.verify_worker.verified_signal.disconnect()
                    self.verify_worker.error_signal.disconnect()
                except (RuntimeError, TypeError):
                    pass
                self.verify_worker.wait()
                
            app = QApplication.instance()
            if app:
                app.removeEventFilter(self)
            super().closeEvent(event)
            
    def download_and_install_update(self, download_url): # stahování a instalace aktualizace
        if self.is_busy: return
        self.progress_dialog = QProgressDialog("Stahuji aktualizaci...", "Zrušit", 0, 100, self)
        self.progress_dialog.setWindowTitle("Aktualizace")
        self.progress_dialog.setWindowModality(Qt.WindowModality.WindowModal) # Zablokuje klikání do hlavní aplikace
        self.progress_dialog.setValue(0)
        self.progress_dialog.canceled.connect(self._on_download_canceled)
        self.download_worker = UpdateDownloadWorker(download_url)
        self.download_worker.progress_signal.connect(self.progress_dialog.setValue)
        self.download_worker.finished_signal.connect(self._on_download_finished)
        self.download_worker.finished.connect(self._cleanup_download_worker)
        self.download_worker.finished.connect(self.download_worker.deleteLater)
        self.download_worker.error_signal.connect(self._on_download_error)
        self.download_worker.start()
        
    def eventFilter(self, watched: QObject, event): # každá událost je zachycena a pokud je kliknuto myší mimo vyhledávací pole, tak se pole schová
        if watched in self._checkbox_sync_targets and event.type() in (QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.Show):
            self._sync_checkbox_positions()
        if (event.type() == QEvent.Type.MouseButtonPress and not self.is_menu_expanded and self.ui.search_field.isVisible() and self.ui.search_field.parent() is self.ui.centralwidget and hasattr(event, "globalPosition")):
            global_pos = event.globalPosition().toPoint() # souřadnice kliknutí
            in_search = self.ui.search_field.rect().contains(self.ui.search_field.mapFromGlobal(global_pos)) # počítá, zda kliknutí bylo uvnitř vyhledávacího pole
            in_btn = self.ui.btn_search.rect().contains(self.ui.btn_search.mapFromGlobal(global_pos)) # počítá, zda kliknutí bylo uvnitř tlačítka pro vyhledávání
            popup = QApplication.activePopupWidget()
            in_popup = bool(popup and popup.rect().contains(popup.mapFromGlobal(global_pos))) # počítá, zda kliknutí bylo uvnitř nějakého popup okna (např. kontextového menu)
            if not (in_search or in_btn or in_popup):
                self.hide_floating_search()
        return super().eventFilter(watched, event) # vrací true nebo false, true = zpracování a nic dalšího, false = zpracování a předání dál do aplikace (např kliknu na přepínač jazyka, takže se zavře plovoucí okno a zároveň se přepne jazyk)
            
    def _on_phase2_finished(self, layout_result): # po úspěšném vyplnění rebufferem, updatuje data a předá je do tabulky
        self.statusBar().clearMessage()
        self.ui.search_field.clear()
        self.current_layout = layout_result
        if self.current_layout is None: return
        self.region_layouts[self.current_region] = self.current_layout
        if self.table_model:
            self.table_model.update_data(self.current_layout.result_table)
        self.statusBar().showMessage(self.current_layout.message, 5000)
                
    def _format_transfer_state_note(self, state: dict, persisted_ok: bool | None = None) -> tuple[str, bool]:
        draft_id = state.get("draft_id")
        done_count = len(state.get("completed_sections", []))
        total_count = len(state.get("payload", {}))
        reg_label = str(state.get("homepage") or self.current_region).upper()

        if (draft_id or state.get("post_in_flight")) and state.get("conflict_detected"):
            if persisted_ok is False:
                return (f"Stav: Stav se změnil v CMS (zjištěn konflikt), lokální uložení selhalo.\n" f"Draft ID: {draft_id} | Potvrzených sekcí před zastavením: {done_count} z {total_count}.\n" f"Další zápis byl zastaven, aby nedošlo k přepsání úprav jiného editora, ale poslední stav se nepodařilo uložit na disk. Zkontrolujte draft přímo v CMS.", True)
            return (f"Stav: Stav se změnil v CMS (zjištěn konflikt).\n" f"Draft ID: {draft_id} | Potvrzených sekcí před zastavením: {done_count} z {total_count}.\n" f"Další zápis byl zastaven, aby nedošlo k přepsání úprav jiného editora. Zkontrolujte draft přímo v CMS.", True)
        if draft_id and state.get("in_flight_section"):
            if persisted_ok is False:
                return (f"Stav: Částečně dokončeno – výsledek posledního zápisu se nepodařilo ověřit a lokální uložení selhalo.\n" f"Draft ID: {draft_id} | Potvrzených sekcí: {done_count} z {total_count} " f"(u sekce ID {state['in_flight_section']} vypadlo spojení před potvrzením odpovědi).\n" f"Poslední změnu stavu se nepodařilo uložit na disk. Po odstranění problému s diskem zvolte 'Dokončit přenos' – aplikace nejprve provede kontrolní čtení v CMS.", True)
            return (f"Stav: Částečně dokončeno – výsledek posledního zápisu se nepodařilo ověřit.\n" f"Draft ID: {draft_id} | Potvrzených sekcí: {done_count} z {total_count} " f"(u sekce ID {state['in_flight_section']} vypadlo spojení před potvrzením odpovědi).\n" f"Při volbě 'Dokončit přenos' aplikace nejprve provede kontrolní čtení v CMS.", True)
        if draft_id:
            if done_count == 0 and persisted_ok is False:
                return (f"Stav: Draft vytvořen v CMS, lokální uložení selhalo.\n" f"V CMS vznikl {reg_label} draft {draft_id} (Draft ID: {draft_id}). Žádná sekce zatím nebyla upravena (0 z {total_count}).\n" f"ID se nepodařilo uložit na disk – na disku zůstal poslední platný záznam. Před dalším pokusem zkontrolujte stav přímo v CMS.", True)
            if done_count == 0:
                return (f"Stav: Částečně dokončeno.\n" f"V CMS vznikl {reg_label} draft {draft_id} (Draft ID: {draft_id}) | Žádná sekce zatím nebyla upravena (0 z {total_count}).\n" f"Rozpracovaný stav je uložen. Po vyřešení příčiny chyby můžete pokračovat volbou 'Dokončit přenos'.", True)
            if persisted_ok is False:
                return (f"Stav: Zápis v CMS potvrzen, lokální uložení poslední změny selhalo.\n" f"Draft ID: {draft_id} | CMS potvrdilo {done_count} z {total_count} sekcí, ale poslední změnu stavu se nepodařilo uložit na disk (na disku zůstal předchozí platný záznam).\n" f"Po odstranění problému s diskem zvolte 'Dokončit přenos' – aplikace nejprve ověří skutečný obsah v CMS.", True)
            return (f"Stav: Částečně dokončeno.\n" f"Draft ID: {draft_id} | Potvrzených sekcí: {done_count} z {total_count}.\n" f"Rozpracovaný stav je uložen. Po vyřešení příčiny chyby můžete pokračovat volbou 'Dokončit přenos'.", True)
        if state.get("restore_failed"):
            if state.get("uncertain_draft_id") is not None:
                return (f"Stav: Výsledek se nepodařilo ověřit – automatické vrácení původní obnovy na disk se nezdařilo.\n" f"V CMS je draft {state['uncertain_draft_id']} (ID {state['uncertain_draft_id']}), u kterého nelze potvrdit, zda vznikl při tomto přenosu. Nebyl proveden žádný zápis do sekcí.\n" f"Předchozí rozpracovaný přenos se nepodařilo obnovit na disku (v okně i na disku zůstal poslední uložený záznam se zálohou) – nejprve zkontrolujte draft přímo v CMS.", False)
            if state.get("post_uncertain"):
                return ("Stav: Výsledek se nepodařilo ověřit – automatické vrácení původní obnovy na disk se nezdařilo.\n" "Kvůli výpadku spojení nebylo možné potvrdit, zda byl draft v CMS vytvořen. Nebyl proveden žádný zápis do sekcí.\n" "Předchozí rozpracovaný přenos se nepodařilo obnovit na disku (v okně i na disku zůstal poslední uložený záznam se zálohou) – nejprve zkontrolujte stav přímo v CMS.", False)
            if state.get("draft_invalidated"):
                return ("Stav: Stav v CMS neodpovídá očekávání – automatické vrácení původní obnovy na disk se nezdařilo.\n" "Server vrátil neplatný nebo změněný stav draftu; nebyl proveden žádný zápis do sekcí.\n" "Předchozí rozpracovaný přenos se nepodařilo obnovit na disku – nejprve zkontrolujte stav přímo v CMS.", False)
            return ("Stav: Neodesláno – automatické vrácení původní obnovy na disk se nezdařilo.\n" "Nový draft nebyl v CMS vytvořen, ale návrat předchozího záznamu obnovy selhal při zápisu na disk.\n" "Na disku i v okně zůstal poslední uložený záznam se zálohou – po vyřešení problému s diskem zvolte 'Vrátit původní přenos'.", False)
        if state.get("preserve_recovery") and state.get("post_uncertain"):
            return ("Stav: Výsledek se nepodařilo ověřit.\n" "Předchozí vytváření draftu skončilo nejasným výsledkem. Původní záznam byl zachován a nový POST nebyl automaticky odeslán – zkontrolujte stav přímo v CMS.", False)
        if state.get("preserve_recovery"):
            return ("Stav: Neodesláno.\nPřenos byl zastaven před zápisem na server. Původní rozpracovaný stav zůstal zachován.", False)
        if state.get("post_in_flight"):
            if persisted_ok is False:
                return ("Stav: Výsledek se nepodařilo ověřit, lokální uložení selhalo.\n" "Přenos byl přerušen během vytváření draftu a zatím nelze potvrdit, zda draft v CMS vznikl. Záznam o pokusu se nepodařilo uložit na disk – zkontrolujte stav přímo v CMS.", True)
            return ("Stav: Výsledek se nepodařilo ověřit.\n" "Přenos byl přerušen během vytváření draftu a zatím nelze potvrdit, zda draft v CMS vznikl (server může požadavek dokončovat opožděně).\n" "Záznam o neověřeném pokusu byl zachován – zkontrolujte stav přímo v CMS.", True)
        return ("", False)

    def _format_terminal_state_note(self, state: dict) -> str:
        if state.get("uncertain_draft_id"):
            return ( f"Stav: Výsledek se nepodařilo ověřit.\n" f"V CMS existuje neověřený draft s ID {state['uncertain_draft_id']}. Nebyl proveden žádný zápis do sekcí – zkontrolujte stav přímo v CMS.")
        if state.get("post_uncertain"):
            return ("Stav: Výsledek se nepodařilo ověřit.\n" "Kvůli výpadku spojení nebylo možné potvrdit, zda byl draft v CMS vytvořen. Před dalším pokusem zkontrolujte stav v CMS.")
        if state.get("draft_invalidated"):
            return ("Stav: Stav se změnil v CMS.\n" "Cílový draft byl v CMS publikován, naplánován k publikaci, smazán nebo nahrazen. Automatické pokračování bylo zablokováno – zkontrolujte stav přímo v CMS.")
        return "Stav: Neodesláno.\nNa serveru nebyl vytvořen nový draft ani proveden žádný zápis."

    def _on_worker_error(self, error_msg, state = None):
        self.statusBar().clearMessage()

        if isinstance(state, dict) and state:
            _, should_persist = self._format_transfer_state_note(state)
            persisted_ok: bool | None = self._save_recovery_state(state) if should_persist else None
            note, _ = self._format_transfer_state_note(state, persisted_ok=persisted_ok)
            if note:
                error_msg += f"\n\n--- STAV PŘENOSU ---\n{note}"
            else:
                clear_failed = False
                if (self.recovery_state and is_same_recovery_owner(self.recovery_state, state) and not state.get("preserve_recovery")):
                    if not self._clear_recovery_state(expected_owner=state):
                        clear_failed = True
                error_msg += f"\n\n--- STAV PŘENOSU ---\n{self._format_terminal_state_note(state)}"
                if clear_failed:
                    error_msg += "\n(Poznámka: Lokální záznam obnovy se nepodařilo odstranit z disku.)"

        self._active_upload_owner = None
        self.current_token = None
        QApplication.restoreOverrideCursor()
        self.set_ui_busy(False)
        if isinstance(state, dict) and state.get("existing_recoverable_draft") and self._has_active_recovery() and isinstance(self.recovery_state, dict):
            self._pending_resume_prompt = (error_msg, extract_recovery_owner(self.recovery_state))
        else:
            QMessageBox.critical(self, "Chyba", error_msg)
        self.statusBar().showMessage("Operace selhala.", 5000)
        
    def _on_phase1_finished(self, layout_result): # Výpočet základního rozvržení
        self.statusBar().clearMessage()
        self.ui.search_field.clear()
        self.current_layout = layout_result
        if self.current_layout is None: return
        self.region_layouts[self.current_region] = self.current_layout
        other_region = "sk" if self.current_region == "cz" else "cz"
        self.region_layouts[other_region] = None # zneplatní tabulku pro druhý region, aby se při přepnutí musela vyrobit znovu a odpovídala novým datům
        
        if self.table_model:
            self.table_model.update_data(self.current_layout.result_table)
        final_message = self.current_layout.message
        if self.current_layout.unassigned_films:
            unassigned_count = len(self.current_layout.unassigned_films)
            titles = ", ".join([film.title for film, _ in self.current_layout.unassigned_films])
            final_message += f" | Nezařazeno ({unassigned_count}): {titles}"
        self.statusBar().showMessage(final_message, 8000)
        
    def _cleanup_worker(self): # Vrací UI zpět do normálu po doběhnutí jakéhokoliv vlákna, chrání proti spuštění opožděnými vlákny
        finished_worker = self.sender()
        if finished_worker == self.worker:
            is_transfer_worker = hasattr(finished_worker, "state_persisted")
            QApplication.restoreOverrideCursor()
            self.set_ui_busy(False)
            self.worker = None
            if is_transfer_worker:
                if self._token_expired_pending:
                    context = self._expired_upload_context
                    replace_prev = self._expired_replace_recovery
                    retry_url = self._expired_api_url
                    self._expired_upload_context = None
                    self._expired_replace_recovery = False
                    self._expired_api_url = None
                    self._token_expired_pending = False
                    if isinstance(context, dict) and context.get("restore_failed"):
                        QMessageBox.warning(self, "Token vypršel – obnova zálohy selhala", "Access token vypršel (nový draft nebyl v CMS vytvořen), ale původní záznam obnovy se nepodařilo automaticky zapsat zpět na disk.\n\n" "Na disku i v aplikaci zůstal poslední uložený stav se zálohou. Po vyřešení problému s diskem klikněte na 'Odeslat do CMS' a zvolte 'Vrátit původní přenos'.")
                    else:
                        QMessageBox.warning(self, "Token vypršel", "Access token vypršel, zadejte nový.")
                        if context:
                            ctx_url = (
                                context["api_url"].strip().rstrip("/")
                                if isinstance(context, dict) and isinstance(context.get("api_url"), str) and context["api_url"].strip()
                                else retry_url
                            )
                            self._start_cms_upload(
                                context.get("homepage") or self.current_region,
                                context.get("payload"),
                                clear_token=True,
                                resume=bool(context.get("draft_id") or context.get("post_in_flight")),
                                replace_previous_recovery=replace_prev,
                                initial_api_url=ctx_url,
                            )
                elif self._pending_resume_prompt is not None:
                    prompt_msg, prompt_owner = self._pending_resume_prompt
                    self._pending_resume_prompt = None
                    if (self._has_active_recovery() and isinstance(self.recovery_state, dict) and is_same_recovery_owner(self.recovery_state, prompt_owner)):
                        ask_resume = QMessageBox.question(self, "V CMS je aktivní rozpracovaný draft", f"{prompt_msg}\n\nChcete tento původní rozpracovaný přenos nyní dokončit?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
                        if (ask_resume == QMessageBox.StandardButton.Yes and not self.is_busy and self._has_active_recovery() and isinstance(self.recovery_state, dict) and is_same_recovery_owner(self.recovery_state, prompt_owner)):
                            self._start_cms_upload(self.recovery_state["homepage"], self.recovery_state["payload"], resume=True)
            if not self.is_busy:
                if self._pending_install_path:
                    pending_path = self._pending_install_path
                    self._pending_install_path = None
                    confirm_install = QMessageBox.question(self, "Instalace aktualizace", "Stažená aktualizace je připravena k instalaci. Chcete nyní ukončit aplikaci a aktualizaci nainstalovat?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
                    if confirm_install == QMessageBox.StandardButton.Yes and not self.is_busy:
                        self._on_download_finished(pending_path)
                elif self._pending_update_prompt:
                    ver, url, msg = self._pending_update_prompt
                    self._pending_update_prompt = None
                    self._on_update_available(ver, url, msg)
                    
    def _on_load_finished(self, valid_films, category_rules, ignored_films): # Spustí se, až LoaderWorker přečte Excel
        self.statusBar().clearMessage()
        self.ui.search_field.clear()
        self.films = valid_films
        self.category_rules = category_rules
        self.current_layout = None
        self.region_layouts = {"cz": None, "sk": None}
        headers = [rule.name for rule in self.category_rules]
        empty_table = [["" for _ in range(len(headers))] for _ in range(dt.MAX_ROWS)]
        
        for cb in self.column_checkboxes:
            cb.deleteLater()
        self.column_checkboxes.clear()
            
        self.table_model = FilmTableModel(empty_table, headers)
        self.ui.tableView.setModel(self.table_model)
        self.ui.tableView.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.ui.tableView.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)

        for _ in self.category_rules:
            checkbox = QCheckBox(self._cb_container)
            checkbox.setEnabled(not self.is_busy)
            self.column_checkboxes.append(checkbox)

        if self._cb_container is not None and self.column_checkboxes:
            cb_h = max(16, self.column_checkboxes[0].sizeHint().height())
            self._cb_container.setMinimumHeight(max(self._cb_container.minimumHeight(), cb_h + 6))

        cw_layout = self.ui.centralwidget.layout()
        if cw_layout is not None:
            cw_layout.activate()
        self.ui.tableView.updateGeometries()
        self._sync_checkbox_positions()
        QTimer.singleShot(0, self._sync_checkbox_positions)
        self.statusBar().showMessage("Databáze úspěšně načtena.", 5000)
        
        if ignored_films:
            QMessageBox.information(self, "Ignorované filmy", "Některé řádky byly ignorovány kvůli chybám:\n\n" + "\n".join(ignored_films))

    def _on_api_success(self, message):
        self.statusBar().clearMessage()
        had_recovery_file = self.recovery_file.exists()
        cleared_ok = self._clear_recovery_state(expected_owner=self._active_upload_owner)
        if had_recovery_file and not cleared_ok:
            message += "\n\n(Poznámka: Přenos v CMS byl úspěšně dokončen, ale lokální soubor obnovy na disku se nepodařilo automaticky odstranit.)"
        self._active_upload_owner = None
        if self.current_api_url and self.current_token:
            if not save_credentials(self.current_api_url, self.current_token):
                message += "\n\n(Poznámka: Přístupové údaje se nepodařilo uložit na disk.)"
        self.current_token = None
        QApplication.restoreOverrideCursor()
        self.set_ui_busy(False)
        QMessageBox.information(self, "Hotovo", message)

    def _on_token_expired(self, state):
        self.statusBar().clearMessage()
        self.current_token = None
        raw_attempted_url = (
            state["api_url"]
            if isinstance(state, dict) and isinstance(state.get("api_url"), str) and state["api_url"].strip()
            else (getattr(self.worker, "api_url", None) or self.current_api_url)
        )
        attempted_url = raw_attempted_url.strip().rstrip("/") if isinstance(raw_attempted_url, str) and raw_attempted_url.strip() else None
        if attempted_url:
            saved = load_credentials()
            if saved and saved.get("api_url", "").strip().rstrip("/") == attempted_url:
                save_credentials(attempted_url, "")
        if isinstance(state, dict) and (state.get("draft_id") or state.get("post_in_flight")):
            self._save_recovery_state(state)
        self._token_expired_pending = True
        self._expired_upload_context = state
        self._expired_api_url = attempted_url
        self._expired_replace_recovery = bool(getattr(self.worker, "replaceable_owner", None)) and not bool( isinstance(state, dict) and (state.get("draft_id") or state.get("post_in_flight")))
            
    def _apply_menu_state(self): # překreslovaní menu podle toho, jestli je roztažené nebo ne
        expanded = self.is_menu_expanded
        new_width = 200 if expanded else 50
        icon_px = 20 if expanded else 30
        self.ui.frame.setStyleSheet(self.STYLE_EXPANDED if expanded else self.STYLE_COLLAPSED)

        for btn in (self.ui.btn_menu, self.ui.btn_load, self.ui.btn_create, self.ui.btn_rebuffer, self.ui.btn_reset, self.ui.btn_send, self.ui.btn_exit, self.ui.btn_search):
            btn.setIconSize(QSize(icon_px, icon_px))

        self.ui.btn_menu.setIcon(self._icon_chevron_left if expanded else self._icon_bars)
        self.ui.btn_menu.setText("  Skrýt menu" if expanded else "")
        self.ui.btn_exit.setText("  Zavřít aplikaci" if expanded else "")

        if expanded:
            self.ui.search_field.setStyleSheet(self.STYLE_SEARCH_FIELD_STATIC)
            self.ui.verticalLayout.insertWidget(7, self.ui.search_field)
            app = QApplication.instance()
            if app:
                app.removeEventFilter(self)

        for w in (self.ui.btn_create, self.ui.btn_load, self.ui.btn_rebuffer, self.ui.btn_reset, self.ui.btn_send, self.ui.search_field, self.ui.widget_lang_expanded):
            w.setVisible(expanded)
        for w in (self.ui.btn_search, self.ui.btn_lang_collapsed):
            w.setVisible(not expanded)

        self.ui.frame.setMinimumWidth(new_width)
        self.ui.frame.setMaximumWidth(new_width)
        self._update_lang_buttons_style()
        self._sync_checkbox_positions()
        QTimer.singleShot(0, self._sync_checkbox_positions)
        
    def _update_lang_buttons_style(self): # vizuální stav (podsvícení/zšednutí) přepínačů CZ a SK v menu podle aktuálního stavu
        if self.current_region == "cz":
            self.ui.btn_cz.setStyleSheet(self.STYLE_LANG_BTN_ACTIVE)
            self.ui.btn_sk.setStyleSheet(self.STYLE_LANG_BTN_INACTIVE)
        else:
            self.ui.btn_cz.setStyleSheet(self.STYLE_LANG_BTN_INACTIVE)
            self.ui.btn_sk.setStyleSheet(self.STYLE_LANG_BTN_ACTIVE)
    
    def _smart_swap_layout(self, layout: dt.LayoutResult, valid_films: list[dt.Film], new_region: str) -> dt.LayoutResult: # KDYŽ UŽIVATEL ROZMÍSTÍ FILMY NAPŘ. PRO CZ, APLIKACE SE POKUSÍ NAJÍT TY SAMÉ PRO SK, ABY MU UŠETŘILA PRÁCI
        new_layout = layout.clone()
        valid_ids = {f.id for f in valid_films} # Seznam všech ID filmů povolených v daném regionu
        films_by_title: dict[str, dt.Film] = {}
        
        for f in valid_films:
            films_by_title.setdefault(" ".join(f.title.lower().split()), f)
            
        cols_by_id: dict[int, list[int]] = {}
        for row in new_layout.id_table:
            for c_idx, f_id in enumerate(row):
                if f_id is not None:
                    cols_by_id.setdefault(f_id, []).append(c_idx)
                    
        for r_idx in range(len(new_layout.id_table)):
            for c_idx in range(len(new_layout.id_table[r_idx])):
                f_id = new_layout.id_table[r_idx][c_idx]
                
                if f_id is not None and f_id not in valid_ids: # checkuje, jestli daný film může být i na homepage nového státu
                    replacement = _find_regional_replacement(new_layout.result_table[r_idx][c_idx], new_region, films_by_title)          
                    success = False
                    
                    if replacement: # Pokud nalezen, zkontroluje, zda film opravdu žánrově spadá i do tohoto konkrétního sloupce
                        cat_name = self.category_rules[c_idx].name
                        if cat_name in replacement.categories:
                            existing_cols = cols_by_id.get(replacement.id, ())
                            if len(existing_cols) < dt.MAX_OCCURRENCES and not any(abs(c_idx - col) < dt.MIN_SPACING for col in existing_cols): # pravidlo vzdálenosti (max 2 výskyty stejného filmu a minimálně 4 pozice od sebe)
                                new_layout.id_table[r_idx][c_idx] = replacement.id
                                new_layout.result_table[r_idx][c_idx] = replacement.title
                                new_layout.used_films.add(replacement.id)
                                cols_by_id.setdefault(replacement.id, []).append(c_idx)
                                success = True
                                
                    if not success: # Pokud náhradní film neexistuje (nebo porušil distanční pravidlo), zůstane pole prázdné
                        new_layout.id_table[r_idx][c_idx] = None
                        new_layout.result_table[r_idx][c_idx] = ""
                        cat_name = self.category_rules[c_idx].name
                        new_layout.category_counts[cat_name] -= 1
                        
        num_rows = len(new_layout.id_table)
        num_cols = len(new_layout.id_table[0]) if num_rows > 0 else 0
        for c_idx in range(num_cols): # při nenalezení náhradního filmu ve druhém jazyce a tím pádem vzniku mezery posune filmy za mezerou nahoru
            non_empty = [(new_layout.id_table[r][c_idx], new_layout.result_table[r][c_idx]) for r in range(num_rows) if new_layout.id_table[r][c_idx] is not None]
            
            for r in range(num_rows):
                if r < len(non_empty):
                    new_layout.id_table[r][c_idx], new_layout.result_table[r][c_idx] = non_empty[r]
                else:
                    new_layout.id_table[r][c_idx] = None
                    new_layout.result_table[r][c_idx] = ""
                                    
        new_layout.used_films = {f_id for row in new_layout.id_table for f_id in row if f_id is not None}
        return new_layout
    
    def _on_search_click(self, event): # pokud uživatel klikne myší do vyhledávacího pole
        if not self._ensure_search_ready():
            self.setFocus() # neumožní psát
            return
        self._original_mouse_press(event) # umožní psát
        
    def _on_update_available(self, new_version, download_url, message):
        if self.is_busy:
            self._pending_update_prompt = (new_version, download_url, message)
            return
        update_dialog = QMessageBox.question(self, "Dostupná aktualizace", message, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)

        if update_dialog == QMessageBox.StandardButton.Yes:
            if self.is_busy:
                self._pending_update_prompt = (new_version, download_url, message)
                return
            self.download_and_install_update(download_url)

    def _on_download_finished(self, file_path):
        if self.download_worker and self.download_worker._is_cancelled:
            return
        self._cleanup_update_process()
        if self.is_busy:
            self._pending_install_path = file_path
            self.statusBar().showMessage("Aktualizace je stažena a nabídne se po dokončení běžící operace.", 0)
            return
        
        needs_ps_check = bool((EXPECTED_PUBLISHER or "").strip() or (EXPECTED_SIGNER_THUMBPRINT or "").strip())
        
        if not needs_ps_check:
            try:
                verify_installer_signature(file_path)
            except Exception as e:
                QMessageBox.critical(self, "Chyba", f"Nepodařilo se spustit instalátor: {str(e)}")
                return
            self._launch_verified_installer(file_path)
            return

        self.statusBar().showMessage("Ověřuji digitální podpis instalátoru...", 0)
        self.set_ui_busy(True)
        self.verify_worker = InstallerVerifyWorker(file_path)
        self.verify_worker.verified_signal.connect(self._launch_verified_installer)
        self.verify_worker.error_signal.connect(self._on_verify_installer_error)
        self.verify_worker.finished.connect(self._cleanup_verify_worker)
        self.verify_worker.finished.connect(self.verify_worker.deleteLater)
        self.verify_worker.start()
            
    def _on_download_error(self, error_message):
        self._cleanup_update_process()
        QMessageBox.critical(self, "Chyba stahování", error_message)
        
    def _on_download_canceled(self): # uživatel zrušil aktualizaci
        if self.download_worker:
            self.download_worker.cancel() # pošle vláknu info o zrušení
            self._cleanup_update_process()
    
    def _cleanup_update_process(self):
        if self.progress_dialog:
            self.progress_dialog.blockSignals(True)
            self.progress_dialog.close()
            self.progress_dialog.deleteLater()
            self.progress_dialog = None
            
    def _quarantine_invalid_recovery_file(self, parsed_data: object = None, reason: str = "neplatný formát záznamu") -> None:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = self.recovery_file.with_name(f"recovery_state.invalid_{ts}.json")
        counter = 1
        while backup_path.exists():
            backup_path = self.recovery_file.with_name(f"recovery_state.invalid_{ts}_{counter}.json")
            counter += 1
        clean_parsed = parsed_data if isinstance(parsed_data, dict) else None
        try:
            os.replace(str(self.recovery_file), str(backup_path))
            self._quarantined_recovery_info = (backup_path, clean_parsed, reason, None)
        except OSError as move_err:
            self._quarantined_recovery_info = (self.recovery_file, clean_parsed, reason, str(move_err))

    def _clear_recovery_state(self, expected_owner: dict | None = None, *, manual_discard: bool = False) -> bool:
        owner = expected_owner if isinstance(expected_owner, dict) else self.recovery_state
        if not self.recovery_file.exists():
            if isinstance(self.recovery_state, dict) and isinstance(owner, dict) and not is_same_recovery_owner(self.recovery_state, owner):
                if manual_discard:
                    QMessageBox.warning(self, "Záznam nebyl odstraněn", "Aktivní záznam obnovy se mezitím změnil a nebyl odstraněn.")
                return False
            self.recovery_state = None
            return True

        if not isinstance(owner, dict):
            if manual_discard:
                QMessageBox.warning(self, "Záznam nebyl odstraněn", "Soubor obnovy na disku nebyl odstraněn, protože chybí údaje pro ověření jeho vlastníka.")
            return False

        try:
            with open(self.recovery_file, "r", encoding="utf-8") as f:
                disk_data = json.load(f)
        except Exception as e:
            if manual_discard:
                QMessageBox.critical(self, "Chyba čtení souboru obnovy", f"Soubor obnovy na disku nelze přečíst nebo je poškozený ({e}).\n\n" f"Záznam nebyl odstraněn – zkontrolujte soubor ručně.")
            return False

        if not is_same_recovery_owner(disk_data, owner):
            if (self.recovery_state is None or manual_discard) and is_valid_recovery_data(disk_data):
                self.recovery_state = disk_data
            if manual_discard:
                if not is_valid_recovery_data(disk_data):
                    QMessageBox.critical(self, "Chyba souboru obnovy", "Soubor obnovy na disku má neplatnou nebo poškozenou strukturu a nebyl odstraněn.")
                else:
                    QMessageBox.warning(self, "Záznam nebyl odstraněn", "Soubor obnovy na disku se mezitím změnil (patří jinému přenosu) a nebyl odstraněn.")
            return False

        try:
            self.recovery_file.unlink(missing_ok=True)
        except OSError as e:
            if manual_discard:
                QMessageBox.critical(self, "Chyba", f"Nepodařilo se smazat soubor obnovy z disku: {e}")
            return False

        self.recovery_state = None
        return True
                
    def _confirm_and_restore_previous_recovery(self, info: _RecoverySummary) -> None:
        if not isinstance(self.recovery_state, dict):
            return
        prev_rec = self.recovery_state.get("previous_recovery")
        if not isinstance(prev_rec, dict) or not is_valid_recovery_data(prev_rec):
            return
        confirm = QMessageBox.question(self, "Vrátit původní přenos", f"Opravdu chcete zahodit neověřený pokus ({info['region_upper']}, {info['api_url']}) a obnovit předchozí rozpracovaný přenos?\n\n" f"Před pokračováním se ujistěte v CMS, že z přerušeného vytváření nevznikl neověřený draft.", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if confirm != QMessageBox.StandardButton.Yes:
            return
        clean_prev = clean_persisted_state(prev_rec)
        current_owner = extract_recovery_owner(self.recovery_state)
        if self.recovery_file.exists():
            try:
                disk_data = json.loads(self.recovery_file.read_text(encoding="utf-8"))
            except Exception as e:
                QMessageBox.critical(self, "Chyba", f"Soubor obnovy na disku nelze přečíst nebo je poškozený ({e}).\n\n" f"Obnova předchozího přenosu neproběhla a soubor nebyl přepsán.")
                return
            if not (is_same_recovery_owner(disk_data, current_owner) or is_same_recovery_owner(disk_data, clean_prev)):
                QMessageBox.warning(self, "Chyba", "Na disku se mezitím objevil jiný záznam obnovy. Obnovení zálohy bylo zablokováno.")
                return
        try:
            save_recovery_file_atomic(self.recovery_file, clean_prev, already_clean=True)
        except OSError as e:
            QMessageBox.critical(self, "Chyba", f"Nepodařilo se uložit obnovený záznam na disk: {e}")
            return
        self.recovery_state = clean_prev
        self.set_ui_busy(False)
        self.statusBar().showMessage("Předchozí rozpracovaný přenos byl obnoven.", 5000)

    def _has_active_recovery(self) -> bool:
        return isinstance(self.recovery_state, dict) and bool(self.recovery_state.get("draft_id") or self.recovery_state.get("post_in_flight"))

    def _on_worker_state_persisted(self, persisted_state: dict):
        if persisted_state:
            self.recovery_state = persisted_state
            self._active_upload_owner = extract_recovery_owner(persisted_state)
        else:
            self.recovery_state = None

    def _save_recovery_state(self, state):
        if not isinstance(state, dict):
            return False
        clean_state = clean_persisted_state(state)
        if not clean_state.get("post_in_flight"):
            clean_state.pop("previous_recovery", None)
        if not is_valid_recovery_data(clean_state):
            return False
        if self.recovery_file.exists():
            try:
                with open(self.recovery_file, "r", encoding="utf-8") as f:
                    disk_data = json.load(f)
                if not is_same_recovery_owner(disk_data, clean_state):
                    return False
            except Exception:
                return False
        try:
            save_recovery_file_atomic(self.recovery_file, clean_state, already_clean=True)
            self.recovery_state = clean_state
            return True
        except (OSError, TypeError, ValueError):
            if not self.recovery_file.exists() and self.recovery_state is None:
                self.recovery_state = clean_state
            return False

    def _cleanup_download_worker(self):
        if self.sender() == self.download_worker:
            self.download_worker = None

    def _start_cms_upload(self, region, payload, clear_token: bool = False, resume: bool = False, replace_previous_recovery: bool = False, initial_api_url: str | None = None):
        if self.is_busy: return
        if not resume and has_nested_recovery_backup(self.recovery_state):
            QMessageBox.warning(self, "Nový přenos nelze zahájit", "Dokud existuje neověřený pokus o vytvoření draftu se zálohou předchozího přenosu, nelze zahájit další nový přenos.\n\n" "Nejprve zkontrolujte stav v CMS a zvolte 'Dokončit přenos' nebo 'Vrátit původní přenos'.")
            return
        active_recovery = copy.deepcopy(self.recovery_state) if resume and self._has_active_recovery() else None
        if resume and not active_recovery:
            QMessageBox.warning(self, "Chyba", "Data pro dokončení přenosu nejsou k dispozici.")
            return

        dialog = CMSDialog(self, clear_token=clear_token, region=region, payload=payload, recovery_state=active_recovery, initial_api_url=initial_api_url)
        try:
            if not dialog.exec():
                return
            api_url, token = dialog.get_data()
        finally:
            dialog.deleteLater()

        self.current_api_url, self.current_token = api_url, token

        self.statusBar().showMessage(f"Připojuji se k API: {self.current_api_url} ({region.upper()}) a odesílám {len(payload)} sekcí...", 0)
        self.set_ui_busy(True)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        from api_transfer import ApiTransferWorker
        replaceable_owner = (copy.deepcopy(self.recovery_state) if (replace_previous_recovery and not resume and self._has_active_recovery() and isinstance(self.recovery_state, dict)) else None)
        self.worker = ApiTransferWorker(
            self.current_api_url,
            self.current_token,
            region,
            payload,
            active_recovery,
            recovery_file=self.recovery_file,
            replaceable_owner=replaceable_owner,
            allow_homepage_prompt=True,
        )
        self._active_upload_owner = extract_recovery_owner(active_recovery if active_recovery else self.worker.state)
        self.worker.status_info.connect(self._on_worker_status)
        self.worker.state_persisted.connect(self._on_worker_state_persisted)
        self.worker.homepage_selection_needed.connect(self._on_homepage_selection_needed)
        self.worker.cancelled.connect(self._on_worker_cancelled)
        self.worker.success.connect(self._on_api_success)
        self.worker.error.connect(self._on_worker_error)
        self.worker.token_expired.connect(self._on_token_expired)
        self.worker.finished.connect(self._cleanup_worker)
        self.worker.finished.connect(self.worker.deleteLater)
        self.worker.start()

    def _on_homepage_selection_needed(self, options: list) -> None:
        target_worker = self.sender()
        provide_fn = getattr(target_worker, "provide_selected_homepage", None)
        if target_worker is None or target_worker != self.worker or not callable(provide_fn):
            if callable(provide_fn):
                provide_fn(None)
            return
        selected_id: int | None = None
        QApplication.restoreOverrideCursor()
        dialog = HomepageSelectDialog(
            self,
            region=str(getattr(target_worker, "homepage", self.current_region)),
            options=options,
        )
        try:
            if dialog.exec():
                selected_id = dialog.selected_homepage_id()
        finally:
            dialog.deleteLater()
            if self.is_busy:
                QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            provide_fn(selected_id)

    def _on_worker_cancelled(self) -> None:
        self._active_upload_owner = None
        self.current_token = None
        QApplication.restoreOverrideCursor()
        self.set_ui_busy(False)
        self.statusBar().showMessage("Odeslání do CMS bylo zrušeno.", 5000)

    def _check_startup_recovery(self):
        if self._quarantined_recovery_info is not None:
            q_path, q_data, q_reason, q_move_err = self._quarantined_recovery_info
            self._quarantined_recovery_info = None
            details = ""
            if isinstance(q_data, dict):
                q_url = q_data.get("api_url") or "-"
                q_reg = str(q_data.get("homepage") or "-").upper()
                q_draft = q_data.get("draft_id") if q_data.get("draft_id") is not None else "neuvedeno"
                details = f"\n\nNalezené údaje ze souboru:\nServer: {q_url}\nZemě: {q_reg}\nDraft ID: {q_draft}"
            if q_move_err is None:
                location_note = f"Soubor NEBYL smazán – byl přesunut do zálohy:\n{q_path}"
            else:
                location_note = ( f"Soubor NEBYL smazán, ale přesun do zálohy se nezdařil ({q_move_err}).\n" f"Zůstal ponechán na původní cestě:\n{q_path}")
            QMessageBox.warning(self,"Neplatný nebo starší soubor obnovy", f"Byl nalezen záznam o přerušeném přenosu, u kterého nelze bezpečně pokračovat automaticky.\n" f"Příčina: {q_reason}.\n\n" f"{location_note}" f"{details}\n\n" f"Zkontrolujte prosím stav rozpracovaného draftu ručně přímo v CMS.")

        if self._has_active_recovery() and isinstance(self.recovery_state, dict):
            info = _extract_recovery_summary(self.recovery_state)
            has_prev_backup = has_nested_recovery_backup(self.recovery_state)
            msg_box = QMessageBox(self)
            msg_box.setWindowTitle("Dokončení přenosu")
            msg_box.setIcon(QMessageBox.Icon.Question)
            msg_box.setText(f"Byl nalezen přerušený přenos do CMS:\n\n" f"Server: {info['api_url']}\n" f"Země: {info['region_upper']}\n" f"Sekce: {info['secs_str']}\n" f"Zdrojová homepage ID: {info['source_id']}\n" f"Draft ID: {info['draft_label']}{info['prev_note']}\n\n" f"Chcete přenos dokončit nyní, odložit jej na později, nebo záznam o obnově trvale zahodit?")
            btn_resume = msg_box.addButton("Dokončit přenos", QMessageBox.ButtonRole.AcceptRole)
            btn_restore_prev = msg_box.addButton("Vrátit původní přenos", QMessageBox.ButtonRole.ResetRole) if has_prev_backup else None
            btn_later = msg_box.addButton("Odložit na později", QMessageBox.ButtonRole.RejectRole)
            btn_discard = msg_box.addButton("Trvale zahodit", QMessageBox.ButtonRole.DestructiveRole)
            msg_box.setDefaultButton(btn_resume)
            msg_box.setEscapeButton(btn_later)
            _fit_message_box_buttons(msg_box)
            try:
                msg_box.exec()
                clicked = msg_box.clickedButton()
                if clicked == btn_resume:
                    choice = "resume"
                elif btn_restore_prev is not None and clicked == btn_restore_prev:
                    choice = "restore_prev"
                elif clicked == btn_discard:
                    choice = "discard"
                else:
                    choice = "later"
            finally:
                msg_box.deleteLater()

            if choice == "restore_prev":
                self._confirm_and_restore_previous_recovery(info)
            elif choice == "resume":
                self._start_cms_upload(self.recovery_state["homepage"], self.recovery_state["payload"], resume=True)
            elif choice == "discard":
                confirm = QMessageBox.question(self,"Potvrdit zahození obnovy", _format_discard_confirmation_text(self.recovery_state, info), QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
                if confirm == QMessageBox.StandardButton.Yes:
                    if self._clear_recovery_state(expected_owner=self.recovery_state, manual_discard=True):
                        self.statusBar().showMessage("Záznam o přerušeném přenosu byl odstraněn.", 5000)
                    self.set_ui_busy(False)
                else:
                    self.statusBar().showMessage("Záznam o rozpracovaném přenosu byl ponechán na později.", 5000)
            else:
                self.statusBar().showMessage("Dokončení přenosu bylo odloženo. Pokračovat můžete tlačítkem 'Odeslat do CMS'.", 6000)
                
    def _start_update_check(self):
        if not self.isVisible(): return # kdyby uživatel okno zavřel v prvních milisekundách, kontrola se ani nespustí
        self.update_worker = UpdateCheckerWorker(CURRENT_APP_VERSION, GITHUB_OWNER, GITHUB_REPO)
        self.update_worker.update_available.connect(self._on_update_available)
        self.update_worker.finished.connect(self._cleanup_update_checker)
        self.update_worker.finished.connect(self.update_worker.deleteLater)
        self.update_worker.start()

    def _cleanup_update_checker(self):
        if self.sender() == self.update_worker:
            self.update_worker = None

    def _on_worker_status(self, info_msg):
        self.statusBar().showMessage(info_msg, 0)
        
    def _launch_verified_installer(self, file_path: str):
        self.set_ui_busy(False)
        self.statusBar().clearMessage()
        try:
            subprocess.Popen([file_path, "/SILENT"])
            QApplication.quit()
        except Exception as e:
            QMessageBox.critical(self, "Chyba", f"Nepodařilo se spustit instalátor: {str(e)}")
            
    def _on_verify_installer_error(self, err_msg: str):
        self.set_ui_busy(False)
        self.statusBar().clearMessage()
        QMessageBox.critical(self, "Chyba", f"Nepodařilo se spustit instalátor: {err_msg}")
        
    def _cleanup_verify_worker(self):
        if self.sender() == self.verify_worker:
            self.verify_worker = None
            
    def _sync_checkbox_positions(self, *_args) -> None:
        if not self.column_checkboxes or self._cb_container is None:
            return
        header = self.ui.tableView.horizontalHeader()
        h_vp = header.viewport()
        offset_x = h_vp.mapTo(self, QPoint(0, 0)).x() - self._cb_container.mapTo(self, QPoint(0, 0)).x()
        vp_width = h_vp.width()
        cont_h = self._cb_container.height()

        for col_idx, cb in enumerate(self.column_checkboxes):
            if col_idx >= header.count() or header.isSectionHidden(col_idx):
                cb.hide()
                continue
            sec_x = header.sectionViewportPosition(col_idx)
            sec_w = header.sectionSize(col_idx)
            if sec_w <= 0:
                cb.hide()
                continue
            hint = cb.sizeHint()
            cb_w = min(max(16, hint.width()), sec_w)
            cb_h = max(16, hint.height())
            cb_x_in_vp = sec_x + (sec_w - cb_w) // 2
            if cb_x_in_vp < 0 or (cb_x_in_vp + cb_w) > vp_width:
                cb.hide()
            else:
                cb_y = max(0, (cont_h - cb_h) // 2)
                cb.setGeometry(offset_x + cb_x_in_vp, cb_y, cb_w, cb_h)
                cb.show()