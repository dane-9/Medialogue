import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'resources', 'lib'))

from medialogue.menu import open_menu  # noqa: E402

open_menu()
