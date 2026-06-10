import argparse
import os
import threading
import time
from typing import Optional, Sequence, Union

import numpy as np
import sounddevice as sd


DeviceType = Optional[Union[int, str]]


class AudioPlayer:
    """
    ASIO-freundlicher AudioPlayer für den Audiometer.

    Hauptänderungen gegenüber sd.play():
    - öffnet einen persistenten OutputStream statt für jeden Ton neu Pa_OpenStream aufzurufen
    - Stream kann früh im Main/Controller-Thread geöffnet werden
    - Töne werden immer als 2-Kanal-Signal erzeugt: links, rechts oder beide
    - Wiedergabe läuft nicht-blockierend in einem internen Playback-Thread
    - ASIO channel_selectors können über Konstruktor oder Umgebungsvariablen gesetzt werden

    Umgebungsvariablen:
    - AUDIOMETER_AUDIO_DEVICE=66
      oder AUDIOMETER_AUDIO_DEVICE="ASIO Fireface USB"
    - AUDIOMETER_ASIO_CHANNELS=0,1
      Wichtig: sounddevice erwartet hier zero-based ASIO-Kanäle.
    - AUDIOMETER_SAMPLERATE=48000
    """

    def __init__(
        self,
        device: DeviceType = None,
        samplerate: Optional[float] = None,
        asio_channels: Optional[Sequence[int]] = None,
        channels: int = 2,
        blocksize: int = 0,
        latency: Union[str, float] = "low",
        dtype: str = "float32",
        auto_open: bool = True,
    ):
        self.device = self._read_device_from_env(device)
        self.asio_channels = self._read_asio_channels_from_env(asio_channels)
        self.channels = channels
        self.blocksize = blocksize
        self.latency = latency
        self.dtype = dtype

        self.fs = float(
            os.getenv("AUDIOMETER_SAMPLERATE")
            or samplerate
            or self.get_device_samplerate(self.device)
        )

        self.beep_duration = 10.0
        self.volume = 0.0
        self.frequency = 440.0

        self.extra_settings = self._make_extra_settings()
        self.stream = None

        self._stream_lock = threading.RLock()
        self._playback_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._playback_thread = None

        if auto_open:
            self.open()

    def _read_device_from_env(self, device: DeviceType) -> DeviceType:
        env_device = os.getenv("AUDIOMETER_AUDIO_DEVICE")
        if env_device is None or env_device.strip() == "":
            return device

        env_device = env_device.strip()
        try:
            return int(env_device)
        except ValueError:
            return env_device

    def _read_asio_channels_from_env(
        self,
        asio_channels: Optional[Sequence[int]],
    ) -> Optional[list[int]]:
        env_channels = os.getenv("AUDIOMETER_ASIO_CHANNELS")
        if env_channels is None or env_channels.strip() == "":
            if asio_channels is None:
                return None
            return [int(ch) for ch in asio_channels]

        return [int(ch.strip()) for ch in env_channels.split(",") if ch.strip() != ""]

    def _make_extra_settings(self):
        if self.asio_channels is None:
            return None

        if len(self.asio_channels) != self.channels:
            raise ValueError(
                "AUDIOMETER_ASIO_CHANNELS muss genau so viele Kanäle enthalten "
                f"wie channels={self.channels}. Aktuell: {self.asio_channels}"
            )

        return sd.AsioSettings(channel_selectors=self.asio_channels)

    def open(self):
        """
        Öffnet den persistenten OutputStream.

        Diese Methode sollte möglichst früh aus dem Controller/Main-Thread
        aufgerufen werden, bevor die Audiometer-Prozeduren in Worker-Threads laufen.
        """
        with self._stream_lock:
            if self.stream is not None and not self.stream.closed:
                return

            self.stream = sd.OutputStream(
                samplerate=self.fs,
                device=self.device,
                channels=self.channels,
                dtype=self.dtype,
                blocksize=self.blocksize,
                latency=self.latency,
                extra_settings=self.extra_settings,
            )
            self.stream.start()

            device_info = sd.query_devices(self.device, "output")
            print(
                "Audio stream geöffnet:",
                f"device={self.device!r}",
                f"name={device_info.get('name')!r}",
                f"samplerate={self.fs}",
                f"channels={self.channels}",
                f"asio_channels={self.asio_channels}",
            )

    def close(self):
        """
        Stoppt Wiedergabe und schließt den OutputStream.
        """
        self.stop()
        with self._stream_lock:
            if self.stream is not None:
                try:
                    self.stream.stop()
                finally:
                    self.stream.close()
                    self.stream = None

    def generate_tone(self) -> np.ndarray:
        """
        Generates a sine tone with current audio player settings.

        Returns:
            np.ndarray: sine wave as mono numpy array
        """
        num_samples = int(self.fs * self.beep_duration)
        if num_samples <= 0:
            return np.zeros(0, dtype=np.float32)

        t = np.arange(num_samples, dtype=np.float32) / np.float32(self.fs)
        tone = np.sin(2 * np.pi * self.frequency * t) * self.volume

        # 3 ms fade-in und fade-out gegen Klicks
        fade_duration = 0.003
        fade_samples = min(int(self.fs * fade_duration), len(tone) // 2)

        if fade_samples > 0:
            fade_in = np.linspace(0, 1, fade_samples, dtype=np.float32)
            fade_out = np.linspace(1, 0, fade_samples, dtype=np.float32)
            tone[:fade_samples] *= fade_in
            tone[-fade_samples:] *= fade_out

        return tone.astype(np.float32, copy=False)

    def _make_output_buffer(self, tone: np.ndarray, channel: str = "lr") -> np.ndarray:
        """
        Baut aus einem Mono-Ton einen 2-Kanal-Ausgabepuffer.

        channel:
        - "l": Ton links, rechts Stille
        - "r": links Stille, Ton rechts
        - "lr": Ton auf beiden Kanälen
        """
        channel = channel.lower()
        silence = np.zeros_like(tone)

        if channel == "l":
            output = np.column_stack([tone, silence])
        elif channel == "r":
            output = np.column_stack([silence, tone])
        elif channel == "lr":
            output = np.column_stack([tone, tone])
        else:
            raise ValueError("channel muss 'l', 'r' oder 'lr' sein.")

        if self.channels != 2:
            raise ValueError(
                "Dieser Audiometer-Patch erzeugt aktuell 2 Output-Kanäle. "
                f"Konfiguriert sind aber channels={self.channels}."
            )

        return output.astype(np.float32, copy=False)

    def play_beep(
        self,
        frequency: int,
        volume: float,
        duration: float,
        channel: str = "lr",
    ):
        """
        Sets the frequency, volume and beep duration of the audio player and
        plays a beep with those parameters.

        Nicht-blockierend: Die Methode kehrt sofort zurück.
        """
        with self._playback_lock:
            self.stop(wait=True)

            self.frequency = float(frequency)
            self.volume = float(volume)
            self.beep_duration = float(duration)

            tone = self.generate_tone()
            output = self._make_output_buffer(tone, channel)

            self._stop_event.clear()
            self.open()

            self._playback_thread = threading.Thread(
                target=self._write_audio,
                args=(output,),
                name="AudiometerAudioPlayback",
                daemon=True,
            )
            self._playback_thread.start()

    def _write_audio(self, output: np.ndarray):
        """
        Schreibt Audio in den persistenten OutputStream.
        """
        try:
            position = 0
            chunk_size = 1024

            while position < len(output) and not self._stop_event.is_set():
                chunk = output[position : position + chunk_size]

                with self._stream_lock:
                    if self.stream is None or self.stream.closed:
                        return
                    self.stream.write(chunk)

                position += len(chunk)

        except Exception as exc:
            print(f"Audio playback error: {exc!r}")

    def stop(self, wait: bool = False):
        """
        Stops the current playback.
        """
        self._stop_event.set()

        thread = self._playback_thread
        if wait and thread is not None and thread.is_alive():
            thread.join(timeout=1.0)

        with self._stream_lock:
            if self.stream is not None and not self.stream.closed:
                try:
                    self.stream.abort()
                    self.stream.start()
                except Exception as exc:
                    print(f"Audio stop error: {exc!r}")

    def int_or_str(self, text: str) -> Union[int, str]:
        """
        Helper function for argument parsing.
        """
        try:
            return int(text)
        except ValueError:
            return text

    def get_device_samplerate(self, device: DeviceType = None) -> float:
        """
        Gets current samplerate from selected audio output device.

        Returns:
            float: samplerate of current sound device
        """
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument(
            "-l",
            "--list-devices",
            action="store_true",
            help="show list of audio devices and exit",
        )
        parser.add_argument(
            "-d",
            "--device",
            type=self.int_or_str,
            help="output device (numeric ID or substring)",
        )

        args, remaining = parser.parse_known_args()

        if args.list_devices:
            print(sd.query_devices())
            parser.exit(0)

        cli_device = args.device if args.device is not None else device
        return float(sd.query_devices(cli_device, "output")["default_samplerate"])

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()