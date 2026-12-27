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


@pytest.fixture(autouse=True)
def close_figures():
    yield
    plt.close("all")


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
    Map(polygons).add_polygons().add_basemap("CartoDB_Positron").render()
    assert calls["crs"] == "EPSG:4326" and "{z}" in calls["source"]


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
