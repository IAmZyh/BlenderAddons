"""Current-frame IK/FK matching for the MikuMikuRig limb chains."""

from dataclasses import dataclass
from math import acos, pi, radians

from mathutils import Matrix


IK_FK = "IK_FK"
POSITION_TOLERANCE = 0.002
ANGLE_TOLERANCE = radians(0.75)
SCALE_TOLERANCE = 0.02


class SnapError(RuntimeError):
    pass


@dataclass(frozen=True)
class Limb:
    property_bone: str
    fk_controls: tuple[str, ...]
    ik_controls: tuple[str, ...]
    output_bones: tuple[str, ...]
    ik_result: tuple[str, ...]
    toe: str | None = None


def _limb(kind, side):
    upper, lower, end = ("upper_arm", "forearm", "hand") if kind == "ARM" else ("thigh", "shin", "foot")
    return Limb(
        property_bone=f"{upper}_parent.{side}",
        fk_controls=tuple(f"{part}_fk.{side}" for part in (upper, lower, end)),
        ik_controls=(f"{upper}_ik.{side}", f"{upper}_ik_target.{side}", f"{end}_ik.{side}"),
        output_bones=tuple(f"ORG-{part}.{side}" for part in (upper, lower, end)),
        ik_result=(f"{upper}_ik.{side}", f"MCH-{lower}_ik.{side}", f"MCH-{upper}_ik_target.{side}"),
        toe=f"toe.{side}" if kind == "LEG" else None,
    )


LIMBS = {
    f"{kind}_{side}": _limb(kind, side)
    for kind in ("ARM", "LEG")
    for side in ("L", "R")
}

_TRANSFORM_PROPERTIES = ("location", "rotation_euler", "rotation_quaternion", "rotation_axis_angle", "scale")


def _set_mode(context, rig, settings, value):
    settings[IK_FK] = value
    rig.update_tag(refresh={"OBJECT"})
    context.view_layer.update()


def _rotation_property(control):
    mode = control.rotation_mode
    if mode == "QUATERNION":
        return "rotation_quaternion"
    if mode == "AXIS_ANGLE":
        return "rotation_axis_angle"
    return "rotation_euler"


def _write_rotation(control, rotation, *, respect_locks=True):
    prop = _rotation_property(control)
    old = getattr(control, prop)
    locks = control.lock_rotation
    if prop == "rotation_euler":
        value = rotation.to_euler(control.rotation_mode, old)
    else:
        if control.lock_rotations_4d:
            locks = (control.lock_rotation_w, *locks)
        else:
            locks = (all(locks),) * 4
        if prop == "rotation_quaternion":
            rotation.make_compatible(old)
            value = rotation
        else:
            axis, angle = rotation.to_axis_angle()
            value = (angle, *axis)
    setattr(control, prop, tuple(before if respect_locks and lock else after for before, after, lock in zip(old, value, locks)))


def _set_control_matrix(rig, control, matrix, *, location=True, rotation=True, scale=True):
    local = rig.convert_space(pose_bone=control, matrix=matrix, from_space="POSE", to_space="LOCAL")
    loc, rot, size = local.decompose()
    if location and not control.bone.use_connect:
        control.location = tuple(old if lock else new for old, new, lock in zip(control.location, loc, control.lock_location))
    if rotation:
        _write_rotation(control, rot)
    if scale:
        control.scale = tuple(old if lock else new for old, new, lock in zip(control.scale, size, control.lock_scale))


def _angle_error(actual, desired):
    similarity = abs(actual.to_quaternion().normalized().dot(desired.to_quaternion().normalized()))
    return 2.0 * acos(min(similarity, 1.0))


def _errors(actual, desired):
    position = max((a.translation - b.translation).length for a, b in zip(actual, desired))
    rotation = max(_angle_error(a, b) for a, b in zip(actual, desired))
    scale = max((a.to_scale() - b.to_scale()).length for a, b in zip(actual, desired))
    return position, rotation, scale


def _matches(errors, size):
    position, rotation, scale = errors
    return position <= size * POSITION_TOLERANCE and rotation <= ANGLE_TOLERANCE and scale <= SCALE_TOLERANCE


def _best_angle(evaluate, start):
    # Sample one turn, then refine around the best coarse angle.
    step = pi / 6
    samples = (start + step * index for index in range(12))
    center = min(samples, key=evaluate)
    left, right = center - step, center + step
    for _ in range(15):
        lower = (2 * left + right) / 3
        upper = (left + 2 * right) / 3
        if evaluate(lower) < evaluate(upper):
            right = upper
        else:
            left = lower

    evaluate(min((center, (left + right) / 2), key=evaluate))


def _align_bend(context, rig, base, pole, output, desired, use_pole):
    # Measure the visible upper and lower bones. Using rotations as well as elbow
    # height keeps the result stable when an almost straight limb has no clear plane.
    def cost():
        return sum(_angle_error(bone.matrix, matrix) ** 2 for bone, matrix in zip(output[:2], desired[:2]))

    if cost() < radians(0.1) ** 2:
        return

    if use_pole:
        start, joint, end = [matrix.translation for matrix in desired]
        axis = end - start
        if axis.length < 1e-8:
            raise SnapError("肢体首尾重合，无法确定 IK 极向。")
        axis.normalize()
        offset = joint - start
        center = start + axis * offset.dot(axis)
        sideways = joint - center
        if sideways.length < (end - start).length * 1e-4:
            previous = pole.matrix.translation - center
            sideways = previous - axis * previous.dot(axis)
        if sideways.length < 1e-8:
            sideways = axis.orthogonal()
        radius = max((pole.matrix.translation - center).length, (end - start).length / 2)
        sideways = sideways.normalized() * radius

        def evaluate(angle):
            point = center + Matrix.Rotation(angle, 3, axis) @ sideways
            _set_control_matrix(rig, pole, Matrix.Translation(point), rotation=False, scale=False)
            context.view_layer.update()
            return cost()

        _best_angle(evaluate, 0)
    else:
        euler_mode = _rotation_property(base) == "rotation_euler"
        euler = base.rotation_euler.copy() if euler_mode else base.matrix_basis.to_euler("ZXY")
        start_angle = euler.y

        def evaluate(angle):
            euler.y = start_angle + (angle - start_angle + pi) % (2 * pi) - pi
            if euler_mode:
                base.rotation_euler.y = euler.y
            else:
                _write_rotation(base, euler.to_quaternion(), respect_locks=False)
            context.view_layer.update()
            return cost()

        _best_angle(evaluate, start_angle)


def _snap_ik(context, rig, limb, bones, settings, output, desired, size):
    base, pole, end = [bones[name] for name in limb.ik_controls]
    ik_end = bones[limb.ik_result[-1]]
    use_pole = bool(settings.get("pole_vector", False))
    changed = (base.name, pole.name, end.name) if use_pole else (base.name, end.name)

    # The evaluated hand/foot can be offset by the wrist, foot spin or heel roll.
    # Keep their existing transforms and account for the offset in the end controller.
    for _ in range(4):
        end_delta = ik_end.matrix.inverted_safe() @ end.matrix
        _set_control_matrix(rig, end, desired[-1] @ end_delta)
        context.view_layer.update()

        _set_control_matrix(rig, base, desired[0], rotation=False, scale=False)
        context.view_layer.update()

        current_scale = output[0].matrix.to_scale()
        required_scale = desired[0].to_scale()
        if (current_scale - required_scale).length > 1e-5:
            base.scale = tuple(
                local * goal / current if abs(current) > 1e-8 and not locked else local
                for local, goal, current, locked in zip(base.scale, required_scale, current_scale, base.lock_scale)
            )
            context.view_layer.update()

        _align_bend(context, rig, base, pole, output, desired, use_pole)
        if _matches(_errors([bone.matrix for bone in output], desired), size):
            break
    return changed


def snap_pose(context, rig, limb, direction, *, switch=False):
    """Match the target controls to the requested source endpoint at the current frame."""
    limb = LIMBS[limb]
    to_fk = direction == "IK_TO_FK"
    if not to_fk and direction != "FK_TO_IK":
        raise SnapError("不支持的 IK/FK 转换方向。")

    bones = rig.pose.bones
    required = (limb.property_bone, *limb.output_bones, *limb.fk_controls, *limb.ik_controls, *limb.ik_result)
    missing = [name for name in dict.fromkeys(required) if name not in bones]
    if missing:
        raise SnapError(f"当前肢体缺少控制链骨骼：{', '.join(missing)}")
    settings = bones[limb.property_bone]
    if IK_FK not in settings:
        raise SnapError(f"{settings.name} 缺少 IK_FK 切换属性。")

    destination = limb.fk_controls if to_fk else limb.ik_controls
    toe = bones.get(limb.toe) if switch and limb.toe else None
    snapshots = {
        name: {channel: tuple(getattr(bones[name], channel)) for channel in _TRANSFORM_PROPERTIES}
        for name in (*destination, *([toe.name] if toe else []))
    }
    prior = settings[IK_FK]
    source_mode, target_mode = (0.0, 1.0) if to_fk else (1.0, 0.0)
    output = [bones[name] for name in limb.output_bones]
    size = sum(bone.bone.length for bone in output[:2])

    try:
        _set_mode(context, rig, settings, source_mode)
        desired = [bone.matrix.copy() for bone in output]
        toe_matrix = toe.matrix.copy() if toe else None
        _set_mode(context, rig, settings, target_mode)

        if to_fk:
            for name, matrix in zip(destination, desired):
                _set_control_matrix(rig, bones[name], matrix)
                context.view_layer.update()
        else:
            destination = _snap_ik(context, rig, limb, bones, settings, output, desired, size)

        actual = [bone.matrix for bone in output]
        if toe:
            _set_control_matrix(rig, toe, toe_matrix)
            context.view_layer.update()
            destination = (*destination, toe.name)
            actual.append(toe.matrix)
            desired.append(toe_matrix)
        errors = _errors(actual, desired)
        if not _matches(errors, size):
            position, rotation, _scale = errors
            raise SnapError(f"目标控制器无法保持姿势（位置偏差 {position:.4g}，角度偏差 {rotation * 180 / pi:.2f}°）。")
        if not switch:
            _set_mode(context, rig, settings, prior)
        return destination
    except Exception:
        for name, channels in snapshots.items():
            for channel, value in channels.items():
                setattr(bones[name], channel, value)
        _set_mode(context, rig, settings, prior)
        raise
