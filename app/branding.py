"""
branding.py — identidad visual de Limpieza Total Omega.

Centraliza la gestión de activos visuales, paletas de colores, jerarquías 
tipográficas y sistemas de renderizado vectorial (SVG/Canvas).
"""

from __future__ import annotations
import os
from pathlib import Path
from typing import Any, Final, TypeAlias, Literal, Mapping, Tuple, List, Optional, Union, TypedDict, Protocol, NamedTuple
from enum import Enum, auto
from types import MappingProxyType
from functools import lru_cache
from safety import ensure_safe_to_modify, is_safe_to_modify, is_protected_path, filter_safe_paths
import math

# --- Tipos de Datos Semánticos ---
ColorHex: TypeAlias = str  
GradeKey: TypeAlias = Literal["A", "B", "C", "D", "F"]
SeverityStyle: TypeAlias = Tuple[ColorHex, str]  
RGBTuple: TypeAlias = Tuple[int, int, int]
# Secuencia de coordenadas planas [x1, y1, x2, y2, ...] usada para polígonos
CoordinateSequence: TypeAlias = Tuple[float, ...]
BoundingBox: TypeAlias = Tuple[float, float, float, float]
StopPoint: TypeAlias = Tuple[float, ColorHex]
AnchorPoint: TypeAlias = Literal["center", "n", "s", "e", "w", "nw", "ne", "sw", "se"]
# Parámetros para bandas decorativas: (grosor, y_inicio, y_fin)
StripeParams: TypeAlias = Tuple[float, float, float] 

# --- Constantes de Layout y Renderizado ---
MIN_SCALE_FACTOR: Final[float] = 0.1
MAX_SCALE_FACTOR: Final[float] = 10.0
DEFAULT_SVG_SIZE: Final[int] = 128

class ShieldGeometry(NamedTuple):
    """
    Define los puntos de control y dimensiones base para el escudo institucional.
    
    El sistema utiliza coordenadas relativas normalizadas sobre una caja de 128x128.
    Las unidades representan el espacio vectorial base antes de aplicar el escalado.
    """
    width: float = 128.0
    center_x: float = 64.0
    center_y: float = 56.0
    glow_offset: float = 75.0
    line_x1: float = 41.0
    line_y1: float = 75.0
    line_x2: float = 75.0
    line_y2: float = 41.0
    tri_x3: float = 89.0
    tri_y3: float = 38.0
    tri_x4: float = 92.0
    tri_y4: float = 52.0
    stroke_width: float = 8.0
    stripe_thickness_scale: float = 92.0
    stripe_count_factor: float = 28.0
    base_y_offset: float = 18.0
    
    @property
    def base_outline(self) -> CoordinateSequence:
        """Vértices del polígono del cuerpo del escudo en el sistema 128x128."""
        return (64.0, 18.0, 100.0, 31.0, 100.0, 67.0, 90.0, 90.0, 
                64.0, 110.0, 38.0, 90.0, 28.0, 67.0, 28.0, 31.0)

    def get_scaled_point(self, x: float, y: float, scale: float) -> Tuple[float, float]:
        """Aplica el factor de escala a una coordenada relativa al sistema base."""
        return (x * scale, y * scale)

GEOM: Final[ShieldGeometry] = ShieldGeometry()

class UIConfiguration(NamedTuple):
    """Configuración tipográfica global para consistencia en la interfaz."""
    font_family: str = "Segoe UI"
    header_size: int = 23
    body_size: int = 12
    bold_weight: str = "bold"

UI_CONFIG: Final[UIConfiguration] = UIConfiguration()

class Point(NamedTuple):
    """Representación geométrica simple de un punto en el plano."""
    x: float
    y: float

class SeverityType(Enum):
    """Clasificación de estados para el motor de diagnóstico."""
    OK = "ok"
    INFO = "info"
    WARNING = "warning"
    DANGER = "danger"

_SVG_GRADIENT_STOPS: Final[str] = (
    '      <stop offset="0%" stop-color="#00f0c0"/>\n'
    '      <stop offset="55%" stop-color="#7c5cff"/>\n'
    '      <stop offset="100%" stop-color="#ff2d78"/>'
)

APP_NAME: Final[str] = "Limpieza Total Omega"
APP_SHORT_NAME: Final[str] = "Omega"
APP_TAGLINE: Final[str] = "Limpieza y seguridad, en un solo lugar"
APP_VERSION: Final[str] = "2.1.0"

class PaletteDict(TypedDict):
    """Mapa de claves de color estandarizadas."""
    background: ColorHex; surface: ColorHex; surface_alt: ColorHex; surface_hover: ColorHex
    card: ColorHex; accent: ColorHex; accent_hover: ColorHex; accent_dim: ColorHex
    accent2: ColorHex; accent2_hover: ColorHex; accent3: ColorHex; success: ColorHex
    info: ColorHex; warning: ColorHex; danger: ColorHex; danger_hover: ColorHex
    text: ColorHex; text_muted: ColorHex; text_dim: ColorHex; border: ColorHex; glow: ColorHex

_RAW_PALETTE: Final[PaletteDict] = {
    "background": "#0a0e17", "surface": "#141b2d", "surface_alt": "#1e2740",
    "surface_hover": "#28324f", "card": "#182135", "accent": "#00f0c0",
    "accent_hover": "#00d0a4", "accent_dim": "#0a6b58", "accent2": "#7c5cff",
    "accent2_hover": "#6a48f0", "accent3": "#ff2d78", "success": "#22e39a",
    "info": "#38bdf8", "warning": "#ffb020", "danger": "#ff4757",
    "danger_hover": "#e02e3d", "text": "#f0f6fc", "text_muted": "#94a3b8",
    "text_dim": "#5c6b85", "border": "#2a3654", "glow": "#00f0c0",
}

PALETTE: Final[Mapping[str, ColorHex]] = MappingProxyType(_RAW_PALETTE)

_SVG_TEMPLATE_BASE: Final[str] = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="{s}" height="{s}" viewBox="0 0 128 128">\n'
    '  <defs>\n'
    '    <linearGradient id="omegaShield" x1="0" y1="0" x2="1" y2="1">{stops}</linearGradient>\n'
    f'    <radialGradient id="omegaGlow" cx="0.5" cy="0.4" r="0.6">\n'
    f'      <stop offset="0%" stop-color="{PALETTE["glow"]}" stop-opacity="0.45"/>\n'
    f'      <stop offset="100%" stop-color="{PALETTE["glow"]}" stop-opacity="0"/>\n'
    f'    </radialGradient>\n'
    '  </defs>\n'
    f'  <rect width="128" height="128" rx="30" fill="{PALETTE["surface"]}"/>\n'
    '  <circle cx="64" cy="56" r="52" fill="url(#omegaGlow)"/>\n'
    '  <path d="M64 18 L100 31 V67 C100 90 83 104 64 110 C45 104 28 90 28 67 V31 Z" fill="url(#omegaShield)"/>\n'
    f'  <path d="M41 75 L75 41" stroke="{PALETTE["surface"]}" stroke-width="8" stroke-linecap="round"/>\n'
    f'  <path d="M75 41 L89 38 L92 52 Z" fill="{PALETTE["surface"]}"/>\n'
    f'  <text x="64" y="98" font-family="{UI_CONFIG.font_family}" font-size="26" font-weight="bold" fill="{PALETTE["surface"]}" text-anchor="middle">&#937;</text>\n'
    '</svg>'
)

class CanvasElement(Protocol):
    """Define la API necesaria para dibujar primitivas en un Canvas de Tkinter."""
    def create_rectangle(self, x0: float, y0: float, x1: float, y1: float, *, fill: str = ..., outline: str = ..., width: int = ...) -> int: ...
    def create_polygon(self, *coords: float, fill: str = ..., outline: str = ...) -> int: ...
    def create_oval(self, x0: float, y0: float, x1: float, y1: float, *, fill: str = ..., outline: str = ...) -> int: ...
    def create_line(self, x0: float, y0: float, x1: float, y1: float, *, fill: str = ..., width: int = ..., capstyle: str = ...) -> int: ...
    def create_text(self, x: float, y: float, *, text: str, fill: str = ..., font: Union[Tuple[str, int, str], str] = ..., anchor: str = ...) -> int: ...
    def create_arc(self, x0: float, y0: float, x1: float, y1: float, *, start: float, extent: float, style: str = ..., outline: str = ..., width: int = ...) -> int: ...

class ColorSegment(NamedTuple):
    """Define un tramo de degradado: color constante y sus límites geométricos."""
    hex_color: ColorHex
    start_index: int
    end_index: int
    avg_thickness: float

class FontSizesDict(TypedDict):
    """Mapeo de jerarquía tipográfica."""
    display: int; title: int; subtitle: int; heading: int; body: int; mono: int; caption: int

FONT_SIZES: Final[Mapping[str, int]] = MappingProxyType({
    "display": 46, "title": 26, "subtitle": 13, "heading": 16,
    "body": UI_CONFIG.body_size, "mono": 11, "caption": 10,
})

SEVERITY_STYLES: Final[Mapping[SeverityType, SeverityStyle]] = MappingProxyType({
    SeverityType.OK: (PALETTE["success"], "Correcto"),
    SeverityType.INFO: (PALETTE["info"], "Informativo"),
    SeverityType.WARNING: (PALETTE["warning"], "Advertencia"),
    SeverityType.DANGER: (PALETTE["danger"], "Peligro"),
})

GRADE_COLORS: Final[Mapping[str, ColorHex]] = MappingProxyType({
    "A": PALETTE["success"], "B": PALETTE["info"], "C": PALETTE["warning"], "D": "#ff7b39", "F": PALETTE["danger"],
})

ICONS: Final[Mapping[str, str]] = MappingProxyType({
    "Salud": "\u25c9", "Limpieza": "\u2726", "Seguridad": "\u26ca",
    "Cuarentena": "\u2297", "Memoria": "\u25a4", "Disco": "\u25f4",
    "Duplicados": "\u29c9", "Navegadores": "\u25d0", "Inicio": "\u23fb",
    "Informe": "\u2263", "Asistente": "\u273b", "Ajustes": "\u2699",
})

GRADIENT_STOPS: Final[Tuple[ColorHex, ...]] = (PALETTE["accent"], PALETTE["accent2"], PALETTE["accent3"])
SCORE_THRESHOLDS: Final[Tuple[StopPoint, ...]] = (
    (90.0, PALETTE["success"]), (80.0, PALETTE["info"]), (65.0, PALETTE["warning"]), (50.0, "#ff7b39")
)
SEVERITY_MAP: Final[Mapping[SeverityType, str]] = MappingProxyType({
    SeverityType.OK: "\u2713", SeverityType.INFO: "\u2139", 
    SeverityType.WARNING: "\u26a0", SeverityType.DANGER: "\u2716"
})

@lru_cache(maxsize=32)
def app_title() -> str: return f"{APP_NAME} v{APP_VERSION}"

@lru_cache(maxsize=64)
def color(name: Optional[str]) -> ColorHex: 
    """Recupera un color de la paleta global usando su clave identificadora."""
    if not isinstance(name, str): return "#808080"
    return PALETTE.get(name, "#808080")

@lru_cache(maxsize=32)
def font_size(name: Optional[str]) -> int: 
    """Recupera el tamaño de fuente para un nivel semántico dado."""
    if not isinstance(name, str): return UI_CONFIG.body_size
    return FONT_SIZES.get(name, UI_CONFIG.body_size)

@lru_cache(maxsize=64)
def icon(section: Optional[str]) -> str: 
    """Recupera el glifo unicode asociado a una sección de la aplicación."""
    if not isinstance(section, str): return "\u2022"
    return ICONS.get(section, "\u2022")

@lru_cache(maxsize=64)
def tab_label(section: Optional[str]) -> str: return f"{icon(section)}  {section}" if section else "\u2022  Desconocido"

def _parse_severity(severity: Optional[str]) -> Optional[SeverityType]:
    """Conversión segura de string externo a enumeración interna SeverityType."""
    if not isinstance(severity, str) or not severity: return None
    try: return SeverityType(severity.strip().lower())
    except (ValueError, AttributeError): return None

@lru_cache(maxsize=16)
def _get_severity_style(severity_key: Optional[SeverityType]) -> SeverityStyle:
    return SEVERITY_STYLES.get(severity_key, (PALETTE["text_muted"], "Desconocido"))

def severity_color(severity: Optional[str]) -> ColorHex: return _get_severity_style(_parse_severity(severity))[0]
def severity_label(severity: Optional[str]) -> str: return _get_severity_style(_parse_severity(severity))[1]
def severity_icon(severity: Optional[str]) -> str: return SEVERITY_MAP.get(_parse_severity(severity), "\u2022")
def grade_color(grade: Optional[str]) -> ColorHex: 
    if not grade or not isinstance(grade, str): return PALETTE["text_muted"]
    return GRADE_COLORS.get(grade[0].upper(), PALETTE["text_muted"])

@lru_cache(maxsize=128)
def score_color(score: Union[float, int, None]) -> ColorHex:
    """Selecciona el color del indicador según el umbral de salud superado."""
    if score is None: return PALETTE["text_muted"]
    try:
        valor = float(score)
        if not math.isfinite(valor) or not (0.0 <= valor <= 100.0): return PALETTE["text_muted"]
        for limit, color_val in SCORE_THRESHOLDS:
            if valor >= limit: return color_val
        return PALETTE["danger"]
    except (TypeError, ValueError): return PALETTE["text_muted"]

@lru_cache(maxsize=128)
def bar(percent: Union[float, int, None], width: int = 24, filled: str = "\u2588", empty: str = "\u2591") -> str:
    """Genera un string representativo de una barra de progreso de texto."""
    try:
        ancho = max(1, int(width))
        valor = float(percent) if percent is not None else 0.0
        if not math.isfinite(valor): return empty * ancho
        llenos = int(round(max(0.0, min(100.0, valor)) / 100 * ancho))
        return (filled * llenos) + (empty * (ancho - llenos))
    except (TypeError, ValueError): return empty * ancho

@lru_cache(maxsize=512)
def _hex_to_rgb(value: ColorHex) -> RGBTuple:
    """Convierte un color hexadecimal a una tupla de componentes RGB."""
    if not isinstance(value, str) or len(value) != 7 or not value.startswith("#"):
        return (0, 0, 0)
    try:
        return (int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16))
    except (ValueError, TypeError):
        return (0, 0, 0)

@lru_cache(maxsize=512)
def _rgb_to_hex(rgb: RGBTuple) -> ColorHex:
    """Convierte una tupla de componentes RGB a su representación hexadecimal."""
    try:
        vals = [max(0, min(255, int(round(float(v))))) for v in rgb]
        return f"#{vals[0]:02x}{vals[1]:02x}{vals[2]:02x}"
    except (ValueError, TypeError, OverflowError):
        return "#000000"

@lru_cache(maxsize=256)
def blend(start: ColorHex, end: ColorHex, ratio: float) -> ColorHex:
    """Interpola linealmente entre dos colores usando un ratio [0.0, 1.0]."""
    try:
        r1, g1, b1 = _hex_to_rgb(start)
        r2, g2, b2 = _hex_to_rgb(end)
        ratio_clamped = max(0.0, min(1.0, float(ratio) if math.isfinite(ratio) else 0.0))
        return _rgb_to_hex((
            r1 + (r2 - r1) * ratio_clamped, 
            g1 + (g2 - g1) * ratio_clamped, 
            b1 + (b2 - b1) * ratio_clamped
        ))
    except (TypeError, ValueError):
        return start

@lru_cache(maxsize=128)
def gradient_colors(steps: int, stops: Tuple[ColorHex, ...] = GRADIENT_STOPS) -> Tuple[ColorHex, ...]:
    """Calcula una secuencia de colores interpolados para formar un gradiente."""
    try:
        n = max(1, int(steps))
        n_stops = len(stops)
        if n_stops < 2: return (stops[0],) * n
        rgb_stops = [_hex_to_rgb(s) for s in stops]
        seg = n_stops - 1
        
        def get_color(i: int) -> ColorHex:
            pos = (i * seg) / (n - 1) if n > 1 else 0
            idx = min(int(pos), seg - 1)
            progress = pos - idx
            s_rgb, e_rgb = rgb_stops[idx], rgb_stops[idx + 1]
            return _rgb_to_hex((
                s_rgb[0] + (e_rgb[0] - s_rgb[0]) * progress, 
                s_rgb[1] + (e_rgb[1] - s_rgb[1]) * progress, 
                s_rgb[2] + (e_rgb[2] - s_rgb[2]) * progress
            ))
        return tuple(get_color(i) for i in range(n))
    except (TypeError, ValueError, IndexError, ZeroDivisionError):
        return (stops[0],) * steps

@lru_cache(maxsize=128)
def get_gradient_segments(steps: int, stops: Tuple[ColorHex, ...] = GRADIENT_STOPS) -> Tuple[ColorSegment, ...]:
    """Segmenta un gradiente para optimizar el dibujo en canvas mediante primitivas contiguas."""
    colors = gradient_colors(steps, stops)
    if not colors: return ()
    segments = []
    start = 0
    current = colors[0]
    for i in range(1, len(colors)):
        if colors[i] != current:
            segments.append(ColorSegment(current, start, i, 0.0))
            start, current = i, colors[i]
    segments.append(ColorSegment(current, start, len(colors), 0.0))
    return tuple(segments)

@lru_cache(maxsize=64)
def _get_scaled_poly(scale: float) -> CoordinateSequence:
    """Retorna los vértices del escudo escalados según el factor proporcionado."""
    if not (math.isfinite(scale) and scale > 0): return ()
    return tuple(v * scale for v in GEOM.base_outline)

@lru_cache(maxsize=256)
def _get_translated_poly(scale: float, x: float, y: float) -> CoordinateSequence:
    """Escala y traslada los vértices del polígono base a una posición absoluta."""
    base = _get_scaled_poly(scale)
    if not base or not math.isfinite(x) or not math.isfinite(y): return ()
    return tuple(v + (x if i % 2 == 0 else y) for i, v in enumerate(base))

@lru_cache(maxsize=16)
def logo_svg(size: int = DEFAULT_SVG_SIZE) -> str:
    """Genera un archivo SVG completo representativo del logo."""
    s = max(16, min(1024, int(size)))
    return _SVG_TEMPLATE_BASE.format(s=s, stops=_SVG_GRADIENT_STOPS)

def save_logo_svg(destination: Union[str, Path, None], size: int = DEFAULT_SVG_SIZE) -> Optional[Path]:
    """Guarda una representación SVG del logo en el sistema de archivos con validación."""
    if destination is None: return None
    try:
        target = Path(destination).resolve()
        # Validación de seguridad defensiva: no permitir tocar rutas protegidas
        if not is_safe_to_modify(target): return None
        target_dir = target.parent.resolve()
        if not target_dir.exists():
            target_dir.mkdir(parents=True, exist_ok=True)
        # Verificación explícita de seguridad antes de la operación de escritura
        ensure_safe_to_modify(target)
        target.write_text(logo_svg(size), encoding="utf-8")
        return target
    except (OSError, PermissionError, ValueError, TypeError):
        return None

_ASCII_LOGO: Final[str] = (
    "   ___  __  __ ___ ___   _\n"
    "  / _ \\|  \\/  | __/ __| /_\\\n"
    " | (_) | |\\/| | _|| (_ // _ \\\n"
    "  \\___/|_|  |_|___\\___/_/ \\_\\\n"
    "      Limpieza Total Omega\n"
)

def logo_ascii() -> str: return _ASCII_LOGO

@lru_cache(maxsize=16)
def _get_stripe_params(scale: float, n: int) -> Tuple[StripeParams, ...]:
    """Calcula el grosor y posición de las bandas decorativas del escudo con decaimiento no lineal."""
    if not math.isfinite(scale) or scale <= 0 or n < 1: return ()
    total_thick = GEOM.stripe_thickness_scale * scale
    step = total_thick / n
    params: List[StripeParams] = []
    
    for i in range(n):
        rel_pos = i / (n - 1) if n > 1 else 0.0
        # El grosor decae orgánicamente después de pasar la mitad de la sección
        decay = 1.0 - ((rel_pos - 0.55) * 1.9) if rel_pos >= 0.55 else 1.0
        thickness = float(max(0.1, total_thick * decay))
        y_start = float(i * step)
        y_end = float((i + 1) * step)
        params.append((thickness, y_start, y_end))
        
    return tuple(params)

def _draw_shield_glow(canvas: CanvasElement, x: float, y: float, scale: float) -> None:
    """Renderiza el efecto visual de resplandor (glow) tras el escudo central."""
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (x, y, scale)): return
    try:
        radius = GEOM.glow_offset * scale
        canvas.create_oval(
            x + (GEOM.center_x * scale) - radius, y + (GEOM.center_y * scale) - radius,
            x + (GEOM.center_x * scale) + radius, y + (GEOM.center_y * scale) + radius,
            fill=blend(PALETTE["surface"], PALETTE["glow"], 0.15), outline=""
        )
    except (AttributeError, TypeError): pass

def _draw_shield_stripes(canvas: CanvasElement, x: float, y: float, scale: float) -> None:
    """Renderiza las bandas verticales decorativas sobre la superficie del escudo."""
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (x, y, scale)): return
    try:
        n = max(6, int(GEOM.stripe_count_factor * scale))
        params = _get_stripe_params(scale, n)
        if not params: return
        base_y, center_x = y + GEOM.base_y_offset * scale, x + GEOM.center_x * scale
        # Pre-caché de segmentos para evitar re-cálculos costosos dentro del bucle
        segments = get_gradient_segments(n)
        for seg in segments:
            y_start = base_y + params[seg.start_index][1]
            y_end = base_y + params[seg.end_index - 1][2]
            # Cálculo eficiente promedio usando slicing
            thickness_sum = sum(p[0] for p in params[seg.start_index:seg.end_index])
            avg_thick = thickness_sum / (seg.end_index - seg.start_index)
            canvas.create_rectangle(center_x - avg_thick, y_start, center_x + avg_thick, y_end, fill=seg.hex_color, outline="")
    except (AttributeError, TypeError, ZeroDivisionError): pass

def _draw_shield_icon_decorations(canvas: CanvasElement, x: float, y: float, scale: float) -> None:
    """Renderiza detalles iconográficos (línea, triángulo, símbolo Omega) sobre el escudo."""
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (x, y, scale)): return
    try:
        p_back, ts = PALETTE["background"], max(8, int(UI_CONFIG.header_size * scale))
        canvas.create_line(x + GEOM.line_x1 * scale, y + GEOM.line_y1 * scale, x + GEOM.line_x2 * scale, y + GEOM.line_y2 * scale, fill=p_back, width=max(2, int(GEOM.stroke_width * scale)), capstyle="round")
        canvas.create_polygon(x + GEOM.line_x2 * scale, y + GEOM.line_y2 * scale, x + GEOM.tri_x3 * scale, y + GEOM.tri_y3 * scale, x + GEOM.tri_x4 * scale, y + GEOM.tri_y4 * scale, fill=p_back, outline="")
        canvas.create_text(x + GEOM.center_x * scale, y + (GEOM.center_y + 40) * scale, text="\u03a9", fill=p_back, font=(UI_CONFIG.font_family, ts, UI_CONFIG.bold_weight), anchor="center")
    except (AttributeError, TypeError): pass

def draw_logo(canvas: CanvasElement, size: float = 56.0, canvas_x: float = 0.0, canvas_y: float = 0.0) -> None:
    """
    Dibuja el escudo institucional en un Canvas, aplicando escalado dinámico.
    'size' define el ancho total en píxeles.
    """
    if canvas is None or not all(isinstance(v, (int, float)) for v in (size, canvas_x, canvas_y)): return
    try:
        s_val, x_off, y_off = float(size), float(canvas_x), float(canvas_y)
        if not all(math.isfinite(v) for v in (s_val, x_off, y_off)): return
        scale = max(MIN_SCALE_FACTOR, min(MAX_SCALE_FACTOR, s_val / GEOM.width))
        poly = _get_translated_poly(scale, x_off, y_off)
        if not poly or len(poly) < 6: return
        _draw_shield_glow(canvas, x_off, y_off, scale)
        canvas.create_polygon(*poly, fill=GRADIENT_STOPS[1], outline="")
        _draw_shield_stripes(canvas, x_off, y_off, scale)
        _draw_shield_icon_decorations(canvas, x_off, y_off, scale)
    except (AttributeError, TypeError, ValueError, ZeroDivisionError): pass

def draw_gradient_bar(canvas: CanvasElement, width: int, height: int = 3, canvas_x: float = 0.0, canvas_y: float = 0.0, stops: Tuple[ColorHex, ...] = GRADIENT_STOPS) -> None:
    """Dibuja una barra degradada en el canvas, optimizada mediante el uso de segmentos contiguos."""
    if canvas is None or not isinstance(width, int) or width < 1 or not all(isinstance(v, (int, float)) for v in (height, canvas_x, canvas_y)): return
    try:
        x_start, y_start = float(canvas_x), float(canvas_y)
        h = float(height)
        if not all(math.isfinite(v) for v in (x_start, y_start, h)): return
        # Cache implícito de get_gradient_segments
        segments = get_gradient_segments(width, stops)
        w_int = max(1, int(h))
        for segment in segments:
            canvas.create_line(x_start + segment.start_index, y_start, x_start + segment.end_index, y_start, fill=segment.hex_color, width=w_int)
    except (AttributeError, TypeError): pass

def draw_ring(canvas: CanvasElement, percent: Union[float, int, None], size: int = 150, canvas_x: float = 0.0, canvas_y: float = 0.0, thickness: int = 14, track: Optional[ColorHex] = None, fill: Optional[ColorHex] = None) -> None:
    """Dibuja un anillo de progreso circular para métricas de salud."""
    if canvas is None or percent is None: return
    try:
        val = max(0.0, min(100.0, float(percent)))
        d, t = max(20, min(2048, int(size))), max(1, int(thickness))
        x_val, y_val = float(canvas_x), float(canvas_y)
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (x_val, y_val, val)): return
        pad = t / 2.0
        bb = (x_val + pad, y_val + pad, x_val + d - pad, y_val + d - pad)
        canvas.create_arc(*bb, start=0.0, extent=359.9, style="arc", outline=track or PALETTE["surface_alt"], width=t)
        if val > 0: canvas.create_arc(*bb, start=90.0, extent=-(val / 100.0 * 359.9), style="arc", outline=fill or score_color(val), width=t)
    except (AttributeError, TypeError, ValueError): pass
