# Toknix Installation Guide / Guía de instalación

[🇺🇸 English](#english) | [🇪🇸 Español](#espanol) | [README (EN)](../README.md) | [README (ES)](../README.es.md)

---

<a id="english"></a>
## English

This guide is written for first-time visitors installing **Toknix** on **macOS**, **Linux**, or **Windows**.

### Step 0 — What you need before starting

Toknix requires **Python 3.12 or newer**. Check what you already have:

- **macOS / Linux:**
  ```bash
  python3 --version
  ```
- **Windows (PowerShell):**
  ```powershell
  py --version
  ```

We recommend **`uv`** (fast Python & tool manager; it can also download Python 3.12 automatically if yours is older):

- **macOS / Linux:**
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```
- **Windows (PowerShell):**
  ```powershell
  irm https://astral.sh/uv/install.ps1 | iex
  ```

*(After installing `uv`, close and reopen your terminal so the `uv` and `uvx` commands are on your `PATH`. Prefer standard `pip`? Jump to Option B or Option C below.)*

### Option A — Try instantly without cloning (1 command from GitHub)

Run Toknix right away without creating a folder or editing your project:

```bash
uvx --from git+https://github.com/RazzxXx/toknix toknix --help
```

> **Note:** Once the first release is published to PyPI, this command will shorten to `uvx toknix --help`.

### Option B — Install permanently on your computer

Using `uv` (isolated global CLI, recommended):

```bash
uv tool install git+https://github.com/RazzxXx/toknix
```

Or using standard `pip`:

```bash
pip install git+https://github.com/RazzxXx/toknix
```

### Option C — First time cloning the full repository (demos, benchmarks, contributing)

1. Clone the repository:
   ```bash
   git clone https://github.com/RazzxXx/toknix.git
   ```
2. Enter the folder:
   ```bash
   cd toknix
   ```
3. Install dependencies:
   - **With `uv` (recommended):**
     ```bash
     uv sync --all-extras
     ```
   - **With standard `python` + `pip` (macOS / Linux):**
     ```bash
     python3 -m venv .venv
     source .venv/bin/activate
     pip install -e ".[dev,tokens]"
     ```
   - **With standard `python` + `pip` (Windows PowerShell):**
     ```powershell
     py -3.12 -m venv .venv
     .venv\Scripts\Activate.ps1
     pip install -e ".[dev,tokens]"
     ```
4. Verify everything works:
   - If you used `uv`:
     ```bash
     uv run toknix --version
     uv run toknix --help
     ```
   - If you activated `.venv`:
     ```bash
     toknix --version
     toknix --help
     ```

### Your first 30-second test

- **No GPU / no API key needed:** Open [`docs/demo/index.html`](demo/index.html) directly in your browser (or visit the [Live Demo](https://razzxxx.github.io/toknix/)).
- **Generate the 0-GPU mock benchmark suite (from the cloned repo):**
  ```bash
  uv run python benchmarks/run_scenarios.py --mode mock --output-dir /tmp/toknix_demo
  ```
- **If you have Ollama running locally:**
  ```bash
  toknix doctor --upstream http://127.0.0.1:11434 --model qwen2.5:3b --provider ollama
  ```

### Common issues

- **`command not found: toknix`:**
  - If you installed via `uv tool install`, run `uv tool update-shell` and reopen your terminal.
  - Inside a cloned repo using `uv`, prefix commands with `uv run toknix ...` (or call `.venv/bin/toknix` directly on macOS/Linux, `.venv\Scripts\toknix.exe` on Windows).
- **Python version is older than 3.12:**
  - Run `uv python install 3.12`, then retry `uv sync --python 3.12 --all-extras` or `uv tool install --python 3.12 git+https://github.com/RazzxXx/toknix`.
- **Windows PowerShell blocks `Activate.ps1`:**
  - Use `uv` directly (`uv sync --all-extras` and `uv run toknix ...`) so you do not need to activate a virtualenv script, or run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` first.

---

<a id="espanol"></a>
## Español

Esta guía está pensada para quien entra **por primera vez** a este repositorio y quiere instalar **Toknix** en **macOS**, **Linux** o **Windows**.

### Paso 0 — Qué necesitas antes de empezar

Toknix necesita **Python 3.12 o superior**. Revisa qué versión tienes instalada:

- **macOS / Linux:**
  ```bash
  python3 --version
  ```
- **Windows (PowerShell):**
  ```powershell
  py --version
  ```

Recomendamos **`uv`** (gestor rápido de Python y herramientas; incluso puede descargar Python 3.12 por ti si tienes una versión vieja):

- **macOS / Linux:**
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```
- **Windows (PowerShell):**
  ```powershell
  irm https://astral.sh/uv/install.ps1 | iex
  ```

*(Después de instalar `uv`, cierra y vuelve a abrir tu terminal para que `uv` y `uvx` queden disponibles en tu `PATH`. Si prefieres usar `pip` normal, salta a la Opción B o C.)*

### Opción A — Probarlo al instante sin clonar (1 comando desde GitHub)

Ejecuta Toknix directamente sin crear carpetas ni tocar tus proyectos:

```bash
uvx --from git+https://github.com/RazzxXx/toknix toknix --help
```

> **Nota:** Una vez publicado el primer release en PyPI, bastará con ejecutar `uvx toknix --help`.

### Opción B — Instalarlo de forma permanente en tu compu

Con `uv` (herramienta global aislada, recomendado):

```bash
uv tool install git+https://github.com/RazzxXx/toknix
```

O con `pip` tradicional:

```bash
pip install git+https://github.com/RazzxXx/toknix
```

### Opción C — Primera vez clonando el repo completo (demos, benchmarks o contribuir)

1. Clona el repositorio:
   ```bash
   git clone https://github.com/RazzxXx/toknix.git
   ```
2. Entra a la carpeta:
   ```bash
   cd toknix
   ```
3. Instala las dependencias:
   - **Con `uv` (recomendado):**
     ```bash
     uv sync --all-extras
     ```
   - **Con `python` + `pip` normal (macOS / Linux):**
     ```bash
     python3 -m venv .venv
     source .venv/bin/activate
     pip install -e ".[dev,tokens]"
     ```
   - **Con `python` + `pip` normal (Windows PowerShell):**
     ```powershell
     py -3.12 -m venv .venv
     .venv\Scripts\Activate.ps1
     pip install -e ".[dev,tokens]"
     ```
4. Verifica que todo jaló:
   - Si usaste `uv`:
     ```bash
     uv run toknix --version
     uv run toknix --help
     ```
   - Si activaste `.venv`:
     ```bash
     toknix --version
     toknix --help
     ```

### Tu primera prueba en 30 segundos

- **Sin GPU ni API keys:** Abre [`docs/demo/index.html`](demo/index.html) directamente en tu navegador (o entra a la [Demo interactiva](https://razzxxx.github.io/toknix/)).
- **Correr la suite mock sin GPU (desde el repo clonado):**
  ```bash
  uv run python benchmarks/run_scenarios.py --mode mock --output-dir /tmp/toknix_demo
  ```
- **Si tienes Ollama corriendo en tu compu:**
  ```bash
  toknix doctor --upstream http://127.0.0.1:11434 --model qwen2.5:3b --provider ollama
  ```

### Problemas comunes

- **`command not found: toknix`:**
  - Si instalaste con `uv tool install`, ejecuta `uv tool update-shell` y reabre tu terminal.
  - Dentro del repo clonado con `uv`, antepón `uv run toknix ...` (o ejecuta `.venv/bin/toknix` en macOS/Linux, `.venv\Scripts\toknix.exe` en Windows).
- **Versión vieja de Python (menor a 3.12):**
  - Ejecuta `uv python install 3.12` y vuelve a correr `uv sync --python 3.12 --all-extras` o `uv tool install --python 3.12 git+https://github.com/RazzxXx/toknix`.
- **Windows PowerShell bloquea `Activate.ps1`:**
  - Usa `uv` directamente (`uv sync --all-extras` y `uv run toknix ...`) para evitar scripts de activación, o habilita scripts locales con `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.
