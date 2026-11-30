"""
core/module_naming.py

「一個 .py 檔案，在 Python 裡要用什麼名字 import」的共用邏輯。

架構圖功能需要它來判斷「這行 import 指向專案裡的哪個檔案」，
測試文件的 pytest 輸出需要它來寫出正確的 `from xxx import yyy`，
所以放在 core/ 讓各功能共用，而不是每個功能各抄一份。
"""

import os
from typing import Optional, Tuple


def dotted_name(relative_file_path: str) -> str:
    """'core/models.py' -> 'core.models'；'pkg/__init__.py' -> 'pkg'"""
    without_ext = os.path.splitext(relative_file_path.replace(os.sep, "/"))[0]
    parts = without_ext.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def find_package_root(file_path: str) -> Optional[str]:
    """
    如果這個檔案位在「正規的 package」裡（所在資料夾有 __init__.py），
    就一路往上走到「最上層那個 package 的上一層」，那裡才是 Python 真正的 import 根目錄。
    例如 repo/src/mypkg/x.py，import 時的寫法是 `import mypkg.x`，
    import 根目錄是 repo/src，而不是 repo。
    不在 package 裡的檔案（沒有 __init__.py）回傳 None。
    """
    directory = os.path.dirname(file_path)
    if not os.path.isfile(os.path.join(directory, "__init__.py")):
        return None
    while os.path.isfile(os.path.join(directory, "__init__.py")):
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent
    return directory


def import_location(file_path: str, analysis_root: str) -> Tuple[str, str]:
    """
    回傳 (import 根目錄, 這個檔案的模組名稱)。
    把「import 根目錄」放進 sys.path，就能用「模組名稱」import 這個檔案。
    不在 package 裡的檔案，以分析根目錄當作 import 根目錄。
    """
    package_root = find_package_root(file_path)
    base = package_root if package_root is not None else analysis_root
    return base, dotted_name(os.path.relpath(file_path, base))
