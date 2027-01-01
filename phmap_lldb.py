# LLDB formatters (summaries & synthetic children providers) for parallel-hashmap
# https://github.com/greg7mdp/parallel-hashmap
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
#   Run in LLDB or add to $HOME/.lldbinit:
#     command script import /path/to/parallel-hashmap/phmap_lldb.py

import re
import struct
import lldb

_CTRL_CHUNK_SIZE = 4096
_MAX_BTREE_DEPTH = 64
_BTREE_TARGET_NODE_SIZE_RE = re.compile(r",\s*(\d+)\s*,\s*(?:true|false|0|1)\s*>$")


# ---------------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------------

def _align_up(n, align):
    if align <= 1:
        return n
    return (n + align - 1) & ~(align - 1)


def _is_valid_capacity(capacity):
    return capacity > 0 and ((capacity + 1) & capacity) == 0


def _endian_prefix(process):
    if process and process.GetByteOrder() == lldb.eByteOrderBig:
        return ">"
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
    return None


def _unwrap_valobj(valobj):
    """Return the non-synthetic, dereferenced SBValue (or None if null pointer)."""
    raw = valobj.GetNonSyntheticValue()
    if not raw or not raw.IsValid():
        raw = valobj
    if raw.TypeIsPointerType():
        if raw.GetValueAsUnsigned(0) == 0:
            return None
        raw = raw.Dereference()
        ns = raw.GetNonSyntheticValue()
        if ns and ns.IsValid():
            raw = ns
    return raw


def _canonical_type(sb_type):
    t = sb_type.GetUnqualifiedType()
    if t.IsReferenceType():
        t = t.GetDereferencedType().GetUnqualifiedType()
    return t.GetCanonicalType()


def _is_map_slot_type(sb_type):
    name = _canonical_type(sb_type).GetName() or ""
    return name.startswith("phmap::priv::map_slot_type<")


def _field_type_by_name(sb_type, field_name):
    ct = _canonical_type(sb_type)
    for i in range(ct.GetNumberOfFields()):
        f = ct.GetFieldAtIndex(i)
        if f.GetName() == field_name:
            return f.GetType()
    return None


def _find_member_return_type(sb_type, method_name):
    """Return the return SBType of a member function on sb_type or its direct bases."""
    if not sb_type or not sb_type.IsValid():
        return None
    ct = _canonical_type(sb_type)
    for i in range(ct.GetNumberOfMemberFunctions()):
        fn = ct.GetMemberFunctionAtIndex(i)
        if fn.GetName() == method_name:
            rt = fn.GetReturnType()
            if rt and rt.IsValid():
                return rt
    for i in range(ct.GetNumberOfDirectBaseClasses()):
        bt = ct.GetDirectBaseClassAtIndex(i).GetType()
        rt = _find_member_return_type(bt, method_name)
        if rt is not None:
            return rt
    return None


def _resolve_elem_type(slot_type, is_node):
    """Given a slot SBType, return the user value_type SBType."""
    ct = _canonical_type(slot_type)
    if is_node:
        return ct.GetPointeeType()
    if _is_map_slot_type(ct):
        ft = _field_type_by_name(ct, "value")
        if ft and ft.IsValid():
            return ft
    return ct


def _fallback_type_align(sb_type, ptr_size, depth=0):
    if depth > 8 or not sb_type or not sb_type.IsValid():
        return 1
    ct = _canonical_type(sb_type)
    if ct.IsPointerType() or ct.IsReferenceType():
        return ptr_size
    if ct.IsArrayType():
        return _fallback_type_align(ct.GetArrayElementType(), ptr_size, depth + 1)

    n_fields = ct.GetNumberOfFields()
    n_bases = ct.GetNumberOfDirectBaseClasses()
    if n_fields == 0 and n_bases == 0:
        sz = ct.GetByteSize()
        if sz <= 1:
            return 1
        align = 1
        while align * 2 <= sz and align * 2 <= ptr_size:
            align *= 2
        return align

    max_align = 1
    for i in range(n_bases):
        b = ct.GetDirectBaseClassAtIndex(i)
        max_align = max(max_align, _fallback_type_align(b.GetType(), ptr_size, depth + 1))
    for i in range(n_fields):
        f = ct.GetFieldAtIndex(i)
        max_align = max(max_align, _fallback_type_align(f.GetType(), ptr_size, depth + 1))
    return max_align


def _type_align(sb_type, ptr_size):
    ct = _canonical_type(sb_type)
    if hasattr(ct, "GetByteAlign"):
        align = ct.GetByteAlign()
        if align and align > 0:
            return align
    return _fallback_type_align(ct, ptr_size)


def _format_val(val):
    """Format an SBValue concisely for inline summaries (works on primitives & aggregates)."""
    if not val or not val.IsValid():
        return "{?}"
    summary = val.GetSummary()
    if summary:
        return summary
    value = val.GetValue()
    if value is not None:
        return value
    return "{...}"


def _format_pair_summary(pair_val):
    first = pair_val.GetChildMemberWithName("first")
    second = pair_val.GetChildMemberWithName("second")
    return f"(first = {_format_val(first)}, second = {_format_val(second)})"


def _is_optional_engaged(opt_val):
    """Check whether a std::optional or phmap::optional holds a value."""
    raw = opt_val.GetNonSyntheticValue()
    if not raw or not raw.IsValid():
        raw = opt_val

    # libstdc++ std::optional: _M_payload._M_engaged
    payload = raw.GetChildMemberWithName("_M_payload")
    if payload and payload.IsValid():
        eng = payload.GetChildMemberWithName("_M_engaged")
        if eng and eng.IsValid():
            return eng.GetValueAsUnsigned(0) != 0

    # libc++ std::optional: __engaged_
    eng = raw.GetChildMemberWithName("__engaged_")
    if eng and eng.IsValid():
        return eng.GetValueAsUnsigned(0) != 0

    # phmap::optional (C++11/14): engaged_
    eng = raw.GetChildMemberWithName("engaged_")
    if eng and eng.IsValid():
        return eng.GetValueAsUnsigned(0) != 0

    # Fallback: recursive search for *engaged*
    def _find_engaged(val, depth=0):
        if depth > 6:
            return None
        for i in range(val.GetNumChildren()):
            c = val.GetChildAtIndex(i)
            cname = c.GetName() or ""
            if "engaged" in cname:
                return c.GetValueAsUnsigned(0) != 0
            res = _find_engaged(c, depth + 1)
            if res is not None:
                return res
        return None

    res = _find_engaged(raw)
    return bool(res) if res is not None else False


def _get_std_array_info(sets_valobj):
    """Return (array_valobj, length) for std::array across libstdc++, libc++, MSVC."""
    raw = sets_valobj.GetNonSyntheticValue()
    if raw and raw.IsValid():
        for field_name in ("_M_elems", "__elems_", "_Elems"):
            arr = raw.GetChildMemberWithName(field_name)
            if arr and arr.IsValid():
                n = arr.GetNumChildren()
                if n > 0:
                    return arr, n
        for i in range(raw.GetNumChildren()):
            c = raw.GetChildAtIndex(i)
            if c and c.IsValid() and c.GetType().IsArrayType():
                n = c.GetNumChildren()
                if n > 0:
                    return c, n

    # Fallback to synthetic std::array view
    n = sets_valobj.GetNumChildren()
    if n > 0:
        return sets_valobj, n
    return None, 0


def _find_child_of_type(val, target_type_name, depth=0):
    """Recursively search non-synthetic children/bases for a member matching target_type_name."""
    if depth > 12 or not val or not val.IsValid():
        return None
    for i in range(val.GetNumChildren()):
        c = val.GetChildAtIndex(i)
        if not c or not c.IsValid():
            continue
        if _canonical_type(c.GetType()).GetName() == target_type_name:
            return c
        res = _find_child_of_type(c, target_type_name, depth + 1)
        if res is not None:
            return res
    return None


def _parse_child_index(name, size):
    try:
        idx = int(name.lstrip("[").rstrip("]"))
        if 0 <= idx < size:
            return idx
    except (ValueError, AttributeError):
        pass
    return -1


# ---------------------------------------------------------------------------
# Hash table helpers, summaries, and synthetic providers
# ---------------------------------------------------------------------------

def _validate_raw_hash_set(raw):
    """Validate raw_hash_set invariants; returns (ok, size, capacity, ctrl_addr, slots_val)."""
    if raw is None or not raw.IsValid():
        return False, 0, 0, 0, None

    size_v = raw.GetChildMemberWithName("size_")
    cap_v = raw.GetChildMemberWithName("capacity_")
    ctrl_v = raw.GetChildMemberWithName("ctrl_")
    slots_v = raw.GetChildMemberWithName("slots_")

    if not (size_v.IsValid() and cap_v.IsValid() and ctrl_v.IsValid() and slots_v.IsValid()):
        return False, 0, 0, 0, None

    size = size_v.GetValueAsUnsigned(0)
    capacity = cap_v.GetValueAsUnsigned(0)
    ctrl_addr = ctrl_v.GetValueAsUnsigned(0)
    slots_addr = slots_v.GetValueAsUnsigned(0)

    if capacity == 0:
        return size == 0, 0, 0, ctrl_addr, slots_v

    if not _is_valid_capacity(capacity):
        return False, 0, 0, 0, None
    if size > capacity:
        return False, 0, 0, 0, None
    if ctrl_addr == 0 or slots_addr == 0:
        return False, 0, 0, 0, None

    return True, size, capacity, ctrl_addr, slots_v


def _create_slot_child(parent_valobj, name, slots_addr, slot_idx, slot_size, elem_type, is_node):
    slot_addr = slots_addr + slot_idx * slot_size
    if is_node:
        process = parent_valobj.GetProcess()
        err = lldb.SBError()
        node_ptr = process.ReadPointerFromMemory(slot_addr, err)
        if err.Fail() or node_ptr == 0:
            return None
        return parent_valobj.CreateValueFromAddress(name, node_ptr, elem_type)
    return parent_valobj.CreateValueFromAddress(name, slot_addr, elem_type)


def hash_table_summary(valobj, internal_dict):
    raw = _unwrap_valobj(valobj)
    if raw is None:
        return "nullptr"
    ok, size, _, _, _ = _validate_raw_hash_set(raw)
    if not ok:
        return "<uninitialized>"
    return f"size={size}"


class HashTableSyntheticProvider:
    """Synthetic children provider for phmap::{flat,node}_hash_{map,set}."""

    def __init__(self, valobj, internal_dict):
        self.valobj = valobj
        self._valid = False
        self._size = 0
        self._capacity = 0
        self._ctrl_addr = 0
        self._slots_addr = 0
        self._slot_size = 0
        self._elem_type = None
        self._is_node = False
        self._cached_indices = []
        self._scan_pos = 0
        self.update()

    def update(self):
        self._valid = False
        self._size = 0
        self._capacity = 0
        self._ctrl_addr = 0
        self._slots_addr = 0
        self._slot_size = 0
        self._elem_type = None
        self._cached_indices = []
        self._scan_pos = 0

        raw = _unwrap_valobj(self.valobj)
        if raw is None:
            return False

        ok, size, capacity, ctrl_addr, slots_v = _validate_raw_hash_set(raw)
        if not ok:
            return False

        self._valid = True
        self._size = size
        self._capacity = capacity
        self._ctrl_addr = ctrl_addr

        if size == 0:
            return False

        self._slots_addr = slots_v.GetValueAsUnsigned(0)
        slot_type = slots_v.GetType().GetPointeeType()
        self._slot_size = slot_type.GetByteSize()
        type_name = _canonical_type(raw.GetType()).GetName() or ""
        self._is_node = "phmap::node_hash_" in type_name
        self._elem_type = _resolve_elem_type(slot_type, self._is_node)
        return False

    def has_children(self):
        return self._valid and self._size > 0

    def num_children(self, max_children=None):
        if not self._valid:
            return 0
        if max_children is not None:
            return min(self._size, max_children)
        return self._size

    def get_child_index(self, name):
        return _parse_child_index(name, self._size)

    def _scan_until(self, target_index):
        if len(self._cached_indices) > target_index:
            return
        if not self._valid or self._size == 0:
            return

        process = self.valobj.GetProcess()
        if not process or not process.IsValid():
            return

        err = lldb.SBError()
        while (
            len(self._cached_indices) <= target_index
            and len(self._cached_indices) < self._size
            and self._scan_pos < self._capacity
        ):
            chunk_len = min(_CTRL_CHUNK_SIZE, self._capacity - self._scan_pos)
            data = process.ReadMemory(self._ctrl_addr + self._scan_pos, chunk_len, err)
            if err.Fail() or not data:
                self._scan_pos = self._capacity
                return
            base = self._scan_pos
            for offset, byte in enumerate(data):
                # IsFull(ctrl_t c) <=> c >= 0 <=> unsigned byte < 0x80
                if byte < 0x80:
                    self._cached_indices.append(base + offset)
            self._scan_pos += len(data)

    def get_child_at_index(self, index):
        if not self._valid or index < 0 or index >= self._size:
            return None
        self._scan_until(index)
        if index >= len(self._cached_indices):
            return None
        return _create_slot_child(
            self.valobj,
            f"[{index}]",
            self._slots_addr,
            self._cached_indices[index],
            self._slot_size,
            self._elem_type,
            self._is_node,
        )


# ---------------------------------------------------------------------------
# Parallel hash table helpers, summary, and synthetic provider
# ---------------------------------------------------------------------------

def _collect_parallel_submaps(raw):
    """Validate and collect submap metadata: returns (ok, total_size, submaps, first_slots_v)."""
    if raw is None or not raw.IsValid():
        return False, 0, [], None

    sets_v = raw.GetChildMemberWithName("sets_")
    if not sets_v or not sets_v.IsValid():
        return False, 0, [], None

    arr, num_tables = _get_std_array_info(sets_v)
    if arr is None or num_tables <= 0 or num_tables > 4096:
        return False, 0, [], None

    total_size = 0
    submaps = []
    first_slots_v = None

    for i in range(num_tables):
        inner = arr.GetChildAtIndex(i)
        if not inner or not inner.IsValid():
            return False, 0, [], None
        sub = inner.GetChildMemberWithName("set_")
        ok, sz, cap, ctrl_addr, slots_v = _validate_raw_hash_set(sub)
        if not ok:
            return False, 0, [], None
        if first_slots_v is None:
            first_slots_v = slots_v
        if sz > 0:
            submaps.append((sz, cap, ctrl_addr, slots_v.GetValueAsUnsigned(0)))
            total_size += sz

    return True, total_size, submaps, first_slots_v


def parallel_hash_table_summary(valobj, internal_dict):
    raw = _unwrap_valobj(valobj)
    if raw is None:
        return "nullptr"
    ok, total_size, _, _ = _collect_parallel_submaps(raw)
    if not ok:
        return "<uninitialized>"
    return f"size={total_size}"


class ParallelHashTableSyntheticProvider:
    """Synthetic children provider for phmap::parallel_{flat,node}_hash_{map,set}."""

    def __init__(self, valobj, internal_dict):
        self.valobj = valobj
        self._valid = False
        self._size = 0
        self._submaps = []
        self._slot_size = 0
        self._elem_type = None
        self._is_node = False
        self._cached_entries = []  # list of (slots_addr, slot_idx)
        self._submap_cursor = 0
        self._scan_pos = 0
        self._submap_found = 0
        self.update()

    def update(self):
        self._valid = False
        self._size = 0
        self._submaps = []
        self._slot_size = 0
        self._elem_type = None
        self._cached_entries = []
        self._submap_cursor = 0
        self._scan_pos = 0
        self._submap_found = 0

        raw = _unwrap_valobj(self.valobj)
        if raw is None:
            return False

        ok, total_size, submaps, first_slots_v = _collect_parallel_submaps(raw)
        if not ok:
            return False

        self._valid = True
        self._size = total_size
        self._submaps = submaps

        if total_size == 0 or first_slots_v is None:
            return False

        slot_type = first_slots_v.GetType().GetPointeeType()
        self._slot_size = slot_type.GetByteSize()
        type_name = _canonical_type(raw.GetType()).GetName() or ""
        self._is_node = "phmap::parallel_node_hash_" in type_name
        self._elem_type = _resolve_elem_type(slot_type, self._is_node)
        return False

    def has_children(self):
        return self._valid and self._size > 0

    def num_children(self, max_children=None):
        if not self._valid:
            return 0
        if max_children is not None:
            return min(self._size, max_children)
        return self._size

    def get_child_index(self, name):
        return _parse_child_index(name, self._size)

    def _scan_until(self, target_index):
        if len(self._cached_entries) > target_index:
            return
        if not self._valid or self._size == 0:
            return

        process = self.valobj.GetProcess()
        if not process or not process.IsValid():
            return

        err = lldb.SBError()
        while (
            len(self._cached_entries) <= target_index
            and self._submap_cursor < len(self._submaps)
        ):
            sz, cap, ctrl_addr, slots_addr = self._submaps[self._submap_cursor]
            if self._scan_pos >= cap or self._submap_found >= sz:
                self._submap_cursor += 1
                self._scan_pos = 0
                self._submap_found = 0
                continue

            chunk_len = min(_CTRL_CHUNK_SIZE, cap - self._scan_pos)
            data = process.ReadMemory(ctrl_addr + self._scan_pos, chunk_len, err)
            if err.Fail() or not data:
                self._submap_cursor += 1
                self._scan_pos = 0
                self._submap_found = 0
                continue

            base = self._scan_pos
            for offset, byte in enumerate(data):
                if byte < 0x80:
                    self._cached_entries.append((slots_addr, base + offset))
                    self._submap_found += 1
                    if self._submap_found >= sz:
                        break
            self._scan_pos += len(data)

    def get_child_at_index(self, index):
        if not self._valid or index < 0 or index >= self._size:
            return None
        self._scan_until(index)
        if index >= len(self._cached_entries):
            return None
        slots_addr, slot_idx = self._cached_entries[index]
        return _create_slot_child(
            self.valobj,
            f"[{index}]",
            slots_addr,
            slot_idx,
            self._slot_size,
            self._elem_type,
            self._is_node,
        )


# ---------------------------------------------------------------------------
# B-tree helpers, summary, and synthetic provider
# ---------------------------------------------------------------------------

class _BtreeLayout:
    __slots__ = (
        "ptr_size",
        "field_size",
        "slot_type",
        "elem_type",
        "slot_size",
        "offset_fields",
        "offset_values",
        "offset_children",
        "k_node_values",
        "is_map",
        "endian",
        "header_fmt",
        "header_size",
    )

    def __init__(self, target, process, node_ptr_type):
        node_ptr_ct = _canonical_type(node_ptr_type)
        node_ct = _canonical_type(node_ptr_ct.GetPointeeType())
        node_name = node_ct.GetName() or ""
        params_ct = _canonical_type(node_ct.GetTemplateArgumentType(0))
        params_name = params_ct.GetName() or ""
        is_map_params = params_name.startswith("phmap::priv::map_params<")

        self.ptr_size = process.GetAddressByteSize() if process else node_ptr_ct.GetByteSize()
        self.endian = _endian_prefix(process)

        # TargetNodeSize (default 256)
        target_node_size = 256
        m = _BTREE_TARGET_NODE_SIZE_RE.search(params_name)
        if m:
            target_node_size = int(m.group(1))

        # Resolve slot_type
        slot_type = None
        slot_fn_ret = _find_member_return_type(node_ct, "slot")
        if slot_fn_ret and slot_fn_ret.IsValid() and slot_fn_ret.IsPointerType():
            slot_type = slot_fn_ret.GetPointeeType()
        if not slot_type or not slot_type.IsValid():
            slot_type = target.FindFirstType(f"{node_name}::slot_type")
        if not slot_type or not slot_type.IsValid():
            if is_map_params:
                k_name = params_ct.GetTemplateArgumentType(0).GetName()
                v_name = params_ct.GetTemplateArgumentType(1).GetName()
                slot_type = target.FindFirstType(f"phmap::priv::map_slot_type<{k_name}, {v_name}>")
            else:
                slot_type = params_ct.GetTemplateArgumentType(0)

        if not slot_type or not slot_type.IsValid():
            raise ValueError(f"Could not resolve btree slot_type for {node_name}")

        self.slot_type = _canonical_type(slot_type)
        self.slot_size = self.slot_type.GetByteSize()
        slot_align = _type_align(self.slot_type, self.ptr_size)
        self.is_map = _is_map_slot_type(self.slot_type) or is_map_params
        self.elem_type = _resolve_elem_type(self.slot_type, is_node=False)

        # Resolve field_type (uint8_t or uint16_t)
        field_t = _find_member_return_type(node_ct, "count")
        if not field_t or not field_t.IsValid():
            field_t = target.FindFirstType(f"{node_name}::field_type")
        if field_t and field_t.IsValid():
            field_size = field_t.GetByteSize()
        else:
            k_slot_space = target_node_size - (self.ptr_size + 4)
            field_size = 2 if (self.slot_size > 0 and k_slot_space // self.slot_size > 255) else 1

        self.field_size = field_size
        self.offset_fields = self.ptr_size
        self.offset_values = _align_up(self.offset_fields + 4 * field_size, slot_align)

        # Compute kNodeValues using exact NodeTargetValues binary search from btree.h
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

        p_fmt = _uint_struct_fmt(self.ptr_size)
        f_fmt = _uint_struct_fmt(field_size)
        self.header_fmt = f"{self.endian}{p_fmt}4{f_fmt}"
        self.header_size = struct.calcsize(self.header_fmt)

    def read_header(self, process, node_addr):
        err = lldb.SBError()
        raw = process.ReadMemory(node_addr, self.header_size, err)
        if err.Fail() or not raw or len(raw) < self.header_size:
            return None
        parent, position, start, count, max_count = struct.unpack(self.header_fmt, raw)
        is_leaf = max_count != 0
        return parent, position, start, count, max_count, is_leaf

    def read_children(self, process, node_addr, num_children):
        total_bytes = num_children * self.ptr_size
        err = lldb.SBError()
        raw = process.ReadMemory(node_addr + self.offset_children, total_bytes, err)
        if err.Fail() or not raw or len(raw) < total_bytes:
            return None
        fmt = f"{self.endian}{num_children}{_uint_struct_fmt(self.ptr_size)}"
        return struct.unpack(fmt, raw)

    def slot_address(self, node_addr, index):
        return node_addr + self.offset_values + index * self.slot_size


def _extract_btree_root(tree_val, node_ptr_type):
    """Extract root btree_node* address from std::tuple<key_compare, allocator_type, node_type*>."""
    root_tuple = tree_val.GetChildMemberWithName("root_")
    if not root_tuple or not root_tuple.IsValid():
        return None

    target_name = _canonical_type(node_ptr_type).GetName()

    # Fast path: LLDB's built-in std::tuple synthetic provider exposes [2]
    if root_tuple.GetNumChildren() >= 3:
        c2 = root_tuple.GetChildAtIndex(2)
        if c2 and c2.IsValid() and _canonical_type(c2.GetType()).GetName() == target_name:
            return c2.GetValueAsUnsigned(0)

    # Fallback: walk non-synthetic fields/base classes (libstdc++, libc++, etc.)
    raw_tuple = root_tuple.GetNonSyntheticValue()
    if not raw_tuple or not raw_tuple.IsValid():
        raw_tuple = root_tuple
    found = _find_child_of_type(raw_tuple, target_name)
    if found is not None:
        return found.GetValueAsUnsigned(0)
    return None


def _validate_btree(raw):
    """Validate phmap::btree_*; returns (ok, size, root_addr, layout)."""
    if raw is None or not raw.IsValid():
        return False, 0, 0, None

    tree = raw.GetChildMemberWithName("tree_")
    if not tree or not tree.IsValid():
        return False, 0, 0, None

    size_v = tree.GetChildMemberWithName("size_")
    rm_v = tree.GetChildMemberWithName("rightmost_")
    if not (size_v.IsValid() and rm_v.IsValid()):
        return False, 0, 0, None

    size = size_v.GetValueAsUnsigned(0)
    rm_addr = rm_v.GetValueAsUnsigned(0)
    if rm_addr == 0:
        return False, 0, 0, None

    root_addr = _extract_btree_root(tree, rm_v.GetType())
    if root_addr is None or root_addr == 0:
        return False, 0, 0, None

    target = raw.GetTarget()
    process = raw.GetProcess()
    if not target or not process or not process.IsValid():
        return False, 0, 0, None

    try:
        layout = _BtreeLayout(target, process, rm_v.GetType())
    except (ValueError, RuntimeError):
        return False, 0, 0, None

    header = layout.read_header(process, root_addr)
    if header is None:
        return False, 0, 0, None

    _, _, _, count, max_count, is_leaf = header
    if count > layout.k_node_values:
        return False, 0, 0, None
    if is_leaf and max_count > layout.k_node_values:
        return False, 0, 0, None
    if size == 0 and count != 0:
        return False, 0, 0, None
    if size > 0 and count == 0:
        return False, 0, 0, None

    return True, size, root_addr, layout


def btree_summary(valobj, internal_dict):
    raw = _unwrap_valobj(valobj)
    if raw is None:
        return "nullptr"
    ok, size, _, _ = _validate_btree(raw)
    if not ok:
        return "<uninitialized>"
    return f"size={size}"


class BtreeSyntheticProvider:
    """Synthetic children provider for phmap::btree_{set,multiset,map,multimap}."""

    def __init__(self, valobj, internal_dict):
        self.valobj = valobj
        self._valid = False
        self._size = 0
        self._layout = None
        self._stack = []
        self._visited = set()
        self._cached_addrs = []
        self.update()

    def _make_frame(self, process, node_addr):
        header = self._layout.read_header(process, node_addr)
        if header is None:
            return None
        _, _, _, count, max_count, is_leaf = header
        if count > self._layout.k_node_values:
            return None
        if is_leaf and max_count > self._layout.k_node_values:
            return None
        children = None
        if not is_leaf:
            children = self._layout.read_children(process, node_addr, count + 1)
            if children is None:
                return None
        return [node_addr, is_leaf, count, 0, children]

    def update(self):
        self._valid = False
        self._size = 0
        self._layout = None
        self._stack = []
        self._visited = set()
        self._cached_addrs = []

        raw = _unwrap_valobj(self.valobj)
        if raw is None:
            return False

        ok, size, root_addr, layout = _validate_btree(raw)
        if not ok:
            return False

        self._valid = True
        self._size = size
        self._layout = layout

        if size == 0:
            return False

        process = self.valobj.GetProcess()
        root_frame = self._make_frame(process, root_addr)
        if root_frame is not None:
            self._stack = [root_frame]
            self._visited = {root_addr}
        return False

    def has_children(self):
        return self._valid and self._size > 0

    def num_children(self, max_children=None):
        if not self._valid:
            return 0
        if max_children is not None:
            return min(self._size, max_children)
        return self._size

    def get_child_index(self, name):
        return _parse_child_index(name, self._size)

    def _advance_until(self, target_index):
        if len(self._cached_addrs) > target_index:
            return
        if not self._valid or not self._stack:
            return

        process = self.valobj.GetProcess()
        if not process or not process.IsValid():
            return

        while (
            len(self._cached_addrs) <= target_index
            and len(self._cached_addrs) < self._size
            and self._stack
        ):
            frame = self._stack[-1]
            node_addr, is_leaf, count, idx, children = frame

            if is_leaf:
                if idx < count:
                    frame[3] = idx + 1
                    self._cached_addrs.append(self._layout.slot_address(node_addr, idx))
                else:
                    self._stack.pop()
            else:
                if idx > 2 * count:
                    self._stack.pop()
                    continue

                frame[3] = idx + 1
                if idx % 2 == 0:
                    child_addr = children[idx // 2]
                    if (
                        child_addr == 0
                        or child_addr in self._visited
                        or len(self._stack) >= _MAX_BTREE_DEPTH
                    ):
                        self._stack.clear()
                        return
                    self._visited.add(child_addr)
                    child_frame = self._make_frame(process, child_addr)
                    if child_frame is None:
                        self._stack.clear()
                        return
                    self._stack.append(child_frame)
                else:
                    val_idx = idx // 2
                    self._cached_addrs.append(self._layout.slot_address(node_addr, val_idx))

    def get_child_at_index(self, index):
        if not self._valid or index < 0 or index >= self._size:
            return None
        self._advance_until(index)
        if index >= len(self._cached_addrs):
            return None
        return self.valobj.CreateValueFromAddress(
            f"[{index}]", self._cached_addrs[index], self._layout.elem_type
        )


# ---------------------------------------------------------------------------
# Iterator, node_handle, and map_slot_type helpers & formatters
# ---------------------------------------------------------------------------

def _resolve_raw_hash_iterator(raw):
    """Return (status_str_or_None, elem_valobj_or_None, is_map) for raw_hash_set::(const_)iterator."""
    if raw is None or not raw.IsValid():
        return "nullptr", None, False

    type_name = _canonical_type(raw.GetType()).GetName() or ""
    if type_name.endswith("::const_iterator"):
        inner = raw.GetChildMemberWithName("inner_")
        if not inner or not inner.IsValid():
            return "<invalid>", None, False
        raw = inner
        type_name = _canonical_type(raw.GetType()).GetName() or ""

    is_node = "NodeHash" in type_name
    is_map = "MapPolicy" in type_name

    ctrl_v = raw.GetChildMemberWithName("ctrl_")
    if not ctrl_v or not ctrl_v.IsValid():
        return "<invalid>", None, is_map

    ctrl_addr = ctrl_v.GetValueAsUnsigned(0)
    if ctrl_addr == 0:
        return "end() / unset", None, is_map

    process = raw.GetProcess()
    err = lldb.SBError()
    data = process.ReadMemory(ctrl_addr, 1, err)
    if err.Fail() or not data:
        return "<unreadable>", None, is_map

    ctrl_byte = data[0]
    if ctrl_byte == 0xFF:  # kSentinel (-1)
        return "end()", None, is_map
    if ctrl_byte >= 0x80:  # kEmpty (-128) or kDeleted (-2)
        return "<invalidated>", None, is_map

    slot_v = raw.GetChildMemberWithName("slot_")
    if not slot_v or not slot_v.IsValid():
        return "<invalid>", None, is_map

    slot_addr = slot_v.GetValueAsUnsigned(0)
    if slot_addr == 0:
        return "<invalid>", None, is_map

    slot_type = slot_v.GetType().GetPointeeType()
    elem_type = _resolve_elem_type(slot_type, is_node)

    if is_node:
        node_ptr = process.ReadPointerFromMemory(slot_addr, err)
        if err.Fail() or node_ptr == 0:
            return "<invalid>", None, is_map
        elem = raw.CreateValueFromAddress("value", node_ptr, elem_type)
    else:
        elem = raw.CreateValueFromAddress("value", slot_addr, elem_type)

    return None, elem, is_map


def _resolve_parallel_hash_iterator(raw):
    if raw is None or not raw.IsValid():
        return "nullptr", None, False

    type_name = _canonical_type(raw.GetType()).GetName() or ""
    if type_name.endswith("::const_iterator"):
        inner_it = raw.GetChildMemberWithName("iter_")
        if not inner_it or not inner_it.IsValid():
            return "<invalid>", None, False
        raw = inner_it

    inner_v = raw.GetChildMemberWithName("inner_")
    if not inner_v or not inner_v.IsValid() or inner_v.GetValueAsUnsigned(0) == 0:
        return "end()", None, False

    it_v = raw.GetChildMemberWithName("it_")
    return _resolve_raw_hash_iterator(it_v)


def _resolve_btree_iterator(raw):
    if raw is None or not raw.IsValid():
        return "nullptr", None, False

    node_v = raw.GetChildMemberWithName("node")
    pos_v = raw.GetChildMemberWithName("position")
    if not (node_v.IsValid() and pos_v.IsValid()):
        return "<invalid>", None, False

    node_addr = node_v.GetValueAsUnsigned(0)
    position = pos_v.GetValueAsSigned(-1)
    if node_addr == 0:
        return "<uninitialized>", None, False

    target = raw.GetTarget()
    process = raw.GetProcess()
    try:
        layout = _BtreeLayout(target, process, node_v.GetType())
    except (ValueError, RuntimeError):
        return "<unreadable>", None, False

    header = layout.read_header(process, node_addr)
    if header is None:
        return "<unreadable>", None, layout.is_map

    _, _, _, count, max_count, is_leaf = header
    if count > layout.k_node_values or (is_leaf and max_count > layout.k_node_values):
        return "<invalid>", None, layout.is_map

    if position < 0 or position >= count:
        return "end()", None, layout.is_map

    addr = layout.slot_address(node_addr, position)
    elem = raw.CreateValueFromAddress("value", addr, layout.elem_type)
    return None, elem, layout.is_map


def _resolve_node_handle(raw):
    if raw is None or not raw.IsValid():
        return "nullptr", None, False

    alloc_v = raw.GetChildMemberWithName("alloc_")
    if not alloc_v or not alloc_v.IsValid() or not _is_optional_engaged(alloc_v):
        return "empty", None, False

    ct = _canonical_type(raw.GetType())
    type_name = ct.GetName() or ""
    target = raw.GetTarget()
    is_node = "NodeHash" in type_name
    is_map = ("MapPolicy" in type_name) or ("map_params" in type_name)

    elem_type = None
    slot_type = None
    slot_fn_ret = _find_member_return_type(ct, "slot")
    if slot_fn_ret and slot_fn_ret.IsValid() and slot_fn_ret.IsPointerType():
        slot_type = slot_fn_ret.GetPointeeType()
    if not slot_type or not slot_type.IsValid():
        slot_type = target.FindFirstType(f"{type_name}::slot_type")
    if not slot_type or not slot_type.IsValid():
        for i in range(ct.GetNumberOfDirectBaseClasses()):
            base_name = _canonical_type(ct.GetDirectBaseClassAtIndex(i).GetType()).GetName()
            slot_type = target.FindFirstType(f"{base_name}::slot_type")
            if slot_type and slot_type.IsValid():
                break

    if slot_type and slot_type.IsValid():
        is_map = is_map or _is_map_slot_type(slot_type)
        elem_type = _resolve_elem_type(slot_type, is_node)
    else:
        # Fallback: derive value_type from template arguments (Policy / Alloc)
        if not is_map and ct.GetNumberOfTemplateArguments() >= 1:
            policy_t = _canonical_type(ct.GetTemplateArgumentType(0))
            if policy_t.IsValid() and policy_t.GetNumberOfTemplateArguments() >= 1:
                elem_type = policy_t.GetTemplateArgumentType(0)
        if (elem_type is None or not elem_type.IsValid()) and ct.GetNumberOfTemplateArguments() >= 3:
            alloc_t = _canonical_type(ct.GetTemplateArgumentType(2))
            if alloc_t.IsValid() and alloc_t.GetNumberOfTemplateArguments() >= 1:
                elem_type = alloc_t.GetTemplateArgumentType(0)

    if elem_type is None or not elem_type.IsValid():
        return "<unknown value_type>", None, False

    slot_space = raw.GetChildMemberWithName("slot_space_")
    if not slot_space or not slot_space.IsValid():
        return "<invalid>", None, False

    slot_addr = slot_space.GetLoadAddress()
    if slot_addr == lldb.LLDB_INVALID_ADDRESS or slot_addr == 0:
        return "<unreadable>", None, False

    if is_node:
        process = raw.GetProcess()
        err = lldb.SBError()
        node_ptr = process.ReadPointerFromMemory(slot_addr, err)
        if err.Fail() or node_ptr == 0:
            return "<invalid>", None, is_map
        elem = raw.CreateValueFromAddress("value", node_ptr, elem_type)
    else:
        elem = raw.CreateValueFromAddress("value", slot_addr, elem_type)

    return None, elem, is_map


def _summary_from_resolved(status, elem, is_map):
    if status is not None:
        return status
    if elem is None or not elem.IsValid():
        return "<invalid>"
    if is_map:
        return _format_pair_summary(elem)
    return _format_val(elem)


def raw_hash_iterator_summary(valobj, internal_dict):
    return _summary_from_resolved(*_resolve_raw_hash_iterator(_unwrap_valobj(valobj)))


def parallel_hash_iterator_summary(valobj, internal_dict):
    return _summary_from_resolved(*_resolve_parallel_hash_iterator(_unwrap_valobj(valobj)))


def btree_iterator_summary(valobj, internal_dict):
    return _summary_from_resolved(*_resolve_btree_iterator(_unwrap_valobj(valobj)))


def node_handle_summary(valobj, internal_dict):
    return _summary_from_resolved(*_resolve_node_handle(_unwrap_valobj(valobj)))


def map_slot_type_summary(valobj, internal_dict):
    raw = _unwrap_valobj(valobj)
    if raw is None:
        return "nullptr"
    val = raw.GetChildMemberWithName("value")
    if not val or not val.IsValid():
        return "{?}"
    return _format_pair_summary(val)


class _ElementSyntheticProvider:
    """Base synthetic provider exposing a single resolved element (first/second or value)."""

    def __init__(self, valobj, resolver):
        self.valobj = valobj
        self._resolver = resolver
        self._children = []
        self.update()

    def update(self):
        self._children = []
        raw = _unwrap_valobj(self.valobj)
        status, elem, is_map = self._resolver(raw)
        if status is not None or elem is None or not elem.IsValid():
            return False
        if is_map:
            first = elem.GetChildMemberWithName("first")
            second = elem.GetChildMemberWithName("second")
            if first and first.IsValid():
                self._children.append(first)
            if second and second.IsValid():
                self._children.append(second)
        else:
            self._children.append(elem)
        return False

    def has_children(self):
        return len(self._children) > 0

    def num_children(self, max_children=None):
        n = len(self._children)
        if max_children is not None:
            return min(n, max_children)
        return n

    def get_child_index(self, name):
        for i, c in enumerate(self._children):
            if c.GetName() == name:
                return i
        return -1

    def get_child_at_index(self, index):
        if 0 <= index < len(self._children):
            return self._children[index]
        return None


class RawHashIteratorSyntheticProvider(_ElementSyntheticProvider):
    def __init__(self, valobj, internal_dict):
        super().__init__(valobj, _resolve_raw_hash_iterator)


class ParallelHashIteratorSyntheticProvider(_ElementSyntheticProvider):
    def __init__(self, valobj, internal_dict):
        super().__init__(valobj, _resolve_parallel_hash_iterator)


class BtreeIteratorSyntheticProvider(_ElementSyntheticProvider):
    def __init__(self, valobj, internal_dict):
        super().__init__(valobj, _resolve_btree_iterator)


class NodeHandleSyntheticProvider(_ElementSyntheticProvider):
    def __init__(self, valobj, internal_dict):
        super().__init__(valobj, _resolve_node_handle)


class MapSlotTypeSyntheticProvider:
    """Synthetic children provider for phmap::priv::map_slot_type."""

    def __init__(self, valobj, internal_dict):
        self.valobj = valobj
        self._children = []
        self.update()

    def update(self):
        self._children = []
        raw = _unwrap_valobj(self.valobj)
        if raw is None:
            return False
        val = raw.GetChildMemberWithName("value")
        if val and val.IsValid():
            first = val.GetChildMemberWithName("first")
            second = val.GetChildMemberWithName("second")
            if first and first.IsValid():
                self._children.append(first)
            if second and second.IsValid():
                self._children.append(second)
        return False

    def has_children(self):
        return len(self._children) > 0

    def num_children(self, max_children=None):
        n = len(self._children)
        if max_children is not None:
            return min(n, max_children)
        return n

    def get_child_index(self, name):
        for i, c in enumerate(self._children):
            if c.GetName() == name:
                return i
        return -1

    def get_child_at_index(self, index):
        if 0 <= index < len(self._children):
            return self._children[index]
        return None


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

_REGISTRATIONS = (
    # (regex, summary_fn, synthetic_cls, expand_summary)
    # Hash containers (flat & node)
    (
        r"^phmap::(flat|node)_hash_(map|set)<.*>$",
        "hash_table_summary",
        "HashTableSyntheticProvider",
        True,
    ),
    # Parallel hash containers (flat & node)
    (
        r"^phmap::parallel_(flat|node)_hash_(map|set)<.*>$",
        "parallel_hash_table_summary",
        "ParallelHashTableSyntheticProvider",
        True,
    ),
    # B-tree containers
    (
        r"^phmap::btree_(map|set|multimap|multiset)<.*>$",
        "btree_summary",
        "BtreeSyntheticProvider",
        True,
    ),
    # Iterators
    (
        r"^phmap::priv::raw_hash_set<.*>::(const_)?iterator$",
        "raw_hash_iterator_summary",
        "RawHashIteratorSyntheticProvider",
        False,
    ),
    (
        r"^phmap::priv::parallel_hash_set<.*>::(const_)?iterator$",
        "parallel_hash_iterator_summary",
        "ParallelHashIteratorSyntheticProvider",
        False,
    ),
    (
        r"^phmap::priv::btree_iterator<.*>$",
        "btree_iterator_summary",
        "BtreeIteratorSyntheticProvider",
        False,
    ),
    # Node handles & map_slot_type
    (
        r"^phmap::priv::node_handle<.*>$",
        "node_handle_summary",
        "NodeHandleSyntheticProvider",
        False,
    ),
    (
        r"^phmap::priv::map_slot_type<.*>$",
        "map_slot_type_summary",
        "MapSlotTypeSyntheticProvider",
        False,
    ),
)


def __lldb_init_module(debugger, internal_dict):
    mod = __name__
    for pattern, summary_fn, synth_cls, expand in _REGISTRATIONS:
        if summary_fn:
            expand_flag = " --expand" if expand else ""
            debugger.HandleCommand(
                f'type summary add --regex "{pattern}" '
                f"--python-function {mod}.{summary_fn}{expand_flag} --category phmap"
            )
        if synth_cls:
            debugger.HandleCommand(
                f'type synthetic add --regex "{pattern}" '
                f"--python-class {mod}.{synth_cls} --category phmap"
            )
    debugger.HandleCommand("type category enable phmap")
