import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse, unquote
from PySide6.QtCore import QThread, Signal
from config import (GITHUB_OWNER, GITHUB_REPO, EXPECTED_INSTALLER_NAMES, EXPECTED_PUBLISHER, EXPECTED_SIGNER_THUMBPRINT)

ALLOWED_DOWNLOAD_HOSTS = { "github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
MAX_INSTALLER_BYTES = 500 * 1024 * 1024
_VERIFIED_ASSET_HASHES: dict[str, str] = {}

def is_allowed_installer_filename(
    filename: str,
    patterns: tuple[str, ...] | list[str] = EXPECTED_INSTALLER_NAMES,
    exact_version: str | None = None,
) -> bool:
    if not isinstance(filename, str) or not filename.strip():
        return False
    clean = filename.strip()
    if "/" in clean or "\\" in clean or not clean.lower().endswith(".exe"):
        return False
    for pat in patterns:
        if not isinstance(pat, str) or not pat.strip().lower().endswith(".exe"):
            continue
        raw_pat = pat.strip()
        if exact_version is not None:
            if clean == raw_pat.replace("{version}", exact_version):
                return True
        elif "{version}" in raw_pat:
            escaped = re.escape(raw_pat).replace(re.escape("{version}"), r"[0-9A-Za-z._-]+")
            if re.fullmatch(escaped, clean):
                return True
        elif clean == raw_pat:
            return True
    return False


def is_valid_github_asset_url(url: str, repo_owner: str = GITHUB_OWNER, repo_name: str = GITHUB_REPO) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urlparse(url.strip())
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return False
    expected_prefix = f"/{repo_owner}/{repo_name}/releases/download/"
    return parsed.hostname == "github.com" and parsed.path.startswith(expected_prefix) and parsed.path.lower().endswith(".exe")


def verify_installer_signature(
    file_path: str,
    expected_publisher: str | None = None,
    expected_thumbprint: str | None = None,
) -> None:
    if not isinstance(file_path, str) or not file_path.strip() or not os.path.isfile(file_path):
        raise ValueError("Instalační soubor nebyl nalezen.")
    if not file_path.lower().endswith(".exe"):
        raise ValueError("Stažený soubor nemá příponu .exe.")
    with open(file_path, "rb") as f:
        if f.read(2) != b"MZ":
            raise ValueError("Stažený soubor není platný spustitelný soubor Windows (PE).")

    raw_pub = EXPECTED_PUBLISHER if expected_publisher is None else expected_publisher
    raw_thumb = EXPECTED_SIGNER_THUMBPRINT if expected_thumbprint is None else expected_thumbprint
    publisher = (raw_pub or "").strip()
    clean_expected_thumb = re.sub(r"[^0-9A-Fa-f]", "", raw_thumb or "").upper()

    # Pokud v config.py není vyplněný vydavatel ani otisk, ověření certifikátu se přeskočí
    if not publisher and not clean_expected_thumb:
        return

    if os.name != "nt":
        raise RuntimeError("Ověření digitálního podpisu Authenticode je podporováno pouze ve Windows.")

    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    ps_exe = os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if not os.path.isfile(ps_exe):
        ps_exe = "powershell.exe"

    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        "$sig = Get-AuthenticodeSignature -LiteralPath $env:FILMANA_INSTALLER_PATH; "
        "$cert = $sig.SignerCertificate; "
        "$simple = if ($cert) { $cert.GetNameInfo([System.Security.Cryptography.X509Certificates.X509NameType]::SimpleName, $false) } else { '' }; "
        "[pscustomobject]@{ "
        "Status = [string]$sig.Status; "
        "Subject = if ($cert) { [string]$cert.Subject } else { '' }; "
        "SimpleName = [string]$simple; "
        "Thumbprint = if ($cert) { [string]$cert.Thumbprint } else { '' } "
        "} | ConvertTo-Json -Compress"
    )
    env = os.environ.copy()
    env["FILMANA_INSTALLER_PATH"] = os.path.abspath(file_path)
    proc = subprocess.run(
        [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise ValueError("Nepodařilo se ověřit digitální podpis instalátoru.")

    sig_info = json.loads(proc.stdout.strip())
    if not isinstance(sig_info, dict) or sig_info.get("Status") != "Valid":
        status_label = sig_info.get("Status") if isinstance(sig_info, dict) else "neznámý"
        raise ValueError(f"Digitální podpis instalátoru není platný (stav: {status_label}).")

    subject = str(sig_info.get("Subject") or "").strip()
    simple_name = str(sig_info.get("SimpleName") or "").strip()
    thumbprint = re.sub(r"[^0-9A-Fa-f]", "", str(sig_info.get("Thumbprint") or "")).upper()
    if not subject or not thumbprint:
        raise ValueError("Podpisový certifikát instalátoru neobsahuje kompletní identitu vydavatele.")

    if publisher:
        if publisher.upper().startswith("CN="):
            publisher_matches = subject.casefold() == publisher.casefold()
        else:
            publisher_matches = bool(simple_name) and simple_name.casefold() == publisher.casefold()
        if not publisher_matches:
            actual_label = simple_name or subject
            raise ValueError(f"Neshoda vydavatele instalátoru: očekáváno '{publisher}', podepsáno '{actual_label}'.")

    if clean_expected_thumb and thumbprint != clean_expected_thumb:
        raise ValueError("Otisk certifikátu instalátoru neodpovídá očekávanému podpisovému certifikátu.")

def _remove_old_installers() -> None:
    limit = time.time() - 24 * 60 * 60
    for folder in Path(tempfile.gettempdir()).glob("filmana_update_*"):
        try:
            if folder.is_dir() and folder.stat().st_mtime < limit:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass

class UpdateCheckerWorker(QThread):
    update_available = Signal(str, str, str)
    error_signal = Signal(str)

    def __init__(
        self,
        current_version: str,
        repo_owner: str,
        repo_name: str,
        expected_installer_names: tuple[str, ...] | list[str] = EXPECTED_INSTALLER_NAMES,
    ):
        super().__init__()
        self.current_version = current_version
        self.repo_owner = repo_owner
        self.repo_name = repo_name
        self.expected_installer_names = tuple(expected_installer_names)
        self.api_url = f"https://api.github.com/repos/{repo_owner}/{repo_name}/releases/latest"

    def _extract_asset_sha256(self, asset: dict) -> str:
        raw_digest = asset.get("digest")
        if raw_digest is None:
            return ""
        if not isinstance(raw_digest, str) or not raw_digest.lower().startswith("sha256:"):
            raise ValueError("GitHub Release obsahuje nepodporovaný formát kontrolního součtu (digest).")
        hex_part = raw_digest.split(":", 1)[1].strip().lower()
        if len(hex_part) != 64 or any(c not in "0123456789abcdef" for c in hex_part):
            raise ValueError("GitHub Release obsahuje neplatný SHA-256 otisk instalátoru.")
        return hex_part

    def run(self):
        _remove_old_installers()
        try:
            import requests
            from packaging import version
            response = requests.get(self.api_url, timeout=5)
            if response.status_code != 200:
                self.error_signal.emit("Nepodařilo se připojit k GitHubu.")
                return

            data = response.json()
            if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
                return

            latest_version = str(data.get("tag_name") or "").strip().lstrip("v")
            if not latest_version:
                return
            if version.parse(latest_version) <= version.parse(self.current_version):
                return

            assets = data.get("assets")
            if not isinstance(assets, list):
                return

            matched_assets = [
                asset
                for asset in assets
                if isinstance(asset, dict)
                and is_allowed_installer_filename(asset.get("name", ""), self.expected_installer_names, exact_version=latest_version)
            ]
            if not matched_assets:
                return
            if len(matched_assets) > 1:
                self.error_signal.emit("V GitHub Release bylo nalezeno více kolidujících instalačních souborů.")
                return

            chosen = matched_assets[0]
            download_url = str(chosen.get("browser_download_url") or "").strip()
            if not is_valid_github_asset_url(download_url, self.repo_owner, self.repo_name):
                self.error_signal.emit("Adresa instalačního souboru v GitHub Release není důvěryhodná.")
                return

            url_filename = unquote(urlparse(download_url).path.rsplit("/", 1)[-1])
            if url_filename != chosen.get("name", "").strip():
                self.error_signal.emit("Název souboru v URL neodpovídá očekávanému instalátoru.")
                return

            expected_sha256 = self._extract_asset_sha256(chosen)
            if expected_sha256:
                _VERIFIED_ASSET_HASHES[download_url] = expected_sha256
            else:
                _VERIFIED_ASSET_HASHES.pop(download_url, None)

            self.update_available.emit(
                latest_version,
                download_url,
                f"Je dostupná nová verze ({latest_version}). Chcete ji nainstalovat?",
            )
        except Exception as e:
            self.error_signal.emit(f"Chyba při kontrole aktualizace: {str(e)}")


class UpdateDownloadWorker(QThread):
    progress_signal = Signal(int)
    finished_signal = Signal(str)
    error_signal = Signal(str)

    def __init__(
        self,
        download_url: str,
        expected_sha256: str | None = None,
        expected_publisher: str = EXPECTED_PUBLISHER,
        expected_thumbprint: str = EXPECTED_SIGNER_THUMBPRINT,
        expected_installer_names: tuple[str, ...] | list[str] = EXPECTED_INSTALLER_NAMES,
    ):
        super().__init__()
        self.download_url = (download_url or "").strip()
        self.expected_sha256 = (
            _VERIFIED_ASSET_HASHES.get(self.download_url, "") if expected_sha256 is None else expected_sha256.strip().lower()
        )
        self.expected_publisher = expected_publisher
        self.expected_thumbprint = expected_thumbprint
        self.expected_installer_names = tuple(expected_installer_names)
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def _validate_target_filename(self) -> str:
        if not is_valid_github_asset_url(self.download_url):
            raise ValueError("Stahování aktualizace bylo zablokováno: neplatná nebo nezabezpečená URL adresa.")
        filename = unquote(urlparse(self.download_url).path.rsplit("/", 1)[-1])
        if not is_allowed_installer_filename(filename, self.expected_installer_names):
            raise ValueError(f"Neočekávaný název instalačního souboru: '{filename}'.")
        return filename

    def run(self):
        staging_dir: str | None = None
        try:
            import requests
            filename = self._validate_target_filename()
            staging_dir = tempfile.mkdtemp(prefix="filmana_update_")
            part_path = os.path.join(staging_dir, f"{filename}.part")
            file_path = os.path.join(staging_dir, filename)

            with requests.get(self.download_url, stream=True, timeout=15) as response:
                response.raise_for_status()
                final_parsed = urlparse(response.url)
                if final_parsed.scheme != "https" or final_parsed.hostname not in ALLOWED_DOWNLOAD_HOSTS:
                    raise ValueError("Přesměrování stahování vedlo mimo důvěryhodnou HTTPS doménu GitHubu.")

                try:
                    total_size = max(0, int(response.headers.get("content-length", 0)))
                except (ValueError, TypeError):
                    total_size = 0
                if total_size > MAX_INSTALLER_BYTES:
                    raise ValueError("Instalační soubor překračuje povolený velikostní limit.")

                hasher = hashlib.sha256()
                downloaded = 0
                last_progress = -1
                with open(part_path, "wb") as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        if self._is_cancelled:
                            break
                        if chunk:
                            downloaded += len(chunk)
                            if downloaded > MAX_INSTALLER_BYTES:
                                raise ValueError("Stahovaný soubor překročil povolený velikostní limit.")
                            f.write(chunk)
                            hasher.update(chunk)
                            if total_size > 0:
                                progress = min(100, int((downloaded / total_size) * 100))
                                if progress != last_progress:
                                    last_progress = progress
                                    self.progress_signal.emit(progress)
                    if not self._is_cancelled:
                        f.flush()
                        os.fsync(f.fileno())

            if self._is_cancelled:
                self._cleanup_staging(staging_dir)
                return
            if downloaded <= 0 or (total_size > 0 and downloaded != total_size):
                raise ValueError("Stahování instalátoru nebylo dokončeno kompletně.")
            if self.expected_sha256 and hasher.hexdigest().lower() != self.expected_sha256:
                raise ValueError("Kontrolní součet SHA-256 staženého instalátoru neodpovídá vydání na GitHubu.")

            os.replace(part_path, file_path)
            verify_installer_signature(file_path, self.expected_publisher, self.expected_thumbprint)

            if self._is_cancelled:
                self._cleanup_staging(staging_dir)
                return

            self.finished_signal.emit(file_path)
        except Exception as e:
            self._cleanup_staging(staging_dir)
            if not self._is_cancelled:
                self.error_signal.emit(f"Chyba při stahování nebo ověřování aktualizace: {str(e)}")

    def _cleanup_staging(self, staging_dir: str | None):
        if staging_dir and os.path.exists(staging_dir):
            shutil.rmtree(staging_dir, ignore_errors=True)
            
class InstallerVerifyWorker(QThread):
    verified_signal = Signal(str)
    error_signal = Signal(str)
    
    def __init__(self, file_path: str):
        super().__init__()
        self.file_path = file_path
        
    def run(self):
        try:
            verify_installer_signature(self.file_path)
            self.verified_signal.emit(self.file_path)
        except Exception as e:
            self.error_signal.emit(str(e))