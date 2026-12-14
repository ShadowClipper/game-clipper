"""Bootstrap inside GameClipper.pyz: unpack the app once per build, then start it."""
import os
import sys
import traceback
import zipfile
from pathlib import Path


def main():
    pyz = Path(sys.argv[0]).resolve()
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "GameClipper" / "app"
    stamp = base / ".build"
    with zipfile.ZipFile(pyz) as z:
        build = z.read("BUILD").decode()
        if not stamp.exists() or stamp.read_text() != build:
            base.mkdir(parents=True, exist_ok=True)
            for n in z.namelist():
                if n in ("__main__.py", "BUILD"):
                    continue
                try:
                    z.extract(n, base)
                except PermissionError:
                    pass            # file in use by an already-running copy
            stamp.write_text(build)
    sys.path.insert(0, str(base))
    os.chdir(base)
    import clipper
    clipper.main()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        err = traceback.format_exc()
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, "Game Clipper could not start:\n\n" + err[-1500:],
                                             "Game Clipper", 0x10)
        except Exception:
            print(err)
