"""Точка входа FedyaOS на диске CIRCUITPY (CircuitPython 10.x / Zest)."""

from fedyalib import get_logger
from fedyaos import create_kernel, log_exception


boot_log = get_logger("fedyaos.boot")
kernel = None
ctx = None

try:
    # create_kernel читает os.json, создаёт ctx через fedyalib и чистит .tmp.
    kernel = create_kernel()
    ctx = kernel.ctx
    # До ctx.run регистрируются системные хуки и загружаются только включённые
    # плагины; сбой одного плагина не прерывает загрузку остальных.
    kernel.start()
    ctx.run(tick_period=kernel.tick_period)
except KeyboardInterrupt:
    pass
except Exception as error:
    # log_exception гарантирует traceback на Zest 10, где удалён
    # sys.print_exception (внутри fedyalib он вызывается best-effort).
    log_exception(boot_log, "FedyaOS остановлена после фатальной ошибки запуска", error)
finally:
    try:
        if ctx is not None:
            # Сначала все плагины получают стандартный SHUTDOWN.
            ctx.shutdown()
    finally:
        if kernel is not None:
            # Затем вызываются teardown(), снимаются подписки и пишутся счётчики.
            kernel.close()
