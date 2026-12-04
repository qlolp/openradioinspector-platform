"""Read the supervisor's selection in a process that owns no database locks."""
import json
from pathlib import Path
import runpy
import sys


def inspect(path):
    bridge = runpy.run_path(str(Path(__file__).with_name("runtime_bridge.py")))
    prefix = bridge["_ARCHIVE_POINTER"]
    marker_exists = (path.parent / ".ori-runtime" / "archive-location.json").exists()
    try:
        with path.open("rb") as source:
            pointer = source.read(len(prefix)) == prefix
        if not pointer and not marker_exists:
            return None
        selected = bridge["selected_archive_path"](path.parent, path)
        if selected == path:
            raise ValueError("Malformed archive relocation pointer")
        return {"detail_status": "relocated", "selected_database": str(selected)}
    except (OSError, ValueError, RuntimeError) as error:
        return {"detail_status": "relocation_unavailable", "error": str(error)}


if __name__ == "__main__":
    print(json.dumps(inspect(Path(sys.argv[1]))))
