"""
memory.py — diagnóstico honesto de memoria RAM.

POR QUÉ ESTE MÓDULO NO ES UN "LIMPIADOR DE RAM"
-----------------------------------------------
Las apps que prometen "liberar RAM" suelen llamar a EmptyWorkingSet sobre
todos los procesos. Eso hace subir el número de "memoria libre", que se ve
lindo, pero **empeora el rendimiento**: Windows tiene que volver a leer del
disco todo lo que acaba de expulsar. En un sistema moderno la RAM ocupada
como caché es lo que hace que las cosas abran rápido; RAM libre de más es
RAM desperdiciada.

Así que este módulo hace lo que sí sirve:
  - Medir el estado real de la memoria (total, disponible, presión).
  - Mostrar qué procesos son los que realmente consumen.
  - Dar un diagnóstico en lenguaje claro.
  - Ofrecer el "trim" del working set solo como acción manual, explicando
    cuándo tiene sentido (casi nunca) y qué costo tiene.

Diseño para que se pueda testear: las funciones que interpretan datos
reciben el texto crudo por parámetro (`parse_*`, `_read_meminfo_text`), así 
 la lógica se prueba en CI sobre Linux sin depender de Windows.
"""

from __future__ import annotations
import os
import subprocess
import math
import ctypes
import time
import heapq
from pathlib import Path
from functools import lru_cache, wraps
from dataclasses import dataclass, field
from typing import (
    List, Tuple, Optional, Dict, TYPE_CHECKING, Final, Set, NewType, 
    NamedTuple, Iterator, Any, Callable, TypeVar, Union
)
from safety import is_protected_path

if TYPE_CHECKING:
    from ctypes import wintypes
else:
    class wintypes:
        HANDLE = ctypes.c_void_p
        DWORD = ctypes.c_ulong
        BOOL = ctypes.c_int
        PDWORD = ctypes.POINTER(ctypes.c_ulong)
        ULONGLONG = ctypes.c_ulonglong

T = TypeVar("T")

# --- TIPOS Y CONSTANTES ---

BytesValue = NewType("BytesValue", int)
MegabytesValue = float

BYTES_IN_MB: Final[int] = 1024 * 1024
MB_DIVISOR: Final[float] = float(BYTES_IN_MB)
BYTE_UNITS: Final[Tuple[str, ...]] = ("B", "KB", "MB", "GB", "TB")

MAX_VALID_PROCESS_MEM_BYTES: Final[int] = 128 * 1024 * BYTES_IN_MB 
MAX_SAFE_INT: Final[int] = 2**63 - 1

INVALID_HANDLE_VALUE: Final[int] = -1
STILL_ACTIVE_EXIT_CODE: Final[int] = 259
SYSTEM_CRITICAL_PIDS: Final[Set[int]] = {0, 4}
FILE_ATTRIBUTE_REPARSE_POINT: Final[int] = 0x400

# --- ESTRUCTURAS WIN32 API ---

class WinAccessMasks:
    """Máscaras de privilegios requeridas para invocar funciones de la Win32 API."""
    QUERY_LIMITED: Final[int] = 0x1000
    QUERY_FULL: Final[int] = 0x0400
    SET_QUOTA: Final[int] = 0x100
    TRIM_REQUIRED: Final[int] = 0x00200000 | SET_QUOTA | QUERY_FULL

class WindowsAPI:
    """Encapsulación de acceso a librerías DLL del sistema (kernel32, psapi)."""
    kernel32: Any = ctypes.windll.kernel32 if os.name == "nt" else None
    psapi: Any = ctypes.windll.psapi if os.name == "nt" else None

class MEMORYSTATUSEX(ctypes.Structure):
    """Layout de memoria global según la estructura Win32."""
    _fields_: List[Tuple[str, Any]] = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", wintypes.ULONGLONG),
        ("ullAvailPhys", wintypes.ULONGLONG),
        ("ullTotalPageFile", wintypes.ULONGLONG),
        ("ullAvailPageFile", wintypes.ULONGLONG),
        ("ullTotalVirtual", wintypes.ULONGLONG),
        ("ullAvailVirtual", wintypes.ULONGLONG),
        ("ullAvailExtendedVirtual", wintypes.ULONGLONG),
    ]

class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    """
    Layout de contadores de memoria de proceso.
    Se utiliza c_size_t para campos de tamaño para asegurar compatibilidad
    entre arquitecturas de 32 y 64 bits.
    """
    _fields_: List[Tuple[str, Any]] = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]

class CacheEntry(NamedTuple):
    """Estructura de caché con timestamp para evitar lecturas recursivas de disco/api."""
    timestamp: float
    data: List[ProcessMemory]

# --- UTILIDADES DE DECORACIÓN Y FORMATO ---

def _handle_api_errors(default: T) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Decorador de seguridad: envuelve llamadas a APIs de SO para evitar excepciones fatales."""
    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> T:
            try:
                return func(*args, **kwargs)
            except (OSError, ctypes.ArgumentError, AttributeError, ValueError, OverflowError, ctypes.WinError):
                return default
        return wrapper
    return decorator

def bytes_to_mb(bytes_val: Union[int, float, None]) -> MegabytesValue:
    """Convierte bytes a MB con validación de tipo y rango para evitar desbordamientos."""
    if not isinstance(bytes_val, (int, float)) or not math.isfinite(bytes_val) or bytes_val < 0:
        return 0.0
    return round(float(bytes_val) / MB_DIVISOR, 1)

def format_bytes(num: Optional[Union[int, float]]) -> str:
    """Formatea bytes a string legible (B, KB, MB, etc) mediante escala logarítmica."""
    if not isinstance(num, (int, float)) or not math.isfinite(num) or num < 0:
        return "0 B"
    value = float(num)
    if value == 0: return "0 B"
    try:
        magnitude = int(math.log(value, 1024))
        idx = min(magnitude, len(BYTE_UNITS) - 1)
        scaled_value = value / (1024 ** idx)
        precision = 0 if idx == 0 else 1
        return f"{scaled_value:.{precision}f} {BYTE_UNITS[idx]}"
    except (ValueError, ZeroDivisionError, OverflowError):
        return "0 B"

# --- MODELOS DE DATOS ---

@dataclass(frozen=True)
class MemorySnapshot:
    """Estado inmutable de la ocupación global de memoria RAM."""
    total: BytesValue
    available: BytesValue
    cached: BytesValue = BytesValue(0)

    @property
    def used(self) -> BytesValue:
        return BytesValue(max(0, self.total - self.available))

    @property
    def used_percent(self) -> float:
        if self.total <= 0: return 0.0
        return round((float(self.used) / float(self.total)) * 100, 1)

    @property
    def available_percent(self) -> float:
        if self.total <= 0: return 0.0
        return round((float(self.available) / float(self.total)) * 100, 1)

@dataclass
class ProcessMemory:
    """Información de consumo de RAM para un proceso específico."""
    name: str
    pid: int
    working_set: BytesValue
    extra: Dict[str, str] = field(default_factory=dict)

    @property
    def working_set_mb(self) -> MegabytesValue:
        return bytes_to_mb(self.working_set)

    def __lt__(self, other: ProcessMemory) -> bool:
        return self.working_set < other.working_set

# --- LÓGICA DE PROCESAMIENTO INTERNO ---

_is_windows: bool = os.name == "nt"
_linux_mem_path: Path = Path("/proc/meminfo")
_EMPTY_SNAPSHOT: MemorySnapshot = MemorySnapshot(BytesValue(0), BytesValue(0))
_CACHE_TOP_PROC: CacheEntry = CacheEntry(0.0, [])

def _safe_int_conversion(value: Any, multiplier: int = 1) -> BytesValue:
    """Sanitiza y escala valores numéricos externos, previniendo inyección de datos malformados."""
    if value is None: return BytesValue(0)
    try:
        if isinstance(value, (int, float)):
            numeric_val = float(value)
        elif isinstance(value, str):
            clean_str = "".join(c for c in value if c.isdigit())
            numeric_val = float(clean_str) if clean_str else 0.0
        else:
            return BytesValue(0)
        if not math.isfinite(numeric_val) or numeric_val < 0: return BytesValue(0)
        scaled = numeric_val * multiplier
        if not math.isfinite(scaled) or scaled > MAX_SAFE_INT: return BytesValue(0)
        return BytesValue(int(scaled))
    except (ValueError, TypeError, OverflowError):
        return BytesValue(0)

@lru_cache(maxsize=4)
def parse_linux_meminfo(meminfo_text: str) -> MemorySnapshot:
    """Extrae métricas desde texto de /proc/meminfo en formato crudo."""
    if not isinstance(meminfo_text, str) or not meminfo_text.strip():
        return _EMPTY_SNAPSHOT
    metrics: Dict[str, BytesValue] = {}
    for line in meminfo_text.splitlines():
        if ":" not in line: continue
        try:
            parts = line.split(":", 1)
            key = parts[0].strip()
            val_str = parts[1].strip().split()
            if key and val_str and val_str[0].isdigit():
                metrics[key] = _safe_int_conversion(val_str[0], 1024)
        except (ValueError, IndexError): continue
    total = metrics.get("MemTotal", BytesValue(0))
    if total <= 0: return _EMPTY_SNAPSHOT
    avail_raw = metrics.get("MemAvailable", metrics.get("MemFree", BytesValue(0)))
    available = BytesValue(max(0, min(total, avail_raw)))
    cached = BytesValue(max(0, metrics.get("Cached", BytesValue(0))))
    return MemorySnapshot(total=total, available=available, cached=cached)

def _is_system_process(pid: int) -> bool:
    return pid in SYSTEM_CRITICAL_PIDS or pid == os.getpid()

def _is_invalid_process_name(name: str) -> bool:
    return not name or any(ord(c) < 32 or ord(c) == 127 for c in name) or len(name) > 256

def _is_valid_process(name: str, pid: int, ws_bytes: int) -> bool:
    return not _is_system_process(pid) and pid > 0 and not _is_invalid_process_name(name) and (0 < ws_bytes < MAX_VALID_PROCESS_MEM_BYTES)

@lru_cache(maxsize=256)
def _is_path_safe(path_str: Optional[str]) -> bool:
    """Verifica si la ruta de un ejecutable es segura para interactuar según reglas de safety.py."""
    if not path_str or not isinstance(path_str, str) or len(path_str) > 1024: 
        return False
    try:
        return not is_protected_path(Path(path_str))
    except (OSError, RuntimeError, TypeError):
        return False

def _extract_process_info(line: str) -> Optional[ProcessMemory]:
    """Parseo individual de una línea de reporte CSV de procesos."""
    if not isinstance(line, str) or not line.strip(): return None
    try:
        parts: List[str] = [p.strip().strip("'\"") for p in line.split(",")]
        if len(parts) < 3: return None
        proc_name = str(parts[0])
        pid_val = int(parts[1]) if parts[1].isdigit() else -1
        ws_val = _safe_int_conversion(parts[2])
        if len(parts) > 3:
            path_str = str(parts[3]).strip()
            if not _is_path_safe(path_str): return None
        if _is_valid_process(proc_name, pid_val, ws_bytes=ws_val):
            return ProcessMemory(proc_name, pid_val, ws_val)
    except (ValueError, TypeError, IndexError): pass
    return None

def parse_windows_process_csv(raw_csv_text: str, limit: int = 10) -> List[ProcessMemory]:
    """Convierte dump CSV en lista de procesos ordenados por consumo de RAM."""
    if not isinstance(raw_csv_text, str) or not raw_csv_text: return []
    lines = raw_csv_text.splitlines()
    if len(lines) < 2: return []
    results = [proc for line in lines[1:] if (proc := _extract_process_info(line))]
    return heapq.nlargest(limit, results)

def _read_windows_snapshot() -> MemorySnapshot:
    """Consulta GlobalMemoryStatusEx de Windows mediante la Win32 API."""
    if WindowsAPI.kernel32 is None or not hasattr(WindowsAPI.kernel32, "GlobalMemoryStatusEx"): 
        return _EMPTY_SNAPSHOT
    mem_status = MEMORYSTATUSEX()
    mem_status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if WindowsAPI.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem_status)) != 0:
        if 0 < mem_status.ullTotalPhys < (1024**5 * 256): 
            return MemorySnapshot(
                total=BytesValue(mem_status.ullTotalPhys), 
                available=BytesValue(mem_status.ullAvailPhys)
            )
    return _EMPTY_SNAPSHOT

@lru_cache(maxsize=1)
def _get_cached_snapshot(timestamp_bucket: int) -> MemorySnapshot:
    """Obtiene snapshot global con caché temporal de 5s para reducir llamadas al SO."""
    if _is_windows: return _read_windows_snapshot()
    try:
        if _linux_mem_path.exists():
            snapshot = parse_linux_meminfo(_linux_mem_path.read_text(encoding="utf-8", errors="ignore"))
            return snapshot if snapshot != _EMPTY_SNAPSHOT else _EMPTY_SNAPSHOT
    except (OSError, PermissionError): pass
    return _EMPTY_SNAPSHOT

def read_snapshot() -> MemorySnapshot:
    """Interfaz pública para obtener estado actual de memoria."""
    return _get_cached_snapshot(int(time.time() / 5))

# --- API DE PROCESOS Y DIAGNÓSTICO ---

@_handle_api_errors(default=None)
def _get_process_handle(pid: int, access_mask: int) -> Optional[wintypes.HANDLE]:
    """Abre un identificador de proceso (Windows) con los privilegios mínimos necesarios."""
    if WindowsAPI.kernel32 is None or not isinstance(pid, int) or pid <= 0 or _is_system_process(pid): 
        return None
    handle_ptr = WindowsAPI.kernel32.OpenProcess(access_mask, False, pid)
    if not handle_ptr or handle_ptr == INVALID_HANDLE_VALUE: return None
    return wintypes.HANDLE(handle_ptr)

def _iter_process_memory() -> Iterator[ProcessMemory]:
    """Enumera procesos activos del sistema, filtrando los críticos y recolectando estadísticas."""
    api_psapi = WindowsAPI.psapi
    api_kernel = WindowsAPI.kernel32
    if api_psapi is None or api_kernel is None: return
    
    max_pids = 1024
    pids_array = (wintypes.DWORD * max_pids)()
    needed = wintypes.DWORD(0)
    
    # Reutilizamos estructuras para no instanciar dentro del loop
    counters = PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
    buf_size = 128
    name_buf = ctypes.create_unicode_buffer(buf_size)
    
    if not api_psapi.EnumProcesses(ctypes.byref(pids_array), ctypes.sizeof(pids_array), ctypes.byref(needed)):
        return
    
    count = min(needed.value // ctypes.sizeof(wintypes.DWORD), max_pids)
    
    for i in range(count):
        pid = int(pids_array[i])
        if _is_system_process(pid): continue
        
        proc_handle = _get_process_handle(pid, WinAccessMasks.QUERY_FULL)
        if not proc_handle: continue
        
        try:
            if api_psapi.GetProcessMemoryInfo(proc_handle, ctypes.byref(counters), counters.cb):
                ws_size = counters.WorkingSetSize
                if 0 < ws_size < MAX_VALID_PROCESS_MEM_BYTES:
                    # Validamos retorno de nombre; GetModuleBaseNameW devuelve 0 en fallo
                    if api_psapi.GetModuleBaseNameW(proc_handle, None, name_buf, buf_size) > 0:
                        proc_name = str(name_buf.value)
                        if not _is_invalid_process_name(proc_name):
                            yield ProcessMemory(proc_name, pid, BytesValue(ws_size))
        except (ctypes.WinError, OSError, AttributeError, ValueError, ctypes.ArgumentError):
            pass
        finally:
            api_kernel.CloseHandle(proc_handle)

def _get_process_snapshot(limit: int) -> List[ProcessMemory]:
    """Lista ordenada de procesos por consumo de RAM."""
    try:
        data = list(_iter_process_memory())
        return heapq.nlargest(limit, data) if data else []
    except (OSError, RuntimeError, ValueError): return []

def top_memory_processes(limit: int = 10) -> List[ProcessMemory]:
    """Retorna top N procesos con caché interna de 60s."""
    global _CACHE_TOP_PROC
    if not _is_windows or not isinstance(limit, int): return []
    now = time.time()
    if (now - _CACHE_TOP_PROC.timestamp) > 60:
        _CACHE_TOP_PROC = CacheEntry(now, _get_process_snapshot(limit))
    return _CACHE_TOP_PROC.data

@lru_cache(maxsize=8)
def pressure_level(snapshot: MemorySnapshot) -> str:
    """Clasifica severidad de presión de memoria según disponibilidad real."""
    if snapshot.total <= 0: return "info"
    avail = snapshot.available_percent
    if avail >= 35: return "ok"
    if avail >= 20: return "info"
    return "warning" if avail >= 10 else "danger"

def diagnose(snapshot: MemorySnapshot, processes: Optional[List[ProcessMemory]] = None) -> List[str]:
    """Genera diagnóstico textual clínico para el usuario basado en métricas actuales."""
    if snapshot.total <= 0: return ["No se pudo leer el estado de la memoria."]
    diagnostics: Dict[str, str] = {
        "ok": "Estado: holgado. La memoria ocupada por caché mejora la velocidad.",
        "info": "Estado: normal. Windows gestiona la memoria de forma eficiente.",
        "warning": "Estado: ajustado. Conviene cerrar aplicaciones innecesarias.",
        "danger": "Estado: crítico. El sistema recurre al archivo de paginación."
    }
    report: List[str] = [
        f"Memoria total: {format_bytes(snapshot.total)}",
        f"En uso: {format_bytes(snapshot.used)} ({snapshot.used_percent}%)",
        f"Disponible: {format_bytes(snapshot.available)} ({snapshot.available_percent}%)",
        diagnostics.get(pressure_level(snapshot), "")
    ]
    if processes:
        report.extend(f"  Mayor consumo: {p.name} (PID {p.pid}) — {bytes_to_mb(p.working_set)} MB" for p in processes[:3])
    return report

TRIM_WARNING: Final[str] = (
    "Liberar el working set NO acelera la PC: fuerza a Windows a expulsar "
    "memoria que los programas están usando, y al volver a necesitarla la "
    "tiene que releer del disco."
)

def trim_working_set(pid: Union[int, str]) -> Tuple[bool, str]:
    """
    Intenta solicitar al SO que reduzca el Working Set de un proceso.
    Verifica integridad de la ruta y riesgos de seguridad antes de actuar.
    """
    if not _is_windows or WindowsAPI.kernel32 is None or WindowsAPI.psapi is None:
        return False, "Operación no soportada."
    
    try:
        target_pid = int(pid)
    except (ValueError, TypeError): return False, "El PID debe ser numérico."
    
    if target_pid <= 0 or _is_system_process(target_pid):
        return False, "Proceso inválido o protegido por el sistema."

    handle = _get_process_handle(target_pid, WinAccessMasks.TRIM_REQUIRED)
    if not handle:
        return False, "Acceso denegado, proceso no encontrado o no autorizado."
    
    try:
        exit_code = wintypes.DWORD(0)
        if WindowsAPI.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) == 0:
            return False, "No se pudo consultar el estado del proceso."
        if exit_code.value != STILL_ACTIVE_EXIT_CODE:
            return False, "El proceso no está ejecutándose o está terminando."
        
        # Validación de integridad de memoria
        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        if WindowsAPI.psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb) == 0:
            return False, "No se pudo verificar la integridad de la memoria del proceso."
            
        buffer_size: Final[int] = 1024
        path_buf = ctypes.create_unicode_buffer(buffer_size)
        res = WindowsAPI.psapi.GetModuleFileNameExW(handle, None, path_buf, buffer_size)
        
        if 0 < res < buffer_size:
            path_val = str(path_buf.value)
            if not _is_path_safe(path_val) or any(ord(c) < 32 for c in path_val):
                return False, "Operación denegada por política de seguridad de rutas."
            
            # Verificación adicional de seguridad usando is_protected_path
            if is_protected_path(Path(path_val)):
                return False, "Ruta protegida por sistema. Operación rechazada."
            
            # Verificación de puntos de reparse (Junctions/Symlinks)
            attrs = WindowsAPI.kernel32.GetFileAttributesW(path_val)
            if attrs != -1 and (attrs & FILE_ATTRIBUTE_REPARSE_POINT):
                return False, "La operación no es segura para esta ubicación (Reparse Point)."
        else: return False, "No se pudo verificar la integridad del ejecutable."
        
        if WindowsAPI.psapi.EmptyWorkingSet(handle) != 0:
            return True, f"Working set liberado. {TRIM_WARNING}"
        return False, "El sistema operativo rechazó la solicitud (error de permisos)."
        
    except (ctypes.WinError, OSError, ValueError, AttributeError):
        return False, "Error de sistema al intentar limpiar el proceso."
    finally:
        if handle and isinstance(handle, wintypes.HANDLE): 
            WindowsAPI.kernel32.CloseHandle(handle)
