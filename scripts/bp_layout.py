#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kill-spaghetti: tidy left-to-right layout for Unreal Engine Blueprint graphs.

Input (always T3D)
  * a whole-graph export written inside the editor by ue_graph.py STAGE="export" (+ .titles.json);
  * or what Ctrl+C puts on the clipboard in a Blueprint graph (--in FILE / --clip-in).

Work
  * estimates every node's size from its title, subtitle, pins and default-value widgets;
  * lays the scope out left to right: exec flow on straight rows, extra exec outputs
    (Branch False, Sequence Then 1...) on rows below, pure providers in columns right
    next to the pin they feed, long data wires on reroute lanes under the chain;
  * never overlaps nodes, snaps columns to the 16 px grid, anchors the chain where it was;
  * refits existing comment boxes, adds new ones for the whole chain or for fragments;
  * validates before/after (overlaps, backward flow, far providers, wires through nodes).

Output
  * T3D to paste back (--out-t3d / --clip-out);
  * a JSON plan for ue_graph.py STAGE="apply" (moves by NodeGuid + comments to create or change);
  * a JSON report and an SVG preview.

Standard library only, Python 3.8+. Run with: python -X utf8 -I bp_layout.py ...
"""
from __future__ import annotations

import argparse
import colorsys
import contextlib
import copy
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import uuid
import zlib
from collections import Counter, defaultdict

sys.setrecursionlimit(20000)

# ---------------------------------------------------------------------------
# Geometry of UE 5.6 graph nodes at zoom 1:1 (default Slate style).
# Calibrated on a test Blueprint: SetVisibility 235x170, CustomEvent 137x105,
# compact getter 128x37; pin rows and widths re-measured on a 1:1 screenshot of an interface event
# (event "From <Interface> ..." 196 wide, first pin row 57 below the top; SET 133, first row 26; getter pills 128-178,
# first row 18; AND / NOT 164; Branch 176, first row 41). Estimates err on the large side on purpose.
# ---------------------------------------------------------------------------
GRID = 16
CH_TITLE = 7.4        # px per char, node title
CH_SUB = 6.2          # px per char, subtitle ("Target is Scene Component")
CH_PIN = 6.4          # px per char, pin label
CH_VAR = 8.0          # px per char, variable name on a getter pill
HEADER = 28           # title bar with one line
HEADER_SUB = 15       # extra line for a subtitle (events "From BPI ...", calls "Target is ...")
HEADER_SET = 12       # the small "SET" bar of a variable set node
EVENT_ADJ = -5        # an event header without a subtitle is a bit shorter (exec pin 5 px higher)
ROW_FIRST = 14        # first pin row centre below the header
ROW = 31              # pin row pitch
BOTTOM = 20           # last row centre -> node bottom
EXPANDER = 22         # "advanced pins" arrow / "Add pin +" row
PIN_SIDE = 28         # pad + pin icon + gap on one side of a row
GUTTER = 24           # gap between the input and the output column
COMPACT_ROW = 27
PILL_H = 36           # getter pill height, its pins sit on the middle line
PILL_MIN_W = 128      # narrowest getter pill; a Self-Reference pill is exactly this wide (measured 128 in the editor)
PILL_PAD = 24         # getter pill: name width = PILL_PAD + CH_VAR * chars (measured 161 px for 17 chars, 165 for 18)
KNOT_W, KNOT_H = 32, 16

# Spacing rules (multiples of the grid where it matters)
GAP_EXEC = 96         # exec node -> next exec node (or its provider block)
GAP_DATA = 32         # N: provider right edge -> the left edge of the node it feeds is never less than this. Measured on
                      # a hand-tuned Self -> call pair: 29-30 px between the boxes (74 px between the pin centres: the
                      # pill's pin sits 25 px inside its edge, the call's 19 px), rounded up to two grid cells.
                      # 16 px left a Self that touched the call's pin; param_close warns below this
GAP_V = 24            # vertical gap between stacked nodes
GAP_ROW = 112         # between exec rows / separate roots
EXEC_CLEAR = 12       # providers keep this far below the exec wire
KNOT_LEAD = 32        # first reroute knot this far right of the source node
KNOT_TAIL = 80        # last reroute knot left edge this far left of the target node
KNOT_INLINE = 16      # old reroutes of a short Self / getter wire stand in a row on the pin line, this far apart
SHORT_WIRE = 480      # a forward wire whose pins are at most this far apart (x) goes direct: its old pass-through
                      # reroutes are deleted when nothing stands in the way (rule 5b)
MIN_DIRECT_DX = 16    # ... and the target pin is at least this far right of the source pin (a back wire needs reroutes)
DIRECT_DY = 320       # a short data wire may drop / rise this much; an exec wire only GRID (it would be an elbow)
PIN_CENTER = 16       # the pin icon's centre sits this far inside the node's edge (the wire starts there)
LOOP_LANE_GAP = 32    # loop-back wire: its reroutes stand this far above (below) the highest (lowest) node they pass
LANE_GAP = 20         # lane centre below the lowest blocker
LANE_PAD = 16         # runs on one level keep this far apart (each run is padded by it on both sides)
LANE_REUSE = 40       # a free level this close to a new lane candidate is taken instead (one level, no staircase)
LANE_REACH = 640      # a reroute lane stays within this many px above / below the wire's ends
MAX_GAP = 480         # linked nodes are not a kilometre apart: at most this much empty space before an exec node
                      # (from its nearest predecessor) and between a loose reroute and the node it still links to
WIRE_MARGIN = 6       # a wire closer than this to a node box counts as crossing it
COMMENT_PAD = (32, 64, 32, 32)   # left, top (title bar), right, bottom
PACK_GAP = 48         # between packed blocks (comment boxes, or chains with a comment-sized margin)
PACK_MIN_W = 3200     # packing shelf width: at least this ...
PACK_ASPECT = 2.0     # ... or wide enough for a block area about twice as wide as high
PACK_KEEP = 1.15      # blocks that already stand apart keep their places unless a repack is this much tighter
SVG_MAX_W = 2400      # preview is scaled down to this width (the viewBox keeps graph coordinates)
DOCK_GAP = COMMENT_PAD[3] + PACK_GAP + COMMENT_PAD[1]   # running logic bottom -> top of an unconnected chain under it
ROW_GROUP_GAP = COMMENT_PAD[1]       # extra room when a row below belongs to another comment fragment:
                                     # the lower frame's title bar must not reach the upper frame
COL_GROUP_GAP = KNOT_LEAD + KNOT_W + COMMENT_PAD[2]   # extra room right of a side path of another fragment
                                     # before a merge: its loop-back reroute and its frame stick out to the right
UNCONNECTED_TEXT = "не подключена"    # comment around an exec chain that never runs (no wire into its start)
UNCONNECTED_COLOR = "#ff2a2a"         # always red, whatever the topic

EVENT_CLASSES = {
    "K2Node_Event", "K2Node_CustomEvent", "K2Node_ComponentBoundEvent", "K2Node_ActorBoundEvent",
    "K2Node_InputAction", "K2Node_InputKey", "K2Node_InputAxisEvent", "K2Node_InputAxisKeyEvent",
    "K2Node_InputTouch", "K2Node_EnhancedInputAction", "K2Node_FunctionEntry",
}
ADD_PIN_CLASSES = {
    "K2Node_ExecutionSequence", "K2Node_MakeArray", "K2Node_MakeSet", "K2Node_MakeMap",
    "K2Node_MultiGate", "K2Node_SwitchInteger", "K2Node_SwitchString", "K2Node_SwitchName",
    "K2Node_FormatText", "K2Node_DoOnceMultiInput", "K2Node_Select",
}
COMPACT_CLASSES = {"K2Node_PromotableOperator", "K2Node_CommutativeAssociativeBinaryOperator",
                   "K2Node_GetArrayItem"}
COMPACT_LIBS = {"KismetMathLibrary", "KismetArrayLibrary", "BlueprintSetLibrary", "BlueprintMapLibrary",
                "KismetStringLibrary", "KismetTextLibrary"}
COMPACT_FUNC_RE = re.compile(
    r"^(Add|Subtract|Multiply|Divide|Percent|Less|Greater|LessEqual|GreaterEqual|EqualEqual|NotEqual"
    r"|Not|Negate|Conv|Array|Set|Map)_|^(Not_PreBool|BooleanAND|BooleanOR|BooleanXOR|BooleanNAND|BooleanNOR)$")
FUNC_STRIP_RE = re.compile(r"^(K2_|BP_|Receive)")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def snap_up(v):
    return int(math.ceil(v / GRID) * GRID)


def snap_down(v):
    return int(math.floor(v / GRID) * GRID)


def snap(v):
    return int(round(v / GRID) * GRID)


def new_guid():
    return uuid.uuid4().hex.upper()


def name_to_display(name, is_bool=False):
    """Approximation of FName::NameToDisplayString."""
    s = name or ""
    if is_bool and len(s) > 1 and s[0] == "b" and s[1].isupper():
        s = s[1:]
    out = []
    for i, ch in enumerate(s):
        if ch == "_":
            out.append(" ")
            continue
        if i > 0 and out and out[-1] != " ":
            prev = s[i - 1]
            nxt = s[i + 1] if i + 1 < len(s) else ""
            if ch.isupper() and (prev.islower() or prev.isdigit() or (prev.isupper() and nxt.islower())):
                out.append(" ")
            elif ch.isdigit() and prev.isalpha():
                out.append(" ")
        out.append(ch)
    r = re.sub(r"\s+", " ", "".join(out)).strip()
    return r[:1].upper() + r[1:]


def split_top(s):
    """Split on commas at nesting depth 0, respecting quotes and parentheses."""
    parts, buf, depth, quote, esc = [], [], 0, False, False
    for ch in s:
        if quote:
            buf.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                quote = False
            continue
        if ch == '"':
            quote = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf)
    if tail.strip():
        parts.append(tail)
    return parts


def parse_kv(s):
    d = {}
    for p in split_top(s):
        if "=" in p:
            k, v = p.split("=", 1)
            d[k.strip()] = v.strip()
    return d


def unquote(v):
    v = (v or "").strip()
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        return v[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return v


def text_value(v):
    """NSLOCTEXT("ns", "key", "Text") / INVTEXT("Text") / "Text" -> Text."""
    qs = re.findall(r'"((?:[^"\\]|\\.)*)"', v or "")
    return qs[-1] if qs else unquote(v)


def class_tail(path):
    """/Script/CoreUObject.Class'/Script/Engine.SceneComponent' -> SceneComponent; BP_X_C -> BP_X."""
    path = path or ""
    m = re.findall(r"'([^']+)'", path)
    p = (m[-1] if m else path).strip('"')
    if p in ("", "None"):
        return ""
    tail = re.split(r"[./:]", p)[-1]
    if tail.endswith("_C"):
        tail = tail[:-2]
    return tail


def member_field(v, field):
    m = re.search(field + r'="?([^",)]+)"?', v or "")
    return m.group(1) if m else ""


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
class Pin:
    __slots__ = ("key", "name", "label", "out", "cat", "subcat", "subobj", "container", "default",
                 "hidden", "advanced", "links", "line", "ignored")

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))
        if self.links is None:
            self.links = []


class Node:
    def __init__(self, key, cls):
        self.key = key
        self.cls = cls
        self.guid = ""
        self.title = ""
        self.subtitle = ""
        self.x = 0
        self.y = 0
        self.pins = []
        self.props = {}
        self.comment = None        # dict for EdGraphNode_Comment
        self.adv = None            # AdvancedPinDisplay: Hidden / Shown / None
        self.block = None          # T3D block index
        self.compact = False
        self.compact_title = ""
        self.event = False
        self.kind = ""             # exec | pure | knot | comment
        self.func_name = ""
        self.func_class = ""
        self.var_name = ""
        self.is_pure_hint = None
        self.w = 0
        self.h = 0
        self.pin_y = {}

    def pin(self, key):
        for p in self.pins:
            if p.key == key:
                return p
        return None

    def visible_pins(self):
        """Pins the editor draws. An advanced pin of a node whose advanced pins are collapsed is hidden - unless a
        wire is plugged into it: the editor always shows a linked pin (Enhanced Input 'Started' / 'Completed',
        advanced inputs of a call). Dropping those pins would hide the wire from the layout: the exec chain of an
        input action wired from 'Started' would fall apart into separate chains."""
        return [p for p in self.pins if not p.hidden and not (p.advanced and self.adv == "Hidden" and not p.links)]

    def label(self):
        return (self.title + (" / " + self.subtitle if self.subtitle else "")).strip()


class Edge:
    __slots__ = ("id", "src", "spin", "dst", "dpin", "cat", "knots")

    def __init__(self, eid, src, spin, dst, dpin, cat, knots=()):
        self.id = eid
        self.src, self.spin, self.dst, self.dpin, self.cat = src, spin, dst, dpin, cat
        self.knots = list(knots)


class Graph:
    def __init__(self, source):
        self.source = source           # "t3d" | "json"
        self.nodes = {}
        self.lines = []                # T3D lines
        self.blocks = []               # T3D (start, end) line indices
        self.blueprint = ""
        self.graph_name = ""
        self.raw = []                  # raw edges (through knots)
        self.logical = []              # edges with knots collapsed
        self.external_links = []       # links to nodes that are not in the input
        self.titles_applied = 0

    # -- building -----------------------------------------------------------
    def finalize(self):
        for n in self.nodes.values():
            classify(n)
            measure(n)
        seen = set()
        for n in self.nodes.values():
            for p in n.pins:
                for (ok, op) in p.links:
                    if ok not in self.nodes:
                        self.external_links.append((n.key, p.key, ok, op))
                        continue
                    if p.out:
                        tup = (n.key, p.key, ok, op)
                    else:
                        tup = (ok, op, n.key, p.key)
                    if tup in seen:
                        continue
                    seen.add(tup)
                    sp = self.nodes[tup[0]].pin(tup[1])
                    dp = self.nodes[tup[2]].pin(tup[3])
                    cat = (sp.cat if sp else None) or (dp.cat if dp else "") or ""
                    self.raw.append(Edge(len(self.raw), tup[0], tup[1], tup[2], tup[3], cat))
        self._collapse_knots()

    def _collapse_knots(self):
        out_map = defaultdict(list)
        for e in self.raw:
            out_map[(e.src, e.spin)].append(e)
        res = []
        for e in self.raw:
            if self.nodes[e.src].kind == "knot":
                continue
            stack = [(e, [])]
            while stack:
                cur, path = stack.pop()
                d = self.nodes[cur.dst]
                if d.kind == "knot":
                    if d.key in path:
                        continue
                    outs = [p for p in d.pins if p.out]
                    nxt = []
                    for op in outs:
                        nxt.extend(out_map.get((d.key, op.key), []))
                    for e2 in nxt:
                        stack.append((e2, path + [d.key]))
                else:
                    cat = e.cat if e.cat else cur.cat
                    res.append(Edge(len(res), e.src, e.spin, cur.dst, cur.dpin, cat, path))
        self.logical = res

    # -- queries ---------------------------------------------------------------
    def find(self, sel):
        """Resolve a selector: node key, NodeGuid, or title (exact, then substring, case-insensitive)."""
        s = sel.strip()
        if s in self.nodes:
            return [s]
        su = s.upper()
        hits = [k for k, n in self.nodes.items() if n.guid and n.guid.upper() == su]
        if hits:
            return hits
        low = s.lower()
        cands = [k for k, n in self.nodes.items() if n.kind != "comment"]
        hits = [k for k in cands if self.nodes[k].title.lower() == low]
        if hits:
            return hits
        hits = [k for k in cands if low in self.nodes[k].label().lower()]
        return hits

    def find_event(self, sel):
        """Resolve an --event / --group @ selector. Events, custom events and function entries win over any other
        exec node: a call 'Is Door Open' has the exact title the user typed, while the event is titled
        'Event Is Door Open'. Names compare without spaces, case and an 'Event' / 'Receive' / 'K2_' prefix,
        so 'IsDoorOpen', 'Is Door Open' and 'Event Is Door Open' all find the event."""
        s = sel.strip()
        direct = [k for k in self.find(s) if self.nodes[k].kind == "exec"]
        if direct and (s in self.nodes or (self.nodes[direct[0]].guid or "").upper() == s.upper()):
            return direct

        def norm(t):
            return re.sub(r"^(event|receive|k2)+", "", re.sub(r"[^0-9a-zа-яё]", "", t.lower()))
        want = norm(s)
        if not want:
            return direct
        evs = [k for k, n in self.nodes.items() if n.event and norm(n.title) == want]
        if not evs:
            evs = [k for k, n in self.nodes.items() if n.event and want in norm(n.label())]
        if len(evs) > 1:
            print("note: %r matches %d events (%s); using %r - pass its NodeGuid to pick another"
                  % (s, len(evs), ", ".join(self.nodes[k].label() for k in evs[:4]), self.nodes[evs[0]].label()))
        return evs or direct


# ---------------------------------------------------------------------------
# T3D parsing
# ---------------------------------------------------------------------------
BEGIN_RE = re.compile(r"^\s*Begin Object\b(.*)$")
END_RE = re.compile(r"^\s*End Object\s*$")
PIN_RE = re.compile(r"^\s*CustomProperties Pin \((.*)\)\s*$")


def _blocks_at(lines, lo, hi, want_depth):
    """(start, end) line pairs of Begin/End Object blocks at a nesting depth inside [lo, hi)."""
    res, depth, start = [], 0, None
    for i in range(lo, hi):
        ln = lines[i]
        if BEGIN_RE.match(ln):
            if depth == want_depth:
                start = i
            depth += 1
        elif END_RE.match(ln):
            depth -= 1
            if depth == want_depth and start is not None:
                res.append((start, i))
                start = None
    return res


def parse_t3d(text, titles=None):
    """Parse clipboard T3D (Ctrl+C in a graph) or a whole-graph export made by ue_graph.py.

    A graph export is one EdGraph block whose children are first declared (Class + Name, empty)
    and then defined (Name only, with properties); both halves are merged by name."""
    text = text.lstrip("﻿")
    g = Graph("t3d")
    g.lines = text.splitlines()
    top = _blocks_at(g.lines, 0, len(g.lines), 0)
    if len(top) == 1 and re.search(r"Class=/Script/Engine\.EdGraph\s", g.lines[top[0][0]] + " "):
        g.source = "graph"
        s0, e0 = top[0]
        m = re.search(r"'([^']+)'", g.lines[s0])
        if m:
            g.blueprint = m.group(1).split(":")[0].split(".")[0]
            g.graph_name = m.group(1).split(":")[-1]
        classes, defs = {}, {}
        for (s, e) in _blocks_at(g.lines, s0 + 1, e0, 0):
            head = g.lines[s]
            mname = re.search(r'Name="([^"]+)"', head)
            if not mname:
                continue
            mcls = re.search(r"Class=(\S+)", head) or re.search(r'ExportPath="([^\']+)\'', head)
            if mcls:
                classes[mname.group(1)] = mcls.group(1).split(".")[-1]
            if e - s > 1:
                defs[mname.group(1)] = (s, e)
        for name, (s, e) in defs.items():
            g.blocks.append((s, e))
            n = _parse_block(g, len(g.blocks) - 1, s, e, classes.get(name))
            if n is not None:
                g.nodes[n.key] = n
    else:
        g.blocks = top
        for bi, (s, e) in enumerate(g.blocks):
            n = _parse_block(g, bi, s, e)
            if n is not None:
                g.nodes[n.key] = n
    if titles:
        g.titles_applied = apply_titles(g, titles)
    g.finalize()
    return g


def _parse_block(g, bi, s, e, cls_hint=None):
    head = g.lines[s]
    mcls = re.search(r"Class=(\S+)", head)
    mname = re.search(r'Name="([^"]+)"', head)
    if not mname or not (mcls or cls_hint):
        return None
    cls = re.split(r"[.]", mcls.group(1))[-1] if mcls else cls_hint
    if cls == "EdGraph":
        return None
    n = Node(mname.group(1), cls)
    n.block = bi
    mexp = re.search(r'ExportPath="[^\']*\'([^\']+)\'"', head)
    if mexp and not g.blueprint:
        # /Game/.../BP_X.BP_X:EventGraph.K2Node_X_1
        full = mexp.group(1)
        obj = full.split(":")[0]
        g.blueprint = obj.split(".")[0]
        rest = full.split(":")[1] if ":" in full else ""
        g.graph_name = rest.split(".")[0] if rest else ""
    depth = 0
    for i in range(s + 1, e):
        ln = g.lines[i]
        if BEGIN_RE.match(ln):
            depth += 1
            continue
        if END_RE.match(ln):
            depth -= 1
            continue
        if depth:
            continue
        mp = PIN_RE.match(ln)
        if mp:
            n.pins.append(_parse_pin(mp.group(1), i))
            continue
        st = ln.strip()
        if st.startswith("CustomProperties"):
            continue
        if "=" in st:
            k, v = st.split("=", 1)
            n.props[k.strip()] = v.strip()
    n.guid = n.props.get("NodeGuid", "")
    n.x = int(float(n.props.get("NodePosX", "0")))
    n.y = int(float(n.props.get("NodePosY", "0")))
    n.adv = n.props.get("AdvancedPinDisplay")
    if cls == "EdGraphNode_Comment":
        n.comment = {
            "w": int(float(n.props.get("NodeWidth", "400"))),
            "h": int(float(n.props.get("NodeHeight", "100"))),
            "text": unquote(n.props.get("NodeComment", '""')),
            "color": n.props.get("CommentColor", ""),
            "depth": int(float(n.props.get("CommentDepth", "-1") or -1)),   # UE default -1; lower = drawn behind
        }
        n.title = n.comment["text"]
    else:
        _derive_title_t3d(n)
    return n


def _parse_pin(inner, line_idx):
    kv = parse_kv(inner)
    cat = unquote(kv.get("PinType.PinCategory", ""))
    name = unquote(kv.get("PinName", ""))
    friendly = text_value(kv["PinFriendlyName"]) if "PinFriendlyName" in kv else None
    links = []
    lt = kv.get("LinkedTo", "")
    if lt.startswith("(") and lt.endswith(")"):
        for item in lt[1:-1].split(","):
            item = item.strip()
            if item:
                parts = item.split()
                if len(parts) == 2:
                    links.append((parts[0], parts[1]))
    default = unquote(kv.get("DefaultValue", "")) or unquote(kv.get("DefaultObject", "")).replace("None", "")
    if not default and "DefaultTextValue" in kv:
        default = text_value(kv["DefaultTextValue"])
    p = Pin(key=kv.get("PinId", name), name=name, out=kv.get("Direction", "") == '"EGPD_Output"',
            cat=cat, subcat=unquote(kv.get("PinType.PinSubCategory", "")),
            subobj=unquote(kv.get("PinType.PinSubCategoryObject", "")),
            container=kv.get("PinType.ContainerType", "None"), default=default,
            hidden=kv.get("bHidden", "False") == "True", advanced=kv.get("bAdvancedView", "False") == "True",
            ignored=kv.get("bDefaultValueIsIgnored", "False") == "True", links=links, line=line_idx)
    p.label = _pin_label(p, friendly)
    return p


def _pin_label(p, friendly):
    if friendly is not None:
        return friendly
    if p.cat == "exec" and p.name in ("execute", "then", "exec"):
        return ""
    if p.name in ("self",):
        return "Target"
    if p.name in ("ReturnValue",):
        return "Return Value"
    if p.name in ("OutputPin", "InputPin", "Output_Get", "OutputDelegate"):
        return ""
    return name_to_display(p.name, p.cat == "bool")


def _derive_title_t3d(n):
    c, pr = n.cls, n.props
    n.event = c in EVENT_CLASSES
    self_pin = next((p for p in n.pins if p.name == "self"), None)
    if c == "K2Node_CustomEvent":
        n.title = unquote(pr.get("CustomFunctionName", '"Custom Event"'))
        n.subtitle = "Custom Event"
    elif c == "K2Node_Event":
        nm = member_field(pr.get("EventReference", ""), "MemberName") or unquote(pr.get("CustomFunctionName", ""))
        n.title = "Event " + re.sub(r"^(Receive|K2_)", "", nm)
    elif c == "K2Node_ComponentBoundEvent":
        d = unquote(pr.get("DelegatePropertyName", "")) or "Event"
        comp = unquote(pr.get("ComponentPropertyName", ""))
        n.title = name_to_display(d) + (" (" + comp + ")" if comp else "")
    elif c == "K2Node_FunctionEntry":
        n.title = member_field(pr.get("FunctionReference", ""), "MemberName") or "Function Entry"
    elif c == "K2Node_FunctionResult":
        n.title = "Return Node"
    elif c in ("K2Node_CallFunction", "K2Node_CallParentFunction", "K2Node_CallArrayFunction",
               "K2Node_CallFunctionOnMember", "K2Node_CallMaterialParameterCollectionFunction"):
        fr = pr.get("FunctionReference", "")
        n.func_name = member_field(fr, "MemberName")
        n.func_class = class_tail(member_field_raw(fr, "MemberParent"))
        n.title = name_to_display(FUNC_STRIP_RE.sub("", n.func_name)) or "Function"
        if c == "K2Node_CallParentFunction":
            n.title = "Parent: " + n.title
        if self_pin is not None and not self_pin.hidden:
            tgt = class_tail(self_pin.subobj) or n.func_class
            if tgt:
                n.subtitle = "Target is " + name_to_display(tgt)
    elif c in ("K2Node_VariableGet", "K2Node_VariableSet"):
        vr = pr.get("VariableReference", "")
        n.var_name = member_field(vr, "MemberName")
        if c == "K2Node_VariableSet":
            n.title = "SET"
        else:
            n.title = n.var_name
    elif c == "K2Node_IfThenElse":
        n.title = "Branch"
    elif c == "K2Node_ExecutionSequence":
        n.title = "Sequence"
    elif c == "K2Node_DynamicCast":
        n.title = "Cast To " + class_tail(pr.get("TargetType", ""))
    elif c == "K2Node_MacroInstance":
        mg = pr.get("MacroGraphReference", "")
        m = re.search(r":([A-Za-z0-9_]+)'", mg)
        n.title = name_to_display(m.group(1)) if m else "Macro"
    elif c == "K2Node_Self":
        n.title = "Self"
    elif c == "K2Node_Timeline":
        n.title = unquote(pr.get("TimelineName", '"Timeline"'))
    elif c in ("K2Node_MakeStruct", "K2Node_BreakStruct", "K2Node_SetFieldsInStruct"):
        verb = {"K2Node_MakeStruct": "Make ", "K2Node_BreakStruct": "Break "}.get(c, "Set members in ")
        n.title = verb + name_to_display(class_tail(pr.get("StructType", "")))
    elif c in ("K2Node_CallDelegate", "K2Node_AddDelegate", "K2Node_RemoveDelegate", "K2Node_ClearDelegate",
               "K2Node_AssignDelegate"):
        verb = {"K2Node_CallDelegate": "Call ", "K2Node_AddDelegate": "Bind Event to ",
                "K2Node_RemoveDelegate": "Unbind Event from ", "K2Node_ClearDelegate": "Unbind all Events from ",
                "K2Node_AssignDelegate": "Assign "}[c]
        n.title = verb + name_to_display(member_field(pr.get("DelegateReference", ""), "MemberName"))
    else:
        n.title = name_to_display(re.sub(r"^K2Node_", "", c))
    n.compact = is_compact(n)


def member_field_raw(v, field):
    m = re.search(field + r'="((?:[^"\\]|\\.)*)"', v or "")
    return m.group(1) if m else ""


def is_compact(n):
    if n.cls in COMPACT_CLASSES:
        fn = n.func_name or member_field(n.props.get("FunctionReference", ""), "MemberName")
        n.compact_title = "GET" if n.cls == "K2Node_GetArrayItem" else (compact_op_title(fn) if fn else "+")
        return True
    if n.cls == "K2Node_Self":
        n.compact_title = "self"
        return True
    if n.cls == "K2Node_VariableGet":
        # a pure getter is a pill with the variable name, also with a Target pin (a member of another object);
        # a validated / branch getter has exec pins and a normal title bar
        if not any(p.cat == "exec" for p in n.pins if not p.hidden):
            n.compact_title = ""
            return True
        return False
    if n.cls.startswith("K2Node_Call") and n.func_class in COMPACT_LIBS and COMPACT_FUNC_RE.search(n.func_name or ""):
        if any(p.cat == "exec" for p in n.pins if not p.hidden):
            return False
        nm = n.func_name
        if nm.startswith("Conv_"):
            n.compact_title = ""
        elif "_" in nm and nm.split("_")[0] in ("Array", "Set", "Map"):
            n.compact_title = nm.split("_", 1)[1].upper()
        else:
            n.compact_title = compact_op_title(nm)
        return True
    return False


COMPACT_OPS = (("Not_PreBool", "NOT"), ("BooleanAND", "AND"), ("BooleanOR", "OR"), ("BooleanXOR", "XOR"),
               ("BooleanNAND", "NAND"), ("BooleanNOR", "NOR"), ("EqualEqual", "=="), ("NotEqual", "!="),
               ("LessEqual", "<="), ("GreaterEqual", ">="), ("Less", "<"), ("Greater", ">"), ("Add", "+"),
               ("Subtract", "-"), ("Multiply", "x"), ("Divide", "/"), ("Percent", "%"), ("Negate", "-"),
               ("Not", "NOT"))


def compact_op_title(func_name):
    """The big text on a compact operator node (AND, NOT, ==, + ...): it sets the node width."""
    for prefix, title in COMPACT_OPS:
        if func_name == prefix or func_name.startswith(prefix + "_"):
            return title
    return "+"


# ---------------------------------------------------------------------------
# Real titles from the editor (ue_graph.py export writes <graph>.titles.json)
# ---------------------------------------------------------------------------
def apply_titles(g, data):
    """data: {NodeGuid: {"title": "Title\\nSubtitle", "pins": {PinName: DisplayName}}}.
    Editor titles honour UFUNCTION DisplayName metadata, so widths get more accurate."""
    by_guid = {n.guid.upper(): n for n in g.nodes.values() if n.guid}
    hit = 0
    for gid, info in data.items():
        n = by_guid.get(gid.upper())
        if n is None or n.cls in ("EdGraphNode_Comment", "K2Node_Knot"):
            continue
        hit += 1
        lines = [l.strip() for l in re.split(r"\r?\n|\\n", info.get("title") or "") if l.strip()]
        if lines and n.cls not in ("K2Node_VariableGet", "K2Node_VariableSet"):
            n.title = lines[0]
            n.subtitle = lines[1] if len(lines) > 1 else ""
        for p in n.pins:
            dn = (info.get("pins") or {}).get(p.name)
            if dn and p.cat != "exec" and p.name != "self" and not p.name.startswith(("OutputPin", "InputPin")):
                p.label = dn
    return hit


# ---------------------------------------------------------------------------
# Classification and size estimation
# ---------------------------------------------------------------------------
def classify(n):
    if n.comment is not None:
        n.kind = "comment"
    elif n.cls == "K2Node_Knot":
        n.kind = "knot"
    elif any(p.cat == "exec" for p in n.visible_pins()):
        n.kind = "exec"
    else:
        n.kind = "pure"


def widget_w(p):
    """Width of the inline default-value editor shown on an unlinked input pin."""
    if p.out or p.links or p.ignored or p.cat in ("exec", "wildcard", "delegate", "mcdelegate", ""):
        return 0
    if p.container not in (None, "None", ""):
        return 0
    if p.name == "self":
        return 30                      # light "self" hint
    c = p.cat
    if c == "bool":
        return 20
    if c in ("byte", "enum"):
        if p.subobj and p.subobj not in ("None", ""):
            return 120
        return max(40, 7 * len(p.default or "0") + 24)
    if c in ("int", "int64", "real", "float", "double"):
        return max(40, 7 * len(p.default or "0.0") + 24)
    if c in ("string", "name", "text"):
        return min(320, max(40, 7 * len(p.default or "") + 24))
    if c == "struct":
        t = class_tail(p.subobj).lower()
        if t in ("vector", "rotator"):
            return 180
        if t in ("vector2d", "intpoint"):
            return 120
        if t in ("linearcolor", "color"):
            return 70
        return 0
    if c in ("class", "softclass"):
        return 160
    if c in ("object", "softobject", "interface"):
        t = class_tail(p.subobj)
        if not t or t.endswith("Component") or "Actor" in t or t.startswith(("BP_", "B_", "Pawn", "Character")) \
                or "Controller" in t or t in ("Object", "Pawn", "Character", "PlayerController", "Widget", "UserWidget"):
            return 0
        return 160                    # asset picker
    return 0


def measure(n):
    n.pin_y = {}
    if n.kind == "comment":
        n.w, n.h = int(n.comment["w"]), int(n.comment["h"])
        return
    if n.kind == "knot":
        n.w, n.h = KNOT_W, KNOT_H
        for p in n.pins:
            n.pin_y[p.key] = KNOT_H // 2
        return
    vis = n.visible_pins()
    header_pins = [p for p in vis if p.out and p.cat == "delegate" and p.name == "OutputDelegate"]
    ins = [p for p in vis if not p.out]
    outs = [p for p in vis if p.out and p not in header_pins]
    in_w = max([PIN_SIDE + CH_PIN * len(p.label or "") + (widget_w(p) + 8 if widget_w(p) else 0) for p in ins] or [0])
    out_w = max([PIN_SIDE + CH_PIN * len(p.label or "") for p in outs] or [0])

    if n.compact:
        if n.cls == "K2Node_VariableGet":
            # a pill: name in the middle, pins on its middle line; a Target pin (member of another object) widens it
            target = any(not p.out for p in vis)
            n.w = int(max(PILL_MIN_W, PILL_PAD + CH_VAR * len(name_to_display(n.title) or n.title))
                      + (80 if target else 0))
            n.h = PILL_H
            for p in vis:
                n.pin_y[p.key] = PILL_H // 2
            return
        if n.cls == "K2Node_Self":
            n.w, n.h = PILL_MIN_W, PILL_H      # it was 80: the pill overlapped the pin of the call it was flush to
            for p in vis:
                n.pin_y[p.key] = PILL_H // 2
            return
        rows = max(len(ins), len(outs), 1)
        extra = 20 if n.cls in ADD_PIN_CLASSES | {"K2Node_PromotableOperator",
                                                    "K2Node_CommutativeAssociativeBinaryOperator"} else 0
        n.h = rows * COMPACT_ROW + 12 + extra
        wmax = max([widget_w(p) for p in ins] or [0])
        # the big operator text sets the width: AND / NOT measured ~160 px
        n.w = int(max(64, 104 + 18 * len(n.compact_title or "") + wmax))
        first = PILL_H // 2
        for i, p in enumerate(ins):
            n.pin_y[p.key] = first + i * COMPACT_ROW
        for i, p in enumerate(outs):
            n.pin_y[p.key] = (first + (max(len(ins), 1) - 1) * COMPACT_ROW // 2) if len(outs) == 1 \
                else first + i * COMPACT_ROW
        return

    header = header_h(n)
    first = header + ROW_FIRST
    for i, p in enumerate(ins):
        n.pin_y[p.key] = first + i * ROW
    for i, p in enumerate(outs):
        n.pin_y[p.key] = first + i * ROW
    for p in header_pins:
        n.pin_y[p.key] = header // 2
    rows = max(len(ins), len(outs))
    extra = 0
    if n.adv in ("Hidden", "Shown"):
        extra += EXPANDER
    if n.cls in ADD_PIN_CLASSES:
        extra += EXPANDER
    n.h = int(first + (rows - 1) * ROW + BOTTOM + extra) if rows else int(header + 16 + extra)
    # events: icon on the left, delegate square on the right - measured an interface event 196 px
    title_w = CH_TITLE * len(n.title) + (40 if n.event else 56)
    sub_w = CH_SUB * len(n.subtitle) + 40 if n.subtitle else 0
    body_w = in_w + out_w + (GUTTER if in_w and out_w else 8) + 8
    if n.cls == "K2Node_VariableSet":
        body_w += 14                   # the SET bar leaves a wider value column (measured 133 px)
    n.w = int(math.ceil(max(title_w, sub_w, body_w, 80)))


def header_h(n):
    """Title bar height of a full node: the first pin row sits ROW_FIRST below it."""
    if n.cls == "K2Node_VariableSet":
        return HEADER_SET
    return HEADER + (HEADER_SUB if n.subtitle else 0) + (EVENT_ADJ if n.event and not n.subtitle else 0)


# ---------------------------------------------------------------------------
# Wires
# ---------------------------------------------------------------------------
def wire_points(x0, y0, x1, y1, n=None):
    """Sample the spline UE draws between two pins (FConnectionDrawingPolicy defaults)."""
    dx, dy = x1 - x0, y1 - y0
    if dx >= 0:
        t = min(abs(dx), 1000) + min(abs(dy), 1000)
    else:
        t = 3 * min(abs(dx), 200) + 1.5 * min(abs(dy), 200)
    c0x, c1x = x0 + t / 3.0, x1 - t / 3.0
    length = math.hypot(dx, dy) + t
    n = n or max(12, int(length / 12))
    pts = []
    for i in range(n + 1):
        u = i / float(n)
        a, b, c, d = (1 - u) ** 3, 3 * (1 - u) ** 2 * u, 3 * (1 - u) * u ** 2, u ** 3
        pts.append((a * x0 + b * c0x + c * c1x + d * x1, a * y0 + b * y0 + c * y1 + d * y1))
    return pts


def svg_wire(x0, y0, x1, y1):
    dx, dy = x1 - x0, y1 - y0
    if dx >= 0:
        t = min(abs(dx), 1000) + min(abs(dy), 1000)
    else:
        t = 3 * min(abs(dx), 200) + 1.5 * min(abs(dy), 200)
    return "M%.1f,%.1f C%.1f,%.1f %.1f,%.1f %.1f,%.1f" % (x0, y0, x0 + t / 3.0, y0, x1 - t / 3.0, y1, x1, y1)


# ---------------------------------------------------------------------------
# Positions view shared by layout and validation
# ---------------------------------------------------------------------------
class View:
    def __init__(self, g, pos=None):
        self.g = g
        self.pos = pos if pos is not None else {}

    def xy(self, k):
        if k in self.pos:
            return self.pos[k]
        n = self.g.nodes[k]
        return (n.x, n.y)

    def box(self, k):
        n = self.g.nodes[k]
        x, y = self.xy(k)
        return (x, y, x + n.w, y + n.h)

    def pin_abs(self, k, pin_key):
        n = self.g.nodes[k]
        x, y = self.xy(k)
        p = n.pin(pin_key)
        py = n.pin_y.get(pin_key)
        if py is None:
            py = min(n.h // 2, 24)
        if n.kind == "knot":
            return (x + KNOT_W / 2.0, y + py)
        if p is not None and p.out:
            return (x + n.w, y + py)
        return (x, y + py)

    def path_hits(self, points, obstacles, ignore):
        """Return the first obstacle a routed wire (list of pin points) passes through."""
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            pts = wire_points(x0, y0, x1, y1)
            lo_x, hi_x = min(x0, x1) - 400, max(x0, x1) + 400
            for k in obstacles:
                if k in ignore:
                    continue
                bx0, by0, bx1, by1 = self.box(k)
                if bx1 < lo_x or bx0 > hi_x:
                    continue
                bx0 += 2
                bx1 -= 2
                by0 -= WIRE_MARGIN
                by1 += WIRE_MARGIN
                for (px, py) in pts:
                    if bx0 < px < bx1 and by0 < py < by1:
                        return k
        return None


# ---------------------------------------------------------------------------
# Scope selection
# ---------------------------------------------------------------------------
def exec_reachable(g, roots):
    out = defaultdict(list)
    for e in g.logical:
        if e.cat == "exec":
            out[e.src].append(e.dst)
    seen, stack = set(), list(roots)
    while stack:
        k = stack.pop()
        if k in seen:
            continue
        seen.add(k)
        stack.extend(out.get(k, []))
    return seen


def add_providers(g, keys):
    """Add pure nodes feeding any node in keys (transitively) and knots on wires inside the set."""
    keys = set(keys)
    data_in = defaultdict(list)
    for e in g.logical:
        if e.cat != "exec":
            data_in[e.dst].append(e)
    stack = list(keys)
    while stack:
        k = stack.pop()
        for e in data_in.get(k, []):
            if g.nodes[e.src].kind == "pure" and e.src not in keys:
                keys.add(e.src)
                stack.append(e.src)
    for e in g.logical:
        if e.src in keys and e.dst in keys:
            keys.update(e.knots)
    return keys


def select_scope(g, args):
    keys = set()
    picked = False
    for ev in args.event or []:
        hits = g.find_event(ev)
        if not hits:
            raise SystemExit("no exec/event node matches --event %r" % ev)
        keys |= add_providers(g, exec_reachable(g, hits[:1]))
        picked = True
    for sel in args.nodes or []:
        for s in sel.split(","):
            if not s.strip():
                continue
            hits = g.find(s)
            if not hits:
                raise SystemExit("no node matches --nodes %r" % s)
            keys.update(hits[:1])
        picked = True
    for txt in args.inside_comment or []:
        cs = [k for k, n in g.nodes.items() if n.kind == "comment" and txt.lower() in n.title.lower()]
        if not cs:
            raise SystemExit("no comment matches --inside-comment %r" % txt)
        keys |= comment_members(g, View(g), cs[0])
        picked = True
    if picked and args.expand:
        keys = add_providers(g, exec_reachable(g, keys) | keys)
    if not picked:
        if g.source == "graph" and not args.all:
            raise SystemExit("whole-graph export: choose a scope with --event / --nodes / --inside-comment "
                             "(see the 'list' mode), or pass --all")
        keys = set(g.nodes)
    return {k for k in keys if g.nodes[k].kind != "comment"}


def comment_members(g, view, ck):
    c = g.nodes[ck]
    cx0, cy0 = view.xy(ck)
    cx1, cy1 = cx0 + c.w, cy0 + c.h
    res = set()
    for k, n in g.nodes.items():
        if k == ck:
            continue
        x0, y0, x1, y1 = view.box(k)
        if n.kind == "comment":
            if cx0 <= x0 and cy0 <= y0 and x1 <= cx1 and y1 <= cy1:
                res.add(k)
            continue
        mx, my = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        if cx0 <= mx <= cx1 and cy0 <= my <= cy1:
            res.add(k)
    return res


def scope_roots(g, scope):
    """Exec nodes of the scope with no exec input from inside the scope (events, entries, chain starts)."""
    has_in = set()
    for e in g.logical:
        if e.cat == "exec" and e.src in scope and e.dst in scope and e.src != e.dst:
            has_in.add(e.dst)
    roots = {k for k in scope if g.nodes[k].kind == "exec" and k not in has_in}
    return roots or set(scope)


def clean_chains(g, scope, issues):
    """Nodes of the scope's chains that have no error / warning: the layout leaves them where they are
    (a neat chain the user arranged by hand stays as is). A node shared with a dirty chain is not frozen."""
    bad = set()
    for lvl, _code, _msg, keys in issues:
        if lvl in ("error", "warn"):
            bad.update(keys)
    clean, dirty = set(), set()
    for r in scope_roots(g, scope):
        if g.nodes[r].kind != "exec":
            continue
        chain = add_providers(g, exec_reachable(g, [r])) & scope
        (dirty if chain & bad else clean).update(chain)
    loose = scope - clean - dirty                # pure islands, stray knots: frozen only if all is clean
    if not (loose & bad) and not dirty:
        clean |= loose
    clean -= dirty
    # reroutes on a wire between two clean chains (a shared getter, a cross call) move with them
    clean |= {kk for e in g.logical if e.src in clean and e.dst in clean for kk in e.knots if kk in scope}
    return clean


def exec_links(g):
    """(exec predecessors, data consumers) of every node, for chain_starts()."""
    back, fwd = defaultdict(set), defaultdict(set)
    for e in g.logical:
        if e.cat == "exec":
            if e.src != e.dst:
                back[e.dst].add(e.src)
        else:
            fwd[e.src].add(e.dst)
    return back, fwd


def chain_starts(g, keys, back, fwd):
    """Exec chain starts (no exec input) the keys run under; a pure node runs under its consumers."""
    execs, seen, stack = set(), set(), list(keys)
    while stack:
        k = stack.pop()
        if k in seen:
            continue
        seen.add(k)
        if g.nodes[k].kind == "exec":
            execs.add(k)
        else:
            stack.extend(fwd.get(k, ()))
    res, seen, stack = set(), set(), list(execs)
    while stack:
        k = stack.pop()
        if k in seen:
            continue
        seen.add(k)
        if not back.get(k):
            res.add(k)
        stack.extend(back.get(k, ()))
    return res


def unconnected_chains(g):
    """Exec chains that never run: they start at a node with an exec input but no exec wire into it (not an event,
    a function entry or another node without an exec input). Returns [(roots, nodes)], one item per group of such
    chains that run into each other: the exec nodes no running chain reaches, the pure nodes that feed only them
    and the reroutes on wires among them."""
    has_in = {e.dst for e in g.logical if e.cat == "exec" and e.src != e.dst}
    dead, live = [], []
    for k, n in g.nodes.items():
        if n.kind != "exec" or k in has_in:
            continue
        if not n.event and any(p.cat == "exec" and not p.out for p in n.visible_pins()):
            dead.append(k)
        else:
            live.append(k)
    if not dead:
        return []
    alive = exec_reachable(g, live)
    parts = [[{r}, exec_reachable(g, [r]) - alive] for r in dead]
    merged = True
    while merged:                      # chains that run into one node are one unconnected piece
        merged = False
        for i in range(len(parts)):
            for j in range(i + 1, len(parts)):
                if parts[i][1] & parts[j][1]:
                    parts[i][0] |= parts[j][0]
                    parts[i][1] |= parts[j][1]
                    del parts[j]
                    merged = True
                    break
            if merged:
                break
    res = [(rs, own_providers(g, ex)) for rs, ex in parts if ex]
    res.sort(key=lambda it: min((g.nodes[r].y, g.nodes[r].x) for r in it[0]))
    return res


def take_unconnected(g, view, scope, args):
    """Unconnected chains (unconnected_chains) that belong with the scope join it, so they get their own red
    comment and stand next to the scope's logic instead of under its comment: a chain already in the scope, one
    wired to an exec node of the scope (an event output feeding it), or one lying under a comment the scope owns.
    Returns (scope, [(roots, nodes)] of every unconnected chain in the new scope)."""
    if getattr(args, "no_unconnected", False):
        return scope, []
    chains = unconnected_chains(g)
    if not chains:
        return scope, []
    under = set()
    for ck, cls in classify_comments(g, view, scope).items():
        if cls == "owned":
            under |= comment_members(g, view, ck)
    taken, add = [], set()
    for rs, nodes in chains:
        logic = {k for k in nodes if g.nodes[k].kind in ("exec", "pure")}
        hit = bool(logic & scope) or bool(logic & under) or any(
            (e.src in logic and e.dst in scope and g.nodes[e.dst].kind == "exec")
            or (e.dst in logic and e.src in scope and g.nodes[e.src].kind == "exec") for e in g.logical)
        if hit:
            taken.append((rs, nodes))
            add |= nodes
    extra = add - scope
    if extra:
        scope = scope | add
        for e in g.logical:                    # reroutes on wires between the scope and the chain
            if e.src in scope and e.dst in scope:
                scope.update(e.knots)
    for rs, nodes in taken:
        logic = [k for k in nodes if g.nodes[k].kind in ("exec", "pure")]
        print("unconnected chain %s at %s (%d node(s), nothing runs it) - wrapped in a red %r comment%s"
              % (" / ".join(sorted(g.nodes[r].label() for r in rs)),
                 ", ".join("%d,%d" % (g.nodes[r].x, g.nodes[r].y) for r in sorted(rs)), len(logic), UNCONNECTED_TEXT,
                 ", taken into the scope" if nodes & extra else ""))
    return scope, taken


def classify_comments(g, view, scope):
    """How the layout treats every existing comment (view = positions before the layout):
    owned   - every node inside belongs to the scope, or holds a chain root of the scope and the rest only
              passes under the box (a tail of another chain that starts outside it, a stray reroute): refit it
              around the scope's nodes after the layout, the passers-by stay where they are;
    parent  - holds a chain root of the scope and also another chain's start, or more of the scope's own chains
              beyond the scope: grow it if needed;
    foreign - everything else: leave it as is and keep scope nodes out of its rectangle, because moving a
              comment in the editor drags every node inside it."""
    roots = scope_roots(g, scope)
    back, fwd = exec_links(g)
    own = None
    res = {}
    for k, n in g.nodes.items():
        if n.kind != "comment":
            continue
        mem = {m for m in comment_members(g, view, k) if g.nodes[m].kind != "comment"}
        ins = mem & scope
        if mem and ins == mem:
            res[k] = "owned"
        elif ins & roots:
            if own is None:
                own = chain_starts(g, [s for s in scope if g.nodes[s].kind in ("exec", "pure")], back, fwd)
            holds = False
            for m in mem - scope:
                if g.nodes[m].kind not in ("exec", "pure"):
                    continue
                rs = chain_starts(g, [m], back, fwd)
                if m in rs or rs & own:
                    holds = True
                    break
            res[k] = "parent" if holds else "owned"
        else:
            res[k] = "foreign"
    return res


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------
class Layout:
    def __init__(self, g, scope, opt):
        self.g = g
        self.scope = set(scope)
        self.o = opt
        # T3D for Ctrl+V: the paste snaps every node to the 16 px grid, so lay out on the grid from the start
        # (clearances and wire checks then see the final positions) instead of snapping afterwards
        self.grid = bool(getattr(opt, "grid", False))
        self.view = View(g, {})
        self.pos = self.view.pos
        self.order = []
        self.new_knots = []           # dicts: key, edge, pin type source
        self.edge_rewrites = []       # (edge, [knot keys]) for T3D relinking
        self.dropped = []             # wires that lost their old reroutes (drop_chain): the writers / the plan read it
        self.knot_use = knot_use(g)
        self.routed = set()
        self.notes = []
        self.lanes = []               # (x0, x1, y)
        self.data_in = defaultdict(list)
        self.data_out = defaultdict(list)
        self.exec_out = defaultdict(list)
        self.incoming = defaultdict(list)
        self.exec_preds = defaultdict(set)
        self.exec_succ = defaultdict(set)
        for e in g.logical:
            self.incoming[e.dst].append(e)
            if e.cat == "exec":
                self.exec_out[(e.src, e.spin)].append(e)
                if e.src != e.dst:
                    self.exec_preds[e.dst].add(e.src)
                    self.exec_succ[e.src].add(e.dst)
            else:
                self.data_in[e.dst].append(e)
                self.data_out[e.src].append(e)
        # reroute nodes that sit on no wire of the scope are never routed: keep them where they are (as
        # obstacles) instead of letting the layout put a node on top of them
        live = set()
        for e in g.logical:
            if e.src in self.scope or e.dst in self.scope:
                live.update(e.knots)
        loose = dangling_knots(g)
        self.dangling = []            # loose ends of a wire: placed next to what they link to (place_dangling)
        for k in sorted(kk for kk in self.scope if g.nodes[kk].kind == "knot" and kk not in live):
            self.scope.discard(k)
            if k in loose:
                self.dangling.append(k)
                continue
            on_any = any(k in e.knots for e in g.logical)
            self.notes.append(("info", "stray_knot", "reroute node at %d,%d %s - left in place%s"
                               % (g.nodes[k].x, g.nodes[k].y,
                                  "is on a wire outside the scope" if on_any else "connects nothing",
                                  "" if on_any else ", delete it"), [k]))
        self._reach = {}
        self.reserved = {}            # merge node -> (pred, exec pin) whose straight line is kept for it
        self.obstacle_keys = [k for k, n in g.nodes.items() if n.kind in ("exec", "pure")]
        self.frozen = set(getattr(opt, "frozen", None) or ())   # clean chains: moved only as a whole
        self.dead = set(getattr(opt, "unconnected_nodes", None) or ())   # unconnected chains (red comment)
        # the clean chains are the run's own too: a comment around one is not a foreign obstacle
        self.comment_class = classify_comments(g, View(g, {}), self.scope | self.frozen)
        self.foreign_boxes = [View(g, {}).box(k) for k, c in self.comment_class.items() if c == "foreign"]
        self.chains = []              # node keys of every place_chain() call, for the packing
        self.packed = []              # (label, dx, dy) of every block the packing moved
        self.pack_kept = 0            # blocks the packing found already packed and left in place
        # node -> the innermost comment fragment (--group / --comment / own comment) that holds it: rows of
        # different fragments keep room for both frames between them
        self.group_of = {}
        for gr in sorted(getattr(opt, "pack_groups", None) or (), key=lambda gr: -len(gr["members"])):
            for m in gr["members"]:
                self.group_of[m] = id(gr)

    # -- helpers ----------------------------------------------------------------
    def n(self, k):
        return self.g.nodes[k]

    def placed(self, k):
        return k in self.pos or (k not in self.scope)

    def set_pos(self, k, x, y):
        self.pos[k] = (self.gx(x), self.gx(y))
        self.order.append(k)

    def gx(self, v):
        """A coordinate as it will end up in the graph: on the 16 px grid in grid mode."""
        return snap(v) if self.grid else int(round(v))

    def lane_y(self, v):
        """In grid mode a lane runs through knot centres, so it sits half a knot below a grid line."""
        return snap(v - KNOT_H / 2.0) + KNOT_H // 2 if self.grid else v

    def bottom_since(self, idx):
        b = None
        for k in self.order[idx:]:
            y = self.pos[k][1] + self.n(k).h
            b = y if b is None else max(b, y)
        return b

    def exec_in_y(self, n):
        for p in n.visible_pins():
            if not p.out and p.cat == "exec":
                return n.pin_y.get(p.key, 0)
        return None

    def obstacles(self):
        return [k for k in self.obstacle_keys if k in self.pos or k not in self.scope]

    def reach(self, k):
        """Exec nodes reachable from k (used to tell loop-back wires from real merges)."""
        r = self._reach.get(k)
        if r is None:
            r, st = set(), list(self.exec_succ.get(k, ()))
            while st:
                x = st.pop()
                if x in r:
                    continue
                r.add(x)
                st.extend(self.exec_succ.get(x, ()))
            self._reach[k] = r
        return r

    def waiting_preds(self, c):
        """Exec predecessors of c in the scope that are not placed yet (loop-back wires excluded)."""
        return [p for p in self.exec_preds.get(c, ()) if p in self.scope and p not in self.pos
                and p not in self.reach(c)]

    def is_merge(self, c):
        """c has two or more exec inputs that are not loop-backs (one input is a plain row start, not a merge)."""
        rc = self.reach(c)
        return sum(1 for p in self.exec_preds.get(c, ()) if p in self.scope and p not in rc) >= 2

    def merge_left(self, c):
        """A node with several exec inputs goes to the right of all of them - and of everything that runs before
        it on their side paths (a loop body before its Completed wire): the logic after a merge never stands
        over or under work that runs earlier, so a comment on it cannot take that work in. Only a real merge:
        the row of a Sequence Then 1 / Branch False has one input and starts right behind its branch node (it
        goes below the work that stands to its right, never far to the right of it)."""
        if not self.is_merge(c):
            return None
        rc = self.reach(c)
        xs = []
        for p in self.exec_preds.get(c, ()):
            if p not in self.pos or p not in self.scope or p in rc:
                continue
            for q in [p] + [q for q in self.reach(p) if q != c and q not in rc]:
                if q in self.pos and q in self.scope:
                    gq = self.group_of.get(q)
                    extra = COL_GROUP_GAP if gq is not None and gq != self.group_of.get(c) else 0
                    xs.append(self.pos[q][0] + self.n(q).w + GAP_EXEC + extra)
        return max(xs) if xs else None

    # -- entry --------------------------------------------------------------------
    def run(self):
        g = self.g
        scope_exec = [k for k in self.scope if self.n(k).kind == "exec"]
        has_in = set()
        for e in g.logical:
            if e.cat == "exec" and e.src in self.scope and e.dst in self.scope and e.src != e.dst:
                has_in.add(e.dst)
        roots = [k for k in scope_exec if k not in has_in]
        roots.sort(key=lambda k: (0 if self.n(k).event else 1, self.n(k).y, self.n(k).x))
        remaining = sorted(scope_exec, key=lambda k: (self.n(k).y, self.n(k).x))
        # 1) every exec chain is laid out anchored at its own root's old position
        queue = list(roots)
        while True:
            while queue:
                r = queue.pop(0)
                if r not in self.pos:
                    self.place_chain(r)
            left = [k for k in remaining if k not in self.pos]
            if not left:
                break
            queue = left[:1]           # exec cycle without a root
        # 2) pure nodes that feed nothing placed yet (pure-only islands)
        while True:
            pure_left = [k for k in self.scope if self.n(k).kind == "pure" and k not in self.pos]
            if not pure_left:
                break
            consumers = defaultdict(int)
            for e in g.logical:
                if e.cat != "exec" and e.src in pure_left and e.dst in pure_left:
                    consumers[e.src] += 1
            sinks = [k for k in pure_left if consumers[k] == 0] or pure_left[:1]
            sinks.sort(key=lambda k: (self.n(k).y, self.n(k).x))
            self.place_chain(sinks[0])
        # 2a) a chain that takes a value from another chain stands to the right of it
        self.align_units()
        # 2a') an unconnected chain wired to the running logic stands right under it
        self.dock_unconnected()
        # 2b) blocks (chains with their comment boxes) next to each other like Tetris, not scattered
        if getattr(self.o, "pack", False):
            self.pack_units()
        # 2c) a comment box covers no node of another chain
        self.clear_comment_blocks()
        # 3) wires: reuse / add reroute knots where a wire would cross a node
        edges = [e for e in g.logical if (e.src in self.scope or e.dst in self.scope)
                 and self.placed(e.src) and self.placed(e.dst)]
        edges.sort(key=lambda e: (self.view.xy(e.dst)[0], self.view.xy(e.dst)[1]))
        for e in edges:
            self.route_edge(e)
        # knots of edges that were not routed stay where they were (outside the scope logic)
        self.settle_blocks()
        self.resolve_overlaps()
        if self.o.anchor == "bbox":
            self.anchor_bbox()
        self.place_dangling()
        return self.pos

    def place_dangling(self):
        """A reroute whose wire lost one end (the node there was deleted) lies on no wire of the logic, so routing
        never moves it: it would stay a screen away from the knot or node it still links to. It stands next to
        that neighbour instead, on the pin's height - left of an input it feeds, right of an output that feeds
        it - where the user sees the loose end and can delete it. A run of such knots is placed from the end that
        still touches the logic. The knot is not deleted (the iron rule)."""
        g = self.g
        todo = set(self.dangling)
        obst = [k for k, n in g.nodes.items() if n.kind in ("exec", "pure", "knot")]
        progress = True
        while todo and progress:
            progress = False
            for k in sorted(todo):
                n = self.n(k)
                links = [(p.out, ok, op) for p in n.pins for (ok, op) in p.links if ok in g.nodes]
                anchor = next(((out, ok, op) for (out, ok, op) in links if ok not in todo), None)
                if anchor is None:
                    continue
                out, ok, op = anchor
                px, py = self.view.pin_abs(ok, op)
                sign = -1 if out else 1          # its output feeds their input: it stands left of them
                x0 = px - GAP_EXEC - KNOT_W if out else px + GAP_EXEC
                y0 = py - KNOT_H / 2.0
                spot = None
                for dy in (0, -(KNOT_H + GAP_V), KNOT_H + GAP_V, -2 * (KNOT_H + GAP_V), 2 * (KNOT_H + GAP_V)):
                    for step in range(24):
                        x, y = self.gx(x0 + sign * step * 2 * GRID), self.gx(y0 + dy)
                        box = (x, y, x + KNOT_W, y + KNOT_H)
                        if not any(o != k and boxes_overlap(box, self.view.box(o), GAP_V) for o in obst):
                            spot = (x, y)
                            break
                    if spot:
                        break
                todo.discard(k)
                progress = True
                if spot is None:
                    self.notes.append(("info", "stray_knot", "reroute node at %d,%d is a loose end of a wire to %s "
                                       "and found no free place next to it - left in place, delete it"
                                       % (n.x, n.y, self.n(ok).label()), [k]))
                    continue
                self.pos[k] = spot
                self.order.append(k)
                self.scope.add(k)
                self.notes.append(("info", "loose_knot", "reroute node at %d,%d is a loose end of a wire (its other "
                                   "end was deleted, nothing flows through it): moved next to %s at %d,%d - delete "
                                   "it if the wire is not needed" % (n.x, n.y, self.n(ok).label(), spot[0], spot[1]),
                                   [k]))
        for k in sorted(todo):
            self.notes.append(("info", "stray_knot", "reroute node at %d,%d links only to other loose reroutes - "
                               "left in place, delete it" % (self.n(k).x, self.n(k).y), [k]))

    def place_chain(self, root):
        rn = self.n(root)
        start = len(self.order)
        self.chain_start = start
        self.place_block(root, None, None, snap(rn.y), root_x=snap(rn.x))
        keys = self.order[start:]
        self.chains.append(list(keys))
        dy = self.clear_chain(keys)
        if dy:
            self.notes.append(("info", "chain_shifted", "chain of %s moved %d px %s to clear other nodes/comments"
                               % (rn.label(), abs(dy), "down" if dy > 0 else "up"), [root]))

    def align_units(self):
        """Chains were placed independently, each at its root's old x. A chain that takes a value from another
        one (a SET / call output read in a different event, a getter of the other chain) must stand to the right
        of the chain that gives it, else the wire runs backwards through everything between them. The taking
        chain slides right (never the giving one) by the shortfall, then clears the nodes it lands on. A chain
        that is exec-wired outside the scope, or under a parent comment, stays; two chains that feed each other
        stay as they are (no order satisfies both)."""
        g, view = self.g, self.view
        units = [[k for k in ch if k in self.pos] for ch in self.chains]
        units = [u for u in units if u]
        if len(units) < 2:
            return
        owner = {k: i for i, u in enumerate(units) for k in u}
        pinned = set()
        for e in g.logical:
            if e.cat == "exec" and (e.src in owner) != (e.dst in owner):
                pinned.add(owner[e.src] if e.src in owner else owner[e.dst])
        for gr in getattr(self.o, "pack_groups", None) or ():
            if gr.get("grow"):
                pinned |= {owner[m] for m in gr["members"] if m in owner}
        wires = defaultdict(list)                       # taking unit -> [(giving node, taking node)]
        succ = defaultdict(set)
        for e in g.logical:                             # data wires and exec merges between two chains
            if e.src in owner and e.dst in owner and owner[e.src] != owner[e.dst]:
                wires[owner[e.dst]].append((e.src, e.dst))
                succ[owner[e.src]].add(owner[e.dst])

        def reach(a):
            seen, st = set(), [a]
            while st:
                for b in succ.get(st.pop(), ()):
                    if b not in seen:
                        seen.add(b)
                        st.append(b)
            return seen
        cyc = {a for a in succ if a in reach(a)}        # units on a data cycle: no order fits
        indeg = {i: 0 for i in range(len(units))}
        for a, bs in succ.items():
            for b in bs:
                if a not in cyc or b not in cyc:
                    indeg[b] += 1
        todo = [i for i in indeg if indeg[i] == 0]
        done = []
        while todo:                                     # givers before takers
            a = todo.pop(0)
            done.append(a)
            for b in sorted(succ.get(a, ())):
                if a in cyc and b in cyc:
                    continue
                indeg[b] -= 1
                if indeg[b] == 0:
                    todo.append(b)
        stuck = {}                                      # a chain that cannot slide, or holds one behind it

        def is_stuck(a, guard=0):
            if a not in stuck:
                stuck[a] = True                         # (a cycle guard: a unit on the path counts as stuck)
                stuck[a] = a in pinned or a in cyc or guard > 200 or any(is_stuck(b, guard + 1) for b in succ.get(a, ()))
            return stuck[a]
        for b in done:
            need = max((view.box(s)[2] + GAP_EXEC - view.box(d)[0] for (s, d) in wires.get(b, ())), default=0)
            if need <= 0 or is_stuck(b):
                continue
            dx = snap_up(need)
            for k in units[b]:
                x, y = self.pos[k]
                self.pos[k] = (x + dx, y)
            ex = [k for k in units[b] if self.n(k).kind == "exec"] or units[b]
            first = min(ex, key=lambda k: (not self.n(k).event, self.pos[k][1], self.pos[k][0]))
            self.notes.append(("info", "chain_shifted", "chain of %s moved %d px right: it takes a value from a "
                               "chain that stood to its right" % (self.n(first).label(), dx), [first]))
            self.clear_chain(units[b])

    def clear_chain(self, keys):
        """Shift a freshly placed chain up or down (whichever is shorter) until it overlaps neither
        earlier chains, nor nodes outside the scope, nor foreign comments. Returns the signed shift."""
        kset = set(keys)
        obst = [k for k in self.pos if k not in kset and self.n(k).kind != "comment"]
        obst += [k for k, n in self.g.nodes.items() if k not in self.scope and n.kind in ("exec", "pure", "knot")]
        oboxes = [self.view.box(k) for k in obst] + list(self.foreign_boxes)
        boxes = [self.view.box(k) for k in keys]
        lo_x = min(b[0] for b in boxes) - GAP_V
        hi_x = max(b[2] for b in boxes) + GAP_V
        oboxes = [ob for ob in oboxes if ob[2] > lo_x and ob[0] < hi_x]

        def search(sign):
            total = 0
            for _ in range(300):
                worst = 0
                for b in boxes:
                    sb = (b[0], b[1] + total, b[2], b[3] + total)
                    for ob in oboxes:
                        if boxes_overlap(sb, ob, GAP_V):
                            need = (ob[3] + GAP_V - sb[1]) if sign > 0 else (sb[3] + GAP_V - ob[1])
                            worst = max(worst, need)
                if worst <= 0:
                    return total
                total += sign * snap_up(worst)
            return None

        down = search(1)
        up = search(-1)
        cands = [d for d in (down, up) if d is not None]
        if not cands:
            return 0
        d = min(cands, key=lambda v: (abs(v), v < 0))
        if d:
            for k in keys:
                x, y = self.pos[k]
                self.pos[k] = (x, y + d)
        return d

    def clear_comment_blocks(self):
        """A comment box must cover no node of another chain: moving the comment in the editor drags them along,
        and clear_chain() only keeps nodes apart, so a foreign node may still sit in a gap between the chain's
        rows. A block (wired chains of the scope, chains one comment holds) whose comment box would cover a node
        outside the scope, a foreign comment or another block moves up or down as a whole, whichever is shorter.
        Blocks exec-wired outside, wired to a frozen chain, under a parent comment or with a comment that also
        holds nodes this run does not move stay where they are (the check reports what is left)."""
        g, view = self.g, self.view
        groups = list(getattr(self.o, "pack_groups", None) or [])
        keys = [k for k in self.pos if self.n(k).kind in ("exec", "pure")]
        if not keys or not groups:
            return
        kset = set(keys)
        root = {k: k for k in keys}

        def find(a):
            while root[a] != a:
                root[a] = root[root[a]]
                a = root[a]
            return a

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                root[rb] = ra
        pin = set()
        for e in g.logical:
            si, di = e.src in kset, e.dst in kset
            if si and di:
                union(e.src, e.dst)
            elif si != di:
                inside, other = (e.src, e.dst) if si else (e.dst, e.src)
                if e.cat == "exec" or other in self.frozen:
                    pin.add(inside)
        mems = []
        for gr in groups:
            logic = [m for m in gr["members"] if m in g.nodes and g.nodes[m].kind in ("exec", "pure")]
            ms = [m for m in logic if m in kset]
            if not ms:
                continue
            for m in ms[1:]:
                union(ms[0], m)
            if gr.get("grow") or len(ms) < len(logic):
                pin.update(ms)
            else:
                mems.append(set(ms))
        blocks = defaultdict(list)
        for k in keys:
            blocks[find(k)].append(k)
        pinned = {find(k) for k in pin}
        pl, pt, pr, pb = COMMENT_PAD

        def comment_rects(ks):
            """the block's comment boxes, inner first, an outer one wrapping the inner ones"""
            ks, done = set(ks), []
            for ms in sorted((ms for ms in mems if ms <= ks), key=len):
                cb = [view.box(k) for k in ms] + [rr for (mm, rr) in done if mm < ms]
                done.append((ms, (min(b[0] for b in cb) - pl, min(b[1] for b in cb) - pt,
                                  max(b[2] for b in cb) + pr, max(b[3] for b in cb) + pb)))
            return [rr for (_, rr) in done]

        fixed = [view.box(k) for k, n in g.nodes.items() if n.kind in ("exec", "pure") and k not in kset]
        fixed += list(self.foreign_boxes)
        fixed += [view.box(gr["key"]) for gr in groups if gr.get("grow") and gr.get("key")]
        for r in sorted(blocks, key=lambda r: min((view.xy(k)[1], view.xy(k)[0]) for k in blocks[r])):
            ks = blocks[r]
            crs = comment_rects(ks)
            if not crs or r in pinned:
                continue
            own = set(ks)
            obst = fixed + [view.box(k) for k in keys if k not in own]
            for r2, ks2 in blocks.items():
                if r2 != r:
                    obst += comment_rects(ks2)
            if not any(boxes_overlap(c, ob, 0) for c in crs for ob in obst):
                continue
            boxes = crs + [view.box(k) for k in ks]
            lo_x, hi_x = min(b[0] for b in boxes) - GAP_V, max(b[2] for b in boxes) + GAP_V
            obst = [ob for ob in obst if ob[2] > lo_x and ob[0] < hi_x]

            def search(sign):
                total = 0
                for _ in range(300):
                    worst = 0
                    for b in boxes:
                        sb = (b[0], b[1] + total, b[2], b[3] + total)
                        for ob in obst:
                            if boxes_overlap(sb, ob, GAP_V):
                                worst = max(worst, (ob[3] + GAP_V - sb[1]) if sign > 0 else (sb[3] + GAP_V - ob[1]))
                    if worst <= 0:
                        return total
                    total += sign * snap_up(worst)
                return None
            cands = [d for d in (search(1), search(-1)) if d is not None]
            if not cands:
                continue
            d = min(cands, key=lambda v: (abs(v), v < 0))
            if not d:
                continue
            for k in ks:
                x, y = view.xy(k)
                self.pos[k] = (x, y + d)
            ex = [k for k in ks if self.n(k).kind == "exec"] or ks
            first = min(ex, key=lambda k: (not self.n(k).event, view.xy(k)[1], view.xy(k)[0]))
            self.notes.append(("info", "chain_shifted", "chain of %s moved %d px %s so its comment box covers no "
                               "node of another chain" % (self.n(first).label(), abs(d), "down" if d > 0 else "up"),
                               [first]))

    def dock_unconnected(self):
        """An unconnected chain wired to the running logic (an event output feeds it) stands right under that
        logic, not as a block of its own somewhere on the shelf: its left edge at the leftmost node it is wired
        to, its red comment DOCK_GAP below the lowest running node above it - room for that comment's title and
        for a reroute lane of the wire between them. The packing keeps the two together (they are wired)."""
        view = self.view
        pl, pt, pr, pb = COMMENT_PAD
        for nodes, anchors in getattr(self.o, "docks", None) or ():
            ks = [k for k in nodes if k in self.pos and self.n(k).kind in ("exec", "pure")]
            an = [k for k in anchors if k in self.g.nodes and self.n(k).kind in ("exec", "pure")]
            if not ks or not an:
                continue
            kset = set(ks)
            bs = [view.box(k) for k in ks]
            x0, y0, x1 = min(b[0] for b in bs), min(b[1] for b in bs), max(b[2] for b in bs)
            dx = snap(min(view.box(k)[0] for k in an)) - x0
            live = [view.box(k) for k in list(self.pos) + sorted(self.frozen)
                    if k not in kset and k not in self.dead and self.n(k).kind in ("exec", "pure")]
            above = [b for b in live if b[2] > x0 + dx - GAP_V and b[0] < x1 + dx + GAP_V]
            dy = snap_up(max((b[3] for b in above), default=y0 - DOCK_GAP) + DOCK_GAP) - y0
            obst = live + [view.box(k) for k, n in self.g.nodes.items()
                           if k not in self.scope and k not in self.frozen and n.kind in ("exec", "pure", "knot")]
            obst += list(self.foreign_boxes)
            for _ in range(200):               # its red box must not take in anything else either
                rect = (x0 + dx - pl, y0 + dy - pt, x1 + dx + pr, max(b[3] for b in bs) + dy + pb)
                hit = [ob[3] for ob in obst if boxes_overlap(rect, ob, GAP_V)]
                if not hit:
                    break
                dy += snap_up(max(hit) + GAP_V - rect[1])
            for k in ks:
                x, y = self.pos[k]
                self.pos[k] = (x + dx, y + dy)
            self.notes.append(("info", "docked", "unconnected chain of %s placed under the logic it is wired to"
                               % self.n(min(ks, key=lambda k: view.xy(k))).label(), ks[:1]))

    def red_zones(self):
        """The boxes of the red unconnected-chain comments at the current positions (title bar included)."""
        pl, pt, pr, pb = COMMENT_PAD
        res = []
        for nodes in getattr(self.o, "unconnected_groups", None) or ():
            bs = [self.view.box(k) for k in nodes if k in self.pos and self.n(k).kind in ("exec", "pure")]
            if bs:
                res.append((min(b[0] for b in bs) - pl, min(b[1] for b in bs) - pt,
                            max(b[2] for b in bs) + pr, max(b[3] for b in bs) + pb, set(nodes)))
        return res

    def max_bottom(self):
        return max((self.pos[k][1] + self.n(k).h for k in self.pos), default=0)

    # -- block placement -------------------------------------------------------
    def collect_providers(self, n):
        depth, order = {}, []

        def visit(consumer, d, guard):
            if guard > 200:
                return
            cn = self.n(consumer)
            # a hidden pin with a wire in it (the WorldContextObject of a call fed by Self-Reference) is an input too:
            # its provider stands next to the call like any other, not wherever the layout leaves it last
            pins = cn.visible_pins() + [p for p in cn.pins if p.hidden and p.links and not p.out]
            for cp in pins:
                if cp.out:
                    continue
                for e in self.data_in.get(consumer, []):
                    if e.dpin != cp.key:
                        continue
                    s = e.src
                    sn = self.n(s)
                    if s not in self.scope or sn.kind != "pure" or s in self.pos or s == n:
                        continue
                    if s in depth:
                        if depth[s] < d:
                            depth[s] = d
                            visit(s, d + 1, guard + 1)
                        continue
                    depth[s] = d
                    order.append((s, consumer, cp.key, e.spin))
                    visit(s, d + 1, guard + 1)

        visit(n, 1, 0)
        return depth, order

    def inline_knots(self, e):
        """The old reroutes of the wire e that stand in a row on its pin line (see route_inline_knots), else []:
        a Self-Reference / self getter sits flush to its call, and the reroutes the wire already carries
        (it was a long one before the copy) stay on it, none of them shared with another wire."""
        if not e.knots or not copyable_source(self.n(e.src)) or self.droppable(e):
            return []                       # (a droppable chain is deleted when the wire is clear - see try_drop)
        if any(self.knot_use.get(kk, 0) != 1 for kk in e.knots):
            return []
        return list(e.knots)

    def droppable(self, e):
        """The old reroutes of e that rule 5b may delete: plain pass-throughs of this one wire (direct_chain), all
        of them and both ends of the wire in the scope - nothing of a clean chain or outside the scope is rewired.
        --keep-knots switches the rule off."""
        if not e.knots or not getattr(self.o, "drop_knots", True):
            return []
        if e.src not in self.scope or e.dst not in self.scope:
            return []
        ks = direct_chain(self.g, e, self.knot_use)
        return ks if all(k in self.scope for k in ks) else []

    def try_drop(self, e, obst):
        """Rule 5b: a short forward wire with nothing in its way needs no reroute nodes - the old pass-through
        reroutes on it are deleted and the wire goes straight from the output to the input. Loop-backs (Do Once,
        the Break of a ForEach loop with Break: the target stands left of the source) keep theirs."""
        ks = self.droppable(e)
        if not ks:
            return False
        loop = e.cat == "exec" and e.src in self.reach(e.dst)
        if not short_direct(self.view, e, obst, loop):
            return False
        self.drop_chain(e, ks)
        return True

    def drop_chain(self, e, ks):
        """Take the reroutes ks (the whole chain of the wire e) out of the graph: the output pin links straight to
        the input pin. The in-memory graph is edited like the editor will be (pins, raw edges, nodes), so every
        later step sees the direct wire; self.dropped keeps what the T3D writer / the plan need."""
        g = self.g
        sn, dn = g.nodes[e.src], g.nodes[e.dst]
        sp, dp = sn.pin(e.spin), dn.pin(e.dpin)
        first, last = g.nodes[ks[0]], g.nodes[ks[-1]]
        fin = next(p for p in first.pins if not p.out)
        lout = next(p for p in last.pins if p.out)
        rec = {"edge": e, "src": e.src, "spin": e.spin, "dst": e.dst, "dpin": e.dpin, "knots": list(ks),
               "first": (first.key, fin.key), "last": (last.key, lout.key),
               "xy": {k: (g.nodes[k].x, g.nodes[k].y) for k in ks}, "nodes": {k: g.nodes[k] for k in ks}}
        sp.links = swap_link(sp.links, rec["first"], (dn.key, dp.key))
        dp.links = swap_link(dp.links, rec["last"], (sn.key, sp.key))
        kset = set(ks)
        g.raw = [r for r in g.raw if r.src not in kset and r.dst not in kset]
        g.raw.append(Edge(("drop", e.id), e.src, e.spin, e.dst, e.dpin, e.cat))
        for k in ks:
            g.nodes.pop(k, None)
            self.scope.discard(k)
            self.pos.pop(k, None)
            self.knot_use.pop(k, None)
        self.order = [k for k in self.order if k not in kset]
        e.knots = []
        self.dropped.append(rec)
        self.notes.append(("info", "reroute_dropped",
                           "wire %s.%s -> %s.%s is short and clear: %d reroute node(s) deleted, connected directly"
                           % (sn.label(), self.pin_name(e.src, e.spin), dn.label(), self.pin_name(e.dst, e.dpin),
                              len(ks)), [e.src, e.dst]))

    def inline_knot_room(self, s, inblock):
        """Room (px) between the shared source s and the node it feeds in this block for the old reroutes on the
        wire: they stand between the two, so the source is not flush to the pin."""
        n = max((len(self.inline_knots(e)) for e in self.data_out.get(s, ()) if e.dst in inblock), default=0)
        return n * KNOT_W + (n + 1) * KNOT_INLINE if n else 0

    def route_inline_knots(self, e, knots, p0, p1):
        """The old reroutes of a short wire between a flush Self-Reference / getter and its call stand in a row on the
        target's pin line, evenly between the two pins: the wire runs straight through them (none is deleted, none
        is left hanging under the node). False when the pins leave no room for the row (the router takes over)."""
        (x0, y0), (x1, y1) = p0, p1
        n = len(knots)
        room = x1 - x0
        if n == 0 or room < n * KNOT_W + (n + 1) * 8 or any(kk in self.pos for kk in knots):
            return False
        step = (room - n * KNOT_W) / float(n + 1)
        for i, kk in enumerate(knots):
            self.set_pos(kk, self.gx(x0 + step * (i + 1) + KNOT_W * i), y1 - KNOT_H / 2.0)
        return True

    def place_block(self, k, left_x, line_y, top, root_x=None):
        """Place node k, its provider block to the left, then its exec subtree."""
        n = self.n(k)
        start_idx = len(self.order)
        depth, order = self.collect_providers(k)
        # every provider stands right next to the node it feeds (GAP_DATA to its left), not in a shared column:
        # a getter for a deep pin of a wide node would otherwise hang far away from it
        provs = sorted(order, key=lambda t: depth[t[0]])
        feeds = defaultdict(list)                 # provider -> its consumers inside this block
        inblock = {k} | {t[0] for t in order}
        for (s, _c, _cp, _sp) in order:
            for e in self.data_out.get(s, []):
                if e.dst in inblock and e.dst != s:
                    feeds[s].append((e.dst, e.dpin, e.spin))
        # a provider that also feeds a node further on (outside this block) leaves room for the reroute knot
        # of that wire between itself and its near consumer; flush, its wire would cut through the consumer
        gap = {s: GAP_DATA + max(KNOT_LEAD + KNOT_W
                                 if any(e.dst not in inblock and e.dst in self.scope for e in self.data_out.get(s, []))
                                 else 0, self.inline_knot_room(s, inblock))
               for (s, _c, _cp, _sp) in order}
        rel = {k: 0}
        for (s, consumer, _cp, _sp) in provs:
            cs = [c for (c, _, _) in feeds[s] if c in rel] or [consumer]
            rel[s] = min(rel.get(c, 0) for c in cs) - gap[s] - self.n(s).w
        block_w = (-min(rel.values()) + (GRID - 1) * (max(depth.values()) if depth else 0)) if order else 0
        if root_x is not None:
            x = root_x
        else:
            x = snap_up(left_x + block_w)
        if line_y is not None and self.exec_in_y(n) is not None:
            y = line_y - self.exec_in_y(n)
        else:
            y = top
        self.set_pos(k, x, y)
        clear_y = (line_y + EXEC_CLEAR) if line_y is not None else y
        placed = [k]
        for d in sorted(set(depth.values())):
            items = []
            for (s, consumer, cpin, spin) in provs:
                if depth[s] != d:
                    continue
                sn = self.n(s)
                cons = [(c, cp, sp) for (c, cp, sp) in feeds[s] if c in self.pos and (c == k or c in depth)] \
                    or [(consumer, cpin, spin)]
                c0, cp0, sp0 = min(cons, key=lambda t: self.view.pin_abs(t[0], t[1])[1])
                desired = self.view.pin_abs(c0, cp0)[1] - sn.pin_y.get(sp0, sn.h // 2)
                right = min(self.pos[c][0] for (c, _, _) in cons) - gap[s]
                items.append((desired, s, right))
            items.sort(key=lambda t: t[0])
            for desired, s, right in items:
                sn = self.n(s)
                px = snap_down(right - sn.w)
                ty = max(snap(desired), snap_up(clear_y)) if self.grid else max(desired, clear_y)
                for _ in range(100):            # below whatever of this block already stands there
                    hit = [self.pos[o][1] + self.n(o).h for o in placed
                           if px < self.pos[o][0] + self.n(o).w + 8 and self.pos[o][0] < px + sn.w + 8
                           and ty < self.pos[o][1] + self.n(o).h + GAP_V and self.pos[o][1] < ty + sn.h + GAP_V]
                    if not hit:
                        break
                    ty = max(hit) + GAP_V
                    if self.grid:
                        ty = snap_up(ty)
                self.set_pos(s, px, ty)
                placed.append(s)
        # exec children
        own_end = len(self.order)
        subtree_left = x + n.w + GAP_EXEC
        first = True
        for p in n.visible_pins():
            if not p.out or p.cat != "exec":
                continue
            for e in self.exec_out.get((k, p.key), []):
                c = e.dst
                if c not in self.scope or c in self.pos:
                    continue
                if self.waiting_preds(c):
                    # merge node: the last of its predecessors places it; keep this straight line for it
                    if first:
                        self.reserved.setdefault(c, (k, p.key))
                        first = False
                    continue
                left = max(subtree_left, self.merge_left(c) or subtree_left)
                if c in self.reserved:
                    rk, rp = self.reserved.pop(c)
                    self.place_block(c, left, self.view.pin_abs(rk, rp)[1], None)
                elif first:
                    cy = self.view.pin_abs(k, p.key)[1]
                    self.place_block(c, left, cy, None)
                    first = False
                else:
                    # a new row grows to the right of `left`: keep it below this block and below every
                    # node of the chain already standing to the right (rows placed earlier via merges);
                    # a row of another comment fragment also leaves room for both comment frames
                    gc = self.group_of.get(c)

                    def bot(kk):
                        extra = ROW_GROUP_GAP if self.group_of.get(kk) != gc else 0
                        return self.pos[kk][1] + self.n(kk).h + extra
                    b = max(bot(kk) for kk in self.order[start_idx:])
                    for kk in self.order[self.chain_start:]:
                        if self.pos[kk][0] + self.n(kk).w > left - GAP_EXEC:
                            b = max(b, bot(kk))
                    row_idx = len(self.order)
                    self.place_block(c, left, None, snap_up(b + GAP_ROW))
                    # ... then it climbs back up under whatever really stands over it (the row is as close to its
                    # branch as the neighbours allow, not below the far end of the chain to the right)
                    own = [kk for kk in self.order[start_idx:own_end] if kk in self.pos]
                    self.lift_row(row_idx, k, snap_up(max(self.pos[kk][1] + self.n(kk).h for kk in own) + GAP_ROW))
        return self.bottom_since(start_idx)

    def lift_row(self, idx, branch, floor_y):
        """Move the row placed since self.order[idx] up, rigidly, as far as the nodes above it allow: each node
        keeps GAP_ROW (+ ROW_GROUP_GAP for another comment fragment) clear of every node standing over it
        (within KNOT_LEAD + KNOT_W sideways: room for the wire's reroutes), never above floor_y (the bottom of the
        branch node and its parameters + GAP_ROW), and its comment frame (or a foreign one) stays clear of other
        nodes. A row that takes exec wires from outside itself (a merge fed by another row) stays where it is."""
        keys = [kk for kk in self.order[idx:] if kk in self.pos]
        if not keys:
            return
        kset = set(keys)
        for q in keys:
            if self.n(q).kind != "exec":
                continue
            rc = self.reach(q)
            for p in self.exec_preds.get(q, ()):
                if p in self.scope and p not in kset and p != branch and p not in rc:
                    return
        view = self.view
        rb = {q: view.box(q) for q in keys}
        top = min(b[1] for b in rb.values())
        lift = top - floor_y
        if lift <= 0:
            return
        gc = self.group_of.get(keys[0])
        obst = [(q, view.box(q)) for q in self.pos if q not in kset and self.n(q).kind in ("exec", "pure")]
        obst += [(q, view.box(q)) for q, nn in self.g.nodes.items()
                 if q not in self.scope and nn.kind in ("exec", "pure")]
        obst += [(None, fb) for fb in self.foreign_boxes]
        sx = KNOT_LEAD + KNOT_W
        for q, ob in obst:
            gap = GAP_ROW + (ROW_GROUP_GAP if q is not None and self.group_of.get(q) != gc else 0)
            for b in rb.values():
                if ob[3] <= b[1] and b[0] - sx < ob[2] and ob[0] < b[2] + sx:
                    lift = min(lift, b[1] - ob[3] - gap)
        lift = snap_down(lift) if lift > 0 else 0
        if lift <= 0:
            return
        pl, pt, pr, pb = COMMENT_PAD
        groups = [gr for gr in (getattr(self.o, "pack_groups", None) or ()) if not gr.get("scope") and not gr.get("grow")]
        placed = [q for q in self.pos if self.n(q).kind in ("exec", "pure")]

        def frames_ok(d):
            for gr in groups:
                ms = gr["members"]
                inrow = [q for q in keys if q in ms]
                oth = [q for q in ms if q in self.pos and q not in kset and self.n(q).kind in ("exec", "pure")]
                if not oth:
                    continue
                bs = [view.box(q) for q in oth] + [(rb[q][0], rb[q][1] - d, rb[q][2], rb[q][3] - d) for q in inrow]
                rect = (min(b[0] for b in bs) - pl, min(b[1] for b in bs) - pt,
                        max(b[2] for b in bs) + pr, max(b[3] for b in bs) + pb)
                for q in placed:
                    if q in ms:
                        continue
                    qb = view.box(q) if q not in kset else (rb[q][0], rb[q][1] - d, rb[q][2], rb[q][3] - d)
                    if boxes_overlap(rect, qb, 0):
                        return False
            return True
        d = lift
        while d > 0 and not frames_ok(d):
            d -= GRID
        if d <= 0:
            return
        for q in keys:
            x, y = self.pos[q]
            self.pos[q] = (x, y - d)
        self.notes.append(("info", "row_lifted", "row of %s moved %d px up: it stands right behind its branch, "
                           "below only the nodes that are really over it" % (self.n(keys[0]).label(), d), keys[:1]))

    # -- wire routing ---------------------------------------------------------------
    def route_edge(self, e):
        if e.id in self.routed:
            return
        self.routed.add(e.id)
        g = self.g
        x0, y0 = self.view.pin_abs(e.src, e.spin)
        x1, y1 = self.view.pin_abs(e.dst, e.dpin)
        knots = list(e.knots)
        ignore = {e.src, e.dst} | set(knots)
        obst = self.obstacles()
        if self.try_drop(e, obst):
            return
        inl = self.inline_knots(e)
        if inl and self.route_inline_knots(e, inl, (x0, y0), (x1, y1)):
            return
        if not knots:
            hit = self.view.path_hits([(x0, y0), (x1, y1)], obst, ignore)
            if hit is None:
                return
            back = x1 < x0                 # loop-back: the target stands left of the source
            if not back and x1 - x0 < KNOT_LEAD + KNOT_TAIL + KNOT_W:
                self.notes.append(("warn", "wire_cross", "wire %s -> %s passes through %s (no room for reroutes)"
                                   % (self.n(e.src).label(), self.n(e.dst).label(), self.n(hit).label()),
                                   [e.src, e.dst, hit]))
                return
            if not self.o.new_knots:
                lane = next((ln for ln in self.lane_candidates(x0, y0, x1, y1, obst, ignore)
                             if min(y0, y1) - LANE_REACH <= ln <= max(y0, y1) + LANE_REACH
                             and self.try_lane(2, ln, x0, y0, x1, y1, obst, ignore)), None)
                if lane is None:
                    lane = self.lane_below(x0, x1, min(y0, y1))
                self.lanes.append((min(x0, x1), max(x0, x1), lane))
                extra = ""
                if copyable_source(self.n(e.src)):
                    extra = ", or give %s its own copy of %s" % (self.n(e.dst).label(), self.n(e.src).label())
                self.notes.append(("warn", "wire_cross",
                                   "wire %s.%s -> %s.%s passes through %s; add 2 reroute nodes on it "
                                   "(double-click the wire) and re-run: they will go to a lane at y=%d%s"
                                   % (self.n(e.src).label(), self.pin_name(e.src, e.spin), self.n(e.dst).label(),
                                      self.pin_name(e.dst, e.dpin), self.n(hit).label(), lane, extra),
                                   [e.src, e.dst, hit]))
                return
            # new knots: one elbow knot for exec rows, two for data lanes
            kobst = list(obst) + self.foreign_knots(e, ignore)
            cnt = 1 if (not back and e.cat == "exec" and self.try_lane(1, y1, x0, y0, x1, y1, kobst, ignore)) else 2
            knots = [self.make_knot(e) for _ in range(cnt)]
            self.edge_rewrites.append((e, list(knots)))
            ignore |= set(knots)
        # A knot can sit on several wires (fan-out of a value, fan-in of exec): place only the runs of
        # knots that are not placed yet, each between its fixed neighbours (a pin or an already placed knot).
        chain = [(e.src, e.spin)] + [(kk, None) for kk in knots] + [(e.dst, e.dpin)]

        def fixed(i):
            k = chain[i][0]
            return i in (0, len(chain) - 1) or k in self.pos or k not in self.scope

        nnotes, nlanes = len(self.notes), len(self.lanes)
        bare = []                      # neighbouring fixed points with nothing left to place between them
        i = 0
        while i < len(chain) - 1:
            j = i + 1
            while not fixed(j):
                j += 1
            run = [chain[t][0] for t in range(i + 1, j)]
            if run:
                self.route_run(e, run, self.view.pin_abs(*chain[i]), self.view.pin_abs(*chain[j]), obst, ignore,
                               ends=(chain[i][0], chain[j][0]))
            else:
                bare.append((chain[i], chain[j]))
            i = j
        if e.knots and self.o.new_knots:
            if not self.top_up_knots(e, knots, obst, ignore, nnotes, nlanes):
                for a, b in bare:
                    self.bridge_segment(e, a, b, obst, ignore)

    def top_up_knots(self, e, knots, obst, ignore, nnotes, nlanes):
        """A wire with one old reroute of its own whose path still crosses a node: one knot cannot make a lane
        (the wire bends at it and dives through the row), so a second knot goes on the wire right before the
        target and the two carry the wire along a free lane. The new knot is wired after the old one
        (edge_rewrites gets the piece old knot -> target); the old one keeps its GUID and only moves."""
        if len(knots) != 1:
            return False
        k = knots[0]
        if k not in self.pos or k not in self.scope or sum(1 for e2 in self.g.logical if k in e2.knots) != 1:
            return False
        p0, p1 = self.view.pin_abs(e.src, e.spin), self.view.pin_abs(e.dst, e.dpin)
        kb = self.view.box(k)
        path = [p0, ((kb[0] + kb[2]) / 2.0, (kb[1] + kb[3]) / 2.0), p1]
        if self.view.path_hits(path, self.obstacles(), ignore) is None:
            return False
        kout = next((pp for pp in self.n(k).pins if pp.out), None)
        if kout is None or p1[0] - p0[0] < KNOT_LEAD + KNOT_TAIL + 2 * KNOT_W:
            return False
        del self.pos[k]
        del self.lanes[nlanes:]
        del self.notes[nnotes:]
        piece = Edge(("topup", e.id), k, kout.key, e.dst, e.dpin, e.cat)
        nk = self.make_knot(piece)
        self.edge_rewrites.append((piece, [nk]))
        self.route_run(e, [k, nk], p0, p1, obst, set(ignore) | {nk})
        return True

    def bridge_segment(self, e, a, b, obst, ignore):
        """A piece of a rerouted wire between two points that both stay put (a pin and an old reroute shared with
        another wire, e.g. a value fanning out through one knot) still crosses a node: two new knots go on that
        piece only and carry it along a free lane. The shared reroute keeps its place and its other wires."""
        (ka, pa), (kb, pb) = a, b
        if self.n(ka).cls != "K2Node_Knot" and self.n(kb).cls != "K2Node_Knot":
            return
        if self.n(ka).cls == "K2Node_Knot":
            pa = next((pp.key for pp in self.n(ka).pins if pp.out), None)
        if self.n(kb).cls == "K2Node_Knot":
            pb = next((pp.key for pp in self.n(kb).pins if not pp.out), None)
        if pa is None or pb is None:
            return
        done = self.__dict__.setdefault("bridged", set())
        if (ka, pa, kb, pb) in done:
            return
        done.add((ka, pa, kb, pb))
        p0, p1 = self.view.pin_abs(ka, pa), self.view.pin_abs(kb, pb)
        if self.view.path_hits([p0, p1], self.obstacles(), ignore) is None:
            return
        if p1[0] - p0[0] < KNOT_LEAD + KNOT_TAIL + 2 * KNOT_W:
            return
        piece = Edge(("bridge", e.id, ka, kb), ka, pa, kb, pb, e.cat)
        nks = [self.make_knot(piece) for _ in range(2)]
        self.edge_rewrites.append((piece, list(nks)))
        self.route_run(piece, nks, p0, p1, obst, set(ignore) | set(nks))

    def foreign_knots(self, e, ignore):
        """Placed knots a wire of e must not run across: not those of wires into the same pin (an exec merge
        joins there anyway) or out of the same pin (a value fanning out)."""
        if not hasattr(self, "_knot_wires") or self._knot_wires[0] != len(self.edge_rewrites):
            kw = defaultdict(list)
            for e2 in self.g.logical:
                for kk in e2.knots:
                    kw[kk].append(e2)
            for (e2, ks) in self.edge_rewrites:
                for kk in ks:
                    kw[kk].append(e2)
            self._knot_wires = (len(self.edge_rewrites), kw)
        kw = self._knot_wires[1]
        out = []
        for k in self.pos:
            if k in ignore or self.n(k).cls != "K2Node_Knot":
                continue
            if any((w.dst, w.dpin) == (e.dst, e.dpin) or (w.src, w.spin) == (e.src, e.spin) for w in kw.get(k, ())):
                continue
            out.append(k)
        return out

    def route_run(self, e, knots, p0, p1, obst, ignore, ends=None):
        """Put a run of knots on one horizontal lane between two fixed points: the first lane whose wire
        touches nothing, else the lane with the fewest crossings whose knots do not overlap a node.
        ends = the nodes at the two ends of the run (default: the wire's source and target; a reroute the run
        starts or ends at is such an end too)."""
        (x0, y0), (x1, y1) = p0, p1
        lo, hi = min(x0, x1) - 400, max(x0, x1) + 400
        end0, end1 = ends if ends is not None else (e.src, e.dst)
        back = x1 < x0 and len(knots) >= 2
        # a loop-back wire's reroutes stand right over (under) the end pins, not out to the side of the nodes
        inset = (PIN_CENTER if self.n(end0).kind != "knot" else 0,
                 PIN_CENTER if self.n(end1).kind != "knot" else 0) if back else None
        # the knots of wires routed before count too: a wire drawn across another wire's reroute reads as
        # if it were plugged into it
        obst = list(obst) + self.foreign_knots(e, ignore)
        obst = [k for k in obst if self.view.box(k)[2] >= lo and self.view.box(k)[0] <= hi]
        if back:
            base = []                       # the pin rows themselves are no lane: the wire must leave the row
            lanes = self.lane_candidates(x0, y0, x1, y1, obst, ignore, loop_ends=(end0, end1))
        else:
            base = [y1, y0]
            lanes = base + self.lane_candidates(x0, y0, x1, y1, obst, ignore, cnt=len(knots))
        # a lane through a red "unconnected" box would run across its title and nodes: the run goes just above
        # or below the box (the user's layout: the knots in a lane between the logic and the red box)
        yref = (y0 + y1) / 2.0
        for zx0, zy0, zx1, zy1, zn in self.red_zones():
            if (e.src in zn and e.dst in zn) or zx1 < min(x0, x1) or zx0 > max(x0, x1):
                continue
            pad = KNOT_H / 2.0 + 4
            head = [v for v in base if not (zy0 - pad < v < zy1 + pad)]
            rest = [v for v in lanes[len(base):] if not (zy0 - pad < v < zy1 + pad)]
            rest += [int(zy0 - LANE_GAP - KNOT_H / 2), int(zy1 + LANE_GAP + KNOT_H / 2)]
            rest = sorted(set(rest) - set(head), key=lambda v: abs(v - yref))
            lanes = list(dict.fromkeys(head)) + rest
        if self.grid:
            lanes = list(dict.fromkeys(self.lane_y(v) for v in lanes))
        # a lane far away (in the empty space between packed blocks) may cross fewer nodes, but the wire
        # would leave its block: stay near the ends, else take the first free band under them
        lanes = [v for v in lanes if min(y0, y1) - LANE_REACH <= v <= max(y0, y1) + LANE_REACH]
        chosen = None
        for lane in lanes:
            pts = self.try_lane(len(knots), lane, x0, y0, x1, y1, obst, ignore, inset=inset)
            if pts:
                chosen = (lane, pts)
                break
        if chosen is None:
            best = None
            for lane in lanes:
                for xs in self.knot_options(len(knots), lane, x0, y0, x1, y1, force=True, inset=inset):
                    if self.knots_collide(xs, lane, obst, ignore):
                        continue
                    path = [(x0, y0)] + [(kx + KNOT_W / 2.0, lane) for kx in xs] + [(x1, y1)]
                    score = (self.count_hits(path, obst, ignore), abs(lane - y1))
                    if best is None or score < best[0]:
                        best = (score, lane, xs)
            if best is None:
                lane = self.lane_y(self.lane_below(x0, x1, min(y0, y1)))
                chosen = (lane, self.knot_xs(len(knots), lane, x0, y0, x1, y1, force=True, inset=inset))
            else:
                chosen = (best[1], best[2])
        lane, xs = chosen
        if len(knots) == 2 and lane in (y0, y1) and all(kk.startswith("K2Node_Knot_KS") for kk in knots) \
                and any(ee is e and ks == knots for (ee, ks) in self.edge_rewrites):
            # two new knots on the lane of one of the pins: the knot at that pin's end is redundant (the wire
            # runs straight into the pin anyway) - one knot makes the bend
            drop = 1 if lane == y1 else 0
            knots, xs = self.drop_new_knot(e, knots, xs, drop)
        for kk, kx in zip(knots, xs):
            self.set_pos(kk, kx, lane - KNOT_H / 2.0)
        if len(knots) == 2 and all(kk.startswith("K2Node_Knot_KS") for kk in knots) \
                and any(ee is e and ks == knots for (ee, ks) in self.edge_rewrites):
            # a new knot right next to an old reroute at the end of the run means nothing (two reroutes in a
            # clump): drop it when the wire runs clean from the old reroute straight to the other new knot
            allob = self.obstacles() + self.foreign_knots(e, ignore)
            for side, (ex, ey), end in ((0, (x0, y0), e.src), (1, (x1, y1), e.dst)):
                kx = xs[side] + KNOT_W / 2.0
                if self.n(end).cls != "K2Node_Knot" or abs(kx - ex) > 3 * KNOT_W or abs(lane - ey) > 3 * KNOT_H:
                    continue
                okx = xs[1 - side] + KNOT_W / 2.0
                path = [(x0, y0), (okx, lane), (x1, y1)]
                if self.view.path_hits(path, allob, set(ignore) - {knots[side]}) is None:
                    self.pos.pop(knots[side], None)
                    knots, xs = self.drop_new_knot(e, knots, xs, side)
                    break
        if lane not in (y0, y1):
            if len(xs) >= 2 and not back:
                # the wire occupies the level only between its first and last reroute: a wire whose run begins
                # past that end shares the level (no staircase of 24 px steps between runs that never meet)
                self.lanes.append((min(xs) - LANE_PAD, max(xs) + KNOT_W + LANE_PAD, lane))
            else:
                self.lanes.append((min(x0, x1), max(x0, x1), lane))
        path = [(x0, y0)] + [(kx + KNOT_W / 2.0, lane) for kx in xs] + [(x1, y1)]
        hit = self.view.path_hits(path, self.obstacles(), ignore)
        if hit is not None:
            self.notes.append(("warn", "wire_cross", "reroute lane %s -> %s still touches %s"
                               % (self.n(e.src).label(), self.n(e.dst).label(), self.n(hit).label()),
                               [e.src, e.dst, hit]))

    def drop_new_knot(self, e, knots, xs, i):
        """Forget the new knot knots[i] of wire e; return the remaining knots and their x."""
        gone = knots[i]
        knots, xs = knots[:i] + knots[i + 1:], xs[:i] + xs[i + 1:]
        self.g.nodes.pop(gone, None)
        self.scope.discard(gone)
        self.new_knots = [d for d in self.new_knots if d["key"] != gone]
        self.edge_rewrites = [(ee, (knots if ee is e and gone in ks else ks)) for (ee, ks) in self.edge_rewrites]
        return knots, xs

    def pin_name(self, k, pk):
        p = self.n(k).pin(pk)
        return p.name if p else pk

    def knot_xs(self, cnt, lane, x0, y0, x1, y1, force=False, inset=None):
        xa = snap_up(x0 + KNOT_LEAD)
        xb = snap_down(x1 - KNOT_TAIL) if self.grid else int(x1 - KNOT_TAIL)
        if cnt >= 2 and x1 < x0:
            # back edge (loop body -> loop input, retry): a U-turn. The first knot stands right above (below) the
            # source's output pin, the last one right above (below) the target's input pin - the wire climbs
            # straight up from the pin to its reroute and the run between them lies on the lane over the chain.
            # inset = (source, target): the pin icon's distance from the node edge, 0 where the end is a reroute
            i0, i1 = inset if inset is not None else (0, 0)
            # (the nearest grid line, not the one below: the node width is an estimate, and a pin centre 15 px past
            # a grid line must not drop the knot a whole cell to the left of the pin)
            if i0:
                xa = snap(x0 - i0 - KNOT_W / 2.0)
            if i1:
                xb = snap(x1 + i1 - KNOT_W / 2.0)
            if cnt == 2:
                return [xa, xb]
            step = (xb - xa) / float(cnt - 1)
            return [snap_down(xa + i * step) for i in range(cnt)]
        if cnt == 1:
            if lane == y1:
                return [xa]
            if lane == y0:
                return [xb]
            if not force:
                return None
            return [xa]
        if xb < xa + KNOT_W:
            if not force:
                return None
            xb = xa + KNOT_W
        if cnt == 2:
            return [xa, xb]
        step = (xb - xa) / float(cnt - 1)
        return [self.gx(xa + i * step) for i in range(cnt)]

    def knot_options(self, cnt, lane, x0, y0, x1, y1, force=False, inset=None):
        """Candidate x positions for cnt knots on a lane (a single knot may sit near either end)."""
        if cnt >= 2 and x1 < x0:
            xs = self.knot_xs(cnt, lane, x0, y0, x1, y1, force, inset)
            return [xs] if xs else []
        if cnt == 1 and lane not in (y0, y1):
            xa = snap_up(x0 + KNOT_LEAD)
            xb = snap_down(x1 - KNOT_TAIL) if self.grid else int(x1 - KNOT_TAIL)
            opts = [[xa], [xb]]
            mid = self.gx((x0 + x1) / 2.0 - KNOT_W / 2.0)
            if xa < mid < xb:
                opts.append([mid])
            return opts
        xs = self.knot_xs(cnt, lane, x0, y0, x1, y1, force, inset)
        return [xs] if xs else []

    def knots_collide(self, xs, lane, obst, ignore):
        # knots must not overlap nodes, nor the knots of wires routed before (resolve_overlaps would push one
        # of them down later and bend its lane). The margin against nodes is the one resolve_overlaps uses (8):
        # with a smaller one a knot 5 px under a getter passed here, was pushed down afterwards, and the two
        # reroutes of one wire ended on different levels.
        others = [k for k in self.pos if k not in ignore and self.n(k).cls == "K2Node_Knot"]
        for kx in xs:
            kb = (kx, lane - KNOT_H / 2.0, kx + KNOT_W, lane + KNOT_H / 2.0)
            for k in obst:
                if k not in ignore and boxes_overlap(kb, self.view.box(k), 8):
                    return True
            for k in others:
                if boxes_overlap(kb, self.view.box(k), 8):
                    return True
        return False

    def count_hits(self, path, obst, ignore):
        hits, ign = 0, set(ignore)
        while True:
            h = self.view.path_hits(path, obst, ign)
            if h is None:
                return hits
            hits += 1
            ign.add(h)

    def try_lane(self, cnt, lane, x0, y0, x1, y1, obst, ignore, inset=None):
        for xs in self.knot_options(cnt, lane, x0, y0, x1, y1, inset=inset):
            path = [(x0, y0)] + [(kx + KNOT_W / 2.0, lane) for kx in xs] + [(x1, y1)]
            if self.view.path_hits(path, obst, ignore) is None and not self.knots_collide(xs, lane, obst, ignore):
                return xs
        return None

    def lane_candidates(self, x0, y0, x1, y1, obst, ignore, loop_ends=None, cnt=1):
        """Horizontal reroute lanes just above / below each node between the two pins, nearest first.
        loop_ends = (source, target) of a loop-back wire: its two reroutes stand over (under) the end pins, so the
        end nodes themselves count as blockers too and the lane keeps LOOP_LANE_GAP clear of every node, with the
        reroute's top on the 16 px grid."""
        lo, hi = min(x0, x1), max(x0, x1)
        yref = (y0 + y1) / 2.0
        cands = set()
        if loop_ends is not None:
            lo, hi = lo - KNOT_W, hi + KNOT_W
            seen = [k for k in obst if k not in ignore] + [k for k in loop_ends if self.n(k).kind != "knot"]
            for k in seen:
                bx0, by0, bx1, by1 = self.view.box(k)
                if bx1 < lo or bx0 > hi:
                    continue
                cands.add(snap_down(by0 - LOOP_LANE_GAP - KNOT_H) + KNOT_H // 2)
                cands.add(snap_up(by1 + LOOP_LANE_GAP) + KNOT_H // 2)
            obst = ()
        for k in obst:
            if k in ignore:
                continue
            bx0, by0, bx1, by1 = self.view.box(k)
            if bx1 < lo or bx0 > hi:
                continue
            cands.add(int(by1 + LANE_GAP + KNOT_H / 2))
            cands.add(int(by0 - LANE_GAP - KNOT_H / 2))
        # a lane already taken there pushes the candidate just past it (above and below): a merge that must
        # pass over a node whose lanes already hug it still gets a lane outside them
        # (a wire with two or more reroutes only occupies the level between its first and last one)
        clo, chi = lo, hi
        if cnt >= 2 and loop_ends is None and x1 > x0:
            clo, chi = x0 + KNOT_LEAD - LANE_PAD, x1 - KNOT_TAIL + KNOT_W + LANE_PAD
        taken = [ly for (a, b, ly) in self.lanes if a < chi and b > clo]
        for _ in range(3):
            more = set()
            for c in cands:
                for ly in taken:
                    if abs(ly - c) < 20:
                        more.update((ly - 24, ly + 24))
            if more <= cands:
                break
            cands |= more
        # a level already used by a wire whose run lies elsewhere (the runs never meet) is tried before a
        # candidate close to it: reroutes of neighbouring wires stand on one level, not on a staircase
        reuse = sorted({ly for (a, b, ly) in self.lanes if not (a < chi and b > clo)})
        reuse = [ly for ly in reuse if not any(abs(t - ly) < 20 for t in taken)]
        out = []
        for c in sorted(cands, key=lambda c: (abs(c - yref), c > yref)):
            if any(abs(ly - c) < 20 for ly in taken):
                continue
            for ly in reuse:
                if abs(ly - c) <= LANE_REUSE and ly not in out:
                    out.append(ly)
            if c not in out:
                out.append(c)
            if len(out) >= 24:
                break
        if loop_ends is not None:
            # the reroutes of a loop-back wire stand over (under) the END pins, so the lane must clear the end
            # nodes' whole height by LOOP_LANE_GAP (rule 5a): a lane taken from the top of some node in the
            # middle (a Self right beside the target) can fall inside an end node's rows - the reroute would
            # sit on the node and resolve_overlaps would push it down across everything
            ends = [self.view.box(k) for k in loop_ends if self.n(k).kind != "knot"]
            half = KNOT_H // 2
            out = [c for c in out if all(c + half + LOOP_LANE_GAP <= by0 or c - half - LOOP_LANE_GAP >= by1
                                         for (_bx0, by0, _bx1, by1) in ends)]
        return out

    def lane_below(self, x0, x1, ytop):
        """The first free band under ytop across [x0, x1]: below the nodes stacked right under the wire, not
        below everything in that column (a block packed further down must not pull the lane to itself)."""
        lo, hi = min(x0, x1), max(x0, x1)
        boxes = []
        for k in self.obstacles():
            bx0, by0, bx1, by1 = self.view.box(k)
            if bx1 < lo or bx0 > hi or by1 < ytop - KNOT_H:
                continue
            boxes.append((by0, by1))
        bottom = ytop
        for by0, by1 in sorted(boxes):
            if by0 - bottom >= 2 * LANE_GAP + KNOT_H:
                break
            bottom = max(bottom, by1)
        lane = int(bottom + LANE_GAP + KNOT_H / 2)
        changed = True
        while changed:
            changed = False
            for (a, b, ly) in self.lanes:
                if a < hi and b > lo and abs(ly - lane) < 20:
                    lane = ly + 24
                    changed = True
        return lane

    def make_knot(self, e):
        self.knot_seq = getattr(self, "knot_seq", 0) + 1     # not len(new_knots): a dropped knot frees no number
        key = "K2Node_Knot_KS%d" % self.knot_seq
        n = Node(key, "K2Node_Knot")
        n.guid = new_guid()
        sp = self.n(e.src).pin(e.spin)
        cat = sp.cat if sp else e.cat
        n.pins = [Pin(key=new_guid(), name="InputPin", label="", out=False, cat=cat, subcat="", subobj="",
                      container="None", default="", hidden=False, advanced=False, ignored=True, links=[]),
                  Pin(key=new_guid(), name="OutputPin", label="", out=True, cat=cat, subcat="", subobj="",
                      container="None", default="", hidden=False, advanced=False, ignored=False, links=[])]
        n.kind = "knot"
        measure(n)
        self.g.nodes[key] = n
        self.scope.add(key)
        self.new_knots.append({"key": key, "edge": e})
        return key

    # -- packing ----------------------------------------------------------------------
    def frozen_units(self):
        """Clean chains (left as they are) as rigid blocks: connected parts of the frozen set with their knots.
        A part with no exec / pure node (a stray knot) stays where it is."""
        fz = self.frozen
        parent = {k: k for k in fz}

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a
        for e in self.g.logical:
            if e.src in fz and e.dst in fz:
                parent[find(e.src)] = find(e.dst)
                for kk in e.knots:
                    if kk in fz:
                        parent[find(kk)] = find(e.src)
        comps = defaultdict(list)
        for k in fz:
            comps[find(k)].append(k)
        return [sorted(c) for c in comps.values() if any(self.n(k).kind in ("exec", "pure") for k in c)]

    def pack_units(self):
        """Tetris: every block - a chain, or several chains one comment holds - moves as a whole so the blocks
        stand next to each other on shelves instead of where their roots happened to be. A block's box is its
        comment box (a chain without a comment keeps the same margin), PACK_GAP between boxes; blocks go
        in reading order to the highest free spot, then the leftmost, inside a shelf of
        max(PACK_MIN_W, widest block, sqrt(total area * PACK_ASPECT)). Pinned blocks stay: a block under a parent
        comment (that comment also holds foreign nodes) and a block exec-wired to nodes outside the scope.
        Runs before the wires are routed, so reroute lanes are planned at the final places."""
        g, view = self.g, self.view
        units = [[k for k in ch if k in self.pos] for ch in self.chains]
        units = [u for u in units if u] + self.frozen_units()
        if len(units) < 2:
            return
        owner = {k: i for i, u in enumerate(units) for k in u}
        root = list(range(len(units)))
        comp = {i: [i] for i in range(len(units))}

        def find(i):
            while root[i] != i:
                root[i] = root[root[i]]
                i = root[i]
            return i
        pinned = set()
        for e in g.logical:
            if e.cat == "exec" and (e.src in owner) != (e.dst in owner):
                pinned.add(owner[e.src] if e.src in owner else owner[e.dst])
            elif e.src in owner and e.dst in owner and find(owner[e.src]) != find(owner[e.dst]):
                # wired units (a merge into a node another chain placed, a shared getter) move as one block:
                # packed apart, the wire would run backwards or across other blocks
                a, b = sorted((find(owner[e.src]), find(owner[e.dst])))
                root[b] = a
                comp[a].extend(comp.pop(b))
        groups = list(getattr(self.o, "pack_groups", None) or [])
        mem = [{m for m in gr["members"] if m in owner} for gr in groups]
        for gr, ms in zip(groups, mem):
            if gr.get("grow"):
                pinned |= {owner[m] for m in ms}
        obst = [view.box(k) for k, n in g.nodes.items()
                if n.kind in ("exec", "pure", "knot") and k not in owner and k not in self.scope]
        obst += list(self.foreign_boxes)
        obst += [view.box(gr["key"]) for gr in groups if gr.get("grow") and gr.get("key")]
        pl, pt, pr, pb = COMMENT_PAD

        def rect_of(r):
            return rect_keys([k for i in comp[r] for k in units[i]])

        def rect_keys(keys):
            ks = set(keys)
            bs = [view.box(k) for k in keys]
            x0, y0 = min(b[0] for b in bs) - pl, min(b[1] for b in bs) - pt
            x1, y1 = max(b[2] for b in bs) + pr, max(b[3] for b in bs) + pb
            done = []                          # comment boxes inside the block, inner first (pad per level)
            for ms in sorted((ms for ms in mem if ms and ms <= ks), key=len):
                cb = [view.box(k) for k in ms] + [rr for (mm, rr) in done if mm <= ms]
                rr = (min(b[0] for b in cb) - pl, min(b[1] for b in cb) - pt,
                      max(b[2] for b in cb) + pr, max(b[3] for b in cb) + pb)
                done.append((ms, rr))
                x0, y0, x1, y1 = min(x0, rr[0]), min(y0, rr[1]), max(x1, rr[2]), max(y1, rr[3])
            return snap_down(x0), snap_down(y0), snap_up(x1), snap_up(y1)

        def label(r):
            ks = [k for i in comp[r] for k in units[i]]
            ex = [k for k in ks if self.n(k).kind == "exec"] or ks
            return self.n(min(ex, key=lambda k: (not self.n(k).event, self.n(k).y, self.n(k).x))).label()

        def translate(r, dx, dy):
            for i in comp[r]:
                for k in units[i]:
                    x, y = view.xy(k)
                    self.pos[k] = (x + dx, y + dy)
            self.packed.append((label(r), dx, dy))

        def is_dead(atoms):
            """a block made of unconnected chains only: it goes after the logic that runs"""
            ex = [k for i in atoms for k in units[i] if self.n(k).kind == "exec"]
            return bool(ex) and all(k in self.dead for k in ex)

        def pack_set(rs, with_obstacles):
            rects = {r: rect_of(r) for r in rs}
            fixed = [r for r in rs if any(i in pinned for i in comp[r])]
            movable = sorted((r for r in rs if r not in fixed),
                             key=lambda r: (is_dead(comp[r]), rects[r][1], rects[r][0]))
            if not movable:
                return 0
            base = [r for r in rs if not is_dead(comp[r])] or rs      # the shelf starts where the live logic is
            ax, ay = min(rects[r][0] for r in base), min(rects[r][1] for r in base)
            widest = max(rects[r][2] - rects[r][0] for r in rs)
            area = sum((rects[r][2] - rects[r][0]) * (rects[r][3] - rects[r][1]) for r in rs)
            width = snap_up(max(widest, PACK_MIN_W, math.sqrt(area * PACK_ASPECT)))
            items = [(r, rects[r][2] - rects[r][0], rects[r][3] - rects[r][1]) for r in movable]
            near = obst if with_obstacles or fixed else []
            spots = pack_rects(items, [rects[r] for r in fixed] + near, ax, ay, width, PACK_GAP)
            # already packed (an earlier run, or by hand): nothing overlaps and a repack would not be notably
            # tighter - keep it, so a second run does not reshuffle the shelf
            cur = [rects[r] for r in rs]
            clash = any(boxes_overlap(a, b, PACK_GAP) for i, a in enumerate(cur) for b in cur[i + 1:]) or \
                any(boxes_overlap(rects[r], o, PACK_GAP) for r in movable for o in near)
            new = [rects[r] for r in fixed] + [(x, y, x + rects[r][2] - rects[r][0], y + rects[r][3] - rects[r][1])
                                               for r, (x, y) in spots.items()]

            def area(rs_):
                return (max(b[2] for b in rs_) - min(b[0] for b in rs_)) * (max(b[3] for b in rs_) - min(b[1] for b in rs_))
            if not clash and area(cur) <= area(new) * PACK_KEEP:
                self.pack_kept += len(movable)
                return width
            for r, (x, y) in spots.items():
                if (x, y) != rects[r][:2]:
                    translate(r, x - rects[r][0], y - rects[r][1])
            return width

        # inside a wired block the chains keep their x (the wires between them stay left to right) but slide down
        # until their comment boxes stop overlapping; chains held by one comment slide together
        inner = [ms for gr, ms in zip(groups, mem) if ms and not gr.get("scope") and not gr.get("grow")]
        slid = 0
        for r in [r for r in comp if len(comp[r]) >= 2 and not any(i in pinned for i in comp[r])]:
            atoms = set(comp[r])
            croot = {i: i for i in atoms}

            def cfind(i):
                while croot[i] != i:
                    i = croot[i]
                return i
            for ms in inner:
                ai = sorted({owner[m] for m in ms} & atoms)
                outer = any(o is not ms and o < ms for o in inner)    # its inner comments may come apart
                if len(ai) >= 2 and not outer:
                    for a in ai[1:]:
                        croot[cfind(a)] = cfind(ai[0])
            clusters = defaultdict(list)
            for i in atoms:
                clusters[cfind(i)].append(i)
            if len(clusters) < 2:
                continue
            items = []
            for cl in clusters.values():
                keys = [k for i in cl for k in units[i]]
                ks = set(keys)
                items.append((rect_keys(keys), cl, any(ms <= ks for ms in inner), is_dead(cl)))
            # the logic that runs keeps its place, an unconnected chain wired to it slides out from under it
            items.sort(key=lambda it: (it[3], it[0][1], it[0][0]))
            placed = []
            for rc, cl, has, _dead in items:
                dy, again = 0, True
                while again:
                    again = False
                    cur = (rc[0], rc[1] + dy, rc[2], rc[3] + dy)
                    for pr_, phas in placed:
                        if (has or phas) and boxes_overlap(cur, pr_, PACK_GAP):
                            dy, again = pr_[3] + PACK_GAP - rc[1], True
                            break
                if dy:
                    for i in cl:
                        for k in units[i]:
                            x, y = view.xy(k)
                            self.pos[k] = (x, y + dy)
                    slid += 1
                placed.append(((rc[0], rc[1] + dy, rc[2], rc[3] + dy), has))
        if slid:
            self.notes.append(("info", "unstacked", "%d chain(s) inside wired blocks moved down so their comments "
                                                    "do not overlap" % slid, []))

        # a comment over several blocks keeps them together: pack them into one block first, inner comments first
        # (a comment over every block - the --comment box - is the final packing, so it minds the obstacles)
        width, nblocks = 0, len({find(i) for i in range(len(units))})
        for ms in sorted(mem, key=len):
            rs = sorted({find(owner[m]) for m in ms})
            if len(rs) < 2:
                continue
            last = len(rs) == len({find(i) for i in range(len(units))})
            w = pack_set(rs, last)
            width = w if last else width
            for r in rs[1:]:
                root[r] = rs[0]
                comp[rs[0]].extend(comp.pop(r))
        tops = sorted({find(i) for i in range(len(units))})
        if len(tops) >= 2:
            width = pack_set(tops, True)
        self.pack_blocks = [([k for i in comp[r] for k in units[i]], any(i in pinned for i in comp[r])) for r in tops]
        self.pack_rect = rect_keys
        self.pack_obst = obst
        if self.packed:
            self.notes.append(("info", "packed", "%d block(s) packed next to each other on a %d px wide shelf; moved: %s"
                               % (nblocks, width, ", ".join(sorted({p[0] for p in self.packed})[:8])), []))
        elif self.pack_kept:
            self.notes.append(("info", "pack_kept", "%d block(s) already stand packed - left in place" % nblocks, []))

    def settle_blocks(self):
        """The reroute lanes are laid after the packing, and a lane under a chain grows its block (and comment)
        box into the block below. Blocks slide down in reading order - x kept, every node and reroute of the
        block by the same amount, so the wires inside stay as they are - until the boxes keep PACK_GAP again.
        Pinned blocks stay and the others go around them."""
        blocks = getattr(self, "pack_blocks", None)
        if not blocks or len(blocks) < 2:
            return
        owner = {k: i for i, (ks, _) in enumerate(blocks) for k in ks}
        knots = defaultdict(set)

        def add(e, ks):
            a, b = owner.get(e.src), owner.get(e.dst)
            if a is not None and b is not None and a != b:
                return
            bi = a if a is not None else b
            if bi is not None:
                knots[bi].update(k for k in ks if k in self.pos)
        for e in self.g.logical:
            add(e, e.knots)
        for e, ks in self.edge_rewrites:
            add(e, ks)
        rects = [self.pack_rect(list(ks) + sorted(knots[i])) for i, (ks, _) in enumerate(blocks)]
        order = sorted(range(len(blocks)), key=lambda i: (not blocks[i][1], rects[i][1], rects[i][0]))
        placed = [r for r in self.pack_obst if not any(boxes_overlap(r, rc) for rc in rects)]
        slid = []
        for i in order:
            rc, dy = rects[i], 0
            if not blocks[i][1]:
                again = True
                while again:
                    again = False
                    cur = (rc[0], rc[1] + dy, rc[2], rc[3] + dy)
                    for pr in placed:
                        if boxes_overlap(cur, pr, PACK_GAP):
                            dy, again = pr[3] + PACK_GAP - rc[1], True
                            break
            if dy:
                for k in list(blocks[i][0]) + sorted(knots[i]):
                    x, y = self.view.xy(k)
                    self.pos[k] = (x, y + dy)
                slid.append(self.n(blocks[i][0][0]).label())
            placed.append((rc[0], rc[1] + dy, rc[2], rc[3] + dy))
        if slid:
            self.notes.append(("info", "settled", "%d block(s) slid down so their reroute lanes stay clear of the "
                                                  "block below: %s" % (len(slid), ", ".join(slid[:6])), []))

    # -- post passes ----------------------------------------------------------------
    def resolve_overlaps(self):
        keys = [k for k in self.pos if self.n(k).kind != "comment"]
        for _ in range(400):
            moved = False
            keys.sort(key=lambda k: (self.pos[k][1], self.pos[k][0]))
            for i, a in enumerate(keys):
                ba = self.view.box(a)
                for b in keys[i + 1:]:
                    bb = self.view.box(b)
                    if bb[1] > ba[3] + 8:
                        break
                    if boxes_overlap(ba, bb, 8):
                        nx, _ = self.pos[b]
                        ny = ba[3] + GAP_V
                        self.pos[b] = (nx, snap_up(ny) if self.grid else int(ny))
                        self.notes.append(("info", "pushed", "pushed %s down to clear %s"
                                           % (self.n(b).label(), self.n(a).label()), [a, b]))
                        moved = True
                        break
                if moved:
                    break
            if not moved:
                return

    def anchor_bbox(self):
        orig = [self.n(k) for k in self.scope if self.n(k).kind != "comment" and not k.startswith("K2Node_Knot_KS")]
        if not orig:
            return
        ox, oy = min(n.x for n in orig), min(n.y for n in orig)
        nx = min(self.pos[k][0] for k in self.pos)
        ny = min(self.pos[k][1] for k in self.pos)
        dx, dy = snap(ox - nx), snap(oy - ny)
        for k in list(self.pos):
            x, y = self.pos[k]
            self.pos[k] = (x + dx, y + dy)


def boxes_overlap(a, b, margin=0):
    return a[0] < b[2] + margin and b[0] < a[2] + margin and a[1] < b[3] + margin and b[1] < a[3] + margin


def box_contains(a, b):
    return a[0] <= b[0] and a[1] <= b[1] and b[2] <= a[2] and b[3] <= a[3]


def pack_rects(items, obstacles, x0, y0, width, gap):
    """Bottom-left first fit: every item (id, w, h), in order, goes to the highest free spot (then the leftmost)
    inside the shelf [x0, x0 + width] that keeps `gap` from every obstacle and every item placed before.
    Spots are on the 16 px grid when x0 / y0 are. Returns {id: (x, y)}."""
    lo, hi = x0 - gap, x0 + width + gap
    placed = [r for r in obstacles if r[2] > lo and r[0] < hi and r[3] > y0 - gap]
    res = {}
    for key, w, h in items:
        xs = sorted({x0} | {snap_up(r[2] + gap) for r in placed if x0 < snap_up(r[2] + gap) <= x0 + width - w})
        ys = sorted({y0} | {snap_up(r[3] + gap) for r in placed if snap_up(r[3] + gap) > y0})
        spot = None
        for y in ys:
            near = [r for r in placed if r[1] < y + h + gap and r[3] > y - gap]
            for x in xs:
                rect = (x, y, x + w, y + h)
                if not any(boxes_overlap(rect, r, gap) for r in near):
                    spot = (x, y)
                    break
            if spot:
                break
        res[key] = spot
        placed.append((spot[0], spot[1], spot[0] + w, spot[1] + h))
    return res


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------
def unconnected_cut(g, unconnected):
    """(nodes of the unconnected chains, reroutes on wires between them and the rest): what no other comment
    may hold - the unconnected chain stands apart under its own red comment."""
    dead = set()
    for _, nodes in unconnected or ():
        dead |= nodes
    cross = {kk for e in g.logical if (e.src in dead) != (e.dst in dead) for kk in e.knots}
    return dead, cross - dead


def unconnected_anchors(g, scope, unconnected, dead):
    """[(nodes, anchors)]: for every unconnected chain wired to the running logic of the scope (an event output
    feeds it, it feeds a node that runs), the running nodes it is wired to."""
    res = []
    for _, nodes in unconnected or ():
        logic = {k for k in nodes if g.nodes[k].kind in ("exec", "pure")}
        anchors = set()
        for e in g.logical:
            for a, b in ((e.src, e.dst), (e.dst, e.src)):
                if a in logic and b in scope and b not in dead and g.nodes[b].kind in ("exec", "pure"):
                    anchors.add(b)
        if anchors:
            res.append((set(nodes), anchors))
    return res


def nest_unconnected(g, view, groups, docks, rewrites=()):
    """A red unconnected chain wired to the running logic goes inside the comment of that logic (the user's
    rule: it is related, even if nothing runs it): the smallest comment holding a node it is wired to whose
    running nodes span the red chain's width (else the box would grow over the neighbouring fragment), or the
    --comment box around the whole scope. Unwired chains stay outside every comment."""
    for nodes, anchors in docks or ():
        dk = [k for k in nodes if g.nodes[k].kind in ("exec", "pure")]
        db = bbox(view, dk)
        if not db:
            continue
        cands = []
        for gr in groups:
            if gr.get("dead") or gr.get("grow") or not (anchors & gr["members"]):
                continue
            lb = bbox(view, [m for m in gr["members"] if m in g.nodes and g.nodes[m].kind in ("exec", "pure")
                             and m not in nodes])
            if lb and (gr.get("scope") or (db[0] >= lb[0] - GRID and db[2] <= lb[2] + GRID)):
                cands.append(((lb[2] - lb[0]) * (lb[3] - lb[1]), gr))
        if not cands:
            continue
        gr = min(cands, key=lambda t: t[0])[1]
        knots = set()
        for e in g.logical:
            if (e.src in nodes) != (e.dst in nodes) and (e.src in gr["members"] or e.dst in gr["members"]):
                knots.update(e.knots)
        for e, ks in rewrites:
            if (e.src in nodes) != (e.dst in nodes) and (e.src in gr["members"] or e.dst in gr["members"]):
                knots.update(ks)
        gr["members"] = set(gr["members"]) | set(nodes) | knots
        print("unconnected chain %s is wired to %s - its red comment goes inside %r"
              % (g.nodes[min(dk, key=lambda k: view.xy(k))].label(),
                 ", ".join(sorted(g.nodes[a].label() for a in anchors)[:3]), gr["text"][:38]))


def comment_groups(g, view_before, scope, args, classes, unconnected=()):
    """The comments the run is responsible for, decided before the layout (the packing keeps every comment's
    chains together): owned / parent comments of the scope plus --comment / --group requests, plus a red
    UNCONNECTED_TEXT comment around every unconnected chain of the scope (take_unconnected).
    A dict per comment: key (None = new), text, members, existing, grow (parent: only grows), old_color,
    want (explicit colour or ""), scope (True: the --comment box around the whole scope), dead (the red one)."""
    groups = []
    dead, cross = unconnected_cut(g, unconnected)

    def strip(gr):
        """a comment over live logic lets go of the unconnected chain; one over nothing else keeps it (nested)"""
        logic = {m for m in gr["members"] if g.nodes[m].kind in ("exec", "pure")}
        if dead and not gr.get("dead") and logic - dead and logic & dead:
            gr["members"] = set(gr["members"]) - dead - cross
        if dead and not gr.get("dead"):        # nesting is decided after the layout (nest_unconnected)
            gr["members"] = {m for m in gr["members"] if g.nodes[m].kind != "comment"
                             or g.nodes[m].comment["text"].strip().lower() != UNCONNECTED_TEXT}
    for k, n in g.nodes.items():
        if n.kind != "comment" or not n.comment.get("w") or args.keep_comments:
            continue
        cls = classes.get(k)
        if cls not in ("owned", "parent"):
            continue
        members = comment_members(g, view_before, k)
        if cls == "owned":
            # nodes of other chains that only pass under the box stay where they are, out of the refit box
            passers = {m for m in members if m not in scope and g.nodes[m].kind != "comment"}
            if passers:
                members -= passers
                logic = [m for m in passers if g.nodes[m].kind in ("exec", "pure")]
                if logic:
                    print("comment %r: %d node(s) of another chain only passed under it - left out: %s"
                          % (n.comment["text"][:38], len(logic),
                             ", ".join(sorted(g.nodes[m].label() for m in logic)[:5])))
        groups.append({"key": k, "text": n.comment["text"], "members": members,
                       "existing": True, "old_color": n.comment.get("color", ""), "want": "",
                       "grow": cls == "parent"})
    for gr in groups:
        strip(gr)
    untangle_members(g, groups)

    def add_group(text, members, color, whole=False):
        """A requested comment whose text an owned / parent comment already has reuses that comment."""
        for gr in groups:
            if gr["existing"] and gr["text"].strip().lower() == text.strip().lower():
                gr["members"] = set(gr["members"]) | set(members)
                gr["want"] = color or gr["want"]
                gr["scope"] = gr.get("scope") or whole
                return
        groups.append({"key": None, "text": text, "members": set(members), "existing": False, "old_color": "",
                       "want": color, "scope": whole})

    if args.comment:
        add_group(args.comment, scope, args.color, whole=True)
    for spec in args.group or []:
        text, mem, color = parse_group(g, spec, scope)
        mem = add_providers(g, mem) if args.group_providers else own_providers(g, mem)
        add_group(text, mem, color or args.color)
    for gr in groups:
        strip(gr)
    red = hex_linear(UNCONNECTED_COLOR)
    for _, nodes in unconnected or ():
        logic = {m for m in nodes if g.nodes[m].kind in ("exec", "pure")}
        again = [gr for gr in groups if gr["existing"] and gr["text"].strip().lower() == UNCONNECTED_TEXT
                 and {m for m in gr["members"] if g.nodes[m].kind in ("exec", "pure")} & logic]
        if again:                              # a second run: the red comment is already there
            gr = again[0]
            gr["members"] = set(gr["members"]) | nodes
            gr["want"], gr["dead"] = gr["want"] or red, True
        else:
            groups.append({"key": None, "text": UNCONNECTED_TEXT, "members": set(nodes), "existing": False,
                           "old_color": "", "want": red, "scope": False, "dead": True})
    return groups


def untangle_members(g, groups):
    """A comment drawn over spaghetti also holds nodes of another chain that only passed under its box. Split
    every owned comment's nodes into wired pieces; the comment keeps the pieces with an event / entry (else the
    biggest one) and every piece of the same exec chains (same roots). A piece of other chains moves to the
    owned comment that holds most of those chains' nodes, or leaves the comment. Otherwise the refit box would
    stretch over both chains after the layout."""
    owned = [gr for gr in groups if gr["existing"] and not gr.get("grow")]
    if not owned:
        return
    adj = defaultdict(set)
    for e in g.logical:
        path = [e.src] + list(e.knots) + [e.dst]
        for a, b in zip(path, path[1:]):
            adj[a].add(b)
            adj[b].add(a)
    back, fwd = exec_links(g)

    def roots(keys):
        return chain_starts(g, keys, back, fwd)
    for gr in owned:
        nodes = {m for m in gr["members"] if g.nodes[m].kind != "comment"}
        # a reroute knot on no wire is litter: the layout leaves it where it is, so it would stretch the box
        stray = {m for m in nodes if g.nodes[m].kind == "knot" and not adj[m]}
        if stray:
            gr["members"] = set(gr["members"]) - stray
            nodes -= stray
        comps, seen = [], set()
        for s in sorted(nodes):
            if s in seen:
                continue
            comp, stack = set(), [s]
            while stack:
                k = stack.pop()
                if k in seen:
                    continue
                seen.add(k)
                comp.add(k)
                stack.extend(x for x in adj[k] if x in nodes and x not in seen)
            comps.append(comp)
        if len(comps) < 2:
            continue
        keep = [c for c in comps if any(g.nodes[m].event for m in c)] or [max(comps, key=len)]
        kept_roots = roots(set().union(*keep))
        for comp in comps:
            if any(comp is c for c in keep):
                continue
            rs = roots(comp)
            if not rs or rs & kept_roots:
                continue                       # a fragment of the comment's own chains
            gr["members"] = set(gr["members"]) - comp
            home = [o for o in owned if o is not gr and roots({m for m in o["members"]
                                                               if g.nodes[m].kind != "comment"}) & rs]
            if home:
                best = max(home, key=lambda o: len(o["members"]))
                best["members"] = set(best["members"]) | comp
                print("comment %r: %d node(s) of another chain only passed under it - they go to %r"
                      % (gr["text"][:38], len(comp), best["text"][:38]))
            else:
                print("comment %r: %d node(s) of another chain only passed under it - left out"
                      % (gr["text"][:38], len(comp)))


def plan_comments(g, view_before, view_after, groups):
    """Rectangles for the comments of comment_groups() at the new positions: refit owned comments whose nodes
    moved, grow parent comments that no longer hold their nodes, add the requested ones. Returns a list of
    dicts (key, guid, text, x, y, w, h, existing, kept, members, old_color, want, grow)."""
    res = []
    pad_l, pad_t, pad_r, pad_b = COMMENT_PAD

    def area(gr):
        bb = bbox(view_after, [m for m in gr["members"] if g.nodes[m].kind != "comment"])
        return (bb[2] - bb[0]) * (bb[3] - bb[1]) if bb else 0
    rects = {}
    # inner first; the red "unconnected" comment goes inside a human comment over the same nodes
    for gr in sorted(groups, key=lambda gr: (area(gr), not gr.get("dead"))):
        boxes = []
        core = bbox(view_after, [m for m in gr["members"] if g.nodes[m].kind not in ("comment", "knot")])
        for m in gr["members"]:
            if g.nodes[m].kind == "comment":
                if m in rects:
                    boxes.append(rects[m])
                continue
            b = view_after.box(m)
            # a knot left far from the comment's nodes (a lane of another wire) must not stretch the box over
            # other chains; the chain's own lanes run beside its nodes, within LANE_REACH below / above
            if g.nodes[m].kind == "knot" and core and not boxes_overlap(
                    b, (core[0], core[1] - LANE_REACH, core[2], core[3] + LANE_REACH), GAP_EXEC):
                continue
            boxes.append(b)
        # a comment around nodes that already have an inner comment must wrap that comment too
        inner = []
        for other in res:
            if other["members"] and other["members"] <= gr["members"] \
                    and (other.get("key") is None or other.get("key") != gr.get("key")):
                boxes.append((other["x"], other["y"], other["x"] + other["w"], other["y"] + other["h"]))
                inner.append(other)
        if not boxes:
            continue
        on = g.nodes[gr["key"]] if gr["key"] else None
        # UE draws a comment with a lower CommentDepth behind: the outer one goes one below its inner ones
        depth = on.comment.get("depth", -1) if on is not None else -1
        if inner:
            depth = min(depth, min(o["depth"] for o in inner) - 1)
        item = {"key": gr["key"], "guid": g.nodes[gr["key"]].guid if gr["key"] else new_guid(),
                "text": gr["text"], "existing": gr["existing"], "kept": False, "members": set(gr["members"]),
                "old_color": gr.get("old_color", ""), "want": gr.get("want", ""), "grow": gr.get("grow", False),
                "depth": depth}
        if on is not None and not gr.get("grow"):
            # owned comment: refit only if its nodes moved or no longer fit (title bar on top)
            nodes_in = [m for m in gr["members"] if g.nodes[m].kind != "comment"]
            moved = any(view_after.xy(m) != view_before.xy(m) for m in nodes_in)
            fits = (min(b[0] for b in boxes) >= on.x + 8 and min(b[1] for b in boxes) >= on.y + 32
                    and max(b[2] for b in boxes) <= on.x + on.w - 8 and max(b[3] for b in boxes) <= on.y + on.h - 8)
            if fits and not moved:
                item.update(x=on.x, y=on.y, w=on.w, h=on.h, kept=True)
                rects[gr["key"]] = (on.x, on.y, on.x + on.w, on.y + on.h)
                res.append(item)
                continue
        x0 = min(b[0] for b in boxes) - pad_l
        y0 = min(b[1] for b in boxes) - pad_t
        x1 = max(b[2] for b in boxes) + pad_r
        y1 = max(b[3] for b in boxes) + pad_b
        if gr.get("grow"):                 # parent comment: never shrink, it also holds foreign nodes
            if x0 >= on.x and y0 >= on.y and x1 <= on.x + on.w and y1 <= on.y + on.h:
                item.update(x=on.x, y=on.y, w=on.w, h=on.h, kept=True)   # still fits: exactly as it was
                res.append(item)
                continue
            x0, y0 = min(x0, on.x), min(y0, on.y)
            x1, y1 = max(x1, on.x + on.w), max(y1, on.y + on.h)
        x0, y0 = snap_down(x0), snap_down(y0)
        item.update(x=x0, y=y0, w=snap_up(x1 - x0), h=snap_up(y1 - y0))
        if gr["key"]:
            rects[gr["key"]] = (x0, y0, x0 + item["w"], y0 + item["h"])
        res.append(item)
    return res


def comment_changed(g, c):
    """Does the planned comment differ from the one in the graph (rectangle or colour)?"""
    if not c.get("key"):
        return True
    on = g.nodes[c["key"]]
    return (c["x"], c["y"], c["w"], c["h"]) != (on.x, on.y, on.w, on.h) or not same_color(
        c.get("color", ""), c.get("old_color", "")) or c.get("depth", -1) != on.comment.get("depth", -1)


def exec_reaching(g, targets):
    """Exec nodes from which one of targets can be reached (targets included)."""
    back = defaultdict(list)
    for e in g.logical:
        if e.cat == "exec":
            back[e.dst].append(e.src)
    seen, stack = set(), list(targets)
    while stack:
        k = stack.pop()
        if k in seen:
            continue
        seen.add(k)
        stack.extend(back.get(k, []))
    return seen


def parse_group(g, spec, scope):
    """--group "Text[|colour]=sel,sel,A..B,@Event": a selector is a NodeGuid, T3D name or title (every match
    inside the scope, else the first match in the graph); A..B is the exec segment from A to B (both included);
    @Event is the whole exec chain of an event / function entry. Returns (text, members, colour)."""
    if "=" not in spec:
        raise SystemExit("--group expects \"Text=sel,sel\", \"Text=From..To\" or \"Text=@Event\"")
    text, sels = spec.split("=", 1)
    color = ""
    if "|" in text:
        text, col = text.rsplit("|", 1)
        color = parse_color(col)

    def resolve(sel):
        hits = g.find(sel.strip())
        if not hits:
            raise SystemExit("--group: no node matches %r" % sel.strip())
        inside = [h for h in hits if h in scope]
        return inside or hits[:1]

    mem = set()
    for s in sels.split(","):
        if not s.strip():
            continue
        if s.strip().startswith("@"):
            hits = g.find_event(s.strip()[1:])
            if not hits:
                raise SystemExit("--group: %r is not an exec / event node" % s.strip())
            mem |= exec_reachable(g, ([h for h in hits if h in scope] or hits)[:1])
        elif ".." in s:
            a, b = s.split("..", 1)
            ka, kb = resolve(a)[0], resolve(b)[0]
            seg = exec_reachable(g, [ka]) & exec_reaching(g, [kb])
            if not seg:
                raise SystemExit("--group: %s does not lead to %s through exec wires" % (a.strip(), b.strip()))
            mem |= seg
        else:
            mem.update(resolve(s))
    return text.strip(), mem, color


def own_providers(g, keys):
    """keys + pure nodes that feed only nodes of keys (they sit next to them) + knots on wires inside."""
    keys = set(keys)
    fan = defaultdict(set)
    for e in g.logical:
        if e.cat != "exec":
            fan[e.src].add(e.dst)
    changed = True
    while changed:
        changed = False
        for k, outs in fan.items():
            if k not in keys and g.nodes[k].kind == "pure" and outs and outs <= keys:
                keys.add(k)
                changed = True
    for e in g.logical:
        if e.src in keys and e.dst in keys:
            keys.update(e.knots)
    return keys


WHITE = "(R=1.000000,G=1.000000,B=1.000000,A=1.000000)"


def comment_t3d(c, name):
    color = c.get("color") or WHITE
    text = c["text"].replace("\\", "\\\\").replace('"', '\\"')
    return "\n".join([
        'Begin Object Class=/Script/UnrealEd.EdGraphNode_Comment Name="%s"' % name,
        "   CommentColor=%s" % color,
        "   NodePosX=%d" % c["x"],
        "   NodePosY=%d" % c["y"],
        "   NodeWidth=%d" % c["w"],
        "   NodeHeight=%d" % c["h"],
        '   NodeComment="%s"' % text,
    ] + (["   CommentDepth=%d" % c["depth"]] if c.get("depth", -1) != -1 else []) + [
        "   NodeGuid=%s" % c["guid"],
        "End Object",
    ])


def parse_color(s):
    """--color / per-group colour: "" or "auto" (by topic), a topic id ("health"), "#rrggbb" (sRGB),
    "R,G,B[,A]" (FLinearColor, 0-1 or 0-255) or a T3D "(R=..,G=..,B=..,A=..)"."""
    s = (s or "").strip()
    if not s or s.lower() == "auto":
        return ""
    if s.lower() in TOPIC_BY_ID:
        return "topic:" + s.lower()
    if s.startswith("#"):
        return hex_linear(s)
    if s.startswith("(R="):
        return s
    try:
        parts = [float(v) for v in s.split(",")]
    except ValueError:
        raise SystemExit("colour %r: use auto, a topic (%s), #rrggbb or R,G,B[,A]" % (s, ", ".join(TOPIC_BY_ID)))
    if any(v > 1.0 for v in parts):
        parts = [v / 255.0 for v in parts]
    while len(parts) < 4:
        parts.append(1.0)
    return "(R=%.6f,G=%.6f,B=%.6f,A=%.6f)" % tuple(parts[:4])


# ---------------------------------------------------------------------------
# Comment colours: one colour per topic of the logic
# ---------------------------------------------------------------------------
# Every comment about shooting is red, every one about health green, and so on. The topic comes from the
# comment text first (weight 3 per word), then from the titles of the nodes inside (1 per node). A keyword
# ending in * is a prefix (Russian stems, English word families), any other keyword must match a whole word.
# Words come from CamelCase / snake_case splitting, plus every pair of neighbours glued ("Primary"+"Input").
# Colours are sRGB here; T3D stores FLinearColor.
TOPICS = [
    ("shooting", "стрельба / оружие", "#e03c3c",
     "стрел* выстрел* оруж* курок* курк* патрон* перезаряд* прицел* отдач* лазер* "
     "fire fired firing shoot* shot shots weapon* gun guns ammo* reload* "
     "projectile* bullet* muzzle* recoil* aim aiming laser*"),
    ("damage", "урон / защита", "#f08c28",
     "урон* повреж* попадан* удар* взрыв* щит* брон* импакт* damage* impact* explo* hurt* armor* armour* "
     "shield*"),
    ("health", "здоровье / ремонт", "#3cb44b",
     "здоров* хп лечен* лечит* аптеч* жизн* смерт* умер* умира* регенерац* ремонт* почин* health* hp heal* "
     "medkit* life lives alive dead death* die dies regen* repair* revive* respawn*"),
    ("resources", "ресурсы / топливо / энергия", "#1fa89a",
     "топлив* энерг* ресурс* заряд* батаре* руд* валют* деньг* кредит* голод* жажд* мана* выносливост* "
     "fuel* energy* resource* battery* charge* ore ores currency* money credit* stamina* hunger* "
     "thirst* mana*"),
    ("movement", "движение / прыжок / полёт", "#3c78dc",
     "движ* двига* перемещ* скорост* прыж* прыг* гравит* полет* полёт* бег* ходьб* замедл* ускор* телепорт* "
     "транспорт* move* moving movement* velocity* speed* jump* gravity* fly* flying flight* sprint* "
     "walk* dash* slow* teleport* vehicle* launch* climb* swim* crouch*"),
    ("ui", "интерфейс / подсказки", "#9b5bd6",
     "интерфейс* худ виджет* подсказ* меню* экран* курсор* маркер* надпис* текст* иконк* ui hud widget* tip "
     "tips hint* menu* screen* cursor* marker* crosshair* prompt* label* text tooltip* notification* popup* "
     "icon* viewport* progressbar*"),
    ("interaction", "взаимодействие / фокус", "#e6c229",
     "взаимод* интеракт* фокус* трейс* подобр* использ* открыт* двер* кнопк* рычаг* interact* focus* trace* "
     "pickup* pick use using grab* overlap* door* button* lever*"),
    ("inventory", "инвентарь / экипировка", "#a0703c",
     "инвентар* предмет* экипир* снаряж* одежд* надева* надет* снима* снят* слот* рюкзак* лут* inventory* "
     "item items equip* equipment* outfit* cloth* clothes slot slots backpack* loot*"),
    ("audio", "звук", "#2ec4e6",
     "звук* музык* аудио* шум* sound* audio* music* fmod* wwise* sfx voice*"),
    ("vfx", "визуал / материалы / видимость", "#e86fb6",
     "эффект* партикл* частиц* материал* прозрачн* видим* невидим* свечен* подсвет* анимац* визуал* "
     "effect* vfx fx niagara* particle* material* opacity* transparen* visib* glow* highlight* outline* "
     "anim* animation* montage* decal* light* colour* color*"),
    ("ai", "враги / ИИ", "#c23c9a",
     "враг* противник* бот* моб* ии патрул* enemy* enemies bot bots mob mobs ai "
     "npc* patrol* perception* statetree* behavior* behaviour* blackboard* pathfind* navmesh*"),
    ("save", "сохранение / загрузка", "#6f8296",
     "сохран* загруз* сейв* лоад* save* saved saving load* loaded loading persist* serializ*"),
    ("quest", "квесты / туториал", "#8f9a2c",
     "квест* задан* задач* туториал* обучен* диалог* сюжет* quest* task* tutorial* dialog* "
     "objective* story*"),
]
TOPIC_BY_ID = {t[0]: t for t in TOPICS}
# colours for comments with no topic (BeginPlay, Tick, a mixed chain): soft tones no topic uses
SPARE_COLORS = ["#b7a6d9", "#d9c3a0", "#a6d9c3", "#a6c3d9", "#d0d08c", "#e0b4a0", "#b4c8a0", "#d9a6c3",
                "#8cb4b4", "#c8a0a0", "#a0a0c8", "#c8b48c"]
# lifecycle entry points say nothing about the logic: their comment gets a spare colour unless its text names
# a topic (compared without spaces and the "Event" prefix)
ABSTRACT_EVENTS = {"beginplay", "receivebeginplay", "tick", "receivetick", "endplay", "receiveendplay",
                   "destroyed", "receivedestroyed", "constructionscript", "userconstructionscript", "construct",
                   "preconstruct", "oninitialized", "initialize", "init", "possessed", "unpossessed",
                   "postinitializecomponents", "activate", "deactivate"}
WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[А-ЯЁа-яё]+|\d+")
_TOPIC_KW = [(t[0], [(k[:-1], True) if k.endswith("*") else (k, False) for k in t[3].split()]) for t in TOPICS]


def srgb_to_linear(c):
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def linear_to_srgb(c):
    c = min(max(c, 0.0), 1.0)
    return c * 12.92 if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


def hex_linear(h, a=1.0):
    h = h.lstrip("#")
    if len(h) != 6:
        raise SystemExit("colour #%s: use #rrggbb" % h)
    r, g, b = (srgb_to_linear(int(h[i:i + 2], 16) / 255.0) for i in (0, 2, 4))
    return "(R=%.6f,G=%.6f,B=%.6f,A=%.6f)" % (r, g, b, a)


def color_tuple(s):
    """'(R=..,G=..,B=..,A=..)' -> (r, g, b, a) linear, None for the default (white)."""
    if not s:
        return None
    kv = dict(re.findall(r"([RGBA])=([-\d.eE]+)", s))
    try:
        return tuple(float(kv.get(c, "1")) for c in "RGBA")
    except ValueError:
        return None


def color_hex(s):
    """FLinearColor T3D string -> '#rrggbb' for the SVG preview (white when unset)."""
    t = color_tuple(s) or (1.0, 1.0, 1.0, 1.0)
    return "#%02x%02x%02x" % tuple(int(round(linear_to_srgb(c) * 255)) for c in t[:3])


def is_neutral(s):
    """Unset, white, grey or black: nobody picked this colour for a topic (most project comments are
    black at 50 % - the editor default here)."""
    t = color_tuple(s)
    return t is None or max(t[:3]) - min(t[:3]) < 0.06


def same_color(a, b):
    ta, tb = color_tuple(a), color_tuple(b)
    if ta is None or tb is None:
        return ta is None and tb is None
    return all(abs(x - y) < 0.02 for x, y in zip(ta[:3], tb[:3]))


def words_of(s):
    ws = [w.lower() for w in WORD_RE.findall(s or "")]
    return ws + [ws[i] + ws[i + 1] for i in range(len(ws) - 1)]


def topic_hits(words):
    """{topic: (number of words that hit it, index of the first hit)}"""
    res = {}
    for i, w in enumerate(words):
        for tid, kws in _TOPIC_KW:
            if any(w.startswith(k) if pre else w == k for k, pre in kws):
                cnt, first = res.get(tid, (0, i))
                res[tid] = (cnt + 1, first)
    return res


def is_abstract_event(n):
    key = re.sub(r"[^a-z]", "", (n.title or "").lower())
    if key.startswith("event"):
        key = key[5:]
    return key in ABSTRACT_EVENTS


def detect_topic(g, text, members):
    """(topic id or None, why): why is 'text', 'nodes', 'abstract' (lifecycle event, no topic in the text)
    or 'mixed' (nothing clear)."""
    hits = topic_hits(words_of(text))
    if hits:
        best = max(hits.items(), key=lambda kv: (kv[1][0], -kv[1][1]))
        return best[0], "text"
    nodes = [g.nodes[m] for m in members if m in g.nodes and g.nodes[m].kind in ("exec", "pure")]
    events = [n for n in nodes if n.event]
    if events and all(is_abstract_event(n) for n in events):
        return None, "abstract"
    score = defaultdict(int)
    for n in nodes:
        for tid in topic_hits(words_of(n.title)):
            score[tid] += 1
    ranked = sorted(score.items(), key=lambda kv: (-kv[1], [t[0] for t in TOPICS].index(kv[0])))
    if ranked and ranked[0][1] >= 2 and (len(ranked) == 1 or ranked[0][1] > ranked[1][1]):
        return ranked[0][0], "nodes"
    return None, "mixed"


def spare_color(text, used):
    """A soft colour no comment of the graph uses yet; the same text always gets the same one."""
    free = [c for c in (hex_linear(h) for h in SPARE_COLORS) if not any(same_color(c, u) for u in used)]
    h = zlib.crc32((text or "").strip().lower().encode("utf-8"))
    if free:
        return free[h % len(free)]
    hue = (h % 360) / 360.0                                  # palette exhausted: a soft colour from the text
    r, gg, b = colorsys.hsv_to_rgb(hue, 0.35, 0.85)
    return "(R=%.6f,G=%.6f,B=%.6f,A=1.000000)" % (srgb_to_linear(r), srgb_to_linear(gg), srgb_to_linear(b))


def assign_colors(g, view_before, comments, args):
    """Colour every planned comment (see TOPICS). An explicit colour wins; an existing comment keeps a colour
    somebody picked (unless --recolor) and a parent comment always keeps its colour; a neutral existing comment
    (white / black / grey) and every new one get their topic's colour - the colour this graph already uses for
    that topic, if any - or a spare colour no comment uses yet."""
    keep_all = getattr(args, "keep_colors", False)
    recolor = getattr(args, "recolor", False)
    overrides, used = {}, []
    planned = {c.get("key") for c in comments if c.get("key")}
    for k, n in sorted(g.nodes.items(), key=lambda kv: (kv[1].y, kv[1].x)):
        if n.kind != "comment":
            continue
        col = n.comment.get("color", "")
        if is_neutral(col) or (recolor and k in planned):
            continue
        used.append(col)
        t, _ = detect_topic(g, n.comment.get("text", ""), comment_members(g, view_before, k))
        if t and t not in overrides:
            overrides[t] = col                 # the graph already has a colour for this topic: reuse it
    for c in sorted(comments, key=lambda c: (c["y"], c["x"])):
        topic, why = detect_topic(g, c["text"], c["members"])
        want, old = c.get("want", ""), c.get("old_color", "")
        if want.startswith("topic:"):
            topic = want[6:]
            col, src = overrides.get(topic) or hex_linear(TOPIC_BY_ID[topic][2]), "explicit"
        elif want:
            col, src = want, "explicit"
        elif c.get("existing") and (c.get("grow") or keep_all or (not is_neutral(old) and not recolor)):
            col, src = old, "kept"
        elif topic:
            col, src = overrides.get(topic) or hex_linear(TOPIC_BY_ID[topic][2]), "topic"
        else:
            col, src = spare_color(c["text"], used), "spare"
        c["color"], c["color_src"] = col, src
        c["topic"] = topic or why
        if col and not is_neutral(col) and not any(same_color(col, u) for u in used):
            used.append(col)
    return comments


def bbox(view, keys):
    keys = list(keys)
    if not keys:
        return None
    bs = [view.box(k) for k in keys]
    return (min(b[0] for b in bs), min(b[1] for b in bs), max(b[2] for b in bs), max(b[3] for b in bs))


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def dangling_knots(g):
    """Reroutes that still link to something but lie on no wire of the logic: a loose end of a wire whose node on
    the other end was deleted (a knot with only an output into a knot / node, or a run of such knots). Nothing
    flows through them; _collapse_knots never sees them, so routing would never move them."""
    on_wire = {kk for e in g.logical for kk in e.knots}
    return {k for k, n in g.nodes.items() if n.kind == "knot" and k not in on_wire
            and any(ok in g.nodes for p in n.pins for (ok, _op) in p.links)}


def exec_gaps(g, view, keys):
    """exec_gap warnings (see gap_pairs)."""
    return [("warn", "exec_gap", "%s stands %d px right of %s with nothing in between (limit %d) - nodes are not a "
             "kilometre apart" % (g.nodes[d].label(), gap, g.nodes[s].label(), MAX_GAP), [s, d])
            for gap, s, d in gap_pairs(g, view, keys) if gap > MAX_GAP]


def gap_pairs(g, view, keys):
    """(gap, predecessor, node) for every exec node of keys: the empty space between it and its nearest predecessor.
    The space is measured along the wire's corridor (between the heights of the two exec pins, plus GAP_ROW) and
    only nodes of the target's own connected logic fill it: a merge after a long side branch or a row under a tall
    main line is fine, a node parked a screen away from the logic it continues is not. The target's own parameter
    column (pure nodes that feed only it) is part of the target, not of the gap."""
    keyset = set(keys)
    parent = {}

    def find(a):
        parent.setdefault(a, a)
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    fan, din = defaultdict(set), defaultdict(list)
    for e in g.logical:
        if e.src in keyset and e.dst in keyset:
            parent[find(e.src)] = find(e.dst)
        if e.cat != "exec":
            fan[e.src].add(e.dst)
            din[e.dst].append(e)
    boxes = {k: view.box(k) for k in keys if g.nodes[k].kind in ("exec", "pure")}
    by_comp = defaultdict(list)
    for k in boxes:
        by_comp[find(k)].append(k)
    best = {}
    for e in g.logical:
        if e.cat != "exec" or e.src == e.dst or e.src not in boxes or e.dst not in boxes:
            continue
        sb, db = boxes[e.src], boxes[e.dst]
        if db[0] < sb[2] + 16:                     # a loop back or a backward wire: exec_loop / exec_backward
            continue
        block, left, todo = {e.dst}, db[0], [e.dst]
        while todo:
            k = todo.pop()
            for de in din[k]:
                p = de.src
                if p in block or p not in boxes or g.nodes[p].kind != "pure" or not fan[p] <= block:
                    continue
                block.add(p)
                todo.append(p)
                if boxes[p][0] >= sb[2]:
                    left = min(left, boxes[p][0])
        y0, y1 = view.pin_abs(e.src, e.spin)[1], view.pin_abs(e.dst, e.dpin)[1]
        lo, hi = min(y0, y1) - GAP_ROW, max(y0, y1) + GAP_ROW
        edge = sb[2]
        for k in by_comp[find(e.dst)]:
            b = boxes[k]
            if k not in block and edge < b[2] <= left and b[3] > lo and b[1] < hi:
                edge = b[2]
        gap = left - edge
        if e.dst not in best or gap < best[e.dst][0]:
            best[e.dst] = (gap, e.src)
    return sorted(((gap, s, d) for d, (gap, s) in best.items()), key=lambda t: (-t[0], t[2]))


def gap_block(g, d, movable):
    """What slides left when node d stands a kilometre from its predecessor: d, everything it runs, their own
    parameters and the reroutes inside, plus the feeder chains that only flow into it (a chain nothing else
    reads from - an unconnected chain or a cross call merging there - comes along instead of holding the block
    back). None if the block holds a node that may not move or runs back into what stands before it."""
    tail = own_providers(g, exec_reachable(g, [d]))
    if not tail <= movable:
        return None
    outs, ins = defaultdict(set), defaultdict(set)
    for e in g.logical:
        outs[e.src].add(e.dst)
        ins[e.dst].add(e.src)
    has_exec_in = {e.dst for e in g.logical if e.cat == "exec" and e.src != e.dst}
    block = set(tail)
    for r, n in g.nodes.items():
        if n.kind != "exec" or r in has_exec_in or r in block:
            continue
        chain = own_providers(g, exec_reachable(g, [r]))
        if chain & block or not chain <= movable:
            continue
        flows = set().union(*(outs[k] for k in chain)) - chain
        feeds = set().union(*(ins[k] for k in chain)) - chain
        if flows and flows <= tail and not feeds:
            block |= chain
    return block


def compact_gaps(g, pos, movable, notes=None):
    """Rule 11 - nodes are not a kilometre apart. A node that stands more than MAX_GAP right of its nearest
    predecessor is pulled back to it together with its block (gap_block) as one rigid piece: nothing inside the
    block changes. The block slides left until the gap is GAP_EXEC, until another wire into the block would point
    backwards (a merge stays right of all its inputs), or until it would come closer than GAP_V to a node outside
    it. Reroutes of wires that cross the block's border are left to routing. Returns the moved keys."""
    view = View(g, pos)
    keys = [k for k, n in g.nodes.items() if n.kind != "comment"]
    solid = [k for k in keys if g.nodes[k].kind in ("exec", "pure", "knot")]
    moved, tried = set(), set()
    for _ in range(64):
        pairs = [(gap, s, d) for gap, s, d in gap_pairs(g, view, keys) if gap > MAX_GAP and d not in tried]
        if not pairs:
            break
        gap, s, d = pairs[0]
        tried.add(d)
        block = gap_block(g, d, movable)
        if not block or s in block:
            continue
        shift = gap - GAP_EXEC
        for e in g.logical:                    # every other wire into the block keeps pointing forwards
            if e.dst in block and e.src not in block:
                need = GAP_EXEC if e.cat == "exec" else GAP_DATA
                shift = min(shift, view.box(e.dst)[0] - view.box(e.src)[2] - need)
        boxes = [view.box(k) for k in block if g.nodes[k].kind != "comment"]
        for o in solid:                        # slide until the block touches a node outside it
            if o in block:
                continue
            ob = view.box(o)
            for b in boxes:
                if ob[2] <= b[0] and ob[3] + GAP_V > b[1] and ob[1] - GAP_V < b[3]:
                    shift = min(shift, b[0] - ob[2] - GAP_V)
        shift = int(shift) // GRID * GRID
        if shift < GRID or gap - shift > MAX_GAP and shift < gap // 4:
            continue
        for k in block:
            x, y = view.xy(k)
            pos[k] = (x - shift, y)
        moved |= block
        if notes is not None:
            notes.append(("info", "gap_closed", "%s and the %d node(s) after it pulled %d px left to %s "
                          "(the gap was %d px)" % (g.nodes[d].label(), len(block) - 1, shift,
                                                   g.nodes[s].label(), gap), [d]))
    return moved


def analyze(g, view, scope, comments=None, check_external=True, classes=None, reroutes=None, drop_knots=True):
    """reroutes: {(src, spin, dst, dpin): [knot keys]} - wires the layout put on new reroute nodes;
    drop_knots: report old reroutes on short clear wires (redundant_knot, rule 5b)"""
    reroutes = reroutes or {}
    issues = []
    keys = [k for k in scope if k in g.nodes and g.nodes[k].kind != "comment"]
    sorted_keys = sorted(keys, key=lambda k: view.box(k)[1])
    for i, a in enumerate(sorted_keys):
        ba = view.box(a)
        for b in sorted_keys[i + 1:]:
            bb = view.box(b)
            if bb[1] >= ba[3]:
                break
            if boxes_overlap(ba, bb, 0):
                issues.append(("error", "overlap", "%s overlaps %s" % (g.nodes[a].label(), g.nodes[b].label()), [a, b]))
    if check_external:
        ext = [k for k, n in g.nodes.items() if k not in scope and n.kind in ("exec", "pure", "knot")]
        for a in keys:
            ba = view.box(a)
            for b in ext:
                if boxes_overlap(ba, view.box(b), 0):
                    issues.append(("error", "external_overlap", "%s overlaps %s (outside the scope)"
                                   % (g.nodes[a].label(), g.nodes[b].label()), [a, b]))
    exec_adj = defaultdict(set)
    for e in g.logical:
        if e.cat == "exec":
            exec_adj[e.src].add(e.dst)

    def reaches(a, b):
        seen, st = set(), [a]
        while st:
            k = st.pop()
            if k == b:
                return True
            if k in seen:
                continue
            seen.add(k)
            st.extend(exec_adj.get(k, ()))
        return False

    first_exec_child = set()
    for k in keys:
        n = g.nodes[k]
        outs = [p for p in n.visible_pins() if p.out and p.cat == "exec"]
        if outs:
            first_exec_child.add((k, outs[0].key))
    consumers = defaultdict(list)
    fan, fed = defaultdict(set), set()
    for e in g.logical:
        if e.cat != "exec":
            fan[e.src].add(e.dst)
            fed.add(e.dst)
    for e in g.logical:
        if e.src not in scope or e.dst not in scope:
            continue
        sb, db = view.box(e.src), view.box(e.dst)
        sn, dn = g.nodes[e.src], g.nodes[e.dst]
        if e.cat == "exec":
            if db[0] < sb[2] + 16:
                if reaches(e.dst, e.src):
                    issues.append(("info", "exec_loop", "loop back %s -> %s" % (sn.label(), dn.label()), [e.src, e.dst]))
                else:
                    issues.append(("error", "exec_backward", "%s is not to the right of %s"
                                   % (dn.label(), sn.label()), [e.src, e.dst]))
            elif (e.src, e.spin) in first_exec_child and not e.knots:
                y0 = view.pin_abs(e.src, e.spin)[1]
                y1 = view.pin_abs(e.dst, e.dpin)[1]
                if abs(y0 - y1) > 2:
                    issues.append(("info", "exec_bent", "exec wire %s -> %s bends by %d px"
                                   % (sn.label(), dn.label(), abs(y0 - y1)), [e.src, e.dst]))
        else:
            if sn.kind == "pure" and 0 <= db[0] - sb[2] < GAP_DATA:
                # rule 2: a parameter keeps GAP_DATA (N) px from the node it feeds, or its pin sits on the call's pin
                issues.append(("warn", "param_close", "%s is only %d px left of %s (a parameter keeps at least %d px "
                               "from the node it feeds)" % (sn.label(), db[0] - sb[2], dn.label(), GAP_DATA),
                               [e.src, e.dst]))
            if db[0] < sb[2]:
                hint = ""
                if sn.kind == "pure" and e.src not in fed and len(fan[e.src]) > 1:
                    hint = (" - it is shared with %d other node(s) and cannot sit left of all of them: give %s "
                            "its own copy of %s" % (len(fan[e.src]) - 1, dn.label(), sn.label()))
                # a provider on another row that sticks a little past the consumer's left edge only kinks the wire
                sev = "warn" if sb[2] - db[0] <= 40 and (sb[3] <= db[1] or sb[1] >= db[3]) else "error"
                issues.append((sev, "data_backward", "%s feeds %s from the right%s"
                               % (sn.label(), dn.label(), hint), [e.src, e.dst]))
            if sn.kind == "pure":
                consumers[e.src].append(e)
    # one Self-Reference wired into several calls: every call gets its own copy (the layout makes them). A self
    # getter is copied only when its chain is laid out anyway (far_provider / data_backward / wire_cross say so)
    out_map, order = data_out_map(g), exec_order(g, scope)
    owners = owner_fn(g, out_map)
    for k in keys:
        if g.nodes[k].cls != "K2Node_Self" or not copyable_source(g.nodes[k]):
            continue
        groups = shared_source_groups(g, k, out_map, owners, order, scope)
        if groups:
            names = sorted({g.nodes[e.dst].label() for es in groups for e in es})
            issues.append(("warn", "shared_source", "%s feeds %d different calls (%s%s): give each call its own copy"
                           % (g.nodes[k].label(), len(groups) + 1, ", ".join(names[:3]),
                              ", ..." if len(names) > 3 else ""), [k]))
    for s, es in consumers.items():
        best = None
        for e in es:
            sb, db = view.box(e.src), view.box(e.dst)
            dx = db[0] - sb[2]
            dy = abs(view.pin_abs(e.src, e.spin)[1] - view.pin_abs(e.dst, e.dpin)[1])
            d = (max(dx, 0), dy)
            best = d if best is None or d < best else best
        if best and (best[0] > 480 or best[1] > 320):
            issues.append(("warn", "far_provider", "%s is %d px left / %d px off its nearest consumer"
                           % (g.nodes[s].label(), best[0], best[1]), [s]))
    # nodes are not a kilometre apart: an exec node right after its predecessor, a loose reroute next to its link
    issues.extend(exec_gaps(g, view, keys))
    for k in sorted(dangling_knots(g) & set(keys)):
        c = view.box(k)
        cx, cy = (c[0] + c[2]) / 2.0, (c[1] + c[3]) / 2.0
        near = min(((max(abs(px - cx), abs(py - cy)), ok) for p in g.nodes[k].pins for (ok, op) in p.links
                    if ok in g.nodes for (px, py) in [view.pin_abs(ok, op)]), default=None)
        if near and near[0] > MAX_GAP:
            issues.append(("warn", "far_knot", "reroute node at %d,%d is a loose end of a wire (its other end was "
                           "deleted) %d px away from %s, the only thing it links to"
                           % (c[0], c[1], near[0], g.nodes[near[1]].label()), [k]))
    obst = [k for k, n in g.nodes.items() if n.kind in ("exec", "pure")]
    if drop_knots:
        # rule 5b: reroute nodes on a short forward wire with a clear straight path are litter
        use = knot_use(g)
        for e in g.logical:
            if not e.knots or e.src not in scope or e.dst not in scope or any(kk not in scope for kk in e.knots):
                continue
            ks = direct_chain(g, e, use)
            if ks and short_direct(view, e, obst, e.cat == "exec" and reaches(e.dst, e.src)):
                issues.append(("warn", "redundant_knot", "%d reroute node(s) on the short wire %s -> %s: nothing is in "
                               "its way, connect it directly"
                               % (len(ks), g.nodes[e.src].label(), g.nodes[e.dst].label()), [e.src, e.dst] + ks))
    # rule 2б: an argument of a function that reaches its consumer over a long wire or reroute nodes
    for e in param_candidates(g, scope, ()):
        if not short_direct(view, e, obst):
            ks = list(e.knots)
            pin = g.nodes[e.src].pin(e.spin)
            issues.append(("warn", "param_far", "argument %s of %s reaches %s over %s: give it its own getter "
                           "next to %s" % (pin.label or pin.name, g.nodes[e.src].label(), g.nodes[e.dst].label(),
                                          "%d reroute node(s)" % len(ks) if ks else "a long wire",
                                          g.nodes[e.dst].label()), [e.src, e.dst] + ks))
    for e in g.raw:
        if e.src not in scope and e.dst not in scope:
            continue
        p0 = view.pin_abs(e.src, e.spin)
        p1 = view.pin_abs(e.dst, e.dpin)
        ks = reroutes.get((e.src, e.spin, e.dst, e.dpin), [])
        mids = [((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0) for b in (view.box(kk) for kk in ks)]
        hit = view.path_hits([p0] + mids + [p1], obst, {e.src, e.dst})
        if hit is not None:
            issues.append(("warn", "wire_cross", "wire %s -> %s passes through %s"
                           % (g.nodes[e.src].label(), g.nodes[e.dst].label(), g.nodes[hit].label()),
                           [e.src, e.dst, hit]))
    links, claimed = None, set()
    for c in comments or []:
        rect = (c["x"], c["y"], c["x"] + c["w"], c["y"] + c["h"])
        core = bbox(view, [m for m in c["members"] if g.nodes[m].kind not in ("comment", "knot")])
        for m in c["members"]:
            if g.nodes[m].kind == "comment":
                continue
            b = view.box(m)
            # the same knots plan_comments leaves out: a lane of a wire that runs far from the comment's nodes
            if g.nodes[m].kind == "knot" and core and not boxes_overlap(
                    b, (core[0], core[1] - LANE_REACH, core[2], core[3] + LANE_REACH), GAP_EXEC):
                continue
            if not (rect[0] <= b[0] and rect[1] <= b[1] and b[2] <= rect[2] and b[3] <= rect[3]):
                issues.append(("error", "comment_miss", "comment %r does not cover %s" % (c["text"], g.nodes[m].label()), [m]))
        swallowed = []
        for k, n in g.nodes.items():
            if n.kind not in ("exec", "pure") or k in c["members"]:
                continue
            x0, y0, x1, y1 = view.box(k)
            mx, my = (x0 + x1) / 2.0, (y0 + y1) / 2.0
            if rect[0] <= mx <= rect[2] and rect[1] <= my <= rect[3]:
                swallowed.append(k)
        if swallowed:
            # a node of the comment's own chains that no other comment claims may sit under it: same logic
            if links is None:
                links = exec_links(g)
                claimed = set()
                for c2 in comments:
                    claimed |= set(c2["members"])
            starts = chain_starts(g, [m for m in c["members"] if g.nodes[m].kind in ("exec", "pure")], *links)
            swallowed = [k for k in swallowed
                         if k in claimed or not (chain_starts(g, [k], *links) & starts)]
        if swallowed:
            issues.append(("warn", "comment_swallow", "comment %r would also cover %d node(s) that are not its own: %s"
                           % (c["text"], len(swallowed), ", ".join(g.nodes[k].label() for k in swallowed[:5])),
                           swallowed))
        # a reroute wired to nothing stays where it is; under a comment it gets dragged along with it - litter
        wired = {kk for e in g.raw for kk in (e.src, e.dst) if g.nodes[kk].kind == "knot"}
        for k, n in g.nodes.items():
            if n.kind == "knot" and k not in wired and k not in scope:
                x0, y0, x1, y1 = view.box(k)
                if rect[0] <= (x0 + x1) / 2.0 <= rect[2] and rect[1] <= (y0 + y1) / 2.0 <= rect[3]:
                    issues.append(("info", "stray_knot", "reroute node at %d,%d under comment %r connects nothing - "
                                   "delete it" % (n.x, n.y, c["text"][:38]), [k]))
    # comment boxes may nest, but two boxes that cut into each other read as one mess
    crects = [(c["text"], (c["x"], c["y"], c["x"] + c["w"], c["y"] + c["h"]), c.get("key")) for c in comments or []]
    planned = {ck for (_, _, ck) in crects if ck}
    for ck, cls in (classes or {}).items():
        if cls == "foreign" and ck not in planned:
            crects.append((g.nodes[ck].title, view.box(ck), ck))
    for i, (ta, ra, ka) in enumerate(crects[:len(comments or [])]):
        for (tb, rb, kb) in crects[i + 1:]:
            if boxes_overlap(ra, rb, 0) and not box_contains(ra, rb) and not box_contains(rb, ra):
                issues.append(("warn", "comment_overlap", "comment boxes %r and %r overlap"
                               % (ta.replace("\n", " ")[:40], tb.replace("\n", " ")[:40]), []))
    if classes:
        for ck, cls in classes.items():
            if cls != "foreign":
                continue
            cb = view.box(ck)
            inside = [k for k in keys if g.nodes[k].kind in ("exec", "pure") and boxes_overlap(view.box(k), cb, 0)]
            if inside:
                issues.append(("warn", "foreign_comment", "%d node(s) of the scope sit in comment %r that is not "
                               "theirs (moving it drags them): %s"
                               % (len(inside), g.nodes[ck].title.replace("\n", " ")[:40],
                                  ", ".join(g.nodes[k].label() for k in inside[:5])), inside))
    return issues


def summarize(issues):
    s = defaultdict(int)
    for lvl, code, _, _ in issues:
        s[lvl] += 1
        s[code] += 1
    return dict(s)


# ---------------------------------------------------------------------------
# T3D output
# ---------------------------------------------------------------------------
PIN_TYPE_END = (",DefaultValue=", ",AutogeneratedDefaultValue=", ",DefaultObject=", ",DefaultTextValue=",
                ",LinkedTo=", ",SubPins=", ",ParentPin=", ",PersistentGuid=")


def pin_type_segment(line):
    i = line.find("PinType.PinCategory")
    if i < 0:
        return 'PinType.PinCategory="wildcard"'
    ends = [line.find(m, i) for m in PIN_TYPE_END]
    ends = [x for x in ends if x > 0]
    j = min(ends) if ends else len(line)
    return line[i:j]


def set_prop_line(lines, start, end, key, value):
    pat = re.compile(r"^(\s*)" + re.escape(key) + r"=")
    depth = 0
    for i in range(start + 1, end):
        if BEGIN_RE.match(lines[i]):
            depth += 1
        elif END_RE.match(lines[i]):
            depth -= 1
        elif depth == 0 and pat.match(lines[i]):
            lines[i] = "%s%s=%s" % (pat.match(lines[i]).group(1), key, value)
            return
    lines.insert(start + 1, "   %s=%s" % (key, value))


def relink_line(line, old, new):
    """In a pin line replace a LinkedTo entry 'Node PinId' with another."""
    return line.replace(old[0] + " " + old[1] + ",", new[0] + " " + new[1] + ",")


def snap_for_paste(g, pos):
    """Ctrl+V snaps every pasted node to the 16 px grid on its own (FBlueprintEditor::PasteNodesHere ->
    UEdGraphNode::SnapToGrid, rounding down), so off-grid positions drift apart by up to 15 px and straight
    wires kink. With every position already on the grid the paste shifts all nodes by the same amount and the
    layout survives exactly; pin-aligned rows lose at most 8 px of straightness here instead."""
    for k, n in g.nodes.items():
        x, y = pos.get(k, (n.x, n.y))
        if k in pos or (snap(x), snap(y)) != (x, y):
            pos[k] = (snap(x), snap(y))


def write_t3d(g, pos, comments, layout):
    lines = list(g.lines)
    blocks = list(g.blocks)
    copies = getattr(layout, "copies", []) if layout else []
    # deleted reroutes (rule 5b): the wire runs straight from the (original) source to the consumer, the knot blocks
    # go. A wire that moved to a getter copy is wired from the original here: the loop below takes it from there.
    for rec in (layout.dropped if layout else []):
        e = rec["edge"]
        sn, dn = g.nodes[e.src], g.nodes[e.dst]
        sp, dp = sn.pin(e.spin), dn.pin(e.dpin)
        on, op = sn, sp
        if getattr(sn, "copy_of", None):
            on = g.nodes[sn.copy_of]
            op = next(pn for pn in on.pins if pn.out and pn.name == sp.name)
        if op.line is not None:
            lines[op.line] = relink_line(lines[op.line], rec["first"], (dn.key, dp.key))
        if dp.line is not None:
            lines[dp.line] = relink_line(lines[dp.line], rec["last"], (on.key, op.key))
        for kn in rec["nodes"].values():
            if kn.block is not None:
                s0, e0 = g.blocks[kn.block]
                for i in range(s0, e0 + 1):
                    lines[i] = None
    for ck, k, es in copies:                  # the consumers take the copy, the original drops those links
        n, c = g.nodes[k], g.nodes[ck]
        for e in es:
            op = next(pn for pn in n.pins if pn.out and pn.name == c.pin(e.spin).name)
            hk, hp = edge_head(g, e)             # the consumer, or the first old reroute on the wire
            if op.line is not None:
                lines[op.line] = lines[op.line].replace("%s %s," % (hk, hp), "")
            dp = g.nodes[hk].pin(hp)
            if dp is not None and dp.line is not None:
                lines[dp.line] = relink_line(lines[dp.line], (k, op.key), (ck, e.spin))
    # relink edges that got new knots (edit pin lines first; positions do not change line count)
    extra_blocks = []
    for (e, knots) in layout.edge_rewrites if layout else []:
        sn, dn = g.nodes[e.src], g.nodes[e.dst]
        sp, dp = sn.pin(e.spin), dn.pin(e.dpin)
        first, last = g.nodes[knots[0]], g.nodes[knots[-1]]
        k_in = lambda kn: kn.pins[0]
        k_out = lambda kn: kn.pins[1]
        if sp is not None and sp.line is not None:
            lines[sp.line] = relink_line(lines[sp.line], (dn.key, dp.key), (first.key, k_in(first).key))
        if dp is not None and dp.line is not None:
            lines[dp.line] = relink_line(lines[dp.line], (sn.key, sp.key), (last.key, k_out(last).key))
        tl = sp.line if sp is not None else None
        if tl is None and sp is not None and getattr(sn, "copy_of", None):       # a getter copy: the original's type
            tl = next((pn.line for pn in g.nodes[sn.copy_of].pins if pn.out and pn.name == sp.name), None)
        ptype = pin_type_segment(lines[tl]) if tl is not None else 'PinType.PinCategory="%s"' % e.cat
        for i, kk in enumerate(knots):
            kn = g.nodes[kk]
            prev = (sn.key, sp.key) if i == 0 else (knots[i - 1], k_out(g.nodes[knots[i - 1]]).key)
            nxt = (dn.key, dp.key) if i == len(knots) - 1 else (knots[i + 1], k_in(g.nodes[knots[i + 1]]).key)
            x, y = pos[kk]
            extra_blocks.append("\n".join([
                'Begin Object Class=/Script/BlueprintGraph.K2Node_Knot Name="%s"' % kk,
                "   NodePosX=%d" % x,
                "   NodePosY=%d" % y,
                "   NodeGuid=%s" % kn.guid,
                "   CustomProperties Pin (PinId=%s,PinName=\"InputPin\",%s,LinkedTo=(%s %s,),"
                "PersistentGuid=00000000000000000000000000000000,bHidden=False,bNotConnectable=False,"
                "bDefaultValueIsReadOnly=False,bDefaultValueIsIgnored=True,bAdvancedView=False,bOrphanedPin=False,)"
                % (k_in(kn).key, ptype, prev[0], prev[1]),
                "   CustomProperties Pin (PinId=%s,PinName=\"OutputPin\",Direction=\"EGPD_Output\",%s,LinkedTo=(%s %s,),"
                "PersistentGuid=00000000000000000000000000000000,bHidden=False,bNotConnectable=False,"
                "bDefaultValueIsReadOnly=False,bDefaultValueIsIgnored=False,bAdvancedView=False,bOrphanedPin=False,)"
                % (k_out(kn).key, ptype, nxt[0], nxt[1]),
                "End Object"]))
    # positions / comment sizes, from the last block up so inserted lines do not shift earlier indices
    cmap = {c["key"]: c for c in comments if c.get("key")}
    for k, n in sorted(g.nodes.items(), key=lambda kv: -(kv[1].block if kv[1].block is not None else -1)):
        if n.block is None:
            continue
        s, e = blocks[n.block]
        if k in cmap:
            c = cmap[k]
            for key, val in (("NodeHeight", c["h"]), ("NodeWidth", c["w"]), ("NodePosY", c["y"]), ("NodePosX", c["x"])):
                set_prop_line(lines, s, e, key, val)
            if not same_color(c.get("color", ""), c.get("old_color", "")):
                set_prop_line(lines, s, e, "CommentColor", c.get("color") or WHITE)
        elif k in pos:
            x, y = pos[k]
            set_prop_line(lines, s, e, "NodePosY", int(y))
            set_prop_line(lines, s, e, "NodePosX", int(x))
    out = "\n".join(ln for ln in lines if ln is not None).rstrip("\n")
    for b in extra_blocks:
        out += "\n" + b
    rr = {(e.src, e.spin, e.dst, e.dpin): ks for (e, ks) in (layout.edge_rewrites if layout else [])}
    for ck, k, es in copies:
        out += "\n" + copy_block_t3d(g, ck, pos, rr)
    for i, c in enumerate([c for c in comments if not c.get("key")]):
        out += "\n" + comment_t3d(c, "EdGraphNode_Comment_KS%d" % (i + 1))
    return out + "\n"


# ---------------------------------------------------------------------------
# SVG preview
# ---------------------------------------------------------------------------
PIN_COLORS = {"exec": "#ffffff", "bool": "#8c0000", "int": "#1fe3af", "int64": "#1fe3af", "real": "#9cff52",
              "float": "#9cff52", "double": "#9cff52", "string": "#ff00d4", "name": "#c87dff", "text": "#e07fa6",
              "object": "#00a6f0", "class": "#5800a6", "struct": "#0057c8", "byte": "#006f65", "enum": "#006f65",
              "delegate": "#ff3838", "softobject": "#9ff2ff", "softclass": "#ff9ff2", "interface": "#eef2a4"}


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def render_svg(g, view, keys, comments, issues, title, reroutes=None):
    reroutes = reroutes or {}       # {(src, spin, dst, dpin): [new knot keys]}: draw the wire through them
    keys = [k for k in keys if k in g.nodes and g.nodes[k].kind != "comment"]
    rects = [view.box(k) for k in keys] + [(c["x"], c["y"], c["x"] + c["w"], c["y"] + c["h"]) for c in comments or []]
    if not rects:
        return "<svg xmlns='http://www.w3.org/2000/svg'/>"
    x0 = min(r[0] for r in rects) - 60
    y0 = min(r[1] for r in rects) - 90
    x1 = max(r[2] for r in rects) + 60
    y1 = max(r[3] for r in rects) + 60
    bad = set()
    for lvl, code, _, ks in issues or []:
        if lvl == "error":
            bad.update(ks)
    scale = min(1.0, SVG_MAX_W / float(x1 - x0))
    o = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="%d %d %d %d" width="%d" height="%d" '
         'font-family="Segoe UI, Roboto, sans-serif">'
         % (x0, y0, x1 - x0, y1 - y0, int((x1 - x0) * scale), int((y1 - y0) * scale))]
    o.append('<rect x="%d" y="%d" width="%d" height="%d" fill="#262626"/>' % (x0, y0, x1 - x0, y1 - y0))
    gx = snap_down(x0)
    while gx < x1:
        o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="%s" stroke-width="1"/>'
                 % (gx, y0, gx, y1, "#353535" if gx % 128 else "#3f3f3f"))
        gx += GRID * 8
    gy = snap_down(y0)
    while gy < y1:
        o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="%s" stroke-width="1"/>'
                 % (x0, gy, x1, gy, "#353535" if gy % 128 else "#3f3f3f"))
        gy += GRID * 8
    o.append('<text x="%d" y="%d" fill="#bbbbbb" font-size="18">%s</text>' % (x0 + 16, y0 + 28, esc(title)))
    kset0 = set(keys)
    for k, n in g.nodes.items():           # foreign nodes and comments in the frame, faded
        if k in kset0:
            continue
        bx = view.box(k)
        if bx[2] < x0 or bx[0] > x1 or bx[3] < y0 or bx[1] > y1:
            continue
        if n.kind == "comment":
            if comments is not None and any(c.get("key") == k for c in comments):
                continue
            o.append('<rect x="%d" y="%d" width="%d" height="%d" fill="%s" fill-opacity="0.05" '
                     'stroke="#555" stroke-dasharray="6 4"/>' % (bx[0], bx[1], n.w, n.h, color_hex(n.comment.get("color"))))
            o.append('<text x="%d" y="%d" fill="#777" font-size="14">%s</text>' % (bx[0] + 8, bx[1] + 18, esc(n.title)))
        else:
            o.append('<rect x="%d" y="%d" width="%d" height="%d" rx="6" fill="#303030" stroke="#444"/>'
                     % (bx[0], bx[1], n.w, n.h))
            o.append('<text x="%d" y="%d" fill="#777" font-size="11">%s</text>' % (bx[0] + 8, bx[1] + 16, esc(n.title)))
    for c in sorted(comments or [], key=lambda c: -c["w"] * c["h"]):     # outer boxes first, inner on top
        col = color_hex(c.get("color"))
        o.append('<rect x="%d" y="%d" width="%d" height="%d" fill="%s" fill-opacity="0.16" stroke="%s"/>'
                 % (c["x"], c["y"], c["w"], c["h"], col, col))
        o.append('<rect x="%d" y="%d" width="%d" height="34" fill="%s" fill-opacity="0.55"/>' % (c["x"], c["y"], c["w"], col))
        tag = c.get("topic", "")
        o.append('<text x="%d" y="%d" fill="#ffffff" font-size="18">%s%s</text>'
                 % (c["x"] + 10, c["y"] + 24, esc(c["text"]),
                    ('<tspan fill="#dddddd" font-size="12">  [%s]</tspan>' % esc(tag)) if tag else ""))
    kset = set(keys)
    for e in g.raw:
        if e.src not in kset and e.dst not in kset:
            continue
        pts = [view.pin_abs(e.src, e.spin)]
        for kk in reroutes.get((e.src, e.spin, e.dst, e.dpin), []):
            kb = view.box(kk)
            pts.append(((kb[0] + kb[2]) / 2.0, (kb[1] + kb[3]) / 2.0))
        pts.append(view.pin_abs(e.dst, e.dpin))
        col = PIN_COLORS.get(e.cat, "#aaaaaa")
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            o.append('<path d="%s" fill="none" stroke="%s" stroke-width="%s"/>'
                     % (svg_wire(ax, ay, bx, by), col, "2.5" if e.cat == "exec" else "2"))
    for k in keys:
        n = g.nodes[k]
        x, y, xr, yb = view.box(k)
        if n.kind == "knot":
            o.append('<rect x="%d" y="%d" width="%d" height="%d" rx="8" fill="#3a3a3a" stroke="%s"/>'
                     % (x, y, n.w, n.h, "#ff4040" if k in bad else "#777"))
            continue
        hdr = "#7a1d1d" if n.event else ("#1d4e7a" if n.kind == "exec" else "#2f6b2f")
        o.append('<rect x="%d" y="%d" width="%d" height="%d" rx="6" fill="#141414" fill-opacity="0.92" stroke="%s" '
                 'stroke-width="%s"/>' % (x, y, n.w, n.h, "#ff4040" if k in bad else "#5a5a5a", "3" if k in bad else "1"))
        if not n.compact:
            hh = header_h(n)
            o.append('<rect x="%d" y="%d" width="%d" height="%d" rx="6" fill="%s"/>' % (x, y, n.w, hh, hdr))
            o.append('<text x="%d" y="%d" fill="#ffffff" font-size="12" font-weight="bold">%s</text>'
                     % (x + 10, y + 18, esc(n.title)))
            if n.subtitle:
                o.append('<text x="%d" y="%d" fill="#c8c8c8" font-size="10">%s</text>' % (x + 10, y + 31, esc(n.subtitle)))
        else:
            o.append('<text x="%d" y="%d" fill="#dddddd" font-size="12">%s</text>'
                     % (x + 10, y + n.h / 2 + 4, esc(n.title if n.cls == "K2Node_VariableGet" else n.compact_title)))
        for p in n.visible_pins():
            if p.key not in n.pin_y:
                continue
            px, py = view.pin_abs(k, p.key)
            col = PIN_COLORS.get(p.cat, "#aaaaaa")
            if p.cat == "exec":
                o.append('<path d="M%.1f,%.1f l8,5 l-8,5 z" fill="%s"/>' % (px - (12 if p.out else -4), py - 5, col))
            else:
                o.append('<circle cx="%.1f" cy="%.1f" r="4.5" fill="%s"/>' % (px + (-8 if p.out else 8), py, col))
            if p.label and not n.compact:
                if p.out:
                    o.append('<text x="%.1f" y="%.1f" fill="#dddddd" font-size="10" text-anchor="end">%s</text>'
                             % (px - 18, py + 4, esc(p.label)))
                else:
                    o.append('<text x="%.1f" y="%.1f" fill="#dddddd" font-size="10">%s</text>' % (px + 18, py + 4, esc(p.label)))
    o.append("</svg>")
    return "\n".join(o)


# ---------------------------------------------------------------------------
# Clipboard (Windows)
# ---------------------------------------------------------------------------
def clip_read():
    cmd = ["powershell", "-NoProfile", "-Command",
           "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw"]
    return subprocess.run(cmd, capture_output=True).stdout.decode("utf-8", "replace")


def clip_write(text):
    fd, path = tempfile.mkstemp(suffix=".t3d")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Set-Clipboard -Value ([IO.File]::ReadAllText('%s', [Text.Encoding]::UTF8))" % path],
                       check=True)
    finally:
        os.remove(path)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def load_t3d_file(path, titles_path=None):
    """Parse a T3D file (UTF-16 with BOM from the exporter, or UTF-8) with its <name>.titles.json next to it."""
    with open(path, "rb") as f:
        raw = f.read()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):          # UE exporters write UTF-16 with BOM
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig", "replace")
    if "Begin Object" not in text:
        raise SystemExit("%s is not T3D (no 'Begin Object'): copy nodes with Ctrl+C or export the graph "
                         "with ue_graph.py STAGE='export'" % path)
    if not titles_path and path.lower().endswith(".t3d"):
        cand = path[:-4] + ".titles.json"
        if os.path.exists(cand):
            titles_path = cand
    titles = None
    if titles_path:
        with open(titles_path, encoding="utf-8") as f:
            titles = json.load(f)
    return parse_t3d(text, titles)


def load_input(args):
    if args.input:
        return load_t3d_file(args.input, args.titles)
    text = clip_read()
    if "Begin Object" not in text:
        raise SystemExit("input is not T3D (no 'Begin Object'): copy nodes with Ctrl+C or export the graph "
                         "with ue_graph.py STAGE='export'")
    titles = None
    if args.titles:
        with open(args.titles, encoding="utf-8") as f:
            titles = json.load(f)
    return parse_t3d(text, titles)


def verify_graphs(g0, g1):
    """The iron rule of the skill: only positions change. Compares a graph before and after `apply`:
    - no node is gone (comments, getters, calls included) - the skill never deletes; the one exception is a plain
      pass-through reroute of a wire that is short and clear (rule 5b): it may be gone, the wire runs direct;
    - the logical wiring is identical: every wire of the old graph, reroutes collapsed, is still there between the
      same pins, and nothing new is wired (a getter copy counts as its variable: it feeds the same pin);
    - the only new nodes are reroutes and getter copies, and none of them hangs unplugged.
    Returns (problems, notes); problems is empty when the layout kept the chain intact."""
    def gid(n):
        return (n.guid or n.key).upper().replace("-", "")

    def pname(n, pk):
        p = n.pin(pk)
        return p.name if p else pk

    def edges(g):
        out = Counter()
        for e in g.logical:
            s, d = g.nodes[e.src], g.nodes[e.dst]
            vr = s.props.get("VariableReference", "")
            if s.cls.endswith("K2Node_FunctionEntry") and e.cat != "exec":
                # an argument of the function: the entry's pin and a getter of that argument are the same value
                sk = ("param", entry_function(g, s), pname(s, e.spin))
            elif s.cls.endswith("K2Node_VariableGet") and s.var_name and member_field(vr, "MemberScope") \
                    and "bSelfContext=True" not in vr and not member_field(vr, "MemberGuid"):
                sk = ("param", member_field(vr, "MemberScope"), s.var_name)
            elif s.cls.endswith("K2Node_VariableGet") and s.var_name:
                sk = ("var", s.var_name)
            elif s.cls.endswith("K2Node_Self"):                  # every Self-Reference is the same value
                sk = ("var", "Self")
            else:
                sk = (gid(s), pname(s, e.spin))
            out[(sk, gid(d), pname(d, e.dpin))] += 1
        return out

    def describe(k):
        (sk, dst, dpin), n = k
        src = sk[1] if sk[0] == "var" else "argument %s of %s" % (sk[2], sk[1]) if sk[0] == "param" \
            else "%s.%s" % (sk[0][:8], sk[1])
        return "%s -> %s.%s%s" % (src, dst[:8], dpin, " (x%d)" % n if n > 1 else "")

    problems, notes = [], []
    # only nodes with a NodeGuid are the graph's own: a block without one is the empty declaration of a node that
    # lives in a collapsed sub-graph (K2Node_Composite) - ue_graph.py cannot address it, and it has no wires here
    ids0 = {gid(n): n for n in g0.nodes.values() if n.guid}
    ids1 = {gid(n): n for n in g1.nodes.values() if n.guid}
    # the one thing the skill deletes (rule 5b): a plain pass-through reroute of a wire that runs direct now
    use0 = knot_use(g0)
    dropped = [ids0[i] for i in ids0 if i not in ids1 and ids0[i].kind == "knot" and use0.get(ids0[i].key, 0) == 1]
    gone = [ids0[i] for i in ids0 if i not in ids1 and ids0[i] not in dropped]
    for n in gone[:30]:
        problems.append("deleted node: %s (%s)" % (n.label(), n.cls.split(".")[-1]))
    if len(gone) > 30:
        problems.append("... and %d more deleted node(s)" % (len(gone) - 30))
    e0, e1 = edges(g0), edges(g1)
    lost, new = e0 - e1, e1 - e0
    for k in list(lost.items())[:30]:
        problems.append("lost wire: " + describe(k))
    for k in list(new.items())[:30]:
        problems.append("new wire: " + describe(k))
    added = [ids1[i] for i in ids1 if i not in ids0]
    knots = [n for n in added if n.kind == "knot"]
    copies = [n for n in added if n.cls.endswith(("K2Node_VariableGet", "K2Node_Self"))]
    comments = [n for n in added if n.kind == "comment"]
    other = [n for n in added if n not in knots and n not in copies and n not in comments]
    for n in other[:30]:
        problems.append("unexpected new node: %s (%s)" % (n.label(), n.cls.split(".")[-1]))
    for n in knots + copies:
        if not any(p.links for p in n.pins):
            problems.append("new %s hangs unplugged at (%d, %d)" % ("reroute" if n.kind == "knot" else "getter", n.x, n.y))
    moved = sum(1 for i in ids0 if i in ids1 and (ids0[i].x, ids0[i].y) != (ids1[i].x, ids1[i].y))
    notes.append("nodes %d -> %d: %d moved, +%d reroute(s), -%d reroute(s) of short wires, +%d getter copy(ies), "
                 "+%d comment(s)" % (len(g0.nodes), len(g1.nodes), moved, len(knots), len(dropped), len(copies),
                                     len(comments)))
    notes.append("logical wires %d -> %d (identical: %s)" % (sum(e0.values()), sum(e1.values()), not lost and not new))
    return problems, notes


def issues_json(g, issues):
    return [{"level": l, "code": c, "msg": m, "nodes": [g.nodes[k].guid or k for k in ks if k in g.nodes]}
            for (l, c, m, ks) in issues]


def print_issues(tag, issues, limit=40):
    s = summarize(issues)
    print("%s: %d error(s), %d warning(s), %d info" % (tag, s.get("error", 0), s.get("warn", 0), s.get("info", 0)))
    for (l, c, m, _) in [i for i in issues if i[0] != "info"][:limit]:
        print("   [%s] %s: %s" % (l, c, m))


def list_graph(g, args):
    """Print exec roots (events, entry points, orphan chains) and comments, with issue counts."""
    has_in = set()
    for e in g.logical:
        if e.cat == "exec" and e.src != e.dst:
            has_in.add(e.dst)
    roots = [k for k, n in g.nodes.items() if n.kind == "exec" and k not in has_in]
    roots.sort(key=lambda k: (g.nodes[k].y, g.nodes[k].x))
    dead = set()
    for rs, _ in unconnected_chains(g):
        dead |= rs
    view = View(g, {})
    rows = []
    for r in roots:
        n = g.nodes[r]
        chain = add_providers(g, exec_reachable(g, [r]))
        iss = analyze(g, view, chain, check_external=True) if not args.fast else []
        s = summarize(iss)
        rows.append({"title": n.label(), "id": n.guid, "x": n.x, "y": n.y, "nodes": len(chain),
                     "errors": s.get("error", 0), "warnings": s.get("warn", 0), "unconnected": r in dead})
    print("blueprint=%s graph=%s nodes=%d (titles from editor: %d)"
          % (g.blueprint or "?", g.graph_name or "?", len(g.nodes), g.titles_applied))
    print("%-48s %-32s %8s %8s %5s %4s %4s  %s" % ("root (event / chain start)", "NodeGuid", "x", "y", "nodes", "err",
                                                  "warn", "unconnected"))
    for r in rows:
        print("%-48s %-32s %8d %8d %5d %4d %4d  %s" % (r["title"][:48], r["id"], r["x"], r["y"], r["nodes"],
                                                     r["errors"], r["warnings"], "yes" if r["unconnected"] else ""))
    comments = [n for n in g.nodes.values() if n.kind == "comment"]
    if comments:
        print("\ncomments:")
        for c in sorted(comments, key=lambda c: (c.y, c.x)):
            mem = comment_members(g, view, c.key)
            print("   %-40s %-32s at %d,%d size %dx%d, %d node(s) inside"
                  % (c.title.replace("\n", " ")[:40], c.guid, c.x, c.y, c.w, c.h, len(mem)))
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            json.dump({"blueprint": g.blueprint, "graph": g.graph_name, "roots": rows,
                       "comments": [{"text": c.title, "id": c.guid, "x": c.x, "y": c.y, "w": c.w, "h": c.h}
                                    for c in comments]}, f, ensure_ascii=False, indent=1)


COPY_SUFFIX = "_KS"        # T3D name of a copy made by split_shared_getters: <class>_KS<n>


def copyable_source(n):
    """A pure node that takes no input and always yields the same value: Self-Reference, or the getter of a member
    variable of this Blueprint. Such a node may feed several calls; the layout gives every call its own copy, so
    the value never comes from a node standing far away (the same wire, the same value, the same logic)."""
    if n.kind != "pure" or any(pn.links for pn in n.pins if not pn.out):
        return False
    if n.cls == "K2Node_Self":
        return True
    return n.cls == "K2Node_VariableGet" and "bSelfContext=True" in n.props.get("VariableReference", "")


def knot_use(g):
    """Reroute key -> the number of logical wires that run through it (2+ = a fan-out / fan-in knot)."""
    return Counter(kk for e in g.logical for kk in e.knots)


def direct_chain(g, e, use):
    """The old reroutes of the logical wire e when they are plain pass-throughs of this one wire (the chain the
    layout may delete when the wire is short, rule 5b), else []: every knot is a reroute with one wire in and one
    wire out, carries no other wire and no bubble comment (the user wrote that). A fan-out / fan-in reroute, a
    loose end or a knot of another wire is never touched."""
    if not e.knots:
        return []
    for kk in e.knots:
        n = g.nodes.get(kk)
        if n is None or n.kind != "knot" or not n.guid or use.get(kk, 0) != 1 or n.props.get("NodeComment"):
            return []
        if len(n.pins) != 2 or any(len(p.links) != 1 for p in n.pins):
            return []
    return list(e.knots)


def swap_link(links, old, new):
    """links (a pin's (node key, pin key) list) with the entry old replaced by new; new is added when old is not
    there, and never twice."""
    old, new = tuple(old), tuple(new)
    out = []
    for lk in links:
        lk = new if tuple(lk) == old else tuple(lk)
        if lk not in out:
            out.append(lk)
    if new not in out:
        out.append(new)
    return out


def short_direct(view, e, obst, loop=False):
    """True when the wire e is short, goes forward and a straight wire between its two pins touches no node: it
    needs no reroute nodes. A loop-back (the target stands left of the source - Do Once Reset, the Break of a
    ForEach loop with Break - or the exec wire of a loop) always needs them: the chain is wired backwards."""
    if loop:
        return False
    x0, y0 = view.pin_abs(e.src, e.spin)
    x1, y1 = view.pin_abs(e.dst, e.dpin)
    if not MIN_DIRECT_DX <= x1 - x0 <= SHORT_WIRE:
        return False
    if abs(y1 - y0) > (GRID if e.cat == "exec" else DIRECT_DY):
        return False
    return view.path_hits([(x0, y0), (x1, y1)], obst, {e.src, e.dst} | set(e.knots)) is None


def exec_order(g, scope):
    """Exec nodes of the scope in reading order (breadth first from the chain starts)."""
    succ, has_pred = defaultdict(list), set()
    for e in g.logical:
        if e.cat == "exec" and e.src in scope and e.dst in scope:
            succ[e.src].append(e.dst)
            has_pred.add(e.dst)
    q = sorted((k for k in scope if g.nodes[k].kind == "exec" and k not in has_pred),
               key=lambda k: (g.nodes[k].y, g.nodes[k].x))
    order = {}
    while q:
        k = q.pop(0)
        if k not in order:
            order[k] = len(order)
            q.extend(succ[k])
    return order


def clone_getter(g, k):
    n = g.nodes[k]
    i = 1
    while "%s%s%d" % (n.cls, COPY_SUFFIX, i) in g.nodes:
        i += 1
    ck = "%s%s%d" % (n.cls, COPY_SUFFIX, i)
    c = Node(ck, n.cls)
    for a in ("title", "subtitle", "x", "y", "adv", "compact", "compact_title", "event", "kind", "func_name",
              "func_class", "var_name", "is_pure_hint", "w", "h"):
        setattr(c, a, getattr(n, a))
    c.props = dict(n.props)
    c.guid = new_guid()
    for pn in n.pins:
        q = Pin(**{a: getattr(pn, a) for a in Pin.__slots__})
        q.key, q.links, q.line = new_guid(), [], None
        c.pins.append(q)
        if pn.key in n.pin_y:
            c.pin_y[q.key] = n.pin_y[pn.key]
    c.copy_of = k
    g.nodes[ck] = c
    return ck


def edge_head(g, e):
    """(node key, pin key) the first piece of the logical edge e plugs into: its first old reroute, or the consumer."""
    if e.knots:
        kn = g.nodes[e.knots[0]]
        return kn.key, next(p.key for p in kn.pins if not p.out)
    return e.dst, e.dpin


def move_wire_to_copy(g, e, ck):
    """Rewire the logical edge e (source -> consumer) to come out of the copy ck. A wire that already has old
    reroutes on it is cut at its first piece: the copy feeds the first reroute, the reroutes stay."""
    k = e.src
    sp = g.nodes[k].pin(e.spin)
    cp = next(q for q in g.nodes[ck].pins if q.out and q.name == sp.name)
    hk, hp = edge_head(g, e)
    moved = False
    for r in g.raw:
        if (r.src, r.spin, r.dst, r.dpin) == (k, e.spin, hk, hp):
            r.src, r.spin = ck, cp.key
            moved = True
    if moved:                       # a reroute that fans out to several pins of one call is moved once
        sp.links = [l for l in sp.links if tuple(l) != (hk, hp)]
        cp.links.append((hk, hp))
        dp = g.nodes[hk].pin(hp)
        dp.links = [(ck, cp.key) if tuple(l) == (k, e.spin) else l for l in dp.links]
    e.src, e.spin = ck, cp.key


def data_out_map(g):
    """Source node -> its logical data wires."""
    out_map = defaultdict(list)
    for e in g.logical:
        if e.cat != "exec":
            out_map[e.src].append(e)
    return out_map


def owner_fn(g, out_map):
    """owners(k): the exec nodes a node runs under (an exec node is its own owner; a pure node runs under every
    exec node its value reaches through other pure nodes)."""
    memo = {}

    def owners(k, seen=()):
        if g.nodes[k].kind == "exec":
            return frozenset([k])
        if k not in memo:
            res = set()
            for e in out_map.get(k, ()):
                if e.dst not in seen:
                    res |= owners(e.dst, seen + (k,))
            memo[k] = frozenset(res)
        return memo[k]
    return owners


def shared_source_groups(g, k, out_map, owners, order, scope=None, frozen=()):
    """The wires of the source node k that must move to copies: the consumers are grouped by the exec node they run
    under, the first group in reading order keeps the original, every other group gets a copy of its own.
    Returns [[logical edges of one group], ...]. Several pins of one call share one copy. A wire with old
    reroutes is moved too (the copy feeds its first reroute) - unless that reroute fans out to calls of different
    groups: it stays on the original."""
    es, heads = [], defaultdict(set)
    for e in out_map.get(k, ()):
        if e.dst in frozen or (scope is not None and e.dst not in scope):
            continue
        # a pure node that runs nothing (a dead end: its output feeds no exec node) is its own owner
        ow = owners(e.dst) or frozenset(["~" + e.dst])
        es.append((e, ow))
        if e.knots:
            heads[e.knots[0]].add(ow)
    by_owner = {}
    for e, ow in es:
        if e.knots and len(heads[e.knots[0]]) > 1:
            continue
        by_owner.setdefault(ow, []).append(e)
    if len(by_owner) < 2:
        return []
    keys = sorted(by_owner, key=lambda ow: min(order.get(o, 1 << 30) for o in ow))
    kept = set(keys[0])
    groups = []
    for ow in keys[1:]:
        if ow & kept:                                        # the same exec node: one source feeds it
            kept |= ow
            continue
        groups.append(by_owner[ow])
    return groups


def split_shared_getters(g, scope, frozen):
    """A shared source node - Self-Reference or a self getter (member variable, no input) - that feeds several
    exec nodes (directly or through pure nodes) gets a copy next to each of them: one node cannot stand flush to
    all its consumers, and its wires would run along the chain through other nodes (the rule for built chains:
    every call its own Self / getter). The first consumer in reading order keeps the original.
    Returns [(copy key, original key, [moved logical edges])]; the copies join the scope."""
    out_map = data_out_map(g)
    order = exec_order(g, scope)
    owners = owner_fn(g, out_map)
    copies = []
    for k in sorted(scope - frozen):
        if not copyable_source(g.nodes[k]):
            continue
        for edges in shared_source_groups(g, k, out_map, owners, order, scope, frozen):
            ck = clone_getter(g, k)
            for e in edges:
                move_wire_to_copy(g, e, ck)
            scope.add(ck)
            copies.append((ck, k, list(edges)))
    return copies


def entry_function(g, n):
    """Name of the function a K2Node_FunctionEntry starts (its graph's name)."""
    return member_field(n.props.get("FunctionReference", ""), "MemberName") or n.title or g.graph_name


def entry_param_edge(g, e):
    """True for a data wire out of an argument pin of a function entry (K2Node_FunctionEntry): the value of an
    argument can be read anywhere in the function through a getter of that argument (rule 2б)."""
    if e.cat == "exec":
        return False
    n = g.nodes.get(e.src)
    p = n.pin(e.spin) if n is not None else None
    return n is not None and n.cls == "K2Node_FunctionEntry" and p is not None and p.out and p.cat != "exec"


def wire_key(e):
    return (e.src, e.spin, e.dst, e.dpin)


def clone_param_getter(g, ek, pin):
    """A new getter of the argument `pin` of the function entry ek: K2Node_VariableGet with
    VariableReference=(MemberScope="<function>",MemberName="<argument>") - the node the editor makes when you drag
    an argument off the entry node with Ctrl held. Its output pin is the argument pin's twin."""
    en = g.nodes[ek]
    fn = entry_function(g, en)
    i = 1
    while "K2Node_VariableGet%s%d" % (COPY_SUFFIX, i) in g.nodes:
        i += 1
    ck = "K2Node_VariableGet%s%d" % (COPY_SUFFIX, i)
    c = Node(ck, "K2Node_VariableGet")
    c.title = c.var_name = pin.name
    c.props = {"VariableReference": '(MemberScope="%s",MemberName="%s")' % (fn, pin.name)}
    c.guid = new_guid()
    c.x, c.y = en.x, en.y
    q = Pin(**{a: getattr(pin, a) for a in Pin.__slots__})
    q.key, q.links, q.line = new_guid(), [], None
    q.hidden = q.advanced = q.ignored = False
    c.pins.append(q)
    c.compact, c.compact_title = True, ""
    c.copy_of = ek
    c.param = (fn, pin.name)
    classify(c)
    measure(c)
    g.nodes[ck] = c
    return ck


def param_candidates(g, scope, frozen):
    """The argument wires of a function entry the layout may give a getter of their own (rule 2б): both ends in the
    scope and not in a clean chain, and either no reroute on the wire or only plain pass-through ones (the layout
    deletes those when the wire gets short). A wire through a shared / fan-out / commented reroute is left alone."""
    use = knot_use(g)
    out = []
    for e in g.logical:
        if not entry_param_edge(g, e) or e.src not in scope or e.dst not in scope or e.src in frozen \
                or e.dst in frozen:
            continue
        if e.knots and not direct_chain(g, e, use):
            continue
        out.append(e)
    return out


def far_param_wires(g, scope, frozen, unconnected, classes0, args, copies):
    """Keys (wire_key) of the argument wires of a function entry that would not run straight in the finished layout:
    a trial layout of a copy of the graph is made, and a wire that ends up on reroute nodes, or longer than
    SHORT_WIRE, or bent, or with a node in its way, needs a getter copy at its consumer instead (rule 2б). The
    graph itself is not touched."""
    cands = {wire_key(e) for e in param_candidates(g, scope, frozen)}
    if not cands:
        return set()
    try:
        g2, scope2, frozen2, unc2, cl2, copies2 = copy.deepcopy((g, scope, frozen, unconnected, classes0, copies))
        with contextlib.redirect_stdout(io.StringIO()):
            lay, pos, _, _, _ = run_layout(g2, scope2, frozen2, unc2, cl2, View(g2, {}), copy.copy(args), copies2)
        after = View(g2, pos)
        obst = [k for k, n in g2.nodes.items() if n.kind in ("exec", "pure")]
        rewired = {wire_key(e) for (e, ks) in lay.edge_rewrites}
        return {wire_key(e) for e in g2.logical
                if wire_key(e) in cands and (wire_key(e) in rewired or e.knots or not short_direct(after, e, obst))}
    except Exception as ex:                    # the rule is a refinement: a failed trial must not stop the layout
        print("note: trial layout for the function argument copies failed (%s: %s) - argument copies skipped"
              % (type(ex).__name__, ex))
        return set()


def split_param_getters(g, scope, frozen, far):
    """Rule 2б: an argument of a function whose wire to a consumer is far (`far`, see far_param_wires) is read
    through a local getter of that argument standing flush to the consumer, instead of a long wire / reroute nodes
    from the entry node. One getter per (argument, consumer node): several pins of one call share it. The old
    pass-through reroutes of the wire are deleted by the layout (rule 5b) once the wire is short.
    Returns [(copy key, entry key, [moved logical edges])]; the getters join the scope."""
    groups = {}
    for e in param_candidates(g, scope, frozen):
        if wire_key(e) in far:
            groups.setdefault((e.src, e.spin, e.dst), []).append(e)
    copies = []
    for (ek, spin, dk) in sorted(groups, key=lambda t: (g.nodes[t[0]].label(), g.nodes[t[0]].pin(t[1]).name,
                                                         g.nodes[t[2]].label(), t[2])):
        ck = clone_param_getter(g, ek, g.nodes[ek].pin(spin))
        for e in groups[(ek, spin, dk)]:
            move_wire_to_copy(g, e, ck)
        scope.add(ck)
        copies.append((ck, ek, list(groups[(ek, spin, dk)])))
    return copies


def plan_copies(g, pos, copies):
    """Copies of shared sources for ue_graph.py STAGE='apply' (a new Self-Reference node, or add_get_variable_node
    for a getter; a getter of a function argument is made from a blank getter + its VariableReference - the entry
    of the plan is marked "param"; then the wires move to it). A target is the consumer pin, or the input of the
    first old reroute when the wire already has reroutes on it."""
    out = []
    for ck, k, es in copies:
        c, n = g.nodes[ck], g.nodes[k]
        targets, seen = [], set()
        for e in es:
            hk, hp = edge_head(g, e)
            if (hk, hp) in seen:                 # one reroute feeding several pins of a call
                continue
            seen.add((hk, hp))
            targets.append({"dst": g.nodes[hk].guid, "dpin": g.nodes[hk].pin(hp).name,
                            "dst_title": g.nodes[e.dst].label()})
        rec = {"key": ck, "guid": c.guid, "of": n.guid, "cls": c.cls, "var": c.var_name, "title": c.label(),
               "pin": next(pn.name for pn in c.pins if pn.out), "x": int(pos[ck][0]), "y": int(pos[ck][1]),
               "targets": targets}
        if getattr(c, "param", None):
            rec["param"] = {"scope": c.param[0], "name": c.param[1]}
        out.append(rec)
    return out


def copy_block_t3d(g, ck, pos, reroutes):
    """T3D block of a getter copy: the original's block with a new name, GUID, pin ids, position and links."""
    c = g.nodes[ck]
    k = c.copy_of
    n = g.nodes[k]
    s, e = g.blocks[n.block]
    pmap = {pn.key: q for pn, q in zip(n.pins, c.pins)}
    x, y = pos.get(ck, (c.x, c.y))
    out = []
    for ln in g.lines[s:e + 1]:
        st = ln.strip()
        if st.startswith("Begin Object"):
            ln = re.sub(r"\b%s\b" % re.escape(k), ck, ln)
        elif st.startswith("NodePosX="):
            ln = ln[:ln.index("NodePosX=")] + "NodePosX=%d" % int(x)
        elif st.startswith("NodePosY="):
            ln = ln[:ln.index("NodePosY=")] + "NodePosY=%d" % int(y)
        elif st.startswith("NodeGuid="):
            ln = ln[:ln.index("NodeGuid=")] + "NodeGuid=%s" % c.guid
        elif st.startswith("CustomProperties Pin ("):
            m = re.search(r"PinId=([0-9A-Fa-f]+)", ln)
            q = pmap.get(m.group(1)) if m else None
            if q is not None:
                ln = ln.replace("PinId=%s" % m.group(1), "PinId=%s" % q.key, 1)
                links = []
                for (dk, dpk) in q.links:
                    ks = reroutes.get((ck, q.key, dk, dpk))
                    links.append("%s %s," % ((ks[0], g.nodes[ks[0]].pins[0].key) if ks else (dk, dpk)))
                ln = re.sub(r"LinkedTo=\([^)]*\),", "", ln)
                if links:
                    ln = ln.replace("PersistentGuid=", "LinkedTo=(%s),PersistentGuid=" % "".join(links), 1)
        out.append(ln)
    return "\n".join(out)


def plan_knots(g, pos, lay):
    """New reroutes for ue_graph.py STAGE='apply': per rewired wire its two ends (GUID + pin name) and the knots
    in order with their positions. The apply creates the knots, rewires the wire through them and checks it."""
    out = []
    for (e, ks) in (lay.edge_rewrites if lay else []):
        sn, dn = g.nodes[e.src], g.nodes[e.dst]
        sp, dp = sn.pin(e.spin), dn.pin(e.dpin)
        if not sn.guid or not dn.guid or sp is None or dp is None:
            continue
        # the other wires of a pin that takes several (a call on several targets): unplugging the pin for the
        # reroute must not lose them, the apply plugs them back
        keep = []
        for (lk, lpk) in (dp.links if len(dp.links) > 1 and e.cat != "exec" else ()):
            ln = g.nodes.get(lk)
            lp = ln.pin(lpk) if ln is not None else None
            if ln is not None and lp is not None and ln.guid and (lk, lpk) != (e.src, e.spin):
                keep.append({"src": ln.guid, "spin": lp.name})
        out.append({"src": sn.guid, "spin": sp.name, "src_title": sn.label(),
                    "dst": dn.guid, "dpin": dp.name, "dst_title": dn.label(), "cat": e.cat,
                    "keep": keep,
                    "knots": [{"key": kk, "x": int(pos[kk][0]), "y": int(pos[kk][1])} for kk in ks]})
    return out


def plan_unknots(g, lay):
    """Old reroutes the layout deleted on short clear wires (rule 5b), for ue_graph.py STAGE='apply': per wire the
    two ends (GUID + pin name; the ORIGINAL source when the wire moved to a Self / getter copy - the copies are
    made afterwards and take the wire from there) and the reroutes with the place they stood at (restore puts them
    back). The apply plugs the wire straight in and deletes the reroutes."""
    out = []
    for rec in (lay.dropped if lay else []):
        e = rec["edge"]
        sn, dn = g.nodes[e.src], g.nodes[e.dst]
        sp, dp = sn.pin(e.spin), dn.pin(e.dpin)
        on, op = sn, sp
        if getattr(sn, "copy_of", None):
            on = g.nodes[sn.copy_of]
            op = next(pn for pn in on.pins if pn.out and pn.name == sp.name)
        keep = []
        if e.cat != "exec":
            for (lk, lpk) in dp.links:
                ln = g.nodes.get(lk)
                lp = ln.pin(lpk) if ln is not None and (lk, lpk) != (e.src, e.spin) else None
                if lp is not None and getattr(ln, "copy_of", None):      # a copy does not exist yet: the original
                    ln = g.nodes[ln.copy_of]
                    lp = next((pn for pn in ln.pins if pn.out and pn.name == lp.name), None)
                if lp is not None and ln.guid and (ln.key, lp.key) != (on.key, op.key):
                    keep.append({"src": ln.guid, "spin": lp.name})
        out.append({"src": on.guid, "spin": op.name, "src_title": on.label(),
                    "dst": dn.guid, "dpin": dp.name, "dst_title": dn.label(), "cat": e.cat, "keep": keep,
                    "knots": [{"id": rec["nodes"][k].guid, "x": int(rec["xy"][k][0]), "y": int(rec["xy"][k][1])}
                              for k in rec["knots"]]})
    return out


def build_plan(g, pos, comments, issues_before, issues_after, lay=None):
    moves = []
    for k, (x, y) in pos.items():
        n = g.nodes[k]
        if not n.guid or n.kind == "comment" or k.startswith("K2Node_Knot_KS") or getattr(n, "copy_of", None):
            continue
        if (x, y) != (n.x, n.y):
            moves.append({"id": n.guid, "x": int(x), "y": int(y), "from": [n.x, n.y], "title": n.label()})
    paste = []
    for i, c in enumerate(comments):
        old = g.nodes[c["key"]] if c.get("key") else None
        if old is not None and not comment_changed(g, c):
            continue
        # ue_graph.py STAGE='apply' creates a new comment (id None) or changes the existing one in place; the
        # t3d / replace_id pair is the clipboard fallback (clip-comments + Ctrl+V + STAGE='place_comments')
        color = c.get("color") or WHITE
        paste.append({"id": old.guid if old else None, "text": c["text"], "x": c["x"], "y": c["y"],
                      "w": c["w"], "h": c["h"], "color": color, "depth": c.get("depth", -1),
                      "old": {"text": old.title, "x": old.x, "y": old.y, "w": old.w, "h": old.h,
                              "color": c.get("old_color") or WHITE,
                              "depth": old.comment.get("depth", -1)} if old else None,
                      "replace_id": old.guid if old else None,
                      "t3d": comment_t3d(dict(c, guid=new_guid()), "EdGraphNode_Comment_KS%d" % (i + 1))})
    return {"blueprint": g.blueprint, "graph": g.graph_name, "moves": moves, "comments": paste,
            "unknots": plan_unknots(g, lay),
            "copies": plan_copies(g, pos, getattr(lay, "copies", [])),
            "knots": plan_knots(g, pos, lay),
            "comments_t3d": "\n".join(c["t3d"] for c in paste) + ("\n" if paste else ""),
            "known_comment_ids": [n.guid for n in g.nodes.values() if n.kind == "comment"],
            "summary_before": summarize(issues_before), "summary_after": summarize(issues_after),
            "issues": issues_json(g, issues_after)}


def run_layout(g, scope, frozen, unconnected, classes0, before, args, copies):
    """Comment groups + the layout run on the graph g. Sets the layout options on args. Returns
    (layout, positions, comment groups, unconnected nodes, nodes of wires that cross into them). main() runs it
    for real; far_param_wires() runs it on a copy of the graph as a trial."""
    groups = comment_groups(g, before, scope, args, classes0, unconnected)
    dead, cross = unconnected_cut(g, unconnected)
    args.frozen = frozen
    args.pack_groups = groups
    args.unconnected_nodes = dead
    args.unconnected_groups = [nodes for _, nodes in unconnected]
    args.docks = unconnected_anchors(g, scope, unconnected, dead)
    args.pack = not args.no_pack
    lay = Layout(g, scope - frozen, args)
    lay.copies = copies
    pos = lay.run()
    return lay, pos, groups, dead, cross


def main(argv=None):
    ap = argparse.ArgumentParser(description="kill-spaghetti Blueprint layout")
    ap.add_argument("mode", choices=["list", "check", "layout", "clip-comments", "verify"],
                    help="list: roots and comments of a graph; check: validate as is; layout: compute new positions; "
                         "clip-comments: put the comments of --plan on the clipboard for a Ctrl+V in the graph; "
                         "verify: --in <export before apply> --after <export after apply> - nothing deleted, "
                         "wiring identical, only reroutes / getter copies / comments added")
    ap.add_argument("--after", help="verify: T3D export of the graph after apply (its .titles.json is read too)")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--in", dest="input", help="T3D file: Ctrl+C selection or ue_graph.py whole-graph export")
    src.add_argument("--clip-in", action="store_true", help="read T3D from the Windows clipboard")
    ap.add_argument("--titles", help="editor titles JSON (default: <input>.titles.json next to the .t3d)")
    ap.add_argument("--event", action="append", help="scope: event / custom event / function entry and its whole chain")
    ap.add_argument("--nodes", action="append", help="scope: comma-separated NodeGuids, T3D names or titles")
    ap.add_argument("--inside-comment", action="append", help="scope: nodes inside an existing comment (by its text)")
    ap.add_argument("--expand", action="store_true", help="with --nodes: add exec-downstream nodes and providers")
    ap.add_argument("--all", action="store_true", help="whole-graph export: lay out every chain")
    ap.add_argument("--comment", help="add a comment box around the whole scope with this text")
    ap.add_argument("--group", action="append",
                    help='add a comment around a fragment: "Text[|colour]=sel,sel,From..To,@Event"')
    ap.add_argument("--group-providers", action="store_true", help="--group also wraps the providers of listed nodes")
    ap.add_argument("--color", default="auto",
                    help="colour of new comments: auto (by the topic of the logic), a topic id (%s), #rrggbb or "
                         "R,G,B[,A] (FLinearColor, 0-1 or 0-255)" % ", ".join(TOPIC_BY_ID))
    ap.add_argument("--recolor", action="store_true",
                    help="give existing comments of the scope their topic colour even if somebody picked one")
    ap.add_argument("--keep-colors", action="store_true",
                    help="never change the colour of an existing comment (by default a white / black / grey one "
                         "of the scope gets its topic colour)")
    ap.add_argument("--no-pack", action="store_true",
                    help="leave every chain at its own root's place instead of packing the blocks next to each other")
    ap.add_argument("--keep-comments", action="store_true", help="do not refit existing comments")
    ap.add_argument("--no-unconnected", action="store_true",
                    help="do not pull unconnected chains (an exec start with no wire into it) next to the scope "
                         "and do not wrap them in a red '%s' comment" % UNCONNECTED_TEXT)
    ap.add_argument("--anchor", choices=["root", "bbox"], default="root",
                    help="root: each chain's first node stays put; bbox: top-left of the scope stays put")
    ap.add_argument("--no-new-knots", action="store_true", help="never add reroute nodes")
    ap.add_argument("--keep-knots", action="store_true",
                    help="keep the old reroute nodes on short wires (by default a short forward wire with nothing in "
                         "its way loses its pass-through reroutes and goes direct: rule 5b)")
    ap.add_argument("--no-copies", action="store_true",
                    help="never give a shared Self-Reference / self getter, or a far function argument, a copy next to each "
                         "of its consumers")
    ap.add_argument("--force", action="store_true",
                    help="lay out every chain of the scope, also the ones that are already clean (no error/warning)")
    ap.add_argument("--fast", action="store_true", help="list: skip per-chain issue counts")
    ap.add_argument("--out-t3d", help="write T3D with new positions (+knots, +comments) - selection input only")
    ap.add_argument("--clip-out", action="store_true", help="put the output T3D on the clipboard")
    ap.add_argument("--plan", help="write a JSON plan for ue_graph.py STAGE='apply'")
    ap.add_argument("--report", help="write a JSON report")
    ap.add_argument("--svg", help="SVG preview of the result (of the input in check mode)")
    ap.add_argument("--svg-before", help="SVG preview of the input")
    args = ap.parse_args(argv)
    args.color = parse_color(args.color)

    if args.mode == "clip-comments":
        if not args.plan or not os.path.exists(args.plan):
            raise SystemExit("clip-comments needs --plan <plan.json written by layout>")
        with open(args.plan, encoding="utf-8") as f:
            plan = json.load(f)
        if not plan.get("comments"):
            print("the plan has no comments to paste")
            return 0
        clip_write(plan["comments_t3d"])
        print("%d comment(s) on the clipboard: click an empty spot of %s in %s, press Ctrl+V, then run "
              "ue_graph.py STAGE='place_comments' with this plan" % (len(plan["comments"]), plan.get("graph"),
                                                                     plan.get("blueprint")))
        return 0
    if args.mode == "verify":
        if not args.input or not args.after:
            raise SystemExit("verify needs --in <export before apply> and --after <export after apply>")
        problems, notes = verify_graphs(load_t3d_file(args.input, args.titles), load_t3d_file(args.after))
        for n in notes:
            print(n)
        for p in problems:
            print("   [error] " + p)
        print("verify: %s" % ("OK - the chain is intact, only positions changed" if not problems
                              else "%d problem(s) - the layout changed the graph; restore from the backup" % len(problems)))
        return 0 if not problems else 2
    if not (args.input or args.clip_in):
        raise SystemExit("give the input: --in <file.t3d> or --clip-in")

    g = load_input(args)
    if args.mode == "list":
        list_graph(g, args)
        return 0
    # new reroutes: pasted with the T3D in scenario B, created and wired by ue_graph.py STAGE='apply' in A
    args.new_knots = not args.no_new_knots
    args.drop_knots = not args.keep_knots
    # a T3D result goes back through Ctrl+V, which snaps to the grid; an API plan (--plan) keeps exact pin rows
    args.grid = (g.source == "t3d") and not args.plan
    scope = select_scope(g, args)
    ext = g.source == "graph"
    before = View(g, {})
    scope, unconnected = take_unconnected(g, before, scope, args)
    classes0 = classify_comments(g, before, scope)
    issues_before = analyze(g, before, scope, check_external=ext, classes=classes0, drop_knots=args.drop_knots)
    if args.svg_before and args.mode == "layout":
        # drawn now: the layout deletes reroutes and adds copies, the picture of the input must show the input
        with open(args.svg_before, "w", encoding="utf-8") as f:
            f.write(render_svg(g, before, list(scope), [], issues_before, "before"))
    if g.external_links and g.source == "t3d":
        names = sorted({(g.nodes[a].label(), b) for (a, _, b, _) in g.external_links})
        issues_before.append(("warn", "external_link",
                              "links to %d node(s) outside the copied selection; a T3D paste would drop them - "
                              "apply through the editor (--plan) instead: %s"
                              % (len(names), ", ".join("%s->%s" % nb for nb in names[:6])), []))

    if args.mode == "check":
        print("scope: %d node(s); blueprint=%s graph=%s" % (len(scope), g.blueprint or "?", g.graph_name or "?"))
        print_issues("input", issues_before)
        if args.report:
            with open(args.report, "w", encoding="utf-8") as f:
                json.dump({"blueprint": g.blueprint, "graph": g.graph_name, "scope": len(scope),
                           "summary": summarize(issues_before), "issues": issues_json(g, issues_before)},
                          f, ensure_ascii=False, indent=1)
        if args.svg or args.svg_before:
            with open(args.svg or args.svg_before, "w", encoding="utf-8") as f:
                f.write(render_svg(g, before, scope, [], issues_before, "input"))
        return 0 if not [i for i in issues_before if i[0] == "error"] else 2

    frozen = set() if args.force else clean_chains(g, scope, issues_before)
    if frozen:
        print("not re-laid out (already clean, --force to lay them out too; packing may move them as a whole): %s"
              % ", ".join(sorted(g.nodes[k].label() for k in scope_roots(g, frozen) if g.nodes[k].kind == "exec")))
    copies = split_shared_getters(g, scope, frozen) if not args.no_copies else []
    if not args.no_copies and g.source == "graph":
        # rule 2б: inside a function an argument is read through a getter next to its consumer, not by a long wire
        far = far_param_wires(g, scope, frozen, unconnected, classes0, args, copies)
        copies += split_param_getters(g, scope, frozen, far)
    for ck, k, es in copies:
        print("%s copy: %s for %s" % ("Self" if g.nodes[k].cls == "K2Node_Self"
                                      else "argument getter" if getattr(g.nodes[ck], "param", None) else "getter",
                                      g.nodes[ck].label() if g.nodes[k].kind == "exec" else g.nodes[k].label(),
                                      ", ".join(sorted({g.nodes[e.dst].label() for e in es}))))
    lay, pos, groups, dead, cross = run_layout(g, scope, frozen, unconnected, classes0, before, args, copies)
    if (args.out_t3d or args.clip_out) and g.source == "t3d":
        snap_for_paste(g, pos)
    scope = lay.scope | frozen
    gone = {kk for rec in lay.dropped for kk in rec["knots"]}      # deleted reroutes (rule 5b): not in the graph now
    if gone:
        dead, cross = dead - gone, cross - gone
        for gr in groups:
            gr["members"] = set(gr["members"]) - gone
        args.docks = [(set(nodes) - gone, anchors) for (nodes, anchors) in args.docks]
    after = View(g, pos)
    classes = classify_comments(g, before, scope)
    cross |= {kk for (e, ks) in lay.edge_rewrites if (e.src in dead) != (e.dst in dead) for kk in ks}
    for gr in groups:
        if gr.get("scope"):                                    # + the new reroutes, not the unconnected chains
            gr["members"] = set(gr["members"]) | (scope - dead - cross)
        else:                                                  # new reroutes on wires inside a fragment
            for (e, ks) in lay.edge_rewrites:
                if e.src in gr["members"] and e.dst in gr["members"]:
                    gr["members"] = set(gr["members"]) | set(ks)
    nest_unconnected(g, after, groups, args.docks, lay.edge_rewrites)
    comments = assign_colors(g, before, plan_comments(g, before, after, groups), args)
    for c in sorted(comments, key=lambda c: (c["y"], c["x"])):
        if comment_changed(g, c):
            print("comment %-40s %-7s %-12s %s" % (repr(c["text"].replace("\n", " ")[:38]),
                                                   "new" if not c.get("key") else "changed", c["topic"],
                                                   "%s (%s)" % (color_hex(c["color"]), c["color_src"])))
    reroutes = {(e.src, e.spin, e.dst, e.dpin): ks for (e, ks) in lay.edge_rewrites}
    issues_after = analyze(g, after, scope, comments, check_external=ext, classes=classes, reroutes=reroutes,
                           drop_knots=args.drop_knots)
    # a wire the router already reported (with its advice) is not reported a second time by analyze
    advised = {frozenset(it[3]) for it in lay.notes if it[1] == "wire_cross"}
    seen, uniq = set(), []
    for it in lay.notes + issues_after:
        key = (it[0], it[1], it[2])
        if it[1] == "wire_cross" and it not in lay.notes and frozenset(it[3]) in advised:
            continue
        if key not in seen:
            seen.add(key)
            uniq.append(it)
    issues_after = uniq

    print("scope: %d node(s), %d new reroute(s), %d reroute(s) deleted on short wires, %d getter copy(ies), "
          "%d comment(s) new or changed, %d block(s) moved by packing; blueprint=%s graph=%s"
          % (len(scope), len(lay.new_knots), len(gone), len(copies), len([c for c in comments if comment_changed(g, c)]),
             len(lay.packed), g.blueprint or "?", g.graph_name or "?"))
    print_issues("before", issues_before, 12)
    print_issues("after ", issues_after)

    if args.out_t3d or args.clip_out:
        if g.source != "t3d":
            raise SystemExit("--out-t3d/--clip-out need a Ctrl+C selection as input; for a graph export use --plan")
        text = write_t3d(g, pos, comments, lay)
        if args.out_t3d:
            with open(args.out_t3d, "w", encoding="utf-8") as f:
                f.write(text)
        if args.clip_out:
            clip_write(text)
            print("T3D is on the clipboard: delete the old nodes in the graph, then Ctrl+V")
    if args.plan:
        plan = build_plan(g, pos, comments, issues_before, issues_after, lay)
        with open(args.plan, "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False, indent=1)
        nnew = sum(1 for c in plan["comments"] if not c["id"])
        print("plan: %d move(s), %d new comment(s), %d comment(s) to change, %d new reroute(s) on %d wire(s), "
              "%d reroute(s) to delete on %d short wire(s), %d getter copy(ies) -> %s"
              % (len(plan["moves"]), nnew, len(plan["comments"]) - nnew,
                 sum(len(w["knots"]) for w in plan["knots"]), len(plan["knots"]),
                 sum(len(w["knots"]) for w in plan["unknots"]), len(plan["unknots"]), len(plan["copies"]), args.plan))
    if args.report:
        rep = {"blueprint": g.blueprint, "graph": g.graph_name, "scope": len(scope),
               "summary_before": summarize(issues_before), "summary_after": summarize(issues_after),
               "issues_before": issues_json(g, issues_before), "issues_after": issues_json(g, issues_after),
               "nodes": [{"id": g.nodes[k].guid or k, "title": g.nodes[k].label(), "kind": g.nodes[k].kind,
                          "w": g.nodes[k].w, "h": g.nodes[k].h, "from": [g.nodes[k].x, g.nodes[k].y],
                          "to": list(pos.get(k, (g.nodes[k].x, g.nodes[k].y)))} for k in sorted(scope)],
               "comments": [{k: v for k, v in c.items() if k != "members"} for c in comments]}
        with open(args.report, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=1)
    if args.svg:
        with open(args.svg, "w", encoding="utf-8") as f:
            f.write(render_svg(g, after, scope, comments, issues_after, "after", reroutes))
    return 0 if not [i for i in issues_after if i[0] == "error"] else 2


if __name__ == "__main__":
    sys.exit(main())
