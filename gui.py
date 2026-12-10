from PySide6.QtWidgets import QMainWindow, QMessageBox, QFileDialog, QHeaderView, QApplication, QCheckBox, QDialog, QVBoxLayout, QFormLayout, QPushButton, QLineEdit, QProgressDialog, QLabel
from PySide6.QtCore import Qt, QSize, QItemSelectionModel, QThread, QTimer, QEvent, QItemSelection
from PySide6.QtGui import QShortcut, QKeySequence, QIcon
import os
import copy
import json
import unicodedata
import subprocess
from pathlib import Path
from datetime import datetime
from urllib.parse import urlparse
import data_types as dt
from ui_main import Ui_MainWindow
from utils import get_resource_path
from security import save_credentials, load_credentials, APP_DIR
from workers import LoaderWorker, BuilderWorker
from models import FilmTableModel
from config import CURRENT_APP_VERSION, GITHUB_OWNER, GITHUB_REPO
from updater import UpdateCheckerWorker, UpdateDownloadWorker, verify_installer_signature

def _load_icon(name: str) -> QIcon:
    icon = QIcon(get_resource_path(f"img/icons/{name}.svg"))
    icon.addFile(get_resource_path(f"img/icons/{name}_disabled.svg"), QSize(), QIcon.Mode.Disabled)
    return icon

def _strip_accents(s: str) -> str: # Pomocná funkce pro odstranění diakritiky
    return "".join(c for c in unicodedata.normalize("NFD", str(s)) if unicodedata.category(c) != "Mn")
        
class CMSDialog(QDialog):
    def __init__(self, parent = None, clear_token: bool = False, region: str = "cz", payload: dict | None = None, recovery_state: dict | None = None):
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
        
        if isinstance(recovery_state, dict) and (recovery_state.get("draft_id") or recovery_state.get("post_in_flight")):
            effective_region = str(recovery_state.get("homepage", region))
            country_id = 60 if effective_region == "cz" else 202
            raw_draft = recovery_state.get("draft_id")
            draft_text = str(raw_draft) if raw_draft else "nepotvrzeno (přerušeno při vytváření)"
            rec_payload = recovery_state.get("payload")
            sec_names = list(rec_payload.keys()) if isinstance(rec_payload, dict) else []
            self.setWindowTitle("Dokončit přenos do CMS")
            self.btn_submit = QPushButton("Dokončit přenos")
            self.lbl_country = QLabel(f"{effective_region.upper()} (ID země: {country_id})")
            self.lbl_sections = QLabel(f"{len(sec_names)} ({', '.join(sec_names)})" if sec_names else "-")
            self.lbl_sections.setWordWrap(True)
            self.lbl_source_id = QLabel(str(recovery_state.get("source_id", "-")))
            self.lbl_draft_id = QLabel(draft_text)
            form_layout.addRow("Země:", self.lbl_country)
            form_layout.addRow("Sekce:", self.lbl_sections)
            form_layout.addRow("Zdrojová homepage ID:", self.lbl_source_id)
            form_layout.addRow("Rozpracovaný draft ID:", self.lbl_draft_id)
            locked_url = str(recovery_state.get("api_url", "")).strip().rstrip("/")
            self._locked_url = locked_url
            self.api_url.setText(locked_url)
            self.api_url.setReadOnly(True)

            if self.saved_credentials and not clear_token and self.saved_credentials.get("api_url", "").strip().rstrip("/") == locked_url:
                self.input_token.setText(self.saved_credentials.get("token", ""))
            else:
                self.input_token.setFocus()
        else:
            country_id = 60 if region == "cz" else 202
            sec_names = list(payload.keys()) if isinstance(payload, dict) else []
            self.setWindowTitle("Odeslat do CMS")
            self.btn_submit = QPushButton("Odeslat")
            self.lbl_country = QLabel(f"{region.upper()} (ID země: {country_id})")
            self.lbl_sections = QLabel(f"{len(sec_names)} ({', '.join(sec_names)})" if sec_names else "-")
            self.lbl_sections.setWordWrap(True)
            form_layout.addRow("Země:", self.lbl_country)
            form_layout.addRow("Sekce:", self.lbl_sections)

            if self.saved_credentials:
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
        self.phase1_layout: dt.LayoutResult | None = None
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
        self.progress_dialog = None
        self._pending_update_prompt: tuple[str, str, str] | None = None
        self._pending_install_path: str | None = None
        self._token_expired_pending = False
        self._expired_upload_context = None
        self._active_upload_owner: dict | None = None
        self._quarantined_recovery_info: tuple[Path, dict | None] | None = None
        self.recovery_file = APP_DIR / "recovery_state.json" 
        
        if self.recovery_file.exists():
            parsed_recovery = None
            try:
                from api_client import is_valid_recovery_data
                with open(self.recovery_file, "r", encoding="utf-8") as f:
                    parsed_recovery = json.load(f)
                if is_valid_recovery_data(parsed_recovery):
                    self.recovery_state = parsed_recovery
                else:
                    self._quarantine_invalid_recovery_file(parsed_recovery)
            except Exception:
                self._quarantine_invalid_recovery_file(parsed_recovery)
        
        self.ui = Ui_MainWindow()
        self.ui.setupUi(self) # načte design z ui_main.py
        self.setWindowTitle("Filmana - generátor rozvržení filmů")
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
            self.region_layouts[old_region] = self.current_layout.clone()
        
        saved_new = self.region_layouts.get(new_region)
        saved_old = self.region_layouts.get(old_region)
            
        if saved_new is not None: # pokud už existuje tabulka regionu kam se přepíná, tak si jen natáhne to už vygenerovaný rozvržení
            self.current_layout = saved_new.clone()
            status_msg = f"Obnoveno předchozí rozvržení pro {new_region.upper()}."
        elif self.films and self.category_rules and saved_old is not None: # pokud tabulka neexistuje, tak se snaží najít ty samé filmy v tom druhém jazyku, což je potřeba, pokud ten samý film musí být z nějakého důvodu zveřejněný zvlášť pro cz a sk
            valid_films = [f for f in self.films if new_region in f.region]
            self.current_layout = self._smart_swap_layout(saved_old, valid_films, new_region)
            self.region_layouts[new_region] = self.current_layout.clone()
            status_msg = f"Tabulka byla úspěšně upravena pro {new_region.upper()}."
        else: # není co zobrazit
            return  
          
        self.phase1_layout = self.current_layout.clone() if self.current_layout else None
               
        if self.table_model and self.current_layout:
            self.table_model.update_data(self.current_layout.result_table)
        self.statusBar().showMessage(status_msg, 5000)
            
    def toggle_menu(self):
        self.is_menu_expanded = not self.is_menu_expanded
        self._apply_menu_state()
        
    def load_database(self):
        if self.is_busy: return
        file_name, _ = QFileDialog.getOpenFileName(self, "Vyberte soubor", "", "Excel soubory (*.xlsx)")
        if not file_name: return
        self.statusBar().showMessage("Načítám a validuji databázi, prosím čekejte...")
        self.set_ui_busy(True)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        self.worker = LoaderWorker(file_name)
        self.worker.finished_signal.connect(self._on_load_finished)
        self.worker.error_signal.connect(self._on_worker_error)
        self.worker.finished.connect(self._cleanup_worker)
        self.worker.finished.connect(self.worker.deleteLater)
        self.worker.start()
                
    def create_unique_films(self):
        if self.is_busy: return
        if not self.films or not self.category_rules:
            QMessageBox.information(self, "Upozornění", "Nejdříve načtěte data z Excelu.")
            return
        
        for cb in self.column_checkboxes:
            cb.setChecked(False)
        
        valid_films = [f for f in self.films if self.current_region in f.region] # Filtruje filmy povolené pro aktuální region
        self.statusBar().showMessage("Algoritmus hledá optimální unikátní rozvržení...")
        self.set_ui_busy(True)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        self.worker = BuilderWorker(phase = 1, films = valid_films, category_rules = self.category_rules)
        self.worker.finished_signal.connect(self._on_phase1_finished)
        self.worker.error_signal.connect(self._on_worker_error)
        self.worker.finished.connect(self._cleanup_worker)
        self.worker.finished.connect(self.worker.deleteLater)
        self.worker.start()
        
    def fill_from_rebuffer(self):
        if self.is_busy: return
        backup_to_use = self.current_layout if self.current_layout else self.phase1_layout
        
        if not backup_to_use:
            QMessageBox.information(self, "Upozornění", "Doplňování lze spustit až po vytvoření unikátního rozvrhu.")
            return
        
        valid_films = [f for f in self.films if self.current_region in f.region]
        self.statusBar().showMessage("Doplňuji prázdná místa z rebufferu...")
        self.set_ui_busy(True)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        safe_backup = backup_to_use.clone()
        self.worker = BuilderWorker(phase = 2, films = valid_films, category_rules = self.category_rules, layout_backup = safe_backup)
        self.worker.finished_signal.connect(self._on_phase2_finished)
        self.worker.error_signal.connect(self._on_worker_error)
        self.worker.finished.connect(self._cleanup_worker)
        self.worker.finished.connect(self.worker.deleteLater)
        self.worker.start()
        
    def reset_table(self): # vymaže data v tabulce i v paměti
        if self.is_busy: return
        self.ui.search_field.clear()
        self.current_layout = None
        self.phase1_layout = None
        self.region_layouts = {"cz": None, "sk": None}
        
        for cb in self.column_checkboxes:
            cb.setChecked(False)
        
        if self.table_model and self.category_rules:
            empty_table = [["" for _ in range(len(self.category_rules))] for _ in range(10)]
            self.table_model.update_data(empty_table)
            self.set_ui_busy(False)
            self.statusBar().showMessage("Tabulka resetována.", 5000)
        
    def send_to_cms(self):
        if self.is_busy: return
        discard_previous_recovery = False

        if self._has_active_recovery() and isinstance(self.recovery_state, dict):
            rec_region = str(self.recovery_state.get("homepage", "")).upper()
            rec_url = self.recovery_state.get("api_url", "")
            rec_source = self.recovery_state.get("source_id", "-")
            raw_draft = self.recovery_state.get("draft_id")
            rec_draft = str(raw_draft) if raw_draft else "nepotvrzeno (přerušeno při vytváření)"
            done_cnt = len(self.recovery_state.get("completed_sections", []))
            total_cnt = len(self.recovery_state.get("payload", {}))
            rec_secs = ", ".join(self.recovery_state.get("payload", {}).keys())

            msg_box = QMessageBox(self)
            msg_box.setWindowTitle("Rozpracovaný přenos")
            msg_box.setIcon(QMessageBox.Icon.Question)
            msg_box.setText(
                f"Existuje nedokončený přenos:\n\n"
                f"Server: {rec_url}\n"
                f"Země: {rec_region}\n"
                f"Sekce ({total_cnt}): {rec_secs}\n"
                f"Zdrojová homepage ID: {rec_source}\n"
                f"Draft ID: {rec_draft}\n"
                f"Hotových sekcí: {done_cnt} / {total_cnt}\n\n"
                f"Chcete dokončit tento přenos, nebo zahájit nový přenos?"
            )
            btn_resume = msg_box.addButton("Dokončit přenos", QMessageBox.ButtonRole.AcceptRole)
            btn_new = msg_box.addButton("Nový přenos", QMessageBox.ButtonRole.DestructiveRole)
            msg_box.addButton("Zrušit", QMessageBox.ButtonRole.RejectRole)
            msg_box.setDefaultButton(btn_resume)
            msg_box.exec()

            clicked = msg_box.clickedButton()
            if clicked == btn_resume:
                self._start_cms_upload(self.recovery_state["homepage"], self.recovery_state["payload"], resume=True)
                return
            elif clicked == btn_new:
                selected_ready = bool(
                    self.phase1_layout
                    and self.current_layout
                    and any(cb.isChecked() for cb in self.column_checkboxes)
                )
                if not selected_ready:
                    confirm_discard = QMessageBox.question(
                        self,
                        "Zahodit rozpracovaný přenos",
                        f"Pro nový přenos zatím nemáte vygenerované rozvržení s vybranými kategoriemi.\n\n"
                        f"Chcete přesto trvale zahodit záznam o rozpracovaném přenosu (Server: {rec_url}, Draft ID: {rec_draft})?",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No,
                    )
                    if confirm_discard == QMessageBox.StandardButton.Yes:
                        self._clear_recovery_state()
                        self.set_ui_busy(False)
                    return
                discard_previous_recovery = True
            else:
                return

        if not self.phase1_layout or not self.current_layout:
            QMessageBox.warning(self, "Chyba", "Nejprve musíte vygenerovat rozvržení.")
            return

        selected_indices = [i for i, checkbox in enumerate(self.column_checkboxes) if checkbox.isChecked()]
        if not selected_indices:
            QMessageBox.warning(self, "Chyba", "Nejprve vyberte alespoň jednu kategorii pro odeslání.")
            return

        payload = {}
        for col_index in selected_indices:
            category_name = self.category_rules[col_index].name
            film_ids = []
            for row in self.current_layout.id_table:
                film_id = row[col_index]
                if film_id is not None:
                    film_ids.append(film_id)
            payload[category_name] = film_ids

        empty_categories = [cat_name for cat_name, film_ids in payload.items() if not film_ids]
        if empty_categories:
            empty_cats_str = ", ".join(empty_categories)
            question = QMessageBox.question(
                self,
                "Prázdné kategorie",
                f"Následující vybrané kategorie jsou v tabulce prázdné a v CMS se vymaže jejich obsah:\n\n{empty_cats_str}\n\nChcete přesto pokračovat?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if question != QMessageBox.StandardButton.Yes:
                return

        self._start_cms_upload(self.current_region, payload, discard_previous_recovery=discard_previous_recovery)
            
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
        search_query = _strip_accents(text.lower())
        selection = QItemSelection()
        first_match = None
            
        for r, row in enumerate(self.current_layout.result_table): # hledá shodu buňku po buňce
            for c, cell_text in enumerate(row):
                if cell_text and search_query in _strip_accents(cell_text.lower()):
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
            
    def focus_search(self): # akce při stisku ctrl + f
        if not self.table_model or not self.current_layout or not self.current_layout.used_films:
            QMessageBox.information(self, "Hledání", "Není možné hledat, protože tabulka není načtena, nebo vyplněna.")
            return
        if not self.ui.search_field.isEnabled(): return
        if self.is_menu_expanded:
            self.ui.search_field.setFocus()
        else:
            self.show_floating_search()
            
    def show_floating_search(self): # zobrazení vyhledávacího políčka v případě, že je manu sbalené
        if not self.table_model or not self.current_layout or not self.current_layout.used_films:
            QMessageBox.information(self, "Hledání", "Není možné hledat, protože tabulka není načtena, nebo vyplněna.")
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
                
        if busy:
            self.ui.btn_load.setEnabled(False)
            self.ui.btn_create.setEnabled(False)
            self.ui.btn_rebuffer.setEnabled(False)
            self.ui.btn_reset.setEnabled(False)
            self.ui.btn_send.setEnabled(False)
            self.ui.btn_exit.setEnabled(False)
            self.ui.btn_cz.setEnabled(False)
            self.ui.btn_sk.setEnabled(False)
            self.ui.btn_lang_collapsed.setEnabled(False)
            self.ui.search_field.setEnabled(False)
            self.ui.btn_search.setEnabled(False)
            for cb in self.column_checkboxes:
                cb.setEnabled(False)
        else:
            self.ui.btn_load.setEnabled(True)
            self.ui.btn_exit.setEnabled(True)
            self.ui.btn_create.setEnabled(bool(self.films and self.category_rules))
            self.ui.btn_rebuffer.setEnabled(bool(self.phase1_layout))
            self.ui.btn_reset.setEnabled(bool(self.phase1_layout))
            self.ui.btn_send.setEnabled(bool(self.phase1_layout or self._has_active_recovery()))
            self.ui.btn_cz.setEnabled(bool(self.films and self.category_rules))
            self.ui.btn_sk.setEnabled(bool(self.films and self.category_rules))
            self.ui.btn_lang_collapsed.setEnabled(bool(self.films and self.category_rules))
            self.ui.search_field.setEnabled(True)
            self.ui.btn_search.setEnabled(True)
            for cb in self.column_checkboxes:
                cb.setEnabled(True)
                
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
        
    def eventFilter(self, watched, event): # každá událost je zachycena a pokud je kliknuto myší mimo vyhledávací pole, tak se pole schová
        if (
            event.type() == QEvent.Type.MouseButtonPress
            and not self.is_menu_expanded
            and self.ui.search_field.isVisible()
            and self.ui.search_field.parent() is self.ui.centralwidget
            and hasattr(event, "globalPosition")
        ):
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
        self.region_layouts[self.current_region] = self.current_layout.clone()
        if self.table_model:
            self.table_model.update_data(self.current_layout.result_table)
        self.statusBar().showMessage(self.current_layout.message, 5000)
                
    def _format_transfer_state_note(self, state: dict) -> tuple[str, bool]:
        draft_id = state.get("draft_id")
        done_count = len(state.get("completed_sections", []))
        total_count = len(state.get("payload", {}))

        if state.get("preserve_recovery") and state.get("post_uncertain"):
            return (
                "Stav: Výsledek se nepodařilo ověřit.\n"
                "Předchozí vytváření draftu skončilo nejasným výsledkem. Původní záznam byl zachován a nový POST nebyl automaticky odeslán – zkontrolujte stav přímo v CMS.",
                False,
            )
        if state.get("preserve_recovery"):
            return (
                "Stav: Neodesláno.\nObnova přenosu byla zastavena před zápisem na server. Původní rozpracovaný stav zůstal zachován.",
                False,
            )
        if (draft_id or state.get("post_in_flight")) and state.get("conflict_detected"):
            return (
                f"Stav: Stav se změnil v CMS (zjištěn konflikt).\n"
                f"Draft ID: {draft_id} | Potvrzených sekcí před zastavením: {done_count} z {total_count}.\n"
                f"Další zápis byl zastaven, aby nedošlo k přepsání úprav jiného editora. Zkontrolujte draft přímo v CMS.",
                True,
            )
        if draft_id and state.get("in_flight_section"):
            return (
                f"Stav: Částečně dokončeno – výsledek posledního zápisu se nepodařilo ověřit.\n"
                f"Draft ID: {draft_id} | Potvrzených sekcí: {done_count} z {total_count} "
                f"(u sekce ID {state['in_flight_section']} vypadlo spojení před potvrzením odpovědi).\n"
                f"Při volbě 'Dokončit přenos' aplikace nejprve provede kontrolní čtení v CMS.",
                True,
            )
        if draft_id:
            return (
                f"Stav: Částečně dokončeno.\n"
                f"Draft ID: {draft_id} | Potvrzených sekcí: {done_count} z {total_count}.\n"
                f"Rozpracovaný stav je uložen. Po vyřešení příčiny chyby můžete pokračovat volbou 'Dokončit přenos'.",
                True,
            )
        if state.get("post_in_flight"):
            return (
                "Stav: Výsledek se nepodařilo ověřit.\n"
                "Přenos byl přerušen během vytváření draftu a zatím nelze potvrdit, zda draft v CMS vznikl (server může požadavek dokončovat opožděně).\n"
                "Záznam o neověřeném pokusu byl zachován – zkontrolujte stav přímo v CMS.",
                True,
            )
        return ("", False)

    def _format_terminal_state_note(self, state: dict) -> str:
        if state.get("uncertain_draft_id"):
            return (
                f"Stav: Výsledek se nepodařilo ověřit.\n"
                f"V CMS existuje neověřený draft s ID {state['uncertain_draft_id']}. Nebyl proveden žádný zápis do sekcí – zkontrolujte stav přímo v CMS."
            )
        if state.get("post_uncertain"):
            return (
                "Stav: Výsledek se nepodařilo ověřit.\n"
                "Kvůli výpadku spojení nebylo možné potvrdit, zda byl draft v CMS vytvořen. Před dalším pokusem zkontrolujte stav v CMS."
            )
        if state.get("draft_invalidated"):
            return (
                "Stav: Stav se změnil v CMS.\n"
                "Cílový draft byl v CMS publikován, naplánován k publikaci, smazán nebo nahrazen. Automatické pokračování bylo zablokováno – zkontrolujte stav přímo v CMS."
            )
        return "Stav: Neodesláno.\nNa serveru nebyl vytvořen nový draft ani proveden žádný zápis."

    def _on_worker_error(self, error_msg, state = None):
        self.statusBar().clearMessage()

        if isinstance(state, dict) and state:
            note, should_persist = self._format_transfer_state_note(state)
            if note:
                error_msg += f"\n\n--- STAV PŘENOSU ---\n{note}"
                if should_persist and not self._save_recovery_state(state):
                    error_msg += "\n\nStav přenosu se nepodařilo uložit na disk (nebo na disku již leží jiný rozpracovaný přenos). Chcete-li přenos zopakovat, nezavírejte aplikaci."
            else:
                from api_client import is_same_recovery_owner
                if (
                    self.recovery_state
                    and is_same_recovery_owner(self.recovery_state, state)
                    and not state.get("persist_failed")
                    and not state.get("preserve_recovery")
                ):
                    self._clear_recovery_state(expected_owner=state)
                error_msg += f"\n\n--- STAV PŘENOSU ---\n{self._format_terminal_state_note(state)}"

        self._active_upload_owner = None
        QApplication.restoreOverrideCursor()
        self.set_ui_busy(False)
        QMessageBox.critical(self, "Chyba", error_msg)
        self.statusBar().showMessage("Operace selhala.", 5000)
        
    def _on_phase1_finished(self, layout_result): # Výpočet základního rozvržení
        self.statusBar().clearMessage()
        self.ui.search_field.clear()
        self.current_layout = layout_result
        if self.current_layout is None: return
        self.phase1_layout = self.current_layout.clone()
        self.region_layouts[self.current_region] = self.current_layout.clone()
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
        if self.sender() == self.worker:
            QApplication.restoreOverrideCursor()
            self.set_ui_busy(False)
            self.worker = None
            if self._token_expired_pending:
                context = self._expired_upload_context
                self._expired_upload_context = None
                self._token_expired_pending = False
                QMessageBox.warning(self, "Token vypršel", "Access token vypršel, zadejte nový.")
                if context:
                    self._start_cms_upload(
                        context.get("homepage"),
                        context.get("payload"),
                        clear_token=True,
                        resume=bool(context.get("draft_id") or context.get("post_in_flight")),
                    )
            if not self.is_busy:
                if self._pending_install_path:
                    pending_path = self._pending_install_path
                    self._pending_install_path = None
                    confirm_install = QMessageBox.question(
                        self,
                        "Instalace aktualizace",
                        "Stažená aktualizace je připravena k instalaci. Chcete nyní ukončit aplikaci a aktualizaci nainstalovat?",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    )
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
        self.phase1_layout = None
        self.region_layouts = {"cz": None, "sk": None}
        headers = [rule.name for rule in self.category_rules]
        empty_table = [["" for _ in range(len(headers))] for _ in range(10)]
        
        for cb in self.column_checkboxes:
            cb.deleteLater()
        self.column_checkboxes.clear()

        for rule in self.category_rules: # Dynamické vytvoření checkboxů podle toho, jaké sloupce Excel obsahuje
            checkbox = QCheckBox()
            self.ui.checkbox_layout.addWidget(checkbox, 1, Qt.AlignmentFlag.AlignCenter)
            self.column_checkboxes.append(checkbox)
            
        self.table_model = FilmTableModel(empty_table, headers) # vykreslení datového modelu do tabulky
        self.ui.tableView.setModel(self.table_model)
        self.ui.tableView.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.ui.tableView.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.statusBar().showMessage("Databáze úspěšně načtena.", 5000)
        
        if ignored_films:
            QMessageBox.information(self, "Ignorované filmy", "Některé řádky byly ignorovány kvůli chybám:\n\n" + "\n".join(ignored_films))
            
    def _on_api_success(self, message):
        self.statusBar().clearMessage()
        self._clear_recovery_state(expected_owner=self._active_upload_owner)
        self._active_upload_owner = None
        if self.current_api_url and self.current_token:
            if not save_credentials(self.current_api_url, self.current_token):
                message += "\n\n(Poznámka: Přístupové údaje se nepodařilo uložit na disk.)"
        QApplication.restoreOverrideCursor()
        self.set_ui_busy(False)
        QMessageBox.information(self, "Hotovo", message)

    def _on_token_expired(self, state):
        self.statusBar().clearMessage()
        self.current_token = None
        if self.current_api_url:
            saved = load_credentials()
            if saved and saved.get("api_url", "").strip().rstrip("/") == self.current_api_url:
                save_credentials(self.current_api_url, "")
        if isinstance(state, dict) and (state.get("draft_id") or state.get("post_in_flight")):
            self._save_recovery_state(state)
        self._token_expired_pending = True
        self._expired_upload_context = state
            
    def _apply_menu_state(self): # překreslovaní menu podle toho, jestli je roztažené nebo ne
        buttons = [self.ui.btn_menu, self.ui.btn_load, self.ui.btn_create, self.ui.btn_rebuffer, self.ui.btn_reset, self.ui.btn_send, self.ui.btn_exit, self.ui.btn_search]
                
        if self.is_menu_expanded:
            new_width = 200
            self.is_menu_expanded = True
            self.ui.frame.setStyleSheet(self.STYLE_EXPANDED)
            for btn in buttons:
                btn.setIconSize(QSize(20, 20))
            self.ui.btn_menu.setIcon(self._icon_chevron_left)
            self.ui.btn_menu.setText("  Skrýt menu")
            self.ui.btn_exit.setText("  Zavřít aplikaci")
            self.ui.btn_create.show()
            self.ui.btn_load.show()
            self.ui.btn_rebuffer.show()
            self.ui.btn_reset.show()
            self.ui.btn_send.show()
            self.ui.search_field.setStyleSheet(self.STYLE_SEARCH_FIELD_STATIC)
            self.ui.verticalLayout.insertWidget(7, self.ui.search_field)
            self.ui.search_field.show()
            self.ui.btn_search.hide()
            self.ui.widget_lang_expanded.show()
            self.ui.btn_lang_collapsed.hide()
            app = QApplication.instance() # vrací odkaz na objekt aplikace, který vznikl v main.py
            if app:
                app.removeEventFilter(self)
        else:
            new_width = 50
            self.is_menu_expanded = False
            self.ui.frame.setStyleSheet(self.STYLE_COLLAPSED)
            for btn in buttons:
                btn.setIconSize(QSize(30, 30))
            self.ui.btn_menu.setIcon(self._icon_bars)
            self.ui.btn_menu.setText("")
            self.ui.btn_exit.setText("")
            self.ui.btn_create.hide()
            self.ui.btn_load.hide()
            self.ui.btn_rebuffer.hide()
            self.ui.btn_reset.hide()
            self.ui.btn_send.hide()
            self.ui.search_field.hide()
            self.ui.btn_search.show()
            self.ui.widget_lang_expanded.hide()
            self.ui.btn_lang_collapsed.show()
                
        self.ui.frame.setMinimumWidth(new_width)
        self.ui.frame.setMaximumWidth(new_width)
        self._update_lang_buttons_style()
        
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
        
        for r_idx in range(len(new_layout.id_table)):
            for c_idx in range(len(new_layout.id_table[r_idx])):
                f_id = new_layout.id_table[r_idx][c_idx]
                
                if f_id is not None and f_id not in valid_ids: # checkuje, jestli daný film může být i na homepage nového státu
                    old_title = new_layout.result_table[r_idx][c_idx]
                    old_title_lower = " ".join(old_title.lower().split())
                    base_title = old_title_lower
                    
                    for suffix in [" cz", "-cz", " (cz)", " sk", "-sk", " (sk)"]: # Zbaví se koncovky starého názvu (např. "-cz")
                        if base_title.endswith(suffix):
                            base_title = base_title[:-len(suffix)].strip()
   
                            if base_title.endswith("-"):
                                base_title = base_title[:-1].strip()
                            break
                    # Výroba variant s koncovkou novou (např. "-sk")        
                    target_1 = f"{base_title} {new_region}"
                    target_2 = f"{base_title} ({new_region})"
                    target_3 = f"{base_title}-{new_region}"
                    target_4 = f"{base_title} - {new_region}"
                    # Prohledá slovenské filmy a najde ten, co odpovídá vygenerovanému názvu
                    replacement = None
                    for candidate in (target_1, target_2, target_3, target_4, base_title):
                        if candidate in films_by_title:
                            replacement = films_by_title[candidate]
                            break
                        
                    success = False
                    if replacement: # Pokud nalezen, zkontroluje, zda film opravdu žánrově spadá i do tohoto konkrétního sloupce
                        cat_name = self.category_rules[c_idx].name
                        if cat_name in replacement.categories:
                            existing_cols = []
                            for r_check in range(len(new_layout.id_table)):
                                for c_check in range(len(new_layout.id_table[r_check])):
                                    if new_layout.id_table[r_check][c_check] == replacement.id:
                                        existing_cols.append(c_check)
                                    
                            if len(existing_cols) < 2 and not any(abs(c_idx - col) < 4 for col in existing_cols): # pravidlo vzdálenosti (max 2 výskyty stejného filmu a minimálně 4 pozice od sebe)
                                new_layout.id_table[r_idx][c_idx] = replacement.id
                                new_layout.result_table[r_idx][c_idx] = replacement.title
                                new_layout.used_films.add(replacement.id)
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
        if not self.table_model or not self.current_layout or not self.current_layout.used_films:
            QMessageBox.information(self, "Hledání", "Není možné hledat, protože tabulka není načtena, nebo vyplněna.")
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

        try:
            verify_installer_signature(file_path)
            subprocess.Popen([file_path, "/SILENT"])
            QApplication.quit()
        except Exception as e:
            QMessageBox.critical(self, "Chyba", f"Nepodařilo se spustit instalátor: {str(e)}")
            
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
            
    def _quarantine_invalid_recovery_file(self, parsed_data: object = None) -> None:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = self.recovery_file.with_name(f"recovery_state.invalid_{ts}.json")
        counter = 1
        while backup_path.exists():
            backup_path = self.recovery_file.with_name(f"recovery_state.invalid_{ts}_{counter}.json")
            counter += 1
        try:
            os.replace(str(self.recovery_file), str(backup_path))
            self._quarantined_recovery_info = (backup_path, parsed_data if isinstance(parsed_data, dict) else None)
        except OSError:
            self._quarantined_recovery_info = (self.recovery_file, parsed_data if isinstance(parsed_data, dict) else None)

    def _clear_recovery_state(self, expected_owner: dict | None = None):
        owner = expected_owner if isinstance(expected_owner, dict) else self.recovery_state
        can_unlink = True
        if self.recovery_file.exists():
            if not isinstance(owner, dict):
                can_unlink = False
            else:
                try:
                    from api_client import is_same_recovery_owner, is_valid_recovery_data
                    with open(self.recovery_file, "r", encoding="utf-8") as f:
                        disk_data = json.load(f)
                    if not is_same_recovery_owner(disk_data, owner):
                        can_unlink = False
                        if self.recovery_state is None and is_valid_recovery_data(disk_data):
                            self.recovery_state = disk_data
                except Exception:
                    can_unlink = False

        if can_unlink:
            self.recovery_state = None
            try:
                self.recovery_file.unlink(missing_ok=True)
            except OSError:
                pass
        elif isinstance(self.recovery_state, dict) and isinstance(owner, dict):
            from api_client import is_same_recovery_owner
            if is_same_recovery_owner(self.recovery_state, owner):
                self.recovery_state = None

    def _has_active_recovery(self) -> bool:
        return isinstance(self.recovery_state, dict) and bool(
            self.recovery_state.get("draft_id") or self.recovery_state.get("post_in_flight")
        )

    def _on_worker_state_persisted(self, persisted_state: dict):
        if persisted_state:
            self.recovery_state = copy.deepcopy(persisted_state)
            self._active_upload_owner = copy.deepcopy(persisted_state)
        else:
            self.recovery_state = None

    def _save_recovery_state(self, state):
        if not isinstance(state, dict):
            return False
        from api_client import clean_persisted_state, save_recovery_file_atomic, is_valid_recovery_data, is_same_recovery_owner
        clean_state = clean_persisted_state(state)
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
            save_recovery_file_atomic(self.recovery_file, clean_state)
            self.recovery_state = copy.deepcopy(clean_state)
            return True
        except (OSError, TypeError, ValueError):
            self.recovery_state = copy.deepcopy(clean_state)
            return False

    def _cleanup_download_worker(self):
        if self.sender() == self.download_worker:
            self.download_worker = None

    def _start_cms_upload(
        self,
        region,
        payload,
        clear_token: bool = False,
        resume: bool = False,
        discard_previous_recovery: bool = False,
    ):
        if self.is_busy: return

        active_recovery = copy.deepcopy(self.recovery_state) if resume and self._has_active_recovery() else None
        if resume and not active_recovery:
            QMessageBox.warning(self, "Chyba", "Data pro dokončení přenosu nejsou k dispozici.")
            return

        dialog = CMSDialog(self, clear_token=clear_token, region=region, payload=payload, recovery_state=active_recovery)
        if dialog.exec():
            if discard_previous_recovery and not resume:
                self._clear_recovery_state(expected_owner=self.recovery_state)
            self.current_api_url, self.current_token = dialog.get_data()

            self.statusBar().showMessage(f"Připojuji se k API: {self.current_api_url} ({region.upper()}) a odesílám {len(payload)} sekcí...", 0)
            self.set_ui_busy(True)
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            from api_client import ApiWorker
            self.worker = ApiWorker(
                self.current_api_url,
                self.current_token,
                region,
                payload,
                active_recovery,
                recovery_file=self.recovery_file,
            )
            self._active_upload_owner = copy.deepcopy(active_recovery) if active_recovery else copy.deepcopy(self.worker.state)
            self.worker.status_info.connect(self._on_worker_status)
            self.worker.state_persisted.connect(self._on_worker_state_persisted)
            self.worker.success.connect(self._on_api_success)
            self.worker.error.connect(self._on_worker_error)
            self.worker.token_expired.connect(self._on_token_expired)
            self.worker.finished.connect(self._cleanup_worker)
            self.worker.finished.connect(self.worker.deleteLater)
            self.worker.start()

    def _check_startup_recovery(self):
        if self._quarantined_recovery_info is not None:
            q_path, q_data = self._quarantined_recovery_info
            self._quarantined_recovery_info = None
            details = ""
            if isinstance(q_data, dict):
                q_url = q_data.get("api_url") or "-"
                q_reg = str(q_data.get("homepage") or "-").upper()
                q_draft = q_data.get("draft_id") if q_data.get("draft_id") is not None else "neuvedeno"
                details = f"\n\nNalezené údaje ze souboru:\nServer: {q_url}\nZemě: {q_reg}\nDraft ID: {q_draft}"
            QMessageBox.warning(
                self,
                "Neplatný nebo starší soubor obnovy",
                f"Byl nalezen starší nebo poškozený záznam o přerušeném přenosu, u kterého nelze bezpečně pokračovat automaticky.\n\n"
                f"Soubor NEBYL smazán – byl přesunut do zálohy:\n{q_path}"
                f"{details}\n\n"
                f"Zkontrolujte prosím stav rozpracovaného draftu ručně přímo v CMS.",
            )

        if self._has_active_recovery() and isinstance(self.recovery_state, dict):
            region = str(self.recovery_state.get("homepage", "")).upper()
            api_url = self.recovery_state.get("api_url", "")
            source_id = self.recovery_state.get("source_id", "-")
            raw_draft = self.recovery_state.get("draft_id")
            draft_label = str(raw_draft) if raw_draft else "nepotvrzeno (přerušeno při vytváření)"
            rec_payload = self.recovery_state.get("payload", {})
            secs_label = ", ".join(rec_payload.keys()) if isinstance(rec_payload, dict) else "-"

            msg_box = QMessageBox(self)
            msg_box.setWindowTitle("Dokončení přenosu")
            msg_box.setIcon(QMessageBox.Icon.Question)
            msg_box.setText(
                f"Byl nalezen přerušený přenos do CMS:\n\n"
                f"Server: {api_url}\n"
                f"Země: {region}\n"
                f"Sekce: {secs_label}\n"
                f"Zdrojová homepage ID: {source_id}\n"
                f"Draft ID: {draft_label}\n\n"
                f"Chcete přenos dokončit nyní, odložit jej na později, nebo záznam o obnově trvale zahodit?"
            )
            btn_resume = msg_box.addButton("Dokončit přenos", QMessageBox.ButtonRole.AcceptRole)
            btn_later = msg_box.addButton("Odložit na později", QMessageBox.ButtonRole.RejectRole)
            btn_discard = msg_box.addButton("Trvale zahodit", QMessageBox.ButtonRole.DestructiveRole)
            msg_box.setDefaultButton(btn_resume)
            msg_box.setEscapeButton(btn_later)
            msg_box.exec()

            clicked = msg_box.clickedButton()
            if clicked == btn_resume:
                self._start_cms_upload(self.recovery_state["homepage"], self.recovery_state["payload"], resume=True)
            elif clicked == btn_discard:
                confirm = QMessageBox.question(
                    self,
                    "Potvrdit zahození obnovy",
                    f"Opravdu chcete trvale smazat lokální záznam o přerušeném přenosu?\n\n"
                    f"V CMS ({api_url}) mohl zůstat rozpracovaný draft ({draft_label}).",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if confirm == QMessageBox.StandardButton.Yes:
                    self._clear_recovery_state(expected_owner=self.recovery_state)
                    self.set_ui_busy(False)
                else:
                    self.statusBar().showMessage("Záznam o rozpracovaném přenosu byl ponechán na později.", 5000)
            else:
                self.statusBar().showMessage(
                    "Dokončení přenosu bylo odloženo. Pokračovat můžete tlačítkem 'Odeslat do CMS'.",
                    6000,
                )
                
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