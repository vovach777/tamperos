!init: TIMEOUT=0.3, strict=false
!table: t
| 1 | `!?raises(lambda: None) == False` |
| 2 | `!import time;; time.sleep(1)` |
| 3 | `!?TIMEOUT == 0.3` |
