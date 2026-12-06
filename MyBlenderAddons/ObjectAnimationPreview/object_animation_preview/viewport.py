"""Scene-local onion skins. GPU resources are created in a drawing context."""

import traceback

import bpy
import gpu
from bpy.app.handlers import persistent
from gpu_extras.batch import batch_for_shader


_previews = {}
_draw_handle = None


class _Preview:
    def __init__(self, snapshots, label):
        self.snapshots = list(snapshots)
        self.label = label
        self.windows = {}
        self.errors = {}


def _scene_key(scene):
    # session_uid survives renaming and cannot be reused by a new scene.
    return getattr(scene, "session_uid", None) or scene.as_pointer()


def _redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


def replace(scene, snapshots, label):
    for key in set(_previews).difference(_scene_key(s) for s in bpy.data.scenes):
        del _previews[key]
    _previews[_scene_key(scene)] = _Preview(snapshots, label)
    _redraw()


def info(scene):
    preview = _previews.get(_scene_key(scene))
    if preview is not None:
        return preview.label, len(preview.snapshots)
    return None


def draw_error(scene):
    preview = _previews.get(_scene_key(scene))
    if preview and bpy.context.window:
        return preview.errors.get(bpy.context.window.as_pointer())
    return None


def clear(scene):
    _previews.pop(_scene_key(scene), None)
    _redraw()


def _surface_shader(mode):
    # Only allocate vertex attributes actually present in the sampled mesh.
    solid, vertex_color, textured = mode
    info = gpu.types.GPUShaderCreateInfo()
    interface = gpu.types.GPUStageInterfaceInfo("oap_surface_interface")
    interface.smooth("VEC3", "world_position")
    info.vertex_in(0, "VEC3", "pos")
    if vertex_color:
        info.define("VERTEX_COLOR", "1")
        info.vertex_in(1, "VEC4", "corner_color")
        interface.smooth("VEC4", "vertex_tint")
    if textured:
        info.define("TEXTURED", "1")
        info.vertex_in(2, "VEC2", "texcoord")
        interface.smooth("VEC2", "image_uv")
        info.sampler(0, "FLOAT_2D", "color_image")
        info.push_constant("IVEC4", "image_flags")
    if solid:
        info.define("SOLID_TINT", "1")
    else:
        info.push_constant("VEC4", "base_color")
    info.push_constant("MAT4", "view_projection")
    info.vertex_out(interface)
    info.fragment_out(0, "VEC4", "surface")
    info.fragment_out(1, "FLOAT", "surface_depth")
    info.vertex_source("""
        void main() {
            world_position = pos;
            #ifdef VERTEX_COLOR
            vertex_tint = corner_color;
            #endif
            #ifdef TEXTURED
            image_uv = texcoord;
            #endif
            gl_Position = view_projection * vec4(pos, 1.0);
        }
    """)
    info.fragment_source("""
        #ifdef TEXTURED
        vec4 sample_image() {
            vec2 coord = image_uv;
            if (image_flags.x == 2 &&
                (any(lessThan(coord, vec2(0.0))) || any(greaterThan(coord, vec2(1.0))))) {
                return vec4(0.0);
            }
            if (image_flags.x == 0) {
                coord = fract(coord);
            } else if (image_flags.x == 3) {
                coord = 1.0 - abs(mod(coord, 2.0) - 1.0);
            }
            ivec2 size_px = textureSize(color_image, 0);
            vec2 half_texel = 0.5 / vec2(size_px);
            if (image_flags.x != 0) coord = clamp(coord, half_texel, 1.0 - half_texel);
            vec4 value;
            if (image_flags.y == 1) {
                ivec2 pixel = clamp(ivec2(coord * vec2(size_px)), ivec2(0), size_px - 1);
                value = texelFetch(color_image, pixel, 0);
            } else {
                value = textureGrad(color_image, coord, dFdx(image_uv), dFdy(image_uv));
            }
            if (image_flags.z == 1 && value.a > 0.000001) value.rgb /= value.a;
            return value;
        }
        #endif
        void main() {
            vec3 n = normalize(cross(dFdx(world_position), dFdy(world_position)));
            float light = abs(dot(n, normalize(vec3(0.35, -0.55, 0.76))));
            float shade = 0.48 + 0.52 * light;
            #ifdef SOLID_TINT
            surface = vec4(vec3(0.10, 0.66, 0.93) * shade, 1.0);
            #else
            vec4 color = base_color;
            #ifdef VERTEX_COLOR
            color *= vertex_tint;
            #endif
            #ifdef TEXTURED
            vec4 texel = sample_image();
            color.rgb *= texel.rgb;
            if (image_flags.w == 1) color.a *= texel.a;
            #endif
            if (color.a <= 0.0) discard;
            // Keep the stored and blended surface linear. The viewport applies
            // its display transform after this POST_VIEW overlay is drawn.
            surface = vec4(color.rgb * shade, clamp(color.a, 0.0, 1.0));
            #endif
            surface_depth = gl_FragCoord.z;
        }
    """)
    return gpu.shader.create_from_info(info)


def _composite_shader():
    vertex = """
        void main() {
            uv = pos * 0.5 + 0.5;
            gl_Position = vec4(pos, 0.0, 1.0);
        }
    """
    fragment = """
        void main() {
            ivec2 pixel = ivec2(uv * vec2(textureSize(surface_buffer, 0)));
            vec4 surface = texelFetch(surface_buffer, pixel, 0);
            if (surface.a == 0.0) discard;
            // Allow the preview to coincide with the visible source pose.
            gl_FragDepth = max(0.0, texelFetch(depth_buffer, pixel, 0).r - 0.00000025);
            frag_color = vec4(surface.rgb, surface.a * opacity);
        }
    """
    info = gpu.types.GPUShaderCreateInfo()
    if not hasattr(info, "depth_write"):
        # 4.2's CreateInfo forces depth_unchanged. Its direct GLSL API allows
        # writing the pose depth and lets the driver perform the correct test.
        return gpu.types.GPUShader(
            "in vec2 pos; out vec2 uv;\n" + vertex,
            "in vec2 uv; out vec4 frag_color; uniform float opacity;\n"
            "uniform sampler2D surface_buffer; uniform sampler2D depth_buffer;\n" + fragment,
        )
    interface = gpu.types.GPUStageInterfaceInfo("oap_screen_interface")
    interface.smooth("VEC2", "uv")
    info.vertex_in(0, "VEC2", "pos")
    info.vertex_out(interface)
    info.push_constant("FLOAT", "opacity")
    info.sampler(0, "FLOAT_2D", "surface_buffer")
    info.sampler(1, "FLOAT_2D", "depth_buffer")
    info.fragment_out(0, "VEC4", "frag_color")
    info.depth_write("ANY")
    info.vertex_source(vertex)
    info.fragment_source(fragment)
    return gpu.shader.create_from_info(info)


def _image_texture(image):
    try:
        # Reading the size loads a file-backed image on first use. A missing
        # file has zero size and cannot provide a usable albedo texture.
        if image.size[0] and image.size[1]:
            texture = gpu.texture.from_image(image)
            return texture, int(image.alpha_mode == 'PREMUL')
    except (ReferenceError, RuntimeError, ValueError, SystemError):
        pass
    return None, 0


_WRAP = {'REPEAT': 0, 'EXTEND': 1, 'CLIP': 2, 'MIRROR': 3}


class _Renderer:
    def __init__(self, snapshots):
        self.shaders = {}
        self.composite = _composite_shader()
        self.screen = batch_for_shader(
            self.composite, "TRIS", {"pos": ((-1, -1), (3, -1), (-1, 3))}
        )
        self.frames = []
        for frame, opacity, parts in snapshots:
            if opacity <= 0:
                continue
            batches = [self._make_batch(part) for part in parts if len(part[1])]
            if batches:
                self.frames.append((opacity, batches))
        self.size = None

    def _shader(self, mode):
        if mode not in self.shaders:
            self.shaders[mode] = _surface_shader(mode)
        return self.shaders[mode]

    def _make_batch(self, part):
        positions, triangles = part[:2]
        style, uvs, colors = part[2:] if len(part) > 2 else (None, None, None)
        color = None
        if style is not None:
            color = style.color
            if ((style.image is not None and uvs is None) or
                    (style.attribute_name is not None and colors is None)):
                color = style.fallback_color
                uvs = colors = None
        attrs = {"pos": positions}
        textured = style is not None and style.image is not None and uvs is not None
        if textured:
            attrs["texcoord"] = uvs
        if colors is not None:
            attrs["corner_color"] = colors
        mode = (style is None, colors is not None, textured)
        batch = batch_for_shader(self._shader(mode), "TRIS", attrs, indices=triangles)
        return mode, batch, style, color

    def draw_parts(self, batches, matrix, textures):
        for mode, batch, style, color in batches:
            solid, _, textured = mode
            texture = None
            if textured:
                image_id = id(style.image)
                if image_id not in textures:
                    textures[image_id] = _image_texture(style.image)
                texture, premultiplied = textures[image_id]
                if texture is None:
                    # The user can unload or delete an image after sampling.
                    # The same VBO also works with a shader that omits its UVs.
                    mode = (False, False, False)
                    color = style.fallback_color
            shader = self._shader(mode)
            shader.bind()
            shader.uniform_float("view_projection", matrix)
            if not solid:
                shader.uniform_float("base_color", color)
            if texture is not None:
                shader.uniform_sampler("color_image", texture)
                shader.uniform_int("image_flags", (
                    _WRAP.get(style.extension, 0), int(style.interpolation == 'Closest'),
                    premultiplied, int(style.use_image_alpha),
                ))
            batch.draw(shader)

    def resize(self, size):
        if size != self.size:
            color = gpu.types.GPUTexture(size, format="RGBA16F")
            sample_depth = gpu.types.GPUTexture(size, format="R32F")
            depth = gpu.types.GPUTexture(size, format="DEPTH_COMPONENT24")
            buffer = gpu.types.GPUFrameBuffer(depth_slot=depth, color_slots=(color, sample_depth))
            self.buffer, self.color, self.depth = buffer, color, depth
            self.sample_depth = sample_depth
            self.size = size


def _render(preview, matrix, window_id):
    state = gpu.state
    viewport = state.viewport_get()
    size = tuple(viewport[2:])
    if min(size) < 1:
        return
    renderer = preview.windows.get(window_id)
    if renderer is None:
        renderer = _Renderer(preview.snapshots)
        preview.windows[window_id] = renderer
    if not renderer.frames:
        return
    renderer.resize(size)

    prev_blend = state.blend_get()
    prev_depth_test = state.depth_test_get()
    prev_depth_mask = state.depth_mask_get()
    prev_scissor = state.scissor_get()
    # Keep shared Blender image textures only for the duration of this draw.
    textures = {}
    try:
        for opacity, batches in renderer.frames:
            # Resolve the whole pose in a private depth buffer before blending it
            # once. A jacket, shirt and body at one pixel receive just one alpha.
            with renderer.buffer.bind():
                state.viewport_set(0, 0, *size)
                state.scissor_set(0, 0, *size)
                state.blend_set("NONE")
                state.depth_mask_set(True)
                state.depth_test_set("LESS_EQUAL")
                renderer.buffer.clear(color=(0, 0, 0, 0), depth=1)
                renderer.draw_parts(batches, matrix, textures)

            # Respect solid scene geometry, but leave the scene depth untouched
            # so all sampled frames can accumulate at their requested opacity.
            state.viewport_set(*viewport)
            state.scissor_set(*prev_scissor)
            state.depth_test_set("LESS_EQUAL")
            state.depth_mask_set(False)
            state.blend_set("ALPHA")
            renderer.composite.bind()
            renderer.composite.uniform_sampler("surface_buffer", renderer.color)
            renderer.composite.uniform_sampler("depth_buffer", renderer.sample_depth)
            renderer.composite.uniform_float("opacity", opacity)
            renderer.screen.draw(renderer.composite)
    finally:
        state.viewport_set(*viewport)
        state.scissor_set(*prev_scissor)
        state.blend_set(prev_blend)
        state.depth_test_set(prev_depth_test)
        state.depth_mask_set(prev_depth_mask)


def _draw():
    context = bpy.context
    if context.region_data is None or not context.space_data.overlay.show_overlays:
        return
    preview = _previews.get(_scene_key(context.scene))
    if preview is None:
        return
    window_id = context.window.as_pointer()
    if window_id in preview.errors:
        return
    try:
        _render(preview, context.region_data.perspective_matrix, window_id)
    except Exception as exc:
        # Report driver errors once per window. Rebuilding retries the upload.
        preview.errors[window_id] = str(exc) or type(exc).__name__
        traceback.print_exc()
        _redraw()


@persistent
def _reset(*_args):
    _previews.clear()


_reset_handlers = (
    bpy.app.handlers.load_pre, bpy.app.handlers.undo_pre, bpy.app.handlers.redo_pre
)


def register():
    global _draw_handle
    if not bpy.app.background and _draw_handle is None:
        _draw_handle = bpy.types.SpaceView3D.draw_handler_add(
            _draw, (), "WINDOW", "POST_VIEW"
        )
    for handlers in _reset_handlers:
        if _reset not in handlers:
            handlers.append(_reset)


def unregister():
    global _draw_handle
    if _draw_handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_draw_handle, "WINDOW")
        _draw_handle = None
    for handlers in _reset_handlers:
        if _reset in handlers:
            handlers.remove(_reset)
    _reset()
    _redraw()
