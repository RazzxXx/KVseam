# AGENTS.md

Guía operativa mínima para agentes que trabajen en `kvseam`.

## Boot Sequence

Antes de editar cualquier archivo:
1. Lee [`ARCHITECTURE.md`](ARCHITECTURE.md).
2. Lee [`ROADMAP.md`](ROADMAP.md) e identifica el hito activo y su DoD.
3. Si tocas contratos HTTP/SSE, revisa [`docs/PAYLOAD_CONTRACTS.md`](docs/PAYLOAD_CONTRACTS.md).

## Leyes Innegociables

1. **Fail-open obligatorio:** el proxy jamás debe corromper tráfico ni romper streaming SSE. Ante cualquier error interno de análisis o almacenamiento, reenvía los bytes originales intactos.
2. **Honestidad métrica:** distingue siempre entre conteo exacto de tokens (tokenizer conocido) y estimación. Nunca inventes cifras en `README.md`, tests ni `benchmarks/`.
3. **Cero sobreingeniería:** mantén el core (`models`, `store`, `analyzer`) apoyado en `stdlib`. No agregues dependencias nuevas a `pyproject.toml` sin aprobación explícita del usuario.
4. **Paridad de verificación:** ningún hito ni tarea se declara completa hasta ejecutar `./tools/gate.sh` y verlo 100% en verde.
5. **Regla de Git:** usa commits atómicos estilo Conventional Commits (`feat:`, `fix:`, `test:`, `docs:`, `chore:`). **PROHIBIDO ejecutar `git push` sin confirmación explícita del usuario.**

## Flujo de Trabajo

- Respeta estrictamente la jerarquía de capas verificada por `python tools/check_arch.py`.
- Mantén tipado explícito en `src/` (`disallow_untyped_defs = true`).
- Corre `./tools/gate.sh` antes de cerrar cada hito o cambio relevante.
