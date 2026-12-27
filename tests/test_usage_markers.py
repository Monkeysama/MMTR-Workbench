"""读取统计应区分经 MDF 验证的模板标记与未知尾部，不改变删除分析的输入。"""
import unittest

from mmtr_editor.material_addresses import MaterialTailLayout
from mmtr_editor.material_usage import material_input_usage, shader_input_reads


class _Document:
    """只提供无文件的原始载荷与游戏身份。"""
    def __init__(self, shaders, game='MHWilds'):
        self.shaders = shaders
        self.game = game

    def current_info(self):
        return {'game': self.game, 'shaders': [{'index': i} for i in range(len(self.shaders))]}

    def shader_bytes(self, index):
        return self.shaders[index].encode()


LAYOUT = MaterialTailLayout(16, ('Mask',), ('Buffer',))
# MDF 中只登记一个 float，末尾留 12 字节空隙。标记计入成员分量数，不包含对齐空位。
MATERIAL = {'name': 'm', 'mmtrs': [], 'properties': [
    {'name': 'Opacity', 'offset': 0, 'byte_size': 4, 'count': 1}]}
GUARD = '''define void @main() {
  %heap = call %dx.types.Handle @dx.op.createHandleFromHeap(i32 218, i32 %descriptor, i1 false, i1 false)
  %cb = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle %heap, %dx.types.ResourceProperties { i32 13, i32 32768 })
  %row = call %dx.types.CBufRet.i32 @dx.op.cbufferLoadLegacy.i32(i32 59, %dx.types.Handle %cb, i32 2)
  %id = extractvalue %dx.types.CBufRet.i32 %row, 0
  %ok = icmp eq i32 %id, 263169
  ret void
}
'''
RAW = '''; BindlessBuffer texture struct r/o T0 t0 1
define void @raw() {
  %buf = call %dx.types.Handle @dx.op.createHandle(i32 57, i8 0, i32 0, i32 0, i1 false)
  %base = lshr i32 %addr, 4
  %idx = add nuw nsw i32 %base, 2
  %row = call %dx.types.ResRet.i32 @dx.op.rawBufferLoad.i32(i32 139, %dx.types.Handle %buf, i32 %idx, i32 0, i8 15, i32 4)
  %id = extractvalue %dx.types.ResRet.i32 %row, 0
  %ok = icmp ne i32 %id, 263169
  ret void
}
'''


def usage(*irs, material=MATERIAL, game='MHWilds'):
    return material_input_usage(_Document(irs, game), material, LAYOUT, bytes.decode)


class UsageMarkerTests(unittest.TestCase):
    def test_wilds_only_proven_markers_allow_complete_tail(self):
        for source in (GUARD, RAW, GUARD + RAW):
            with self.subTest(raw=source == RAW):
                report = usage(source, source)
                self.assertEqual(report['notes'], [])
                self.assertTrue(report['complete']['textures'])
                self.assertEqual(report['textures'][0]['state'], 'unused')
                self.assertEqual(report['gpbf'][0]['state'], 'unused')
                self.assertFalse(report['coverage']['deletion_supported'])
                self.assertEqual(report['coverage']['verified_marker_reads'], source.count('icmp '))
                self.assertEqual(report['shaders_analyzed'], 1)

    def test_non_marker_or_incomplete_evidence_remains_unknown(self):
        for source in (GUARD.replace('263169', '263172'),
                       RAW.replace('%base, 2', '%base, 3'),
                       RAW.replace('%row, 0', '%row, 1'),
                       GUARD.replace('  ret void', '  %extra = add i32 %id, 1\n  ret void'),
                       GUARD.replace('  ret void', '  %other = extractvalue %dx.types.CBufRet.i32 %row, 2\n  ret void'),
                       GUARD.replace('icmp eq', 'icmp ugt')):
            for shaders in ((source,), (GUARD, source), (source, GUARD)):
                with self.subTest(irs=shaders):
                    result = usage(*shaders)
                    self.assertFalse(result['complete']['textures'])
                    self.assertEqual(result['textures'][0]['state'], 'unknown')
                    self.assertTrue(result['notes'])

    def test_unproven_records_do_not_disappear_at_function_boundary(self):
        for source in (GUARD + RAW.replace('263169', '0'), RAW + GUARD.replace('263169', '0')):
            self.assertFalse(usage(source)['complete']['textures'])
        self.assertFalse(usage(GUARD, material={**MATERIAL, 'mmtrs': [[1]]})['complete']['textures'])
        self.assertFalse(usage(GUARD, game='RE9')['complete']['textures'])
        incomplete = {**MATERIAL, 'properties': [{'name': 'Opacity', 'offset': 0, 'byte_size': 4}]}
        self.assertFalse(usage(GUARD, material=incomplete)['complete']['textures'])

    def test_default_reader_still_returns_guard_to_removal_analysis(self):
        self.assertEqual(shader_input_reads(GUARD)['record'], {32})
        self.assertEqual(shader_input_reads(RAW)['record'], {32})

    def test_neighboring_descriptor_is_still_reported(self):
        body = GUARD.replace('  ret void', '''  %tail = call %dx.types.CBufRet.i32 @dx.op.cbufferLoadLegacy.i32(i32 59, %dx.types.Handle %cb, i32 1)
  %slot = extractvalue %dx.types.CBufRet.i32 %tail, 0
  %feedback = add i32 %slot, 1
  ret void''')
        report = usage(body)
        self.assertEqual(report['textures'][0]['state'], 'descriptor')
        self.assertEqual(report['textures'][0]['shader_count'], 1)


if __name__ == '__main__':
    unittest.main()
