"""有界材质布局迁移：只支持已识别的 CBV、16B BindlessBuffer 和参数实例读取。

调用方显式提供旧/新布局并持有原 IR；此模块只返回独立文本，不管理 DXC 或游戏资源。
未知地址、aggregate 消费或布局末尾外读取均拒绝，不根据反射缺失推断未受影响。
"""
from dataclasses import dataclass
from functools import cache
import re

from .dxil_sources import ensure_graph, handle_sources, parse


# 布局描述参数区、纹理索引区和 GPBF 索引区；本次只允许末尾追加，不移动既有参数。
@dataclass(frozen=True)
class MaterialTailLayout:
    parameter_bytes: int
    texture_names: tuple[str, ...]
    gpbf_names: tuple[str, ...]
    # 材质数据中参数区之前的标记行（鬼武者 16，其余 0）；读取偏移已按参数区起点换算，标记读取为负偏移。
    header_bytes: int = 0

    def fields(self):
        return {name: self.parameter_bytes + index * 4
                for index, name in enumerate(self.texture_names + self.gpbf_names)}

    def offset_in(self, offset, target):
        if offset < 0 or offset % 4:
            raise ValueError('材质地址必须是非负的4字节对齐值。')
        if offset < self.parameter_bytes:
            return offset
        old_fields, new_fields = self.fields(), target.fields()
        name = next((key for key, value in old_fields.items() if value == offset), None)
        if name is None or name not in new_fields:
            raise ValueError(f'无法证明材质尾部偏移 {offset} 的资源身份。')
        return new_fields[name]


_RAW = r'call %dx.types.ResRet.i32 @dx.op.rawBufferLoad.i32\(i32 139, %dx.types.Handle (%\w+), i32 (%\w+), i32 (\d+), i8 \d+, i32 4\)'

# 材质数据中参数区之前的字节数，按打开的 MMTR 所属游戏设置（Document 打开时调用 set_material_header）。
# 只作用于 BindlessBuffer 与 heap CBV 读取；参数实例流与具名 UserMaterial 不含该行。
_MATERIAL_HEADER_BYTES = 0


def set_material_header(header_bytes):
    global _MATERIAL_HEADER_BYTES
    if header_bytes not in (0, 16, None):
        raise ValueError('材质数据标记行只支持 0、16 字节或未确定。')
    _MATERIAL_HEADER_BYTES = header_bytes


def material_header():
    return _MATERIAL_HEADER_BYTES


# RE4 的可见性缓冲/网格变体经 Instances 读取 BindlessBuffer 中的网格表，不是材质参数：
#   行 = ((((X >> 16) & 255) + 1) >> 1) + Instances[i].字节52 / 16
# （8 字节表头后每项 8 字节，按项号奇偶取 x 或 z），读出的子网格记录地址再 >> 4 读取后续行。
# 只有表行本身必定不是材质数据。反射与奇偶选择共同证明的 x/z 后续行仍按材质读取。
def _mesh_table_reads(definitions, origins, ir=''):
    def text(value):
        return definitions.get(value, {}).get('text', '')

    def buffer(handle):
        return origins.get(handle, {}).get('binding', {}).get('name')

    def mesh_row(value):
        shape = re.fullmatch(r'lshr i32 (%\w+), 1', text(value))
        shape = shape and re.fullmatch(r'add nuw nsw i32 (%\w+), 1', text(shape[1]))
        shape = shape and re.fullmatch(r'and i32 (%\w+), 255', text(shape[1]))
        return shape[1] if shape and re.fullmatch(r'lshr i32 %\w+, 16', text(shape[1])) else None

    def instance_base(value):
        shape = re.fullmatch(r'sdiv i32 (%\w+), 16', text(value))
        shape = shape and re.fullmatch(r'extractvalue %dx.types.ResRet.i32 (%\w+), 0', text(shape[1]))
        load = shape and re.fullmatch(_RAW, text(shape[1]))
        return load[0] if load and buffer(load[1]) == 'Instances' and load[3] == '52' else None

    loads = {value: load for value, row in definitions.items()
             if (load := re.fullmatch(_RAW, row['text'])) and buffer(load[1]) == 'BindlessBuffer' and load[3] == '0'}
    table_keys = {}
    for value, load in loads.items():
        add = re.fullmatch(r'add nsw i32 (%\w+), (%\w+)', text(load[2]))
        if add:
            for a, b in ((add[1], add[2]), (add[2], add[1])):
                key = mesh_row(a)
                instance = key and instance_base(b)
                if instance:
                    table_keys[value] = (key, instance)
    result = set(table_keys)

    # RE4 的 Instances.material 是表地址。表项由偏移 52 与子网格索引定位，
    # 同一索引的奇数项取 x、偶数项取 z；选出的字节地址再换算成材质行号。
    material_ptrs = set()
    if table_keys and 52 in _resource_fields(ir, _MATERIAL_FIELD).get('Instances', ()):
        for value, row in definitions.items():
            pick = re.fullmatch(r'select i1 (%\w+), i32 (%\w+), i32 (%\w+)', row['text'])
            if not pick:
                continue
            x = re.fullmatch(r'extractvalue %dx\.types\.ResRet\.i32 (%\w+), 0', text(pick[2]))
            z = re.fullmatch(r'extractvalue %dx\.types\.ResRet\.i32 (%\w+), 2', text(pick[3]))
            if not x or not z or x[1] != z[1] or x[1] not in table_keys:
                continue
            odd = re.fullmatch(r'icmp ne i32 (%\w+), 0', text(pick[1]))
            key, instance = table_keys[x[1]]
            if odd and text(odd[1]) == f'and i32 {key}, 1':
                if not (instance.endswith(', i8 1, i32 4)') and text(x[1]).endswith(', i8 15, i32 4)')):
                    raise ValueError('RE4 材质地址表的读取掩码未经验证。')
                material_ptrs.add(value)

    @cache
    def from_mesh(value):
        if value in material_ptrs:
            # 已证明的指针仅可直接换算成行号，不能据此推断另一层选择的两个分支。
            raise ValueError('RE4 材质地址再次参与选择，不能证明最终表基址。')
        lane = re.fullmatch(r'extractvalue %dx.types.ResRet.i32 (%\w+), [0-3]', text(value))
        if lane:
            return lane[1] in result
        pick = re.fullmatch(r'select i1 %\w+, i32 (%\w+), i32 (%\w+)', text(value))
        if not pick:
            return False
        # 两边都检查，避免左支未知时忽略右支的材质地址。
        left, right = from_mesh(pick[1]), from_mesh(pick[2])
        return left and right

    # 鬼武者：地址（字节）= ((((X >> 16) & 255) + 1) >> 1) << 4 + Instances[i].字节52，再 >> 4 为行；
    # 读出的 lane 是材质数据地址，其后的读取是材质读取，不做链式排除。
    oni = set()
    for value, load in loads.items():
        row = re.fullmatch(r'lshr i32 (%\w+), 4', text(load[2]))
        add = row and re.fullmatch(r'add(?: nuw)?(?: nsw)? i32 (%\w+), (%\w+)', text(row[1]))
        if not add:
            continue
        for a, b in ((add[1], add[2]), (add[2], add[1])):
            shift = re.fullmatch(r'shl(?: nuw)?(?: nsw)? i32 (%\w+), 4', text(a))
            lane = re.fullmatch(r'extractvalue %dx.types.ResRet.i32 (%\w+), 0', text(b))
            inst = lane and re.fullmatch(_RAW, text(lane[1]))
            if shift and mesh_row(shift[1]) and inst and buffer(inst[1]) == 'Instances' and inst[3] == '52':
                oni.add(value)

    changed = bool(result)
    while changed:
        # 每轮只复用本轮结果，上一轮刚证明的表项在本轮可充当下一级来源。
        from_mesh.cache_clear()
        changed = False
        for value, load in loads.items():
            if value in result:
                continue
            add = re.fullmatch(r'(?:add(?: nuw)?(?: nsw)?|or) i32 (%\w+), \d+', text(load[2]))
            base = re.fullmatch(r'lshr i32 (%\w+), 4', text(add[1] if add else load[2]))
            if base and base[1] in material_ptrs:
                if add and add[0].startswith('or '):
                    raise ValueError('RE4 材质表的 OR 地址未证明与加法等价。')
                continue
            if base and from_mesh(base[1]):
                result.add(value)
                changed = True
    return result | oni


_MATERIAL_FIELD = re.compile(r'^;\s+int material;\s+; Offset:\s+(\d+)\s*$', re.M)
_GEOMETRY_FIELD = re.compile(r'^;\s+u?int (?:geometry|geometryByteOffset);\s+; Offset:\s+(\d+)\s*$', re.M)
_BIND_INFO = re.compile(r'^; Resource bind info for (\w+)\s*$', re.M)
_FIELD_LOAD = re.compile(r'call %dx\.types\.ResRet\.i32 @dx\.op\.rawBufferLoad\.i32\(i32 139, '
                         r'%dx\.types\.Handle (%[\w.]+), i32 %[\w.]+, i32 (\d+), i8 1, i32 4\)')
_ROW_LOAD = re.compile(r'call %dx\.types\.ResRet\.i32 @dx\.op\.rawBufferLoad\.i32\(i32 139, '
                       r'%dx\.types\.Handle (%[\w.]+), i32 (%[\w.]+), i32 0, i8 \d+, i32 4\)')


def _resource_fields(ir, pattern):
    """仅在各资源自己的反射结构中查找具名字段。"""
    marks = list(_BIND_INFO.finditer(ir))
    stop = ir.find('; Resource Bindings:')
    fields = {}
    for i, mark in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else (stop if stop > mark.start() else len(ir))
        offsets = {int(offset) for offset in pattern.findall(ir[mark.start():end])}
        if offsets:
            fields[mark[1]] = offsets
    return fields


def geometry_fields(ir):
    """反射中各结构化资源元素的几何字段偏移，只认 geometry / geometryByteOffset。"""
    return _resource_fields(ir, _GEOMETRY_FIELD)


# RE9 光追与 meshlet：实例结构的 geometry* 字段给出几何记录在 BindlessBuffer 中的字节地址或 heap 下标。
# 返回几何读取的 load 集合：直接读取几何字段，以及地址为 (几何值 + k) >> 4 [+ k] 的 BindlessBuffer 行（可链式）。
# 这些行与材质数据共用 BindlessBuffer，但不是材质字段，迁移不能改写，覆盖检查也不能当作材质读取。
def geometry_loads(ir, definitions, origins):
    fields = geometry_fields(ir)
    if not fields:
        return set()

    def text(value):
        return definitions.get(value, {}).get('text', '')

    def binding(handle):
        return origins.get(handle, {}).get('binding', {}).get('name')

    loads = {value for value, row in definitions.items()
             if (field := _FIELD_LOAD.fullmatch(row['text'])) and int(field[2]) in fields.get(binding(field[1]), ())}

    def derived(value):
        lane = re.fullmatch(r'extractvalue %dx\.types\.ResRet\.i32 (%[\w.]+), [0-3]', text(value))
        return bool(lane and lane[1] in loads)

    changed = bool(loads)
    while changed:
        changed = False
        for value, row in definitions.items():
            load = value not in loads and _ROW_LOAD.fullmatch(row['text'])
            if not load or binding(load[1]) != 'BindlessBuffer':
                continue
            address = text(load[2])
            outer = re.fullmatch(r'(?:add(?: nuw)?(?: nsw)?|or) i32 (%[\w.]+), \d+', address)
            row_index = re.fullmatch(r'lshr i32 (%[\w.]+), 4', text(outer[1]) if outer else address)
            if not row_index:
                continue
            inner = re.fullmatch(r'add(?: nuw)?(?: nsw)? i32 (%[\w.]+), \d+', text(row_index[1]))
            if derived(inner[1] if inner else row_index[1]):
                loads.add(value)
                changed = True
    return loads


# 解析来源明确的三类读取；只有通过材质表/heap-CBV构造证明身份的句柄进入返回值。
def material_reads(ir, *, include_static=False, graph=None, header_bytes=None):
    header = material_header() if header_bytes is None else header_bytes
    if header is None:
        raise ValueError('无法确定材质头，请使用完整的 MMTR 资源版本后缀。')
    graph = ensure_graph(ir, graph)
    definitions, uses = graph.definitions, graph.uses
    origins = handle_sources(ir, definitions)
    for row in definitions.values():
        if not row['text'].startswith('call %dx.types.Handle @dx.op.annotateHandle('):
            continue
        annotated = re.fullmatch(
            r'call %dx.types.Handle @dx.op.annotateHandle\(i32 216, %dx.types.Handle (%\w+), '
            r'%dx.types.ResourceProperties \{ i32 13, i32 (\d+) \}\)', row['text'])
        if (annotated and '@dx.op.createHandleFromHeap' in definitions.get(annotated[1], {}).get('text', '')
                and int(annotated[2]) != 32768):
            raise ValueError('heap常量缓冲尺寸不是已验证的32768B材质布局。')
    handles = {key: 'cb' for key, row in definitions.items()
               if row['text'].startswith('call %dx.types.Handle @dx.op.annotateHandle(') and re.fullmatch(
        r'call %dx.types.Handle @dx.op.annotateHandle\(i32 216, %dx.types.Handle %\w+, '
        r'%dx.types.ResourceProperties \{ i32 13, i32 32768 \}\)', row['text'])}
    for key in handles:
        parent = re.search(r'%dx.types.Handle (%\w+), %dx.types.ResourceProperties', definitions[key]['text'])[1]
        if '@dx.op.createHandleFromHeap' not in definitions.get(parent, {}).get('text', ''):
            raise ValueError('32768B常量缓冲不是已识别的heap材质句柄。')
    for key, origin in origins.items():
        name = origin.get('binding', {}).get('name')
        if name in ('BindlessBuffer', 'UserMaterialInstances'):
            handles[key] = 'raw' if name == 'BindlessBuffer' else 'instance'
        elif include_static and name == 'UserMaterial' and origin.get('binding', {}).get('resource_class') == 2:
            handles[key] = 'static'
    mesh = _mesh_table_reads(definitions, origins, ir) | geometry_loads(ir, definitions, origins)
    result = []
    for value, row in definitions.items():
        text = row['text']
        if value in mesh or not any(op in text for op in ('@dx.op.cbufferLoad', '@dx.op.rawBufferLoad', '@dx.op.bufferLoad')):
            continue
        hm = re.search(r'%dx.types.Handle (%\w+)', text)
        if not hm or hm[1] not in handles:
            continue
        kind = handles[hm[1]]
        register, base, stride = None, None, None
        # 自定义Shader可直接按float读取同一材质CB；地址证明和字段迁移与整数读取相同。
        cb = re.fullmatch(r'call %dx\.types\.CBufRet\.(i32|f32) @dx\.op\.cbufferLoadLegacy\.\1\(i32 59, %dx.types.Handle %\w+, i32 (\d+)\)', text)
        raw = re.fullmatch(r'call %dx.types.ResRet.i32 @dx.op.rawBufferLoad.i32\(i32 139, %dx.types.Handle %\w+, i32 (%\w+|\d+), i32 (0|undef), i8 (\d+), i32 4\)', text)
        legacy_raw = re.fullmatch(r'call %dx.types.ResRet.i32 @dx.op.bufferLoad.i32\(i32 68, %dx.types.Handle %\w+, i32 (%\w+|\d+), i32 (0)\)', text)
        if legacy_raw and kind == 'raw':
            # SM6.0 的 BindlessBuffer 以 bufferLoad 读取；仅接受反射证明的 uint4/16B 表。
            from inspect_mmtr import reflection
            reflected = reflection(ir)
            if not any(buffer['name'] == 'BindlessBuffer' and buffer['size'] == 16
                       for buffer in reflected['structured_buffers']):
                raise ValueError('旧式 BindlessBuffer 不是已验证的16B结构化表。')
            raw = legacy_raw
        if cb and kind in ('cb', 'static'):
            register = int(cb[2])
        elif raw and raw[1].isdigit():
            # 常量地址只接受参数实例流的0号实例（计算Shader常见）；是否越过参数区由迁移按布局判断。
            if kind != 'instance' or raw[2] != 'undef' or int(raw[1]) % 16:
                raise ValueError(f'未知材质读取：{text}')
            register = int(raw[1]) // 16
        elif raw:
            address = definitions[raw[1]]['text']
            add = re.fullmatch(r'(?:add(?: nuw)?(?: nsw)?|or) i32 (%\w+), (\d+)', address)
            base, relative = (add[1], int(add[2])) if add else (raw[1], 0)
            if kind == 'raw' and raw[2] == '0':
                if not re.fullmatch(r'lshr i32 %\w+, 4', definitions[base]['text']):
                    raise ValueError(f'未知材质表基址：{address}')
                register = relative
            elif kind == 'instance' and raw[2] == 'undef':
                # 步长为2的幂时编译器以shl代替mul；两者都按“实例索引×步长”记录，迁移时统一改写为mul。
                stride = re.fullmatch(r'(mul|shl)(?: nuw)?(?: nsw)? i32 (%\w+), (\d+)',
                                      definitions.get(base, {}).get('text', ''))
                if not stride or relative % 16 or (stride[1] == 'shl' and not 4 <= int(stride[3]) <= 16):
                    raise ValueError(f'未知参数实例地址：{address}')
                stride = {'ssa': base, 'index': stride[2], 'op': stride[1],
                          'bytes': int(stride[3]) if stride[1] == 'mul' else 1 << int(stride[3])}
                if address.startswith('or ') and relative >= (stride['bytes'] & -stride['bytes']):
                    raise ValueError('实例OR地址未证明与加法等价。')
                register = relative // 16
        if register is None:
            raise ValueError(f'未知材质读取：{text}')
        extracts = []
        aggregate = 'CBufRet.' + cb[1] if cb else 'ResRet.i32'
        for user in uses[value]:
            ex = re.fullmatch(r'extractvalue %dx.types.' + re.escape(aggregate) + ' ' + re.escape(value) + r', ([0-3])', user['text'])
            if not ex:
                raise ValueError(f'材质aggregate有未支持的消费者：{user["text"]}')
            # 材质数据的标记行之后才是参数区；参数实例流与具名 UserMaterial 不含标记行。
            shift = header if kind in ('raw', 'cb') else 0
            extracts.append({'ssa': user['value'], 'lane': int(ex[1]),
                             'offset': register * 16 + int(ex[1]) * 4 - shift})
        result.append({'ssa': value, 'text': text, 'kind': kind, 'register': register,
                       'base': base, 'stride': stride,
                       'address_ssa': raw[1] if raw and not raw[1].isdigit() else None,
                       'address_rhs': definitions[raw[1]]['text'] if raw and not raw[1].isdigit() else None,
                       'raw': raw.groups() if raw else None,
                       'extracts': extracts})
    return result


# 仅重写经来源证明的读取和参数实例步长；保留所有原计算/控制流，用新命名SSA避免重排编号。
def relocate_material_reads(ir, old, new, *, reads=None, relocation=None, graph=None):
    if old.parameter_bytes % 16 or new.parameter_bytes % 16 or (new.parameter_bytes < old.parameter_bytes and relocation is None):
        raise ValueError('只接受16字节对齐的参数区末尾扩容。')
    if relocation is not None and (relocation.old != old or relocation.new != new):
        raise ValueError('删除地址映射与源/最终布局不一致。')
    reads = (material_reads(ir, include_static=relocation is not None, header_bytes=old.header_bytes)
             if reads is None else reads)
    uses = ensure_graph(ir, graph).uses if relocation is not None else None
    replacements, changes, strides = {}, [], {}
    expected = {}
    # 每个SSA只索引一次，按行构造候选；不为每处迁移全文搜索/替换。
    lines = ir.splitlines(keepends=True)
    anchors = {}
    for line_index, line in enumerate(lines):
        match = re.match(r'^  (%\w+) = ', line)
        if match:
            anchors.setdefault(match[1], []).append(line_index)

    def anchor(ssa):
        indexes = anchors.get(ssa, [])
        if len(indexes) != 1:
            raise ValueError('IR替换锚点不唯一。')
        index = indexes[0]
        if not lines[index].endswith('\n'):
            raise ValueError('IR替换锚点缺少换行。')
        return index, lines[index].rstrip('\r\n')

    # 同一会话可连续追加纹理和参数；前一次生成的SSA仍在IR中，后续必须分配新名称。
    used_names = set(re.findall(r'^\s*(%\w+)\s*=', ir, re.M))
    for read in reads:
        extracts = read['extracts']
        if relocation is not None:
            for extract in extracts:
                if not uses.get(extract['ssa']):
                    replacements[anchor(extract['ssa'])[0]] = ''
            extracts = [extract for extract in extracts if uses.get(extract['ssa'])]
            if not extracts:
                replacements[anchor(read['ssa'])[0]] = ''
                continue
        if read['kind'] == 'instance' and read['stride'] is None and relocation is None:
            # 常量地址：参数不移动，只要读取仍在原参数区内即无需改写；越界可能是折叠后的非0实例，拒绝。
            if any(ex['offset'] >= old.parameter_bytes for ex in read['extracts']):
                raise ValueError('参数实例常量地址超出原参数区，无法证明实例编号。')
            continue
        if read['kind'] == 'instance' and read['stride'] is not None:
            stride = read['stride']
            if stride['bytes'] != old.parameter_bytes:
                raise ValueError('实例步长与原参数区尺寸不一致。')
            strides[stride['ssa']] = stride
            if read['address_rhs'].startswith('or '):
                address = read['address_ssa']
                line_index, _ = anchor(address)
                replacements[line_index] = f'  {address} = ' + read['address_rhs'].replace('or ', 'add ', 1)
        wanted = {}
        for ex in extracts:
            if read['kind'] == 'instance' and relocation is None:
                if ex['offset'] >= old.parameter_bytes:
                    raise ValueError('参数实例流出现尾部资源读取，需单独证明其步长。')
                continue
            target = (relocation.offset_in(ex['offset'], instance=read['kind'] in ('instance', 'static'))
                      if relocation is not None else old.offset_in(ex['offset'], new))
            expected[ex['ssa']] = target
            if target != ex['offset']:
                wanted[ex['ssa']] = (ex, target)
        if not wanted:
            continue
        groups = sorted({target // 16 for _, target in wanted.values()})
        additions, group_names = [], {}
        # 偏移以参数区为起点；写回材质数据地址时加回标记行。
        row_shift = old.header_bytes // 16 if read['kind'] in ('raw', 'cb') else 0
        for reg in groups:
            stem = f'%mmtrReloc{read["ssa"][1:]}r{reg}'
            name, suffix = stem, 0
            while name in used_names or name + 'addr' in used_names:
                suffix += 1
                name = f'{stem}_{suffix}'
            used_names.update((name, name + 'addr'))
            group_names[reg] = name
            if read['kind'] in ('cb', 'static'):
                text = re.sub(r'i32 \d+\)$', f'i32 {reg + row_shift})', read['text'])
            elif read['kind'] == 'instance' and read['stride'] is None:
                text = read['text'].replace(f'i32 {read["raw"][0]},', f'i32 {reg*16},')
            else:
                address = name + 'addr'
                additions.append(f'  {address} = add i32 {read["base"]}, {reg*16 if read["kind"] == "instance" else reg + row_shift}')
                text = read['text'].replace(f'i32 {read["raw"][0]},', f'i32 {address},')
            additions.append(f'  {name} = {text}')
        line_index, line = anchor(read['ssa'])
        keep = line+'\n' if relocation is None or len(wanted) < len(extracts) else ''
        replacements[line_index] = keep+'\n'.join(additions)
        for ssa, (ex, target) in wanted.items():
            pattern = r'^  ' + re.escape(ssa) + r' = extractvalue (.*) ' + re.escape(read['ssa']) + r', [0-3](?:  ;.*)?$'
            line_index, line = anchor(ssa)
            match = re.fullmatch(pattern.removeprefix('^').removesuffix('$'), line)
            if not match:
                raise ValueError('IR取值锚点与已解析的材质读取不一致。')
            replacements[line_index] = f'  {ssa} = extractvalue {match[1]} {group_names[target//16]}, {target%16//4}'
            changes.append({'ssa': ssa, 'kind': read['kind'], 'old_offset': ex['offset'], 'new_offset': target})
    for ssa, stride in strides.items():
        line_index, line = anchor(ssa)
        rhs = line.split(' = ', 1)[1].split('  ;', 1)[0]
        if stride.get('op') == 'shl':
            # 新步长不一定是2的幂；去掉shl的无溢出标记，按普通乘法表达同一“索引×步长”。
            updated = f'mul i32 {stride["index"]}, {new.parameter_bytes}'
            if not re.fullmatch(r'shl(?: nuw)?(?: nsw)? i32 ' + re.escape(stride['index']) + r', \d+', rhs):
                raise ValueError('IR步长锚点与已解析的实例读取不一致。')
        else:
            updated = re.sub(r', ' + str(old.parameter_bytes) + r'$', f', {new.parameter_bytes}', rhs)
        replacements[line_index] = f'  {ssa} = {updated}'
    if not replacements:
        return ir, {'loads': len(reads), 'relocated_extracts': changes,
                    'instance_stride_ssa': sorted(strides), 'new_stride': new.parameter_bytes}
    ir = ''.join(replacements[i] + '\n' if i in replacements else line for i, line in enumerate(lines))
    # 独立解析迁移后的取值源，不以计划替代实际文本。
    before = {ex['ssa']: ex['offset'] for read in reads if read['kind'] != 'instance' for ex in read['extracts']}
    after_reads = material_reads(ir, include_static=relocation is not None, header_bytes=old.header_bytes)
    if relocation is not None:
        actual = {ex['ssa']: ex['offset'] for read in after_reads for ex in read['extracts']}
        if any(actual.get(ssa) != target for ssa, target in expected.items()):
            raise ValueError('删除迁移后的取值没有对应保留字段的新地址。')
        if any(read['stride'] and read['stride']['bytes'] != new.parameter_bytes
               for read in after_reads if read['kind'] == 'instance'):
            raise ValueError('删除迁移后的实例步长不一致。')
        return ir, {'loads': len(reads), 'relocated_extracts': changes,
                    'instance_stride_ssa': sorted(strides), 'new_stride': new.parameter_bytes}
    after = {ex['ssa']: ex['offset'] for read in after_reads if read['kind'] != 'instance' for ex in read['extracts']}
    if any(after.get(ssa) != old.offset_in(offset, new) for ssa, offset in before.items()):
        raise ValueError('实际IR中的原取值SSA没有迁移到预期逻辑字段。')
    return ir, {'loads': len(reads), 'relocated_extracts': changes,
                'instance_stride_ssa': sorted(strides), 'new_stride': new.parameter_bytes}
