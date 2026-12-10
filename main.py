import sys
from PySide6.QtWidgets import QApplication, QSplashScreen, QProgressBar, QMessageBox
from PySide6.QtCore import QLockFile
from PySide6.QtGui import QIcon, QPixmap
from security import APP_DIR
from utils import get_resource_path

class CustomSplashScreen(QSplashScreen):
    def __init__(self, image_path):
        pixmap = QPixmap(image_path)
        super().__init__(pixmap)
        self.progress = QProgressBar(self)
        self.progress.setTextVisible(False)
        bar_height = 7
        self.progress.setGeometry(0, pixmap.height() - bar_height, pixmap.width(), bar_height)
        self.progress.setStyleSheet("""QProgressBar {border: 0px solid transparent; border-radius: 0px; background-color: rgba(255, 255, 255, 0.1);
                                    } QProgressBar::chunk {background-color: #F7B625; border-radius: 0px;}""")
        
    def update_progress(self, value):
        self.progress.setValue(value)
        QApplication.processEvents()

def main():
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(get_resource_path("img/filmana-layout-dark-tile.ico")))
    APP_DIR.mkdir(parents=True, exist_ok=True)
    instance_lock = QLockFile(str(APP_DIR / "filmana.lock"))
    instance_lock.setStaleLockTime(0)
    if not instance_lock.tryLock(100):
        QMessageBox.warning(None, "Aplikace již běží", "Filmana GRF je již spuštěn v jiném okně.\n" "Pro bezpečnost přenosů do CMS lze mít současně otevřenou jen jednu instanci aplikace.")
        sys.exit(0)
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
        splash.finish(window)
        exit_code = app.exec()
    finally:
        instance_lock.unlock()
        
    sys.exit(exit_code)

if __name__ == "__main__":
    main()