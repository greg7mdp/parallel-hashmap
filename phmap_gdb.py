# GDB pretty-printers for parallel-hashmap (https://github.com/greg7mdp/parallel-hashmap)
#
# Supports:
#   - Hash containers:
#       phmap::flat_hash_set, phmap::flat_hash_map,
#       phmap::node_hash_set, phmap::node_hash_map,
#       phmap::parallel_flat_hash_set, phmap::parallel_flat_hash_map,
#       phmap::parallel_node_hash_set, phmap::parallel_node_hash_map
#       (including phmap::pmr::* and phmap::parallel_*_m aliases)
#   - B-tree containers:
#       phmap::btree_set, phmap::btree_multiset,
#       phmap::btree_map, phmap::btree_multimap
#       (including phmap::pmr::btree_* aliases)
#   - Iterators (iterator and const_iterator) for hash, parallel hash, and btree containers
#   - C++17 node handles (extract() return values) and map_slot_type
#
# Installation:
#   Add the following to your $HOME/.gdbinit (or run interactively in GDB):
#
#   python
#   import sys
#   sys.path.insert(0, '/path/to/parallel-hashmap')
#   import phmap_gdb
#   end
#
#   Or simply:
#   source /path/to/parallel-hashmap/phmap_gdb.py

import struct
import gdb
import gdb.printing

_CTRL_CHUNK_SIZE = 4096
_MAX_BTREE_DEPTH = 64


# ---------------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------------

def _align_up(n, align):
    if align <= 1:
        return n
    return (n + align - 1) & ~(align - 1)


def _is_valid_capacity(capacity):
    return capacity > 0 and ((capacity + 1) & capacity) == 0


def _strip_type(t):
    return t.unqualified().strip_typedefs()


def _target_endian_prefix():
    try:
        out = gdb.execute("show endian", to_string=True)
        if "big endian" in out:
            return ">"
    except gdb.error:
        pass
    return "<"


def _uint_struct_fmt(size):
    if size == 1:
        return "B"
    if size == 2:
        return "H"
    if size == 4:
        return "I"
    if size == 8:
        return "Q"
    raise ValueError(f"Unsupported integer byte size: {size}")


def _type_tag(t):
    st = _strip_type(t)
    return st.tag or str(st)


def _is_map_slot_type(t):
    tag = _type_tag(t)
    return tag.startswith("phmap::priv::map_slot_type<")


def _strip_internal_typedefs(val):
    """Strip phmap/std trait typedef wrappers while preserving user typedefs."""
    while val.type.code == gdb.TYPE_CODE_TYPEDEF:
        name = val.type.name or ""
        if (
            name.endswith("::slot_type")
            or name.startswith("std::remove_cv<")
            or name.startswith("std::remove_reference<")
        ):
            val = val.cast(val.type.target())
        else:
            break
    return val


def _unwrap_slot(slot_val, is_node):
    """Extract the user value_type from a hash/btree slot value."""
    if is_node:
        if int(slot_val) == 0:
            return None
        return _strip_internal_typedefs(slot_val.dereference())
    if _is_map_slot_type(slot_val.type):
        return slot_val["value"]
    return _strip_internal_typedefs(slot_val)


def _is_optional_engaged(opt_val):
    """Check whether a std::optional or phmap::optional holds a value."""
    t = _strip_type(opt_val.type)
    # libstdc++ std::optional: _M_payload._M_engaged
    try:
        return bool(opt_val["_M_payload"]["_M_engaged"])
    except gdb.error:
        pass
    # libc++ std::optional: __engaged_
    try:
        return bool(opt_val["__engaged_"])
    except gdb.error:
        pass
    # phmap::optional (C++11/14): engaged_
    try:
        return bool(opt_val["engaged_"])
    except gdb.error:
        pass
    # Fallback: walk base classes/fields for any bool field named *engaged*
    def _find_engaged(val, depth=0):
        if depth > 6:
            return None
        vt = _strip_type(val.type)
        for f in vt.fields():
            if f.is_base_class:
                res = _find_engaged(val.cast(f.type), depth + 1)
                if res is not None:
                    return res
            elif f.name and "engaged" in f.name:
                return bool(val[f])
        return None

    res = _find_engaged(opt_val)
    return bool(res) if res is not None else False


def _get_std_array_elems(arr_val):
    """Return (c_array_val, length) for std::array across libstdc++, libc++, MSVC."""
    t = _strip_type(arr_val.type)
    for field_name in ("_M_elems", "__elems_", "_Elems"):
        try:
            elems = arr_val[field_name]
            lo, hi = _strip_type(elems.type).range()
            return elems, (hi - lo + 1)
        except (gdb.error, RuntimeError):
            pass

    for f in t.fields():
        if not f.is_base_class and hasattr(f, "bitpos") and f.bitpos is not None:
            ft = _strip_type(f.type)
            if ft.code == gdb.TYPE_CODE_ARRAY:
                lo, hi = ft.range()
                return arr_val[f], (hi - lo + 1)

    raise gdb.error(f"Could not locate elements array in {t}")


def _find_field_of_type(val, target_type, depth=0):
    """Recursively search fields and base classes for a member matching target_type."""
    if depth > 12:
        return None
    vt = _strip_type(val.type)
    for f in vt.fields():
        if f.is_base_class:
            res = _find_field_of_type(val.cast(f.type), target_type, depth + 1)
            if res is not None:
                return res
        elif hasattr(f, "bitpos") and f.bitpos is not None:
            ft = _strip_type(f.type)
            if ft == target_type:
                return val[f]
            if ft.code in (gdb.TYPE_CODE_STRUCT, gdb.TYPE_CODE_UNION):
                res = _find_field_of_type(val[f], target_type, depth + 1)
                if res is not None:
                    return res
    return None


# ---------------------------------------------------------------------------
# Hash table helpers & printers
# ---------------------------------------------------------------------------

def _validate_raw_hash_set(val):
    """Validate raw_hash_set invariants; returns (ok, size, capacity, ctrl, slots)."""
    try:
        size = int(val["size_"])
        capacity = int(val["capacity_"])
        ctrl = val["ctrl_"]
        slots = val["slots_"]
    except gdb.error:
        return False, 0, 0, None, None

    if capacity == 0:
        return size == 0, 0, 0, ctrl, slots

    if not _is_valid_capacity(capacity):
        return False, 0, 0, None, None
    if size < 0 or size > capacity:
        return False, 0, 0, None, None
    if int(ctrl) == 0 or int(slots) == 0:
        return False, 0, 0, None, None

    return True, size, capacity, ctrl, slots


def _raw_hash_slot_iter(val, is_node):
    """Lazily yield unwrapped elements from a raw_hash_set using chunked memory reads."""
    ok, size, capacity, ctrl, slots = _validate_raw_hash_set(val)
    if not ok or size == 0:
        return

    inferior = gdb.selected_inferior()
    ctrl_base = int(ctrl)
    found = 0
    pos = 0

    while pos < capacity and found < size:
        chunk_len = min(_CTRL_CHUNK_SIZE, capacity - pos)
        try:
            mem = bytes(inferior.read_memory(ctrl_base + pos, chunk_len))
        except gdb.MemoryError:
            return

        for offset, byte in enumerate(mem):
            # IsFull(ctrl_t c) <=> c >= 0 <=> unsigned byte < 0x80
            if byte < 0x80:
                idx = pos + offset
                try:
                    elem = _unwrap_slot(slots[idx], is_node)
                except gdb.MemoryError:
                    return
                if elem is not None:
                    yield elem
                found += 1
                if found >= size:
                    return
        pos += chunk_len


def _parallel_hash_info(val):
    """Return (ok, total_size, elems, num_tables) for a parallel_hash_set."""
    try:
        elems, num_tables = _get_std_array_elems(val["sets_"])
    except gdb.error:
        return False, 0, None, 0

    if num_tables <= 0 or num_tables > 4096:
        return False, 0, None, 0

    total_size = 0
    for i in range(num_tables):
        try:
            sub = elems[i]["set_"]
        except gdb.error:
            return False, 0, None, 0
        ok, sz, _, _, _ = _validate_raw_hash_set(sub)
        if not ok:
            return False, 0, None, 0
        total_size += sz

    return True, total_size, elems, num_tables


def _parallel_slot_iter(val, is_node):
    ok, total_size, elems, num_tables = _parallel_hash_info(val)
    if not ok or total_size == 0:
        return
    for i in range(num_tables):
        yield from _raw_hash_slot_iter(elems[i]["set_"], is_node)


def _iter_map_children(elem_iter):
    idx = 0
    for elem in elem_iter:
        yield (str(idx), elem["first"])
        idx += 1
        yield (str(idx), elem["second"])
        idx += 1


def _iter_set_children(elem_iter):
    for idx, elem in enumerate(elem_iter):
        yield (str(idx), elem)


def _plural_elements(n):
    return "1 element" if n == 1 else f"{n} elements"


class HashContainerPrinter:
    """Pretty-printer for phmap::{flat,node}_hash_{map,set}."""

    def __init__(self, val, name, is_map, is_node):
        self.val = val
        self.name = name
        self.is_map = is_map
        self.is_node = is_node

    def to_string(self):
        ok, size, _, _, _ = _validate_raw_hash_set(self.val)
        if not ok:
            return f"{self.name} <uninitialized>"
        return f"{self.name} with {_plural_elements(size)}"

    def children(self):
        it = _raw_hash_slot_iter(self.val, self.is_node)
        return _iter_map_children(it) if self.is_map else _iter_set_children(it)

    def display_hint(self):
        return "map" if self.is_map else "array"


class ParallelHashContainerPrinter:
    """Pretty-printer for phmap::parallel_{flat,node}_hash_{map,set}."""

    def __init__(self, val, name, is_map, is_node):
        self.val = val
        self.name = name
        self.is_map = is_map
        self.is_node = is_node

    def to_string(self):
        ok, size, _, _ = _parallel_hash_info(self.val)
        if not ok:
            return f"{self.name} <uninitialized>"
        return f"{self.name} with {_plural_elements(size)}"

    def children(self):
        it = _parallel_slot_iter(self.val, self.is_node)
        return _iter_map_children(it) if self.is_map else _iter_set_children(it)

    def display_hint(self):
        return "map" if self.is_map else "array"


# ---------------------------------------------------------------------------
# B-tree helpers & printers
# ---------------------------------------------------------------------------

class _BtreeLayout:
    __slots__ = (
        "ptr_size",
        "field_size",
        "slot_type",
        "slot_ptr_type",
        "slot_size",
        "offset_fields",
        "offset_values",
        "offset_children",
        "k_node_values",
        "is_map_slot",
        "endian",
        "header_fmt",
        "header_size",
        "ptr_fmt",
    )

    def __init__(self, node_ptr_type):
        node_ptr_t = _strip_type(node_ptr_type)
        node_t = _strip_type(node_ptr_t.target())
        node_tag = _type_tag(node_t)
        params_t = _strip_type(node_t.template_argument(0))
        params_tag = _type_tag(params_t)
        is_map_params = params_tag.startswith("phmap::priv::map_params<")

        self.ptr_size = node_ptr_t.sizeof
        self.endian = _target_endian_prefix()
        self.ptr_fmt = self.endian + _uint_struct_fmt(self.ptr_size)

        # TargetNodeSize: arg 4 for map_params, arg 3 for set_params
        target_node_size = 256
        try:
            arg_idx = 4 if is_map_params else 3
            target_node_size = int(params_t.template_argument(arg_idx))
        except (gdb.error, RuntimeError, ValueError):
            pass

        # Resolve slot_type
        slot_type = None
        try:
            slot_type = _strip_type(gdb.lookup_type(f"{node_tag}::slot_type"))
        except gdb.error:
            pass
        if slot_type is None:
            if is_map_params:
                k_t = params_t.template_argument(0)
                v_t = params_t.template_argument(1)
                slot_type = _strip_type(
                    gdb.lookup_type(f"phmap::priv::map_slot_type<{k_t}, {v_t}>")
                )
            else:
                slot_type = _strip_type(params_t.template_argument(0))

        self.slot_type = slot_type
        self.slot_ptr_type = slot_type.pointer()
        self.slot_size = slot_type.sizeof
        slot_align = slot_type.alignof
        self.is_map_slot = _is_map_slot_type(slot_type)

        # Resolve field_type (uint8_t or uint16_t)
        field_size = None
        try:
            field_t = _strip_type(gdb.lookup_type(f"{node_tag}::field_type"))
            field_size = field_t.sizeof
        except gdb.error:
            pass
        if field_size is None:
            k_slot_space = target_node_size - (self.ptr_size + 4)
            field_size = 2 if (self.slot_size > 0 and k_slot_space // self.slot_size > 255) else 1

        self.field_size = field_size
        self.offset_fields = self.ptr_size
        self.offset_values = _align_up(self.offset_fields + 4 * field_size, slot_align)

        # Compute kNodeValues using the exact NodeTargetValues binary search from btree.h
        lo, hi = 0, target_node_size
        while lo < hi:
            mid = (lo + hi) // 2 + 1
            sz_n = _align_up(self.offset_values + self.slot_size * mid, self.ptr_size)
            if sz_n > target_node_size:
                hi = mid - 1
            else:
                lo = mid
        self.k_node_values = max(lo, 3)

        self.offset_children = _align_up(
            self.offset_values + self.slot_size * self.k_node_values,
            self.ptr_size,
        )

        f_fmt = _uint_struct_fmt(field_size)
        p_fmt = _uint_struct_fmt(self.ptr_size)
        self.header_fmt = f"{self.endian}{p_fmt}4{f_fmt}"
        self.header_size = struct.calcsize(self.header_fmt)

    def read_header(self, inferior, node_addr):
        raw = bytes(inferior.read_memory(node_addr, self.header_size))
        parent, position, start, count, max_count = struct.unpack(self.header_fmt, raw)
        is_leaf = max_count != 0
        return parent, position, start, count, max_count, is_leaf

    def read_children(self, inferior, node_addr, num_children):
        total_bytes = num_children * self.ptr_size
        raw = bytes(inferior.read_memory(node_addr + self.offset_children, total_bytes))
        fmt = f"{self.endian}{num_children}{_uint_struct_fmt(self.ptr_size)}"
        return struct.unpack(fmt, raw)

    def read_slot(self, node_addr, index):
        addr = node_addr + self.offset_values + index * self.slot_size
        slot_val = gdb.Value(addr).cast(self.slot_ptr_type).dereference()
        if self.is_map_slot:
            return slot_val["value"]
        return slot_val


def _extract_btree_root(tree_val, node_ptr_type):
    """Extract root btree_node* from std::tuple<key_compare, allocator_type, node_type*>."""
    target_t = _strip_type(node_ptr_type)
    root_val = _find_field_of_type(tree_val["root_"], target_t)
    if root_val is not None:
        return int(root_val)
    return None


def _validate_btree(val):
    """Return (ok, size, root_addr, layout) for a phmap::btree_* container."""
    try:
        tree = val["tree_"]
        size = int(tree["size_"])
        rightmost = tree["rightmost_"]
        rightmost_addr = int(rightmost)
    except gdb.error:
        return False, 0, 0, None

    if size < 0 or rightmost_addr == 0:
        return False, 0, 0, None

    root_addr = _extract_btree_root(tree, rightmost.type)
    if root_addr is None or root_addr == 0:
        return False, 0, 0, None

    try:
        layout = _BtreeLayout(rightmost.type)
    except (gdb.error, RuntimeError, ValueError):
        return False, 0, 0, None

    # Sanity-check the root node header so uninitialized stack objects are caught safely
    try:
        inferior = gdb.selected_inferior()
        _, _, _, count, max_count, is_leaf = layout.read_header(inferior, root_addr)
    except gdb.MemoryError:
        return False, 0, 0, None

    if count > layout.k_node_values:
        return False, 0, 0, None
    if is_leaf and max_count > layout.k_node_values:
        return False, 0, 0, None
    if size == 0 and count != 0:
        return False, 0, 0, None
    if size > 0 and count == 0:
        return False, 0, 0, None

    return True, size, root_addr, layout


def _btree_iter(val):
    """Lazily yield elements in sorted order via iterative in-order B-tree traversal."""
    ok, size, root_addr, layout = _validate_btree(val)
    if not ok or size == 0:
        return

    inferior = gdb.selected_inferior()

    def _make_frame(node_addr):
        _, _, _, count, max_count, is_leaf = layout.read_header(inferior, node_addr)
        if count > layout.k_node_values:
            return None
        if is_leaf and max_count > layout.k_node_values:
            return None
        children = None if is_leaf else layout.read_children(inferior, node_addr, count + 1)
        return [node_addr, is_leaf, count, 0, children]

    try:
        root_frame = _make_frame(root_addr)
    except gdb.MemoryError:
        return
    if root_frame is None:
        return

    stack = [root_frame]
    visited = {root_addr}
    yielded = 0

    while stack and yielded < size:
        frame = stack[-1]
        node_addr, is_leaf, count, idx, children = frame

        if is_leaf:
            if idx < count:
                frame[3] = idx + 1
                try:
                    yield layout.read_slot(node_addr, idx)
                except gdb.MemoryError:
                    return
                yielded += 1
            else:
                stack.pop()
        else:
            # Even states (2*i): descend into child i
            # Odd states  (2*i + 1): yield value i
            if idx > 2 * count:
                stack.pop()
                continue

            frame[3] = idx + 1
            if idx % 2 == 0:
                child_addr = children[idx // 2]
                if (
                    child_addr == 0
                    or child_addr in visited
                    or len(stack) >= _MAX_BTREE_DEPTH
                ):
                    return
                visited.add(child_addr)
                try:
                    child_frame = _make_frame(child_addr)
                except gdb.MemoryError:
                    return
                if child_frame is None:
                    return
                stack.append(child_frame)
            else:
                val_idx = idx // 2
                try:
                    yield layout.read_slot(node_addr, val_idx)
                except gdb.MemoryError:
                    return
                yielded += 1


class BtreeContainerPrinter:
    """Pretty-printer for phmap::btree_{set,multiset,map,multimap}."""

    def __init__(self, val, name, is_map):
        self.val = val
        self.name = name
        self.is_map = is_map

    def to_string(self):
        ok, size, _, _ = _validate_btree(self.val)
        if not ok:
            return f"{self.name} <uninitialized>"
        return f"{self.name} with {_plural_elements(size)}"

    def children(self):
        it = _btree_iter(self.val)
        return _iter_map_children(it) if self.is_map else _iter_set_children(it)

    def display_hint(self):
        return "map" if self.is_map else "array"


# ---------------------------------------------------------------------------
# Iterator, node_handle, and slot printers
# ---------------------------------------------------------------------------

def _elem_as_children(elem, is_map):
    if is_map:
        return [("first", elem["first"]), ("second", elem["second"])]
    return [("value", elem)]


class RawHashIteratorPrinter:
    """Pretty-printer for phmap::priv::raw_hash_set::(const_)iterator."""

    def __init__(self, val):
        self.val = val

    def _resolve(self):
        it = self.val
        tag = _type_tag(it.type)
        if tag.endswith("::const_iterator"):
            it = it["inner_"]
            tag = _type_tag(it.type)

        is_node = "NodeHash" in tag
        is_map = "MapPolicy" in tag

        ctrl_ptr = it["ctrl_"]
        ctrl_addr = int(ctrl_ptr)
        if ctrl_addr == 0:
            return "end() / unset", None, is_map

        try:
            ctrl_byte = bytes(gdb.selected_inferior().read_memory(ctrl_addr, 1))[0]
        except gdb.MemoryError:
            return "<unreadable>", None, is_map

        if ctrl_byte == 0xFF:  # kSentinel (-1)
            return "end()", None, is_map
        if ctrl_byte >= 0x80:  # kEmpty (-128) or kDeleted (-2)
            return "<invalidated>", None, is_map

        slot_ptr = it["slot_"]
        if int(slot_ptr) == 0:
            return "<invalid>", None, is_map

        try:
            elem = _unwrap_slot(slot_ptr.dereference(), is_node)
        except gdb.MemoryError:
            return "<unreadable>", None, is_map

        if elem is None:
            return "<invalid>", None, is_map

        return None, elem, is_map

    def to_string(self):
        status, _, _ = self._resolve()
        return status

    def children(self):
        status, elem, is_map = self._resolve()
        if status is not None or elem is None:
            return []
        return _elem_as_children(elem, is_map)


class ParallelHashIteratorPrinter:
    """Pretty-printer for phmap::priv::parallel_hash_set::(const_)iterator."""

    def __init__(self, val):
        self.val = val

    def _inner_printer(self):
        it = self.val
        tag = _type_tag(it.type)
        if tag.endswith("::const_iterator"):
            it = it["iter_"]
        if int(it["inner_"]) == 0:
            return None
        return RawHashIteratorPrinter(it["it_"])

    def to_string(self):
        inner = self._inner_printer()
        if inner is None:
            return "end()"
        return inner.to_string()

    def children(self):
        inner = self._inner_printer()
        if inner is None:
            return []
        return inner.children()


class BtreeIteratorPrinter:
    """Pretty-printer for phmap::priv::btree_iterator."""

    def __init__(self, val):
        self.val = val

    def _resolve(self):
        node_ptr = self.val["node"]
        node_addr = int(node_ptr)
        position = int(self.val["position"])

        if node_addr == 0:
            return "<uninitialized>", None, False

        try:
            layout = _BtreeLayout(node_ptr.type)
            _, _, _, count, max_count, is_leaf = layout.read_header(
                gdb.selected_inferior(), node_addr
            )
        except (gdb.error, gdb.MemoryError, RuntimeError, ValueError):
            return "<unreadable>", None, False

        if count > layout.k_node_values or (is_leaf and max_count > layout.k_node_values):
            return "<invalid>", None, layout.is_map_slot

        if position < 0 or position >= count:
            return "end()", None, layout.is_map_slot

        try:
            elem = layout.read_slot(node_addr, position)
        except gdb.MemoryError:
            return "<unreadable>", None, layout.is_map_slot

        return None, elem, layout.is_map_slot

    def to_string(self):
        status, _, _ = self._resolve()
        return status

    def children(self):
        status, elem, is_map = self._resolve()
        if status is not None or elem is None:
            return []
        return _elem_as_children(elem, is_map)


class NodeHandlePrinter:
    """Pretty-printer for phmap::priv::node_handle."""

    def __init__(self, val):
        self.val = val

    def _resolve(self):
        if not _is_optional_engaged(self.val["alloc_"]):
            return "empty", None, False

        t = _strip_type(self.val.type)
        tag = _type_tag(t)
        is_node = "NodeHash" in tag

        slot_type = None
        try:
            slot_type = _strip_type(gdb.lookup_type(f"{tag}::slot_type"))
        except gdb.error:
            for f in t.fields():
                if f.is_base_class:
                    btag = _type_tag(f.type)
                    try:
                        slot_type = _strip_type(gdb.lookup_type(f"{btag}::slot_type"))
                        break
                    except gdb.error:
                        pass

        if slot_type is None:
            return "<unknown slot_type>", None, False

        slot_addr = self.val["slot_space_"].address
        if slot_addr is None or int(slot_addr) == 0:
            return "<unreadable>", None, False

        try:
            slot_val = slot_addr.cast(slot_type.pointer()).dereference()
            elem = _unwrap_slot(slot_val, is_node)
        except gdb.MemoryError:
            return "<unreadable>", None, False

        if elem is None:
            return "<invalid>", None, False

        is_map = _is_map_slot_type(slot_type) or ("MapPolicy" in tag) or ("map_params" in tag)
        return None, elem, is_map

    def to_string(self):
        status, _, _ = self._resolve()
        return status

    def children(self):
        status, elem, is_map = self._resolve()
        if status is not None or elem is None:
            return []
        return _elem_as_children(elem, is_map)


class MapSlotTypePrinter:
    """Pretty-printer for phmap::priv::map_slot_type."""

    def __init__(self, val):
        self.val = val

    def children(self):
        v = self.val["value"]
        return [("first", v["first"]), ("second", v["second"])]


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def _make_hash_printer(name, is_map, is_node):
    return lambda val: HashContainerPrinter(val, name, is_map, is_node)


def _make_parallel_printer(name, is_map, is_node):
    return lambda val: ParallelHashContainerPrinter(val, name, is_map, is_node)


def _make_btree_printer(name, is_map):
    return lambda val: BtreeContainerPrinter(val, name, is_map)


def build_pretty_printer():
    pp = gdb.printing.RegexpCollectionPrettyPrinter("phmap")

    # Hash containers
    pp.add_printer("flat_hash_map", "^phmap::flat_hash_map<.*>$",
                   _make_hash_printer("phmap::flat_hash_map", True, False))
    pp.add_printer("flat_hash_set", "^phmap::flat_hash_set<.*>$",
                   _make_hash_printer("phmap::flat_hash_set", False, False))
    pp.add_printer("node_hash_map", "^phmap::node_hash_map<.*>$",
                   _make_hash_printer("phmap::node_hash_map", True, True))
    pp.add_printer("node_hash_set", "^phmap::node_hash_set<.*>$",
                   _make_hash_printer("phmap::node_hash_set", False, True))

    # Parallel hash containers
    pp.add_printer("parallel_flat_hash_map", "^phmap::parallel_flat_hash_map<.*>$",
                   _make_parallel_printer("phmap::parallel_flat_hash_map", True, False))
    pp.add_printer("parallel_flat_hash_set", "^phmap::parallel_flat_hash_set<.*>$",
                   _make_parallel_printer("phmap::parallel_flat_hash_set", False, False))
    pp.add_printer("parallel_node_hash_map", "^phmap::parallel_node_hash_map<.*>$",
                   _make_parallel_printer("phmap::parallel_node_hash_map", True, True))
    pp.add_printer("parallel_node_hash_set", "^phmap::parallel_node_hash_set<.*>$",
                   _make_parallel_printer("phmap::parallel_node_hash_set", False, True))

    # B-tree containers
    pp.add_printer("btree_map", "^phmap::btree_map<.*>$",
                   _make_btree_printer("phmap::btree_map", True))
    pp.add_printer("btree_multimap", "^phmap::btree_multimap<.*>$",
                   _make_btree_printer("phmap::btree_multimap", True))
    pp.add_printer("btree_set", "^phmap::btree_set<.*>$",
                   _make_btree_printer("phmap::btree_set", False))
    pp.add_printer("btree_multiset", "^phmap::btree_multiset<.*>$",
                   _make_btree_printer("phmap::btree_multiset", False))

    # Iterators
    pp.add_printer("raw_hash_iterator",
                   "^phmap::priv::raw_hash_set<.*>::(const_)?iterator$",
                   RawHashIteratorPrinter)
    pp.add_printer("parallel_hash_iterator",
                   "^phmap::priv::parallel_hash_set<.*>::(const_)?iterator$",
                   ParallelHashIteratorPrinter)
    pp.add_printer("btree_iterator",
                   "^phmap::priv::btree_iterator<.*>$",
                   BtreeIteratorPrinter)

    # Node handles and internal map slot union
    pp.add_printer("node_handle", "^phmap::priv::node_handle<.*>$", NodeHandlePrinter)
    pp.add_printer("map_slot_type", "^phmap::priv::map_slot_type<.*>$", MapSlotTypePrinter)

    return pp


def register_printers(objfile=None):
    gdb.printing.register_pretty_printer(
        objfile, build_pretty_printer(), replace=True
    )


register_printers(gdb.current_objfile())
