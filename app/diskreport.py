"""
diskreport.py — análisis de uso de disco.

SOLO LECTURA: mide y reporta, nunca borra ni mueve. Sirve para responder
"¿en qué se me fue el espacio?" antes de decidir qué limpiar.

Incluye:
  - Espacio libre/usado por unidad.
  - Los archivos más grandes.
  - Uso agrupado por extensión (qué tipo de archivo ocupa más).
  - Las subcarpetas más pesadas.

Todas las funciones que recorren disco saltean carpetas de sistema usando
`safety.is_protected_path`, así un análisis de "tecla unidad C:" no se
mete en Windows ni en Program Files.
"""

from __future__ import annotations
import os
import shutil
import heapq
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Generator, Iterable, Dict, List, Tuple, Optional, Union, NamedTuple, TypeAlias, Any, Final

from safety import is_protected_path, is_safe_to_modify

__all__ = [
    "FileEntry",
    "ExtensionUsage",
    "FolderUsage",
    "DriveUsage",
    "format_size",
    "drive_usage",
    "all_drives_usage",
    "walk_files",
    "largest_files",
    "usage_by_extension",
    "largest_folders",
    "total_size",
    "summarize",
]

MB_SIZE: Final[int] = 1024 * 1024
REPARSE_POINT_ATTRIBUTE: Final[int] = 0x400
SUSPICIOUS_CHARS: Final[tuple[str, ...]] = ('\u202E', '\u202D', '\u200E', '\u200F', '\0')
RESERVED_NAMES: Final[tuple[str, ...]] = (
    'CON', 'PRN', 'AUX', 'NUL', 'COM1', 'COM2', 'COM3', 'COM4', 'COM5', 
    'COM6', 'COM7', 'COM8', 'COM9', 'LPT1', 'LPT2', 'LPT3', 'LPT4', 'LPT5', 
    'LPT6', 'LPT7', 'LPT8', 'LPT9'
)

Inode: TypeAlias = tuple[int, int]
FileRecord: TypeAlias = tuple[int, Path]

def _bytes_to_mb(size_bytes: int | float | None) -> float:
    """Convierte bytes a Megabytes con redondeo de 2 decimales para reportes de interfaz."""
    if not isinstance(size_bytes, (int, float)) or size_bytes < 0:
        return 0.0
    try:
        return round(float(size_bytes) / MB_SIZE, 2)
    except (ValueError, TypeError, ZeroDivisionError):
        return 0.0


def _safe_stat(path: Union[str, Path]) -> Optional[os.stat_result]:
    """
    Obtiene metadatos (lstat) validando seguridad de acceso mediante los guards de safety.
    
    Args:
        path: La ruta a inspeccionar.
        
    Returns:
        os.stat_result si la ruta es accesible y segura, None en caso contrario.
    """
    if path is None:
        return None
    try:
        p = Path(path).resolve(strict=False)
        if not p.exists() or not is_safe_to_modify(p) or is_protected_path(p):
            return None
        return p.lstat()
    except (OSError, PermissionError, FileNotFoundError, TypeError, RuntimeError):
        return None


def _is_reparse_point(entry: os.DirEntry) -> bool:
    """
    Verifica si una entrada es un punto de reanálisis (junction/symlink).
    Evita recursiones infinitas en estructuras de directorios complejas.
    """
    if os.name != 'nt':
        return False
    try:
        return bool(entry.stat(follow_symlinks=False).st_file_attributes & REPARSE_POINT_ATTRIBUTE)
    except (OSError, PermissionError, AttributeError):
        return False


def _get_extension(name: str) -> str:
    """Extrae y normaliza la extensión de un archivo, devolviendo marcador por defecto."""
    idx = name.rfind('.')
    if 0 < idx < len(name) - 1:
        return name[idx:].lower()
    return "(sin extensión)"


class ExtStats:
    """Acumulador para métricas de tamaño y conteo agrupadas por extensión."""
    __slots__ = ('total_bytes', 'count')
    
    def __init__(self) -> None:
        self.total_bytes: int = 0
        self.count: int = 0

    def add(self, size: int) -> None:
        """Suma el tamaño del archivo y actualiza el contador de apariciones."""
        if isinstance(size, int) and size >= 0:
            self.total_bytes += size
            self.count += 1


class GlobalStats:
    """Centraliza las estadísticas acumuladas durante una pasada completa de escaneo."""
    def __init__(self) -> None:
        self.total_bytes: int = 0
        self.total_files: int = 0
        self.ext_stats: Dict[str, ExtStats] = defaultdict(ExtStats)

    def register_file(self, size: int, ext: str) -> None:
        """Registra un archivo procesado actualizando totales globales y por extensión."""
        if isinstance(size, int) and size >= 0:
            self.total_bytes += size
            self.total_files += 1
            self.ext_stats[ext].add(size)


class FolderMetrics:
    """Métricas acumuladas para el cálculo de peso total en directorios específicos."""
    __slots__ = ('size', 'file_count')
    
    def __init__(self) -> None:
        self.size: int = 0
        self.file_count: int = 0

    def add(self, size: int) -> None:
        """Agrega el tamaño de un archivo encontrado dentro de la carpeta."""
        if isinstance(size, int) and size >= 0:
            self.size += size
            self.file_count += 1

    @property
    def size_mb(self) -> float:
        """Devuelve el tamaño acumulado convertido a Megabytes."""
        return _bytes_to_mb(self.size)


class SummaryData(NamedTuple):
    """Estructura inmutable que encapsula los resultados finales de un escaneo."""
    total_bytes: int
    total_files: int
    ext_stats: Dict[str, ExtStats]
    top_files: List[FileRecord]
    folder_stats: Optional[Dict[str, FolderMetrics]] = None


def _validate_limit(limit: Any) -> int:
    """Normaliza el límite de resultados para evitar valores negativos o tipos inválidos."""
    try:
        if limit is None: return 0
        return max(0, int(limit))
    except (ValueError, TypeError):
        return 0


def _is_unc_path(p: Path) -> bool:
    """Verifica si la ruta corresponde a un recurso de red (UNC)."""
    try:
        return str(p).startswith(os.sep * 2)
    except Exception:
        return True


def _validate_root(directory: Union[str, os.PathLike, None]) -> Optional[Path]:
    """Valida la ruta de inicio para asegurar que sea un directorio local seguro."""
    if not directory:
        return None
    try:
        target = Path(directory).resolve(strict=False)
        if not target.exists() or not target.is_dir():
            return None
        if _is_unc_path(target):
            return None
        if not is_safe_to_modify(target) or is_protected_path(target):
            return None
        return target
    except (OSError, RuntimeError, PermissionError, TypeError, ValueError):
        return None


def _is_invalid_path_name(name: str | None) -> bool:
    """Filtra nombres de archivos potencialmente peligrosos o reservados por el sistema."""
    if not isinstance(name, str) or not name or len(name) > 255:
        return True
    try:
        base_name = name.split('.')[0].upper()
        if base_name in RESERVED_NAMES:
            return True
        if any(ord(c) < 32 or c in '<>:"|?*' for c in name):
            return True
        return any(c in name for c in SUSPICIOUS_CHARS)
    except Exception:
        return True
            
def _get_local_windows_drives() -> List[str]:
    """Enumera unidades lógicas montadas en Windows."""
    import string
    try:
        return [f"{letter}:\\" for letter in string.ascii_uppercase if os.path.exists(f"{letter}:\\")]
    except OSError:
        return []


@dataclass(frozen=True)
class FileEntry:
    path: Path
    size_bytes: int

    @property
    def size_mb(self) -> float:
        return _bytes_to_mb(self.size_bytes)


@dataclass(frozen=True)
class ExtensionUsage:
    extension: str
    size_bytes: int
    count: int

    @property
    def size_mb(self) -> float:
        return _bytes_to_mb(self.size_bytes)


@dataclass(frozen=True)
class FolderUsage:
    path: Path
    size_bytes: int
    file_count: int

    @property
    def size_mb(self) -> float:
        return _bytes_to_mb(self.size_bytes)


@dataclass(frozen=True)
class DriveUsage:
    mount: str
    total: int
    used: int
    free: int

    @property
    def used_percent(self) -> float:
        """Porcentaje de uso actual del disco."""
        return round(self.used / self.total * 100, 1) if self.total > 0 else 0.0

    @property
    def is_almost_full(self) -> bool:
        """Retorna True si el espacio libre es menor al 10% del total."""
        return self.total > 0 and (self.free / self.total) < 0.10


def format_size(num: Union[int, float, None]) -> str:
    """Convierte bytes a un formato legible por humanos (ej: 1.5 GB)."""
    if not isinstance(num, (int, float)) or num < 0:
        return "0 B"
    try:
        value = float(num)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if value < 1024 or unit == "TB":
                decimals = 0 if unit == "B" else 1
                return f"{value:.{decimals}f} {unit}"
            value /= 1024
        return f"{value:.1f} TB"
    except (ValueError, TypeError, OverflowError):
        return "0 B"


def drive_usage(mount: Union[str, os.PathLike, None]) -> Optional[DriveUsage]:
    """Obtiene el estado de uso de una unidad de almacenamiento específica."""
    try:
        if not mount: return None
        p = Path(mount).absolute()
        if _is_unc_path(p) or not is_safe_to_modify(p) or is_protected_path(p):
            return None
        usage = shutil.disk_usage(p)
        return DriveUsage(str(p), usage.total, usage.used, usage.free)
    except (OSError, ValueError, TypeError, PermissionError):
        return None


def all_drives_usage(mounts: Optional[Iterable[str]] = None) -> List[DriveUsage]:
    """Obtiene el estado de todas las unidades locales (o una lista específica)."""
    targets = mounts if mounts is not None else (_get_local_windows_drives() if os.name == "nt" else ["/"])
    return [d for m in targets if (d := drive_usage(m)) is not None]


def walk_files(directory: Union[str, os.PathLike, None], skip_protected: bool = True) -> Generator[Tuple[Path, int], None, None]:
    """
    Iterador recursivo seguro por el sistema de archivos.
    Utiliza un conjunto de inodos visitados para evitar ciclos de symlinks.
    """
    root_path = _validate_root(directory)
    if root_path is None: return
    
    root_str = str(root_path)
    visited_inodes: set[Inode] = set()
    stack: List[str] = [root_str]
    
    try:
        st = root_path.lstat()
        visited_inodes.add((st.st_dev, st.st_ino))
    except (OSError, PermissionError): return
    
    while stack:
        current_dir = stack.pop()
        try:
            with os.scandir(current_dir) as iterator:
                for entry in iterator:
                    if _is_invalid_path_name(entry.name):
                        continue
                    
                    try:
                        entry_path = Path(entry.path)
                    except (ValueError, TypeError):
                        continue

                    if skip_protected and (not is_safe_to_modify(entry_path) or is_protected_path(entry_path)):
                        continue
                    
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not _is_reparse_point(entry):
                                st = entry.stat(follow_symlinks=False)
                                inode: Inode = (st.st_dev, st.st_ino)
                                if inode not in visited_inodes:
                                    visited_inodes.add(inode)
                                    stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            if st.st_size >= 0:
                                yield entry_path, st.st_size
                    except (OSError, PermissionError):
                        continue
        except (PermissionError, OSError):
            continue


def _to_file_entry_list(records: Iterable[FileRecord]) -> List[FileEntry]:
    """Convierte tuplas de registro de archivos a objetos FileEntry ordenados."""
    try:
        return [FileEntry(p, s) for s, p in sorted(records, key=lambda x: x[0], reverse=True)]
    except (TypeError, ValueError):
        return []


def largest_files(directory: Union[str, os.PathLike, None], limit: int = 20, skip_protected: bool = True) -> List[FileEntry]:
    """Retorna los N archivos más grandes encontrados bajo el directorio dado."""
    root = _validate_root(directory)
    if root is None: return []
    data = _collect_summary_data(root, skip_protected, limit=_validate_limit(limit))
    return _to_file_entry_list(data.top_files)


def usage_by_extension(directory: Union[str, os.PathLike, None], limit: int = 15, skip_protected: bool = True) -> List[ExtensionUsage]:
    """Calcula la distribución de espacio utilizado según la extensión de archivo."""
    root = _validate_root(directory)
    if root is None: return []
    data = _collect_summary_data(root, skip_protected, limit=0)
    usage_list = [ExtensionUsage(ext, s.total_bytes, s.count) for ext, s in data.ext_stats.items()]
    return heapq.nlargest(_validate_limit(limit), usage_list, key=lambda u: u.size_bytes)


def largest_folders(directory: Union[str, os.PathLike, None], limit: int = 10, skip_protected: bool = True) -> List[FolderUsage]:
    """Retorna las N subcarpetas más pesadas del nivel raíz especificado."""
    root = _validate_root(directory)
    if root is None: return []
    
    data = _collect_summary_data(root, skip_protected, limit=0, track_folders=True)
    if not data.folder_stats: return []
    
    results = [FolderUsage(Path(p), m.size, m.file_count) for p, m in data.folder_stats.items()]
    return heapq.nlargest(_validate_limit(limit), results, key=lambda f: f.size_bytes)


def total_size(directory: Union[str, os.PathLike, None], skip_protected: bool = True) -> Tuple[int, int]:
    """Calcula el tamaño total en bytes y el conteo de archivos de un directorio."""
    root = _validate_root(directory)
    if root is None: return (0, 0)
    data = _collect_summary_data(root, skip_protected, limit=0)
    return (data.total_bytes, data.total_files)


def _collect_summary_data(directory: Path, skip_protected: bool, limit: int = 0, track_folders: bool = False) -> SummaryData:
    """
    Motor centralizado de recolección: realiza una única pasada por el árbol de archivos.
    
    Coordina tres tareas principales:
    1. Agregación de estadísticas globales (bytes totales y conteo).
    2. Clasificación de archivos por extensión para histogramas.
    3. (Opcional) Registro de peso por carpeta de nivel raíz (primer subdirectorio).
    
    Utiliza un heap para mantener de forma eficiente los 'top archivos' más grandes.
    """
    stats: GlobalStats = GlobalStats()
    top_heap: List[FileRecord] = []
    folder_stats: Optional[Dict[str, FolderMetrics]] = defaultdict(FolderMetrics) if track_folders else None
    
    for path, size in walk_files(directory, skip_protected):
        stats.register_file(size, _get_extension(path.name))
        
        # Mantenimiento del heap de archivos más pesados
        if limit > 0:
            if len(top_heap) < limit:
                heapq.heappush(top_heap, (size, path))
            elif top_heap and size > top_heap[0][0]:
                heapq.heapreplace(top_heap, (size, path))
        
        # Agrupación por subcarpeta principal
        if track_folders and folder_stats is not None:
            try:
                # Determina la carpeta de primer nivel respecto al directorio escaneado
                rel_path = path.relative_to(directory).parts[0]
                folder_stats[str(directory / rel_path)].add(size)
            except (ValueError, IndexError):
                continue
                
    return SummaryData(stats.total_bytes, stats.total_files, stats.ext_stats, top_heap, folder_stats)


def summarize(directory: Union[str, os.PathLike, None], skip_protected: bool = True) -> List[str]:
    """Genera un reporte de texto legible con los resultados más relevantes del análisis."""
    root = _validate_root(directory)
    if root is None: return ["Error: Ruta raíz inaccesible o no válida."]
    
    data = _collect_summary_data(root, skip_protected, limit=20)
    if data.total_files == 0: return ["Aviso: No se encontraron archivos procesables."]
    
    lines = [f"Carpeta: {root}", f"Total: {format_size(data.total_bytes)} ({data.total_files} archivos)", "", "Por tipo:"]
    for ext, stats in heapq.nlargest(8, data.ext_stats.items(), key=lambda x: x[1].total_bytes):
        lines.append(f"  {ext:<18} {format_size(stats.total_bytes):>10}  ({stats.count} archivos)")
    
    if data.top_files:
        lines.extend(["", "Mayores archivos:"])
        for entry in _to_file_entry_list(data.top_files):
            lines.append(f"  {format_size(entry.size_bytes):>10}  {str(entry.path)}")
    return lines
