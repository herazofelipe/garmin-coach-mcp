"""Maps: tiles, route map, coloured route, poster. Garmin is never contacted."""
import asyncio
import base64
import json
import math
from datetime import date, timedelta

import pytest
from fastmcp import Client

HOME = (4.70, -74.05)


def _loop(aid_seed, n=800, r=0.03):
    pts = []
    for i in range(n):
        t = i / n * 2 * math.pi
        pts.append([HOME[0] + r * math.sin(t), HOME[1] + r * (1 - math.cos(t)) + 0.002 * aid_seed,
                    3.0 + math.sin(t), 120 + 40 * abs(math.sin(2 * t))])
    return {"metricDescriptors": [{"key": "directLatitude", "metricsIndex": 0},
                                  {"key": "directLongitude", "metricsIndex": 1},
                                  {"key": "directSpeed", "metricsIndex": 2},
                                  {"key": "directHeartRate", "metricsIndex": 3}],
            "activityDetailMetrics": [{"metrics": p} for p in pts]}


@pytest.fixture
def garmin_maps(m, fake_garmin, monkeypatch):
    monkeypatch.setattr(m, "_track_cache", {})
    today = date.fromisoformat(m._d(None))
    acts = [{"activityId": 500 + k, "activityName": f"r{k}", "distance": 10000,
             "startTimeLocal": f"{today - timedelta(days=k * 3)} 06:00:00",
             "activityType": {"typeKey": "running"}} for k in range(12)]
    acts.append({"activityId": 999, "distance": 8000, "startTimeLocal": f"{today} 07:00:00",
                 "activityType": {"typeKey": "treadmill_running"}})
    zones = [{"sport": "RUNNING", **{f"zone{i}Floor": f for i, f in
                                     enumerate((100, 128, 141, 151, 158), 1)}}]
    return fake_garmin({
        "get_activities_by_date": lambda s, e, *a: [x for x in acts
                                                    if s <= x["startTimeLocal"][:10] <= e],
        "get_activity_details": lambda aid, *a: _loop(int(aid) - 500),
        "get_heart_rate_zones": zones})


def test_tiles_of_a_point_and_interpolation(m):
    x, y = m._tile_of(0.0, 0.0, 14)
    assert (x, y) == (8192, 8192)
    # Two points 6 km apart on the equator cross several zoom-14 tiles (~2.4 km each).
    assert len(m._tiles_of_track([(0.0, 0.0), (0.0, 0.054)])) >= 3


def test_one_km_grid(m):
    n = m._grid_n(4.7)
    side_km = m._EARTH_CIRC_KM * math.cos(math.radians(4.7)) / n
    assert abs(side_km - 1.0) < 0.01
    # 6 km along the equator with 1 km squares: 6 or 7 squares, all in one row.
    ts = m._tiles_of_track([(0.0, 0.0005), (0.0, 0.054)], n=m._grid_n(0.0))
    assert 6 <= len(ts) <= 7 and len({y for _, y in ts}) == 1


def test_map_tiles_reports_one_km(m, garmin_maps):
    out = m.garmin_map_tiles(include_png=True)
    assert out["tile_km"] == 1.0 and "zoom" not in out
    # A ~6.6 km loop of radius 3.3 km covers more 1 km squares than zoom-14 tiles would.
    assert out["tiles"] >= 15


def test_max_square_and_cluster(m):
    block = {(x, y) for x in range(5) for y in range(4)} | {(10, 10)}
    side, corner = m._max_square(block)
    assert side == 4 and corner in block
    assert m._max_cluster(block) == {(x, y) for x in range(1, 4) for y in range(1, 3)}


def test_trim_ends_removes_start_and_finish(m):
    line = [(0.0, i * 0.0001) for i in range(200)]              # ~2.2 km, ~11 m per step
    cut = m._trim_ends(line, 300)
    assert cut[0][1] > 0.0025 and cut[-1][1] < 199 * 0.0001 - 0.0025
    assert m._trim_ends(line[:20], 300) == []                   # shorter than 2 x 300 m


def test_plain_strips_accents(m):
    assert m._plain("últimos días") == "ultimos dias"


def _no_coordinates(info):
    text = json.dumps(info)
    assert "4.7" not in text and "-74.0" not in text


def test_tiles_tool(m, garmin_maps):
    out = m.garmin_map_tiles(include_png=True)
    png = base64.b64decode(out.pop("png_base64"))
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert out["tiles"] >= 4 and out["max_square"] >= 1 and out["runs_with_gps"] == 12
    _no_coordinates(out)


def test_route_map_heat_and_coloured(m, garmin_maps):
    heat = m.garmin_route_map(include_png=True, days=60)
    assert heat["runs_drawn"] == 12 and heat.pop("png_base64")
    one = m.garmin_route_map(activity_id="503", include_png=True)
    assert one["color_by"] == "hr_zone" and sum(one["share_by_zone_pct"].values()) in (99, 100, 101)
    _no_coordinates({**one, "png_base64": ""})
    assert "error" in m.garmin_route_map(activity_id="50; x")


def test_poster(m, garmin_maps):
    out = m.garmin_poster(include_png=True)
    assert out["runs_in_poster"] == 12 and out["runs_in_year"] >= 12
    assert out["size_px"][0] == 2000


def test_chat_result_is_an_image(m, garmin_maps):
    async def run():
        async with Client(m.mcp) as c:
            return await c.call_tool("garmin_route_map", {"activity_id": "501"})
    res = asyncio.run(run())
    kinds = [type(x).__name__ for x in res.content]
    assert kinds[0] == "ImageContent" and "TextContent" in kinds


def test_tiles_leave_title_and_legend_bands_free(m, garmin_maps):
    """Los cuadros no tapan el título ni la leyenda (franjas de 70 px arriba y abajo)."""
    import io
    from PIL import Image
    out = m.garmin_map_tiles(include_png=True)
    img = Image.open(io.BytesIO(base64.b64decode(out["png_base64"]))).convert("RGB")
    tile_colours = {(60, 150, 120), (232, 143, 60)}
    for y in list(range(0, 66)) + list(range(img.height - 66, img.height)):
        row = {img.getpixel((x, y)) for x in range(0, img.width, 4)}
        assert not row & tile_colours, y


def test_tiles_new_counts_flagged_provisional_while_runs_pending(m, garmin_maps):
    partial = m.garmin_map_tiles(include_png=True, max_new_activities=10)
    assert partial["runs_pending"] == 2 and partial["counts_complete"] is False
    assert "provisionales" in partial["note"]
    full = m.garmin_map_tiles(include_png=True)
    assert full["runs_pending"] == 0 and full["counts_complete"] is True


def test_route_colour_runs_are_joined(m, garmin_maps, monkeypatch):
    """Tramos seguidos del mismo color se trazan como una sola línea, no segmento a segmento."""
    from PIL import ImageDraw
    calls = []
    orig = ImageDraw.ImageDraw.line

    def spy(self, xy, *a, **k):
        if k.get("width") == 14:             # solo los trazos de la ruta (7 px x 2)
            calls.append(len(xy))
        return orig(self, xy, *a, **k)
    monkeypatch.setattr(ImageDraw.ImageDraw, "line", spy)
    out = m.garmin_route_map(activity_id="503", include_png=True)
    assert out["color_by"] == "hr_zone"
    assert calls and max(calls) > 2          # al menos un tramo de varios puntos
    assert len(calls) < 400                  # muchos menos trazos que segmentos (~800)


def _solid_tile(rgb=(40, 90, 200)):
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (512, 512), rgb).save(buf, format="PNG")
    return buf.getvalue()


def _png_of(out):
    import io
    from PIL import Image
    return Image.open(io.BytesIO(base64.b64decode(out["png_base64"]))).convert("RGB")


def test_route_map_draws_basemap_under_route(m, garmin_maps, monkeypatch):
    asked = []

    def fake_tile(z, x, y):
        asked.append((z, x, y))
        return _solid_tile()
    monkeypatch.setattr(m, "_fetch_tile", fake_tile)
    out = m.garmin_route_map(activity_id="503", include_png=True)
    assert out["basemap"] is True and asked
    assert out["image_format"] == "jpeg"                    # con fondo, JPEG: mucho más liviano
    assert len(set(asked)) <= m.MAP_BASEMAP_MAX_TILES
    img = _png_of(out)
    assert img.getpixel((500, 5)) != m._MAP_BG              # el fondo es el mapa
    _no_coordinates({k: v for k, v in out.items() if k != "png_base64"})
    # Los cuadros quedan en memoria: la segunda imagen no vuelve a pedirlos.
    n = len(asked)
    m.garmin_route_map(activity_id="503", include_png=True)
    assert len(asked) == n


def test_route_map_without_tiles_falls_back_to_plain_background(m, garmin_maps):
    out = m.garmin_route_map(activity_id="503", include_png=True)
    assert out["basemap"] is False and out["image_format"] == "png"
    assert _png_of(out).getpixel((500, 5)) == m._MAP_BG


def test_basemap_can_be_switched_off(m, garmin_maps, monkeypatch):
    monkeypatch.setattr(m, "_fetch_tile", lambda z, x, y: _solid_tile())
    monkeypatch.setenv("MAP_BASEMAP", "0")
    assert m.garmin_route_map(activity_id="503", include_png=True)["basemap"] is False


def test_tiles_image_shows_streets_through_the_squares(m, garmin_maps, monkeypatch):
    monkeypatch.setattr(m, "_fetch_tile", lambda z, x, y: _solid_tile((200, 200, 200)))
    out = m.garmin_map_tiles(include_png=True)
    assert out["basemap"] is True
    img = _png_of(out)
    assert img.getpixel((500, 500 // 8)) != m._MAP_BG or img.getpixel((990, 500)) == (200, 200, 200)


def test_basemap_zoom_keeps_tile_count_bounded(m, monkeypatch):
    monkeypatch.setattr(m, "_fetch_tile", lambda z, x, y: _solid_tile())
    # Un área enorme (escala pequeña) y una diminuta (escala enorme): siempre pocos cuadros.
    for scale in (2_000, 5e6, 5e9):
        img = m._basemap(1000, 1000, scale, -0.3 * scale, -0.4 * scale)
        assert img is not None and img.size == (1000, 1000)
    assert len(m._basemap_cache) <= 3 * m.MAP_BASEMAP_MAX_TILES


def test_poster_dates_are_day_month(m, garmin_maps, monkeypatch):
    from PIL import ImageDraw
    texts = []
    orig = ImageDraw.ImageDraw.text
    monkeypatch.setattr(ImageDraw.ImageDraw, "text",
                        lambda self, xy, t, *a, **k: (texts.append(t), orig(self, xy, t, *a, **k))[1])
    m.garmin_poster(include_png=True)
    today = date.fromisoformat(m._d(None))
    assert any(t.startswith(f"{today:%d/%m} · ") for t in texts)
