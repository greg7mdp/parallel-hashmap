# LLDB formatters (summaries & synthetic children providers) for parallel-hashmap
# https://github.com/greg7mdp/parallel-hashmap
#
# Supports:
#   - Hash containers: flat_hash_{set,map}, node_hash_{set,map},
#       parallel_{flat,node}_hash_{set,map} (incl. pmr::* and parallel_*_m)
#   - B-tree containers: btree_{set,multiset,map,multimap} (incl. pmr::*)
#   - Iterators (iterator / const_iterator) for hash, parallel hash, and btree
#   - C++17 node handles (extract() return values) and map_slot_type
#
# Usage (in LLDB or ~/.lldbinit):
#   command script import /path/to/parallel-hashmap/phmap_lldb.py

import re
import struct
import lldb

_CTRL_CHUNK_SIZE = 4096
_MAX_BTREE_DEPTH = 64
_UINT_FMT = {1: "B", 2: "H", 4: "I", 8: "Q"}
_BTREE_TARGET_RE = re.compile(r",\s*(\d+)\s*,\s*(?:true|false|0|1)\s*>$")


def _align_up(n, align):
    return n if align <= 1 else (n + align - 1) & ~(align - 1)


def _endian(process):
    return ">" if process and process.GetByteOrder() == lldb.eByteOrderBig else "<"


def _non_synth(val):
    ns = val.GetNonSyntheticValue()
    return ns if ns and ns.IsValid() else val


def _unwrap(valobj):
    raw = _non_synth(valobj)
    if raw.TypeIsPointerType():
        if raw.GetValueAsUnsigned(0) == 0:
            return None
        raw = _non_synth(raw.Dereference())
    return raw if raw and raw.IsValid() else None


def _canon(sb_type):
    t = sb_type.GetUnqualifiedType()
    if t.IsReferenceType():
        t = t.GetDereferencedType().GetUnqualifiedType()
    return t.GetCanonicalType()


def _get_nested(val, *names):
    for n in names:
        if not val or not val.IsValid():
            return None
        val = val.GetChildMemberWithName(n)
    return val if val and val.IsValid() else None


def _is_map_slot(sb_type):
    return (_canon(sb_type).GetName() or "").startswith("phmap::priv::map_slot_type<")


def _find_method_ret(sb_type, name):
    if not sb_type or not sb_type.IsValid():
        return None
    ct = _canon(sb_type)
    for i in range(ct.GetNumberOfMemberFunctions()):
        fn = ct.GetMemberFunctionAtIndex(i)
        if fn.GetName() == name:
            rt = fn.GetReturnType()
            if rt and rt.IsValid():
                return rt
    for i in range(ct.GetNumberOfDirectBaseClasses()):
        rt = _find_method_ret(ct.GetDirectBaseClassAtIndex(i).GetType(), name)
        if rt is not None:
            return rt
    return None


def _resolve_elem_type(slot_type, is_node):
    ct = _canon(slot_type)
    if is_node:
        return ct.GetPointeeType()
    if _is_map_slot(ct):
        for i in range(ct.GetNumberOfFields()):
            f = ct.GetFieldAtIndex(i)
            if f.GetName() == "value":
                return f.GetType()
    return ct


def _type_align(sb_type, ptr_size, depth=0):
    if depth > 8 or not sb_type or not sb_type.IsValid():
        return 1
    ct = _canon(sb_type)
    if depth == 0 and hasattr(ct, "GetByteAlign"):
        a = ct.GetByteAlign()
        if a and a > 0:
            return a
    if ct.IsPointerType() or ct.IsReferenceType():
        return ptr_size
    if ct.IsArrayType():
        return _type_align(ct.GetArrayElementType(), ptr_size, depth + 1)
    nf, nb = ct.GetNumberOfFields(), ct.GetNumberOfDirectBaseClasses()
    if nf == 0 and nb == 0:
        sz, a = ct.GetByteSize(), 1
        while a * 2 <= sz and a * 2 <= ptr_size:
            a *= 2
        return a
    best = 1
    for i in range(nb):
        best = max(best, _type_align(ct.GetDirectBaseClassAtIndex(i).GetType(), ptr_size, depth + 1))
    for i in range(nf):
        best = max(best, _type_align(ct.GetFieldAtIndex(i).GetType(), ptr_size, depth + 1))
    return best


def _fmt_val(val):
    if not val or not val.IsValid():
        return "{?}"
    return val.GetSummary() or (val.GetValue() if val.GetValue() is not None else "{...}")


def _fmt_pair(pair_val):
    f, s = pair_val.GetChildMemberWithName("first"), pair_val.GetChildMemberWithName("second")
    return f"(first = {_fmt_val(f)}, second = {_fmt_val(s)})"


def _is_optional_engaged(opt_val):
    raw = _non_synth(opt_val)
    for path in (("_M_payload", "_M_engaged"), ("__engaged_",), ("_Has_value",), ("engaged_",)):
        c = _get_nested(raw, *path)
        if c is not None:
            return c.GetValueAsUnsigned(0) != 0

    def _walk(v, depth=0):
        if depth > 6:
            return None
        for i in range(v.GetNumChildren()):
            c = v.GetChildAtIndex(i)
            cn = c.GetName() or ""
            if "engaged" in cn or cn == "_Has_value":
                return c.GetValueAsUnsigned(0) != 0
            res = _walk(c, depth + 1)
            if res is not None:
                return res
        return None

    return bool(_walk(raw))


def _std_array_info(val):
    raw = _non_synth(val)
    for name in ("_M_elems", "__elems_", "_Elems"):
        arr = raw.GetChildMemberWithName(name)
        if arr and arr.IsValid() and arr.GetNumChildren() > 0:
            return arr, arr.GetNumChildren()
    for i in range(raw.GetNumChildren()):
        c = raw.GetChildAtIndex(i)
        if c and c.IsValid() and c.GetType().IsArrayType() and c.GetNumChildren() > 0:
            return c, c.GetNumChildren()
    n = val.GetNumChildren()
    return (val, n) if n > 0 else (None, 0)


# ---------------------------------------------------------------------------
# Shared synthetic provider bases
# ---------------------------------------------------------------------------

class _IndexedSynth:
    def __init__(self, valobj, internal_dict):
        self.valobj = valobj
        self._valid = False
        self._size = 0
        self.update()

    def has_children(self):
        return self._valid and self._size > 0

    def num_children(self, max_children=None):
        if not self._valid:
            return 0
        return min(self._size, max_children) if max_children is not None else self._size

    def get_child_index(self, name):
        try:
            idx = int(name.lstrip("[").rstrip("]"))
            return idx if 0 <= idx < self._size else -1
        except (ValueError, AttributeError):
            return -1


class _ElementSynth:
    def __init__(self, valobj, resolver):
        self.valobj = valobj
        self._resolver = resolver
        self._children = []
        self.update()

    def update(self):
        self._children = []
        status, elem, is_map = self._resolver(_unwrap(self.valobj))
        if status is not None or not elem or not elem.IsValid():
            return False
        if is_map:
            for k in ("first", "second"):
                c = elem.GetChildMemberWithName(k)
                if c and c.IsValid():
                    self._children.append(c)
        else:
            self._children.append(elem)
        return False

    def has_children(self):
        return len(self._children) > 0

    def num_children(self, max_children=None):
        n = len(self._children)
        return min(n, max_children) if max_children is not None else n

    def get_child_index(self, name):
        for i, c in enumerate(self._children):
            if c.GetName() == name:
                return i
        return -1

    def get_child_at_index(self, index):
        return self._children[index] if 0 <= index < len(self._children) else None


# ---------------------------------------------------------------------------
# Hash & parallel hash tables (unified)
# ---------------------------------------------------------------------------

def _validate_raw_hash(raw):
    if not raw or not raw.IsValid():
        return False, 0, 0, 0, None
    sv, cv, crv, slv = (raw.GetChildMemberWithName(k) for k in ("size_", "capacity_", "ctrl_", "slots_"))
    if not (sv.IsValid() and cv.IsValid() and crv.IsValid() and slv.IsValid()):
        return False, 0, 0, 0, None
    size, cap = sv.GetValueAsUnsigned(0), cv.GetValueAsUnsigned(0)
    ctrl_a, slots_a = crv.GetValueAsUnsigned(0), slv.GetValueAsUnsigned(0)
    if cap == 0:
        return size == 0, 0, 0, ctrl_a, slv
    if ((cap + 1) & cap) != 0 or size > cap or ctrl_a == 0 or slots_a == 0:
        return False, 0, 0, 0, None
    return True, size, cap, ctrl_a, slv


def _collect_hash_submaps(raw):
    """Return (ok, total_size, [(sz, cap, ctrl_addr, slots_addr), ...], first_slots_v)."""
    if not raw or not raw.IsValid():
        return False, 0, [], None
    sets_v = raw.GetChildMemberWithName("sets_")
    if sets_v and sets_v.IsValid():
        arr, n = _std_array_info(sets_v)
        if not arr or not (0 < n <= 4096):
            return False, 0, [], None
        total, submaps, first_sl = 0, [], None
        for i in range(n):
            inner = arr.GetChildAtIndex(i)
            sub = inner.GetChildMemberWithName("set_") if inner and inner.IsValid() else None
            ok, sz, cap, ctrl_a, slv = _validate_raw_hash(sub)
            if not ok:
                return False, 0, [], None
            if first_sl is None:
                first_sl = slv
            if sz > 0:
                submaps.append((sz, cap, ctrl_a, slv.GetValueAsUnsigned(0)))
                total += sz
        return True, total, submaps, first_sl

    ok, sz, cap, ctrl_a, slv = _validate_raw_hash(raw)
    if not ok:
        return False, 0, [], None
    submaps = [(sz, cap, ctrl_a, slv.GetValueAsUnsigned(0))] if sz > 0 else []
    return True, sz, submaps, slv


def hash_summary(valobj, internal_dict):
    raw = _unwrap(valobj)
    if raw is None:
        return "nullptr"
    ok, total, _, _ = _collect_hash_submaps(raw)
    return f"size={total}" if ok else "<uninitialized>"


class HashSyntheticProvider(_IndexedSynth):
    def update(self):
        self._valid, self._size = False, 0
        self._submaps, self._entries = [], []
        self._cur, self._scan, self._found = 0, 0, 0
        self._slot_size, self._elem_type, self._is_node = 0, None, False

        raw = _unwrap(self.valobj)
        ok, total, submaps, first_sl = _collect_hash_submaps(raw)
        if not ok:
            return False
        self._valid, self._size, self._submaps = True, total, submaps
        if total > 0 and first_sl is not None:
            st = first_sl.GetType().GetPointeeType()
            self._slot_size = st.GetByteSize()
            tname = _canon(raw.GetType()).GetName() or ""
            self._is_node = "node_hash_" in tname
            self._elem_type = _resolve_elem_type(st, self._is_node)
        return False

    def _scan_until(self, target):
        if len(self._entries) > target or not self._valid or self._size == 0:
            return
        proc = self.valobj.GetProcess()
        if not proc or not proc.IsValid():
            return
        err = lldb.SBError()
        while len(self._entries) <= target and self._cur < len(self._submaps):
            sz, cap, ctrl_a, slots_a = self._submaps[self._cur]
            if self._scan >= cap or self._found >= sz:
                self._cur, self._scan, self._found = self._cur + 1, 0, 0
                continue
            data = proc.ReadMemory(ctrl_a + self._scan, min(_CTRL_CHUNK_SIZE, cap - self._scan), err)
            if err.Fail() or not data:
                self._cur, self._scan, self._found = self._cur + 1, 0, 0
                continue
            base = self._scan
            for off, b in enumerate(data):
                if b < 0x80:
                    self._entries.append((slots_a, base + off))
                    self._found += 1
                    if self._found >= sz:
                        break
            self._scan += len(data)

    def get_child_at_index(self, index):
        if not self._valid or not (0 <= index < self._size):
            return None
        self._scan_until(index)
        if index >= len(self._entries):
            return None
        slots_a, slot_idx = self._entries[index]
        addr = slots_a + slot_idx * self._slot_size
        if self._is_node:
            err = lldb.SBError()
            addr = self.valobj.GetProcess().ReadPointerFromMemory(addr, err)
            if err.Fail() or addr == 0:
                return None
        return self.valobj.CreateValueFromAddress(f"[{index}]", addr, self._elem_type)


# ---------------------------------------------------------------------------
# B-tree layout, validation & synthetic provider
# ---------------------------------------------------------------------------

class _BtreeLayout:
    __slots__ = (
        "ptr_size", "elem_type", "slot_size", "offset_values", "offset_children",
        "k_node_values", "is_map", "endian", "header_fmt", "header_size", "ptr_char",
    )

    def __init__(self, target, process, node_ptr_type):
        node_ct = _canon(_canon(node_ptr_type).GetPointeeType())
        node_name = node_ct.GetName() or ""
        params_ct = _canon(node_ct.GetTemplateArgumentType(0))
        params_name = params_ct.GetName() or ""
        is_map_p = params_name.startswith("phmap::priv::map_params<")

        self.ptr_size = process.GetAddressByteSize() if process else _canon(node_ptr_type).GetByteSize()
        self.endian = _endian(process)
        self.ptr_char = _UINT_FMT[self.ptr_size]

        m = _BTREE_TARGET_RE.search(params_name)
        target_sz = int(m.group(1)) if m else 256

        slot_type = None
        ret = _find_method_ret(node_ct, "slot")
        if ret and ret.IsPointerType():
            slot_type = ret.GetPointeeType()
        if not slot_type or not slot_type.IsValid():
            slot_type = target.FindFirstType(f"{node_name}::slot_type")
        if not slot_type or not slot_type.IsValid():
            if is_map_p:
                k, v = params_ct.GetTemplateArgumentType(0).GetName(), params_ct.GetTemplateArgumentType(1).GetName()
                slot_type = target.FindFirstType(f"phmap::priv::map_slot_type<{k}, {v}>")
            else:
                slot_type = params_ct.GetTemplateArgumentType(0)
        if not slot_type or not slot_type.IsValid():
            raise ValueError(f"Could not resolve btree slot_type for {node_name}")

        st = _canon(slot_type)
        self.slot_size = st.GetByteSize()
        self.is_map = _is_map_slot(st) or is_map_p
        self.elem_type = _resolve_elem_type(st, False)

        ft = _find_method_ret(node_ct, "count") or target.FindFirstType(f"{node_name}::field_type")
        if ft and ft.IsValid():
            field_size = ft.GetByteSize()
        else:
            space = target_sz - (self.ptr_size + 4)
            field_size = 2 if (self.slot_size > 0 and space // self.slot_size > 255) else 1

        # Prefer compiler-exported enum constants (kSlotsOffset/kChildrenOffset/kNodeValues) when present.
        enums = {em.GetName(): em.GetValueAsUnsigned() for em in node_ct.enum_members}
        slots_off = enums.get("kSlotsOffset")
        if slots_off is None:
            slots_off = _align_up(self.ptr_size + 4 * field_size, _type_align(st, self.ptr_size))
        self.offset_values = slots_off

        k_nv = enums.get("kNodeValues")
        if k_nv is None:
            k_nv = max((target_sz - slots_off) // self.slot_size, 3) if self.slot_size > 0 else 3
        self.k_node_values = k_nv

        children_off = enums.get("kChildrenOffset")
        if children_off is None:
            children_off = _align_up(slots_off + self.slot_size * k_nv, self.ptr_size)
        self.offset_children = children_off

        self.header_fmt = f"{self.endian}{self.ptr_char}4{_UINT_FMT[field_size]}"
        self.header_size = struct.calcsize(self.header_fmt)

    def read_header(self, proc, addr):
        err = lldb.SBError()
        raw = proc.ReadMemory(addr, self.header_size, err)
        if err.Fail() or not raw or len(raw) < self.header_size:
            return None
        parent, pos, start, count, max_count = struct.unpack(self.header_fmt, raw)
        return parent, pos, start, count, max_count, max_count != 0

    def read_children(self, proc, addr, n):
        err = lldb.SBError()
        raw = proc.ReadMemory(addr + self.offset_children, n * self.ptr_size, err)
        if err.Fail() or not raw or len(raw) < n * self.ptr_size:
            return None
        return struct.unpack(f"{self.endian}{n}{self.ptr_char}", raw)

    def slot_addr(self, addr, idx):
        return addr + self.offset_values + idx * self.slot_size


def _validate_btree(raw):
    tree = _get_nested(raw, "tree_")
    if tree is None:
        return False, 0, 0, None
    sv, rmv = tree.GetChildMemberWithName("size_"), tree.GetChildMemberWithName("rightmost_")
    if not (sv.IsValid() and rmv.IsValid()):
        return False, 0, 0, None
    size, cur = sv.GetValueAsUnsigned(0), rmv.GetValueAsUnsigned(0)
    target, proc = raw.GetTarget(), raw.GetProcess()
    if cur == 0 or not target or not proc or not proc.IsValid():
        return False, 0, 0, None
    try:
        layout = _BtreeLayout(target, proc, rmv.GetType())
    except (ValueError, RuntimeError, KeyError):
        return False, 0, 0, None

    # Climb from rightmost_ via parent pointers until parent is a leaf (root's parent == leftmost).
    seen = set()
    for _ in range(_MAX_BTREE_DEPTH):
        if cur in seen:
            return False, 0, 0, None
        seen.add(cur)
        hdr = layout.read_header(proc, cur)
        if hdr is None:
            return False, 0, 0, None
        parent, _, _, count, max_count, is_leaf = hdr
        if count > layout.k_node_values or (is_leaf and max_count > layout.k_node_values) or parent == 0:
            return False, 0, 0, None
        phdr = layout.read_header(proc, parent)
        if phdr is None:
            return False, 0, 0, None
        if phdr[5]:
            return ((size == 0) == (count == 0)), size, cur, layout
        cur = parent
    return False, 0, 0, None


def btree_summary(valobj, internal_dict):
    raw = _unwrap(valobj)
    if raw is None:
        return "nullptr"
    ok, size, _, _ = _validate_btree(raw)
    return f"size={size}" if ok else "<uninitialized>"


class BtreeSyntheticProvider(_IndexedSynth):
    def _make_frame(self, proc, addr):
        hdr = self._layout.read_header(proc, addr)
        if hdr is None:
            return None
        _, _, _, count, max_count, is_leaf = hdr
        if count > self._layout.k_node_values or (is_leaf and max_count > self._layout.k_node_values):
            return None
        children = None if is_leaf else self._layout.read_children(proc, addr, count + 1)
        return None if (not is_leaf and children is None) else [addr, is_leaf, count, 0, children]

    def update(self):
        self._valid, self._size, self._layout = False, 0, None
        self._stack, self._visited, self._addrs = [], set(), []
        ok, size, root_a, layout = _validate_btree(_unwrap(self.valobj))
        if not ok:
            return False
        self._valid, self._size, self._layout = True, size, layout
        if size > 0:
            rf = self._make_frame(self.valobj.GetProcess(), root_a)
            if rf is not None:
                self._stack, self._visited = [rf], {root_a}
        return False

    def _advance_until(self, target):
        if len(self._addrs) > target or not self._valid or not self._stack:
            return
        proc = self.valobj.GetProcess()
        if not proc or not proc.IsValid():
            return
        while len(self._addrs) <= target and len(self._addrs) < self._size and self._stack:
            f = self._stack[-1]
            addr, is_leaf, count, idx, children = f
            if is_leaf:
                if idx < count:
                    f[3] = idx + 1
                    self._addrs.append(self._layout.slot_addr(addr, idx))
                else:
                    self._stack.pop()
            elif idx > 2 * count:
                self._stack.pop()
            else:
                f[3] = idx + 1
                if idx % 2 == 0:
                    child = children[idx // 2]
                    if child == 0 or child in self._visited or len(self._stack) >= _MAX_BTREE_DEPTH:
                        self._stack.clear()
                        return
                    self._visited.add(child)
                    cf = self._make_frame(proc, child)
                    if cf is None:
                        self._stack.clear()
                        return
                    self._stack.append(cf)
                else:
                    self._addrs.append(self._layout.slot_addr(addr, idx // 2))

    def get_child_at_index(self, index):
        if not self._valid or not (0 <= index < self._size):
            return None
        self._advance_until(index)
        if index >= len(self._addrs):
            return None
        return self.valobj.CreateValueFromAddress(f"[{index}]", self._addrs[index], self._layout.elem_type)


# ---------------------------------------------------------------------------
# Iterator, node_handle, and map_slot_type resolvers & formatters
# ---------------------------------------------------------------------------

def _resolve_raw_hash_iter(raw):
    if raw is None:
        return "nullptr", None, False
    tname = _canon(raw.GetType()).GetName() or ""
    if tname.endswith("::const_iterator"):
        raw = _get_nested(raw, "inner_")
        if raw is None:
            return "<invalid>", None, False
        tname = _canon(raw.GetType()).GetName() or ""
    is_node, is_map = "NodeHash" in tname, "MapPolicy" in tname
    ctrl_v = _get_nested(raw, "ctrl_")
    if ctrl_v is None:
        return "<invalid>", None, is_map
    ctrl_a = ctrl_v.GetValueAsUnsigned(0)
    if ctrl_a == 0:
        return "end() / unset", None, is_map
    proc, err = raw.GetProcess(), lldb.SBError()
    data = proc.ReadMemory(ctrl_a, 1, err)
    if err.Fail() or not data:
        return "<unreadable>", None, is_map
    if data[0] == 0xFF:
        return "end()", None, is_map
    if data[0] >= 0x80:
        return "<invalidated>", None, is_map
    slot_v = _get_nested(raw, "slot_")
    slot_a = slot_v.GetValueAsUnsigned(0) if slot_v else 0
    if slot_a == 0:
        return "<invalid>", None, is_map
    elem_t = _resolve_elem_type(slot_v.GetType().GetPointeeType(), is_node)
    if is_node:
        slot_a = proc.ReadPointerFromMemory(slot_a, err)
        if err.Fail() or slot_a == 0:
            return "<invalid>", None, is_map
    return None, raw.CreateValueFromAddress("value", slot_a, elem_t), is_map


def _resolve_parallel_iter(raw):
    if raw is None:
        return "nullptr", None, False
    if (_canon(raw.GetType()).GetName() or "").endswith("::const_iterator"):
        raw = _get_nested(raw, "iter_")
        if raw is None:
            return "<invalid>", None, False
    inner = _get_nested(raw, "inner_")
    if inner is None or inner.GetValueAsUnsigned(0) == 0:
        return "end()", None, False
    return _resolve_raw_hash_iter(raw.GetChildMemberWithName("it_"))


def _resolve_btree_iter(raw):
    if raw is None:
        return "nullptr", None, False
    nv, pv = _get_nested(raw, "node"), _get_nested(raw, "position")
    if nv is None or pv is None:
        return "<invalid>", None, False
    addr, pos = nv.GetValueAsUnsigned(0), pv.GetValueAsSigned(-1)
    if addr == 0:
        return "<uninitialized>", None, False
    proc = raw.GetProcess()
    try:
        layout = _BtreeLayout(raw.GetTarget(), proc, nv.GetType())
    except (ValueError, RuntimeError, KeyError):
        return "<unreadable>", None, False
    hdr = layout.read_header(proc, addr)
    if hdr is None:
        return "<unreadable>", None, layout.is_map
    _, _, _, count, max_count, is_leaf = hdr
    if count > layout.k_node_values or (is_leaf and max_count > layout.k_node_values):
        return "<invalid>", None, layout.is_map
    if not (0 <= pos < count):
        return "end()", None, layout.is_map
    return None, raw.CreateValueFromAddress("value", layout.slot_addr(addr, pos), layout.elem_type), layout.is_map


def _resolve_node_handle(raw):
    if raw is None:
        return "nullptr", None, False
    alloc = _get_nested(raw, "alloc_")
    if alloc is None or not _is_optional_engaged(alloc):
        return "empty", None, False
    ct, target = _canon(raw.GetType()), raw.GetTarget()
    tname = ct.GetName() or ""
    is_node = "NodeHash" in tname
    is_map = ("MapPolicy" in tname) or ("map_params" in tname)

    slot_type = None
    ret = _find_method_ret(ct, "slot")
    if ret and ret.IsPointerType():
        slot_type = ret.GetPointeeType()
    if not slot_type or not slot_type.IsValid():
        names = [tname] + [_canon(ct.GetDirectBaseClassAtIndex(i).GetType()).GetName()
                           for i in range(ct.GetNumberOfDirectBaseClasses())]
        for n in names:
            st = target.FindFirstType(f"{n}::slot_type")
            if st and st.IsValid():
                slot_type = st
                break

    elem_t = None
    if slot_type and slot_type.IsValid():
        is_map = is_map or _is_map_slot(slot_type)
        elem_t = _resolve_elem_type(slot_type, is_node)
    else:
        for arg_idx in (() if is_map else (0,)) + (2,):
            if ct.GetNumberOfTemplateArguments() > arg_idx:
                at = _canon(ct.GetTemplateArgumentType(arg_idx))
                if at.IsValid() and at.GetNumberOfTemplateArguments() >= 1:
                    elem_t = at.GetTemplateArgumentType(0)
                    if elem_t and elem_t.IsValid():
                        break
    if not elem_t or not elem_t.IsValid():
        return "<unknown value_type>", None, False

    sp = _get_nested(raw, "slot_space_")
    addr = sp.GetLoadAddress() if sp else lldb.LLDB_INVALID_ADDRESS
    if addr in (0, lldb.LLDB_INVALID_ADDRESS):
        return "<unreadable>", None, False
    if is_node:
        err = lldb.SBError()
        addr = raw.GetProcess().ReadPointerFromMemory(addr, err)
        if err.Fail() or addr == 0:
            return "<invalid>", None, is_map
    return None, raw.CreateValueFromAddress("value", addr, elem_t), is_map


def _resolve_map_slot(raw):
    if raw is None:
        return "nullptr", None, True
    v = _get_nested(raw, "value")
    return ("{?}", None, True) if v is None else (None, v, True)


def _elem_summary(valobj, resolver):
    status, elem, is_map = resolver(_unwrap(valobj))
    if status is not None:
        return status
    if not elem or not elem.IsValid():
        return "<invalid>"
    return _fmt_pair(elem) if is_map else _fmt_val(elem)


def raw_hash_iterator_summary(v, d): return _elem_summary(v, _resolve_raw_hash_iter)
def parallel_hash_iterator_summary(v, d): return _elem_summary(v, _resolve_parallel_iter)
def btree_iterator_summary(v, d): return _elem_summary(v, _resolve_btree_iter)
def node_handle_summary(v, d): return _elem_summary(v, _resolve_node_handle)
def map_slot_type_summary(v, d): return _elem_summary(v, _resolve_map_slot)


class RawHashIteratorSyntheticProvider(_ElementSynth):
    def __init__(self, v, d): super().__init__(v, _resolve_raw_hash_iter)

class ParallelHashIteratorSyntheticProvider(_ElementSynth):
    def __init__(self, v, d): super().__init__(v, _resolve_parallel_iter)

class BtreeIteratorSyntheticProvider(_ElementSynth):
    def __init__(self, v, d): super().__init__(v, _resolve_btree_iter)

class NodeHandleSyntheticProvider(_ElementSynth):
    def __init__(self, v, d): super().__init__(v, _resolve_node_handle)

class MapSlotTypeSyntheticProvider(_ElementSynth):
    def __init__(self, v, d): super().__init__(v, _resolve_map_slot)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

_REGISTRATIONS = (
    (r"^phmap::(parallel_)?(flat|node)_hash_(map|set)<.*>$", "hash_summary", "HashSyntheticProvider", True),
    (r"^phmap::btree_(map|set|multimap|multiset)<.*>$", "btree_summary", "BtreeSyntheticProvider", True),
    (r"^phmap::priv::raw_hash_set<.*>::(const_)?iterator$", "raw_hash_iterator_summary", "RawHashIteratorSyntheticProvider", False),
    (r"^phmap::priv::parallel_hash_set<.*>::(const_)?iterator$", "parallel_hash_iterator_summary", "ParallelHashIteratorSyntheticProvider", False),
    (r"^phmap::priv::btree_iterator<.*>$", "btree_iterator_summary", "BtreeIteratorSyntheticProvider", False),
    (r"^phmap::priv::node_handle<.*>$", "node_handle_summary", "NodeHandleSyntheticProvider", False),
    (r"^phmap::priv::map_slot_type<.*>$", "map_slot_type_summary", "MapSlotTypeSyntheticProvider", False),
)


def __lldb_init_module(debugger, internal_dict):
    mod = __name__
    for pattern, sfn, scls, expand in _REGISTRATIONS:
        exp = " --expand" if expand else ""
        debugger.HandleCommand(f'type summary add --regex "{pattern}" --python-function {mod}.{sfn}{exp} --category phmap')
        debugger.HandleCommand(f'type synthetic add --regex "{pattern}" --python-class {mod}.{scls} --category phmap')
    debugger.HandleCommand("type category enable phmap")
