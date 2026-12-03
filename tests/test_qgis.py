from __future__ import annotations

import zipfile

from lxml import etree

from office_gis_mcp.qgis_tools import (
    qgz_audit_sources,
    qgz_create_plan_layout,
    qgz_inspect,
    qgz_rebase_paths,
)


def make_qgz(path, datasource):
    xml = '<qgis projectname="MCP test" version="3.44.11-Solothurn">' + '<projectCrs><spatialrefsys><authid>EPSG:5186</authid></spatialrefsys></projectCrs>' + '<mapcanvas><extent><xmin>0</xmin><ymin>1</ymin><xmax>2</xmax><ymax>3</ymax></extent></mapcanvas>' + '<projectlayers><maplayer type="vector" geometry="Point"><id>points</id><layername>test</layername><datasource>' + str(datasource) + '</datasource><provider>ogr</provider></maplayer></projectlayers>' + '<Layouts><Layout name="old"/></Layouts>' + '</qgis>'
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('project.qgs', xml.encode('utf-8'))


def test_qgz_inspect_audit_rebase(tmp_path):
    data_dir = tmp_path / 'old'
    data_dir.mkdir()
    data_file = data_dir / 'points.gpkg'
    data_file.write_bytes(b'placeholder')
    source = tmp_path / 'sample.qgz'
    make_qgz(source, str(data_file))
    inspected = qgz_inspect(str(source))
    assert inspected['project_crs'] == 'EPSG:5186'
    assert inspected['layer_count'] == 1
    assert inspected['layout_count'] == 1
    assert qgz_audit_sources(str(source))['missing_count'] == 0
    output = tmp_path / 'rebased.qgz'
    result = qgz_rebase_paths(str(source), str(data_dir), str(tmp_path / 'new'), str(output))
    assert result['replacement_count'] >= 1
    assert qgz_audit_sources(str(output))['missing_count'] == 1


def _read_qgs_root(qgz_path):
    with zipfile.ZipFile(qgz_path, 'r') as zf:
        name = next(n for n in zf.namelist() if n.lower().endswith('.qgs'))
        return etree.fromstring(zf.read(name))


def _layout_by_name(root, name):
    for item in root.iter():
        if item.tag == 'Layout' and item.get('name') == name:
            return item
    raise AssertionError('layout not found: ' + name)


def test_plan_layout_defaults_a3_landscape(tmp_path):
    source = tmp_path / 'plan.qgz'
    make_qgz(source, '/tmp/points.gpkg')
    out = tmp_path / 'plan_layout.qgz'
    result = qgz_create_plan_layout(str(source), str(out), layout_name='plan', paper_size='A3', orientation='landscape', title='plan', legend_position='bottom-right')
    assert result['paper_size'] == 'A3'
    assert result['orientation'] == 'landscape'
    assert result['page_width_mm'] == 420.0
    assert result['page_height_mm'] == 297.0
    assert result['font_family'] == 'Noto Serif KR'
    assert result['base_font_pt'] >= 11
    assert result['title_font_pt'] >= 18
    root = _read_qgs_root(out)
    layout = _layout_by_name(root, 'plan')
    blob = etree.tostring(layout, encoding='unicode')
    assert 'EPSG' not in blob
    assert 'authid' not in blob
    assert '@project_crs' not in blob
    assert 'MS Shell Dlg' not in blob
    assert 'Arial' not in blob
    assert blob.count('Noto Serif KR') >= 5
    assert 'halign="4"' in blob
    assert 'valign="128"' in blob
    assert 'type="65639"' in blob
    assert 'type="65641"' in blob
    assert 'type="65642"' in blob
    assert 'type="65640"' in blob
    assert 'type="65646"' in blob
    assert 'unitLabel="m"' in blob
    assert 'layout_default_north_arrow.svg' in blob
    rects = result['rects_mm']
    boxes = [rects['title'], rects['north'], rects['scale'], rects['legend']]
    idx = 0
    while idx < len(boxes):
        jdx = idx + 1
        while jdx < len(boxes):
            ax, ay, aw, ah = boxes[idx]
            bx, by, bw, bh = boxes[jdx]
            overlaps = not (ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay)
            assert not overlaps
            jdx += 1
        idx += 1


def test_plan_layout_paper_sizes_and_portrait(tmp_path):
    source = tmp_path / 'sizes.qgz'
    make_qgz(source, '/tmp/points.gpkg')
    cases = [('A0', 1189.0, 841.0), ('A1', 841.0, 594.0), ('A2', 594.0, 420.0), ('A4', 297.0, 210.0)]
    for paper, lw, lh in cases:
        res_land = qgz_create_plan_layout(str(source), str(tmp_path / (paper + '_land.qgz')), paper_size=paper, orientation='landscape')
        assert res_land['page_width_mm'] == lw
        assert res_land['page_height_mm'] == lh
        assert res_land['base_font_pt'] >= 11
        res_port = qgz_create_plan_layout(str(source), str(tmp_path / (paper + '_port.qgz')), paper_size=paper, orientation='portrait', legend_position='bottom-left')
        assert res_port['page_width_mm'] == min(lw, lh)
        assert res_port['page_height_mm'] == max(lw, lh)
        assert res_port['legend_position'] == 'bottom-left'
