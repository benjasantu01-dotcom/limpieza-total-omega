"""
startup.py — inventario de programas que arrancan con Windows.

SOLO LECTURA: lista lo que arranca con el sistema y estima su impacto, pero
**no deshabilita ni borra nada**. Tocar las claves de arranque del registro
de forma administrativa es una de las maneras más rápidas de dejar una PC en
mal estado, así que acá se reporta y se explica; deshabilitar queda para el
Administrador de tareas de Windows, que además guarda respaldo.

Los datos salen de dos lugares:
  1. Las carpetas "Inicio" (del usuario y del sistema).
  2. Las claves Run del registro, leídas vía PowerShell.

El parseo está separado de la lectura (`parse_registry_csv`) para poder
testearlo en CI sobre Linux, sin registro de Windows.
"""

from __future__ import annotations
import os
import subprocess
import csv
import io
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Iterable, Optional, Iterator, List, Tuple, Dict, Set, TypeAlias, Sequence
)
from safety import is_protected_path, is_safe_to_modify

# Type aliases para mejorar la legibilidad de las firmas de funciones
StartupEntries: TypeAlias = List["StartupEntry"]
RegistryKeySet: TypeAlias = Iterable[str]
EntryCache: TypeAlias = Dict[str, bool]

__all__ = [
    "StartupEntry",
    "REGISTRY_RUN_KEYS",
    "startup_folders",
    "entries_from_folders",
    "parse_registry_csv",
    "entries_from_registry",
    "list_startup_entries",
    "estimate_impact",
    "summarize",
    "HOW_TO_DISABLE",
]

# --- Configuración de rutas y límites operativos ---

REGISTRY_RUN_KEYS: Tuple[str, ...] = (
    r"HKCU:\Software\Microsoft\Windows\CurrentVersion\Run",
    r"HKLM:\Software\Microsoft\Windows\CurrentVersion\Run",
    r"HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run",
)

VALID_RUN_KEYS: Set[str] = set(REGISTRY_RUN_KEYS)

EXECUTABLE_EXTS: Set[str] = {'.exe', '.bat', '.cmd', '.scr', '.lnk'}

SUSPICIOUS_CHARS: str = '<>|?*\0&;%^$'

RESERVED_DEVICE_NAMES: Set[str] = {"CON", "PRN", "AUX", "NUL", "COM1", "LPT1", "COM2", "COM3", "COM4", "LPT2", "LPT3"}

MAX_PATH_LIMIT: int = 260
MAX_PATH_PART_LIMIT: int = 64
MIN_PRINTABLE_ASCII: int = 32

# --- Cachés globales para optimización de I/O ---
_FILE_EXISTS_CACHE: EntryCache = {}
_COMMAND_RESOLUTION_CACHE: Dict[str, str] = {}
_RESOLVED_PATH_CACHE: Dict[str, str] = {}
_FULL_SCAN_CACHE: Optional[StartupEntries] = None
_FOLDERS_CACHE: Optional[List[Path]] = None
_PATH_VALIDATION_CACHE: EntryCache = {}
_FOLDER_SCAN_PROCESS_CACHE: EntryCache = {}
_REGISTRY_PATH_VALIDATION_CACHE: EntryCache = {}
_EXECUTABLE_VALIDATION_CACHE: Dict[str, bool] = {}
_SUSPICIOUS_PATH_CACHE: EntryCache = {}
_EXCLUDED_PATH_CACHE: Set[str] = set()
_NORM_PATH_CACHE: Dict[str, str] = {}

HOW_TO_DISABLE: str = (
    "Para deshabilitar un programa de inicio, usá el Administrador de tareas "
    "de Windows (Ctrl+Shift+Esc) → pestaña 'Inicio'. Esta app no modifica el "
    "registro de arranque a propósito por seguridad."
)


def _safe_path_factory(path_str: str) -> Optional[Path]:
    """
    Intenta instanciar un objeto Path de forma segura.
    Captura excepciones de sistema comunes ante strings inválidos o demasiado largos.
    """
    try:
        if not isinstance(path_str, str) or not path_str or len(path_str) > 32767: return None
        return Path(path_str)
    except (ValueError, TypeError, OSError):
        return None


@dataclass
class StartupEntry:
    """
    Representa una entrada de inicio (archivo o clave de registro).
    
    Implementa validación en capas:
    1. Sintáctica: verifica que el string del comando sea seguro.
    2. Estructural: confirma que la ruta apunta a un objeto válido del FS.
    3. Resolución: normaliza rutas y cachea el estado del ejecutable destino.
    """
    __slots__ = ("name", "command", "source", "_exec_cache", "_initialized", "_norm_key")
    
    name: str
    command: str
    source: str
    
    def __post_init__(self) -> None:
        self._exec_cache: str = ""
        self._initialized: bool = False
        cmd_clean = self.command.strip(' "')
        if cmd_clean not in _NORM_PATH_CACHE:
            try:
                _NORM_PATH_CACHE[cmd_clean] = os.path.normcase(os.path.normpath(cmd_clean))
            except (ValueError, TypeError):
                _NORM_PATH_CACHE[cmd_clean] = cmd_clean
        self._norm_key: str = _NORM_PATH_CACHE[cmd_clean]

    def _is_path_well_formed(self, path_str: str) -> bool:
        """Valida que la cadena de ruta no contenga caracteres inválidos o longitudes excesivas."""
        if not isinstance(path_str, str) or not path_str or len(path_str) > MAX_PATH_LIMIT:
            return False
        if any(ord(c) < MIN_PRINTABLE_ASCII for c in path_str) or "\0" in path_str:
            return False
        if any(c in path_str for c in SUSPICIOUS_CHARS) or any(c in path_str for c in "!()[]{}"):
            return False
        if ":" in path_str and (len(path_str) < 2 or path_str[1] != ":"):
            return False
        if path_str.startswith(("..", ".")):
            return False
        return True

    def _is_path_safe(self, path_str: str) -> bool:
        """Verifica que la ruta sea sintácticamente válida y no un dispositivo de hardware reservado."""
        if not self._is_path_well_formed(path_str):
            return False
        if path_str.upper() in RESERVED_DEVICE_NAMES:
            return False
        return True

    @property
    def is_valid(self) -> bool:
        """Retorna True si el comando de arranque cumple con los criterios de seguridad definidos."""
        if not isinstance(self.command, str):
            return False
        return self._is_path_safe(self.command.strip())

    def _is_reserved_device_name(self, path_raw: str) -> bool:
        """Detecta si la ruta referencia dispositivos de sistema (ej. NUL, CON) que pueden bloquear el escaneo."""
        if not isinstance(path_raw, str) or "\0" in path_raw:
            return True
        try:
            path_upper: str = path_raw.upper()
            if path_upper.startswith(("\\\\.\\", "\\\\?\\")):
                return True
            p = _safe_path_factory(path_raw)
            if not p: return True
            return p.stem.upper() in RESERVED_DEVICE_NAMES
        except (ValueError, TypeError, AttributeError, OSError):
            return True

    def _is_path_suspicious(self, path_raw: str) -> bool:
        """Detecta patrones de evasión o caracteres potencialmente peligrosos en el string de comando."""
        if path_raw in _SUSPICIOUS_PATH_CACHE: return _SUSPICIOUS_PATH_CACHE[path_raw]
        
        if not isinstance(path_raw, str) or "\0" in path_raw:
            _SUSPICIOUS_PATH_CACHE[path_raw] = True
            return True
        if ".." in path_raw or path_raw.startswith(r"\\"):
            _SUSPICIOUS_PATH_CACHE[path_raw] = True
            return True
        result: bool = any(c in path_raw for c in SUSPICIOUS_CHARS)
        _SUSPICIOUS_PATH_CACHE[path_raw] = result
        return result

    def _is_file_accessible(self, path: Path) -> bool:
        """Verifica la existencia y legibilidad real del archivo en disco con caché."""
        p_str = str(path)
        if p_str in _PATH_VALIDATION_CACHE: return _PATH_VALIDATION_CACHE[p_str]
        
        try:
            if not path.is_absolute() or p_str.startswith(r"\\") or len(p_str) > MAX_PATH_LIMIT:
                _PATH_VALIDATION_CACHE[p_str] = False
                return False
            # La existencia se valida con stat para evitar doble llamada
            st = path.stat()
            if path.is_dir() or not os.access(path, os.R_OK):
                _PATH_VALIDATION_CACHE[p_str] = False
                return False
            
            res = (not path.is_symlink() and st.st_size >= 0)
            _PATH_VALIDATION_CACHE[p_str] = res
            return res
        except (OSError, PermissionError, ValueError, RuntimeError):
            _PATH_VALIDATION_CACHE[p_str] = False
            return False

    def _is_valid_executable(self, path: Path) -> bool:
        """Valida que el archivo destino sea un ejecutable permitido bajo políticas de seguridad."""
        p_str: str = str(path)
        if p_str in _EXECUTABLE_VALIDATION_CACHE:
            return _EXECUTABLE_VALIDATION_CACHE[p_str]
        
        try:
            # Reutilizamos caché y validaciones de estructura antes de costosos checks
            if p_str in _EXCLUDED_PATH_CACHE or not (path.drive and path.drive.endswith(':')):
                return False

            if not self._is_file_accessible(path) or is_protected_path(path):
                _EXCLUDED_PATH_CACHE.add(p_str)
                _EXECUTABLE_VALIDATION_CACHE[p_str] = False
                return False
                
            if not _is_safe_path_structure(path) or path.suffix.lower() not in EXECUTABLE_EXTS:
                _EXECUTABLE_VALIDATION_CACHE[p_str] = False
                return False
            
            _RESOLVED_PATH_CACHE[p_str] = p_str
            _EXECUTABLE_VALIDATION_CACHE[p_str] = True
            return True
        except (OSError, PermissionError, ValueError, RuntimeError, TypeError):
            _EXECUTABLE_VALIDATION_CACHE[p_str] = False
            return False

    def _sanitize_command(self, raw_command: str) -> str:
        """Elimina caracteres de control y no imprimibles del string de comando."""
        if not isinstance(raw_command, str):
            return ""
        return "".join(c for c in raw_command.strip() if ord(c) >= MIN_PRINTABLE_ASCII)

    def _extract_quoted_path(self, raw_cmd: str) -> str:
        """Extrae y valida rutas dentro de comillas, protegiendo contra path traversal."""
        if not isinstance(raw_cmd, str) or len(raw_cmd) < 3 or not raw_cmd.startswith('"'):
            return ""
        
        try:
            end_quote: int = raw_cmd.find('"', 1)
            if end_quote == -1:
                return ""
                
            path_str: str = raw_cmd[1:end_quote].strip()
            if not path_str or len(path_str) > MAX_PATH_LIMIT or any(c in path_str for c in "\0\r\n"):
                return ""
            if self._is_path_suspicious(path_str) or self._is_reserved_device_name(path_str):
                return ""
                
            path_obj = _safe_path_factory(path_str)
            if not path_obj or not path_obj.name or path_obj.parent == path_obj:
                return ""
            
            if not path_obj.parts or path_obj.is_symlink() or not _is_safe_path_structure(path_obj):
                return ""

            if path_str in _EXCLUDED_PATH_CACHE or is_protected_path(path_obj):
                _EXCLUDED_PATH_CACHE.add(path_str)
                return ""

            return str(path_obj)
        except (OSError, ValueError, RuntimeError, TypeError, PermissionError, AttributeError):
            return ""

    def _validate_file_access(self, p: Path) -> bool:
        """Validador centralizado de acceso a archivos integrando la lógica de protección."""
        p_str: str = str(p)
        if p_str in _PATH_VALIDATION_CACHE:
            return _PATH_VALIDATION_CACHE[p_str]
        if p_str in _EXCLUDED_PATH_CACHE:
            return False
            
        try:
            if is_protected_path(p):
                _EXCLUDED_PATH_CACHE.add(p_str)
                return False
            is_valid: bool = (
                not p.is_symlink() and
                os.access(p, os.R_OK) and
                self._is_valid_executable(p)
            )
            _PATH_VALIDATION_CACHE[p_str] = is_valid
            return is_valid
        except (OSError, PermissionError, RuntimeError):
            _PATH_VALIDATION_CACHE[p_str] = False
            return False

    def _check_structural_integrity(self, p: Path) -> bool:
        """Validador de estructura de directorios para evitar bucles (reparse points)."""
        return _is_safe_path_structure(p)

    def _resolve_and_cache_path(self, path_raw: str) -> str:
        """Resuelve rutas relativas a absolutas y cachea resultados para eficiencia."""
        if path_raw in _RESOLVED_PATH_CACHE: return _RESOLVED_PATH_CACHE[path_raw]
        if not self._is_path_well_formed(path_raw) or self._is_path_suspicious(path_raw) or len(path_raw) > MAX_PATH_LIMIT:
            return ""
        if self._is_reserved_device_name(path_raw):
            return ""
            
        try:
            norm: str = os.path.normpath(path_raw)
            p = _safe_path_factory(norm)
            
            if not p or not p.is_absolute() or not p.anchor or not _is_safe_path_structure(p):
                _FILE_EXISTS_CACHE[path_raw] = False
                return ""
            
            if not self._validate_file_access(p):
                _FILE_EXISTS_CACHE[path_raw] = False
                return path_raw
            
            _RESOLVED_PATH_CACHE[path_raw] = str(p)
            _FILE_EXISTS_CACHE[str(p)] = True
            return str(p)
        except (OSError, PermissionError, FileNotFoundError, RuntimeError, ValueError, TypeError, AttributeError):
            _FILE_EXISTS_CACHE[path_raw] = False
            return ""

    def _resolve_path_from_command(self, cmd_line: str) -> str:
        """Parséa una línea de comando compleja extrayendo únicamente el ejecutable principal."""
        if not cmd_line or cmd_line in _COMMAND_RESOLUTION_CACHE:
            return _COMMAND_RESOLUTION_CACHE.get(cmd_line, "")
        
        result: str = ""
        try:
            if self._is_reserved_device_name(cmd_line):
                return ""
                
            if cmd_line.startswith('"'):
                result = self._extract_quoted_path(cmd_line)
            else:
                parts: List[str] = cmd_line.split(None, 1)
                if parts and isinstance(parts[0], str) and ("\\" in parts[0] or "/" in parts[0]):
                    if not parts[0].startswith(('.', '..')):
                        result = self._resolve_and_cache_path(parts[0])
        except (AttributeError, ValueError, IndexError, OSError, TypeError):
            result = ""
        
        _COMMAND_RESOLUTION_CACHE[cmd_line] = result
        return result
    
    def _initialize_executable(self) -> None:
        """Ejecuta la lógica de resolución para popular el caché de ejecutables."""
        try:
            if isinstance(self.command, str):
                cmd: str = self._sanitize_command(self.command)
                self._exec_cache = self._resolve_path_from_command(cmd) if cmd else ""
            else:
                self._exec_cache = ""
        except (OSError, PermissionError, RuntimeError, Exception):
            self._exec_cache = ""
        finally:
            self._initialized = True
        
    @property
    def executable(self) -> str:
        """Retorna la ruta absoluta validada hacia el ejecutable detectado."""
        if not self._initialized:
            self._initialize_executable()
        return self._exec_cache


def _is_safe_path_structure(p: Path) -> bool:
    """Valida la integridad de una ruta detectando enlaces simbólicos o junctions de sistema."""
    try:
        if not isinstance(p, Path): return False
        if p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction()):
            return False
        p_str: str = str(p)
        if ".." in p_str or p_str.startswith(r"\\") or len(p_str) > MAX_PATH_LIMIT:
            return False
        if len(p.parts) > MAX_PATH_PART_LIMIT:
            return False
        return True
    except (ValueError, AttributeError, OSError):
        return False


def startup_folders() -> List[Path]:
    """Obtiene y valida las ubicaciones estándar del sistema y usuario para programas de inicio."""
    global _FOLDERS_CACHE
    if _FOLDERS_CACHE is not None:
        return _FOLDERS_CACHE

    if os.name != "nt":
        return []
    candidates: List[Path] = []
    appdata: Optional[str] = os.environ.get("APPDATA")
    programdata: Optional[str] = os.environ.get("ProgramData")
    try:
        if appdata:
            c = _safe_path_factory(appdata)
            if c: candidates.append(c / r"Microsoft\Windows\Start Menu\Programs\Startup")
        if programdata:
            c = _safe_path_factory(programdata)
            if c: candidates.append(c / r"Microsoft\Windows\Start Menu\Programs\Startup")
    except (ValueError, TypeError, OSError):
        pass
    
    valid_folders: List[Path] = []
    seen_paths: Set[str] = set()
    for c in candidates:
        try:
            if c and c.is_dir() and not c.is_symlink() and not is_protected_path(c):
                resolved_str: str = os.path.normpath(str(c))
                if resolved_str not in seen_paths:
                    seen_paths.add(resolved_str)
                    valid_folders.append(c)
        except (OSError, RuntimeError, PermissionError):
            continue
    _FOLDERS_CACHE = valid_folders
    return valid_folders


def _process_folder_entry(entry: os.DirEntry) -> Optional[StartupEntry]:
    """Valida una entrada de archivo de inicio y lo convierte a objeto `StartupEntry`."""
    if entry is None or not isinstance(entry, os.DirEntry) or entry.path in _FOLDER_SCAN_PROCESS_CACHE: 
        return None
    
    try:
        if not entry.is_file() or entry.is_symlink() or len(entry.path) > MAX_PATH_LIMIT:
            _FOLDER_SCAN_PROCESS_CACHE[entry.path] = False
            return None
            
        if entry.name.upper() in RESERVED_DEVICE_NAMES:
            _FOLDER_SCAN_PROCESS_CACHE[entry.path] = False
            return None

        _, ext = os.path.splitext(entry.name)
        if not ext or ext.lower() not in EXECUTABLE_EXTS:
            _FOLDER_SCAN_PROCESS_CACHE[entry.path] = False
            return None
            
        path_obj: Optional[Path] = _safe_path_factory(entry.path)
        if not path_obj or not is_safe_to_modify(path_obj) or not _is_safe_path_structure(path_obj):
            _FOLDER_SCAN_PROCESS_CACHE[entry.path] = False
            return None
            
        _FOLDER_SCAN_PROCESS_CACHE[entry.path] = True
        return StartupEntry(name=path_obj.stem, command=str(path_obj), source="carpeta")
    except (OSError, PermissionError, ValueError, TypeError, AttributeError):
        return None


def entries_from_folders(folders: Optional[Iterable[Path]] = None) -> StartupEntries:
    """Escanea las carpetas de inicio identificando ejecutables de forma segura."""
    scan_folders = folders if folders is not None else startup_folders()
    if not isinstance(scan_folders, Iterable): return []
    results: StartupEntries = []
    
    for folder in scan_folders:
        if not isinstance(folder, Path): continue
        try:
            with os.scandir(folder) as it:
                while True:
                    try:
                        entry = next(it, None)
                        if entry is None: break
                        item = _process_folder_entry(entry)
                        if item: results.append(item)
                    except (OSError, PermissionError):
                        continue
        except (OSError, PermissionError):
            continue
    return results


def _is_path_syntax_safe(path_str: str) -> bool:
    """Realiza una validación elemental de sintaxis para rutas provenientes del registro."""
    if not isinstance(path_str, str): return False
    clean_path: str = path_str.strip(' "')
    if not clean_path or "\0" in clean_path or ("\\" not in clean_path and "/" not in clean_path):
        return False
    if len(clean_path) > MAX_PATH_LIMIT or ".." in clean_path or any(c in clean_path for c in SUSPICIOUS_CHARS):
        return False
    if clean_path.startswith((r"\\", r"//")):
        return False
    return True


def _is_valid_registry_path(path_str: str) -> bool:
    """Verifica si la ruta extraída del registro es segura y cumple con las restricciones de protección."""
    if path_str in _REGISTRY_PATH_VALIDATION_CACHE: return _REGISTRY_PATH_VALIDATION_CACHE[path_str]
    
    if not isinstance(path_str, str) or not _is_path_syntax_safe(path_str): return False
    if any(c in path_str for c in "&|><^!{}[]"): return False
    
    if path_str in _EXCLUDED_PATH_CACHE: return False
        
    try:
        clean_str: str = path_str.strip(' "')
        if any(c in clean_str for c in SUSPICIOUS_CHARS):
            _REGISTRY_PATH_VALIDATION_CACHE[path_str] = False
            return False
            
        target = _safe_path_factory(clean_str)
        if not target or target.stem.upper() in RESERVED_DEVICE_NAMES:
            _REGISTRY_PATH_VALIDATION_CACHE[path_str] = False
            return False
        
        if is_protected_path(target) or not _is_safe_path_structure(target):
            _EXCLUDED_PATH_CACHE.add(path_str)
            _REGISTRY_PATH_VALIDATION_CACHE[path_str] = False
            return False
        
        _REGISTRY_PATH_VALIDATION_CACHE[path_str] = True
        return True
    except (OSError, ValueError, RuntimeError, TypeError, AttributeError, PermissionError):
        _REGISTRY_PATH_VALIDATION_CACHE[path_str] = False
        return False


def _is_registry_entry_safe(name: str, command: str, seen: Set[str]) -> bool:
    """Verifica la integridad de la entrada de registro y evita duplicados en la lista final."""
    if not isinstance(name, str) or not isinstance(command, str): return False
    
    clean_name, clean_cmd = name.strip(), command.strip()
    cmd_key = clean_cmd.strip(' "')
    if cmd_key not in _NORM_PATH_CACHE:
        try:
            _NORM_PATH_CACHE[cmd_key] = os.path.normcase(os.path.normpath(cmd_key))
        except (ValueError, TypeError):
            _NORM_PATH_CACHE[cmd_key] = cmd_key
        
    norm_key = _NORM_PATH_CACHE[cmd_key]
    if not clean_name or not clean_cmd or norm_key in seen: return False
    if any(c in clean_cmd for c in SUSPICIOUS_CHARS + "&|><^!{}[]"): return False
    if len(clean_cmd) > MAX_PATH_LIMIT or any(ord(c) < MIN_PRINTABLE_ASCII for c in clean_cmd) or "\0" in clean_cmd: return False
    
    if not _is_valid_registry_path(clean_cmd): return False
    
    seen.add(norm_key)
    return True


def parse_registry_csv(csv_text: str, source: str = "registro", seen_commands: Optional[Set[str]] = None) -> StartupEntries:
    """Procesa el CSV generado por PowerShell para construir la lista de `StartupEntry`."""
    if not isinstance(csv_text, str) or not csv_text.strip(): return []
        
    parsed_entries: StartupEntries = []
    seen = seen_commands if seen_commands is not None else set()
    
    try:
        f: io.StringIO = io.StringIO(csv_text.strip())
        reader: csv.DictReader = csv.DictReader(f)
        
        if reader.fieldnames is None or not {"Name", "Value"}.issubset(set(reader.fieldnames)): 
            return []
        
        for row in reader:
            if not isinstance(row, dict): continue
            raw_name = row.get("Name")
            raw_cmd = row.get("Value")
            
            if raw_name is None or raw_cmd is None:
                continue
            
            clean_name, clean_cmd = str(raw_name).strip(), str(raw_cmd).strip()
            if not clean_name or not clean_cmd or len(clean_cmd) > MAX_PATH_LIMIT:
                continue

            if _is_registry_entry_safe(clean_name, clean_cmd, seen):
                try:
                    parsed_entries.append(StartupEntry(name=clean_name, command=clean_cmd, source=source))
                except (ValueError, TypeError, AttributeError):
                    continue
                
    except (csv.Error, ValueError, TypeError, AttributeError, OSError):
        return []
    return parsed_entries


def entries_from_registry(keys: RegistryKeySet = REGISTRY_RUN_KEYS, seen_commands: Optional[Set[str]] = None) -> StartupEntries:
    """Consulta el registro de Windows via PowerShell para obtener programas de inicio."""
    if os.name != "nt": return []
    
    safe_keys = [k for k in keys if k in VALID_RUN_KEYS]
    if not safe_keys:
        return []
    
    keys_formatted = ", ".join([f"'{k}'" for k in safe_keys])
    powershell_script = f"""
    $ErrorActionPreference = 'SilentlyContinue'
    try {{
        foreach ($path in @({keys_formatted})) {{
            $item = Get-ItemProperty -LiteralPath $path -ErrorAction SilentlyContinue
            if ($item) {{
                $item.PSObject.Properties | Where-Object {{ $_.Name -notmatch '^PS' -and $null -ne $_.Value }} | 
                Select-Object @{{Name='Name';Expression={{$_.Name}}}}, @{{Name='Value';Expression={{
                    $cmd = [string]$_.Value;
                    if ($cmd -match '[&|<>;\\^!{{}}\\[\\]]') {{ "" }} else {{ $cmd }}
                }}}}
            }}
        }} | ConvertTo-Csv -NoTypeInformation
    }} catch {{ }}
    """
    
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", powershell_script],
            capture_output=True, text=True, timeout=8, check=False
        )
        if proc and proc.returncode == 0 and proc.stdout:
            return parse_registry_csv(proc.stdout, seen_commands=seen_commands)
    except (subprocess.TimeoutExpired, OSError, Exception):
        pass
    return []


def list_startup_entries() -> StartupEntries:
    """Genera una lista unificada de todos los programas encontrados, utilizando caché."""
    global _FULL_SCAN_CACHE
    if _FULL_SCAN_CACHE is not None: return _FULL_SCAN_CACHE

    seen_cmds: Set[str] = set()
    results: StartupEntries = []
    
    for entry in entries_from_folders():
        seen_cmds.add(entry._norm_key)
        results.append(entry)
            
    results.extend(entries_from_registry(seen_commands=seen_cmds))
            
    _FULL_SCAN_CACHE = results
    return _FULL_SCAN_CACHE


def estimate_impact(entries: Iterable[StartupEntry] | None) -> str:
    """Calcula el impacto estimado en el tiempo de arranque según el conteo de elementos."""
    count: int = 0
    if entries is not None:
        try:
            count = sum(1 for _ in entries)
        except (TypeError, AttributeError):
            count = 0
            
    if count <= 5: return "ok"
    if count <= 10: return "info"
    if count <= 18: return "warning"
    return "danger"


def summarize(entries: Optional[Sequence[StartupEntry]] = None) -> List[str]:
    """Genera una vista textual unificada de los resultados del escaneo."""
    entries_list: Sequence[StartupEntry] = entries if entries is not None else list_startup_entries()
    total_count: int = len(entries_list)
        
    lines: List[str] = [f"Programas que arrancan con el sistema: {total_count}"]
    impact_level: str = estimate_impact(entries_list)
    impact_messages: Dict[str, str] = {
        "ok": "Arranque liviano: no hay mucho para ganar acá.",
        "info": "Cantidad normal de programas al inicio.",
        "warning": "Bastantes programas al inicio; revisá si los usás todos.",
        "danger": "Muchos programas al inicio: es probable que el arranque sea lento.",
    }
    lines.append(impact_messages.get(impact_level, ""))
    
    if total_count > 0:
        lines.append("")
        for entry in entries_list:
            lines.append(f"  {entry.name:<28} [{entry.source}]")
            if entry.executable:
                lines.append(f"      {entry.executable}")
        lines.extend(["", HOW_TO_DISABLE])
    return lines
