# boot.py - STM32 上电引导（按住蓝色用户键 SW/PC13 上电或复位可进入安全模式直达 REPL，防变砖）

import machine
import pyb

try:
    _sw = machine.Pin("SW", machine.Pin.IN)
    if _sw.value() == 1:
        print("[SAFEBOOT] SW(PC13) held -> skip main.py, stay in REPL")
        pyb.main("")
except Exception:
    pass
