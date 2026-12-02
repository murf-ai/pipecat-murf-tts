"""Murf AI text-to-speech service implementation."""

import asyncio
import base64
import json
import unicodedata
from typing import AsyncGenerator, Dict, Optional, Any, Literal, Tuple, Union

from loguru import logger
from pydantic import BaseModel, field_validator

from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    StartFrame,
    TTSAudioRawFrame,
    TTSStoppedFrame,
)
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TextAggregationMode, WebsocketTTSService
from pipecat.utils.tracing.service_decorators import traced_tts

# See .env.example for Murf configuration needed
try:
    from websockets.asyncio.client import ClientConnection, connect as websocket_connect
    from websockets.protocol import State
except ModuleNotFoundError as e:
    logger.error(f"Exception: {e}")
    raise Exception(f"Missing module: {e}")

# Pipecat 1.5+ disconnects websocket TTS services in stop() and cancel().
_BASE_DISCONNECTS_ON_STOP = "stop" in WebsocketTTSService.__dict__

# Falcon returns no timestamp frames for these locales.
_NO_WORD_TIMESTAMP_LANGUAGES = {"zh", "ja", "ko"}


def _locale_lacks_word_timestamps(locale: Optional[str]) -> bool:
    if not locale:
        return False
    return locale.split("-")[0].lower() in _NO_WORD_TIMESTAMP_LANGUAGES


def _match_key(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if c.isalnum()).casefold()


class _SpokenTextAligner:
    """Maps Falcon's timestamp words back onto the text sent for one context.

    Falcon reports normalized words: lowercased, without punctuation, numbers
    spelled out ("2 p.m." comes back as "two", "p", "m"). Each reported word is
    matched to the next sent token by its letters and digits, and the sent token
    is returned instead, so spoken text keeps its case and punctuation. A word
    that matches nothing is dropped; the next match carries the tokens it passed.
    """

    _LOOKAHEAD_TOKENS = 4

    def __init__(self, streaming: bool = False) -> None:
        # In TOKEN mode each piece of text is an LLM token that carries its own
        # spacing ("Hel", "lo", " world"), so pieces are joined as sent before
        # splitting into words. Otherwise each piece is a whole unit (a sentence).
        self._streaming = streaming
        self._streamed_text = ""
        self._tokens: list[str] = []
        self._keys: list[str] = []
        self._index = 0
        self._consumed = 0

    def add_text(self, text: str) -> None:
        if self._streaming:
            # Earlier words are unchanged; only the last may grow, or words are added.
            self._streamed_text += text
            self._tokens = self._streamed_text.split()
            self._keys = [_match_key(token) for token in self._tokens]
            return
        for token in text.split():
            self._tokens.append(token)
            self._keys.append(_match_key(token))

    def align(self, word: str) -> Optional[str]:
        """Return the sent text ``word`` speaks, or None when there is none to emit."""
        key = _match_key(word)
        if not key:
            return None

        if self._consumed:
            # A sent token Falcon splits into several words ("p.m.") was emitted
            # with its first word. Later words of it emit nothing.
            if self._keys[self._index][self._consumed :].startswith(key):
                self._consumed += len(key)
                if self._consumed >= len(self._keys[self._index]):
                    self._index += 1
                    self._consumed = 0
                return None
            self._index += 1
            self._consumed = 0

        last = min(len(self._tokens), self._index + self._LOOKAHEAD_TOKENS)
        for i in range(self._index, last):
            if self._keys[i] and self._keys[i].startswith(key):
                text = " ".join(self._tokens[self._index : i + 1])
                if len(key) < len(self._keys[i]):
                    self._index = i
                    self._consumed = len(key)
                else:
                    self._index = i + 1
                    self._consumed = 0
                return text
        return None

    def take_remaining(self) -> Optional[str]:
        """Return the sent text no word has matched yet, and mark it spoken."""
        start = self._index + 1 if self._consumed else self._index
        text = " ".join(self._tokens[start:])
        self._index = len(self._tokens)
        self._consumed = 0
        return text or None


class MurfTTSService(WebsocketTTSService):
    """Murf AI WebSocket-based text-to-speech service.

    Provides real-time text-to-speech synthesis using Murf's WebSocket API.
    Supports various voice customization options including style, rate, pitch,
    and pronunciation dictionaries.
    """

    class InputParams(BaseModel):
        """Input parameters for Murf TTS configuration.

        Parameters:
            voice_id: Voice ID to use for TTS. Defaults to "Matthew".
            style: The voice style to be used for voiceover generation.
            rate: Speed of the voiceover. Range: -50 to 50.
            pitch: Pitch of the voiceover. Range: -50 to 50.
            pronunciation_dictionary: A map of words to their pronunciation details.
            variation: Higher values add more variation in Pause, Pitch, and Speed. Range: 0-5.
                      Only available for Gen2 model. Defaults to 1.
            multi_native_locale: Deprecated by Murf; use ``locale``. Used when ``locale``
                is not set, and sent on the wire as ``locale``.
            model: Model sent on the WebSocket. Defaults to "falcon-2.1", the only
                model this endpoint serves. "falcon-2", "falcon2", and "falcon" are
                still accepted and use Falcon 2.1. GEN2 is not served here.
            sample_rate: The sample rate for audio output. Valid values: 8000, 16000, 24000, 44100, 48000.
                        If set, takes priority over the service constructor's sample_rate. When left
                        as None (and no constructor sample_rate is given), defaults to 24000
                        (Falcon's native rate; lower latency for real-time agents).
                        The published WebSocket contract lists 8000, 24000, 44100, and 48000.
                        16000 remains accepted for existing configurations.
            channel_type: The channel type for audio output. Valid values: MONO, STEREO. Defaults to "MONO".
            format: The audio format for output. Valid values: MP3, WAV, FLAC, ALAW, ULAW, PCM, OGG.
                   Defaults to "PCM". The published contract lists WAV, MP3, FLAC, ALAW, ULAW, and PCM.
                   OGG remains accepted for existing configurations.
            min_buffer_size: Minimum characters to buffer before synthesis when no sentence
                            boundary is detected. Larger values improve prosody; smaller values
                            reduce TTFB. Range: 0 to 1000. 0 sends buffered text immediately.
                            Defaults to 40 (the Murf server default is 100).
            max_buffer_delay_in_ms: Maximum time (ms) to wait before flushing buffered text when
                                   min_buffer_size has not been reached. Range: 0 to 1000.
                                   0 does not wait on time. Defaults to 300.
            predictive_chunking: How eagerly an ambiguous sentence ending is treated as complete.
                "strict" (server default) waits for one more character when the boundary is
                uncertain. "lenient" starts sooner. Unambiguous endings are never delayed.
                None omits the field.
            add_word_timestamps: When True, Falcon sends each spoken word's start and end on
                this connection, and those times are forwarded to Pipecat as word timestamps.
                Applies to the whole WebSocket. Not available for Chinese, Japanese, or
                Korean locales. Defaults to False, matching the Murf API.
            volume_offset: Relative loudness, from -50 to 50. 0 leaves audio as generated.
                None omits the field. Sent as ``voice_config.volume_offset``.
            locale: Language for generated audio (for example "en-US"). Enables a voice to
                speak that language natively. Also used as Pipecat's sentence-aggregation
                language. ``multi_native_locale`` is accepted as an alias.
        """

        voice_id: Optional[str] = "Matthew"
        style: Optional[str] = "Conversational"
        rate: Optional[int] = 0
        pitch: Optional[int] = 0
        pronunciation_dictionary: Optional[Dict[str, Dict[str, str]]] = None
        variation: Optional[int] = 1
        multi_native_locale: Optional[str] = None
        locale: Optional[str] = None
        model: Optional[
            Union[Literal["falcon-2.1", "falcon-2", "FALCON", "GEN2"], str]
        ] = "falcon-2.1"
        sample_rate: Optional[int] = None
        channel_type: Optional[str] = "MONO"
        format: Optional[str] = "PCM"
        min_buffer_size: Optional[int] = 40
        max_buffer_delay_in_ms: Optional[int] = 300
        predictive_chunking: Optional[Literal["strict", "lenient"]] = None
        add_word_timestamps: bool = False
        volume_offset: Optional[int] = None

        @field_validator("voice_id")
        @classmethod
        def validate_voice_id(cls, v: Optional[str]) -> Optional[str]:
            if v is not None and not v.strip():
                raise ValueError("voice_id cannot be empty or whitespace")
            return v

        @field_validator("sample_rate")
        @classmethod
        def validate_sample_rate(cls, v: Optional[int]) -> Optional[int]:
            valid_rates = [8000, 16000, 24000, 44100, 48000]
            if v is not None and v not in valid_rates:
                raise ValueError(f"sample_rate must be one of {valid_rates}, got {v}")
            return v

        @field_validator("rate")
        @classmethod
        def validate_rate(cls, v: Optional[int]) -> Optional[int]:
            if v is not None and not (-50 <= v <= 50):
                raise ValueError(f"rate must be between -50 and 50, got {v}")
            return v

        @field_validator("pitch")
        @classmethod
        def validate_pitch(cls, v: Optional[int]) -> Optional[int]:
            if v is not None and not (-50 <= v <= 50):
                raise ValueError(f"pitch must be between -50 and 50, got {v}")
            return v

        @field_validator("variation")
        @classmethod
        def validate_variation(cls, v: Optional[int]) -> Optional[int]:
            if v is not None and not (0 <= v <= 5):
                raise ValueError(f"variation must be between 0 and 5, got {v}")
            return v

        @field_validator("channel_type")
        @classmethod
        def validate_channel_type(cls, v: Optional[str]) -> Optional[str]:
            valid_types = ["MONO", "STEREO"]
            if v is not None and v not in valid_types:
                raise ValueError(f"channel_type must be one of {valid_types}, got {v}")
            return v

        @field_validator("format")
        @classmethod
        def validate_format(cls, v: Optional[str]) -> Optional[str]:
            valid_formats = ["MP3", "WAV", "FLAC", "ALAW", "ULAW", "PCM", "OGG"]
            if v is not None and v not in valid_formats:
                raise ValueError(f"format must be one of {valid_formats}, got {v}")
            return v

        @field_validator("min_buffer_size")
        @classmethod
        def validate_min_buffer_size(cls, v: Optional[int]) -> Optional[int]:
            if v is not None and not (0 <= v <= 1000):
                raise ValueError(f"min_buffer_size must be between 0 and 1000, got {v}")
            return v

        @field_validator("volume_offset")
        @classmethod
        def validate_volume_offset(cls, v: Optional[int]) -> Optional[int]:
            if v is not None and not (-50 <= v <= 50):
                raise ValueError(f"volume_offset must be between -50 and 50, got {v}")
            return v

        @field_validator("max_buffer_delay_in_ms")
        @classmethod
        def validate_max_buffer_delay_in_ms(cls, v: Optional[int]) -> Optional[int]:
            if v is not None and not (0 <= v <= 1000):
                raise ValueError(
                    f"max_buffer_delay_in_ms must be between 0 and 1000, got {v}"
                )
            return v

    def __init__(
        self,
        *,
        api_key: str,
        url: str = "wss://global.api.murf.ai/v1/speech/stream-input",
        params: Optional[InputParams] = None,
        text_aggregation_mode: Optional[TextAggregationMode] = None,
        **kwargs,
    ):
        """Initialize the Murf TTS service.

        Args:
            api_key: Murf API key for authentication.
            url: WebSocket URL for Murf TTS API.
            params: Additional input parameters for voice customization.
            text_aggregation_mode: How to aggregate incoming text before synthesis.
            **kwargs: Additional arguments passed to parent WebsocketTTSService.

        Raises:
            ValueError: If api_key is empty or contains only whitespace.
        """
        params = params or MurfTTSService.InputParams()

        # Sample rate precedence: InputParams.sample_rate > constructor sample_rate > 24000 default.
        constructor_sample_rate = kwargs.pop("sample_rate", None)
        resolved_sample_rate = (
            params.sample_rate
            if params.sample_rate is not None
            else (
                constructor_sample_rate
                if constructor_sample_rate is not None
                else 24000
            )
        )
        # locale wins; multi_native_locale remains as the older name for the same field.
        resolved_locale = params.locale or params.multi_native_locale

        add_word_timestamps = params.add_word_timestamps
        if add_word_timestamps and _locale_lacks_word_timestamps(resolved_locale):
            logger.warning(
                f"Murf word timestamps are not available for locale {resolved_locale}; "
                "spoken text is pushed per sentence instead"
            )
            add_word_timestamps = False

        default_settings = TTSSettings(
            model=None,
            voice=params.voice_id or "Matthew",
            # Pipecat 1.12+ splits sentences with this language. None stays English.
            language=resolved_locale,
        )

        super().__init__(
            sample_rate=resolved_sample_rate,
            text_aggregation_mode=text_aggregation_mode,
            # Word timestamps produce the spoken text frames. Without them, the
            # base class sends each aggregation as one TTSTextFrame.
            push_text_frames=not add_word_timestamps,
            push_start_frame=True,
            pause_frame_processing=False,
            settings=default_settings,
            **kwargs,
        )

        if not api_key or not api_key.strip():
            raise ValueError("Murf API key is required and cannot be empty")

        self._api_key = api_key
        self._url = url
        self._murf_settings = {
            "style": params.style,
            "rate": params.rate,
            "pitch": params.pitch,
            "pronunciation_dictionary": params.pronunciation_dictionary or {},
            "variation": params.variation,
            "multi_native_locale": params.multi_native_locale,
            # Murf deprecated multiNativeLocale for locale, so either name is sent as locale.
            "locale": resolved_locale,
            "model": params.model,
            "sample_rate": resolved_sample_rate,
            "channel_type": params.channel_type,
            "format": params.format,
            "min_buffer_size": params.min_buffer_size,
            "max_buffer_delay_in_ms": params.max_buffer_delay_in_ms,
            "predictive_chunking": params.predictive_chunking,
            "add_word_timestamps": add_word_timestamps,
            "volume_offset": params.volume_offset,
        }

        self._receive_task: Optional[asyncio.Task[None]] = None
        self._websocket: Optional[ClientConnection] = None
        # Last (word, start) forwarded per context. Guards against a word being
        # forwarded twice or out of order; forwarded words never move backwards.
        self._last_word_timestamp: Dict[str, Tuple[str, float]] = {}
        self._spoken_text_aligners: Dict[str, _SpokenTextAligner] = {}

    def can_generate_metrics(self) -> bool:
        """Check if this service can generate processing metrics.

        Returns:
            True, as Murf service supports metrics generation.
        """
        return True

    @classmethod
    def format_pronunciation(cls, word: str, ipa: str) -> Optional[str]:
        """Render a word as Falcon inline IPA.

        Falcon reads IPA between slashes inside double quotes, for example
        ``Welcome to "/mɜːrf/".`` ``pronunciation_transform_ipa()`` uses this so
        one IPA map works across Pipecat TTS services.

        Args:
            word: The word as it appears in the text. Replaced by the IPA markup.
            ipa: How to pronounce ``word``, in IPA.

        Returns:
            The inline IPA to send in place of ``word``, or None when ``ipa`` is empty.
        """
        if not word.strip():
            return None
        phonemes = ipa.strip().strip('"').strip("'").strip().strip("/")
        if not phonemes:
            return None
        return f'"/{phonemes}/"'

    @property
    def supports_pronunciations(self) -> bool:
        """Whether the configured model reads inline IPA.

        The WebSocket serves Falcon only. GEN2 does not read this markup.

        Returns:
            True when ``model`` is a Falcon identifier.
        """
        model = str(self._murf_settings.get("model") or "").lower().replace("_", "-")
        return model.startswith("falcon")

    async def _verify_connection(self) -> bool:
        """Verify the websocket connection is active and responsive.

        Returns:
            True if connection is verified working, False otherwise.
        """
        try:
            if not self._websocket:
                return False
            await self._websocket.ping()
            return True
        except Exception as e:
            logger.error(f"{self} connection verification failed: {e}")
            return False

    async def start(self, frame: StartFrame) -> None:
        """Start the Murf TTS service.

        Args:
            frame: The start frame containing initialization parameters.
        """
        await super().start(frame)
        self._murf_settings["sample_rate"] = self.sample_rate
        await self._connect()

    async def stop(self, frame: EndFrame) -> None:
        """Stop the Murf TTS service.

        Args:
            frame: The end frame.
        """
        await super().stop(frame)
        if not _BASE_DISCONNECTS_ON_STOP:
            await self._disconnect()

    async def cancel(self, frame: CancelFrame) -> None:
        """Cancel the Murf TTS service.

        Args:
            frame: The cancel frame.
        """
        await super().cancel(frame)
        if not _BASE_DISCONNECTS_ON_STOP:
            await self._disconnect()

    async def _connect(self):
        """Connect to Murf WebSocket and start receive task."""
        await super()._connect()

        await self._connect_websocket()

        if self._websocket and not self._receive_task:
            self._receive_task = self.create_task(
                self._receive_task_handler(self._report_error)
            )

    async def _disconnect(self) -> None:
        """Disconnect from Murf WebSocket and clean up tasks."""
        await super()._disconnect()

        if self._receive_task:
            await self.cancel_task(self._receive_task)
            self._receive_task = None

        await self._disconnect_websocket()

    async def _connect_websocket(self) -> None:
        """Connect to Murf websocket."""
        try:
            if self._websocket and self._websocket.state is State.OPEN:
                return

            model = self._murf_settings["model"]
            if str(model).upper() == "GEN2":
                logger.warning(
                    f"{self} model GEN2 is not served on the Murf WebSocket; "
                    "this endpoint only serves Falcon 2.1"
                )

            url = (
                f"{self._url}"
                f"?sample_rate={self._murf_settings['sample_rate']}"
                f"&format={self._murf_settings['format']}"
                f"&channel_type={self._murf_settings['channel_type']}"
                f"&model={model}"
            )

            headers = {"api-key": self._api_key}

            logger.debug("Connecting to Murf")
            # Pipecat 1.10+ bounds each send. Older releases only have websockets.connect.
            connect = getattr(self, "_websocket_connect", None)
            if connect is not None:
                self._websocket = await connect(url, additional_headers=headers)
            else:
                self._websocket = await websocket_connect(
                    url, additional_headers=headers
                )
            await self._send_advanced_settings()
            logger.debug("Connected to Murf")
            await self._call_event_handler("on_connected")

        except Exception as e:
            logger.error(f"{self} initialization error: {e}")
            self._websocket = None
            await self.push_error(
                error_msg=f"{self} connection error: {e}", exception=e
            )
            await self._call_event_handler("on_connection_error", f"{e}")

    async def _send_advanced_settings(self) -> None:
        """Send WebSocket advanced buffer settings after connect.

        See https://murf.ai/api/docs/api-reference/text-to-speech/stream-input
        """
        if not self._websocket:
            return

        advanced_settings: Dict[str, Any] = {}
        if self._murf_settings.get("min_buffer_size") is not None:
            advanced_settings["min_buffer_size"] = self._murf_settings[
                "min_buffer_size"
            ]
        if self._murf_settings.get("max_buffer_delay_in_ms") is not None:
            advanced_settings["max_buffer_delay_in_ms"] = self._murf_settings[
                "max_buffer_delay_in_ms"
            ]
        # predictive_chunking and add_word_timestamps go at the top level of each
        # text frame, next to ``text``; see _build_voice_config_message.

        if not advanced_settings:
            return

        try:
            await self._websocket.send(json.dumps(advanced_settings))
            logger.debug(f"{self} sent advanced settings: {advanced_settings}")
        except Exception as e:
            logger.error(f"{self} error sending advanced settings: {e}")

    async def _disconnect_websocket(self) -> None:
        """Disconnect from Murf websocket."""
        was_connected = self._websocket is not None
        try:
            await self.stop_all_metrics()

            if self._websocket:
                logger.debug("Disconnecting from Murf")
                await self._websocket.close()
        except Exception as e:
            logger.error(f"{self} error closing websocket: {e}")
        finally:
            await self.remove_active_audio_context()
            self._last_word_timestamp.clear()
            self._spoken_text_aligners.clear()
            self._websocket = None
            if was_connected:
                await self._call_event_handler("on_disconnected")

    def _get_websocket(self) -> ClientConnection:
        """Get the WebSocket connection if available.

        Returns:
            The active websocket connection.

        Raises:
            Exception: If websocket is not connected.
        """
        if self._websocket:
            return self._websocket
        raise Exception("Websocket not connected")

    def _locale_from_settings(self) -> Optional[str]:
        """Return the current language setting as a Murf locale string."""
        language = getattr(self._settings.language, "value", self._settings.language)
        return language if isinstance(language, str) and language else None

    async def _update_settings(self, delta: TTSSettings) -> Dict[str, Any]:  # type: ignore[override]
        """Apply a TTS settings delta, starting a new Murf context if needed.

        Murf applies one voice and locale per context. When either changes, the
        current context is finalized and the rest of the turn goes to a new one.

        Args:
            delta: A TTS settings delta.

        Returns:
            Dict mapping changed field names to their previous values.
        """
        changed = await super()._update_settings(delta)
        if not changed:
            return changed

        if "language" in changed:
            locale = self._locale_from_settings()
            self._murf_settings["locale"] = locale
            if self._murf_settings.get(
                "add_word_timestamps"
            ) and _locale_lacks_word_timestamps(locale):
                logger.warning(
                    f"{self} Murf word timestamps are not available for locale {locale}; "
                    "spoken text for it is pushed when each context ends"
                )

        if changed.keys() & {"voice", "language"}:
            await self._start_new_turn_context()

        return changed

    async def _start_new_turn_context(self) -> None:
        """Finalize the turn's Murf context so later text opens a new one."""
        turn_context_id = getattr(self, "_turn_context_id", None)
        if not turn_context_id:
            return

        # Pipecat 1.10+ tracks spoken text per context. Older releases have no sequencer.
        finalize = getattr(
            getattr(self, "_aggregated_frame_sequencer", None), "finalize", None
        )
        push_sequencer_frames = getattr(self, "_push_sequencer_frames", None)
        if finalize is not None and push_sequencer_frames is not None:
            await push_sequencer_frames(
                await finalize(turn_context_id), turn_context_id
            )

        if self.audio_context_available(turn_context_id):
            await self.flush_audio(context_id=turn_context_id)

        self._turn_context_id = None
        self._turn_context_id = self.create_context_id()

    async def flush_audio(self, context_id: Optional[str] = None):
        """Flush any pending audio and finalize the current turn.

        Args:
            context_id: The specific context to flush. If None, falls back to the
                currently active context.
        """
        flush_id = context_id or self.get_active_audio_context_id()
        if not flush_id or not self._websocket:
            return

        logger.debug(f"{self}: flushing audio and finalizing turn")
        try:
            end_msg = {"context_id": flush_id, "end": True}
            end_msg_json = json.dumps(end_msg)
            await self._websocket.send(end_msg_json)
            logger.debug(f"{self} marked turn complete for context {flush_id}")
        except Exception as e:
            logger.error(f"{self} error flushing audio: {e}")

    async def on_audio_context_completed(self, context_id: str):
        """Drop word-timestamp state after the context has finished playing.

        Args:
            context_id: The audio context that finished.
        """
        self._forget_word_timestamps(context_id)
        await super().on_audio_context_completed(context_id)

    async def on_audio_context_interrupted(self, context_id: str):
        """Cancel the active Murf context when the bot is interrupted.

        Args:
            context_id: The ID of the audio context that was interrupted.
        """
        await self.stop_all_metrics()
        self._forget_word_timestamps(context_id)
        if context_id and self._websocket:
            try:
                clear_msg = json.dumps({"clear": True, "context_id": context_id})
                await self._websocket.send(clear_msg)
                logger.debug(f"{self} cleared context {context_id}")
            except Exception as e:
                logger.error(f"{self} error cancelling context: {e}")
        await super().on_audio_context_interrupted(context_id)

    async def _process_messages(self) -> None:
        """Process messages from Murf WebSocket."""
        async for message in self._get_websocket():
            try:
                if isinstance(message, str):
                    data = json.loads(message)
                    await self._process_json_message(data)
                else:
                    logger.warning(
                        f"{self} received unexpected non-string message: {type(message)}"
                    )
            except Exception as e:
                logger.error(f"{self} error processing message: {e}")
                await self.push_error(
                    error_msg=f"{self} error processing message: {e}", exception=e
                )

    async def _close_dropped_connection_contexts(self) -> None:
        """Close contexts the dropped socket can no longer finish.

        Pipecat 1.14+ does this in ``_close_connection_contexts``: queued audio
        still plays, and the turn's remaining text opens a new context. Older
        releases get the same two steps. A connection that stays up never comes
        through here.
        """
        close = getattr(self, "_close_connection_contexts", None)
        if close is not None:
            await close()
            return

        get_contexts = getattr(self, "get_audio_contexts", None)
        context_ids: list[str] = list(get_contexts()) if get_contexts else []
        for context_id in context_ids:
            await self.remove_audio_context(context_id)
        if getattr(self, "_turn_context_id", None):
            self._turn_context_id = None
            self._turn_context_id = self.create_context_id()

    async def _receive_messages(self) -> None:
        """Receive and process messages from Murf WebSocket."""
        while True:
            await self._process_messages()
            # Connection closed/timed out, reconnect
            logger.debug(f"{self} websocket connection ended, reconnecting")
            await self._close_dropped_connection_contexts()
            await self._connect_websocket()

    async def _process_json_message(self, data: Dict[str, Any]) -> None:
        """Process JSON messages from Murf.

        Handles:
        1. warning: Logged. The context keeps going.
        2. error: Reported. A ``fatal`` error ends that context. A non-fatal
           error (``fatal`` absent or false) leaves the stream open.
        3. audio: Base64-encoded audio for the context.
        4. timestamps: Word start times, forwarded to Pipecat in playback order.
        5. final: ``final`` is true. Ends the context.

        Args:
            data: JSON message data from Murf websocket.
        """
        if "warning" in data:
            await self._process_warning(data)
            return

        if "error" in data:
            await self._process_error(data)
            return

        received_ctx_id = self._context_id_from_message(data)
        if not received_ctx_id:
            logger.warning(f"Missing or invalid context_id in message: {data}")
            return

        if not self.audio_context_available(received_ctx_id):
            return

        if "audio" in data:
            try:
                audio_b64 = data["audio"]
                audio_data = base64.b64decode(audio_b64)
                await self._process_audio_data_to_context(received_ctx_id, audio_data)
            except Exception as e:
                logger.error(f"{self} error decoding audio data: {e}")
            return

        if "timestamps" in data:
            # With push_text_frames, the aggregation is already the spoken text.
            # Forwarding words as well would record the same words twice.
            if not self._push_text_frames:
                await self._process_word_timestamps(received_ctx_id, data["timestamps"])
            return

        if data.get("final") is True:
            logger.debug(f"{self} received final output for context {received_ctx_id}")
            await self.stop_ttfb_metrics()
            await self._push_unmatched_spoken_text(received_ctx_id)
            await self.append_to_audio_context(
                received_ctx_id, TTSStoppedFrame(context_id=received_ctx_id)
            )
            self._forget_word_timestamps(received_ctx_id)
            await self.remove_audio_context(received_ctx_id)
            return

        logger.debug(f"{self} received unknown message: {data}")

    def _context_id_from_message(self, data: Dict[str, Any]) -> Optional[str]:
        """Return the message context, or the active context when Murf omits it."""
        received_ctx_id = data.get("context_id")
        if isinstance(received_ctx_id, str) and received_ctx_id:
            return received_ctx_id
        return self.get_active_audio_context_id()

    def _trace_suffix(self, data: Dict[str, Any]) -> str:
        trace_id = data.get("trace_id")
        if isinstance(trace_id, str) and trace_id:
            return f" trace_id={trace_id}"
        return ""

    async def _process_warning(self, data: Dict[str, Any]) -> None:
        """Log a Murf warning. Warnings do not end the context."""
        code = data.get("warning_code") or "UNKNOWN"
        context_id = data.get("context_id")
        logger.warning(
            f"{self} warning {code}: {data.get('warning')} "
            f"context_id={context_id}{self._trace_suffix(data)}"
        )

    async def _process_error(self, data: Dict[str, Any]) -> None:
        """Report a Murf error. Only ``fatal: true`` ends the context.

        An error for a context that is no longer open (for example one cleared
        by an interruption) is only logged, as in 0.2.6. An error without a
        ``context_id`` is reported, since it usually concerns the connection.
        """
        code = data.get("error_code") or "UNKNOWN"
        fatal = data.get("fatal") is True
        received_ctx_id = self._context_id_from_message(data)
        error_msg = (
            f"{self} error {code}: {data.get('error')} "
            f"fatal={fatal} context_id={received_ctx_id}{self._trace_suffix(data)}"
        )

        message_ctx_id = data.get("context_id")
        if (
            isinstance(message_ctx_id, str)
            and message_ctx_id
            and not self.audio_context_available(message_ctx_id)
        ):
            logger.warning(f"{error_msg} (context no longer open; not reported)")
            return

        logger.error(error_msg)
        await self.push_error(error_msg=error_msg)
        if not fatal:
            return

        await self.stop_all_metrics()
        if received_ctx_id and self.audio_context_available(received_ctx_id):
            await self.push_frame(TTSStoppedFrame(context_id=received_ctx_id))
            self._forget_word_timestamps(received_ctx_id)
            self.reset_active_audio_context()

    async def _process_word_timestamps(self, context_id: str, timestamps: Any) -> None:
        """Forward completed Murf word times to Pipecat.

        Times are seconds on the context clock: the first sentence starts at 0
        and each later sentence continues from the previous word. Pipecat places
        each word on that clock. A repeated stretch of speech, that is any word
        starting before the last forwarded one or matching it, is ignored. A word
        missing a start or an end is skipped.

        Args:
            context_id: Audio context these words belong to.
            timestamps: The ``timestamps`` object from Murf, with a ``words`` list.
        """
        if not isinstance(timestamps, dict):
            logger.warning(
                f"{self} ignoring malformed timestamps payload: {timestamps}"
            )
            return

        words = timestamps.get("words")
        if not isinstance(words, list) or not words:
            return

        completed: list[Tuple[str, float]] = []
        for entry in words:
            if not isinstance(entry, dict):
                continue
            word = entry.get("word")
            start_s = entry.get("start_s")
            end_s = entry.get("end_s")
            if not isinstance(word, str) or not word:
                continue
            if isinstance(start_s, bool) or not isinstance(start_s, (int, float)):
                continue
            if isinstance(end_s, bool) or not isinstance(end_s, (int, float)):
                continue
            completed.append((word, float(start_s)))

        last = self._last_word_timestamp.get(context_id)
        aligner = self._spoken_text_aligners.get(context_id)
        word_times: list[Tuple[str, float]] = []
        for word, start in sorted(completed, key=lambda item: item[1]):
            if last is not None and (start < last[1] or (word, start) == last):
                continue
            last = (word, start)
            text = aligner.align(word) if aligner else word
            if text:
                word_times.append((text, start))

        if last is not None:
            self._last_word_timestamp[context_id] = last

        if not word_times:
            return

        await self.add_word_timestamps(word_times, context_id)

    async def _push_unmatched_spoken_text(self, context_id: str) -> None:
        """Forward sent text no Falcon word matched, at the context's last word time.

        Held words are flushed before ``final``, so anything left was spoken but
        reported in a form that did not match, such as a trailing number.
        """
        aligner = self._spoken_text_aligners.get(context_id)
        text = aligner.take_remaining() if aligner else None
        if not text:
            return
        last = self._last_word_timestamp.get(context_id)
        await self.add_word_timestamps([(text, last[1] if last else 0.0)], context_id)

    def _streams_tokens(self) -> bool:
        """Whether run_tts receives LLM tokens rather than whole sentences."""
        streaming = getattr(self, "_is_streaming_tokens", None)
        if isinstance(streaming, bool):
            return streaming
        # Releases without _is_streaming_tokens still have the aggregation mode.
        return (
            getattr(self, "_text_aggregation_mode", None) == TextAggregationMode.TOKEN
        )

    def _forget_word_timestamps(self, context_id: str) -> None:
        self._last_word_timestamp.pop(context_id, None)
        self._spoken_text_aligners.pop(context_id, None)

    async def _process_audio_data_to_context(
        self, context_id: str, audio_data: bytes
    ) -> None:
        """Process decoded audio data from Murf and append to context.

        Args:
            context_id: The audio context identifier.
            audio_data: Raw PCM audio data bytes.
        """
        num_channels = 2 if self._murf_settings["channel_type"] == "STEREO" else 1
        frame = TTSAudioRawFrame(
            audio=audio_data,
            sample_rate=self.sample_rate,
            num_channels=num_channels,
            context_id=context_id,
        )
        await self.append_to_audio_context(context_id, frame)

    def _build_voice_config_message(
        self, text: str, context_id: str, is_last: bool = False
    ) -> Dict[str, Any]:
        """Build voice configuration message for Murf API.

        Args:
            text: The text to synthesize.
            context_id: The context ID for this synthesis request.
            is_last: Whether this is the last message in the sequence.
        """
        voice_config: Dict[str, Any] = {
            "voice_id": self._settings.voice,
            "style": self._murf_settings["style"],
            "rate": self._murf_settings["rate"],
            "pitch": self._murf_settings["pitch"],
            "pronunciation_dictionary": self._murf_settings["pronunciation_dictionary"],
            "variation": self._murf_settings["variation"],
        }

        if self._murf_settings.get("locale"):
            voice_config["locale"] = self._murf_settings["locale"]
        if self._murf_settings.get("volume_offset") is not None:
            # WebSocket voice_config fields are snake_case. volumeOffset is the HTTP name.
            voice_config["volume_offset"] = self._murf_settings["volume_offset"]

        message: Dict[str, Any] = {
            "voice_config": voice_config,
            "context_id": context_id,
            "text": text,
            "end": is_last,
        }

        if self._murf_settings.get("min_buffer_size") is not None:
            message["min_buffer_size"] = self._murf_settings["min_buffer_size"]
        if self._murf_settings.get("max_buffer_delay_in_ms") is not None:
            message["max_buffer_delay_in_ms"] = self._murf_settings[
                "max_buffer_delay_in_ms"
            ]
        if self._murf_settings.get("predictive_chunking"):
            message["predictive_chunking"] = self._murf_settings["predictive_chunking"]
        # Top level, next to text (inside voice_config it is ignored). Sent on every
        # frame, so a reconnect keeps it on.
        if self._murf_settings.get("add_word_timestamps"):
            message["add_word_timestamps"] = True

        logger.debug(f"{self} voice config message: {message}")

        return message

    @traced_tts
    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame, None]:
        """Generate speech from text using Murf's streaming WebSocket API.

        Args:
            text: The text to synthesize into speech.
            context_id: The context ID for tracking audio frames.

        Yields:
            Frame: Audio frames containing the synthesized speech.
        """
        logger.debug(f"{self}: Generating TTS [{text}]")

        try:
            if not self._websocket or self._websocket.state is State.CLOSED:
                await self._connect()

            voice_config_msg = self._build_voice_config_message(
                text, context_id=context_id, is_last=False
            )

            try:
                voice_config_json = json.dumps(voice_config_msg)
                if not self._push_text_frames:
                    # Register the text before sending, so timestamps that come back
                    # quickly always find it. A failed send disconnects, which clears it.
                    aligner = self._spoken_text_aligners.get(context_id)
                    if aligner is None:
                        aligner = _SpokenTextAligner(streaming=self._streams_tokens())
                        self._spoken_text_aligners[context_id] = aligner
                    aligner.add_text(text)
                await self._get_websocket().send(voice_config_json)
                await self.start_tts_usage_metrics(text)
            except Exception as e:
                yield ErrorFrame(error=f"Error sending message: {e}")
                yield TTSStoppedFrame(context_id=context_id)
                await self._disconnect()
                await self._connect()
                return

            return
        except Exception as e:
            yield ErrorFrame(error=f"Unknown error occurred: {e}")


__all__ = ["MurfTTSService"]
