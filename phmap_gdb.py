# GDB pretty-printers for parallel-hashmap (https://github.com/greg7mdp/parallel-hashmap)
#
# Supports:
#   - Hash containers: flat_hash_{set,map}, node_hash_{set,map},
#       parallel_{flat,node}_hash_{set,map} (incl. pmr::* and parallel_*_m)
#   - B-tree containers: btree_{set,multiset,map,multimap} (incl. pmr::*)
#   - Iterators (iterator / const_iterator) for hash, parallel hash, and btree
#   - C++17 node handles (extract() return values) and map_slot_type
#
# Usage (in GDB or ~/.gdbinit):
#   source /path/to/parallel-hashmap/phmap_gdb.py

import struct
import gdb
import gdb.printing


def build_pretty_printer():
    """Build the phmap pretty-printer collection (self-contained so `source`ing
    multiple visualizer files into GDB's global namespace cannot collide)."""

    CTRL_CHUNK_SIZE = 4096
    MAX_BTREE_DEPTH = 64
    UINT_FMT = {1: "B", 2: "H", 4: "I", 8: "Q"}

    def align_up(n, align):
        return n if align <= 1 else (n + align - 1) & ~(align - 1)

    def strip_type(t):
        return t.unqualified().strip_typedefs()

    def type_tag(t):
        st = strip_type(t)
        return st.tag or str(st)

    def endian():
        try:
            return ">" if "big endian" in gdb.execute("show endian", to_string=True) else "<"
        except gdb.error:
            return "<"

    def get_nested(val, *names):
        for n in names:
            val = val[n]
        return val

    def strip_internal_typedefs(val):
        while val.type.code == gdb.TYPE_CODE_TYPEDEF:
            name = val.type.name or ""
            if name.endswith("::slot_type") or name.startswith(("std::remove_cv", "std::remove_reference")):
                val = val.cast(val.type.target())
            else:
                break
        return val

    def unwrap_slot(slot_val, is_node):
        if is_node:
            return None if int(slot_val) == 0 else strip_internal_typedefs(slot_val.dereference())
        if type_tag(slot_val.type).startswith("phmap::priv::map_slot_type<"):
            return slot_val["value"]
        return strip_internal_typedefs(slot_val)

    def is_optional_engaged(opt_val):
        for path in (("_M_payload", "_M_engaged"), ("__engaged_",), ("_Has_value",), ("engaged_",)):
            try:
                return bool(get_nested(opt_val, *path))
            except gdb.error:
                pass

        def _walk(v, depth=0):
            if depth > 6:
                return None
            for f in strip_type(v.type).fields():
                if f.is_base_class:
                    res = _walk(v.cast(f.type), depth + 1)
                    if res is not None:
                        return res
                elif f.name and ("engaged" in f.name or f.name == "_Has_value"):
                    return bool(v[f])
            return None

        return bool(_walk(opt_val))

    def std_array_elems(arr_val):
        t = strip_type(arr_val.type)
        for name in ("_M_elems", "__elems_", "_Elems"):
            try:
                elems = arr_val[name]
                lo, hi = strip_type(elems.type).range()
                return elems, hi - lo + 1
            except (gdb.error, RuntimeError):
                pass
        for f in t.fields():
            if not f.is_base_class and getattr(f, "bitpos", None) is not None:
                ft = strip_type(f.type)
                if ft.code == gdb.TYPE_CODE_ARRAY:
                    lo, hi = ft.range()
                    return arr_val[f], hi - lo + 1
        raise gdb.error(f"Could not locate elements array in {t}")

    # -- Hash & parallel hash tables ----------------------------------------

    def validate_raw_hash(val):
        try:
            size, cap = int(val["size_"]), int(val["capacity_"])
            ctrl, slots = val["ctrl_"], val["slots_"]
        except gdb.error:
            return False, 0, 0, None, None
        if cap == 0:
            return size == 0, 0, 0, ctrl, slots
        if cap < 0 or ((cap + 1) & cap) != 0 or size < 0 or size > cap or int(ctrl) == 0 or int(slots) == 0:
            return False, 0, 0, None, None
        return True, size, cap, ctrl, slots

    def raw_hash_iter(val, is_node):
        ok, size, cap, ctrl, slots = validate_raw_hash(val)
        if not ok or size == 0:
            return
        inf, ctrl_base, found, pos = gdb.selected_inferior(), int(ctrl), 0, 0
        while pos < cap and found < size:
            n = min(CTRL_CHUNK_SIZE, cap - pos)
            try:
                mem = bytes(inf.read_memory(ctrl_base + pos, n))
            except gdb.MemoryError:
                return
            for off, b in enumerate(mem):
                if b < 0x80:  # IsFull(ctrl_t c) <=> c >= 0
                    try:
                        elem = unwrap_slot(slots[pos + off], is_node)
                    except gdb.MemoryError:
                        return
                    if elem is not None:
                        yield elem
                    found += 1
                    if found >= size:
                        return
            pos += n

    def parallel_hash_info(val):
        try:
            elems, n = std_array_elems(val["sets_"])
        except gdb.error:
            return False, 0, None, 0
        if not (0 < n <= 4096):
            return False, 0, None, 0
        total = 0
        for i in range(n):
            try:
                ok, sz = validate_raw_hash(elems[i]["set_"])[:2]
            except gdb.error:
                return False, 0, None, 0
            if not ok:
                return False, 0, None, 0
            total += sz
        return True, total, elems, n

    def parallel_hash_iter(val, is_node):
        ok, total, elems, n = parallel_hash_info(val)
        if ok and total > 0:
            for i in range(n):
                yield from raw_hash_iter(elems[i]["set_"], is_node)

    # -- B-tree layout, validation & traversal ------------------------------

    def lookup_node_enum(node_tag, name):
        for expr in (f"'{node_tag}::{name}'", f"{node_tag}::{name}"):
            try:
                return int(gdb.parse_and_eval(expr))
            except (gdb.error, TypeError, ValueError):
                pass
        return None

    class BtreeLayout:
        __slots__ = (
            "ptr_size", "slot_ptr_type", "slot_size", "offset_values",
            "offset_children", "k_node_values", "is_map_slot",
            "endian", "header_fmt", "header_size", "ptr_char",
        )

        def __init__(self, node_ptr_type):
            node_ptr_t = strip_type(node_ptr_type)
            node_t = strip_type(node_ptr_t.target())
            node_tag = type_tag(node_t)
            params_t = strip_type(node_t.template_argument(0))
            is_map = type_tag(params_t).startswith("phmap::priv::map_params<")

            self.ptr_size = node_ptr_t.sizeof
            self.endian = endian()
            self.ptr_char = UINT_FMT[self.ptr_size]

            target_node_size = 256
            try:
                target_node_size = int(params_t.template_argument(4 if is_map else 3))
            except (gdb.error, RuntimeError, ValueError, TypeError):
                pass

            try:
                slot_type = strip_type(gdb.lookup_type(f"{node_tag}::slot_type"))
            except gdb.error:
                if is_map:
                    k_t, v_t = params_t.template_argument(0), params_t.template_argument(1)
                    slot_type = strip_type(gdb.lookup_type(f"phmap::priv::map_slot_type<{k_t}, {v_t}>"))
                else:
                    slot_type = strip_type(params_t.template_argument(0))

            self.slot_ptr_type = slot_type.pointer()
            self.slot_size = slot_type.sizeof
            self.is_map_slot = type_tag(slot_type).startswith("phmap::priv::map_slot_type<")

            try:
                field_size = strip_type(gdb.lookup_type(f"{node_tag}::field_type")).sizeof
            except gdb.error:
                space = target_node_size - (self.ptr_size + 4)
                field_size = 2 if (self.slot_size > 0 and space // self.slot_size > 255) else 1

            # Prefer compiler-exported enum constants (kSlotsOffset/kChildrenOffset/kNodeValues) when present.
            slots_off = lookup_node_enum(node_tag, "kSlotsOffset")
            if slots_off is None:
                slots_off = align_up(self.ptr_size + 4 * field_size, slot_type.alignof)
            self.offset_values = slots_off

            k_nv = lookup_node_enum(node_tag, "kNodeValues")
            if k_nv is None:
                k_nv = max((target_node_size - slots_off) // self.slot_size, 3) if self.slot_size > 0 else 3
            self.k_node_values = k_nv

            children_off = lookup_node_enum(node_tag, "kChildrenOffset")
            if children_off is None:
                children_off = align_up(slots_off + self.slot_size * k_nv, self.ptr_size)
            self.offset_children = children_off

            self.header_fmt = f"{self.endian}{self.ptr_char}4{UINT_FMT[field_size]}"
            self.header_size = struct.calcsize(self.header_fmt)

        def read_header(self, inf, addr):
            parent, pos, start, count, max_count = struct.unpack(
                self.header_fmt, bytes(inf.read_memory(addr, self.header_size))
            )
            return parent, pos, start, count, max_count, max_count != 0

        def read_children(self, inf, addr, n):
            raw = bytes(inf.read_memory(addr + self.offset_children, n * self.ptr_size))
            return struct.unpack(f"{self.endian}{n}{self.ptr_char}", raw)

        def read_slot(self, addr, idx):
            sv = gdb.Value(addr + self.offset_values + idx * self.slot_size).cast(self.slot_ptr_type).dereference()
            return sv["value"] if self.is_map_slot else sv

    def validate_btree(val):
        try:
            tree = val["tree_"]
            size, rm = int(tree["size_"]), tree["rightmost_"]
            cur = int(rm)
        except gdb.error:
            return False, 0, 0, None
        if size < 0 or cur == 0:
            return False, 0, 0, None
        try:
            layout = BtreeLayout(rm.type)
            inf = gdb.selected_inferior()
            # Climb from rightmost_ via parent pointers until parent is a leaf (root's parent == leftmost).
            seen = set()
            for _ in range(MAX_BTREE_DEPTH):
                if cur in seen:
                    return False, 0, 0, None
                seen.add(cur)
                parent, _, _, count, max_count, is_leaf = layout.read_header(inf, cur)
                if count > layout.k_node_values or (is_leaf and max_count > layout.k_node_values) or parent == 0:
                    return False, 0, 0, None
                if layout.read_header(inf, parent)[5]:
                    return ((size == 0) == (count == 0)), size, cur, layout
                cur = parent
        except (gdb.error, gdb.MemoryError, RuntimeError, ValueError, KeyError):
            pass
        return False, 0, 0, None

    def btree_iter(val):
        ok, size, root_addr, layout = validate_btree(val)
        if not ok or size == 0:
            return
        inf = gdb.selected_inferior()

        def _frame(addr):
            _, _, _, count, max_count, is_leaf = layout.read_header(inf, addr)
            if count > layout.k_node_values or (is_leaf and max_count > layout.k_node_values):
                return None
            children = None if is_leaf else layout.read_children(inf, addr, count + 1)
            return [addr, is_leaf, count, 0, children]

        try:
            root_f = _frame(root_addr)
        except gdb.MemoryError:
            return
        if root_f is None:
            return

        stack, visited, yielded = [root_f], {root_addr}, 0
        while stack and yielded < size:
            f = stack[-1]
            addr, is_leaf, count, idx, children = f
            if is_leaf:
                if idx < count:
                    f[3] = idx + 1
                    try:
                        yield layout.read_slot(addr, idx)
                    except gdb.MemoryError:
                        return
                    yielded += 1
                else:
                    stack.pop()
            elif idx > 2 * count:
                stack.pop()
            else:
                f[3] = idx + 1
                if idx % 2 == 0:
                    child = children[idx // 2]
                    if child == 0 or child in visited or len(stack) >= MAX_BTREE_DEPTH:
                        return
                    visited.add(child)
                    try:
                        cf = _frame(child)
                    except gdb.MemoryError:
                        return
                    if cf is None:
                        return
                    stack.append(cf)
                else:
                    try:
                        yield layout.read_slot(addr, idx // 2)
                    except gdb.MemoryError:
                        return
                    yielded += 1

    # -- Generic container & single-element printers ------------------------

    class ContainerPrinter:
        def __init__(self, val, name, is_map, info_fn, iter_fn):
            self.val, self.name, self.is_map = val, name, is_map
            self._info, self._iter = info_fn, iter_fn

        def to_string(self):
            ok, size = self._info(self.val)[:2]
            if not ok:
                return f"{self.name} <uninitialized>"
            return f"{self.name} with {'1 element' if size == 1 else f'{size} elements'}"

        def children(self):
            it = self._iter(self.val)
            if self.is_map:
                for i, e in enumerate(it):
                    yield (str(2 * i), e["first"])
                    yield (str(2 * i + 1), e["second"])
            else:
                for i, e in enumerate(it):
                    yield (str(i), e)

        def display_hint(self):
            return "map" if self.is_map else "array"

    class ElementPrinter:
        def __init__(self, val, resolver):
            self._status, self._elem, self._is_map = resolver(val)

        def to_string(self):
            return self._status

        def children(self):
            if self._status is not None or self._elem is None:
                return []
            if self._is_map:
                return [("first", self._elem["first"]), ("second", self._elem["second"])]
            return [("value", self._elem)]

    # -- Iterator, node_handle & map_slot_type resolvers --------------------

    def resolve_raw_hash_iter(val):
        tag = type_tag(val.type)
        if tag.endswith("::const_iterator"):
            val = val["inner_"]
            tag = type_tag(val.type)
        is_node, is_map = "NodeHash" in tag, "MapPolicy" in tag
        ctrl_addr = int(val["ctrl_"])
        if ctrl_addr == 0:
            return "end() / unset", None, is_map
        try:
            ctrl_b = bytes(gdb.selected_inferior().read_memory(ctrl_addr, 1))[0]
        except gdb.MemoryError:
            return "<unreadable>", None, is_map
        if ctrl_b == 0xFF:
            return "end()", None, is_map
        if ctrl_b >= 0x80:
            return "<invalidated>", None, is_map
        slot_ptr = val["slot_"]
        if int(slot_ptr) == 0:
            return "<invalid>", None, is_map
        try:
            elem = unwrap_slot(slot_ptr.dereference(), is_node)
        except gdb.MemoryError:
            return "<unreadable>", None, is_map
        return ("<invalid>", None, is_map) if elem is None else (None, elem, is_map)

    def resolve_parallel_iter(val):
        if type_tag(val.type).endswith("::const_iterator"):
            val = val["iter_"]
        if int(val["inner_"]) == 0:
            return "end()", None, False
        return resolve_raw_hash_iter(val["it_"])

    def resolve_btree_iter(val):
        node_ptr, pos = val["node"], int(val["position"])
        addr = int(node_ptr)
        if addr == 0:
            return "<uninitialized>", None, False
        try:
            layout = BtreeLayout(node_ptr.type)
            _, _, _, count, max_count, is_leaf = layout.read_header(gdb.selected_inferior(), addr)
        except (gdb.error, gdb.MemoryError, RuntimeError, ValueError, KeyError):
            return "<unreadable>", None, False
        if count > layout.k_node_values or (is_leaf and max_count > layout.k_node_values):
            return "<invalid>", None, layout.is_map_slot
        if pos < 0 or pos >= count:
            return "end()", None, layout.is_map_slot
        try:
            return None, layout.read_slot(addr, pos), layout.is_map_slot
        except gdb.MemoryError:
            return "<unreadable>", None, layout.is_map_slot

    def resolve_node_handle(val):
        if not is_optional_engaged(val["alloc_"]):
            return "empty", None, False
        t = strip_type(val.type)
        tag = type_tag(t)
        is_node = "NodeHash" in tag
        slot_type = None
        for candidate in [tag] + [type_tag(f.type) for f in t.fields() if f.is_base_class]:
            try:
                slot_type = strip_type(gdb.lookup_type(f"{candidate}::slot_type"))
                break
            except gdb.error:
                pass
        if slot_type is None:
            return "<unknown slot_type>", None, False
        addr = val["slot_space_"].address
        if addr is None or int(addr) == 0:
            return "<unreadable>", None, False
        try:
            elem = unwrap_slot(addr.cast(slot_type.pointer()).dereference(), is_node)
        except gdb.MemoryError:
            return "<unreadable>", None, False
        if elem is None:
            return "<invalid>", None, False
        is_map = type_tag(slot_type).startswith("phmap::priv::map_slot_type<") or "MapPolicy" in tag or "map_params" in tag
        return None, elem, is_map

    def resolve_map_slot(val):
        return None, val["value"], True

    # -- Registration -------------------------------------------------------

    pp = gdb.printing.RegexpCollectionPrettyPrinter("phmap")
    for kind, is_node in (("flat", False), ("node", True)):
        for suffix, is_map in (("map", True), ("set", False)):
            name = f"phmap::{kind}_hash_{suffix}"
            pp.add_printer(f"{kind}_hash_{suffix}", f"^{name}<.*>$",
                lambda v, n=name, m=is_map, nd=is_node: ContainerPrinter(
                    v, n, m, validate_raw_hash, lambda x, nd=nd: raw_hash_iter(x, nd)))
            pname = f"phmap::parallel_{kind}_hash_{suffix}"
            pp.add_printer(f"parallel_{kind}_hash_{suffix}", f"^{pname}<.*>$",
                lambda v, n=pname, m=is_map, nd=is_node: ContainerPrinter(
                    v, n, m, parallel_hash_info, lambda x, nd=nd: parallel_hash_iter(x, nd)))
    for suffix, is_map in (("map", True), ("multimap", True), ("set", False), ("multiset", False)):
        name = f"phmap::btree_{suffix}"
        pp.add_printer(f"btree_{suffix}", f"^{name}<.*>$",
            lambda v, n=name, m=is_map: ContainerPrinter(v, n, m, validate_btree, btree_iter))
    for pname, regex, resolver in (
        ("raw_hash_iterator", r"^phmap::priv::raw_hash_set<.*>::(const_)?iterator$", resolve_raw_hash_iter),
        ("parallel_hash_iterator", r"^phmap::priv::parallel_hash_set<.*>::(const_)?iterator$", resolve_parallel_iter),
        ("btree_iterator", r"^phmap::priv::btree_iterator<.*>$", resolve_btree_iter),
        ("node_handle", r"^phmap::priv::node_handle<.*>$", resolve_node_handle),
        ("map_slot_type", r"^phmap::priv::map_slot_type<.*>$", resolve_map_slot),
    ):
        pp.add_printer(pname, regex, lambda v, r=resolver: ElementPrinter(v, r))
    return pp


def register_printers(objfile=None):
    gdb.printing.register_pretty_printer(objfile, build_pretty_printer(), replace=True)


register_printers(gdb.current_objfile())
