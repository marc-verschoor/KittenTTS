"""KittenTTS 2 — the basics."""
import soundfile as sf

from kittenml import KittenTTS

m = KittenTTS("KittenML/kitten-tts-2")


text = "Welkom bij Huisartsenpraktijk Jamil Healthcare Center"


dutch_voices = [v for v in m.available_voices if "dutch" in v.lower()]

for v in dutch_voices:
    # normalize=False: the text normalizer is English-tuned
    audio = m.generate(text, voice=v, normalize=False)
    sf.write(f"output_{v}.wav", audio, m.sample_rate)
s