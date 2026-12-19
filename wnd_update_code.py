import os
import shutil
import time
from urllib.parse import urlparse

import requests
from PySide2.QtCore import QThread, Signal
from PySide2.QtWidgets import QDialog

import updater_core
from .file_download_module import download_bytes
from .utils import compare_versions
from . import update_image_rc  # noqa: F401
from .wnd_update import Ui_Form


OFFICIAL_WEBSITE_URL = "https://yt.soult.cn"
DOWNLOAD_CONNECT_TIMEOUT_SECONDS = 5
DOWNLOAD_READ_TIMEOUT_SECONDS = 20

MANUAL_UPDATE_FALLBACK_SUFFIX_HTML = (
    f'请点击重试或前往官网 <a href="{OFFICIAL_WEBSITE_URL}">yt.soult.cn</a> '
    f"手动覆盖安装（不用卸载，配置不会丢失）"
)


def extract_origin(url: str) -> str:
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    except Exception:
        pass
    return ""


def build_update_base_urls(primary_url: str = "", backup_url: str = ""):
    origins = [
        extract_origin(primary_url),
        extract_origin(backup_url),
        updater_core.PRIMARY_UPDATE_BASE_URL,
        updater_core.BACKUP_UPDATE_BASE_URL,
    ]
    return updater_core.normalize_base_urls(origins)


def build_backup_download_url(primary_url: str) -> str:
    if not primary_url:
        return ""
    try:
        parsed = urlparse(primary_url)
        if not parsed.path:
            return ""
        return f"{updater_core.BACKUP_UPDATE_BASE_URL.rstrip('/')}{parsed.path}"
    except Exception as e:
        print(f"构建备用下载链接失败: {e}")
        return ""


class ThdIncrementalUpdate(QThread):
    """增量更新后台线程：拉清单 → Ed25519 验签 → 本地差量对比 → 下载解压落暂存区 → 复检。

    全程不修改任何正式运行目录里的文件；若任意一步失败，原程序 100% 保持原样。
    """

    sig_progress = Signal(int, str)
    sig_ready = Signal(dict)
    sig_failed = Signal(str)

    def __init__(self, app_root: str, target_version: str, base_urls=None, parent=None):
        super().__init__(parent)
        self.app_root = os.path.abspath(app_root)
        self.target_version = str(target_version).strip()
        self.base_urls = updater_core.normalize_base_urls(base_urls)

    def run(self):
        session = requests.Session()
        staging_dir = updater_core.staging_dir_for_version(self.app_root, self.target_version)
        try:
            self.sig_progress.emit(5, "正在获取更新信息...")
            manifest_urls = updater_core.build_remote_urls(
                updater_core.manifest_remote_key(self.target_version),
                self.base_urls,
            )
            sig_urls = updater_core.build_remote_urls(
                updater_core.manifest_sig_remote_key(self.target_version),
                self.base_urls,
            )
            timeout = (DOWNLOAD_CONNECT_TIMEOUT_SECONDS, DOWNLOAD_READ_TIMEOUT_SECONDS)
            manifest_bytes = download_bytes(manifest_urls, timeout=timeout, retries=2, session=session)
            sig_bytes = download_bytes(sig_urls, timeout=timeout, retries=2, session=session)

            # 严格 Ed25519 验签（fail-closed）
            updater_core.verify_manifest_signature(manifest_bytes, sig_bytes)
            manifest = updater_core.parse_manifest_bytes(manifest_bytes)
            if manifest["version"] != self.target_version:
                raise updater_core.UpdateVerificationError(
                    f"清单版本不匹配: manifest={manifest['version']} expect={self.target_version}"
                )

            self.sig_progress.emit(10, "正在准备下载...")
            plan = updater_core.compute_update_plan(self.app_root, manifest)
            to_download = plan["to_download"]
            total_files = len(to_download)
            total_bytes = max(plan["total_download_bytes"], 1)

            # 准备安装目录内的隔离暂存区（继承安装目录白名单 + 同盘原子替换）
            if os.path.isdir(staging_dir):
                shutil.rmtree(staging_dir, ignore_errors=True)
            os.makedirs(staging_dir, exist_ok=True)

            with open(os.path.join(staging_dir, updater_core.MANIFEST_FILENAME), "wb") as f:
                f.write(manifest_bytes)
            with open(os.path.join(staging_dir, updater_core.MANIFEST_SIG_FILENAME), "wb") as f:
                f.write(sig_bytes)

            downloaded_bytes = 0
            last_emit_ts = 0.0
            relpaths = []

            for idx, (relpath, meta) in enumerate(to_download, 1):
                sha = meta["sha256"]
                obj_urls = updater_core.build_remote_urls(
                    updater_core.object_remote_key(sha),
                    self.base_urls,
                )

                def _on_chunk(n):
                    nonlocal downloaded_bytes, last_emit_ts
                    downloaded_bytes += n
                    now = time.time()
                    if now - last_emit_ts >= 0.12:
                        last_emit_ts = now
                        pct = min(92, 10 + int(downloaded_bytes * 82 / total_bytes))
                        self.sig_progress.emit(pct, "正在下载更新，请稍候...")

                zdata = download_bytes(
                    obj_urls,
                    timeout=timeout,
                    retries=3,
                    session=session,
                    chunk_cb=_on_chunk,
                )
                raw = updater_core.decompress_bytes(zdata)
                updater_core.write_staged_file(staging_dir, relpath, raw, sha)
                relpaths.append(relpath)

                pct = min(92, 10 + int(idx * 82 / max(total_files, 1)))
                self.sig_progress.emit(pct, "正在下载更新，请稍候...")

            # 交棒前最终存活与完整性复检（防杀软在下载瞬间秒删）
            self.sig_progress.emit(96, "正在完成更新准备...")
            updater_core.verify_staging_dir(staging_dir, relpaths)

            self.sig_progress.emit(100, "下载完成，正在停止任务并重启更新...")
            self.sig_ready.emit(
                {
                    "version": self.target_version,
                    "staging_dir": staging_dir,
                    "relpaths": relpaths,
                    "to_delete_count": len(plan["to_delete"]),
                    "unchanged_count": len(plan["unchanged"]),
                }
            )
        except Exception as e:
            shutil.rmtree(staging_dir, ignore_errors=True)
            updater_core._append_update_log(
                self.app_root, f"下载更新失败 version={self.target_version}: {e}"
            )
            if isinstance(e, requests.RequestException) or "下载失败" in str(e):
                user_msg = "网络下载失败"
            else:
                user_msg = "自动更新失败"
            self.sig_failed.emit(user_msg)
        finally:
            session.close()


class WndUpdateSoftware(QDialog, Ui_Form):
    sig_update_finish = Signal()       # 兼容旧信号名
    sig_update_ready = Signal(dict)    # 新信号：增量更新包已校验就绪，交由主窗口停任务并启动 launcher

    def __init__(self, parent=None, client_version="v0.1.0", app_root=None):
        super().__init__(parent)
        self.setupUi(self)
        self.setWindowTitle("软件更新")
        self.resize(600, 360)

        self.app_root = os.path.abspath(app_root or os.getcwd())
        self.client_version = client_version
        self.latest_version = ""
        self.force_update = False
        self.base_urls = [
            updater_core.PRIMARY_UPDATE_BASE_URL,
            updater_core.BACKUP_UPDATE_BASE_URL,
        ]
        self._update_thread = None

        self.btn_azgx.setFixedSize(120, 25)
        self.btn_tgbb.setFixedSize(80, 25)
        self.btn_ok.setFixedSize(80, 25)
        self.btn_azgx.setText("立即更新")

        self.btn_azgx.clicked.connect(self.install_update)
        self.btn_tgbb.clicked.connect(self.close)
        self.btn_ok.clicked.connect(self.close)

        self.progressBar.hide()
        self.progressBar.setValue(0)
        self.progressBar.setRange(0, 100)
        self.label_zt.hide()
        self.label_zt.setWordWrap(True)
        self.btn_ok.hide()
        self.btn_azgx.setEnabled(False)
        self.btn_tgbb.setEnabled(False)
        self.textEdit.setReadOnly(True)
        self.textEdit.setText("正在检查更新...")

        latest_version = "查询中..."
        self.label_2.setText(latest_version)
        self.label_bbh.setText(
            f"最新版本:{latest_version}    当前版本: {self.client_version}"
        )

    def on_resp_update(self, data: dict):
        if not data:
            self.label_2.setText("检查更新失败")
            self.label_bbh.setText(f"当前版本: {self.client_version}")
            self.textEdit.setPlainText("无法连接更新服务器，请稍后再试。")
            self.btn_azgx.hide()
            self.btn_tgbb.hide()
            self.btn_ok.show()
            return

        latest_version = str(data.get("latest_version") or "").strip()
        self.latest_version = latest_version
        self.label_bbh.setText(
            f"最新版本:{latest_version}    当前版本: {self.client_version}"
        )
        self.textEdit.setPlainText(data.get("update_info") or "")
        self.installer_download_url = data.get("installer_download_url") or ""
        self.backup_download_url = data.get("backup_download_url") or ""
        self.base_urls = build_update_base_urls(
            self.installer_download_url, self.backup_download_url
        )
        self.force_update = bool(data.get("force_update", False))

        if not latest_version or compare_versions(self.client_version, latest_version) >= 0:
            self.label_2.setText("你使用的是最新版本")
            self.btn_azgx.hide()
            self.btn_tgbb.hide()
            self.btn_ok.show()
            self.label_zt.hide()
            self.progressBar.hide()
            return

        self.btn_azgx.show()
        self.btn_azgx.setText("立即更新")
        self.btn_azgx.setEnabled(True)
        self.btn_ok.hide()
        if self.force_update:
            self.btn_tgbb.hide()
        else:
            self.btn_tgbb.show()
            self.btn_tgbb.setEnabled(True)

        self.label_2.setText("发现新版本")
        self.label_zt.show()
        self.label_zt.setText("点击「立即更新」将自动停止运行中的任务并完成更新。")
        if self.force_update:
            self.show()

    def install_update(self):
        if self._update_thread is not None and self._update_thread.isRunning():
            return
        if not self.latest_version:
            return

        self.progressBar.setValue(0)
        self.progressBar.show()
        self.label_zt.show()
        self.label_zt.setText("正在准备更新...")
        self.btn_azgx.setEnabled(False)
        self.btn_tgbb.setEnabled(False)

        thd = ThdIncrementalUpdate(
            app_root=self.app_root,
            target_version=self.latest_version,
            base_urls=self.base_urls,
            parent=self,
        )
        thd.sig_progress.connect(self._on_progress)
        thd.sig_ready.connect(self._on_ready)
        thd.sig_failed.connect(self._on_failed)
        self._update_thread = thd
        thd.start()

    def _on_progress(self, percent: int, info: str):
        self.progressBar.setValue(int(percent))
        self.label_zt.setText(str(info))

    def _on_ready(self, payload: dict):
        self.progressBar.setValue(100)
        self.label_zt.setText("下载完成，正在停止任务并重启更新...")
        self.sig_update_ready.emit(payload)

    def _on_failed(self, err_msg: str = ""):
        self.progressBar.hide()
        self.btn_azgx.setText("重试更新")
        self.btn_azgx.setEnabled(True)
        if not self.force_update:
            self.btn_tgbb.setEnabled(True)
        self.label_zt.show()
        prefix = (err_msg or "自动更新失败").strip()
        self.label_zt.setText(f"{prefix}，{MANUAL_UPDATE_FALLBACK_SUFFIX_HTML}")
