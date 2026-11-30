# PyInstaller build recipe. Run build.bat to use it.
import site
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

# GPU library (cuBLAS) installed by pip under site-packages/nvidia.
# ctranslate2 4.9 does not use cuDNN, so it is deliberately not bundled.
binaries = []
for sp in map(Path, site.getsitepackages()):
    for dll in sp.glob("nvidia/*/bin/*.dll"):
        if "nvrtc" in dll.name:      # runtime compiler: tested, not needed (pip pulls it in as a dependency)
            continue
        binaries.append((str(dll), str(dll.parent.relative_to(sp))))
binaries += collect_dynamic_libs("ctranslate2")

datas = collect_data_files("faster_whisper") + [("icon.png", ".")]

a = Analysis(
    ["app.py"],
    binaries=binaries,
    datas=datas,
    # av (PyAV/ffmpeg) is only for decoding audio files; engine.py stubs it out.
    excludes=["tkinter", "av"],
)
# Drop Qt's 20 MB software-OpenGL fallback; the app does not use OpenGL.
a.binaries = [b for b in a.binaries if "opengl32sw" not in b[0].lower()]
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="LiveTranscriber",
    console=False,
    icon="icon.ico",
)
coll = COLLECT(exe, a.binaries, a.datas, name="LiveTranscriber")
