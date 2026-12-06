"""Build the node chain for a stylized, directional surface shader."""

from mathutils import Vector


FRAME_NAME = "TOON_改造"
OUTPUT_NAME = "TOON_Output"
ALPHA_NAME = "TOON_Alpha"


class _Graph:
    def __init__(self, tree, part):
        self.tree = tree
        self.rows = {}
        previous = tree.nodes.get(FRAME_NAME)
        right_edge = max(
            (node.location.x + node.width for node in tree.nodes if not node.parent and node != previous),
            default=0.0,
        )
        self.frame = tree.nodes.new("NodeFrame")
        self.frame.name = FRAME_NAME
        self.frame.label = f"卡通着色 · {part}"
        self.frame.location = previous.location.copy() if previous else (right_edge + 280.0, 0.0)
        self.frame.use_custom_color = True
        self.frame.color = (0.16, 0.24, 0.34)
        self.frame.select = False

    def node(self, node_type, label, column, name=None):
        node = self.tree.nodes.new(node_type)
        node.parent = self.frame
        row = self.rows.get(column, 0)
        node.location = (column * 220.0, -row * 240.0)
        self.rows[column] = row + 1
        node.label = label
        node.select = False
        if name:
            node.name = name
        return node

    def feed(self, socket, value):
        if getattr(value, "is_output", False):
            self.tree.links.new(value, socket)
        elif value is not None:
            if socket.type == "RGBA" and len(value) == 3:
                value = (*value, 1.0)
            socket.default_value = value

    def math(self, operation, label, column, *values, clamp=False):
        node = self.node("ShaderNodeMath", label, column)
        node.operation = operation
        node.use_clamp = clamp
        for socket, value in zip(node.inputs, values):
            self.feed(socket, value)
        return node.outputs[0]

    def vector(self, operation, label, column, *values):
        node = self.node("ShaderNodeVectorMath", label, column)
        node.operation = operation
        for socket, value in zip(node.inputs, values):
            self.feed(socket, value)
        return node.outputs["Value" if operation == "DOT_PRODUCT" else "Vector"]

    def vector_mix(self, label, column, factor, first, second):
        node = self.node("ShaderNodeMix", label, column)
        node.data_type = "VECTOR"
        node.clamp_factor = False
        sockets = {socket.identifier: socket for socket in node.inputs}
        self.feed(sockets["Factor_Float"], factor)
        self.feed(sockets["A_Vector"], first)
        self.feed(sockets["B_Vector"], second)
        return next(socket for socket in node.outputs if socket.identifier == "Result_Vector")

    def color_mix(self, operation, label, column, factor, first, second):
        node = self.node("ShaderNodeMix", label, column)
        node.data_type = "RGBA"
        node.blend_type = operation
        node.clamp_factor = False
        sockets = {socket.identifier: socket for socket in node.inputs}
        self.feed(sockets["Factor_Float"], factor)
        self.feed(sockets["A_Color"], first)
        self.feed(sockets["B_Color"], second)
        return next(socket for socket in node.outputs if socket.identifier == "Result_Color")

    def texture(self, image, label, column, uv, interpolation="Linear", extension="EXTEND"):
        node = self.node("ShaderNodeTexImage", label, column)
        node.image = image
        node.interpolation = interpolation
        node.extension = extension
        self.feed(node.inputs["Vector"], uv)
        return node


def _rotation(graph, obj, label, column, bone_name=""):
    if obj is None:
        return (0.0, 0.0, 0.0)

    node = graph.node("ShaderNodeCombineXYZ", label, column)
    for index, axis in enumerate("XYZ"):
        fcurve = node.inputs[index].driver_add("default_value")
        driver = fcurve.driver
        driver.type = "SCRIPTED"
        variable = driver.variables.new()
        variable.name = "angle"
        variable.type = "TRANSFORMS"
        target = variable.targets[0]
        target.id = obj
        target.bone_target = bone_name
        target.transform_type = f"ROT_{axis}"
        target.transform_space = "WORLD_SPACE"
        target.rotation_mode = "XYZ"
        driver.expression = "angle"

    return node.outputs["Vector"]


def _rotate(graph, vector, rotation, label, column):
    node = graph.node("ShaderNodeVectorRotate", label, column)
    node.rotation_type = "EULER_XYZ"
    graph.feed(node.inputs["Vector"], vector)
    graph.feed(node.inputs["Rotation"], rotation)
    return node.outputs["Vector"]


def _normal(graph, normal, source, strength):
    if source is None or strength == 0.0:
        return normal
    mixed = graph.vector_mix("混合模型和贴图法线", 1, strength, normal, source)
    return graph.vector("NORMALIZE", "归一化法线", 2, mixed)


def _uv(graph, source):
    if source is not None:
        return source
    return graph.node("ShaderNodeTexCoord", "活动 UV", 0).outputs["UV"]


def _band(graph, label, column, value, threshold, softness):
    if softness <= 0.0:
        return graph.math("GREATER_THAN", label, column, value, threshold)
    node = graph.node("ShaderNodeMapRange", label, column)
    node.clamp = True
    node.interpolation_type = "SMOOTHERSTEP"
    graph.feed(node.inputs["Value"], value)
    node.inputs["From Min"].default_value = threshold - softness
    node.inputs["From Max"].default_value = threshold + softness
    node.inputs["To Min"].default_value = 0.0
    node.inputs["To Max"].default_value = 1.0
    return node.outputs["Result"]


def _face_axes(graph, face_object, face_bone):
    forward = (0.0, -1.0, 0.0)
    right = (-1.0, 0.0, 0.0)
    if face_object is None:
        axes = []
        for axis, label in ((forward, "模型前方 −Y"), (right, "模型侧方 −X")):
            node = graph.node("ShaderNodeVectorTransform", label, 1)
            node.vector_type = "VECTOR"
            node.convert_from = "OBJECT"
            node.convert_to = "WORLD"
            graph.feed(node.inputs["Vector"], axis)
            axes.append(graph.vector("NORMALIZE", "归一化面部轴", 2, node.outputs["Vector"]))
        return axes

    if face_bone:
        pose = getattr(face_object, "pose", None)
        bone = pose.bones.get(face_bone) if pose is not None else None
        if bone is None:
            raise ValueError(f"找不到面部参考骨骼 {face_bone}")
        # Calibrate the face axes to the current pose so the bone's own
        # longitudinal axis does not dictate the model's forward direction.
        object_basis = face_object.matrix_world.to_quaternion()
        bone_basis = (face_object.matrix_world @ bone.matrix).to_quaternion()
        local_basis = bone_basis.inverted() @ object_basis
        forward = local_basis @ Vector(forward)
        right = local_basis @ Vector(right)

    rotation = _rotation(graph, face_object, "面部参考旋转", 0, face_bone)
    return (
        _rotate(graph, forward, rotation, "旋转面部前轴", 2),
        _rotate(graph, right, rotation, "旋转面部侧轴", 2),
    )


def _face_light(graph, settings, light, uv, face_object, face_bone):
    forward, right = _face_axes(graph, face_object, face_bone)
    front_amount = graph.vector("DOT_PRODUCT", "灯光与面部前轴点积", 3, light, forward)
    side_amount = graph.vector("DOT_PRODUCT", "灯光与面部侧轴点积", 3, light, right)
    combine = graph.node("ShaderNodeCombineXYZ", "灯光投影到面部平面", 4)
    graph.feed(combine.inputs["X"], side_amount)
    graph.feed(combine.inputs["Y"], front_amount)
    plane = graph.vector("NORMALIZE", "归一化脸部平面投影", 5, combine.outputs["Vector"])
    separate = graph.node("ShaderNodeSeparateXYZ", "分离前向角度与左右方向", 6)
    graph.feed(separate.inputs["Vector"], plane)
    mirror = graph.math("GREATER_THAN", "选择 SDF 左右半侧", 7, separate.outputs["X"], 0.0)
    mirrored_uv = graph.vector("MULTIPLY_ADD", "镜像 U 到 1 − U", 7, uv, (-1.0, 1.0, 1.0), (1.0, 0.0, 0.0))
    sample_uv = graph.vector_mix("切换原始和镜像 UV", 8, mirror, uv, mirrored_uv)
    sdf = graph.texture(settings.face_sdf, "面部 SDF", 9, sample_uv)
    cutoff = graph.math(
        "MULTIPLY_ADD", "灯光角度与 SDF 阈值", 7,
        separate.outputs["Y"], -0.5, settings.face_sdf_threshold,
    )
    delta = graph.math("SUBTRACT", "SDF 减去角度阈值", 10, sdf.outputs["Color"], cutoff)
    softness = settings.shadow_softness
    return _band(graph, "SDF 面部明暗分界", 11, delta, 0.0, softness)


def _surface_light(graph, settings, normal, light, lightmap_rgb):
    dot = graph.vector("DOT_PRODUCT", "法线与灯光方向点积", 3, normal, light)
    diffuse = graph.math(
        "MULTIPLY_ADD", "定向半兰伯特", 4, dot, settings.light_slope, 0.5, clamp=True
    )
    if lightmap_rgb is not None:
        mask = graph.math("MULTIPLY", "Lightmap G 控制明度", 3, lightmap_rgb["Green"], 5.0, clamp=True)
        diffuse = graph.math("MULTIPLY", "结合绘制的明度遮罩", 5, diffuse, mask)
    lit = _band(
        graph, "明暗分界", 6, diffuse, settings.shadow_threshold, settings.shadow_softness
    )
    return diffuse, lit


def _shadow_color(graph, settings, level, lightmap):
    if settings.shadow_ramp is None:
        return settings.shadow_color

    # The ramps in the reference shaders sample the right half of the texture.
    ramp_u = graph.math("MULTIPLY_ADD", "色带横向明度", 12, level, 0.5, 0.5)
    ramp_y = settings.ramp_row
    if lightmap is not None:
        rows = settings.ramp_rows
        ramp_y = rows[4]
        for index, threshold in ((3, 0.2), (2, 0.4), (1, 0.6), (0, 0.8)):
            use_row = graph.math(
                "GREATER_THAN", f"Lightmap A > {threshold:g}", 10, lightmap.outputs["Alpha"], threshold
            )
            mix = graph.node("ShaderNodeMix", f"选择第 {index + 1} 行", 11 + 3 - index)
            mix.data_type = "FLOAT"
            sockets = {socket.identifier: socket for socket in mix.inputs}
            graph.feed(sockets["Factor_Float"], use_row)
            graph.feed(sockets["A_Float"], ramp_y)
            graph.feed(sockets["B_Float"], rows[index])
            ramp_y = next(socket for socket in mix.outputs if socket.identifier == "Result_Float")

    coords = graph.node("ShaderNodeCombineXYZ", "阴影色带查表坐标", 14)
    graph.feed(coords.inputs["X"], ramp_u)
    graph.feed(coords.inputs["Y"], ramp_y)
    return graph.texture(
        settings.shadow_ramp, "阴影色带", 15, coords.outputs["Vector"], interpolation="Closest"
    ).outputs["Color"]


def _highlight(graph, settings, base, normal, light, incoming, lightmap_rgb, shaded):
    half_sum = graph.vector("ADD", "灯光方向与观察方向相加", 3, light, incoming)
    half = graph.vector("NORMALIZE", "Blinn–Phong 半角向量", 4, half_sum)
    value = graph.vector("DOT_PRODUCT", "法线与半角向量点积", 5, normal, half)
    positive = graph.math("MAXIMUM", "截去背面高光", 6, value, 0.0)
    specular = graph.math("POWER", "Blinn–Phong 高光", 7, positive, settings.highlight_sharpness)
    metal_color = None
    if settings.part == "METAL" or lightmap_rgb is not None:
        metal_color = graph.color_mix(
            "MIX", "金属高光带入底色色相", 8, 0.65, (1.0, 1.0, 1.0, 1.0), base
        )

    if lightmap_rgb is None:
        strength = graph.math("MULTIPLY", "高光强度", 10, specular, settings.highlight_strength)
        tint = metal_color if metal_color is not None else (1.0, 1.0, 1.0, 1.0)
        return graph.color_mix("ADD", "加入高光", 18, strength, shaded, tint)

    red = lightmap_rgb["Red"]
    blue = lightmap_rgb["Blue"]
    cutoff = graph.math("SUBTRACT", "Lightmap B 控制高光阈值", 8, 1.0, blue)
    crisp = graph.math("GREATER_THAN", "分段高光", 9, specular, cutoff)
    nonmetal = graph.math("MULTIPLY", "Lightmap R 控制高光覆盖", 10, crisp, red)
    metal = graph.math("MULTIPLY", "Lightmap B 控制有色高光", 9, specular, blue)
    is_metal = 1.0 if settings.part == "METAL" else graph.math(
        "GREATER_THAN", "Lightmap R 标记金属区域", 10, red, 0.9
    )
    diffuse_amount = graph.math("SUBTRACT", "非金属区域", 11, 1.0, is_metal)
    nonmetal = graph.math("MULTIPLY", "排除金属区域", 12, nonmetal, diffuse_amount)
    metal = graph.math("MULTIPLY", "限制有色高光区域", 12, metal, is_metal)
    nonmetal = graph.math("MULTIPLY", "非金属高光强度", 13, nonmetal, settings.highlight_strength)
    metal = graph.math("MULTIPLY", "金属高光强度", 13, metal, settings.highlight_strength)
    with_nonmetal = graph.color_mix(
        "ADD", "加入非金属高光", 18, nonmetal, shaded, (1.0, 1.0, 1.0, 1.0)
    )
    return graph.color_mix("ADD", "加入有色金属高光", 19, metal, with_nonmetal, metal_color)


def build_shader(tree, settings, sources, direction_object, face_object=None, face_bone=""):
    """Add a Toon frame and return its final shader socket without switching Surface."""
    graph = _Graph(tree, settings.part)
    base = sources.get("color")
    if base is None:
        base = (0.8, 0.8, 0.8, 1.0)

    lamp_rotation = _rotation(graph, direction_object, "主光世界旋转", 0)
    light = _rotate(graph, (0.0, 0.0, 1.0), lamp_rotation, "从主光旋转得到光向量", 1)
    has_sdf = settings.part == "FACE" and settings.face_sdf is not None
    has_highlight = settings.highlight_strength > 0.0
    normal = None
    if not has_sdf or has_highlight:
        geometry = graph.node("ShaderNodeNewGeometry", "模型表面法线和观察方向", 0)
        normal = _normal(graph, geometry.outputs["Normal"], sources.get("normal"), settings.normal_strength)

    lightmap = None
    lightmap_rgb = None
    use_lightmap = settings.lightmap is not None and (not has_sdf or has_highlight or settings.shadow_ramp is not None)
    if use_lightmap or has_sdf:
        uv = _uv(graph, sources.get("uv"))
    if use_lightmap:
        lightmap = graph.texture(settings.lightmap, "Lightmap", 1, uv)
        if not has_sdf or has_highlight:
            separate = graph.node("ShaderNodeSeparateColor", "分离 Lightmap RGB 遮罩", 2)
            graph.feed(separate.inputs["Color"], lightmap.outputs["Color"])
            lightmap_rgb = separate.outputs

    if has_sdf:
        lit = _face_light(graph, settings, light, uv, face_object, face_bone)
        level = lit
    else:
        level, lit = _surface_light(graph, settings, normal, light, lightmap_rgb)

    shadow = _shadow_color(graph, settings, level, lightmap)
    multiplier = graph.color_mix("MIX", "阴影色与亮部白色", 16, lit, shadow, (1.0, 1.0, 1.0, 1.0))
    shaded = graph.color_mix("MULTIPLY", "底色乘以光影色", 17, 1.0, base, multiplier)
    if has_highlight:
        shaded = _highlight(graph, settings, base, normal, light, geometry.outputs["Incoming"], lightmap_rgb, shaded)

    flat = graph.node("ShaderNodeEmission", "卡通成色与亮度", 20, OUTPUT_NAME)
    graph.feed(flat.inputs["Color"], shaded)
    flat.inputs["Strength"].default_value = 1.0 + settings.emission_strength
    alpha = sources.get("alpha")
    if alpha is None or (isinstance(alpha, (int, float)) and alpha >= 1.0):
        return flat.outputs["Emission"]

    transparent = graph.node("ShaderNodeBsdfTransparent", "保留原材质透明", 20)
    mix = graph.node("ShaderNodeMixShader", "用原 Alpha 裁切表面", 21, ALPHA_NAME)
    graph.feed(mix.inputs[0], alpha)
    graph.feed(mix.inputs[1], transparent.outputs[0])
    graph.feed(mix.inputs[2], flat.outputs[0])
    return mix.outputs[0]
