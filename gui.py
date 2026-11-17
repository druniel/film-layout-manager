from PySide6.QtWidgets import QMainWindow, QMessageBox, QFileDialog, QHeaderView, QApplication, QCheckBox, QDialog, QVBoxLayout, QFormLayout, QPushButton, QLineEdit
from PySide6.QtCore import Qt, QSize, QItemSelectionModel, QThread
from PySide6.QtGui import QShortcut, QKeySequence
import qtawesome as qta
import copy
import json
import unicodedata
import data_types as dt
from ui_main import Ui_MainWindow
from security import save_credentials, load_credentials, APP_DIR
from workers import LoaderWorker, BuilderWorker
from models import FilmTableModel
from api_client import ApiWorker
        
class CMSDialog(QDialog):
    def __init__(self, parent = None):
        super().__init__(parent)
        self.setWindowTitle("Odeslat do CMS")
        self.setMinimumWidth(350)
        layout = QVBoxLayout(self)
        form_layout = QFormLayout()
        self.api_url = QLineEdit()
        self.api_url.setPlaceholderText("Vložte URL API...")
        self.input_token = QLineEdit()
        self.input_token.setPlaceholderText("Vložte Access token...")
        self.input_token.setEchoMode(QLineEdit.EchoMode.Password)
        form_layout.addRow("API:", self.api_url)
        form_layout.addRow("Access token:", self.input_token)
        self.btn_submit = QPushButton("Odeslat")
        self.saved_credentials = load_credentials()
        
        if self.saved_credentials:
            self.api_url.setText(self.saved_credentials.get("api_url", ""))
            self.input_token.setText(self.saved_credentials.get("token", ""))
            
        self.api_url.textEdited.connect(self.input_token.clear)
        self.btn_submit.clicked.connect(self.validate_and_submit)
        layout.addLayout(form_layout)
        layout.addWidget(self.btn_submit)
        
    def validate_and_submit(self):
        url = self.api_url.text().strip().lower()
        if not url or not self.input_token.text().strip():
            QMessageBox.warning(self, "Chyba", "Chybí URL API nebo Access token.")
            return
        if not url.startswith("http"):
            QMessageBox.warning(self, "Chyba", "URL API musí začínat 'http' nebo 'https'.")
            return
        if url.startswith("http://") and not "localhost" in url and not "127.0.0.1" in url:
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
        self.save_warning = ""
        recovery_file = APP_DIR / "recovery_state.json"
        
        if recovery_file.exists():
            try:
                with open(recovery_file, "r", encoding="utf-8") as f:
                    self.recovery_state = json.load(f)
            except Exception:
                pass
            
        self.ui = Ui_MainWindow()
        self.ui.setupUi(self) # načte design z ui_main.py
        self.setWindowTitle("Filmana - generátor rozvržení filmů")
        self.ui.tableView.verticalHeader().setVisible(False)
        self.ui.btn_menu.setIcon(qta.icon('fa5s.bars', color='white'))
        self.ui.btn_load.setIcon(qta.icon('fa5s.folder-open', color='white'))
        self.ui.btn_create.setIcon(qta.icon('fa5s.star', color='white', color_disabled='gray'))
        self.ui.btn_rebuffer.setIcon(qta.icon('fa5s.puzzle-piece', color='white', color_disabled='gray'))
        self.ui.btn_reset.setIcon(qta.icon('fa5s.sync-alt', color='white', color_disabled='gray'))
        self.ui.btn_send.setIcon(qta.icon('fa5s.cloud-upload-alt', color='white', color_disabled='gray'))
        self.ui.btn_search.setIcon(qta.icon('fa5s.search', color='white', color_disabled='gray'))
        self.ui.btn_exit.setIcon(qta.icon('fa5s.times', color='white'))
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
        
    def switch_region(self, new_region):
        if self.is_busy or self.current_region == new_region:
            return
        self.ui.search_field.clear()
        self.recovery_state = None
        old_region = self.current_region
        self.current_region = new_region
        self._update_lang_buttons_style()
        self.ui.btn_lang_collapsed.setText(new_region.upper())
        self.statusBar().showMessage(f"Přepnuto na homepage: {new_region.upper()}", 5000)
        
        if self.current_layout:
            self.region_layouts[old_region] = copy.deepcopy(self.current_layout)
            
        if self.region_layouts.get(new_region): # pokud už existuje tabulka regionu kam se přepíná
            self.current_layout = copy.deepcopy(self.region_layouts[new_region])
            self.phase1_layout = copy.deepcopy(self.current_layout)
            
            if self.table_model and self.current_layout:
                self.table_model.update_data(self.current_layout.result_table)
            self.statusBar().showMessage(f"Obnoveno předchozí rozvržení pro {new_region.upper()}.", 5000)
            return
        
        if self.films and self.category_rules and self.region_layouts.get(old_region): # pokud se tabulka regionu kam se přepíná teprve musí vytvořit
            valid_films = [f for f in self.films if new_region in f.region]
            self.current_layout = self._smart_swap_layout(self.region_layouts[old_region], valid_films, new_region)
            self.phase1_layout = copy.deepcopy(self.current_layout)
            self.region_layouts[new_region] = copy.deepcopy(self.current_layout)
            
            if self.table_model and self.current_layout:
                self.table_model.update_data(self.current_layout.result_table)
            self.statusBar().showMessage(f"Tabulka byla úspěšně upravena pro {new_region.upper()}.", 5000)
            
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
        
        valid_films = [f for f in self.films if self.current_region in f.region]
        self.statusBar().showMessage("Algoritmus hledá optimální unikátní rozvržení...")
        self.set_ui_busy(True)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        self.worker = BuilderWorker(phase = 1, films = valid_films, category_rules = self.category_rules)
        self.worker.finished_signal.connect(self._on_phase1_finished)
        self.worker.error_signal.connect(self._on_worker_error)
        self.worker.finished.connect(self._cleanup_worker)
        self.worker.finished.connect(self.worker.deleteLater)
        self.worker.start()
        
    def fill_from_rebuffer(self, custom_backup = None):
        if self.is_busy: return
        backup_to_use = self.current_layout if self.current_layout else self.phase1_layout
        
        if not backup_to_use:
            QMessageBox.information(self, "Upozornění", "Doplňování lze spustit až po vytvoření unikátního rozvrhu.")
            return
        
        valid_films = [f for f in self.films if self.current_region in f.region]
        self.statusBar().showMessage("Doplňuji prázdná místa z rebufferu...")
        self.set_ui_busy(True)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        safe_backup = copy.deepcopy(backup_to_use)
        self.worker = BuilderWorker(phase = 2, films = valid_films, category_rules = self.category_rules, layout_backup = safe_backup)
        self.worker.finished_signal.connect(self._on_phase2_finished)
        self.worker.error_signal.connect(self._on_worker_error)
        self.worker.finished.connect(self._cleanup_worker)
        self.worker.finished.connect(self.worker.deleteLater)
        self.worker.start()
        
    def reset_table(self):
        if self.is_busy: return
        self.ui.search_field.clear()
        self.recovery_state = None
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
        if not self.phase1_layout or not self.current_layout:
            QMessageBox.warning(self, "Chyba", "Nejprve musíte vygenerovat rozvržení.")
            return
        
        selected_indices = [i for i, checkbox in enumerate(self.column_checkboxes) if checkbox.isChecked()]
        if not selected_indices:
            QMessageBox.warning(self, "Chyba", "Nejprve vyberte alespoň jednu kategorii pro odeslání.")
            return
        
        dialog = CMSDialog(self)
        if dialog.exec():
            self.current_api_url, self.current_token = dialog.get_data()
            if self.current_api_url and self.current_token:
                if not save_credentials(self.current_api_url, self.current_token):
                    self.save_warning = "\n\n(Poznámka: Přístupové údaje se nepodařilo uložit na disk.)"
                    
            payload = {}
            for col_index in selected_indices:
                category_name = self.category_rules[col_index].name
                film_ids = []
                for row in self.current_layout.id_table:
                    film_id = row[col_index]
                    if film_id is not None:
                        film_ids.append(film_id)
                payload[category_name] = film_ids
            
            self.statusBar().showMessage(f"Připojuji se k API a odesílám {len(selected_indices)} sekcí...", 5000)
            self.set_ui_busy(True)
            self.worker = ApiWorker(self.current_api_url, self.current_token, self.current_region, payload, self.recovery_state)
            self.worker.success.connect(self._on_api_success)
            self.worker.error.connect(self._on_worker_error)
            self.worker.token_expired.connect(self._on_token_expired)
            self.worker.finished.connect(self._cleanup_worker)
            self.worker.finished.connect(self.worker.deleteLater)
            self.worker.start()
        else:
            return
            
    def search_film(self): 
        if not self.table_model: return
        text = self.ui.search_field.text().strip()
        
        if not text:
            self.ui.tableView.clearSelection()
            self.statusBar().clearMessage()
            return
        
        def strip_accents(s):
            return "".join(c for c in unicodedata.normalize("NFD", str(s)) if unicodedata.category(c) != "Mn")
            
        search_query = strip_accents(text.lower())
        found = False
        self.ui.tableView.clearSelection()
            
        for r in range(self.table_model.rowCount()):
            for c in range(self.table_model.columnCount()):
                index = self.table_model.index(r, c)
                cell_data = self.table_model.data(index)
                    
                if cell_data:
                    clean_cell = strip_accents(str(cell_data).lower())
                    if search_query in clean_cell:
                        self.ui.tableView.selectionModel().select(index, QItemSelectionModel.SelectionFlag.Select)
                        
                        if not found:
                            self.ui.tableView.scrollTo(index)
                            found = True
            
        if found:
            self.statusBar().showMessage(f"Hledání pro '{text}' dokončeno.", 5000)
        else:
            self.statusBar().showMessage(f"Film '{text}' nebyl nalezen.", 5000)
            
    def focus_search(self):
        if not self.table_model or not self.current_layout or not self.current_layout.used_films:
            QMessageBox.information(self, "Hledání", "Není možné hledat, protože tabulka není načtena, nebo vyplněna.")
            return
        if not self.ui.search_field.isEnabled(): return
        if self.is_menu_expanded:
            self.ui.search_field.setFocus()
        else:
            self.show_floating_search()
            
    def show_floating_search(self):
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
    
    def hide_floating_search(self):
        if not self.is_menu_expanded:
            self.ui.search_field.hide()
                
    def set_ui_busy(self, busy: bool): # chrání aplikaci proti zběsilému klikání uživatele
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
        else:
            self.ui.btn_load.setEnabled(True)
            self.ui.btn_exit.setEnabled(True)
            self.ui.btn_create.setEnabled(bool(self.films and self.category_rules))
            self.ui.btn_rebuffer.setEnabled(bool(self.phase1_layout))
            self.ui.btn_reset.setEnabled(bool(self.phase1_layout))
            self.ui.btn_send.setEnabled(bool(self.phase1_layout))
            self.ui.btn_cz.setEnabled(bool(self.films and self.category_rules))
            self.ui.btn_sk.setEnabled(bool(self.films and self.category_rules))
            self.ui.btn_lang_collapsed.setEnabled(bool(self.films and self.category_rules))
            self.ui.search_field.setEnabled(True)
            self.ui.btn_search.setEnabled(True)
                
    def closeEvent(self, event): # Pokud aplikace zrovna pracuje na pozadí, nezavře se
        if getattr(self, "is_busy", False):
            QMessageBox.warning(self, "Probíhá výpočet", "Aplikaci nelze zavřít, dokud probíhá načítání nebo výpočet.\nProsím, vyčkejte na dokončení.")
            event.ignore()
        else:
            super().closeEvent(event)
            
    def _on_phase2_finished(self, layout_result):
        self.statusBar().clearMessage()
        self.ui.search_field.clear()
        self.current_layout = layout_result
        if self.current_layout is None: return
        self.recovery_state = None
        self.region_layouts[self.current_region] = copy.deepcopy(self.current_layout)
        if self.table_model:
            self.table_model.update_data(self.current_layout.result_table)
        self.statusBar().showMessage(self.current_layout.message, 5000)
                
    def _on_worker_error(self, error_msg, state = None):
        self.recovery_state = state
        self.statusBar().clearMessage()
        
        if state:
            with open(APP_DIR / "recovery_state.json", "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=4)
            draft_id = state.get("draft_id")
            draft_text = f"Draft ID {draft_id} je již vytvořen." if draft_id else "Draft zatím nebyl vytvořen."
            done_count = len(state.get("completed_sections", []))
            error_msg += f"\n\n--- STAV PŘENOSU ---\n{draft_text}\nHotových sekcí: {done_count}\n\nMůžete bezpečně kliknout na 'Odeslat' znovu, aplikace naváže tam, kde skončila."
        if hasattr(self, "save_warning") and self.save_warning:
            error_msg += self.save_warning
            self.save_warning = ""
        QMessageBox.critical(self, "Chyba", error_msg)
        self.set_ui_busy(False)
        self.statusBar().showMessage("Operace selhala.", 5000)
        
    def _on_phase1_finished(self, layout_result): 
        self.statusBar().clearMessage()
        self.ui.search_field.clear()
        self.current_layout = layout_result
        self.recovery_state = None
        self.phase1_layout = copy.deepcopy(self.current_layout)
        self.region_layouts[self.current_region] = copy.deepcopy(self.current_layout)
        other_region = "sk" if self.current_region == "cz" else "cz"
        self.region_layouts[other_region] = None
        if self.current_layout is None: return
        if self.table_model:
            self.table_model.update_data(self.current_layout.result_table)
        final_message = self.current_layout.message
        if self.current_layout.unassigned_films:
            unassigned_count = len(self.current_layout.unassigned_films)
            titles = ", ".join([film.title for film, _ in self.current_layout.unassigned_films])
            final_message += f" | Nezařazeno ({unassigned_count}): {titles}"
        self.statusBar().showMessage(final_message, 8000)
        
    def _cleanup_worker(self): # Vrací UI zpět do normálu po doběhnutí jakéhokoliv vlákna  
        if self.sender() == self.worker:
            QApplication.restoreOverrideCursor()
            self.set_ui_busy(False)
            self.worker = None
            
    def _on_load_finished(self, valid_films, category_rules, ignored_films): # Spustí se, až LoaderWorker přečte Excel
        self.statusBar().clearMessage()
        self.ui.search_field.clear()
        self.films = valid_films
        self.category_rules = category_rules
        self.recovery_state = None
        self.current_layout = None
        self.phase1_layout = None
        self.region_layouts = {"cz": None, "sk": None}
        headers = [rule.name for rule in self.category_rules]
        empty_table = [["" for _ in range(len(headers))] for _ in range(10)]
        
        for cb in self.column_checkboxes:
            cb.deleteLater()
        self.column_checkboxes.clear()

        for rule in self.category_rules:
            checkbox = QCheckBox()
            self.ui.checkbox_layout.addWidget(checkbox, 1, Qt.AlignmentFlag.AlignCenter)
            self.column_checkboxes.append(checkbox)
            
        self.table_model = FilmTableModel(empty_table, headers)
        self.ui.tableView.setModel(self.table_model)
        self.ui.tableView.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.ui.tableView.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.statusBar().showMessage("Databáze úspěšně načtena.", 5000)
        
        if ignored_films:
            QMessageBox.information(self, "Ignorované filmy", "Některé řádky byly ignorovány kvůli chybám:\n\n" + "\n".join(ignored_films))
            
    def _on_api_success(self, message):
        self.recovery_state = None
        self.statusBar().clearMessage()
        recovery_file = APP_DIR / "recovery_state.json"
        if recovery_file.exists():
            recovery_file.unlink()
        if hasattr(self, "save_warning") and self.save_warning:
            message += self.save_warning
            self.save_warning = ""
        QMessageBox.information(self, "Hotovo", message)
        
    def _on_token_expired(self):
        self.statusBar().clearMessage()
        self.set_ui_busy(False)
        self.current_token = None
        QMessageBox.warning(self, "Token vypršel", "Access token vypršel, zadejte nový.")
        self.send_to_cms()
            
    def _apply_menu_state(self):
        buttons = [self.ui.btn_menu, self.ui.btn_load, self.ui.btn_create, self.ui.btn_rebuffer, self.ui.btn_reset, self.ui.btn_send, self.ui.btn_exit, self.ui.btn_search]
                
        if self.is_menu_expanded:
            new_width = 200
            self.is_menu_expanded = True
            self.ui.frame.setStyleSheet(self.STYLE_EXPANDED)
            for btn in buttons:
                btn.setIconSize(QSize(20, 20))
            self.ui.btn_menu.setIcon(qta.icon('fa5s.chevron-left', color='white'))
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
        else:
            new_width = 50
            self.is_menu_expanded = False
            self.ui.frame.setStyleSheet(self.STYLE_COLLAPSED)
            for btn in buttons:
                btn.setIconSize(QSize(30, 30))
            self.ui.btn_menu.setIcon(qta.icon('fa5s.bars', color='white'))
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
        
    def _update_lang_buttons_style(self):
        if self.current_region == "cz":
            self.ui.btn_cz.setStyleSheet(self.STYLE_LANG_BTN_ACTIVE)
            self.ui.btn_sk.setStyleSheet(self.STYLE_LANG_BTN_INACTIVE)
        else:
            self.ui.btn_cz.setStyleSheet(self.STYLE_LANG_BTN_INACTIVE)
            self.ui.btn_sk.setStyleSheet(self.STYLE_LANG_BTN_ACTIVE)
    
    def _smart_swap_layout(self, layout, valid_films, new_region):
        new_layout = copy.deepcopy(layout)
        valid_ids = {f.id for f in valid_films}
        
        for r_idx in range(len(new_layout.id_table)):
            for c_idx in range(len(new_layout.id_table[r_idx])):
                f_id = new_layout.id_table[r_idx][c_idx]
                
                if f_id is not None and f_id not in valid_ids:
                    old_title = new_layout.result_table[r_idx][c_idx]
                    old_title_lower = " ".join(old_title.lower().split())
                    base_title = old_title_lower
                    
                    for suffix in [" cz", "-cz", " (cz)", " sk", "-sk", " (sk)"]:
                        if base_title.endswith(suffix):
                            base_title = base_title[:-len(suffix)].strip()
   
                            if base_title.endswith("-"):
                                base_title = base_title[:-1].strip()
                            break
                            
                    target_1 = f"{base_title} {new_region}"
                    target_2 = f"{base_title} ({new_region})"
                    target_3 = f"{base_title}-{new_region}"
                    target_4 = f"{base_title} - {new_region}"
                    
                    replacement = None
                    for f in valid_films:
                        f_title_lower = " ".join(f.title.lower().split())
                        if f_title_lower in [target_1, target_2, target_3, target_4]:
                            replacement = f
                            break
                        
                    success = False
                    if replacement:
                        cat_name = self.category_rules[c_idx].name
                        if cat_name in replacement.categories:
                            existing_cols = []
                            for r_check in range(len(new_layout.id_table)):
                                for c_check in range(len(new_layout.id_table[r_check])):
                                    if new_layout.id_table[r_check][c_check] == replacement.id:
                                        existing_cols.append(c_check)
                                    
                            if len(existing_cols) < 2 and not any(abs(c_idx - col) < 4 for col in existing_cols):
                                new_layout.id_table[r_idx][c_idx] = replacement.id
                                new_layout.result_table[r_idx][c_idx] = replacement.title
                                new_layout.used_films.add(replacement.id)
                                success = True
                                
                    if not success:
                        new_layout.id_table[r_idx][c_idx] = None
                        new_layout.result_table[r_idx][c_idx] = ""
                        cat_name = self.category_rules[c_idx].name
                        new_layout.category_counts[cat_name] -= 1
                        
        new_layout.used_films = {f_id for row in new_layout.id_table for f_id in row if f_id is not None}
        return new_layout
    
    def _on_search_click(self, event):
        if not self.table_model or not self.current_layout or not self.current_layout.used_films:
            QMessageBox.information(self, "Hledání", "Není možné hledat, protože tabulka není načtena, nebo vyplněna.")
            self.setFocus() 
            return
        self._original_mouse_press(event)