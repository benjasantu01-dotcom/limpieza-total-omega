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

# Alias de tipos semánticos para mayor claridad en las firmas de funciones
BytesValue = NewType("BytesValue", int)
MegabytesValue = float

BYTES_IN_MB: Final[int] = 1024 * 1024
MB_DIVISOR: Final[float] = float(BYTES_IN_MB)
BYTE_UNITS: Final[Tuple[str, ...]] = ("B", "KB", "MB", "GB", "TB")

# Umbrales de seguridad para evitar overflow y procesar solo procesos de usuario
MAX_VALID_PROCESS_MEM_BYTES: Final[int] = 128 * 1024 * BYTES_IN_MB 
MAX_SAFE_INT: Final[int] = 2**63 - 1

INVALID_HANDLE_VALUE: Final[int] = -1
STILL_ACTIVE_EXIT_CODE: Final[int] = 259
SYSTEM_CRITICAL_PIDS: Final[Set[int]] = {0, 4}
FILE_ATTRIBUTE_REPARSE_POINT: Final[int] = 0x400

def _handle_api_errors(default: T) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """
    Decorador: envuelve llamadas a APIs externas en un bloque try-except.
    Previene que fallos de bajo nivel en el sistema operativo bloqueen la interfaz.
    """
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
    """Convierte un valor crudo en bytes a una magnitud legible en MB."""
    if not isinstance(bytes_val, (int, float)) or not math.isfinite(bytes_val) or bytes_val < 0:
        return 0.0
    return round(float(bytes_val) / MB_DIVISOR, 1)

class WinAccessMasks:
    """Máscaras de privilegios requeridas para invocar funciones de la Win32 API."""
    QUERY_LIMITED: Final[int] = 0x1000
    QUERY_FULL: Final[int] = 0x0400
    SET_QUOTA: Final[int] = 0x100
    TRIM_REQUIRED: Final[int] = 0x00200000 | SET_QUOTA | QUERY_FULL

class WindowsAPI:
    """Punto de acceso encapsulado a las DLL del sistema operativo para evitar carga innecesaria."""
    kernel32: Any = ctypes.windll.kernel32 if os.name == "nt" else None
    psapi: Any = ctypes.windll.psapi if os.name == "nt" else None

class CacheEntry(NamedTuple):
    """Estructura de caché simple con timestamp para invalidación basada en tiempo."""
    timestamp: float
    data: List[ProcessMemory]

__all__ = [
    "MemorySnapshot",
    "ProcessMemory",
    "format_bytes",
    "parse_linux_meminfo",
    "parse_windows_process_csv",
    "read_snapshot",
    "top_memory_processes",
    "pressure_level",
    "diagnose",
    "trim_working_set",
    "TRIM_WARNING",
]

TRIM_WARNING: Final[str] = (
    "Liberar el working set NO acelera la PC: fuerza a Windows a expulsar "
    "memoria que los programas están usando, y al volver a necesitarla la "
    "tiene que releer del disco."
)

class MEMORYSTATUSEX(ctypes.Structure):
    """Definición del layout de memoria global según la estructura Win32."""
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
    """Definición del layout de contadores de memoria de proceso según Win32 API."""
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

@dataclass(frozen=True)
class MemorySnapshot:
    """Estado inmutable que representa la ocupación global de memoria RAM."""
    total: BytesValue
    available: BytesValue
    cached: BytesValue = BytesValue(0)

    @property
    def used(self) -> BytesValue:
        """Cantidad de bytes actualmente ocupados."""
        return BytesValue(max(0, self.total - self.available))

    @property
    def used_percent(self) -> float:
        """Retorna el porcentaje de memoria RAM en uso."""
        if self.total <= 0: return 0.0
        return round((float(self.used) / float(self.total)) * 100, 1)

    @property
    def available_percent(self) -> float:
        """Retorna el porcentaje de memoria RAM disponible."""
        if self.total <= 0: return 0.0
        return round((float(self.available) / float(self.total)) * 100, 1)

@dataclass
class ProcessMemory:
    """Información del consumo de RAM para un proceso específico."""
    name: str
    pid: int
    working_set: BytesValue
    extra: Dict[str, str] = field(default_factory=dict)

    @property
    def working_set_mb(self) -> MegabytesValue:
        """Retorna la memoria utilizada por el proceso en Megabytes."""
        return bytes_to_mb(self.working_set)

    def __lt__(self, other: ProcessMemory) -> bool:
        return self.working_set < other.working_set

def format_bytes(num: Optional[Union[int, float]]) -> str:
    """
    Convierte una cantidad numérica en un formato legible humano.
    Aplica escala logarítmica para determinar la unidad (B, KB, MB, etc.).
    """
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

def _create_mem_status_ex() -> MEMORYSTATUSEX:
    """Prepara y dimensiona la estructura nativa para la consulta de memoria global."""
    mem_status = MEMORYSTATUSEX()
    mem_status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    return mem_status

def _safe_int_conversion(value: Any, multiplier: int = 1) -> BytesValue:
    """
    Sanitiza datos externos, convirtiéndolos a enteros seguros.
    Asegura que los valores sean finitos y dentro de los límites de memoria física.
    """
    if value is None: return BytesValue(0)
    try:
        if isinstance(value, (int, float)):
            numeric_val = float(value)
        elif isinstance(value, str):
            clean_str = "".join(c for c in value if c.isdigit())
            numeric_val = float(clean_str) if clean_str else 0.0
        else:
            return BytesValue(0)
            
        if not math.isfinite(numeric_val) or numeric_val < 0:
            return BytesValue(0)
            
        scaled = numeric_val * multiplier
        if not math.isfinite(scaled) or scaled > MAX_SAFE_INT:
            return BytesValue(0)
            
        return BytesValue(int(scaled))
    except (ValueError, TypeError, OverflowError):
        return BytesValue(0)

_is_windows: bool = os.name == "nt"
_linux_mem_path: Path = Path("/proc/meminfo")
_EMPTY_SNAPSHOT: MemorySnapshot = MemorySnapshot(BytesValue(0), BytesValue(0))
_CACHE_TOP_PROC: CacheEntry = CacheEntry(0.0, [])

@lru_cache(maxsize=4)
def parse_linux_meminfo(meminfo_text: str) -> MemorySnapshot:
    """Parser para extraer métricas de memoria desde el archivo /proc/meminfo de Linux."""
    if not isinstance(meminfo_text, str) or not meminfo_text.strip():
        return _EMPTY_SNAPSHOT
    metrics: Dict[str, BytesValue] = {}
    for line in meminfo_text.splitlines():
        if ":" not in line: continue
        parts = line.split(":", 1)
        key = parts[0].strip()
        val_str = parts[1].strip().split()
        if key and val_str:
            metrics[key] = _safe_int_conversion(val_str[0], 1024)
    total = metrics.get("MemTotal", BytesValue(0))
    if total <= 0: return _EMPTY_SNAPSHOT
    avail_raw = metrics.get("MemAvailable", metrics.get("MemFree", BytesValue(0)))
    available = BytesValue(max(0, min(total, avail_raw)))
    cached = BytesValue(max(0, metrics.get("Cached", BytesValue(0))))
    return MemorySnapshot(total=total, available=available, cached=cached)

def _is_system_process(pid: int) -> bool:
    """Verifica si el PID corresponde a un proceso crítico del sistema o la propia app."""
    return pid in SYSTEM_CRITICAL_PIDS or pid == os.getpid()

def _is_invalid_process_name(name: str) -> bool:
    """Valida que el nombre del proceso contenga caracteres imprimibles y longitud coherente."""
    return not name or any(ord(c) < 32 or ord(c) == 127 for c in name) or len(name) > 256

def _is_valid_process(name: str, pid: int, ws_bytes: int) -> bool:
    """Valida la integridad y pertinencia de los datos del proceso para su reporte."""
    return not _is_system_process(pid) and pid > 0 and not _is_invalid_process_name(name) and (0 < ws_bytes < MAX_VALID_PROCESS_MEM_BYTES)

@lru_cache(maxsize=256)
def _is_path_safe(path_str: Optional[str]) -> bool:
    """Comprueba mediante `safety.py` si la ruta del ejecutable está en zonas restringidas."""
    if not path_str or not isinstance(path_str, str) or len(path_str) > 1024: 
        return False
    try:
        return not is_protected_path(Path(path_str))
    except (OSError, RuntimeError, TypeError):
        return False

def _extract_process_info(line: str) -> Optional[ProcessMemory]:
    """Parseo individual de cada línea de reporte CSV de procesos Windows."""
    if not isinstance(line, str) or not line.strip(): return None
    
    try:
        parts: List[str] = [p.strip().strip("'\"") for p in line.split(",")]
        if len(parts) < 3: return None
        
        proc_name = str(parts[0])
        pid_val = int(parts[1]) if parts[1].isdigit() else -1
        ws_val = _safe_int_conversion(parts[2])
        
        if len(parts) > 3:
            path_str = str(parts[3]).strip()
            if not _is_path_safe(path_str):
                return None
        
        if _is_valid_process(proc_name, pid_val, ws_bytes=ws_val):
            return ProcessMemory(proc_name, pid_val, ws_val)
    except (ValueError, TypeError, IndexError):
        pass
    return None

def parse_windows_process_csv(raw_csv_text: str, limit: int = 10) -> List[ProcessMemory]:
    """Procesa un volcado CSV de procesos Windows y retorna los N procesos más intensivos."""
    if not isinstance(raw_csv_text, str) or not raw_csv_text: return []
    lines = raw_csv_text.splitlines()
    if len(lines) < 2: return []
    results = [proc for line in lines[1:] if (proc := _extract_process_info(line))]
    return heapq.nlargest(limit, results)

def _read_windows_snapshot() -> MemorySnapshot:
    """Obtiene el estado de la memoria global mediante llamadas a la Win32 API."""
    if WindowsAPI.kernel32 is None or not hasattr(WindowsAPI.kernel32, "GlobalMemoryStatusEx"): 
        return _EMPTY_SNAPSHOT
    mem_status = _create_mem_status_ex()
    if WindowsAPI.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem_status)) != 0:
        if 0 < mem_status.ullTotalPhys < (1024**5 * 256): 
            return MemorySnapshot(
                total=BytesValue(mem_status.ullTotalPhys), 
                available=BytesValue(mem_status.ullAvailPhys)
            )
    return _EMPTY_SNAPSHOT

@lru_cache(maxsize=1)
def _get_cached_snapshot(timestamp_bucket: int) -> MemorySnapshot:
    """Implementa caching para reducir la sobrecarga de consultas frecuentes al kernel."""
    if _is_windows: return _read_windows_snapshot()
    try:
        if _linux_mem_path.exists():
            snapshot = parse_linux_meminfo(_linux_mem_path.read_text(encoding="utf-8", errors="ignore"))
            return snapshot if snapshot != _EMPTY_SNAPSHOT else _EMPTY_SNAPSHOT
    except (OSError, PermissionError): pass
    return _EMPTY_SNAPSHOT

def read_snapshot() -> MemorySnapshot:
    """Interfaz pública para obtener el estado actual de la memoria."""
    return _get_cached_snapshot(int(time.time() / 5))

@_handle_api_errors(default=None)
def _get_process_handle(pid: int, access_mask: int) -> Optional[wintypes.HANDLE]:
    """Abre un identificador de proceso (handle) de Windows para consulta o modificación."""
    if WindowsAPI.kernel32 is None or pid <= 0 or _is_system_process(pid): 
        return None
    
    handle_ptr = WindowsAPI.kernel32.OpenProcess(access_mask, False, pid)
    if not handle_ptr or handle_ptr == INVALID_HANDLE_VALUE:
        return None
    return wintypes.HANDLE(handle_ptr)

def _collect_process_memory_usage(pid: int, proc_handle: wintypes.HANDLE, counters: PROCESS_MEMORY_COUNTERS, api_psapi: Any) -> Optional[ProcessMemory]:
    """Helper interno para leer los contadores de memoria de un handle de proceso activo."""
    try:
        if api_psapi.GetProcessMemoryInfo(proc_handle, ctypes.byref(counters), counters.cb):
            ws_size = counters.WorkingSetSize
            if 0 < ws_size < MAX_VALID_PROCESS_MEM_BYTES:
                name_buffer = ctypes.create_unicode_buffer(128)
                if hasattr(api_psapi, "GetModuleBaseNameW") and api_psapi.GetModuleBaseNameW(proc_handle, None, name_buffer, 128) > 0:
                    proc_name = str(name_buffer.value)
                    if not _is_invalid_process_name(proc_name):
                        return ProcessMemory(proc_name, pid, BytesValue(ws_size))
                return ProcessMemory(f"PID-{pid}", pid, BytesValue(ws_size))
    except (ctypes.WinError, OSError, AttributeError, ValueError):
        pass
    return None

def _iter_process_memory() -> Iterator[ProcessMemory]:
    """Recorre la lista de procesos activos enumerando sus contadores de RAM."""
    api_psapi = WindowsAPI.psapi
    api_kernel = WindowsAPI.kernel32
    if api_psapi is None or api_kernel is None: return
    
    max_pids = 1024
    pids_array = (wintypes.DWORD * max_pids)()
    needed = wintypes.DWORD(0)
    
    if not api_psapi.EnumProcesses(ctypes.byref(pids_array), ctypes.sizeof(pids_array), ctypes.byref(needed)):
        return
    
    count = needed.value // ctypes.sizeof(wintypes.DWORD)
    counters = PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
    
    for i in range(min(count, max_pids)):
        pid = int(pids_array[i])
        if _is_system_process(pid): continue
        
        proc_handle = _get_process_handle(pid, WinAccessMasks.QUERY_FULL)
        if not proc_handle: continue
        
        try:
            result = _collect_process_memory_usage(pid, proc_handle, counters, api_psapi)
            if result: yield result
        finally:
            api_kernel.CloseHandle(proc_handle)

def _get_process_snapshot(limit: int) -> List[ProcessMemory]:
    """Obtiene una lista ordenada de procesos basada en su uso de memoria."""
    try:
        data = list(_iter_process_memory())
        return heapq.nlargest(limit, data) if data else []
    except (OSError, RuntimeError, ValueError):
        return []

def top_memory_processes(limit: int = 10) -> List[ProcessMemory]:
    """Retorna los N procesos con mayor uso de RAM, con un cacheo de 60 segundos."""
    global _CACHE_TOP_PROC
    if not _is_windows: return []
    now = time.time()
    if (now - _CACHE_TOP_PROC.timestamp) > 60:
        _CACHE_TOP_PROC = CacheEntry(now, _get_process_snapshot(limit))
    return _CACHE_TOP_PROC.data

@lru_cache(maxsize=8)
def pressure_level(snapshot: MemorySnapshot) -> str:
    """Clasifica el estado actual de presión de RAM según la disponibilidad física."""
    if snapshot.total <= 0: return "info"
    avail = snapshot.available_percent
    if avail >= 35: return "ok"
    if avail >= 20: return "info"
    return "warning" if avail >= 10 else "danger"

def diagnose(snapshot: MemorySnapshot, processes: Optional[List[ProcessMemory]] = None) -> List[str]:
    """Genera un diagnóstico clínico legible para el usuario sobre el estado de la RAM."""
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

def trim_working_set(pid: Union[int, str]) -> Tuple[bool, str]:
    """
    Intenta vaciar el Working Set de un proceso. 
    Realiza validaciones críticas de seguridad para prevenir la inestabilidad
    al impedir que se trimeen procesos del sistema o protegidos.
    """
    if not _is_windows or WindowsAPI.kernel32 is None or WindowsAPI.psapi is None:
        return False, "Operación no soportada."
    
    if not hasattr(WindowsAPI.psapi, "EmptyWorkingSet"):
        return False, "API de sistema no disponible."
    
    try:
        target_pid = int(pid)
    except (ValueError, TypeError):
        return False, "El PID debe ser numérico."
    
    if target_pid <= 0 or _is_system_process(target_pid):
        return False, "Proceso inválido o protegido por el sistema."
    
    handle = _get_process_handle(target_pid, WinAccessMasks.TRIM_REQUIRED)
    if not handle:
        return False, "Acceso denegado, proceso no encontrado o no autorizado."
    
    try:
        # Validación de actividad: verificar que el proceso sigue vivo
        exit_code = wintypes.DWORD(0)
        if WindowsAPI.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) == 0:
            return False, "No se pudo verificar el estado del proceso."
        if exit_code.value != STILL_ACTIVE_EXIT_CODE:
            return False, "El proceso ya no está activo."
            
        if not hasattr(WindowsAPI.psapi, "GetModuleFileNameExW"):
            return False, "Función de integridad no disponible."
            
        buffer_size: Final[int] = 1024
        path_buf = ctypes.create_unicode_buffer(buffer_size)
        res = WindowsAPI.psapi.GetModuleFileNameExW(handle, None, path_buf, buffer_size)
        
        if res > 0:
            path_val = str(path_buf.value)
            # Seguridad defensiva: comprobamos integridad de ruta antes de operar
            if not _is_path_safe(path_val):
                return False, "Operación denegada por política de seguridad de rutas."
            
            # Verificación adicional de reparse points para evitar redirecciones ocultas
            attrs = WindowsAPI.kernel32.GetFileAttributesW(path_val)
            if attrs != -1 and (attrs & FILE_ATTRIBUTE_REPARSE_POINT):
                return False, "La operación no es segura para esta ubicación (Reparse Point)."
            
            if _is_invalid_process_name(path_val.split(os.sep)[-1]):
                return False, "Proceso con nombre sospechoso o mal formado."
        else:
            return False, "No se pudo verificar la integridad del ejecutable del proceso."

        if WindowsAPI.psapi.EmptyWorkingSet(handle) != 0:
            return True, f"Working set liberado. {TRIM_WARNING}"
        return False, "El sistema operativo rechazó la solicitud (error de permisos o estado)."
    except (ctypes.WinError, OSError, ValueError) as e:
        return False, f"Error de sistema al intentar limpiar el proceso: {str(e)}"
    finally:
        if handle:
            WindowsAPI.kernel32.CloseHandle(handle)
