import pytest

from gps_plate_reader import places


@pytest.fixture(autouse=True)
def no_geodata(tmp_path, monkeypatch):
    """Tests run without data/geo, so results do not depend on fetch-geodata having run.
    Tests of the place check build their own small gazetteer."""
    monkeypatch.setattr(places, "GEO_DIR", tmp_path / "no-geo")
