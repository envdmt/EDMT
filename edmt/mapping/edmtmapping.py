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
import os
import re
from base64 import b64encode
from pathlib import Path
from typing import Optional, Union
from xml.etree.ElementTree import fromstring

import contextily as ctx
import folium
import geopandas as gpd
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import pyproj
import rasterio
import requests
from matplotlib import colormaps
from matplotlib.cm import ScalarMappable
from matplotlib.colors import Normalize, is_color_like, to_hex
from matplotlib.patches import Patch
from matplotlib.path import Path as MplPath
from matplotlib_scalebar.scalebar import ScaleBar
from rasterio.enums import Resampling
from rasterio.warp import transform_bounds

# A library must not configure the user's logging; they decide what to see.
logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

RASTER_SUFFIXES = {".tif", ".tiff", ".vrt", ".img", ".jp2"}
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


def _as_hex_list(value, n: int) -> list:
    """One colour -> n copies; a list of colours -> hex list."""
    if isinstance(value, (list, tuple, np.ndarray, pd.Series)) and not is_color_like(value):
        return [to_hex(c) for c in value]
    return [to_hex(value)] * n


def _read_svg(svg: str) -> str:
    """SVG markup, or the path to an .svg file, -> markup."""
    if isinstance(svg, (str, Path)) and os.path.isfile(svg):
        return Path(svg).read_text(encoding="utf-8")
    return str(svg)


def _svg_marker(svg: str) -> MplPath:
    """Turn the <path> elements of an SVG into one matplotlib marker path."""
    from svgpath2mpl import parse_path

    root = fromstring(_read_svg(svg))
    ds = [el.attrib["d"] for el in root.iter() if el.tag.split("}")[-1] == "path" and "d" in el.attrib]
    if not ds:
        raise ValueError("SVG has no <path> elements to draw")
    path = MplPath.make_compound_path(*[parse_path(d) for d in ds])
    # SVG's y axis points down and its origin is the top-left corner: flip it
    # upright and centre it, so the marker sits on the point it marks.
    verts = path.vertices.copy()
    verts[:, 1] *= -1
    verts -= (verts.min(axis=0) + verts.max(axis=0)) / 2
    return MplPath(verts, path.codes)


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
    PREDEFINED_BASEMAPS = {
        'World_Imagery': {
            'tiles': 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
            'attr': 'Tiles &copy; Esri &mdash; Source: Esri, i-cubed, USDA, USGS, AEX, GeoEye, Getmapping, '
                    'Aerogrid, IGN, IGP, UPR-EGP, and the GIS User Community'
        },
        'OpenStreetMap': {
            'tiles': 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
            'attr': '&copy; OpenStreetMap contributors'
        },
        'CartoDB_Positron': {
            'tiles': 'https://basemaps.cartocdn.com/light_all/{z}/{x}/{y}.png',
            'attr': '&copy; <a href="https://carto.com/attributions">CartoDB</a>, &copy; OpenStreetMap contributors'
        },
        'OpenTopoMap': {
            'tiles': 'https://tile.opentopomap.org/{z}/{x}/{y}.png',
            'attr': 'Map data: &copy; OpenStreetMap contributors, SRTM | Style: &copy; OpenTopoMap (CC-BY-SA)'
        },
    }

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
        self.components = {'scale_bar': None, 'compass': None, 'legend': None}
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
        for key in ('fill_color', 'line_color'):
            if style.get(key) is not None:
                self._check_color(style[key], key, column, len(self.data))
        self.layers.append({'type': kind, 'column': column, 'geom_types': geom_types,
                            'style': {'alpha': alpha, **style}, 'popup': popup})
        return self

    def add_points(self, column: Optional[str] = None, color: Union[str, list, dict] = 'red',
                   alpha: float = 0.7, size: int = 10, marker_svg: Optional[str] = None,
                   popup: bool = False) -> 'Map':
        """Add point geometries.

        Args:
            column: Column to colour by (numeric -> colormap, otherwise categories).
            color: A colour, a colormap name (with ``column``), or a ``{value: colour}`` dict.
            alpha: Transparency, 0 to 1.
            size: Marker size in points.
            marker_svg: SVG markup or path to an .svg file used as the marker.
            popup: Show the ``column`` value in a popup (interactive mode).
        """
        return self._add_vector_layer('point', 'points', POINT_TYPES, column, popup, alpha,
                                      fill_color=color, line_color=color, size=size, marker_svg=marker_svg,
                                      line_width=1.0)

    def add_polylines(self, column: Optional[str] = None, color: Union[str, list, dict] = 'blue',
                      alpha: float = 0.7, linewidth: float = 2, popup: bool = False) -> 'Map':
        """Add line geometries. Arguments as in :meth:`add_points`, plus ``linewidth``."""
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
            popup: Show the ``column`` value in a popup (interactive mode).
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
        """Use a predefined basemap, or ``custom_tiles`` (a URL with {z}/{x}/{y})."""
        if custom_tiles:
            self.basemap = {'tiles': custom_tiles, 'attr': attr or "Custom"}
        elif basemap in self.PREDEFINED_BASEMAPS:
            self.basemap = self.PREDEFINED_BASEMAPS[basemap]
        else:
            raise ValueError(f"Basemap must be one of {list(self.PREDEFINED_BASEMAPS)} or give custom_tiles")
        return self

    def add_title(self, title: str) -> 'Map':
        self.title = title
        return self

    def add_scale_bar(self, position: str = 'bottom-left', units: str = 'km', scale: float = 1.0) -> 'Map':
        """Add a scale bar. ``units``: 'km', 'm' or 'mi'. Distances are measured on the ground
        (geodesic for lat/lon data). Static mode only; interactive maps get Leaflet's scale control."""
        if position not in _MPL_LOC:
            raise ValueError(f"position must be one of {list(_MPL_LOC)}")
        if units not in ('km', 'm', 'mi'):
            raise ValueError("units must be 'km', 'm' or 'mi'")
        self.components['scale_bar'] = {'position': position, 'units': units, 'scale': scale}
        return self

    def add_compass(self, position: str = 'top-right', size: int = 50,
                    custom_svg: Optional[str] = None, svg_url: Optional[str] = None) -> 'Map':
        """Add a north arrow.

        Args:
            position: One of 'top-right', 'top-left', 'bottom-right', 'bottom-left',
                'top-center', 'bottom-center'.
            size: Approximate size.
            custom_svg: SVG markup or path to an .svg file (its <path> elements are drawn).
            svg_url: URL of an SVG.
        """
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

        self.components['compass'] = {'position': position, 'size': size,
                                      'svg': svg or self.FALLBACK_COMPASS_SVG, 'custom': custom}
        return self

    def add_legend(self, title: Optional[str] = None, position: str = 'bottom-right',
                   labels: Optional[dict] = None) -> 'Map':
        """Add a legend: categories or a colour bar are built from the data;
        ``labels`` ({label: colour}) overrides that."""
        if position not in LEGEND_POSITIONS:
            logger.warning("Invalid legend position '%s'. Using 'bottom-right'.", position)
            position = 'bottom-right'
        self.components['legend'] = {'title': title, 'position': position, 'labels': labels or {}}
        return self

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
            resolved.append(colors)

            if layer['type'] == 'point':
                marker = None
                if style['marker_svg']:
                    try:
                        marker = _svg_marker(style['marker_svg'])
                    except Exception as e:
                        logger.error("Could not use marker_svg (%s); drawing circles.", e)
                if marker is not None:
                    ax.scatter(data.geometry.x, data.geometry.y, marker=marker, s=style['size'] ** 2,
                               c=colors['face'], alpha=style['alpha'], linewidths=0)
                else:
                    data.plot(ax=ax, color=colors['face'], alpha=style['alpha'], markersize=style['size'] ** 2)
            elif layer['type'] == 'line':
                data.plot(ax=ax, color=colors['face'], alpha=style['alpha'], linewidth=style['line_width'])
            else:
                data.plot(ax=ax, facecolor=colors['face'], edgecolor=colors['edge'],
                          alpha=style['alpha'], linewidth=style['line_width'])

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
        return fig, ax

    def _add_static_basemap(self, ax) -> None:
        try:
            ctx.add_basemap(ax, source=self.basemap['tiles'], crs=self.crs,
                            attribution=_plain_text(self.basemap['attr']))
        except Exception as e:  # offline, blocked tile server, ...: still give the user a map
            logger.error("Could not add basemap (%s). Drawing the map without it.", e)

    def _add_static_scale_bar(self, ax) -> None:
        cfg = self.components['scale_bar']
        metres = self._metres_per_unit(ax.get_xlim(), ax.get_ylim()) * cfg['scale']
        # 'horizontal-only': the bar measures along x, which is correct even where the
        # axes aspect is not 1 (lat/lon maps are drawn at 1/cos(latitude)).
        common = dict(location=_MPL_LOC[cfg['position']], rotation='horizontal-only')
        if cfg['units'] == 'km':
            bar = ScaleBar(metres / 1000.0, units='km', **common)
        elif cfg['units'] == 'mi':
            bar = ScaleBar(metres / 1609.344, units='mi', dimension='imperial-length', **common)
        else:
            bar = ScaleBar(metres, units='m', **common)
        ax.add_artist(bar)

    def _add_static_compass(self, ax) -> None:
        cfg = self.components['compass']
        x, y = _AXES_XY[cfg['position']]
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
        loc = _MPL_LOC[cfg['position']]
        if cfg['labels']:
            handles = [Patch(facecolor=c, edgecolor='black', label=l) for l, c in cfg['labels'].items()]
            ax.legend(handles=handles, title=cfg['title'], loc=loc)
            return
        for item in resolved:
            if item.get('categories'):
                handles = [Patch(facecolor=c, edgecolor='black', label=str(v)) for v, c in item['categories'].items()]
                column = next((l['column'] for l in self.layers if l['column']), None)
                title = cfg['title'] or column
                if len(handles) > MANY_CATEGORIES:
                    # a long legend would cover the map: put it beside the map, in columns
                    ax.legend(handles=handles, title=title, loc='center left', bbox_to_anchor=(1.02, 0.5),
                              ncol=math.ceil(len(handles) / 22), fontsize=7, title_fontsize=9, frameon=False)
                else:
                    ax.legend(handles=handles, title=title, loc=loc)
                return
            if item.get('cmap') is not None:
                column = next((l['column'] for l in self.layers if l['column']), None)
                fig.colorbar(ScalarMappable(norm=item['norm'], cmap=item['cmap']), ax=ax, shrink=0.7,
                             label=cfg['title'] or column or '')
                return
        logger.warning("Legend requested but no layer is coloured by a column; pass labels= to describe it.")

    # ------------------------------------------------------------ interactive
    def _render_interactive(self) -> folium.Map:
        basemap = self.basemap or self.PREDEFINED_BASEMAPS['OpenStreetMap']
        m = folium.Map(tiles=basemap['tiles'], attr=basemap['attr'], width=self.width, height=self.height,
                       control_scale=bool(self.components['scale_bar']))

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
            svg64 = b64encode(cfg['svg'].encode()).decode()
            m.get_root().html.add_child(folium.Element(
                f'<div style="position: absolute; z-index: 9999; {_CSS_POS[cfg["position"]]}">'
                f'<img src="data:image/svg+xml;base64,{svg64}" width="{cfg["size"]}" height="{cfg["size"]}"></div>'))
        if self.components['legend']:
            self._add_interactive_legend(m, resolved)
        return m

    def _add_vector_to_folium(self, group, layer: dict, data: gpd.GeoDataFrame, colors: dict) -> None:
        style, column = layer['style'], layer['column']
        alpha, weight = style['alpha'], style['line_width']
        gdf = data.to_crs('EPSG:4326')

        if layer['type'] == 'point' and style['marker_svg']:
            svg64 = b64encode(_read_svg(style['marker_svg']).encode()).decode()
            for (_, row) in gdf.iterrows():
                icon = folium.features.CustomIcon(icon_image=f"data:image/svg+xml;base64,{svg64}",
                                                  icon_size=(style['size'], style['size']))
                text = str(row[column]) if column and layer['popup'] else None
                folium.Marker(location=[row.geometry.y, row.geometry.x], icon=icon,
                              popup=folium.Popup(text) if text else None).add_to(group)
            return

        payload = {'_face': colors['face'], '_edge': colors['edge']}
        if column:
            payload[column] = gdf[column].to_numpy()
        out = gpd.GeoDataFrame(payload, geometry=gdf.geometry.to_numpy(), crs='EPSG:4326')

        def style_function(feature):
            p = feature['properties']
            return {'color': p['_edge'], 'weight': weight, 'opacity': alpha,
                    'fillColor': p['_face'], 'fillOpacity': alpha}

        kwargs = {}
        if layer['type'] == 'point':
            kwargs['marker'] = folium.CircleMarker(radius=style['size'] / 2, fill=True)
        if column and layer['popup']:
            kwargs['popup'] = folium.GeoJsonPopup(fields=[column])
        folium.GeoJson(out, style_function=style_function, **kwargs).add_to(group)

    def _add_interactive_legend(self, m, resolved: list) -> None:
        cfg = self.components['legend']
        column = next((l['column'] for l in self.layers if l['column']), None)
        title = cfg['title'] or column or ''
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
            f'<div style="position: absolute; z-index: 9999; {_CSS_POS[cfg["position"]]} background: white; '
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
        self.widgets['compass'] = {'position': position_widget, 'size': size_widget,
                                   'svg': svg_widget, 'url': url_widget}

        out = widgets.Output()

        def update_compass(position, size, custom_svg, svg_url):
            with out:
                clear_output(wait=True)
                self.components['compass'] = None
                self.add_compass(position=position, size=size, custom_svg=custom_svg or None,
                                 svg_url=svg_url or None)
                self.plot()

        widgets.interactive_output(update_compass, {'position': position_widget, 'size': size_widget,
                                                    'custom_svg': svg_widget, 'svg_url': url_widget})
        display(position_widget, size_widget, svg_widget, url_widget, out)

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
