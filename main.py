import sys
from PySide6.QtWidgets import QApplication, QSplashScreen, QProgressBar
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtCore import Qt
import qdarktheme
from gui import MainWindow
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
    app.setStyleSheet(qdarktheme.load_stylesheet("dark"))
    splash = CustomSplashScreen(get_resource_path("img/splash_400.png"))
    splash.show()
    splash.update_progress(10)
    splash.update_progress(30)
    splash.update_progress(50)
    splash.update_progress(80)
    window = MainWindow()
    splash.update_progress(100)
    window.showMaximized()
    splash.finish(window)
    sys.exit(app.exec())

if __name__ == "__main__":
    main()