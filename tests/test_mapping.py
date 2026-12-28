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
