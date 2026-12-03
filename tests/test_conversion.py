import contextlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile
import xml.etree.ElementTree as ET
from unittest.mock import patch

import ams2noams as converter
from examples.make_demo import make_demo

ROOT = Path(__file__).resolve().parents[1]


class ConversionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / 'input.3mf'
        self.output = Path(self.temp.name) / 'output.3mf'
        make_demo(self.source)

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'ams2noams.py'), str(self.source), '-o', str(self.output), *args], capture_output=True, text=True)

    def meshes(self):
        with zipfile.ZipFile(self.output) as archive:
            self.assertIsNone(archive.testzip())
            result = []
            for name in archive.namelist():
                if name.startswith('3D/Objects/'):
                    root = ET.fromstring(archive.read(name))
                    verts = [(v.get('x'),v.get('y'),v.get('z')) for v in root.iter(f'{{{converter.NS_CORE}}}vertex')]
                    tris = [tuple(int(t.get(a)) for a in ('v1','v2','v3')) for t in root.iter(f'{{{converter.NS_CORE}}}triangle')]
                    result.append({'verts':verts,'tris':tris,'face_count':len(tris)})
            return result

    def test_raw_color_split_preserves_faces_and_coordinates(self):
        run = self.run_cli('--no-close', '--no-auto-split', '--no-orient')
        self.assertEqual(run.returncode, 0, run.stderr)
        meshes = self.meshes()
        self.assertEqual(sorted(m['face_count'] for m in meshes), [2,10])
        from examples.make_demo import VERTICES
        expected = set(VERTICES)
        for mesh in meshes:
            self.assertTrue(all(tuple(map(float,v)) in expected for v in mesh['verts']))
            self.assertTrue(all(0 <= i < len(mesh['verts']) for t in mesh['tris'] for i in t))

    def test_depth_demo_produces_closed_parts(self):
        run = self.run_cli('--no-auto-split', '--no-orient', '--no-smooth', '--no-snap')
        self.assertEqual(run.returncode, 0, run.stderr)
        meshes = self.meshes()
        self.assertEqual(len(meshes), 2)
        for mesh in meshes:
            self.assertTrue(converter.verify_watertight(mesh, 'demo'))

    def test_invalid_options_fail_before_writing(self):
        for option, value in [('--depth','-1'),('--depth','nan'),('--bed-size','oops'),('--bed-size','0x20'),('--clearance','inf'),('--min-component','0'),('--taper','90')]:
            with self.subTest(option=option,value=value):
                run = self.run_cli(option,value)
                self.assertEqual(run.returncode, 2)
                self.assertFalse(self.output.exists())

    def test_input_cannot_be_overwritten(self):
        original = self.source.read_bytes()
        self.output = self.source
        run = self.run_cli('--no-close', '--no-auto-split')
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self.source.read_bytes(), original)

    def test_failed_output_preserves_existing_destination(self):
        self.output.write_bytes(b'existing')
        with patch.object(converter, '_write_output', side_effect=OSError('simulated failure')):
            with self.assertRaises(OSError):
                converter.write_output(self.source, {}, '', '', self.output)
        self.assertEqual(self.output.read_bytes(), b'existing')
        self.assertEqual(len(list(Path(self.temp.name).iterdir())), 2)

    def test_nonmanifold_duplicate_faces_are_not_watertight(self):
        tetra = [(0,2,1),(0,1,3),(1,2,3),(2,0,3)]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(converter.verify_watertight({'tris':tetra}, 'tetra'))
            self.assertFalse(converter.verify_watertight({'tris':tetra+tetra}, 'duplicate'))

    def rewrite_model(self, transform):
        with zipfile.ZipFile(self.source) as z:
            files = {name: z.read(name) for name in z.namelist()}
        files['3D/3dmodel.model'] = transform(files['3D/3dmodel.model'].decode()).encode()
        with zipfile.ZipFile(self.source, 'w') as z:
            for name, data in files.items():
                z.writestr(name, data)

    def test_missing_mesh_attributes_fail_cleanly(self):
        for attribute in ('v1="0"', 'x="0"'):
            with self.subTest(attribute=attribute):
                make_demo(self.source)
                self.rewrite_model(lambda xml: xml.replace(attribute, '', 1))
                run = self.run_cli()
                self.assertEqual(run.returncode, 1)
                self.assertNotIn('Traceback', run.stderr)
                self.assertFalse(self.output.exists())

    def external_model(self, object_id='1', unit='millimeter'):
        with zipfile.ZipFile(self.source) as z:
            files = {name: z.read(name) for name in z.namelist()}
        external = files['3D/3dmodel.model'].decode().replace('unit="millimeter"', f'unit="{unit}"')
        wrapper = f'<model xmlns="{converter.NS_CORE}" xmlns:p="{converter.NS_PROD}" unit="millimeter"><resources><object id="2"><components><component objectid="{object_id}" p:path="/3D/Objects/source.model"/></components></object></resources><build><item objectid="2"/></build></model>'
        files['3D/3dmodel.model'] = wrapper.encode()
        files['3D/Objects/source.model'] = external.encode()
        with zipfile.ZipFile(self.source, 'w') as z:
            for name, data in files.items():
                z.writestr(name, data)

    def test_external_component_resolves_exact_object_and_units(self):
        for object_id, unit in [('999','millimeter'), ('1','inch')]:
            with self.subTest(object_id=object_id,unit=unit):
                make_demo(self.source)
                self.external_model(object_id, unit)
                run = self.run_cli('--no-close', '--no-auto-split')
                self.assertEqual(run.returncode, 1)
                self.assertNotIn('Traceback', run.stderr)
                self.assertFalse(self.output.exists())

    def test_external_millimeter_mesh_converts(self):
        self.external_model()
        run = self.run_cli('--no-close', '--no-auto-split', '--no-orient')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(sorted(m['face_count'] for m in self.meshes()), [2, 10])

    def test_invalid_zip_is_a_clean_error(self):
        self.source.write_bytes(b'not a zip')
        run = self.run_cli()
        self.assertEqual(run.returncode, 1)
        self.assertNotIn('Traceback', run.stderr)
        self.assertFalse(self.output.exists())


if __name__ == '__main__':
    unittest.main()
