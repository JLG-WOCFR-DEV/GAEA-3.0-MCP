"""Runs inside Blender: build the scene described by scene.json, or measure a saved one.

Author: Jérôme Le Gousse (JLG-WOCFR-DEV)

blender -b --factory-startup --python blender_scene.py -- build scene.json
blender -b scene.blend --python blender_scene.py -- check scene.json

Metres everywhere. x east, y north, z up; the centre of the tile is the origin, z = 0 is height 0 of the
map. Row 0 of a picture is the north edge. The relief is made by a modifier that reads the height map, so
the file stays small and the density of the grid can be changed later.
"""

# ruff: noqa: T201
import json
import math
import os
import sys

import bpy  # pyright: ignore[reportMissingImports] - only inside Blender
import numpy as np
from mathutils import Vector  # pyright: ignore[reportMissingImports]


def sock(sockets, name):
    """The active socket of that name (a Mix node has one per data type)."""
    return next(s for s in sockets if s.name == name and s.enabled)


def picture(path, data):
    img = bpy.data.images.load(path)
    img.name = os.path.splitext(os.path.basename(path))[0]
    img.colorspace_settings.name = "Non-Color" if data else "sRGB"
    return img


def set_input(mod, name, value):
    ident = mod.node_group.interface.items_tree[name].identifier
    try:
        mod.properties.inputs[ident]["value"] = value  # Blender 5
    except AttributeError:
        mod[ident] = value


def heightfield():
    """Grid + height map -> relief."""
    ng = bpy.data.node_groups.new("GN_Heightfield", "GeometryNodeTree")
    for name, kind, default in (
        ("Height", "Image", None),
        ("Width", "Float", 1000.0),
        ("Relief", "Float", 100.0),
        ("Vertices", "Int", 1024),
        ("Material", "Material", None),
    ):
        s = ng.interface.new_socket(name=name, in_out="INPUT", socket_type="NodeSocket" + kind)
        if default is not None:
            s.default_value = default
    ng.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    add, link = ng.nodes.new, ng.links.new
    i, o = add("NodeGroupInput"), add("NodeGroupOutput")
    grid = add("GeometryNodeMeshGrid")
    for a, b in (
        ("Width", "Size X"),
        ("Width", "Size Y"),
        ("Vertices", "Vertices X"),
        ("Vertices", "Vertices Y"),
    ):
        link(i.outputs[a], grid.inputs[b])
    tex = add("GeometryNodeImageTexture")
    tex.interpolation, tex.extension = "Linear", "EXTEND"
    link(i.outputs["Height"], tex.inputs["Image"])
    link(grid.outputs["UV Map"], tex.inputs["Vector"])
    red = add("FunctionNodeSeparateColor")
    link(tex.outputs["Color"], red.inputs["Color"])
    up = add("ShaderNodeMath")
    up.operation = "MULTIPLY"
    link(red.outputs[0], up.inputs[0])
    link(i.outputs["Relief"], up.inputs[1])
    offset = add("ShaderNodeCombineXYZ")
    link(up.outputs[0], offset.inputs["Z"])
    move = add("GeometryNodeSetPosition")
    link(grid.outputs["Mesh"], move.inputs["Geometry"])
    link(offset.outputs[0], move.inputs["Offset"])
    uv = add("GeometryNodeStoreNamedAttribute")
    uv.data_type, uv.domain = "FLOAT2", "CORNER"
    uv.inputs["Name"].default_value = "UVMap"
    link(move.outputs[0], uv.inputs["Geometry"])
    link(grid.outputs["UV Map"], sock(uv.inputs, "Value"))
    smooth = add("GeometryNodeSetShadeSmooth")
    link(uv.outputs[0], smooth.inputs[0])
    mat = add("GeometryNodeSetMaterial")
    link(smooth.outputs[0], mat.inputs["Geometry"])
    link(i.outputs["Material"], mat.inputs["Material"])
    link(mat.outputs[0], o.inputs[0])
    for k, n in enumerate(ng.nodes):
        n.location = (220 * (k % 6), -260 * (k // 6))
    return ng


def ground(images, spec):
    """The colour map; bare rock on the cliffs, debris on the deposits, gravel in the bed."""
    m = bpy.data.materials.new("M_Terrain")
    m.use_nodes = True
    nt = m.node_tree
    nt.nodes.clear()
    add, link = nt.nodes.new, nt.links.new
    out, bsdf = add("ShaderNodeOutputMaterial"), add("ShaderNodeBsdfPrincipled")
    bsdf.inputs["Roughness"].default_value = 0.9
    link(bsdf.outputs[0], out.inputs["Surface"])
    # from the position, so that other meshes of the scene can share the material
    at, place = add("ShaderNodeMapping"), add("ShaderNodeNewGeometry")
    at.inputs["Location"].default_value = (0.5, 0.5, 0.0)
    at.inputs["Scale"].default_value = (1 / spec["width_m"], 1 / spec["width_m"], 0.0)
    link(place.outputs["Position"], at.inputs["Vector"])

    def tex(img):
        n = add("ShaderNodeTexImage")
        n.image, n.label, n.extension = img, img.name, "EXTEND"
        link(at.outputs[0], n.inputs["Vector"])
        return n.outputs["Color"]

    def mix(factor, a, b, label):
        n = add("ShaderNodeMix")
        n.data_type, n.label = "RGBA", label
        for name, v in (("Factor", factor), ("A", a), ("B", b)):
            if isinstance(v, bpy.types.NodeSocket):
                link(v, sock(n.inputs, name))
            else:
                sock(n.inputs, name).default_value = v
        return sock(n.outputs, "Result")

    grain = add("ShaderNodeTexNoise")
    grain.inputs["Scale"].default_value, grain.inputs["Detail"].default_value = 0.15, 10.0
    link(place.outputs["Position"], grain.inputs["Vector"])
    fac = next(s for s in grain.outputs if s.enabled)
    rock = mix(fac, (0.20, 0.19, 0.17, 1), (0.52, 0.50, 0.46, 1), "Rock")
    base = (
        tex(images["color"])
        if "color" in images
        else mix(fac, (0.06, 0.08, 0.03, 1), (0.20, 0.20, 0.10, 1), "Ground")
    )
    colours = {"deposits": (0.42, 0.38, 0.31, 1), "cliffs": rock, "river": (0.46, 0.45, 0.41, 1)}
    for role, colour in colours.items():
        if role in images:
            base = mix(tex(images[role]), base, colour, role)
    link(base, bsdf.inputs["Base Color"])
    for role, img in images.items():
        if role.startswith("mask:"):
            tex(img)  # there to be used, not connected
    bump = add("ShaderNodeBump")
    bump.inputs["Strength"].default_value, bump.inputs["Distance"].default_value = 0.5, 0.6
    link(fac, bump.inputs["Height"])
    link(bump.outputs[0], bsdf.inputs["Normal"])
    for k, n in enumerate(nt.nodes):
        n.location = (-1500 + 260 * (k % 7), 600 - 320 * (k // 7))
    return m


def river(path, scene_coll):
    d = np.load(path)
    v, f = d["v"], d["f"]
    me = bpy.data.meshes.new("River")
    me.vertices.add(len(v))
    me.vertices.foreach_set("co", v.ravel())
    me.loops.add(f.size)
    me.loops.foreach_set("vertex_index", f.ravel())
    me.polygons.add(len(f))
    me.polygons.foreach_set("loop_start", np.arange(0, f.size, 4))
    me.update(calc_edges=True)
    me.shade_smooth()
    m = bpy.data.materials.new("M_River")
    m.use_nodes = True
    nt = m.node_tree
    nt.nodes.clear()
    add, link = nt.nodes.new, nt.links.new
    out, body, clear, mix = (
        add("ShaderNode" + k) for k in ("OutputMaterial", "BsdfPrincipled", "BsdfTransparent", "MixShader")
    )
    body.inputs["Base Color"].default_value = (0.075, 0.20, 0.175, 1)
    body.inputs["Roughness"].default_value, body.inputs["IOR"].default_value = 0.05, 1.333
    clear.inputs["Color"].default_value = (0.50, 0.78, 0.72, 1)
    mix.inputs[0].default_value = 0.5
    link(clear.outputs[0], mix.inputs[1])
    link(body.outputs[0], mix.inputs[2])
    link(mix.outputs[0], out.inputs["Surface"])
    me.materials.append(m)
    ob = bpy.data.objects.new("River", me)
    scene_coll.objects.link(ob)
    return ob


def build(spec):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    s = bpy.context.scene
    s.unit_settings.system, s.unit_settings.length_unit = "METRIC", "METERS"
    images = {role: picture(path, role != "color") for role, path in spec["images"].items()}
    me = bpy.data.meshes.new("Terrain")
    ter = bpy.data.objects.new("Terrain", me)
    s.collection.objects.link(ter)
    mod = ter.modifiers.new("Heightfield", "NODES")
    mod.node_group = heightfield()
    values = {
        "Height": images["height"],
        "Width": spec["width_m"],
        "Relief": spec["relief_m"],
        "Vertices": spec["vertices"],
        "Material": ground(images, spec),
    }
    for name, value in values.items():
        set_input(mod, name, value)
    for key, value in spec["origin"].items():  # where the tile lies in the real world
        if value is not None:
            ter[key] = value
    if spec.get("river"):
        river(spec["river"], s.collection)
    if spec.get("horizon") and "horizon" in images:
        hspec = spec["horizon"]
        hme = bpy.data.meshes.new("Horizon")
        hob = bpy.data.objects.new("Horizon", hme)
        s.collection.objects.link(hob)
        hmod = hob.modifiers.new("Heightfield", "NODES")
        hmod.node_group = mod.node_group
        hmat = bpy.data.materials.new("HorizonMaterial")
        hmat.use_nodes = True
        hbsdf = next(
            (n for n in hmat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"),
            None,
        )
        if hbsdf is not None:
            hbsdf.inputs["Base Color"].default_value = (0.24, 0.22, 0.19, 1.0)
            hbsdf.inputs["Roughness"].default_value = 0.92
        for hname, hval in (
            ("Height", images["horizon"]),
            ("Width", float(hspec["size_m"])),
            ("Relief", float(hspec["relief_m"])),
            ("Vertices", int(hspec["resolution"])),
            ("Material", hmat),
        ):
            set_input(hmod, hname, hval)
        hob.location = (
            float(hspec["center_x_m"]),
            -float(hspec["center_z_m"]),
            float(hspec["base_altitude_m"]) - float(spec["origin"].get("base_altitude_m") or 0.0),
        )
    # one sun for the lamp and the sky
    azimuth, elevation = (math.radians(v) for v in spec["sun"])
    lamp = bpy.data.objects.new("Sun", bpy.data.lights.new("Sun", "SUN"))
    lamp.data.energy, lamp.data.color, lamp.data.angle = 5.0, (1.0, 0.86, 0.68), math.radians(0.53)
    lamp.rotation_euler = (math.pi / 2 - elevation, 0, math.pi - azimuth)
    s.collection.objects.link(lamp)
    world = bpy.data.worlds.new("World")
    world.use_nodes = True
    s.world, nt = world, world.node_tree
    nt.nodes.clear()
    sky, bg, out = (nt.nodes.new("ShaderNode" + k) for k in ("TexSky", "Background", "OutputWorld"))
    sky.sun_disc, sky.sun_elevation, sky.sun_rotation = False, elevation, azimuth
    bg.inputs["Strength"].default_value = 0.13
    nt.links.new(sky.outputs[0], bg.inputs[0])
    # seen from above there is no ground beyond the tile: a pale haze there, for the eye only
    way, height, below, eye, both, haze, pick = (
        nt.nodes.new("ShaderNode" + k)
        for k in ("TexCoord", "SeparateXYZ", "MapRange", "LightPath", "Math", "Background", "MixShader")
    )
    below.inputs["From Min"].default_value, below.inputs["From Max"].default_value = 0.10, -0.02
    both.operation = "MULTIPLY"
    haze.inputs["Color"].default_value = (0.50, 0.58, 0.68, 1)
    nt.links.new(way.outputs["Generated"], height.inputs[0])
    nt.links.new(height.outputs["Z"], below.inputs["Value"])
    nt.links.new(below.outputs[0], both.inputs[0])
    nt.links.new(eye.outputs["Is Camera Ray"], both.inputs[1])
    nt.links.new(both.outputs[0], pick.inputs[0])
    nt.links.new(bg.outputs[0], pick.inputs[1])
    nt.links.new(haze.outputs[0], pick.inputs[2])
    nt.links.new(pick.outputs[0], out.inputs["Surface"])
    s.view_settings.exposure = 0.3
    # the whole tile, from the south-east
    w = spec["width_m"]
    cam = bpy.data.objects.new("Camera", bpy.data.cameras.new("Camera"))
    middle = Vector((0, 0, 0.4 * spec["relief_m"]))
    cam.location = (0.62 * w, -0.95 * w, 0.55 * w + spec["relief_m"])
    cam.rotation_euler = (middle - cam.location).to_track_quat("-Z", "Y").to_euler()
    cam.data.lens, cam.data.clip_start, cam.data.clip_end = 35, max(0.1, w / 1e4), 20 * w
    s.collection.objects.link(cam)
    s.camera = cam
    s.render.engine = "CYCLES"
    s.cycles.samples, s.cycles.use_denoising = 64, True
    s.render.resolution_x, s.render.resolution_y = 1600, 900
    bpy.ops.wm.save_as_mainfile(filepath=spec["blend"], compress=True)
    bpy.ops.file.make_paths_relative()
    bpy.ops.wm.save_mainfile()
    if spec.get("preview"):
        prefs = bpy.context.preferences.addons["cycles"].preferences
        for kind in ("OPTIX", "CUDA", "HIP", "METAL", "ONEAPI"):
            try:
                prefs.compute_device_type = kind
                prefs.get_devices()
            except TypeError:
                continue
            on = [d for d in prefs.devices if d.type == kind]
            if on:
                for d in prefs.devices:
                    d.use = d.type == kind
                s.cycles.device = "GPU"
                break
        s.render.filepath = spec["preview"]
        bpy.ops.render.render(write_still=True)


def check(spec):
    """Numbers of the reopened file; the server compares them with the height map it wrote."""
    ter = bpy.data.objects["Terrain"]
    ev = ter.evaluated_get(bpy.context.evaluated_depsgraph_get())
    me = ev.to_mesh()
    co = np.empty(len(me.vertices) * 3, np.float32)
    me.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3)
    n = spec["vertices"]
    grid = {}
    # nearest vertex of every asked place, found by its position: the order of the vertices is not assumed
    half = spec["width_m"] / 2
    col = np.rint((co[:, 0] + half) / spec["width_m"] * (n - 1)).astype(int)
    row = np.rint((half - co[:, 1]) / spec["width_m"] * (n - 1)).astype(int)
    z = np.full((n, n), np.nan, np.float32)
    z[row, col] = co[:, 2]
    np.save(spec["check_npy"], z)
    grid.update(
        vertices=len(co),
        size=[float(np.ptp(co[:, k])) for k in range(3)],
        spaces={i.name: i.colorspace_settings.name for i in bpy.data.images if i.filepath},
        missing=[
            i.name for i in bpy.data.images if i.filepath and not os.path.isfile(bpy.path.abspath(i.filepath))
        ],
        relative=all(i.filepath.startswith("//") for i in bpy.data.images if i.filepath),
        origin={
            k: ter[k] for k in ter.keys() if not k.startswith("_") and isinstance(ter[k], (int, float, str))
        },
        version=bpy.app.version_string,
    )
    lamp, sky = (
        bpy.data.objects["Sun"],
        next(n for n in bpy.context.scene.world.node_tree.nodes if n.type == "TEX_SKY"),
    )
    toward = lamp.matrix_world.to_quaternion() @ Vector((0, 0, 1))
    grid["sun"] = [
        math.degrees(math.atan2(toward.x, toward.y)) % 360,
        math.degrees(math.asin(max(-1, min(1, toward.z)))),
        math.degrees(sky.sun_rotation) % 360,
        math.degrees(sky.sun_elevation),
    ]
    if bpy.data.objects.get("River"):
        grid["river_z"] = [
            float(v[2])
            for v in (
                min(bpy.data.objects["River"].bound_box, key=lambda b: b[2]),
                max(bpy.data.objects["River"].bound_box, key=lambda b: b[2]),
            )
        ]
    if bpy.data.objects.get("Horizon") and spec.get("horizon"):
        hspec = spec["horizon"]
        hob = bpy.data.objects["Horizon"]
        hev = hob.evaluated_get(bpy.context.evaluated_depsgraph_get())
        hme = hev.to_mesh()
        hco = np.empty(len(hme.vertices) * 3, np.float32)
        hme.vertices.foreach_get("co", hco)
        hco = hco.reshape(-1, 3) + np.array(
            [hob.location.x, hob.location.y, hob.location.z], dtype=np.float32
        )
        hn = int(hspec["resolution"])
        hsize = float(hspec["size_m"])
        hhalf = hsize / 2.0
        hcol = np.rint((hco[:, 0] - hob.location.x + hhalf) / hsize * (hn - 1)).astype(int)
        hrow = np.rint((hhalf - (hco[:, 1] - hob.location.y)) / hsize * (hn - 1)).astype(int)
        hz = np.full((hn, hn), np.nan, np.float32)
        hz[np.clip(hrow, 0, hn - 1), np.clip(hcol, 0, hn - 1)] = hco[:, 2]
        # Compare Terrain perimeter vertices against bilinearly sampled Horizon mesh Z
        border = (row == 0) | (row == n - 1) | (col == 0) | (col == n - 1)
        bx, by, bz_ter = co[border, 0], co[border, 1], co[border, 2]
        fx = np.clip((bx - hob.location.x + hhalf) / hsize * (hn - 1), 0.0, hn - 1.0001)
        fy = np.clip((hhalf - (by - hob.location.y)) / hsize * (hn - 1), 0.0, hn - 1.0001)
        x0, y0 = np.floor(fx).astype(int), np.floor(fy).astype(int)
        tx, ty = fx - x0, fy - y0
        top = hz[y0, x0] * (1.0 - tx) + hz[y0, x0 + 1] * tx
        bot = hz[y0 + 1, x0] * (1.0 - tx) + hz[y0 + 1, x0 + 1] * tx
        bz_hor = top * (1.0 - ty) + bot * ty
        valid = np.isfinite(bz_hor)
        if np.any(valid):
            bdiff = np.abs(bz_ter[valid] - bz_hor[valid])
            grid["horizon_mesh_seam_median_m"] = round(float(np.median(bdiff)), 4)
            grid["horizon_mesh_seam_max_m"] = round(float(np.max(bdiff)), 4)
    with open(spec["check_json"], "w", encoding="utf-8") as fh:
        json.dump(grid, fh)


if __name__ == "__main__":
    mode, file = sys.argv[-2:]
    with open(file, encoding="utf-8") as handle:
        data = json.load(handle)
    {"build": build, "check": check}[mode](data)
