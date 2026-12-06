"""Protect other Action users when Blender updates renamed shape key paths."""

from collections import defaultdict

import bpy


def _nla_action_bindings(strips):
    for strip in strips:
        if strip.action is not None:
            yield strip
        yield from _nla_action_bindings(strip.strips)


def _assign_action(binding, action, slot):
    if binding.action != action:
        binding.action = action
    if getattr(binding, "action_slot", None) != slot:
        binding.action_slot = slot


def isolate_shared_actions(shape_keys):
    """Rebind shared and linked Actions to local copies and return a rollback."""
    copies = []
    rebound = []

    def rollback():
        for binding, original, slot in reversed(rebound):
            _assign_action(binding, original, slot)
        for action in copies:
            if action.users == 0:
                bpy.data.actions.remove(action)

    animation = shape_keys.animation_data
    if animation is None:
        return rollback

    bindings = defaultdict(list)
    if animation.action is not None:
        bindings[animation.action].append(animation)
    for track in animation.nla_tracks:
        for strip in _nla_action_bindings(track.strips):
            bindings[strip.action].append(strip)

    if not bindings:
        return rollback

    users = bpy.data.user_map(subset=set(bindings))
    actions_to_copy = [
        action for action in bindings
        if action.library is not None or users.get(action, set()) - {shape_keys}
    ]
    if actions_to_copy and animation.use_tweak_mode:
        raise RuntimeError("请退出 NLA 调整模式后再重命名形态键")

    try:
        for action in actions_to_copy:
            local_action = action.copy()
            copies.append(local_action)
            local_action.use_fake_user = False
            local_slots = {slot.handle: slot for slot in getattr(local_action, "slots", ())}
            for binding in bindings[action]:
                old_slot = getattr(binding, "action_slot", None)
                new_slot = local_slots.get(old_slot.handle) if old_slot is not None else None
                if old_slot is not None and new_slot is None:
                    raise RuntimeError(f"无法复制动作 {action.name!r} 的动画槽")
                rebound.append((binding, action, old_slot))
                _assign_action(binding, local_action, new_slot)
    except (RuntimeError, TypeError, ValueError):
        rollback()
        raise

    return rollback
