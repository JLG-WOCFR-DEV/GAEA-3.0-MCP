"""Contrats formels vérifiés par exécution symbolique (CrossHair + Z3).

Vérification locale : ``uv run crosshair check gaea_mcp.core.contracts``.
"""

from __future__ import annotations

MIN_RES = 512
MAX_RES = 16384
BAD_CHARS = '<>:"/\\|?*'


def is_valid_resolution(res: int) -> bool:
    """Vérifie qu'une résolution Gaea est une puissance de deux dans [512, 16384].

    post: not __return__ or (MIN_RES <= res <= MAX_RES and (res & (res - 1)) == 0)
    """
    return MIN_RES <= res <= MAX_RES and (res & (res - 1)) == 0


def next_version_number(current_max: int, floor: int) -> int:
    """Prochain numéro de version strictement supérieur au maximum existant et au plancher.

    pre: current_max >= 0
    pre: floor >= 0
    post: __return__ > current_max
    post: __return__ > floor
    post: __return__ >= 1
    """
    return (current_max if current_max >= floor else floor) + 1


def clamp_unit(value: float) -> float:
    """Borne un flottant fini dans l'intervalle fermé [0.0, 1.0].

    pre: value == value
    post: 0.0 <= __return__ <= 1.0
    """
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def safe_run_name(stem: str) -> str:
    """Nettoie un nom de dossier de build : jamais vide, ≤ 80 caractères, sans caractère interdit.

    post: 1 <= len(__return__) <= 80
    post: all(c not in BAD_CHARS for c in __return__)
    """
    cleaned = "".join("_" if c in BAD_CHARS else c for c in stem).strip(". ")
    return cleaned[:80] if cleaned else "build"


def reconstruct_altitude_m(norm_value: float, base_altitude_m: float, relief_m: float) -> float:
    """Reconstitue une altitude en mètres à partir d'une hauteur normalisée [0, 1].

    pre: norm_value == norm_value and 0.0 <= norm_value <= 1.0
    pre: base_altitude_m == base_altitude_m and -12000.0 <= base_altitude_m <= 9000.0
    pre: relief_m == relief_m and 0.0 < relief_m <= 20000.0
    post: __return__ == __return__
    post: base_altitude_m <= __return__ <= base_altitude_m + relief_m + 1e-6
    """
    return base_altitude_m + norm_value * relief_m
