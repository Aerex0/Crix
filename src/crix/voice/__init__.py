"""Local voice stack: mic/VAD/wake word → STT → agent → streamed TTS.

Modules import heavy dependencies lazily; importing ``crix.voice`` is free.

    crix.voice.runtime   `crix run` (the voice loop)
    crix.voice.ptt       `crix ptt` (push-to-talk / control socket)
    crix.voice.stt       get_stt().transcribe(audio_f32_16k) -> str
    crix.voice.tts       get_tts().synthesize(text) -> (audio, rate); speak(text)
    crix.voice.vad       Silero / energy VAD + Endpointer
    crix.voice.wakeword  livekit | transcript | none wake engines
    crix.voice.dictation dictation with voice editing
"""
