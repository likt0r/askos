"""What a fake notes of the Host when it is called, for a test that asks (scenario.json
"witness": a glob of JSON records, e.g. a test root's var/lib/agentbox/builds/*.json):
{file name: [status, step]} of each record at that moment, so a test sees what a Build's record
said while that program ran. Without "witness" nothing is noted.
"""
import glob
import json
import os


def seen(directory):
    """[status, step] of each record the witness glob names, by file name; None without one."""
    try:
        with open(os.path.join(directory, "scenario.json")) as f:
            pattern = json.load(f).get("witness")
    except (OSError, ValueError, AttributeError):
        return None
    if not pattern:
        return None
    out = {}
    for path in sorted(glob.glob(pattern)):
        try:
            with open(path) as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        out[os.path.basename(path)] = [rec.get("status"), rec.get("step")]
    return out
