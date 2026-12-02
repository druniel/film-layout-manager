import os
import requests
import tempfile
from packaging import version
from PySide6.QtCore import QThread, Signal

class UpdateCheckerWorker(QThread):
    update_available = Signal(str, str, str)
    no_update_signal = Signal()
    error_signal = Signal(str)
    
    def __init__(self, current_version, repo_owner, repo_name):
        super().__init__()
        self.current_version = current_version
        self.api_url = f"https://api.github.com/repos/{repo_owner}/{repo_name}/releases/latest"
        
    def run(self):
        try:
            response = requests.get(self.api_url, timeout = 5)
            
            if response.status_code == 200:
                data = response.json()
                latest_version = (data.get("tag_name") or "").lstrip("v")
                
                if not latest_version:
                    self.no_update_signal.emit()
                    return
                if version.parse(latest_version) > version.parse(self.current_version):
                    download_url = ""
                    for asset in (data.get("assets") or []):
                        if (asset.get("name") or "").endswith(".exe"):
                            download_url = asset.get("browser_download_url")
                            break
                    
                    if download_url:
                        self.update_available.emit(latest_version, download_url, f"Je dostupná nová verze ({latest_version}). Chcete ji nainstalovat?")
                    else:
                        self.no_update_signal.emit()
                else:
                    self.no_update_signal.emit()
            else:
                self.error_signal.emit(f"Nepodařilo se připojit k GitHubu.")
        except Exception as e:
            self.error_signal.emit(f"Chyba při kontrole aktualizace: {str(e)}")
            
class UpdateDownloadWorker(QThread):
    progress_signal = Signal(int)
    finished_signal = Signal(str)
    error_signal = Signal(str)
    
    def __init__(self, download_url):
        super().__init__()
        self.download_url = download_url
        self._is_cancelled = False
        
    def cancel(self):
        self._is_cancelled = True
        
    def run(self):
        file_path = None
        try:
            response = requests.get(self.download_url, stream = True, timeout = 10)
            response.raise_for_status()
            try:
                total_size = max(0, int(response.headers.get("content-length", 0)))
            except (ValueError, TypeError):
                total_size = 0
            temp_dir = tempfile.gettempdir()
            filename = self.download_url.split("?")[0].split("/")[-1]
            if not filename.endswith(".exe"):
                filename = "update_filmana.exe"
            file_path = os.path.join(temp_dir, filename)
            
            with open(file_path, "wb") as f:
                downloaded = 0
                for chunk in response.iter_content(chunk_size = 8192):
                    if self._is_cancelled: break
                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total_size > 0:
                            progress = min(100, int((downloaded / total_size) * 100))
                            self.progress_signal.emit(progress)
            
            if self._is_cancelled:
                self._remove_partial_file(file_path)
                return
            
            self.finished_signal.emit(file_path)
        except Exception as e:
            self._remove_partial_file(file_path)
            if not self._is_cancelled:
                self.error_signal.emit(f"Chyba při stahování aktualizace: {str(e)}")
                
    def _remove_partial_file(self, file_path):
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path) # odstraní soubor
            except OSError:
                pass