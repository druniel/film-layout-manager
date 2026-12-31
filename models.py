from PySide6.QtCore import QAbstractTableModel, Qt
import unicodedata

def strip_accents(s: str) -> str: # Pomocná funkce pro odstranění diakritiky
    return "".join(c for c in unicodedata.normalize("NFD", str(s)) if unicodedata.category(c) != "Mn")

class FilmTableModel(QAbstractTableModel): # PŘEKLADATEL propojující surová data s vizuální tabulkou
    def __init__(self, data, headers):
        super().__init__()
        self._data = data
        self._headers = [str(h).replace(" ", "\n") for h in headers] # zalomení názvů katergorií na nové řádky jen jednou při vytvoření tabulky
        self.search_matrix = [[strip_accents(str(cell).lower()) if cell else "" for cell in row] for row in data] # vytvoření tabulky pro účely vyhledávání, větší rychlost než volání x funcí při každým stisku klávesy
        
    def rowCount(self, parent = None):
        if parent and parent.isValid():
            return 0
        return len(self._data)
    
    def columnCount(self,parent = None):
        if parent and parent.isValid():
            return 0
        return len(self._headers)
    
    def data(self, index, role: int = Qt.ItemDataRole.DisplayRole): # při volání funkce bez specifikování toho, co chci, automaticky předpokládá, že chci displayrole; tuhle metodu volá gui a ptá se na každou buňku co a jak vykreslit; index je objekt nesoucí mimojiné souřadnice a role je číslo konkrétního dotazu
        if not index.isValid(): # pokud se zeptá na souřadnice, který neexistují, vrátí se none a aplikace nespadne
            return None
        if role == Qt.ItemDataRole.DisplayRole: # jaký text v buňce zobrazit
            return self._data[index.row()][index.column()]
        if role == Qt.ItemDataRole.TextAlignmentRole: # jak text zarovnat
            return Qt.AlignmentFlag.AlignCenter
        return None # gui se ptá i na spoustu dalších otázek, třeba na pozadí apod., metoda odpoví none a gui použije výchozí systémové nastavení
    
    def headerData(self, section, orientation, role: int = Qt.ItemDataRole.DisplayRole): # section je číslo/index sloupce, orientation je osa a role opět dotaz/vlastnost vyjádřená číslem
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self._headers[section]
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignCenter
        return None
    
    def update_data(self, new_data):
        self.beginResetModel()
        self._data = new_data
        self.search_matrix = [[strip_accents(str(cell).lower()) if cell else "" for cell in row] for row in new_data]
        self.endResetModel()