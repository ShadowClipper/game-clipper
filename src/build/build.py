import struct, time, zipfile, io, os
from pathlib import Path
root = Path(__file__).resolve().parent.parent
b = io.BytesIO()
with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
    z.write(root / "build" / "__main__.py", "__main__.py")
    z.writestr("BUILD", time.strftime("%Y%m%d%H%M%S"))
    for f in ("clipper.py", "engine.py", "proc_audio.exe", "shadow_icon.ico"):
        z.write(root / f, f)
    for p in sorted((root / "lib").rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            z.write(p, p.relative_to(root).as_posix())
payload = b.getvalue()
(root / "build" / "GameClipper.pyz").write_bytes(payload)
exe = (root / "build" / "launcher.exe").read_bytes() + payload + b"GCPAYLD2" + struct.pack("<Q", len(payload))
out = root / "build" / "Game Clipper.exe"
out.write_bytes(exe)
print("pyz", len(payload), "exe", len(exe))
