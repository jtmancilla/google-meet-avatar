import json
import logging
import os
import time
from collections import deque
from datetime import datetime

from dotenv import load_dotenv

from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    StopResponse,
    TurnHandlingOptions,
    cli,
    function_tool,
    inference,
    llm,
)
from livekit.plugins import lemonslice

from gate import WakeWordGate
from notes import (
    build_notes_filename,
    extract_meet_code,
    render_notes_document,
    save_notes,
    transcript_from_chat_ctx,
)
from profiles import (
    get_voice_id,
    resolve_profile,
)

logger = logging.getLogger("meet-avatar")
logger.setLevel(logging.INFO)

load_dotenv()

# Sanitizar comillas residuales que inyectan algunos manejadores de contenedores (Podman/Docker)
for _k, _v in list(os.environ.items()):
    if _v and len(_v) >= 2 and ((_v[0] == '"' and _v[-1] == '"') or (_v[0] == "'" and _v[-1] == "'")):
        os.environ[_k] = _v[1:-1]

AGENT_NAME = "meet-bot"

# --- Configuración vía variables de entorno (ver .env.example) ---

GATE_ENABLED = os.getenv("AVATAR_GATE_ENABLED", "true").strip().lower() not in ("false", "0", "no")
GATE_NAME = os.getenv("AVATAR_NAME", "Tony")
GATE_WINDOW_S = float(os.getenv("AVATAR_ACTIVATION_WINDOW_S", "30"))
GATE_CLOSING_PHRASES = [
    p.strip()
    for p in os.getenv(
        "AVATAR_CLOSING_PHRASES",
        "gracias eso era todo,eso es todo,ya puedes irte",
    ).split(",")
    if p.strip()
]
GATE_AMBIENT_MAX_TURNS = int(os.getenv("AVATAR_AMBIENT_MAX_TURNS", "10"))
GATE_AMBIENT_LABEL = os.getenv(
    "AVATAR_AMBIENT_LABEL",
    "[conversación entre participantes, no dirigida a ti]",
)


# --- Notas de la sesión (tool send_summary) ---

SUMMARY_OUTPUT_DIR = os.getenv("SUMMARY_OUTPUT_DIR", "memoria")

DEFAULT_SUMMARY_INSTRUCTIONS = """Convierte la transcripción de una reunión en un documento de seguimiento que contiene ÚNICAMENTE:
1. Acciones acordadas
2. Decisiones tomadas
3. Pendientes de asignación

Reglas de procesamiento:
- IGNORA: saludos, small talk, contexto, explicaciones, opiniones, lluvia de ideas, preguntas abiertas, discusión repetida, información histórica, propuestas rechazadas.
- CONSERVA solo: acciones (compromisos explícitos como "Juan enviará la propuesta" o implícitos fuertes como "se acuerda revisar la arquitectura") y decisiones (finales y aceptadas, no propuestas).
- Normaliza cada acción a forma imperativa: "Juan revisará el modelo" -> "Revisar modelo".
- Asigna responsable por prioridad: dueño explícito > inferido de la discusión. Si la confianza es baja, escribe "Responsable: Pendiente de confirmar". No inventes nombres ni correos.
- Fecha límite solo si se mencionó explícitamente.
- Deduplica: fusiona acciones que se refieren al mismo entregable.
- Las acciones válidas sin dueño claro van a "Pendientes de asignación"; nunca las descartes.
- NO generes resúmenes, minutas, puntos de discusión, opiniones ni contexto. Ante la duda, omite en vez de inventar.

Formato de salida (Markdown, sin encabezado de documento — solo estas secciones):

## Acciones acordadas
- [ ] Acción — Responsable: <nombre o "Pendiente de confirmar">[ — Fecha: <fecha si existe>]

## Decisiones tomadas
- Decisión

## Pendientes de asignación
- [ ] Acción sin responsable

Si una sección queda vacía, escribe "- (ninguna)"."""

SUMMARY_INSTRUCTIONS = os.getenv("SUMMARY_INSTRUCTIONS", DEFAULT_SUMMARY_INSTRUCTIONS)


# Diagnostico de audio (opcional): con AVATAR_DEBUG_AUDIO=true el worker registra
# cada 10 s el nivel del audio que llega de la reunion y cada transcripcion final.
# Sirve para distinguir "la reunion entrega silencio" de "el STT no transcribe".
# OJO: escribe en los logs lo que se dice en la reunion; dejar apagado en uso normal.
DEBUG_AUDIO = os.getenv("AVATAR_DEBUG_AUDIO", "false").strip().lower() in ("true", "1", "yes")
DEBUG_AUDIO_DUMP_S = int(os.getenv("AVATAR_DEBUG_AUDIO_DUMP_S", "0"))


def install_audio_probe(session: AgentSession) -> None:
    import numpy as np

    audio_in = session.input.audio
    original = getattr(audio_in, "_enqueue", None)
    if original is None:
        logger.warning("audio probe: la entrada de audio no expone _enqueue; sin diagnostico")
        return

    stats = {"frames": 0, "peak": 0, "sumsq": 0.0, "samples": 0, "since": time.monotonic()}

    # Graba los primeros DEBUG_AUDIO_DUMP_S segundos del audio de la reunion para
    # poder probar el STT fuera de linea con el audio real.
    import wave
    from pathlib import Path

    dump = {"wav": None, "left": 0}
    if DEBUG_AUDIO_DUMP_S > 0:
        out_dir = Path(SUMMARY_OUTPUT_DIR)
        out_dir.mkdir(parents=True, exist_ok=True)
        dump_path = out_dir / f"debug-audio-{datetime.now().strftime('%Y%m%d-%H%M%S')}.wav"
        dump["wav"] = wave.open(str(dump_path), "wb")
        dump["wav"].setnchannels(1)
        dump["wav"].setsampwidth(2)
        dump["wav"].setframerate(16000)
        dump["left"] = DEBUG_AUDIO_DUMP_S * 16000
        logger.info("audio probe: grabando %ds de audio en %s", DEBUG_AUDIO_DUMP_S, dump_path)

    def probed(frame) -> None:
        try:
            data = np.frombuffer(frame.data, dtype=np.int16)
            if data.size:
                stats["frames"] += 1
                stats["peak"] = max(stats["peak"], int(np.abs(data.astype(np.int32)).max()))
                stats["sumsq"] += float(np.square(data.astype(np.float64)).sum())
                stats["samples"] += data.size
            if dump["wav"] is not None:
                dump["wav"].writeframes(data.tobytes())
                dump["left"] -= data.size
                if dump["left"] <= 0:
                    dump["wav"].close()
                    dump["wav"] = None
                    logger.info("audio probe: grabacion de audio terminada")
            now = time.monotonic()
            if now - stats["since"] >= 10:
                rms = (stats["sumsq"] / stats["samples"]) ** 0.5 if stats["samples"] else 0.0
                logger.info(
                    "AUDIO-PROBE frames=%d rate=%d peak=%d rms=%.0f -> %s",
                    stats["frames"], frame.sample_rate, stats["peak"], rms,
                    "SILENCIO" if stats["peak"] < 200 else "hay sonido",
                )
                stats.update(frames=0, peak=0, sumsq=0.0, samples=0, since=now)
        except Exception:
            logger.exception("audio probe failed")
        original(frame)

    audio_in._enqueue = probed

    @session.on("user_input_transcribed")
    def _on_transcript(ev) -> None:
        if ev.is_final:
            logger.info("STT-PROBE transcripcion final: %r", ev.transcript)

    logger.info("audio probe instalado (AVATAR_DEBUG_AUDIO=true)")


class GatedAgent(Agent):
    """Agente con modo de atención estilo wake-word (ver gate.py)."""

    def __init__(
        self,
        meet_code: str = "meeting",
        objective: str | None = None,
        gate_name: str | None = None,
        gate_aliases: list[str] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._gate = WakeWordGate(
            name=gate_name or GATE_NAME,
            aliases=gate_aliases,
            window_s=GATE_WINDOW_S,
            closing_phrases=GATE_CLOSING_PHRASES,
            ambient_max_turns=GATE_AMBIENT_MAX_TURNS,
            ambient_label=GATE_AMBIENT_LABEL,
        )
        self._ambient_ids: deque[str] = deque()
        self._meet_code = meet_code
        self._objective = objective

    async def stt_node(self, audio, model_settings):
        # Igual que el nodo por defecto; con AVATAR_DEBUG_AUDIO registra cada evento del STT.
        async for ev in Agent.default.stt_node(self, audio, model_settings):
            if DEBUG_AUDIO:
                text = ev.alternatives[0].text if getattr(ev, "alternatives", None) else ""
                logger.info("STT-EVENT %s %r", getattr(ev.type, "name", ev.type), text)
            yield ev

    async def on_user_turn_completed(self, turn_ctx, new_message) -> None:
        if DEBUG_AUDIO:
            logger.info("TURN-PROBE turno de usuario: %r", new_message.text_content)
        if not GATE_ENABLED:
            return

        transcript = (new_message.text_content or "").strip()
        if not transcript:
            raise StopResponse

        decision = self._gate.process(transcript)

        if decision.respond:
            new_message.content = [decision.text]
            return

        if not decision.closing:
            # Guardar el turno como contexto ambiental (con cap) y no responder.
            ambient_msg = self._chat_ctx.add_message(role="user", content=decision.text)
            self._ambient_ids.append(ambient_msg.id)
            while len(self._ambient_ids) > self._gate.ambient_max_turns:
                oldest = self._ambient_ids.popleft()
                self._chat_ctx.items = [
                    item for item in self._chat_ctx.items
                    if getattr(item, "id", None) != oldest
                ]
        raise StopResponse

    @function_tool
    async def send_summary(self) -> str:
        """Genera el documento de cierre de la sesión (acciones acordadas,
        decisiones tomadas y pendientes de asignación) a partir de toda la
        conversación escuchada, y lo guarda en un archivo. Úsala cuando alguien
        te pida el resumen, la nota o las conclusiones de la reunión."""
        logger.info("send_summary invoked (meet=%s)", self._meet_code)

        transcript = transcript_from_chat_ctx(self._chat_ctx)
        if not transcript.strip():
            return "Aún no tengo contenido de la reunión para resumir."

        summary_ctx = llm.ChatContext()
        summary_ctx.add_message(role="system", content=SUMMARY_INSTRUCTIONS)
        summary_ctx.add_message(
            role="user",
            content=f"Transcripción de la reunión:\n\n{transcript}",
        )

        summary_llm = inference.LLM(model="google/gemma-4-31b-it")
        response = await summary_llm.chat(chat_ctx=summary_ctx).collect()

        doc = render_notes_document(response.text, self._meet_code, objective=self._objective)
        path = save_notes(
            SUMMARY_OUTPUT_DIR,
            build_notes_filename(self._meet_code),
            doc,
        )
        logger.info("summary saved to %s", path)
        return f"Listo, guardé las notas de la sesión en {path}"


server = AgentServer()


@server.rtc_session(agent_name=AGENT_NAME)
async def entrypoint(ctx: JobContext):
    await ctx.connect()

    meta = json.loads(ctx.job.metadata) if ctx.job.metadata else {}
    meeting_url = meta.get("meeting_url")
    if not meeting_url:
        raise ValueError("meeting_url must be provided in job metadata")

    # Identificar si el dispatch envio un avatar o universidad especificos
    dispatch_avatar = meta.get("avatar") or meta.get("avatar_name")
    dispatch_uni = meta.get("universidad") or meta.get("university")

    # Resolver perfil (Single Source of Truth)
    req_avatar = dispatch_avatar or GATE_NAME
    req_uni = dispatch_uni or "UP"

    resolved_name, resolved_image, resolved_voice, resolved_instructions, resolved_aliases = resolve_profile(
        avatar_name=req_avatar,
        university=req_uni,
    )

    # 1. Nombre visible del bot:
    effective_name = meta.get("bot_name") or resolved_name

    # 2. Imagen del avatar:
    # Prioridad: override explicito en metadata -> imagen del perfil si se pidio avatar -> .env -> imagen del perfil por default
    if meta.get("avatar_image_url"):
        effective_image = meta["avatar_image_url"]
    elif dispatch_avatar:
        effective_image = resolved_image
    else:
        effective_image = os.getenv("LEMONSLICE_IMAGE_URL") or resolved_image

    if not effective_image:
        raise ValueError(
            "No se encontro imagen de avatar. Define avatar en dispatch o LEMONSLICE_IMAGE_URL en .env"
        )

    # 3. Voz TTS:
    # Prioridad: override explicito en metadata -> voz del perfil si se pidio avatar -> .env -> voz del perfil por default
    raw_override_voice = meta.get("tts_voice_id") or meta.get("voice")
    if raw_override_voice:
        effective_voice = get_voice_id(raw_override_voice)
    elif dispatch_avatar:
        effective_voice = resolved_voice
    else:
        effective_voice = get_voice_id(os.getenv("TTS_VOICE_ID")) if os.getenv("TTS_VOICE_ID") else resolved_voice

    # 4. Instrucciones / Prompt institucional:
    # Prioridad: override explicito en metadata -> prompt resuelto si se pidio uni/avatar -> .env -> prompt resuelto por default
    if meta.get("instructions"):
        effective_instructions = meta["instructions"]
    elif dispatch_uni or dispatch_avatar:
        effective_instructions = resolved_instructions
    else:
        effective_instructions = os.getenv("AGENT_INSTRUCTIONS") or resolved_instructions

    # Session ID (e.g. "sesion-03") — prefixed to meet code for notes filenames.
    session_id = meta.get("session_id")
    meet_code = extract_meet_code(meeting_url)
    if session_id:
        meet_code = f"s{session_id}-{meet_code}"

    logger.info(
        "entrypoint: name=%s image=%s voice=%s session=%s",
        effective_name, effective_image, effective_voice, session_id,
    )
    print(f"\n--- Sesion iniciada ---")
    print(f"  Avatar:      {effective_name}")
    print(f"  Imagen:      {effective_image}")
    print(f"  Voz ID:      {effective_voice}")
    print(f"  Universidad: {req_uni}")
    if session_id:
        print(f"  Sesion ID:   {session_id}")
    print(f"-----------------------\n")

    session = AgentSession(
        stt=inference.STT(
            model="deepgram/nova-2",
            language="es",
            extra_kwargs={"interim_results": False},
        ),
        llm=inference.LLM(model="google/gemma-4-31b-it"),
        tts=inference.TTS(
            model="cartesia/sonic-3",
            voice=effective_voice,
            language="es",
        ),
        turn_handling=TurnHandlingOptions(
            interruption={
                "resume_false_interruption": False,
            },
        ),
    )
    avatar = lemonslice.AvatarSession(
        agent_image_url=effective_image,
    )
    await avatar.start(session, room=ctx.room)

    await avatar.join_meeting(
        meeting_url,
        bot_name=meta.get("bot_name") or effective_name,
        listen_to_meeting_chat=meta.get("listen_to_meeting_chat", True),
    )
    room_options = avatar.room_options()
    if DEBUG_AUDIO:
        install_audio_probe(session)

    today = datetime.now()
    days = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    months = [
        "enero", "febrero", "marzo", "abril", "mayo", "junio",
        "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
    ]
    today_es = f"{days[today.weekday()]} {today.day} de {months[today.month - 1]} de {today.year}"
    instructions = (
        f"{effective_instructions}\n\n"
        f"La fecha de hoy es {today_es}. Úsala solo para ubicarte "
        "temporalmente; no la menciones a menos que te la pregunten."
    )
    agent = GatedAgent(
        instructions=instructions,
        meet_code=meet_code,
        objective=meta.get("objective"),
        gate_name=effective_name,
        gate_aliases=resolved_aliases,
    )

    await session.start(
        agent=agent,
        room=ctx.room,
        room_options=room_options,
    )


if __name__ == "__main__":
    cli.run_app(server)
