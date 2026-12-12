"""Resource conflicts in the ground ledger, including queued manual orders."""

import json


def resources(actions):
    keys = set()
    for a in actions:
        for k in ("assembly_id", "kit_id", "rfp_id", "node_id"):
            if a.get(k):
                keys.add((k, a[k]))
        if a.get("kind") == "repay_credit":
            keys.add(("company", "credit"))
    return keys


def actions(spec):
    return [a for step in spec["steps"] for a in step.get("actions", [])]


def conflicts(db, spec, exclude=None):
    wanted = resources(actions(spec))
    for row in db._fetchall(
        "SELECT mission_id,spec_json FROM missions WHERE status IN ('RUNNING','BLOCKED')"
    ):
        if row["mission_id"] != exclude and wanted & resources(
            actions(json.loads(row["spec_json"]))
        ):
            return True
    for row in db._fetchall(
        "SELECT mission_id,actions_json FROM action_directives WHERE status='PENDING'"
    ):
        if row["mission_id"] != exclude and wanted & resources(
            json.loads(row["actions_json"])
        ):
            return True
    return False
