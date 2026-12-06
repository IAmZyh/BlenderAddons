"""Read the base color inputs of an evaluated material for a viewport ghost."""

from dataclasses import dataclass, replace

from mathutils import Euler, Matrix, Vector


_WHITE = (1.0, 1.0, 1.0, 1.0)


@dataclass(frozen=True)
class Style:
    color: tuple
    fallback_color: tuple
    image: object = None
    uv_name: str = ""
    attribute_name: str = None
    use_image_alpha: bool = False
    use_attribute_alpha: bool = False
    extension: str = 'REPEAT'
    interpolation: str = 'Linear'
    uv_transform: tuple = None


def _peer(sockets, socket):
    return next((item for item in sockets if item.identifier == socket.identifier), None)


def _toon_diffuse(tree, output_input):
    # Toon materials often compute lighting in one group. Find a tagged diffuse
    # image feeding this output, ignoring disconnected images and shadow maps.
    tagged = [n for n in tree.nodes if n.type == 'TEX_IMAGE' and n.image
              and (n.label or n.name).lower() in {'diffuse', 'albedo', 'base color'}]
    if not tagged or not any(n.type == 'TEX_IMAGE' and
                             (n.label or n.name).lower() in {'lightmap', 'shadow_ramp'}
                             for n in tree.nodes):
        return None
    pending = [link.from_node for link in output_input.links]
    visited = set()
    while pending:
        node = pending.pop()
        if node in visited:
            continue
        visited.add(node)
        if node in tagged:
            return node.outputs.get('Color')
        pending.extend(link.from_node for item in node.inputs for link in item.links)
    return None


def _origin(socket, groups=(), toon=False):
    """Follow links, reroutes and matching group sockets in either direction."""
    seen = set()
    while socket is not None:
        key = (socket, groups)
        if key in seen:
            return None, groups
        seen.add(key)
        if not socket.is_output:
            if not socket.is_linked:
                return socket, groups
            socket = socket.links[0].from_socket
            continue
        node = socket.node
        if node.mute and node.internal_links:
            socket = next((link.from_socket for link in node.internal_links
                           if link.to_socket == socket), None)
        elif node.type == 'REROUTE':
            socket = node.inputs[0]
        elif node.type == 'GROUP_INPUT' and groups:
            socket = _peer(groups[-1].inputs, socket)
            groups = groups[:-1]
        elif node.type == 'GROUP' and node.node_tree:
            output = next((n for n in node.node_tree.nodes
                           if n.type == 'GROUP_OUTPUT' and n.is_active_output), None)
            inner = _peer(output.inputs, socket) if output else None
            groups = groups + (node,)
            if toon and inner and socket.type in {'RGBA', 'SHADER'}:
                diffuse = _toon_diffuse(node.node_tree, inner)
                if diffuse:
                    return diffuse, groups
            socket = inner
        else:
            return socket, groups
    return None, groups


def _uv(socket, groups):
    source, groups = _origin(socket, groups)
    if source is None:
        return None
    if not source.is_output:
        return "", Matrix.Identity(4)
    node = source.node
    if node.type == 'UVMAP':
        return node.uv_map, Matrix.Identity(4)
    if node.type == 'TEX_COORD' and source.name == 'UV':
        return "", Matrix.Identity(4)
    if node.type != 'MAPPING' or node.vector_type == 'NORMAL':
        return None
    parameters = [_origin(node.inputs[key], groups)[0]
                  for key in ('Location', 'Rotation', 'Scale')]
    if any(item is None or item.is_output for item in parameters):
        return None
    parent = _uv(node.inputs['Vector'], groups)
    if parent is None:
        return None
    offset, rotation, scale = (item.default_value for item in parameters)
    matrix = Euler(rotation).to_matrix().to_4x4() @ Matrix.Diagonal(Vector((*scale, 1)))
    if node.vector_type != 'VECTOR':
        matrix = Matrix.Translation(offset) @ matrix
    if node.vector_type == 'TEXTURE':
        matrix = matrix.inverted_safe()
    name, previous = parent
    return name, matrix @ previous


def _tint(style, rgba):
    return replace(style, color=tuple(a * b for a, b in zip(style.color, rgba)))


def _number(socket):
    if socket and (not socket.is_output or socket.node.type == 'VALUE'):
        value = getattr(socket, 'default_value', None)
        if isinstance(value, (int, float)):
            return value
    return None


def _mix_color(node, groups, obj, base, depth):
    if node.type == 'MIX_RGB':
        factor, first, second = node.inputs
    else:
        colors = [item for item in node.inputs if item.enabled and item.type == 'RGBA']
        if len(colors) != 2:
            return None
        first, second = colors
        factor = next(item for item in node.inputs if item.enabled and item.name == 'Factor')
    value, _ = _origin(factor, groups)
    blend = _number(value)
    if blend == 1.0 and node.blend_type == 'MIX':
        return _color(second, groups, obj, base, depth)
    a = _color(first, groups, obj, base, depth)
    if a and blend == 0.0:
        return a
    b = _color(second, groups, obj, base, depth)
    if a and b and blend is not None and node.blend_type == 'MULTIPLY':
        if b.image is None and b.attribute_name is None:
            return _tint(a, tuple(1 - blend + blend * x for x in b.color))
        if a.image is None and a.attribute_name is None and blend == 1.0:
            return _tint(b, a.color)
        if blend == 1.0:
            for texture, paint in ((a, b), (b, a)):
                if (texture.image is not None and texture.attribute_name is None
                        and paint.image is None and paint.attribute_name is not None):
                    return replace(_tint(texture, paint.color), attribute_name=paint.attribute_name,
                                   use_attribute_alpha=paint.use_attribute_alpha)
    if a and b and blend is not None and node.blend_type == 'MIX':
        if all(s.image is None and s.attribute_name is None for s in (a, b)):
            return replace(a, color=tuple((1 - blend) * x + blend * y
                                           for x, y in zip(a.color, b.color)))
    # For a lighting mix, retain the underlying surface color.
    return a or b


def _apply_alpha(style, factor, groups, invert=False):
    if style is None:
        return None
    source, _ = _origin(factor, groups)
    if source is None:
        return style
    alpha = _number(source)
    if alpha is not None:
        return _tint(style, (1, 1, 1, 1 - alpha if invert else alpha))
    node = source.node
    if not invert and source.name == 'Alpha':
        if node.type == 'TEX_IMAGE' and node.image and node.image.original == style.image:
            return replace(style, use_image_alpha=True)
        if node.type in {'VERTEX_COLOR', 'ATTRIBUTE'}:
            name = node.layer_name if node.type == 'VERTEX_COLOR' else node.attribute_name
            if name == style.attribute_name:
                return replace(style, use_attribute_alpha=True)
    return style


def _color(socket, groups, obj, base, depth=0):
    if depth > 40:
        return None
    source, groups = _origin(socket, groups, toon=True)
    if source is None:
        return None
    node = source.node
    if not source.is_output or node.type == 'RGB':
        value = getattr(source, 'default_value', None)
        if source.type == 'RGBA' and value is not None:
            return replace(base, color=(*value[:3], 1.0))
        return None
    if node.type == 'TEX_IMAGE' and node.image and node.projection == 'FLAT':
        uv = _uv(node.inputs['Vector'], groups)
        if uv is None or source.name != 'Color':
            return None
        uv_name, matrix = uv
        transform = None
        if matrix != Matrix.Identity(4):
            transform = tuple(tuple(matrix[i][j] for j in (0, 1, 3)) for i in (0, 1))
        return replace(base, image=node.image.original, uv_name=uv_name, uv_transform=transform,
                       extension=node.extension, interpolation=node.interpolation)
    if node.type == 'VERTEX_COLOR':
        return replace(base, attribute_name=node.layer_name)
    if node.type == 'ATTRIBUTE' and node.attribute_type == 'GEOMETRY' and source.name == 'Color':
        return replace(base, attribute_name=node.attribute_name)
    if node.type == 'OBJECT_INFO' and source.name == 'Color':
        return replace(base, color=(*obj.color[:3], 1.0))
    if node.type == 'BSDF_TRANSPARENT':
        return replace(base, color=(1, 1, 1, 0))
    if node.type == 'BSDF_PRINCIPLED':
        style = _color(node.inputs['Base Color'], groups, obj, base, depth + 1)
        return _apply_alpha(style, node.inputs['Alpha'], groups)
    if node.type in {'EMISSION', 'BSDF_DIFFUSE', 'BSDF_TOON', 'BACKGROUND'}:
        return _color(node.inputs['Color'], groups, obj, base, depth + 1)
    if node.type == 'MIX_SHADER':
        first, _ = _origin(node.inputs[1], groups)
        second, _ = _origin(node.inputs[2], groups)
        if first and first.node.type == 'BSDF_TRANSPARENT':
            style = _color(node.inputs[2], groups, obj, base, depth + 1)
            return _apply_alpha(style, node.inputs[0], groups)
        if second and second.node.type == 'BSDF_TRANSPARENT':
            style = _color(node.inputs[1], groups, obj, base, depth + 1)
            return _apply_alpha(style, node.inputs[0], groups, invert=True)
        factor, _ = _origin(node.inputs[0], groups)
        strength = _number(factor)
        index = 2 if strength is not None and strength > 0.5 else 1
        return _color(node.inputs[index], groups, obj, base, depth + 1)
    if node.type in {'MIX', 'MIX_RGB'}:
        return _mix_color(node, groups, obj, base, depth + 1)
    return None


def resolve_style(evaluated_object, material):
    """Resolve a material slot to scene-linear color, original image, or color layer."""
    obj = evaluated_object
    fallback = tuple(material.diffuse_color if material else obj.color)
    base = Style(_WHITE, fallback)
    if material and material.use_nodes and material.node_tree:
        tree = material.node_tree
        output = tree.get_output_node('EEVEE') or tree.get_output_node('ALL') or tree.get_output_node('CYCLES')
        if output:
            style = _color(output.inputs['Surface'], (), obj, base)
            if style:
                return style
    if material is None:
        attributes = getattr(obj.data, 'color_attributes', None)
        if attributes and attributes.active_color:
            return replace(base, attribute_name='')
    return replace(base, color=fallback)
