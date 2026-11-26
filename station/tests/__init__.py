"""
Tests for the station. Run them from the station folder:

    python3 -m unittest discover -s tests -t .

Nothing here touches real hardware, the network, or the station's real data in ~/.pillpal:
the line below points the station at an empty temporary folder before any of its code loads.
"""
import atexit
import os
import shutil
import tempfile

_folder = tempfile.mkdtemp(prefix="pillpal-tests-")
os.environ["PILLPAL_DATA"] = _folder
os.environ.pop("PILLPAL_CONFIG", None)
atexit.register(shutil.rmtree, _folder, True)
