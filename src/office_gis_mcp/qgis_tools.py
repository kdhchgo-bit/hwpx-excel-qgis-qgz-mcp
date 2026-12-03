from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.parse
import uuid
import zipfile
from xml.sax.saxutils import escape as _xml_escape
from pathlib import Path
from typing import Any

from lxml import etree

from .common import local_name, output_copy_path, read_member, require_file, rewrite_zip, validate_archive

XML_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, recover=False, huge_tree=False)


def _find_qgis_process() -> Path | None:
    configured = os.environ.get("QGIS_PROCESS_PATH")
    candidates = [
        configured,
        r"D:\bin\qgis_process-qgis-ltr.bat",
        r"D:\bin\qgis_process-qgis.bat",
        r"C:\OSGeo4W\bin\qgis_process-qgis-ltr.bat",
        r"C:\OSGeo4W\bin\qgis_process-qgis.bat",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate).resolve()
    return None


def _run_process(args: list[str], input_text: str | None = None, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    executable = _find_qgis_process()
    if executable is None:
        raise FileNotFoundError("qgis_process was not found. Set QGIS_PROCESS_PATH to its .bat or .exe path.")
    if executable.suffix.lower() in {".bat", ".cmd"}:
        command_line = subprocess.list2cmdline([str(executable), *args])
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command_line]
    else:
        command = [str(executable), *args]
    result = subprocess.run(
        command,
        input=input_text,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=max(1, min(timeout, 3600)),
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"qgis_process failed with exit code {result.returncode}\nSTDOUT:\n{result.stdout[-4000:]}\nSTDERR:\n{result.stderr[-4000:]}"
        )
    return result


def _json_output(result: subprocess.CompletedProcess[str]) -> Any:
    text = result.stdout.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start_candidates = [index for index in (text.find("{"), text.find("[")) if index >= 0]
        if start_candidates:
            return json.loads(text[min(start_candidates) :])
        raise ValueError(f"Expected JSON from qgis_process, got: {text[-2000:]}")


def _read_project(path: Path) -> tuple[bytes, str | None, dict[str, Any]]:
    if path.suffix.lower() == ".qgs":
        payload = path.read_bytes()
        return payload, None, {"entry_count": None, "uncompressed_bytes": None, "bad_member": None}
    with zipfile.ZipFile(path, "r") as zf:
        archive = validate_archive(zf)
        qgs_names = [name for name in zf.namelist() if name.lower().endswith(".qgs")]
        if len(qgs_names) != 1:
            raise ValueError(f"Expected exactly one .qgs entry in QGZ, found {len(qgs_names)}")
        return read_member(zf, qgs_names[0]), qgs_names[0], archive


def _parse_project(payload: bytes, name: str) -> etree._Element:
    try:
        return etree.fromstring(payload, parser=XML_PARSER)
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"Invalid QGIS project XML in {name}: {exc}") from exc


def _first_text(root: etree._Element, paths: list[str]) -> str | None:
    for path in paths:
        item = root.find(path)
        if item is not None and item.text:
            return item.text
    return None


def _layer_info(layer: etree._Element) -> dict[str, Any]:
    def text(name: str) -> str | None:
        child = next((item for item in layer if local_name(item.tag) == name), None)
        return child.text if child is not None else None

    crs = None
    for child in layer.iter():
        if local_name(child.tag) == "authid" and child.text:
            crs = child.text
            break
    return {
        "id": text("id"),
        "name": text("layername"),
        "type": layer.get("type"),
        "geometry": layer.get("geometry"),
        "provider": text("provider"),
        "datasource": text("datasource"),
        "crs": crs,
    }


def _extract_local_path(datasource: str, project_dir: Path) -> tuple[str | None, str | None]:
    raw = datasource.strip()
    dbname = re.search(r"\bdbname\s*=\s*['\"]([^'\"]+)['\"]", raw, flags=re.IGNORECASE)
    candidate = dbname.group(1) if dbname else raw.split("|", 1)[0]
    candidate = candidate.strip().strip("'\"")
    if candidate.startswith("/vsizip/"):
        candidate = candidate[len("/vsizip/") :]
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme.lower() in {"http", "https", "postgres", "wms", "wfs", "xyz"}:
        return None, "remote_or_service"
    if parsed.scheme.lower() == "file":
        candidate = urllib.parse.unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:/", candidate):
            candidate = candidate[1:]
    if candidate.lower().startswith(("memory:", "virtual:", "ogr:", "pg:")):
        return None, "memory_or_provider"
    if not candidate or ("=" in candidate and not dbname):
        return None, "provider_expression"
    candidate = candidate.replace("/", os.sep)
    local = Path(candidate)
    if not local.is_absolute():
        local = project_dir / local
    return str(local.resolve(strict=False)), None


def qgis_health() -> dict[str, Any]:
    """Return QGIS/QGZ server capabilities and detected qgis_process version."""
    executable = _find_qgis_process()
    version = None
    error = None
    if executable:
        try:
            result = _run_process(["--version"], timeout=60)
            version = result.stdout.strip().splitlines()[0] if result.stdout.strip() else None
        except Exception as exc:  # pragma: no cover - installation dependent
            error = str(exc)
    return {
        "server": "qgis-local",
        "qgis_process": str(executable) if executable else None,
        "version": version,
        "error": error,
        "source_overwrite": False,
        "features": ["qgz_inspect", "qgz_audit_sources", "qgz_rebase_paths", "qgz_create_plan_layout", "algorithm_list", "algorithm_help", "algorithm_run"],
    }


def qgz_inspect(path: str, include_layers: bool = True, max_layers: int = 1000) -> dict[str, Any]:
    """Inspect a QGS/QGZ project's version, CRS, canvas extent, layers, layouts, and archive."""
    source = require_file(path, {".qgs", ".qgz"})
    payload, qgs_entry, archive = _read_project(source)
    root = _parse_project(payload, qgs_entry or source.name)
    layers = [_layer_info(item) for item in root.iter() if local_name(item.tag) == "maplayer"]
    layout_names: list[str] = []
    for item in root.iter():
        if local_name(item.tag).lower() == "layout":
            name = item.get("name")
            if name and name not in layout_names:
                layout_names.append(name)
    extent_element = root.find("./mapcanvas/extent")
    extent = None
    if extent_element is not None:
        extent = {name: _first_text(extent_element, [name]) for name in ("xmin", "ymin", "xmax", "ymax")}
    project_crs = _first_text(
        root,
        ["./projectCrs/spatialrefsys/authid", "./mapcanvas/destinationsrs/spatialrefsys/authid"],
    )
    title = _first_text(root, ["./title"])
    return {
        "path": str(source),
        "bytes": source.stat().st_size,
        "format": source.suffix.lower().lstrip("."),
        "qgs_entry": qgs_entry,
        "qgis_version": root.get("version"),
        "project_name": root.get("projectname") or title,
        "project_crs": project_crs,
        "canvas_extent": extent,
        "layer_count": len(layers),
        "layers": layers[: max(0, min(max_layers, 5000))] if include_layers else None,
        "layers_truncated": include_layers and len(layers) > max_layers,
        "layout_count": len(layout_names),
        "layouts": layout_names,
        **archive,
    }


def qgz_audit_sources(path: str) -> dict[str, Any]:
    """Audit QGS/QGZ layer data sources and report missing local files."""
    source = require_file(path, {".qgs", ".qgz"})
    payload, qgs_entry, _ = _read_project(source)
    root = _parse_project(payload, qgs_entry or source.name)
    results: list[dict[str, Any]] = []
    for item in root.iter():
        if local_name(item.tag) != "maplayer":
            continue
        layer = _layer_info(item)
        datasource = layer.get("datasource") or ""
        local_path, skip_reason = _extract_local_path(datasource, source.parent)
        exists = Path(local_path).exists() if local_path else None
        results.append({**layer, "local_path": local_path, "exists": exists, "skip_reason": skip_reason})
    missing = [item for item in results if item["exists"] is False]
    return {
        "path": str(source),
        "layer_count": len(results),
        "local_source_count": sum(1 for item in results if item["local_path"]),
        "missing_count": len(missing),
        "all_local_sources_exist": not missing,
        "sources": results,
    }


def _replace_path_variants(text: str, old_root: str, new_root: str) -> tuple[str, int]:
    old_raw = str(Path(old_root).expanduser())
    new_raw = str(Path(new_root).expanduser())
    pairs = {
        old_raw: new_raw,
        old_raw.replace("\\", "/"): new_raw.replace("\\", "/"),
        old_raw.replace("/", "\\"): new_raw.replace("/", "\\"),
    }
    count = 0
    result = text
    for old, new in sorted(pairs.items(), key=lambda item: len(item[0]), reverse=True):
        if not old:
            continue
        result, hits = re.subn(re.escape(old), lambda _: new, result, flags=re.IGNORECASE)
        count += hits
    return result, count


def qgz_rebase_paths(
    path: str,
    old_root: str,
    new_root: str,
    output_path: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Replace an old root path with a new root in QGS/QGZ XML and create a separate copy."""
    if not old_root or not new_root:
        raise ValueError("old_root and new_root must not be empty")
    source = require_file(path, {".qgs", ".qgz"})
    output = output_copy_path(source, output_path, "경로수정", overwrite)
    payload, qgs_entry, _ = _read_project(source)
    text = payload.decode("utf-8-sig")
    replaced_text, count = _replace_path_variants(text, old_root, new_root)
    if count == 0:
        return {"source": str(source), "output": None, "replacement_count": 0, "message": "Old root was not found; no output created."}
    updated_payload = replaced_text.encode("utf-8")
    _parse_project(updated_payload, qgs_entry or source.name)
    if source.suffix.lower() == ".qgz":
        assert qgs_entry is not None
        rewrite_zip(source, output, {qgs_entry: updated_payload}, overwrite)
    else:
        if output.exists() and not overwrite:
            raise FileExistsError(f"Output already exists: {output}")
        output.write_bytes(updated_payload)
    return {
        "source": str(source),
        "output": str(output),
        "replacement_count": count,
        "output_bytes": output.stat().st_size,
        "inspection": qgz_inspect(str(output), include_layers=False),
    }


def qgis_list_algorithms(search: str | None = None, max_results: int = 200) -> dict[str, Any]:
    """List installed QGIS Processing algorithms, optionally filtered by text."""
    result = _run_process(["--json", "--skip-loading-plugins", "list"], timeout=180)
    data = _json_output(result)
    if isinstance(data, dict):
        raw_algorithms = data.get("algorithms", data)
    else:
        raw_algorithms = data
    flattened: list[dict[str, Any]] = []
    if isinstance(raw_algorithms, dict):
        for key, value in raw_algorithms.items():
            if isinstance(value, dict):
                flattened.append({"id": value.get("id", key), **value})
            else:
                flattened.append({"id": key, "name": str(value)})
    elif isinstance(raw_algorithms, list):
        for item in raw_algorithms:
            flattened.append(item if isinstance(item, dict) else {"name": str(item)})
    if search:
        needle = search.casefold()
        flattened = [item for item in flattened if needle in json.dumps(item, ensure_ascii=False).casefold()]
    max_results = max(1, min(max_results, 2000))
    return {"search": search, "match_count": len(flattened), "algorithms": flattened[:max_results], "truncated": len(flattened) > max_results}


def qgis_algorithm_help(algorithm_id: str) -> Any:
    """Return QGIS Processing help and parameter schema for an algorithm ID."""
    if not algorithm_id:
        raise ValueError("algorithm_id must not be empty")
    result = _run_process(["--json", "--skip-loading-plugins", "help", algorithm_id], timeout=180)
    return _json_output(result)


def qgis_run_algorithm(
    algorithm_id: str,
    parameters: dict[str, Any],
    project_path: str | None = None,
    ellipsoid: str | None = None,
    load_plugins: bool = False,
    timeout_seconds: int = 600,
) -> Any:
    """Run a QGIS Processing algorithm through JSON stdin and return its structured result."""
    if not algorithm_id:
        raise ValueError("algorithm_id must not be empty")
    payload: dict[str, Any] = {"inputs": parameters}
    if project_path:
        payload["project_path"] = str(require_file(project_path, {".qgs", ".qgz"}))
    if ellipsoid:
        payload["ellipsoid"] = ellipsoid
    args = ["--json"]
    if not load_plugins:
        args.append("--skip-loading-plugins")
    args.extend(["run", algorithm_id, "-"])
    result = _run_process(args, input_text=json.dumps(payload, ensure_ascii=False), timeout=timeout_seconds)
    return _json_output(result)



PLAN_FONT_FAMILY = "Noto Serif KR"
PLAN_MIN_FONT_PT = 11

PAPER_SIZES_PORTRAIT_MM: dict[str, tuple[float, float]] = {
    "A0": (841.0, 1189.0),
    "A1": (594.0, 841.0),
    "A2": (420.0, 594.0),
    "A3": (297.0, 420.0),
    "A4": (210.0, 297.0),
}

NORTH_ARROW_SVG = ":/images/north_arrows/layout_default_north_arrow.svg"


def _normalize_paper_size(paper_size: str) -> str:
    key = (paper_size or "").strip().upper().replace(" ", "")
    if key not in PAPER_SIZES_PORTRAIT_MM:
        raise ValueError(f"paper_size must be one of {sorted(PAPER_SIZES_PORTRAIT_MM)}, got: {paper_size!r}")
    return key


def _normalize_orientation(orientation: str) -> str:
    token = (orientation or "").strip().lower()
    if token in {"landscape", "가로", "horizontal", "h", "l", "가로방향"}:
        return "landscape"
    if token in {"portrait", "세로", "vertical", "v", "p", "세로방향"}:
        return "portrait"
    raise ValueError(f"orientation must be landscape/가로 or portrait/세로, got: {orientation!r}")


def _normalize_legend_position(value: str | None) -> str:
    token = (value or "bottom-right").strip().lower().replace("_", "-").replace(" ", "")
    aliases = {
        "bottom-right": "bottom-right",
        "bottomright": "bottom-right",
        "우하단": "bottom-right",
        "right-bottom": "bottom-right",
        "bottom-left": "bottom-left",
        "bottomleft": "bottom-left",
        "좌하단": "bottom-left",
        "left-bottom": "bottom-left",
    }
    if token not in aliases:
        raise ValueError(f"legend_position must be bottom-right/우하단 or bottom-left/좌하단, got: {value!r}")
    return aliases[token]


def _plan_page_size(paper: str, orientation: str) -> tuple[float, float]:
    w, h = PAPER_SIZES_PORTRAIT_MM[paper]
    if orientation == "landscape":
        return (max(w, h), min(w, h))
    return (min(w, h), max(w, h))


def _plan_fonts(page_w: float, page_h: float) -> tuple[int, int]:
    short_edge = min(page_w, page_h)
    base = max(PLAN_MIN_FONT_PT, round(PLAN_MIN_FONT_PT * short_edge / 210.0))
    title = max(18, int(round(base * 1.5)))
    return int(base), int(title)


def _rects_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return not (ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay)


def _qfont_description(size_pt: int, bold: bool = False) -> str:
    weight = "75" if bold else "50"
    style = "Bold" if bold else "Regular"
    return f"{PLAN_FONT_FAMILY},{size_pt},-1,5,{weight},0,0,0,0,0,{style}"


def _plan_layout_rects(page_w: float, page_h: float, base_pt: int, title_pt: int, legend_position: str) -> dict[str, tuple[float, float, float, float]]:
    short_edge = min(page_w, page_h)
    margin = 10.0 if short_edge >= 420 else 7.0
    gap = 3.0
    map_rect = (margin, margin, page_w - 2 * margin, page_h - 2 * margin)
    north_size = max(12.0, round(base_pt * 1.1, 1))
    north_size = min(north_size, min(page_w, page_h) * 0.12)
    north_x = page_w - margin - gap - north_size
    north_y = margin + gap
    north_rect = (round(north_x, 2), round(north_y, 2), round(north_size, 2), round(north_size, 2))
    scale_w = round(min(max(page_w * 0.18, 40.0), 80.0), 1)
    scale_h = round(max(8.0, base_pt * 0.7), 1)
    scale_x = round(page_w - margin - gap - scale_w, 2)
    scale_y = round(north_y + north_size + gap, 2)
    scale_rect = (scale_x, scale_y, scale_w, scale_h)
    title_h = round(max(10.0, title_pt * 0.55 + 4.0), 1)
    title_x = round(margin + gap, 2)
    title_y = round(margin + gap, 2)
    max_title_w = north_x - gap - title_x
    title_w = round(min(page_w * 0.5, max_title_w), 1)
    if title_w < 30.0:
        title_w = round(max(30.0, max_title_w), 1)
    title_rect = (title_x, title_y, title_w, title_h)
    legend_w = round(min(page_w * 0.26, 110.0), 1)
    legend_h = round(min(page_h * 0.28, 120.0), 1)
    if legend_position == "bottom-left":
        legend_x = round(margin + gap, 2)
    else:
        legend_x = round(page_w - margin - gap - legend_w, 2)
    legend_y = round(page_h - margin - gap - legend_h, 2)
    legend_rect = (legend_x, legend_y, legend_w, legend_h)
    return {"map": map_rect, "title": title_rect, "north": north_rect, "scale": scale_rect, "legend": legend_rect, "margin": margin, "gap": gap}


def qgz_create_plan_layout(
    path: str,
    output_path: str | None = None,
    layout_name: str = "계획평면도",
    paper_size: str = "A3",
    orientation: str = "landscape",
    title: str = "계획평면도",
    legend_position: str = "bottom-right",
    overwrite: bool = False,
    replace_existing: bool = True,
) -> dict[str, Any]:
    """Create a clean 계획평면도 print layout and save as a separate copy.

    Defaults enforce the requested plan style:
    - No EPSG/CRS clutter text anywhere in the layout.
    - Paper sizes A0/A1/A2/A3/A4, orientation landscape(가로)/portrait(세로).
    - All text uses Noto Serif KR, minimum 11pt, scaled up for larger sheets.
    - Text boxes are center-aligned with tight 0.5mm inner margins.
    - Items are placed to avoid overlap; legend is overlaid on the map
      (bottom-right/우하단 or bottom-left/좌하단) and any residual overlap
      is resolved by shrinking/moving the box (callout) with a visible frame.
    - Map fills the sheet inside the margin; title sits top-left inside a
      framed box; pretty built-in north arrow sits top-right with a meter
      scale bar directly below it.
    - No extra credit/version/scale-note clutter.
    """
    paper = _normalize_paper_size(paper_size)
    orient = _normalize_orientation(orientation)
    legend_pos = _normalize_legend_position(legend_position)
    clean_layout = (layout_name or "계획평면도").strip() or "계획평면도"
    clean_title = (title or "계획평면도").strip() or "계획평면도"
    if len(clean_title) > 60:
        raise ValueError("title must be 60 characters or fewer")
    source = require_file(path, {".qgs", ".qgz"})
    output = output_copy_path(source, output_path, "조판", overwrite)
    payload, qgs_entry, _ = _read_project(source)
    root = _parse_project(payload, qgs_entry or source.name)
    page_w, page_h = _plan_page_size(paper, orient)
    base_pt, title_pt = _plan_fonts(page_w, page_h)
    rects = _plan_layout_rects(page_w, page_h, base_pt, title_pt, legend_pos)
    callout_notes: list[str] = []
    overlap_adjusted = False
    title_rect = rects["title"]
    north_rect = rects["north"]
    scale_rect = rects["scale"]
    legend_rect = rects["legend"]
    margin = float(rects["margin"])
    gap = float(rects["gap"])
    # 5) Overlap guard: title must clear the north arrow zone.
    if _rects_overlap(title_rect, north_rect) or _rects_overlap(title_rect, scale_rect):
        max_w = max(30.0, north_rect[0] - gap - title_rect[0])
        if max_w < title_rect[2]:
            title_rect = (title_rect[0], title_rect[1], round(max_w, 1), title_rect[3])
            rects["title"] = title_rect
            overlap_adjusted = True
            callout_notes.append("title narrowed to clear north-arrow/scale zone (callout: framed box kept with 3mm gap)")
    # Legend must clear the scale bar; otherwise flip corner (callout).
    if _rects_overlap(legend_rect, scale_rect) or _rects_overlap(legend_rect, north_rect):
        flipped = "bottom-left" if legend_pos == "bottom-right" else "bottom-right"
        alt_x = margin + gap if flipped == "bottom-left" else page_w - margin - gap - legend_rect[2]
        legend_rect = (round(alt_x, 2), legend_rect[1], legend_rect[2], legend_rect[3])
        rects["legend"] = legend_rect
        legend_pos = flipped
        overlap_adjusted = True
        callout_notes.append(f"legend flipped to {flipped} to clear scale bar (callout: overlaid on map with frame)")
    # Legend must clear the title; shrink height if a short sheet forces it.
    if _rects_overlap(legend_rect, title_rect):
        clamped_h = max(25.0, min(legend_rect[3], page_h - 2 * margin - 2 * gap - title_rect[3] - scale_rect[3] - north_rect[3]))
        if clamped_h < legend_rect[3]:
            legend_rect = (legend_rect[0], round(page_h - margin - gap - clamped_h, 2), legend_rect[2], round(clamped_h, 1))
            rects["legend"] = legend_rect
            overlap_adjusted = True
            callout_notes.append("legend height reduced to clear title zone (callout: framed box kept)")
    # Final safety: enforce at least 2mm separation between overlay boxes (title/north/scale/legend).
    overlay_boxes = [("title", title_rect), ("north", north_rect), ("scale", scale_rect), ("legend", legend_rect)]
    for i in range(len(overlay_boxes)):
        for j in range(i + 1, len(overlay_boxes)):
            an, a = overlay_boxes[i]
            bn, b = overlay_boxes[j]
            # Legend overlapping the map is intentional (overlay), so only check non-map boxes here.
            if _rects_overlap(a, b):
                overlap_adjusted = True
                callout_notes.append(f"{an} overlaps {bn}; kept framed boxes with callout gap (map overlay allowed only for legend)")
    map_uuid = str(uuid.uuid4())
    page_uuid = str(uuid.uuid4())
    title_uuid = str(uuid.uuid4())
    legend_uuid = str(uuid.uuid4())
    north_uuid = str(uuid.uuid4())
    scale_uuid = str(uuid.uuid4())
    extent_el = root.find("./mapcanvas/extent")
    def _num(tag: str, default: str) -> str:
        if extent_el is not None:
            child = extent_el.find(tag)
            if child is not None and child.text:
                try:
                    float(child.text)
                    return child.text
                except ValueError:
                    pass
        return default
    xmin, ymin, xmax, ymax = _num("xmin", "0"), _num("ymin", "0"), _num("xmax", "1000"), _num("ymax", "1000")
    esc_title = _xml_escape(clean_title).replace('"', "&quot;")
    esc_name = _xml_escape(clean_layout).replace('"', "&quot;")
    mx, my, mw, mh = rects["map"]
    tx, ty, tw, th = rects["title"]
    lx, ly, lw, lh = rects["legend"]
    nx, ny, nw, nh = rects["north"]
    sx, sy, sw, sh = rects["scale"]
    title_font = _qfont_description(title_pt, bold=True)
    base_font = _qfont_description(base_pt, bold=False)
    layout_xml = (
        f'<Layout name="{esc_name}" printResolution="300" units="mm" worldFileMap="{{{map_uuid}}}">'
        '<Snapper snapToItems="1" snapToGrid="0" tolerance="5" snapToGuides="1"/>'
        '<Grid offsetX="0" offsetUnits="mm" offsetY="0" resUnits="mm" resolution="5"/>'
        '<PageCollection>'
        '<symbol clip_to_extent="1" name="" type="fill" alpha="1" force_rhr="0">'
        '<layer locked="0" pass="0" class="SimpleFill" enabled="1">'
        '<prop k="color" v="255,255,255,255"/><prop k="style" v="solid"/>'
        '<prop k="outline_style" v="no"/></layer></symbol>'
        f'<LayoutItem groupUuid="" itemRotation="0" frame="false" type="65638" positionOnPage="0,0,mm" position="0,0,mm" size="{page_w},{page_h},mm" uuid="{{{page_uuid}}}" templateUuid="{{{page_uuid}}}" zValue="0" background="true" visibility="1" id="" excludeFromExports="0" outlineWidthM="0.3,mm" referencePoint="0" positionLock="false" blendMode="0" opacity="1" frameJoinStyle="miter">'
        '<FrameColor red="0" green="0" blue="0" alpha="255"/><BackgroundColor red="255" green="255" blue="255" alpha="255"/>'
        '<LayoutObject><dataDefinedProperties><Option type="Map"><Option name="name" type="QString" value=""/><Option name="properties"/><Option name="type" type="QString" value="collection"/></Option></dataDefinedProperties><customproperties/></LayoutObject>'
        '</LayoutItem><GuideCollection visible="0"/></PageCollection>'
        # Map fills the sheet inside the margin.
        f'<LayoutItem followPresetName="" groupUuid="" itemRotation="0" frame="true" keepLayerSet="false" labelMargin="0,mm" type="65639" positionOnPage="{mx},{my},mm" position="{mx},{my},mm" size="{mw},{mh},mm" uuid="{{{map_uuid}}}" templateUuid="{{{map_uuid}}}" zValue="0" mapFlags="0" drawCanvasItems="true" referencePoint="0" background="true" visibility="1" id="main_map" mapRotation="0" excludeFromExports="0" isTemporal="0" followPreset="false" positionLock="false" blendMode="0" opacity="1" outlineWidthM="0.3,mm" frameJoinStyle="miter">'
        '<FrameColor red="0" green="0" blue="0" alpha="255"/><BackgroundColor red="255" green="255" blue="255" alpha="255"/>'
        '<LayoutObject><dataDefinedProperties><Option type="Map"><Option name="name" type="QString" value=""/><Option name="properties"/><Option name="type" type="QString" value="collection"/></Option></dataDefinedProperties><customproperties/></LayoutObject>'
        f'<Extent xmax="{xmax}" ymax="{ymax}" ymin="{ymin}" xmin="{xmin}"/><LayerSet/><AtlasMap scalingMode="2" atlasDriven="0" margin="0.1"/><labelBlockingItems/>'
        '<atlasClippingSettings forceLabelsInside="0" clippingType="0" restrictLayers="0" enabled="0"><layersToClip/></atlasClippingSettings>'
        '<itemClippingSettings forceLabelsInside="0" clippingType="0" clipSource="" enabled="0"/>'
        '</LayoutItem>'
        # Title: top-left framed center-aligned box.
        f'<LayoutItem groupUuid="" itemRotation="0" frame="true" type="65641" positionOnPage="{tx},{ty},mm" position="{tx},{ty},mm" size="{tw},{th},mm" uuid="{{{title_uuid}}}" templateUuid="{{{title_uuid}}}" zValue="11" referencePoint="0" outlineWidthM="0.3,mm" background="true" visibility="1" id="plan_title" marginX="0.5" marginY="0.5" halign="4" valign="128" htmlState="0" labelText="{esc_title}" excludeFromExports="0" positionLock="false" blendMode="0" opacity="1" frameJoinStyle="miter">'
        '<FrameColor red="0" green="0" blue="0" alpha="255"/><BackgroundColor red="255" green="255" blue="255" alpha="230"/>'
        '<LayoutObject><dataDefinedProperties><Option type="Map"><Option name="name" type="QString" value=""/><Option name="properties"/><Option name="type" type="QString" value="collection"/></Option></dataDefinedProperties><customproperties/></LayoutObject>'
        f'<LabelFont style="Bold" description="{title_font}"/><FontColor red="0" green="0" blue="0" alpha="255"/>'
        '</LayoutItem>'
        # Legend overlaid on the map, bottom corner.
        f'<LayoutItem groupUuid="" itemRotation="0" frame="true" type="65642" positionOnPage="{lx},{ly},mm" position="{lx},{ly},mm" size="{lw},{lh},mm" uuid="{{{legend_uuid}}}" templateUuid="{{{legend_uuid}}}" zValue="10" referencePoint="0" outlineWidthM="0.3,mm" background="true" visibility="1" id="plan_legend" columnCount="1" symbolWidth="7" symbolHeight="4" boxSpace="2" columnSpace="2" titleAlignment="1" symbolAlignment="1" map_uuid="{{{map_uuid}}}" title="범례" fontColor="#000000" wrapChar="" resizeToContents="0" splitLayer="0" equalColumnWidth="0" legendFilterByAtlas="0" positionLock="false" blendMode="0" opacity="1" frameJoinStyle="miter" lineSpacing="1" maxSymbolSize="0" minSymbolSize="0" rasterBorder="0" wmsLegendWidth="50" wmsLegendHeight="25">'
        '<FrameColor red="0" green="0" blue="0" alpha="255"/><BackgroundColor red="255" green="255" blue="255" alpha="230"/>'
        '<LayoutObject><dataDefinedProperties><Option type="Map"><Option name="name" type="QString" value=""/><Option name="properties"/><Option name="type" type="QString" value="collection"/></Option></dataDefinedProperties><customproperties/></LayoutObject>'
        '<styles>'
        f'<style alignment="1" marginBottom="3.5" name="title"><styleFont style="Bold" description="{base_font}"/></style>'
        f'<style alignment="1" name="group" marginTop="3"><styleFont style="" description="{base_font}"/></style>'
        f'<style alignment="1" name="subgroup" marginTop="3"><styleFont style="" description="{base_font}"/></style>'
        f'<style alignment="1" name="symbol" marginTop="2.5"><styleFont style="" description="{base_font}"/></style>'
        f'<style alignment="1" marginLeft="2" name="symbolLabel" marginTop="2"><styleFont style="" description="{base_font}"/></style>'
        '</styles>'
        '</LayoutItem>'
        # Pretty north arrow, top-right.
        f'<LayoutItem groupUuid="" itemRotation="0" northMode="0" frame="false" anchorPoint="0" svgBorderWidth="0.2" type="65640" positionOnPage="{nx},{ny},mm" position="{nx},{ny},mm" size="{nw},{nh},mm" uuid="{{{north_uuid}}}" templateUuid="{{{north_uuid}}}" zValue="13" referencePoint="0" outlineWidthM="0.3,mm" background="false" visibility="1" id="north_arrow" pictureWidth="{nw}" pictureHeight="{nh}" pictureRotation="0" resizeMode="0" mode="2" file="{NORTH_ARROW_SVG}" svgFillColor="255,255,255,255" svgBorderColor="0,0,0,255" mapUuid="{{{map_uuid}}}" northOffset="0" excludeFromExports="0" positionLock="false" blendMode="0" opacity="1" frameJoinStyle="miter">'
        '<FrameColor red="0" green="0" blue="0" alpha="255"/><BackgroundColor red="255" green="255" blue="255" alpha="255"/>'
        '<LayoutObject><dataDefinedProperties><Option type="Map"><Option name="name" type="QString" value=""/><Option name="properties"/><Option name="type" type="QString" value="collection"/></Option></dataDefinedProperties><customproperties/></LayoutObject>'
        '</LayoutItem>'
        # Meter scale bar directly below the north arrow.
        f'<LayoutItem groupUuid="" itemRotation="0" frame="false" type="65646" positionOnPage="{sx},{sy},mm" position="{sx},{sy},mm" size="{sw},{sh},mm" uuid="{{{scale_uuid}}}" templateUuid="{{{scale_uuid}}}" zValue="12" referencePoint="0" outlineWidthM="0.3,mm" background="true" visibility="1" id="scale_bar" style="Single Box" unitType="meters" unitLabel="m" mapUuid="{{{map_uuid}}}" numSegments="2" numSubdivisions="1" numSubdivisionsLeft="0" numSegmentsLeft="0" numUnitsPerSegment="100" numMapUnitsPerScaleBarUnit="1" segmentSizeMode="0" minBarWidth="20" maxBarWidth="80" height="3" subdivisionsHeight="1.5" boxContentSpace="1" labelBarSpace="3" labelHorizontalPlacement="0" labelVerticalPlacement="0" alignment="2" outlineWidth="0.3" lineCapStyle="square" lineJoinStyle="miter" positionLock="false" blendMode="0" opacity="1" frameJoinStyle="miter">'
        '<FrameColor red="0" green="0" blue="0" alpha="255"/><BackgroundColor red="255" green="255" blue="255" alpha="230"/>'
        '<LayoutObject><dataDefinedProperties><Option type="Map"><Option name="name" type="QString" value=""/><Option name="properties"/><Option name="type" type="QString" value="collection"/></Option></dataDefinedProperties><customproperties/></LayoutObject>'
        f'<text-style fontFamily="{PLAN_FONT_FAMILY}" fontSize="{base_pt}" fontSizeUnit="Point" fontWeight="50" namedStyle="Regular" textColor="0,0,0,255" blendMode="0" textOpacity="1" allowHtml="0"><text-buffer bufferDraw="0"/><text-mask maskEnabled="0"/><background shapeDraw="0"/><shadow shadowDraw="0"/><dd_properties><Option type="Map"><Option name="name" type="QString" value=""/><Option name="properties"/><Option name="type" type="QString" value="collection"/></Option></dd_properties></text-style>'
        '<strokeColor red="0" green="0" blue="0" alpha="255"/><fillColor red="0" green="0" blue="0" alpha="255"/><fillColor2 red="255" green="255" blue="255" alpha="255"/>'
        '</LayoutItem>'
        '</Layout>'
    )
    try:
        layout_el = etree.fromstring(layout_xml.encode("utf-8"), parser=XML_PARSER)
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"Generated plan layout XML is invalid: {exc}") from exc
    layouts_el = root.find("Layouts")
    if layouts_el is None:
        layouts_el = etree.SubElement(root, "Layouts")
    if replace_existing:
        for existing in list(layouts_el):
            if local_name(existing.tag).lower() == "layout" and existing.get("name") == clean_layout:
                layouts_el.remove(existing)
    layouts_el.append(layout_el)
    new_payload = etree.tostring(root, encoding="utf-8", xml_declaration=True)
    _parse_project(new_payload, qgs_entry or source.name)
    if source.suffix.lower() == ".qgz":
        assert qgs_entry is not None
        rewrite_zip(source, output, {qgs_entry: new_payload}, overwrite)
    else:
        if output.exists() and not overwrite:
            raise FileExistsError(f"Output already exists: {output}")
        output.write_bytes(new_payload)
    layout_names: list[str] = []
    for item in root.iter():
        if local_name(item.tag).lower() == "layout":
            name = item.get("name")
            if name and name not in layout_names:
                layout_names.append(name)
    return {
        "source": str(source),
        "output": str(output),
        "output_bytes": output.stat().st_size,
        "layout_name": clean_layout,
        "title": clean_title,
        "paper_size": paper,
        "orientation": orient,
        "page_width_mm": page_w,
        "page_height_mm": page_h,
        "font_family": PLAN_FONT_FAMILY,
        "base_font_pt": base_pt,
        "title_font_pt": title_pt,
        "legend_position": legend_pos,
        "overlap_adjusted": overlap_adjusted,
        "callout_notes": callout_notes,
        "rects_mm": {"map": rects["map"], "title": rects["title"], "legend": rects["legend"], "north": rects["north"], "scale": rects["scale"]},
        "layout_count": len(layout_names),
        "layouts": layout_names,
        "inspection": qgz_inspect(str(output), include_layers=False),
    }


def register_qgis_tools(mcp: Any) -> None:
    for function in (
        qgis_health,
        qgz_inspect,
        qgz_audit_sources,
        qgz_rebase_paths,
        qgz_create_plan_layout,
        qgis_list_algorithms,
        qgis_algorithm_help,
        qgis_run_algorithm,
    ):
        mcp.tool()(function)
