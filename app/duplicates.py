"""
duplicates.py — detección de archivos duplicados.

SOLO LECTURA: este módulo encuentra y agrupa duplicados, y sugiere cuál
conservar, pero **nunca borra ni mueve nada**.

Estrategia en tres pasos para detección de duplicados:
| Paso | Técnica | Propósito | Complejidad |
| :--- | :--- | :--- | :--- |
| 1 | Tamaño (stat) | Descarta archivos únicos rápidamente. | O(N) |
| 2 | Hash Parcial | Filtra falsos positivos (64KB iniciales). | O(M) |
| 3 | Hash Completo | Confirmación final mediante SHA256. | O(K) |

REGLA DE ORO: Toda operación de acceso a disco debe pasar por `is_safe_to_modify`
o `is_protected_path` para garantizar que no se interactúe con zonas críticas.
"""

from __future__ import annotations
import hashlib
import os
import ctypes
import logging
from collections import defaultdict, deque
from collections.abc import Sequence, Iterable, Callable
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import Dict, List, Optional, Union, TypeAlias, Tuple, Set

from safety import is_protected_path, is_safe_to_modify

PathLike: TypeAlias = Union[str, Path]
InodeMap: TypeAlias = Set[Tuple[int, int]]

__all__ = [
    "DuplicateGroup",
    "PARTIAL_READ_BYTES",
    "hash_file",
    "partial_hash",
    "group_by_size",
    "find_duplicates",
    "reclaimable_bytes",
    "suggest_keeper",
    "format_group",
]

PARTIAL_READ_BYTES: int = 64 * 1024
logger = logging.getLogger(__name__)

class HashStrategy(Enum):
    COMPLETE = auto()
    CASCADE = auto()

class Win32Attributes:
    REPARSE_POINT: int = 0x400  
    HIDDEN: int = 0x2          
    SYSTEM: int = 0x4          

MAX_RECURSION_DEPTH: int = 100
MAX_PATH_LENGTH: int = 260

_partial_cache: Dict[Path, str] = {}
_full_hash_cache: Dict[Path, str] = {}

def is_junction(path: Path) -> bool:
    """Verifica si la ruta es un punto de unión de NTFS (reparse point) usando la API de Windows."""
    if not isinstance(path, Path): return False
    with suppress(AttributeError, OSError, RuntimeError):
        attrs: int = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        return bool(attrs != -1 and (attrs & Win32Attributes.REPARSE_POINT))
    return False

def is_system_or_hidden(path: Path) -> bool:
    """Verifica si la ruta tiene los atributos de sistema o archivo oculto configurados."""
    if not isinstance(path, Path): return False
    try:
        attrs: int = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        return bool(attrs != -1 and (attrs & (Win32Attributes.HIDDEN | Win32Attributes.SYSTEM)))
    except (AttributeError, OSError, RuntimeError):
        return False

def is_file_locked(path: Path) -> bool:
    """
    Determina si un archivo está en uso exclusivo intentando abrirlo en modo lectura.
    Retorna True si el acceso es denegado o el archivo no existe.
    """
    if not isinstance(path, Path): return True
    try:
        with open(path, 'rb'):
            return False
    except (PermissionError, OSError, IOError):
        return True

def _get_file_inode(stat_result: Optional[os.stat_result], path: Path) -> Tuple[int, int]:
    """Extrae una tupla (dispositivo, inodo) única para identificar físicamente un archivo en el FS."""
    if stat_result is None or not isinstance(path, Path):
        return (0, hash(str(path)))
    try:
        dev: int = getattr(stat_result, 'st_dev', 0)
        ino: int = getattr(stat_result, 'st_ino', hash(str(path)))
        return (dev, ino)
    except (AttributeError, TypeError, ValueError):
        return (0, hash(str(path)))

@dataclass
class DuplicateGroup:
    """Representa una colección de archivos idénticos basada en su firma hash."""
    digest: str
    size_bytes: int
    paths: List[Path]

    @property
    def count(self) -> int:
        """Cantidad de archivos que comparten este mismo hash."""
        return len(self.paths)

    @property
    def wasted_bytes(self) -> int:
        """Calcula el espacio total que podría recuperarse conservando solo una instancia."""
        return (self.count - 1) * self.size_bytes if self.count > 1 else 0

def _safe_path_check(path: Path) -> bool:
    """
    Valida la integridad de la ruta aplicando restricciones de seguridad y de sistema.
    Retorna True solo si la ruta es un archivo estándar y seguro para lectura.
    """
    if not isinstance(path, Path): return False
    try:
        if not path.exists(): return False
        
        is_too_long: bool = len(str(path)) >= MAX_PATH_LENGTH
        has_null: bool = "\0" in str(path)
        
        # Validación defensiva: prevenir seguimiento de symlinks fuera de alcance esperado
        if is_too_long or has_null or not path.is_absolute() or path.is_symlink():
            return False

        return is_safe_to_modify(path) and not is_protected_path(path) and not is_junction(path)
    except (OSError, PermissionError):
        return False

def _is_valid_candidate(path: Path) -> bool:
    """Filtra archivos ocultos, de sistema o rutas restringidas antes de procesar."""
    return isinstance(path, Path) and not is_system_or_hidden(path) and _safe_path_check(path)

def hash_file(path: Path, chunk_size: int = 1024 * 1024) -> Optional[str]:
    """
    Calcula el SHA256 completo mediante streaming. 
    Retorna None si el archivo es inaccesible, está bloqueado o es inseguro.
    """
    if not isinstance(path, Path) or path in _full_hash_cache: return _full_hash_cache.get(path)
    if not _is_valid_candidate(path) or is_file_locked(path): return None
    
    try:
        hasher = hashlib.sha256()
        with open(path, "rb") as f:
            while chunk := f.read(chunk_size):
                hasher.update(chunk)
        digest: str = hasher.hexdigest()
        _full_hash_cache[path] = digest
        return digest
    except (OSError, PermissionError, IOError, ValueError):
        return None

def partial_hash(path: Path, read_bytes: int = PARTIAL_READ_BYTES) -> Optional[str]:
    """
    Calcula un hash de los primeros 64KB.
    Utilizado como filtro rápido para descartar no-duplicados (O(M)).
    """
    if not isinstance(path, Path) or path in _partial_cache: return _partial_cache.get(path)
    if not _is_valid_candidate(path) or is_file_locked(path): return None
    
    try:
        with open(path, "rb") as f:
            header: bytes = f.read(read_bytes)
            if not header: return None
            digest_val: str = hashlib.sha256(header).hexdigest()
        _partial_cache[path] = digest_val
        return digest_val
    except (OSError, PermissionError, IOError, ValueError):
        return None

def group_by_size(paths: Iterable[PathLike]) -> Dict[int, List[Path]]:
    """Agrupa rutas por tamaño exacto (Paso 1: Filtro rápido O(N))."""
    groups_by_size: Dict[int, List[Path]] = defaultdict(list)
    if paths is None: return dict(groups_by_size)
    for raw_path in paths:
        if raw_path is None: continue
        try:
            path_obj = Path(raw_path).resolve()
            if _is_valid_candidate(path_obj) and path_obj.is_file():
                st = path_obj.stat()
                if st.st_size > 0:
                    groups_by_size[st.st_size].append(path_obj)
        except (OSError, PermissionError, TypeError, ValueError):
            continue
    return dict(groups_by_size)

def _collect_candidates(directories: Iterable[PathLike], min_size: int) -> Dict[int, List[Path]]:
    """BFS que recolecta archivos candidatos evitando ciclos mediante InodeMap."""
    size_map: Dict[int, List[Path]] = defaultdict(list)
    visited_files: InodeMap = set()
    queue: deque[Tuple[Path, int]] = deque()
    
    if directories is None: return {}
    for d in directories:
        if d is None: continue
        try:
            p = Path(d).resolve()
            if p.is_dir() and not is_protected_path(p) and _safe_path_check(p):
                queue.append((p, 0))
        except (TypeError, ValueError, OSError):
            continue
    
    while queue:
        current_dir, depth = queue.popleft()
        if depth > MAX_RECURSION_DEPTH: continue
            
        try:
            with os.scandir(current_dir) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False):
                        p = Path(entry.path)
                        if _safe_path_check(p):
                            queue.append((p, depth + 1))
                    elif entry.is_file(follow_symlinks=False):
                        try:
                            # Validación previa antes de stat para evitar errores de acceso
                            p = Path(entry.path)
                            if _is_valid_candidate(p):
                                st = p.stat()
                                if st.st_size >= min_size:
                                    inode = _get_file_inode(st, p)
                                    if inode not in visited_files:
                                        visited_files.add(inode)
                                        size_map[st.st_size].append(p)
                        except (OSError, PermissionError):
                            continue
        except (OSError, PermissionError):
            continue
    return {sz: paths for sz, paths in size_map.items() if len(paths) > 1}

def _group_paths_by_hash(paths: Iterable[Path], hash_func: Callable[[Path], Optional[str]]) -> Dict[str, List[Path]]:
    """Aplica una función de hash a las rutas y retorna solo las colisiones encontradas."""
    groups: Dict[str, List[Path]] = defaultdict(list)
    for path in paths:
        if path is not None and (digest := hash_func(path)): 
            groups[digest].append(path)
    return {d: p for d, p in groups.items() if len(p) > 1}

def _process_large_file_subset(paths: List[Path]) -> Dict[str, List[Path]]:
    """
    Refina grupos de archivos grandes mediante cascada:
    1. Agrupa por hash parcial (64KB).
    2. Aplica hash completo (SHA256) solo a las colisiones del paso 1.
    """
    final: Dict[str, List[Path]] = {}
    for subset in _group_paths_by_hash(paths, partial_hash).values():
        final.update(_group_paths_by_hash(subset, hash_file))
    return final

def _decide_hash_strategy_and_process(size: int, paths: List[Path]) -> List[DuplicateGroup]:
    """Elige estrategia según tamaño: directo para pequeños, cascada para grandes."""
    if size <= 0 or not paths: return []
    results: Dict[str, List[Path]] = (
        _group_paths_by_hash(paths, hash_file) 
        if size <= PARTIAL_READ_BYTES 
        else _process_large_file_subset(paths)
    )
    return [DuplicateGroup(d, size, sorted(p)) for d, p in results.items()]

def find_duplicates(directories: Iterable[PathLike], min_size: int = 1024) -> List[DuplicateGroup]:
    """Flujo principal: limpia caché, recolecta candidatos y procesa grupos."""
    if directories is None: return []
    _partial_cache.clear()
    _full_hash_cache.clear()
    size_map: Dict[int, List[Path]] = _collect_candidates(directories, min_size)
    groups: List[DuplicateGroup] = [g for sz, ps in size_map.items() for g in _decide_hash_strategy_and_process(sz, ps)]
    return sorted(groups, key=lambda g: g.wasted_bytes, reverse=True)

def reclaimable_bytes(groups: Sequence[DuplicateGroup]) -> int:
    """Calcula el total de bytes que podrían ser recuperados."""
    if not groups: return 0
    return sum(g.wasted_bytes for g in groups)

def suggest_keeper(group: DuplicateGroup) -> Optional[Path]:
    """Propone el archivo más antiguo como 'keeper' según fecha de modificación (st_mtime)."""
    if not isinstance(group, DuplicateGroup) or not group.paths: return None
    candidates: List[Tuple[float, Path]] = []
    for p in group.paths:
        if not isinstance(p, Path): continue
        try:
            # Validar antes de procesar para evitar excepciones inesperadas
            if _safe_path_check(p):
                candidates.append((p.stat().st_mtime, p))
        except (OSError, PermissionError):
            continue
    return min(candidates, key=lambda x: x[0])[1] if candidates else group.paths[0]

def format_group(group: DuplicateGroup) -> List[str]:
    """Genera una representación visual amigable del grupo de archivos."""
    if not isinstance(group, DuplicateGroup) or not group.paths: return []
    keeper = suggest_keeper(group)
    mb: float = group.size_bytes / 1048576
    wasted: float = group.wasted_bytes / 1048576
    lines: List[str] = [f"{group.count} copias de {mb:.2f} MB (recuperable: {wasted:.2f} MB)"]
    for p in group.paths:
        lines.append(f"   {'[conservar]' if p == keeper else '[duplicado]'} {p}")
    return lines
