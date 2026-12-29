"""Changing things safely: preview, back up, write, read back, log, undo."""

import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

from .actions import ACTIONS
from .model import SECRET, Project
from .sysap import CALLS, ENV_FILE, FahError, check_args

LOG_FILE = ENV_FILE.with_name("freeathome-changes.jsonl")
BACKUP_MAX_AGE = timedelta(hours=26)  # the SysAP makes one every night
TESTED_FIRMWARE = "3.5.3"
SECRET_CALL = re.compile(r"user|credential|key|secure|token|certificate|migrationStart", re.I)
NAMED_TOOL = {"setParameter": "set_parameters", "setApplianceValues": "set_device",
              "setDatapoint": "switch", "setSysAPConfiguration": "set_settings"}


def _log(path, **entry):
    with Path(path).open("a") as f:
        f.write(json.dumps({"time": datetime.now().isoformat(timespec="seconds")} | entry,
                           ensure_ascii=False) + "\n")


def history(path=LOG_FILE):
    """Changes with an id, newest first. Older log entries have none."""
    out, path = {}, Path(path)
    for line in path.read_text().splitlines() if path.exists() else []:
        entry = json.loads(line)
        if entry.get("id"):
            out.setdefault(entry["id"], {}).update(entry)
    return list(out.values())[::-1]


def newest_backup(project):
    """The newest backup, refusing if it is too old to be a safety net."""
    newest = next(iter(project.backups()), None)
    oldest_ok = (datetime.now() - BACKUP_MAX_AGE).strftime("%Y%m%d%H%M")
    if newest is None or newest["date"] < oldest_ok:
        raise FahError(f"no backup from the last 26 hours (newest: {newest}), use create_backup")
    return newest["name"]


def mask(value):
    if isinstance(value, dict):
        return {k: "***" if SECRET.search(k) and v else mask(v) for k, v in value.items()}
    return value


def check_firmware(session):
    found = str(session.info.get("firmware"))
    if found != TESTED_FIRMWARE and session.cfg.firmware != found:
        raise FahError(f"the SysAP now runs firmware {found}, changes were tested with {TESTED_FIRMWARE}. "
                       f"Reading works. After a check set FAH_FIRMWARE={found} in {ENV_FILE}")


class Api:
    """What a plan may use while it runs."""

    def __init__(self, session):
        self.call, self.order = session.call, session.order
        self.session, self.result = session, {}

    def reload(self):
        return Project(self.session.get_all())


def execute(session, project, tool, args, apply, log=LOG_FILE, wait=1.5, tries=6, undoes=None):
    """Show what an action would do, or do it. project must be fresh from the same session."""
    project.installer = session.info.get("role") == "install"
    plan = ACTIONS[tool](project, **json.loads(json.dumps(args)))
    out = {"changes": plan.preview} | ({"notes": plan.notes} if plan.notes else {})
    if not plan.preview:
        return out | {"applied": False, "result": "nothing to change"}
    if not apply:
        return out | {"applied": False, "result": "preview only, repeat with apply=true"}
    check_firmware(session)
    backup = None if tool == "create_backup" else newest_backup(project)
    change = datetime.now().strftime("%m%d-%H%M%S-") + tool
    api = Api(session)
    _log(log, id=change, tool=tool, changes=plan.preview, backup=backup, undoes=undoes, state="started",
         installer=project.installer)
    try:
        plan.run(api)
    except FahError as e:
        _log(log, id=change, state=f"failed: {e}", undo=plan.undo(api.result))
        raise FahError(f"{e}. Part of the change may be done; undo id: {change}") from None
    wrong = []
    for _ in range(tries if plan.check else 0):
        time.sleep(wait)
        wrong = plan.check(api.reload(), api.result)
        if not wrong:
            break
    undo_with = plan.undo(api.result)
    _log(log, id=change, state=f"not as planned: {wrong}" if wrong else "done", undo=undo_with)
    if undoes:
        _log(log, id=undoes, undone_by=change)
    return out | {"applied": True, "change_id": change, "can_be_undone": bool(undo_with)} | (
        {"id": api.result["id"]} if api.result.get("id") else {}) | (
        {"not_as_planned": wrong} if wrong else {"verified": True} if plan.check
        else {"result": "accepted by the SysAP, effect not checked"})


def undo(session, project, change_id, apply, log=LOG_FILE, **kw):
    entry = next((e for e in history(log) if e["id"] == change_id), None)
    if entry is None:
        raise FahError(f"no change {change_id!r}, see history")
    if entry.get("undone_by"):
        raise FahError(f"already undone by {entry['undone_by']}")
    if not entry.get("undo"):
        raise FahError("this change has no undo; the backup from before is "
                       f"{entry.get('backup')!r}")
    return execute(session, project, entry["undo"]["tool"], entry["undo"]["args"], apply, log,
                   undoes=change_id, **kw)


def _config(project):
    return {v.get("name"): v.text or "" for v in project.root.iterfind("config/var")}


def run_change(session, project, method, args, log=LOG_FILE):
    """Any write or danger call. Reports which settings and sections differ afterwards."""
    check_args(method, args)
    if method in NAMED_TOOL:
        raise FahError(f"use the tool {NAMED_TOOL[method]}: the call itself checks nothing")
    check_firmware(session)
    backup = None if "createBackup" in method else newest_backup(project)
    shown = "***" if SECRET_CALL.search(method) else [mask(a) for a in args]
    _log(log, event="call", method=method, args=shown, backup=backup)
    result = session.call(method, *args)
    out = {"result": mask(result), "backup": backup}
    if result in (None, False, "") and CALLS[method]["returns"]:
        out["sysap_log"] = session.log_lines(r"\b(EE|WW)\b", seconds=5, limit=5)
    try:
        after = Project(session.get_all())
    except FahError as e:
        return out | {"after": f"could not read back: {e}"}
    old, new = _config(project), _config(after)
    out["settings_changed"] = {
        k: "***" if SECRET.search(k) else [old.get(k), new.get(k)]
        for k in sorted(old.keys() | new.keys()) if old.get(k) != new.get(k)}
    before, now = project.fingerprints(), after.fingerprints()
    out["sections_changed"] = sorted(k for k in before.keys() | now.keys()
                                     if before.get(k) != now.get(k))
    _log(log, event="done", method=method, settings_changed=out["settings_changed"])
    return out
