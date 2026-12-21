"""Local voice stack: mic/VAD/wake word → STT → agent → streamed TTS.

Modules import heavy dependencies lazily; importing ``incanta.voice`` is free.

    incanta.voice.runtime   `incanta run` (the voice loop)
    incanta.voice.ptt       `incanta ptt` (push-to-talk / control socket)
    incanta.voice.stt       get_stt().transcribe(audio_f32_16k) -> str
    incanta.voice.tts       get_tts().synthesize(text) -> (audio, rate); speak(text)
    incanta.voice.vad       Silero / energy VAD + Endpointer
    incanta.voice.wakeword  livekit | transcript | none wake engines
    incanta.voice.dictation dictation with voice editing
"""
