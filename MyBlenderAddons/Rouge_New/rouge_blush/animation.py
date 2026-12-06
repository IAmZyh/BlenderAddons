"""Remove effect channels without editing Actions that other IDs still use."""

from collections import defaultdict

import bpy


def _strip_bindings(strips):
    for strip in strips:
        if strip.action is not None:
            yield strip
        yield from _strip_bindings(strip.strips)


def _curve_collections(action, handles):
    layers = getattr(action, "layers", None)
    if layers is None or (not layers and not getattr(action, "slots", ())):
        legacy_curves = getattr(action, "fcurves", None)
        if legacy_curves is not None:
            yield legacy_curves
        return
    for layer in layers:
        for strip in layer.strips:
            for bag in getattr(strip, "channelbags", ()):
                if bag.slot_handle in handles:
                    yield bag.fcurves


def _owned_path(path, key_path):
    return path == key_path or path.startswith((key_path + ".", key_path + "["))


def _cleanup_plan(key):
    owner = key.id_data
    animation = owner.animation_data
    key_path = key.path_from_id()
    if animation is None:
        return key_path, {}

    bindings = defaultdict(list)
    if animation.action is not None:
        bindings[animation.action].append(animation)
    for track in animation.nla_tracks:
        for strip in _strip_bindings(track.strips):
            bindings[strip.action].append(strip)

    edits = {}
    for action, action_bindings in bindings.items():
        slots = [(binding, getattr(binding, "action_slot", None)) for binding in action_bindings]
        handles = {slot.handle for _binding, slot in slots if slot is not None}
        if any(_owned_path(curve.data_path, key_path)
               for curves in _curve_collections(action, handles) for curve in curves):
            edits[action] = slots, handles
    if edits and animation.use_tweak_mode:
        raise RuntimeError("请退出 NLA 调整模式后再移除表情形态键")
    return key_path, edits


def check_shape_key_action_cleanup(key):
    """Check for an active NLA tweak session before the operator changes the file."""
    _cleanup_plan(key)


def _set_binding(binding, action, slot):
    if binding.action != action:
        binding.action = action
    if getattr(binding, "action_slot", None) != slot:
        binding.action_slot = slot


def clear_shape_key_action_channels(key):
    """Remove this key's curves from its bound slots, preserving other Action users."""
    key_path, edits = _cleanup_plan(key)
    if not edits:
        return

    owners = bpy.data.user_map(subset=set(edits))
    copies = {}
    rebound = []
    try:
        for action, (bindings, _handles) in edits.items():
            if not (action.library is not None or action.use_fake_user or action.asset_data is not None
                    or owners.get(action, set()) - {key.id_data}):
                continue
            copy = action.copy()
            copies[action] = copy
            copy.use_fake_user = False
            copy_slots = {slot.handle: slot for slot in getattr(copy, "slots", ())}
            for binding, original_slot in bindings:
                local_slot = copy_slots.get(original_slot.handle) if original_slot is not None else None
                if original_slot is not None and local_slot is None:
                    raise RuntimeError(f"无法复制动作「{action.name}」的动画槽")
                rebound.append((binding, action, original_slot))
                _set_binding(binding, copy, local_slot)
    except (RuntimeError, TypeError, ValueError):
        for binding, action, slot in reversed(rebound):
            _set_binding(binding, action, slot)
        for copy in copies.values():
            if copy.users == 0:
                bpy.data.actions.remove(copy)
        raise

    for action, (_bindings, handles) in edits.items():
        for curves in _curve_collections(copies.get(action, action), handles):
            for curve in tuple(curves):
                if _owned_path(curve.data_path, key_path):
                    curves.remove(curve)
