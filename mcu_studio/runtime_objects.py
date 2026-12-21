"""Read-only runtime layout scanners for STL containers and pointers.

These helpers run inside the sampling worker so dependent reads (linked lists,
red-black trees, deque blocks) never block the GUI thread.  Only small layout
metadata is scanned here; live scalar values are read by the regular budgeted
table sampler using the absolute addresses returned in ``children``.
"""

from __future__ import annotations

import time

MAX_LAYOUT_LEAVES = 128
MAX_LAYOUT_NODES = 64
MAX_STRING_CHARS = 128

DYNAMIC_KINDS = frozenset({
    "stl_string", "stl_vector", "stl_vector_bool", "stl_list", "stl_tree", "stl_unordered",
    "stl_deque", "stl_ptr", "stl_optional", "stl_variant", "pointer",
    "stl_unsupported",
})


class LayoutReadError(RuntimeError):
    pass


def _uint(data, offset, size):
    if data is None or len(data) < offset + size:
        raise LayoutReadError("layout read returned too few bytes")
    return int.from_bytes(data[offset:offset + size], "little")


def _read_uint(read, address, size):
    return _uint(read(address, size), 0, size)


def _child(label, address, size, info, dynamic=False):
    return {
        "label": label,
        "address": int(address),
        "size": int(size),
        "info": info,
        "dynamic": bool(dynamic),
    }


def flatten_type(info, address, prefix, read, out, deadline,
                 depth=0, max_leaves=MAX_LAYOUT_LEAVES):
    if not isinstance(info, dict) or len(out) >= max_leaves or depth > 12:
        return
    if time.monotonic() >= deadline:
        raise LayoutReadError("layout scan timed out")
    kind = info.get("kind")
    label = prefix or info.get("name") or "value"
    if kind in ("scalar", "enum"):
        size = int(info.get("size", 0) or 0)
        if size > 0:
            out.append(_child(label, address, size, info, False))
        return
    if kind in DYNAMIC_KINDS or kind == "stl_unsupported":
        out.append(_child(label, address, 0, info, True))
        return
    if kind in ("struct", "union"):
        for member in info.get("members", ()):
            member_label = (
                f"{prefix}.{member.get('name', '?')}" if prefix
                else str(member.get("name", "?"))
            )
            flatten_type(
                member.get("type"), address + int(member.get("offset", 0) or 0),
                member_label, read, out, deadline, depth + 1, max_leaves,
            )
            if len(out) >= max_leaves:
                return
        return
    if kind == "array":
        element = info.get("element")
        element_size = int((element or {}).get("size", 0) or 0)
        count = int(info.get("count", 0) or 0)
        if not isinstance(element, dict) or element_size <= 0:
            return
        for index in range(min(count, max_leaves)):
            flatten_type(
                element, address + index * element_size,
                f"{prefix}[{index}]" if prefix else f"[{index}]",
                read, out, deadline, depth + 1, max_leaves,
            )
            if len(out) >= max_leaves:
                return
        return
    if kind == "stl_tuple":
        for index, element in enumerate(info.get("elements", ())):
            offsets = info.get("offsets") or ()
            offset = int(offsets[index]) if index < len(offsets) else 0
            flatten_type(
                element, address + offset, f"{prefix}[{index}]",
                read, out, deadline, depth + 1, max_leaves,
            )
            if len(out) >= max_leaves:
                return
        return


def _scan_string(info, address, read, deadline):
    pointer_size = int(info.get("pointer_size", 4) or 4)
    length_size = int(info.get("length_size", 4) or 4)
    data_ptr = _read_uint(read, address + int(info.get("ptr_offset", 0) or 0), pointer_size)
    length = _read_uint(
        read, address + int(info.get("length_offset", 4) or 4), length_size
    )
    signature = [data_ptr, length]
    if length <= 0 or not data_ptr:
        return [], "空字符串", signature
    count = min(int(length), MAX_STRING_CHARS)
    text_bytes = read(data_ptr, count)
    text_info = {
        "kind": "string_bytes", "name": "string", "size": count, "encoding": 0,
    }
    note = f"字符串共 {length} 字节" + (f"，仅显示前 {count} 字节" if length > count else "")
    return [_child("text", data_ptr, count, text_info, False)], note, signature


def _scan_pointer(info, address, read, deadline, pointer_offset=0, rtti_types=None):
    pointer_size = int(info.get("pointer_size", 4) or 4)
    target_ptr = _read_uint(read, address + pointer_offset, pointer_size)
    signature = [target_ptr]
    if not target_ptr:
        return [], "空指针", signature
    target_type = info.get("element") if info.get("kind") == "stl_ptr" else info.get("target")
    if not isinstance(target_type, dict):
        return [], "指针目标类型未知", signature
    note = ""
    if target_type.get("polymorphic") and isinstance(rtti_types, dict) and rtti_types:
        try:
            vptr_offset = int(target_type.get("vptr_offset", 0) or 0)
            vptr = _read_uint(read, target_ptr + vptr_offset, pointer_size)
            if vptr >= pointer_size:
                typeinfo_address = _read_uint(read, vptr - pointer_size, pointer_size)
                dynamic_type = rtti_types.get(int(typeinfo_address))
                if isinstance(dynamic_type, dict):
                    target_type = dynamic_type
                    note = f"动态类型：{dynamic_type.get('name', '?')}"
        except LayoutReadError:
            pass
    children = []
    flatten_type(target_type, target_ptr, "*", read, children, deadline)
    if len(children) >= MAX_LAYOUT_LEAVES:
        note = (note + "，" if note else "") + "仅展开前 128 个叶子"
    return children, note, signature


def _scan_vector_bool(info, address, read, deadline):
    pointer_size = int(info.get("pointer_size", 4) or 4)
    offset_size = int(info.get("offset_size", 4) or 4)
    start_base = address + int(info.get("start_offset", 0) or 0)
    start_ptr = _read_uint(
        read, start_base + int(info.get("iter_p_offset", 0) or 0), pointer_size
    )
    start_offset = _read_uint(
        read, start_base + int(info.get("iter_offset_offset", 0) or 0), offset_size
    )
    finish_ptr = _read_uint(
        read, address + int(info.get("finish_p_offset", 0) or 0), pointer_size
    )
    finish_offset = _read_uint(
        read, address + int(info.get("finish_offset_offset", 0) or 0), offset_size
    )
    signature = [start_ptr, start_offset, finish_ptr, finish_offset]
    start_bit = start_ptr * 8 + start_offset
    finish_bit = finish_ptr * 8 + finish_offset
    if finish_bit < start_bit:
        raise LayoutReadError("vector<bool> 描述符无效")
    count = finish_bit - start_bit
    if count <= 0:
        return [], "空容器", signature
    children = []
    for index in range(min(count, MAX_LAYOUT_LEAVES)):
        bit_index = start_bit + index
        bit_info = {
            "kind": "scalar", "name": "bool", "size": 1, "encoding": 2,
            "bit_size": 1, "bit_shift": bit_index % 8,
        }
        children.append(
            _child(f"[{index}]", bit_index // 8, 1, bit_info, False)
        )
    note = f"共 {count} 位"
    if count > len(children):
        note += f"，仅显示前 {len(children)} 位"
    return children, note, signature


def _scan_sequence(info, address, read, deadline):
    pointer_size = int(info.get("pointer_size", 4) or 4)
    start = _read_uint(read, address + int(info.get("start_offset", 0) or 0), pointer_size)
    finish = _read_uint(read, address + int(info.get("finish_offset", 4) or 4), pointer_size)
    signature = [start, finish]
    element = info.get("element")
    element_size = int((element or {}).get("size", 0) or 0)
    if not isinstance(element, dict) or element_size <= 0:
        raise LayoutReadError("容器元素类型无大小")
    if finish < start:
        raise LayoutReadError("容器描述符无效（finish < start）")
    distance = finish - start
    if distance % element_size:
        raise LayoutReadError("容器元素大小与描述符不匹配")
    count = distance // element_size
    children = []
    for index in range(min(count, 4096)):
        if len(children) >= MAX_LAYOUT_LEAVES:
            break
        flatten_type(
            element, start + index * element_size, f"[{index}]",
            read, children, deadline,
        )
    note = f"共 {count} 项"
    if count > 0 and len(children) >= MAX_LAYOUT_LEAVES:
        note += f"，仅显示前 {MAX_LAYOUT_LEAVES} 行"
    return children, note, signature


def _scan_list(info, address, read, deadline):
    pointer_size = int(info.get("pointer_size", 4) or 4)
    element = info.get("element")
    value_offset = int(info.get("value_offset", 8) or 8)
    next_offset = int(info.get("next_offset", 0) or 0)
    sentinel = address + int(info.get("sentinel_offset", 0) or 0)
    head = _read_uint(read, sentinel + next_offset, pointer_size)
    size_field = info.get("size_field_offset")
    declared_count = None
    if size_field is not None:
        declared_count = _read_uint(
            read, address + int(size_field),
            int(info.get("size_field_size", 4) or 4),
        )
    signature = [head, declared_count]
    if not head or head == sentinel:
        return [], "空列表", signature
    nodes = []
    seen = set()
    current = head
    while (current and current != sentinel
           and len(nodes) < MAX_LAYOUT_NODES
           and time.monotonic() < deadline):
        if current in seen:
            raise LayoutReadError("列表存在循环引用")
        seen.add(current)
        nodes.append(current)
        current = _read_uint(read, current + next_offset, pointer_size)
    if not nodes:
        return [], "空列表", signature
    children = []
    for index, node_address in enumerate(nodes):
        if len(children) >= MAX_LAYOUT_LEAVES:
            break
        flatten_type(
            element, node_address + value_offset, f"[{index}]",
            read, children, deadline,
        )
    note = f"共 {len(nodes)} 项" if declared_count is None else f"共 {declared_count} 项"
    if current != sentinel or (
        declared_count is not None and declared_count > len(nodes)
    ) or len(children) >= MAX_LAYOUT_LEAVES:
        note += f"，仅显示前 {len(nodes)} 项"
    return children, note, signature


def _scan_tree(info, address, read, deadline):
    pointer_size = int(info.get("pointer_size", 4) or 4)
    header = address + int(info.get("header_offset", 0) or 0)
    parent_offset = int(info.get("parent_offset", pointer_size) or pointer_size)
    left_offset = int(info.get("left_offset", 2 * pointer_size) or 2 * pointer_size)
    right_offset = int(info.get("right_offset", 3 * pointer_size) or 3 * pointer_size)
    root = _read_uint(read, header + parent_offset, pointer_size)
    declared_count = None
    count_offset = info.get("node_count_offset")
    if count_offset is not None:
        declared_count = _read_uint(read, address + int(count_offset), pointer_size)
    signature = [root, declared_count]
    if not root:
        return [], "空容器", signature
    nodes = []
    node_cache = {}
    stack = []
    current = root
    read_size = max(parent_offset, left_offset, right_offset) + pointer_size
    while (current or stack) and len(nodes) < MAX_LAYOUT_NODES and time.monotonic() < deadline:
        while current and len(nodes) + len(stack) < MAX_LAYOUT_NODES * 2:
            data = node_cache.get(current)
            if data is None:
                data = read(current, read_size)
                node_cache[current] = data
            node = {
                "parent": _uint(data, parent_offset, pointer_size),
                "left": _uint(data, left_offset, pointer_size),
                "right": _uint(data, right_offset, pointer_size),
            }
            stack.append((current, node))
            if not node["left"]:
                break
            current = node["left"]
        if not stack:
            break
        node_address, node = stack.pop()
        nodes.append(node_address)
        current = node["right"]
    if not nodes:
        return [], "空容器", signature
    value_type = info.get("value_type")
    value_offset = int(info.get("node_value_offset", 0) or 0)
    children = []
    for index, node_address in enumerate(nodes):
        if len(children) >= MAX_LAYOUT_LEAVES:
            break
        flatten_type(
            value_type, node_address + value_offset, f"[{index}]",
            read, children, deadline,
        )
    note = f"共 {len(nodes)} 项" if declared_count is None else f"共 {declared_count} 项"
    if (
        (declared_count is not None and declared_count > len(nodes))
        or len(nodes) >= MAX_LAYOUT_NODES
        or len(children) >= MAX_LAYOUT_LEAVES
    ):
        note += f"，仅显示前 {len(nodes)} 项"
    return children, note, signature


def _scan_unordered(info, address, read, deadline):
    pointer_size = int(info.get("pointer_size", 4) or 4)
    head = _read_uint(read, address + int(info.get("next_offset", 0) or 0), pointer_size)
    declared_count = _read_uint(
        read, address + int(info.get("node_count_offset", 0) or 0), pointer_size
    )
    signature = [head, declared_count]
    if not head:
        return [], "空容器", signature
    nodes = []
    seen = set()
    current = head
    while (current and len(nodes) < MAX_LAYOUT_NODES
           and time.monotonic() < deadline):
        if current in seen:
            raise LayoutReadError("哈希容器存在循环引用")
        seen.add(current)
        nodes.append(current)
        current = _read_uint(read, current, pointer_size)
    children = []
    value_type = info.get("value_type")
    value_offset = int(info.get("node_value_offset", 0) or 0)
    for index, node_address in enumerate(nodes):
        if len(children) >= MAX_LAYOUT_LEAVES:
            break
        flatten_type(
            value_type, node_address + value_offset, f"[{index}]",
            read, children, deadline,
        )
    note = f"共 {declared_count} 项"
    if len(nodes) < declared_count or len(children) >= MAX_LAYOUT_LEAVES:
        note += f"，仅显示前 {len(nodes)} 项"
    return children, note, signature


def _scan_deque(info, address, read, deadline):
    pointer_size = int(info.get("pointer_size", 4) or 4)
    element = info.get("element")
    element_size = int(info.get("element_size", 0) or 0)
    block_size = int(info.get("block_size", 1) or 1)
    start_base = address + int(info.get("start_offset", 0) or 0)
    cur_offset = int(info.get("iter_cur_offset", 0) or 0)
    first_offset = int(info.get("iter_first_offset", pointer_size) or pointer_size)
    last_offset = int(info.get("iter_last_offset", 2 * pointer_size) or 2 * pointer_size)
    node_offset = int(info.get("iter_node_offset", 3 * pointer_size) or 3 * pointer_size)
    size = max(cur_offset, first_offset, last_offset, node_offset) + pointer_size
    start_data = read(start_base, size)
    current = _uint(start_data, cur_offset, pointer_size)
    first = _uint(start_data, first_offset, pointer_size)
    last = _uint(start_data, last_offset, pointer_size)
    node_slot = _uint(start_data, node_offset, pointer_size)
    finish_cur = _read_uint(
        read, address + int(info.get("finish_cur_offset", 0) or 0), pointer_size
    )
    signature = [current, finish_cur]
    if not current or current == finish_cur:
        return [], "空容器", signature
    children = []
    count = 0
    while (current and current != finish_cur and count < MAX_LAYOUT_NODES
           and time.monotonic() < deadline):
        if len(children) >= MAX_LAYOUT_LEAVES:
            break
        flatten_type(
            element, current, f"[{count}]", read, children, deadline
        )
        count += 1
        current += element_size
        if current == last:
            if not node_slot:
                break
            node_slot += pointer_size
            block = _read_uint(read, node_slot, pointer_size)
            if not block:
                break
            first = block
            last = first + block_size * element_size
            current = first
    note = f"显示 {count} 项"
    if current != finish_cur:
        note += "（仅显示前部分元素）"
    return children, note, signature


def scan_layout(info, address, read, deadline, rtti_types=None):
    if not isinstance(info, dict):
        raise LayoutReadError("缺少类型信息")
    kind = info.get("kind")
    if kind == "stl_string":
        children, note, signature = _scan_string(info, address, read, deadline)
    elif kind == "stl_vector":
        children, note, signature = _scan_sequence(info, address, read, deadline)
    elif kind == "stl_vector_bool":
        children, note, signature = _scan_vector_bool(info, address, read, deadline)
    elif kind == "stl_list":
        children, note, signature = _scan_list(info, address, read, deadline)
    elif kind == "stl_tree":
        children, note, signature = _scan_tree(info, address, read, deadline)
    elif kind == "stl_unordered":
        children, note, signature = _scan_unordered(info, address, read, deadline)
    elif kind == "stl_deque":
        children, note, signature = _scan_deque(info, address, read, deadline)
    elif kind == "stl_ptr":
        children, note, signature = _scan_pointer(
            info, address, read, deadline,
            pointer_offset=int(info.get("pointer_offset", 0) or 0),
            rtti_types=rtti_types,
        )
    elif kind == "pointer":
        children, note, signature = _scan_pointer(
            info, address, read, deadline, rtti_types=rtti_types
        )
    elif kind == "stl_optional":
        engaged = _read_uint(
            read, address + int(info.get("engaged_offset", 0) or 0),
            int(info.get("engaged_size", 1) or 1),
        )
        signature = [engaged]
        if not engaged:
            return {
                "ok": True, "children": [], "note": "未赋值",
                "signature": signature,
            }
        children = []
        flatten_type(
            info.get("element"), address + int(info.get("value_offset", 0) or 0),
            "value", read, children, deadline,
        )
        return {
            "ok": True, "children": children, "note": "已赋值",
            "signature": signature,
        }
    elif kind == "stl_variant":
        index_size = int(info.get("index_size", 1) or 1)
        index = _read_uint(
            read, address + int(info.get("index_offset", 0) or 0), index_size
        )
        signature = [index]
        alternatives = info.get("alternatives") or ()
        if index >= len(alternatives):
            return {
                "ok": True, "children": [], "note": "无值（valueless/invalid）",
                "signature": signature,
            }
        children = []
        flatten_type(
            alternatives[index],
            address + int(info.get("value_offset", 0) or 0),
            "value", read, children, deadline,
        )
        return {
            "ok": True, "children": children,
            "note": f"当前类型：{alternatives[index].get('name', index)}",
            "signature": signature,
        }
    elif kind == "stl_unsupported":
        raise LayoutReadError(str(info.get("reason") or "该类型暂不支持展开"))
    else:
        raise LayoutReadError(f"不支持运行期展开的类型：{kind or 'unknown'}")
    return {
        "ok": True,
        "children": children,
        "note": note,
        "signature": signature,
    }


def quick_layout_signature(info, address, read):
    """Read only the container header to avoid re-traversing unchanged graphs."""
    kind = info.get("kind")
    pointer_size = int(info.get("pointer_size", 4) or 4)
    if kind == "stl_string":
        return [
            _read_uint(read, address + int(info.get("ptr_offset", 0) or 0), pointer_size),
            _read_uint(
                read, address + int(info.get("length_offset", 4) or 4),
                int(info.get("length_size", 4) or 4),
            ),
        ]
    if kind == "stl_vector":
        return [
            _read_uint(read, address + int(info.get("start_offset", 0) or 0), pointer_size),
            _read_uint(read, address + int(info.get("finish_offset", 4) or 4), pointer_size),
        ]
    if kind == "stl_vector_bool":
        offset_size = int(info.get("offset_size", 4) or 4)
        start_base = address + int(info.get("start_offset", 0) or 0)
        return [
            _read_uint(read, start_base + int(info.get("iter_p_offset", 0) or 0), pointer_size),
            _read_uint(read, start_base + int(info.get("iter_offset_offset", 0) or 0), offset_size),
            _read_uint(read, address + int(info.get("finish_p_offset", 0) or 0), pointer_size),
            _read_uint(read, address + int(info.get("finish_offset_offset", 0) or 0), offset_size),
        ]
    if kind == "stl_list":
        sentinel = address + int(info.get("sentinel_offset", 0) or 0)
        head = _read_uint(
            read, sentinel + int(info.get("next_offset", 0) or 0), pointer_size
        )
        size_field = info.get("size_field_offset")
        count = None
        if size_field is not None:
            count = _read_uint(
                read, address + int(size_field),
                int(info.get("size_field_size", 4) or 4),
            )
        return [head, count]
    if kind == "stl_tree":
        header = address + int(info.get("header_offset", 0) or 0)
        root = _read_uint(
            read, header + int(info.get("parent_offset", pointer_size) or pointer_size),
            pointer_size,
        )
        count_offset = info.get("node_count_offset")
        count = None
        if count_offset is not None:
            count = _read_uint(read, address + int(count_offset), pointer_size)
        return [root, count]
    if kind == "stl_unordered":
        return [
            _read_uint(read, address + int(info.get("next_offset", 0) or 0), pointer_size),
            _read_uint(
                read, address + int(info.get("node_count_offset", 0) or 0), pointer_size
            ),
        ]
    if kind == "stl_deque":
        start_offset = int(info.get("start_offset", 0) or 0) + int(
            info.get("iter_cur_offset", 0) or 0
        )
        finish_cur_offset = int(info.get("finish_cur_offset", 0) or 0)
        return [
            _read_uint(read, address + start_offset, pointer_size),
            _read_uint(read, address + finish_cur_offset, pointer_size),
        ]
    if kind in ("stl_ptr", "pointer"):
        offset = int(info.get("pointer_offset", 0) or 0)
        return [_read_uint(read, address + offset, pointer_size)]
    if kind == "stl_optional":
        return [
            _read_uint(
                read, address + int(info.get("engaged_offset", 0) or 0),
                int(info.get("engaged_size", 1) or 1),
            )
        ]
    if kind == "stl_variant":
        return [
            _read_uint(
                read, address + int(info.get("index_offset", 0) or 0),
                int(info.get("index_size", 1) or 1),
            )
        ]
    return None
