

# Crix — Asistente de Voz con IA para Escritorio Linux

> **Documentación completa:** Consulta [PROJECT.md](PROJECT.md) para obtener información detallada sobre la arquitectura, la API y la guía de desarrollo.

![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green?style=for-the-badge)
![Platform](https://img.shields.io/badge/Platform-Linux-FCC624?style=for-the-badge&logo=linux&logoColor=black)
![LiveKit](https://img.shields.io/badge/Powered%20by-LiveKit-00BCD4?style=for-the-badge&logoColor=black)
![Tavily](https://img.shields.io/badge/Web%20Search-Tavily-blue?style=for-the-badge)
![Status](https://img.shields.io/badge/Status-Beta-yellow?style=for-the-badge)

---

## Características

- 🎙️ **Interacción de voz en tiempo real** — Habla con Crix de forma natural
- ⌨️ **Control del teclado** — Escribe texto y presiona atajos por voz
- 🖱️ **Control del ratón** — Mueve, haz clic y desplázate por cualquier lugar
- 🪟 **Ventanas y Espacios de Trabajo** — Cambia de espacio de trabajo y enfoca ventanas
- 🌐 **Automatización del navegador** — Tareas web mediante lenguaje natural
- 🧠 **Memoria persistente** — Recuerda las preferencias entre sesiones
- 🔍 **Búsqueda web en vivo** — Información actualizada a través de Tavily
- 🔇 **Cancelación de ruido** — Filtrado de audio inteligente

---

## Inicio Rápido

### 1. Instalar Dependencias del Sistema

```bash
# Ubuntu/Debian
sudo apt install ydotool wl-clipboard grim xdotool tesseract-ocr portaudio19-dev

# Enable ydotool daemon
sudo systemctl enable --now ydotoold
```

### 2. Clonar e Instalar

```bash
git clone https://github.com/Aerex0/Crix.git
cd Crix
uv sync
```

### 3. Configurar

```bash
cp .env.example .env
```

Edita `.env` con tus credenciales:
```env
LIVEKIT_URL=wss://your-project.livekit.cloud
LIVEKIT_API_KEY=your_api_key
LIVEKIT_API_SECRET=your_api_secret
TAVILY_API_KEY=your_tavily_key

# For browser automation (choose one):
OPENAI_API_KEY=sk-...     # Recommended
# ANTHROPIC_API_KEY=sk-ant-...
# GOOGLE_API_KEY=...
# OLLAMA_MODEL=llama3.1
```

### 4. Ejecutar

```bash
# With wake word (always-on) - say "hey livekit" to activate
nohup uv run src/agent.py dev > crix.log 2>&1 &

# Or without wake word (manual mode)
uv run src/agent.py console
```

---

## Uso

### Comandos de Voz

```
"Open Firefox"                    → Launch app
"Switch to workspace 3"           → Change desktop
"Type hello world"                → Type text
"Search Google for AI news"       → Browser search
"Check my Gmail"                  → Open Gmail via browser
"Add mouse to Amazon cart"        → Shopping automation
"What time is it?"                → Get current time
```

### Comandos de Memoria

```
"Remember that I prefer dark mode"    → Save preference
"What did I tell you about my name?"  → Search memory
```

---

## Configuración de la Palabra de Activación

Crix escucha **"hey livekit"** por defecto. Para usar una palabra de activación personalizada:

```bash
# Train custom model
uv run livekit-wakeword run configs/hey_crix.yaml

# Update .env
CRIX_WAKEWORD_MODEL_PATH=models/hey_crix.onnx
```

### Ejecutar al Iniciar (Opcional)

Crea `~/.config/systemd/user/crix.service`:
```ini
[Unit]
Description=Crix Voice Assistant

[Service]
ExecStart=/home/user/.local/bin/uv run /path/to/Crix/src/agent.py dev
WorkingDirectory=/path/to/Crix
Restart=on-failure

[Install]
WantedBy=default.target
```

Habilitar:
```bash
systemctl --user daemon-reload
systemctl --user enable --now crix
```

---

## Configuración

| Variable | Predeterminado | Descripción |
|----------|---------|-------------|
| `CRIX_WAKEWORD_ENABLED` | true | Habilitar palabra de activación |
| `CRIX_MEMORY_ENABLED` | true | Habilitar memoria |
| `CRIX_CHROME_PROFILE` | Default | Perfil de Chrome |

Consulta [PROJECT.md](PROJECT.md) para la referencia completa de configuración.

---

## Tecnologías

| Componente | Tecnología |
|---|---|
| Framework de Voz | [LiveKit Agents](https://docs.livekit.io/agents/) |
| STT | Deepgram Nova-3 |
| LLM | OpenAI GPT-4.1 Mini |
| TTS | ElevenLabs Turbo |
| VAD | Silero |
| Entrada | ydotool |
| Navegador | browser-use |
| Búsqueda Web | Tavily |

---

## Estructura del Proyecto

```
crix/
├── src/
│   ├── agent.py              # Entry point
│   ├── tools.py              # Voice tools
│   ├── config.py             # Configuration
│   ├── wakeword/             # Wake word detection
│   └── backends/             # System backends
├── models/                   # Wake word models
├── memory/                   # Session memory
├── MEMORY.md                 # Long-term memory
├── PROJECT.md               # Full documentation
└── pyproject.toml
```

---

## Licencia

MIT — Consulta el archivo [LICENSE](LICENSE).
