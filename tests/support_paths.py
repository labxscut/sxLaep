"""Locate the model shipped with the copy of sxlaep under test."""

from pathlib import Path
from typing import Optional

import sxlaep


def bundled_ubj_path() -> Optional[Path]:
    path = Path(sxlaep.__file__).with_name("enzyme_xgb_model.ubj")
    return path if path.is_file() else None
