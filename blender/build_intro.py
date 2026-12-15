"""Build + render assets/demo-intro.mp4 (8s, 720p, 30fps) plus preview PNG.

Run: blender --background --factory-startup --python blender/build_intro.py
Style: minimal motion graphics — warm near-black background, cream type,
coral accent, self-drawing price curve, staggered bars/chips, slow push-in.
Non-destructive: starts from an empty scene; saves assets/demo-intro.blend
so the animation can be tweaked later in the Blender GUI.
"""

import math
import os
from pathlib import Path

import bpy

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
ASSETS.mkdir(parents=True, exist_ok=True)

FPS = 30
END_FRAME = 240  # 8 seconds

# --------------------------------------------------------------------------
# Clean scene + helpers
# --------------------------------------------------------------------------

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.frame_start = 1
scene.frame_end = END_FRAME
scene.render.fps = FPS

COLL = bpy.data.collections.new("DemoIntro")
scene.collection.children.link(COLL)


def link(obj, parent=None):
    COLL.objects.link(obj)
    if parent is not None:
        obj.parent = parent
    return obj


def make_mat(name, rgb, emission=0.0, roughness=0.85):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    mat.diffuse_color = (*rgb, 1.0)  # Workbench MATERIAL shading reads this
    bsdf = mat.node_tree.nodes["Principled BSDF"]
    bsdf.inputs["Base Color"].default_value = (*rgb, 1.0)
    bsdf.inputs["Roughness"].default_value = roughness
    if emission > 0:
        for key in ("Emission Color", "Emission"):
            if key in bsdf.inputs:
                bsdf.inputs[key].default_value = (*rgb, 1.0)
                break
        if "Emission Strength" in bsdf.inputs:
            bsdf.inputs["Emission Strength"].default_value = emission
    return mat


# Values are linear-workflow RGB; comments give the intended sRGB display.
CREAM = make_mat("cream", (0.89, 0.84, 0.75), emission=0.25)      # sRGB ~ #F2EFE6
CORAL = make_mat("coral", (0.70, 0.17, 0.08), emission=0.9)       # sRGB ~ #D97757
TAN = make_mat("tan", (0.59, 0.50, 0.40), emission=0.3)           # sRGB ~ #C9BBA8
DARK_PANEL = make_mat("panel", (0.030, 0.026, 0.022), emission=0.15)
BG_MAT = make_mat("bg", (0.008, 0.007, 0.006), emission=0.55)     # sRGB ~ #141312
DOT_MAT = make_mat("dots", (0.10, 0.08, 0.06), emission=0.5)

FONT_BOLD = None
for candidate in (r"C:\Windows\Fonts\arialbd.ttf", r"C:\Windows\Fonts\ARIALBD.TTF"):
    if os.path.exists(candidate):
        FONT_BOLD = bpy.data.fonts.load(candidate)
        break
FONT_REG = None
for candidate in (r"C:\Windows\Fonts\arial.ttf", r"C:\Windows\Fonts\ARIAL.TTF"):
    if os.path.exists(candidate):
        FONT_REG = bpy.data.fonts.load(candidate)
        break


def add_text(name, body, size, y, x=0.0, z=0.0, mat=CREAM, font=FONT_BOLD, parent=None):
    curve = bpy.data.curves.new(name, "FONT")
    curve.body = body
    curve.align_x = "CENTER"
    curve.align_y = "CENTER"
    curve.size = size
    curve.extrude = 0.012
    if font is not None:
        curve.font = font
    curve.materials.append(mat)
    obj = bpy.data.objects.new(name, curve)
    obj.location = (x, y, z)
    return link(obj, parent=parent)


def add_box(name, loc, scale, mat, parent=None, bevel=0.0):
    bpy.ops.mesh.primitive_cube_add(location=loc)
    obj = bpy.context.active_object
    obj.name = name
    obj.scale = scale
    # move from global scene collection into ours
    for coll in list(obj.users_collection):
        coll.objects.unlink(obj)
    link(obj, parent=parent)
    if mat:
        obj.data.materials.append(mat)
    if bevel > 0:
        mod = obj.modifiers.new("soft", "BEVEL")
        mod.width = bevel
        mod.segments = 3
    return obj


def key(obj, frame, loc=None, scale=None):
    if loc is not None:
        obj.location = loc
        obj.keyframe_insert("location", frame=frame)
    if scale is not None:
        obj.scale = scale
        obj.keyframe_insert("scale", frame=frame)


def rise(obj, final_loc, start_frame, rise_by=0.38, settle=26):
    x, y, z = final_loc
    key(obj, start_frame, loc=(x, y - rise_by, z), scale=(0.94, 0.94, 1.0))
    key(obj, start_frame + settle * 2 // 3, loc=(x, y + 0.05, z), scale=(1.015, 1.015, 1.0))
    key(obj, start_frame + settle, loc=(x, y, z), scale=(1.0, 1.0, 1.0))


# --------------------------------------------------------------------------
# Backdrop: panel + dot grid + world
# --------------------------------------------------------------------------

add_box("Backdrop", (0, 0, -0.35), (16, 9.5, 0.1), BG_MAT)

verts, faces = [], []
step = 1.3
for gx in range(-6, 7):
    for gy in range(-3, 4):
        cx, cy, r = gx * step, gy * step, 0.035
        base = len(verts)
        for i in range(8):
            a = 2 * math.pi * i / 8
            verts.append((cx + r * math.cos(a), cy + r * math.sin(a), -0.12))
        faces.append(tuple(base + i for i in range(8)))
mesh = bpy.data.meshes.new("DotGrid")
mesh.from_pydata(verts, [], faces)
mesh.materials.append(DOT_MAT)
link(bpy.data.objects.new("DotGrid", mesh))

world = bpy.data.worlds.new("World")
scene.world = world
world.use_nodes = True
world.node_tree.nodes["Background"].inputs[0].default_value = (0.03, 0.028, 0.025, 1.0)
world.node_tree.nodes["Background"].inputs[1].default_value = 1.0

# Lights: soft key from camera side + warm coral rim point
key_light_data = bpy.data.lights.new("Key", "AREA")
key_light_data.energy = 900
key_light_data.shape = "RECTANGLE"
key_light_data.size = 10
key_light_data.size_y = 6
key_light = link(bpy.data.objects.new("Key", key_light_data))
key_light.location = (0, 2.0, 10)

rim_data = bpy.data.lights.new("Rim", "POINT")
rim_data.energy = 220
rim_data.color = (0.9, 0.45, 0.3)
rim = link(bpy.data.objects.new("Rim", rim_data))
rim.location = (6.5, -2.5, 4)

# --------------------------------------------------------------------------
# Titles
# --------------------------------------------------------------------------

title1 = add_text("Title1", "SOLANA TOKEN", 1.12, 2.35)
rise(title1, (0, 2.35, 0), 12)
title2 = add_text("Title2", "DUE-DILIGENCE AGENT", 0.60, 1.32, mat=CORAL)
rise(title2, (0, 1.32, 0), 26)
subtitle = add_text(
    "CoinGecko data  ·  Solana mint checks  ·  Grounded risk score",
    "CoinGecko data  ·  Solana mint checks  ·  Grounded risk score",
    0.27, 0.68, mat=TAN, font=FONT_REG,
)
rise(subtitle, (0, 0.68, 0), 44, rise_by=0.25)

bar = add_box("AccentBar", (0, 1.02, 0.02), (1.4, 0.045, 0.02), CORAL)
key(bar, 20, scale=(0.01, 0.045, 0.02))
key(bar, 58, scale=(1.4, 0.045, 0.02))

# --------------------------------------------------------------------------
# Self-drawing price curve + travelling dot
# --------------------------------------------------------------------------

curve = bpy.data.curves.new("PriceCurve", "CURVE")
curve.dimensions = "3D"
curve.resolution_u = 48
curve.bevel_depth = 0.045
curve.bevel_resolution = 3
curve.fill_mode = "FULL"  # tube-only curve; fill has no visual effect here
curve.materials.append(CORAL)
spline = curve.splines.new("BEZIER")
chart_pts = [
    (-6.0, -2.05), (-4.6, -2.55), (-3.2, -1.85), (-1.6, -2.35),
    (0.0, -1.55), (1.4, -2.15), (2.8, -1.35), (4.4, -1.75), (6.0, -1.15),
]
spline.bezier_points.add(len(chart_pts) - 1)
for bp, (cx, cy) in zip(spline.bezier_points, chart_pts):
    bp.co = (cx, cy, 0.0)
    bp.handle_left_type = "AUTO"
    bp.handle_right_type = "AUTO"
curve_obj = link(bpy.data.objects.new("PriceCurve", curve))
curve.bevel_factor_end = 0.0
curve.keyframe_insert("bevel_factor_end", frame=30)
curve.bevel_factor_end = 1.0
curve.keyframe_insert("bevel_factor_end", frame=155)

bpy.ops.mesh.primitive_uv_sphere_add(radius=0.11, location=(*chart_pts[0], 0.0))
dot = bpy.context.active_object
dot.name = "ChartDot"
for coll in list(dot.users_collection):
    coll.objects.unlink(dot)
link(dot)
dot.data.materials.append(CORAL)
# Manual path keys (Follow Path constraint proved unreliable here):
# place the dot at each chart point, timed by cumulative segment length.
_seg_lengths = []
_total_len = 0.0
for _a, _b in zip(chart_pts, chart_pts[1:]):
    _len = math.hypot(_b[0] - _a[0], _b[1] - _a[1])
    _seg_lengths.append(_len)
    _total_len += _len
_cum = 0.0
for _i, (_cx, _cy) in enumerate(chart_pts):
    _frame = 30 if _i == 0 else 30 + round(125 * _cum / _total_len)
    dot.location = (_cx, _cy, 0.0)
    dot.keyframe_insert("location", frame=_frame)
    if _i < len(_seg_lengths):
        _cum += _seg_lengths[_i]
_ = curve_obj

# --------------------------------------------------------------------------
# Volume bars rising along the bottom
# --------------------------------------------------------------------------

heights = [0.35, 0.55, 0.45, 0.8, 0.6, 0.95, 0.5, 0.75, 0.65, 1.05, 0.7, 0.9, 0.8, 1.15]
for i, h in enumerate(heights):
    x = -5.9 + i * 0.91
    mat = CORAL if i % 4 == 3 else TAN
    bar_obj = add_box(f"VolBar{i:02d}", (x, -3.35 + h / 2, -0.05), (0.16, h / 2, 0.06), mat)
    start = 55 + i * 5
    key(bar_obj, start, loc=(x, -3.35, -0.05), scale=(0.16, 0.01, 0.06))
    key(bar_obj, start + 22, loc=(x, -3.35 + h / 2, -0.05), scale=(0.16, h / 2, 0.06))

# --------------------------------------------------------------------------
# Feature chips (slide in, gentle bob)
# --------------------------------------------------------------------------

chips = [
    ("RISK SCORE", -4.35),
    ("POOL LIQUIDITY", 0.0),
    ("MINT CHECKS", 4.35),
]
for idx, (label, cx) in enumerate(chips):
    empty = link(bpy.data.objects.new(f"Chip{idx}", None))
    empty.location = (cx + 2.6, -0.35, 0.05)
    card = add_box(f"ChipCard{idx}", (0, 0, 0), (1.85, 0.34, 0.07), DARK_PANEL, parent=empty, bevel=0.16)
    txt = add_text(f"ChipText{idx}", label, 0.24, 0.0, mat=CREAM, font=FONT_BOLD, parent=empty)
    txt.location = (0, 0, 0.10)
    start = 85 + idx * 16
    key(empty, start, loc=(cx + 2.6, -0.35, 0.05), scale=(0.85, 0.85, 1.0))
    key(empty, start + 26, loc=(cx, -0.30, 0.05), scale=(1.02, 1.02, 1.0))
    key(empty, start + 38, loc=(cx, -0.35, 0.05), scale=(1.0, 1.0, 1.0))
    key(empty, 190, loc=(cx, -0.29, 0.05))
    key(empty, END_FRAME, loc=(cx, -0.35, 0.05))
    _ = (card, txt)

footer = add_text(
    "Footer", "COINGECKO API  ·  SOLANA RPC  ·  NO FINANCIAL ADVICE",
    0.20, -3.68, mat=TAN, font=FONT_REG,
)
rise(footer, (0, -3.68, 0), 165, rise_by=0.22)

# --------------------------------------------------------------------------
# Camera slow push-in
# --------------------------------------------------------------------------

cam_data = bpy.data.cameras.new("Camera")
cam_data.lens = 44
cam_data.clip_start = 0.1
cam_data.clip_end = 100
cam = link(bpy.data.objects.new("Camera", cam_data))
cam.location = (0, 0.35, 20.5)
key(cam, 1, loc=(0, 0.35, 20.5))
key(cam, END_FRAME, loc=(0, 0.05, 16.8))
scene.camera = cam

# --------------------------------------------------------------------------
# Render settings + save + preview still + animation
# --------------------------------------------------------------------------

scene.render.resolution_x = 1280
scene.render.resolution_y = 720
scene.render.resolution_percentage = 100
# Workbench FLAT/MATERIAL: flat motion-graphics look, and EEVEE crashes in
# background mode on this Steam build (5.3.1, exit 0xC0000409) while
# Cycles takes ~8s/frame at 32 samples. Flat vector style suits the brief.
scene.render.engine = "BLENDER_WORKBENCH"
scene.display.shading.light = "FLAT"
scene.display.shading.color_type = "MATERIAL"
scene.display.shading.show_cavity = False
scene.display.shading.show_object_outline = False
scene.render.image_settings.media_type = "VIDEO"
scene.render.ffmpeg.format = "MPEG4"
scene.render.ffmpeg.codec = "H264"
scene.render.ffmpeg.constant_rate_factor = "MEDIUM"
scene.render.ffmpeg.audio_codec = "NONE"

blend_path = str(ASSETS / "demo-intro.blend")
bpy.ops.wm.save_as_mainfile(filepath=blend_path)
print(f"SAVED_BLEND {blend_path}")

# Preview still near the end pose (frame 185), does not affect the mp4.
scene.frame_set(185)
preview_path = str(ASSETS / "demo-intro-preview.png")
scene.render.filepath = preview_path
scene.render.image_settings.media_type = "IMAGE"
scene.render.image_settings.file_format = "PNG"
bpy.ops.render.render(write_still=True)
print(f"PREVIEW {preview_path}")

scene.frame_set(1)
scene.render.image_settings.media_type = "VIDEO"
video_path = str(ASSETS / "demo-intro.mp4")
scene.render.filepath = video_path
bpy.ops.render.render(animation=True)
print(f"VIDEO_DONE {video_path}")
