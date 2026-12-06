"""Insert current-frame controller keys in the rig's bound action slot."""


def action_curves(animation):
    action = animation.action
    if not hasattr(action, "layers") or getattr(action, "is_action_legacy", False):
        yield from action.fcurves
        return
    slot = animation.action_slot
    if slot is None:
        return
    for layer in action.layers:
        for strip in layer.strips:
            if strip.type == "KEYFRAME":
                bag = strip.channelbag(slot)
                if bag is not None:
                    yield from bag.fcurves


def transform_channels(bone):
    attributes = [("scale", tuple(bone.lock_scale))]
    if not bone.bone.use_connect:
        attributes.append(("location", tuple(bone.lock_location)))
    if bone.rotation_mode == "QUATERNION":
        attributes.append(("rotation_quaternion", rotation_locks_4d(bone)))
    elif bone.rotation_mode == "AXIS_ANGLE":
        attributes.append(("rotation_axis_angle", rotation_locks_4d(bone)))
    else:
        attributes.append(("rotation_euler", tuple(bone.lock_rotation)))
    for prop, locks in attributes:
        for index, locked in enumerate(locks):
            if not locked:
                yield bone.name, prop, index


def rotation_locks_4d(bone):
    if bone.lock_rotations_4d:
        return (bone.lock_rotation_w, *bone.lock_rotation)
    return (all(bone.lock_rotation),) * 4


def insert_pose_keys(context, obj, channels):
    frame = context.scene.frame_current + context.scene.frame_subframe
    keyed_paths = set()
    skipped = 0
    for bone_name, prop, index in dict.fromkeys(channels):
        bone = obj.pose.bones[bone_name]
        try:
            inserted = bone.keyframe_insert(data_path=prop, index=index, frame=frame, group=bone.name)
        except (RuntimeError, TypeError, ValueError):
            inserted = False
        if inserted:
            keyed_paths.add((bone.path_from_id(prop), max(index, 0)))
        else:
            skipped += 1

    if not keyed_paths:
        return skipped
    animation = obj.animation_data
    action_frame = animation.nla_tweak_strip_time_to_scene(frame, invert=True)
    for curve in action_curves(animation):
        if (curve.data_path, curve.array_index) in keyed_paths:
            for key in curve.keyframe_points:
                if abs(key.co.x - action_frame) < 0.0001:
                    key.interpolation = "LINEAR"
    return skipped
