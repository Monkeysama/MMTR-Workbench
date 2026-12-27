"""可见性表的 x/z 地址经奇偶位选择后指向材质行。只用合成 DXIL 测试。"""
import unittest

from mmtr_editor.material_addresses import MaterialTailLayout, material_reads, relocate_material_reads
from mmtr_editor.material_usage import shader_input_reads
from test_re4_support import mesh_ir

FIELDS = '''; Resource bind info for Instances
; {
;   struct struct.BindlessMeshInstance
;   {
;       int geometry;                                 ; Offset:   48
;       int material;                                 ; Offset:   52
;   } $Element;                                       ; Offset:    0 Size:    96
; }
; Resource Bindings:
'''


def visible():
    text = mesh_ir().split('  %mat =')[0] + '''  %feedback = add i32 %rx, 0
  ret void
}
'''
    return FIELDS + text.replace('  %ptr =', '''  %low = and i32 %s16, 1
  %odd = icmp ne i32 %low, 0
  %ptr =''')


class VisibilityMaterialTests(unittest.TestCase):
    def test_lookup_table_not_a_parameter_but_following_read_is(self):
        rows = material_reads(visible(), header_bytes=0)
        self.assertEqual([(r['ssa'], r['register']) for r in rows], [('%rec', 2)])
        reads = shader_input_reads(visible())
        self.assertEqual(reads['errors'], [])
        self.assertEqual(reads['record'], {32})

    def test_moving_tail_keeps_mesh_lookup_and_select_intact(self):
        old = MaterialTailLayout(32, ('Mask',), ())
        new = MaterialTailLayout(48, ('Mask',), ())
        source = visible()
        edited, report = relocate_material_reads(source, old, new)
        self.assertEqual(edited.split('  %rec =')[0], source.split('  %rec =')[0])
        self.assertEqual(len(report['relocated_extracts']), 1)
        self.assertEqual(shader_input_reads(edited)['record'], {48})
        self.assertEqual(material_reads(edited, header_bytes=0)[-1]['extracts'][0]['offset'], 48)

    def test_lacks_reflection_or_selector_contract_keeps_prior_exclusion(self):
        for source in (visible().replace('int material;', 'int unrelated;'),
                       visible().replace('info for Instances', 'info for Other'),
                       visible().replace('Offset:   52', 'Offset:   56'),
                       visible().replace('i32 %s16, 1', 'i32 %other, 1'),
                       visible().replace('i32 %x, i32 %z', 'i32 %z, i32 %x'),
                       visible().replace('i32 %mesh, 2', 'i32 %mesh, 1')):
            with self.subTest(source=source):
                self.assertEqual(material_reads(source, header_bytes=0), [])

    def test_incomplete_masks_mixed_address_and_unproven_or_are_not_relocatable(self):
        mixed = '  %choice = select i1 %outer, i32 %ptr, i32 %x\n  %sub = lshr i32 %choice, 4'
        for source in (visible().replace('i32 52, i8 1', 'i32 52, i8 2'),
                       visible().replace('i32 %addr, i32 0, i8 15', 'i32 %addr, i32 0, i8 1'),
                       visible().replace('  %sub = lshr i32 %ptr, 4', mixed),
                       visible().replace('  %sub = lshr i32 %ptr, 4', mixed.replace('%ptr, i32 %x', '%other, i32 %ptr')),
                       visible().replace('add nuw nsw i32 %sub, 2', 'or i32 %sub, 2')):
            with self.subTest(source=source):
                self.assertNotEqual(source, visible())
                with self.assertRaises(ValueError):
                    material_reads(source, header_bytes=0)
                self.assertTrue(shader_input_reads(source)['errors'])

    def test_geometry_and_unknown_root_are_not_proven_by_adjacent_field(self):
        with self.assertRaises(ValueError):
            material_reads(visible().replace('i32 %i, i32 52', 'i32 %i, i32 60'), header_bytes=0)


if __name__ == '__main__':
    unittest.main()
