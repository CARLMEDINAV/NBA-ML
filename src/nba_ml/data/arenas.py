"""Sedes de los equipos NBA y distancia de viaje entre partidos.

El mapa de arenas se usa para calcular ``travel_miles``: la distancia entre
el sitio del partido anterior de un equipo y el sitio del partido actual.
Es una feature pre-partido: solo requiere el calendario y la sede conocida.

Nota: se usa la sede *actual* de cada equipo para toda la historia. Los
cambios de pabellón (p. ej. LAC a Intuit Dome en 2024) introducen un error
maximo de ~15 km, despreciable frente a los viajes de cientos de kilometros.
"""

from __future__ import annotations

import numpy as np

# team_id -> (latitud, longitud) de la sede del equipo.
TEAM_ARENAS: dict[int, tuple[float, float]] = {
    1610612737: (33.7573, -84.3964),   # ATL - State Farm Arena
    1610612738: (42.3662, -71.0621),   # BOS - TD Garden
    1610612751: (40.6826, -73.9754),   # BKN - Barclays Center
    1610612766: (35.2251, -80.8526),   # CHA - Spectrum Center
    1610612741: (41.8807, -87.6742),   # CHI - United Center
    1610612739: (41.4964, -81.6852),   # CLE - Rocket Mortgage FieldHouse
    1610612742: (32.7905, -96.8103),   # DAL - American Airlines Center
    1610612743: (39.7487, -105.0077),  # DEN - Ball Arena
    1610612765: (42.3411, -83.0554),   # DET - Little Caesars Arena
    1610612744: (37.7680, -122.3877),  # GSW - Chase Center
    1610612745: (29.7508, -95.3621),   # HOU - Toyota Center
    1610612754: (39.7640, -86.1555),   # IND - Gainbridge Fieldhouse
    1610612746: (33.9477, -118.3426),  # LAC - Intuit Dome
    1610612747: (34.0430, -118.2673),  # LAL - Crypto.com Arena
    1610612763: (35.1382, -90.0505),   # MEM - FedExForum
    1610612748: (25.7814, -80.1870),   # MIA - Kaseya Center
    1610612749: (43.0451, -87.9067),   # MIL - Fiserv Forum
    1610612750: (44.9795, -93.2761),   # MIN - Target Center
    1610612740: (29.9489, -90.0826),   # NOP - Smoothie King Center
    1610612752: (40.7505, -73.9934),   # NYK - Madison Square Garden
    1610612760: (35.4634, -97.5033),   # OKC - Paycom Center
    1610612753: (28.5392, -81.3833),   # ORL - Kia Center
    1610612755: (39.9012, -75.1720),   # PHI - Wells Fargo Center
    1610612756: (33.4457, -112.0711),  # PHX - Footprint Center
    1610612757: (45.5316, -122.6668),  # POR - Moda Center
    1610612758: (38.5801, -121.5014),  # SAC - Golden 1 Center
    1610612759: (29.4269, -98.4375),   # SAS - Frost Bank Center
    1610612761: (43.6435, -79.3791),   # TOR - Scotiabank Arena
    1610612762: (40.7683, -111.9011),  # UTA - Delta Center
    1610612764: (38.8981, -77.0260),   # WAS - Capital One Arena
}

EARTH_RADIUS_MILES = 3958.8


def arena_coords(team_id: object) -> tuple[float, float] | None:
    """Coordenadas de la sede de un equipo; ``None`` si el id es desconocido."""
    try:
        return TEAM_ARENAS.get(int(team_id))
    except (TypeError, ValueError):
        return None


def haversine_miles(
    lat1: float, lon1: float, lat2: float, lon2: float
) -> float:
    """Distancia en millas entre dos puntos geograficos (haversine)."""
    phi1, phi2 = np.radians(lat1), np.radians(lat2)
    d_phi = np.radians(lat2 - lat1)
    d_lambda = np.radians(lon2 - lon1)
    a = np.sin(d_phi / 2.0) ** 2 + np.cos(phi1) * np.cos(phi2) * np.sin(
        d_lambda / 2.0
    ) ** 2
    return float(2.0 * EARTH_RADIUS_MILES * np.arcsin(np.sqrt(a)))


def travel_miles_between(
    origin_team_id: object, destination_team_id: object
) -> float:
    """Millas desde la sede del partido anterior a la del partido actual.

    Devuelve ``nan`` si algun id no esta en el mapa (p. ej. datos sinteticos
    o partidos de sede neutral excluidos del modelado).
    """
    origin = arena_coords(origin_team_id)
    destination = arena_coords(destination_team_id)
    if origin is None or destination is None:
        return float("nan")
    return haversine_miles(*origin, *destination)
