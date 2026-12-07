"""输入法候选框锚点定位核心模块。

题面里的六个现象对应六条不变量：

- 候选框出现在屏幕左上角 / 被全屏应用遮挡：位置必须取光标矩形，层级必须高于
  宿主置顶窗口（``ime_caret_rect``、``ime_top_window``）。
- 中英切换后位置跳到上一行：切换时不能沿用旧锚点，必须按新光标重算
  （``ime_anchor_recalc``）。
- 多显示器时跑到另一块屏：候选框只认光标所在的“活动显示器”
  （``ime_active_screen``）。
- 跟随光标时抖动、点不中：跟随事件做最小间隔节流 + 平滑插值，点击用候选框
  的屏幕坐标做命中测试（``ime_follow_throttle``、``ime_click_hit``）。

其余 ``load/build/render/validate/metrics/audit/fallback/determinism/replay``
把上述规则串成一条确定性的管线，全部是纯函数，不依赖时钟、随机数或全局状态。
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping


# ---------------------------------------------------------------------------
# 默认值与小型工具
# ---------------------------------------------------------------------------

DEFAULT_CARET = {"x": 0.0, "y": 0.0, "w": 2.0, "h": 18.0}
DEFAULT_BOX = {"w": 240.0, "h": 28.0}
DEFAULT_WORK_AREA = {"x": 0.0, "y": 0.0, "w": 1920.0, "h": 1080.0}

DEFAULT_CONFIG = {
    "gap": 4.0,              # 光标与候选框之间的间距
    "margin": 8.0,           # 候选框与工作区边缘的安全边距
    "prefer": "below",       # 空间足够时优先放下方
    "min_interval_ms": 16.0, # 跟随节流的最小刷新间隔（约 60fps）
    "alpha": 0.35,           # 平滑插值系数，越大越跟手
    "z_offset": 1,           # 候选框相对宿主置顶窗口的层级偏移
    "max_candidates": 9,
    "jitter_px": 1.0,        # 小于该位移视为抖动，不单独触发重绘
}

DEFAULT_SCREEN = {
    "id": "primary",
    "name": "primary",
    "x": 0.0,
    "y": 0.0,
    "w": 1920.0,
    "h": 1080.0,
    "scale": 1.0,
    "primary": True,
    "active": True,
    "work_area": dict(DEFAULT_WORK_AREA),
}

DEFAULT_WINDOW = {
    "handle": "desktop",
    "title": "desktop",
    "z": 0,
    "active": False,
    "focused": False,
    "rect": {"x": 0.0, "y": 0.0, "w": 1920.0, "h": 1080.0},
}


def _payload(args, kwargs):
    """把位置参数/关键字参数统一成一个待处理的值。

    题目里的调用方可能直接传一个状态字典，也可能把字段展开成关键字参数；
    两种形式都接受。没有输入时返回 ``None``，各函数会退回到默认状态。
    """
    if args:
        return args[0]
    if kwargs:
        return dict(kwargs)
    return None


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _f(value, default=0.0):
    """宽容地把输入转成有限的 float；布尔、NaN、Inf 和垃圾值都退回默认值。"""
    if isinstance(value, bool):
        return default
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if math.isnan(out) or math.isinf(out):
        return default
    return out


def _i(value, default=0):
    return int(_f(value, default))


def _clamp(value, low, high):
    if high < low:
        high = low
    return max(low, min(high, value))


def _rect(value, default=None):
    """把任意形式矩形（dict/序列/带 ``rect`` 包装）规范成屏幕坐标矩形。"""
    base = dict(default or DEFAULT_CARET)
    bx = _f(base.get("x"), 0.0)
    by = _f(base.get("y"), 0.0)
    bw = max(1.0, _f(base.get("w"), 1.0))
    bh = max(1.0, _f(base.get("h"), 1.0))

    raw = value
    if isinstance(raw, Mapping) and isinstance(raw.get("rect"), Mapping):
        raw = raw["rect"]

    if isinstance(raw, Mapping):
        x = _f(raw.get("x", raw.get("left", bx)), bx)
        y = _f(raw.get("y", raw.get("top", by)), by)
        if "right" in raw and "w" not in raw and "width" not in raw:
            w = _f(raw.get("right"), x + bw) - x
        else:
            w = _f(raw.get("w", raw.get("width", bw)), bw)
        if "bottom" in raw and "h" not in raw and "height" not in raw:
            h = _f(raw.get("bottom"), y + bh) - y
        else:
            h = _f(raw.get("h", raw.get("height", bh)), bh)
    elif isinstance(raw, (list, tuple)) and len(raw) >= 4:
        x, y, w, h = (_f(raw[0], bx), _f(raw[1], by),
                      _f(raw[2], bw), _f(raw[3], bh))
    elif isinstance(raw, (list, tuple)) and len(raw) == 2:
        x, y, w, h = _f(raw[0], bx), _f(raw[1], by), bw, bh
    else:
        x, y, w, h = bx, by, bw, bh

    w = max(1.0, w)
    h = max(1.0, h)
    return {
        "x": x, "y": y, "w": w, "h": h,
        "right": x + w, "bottom": y + h,
        "cx": x + w / 2.0, "cy": y + h / 2.0,
    }


def _box(value, config=None):
    """候选框尺寸；输入也可以是候选列表，此时按配置的画面数估算高度。"""
    cfg = config or DEFAULT_CONFIG
    if isinstance(value, Mapping):
        item_count = value.get("items") or value.get("candidates")
        w = _f(value.get("w", value.get("width")), DEFAULT_BOX["w"])
        h = _f(value.get("h", value.get("height")), DEFAULT_BOX["h"])
        if isinstance(item_count, (list, tuple)) and "h" not in value \
                and "height" not in value:
            rows = max(1, math.ceil(len(item_count) / 3.0))
            h = DEFAULT_BOX["h"] * rows
    elif isinstance(value, (list, tuple)) and len(value) >= 2:
        w = _f(value[0], DEFAULT_BOX["w"])
        h = _f(value[1], DEFAULT_BOX["h"])
    else:
        w, h = DEFAULT_BOX["w"], DEFAULT_BOX["h"]
    return {
        "w": max(1.0, w),
        "h": max(1.0, h),
        "max_candidates": _i(cfg.get("max_candidates"), 9),
    }


def _config(value):
    """合并用户配置与默认配置，并把已知数值字段收敛到合法区间。"""
    merged = dict(DEFAULT_CONFIG)
    src = _mapping(value)
    for key in DEFAULT_CONFIG:
        if key in src:
            merged[key] = src[key]
    for nested_key in ("throttle", "follow", "placement", "layout"):
        nested = src.get(nested_key)
        if isinstance(nested, Mapping):
            for key in DEFAULT_CONFIG:
                if key in nested:
                    merged[key] = nested[key]

    merged["gap"] = max(0.0, _f(merged["gap"], DEFAULT_CONFIG["gap"]))
    merged["margin"] = max(0.0, _f(merged["margin"], DEFAULT_CONFIG["margin"]))
    merged["min_interval_ms"] = max(
        1.0, _f(merged["min_interval_ms"], DEFAULT_CONFIG["min_interval_ms"]))
    merged["alpha"] = _clamp(
        _f(merged["alpha"], DEFAULT_CONFIG["alpha"]), 0.01, 1.0)
    merged["z_offset"] = max(1, _i(merged["z_offset"], DEFAULT_CONFIG["z_offset"]))
    merged["max_candidates"] = max(
        1, _i(merged["max_candidates"], DEFAULT_CONFIG["max_candidates"]))
    merged["jitter_px"] = max(0.0, _f(merged["jitter_px"], DEFAULT_CONFIG["jitter_px"]))
    prefer = str(merged["prefer"]).lower()
    merged["prefer"] = "above" if prefer in ("above", "top", "up") else "below"
    return merged


# ---------------------------------------------------------------------------
# 显示器与窗口
# ---------------------------------------------------------------------------

def _screen(raw):
    if isinstance(raw, Mapping):
        geom_source = raw.get("rect", raw)
        geom = _rect(geom_source, DEFAULT_WORK_AREA)
        wa_source = (raw.get("work_area") or raw.get("workarea")
                     or raw.get("usable") or geom_source)
        work_area = _rect(wa_source, geom)
        return {
            "id": str(raw.get("id") or raw.get("name") or raw.get("handle")
                      or "primary"),
            "name": str(raw.get("name") or raw.get("id") or "primary"),
            "x": geom["x"], "y": geom["y"], "w": geom["w"], "h": geom["h"],
            "right": geom["right"], "bottom": geom["bottom"],
            "scale": max(0.1, _f(raw.get("scale", raw.get("dpi_scale")), 1.0)),
            "primary": bool(raw.get("primary", False)),
            "active": bool(raw.get("active", raw.get("focused", False))),
            "work_area": work_area,
        }
    if isinstance(raw, (list, tuple)) and len(raw) >= 4:
        geom = _rect(raw, DEFAULT_WORK_AREA)
        return {
            "id": "primary", "name": "primary",
            "x": geom["x"], "y": geom["y"], "w": geom["w"], "h": geom["h"],
            "right": geom["right"], "bottom": geom["bottom"],
            "scale": 1.0, "primary": True, "active": True,
            "work_area": geom,
        }
    return _default_screen()


def _default_screen():
    screen = dict(DEFAULT_SCREEN)
    wa = dict(DEFAULT_WORK_AREA)
    wa["right"] = wa["x"] + wa["w"]
    wa["bottom"] = wa["y"] + wa["h"]
    screen["work_area"] = wa
    screen["right"] = screen["x"] + screen["w"]
    screen["bottom"] = screen["y"] + screen["h"]
    return screen


def _screen_list(value):
    if isinstance(value, Mapping):
        for key in ("screens", "monitors", "displays"):
            items = value.get(key)
            if isinstance(items, (list, tuple)) and items:
                return [_screen(item) for item in items]
        if any(key in value for key in ("rect", "x", "y", "w", "h")):
            return [_screen(value)]
        return []
    if isinstance(value, (list, tuple)):
        return [_screen(item) for item in value if item is not None] or []
    return []


def _point(value):
    """取一个点的 x/y；标量输入视为 x 坐标。"""
    if isinstance(value, Mapping):
        if isinstance(value.get("rect"), Mapping):
            value = value["rect"]
        x_raw = value.get("x", value.get("cx", value.get("left")))
        y_raw = value.get("y", value.get("cy", value.get("top")))
        return _f(x_raw, 0.0), _f(y_raw, 0.0)
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return _f(value[0], 0.0), _f(value[1], 0.0)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _f(value, 0.0), 0.0
    return None


def _active_screen(screens, caret=None):
    """选择候选框应该归属的显示器：光标交点 → 显式活动 → 主屏 → 第一块。"""
    screens = screens or [_default_screen()]
    point = _point(caret)

    if point is not None:
        px, py = point
        for screen in screens:
            if (screen["x"] <= px <= screen["right"]
                    and screen["y"] <= py <= screen["bottom"]):
                return screen, "caret_inside"
        for screen in screens:
            wa = screen["work_area"]
            if (wa["x"] <= px <= wa["right"]
                    and wa["y"] <= py <= wa["bottom"]):
                return screen, "caret_in_work_area"

    for screen in screens:
        if screen["active"]:
            return screen, "active"
    for screen in screens:
        if screen["primary"]:
            return screen, "primary"
    return screens[0], "first"


def _window(raw):
    if isinstance(raw, Mapping):
        geom = _rect(raw.get("rect", raw), DEFAULT_WORK_AREA)
        return {
            "handle": str(raw.get("handle") or raw.get("hwnd") or raw.get("id")
                          or raw.get("title") or "window"),
            "title": str(raw.get("title") or raw.get("name") or ""),
            "z": _i(raw.get("z", raw.get("z_index", raw.get("layer"))), 0),
            "active": bool(raw.get("active", raw.get("focused", False))),
            "focused": bool(raw.get("focused", raw.get("active", False))),
            "rect": geom,
        }
    return dict(DEFAULT_WINDOW)


def _window_list(value):
    if isinstance(value, Mapping):
        for key in ("windows", "stack", "z_order", "zorder", "list"):
            items = value.get(key)
            if isinstance(items, (list, tuple)) and items:
                return [_window(item) for item in items]
        return [_window(value)]
    if isinstance(value, (list, tuple)):
        return [_window(item) for item in value] or [_window(None)]
    return [_window(None)]


def _top_window(windows):
    """置顶窗口：优先当前活动/聚焦窗口，否则取 z 值最高者。"""
    stack = _window_list(windows)
    ranked = list(enumerate(stack))
    active = [(i, w) for i, w in ranked if w["active"] or w["focused"]]
    if active:
        index, top = active[-1]
        reason = "active"
    else:
        index, top = max(ranked, key=lambda item: (item[1]["z"], item[0]))
        reason = "z_order"
    top = dict(top)
    top["index"] = index
    top["stack_size"] = len(stack)
    top["reason"] = reason
    return top


# ---------------------------------------------------------------------------
# 摆位核心
# ---------------------------------------------------------------------------

def _placement(caret, box, screen, config):
    """按光标矩形摆放候选框：默认下方，空间不足时翻转上方，最后做边缘收敛。"""
    cfg = config if config else DEFAULT_CONFIG
    caret = _rect(caret, DEFAULT_CARET)
    box = _box(box, cfg)
    screen = _screen(screen)
    wa = screen["work_area"]

    gap = max(0.0, _f(cfg.get("gap"), 4.0))
    margin = max(0.0, _f(cfg.get("margin"), 8.0))
    bw, bh = box["w"], box["h"]

    left_min = wa["x"] + margin
    right_max = wa["right"] - margin
    top_min = wa["y"] + margin
    bottom_max = wa["bottom"] - margin

    below_y = caret["bottom"] + gap
    above_y = caret["y"] - gap - bh
    fits_below = (below_y + bh) <= bottom_max
    fits_above = above_y >= top_min

    if fits_below:
        y, flipped = below_y, False
    elif fits_above:
        y, flipped = above_y, True
    else:
        room_below = bottom_max - below_y
        room_above = (caret["y"] - gap) - top_min
        if room_above > room_below:
            y, flipped = above_y, True
        else:
            y, flipped = below_y, False

    raw_x, raw_y = caret["x"], y
    x = _clamp(raw_x, left_min, max(left_min, right_max - bw))
    y = _clamp(raw_y, top_min, max(top_min, bottom_max - bh))
    clamped = abs(x - raw_x) > 1e-9 or abs(y - raw_y) > 1e-9

    rect = {
        "x": x, "y": y, "w": bw, "h": bh,
        "right": x + bw, "bottom": y + bh,
    }
    return {
        "rect": rect,
        "anchor": dict(caret),
        "screen": screen,
        "screen_id": screen["id"],
        "flipped": flipped,
        "clamped": clamped,
        "fits_below": fits_below,
        "fits_above": fits_above,
        "gap": gap,
        "margin": margin,
        "caret": caret,
        "box": box,
    }


def _mode(value):
    text = str(value or "zh").strip().lower()
    if text in ("en", "english", "ascii", "latin"):
        return "en"
    return "zh"


def _same_rect(a, b, tolerance=1e-6):
    a, b = _rect(a, DEFAULT_CARET), _rect(b, DEFAULT_CARET)
    return all(abs(a[k] - b[k]) <= tolerance for k in ("x", "y", "w", "h"))


# ---------------------------------------------------------------------------
# 六个核心入口
# ---------------------------------------------------------------------------

def ime_caret_rect(*args, **kwargs):
    """把输入规范成光标矩形（屏幕坐标，单位为逻辑像素）。

    支持 ``{"x","y","w","h"}``、``[x, y, w, h]``、``[x, y]`` 以及带 ``rect``
    包装的对象。未知输入退回默认光标矩形，绝不返回 ``None``。
    """
    payload = _payload(args, kwargs)
    source = payload
    if isinstance(payload, Mapping):
        source = (payload.get("caret") or payload.get("caret_rect")
                  or payload.get("anchor") or payload)
    rect = _rect(source, DEFAULT_CARET)
    raw = source.get("rect", source) if isinstance(source, Mapping) else source
    if isinstance(raw, Mapping):
        raw_w = _f(raw.get("w", raw.get("width")), 1.0)
        raw_h = _f(raw.get("h", raw.get("height")), 1.0)
    elif isinstance(raw, (list, tuple)) and len(raw) >= 4:
        raw_w, raw_h = _f(raw[2], 1.0), _f(raw[3], 1.0)
    else:
        raw_w = raw_h = 1.0
    rect["id"] = str(_mapping(payload).get("id", "caret"))
    rect["valid"] = raw_w > 0 and raw_h > 0
    return rect


def ime_top_window(*args, **kwargs):
    """返回候选框需要压在其上方的置顶窗口，并附带层级与宿主矩形。"""
    payload = _payload(args, kwargs)
    return _top_window(payload)


def ime_anchor_recalc(*args, **kwargs):
    """按当前光标重算锚点；光标、屏幕或中英文模式变化都会推进代数。

    这是修复“切换中英文后跳到上一行”的关键：切换事件不沿用上一帧的
    缓存锚点，而是重新走一遍 ``_placement``。
    """
    payload = _mapping(_payload(args, kwargs))
    previous = _mapping(payload.get("previous"))
    if not previous and isinstance(payload.get("state"), Mapping):
        previous = _mapping(payload["state"])

    config = _config(payload.get("config", payload.get("settings", payload)))
    caret_source = payload.get("caret")
    if caret_source is None:
        caret_source = payload.get("caret_rect")
    if caret_source is None:
        caret_source = payload.get("anchor")
    if caret_source is None:
        caret_source = previous.get("caret")
    caret = _rect(caret_source, DEFAULT_CARET)
    box = _box(payload.get("box", payload.get("candidate_size", payload.get("size"))),
               config)
    screens = _screen_list(payload.get("screens", payload.get("monitors")))
    screen, screen_reason = _active_screen(screens, caret)
    placement = _placement(caret, box, screen, config)

    mode_raw = payload.get("mode")
    if mode_raw is None:
        mode_raw = payload.get("ime_mode")
    if mode_raw is None:
        mode_raw = previous.get("mode")
    mode = _mode(mode_raw)
    previous_mode = previous.get("mode")
    previous_caret = previous.get("caret")
    previous_screen = previous.get("screen_id")

    changed = True
    reason = "initial"
    if previous_mode is not None and _mode(previous_mode) != mode:
        changed, reason = True, "mode_switch"
    elif previous_caret is not None and not _same_rect(previous_caret, caret):
        changed, reason = True, "caret_moved"
    elif previous_screen is not None and str(previous_screen) != placement["screen_id"]:
        changed, reason = True, "screen_changed"
    elif previous:
        changed, reason = False, "unchanged"

    generation = _i(payload.get("generation"),
                    _i(previous.get("generation"), _i(payload.get("revision"), 0)))
    generation = generation + 1 if changed or generation <= 0 else generation

    return {
        "anchor": placement["anchor"],
        "rect": placement["rect"],
        "caret": caret,
        "mode": mode,
        "previous_mode": None if previous_mode is None else _mode(previous_mode),
        "screen": placement["screen_id"],
        "screen_reason": screen_reason,
        "generation": generation,
        "changed": changed,
        "reason": reason,
        "flipped": placement["flipped"],
        "clamped": placement["clamped"],
    }


def ime_active_screen(*args, **kwargs):
    """选择光标所在的活动显示器；候选框不得跨屏漂移。"""
    payload = _payload(args, kwargs)
    caret = None
    screens = None
    if isinstance(payload, Mapping):
        caret = payload.get("caret", payload.get("point", payload.get("anchor")))
        screens = payload.get("screens", payload.get("monitors", payload.get("displays")))
        if screens is None and any(key in payload for key in ("rect", "x", "w")):
            screens = [payload]
    elif isinstance(payload, (list, tuple)):
        screens = payload

    screen_list = _screen_list(screens)
    if not screen_list:
        screen_list = [_default_screen()]
    screen, reason = _active_screen(screen_list, caret)
    result = dict(screen)
    result["reason"] = reason
    result["count"] = len(screen_list)
    return result


def ime_follow_throttle(*args, **kwargs):
    """跟随光标的节流 + 平滑：最小间隔内丢弃事件，命中时向目标插值。

    输入是一串采样点（``{x, y, t}`` 或 ``[x, y]``）。采样时间戳以毫秒计；
    缺少时间戳时按最小间隔等距展开。首帧直接对齐，之后以 ``alpha`` 做
    指数平滑，避免候选框追着光标抖动。
    """
    payload = _payload(args, kwargs)
    samples = _mapping(payload).get("samples", _mapping(payload).get("points"))
    if samples is None and isinstance(payload, (list, tuple)):
        samples = payload
    if not isinstance(samples, (list, tuple)):
        samples = []

    cfg = _config(_mapping(payload).get("config", payload))
    interval = max(1.0, _f(_mapping(payload).get("interval"),
                           cfg["min_interval_ms"]))
    alpha = _clamp(_f(_mapping(payload).get("alpha"), cfg["alpha"]), 0.01, 1.0)

    trail = []
    dropped = 0
    target = None
    position = None
    last_emit = None
    last_t = None

    for index, sample in enumerate(samples):
        point = _sample_point(sample, index, interval)
        if point is None:
            dropped += 1
            continue
        x, y, t = point
        if last_t is not None and t < last_t:
            t = last_t
        last_t = t
        target = (x, y)

        if position is None:
            position = (x, y)
            last_emit = t
            trail.append({"x": x, "y": y, "t": t, "index": index})
            continue

        if last_emit is not None and (t - last_emit) < interval - 1e-9:
            dropped += 1
            continue

        position = (
            position[0] + alpha * (target[0] - position[0]),
            position[1] + alpha * (target[1] - position[1]),
        )
        last_emit = t
        trail.append({"x": position[0], "y": position[1], "t": t, "index": index})

    if position is None:
        position = (0.0, 0.0)

    return {
        "anchor": {"x": position[0], "y": position[1]},
        "target": {"x": target[0], "y": target[1]} if target else None,
        "trail": trail,
        "emitted": len(trail),
        "dropped": dropped,
        "samples": len(samples),
        "interval": interval,
        "alpha": alpha,
        "last_t": last_t,
        "pending": bool(target and position != target and dropped),
    }


def _sample_point(sample, index, interval):
    if isinstance(sample, Mapping):
        caret = sample.get("caret")
        if isinstance(caret, Mapping):
            rect = _rect(caret, DEFAULT_CARET)
            x, y = rect["x"], rect["bottom"]
        else:
            x = _f(sample.get("x", sample.get("cx", sample.get("left"))), 0.0)
            y = _f(sample.get("y", sample.get("cy", sample.get("top"))), 0.0)
        t_raw = sample.get("t", sample.get("timestamp",
                    sample.get("time", sample.get("ts"))))
        t = _f(t_raw, index * interval)
        return x, y, t
    if isinstance(sample, (list, tuple)):
        if len(sample) >= 3:
            return _f(sample[0], 0.0), _f(sample[1], 0.0), _f(sample[2], index * interval)
        if len(sample) == 2:
            return _f(sample[0], 0.0), _f(sample[1], 0.0), index * interval
        return None
    if isinstance(sample, (int, float)) and not isinstance(sample, bool):
        return _f(sample, 0.0), 0.0, index * interval
    return None


def ime_click_hit(*args, **kwargs):
    """用候选框的屏幕坐标做点击命中测试，返回命中的候选下标与局部坐标。"""
    point_raw = None
    box_raw = None
    if len(args) >= 2:
        point_raw, box_raw = args[0], args[1]
    elif len(args) == 1:
        payload = args[0]
        if isinstance(payload, Mapping) and any(
                key in payload for key in ("point", "click", "box", "candidates")):
            point_raw = payload.get("point", payload.get("click", payload))
            box_raw = payload.get("box", payload.get("candidates", payload))
        else:
            point_raw = payload
            box_raw = kwargs.get("box")
    if point_raw is None and "point" in kwargs:
        point_raw = kwargs["point"]
    if box_raw is None:
        box_raw = kwargs.get("box", kwargs.get("candidates"))

    point = _point(point_raw)
    if point is None:
        x = y = 0.0
    else:
        x, y = point

    candidates = _candidate_rects(box_raw)
    for index, rect in enumerate(candidates):
        if (rect["x"] <= x <= rect["right"]
                and rect["y"] <= y <= rect["bottom"]):
            return {
                "hit": True,
                "index": index,
                "count": len(candidates),
                "x": x, "y": y,
                "candidate": rect,
                "local": {"x": x - rect["x"], "y": y - rect["y"]},
            }

    return {
        "hit": False,
        "index": -1,
        "count": len(candidates),
        "x": x, "y": y,
        "candidate": None,
        "local": None,
    }


def _candidate_rects(value):
    if isinstance(value, Mapping):
        items = value.get("candidates", value.get("items", value.get("rows")))
        if isinstance(items, (list, tuple)) and items:
            return [_rect(item, DEFAULT_BOX) for item in items]
        return [_rect(value, DEFAULT_BOX)]
    if isinstance(value, (list, tuple)):
        if len(value) >= 4 and all(
                isinstance(v, (int, float)) and not isinstance(v, bool)
                for v in value[:4]):
            return [_rect(value, DEFAULT_BOX)]
        return [_rect(item, DEFAULT_BOX) for item in value] or [_rect(None, DEFAULT_BOX)]
    return [_rect(None, DEFAULT_BOX)]


# ---------------------------------------------------------------------------
# 管线入口
# ---------------------------------------------------------------------------

def load_imeanchor(*args, **kwargs):
    """读取配置：接受 dict、JSON 字符串或文件路径，缺失时退回默认配置。"""
    source = _payload(args, kwargs)
    loaded = False
    error = None
    raw = {}

    try:
        if isinstance(source, Mapping):
            raw = dict(source)
            loaded = True
        elif isinstance(source, str):
            text = source
            if source.strip().startswith("{"):
                raw = json.loads(source)
            elif source and _looks_like_path(source):
                with open(source, "r", encoding="utf-8") as handle:
                    raw = json.load(handle)
            else:
                raw = {}
            loaded = bool(raw)
        elif isinstance(source, (int, float)) and not isinstance(source, bool):
            loaded = False
    except (OSError, ValueError, TypeError) as exc:
        error = str(exc)
        raw = {}
        loaded = False

    config = _config(raw)
    config["loaded"] = loaded
    config["source"] = "input" if isinstance(source, Mapping) else (
        str(source) if isinstance(source, str) else "default")
    config["error"] = error
    return config


def _looks_like_path(value):
    if len(value) < 3 or "\n" in value:
        return False
    return value.endswith(".json") or "/" in value or "\\" in value


def build_imeanchor(*args, **kwargs):
    """把光标、候选框尺寸、显示器、置顶窗口和配置组装成完整锚点模型。"""
    payload = _mapping(_payload(args, kwargs))
    if not payload and kwargs:
        payload = dict(kwargs)

    config = _config(payload.get("config", payload.get("settings", {})))
    caret = _rect(payload.get("caret", payload.get("caret_rect")), DEFAULT_CARET)
    box = _box(payload.get("box", payload.get("candidate_size")), config)

    screens = _screen_list(payload.get("screens", payload.get("monitors")))
    screen_value = payload.get("screen", payload.get("display"))
    if screen_value is not None:
        screen = _screen(screen_value)
        screen_reason = "explicit"
    else:
        screen, screen_reason = _active_screen(screens, caret)

    windows = _window_list(payload.get("windows", payload.get("window_stack")))
    top_window = _top_window(payload.get("windows", payload.get("top_window")))

    placement = _placement(caret, box, screen, config)
    mode = _mode(payload.get("mode", payload.get("ime_mode")))

    return {
        "caret": caret,
        "anchor": placement["anchor"],
        "box": box,
        "screen": screen,
        "screen_id": placement["screen_id"],
        "screen_reason": screen_reason,
        "top_window": top_window,
        "windows": windows,
        "mode": mode,
        "config": config,
        "placement": placement,
        "rect": placement["rect"],
        "flipped": placement["flipped"],
        "clamped": placement["clamped"],
    }


def render_imeanchor(*args, **kwargs):
    """由锚点模型生成最终可提交给合成器的矩形、层级与可见性。"""
    model = _payload(args, kwargs)
    if not isinstance(model, Mapping) or "caret" not in model:
        model = build_imeanchor(model)

    config = _config(model.get("config"))
    caret = _rect(model.get("caret"), DEFAULT_CARET)
    box = _box(model.get("box"), config)
    screen = _screen(model.get("screen"))
    placement = _placement(caret, box, screen, config)
    host = _window(model.get("top_window"))

    z = host["z"] + _i(config["z_offset"], 1)
    visible = _inside(placement["rect"], screen["rect"] if "rect" in screen else screen)
    return {
        "rect": placement["rect"],
        "anchor": placement["anchor"],
        "z": z,
        "host": host["handle"],
        "host_z": host["z"],
        "screen": placement["screen_id"],
        "mode": _mode(model.get("mode")),
        "visible": visible,
        "flipped": placement["flipped"],
        "clamped": placement["clamped"],
        "fits_below": placement["fits_below"],
        "fits_above": placement["fits_above"],
    }


def _inside(rect, screen):
    wa = screen.get("work_area", screen)
    return (rect["x"] >= wa.get("x", 0) - 1e-6
            and rect["y"] >= wa.get("y", 0) - 1e-6
            and rect["right"] <= wa.get("right", wa.get("x", 0) + wa.get("w", 0)) + 1e-6
            and rect["bottom"] <= wa.get("bottom", wa.get("y", 0) + wa.get("h", 0)) + 1e-6)


def validate_imeanchor(*args, **kwargs):
    """检查摆位不变量：尺寸有效、不越出工作区、层级高于宿主窗口。"""
    model = _payload(args, kwargs)
    if not isinstance(model, Mapping) or "caret" not in model:
        model = build_imeanchor(model)

    render = render_imeanchor(model)
    config = _config(model.get("config"))
    screen = _screen(model.get("screen"))
    caret = _rect(model.get("caret"), DEFAULT_CARET)
    errors = []
    warnings = []
    checks = {}

    rect_ok = all(math.isfinite(render["rect"][key]) for key in ("x", "y", "w", "h"))
    checks["finite_rect"] = rect_ok
    if not rect_ok:
        errors.append("rect_not_finite")
    if render["rect"]["w"] <= 0 or render["rect"]["h"] <= 0:
        checks["positive_size"] = False
        errors.append("rect_non_positive")
    else:
        checks["positive_size"] = True

    inside = _inside(render["rect"], screen)
    checks["inside_work_area"] = inside
    if not inside:
        errors.append("rect_outside_work_area")

    above_host = render["z"] > render["host_z"]
    checks["above_host"] = above_host
    if not above_host:
        errors.append("rect_below_host_z")

    if render["screen"] != screen["id"]:
        checks["screen_match"] = False
        errors.append("screen_mismatch")
    else:
        checks["screen_match"] = True

    if caret["w"] < 1 or caret["h"] < 1:
        warnings.append("caret_degenerate")

    if render["flipped"]:
        warnings.append("flipped_above_caret")
    if render["clamped"]:
        warnings.append("clamped_to_work_area")

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
        "rect": render["rect"],
        "anchor": render["anchor"],
        "screen": render["screen"],
        "z": render["z"],
    }


def metrics_imeanchor(*args, **kwargs):
    """统计渲染、重算、翻转、收敛、节流丢弃与点击命中率。"""
    payload = _payload(args, kwargs)
    events = _events(payload)
    result = {
        "renders": 0, "recalcs": 0, "flips": 0, "clamps": 0,
        "moves": 0, "clicks": 0, "hits": 0, "dropped": 0,
        "mode_switches": 0, "follow_events": 0, "events": len(events),
    }

    if events:
        previous_mode = None
        for event in events:
            kind = _event_kind(event)
            mode = event.get("mode") if isinstance(event, Mapping) else None
            mode_switch = False
            if mode is not None and previous_mode is not None \
                    and _mode(previous_mode) != _mode(mode):
                mode_switch = True
            if mode is not None:
                previous_mode = mode
            elif kind in ("mode", "language", "ime", "switch"):
                mode_switch = True

            if kind in ("render", "show", "commit"):
                result["renders"] += 1
                if isinstance(event, Mapping) and event.get("flipped"):
                    result["flips"] += 1
                if isinstance(event, Mapping) and event.get("clamped"):
                    result["clamps"] += 1
            elif kind in ("recalc", "anchor", "anchor_recalc"):
                result["recalcs"] += 1
            elif kind in ("caret", "move", "selection"):
                result["moves"] += 1
            elif kind in ("follow", "throttle", "sample"):
                result["follow_events"] += 1
                result["dropped"] += _i(_mapping(event).get("dropped"), 0)
            elif kind in ("click", "tap"):
                result["clicks"] += 1
                if isinstance(event, Mapping) and event.get("hit"):
                    result["hits"] += 1

            if mode_switch:
                result["mode_switches"] += 1
                result["recalcs"] += 1
    elif isinstance(payload, Mapping) and "caret" in payload:
        render = render_imeanchor(payload)
        result["renders"] = 1
        result["flips"] = int(bool(render["flipped"]))
        result["clamps"] = int(bool(render["clamped"]))
        throttle = payload.get("throttle")
        if isinstance(throttle, Mapping):
            result["dropped"] = _i(throttle.get("dropped"), 0)
            result["follow_events"] = _i(throttle.get("samples"), 0)

    result["hit_rate"] = round(
        result["hits"] / float(result["clicks"]), 4) if result["clicks"] else 0.0
    result["drop_rate"] = round(
        result["dropped"] / float(result["follow_events"]), 4,
    ) if result["follow_events"] else 0.0
    return result


def _events(payload):
    if isinstance(payload, (list, tuple)):
        return list(payload)
    if isinstance(payload, Mapping):
        for key in ("events", "log", "records", "trace", "history"):
            value = payload.get(key)
            if isinstance(value, (list, tuple)):
                return list(value)
    return []


def _event_kind(event):
    if isinstance(event, Mapping):
        raw = event.get("type", event.get("kind", event.get("event", "")))
    else:
        raw = event
    return str(raw).strip().lower()


def audit_imeanchor(*args, **kwargs):
    """审计事件序列，找出“左上角 / 被遮挡 / 跨屏 / 抖动 / 点不中”五类缺陷。"""
    payload = _payload(args, kwargs)
    events = _events(payload)
    findings = []
    checked = 0

    for index, event in enumerate(events):
        if not isinstance(event, Mapping):
            continue
        checked += 1
        kind = _event_kind(event)
        render = _mapping(event.get("render")) or event
        rect = render.get("rect", _mapping(render.get("placement")).get("rect"))
        caret = _mapping(event.get("caret"))
        screen_id = event.get("screen")
        z = _f(render.get("z", event.get("z")), None)
        host_z = _f(render.get("host_z", event.get("host_z")), None)
        if isinstance(rect, Mapping):
            rect = _rect(rect)
        else:
            rect = None

        if rect is not None and caret:
            caret_rect = _rect(caret)
            if (rect["x"] <= 0.0 and rect["y"] <= 0.0
                    and caret_rect["x"] > 0.0 and caret_rect["y"] > 0.0):
                findings.append({
                    "code": "candidate_at_origin",
                    "severity": "error",
                    "event": index,
                    "detail": "候选框落在屏幕原点而非光标矩形",
                })

        if z is not None and host_z is not None and z <= host_z:
            findings.append({
                "code": "occluded_by_host",
                "severity": "error",
                "event": index,
                "detail": "候选框层级不高于宿主置顶窗口",
            })

        if screen_id is not None and event.get("caret_screen") is not None:
            if str(screen_id) != str(event["caret_screen"]):
                findings.append({
                    "code": "wrong_screen",
                    "severity": "error",
                    "event": index,
                    "detail": "候选框出现在非光标所在显示器",
                })

        if kind in ("click", "tap") and rect is not None:
            hit = bool(event.get("hit", False))
            x = _f(event.get("x"), None)
            y = _f(event.get("y"), None)
            if x is not None and y is not None and not hit \
                    and rect["x"] <= x <= rect["right"] \
                    and rect["y"] <= y <= rect["bottom"]:
                findings.append({
                    "code": "click_miss",
                    "severity": "error",
                    "event": index,
                    "detail": "点击坐标落在候选框内却未命中",
                })

    caret_samples = [
        event for event in events
        if isinstance(event, Mapping) and _event_kind(event) in ("caret", "move")
    ]
    previous = None
    jitter = 0
    for event in caret_samples:
        caret = _rect(event.get("caret", event.get("rect")), DEFAULT_CARET)
        t = _f(event.get("t", event.get("timestamp")), None)
        if previous is not None:
            px, py, pt = previous
            if pt is not None and t is not None:
                dt = abs(t - pt)
                distance = math.hypot(caret["x"] - px, caret["y"] - py)
                if dt < _f(event.get("min_interval_ms"), 16.0) and distance > 0 \
                        and distance <= _f(event.get("jitter_px"), 1.0):
                    jitter += 1
        else:
            previous = (caret["x"], caret["y"], t)
            continue
        previous = (caret["x"], caret["y"], t)
    if jitter:
        findings.append({
            "code": "jitter_unthrottled",
            "severity": "warning",
            "event": None,
            "detail": "最小间隔内出现微小位移，跟随未节流",
        })

    errors = [item for item in findings if item["severity"] == "error"]
    return {
        "ok": not errors,
        "findings": findings,
        "errors": len(errors),
        "checked": checked,
        "events": len(events),
    }


def fallback_imeanchor(*args, **kwargs):
    """兜底摆位：无论如何都返回一个可见、在工作区内且高于宿主的矩形。"""
    payload = _payload(args, kwargs)
    model = payload if isinstance(payload, Mapping) and "caret" in payload \
        else build_imeanchor(payload)

    config = _config(model.get("config"))
    caret = _rect(model.get("caret"), DEFAULT_CARET)
    box = _box(model.get("box"), config)
    screen = _screen(model.get("screen"))
    placement = _placement(caret, box, screen, config)
    host = _window(model.get("top_window"))

    rect = placement["rect"]
    if screen["w"] <= 1.0 and screen["h"] <= 1.0:
        screen = _default_screen()
        placement = _placement(caret, box, screen, config)
        rect = placement["rect"]
        reason = "default_screen"
    elif not _inside(rect, screen):
        wa = screen["work_area"]
        rect = _placement(caret, box, screen, config)["rect"]
        rect["x"] = _clamp(rect["x"], wa["x"], max(wa["x"], wa["right"] - rect["w"]))
        rect["y"] = _clamp(rect["y"], wa["y"], max(wa["y"], wa["bottom"] - rect["h"]))
        rect["right"] = rect["x"] + rect["w"]
        rect["bottom"] = rect["y"] + rect["h"]
        reason = "clamp_work_area"
    elif placement["clamped"]:
        reason = "clamped"
    else:
        reason = "ok"

    return {
        "rect": rect,
        "anchor": dict(caret),
        "z": host["z"] + _i(config["z_offset"], 1),
        "screen": screen["id"],
        "visible": True,
        "reason": reason,
        "fallback": reason != "ok",
    }


def _normalize_for_hash(value):
    if isinstance(value, Mapping):
        return {str(key): _normalize_for_hash(val)
                for key, val in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize_for_hash(item) for item in value]
    if isinstance(value, bool) or isinstance(value, str) or value is None:
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        if value == 0.0:
            return 0.0
        return round(value, 9)
    return str(value)


def determinism_imeanchor(*args, **kwargs):
    """对模型做规范化序列化并给出稳定哈希，用于比对两次摆位是否一致。"""
    payload = _payload(args, kwargs)
    if isinstance(payload, Mapping) and "caret" in payload and "rect" in payload:
        model = payload
    else:
        model = build_imeanchor(payload)
    canonical = json.dumps(
        _normalize_for_hash(model),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "hash": digest,
        "canonical": canonical,
        "stable": True,
        "rect": _mapping(model.get("rect")),
    }


def replay_imeanchor(*args, **kwargs):
    """按确定性顺序重放事件流：焦点、模式、光标、屏幕、点击、渲染。"""
    payload = _payload(args, kwargs)
    events = _events(payload)

    config = _config(_mapping(payload).get("config", payload))
    caret = _rect(_mapping(payload).get("caret"), DEFAULT_CARET)
    box = _box(_mapping(payload).get("box"), config)
    mode = _mode(_mapping(payload).get("mode"))
    generation = 0
    screens = _screen_list(_mapping(payload).get("screens"))
    screen, _ = _active_screen(screens, caret)
    top_window = _top_window(_mapping(payload).get("top_window"))
    render_state = None
    steps = []

    for index, event in enumerate(events):
        kind = _event_kind(event)
        data = _mapping(event)
        changed = False
        note = "noop"

        if kind in ("focus", "window", "focus_window"):
            top_window = _top_window(
                data.get("windows", data.get("window", event)))
            note = "top_window"
        elif kind in ("mode", "language", "ime", "switch"):
            new_mode = _mode(data.get("mode", data.get("value", data.get("to"))))
            if new_mode != mode:
                mode = new_mode
                generation += 1
                changed = True
                note = "mode_switch"
        elif kind in ("caret", "move", "selection"):
            new_caret = _rect(data.get("caret", data.get("rect", event)), caret)
            if not _same_rect(new_caret, caret):
                caret = new_caret
                changed = True
                note = "caret_moved"
        elif kind in ("screen", "display", "monitor"):
            candidate_screens = _screen_list(
                data.get("screens", data.get("monitors", event)))
            if candidate_screens:
                screens = candidate_screens
                screen, _ = _active_screen(screens, caret)
                note = "screen"
        elif kind in ("config", "settings"):
            config = _config(data)
            note = "config"
        elif kind in ("follow", "throttle", "samples"):
            throttle = ime_follow_throttle(data)
            caret = _rect({"x": throttle["anchor"]["x"], "y": throttle["anchor"]["y"],
                           "w": caret["w"], "h": caret["h"]}, caret)
            note = "follow"

        placement = _placement(caret, box, screen, config)
        if kind in ("render", "show", "commit", "click", "tap"):
            render_state = {
                "rect": placement["rect"],
                "z": top_window["z"] + _i(config["z_offset"], 1),
                "flipped": placement["flipped"],
                "clamped": placement["clamped"],
                "screen": placement["screen_id"],
            }
            note = "render"
        if kind in ("click", "tap"):
            point = _point(data.get("point", data.get("click", event)))
            if point is not None:
                candidate = _candidate_rects(render_state["rect"] if render_state else
                                             placement["rect"])
                hit = ime_click_hit(point, candidate)
                render_state = dict(render_state or {})
                render_state["hit"] = hit["hit"]
                render_state["hit_index"] = hit["index"]
            note = "click"

        steps.append({
            "index": index,
            "type": kind,
            "note": note,
            "generation": generation,
            "changed": changed,
            "mode": mode,
            "screen": placement["screen_id"],
            "rect": dict(placement["rect"]),
        })

    final = render_state or {
        "rect": _placement(caret, box, screen, config)["rect"],
        "z": top_window["z"] + _i(config["z_offset"], 1),
        "flipped": False,
        "clamped": False,
        "screen": screen["id"],
    }
    return {
        "final": final,
        "state": {
            "caret": caret,
            "mode": mode,
            "generation": generation,
            "screen": screen["id"],
            "top_window": top_window,
        },
        "steps": steps,
        "events": len(events),
        "deterministic": True,
    }
