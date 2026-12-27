# Architecture

`toknix` usa un layout `src/` con una jerarquía acíclica estricta de capas.

## Grafo de Capas Permitido

| Capa | Puede importar internamente de |
| --- | --- |
| `models` | *(ninguna)* |
| `store` | `models` |
| `analyzer` | `models`, `store` |
| `proxy` | `models`, `store` |
| `report` | `models`, `analyzer`, `store` |
| `cli` | `models`, `store`, `analyzer`, `proxy`, `report` |

```mermaid
flowchart TD
    cli --> proxy
    cli --> report
    cli --> analyzer
    cli --> store
    cli --> models
    report --> analyzer
    report --> store
    report --> models
    analyzer --> store
    analyzer --> models
    proxy --> store
    proxy --> models
    store --> models
```

## Aplicación Automática

`tools/check_arch.py` analiza el AST de `src/toknix/**/*.py` y falla con exit code `1` si detecta:
- Cualquier ciclo de importación entre módulos internos.
- Cualquier import que viole la tabla de capas anterior.
