# Pipecat Murf TTS

![Murf AI Logo](https://murf.ai/public-assets/home/Murf_Logo.png)

[![pypi](https://img.shields.io/pypi/v/pipecat-murf-tts)](https://pypi.python.org/pypi/pipecat-murf-tts)

Official [Murf AI](https://murf.ai/) Text-to-Speech integration for [Pipecat](https://github.com/pipecat-ai/pipecat) - a framework for building voice and multimodal conversational AI applications.

## Table of Contents

- [Pipecat Murf TTS](#pipecat-murf-tts)
  - [Table of Contents](#table-of-contents)
  - [Pipecat Compatibility](#pipecat-compatibility)
  - [Features](#features)
  - [Installation](#installation)
    - [Using pip](#using-pip)
    - [Using uv](#using-uv)
    - [From source](#from-source)
  - [Quick Start](#quick-start)
    - [1. Get Your Murf API Key](#1-get-your-murf-api-key)
    - [2. Basic Usage](#2-basic-usage)
    - [3. Complete Example with Pipeline](#3-complete-example-with-pipeline)
  - [Configuration](#configuration)
    - [InputParams](#inputparams)
    - [Example with Custom Configuration](#example-with-custom-configuration)
  - [Available Voices](#available-voices)
  - [Environment Variables](#environment-variables)
  - [Examples](#examples)
  - [Advanced Features](#advanced-features)
    - [Dynamic Voice Changes](#dynamic-voice-changes)
    - [Error Handling](#error-handling)
  - [Requirements](#requirements)
  - [Contributing](#contributing)
  - [License](#license)
  - [Support](#support)
  - [Acknowledgments](#acknowledgments)

---

> **Note**: This integration is maintained by Murf AI. As the official provider of the TTS service, we are committed to actively maintaining and updating this integration.

## Pipecat Compatibility

**Tested with Pipecat v1.17.0**

This integration installs with `pipecat-ai` versions from `0.0.108` up to (but not including) `2.0.0`. Newer features, such as word timestamps and mid-turn voice or language changes, need a recent Pipecat release (v1.12.0 or later). The 0.2.7 update follows the [v1.12.0](https://github.com/pipecat-ai/pipecat/releases/tag/v1.12.0) through [v1.17.0](https://github.com/pipecat-ai/pipecat/releases/tag/v1.17.0) release notes. Those releases did not change the websocket TTS constructor or `run_tts` signature this plugin uses.

## Features

- 🎙️ **High-Quality Voice Synthesis**: Leverage Murf's advanced TTS technology
- 🔄 **Real-time Streaming**: WebSocket-based streaming for low-latency audio generation
- 🎨 **Voice Customization**: Control voice style, rate, pitch, and variation
- 🌍 **Multi-Language Support**: Support for multiple languages and locales
- 🔧 **Flexible Configuration**: Comprehensive audio format and quality options
- 📊 **Metrics Support**: Built-in performance tracking and monitoring
- ⏱️ **Word timestamps**: Optional Falcon word timing, forwarded to Pipecat for playback-aligned text

## Installation

### Using pip

```bash
pip install pipecat-murf-tts
```

### Using uv

```bash
uv add pipecat-murf-tts
```

### From source

```bash
git clone https://github.com/murf-ai/pipecat-murf-tts.git
cd pipecat-murf-tts
pip install -e .
```

## Quick Start

### 1. Get Your Murf API Key

Sign up at [Murf AI](https://murf.ai/api/dashboard) and obtain your API key from the dashboard.

### 2. Basic Usage

```python
import asyncio
from pipecat_murf_tts import MurfTTSService

async def main():
    # Initialize the TTS service
    tts = MurfTTSService(
        api_key="your-murf-api-key",
        params=MurfTTSService.InputParams(
            voice_id="Matthew",
            style="Conversational",
            rate=0,
            pitch=0,
            sample_rate=44100,
            format="PCM",
        ),
    )

    # Use in your Pipecat pipeline
    # ... (see examples below)

if __name__ == "__main__":
    asyncio.run(main())
```

### 3. Complete Example with Pipeline

```python
import asyncio
import os
from dotenv import load_dotenv
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineTask, PipelineParams
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
)
from pipecat_murf_tts import MurfTTSService

load_dotenv()

async def main():
    # Initialize Murf TTS
    tts = MurfTTSService(
        api_key=os.getenv("MURF_API_KEY"),
        params=MurfTTSService.InputParams(
            voice_id="Matthew",
            style="Conversational",
        ),
    )

    # Initialize LLM
    llm = OpenAILLMService(api_key=os.getenv("OPENAI_API_KEY"))

    # Set up context and pipeline
    messages = [
        {"role": "system", "content": "You are a helpful assistant."},
    ]
    context = LLMContext(messages)
    context_aggregator = LLMContextAggregatorPair(context)

    # Create pipeline
    pipeline = Pipeline([
        context_aggregator.user(),
        llm,
        tts,
        context_aggregator.assistant(),
    ])

    # Run pipeline
    task = PipelineTask(pipeline)
    runner = PipelineRunner()
    await runner.run(task)

if __name__ == "__main__":
    asyncio.run(main())
```

## Configuration

### InputParams

The `MurfTTSService.InputParams` class provides extensive configuration options:

| Parameter | Type | Default | Range/Options | Description |
|-----------|------|---------|---------------|-------------|
| `voice_id` | `str` | `"Matthew"` | Any valid Murf voice ID | Voice identifier for TTS synthesis |
| `style` | `str` | `"Conversational"` | Voice-specific styles | Voice style (e.g., "Conversational", "Narration") |
| `rate` | `int` | `0` | `-50` to `50` | Speech rate adjustment |
| `pitch` | `int` | `0` | `-50` to `50` | Pitch adjustment |
| `variation` | `int` | `1` | `0` to `5` | Variation in pause, pitch, and speed (Gen2 only) |
| `model` | `str` | `"falcon-2.1"` | `"falcon-2.1"`, `"falcon-2"`, `"FALCON"`, `"GEN2"` | WebSocket model. Only Falcon 2.1 is served. Older Falcon ids use 2.1. GEN2 is not served on this endpoint |
| `sample_rate` | `int` | `24000` | `8000`, `16000`, `24000`, `44100`, `48000` | Audio sample rate in Hz. When set, takes priority over a `sample_rate` passed to the service constructor. Defaults to `24000` (Falcon's native rate; lower latency for real-time agents). |
| `channel_type` | `str` | `"MONO"` | `"MONO"`, `"STEREO"` | Audio channel configuration |
| `format` | `str` | `"PCM"` | `"MP3"`, `"WAV"`, `"FLAC"`, `"ALAW"`, `"ULAW"`, `"PCM"`, `"OGG"` | Audio output format |
| `min_buffer_size` | `int` | `40` | `0` to `1000` | Minimum characters to buffer before synthesis when no sentence boundary is detected. `0` flushes immediately. Larger values improve prosody. The Murf server default is 100; this client still defaults to 40. |
| `max_buffer_delay_in_ms` | `int` | `300` | `0` to `1000` | Maximum wait (ms) before flushing buffered text if `min_buffer_size` has not been reached. `0` does not wait on time. |
| `predictive_chunking` | `str` | `None` | `"strict"`, `"lenient"` | How eagerly an ambiguous ending such as `2 p.m.` is treated as complete. `None` leaves the server default (`strict`). |
| `add_word_timestamps` | `bool` | `False` | `True`, `False` | When `True`, Falcon sends word start and end times for the whole connection. Pipecat emits the text that was sent, in playback order. Chinese, Japanese, and Korean locales fall back to sentence text. |
| `volume_offset` | `int` | `None` | `-50` to `50` | Relative loudness. `None` omits the field (server default 0). |
| `locale` | `str` | `None` | Language codes (e.g., `"en-US"`) | Language for generated audio, and for Pipecat sentence aggregation. |
| `multi_native_locale` | `str` | `None` | Language codes (e.g., `"en-US"`) | Deprecated by Murf; use `locale`. Still accepted, and sent to Murf as `locale`. `locale` wins when both are set. |
| `pronunciation_dictionary` | `dict` | `None` | Custom pronunciation mappings | Dictionary for custom word pronunciations |

### Example with Custom Configuration

```python
from pipecat_murf_tts import MurfTTSService

tts = MurfTTSService(
    api_key="your-api-key",
    params=MurfTTSService.InputParams(
        voice_id="en-US-natalie",
        style="Narration",
        rate=10,  # Slightly faster
        pitch=-5,  # Slightly lower pitch
        variation=3,  # More variation
        sample_rate=48000,  # Higher quality
        channel_type="STEREO",
        format="WAV",
        min_buffer_size=60,  # More context before synthesis
        max_buffer_delay_in_ms=500,  # Cap wait time for incomplete sentences
        locale="en-US",
        add_word_timestamps=True,
        pronunciation_dictionary={
            "Pipecat": {"type": "SAY_AS", "pronunciation": "pipe-cat"},
        },
    ),
)
```

## Available Voices

Murf AI offers a wide variety of voices across different languages and styles. Visit the [Murf AI Voice Library](https://murf.ai/api/dashboard) to explore available voices.

Common voice IDs include:
- `en-US-natalie` - American English, female
- `en-UK-ruby` - British English, female
- `en-US-amara` - American English, female
- And many more...

## Environment Variables

Create a `.env` file in your project root:

```env
MURF_API_KEY=your_murf_api_key_here
OPENAI_API_KEY=your_openai_key_here  # If using with LLM
DEEPGRAM_API_KEY=your_deepgram_key_here  # If using with STT
```

## Examples

Check out the [examples](./examples) directory for complete working examples:

- **[murf_tts_basic.py](./examples/foundational/murf_tts_basic.py)** - Full pipeline with STT, LLM, and TTS

To run the example:

```bash
# Install example dependencies
uv add pipecat-ai[deepgram,openai,silero]

# Set up your .env file with API keys
# Then run
python examples/foundational/murf_tts_basic.py
```

## Advanced Features

### Dynamic Voice Changes

```python
# Change voice on the fly
await tts.set_voice("en-US-natalie")
```

### Error Handling

The service includes built-in error handling and automatic reconnection:

```python
tts = MurfTTSService(
    api_key="your-api-key",
    params=MurfTTSService.InputParams(voice_id="Matthew"),
)

# Automatic reconnection on connection loss
# Built-in context management for interruptions
```

## Requirements

- Python >= 3.11
- pipecat-ai >= 0.0.108, < 2.0.0
- websockets >= 15.0.1, < 18.0
- loguru >= 0.7.3
- python-dotenv >= 1.1.1

## Contributing

Contributions are welcome! Please feel free to submit a Pull Request.

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Support

- 📧 Email: support@murf.ai
- 🌐 Website: [murf.ai](https://murf.ai/)
- 📖 Documentation: [Murf API Documentation](https://murf.ai/api/docs)
- 🐛 Issues: [GitHub Issues](https://github.com/murf-ai/pipecat-murf-tts/issues)

## Acknowledgments

- Built for [Pipecat](https://github.com/pipecat-ai/pipecat) by Daily
- Powered by [Murf AI](https://murf.ai/) TTS technology
