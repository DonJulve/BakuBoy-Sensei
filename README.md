# BakuBoy-Sensei — Bot de Coleccionismo y Dashboard Web

Asistente personal de viaje por Telegram + **Dashboard Web** diseñado para **caza de coleccionismo en Japón** (**Bakugan / BakuTech** y **Nintendo**) durante el viaje del **16 de diciembre de 2026 al 2 de enero de 2027**.

Está optimizado para ejecutarse 24/7 en una **Raspberry Pi 5 (ARM64)** mediante **Docker Compose**, con dos servicios principales (más un tercer servicio opcional de **IA local con Ollama**) sobre la misma base de datos **SQLite (modo WAL)**:
1. `bakuboy-sensei-bot`: Bot de Telegram en **long polling** + planificador `APScheduler` en `Asia/Tokyo` (con registro automático de comandos en el menú `/`).
2. `bakuboy-sensei-web`: Dashboard Web en **FastAPI** (`http://<IP-RPi>:8080`) sincronizado con el bot y capaz de enviarle notificaciones.
3. `ollama` *(opcional, perfil `local-ai`)*: Motor de IA local para reconocimiento de fotos y traductor sin depender de cuotas externas.

---

## Propósito y Funcionalidades

1. **Evaluador rápido de precios (`/p` o texto directo + `/eur` + Botones Inline)**
   - Convierte precios de yenes (`JPY`) a euros (`EUR`) (y viceversa con `/eur`) consultando `https://open.er-api.com/v6/latest/JPY` con **caché de 6 horas** (en memoria y SQLite) y fallback resiliente.
   - Calcula **Tax-Free (sistema de reembolso en aeropuerto desde nov 2026)**: aplica en compras `>= 5.500 ¥` (IVA incluido) en la misma tienda/día; muestra el importe a pagar en caja (100%) y el reembolso estimado (~10%) al salir en el aeropuerto.
   - Búsqueda difusa en tu `wishlist` con veredicto (`[CHOLLO]` / `[PRECIO JUSTO]` / `[CARO]`).
   - **Botones interactivos:** permite marcar como **Comprado** o **Añadir a wishlist** en un solo toque sin volver a escribir.
   - **Enlaces directos de mercado JP:** genera enlaces de búsqueda en **JPFans** (proxy de Mercari/Yahoo/Rakuten), **Mandarake**, **Suruga-ya**, **Mercari JP** y **Yahoo! Auctions JP** para contrastar precios reales al instante.

2. **Gestión de Wishlist, Estado, Categorías y Presupuesto**
   - Soporta estado del artículo (`CIB`, `Suelto`, `Junk` o `Cualquiera`).
   - `/comprados` para revisar lo ya adquirido y evitar compras duplicadas.
   - Control de gasto acumulado, **desglose por categoría** (`BakuTech`, `Bakugan`, `Nintendo`, `Otros`) y presupuesto restante (`BUDGET_EUR`).

3. **Geofencing, Tiendas Visitadas y Notas**
   - Al enviar tu ubicación en Telegram, calcula con **Haversine** las **3 tiendas más cercanas** con distancia, horario y enlace directo a **Google Maps**.
   - `/tiendas [ciudad]` y `/visitada <nombre>` (además de botones inline) para marcar/desmarcar tiendas visitadas, sincronizado con la web.
   - `/japones` con glosario de etiquetas de segunda mano (*未開封*, *完品*, *箱説あり*, *ジャンク*, *免税*, etc.).

4. **Alertas Proactivas y Resiliencia DevOps**
   - Resumen automático diario a las **08:00 JST** del **18 dic 2026 al 2 ene 2027** (ciudad, tiendas del día, recordatorio de pasaporte/*Visit Japan Web* para Tax-Free, aviso especial del 30 dic, horarios reducidos/cierres del 31 dic al 2 ene y **recordatorio de reembolso Tax-Free en el aeropuerto** el 2 ene).
   - Aviso de cierre a las **19:00 JST** (1 hora antes del cierre habitual de tiendas).
   - Balance automático del día a las **22:00 JST** (y bajo demanda con `/resumen`) con compras del día, desglose por categoría y presupuesto restante.
   - Alertas automáticas de presupuesto bajo (< 20% restante) y recordatorios puntuales bajo demanda (`/recordatorio`).
   - **Aviso de arranque:** notifica por Telegram si la Raspberry Pi se reinicia.
   - **Auto-backup SQLite:** envía `hunter.db` por Telegram cada 2 días a las 23:30 JST (y bajo demanda con `/backup`).

5. **Dashboard Web (`bakuboy-sensei-web`)**
   - Barra de progreso del presupuesto con **desglose por categoría**, wishlist interactiva (con filtro y **edición**), historial de compras **agrupado por ticket/lote (`#T1`, `#T2`...)** con **subida y visor de fotos de tickets** almacenadas en `./data/receipts/`, **deshacer compra**, borrar individual y **vaciar compras**.
   - **Encargos de Amigos y Deudas:** sección dedicada para apuntar qué buscar para cada amigo, registrar sus compras (también seleccionables dentro del modal **`+ Compra`** de cada tienda y visibles en el **Historial de Compras** con etiqueta `Amigo`), ver cuánto te debe cada uno en JPY/EUR y saldar deudas en 1 clic.
   - **Reconocimiento de productos por foto (IA):** sube una foto desde **cámara o galería** en móvil/PC para identificar Bakugan/BakuTech/Nintendo, obtener **rango de precio medio orientativo online en Japón** (con **Google Search Grounding** y enlaces a fuentes consultadas cuando Gemini los devuelve), cruce automático con tu wishlist y encargos de amigos, y botones rápidos de compra/alta.
   - **Traductor bidireccional ES ↔ JP (IA):** integrado en el modal **"Guía JP / Traductor"** con selector `Auto (ES ↔ JP)`, `ES → JP` y `JP → ES` (soporta español, kanji/kana y romaji), lectura en romaji, copia rápida y modo **Pantalla grande** para enseñar al dependiente.
   - Evaluador rápido, **conversores bidireccionales `JPY ↔ EUR`**, **calculadora de Carrito Tax-Free** (`>= 5.500 ¥`), **sección Tax-Free para el Aeropuerto** (reembolso estimado, checklist de salida, **checklist de maleta de vuelta** y toggle `[TF]` por compra), filtro/búsqueda de tiendas, **atajos de Google Maps "Cerca en Maps"** (Hard Off, Book Off, Suruga-ya, Mandarake), **tiendas visitadas tachadas** (con switch **Ocultar visitadas**), **notas personales por tienda** y **itinerario completo desplegable**.
   - **Reloj dual `JP / ES`** en la cabecera, botones para enviar itinerario/balance al bot, **exportar a Excel (`.xlsx`)**, descargar **Backup (`.db`)** y **Restaurar (`.db`)**.
   - Diseño **totalmente responsive para móvil**, modales y notificaciones *toast* en tema oscuro, y protección opcional por contraseña (`WEB_PASSWORD` en `.env`).

6. **IA Híbrida (Gemini Vision + Respaldo Local con Ollama)**
   - Configurable mediante `AI_PROVIDER` (`auto`, `gemini` o `ollama`).
   - En modo `auto`, utiliza la API gratuita de **Gemini** (con autodescubrimiento de modelos y Google Search Grounding) y, si se agota la cuota (`429`) o falla el servicio (`503`), hace **fallback automático a Ollama local**.
   - En modo `ollama`, funciona **100% en local** sin cuotas ni claves externas.

---

## Arquitectura y Estructura del Proyecto

```text
BakuBoy-Sensei/
├── core.py               # Lógica compartida (SQLite WAL, caché FX, Haversine, evaluador)
├── bot.py                # Bot de Telegram (long polling, inline buttons, APScheduler)
├── web.py                # Servidor FastAPI + API REST para el Dashboard Web
├── templates/
│   └── index.html        # Interfaz web oscura responsive
├── Dockerfile            # Imagen python:3.12-slim (ARM64) con tzdata en Asia/Tokyo
├── docker-compose.yml    # Servicios bot, web y perfil opcional local-ai (Ollama)
├── requirements.txt      # Dependencias Python
├── .env.example          # Plantilla de variables de entorno
├── stores.json           # Catálogo de tiendas clave
├── itinerary.json        # Ruta diaria del 16 dic 2026 al 2 ene 2027
├── static/               # Icono personalizado
└── data/                 # Volumen persistente con hunter.db y receipts/ (fotos de tickets)
```

---

## Guía de Comandos en Telegram

> **Seguridad:** El bot ignora cualquier usuario distinto a `ALLOWED_USER_ID`.

| Comando / Acción | Descripción | Ejemplo |
| :--- | :--- | :--- |
| `/start` o `/help` | Menú de bienvenida y comandos. | `/start` |
| `/p <nombre> <yenes>` | Evalúa precio, Tax-Free (reembolso aeropuerto), links y botones rápidos. | `/p Helios MK 2 4800` |
| `<nombre> <yenes>` | Atajo directo sin escribir `/p`. | `GameBoy Micro 15000` |
| `/eur <importe>` | Convierte euros (EUR) a yenes (JPY). | `/eur 50` |
| `/yen <importe>` | Convierte yenes (JPY) a euros (EUR). | `/yen 12000` |
| `/taxfree` | Resumen de compras Tax-Free y reembolso en aeropuerto. | `/taxfree` |
| `/add <cat> [CIB\|Suelto\|Junk] <nombre> <max_jpy>` | Añade objetivo a la wishlist. | `/add Nintendo CIB Pokemon Esmeralda 12000` |
| `/comprado <id_o_nombre> <jpy>` | Registra compra de la wishlist y actualiza presupuesto. | `/comprado 1 4200` |
| `/compra <cat> [CIB\|Suelto\|Junk] <nombre> <jpy>` | Registra una compra directa fuera de la wishlist. | `/compra BakuTech Suelto Leonidas 3500` |
| `/lista` | Wishlist pendiente y presupuesto restante. | `/lista` |
| `/comprados` | Historial de artículos ya comprados. | `/comprados` |
| `/presupuesto [eur]` | Consulta o modifica tu presupuesto total en EUR. | `/presupuesto 1500` |
| `/borrar <id>` | Elimina un artículo por ID. | `/borrar 3` |
| `/hoy [YYYY-MM-DD]` | Itinerario, tiendas y avisos del día. | `/hoy` o `/hoy 2026-12-30` |
| `/resumen [YYYY-MM-DD]` | Balance de compras, categorías, presupuesto y tiendas visitadas. | `/resumen` |
| `/tiendas [ciudad]` | Lista tiendas de una ciudad con botones para marcar visitadas. | `/tiendas Osaka` |
| `/visitada <nombre>` | Marca o desmarca una tienda como visitada. | `/visitada Mandarake Grand Chaos` |
| `/comparar [nombre]` | Enlaces de comparativa (incluye JPFans; por defecto `Helios MK 2`). | `/comparar Helios MK 2` |
| `/encargo <amigo> <artículo> [max_jpy]` | Añade un pedido para un amigo. | `/encargo Carlos Pokemon Cristal 8000` |
| `/encargos [amigo]` | Lista encargos pendientes y cuánto te deben. | `/encargos` |
| `/encargo_comprado <id> <jpy>` | Marca un encargo como comprado y suma la deuda. | `/encargo_comprado 1 6500` |
| `/encargo_pagado <id_o_amigo>` | Marca la deuda de un amigo como saldada. | `/encargo_pagado Carlos` |
| `/recordatorio <tiempo> <texto>` | Alerta puntual en hora JST (`30m`, `2h`, `14:30`). | `/recordatorio 30m Revisar vitrina` |
| `/japones` | Glosario de etiquetas japonesas en tienda. | `/japones` |
| `/frases` | Frases útiles en japonés para enseñar al dependiente. | `/frases` |
| `/traducir <texto>` | Traductor bidireccional Español ↔ Japonés (soporta romaji). | `/traducir ¿Tienen este Bakugan con caja?` |
| `/backup` | Envía una copia de `hunter.db` por Telegram. | `/backup` |
| **Enviar Ubicación** | Las 3 tiendas más cercanas con Google Maps. | *(Clip -> Ubicación)* |
| **Enviar Foto** | Identifica el producto por imagen + precio estimado online (si escribes `ticket`, `T1` o `#5` al pie, la guarda como ticket en `./data/receipts/`). | *(Adjuntar foto)* |

---

## Tutorial de Despliegue en Raspberry Pi 5

### 1. Requisitos previos
- **Raspberry Pi 5** (ARM64) con **Docker y Docker Compose**:
  ```bash
  curl -fsSL https://get.docker.com | sh
  sudo usermod -aG docker $USER
  ```
- **Bot Token** de [@BotFather](https://t.me/BotFather) y tu **User ID** de [@userinfobot](https://t.me/userinfobot).

### 2. Clonar el repositorio en la Raspberry Pi 5
```bash
git clone https://github.com/DonJulve/BakuBoy-Sensei.git
```

### 3. Configurar `.env`
```bash
cd BakuBoy-Sensei
cp .env.example .env
nano .env
```
Rellena `TELEGRAM_BOT_TOKEN`, `ALLOWED_USER_ID`, `BUDGET_EUR`, `WEB_PORT` (por defecto `8080`) y opcionalmente `WEB_PASSWORD`.

Para activar el **reconocimiento por foto y el traductor IA**, configura al menos una de estas opciones en `.env`:
- **Opción A — Gemini API (gratis en [Google AI Studio](https://aistudio.google.com/apikey)):**
  ```env
  AI_PROVIDER=auto
  GEMINI_API_KEY=AQ...tu_clave...
  GEMINI_MODEL=gemini-2.5-flash
  ```
- **Opción B — IA Local con Ollama (sin cuotas ni dependencias externas):**
  ```env
  AI_PROVIDER=ollama        # o 'auto' para usarlo como respaldo de Gemini
  OLLAMA_URL=http://ollama:11434
  OLLAMA_VISION_MODEL=qwen2.5vl:3b
  OLLAMA_TEXT_MODEL=qwen2.5:3b
  ```
  *(Si ejecutas Ollama en otro PC de tu red en lugar de en la Raspberry Pi, pon `OLLAMA_URL=http://<IP-DEL-PC>:11434`).*

### 4. Construir y levantar los servicios (script automático)
Puedes usar el script incluido `deploy.sh`, que comprueba `.env`, actualiza desde Git, levanta los contenedores y (si configuraste `OLLAMA_URL=http://ollama:11434` o pasas `--local-ai`) descarga automáticamente los modelos de Ollama:

```bash
chmod +x deploy.sh
./deploy.sh
```

Opciones útiles del script:
- `./deploy.sh --local-ai`: fuerza el despliegue con Ollama local en Docker.
- `./deploy.sh --no-pull`: despliega sin hacer `git pull`.

*(También puedes levantarlo manualmente con `docker compose up -d --build` o `docker compose --profile local-ai up -d --build`).*

### 5. Verificar funcionamiento
```bash
docker compose ps
docker compose logs -f
```
- **Telegram:** envía `/start` a tu bot.
- **Web Dashboard:** abre `http://<IP-DE-TU-RASPBERRY>:8080` en el navegador (o usa **Tailscale** para acceder de forma segura desde Japón sin abrir puertos).

---

## Mantenimiento
- **Reiniciar:** `docker compose restart`
- **Actualizar desde GitHub:**
  ```bash
  cd BakuBoy-Sensei
  git pull
  docker compose up -d --build
  ```
- **Backup / Restore:** desde los botones de la web (**Backup (.db)** / **Restaurar (.db)**), con `/backup` en Telegram o copiando `data/hunter.db`.
