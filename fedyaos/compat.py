"""Совместимость FedyaOS с CircuitPython 10.x (Zest).

В CircuitPython 10.0 удалён нестандартный ``sys.print_exception()`` — вместо
него используется ``traceback.print_exception()``. ``fedyalib.Logger.exception``
всё ещё вызывает ``sys.print_exception`` внутри ``try/except``, поэтому на
Zest 10 текст ошибки попадёт в журнал, а traceback — нет. FedyaOS печатает его
сама через :func:`print_exception`.

Модуль не открывает файлов, не создаёт HTTP-клиент и не трогает ``sys`` при
импорте: ``traceback`` подгружается лениво только при реальной ошибке.
"""

import sys

#: Значения ``sys.implementation.name``, которые считаются прошивкой Zest.
CIRCUITPYTHON_NAMES = ("circuitpython", "zest")


def runtime_info():
    """Вернуть ``(implementation_name, version_tuple)`` без исключений.

    На CPython 3.11 это, например, ``("cpython", (3, 11, 2))``; на
    CircuitPython 10.x — ``("circuitpython", (10, 0, 0))``. Если минимальный
    порт не предоставляет ``sys.implementation``, вернётся ``("", ())``.
    """
    implementation = getattr(sys, "implementation", None)
    if implementation is None:
        return "", ()
    name = str(getattr(implementation, "name", "") or "")
    raw = getattr(implementation, "version", None)
    version = ()
    if raw:
        try:
            version = tuple(int(part) for part in raw)
        except (TypeError, ValueError):
            version = ()
    return name, version


def runtime_version():
    """Вернуть версию Zest/CircuitPython строкой или ``None``.

    Спецификация ``fedyalib`` предполагает нумерацию Zest по версии
    CircuitPython, поэтому ``sys.implementation.version == (10, 0, 0)``
    означает Zest ``"10.0.0"``. Вне CircuitPython (host-тесты на CPython)
    возвращается ``None``: проверку ``min_zest_version`` нужно выполнять с
    явно переданной версией.
    """
    name, version = runtime_info()
    if not version or name not in CIRCUITPYTHON_NAMES:
        return None
    return ".".join(str(part) for part in version[:3])


def print_exception(error):
    """Напечатать traceback исключения на CircuitPython 10.x и 9.x.

    Сначала используется ``sys.print_exception`` (Zest 9), затем
    ``traceback.print_exception`` (Zest 10). Ошибка печати никогда не
    поднимается наружу: диагностика не должна ронять колонку.
    """
    printer = getattr(sys, "print_exception", None)
    if printer is not None:
        try:
            printer(error)
            return
        except Exception:
            pass
    try:
        import traceback

        traceback.print_exception(error)
    except Exception:
        pass


def log_exception(logger, message, error, *args):
    """Залогировать ERROR и гарантировать traceback на Zest 10.

    :param logger: объект с методом ``exception(message, error, *args)``
        (обычно ``ctx.log`` или ``get_logger(...)``)
    :param message: текст сообщения с ``{}`` под ``*args``
    :param error: объект исключения
    :param *args: дополнительные аргументы формата (до ``error``)
    """
    try:
        logger.exception(message, error, *args)
    except Exception:
        pass
    # На Zest 9 сам Logger печатает traceback через sys.print_exception и
    # повторять его не нужно; на Zest 10 функции нет — печатаем сами.
    if getattr(sys, "print_exception", None) is None:
        print_exception(error)
