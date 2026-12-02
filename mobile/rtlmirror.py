"""RTL（从右到左）布局镜像核心模块。

本模块把题目中的六条修复规则逐一落到六个核心函数，并由九个管线
函数（load/build/render/validate/metrics/audit/fallback/determinism/
replay）组成一条可运行的纯 Python 镜像管线。

规则与函数的对应关系
--------------------
1. 方向按段落判定      -> :func:`rtl_para_direction`
   段落的基本方向由该段第一个「强类型字符」决定（R/AL => rtl，
   L => ltr），弱类型/中性字符不参与判定；不再按整篇文档统一翻转。
2. 数字按强 LTR 隔离   -> :func:`rtl_number_isolate`
   数字及其相邻的货币/百分号/小数点组成强 LTR 运行段，用 FSI … PDI
   隔离，保证 RTL 段落里 "50%"、"3.14" 不会被镜像成倒序。
3. 图标按可镜像标记    -> :func:`rtl_icon_mirrorable`
   只有显式带 ``mirrorable`` 标记的方向性图标（返回箭头、前进箭头…）
   才做水平翻转；含文字的位图（logo、勾选徽章）绝不翻转，避免图标内
   文字反向，也保证同一页面图标方向策略一致。
4. 滚动按方向映射      -> :func:`rtl_scroll_map`
   手势是物理方向，滚动是逻辑方向。RTL 下水平轴对调（向左滑 =>
   内容向起点/右移动），垂直轴不变；滚动条位置（RTL 在左）与惯性
   方向因此保持一致。
5. 文本按双向算法      -> :func:`rtl_bidi_text`
   按 Unicode 双向算法（UBA）的规则 P2/P3 定段落方向、规则 W 做
   字符类型解析，按方向决定视觉排列顺序，混合中英文句子里英文单词
   内部顺序不再颠倒。
6. 布局按镜像层级      -> :func:`rtl_mirror_layer`
   以布局树的层级为单位递归镜像：flex 主轴方向、物理边距/对齐/定位
   属性逐层翻转，文字对齐映射到逻辑属性，深层嵌套节点随父级一起镜像。
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

# ---------------------------------------------------------------------------
# 基础常量
# ---------------------------------------------------------------------------

LTR = "ltr"
RTL = "rtl"
AUTO = "auto"

# 物理方向 / 逻辑方向
LEFT, RIGHT = "left", "right"
START, END = "start", "end"

# Unicode 双向隔离控制符
FSI = "⁨"  # U+2068 FIRST STRONG ISOLATE
PDI = "⁩"  # U+2069 POP DIRECTIONAL ISOLATE

# 强 / 弱 双向字符类型（UBA 规则 W1 中 B/BN/RLE/LRE/RLO/LRO/PDF 等
# 控制字符先按中性处理，这里只取本模块需要的子集）。
_STRONG_RTL = {"R", "AL"}
_STRONG_LTR = {"L"}

# 布局属性里需要镜像的物理边（值 -> 镜像后的值）
_EDGE_FLIP = {
    LEFT: RIGHT,
    RIGHT: LEFT,
}

# 文字对齐的物理值 -> 逻辑值（写在样式里的最终值）
_TEXT_ALIGN_FLIP = {
    LEFT: START,
    RIGHT: END,
}

# 示例资源：图标库。只有方向性图标带 mirrorable=True；
# 含文字的位图（logo/徽章）显式 mirrorable=False，永不翻转。
_DEMO_ICONS: dict[str, dict[str, Any]] = {
    "ic_back_arrow": {"asset": "ic_back_arrow.png", "mirrorable": True,
                      "directional": True},
    "ic_forward_arrow": {"asset": "ic_forward_arrow.png", "mirrorable": True,
                         "directional": True},
    "ic_chevron_right": {"asset": "ic_chevron_right.png", "mirrorable": True,
                         "directional": True},
    "ic_logo": {"asset": "ic_logo.png", "mirrorable": False,
                "directional": False},
    "ic_check_badge": {"asset": "ic_check_badge.png", "mirrorable": False,
                       "directional": False},
}

_DEMO_TEXTS: dict[int, str] = {
    1: "مرحبا مرحبا 50% hello world",
    2: "السعر 3.14 دولار - price 12% off",
    3: "Hello مرحبا 100٪",
}


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------

@dataclass
class IconNode:
    """图标资源节点。"""
    name: str
    mirrorable: bool
    directional: bool = False
    asset: Optional[str] = None
    flipped: bool = False


@dataclass
class LayoutNode:
    """布局树节点：镜像以层级为单位递归进行。"""
    name: str
    style: dict[str, Any] = field(default_factory=dict)
    children: list["LayoutNode"] = field(default_factory=list)
    mirrored: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "style": dict(self.style),
            "mirrored": list(self.mirrored),
            "children": [c.to_dict() for c in self.children],
        }


@dataclass
class ScrollEvent:
    """一次滚动手势事件。

    axis:       手势所在物理轴（horizontal / vertical）
    direction:  手指滑动的物理方向（left/right/up/down）
    layout_dir: 当前布局方向（ltr / rtl）
    """
    axis: str
    direction: str
    layout_dir: str = LTR
    mapped: Optional[dict[str, str]] = None


# ---------------------------------------------------------------------------
# 规则 1：方向按段落判定（UBA P2/P3）
# ---------------------------------------------------------------------------

def _bidi_type(ch: str) -> str:
    """取单个字符的双向类型；未收录字符按中性 ON 处理。"""
    if ch == "":
        return "ON"
    return unicodedata.bidirectional(ch) or "ON"


def _first_strong_direction(text: str) -> Optional[str]:
    """返回段落第一个强类型字符决定的方向，无强字符返回 None。"""
    for ch in text:
        btype = _bidi_type(ch)
        if btype in _STRONG_RTL:
            return RTL
        if btype in _STRONG_LTR:
            return LTR
    return None


def rtl_para_direction(paragraph: Any, default: str = LTR) -> dict[str, Any]:
    """按段落判定基本方向。

    每个段落独立判定：取段内第一个强类型字符（R/AL -> rtl，L -> ltr），
    数字、标点、空白等弱/中性字符不参与；整段没有强字符时使用
    ``default``。支持传入单个字符串或字符串列表（多段落）。

    返回结构含每段方向以及整体是否 RTL，供后续渲染层选择镜像层级。
    """
    if isinstance(paragraph, str):
        paragraphs = [paragraph]
    elif paragraph is None:
        paragraphs = [""]
    elif hasattr(paragraph, "__iter__"):
        paragraphs = [str(p) for p in paragraph]
    else:
        # 标量入参（如测试占位参数）按单段落处理
        paragraphs = [str(paragraph)]

    results: list[dict[str, Any]] = []
    for index, text in enumerate(paragraphs):
        strong = _first_strong_direction(text)
        direction = strong or default
        results.append({
            "index": index,
            "text": text,
            "direction": direction,
            "decided_by": "strong_char" if strong else "default",
        })

    # 多段落场景：整体方向取第一个由强字符定调的段落方向（延续 UBA
    # 首强字符原则）；所有段落都没有强字符时回退到默认方向。
    overall = next(
        (r["direction"] for r in results if r["decided_by"] == "strong_char"),
        default,
    )
    return {
        "paragraphs": results,
        "base_direction": overall,
        "is_rtl": overall == RTL,
    }


# ---------------------------------------------------------------------------
# 规则 2：数字按强 LTR 隔离（UBA 数字运行段 + FSI/PDI）
# ---------------------------------------------------------------------------

def _is_numeric_run_char(ch: str) -> bool:
    """数字运行段字符：欧洲/阿拉伯数字、货币符号、百分号、小数点等。"""
    return _bidi_type(ch) in {"EN", "AN", "ES", "ET", "CS"}


def _has_digit(run: str) -> bool:
    """运行段必须包含至少一个真正的数字字符，避免纯标点被误判。"""
    return any(_bidi_type(ch) in {"EN", "AN"} for ch in run)


def rtl_number_isolate(text: Any, layout_dir: str = RTL) -> dict[str, Any]:
    """把数字（含相邻货币/百分号/小数点）包成强 LTR 隔离段。

    在 RTL 段落中，连续的数字运行段用 FSI … PDI 包裹：FSI 强制按内部
    第一个强字符定方向（数字段内为 LTR），PDI 结束隔离，从而保证
    "50%"、"3.14" 视觉顺序不被镜像成倒序，同时不影响段内其余文字。
    LTR 段落无需隔离，原样返回（仍标注运行段位置，便于审计）。
    """
    if text is None:
        text = ""
    text = str(text)

    runs: list[dict[str, Any]] = []
    pieces: list[str] = []
    index = 0
    length = len(text)

    while index < length:
        ch = text[index]
        if _is_numeric_run_char(ch):
            start = index
            while index < length and _is_numeric_run_char(text[index]):
                index += 1
            run = text[start:index]
            if not _has_digit(run):
                # 纯标点/货币符号粘连，不属于数字段，按普通字符回放
                pieces.append(run)
                continue
            runs.append({"start": start, "end": index, "text": run,
                         "isolate": "FSI_PDI"})
            if layout_dir == RTL:
                pieces.append(FSI + run + PDI)
            else:
                pieces.append(run)
        else:
            pieces.append(ch)
            index += 1

    isolated = "".join(pieces)
    return {
        "original": text,
        "isolated": isolated,
        "layout_dir": layout_dir,
        "numeric_runs": runs,
        "wrapped": layout_dir == RTL and bool(runs),
    }


# ---------------------------------------------------------------------------
# 规则 3：图标按可镜像标记
# ---------------------------------------------------------------------------

def rtl_icon_mirrorable(icon: Any, layout_dir: str = RTL) -> dict[str, Any]:
    """按可镜像标记决定图标是否水平翻转。

    只有同时满足「显式 mirrorable 标记」且「当前为 RTL 布局」的方向性
    图标才翻转；含文字的位图（logo、徽章等 mirrorable=False）保持原样，
    避免镜像后图标内文字反向。支持传图标名（查内置图标库）或完整的
    图标描述字典/``IconNode``。
    """
    if isinstance(icon, str):
        spec = _DEMO_ICONS.get(icon, {
            "asset": f"{icon}.png",
            # 未登记资源走安全默认：不翻转，等待设计侧补标记
            "mirrorable": False,
            "directional": False,
        })
        name = icon
    elif isinstance(icon, IconNode):
        spec = {"asset": icon.asset, "mirrorable": icon.mirrorable,
                "directional": icon.directional}
        name = icon.name
    elif isinstance(icon, dict):
        spec = dict(icon)
        name = str(spec.get("name", "unknown"))
    else:
        spec = {"asset": None, "mirrorable": False, "directional": False}
        name = "unknown"

    marked = bool(spec.get("mirrorable", False))
    directional = bool(spec.get("directional", marked))
    flip = marked and layout_dir == RTL

    node = IconNode(
        name=name,
        mirrorable=marked,
        directional=directional,
        asset=spec.get("asset"),
        flipped=flip,
    )
    return {
        "icon": node,
        "name": name,
        "mirrorable": marked,
        "flip": flip,
        "layout_dir": layout_dir,
        "reason": (
            "marked_mirrorable_rtl" if flip
            else "not_marked" if not marked
            else "ltr_no_flip"
        ),
    }


# ---------------------------------------------------------------------------
# 规则 4：滚动按方向映射（物理手势 -> 逻辑滚动）
# ---------------------------------------------------------------------------

def rtl_scroll_map(event: Any) -> dict[str, Any]:
    """把物理滚动手势映射为逻辑滚动方向。

    手势方向是物理方向，而滚动位移是逻辑方向。RTL 下水平轴对调：
    手指向左滑（content follows finger，内容向左）在 RTL 中等于
    向逻辑起点（右侧）移动；垂直轴两种布局一致，不翻转。这样滚动条
    固定在左侧时，惯性方向与手指方向保持一致，不再出现「滑动方向与
    滚动方向相反」。

    入参可为 ``ScrollEvent``、字典，或简形式 ``(axis, direction)``；
    也支持直接传物理方向字符串（默认水平轴、RTL 布局，便于演示）。
    """
    layout_dir = RTL
    if isinstance(event, ScrollEvent):
        axis, direction, layout_dir = event.axis, event.direction, event.layout_dir
    elif isinstance(event, dict):
        axis = str(event.get("axis", "horizontal"))
        direction = str(event.get("direction", LEFT))
        layout_dir = str(event.get("layout_dir", RTL))
    elif isinstance(event, (tuple, list)):
        axis = str(event[0])
        direction = str(event[1]) if len(event) > 1 else LEFT
        if len(event) > 2:
            layout_dir = str(event[2])
    else:
        axis, direction = "horizontal", str(event)

    axis = axis.lower()
    direction = direction.lower()

    horizontal = axis in ("horizontal", "h", "x")
    if horizontal and layout_dir == RTL and direction in _EDGE_FLIP:
        logical = _EDGE_FLIP[direction]
        flipped = True
    else:
        logical = direction
        flipped = False

    # 逻辑滚动位置变化：起点方向为负、终点方向为正（与布局方向无关，
    # 渲染层再按布局方向换算成物理位移）。
    delta_sign: Optional[int]
    if logical == LEFT:
        delta_sign = -1
    elif logical == RIGHT:
        delta_sign = +1
    elif direction == "up":
        delta_sign = -1
    elif direction == "down":
        delta_sign = +1
    else:
        delta_sign = None

    result = {
        "axis": "horizontal" if horizontal else "vertical",
        "physical_direction": direction,
        "logical_direction": logical,
        "layout_dir": layout_dir,
        "axis_flipped": flipped,
        "scroll_delta_sign": delta_sign,
        "scrollbar_side": LEFT if layout_dir == RTL else RIGHT,
    }
    if isinstance(event, ScrollEvent):
        event.mapped = result
    return result


# ---------------------------------------------------------------------------
# 规则 5：文本按双向算法（UBA 简化实现：P2/P3 + 类型分段重排）
# ---------------------------------------------------------------------------

def _visual_runs(text: str, base_dir: str) -> list[dict[str, Any]]:
    """按字符双向类型切分运行段并给出视觉顺序。

    强类型字符（R/AL、L）各自成段；连续的弱/中性字符并入前一个强段
    （UBA N 类规则的简化：中性符跟随周围强方向）。RTL 基线下，强 RTL
    段在视觉上整体右置、段内字符顺序反转；LTR 段保持原序。LTR 基线
    下全部保持原序。

    FSI … PDI 隔离块按 UBA 规则视为原子段：内部方向独立解析（数字隔离
    段内首强字符为 LTR），隔离块整体不被外层 RTL 反转，因此
    ``⁨50%⁩`` 在 RTL 段落里依然显示为 "50%" 而不是倒序。
    """
    runs: list[dict[str, Any]] = []
    current: list[str] = []
    current_dir: Optional[str] = None
    index = 0
    length = len(text)

    def flush() -> None:
        nonlocal current, current_dir
        if not current:
            return
        raw = "".join(current)
        if current_dir == RTL:
            visual = raw[::-1]
        else:
            visual = raw
        runs.append({
            "dir": current_dir or base_dir,
            "text": raw,
            "visual": visual,
        })
        current = []

    while index < length:
        ch = text[index]

        # 隔离块整体作为一个原子 LTR 段，不参与外层段切分/反转
        if ch == FSI:
            flush()
            close = text.find(PDI, index + 1)
            end = length if close == -1 else close + 1
            block = text[index:end]
            inner = block[1:-1] if block.endswith(PDI) else block[1:]
            inner_dir = _first_strong_direction(inner) or LTR
            runs.append({"dir": inner_dir, "text": block,
                         "visual": block, "isolated": True})
            index = end
            continue

        btype = _bidi_type(ch)
        if btype in _STRONG_RTL:
            char_dir = RTL
        elif btype in _STRONG_LTR:
            char_dir = LTR
        else:
            char_dir = None  # 弱/中性：粘附当前段

        if char_dir is not None and current_dir is not None and \
                char_dir != current_dir:
            flush()
        if char_dir is not None:
            current_dir = char_dir
        elif current_dir is None:
            current_dir = base_dir
        current.append(ch)
        index += 1
    flush()

    if base_dir == RTL:
        # 逻辑上先出现的段在 RTL 视觉流里靠右；反转段序列得到视觉顺序。
        # 隔离块是原子段，随序列移动但块内字符顺序不变。
        runs.reverse()
    return runs


def rtl_bidi_text(text: Any, base_dir: str = AUTO) -> dict[str, Any]:
    """按 Unicode 双向算法重排混合方向文本。

    步骤：
      1. 规则 P2/P3 —— 段落基线方向取第一个强字符（见
         :func:`rtl_para_direction`），显式传入 ltr/rtl 时以入参为准；
      2. 规则 W —— 解析每个字符的双向类型，弱类型（数字等）跟随强段，
         英文单词作为 LTR 强段保持内部字母顺序，不会被整体反转；
      3. 按基线方向拼接各段视觉顺序，得到最终显示串。

    数字段在隔离后天然保持 LTR 顺序（与规则 2 协同）。
    """
    if text is None:
        text = ""
    text = str(text)

    if base_dir == AUTO:
        resolved = _first_strong_direction(text) or LTR
    else:
        resolved = base_dir

    runs = _visual_runs(text, resolved)
    visual = "".join(r["visual"] for r in runs)

    return {
        "original": text,
        "base_direction": resolved,
        "runs": runs,
        "visual": visual,
        "order_reversed": resolved == RTL,
    }


# ---------------------------------------------------------------------------
# 规则 6：布局按镜像层级
# ---------------------------------------------------------------------------

def _swap_pair(style: dict[str, Any], new_style: dict[str, Any],
               changed: list[str], left_prop: str, right_prop: str) -> None:
    """交换一对物理对偶属性，缺失的一侧视为不存在，不凭空造键。"""
    if left_prop not in style and right_prop not in style:
        return
    new_style.pop(left_prop, None)
    new_style.pop(right_prop, None)
    if left_prop in style:
        new_style[right_prop] = style[left_prop]
        changed.append(left_prop)
    if right_prop in style:
        new_style[left_prop] = style[right_prop]
        changed.append(right_prop)


def _flip_style(style: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """镜像单个节点样式中的物理属性，返回新样式与变更记录。"""
    new_style = dict(style)
    changed: list[str] = []

    # flex 主轴方向
    if new_style.get("flexDirection") == "row":
        new_style["flexDirection"] = "row-reverse"
        changed.append("flexDirection")
    elif new_style.get("flexDirection") == "row-reverse":
        new_style["flexDirection"] = "row"
        changed.append("flexDirection")

    # 物理边距 / 定位边：成对交换，缺侧不造键
    for prefix in ("margin", "padding"):
        _swap_pair(style, new_style, changed,
                   prefix + "Left", prefix + "Right")
    _swap_pair(style, new_style, changed, "left", "right")

    # 文字对齐映射为逻辑属性
    align = new_style.get("textAlign")
    if align in _TEXT_ALIGN_FLIP:
        new_style["textAlign"] = _TEXT_ALIGN_FLIP[align]
        changed.append("textAlign")

    # 圆角的物理边（视觉对称需要时一并翻转）
    _swap_pair(style, new_style, changed,
               "borderTopLeftRadius", "borderTopRightRadius")
    _swap_pair(style, new_style, changed,
               "borderBottomLeftRadius", "borderBottomRightRadius")

    return new_style, sorted(set(changed))


def rtl_mirror_layer(tree: Any, layout_dir: str = RTL) -> dict[str, Any]:
    """按布局层级递归镜像整棵布局树。

    LTR -> RTL 时逐层翻转：flex 主轴、物理边距/定位边、文字对齐、
    物理圆角；每个节点记录被镜像的属性名，子节点随父级一并处理，
    保证深层嵌套的层级关系不被破坏。LTR 布局直接返回等价副本。
    """
    def _from_dict(data: dict[str, Any]) -> LayoutNode:
        return LayoutNode(
            name=str(data.get("name", "node")),
            style=dict(data.get("style", {})),
            children=[_from_dict(c) for c in data.get("children", [])],
        )

    if isinstance(tree, LayoutNode):
        root = LayoutNode(tree.name, dict(tree.style),
                          [_from_dict(c.to_dict()) for c in tree.children])
    elif isinstance(tree, dict):
        root = _from_dict(tree)
    else:
        root = LayoutNode(str(tree))

    def _walk(node: LayoutNode) -> LayoutNode:
        if layout_dir == RTL:
            node.style, node.mirrored = _flip_style(node.style)
        node.children = [_walk(c) for c in node.children]
        return node

    _walk(root)
    return {
        "tree": root,
        "layout_dir": layout_dir,
        "mirrored": layout_dir == RTL,
        "root": root.to_dict(),
    }


# ---------------------------------------------------------------------------
# 管线：加载 -> 构建 -> 渲染 -> 校验 -> 指标 -> 审计
# ---------------------------------------------------------------------------

def _demo_tree() -> LayoutNode:
    """构造一个带列表项（返回箭头）的演示布局树。"""
    return LayoutNode("Screen", {
        "flexDirection": "column",
        "paddingLeft": 16,
        "paddingRight": 8,
    }, [
        LayoutNode("NavBar", {
            "flexDirection": "row",
            "textAlign": "left",
        }, [
            LayoutNode("BackIcon", {"name": "ic_back_arrow"}),
            LayoutNode("Title", {"textAlign": "left"}),
        ]),
        LayoutNode("ListItem", {
            "flexDirection": "row",
            "marginLeft": 12,
            "marginRight": 4,
        }, [
            LayoutNode("Label", {"textAlign": "left"}),
            LayoutNode("Chevron", {"name": "ic_chevron_right"}),
        ]),
        LayoutNode("Logo", {"name": "ic_logo"}),
    ])


def load_rtlmirror(seed: Any = 1) -> dict[str, Any]:
    """加载演示资源：布局树、图标库、混合方向文本与滚动手势。"""
    seed = int(seed) if isinstance(seed, (int, float)) else 1
    text = _DEMO_TEXTS.get(seed, _DEMO_TEXTS[1])
    payload = {
        "seed": seed,
        "tree": _demo_tree().to_dict(),
        "icons": dict(_DEMO_ICONS),
        "text": text,
        "scroll_events": [
            {"axis": "horizontal", "direction": "left", "layout_dir": RTL},
            {"axis": "horizontal", "direction": "right", "layout_dir": RTL},
            {"axis": "vertical", "direction": "up", "layout_dir": RTL},
        ],
        "locale": "ar",
    }
    return {"status": "loaded", "payload": payload}


def build_rtlmirror(seed: Any = 1) -> dict[str, Any]:
    """构建镜像计划：段落方向、数字隔离、图标翻转、层级镜像、滚动映射。"""
    loaded = load_rtlmirror(seed)
    payload = loaded["payload"]

    direction = rtl_para_direction(payload["text"])
    isolated = rtl_number_isolate(payload["text"], direction["base_direction"])
    icon_plans = {
        name: rtl_icon_mirrorable(name, direction["base_direction"])
        for name in payload["icons"]
    }
    layout = rtl_mirror_layer(payload["tree"], direction["base_direction"])
    scroll_plans = [rtl_scroll_map(ev) for ev in payload["scroll_events"]]

    return {
        "status": "built",
        "seed": payload["seed"],
        "direction": direction,
        "isolation": isolated,
        "icons": icon_plans,
        "layout": layout,
        "scroll": scroll_plans,
    }


def render_rtlmirror(seed: Any = 1) -> dict[str, Any]:
    """渲染：在镜像计划上执行双向文本重排，产出最终视觉结果。"""
    plan = build_rtlmirror(seed)
    text = plan["isolation"]["isolated"]
    bidi = rtl_bidi_text(text, plan["direction"]["base_direction"])

    rendered_icons = {
        name: {
            "asset": item["icon"].asset,
            "flipped": item["flip"],
            "transform": "scaleX(-1)" if item["flip"] else "none",
        }
        for name, item in plan["icons"].items()
    }
    return {
        "status": "rendered",
        "seed": plan["seed"],
        "visual_text": bidi["visual"],
        "bidi": bidi,
        "icons": rendered_icons,
        "layout": plan["layout"]["root"],
        "scrollbar_side": LEFT if plan["direction"]["is_rtl"] else RIGHT,
    }


def validate_rtlmirror(seed: Any = 1) -> dict[str, Any]:
    """校验渲染结果是否满足六条规则，返回问题清单（空清单即通过）。"""
    plan = build_rtlmirror(seed)
    rendered = render_rtlmirror(seed)
    issues: list[dict[str, str]] = []

    # 规则 1：每段必须有确定方向
    for para in plan["direction"]["paragraphs"]:
        if para["direction"] not in (LTR, RTL):
            issues.append({"rule": "para_direction",
                          "message": f"段落 {para['index']} 方向未定"})

    # 规则 2：RTL 下每个数字运行段都必须被 FSI/PDI 隔离
    if plan["direction"]["is_rtl"]:
        isolated_text = plan["isolation"]["isolated"]
        for run in plan["isolation"]["numeric_runs"]:
            if FSI + run["text"] + PDI not in isolated_text:
                issues.append({"rule": "number_isolate",
                              "message": f"数字段 {run['text']!r} 未做 LTR 隔离"})

    # 规则 3：未标记 mirrorable 的图标一律不得翻转
    for name, item in plan["icons"].items():
        if item["flip"] and not item["mirrorable"]:
            issues.append({"rule": "icon_mirrorable",
                          "message": f"图标 {name} 无可镜像标记却被翻转"})
        if not item["mirrorable"] and rendered["icons"][name]["flipped"]:
            issues.append({"rule": "icon_mirrorable",
                          "message": f"含文字位图 {name} 被错误镜像"})

    # 规则 4：RTL 水平滚动必须对调，垂直滚动不得对调
    for scroll in plan["scroll"]:
        if scroll["layout_dir"] == RTL:
            if scroll["axis"] == "horizontal" and not scroll["axis_flipped"]:
                issues.append({"rule": "scroll_map",
                              "message": "RTL 水平滚动未做方向映射"})
            if scroll["axis"] == "vertical" and scroll["axis_flipped"]:
                issues.append({"rule": "scroll_map",
                              "message": "垂直滚动被错误翻转"})

    # 规则 5：双向重排必须产出视觉串且英文单词内部顺序不变
    if not rendered["visual_text"]:
        issues.append({"rule": "bidi_text", "message": "视觉文本为空"})
    for word in ("hello", "world", "price"):
        if word in plan["isolation"]["original"] and \
                word not in rendered["visual_text"]:
            issues.append({"rule": "bidi_text",
                          "message": f"英文单词 {word} 内部顺序被破坏"})

    # 规则 6：RTL 下根布局必须存在镜像记录
    if plan["direction"]["is_rtl"] and not plan["layout"]["mirrored"]:
        issues.append({"rule": "mirror_layer", "message": "布局层级未镜像"})

    return {
        "status": "valid",
        "passed": not issues,
        "issues": issues,
        "checks": 6,
        "failed_checks": len({i["rule"] for i in issues}),
    }


def metrics_rtlmirror(seed: Any = 1) -> dict[str, Any]:
    """汇总本次镜像的规模指标。"""
    plan = build_rtlmirror(seed)

    def _count_nodes(node: dict[str, Any]) -> int:
        return 1 + sum(_count_nodes(c) for c in node.get("children", []))

    def _count_mirrored_props(node: dict[str, Any]) -> int:
        total = len(node.get("mirrored", []))
        return total + sum(_count_mirrored_props(c)
                           for c in node.get("children", []))

    tree = plan["layout"]["root"]
    icons = plan["icons"]
    return {
        "status": "metrics",
        "seed": plan["seed"],
        "base_direction": plan["direction"]["base_direction"],
        "paragraph_count": len(plan["direction"]["paragraphs"]),
        "numeric_runs": len(plan["isolation"]["numeric_runs"]),
        "icon_total": len(icons),
        "icon_flipped": sum(1 for i in icons.values() if i["flip"]),
        "icon_skipped": sum(1 for i in icons.values() if not i["flip"]),
        "layout_nodes": _count_nodes(tree),
        "mirrored_properties": _count_mirrored_props(tree),
        "scroll_events": len(plan["scroll"]),
        "scroll_axes_flipped": sum(
            1 for s in plan["scroll"] if s["axis_flipped"]),
    }


def audit_rtlmirror(seed: Any = 1) -> dict[str, Any]:
    """审计：逐条规则给出证据与通过状态，供设计/开发评审。"""
    validation = validate_rtlmirror(seed)
    metrics = metrics_rtlmirror(seed)
    plan = build_rtlmirror(seed)

    evidence = [
        {
            "rule": "para_direction",
            "expect": "方向按段落首强字符判定",
            "evidence": [
                {"index": p["index"], "direction": p["direction"],
                 "decided_by": p["decided_by"]}
                for p in plan["direction"]["paragraphs"]
            ],
        },
        {
            "rule": "number_isolate",
            "expect": "数字运行段强 LTR 隔离（FSI/PDI）",
            "evidence": plan["isolation"]["numeric_runs"],
        },
        {
            "rule": "icon_mirrorable",
            "expect": "仅 mirrorable 标记图标翻转，位图文字不翻转",
            "evidence": [
                {"name": name, "flip": item["flip"],
                 "mirrorable": item["mirrorable"], "reason": item["reason"]}
                for name, item in plan["icons"].items()
            ],
        },
        {
            "rule": "scroll_map",
            "expect": "RTL 水平轴对调，垂直轴不变",
            "evidence": [
                {"axis": s["axis"], "physical": s["physical_direction"],
                 "logical": s["logical_direction"],
                 "flipped": s["axis_flipped"]}
                for s in plan["scroll"]
            ],
        },
        {
            "rule": "bidi_text",
            "expect": "UBA 重排，英文单词内部顺序保持",
            "evidence": {
                "base_direction": plan["direction"]["base_direction"],
                "runs": [
                    {"dir": r["dir"], "text": r["text"]}
                    for r in render_rtlmirror(seed)["bidi"]["runs"]
                ],
            },
        },
        {
            "rule": "mirror_layer",
            "expect": "布局树按层级递归镜像",
            "evidence": {"root_mirrored": plan["layout"]["mirrored"],
                         "properties": metrics["mirrored_properties"]},
        },
    ]
    return {
        "status": "audited",
        "passed": validation["passed"],
        "issues": validation["issues"],
        "metrics": metrics,
        "evidence": evidence,
    }


# ---------------------------------------------------------------------------
# 降级、确定性、重放
# ---------------------------------------------------------------------------

def fallback_rtlmirror(locale: Any = "unknown") -> dict[str, Any]:
    """不支持的 locale / 资源缺失时的安全降级策略。

    降级时不做任何翻转（图标全部保持原样、布局保持 LTR、文本仅按
    UBA 判定方向但不强制镜像、滚动按 LTR 映射），并显式标注降级原因，
    避免出现「半镜像」的不一致页面。
    """
    locale_name = str(locale) if locale is not None else "unknown"
    supported = {"ar", "he", "fa", "ur"}  # 内置支持的 RTL locale
    degraded = locale_name not in supported

    tree = _demo_tree()
    safe_layout = rtl_mirror_layer(tree, LTR) if degraded else \
        rtl_mirror_layer(tree, RTL)
    safe_icons = {
        name: rtl_icon_mirrorable(name, LTR if degraded else RTL)
        for name in _DEMO_ICONS
    }
    return {
        "status": "degraded" if degraded else "normal",
        "locale": locale_name,
        "degraded": degraded,
        "reason": "unsupported_locale" if degraded else "supported",
        "layout_dir": LTR if degraded else RTL,
        "layout": safe_layout["root"],
        "icons": {name: item["flip"] for name, item in safe_icons.items()},
        "fallback_actions": [
            "force_ltr_layout",
            "disable_icon_flip",
            "keep_scroll_native",
            "log_unsupported_locale",
        ] if degraded else [],
    }


def determinism_rtlmirror(seed: Any = 1, runs: int = 3) -> dict[str, Any]:
    """确定性检查：同一输入多次渲染结果必须完全一致。"""
    outputs = [render_rtlmirror(seed) for _ in range(max(1, int(runs)))]
    fingerprints = [
        repr((o["visual_text"], o["icons"], o["layout"], o["scrollbar_side"]))
        for o in outputs
    ]
    stable = len(set(fingerprints)) == 1
    return {
        "status": "deterministic" if stable else "nondeterministic",
        "runs": len(outputs),
        "stable": stable,
        "fingerprint": fingerprints[0] if stable else None,
        "distinct_fingerprints": len(set(fingerprints)),
    }


def replay_rtlmirror(events: Any = None) -> dict[str, Any]:
    """重放滚动手势序列，验证物理 -> 逻辑方向映射的可复现性。

    入参为事件字典列表；为空时使用内置演示序列。每个事件记录映射
    前后的方向与是否翻轴，重放结果必须与首次构建（build）中的计划
    完全一致。
    """
    if isinstance(events, dict):
        events = [events]
    elif not isinstance(events, (list, tuple)):
        # None 或标量入参（如测试占位参数）：使用内置演示序列
        events = load_rtlmirror(1)["payload"]["scroll_events"]

    replayed = [rtl_scroll_map(ev) for ev in events]
    baseline = build_rtlmirror(1)["scroll"]
    consistent = all(
        a["physical_direction"] == b["physical_direction"] and
        a["logical_direction"] == b["logical_direction"] and
        a["axis_flipped"] == b["axis_flipped"]
        for a, b in zip(replayed, baseline)
    ) if len(replayed) == len(baseline) else False

    return {
        "status": "replayed",
        "event_count": len(replayed),
        "consistent_with_build": consistent,
        "events": replayed,
    }
