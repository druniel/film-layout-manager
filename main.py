import sys
from PySide6.QtWidgets import QApplication, QSplashScreen, QProgressBar, QMessageBox
from PySide6.QtCore import QLockFile
from PySide6.QtGui import QIcon, QPixmap
from security import APP_DIR
from utils import get_resource_path
from config import CURRENT_APP_VERSION
from app_log import setup_logging

class CustomSplashScreen(QSplashScreen):
    def __init__(self, image_path):
        pixmap = QPixmap(image_path) # qsplashscreen očekává objekt pixmap, ten načte obrázek ze zadané složky, vrátí samotný objekt obrázku a jako bonus i rozměry
        super().__init__(pixmap)
        self.progress = QProgressBar(self)
        self.progress.setTextVisible(False)
        bar_height = 7
        self.progress.setGeometry(0, pixmap.height() - bar_height, pixmap.width(), bar_height)
        self.progress.setStyleSheet("""QProgressBar {border: 0px solid transparent; border-radius: 0px; background-color: rgba(255, 255, 255, 0.1);
                                    } QProgressBar::chunk {background-color: #F7B625; border-radius: 0px;}""")
        
    def update_progress(self, value):
        self.progress.setValue(value)
        QApplication.processEvents() # okamžitě vyřídí událost překreslení progress baru

def main():
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(get_resource_path("img/filmana-layout-dark-tile.ico")))
    lock_path = APP_DIR / "filmana.lock"
    
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        QMessageBox.critical(None, "Chyba zámku aplikace", f"Nepodařilo se připravit složku pro soubor zámku:\n{lock_path}\n\nPříčina: {e}")
        sys.exit()
        
    instance_lock = QLockFile(str(lock_path)) # vytvoří objekt zámku aplikace
    instance_lock.setStaleLockTime(0) # vypne automatické uvolnění po pár sekundách, takže aplikace zůstane zamknutá po celou dobu běhu
    
    if not instance_lock.tryLock(100): # pokusí se aplikaci zamknout tím, že si do souboru zapíše údaje o běžícím procesu a dává 100 milisekund času na pokusy o zamčení než vrátí false
        lock_err = instance_lock.error()
        
        if lock_err == QLockFile.LockError.LockFailedError:
            QMessageBox.warning(None, "Aplikace již běží", "Filmana GRF je již spuštěn v jiném okně.\n" "Lze mít současně otevřenou jen jednu instanci aplikace.")
            sys.exit(0) # 0 znamená chtěné ukončení, exit vrací 0 i defaultně
        if lock_err == QLockFile.LockError.PermissionError:
            cause = "Nedostatečná oprávnění k zápisu souboru zámku."
        else:
            cause = f"Chyba souborového systému při vytváření souboru zámku (kód: {lock_err})."
        QMessageBox.critical(None, "Chyba zámku aplikace", f"Nepodařilo se vytvořit soubor zámku aplikace:\n{lock_path}\n\nPříčina: {cause}")
        sys.exit()
        
    setup_logging(CURRENT_APP_VERSION)
    
    try:
        splash = CustomSplashScreen(get_resource_path("img/splash_400.png"))
        splash.show()
        splash.update_progress(15)
        import qdarktheme
        app.setStyleSheet(qdarktheme.load_stylesheet("dark"))
        splash.update_progress(40)
        from gui import MainWindow
        splash.update_progress(75)
        window = MainWindow()
        splash.update_progress(100)
        window.showMaximized()
        splash.finish(window) # zajistí plynulé navázání splashe a mainwindow
        exit_code = app.exec() # spouští hlavní smyčku programu, která běží až do zavření
    finally:
        instance_lock.unlock()
        
    sys.exit(exit_code)

if __name__ == "__main__":
    main()