import sys
from pathlib import Path
from types import ModuleType

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "service.medialogue" / "resources" / "lib"))
# Only exists inside Kodi. Nothing tested here calls it.
sys.modules.setdefault("xbmcvfs", ModuleType("xbmcvfs"))
