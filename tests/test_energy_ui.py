"""The dashboard page serves the Energy link, the #/energy route and its view."""

from fastapi.testclient import TestClient


def test_dashboard_page_has_energy_link_and_view(app):
    with TestClient(app) as client:
        html = client.get("/").text
    assert 'href="#/energy"' in html
    assert 'id="view-energy"' in html
    assert 'id="energy-body"' in html
    assert "/energy?hours=" in html
    assert "prefers-reduced-motion" in html
