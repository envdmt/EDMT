import matplotlib

matplotlib.use("Agg")

import geopandas as gpd
import matplotlib.image as mpimg
import matplotlib.pyplot as plt
import numpy as np
import pytest
import rasterio
from affine import Affine
from shapely.geometry import LineString, Point, Polygon, box

import edmt.mapping.edmtmapping as em
from edmt.mapping import Map


REAL_PLACEHOLDER_CHECK = em._returns_placeholder_tiles


@pytest.fixture(autouse=True)
def close_figures():
    yield
    plt.close("all")


@pytest.fixture(autouse=True)
def shown(monkeypatch):
    """plt.show() must not depend on the machine: on a desktop with a display, Agg warns that it cannot show
    figures (and pytest.ini turns warnings into errors). Count the calls instead."""
    calls = []
    monkeypatch.setattr(plt, "show", lambda *a, **k: calls.append(1))
    return calls


@pytest.fixture(autouse=True)
def no_network_for_basemaps(monkeypatch):
    """Tests must not call tile servers: pretend no basemap returns placeholder tiles."""
    monkeypatch.setattr(em, "_returns_placeholder_tiles", lambda template: False)


@pytest.fixture
def polygons():
    return gpd.GeoDataFrame(
        {
            "name": ["a", "b", "c", "d"],
            "pop": np.array([10, 20, 30, 40], dtype="int32"),  # int32 on purpose
            "kind": ["x", "y", "x", "y"],
        },
        geometry=[box(35, 0, 36, 1), box(36, 0, 37, 1), box(35, 1, 36, 2), box(36, 1, 37, 2)],
        crs="EPSG:4326",
    )


@pytest.fixture
def points():
    return gpd.GeoDataFrame(
        {"n": [1.0, 2.0, 3.0], "species": ["e", "l", "e"]},
        geometry=[Point(35.5, 0.5), Point(36.5, 1.5), Point(36.2, 0.4)],
        crs="EPSG:4326",
    )


@pytest.fixture
def lines():
    return gpd.GeoDataFrame(
        {"id": [1, 2]},
        geometry=[LineString([(35, 0), (37, 2)]), LineString([(35, 2), (37, 0)])],
        crs="EPSG:4326",
    )


@pytest.fixture
def raster(tmp_path):
    path = tmp_path / "r.tif"
    arr = np.arange(100, dtype="float32").reshape(10, 10)
    with rasterio.open(
        path, "w", driver="GTiff", height=10, width=10, count=1, dtype="float32",
        crs="EPSG:4326", transform=Affine(0.2, 0, 35, 0, -0.2, 2), nodata=-1,
    ) as dst:
        dst.write(arr, 1)
    return str(path)


def test_default_polygons_render(polygons):
    # used to fail: the default fill_color 'blue' was passed to get_cmap
    fig, ax = Map(polygons).add_polygons().render()
    assert len(ax.collections) == 1


def test_numeric_column_int32_with_colorbar(polygons):
    fig, ax = Map(polygons).add_polygons(column="pop", fill_color="YlGn").add_legend(title="People").render()
    assert len(fig.axes) == 2  # map + colorbar


def test_categorical_column_dict_and_legend(polygons):
    m = Map(polygons).add_polygons(column="kind", fill_color={"x": "red", "y": "green"}).add_legend()
    fig, ax = m.render()
    assert [t.get_text() for t in ax.get_legend().get_texts()] == ["x", "y"]


def test_points_numeric_and_categorical(points):
    # used to fail: color_map was undefined for numeric columns
    Map(points).add_points(column="n", color="viridis").render()
    Map(points).add_points(column="species").add_legend().render()


def test_lines(lines):
    fig, ax = Map(lines).add_polylines(column="id", color="plasma").render()
    assert len(ax.collections) == 1


def test_mixed_geometries_are_filtered_per_layer(polygons, points):
    both = gpd.GeoDataFrame(
        __import__("pandas").concat([polygons, points], ignore_index=True), crs="EPSG:4326")
    Map(both).add_polygons().add_points().render()


def test_invalid_geometry_is_repaired_not_rejected():
    bowtie = Polygon([(0, 0), (1, 1), (1, 0), (0, 1), (0, 0)])
    gdf = gpd.GeoDataFrame({"a": [1]}, geometry=[bowtie], crs="EPSG:4326")
    m = Map(gdf).add_polygons()
    assert m.data.geometry.is_valid.all()
    m.render()


@pytest.mark.parametrize("kwargs", [{"fill_color": "notacolor"}, {"column": "missing"}, {"alpha": 2}])
def test_bad_arguments_raise(polygons, kwargs):
    with pytest.raises(ValueError):
        Map(polygons).add_polygons(**kwargs)


def test_colormap_without_column_raises(polygons):
    with pytest.raises(ValueError):
        Map(polygons).add_polygons(fill_color="viridis")


def test_wrong_geometry_type_raises(polygons):
    with pytest.raises(ValueError):
        Map(polygons).add_points()


def test_save_png_is_not_blank(polygons, tmp_path):
    out = tmp_path / "m.png"
    (Map(polygons).add_polygons(column="pop", fill_color="YlGn").add_title("T")
        .add_scale_bar().add_compass().add_legend().save(str(out)))
    img = mpimg.imread(out)
    assert img.shape[0] > 100
    assert len(np.unique(img.reshape(-1, img.shape[-1]), axis=0)) > 10


def test_scale_bar_is_geodesic_for_lat_lon(polygons):
    m = Map(polygons)
    assert m._metres_per_unit((35, 37), (-0.1, 0.1)) == pytest.approx(111_320, rel=0.01)
    # 60 degrees north a degree of longitude is about half as long
    assert m._metres_per_unit((35, 37), (59.9, 60.1)) == pytest.approx(55_800, rel=0.02)


def test_scale_bar_projected_uses_metres(polygons):
    m = Map(polygons).set_projection("EPSG:32636")
    assert m._metres_per_unit((0, 1), (0, 1)) == pytest.approx(1.0)


def test_custom_svg_compass(polygons):
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><path d="M5 0 L10 10 L0 10 Z"/></svg>'
    Map(polygons).add_polygons().add_compass(custom_svg=svg).render()


def test_invalid_svg_falls_back(polygons):
    m = Map(polygons).add_compass(custom_svg="<svg><oops")
    assert m.components["compass"]["custom"] is False


def test_basemap_urls_work_with_contextily_and_leaflet():
    for spec in Map.PREDEFINED_BASEMAPS.values():
        assert "{s}" not in spec["tiles"] and "{r}" not in spec["tiles"]


def test_basemap_receives_map_crs(polygons, monkeypatch):
    calls = {}
    monkeypatch.setattr(em.ctx, "add_basemap", lambda ax, **kw: calls.update(kw))
    Map(polygons).add_polygons().add_basemap("Esri_LightGray").render()
    assert calls["crs"] == "EPSG:4326" and "{z}" in calls["source"]["url"]


def test_basemap_failure_still_draws_map(polygons, monkeypatch):
    def boom(*a, **k):
        raise OSError("offline")
    monkeypatch.setattr(em.ctx, "add_basemap", boom)
    fig, ax = Map(polygons).add_polygons().add_basemap().render()
    assert len(ax.collections) == 1


def test_raster_static_and_interactive(raster, tmp_path):
    fig, ax = Map(raster).add_raster(cmap="terrain").add_legend().render()
    assert len(ax.images) == 1 and len(fig.axes) == 2
    out = tmp_path / "r.html"
    Map(raster, mode="interactive").add_raster().save(str(out))
    assert "L.imageOverlay" in out.read_text() or "imageOverlay" in out.read_text()


def test_vector_layer_on_raster_map_raises(raster):
    with pytest.raises(ValueError):
        Map(raster).add_polygons()


def test_interactive_html_has_colours_legend_and_popup(polygons, tmp_path):
    out = tmp_path / "m.html"
    (Map(polygons, mode="interactive")
        .add_polygons(column="kind", fill_color={"x": "#ff0000", "y": "#00ff00"}, popup=True)
        .add_title("Hello <b>").add_compass().add_scale_bar().add_legend(title="Kinds").save(str(out)))
    text = out.read_text()
    assert "#ff0000" in text and "#00ff00" in text
    assert "Hello &lt;b&gt;" in text  # title is escaped
    assert "Kinds" in text


def test_interactive_numeric_colorbar_points_and_lines(points, lines, tmp_path):
    Map(points, mode="interactive").add_points(column="n", color="viridis", popup=True).add_legend().save(
        str(tmp_path / "p.html"))
    Map(lines, mode="interactive").add_polylines(column="id", color="plasma").save(str(tmp_path / "l.html"))


def test_two_layers_get_layer_control(polygons, tmp_path):
    out = tmp_path / "m.html"
    Map(polygons, mode="interactive").add_polygons().add_polygons(column="pop", fill_color="Blues").save(str(out))
    assert "layer_control" in out.read_text().lower()


def test_importing_edmt_does_not_configure_logging():
    import logging
    assert logging.getLogger().level != logging.DEBUG


def test_svg_marker_is_upright_and_centred():
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><path d="M5 0 L10 10 L0 10 Z"/></svg>'
    v = em._svg_marker(svg).vertices
    tip = v[np.argmax(v[:, 1])]            # the apex of the triangle must point up
    assert tip[0] == pytest.approx(0)
    assert v.min(axis=0) + v.max(axis=0) == pytest.approx([0, 0])


@pytest.fixture
def many_counties():
    return gpd.GeoDataFrame(
        {"name": [f"County {i}" for i in range(47)]},
        geometry=[box(i % 7, i // 7, i % 7 + 1, i // 7 + 1) for i in range(47)],
        crs="EPSG:4326",
    )


def test_many_categories_all_get_different_colours(many_counties, caplog):
    m = Map(many_counties).add_polygons(column="name", fill_color="tab20")
    layer = m.layers[0]
    colors = m._resolve_colors(layer, m._layer_data(layer))
    assert len(set(colors["categories"].values())) == 47
    assert "47 categories" in caplog.text


def test_enough_palette_colours_do_not_warn(polygons, caplog):
    m = Map(polygons).add_polygons(column="kind", fill_color="tab20")
    layer = m.layers[0]
    m._resolve_colors(layer, m._layer_data(layer))
    assert "palette has only" not in caplog.text


def test_long_legend_sits_outside_the_map(many_counties):
    fig, ax = Map(many_counties).add_polygons(column="name", line_color="white").add_legend().render()
    legend = ax.get_legend()
    assert len(legend.get_texts()) == 47
    assert legend.get_bbox_to_anchor().x0 > ax.get_position().x1 * fig.bbox.width * 0.9  # right of the axes


def test_short_legend_stays_inside(polygons):
    fig, ax = Map(polygons).add_polygons(column="kind", fill_color={"x": "red", "y": "green"}).add_legend().render()
    assert ax.get_legend().get_bbox_to_anchor().width <= fig.bbox.width  # default anchoring inside the axes


def _north_label(ax):
    return next(t for t in ax.texts if t.get_text() == "N")


def test_compass_xy_places_arrow_exactly(polygons):
    fig, ax = Map(polygons).add_polygons().add_compass(xy=(0.25, 0.4)).render()
    assert _north_label(ax).xy == pytest.approx((0.25, 0.4))
    # both halves of the arrow sit at the same spot
    assert ax.collections[-1].get_offsets()[0].tolist() == pytest.approx([0.25, 0.4])


def test_compass_xy_beats_named_position(polygons):
    m = Map(polygons).add_compass(position="bottom-left", xy=(0.5, 0.5))
    assert m.components["compass"]["xy"] == (0.5, 0.5)


def test_compass_xy_can_sit_outside_the_map(polygons, tmp_path):
    plain, outside = tmp_path / "a.png", tmp_path / "b.png"
    Map(polygons).add_polygons().save(str(plain))
    Map(polygons).add_polygons().add_compass(xy=(1.15, 0.9)).save(str(outside))
    # saved with bbox_inches='tight', so the image grows to include the arrow
    assert mpimg.imread(outside).shape[1] > mpimg.imread(plain).shape[1]


def test_compass_xy_with_custom_svg(polygons):
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><path d="M5 0 L10 10 L0 10 Z"/></svg>'
    fig, ax = Map(polygons).add_polygons().add_compass(custom_svg=svg, xy=(0.1, 0.9)).render()
    assert ax.collections[-1].get_offsets()[0].tolist() == pytest.approx([0.1, 0.9])


@pytest.mark.parametrize("bad", ["a", (1,), (1, 2, 3), ("a", 1), (True, 1), 5])
def test_compass_xy_rejects_bad_values(polygons, bad):
    with pytest.raises(ValueError):
        Map(polygons).add_compass(xy=bad)


def test_compass_xy_interactive_uses_nearest_spot(polygons, tmp_path, caplog):
    out = tmp_path / "m.html"
    Map(polygons, mode="interactive").add_polygons().add_compass(xy=(0.05, 0.1)).save(str(out))
    assert "bottom: 10px; left: 10px;" in out.read_text()
    assert "named spots" in caplog.text


# ---------------------------------------------------------------- grid guide / xy placement
def _centre_in_axes(ax, artist):
    """Centre of an artist, as fractions of the map frame."""
    ax.figure.canvas.draw()
    box = artist.get_window_extent(ax.figure.canvas.get_renderer())
    return ax.transAxes.inverted().transform(box.get_points().mean(axis=0))


def test_grid_guide_draws_a_labelled_ruler(polygons):
    fig, ax = Map(polygons).add_polygons().show_grid_guide(step=0.1).render()
    assert {t.get_text() for t in ax.texts} >= {"0.0", "0.2", "0.4", "0.6", "0.8", "1.0"}
    assert len(ax.lines) == 2 * 11   # 11 vertical + 11 horizontal


def test_grid_guide_can_be_switched_off(polygons):
    m = Map(polygons).add_polygons().show_grid_guide().show_grid_guide(show=False)
    fig, ax = m.render()
    assert len(ax.lines) == 0


@pytest.mark.parametrize("bad", [0, -0.1, 0.9, "x", True])
def test_grid_guide_rejects_bad_step(polygons, bad):
    with pytest.raises(ValueError):
        Map(polygons).show_grid_guide(step=bad)


def test_scale_bar_xy(polygons):
    # ScaleBar cannot report its own extent, so find it by differencing two renders of the same map
    plain_fig, _ = Map(polygons).add_polygons().render()
    fig, ax = Map(polygons).add_polygons().add_scale_bar(xy=(0.5, 0.08)).render()
    plain_fig.canvas.draw()
    fig.canvas.draw()
    a = np.asarray(plain_fig.canvas.buffer_rgba()).astype(int)
    b = np.asarray(fig.canvas.buffer_rgba()).astype(int)
    rows, cols = np.nonzero(np.abs(a - b).sum(axis=2) > 0)
    assert len(cols) > 0
    centre = ax.transAxes.inverted().transform((cols.mean(), fig.bbox.height - rows.mean()))
    assert centre == pytest.approx([0.5, 0.08], abs=0.08)


def test_legend_xy_categories(polygons):
    fig, ax = (Map(polygons).add_polygons(column="kind", fill_color={"x": "red", "y": "green"})
               .add_legend(xy=(0.3, 0.6)).render())
    assert _centre_in_axes(ax, ax.get_legend()) == pytest.approx([0.3, 0.6], abs=0.08)


def test_legend_xy_colour_bar(polygons):
    fig, ax = (Map(polygons).add_polygons(column="pop", fill_color="YlGn")
               .add_legend(title="People", xy=(1.1, 0.5)).render())
    cbar_ax = ax.child_axes[-1]      # the colour bar is an inset axes of the map
    assert _centre_in_axes(ax, cbar_ax) == pytest.approx([1.1, 0.5], abs=0.03)


def test_legend_xy_labels(polygons):
    fig, ax = Map(polygons).add_polygons().add_legend(labels={"Blocks": "blue"}, xy=(0.2, 0.2)).render()
    assert _centre_in_axes(ax, ax.get_legend()) == pytest.approx([0.2, 0.2], abs=0.08)


@pytest.mark.parametrize("method", ["add_scale_bar", "add_legend"])
@pytest.mark.parametrize("bad", ["a", (1,), (1, 2, 3), (True, 1)])
def test_xy_rejected_on_scale_bar_and_legend(polygons, method, bad):
    with pytest.raises(ValueError):
        getattr(Map(polygons), method)(xy=bad)


def test_legend_xy_interactive_uses_nearest_corner(polygons, tmp_path, caplog):
    out = tmp_path / "m.html"
    (Map(polygons, mode="interactive").add_polygons(column="kind", fill_color={"x": "red", "y": "green"})
        .add_legend(xy=(0.1, 0.9)).add_scale_bar(xy=(0.5, 0.5)).show_grid_guide().save(str(out)))
    assert "top: 10px; left: 10px;" in out.read_text()
    assert "scale control" in caplog.text and "show_grid_guide only works" in caplog.text


def test_lonlat_to_xy_centre_and_roundtrip(polygons):
    m = Map(polygons).add_polygons()
    # polygons span lon 35-37, lat 0-2, so the middle of the data is the middle of the frame
    assert m.lonlat_to_xy(36, 1) == pytest.approx((0.5, 0.5), abs=0.02)
    x, y = m.lonlat_to_xy(35.5, 0.5)
    assert 0 < x < 0.5 and 0 < y < 0.5
    # a point outside the data lands outside the frame
    assert m.lonlat_to_xy(38, 1)[0] > 1


def test_lonlat_to_xy_with_projected_map(polygons):
    m = Map(polygons).add_polygons().set_projection("EPSG:32636")
    assert m.lonlat_to_xy(36, 1) == pytest.approx((0.5, 0.5), abs=0.02)


def test_lonlat_to_xy_leaves_the_map_unchanged(polygons):
    m = Map(polygons).add_polygons().add_basemap("Esri_LightGray")
    m.lonlat_to_xy(36, 1)
    assert m.basemap is Map.PREDEFINED_BASEMAPS["Esri_LightGray"]   # basemap restored, no network used
    assert plt.get_fignums() == []                                     # measuring figure closed


def test_lonlat_to_xy_feeds_add_compass(polygons):
    m = Map(polygons).add_polygons()
    xy = m.lonlat_to_xy(36.5, 1.5)
    fig, ax = m.add_compass(xy=xy).render()
    assert _north_label(ax).xy == pytest.approx(xy)


# ---------------------------------------------------------------- basemap safety
class FakeReply:
    def __init__(self, content=b"tile", status=200, kind="image/png"):
        self.content, self.status_code, self.headers = content, status, {"content-type": kind}


def fake_get(replies):
    """A requests.get that returns the given replies in turn."""
    it = iter(replies)
    return lambda *a, **k: next(it)


def test_every_predefined_basemap_is_well_formed():
    for name, spec in Map.PREDEFINED_BASEMAPS.items():
        assert spec["tiles"].startswith("https://"), name
        assert all(part in spec["tiles"] for part in ("{z}", "{x}", "{y}")), name
        assert 1 <= spec["max_zoom"] <= 22, name


def test_user_agent_identifies_edmt_not_contextily():
    assert em.USER_AGENT.startswith("EDMT/") and "github.com/envdmt/EDMT" in em.USER_AGENT


def test_basemap_gets_edmt_user_agent_and_max_zoom(polygons, monkeypatch):
    calls = {}
    monkeypatch.setattr(em.ctx, "add_basemap", lambda ax, **kw: calls.update(kw))
    Map(polygons).add_polygons().add_basemap("OpenTopoMap").render()
    assert calls["headers"] == {"User-Agent": em.USER_AGENT}
    assert calls["source"]["max_zoom"] == 17     # OpenTopoMap has no tiles beyond zoom 17


def test_status_ok_for_different_real_tiles(monkeypatch):
    monkeypatch.setattr(em.requests, "get", fake_get([FakeReply(b"kenya"), FakeReply(b"paris")]))
    assert em._basemap_status("https://x/{z}/{x}/{y}.png") == "ok"


def test_status_detects_placeholder_tiles(monkeypatch):
    # OpenStreetMap's "Access blocked" and CARTO's "API key required" are HTTP 200 pictures, the same everywhere
    monkeypatch.setattr(em.requests, "get", fake_get([FakeReply(b"BLOCKED"), FakeReply(b"BLOCKED")]))
    assert em._basemap_status("https://x/{z}/{x}/{y}.png").startswith("placeholder tiles")


def test_status_reports_http_errors_and_non_images(monkeypatch):
    monkeypatch.setattr(em.requests, "get", fake_get([FakeReply(status=403)] * 2))
    assert em._basemap_status("https://x/{z}/{x}/{y}.png") == "HTTP 403"
    monkeypatch.setattr(em.requests, "get", fake_get([FakeReply(kind="text/html")] * 2))
    assert em._basemap_status("https://x/{z}/{x}/{y}.png").startswith("not an image")


def test_status_reports_unreachable_server(monkeypatch):
    def boom(*a, **k):
        raise em.requests.ConnectionError("offline")
    monkeypatch.setattr(em.requests, "get", boom)
    assert em._basemap_status("https://x/{z}/{x}/{y}.png") == "unreachable (ConnectionError)"


def test_placeholder_check_is_cached_and_ignores_unreachable(monkeypatch):
    monkeypatch.setattr(em, "_returns_placeholder_tiles", REAL_PLACEHOLDER_CHECK)
    em._PLACEHOLDER_CACHE.clear()
    calls = []
    monkeypatch.setattr(em, "_basemap_status", lambda template, timeout=15: calls.append(template) or "placeholder tiles (x)")
    assert em._returns_placeholder_tiles("https://a/{z}/{x}/{y}") is True
    assert em._returns_placeholder_tiles("https://a/{z}/{x}/{y}") is True
    assert len(calls) == 1                                  # asked the server once
    monkeypatch.setattr(em, "_basemap_status", lambda template, timeout=15: "unreachable (Timeout)")
    assert em._returns_placeholder_tiles("https://b/{z}/{x}/{y}") is False   # cannot tell: let contextily try
    em._PLACEHOLDER_CACHE.clear()


def test_placeholder_basemap_is_left_out_with_a_clear_message(polygons, monkeypatch, caplog):
    monkeypatch.setattr(em, "_returns_placeholder_tiles", lambda template: True)
    called = []
    monkeypatch.setattr(em.ctx, "add_basemap", lambda ax, **kw: called.append(kw))
    fig, ax = Map(polygons).add_polygons().add_basemap("OpenStreetMap").render()
    assert called == []                                     # no "Access blocked" picture painted on the map
    assert len(ax.collections) == 1                          # the data is still drawn
    assert "placeholder tiles" in caplog.text and "check_basemaps" in caplog.text


@pytest.mark.parametrize("retired", ["CartoDB_Positron", "Stamen_Terrain"])
def test_retired_basemaps_explain_what_to_use(polygons, retired):
    with pytest.raises(ValueError, match="no longer available"):
        Map(polygons).add_basemap(retired)


def test_unknown_basemap_still_raises(polygons):
    with pytest.raises(ValueError):
        Map(polygons).add_basemap("Nope")


def test_check_basemaps_prints_and_returns_results(monkeypatch, capsys):
    monkeypatch.setattr(em, "_basemap_status",
                        lambda template, timeout=15: "placeholder tiles (x)" if "openstreetmap" in template else "ok")
    results = Map.check_basemaps()
    assert set(results) == set(Map.PREDEFINED_BASEMAPS)
    assert results["OpenStreetMap"].startswith("placeholder") and results["Esri_LightGray"] == "ok"
    out = capsys.readouterr().out
    assert "FAIL" in out and "OpenStreetMap" in out and "ok" in out


# ---------------------------------------------------------------- SVG markers
import base64
import re as _re

from matplotlib.path import Path as MplPath


def svg(body, view="0 0 10 10"):
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{view}">{body}</svg>'


def extent(markup):
    box = em._svg_marker(markup).get_extents()
    return box.width, box.height


def test_svg_basic_shapes():
    assert extent(svg('<circle cx="5" cy="5" r="4"/>')) == pytest.approx((8, 8), abs=0.05)
    assert extent(svg('<ellipse cx="5" cy="5" rx="4" ry="2"/>')) == pytest.approx((8, 4), abs=0.05)
    assert extent(svg('<rect x="1" y="2" width="6" height="3"/>')) == pytest.approx((6, 3))
    assert extent(svg('<polygon points="0,0 8,0 4,6"/>')) == pytest.approx((8, 6))
    assert extent(svg('<polyline points="0,0 8,0 4,6"/>')) == pytest.approx((8, 6))   # filled polylines close
    assert extent(svg('<rect x="0" y="0" width="10" height="6" rx="2"/>')) == pytest.approx((10, 6), abs=0.05)
    assert extent(svg('<path d="M0 0 h4 v4 h-4 z"/>')) == pytest.approx((4, 4))


def test_svg_house_keeps_every_corner():
    # rect (4 corners) + roof (3 corners): both must stay closed shapes with all their corners
    house = em._svg_marker(svg('<rect x="2" y="5" width="6" height="5"/><polygon points="1,5 5,1 9,5"/>'))
    assert extent(svg('<rect x="2" y="5" width="6" height="5"/><polygon points="1,5 5,1 9,5"/>')) == pytest.approx((8, 9))
    assert int((house.codes == MplPath.CLOSEPOLY).sum()) == 2


def test_svg_transform_order_matches_svg():
    # translate(10 0) scale(2): scale first, then translate -> the box spans x = 10..14; the plain box 0..2
    markup = svg('<rect width="2" height="2"/><g transform="translate(10 0) scale(2)"><rect width="2" height="2"/></g>')
    assert extent(markup)[0] == pytest.approx(14)


def test_svg_nested_group_transforms_multiply():
    markup = svg('<rect width="2" height="2"/>'
                 '<g transform="translate(5 0)"><g transform="translate(5 0)"><rect width="2" height="2"/></g></g>')
    assert extent(markup)[0] == pytest.approx(12)


def test_svg_rotate_and_matrix():
    tall = '<path d="M-1 -4 L1 -4 L1 4 L-1 4 Z"/>'
    assert extent(svg(tall)) == pytest.approx((2, 8))
    assert extent(svg(f'<g transform="rotate(90)">{tall}</g>')) == pytest.approx((8, 2))
    assert extent(svg(f'<g transform="matrix(0 1 -1 0 0 0)">{tall}</g>')) == pytest.approx((8, 2))
    em._svg_marker(svg(f'<g transform="skewX(20) translate(1,2)">{tall}</g>'))      # parses without error


def test_svg_hidden_and_unfilled_parts_are_skipped():
    base = '<rect width="2" height="2"/>'
    assert extent(svg(base + '<rect x="20" width="5" height="5" fill="none"/>'))[0] == pytest.approx(2)
    assert extent(svg(base + '<rect x="20" width="5" height="5" style="fill:none"/>'))[0] == pytest.approx(2)
    assert extent(svg(base + '<rect x="20" width="5" height="5" display="none"/>'))[0] == pytest.approx(2)
    assert extent(svg(base + '<defs><rect x="20" width="5" height="5"/></defs>'))[0] == pytest.approx(2)
    assert extent(svg(base + '<clipPath><rect x="20" width="5" height="5"/></clipPath>'))[0] == pytest.approx(2)


def test_svg_fill_none_inherits_but_can_be_overridden():
    # fill="none" on the root with a filled child (typical outline icon that also has a solid dot)
    markup = '<svg xmlns="http://www.w3.org/2000/svg" fill="none"><circle r="9"/><circle cx="20" r="1" fill="black"/></svg>'
    assert extent(markup)[0] == pytest.approx(2, abs=0.05)       # only the dot counts


def test_svg_outline_only_icon_is_refused_with_a_clear_message():
    outline = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor"><circle cx="12" cy="12" r="9"/></svg>'
    with pytest.raises(ValueError, match="no filled shapes"):
        em._svg_marker(outline)


def test_svg_holes_stay_holes():
    ring = svg('<path fill-rule="evenodd" d="M5 0a5 5 0 1 0 0 10A5 5 0 0 0 5 0zm0 3a2 2 0 1 1 0 4 2 2 0 0 1 0-4z"/>')
    fig, ax = plt.subplots(figsize=(2, 2), dpi=50)
    ax.scatter([0], [0], marker=em._svg_marker(ring), s=6000, c="black", linewidths=0)
    ax.set_xlim(-1, 1); ax.set_ylim(-1, 1); ax.axis("off")
    fig.canvas.draw()
    img = np.asarray(fig.canvas.buffer_rgba())[..., 0]
    h, w = img.shape
    assert img[h // 2, w // 2] > 200                      # the middle is empty
    assert img[h // 2, w // 2 + int(w * 0.17)] < 60       # the ring itself is solid


def test_coloured_svg_sets_fill_and_namespace():
    out = em._coloured_svg('<svg viewBox="0 0 1 1"><rect width="1" height="1"/></svg>', "#ff0000")
    assert 'fill="#ff0000"' in out and 'xmlns="http://www.w3.org/2000/svg"' in out
    replaced = em._coloured_svg('<svg xmlns="http://www.w3.org/2000/svg" fill="black"><rect/></svg>', "#00ff00")
    assert replaced.count("fill=") == 1 and 'fill="#00ff00"' in replaced
    kept = em._coloured_svg('<svg xmlns="http://www.w3.org/2000/svg" fill="none"><rect/></svg>', "#00ff00")
    assert 'fill="none"' in kept and "#00ff00" not in kept
    assert em._coloured_svg("not svg", "#fff") == "not svg"


# ---- through Map.add_points
@pytest.fixture
def animals():
    return gpd.GeoDataFrame(
        {"species": ["elephant", "lion", "giraffe", "elephant", "lion"], "n": [1, 2, 3, 4, 5]},
        geometry=[Point(35.1, 0.1), Point(35.5, 0.5), Point(35.9, 0.9), Point(36.2, 0.3), Point(36.5, 1.2)],
        crs="EPSG:4326",
    )


TRI = svg('<path d="M5 0 L10 10 L0 10 Z"/>')
DOT = svg('<circle cx="5" cy="5" r="4"/>')


def test_marker_svg_single_icon_for_all_points(animals):
    fig, ax = Map(animals).add_points(marker_svg=TRI, size=12).render()
    assert len(ax.collections) == 1
    assert ax.collections[0].get_paths()[0].vertices.shape == em._svg_marker(TRI).vertices.shape


def test_marker_svg_dict_gives_each_category_its_icon(animals):
    colors = {"elephant": "#d95f02", "lion": "#7570b3", "giraffe": "#1b9e77"}
    fig, ax = Map(animals).add_points(column="species", color=colors,
                                      marker_svg={"elephant": TRI, "lion": DOT}).render()
    assert len(ax.collections) == 3          # elephants, lions, and the giraffe falls back to circles


def test_marker_svg_dict_legend_uses_the_same_symbols(animals):
    m = Map(animals).add_points(column="species", marker_svg={"elephant": TRI, "lion": DOT}).add_legend()
    fig, ax = m.render()
    markers = {t.get_text(): h.get_marker() for t, h in zip(ax.get_legend().get_texts(), ax.get_legend().legend_handles)}
    assert isinstance(markers["elephant"], MplPath) and isinstance(markers["lion"], MplPath)
    assert markers["giraffe"] == "o"


def test_circle_points_legend_uses_circles(animals):
    fig, ax = Map(animals).add_points(column="species").add_legend().render()
    assert {h.get_marker() for h in ax.get_legend().legend_handles} == {"o"}


def test_points_only_map_keeps_correct_aspect(animals):
    fig, ax = Map(animals).add_points().render()
    assert ax.get_aspect() == pytest.approx(1 / np.cos(np.radians(0.65)), rel=0.01)


@pytest.mark.parametrize("bad", ["<svg><oops", "<svg><g/></svg>",
                                 '<svg fill="none" stroke="red"><circle r="3"/></svg>'])
def test_bad_marker_svg_fails_when_added_with_a_clear_message(animals, bad):
    with pytest.raises(ValueError, match="marker_svg"):
        Map(animals).add_points(marker_svg=bad)


def test_marker_svg_dict_needs_a_column_and_content(animals):
    with pytest.raises(ValueError, match="needs `column`"):
        Map(animals).add_points(marker_svg={"elephant": TRI})
    with pytest.raises(ValueError, match="empty"):
        Map(animals).add_points(column="species", marker_svg={})
    with pytest.raises(ValueError, match=r"marker_svg\['lion'\]"):
        Map(animals).add_points(column="species", marker_svg={"lion": "<svg><oops"})


def test_marker_svg_from_a_file(animals, tmp_path):
    f = tmp_path / "tri.svg"
    f.write_text(TRI)
    Map(animals).add_points(marker_svg=str(f)).render()
    Map(animals).add_points(marker_svg=f).render()                     # a pathlib.Path works too


def _icons_in(html_text):
    return [base64.b64decode(b).decode() for b in _re.findall(r"data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)", html_text)]


def test_interactive_icons_take_the_point_colour(animals, tmp_path):
    out = tmp_path / "m.html"
    (Map(animals, mode="interactive")
        .add_points(column="species", color={"elephant": "#d95f02", "lion": "#7570b3", "giraffe": "#1b9e77"},
                    marker_svg=TRI).save(str(out)))
    icons = set(_icons_in(out.read_text()))
    assert len(icons) == 3                                  # three colours -> three distinct icons
    assert {m for icon in icons for m in _re.findall(r'fill="(#[0-9a-f]{6})"', icon)} == {"#d95f02", "#7570b3", "#1b9e77"}
    assert all('xmlns="http://www.w3.org/2000/svg"' in icon for icon in icons)


def test_interactive_dict_icons_and_circle_fallback(animals, tmp_path):
    out = tmp_path / "m.html"
    (Map(animals, mode="interactive")
        .add_points(column="species", marker_svg={"elephant": TRI, "lion": DOT}, popup=True).save(str(out)))
    text = out.read_text()
    assert len(set(_icons_in(text))) == 2                   # elephant and lion icons
    assert "CircleMarker" in text                           # the giraffe is a circle
    assert "giraffe" in text and "elephant" in text         # popups carry the values


def test_marker_svg_error_messages_are_readable(animals, tmp_path):
    with pytest.raises(ValueError, match="not valid SVG markup"):
        Map(animals).add_points(marker_svg="<svg><oops")
    with pytest.raises(ValueError, match="SVG file not found"):
        Map(animals).add_points(marker_svg=str(tmp_path / "missing.svg"))
    with pytest.raises(ValueError, match="SVG file not found"):
        Map(animals).add_points(marker_svg=tmp_path / "missing.svg")


def test_missing_compass_svg_file_falls_back_instead_of_crashing(polygons, tmp_path):
    m = Map(polygons).add_compass(custom_svg=str(tmp_path / "missing.svg"))
    assert m.components["compass"]["custom"] is False


# ---------------------------------------------------------------- realistic downloaded icons
def solid_pixels(markup, probes):
    """Draw the marker big and report whether each probe (fraction of width right/up of centre) is solid."""
    fig, ax = plt.subplots(figsize=(2, 2), dpi=50)
    ax.scatter([0], [0], marker=em._svg_marker(markup), s=6000, c="black", linewidths=0)
    ax.set_xlim(-1, 1); ax.set_ylim(-1, 1); ax.axis("off")
    fig.canvas.draw()
    img = np.asarray(fig.canvas.buffer_rgba())[..., 0]
    h, w = img.shape
    return [img[int(h / 2 - dy * h), int(w / 2 + dx * w)] < 100 for dx, dy in probes]


def test_css_classes_from_style_blocks_are_honoured():
    # Illustrator-style: the circle is an outline (fill:none via a class), the triangle is filled
    markup = ('<svg viewBox="0 0 24 24"><defs><style>.a{fill:none;stroke:#000}.b{fill:#231f20}</style></defs>'
              '<circle class="a" cx="12" cy="12" r="11"/><path class="b" d="M12 4l6 12H6z"/></svg>')
    assert extent(markup) == pytest.approx((12, 12))                 # only the triangle: 12 wide, 12 high
    assert extent(svg('<style>rect{fill:none}</style><rect width="9" height="9"/><circle cx="20" r="1"/>'))[0] == pytest.approx(2, abs=0.05)


def test_css_precedence_attribute_then_class_then_inline_style():
    markup = svg('<style>.k{fill:none}</style><rect class="k" width="5" height="5" fill="black"/>'
                 '<rect x="20" width="2" height="2" class="k" style="fill:black"/>')
    assert extent(markup)[0] == pytest.approx(2)                      # the class beat the attribute; the inline style beat the class


def test_white_shape_on_top_cuts_a_hole():
    pin = ('<svg viewBox="0 0 24 24"><path fill="#222" d="M12 2a7 7 0 0 0-7 7c0 5 7 13 7 13s7-8 7-13a7 7 0 0 0-7-7z"/>'
           '<circle cx="12" cy="9" r="3" fill="#ffffff"/></svg>')
    centre_of_dot, body_below_dot = solid_pixels(pin, [(0, 0.12), (0, -0.2)])
    assert not centre_of_dot and body_below_dot


def test_white_background_is_not_drawn():
    markup = svg('<rect width="10" height="10" fill="#fff"/><path d="M5 1 L9 9 L1 9 Z"/>')
    assert extent(markup) == pytest.approx((8, 8))                    # the triangle only, not a 10 x 10 square


def test_layered_cutouts_ring_inside_a_disc():
    target = svg('<circle cx="5" cy="5" r="5"/><circle cx="5" cy="5" r="3.5" fill="white"/><circle cx="5" cy="5" r="1.5"/>', "0 0 10 10")
    centre, middle_ring, outer_ring = solid_pixels(target, [(0, 0), (0.13, 0), (0.23, 0)])
    assert centre and not middle_ring and outer_ring


def test_evenodd_makes_holes_even_when_shapes_wind_the_same_way():
    nested = svg('<path fill-rule="evenodd" d="M2 2h20v20H2zM8 8h8v8H8z"/>', "0 0 24 24")
    hole, frame = solid_pixels(nested, [(0, 0), (0.4 * 0.6, 0)])
    assert not hole
    nonzero = svg('<path d="M2 2h20v20H2zM8 8h8v8H8z"/>', "0 0 24 24")          # default rule: stays solid
    assert solid_pixels(nonzero, [(0, 0)]) == [True]


def test_evenodd_icons_keep_smooth_curves():
    ring = svg('<path fill-rule="evenodd" d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm0 5a5 5 0 1 1 0 10 5 5 0 0 1 0-10z"/>', "0 0 24 24")
    assert len(em._svg_marker(ring).vertices) > 100                   # flattened finely, not a coarse polygon


def test_check_svg_reports_what_is_not_drawn():
    result = em.check_svg(svg('<defs><linearGradient id="g"/></defs><circle r="5" fill="url(#g)" stroke="red"/><use href="#a"/>'))
    assert result["ok"]
    assert any("gradient" in n for n in result["notes"]) and any("stroke" in n for n in result["notes"])
    assert any("<use>" in n for n in result["notes"])
    bad = em.check_svg('<svg fill="none" stroke="black"><circle r="4"/></svg>')
    assert bad["ok"] is False and "no filled shapes" in bad["message"]


def test_check_svgs_on_a_folder(tmp_path, capsys):
    (tmp_path / "good.svg").write_text(TRI)
    (tmp_path / "outline.svg").write_text('<svg fill="none" stroke="black"><circle r="4"/></svg>')
    (tmp_path / "notes.txt").write_text("ignored")
    results = Map.check_svgs(tmp_path)
    assert set(results) == {"good.svg", "outline.svg"}
    assert results["good.svg"]["ok"] and not results["outline.svg"]["ok"]
    out = capsys.readouterr().out
    assert "good.svg" in out and "FAIL" in out


def test_check_svgs_accepts_dict_list_and_markup(tmp_path):
    assert Map.check_svgs({"a": TRI, "b": DOT}, show=False)["b"]["ok"]
    f = tmp_path / "t.svg"; f.write_text(TRI)
    assert Map.check_svgs([f, DOT], show=False)["t.svg"]["ok"]
    assert Map.check_svgs(TRI, show=False)["icon"]["ok"]
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError, match="No .svg files"):
        Map.check_svgs(empty, show=False)


# ---------------------------------------------------------------- sizes per category
def sizes_drawn(ax):
    return sorted({round(float(np.sqrt(s)), 1) for c in ax.collections for s in c.get_sizes()})


def test_size_dict_sizes_each_category(animals):
    fig, ax = Map(animals).add_points(column="species", size={"elephant": 20, "lion": 8}).render()
    assert sizes_drawn(ax) == [8.0, 10.0, 20.0]          # giraffe gets the default 10


def test_size_dict_with_icons_and_stacking_order(animals):
    fig, ax = (Map(animals).add_points(column="species", size={"elephant": 24, "lion": 12, "giraffe": 16},
                                       marker_svg={"lion": TRI, "elephant": DOT, "giraffe": TRI}).render())
    assert len(ax.collections) == 3
    # circles for uncovered rows first (none here), then dict order: lion, elephant, giraffe
    assert [round(float(np.sqrt(c.get_sizes()[0])), 1) for c in ax.collections] == [12.0, 24.0, 16.0]


def test_larger_points_are_drawn_on_top_of_smaller_ones(animals):
    fig, ax = Map(animals).add_points(column="species", size={"elephant": 30, "lion": 6}).render()
    drawn = np.sqrt(ax.collections[0].get_sizes())
    assert list(drawn) == sorted(drawn)                       # ascending, so the largest is painted last


def test_size_dict_legend_symbols_follow_the_sizes(animals):
    fig, ax = Map(animals).add_points(column="species", size={"elephant": 20, "lion": 8}).add_legend().render()
    sizes = {t.get_text(): h.get_markersize() for t, h in zip(ax.get_legend().get_texts(), ax.get_legend().legend_handles)}
    assert sizes["elephant"] == 20 and sizes["lion"] == 8 and sizes["giraffe"] == 10


@pytest.mark.parametrize("bad", [0, -3, "big", True, {"elephant": 0}, {"elephant": "x"}, {}])
def test_bad_sizes_are_rejected(animals, bad):
    with pytest.raises(ValueError):
        Map(animals).add_points(column="species", size=bad)


def test_size_dict_needs_a_column(animals):
    with pytest.raises(ValueError, match="needs `column`"):
        Map(animals).add_points(size={"elephant": 20})


def test_unmatched_dict_keys_are_reported(animals, caplog):
    Map(animals).add_points(column="species", color={"Elephant": "red", "lion": "blue"},
                            size={"giraffe ": 20}, marker_svg={"zebra": TRI})
    text = caplog.text
    assert "'Elephant'" in text and "'giraffe '" in text and "'zebra'" in text
    assert "'elephant'" in text            # the real values are listed, so the typo is easy to spot
    caplog.clear()
    Map(animals).add_points(column="species", color={"elephant": "red"})
    assert "match nothing" not in caplog.text


def test_interactive_points_share_icons_between_points(tmp_path):
    n = 300
    towns = gpd.GeoDataFrame({"kind": ["City", "Town", "Camp"] * (n // 3)},
                             geometry=[Point(35 + i * 0.001, i * 0.001) for i in range(n)], crs="EPSG:4326")
    out = tmp_path / "t.html"
    (Map(towns, mode="interactive")
        .add_points(column="kind", color={"City": "#e41a1c", "Town": "#377eb8", "Camp": "#4daf4a"},
                    size={"City": 30, "Town": 20, "Camp": 14},
                    marker_svg={"City": TRI, "Town": DOT, "Camp": TRI}, popup=True).save(str(out)))
    text = out.read_text()
    assert text.count("data:image/svg+xml;base64,") == 3          # one icon per type, not one per town
    assert out.stat().st_size < 400_000                            # 300 towns stay small
    assert "City" in text and "iconSize" in text


# ---------------------------------------------------------------- popups with several columns
@pytest.fixture
def towns():
    return gpd.GeoDataFrame(
        {"TOWN_NAME": ["Nanyuki", "Narok", "Isiolo"], "TOWN_TYPE": ["Township/Town", "Municipality", "Township/Town"],
         "TOWN_ID": [11, 22, 33]},
        geometry=[Point(37.07, 0.01), Point(35.87, -1.08), Point(37.58, 0.35)], crs="EPSG:4326")


def test_popup_can_list_several_columns(towns, tmp_path):
    out = tmp_path / "t.html"
    (Map(towns, mode="interactive")
        .add_points(column="TOWN_TYPE", marker_svg=TRI, popup=["TOWN_NAME", "TOWN_TYPE", "TOWN_ID"]).save(str(out)))
    text = out.read_text()
    assert all(v in text for v in ("Nanyuki", "Narok", "Isiolo", "Municipality"))
    assert '"TOWN_NAME"' in text and '"TOWN_ID"' in text


def test_popup_true_still_shows_the_colour_column(towns, tmp_path):
    out = tmp_path / "t.html"
    Map(towns, mode="interactive").add_points(column="TOWN_TYPE", popup=True).save(str(out))
    text = out.read_text()
    assert "Municipality" in text and "Nanyuki" not in text


@pytest.mark.parametrize("bad", [["NOPE"], [], "TOWN_NAME", 3, ["geometry"]])
def test_bad_popup_values_are_rejected(towns, bad):
    with pytest.raises(ValueError):
        Map(towns).add_points(popup=bad)


def test_popup_list_works_for_polygons_and_lines(polygons, lines, tmp_path):
    Map(polygons, mode="interactive").add_polygons(popup=["name", "pop"]).save(str(tmp_path / "p.html"))
    Map(lines, mode="interactive").add_polylines(popup=["id"]).save(str(tmp_path / "l.html"))
    assert "name" in (tmp_path / "p.html").read_text()


def test_legend_order_follows_the_colour_dict(animals):
    order = {"lion": "#1", "giraffe": "#2", "elephant": "#3"}
    colors = {"lion": "#7570b3", "giraffe": "#1b9e77", "elephant": "#d95f02"}
    fig, ax = Map(animals).add_points(column="species", color=colors).add_legend().render()
    assert [t.get_text() for t in ax.get_legend().get_texts()] == ["lion", "giraffe", "elephant"]


def test_values_missing_from_the_colour_dict_are_listed_last_in_grey(animals):
    fig, ax = Map(animals).add_points(column="species", color={"lion": "red"}).add_legend().render()
    assert [t.get_text() for t in ax.get_legend().get_texts()][0] == "lion"
    assert len(ax.get_legend().get_texts()) == 3


# ---------------------------------------------------------------- plot() and check_svgs() display their figures
def test_static_plot_shows_the_figure_and_returns_nothing(polygons, shown):
    assert Map(polygons).add_polygons().plot() is None
    assert shown == [1]


def test_interactive_plot_returns_the_folium_map_without_showing_a_figure(polygons, shown):
    import folium
    result = Map(polygons, mode="interactive").add_polygons().plot()
    assert isinstance(result, folium.Map)
    assert shown == []


def test_check_svgs_shows_a_contact_sheet_only_when_asked(tmp_path, shown):
    (tmp_path / "a.svg").write_text(TRI)
    Map.check_svgs(tmp_path, show=False)
    assert shown == []
    Map.check_svgs(tmp_path)
    assert shown == [1]
