!def raises(fn)
    try:
        fn()
    except Exception:
        return True
    return False

!init: TIMEOUT = 3, strict = false
!table: r8-alpha

| # | слот |
|---|------|
| 1 | `!?TIMEOUT == 3` |
| 2 | `!?strict == False` |
| 3 | `!2 ** 12` |
| 4 | `!"x" * 4` |
| 5 | `!journal["a.v"] = prep__r8_alpha__1` |

!table: r8-beta

| # | слот |
|---|------|
| 1 | `!?journal["a.v"] == 4096` |
| 2 | `!?raises(lambda: prep__r8_alpha__1)` |
| 3 | `!"beta".upper()` |
| 4 | `!?all(n.startswith("prep__r8_beta") for n in globals() if n.startswith("prep__"))` |
| 5 | `!journal["b.done"] = True` |

!table: r8-gamma

| # | слот |
|---|------|
| 1 | `!?sorted(journal.keys()) == ["a.v", "b.done"]` |
| 2 | `!?raises(lambda: prep__r8_alpha__1)` |
| 3 | `!journal["a.v"] = 1` |
| 4 | `!?journal["a.v"] == 1` |
