"""Fluent static (matplotlib) and interactive (folium) maps for EDMT.

Typical use::

    from edmt.mapping import Map

    (Map(gdf, mode="static")
        .add_polygons(column="population", fill_color="YlGn")
        .add_basemap("CartoDB_Positron")
        .add_title("Population")
        .add_scale_bar()
        .add_compass()
        .add_legend(title="People")
        .save("map.png"))
"""
import ast
import html
import logging
import math
import numbers
import os
import re
import warnings
from base64 import b64encode
from importlib import metadata
from pathlib import Path
from typing import Optional, Union
from xml.etree.ElementTree import ParseError, fromstring

import contextily as ctx
import folium
import geopandas as gpd
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import pyproj
import rasterio
import requests
import xyzservices
from matplotlib import colormaps
from matplotlib.cm import ScalarMappable
from matplotlib.lines import Line2D
from matplotlib.colors import Normalize, is_color_like, to_hex
from matplotlib.patches import Patch
from matplotlib.path import Path as MplPath
from matplotlib.transforms import Affine2D
from matplotlib_scalebar.scalebar import ScaleBar
from rasterio.enums import Resampling
from rasterio.warp import transform_bounds
from shapely.geometry import Polygon
from shapely.geometry.polygon import orient

# A library must not configure the user's logging; they decide what to see.
logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

try:
    _VERSION = metadata.version("edmt")
except metadata.PackageNotFoundError:   # running from a source tree that is not installed
    _VERSION = "dev"

# Tile servers (OpenStreetMap in particular) block anonymous clients; they ask apps to say who they are.
USER_AGENT = f"EDMT/{_VERSION} (+https://github.com/envdmt/EDMT)"

# Basemaps that used to be offered, and what to use instead
_RETIRED_BASEMAPS = {
    'CartoDB_Positron': "CARTO now requires an API key for its tiles. Use 'Esri_LightGray' for a similar "
                        "light, neutral look.",
    'Stamen_Terrain': "Stamen tiles now need an API key. Use 'OpenTopoMap' or 'Esri_Topo' instead.",
}

# Two far-apart land areas at zoom 8: any real basemap draws them differently
_PROBE_PLACES = ((36.82, -1.29), (2.35, 48.85))   # Nairobi, Paris
_PLACEHOLDER_CACHE: dict = {}


def _basemap_status(template: str, timeout: float = 15) -> str:
    """'ok', or why a tile URL template is not usable. Servers that refuse an app often still answer
    HTTP 200 with a picture saying so, so the same picture coming back for two places gives them away."""
    import mercantile
    try:
        replies = []
        for lon, lat in _PROBE_PLACES:
            t = mercantile.tile(lon, lat, 8)
            r = requests.get(template.format(z=t.z, x=t.x, y=t.y),
                             headers={'User-Agent': USER_AGENT}, timeout=timeout)
            replies.append((r.status_code, r.headers.get('content-type', ''), r.content))
    except Exception as e:
        return f"unreachable ({type(e).__name__})"
    for code, kind, _ in replies:
        if code != 200:
            return f"HTTP {code}"
        if not kind.startswith('image'):
            return f"not an image ({kind or 'unknown type'})"
    if replies[0][2] == replies[1][2]:
        return "placeholder tiles (blocked, or an API key is required)"
    return "ok"


def _returns_placeholder_tiles(template: str) -> bool:
    """True when the server answers with the same 'blocked' / 'API key required' picture for every tile.
    Checked once per URL per session; if the check itself cannot run, assume the basemap is fine."""
    if template not in _PLACEHOLDER_CACHE:
        status = _basemap_status(template, timeout=10)
        if status.startswith("unreachable"):
            return False
        _PLACEHOLDER_CACHE[template] = status
    return _PLACEHOLDER_CACHE[template].startswith("placeholder")


RASTER_SUFFIXES = {".tif", ".tiff", ".vrt", ".img", ".jp2"}
DEFAULT_POINT_SIZE = 10    # points; used for categories a size dict does not mention
MANY_CATEGORIES = 12     # above this, a categorical legend moves outside the map
MAX_RASTER_PIXELS = 2000  # longest side drawn; larger rasters are averaged down

POINT_TYPES = ["Point", "MultiPoint"]
LINE_TYPES = ["LineString", "MultiLineString"]
POLYGON_TYPES = ["Polygon", "MultiPolygon"]

COMPASS_POSITIONS = ["top-right", "top-left", "bottom-right", "bottom-left", "top-center", "bottom-center"]
LEGEND_POSITIONS = ["top-right", "top-left", "bottom-right", "bottom-left"]

# matplotlib `loc` names for each of our position names
_MPL_LOC = {
    "top-right": "upper right", "top-left": "upper left",
    "bottom-right": "lower right", "bottom-left": "lower left",
    "top-center": "upper center", "bottom-center": "lower center",
}
# where the north arrow sits, in axes fractions (leaves room for the "N")
_AXES_XY = {
    "top-right": (0.94, 0.84), "top-left": (0.06, 0.84),
    "bottom-right": (0.94, 0.12), "bottom-left": (0.06, 0.12),
    "top-center": (0.5, 0.84), "bottom-center": (0.5, 0.12),
}
# CSS used by the interactive renderer
_CSS_POS = {
    "top-right": "top: 10px; right: 10px;", "top-left": "top: 10px; left: 10px;",
    "bottom-right": "bottom: 10px; right: 10px;", "bottom-left": "bottom: 10px; left: 10px;",
    "top-center": "top: 10px; left: 50%; transform: translateX(-50%);",
    "bottom-center": "bottom: 10px; left: 50%; transform: translateX(-50%);",
}


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
def _is_cmap_name(value) -> bool:
    return isinstance(value, str) and value in colormaps


def _plain_text(markup: str) -> str:
    """Strip HTML tags/entities (tile attributions are written for Leaflet)."""
    return html.unescape(re.sub(r"<[^>]+>", "", markup or ""))


def _spread_colors(n: int) -> list:
    """n clearly different colours, ordered so that neighbouring categories look different.

    Used when there are more categories than a qualitative palette has colours.
    """
    base = colormaps['turbo']
    colors = [base(0.05 + 0.9 * i / max(n - 1, 1)) for i in range(n)]
    stride = next((k for k in range(max(int(n * 0.618), 1), 0, -1) if math.gcd(k, n) == 1), 1)
    return [colors[(i * stride) % n] for i in range(n)]


def _validate_xy(xy):
    """None, or an (x, y) pair of numbers -> a tuple of floats."""
    if xy is None:
        return None
    if (not isinstance(xy, (tuple, list)) or len(xy) != 2
            or not all(isinstance(v, numbers.Real) and not isinstance(v, bool) for v in xy)):
        raise ValueError("xy must be two numbers (x, y), e.g. (0.9, 0.85)")
    return (float(xy[0]), float(xy[1]))


def _nearest_spot(xy, allow_center: bool = True) -> str:
    """The named position closest to an (x, y) fraction, for renderers that cannot place exactly."""
    x, y = xy
    if allow_center:
        horizontal = 'left' if x < 1 / 3 else 'right' if x > 2 / 3 else 'center'
    else:
        horizontal = 'left' if x < 0.5 else 'right'
    return f"{'top' if y >= 0.5 else 'bottom'}-{horizontal}"


def _as_hex_list(value, n: int) -> list:
    """One colour -> n copies; a list of colours -> hex list."""
    if isinstance(value, (list, tuple, np.ndarray, pd.Series)) and not is_color_like(value):
        return [to_hex(c) for c in value]
    return [to_hex(value)] * n


def _read_svg(svg) -> str:
    """SVG markup, or the path to an .svg file, -> markup."""
    if isinstance(svg, Path) or (isinstance(svg, str) and '<' not in svg):   # it is meant to be a file path
        if not os.path.isfile(svg):
            raise FileNotFoundError(f"SVG file not found: {svg}")
        return Path(svg).read_text(encoding="utf-8")
    return str(svg)


# SVG elements that are never drawn directly (definitions, clipping, metadata...)
_SVG_NOT_DRAWN = {'defs', 'clipPath', 'mask', 'symbol', 'pattern', 'marker', 'metadata', 'title', 'desc',
                  'style', 'script', 'linearGradient', 'radialGradient', 'filter', 'use', 'text', 'image'}
_NUMBER = re.compile(r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?')


def _svg_number(value, default: float = 0.0) -> float:
    """'10', '10.5px', ' 3 ' -> float. (Percentages and other units are not interpreted.)"""
    match = _NUMBER.match(str(value).strip()) if value is not None else None
    return float(match.group()) if match else default


def _svg_transform(text: Optional[str]) -> Affine2D:
    """An SVG transform list ('translate(5 5) rotate(90)') -> one matrix."""
    steps = []
    for name, args in re.findall(r'(\w+)\s*\(([^)]*)\)', text or ''):
        v = [float(x) for x in _NUMBER.findall(args)]
        if name == 'matrix' and len(v) == 6:
            steps.append(Affine2D.from_values(*v))
        elif name == 'translate' and v:
            steps.append(Affine2D().translate(v[0], v[1] if len(v) > 1 else 0.0))
        elif name == 'scale' and v:
            steps.append(Affine2D().scale(v[0], v[1] if len(v) > 1 else v[0]))
        elif name == 'rotate' and v:
            steps.append(Affine2D().rotate_deg_around(*(v[1:3] if len(v) >= 3 else (0, 0)), v[0]))
        elif name == 'skewX' and v:
            steps.append(Affine2D.from_values(1, 0, np.tan(np.radians(v[0])), 1, 0, 0))
        elif name == 'skewY' and v:
            steps.append(Affine2D.from_values(1, np.tan(np.radians(v[0])), 0, 1, 0, 0))
    total = Affine2D()
    for step in reversed(steps):     # SVG applies the last item in the list first; `a + b` means a, then b
        total = total + step
    return total


def _svg_css_rules(root) -> dict:
    """Simple CSS from <style> blocks (``.cls-1{fill:none}``, ``path,circle{...}``), as {selector: {prop: value}}.
    Illustrator and many icon packs colour their shapes this way instead of with attributes."""
    rules: dict = {}
    for el in root.iter():
        if el.tag.split('}')[-1] != 'style' or not el.text:
            continue
        text = re.sub(r'/\*.*?\*/', '', el.text, flags=re.S)
        for selectors, body in re.findall(r'([^{}]+)\{([^}]*)\}', text):
            decls = {k.strip(): v.strip() for k, v in (d.split(':', 1) for d in body.split(';') if ':' in d)}
            for selector in selectors.split(','):
                rules.setdefault(selector.strip(), {}).update(decls)
    return rules


def _svg_style(el, rules: Optional[dict] = None) -> dict:
    """An element's presentation properties: attributes, then CSS rules for its tag and classes,
    then the inline style='' (later ones win)."""
    out = {k: v for k, v in el.attrib.items() if k != 'style'}
    rules = rules or {}
    out.update(rules.get(el.tag.split('}')[-1], {}))
    for cls in el.attrib.get('class', '').split():
        out.update(rules.get('.' + cls, {}))
    for part in el.attrib.get('style', '').split(';'):
        if ':' in part:
            key, val = part.split(':', 1)
            out[key.strip()] = val.strip()
    return out


def _is_white(fill: str) -> bool:
    return fill.replace(' ', '') in ('white', '#fff', '#ffffff', 'rgb(255,255,255)')


def _svg_shape_paths(tag: str, a: dict) -> list:
    """The outline(s) of a basic SVG shape, as matplotlib paths in the shape's own coordinates."""
    from svgpath2mpl import parse_path

    if tag == 'path':
        return [parse_path(a['d'])] if a.get('d') else []
    if tag == 'circle':
        r = _svg_number(a.get('r'))
        return [MplPath.circle((_svg_number(a.get('cx')), _svg_number(a.get('cy'))), r)] if r > 0 else []
    if tag == 'ellipse':
        rx, ry = _svg_number(a.get('rx')), _svg_number(a.get('ry'))
        if rx <= 0 or ry <= 0:
            return []
        t = Affine2D().scale(rx, ry).translate(_svg_number(a.get('cx')), _svg_number(a.get('cy')))
        return [t.transform_path(MplPath.unit_circle())]
    if tag == 'rect':
        x, y, w, h = (_svg_number(a.get(k)) for k in ('x', 'y', 'width', 'height'))
        if w <= 0 or h <= 0:
            return []
        rx, ry = a.get('rx'), a.get('ry')
        rx = _svg_number(rx, _svg_number(ry)) if rx is not None or ry is not None else 0.0
        ry = _svg_number(ry, rx) if a.get('ry') is not None else rx
        rx, ry = min(rx, w / 2), min(ry, h / 2)
        if rx <= 0 or ry <= 0:
            return [MplPath([(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)], closed=True)]
        d = (f"M{x + rx} {y} H{x + w - rx} A{rx} {ry} 0 0 1 {x + w} {y + ry} V{y + h - ry} "
             f"A{rx} {ry} 0 0 1 {x + w - rx} {y + h} H{x + rx} A{rx} {ry} 0 0 1 {x} {y + h - ry} "
             f"V{y + ry} A{rx} {ry} 0 0 1 {x + rx} {y} Z")
        return [parse_path(d)]
    if tag in ('polygon', 'polyline'):       # a filled polyline closes itself, like a polygon
        nums = [float(n) for n in _NUMBER.findall(a.get('points', ''))]
        pts = list(zip(nums[0::2], nums[1::2]))
        return [MplPath(pts + [pts[0]], closed=True)] if len(pts) >= 3 else []   # closed=True ignores the last vertex
    return []


def _signed_area(xy: np.ndarray) -> float:
    x, y = xy[:, 0], xy[:, 1]
    return 0.5 * float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def _fill_geometry(paths: list, evenodd: bool, k: float):
    """What one SVG element fills, as a shapely geometry, following its fill rule.
    Curves are flattened at scale ``k`` so the outline stays smooth."""
    polys = []
    for path in paths:
        for xy in path.to_polygons(Affine2D().scale(k), closed_only=True):
            if len(xy) >= 3:
                polys.append(xy)
    if not polys:
        return None
    if evenodd:                       # every overlap toggles: nested shapes become holes
        geom = None
        for xy in polys:
            shape = Polygon(xy).buffer(0)
            geom = shape if geom is None else geom.symmetric_difference(shape)
        return geom
    # non-zero: shapes wound the same way as the biggest one add, opposite ones cut holes
    polys.sort(key=lambda xy: -abs(_signed_area(xy)))
    reference = np.sign(_signed_area(polys[0])) or 1.0
    geom = None
    for xy in polys:
        shape = Polygon(xy).buffer(0)
        if np.sign(_signed_area(xy)) == reference or geom is None:
            geom = shape if geom is None else geom.union(shape)
        else:
            geom = geom.difference(shape)
    return geom


def _geometry_to_path(geom, k: float) -> MplPath:
    polygons = [g for g in getattr(geom, 'geoms', [geom]) if isinstance(g, Polygon) and not g.is_empty]
    verts, codes = [], []
    for polygon in polygons:
        polygon = orient(polygon, 1.0)        # outer ring counter-clockwise, holes clockwise: holes stay holes
        for ring in (polygon.exterior, *polygon.interiors):
            xy = np.asarray(ring.coords) / k
            verts.extend(xy)
            codes.extend([MplPath.MOVETO] + [MplPath.LINETO] * (len(xy) - 2) + [MplPath.CLOSEPOLY])
    if not verts:
        raise ValueError("nothing is left to draw once the white parts are cut out")
    return MplPath(np.array(verts), codes)


def _svg_features(root) -> list:
    """Things in an SVG that EDMT cannot draw, in plain words (the shapes still are drawn)."""
    rules = _svg_css_rules(root)
    notes = set()
    for el in root.iter():
        tag = el.tag.split('}')[-1]
        a = _svg_style(el, rules)
        if tag in ('use', 'text', 'image'):
            notes.add(f"<{tag}> is not drawn")
        if tag in ('linearGradient', 'radialGradient') or 'url(' in a.get('fill', ''):
            notes.add("gradients are drawn as a solid colour")
        if a.get('stroke', 'none') not in ('none', '') and tag in ('path', 'circle', 'ellipse', 'rect', 'polygon', 'polyline', 'line'):
            notes.add("strokes (outlines) are not drawn, only fills")
        if 'clip-path' in a or 'mask' in a or tag in ('clipPath', 'mask'):
            notes.add("clipping and masks are ignored")
        if tag == 'filter' or 'filter' in a:
            notes.add("filters (shadows, blurs) are ignored")
        if tag == 'line':
            notes.add("<line> has no area, so it is not drawn")
    return sorted(notes)


def _svg_marker(svg: str) -> MplPath:
    """Turn the filled shapes of an SVG into one matplotlib marker path.

    Understands path, circle, ellipse, rect, polygon and polyline, nested groups and their transforms,
    CSS classes from <style>, fill-rule (evenodd holes), fill="none" / display:none, and white shapes
    drawn on top of other shapes (treated as cut-outs). Other colours are not used: the map colours the
    marker. Outline-only icons (shapes with a stroke and no fill) are not supported.
    """
    try:
        root = fromstring(_read_svg(svg))
    except ParseError as e:
        raise ValueError(f"this is not valid SVG markup ({e})") from e
    rules = _svg_css_rules(root)
    ops = []      # in drawing order: (is_cut_out, paths in marker coordinates, evenodd)

    def walk(el, parent_t: Affine2D, inherited: dict) -> None:
        tag = el.tag.split('}')[-1]
        if tag in _SVG_NOT_DRAWN:
            return
        a = _svg_style(el, rules)
        if a.get('display') == 'none' or a.get('visibility') == 'hidden':
            return
        t = _svg_transform(a.get('transform')) + parent_t       # this element's matrix, then its parents'
        state = {'fill': a.get('fill', inherited['fill']).strip().lower(),
                 'rule': a.get('fill-rule', inherited['rule']).strip().lower()}
        for child in el:
            walk(child, t, state)
        if state['fill'] in ('none', 'transparent'):
            return
        paths = [t.transform_path(p) for p in _svg_shape_paths(tag, a)]
        if paths:
            ops.append((_is_white(state['fill']), paths, state['rule'] == 'evenodd'))

    walk(root, Affine2D(), {'fill': 'black', 'rule': 'nonzero'})
    if not any(not cut for cut, _, _ in ops):
        raise ValueError("the SVG has no filled shapes (path, circle, ellipse, rect, polygon, polyline). "
                         "Outline icons drawn only with strokes are not supported: use a filled version")

    if not any(cut or evenodd for cut, _, evenodd in ops):
        path = MplPath.make_compound_path(*[p for _, paths, _ in ops for p in paths])    # exact curves
    else:
        everything = MplPath.make_compound_path(*[p for _, paths, _ in ops for p in paths]).get_extents()
        k = 400.0 / max(everything.width, everything.height, 1e-9)
        geom = None
        for cut, paths, evenodd in ops:
            shape = _fill_geometry(paths, evenodd, k)
            if shape is None:
                continue
            if cut:
                geom = geom.difference(shape) if geom is not None else None   # nothing underneath: nothing to cut
            else:
                geom = shape if geom is None else geom.union(shape)
        path = _geometry_to_path(geom, k)

    # SVG's y axis points down and its origin is the top-left corner: flip it
    # upright and centre it, so the marker sits on the point it marks.
    verts = path.vertices.copy()
    verts[:, 1] *= -1
    verts -= (verts.min(axis=0) + verts.max(axis=0)) / 2
    return MplPath(verts, path.codes)


def check_svg(source) -> dict:
    """Test one SVG (markup or file path): ``{'ok': bool, 'message': str, 'notes': [what is not drawn]}``."""
    try:
        root = fromstring(_read_svg(source))
        _svg_marker(source)
    except (ValueError, OSError) as e:
        return {'ok': False, 'message': str(e), 'notes': []}
    return {'ok': True, 'message': 'ok', 'notes': _svg_features(root)}


def _coloured_svg(markup: str, colour: str) -> str:
    """The SVG with ``colour`` as its default fill (shapes that set their own fill keep it).
    Adds the SVG namespace when missing, which browsers need to show it as an image."""
    match = re.search(r'<svg\b[^>]*>', markup)
    if not match:
        return markup
    tag = match.group()
    new = re.sub(r'\sfill\s*=\s*("[^"]*"|\'[^\']*\')', '', tag, count=1) if re.search(r'\sfill\s*=', tag) else tag
    if re.search(r'\sfill\s*=\s*["\']none["\']', tag):
        new = tag                              # an outline-only root: leave it alone
    else:
        new = new.replace('<svg', f'<svg fill="{colour}"', 1)
    if 'xmlns=' not in new:
        new = new.replace('<svg', '<svg xmlns="http://www.w3.org/2000/svg"', 1)
    return markup.replace(tag, new, 1)


def _require_widgets():
    try:
        import ipywidgets as widgets
        from IPython.display import clear_output, display
    except ImportError as e:  # pragma: no cover
        raise ImportError("Widgets need ipywidgets: pip install ipywidgets") from e
    return widgets, clear_output, display


class Map:
    """Build a map layer by layer, then draw it statically or interactively.

    Args:
        data: GeoDataFrame, or a path to a vector file (GeoJSON, GeoPackage,
            Shapefile...) or a raster file (GeoTIFF...).
        mode: ``'static'`` (matplotlib) or ``'interactive'`` (folium).
        width: Width in pixels.
        height: Height in pixels.
    """

    # Used for the interactive north arrow and as the default marker for a custom SVG
    FALLBACK_COMPASS_SVG = '''
    <svg width="50" height="50" viewBox="0 0 100 100" xmlns="http://www.w3.org/2000/svg">
      <path d="M50 10 L70 50 L50 90 L30 50 Z" fill="black"/>
      <text x="50" y="20" font-size="20" text-anchor="middle" fill="white">N</text>
    </svg>
    '''

    DEFAULT_COMPASS_SVG_PATH = None  # kept for backwards compatibility

    # Tile URLs use only {x}/{y}/{z}: that is what both contextily and Leaflet accept.
    # `max_zoom` stops contextily asking a server for zoom levels it does not have.
    # Run Map.check_basemaps() to test them from your machine.
    PREDEFINED_BASEMAPS = {
        'World_Imagery': {
            'tiles': 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
            'attr': 'Tiles &copy; Esri &mdash; Source: Esri, i-cubed, USDA, USGS, AEX, GeoEye, Getmapping, '
                    'Aerogrid, IGN, IGP, UPR-EGP, and the GIS User Community',
            'max_zoom': 18,
        },
        'Esri_LightGray': {
            'tiles': 'https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}',
            'attr': 'Tiles &copy; Esri &mdash; Esri, DeLorme, NAVTEQ',
            'max_zoom': 16,
        },
        'Esri_Streets': {
            'tiles': 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}',
            'attr': 'Tiles &copy; Esri &mdash; Source: Esri, DeLorme, NAVTEQ, USGS, Intermap, iPC, NRCAN, '
                    'Esri Japan, METI, Esri China (Hong Kong), Esri (Thailand), TomTom',
            'max_zoom': 18,
        },
        'Esri_Topo': {
            'tiles': 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}',
            'attr': 'Tiles &copy; Esri &mdash; Esri, DeLorme, NAVTEQ, TomTom, Intermap, iPC, USGS, FAO, NPS, '
                    'NRCAN, GeoBase, Kadaster NL, Ordnance Survey, Esri Japan, METI, Esri China (Hong Kong), '
                    'and the GIS User Community',
            'max_zoom': 18,
        },
        'OpenTopoMap': {
            'tiles': 'https://tile.opentopomap.org/{z}/{x}/{y}.png',
            'attr': 'Map data: &copy; OpenStreetMap contributors, SRTM | Style: &copy; OpenTopoMap (CC-BY-SA)',
            'max_zoom': 17,
        },
        # OpenStreetMap's volunteer servers refuse apps that do not follow their tile usage policy
        # (https://operations.osmfoundation.org/policies/tiles/). Fine for light use; check_basemaps()
        # tells you whether they accept EDMT from your machine.
        'OpenStreetMap': {
            'tiles': 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
            'attr': '&copy; OpenStreetMap contributors',
            'max_zoom': 19,
        },
    }

    @classmethod
    def check_basemaps(cls, timeout: float = 15) -> dict:
        """Test every predefined basemap from this machine and print the result.

        Returns ``{name: status}``; ``'ok'`` means the server sent real, different tiles for two places.
        Needs internet.
        """
        results = {name: _basemap_status(spec['tiles'], timeout) for name, spec in cls.PREDEFINED_BASEMAPS.items()}
        width = max(len(n) for n in results)
        for name, status in results.items():
            print(f"{name:<{width}}  {'ok ' if status == 'ok' else 'FAIL'}  {status}")
        return results

    def __init__(self, data: Union[gpd.GeoDataFrame, str, Path], mode: str = 'static',
                 width: int = 800, height: int = 600):
        if mode not in ('static', 'interactive'):
            raise ValueError("Mode must be 'static' or 'interactive'")

        self.raster_path: Optional[str] = None
        if isinstance(data, (str, Path)):
            path = str(data)
            if Path(path).suffix.lower() in RASTER_SUFFIXES:
                with rasterio.open(path) as src:
                    crs = src.crs
                self.raster_path = path
                self.data = path
                self.crs = crs.to_string() if crs else "EPSG:4326"
            else:
                self._set_vector(gpd.read_file(path))
        elif isinstance(data, gpd.GeoDataFrame):
            self._set_vector(data)
        else:
            raise ValueError("Data must be a GeoDataFrame or a path to a vector or raster file")

        self.mode = mode
        self.width = width
        self.height = height
        self.layers = []
        self.components = {'scale_bar': None, 'compass': None, 'legend': None, 'grid_guide': None}
        self.basemap = None
        self.title = None
        self.widgets = {}

    # ------------------------------------------------------------------ data
    def _set_vector(self, gdf: gpd.GeoDataFrame) -> None:
        gdf = gdf[~gdf.geometry.isna()].copy()
        if gdf.empty:
            raise ValueError("GeoDataFrame is empty")
        if gdf.crs is None:
            logger.warning("No CRS defined in data. Assuming EPSG:4326.")
            gdf = gdf.set_crs("EPSG:4326")
        invalid = ~gdf.geometry.is_valid
        if invalid.any():
            logger.warning("Repaired %d invalid geometries with make_valid.", int(invalid.sum()))
            gdf.loc[invalid, gdf.geometry.name] = gdf.loc[invalid].geometry.make_valid()
        self.data = gdf
        self.crs = gdf.crs.to_string()

    def set_projection(self, crs: str) -> 'Map':
        """Reproject the data (vector only) to ``crs``, e.g. ``'EPSG:32737'``."""
        if self.raster_path is not None:
            raise ValueError("Reprojecting a raster is not supported; reproject the file first")
        try:
            self.data = self.data.to_crs(crs)
        except Exception as e:
            logger.error("Failed to reproject to %s: %s", crs, e)
            raise ValueError(f"Invalid CRS: {crs}") from e
        self.crs = self.data.crs.to_string()
        return self

    # ---------------------------------------------------------------- layers
    @staticmethod
    def _check_color(value, name: str, column: Optional[str], n: int) -> None:
        if column is None:
            ok = is_color_like(value) or (
                isinstance(value, (list, tuple, np.ndarray)) and len(value) == n
                and all(is_color_like(c) for c in value))
            hint = "a colour (e.g. 'red', '#ff0000') or one colour per row"
        else:
            ok = isinstance(value, dict) or _is_cmap_name(value) or is_color_like(value)
            hint = "a colour, a colormap name (e.g. 'viridis'), or a {value: colour} dict"
        if not ok:
            raise ValueError(f"Invalid {name} {value!r}: expected {hint}")

    def _add_vector_layer(self, kind: str, label: str, geom_types: list, column: Optional[str],
                          popup: bool, alpha: float, **style) -> 'Map':
        if self.raster_path is not None:
            raise ValueError(f"Data must be a GeoDataFrame to add {label}")
        if not self.data.geometry.type.isin(geom_types).any():
            raise ValueError(f"Data must contain {' or '.join(geom_types)} geometries")
        column = column or None
        if column is not None and column not in self.data.columns:
            raise ValueError(f"Column '{column}' not found in data")
        if not 0 <= alpha <= 1:
            raise ValueError("alpha must be between 0 and 1")
        if isinstance(popup, (list, tuple)):
            unknown = [c for c in popup if c not in self.data.columns or c == self.data.geometry.name]
            if unknown or not popup:
                raise ValueError(f"popup columns not found in data: {unknown or popup}. "
                                 f"Columns: {[c for c in self.data.columns if c != self.data.geometry.name]}")
            popup = list(popup)
        elif not isinstance(popup, bool):
            raise ValueError("popup must be True, False, or a list of column names")
        for key in ('fill_color', 'line_color'):
            if style.get(key) is not None:
                self._check_color(style[key], key, column, len(self.data))
        if column is not None:
            present = set(self.data[column].dropna().unique())
            for key in ('fill_color', 'line_color', 'marker_svg', 'size'):
                spec = style.get(key)
                if isinstance(spec, dict):
                    missing = [k for k in spec if k not in present]
                    if missing:
                        logger.warning("%s: %s not found in column '%s' (they match nothing). The column holds: %s",
                                       key, ', '.join(repr(k) for k in missing), column,
                                       ', '.join(repr(v) for v in sorted(present, key=str)[:30]))
        self.layers.append({'type': kind, 'column': column, 'geom_types': geom_types,
                            'style': {'alpha': alpha, **style}, 'popup': popup})
        return self

    @staticmethod
    def _prepare_markers(marker_svg, column):
        """Check the SVG(s) now, so a bad icon fails here with a clear message, not at drawing time."""
        if marker_svg is None:
            return None, None

        def parse(svg, label):
            try:
                return _svg_marker(svg)
            except Exception as e:
                raise ValueError(f"marker_svg{label} cannot be used: {e}") from e

        if isinstance(marker_svg, dict):
            if column is None:
                raise ValueError("marker_svg as a {value: svg} dict needs `column` to say which values to match")
            if not marker_svg:
                raise ValueError("marker_svg is an empty dict")
            return dict(marker_svg), {k: parse(v, f"[{k!r}]") for k, v in marker_svg.items()}
        return marker_svg, parse(marker_svg, "")

    @staticmethod
    def _check_sizes(size, column) -> None:
        def positive(v) -> bool:
            return isinstance(v, numbers.Real) and not isinstance(v, bool) and v > 0
        if isinstance(size, dict):
            if column is None:
                raise ValueError("size as a {value: size} dict needs `column` to say which values to match")
            if not size:
                raise ValueError("size is an empty dict")
            bad = {k: v for k, v in size.items() if not positive(v)}
            if bad:
                raise ValueError(f"sizes must be positive numbers, got {bad}")
        elif not positive(size):
            raise ValueError(f"size must be a positive number, got {size!r}")

    def add_points(self, column: Optional[str] = None, color: Union[str, list, dict] = 'red',
                   alpha: float = 0.7, size: Union[float, dict] = DEFAULT_POINT_SIZE,
                   marker_svg: Union[str, Path, dict, None] = None, popup: bool = False) -> 'Map':
        """Add point geometries.

        Args:
            column: Column to colour by (numeric -> colormap, otherwise categories).
            color: A colour, a colormap name (with ``column``), or a ``{value: colour}`` dict.
            alpha: Transparency, 0 to 1.
            size: Marker size in points, or a ``{value: size}`` dict to size each value of ``column``
                differently (values missing from the dict get 10).
            marker_svg: An icon instead of circles: SVG markup, the path to an .svg file, or a
                ``{value: svg}`` dict giving each value of ``column`` its own icon (values missing
                from the dict are drawn as circles). On static maps, dict entries are drawn in the order
                given, so later ones sit on top. See ``Map.check_svgs`` for testing your icons.
            popup: Interactive maps: True shows the ``column`` value when a point is clicked, or give a list of
                column names to show, e.g. ``['TOWN_NAME', 'TOWN_TYPE']``.
        """
        column = column or None
        self._check_sizes(size, column)
        raw, parsed = self._prepare_markers(marker_svg, column)
        return self._add_vector_layer('point', 'points', POINT_TYPES, column, popup, alpha,
                                      fill_color=color, line_color=color, size=size, marker_svg=raw,
                                      marker_paths=parsed, line_width=1.0)

    @staticmethod
    def check_svgs(source, show: bool = True) -> dict:
        """Test SVG icons before using them. ``source`` is a folder of .svg files, one file, a list of
        files, a ``{name: svg}`` dict, or SVG markup. Returns ``{name: {'ok', 'message', 'notes'}}`` and,
        with ``show=True``, prints a table and draws what EDMT makes of each icon."""
        if isinstance(source, (str, Path)) and os.path.isdir(source):
            items = {f.name: f for f in sorted(Path(source).glob('*.svg'))}
        elif isinstance(source, dict):
            items = dict(source)
        elif isinstance(source, (list, tuple)):
            items = {Path(x).name if os.path.isfile(str(x)) else f"icon {i + 1}": x for i, x in enumerate(source)}
        else:
            items = {Path(source).name if os.path.isfile(str(source)) else 'icon': source}
        if not items:
            raise ValueError(f"No .svg files found in {source}")
        results = {name: check_svg(src) for name, src in items.items()}
        if show:
            width = max(len(str(n)) for n in results)
            for name, r in results.items():
                print(f"{str(name):<{width}}  {'ok  ' if r['ok'] else 'FAIL'}  {r['message'] if not r['ok'] else ''}"
                      f"{'; '.join(r['notes'])}")
            usable = [(n, items[n]) for n, r in results.items() if r['ok']]
            cols = min(6, len(items))
            rows = -(-len(items) // cols)
            fig, axes = plt.subplots(rows, cols, figsize=(cols * 1.9, rows * 2.1), squeeze=False)
            for ax in axes.flat:
                ax.axis('off')
            for ax, (name, r) in zip(axes.flat, results.items()):
                if r['ok']:
                    ax.scatter([0], [0], marker=_svg_marker(items[name]), s=2200, c='crimson', linewidths=0)
                else:
                    ax.text(0, 0, 'refused', ha='center', color='gray')
                ax.set_xlim(-1, 1)
                ax.set_ylim(-1, 1)
                ax.set_title(str(name), fontsize=7)
            plt.show()
        return results

    def add_polylines(self, column: Optional[str] = None, color: Union[str, list, dict] = 'blue',
                      alpha: float = 0.7, linewidth: float = 2, popup: bool = False) -> 'Map':
        """Add line geometries. Arguments as in :meth:`add_points` (``popup`` too), plus ``linewidth``."""
        return self._add_vector_layer('line', 'polylines', LINE_TYPES, column, popup, alpha,
                                      fill_color=color, line_color=color, line_width=linewidth)

    def add_polygons(self, column: Optional[str] = None, fill_color: Union[str, list, dict] = 'blue',
                     line_color: Union[str, list, dict] = 'black', alpha: float = 0.7,
                     line_width: float = 1.0, popup: bool = False) -> 'Map':
        """Add polygon geometries.

        Args:
            column: Column to colour by (numeric -> colormap, otherwise categories).
            fill_color: A colour, a colormap name (with ``column``), or a ``{value: colour}`` dict.
            line_color: Edge colour (or a ``{value: colour}`` dict with ``column``).
            alpha: Transparency, 0 to 1 (fill and edge).
            line_width: Edge width.
            popup: Interactive maps: True shows the ``column`` value when clicked, or give a list of column names.
        """
        return self._add_vector_layer('polygon', 'polygons', POLYGON_TYPES, column, popup, alpha,
                                      fill_color=fill_color, line_color=line_color, line_width=line_width)

    def add_raster(self, cmap: str = 'viridis', alpha: float = 1.0, bands: Optional[list] = None) -> 'Map':
        """Add the raster. ``bands`` are 1-based: one band uses ``cmap``, three are drawn as RGB."""
        if self.raster_path is None:
            raise ValueError("Data must be a raster file to add a raster layer")
        if cmap not in colormaps:
            raise ValueError(f"Unknown colormap {cmap!r}")
        bands = list(bands or [1])
        if len(bands) not in (1, 3):
            raise ValueError("bands must list one band (colormap) or three bands (RGB)")
        self.layers.append({'type': 'raster', 'column': None, 'popup': False,
                            'style': {'cmap': cmap, 'alpha': alpha, 'bands': bands}})
        return self

    def add_basemap(self, basemap: str = 'OpenStreetMap', custom_tiles: Optional[str] = None,
                    attr: Optional[str] = None) -> 'Map':
        """Use a predefined basemap (see ``Map.PREDEFINED_BASEMAPS``; ``Map.check_basemaps()`` tests them),
        or ``custom_tiles`` (a URL with {z}/{x}/{y})."""
        if custom_tiles:
            self.basemap = {'tiles': custom_tiles, 'attr': attr or "Custom"}
        elif basemap in self.PREDEFINED_BASEMAPS:
            self.basemap = self.PREDEFINED_BASEMAPS[basemap]
        elif basemap in _RETIRED_BASEMAPS:
            raise ValueError(f"Basemap '{basemap}' is no longer available. {_RETIRED_BASEMAPS[basemap]}")
        else:
            raise ValueError(f"Basemap must be one of {list(self.PREDEFINED_BASEMAPS)} or give custom_tiles")
        return self

    def add_title(self, title: str) -> 'Map':
        self.title = title
        return self

    def add_scale_bar(self, position: str = 'bottom-left', units: str = 'km', scale: float = 1.0,
                      xy: Optional[tuple] = None) -> 'Map':
        """Add a scale bar. ``units``: 'km', 'm' or 'mi'. Distances are measured on the ground
        (geodesic for lat/lon data). Static mode only; interactive maps get Leaflet's scale control.

        ``xy`` places the bar's centre exactly, as ``(x, y)`` fractions of the map frame
        ((0, 0) bottom-left, (1, 1) top-right; outside 0 to 1 is beside the map) and overrides ``position``.
        """
        xy = _validate_xy(xy)
        if position not in _MPL_LOC:
            raise ValueError(f"position must be one of {list(_MPL_LOC)}")
        if units not in ('km', 'm', 'mi'):
            raise ValueError("units must be 'km', 'm' or 'mi'")
        self.components['scale_bar'] = {'position': position, 'units': units, 'scale': scale, 'xy': xy}
        return self

    def add_compass(self, position: str = 'top-right', size: int = 50,
                    custom_svg: Optional[str] = None, svg_url: Optional[str] = None,
                    xy: Optional[tuple] = None) -> 'Map':
        """Add a north arrow.

        Args:
            position: One of 'top-right', 'top-left', 'bottom-right', 'bottom-left',
                'top-center', 'bottom-center'.
            size: Approximate size.
            custom_svg: SVG markup or path to an .svg file (its <path> elements are drawn).
            svg_url: URL of an SVG.
            xy: Exact place for the arrow's centre as ``(x, y)`` fractions of the map frame:
                (0, 0) is the bottom-left corner and (1, 1) the top-right. Overrides ``position``.
                Values outside 0 to 1 put the arrow beside the map, e.g. ``xy=(1.08, 0.9)``.
                Exact on static maps; interactive maps use the nearest of the six named spots.
        """
        xy = _validate_xy(xy)
        if position not in COMPASS_POSITIONS:
            logger.warning("Invalid position '%s'. Using 'top-right'.", position)
            position = 'top-right'

        svg, custom = None, False
        if svg_url:
            try:
                response = requests.get(svg_url, timeout=10)
                response.raise_for_status()
                if '<svg' in response.text[:2000]:
                    svg, custom = response.text, True
                else:
                    logger.warning("URL %s did not return SVG content.", svg_url)
            except requests.RequestException as e:
                logger.error("Failed to fetch SVG from %s: %s", svg_url, e)
        elif custom_svg:
            try:
                svg, custom = _read_svg(custom_svg), True
            except OSError as e:
                logger.error("Failed to read SVG %s: %s", custom_svg, e)

        if custom:
            try:
                fromstring(svg)
            except Exception as e:
                logger.error("Invalid SVG content: %s. Using the default north arrow.", e)
                svg, custom = None, False

        self.components['compass'] = {'position': position, 'size': size, 'xy': xy,
                                      'svg': svg or self.FALLBACK_COMPASS_SVG, 'custom': custom}
        return self

    def add_legend(self, title: Optional[str] = None, position: str = 'bottom-right',
                   labels: Optional[dict] = None, xy: Optional[tuple] = None) -> 'Map':
        """Add a legend: categories or a colour bar are built from the data;
        ``labels`` ({label: colour}) overrides that.

        ``xy`` places the legend's centre exactly, as ``(x, y)`` fractions of the map frame
        ((0, 0) bottom-left, (1, 1) top-right; outside 0 to 1 is beside the map) and overrides ``position``.
        Exact on static maps; interactive maps use the nearest corner.
        """
        xy = _validate_xy(xy)
        if position not in LEGEND_POSITIONS:
            logger.warning("Invalid legend position '%s'. Using 'bottom-right'.", position)
            position = 'bottom-right'
        self.components['legend'] = {'title': title, 'position': position, 'labels': labels or {}, 'xy': xy}
        return self

    def show_grid_guide(self, step: float = 0.1, show: bool = True) -> 'Map':
        """Overlay a red ruler on static maps to help choose ``xy`` values.

        The grid covers the map frame: (0, 0) is its bottom-left corner and (1, 1) its top-right.
        Read the numbers off the picture and pass them as ``xy=(x, y)`` to :meth:`add_compass`,
        :meth:`add_scale_bar` or :meth:`add_legend`. Remove the call from your final map.
        """
        if not show:
            self.components['grid_guide'] = None
            return self
        if not isinstance(step, numbers.Real) or isinstance(step, bool) or not 0 < step <= 0.5:
            raise ValueError("step must be a number above 0 and at most 0.5, e.g. 0.1")
        self.components['grid_guide'] = {'step': float(step)}
        return self

    def lonlat_to_xy(self, lon: float, lat: float, crs: str = 'EPSG:4326') -> tuple:
        """The ``xy`` fractions of a real-world place, for the map as it is now.

        ``map.lonlat_to_xy(41, -3.5)`` -> ``(0.84, 0.15)``: use that as ``xy=(0.84, 0.15)``.
        Pass ``crs`` if you give coordinates in another CRS. Valid for the current layers and
        projection; call it again after changing either. Static mode only.
        """
        saved, self.basemap = self.basemap, None      # no network needed just to measure
        try:
            fig, ax = self._render_static()
        finally:
            self.basemap = saved
        try:
            x, y = lon, lat
            if pyproj.CRS.from_user_input(crs) != pyproj.CRS.from_user_input(self.crs):
                x, y = pyproj.Transformer.from_crs(crs, self.crs, always_xy=True).transform(lon, lat)
            fx, fy = ax.transAxes.inverted().transform(ax.transData.transform((x, y)))
            return (float(fx), float(fy))
        finally:
            plt.close(fig)

    # ---------------------------------------------------------------- colours
    def _layer_data(self, layer: dict) -> gpd.GeoDataFrame:
        data = self.data[self.data.geometry.type.isin(layer['geom_types'])]
        if layer['type'] == 'point':
            data = data.explode(index_parts=False)
        if layer['column']:
            data = data.dropna(subset=[layer['column']])
        return data

    def _resolve_colors(self, layer: dict, data: gpd.GeoDataFrame) -> dict:
        """Work out one fill and one edge hex colour per row, plus what a legend needs."""
        style, column, n = layer['style'], layer['column'], len(data)
        face_spec, edge_spec = style['fill_color'], style['line_color']
        out = {'cmap': None, 'norm': None, 'categories': None}

        if column is None:
            face = _as_hex_list(face_spec, n)
        else:
            series = data[column]
            if pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series):
                cmap = colormaps[face_spec] if _is_cmap_name(face_spec) else colormaps['viridis']
                vmin, vmax = float(series.min()), float(series.max())
                norm = Normalize(vmin, vmax if vmax > vmin else vmin + 1.0)
                face = [to_hex(cmap(norm(v))) for v in series]
                out.update(cmap=cmap, norm=norm)
            else:
                cats = list(pd.unique(series))
                if isinstance(face_spec, dict):
                    # legend order follows the order of the dict you gave; values it does not mention come last
                    cats = [k for k in face_spec if k in set(cats)] + [c for c in cats if c not in face_spec]
                    mapping = {c: to_hex(face_spec.get(c, '#999999')) for c in cats}
                else:
                    cmap = colormaps[face_spec] if _is_cmap_name(face_spec) else colormaps['tab20']
                    if cmap.N <= 24 and len(cats) > cmap.N:
                        logger.warning("%d categories but the '%s' palette has only %d colours; using spread "
                                       "colours so no two categories share one. Consider grouping the "
                                       "categories or passing a {value: colour} dict.", len(cats), cmap.name, cmap.N)
                        colors = _spread_colors(len(cats))
                    elif cmap.N <= 24:  # qualitative palette, enough colours
                        colors = [cmap(i) for i in range(len(cats))]
                    else:               # continuous palette: spread the categories along it
                        colors = [cmap(i / max(len(cats) - 1, 1)) for i in range(len(cats))]
                    mapping = {c: to_hex(col) for c, col in zip(cats, colors)}
                face = [mapping[v] for v in series]
                out['categories'] = mapping

        if layer['type'] != 'polygon':
            edge = face
        elif column is not None and isinstance(edge_spec, dict):
            edge = [to_hex(edge_spec.get(v, 'black')) for v in data[column]]
        else:
            edge = _as_hex_list(edge_spec if is_color_like(edge_spec) else 'black', n)
        return {**out, 'face': face, 'edge': edge}

    # ----------------------------------------------------------------- raster
    def _read_raster(self, layer: dict) -> dict:
        """Read the raster (downsampled if huge) into an RGBA image and its extent."""
        style = layer['style']
        with rasterio.open(self.raster_path) as src:
            scale = max(src.height, src.width) / MAX_RASTER_PIXELS
            shape = (max(int(src.height / scale), 1), max(int(src.width / scale), 1)) if scale > 1 \
                else (src.height, src.width)
            arrays = [src.read(b, masked=True, out_shape=shape, resampling=Resampling.average)
                      for b in style['bands']]
            bounds, crs = src.bounds, src.crs
        extent = (bounds.left, bounds.right, bounds.bottom, bounds.top)
        if crs is not None and crs.to_string() != 'EPSG:4326':
            b = transform_bounds(crs, 'EPSG:4326', *bounds)
        else:
            b = tuple(bounds)
        res = {'extent': extent, 'bounds_4326': [[b[1], b[0]], [b[3], b[2]]], 'cmap': None, 'norm': None}

        if len(arrays) == 1:
            arr = arrays[0]
            cmap = colormaps[style['cmap']]
            vmin, vmax = float(arr.min()), float(arr.max())
            norm = Normalize(vmin, vmax if vmax > vmin else vmin + 1.0)
            res.update(rgba=cmap(norm(arr)), cmap=cmap, norm=norm)
        else:
            rgba = np.zeros(arrays[0].shape + (4,))
            for i, arr in enumerate(arrays):
                values = arr.astype(float).filled(np.nan)
                if arr.dtype == np.uint8:
                    rgba[..., i] = values / 255.0
                else:
                    lo, hi = np.nanpercentile(values, [2, 98])
                    rgba[..., i] = np.clip((values - lo) / (hi - lo if hi > lo else 1.0), 0, 1)
            rgba[..., 3] = (~np.ma.getmaskarray(arrays[0])).astype(float)
            res['rgba'] = np.nan_to_num(rgba)
        return res

    # ------------------------------------------------------------ public draw
    def render(self):
        """Draw the map and return it: ``(fig, ax)`` in static mode, a ``folium.Map`` otherwise."""
        if not self.layers:
            logger.warning("No layers added: the map will be empty.")
        return self._render_static() if self.mode == 'static' else self._render_interactive()

    def plot(self) -> Union[None, folium.Map]:
        """Show the map. Static mode displays a figure; interactive mode returns a ``folium.Map``."""
        result = self.render()
        if self.mode == 'static':
            plt.show()
            return None
        return result

    def save(self, filename: str) -> None:
        """Save a static map as an image/PDF/SVG (by extension), or an interactive map as HTML."""
        result = self.render()
        if self.mode == 'static':
            fig, _ = result
            fig.savefig(filename, dpi=300, bbox_inches='tight')
            plt.close(fig)
        else:
            result.save(filename)
        logger.info("Map saved as %s", filename)

    # ----------------------------------------------------------------- static
    def _metres_per_unit(self, xlim, ylim) -> float:
        """Ground metres in one map unit (per degree of longitude at the map centre for lat/lon)."""
        crs = pyproj.CRS.from_user_input(self.crs)
        if crs.is_geographic:
            lat = float(np.clip((ylim[0] + ylim[1]) / 2, -89.0, 89.0))
            x0, x1 = xlim
            if x0 == x1:
                return 111_320.0
            return crs.get_geod().inv(x0, lat, x1, lat)[2] / abs(x1 - x0)
        return crs.axis_info[0].unit_conversion_factor if crs.axis_info else 1.0

    def _render_static(self):
        fig, ax = plt.subplots(figsize=(self.width / 100, self.height / 100), dpi=100)
        resolved = []

        for layer in self.layers:
            style = layer['style']
            if layer['type'] == 'raster':
                img = self._read_raster(layer)
                ax.imshow(img['rgba'], extent=img['extent'], alpha=style['alpha'], interpolation='nearest')
                resolved.append(img)
                continue

            data = self._layer_data(layer)
            if data.empty:
                logger.warning("A %s layer has no features to draw.", layer['type'])
                continue
            colors = self._resolve_colors(layer, data)
            colors['layer_type'] = layer['type']
            resolved.append(colors)

            if layer['type'] == 'point':
                self._draw_points(ax, layer, data, colors)
                colors['markers'] = style['marker_paths']
                colors['point_size'] = style['size']
            elif layer['type'] == 'line':
                data.plot(ax=ax, color=colors['face'], alpha=style['alpha'], linewidth=style['line_width'])
            else:
                data.plot(ax=ax, facecolor=colors['face'], edgecolor=colors['edge'],
                          alpha=style['alpha'], linewidth=style['line_width'])

        self._set_aspect(ax)
        if any(layer['type'] == 'point' for layer in self.layers):
            ax.margins(0.08)      # keep big markers away from the frame

        if self.basemap:
            self._add_static_basemap(ax)

        # freeze the view so map furniture cannot change it
        ax.set_xlim(ax.get_xlim())
        ax.set_ylim(ax.get_ylim())

        if self.title:
            ax.set_title(self.title)
        if self.components['scale_bar']:
            self._add_static_scale_bar(ax)
        if self.components['compass']:
            self._add_static_compass(ax)
        if self.components['legend']:
            self._add_static_legend(fig, ax, resolved)
        if self.components['grid_guide']:
            self._draw_grid_guide(ax, self.components['grid_guide']['step'])
        return fig, ax

    def _set_aspect(self, ax) -> None:
        """Draw lat/lon data at 1/cos(latitude) so shapes are not stretched (as geopandas does)."""
        if self.raster_path is not None:
            return
        if pyproj.CRS.from_user_input(self.crs).is_geographic:
            _, miny, _, maxy = self.data.total_bounds
            ax.set_aspect(1 / np.cos(np.radians((miny + maxy) / 2)))
        else:
            ax.set_aspect('equal')

    @staticmethod
    def _row_sizes(layer: dict, data: gpd.GeoDataFrame) -> np.ndarray:
        size = layer['style']['size']
        if isinstance(size, dict):
            return np.array([float(size.get(v, DEFAULT_POINT_SIZE)) for v in data[layer['column']]])
        return np.full(len(data), float(size))

    def _draw_points(self, ax, layer: dict, data: gpd.GeoDataFrame, colors: dict) -> None:
        style, markers = layer['style'], layer['style']['marker_paths']
        x, y = data.geometry.x.to_numpy(), data.geometry.y.to_numpy()
        face, sizes = np.array(colors['face']), self._row_sizes(layer, data)
        common = dict(alpha=style['alpha'], linewidths=0)

        # (rows, marker) groups in drawing order; later groups sit on top
        everything = np.ones(len(data), dtype=bool)
        if isinstance(markers, dict):
            values = data[layer['column']].to_numpy()
            covered = np.isin(values, list(markers))
            groups = [(~covered, None)] + [(values == value, path) for value, path in markers.items()]
        else:
            groups = [(everything, markers)]
        for mask, marker in groups:
            if not mask.any():
                continue
            order = np.argsort(sizes[mask], kind='stable')      # small points are never hidden under big ones
            kw = {'marker': marker} if marker is not None else {}
            ax.scatter(x[mask][order], y[mask][order], c=face[mask][order], s=sizes[mask][order] ** 2, **kw, **common)

    def _add_static_basemap(self, ax) -> None:
        spec = self.basemap
        if _returns_placeholder_tiles(spec['tiles']):
            logger.error("This basemap's server is returning placeholder tiles (it is blocking the request, "
                         "or needs an API key), so the basemap is left out. Run Map.check_basemaps() to see "
                         "which basemaps work from here.")
            return
        provider = xyzservices.TileProvider(
            name='EDMT basemap', url=spec['tiles'], attribution=_plain_text(spec['attr']),
            **({'max_zoom': spec['max_zoom']} if 'max_zoom' in spec else {}))
        try:
            with warnings.catch_warnings():
                # contextily warns when it lowers the zoom to the provider's maximum; that is intended
                warnings.filterwarnings('ignore', message='.*zoom level.*')
                ctx.add_basemap(ax, source=provider, crs=self.crs, attribution=_plain_text(spec['attr']),
                                headers={'User-Agent': USER_AGENT})
        except Exception as e:  # offline, blocked tile server, ...: still give the user a map
            logger.error("Could not add basemap (%s). Drawing the map without it.", e)

    def _add_static_scale_bar(self, ax) -> None:
        cfg = self.components['scale_bar']
        metres = self._metres_per_unit(ax.get_xlim(), ax.get_ylim()) * cfg['scale']
        # 'horizontal-only': the bar measures along x, which is correct even where the
        # axes aspect is not 1 (lat/lon maps are drawn at 1/cos(latitude)).
        common = dict(location=_MPL_LOC[cfg['position']], rotation='horizontal-only')
        exact = dict(location='center', bbox_to_anchor=cfg['xy'], bbox_transform=ax.transAxes) \
            if cfg['xy'] is not None else {}

        def make(**more):
            if cfg['units'] == 'km':
                return ScaleBar(metres / 1000.0, units='km', **more)
            if cfg['units'] == 'mi':
                return ScaleBar(metres / 1609.344, units='mi', dimension='imperial-length', **more)
            return ScaleBar(metres, units='m', **more)

        try:
            bar = make(**{**common, **exact})
        except TypeError:   # an old matplotlib-scalebar without bbox_to_anchor
            logger.warning("This matplotlib-scalebar cannot place the bar at xy; upgrade it "
                           "(pip install -U matplotlib-scalebar). Using position '%s'.", cfg['position'])
            bar = make(**common)
        ax.add_artist(bar)

    def _add_static_compass(self, ax) -> None:
        cfg = self.components['compass']
        x, y = cfg['xy'] if cfg['xy'] is not None else _AXES_XY[cfg['position']]
        size = cfg['size']
        kw = dict(transform=ax.transAxes, linewidths=0.8, zorder=10, clip_on=False)

        if cfg['custom']:
            try:
                ax.scatter([x], [y], marker=_svg_marker(cfg['svg']), s=size ** 2, c='black', **kw)
                return
            except Exception as e:
                logger.error("Failed to render north arrow SVG (%s). Using the default arrow.", e)

        left = MplPath([(0, 1), (-0.5, -1), (0, -0.55), (0, 1)], closed=True)
        right = MplPath([(0, 1), (0, -0.55), (0.5, -1), (0, 1)], closed=True)
        ax.scatter([x], [y], marker=left, s=size ** 2, facecolor='black', edgecolor='black', **kw)
        ax.scatter([x], [y], marker=right, s=size ** 2, facecolor='white', edgecolor='black', **kw)
        ax.annotate('N', (x, y), xycoords='axes fraction', xytext=(0, size * 0.58), textcoords='offset points',
                    ha='center', va='bottom', fontsize=max(size * 0.3, 7), fontweight='bold', zorder=10)

    def _add_static_legend(self, fig, ax, resolved: list) -> None:
        cfg = self.components['legend']
        column = next((l['column'] for l in self.layers if l['column']), None)
        title = cfg['title'] or column

        def box_kwargs(many: bool = False) -> dict:
            if cfg['xy'] is not None:
                return dict(loc='center', bbox_to_anchor=cfg['xy'], bbox_transform=ax.transAxes)
            if many:   # a long legend would cover the map: put it beside the map
                return dict(loc='center left', bbox_to_anchor=(1.02, 0.5))
            return dict(loc=_MPL_LOC[cfg['position']])

        if cfg['labels']:
            handles = [Patch(facecolor=c, edgecolor='black', label=l) for l, c in cfg['labels'].items()]
            ax.legend(handles=handles, title=cfg['title'], **box_kwargs())
            return
        for item in resolved:
            if item.get('categories'):
                if item.get('layer_type') == 'point':     # show each category with its own symbol
                    markers = item.get('markers')
                    sizes = item.get('point_size')
                    handles = [Line2D([], [], linestyle='', markerfacecolor=c, markeredgecolor=c, label=str(v),
                                      markersize=float(np.clip(
                                          sizes.get(v, DEFAULT_POINT_SIZE) if isinstance(sizes, dict) else (sizes or 10),
                                          6, 20)),
                                      marker=markers.get(v, 'o') if isinstance(markers, dict)
                                      else ('o' if markers is None else markers))
                               for v, c in item['categories'].items()]
                else:
                    handles = [Patch(facecolor=c, edgecolor='black', label=str(v))
                               for v, c in item['categories'].items()]
                if len(handles) > MANY_CATEGORIES:
                    ax.legend(handles=handles, title=title, ncol=math.ceil(len(handles) / 22), fontsize=7,
                              title_fontsize=9, frameon=False, **box_kwargs(many=True))
                else:
                    ax.legend(handles=handles, title=title, **box_kwargs())
                return
            if item.get('cmap') is not None:
                mappable = ScalarMappable(norm=item['norm'], cmap=item['cmap'])
                if cfg['xy'] is not None:      # a colour bar of our own, centred on xy
                    x, y = cfg['xy']
                    cax = ax.inset_axes([x - 0.015, y - 0.2, 0.03, 0.4], transform=ax.transAxes)
                    fig.colorbar(mappable, cax=cax, label=title or '')
                else:
                    fig.colorbar(mappable, ax=ax, shrink=0.7, label=title or '')
                return
        logger.warning("Legend requested but no layer is coloured by a column; pass labels= to describe it.")

    def _draw_grid_guide(self, ax, step: float) -> None:
        """A red ruler over the map frame, to read xy values from."""
        label_box = dict(facecolor='white', edgecolor='none', pad=1, alpha=0.8)
        n = int(round(1 / step))
        for i in range(n + 1):
            v = i / n
            labelled = i % 2 == 0
            line = dict(transform=ax.transAxes, color='crimson', lw=0.8 if labelled else 0.4,
                        alpha=0.9 if labelled else 0.5, zorder=20, clip_on=False)
            ax.plot([v, v], [0, 1], **line)
            ax.plot([0, 1], [v, v], **line)
            if labelled:   # labels sit just inside the frame, clear of the axis numbers
                text = dict(transform=ax.transAxes, color='crimson', fontsize=8, bbox=label_box, zorder=21)
                ax.text(v, 0.012, f"{v:.1f}", ha='center', va='bottom', **text)
                ax.text(0.012, v, f"{v:.1f}", ha='left', va='center', **text)

    # ------------------------------------------------------------ interactive
    def _render_interactive(self) -> folium.Map:
        basemap = self.basemap or self.PREDEFINED_BASEMAPS['OpenStreetMap']
        m = folium.Map(tiles=basemap['tiles'], attr=basemap['attr'], width=self.width, height=self.height,
                       control_scale=bool(self.components['scale_bar']))
        if self.components['scale_bar'] and self.components['scale_bar']['xy'] is not None:
            logger.warning("Interactive maps draw Leaflet's scale control in the bottom-left; "
                           "the scale bar's xy is ignored.")
        if self.components['grid_guide']:
            logger.warning("show_grid_guide only works on static maps; ignored.")

        if self.raster_path is not None:
            with rasterio.open(self.raster_path) as src:
                b = transform_bounds(src.crs, 'EPSG:4326', *src.bounds) if src.crs else tuple(src.bounds)
            bounds = [[b[1], b[0]], [b[3], b[2]]]
        else:
            minx, miny, maxx, maxy = self.data.to_crs('EPSG:4326').total_bounds
            bounds = [[miny, minx], [maxy, maxx]]
        m.fit_bounds(bounds)

        resolved = []
        for i, layer in enumerate(self.layers):
            group = folium.FeatureGroup(name=f"{layer['type']} {i + 1}")
            style = layer['style']
            if layer['type'] == 'raster':
                if self.crs != 'EPSG:4326':
                    logger.warning("Raster CRS is %s; it is placed using its lat/lon bounds, so it may look "
                                   "slightly distorted. Reproject it to EPSG:4326 for an exact overlay.", self.crs)
                img = self._read_raster(layer)
                folium.raster_layers.ImageOverlay(image=img['rgba'], bounds=img['bounds_4326'],
                                                  opacity=style['alpha']).add_to(group)
                resolved.append(img)
            else:
                data = self._layer_data(layer)
                if data.empty:
                    logger.warning("A %s layer has no features to draw.", layer['type'])
                    continue
                colors = self._resolve_colors(layer, data)
                resolved.append(colors)
                self._add_vector_to_folium(group, layer, data, colors)
            group.add_to(m)
        if len(self.layers) > 1:
            folium.LayerControl().add_to(m)

        if self.title:
            m.get_root().html.add_child(folium.Element(
                f'<h3 align="center" style="font-size:16px"><b>{html.escape(self.title)}</b></h3>'))
        if self.components['compass']:
            cfg = self.components['compass']
            position = cfg['position']
            if cfg['xy'] is not None:
                position = _nearest_spot(cfg['xy'])
                logger.warning("Interactive maps place the north arrow at one of six named spots; "
                               "using '%s' for xy=%s.", position, cfg['xy'])
            svg64 = b64encode(cfg['svg'].encode()).decode()
            m.get_root().html.add_child(folium.Element(
                f'<div style="position: absolute; z-index: 9999; {_CSS_POS[position]}">'
                f'<img src="data:image/svg+xml;base64,{svg64}" width="{cfg["size"]}" height="{cfg["size"]}"></div>'))
        if self.components['legend']:
            self._add_interactive_legend(m, resolved)
        return m

    @staticmethod
    def _popup_fields(layer: dict) -> list:
        """The columns a layer's popup shows: the colour column for popup=True, or the ones listed."""
        popup = layer['popup']
        if isinstance(popup, list):
            return popup
        return [layer['column']] if popup and layer['column'] else []

    def _add_vector_to_folium(self, group, layer: dict, data: gpd.GeoDataFrame, colors: dict) -> None:
        style, column = layer['style'], layer['column']
        alpha, weight = style['alpha'], style['line_width']
        gdf = data.to_crs('EPSG:4326')

        fields = self._popup_fields(layer)
        payload = {'_face': colors['face'], '_edge': colors['edge']}
        for name in fields:
            col = gdf[name]
            payload[name] = col.astype(str).to_numpy() if pd.api.types.is_datetime64_any_dtype(col) else col.to_numpy()
        out = gpd.GeoDataFrame(payload, geometry=gdf.geometry.to_numpy(), crs='EPSG:4326')

        def style_function(feature):
            p = feature['properties']
            return {'color': p['_edge'], 'weight': weight, 'opacity': alpha,
                    'fillColor': p['_face'], 'fillOpacity': alpha}

        popup = folium.GeoJsonPopup(fields=fields) if fields else None

        if layer['type'] == 'point':
            # Points sharing an icon, colour and size share one layer, so each icon is written into the
            # page once, not once per point (a map of thousands of towns stays small).
            sources, sizes = style['marker_svg'], self._row_sizes(layer, data)
            values = data[column].to_numpy() if column else None
            groups: dict = {}
            for pos in range(len(data)):
                svg = (sources.get(values[pos]) if isinstance(sources, dict) else sources) \
                    if sources is not None else None
                key = (None if svg is None else str(svg), colors['face'][pos], float(sizes[pos]))
                groups.setdefault(key, [svg, []])[1].append(pos)
            for (_, face, px), (svg, positions) in groups.items():
                if svg is None:
                    marker = folium.CircleMarker(location=[0, 0], radius=px / 2, fill=True)
                else:
                    uri = "data:image/svg+xml;base64," + b64encode(_coloured_svg(_read_svg(svg), face).encode()).decode()
                    marker = folium.Marker(location=[0, 0], icon=folium.features.CustomIcon(
                        icon_image=uri, icon_size=(px, px)))
                folium.GeoJson(out.iloc[positions], style_function=style_function, marker=marker,
                               **({'popup': popup} if popup else {})).add_to(group)
            return

        folium.GeoJson(out, style_function=style_function, **({'popup': popup} if popup else {})).add_to(group)

    def _add_interactive_legend(self, m, resolved: list) -> None:
        cfg = self.components['legend']
        column = next((l['column'] for l in self.layers if l['column']), None)
        title = cfg['title'] or column or ''
        position = cfg['position']
        if cfg['xy'] is not None:
            position = _nearest_spot(cfg['xy'], allow_center=False)
            logger.warning("Interactive maps place the legend in a corner; using '%s' for xy=%s.",
                           position, cfg['xy'])
        items = cfg['labels']
        if not items:
            for item in resolved:
                if item.get('categories'):
                    items = {str(v): c for v, c in item['categories'].items()}
                    break
                if item.get('cmap') is not None:
                    import branca.colormap as bcm
                    stops = [to_hex(item['cmap'](t)) for t in np.linspace(0, 1, 11)]
                    bcm.LinearColormap(stops, vmin=item['norm'].vmin, vmax=item['norm'].vmax,
                                       caption=title).add_to(m)
                    return
        if not items:
            logger.warning("Legend requested but no layer is coloured by a column; pass labels= to describe it.")
            return
        rows = ''.join(
            f'<div><span style="display:inline-block;width:12px;height:12px;background:{html.escape(str(c))};'
            f'border:1px solid #333;margin-right:6px"></span>{html.escape(str(label))}</div>'
            for label, c in items.items())
        m.get_root().html.add_child(folium.Element(
            f'<div style="position: absolute; z-index: 9999; {_CSS_POS[position]} background: white; '
            f'padding: 6px 10px; border: 1px solid #555; font-size: 12px;">'
            f'<b>{html.escape(title)}</b>{rows}</div>'))

    # ---------------------------------------------------------------- widgets
    # Experimental notebook controls; they need `pip install ipywidgets`.
    def add_compass_widgets(self) -> None:
        """Show widgets that control the north arrow (position, size, SVG, SVG URL)."""
        widgets, clear_output, display = _require_widgets()
        if self.raster_path is not None:
            raise ValueError("Widgets require a GeoDataFrame for rendering")

        position_widget = widgets.Dropdown(options=COMPASS_POSITIONS, value='top-right', description='Compass Position:')
        size_widget = widgets.IntSlider(value=50, min=20, max=100, step=5, description='Compass Size:')
        svg_widget = widgets.Textarea(value='', description='Custom SVG:', layout={'width': '400px', 'height': '100px'})
        url_widget = widgets.Text(value='', description='SVG URL:', layout={'width': '400px'})
        exact_widget = widgets.Checkbox(value=False, description='Use exact x / y')
        x_widget = widgets.FloatSlider(value=0.9, min=-0.2, max=1.2, step=0.01, description='x:')
        y_widget = widgets.FloatSlider(value=0.85, min=-0.2, max=1.2, step=0.01, description='y:')
        self.widgets['compass'] = {'position': position_widget, 'size': size_widget,
                                   'svg': svg_widget, 'url': url_widget,
                                   'exact': exact_widget, 'x': x_widget, 'y': y_widget}

        out = widgets.Output()

        def update_compass(position, size, custom_svg, svg_url, exact, x, y):
            with out:
                clear_output(wait=True)
                self.components['compass'] = None
                self.add_compass(position=position, size=size, custom_svg=custom_svg or None,
                                 svg_url=svg_url or None, xy=(x, y) if exact else None)
                self.plot()

        widgets.interactive_output(update_compass, {'position': position_widget, 'size': size_widget,
                                                    'custom_svg': svg_widget, 'svg_url': url_widget,
                                                    'exact': exact_widget, 'x': x_widget, 'y': y_widget})
        display(position_widget, exact_widget, x_widget, y_widget, size_widget, svg_widget, url_widget, out)

    def add_polygon_widgets(self) -> None:
        """Show widgets that control the polygon layer (column, colours, alpha, line width, popup)."""
        widgets, clear_output, display = _require_widgets()
        if self.raster_path is not None:
            raise ValueError("Widgets require a GeoDataFrame for rendering")

        column_widget = widgets.Dropdown(options=['None'] + [c for c in self.data.columns
                                                              if c != self.data.geometry.name],
                                         value='None', description='Column:')
        fill_color_widget = widgets.Text(value='blue', description='Fill Color:', layout={'width': '200px'})
        line_color_widget = widgets.Text(value='black', description='Line Color:', layout={'width': '200px'})
        alpha_widget = widgets.FloatSlider(value=0.7, min=0.0, max=1.0, step=0.1, description='Alpha:')
        line_width_widget = widgets.FloatSlider(value=1.0, min=0.5, max=5.0, step=0.5, description='Line Width:')
        popup_widget = widgets.Checkbox(value=False, description='Enable Popup')
        self.widgets['polygon'] = {'column': column_widget, 'fill_color': fill_color_widget,
                                   'line_color': line_color_widget, 'alpha': alpha_widget,
                                   'line_width': line_width_widget, 'popup': popup_widget}

        out = widgets.Output()

        def update_polygon(column, fill_color, line_color, alpha, line_width, popup):
            with out:
                clear_output(wait=True)
                self.layers = []
                try:
                    # a {value: colour} dict can be typed in; literal_eval never runs code
                    if fill_color.strip().startswith('{'):
                        fill_color = ast.literal_eval(fill_color)
                    if line_color.strip().startswith('{'):
                        line_color = ast.literal_eval(line_color)
                    self.add_polygons(column=None if column == 'None' else column, fill_color=fill_color,
                                      line_color=line_color, alpha=alpha, line_width=line_width, popup=popup)
                    self.plot()
                except Exception as e:
                    logger.error("Failed to update polygon: %s", e)
                    print(f"Error: {e}")

        widgets.interactive_output(update_polygon, {
            'column': column_widget, 'fill_color': fill_color_widget, 'line_color': line_color_widget,
            'alpha': alpha_widget, 'line_width': line_width_widget, 'popup': popup_widget})
        display(column_widget, fill_color_widget, line_color_widget, alpha_widget, line_width_widget,
                popup_widget, out)
