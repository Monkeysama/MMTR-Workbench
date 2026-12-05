"""保留成员删除写回：无语料核对 metadata，隔离 DXC 核对声明与回滚。"""
import os
from pathlib import Path
import struct
import unittest

from test_structure import fixture
from inspect_mmtr import reflection
from mmtr_editor.dxc_process import compile_hlsl, disassemble_shader
from mmtr_editor.hashes import murmur3_x86_32
from mmtr_editor.material_addresses import MaterialTailLayout
from mmtr_editor.material_process import extend_in_worker
from mmtr_editor.material_removal import plan_removal_layout
from mmtr_editor.model import Document, EditError
from mmtr_editor.removal_writer import remove_metadata

PATH = Path('MaterialShader/Master/reserved.mmtr.251112994')
RESERVE = 'CAPCOM_MATERIAL_RESERVE0'
PROPERTIES = (
    {'name': 'Value', 'offset': 0, 'byte_size': 12},
    {'name': 'Keep', 'offset': 16, 'byte_size': 16},
    {'name': 'Probe', 'offset': 32, 'byte_size': 16},
)
OLD = MaterialTailLayout(48, ('BaseMap',), ())
DXC = Path(os.environ.get('MMTR_DXC_PATH', 'C:/Software/Kiro/dxcompiler.dll'))


def reserved_source(properties=PROPERTIES, reserve_offset=12):
    """RE9 per-target 合成表；成员名称／载荷校验完整，假 bitcode 只供 metadata 测试。"""
    raw = fixture(header_layout='per-target')
    info = Document(raw, PATH).info
    prefix = bytearray(raw[:info['shader_start']])
    fields = sorted([*properties, {'name': RESERVE, 'offset': reserve_offset, 'byte_size': 4}],
                    key=lambda field: field['offset'])
    rows = []
    for field in fields:
        name = field['name'].encode('ascii')
        pointer = len(prefix)
        prefix.extend(name+b'\0')
        rows.append(struct.pack('<QIHH', pointer, murmur3_x86_32(name, 0xffffffff),
                                field['offset'], field['byte_size']))
    members = len(prefix)
    prefix.extend(b''.join(rows))
    for cb in info['metadata']['cbuffers']:
        struct.pack_into('<IIQ', prefix, cb['offset']+16, 48, len(rows), members)
    delta = len(prefix)-info['shader_start']
    struct.pack_into('<Q', prefix, info['shader_start_field'], len(prefix))
    for record in info['records']:
        for ref in record['shader_references']:
            struct.pack_into('<Q', prefix, record['offset']+ref['field'], ref['offset']+delta)
    return bytes(prefix)+raw[info['shader_start']:]


class ReservedMetadataTests(unittest.TestCase):
    def test_unused_tail_removal_preserves_reserved_row_and_offset(self):
        source = reserved_source()
        original = Document(source, PATH)
        old = next(m for m in original.info['metadata']['cbuffers'][0]['members'] if m['name'] == RESERVE)
        layout = plan_removal_layout(OLD, PROPERTIES, [{'action': 'parameter', 'name': 'Probe'}])
        candidate = remove_metadata(source, PATH, {'layout': layout.report()})
        reopened = Document(candidate, PATH)
        cb = reopened.info['metadata']['cbuffers'][0]
        self.assertEqual(cb['buffer_size'], 32)
        self.assertEqual(cb['member_count'], 3)
        self.assertEqual([(m['name'], m['byte_offset']) for m in cb['members']],
                         [('Value', 0), (RESERVE, 12), ('Keep', 16)])
        kept = next(m for m in cb['members'] if m['name'] == RESERVE)
        self.assertEqual(candidate[kept['offset']:kept['offset']+16], source[old['offset']:old['offset']+16])
        self.assertEqual(reopened.build()[0], candidate)
        self.assertFalse(reopened.integrity['name_hash_mismatches'])
        self.assertFalse(reopened.integrity['shader_trailer_mismatches'])

    def test_reserved_overlap_out_of_bounds_and_reordered_fields_reject(self):
        short_probe = [dict(p, byte_size=12) if p['name'] == 'Probe' else p for p in PROPERTIES]
        sparse = [dict(p, byte_size=4) for p in PROPERTIES]
        cases = [
            (PROPERTIES, 12, 'Value', '原位保留'),
            (short_probe, 44, 'Probe', '原位保留'),
            (sparse, 12, 'Value', '顺序'),
        ]
        for properties, offset, removed, reason in cases:
            with self.subTest(reserve_offset=offset, removed=removed, reason=reason):
                source = reserved_source(properties, offset)
                document = Document(source, PATH)
                layout = plan_removal_layout(OLD, properties, [{'action': 'parameter', 'name': removed}])
                with self.assertRaisesRegex(EditError, reason):
                    remove_metadata(source, PATH, {'layout': layout.report()})
                self.assertEqual(document.build()[0], source)
                self.assertFalse(document.dirty)


@unittest.skipUnless(DXC.is_file(), '原生 DXC 不可用（MMTR_DXC_PATH）')
class ReservedNativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        code = '''cbuffer UserMaterial:register(b0) {
float3 VAR_Value; float VAR_CAPCOM_MATERIAL_RESERVE0; float4 VAR_Keep; float4 VAR_Probe;
};
float4 main(float4 p:SV_Position):SV_Target{return VAR_Keep;}'''
        payload = compile_hlsl(str(DXC), code, 'main', 'ps_6_0')[0]
        document = Document(reserved_source(), PATH)
        document.replace_shader(0, payload, allow_interface_change=True)
        cls.source = document.build()[0]
        cls.material = {'property_block_size': 48, 'properties': list(PROPERTIES),
                        'textures': [{'name': 'BaseMap'}], 'gpbf': []}

    def test_native_removal_reopens_with_reserved_reflection_unchanged(self):
        document = Document(self.source, PATH)
        report = extend_in_worker(document, self.material, str(DXC), operation='remove',
                                  actions=[{'action': 'parameter', 'name': 'Probe'}])
        self.assertTrue(report['validation']['valid'])
        reopened = Document(document.build()[0], PATH)
        reflected = reflection(disassemble_shader(str(DXC), reopened.shader_bytes(0)))
        cb = next(cb for cb in reflected['cbuffers'] if cb['name'] == 'UserMaterial')
        self.assertEqual(cb['size'], 32)
        self.assertEqual([(v['name'], v['offset']) for v in cb['variables']],
                         [('VAR_Value', 0), ('VAR_'+RESERVE, 12), ('VAR_Keep', 16)])
        self.assertFalse(reopened.integrity['name_hash_mismatches'])
        self.assertFalse(reopened.integrity['shader_trailer_mismatches'])

    def test_native_reserved_overlap_rejects_without_document_changes(self):
        document = Document(self.source, PATH)
        with self.assertRaisesRegex(EditError, '原位保留'):
            extend_in_worker(document, self.material, str(DXC), operation='remove',
                             actions=[{'action': 'parameter', 'name': 'Value'}])
        self.assertEqual(document.build()[0], self.source)
        self.assertFalse(document.dirty)
