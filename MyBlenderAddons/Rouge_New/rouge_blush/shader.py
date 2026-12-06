from collections import deque
from pathlib import Path

import bpy


ATTRIBUTE = "Rouge 脸红投影"
KEY_NAME = "脸红"
TAG = "rouge_blush"
SHADE_ATTRIBUTE = "Rouge 脸黑投影"
SHADE_NAME = "脸黑"
SHADE_TAG = "rouge_face_shade"
MASK_PATH = Path(__file__).with_name("mask.png")
COLOR_NAMES = {"basecolor", "basecolour", "diffusecolor", "albedo", "底色", "基色", "基础色", "肤色"}
DIRECT_SHADERS = {"BSDF_DIFFUSE", "BSDF_TOON", "BSDF_TRANSLUCENT", "EMISSION"}
OUTPUT_TARGETS = {"BLENDER_EEVEE": "EEVEE", "BLENDER_EEVEE_NEXT": "EEVEE", "CYCLES": "CYCLES"}


def _name_key(name):
    return "".join(char for char in name.casefold() if char.isalnum())


def _input_with_identifier(node, identifier):
    return next((socket for socket in node.inputs if socket.identifier == identifier), None)


def _is_effect_node(node):
    return (
        node.type == "GROUP" and (node.get(TAG) == 1 or node.get(SHADE_TAG) == 1)
        and "底色" in node.inputs and "强度" in node.inputs
    )


def _material_shader_tree(material):
    if material is None or (bpy.app.version < (5, 0, 0) and not material.use_nodes):
        return None
    return material.node_tree


def find_color_input(material, engine):
    """Return the group path, node name, and socket index of the active surface's base color."""
    tree = _material_shader_tree(material)
    if tree is None:
        return None

    target = OUTPUT_TARGETS.get(engine, "ALL")
    output = tree.get_output_node(target) or tree.get_output_node("ALL")
    if not output or not output.inputs["Surface"].is_linked:
        return None

    pending = deque([((), output.inputs["Surface"].links[0].from_socket)])
    visited = set()
    candidates = []

    def enqueue(stack, inputs):
        for input_socket in inputs:
            if input_socket.enabled:
                pending.extend((stack, link.from_socket) for link in input_socket.links if link.is_valid)

    while pending:
        stack, socket = pending.popleft()
        node = socket.node
        path = tuple(entry.name for entry in stack)
        marker = path, socket.as_pointer()
        if marker in visited:
            continue
        visited.add(marker)
        if _is_effect_node(node):
            continue

        for index, input_socket in enumerate(node.inputs):
            if not input_socket.enabled or input_socket.type != "RGBA":
                continue
            name = _name_key(input_socket.name)
            if node.type in {"BSDF_PRINCIPLED", "GROUP"} and name in COLOR_NAMES:
                priority = 0 if node.type == "BSDF_PRINCIPLED" else 1
            elif node.type in DIRECT_SHADERS and name == "color":
                priority = 2
            else:
                continue
            candidates.append((priority, len(path), len(visited), path, node.name, index))

        if node.type == "GROUP" and node.node_tree:
            inner_output = next(
                (entry for entry in node.node_tree.nodes if entry.type == "GROUP_OUTPUT" and entry.is_active_output),
                None,
            )
            inner_input = _input_with_identifier(inner_output, socket.identifier) if inner_output else None
            if inner_input is not None:
                enqueue((*stack, node), [inner_input])
        elif node.type == "GROUP_INPUT" and stack:
            outer_input = _input_with_identifier(stack[-1], socket.identifier)
            if outer_input is not None:
                enqueue(stack[:-1], [outer_input])
        else:
            enqueue(stack, node.inputs)

    if not candidates:
        return None
    return min(candidates)[3:]


def _blush_image():
    mask = next((image for image in bpy.data.images if image.get(TAG) == 1 and image.packed_file), None)
    if mask is None:
        mask = bpy.data.images.load(str(MASK_PATH), check_existing=False)
        mask.name = "Rouge 脸红遮罩"
        mask.colorspace_settings.is_data = True
        mask.pack()
        mask.filepath = ""
        mask[TAG] = 1
    return mask


def _shade_mask(group, vector):
    nodes = group.nodes
    axes = nodes.new("ShaderNodeSeparateXYZ")
    axes.location = (-820, 160)
    ramp = nodes.new("ShaderNodeMapRange")
    ramp.label = "鼻梁至额头渐变"
    ramp.interpolation_type = "SMOOTHSTEP"
    ramp.clamp = True
    ramp.inputs["From Min"].default_value = 0.0
    ramp.inputs["From Max"].default_value = 0.30
    ramp.location = (-600, 180)

    valid = nodes.new("ShaderNodeMath")
    valid.operation = "GREATER_THAN"
    valid.label = "有效脸部投影"
    valid.inputs[1].default_value = -0.5
    valid.location = (-600, -110)
    mask = nodes.new("ShaderNodeMath")
    mask.operation = "MULTIPLY"
    mask.location = (-360, 100)

    links = group.links
    links.new(vector, axes.inputs["Vector"])
    links.new(axes.outputs["Y"], ramp.inputs["Value"])
    links.new(axes.outputs["Z"], valid.inputs[0])
    links.new(ramp.outputs["Result"], mask.inputs[0])
    links.new(valid.outputs[0], mask.inputs[1])
    return mask.outputs[0]


def effect_group(shade=False):
    tag = SHADE_TAG if shade else TAG
    for group in bpy.data.node_groups:
        if group.get(tag) == 1 and group.bl_idname == "ShaderNodeTree":
            return group

    mask = None if shade else _blush_image()
    name = "Rouge · 鼻梁至额头阴影" if shade else "Rouge · 双颊与鼻梁"
    group = bpy.data.node_groups.new(name, "ShaderNodeTree")
    group.interface.new_socket(name="底色", in_out="INPUT", socket_type="NodeSocketColor")
    strength = group.interface.new_socket(name="强度", in_out="INPUT", socket_type="NodeSocketFloat")
    strength.min_value = 0.0
    strength.max_value = 1.0
    group.interface.new_socket(name="颜色", in_out="OUTPUT", socket_type="NodeSocketColor")
    nodes = group.nodes
    inputs = nodes.new("NodeGroupInput")
    inputs.location = (-460, -250)
    output = nodes.new("NodeGroupOutput")
    output.location = (510, 0)

    attribute = nodes.new("ShaderNodeAttribute")
    attribute.attribute_type = "GEOMETRY"
    attribute.attribute_name = SHADE_ATTRIBUTE if shade else ATTRIBUTE
    attribute.label = "脸部投影坐标"
    links = group.links
    if shade:
        attribute.location = (-1050, 160)
        mask_socket = _shade_mask(group, attribute.outputs["Vector"])
    else:
        attribute.location = (-690, 110)
        tex = nodes.new("ShaderNodeTexImage")
        tex.image = mask
        tex.interpolation = "Linear"
        tex.extension = "CLIP"
        tex.location = (-460, 110)
        links.new(attribute.outputs["Vector"], tex.inputs["Vector"])
        mask_socket = tex.outputs["Color"]

    fac = nodes.new("ShaderNodeMath")
    fac.operation = "MULTIPLY"
    fac.use_clamp = True
    fac.label = "遮罩 × 强度"
    fac.location = (-100, 50)
    blend = nodes.new("ShaderNodeMixRGB")
    blend.blend_type = "MULTIPLY"
    blend.inputs[2].default_value = (0.12, 0.15, 0.21, 1.0) if shade else (1.0, 0.47, 0.50, 1.0)
    blend.label = "冷灰阴影" if shade else "暖珊瑚色"
    blend.location = (190, 0)

    links.new(mask_socket, fac.inputs[0])
    links.new(inputs.outputs["强度"], fac.inputs[1])
    links.new(fac.outputs[0], blend.inputs[0])
    links.new(inputs.outputs["底色"], blend.inputs[1])
    links.new(blend.outputs[0], output.inputs["颜色"])
    group[tag] = 1
    return group


def _destination(tree, address):
    path, node_name, index = address
    for name in path:
        tree = tree.nodes[name].node_tree
    return tree, tree.nodes[node_name].inputs[index]


def _connected_effect(destination, tag):
    while destination.is_linked:
        link = destination.links[0]
        node = link.from_node
        if not link.is_valid or not _is_effect_node(node):
            break
        if node.get(tag) == 1:
            return node
        destination = node.inputs["底色"]
    return None


def _driver_targets(tree, node):
    if not tree.animation_data:
        return set()
    path = node.inputs["强度"].path_from_id("default_value")
    curve = tree.animation_data.drivers.find(path)
    if curve is None:
        return set()
    return {(target.id, target.data_path)
            for variable in curve.driver.variables for target in variable.targets}


def _control_targets(key):
    return {(key.id_data, key.path_from_id(prop)) for prop in ("value", "mute")}


def material_uses_control(material, address, key, shade=False):
    tree, destination = _destination(material.node_tree, address)
    node = _connected_effect(destination, SHADE_TAG if shade else TAG)
    return node is not None and _control_targets(key) <= _driver_targets(tree, node)


def removable_effects(material, key, shade=False):
    """Find material group instances whose strength driver belongs to this key."""
    tree = _material_shader_tree(material)
    if tree is None:
        return ()
    tag = SHADE_TAG if shade else TAG
    targets = _control_targets(key)
    pending = [((), tree)]
    found = []
    while pending:
        path, tree = pending.pop()
        for node in tree.nodes:
            if node.type != "GROUP" or node.node_tree is None:
                continue
            if _is_effect_node(node) and node.get(tag) == 1 and _driver_targets(tree, node) == targets:
                found.append((path, node.name))
            pending.append(((*path, node.name), node.node_tree))
    return tuple(found)


def _bypass_effect(tree, node):
    base = node.inputs["底色"]
    incoming = base.links[0] if base.is_linked else None
    color = tuple(base.default_value)
    outputs = [(link.to_socket, link.is_muted)
               for socket in node.outputs for link in socket.links]
    constant = None
    for destination, muted in outputs:
        if incoming is not None:
            replacement = tree.links.new(incoming.from_socket, destination)
            replacement.is_muted = muted or incoming.is_muted
            if not muted and incoming.is_muted and destination.type == "RGBA" and hasattr(destination, "default_value"):
                destination.default_value = color
        elif not muted:
            if destination.type == "RGBA" and destination.node.type != "REROUTE" and hasattr(destination, "default_value"):
                destination.default_value = color
            else:
                # Keep Blender's color conversion when the destination cannot store this color itself.
                if constant is None:
                    constant = tree.nodes.new("ShaderNodeRGB")
                    constant.label = "底色"
                    constant.location = node.location
                    constant.parent = node.parent
                    constant.outputs["Color"].default_value = color
                tree.links.new(constant.outputs["Color"], destination)
    node.inputs["强度"].driver_remove("default_value")
    tree.nodes.remove(node)


def copy_material_without_effect(material, locations, created_materials, created_groups):
    copy = material.copy()
    created_materials.append(copy)
    trees = {(): copy.node_tree}
    for path, node_name in sorted(locations, key=lambda entry: -len(entry[0])):
        for depth, group_name in enumerate(path, start=1):
            subpath = path[:depth]
            if subpath in trees:
                continue
            instance = trees[subpath[:-1]].nodes[group_name]
            subtree = instance.node_tree.copy()
            created_groups.append(subtree)
            instance.node_tree = subtree
            trees[subpath] = subtree
        tree = trees[path]
        _bypass_effect(tree, tree.nodes[node_name])
    return copy


def copy_material_with_blush(material, address, key, group, created_materials, created_groups, shade=False):
    path, node_name, index = address
    name = SHADE_NAME if shade else KEY_NAME
    tag = SHADE_TAG if shade else TAG
    copy = material.copy()
    copy.name = f"{material.name} · {name}"
    created_materials.append(copy)
    tree = copy.node_tree
    for group_node_name in path:
        instance = tree.nodes[group_node_name]
        subtree = instance.node_tree.copy()
        subtree.name = f"{instance.node_tree.name} · {name}"
        created_groups.append(subtree)
        instance.node_tree = subtree
        tree = subtree

    destination = tree.nodes[node_name].inputs[index]
    effect = _connected_effect(destination, tag)
    if effect is None:
        source = destination.links[0].from_socket if destination.is_linked else None
        for node in tuple(tree.nodes):
            if (_is_effect_node(node) and node.get(tag) == 1
                and not any(socket.is_linked for socket in node.outputs)
                and _driver_targets(tree, node) == _control_targets(key)):
                base = node.inputs["底色"]
                if source is None and base.is_linked:
                    source = base.links[0].from_socket
                node.inputs["强度"].driver_remove("default_value")
                tree.nodes.remove(node)
        effect = tree.nodes.new("ShaderNodeGroup")
        effect.node_tree = group
        effect.name = f"Rouge {name}"
        effect.label = "脸黑 · 强度与渐变" if shade else "脸红 · 强度与遮罩"
        effect[tag] = 1
        effect.width = 200
        location = destination.node.location
        vertical_offset = 360 if source is not None and _is_effect_node(source.node) else 160
        effect.location = (location.x - 230, location.y - vertical_offset)
        if source is None:
            effect.inputs["底色"].default_value = destination.default_value
        else:
            tree.links.new(source, effect.inputs["底色"])
        tree.links.new(effect.outputs["颜色"], destination)

    fcurve = effect.inputs["强度"].driver_add("default_value")
    driver = fcurve.driver
    driver.type = "SCRIPTED"
    for variable in list(driver.variables):
        driver.variables.remove(variable)
    strength = "shade" if shade else "blush"
    for variable_name, property_name in ((strength, "value"), ("muted", "mute")):
        variable = driver.variables.new()
        variable.name = variable_name
        variable.type = "SINGLE_PROP"
        target = variable.targets[0]
        target.id_type = "KEY"
        target.id = key.id_data
        target.data_path = key.path_from_id(property_name)
    driver.expression = f"0 if muted else {strength}"
    return copy
