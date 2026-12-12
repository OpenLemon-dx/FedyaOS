"""FedyaOS — официальная ОС колонки «ФЕДЯ» поверх ``fedyalib``.

Пакет не читает файлы, не создаёт HTTP-клиент и не обращается к железу при
импорте. Инициализация выполняется явно через :func:`create_kernel` или
:func:`boot`.
"""

__version__ = "0.1.0"
FEDYAOS_VERSION = __version__
OS_ID = "fedyaos"

DEFAULT_TICK_PERIOD = 0.5
DEFAULT_PLUGINS_DIR = "plugins"

EVENT_UPDATE_CHECK_SUFFIX = "update_check"
EVENT_UPDATE_INSTALL_SUFFIX = "update_install"
EVENT_UPDATE_APPLIED_SUFFIX = "update_applied"
EVENT_UPDATE_ERROR_SUFFIX = "update_error"


def event_name(os_id, suffix):
    """Вернуть имя события ОС в форме ``"<os_id>:<suffix>"``."""
    prefix = str(os_id or OS_ID).strip()
    name = str(suffix or "").strip().lstrip(":")
    if not prefix or not name:
        raise ValueError("os_id и suffix события не должны быть пустыми")
    return prefix + ":" + name


def _join_path(base_dir, name):
    """Соединить пути без ``os.path`` (его нет в части портов CircuitPython)."""
    path = str(name)
    if not base_dir or path.startswith("/"):
        return path
    return str(base_dir).rstrip("/") + "/" + path


def _as_bool(value, default=False):
    """Преобразовать значение настройки/окружения в ``bool`` без сюрпризов."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def _error_text(error, limit=240):
    """Сделать компактную однострочную ошибку для JSON/события."""
    text = str(error).replace("\r", " ").replace("\n", " ").strip()
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


# Импорты внизу намеренно: подмодули используют константы выше, а циклического
# импорта не возникает. Сами подмодули не выполняют операций ввода-вывода.
from .plugin_manager import PluginError, PluginManager, get_plugin_manager
from .updater import Updater, cleanup_temporaries
from .kernel import FedyaOS, boot, create_kernel

__all__ = [
    "__version__",
    "FEDYAOS_VERSION",
    "OS_ID",
    "DEFAULT_TICK_PERIOD",
    "DEFAULT_PLUGINS_DIR",
    "EVENT_UPDATE_CHECK_SUFFIX",
    "EVENT_UPDATE_INSTALL_SUFFIX",
    "EVENT_UPDATE_APPLIED_SUFFIX",
    "EVENT_UPDATE_ERROR_SUFFIX",
    "event_name",
    "FedyaOS",
    "create_kernel",
    "boot",
    "PluginError",
    "PluginManager",
    "get_plugin_manager",
    "Updater",
    "cleanup_temporaries",
]
