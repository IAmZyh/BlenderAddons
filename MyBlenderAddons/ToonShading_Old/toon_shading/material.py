import math

import bpy

from .shader import FRAME_NAME, build_shader


# Blender 5 always has a shader node tree. Its legacy use_nodes setter is a no-op.
_CAN_DISABLE_NODES = bpy.app.version < (5, 0, 0)
_FRAME_KEY = "toon_shading_generated"
_SURFACE_KEY = "toon_shading_original_surface"
_DIRECTION_KEY = "toon_shading_direction"
_OUTPUT_KEY = "toon_shading_generated_output"
_DISABLED_NODES_KEY = "toon_shading_originally_disabled_nodes"
_VIEWPORT_SOURCE_KEY = "toon_shading_originally_used_viewport_color"
_BLEND_MODE_KEY = "toon_shading_original_blend_mode"
_MUTED_LINK_KEY = "toon_shading_originally_muted_surface"
_COLOR_NODES = {
    "BSDF_ANISOTROPIC",
    "BSDF_DIFFUSE",
    "BSDF_GLASS",
    "BSDF_GLOSSY",
    "BSDF_PRINCIPLED",
    "BSDF_REFRACTION",
    "BSDF_TOON",
    "EMISSION",
}


def _linked(socket):
    if socket is not None:
        for link in socket.links:
            if link.is_valid and not link.is_muted:
                return link.from_socket
    return None


def _surface_link(socket):
    link = next(iter(socket.links), None)
    if link is None:
        return None, False
    return link.from_socket, link.is_muted


def _value(socket):
    source = _linked(socket)
    if source is not None:
        return source
    if socket is None:
        return None
    default = socket.default_value
    return tuple(default) if hasattr(default, "__len__") else default


def _through_reroutes(socket):
    visited = set()
    while socket is not None and socket.node.type == "REROUTE":
        node = socket.node
        if node.as_pointer() in visited:
            return None
        visited.add(node.as_pointer())
        socket = _linked(node.inputs[0])
    return socket


def _frame_for(socket):
    node = socket.node if socket is not None else None
    while node is not None:
        if node.type == "FRAME" and node.get(_FRAME_KEY):
            return node
        node = node.parent
    return None


def _nested_base_texture(group_node):
    """Find the explicitly labelled diffuse image in a packed toon group."""
    group = group_node.node_tree
    if group is None:
        return None
    if group_node.inputs.get("目-鞋") is not None and group_node.inputs.get("Fac") is not None:
        if _value(group_node.inputs["Fac"]) == 0 and _value(group_node.inputs["目-鞋"]) == 1:
            shoe = group.nodes.get("mmd_base_tex.001")
            if shoe is not None and shoe.type == "TEX_IMAGE" and shoe.image:
                return shoe
    textures = [
        n for n in group.nodes
        if n.type == "TEX_IMAGE" and n.image and (
            n.label in {"Diffuse", "Mmd Base Tex"} or n.name in {"Diffuse", "mmd_base_tex"}
        )
    ]
    if len(textures) != 1:
        return None
    texture = textures[0]
    coords = _through_reroutes(_linked(texture.inputs["Vector"]))
    if coords is not None and coords.node.type != "UVMAP":
        return None
    return texture


def _source_settings(tree, original, material, settings):
    sources = {"color": tuple(settings.base_color), "alpha": 1.0, "normal": None, "uv": None}
    alpha_factors = []
    source = _through_reroutes(original)
    transfer_color = settings.use_original_color
    color_found = not transfer_color

    # Follow the visible branch of the common Transparent BSDF sandwich.
    visited = set()
    while source is not None and source.node.type == "MIX_SHADER":
        node = source.node
        if node.as_pointer() in visited:
            break
        visited.add(node.as_pointer())
        first = _through_reroutes(_linked(node.inputs[1]))
        second = _through_reroutes(_linked(node.inputs[2]))
        if first is not None and first.node.type == "BSDF_TRANSPARENT":
            alpha_factors.append((_value(node.inputs[0]), False))
            source = second
        elif second is not None and second.node.type == "BSDF_TRANSPARENT":
            alpha_factors.append((_value(node.inputs[0]), True))
            source = first
        elif isinstance(_value(node.inputs[0]), (int, float)):
            factor = _value(node.inputs[0])
            if factor not in {0.0, 1.0}:
                break
            source = second if factor else first
        else:
            break

    if source is not None:
        node = source.node
        if node.type in _COLOR_NODES:
            if transfer_color:
                color = node.inputs.get("Base Color") or node.inputs.get("Color")
                if color is not None:
                    sources["color"] = _value(color)
                    color_found = True
            if node.inputs.get("Alpha") is not None:
                sources["alpha"] = _value(node.inputs["Alpha"])
            sources["normal"] = _linked(node.inputs.get("Normal"))
        elif node.type == "BSDF_TRANSPARENT":
            sources["alpha"] = 0.0
        elif node.type == "GROUP":
            if transfer_color:
                color = node.inputs.get("Base Color") or node.inputs.get("Base Tex")
                if color is not None:
                    sources["color"] = _value(color)
                    color_found = True
                else:
                    texture = _nested_base_texture(node)
                    if texture is not None:
                        sources["color"] = _copy_texture(tree, texture).outputs["Color"]
                        color_found = True
            # Alpha may be an input to a group's lighting math. Reuse a group's
            # alpha only via its original transparency mix.
            sources["normal"] = _linked(node.inputs.get("Normal"))
        elif transfer_color and source.type == "RGBA":
            sources["color"] = source
            color_found = True

    if not color_found:
        sources["color"] = tuple(material.diffuse_color)
    if original is None:
        sources["alpha"] = float(material.diffuse_color[3])
    color = sources["color"]
    if isinstance(color, bpy.types.NodeSocket):
        texture_out = _through_reroutes(color)
        if texture_out is not None and texture_out.node.type == "TEX_IMAGE":
            coords = _through_reroutes(_linked(texture_out.node.inputs["Vector"]))
            # Controls and textures share an explicit UV map when one is used.
            if coords is not None and coords.node.type == "UVMAP":
                sources["uv"] = coords

    for alpha, inverted in alpha_factors:
        if inverted:
            alpha = _alpha_math(tree, "SUBTRACT", 1.0, alpha)
        sources["alpha"] = _alpha_math(tree, "MULTIPLY", sources["alpha"], alpha)
    return sources, transfer_color and not color_found and original is not None


def _copy_texture(tree, original):
    texture = tree.nodes.new("ShaderNodeTexImage")
    texture.label = "沿用原材质底色贴图"
    texture.image = original.image
    texture.interpolation = original.interpolation
    texture.extension = original.extension
    texture.projection = original.projection
    texture.projection_blend = original.projection_blend
    coords = _through_reroutes(_linked(original.inputs["Vector"]))
    if coords is not None:
        uv = tree.nodes.new("ShaderNodeUVMap")
        uv.uv_map = coords.node.uv_map
        uv.from_instancer = coords.node.from_instancer
        uv.location = (-760, 420)
        tree.links.new(uv.outputs["UV"], texture.inputs["Vector"])
    texture.location = (-520, 420)
    return texture


def _alpha_math(tree, operation, a, b):
    a_socket = isinstance(a, bpy.types.NodeSocket)
    b_socket = isinstance(b, bpy.types.NodeSocket)
    if not a_socket and not b_socket:
        return a * b if operation == "MULTIPLY" else a - b
    if operation == "MULTIPLY":
        if not a_socket and a == 1.0:
            return b
        if not b_socket and b == 1.0:
            return a
    node = tree.nodes.new("ShaderNodeMath")
    node.operation = operation
    node.use_clamp = True
    node.label = "原材质透明度"
    node.hide = True
    node.location = (-440, -440)
    for i, value in enumerate((a, b)):
        if isinstance(value, bpy.types.NodeSocket):
            tree.links.new(value, node.inputs[i])
        else:
            node.inputs[i].default_value = value
    return node.outputs[0]


def _direction(scene, settings):
    if settings.direction_object is not None:
        return settings.direction_object, False
    for obj in scene.objects:
        if obj.get(_DIRECTION_KEY):
            return obj, False
    obj = bpy.data.objects.new("TOON_灯光方向", None)
    scene.collection.objects.link(obj)
    obj[_DIRECTION_KEY] = True
    obj.empty_display_type = "SINGLE_ARROW"
    obj.empty_display_size = 0.5
    obj.rotation_euler = (math.radians(30), 0.0, math.radians(-70))
    return obj, True


def _old_nodes(tree, frame):
    if frame is None:
        return []
    owned = []
    for node in tree.nodes:
        if node == frame or not node.get(_FRAME_KEY):
            continue
        parent = node.parent
        while parent is not None and parent != frame:
            parent = parent.parent
        if parent == frame:
            owned.append(node)
    return owned


def _remove_nodes(tree, nodes):
    nodes = list(dict.fromkeys(nodes))
    anim = tree.animation_data
    if nodes and anim is not None:
        prefixes = tuple(node.path_from_id() + "." for node in nodes)
        for driver in list(anim.drivers):
            if driver.data_path.startswith(prefixes):
                anim.drivers.remove(driver)
    for node in reversed(nodes):
        tree.nodes.remove(node)


def _surface_output(tree, engine):
    target = "CYCLES" if engine == "CYCLES" else "EEVEE"
    output = tree.get_output_node(target)
    if output is None:
        output = tree.nodes.new("ShaderNodeOutputMaterial")
        output.target = target
        output.is_active_output = True
        output.location = (320, 160)
        output[_OUTPUT_KEY] = True
    return output.inputs["Surface"]


def _legacy_blend_mode(material, engine=None):
    # Some 4.1 builds expose both EEVEE engines and both material APIs.
    if bpy.app.version >= (4, 2, 0) or engine == "BLENDER_EEVEE_NEXT":
        return None
    return getattr(material, "blend_method", None)


def _generated_frames(tree):
    return [n for n in tree.nodes if n.type == "FRAME" and n.get(_FRAME_KEY)] if tree is not None else []


def has_toon_shading(material):
    return bool(_generated_frames(material.node_tree))


def _original_source(owned_nodes):
    reference = next((n for n in owned_nodes if n.get(_SURFACE_KEY)), None)
    return _linked(reference.inputs[0]) if reference is not None else None


def _ensure_editable(material):
    if material.library is not None and material.override_library is None:
        raise ValueError("该材质来自链接库。请先将材质本地化。")


def apply_material(context, material, settings):
    _ensure_editable(material)
    face_object = settings.face_object
    face_bone = settings.face_bone.strip()
    if settings.part == "FACE" and settings.face_sdf and face_bone:
        if face_object is None or face_object.type != "ARMATURE" or face_object.pose.bones.get(face_bone) is None:
            raise ValueError("请选择含有该头骨的骨架，或清空头骨字段。")

    viewport_source = _CAN_DISABLE_NODES and not material.use_nodes
    engine = context.scene.render.engine
    old_blend = _legacy_blend_mode(material, engine)
    if viewport_source:
        material.use_nodes = True
    tree = material.node_tree
    if tree is None:
        if viewport_source:
            material.use_nodes = False
        raise RuntimeError("无法创建该材质的着色器节点树。")
    before = {n.as_pointer() for n in tree.nodes}
    surface = previous = direction = None
    previous_muted = False
    created_direction = False
    changed_blend = False
    enabled_nodes = viewport_source
    try:
        previous_frames = _generated_frames(tree)
        disable_nodes_on_revert = (
            any(f.get(_DISABLED_NODES_KEY, False) for f in previous_frames)
            or (not previous_frames and enabled_nodes)
        )
        original_blend = next((f[_BLEND_MODE_KEY] for f in previous_frames if _BLEND_MODE_KEY in f), None)
        surface = _surface_output(tree, engine)
        previous, previous_muted = _surface_link(surface)
        old_frame = _frame_for(previous)
        old_nodes = _old_nodes(tree, old_frame)
        original = previous
        original_muted = previous_muted
        if old_frame is not None:
            original = _original_source(old_nodes)
            original_muted = bool(old_frame.get(_MUTED_LINK_KEY, False))
            viewport_source = bool(old_frame.get(_VIEWPORT_SOURCE_KEY, viewport_source))
        if not viewport_source:
            source = None if original_muted else original
            sources, color_fallback = _source_settings(tree, source, material, settings)
        else:
            color = material.diffuse_color if settings.use_original_color else settings.base_color
            sources = {"color": tuple(color), "alpha": float(material.diffuse_color[3]), "normal": None, "uv": None}
            color_fallback = False
        direction, created_direction = _direction(context.scene, settings)
        result = build_shader(tree, settings, sources, direction, face_object, face_bone)
        frame = result.node
        while frame.parent is not None:
            frame = frame.parent
        if frame.type != "FRAME":
            raise RuntimeError("未生成卡通着色节点框。")
        frame[_FRAME_KEY] = True
        frame[_DISABLED_NODES_KEY] = disable_nodes_on_revert
        frame[_VIEWPORT_SOURCE_KEY] = viewport_source
        frame[_MUTED_LINK_KEY] = original_muted
        if old_frame is not None:
            frame.location = old_frame.location
        if original is not None:
            reference = tree.nodes.new("NodeReroute")
            reference.label = "保留原材质的 Surface 输入"
            reference[_SURFACE_KEY] = True
            reference.location = (-540, 650)
            reference.hide = True
            tree.links.new(original, reference.inputs[0])
        for node in tree.nodes:
            if node == frame or node.as_pointer() in before or node.type == "OUTPUT_MATERIAL":
                continue
            node[_FRAME_KEY] = True
            if node.parent is None:
                node.parent = frame

        alpha = sources["alpha"]
        if old_blend == "OPAQUE" and (isinstance(alpha, bpy.types.NodeSocket) or alpha < 1.0):
            material.blend_method = "HASHED"
            changed_blend = True
            if original_blend is None:
                original_blend = old_blend
        if original_blend is not None:
            frame[_BLEND_MODE_KEY] = original_blend
        tree.links.new(result, surface)
    except Exception:
        _remove_nodes(tree, [n for n in tree.nodes if n.as_pointer() not in before])
        if previous is not None and not surface.is_linked:
            tree.links.new(previous, surface).is_muted = previous_muted
        if created_direction:
            bpy.data.objects.remove(direction, do_unlink=True)
        if changed_blend:
            material.blend_method = old_blend
        if enabled_nodes:
            material.use_nodes = False
        raise

    if old_frame is not None:
        _remove_nodes(tree, [old_frame, *old_nodes])
    frame.name = FRAME_NAME
    if color_fallback:
        return f"已改造「{material.name}」，复杂原材质使用视口底色。可改用自定义底色。"
    return f"已改造「{material.name}」"


def revert_material(material):
    _ensure_editable(material)
    tree = material.node_tree
    frames = _generated_frames(tree)
    if not frames:
        raise ValueError("当前材质没有可回撤的卡通着色。")

    backups = {f: _original_source(_old_nodes(tree, f)) for f in frames}
    remove = []
    missing_legacy_source = False
    for output in tree.nodes:
        if output.type != "OUTPUT_MATERIAL":
            continue
        surface = output.inputs["Surface"]
        current, _ = _surface_link(surface)
        frame = _frame_for(current)
        if frame not in backups:
            continue
        original = backups[frame]
        if original is not None and _frame_for(original) is None:
            tree.links.new(original, surface).is_muted = bool(frame.get(_MUTED_LINK_KEY, False))
        elif output.get(_OUTPUT_KEY) and not any(s.is_linked for s in output.inputs if s != surface):
            remove.append(output)
        elif _DISABLED_NODES_KEY not in frame:
            missing_legacy_source = True

    original_blend = next((f[_BLEND_MODE_KEY] for f in frames if _BLEND_MODE_KEY in f), None)
    if original_blend is not None and _legacy_blend_mode(material) == "HASHED":
        material.blend_method = original_blend
    was_non_node_material = any(f.get(_DISABLED_NODES_KEY, False) for f in frames)
    if was_non_node_material and _CAN_DISABLE_NODES:
        material.use_nodes = False
    for frame in frames:
        remove.extend([frame, *_old_nodes(tree, frame)])
    _remove_nodes(tree, remove)
    if missing_legacy_source:
        return f"已回撤「{material.name}」的卡通节点。旧版未记录原表面连线。"
    if was_non_node_material and not _CAN_DISABLE_NODES:
        return f"已回撤「{material.name}」的卡通着色。当前 Blender 使用节点材质。"
    return f"已回撤「{material.name}」的卡通着色"
