"""Keep the whole test session away from the user's real Mitsu data.

Before this file existed, any test that saved memory, skills or the profile
wrote into ``~/.local/share/mitsu``. Running the suite could therefore
overwrite real memory and real settings. Point every test at a throwaway
directory instead.
"""
import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mitsu-tests-"))
os.environ["MITSU_DATA_DIR"] = str(_TMP)
os.environ["MITSU_NO_NOTIFY"] = "1"
# Do not discover the developer's real ~/.config/opencode/skills during
# tests; individual tests point this at their own temp folder.
os.environ["MITSU_SKILLS_DIRS"] = str(_TMP / "no-skills")
