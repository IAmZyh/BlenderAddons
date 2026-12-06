"""Current-frame conversion between the three MMR finger control groups."""

from dataclasses import dataclass
from math import isfinite, pi, radians

from bpy.types import PoseBone
from mathutils import Matrix

from .keyframes import transform_channels
from .snap import POSITION_TOLERANCE, SCALE_TOLERANCE, SnapError, _TRANSFORM_PROPERTIES, _errors, _set_control_matrix


FK_IK = "FK_IK"
FINGER_ANGLE_TOLERANCE = radians(1.0)
DIGITS = {
    "THUMB": ("thumb", "拇指"),
    "INDEX": ("f_index", "食指"),
    "MIDDLE": ("f_middle", "中指"),
    "RING": ("f_ring", "无名指"),
    "PINKY": ("f_pinky", "小指"),
}
MODES = {"MASTER", "DETAIL", "IK"}


@dataclass(frozen=True)
class Finger:
    label: str
    master: PoseBone
    detail: tuple[PoseBone, ...]
    tip: PoseBone
    ik: PoseBone | None
    output: tuple[PoseBone, ...]

    @property
    def size(self):
        return sum(bone.bone.length for bone in self.output)


def _finger(bones, side, digit, use_ik):
    prefix, label = DIGITS[digit]
    joint_names = tuple(f"{prefix}.{number:02}.{side}" for number in range(1, 4))
    master = f"{prefix}.01_master.{side}"
    tip = f"{joint_names[0]}.001"
    ik = f"{prefix}.01_ik.{side}"
    outputs = tuple(f"ORG-{name}" for name in joint_names)
    needed = (master, *joint_names, tip, *outputs, *((ik,) if use_ik else ()))
    missing = [name for name in needed if name not in bones]
    if missing:
        raise SnapError(f"{label}缺少控制链骨骼：{', '.join(missing)}")
    control = bones.get(ik)
    if control and not isinstance(control.get(FK_IK), (int, float)):
        control = None
    if use_ik:
        constraint = bones[outputs[-1]].constraints.get("FingerIK")
        if (
            control is None
            or constraint is None
            or constraint.type != "IK"
            or constraint.target != control.id_data
            or constraint.subtarget != control.name
            or constraint.mute
        ):
            raise SnapError(f"{label}缺少可用的手指 IK 切换属性或约束。")
    return Finger(
        label, bones[master], tuple(bones[name] for name in joint_names),
        bones[tip], control, tuple(bones[name] for name in outputs),
    )


def _update(context, rig):
    rig.update_tag(refresh={"OBJECT"})
    context.view_layer.update()


def _select_mode(context, rig, finger, value, *, verify=False):
    if finger.ik is not None:
        finger.ik[FK_IK] = value
        _update(context, rig)
        if verify and abs(finger.output[-1].constraints["FingerIK"].influence - value) > 1e-4:
            raise SnapError(f"{finger.label}的 IK 约束未响应 FK_IK 切换属性。")


def _pose(finger):
    # The tip uses the actual evaluated tail, including stretching of the last joint.
    return tuple(bone.matrix.copy() for bone in finger.output), finger.output[-1].tail.copy()


def _neutralize(context, rig, controls):
    for bone in controls:
        # Reuse the lock-aware setter in pose space using a neutral local transform.
        neutral = rig.convert_space(
            pose_bone=bone, matrix=Matrix.Identity(4), from_space="LOCAL", to_space="POSE"
        )
        _set_control_matrix(rig, bone, neutral)
        context.view_layer.update()


def _set_tip(rig, bone, position):
    matrix = bone.matrix.copy()
    matrix.translation = position
    _set_control_matrix(rig, bone, matrix, rotation=False, scale=False)


def _to_detail(context, rig, finger, desired, tip):
    _neutralize(context, rig, (finger.master,))
    for bone, matrix in zip(finger.detail, desired):
        _set_control_matrix(rig, bone, matrix)
        context.view_layer.update()
    _set_tip(rig, finger.tip, tip)
    context.view_layer.update()


def _pose_errors(finger, desired, tip):
    actual, actual_tip = _pose(finger)
    position, angle, scale = _errors(actual, desired)
    return max(position, (actual_tip - tip).length), angle, scale


def _matches(finger, deviation):
    position, angle, scale = deviation
    return (
        all(isfinite(value) for value in deviation)
        and position <= finger.size * POSITION_TOLERANCE
        and angle <= FINGER_ANGLE_TOLERANCE
        and scale <= SCALE_TOLERANCE
    )


def _fit_curl(context, finger, desired, tip):
    master = finger.master
    if master.lock_scale[1] or _matches(finger, _pose_errors(finger, desired, tip)):
        return

    def cost(scale_y):
        master.scale.y = scale_y
        context.view_layer.update()
        position, angle, scale = _pose_errors(finger, desired, tip)
        return (position / finger.size) ** 2 + angle ** 2 + scale ** 2

    # The MMR curl driver is periodic over two scale units. Prefer solutions near
    # the current control value so adjacent poses do not jump between equivalent curls.
    before = master.scale.y
    period_center = max(1.0, before)
    step = 2.0 / 16
    samples = [period_center + step * index for index in range(-8, 9)]
    best = min(samples, key=cost)
    left, right = max(0.0, best - step), best + step
    for _ in range(16):
        lower = (left * 2 + right) / 3
        upper = (left + right * 2) / 3
        if cost(lower) < cost(upper):
            right = upper
        else:
            left = lower
    cost(min((best, (left + right) / 2), key=cost))


def _to_master(context, rig, finger, desired, tip, first_control, *, from_ik):
    _neutralize(context, rig, (*finger.detail, finger.tip))

    master = finger.master
    first = finger.detail[0]
    # The first output's stretch constraint can discard axial roll. Recover
    # the Master from the first Detail control, which retains that roll.
    matrix = first_control @ first.matrix.inverted_safe() @ master.matrix
    matrix.translation = desired[0].translation
    _set_control_matrix(rig, master, matrix, scale=False)
    context.view_layer.update()
    if from_ik:
        # IK may swing the first joint away from its FK baseline. The shortest
        # swing to its evaluated direction retains the baseline's axial roll.
        actual_axis = finger.output[0].matrix.to_3x3().col[1]
        desired_axis = desired[0].to_3x3().col[1]
        correction = actual_axis.rotation_difference(desired_axis).to_matrix().to_4x4()
        matrix = correction @ master.matrix
        matrix.translation = master.matrix.translation
        _set_control_matrix(rig, master, matrix, location=False, scale=False)
        context.view_layer.update()
    _fit_curl(context, finger, desired, tip)


def _snap_one(context, rig, finger, source, target, switch):
    before_mode = finger.ik[FK_IK] if finger.ik is not None else 0.0
    original_pose, original_tip = _pose(finger)
    use_ik = "IK" in (source, target)
    _select_mode(context, rig, finger, float(source == "IK"), verify=use_ik)
    desired, tip = _pose(finger)
    detail_pose = tuple(control.matrix.copy() for control in finger.detail)
    detail_tip = finger.tip.matrix.translation.copy()

    if target == "IK":
        _set_tip(rig, finger.ik, tip)
        _select_mode(context, rig, finger, 1.0, verify=True)
        patch = (finger.ik,)
    else:
        _select_mode(context, rig, finger, 0.0, verify=use_ik)
        if target == "DETAIL":
            detail_target, tip_target = (desired, tip) if source == "IK" else (detail_pose, detail_tip)
            _to_detail(context, rig, finger, detail_target, tip_target)
        else:
            _to_master(context, rig, finger, desired, tip, detail_pose[0], from_ik=source == "IK")
        patch = (finger.master, *finger.detail, finger.tip)

    deviation = _pose_errors(finger, desired, tip)
    if not _matches(finger, deviation):
        target_name = {"MASTER": "Fingers 主控", "DETAIL": "Fingers (Detail)", "IK": "Fingers (IK)"}[target]
        pos, angle, size_error = deviation
        raise SnapError(
            f"{finger.label}的姿势无法由 {target_name} 保持"
            f"（位置 {pos:.4g}，角度 {angle * 180 / pi:.2f}°，缩放 {size_error:.3g}）。"
        )

    if not switch:
        _select_mode(context, rig, finger, before_mode)
        if not _matches(finger, _pose_errors(finger, original_pose, original_tip)):
            raise SnapError(f"{finger.label}的 IK 与 FK 共用逐节底姿势。请勾选同时切换后再转换。")
    return patch


def _key_channels(finger, controls, target, snapshots):
    for bone in controls:
        if target == "IK":
            yield from transform_channels(bone)
            continue
        destination = bone == finger.master if target == "MASTER" else bone in finger.detail
        for name, prop, index in transform_channels(bone):
            old = snapshots[name][prop]
            current = getattr(bone, prop)
            if prop.startswith("rotation_"):
                # A changed quaternion is keyed as a unit, including any
                # components that numerically stayed the same.
                if destination or any(abs(after - before) > 1e-7 for after, before in zip(current, old)):
                    yield name, prop, index
            elif abs(current[index] - old[index]) > 1e-7 or (destination and target == "MASTER" and prop == "scale"):
                yield name, prop, index


def snap_fingers(context, rig, side, digits, source, target, *, switch=True):
    """Transfer a current-frame pose for one or more digits, with batch rollback."""
    if side not in {"L", "R"} or source not in MODES or target not in MODES or source == target:
        raise SnapError("请选择左右手及不同的来源和目标控制组。")
    digits = tuple(dict.fromkeys(digits))
    if not digits or any(digit not in DIGITS for digit in digits):
        raise SnapError("请选择要转换的手指。")
    use_ik = "IK" in (source, target)
    fingers = [_finger(rig.pose.bones, side, digit, use_ik) for digit in digits]
    controls = {
        bone.name: bone
        for finger in fingers
        for bone in (finger.master, *finger.detail, finger.tip, finger.ik)
        if bone is not None
    }
    snapshots = {
        bone.name: {channel: tuple(getattr(bone, channel)) for channel in _TRANSFORM_PROPERTIES}
        for bone in controls.values()
    }
    modes = {finger.ik.name: finger.ik[FK_IK] for finger in fingers if finger.ik is not None}
    channels = []
    try:
        for finger in fingers:
            patch = _snap_one(context, rig, finger, source, target, switch)
            channels.extend(_key_channels(finger, patch, target, snapshots))
            if switch and finger.ik is not None and (use_ik or modes[finger.ik.name] != finger.ik[FK_IK]):
                channels.append((finger.ik.name, '["FK_IK"]', -1))
    except Exception:
        for name, properties in snapshots.items():
            for prop, value in properties.items():
                setattr(controls[name], prop, value)
        for name, mode in modes.items():
            controls[name][FK_IK] = mode
        _update(context, rig)
        raise
    return tuple(channels)
