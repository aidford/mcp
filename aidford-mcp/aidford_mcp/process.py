"""Windowless helper compatibility across Core versions."""
import os,sys,subprocess
from pathlib import Path
def background_process_options():
    return {"creationflags":subprocess.CREATE_NO_WINDOW} if os.name=="nt" else {}
def background_python():
    if os.name=="nt":
        p=Path(sys.executable).with_name("pythonw.exe")
        if p.is_file():return str(p)
    return sys.executable
