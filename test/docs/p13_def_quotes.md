!def g()
    t = '''# Заголовок

!def не команда
| a | `!1` |
текст без отступа
'''
    return len(t.splitlines())
!table: t
| 1 | `!g()` |
