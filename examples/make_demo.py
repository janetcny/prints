"""Generate an original two-color cube; no downloaded models required."""
import argparse
from pathlib import Path
import zipfile

NS = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'
VERTICES = [(0,0,0), (20,0,0), (20,20,0), (0,20,0),
            (0,0,20), (20,0,20), (20,20,20), (0,20,20)]
FACES = [(0,2,1), (0,3,2), (0,1,5), (0,5,4), (1,2,6), (1,6,5),
         (2,3,7), (2,7,6), (3,0,4), (3,4,7), (4,5,6), (4,6,7)]


def make_demo(path):
    verts = ''.join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x,y,z in VERTICES)
    faces = ''.join(f'<triangle v1="{a}" v2="{b}" v3="{c}" paint_color="{8 if i >= 10 else 4}"/>' for i,(a,b,c) in enumerate(FACES))
    model = f'<model xmlns="{NS}" unit="millimeter"><resources><object id="1" type="model"><mesh><vertices>{verts}</vertices><triangles>{faces}</triangles></mesh></object></resources><build><item objectid="1"/></build></model>'
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('3D/3dmodel.model', model)
        z.writestr('[Content_Types].xml', '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>')
        z.writestr('_rels/.rels', '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    make_demo(args.output)
    print(args.output)
