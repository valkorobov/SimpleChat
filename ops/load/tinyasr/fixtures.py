"""Generate local synthetic Russian voice messages and reference.json on macOS.

Run python3 ops/load/tinyasr/fixtures.py /private/tmp/sc-tinyasr-voices
with the Milena voice installed and ffmpeg and ffprobe on PATH.
The five-minute message repeats the one-minute story five times. The tech
reference uses product spellings while the Russian voice reads them phonetically.
"""

import argparse
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

RATE = 24_000
PCM = ["-ar", str(RATE), "-ac", "1", "-f", "s16le"]
AAC = ["-c:a", "aac", "-profile:a", "aac_low", "-b:a", "48k", "-movflags", "+faststart"]
MESSAGES = {
    5: "Привет! Я уже у метро. Ты далеко? Подожду тебя у первого выхода.",
    15: (
        "Мам, я сегодня заеду к тебе после работы. Хочу по дороге на рынок заглянуть. "
        "Тебе взять яблоки и творог? Если ещё что-нибудь нужно, напиши мне в чат. "
        "Я перед выходом посмотрю."
    ),
    30: (
        "Лёш, мы тут с ребятами решили в субботу поехать за город на велосипедах. "
        "Давай с нами? Встречаемся в девять утра на площади у вокзала. "
        "Я тебе сейчас скину маршрут в общий чат. Там вдоль реки идёт хорошая дорожка, "
        "а дальше через лес до самого озера. Возьми с собой воду и что-нибудь перекусить. "
        "Обратно можно на электричке, если устанем. Только скажи до вечера, "
        "поедешь или нет, чтобы мы знали, сколько брать билетов."
    ),
    60: (
        "Слушай, помнишь, я тебе рассказывала про кота, который к нам во двор приходил? "
        "Так вот, мы наконец нашли его хозяина. Я вчера вечером пошла гулять с собакой "
        "и вижу, сидит наш рыжий на скамейке у подъезда. А на шее у него синий ошейник. "
        "Я подошла поближе, хотела посмотреть, нет ли там номера телефона. "
        "И тут из соседнего дома выходит мальчик с фонариком и зовёт кого-то по имени Персик. "
        "Ты бы видела, как этот кот к нему побежал! Оказывается, они неделю назад переехали "
        "и ещё не успели поставить сетки на окна. А живут на первом этаже. "
        "Вот он и ходит гулять, когда захочет. Мы с его мамой обменялись телефонами. "
        "Я ей отправила фотографии из нашего домового чата, там уже целый альбом собрался. "
        "Она смеётся, говорит, что дома он даже на руки не идёт, "
        "а тут со всеми соседями успел познакомиться."
    ),
}
TECH = (
    "Я проверила голосовые в SimpleChat. После обновления Docker очередь в Redis "
    "снова растёт, а процесс на Python почти не грузит сервер. "
    "Посмотри, пожалуйста, логи. Я приложила их к задаче на GitHub."
)
PRONUNCIATION = {
    "SimpleChat": "Симпл Чат",
    "Docker": "Докер",
    "Redis": "Редис",
    "Python": "Питон",
    "GitHub": "Гитхаб",
}


def synthesize(source: Path, text: str, seconds: int) -> bytes:
    for name, spoken in PRONUNCIATION.items():
        text = text.replace(name, spoken)
    subprocess.run(["/usr/bin/say", "-v", "Milena", "-r", "180", "-o", source, text], check=True)
    probe = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", source]
    )
    duration = json.loads(probe)["format"].get("duration")
    if not duration:
        raise RuntimeError("Empty speech from say. Check Milena and macOS speech permissions.")
    # Leave room for atempo's variable final frame. Pad with silence after the last word.
    tempo = float(duration) / (seconds - 0.1)
    pcm = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", source, "-af", f"atempo={tempo}", *PCM, "pipe:1"]
    )
    size = seconds * RATE * 2
    if not size - RATE <= len(pcm) <= size:
        raise RuntimeError(f"Unexpected speech duration for {seconds}s message")
    return pcm.ljust(size, b"\0")


def encode(output: Path, pcm: bytes, *, noisy: bool = False) -> None:
    args = ["ffmpeg", "-v", "error", "-y", *PCM, "-i", "pipe:0"]
    if noisy:
        args += ["-f", "lavfi", "-i", f"anoisesrc=r={RATE}:c=pink:a=0.16:s=731"]
        args += ["-filter_complex", "amix=duration=first:normalize=0"]
    subprocess.run([*args, "-map_metadata", "-1", *AAC, output], input=pcm, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    output = parser.parse_args().output
    output.mkdir(parents=True, exist_ok=True)
    reference = {}
    with TemporaryDirectory(dir=output) as temp:
        source = Path(temp) / "message.aiff"
        for seconds, text in MESSAGES.items():
            pcm = synthesize(source, text, seconds)
            name = f"voice-{seconds}.m4a"
            encode(output / name, pcm)
            reference[name] = text
            if seconds == 30:
                encode(output / "noisy-30.m4a", pcm, noisy=True)
                reference["noisy-30.m4a"] = text
            if seconds == 60:
                # The upload limit counts decoded samples, including AAC frame padding.
                samples = (300 * RATE // 1024) * 1024
                encode(output / "voice-300.m4a", (pcm * 5)[: 2 * samples])
                reference["voice-300.m4a"] = " ".join([text] * 5)
        encode(output / "tech.m4a", synthesize(source, TECH, 15))
        reference["tech.m4a"] = TECH
    (output / "reference.json").write_text(
        json.dumps(reference, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
