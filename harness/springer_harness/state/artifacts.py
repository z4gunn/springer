"""Artifacts in the run store, found by the type they declare and never by file name.
A name is whatever its author chose (BACKLOG-0001.json, prioritized-backlog-demo.json)."""

from pathlib import Path

from ..common import read_json

# path to (mtime, size, artifact type). The daemon looks on every tick and a long run
# holds over a thousand artifacts, so a file is parsed again only once it changes.
_types = {}


def of_type(root, artifact_type):
    """Every artifact of a type under a run store, as (path, document), in no order."""
    found = []
    for path in Path(root).glob("*/artifacts/*.json"):
        try:
            stat = path.stat()
        except OSError:
            continue
        stamp, known, doc = (stat.st_mtime_ns, stat.st_size), _types.get(path), None
        if known is None or known[0] != stamp:
            doc = read_json(path)
            known = _types[path] = (stamp, doc.get("artifact_type") if isinstance(doc, dict) else None)
        if known[1] != artifact_type:
            continue
        doc = doc if doc is not None else read_json(path)
        if isinstance(doc, dict) and doc.get("artifact_type") == artifact_type:
            found.append((path, doc))
    return found
