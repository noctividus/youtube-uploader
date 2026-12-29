import os
import shutil
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, copy_metadata

root = Path(SPECPATH).parent
datas = [(str(root / "vmix_youtube_uploader" / "assets" / "app.ico"), "vmix_youtube_uploader/assets")]
datas += collect_data_files(
    "googleapiclient",
    includes=["discovery_cache/documents/youtube.v3.json", "discovery_cache/documents/drive.v3.json"],
)
datas += collect_data_files("faster_whisper", includes=["assets/*.onnx"])
datas += collect_data_files("onnxruntime")
datas += collect_data_files("ctranslate2")

binaries = []
binaries += collect_dynamic_libs("onnxruntime")
binaries += collect_dynamic_libs("ctranslate2")

# Bundle pip-installed NVIDIA cuBLAS / cuDNN / NVRTC DLLs preserving nvidia/<pkg>/bin layout.
nvidia_root = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
if nvidia_root.is_dir():
    for sub in sorted(nvidia_root.iterdir()):
        bin_dir = sub / "bin"
        if bin_dir.is_dir():
            for dll in sorted(bin_dir.glob("*.dll")):
                binaries.append((str(dll), f"nvidia/{sub.name}/bin"))

# Bundle ffmpeg.exe, ffprobe.exe, and their shared DLLs into ffmpeg/.
ffmpeg_bin = Path(os.environ.get("FFMPEG_BIN_DIR", r"C:\ffmpeg\bin"))
if not (ffmpeg_bin / "ffmpeg.exe").is_file():
    which_ff = shutil.which("ffmpeg")
    if which_ff:
        ffmpeg_bin = Path(which_ff).parent
if not (ffmpeg_bin / "ffmpeg.exe").is_file():
    raise RuntimeError(f"ffmpeg.exe not found in {ffmpeg_bin}; install ffmpeg or set FFMPEG_BIN_DIR.")
for exe_name in ("ffmpeg.exe", "ffprobe.exe"):
    exe_path = ffmpeg_bin / exe_name
    if exe_path.is_file():
        binaries.append((str(exe_path), "ffmpeg"))
for dll in sorted(ffmpeg_bin.glob("*.dll")):
    binaries.append((str(dll), "ffmpeg"))

datas += copy_metadata("vmix-youtube-uploader")
datas += collect_data_files("certifi")

for package in (
    "google-api-python-client", "google-auth-httplib2", "httplib2", "google-auth", "keyring",
    "faster-whisper", "ctranslate2", "onnxruntime", "huggingface-hub", "tokenizers",
):
    datas += copy_metadata(package)

a = Analysis(
    [str(root / "packaging" / "launcher.py")], pathex=[str(root)], datas=datas, binaries=binaries,
    hiddenimports=[
        "keyring.backends.Windows", "win32ctypes.pywin32",
        "googleapiclient.discovery_cache.documents",
        "faster_whisper", "ctranslate2", "onnxruntime", "numpy",
    "certifi", "vmix_youtube_uploader.updater",
    ],
    excludes=["tkinter", "pytest", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="vMixYouTubeUploader",
          console=False, debug=False, strip=False, upx=False,
          icon=str(root / "vmix_youtube_uploader" / "assets" / "app.ico"),
          version=str(root / "build" / "version-info.txt"))
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="vMixYouTubeUploader")
