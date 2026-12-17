# -*- coding: utf-8 -*-
"""kill-spaghetti: editor side. Runs INSIDE Unreal Editor through the unreal-engine MCP
(execute_python_code), one STAGE per call:

    p = r"<repo>/.claude/skills/kill-spaghetti/scripts/ue_graph.py"
    exec(compile(open(p, encoding="utf-8").read(), p, "exec"),
         {"__name__": "ks", "STAGE": "export", "BP_PATH": "/Game/.../BP_X", "GRAPH": "EventGraph"})

STAGE="export"          read-only. Writes Saved/kill-spaghetti/<BP>/<GRAPH>.t3d (the whole graph as T3D,
                        comments with their sizes included) and <GRAPH>.titles.json (real node titles and
                        pin display names). Feed the .t3d to bp_layout.py. Deleted nodes that are still in
                        memory (the undo history keeps them) are dropped from the T3D.
STAGE="apply"           PLAN=<path to plan.json from bp_layout.py --plan>. Refuses to run during PIE, refuses
                        a stale plan (a node is no longer where the plan saw it) unless FORCE=True, backs up
                        the current positions, moves the nodes with BlueprintService.set_node_position,
                        connects the short wires directly and deletes their reroutes (plan["unknots"]: the
                        wire src -> k1 -> .. -> dst becomes src -> dst; verified before the reroutes go, a wire
                        that does not plug directly keeps its reroutes), then
                        creates the copies of shared Self-Reference nodes / self getters (plan["copies"]:
                        create_node_by_key "NODE K2Node_Self" or add_get_variable_node, every call but the first
                        rewired to its own copy; a far argument of a function gets a getter of that argument
                        next to its consumer - a blank K2Node_VariableGet + configure_node VariableReference)
                        and the new reroutes (plan["knots"]: K2Node_Knot nodes, the wire
                        rewired through them), creates the new comments (create_node_by_key) and resizes /
                        renames / recolours / moves the existing ones in place (configure_node), verifies,
                        saves the Blueprint (SAVE=False to skip). A copy or reroute that does not wire up is
                        removed again and the original link restored.
STAGE="place_comments"  fallback only (a VibeUE without configure_node / comment creation): PLAN=<same plan>.
                        After the user pasted plan["comments_t3d"] (Ctrl+V): finds the new comment nodes by
                        text, moves them to the planned rectangle, deletes the comments they replace, saves.
STAGE="restore"         BACKUP=<backup json written by apply>. Deletes the reroutes and getter copies apply
                        created and plugs the wires back as they were, recreates the reroutes apply deleted on
                        short wires (at their old places, with NEW GUIDs), moves the nodes back, gives the
                        comments their old rectangle / text / colour, deletes the comments apply created, saves.

set_node_position / configure_node have no undo transaction: Ctrl+Z in the editor does NOT revert them.
Use STAGE="restore".
Every stage prints the dirty map packages before/after so an unexpected level save is visible.
"""
import json
import os
import re
import time

import unreal

BS = unreal.BlueprintService
_g = globals()
STAGE = _g.get("STAGE", "export")
BP_PATH = _g.get("BP_PATH", "")
GRAPH = _g.get("GRAPH", "EventGraph")
PLAN = _g.get("PLAN", "")
BACKUP = _g.get("BACKUP", "")
FORCE = bool(_g.get("FORCE", False))
SAVE = bool(_g.get("SAVE", True))
OUT_DIR = _g.get("OUT_DIR", "")


def _say(*a):
    print(" ".join(str(x) for x in a))


def _dirty_maps():
    try:
        return [p.get_name() for p in unreal.EditorLoadingAndSavingUtils.get_dirty_map_packages()]
    except Exception as e:  # noqa: BLE001
        return ["<unknown: %s>" % e]


def _pie_running():
    try:
        return unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_game_world() is not None
    except Exception:  # noqa: BLE001
        return False


def _asset_name(bp_path):
    return bp_path.rstrip("/").split("/")[-1].split(".")[0]


def _work_dir(bp_path):
    d = OUT_DIR or os.path.join(unreal.Paths.project_saved_dir(), "kill-spaghetti", _asset_name(bp_path))
    d = os.path.abspath(d)
    os.makedirs(d, exist_ok=True)
    return d


def _graph_object(bp_path, graph):
    name = _asset_name(bp_path)
    obj = unreal.find_object(None, "%s.%s:%s" % (bp_path, name, graph))
    if obj is None:
        unreal.EditorAssetLibrary.load_asset(bp_path)
        obj = unreal.find_object(None, "%s.%s:%s" % (bp_path, name, graph))
    return obj


def _graph_names(bp_path):
    names = ["EventGraph"]
    try:
        info = BS.get_blueprint_info(bp_path)
        names += [f.function_name for f in info.functions]
    except Exception:  # noqa: BLE001
        pass
    return names


def _positions(bp_path, graph):
    return {str(n.node_id): (int(round(n.pos_x)), int(round(n.pos_y)), str(n.node_type), str(n.node_title))
            for n in BS.get_nodes_in_graph(bp_path, graph)}


def _save(bp_path):
    if not SAVE:
        _say("SAVE=False: the Blueprint stays dirty. NOTE: VibeUE saves dirty packages before the next MCP call.")
        return None
    ok = unreal.EditorAssetLibrary.save_asset(bp_path, only_if_is_dirty=False)
    _say("save_asset:", ok, "" if ok else "(read-only? check it out in source control / someone else holds the lock)")
    return ok


def _precheck(bp_path, write):
    maps = _dirty_maps()
    _say("dirty maps before:", maps)
    if write and _pie_running():
        raise RuntimeError("PIE is running - stop Play In Editor first")
    if not unreal.EditorAssetLibrary.does_asset_exist(bp_path):
        raise RuntimeError("Blueprint not found: %s" % bp_path)
    return maps


def _postcheck(maps_before):
    after = _dirty_maps()
    _say("dirty maps after:", after)
    new = [m for m in after if m not in maps_before]
    if new:
        _say("WARNING: new dirty maps appeared:", new, "- do not let them be saved")


_NAME_RE = re.compile(r'\bName="([^"]+)"')


def _drop_ghosts(t3d, live_ids):
    """The T3D exporter writes every object whose outer is the graph, also nodes that were deleted but are still
    in memory (the undo history holds them). BlueprintService lists only the graph's real nodes: drop the node
    blocks (declaration and definition) whose NodeGuid it does not know. Returns the dropped titles."""
    # the exporter writes UTF-16 with a BOM when the graph has non-ASCII text and plain ASCII otherwise
    with open(t3d, "rb") as f:
        raw = f.read()
    enc = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
    lines = raw.decode(enc).splitlines(True)
    guid_of, depth, cur = {}, 0, None
    for ln in lines:
        s = ln.strip()
        if s.startswith("Begin Object"):
            depth += 1
            if depth == 2:
                m = _NAME_RE.search(s)
                cur = m.group(1) if m else None
        elif s.startswith("End Object"):
            if depth == 2:
                cur = None
            depth -= 1
        elif depth == 2 and cur and s.startswith("NodeGuid="):
            guid_of[cur] = s.split("=", 1)[1].strip().upper()
    ghosts = {name for name, guid in guid_of.items() if guid not in live_ids}
    if not ghosts:
        return []
    out, depth, skipping = [], 0, False
    for ln in lines:
        s = ln.strip()
        if s.startswith("Begin Object"):
            depth += 1
            if depth == 2 and not skipping:
                m = _NAME_RE.search(s)
                skipping = bool(m and m.group(1) in ghosts)
        if not skipping:
            out.append(ln)
        if s.startswith("End Object"):
            if depth == 2:
                skipping = False
            depth -= 1
    with open(t3d, "w", encoding=enc, newline="") as f:
        f.write("".join(out))
    return sorted(ghosts)


# ---------------------------------------------------------------------------
def stage_export():
    maps = _precheck(BP_PATH, write=False)
    graph = _graph_object(BP_PATH, GRAPH)
    if graph is None:
        raise RuntimeError("graph %r not found in %s; graphs: %s" % (GRAPH, BP_PATH, _graph_names(BP_PATH)))
    d = _work_dir(BP_PATH)
    t3d = os.path.join(d, "%s.t3d" % GRAPH)
    t0 = time.time()
    task = unreal.AssetExportTask()
    task.object = graph
    task.filename = t3d
    task.automated = True
    task.prompt = False
    task.replace_identical = True
    task.exporter = unreal.ObjectExporterT3D()
    if not unreal.Exporter.run_asset_export_task(task) or not os.path.exists(t3d):
        raise RuntimeError("T3D export failed for %s:%s" % (BP_PATH, GRAPH))
    titles = {}
    nodes = BS.get_nodes_in_graph(BP_PATH, GRAPH)
    ghosts = _drop_ghosts(t3d, {str(n.node_id).upper() for n in nodes})
    if ghosts:
        _say("dropped %d deleted node(s) still in memory from the T3D: %s" % (len(ghosts), ", ".join(ghosts[:10])))
    for n in nodes:
        nid = str(n.node_id)
        if "Comment" in str(n.node_type) or "Knot" in str(n.node_type):
            continue
        entry = {"title": str(n.node_title), "pins": {}}
        try:
            det = BS.get_node_details(BP_PATH, GRAPH, nid)
            if det:
                entry["title"] = str(det.full_title or n.node_title)
                for p in list(det.input_pins) + list(det.output_pins):
                    if str(p.display_name):
                        entry["pins"][str(p.pin_name)] = str(p.display_name)
        except Exception:  # noqa: BLE001
            pass
        titles[nid] = entry
    tj = os.path.join(d, "%s.titles.json" % GRAPH)
    with open(tj, "w", encoding="utf-8") as f:
        json.dump(titles, f, ensure_ascii=False, indent=0)
    _say("exported %d node(s) in %.2fs" % (len(nodes), time.time() - t0))
    _say("T3D:", t3d)
    _say("titles:", tj)
    _postcheck(maps)


def _load_plan():
    if not PLAN or not os.path.exists(PLAN):
        raise RuntimeError("PLAN file not found: %r" % PLAN)
    with open(PLAN, encoding="utf-8") as f:
        plan = json.load(f)
    bp = BP_PATH or plan.get("blueprint")
    graph = _g.get("GRAPH") or plan.get("graph") or "EventGraph"
    if plan.get("blueprint") and bp != plan["blueprint"]:
        raise RuntimeError("plan is for %s, not %s" % (plan["blueprint"], bp))
    return plan, bp, graph


def stage_apply():
    plan, bp, graph = _load_plan()
    maps = _precheck(bp, write=True)
    cur = _positions(bp, graph)
    moves = plan.get("moves", [])
    missing = [m for m in moves if m["id"] not in cur]
    stale = [m for m in moves if m["id"] in cur and list(cur[m["id"]][:2]) != list(m["from"])]
    if missing:
        raise RuntimeError("%d node(s) from the plan no longer exist (e.g. %s) - export again"
                           % (len(missing), missing[0]["title"]))
    if stale and not FORCE:
        s = stale[0]
        raise RuntimeError("%d node(s) moved since the export (e.g. %s: plan saw %s, now %s) - export and lay out "
                           "again, or pass FORCE=True" % (len(stale), s["title"], s["from"], list(cur[s["id"]][:2])))
    comments = plan.get("comments", [])
    gone = [c["text"] for c in comments if c.get("id") and c["id"] not in cur]
    if gone:
        raise RuntimeError("comment(s) from the plan no longer exist: %s - export again" % gone)
    copies = plan.get("copies", [])
    unknots = plan.get("unknots", [])
    need = {w[s] for w in plan.get("knots", []) for s in ("src", "dst")} | {c["of"] for c in copies} \
        | {t["dst"] for c in copies for t in c["targets"]} \
        | {u[s] for u in unknots for s in ("src", "dst")} | {k["id"] for u in unknots for k in u["knots"]}
    lost = sorted(need - {c["guid"] for c in copies} - set(cur))
    if lost:
        raise RuntimeError("%d node(s) the plan rewires no longer exist (e.g. %s) - export again" % (len(lost), lost[0]))
    d = _work_dir(bp)
    bdir = os.path.join(d, "backups")
    os.makedirs(bdir, exist_ok=True)
    backup = os.path.join(bdir, "%s_%s.json" % (graph, time.strftime("%Y%m%d_%H%M%S")))
    bak = {"blueprint": bp, "graph": graph,
           "nodes": [{"id": m["id"], "x": cur[m["id"]][0], "y": cur[m["id"]][1], "title": m["title"]}
                     for m in moves],
           "comments": [dict(c["old"], id=c["id"]) for c in comments if c.get("id") and c.get("old")],
           "created": []}
    _write_json(backup, bak)
    _say("backup:", backup)
    t0 = time.time()
    failed = []
    for m in moves:
        if not BS.set_node_position(bp, graph, m["id"], float(m["x"]), float(m["y"])):
            failed.append(m["title"])
    after = _positions(bp, graph)
    wrong = [m for m in moves if m["id"] in after and list(after[m["id"]][:2]) != [m["x"], m["y"]]]
    _say("moved %d node(s) in %.2fs; failed %d; mismatched %d"
         % (len(moves) - len(failed), time.time() - t0, len(failed), len(wrong)))
    if failed:
        _say("failed:", failed[:10])
    idmap = {}
    if unknots:                      # before the copies: a copy takes over the pin the direct wire has just been plugged to
        _apply_unknots(bp, graph, unknots, bak, cur)
        _write_json(backup, bak)
    if plan.get("copies"):
        _apply_copies(bp, graph, plan["copies"], bak, idmap)
        _write_json(backup, bak)
    if plan.get("knots"):
        _apply_knots(bp, graph, plan["knots"], bak, idmap)
        _write_json(backup, bak)
    if comments:
        _apply_comments(bp, graph, comments, bak)
        _write_json(backup, bak)
    _save(bp)
    _postcheck(maps)


def _norm(nid):
    return str(nid or "").replace("-", "").upper()


def _links(bp, graph):
    """Every wire of the graph as (src id, src pin, dst id, dst pin), ids normalised."""
    out = set()
    for c in BS.get_connections(bp, graph):
        out.add((_norm(c.source_node_id), str(c.source_pin_name), _norm(c.target_node_id), str(c.target_pin_name)))
    return out


def _pin(name):
    """A pin whose name is empty in the T3D (the exec input of Flip Flop) is called 'None' by get_connections."""
    return "None" if name in ("", None) else name


def _linked(links, a, ap, b, bp_):
    a, b, ap, bp_ = _norm(a), _norm(b), _pin(ap), _pin(bp_)
    return (a, ap, b, bp_) in links or (b, bp_, a, ap) in links


def _out_pin(bp, graph, nid, fallback):
    try:
        for p in BS.get_node_pins(bp, graph, nid):
            if not p.is_input and str(p.pin_type).lower() != "exec":
                return str(p.pin_name)
    except Exception:  # noqa: BLE001
        pass
    return fallback


def _kp(name, knot_pin):
    """A reroute's pins are None in a chain; a real pin may have an EMPTY name (the exec input of Flip Flop),
    which is not "no pin" - keep it as it is."""
    return knot_pin if name is None else name


def _apply_unknots(bp, graph, unknots, bak, cur):
    """Reroutes on short wires (bp_layout.py try_drop): nothing is in the way of the wire and it runs forward, so
    src.spin -> k1 -> ... -> kn -> dst.dpin becomes src.spin -> dst.dpin and the reroutes are deleted. The wire is
    first checked to really run through the planned reroutes (otherwise it is left alone), then plugged directly
    (an exec wire is unplugged at its source, a data wire at its target; the other wires of a multi-wire pin, the
    plan's "keep", are plugged back), and only after the direct link is verified the reroutes are deleted. A wire
    that does not plug directly gets its reroute chain back. The old reroute positions are kept in the backup:
    STAGE="restore" recreates them (with new GUIDs)."""
    bak.setdefault("unknots", [])
    done, problems = 0, []
    recs = []
    for w in unknots:
        src, dst, spin, dpin, exe = w["src"], w["dst"], w["spin"], w["dpin"], w["cat"] == "exec"
        ids = [k["id"] for k in w["knots"]]
        title = "%s -> %s" % (w["src_title"], w["dst_title"])
        chain = [(src, spin)] + [(k, None) for k in ids] + [(dst, dpin)]
        steps = [((a, _kp(ap, "OutputPin")), (b, _kp(bpn, "InputPin"))) for (a, ap), (b, bpn) in zip(chain, chain[1:])]
        if not all(_linked(_links(bp, graph), a, ap, b, bpn) for (a, ap), (b, bpn) in steps):
            problems.append("%s: the wire does not run through the planned reroutes, left alone" % title)
            continue
        keep = [(k["src"], k["spin"]) for k in w.get("keep", ())]
        if exe:
            BS.disconnect_pin(bp, graph, src, spin)
        else:
            BS.disconnect_pin(bp, graph, dst, dpin)
        BS.connect_nodes(bp, graph, src, spin, dst, dpin)
        for s, sp in keep:
            BS.connect_nodes(bp, graph, s, sp, dst, dpin)
        links = _links(bp, graph)
        if not _linked(links, src, spin, dst, dpin):
            problems.append("%s: direct wire did not plug, reroutes kept" % title)
            for (a, ap), (b, bpn) in steps:
                BS.connect_nodes(bp, graph, a, ap, b, bpn)
            for s, sp in keep:
                BS.connect_nodes(bp, graph, s, sp, dst, dpin)
            continue
        for s, sp in keep:                           # another wire of the same pin that did not come back
            if not _linked(links, s, sp, dst, dpin):
                problems.append("%s: other wire of %s.%s was lost" % (title, w["dst_title"], dpin))
        kept_pos = [dict(id=k["id"], x=cur[k["id"]][0] if k["id"] in cur else k["x"],
                         y=cur[k["id"]][1] if k["id"] in cur else k["y"]) for k in w["knots"]]
        gone = [BS.delete_node(bp, graph, kid) for kid in ids]
        if not all(gone):
            problems.append("%s: %d reroute(s) could not be deleted" % (title, gone.count(False)))
        rec = {"src": src, "spin": spin, "dst": dst, "dpin": dpin, "cat": w["cat"], "title": title,
               "src_title": w["src_title"], "dst_title": w["dst_title"], "keep": w.get("keep", []),
               "knots": kept_pos, "removed": all(gone)}
        bak["unknots"].append(rec)
        recs.append(rec)
        done += 1
    after, links = _positions(bp, graph), _links(bp, graph)
    left = [r["title"] for r in recs if any(k["id"] in after for k in r["knots"])]
    broken = [r["title"] for r in recs if not _linked(links, r["src"], r["spin"], r["dst"], r["dpin"])]
    _say("short wires: %d/%d connected directly, %d reroute(s) deleted"
         % (done, len(unknots), sum(len(r["knots"]) for r in recs if r["removed"])))
    if left:
        problems.append("reroutes still in the graph after delete: %s" % left)
    if broken:
        problems.append("direct wire gone after the reroutes were deleted: %s" % broken)
    if problems:
        _say("short wire problems:", problems)


def _quote(s):
    return str(s).replace("\\", "\\\\").replace('"', '\\"')


def _create_param_getter(bp, graph, c):
    """A getter of a function ARGUMENT (plan copy with "param": the entry node's pin is the original). add_get_variable_node
    only knows member variables of the Blueprint, so a blank K2Node_VariableGet is created and its VariableReference
    is set to (MemberScope="<function>",MemberName="<argument>") - what the editor writes for an argument getter
    (no MemberGuid, no bSelfContext); configure_node reconstructs the node, which makes its output pin. Returns the
    node id, or "" (the node is deleted again) when the output pin did not appear."""
    nid = str(BS.create_node_by_key(bp, graph, "NODE K2Node_VariableGet", float(c["x"]), float(c["y"])) or "")
    if not nid:
        return ""
    ref = '(MemberScope="%s",MemberName="%s")' % (_quote(c["param"]["scope"]), _quote(c["param"]["name"]))
    ok = False
    try:
        ok = bool(BS.configure_node(bp, graph, nid, "VariableReference", ref))
        ok = ok and any((not p.is_input) and str(p.pin_name) == c["pin"] for p in BS.get_node_pins(bp, graph, nid))
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        BS.delete_node(bp, graph, nid)
        return ""
    return nid


def _apply_copies(bp, graph, copies, bak, idmap):
    """Copies of shared sources: a Self-Reference or a self getter that feeds several calls gets one copy per call
    (bp_layout.py split_shared_getters). Each copy is a new Self-Reference node (create_node_by_key
    "NODE K2Node_Self") or a new getter of the same variable at its planned place; its targets (the consumer pins,
    or the input of the first old reroute of the wire) are unplugged from the original and plugged into the copy.
    A copy of a function argument ("param" in the plan, split_param_getters) is a getter of that argument
    (_create_param_getter); its original is the entry node's argument pin. A copy that does not wire up is deleted
    and the targets go back to the original."""
    bak.setdefault("copies", [])
    made, problems = 0, []
    for c in copies:
        if c.get("param"):
            nid = _create_param_getter(bp, graph, c)
        elif c.get("cls") == "K2Node_Self":
            nid = str(BS.create_node_by_key(bp, graph, "NODE K2Node_Self", float(c["x"]), float(c["y"])) or "")
        else:
            nid = str(BS.add_get_variable_node(bp, graph, c["var"], float(c["x"]), float(c["y"])) or "")
        if not nid:
            problems.append("%s: could not create the copy%s" % (
                c["title"], " (an argument getter; the wire to %s stays as the layout left it - run STAGE=\"restore\" "
                            "with the backup, or re-run the layout with --no-copies)"
                % ", ".join(t["dst_title"] for t in c["targets"]) if c.get("param") else ""))
            continue
        BS.set_node_position(bp, graph, nid, float(c["x"]), float(c["y"]))
        pin = _out_pin(bp, graph, nid, c["pin"])
        rec = {"id": nid, "of": c["of"], "pin": c["pin"], "title": c["title"], "targets": c["targets"]}
        bak["copies"].append(rec)
        before = _links(bp, graph)
        kept = []
        for t in c["targets"]:
            # disconnect_pin() unplugs EVERY wire of the pin: a pin that takes several wires (the self pin of a
            # call on several targets) keeps the others - they are plugged back after the copy
            keep = sorted((s, sp) for (s, sp, d, dp) in before
                          if d == _norm(t["dst"]) and dp == _pin(t["dpin"]) and (s, sp) != (_norm(c["of"]), c["pin"]))
            BS.disconnect_pin(bp, graph, t["dst"], t["dpin"])
            BS.connect_nodes(bp, graph, nid, pin, t["dst"], t["dpin"])
            for s, sp in keep:
                BS.connect_nodes(bp, graph, s, sp, t["dst"], t["dpin"])
                kept.append((s, sp, t))
        links = _links(bp, graph)
        for s, sp, t in kept:                        # a wire of the same pin that did not come back is a bug here
            if not _linked(links, s, sp, t["dst"], t["dpin"]):
                problems.append("%s: other wire of %s.%s was lost" % (c["title"], t["dst_title"], t["dpin"]))
        bad = [t["dst_title"] for t in c["targets"] if not _linked(links, nid, pin, t["dst"], t["dpin"])]
        if bad:
            problems.append("%s -> %s: not wired, copy removed" % (c["title"], ", ".join(bad)))
            BS.delete_node(bp, graph, nid)
            for t in c["targets"]:
                BS.connect_nodes(bp, graph, c["of"], c["pin"], t["dst"], t["dpin"])
            bak["copies"].remove(rec)
            continue
        for t in c["targets"]:      # an old reroute that was unplugged may have turned into a wildcard: reconstruct it
            try:
                if any("wildcard" in str(p.pin_type).lower() for p in BS.get_node_pins(bp, graph, t["dst"])):
                    BS.refresh_node(bp, graph, t["dst"], False)
            except Exception:  # noqa: BLE001
                pass
        idmap[c["guid"]] = nid
        made += 1
    _say("copies of Self / getters / argument getters: created %d/%d" % (made, len(copies)))
    if problems:
        _say("copy problems:", problems)


def _apply_knots(bp, graph, knots, bak, idmap):
    """New reroutes: per wire src.spin -> dst.dpin the planned knots are created and the wire is rerouted
    src -> k1 -> ... -> kn -> dst. An exec wire is unplugged at its source (an exec input may take several
    wires), a data wire at its target. A wire that does not reroute cleanly gets its knots deleted and the direct
    link back."""
    bak.setdefault("knots", [])
    done, problems = 0, []
    for w in knots:
        src, dst = idmap.get(w["src"], w["src"]), idmap.get(w["dst"], w["dst"])
        spin, dpin, exe = w["spin"], w["dpin"], w["cat"] == "exec"
        ids = []
        for k in w["knots"]:
            kid = str(BS.create_node_by_key(bp, graph, "NODE K2Node_Knot", float(k["x"]), float(k["y"])) or "")
            if not kid:
                break
            BS.set_node_position(bp, graph, kid, float(k["x"]), float(k["y"]))
            ids.append(kid)
        rec = {"src": src, "spin": spin, "dst": dst, "dpin": dpin, "cat": w["cat"], "created": ids,
               "title": "%s -> %s" % (w["src_title"], w["dst_title"])}
        bak["knots"].append(rec)
        if len(ids) != len(w["knots"]):
            problems.append("%s: create_node_by_key failed" % rec["title"])
            for kid in ids:
                BS.delete_node(bp, graph, kid)
            rec["created"] = []
            continue
        # disconnect_pin() unplugs every wire of the pin: the other wires of a multi-wire pin (the plan lists them
        # in "keep") are plugged back
        keep = [(idmap.get(k["src"], k["src"]), k["spin"]) for k in w.get("keep", ())]
        if exe:
            BS.disconnect_pin(bp, graph, src, spin)
        else:
            BS.disconnect_pin(bp, graph, dst, dpin)
        chain = [(src, spin)] + [(kid, None) for kid in ids] + [(dst, dpin)]
        # a reroute's pins are None in the chain; a real pin may have an EMPTY name (the exec input of Flip Flop),
        # which is not "no pin" - keep it as it is
        def _pn(name, knot_pin):
            return knot_pin if name is None else name

        for (a, ap), (b, bpn) in zip(chain, chain[1:]):
            BS.connect_nodes(bp, graph, a, _pn(ap, "OutputPin"), b, _pn(bpn, "InputPin"))
        for s, sp in keep:
            BS.connect_nodes(bp, graph, s, sp, dst, dpin)
        links = _links(bp, graph)
        ok = all(_linked(links, a, _pn(ap, "OutputPin"), b, _pn(bpn, "InputPin"))
                 for (a, ap), (b, bpn) in zip(chain, chain[1:])) and not _linked(links, src, spin, dst, dpin)
        for s, sp in keep:                           # another wire of the same pin that did not come back
            if not _linked(links, s, sp, dst, dpin):
                problems.append("%s: other wire of %s.%s was lost" % (rec["title"], w["dst_title"], dpin))
        if ok:
            for kid in ids:      # a knot stays a wildcard if the link did not propagate its type: reconstruct it
                try:
                    if any("wildcard" in str(p.pin_type).lower() for p in BS.get_node_pins(bp, graph, kid)):
                        BS.refresh_node(bp, graph, kid, False)
                except Exception:  # noqa: BLE001
                    pass
            done += 1
            continue
        problems.append("%s: reroute did not wire up, direct link restored" % rec["title"])
        for kid in ids:
            BS.delete_node(bp, graph, kid)
        BS.connect_nodes(bp, graph, src, spin, dst, dpin)
        rec["created"] = []
    _say("reroutes: %d/%d wire(s) rerouted through %d new knot(s)"
         % (done, len(knots), sum(len(r["created"]) for r in bak["knots"])))
    if problems:
        _say("reroute problems:", problems)


def _write_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def _configure_comment(bp, graph, nid, want, old=None):
    """Give comment nid the rectangle / text / colour of want; only the fields that differ from old are set.
    Returns the list of fields configure_node refused."""
    bad = []
    old = old or {}
    for prop, key in (("NodeWidth", "w"), ("NodeHeight", "h"), ("NodeComment", "text"), ("CommentColor", "color"),
                      ("CommentDepth", "depth")):        # depth: an outer comment is drawn behind its inner ones
        if key not in want or (key in old and old[key] == want[key]) or (key == "depth" and not old
                                                                         and want[key] == -1):
            continue
        if not BS.configure_node(bp, graph, nid, prop, str(want[key])):
            bad.append(prop)
    if not BS.set_node_position(bp, graph, nid, float(want["x"]), float(want["y"])):
        bad.append("position")
    return bad


def _apply_comments(bp, graph, comments, bak):
    """New comments are created with create_node_by_key, existing ones are changed in place (keep their GUID)."""
    created, updated, problems = 0, 0, []
    for c in comments:
        nid = c.get("id")
        if nid:
            bad = _configure_comment(bp, graph, nid, c, c.get("old"))
            updated += 1
        else:
            nid = str(BS.create_node_by_key(bp, graph, "NODE EdGraphNode_Comment", float(c["x"]), float(c["y"])) or "")
            if not nid:
                problems.append("%s: create_node_by_key failed" % c["text"])
                continue
            bak["created"].append({"id": nid, "text": c["text"]})
            bad = _configure_comment(bp, graph, nid, c)
            created += 1
        if bad:
            problems.append("%s: %s refused" % (c["text"], ", ".join(bad)))
    after = _positions(bp, graph)
    for c in comments:
        hit = [v for v in after.values() if "Comment" in v[2] and v[3].strip() == c["text"].strip()
               and list(v[:2]) == [c["x"], c["y"]]]
        if not hit:
            problems.append("%s: not found at %d,%d after apply" % (c["text"], c["x"], c["y"]))
    _say("comments: created %d, updated %d" % (created, updated))
    if problems:
        _say("comment problems:", problems,
             "- fallback: bp_layout.py clip-comments + Ctrl+V + STAGE='place_comments'")


def stage_place_comments():
    plan, bp, graph = _load_plan()
    maps = _precheck(bp, write=True)
    known = set(plan.get("known_comment_ids", []))
    cur = _positions(bp, graph)
    fresh = {nid: v for nid, v in cur.items() if "Comment" in v[2] and nid not in known}
    placed, missing, deleted = 0, [], 0
    used = set()
    for c in plan.get("comments", []):
        want = c["text"].strip()
        cand = [nid for nid, v in fresh.items() if nid not in used and v[3].strip() == want]
        if not cand:
            missing.append(want)
            continue
        nid = cand[0]
        used.add(nid)
        if BS.set_node_position(bp, graph, nid, float(c["x"]), float(c["y"])):
            placed += 1
        if c.get("replace_id") and c["replace_id"] in cur:
            if BS.delete_node(bp, graph, c["replace_id"]):
                deleted += 1
    _say("placed %d pasted comment(s), deleted %d old one(s)" % (placed, deleted))
    if missing:
        _say("not found among freshly pasted comments:", missing, "- paste plan['comments_t3d'] into the graph first")
    extra = [v[3] for nid, v in fresh.items() if nid not in used]
    if extra:
        _say("other new comments in the graph (left alone):", extra[:10])
    _save(bp)
    _postcheck(maps)


def stage_restore():
    if not BACKUP or not os.path.exists(BACKUP):
        raise RuntimeError("BACKUP file not found: %r" % BACKUP)
    with open(BACKUP, encoding="utf-8") as f:
        b = json.load(f)
    bp, graph = b["blueprint"], b["graph"]
    maps = _precheck(bp, write=True)
    # new reroutes first (a rerouted wire may start at a getter copy), then the copies: delete what apply made and
    # plug the wires back as they were
    unk = 0
    for w in reversed(b.get("knots", [])):
        if not w.get("created"):
            continue
        for kid in w["created"]:
            BS.delete_node(bp, graph, kid)
        BS.connect_nodes(bp, graph, w["src"], w["spin"], w["dst"], w["dpin"])
        unk += 1
    unc = 0
    for c in reversed(b.get("copies", [])):
        BS.delete_node(bp, graph, c["id"])
        for t in c["targets"]:
            BS.connect_nodes(bp, graph, c["of"], c["pin"], t["dst"], t["dpin"])
        unc += 1
    # the reroutes of short wires apply deleted come back last (the wire is direct again once the copies are gone);
    # they are new nodes at the old places - the GUIDs of the old ones are gone for good
    ukn = [{"src": r["src"], "spin": r["spin"], "dst": r["dst"], "dpin": r["dpin"], "cat": r["cat"],
            "src_title": r["src_title"], "dst_title": r["dst_title"], "keep": r.get("keep", []),
            "knots": [{"x": k["x"], "y": k["y"]} for k in r["knots"]]}
           for r in reversed(b.get("unknots", [])) if r.get("removed")]
    if ukn:
        _apply_knots(bp, graph, ukn, {}, {})
    if unk or unc or ukn:
        _say("reroutes undone on %d wire(s), getter copies removed: %d, reroutes of short wires recreated on %d wire(s)"
             % (unk, unc, len(ukn)))
    ok = sum(1 for n in b["nodes"] if BS.set_node_position(bp, graph, n["id"], float(n["x"]), float(n["y"])))
    _say("restored %d/%d node position(s) from %s" % (ok, len(b["nodes"]), BACKUP))
    cur = _positions(bp, graph)
    back = [c for c in b.get("comments", []) if c["id"] in cur and not _configure_comment(bp, graph, c["id"], c)]
    dropped = [c for c in b.get("created", []) if c["id"] in cur and BS.delete_node(bp, graph, c["id"])]
    _say("comments: restored %d/%d, deleted %d/%d created by apply"
         % (len(back), len(b.get("comments", [])), len(dropped), len(b.get("created", []))))
    _save(bp)
    _postcheck(maps)


_STAGES = {"export": stage_export, "apply": stage_apply, "place_comments": stage_place_comments,
           "restore": stage_restore}
if STAGE not in _STAGES:
    raise RuntimeError("unknown STAGE %r, expected one of %s" % (STAGE, sorted(_STAGES)))
_STAGES[STAGE]()
