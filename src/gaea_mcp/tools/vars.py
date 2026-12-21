"""Tool ``vars``: the variables of a terrain (Vars tab), bindings to node parameters, Var nodes.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Every shape written here is one Gaea saved: a variable is an entry of
``Automation.Variables`` (capture 06), a binding an entry of ``Automation.Bindings`` plus the value in
the node parameter (capture 07), a Var node is a node (capture 15). ``unbind`` removes the binding
entry again and ``expose_knobs`` is add + bind for several parameters; neither writes a new shape.
A build can override any variable without touching the file: ``build start variables={name: value}``
(passed to Swarm as a ``--vars`` JSON file).
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..config import get_config
from ..core import features as ft
from ..core import graph as g
from ..core import views
from ..core.errors import GaeaError
from ..core.params import param_info
from ..core.sandbox import split_version
from ..core.skeleton import asset, nodes
from ..core.templates import get_templates
from ..strict import make_strict
from .common import guard, need, open_terrain, reply, save, to_json

VarsAction = Literal["list", "add", "set", "bind", "unbind", "add_var_node", "expose_knobs"]
VarType = Literal["Int", "Float", "Bool", "Choice", "Text", "Color"]
KNOB_TYPES = {"float": "Float", "int": "Int", "bool": "Bool"}
MAX_KNOBS = 12


def _bindings(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return asset(doc)["Automation"]["Bindings"]["$values"]


def _variables(doc: dict[str, Any]) -> dict[str, Any]:
    return asset(doc)["Automation"]["Variables"]


def _kind(item: dict[str, Any]) -> str:
    return str(item.get("Type") or "Text")  # a Text variable is saved without a Type


def _bound(doc: dict[str, Any], name: str) -> list[str]:
    table = nodes(doc)
    out = []
    for entry in _bindings(doc):
        if entry["Variable"] == name:
            node = table.get(str(entry["Node"]))
            out.append(f"{views.label(node) if node else entry['Node']}.{entry['Property']}")
    return out


def _line(doc: dict[str, Any], item: dict[str, Any]) -> str:
    kind = _kind(item)
    value = item["Value"]
    if kind == "Choice":
        choices = (item.get("ExtraData") or {}).get("$values", [])
        shown = f"{choices[int(value)] if 0 <= int(value) < len(choices) else value} of {'|'.join(choices)}"
    elif kind == "Int":
        shown = str(int(value))
    else:
        shown = views.show(value) if not isinstance(value, str) else repr(value)
    span = (
        f" [{views.show(item['Min'])}..{views.show(item['Max'])}]" if "Min" in item and "Max" in item else ""
    )
    bound = _bound(doc, item["Name"])
    return f"{item['Name']} ({kind}) = {shown}{span}" + (f" -> {', '.join(bound)}" if bound else "")


def list_vars(doc: dict[str, Any], detail: bool) -> str:
    table = _variables(doc)
    if detail:
        rows = [
            {"name": v["Name"], "type": _kind(v), "value": v["Value"], "bound": _bound(doc, v["Name"])}
            for v in table.values()
        ]
        return to_json({"variables": rows, "expressions": asset(doc)["Automation"]["Expressions"]})
    expressions = asset(doc)["Automation"]["Expressions"]
    lines = [f"{len(table)} variables, {len(_bindings(doc))} bindings, {len(expressions)} expressions"]
    lines += [_line(doc, item) for item in table.values()]
    lines += [f"expression {key} = {text.strip()}" for key, text in expressions.items()]
    if table:
        lines.append("build with other values: build start variables={name: value}")
    return reply(lines)


def _sync(doc: dict[str, Any], name: str) -> list[str]:
    """Write a variable's value into every node parameter bound to it (what capture 07 shows)."""
    done = []
    for entry in [b for b in _bindings(doc) if b["Variable"] == name]:
        ft.bind(doc, entry["Node"], entry["Property"], name)
        done.append(f"{entry['Node']}.{entry['Property']}")
    return done


def _split(ref: str) -> tuple[str, str]:
    node, dot, param = str(ref).rpartition(".")
    if not dot or not node or not param:
        raise GaeaError("bad_knob", f"{ref!r} is not <node>.<Param>", 'e.g. "Mountain.Height" or "101.Seed"')
    return node, param


def _knob(doc: dict[str, Any], ref: str, given: Any, taken: set[str]) -> tuple[str, str]:
    """One exposed parameter: a variable of the parameter's type, bound to it; returns (name, line)."""
    node_ref, param = _split(ref)
    node = g.find_node(doc, node_ref)
    template = g.lookup_template(get_templates(), g.node_kind(node))
    info = param_info(template, param)
    if info is None or info.key is None:
        raise GaeaError(
            "unknown_param", f"{template.name} has no parameter {param!r}", "use catalog describe_node"
        )
    kind = KNOB_TYPES.get(info.type)
    if kind is None:
        raise GaeaError(
            "bad_knob", f"{ref}: a {info.type} parameter cannot be a knob", "knobs are float, int or bool"
        )
    options = given if isinstance(given, dict) else {"value": given}
    extra = set(options) - {"value", "min", "max", "name"}
    if extra:
        raise GaeaError("bad_knob", f"{ref}: unknown keys {sorted(extra)}", "use value, min, max, name")
    value = options.get("value")
    if value is None:
        value = node.get(info.key)
    if value is None:
        raise GaeaError(
            "no_value", f"{ref} has no saved value (it is at Gaea's default)", f'pass one: {{"{ref}": 0.5}}'
        )
    name = options.get("name") or re.sub(r"\W+", "_", f"{node.get('Name', template.name)}_{info.key}").strip(
        "_"
    )
    if name in taken or name in _variables(doc):
        raise GaeaError("duplicate_variable", f"A variable {name!r} exists", "pass another name")
    low, high = options.get("min"), options.get("max")
    if kind == "Bool":
        ft.add_variable(doc, name, kind, bool(value))
        span = ""
    else:
        number = float(value)
        if low is None:
            low = min(0.0, number)
        if high is None:  # no ranges are known (Nodes.json has none): a range around the value
            high = (
                65535
                if info.key == "Seed"
                else max(1.0, 2.0 * number)
                if kind == "Float"
                else max(100, 2 * number)
            )
        if kind == "Int":
            value, low, high = int(number), int(low), int(high)
        else:
            value, low, high = number, float(low), float(high)
        if not low <= value <= high:
            raise GaeaError("bad_range", f"{ref}: {value} is outside {low}..{high}", "pass min and max")
        ft.add_variable(doc, name, kind, value, minimum=low, maximum=high)
        span = f" [{views.show(low)}..{views.show(high)}]"
    ft.bind(doc, node["Id"], info.key, name)
    taken.add(name)
    return name, f"{name} ({kind}) = {views.show(value)}{span} -> {views.label(node)}.{info.key}"


def edit_vars(
    action: str,
    file: str,
    name: str | None = None,
    type: str | None = None,  # noqa: A002 - the argument name the model sees
    value: Any = None,
    min: float | None = None,  # noqa: A002
    max: float | None = None,  # noqa: A002
    choices: list[str] | None = None,
    node: int | str | None = None,
    param: str | None = None,
    expression: str | None = None,
    knobs: dict[str, Any] | None = None,
    save_to: str | None = None,
    detail: bool = False,
) -> str:
    cfg = get_config()
    path, doc = open_terrain(file, cfg)
    if action == "list":
        return list_vars(doc, detail)
    templates = get_templates()
    warnings: list[str] = []
    lines: list[str]
    if action == "add":
        name = need(name, "name", action)
        if name in _variables(doc):
            raise GaeaError("duplicate_variable", f"A variable {name!r} exists", "use vars set")
        if value is None:
            raise GaeaError("missing_argument", "add needs value", "pass value")
        kind = type or (
            "Bool" if isinstance(value, bool) else "Float" if isinstance(value, int | float) else "Text"
        )
        if kind in ("Int", "Float") and (min is None or max is None):
            raise GaeaError("missing_argument", f"A {kind} variable needs min and max", "pass min and max")
        if kind == "Int":
            assert min is not None and max is not None
            value, min, max = int(value), int(min), int(max)  # noqa: A001
        if kind == "Color":
            if not isinstance(value, list | tuple):
                raise GaeaError(
                    "bad_value", f"Color variable needs [r, g, b], got {value!r}", "pass [r, g, b]"
                )
            value = tuple(value)
        ft.add_variable(doc, name, kind, value, minimum=min, maximum=max, choices=choices)
        lines = ["added " + _line(doc, _variables(doc)[name])]
    elif action == "set":
        name = need(name, "name", action)
        if value is None:
            raise GaeaError("missing_argument", "set needs value", "pass value")
        ft.set_variable(doc, name, tuple(value) if isinstance(value, list) else value)
        synced = _sync(doc, name)
        lines = ["set " + _line(doc, _variables(doc)[name])]
        if synced:
            lines.append(f"{len(synced)} bound parameters updated")
    elif action == "bind":
        target = g.find_node(doc, need(node, "node", action))
        ft.bind(doc, target["Id"], need(param, "param", action), need(name, "name", action), templates)
        entry = _bindings(doc)[-1]
        shown = views.show(target[entry["Property"]])
        lines = [f"bound {views.label(target)}.{entry['Property']} to {name} (now {shown})"]
    elif action == "unbind":
        target = g.find_node(doc, need(node, "node", action))
        template = g.lookup_template(templates, g.node_kind(target))
        key = template.key(need(param, "param", action)) or param
        entries = _bindings(doc)
        found = [b for b in entries if b["Node"] == target["Id"] and b["Property"] == key]
        if not found:
            raise GaeaError("not_bound", f"{views.label(target)}.{key} is not bound", "use vars list")
        entries[:] = [b for b in entries if b not in found]
        lines = [f"unbound {views.label(target)}.{key} from {found[0]['Variable']} (the value stays)"]
    elif action == "add_var_node":
        name = need(name, "name", action)
        if name not in _variables(doc):
            raise GaeaError("unknown_variable", f"No variable {name!r}", "use vars add first")
        params: dict[str, Any] = {"VariableName": name}
        if expression is not None:
            params["Expression"] = expression
        if value is not None:
            params["DefaultValue"] = views.show(value) if not isinstance(value, str) else value
        new, warnings = g.create_node(doc, g.lookup_template(templates, "Var"), params)
        lines = [f"added {views.label(new)} for {name}" + (f": {expression}" if expression else "")]
        if node is not None:
            source = g.find_node(doc, node)
            spot = source["Position"]
            new["Position"] = {"X": g.f32(spot.get("X", 0.0) + g.X_STEP), "Y": spot.get("Y", g.ORIGIN[1])}
            out = g.primary_port(source, "Out")
            g.connect(doc, source["Id"], new["Id"], out, "In")
            lines[0] += f" <- {source['Id']}.{out}"
    else:  # expose_knobs
        wanted = need(knobs, "knobs", action)
        if len(wanted) > MAX_KNOBS:
            raise GaeaError("too_many_knobs", f"{len(wanted)} knobs", f"at most {MAX_KNOBS} per call")
        taken: set[str] = set()
        lines = [_knob(doc, ref, given, taken)[1] for ref, given in wanted.items()]
        lines.insert(0, f"exposed {len(lines)} knobs (variables bound to parameters)")
    base = split_version(path.stem)[0]
    out_path, notes = save(doc, base, f"vars.{action}", path, save_to, warnings, cfg)
    if detail:
        return to_json({"file": str(out_path), "done": lines, "warnings": notes})
    return reply([f"saved: {out_path}", *lines, *notes])


def register(mcp: MCPServer) -> None:
    """Register the ``vars`` tool on ``mcp``."""

    @mcp.tool(name="vars", structured_output=False)
    def vars_tool(
        action: Annotated[
            VarsAction,
            Field(description="list | add | set | bind | unbind | add_var_node | expose_knobs"),
        ],
        file: Annotated[
            str, Field(max_length=260, description="terrain name (alpine or alpine_v003) or path")
        ],
        name: Annotated[str | None, Field(max_length=60, description="variable name")] = None,
        type: Annotated[  # noqa: A002
            VarType | None, Field(description="add: Int | Float | Bool | Choice | Text | Color")
        ] = None,
        value: Annotated[
            Any,
            Field(description="add, set: the value (Choice: index; Color: [r, g, b]); add_var_node: default"),
        ] = None,
        min: Annotated[float | None, Field(description="add: lowest value (Int, Float)")] = None,  # noqa: A002
        max: Annotated[float | None, Field(description="add: highest value (Int, Float)")] = None,  # noqa: A002
        choices: Annotated[
            list[str] | None, Field(max_length=50, description="add: the entries of a Choice")
        ] = None,
        node: Annotated[
            int | str | None, Field(description="bind, unbind: node id or name; add_var_node: its input")
        ] = None,
        param: Annotated[
            str | None, Field(max_length=60, description="bind, unbind: parameter, GUI name or JSON key")
        ] = None,
        expression: Annotated[
            str | None, Field(max_length=400, description="add_var_node: e.g. x*2 (x = the variable)")
        ] = None,
        knobs: Annotated[
            dict[str, Any] | None,
            Field(description='expose_knobs: "<node>.<Param>" -> null | value | {value,min,max,name}'),
        ] = None,
        save_to: Annotated[
            str | None,
            Field(
                max_length=200,
                description="project or full folder; default: sandbox, or next to an outside file",
            ),
        ] = None,
        detail: Annotated[bool, Field(description="JSON result")] = False,
    ) -> str:
        """Variables of a terrain: list, add, set, bind to a node parameter, Var node, expose parameters."""
        return guard(
            "vars",
            action,
            lambda: edit_vars(
                action,
                file,
                name,
                type,
                value,
                min,
                max,
                choices,
                node,
                param,
                expression,
                knobs,
                save_to,
                detail,
            ),
        )

    make_strict(mcp, "vars")
